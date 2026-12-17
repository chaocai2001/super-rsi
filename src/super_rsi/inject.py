"""Resolve native task identity and distinguish durable recalls from previews."""
from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path

from .adapters.base import LogReadError
from .automation import LEARNING_SOURCES, preview_home
from .engine import LearningEngine
from .schema import EvidenceError, ValidationError
from .search import duplicate_candidates, normalize_queries
from .util import is_internal_worker


SESSION_ENV = {
    "codex": "CODEX_THREAD_ID",
    "claude": "CLAUDE_CODE_SESSION_ID",
    "kimi": "KIMI_SESSION_ID",
    "opencode": "OPENCODE_SESSION_ID",
}


def identity(args) -> tuple[str | None, str | None, bool]:
    """Never use another harness's session, or choose a log by recency."""
    harness = args.harness or os.environ.get("SUPER_RSI_HARNESS") or None
    if harness and harness not in LEARNING_SOURCES:
        raise ValidationError("unsupported harness")
    session = args.session_id
    if not session and harness and harness == os.environ.get("SUPER_RSI_HARNESS"):
        session = os.environ.get("SUPER_RSI_SESSION_ID")
    explicit = bool(harness and session)
    if not harness and not session:
        active = [name for name, var in SESSION_ENV.items() if os.environ.get(var)]
        if len(active) == 1:
            harness = active[0]
    if harness and not session:
        session = os.environ.get(SESSION_ENV[harness]) or None
    if session and (session in {"manual", ".", ".."} or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,180}", session)):
        raise ValidationError("invalid session identifier")
    return harness, session, explicit


def _unwritable(error: Exception) -> bool:
    code = (getattr(error, "sqlite_errorcode", 0) or 0) & 0xFF
    return isinstance(error, PermissionError) or code in {
        sqlite3.SQLITE_READONLY, sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_PERM,
    }


def _snapshot(root: Path):
    if not (root / "state.db").is_file():
        raise EvidenceError("no readable state.db for a read-only query")
    return preview_home(root)


def check_recall(root: Path) -> dict:
    """Probe the current process, without creating a new database or writing rows."""
    if not (root / "state.db").is_file():
        return {"readable": False, "writable": False, "reason": "missing_database"}
    try:
        engine = LearningEngine(root)
        with engine.store.read() as conn:
            conn.execute("SELECT lesson_id FROM lessons LIMIT 1")
            conn.execute("BEGIN IMMEDIATE")
            conn.rollback()
        return {"readable": True, "writable": True}
    except (sqlite3.OperationalError, PermissionError) as error:
        if not _unwritable(error):
            raise
        with _snapshot(root) as tmp:
            LearningEngine(tmp).store.recall_lessons(None, False)
        return {"readable": True, "writable": False, "reason": "database_read_only"}


def duplicates(root: Path, project: str, limit: int) -> dict:
    if limit < 1 or not project.strip():
        raise ValidationError("provide a project and a positive limit")
    with _snapshot(root) as tmp:
        rows = LearningEngine(tmp).store.recall_lessons(project, False)
        private = [row for row in rows if row["privacy_scope"] == "project" and row["project"] == project]
        return {"project": project, "candidates": duplicate_candidates(private, limit)}


def inject(root: Path, args, adapters: dict) -> dict:
    if is_internal_worker():
        return {"mode": "skipped", "reason": "internal_worker", "lessons": []}
    queries = normalize_queries(args.queries)
    if len(args.queries) > 3 or args.limit < 1:
        raise ValidationError("provide 1 to 3 queries and a positive limit")
    harness, session, explicit = identity(args)
    task = (args.task_id or "").strip()
    if args.project is not None and not args.project.strip():
        raise ValidationError("project cannot be empty")
    reason = None
    native = None
    if not harness or not session:
        reason = "missing_session"
    else:
        try:
            native = adapters[harness].session_context(session)
        except (LogReadError, PermissionError):
            reason = "session_log_unavailable"
        if native and native[1] is True:
            return {"mode": "skipped", "reason": "internal_worker", "lessons": []}
        if native and native[1] is None:
            reason = "unconfirmed_session"
    if not task:
        reason = "missing_task"

    def lookup(engine, fallback=None):
        projects = engine.store.session_projects(harness, session) if harness and session else set()
        if native and native[0]:
            projects.add(native[0])
        if len(projects) > 1 or (projects and args.project and args.project not in projects):
            raise EvidenceError("project conflicts with the session workspace")
        project = next(iter(projects), args.project or str(Path.cwd().resolve()))
        why = fallback or reason
        if not projects and not (explicit and args.project):
            why = why or "unconfirmed_project"
        rows = engine.recall(
            queries, args.capability, args.limit, project,
            task_id=None if why else task, session_id=session, harness=harness, idempotent=True,
        )
        existing = sum(row.pop("existing", False) for row in rows)
        result = {
            "mode": "read_only" if why else "tracked", "task_id": task or None,
            "harness": harness, "project": project, "session_id": session,
            "matched": len(rows), "new_records": 0 if why else len(rows) - existing,
            "existing_records": existing, "lessons": rows,
        }
        if why:
            result["reason"] = why
        return result

    if reason or (not (native and native[0]) and not (explicit and args.project) and not (root / "state.db").exists()):
        with _snapshot(root) as tmp:
            return lookup(LearningEngine(tmp))
    try:
        return lookup(LearningEngine(root))
    except (sqlite3.OperationalError, PermissionError) as error:
        if not _unwritable(error):
            raise
        with _snapshot(root) as tmp:
            return lookup(LearningEngine(tmp), "database_read_only")
