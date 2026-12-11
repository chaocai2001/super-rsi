from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from super_rsi.adapters.codex import CodexAdapter
from super_rsi.adapters.kimi import KimiAdapter
from super_rsi.ingest import HarnessIngest
from super_rsi.store import Store


def write_jsonl(path: Path, records: list[dict], trailing_newline: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(json.dumps(record) for record in records)
    path.write_text(text + ("\n" if trailing_newline else ""), encoding="utf-8")


class KimiAdapterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.home = Path(self.temporary.name)
        self.wire = self.home / "sessions" / "wd_project_id" / "session_a" / "agents" / "main" / "wire.jsonl"
        self.state = self.wire.parent.parent.parent / "state.json"
        self.adapter = KimiAdapter(self.home)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def set_state(self, prompt: str = " ordinary task ") -> None:
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text(json.dumps({
            "id": "session-a", "cwd": "/workspace/project", "createdAt": 1700000000000,
            "lastPrompt": prompt,
        }))

    def test_current_and_legacy_events_incremental(self) -> None:
        self.set_state()
        records = [{
            "type": "context.append_message", "time": 1700000001000,
            "message": {"role": "user", "content": "run tests", "origin": {"kind": "user"}},
        }]
        write_jsonl(self.wire, records)
        first, offset = self.adapter.parse_file(self.wire)
        self.assertEqual(first.turns[0].role, "user")
        with self.wire.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "type": "context.append_loop_event", "time": 1700000002000,
                "event": {"type": "tool.result", "result": {"output": "collected 0 items"}},
            }) + "\n")
            handle.write(json.dumps({
                "type": "agent.message.appended",
                "message": {"message": {"role": "assistant", "content": "done"}, "meta": {"origin": {}}},
            }) + "\n")
        second, end = self.adapter.parse_file(self.wire, offset)
        self.assertEqual([turn.role for turn in second.turns], ["tool_output", "assistant"])
        self.assertEqual(end, self.wire.stat().st_size)

    def test_incomplete_tail_waits_and_worker_is_excluded(self) -> None:
        self.set_state("super-rsi review episode")
        write_jsonl(self.wire, [{
            "type": "context.append_message",
            "message": {"role": "user", "content": "super-rsi review episode", "origin": {"kind": "user"}},
        }], trailing_newline=False)
        transcript, offset = self.adapter.parse_file(self.wire)
        self.assertIsNone(transcript)
        self.assertEqual(offset, 0)
        with self.wire.open("a", encoding="utf-8") as handle:
            handle.write("\n")
        self.assertEqual(self.adapter.find_log_files(), [])

    def test_workspace_filter(self) -> None:
        self.set_state()
        write_jsonl(self.wire, [{
            "type": "context.append_message",
            "message": {"role": "user", "content": "hello", "origin": {"kind": "user"}},
        }])
        workspace = Path(self.temporary.name) / "workspace"
        self.assertEqual(self.adapter.find_log_files(workspace), [])
        self.state.write_text(json.dumps({"id": "a", "cwd": str(workspace.resolve())}))
        self.assertEqual(self.adapter.find_log_files(workspace), [self.wire])

    def test_session_filter(self) -> None:
        self.set_state()
        write_jsonl(self.wire, [{
            "type": "context.append_message",
            "message": {"role": "user", "content": "hello", "origin": {"kind": "user"}},
        }])
        self.assertEqual(self.adapter.find_log_files(session_id="other"), [])
        self.assertEqual(self.adapter.find_log_files(session_id="session-a"), [self.wire])

    def test_worker_probe_stops_at_first_user_without_parsing_transcript(self) -> None:
        self.set_state()
        write_jsonl(self.wire, [{
            "type": "agent.message.appended",
            "message": {"message": {"role": "user", "content": "ordinary task"}},
        }, {
            "type": "context.append_message",
            "message": {"role": "user", "content": "super-rsi review later text"},
        }])
        with mock.patch.object(self.adapter, "parse_file", side_effect=AssertionError("full parse")):
            with mock.patch.object(self.adapter, "_user_text", wraps=self.adapter._user_text) as probe:
                self.assertEqual(self.adapter.find_log_files(), [self.wire])
                self.assertEqual(probe.call_count, 1)


class CodexAdapterTest(unittest.TestCase):
    def test_worker_probe_skips_wrappers_and_stops_at_first_user(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rollout.jsonl"
            def message(text):
                return {"type": "response_item", "payload": {
                    "type": "message", "role": "user", "content": [{"type": "input_text", "text": text}],
                }}
            write_jsonl(path, [
                {"type": "session_meta", "payload": {"id": "session-a"}},
                message("<environment_context>setup</environment_context>"),
                message("ordinary task"),
                message("super-rsi review later text"),
            ])
            adapter = CodexAdapter(Path(directory))
            with mock.patch.object(adapter, "parse_file", side_effect=AssertionError("full parse")):
                with mock.patch.object(adapter, "_user_text", wraps=adapter._user_text) as probe:
                    self.assertEqual(adapter.find_log_files(), [path])
                    self.assertEqual(probe.call_count, 3)

    def test_rollout_incremental_tail_and_sync_cursor(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            sessions = Path(directory) / "sessions"
            path = sessions / "2026" / "12" / "rollout-session-b.jsonl"
            records = [
                {"type": "session_meta", "payload": {"id": "session-b", "cwd": "/workspace/project"}},
                {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [
                    {"type": "input_text", "text": "verify result"},
                ]}},
            ]
            write_jsonl(path, records, trailing_newline=False)
            adapter = CodexAdapter(sessions)
            transcript, offset = adapter.parse_file(path)
            self.assertIsNone(transcript)
            self.assertGreater(offset, 0)
            with path.open("a", encoding="utf-8") as handle:
                handle.write("\n")
            store = Store(Path(directory) / "store")
            ingest = HarnessIngest(store)
            events = ingest.sync(adapter)
            self.assertEqual(len(events), 1)
            self.assertEqual(store.cursor(str(path)), path.stat().st_size)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({
                    "type": "response_item", "timestamp": "2026-12-06T10:00:00Z",
                    "payload": {"type": "function_call_output", "output": "12 passed"},
                }) + "\n")
            second, end = adapter.parse_file(path, store.cursor(str(path)))
            self.assertEqual(second.turns[0].text, "12 passed")
            self.assertEqual(second.session_id, "session-b")
            self.assertEqual(end, path.stat().st_size)


if __name__ == "__main__":
    unittest.main()
