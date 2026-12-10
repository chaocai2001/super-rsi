from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .engine import LearningEngine
from .schema import EvidenceError, ValidationError, validate_revision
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
    return Path(configured) / "skills" if configured else DEFAULT_SKILL_ROOTS.get(harness)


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
        if source.is_dir() and (any(source.iterdir()) or not remove_if_empty):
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
    if expected is not None and actual != expected:
        raise EvidenceError("candidate package changed or disappeared; create and evaluate a new candidate")
    if actual is not None:
        return actual
    # Older metadata-only revisions remain evaluatable without writing their home.
    with tempfile.TemporaryDirectory(prefix="super-rsi-package-") as directory:
        package = Path(directory) / "candidate"
        materialize_revision(revision, package)
        return package_hash(package)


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
            if revision.get("revision_type") != "rollback":
                validated = self._validate_publication(revision["revision_id"], revision["approved_by"])
                if validated["base_hash"] != revision["base_hash"] or validated["after_hash"] != revision["after_hash"]:
                    raise EvidenceError("publication changed while preparing snapshots")
            self.store.save_revision(revision)

    def _install_publication(self, revision: dict) -> None:
        if package_hash(self.skills / revision["skill_name"]) != revision["base_hash"]:
            raise EvidenceError("skill changed after publication intent; replacement refused")
        replace_package(
            self.blobs / revision["revision_id"] / "after",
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
        # The previous protocol copied the after snapshot only after installation.
        # Its hash-matching active package can safely complete that interrupted step.
        if not after.is_dir():
            copy_package(target, after)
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
                    "last_used_at": revision["published_at"],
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
        has_scripts = self._has_scripts(revision)
        if evaluated_hash is None and has_scripts:
            raise EvidenceError("script evaluation must bind a candidate hash; evaluate again")
        if evaluated_hash is not None and evaluated_hash != current_hash:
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
        evaluation_id = revision.get("eval_report_id")
        if self._has_scripts(revision) and not evaluation_id:
            raise EvidenceError("skill packages containing scripts require an evaluation report")
        if evaluation_id:
            report = self.store.get_eval_report(evaluation_id)
            self._validate_evaluation(revision, report, current_hash)
            if report["comparison"] not in {"IMPROVED", "NO_CHANGE"}:
                raise EvidenceError(f"evaluation does not allow publication: {report['comparison']}")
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
            self._install_publication(revision)
            return self._complete_publication(revision)

    def rollback(self, revision_id: str, approved_by: str) -> dict:
        with skill_lock(self.root):
            self._reconcile_publications()
            if not approved_by.strip():
                raise EvidenceError("an explicit approver is required")
            with self.store.transaction():
                original = self.store.get_revision(revision_id)
                if original["status"] != "published":
                    raise EvidenceError("only a published revision can be rolled back")
                target = self.skills / original["skill_name"]
                if package_hash(target) != original["after_hash"]:
                    raise EvidenceError("skill has later changes; refusing to roll them back")
            before = self.blobs / revision_id / "before"
            if not before.is_dir():
                raise EvidenceError("rollback snapshot is missing")
            restored_hash = package_hash(before) if any(before.iterdir()) else None
            if restored_hash != original["base_hash"]:
                raise EvidenceError("rollback snapshot has unknown changes")
            rollback = {
                "schema_version": 1, "revision_id": new_id("revision"),
                "skill_name": original["skill_name"], "lesson_ids": original["lesson_ids"],
                "content": (before / "SKILL.md").read_text(encoding="utf-8") if (before / "SKILL.md").is_file() else "",
                "status": "publishing", "revision_type": "rollback", "rollback_of": revision_id,
                "base_hash": original["after_hash"], "after_hash": restored_hash,
                "approved_by": approved_by, "created_at": utc_now(), "published_at": utc_now(),
            }
            self._prepare_publication(rollback, before)
            self._record_publication_intent(rollback)
            self._install_publication(rollback)
            return self._complete_publication(rollback)

    def export(self, skill_name: str, harness: str, destination: Path | None = None, force: bool = False) -> dict:
        with skill_lock(self.root):
            self._reconcile_publications()
            with self.store.transaction():
                source = self.skills / skill_name
                source_hash = package_hash(source)
                if not source_hash:
                    raise EvidenceError(f"published skill not found: {skill_name}")
                registry = self.store.registry().get("skills", {}).get(skill_name, {})
                if registry.get("package_hash") != source_hash:
                    raise EvidenceError("canonical skill differs from its published registry hash")
                destination_root = destination or skill_root(harness)
                if not destination_root:
                    raise ValidationError(f"unknown harness or missing destination: {harness}")
                target = destination_root / skill_name
                exports = self.store.exports()
                key = f"{harness}:{skill_name}"
                previous = exports.get(key)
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

    def record_use(self, skill_name: str) -> dict:
        with skill_lock(self.root):
            self._reconcile_publications()
            with self.store.transaction():
                registry = self.store.registry()
                if skill_name not in registry.get("skills", {}):
                    raise KeyError(f"unknown published skill: {skill_name}")
                return self.store.update_skill(skill_name, {"last_used_at": utc_now()})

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

    def curate(self, stale_after_days: int = 14, archive_after_days: int = 30) -> dict:
        with skill_lock(self.root):
            self._reconcile_publications()
            with self.store.transaction():
                registry = self.store.registry()
                now = datetime.now(timezone.utc)
                changed = []
                for name, record in registry.get("skills", {}).items():
                    if not record.get("agent_created") or record.get("locked") or record.get("pinned"):
                        continue
                    if record.get("state") == "archived":
                        continue
                    timestamp = record.get("last_used_at") or record["published_at"]
                    last_used = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
                    age = (now - last_used).days
                    if age >= archive_after_days:
                        active = self.skills / name
                        replace_package(active, self.archive / name)
                        shutil.rmtree(active)
                        record.update({"state": "archived", "archived_at": utc_now()})
                        self._archive_exports(name)
                        changed.append({"skill_name": name, "state": "archived"})
                    elif age >= stale_after_days and record.get("state") != "stale":
                        record["state"] = "stale"
                        changed.append({"skill_name": name, "state": "stale"})
                for item in changed:
                    name = item["skill_name"]
                    record = registry["skills"][name]
                    self.store.update_skill(name, {"state": record["state"], "archived_at": record["archived_at"]})
                return {"changed": changed}

    def restore(self, skill_name: str) -> dict:
        with skill_lock(self.root):
            self._reconcile_publications()
            with self.store.transaction():
                registry = self.store.registry()
                record = registry.get("skills", {}).get(skill_name)
                if not record or record.get("state") != "archived":
                    raise EvidenceError(f"skill is not archived: {skill_name}")
                if (self.skills / skill_name).exists():
                    raise EvidenceError(f"an active skill already occupies: {skill_name}")
                replace_package(self.archive / skill_name, self.skills / skill_name)
                shutil.rmtree(self.archive / skill_name)
                record.update({"state": "active", "last_used_at": utc_now(), "archived_at": None})
                return self.store.update_skill(skill_name, {
                    "state": record["state"], "last_used_at": record["last_used_at"], "archived_at": None,
                })

    def _archive_exports(self, skill_name: str) -> None:
        exports = self.store.exports()
        for key, record in exports.items():
            if record["skill_name"] != skill_name:
                continue
            destination = Path(record["destination"])
            if destination.is_dir() and package_hash(destination) == record["destination_hash"]:
                shutil.rmtree(destination)
            record["state"] = "archived" if not destination.exists() else "archived_with_unmanaged_changes"
            self.store.save_export(key, record)
