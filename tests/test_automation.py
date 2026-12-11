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
            self.assertEqual([item["status"] for item in error["attempts"]], ["unavailable", "invalid"])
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
                self.assertGreater(timeout, 599)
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

    def test_failed_review_uses_backoff(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = LearningEngine(root / "home")
            manager = SkillManager(root / "home", engine)
            adapter = CodexAdapter(root / "sessions")
            rollout = root / "sessions" / "rollout-failure.jsonl"
            write_rollout(rollout, root, "session-failure")
            calls = []

            def reviewer(*args, **kwargs):
                calls.append(args)
                raise RuntimeError("gateway unavailable")

            first = run_auto(
                engine.store.root, {"codex": adapter}, root, idle_seconds=0, reviewer=reviewer,
            )
            self.assertEqual(len(first["sources"][0]["errors"]), 1)
            second = run_auto(
                engine.store.root, {"codex": adapter}, root, idle_seconds=0, reviewer=reviewer,
            )
            self.assertEqual(second["sources"][0]["pending"], 0)
            self.assertEqual(second["sources"][0]["backoff"], 1)
            self.assertEqual(second["next"]["actions"][0]["command"], "super-rsi doctor")
            self.assertEqual(len(doctor(root / "home")["recent_failures"]), 1)
            self.assertEqual(len(calls), 1)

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

    def test_skill_only_harness_does_not_schedule_unsupported_log_learning(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            result = setup(
                Path(directory) / "home", Path(__file__).parents[1], Path(directory), ["claude"],
                schedule=True, dry_run=True,
            )
            self.assertEqual(result["config"]["sources"], [])
            self.assertIn("skipped", result["scheduler"])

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
