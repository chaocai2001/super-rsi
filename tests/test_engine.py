from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from super_rsi.engine import LearningEngine, calculate_lesson_status, lesson_fingerprint
from super_rsi.schema import EvidenceError


class LearningEngineTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.engine = LearningEngine(Path(self.temporary.name))

    def tearDown(self) -> None:
        self.temporary.cleanup()

    @staticmethod
    def candidate_review(session: str, source: str = "test") -> dict:
        return {
            "task_id": session, "session_id": session, "outcome": "success",
            "observations": [{"source": source, "summary": "1 passed"}],
            "lesson": {
                "statement": "Inspect test collection",
                "scope": {"when": "testing", "not_when": "tests are disabled"},
                "observation_index": 0,
            },
            "applications": [],
        }

    def legacy_lesson(self, project: str, privacy_scope: str = "project") -> dict:
        candidate = self.candidate_review("legacy")["lesson"]
        lesson = {
            "lesson_id": lesson_fingerprint(candidate["statement"], candidate["scope"]),
            "statement": candidate["statement"], "scope": candidate["scope"],
            "status": "provisional", "required_capabilities": [],
            "privacy_scope": privacy_scope, "project": project,
            "created_at": "2026-01-01T00:00:00Z",
        }
        self.engine.store.create_lesson(lesson)
        return lesson

    def lesson(self, source: str = "test", project: str = "default", capabilities=None) -> dict:
        result = self.engine.apply_review({
            "task_id": "task-a",
            "session_id": "session-a",
            "outcome": "failure",
            "surprise": "zero tests",
            "causal_hypothesis": "collection was not checked",
            "observations": [{"source": source, "summary": "collected 0"}],
            "lesson": {
                "statement": "Inspect test collection",
                "scope": {"when": "testing", "not_when": "tests are disabled"},
                "required_capabilities": capabilities or [],
                "observation_index": 0,
            },
            "applications": [],
        }, project=project)
        return result["lesson"]

    def reuse(self, lesson, task="task-b", session="session-b", source="test", result="helped") -> dict:
        recalled = self.engine.recall(
            "test collection", task_id=task, session_id=session, harness="codex",
        )
        self.assertEqual(recalled[0]["lesson_id"], lesson["lesson_id"])
        return self.engine.apply_review({
            "task_id": task,
            "session_id": session,
            "outcome": "success",
            "observations": [{"source": source, "summary": "4 passed"}],
            "applications": [{"lesson_id": lesson["lesson_id"], "observation_index": 0, "result": result}],
            "lesson": None,
        }, harness="codex")

    def test_post_hoc_log_creates_recallable_provisional_without_prediction(self) -> None:
        lesson = self.lesson()
        self.assertEqual(lesson["status"], "provisional")
        recalled = self.engine.recall("test collection")
        self.assertEqual(recalled, [{
            "lesson_id": lesson["lesson_id"],
            "statement": "Inspect test collection",
            "scope": {"when": "testing", "not_when": "tests are disabled"},
            "status": "provisional",
            "recall_mode": "provisional_hypothesis",
            "match_score": 10.0,
        }])
        self.assertEqual(self.engine.store.recalls_for_session("manual"), [])

    def test_multiple_queries_merge_by_max_score_and_record_once(self) -> None:
        lesson = self.lesson()
        queries = ["测试收集", " test collection ", "test", "test collection"]
        expected = self.engine.recall("test collection")
        actual = self.engine.recall(queries, task_id="task-b", session_id="session-b", harness="codex")
        self.assertEqual(actual, expected)
        recalls = self.engine.store.recalls_for_session("session-b")
        self.assertEqual(len(recalls), 1)
        self.assertEqual(recalls[0]["lesson_ids"], [lesson["lesson_id"]])
        self.assertEqual(recalls[0]["query"], "测试收集\ntest collection\ntest")

    def test_single_query_record_preserves_original_text(self) -> None:
        self.lesson()
        self.engine.recall(" test collection ", task_id="task-b", session_id="session-b")
        self.assertEqual(self.engine.store.recalls_for_session("session-b")[0]["query"], " test collection ")

    def test_multiple_queries_use_one_global_limit_and_max_per_lesson(self) -> None:
        base = self.lesson()
        self.engine.archive(base["lesson_id"])
        statements = {
            "lesson_a": "worker backoff",
            "lesson_b": "worker",
            "lesson_c": "parser metadata cursor",
            "lesson_d": "parser",
        }
        for lesson_id, statement in statements.items():
            self.engine.store.create_lesson({
                **base, "lesson_id": lesson_id, "statement": statement, "scope": {"when": "maintenance"},
            })
        recalled = self.engine.recall(
            ["worker backoff", "worker", "parser metadata cursor"],
            task_id="task-b", session_id="session-b",
        )
        self.assertEqual(
            [(item["lesson_id"], item["match_score"]) for item in recalled],
            [("lesson_c", 15.0), ("lesson_a", 10.0), ("lesson_b", 5.0)],
        )
        recalls = self.engine.store.recalls_for_session("session-b")
        self.assertEqual(len(recalls), 1)
        self.assertEqual(recalls[0]["lesson_ids"], ["lesson_c", "lesson_a", "lesson_b"])

    def test_query_metadata_and_exclusions_are_not_searchable(self) -> None:
        self.lesson()
        for query in ("not_when", "when", "disabled", "the and a"):
            with self.subTest(query=query):
                self.assertEqual(self.engine.recall(query), [])

    def test_score_ties_prefer_stable_then_lesson_id(self) -> None:
        lesson = self.lesson()
        for lesson_id, status in (("lesson_z", "stable"), ("lesson_b", "provisional"), ("lesson_a", "provisional")):
            self.engine.store.create_lesson({**lesson, "lesson_id": lesson_id, "status": status})
        self.engine.archive(lesson["lesson_id"])
        recalled = self.engine.recall("test collection")
        self.assertEqual([item["lesson_id"] for item in recalled], ["lesson_z", "lesson_a", "lesson_b"])

    def test_real_worker_recovery_lesson_matches_with_english_paraphrase(self) -> None:
        # Real Lesson from the 2026-12-08 database snapshot; imported into a temporary store.
        lesson = {
            "lesson_id": "lesson_6b67407ec5c228b5ef6a",
            "statement": "Do not treat a batch run's overall ok status or errors=0 as verification that a repaired worker recovered when that worker processed zero items; require a real post-repair attempt, because backoff or ineligibility can suppress both work and new errors.",
            "scope": {
                "when": "Verifying recovery of a queue-based or scheduled worker whose previous failures may be in retry backoff.",
                "not_when": "The repaired worker has a successful post-repair attempt, or zero processed items is independently confirmed to mean there was genuinely no work to perform.",
            },
            "status": "provisional",
            "required_capabilities": [],
            "privacy_scope": "project",
            "project": "/Users/mbj0593/git/super-rsi",
            "created_at": "2026-12-08T05:17:10.807786Z",
            "updated_at": "2026-12-08T05:17:10.811731Z",
        }
        self.engine.store.create_lesson(lesson)
        project = lesson["project"]
        self.assertEqual(self.engine.recall("修复后台任务后确认恢复", project=project), [])
        recalled = self.engine.recall(["修复后台任务后确认恢复", "worker repaired backoff"], project=project)
        self.assertEqual([item["lesson_id"] for item in recalled], [lesson["lesson_id"]])
        self.assertEqual(self.engine.recall("the and a", project=project), [])

    def test_external_prospective_reuse_promotes_lesson_automatically(self) -> None:
        lesson = self.lesson()
        self.reuse(lesson)
        stable = self.engine.store.get_lesson(lesson["lesson_id"])
        self.assertEqual(stable["status"], "stable")
        self.assertTrue(self.engine.metrics()["externally_supported_improvement"])
        recalls = self.engine.store.recalls_for_session("session-b")
        self.assertEqual(recalls[0]["lesson_ids"], [lesson["lesson_id"]])

    def test_self_assessment_cannot_promote(self) -> None:
        lesson = self.lesson(source="self_assessment")
        self.reuse(lesson, source="self_assessment")
        self.assertEqual(self.engine.store.get_lesson(lesson["lesson_id"])["status"], "provisional")

    def test_repeated_observations_without_recall_cannot_promote(self) -> None:
        lesson = self.lesson()
        for index in range(2):
            self.engine.apply_review({
                "task_id": f"repeat-{index}", "session_id": f"repeat-{index}", "outcome": "failure",
                "observations": [{"source": "test", "summary": "collected 0"}],
                "lesson": {
                    "statement": lesson["statement"], "scope": lesson["scope"], "observation_index": 0,
                },
                "applications": [],
            })
        self.assertEqual(len(self.engine.store.evidence_for_lesson(lesson["lesson_id"])), 3)
        self.assertEqual(self.engine.store.get_lesson(lesson["lesson_id"])["status"], "provisional")

    def test_counterexample_blocks_until_scope_is_resolved(self) -> None:
        lesson = self.lesson()
        self.reuse(lesson)
        self.reuse(lesson, task="task-c", session="session-c", result="harmed")
        self.assertEqual(self.engine.store.get_lesson(lesson["lesson_id"])["status"], "provisional")
        resolved = self.engine.resolve_counterexample(
            lesson["lesson_id"], {"when": "pytest projects with declared tests", "not_when": "collection disabled"},
        )
        self.assertEqual(resolved["status"], "stable")
        self.assertEqual(resolved["scope"], {
            "when": "pytest projects with declared tests", "not_when": "collection disabled",
        })
        self.assertEqual(self.engine.store.get_lesson(lesson["lesson_id"])["scope"], resolved["scope"])
        self.assertTrue(any(item["resolved"] for item in self.engine.store.evidence_for_lesson(lesson["lesson_id"])))

    def test_unrecalled_application_is_rejected_atomically(self) -> None:
        lesson = self.lesson()
        self.engine.recall("test", task_id="another-task", session_id="session-b")
        before = len(self.engine.store.list_episodes())
        with self.assertRaisesRegex(EvidenceError, "not recalled"):
            self.engine.apply_review({
                "task_id": "task-b", "session_id": "session-b", "outcome": "success",
                "observations": [{"source": "test", "summary": "passed"}],
                "applications": [{"lesson_id": lesson["lesson_id"], "observation_index": 0, "result": "helped"}],
            })
        self.assertEqual(len(self.engine.store.list_episodes()), before)
        self.assertEqual(self.engine.store.evidence_for_lesson(lesson["lesson_id"])[0]["result"], "observed")

    def test_project_capability_and_archived_filters(self) -> None:
        lesson = self.lesson(project="project-a", capabilities=["test"])
        self.assertEqual(self.engine.recall("test", capabilities=[], project="project-a"), [])
        self.assertEqual(self.engine.recall("test", capabilities=["test"], project="project-b"), [])
        self.assertEqual(len(self.engine.recall(
            "test", capabilities=["test"], project="project-b", include_other_projects=True,
        )), 1)
        self.engine.archive(lesson["lesson_id"])
        self.assertEqual(self.engine.recall("test", capabilities=["test"], project="project-a"), [])

    def test_same_rule_in_two_projects_keeps_separate_identity_and_recall(self) -> None:
        first = self.engine.apply_review(self.candidate_review("a"), project="project-a")["lesson"]
        second = self.engine.apply_review(self.candidate_review("b"), project="project-b")["lesson"]
        self.assertNotEqual(first["lesson_id"], second["lesson_id"])
        self.assertEqual(len(self.engine.store.list_lessons()), 2)
        for project, lesson in (("project-a", first), ("project-b", second)):
            self.assertEqual(lesson["project"], project)
            recalled = self.engine.recall("test collection", project=project)
            self.assertEqual([item["lesson_id"] for item in recalled], [lesson["lesson_id"]])

    def test_legacy_identity_is_reused_only_in_its_private_project(self) -> None:
        legacy = self.legacy_lesson("project-a")
        self.assertEqual(legacy["lesson_id"], "lesson_4e575f7dc037d542034f")
        self.engine.recall("test collection", project="project-a", task_id="a", session_id="a")
        same_project = self.engine.apply_review(self.candidate_review("a"), project="project-a")["lesson"]
        other_project = self.engine.apply_review(self.candidate_review("b"), project="project-b")["lesson"]
        self.assertEqual(same_project["lesson_id"], legacy["lesson_id"])
        self.assertNotEqual(other_project["lesson_id"], legacy["lesson_id"])
        self.assertEqual(other_project["project"], "project-b")
        self.assertEqual(self.engine.store.recalls_for_session("a")[0]["lesson_ids"], [legacy["lesson_id"]])
        self.assertEqual(len(self.engine.store.evidence_for_lesson(legacy["lesson_id"])), 1)

    def test_private_candidate_does_not_reuse_public_legacy_identity(self) -> None:
        public = self.legacy_lesson("project-a", privacy_scope="user")
        private = self.engine.apply_review(self.candidate_review("a"), project="project-a")["lesson"]
        self.assertNotEqual(private["lesson_id"], public["lesson_id"])
        self.assertEqual(private["privacy_scope"], "project")
        self.assertEqual(self.engine.store.get_lesson(public["lesson_id"])["privacy_scope"], "user")

    def test_historical_cross_project_observation_does_not_support_private_lesson(self) -> None:
        first = self.engine.apply_review(self.candidate_review("a", source="unknown"), project="project-a")
        lesson = first["lesson"]
        other = self.engine.apply_review(self.candidate_review("b"), project="project-b")
        self.engine.store.add_evidence({
            "evidence_id": "legacy-cross-project", "lesson_id": lesson["lesson_id"],
            "episode_id": other["episode"]["episode_id"], "result": "observed",
            "outcome_source": "test", "observation_summary": "1 passed",
            "created_at": other["episode"]["created_at"],
        })
        self.engine.recall("test collection", project="project-a", task_id="c", session_id="c")
        self.engine.apply_review({
            "task_id": "c", "session_id": "c", "outcome": "success",
            "observations": [{"source": "test", "summary": "1 passed"}],
            "applications": [{"lesson_id": lesson["lesson_id"], "observation_index": 0, "result": "helped"}],
            "lesson": None,
        }, project="project-a")
        self.assertEqual(self.engine.store.get_lesson(lesson["lesson_id"])["status"], "provisional")
        self.assertEqual(len(self.engine.store.evidence_for_lesson(lesson["lesson_id"])), 3)

    def test_explicit_cross_project_reuse_can_support_and_counterexample_a_lesson(self) -> None:
        lesson = self.engine.apply_review(self.candidate_review("a"), project="project-a")["lesson"]
        for project, result, expected in (("project-b", "helped", "stable"), ("project-c", "harmed", "provisional")):
            recalled = self.engine.recall(
                "test collection", project=project, include_other_projects=True,
                task_id=project, session_id=project,
            )
            self.assertEqual(recalled[0]["lesson_id"], lesson["lesson_id"])
            self.engine.apply_review({
                "task_id": project, "session_id": project, "outcome": "success",
                "observations": [{"source": "test", "summary": "external result"}],
                "applications": [{"lesson_id": lesson["lesson_id"], "observation_index": 0, "result": result}],
                "lesson": None,
            }, project=project)
            self.assertEqual(self.engine.store.get_lesson(lesson["lesson_id"])["status"], expected)

    def test_public_evidence_keeps_support_from_source_projects(self) -> None:
        lesson = {"status": "stable", "privacy_scope": "user", "project": None, "created_at": "2026-01-01T00:00:00Z"}
        observed = {
            "result": "observed", "outcome_source": "test", "resolved": False,
            "episode_session_id": "a", "episode_project": "project-a",
            "episode_created_at": "2026-01-01T00:01:00Z", "recall_id": "", "recall_created_at": None,
        }
        helped = {
            **observed, "result": "helped", "episode_session_id": "b", "episode_project": "project-b",
            "episode_created_at": "2026-01-02T00:01:00Z", "recall_id": "recall-b",
            "recall_created_at": "2026-01-02T00:00:00Z",
        }
        self.assertEqual(calculate_lesson_status(lesson, [observed, helped]), "stable")

    def test_archiving_between_preparation_and_commit_rejects_application(self) -> None:
        lesson = self.lesson()
        self.engine.recall("test collection", task_id="b", session_id="b")
        review = {
            "task_id": "b", "session_id": "b", "outcome": "success",
            "observations": [{"source": "test", "summary": "1 passed"}],
            "applications": [{"lesson_id": lesson["lesson_id"], "observation_index": 0, "result": "helped"}],
            "lesson": None,
        }
        prepare = self.engine._prepare_review
        def archive_before_commit(*args):
            prepared = prepare(*args)
            self.engine.archive(lesson["lesson_id"])
            return prepared
        episodes_before = len(self.engine.store.list_episodes())
        with mock.patch.object(self.engine, "_prepare_review", side_effect=archive_before_commit):
            with self.assertRaisesRegex(EvidenceError, "archived"):
                self.engine.apply_review(review)
        self.assertEqual(len(self.engine.store.list_episodes()), episodes_before)
        self.assertEqual(self.engine.store.get_lesson(lesson["lesson_id"])["status"], "archived")

    def test_replay_returns_persisted_legacy_lesson_despite_changed_input(self) -> None:
        legacy = self.legacy_lesson("project-a")
        self.engine.store.save_transcript({
            "event_id": "source-a", "source": "codex", "start_offset": 0, "end_offset": 100,
            "created_at": "2026-01-01T00:00:00Z",
            "payload": {
                "source": "codex", "session_id": "a", "cwd": "project-a", "source_file": "a.jsonl",
                "turns": [{"role": "user", "text": "task", "timestamp": ""}],
            },
        })
        first = self.engine.apply_review(self.candidate_review("a"), "source-a")
        replay = self.engine.apply_review({"lesson": {"statement": "different"}}, "source-a")
        self.assertTrue(replay["already_applied"])
        self.assertEqual(replay["episode"], first["episode"])
        self.assertEqual(replay["lesson"]["lesson_id"], legacy["lesson_id"])
        self.assertEqual(len(self.engine.store.list_episodes()), 1)

    def test_scoped_identity_does_not_bypass_public_rewrite_requirement(self) -> None:
        lesson = self.lesson()
        self.reuse(lesson)
        with self.assertRaisesRegex(EvidenceError, "rewritten"):
            self.engine.publicize(lesson["lesson_id"], lesson["statement"], lesson["scope"], "reviewer")


if __name__ == "__main__":
    unittest.main()
