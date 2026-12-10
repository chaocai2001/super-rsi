from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from super_rsi.engine import LearningEngine
from super_rsi.schema import EvidenceError, ValidationError
from super_rsi.skills import SkillManager, copy_package, package_hash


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
            "created_at": "2026-01-01T00:00:00Z", "candidate_hash": revision["candidate_hash"],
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
        self.assertEqual(reconciled.store.get_revision(revision["revision_id"])["status"], "publishing")
        reconciled.recover_publications()
        self.assertEqual(reconciled.store.get_revision(revision["revision_id"])["status"], "candidate")

    def test_modified_evaluated_script_is_refused(self) -> None:
        revision = self.manager.propose(
            "testing-verification", [self.lesson["lesson_id"]], skill_content(), "",
            {"scripts/verify.py": "print('verify')"},
        )
        self.manager.store.save_eval_report({
            "eval_report_id": "eval_bound", "revision_id": revision["revision_id"],
            "candidate_hash": revision["candidate_hash"], "comparison": "IMPROVED",
            "created_at": "2026-01-01T00:00:00Z",
        })
        self.manager.attach_evaluation(revision["revision_id"], "eval_bound")
        script = self.manager.candidates / revision["revision_id"] / "scripts" / "verify.py"
        script.write_text("print('changed')")
        with self.assertRaisesRegex(EvidenceError, "candidate package changed"):
            self.manager.publish(revision["revision_id"], "reviewer")
        self.assertEqual(self.manager.store.get_revision(revision["revision_id"])["status"], "candidate")
        self.assertFalse((self.manager.skills / "testing-verification").exists())

    def test_legacy_unbound_script_report_requires_reevaluation(self) -> None:
        revision = self.manager.propose(
            "testing-verification", [self.lesson["lesson_id"]], skill_content(), "",
            {"scripts/verify.py": "print('verify')"},
        )
        self.manager.store.save_eval_report({
            "eval_report_id": "eval_legacy", "revision_id": revision["revision_id"],
            "comparison": "IMPROVED", "created_at": "2026-01-01T00:00:00Z",
        })
        with self.assertRaisesRegex(EvidenceError, "bind a candidate hash"):
            self.manager.attach_evaluation(revision["revision_id"], "eval_legacy")
        # Migrated metadata can already reference an old report; publish must check too.
        revision["eval_report_id"] = "eval_legacy"
        self.manager.store.save_revision(revision)
        with self.assertRaisesRegex(EvidenceError, "bind a candidate hash"):
            self.manager.publish(revision["revision_id"], "reviewer")

    def test_default_export_uses_custom_harness_directory(self) -> None:
        self.manager.publish(self.propose()["revision_id"], "reviewer")
        for harness, variable in (("kimi", "KIMI_CODE_HOME"), ("claude", "CLAUDE_CONFIG_DIR")):
            with self.subTest(harness=harness):
                home = self.root / f"custom-{harness}"
                with mock.patch.dict(os.environ, {variable: str(home)}):
                    record = self.manager.export("testing-verification", harness)
                target = home / "skills" / "testing-verification"
                self.assertEqual(record["destination"], str(target))
                self.assertEqual((target / "SKILL.md").read_text(), skill_content())

    def test_unchanged_curation_does_not_rewrite_registry(self) -> None:
        self.manager.publish(self.propose()["revision_id"], "reviewer")
        with self.manager.store.transaction() as connection:
            before = connection.total_changes
            self.assertEqual(self.manager.curate(), {"changed": []})
            self.assertEqual(connection.total_changes, before)

    def test_revoked_lesson_during_snapshot_cannot_publish(self) -> None:
        revision = self.propose()
        original = self.manager._prepare_publication
        def prepare(record, source):
            original(record, source)
            other_engine = LearningEngine(self.root)
            other_engine.archive(self.lesson["lesson_id"])
        with mock.patch.object(self.manager, "_prepare_publication", side_effect=prepare):
            with self.assertRaisesRegex(EvidenceError, "lost stable status"):
                self.manager.publish(revision["revision_id"], "reviewer")
        self.assertEqual(self.manager.store.get_revision(revision["revision_id"])["status"], "candidate")
        self.assertFalse((self.manager.skills / "testing-verification").exists())

    def test_unmanaged_edit_after_intent_is_preserved(self) -> None:
        first = self.manager.publish(self.propose()["revision_id"], "reviewer")
        revision = self.propose("Updated procedure", first["after_hash"])
        target = self.manager.skills / "testing-verification" / "SKILL.md"
        original = self.manager._record_publication_intent
        def record_intent(record):
            original(record)
            target.write_text("manual change")
        with mock.patch.object(self.manager, "_record_publication_intent", side_effect=record_intent):
            with self.assertRaisesRegex(EvidenceError, "changed after publication intent"):
                self.manager.publish(revision["revision_id"], "reviewer")
        self.assertEqual(target.read_text(), "manual change")
        self.assertEqual(self.manager.store.get_revision(revision["revision_id"])["status"], "publishing")

    def test_legacy_installed_publication_can_rebuild_missing_after_snapshot(self) -> None:
        revision = self.propose()
        target = self.manager.skills / revision["skill_name"]
        snapshot = self.manager.blobs / revision["revision_id"]
        copy_package(target, snapshot / "before")
        copy_package(self.manager.candidates / revision["revision_id"], target)
        revision.update({
            "status": "publishing", "approved_by": "reviewer",
            "published_at": "2026-01-01T00:00:00Z", "after_hash": revision["candidate_hash"],
        })
        self.manager.store.save_revision(revision)
        self.manager.recover_publications()
        self.assertEqual(self.manager.store.get_revision(revision["revision_id"])["status"], "published")
        self.assertEqual(package_hash(snapshot / "after"), revision["candidate_hash"])
        self.manager.rollback(revision["revision_id"], "reviewer")
        self.assertFalse(target.exists())

    def test_interrupted_backup_cleanup_never_restores_partial_backup(self) -> None:
        import shutil
        first = self.manager.publish(self.propose()["revision_id"], "reviewer")
        revision = self.propose("New complete package", first["after_hash"])
        backup = self.manager._publication_backup(revision)
        original = shutil.rmtree
        def interrupt_cleanup(path, *args, **kwargs):
            if Path(path) == backup:
                (backup / "SKILL.md").unlink()
                raise KeyboardInterrupt("partial backup cleanup")
            return original(path, *args, **kwargs)
        with mock.patch("super_rsi.skills.shutil.rmtree", side_effect=interrupt_cleanup):
            with self.assertRaises(KeyboardInterrupt):
                self.manager.publish(revision["revision_id"], "reviewer")
        target = self.manager.skills / "testing-verification"
        self.assertEqual(package_hash(target), revision["candidate_hash"])
        self.manager.recover_publications()
        self.assertEqual(package_hash(target), revision["candidate_hash"])
        self.assertEqual(self.manager.store.get_revision(revision["revision_id"])["status"], "published")
        self.assertTrue(backup.is_dir())  # Unknown backup contents are preserved.

    def test_snapshot_sync_failure_leaves_candidate_unpublished(self) -> None:
        revision = self.propose()
        with mock.patch("super_rsi.skills.sync_package", side_effect=OSError("sync failed")):
            with self.assertRaisesRegex(OSError, "sync failed"):
                self.manager.publish(revision["revision_id"], "reviewer")
        self.assertEqual(self.manager.store.get_revision(revision["revision_id"])["status"], "candidate")
        self.assertFalse((self.manager.skills / "testing-verification").exists())

    def test_package_hash_matches_legacy_binary_manifest(self) -> None:
        package = self.root / "hash-fixture"
        (package / "assets").mkdir(parents=True)
        (package / "SKILL.md").write_bytes(b"procedure\n")
        (package / "assets" / "data.bin").write_bytes(bytes([0, 255]))
        self.assertEqual(package_hash(package), "2137d879102b6f4614751ee1a874872f656db672582721dc8ad9b612e4789465")


if __name__ == "__main__":
    unittest.main()
