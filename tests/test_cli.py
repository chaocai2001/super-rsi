from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from super_rsi.cli import build_parser, run
from super_rsi.store import Store


def write_rollout(path: Path, workspace: Path, session: str, output: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    records = [
        {"type": "session_meta", "payload": {"id": session, "cwd": str(workspace.resolve())}},
        {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [
            {"type": "input_text", "text": f"verify tests in {session}"},
        ]}},
        {"type": "response_item", "payload": {"type": "function_call_output", "output": output}},
    ]
    path.write_text("\n".join(json.dumps(record) for record in records) + "\n")


class CliEndToEndTest(unittest.TestCase):
    def test_cli_failover_uses_backup_once_per_event_and_skips_failed_primary(self) -> None:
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
                "with open(os.environ['FAIL_COUNTER'],'a') as f: f.write('x')\n"
                "print('HTTP 503',file=sys.stderr)\n"
                "sys.exit(1)\n"
            )
            backup = root / "backup-kimi"
            backup.write_text(
                f"#!{sys.executable}\n"
                "import json,re,sys\n"
                "session=re.search(r'# Session: ([^\\n]+)',sys.argv[-1]).group(1)\n"
                "print(json.dumps({'task_id':'task-'+session,'session_id':session,'outcome':'success',"
                "'observations':[{'source':'test','summary':'1 passed'}],'applications':[],'lesson':None}))\n"
            )
            failing.chmod(0o755)
            backup.chmod(0o755)
            counter = root / "failed-attempts"
            environment = {**os.environ, "CODEX_BIN": str(failing), "KIMI_BIN": str(backup), "FAIL_COUNTER": str(counter)}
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
            self.assertEqual(counter.read_text(), "x")
            self.assertTrue(all(item["reviewer"] == "kimi" for item in source["reviews"]))
            self.assertEqual(source["reviews"][0]["attempts"][0]["status"], "unavailable")
            self.assertEqual(source["reviews"][1]["attempts"][0]["status"], "skipped")
            episodes = Store(home).list_episodes()
            self.assertEqual(len(episodes), 2)
            self.assertTrue(all(item["harness"] == "codex" and item["project"] == str(workspace.resolve()) for item in episodes))

            write_rollout(sessions / "session-c.jsonl", workspace, "session-c", "1 passed")
            completed = subprocess.run([*command, "--no-failover"], capture_output=True, text=True, env=environment)
            self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
            self.assertEqual(len(Store(home).list_episodes()), 2)
            self.assertEqual(counter.read_text(), "xx")
            source = json.loads(completed.stdout)["sources"][0]
            self.assertEqual(source["reviewed"], 0)
            self.assertEqual(source["fallback_reviewers"], [])
            self.assertEqual(len(source["errors"]), 1)
            pending = Store(home).pending_transcripts()
            self.assertEqual(len(pending), 1)
            self.assertIsNotNone(pending[0]["error"])
            self.assertGreater(pending[0]["retry_after"], 0)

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
                " review={'task_id':'task-a','session_id':'session-a','outcome':'failure','surprise':'zero tests','causal_hypothesis':'collection not checked','observations':[{'source':'test','summary':'collected 0'}],'applications':[],'lesson':{'statement':'Inspect test collection','scope':{'when':'testing'},'required_capabilities':['test'],'observation_index':0}}\n"
                "else:\n"
                " review={'task_id':'task-b','session_id':'session-b','outcome':'success','observations':[{'source':'test','summary':'4 passed'}],'applications':[{'lesson_id':os.environ['LESSON_ID'],'observation_index':0,'result':'helped'}],'lesson':None}\n"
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

            recalls = Store(home).recalls_for_session("session-b")
            self.assertEqual(len(recalls), 1)
            self.assertEqual(recalls[0]["query"], "测试收集\ntest collection")
            self.assertEqual(recalls[0]["lesson_ids"], [lesson_id])
            self.assertEqual(call(
                "recall", "--query", "test collection", "--capability", "test", "--project", str(workspace.resolve()),
            ), recalled)
            self.assertEqual(len(Store(home).recalls_for_session("session-b")), 1)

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

    def test_auto_default_timeout_is_ten_minutes(self) -> None:
        args = build_parser().parse_args(["auto"])
        self.assertEqual(args.timeout_seconds, 600)

    def test_recall_accepts_repeated_query_options(self) -> None:
        args = build_parser().parse_args(["recall", "--query", "后台任务", "--query", "worker"])
        self.assertEqual(args.query, ["后台任务", "worker"])

    def test_auto_uses_saved_reviewer_and_all_log_sources(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = {"sources": ["kimi", "codex"], "reviewer": "codex", "fallback_reviewers": ["kimi"]}
            (root / "setup.json").write_text(json.dumps(config))
            args = build_parser().parse_args(["--home", str(root), "auto"])
            with mock.patch("super_rsi.cli.run_auto", return_value={}) as auto:
                run(args)
            self.assertEqual(set(auto.call_args.args[2]), {"kimi", "codex"})
            self.assertEqual(auto.call_args.kwargs["review_adapter"].name, "codex")
            self.assertEqual([item.name for item in auto.call_args.kwargs["fallback_adapters"]], ["kimi"])

            args = build_parser().parse_args(["--home", str(root), "auto", "--source", "kimi"])
            with mock.patch("super_rsi.cli.run_auto", return_value={}) as auto:
                run(args)
            self.assertEqual(set(auto.call_args.args[2]), {"kimi"})
            self.assertEqual(auto.call_args.kwargs["review_adapter"].name, "codex")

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

    def test_legacy_manual_learning_commands_are_removed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            completed = subprocess.run([
                sys.executable, "-m", "super_rsi.cli", "--home", directory,
                "predict", "--data", "{}",
            ], capture_output=True, text=True, check=False)
            self.assertEqual(completed.returncode, 2)
            self.assertIn("invalid choice", completed.stderr)


if __name__ == "__main__":
    unittest.main()
