from __future__ import annotations

import json
import os
import re
import shutil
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


def replace_package(source: Path, target: Path, remove_if_empty: bool = False) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    old = target.parent / f".{target.name}.old-{os.getpid()}"
    if old.exists():
        shutil.rmtree(old)
    if target.exists():
        target.rename(old)
    try:
        if source.is_dir() and (any(source.iterdir()) or not remove_if_empty):
            shutil.copytree(source, target)
        if old.exists():
            shutil.rmtree(old)
    except BaseException:
        if target.exists():
            shutil.rmtree(target)
        if old.exists():
            old.rename(target)
        raise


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
    if candidate.parts[0] not in SUPPORTING_DIRECTORIES or len(candidate.parts) < 2:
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
        self._reconcile_publications()

    def _reconcile_publications(self) -> None:
        for revision in self.store.list_revisions():
            if revision["status"] != "publishing":
                continue
            target_hash = package_hash(self.skills / revision["skill_name"])
            if target_hash == revision.get("candidate_hash"):
                revision["status"] = "published"
                self.store.save_revision(revision)
                self.store.update_skill(revision["skill_name"], {
                    "current_revision": revision["revision_id"],
                    "package_hash": revision["after_hash"],
                    "agent_created": True,
                    "state": "active",
                    "published_at": revision["published_at"],
                    "last_used_at": revision["published_at"],
                })
            elif target_hash == revision.get("base_hash"):
                revision["status"] = "candidate"
                revision["after_hash"] = None
                self.store.save_revision(revision)

    def draft(self, lesson_id: str, skill_name: str) -> dict:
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
            return self.propose(
                skill_name=skill_name,
                lesson_ids=[lesson_id],
                content=content,
                expected_base_hash=package_hash(self.skills / skill_name) or "",
            )

    def propose(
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
            candidate.mkdir(parents=True)
            (candidate / "SKILL.md").write_text(content, encoding="utf-8")
            for relative, file_content in (files or {}).items():
                validate_supporting_path(relative)
                target = candidate / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(file_content, encoding="utf-8")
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
        with self.store.transaction():
            revision = self.store.get_revision(revision_id)
            if revision["status"] != "candidate":
                raise EvidenceError("evaluation can only be attached to a candidate")
            report = self.store.get_eval_report(eval_report_id)
            if report["revision_id"] != revision_id:
                raise EvidenceError("evaluation report belongs to a different revision")
            revision["eval_report_id"] = eval_report_id
            self.store.save_revision(revision)
            return revision

    def publish(self, revision_id: str, approved_by: str) -> dict:
        with self.store.transaction():
            if not approved_by.strip():
                raise EvidenceError("an explicit approver is required")
            revision = self.store.get_revision(revision_id)
            if revision["status"] != "candidate":
                raise EvidenceError(f"revision is not a candidate: {revision_id}")
            if self.store.registry().get("skills", {}).get(revision["skill_name"], {}).get("locked"):
                raise EvidenceError(f"skill is locked: {revision['skill_name']}")
            for lesson_id in revision["lesson_ids"]:
                if self.store.get_lesson(lesson_id)["status"] != "stable":
                    raise EvidenceError(f"lesson lost stable status: {lesson_id}")
            evaluation_id = revision.get("eval_report_id")
            if any(path.startswith("scripts/") for path in revision.get("files", {})) and not evaluation_id:
                raise EvidenceError("skill packages containing scripts require an evaluation report")
            if evaluation_id:
                report = self.store.get_eval_report(evaluation_id)
                if report["revision_id"] != revision_id:
                    raise EvidenceError("evaluation report belongs to a different revision")
                if report["comparison"] not in {"IMPROVED", "NO_CHANGE"}:
                    raise EvidenceError(f"evaluation does not allow publication: {report['comparison']}")
            target = self.skills / revision["skill_name"]
            if package_hash(target) != revision["base_hash"]:
                raise EvidenceError("skill changed after the candidate was created")
            revision.update({
                "status": "publishing",
                "approved_by": approved_by,
                "published_at": utc_now(),
                "after_hash": revision["candidate_hash"],
            })
            self.store.save_revision(revision)
            snapshot = self.blobs / revision_id
            self._copy_package(target, snapshot / "before")
            self._replace_directory(self.candidates / revision_id, target)
            self._copy_package(target, snapshot / "after")
            revision.update({
                "status": "published",
                "after_hash": package_hash(target),
            })
            self.store.save_revision(revision)
            self.store.update_skill(revision["skill_name"], {
                "current_revision": revision_id,
                "package_hash": revision["after_hash"],
                "agent_created": True,
                "state": "active",
                "published_at": revision["published_at"],
                "last_used_at": revision["published_at"],
            })
            return revision

    def rollback(self, revision_id: str, approved_by: str) -> dict:
        with self.store.transaction():
            if not approved_by.strip():
                raise EvidenceError("an explicit approver is required")
            original = self.store.get_revision(revision_id)
            if original["status"] != "published":
                raise EvidenceError("only a published revision can be rolled back")
            target = self.skills / original["skill_name"]
            if package_hash(target) != original["after_hash"]:
                raise EvidenceError("skill has later changes; refusing to roll them back")
            before = self.blobs / revision_id / "before"
            rollback_id = new_id("revision")
            current_snapshot = self.blobs / rollback_id / "before"
            self._copy_package(target, current_snapshot)
            self._replace_directory(before, target, remove_if_empty=True)
            after_snapshot = self.blobs / rollback_id / "after"
            self._copy_package(target, after_snapshot)
            rollback = {
                "schema_version": 1,
                "revision_id": rollback_id,
                "skill_name": original["skill_name"],
                "lesson_ids": original["lesson_ids"],
                "content": (target / "SKILL.md").read_text(encoding="utf-8") if (target / "SKILL.md").is_file() else "",
                "status": "published",
                "revision_type": "rollback",
                "rollback_of": revision_id,
                "base_hash": original["after_hash"],
                "after_hash": package_hash(target),
                "approved_by": approved_by,
                "created_at": utc_now(),
                "published_at": utc_now(),
            }
            original["status"] = "rolled_back"
            self.store.save_revision(original)
            self.store.save_revision(rollback)
            self.store.update_skill(original["skill_name"], {
                "current_revision": rollback_id,
                "package_hash": rollback["after_hash"],
                "state": "active",
            })
            return rollback

    def export(self, skill_name: str, harness: str, destination: Path | None = None, force: bool = False) -> dict:
        with self.store.transaction():
            source = self.skills / skill_name
            source_hash = package_hash(source)
            if not source_hash:
                raise EvidenceError(f"published skill not found: {skill_name}")
            registry = self.store.registry().get("skills", {}).get(skill_name, {})
            if registry.get("package_hash") != source_hash:
                raise EvidenceError("canonical skill differs from its published registry hash")
            skill_root = destination or DEFAULT_SKILL_ROOTS.get(harness)
            if not skill_root:
                raise ValidationError(f"unknown harness or missing destination: {harness}")
            target = skill_root / skill_name
            exports = self.store.exports()
            key = f"{harness}:{skill_name}"
            previous = exports.get(key)
            if target.exists() and not force:
                if not previous or package_hash(target) != previous.get("destination_hash"):
                    raise EvidenceError("destination has unmanaged changes; export refused")
            self._replace_directory(source, target)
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
        with self.store.transaction():
            registry = self.store.registry()
            if skill_name not in registry.get("skills", {}):
                raise KeyError(f"unknown published skill: {skill_name}")
            return self.store.update_skill(skill_name, {"last_used_at": utc_now()})

    def set_protection(self, skill_name: str, *, locked: bool | None = None, pinned: bool | None = None) -> dict:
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
                    self._replace_directory(active, self.archive / name)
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
        with self.store.transaction():
            registry = self.store.registry()
            record = registry.get("skills", {}).get(skill_name)
            if not record or record.get("state") != "archived":
                raise EvidenceError(f"skill is not archived: {skill_name}")
            if (self.skills / skill_name).exists():
                raise EvidenceError(f"an active skill already occupies: {skill_name}")
            self._replace_directory(self.archive / skill_name, self.skills / skill_name)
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

    _copy_package = staticmethod(copy_package)
    _replace_directory = staticmethod(replace_package)
