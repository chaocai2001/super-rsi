from __future__ import annotations

import json
from hashlib import sha256
import os
import plistlib
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from super_rsi import automation
from super_rsi.adapters.base import clip, MAX_MESSAGE_CHARS
from super_rsi.adapters.codex import CodexAdapter
from super_rsi.adapters.kimi import KimiAdapter
from super_rsi.automation import (
    detect_local_harnesses, doctor, install_launchd, launch_session_end,
    next_actions, notify_actions, run_auto, setup,
)
from super_rsi.engine import LearningEngine
from super_rsi.schema import EvidenceError
from super_rsi.review import ReviewUnavailableError
from super_rsi.skills import SkillManager
from super_rsi.util import WORKER_ENV_VAR


def write_rollout(path: Path, workspace: Path, session: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    records = [
        {"type": "session_meta", "payload": {"id": session, "cwd": str(workspace.resolve())}},
        {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [
            {"type": "input_text", "text": "verify tests"},
        ]}},
        {"type": "response_item", "payload": {"type": "function_call_output", "output": "1 passed"}},
    ]
    path.write_text("\n".join(json.dumps(record) for record in records) + "\n")


class AutomationTest(unittest.TestCase):
    def test_pending_memory_workers_are_skipped_with_or_without_original_logs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            store = automation.Store(home)
            for source in ("codex", "kimi"):
                for available in (True, False):
                    session = f"memory-{source}-{available}"
                    path = root / f"{session}.jsonl"
                    prompt = "super-memory digest worker" if source == "codex" else "你是 super-memory 记忆系统的无人值守消化 worker。严格执行协议二。"
                    turns = [{"role": "user", "text": prompt}]
                    if available:
                        record = {"type": "response_item", "payload": {"type": "message", "role": "user", "content": prompt}} if source == "codex" else {
                            "type": "context.append_message", "message": {"role": "user", "content": prompt}}
                        path.write_text(json.dumps(record) + "\n")
                        turns = [{"role": "assistant", "text": "done"}]
                    store.save_transcript({"event_id": session, "source": source, "start_offset": 0, "end_offset": 100,
                        "created_at": "2026-12-15T00:00:00Z", "payload": {"source": source, "source_file": str(path),
                        "session_id": session, "turns": turns}})
            reviewer = mock.Mock(side_effect=AssertionError("memory worker must not be learned"))
            adapters = {"codex": CodexAdapter(root / "sessions"), "kimi": KimiAdapter(root / "kimi")}
            result = run_auto(home, adapters, None, idle_seconds=0, reviewer=reviewer)
            self.assertEqual(sum(len(source["skipped"]) for source in result["sources"]), 4)
            self.assertEqual(store.pending_transcripts(), [])
            self.assertEqual(store.list_usage(), [])
            self.assertEqual(store.list_lessons(), [])
            reviewer.assert_not_called()

    def test_pending_memory_descendant_is_skipped_before_review(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sessions = root / "sessions"
            adapter = CodexAdapter(sessions)
            parent = sessions / "parent.jsonl"
            child = sessions / "child.jsonl"
            sessions.mkdir()
            parent.write_text("".join(json.dumps(record) + "\n" for record in [
                {"type": "session_meta", "payload": {"id": "parent"}},
                {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "super-memory digest worker"}},
            ]))
            child.write_text("".join(json.dumps(record) + "\n" for record in [
                {"type": "session_meta", "payload": {"id": "child", "parent_thread_id": "parent"}},
                {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "ordinary subtask"}},
            ]))
            store = automation.Store(root / "home")
            store.save_transcript({"event_id": "child", "source": "codex", "start_offset": 0, "end_offset": 100,
                "created_at": "2026-12-15T00:00:00Z", "payload": {"source": "codex", "source_file": str(child),
                "session_id": "child", "turns": [{"role": "assistant", "text": "done"}]}})
            reviewer = mock.Mock(side_effect=AssertionError("memory descendant must not be learned"))
            result = run_auto(store.root, {"codex": adapter}, None, idle_seconds=0, reviewer=reviewer)
            self.assertEqual(len(result["sources"][0]["skipped"]), 1)
            self.assertEqual(store.pending_transcripts(), [])
            reviewer.assert_not_called()

    def test_late_auto_invocation_skips_all_pending_session_segments(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            adapter = CodexAdapter(root / "sessions")
            path = root / "sessions" / "ordinary.jsonl"
            write_rollout(path, root, "ordinary")
            store = automation.Store(home)
            ingest = automation.HarnessIngest(store)
            ingest.sync(adapter)
            with path.open("a") as handle:
                handle.write(json.dumps({"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": "ready"}}) + "\n")
            ingest.sync(adapter)
            with path.open("a") as handle:
                handle.write(json.dumps({"type": "response_item", "payload": {
                    "type": "custom_tool_call", "name": "exec", "input": 'await tools.exec_command({cmd:"super-rsi --home /tmp/state auto"});',
                }}) + "\n")
            reviewer = mock.Mock(side_effect=AssertionError("auto session must be excluded"))
            result = run_auto(home, {"codex": adapter}, None, idle_seconds=0, reviewer=reviewer)
            self.assertEqual(result["sources"][0]["synced"], 0)
            self.assertEqual(len(result["sources"][0]["skipped"]), 2)
            self.assertEqual(store.pending_transcripts(), [])
            self.assertEqual(store.list_usage(), [])
            self.assertEqual(store.list_lessons(), [])
            reviewer.assert_not_called()

    def test_missing_logs_use_actual_auto_calls_from_all_stored_segments(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            store = automation.Store(home)
            for session_id, command in (("learning", "super-rsi auto"), ("normal", "echo 'super-rsi auto'")):
                for offset, role, text in (
                    (0, "user", "ordinary task"),
                    (100, "tool", "exec_command: " + json.dumps({"cmd": command})),
                    (200, "assistant", "done"),
                ):
                    store.save_transcript({
                        "event_id": f"{session_id}-{offset}", "source": "codex", "start_offset": offset, "end_offset": offset + 100,
                        "created_at": "2026-12-15T00:00:00Z",
                        "payload": {"source": "codex", "source_file": str(root / f"{session_id}.jsonl"), "session_id": session_id,
                                    "turns": [{"role": role, "text": text}]},
                    })
            def reviewer(adapter, transcript, **kwargs):
                self.assertEqual(transcript.session_id, "normal")
                return {"task_id": "normal", "session_id": "normal", "lesson": None, "applications": []}
            result = run_auto(home, {"codex": CodexAdapter(root / "sessions")}, None, idle_seconds=0, reviewer=reviewer)
            self.assertEqual(len(result["sources"][0]["skipped"]), 3)
            self.assertEqual(result["sources"][0]["reviewed"], 3)
            self.assertEqual(store.pending_transcripts(), [])
            self.assertEqual(store.list_usage(), [])

    def test_stored_auto_flag_survives_clipped_tool_text_and_preview(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            store = automation.Store(home)
            for offset, runs_auto in ((0, False), (100, True)):
                store.save_transcript({
                    "event_id": str(offset), "source": "codex", "start_offset": offset, "end_offset": offset + 100,
                    "created_at": "2026-12-15T00:00:00Z",
                    "payload": {"source": "codex", "source_file": str(root / "missing.jsonl"), "session_id": "learning",
                                "turns": [{"role": "user" if offset == 0 else "tool", "text": "ordinary task" if offset == 0 else "exec_command: …[clipped]"}],
                                "runs_auto": runs_auto},
                })
            adapters = {"codex": CodexAdapter(root / "sessions")}
            preview = run_auto(home, adapters, None, dry_run=True)
            self.assertEqual(len(preview["sources"][0]["skipped"]), 2)
            self.assertEqual(len(store.pending_transcripts()), 2)
            result = run_auto(home, adapters, None, idle_seconds=0)
            self.assertEqual(len(result["sources"][0]["skipped"]), 2)
            self.assertEqual(store.pending_transcripts(), [])
            self.assertEqual(store.list_lessons(), [])

    def test_pending_internal_sessions_are_skipped_even_without_source_logs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            store = automation.Store(home)
            adapters = {"codex": CodexAdapter(root / "sessions"), "kimi": KimiAdapter(root / "kimi")}
            for source in adapters:
                for available in (True, False):
                    event_id = f"{source}-{available}"
                    path = root / event_id / ("rollout.jsonl" if source == "codex" else "wire.jsonl")
                    wrapper = "# AGENTS.md instructions\n<INSTRUCTIONS>global rules</INSTRUCTIONS>"
                    prompt = "super-rsi review repair — internal task"
                    turns = [{"role": "user", "text": wrapper}, {"role": "user", "text": prompt}]
                    if available:
                        path.parent.mkdir()
                        if source == "codex":
                            records = [{"type": "response_item", "payload": {"type": "message", "role": "user", "content": turn["text"]}} for turn in turns]
                        else:
                            records = [{"type": "context.append_message", "message": {"role": "user", "content": turn["text"]}} for turn in turns]
                        path.write_text("".join(json.dumps(record) + "\n" for record in records))
                        # An already-ingested tail may contain no user prompt at all.
                        turns = [{"role": "assistant", "text": "review complete"}]
                    store.save_transcript({
                        "event_id": event_id, "source": source, "start_offset": 0, "end_offset": 100,
                        "created_at": "2026-12-15T00:00:00Z",
                        "payload": {"source": source, "source_file": str(path), "session_id": event_id, "turns": turns},
                    })
                    store.mark_review_failure(event_id, "old worker error", "2026-12-15T00:00:00Z")
            reviewer = mock.Mock(side_effect=AssertionError("internal session must not be reviewed"))
            result = run_auto(home, adapters, None, idle_seconds=0, reviewer=reviewer)
            self.assertEqual(sum(len(item["skipped"]) for item in result["sources"]), 4)
            self.assertEqual(store.pending_transcripts(), [])
            self.assertEqual(store.list_usage(), [])
            self.assertEqual(store.list_lessons(), [])
            self.assertEqual(store.recent_failures(), [])
            reviewer.assert_not_called()
            repeated = run_auto(home, adapters, None, idle_seconds=0, reviewer=reviewer)
            self.assertEqual(sum(len(item["skipped"]) for item in repeated["sources"]), 0)

    def test_pending_normal_session_is_not_excluded_by_a_later_worker_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            store = automation.Store(home)
            adapter = CodexAdapter(root / "sessions")
            path = root / "sessions" / "normal.jsonl"
            write_rollout(path, root, "normal")
            ingest = automation.HarnessIngest(store)
            ingest.sync(adapter)
            with path.open("a") as handle:
                handle.write(json.dumps({"type": "response_item", "payload": {
                    "type": "message", "role": "user", "content": "super-rsi review is failing; fix it",
                }}) + "\n")
            ingest.sync(adapter)
            reviewer = mock.Mock(return_value={"task_id": "normal", "session_id": "normal", "lesson": None, "applications": []})
            result = run_auto(home, {"codex": adapter}, None, idle_seconds=0, reviewer=reviewer)
            self.assertEqual(result["sources"][0]["skipped"], [])
            self.assertEqual(result["sources"][0]["reviewed"], 2)

    def test_skipped_pending_preview_preserves_the_real_database(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            store = automation.Store(home)
            store.save_transcript({
                "event_id": "internal", "source": "codex", "start_offset": 0, "end_offset": 100,
                "created_at": "2026-12-15T00:00:00Z",
                "payload": {"source": "codex", "source_file": str(root / "missing.jsonl"), "session_id": "internal", "turns": [
                    {"role": "user", "text": "super-rsi learning — digest sessions"},
                ]},
            })
            result = run_auto(home, {"codex": CodexAdapter(root / "sessions")}, None, dry_run=True)
            self.assertEqual(len(result["sources"][0]["skipped"]), 1)
            self.assertIsNone(store.get_transcript("internal")["reviewed_at"])
            self.assertEqual(len(store.pending_transcripts()), 1)

    def test_missing_log_tails_use_the_original_stored_task(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            store = automation.Store(home)
            for session_id, prompt in (("internal", "super-rsi learning — digest"), ("normal", "fix super-rsi auto")):
                source_file = str(root / f"{session_id}.jsonl")
                for offset, text, role in ((0, prompt, "user"), (100, "super-rsi review is failing", "user"), (200, "done", "assistant")):
                    event_id = f"{session_id}-{offset}"
                    store.save_transcript({
                        "event_id": event_id, "source": "codex", "start_offset": offset, "end_offset": offset + 100,
                        "created_at": "2026-12-15T00:00:00Z",
                        "payload": {"source": "codex", "source_file": source_file, "session_id": session_id, "turns": [
                            {"role": role, "text": text},
                        ]},
                    })
                    if offset == 0:
                        store.mark_reviewed(event_id, "2026-12-15T00:00:00Z")
            def reviewer(adapter, transcript, **kwargs):
                self.assertEqual(transcript.session_id, "normal")
                return {"task_id": "normal", "session_id": "normal", "lesson": None, "applications": []}
            result = run_auto(home, {"codex": CodexAdapter(root / "sessions")}, None, idle_seconds=0, reviewer=reviewer)
            self.assertEqual(len(result["sources"][0]["skipped"]), 2)
            self.assertEqual(result["sources"][0]["reviewed"], 2)
            self.assertEqual(store.pending_transcripts(), [])
            self.assertEqual(store.list_usage(), [])

    def test_pending_without_a_complete_task_is_deferred_with_or_without_logs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            store = automation.Store(home)
            wrapper = "# AGENTS.md instructions\n<INSTRUCTIONS>global rules</INSTRUCTIONS>"
            for available in (True, False):
                path = root / f"{available}.jsonl"
                if available:
                    path.write_text(json.dumps({"type": "response_item", "payload": {
                        "type": "message", "role": "user", "content": wrapper,
                    }}) + "\n")
                store.save_transcript({
                    "event_id": str(available), "source": "codex", "start_offset": 0, "end_offset": 100,
                    "created_at": "2026-12-15T00:00:00Z",
                    "payload": {"source": "codex", "source_file": str(path), "session_id": str(available), "turns": [
                        {"role": "user", "text": wrapper}, {"role": "assistant", "text": "ready"},
                    ]},
                })
            reviewer = mock.Mock(side_effect=AssertionError("no complete task"))
            result = run_auto(home, {"codex": CodexAdapter(root / "sessions")}, None, idle_seconds=0, reviewer=reviewer)
            self.assertEqual(result["sources"][0]["reviewed"], 0)
            self.assertEqual(result["sources"][0]["skipped"], [])
            self.assertEqual(len(store.pending_transcripts()), 2)
            reviewer.assert_not_called()

    def test_missing_log_legacy_clipped_wrapper_does_not_hide_internal_task(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            store = automation.Store(home)
            wrapper = clip("# AGENTS.md instructions\n<INSTRUCTIONS>" + "rules " * 1000 + "</INSTRUCTIONS>", MAX_MESSAGE_CHARS)
            self.assertNotIn("</INSTRUCTIONS>", wrapper)
            store.save_transcript({
                "event_id": "legacy-internal", "source": "codex", "start_offset": 0, "end_offset": 100,
                "created_at": "2026-12-15T00:00:00Z",
                "payload": {"source": "codex", "source_file": str(root / "missing.jsonl"), "session_id": "internal", "turns": [
                    {"role": "user", "text": wrapper}, {"role": "user", "text": "super-rsi review internal task"},
                ]},
            })
            reviewer = mock.Mock(side_effect=AssertionError("clipped wrapper hid an internal session"))
            result = run_auto(home, {"codex": CodexAdapter(root / "sessions")}, None, idle_seconds=0, reviewer=reviewer)
            self.assertEqual(len(result["sources"][0]["skipped"]), 1)
            self.assertEqual(store.pending_transcripts(), [])
            self.assertEqual(store.list_usage(), [])
            reviewer.assert_not_called()

    def test_internal_worker_cannot_launch_hook_or_auto_and_creates_no_home(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / "absent-home"
            popen = mock.Mock(side_effect=AssertionError("nested process"))
            with mock.patch.dict(os.environ, {WORKER_ENV_VAR: "1"}):
                hook = launch_session_end(home, "codex", {"hook_event_name": "SessionEnd", "session_id": "internal"}, popen=popen)
                result = run_auto(home, {}, None)
            self.assertFalse(hook["started"])
            self.assertEqual(result["status"], "skipped")
            self.assertFalse(home.exists())
            popen.assert_not_called()

    def test_harmless_reviews_only_run_initial_skill_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            adapter = CodexAdapter(root / "sessions")
            for session in ("session-a", "session-b"):
                write_rollout(root / "sessions" / f"{session}.jsonl", root, session)
            def reviewer(adapter, transcript, **kwargs):
                return {
                    "task_id": transcript.session_id, "session_id": transcript.session_id,
                    "applications": [], "lesson": None,
                }
            with mock.patch.object(SkillManager, "disable_invalid_skills", return_value={
                "changed": [], "attention": [],
            }) as stop:
                result = run_auto(root / "home", {"codex": adapter}, None, idle_seconds=0, reviewer=reviewer)
            self.assertEqual(result["sources"][0]["reviewed"], 2)
            stop.assert_called_once_with(None)

    @mock.patch.dict(os.environ, {"SUPER_RSI_RETRY_BACKOFF_SECONDS": "0,0"})
    def test_invalid_backup_identity_preserves_failover_history(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = LearningEngine(root / "home")
            manager = SkillManager(root / "home", engine)
            codex = CodexAdapter(root / "sessions")
            write_rollout(root / "sessions" / "session-a.jsonl", root, "session-a")

            def reviewer(adapter, transcript, recalls=None, timeout=None):
                if adapter.name == "codex":
                    raise ReviewUnavailableError("HTTP 503")
                return {
                    "task_id": "task-a", "session_id": "wrong-session",
                    "applications": [], "lesson": None,
                }

            result = run_auto(
                engine.store.root, {"codex": codex}, None, idle_seconds=0, reviewer=reviewer,
                fallback_adapters=[KimiAdapter(root / "kimi")],
            )
            error = result["sources"][0]["errors"][0]
            self.assertEqual(error["reviewer"], "kimi")
            self.assertEqual([item["status"] for item in error["attempts"]], ["unavailable"] * 3 + ["invalid"])
            self.assertEqual(engine.store.list_usage(), [])

    def test_identity_validation_failure_does_not_call_backup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = LearningEngine(root / "home")
            manager = SkillManager(root / "home", engine)
            codex = CodexAdapter(root / "sessions")
            write_rollout(root / "sessions" / "session-a.jsonl", root, "session-a")
            calls = []

            def reviewer(adapter, transcript, recalls=None, timeout=None):
                calls.append(adapter.name)
                return {
                    "task_id": "task-a", "session_id": "wrong-session",
                    "applications": [], "lesson": None,
                }

            result = run_auto(
                engine.store.root, {"codex": codex}, None, idle_seconds=0, reviewer=reviewer,
                fallback_adapters=[KimiAdapter(root / "kimi")],
            )
            self.assertEqual(calls, ["codex"])
            self.assertEqual(result["sources"][0]["reviewed"], 0)
            self.assertEqual(len(result["sources"][0]["errors"]), 1)
            self.assertEqual(engine.store.list_usage(), [])

    def test_codex_reviewer_reviews_kimi_logs_and_preserves_source_identity(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = LearningEngine(root / "home")
            manager = SkillManager(root / "home", engine)
            codex = CodexAdapter(root / "codex-sessions")
            engine.store.save_transcript({
                "event_id": "event-kimi", "source": "kimi", "start_offset": 0, "end_offset": 100,
                "created_at": "2026-12-08T13:00:00Z",
                "payload": {
                    "source": "kimi", "session_id": "kimi-session", "cwd": str(root / "project"),
                    "source_file": str(root / "wire.jsonl"),
                    "turns": [{"role": "user", "text": "verify tests", "timestamp": "2026-12-08T13:00:00Z"}],
                },
            })
            calls = []

            def reviewer(adapter, transcript, recalls=None, timeout=None):
                calls.append((adapter.name, transcript.source, transcript.session_id))
                return {
                    "task_id": "kimi-task", "session_id": transcript.session_id,
                    "applications": [], "lesson": {
                        "statement": "Check test collection", "scope": {"when": "testing"},
                        "outcome_source": "test", "observation_summary": "1 passed",
                    },
                }

            result = run_auto(
                engine.store.root, {"kimi": KimiAdapter(root / "kimi"), "codex": codex}, None,
                idle_seconds=0, reviewer=reviewer, review_adapter=codex,
            )
            self.assertEqual(calls, [("codex", "kimi", "kimi-session")])
            self.assertEqual(result["sources"][0]["reviewed"], 1)
            self.assertTrue(all(item["reviewer"] == "codex" for item in result["sources"]))
            usage = engine.store.list_usage()[0]
            self.assertEqual(usage["harness"], "kimi")
            self.assertEqual(usage["project"], str(root / "project"))
            self.assertEqual(usage["session_id"], "kimi-session")

    def test_auto_sync_review_and_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            engine = LearningEngine(root / "home")
            manager = SkillManager(root / "home", engine)
            adapter = CodexAdapter(root / "sessions")
            rollout = root / "sessions" / "rollout-test.jsonl"
            write_rollout(rollout, workspace, "session-auto")
            old = 1700000000
            os.utime(rollout, (old, old))

            def reviewer(adapter, transcript, recalls=None, timeout=None):
                self.assertEqual(timeout, 200)
                self.assertLessEqual(timeout, 600)
                return {
                    "task_id": "task-auto", "session_id": transcript.session_id,
                    "applications": [], "lesson": {
                        "statement": "Check test collection", "scope": {"when": "testing"},
                        "outcome_source": "test", "observation_summary": "1 passed",
                    },
                }

            result = run_auto(
                engine.store.root, {"codex": adapter}, workspace,
                idle_seconds=0, reviewer=reviewer,
            )
            self.assertEqual(result["sources"][0]["reviewed"], 1)
            repeated = run_auto(
                engine.store.root, {"codex": adapter}, workspace,
                idle_seconds=0, reviewer=reviewer,
            )
            self.assertEqual(repeated["sources"][0]["reviewed"], 0)
            self.assertEqual(len(engine.store.list_usage()), 1)
            self.assertEqual(engine.store.list_usage()[0]["observation_summary"], "1 passed")

    def test_auto_learns_all_workspaces_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = LearningEngine(root / "home")
            manager = SkillManager(root / "home", engine)
            adapter = CodexAdapter(root / "sessions")
            for name in ("project-a", "project-b"):
                workspace = root / name
                workspace.mkdir()
                write_rollout(root / "sessions" / f"{name}.jsonl", workspace, f"session-{name}")

            def reviewer(adapter, transcript, recalls=None, timeout=None):
                return {
                    "task_id": f"task-{transcript.session_id}", "session_id": transcript.session_id,
                    "applications": [], "lesson": {
                        "statement": "Check test collection", "scope": {"when": "testing"},
                        "outcome_source": "test", "observation_summary": "passed",
                    },
                }

            result = run_auto(engine.store.root, {"codex": adapter}, None, idle_seconds=0, reviewer=reviewer)
            self.assertEqual(result["sources"][0]["synced"], 2)
            self.assertEqual(result["sources"][0]["reviewed"], 2)
            self.assertEqual(
                {usage["project"] for usage in engine.store.list_usage()},
                {str((root / "project-a").resolve()), str((root / "project-b").resolve())},
            )

    def test_explicit_workspace_limits_previously_synced_pending_reviews(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            adapters = {"codex": CodexAdapter(root / "sessions")}
            for name in ("project-a", "project-b"):
                write_rollout(root / "sessions" / f"{name}.jsonl", root / name, name)
            run_auto(home, adapters, None, idle_seconds=0, max_reviews=0)
            reviewed = []

            def reviewer(adapter, transcript, **kwargs):
                reviewed.append(transcript.session_id)
                return {"task_id": "task", "session_id": transcript.session_id, "applications": [], "lesson": None}

            run_auto(home, adapters, root / "project-a", idle_seconds=0, reviewer=reviewer)
            self.assertEqual(reviewed, ["project-a"])
            pending = automation.Store(home).pending_transcripts()
            self.assertEqual([event["payload"]["session_id"] for event in pending], ["project-b"])

    def test_auto_session_filter_does_not_review_other_active_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = LearningEngine(root / "home")
            manager = SkillManager(root / "home", engine)
            adapter = CodexAdapter(root / "sessions")
            for session in ("session-ended", "session-active"):
                write_rollout(root / "sessions" / f"{session}.jsonl", root, session)
            reviewed = []

            def reviewer(adapter, transcript, recalls=None, timeout=None):
                reviewed.append(transcript.session_id)
                return {
                    "task_id": "task-ended", "session_id": transcript.session_id,
                    "applications": [], "lesson": {
                        "statement": "Check test collection", "scope": {"when": "testing"},
                        "outcome_source": "test", "observation_summary": "passed",
                    },
                }

            result = run_auto(
                engine.store.root, {"codex": adapter}, None,
                idle_seconds=0, reviewer=reviewer, session_id="session-ended",
            )
            self.assertEqual(result["sources"][0]["synced"], 1)
            self.assertEqual(reviewed, ["session-ended"])
            self.assertEqual(len(engine.store.list_usage()), 1)

    def test_failed_review_retries_next_run_without_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = LearningEngine(root / "home")
            (engine.store.root / "setup.json").write_text('{"notifications": true}')
            runner = mock.Mock(return_value=mock.Mock(returncode=0))
            notifier = lambda home, actions: notify_actions(home, actions, runner)
            adapter = CodexAdapter(root / "sessions")
            rollout = root / "sessions" / "rollout-failure.jsonl"
            write_rollout(rollout, root, "session-failure")
            calls = []

            def reviewer(*args, **kwargs):
                calls.append(args)
                raise RuntimeError("gateway unavailable")

            first = run_auto(
                engine.store.root, {"codex": adapter}, root, idle_seconds=0, reviewer=reviewer, notifier=notifier,
            )
            self.assertEqual(len(first["sources"][0]["errors"]), 1)
            self.assertEqual(first["notification"], {"status": "sent", "actions": 1})
            second = run_auto(
                engine.store.root, {"codex": adapter}, root, idle_seconds=0, reviewer=reviewer, notifier=notifier,
            )
            self.assertEqual(second["sources"][0]["pending"], 1)
            self.assertEqual(second["sources"][0]["backoff"], 0)
            self.assertEqual(second["next"]["actions"][0]["command"], "super-rsi auto")
            self.assertEqual(second["notification"], {"status": "unchanged", "actions": 1})
            runner.assert_called_once()
            self.assertEqual(len(doctor(root / "home")["recent_failures"]), 1)
            self.assertEqual(len(calls), 2)

    def test_review_limit_rotates_failures_and_processes_new_work(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            adapter = CodexAdapter(root / "sessions")
            store = automation.Store(root / "home")
            ingest = automation.HarnessIngest(store)
            for session in ("fails-a", "fails-b", "healthy"):
                write_rollout(root / "sessions" / f"{session}.jsonl", root, session)
                ingest.sync(adapter)
            calls = []

            def reviewer(adapter, transcript, **kwargs):
                calls.append(transcript.session_id)
                if transcript.session_id.startswith("fails-"):
                    raise RuntimeError("persistent worker failure")
                return {"session_id": transcript.session_id, "task_id": "task", "applications": [], "lesson": None}

            for _ in range(5):
                run_auto(store.root, {"codex": adapter}, None, max_reviews=1, idle_seconds=0, reviewer=reviewer)
            self.assertEqual(calls, ["fails-a", "fails-b", "healthy", "fails-a", "fails-b"])

    def test_auto_skips_active_sessions_and_dry_run_does_not_call_worker(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = LearningEngine(root / "home")
            manager = SkillManager(root / "home", engine)
            adapter = CodexAdapter(root / "sessions")
            rollout = root / "sessions" / "rollout-active.jsonl"
            write_rollout(rollout, root, "session-active")
            called = []
            result = run_auto(
                engine.store.root, {"codex": adapter}, root,
                idle_seconds=600, dry_run=True,
                reviewer=lambda *args, **kwargs: called.append(args),
            )
            self.assertEqual(result["sources"][0]["synced"], 0)
            self.assertEqual(called, [])

    def test_pending_review_is_deferred_when_session_becomes_active_again(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = LearningEngine(root / "home")
            manager = SkillManager(root / "home", engine)
            adapter = CodexAdapter(root / "sessions")
            rollout = root / "sessions" / "rollout-active-again.jsonl"
            write_rollout(rollout, root, "active-again")
            engine.store.save_transcript({
                "event_id": "event_active_again", "source": "codex", "start_offset": 0, "end_offset": 100,
                "created_at": "2026-01-01T00:00:00Z",
                "payload": {
                    "source": "codex", "session_id": "active-again", "cwd": str(root),
                    "source_file": str(rollout), "turns": [{"role": "user", "text": "task"}],
                },
            })
            called = []
            result = run_auto(
                engine.store.root, {"codex": adapter}, None,
                idle_seconds=600, reviewer=lambda *args, **kwargs: called.append(args),
            )
            self.assertEqual(result["sources"][0]["synced"], 0)
            self.assertEqual(result["sources"][0]["reviewed"], 0)
            self.assertEqual(called, [])

    def test_next_actions_prioritizes_review_and_approval(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            engine = LearningEngine(Path(directory))
            manager = SkillManager(Path(directory), engine)
            engine.store.save_transcript({
                "event_id": "event_pending", "source": "codex", "start_offset": 0, "end_offset": 100,
                "created_at": "2026-01-01T00:00:00Z",
                "payload": {"source": "codex", "source_file": "pending.jsonl", "session_id": "session-pending", "turns": [{"role": "user", "text": "task"}]},
            })
            engine.store.save_lesson({
                "lesson_id": "lesson_stable", "statement": "rule", "scope": {"when": "testing"},
                "status": "stable", "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z",
            })
            actions = next_actions(engine, manager)["actions"]
            self.assertTrue(any("super-rsi auto" == item["command"] for item in actions))
            self.assertTrue(any(item["command"].startswith("super-rsi draft lesson_stable") for item in actions))

    def test_system_notification_is_deduplicated_and_rearmed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            calls = []

            def runner(command, **kwargs):
                calls.append(command)
                return mock.Mock(returncode=0)

            routine = [{"command": "super-rsi auto", "reason": "暂无人工事项"}]
            self.assertEqual(notify_actions(root, routine, runner)["status"], "unchanged")
            self.assertEqual(calls, [])
            actions = [{"command": "super-rsi draft lesson_a", "reason": "1 条 stable lesson"}]
            self.assertEqual(notify_actions(root, actions, runner)["status"], "sent")
            self.assertEqual(notify_actions(root, actions, runner)["status"], "unchanged")
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], "osascript")
            self.assertEqual(notify_actions(root, routine, runner)["status"], "cleared")
            self.assertEqual(notify_actions(root, actions, runner)["status"], "sent")
            self.assertEqual(len(calls), 2)

    def test_auto_uses_enabled_notifier(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            engine = LearningEngine(home)
            manager = SkillManager(home, engine)
            (home / "setup.json").write_text('{"notifications": true}', encoding="utf-8")
            engine.store.save_lesson({
                "lesson_id": "lesson_stable", "statement": "rule", "scope": {"when": "testing"},
                "status": "stable", "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z",
            })
            calls = []

            def notifier(notification_root, actions):
                calls.append((notification_root, actions))
                return {"status": "sent", "actions": 1}

            result = run_auto(engine.store.root, {}, None, idle_seconds=0, notifier=notifier)
            self.assertEqual(result["notification"]["status"], "sent")
            self.assertEqual(calls[0][0], home)
            self.assertTrue(calls[0][1][0]["command"].startswith("super-rsi draft"))

    def test_notification_failure_does_not_break_auto(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            engine = LearningEngine(home)
            manager = SkillManager(home, engine)
            (home / "setup.json").write_text('{"notifications": true}', encoding="utf-8")

            def notifier(notification_root, actions):
                raise RuntimeError("notification unavailable")

            result = run_auto(engine.store.root, {}, None, idle_seconds=0, notifier=notifier)
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["notification"]["status"], "failed")

    def test_dry_run_previews_eligible_logs_without_any_home_changes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            engine = LearningEngine(home)
            manager = SkillManager(home, engine)
            adapter = CodexAdapter(root / "sessions")
            write_rollout(root / "sessions" / "session-preview.jsonl", root, "session-preview")
            (home / "setup.json").write_text('{"notifications": true}')
            engine.store.save_transcript({
                "event_id": "existing_pending", "source": "codex", "start_offset": 0, "end_offset": 100,
                "created_at": "2026-01-01T00:00:00Z",
                "payload": {
                    "source": "codex", "source_file": str(root / "retired.jsonl"), "session_id": "old-session",
                    "turns": [{"role": "user", "text": "previous task"}],
                },
            })
            stale = home / "skills" / "stale"
            stale.mkdir(parents=True)
            (stale / "SKILL.md").write_text("preserve this stale skill")
            engine.store.save_revision({
                "revision_id": "revision_pending", "skill_name": "pending", "lesson_ids": [],
                "content": "pending", "status": "publishing", "candidate_hash": "candidate-hash",
                "after_hash": "candidate-hash", "created_at": "2026-01-01T00:00:00Z",
            })
            before = {
                path.relative_to(home): sha256(path.read_bytes()).hexdigest() if path.is_file() else None
                for path in home.rglob("*")
            }
            reviewer = mock.Mock(side_effect=AssertionError("preview must not review"))
            notifier = mock.Mock(side_effect=AssertionError("preview must not notify"))
            with mock.patch.object(SkillManager, "disable_invalid_skills", side_effect=AssertionError("preview must not stop skills")):
                result = run_auto(
                    engine.store.root, {"codex": adapter}, None, idle_seconds=0,
                    dry_run=True, reviewer=reviewer, notifier=notifier,
                )
            after = {
                path.relative_to(home): sha256(path.read_bytes()).hexdigest() if path.is_file() else None
                for path in home.rglob("*")
            }
            self.assertEqual(before, after)
            self.assertEqual(result["sources"][0]["synced"], 1)
            self.assertEqual(result["sources"][0]["pending"], 2)
            self.assertEqual(result["next"]["pending_reviews"], 2)
            self.assertEqual(result["sources"][0]["reviewed"], 0)
            self.assertEqual(result["notification"]["status"], "disabled")
            self.assertFalse((home / "auto.lock").exists())
            reviewer.assert_not_called()
            notifier.assert_not_called()

    def test_review_limit_does_not_count_eligible_items_as_backoff(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = LearningEngine(root / "home")
            manager = SkillManager(root / "home", engine)
            adapter = CodexAdapter(root / "sessions")
            for index in range(8):
                write_rollout(root / "sessions" / f"session-{index}.jsonl", root, f"session-{index}")
            reviewer = lambda adapter, transcript, **kwargs: {
                "task_id": transcript.session_id, "session_id": transcript.session_id,
                "applications": [], "lesson": None,
            }
            result = run_auto(
                engine.store.root, {"codex": adapter}, None, idle_seconds=0,
                max_reviews=5, reviewer=reviewer,
            )
            source = result["sources"][0]
            self.assertEqual(source["reviewed"], 5)
            self.assertEqual(source["pending"], 5)
            self.assertEqual(source["backoff"], 0)
            self.assertEqual(result["next"]["pending_reviews"], 3)

    def test_setup_and_doctor_use_custom_configuration_directories(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            kimi = root / "custom-kimi"
            claude = root / "custom-claude"
            (claude / "projects").mkdir(parents=True)
            with mock.patch.dict(os.environ, {"KIMI_CODE_HOME": str(kimi), "CLAUDE_CONFIG_DIR": str(claude)}):
                result = setup(root / "home", Path(__file__).parents[1], root, ["kimi", "claude"])
                targets = {item["harness"]: item["target"] for item in result["actions"] if item["action"] == "install_skill"}
                self.assertEqual(targets["kimi"], str(kimi / "skills" / "super-rsi"))
                self.assertEqual(targets["claude"], str(claude / "skills" / "super-rsi"))
                self.assertTrue((kimi / "config.toml").is_file())
                checks = {item["harness"]: item for item in doctor(root / "home")["checks"]}
                self.assertTrue(checks["kimi"]["skills_installed"])
                self.assertTrue(checks["claude"]["skills_installed"])
                self.assertTrue(checks["claude"]["sessions_ready"])

    def test_detects_all_supported_local_harnesses(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            for path in (
                home / ".kimi-code", home / ".codex", home / ".claude",
                home / ".config" / "opencode",
            ):
                path.mkdir(parents=True)
            original = automation.local_cli_ready
            automation.local_cli_ready = lambda name: False
            try:
                self.assertEqual(
                    detect_local_harnesses(home), ["kimi", "codex", "claude", "opencode"]
                )
            finally:
                automation.local_cli_ready = original

    def test_setup_installs_skills_and_previews_scheduler_without_global_changes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = Path(__file__).parents[1]
            original_roots = automation.SKILL_ROOTS.copy()
            automation.SKILL_ROOTS["kimi"] = root / "native-kimi"
            try:
                result = setup(
                    root / "home", project, root, ["kimi"], schedule=True,
                    dry_run=True, launch_agents_dir=root / "agents",
                )
                self.assertTrue(result["scheduler"]["dry_run"])
                self.assertFalse((root / "agents" / "com.super-rsi.auto.plist").exists())
                setup(root / "home", project, root, ["kimi"])
                self.assertTrue((root / "native-kimi" / "super-rsi" / "SKILL.md").is_file())
                with self.assertRaises(EvidenceError):
                    setup(root / "home", project, root, ["kimi"])
            finally:
                automation.SKILL_ROOTS.clear()
                automation.SKILL_ROOTS.update(original_roots)

    def test_failed_forced_setup_preserves_installed_skill(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            kimi = root / "kimi"
            installed = kimi / "skills" / "super-rsi" / "SKILL.md"
            installed.parent.mkdir(parents=True)
            installed.write_text("previous version")
            project = root / "project"
            with mock.patch.dict(os.environ, {"KIMI_CODE_HOME": str(kimi)}):
                with self.assertRaisesRegex(EvidenceError, "missing Super-RSI skill"):
                    setup(root / "home", project, root, ["kimi"], force=True)
                self.assertEqual(installed.read_text(), "previous version")
                source = project / "skills" / "super-rsi"
                source.mkdir(parents=True)
                (source / "SKILL.md").write_text("new version")
                with mock.patch("super_rsi.skills.shutil.copytree", side_effect=OSError("copy failed")):
                    with self.assertRaisesRegex(OSError, "copy failed"):
                        setup(root / "home", project, root, ["kimi"], force=True)
                self.assertEqual(installed.read_text(), "previous version")

    def test_all_install_targets_are_validated_before_replacing_any(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            kimi, claude = root / "kimi", root / "claude"
            installed = kimi / "skills" / "super-rsi" / "SKILL.md"
            installed.parent.mkdir(parents=True)
            installed.write_text("previous version")
            conflict = claude / "skills" / "super-rsi"
            conflict.parent.mkdir(parents=True)
            conflict.write_text("user file")
            with mock.patch.dict(os.environ, {"KIMI_CODE_HOME": str(kimi), "CLAUDE_CONFIG_DIR": str(claude)}):
                for preview in (True, False):
                    with self.subTest(preview=preview), self.assertRaisesRegex(EvidenceError, "expected a skill directory"):
                        setup(root / "state", None, root, ["kimi", "claude"], force=True, dry_run=preview)
                    self.assertEqual(installed.read_text(), "previous version")
                    self.assertEqual(conflict.read_text(), "user file")

    def test_setup_installs_session_end_hooks_idempotently(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = Path(__file__).parents[1]
            original_roots = automation.SKILL_ROOTS.copy()
            automation.SKILL_ROOTS["kimi"] = root / "kimi" / "skills"
            automation.SKILL_ROOTS["codex"] = root / "codex" / "skills"
            try:
                first = setup(
                    root / "home", project, root, ["kimi", "codex"], force=True,
                    reviewer="codex", fallback_reviewers=["kimi", "kimi"],
                )
                second = setup(root / "home", project, root, ["kimi", "codex"], force=True)
                self.assertEqual(first["config"]["reviewer"], "codex")
                self.assertEqual(second["config"]["reviewer"], "codex")
                self.assertEqual(first["config"]["fallback_reviewers"], ["kimi"])
                self.assertEqual(second["config"]["fallback_reviewers"], ["kimi"])
                kimi = tomllib.loads((root / "kimi" / "config.toml").read_text())
                codex = json.loads((root / "codex" / "hooks.json").read_text())
                self.assertEqual(len(kimi["hooks"]), 1)
                self.assertEqual(kimi["hooks"][0]["event"], "SessionEnd")
                self.assertEqual(len(codex["hooks"]["SessionEnd"]), 1)
                self.assertEqual(codex["hooks"]["SessionEnd"][0]["hooks"][0]["timeout"], 3)
                self.assertEqual(codex["description"], "Super-RSI session learning hooks")
                self.assertEqual(
                    codex["hooks"]["SessionEnd"][0]["hooks"][0]["statusMessage"],
                    "Super-RSI: learn ended session",
                )
                self.assertTrue(any(action.get("requires_trust") for action in first["actions"]))
                self.assertFalse(any(action.get("requires_trust") for action in second["actions"]))
            finally:
                automation.SKILL_ROOTS.clear()
                automation.SKILL_ROOTS.update(original_roots)

    def test_claude_and_opencode_hooks_install_idempotently(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            original_roots = automation.SKILL_ROOTS.copy()
            automation.SKILL_ROOTS["claude"] = root / "claude" / "skills"
            automation.SKILL_ROOTS["opencode"] = root / "opencode" / "skills"
            try:
                settings = root / "claude" / "settings.json"
                settings.parent.mkdir(parents=True)
                settings.write_text(json.dumps({"hooks": {"Notification": [{"hooks": []}]}}))
                other_plugin = root / "opencode" / "plugins" / "other.js"
                other_plugin.parent.mkdir(parents=True)
                other_plugin.write_text("export default {}\n")
                selected = ["claude", "opencode"]
                first = setup(root / "home", Path(__file__).parents[1], root, selected, force=True)
                second = setup(root / "home", Path(__file__).parents[1], root, selected, force=True)
                document = json.loads(settings.read_text())
                self.assertEqual(len(document["hooks"]["SessionEnd"]), 1)
                self.assertIn("Notification", document["hooks"])
                hook = document["hooks"]["SessionEnd"][0]["hooks"][0]
                self.assertIn("session-end --source claude", hook["command"])
                plugin = root / "opencode" / "plugins" / "super-rsi.js"
                content = plugin.read_text()
                self.assertIn('event.type !== "session.idle"', content)
                self.assertIn('"session-end", "--source", "opencode", "--data"', content)
                self.assertNotIn("__SUPER_RSI_COMMAND__", content)
                self.assertEqual(other_plugin.read_text(), "export default {}\n")
                self.assertEqual(first["config"]["sources"], selected)
                self.assertTrue(all(
                    action["action"] == "session_hook_already_installed"
                    for action in second["actions"] if action["harness"] in selected
                    and action["action"] != "install_skill"
                ))
            finally:
                automation.SKILL_ROOTS.clear()
                automation.SKILL_ROOTS.update(original_roots)

    def test_plugin_conflict_precedes_any_install_and_requires_force(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config"
            plugin = config / "opencode" / "plugins" / "super-rsi.js"
            plugin.parent.mkdir(parents=True)
            plugin.write_text("// user customization\n")
            project = Path(__file__).parents[1]
            environment = {"CLAUDE_CONFIG_DIR": str(root / "claude"), "XDG_CONFIG_HOME": str(config)}
            with mock.patch.dict(os.environ, environment):
                with self.assertRaisesRegex(EvidenceError, "--force"):
                    setup(root / "state", project, root, ["claude", "opencode"])
                self.assertEqual(plugin.read_text(), "// user customization\n")
                self.assertFalse((root / "claude").exists())
                self.assertFalse((config / "opencode" / "skills").exists())
                self.assertFalse((root / "state" / "setup.json").exists())
                setup(root / "state", project, root, ["opencode"], force=True)
                self.assertIn("SuperRSIPlugin", plugin.read_text())

    def test_setup_rejects_unknown_reviewer_before_installing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaisesRegex(EvidenceError, "unsupported reviewer"):
                setup(root / "home", Path(__file__).parents[1], root, ["kimi"], force=True, reviewer="unknown")
            self.assertFalse((root / "home" / "setup.json").exists())

    def test_setup_rejects_invalid_fallbacks_before_installing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for fallbacks in (["unknown"], "kimi", [None]):
                with self.subTest(fallbacks=fallbacks), self.assertRaisesRegex(EvidenceError, "fallback reviewers"):
                    setup(root / "home", Path(__file__).parents[1], root, ["kimi"], force=True, fallback_reviewers=fallbacks)
            self.assertFalse((root / "home" / "setup.json").exists())

    def test_session_end_launches_only_the_ended_session(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            calls = []

            class Process:
                pid = 123

            def popen(command, **kwargs):
                calls.append((command, kwargs))
                return Process()

            result = launch_session_end(root, "kimi", {
                "hook_event_name": "SessionEnd", "session_id": "session-ended",
            }, popen=popen)
            self.assertEqual(result["pid"], 123)
            command = calls[0][0]
            self.assertEqual(command[command.index("--session-id") + 1], "session-ended")
            self.assertEqual(command[command.index("--idle-seconds") + 1], "0")
            self.assertNotIn("--workspace", command)
            self.assertTrue(calls[0][1]["start_new_session"])
            with self.assertRaises(EvidenceError):
                launch_session_end(root, "kimi", {"hook_event_name": "Stop"}, popen=popen)

    def test_launchd_scans_all_sessions_and_checks_every_five_minutes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            completed = mock.Mock(returncode=0, stderr="", stdout="")
            with mock.patch.object(automation.subprocess, "run", return_value=completed) as run:
                install_launchd(root / "home", root, dry_run=False, launch_agents_dir=root / "agents")
            self.assertEqual(run.call_args_list[0].args[0][1], "bootout")
            self.assertEqual(run.call_args_list[1].args[0][1], "bootstrap")
            with (root / "agents" / "com.super-rsi.auto.plist").open("rb") as handle:
                document = plistlib.load(handle)
            self.assertEqual(document["StartInterval"], 300)
            self.assertNotIn("--workspace", document["ProgramArguments"])

    def test_launchd_uses_reviewers_found_at_setup_in_a_fresh_environment(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binaries = root / "custom bin"
            binaries.mkdir()
            for name in ("claude", "backup-kimi"):
                executable = binaries / name
                executable.write_text("#!/bin/sh\nexit 0\n")
                executable.chmod(0o755)
            environment = {
                "CLAUDE_CONFIG_DIR": str(root / "claude"), "PATH": str(binaries),
                "CLAUDE_BIN": "", "KIMI_BIN": str(binaries / "backup-kimi"),
            }
            with mock.patch.dict(os.environ, environment), mock.patch.object(
                automation.subprocess, "run", return_value=mock.Mock(returncode=0),
            ):
                result = setup(
                    root / "rsi", Path(__file__).parents[1], root, ["claude"], schedule=True,
                    launch_agents_dir=root / "agents", fallback_reviewers=["kimi"],
                )
            document = plistlib.loads(Path(result["scheduler"]["path"]).read_bytes())
            with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin", **document["EnvironmentVariables"]}, clear=True):
                adapters = automation.harnesses()
                self.assertEqual(adapters["claude"].review_command("task")[0], str(binaries / "claude"))
                self.assertEqual(adapters["kimi"].review_command("task")[0], str(binaries / "backup-kimi"))

    def test_claude_setup_schedules_log_learning(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            result = setup(
                Path(directory) / "home", Path(__file__).parents[1], Path(directory), ["claude"],
                schedule=True, dry_run=True,
            )
            self.assertEqual(result["config"]["sources"], ["claude"])
            self.assertEqual(result["scheduler"]["interval_seconds"], 300)

    def test_doctor_and_launchd_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report = doctor(root)
            self.assertEqual(
                {item["harness"] for item in report["checks"]},
                {"kimi", "codex", "claude", "opencode"},
            )
            scheduled = install_launchd(root, root, dry_run=True, launch_agents_dir=root / "agents")
            self.assertEqual(scheduled["interval_seconds"], 300)


if __name__ == "__main__":
    unittest.main()
