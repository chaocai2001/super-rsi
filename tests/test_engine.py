from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from super_rsi.automation import run_auto
from super_rsi.engine import LearningEngine, calculate_lesson_status, lesson_fingerprint
from super_rsi.schema import EvidenceError, ValidationError
from super_rsi.util import utc_now


class LearningEngineTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.engine = LearningEngine(Path(self.temporary.name))

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def history(self, lesson_id):
        return [item for item in self.engine.store.usage_for_lesson(lesson_id) if item["result"] != "recalled"]

    @staticmethod
    def candidate_review(session: str, source: str = "test") -> dict:
        return {
            "task_id": session, "session_id": session,
            "lesson": {
                "statement": "Inspect test collection",
                "scope": {"when": "testing", "not_when": "tests are disabled"},
                "outcome_source": source, "observation_summary": "1 passed",
            },
            "applications": [],
        }

    def public_lesson(self) -> dict:
        candidate = self.candidate_review("public")["lesson"]
        lesson = {
            "lesson_id": lesson_fingerprint(candidate["statement"], candidate["scope"]),
            "statement": candidate["statement"], "scope": candidate["scope"],
            "status": "provisional", "required_capabilities": [],
            "privacy_scope": "user", "project": None,
            "created_at": "2026-01-01T00:00:00Z",
        }
        self.engine.store.create_lesson(lesson)
        return lesson

    def lesson(self, source: str = "test", project: str = "default", capabilities=None) -> dict:
        result = self.engine.apply_review({
            "task_id": "task-a",
            "session_id": "session-a",
            "lesson": {
                "statement": "Inspect test collection",
                "scope": {"when": "testing", "not_when": "tests are disabled"},
                "required_capabilities": capabilities or [],
                "outcome_source": source, "observation_summary": "collected 0",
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
            "applications": [{"lesson_id": lesson["lesson_id"], "outcome_source": source, "observation_summary": "4 passed", "result": result}],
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
        self.assertEqual(self.engine.store.usage_for_session("manual", recalled_only=True), [])

    def test_multiple_queries_merge_by_max_score_and_record_each_selected_lesson_once(self) -> None:
        lesson = self.lesson()
        queries = ["测试收集", " test collection ", "test", "test collection"]
        expected = self.engine.recall("test collection")
        actual = self.engine.recall(queries, task_id="task-b", session_id="session-b", harness="codex")
        self.assertEqual(actual, expected)
        recalls = self.engine.store.usage_for_session("session-b", recalled_only=True)
        self.assertEqual(len(recalls), 1)
        self.assertEqual(recalls[0]["lesson_id"], lesson["lesson_id"])
        self.assertEqual(recalls[0]["query"], "测试收集\ntest collection\ntest")

    def test_single_query_record_preserves_original_text(self) -> None:
        self.lesson()
        self.engine.recall(" test collection ", task_id="task-b", session_id="session-b")
        self.assertEqual(self.engine.store.usage_for_session("session-b", recalled_only=True)[0]["query"], " test collection ")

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
        recalls = self.engine.store.usage_for_session("session-b", recalled_only=True)
        self.assertEqual(len(recalls), 3)
        self.assertEqual({item["lesson_id"] for item in recalls}, {"lesson_c", "lesson_a", "lesson_b"})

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
        chinese = self.engine.recall("修复后台任务后确认恢复", project=project)
        self.assertEqual([row["lesson_id"] for row in chinese], [lesson["lesson_id"]])
        self.assertLess(chinese[0]["match_score"], 0.5)
        recalled = self.engine.recall(["修复后台任务后确认恢复", "worker repaired backoff"], project=project)
        self.assertEqual([item["lesson_id"] for item in recalled], [lesson["lesson_id"]])
        self.assertEqual(self.engine.recall("the and a", project=project), [])

    def test_external_prospective_reuse_promotes_lesson_automatically(self) -> None:
        lesson = self.lesson()
        self.reuse(lesson)
        stable = self.engine.store.get_lesson(lesson["lesson_id"])
        self.assertEqual(stable["status"], "stable")
        self.assertTrue(self.engine.metrics()["externally_supported_improvement"])
        recalls = self.engine.store.usage_for_session("session-b", recalled_only=True)
        self.assertEqual(recalls[0]["lesson_id"], lesson["lesson_id"])

    def test_self_assessment_cannot_promote(self) -> None:
        lesson = self.lesson(source="self_assessment")
        self.reuse(lesson, source="self_assessment")
        self.assertEqual(self.engine.store.get_lesson(lesson["lesson_id"])["status"], "provisional")

    def test_repeated_observations_without_recall_cannot_promote(self) -> None:
        lesson = self.lesson()
        for index in range(2):
            self.engine.apply_review({
                "task_id": f"repeat-{index}", "session_id": f"repeat-{index}",
                "lesson": {
                    "statement": lesson["statement"], "scope": lesson["scope"], "outcome_source": "test", "observation_summary": "collected 0",
                },
                "applications": [],
            })
        self.assertEqual(len(self.history(lesson["lesson_id"])), 3)
        self.assertEqual(self.engine.store.get_lesson(lesson["lesson_id"])["status"], "provisional")

    def test_counterexample_quarantines_and_revision_keeps_old_history(self) -> None:
        lesson = self.lesson()
        self.reuse(lesson)
        self.reuse(lesson, task="task-c", session="session-c", result="harmed")
        old_history = self.engine.store.usage_for_lesson(lesson["lesson_id"])
        self.assertEqual(self.engine.store.get_lesson(lesson["lesson_id"])["status"], "quarantined")
        self.assertEqual(self.engine.recall("test collection"), [])
        revised = self.engine.revise(lesson["lesson_id"], {
            "statement": "Inspect declared test collection",
            "scope": {"when": "pytest projects with declared tests", "not_when": "collection disabled"},
        })
        self.assertEqual(revised["replaced_lesson"]["status"], "archived")
        self.assertEqual(revised["lesson"]["status"], "provisional")
        self.assertEqual(revised["lesson"]["replaces_lesson_id"], lesson["lesson_id"])
        self.assertEqual(self.engine.store.usage_for_lesson(lesson["lesson_id"]), old_history)
        self.assertFalse(any(item["resolved"] for item in old_history))
        new_history = self.engine.store.usage_for_lesson(revised["lesson"]["lesson_id"])
        self.assertEqual(len(new_history), 1)
        self.assertEqual(new_history[0]["outcome_source"], "unknown")

    def test_unrecalled_application_is_rejected_atomically(self) -> None:
        lesson = self.lesson()
        self.engine.recall("test", task_id="another-task", session_id="session-b")
        before = len(self.engine.store.list_usage())
        with self.assertRaisesRegex(EvidenceError, "not recalled"):
            self.engine.apply_review({
                "task_id": "task-b", "session_id": "session-b",
                "applications": [{"lesson_id": lesson["lesson_id"], "outcome_source": "test", "observation_summary": "passed", "result": "helped"}],
            })
        self.assertEqual(len(self.engine.store.list_usage()), before)
        self.assertEqual(self.history(lesson["lesson_id"])[0]["result"], "observed")

    def test_project_capability_and_archived_filters(self) -> None:
        lesson = self.lesson(project="project-a", capabilities=["test"])
        self.assertEqual(self.engine.recall("test", capabilities=[], project="project-a"), [])
        self.assertEqual(self.engine.recall("test", capabilities=["test"], project="project-b"), [])
        self.assertEqual(self.engine.recall("test", capabilities=["test"]), [])
        self.assertEqual(self.engine.recall("test", capabilities=["test"], project=None), [])
        self.assertEqual(len(self.engine.recall("test", capabilities=["test"], include_other_projects=True)), 1)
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


    def test_private_candidate_keeps_separate_public_identity(self) -> None:
        public = self.public_lesson()
        private = self.engine.apply_review(self.candidate_review("a"), project="project-a")["lesson"]
        self.assertNotEqual(private["lesson_id"], public["lesson_id"])
        self.assertEqual(private["privacy_scope"], "project")
        self.assertEqual(self.engine.store.get_lesson(public["lesson_id"])["privacy_scope"], "user")

    def test_historical_cross_project_observation_does_not_support_private_lesson(self) -> None:
        first = self.engine.apply_review(self.candidate_review("a", source="unknown"), project="project-a")
        lesson = first["lesson"]
        other = self.engine.apply_review(self.candidate_review("b"), project="project-b")
        other_usage = self.engine.store.usage_for_review(other["review_id"])[0]
        self.engine.store.add_usage({
            **other_usage, "usage_id": "cross-project", "lesson_id": lesson["lesson_id"],
        })
        self.engine.recall("test collection", project="project-a", task_id="c", session_id="c")
        self.engine.apply_review({
            "task_id": "c", "session_id": "c",
            "applications": [{"lesson_id": lesson["lesson_id"], "outcome_source": "test", "observation_summary": "1 passed", "result": "helped"}],
            "lesson": None,
        }, project="project-a")
        self.assertEqual(self.engine.store.get_lesson(lesson["lesson_id"])["status"], "provisional")
        self.assertEqual(len(self.history(lesson["lesson_id"])), 3)

    def test_explicit_cross_project_reuse_can_support_and_counterexample_a_lesson(self) -> None:
        lesson = self.engine.apply_review(self.candidate_review("a"), project="project-a")["lesson"]
        for project, result, expected in (("project-b", "helped", "stable"), ("project-c", "harmed", "quarantined")):
            recalled = self.engine.recall(
                "test collection", project=project, include_other_projects=True,
                task_id=project, session_id=project,
            )
            self.assertEqual(recalled[0]["lesson_id"], lesson["lesson_id"])
            self.engine.apply_review({
                "task_id": project, "session_id": project,
                "applications": [{"lesson_id": lesson["lesson_id"], "outcome_source": "test", "observation_summary": "external result", "result": result}],
                "lesson": None,
            }, project=project)
            self.assertEqual(self.engine.store.get_lesson(lesson["lesson_id"])["status"], expected)

    def test_public_usage_keeps_support_from_source_projects(self) -> None:
        lesson = {"status": "stable", "privacy_scope": "user", "project": None, "created_at": "2026-01-01T00:00:00Z"}
        observed = {
            "result": "observed", "outcome_source": "test", "resolved": False,
            "session_id": "a", "project": "project-a",
            "reviewed_at": "2026-01-01T00:01:00Z", "recall_id": "", "recalled_at": None,
        }
        helped = {
            **observed, "result": "helped", "session_id": "b", "project": "project-b",
            "reviewed_at": "2026-01-02T00:01:00Z", "recall_id": "recall-b",
            "recalled_at": "2026-01-02T00:00:00Z",
        }
        self.assertEqual(calculate_lesson_status(lesson, [observed, helped]), "stable")

    def test_archiving_between_preparation_and_commit_keeps_inflight_result(self) -> None:
        lesson = self.lesson()
        self.engine.recall("test collection", task_id="b", session_id="b")
        review = {
            "task_id": "b", "session_id": "b",
            "applications": [{"lesson_id": lesson["lesson_id"], "outcome_source": "test", "observation_summary": "1 passed", "result": "helped"}],
            "lesson": None,
        }
        prepare = self.engine._prepare_review
        def archive_before_commit(*args):
            prepared = prepare(*args)
            self.engine.archive(lesson["lesson_id"])
            return prepared
        usages_before = len(self.engine.store.list_usage())
        with mock.patch.object(self.engine, "_prepare_review", side_effect=archive_before_commit):
            self.engine.apply_review(review)
        self.assertEqual(len(self.engine.store.list_usage()), usages_before + 1)
        self.assertEqual(self.engine.store.get_lesson(lesson["lesson_id"])["status"], "archived")

    def test_replay_returns_persisted_lesson_despite_changed_input(self) -> None:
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
        self.assertEqual(replay["review_id"], first["review_id"])
        self.assertEqual(replay["lesson"]["lesson_id"], first["lesson"]["lesson_id"])
        self.assertEqual(len(self.engine.store.list_usage()), 1)

    def test_recall_with_no_matches_leaves_no_usage_record(self) -> None:
        self.lesson()
        self.assertEqual(self.engine.recall("unrelated", task_id="b", session_id="b"), [])
        self.assertEqual(self.engine.store.usage_for_session("b"), [])

    def test_query_can_run_while_another_connection_holds_a_write_transaction(self) -> None:
        lesson = self.lesson()
        original_connect = self.engine.store._connect
        def connect():
            connection = original_connect()
            connection.execute("PRAGMA busy_timeout = 50")
            return connection
        with original_connect() as writer:
            writer.execute("BEGIN IMMEDIATE")
            with mock.patch.object(self.engine.store, "_connect", side_effect=connect):
                self.assertEqual(self.engine.recall("test")[0]["lesson_id"], lesson["lesson_id"])
            writer.rollback()

    def test_recorded_recall_rechecks_rules_disabled_after_selection(self) -> None:
        lesson = self.lesson()
        original = self.engine.store.recall_lessons
        def candidates(*args):
            selected = original(*args)
            self.engine.archive(lesson["lesson_id"])
            return selected
        with mock.patch.object(self.engine.store, "recall_lessons", side_effect=candidates):
            self.assertEqual(self.engine.recall("test", task_id="b", session_id="b"), [])
        self.assertEqual(self.engine.store.usage_for_session("b"), [])

    def test_next_repair_uses_filtered_candidates_without_reading_all_lessons(self) -> None:
        lesson = self.lesson()
        lesson["status"] = "quarantined"
        self.engine.store.save_lesson(lesson)
        with mock.patch.object(self.engine.store, "list_lessons", side_effect=AssertionError("full scan")):
            self.assertEqual(self.engine.next_repair()["lesson_id"], lesson["lesson_id"])

    def test_one_recall_retains_each_later_result_in_the_same_session(self) -> None:
        lesson = self.lesson()
        self.engine.recall("test collection", task_id="b", session_id="b")
        recall = self.engine.store.usage_for_session("b", recalled_only=True)[0]
        for result in ("helped", "harmed"):
            self.engine.apply_review({
                "task_id": "b", "session_id": "b", "lesson": None,
                "applications": [{
                    "lesson_id": lesson["lesson_id"], "recall_id": recall["usage_id"],
                    "result": result, "outcome_source": "test", "observation_summary": result,
                }],
            })
        history = self.engine.store.usage_for_session("b")
        self.assertEqual([item["result"] for item in history], ["recalled", "helped", "harmed"])
        self.assertTrue(all(item["recall_id"] == recall["usage_id"] for item in history[1:]))
        self.assertEqual(self.engine.store.get_lesson(lesson["lesson_id"])["status"], "quarantined")

    def test_conflicting_results_in_one_review_are_rejected_atomically(self) -> None:
        lesson = self.lesson()
        self.engine.recall("test collection", task_id="b", session_id="b")
        before = self.engine.store.list_usage()
        with self.assertRaisesRegex(ValidationError, "only one result"):
            self.engine.apply_review({
                "task_id": "b", "session_id": "b",
                "lesson": self.candidate_review("b")["lesson"],
                "applications": [{
                    "lesson_id": lesson["lesson_id"], "result": result,
                    "outcome_source": "test", "observation_summary": "external result",
                } for result in ("helped", "harmed")],
            })
        self.assertEqual(self.engine.store.list_usage(), before)
        self.assertEqual(self.engine.store.get_lesson(lesson["lesson_id"])["status"], "provisional")

    def test_worker_cannot_set_status_identity_or_recall_time(self) -> None:
        candidate = self.candidate_review("a")
        candidate["lesson"].update({"status": "stable", "lesson_id": "forged", "created_at": "1900"})
        lesson = self.engine.apply_review(candidate)["lesson"]
        self.assertNotEqual(lesson["lesson_id"], "forged")
        self.assertEqual(lesson["status"], "provisional")
        self.engine.recall("test collection", task_id="b", session_id="b")
        recall = self.engine.store.usage_for_session("b", recalled_only=True)[0]
        result = self.engine.apply_review({
            "task_id": "b", "session_id": "b",
            "applications": [{
                "lesson_id": lesson["lesson_id"], "result": "helped", "outcome_source": "test",
                "observation_summary": "4 passed", "recalled_at": "1900", "resolved": True,
            }],
        })
        self.assertEqual(result["applications"][0]["recalled_at"], recall["recalled_at"])
        self.assertFalse(result["applications"][0]["resolved"])

    def test_missing_or_invalid_direct_result_is_rejected(self) -> None:
        lesson = self.lesson()
        self.engine.recall("test collection", task_id="b", session_id="b")
        for changes in ({"observation_summary": ""}, {"outcome_source": []}, {"result": "stable"},
                        {"result": []}, {"lesson_id": []}, {"lesson_id": {}}, {"recall_id": []}):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                self.engine.apply_review({
                    "task_id": "b", "session_id": "b",
                    "applications": [{
                        "lesson_id": lesson["lesson_id"], "result": "helped", "outcome_source": "test",
                        "observation_summary": "4 passed", **changes,
                    }],
                })
        self.assertEqual([item["result"] for item in self.engine.store.usage_for_session("b")], ["recalled"])

    def test_candidate_without_external_result_is_recallable_but_unverified(self) -> None:
        review = self.candidate_review("a")
        del review["lesson"]["outcome_source"]
        del review["lesson"]["observation_summary"]
        lesson = self.engine.apply_review(review)["lesson"]
        self.assertEqual(lesson["status"], "provisional")
        self.assertEqual(self.engine.recall("test collection")[0]["lesson_id"], lesson["lesson_id"])
        self.assertEqual(self.history(lesson["lesson_id"])[0]["outcome_source"], "unknown")

    def test_public_copy_does_not_pollute_original_review_replay(self) -> None:
        def save_event(session):
            now = utc_now()
            self.engine.store.save_transcript({
                "event_id": f"source-{session}", "source": "codex", "start_offset": 0, "end_offset": 100,
                "created_at": now,
                "payload": {
                    "source": "codex", "session_id": session, "cwd": "project-a",
                    "source_file": f"{session}.jsonl",
                    "turns": [{"role": "tool_output", "text": "4 passed", "timestamp": now}],
                },
            })
        save_event("a")
        review = self.candidate_review("a")
        review["lesson"]["evidence_turn"] = 1
        first = self.engine.apply_review(review, "source-a")
        lesson = first["lesson"]
        self.engine.recall("test collection", task_id="b", session_id="b", project="project-a", harness="codex")
        save_event("b")
        second = self.engine.apply_review({
            "task_id": "b", "session_id": "b", "lesson": None,
            "applications": [{
                "lesson_id": lesson["lesson_id"], "result": "helped",
                "outcome_source": "test", "observation_summary": "4 passed",
            }],
        }, "source-b")
        public = self.engine.publicize(
            lesson["lesson_id"], "Inspect collection before verifying automated tests",
            {"when": "automated testing"}, "human",
        )
        self.assertEqual(public["status"], "stable")
        replay_a = self.engine.apply_review({}, "source-a")
        replay_b = self.engine.apply_review({}, "source-b")
        self.assertEqual(replay_a["lesson"]["lesson_id"], lesson["lesson_id"])
        self.assertEqual(replay_b["applications"], second["applications"])
        self.assertEqual(len(self.engine.store.usage_for_review("source-a")), 1)
        self.assertEqual(len(self.engine.store.usage_for_review("source-b")), 1)
        self.assertTrue(all(
            item["review_id"].startswith(f"public:{public['lesson_id']}:")
            for item in self.engine.store.usage_for_lesson(public["lesson_id"])
        ))

    def test_public_copy_keeps_inherited_evidence_after_unknown_and_repair_handles_existing_copy(self) -> None:
        private = self.lesson()
        self.reuse(private)
        public = self.engine.publicize(
            private["lesson_id"], "Verify test collection", {"when": "running automated tests"}, "human",
        )
        lesson_id = public["lesson_id"]
        self.engine.recall("test collection", project="other", task_id="later", session_id="c")
        self.engine.apply_review({
            "task_id": "later", "session_id": "c", "lesson": None,
            "applications": [{"lesson_id": lesson_id, "result": "unknown",
                              "outcome_source": "unknown", "observation_summary": "outcome unclear"}],
        }, project="other")
        current = self.engine.store.get_lesson(lesson_id)
        self.assertEqual(current["status"], "stable")
        self.engine.store.save_lesson({**current, "status": "provisional"})
        run_auto(self.engine.store.root, {}, None, dry_run=True)
        self.assertEqual(self.engine.store.get_lesson(lesson_id)["status"], "provisional")
        run_auto(self.engine.store.root, {}, None)
        restored = self.engine.store.get_lesson(lesson_id)
        self.assertEqual(restored["status"], "stable")
        self.engine.restore_public_evidence()
        self.assertEqual(self.engine.store.get_lesson(lesson_id), restored)
        self.engine.archive(lesson_id)
        self.engine.restore_public_evidence()
        self.assertEqual(self.engine.store.get_lesson(lesson_id)["status"], "archived")

    def test_rewritten_public_copy_retains_original_evidence(self) -> None:
        private = self.lesson()
        self.reuse(private)
        public = self.engine.publicize(
            private["lesson_id"], "Verify test collection", {"when": "running automated tests"}, "human",
        )
        rewritten = self.engine.publicize(
            public["lesson_id"], "Verify collection in automated projects", {"when": "automated projects"}, "human",
        )
        self.engine.recall("collection", project="other", task_id="later", session_id="c")
        self.engine.apply_review({
            "task_id": "later", "session_id": "c", "lesson": None,
            "applications": [{"lesson_id": rewritten["lesson_id"], "result": "unknown",
                              "outcome_source": "unknown", "observation_summary": "outcome unclear"}],
        }, project="other")
        self.assertEqual(self.engine.store.get_lesson(rewritten["lesson_id"])["status"], "stable")

    @staticmethod
    def replacement(number=1):
        return {
            "statement": f"Inspect test collection for configured projects revision {number}",
            "scope": {"when": "tests are configured", "not_when": "tests deliberately disabled"},
            "required_capabilities": [],
        }

    def test_revision_is_idempotent_and_does_not_reset_new_evidence(self) -> None:
        old = self.lesson()
        self.reuse(old, result="harmed")
        first = self.engine.revise(old["lesson_id"], self.replacement())
        child = first["lesson"]
        self.reuse(child, task="new-a", session="new-a")
        self.assertEqual(self.engine.store.get_lesson(child["lesson_id"])["status"], "provisional")
        self.reuse(child, task="new-b", session="new-b")
        history = self.engine.store.usage_for_lesson(child["lesson_id"])
        second = self.engine.revise(old["lesson_id"], self.replacement())
        self.assertTrue(second["already_revised"])
        self.assertEqual(second["lesson"]["status"], "stable")
        self.assertEqual(self.engine.store.usage_for_lesson(child["lesson_id"]), history)
        self.assertEqual(len(self.engine.store.list_lessons()), 2)

    def test_unchanged_and_conflicting_revision_are_atomic(self) -> None:
        old = self.lesson()
        self.reuse(old, result="harmed")
        before = self.engine.store.list_lessons()
        with self.assertRaisesRegex(ValidationError, "must change"):
            self.engine.revise(old["lesson_id"], {"statement": old["statement"], "scope": old["scope"]})
        self.assertEqual(self.engine.store.list_lessons(), before)
        existing = self.engine.apply_review({
            "task_id": "other", "session_id": "other", "lesson": self.replacement(), "applications": [],
        })["lesson"]
        with self.assertRaisesRegex(EvidenceError, "another rule"):
            self.engine.revise(old["lesson_id"], self.replacement())
        self.assertEqual(self.engine.store.get_lesson(old["lesson_id"])["status"], "quarantined")
        self.assertEqual(self.engine.store.get_lesson(existing["lesson_id"])["status"], "provisional")

    def test_revision_creation_conflict_does_not_archive_parent(self) -> None:
        old = self.lesson()
        self.reuse(old, result="harmed")
        with mock.patch.object(self.engine.store, "create_lesson", return_value=False):
            with self.assertRaisesRegex(EvidenceError, "creation conflicted"):
                self.engine.revise(old["lesson_id"], self.replacement())
        self.assertEqual(self.engine.store.get_lesson(old["lesson_id"])["status"], "quarantined")
        self.assertEqual(len(self.engine.store.list_lessons()), 1)

    def test_automatic_repair_stops_after_three_replacement_generations(self) -> None:
        current = self.lesson()
        self.reuse(current, task="harm-root", session="harm-root", result="harmed")
        for generation in (1, 2, 3):
            current = self.engine.apply_repair(current["lesson_id"], {
                "action": "replace", "replacement": self.replacement(generation), "reason": "scope correction",
            })["lesson"]
            self.assertEqual(self.engine.repair_generation(current["lesson_id"]), generation)
            self.reuse(current, task=f"harm-{generation}", session=f"harm-{generation}", result="harmed")
            self.assertEqual(self.engine.store.get_lesson(current["lesson_id"])["status"], "archived" if generation == 3 else "quarantined")
        self.assertIsNone(self.engine.next_repair())
        result = self.engine.apply_repair(current["lesson_id"], {
            "action": "replace", "replacement": self.replacement(4), "reason": "another correction",
        })
        self.assertEqual(result["action"], "archive")
        self.assertEqual(len(self.engine.store.list_lessons()), 4)

    def test_repair_failures_have_no_cooldown_and_stop_after_three_attempts(self) -> None:
        old = self.lesson()
        self.reuse(old, result="harmed")
        for attempt in range(1, 4):
            failed = self.engine.record_repair_failure(old["lesson_id"], "unavailable")
            self.assertEqual(failed["repair_attempts"], attempt)
            self.assertEqual(failed["repair_after"], 0)
            if attempt < 3:
                failed["repair_after"] = 4102444800
                self.engine.store.save_lesson(failed)
                self.assertEqual(self.engine.next_repair()["lesson_id"], old["lesson_id"])
        self.assertIsNone(self.engine.next_repair())
        self.assertEqual(self.engine.store.get_lesson(old["lesson_id"])["status"], "quarantined")
        revised = self.engine.revise(old["lesson_id"], self.replacement())
        stale = self.engine.record_repair_failure(old["lesson_id"], "late failure")
        self.assertEqual(stale["status"], "archived")
        self.assertEqual(stale["repair_attempts"], 3)
        self.assertEqual(self.engine.store.get_lesson(revised["lesson"]["lesson_id"])["status"], "provisional")

    def test_repair_defer_and_invalid_response_do_not_clear_harm(self) -> None:
        old = self.lesson()
        self.reuse(old, result="harmed")
        before = self.engine.store.list_usage()
        for response in ({"action": "defer", "reason": "insufficient evidence"},
                         {"action": "replace", "reason": "fix", "replacement": []},
                         {"action": "archive", "reason": ""}):
            with self.subTest(response=response), self.assertRaises(ValidationError):
                self.engine.apply_repair(old["lesson_id"], response)
        self.assertEqual(self.engine.store.list_usage(), before)
        self.assertEqual(self.engine.store.get_lesson(old["lesson_id"])["status"], "quarantined")
        archived = self.engine.apply_repair(old["lesson_id"], {"action": "archive", "reason": "not repairable"})
        self.assertEqual(archived["lesson"]["status"], "archived")
        self.assertFalse(any(item["resolved"] for item in self.history(old["lesson_id"])))

    def test_repair_of_public_rule_creates_project_private_candidate(self) -> None:
        old = self.lesson(project="project-a")
        self.engine.recall("test collection", project="project-a", task_id="b", session_id="b")
        self.engine.apply_review({
            "task_id": "b", "session_id": "b", "applications": [{
                "lesson_id": old["lesson_id"], "result": "helped", "outcome_source": "test", "observation_summary": "passed",
            }],
        }, project="project-a")
        public = self.engine.publicize(old["lesson_id"], "Inspect test collection for automated projects", {"when": "automated testing"}, "human")
        self.engine.recall("test collection", project="project-b", task_id="c", session_id="c")
        self.engine.apply_review({
            "task_id": "c", "session_id": "c", "applications": [{
                "lesson_id": public["lesson_id"], "result": "harmed", "outcome_source": "user", "observation_summary": "incorrect scope",
            }],
        }, project="project-b")
        child = self.engine.revise(public["lesson_id"], self.replacement())["lesson"]
        self.assertEqual(child["privacy_scope"], "project")
        self.assertEqual(child["project"], "project-b")
        self.assertIsNone(child["public_approved_by"])
        self.assertIsNone(child["source_lesson_id"])
        self.assertEqual(child["replaces_lesson_id"], public["lesson_id"])
        self.assertEqual(child["status"], "provisional")

    def test_self_assessment_harm_does_not_quarantine(self) -> None:
        old = self.lesson()
        self.reuse(old, source="self_assessment", result="harmed")
        self.assertEqual(self.engine.store.get_lesson(old["lesson_id"])["status"], "provisional")
        self.assertTrue(self.engine.recall("test collection"))

    def test_three_independent_no_effect_results_archive_rule(self) -> None:
        old = self.lesson()
        for session in ("a", "b", "c"):
            self.reuse(old, task=session, session=session, result="no_effect")
        self.assertEqual(self.engine.store.get_lesson(old["lesson_id"])["status"], "archived")
        self.assertEqual(self.engine.recall("test collection"), [])
        self.assertEqual(len(self.history(old["lesson_id"])), 4)

    def test_repeated_session_unknown_and_self_assessment_do_not_archive(self) -> None:
        old = self.lesson()
        for task, session, source in (("a", "a", "test"), ("a", "a", "test"), ("a", "a", "test"),
                                      ("b", "b", "unknown"), ("c", "c", "self_assessment")):
            self.reuse(old, task=task, session=session, source=source, result="no_effect")
        self.assertEqual(self.engine.store.get_lesson(old["lesson_id"])["status"], "provisional")

    def test_helped_interrupts_no_effect_streak(self) -> None:
        old = self.lesson()
        for session, result in (("a", "no_effect"), ("b", "helped"), ("c", "no_effect"), ("d", "no_effect")):
            self.reuse(old, task=session, session=session, result=result)
        self.assertEqual(self.engine.store.get_lesson(old["lesson_id"])["status"], "stable")
        self.reuse(old, task="e", session="e", result="no_effect")
        self.assertEqual(self.engine.store.get_lesson(old["lesson_id"])["status"], "archived")

    def test_helped_in_a_window_session_prevents_archive(self) -> None:
        old = self.lesson()
        for session, result in (("a", "helped"), ("a", "no_effect"), ("b", "no_effect"), ("c", "no_effect")):
            self.reuse(old, task=session, session=session, result=result)
        self.assertEqual(self.engine.store.get_lesson(old["lesson_id"])["status"], "stable")

    def test_external_unknown_interrupts_no_effect_streak(self) -> None:
        old = self.lesson()
        for session, result in (("a", "no_effect"), ("b", "no_effect"), ("c", "unknown"), ("d", "no_effect")):
            self.reuse(old, task=session, session=session, result=result)
        self.assertEqual(self.engine.store.get_lesson(old["lesson_id"])["status"], "provisional")

    def test_later_unknown_in_same_session_prevents_no_effect_archive(self) -> None:
        old = self.lesson()
        for session, result in (("a", "no_effect"), ("b", "no_effect"), ("b", "unknown"), ("c", "no_effect")):
            self.reuse(old, task=session, session=session, result=result)
        self.assertEqual(self.engine.store.get_lesson(old["lesson_id"])["status"], "provisional")

    def test_stale_repair_response_keeps_the_already_committed_replacement(self) -> None:
        old = self.lesson()
        self.reuse(old, result="harmed")
        child = self.engine.revise(old["lesson_id"], self.replacement())["lesson"]
        result = self.engine.apply_repair(old["lesson_id"], {
            "action": "replace", "replacement": self.replacement(2), "reason": "stale different reply",
        })
        self.assertTrue(result["already_revised"])
        self.assertEqual(result["lesson"]["lesson_id"], child["lesson_id"])
        self.assertEqual(len(self.engine.store.list_lessons()), 2)

    def test_quarantined_rule_accepts_inflight_result_without_reactivation(self) -> None:
        old = self.lesson()
        for session in ("a", "b"):
            self.engine.recall("test collection", task_id=session, session_id=session)
        for session, result in (("a", "harmed"), ("b", "helped")):
            self.engine.apply_review({
                "task_id": session, "session_id": session, "applications": [{
                    "lesson_id": old["lesson_id"], "result": result,
                    "outcome_source": "test", "observation_summary": result,
                }],
            })
        self.assertEqual(self.engine.store.get_lesson(old["lesson_id"])["status"], "quarantined")
        self.assertEqual([item["result"] for item in self.history(old["lesson_id"])], ["observed", "harmed", "helped"])

    def test_recall_after_disable_cutoff_is_rejected(self) -> None:
        old = self.lesson()
        self.engine.archive(old["lesson_id"])
        self.engine.store.add_usage({
            "usage_id": "invalid-after-disable", "lesson_id": old["lesson_id"], "task_id": "b", "session_id": "b",
            "harness": "codex", "project": "default", "result": "recalled",
            "recalled_at": "2099-01-01T00:00:00Z", "created_at": "2099-01-01T00:00:00Z",
        })
        with mock.patch("super_rsi.engine.utc_now", return_value="2099-01-02T00:00:00Z"):
            with self.assertRaisesRegex(EvidenceError, "before disabling"):
                self.engine.apply_review({
                    "task_id": "b", "session_id": "b", "applications": [{
                        "lesson_id": old["lesson_id"], "result": "helped", "outcome_source": "test", "observation_summary": "passed",
                    }],
                }, harness="codex")
        self.assertEqual(self.engine.store.get_lesson(old["lesson_id"])["status"], "archived")

    def test_replacement_lineage_cycle_is_rejected(self) -> None:
        old = self.lesson()
        child = self.engine.revise(old["lesson_id"], self.replacement())["lesson"]
        source = self.engine.store.get_lesson(old["lesson_id"])
        source["replaces_lesson_id"] = child["lesson_id"]
        self.engine.store.save_lesson(source)
        with self.assertRaisesRegex(EvidenceError, "cycle"):
            self.engine.repair_generation(child["lesson_id"])

    def test_concurrent_revisions_create_one_child(self) -> None:
        old = self.lesson()
        self.reuse(old, result="harmed")
        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(lambda _: self.engine.revise(old["lesson_id"], self.replacement()), range(4)))
        self.assertEqual(sum(not result["already_revised"] for result in results), 1)
        self.assertEqual(len({result["lesson"]["lesson_id"] for result in results}), 1)
        self.assertEqual(len(self.engine.store.list_lessons()), 2)
        self.assertEqual(len(self.history(results[0]["lesson"]["lesson_id"])), 1)

    def test_publicizing_revised_rule_does_not_duplicate_parent_link(self) -> None:
        old = self.lesson()
        child = self.engine.revise(old["lesson_id"], self.replacement())["lesson"]
        for session in ("new-a", "new-b"):
            self.reuse(child, task=session, session=session)
        public = self.engine.publicize(
            child["lesson_id"], "Verify declared collection for automated test projects",
            {"when": "automated testing"}, "human",
        )
        self.assertEqual(public["status"], "stable")
        self.assertIsNone(public["replaces_lesson_id"])
        self.assertEqual(public["source_lesson_id"], child["lesson_id"])

    def public_lesson(self):
        source = self.lesson()
        self.reuse(source)
        return self.engine.publicize(
            source["lesson_id"], "Inspect test collection for shared configured projects",
            {"when": "shared configured testing"}, "human",
        )

    def test_public_harm_review_suppresses_private_clone_candidate(self) -> None:
        public = self.public_lesson()
        self.engine.recall("test collection", project="project-b", task_id="b", session_id="b")
        result = self.engine.apply_review({
            "task_id": "b", "session_id": "b",
            "lesson": {"statement": public["statement"], "scope": public["scope"]},
            "applications": [{
                "lesson_id": public["lesson_id"], "result": "harmed",
                "outcome_source": "test", "observation_summary": "bad rule caused invalid verification",
            }],
        }, project="project-b")
        self.assertIsNone(result["lesson"])
        self.assertEqual(len(result["applications"]), 1)
        self.assertEqual(self.engine.store.get_lesson(public["lesson_id"])["status"], "quarantined")
        self.assertEqual(self.engine.recall("test collection", project="project-b"), [])
        self.assertFalse(any(lesson["project"] == "project-b" for lesson in self.engine.store.list_lessons()))

    def test_valid_external_harm_is_committed_despite_invalid_independent_candidate(self) -> None:
        source = self.lesson()
        self.engine.recall("test collection", task_id="b", session_id="b")
        result = self.engine.apply_review({
            "task_id": "b", "session_id": "b", "lesson": [],
            "applications": [{
                "lesson_id": source["lesson_id"], "result": "harmed",
                "outcome_source": "user", "observation_summary": "rule produced the wrong action",
            }],
        })
        self.assertIsNone(result["lesson"])
        self.assertEqual(result["applications"][0]["result"], "harmed")
        self.assertEqual(self.engine.store.get_lesson(source["lesson_id"])["status"], "quarantined")

    def test_later_posthoc_candidate_cannot_clone_disabled_public_rule(self) -> None:
        public = self.public_lesson()
        self.engine.recall("test collection", project="project-b", task_id="b", session_id="b")
        self.engine.apply_review({
            "task_id": "b", "session_id": "b", "applications": [{
                "lesson_id": public["lesson_id"], "result": "harmed",
                "outcome_source": "test", "observation_summary": "counterexample",
            }],
        }, project="project-b")
        before = self.engine.store.list_usage()
        result = self.engine.apply_review({
            "task_id": "c", "session_id": "c", "applications": [],
            "lesson": {"statement": "  " + public["statement"].upper() + "  ", "scope": public["scope"]},
        }, project="project-c")
        self.assertIsNone(result["lesson"])
        self.assertEqual(self.engine.store.list_usage(), before)
        self.assertEqual(self.engine.recall("test collection", project="project-c"), [])

    def test_same_project_archived_candidate_is_suppressed_without_new_history(self) -> None:
        source = self.lesson()
        self.engine.archive(source["lesson_id"])
        history = self.engine.store.list_usage()
        result = self.engine.apply_review({
            "task_id": "b", "session_id": "b", "applications": [],
            "lesson": {"statement": source["statement"], "scope": source["scope"]},
        })
        self.assertIsNone(result["lesson"])
        self.assertEqual(self.engine.store.list_usage(), history)
        self.assertEqual(len(self.engine.store.list_lessons()), 1)

    def test_cross_project_inflight_application_cannot_create_disabled_rule_clone(self) -> None:
        source = self.lesson(project="project-a")
        self.engine.recall("test collection", project="project-b", include_other_projects=True, task_id="b", session_id="b")
        self.engine.archive(source["lesson_id"])
        result = self.engine.apply_review({
            "task_id": "b", "session_id": "b",
            "lesson": {"statement": source["statement"], "scope": source["scope"]},
            "applications": [{
                "lesson_id": source["lesson_id"], "result": "unknown", "outcome_source": "test",
                "observation_summary": "in-flight task result is inconclusive",
            }],
        }, project="project-b")
        self.assertIsNone(result["lesson"])
        self.assertEqual(result["applications"][0]["result"], "unknown")
        self.assertEqual(len(self.engine.store.list_lessons()), 1)

    def test_private_disabled_rule_does_not_block_independent_other_project_learning(self) -> None:
        source = self.lesson(project="project-a")
        self.engine.archive(source["lesson_id"])
        result = self.engine.apply_review({
            "task_id": "b", "session_id": "b", "applications": [],
            "lesson": {"statement": source["statement"], "scope": source["scope"]},
        }, project="project-b")
        self.assertEqual(result["lesson"]["status"], "provisional")
        self.assertEqual(result["lesson"]["project"], "project-b")
        self.assertNotEqual(result["lesson"]["lesson_id"], source["lesson_id"])

    def test_scoped_identity_does_not_bypass_public_rewrite_requirement(self) -> None:
        lesson = self.lesson()
        self.reuse(lesson)
        with self.assertRaisesRegex(EvidenceError, "rewritten"):
            self.engine.publicize(lesson["lesson_id"], lesson["statement"], lesson["scope"], "reviewer")


if __name__ == "__main__":
    unittest.main()
