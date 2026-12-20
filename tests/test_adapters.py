from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from unittest import mock

from super_rsi.adapters.base import is_worker_prompt, strip_context_wrappers
from super_rsi.adapters.codex import CodexAdapter
from super_rsi.adapters.kimi import KimiAdapter
from super_rsi.automation import run_auto
from super_rsi.cli import print_human
from super_rsi.ingest import HarnessIngest
from super_rsi.store import Store


def write_jsonl(path: Path, records: list[dict], trailing_newline: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(json.dumps(record) for record in records)
    path.write_text(text + ("\n" if trailing_newline else ""), encoding="utf-8")


class KimiAdapterTest(unittest.TestCase):
    def test_memory_workers_are_excluded_but_ordinary_discussion_is_kept(self) -> None:
        self.set_state("super-memory digest metadata")
        wrapper = "# AGENTS.md instructions\n<INSTRUCTIONS>rules</INSTRUCTIONS>"
        for prompt in ("super-memory digest worker", "你是 super-memory 记忆系统的无人值守消化 worker。严格执行协议二。"):
            with self.subTest(prompt=prompt):
                write_jsonl(self.wire, [{"type": "context.append_message", "message": {"role": "user", "content": wrapper}},
                                       {"type": "context.append_message", "message": {"role": "user", "content": prompt}}])
                self.assertEqual(self.adapter.find_log_files(), [])
        write_jsonl(self.wire, [{"type": "context.append_message", "message": {"role": "user", "content": "Explain super-memory digest"}},
                               {"type": "context.append_message", "message": {"role": "user", "content": "super-memory digest later text"}}])
        self.assertEqual(self.adapter.find_log_files(), [self.wire])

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

    def test_worker_probe_skips_context_and_preserves_later_normal_work(self) -> None:
        self.set_state("super-rsi review later text")
        def message(text):
            return {"type": "context.append_message", "message": {"role": "user", "content": text}}
        wrapper = "# AGENTS.md instructions\n<INSTRUCTIONS>global rules</INSTRUCTIONS>"
        for prompt, excluded in (("super-rsi review repair task", True), ("ordinary task", False)):
            with self.subTest(prompt=prompt):
                write_jsonl(self.wire, [message(wrapper), message(prompt)])
                self.assertEqual(not bool(self.adapter.find_log_files()), excluded)

    def test_auto_invocation_is_excluded_in_all_kimi_tool_event_formats(self) -> None:
        self.set_state()
        user = {"type": "context.append_message", "message": {"role": "user", "content": "digest sessions"}}
        call = {"name": "Shell", "arguments": {"command": "super-rsi auto --json"}}
        for event in (
            {"type": "context.append_loop_event", "event": {"type": "tool.call", **call}},
            {"type": "context.append_message", "message": {"role": "assistant", "toolCalls": [call]}},
            {"type": "agent.message.appended", "message": {"message": {"role": "assistant", "toolCalls": [call]}}},
        ):
            with self.subTest(event=event):
                write_jsonl(self.wire, [user, event])
                self.assertEqual(self.adapter.find_log_files(), [])
                transcript, _ = self.adapter.parse_file(self.wire)
                self.assertTrue(transcript.runs_auto)

    def test_kimi_command_mentions_and_tool_output_are_kept(self) -> None:
        self.set_state()
        write_jsonl(self.wire, [
            {"type": "context.append_message", "message": {"role": "user", "content": "explain super-rsi auto"}},
            {"type": "context.append_loop_event", "event": {"type": "tool.call", "name": "Shell", "arguments": {"command": "echo 'super-rsi auto'"}}},
            {"type": "context.append_loop_event", "event": {"type": "tool.result", "result": {"output": "super-rsi auto"}}},
        ])
        self.assertEqual(self.adapter.find_log_files(), [self.wire])
        transcript, _ = self.adapter.parse_file(self.wire)
        self.assertFalse(transcript.runs_auto)


class CodexAdapterTest(unittest.TestCase):
    def test_log_identity_is_absolute_across_invocations(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            store = Store(root / "store")
            for session in ("a", "b"):
                folder = root / session
                path = folder / "logs" / "session.jsonl"
                write_jsonl(path, [
                    {"type": "session_meta", "payload": {"id": session, "cwd": str(folder)}},
                    {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "task"}},
                ])
                with chdir(folder):
                    event, = HarnessIngest(store).sync(CodexAdapter(Path("logs")))
                self.assertEqual(event["payload"]["source_file"], str(path))
                self.assertEqual(HarnessIngest(store).sync(CodexAdapter(path.parent)), [])
                link = folder / "alias"
                link.symlink_to(path.parent)
                self.assertEqual(HarnessIngest(store).sync(CodexAdapter(link)), [])
            self.assertEqual(store.transcript_count(), 2)

    def test_legacy_relative_cursor_preserves_review_and_only_syncs_tail(self):
        with tempfile.TemporaryDirectory() as directory, chdir(directory):
            store = Store(Path(directory) / "store")
            path = Path("logs/session.jsonl")
            write_jsonl(path, [
                {"type": "session_meta", "payload": {"id": "s", "cwd": "/project"}},
                {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "task"}},
            ])
            adapter = CodexAdapter(path.resolve().parent)
            transcript, offset = adapter.parse_file(path)
            store.save_transcript({"event_id": "legacy", "source": "codex", "start_offset": 0,
                                   "end_offset": offset, "payload": transcript.as_dict(), "created_at": "old"})
            store.mark_reviewed("legacy", "reviewed")
            with path.open("a") as stream:
                stream.write(json.dumps({"type": "response_item", "payload": {
                    "type": "function_call_output", "output": "passed"}}) + "\n")
            event, = HarnessIngest(store).sync(adapter)
            self.assertEqual(event["start_offset"], offset)
            self.assertEqual([t["text"] for t in event["payload"]["turns"]], ["passed"])
            self.assertEqual(store.get_transcript("legacy")["reviewed_at"], "reviewed")
            self.assertEqual(len(store.transcripts_for_file(str(path.resolve()))), 2)
            self.assertEqual(HarnessIngest(store).sync(CodexAdapter(path.parent)), [])

    def test_large_metadata_keeps_session_and_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            path = root / "rollout.jsonl"
            adapter = CodexAdapter(root)
            for id_field in ("id", "session_id"):
                with self.subTest(id_field=id_field):
                    metadata = {
                        id_field: "session-a", "cwd": str(root),
                        "base_instructions": {"text": "abcdefgh" * 10000},
                    }
                    write_jsonl(path, [
                        {"type": "session_meta", "payload": metadata},
                        {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "task"}},
                    ])
                    self.assertEqual(adapter.find_log_files(root, "session-a"), [path])
                    transcript, _ = adapter.parse_file(path)
                    self.assertEqual((transcript.session_id, transcript.cwd), ("session-a", str(root)))

    def test_incremental_jsonl_preserves_unicode_line_separators(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            logs = root / "logs"
            path = logs / "session-a.jsonl"
            write_jsonl(path, [
                {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "task"}},
            ])
            ingest = HarnessIngest(Store(root / "store"))
            adapter = CodexAdapter(logs)
            ingest.sync(adapter)
            output = "first\u2028second\u0085third\u2029fourth"
            with path.open("a", encoding="utf-8") as handle:
                record = {"type": "response_item", "payload": {"type": "function_call_output", "output": output}}
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            event, = ingest.sync(adapter)
            self.assertEqual([turn["text"] for turn in event["payload"]["turns"]], [output])
            self.assertEqual(ingest.sync(adapter), [])

    def test_truncated_log_reports_error_and_other_logs_continue(self) -> None:
        def message(text):
            return {"type": "response_item", "payload": {"type": "message", "role": "user", "content": text}}

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home, logs = root / "store", root / "logs"
            broken, healthy = logs / "a.jsonl", logs / "b.jsonl"
            original = [message("task"), message("first outcome")]
            write_jsonl(broken, original)
            adapter = CodexAdapter(logs)
            store = Store(home)
            HarnessIngest(store).sync(adapter)
            saved_cursor = store.cursor(str(broken.resolve()))
            history = store.transcripts_for_file(str(broken.resolve()))
            write_jsonl(broken, original[:1])
            write_jsonl(healthy, [message("another task")])
            for expected_syncs in (1, 0):
                result = run_auto(home, {"codex": adapter}, None, idle_seconds=0, max_reviews=0)
                self.assertEqual(result["status"], "degraded")
                source, = result["sources"]
                self.assertEqual(source["synced"], expected_syncs)
                error, = source["errors"]
                self.assertEqual(error["source_file"], str(broken))
                output = io.StringIO()
                with redirect_stdout(output):
                    print_human("auto", result)
                self.assertIn(str(broken), output.getvalue())
                self.assertEqual(store.cursor(str(healthy.resolve())), healthy.stat().st_size)
                self.assertEqual(store.cursor(str(broken.resolve())), saved_cursor)
                self.assertEqual(store.transcripts_for_file(str(broken.resolve())), history)
            write_jsonl(broken, [*original, message("later outcome")])
            result = run_auto(home, {"codex": adapter}, None, idle_seconds=0, max_reviews=0)
            self.assertEqual(result["status"], "ok")
            deltas = store.transcripts_for_file(str(broken.resolve()))
            self.assertEqual(len(deltas), 2)
            self.assertEqual([turn["text"] for turn in deltas[1]["payload"]["turns"]], ["later outcome"])

    def test_fork_excludes_worker_ancestors_and_only_ingests_local_history(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            adapter = CodexAdapter(root)
            parent, child, nested = (root / f"{name}.jsonl" for name in ("parent", "child", "nested"))

            def message(text):
                return {"type": "response_item", "payload": {"type": "message", "role": "user", "content": text}}

            header = {"type": "session_meta", "payload": {"id": "parent"}}
            write_jsonl(parent, [header, message("super-rsi review task")])
            fork = {"type": "session_meta", "payload": {
                "id": "child", "parent_thread_id": "parent", "subagent_history_start_ordinal": 3,
            }}
            write_jsonl(child, [fork, header, message("copied"), message("child work")])
            write_jsonl(nested, [{"type": "session_meta", "payload": {"id": "nested", "forked_from_id": "child"}},
                                 message("nested work")])
            self.assertEqual(adapter.find_log_files(), [])
            write_jsonl(parent, [header, message("ordinary"), {
                "type": "response_item", "payload": {"type": "function_call", "name": "exec_command",
                                                    "arguments": json.dumps({"cmd": "super-rsi auto"})},
            }])
            self.assertTrue(adapter.worker_session_status(nested))
            write_jsonl(parent, [header, message("ordinary")])
            self.assertEqual(set(adapter.find_log_files()), {parent, child, nested})
            for offset in (0, len(child.read_bytes().splitlines(keepends=True)[0])):
                transcript, end = adapter.parse_file(child, offset)
                self.assertEqual([t.text for t in transcript.turns], ["child work"])
                self.assertEqual(end, child.stat().st_size)
            write_jsonl(child, [fork, header, message("copied"), message("child work"), message("next")])
            self.assertEqual([t.text for t in adapter.parse_file(child, end)[0].turns], ["next"])
            write_jsonl(child, [fork, header, message("copied"), message("super-rsi learning worker")])
            self.assertEqual(adapter.find_log_files(), [parent])

    def test_memory_workers_and_descendants_are_excluded_across_parent_formats(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            adapter = CodexAdapter(root)
            parent = root / "parent.jsonl"
            child = root / "child.jsonl"
            write_jsonl(parent, [{"type": "session_meta", "payload": {"id": "parent", "cwd": "/another/project"}},
                                {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "super-memory digest worker"}}])
            for relationship in (
                {"parent_thread_id": "parent"}, {"forked_from_id": "parent"}, {"session_id": "parent"},
                {"source": {"subagent": {"thread_spawn": {"parent_thread_id": "parent"}}}},
            ):
                with self.subTest(relationship=relationship):
                    write_jsonl(child, [{"type": "session_meta", "payload": {"id": "child", "cwd": str(root), **relationship}},
                                       {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "ordinary subtask"}}])
                    self.assertEqual(adapter.find_log_files(), [])
                    self.assertEqual(adapter.find_log_files(workspace=root, session_id="child"), [])
                    self.assertTrue(adapter.worker_session_status(child))

    def test_memory_discussion_and_unrelated_parent_cycles_are_kept(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            adapter = CodexAdapter(root)
            for session, parent in (("first", "second"), ("second", "first")):
                write_jsonl(root / f"{session}.jsonl", [
                    {"type": "session_meta", "payload": {"id": session, "parent_thread_id": parent}},
                    {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "Explain super-memory digest"}},
                    {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "super-memory digest later text"}},
                ])
            self.assertEqual(len(adapter.find_log_files()), 2)

    def test_actual_auto_tool_invocation_excludes_an_ordinary_first_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rollout.jsonl"
            adapter = CodexAdapter(Path(directory))
            user = {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "digest sessions"}}
            for payload in (
                {"type": "function_call", "name": "exec_command", "arguments": json.dumps({"cmd": "super-rsi auto"})},
                {"type": "custom_tool_call", "name": "exec", "input": 'text(await tools.exec_command({cmd:"super-rsi auto"}));'},
            ):
                with self.subTest(payload=payload):
                    write_jsonl(path, [user, {"type": "response_item", "payload": payload}])
                    self.assertEqual(adapter.find_log_files(), [])
                    transcript, _ = adapter.parse_file(path)
                    self.assertTrue(transcript.runs_auto)

    def test_late_long_auto_command_is_detected_before_tool_text_clipping(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rollout.jsonl"
            adapter = CodexAdapter(Path(directory))
            write_jsonl(path, [{"type": "response_item", "payload": {"type": "message", "role": "user", "content": "normal task"}}])
            offset = path.stat().st_size
            with path.open("a") as handle:
                handle.write(json.dumps({"type": "response_item", "payload": {
                    "type": "function_call", "name": "exec_command", "arguments": json.dumps({"cmd": "echo '" + "x" * 2000 + "'; super-rsi auto"}),
                }}) + "\n")
            transcript, _ = adapter.parse_file(path, offset)
            self.assertTrue(transcript.runs_auto)
            self.assertTrue(transcript.as_dict()["runs_auto"])
            self.assertNotIn("super-rsi auto", transcript.turns[0].text)
            self.assertEqual(adapter.find_log_files(), [])

    def test_codex_mentions_printed_commands_and_unfinished_calls_are_not_excluded(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rollout.jsonl"
            adapter = CodexAdapter(Path(directory))
            records = [
                {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "explain super-rsi auto"}},
                {"type": "response_item", "payload": {"type": "function_call", "name": "exec_command", "arguments": json.dumps({"cmd": "echo 'super-rsi auto'"})}},
                {"type": "response_item", "payload": {"type": "function_call_output", "output": 'exec_command: {"cmd":"super-rsi auto"}'}},
            ]
            write_jsonl(path, records)
            self.assertEqual(adapter.find_log_files(), [path])
            with path.open("a") as handle:
                handle.write(json.dumps({"type": "response_item", "payload": {
                    "type": "function_call", "name": "exec_command", "arguments": json.dumps({"cmd": "super-rsi auto"}),
                }}))
            self.assertEqual(adapter.find_log_files(), [path])
            with path.open("a") as handle:
                handle.write("\n")
            self.assertEqual(adapter.find_log_files(), [])

    def test_wrapped_review_repair_and_learning_sessions_are_excluded(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rollout.jsonl"
            adapter = CodexAdapter(Path(directory))
            def message(text):
                return {"type": "response_item", "payload": {
                    "type": "message", "role": "user", "content": [{"type": "input_text", "text": text}],
                }}
            wrapper = "# AGENTS.md instructions\n\n<INSTRUCTIONS>global rules</INSTRUCTIONS>"
            for prompt in ("super-rsi review task", "super-rsi review repair task", "super-rsi learning — digest sessions"):
                with self.subTest(prompt=prompt):
                    write_jsonl(path, [message(wrapper), message("<environment_context>setup</environment_context>"), message(prompt)])
                    self.assertEqual(adapter.find_log_files(), [])
                    write_jsonl(path, [message(wrapper + "\n\n" + prompt)])
                    self.assertEqual(adapter.find_log_files(), [])
            for prompt in ("请运行 super-rsi auto 提取经验", "Explain super-rsi review", "super-rsi reviewer is failing"):
                with self.subTest(prompt=prompt):
                    write_jsonl(path, [message(wrapper), message(prompt)])
                    self.assertEqual(adapter.find_log_files(), [path])
                    transcript, _ = adapter.parse_file(path)
                    self.assertEqual([turn.text for turn in transcript.turns], [prompt])
                    write_jsonl(path, [message(wrapper + "\n\n" + prompt)])
                    self.assertEqual(adapter.find_log_files(), [path])
                    transcript, _ = adapter.parse_file(path)
                    self.assertEqual([turn.text for turn in transcript.turns], [prompt])

    def test_incomplete_first_task_is_not_ingested(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rollout.jsonl"
            records = [
                {"type": "session_meta", "payload": {"id": "worker"}},
                {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "super-rsi review task"}},
            ]
            write_jsonl(path, records, trailing_newline=False)
            store = Store(Path(directory) / "store")
            adapter = CodexAdapter(Path(directory))
            self.assertEqual(HarnessIngest(store).sync(adapter), [])
            self.assertEqual(store.cursor(str(path)), 0)
            with path.open("a") as handle:
                handle.write("\n")
            self.assertEqual(HarnessIngest(store).sync(adapter), [])
            self.assertEqual(store.transcript_count(), 0)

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
            self.assertEqual(store.cursor(str(path.resolve())), path.stat().st_size)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({
                    "type": "response_item", "timestamp": "2026-12-06T10:00:00Z",
                    "payload": {"type": "function_call_output", "output": "12 passed"},
                }) + "\n")
            second, end = adapter.parse_file(path, store.cursor(str(path.resolve())))
            self.assertEqual(second.turns[0].text, "12 passed")
            self.assertEqual(second.session_id, "session-b")
            self.assertEqual(end, path.stat().st_size)


class WorkerPromptTest(unittest.TestCase):
    def test_combined_context_preserves_the_trailing_task(self) -> None:
        wrapper = "# AGENTS.md instructions for /workspace/project\n<INSTRUCTIONS>global rules</INSTRUCTIONS>"
        context = "<environment_context>setup</environment_context>"
        self.assertEqual(strip_context_wrappers(wrapper + "\n" + context), "")
        self.assertEqual(strip_context_wrappers(wrapper + "\n" + context + "\nFix the login crash"), "Fix the login crash")
        self.assertEqual(strip_context_wrappers("Explain # AGENTS.md instructions"), "Explain # AGENTS.md instructions")
        self.assertEqual(strip_context_wrappers("# AGENTS.md instructions\n<INSTRUCTIONS>clipped rules"), "")
        self.assertEqual(strip_context_wrappers("<environment_context>clipped setup"), "")
        self.assertEqual(strip_context_wrappers("<environment_contextual>ordinary task"), "<environment_contextual>ordinary task")

    def test_only_reserved_prefix_at_the_start_marks_a_worker(self) -> None:
        for text in ("super-rsi review", " super-rsi review\nrepair", "super-rsi learning — digest",
                     "super-memory digest worker", "你是 super-memory 记忆系统的无人值守消化 worker。严格执行协议二。"):
            self.assertTrue(is_worker_prompt(text), text)
        for text in ("super-rsi reviewer", "super-rsi learningish", "Discuss super-rsi review", "`super-rsi review`",
                     "super-memory digester", "Discuss super-memory digest", "`super-memory digest`",
                     "请检查你是 super-memory 记忆系统的无人值守消化 worker这句提示"):
            self.assertFalse(is_worker_prompt(text), text)


if __name__ == "__main__":
    unittest.main()
