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


if __name__ == "__main__":
    unittest.main()
