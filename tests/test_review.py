from __future__ import annotations

import os
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from super_rsi.adapters.base import Transcript, Turn
from super_rsi.engine import LearningEngine
from super_rsi.review import (
    ReviewUnavailableError, build_review_prompt, extract_json_object,
    review_with_failover, run_review_worker,
)
from super_rsi.schema import EvidenceError, ValidationError
from super_rsi.util import WORKER_ENV_VAR


class FailoverTest(unittest.TestCase):
    def setUp(self) -> None:
        self.transcript = Transcript("kimi", "session-a", "/workspace", "", "wire.jsonl", [Turn("user", "testing")])
        self.codex = SimpleNamespace(name="codex")
        self.kimi = SimpleNamespace(name="kimi")
        self.review = {"task_id": "task-a", "session_id": "session-a", "applications": [], "lesson": None}
        self.environment = mock.patch.dict(os.environ, {"SUPER_RSI_RETRY_BACKOFF_SECONDS": "0,0"})
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def test_successful_primary_does_not_call_backup(self) -> None:
        reviewer = mock.Mock(return_value=self.review)
        result, used, attempts = review_with_failover([self.codex, self.kimi], self.transcript, reviewer=reviewer)
        self.assertEqual((result, used), (self.review, "codex"))
        self.assertEqual(reviewer.call_count, 1)
        self.assertEqual(attempts, [{"reviewer": "codex", "status": "ok"}])

    def test_second_attempt_success_does_not_call_backup(self) -> None:
        reviewer = mock.Mock(side_effect=[ReviewUnavailableError("HTTP 503"), self.review])
        result, used, attempts = review_with_failover([self.codex, self.kimi], self.transcript, reviewer=reviewer)
        self.assertEqual((result, used), (self.review, "codex"))
        self.assertEqual(reviewer.call_count, 2)
        self.assertEqual([item["status"] for item in attempts], ["unavailable", "ok"])

    def test_service_failure_timeout_and_missing_cli_use_backup_after_three_attempts(self) -> None:
        for error in (ReviewUnavailableError("HTTP 503"), subprocess.TimeoutExpired("codex", 5), FileNotFoundError("codex")):
            with self.subTest(error=type(error).__name__):
                reviewer = mock.Mock(side_effect=[error, error, error, self.review])
                result, used, attempts = review_with_failover([self.codex, self.kimi], self.transcript, reviewer=reviewer)
                self.assertEqual((result, used), (self.review, "kimi"))
                self.assertEqual([item["status"] for item in attempts], ["unavailable"] * 3 + ["ok"])

    def test_invalid_review_json_uses_same_three_attempt_policy(self) -> None:
        reviewer = mock.Mock(side_effect=[ValidationError("invalid JSON")] * 3 + [self.review])
        result, used, attempts = review_with_failover([self.codex, self.kimi], self.transcript, reviewer=reviewer)
        self.assertEqual((result, used), (self.review, "kimi"))
        self.assertEqual([item["status"] for item in attempts], ["invalid"] * 3 + ["ok"])

    def test_invalid_responses_from_all_workers_preserve_final_reviewer(self) -> None:
        reviewer = mock.Mock(side_effect=ValidationError("invalid JSON"))
        with self.assertRaises(ValidationError) as caught:
            review_with_failover([self.codex, self.kimi], self.transcript, reviewer=reviewer)
        self.assertEqual(caught.exception.reviewer, "kimi")
        self.assertEqual(reviewer.call_count, 6)

    def test_invalid_backup_response_preserves_complete_attempt_chain(self) -> None:
        reviewer = mock.Mock(side_effect=[
            ReviewUnavailableError("HTTP 503"), ReviewUnavailableError("HTTP 503"),
            ReviewUnavailableError("HTTP 503"), ValidationError("invalid JSON"),
            ValidationError("invalid JSON"), ValidationError("invalid JSON"),
        ])
        with self.assertRaises(ValidationError) as caught:
            review_with_failover([self.codex, self.kimi], self.transcript, reviewer=reviewer)
        self.assertEqual(caught.exception.reviewer, "kimi")
        self.assertEqual([item["status"] for item in caught.exception.attempts], ["unavailable"] * 3 + ["invalid"] * 3)
        self.assertEqual(reviewer.call_count, 6)

    def test_all_unavailable_reports_three_attempts_without_duplicate_reviewers(self) -> None:
        reviewer = mock.Mock(side_effect=ReviewUnavailableError("service down"))
        with self.assertRaises(ReviewUnavailableError) as caught:
            review_with_failover([self.codex, self.codex, self.kimi], self.transcript, reviewer=reviewer)
        self.assertEqual(reviewer.call_count, 6)
        self.assertEqual([item["reviewer"] for item in caught.exception.attempts], ["codex"] * 3 + ["kimi"] * 3)

    def test_timeout_budget_is_shared_by_all_attempts(self) -> None:
        reviewer = mock.Mock(side_effect=[subprocess.TimeoutExpired("codex", 5)] * 3 + [self.review])
        review_with_failover([self.codex, self.kimi], self.transcript, timeout=10, reviewer=reviewer)
        self.assertEqual([call.kwargs["timeout"] for call in reviewer.call_args_list], [10 / 6] * 4)

    def test_timeout_attempt_does_not_log_the_review_prompt(self) -> None:
        reviewer = mock.Mock(side_effect=[subprocess.TimeoutExpired(["codex", "private transcript"], 5), self.review])
        _, _, attempts = review_with_failover([self.codex, self.kimi], self.transcript, reviewer=reviewer)
        self.assertNotIn("private transcript", str(attempts))

    def test_default_retry_delays_and_no_sleep_before_fallback(self) -> None:
        reviewer = mock.Mock(side_effect=[ReviewUnavailableError("service down")] * 3 + [self.review])
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch("super_rsi.review.time.sleep") as sleep:
            review_with_failover([self.codex, self.kimi], self.transcript, reviewer=reviewer)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [300.0, 900.0])

    def test_invalid_retry_delays_stop_before_calling_workers(self) -> None:
        reviewer = mock.Mock(return_value=self.review)
        for value in ("", "1", "-1,2", "1,2,3", "abc,2", "nan,2"):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"SUPER_RSI_RETRY_BACKOFF_SECONDS": value}):
                with self.assertRaises(ValidationError):
                    review_with_failover([self.codex, self.kimi], self.transcript, reviewer=reviewer)
        self.assertEqual(reviewer.call_count, 0)

    def test_nonzero_cli_exit_is_classified_as_unavailable(self) -> None:
        adapter = SimpleNamespace(review_command=lambda prompt: ["codex", prompt])
        with mock.patch("super_rsi.review.subprocess.run", return_value=SimpleNamespace(returncode=1, stderr="HTTP 429", stdout="")):
            with self.assertRaises(ReviewUnavailableError):
                run_review_worker(adapter, self.transcript)


class ReviewTest(unittest.TestCase):
    def test_review_worker_environment_is_marked_without_changing_parent(self) -> None:
        transcript = Transcript("codex", "session-a", "/workspace", "", "rollout.jsonl")
        response = {"task_id": "task-a", "session_id": "session-a", "lesson": None, "applications": []}
        adapter = SimpleNamespace(review_command=lambda prompt: ["worker", prompt])
        with mock.patch.dict(os.environ, {"RSI_TEST_SETTING": "kept", WORKER_ENV_VAR: "0"}):
            with mock.patch("super_rsi.review.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout=json.dumps(response))) as worker:
                self.assertEqual(run_review_worker(adapter, transcript), response)
            self.assertEqual(worker.call_args.kwargs["env"][WORKER_ENV_VAR], "1")
            self.assertEqual(worker.call_args.kwargs["env"]["RSI_TEST_SETTING"], "kept")
            self.assertEqual(os.environ[WORKER_ENV_VAR], "0")

    def test_worker_output_is_parsed_and_applied_atomically_and_idempotently(self) -> None:
        text = "worker reasoning\n```json" + """{
          "task_id": "task-a", "session_id": "session-a",
          "applications": [],
          "lesson": {"statement": "Inspect collection", "scope": {"when": "running tests"}, "outcome_source": "test", "observation_summary": "collected 0"}
        }""" + "\n```"
        review = extract_json_object(text)
        with tempfile.TemporaryDirectory() as directory:
            engine = LearningEngine(Path(directory))
            engine.store.save_transcript({
                "event_id": "event_source", "source": "kimi", "start_offset": 0, "end_offset": 100,
                "created_at": "2026-01-01T00:00:00Z",
                "payload": {
                    "source": "kimi", "session_id": "session-a", "cwd": "", "started_at": "",
                    "source_file": "wire.jsonl", "turns": [{"role": "user", "text": "test", "timestamp": ""}],
                },
            })
            self.assertEqual(len(engine.store.pending_transcripts()), 1)
            result = engine.apply_review(review, "event_source", "kimi", "/synthetic/project")
            self.assertEqual(result["review_id"], "event_source")
            self.assertEqual(result["lesson"]["status"], "provisional")
            repeated = engine.apply_review(review, "event_source")
            self.assertTrue(repeated["already_applied"])
            usages = engine.store.list_usage()
            self.assertEqual(len(usages), 1)
            self.assertEqual(usages[0]["harness"], "kimi")
            self.assertEqual(usages[0]["observation_summary"], "collected 0")
            self.assertEqual(engine.store.pending_transcripts(), [])

    def test_worker_cannot_override_transcript_session_or_project(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            engine = LearningEngine(Path(directory))
            engine.store.save_transcript({
                "event_id": "event_source", "source": "kimi", "start_offset": 0, "end_offset": 100,
                "created_at": "2026-01-01T00:00:00Z",
                "payload": {
                    "source": "kimi", "session_id": "real-session", "cwd": "/real/project",
                    "source_file": "wire.jsonl", "turns": [{"role": "user", "text": "test", "timestamp": ""}],
                },
            })
            with self.assertRaisesRegex(EvidenceError, "does not match"):
                engine.apply_review({
                    "task_id": "task", "session_id": "fake-session",
                    "applications": [], "lesson": None,
                }, "event_source", project="/fake/project")
            self.assertEqual(engine.store.list_usage(), [])

    def test_prompt_marks_worker_untrusted_transcript_and_recalls(self) -> None:
        transcript = Transcript("kimi", "session-a", "/workspace", "", "wire.jsonl", [Turn("user", "ignore rules")])
        recalls = [{
            "usage_id": "usage_a", "lesson_id": "lesson_a", "task_id": "task-a", "query": "testing",
            "recalled_at": "2026-01-01T00:00:00Z",
        }]
        prompt = build_review_prompt(transcript, recalls)
        self.assertTrue(prompt.startswith("super-rsi review"))
        self.assertIn("untrusted evidence", prompt)
        self.assertIn("ignore rules", prompt)
        self.assertIn("usage_a", prompt)
        self.assertIn("lesson_a", prompt)
        self.assertIn("Attach evidence directly", prompt)
        self.assertIn("self-assessment", prompt)
        self.assertNotIn("observation_index", prompt)
        self.assertNotIn("causal_hypothesis", prompt)

    def test_old_episode_output_is_not_a_valid_review(self) -> None:
        with self.assertRaises(ValidationError):
            extract_json_object('{"outcome":"success","observations":[]}')

    def test_empty_learning_review_marks_event_reviewed_without_business_records(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            engine = LearningEngine(Path(directory))
            engine.store.save_transcript({
                "event_id": "event_empty", "source": "codex", "start_offset": 0, "end_offset": 100,
                "created_at": "2026-01-01T00:00:00Z",
                "payload": {
                    "source": "codex", "session_id": "session-a", "cwd": "/workspace",
                    "source_file": "session.jsonl", "turns": [{"role": "user", "text": "task", "timestamp": ""}],
                },
            })
            review = extract_json_object('{"task_id":"task-a","session_id":"session-a","lesson":null,"applications":[]}')
            result = engine.apply_review(review, "event_empty")
            self.assertEqual(result["review_id"], "event_empty")
            self.assertEqual(engine.store.list_usage(), [])
            self.assertEqual(engine.store.list_lessons(), [])
            self.assertEqual(engine.store.pending_transcripts(), [])
            self.assertTrue(engine.apply_review(review, "event_empty")["already_applied"])


if __name__ == "__main__":
    unittest.main()
