from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from super_rsi.engine import LearningEngine
from super_rsi.review import apply_review
from super_rsi.schema import EvidenceError


class AutomaticApplicationTest(unittest.TestCase):
    def test_recalled_lesson_application_is_recorded_automatically(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            engine = LearningEngine(Path(directory))
            first = apply_review(engine, {
                "task_id": "first", "session_id": "first-session", "outcome": "failure",
                "observations": [{"source": "test", "summary": "0 collected"}],
                "lesson": {"statement": "Inspect test collection", "scope": {"when": "testing"}, "observation_index": 0},
                "applications": [],
            })
            lesson = first["lesson"]
            engine.recall("test again", task_id="second", session_id="second-session", harness="codex")
            result = apply_review(engine, {
                "task_id": "second", "session_id": "second-session", "outcome": "success",
                "observations": [{"source": "test", "summary": "4 passed"}],
                "applications": [{"lesson_id": lesson["lesson_id"], "observation_index": 0, "result": "helped"}],
                "lesson": None,
            }, harness="codex")
            self.assertEqual(len(result["applications"]), 1)
            self.assertEqual(result["applications"][0]["recall_id"], engine.store.recalls_for_session("second-session")[0]["recall_id"])
            self.assertEqual(engine.store.get_lesson(lesson["lesson_id"])["status"], "stable")

    def test_worker_cannot_apply_unrecalled_lesson(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            engine = LearningEngine(Path(directory))
            review = {
                "task_id": "task", "session_id": "session", "outcome": "success",
                "observations": [{"source": "test", "summary": "passed"}],
                "applications": [{"lesson_id": "lesson_injected", "observation_index": 0, "result": "helped"}],
            }
            with self.assertRaises((EvidenceError, KeyError)):
                apply_review(engine, review)
            self.assertEqual(engine.store.list_episodes(), [])
            self.assertEqual(engine.store.list_evidence(), [])


if __name__ == "__main__":
    unittest.main()
