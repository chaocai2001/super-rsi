from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from super_rsi.engine import LearningEngine
from super_rsi.schema import EvidenceError, ValidationError
from super_rsi.skills import SkillManager, package_hash


def skill_content(name: str = "testing-verification", body: str = "Run tests and inspect collection.") -> str:
    return f"---\nname: {name}\ndescription: Use when verifying automated tests really executed.\n---\n\n{body}\n"


class SkillManagerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.engine = LearningEngine(self.root)
        self.manager = SkillManager(self.root, self.engine)
        self.lesson = self._stable_lesson()

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _stable_lesson(self) -> dict:
        first = self.engine.apply_review({
            "task_id": "a", "session_id": "session-a", "outcome": "success",
            "observations": [{"source": "test", "summary": "1 passed"}],
            "lesson": {
                "statement": "Always inspect collected test counts", "scope": {"when": "running automated tests"},
                "observation_index": 0,
            },
            "applications": [],
        })
        lesson = first["lesson"]
        self.engine.recall("test counts", task_id="b", session_id="session-b")
        self.engine.apply_review({
            "task_id": "b", "session_id": "session-b", "outcome": "success",
            "observations": [{"source": "test", "summary": "1 passed"}],
            "applications": [{"lesson_id": lesson["lesson_id"], "observation_index": 0, "result": "helped"}],
            "lesson": None,
        })
        return self.engine.store.get_lesson(lesson["lesson_id"])

    def propose(self, body: str = "Run tests and inspect collection.", base: str = "") -> dict:
        return self.manager.propose(
            "testing-verification", [self.lesson["lesson_id"]], skill_content(body=body), base
        )

    def test_publish_export_and_unmanaged_destination_protection(self) -> None:
        revision = self.propose()
        published = self.manager.publish(revision["revision_id"], "human-reviewer")
        self.assertEqual(published["status"], "published")
        export_root = self.root / "native" / "codex"
        exported = self.manager.export("testing-verification", "codex", export_root)
        target = export_root / "testing-verification" / "SKILL.md"
        self.assertEqual(exported["destination_hash"], package_hash(target.parent))
        target.write_text("user edit", encoding="utf-8")
        with self.assertRaisesRegex(EvidenceError, "unmanaged changes"):
            self.manager.export("testing-verification", "codex", export_root)
        forced = self.manager.export("testing-verification", "codex", export_root, force=True)
        self.assertEqual(forced["destination_hash"], package_hash(target.parent))

    def test_rollback_restores_exact_previous_package(self) -> None:
        first = self.manager.publish(self.propose()["revision_id"], "reviewer")
        second = self.propose("Run tests; assert collected > 0 and inspect failures.", first["after_hash"])
        second = self.manager.publish(second["revision_id"], "reviewer")
        self.assertIn("assert collected", (self.manager.skills / "testing-verification" / "SKILL.md").read_text())
        rollback = self.manager.rollback(second["revision_id"], "reviewer")
        restored = self.manager.skills / "testing-verification" / "SKILL.md"
        self.assertEqual(restored.read_text(), skill_content())
        self.assertEqual(rollback["after_hash"], first["after_hash"])
        self.assertEqual(self.manager.store.get_revision(second["revision_id"])["status"], "rolled_back")

    def test_rollback_refuses_to_overwrite_later_unmanaged_change(self) -> None:
        published = self.manager.publish(self.propose()["revision_id"], "reviewer")
        target = self.manager.skills / "testing-verification" / "SKILL.md"
        target.write_text("later user edit", encoding="utf-8")
        with self.assertRaisesRegex(EvidenceError, "later changes"):
            self.manager.rollback(published["revision_id"], "reviewer")

    def test_lock_base_hash_and_supporting_path_guards(self) -> None:
        with self.assertRaises(ValidationError):
            self.manager.propose(
                "testing-verification", [self.lesson["lesson_id"]], skill_content(), "",
                {"../outside.md": "bad"},
            )
        revision = self.propose()
        published = self.manager.publish(revision["revision_id"], "reviewer")
        self.manager.set_protection("testing-verification", locked=True)
        candidate = self.propose("New body", published["after_hash"])
        with self.assertRaisesRegex(EvidenceError, "locked"):
            self.manager.publish(candidate["revision_id"], "reviewer")
        with self.assertRaisesRegex(EvidenceError, "base hash mismatch"):
            self.propose("Stale patch", "wrong-hash")

    def test_curate_archive_and_restore(self) -> None:
        self.manager.publish(self.propose()["revision_id"], "reviewer")
        export_root = self.root / "native"
        exported = self.manager.export("testing-verification", "kimi", export_root)
        registry = self.manager.store.registry()
        registry["skills"]["testing-verification"]["last_used_at"] = "2020-01-01T00:00:00Z"
        self.manager.store.write_registry(registry)
        changed = self.manager.curate(stale_after_days=14, archive_after_days=30)
        self.assertEqual(changed["changed"][0]["state"], "archived")
        self.assertFalse((self.manager.skills / "testing-verification").exists())
        self.assertFalse(Path(exported["destination"]).exists())
        self.manager.restore("testing-verification")
        self.assertTrue((self.manager.skills / "testing-verification" / "SKILL.md").is_file())
        reexported = self.manager.export("testing-verification", "kimi", export_root)
        self.assertEqual(reexported["state"], "active")

    def test_script_package_requires_attached_non_regression_evaluation(self) -> None:
        revision = self.manager.propose(
            "testing-verification", [self.lesson["lesson_id"]], skill_content(), "",
            {"scripts/verify.py": "print('verify')\n"},
        )
        with self.assertRaisesRegex(EvidenceError, "require an evaluation report"):
            self.manager.publish(revision["revision_id"], "reviewer")
        report_id = "eval_report_test"
        self.manager.store.save_eval_report({
            "eval_report_id": report_id, "revision_id": revision["revision_id"], "comparison": "IMPROVED",
            "created_at": "2026-01-01T00:00:00Z",
        })
        self.manager.attach_evaluation(revision["revision_id"], report_id)
        published = self.manager.publish(revision["revision_id"], "reviewer")
        self.assertEqual(published["status"], "published")

    def test_draft_creates_candidate_and_approve_publishes(self) -> None:
        candidate = self.manager.draft(self.lesson["lesson_id"], "testing-verification")
        self.assertEqual(candidate["status"], "candidate")
        self.assertIn("Always inspect collected test counts", candidate["content"])
        published = self.manager.publish(candidate["revision_id"], "reviewer")
        self.assertEqual(published["status"], "published")

    def test_provisional_lesson_cannot_create_candidate(self) -> None:
        result = self.engine.apply_review({
            "task_id": "c", "session_id": "session-c", "outcome": "failure",
            "observations": [{"source": "test", "summary": "failed"}],
            "lesson": {"statement": "A provisional rule", "scope": {"when": "testing"}, "observation_index": 0},
            "applications": [],
        })
        with self.assertRaises(EvidenceError):
            self.manager.propose("testing-verification", [result["lesson"]["lesson_id"]], skill_content(), "")

    def test_interrupted_publication_reconciles_without_marking_unknown_state_published(self) -> None:
        revision = self.propose()
        revision.update({
            "status": "publishing", "approved_by": "reviewer", "published_at": "2026-01-01T00:00:00Z",
            "after_hash": revision["candidate_hash"],
        })
        self.manager.store.save_revision(revision)
        reconciled = SkillManager(self.root, self.engine)
        self.assertEqual(reconciled.store.get_revision(revision["revision_id"])["status"], "candidate")


if __name__ == "__main__":
    unittest.main()
