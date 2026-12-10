"""One-time conversion of the previous SQLite learning model."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from .util import content_hash, utc_now

LEGACY_TABLES = frozenset({"episodes", "recalls", "evidence"})
USAGE_COLUMNS = (
    "usage_id", "lesson_id", "task_id", "session_id", "harness", "project", "result",
    "outcome_source", "observation_summary", "query", "recalled_at", "reviewed_at",
    "review_id", "source_event_id", "recall_id", "resolved", "created_at",
)
LIFECYCLE_COLUMNS = {
    "replaces_lesson_id": "TEXT REFERENCES lessons(lesson_id)",
    "repair_attempts": "INTEGER NOT NULL DEFAULT 0",
    "repair_after": "REAL NOT NULL DEFAULT 0",
    "repair_error": "TEXT",
}


def initialize_database(connection: sqlite3.Connection, database: Path, schema: str) -> None:
    """Serialize initialization and keep schema conversion atomic with its data."""
    connection.execute("BEGIN IMMEDIATE")
    try:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        legacy = tables & LEGACY_TABLES
        lesson_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(lessons)")
        } if "lessons" in tables else set()
        lifecycle_upgrade = bool(lesson_columns and not LIFECYCLE_COLUMNS.keys() <= lesson_columns)
        if legacy:
            _backup_database(database)
        elif lifecycle_upgrade:
            _backup_database(database, "state.before-lifecycle.db")
        if lifecycle_upgrade:
            for name, definition in LIFECYCLE_COLUMNS.items():
                if name not in lesson_columns:
                    connection.execute(f"ALTER TABLE lessons ADD COLUMN {name} {definition}")
        # executescript commits an existing transaction, so run these simple DDL statements individually.
        for statement in schema.split(";"):
            if statement.strip():
                connection.execute(statement)
        if legacy:
            _convert_records(connection, legacy)
        elif lifecycle_upgrade:
            _refresh_statuses(connection, {row["lesson_id"]: row for row in _rows(connection, "lessons")})
        connection.commit()
    except BaseException:
        connection.rollback()
        raise


def _backup_database(database: Path, filename: str = "state.before-usage.db") -> None:
    backup = database.with_name(filename)
    descriptor, temporary_name = tempfile.mkstemp(prefix=".state-before-usage-", suffix=".db", dir=database.parent)
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        # The initializing connection holds the write lock but has made no changes yet.
        # A separate reader can back up that committed snapshot, including WAL contents.
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as source:
            with closing(sqlite3.connect(temporary)) as destination:
                source.backup(destination)
        os.replace(temporary, backup)
    finally:
        temporary.unlink(missing_ok=True)


def _rows(connection: sqlite3.Connection, table: str) -> list[dict]:
    cursor = connection.execute(f"SELECT * FROM {table}")
    columns = [description[0] for description in cursor.description]
    return [dict(zip(columns, row)) for row in cursor]


def _insert_usage(connection: sqlite3.Connection, record: dict) -> None:
    connection.execute(
        f"INSERT INTO usage_records({', '.join(USAGE_COLUMNS)}) "
        f"VALUES ({', '.join('?' for _ in USAGE_COLUMNS)})",
        tuple(record.get(column) for column in USAGE_COLUMNS),
    )


def _recalled_usage_id(recall_id: str, lesson_id: str) -> str:
    return "usage_" + content_hash({"recall_id": recall_id, "lesson_id": lesson_id})[:24]


def _convert_records(connection: sqlite3.Connection, legacy: set[str]) -> None:
    lessons = {row["lesson_id"]: row for row in _rows(connection, "lessons")}
    recalls = {row["recall_id"]: row for row in _rows(connection, "recalls")} if "recalls" in legacy else {}
    episodes = {row["episode_id"]: row for row in _rows(connection, "episodes")} if "episodes" in legacy else {}
    for recall in recalls.values():
        recall["lesson_ids"] = json.loads(recall["lesson_ids"])
        for lesson_id in set(recall["lesson_ids"]) & lessons.keys():
            _insert_usage(connection, {
                "usage_id": _recalled_usage_id(recall["recall_id"], lesson_id),
                "lesson_id": lesson_id, "task_id": recall["task_id"], "session_id": recall["session_id"],
                "harness": recall["harness"], "project": recall["project"], "result": "recalled",
                "outcome_source": "unknown", "observation_summary": "", "query": recall["query"],
                "recalled_at": recall["created_at"], "resolved": False, "created_at": recall["created_at"],
            })
    if "evidence" in legacy:
        for evidence in _rows(connection, "evidence"):
            episode = episodes.get(evidence["episode_id"])
            if episode is None or evidence["lesson_id"] not in lessons:
                raise ValueError(f"cannot upgrade orphaned evidence: {evidence['evidence_id']}")
            recall = recalls.get(evidence.get("recall_id"))
            if recall is not None and not (
                recall["session_id"] == episode["session_id"]
                and recall["task_id"] == episode["task_id"]
                and evidence["lesson_id"] in recall["lesson_ids"]
            ):
                recall = None
            review_id = episode.get("source_event_id") or episode["episode_id"]
            if lessons[evidence["lesson_id"]].get("privacy_scope") == "user" and recall is None:
                review_id = f"public:{evidence['lesson_id']}:{review_id}"
            _insert_usage(connection, {
                "usage_id": evidence["evidence_id"], "lesson_id": evidence["lesson_id"],
                "task_id": episode["task_id"], "session_id": episode["session_id"],
                "harness": episode["harness"], "project": episode["project"], "result": evidence["result"],
                "outcome_source": evidence["outcome_source"],
                "observation_summary": evidence["observation_summary"],
                "query": recall["query"] if recall else "",
                "recalled_at": recall["created_at"] if recall else None,
                "reviewed_at": episode["created_at"],
                "review_id": review_id,
                "source_event_id": episode.get("source_event_id"),
                # Keep unmatched references as provenance, without creating proof or collapsing history.
                "recall_id": (
                    _recalled_usage_id(recall["recall_id"], evidence["lesson_id"])
                    if recall else f"legacy:{evidence['recall_id']}" if evidence.get("recall_id") else None
                ),
                "resolved": evidence["resolved"], "created_at": evidence["created_at"],
            })
    for episode in episodes.values():
        if episode.get("source_event_id"):
            connection.execute(
                "UPDATE transcripts SET reviewed_at = COALESCE(reviewed_at, ?), error = NULL, retry_after = 0 "
                "WHERE event_id = ?",
                (episode["created_at"], episode["source_event_id"]),
            )
    for table in ("evidence", "episodes", "recalls"):
        if table in legacy:
            connection.execute(f"DROP TABLE {table}")
    _refresh_statuses(connection, lessons)


def _refresh_statuses(connection: sqlite3.Connection, lessons: dict[str, dict]) -> None:
    # Import after Store/engine initialization to share the one gate implementation.
    from .engine import calculate_lesson_status

    for lesson in lessons.values():
        # Public promotion is explicitly approved and copies the source rule's proof.
        # Its own creation date is later than that proof, so do not revoke the approval here.
        cursor = connection.execute("SELECT * FROM usage_records WHERE lesson_id = ?", (lesson["lesson_id"],))
        columns = [description[0] for description in cursor.description]
        usages = [dict(zip(columns, row)) for row in cursor]
        status = calculate_lesson_status(lesson, usages)
        if (
            lesson.get("privacy_scope") == "user" and lesson.get("public_approved_by")
            and lesson.get("source_lesson_id") and status not in {"quarantined", "archived"}
        ):
            continue
        if status != lesson["status"]:
            connection.execute(
                "UPDATE lessons SET status = ?, updated_at = ? WHERE lesson_id = ?",
                (status, utc_now(), lesson["lesson_id"]),
            )
