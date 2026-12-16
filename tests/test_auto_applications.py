from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from super_rsi.automation import _review_pending
from super_rsi.engine import LearningEngine
from super_rsi.schema import EvidenceError


class AutomaticApplicationTest(unittest.TestCase):
    def test_recalled_lesson_application_is_recorded_automatically(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            engine = LearningEngine(Path(directory))
            first = engine.apply_review({
                "task_id": "first", "session_id": "first-session",
                "lesson": {"statement": "Inspect test collection", "scope": {"when": "testing"}, "outcome_source": "test", "observation_summary": "0 collected"},
                "applications": [],
            })
            lesson = first["lesson"]
            engine.recall("test again", task_id="second", session_id="second-session", harness="codex")
            result = engine.apply_review({
                "task_id": "second", "session_id": "second-session",
                "applications": [{"lesson_id": lesson["lesson_id"], "outcome_source": "test", "observation_summary": "4 passed", "result": "helped"}],
                "lesson": None,
            }, harness="codex")
            self.assertEqual(len(result["applications"]), 1)
            self.assertEqual(result["applications"][0]["recall_id"], engine.store.usage_for_session("second-session", recalled_only=True)[0]["usage_id"])
            self.assertEqual(engine.store.get_lesson(lesson["lesson_id"])["status"], "stable")

    def test_worker_cannot_apply_unrecalled_lesson(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            engine = LearningEngine(Path(directory))
            review = {
                "task_id": "task", "session_id": "session",
                "applications": [{"lesson_id": "lesson_injected", "outcome_source": "test", "observation_summary": "passed", "result": "helped"}],
            }
            with self.assertRaises((EvidenceError, KeyError)):
                engine.apply_review(review)
            self.assertEqual(engine.store.list_usage(), [])


class TranscriptApplicationTimeTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.engine = LearningEngine(Path(directory.name))
        with mock.patch("super_rsi.engine.utc_now", return_value="2026-01-01T10:00:00.000000Z"):
            self.lesson = self.engine.apply_review({
                "task_id": "first", "session_id": "first",
                "lesson": {"statement": "Check tests", "scope": {"when": "testing"},
                           "outcome_source": "test", "observation_summary": "passed"},
            })["lesson"]
        with mock.patch("super_rsi.engine.utc_now", return_value="2026-01-02T10:00:00.123456Z"):
            self.engine.recall("tests", task_id="second", session_id="second", harness="codex")

    def event(self, turns, collected="2026-01-02T10:05:00Z"):
        event = {
            "event_id": "event", "source": "codex", "start_offset": 0, "end_offset": 1,
            "created_at": collected, "payload": {
                "source": "codex", "session_id": "second", "cwd": "default", "source_file": "second.jsonl",
                "turns": [{"role": role, "text": "test result", "timestamp": stamp} for role, stamp in turns],
            },
        }
        self.engine.store.save_transcript(event)
        return event

    def review(self, **fields):
        return {
            "task_id": "second", "session_id": "second", "lesson": None,
            "applications": [{"lesson_id": self.lesson["lesson_id"], "result": "helped",
                              "outcome_source": "test", "observation_summary": "tests passed", **fields}],
        }

    def test_late_recall_excluded_from_worker_and_cannot_apply_to_old_outcome(self):
        event = self.event([
            ("tool_output", "2026-01-02T10:00:00.122Z"),
            ("tool_output", "invalid"), ("tool_output", ""), ("tool_output", "2026-01-02T10:01:00"),
            ("tool_output", "2026-01-03T10:00:00Z"),
        ])
        def reviewer(adapter, transcript, recalls, timeout):
            self.assertEqual(recalls, [])
            return self.review(evidence_turn=1)
        reviews, errors = _review_pending(
            self.engine, [event], SimpleNamespace(name="codex"), [], 10, reviewer, {},
        )
        self.assertEqual(reviews, [])
        self.assertEqual(len(errors), 1)
        self.assertEqual(self.engine.store.get_lesson(self.lesson["lesson_id"])["status"], "provisional")
        self.assertIsNone(self.engine.store.get_transcript("event")["reviewed_at"])

    def test_mixed_outcomes_require_citing_a_source_turn_after_recall(self):
        event = self.event([
            ("tool_output", "2026-01-02T18:00:00.123+08:00"),
            ("assistant", "2026-01-02T10:00:02Z"),
            ("tool_output", "2026-01-02T18:00:00.124+08:00"),
        ])
        self.assertEqual(len(self.engine.recalls_for_event(event)), 1)
        for fields in ({}, {"evidence_turn": 1}, {"evidence_turn": 2}, {"evidence_turn": 0}, {"evidence_turn": True}):
            with self.subTest(fields=fields), self.assertRaises(EvidenceError):
                self.engine.apply_review(self.review(**fields), "event")
        self.engine.apply_review(self.review(evidence_turn=3), "event")
        self.assertEqual(self.engine.store.get_lesson(self.lesson["lesson_id"])["status"], "stable")

    def test_multiple_tasks_commit_both_outcomes_in_one_review(self):
        with mock.patch("super_rsi.engine.utc_now", return_value="2026-01-02T10:02:00.000000Z"):
            self.engine.recall("tests", task_id="third", session_id="second", harness="codex")
        event = self.event([("tool_output", "2026-01-02T10:01:00Z"), ("tool_output", "2026-01-02T10:03:00Z")])
        first, last = self.engine.recalls_for_event(event)
        review = self.review(evidence_turn=1, recall_id=first["usage_id"])
        review["applications"].append({
            **review["applications"][0], "result": "harmed", "task_id": "third", "evidence_turn": 2,
        })
        with self.assertRaises(EvidenceError):
            self.engine.apply_review(review, "event")
        self.assertFalse(self.engine.store.usage_for_review("event"))
        review["applications"][1]["recall_id"] = last["usage_id"]
        result = self.engine.apply_review(review, "event")
        self.assertEqual({(a["task_id"], a["result"]) for a in result["applications"]},
                         {("second", "helped"), ("third", "harmed")})
        self.assertEqual(self.engine.store.get_lesson(self.lesson["lesson_id"])["status"], "quarantined")
        self.assertTrue(self.engine.apply_review(review, "event")["already_applied"])

    def test_recalls_require_original_harness_and_task_project(self):
        for harness, project in [("claude", "default"), ("codex", "elsewhere")]:
            with mock.patch("super_rsi.engine.utc_now", return_value="2026-01-02T10:01:00.000000Z"):
                self.engine.recall("tests", task_id="second", session_id="second", harness=harness,
                                   project=project, include_other_projects=True)
        event = self.event([("tool_output", "2026-01-02T10:02:00Z")])
        original, *others = self.engine.store.usage_for_session("second", recalled_only=True)
        self.assertEqual(self.engine.recalls_for_event(event), [original])
        for other in others:
            with self.assertRaises(EvidenceError):
                self.engine.apply_review(self.review(recall_id=other["usage_id"]), "event")
        self.engine.apply_review(self.review(recall_id=original["usage_id"]), "event")

    def test_observed_requires_timestamped_matching_external_turn(self):
        event = self.event([("user", "2026-01-02T10:01:00Z"), ("tool_output", "2026-01-02T10:02:00Z"),
                            ("tool_output", ""), ("tool_output", "2026-01-03T00:00:00Z")])
        for source, index, expected in [
            ("test", 1, "unknown"), ("user", 2, "unknown"), ("test", 3, "unknown"),
            ("tool", 4, "unknown"), ("test", 9, "unknown"), ("user", True, "unknown"),
            ("test", None, "unknown"), ("test", 2, "test"), ("user", 1, "user"),
        ]:
            with self.subTest(source=source, index=index):
                key = f"{source}-{index}"
                self.engine.store.save_transcript({**event, "event_id": key,
                    "payload": {**event["payload"], "source_file": key}})
                candidate = {"statement": f"Check {key}", "scope": {"when": "tests"},
                             "outcome_source": source, "observation_summary": "test result"}
                if index is not None:
                    candidate["evidence_turn"] = index
                self.engine.apply_review({"task_id": "second", "session_id": "second", "lesson": candidate}, key)
                self.assertEqual(self.engine.store.usage_for_review(key)[0]["outcome_source"], expected)

    def test_user_question_cannot_supply_test_support_for_promotion(self):
        self.event([("user", "2026-01-02T10:01:00Z")])
        result = self.engine.apply_review({
            "task_id": "second", "session_id": "second",
            "lesson": {"statement": "Verify collection", "scope": {"when": "collection"},
                       "outcome_source": "test", "observation_summary": "passed", "evidence_turn": 1},
        }, "event")
        key = result["lesson"]["lesson_id"]
        self.engine.recall("collection", task_id="another", session_id="another")
        self.engine.apply_review({
            "task_id": "another", "session_id": "another",
            "applications": [{"lesson_id": key, "result": "helped", "outcome_source": "test",
                              "observation_summary": "4 passed"}],
        })
        self.assertEqual(self.engine.store.get_lesson(key)["status"], "provisional")


if __name__ == "__main__":
    unittest.main()
