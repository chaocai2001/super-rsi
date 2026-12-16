from __future__ import annotations

import subprocess
import sys
import time
import unittest
from pathlib import Path

import test_skills as fixtures
from super_rsi.engine import LearningEngine
from super_rsi.schema import EvidenceError
from super_rsi.skills import SkillManager, package_hash, skill_lock

# Exit instead of raising: exception cleanup must not hide crash consistency bugs.
CRASH_WORKER = r'''
import os, shutil, sys
from pathlib import Path
from super_rsi.engine import LearningEngine
from super_rsi.skills import SkillManager
root, revision_id, operation, phase = sys.argv[1:]
manager = SkillManager(Path(root), LearningEngine(Path(root)))
if phase == "intent":
    original = manager._record_publication_intent
    def record(revision):
        original(revision)
        os._exit(73)
    manager._record_publication_intent = record
elif phase == "gap":
    original = Path.rename
    def rename(path, target):
        result = original(path, target)
        if path == manager.skills / "testing-verification":
            os._exit(73)
        return result
    Path.rename = rename
elif phase == "installed":
    manager._complete_publication = lambda revision: os._exit(73)
elif phase == "metadata":
    manager.store.update_skill = lambda *args, **kwargs: os._exit(73)
elif phase == "restored":
    original = Path.rename
    def rename(path, target):
        result = original(path, target)
        if path.name.endswith(".cancel.stage"):
            os._exit(73)
        return result
    Path.rename = rename
elif phase == "staging":
    original = shutil.copytree
    def copytree(source, target, *args, **kwargs):
        result = original(source, target, *args, **kwargs)
        if Path(target).name.endswith(".cancel.stage"):
            os._exit(73)
        return result
    shutil.copytree = copytree
if operation == "recover":
    manager.recover_publications()
else:
    getattr(manager, operation)(revision_id, "reviewer")
'''


class PublicationRecoveryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = fixtures.SkillManagerTest()
        self.fixture.setUp()
        self.root = self.fixture.root
        self.manager = self.fixture.manager

    def tearDown(self) -> None:
        self.fixture.tearDown()

    def crash(self, revision_id: str, operation: str, phase: str) -> dict:
        completed = subprocess.run(
            [sys.executable, "-c", CRASH_WORKER, str(self.root), revision_id, operation, phase],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(completed.returncode, 73, completed.stderr)
        pending = [revision for revision in self.manager.store.list_revisions() if revision["status"] == "publishing"]
        self.assertEqual(len(pending), 1)
        return pending[0]

    def scenario(self, kind: str) -> tuple[dict, str, str | None, str | None]:
        candidate = self.fixture.propose()
        if kind == "new":
            return candidate, "publish", None, candidate["candidate_hash"]
        first = self.manager.publish(candidate["revision_id"], "reviewer")
        if kind == "remove":
            return first, "rollback", first["after_hash"], None
        second = self.fixture.propose("Updated procedure", first["after_hash"])
        if kind == "update":
            return second, "publish", first["after_hash"], second["candidate_hash"]
        second = self.manager.publish(second["revision_id"], "reviewer")
        return second, "rollback", second["after_hash"], first["after_hash"]

    def test_crashes_recover_publish_update_restore_and_removal(self) -> None:
        for kind in ("new", "update", "restore", "remove"):
            for phase in ("intent", "gap", "installed", "metadata"):
                if kind == "new" and phase == "gap":
                    continue  # A new package has no active directory to move aside.
                with self.subTest(kind=kind, phase=phase):
                    self.fixture.tearDown()
                    self.fixture.setUp()
                    self.root = self.fixture.root
                    self.manager = self.fixture.manager
                    original, operation, base_hash, after_hash = self.scenario(kind)
                    intent = self.crash(original["revision_id"], operation, phase)
                    snapshot = self.manager.blobs / intent["revision_id"]
                    self.assertTrue((snapshot / "before").is_dir())
                    self.assertTrue((snapshot / "after").is_dir())
                    recovered = SkillManager(self.root, LearningEngine(self.root))
                    recovered.recover_publications()
                    completed = phase in {"installed", "metadata"} or (kind == "remove" and phase == "gap")
                    status = "published" if completed else "cancelled" if operation == "rollback" else "candidate"
                    saved = recovered.store.get_revision(intent["revision_id"])
                    self.assertEqual(saved["status"], status)
                    expected_hash = after_hash if completed else base_hash
                    self.assertEqual(package_hash(recovered.skills / "testing-verification"), expected_hash)
                    registry = recovered.store.registry()["skills"].get("testing-verification")
                    if completed:
                        self.assertEqual(registry["current_revision"], intent["revision_id"])
                        self.assertEqual(registry["package_hash"], after_hash)
                        if operation == "rollback":
                            self.assertEqual(recovered.store.get_revision(original["revision_id"])["status"], "rolled_back")
                            with self.assertRaises(EvidenceError):
                                recovered.rollback(original["revision_id"], "reviewer")
                    elif registry:
                        self.assertEqual(registry["package_hash"], base_hash)
                    self.assertFalse(recovered._publication_backup(intent).exists())
                    recovered.recover_publications()  # Recovery itself is idempotent.
                    self.assertEqual(recovered.store.get_revision(intent["revision_id"])["status"], status)

    def test_recovery_preserves_unknown_active_changes(self) -> None:
        candidate = self.fixture.propose()
        intent = self.crash(candidate["revision_id"], "publish", "installed")
        target = self.manager.skills / "testing-verification" / "SKILL.md"
        target.write_text("manual change")
        with self.assertRaisesRegex(EvidenceError, "unknown package state"):
            self.manager.recover_publications()
        self.assertEqual(target.read_text(), "manual change")
        self.assertEqual(self.manager.store.get_revision(intent["revision_id"])["status"], "publishing")

    def test_recovery_rejects_installed_release_after_its_lesson_is_archived(self) -> None:
        for kind in ("new", "update"):
            with self.subTest(kind=kind):
                self.tearDown()
                self.setUp()
                candidate, _, base, _ = self.scenario(kind)
                new_lesson = {**self.fixture.lesson, "lesson_id": "another"}
                self.manager.store.create_lesson(new_lesson)
                candidate = self.manager.propose(candidate["skill_name"], ["another"], candidate["content"], base or "")
                self.crash(candidate["revision_id"], "publish", "installed")
                self.fixture.engine.archive("another")
                self.manager.recover_publications()
                self.manager.recover_publications()
                self.assertEqual(package_hash(self.manager.skills / candidate["skill_name"]), base)
                self.assertEqual(self.manager.store.get_revision(candidate["revision_id"])["status"], "candidate")
                registry = self.manager.store.registry()["skills"].get(candidate["skill_name"], {})
                self.assertNotEqual(registry.get("current_revision"), candidate["revision_id"])

    def test_publication_rechecks_lesson_after_committing_intent(self) -> None:
        candidate = self.fixture.propose()
        record = self.manager._record_publication_intent
        def archive_after_intent(revision):
            record(revision)
            LearningEngine(self.root).archive(revision["lesson_ids"][0])
        self.manager._record_publication_intent = archive_after_intent
        with self.assertRaisesRegex(EvidenceError, "stable"):
            self.manager.publish(candidate["revision_id"], "reviewer")
        self.assertFalse((self.manager.skills / candidate["skill_name"]).exists())
        self.assertEqual(self.manager.store.get_revision(candidate["revision_id"])["status"], "candidate")

    def inactive_rollback(self, *, identical: bool = False) -> tuple[dict, dict]:
        first = self.manager.publish(self.fixture.propose()["revision_id"], "reviewer")
        second_lesson = {**self.fixture.lesson, "lesson_id": "lesson_second", "statement": "Independent rule"}
        self.manager.store.save_lesson(second_lesson)
        candidate = self.manager.propose(
            first["skill_name"], [second_lesson["lesson_id"]],
            first["content"] if identical else fixtures.skill_content(body="Updated procedure"), first["after_hash"],
        )
        second = self.manager.publish(candidate["revision_id"], "reviewer")
        intent = self.crash(second["revision_id"], "rollback", "intent" if identical else "installed")
        self.fixture.engine.archive(self.fixture.lesson["lesson_id"])
        return second, intent

    def test_recovery_cancels_inactive_rollback_even_with_identical_bytes(self) -> None:
        second, intent = self.inactive_rollback(identical=True)
        self.assertEqual(intent["base_hash"], intent["after_hash"])
        self.manager.recover_publications()
        self.assertEqual(self.manager.store.get_revision(intent["revision_id"])["status"], "cancelled")
        registry = self.manager.store.registry()["skills"][second["skill_name"]]
        self.assertEqual(registry["current_revision"], second["revision_id"])
        self.assertEqual(registry["state"], "active")

    def test_recovery_resumes_an_interrupted_rollback_cancellation(self) -> None:
        for phase in ("staging", "gap", "restored"):
            with self.subTest(phase=phase):
                self.tearDown()
                self.setUp()
                second, intent = self.inactive_rollback()
                self.crash(intent["revision_id"], "recover", phase)
                self.manager.recover_publications()
                self.manager.recover_publications()
                self.assertEqual(self.manager.store.get_revision(intent["revision_id"])["status"], "cancelled")
                self.assertEqual(self.manager.store.registry()["skills"][second["skill_name"]]["current_revision"],
                                 second["revision_id"])
                self.assertEqual(package_hash(self.manager.skills / second["skill_name"]), second["after_hash"])
                self.assertEqual(list(self.manager.skills.iterdir()), [self.manager.skills / second["skill_name"]])

    def test_inactive_restore_after_skill_removal_leaves_no_installed_copy(self) -> None:
        first = self.manager.publish(self.fixture.propose()["revision_id"], "reviewer")
        removed = self.manager.rollback(first["revision_id"], "reviewer")
        intent = self.crash(removed["revision_id"], "rollback", "installed")
        self.fixture.engine.archive(self.fixture.lesson["lesson_id"])
        self.crash(intent["revision_id"], "recover", "gap")
        self.manager.recover_publications()
        self.assertEqual(self.manager.store.get_revision(intent["revision_id"])["status"], "cancelled")
        self.assertEqual(self.manager.store.registry()["skills"][first["skill_name"]]["current_revision"],
                         removed["revision_id"])
        self.assertEqual(list(self.manager.skills.iterdir()), [])

    def test_rollback_cancellation_preserves_manual_changes_during_recovery(self) -> None:
        second, intent = self.inactive_rollback()
        self.crash(intent["revision_id"], "recover", "gap")
        target = self.manager.skills / second["skill_name"]
        target.mkdir()
        manual = target / "user.txt"
        manual.write_text("manual edit")
        with self.assertRaisesRegex(EvidenceError, "unknown package state"):
            self.manager.recover_publications()
        self.assertEqual(manual.read_text(), "manual edit")
        self.assertEqual(self.manager.store.get_revision(intent["revision_id"])["status"], "publishing")

    def test_disable_crashes_recover_after_intent_move_and_metadata_gap(self) -> None:
        script = r'''
import os,sys
from pathlib import Path
from super_rsi.engine import LearningEngine
from super_rsi.skills import SkillManager
root,phase=sys.argv[1:]
manager=SkillManager(Path(root),LearningEngine(Path(root)))
if phase == "intent":
    manager._finish_disable=lambda *args: os._exit(73)
elif phase == "move":
    original=Path.rename
    def rename(path,target):
        result=original(path,target)
        if path == manager.skills/"testing-verification": os._exit(73)
        return result
    Path.rename=rename
elif phase == "metadata":
    original=manager.store.update_skill
    def update(name,changes):
        if changes.get("state") == "disabled": os._exit(73)
        return original(name,changes)
    manager.store.update_skill=update
elif phase == "committed":
    original=manager.store.update_skill
    def update(name,changes):
        result=original(name,changes)
        if changes.get("state") == "disabled": os._exit(73)
        return result
    manager.store.update_skill=update
manager.disable_invalid_skills()
'''
        for phase in ("intent", "move", "metadata", "committed"):
            with self.subTest(phase=phase):
                self.fixture.tearDown()
                self.fixture.setUp()
                self.root = self.fixture.root
                self.manager = self.fixture.manager
                self.manager.publish(self.fixture.propose()["revision_id"], "human")
                self.fixture.engine.archive(self.fixture.lesson["lesson_id"])
                process = subprocess.run(
                    [sys.executable, "-c", script, str(self.root), phase],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(process.returncode, 73, process.stderr)
                record = self.manager.store.registry()["skills"]["testing-verification"]
                self.assertEqual(record["state"], "disabled" if phase == "committed" else "disabling")
                snapshots = list((self.manager.archive / ".disabled-snapshots").rglob("SKILL.md"))
                self.assertEqual(len(snapshots), 1)
                self.assertEqual(snapshots[0].read_text(), fixtures.skill_content())
                recovered = SkillManager(self.root, LearningEngine(self.root))
                self.assertEqual(recovered.disable_invalid_skills(set())["attention"], [])
                self.assertFalse((recovered.skills / "testing-verification").exists())
                self.assertEqual(recovered.store.registry()["skills"]["testing-verification"]["state"], "disabled")
                self.assertEqual(recovered.disable_invalid_skills(), {"changed": [], "attention": []})

    def test_skill_writes_wait_for_the_shared_file_lock(self) -> None:
        candidate = self.fixture.propose()
        marker = self.root / "ready"
        script = r'''
import sys
from pathlib import Path
from super_rsi.engine import LearningEngine
from super_rsi.skills import SkillManager
root, revision_id = sys.argv[1:]
manager = SkillManager(Path(root), LearningEngine(Path(root)))
(Path(root) / "ready").write_text("ready")
manager.publish(revision_id, "reviewer")
'''
        with skill_lock(self.root):
            process = subprocess.Popen(
                [sys.executable, "-c", script, str(self.root), candidate["revision_id"]],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                deadline = time.monotonic() + 5
                while not marker.exists() and process.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(marker.exists())
                self.assertIsNone(process.poll())
                self.assertEqual(self.manager.store.get_revision(candidate["revision_id"])["status"], "candidate")
            except BaseException:
                process.kill()
                process.communicate(timeout=5)
                raise
        _, error = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 0, error)
        self.assertEqual(self.manager.store.get_revision(candidate["revision_id"])["status"], "published")


if __name__ == "__main__":
    unittest.main()
