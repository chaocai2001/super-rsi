from __future__ import annotations

import fcntl
import json
import os
import plistlib
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
import tempfile
import tomllib
from contextlib import closing, contextmanager, nullcontext
from functools import partial
from pathlib import Path

from .adapters.base import LogReadError, is_worker_prompt, transcript_prompt, transcript_runs_auto
from .adapters.claude import ClaudeAdapter
from .adapters.codex import CodexAdapter
from .adapters.kimi import KimiAdapter
from .adapters.opencode import OpenCodeAdapter
from .engine import LearningEngine
from .ingest import HarnessIngest
from .review import WorkerConfigurationError, review_with_failover, run_review_worker, transcript_from_event
from .repair import repair_with_failover, run_repair_worker, validate_repair_response
from .schema import EXTERNAL_SOURCES, EvidenceError, ValidationError
from .search import related_rules
from .skills import DEFAULT_SKILL_ROOTS, SkillManager, replace_package, skill_root
from .store import Store
from .util import atomic_write_json, atomic_write_text, canonical_json, content_hash, is_internal_worker, read_json, utc_now

SKILL_ROOTS = DEFAULT_SKILL_ROOTS
LEARNING_SOURCES = ("kimi", "codex", "claude", "opencode")


def local_cli_ready(name: str) -> bool:
    if name in LEARNING_SOURCES:
        adapter = harnesses(name)[name]
        executable = adapter.review_command("")[0]
        return bool(shutil.which(executable) or Path(executable).exists())
    return bool(shutil.which(name))


def detect_local_harnesses(home: Path | None = None) -> list[str]:
    home = home or Path.home()
    directories = {
        "kimi": [Path(os.environ.get("KIMI_CODE_HOME") or home / ".kimi-code")],
        "codex": [home / ".codex"],
        "claude": [Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude")],
        "opencode": [home / ".config" / "opencode", home / ".local" / "share" / "opencode"],
    }
    return [
        name for name, paths in directories.items()
        if any(path.exists() for path in paths) or local_cli_ready(name)
    ]


def super_rsi_executable() -> Path:
    executable = Path(sys.executable).with_name("super-rsi")
    if executable.exists():
        return executable.resolve()
    found = shutil.which("super-rsi")
    if not found:
        raise EvidenceError("super-rsi executable not found")
    return Path(found).resolve()


def session_hook_command(root: Path, source: str) -> str:
    executable = shlex.quote(str(super_rsi_executable()))
    home = shlex.quote(str(root.resolve()))
    return f"{executable} --home {home} session-end --source {source}"


def install_kimi_session_hook(root: Path, target: Path, dry_run: bool) -> bool:
    command = session_hook_command(root, "kimi")
    content = target.read_text(encoding="utf-8") if target.is_file() else ""
    document = tomllib.loads(content) if content else {}
    if any(
        hook.get("event") == "SessionEnd" and hook.get("command") == command
        for hook in document.get("hooks", [])
    ):
        return False
    block = (
        '\n[[hooks]]\nevent = "SessionEnd"\n'
        f"command = {json.dumps(command)}\ntimeout = 10\n"
    )
    if not dry_run:
        atomic_write_text(target, content.rstrip() + "\n" + block)
    return True


def install_codex_session_hook(root: Path, target: Path, dry_run: bool) -> bool:
    command = session_hook_command(root, "codex")
    document = read_json(target) if target.is_file() else {"hooks": {}}
    changed = False
    if "description" not in document:
        document["description"] = "Super-RSI session learning hooks"
        changed = True
    groups = document.setdefault("hooks", {}).setdefault("SessionEnd", [])
    existing = next((
        handler
        for group in groups
        for handler in group.get("hooks", [])
        if handler.get("command") == command
    ), None)
    if existing is not None:
        if existing.get("statusMessage") != "Super-RSI: learn ended session":
            existing["statusMessage"] = "Super-RSI: learn ended session"
            changed = True
        if changed and not dry_run:
            atomic_write_json(target, document)
        return changed
    groups.append({"hooks": [{
        "type": "command",
        "command": command,
        "timeout": 3,
        "statusMessage": "Super-RSI: learn ended session",
    }]})
    if not dry_run:
        atomic_write_json(target, document)
    return True


def install_claude_session_hook(root: Path, target: Path, dry_run: bool) -> bool:
    command = session_hook_command(root, "claude")
    document = read_json(target) if target.is_file() else {}
    groups = document.setdefault("hooks", {}).setdefault("SessionEnd", [])
    if any(
        handler.get("command") == command
        for group in groups for handler in group.get("hooks", [])
    ):
        return False
    groups.append({"hooks": [{"type": "command", "command": command, "timeout": 3}]})
    if not dry_run:
        atomic_write_json(target, document)
    return True


def install_opencode_session_hook(root: Path, target: Path, dry_run: bool, *, force: bool = False) -> bool:
    command = [
        str(super_rsi_executable()), "--home", str(root.resolve()),
        "session-end", "--source", "opencode", "--data",
    ]
    template = Path(__file__).with_name("opencode_plugin.js").read_text(encoding="utf-8")
    content = template.replace("__SUPER_RSI_COMMAND__", json.dumps(command, ensure_ascii=False))
    if target.is_file() and target.read_bytes() == content.encode("utf-8"):
        return False
    if target.is_dir():
        raise EvidenceError(f"plugin target is a directory: {target}")
    if (target.exists() or target.is_symlink()) and not force:
        raise EvidenceError(f"refusing to overwrite {target}; use --force")
    if not dry_run:
        atomic_write_text(target, content)
    return True


def install_session_hooks(root: Path, selected: list[str], dry_run: bool, *, force: bool = False) -> list[dict]:
    actions = []
    installers = {
        "kimi": ("config.toml", install_kimi_session_hook),
        "codex": ("hooks.json", install_codex_session_hook),
        "claude": ("settings.json", install_claude_session_hook),
        "opencode": ("plugins/super-rsi.js", partial(install_opencode_session_hook, force=force)),
    }
    for name in selected:
        filename, install = installers[name]
        target = skill_root(name).parent / filename
        changed = install(root, target, dry_run)
        actions.append({
            "action": "install_session_hook" if changed else "session_hook_already_installed",
            "harness": name,
            "target": str(target),
            "requires_trust": name == "codex" and changed,
        })
    return actions


def launch_session_end(root: Path, source: str, payload: dict, popen=subprocess.Popen) -> dict:
    if source not in LEARNING_SOURCES:
        raise EvidenceError(f"session-end learning is unsupported for {source}")
    if payload.get("hook_event_name") != "SessionEnd":
        raise EvidenceError("session-end requires a SessionEnd hook payload")
    session_id = payload.get("session_id")
    if not session_id or not isinstance(session_id, str):
        raise EvidenceError("SessionEnd payload is missing session_id")
    if is_internal_worker():
        return {"session_id": session_id, "source": source, "started": False, "reason": "internal learning worker"}
    root.mkdir(parents=True, exist_ok=True)
    command = [
        str(super_rsi_executable()), "--home", str(root.resolve()), "auto",
        "--source", source, "--session-id", session_id, "--idle-seconds", "0",
    ]
    with (root / "hooks.log").open("a", encoding="utf-8") as log:
        process = popen(
            command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    return {"session_id": session_id, "source": source, "pid": process.pid, "started": True}


def harnesses(source: str | None = None) -> dict:
    available = {
        "kimi": KimiAdapter(), "codex": CodexAdapter(),
        "claude": ClaudeAdapter(), "opencode": OpenCodeAdapter(),
    }
    if source:
        return {source: available[source]}
    return available


def doctor(root: Path, adapters: dict | None = None) -> dict:
    checks = []
    for name, adapter in (harnesses() if adapters is None else adapters).items():
        executable = adapter.review_command("")[0]
        cli_ready = bool(shutil.which(executable) or Path(executable).exists())
        skills_dir = adapter.home / "skills" if name in {"kimi", "claude"} else skill_root(name)
        if name == "kimi":
            sessions_ready = (adapter.home / "sessions").is_dir()
        elif name == "codex":
            sessions_ready = adapter.sessions_dir.is_dir()
        elif name == "claude":
            sessions_ready = adapter.projects_dir.is_dir()
        else:
            sessions_ready = adapter.db_path.is_file() or (adapter.storage_dir / "session").is_dir()
        checks.append({
            "harness": name,
            "cli_ready": cli_ready,
            "sessions_ready": sessions_ready,
            "skills_installed": (skills_dir / "super-rsi" / "SKILL.md").is_file(),
            "executable": executable,
        })
    failures = Store(root).recent_failures()
    return {
        "checks": checks,
        "recent_failures": failures,
        "home": str(root),
        "next": "super-rsi setup --schedule" if any(
            item["cli_ready"] and not item["skills_installed"] for item in checks
        ) else "super-rsi next",
    }


def next_actions(engine: LearningEngine, manager: SkillManager) -> dict:
    pending = engine.store.pending_transcripts()
    failed = sum(event.get("error") is not None for event in pending)
    lessons = engine.store.list_lessons()
    revisions = engine.store.list_revisions()
    candidates = [item for item in revisions if item["status"] == "candidate"]
    stable = [item for item in lessons if item["status"] == "stable"]
    drafted_lessons = {lesson_id for item in revisions for lesson_id in item["lesson_ids"]}
    undrafted = [item for item in stable if item["lesson_id"] not in drafted_lessons]
    actions = []
    if pending:
        actions.append({
            "command": "super-rsi auto",
            "reason": f"{len(pending)} 个会话等待同步或评审",
        })
    if failed:
        actions.append({
            "command": "super-rsi doctor",
            "reason": f"{failed} 条日志评审失败，可查看最近的错误；下一轮会自动重试",
        })
    if undrafted:
        actions.append({
            "command": f"super-rsi draft {undrafted[0]['lesson_id']} --skill-name <class-level-name>",
            "reason": f"{len(undrafted)} 条 stable lesson 可以生成 Skill 候选",
        })
    quarantined = []
    for lesson in lessons:
        if lesson["status"] != "quarantined":
            continue
        harms = [
            item for item in engine.store.usage_for_lesson(lesson["lesson_id"])
            if item["result"] == "harmed" and not item["resolved"] and item["outcome_source"] in EXTERNAL_SOURCES
        ]
        reason = harms[-1]["observation_summary"] if harms else "规则存在未解决的外部反例"
        quarantined.append({
            "lesson_id": lesson["lesson_id"], "reason": reason,
            "repair_attempts": lesson.get("repair_attempts", 0),
            "repair_after": lesson.get("repair_after", 0), "repair_error": lesson.get("repair_error"),
        })
        attempts = lesson.get("repair_attempts", 0)
        exhausted = attempts >= 3
        repair_error = lesson.get("repair_error")
        if repair_error:
            reason += f"；修订错误：{repair_error}"
        actions.append({
            "command": f"super-rsi revise {lesson['lesson_id']} --data @replacement.json" if exhausted else "super-rsi auto",
            "reason": (
                f"规则已隔离：{reason}；自动修订失败三次，需要人工修订或 archive-lesson"
                if exhausted else f"规则已隔离：{reason}；等待自动修订"
            ),
        })
    blocked_candidates = []
    ready_candidates = []
    for candidate in candidates:
        invalid = [lesson_id for lesson_id in candidate["lesson_ids"] if engine.store.get_lesson(lesson_id)["status"] != "stable"]
        if invalid:
            blocked_candidates.append({"revision_id": candidate["revision_id"], "lesson_ids": invalid})
            actions.append({
                "command": "super-rsi next --json",
                "reason": f"{candidate['skill_name']} 候选引用未验证或已停用规则，不能批准；需在替代规则 stable 后重建候选",
            })
            continue
        blocker = manager.evaluation_blocker(candidate)
        if blocker:
            command = f"super-rsi evaluate {candidate['revision_id']} --source kimi --data @cases.json --allow-execution"
            reason = "等待评测" if blocker == "missing" else f"评测未通过（{blocker}），需要重新评测"
        else:
            ready_candidates.append(candidate)
            command = f"super-rsi approve {candidate['revision_id']}"
            reason = "等待人工批准"
        actions.append({"command": command, "reason": f"{candidate['skill_name']} {reason}"})
    skill_attention = manager.invalid_skill_attention()
    for item in skill_attention:
        command = (
            f"super-rsi protect {shlex.quote(item['skill_name'])} --no-locked --no-pinned"
            if item.get("kind") == "protected" else "super-rsi next --json"
        )
        actions.append({"command": command, "reason": item["reason"]})

    if not actions:
        actions.append({"command": "super-rsi auto", "reason": "暂无人工事项；可检查是否有新经验"})
    return {
        "pending_reviews": len(pending),
        "failed_reviews": failed,
        "stable_lessons": len(stable),
        "pending_approvals": len(ready_candidates),
        "quarantined_lessons": quarantined,
        "blocked_candidates": blocked_candidates,
        "skill_attention": skill_attention,
        "actions": actions,
    }


def notify_actions(root: Path, actions: list[dict], runner=subprocess.run) -> dict:
    actionable = [
        {"command": action["command"], "reason": action["reason"]}
        for action in actions
        if action["command"] != "super-rsi auto"
    ]
    fingerprint = content_hash(canonical_json(actionable)) if actionable else ""
    state_path = root / "notifications.json"
    previous = read_json(state_path).get("fingerprint", "") if state_path.is_file() else ""
    if fingerprint == previous:
        return {"status": "unchanged", "actions": len(actionable)}
    if not actionable:
        atomic_write_json(state_path, {"fingerprint": ""})
        return {"status": "cleared", "actions": 0}
    message = "；".join(action["reason"] for action in actionable)
    script = (
        "on run argv\n"
        'display notification (item 1 of argv) with title "Super-RSI"\n'
        "end run"
    )
    completed = runner(
        ["osascript", "-e", script, message],
        capture_output=True, text=True, check=False,
    )
    if completed.returncode:
        raise RuntimeError(f"system notification failed: {completed.stderr.strip()}")
    atomic_write_json(state_path, {"fingerprint": fingerprint, "notified_at": utc_now()})
    return {"status": "sent", "actions": len(actionable)}


def _select_pending_reviews(
    store: Store, source: str, session_id: str | None, idle_seconds: int, max_reviews: int, adapter,
    workspace: Path | None = None,
) -> tuple[list[dict], int, list[dict]]:
    now = time.time()
    idle_events = []
    skipped = []
    session_status = {}
    for event in store.pending_transcripts():
        payload = event["payload"]
        if event["source"] != source and payload.get("source") != source:
            continue
        if session_id and payload.get("session_id") != session_id:
            continue
        if workspace is not None and payload.get("cwd") != str(workspace):
            continue
        source_file = payload.get("source_file")
        key = source_file or event["event_id"]
        if key not in session_status:
            if source_file and hasattr(adapter, "session_history"):
                stored = adapter.session_history(store, source_file, payload["session_id"])
            else:
                stored = store.transcripts_for_file(source_file) if source_file else [event]
            transcripts = [transcript_from_event(item) for item in stored]
            if any(transcript_runs_auto(transcript) for transcript in transcripts):
                worker_status = True
            elif source_file and (
                adapter.log_exists(source_file) if hasattr(adapter, "log_exists") else Path(source_file).is_file()
            ):
                source_path = source_file if hasattr(adapter, "log_exists") else Path(source_file)
                worker_status = adapter.worker_session_status(source_path)
            else:
                prompt = next((prompt for transcript in transcripts if (prompt := transcript_prompt(transcript))), "")
                classify = getattr(adapter, "stored_worker_prompt", is_worker_prompt)
                worker_status = classify(prompt) if prompt else None
            session_status[key] = worker_status
        worker_status = session_status[key]
        if worker_status is None:
            continue
        if worker_status:
            # Use the existing processed marker; skipped work creates no lesson or usage records.
            store.mark_reviewed(event["event_id"], utc_now())
            skipped.append({"event_id": event["event_id"], "reason": "internal learning session"})
            continue
        if idle_seconds and source_file:
            try:
                modified = (
                    adapter.log_mtime(source_file) if hasattr(adapter, "log_mtime")
                    else Path(source_file).stat().st_mtime
                )
                if now - modified < idle_seconds:
                    continue
            except OSError:
                pass
        idle_events.append(event)
    return idle_events[:max_reviews], 0, skipped


def _review_pending(
    engine: LearningEngine, events: list[dict], primary_adapter, fallback_adapters: list,
    timeout: int, reviewer, skill_stop=None,
) -> tuple[list[dict], list[dict]]:
    reviews = []
    errors = []
    for event in events:
        used_reviewer = primary_adapter.name
        attempts = []
        try:
            transcript = transcript_from_event(event)
            recalls, omitted = engine.review_context_for_event(event)
            supplied = {row["usage_id"] for row in recalls}
            worker = reviewer
            if reviewer is run_review_worker:
                project = transcript.cwd or "default"
                candidates = engine.store.recall_lessons(project, False)
                references = related_rules(candidates, transcript_prompt(transcript), {r["lesson_id"] for r in recalls})
                worker = partial(reviewer, references=references)
            review, used_reviewer, attempts = review_with_failover(
                [primary_adapter, *fallback_adapters], transcript,
                recalls=recalls, timeout=timeout, reviewer=worker,
            )
            applied = engine.apply_review(
                review, event["event_id"], transcript.source, transcript.cwd, supplied_recalls=supplied,
            )
            disabled = applied.get("disabled_lesson_ids", [])
            if disabled and skill_stop is not None:
                skill_stop(set(disabled))
            lesson = applied.get("lesson")
            reviews.append({
                "event_id": event["event_id"],
                "review_id": applied["review_id"],
                "lesson_id": lesson["lesson_id"] if lesson else None,
                "applications": len(applied.get("applications", [])),
                "omitted_recalls": omitted,
                "reviewer": used_reviewer,
                "attempts": attempts,
            })
        except WorkerConfigurationError:
            raise
        except (RuntimeError, ValueError, KeyError, OSError, subprocess.TimeoutExpired) as error:
            if isinstance(error, (ValidationError, EvidenceError, KeyError)) and attempts:
                attempts[-1] = {**attempts[-1], "status": "invalid", "error": str(error)}
            errors.append({
                "event_id": event["event_id"], "error": str(error),
                "reviewer": getattr(error, "reviewer", used_reviewer),
                "attempts": getattr(error, "attempts", attempts),
            })
            engine.store.mark_review_failure(event["event_id"], str(error), utc_now())
    return reviews, errors


def _repair_one(engine: LearningEngine, adapters: list, repairer) -> dict:
    result = {"attempted": 0, "repaired": [], "archived": [], "errors": []}
    lesson = engine.next_repair()
    if lesson is None or not adapters:
        return result
    lesson_id = lesson["lesson_id"]
    result["attempted"] = 1
    attempts = []
    used_reviewer = adapters[0].name if adapters else None
    try:
        response, used_reviewer, attempts = repair_with_failover(
            adapters, lesson, engine.store.usage_for_lesson(lesson_id),
            timeout=60, repairer=repairer,
        )
        validate_repair_response(response)
        if response["action"] == "defer":
            engine.record_repair_failure(lesson_id, response["reason"])
            return result
        applied = engine.apply_repair(lesson_id, response)
        entry = {"lesson_id": lesson_id, "reviewer": used_reviewer, "attempts": attempts}
        if applied["action"] == "replace":
            entry["replacement_id"] = applied["lesson"]["lesson_id"]
            entry["already_revised"] = applied.get("already_revised", False)
            result["repaired"].append(entry)
        else:
            entry["already_applied"] = applied.get("already_applied", False)
            result["archived"].append(entry)
    except WorkerConfigurationError:
        raise
    except (RuntimeError, ValueError, KeyError, OSError, sqlite3.Error, subprocess.TimeoutExpired) as error:
        if isinstance(error, (ValidationError, EvidenceError, KeyError)) and attempts:
            attempts[-1] = {**attempts[-1], "status": "invalid", "error": str(error)}
        engine.record_repair_failure(lesson_id, str(error))
        result["errors"].append({
            "lesson_id": lesson_id, "error": str(error),
            "reviewer": getattr(error, "reviewer", used_reviewer),
            "attempts": getattr(error, "attempts", attempts),
        })
    return result


def _notify_next_actions(root: Path, next_result: dict, dry_run: bool, notifier) -> dict:
    config_path = root / "setup.json"
    enabled = config_path.is_file() and read_json(config_path).get("notifications", True)
    if not enabled or dry_run:
        return {"status": "disabled", "actions": 0}
    try:
        return notifier(root, next_result["actions"])
    except (OSError, RuntimeError, ValueError) as error:
        return {"status": "failed", "error": str(error)}


def run_auto(
    root: Path,
    adapters: dict,
    workspace: Path | None,
    max_reviews: int = 5,
    idle_seconds: int = 600,
    dry_run: bool = False,
    timeout: int = 600,
    reviewer=run_review_worker,
    notifier=notify_actions,
    session_id: str | None = None,
    review_adapter=None,
    fallback_adapters: list | None = None,
    repairer=run_repair_worker,
) -> dict:
    if is_internal_worker():
        return {"status": "skipped", "reason": "internal learning worker", "sources": [], "next": {"actions": []}}
    options = {
        "max_reviews": max_reviews, "idle_seconds": idle_seconds, "dry_run": dry_run,
        "timeout": timeout, "reviewer": reviewer, "notifier": notifier, "session_id": session_id,
        "review_adapter": review_adapter, "fallback_adapters": fallback_adapters, "repairer": repairer,
    }
    home = preview_home(root) if dry_run else nullcontext(root)
    with home as selected_root:
        engine = LearningEngine(selected_root)
        manager = SkillManager(selected_root, engine)
        return _run_auto(engine, manager, adapters, workspace, **options)


@contextmanager
def preview_home(root: Path):
    """Preview against a consistent SQLite snapshot without changing the real home."""
    with tempfile.TemporaryDirectory(prefix="super-rsi-preview-") as directory:
        preview = Path(directory)
        database = root / "state.db"
        if database.is_file():
            # Opening a live WAL database can update its shared-memory reader marks,
            # even in read-only mode. Back up an isolated copy instead.
            with tempfile.TemporaryDirectory(dir=preview, prefix="snapshot-") as snapshot:
                copied = _copy_database_snapshot(database, Path(snapshot))
                with closing(sqlite3.connect(copied.as_uri() + "?mode=ro", uri=True)) as source:
                    with closing(sqlite3.connect(preview / "state.db")) as destination:
                        source.backup(destination)
        config = root / "setup.json"
        if config.is_file():
            shutil.copyfile(config, preview / "setup.json")
        yield preview


def _copy_database_snapshot(database: Path, destination: Path) -> Path:
    files = (database, database.with_name(database.name + "-wal"))

    def versions() -> list[tuple | None]:
        result = []
        for path in files:
            try:
                stat = path.stat()
                result.append((stat.st_ino, stat.st_size, stat.st_mtime_ns))
            except FileNotFoundError:
                result.append(None)
        return result

    for _ in range(3):
        before = versions()
        try:
            for path, version in zip(files, before):
                target = destination / path.name
                if version is None:
                    target.unlink(missing_ok=True)
                else:
                    shutil.copyfile(path, target)
        except FileNotFoundError:
            continue
        if before == versions():
            return destination / database.name
    raise EvidenceError("database changed during preview snapshot; retry when learning is idle")


def _run_auto(
    engine: LearningEngine,
    manager: SkillManager,
    adapters: dict,
    workspace: Path | None,
    max_reviews: int = 5,
    idle_seconds: int = 600,
    dry_run: bool = False,
    timeout: int = 600,
    reviewer=run_review_worker,
    notifier=notify_actions,
    session_id: str | None = None,
    review_adapter=None,
    fallback_adapters: list | None = None,
    repairer=run_repair_worker,
) -> dict:
    workspace = workspace.resolve() if workspace else None
    results = []
    fallbacks = fallback_adapters or []
    lock = nullcontext() if dry_run else auto_lock(engine.store.root)
    skill_stops = {"changed": [], "attention": [], "errors": []}
    repairs = {"attempted": 0, "repaired": [], "archived": [], "errors": []}
    def stop_invalid_skills(lesson_ids: set[str] | None = None):
        try:
            outcome = manager.disable_invalid_skills(lesson_ids)
            for key in ("changed", "attention"):
                for item in outcome.get(key, []):
                    if item not in skill_stops[key]:
                        skill_stops[key].append(item)
        except (RuntimeError, ValueError, KeyError, OSError, sqlite3.Error) as error:
            message = {"error": str(error)}
            if message not in skill_stops["errors"]:
                skill_stops["errors"].append(message)
    with lock:
        if not dry_run:
            engine.restore_public_evidence()
            stop_invalid_skills()
        for name, adapter in adapters.items():
            ingest = HarnessIngest(engine.store)
            synced = ingest.sync(adapter, workspace, idle_seconds, session_id)
            try:
                pending, backoff, skipped = _select_pending_reviews(
                    engine.store, name, session_id, idle_seconds, max_reviews, adapter, workspace,
                )
            except LogReadError as error:
                if error.as_dict() not in ingest.errors:
                    ingest.errors.append(error.as_dict())
                pending, backoff, skipped = [], 0, []
            primary = review_adapter or adapter
            reviews, errors = ([], []) if dry_run else _review_pending(
                engine, pending, primary, fallbacks, timeout, reviewer, stop_invalid_skills,
            )
            results.append({
                "source": name,
                "reviewer": primary.name,
                "fallback_reviewers": list(dict.fromkeys(item.name for item in fallbacks)),
                "synced": len(synced),
                "pending": len(pending),
                "backoff": backoff,
                "skipped": skipped,
                "reviewed": len(reviews),
                "reviews": reviews,
                "errors": [*ingest.errors, *errors],
            })
        if not dry_run:
            primary = review_adapter or next(iter(adapters.values()), None)
            repairs = _repair_one(engine, [primary, *fallbacks] if primary else fallbacks, repairer)
            disabled = {item["lesson_id"] for kind in ("repaired", "archived") for item in repairs[kind]}
            if disabled:
                stop_invalid_skills(disabled)
        next_result = next_actions(engine, manager)
        notification = _notify_next_actions(engine.store.root, next_result, dry_run, notifier)
    return {
        "dry_run": dry_run,
        "workspace": str(workspace) if workspace else None,
        "sources": results,
        "next": next_result,
        "notification": notification,
        "repairs": repairs,
        "skill_stops": skill_stops,
        "status": "degraded" if (
            any(item["errors"] for item in results) or repairs["errors"] or skill_stops["errors"]
            or any(item.get("kind") == "disable_error" for item in skill_stops["attention"])
        ) else "ok",
    }


@contextmanager
def auto_lock(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    with (root / "auto.lock").open("a+") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise EvidenceError("another super-rsi auto process is already running") from error
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def install_meta_skill(source: Path, target: Path, *, force: bool, dry_run: bool = False) -> None:
    if not (source / "SKILL.md").is_file():
        raise EvidenceError(f"missing Super-RSI skill in {source}")
    if target.is_symlink() or (target.exists() and not target.is_dir()):
        raise EvidenceError(f"expected a skill directory at {target}")
    if target.exists() and not force:
        raise EvidenceError(f"refusing to overwrite {target}; use --force")
    if not dry_run:
        replace_package(source, target)


def setup(
    root: Path,
    project_root: Path | None,
    workspace: Path,
    selected: list[str],
    schedule: bool = False,
    force: bool = False,
    dry_run: bool = False,
    notifications: bool = True,
    launch_agents_dir: Path | None = None,
    reviewer: str | None = None,
    fallback_reviewers: list[str] | None = None,
) -> dict:
    if not selected:
        raise EvidenceError("no harness selected")
    unknown = set(selected) - set(SKILL_ROOTS)
    if unknown:
        raise EvidenceError(f"unsupported harnesses: {sorted(unknown)}")
    config_path = root / "setup.json"
    existing = read_json(config_path) if config_path.is_file() else {}
    if reviewer is None:
        reviewer = existing.get("reviewer")
    if reviewer is not None and reviewer not in LEARNING_SOURCES:
        raise EvidenceError(f"unsupported reviewer: {reviewer}")
    if fallback_reviewers is None:
        fallback_reviewers = existing.get("fallback_reviewers", [])
    if not isinstance(fallback_reviewers, list) or any(name not in LEARNING_SOURCES for name in fallback_reviewers):
        raise EvidenceError("fallback reviewers must be a list of supported harnesses")
    fallback_reviewers = list(dict.fromkeys(fallback_reviewers))
    learning_sources = [name for name in selected if name in LEARNING_SOURCES]
    source = Path(__file__).with_name("bundled_skill")
    if project_root is not None or not source.is_dir():
        # Editable installations keep the same resource in the source tree.
        source = (project_root or Path(__file__).resolve().parents[2]) / "skills" / "super-rsi"
    targets = [(name, skill_root(name) / "super-rsi") for name in selected]
    for _, target in targets:
        install_meta_skill(source, target, force=force or dry_run, dry_run=True)
    hook_actions = install_session_hooks(root, learning_sources, dry_run=True, force=force)
    actions = []
    for name, target in targets:
        actions.append({"action": "install_skill", "harness": name, "target": str(target)})
        if not dry_run:
            install_meta_skill(source, target, force=force)
    if not dry_run:
        hook_actions = install_session_hooks(root, learning_sources, dry_run=False, force=force)
    actions.extend(hook_actions)
    config = {
        "sources": learning_sources,
        "skill_harnesses": selected,
        "learning_scope": "all_sessions",
        "working_directory": str(workspace.resolve()),
        "schedule": schedule,
        "notifications": notifications,
        "reviewer": reviewer,
        "fallback_reviewers": fallback_reviewers,
        "updated_at": utc_now(),
    }
    if not dry_run:
        atomic_write_json(root / "setup.json", config)
    scheduled = None
    if schedule and learning_sources:
        reviewers = ([reviewer] if reviewer else learning_sources) + fallback_reviewers
        scheduled = install_launchd(root, workspace, dry_run, launch_agents_dir, reviewers=reviewers)
    elif schedule:
        scheduled = {"loaded": False, "skipped": "no supported learning harness detected"}
    return {
        "dry_run": dry_run,
        "actions": actions,
        "config": config,
        "scheduler": scheduled,
        "next": "super-rsi auto",
    }


def install_launchd(
    root: Path,
    workspace: Path,
    dry_run: bool = False,
    launch_agents_dir: Path | None = None,
    *,
    reviewers: list[str] | None = None,
) -> dict:
    if sys.platform != "darwin":
        raise EvidenceError("automatic scheduling currently requires macOS launchd")
    executable = super_rsi_executable()
    destination = (launch_agents_dir or Path.home() / "Library" / "LaunchAgents") / "com.super-rsi.auto.plist"
    label = "com.super-rsi.auto"
    document = {
        "Label": label,
        "ProgramArguments": [
            str(executable), "--home", str(root), "auto",
        ],
        "WorkingDirectory": str(workspace.resolve()),
        "StartInterval": 300,
        "RunAtLoad": True,
        "StandardOutPath": str(root / "auto.log"),
        "StandardErrorPath": str(root / "auto.log"),
    }
    if dry_run:
        return {"path": str(destination), "interval_seconds": 300, "loaded": False, "dry_run": True}
    reviewer_bins = {}
    for name, adapter in harnesses().items():
        if reviewers is None or name in reviewers:
            binary = shutil.which(adapter.review_command("")[0])
            if binary:
                reviewer_bins[f"{name.upper()}_BIN"] = os.path.abspath(binary)
    if reviewer_bins:
        document["EnvironmentVariables"] = reviewer_bins
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("wb") as handle:
        plistlib.dump(document, handle)
    bootout = subprocess.run(
        ["launchctl", "bootout", f"gui/{os.getuid()}/{label}"],
        capture_output=True,
        text=True,
        check=False,
    )
    bootstrap = subprocess.run(
        ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(destination)],
        capture_output=True,
        text=True,
        check=False,
    )
    if bootstrap.returncode:
        raise EvidenceError(f"launchd setup failed: {bootstrap.stderr or bootout.stderr}")
    return {"path": str(destination), "interval_seconds": 300, "loaded": True, "dry_run": False}
