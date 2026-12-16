from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .engine import LearningEngine
from .schema import EvidenceError, ValidationError, compare_evaluation_cases, validate_revision
from .util import canonical_json, content_hash, new_id, utc_now

SKILL_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
SUPPORTING_DIRECTORIES = {"references", "templates", "scripts", "assets"}
DEFAULT_SKILL_ROOTS = {
    "kimi": Path.home() / ".kimi-code" / "skills",
    "codex": Path.home() / ".codex" / "skills",
    "claude": Path.home() / ".claude" / "skills",
    "opencode": Path.home() / ".config" / "opencode" / "skills",
}


def skill_root(harness: str) -> Path | None:
    """Resolve installation, checks, and export paths consistently."""
    environment = {"kimi": "KIMI_CODE_HOME", "claude": "CLAUDE_CONFIG_DIR"}
    configured = os.environ.get(environment.get(harness, ""))
    if configured:
        return Path(configured) / "skills"
    if harness == "opencode" and os.environ.get("XDG_CONFIG_HOME"):
        return Path(os.environ["XDG_CONFIG_HOME"]) / "opencode" / "skills"
    return DEFAULT_SKILL_ROOTS.get(harness)


@contextmanager
def skill_lock(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    with (root / "skills.lock").open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def package_hash(path: Path) -> str | None:
    if not path.is_dir():
        return None
    files = {
        str(file.relative_to(path)): content_hash(file.read_bytes().hex())
        for file in sorted(path.rglob("*"))
        if file.is_file()
    }
    return content_hash(canonical_json(files))


def copy_package(source: Path, destination: Path) -> None:
    if destination.exists():
        shutil.rmtree(destination)
    destination.mkdir(parents=True)
    if source.is_dir():
        shutil.copytree(source, destination, dirs_exist_ok=True)


def sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def sync_package(path: Path) -> None:
    """Persist snapshot bytes and directory entries before a database intent."""
    for file in path.rglob("*"):
        if file.is_file():
            with file.open("rb") as handle:
                os.fsync(handle.fileno())
    directories = [path, *(file for file in path.rglob("*") if file.is_dir())]
    for directory in sorted(directories, key=lambda item: len(item.parts), reverse=True):
        sync_directory(directory)


def replace_package(
    source: Path, target: Path, remove_if_empty: bool = False, *,
    backup: Path | None = None, durable: bool = False,
) -> None:
    """Stage the complete package before moving the active directory."""
    target.parent.mkdir(parents=True, exist_ok=True)
    old = backup or target.parent / f".{target.name}.old-{os.getpid()}"
    if old.exists():
        raise EvidenceError(f"unrecovered package backup: {old}")
    staged = old.with_name(old.name + ".stage")
    if staged.exists():
        raise EvidenceError(f"unrecovered staged package: {staged}")
    had_target = target.exists()
    try:
        if not remove_if_empty or any(source.iterdir()):
            shutil.copytree(source, staged)
            if durable:
                sync_package(staged)
        if durable:
            sync_directory(target.parent)
        if target.exists():
            target.rename(old)
            if durable:
                sync_directory(target.parent)
        if staged.exists():
            staged.rename(target)
        if durable:
            sync_directory(target.parent)
    except BaseException:
        if old.exists():
            if target.exists():
                shutil.rmtree(target)
            old.rename(target)
        elif not had_target and target.exists():
            shutil.rmtree(target)
        raise
    finally:
        if staged.exists():
            shutil.rmtree(staged)
    # Cleanup may be interrupted halfway; never restore a partially deleted backup.
    if old.exists():
        shutil.rmtree(old)
        if durable:
            sync_directory(target.parent)


def materialize_revision(revision: dict, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    (destination / "SKILL.md").write_text(revision["content"], encoding="utf-8")
    for relative, content in revision.get("files", {}).items():
        validate_supporting_path(relative)
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def revision_package_hash(candidates: Path, revision: dict) -> str:
    candidate = candidates / revision["revision_id"]
    actual = package_hash(candidate)
    expected = revision.get("candidate_hash")
    if not isinstance(expected, str) or not expected:
        raise EvidenceError("candidate must bind a package hash; create a new candidate")
    if actual != expected:
        raise EvidenceError("candidate package changed or disappeared; create and evaluate a new candidate")
    if not (candidate / "SKILL.md").is_file():
        raise EvidenceError("candidate package must contain SKILL.md")
    return actual


def validate_skill_content(name: str, content: str) -> None:
    if not SKILL_NAME.fullmatch(name):
        raise ValidationError(f"invalid skill name: {name!r}")
    if not content.startswith("---\n"):
        raise ValidationError("SKILL.md must start with YAML frontmatter")
    end = content.find("\n---\n", 4)
    if end < 0:
        raise ValidationError("SKILL.md frontmatter is not closed")
    frontmatter = content[4:end]
    body = content[end + 5:]
    name_match = re.search(r"^name:\s*([^\n]+)$", frontmatter, re.MULTILINE)
    description_match = re.search(r"^description:\s*([^\n]+)$", frontmatter, re.MULTILINE)
    if not name_match or name_match.group(1).strip().strip("'\"") != name:
        raise ValidationError("frontmatter name must match the skill directory")
    if not description_match or not description_match.group(1).strip():
        raise ValidationError("frontmatter description is required")
    if len(description_match.group(1).strip()) > 1024 or not body.strip():
        raise ValidationError("description is too long or SKILL.md body is empty")


def validate_supporting_path(path: str) -> None:
    candidate = Path(path)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise ValidationError(f"unsafe supporting file path: {path}")
    if len(candidate.parts) < 2 or candidate.parts[0] not in SUPPORTING_DIRECTORIES:
        raise ValidationError(f"supporting files must be under {sorted(SUPPORTING_DIRECTORIES)}")


class SkillManager:
    def __init__(self, root: Path, engine: LearningEngine):
        self.root = root
        self.engine = engine
        self.store = engine.store
        self.skills = root / "skills"
        self.candidates = root / "candidates"
        self.archive = root / "archive"
        self.blobs = root / "revision_blobs"

    def recover_publications(self) -> None:
        with skill_lock(self.root):
            self._reconcile_publications()

    def _publication_backup(self, revision: dict) -> Path:
        return self.skills / f".{revision['skill_name']}.old-{revision['revision_id']}"

    def _cleanup_publication(self, revision: dict) -> None:
        backup = self._publication_backup(revision)
        if backup.exists() and package_hash(backup) == revision["base_hash"]:
            shutil.rmtree(backup)
        # Preserve changed or partially cleaned backups; the durable snapshot is authoritative.
        staged = backup.with_name(backup.name + ".stage")
        if staged.exists():
            shutil.rmtree(staged)

    def _reconcile_publications(self) -> None:
        for revision in self.store.list_revisions():
            if revision["status"] != "publishing":
                continue
            target = self.skills / revision["skill_name"]
            actual = package_hash(target)
            backup = self._publication_backup(revision)
            with self.store.transaction():
                cancel_backup = backup.with_name(backup.name + ".cancel")
                if cancel_backup.exists() or (
                    actual == revision["after_hash"] and not self._publication_allowed(revision)
                ):
                    self._restore_cancelled_publication(revision, target, cancel_backup)
                    continue
                if actual == revision["after_hash"]:
                    self._complete_publication(revision)
                elif actual == revision["base_hash"]:
                    self._cancel_publication(revision)
                elif actual is None and backup.is_dir() and package_hash(backup) == revision["base_hash"]:
                    backup.rename(target)
                    self._cancel_publication(revision)
                else:
                    raise EvidenceError(f"unknown package state for {revision['skill_name']}; recovery refused")
            self._cleanup_publication(revision)

    def _publication_allowed(self, revision: dict) -> bool:
        if revision.get("revision_type") == "rollback":
            original = self.store.get_revision(revision["rollback_of"])
            return not self._inactive_lesson_ids(self._base_revision_id(original))
        return all(self.store.get_lesson(key)["status"] == "stable" for key in revision["lesson_ids"])

    def _restore_cancelled_publication(self, revision: dict, target: Path, backup: Path) -> None:
        before = self.blobs / revision["revision_id"] / "before"
        if not before.is_dir():
            raise EvidenceError("publication snapshot is missing; recovery refused")
        base = revision["base_hash"]
        rejected = revision["after_hash"]
        if (package_hash(before) if any(before.iterdir()) else None) != base:
            raise EvidenceError("publication snapshot has unknown changes; recovery refused")
        if target.is_symlink() or (target.exists() and not target.is_dir()):
            raise EvidenceError("unknown package state during publication recovery")
        actual = package_hash(target)
        staged = backup.with_name(backup.name + ".stage")
        if actual != base:
            if actual is None and backup.is_dir() and package_hash(backup) == rejected and package_hash(staged) == base:
                # replace_package persisted the restored package before moving the rejected one.
                staged.rename(target)
                sync_directory(target.parent)
            elif actual == rejected and not backup.exists():
                if staged.exists():
                    # The previous process stopped while staging; the active directory is intact.
                    shutil.rmtree(staged)
                replace_package(before, target, remove_if_empty=base is None, backup=backup, durable=True)
            else:
                raise EvidenceError("unknown package state during publication recovery")
        if backup.is_dir() and package_hash(backup) == rejected:
            shutil.rmtree(backup)
        self._cancel_publication(revision)

    def _cancel_publication(self, revision: dict) -> None:
        self._cleanup_publication(revision)
        target = self.skills / revision["skill_name"]
        if target.is_dir():
            sync_package(target)
        if self.skills.is_dir():
            sync_directory(self.skills)
        sync_directory(self.root)
        revision["status"] = "cancelled" if revision.get("revision_type") == "rollback" else "candidate"
        revision["after_hash"] = None
        with self.store.transaction():
            self.store.save_revision(revision)

    def _prepare_publication(self, revision: dict, source: Path) -> None:
        snapshot = self.blobs / revision["revision_id"]
        target = self.skills / revision["skill_name"]
        copy_package(target, snapshot / "before")
        before_hash = package_hash(snapshot / "before") if any((snapshot / "before").iterdir()) else None
        if before_hash != revision["base_hash"]:
            raise EvidenceError("skill changed while preparing its publication snapshot")
        copy_package(source, snapshot / "after")
        after_hash = package_hash(snapshot / "after") if any((snapshot / "after").iterdir()) else None
        if after_hash != revision["after_hash"]:
            raise EvidenceError("candidate changed while preparing its publication snapshot")
        sync_package(snapshot / "before")
        sync_package(snapshot / "after")
        for directory in (snapshot, self.blobs, self.root):
            sync_directory(directory)

    def _record_publication_intent(self, revision: dict) -> None:
        # Commit before touching the active package: SQLite cannot roll back files.
        with self.store.transaction():
            if revision.get("revision_type") == "rollback":
                original = self.store.get_revision(revision["rollback_of"])
                self._require_active_lessons(revision["skill_name"], self._base_revision_id(original))
            else:
                validated = self._validate_publication(revision["revision_id"], revision["approved_by"])
                if validated["base_hash"] != revision["base_hash"] or validated["after_hash"] != revision["after_hash"]:
                    raise EvidenceError("publication changed while preparing snapshots")
            self.store.save_revision(revision)

            # Identical bytes can belong to different lessons in successive releases.
            previous = self.store.registry()["skills"].get(revision["skill_name"], {})
            self.store.save_revision_base(
                revision["revision_id"], previous.get("current_revision") if revision["base_hash"] else None,
            )

    def _install_publication(self, revision: dict) -> None:
        if package_hash(self.skills / revision["skill_name"]) != revision["base_hash"]:
            raise EvidenceError("skill changed after publication intent; replacement refused")
        source = self.blobs / revision["revision_id"] / "after"
        if not source.is_dir():
            raise EvidenceError("publication snapshot is missing; replacement refused")
        actual = package_hash(source) if any(source.iterdir()) else None
        if actual != revision["after_hash"]:
            raise EvidenceError("publication snapshot has unknown changes; replacement refused")
        replace_package(
            source,
            self.skills / revision["skill_name"],
            remove_if_empty=revision["after_hash"] is None,
            backup=self._publication_backup(revision), durable=True,
        )

    def _complete_publication(self, revision: dict) -> dict:
        target = self.skills / revision["skill_name"]
        if package_hash(target) != revision["after_hash"]:
            raise EvidenceError("installed package has unknown changes; publication refused")
        snapshots = self.blobs / revision["revision_id"]
        before = snapshots / "before"
        after = snapshots / "after"
        if not before.is_dir():
            raise EvidenceError("publication snapshot is missing; recovery refused")
        before_hash = package_hash(before) if any(before.iterdir()) else None
        if before_hash != revision["base_hash"]:
            raise EvidenceError("publication snapshot has unknown changes; recovery refused")
        if not after.is_dir():
            raise EvidenceError("publication snapshot is missing; recovery refused")
        after_hash = package_hash(after) if any(after.iterdir()) else None
        if after_hash != revision["after_hash"]:
            raise EvidenceError("publication snapshot has unknown changes; recovery refused")
        sync_package(after)
        sync_directory(snapshots)
        if target.is_dir():
            sync_package(target)
        sync_directory(self.skills)
        sync_directory(self.root)
        revision["status"] = "published"
        with self.store.transaction():
            self.store.save_revision(revision)
            registry_changes = {
                "current_revision": revision["revision_id"],
                "package_hash": revision["after_hash"],
                "state": "active",
            }
            if revision.get("revision_type") == "rollback":
                original = self.store.get_revision(revision["rollback_of"])
                original["status"] = "rolled_back"
                self.store.save_revision(original)
            else:
                registry_changes.update({
                    "agent_created": True,
                    "published_at": revision["published_at"],
                })
            self.store.update_skill(revision["skill_name"], registry_changes)
        return revision

    def draft(self, lesson_id: str, skill_name: str) -> dict:
        with skill_lock(self.root):
            self._reconcile_publications()
            with self.store.transaction():
                lesson = self.store.get_lesson(lesson_id)
                if lesson["status"] != "stable":
                    raise EvidenceError(f"only stable lessons can be drafted: {lesson_id}")
                scope = lesson["scope"]
                def one_line(value) -> str:
                    return " ".join(str(value).split())
                description = f"Use when {one_line(scope['when'])}."
                content = (
                    f"---\nname: {skill_name}\ndescription: {json.dumps(description, ensure_ascii=False)}\n---\n\n"
                    f"# Procedure\n\n1. {one_line(lesson['statement'])}\n\n"
                    f"## Scope\n\n- When: {one_line(scope['when'])}\n"
                    f"- Not when: {one_line(scope.get('not_when', 'unspecified'))}\n\n"
                    "## Verification\n\nRecord an external result before treating this lesson as helpful.\n"
                )
                return self._propose(
                    skill_name=skill_name,
                    lesson_ids=[lesson_id],
                    content=content,
                    expected_base_hash=package_hash(self.skills / skill_name) or "",
                )

    def propose(
        self, skill_name: str, lesson_ids: list[str], content: str,
        expected_base_hash: str, files: dict[str, str] | None = None,
    ) -> dict:
        with skill_lock(self.root):
            self._reconcile_publications()
            return self._propose(skill_name, lesson_ids, content, expected_base_hash, files)

    def _propose(
        self,
        skill_name: str,
        lesson_ids: list[str],
        content: str,
        expected_base_hash: str,
        files: dict[str, str] | None = None,
    ) -> dict:
        with self.store.transaction():
            validate_skill_content(skill_name, content)
            for lesson_id in lesson_ids:
                if self.store.get_lesson(lesson_id)["status"] != "stable":
                    raise EvidenceError(f"only stable lessons can produce skill candidates: {lesson_id}")
            current_hash = package_hash(self.skills / skill_name)
            if expected_base_hash != (current_hash or ""):
                raise EvidenceError("base hash mismatch; read the current skill before proposing a patch")
            revision_id = new_id("revision")
            candidate = self.candidates / revision_id
            materialize_revision({"content": content, "files": files or {}}, candidate)
            revision = {
                "schema_version": 1,
                "revision_id": revision_id,
                "skill_name": skill_name,
                "lesson_ids": lesson_ids,
                "content": content,
                "files": files or {},
                "status": "candidate",
                "base_hash": current_hash,
                "candidate_hash": package_hash(candidate),
                "created_at": utc_now(),
            }
            validate_revision(revision)
            self.store.save_revision(revision)
            return revision

    def attach_evaluation(self, revision_id: str, eval_report_id: str) -> dict:
        with skill_lock(self.root):
            self._reconcile_publications()
            with self.store.transaction():
                return self._attach_evaluation(revision_id, eval_report_id)

    def _has_scripts(self, revision: dict) -> bool:
        scripts = self.candidates / revision["revision_id"] / "scripts"
        return any(path.startswith("scripts/") for path in revision.get("files", {})) or any(
            path.is_file() for path in scripts.rglob("*")
        )

    def _validate_evaluation(self, revision: dict, report: dict, current_hash: str) -> None:
        if report["revision_id"] != revision["revision_id"]:
            raise EvidenceError("evaluation report belongs to a different revision")
        evaluated_hash = report.get("candidate_hash")
        if not isinstance(evaluated_hash, str) or not evaluated_hash:
            raise EvidenceError("evaluation must bind a candidate hash; evaluate again")
        if evaluated_hash != current_hash:
            raise EvidenceError("candidate differs from its evaluated package; evaluate again")

    def _attach_evaluation(self, revision_id: str, eval_report_id: str) -> dict:
        revision = self.store.get_revision(revision_id)
        if revision["status"] != "candidate":
            raise EvidenceError("evaluation can only be attached to a candidate")
        report = self.store.get_eval_report(eval_report_id)
        self._validate_evaluation(revision, report, revision_package_hash(self.candidates, revision))
        revision["eval_report_id"] = eval_report_id
        self.store.save_revision(revision)
        return revision

    def evaluation_blocker(self, revision: dict) -> str | None:
        evaluation_id = revision.get("eval_report_id")
        if not evaluation_id:
            return "missing" if self._has_scripts(revision) else None
        try:
            report = self.store.get_eval_report(evaluation_id)
            self._validate_evaluation(revision, report, revision["candidate_hash"])
            comparison = compare_evaluation_cases(report.get("cases", []))
        except (KeyError, TypeError, EvidenceError) as error:
            return str(error)
        return None if comparison in {"IMPROVED", "NO_CHANGE"} else comparison

    def _validate_publication(self, revision_id: str, approved_by: str) -> dict:
        if not approved_by.strip():
            raise EvidenceError("an explicit approver is required")
        revision = self.store.get_revision(revision_id)
        if revision["status"] != "candidate":
            raise EvidenceError(f"revision is not a candidate: {revision_id}")
        if self.store.registry()["skills"].get(revision["skill_name"], {}).get("locked"):
            raise EvidenceError(f"skill is locked: {revision['skill_name']}")
        for lesson_id in revision["lesson_ids"]:
            if self.store.get_lesson(lesson_id)["status"] != "stable":
                raise EvidenceError(f"lesson lost stable status: {lesson_id}")
        current_hash = revision_package_hash(self.candidates, revision)
        if not (self.candidates / revision_id).is_dir():
            raise EvidenceError("candidate package is missing; create a new candidate")
        blocker = self.evaluation_blocker(revision)
        if blocker == "missing":
            raise EvidenceError("skill packages containing scripts require an evaluation report")
        if blocker:
            raise EvidenceError(f"evaluation does not allow publication: {blocker}")
        if package_hash(self.skills / revision["skill_name"]) != revision["base_hash"]:
            raise EvidenceError("skill changed after the candidate was created")
        revision.update({
            "status": "publishing", "approved_by": approved_by,
            "published_at": utc_now(), "after_hash": current_hash,
        })
        return revision

    def publish(self, revision_id: str, approved_by: str) -> dict:
        with skill_lock(self.root):
            self._reconcile_publications()
            with self.store.transaction():
                revision = self._validate_publication(revision_id, approved_by)
            self._prepare_publication(revision, self.candidates / revision_id)
            self._record_publication_intent(revision)
            # Lesson changes use SQLite independently of the package lock.
            with self.store.transaction():
                if self._publication_allowed(revision):
                    self._install_publication(revision)
                    return self._complete_publication(revision)
                self._cancel_publication(revision)
            raise EvidenceError("lesson lost stable status during publication")

    def _base_revision_id(self, revision: dict) -> str | None:
        if revision["base_hash"] is None:
            return None
        recorded = self.store.recorded_revision_base(revision["revision_id"])
        if recorded is not None:
            return recorded["base_revision_id"]
        # Older snapshots contain only bytes. Recover the preceding publication in order.
        previous = max((
            item for item in self.store.list_revisions()
            if item["skill_name"] == revision["skill_name"]
            and item["status"] in {"published", "rolled_back"}
            and item["published_at"] < revision["published_at"]
        ), key=lambda item: item["published_at"], default=None)
        if previous and previous["after_hash"] != revision["base_hash"]:
            raise EvidenceError("cannot identify the revision supplying the rollback snapshot")
        return previous["revision_id"] if previous else None

    def _effective_lesson_ids(self, revision_id: str | None) -> list[str]:
        # Older rollback records cited the removed release. Follow their actual snapshots.
        while revision_id:
            revision = self.store.get_revision(revision_id)
            if revision.get("revision_type") != "rollback":
                return revision["lesson_ids"]
            original = self.store.get_revision(revision["rollback_of"])
            revision_id = self._base_revision_id(original)
        return []

    def rollback(self, revision_id: str, approved_by: str) -> dict:
        with skill_lock(self.root):
            self._reconcile_publications()
            if not approved_by.strip():
                raise EvidenceError("an explicit approver is required")
            with self.store.transaction():
                original = self.store.get_revision(revision_id)
                if original["status"] != "published":
                    raise EvidenceError("only a published revision can be rolled back")
                current = self.store.registry()["skills"][original["skill_name"]]
                if current["locked"]:
                    raise EvidenceError(f"skill is locked: {original['skill_name']}")
                target = self.skills / original["skill_name"]
                if current["current_revision"] != revision_id or package_hash(target) != original["after_hash"]:
                    raise EvidenceError("skill has later changes; refusing to roll them back")
            before = self.blobs / revision_id / "before"
            if not before.is_dir():
                raise EvidenceError("rollback snapshot is missing")
            restored_hash = package_hash(before) if any(before.iterdir()) else None
            if restored_hash != original["base_hash"]:
                raise EvidenceError("rollback snapshot has unknown changes")
            base_revision_id = self._base_revision_id(original)
            self._require_active_lessons(original["skill_name"], base_revision_id)
            rollback = {
                "schema_version": 1, "revision_id": new_id("revision"),
                "skill_name": original["skill_name"], "lesson_ids": self._effective_lesson_ids(base_revision_id),
                "content": (before / "SKILL.md").read_text(encoding="utf-8") if (before / "SKILL.md").is_file() else "",
                "status": "publishing", "revision_type": "rollback", "rollback_of": revision_id,
                "base_hash": original["after_hash"], "after_hash": restored_hash,
                "approved_by": approved_by, "created_at": utc_now(), "published_at": utc_now(),
            }
            self._prepare_publication(rollback, before)
            self._record_publication_intent(rollback)
            with self.store.transaction():
                self._require_active_lessons(original["skill_name"], base_revision_id)
                self._install_publication(rollback)
                return self._complete_publication(rollback)

    def _exports_by_destination(self) -> dict[Path, tuple[str, dict]]:
        # Older ledgers can name the same installed package under multiple harnesses.
        # Only its most recent export owns the bytes and any associated disable snapshot.
        destinations = {}
        for key, record in self.store.exports().items():
            path = Path(record["destination"])
            identity = path.parent.resolve() / path.name
            previous = destinations.get(identity)
            if previous is None or record["exported_at"] > previous[1]["exported_at"]:
                destinations[identity] = (key, record)
        return destinations

    def export(self, skill_name: str, harness: str, destination: Path | None = None, force: bool = False) -> dict:
        with skill_lock(self.root):
            self._reconcile_publications()
            with self.store.transaction():
                registry = self.store.registry().get("skills", {}).get(skill_name, {})
                self._require_active_lessons(skill_name, registry.get("current_revision"))
                if registry.get("state", "").startswith("disabl"):
                    raise EvidenceError(f"skill is disabled; approve a new revision before export: {skill_name}")
                source = self.skills / skill_name
                source_hash = package_hash(source)
                if not source_hash:
                    raise EvidenceError(f"published skill not found: {skill_name}")
                if registry.get("package_hash") != source_hash:
                    raise EvidenceError("canonical skill differs from its published registry hash")
                destination_root = destination or skill_root(harness)
                if not destination_root:
                    raise ValidationError(f"unknown harness or missing destination: {harness}")
                target = destination_root.absolute() / skill_name
                identity = target.parent.resolve() / skill_name
                key, previous = self._exports_by_destination().get(identity, (f"{harness}:{skill_name}:{identity}", None))
                if target.exists() and not force:
                    if not previous or package_hash(target) != previous.get("destination_hash"):
                        raise EvidenceError("destination has unmanaged changes; export refused")
                replace_package(source, target)
                record = {
                    "harness": harness,
                    "skill_name": skill_name,
                    "revision_id": registry["current_revision"],
                    "package_hash": source_hash,
                    "destination": str(target),
                    "destination_hash": package_hash(target),
                    "state": "active",
                    "exported_at": utc_now(),
                }
                self.store.save_export(key, record)
                return record

    def set_protection(self, skill_name: str, *, locked: bool | None = None, pinned: bool | None = None) -> dict:
        with skill_lock(self.root):
            self._reconcile_publications()
            with self.store.transaction():
                registry = self.store.registry()
                if skill_name not in registry.get("skills", {}):
                    raise KeyError(f"unknown published skill: {skill_name}")
                changes = {}
                if locked is not None:
                    changes["locked"] = locked
                if pinned is not None:
                    changes["pinned"] = pinned
                return self.store.update_skill(skill_name, changes)

    def _inactive_lesson_ids(self, revision_id: str | None, lesson_ids: set[str] | None = None) -> list[str]:
        inactive = []
        for lesson_id in self._effective_lesson_ids(revision_id):
            if lesson_ids is not None and lesson_id not in lesson_ids:
                continue
            try:
                status = self.store.get_lesson(lesson_id)["status"]
            except KeyError:
                status = "missing"
            if status in {"quarantined", "archived", "missing"}:
                inactive.append(lesson_id)
        return inactive

    def _require_active_lessons(self, skill_name: str, revision_id: str | None) -> None:
        inactive = self._inactive_lesson_ids(revision_id)
        if inactive:
            raise EvidenceError(f"skill references inactive lessons: {skill_name}: {', '.join(inactive)}")

    def _invalid_skill_copies(self, lesson_ids: set[str] | None = None) -> tuple[list[dict], list[dict]]:
        """Read each published copy's own revision, including stale exports."""
        copies = []
        attention = []
        exports = self._exports_by_destination()
        for name, registry in self.store.registry().get("skills", {}).items():
            locations = [{
                "skill_name": name, "kind": "canonical", "key": name, "record": registry,
                "revision_id": registry.get("current_revision"), "path": self.skills / name,
                "expected_hash": registry.get("package_hash"),
            }]
            locations.extend({
                "skill_name": name, "kind": "export", "key": key, "record": record,
                "revision_id": record["revision_id"], "path": Path(record["destination"]),
                "expected_hash": record["destination_hash"],
            } for key, record in exports.values() if record["skill_name"] == name)
            invalid_locations = []
            for location in locations:
                try:
                    selected = None if location["record"].get("state", "").startswith("disabl") else lesson_ids
                    inactive = self._inactive_lesson_ids(location["revision_id"], selected)
                except (KeyError, EvidenceError) as error:
                    attention.append({
                        "skill_name": name, "kind": "disable_error", "reason": str(error),
                        "target": str(location["path"]), "lesson_ids": [],
                    })
                    continue
                if inactive:
                    invalid_locations.append({**location, "lesson_ids": inactive})
            if not invalid_locations:
                continue
            if not registry.get("agent_created") or registry.get("locked") or registry.get("pinned"):
                attention.append({
                    "skill_name": name, "kind": "protected",
                    "reason": "关联规则已停用；Skill 被锁定、固定或不是程序管理，需要人工处理",
                    "lesson_ids": sorted({lesson_id for item in invalid_locations for lesson_id in item["lesson_ids"]}),
                })
                continue
            copies.extend(invalid_locations)
        return copies, attention

    @staticmethod
    def _copy_attention(copy: dict, kind: str, reason: str) -> dict:
        return {
            "skill_name": copy["skill_name"], "kind": kind, "reason": reason,
            "target": str(copy["path"]), "lesson_ids": copy["lesson_ids"],
        }

    def invalid_skill_attention(self) -> list[dict]:
        """Report protected or modified invalid packages without changing state."""
        copies, attention = self._invalid_skill_copies()
        for copy in copies:
            try:
                actual = package_hash(copy["path"])
                snapshot = self._disable_snapshot(copy)
                changed_source = self._changed_retained_source(copy, snapshot)
            except OSError as error:
                attention.append(self._copy_attention(copy, "disable_error", str(error)))
                continue
            if changed_source is not None:
                item = self._copy_attention(copy, "unmanaged", "停用后保留的源包被修改，需要处理")
                item["preserved_source"] = str(changed_source)
                attention.append(item)
            elif self._copy_modified(copy, actual):
                attention.append(self._copy_attention(copy, "unmanaged", "关联规则已停用；文件有手工修改，已保留"))
            elif copy["record"].get("state") in {"disabled", "disabled_with_unmanaged_changes"} and (
                copy["path"].exists() or copy["path"].is_symlink()
            ):
                attention.append(self._copy_attention(copy, "unmanaged", "Skill 加载路径曾被重新创建或手工干预，仍需处理"))
            elif self._disable_tombstone(copy, snapshot).exists() or copy["record"].get("state") == "disabling":
                attention.append(self._copy_attention(copy, "disable_error", "Skill 停用尚未完成，后台需要恢复"))
        return attention

    @staticmethod
    def _copy_modified(copy: dict, actual: str | None) -> bool:
        target = copy["path"]
        return target.is_symlink() or (
            target.exists() and (not target.is_dir() or actual != copy["expected_hash"])
        )

    def _disable_snapshot(self, copy: dict) -> Path:
        identity = "canonical" if copy["kind"] == "canonical" else "export-" + content_hash(copy["key"])[:20]
        return self.archive / ".disabled-snapshots" / copy["skill_name"] / copy["revision_id"] / identity

    def _set_copy_state(self, copy: dict, state: str) -> bool:
        if copy["record"].get("state") == state:
            return False
        if copy["kind"] == "canonical":
            self.store.update_skill(copy["key"], {"state": state})
        else:
            self.store.save_export(copy["key"], {**copy["record"], "state": state})
        copy["record"] = {**copy["record"], "state": state}
        return True

    def _prepare_disable(self, copy: dict, snapshot: Path) -> None:
        expected = copy["expected_hash"]
        if snapshot.exists():
            if package_hash(snapshot) != expected:
                raise EvidenceError("Skill 停用备份有未知修改，拒绝覆盖")
        else:
            snapshot.parent.mkdir(parents=True, exist_ok=True)
            staged = Path(tempfile.mkdtemp(prefix=f".{snapshot.name}.stage-", dir=snapshot.parent))
            try:
                shutil.copytree(copy["path"], staged, dirs_exist_ok=True)
                sync_package(staged)
                if package_hash(staged) != expected:
                    raise EvidenceError("Skill 在创建停用备份时被修改")
                staged.rename(snapshot)
            finally:
                if staged.exists():
                    shutil.rmtree(staged)
        sync_package(snapshot)
        for directory in (snapshot.parent, snapshot.parent.parent, snapshot.parent.parent.parent, self.archive, self.root):
            sync_directory(directory)
        # This intent must commit before moving files: SQLite cannot roll them back.
        self._set_copy_state(copy, "disabling")

    def _disable_tombstone(self, copy: dict, snapshot: Path) -> Path:
        target = copy["path"]
        return target.parent / f".{target.name}.disabled-{content_hash(str(snapshot))[:20]}"

    def _moved_source_root(self, copy: dict) -> Path:
        return self.archive / ".disabled-sources" / copy["skill_name"] / copy["revision_id"]

    def _retained_sources(self, copy: dict, snapshot: Path) -> list[Path]:
        tombstone = self._disable_tombstone(copy, snapshot)
        sources = [tombstone] if tombstone.exists() or tombstone.is_symlink() else []
        root = self._moved_source_root(copy)
        if root.is_dir():
            sources.extend(sorted(root.glob(snapshot.name + "-*")))
        return sources

    def _changed_retained_source(self, copy: dict, snapshot: Path) -> Path | None:
        for source in self._retained_sources(copy, snapshot):
            if source.is_symlink() or package_hash(source) != copy["expected_hash"]:
                return source
        return None

    def _preserve_retained_change(self, copy: dict, source: Path) -> dict:
        target = copy["path"]
        restored = False
        if not target.exists() and not target.is_symlink():
            try:
                original_parent = source.parent
                source.rename(target)
                restored = True
                sync_directory(original_parent)
                sync_directory(target.parent)
            except OSError:
                # A cross-device restore must not copy then delete bytes an editor may still hold.
                pass
        self._set_copy_state(copy, "disabled_with_unmanaged_changes")
        item = self._copy_attention(copy, "unmanaged", "停用期间或停用后的源包被修改，已保留")
        item["preserved_source"] = str(target if restored else source)
        return item

    def _archive_retained_source(self, copy: dict, source: Path, snapshot: Path) -> None:
        root = self._moved_source_root(copy)
        root.mkdir(parents=True, exist_ok=True)
        destination = root / (snapshot.name + "-" + new_id("source"))
        # Rename the original, never copy-and-delete it: an editor can write through an open descriptor.
        source.rename(destination)
        sync_directory(source.parent)
        for directory in (root, root.parent, root.parent.parent, self.archive, self.root):
            sync_directory(directory)

    def _finish_disable(self, copy: dict, snapshot: Path) -> dict | None:
        target = copy["path"]
        expected = copy["expected_hash"]
        if package_hash(snapshot) != expected:
            raise EvidenceError("Skill 停用备份丢失或被修改")
        changed_source = self._changed_retained_source(copy, snapshot)
        if changed_source is not None:
            return self._preserve_retained_change(copy, changed_source)
        actual = package_hash(target)
        if self._copy_modified(copy, actual):
            self._set_copy_state(copy, "disabled_with_unmanaged_changes")
            return self._copy_attention(copy, "unmanaged", "Skill 在停用前被手工修改，已保留")
        tombstone = self._disable_tombstone(copy, snapshot)
        if actual is not None:
            if tombstone.exists():
                self._archive_retained_source(copy, tombstone, snapshot)
            target.rename(tombstone)
            sync_directory(target.parent)
        changed_source = self._changed_retained_source(copy, snapshot)
        if changed_source is not None:
            return self._preserve_retained_change(copy, changed_source)
        self._set_copy_state(copy, "disabled")
        # Metadata may commit while an editor modifies the moved source or recreates the load path.
        changed_source = self._changed_retained_source(copy, snapshot)
        if changed_source is not None:
            return self._preserve_retained_change(copy, changed_source)
        if target.exists() or target.is_symlink():
            self._set_copy_state(copy, "disabled_with_unmanaged_changes")
            return self._copy_attention(copy, "unmanaged", "Skill 原加载路径在停用期间被重新创建，已保留")
        if tombstone.exists():
            self._archive_retained_source(copy, tombstone, snapshot)
        changed_source = self._changed_retained_source(copy, snapshot)
        if changed_source is not None:
            return self._preserve_retained_change(copy, changed_source)
        if target.exists() or target.is_symlink():
            self._set_copy_state(copy, "disabled_with_unmanaged_changes")
            return self._copy_attention(copy, "unmanaged", "Skill 原加载路径在归档期间被重新创建，已保留")
        return None

    def disable_invalid_skills(self, lesson_ids: set[str] | None = None) -> dict:
        """Durably stop unmodified copies of invalid rules, preserving recoverable bytes."""
        with self.store.read() as connection:
            if connection.in_transaction:
                raise EvidenceError("Skill 停用必须在独立数据库事务外执行")
        changed = []
        with skill_lock(self.root):
            reconciliation_error = None
            try:
                self._reconcile_publications()
            except (EvidenceError, OSError) as error:
                reconciliation_error = {
                    "skill_name": "publication", "kind": "disable_error",
                    "reason": str(error), "lesson_ids": [],
                }
            copies, attention = self._invalid_skill_copies(lesson_ids)
            if reconciliation_error:
                attention.append(reconciliation_error)
            for copy in copies:
                target = copy["path"]
                initial_state = copy["record"].get("state")
                try:
                    actual = package_hash(target)
                    if self._copy_modified(copy, actual):
                        self._set_copy_state(copy, "disabled_with_unmanaged_changes")
                        attention.append(self._copy_attention(copy, "unmanaged", "关联规则已停用；文件有手工修改，已保留"))
                    elif actual is None and initial_state != "disabling" and not self._retained_sources(copy, self._disable_snapshot(copy)):
                        self._set_copy_state(copy, "disabled")
                    else:
                        snapshot = self._disable_snapshot(copy)
                        if actual is not None and initial_state != "disabling":
                            self._prepare_disable(copy, snapshot)
                        item = self._finish_disable(copy, snapshot)
                        if item:
                            attention.append(item)
                    if copy["record"].get("state") != initial_state or (actual is not None and not target.exists()):
                        changed.append({
                            "skill_name": copy["skill_name"], "copy": copy["key"],
                            "state": copy["record"]["state"], "target": str(target),
                        })
                except (EvidenceError, OSError) as error:
                    item = self._copy_attention(copy, "disable_error", str(error))
                    item["preserved_sources"] = [str(path) for path in self._retained_sources(copy, self._disable_snapshot(copy))]
                    attention.append(item)
        return {"changed": changed, "attention": attention}
