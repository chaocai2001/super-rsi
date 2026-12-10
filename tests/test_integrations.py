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


def legacy_fixture(root: Path) -> tuple[Path, Path]:
    old, new = root / "old", root / "new"
    old.mkdir()
    for task, created in (("a", "2026-01-01T00:01:00Z"), ("b", "2026-01-02T00:01:00Z")):
        write_record(old, "observations", {
            "observation_id": f"observation_{task}", "task_id": task, "source": "test",
            "summary": "1 passed", "created_at": created,
        }, "observation_id")
        write_record(old, "episodes", {
            "episode_id": f"episode_{task}", "task_id": task, "session_id": f"session-{task}",
            "harness": "codex", "project": "project-a", "outcome": "success",
            "observation_ids": [f"observation_{task}"], "created_at": created,
        }, "episode_id")
    write_record(old, "lessons", {
        "lesson_id": "lesson_a", "statement": "Inspect collection", "scope": {"when": "testing"},
        "status": "stable", "evidence_for": ["episode_a", "episode_b"], "evidence_against": [],
        "resolved_evidence_ids": [], "created_at": "2026-01-01T00:00:00Z", "project": "project-a",
    }, "lesson_id")
    write_record(old, "predictions", {
        "prediction_id": "prediction_b", "task_id": "b", "session_id": "session-b", "harness": "codex",
        "project": "project-a", "goal": "testing", "recalled_lesson_ids": ["lesson_a"],
        "created_at": "2026-01-02T00:00:00Z",
    }, "prediction_id")
    write_record(old, "applications", {
        "application_id": "application_b", "lesson_id": "lesson_a", "task_id": "b",
        "session_id": "session-b", "episode_id": "episode_b", "observation_id": "observation_b",
        "result": "helped", "created_at": "2026-01-02T00:01:00Z",
    }, "application_id")
    return old, new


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
            self.assertEqual(result["recalled"], 1)
            self.assertEqual(LearningEngine(new).store.cursor("session.jsonl"), 123)
            repeated = migrate(old, new)
            self.assertEqual(repeated["stable_lessons"], 1)
            self.assertEqual(repeated["usage_records"], result["usage_records"])
            usages = LearningEngine(new).store.list_usage()
            self.assertEqual(len(usages), 3)
            self.assertEqual({item["result"] for item in usages}, {"recalled", "observed", "helped"})
            helped = next(item for item in usages if item["result"] == "helped")
            recalled = next(item for item in usages if item["result"] == "recalled")
            self.assertEqual(helped["recall_id"], recalled["usage_id"])
            self.assertEqual(helped["recalled_at"], times["second_prediction"])
            self.assertEqual(helped["reviewed_at"], times["second"])
            after = {path.relative_to(old): path.read_bytes() for path in old.rglob("*") if path.is_file()}
            self.assertEqual(after, before)


    def test_json_migration_does_not_invent_prospective_proof(self) -> None:
        for invalid in ("missing", "late", "wrong-session", "wrong-task", "invalid-reference"):
            with self.subTest(invalid=invalid), tempfile.TemporaryDirectory() as directory:
                old, new = legacy_fixture(Path(directory))
                prediction_file = old / "predictions" / "prediction_b.json"
                prediction = json.loads(prediction_file.read_text())
                application_file = old / "applications" / "application_b.json"
                application = json.loads(application_file.read_text())
                if invalid == "missing":
                    prediction_file.unlink()
                else:
                    if invalid == "late":
                        prediction["created_at"] = "2026-01-03T00:00:00Z"
                    elif invalid == "wrong-session":
                        prediction["session_id"] = application["session_id"] = "session-other"
                    elif invalid == "wrong-task":
                        prediction["task_id"] = application["task_id"] = "other-task"
                    else:
                        application["recall_id"] = "recall_missing"
                    prediction_file.write_text(json.dumps(prediction))
                    application_file.write_text(json.dumps(application))
                migrated = migrate(old, new)
                self.assertEqual(migrated["stable_lessons"], 0)
                application_usage = LearningEngine(new).store.get_usage("application_b")
                self.assertEqual(application_usage["result"], "helped")
                self.assertIsNone(application_usage["recalled_at"])
                if invalid == "invalid-reference":
                    self.assertEqual(application_usage["recall_id"], "legacy:recall_missing")
                else:
                    self.assertIsNone(application_usage["recall_id"])

    def test_json_migration_preserves_resolved_and_unresolved_harm(self) -> None:
        for resolved in (False, True):
            with self.subTest(resolved=resolved), tempfile.TemporaryDirectory() as directory:
                old, new = legacy_fixture(Path(directory))
                write_record(old, "observations", {
                    "observation_id": "observation_c", "task_id": "c", "source": "test",
                    "summary": "collection check harmed the task", "created_at": "2026-01-03T00:00:00Z",
                }, "observation_id")
                write_record(old, "episodes", {
                    "episode_id": "episode_c", "task_id": "c", "session_id": "session-c",
                    "harness": "codex", "project": "project-a", "outcome": "failure",
                    "observation_ids": ["observation_c"], "created_at": "2026-01-03T00:00:00Z",
                }, "episode_id")
                lesson_file = old / "lessons" / "lesson_a.json"
                lesson = json.loads(lesson_file.read_text())
                lesson["evidence_against"] = ["episode_c"]
                lesson["resolved_evidence_ids"] = ["episode_c"] if resolved else []
                lesson_file.write_text(json.dumps(lesson))
                result = migrate(old, new)
                self.assertEqual(result["stable_lessons"], int(resolved))
                harmed = next(item for item in LearningEngine(new).store.list_usage() if item["result"] == "harmed")
                self.assertEqual(harmed["resolved"], resolved)
                self.assertEqual(harmed["session_id"], "session-c")
                self.assertEqual(harmed["outcome_source"], "test")
                self.assertEqual(migrate(old, new)["usage_records"], result["usage_records"])

    def test_json_migration_expands_only_known_recalled_lessons(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            old, new = legacy_fixture(Path(directory))
            lesson = json.loads((old / "lessons" / "lesson_a.json").read_text())
            write_record(old, "lessons", {**lesson, "lesson_id": "lesson_b", "evidence_for": []}, "lesson_id")
            prediction_file = old / "predictions" / "prediction_b.json"
            prediction = json.loads(prediction_file.read_text())
            prediction["recalled_lesson_ids"] = ["lesson_a", "lesson_a", "lesson_b", "lesson_missing"]
            prediction_file.write_text(json.dumps(prediction))
            result = migrate(old, new)
            self.assertEqual(result["recalled"], 2)
            recalled = LearningEngine(new).store.usage_for_session("session-b", recalled_only=True)
            self.assertEqual({item["lesson_id"] for item in recalled}, {"lesson_a", "lesson_b"})
            self.assertEqual(len(recalled), 2)
            self.assertEqual(migrate(old, new)["usage_records"], result["usage_records"])

    def test_json_migration_preserves_review_progress_and_skill_references(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            old, new = legacy_fixture(Path(directory))
            write_record(old, "events", {
                "event_id": "event_1", "event_type": "transcript.synced", "source": "codex",
                "start_offset": 0, "end_offset": 100, "created_at": "2026-01-01T00:00:00Z",
                "payload": {"source_file": "session.jsonl", "session_id": "session-a", "cwd": "project-a",
                            "turns": [{"role": "user", "text": "task", "timestamp": ""}]},
            }, "event_id")
            write_record(old, "events", {
                "event_id": "review_1", "event_type": "review.applied", "source_event_id": "event_1",
                "episode_id": "episode_a", "created_at": "2026-01-01T00:01:00Z",
            }, "event_id")
            write_record(old, "revisions", {
                "revision_id": "revision_1", "skill_name": "testing", "lesson_ids": ["lesson_a"],
                "content": "rule", "status": "candidate", "created_at": "2026-01-03T00:00:00Z",
            }, "revision_id")
            skill = old / "skills" / "testing" / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("rule")
            (old / "registry.json").write_text(json.dumps({"skills": {"testing": {
                "current_revision": "revision_1", "locked": True,
            }}}))
            migrate(old, new)
            store = LearningEngine(new).store
            self.assertEqual(store.pending_transcripts(), [])
            self.assertEqual(store.get_transcript("event_1")["reviewed_at"], "2026-01-01T00:01:00Z")
            self.assertEqual(store.cursor("session.jsonl"), 100)
            self.assertEqual(store.usage_for_review("event_1")[0]["lesson_id"], "lesson_a")
            self.assertEqual(store.get_revision("revision_1")["lesson_ids"], ["lesson_a"])
            self.assertTrue(store.registry()["skills"]["testing"]["locked"])
            self.assertEqual((new / "skills" / "testing" / "SKILL.md").read_text(), "rule")


    def test_json_public_copy_keeps_provenance_without_polluting_source_review(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            old, new = legacy_fixture(Path(directory))
            source = json.loads((old / "lessons" / "lesson_a.json").read_text())
            write_record(old, "lessons", {
                **source, "lesson_id": "lesson_public", "statement": "Inspect collection everywhere",
                "privacy_scope": "user", "project": None, "source_lesson_id": "lesson_a",
                "public_approved_by": "reviewer", "created_at": "2026-01-03T00:00:00Z",
            }, "lesson_id")
            write_record(old, "events", {
                "event_id": "review_1", "event_type": "review.applied", "source_event_id": "event_1",
                "episode_id": "episode_a", "created_at": "2026-01-01T00:01:00Z",
            }, "event_id")
            application = json.loads((old / "applications" / "application_b.json").read_text())
            write_record(old, "applications", {
                **application, "application_id": "application_public", "lesson_id": "lesson_public",
            }, "application_id")
            migrate(old, new)
            store = LearningEngine(new).store
            self.assertEqual({item["lesson_id"] for item in store.usage_for_review("event_1")}, {"lesson_a"})
            copied = store.usage_for_review("public:lesson_public:event_1")
            self.assertEqual(len(copied), 1)
            self.assertEqual(copied[0]["source_event_id"], "event_1")
            self.assertEqual(store.get_usage("application_public")["review_id"], "public:lesson_public:episode_b")
            self.assertEqual(store.get_lesson("lesson_public")["status"], "stable")
            self.assertEqual({item["lesson_id"] for item in store.usage_for_review("episode_b")}, {"lesson_a"})


    def test_json_public_reuse_stays_in_actual_source_review(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            old, new = legacy_fixture(Path(directory))
            source = json.loads((old / "lessons" / "lesson_a.json").read_text())
            write_record(old, "lessons", {
                **source, "lesson_id": "lesson_public", "statement": "Inspect collection everywhere",
                "privacy_scope": "user", "project": None, "source_lesson_id": "lesson_a",
                "public_approved_by": "reviewer", "created_at": "2026-01-03T00:00:00Z",
            }, "lesson_id")
            write_record(old, "observations", {
                "observation_id": "observation_c", "task_id": "c", "source": "test",
                "summary": "public rule helped", "created_at": "2026-01-04T00:01:00Z",
            }, "observation_id")
            write_record(old, "episodes", {
                "episode_id": "episode_c", "task_id": "c", "session_id": "session-c",
                "harness": "codex", "project": "project-c", "outcome": "success",
                "observation_ids": ["observation_c"], "created_at": "2026-01-04T00:01:00Z",
            }, "episode_id")
            write_record(old, "predictions", {
                "prediction_id": "prediction_c", "task_id": "c", "session_id": "session-c",
                "harness": "codex", "project": "project-c", "goal": "testing",
                "recalled_lesson_ids": ["lesson_public"], "created_at": "2026-01-04T00:00:00Z",
            }, "prediction_id")
            write_record(old, "applications", {
                "application_id": "application_c", "lesson_id": "lesson_public", "task_id": "c",
                "session_id": "session-c", "episode_id": "episode_c", "observation_id": "observation_c",
                "result": "helped", "created_at": "2026-01-04T00:01:00Z",
            }, "application_id")
            write_record(old, "events", {
                "event_id": "event_c", "event_type": "transcript.synced", "source": "codex",
                "start_offset": 0, "end_offset": 100, "created_at": "2026-01-04T00:00:00Z",
                "payload": {"source_file": "session-c.jsonl", "session_id": "session-c", "cwd": "project-c",
                            "turns": [{"role": "user", "text": "task", "timestamp": ""}]},
            }, "event_id")
            write_record(old, "events", {
                "event_id": "review_c", "event_type": "review.applied", "source_event_id": "event_c",
                "episode_id": "episode_c", "created_at": "2026-01-04T00:01:00Z",
            }, "event_id")
            migrate(old, new)
            engine = LearningEngine(new)
            application = engine.store.get_usage("application_c")
            self.assertEqual(application["review_id"], "event_c")
            self.assertEqual(application["recalled_at"], "2026-01-04T00:00:00Z")
            self.assertEqual(engine.store.usage_for_review("event_c"), [application])
            replay = engine.apply_review({}, "event_c")
            self.assertTrue(replay["already_applied"])
            self.assertEqual(replay["applications"], [application])
            self.assertIsNone(replay["lesson"])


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
