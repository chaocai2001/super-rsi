from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from super_rsi.engine import LearningEngine
from super_rsi.migration import migrate
from super_rsi.privacy import assert_public_text
from super_rsi.schema import EvidenceError


def write_record(root: Path, directory: str, record: dict, id_field: str) -> None:
    path = root / directory / f"{record[id_field]}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")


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
                "task_id": "a", "session_id": "session-a", "outcome": "success",
                "observations": [{"source": "test", "summary": "1 passed"}],
                "lesson": {"statement": "Inspect test collection", "scope": {"when": "testing"}, "observation_index": 0},
                "applications": [],
            }, project="private-project")
            lesson = first["lesson"]
            engine.recall("test", task_id="b", session_id="session-b", project="private-project")
            engine.apply_review({
                "task_id": "b", "session_id": "session-b", "outcome": "success",
                "observations": [{"source": "test", "summary": "1 passed"}],
                "applications": [{"lesson_id": lesson["lesson_id"], "observation_index": 0, "result": "helped"}],
                "lesson": None,
            }, project="private-project")
            public = engine.publicize(
                lesson["lesson_id"], "Inspect test collection in every project", {"when": "automated testing"}, "reviewer"
            )
            self.assertEqual(public["privacy_scope"], "user")
            self.assertIsNone(public["project"])
            self.assertEqual(public["status"], "stable")

    def test_legacy_json_migration_is_idempotent_and_preserves_source(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            old = root / "old"
            new = root / "new"
            old.mkdir()
            times = {
                "first": "2026-01-01T00:00:00Z", "lesson": "2026-01-01T00:01:00Z",
                "second_prediction": "2026-01-02T00:00:00Z", "second": "2026-01-02T00:01:00Z",
            }
            for task, session, created in (
                ("a", "session-a", times["first"]), ("b", "session-b", times["second"]),
            ):
                write_record(old, "observations", {
                    "observation_id": f"observation_{task}", "task_id": task, "source": "test",
                    "summary": "1 passed", "created_at": created,
                }, "observation_id")
                write_record(old, "episodes", {
                    "episode_id": f"episode_{task}", "task_id": task, "session_id": session,
                    "harness": "codex", "project": "project-a", "outcome": "success",
                    "observation_ids": [f"observation_{task}"], "created_at": created,
                }, "episode_id")
            write_record(old, "lessons", {
                "lesson_id": "lesson_a", "statement": "Inspect collection", "scope": {"when": "testing"},
                "status": "stable", "evidence_for": ["episode_a", "episode_b"], "evidence_against": [],
                "resolved_evidence_ids": [], "created_at": times["lesson"], "project": "project-a",
            }, "lesson_id")
            write_record(old, "predictions", {
                "prediction_id": "prediction_b", "task_id": "b", "session_id": "session-b", "harness": "codex",
                "project": "project-a", "goal": "testing", "recalled_lesson_ids": ["lesson_a"],
                "created_at": times["second_prediction"],
            }, "prediction_id")
            write_record(old, "applications", {
                "application_id": "application_b", "lesson_id": "lesson_a", "task_id": "b",
                "session_id": "session-b", "episode_id": "episode_b", "observation_id": "observation_b",
                "result": "helped", "outcome_source": "test", "applied_at": times["second"],
                "created_at": times["second"],
            }, "application_id")
            cursors = old / "cursors.json"
            cursors.write_text(json.dumps({"files": {"session.jsonl": {"offset": 123, "session_id": "session-b"}}}))
            before = {path.relative_to(old): path.read_bytes() for path in old.rglob("*") if path.is_file()}
            result = migrate(old, new)
            self.assertEqual(result["stable_lessons"], 1)
            self.assertEqual(result["recalls"], 1)
            self.assertEqual(LearningEngine(new).store.cursor("session.jsonl"), 123)
            repeated = migrate(old, new)
            self.assertEqual(repeated["stable_lessons"], 1)
            after = {path.relative_to(old): path.read_bytes() for path in old.rglob("*") if path.is_file()}
            self.assertEqual(after, before)


class SchemaDocumentTest(unittest.TestCase):
    def test_review_schema_is_valid_json_with_protocol_records(self) -> None:
        path = Path(__file__).parents[1] / "src" / "super_rsi" / "schemas" / "review.schema.json"
        schema = json.loads(path.read_text())
        self.assertEqual(schema["version"], 1)
        self.assertEqual(set(schema["$defs"]), {"Observation", "LessonCandidate", "Evidence"})
        condition = schema["allOf"][0]
        self.assertEqual(condition["if"]["required"], ["surprise"])
        self.assertEqual(condition["if"]["properties"]["surprise"]["minLength"], 1)
        self.assertIn("causal_hypothesis", condition["then"]["required"])
        self.assertEqual(condition["then"]["properties"]["causal_hypothesis"]["minLength"], 1)


if __name__ == "__main__":
    unittest.main()
