from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from super_rsi.automation import LEARNING_SOURCES, _review_pending, harnesses
from super_rsi.cli import build_parser, run
from super_rsi.engine import LearningEngine, reuse_metrics
from super_rsi.inject import SESSION_ENV, check_recall
from super_rsi.review import bounded_recalls, build_review_prompt, transcript_from_event
from super_rsi.schema import EvidenceError
from super_rsi.search import capability_set, related_rules
from super_rsi.util import utc_now


def write(path, *rows):
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


def native_log(base, name, session, project, prompt="Inspect collection", result=None):
    now = utc_now()
    ms = int(time.time() * 1000)
    if name == "codex":
        path = base / f"rollout-{session}.jsonl"
        records = [
            {"type": "session_meta", "payload": {"id": session, "cwd": project}},
            {"type": "response_item", "timestamp": now, "payload": {"type": "message", "role": "user",
             "content": [{"type": "input_text", "text": prompt}]}},
        ]
        if result:
            records.append({"type": "response_item", "timestamp": now,
                            "payload": {"type": "function_call_output", "output": result}})
    elif name == "kimi":
        folder = base / "sessions" / "work" / session
        write(folder / "state.json", {"id": session, "cwd": project})
        path = folder / "agents/main/wire.jsonl"
        records = [{"type": "context.append_message", "time": now, "message": {"role": "user", "content": prompt}}]
        if result:
            records.append({"type": "context.append_message", "time": now,
                            "message": {"role": "tool", "content": result}})
    elif name == "claude":
        path = base / "projects/work" / f"{session}.jsonl"
        user = {"type": "user", "sessionId": session, "cwd": project, "timestamp": now,
                "message": {"role": "user", "content": prompt}}
        records = [user]
        if result:
            records.append({**user, "message": {"role": "user", "content": [
                {"type": "tool_result", "content": result}]}})
    elif name == "opencode":
        write(base / f"storage/session/work/{session}.json", {
            "id": session, "directory": project, "time": {"created": ms},
        })
        folder = base / "storage/message" / session
        write(folder / "u.json", {"id": "u", "role": "user", "text": prompt, "time": {"created": ms - 1}})
        if result:
            write(folder / "v.json", {"id": "v", "role": "assistant", "time": {"created": ms},
                  "content": [{"type": "tool", "tool": "bash", "state": {
                      "status": "completed", "input": {"command": "test"}, "output": result, "time": {"end": ms}}}]})
        return
    else:
        raise AssertionError(name)
    write(path, *records)


class InjectTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.project = str(self.base)
        self.home = self.base / "home"
        self.engine = LearningEngine(self.home)
        self.lesson = self.seed("Inspect test collection", "testing")
        self.cli = ["--home", str(self.home)]
        self.parser = build_parser()
        env = patch.dict(os.environ, {key: "" for key in [*SESSION_ENV.values(), "SUPER_RSI_SESSION_ID",
                                                          "SUPER_RSI_HARNESS", "SUPER_RSI_WORKER"]})
        env.start()
        self.addCleanup(env.stop)

    def seed(self, statement, when, project=None):
        return self.engine.apply_review({
            "session_id": "original", "task_id": "observed", "lesson": {
                "statement": statement, "scope": {"when": when, "not_when": "tests disabled"},
                "outcome_source": "test", "observation_summary": "zero collected",
            }}, project=project or self.project)["lesson"]

    def call(self, *args):
        return run(self.parser.parse_args([*self.cli, *args]))

    def tracked(self, task="check", query="测试收集"):
        return self.call("inject", query, "--task-id", task, "--harness", "claude",
                         "--session-id", "session-example", "--project", self.project)

    def test_all_harnesses_native_log_to_cli_to_review_and_stable(self):
        for name in LEARNING_SOURCES:
            with self.subTest(name=name):
                home = self.base / name
                engine = LearningEngine(home)
                engine.store.create_lesson(self.lesson)
                # Seed the same independent observation without sharing any mutable state.
                engine.store.add_usage(self.engine.store.usage_for_lesson(self.lesson["lesson_id"])[0])
                session = f"second-{name}"
                logs = self.base / f"logs-{name}"
                worker = self.base / f"worker-{name}"
                worker.write_text(f"#!{sys.executable}\n" + """
import sys, os, json, re
assert os.environ["SUPER_RSI_WORKER"] == "1"
prompt = sys.argv[-1]
assert "Inspect test collection" in prompt and "tests disabled" in prompt
usage = re.search(r'"usage_id": "([^"]+)"', prompt)[1]
turn = int(re.search(r'\\[turn (\\d+), [^\\]]+\\] TOOL OUT: 4 passed', prompt)[1])
print(json.dumps({"session_id":os.environ["TEST_SESSION"], "task_id":"task", "lesson":None,
 "applications":[{"lesson_id":os.environ["LESSON_ID"], "result":"helped", "outcome_source":"test",
                  "observation_summary":"4 passed", "recall_id":usage, "evidence_turn":turn}]}))
""")
                worker.chmod(0o755)
                env = {**os.environ, SESSION_ENV[name]: session, "TEST_SESSION": session,
                       "LESSON_ID": self.lesson["lesson_id"], f"{name.upper()}_BIN": str(worker),
                       "SUPER_RSI_RETRY_BACKOFF_SECONDS": "0,0"}
                option = {"codex": "codex-sessions", "kimi": "kimi-home",
                          "claude": "claude-home", "opencode": "opencode-data"}[name]

                def command(*args):
                    result = subprocess.run([sys.executable, "-m", "super_rsi.cli", "--home", str(home),
                                             f"--{option}", str(logs), *args], env=env,
                                            text=True, capture_output=True, timeout=15)
                    self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                    return json.loads(result.stdout)

                native_log(logs, name, session, self.project)
                args = ("inject", "测试收集", "--task-id", "task", "--require-tracking")
                first = command(*args)
                self.assertEqual((first["new_records"], first["harness"], first["project"]), (1, name, self.project))
                again = command(*args)
                self.assertEqual((again["new_records"], again["existing_records"]), (0, 1))
                self.assertEqual(first["lessons"], again["lessons"])
                native_log(logs, name, session, self.project, result="4 passed")
                review = command("auto", "--source", name, "--idle-seconds", "0", "--json")["sources"][0]
                self.assertEqual(review["reviews"][0]["applications"], 1)
                self.assertEqual(command("auto", "--source", name, "--idle-seconds", "0", "--json")["sources"][0]["reviewed"], 0)
                usage = engine.store.usage_for_session(session)
                self.assertEqual(len(usage), 2)
                self.assertEqual(usage[-1]["recall_id"], first["lessons"][0]["usage_id"])
                self.assertEqual(usage[-1]["harness"], name)
                status = command("status")["learning"]
                self.assertEqual(status["lessons"]["stable"], 1)
                self.assertEqual(status["reuse"]["externally_evaluated"], 1)
                self.assertEqual(status["reuse"]["feedback_coverage"], 1.0)

    def test_native_worker_exclusion_and_mismatched_project(self):
        for name in LEARNING_SOURCES:
            with self.subTest(name=name):
                logs = self.base / name
                option = {"codex": "codex-sessions", "kimi": "kimi-home",
                          "claude": "claude-home", "opencode": "opencode-data"}[name]
                args = (f"--{option}", str(logs), "inject", "testing", "--task-id", "t",
                        "--session-id", "worker", "--harness", name)
                native_log(logs, name, "worker", self.project, prompt="super-rsi review internal")
                self.assertEqual(self.call(*args)["mode"], "skipped")
                native_log(logs, name, "worker", self.project)
                with self.assertRaises(EvidenceError):
                    self.call(*args, "--project", "another")
        self.assertEqual(self.engine.store.usage_for_session("worker"), [])

    def test_concurrent_retries_and_task_separation(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.tracked(), range(4)))
        self.assertEqual(sum(item["new_records"] for item in results), 1)
        self.assertEqual(len({item["lessons"][0]["usage_id"] for item in results}), 1)
        self.assertEqual(self.tracked("other")["new_records"], 1)
        self.assertEqual(self.tracked(query="the and a")["matched"], 0)
        self.assertEqual(self.engine.metrics()["reuse"]["tracked_tasks"], 2)

    def test_read_only_and_wal_preserve_original(self):
        self.assertTrue(check_recall(self.home)["writable"])
        with self.engine.store.read() as connection:
            connection.execute("BEGIN")
            connection.execute("SELECT * FROM lessons").fetchall()
            self.seed("check checkpoint", "checkpoint")
            self.assertTrue((self.home / "state.db-wal").exists())
            self.assertEqual(self.call("inject", "checkpoint", "--project", self.project)["matched"], 1)
            from super_rsi.store import Store
            connect = Store._connect
            def guarded(store):
                if store.root == self.home:
                    raise PermissionError("read only")
                return connect(store)
            with patch.object(Store, "_connect", guarded):
                self.assertFalse(check_recall(self.home)["writable"])
                result = self.tracked(query="checkpoint")
                self.assertEqual((result["reason"], result["matched"]), ("database_read_only", 1))
                self.assertNotIn("usage_id", result["lessons"][0])
        self.assertEqual(self.engine.store.usage_for_session("session-example"), [])

    def test_missing_identity_is_not_reconstructed_and_strict_cli_fails(self):
        with patch.dict(os.environ, {"CODEX_THREAD_ID": "outer", "KIMI_SESSION_ID": "other"}):
            for extra in [[], ["--harness", "claude"]]:
                result = self.call("inject", "testing", "--project", self.project, "--task-id", "task", *extra)
                self.assertEqual(result["mode"], "read_only")
                self.assertIsNone(result["session_id"])
        process = subprocess.run([sys.executable, "-m", "super_rsi.cli", *self.cli, "inject", "testing",
                                  "--require-tracking"], capture_output=True)
        self.assertEqual(process.returncode, 1)
        self.assertEqual(json.loads(process.stdout)["reason"], "missing_task")
        self.assertEqual(len(self.engine.store.list_usage()), 1)

    def test_duplicates_is_read_only_and_private(self):
        self.seed("Inspect test collection twice", "other")
        self.seed("Inspect test collection", "another", "elsewhere")
        before = self.engine.store.list_usage()
        result = self.call("duplicates", "--project", self.project)
        self.assertEqual(len(result["candidates"]), 1)
        self.assertNotIn("another", str(result))
        self.assertEqual(before, self.engine.store.list_usage())
        self.assertEqual(len(self.engine.store.list_lessons()), 3)
        self.assertEqual(capability_set(["Shell", "execute-code", "CUSTOM"]), {"shell", "execute_code", "CUSTOM"})
        self.assertNotIn("terminal", capability_set(["shell"]))
        self.assertEqual(related_rules([self.lesson], "inspect test", {self.lesson["lesson_id"]}), [])

    def test_managed_blocks_are_opt_in_idempotent_and_protected(self):
        path = self.base / "AGENTS.md"
        path.write_bytes(b"original\r\n")
        args = ["setup", "--workspace", self.project]
        for name in LEARNING_SOURCES:
            args.extend(["--harness", name])
        install = [*args, "--install-recall-instructions"]
        remove = [*args, "--remove-recall-instructions"]
        self.assertEqual(len(self.call(*install, "--dry-run")["instructions"]), 2)
        self.assertEqual(path.read_bytes(), b"original\r\n")
        self.call(*install)
        self.assertTrue(all(not item["changed"] for item in self.call(*install)["instructions"]))
        claude = self.base / "CLAUDE.md"
        self.assertIn("super-rsi inject", claude.read_text())
        original = claude.read_bytes()
        claude.write_bytes(original.replace(b"task keywords", b"edited"))
        with self.assertRaises(EvidenceError):
            self.call(*remove)
        self.assertIn("super-rsi inject", path.read_text())
        claude.write_bytes(original)
        self.call(*remove)
        self.assertEqual(path.read_bytes(), b"original\r\n")

    def event(self, turns):
        payload = {"source": "claude", "session_id": "session-example", "cwd": self.project,
                   "source_file": "session.jsonl", "turns": [
                       {"role": role, "text": text, "timestamp": utc_now()} for role, text in turns]}
        event = {"event_id": "event", "source": "claude", "start_offset": 0, "end_offset": 1,
                 "created_at": utc_now(), "payload": payload}
        self.engine.store.save_transcript(event)
        return event

    def test_real_rule_text_survives_truncated_transcript_and_not_repeated(self):
        self.seed("Check discovery settings", "testing")
        self.seed("Verify collection count", "testing")
        self.tracked(query="testing")
        self.tracked(task="next", query="testing")
        event = self.event([("user", "x" * 14000), ("tool_output", "removed-output"),
                            ("assistant", "y" * 14000)])
        rows, omitted = self.engine.review_context_for_event(event)
        self.assertEqual((len(rows), omitted), (6, 0))
        prompt = build_review_prompt(transcript_from_event(event), rows)
        self.assertNotIn("removed-output", prompt)
        for row in rows:
            self.assertEqual(prompt.count(row["statement"]), 1)
            self.assertIn(row["usage_id"], prompt)
            self.assertIn(row["scope"]["not_when"], prompt)
        self.assertEqual(bounded_recalls(rows, 10), ([], 6))

    def test_auto_rejects_omitted_rule_even_with_valid_time_and_usage(self):
        self.seed("Inspect test collection over budget", "a" * 8500)
        hits = self.tracked()["lessons"]
        omitted = next(hit for hit in hits if hit["lesson_id"] != self.lesson["lesson_id"])
        event = self.event([("tool_output", "4 passed")])
        def reviewer(adapter, transcript, recalls, timeout):
            self.assertEqual([row["lesson_id"] for row in recalls], [self.lesson["lesson_id"]])
            return {"task_id": "check", "session_id": "session-example", "lesson": None,
                    "applications": [{"lesson_id": omitted["lesson_id"], "recall_id": omitted["usage_id"],
                                      "result": "helped", "outcome_source": "test", "evidence_turn": 1,
                                      "observation_summary": "4 passed"}]}
        reviews, errors = _review_pending(self.engine, [event], harnesses()["claude"], [], 10, reviewer)
        self.assertEqual(reviews, [])
        self.assertIn("not recalled", errors[0]["error"])
        self.assertEqual(self.engine.metrics()["reuse"]["with_feedback"], 0)

    def test_external_outcome_requires_nonempty_timestamped_citation_in_auto(self):
        usage = self.tracked()["lessons"][0]["usage_id"]
        event = self.event([("tool_output", "  "), ("user", "question"), ("tool_output", "4 passed")])
        review = {"task_id": "check", "session_id": "session-example", "lesson": None}
        item = {"lesson_id": self.lesson["lesson_id"], "result": "helped",
                "outcome_source": "test", "observation_summary": "4 passed"}
        for extra in [{}, {"evidence_turn": 1}, {"evidence_turn": 2}, {"evidence_turn": 4}]:
            with self.assertRaises(EvidenceError):
                self.engine.apply_review({**review, "applications": [{**item, **extra}]},
                                         event["event_id"], supplied_recalls={usage})
        self.engine.apply_review({**review, "applications": [{**item, "evidence_turn": 3}]},
                                 event["event_id"], supplied_recalls={usage})
        self.assertEqual(self.engine.metrics()["reuse"]["externally_evaluated"], 1)

    def test_metrics_ignore_inherited_or_mismatched_feedback(self):
        self.assertIsNone(self.engine.metrics()["reuse"]["feedback_coverage"])
        self.tracked()
        original = self.engine.store.usage_for_session("session-example")[0]
        feedback = {**original, "result": "helped", "outcome_source": "tool",
                    "recall_id": original["usage_id"], "usage_id": "feedback"}
        rows = [original, {**feedback, "review_id": "public:example:foo"}, {**feedback, "harness": "codex"},
                {**feedback, "project": "other"}, {**feedback, "lesson_id": "other"}]
        self.assertEqual(reuse_metrics(rows)["with_feedback"], 0)
        rows.append({**feedback, "result": "unknown"})
        self.assertEqual(reuse_metrics(rows)["externally_evaluated"], 0)
        self.assertEqual(reuse_metrics(rows + [feedback, feedback])["with_feedback"], 1)

    def test_read_only_does_not_create_source_or_swallow_corruption(self):
        missing = self.base / "missing"
        with self.assertRaises(EvidenceError):
            self.call("--home", str(missing), "inject", "worker")
        self.assertFalse(missing.exists())
        (self.home / "state.db").write_bytes(b"not SQLite")
        with self.assertRaises(sqlite3.DatabaseError):
            self.tracked()

    def test_reference_candidates_require_distinct_real_recall_for_feedback(self):
        refs = related_rules([self.lesson], "测试收集", set())
        self.assertEqual([row["statement"] for row in refs], ["Inspect test collection"])
        event = self.event([("tool_output", "4 passed")])
        prompt = build_review_prompt(transcript_from_event(event), [], references=refs)
        self.assertIn("Inspect test collection", prompt)
        self.assertNotIn(self.lesson["lesson_id"], prompt)
        application = {"lesson_id": self.lesson["lesson_id"], "result": "helped", "outcome_source": "test",
                       "observation_summary": "4 passed", "evidence_turn": 1}
        with self.assertRaises(EvidenceError):
            self.engine.apply_review({"task_id": "task", "session_id": "session-example",
                                      "applications": [application]}, event["event_id"], supplied_recalls=set())

    def test_reversed_exclusion_rules_are_only_flagged_for_inspection(self):
        a = self.seed("Exclude memory worker sessions during incremental review", "RSI reads memory")
        b = self.seed("Exclude RSI worker sessions during incremental review", "memory reads RSI")
        candidates = self.call("duplicates", "--project", self.project)["candidates"]
        self.assertEqual({row["lesson_id"] for row in candidates[0]["lessons"]},
                         {a["lesson_id"], b["lesson_id"]})
        self.assertEqual(len(self.engine.store.list_lessons()), 3)
        self.assertEqual(len(self.engine.store.list_usage()), 3)

    def test_launcher_identity_is_scoped_by_harness(self):
        for name in LEARNING_SOURCES:
            with self.subTest(name=name), patch.dict(os.environ, {
                "SUPER_RSI_HARNESS": name, "SUPER_RSI_SESSION_ID": "launcher-session",
            }):
                result = self.call("inject", "testing", "--project", self.project, "--task-id", "check")
                self.assertEqual((result["harness"], result["new_records"]), (name, 1))
        self.assertEqual(self.engine.metrics()["reuse"]["tracked_tasks"], 4)
