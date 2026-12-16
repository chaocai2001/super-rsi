from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from super_rsi.automation import next_actions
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
            "task_id": "a", "session_id": "session-a",
            "lesson": {
                "statement": "Always inspect collected test counts", "scope": {"when": "running automated tests"},
                "outcome_source": "test", "observation_summary": "1 passed",
            },
            "applications": [],
        })
        lesson = first["lesson"]
        self.engine.recall("test counts", task_id="b", session_id="session-b")
        self.engine.apply_review({
            "task_id": "b", "session_id": "session-b",
            "applications": [{"lesson_id": lesson["lesson_id"], "outcome_source": "test", "observation_summary": "1 passed", "result": "helped"}],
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

    def test_locked_skill_refuses_both_removal_and_restore(self) -> None:
        published = self.manager.publish(self.propose()["revision_id"], "reviewer")
        name = published["skill_name"]
        for version in range(2):
            if version:
                candidate = self.propose("Changed", published["after_hash"])
                published = self.manager.publish(candidate["revision_id"], "reviewer")
            self.manager.set_protection(name, locked=True)
            with self.assertRaisesRegex(EvidenceError, "locked"):
                self.manager.rollback(published["revision_id"], "reviewer")
            self.assertEqual(package_hash(self.manager.skills / name), published["after_hash"])
            self.assertEqual(len(self.manager.store.list_revisions()), version + 1)
            self.manager.set_protection(name, locked=False)

    def test_next_recomputes_evaluation_before_recommending_approval(self) -> None:
        candidate = self.propose()
        for status, comparison in [("unknown", "UNVERIFIABLE"), ("failed", "REGRESSION"), ("passed", "NO_CHANGE")]:
            report = {
                "eval_report_id": status, "revision_id": candidate["revision_id"], "comparison": "IMPROVED",
                "cases": [{"baseline": {"status": "passed"}, "candidate": {"status": status}}],
                "created_at": candidate["created_at"], "candidate_hash": candidate["candidate_hash"],
            }
            self.engine.store.save_eval_report(report)
            self.manager.attach_evaluation(candidate["revision_id"], status)
            result = next_actions(self.engine, self.manager)
            action, = result["actions"]
            self.assertEqual(result["pending_approvals"], int(status == "passed"))
            if status == "passed":
                self.assertIn(" approve ", action["command"])
            else:
                self.assertIn(" evaluate ", action["command"])
                self.assertIn(comparison, action["reason"])

    def publish_with_new_lesson(self, base_hash: str, body: str = "Updated procedure") -> dict:
        lesson = {**self.lesson, "lesson_id": "second-lesson", "statement": "Check the configured tests"}
        self.engine.store.create_lesson(lesson)
        candidate = self.manager.propose(
            "testing-verification", [lesson["lesson_id"]], skill_content(body=body), base_hash,
        )
        return self.manager.publish(candidate["revision_id"], "reviewer")

    def test_rollback_cannot_restore_an_archived_rule(self) -> None:
        first = self.manager.publish(self.propose()["revision_id"], "reviewer")
        second = self.publish_with_new_lesson(first["after_hash"])
        self.engine.archive(self.lesson["lesson_id"])
        with self.assertRaisesRegex(EvidenceError, "inactive lessons"):
            self.manager.rollback(second["revision_id"], "reviewer")
        self.assertEqual(package_hash(self.manager.skills / "testing-verification"), second["after_hash"])

    def test_legacy_rollback_and_export_use_the_restored_rules(self) -> None:
        first = self.manager.publish(self.propose()["revision_id"], "reviewer")
        second = self.publish_with_new_lesson(first["after_hash"])
        with self.engine.store.transaction() as connection:
            connection.execute("DROP TABLE revision_bases")
        restored = self.manager.rollback(second["revision_id"], "reviewer")
        self.assertEqual(restored["lesson_ids"], first["lesson_ids"])
        # Installed rollbacks created by earlier versions recorded the removed rule here.
        self.engine.store.save_revision({**restored, "lesson_ids": second["lesson_ids"]})
        exported = self.manager.export("testing-verification", "codex", self.root / "native")
        self.engine.archive(self.lesson["lesson_id"])
        self.assertEqual(len(self.manager.disable_invalid_skills()["changed"]), 2)
        self.assertFalse(Path(exported["destination"]).exists())

    def test_all_export_destinations_remain_managed_including_legacy_key(self) -> None:
        name = "testing-verification"
        self.manager.publish(self.propose()["revision_id"], "reviewer")
        first = self.manager.export(name, "codex", self.root / "one")
        with self.engine.store.transaction() as connection:
            connection.execute("UPDATE exports SET export_key = ?", ("codex:" + name,))
        second = self.manager.export(name, "codex", self.root / "two")
        self.manager.export(name, "codex", self.root / "one")
        self.assertEqual(len(self.engine.store.exports()), 2)
        self.engine.archive(self.lesson["lesson_id"])
        self.assertEqual(len(self.manager.disable_invalid_skills()["changed"]), 3)
        self.assertFalse(Path(first["destination"]).exists())
        self.assertFalse(Path(second["destination"]).exists())

    def test_only_latest_legacy_export_owns_a_shared_destination(self) -> None:
        name = "testing-verification"
        first = self.manager.publish(self.propose()["revision_id"], "reviewer")
        stale = self.manager.export(name, "codex", self.root / "shared")
        second = self.publish_with_new_lesson(first["after_hash"], "Run tests and inspect collection.")
        self.assertEqual(first["after_hash"], second["after_hash"])
        current = self.manager.export(name, "claude", self.root / "shared")
        self.engine.store.save_export("codex:" + name, stale)
        self.engine.archive(self.lesson["lesson_id"])
        self.assertEqual(self.manager.disable_invalid_skills(), {"changed": [], "attention": []})
        self.assertTrue(Path(current["destination"]).is_dir())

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
            "cases": [{"baseline": {"status": "failed"}, "candidate": {"status": "passed"}}],
            "created_at": "2026-01-01T00:00:00Z", "candidate_hash": revision["candidate_hash"],
        })
        self.manager.attach_evaluation(revision["revision_id"], report_id)
        published = self.manager.publish(revision["revision_id"], "reviewer")
        self.assertEqual(published["status"], "published")

    def test_saved_no_change_report_with_no_comparable_cases_cannot_publish(self) -> None:
        revision = self.manager.propose(
            "testing-verification", [self.lesson["lesson_id"]], skill_content(), "", {"scripts/check.py": "pass"},
        )
        report_id = "legacy-evaluation"
        self.engine.store.save_eval_report({
            "eval_report_id": report_id, "revision_id": revision["revision_id"], "comparison": "NO_CHANGE",
            "cases": [{"baseline": {"status": "unknown"}, "candidate": {"status": "failed"}}],
            "created_at": revision["created_at"], "candidate_hash": revision["candidate_hash"],
        })
        self.manager.attach_evaluation(revision["revision_id"], report_id)
        with self.assertRaisesRegex(EvidenceError, "UNVERIFIABLE"):
            self.manager.publish(revision["revision_id"], "reviewer")

    def test_draft_creates_candidate_and_approve_publishes(self) -> None:
        candidate = self.manager.draft(self.lesson["lesson_id"], "testing-verification")
        self.assertEqual(candidate["status"], "candidate")
        self.assertIn("Always inspect collected test counts", candidate["content"])
        published = self.manager.publish(candidate["revision_id"], "reviewer")
        self.assertEqual(published["status"], "published")

    def test_publication_requires_candidate_package_and_bound_hash(self) -> None:
        import shutil
        for missing in ("package", "hash"):
            with self.subTest(missing=missing):
                revision = self.propose()
                candidate = self.manager.candidates / revision["revision_id"]
                if missing == "package":
                    shutil.rmtree(candidate)
                else:
                    revision["candidate_hash"] = None
                    self.manager.store.save_revision(revision)
                with self.assertRaises(EvidenceError):
                    self.manager.publish(revision["revision_id"], "human")
                self.assertEqual(self.manager.store.get_revision(revision["revision_id"])["status"], "candidate")
                self.assertFalse((self.manager.skills / "testing-verification").exists())

    def test_provisional_lesson_cannot_create_candidate(self) -> None:
        result = self.engine.apply_review({
            "task_id": "c", "session_id": "session-c",
            "lesson": {"statement": "A provisional rule", "scope": {"when": "testing"}, "outcome_source": "test", "observation_summary": "failed"},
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

    def test_evaluation_report_requires_bound_hash_for_every_package(self) -> None:
        for files in ({}, {"scripts/verify.py": "print('verify')"}):
            with self.subTest(files=files):
                revision = self.manager.propose(
                    "testing-verification", [self.lesson["lesson_id"]], skill_content(), "", files,
                )
                report_id = "eval_unbound_" + revision["revision_id"]
                self.manager.store.save_eval_report({
                    "eval_report_id": report_id, "revision_id": revision["revision_id"],
                    "comparison": "IMPROVED", "created_at": "2026-01-01T00:00:00Z",
                })
                with self.assertRaisesRegex(EvidenceError, "bind a candidate hash"):
                    self.manager.attach_evaluation(revision["revision_id"], report_id)
                revision["eval_report_id"] = report_id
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

    def test_installed_publication_refuses_missing_after_snapshot(self) -> None:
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
        with self.assertRaisesRegex(EvidenceError, "snapshot is missing"):
            self.manager.recover_publications()
        self.assertEqual(self.manager.store.get_revision(revision["revision_id"])["status"], "publishing")
        self.assertFalse((snapshot / "after").exists())
        self.assertEqual(package_hash(target), revision["candidate_hash"])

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

    def publish_with_exports(self):
        published = self.manager.publish(self.propose()["revision_id"], "human")
        exported = [self.manager.export("testing-verification", harness, self.root / harness)
                    for harness in ("codex", "kimi")]
        return published, exported

    def test_invalid_rule_disables_managed_copies_and_preserves_snapshots(self) -> None:
        published, exported = self.publish_with_exports()
        self.engine.archive(self.lesson["lesson_id"])
        result = self.manager.disable_invalid_skills()
        self.assertEqual(len(result["changed"]), 3)
        self.assertEqual(result["attention"], [])
        self.assertFalse((self.manager.skills / "testing-verification").exists())
        self.assertTrue(all(not Path(record["destination"]).exists() for record in exported))
        self.assertEqual(self.manager.store.registry()["skills"]["testing-verification"]["state"], "disabled")
        self.assertTrue(all(record["state"] == "disabled" for record in self.manager.store.exports().values()))
        snapshots = list((self.manager.archive / ".disabled-snapshots").rglob("SKILL.md"))
        self.assertEqual(len(snapshots), 3)
        self.assertTrue(all(file.read_text() == skill_content() for file in snapshots))
        self.assertEqual(self.manager.disable_invalid_skills(), {"changed": [], "attention": []})
        with self.assertRaisesRegex(EvidenceError, "inactive lessons"):
            self.manager.export("testing-verification", "codex", self.root / "other")
        self.assertEqual(self.manager.store.get_revision(published["revision_id"])["status"], "published")

    def test_scoped_disable_checks_only_selected_rule_copies(self) -> None:
        self.publish_with_exports()
        other = {**self.lesson, "lesson_id": "unrelated-rule", "statement": "A separate valid rule"}
        self.manager.store.create_lesson(other)
        name = "unrelated-skill"
        candidate = self.manager.propose(name, [other["lesson_id"]], skill_content(name=name), "")
        self.manager.publish(candidate["revision_id"], "human")
        self.engine.archive(self.lesson["lesson_id"])
        self.engine.archive(other["lesson_id"])
        unrelated = self.manager.skills / name
        original = package_hash
        def only_selected(path):
            self.assertNotEqual(path, unrelated)
            return original(path)
        with mock.patch("super_rsi.skills.package_hash", side_effect=only_selected):
            result = self.manager.disable_invalid_skills({self.lesson["lesson_id"]})
        self.assertEqual(len(result["changed"]), 3)
        self.assertEqual(result["attention"], [])
        self.assertTrue(unrelated.exists())
        self.assertEqual(self.manager.store.registry()["skills"][name]["state"], "active")
        self.assertEqual(self.manager.disable_invalid_skills({other["lesson_id"]})["attention"], [])
        self.assertFalse(unrelated.exists())

    def test_modified_copies_are_preserved_while_other_copies_stop(self) -> None:
        _, exports = self.publish_with_exports()
        canonical = self.manager.skills / "testing-verification" / "SKILL.md"
        first = Path(exports[0]["destination"]) / "SKILL.md"
        canonical.write_text("manual canonical")
        first.write_text("manual exported copy")
        self.engine.archive(self.lesson["lesson_id"])
        result = self.manager.disable_invalid_skills()
        self.assertEqual(canonical.read_text(), "manual canonical")
        self.assertEqual(first.read_text(), "manual exported copy")
        self.assertFalse(Path(exports[1]["destination"]).exists())
        self.assertEqual({item["kind"] for item in result["attention"]}, {"unmanaged"})
        self.assertEqual(len(result["attention"]), 2)
        self.assertEqual(self.manager.store.registry()["skills"]["testing-verification"]["state"], "disabled_with_unmanaged_changes")
        with self.manager.store.transaction() as connection:
            before = connection.total_changes
            self.assertEqual(len(self.manager.invalid_skill_attention()), 2)
            self.assertEqual(connection.total_changes, before)

    def test_locked_and_pinned_invalid_skills_only_report_attention(self) -> None:
        _, exports = self.publish_with_exports()
        self.engine.archive(self.lesson["lesson_id"])
        for field in ("locked", "pinned"):
            with self.subTest(field=field):
                self.manager.set_protection("testing-verification", locked=field == "locked", pinned=field == "pinned")
                before = self.manager.store.registry()
                result = self.manager.disable_invalid_skills()
                self.assertEqual(result["changed"], [])
                self.assertEqual(result["attention"][0]["kind"], "protected")
                self.assertEqual(self.manager.store.registry(), before)
                self.assertTrue((self.manager.skills / "testing-verification").exists())
                self.assertTrue(all(Path(record["destination"]).exists() for record in exports))

    def test_interruption_after_disable_intent_recovers_without_losing_package(self) -> None:
        self.manager.publish(self.propose()["revision_id"], "human")
        self.engine.archive(self.lesson["lesson_id"])
        with mock.patch.object(self.manager, "_finish_disable", side_effect=KeyboardInterrupt("crash")):
            with self.assertRaises(KeyboardInterrupt):
                self.manager.disable_invalid_skills()
        self.assertEqual(self.manager.store.registry()["skills"]["testing-verification"]["state"], "disabling")
        self.assertTrue((self.manager.skills / "testing-verification").exists())
        recovered = SkillManager(self.root, self.engine)
        result = recovered.disable_invalid_skills(set())
        self.assertEqual(result["attention"], [])
        self.assertFalse((recovered.skills / "testing-verification").exists())
        self.assertEqual(recovered.store.registry()["skills"]["testing-verification"]["state"], "disabled")
        self.assertEqual(len(list((self.manager.archive / ".disabled-snapshots").rglob("SKILL.md"))), 1)

    def test_manual_edit_after_disable_intent_is_preserved(self) -> None:
        self.manager.publish(self.propose()["revision_id"], "human")
        self.engine.archive(self.lesson["lesson_id"])
        original = self.manager._finish_disable
        target = self.manager.skills / "testing-verification" / "SKILL.md"
        def edit_after_intent(copy, snapshot):
            target.write_text("manual change after intent")
            return original(copy, snapshot)
        with mock.patch.object(self.manager, "_finish_disable", side_effect=edit_after_intent):
            result = self.manager.disable_invalid_skills()
        self.assertEqual(target.read_text(), "manual change after intent")
        self.assertEqual(result["attention"][0]["kind"], "unmanaged")
        self.assertEqual(next((self.manager.archive / ".disabled-snapshots").rglob("SKILL.md")).read_text(), skill_content())

    def test_disable_snapshot_failure_leaves_files_active_and_reports_error(self) -> None:
        self.manager.publish(self.propose()["revision_id"], "human")
        self.engine.archive(self.lesson["lesson_id"])
        with mock.patch("super_rsi.skills.sync_package", side_effect=OSError("disk full")):
            result = self.manager.disable_invalid_skills()
        self.assertEqual(result["changed"], [])
        self.assertEqual(result["attention"][0]["kind"], "disable_error")
        self.assertTrue((self.manager.skills / "testing-verification").exists())
        self.assertEqual(self.manager.store.registry()["skills"]["testing-verification"]["state"], "active")
        self.assertEqual(self.manager.disable_invalid_skills()["attention"], [])

    def test_old_export_is_disabled_even_when_current_revision_is_valid(self) -> None:
        first, exports = self.publish_with_exports()
        replacement = {**self.lesson, "lesson_id": "replacement", "statement": "Check relevant configured tests"}
        self.manager.store.create_lesson(replacement)
        candidate = self.manager.propose(
            "testing-verification", [replacement["lesson_id"]],
            skill_content(body="New corrected procedure"), first["after_hash"],
        )
        self.manager.publish(candidate["revision_id"], "human")
        self.engine.archive(self.lesson["lesson_id"])
        result = self.manager.disable_invalid_skills({self.lesson["lesson_id"]})
        self.assertEqual(len(result["changed"]), 2)
        self.assertEqual(result["attention"], [])
        self.assertTrue((self.manager.skills / "testing-verification").exists())
        self.assertEqual(self.manager.store.registry()["skills"]["testing-verification"]["state"], "active")
        self.assertTrue(all(not Path(record["destination"]).exists() for record in exports))

    def test_disable_refuses_an_outer_transaction_before_touching_files(self) -> None:
        self.manager.publish(self.propose()["revision_id"], "human")
        self.engine.archive(self.lesson["lesson_id"])
        with self.manager.store.transaction():
            with self.assertRaisesRegex(EvidenceError, "事务外"):
                self.manager.disable_invalid_skills()
        self.assertTrue((self.manager.skills / "testing-verification").exists())
        self.assertEqual(self.manager.store.registry()["skills"]["testing-verification"]["state"], "active")

    def test_manual_edit_during_disable_rename_is_restored_and_reported(self) -> None:
        self.manager.publish(self.propose()["revision_id"], "human")
        self.engine.archive(self.lesson["lesson_id"])
        target = self.manager.skills / "testing-verification"
        original = Path.rename
        def edit_during_move(path, destination):
            result = original(path, destination)
            if path == target:
                (Path(destination) / "SKILL.md").write_text("manual change during move")
            return result
        with mock.patch.object(Path, "rename", edit_during_move):
            result = self.manager.disable_invalid_skills()
        self.assertEqual((target / "SKILL.md").read_text(), "manual change during move")
        self.assertEqual(result["attention"][0]["kind"], "unmanaged")
        self.assertEqual(next((self.manager.archive / ".disabled-snapshots").rglob("SKILL.md")).read_text(), skill_content())

    def test_manually_replaced_directory_or_symlink_is_not_removed(self) -> None:
        self.manager.publish(self.propose()["revision_id"], "human")
        self.engine.archive(self.lesson["lesson_id"])
        target = self.manager.skills / "testing-verification"
        original = self.root / "manual-package"
        target.rename(original)
        target.symlink_to(original, target_is_directory=True)
        result = self.manager.disable_invalid_skills()
        self.assertTrue(target.is_symlink())
        self.assertEqual((original / "SKILL.md").read_text(), skill_content())
        self.assertEqual(result["attention"][0]["kind"], "unmanaged")

    def test_quarantined_rule_stops_its_published_skill(self) -> None:
        self.publish_with_exports()
        self.engine.recall("test counts", task_id="later", session_id="later")
        self.engine.apply_review({
            "task_id": "later", "session_id": "later", "lesson": None,
            "applications": [{
                "lesson_id": self.lesson["lesson_id"], "result": "harmed",
                "outcome_source": "test", "observation_summary": "The rule caused an invalid check",
            }],
        })
        self.assertEqual(self.engine.store.get_lesson(self.lesson["lesson_id"])["status"], "quarantined")
        result = self.manager.disable_invalid_skills()
        self.assertEqual(result["attention"], [])
        self.assertFalse((self.manager.skills / "testing-verification").exists())
        self.assertEqual(len(result["changed"]), 3)

    def test_unreadable_copy_reports_error_without_blocking_other_exports(self) -> None:
        _, exports = self.publish_with_exports()
        self.engine.archive(self.lesson["lesson_id"])
        target = self.manager.skills / "testing-verification"
        original = package_hash
        def unreadable(path):
            if path == target:
                raise PermissionError("cannot read canonical package")
            return original(path)
        with mock.patch("super_rsi.skills.package_hash", side_effect=unreadable):
            result = self.manager.disable_invalid_skills()
            self.assertEqual(self.manager.invalid_skill_attention()[0]["kind"], "disable_error")
        self.assertEqual(len(result["changed"]), 2)
        self.assertEqual(result["attention"][0]["kind"], "disable_error")
        self.assertTrue(target.exists())
        self.assertTrue(all(not Path(record["destination"]).exists() for record in exports))

    def test_edit_during_disabled_metadata_commit_is_restored_and_reported(self) -> None:
        self.manager.publish(self.propose()["revision_id"], "human")
        self.engine.archive(self.lesson["lesson_id"])
        target = self.manager.skills / "testing-verification"
        original = self.manager._set_copy_state
        mutated = []
        def edit_at_commit(copy, state):
            result = original(copy, state)
            if state == "disabled" and not mutated:
                snapshot = self.manager._disable_snapshot(copy)
                tombstone = self.manager._disable_tombstone(copy, snapshot)
                (tombstone / "SKILL.md").write_text("manual edit at metadata commit")
                mutated.append(True)
            return result
        with mock.patch.object(self.manager, "_set_copy_state", side_effect=edit_at_commit):
            result = self.manager.disable_invalid_skills()
        self.assertEqual((target / "SKILL.md").read_text(), "manual edit at metadata commit")
        self.assertEqual(result["attention"][0]["kind"], "unmanaged")
        self.assertEqual(self.manager.invalid_skill_attention()[0]["kind"], "unmanaged")

    def test_recreated_original_path_is_preserved_and_reported(self) -> None:
        self.manager.publish(self.propose()["revision_id"], "human")
        self.engine.archive(self.lesson["lesson_id"])
        target = self.manager.skills / "testing-verification"
        original = Path.rename
        def recreate_after_move(path, destination):
            result = original(path, destination)
            if path == target:
                target.mkdir()
                (target / "SKILL.md").write_text(skill_content())
            return result
        with mock.patch.object(Path, "rename", recreate_after_move):
            result = self.manager.disable_invalid_skills()
        self.assertEqual((target / "SKILL.md").read_text(), skill_content())
        self.assertEqual(result["attention"][0]["kind"], "unmanaged")
        self.assertEqual(self.manager.invalid_skill_attention()[0]["kind"], "unmanaged")
        self.assertTrue(list(target.parent.glob(".testing-verification.disabled-*")))

    def test_moved_original_is_archived_without_recursive_cleanup(self) -> None:
        import shutil
        self.manager.publish(self.propose()["revision_id"], "human")
        self.engine.archive(self.lesson["lesson_id"])
        deleted_sources = []
        original = shutil.rmtree
        def cleanup(path, *args, **kwargs):
            if ".disabled-" in Path(path).name:
                deleted_sources.append(str(path))
                (Path(path) / "SKILL.md").write_text("late editor write")
            return original(path, *args, **kwargs)
        with mock.patch("super_rsi.skills.shutil.rmtree", side_effect=cleanup):
            result = self.manager.disable_invalid_skills()
        self.assertEqual(result["attention"], [])
        self.assertEqual(deleted_sources, [])
        moved = list((self.manager.archive / ".disabled-sources").rglob("SKILL.md"))
        self.assertEqual(len(moved), 1)
        self.assertEqual(moved[0].read_text(), skill_content())

    def test_late_edit_to_retained_original_is_detected_on_read_and_retry(self) -> None:
        self.manager.publish(self.propose()["revision_id"], "human")
        self.engine.archive(self.lesson["lesson_id"])
        self.manager.disable_invalid_skills()
        moved = next((self.manager.archive / ".disabled-sources").rglob("SKILL.md"))
        moved.write_text("late editor modification")
        with self.manager.store.transaction() as connection:
            before = connection.total_changes
            self.assertEqual(self.manager.invalid_skill_attention()[0]["kind"], "unmanaged")
            self.assertEqual(connection.total_changes, before)
        result = self.manager.disable_invalid_skills()
        target = self.manager.skills / "testing-verification" / "SKILL.md"
        self.assertEqual(target.read_text(), "late editor modification")
        self.assertEqual(result["attention"][0]["kind"], "unmanaged")
        self.assertEqual(self.manager.store.registry()["skills"]["testing-verification"]["state"], "disabled_with_unmanaged_changes")

    def test_cross_device_move_keeps_source_and_reports_recoverable_error(self) -> None:
        import errno
        self.manager.publish(self.propose()["revision_id"], "human")
        self.engine.archive(self.lesson["lesson_id"])
        original = Path.rename
        def cross_device(path, destination):
            if ".disabled-" in path.name:
                raise OSError(errno.EXDEV, "cross-device move", str(path))
            return original(path, destination)
        with mock.patch.object(Path, "rename", cross_device):
            result = self.manager.disable_invalid_skills()
        self.assertEqual(result["attention"][0]["kind"], "disable_error")
        tombstone = next(self.manager.skills.glob(".testing-verification.disabled-*"))
        self.assertEqual((tombstone / "SKILL.md").read_text(), skill_content())
        self.assertEqual(self.manager.invalid_skill_attention()[0]["kind"], "disable_error")
        self.assertEqual(self.manager.disable_invalid_skills()["attention"], [])
        self.assertFalse(tombstone.exists())
        self.assertEqual(next((self.manager.archive / ".disabled-sources").rglob("SKILL.md")).read_text(), skill_content())

    def test_ordinary_disabled_named_skill_cannot_overwrite_lifecycle_backups(self) -> None:
        self.manager.publish(self.propose()["revision_id"], "human")
        self.engine.archive(self.lesson["lesson_id"])
        self.manager.disable_invalid_skills()
        snapshot = next((self.manager.archive / ".disabled-snapshots").rglob("SKILL.md"))
        moved = next((self.manager.archive / ".disabled-sources").rglob("SKILL.md"))
        expected_snapshot, expected_source = snapshot.read_bytes(), moved.read_bytes()
        replacement = {**self.lesson, "lesson_id": "valid-other-rule", "statement": "A valid distinct rule"}
        self.manager.store.create_lesson(replacement)
        for name in ("disabled", "disabled-source"):
            candidate = self.manager.propose(name, [replacement["lesson_id"]], skill_content(name=name), "")
            self.manager.publish(candidate["revision_id"], "human")
        self.engine.archive(replacement["lesson_id"])
        self.assertEqual(self.manager.disable_invalid_skills()["attention"], [])
        self.assertTrue((self.manager.archive / ".disabled-snapshots" / "disabled").is_dir())
        self.assertTrue((self.manager.archive / ".disabled-snapshots" / "disabled-source").is_dir())
        self.assertEqual(snapshot.read_bytes(), expected_snapshot)
        self.assertEqual(moved.read_bytes(), expected_source)

    def test_read_only_attention_detects_load_path_recreated_after_completed_disable(self) -> None:
        self.manager.publish(self.propose()["revision_id"], "human")
        self.engine.archive(self.lesson["lesson_id"])
        self.manager.disable_invalid_skills()
        target = self.manager.skills / "testing-verification"
        target.mkdir()
        (target / "SKILL.md").write_text(skill_content())
        with self.manager.store.transaction() as connection:
            before = connection.total_changes
            self.assertEqual(self.manager.invalid_skill_attention()[0]["kind"], "unmanaged")
            self.assertEqual(connection.total_changes, before)
        self.assertEqual((target / "SKILL.md").read_text(), skill_content())

    def test_package_hash_includes_binary_supporting_files(self) -> None:
        package = self.root / "hash-fixture"
        (package / "assets").mkdir(parents=True)
        (package / "SKILL.md").write_bytes(b"procedure\n")
        (package / "assets" / "data.bin").write_bytes(bytes([0, 255]))
        self.assertEqual(package_hash(package), "2137d879102b6f4614751ee1a874872f656db672582721dc8ad9b612e4789465")


if __name__ == "__main__":
    unittest.main()
