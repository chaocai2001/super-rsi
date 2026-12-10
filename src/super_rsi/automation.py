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
from pathlib import Path

from .adapters.codex import CodexAdapter
from .adapters.kimi import KimiAdapter
from .engine import LearningEngine
from .ingest import HarnessIngest
from .review import review_with_failover, run_review_worker, transcript_from_event
from .schema import EvidenceError, ValidationError
from .skills import DEFAULT_SKILL_ROOTS, SkillManager, skill_root
from .store import Store
from .util import atomic_write_json, atomic_write_text, canonical_json, content_hash, read_json, utc_now

SKILL_ROOTS = DEFAULT_SKILL_ROOTS
LEARNING_SOURCES = ("kimi", "codex")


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


def install_session_hooks(root: Path, selected: list[str], dry_run: bool) -> list[dict]:
    actions = []
    for name in selected:
        filename = "config.toml" if name == "kimi" else "hooks.json"
        target = skill_root(name).parent / filename
        install = install_kimi_session_hook if name == "kimi" else install_codex_session_hook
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
    available = {"kimi": KimiAdapter(), "codex": CodexAdapter()}
    if source:
        return {source: available[source]}
    return available


def doctor(root: Path) -> dict:
    checks = []
    for name, adapter in harnesses().items():
        executable = adapter.review_command("")[0]
        cli_ready = bool(shutil.which(executable) or Path(executable).exists())
        session_root = adapter.home / "sessions" if name == "kimi" else adapter.sessions_dir
        skills_ready = (skill_root(name) / "super-rsi" / "SKILL.md").is_file()
        checks.append({
            "harness": name,
            "cli_ready": cli_ready,
            "sessions_ready": session_root.is_dir(),
            "skills_installed": skills_ready,
            "executable": executable,
        })
    for name in ("claude", "opencode"):
        config_dir = skill_root(name).parent
        sessions_ready = config_dir.exists() or (
            name == "opencode" and (Path.home() / ".local" / "share" / "opencode").exists()
        )
        checks.append({
            "harness": name,
            "cli_ready": local_cli_ready(name),
            "sessions_ready": sessions_ready,
            "skills_installed": (skill_root(name) / "super-rsi" / "SKILL.md").is_file(),
            "executable": shutil.which(name) or name,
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
    all_pending = engine.store.pending_transcripts()
    now = time.time()
    pending = [event for event in all_pending if event["retry_after"] <= now]
    failed = len(all_pending) - len(pending)
    lessons = engine.store.list_lessons()
    revisions = engine.store.list_revisions()
    candidates = [item for item in revisions if item["status"] == "candidate"]
    stable = [item for item in lessons if item["status"] == "stable"]
    drafted_lessons = {lesson_id for item in revisions for lesson_id in item["lesson_ids"]}
    undrafted = [item for item in stable if item["lesson_id"] not in drafted_lessons]
    actions = []
    if failed:
        actions.append({
            "command": "super-rsi doctor",
            "reason": f"{failed} 个评审失败，正在退避；请先检查 harness、网络和凭证",
        })
    if pending:
        actions.append({
            "command": "super-rsi auto",
            "reason": f"{len(pending)} 个会话等待同步或评审",
        })
    if undrafted:
        actions.append({
            "command": f"super-rsi draft {undrafted[0]['lesson_id']} --skill-name <class-level-name>",
            "reason": f"{len(undrafted)} 条 stable lesson 可以生成 Skill 候选",
        })
    for candidate in candidates:
        needs_eval = any(path.startswith("scripts/") for path in candidate.get("files", {})) and not candidate.get("eval_report_id")
        actions.append({
            "command": (
                f"super-rsi evaluate {candidate['revision_id']} --source kimi --data @cases.json --allow-execution"
                if needs_eval else f"super-rsi approve {candidate['revision_id']}"
            ),
            "reason": f"{candidate['skill_name']} 等待评测" if needs_eval else f"{candidate['skill_name']} 等待人工批准",
        })
    if not actions:
        actions.append({"command": "super-rsi auto", "reason": "暂无人工事项；可检查是否有新经验"})
    return {
        "pending_reviews": len(pending),
        "failed_reviews": failed,
        "stable_lessons": len(stable),
        "pending_approvals": len(candidates),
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
    store: Store, source: str, session_id: str | None, idle_seconds: int, max_reviews: int,
) -> tuple[list[dict], int]:
    now = time.time()
    idle_events = []
    for event in store.pending_transcripts():
        payload = event["payload"]
        if event["source"] != source and payload.get("source") != source:
            continue
        if session_id and payload.get("session_id") != session_id:
            continue
        source_file = payload.get("source_file")
        if idle_seconds and source_file:
            try:
                if now - Path(source_file).stat().st_mtime < idle_seconds:
                    continue
            except OSError:
                pass
        idle_events.append(event)
    ready = [event for event in idle_events if event["retry_after"] <= now]
    backoff = len(idle_events) - len(ready)
    return ready[:max_reviews], backoff


def _review_pending(
    engine: LearningEngine, events: list[dict], primary_adapter, fallback_adapters: list,
    timeout: int, reviewer, unavailable_reviewers: dict[str, str],
) -> tuple[list[dict], list[dict]]:
    reviews = []
    errors = []
    for event in events:
        used_reviewer = primary_adapter.name
        attempts = []
        try:
            transcript = transcript_from_event(event)
            recalls = engine.store.recalls_for_session(transcript.session_id)
            review, used_reviewer, attempts = review_with_failover(
                [primary_adapter, *fallback_adapters], transcript,
                recalls=recalls, timeout=timeout, reviewer=reviewer, unavailable=unavailable_reviewers,
            )
            applied = engine.apply_review(
                review, event["event_id"], transcript.source, transcript.cwd,
            )
            lesson = applied.get("lesson")
            reviews.append({
                "event_id": event["event_id"],
                "episode_id": applied["episode"]["episode_id"],
                "lesson_id": lesson["lesson_id"] if lesson else None,
                "applications": len(applied.get("applications", [])),
                "reviewer": used_reviewer,
                "attempts": attempts,
            })
        except (RuntimeError, ValueError, KeyError, OSError, subprocess.TimeoutExpired) as error:
            if isinstance(error, (ValidationError, EvidenceError, KeyError)) and attempts:
                attempts[-1] = {**attempts[-1], "status": "invalid", "error": str(error)}
            errors.append({
                "event_id": event["event_id"], "error": str(error),
                "reviewer": getattr(error, "reviewer", used_reviewer),
                "attempts": getattr(error, "attempts", attempts),
            })
            engine.store.mark_review_failure(event["event_id"], str(error), time.time() + 3600, utc_now())
    return reviews, errors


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
) -> dict:
    options = {
        "max_reviews": max_reviews, "idle_seconds": idle_seconds, "dry_run": dry_run,
        "timeout": timeout, "reviewer": reviewer, "notifier": notifier, "session_id": session_id,
        "review_adapter": review_adapter, "fallback_adapters": fallback_adapters,
    }
    if dry_run:
        with preview_home(engine.store.root) as root:
            preview_engine = LearningEngine(root)
            preview_manager = SkillManager(root, preview_engine)
            return _run_auto(preview_engine, preview_manager, adapters, workspace, **options)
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
) -> dict:
    workspace = workspace.resolve() if workspace else None
    results = []
    unavailable_reviewers: dict[str, str] = {}
    fallbacks = fallback_adapters or []
    lock = nullcontext() if dry_run else auto_lock(engine.store.root)
    with lock:
        for name, adapter in adapters.items():
            synced = HarnessIngest(engine.store).sync(adapter, workspace, idle_seconds, session_id)
            pending, backoff = _select_pending_reviews(
                engine.store, name, session_id, idle_seconds, max_reviews,
            )
            primary = review_adapter or adapter
            reviews, errors = ([], []) if dry_run else _review_pending(
                engine, pending, primary, fallbacks, timeout, reviewer, unavailable_reviewers,
            )
            results.append({
                "source": name,
                "reviewer": primary.name,
                "fallback_reviewers": list(dict.fromkeys(item.name for item in fallbacks)),
                "synced": len(synced),
                "pending": len(pending),
                "backoff": backoff,
                "reviewed": len(reviews),
                "reviews": reviews,
                "errors": errors,
            })
        curated = {"changed": []} if dry_run else manager.curate()
        next_result = next_actions(engine, manager)
        notification = _notify_next_actions(engine.store.root, next_result, dry_run, notifier)
    return {
        "dry_run": dry_run,
        "workspace": str(workspace) if workspace else None,
        "sources": results,
        "curated": curated["changed"],
        "next": next_result,
        "notification": notification,
        "status": "degraded" if any(item["errors"] for item in results) else "ok",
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


def setup(
    root: Path,
    project_root: Path,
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
    if not dry_run and not force:
        for name in selected:
            target = skill_root(name) / "super-rsi"
            if target.exists():
                raise EvidenceError(f"refusing to overwrite {target}; use --force")
    actions = []
    for name in selected:
        source = project_root / "skills" / "super-rsi"
        target = skill_root(name) / "super-rsi"
        actions.append({"action": "install_skill", "harness": name, "target": str(target)})
        if not dry_run:
            if target.exists():
                if not force:
                    raise EvidenceError(f"refusing to overwrite {target}; use --force")
                shutil.rmtree(target)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(source, target)
    learning_sources = [name for name in selected if name in LEARNING_SOURCES]
    actions.extend(install_session_hooks(root, learning_sources, dry_run))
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
        scheduled = install_launchd(root, workspace, dry_run, launch_agents_dir)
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
