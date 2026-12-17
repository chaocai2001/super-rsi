from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from super_rsi.cli import build_parser, run
from super_rsi.engine import LearningEngine
from super_rsi.skills import SkillManager
from super_rsi.store import Store
from super_rsi.util import utc_now


def write_rollout(path: Path, workspace: Path, session: str, output: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    records = [
        {"type": "session_meta", "payload": {"id": session, "cwd": str(workspace.resolve())}},
        {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [
            {"type": "input_text", "text": f"verify tests in {session}"},
        ]}},
        {"type": "response_item", "timestamp": utc_now(), "payload": {"type": "function_call_output", "output": output}},
    ]
    path.write_text("\n".join(json.dumps(record) for record in records) + "\n")


class CliEndToEndTest(unittest.TestCase):
    def test_auto_excludes_its_execution_chat_and_old_pending_segment(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            sessions = root / "sessions"
            workspace = root / "workspace"
            workspace.mkdir()
            path = sessions / "learning.jsonl"
            write_rollout(path, workspace, "learning", "ready")
            from super_rsi.adapters.codex import CodexAdapter
            from super_rsi.ingest import HarnessIngest
            store = Store(home)
            HarnessIngest(store).sync(CodexAdapter(sessions))
            command = [sys.executable, "-m", "super_rsi.cli", "--home", str(home),
                       "--codex-sessions", str(sessions), "auto", "--source", "codex", "--idle-seconds", "0", "--json"]
            with path.open("a") as handle:
                handle.write(json.dumps({"type": "response_item", "payload": {
                    "type": "function_call", "name": "exec_command", "arguments": json.dumps({"cmd": f"super-rsi --home {home} auto"}),
                }}) + "\n")
            completed = subprocess.run(command, capture_output=True, text=True, env={**os.environ, "CODEX_BIN": str(root / "must-not-run")})
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            source = json.loads(completed.stdout)["sources"][0]
            self.assertEqual(source["synced"], 0)
            self.assertEqual(source["reviewed"], 0)
            self.assertEqual(len(source["skipped"]), 1)
            self.assertEqual(source["errors"], [])
            self.assertEqual(store.pending_transcripts(), [])
            self.assertEqual(store.list_lessons(), [])

    def test_internal_worker_cli_skips_learning_before_creating_home(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / "absent-home"
            environment = {**os.environ, "SUPER_RSI_WORKER": "1"}
            command = [sys.executable, "-m", "super_rsi.cli", "--home", str(home)]
            for arguments in (
                ["auto", "--json"],
                ["session-end", "--source", "codex", "--data", json.dumps({"hook_event_name": "SessionEnd", "session_id": "internal"})],
            ):
                with self.subTest(arguments=arguments):
                    completed = subprocess.run([*command, *arguments], capture_output=True, text=True, env=environment)
                    self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
                    self.assertEqual(json.loads(completed.stdout)["reason"], "internal learning worker")
                    self.assertFalse(home.exists())
            completed = subprocess.run([*command, "auto"], capture_output=True, text=True, env=environment)
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            self.assertIn("skipped: internal learning worker", completed.stdout)
            self.assertFalse(home.exists())

    def test_cli_failover_uses_three_attempts_per_worker_without_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            home.mkdir()
            sessions = root / "sessions"
            workspace = root / "workspace"
            workspace.mkdir()
            (home / "setup.json").write_text(json.dumps({
                "sources": ["codex"], "reviewer": "codex", "fallback_reviewers": ["kimi"],
            }))
            failing = root / "failed-codex"
            failing.write_text(
                f"#!{sys.executable}\n"
                "import os,sys\n"
                "assert os.environ['SUPER_RSI_WORKER']=='1'\n"
                "with open(os.environ['FAIL_COUNTER'],'a') as f: f.write('x')\n"
                "print('HTTP 503',file=sys.stderr)\n"
                "sys.exit(1)\n"
            )
            backup = root / "backup-kimi"
            backup.write_text(
                f"#!{sys.executable}\n"
                "import json,os,re,sys\n"
                "assert os.environ['SUPER_RSI_WORKER']=='1'\n"
                "session=re.search(r'# Session: ([^\\n]+)',sys.argv[-1]).group(1)\n"
                "print(json.dumps({'task_id':'task-'+session,'session_id':session,'applications':[],'lesson':None}))\n"
            )
            failing.chmod(0o755)
            backup.chmod(0o755)
            counter = root / "failed-attempts"
            environment = {
                **os.environ, "CODEX_BIN": str(failing), "KIMI_BIN": str(backup),
                "FAIL_COUNTER": str(counter), "SUPER_RSI_RETRY_BACKOFF_SECONDS": "0,0",
            }
            for session in ("session-a", "session-b"):
                write_rollout(sessions / f"{session}.jsonl", workspace, session, "1 passed")
            command = [
                sys.executable, "-m", "super_rsi.cli", "--home", str(home),
                "--codex-sessions", str(sessions), "auto", "--idle-seconds", "0", "--json",
            ]
            completed = subprocess.run(command, capture_output=True, text=True, env=environment)
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            result = json.loads(completed.stdout)
            source = result["sources"][0]
            self.assertEqual(source["reviewed"], 2)
            self.assertEqual(source["errors"], [])
            self.assertEqual(counter.read_text(), "xxxxxx")
            self.assertTrue(all(item["reviewer"] == "kimi" for item in source["reviews"]))
            for review in source["reviews"]:
                self.assertEqual([item["status"] for item in review["attempts"]], ["unavailable"] * 3 + ["ok"])
            store = Store(home)
            transcripts = [store.get_transcript(item["event_id"]) for item in source["reviews"]]
            self.assertEqual(len(transcripts), 2)
            self.assertTrue(all(item["payload"]["source"] == "codex" and item["payload"]["cwd"] == str(workspace.resolve()) for item in transcripts))
            self.assertTrue(all(item["reviewed_at"] for item in transcripts))
            self.assertEqual(store.list_usage(), [])

            write_rollout(sessions / "session-c.jsonl", workspace, "session-c", "1 passed")
            completed = subprocess.run([*command, "--no-failover"], capture_output=True, text=True, env=environment)
            self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
            self.assertEqual(Store(home).transcript_count() - len(Store(home).pending_transcripts()), 2)
            self.assertEqual(counter.read_text(), "xxxxxxxxx")
            source = json.loads(completed.stdout)["sources"][0]
            self.assertEqual(source["reviewed"], 0)
            self.assertEqual(source["fallback_reviewers"], [])
            self.assertEqual(len(source["errors"]), 1)
            pending = Store(home).pending_transcripts()
            self.assertEqual(len(pending), 1)
            self.assertIsNotNone(pending[0]["error"])
            self.assertEqual(pending[0]["retry_after"], 0)

    def test_log_recall_stable_publish_export_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            sessions = root / "sessions"
            workspace = root / "workspace"
            workspace.mkdir()
            worker = root / "fake-codex"
            worker.write_text(
                f"#!{sys.executable}\n"
                "import json,os,sys\n"
                "prompt=sys.argv[-1]\n"
                "if 'session-a' in prompt:\n"
                " review={'task_id':'task-a','session_id':'session-a','applications':[],'lesson':{'statement':'Inspect test collection','scope':{'when':'testing'},'required_capabilities':['test'],'evidence_turn':2,'outcome_source':'test','observation_summary':'collected 0'}}\n"
                "else:\n"
                " review={'task_id':'task-b','session_id':'session-b','applications':[{'lesson_id':os.environ['LESSON_ID'],'evidence_turn':2,'result':'helped','outcome_source':'test','observation_summary':'4 passed'}],'lesson':None}\n"
                "print(json.dumps(review))\n",
                encoding="utf-8",
            )
            worker.chmod(0o755)
            environment = {**os.environ, "CODEX_BIN": str(worker)}

            def call(command: str, *extra: str, data=None, env=None) -> dict:
                arguments = [
                    sys.executable, "-m", "super_rsi.cli", "--home", str(home),
                    "--codex-sessions", str(sessions), command,
                ]
                if data is not None:
                    arguments += ["--data", json.dumps(data)]
                arguments += list(extra)
                completed = subprocess.run(
                    arguments, capture_output=True, text=True, check=False, env=env or environment,
                )
                self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
                return json.loads(completed.stdout)

            write_rollout(sessions / "session-a.jsonl", workspace, "session-a", "collected 0")
            first = call("auto", "--source", "codex", "--idle-seconds", "0", "--json")
            self.assertEqual(first["sources"][0]["reviewed"], 1)
            recalled = call(
                "recall", "--query", "测试收集", "--query", "test collection", "--capability", "test", "--project", str(workspace.resolve()),
                "--task-id", "task-b", "--session-id", "session-b", "--harness", "codex",
            )
            self.assertEqual(recalled[0]["recall_mode"], "provisional_hypothesis")
            self.assertNotIn("evidence_for", recalled[0])
            lesson_id = recalled[0]["lesson_id"]

            recalls = Store(home).usage_for_session("session-b", recalled_only=True)
            self.assertEqual(len(recalls), 1)
            self.assertEqual(recalls[0]["query"], "测试收集\ntest collection")
            self.assertEqual(recalls[0]["lesson_id"], lesson_id)
            self.assertEqual(call(
                "recall", "--query", "test collection", "--capability", "test", "--project", str(workspace.resolve()),
            ), recalled)
            self.assertEqual(len(Store(home).usage_for_session("session-b", recalled_only=True)), 1)

            write_rollout(sessions / "session-b.jsonl", workspace, "session-b", "4 passed")
            second = call(
                "auto", "--source", "codex", "--idle-seconds", "0", "--json",
                env={**environment, "LESSON_ID": lesson_id},
            )
            self.assertEqual(second["sources"][0]["reviewed"], 1)
            status = call("status")
            self.assertEqual(status["learning"]["lessons"]["stable"], 1)
            self.assertTrue(status["learning"]["externally_supported_improvement"])
            self.assertTrue(status["database"].endswith("state.db"))

            candidate = call("draft", lesson_id, "--skill-name", "testing-verification")
            published = call("approve", candidate["revision_id"], "--approved-by", "test-reviewer")
            exported = call(
                "export", "testing-verification", "--harness", "codex", "--destination", str(root / "exports"),
            )
            self.assertEqual(exported["destination_hash"], published["after_hash"])
            self.assertTrue((root / "exports" / "testing-verification" / "SKILL.md").is_file())
            rollback = call("rollback", published["revision_id"], "--approved-by", "test-reviewer")
            self.assertEqual(rollback["status"], "published")
            self.assertFalse((home / "skills" / "testing-verification").exists())
            self.assertNotIn("supermemory_ready", call("doctor", "--json"))

    def test_claude_and_opencode_auto_run_end_to_end(self) -> None:
        for source in ("claude", "opencode"):
            with self.subTest(source=source), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                home = root / "home"
                session_id = f"{source}-session"
                worker = root / f"fake-{source}"
                worker.write_text(
                    f"#!{sys.executable}\n"
                    "import json,os,re,sys\n"
                    "assert os.environ['SUPER_RSI_WORKER']=='1'\n"
                    "session=re.search(r'# Session: ([^\\n]+)',sys.argv[-1]).group(1)\n"
                    "print(json.dumps({'task_id':'task-'+session,'session_id':session,'applications':[],'lesson':None}))\n"
                )
                worker.chmod(0o755)
                if source == "claude":
                    data = root / "claude"
                    path = data / "projects" / "project" / f"{session_id}.jsonl"
                    path.parent.mkdir(parents=True)
                    path.write_text(json.dumps({
                        "type": "user", "cwd": str(root.resolve()), "timestamp": "2026-12-15T10:00:00Z",
                        "message": {"role": "user", "content": "verify tests"},
                    }) + "\n")
                    option = "--claude-home"
                    environment = {**os.environ, "CLAUDE_BIN": str(worker)}
                else:
                    data = root / "opencode"
                    data.mkdir()
                    with sqlite3.connect(data / "opencode.db") as conn:
                        conn.executescript("""
                            CREATE TABLE session_v2 (id TEXT PRIMARY KEY, parent_id TEXT, title TEXT, directory TEXT, time_created INTEGER, time_updated INTEGER);
                            CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, type TEXT, seq INTEGER, time_created INTEGER, time_updated INTEGER, data TEXT);
                            CREATE TABLE session_part (message_id TEXT, session_id TEXT, ordinal INTEGER, type TEXT, call_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT);
                        """)
                        conn.execute("INSERT INTO session_v2 VALUES (?, NULL, 'task', ?, 1000, 1000)", (session_id, str(root.resolve())))
                        conn.execute("INSERT INTO session_message VALUES ('msg_user', ?, 'user', 1, 1000, 1000, '{}')", (session_id,))
                        conn.execute("INSERT INTO session_part VALUES ('msg_user', ?, 0, 'text', NULL, 1000, 1000, ?)", (
                            session_id, json.dumps({"type": "text", "text": "verify tests"}),
                        ))
                    option = "--opencode-data"
                    environment = {**os.environ, "OPENCODE_BIN": str(worker)}
                completed = subprocess.run([
                    sys.executable, "-m", "super_rsi.cli", "--home", str(home),
                    option, str(data), "auto", "--source", source, "--idle-seconds", "0", "--json",
                ], capture_output=True, text=True, env=environment)
                self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
                result = json.loads(completed.stdout)["sources"][0]
                self.assertEqual((result["source"], result["reviewer"], result["reviewed"]), (source, source, 1))
                store = Store(home)
                self.assertEqual(store.pending_transcripts(), [])
                stored = store.get_transcript(result["reviews"][0]["event_id"])
                self.assertEqual(stored["payload"]["source"], source)
                self.assertEqual(stored["payload"]["session_id"], session_id)

    def test_auto_command_calls_repair_worker_and_replay_does_not_repeat_revision(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = LearningEngine(root / "home")
            original = engine.apply_review({
                "task_id": "a", "session_id": "a", "applications": [],
                "lesson": {"statement": "Always run tests", "scope": {"when": "testing"},
                           "outcome_source": "test", "observation_summary": "1 passed"},
            })["lesson"]
            engine.recall("run tests", task_id="b", session_id="b")
            engine.apply_review({
                "task_id": "b", "session_id": "b", "lesson": None,
                "applications": [{"lesson_id": original["lesson_id"], "result": "harmed",
                                  "outcome_source": "test", "observation_summary": "tests explicitly disabled"}],
            })
            counter = root / "worker-attempts"
            worker = root / "fake-repair-codex"
            worker.write_text(
                f"#!{sys.executable}\n"
                "import json,os,sys\n"
                "assert sys.argv[-1].startswith('super-rsi review repair')\n"
                "with open(os.environ['REPAIR_COUNTER'],'a') as f:f.write('x')\n"
                "print(json.dumps({'action':'replace','reason':'limit the scope','replacement':{'statement':'Run tests only when enabled','scope':{'when':'enabled tests'}}}))\n"
            )
            worker.chmod(0o755)
            env = {**os.environ, "CODEX_BIN": str(worker), "REPAIR_COUNTER": str(counter)}
            command = [sys.executable, "-m", "super_rsi.cli", "--home", str(root / "home"),
                       "--codex-sessions", str(root / "logs"), "auto", "--source", "codex", "--json"]
            completed = subprocess.run(command, capture_output=True, text=True, env=env)
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            result = json.loads(completed.stdout)
            self.assertEqual(result["repairs"]["attempted"], 1)
            new_id = result["repairs"]["repaired"][0]["replacement_id"]
            self.assertEqual(engine.store.get_lesson(original["lesson_id"])["status"], "archived")
            self.assertEqual(engine.store.get_lesson(new_id)["status"], "provisional")
            self.assertEqual(engine.store.get_lesson(new_id)["replaces_lesson_id"], original["lesson_id"])
            again = subprocess.run(command, capture_output=True, text=True, env=env)
            self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
            self.assertEqual(json.loads(again.stdout)["repairs"]["attempted"], 0)
            self.assertEqual(counter.read_text(), "x")

    def test_manual_rule_commands_immediately_disable_managed_published_skill(self) -> None:
        for operation in ("archive-lesson", "revise"):
            with self.subTest(operation=operation), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                engine = LearningEngine(root / "home")
                lesson = engine.apply_review({
                    "task_id": "a", "session_id": "a", "applications": [],
                    "lesson": {"statement": "Run tests", "scope": {"when": "testing"},
                               "outcome_source": "test", "observation_summary": "1 passed"},
                })["lesson"]
                engine.recall("Run tests", task_id="b", session_id="b")
                engine.apply_review({
                    "task_id": "b", "session_id": "b", "lesson": None,
                    "applications": [{"lesson_id": lesson["lesson_id"], "result": "helped",
                                      "outcome_source": "test", "observation_summary": "1 passed"}],
                })
                manager = SkillManager(root / "home", engine)
                revision = manager.draft(lesson["lesson_id"], "testing")
                manager.publish(revision["revision_id"], "test-human")
                manager.export("testing", "codex", destination=root / "exports")
                args = ["--home", str(root / "home"), operation, lesson["lesson_id"]]
                if operation == "revise":
                    args += ["--data", json.dumps({"statement": "Run enabled tests", "scope": {"when": "enabled tests"}})]
                result = run(build_parser().parse_args(args))
                self.assertTrue(result["skill_stops"]["changed"])
                self.assertFalse((root / "home/skills/testing").exists())
                self.assertFalse((root / "exports/testing").exists())
                self.assertEqual(manager.store.registry()["skills"]["testing"]["state"], "disabled")
                self.assertTrue((root / "home/archive").exists())

    def test_revise_and_archive_lesson_are_real_cli_entrypoints(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = LearningEngine(root / "home")
            original = engine.apply_review({
                "task_id": "a", "session_id": "a", "applications": [],
                "lesson": {"statement": "Always run tests", "scope": {"when": "testing"},
                           "outcome_source": "test", "observation_summary": "1 passed"},
            })["lesson"]
            data = root / "replacement.json"
            data.write_text(json.dumps({
                "statement": "Run tests only when enabled", "scope": {"when": "projects with enabled tests"},
                "required_capabilities": [],
            }))
            command = [sys.executable, "-m", "super_rsi.cli", "--home", str(root / "home")]
            completed = subprocess.run([*command, "revise", original["lesson_id"], "--data", "@" + str(data)], capture_output=True, text=True)
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            revised = json.loads(completed.stdout)
            new_id = revised["lesson"]["lesson_id"]
            self.assertEqual(revised["lesson"]["status"], "provisional")
            self.assertEqual(revised["lesson"]["replaces_lesson_id"], original["lesson_id"])
            self.assertEqual(engine.store.get_lesson(original["lesson_id"])["status"], "archived")
            completed = subprocess.run([*command, "archive-lesson", new_id, "--reason", "explicit withdrawal"], capture_output=True, text=True)
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            archived = json.loads(completed.stdout)
            self.assertEqual(archived["lesson"]["status"], "archived")
            self.assertEqual(engine.recall("tests"), [])
            self.assertEqual(len(engine.store.list_lessons()), 2)

    def test_dry_run_commands_do_not_create_a_new_home(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "not-created"
            sessions = root / "sessions"
            write_rollout(sessions / "preview.jsonl", root, "preview", "1 passed")
            args = build_parser().parse_args([
                "--home", str(home), "--codex-sessions", str(sessions),
                "auto", "--source", "codex", "--dry-run", "--idle-seconds", "0",
            ])
            result = run(args)
            self.assertEqual(result["sources"][0]["synced"], 1)
            self.assertEqual(result["sources"][0]["pending"], 1)
            self.assertFalse(home.exists())
            args = build_parser().parse_args([
                "--home", str(home), "setup", "--harness", "claude", "--dry-run",
            ])
            result = run(args)
            self.assertTrue(result["dry_run"])
            self.assertFalse(home.exists())

    def test_dry_run_uses_saved_configuration_without_changing_existing_home(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            home.mkdir()
            config = {"sources": ["codex"], "reviewer": "codex", "fallback_reviewers": ["kimi"]}
            (home / "setup.json").write_text(json.dumps(config))
            sessions = root / "sessions"
            write_rollout(sessions / "preview.jsonl", root, "preview", "1 passed")
            before = {p.relative_to(home): p.read_bytes() for p in home.rglob("*") if p.is_file()}
            args = build_parser().parse_args([
                "--home", str(home), "--codex-sessions", str(sessions), "auto", "--dry-run", "--idle-seconds", "0",
            ])
            result = run(args)
            self.assertEqual(result["sources"][0]["reviewer"], "codex")
            self.assertEqual(result["sources"][0]["fallback_reviewers"], ["kimi"])
            self.assertEqual(before, {p.relative_to(home): p.read_bytes() for p in home.rglob("*") if p.is_file()})
            self.assertFalse((home / "state.db").exists())

    def test_doctor_uses_explicit_harness_directory_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = build_parser().parse_args([
                "--home", str(root / "rsi"), "--kimi-home", str(root / "kimi"),
                "--codex-sessions", str(root / "codex"), "--claude-home", str(root / "claude"),
                "--opencode-data", str(root / "opencode"), "doctor", "--json",
            ])
            self.assertTrue(all(not item["sessions_ready"] for item in run(args)["checks"]))
            for path in ("kimi/sessions", "codex", "claude/projects", "opencode/storage/session"):
                (root / path).mkdir(parents=True)
            for name in ("kimi", "claude"):
                skill = root / name / "skills" / "super-rsi" / "SKILL.md"
                skill.parent.mkdir(parents=True)
                skill.touch()
            checks = {item["harness"]: item for item in run(args)["checks"]}
            self.assertTrue(all(item["sessions_ready"] for item in checks.values()))
            self.assertTrue(all(checks[name]["skills_installed"] for name in ("kimi", "claude")))

    def test_auto_default_timeout_is_ten_minutes(self) -> None:
        args = build_parser().parse_args(["auto"])
        self.assertEqual(args.timeout_seconds, 600)

    def test_recall_accepts_repeated_query_options(self) -> None:
        args = build_parser().parse_args(["recall", "--query", "后台任务", "--query", "worker"])
        self.assertEqual(args.query, ["后台任务", "worker"])

    def test_auto_uses_saved_reviewer_and_all_log_sources(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = {
                "sources": ["kimi", "codex", "claude", "opencode"],
                "reviewer": "opencode", "fallback_reviewers": ["claude"],
            }
            (root / "setup.json").write_text(json.dumps(config))
            args = build_parser().parse_args(["--home", str(root), "auto"])
            with mock.patch("super_rsi.cli.run_auto", return_value={}) as auto:
                run(args)
            self.assertEqual(auto.call_args.args[0], root)
            self.assertEqual(set(auto.call_args.args[1]), {"kimi", "codex", "claude", "opencode"})
            self.assertEqual(auto.call_args.kwargs["review_adapter"].name, "opencode")
            self.assertEqual([item.name for item in auto.call_args.kwargs["fallback_adapters"]], ["claude"])

            args = build_parser().parse_args(["--home", str(root), "auto", "--source", "kimi"])
            with mock.patch("super_rsi.cli.run_auto", return_value={}) as auto:
                run(args)
            self.assertEqual(set(auto.call_args.args[1]), {"kimi"})
            self.assertEqual(auto.call_args.kwargs["review_adapter"].name, "opencode")

            args = build_parser().parse_args(["--home", str(root), "auto", "--reviewer", "kimi"])
            with mock.patch("super_rsi.cli.run_auto", return_value={}) as auto:
                run(args)
            self.assertEqual(auto.call_args.kwargs["review_adapter"].name, "kimi")
            self.assertEqual(json.loads((root / "setup.json").read_text()), config)

            args = build_parser().parse_args(["--home", str(root), "auto", "--no-failover"])
            with mock.patch("super_rsi.cli.run_auto", return_value={}) as auto:
                run(args)
            self.assertEqual(auto.call_args.kwargs["fallback_adapters"], [])

    def test_fallback_options_accept_order_and_explicit_disable(self) -> None:
        args = build_parser().parse_args(["auto", "--fallback-reviewer", "kimi", "--fallback-reviewer", "codex"])
        self.assertEqual(args.fallback_reviewers, ["kimi", "codex"])
        self.assertIsNone(build_parser().parse_args(["setup"]).fallback_reviewers)
        self.assertEqual(build_parser().parse_args(["setup", "--no-failover"]).fallback_reviewers, [])

    def test_auto_without_reviewer_keeps_source_specific_behavior(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            args = build_parser().parse_args(["--home", directory, "auto"])
            with mock.patch("super_rsi.cli.run_auto", return_value={}) as auto:
                run(args)
            self.assertIsNone(auto.call_args.kwargs["review_adapter"])

    def test_setup_notifications_can_be_disabled(self) -> None:
        args = build_parser().parse_args(["setup", "--no-notify"])
        self.assertFalse(args.notify)

    def test_removed_commands_are_rejected(self) -> None:
        for command in ("predict", "migrate", "restore"):
            with self.subTest(command=command), tempfile.TemporaryDirectory() as directory:
                completed = subprocess.run([
                    sys.executable, "-m", "super_rsi.cli", "--home", directory,
                    command,
                ], capture_output=True, text=True, check=False)
                self.assertEqual(completed.returncode, 2)
                self.assertIn("invalid choice", completed.stderr)


if __name__ == "__main__":
    unittest.main()
