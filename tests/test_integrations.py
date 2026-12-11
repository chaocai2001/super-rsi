from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from super_rsi.engine import LearningEngine
from super_rsi.privacy import assert_public_text
from super_rsi.schema import EvidenceError


class IntegrationTest(unittest.TestCase):
    def test_public_lesson_rejects_paths_and_project_identity(self) -> None:
        with self.assertRaises(EvidenceError):
            assert_public_text("Read /Users/alice/private/config", "project")
        with self.assertRaises(EvidenceError):
            assert_public_text("Use the secret-project conventions", "secret-project")

    def test_publicize_requires_stable_and_creates_user_copy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            engine = LearningEngine(Path(directory))
            first = engine.apply_review({
                "task_id": "a", "session_id": "session-a",
                "lesson": {"statement": "Inspect test collection", "scope": {"when": "testing"},
                           "outcome_source": "test", "observation_summary": "1 passed"},
                "applications": [],
            }, project="private-project")
            lesson = first["lesson"]
            engine.recall("test", task_id="b", session_id="session-b", project="private-project")
            engine.apply_review({
                "task_id": "b", "session_id": "session-b",
                "applications": [{"lesson_id": lesson["lesson_id"], "result": "helped",
                                  "outcome_source": "test", "observation_summary": "1 passed"}],
                "lesson": None,
            }, project="private-project")
            public = engine.publicize(
                lesson["lesson_id"], "Inspect test collection in every project", {"when": "automated testing"}, "reviewer"
            )
            self.assertEqual(public["privacy_scope"], "user")
            self.assertIsNone(public["project"])
            self.assertEqual(public["status"], "stable")


class SchemaDocumentTest(unittest.TestCase):
    def test_review_schema_is_valid_json_with_protocol_records(self) -> None:
        path = Path(__file__).parents[1] / "src" / "super_rsi" / "schemas" / "review.schema.json"
        schema = json.loads(path.read_text())
        self.assertEqual(schema["version"], 2)
        self.assertNotIn("Observation", schema.get("$defs", {}))
        self.assertNotIn("observations", schema["properties"])
        self.assertEqual(set(schema["required"]), {"task_id", "session_id", "lesson", "applications"})
        serialized = json.dumps(schema)
        self.assertNotIn("observation_index", serialized)
        self.assertIn("observation_summary", serialized)
        self.assertIn("outcome_source", serialized)


if __name__ == "__main__":
    unittest.main()
