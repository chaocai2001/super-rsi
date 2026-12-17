from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Iterator

from .util import canonical_json

SCHEMA_VERSION = 1
BUSY_TIMEOUT_SECONDS = 30
SESSION_TRANSCRIPTS_INDEX = (
    "CREATE INDEX IF NOT EXISTS transcripts_session ON transcripts(source, session_id)"
)

SCHEMA = f"""
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS transcripts (
    event_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    source_file TEXT NOT NULL,
    session_id TEXT NOT NULL,
    start_offset INTEGER NOT NULL,
    end_offset INTEGER NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    reviewed_at TEXT,
    retry_after REAL NOT NULL DEFAULT 0,
    error TEXT,
    last_attempt_at TEXT,
    UNIQUE(source_file, start_offset)
);
CREATE INDEX IF NOT EXISTS transcripts_pending ON transcripts(reviewed_at, source, session_id);
{SESSION_TRANSCRIPTS_INDEX};
CREATE TABLE IF NOT EXISTS cursors (
    source_file TEXT PRIMARY KEY,
    offset INTEGER NOT NULL,
    session_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lessons (
    lesson_id TEXT PRIMARY KEY,
    statement TEXT NOT NULL,
    scope TEXT NOT NULL,
    status TEXT NOT NULL,
    required_capabilities TEXT NOT NULL,
    privacy_scope TEXT NOT NULL,
    project TEXT,
    source_lesson_id TEXT,
    public_approved_by TEXT,
    replaces_lesson_id TEXT REFERENCES lessons(lesson_id),
    repair_attempts INTEGER NOT NULL DEFAULT 0,
    repair_after REAL NOT NULL DEFAULT 0,
    repair_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS lessons_recall ON lessons(status, privacy_scope, project);
CREATE UNIQUE INDEX IF NOT EXISTS lessons_replacement ON lessons(replaces_lesson_id)
WHERE replaces_lesson_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS usage_records (
    usage_id TEXT PRIMARY KEY,
    lesson_id TEXT NOT NULL REFERENCES lessons(lesson_id) ON DELETE CASCADE,
    task_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    harness TEXT NOT NULL,
    project TEXT NOT NULL,
    result TEXT NOT NULL,
    outcome_source TEXT NOT NULL DEFAULT 'unknown',
    observation_summary TEXT NOT NULL DEFAULT '',
    query TEXT NOT NULL DEFAULT '',
    recalled_at TEXT,
    reviewed_at TEXT,
    review_id TEXT,
    source_event_id TEXT,
    recall_id TEXT,
    resolved INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS usage_lesson ON usage_records(lesson_id, created_at, usage_id);
CREATE INDEX IF NOT EXISTS usage_session ON usage_records(session_id, result, created_at, usage_id);
CREATE UNIQUE INDEX IF NOT EXISTS usage_review ON usage_records(
    lesson_id, review_id, COALESCE(recall_id, '')
) WHERE review_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS revisions (
    revision_id TEXT PRIMARY KEY,
    skill_name TEXT NOT NULL,
    lesson_ids TEXT NOT NULL,
    content TEXT NOT NULL,
    files TEXT NOT NULL,
    status TEXT NOT NULL,
    base_hash TEXT,
    candidate_hash TEXT,
    after_hash TEXT,
    approved_by TEXT,
    eval_report_id TEXT,
    revision_type TEXT,
    rollback_of TEXT,
    created_at TEXT NOT NULL,
    published_at TEXT
);
CREATE INDEX IF NOT EXISTS revisions_skill ON revisions(skill_name, status);
CREATE TABLE IF NOT EXISTS eval_reports (
    eval_report_id TEXT PRIMARY KEY,
    revision_id TEXT NOT NULL,
    comparison TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS skill_registry (
    skill_name TEXT PRIMARY KEY,
    current_revision TEXT,
    package_hash TEXT,
    agent_created INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL,
    published_at TEXT,
    locked INTEGER NOT NULL DEFAULT 0,
    pinned INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS exports (
    export_key TEXT PRIMARY KEY,
    harness TEXT NOT NULL,
    skill_name TEXT NOT NULL,
    revision_id TEXT NOT NULL,
    package_hash TEXT NOT NULL,
    destination TEXT NOT NULL,
    destination_hash TEXT NOT NULL,
    state TEXT NOT NULL,
    exported_at TEXT NOT NULL
);
"""


class Store:
    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = root / "state.db"
        self._local = threading.local()
        with closing(self._connect()) as connection:
            self._initialize(connection)

    @staticmethod
    def _initialize(connection: sqlite3.Connection) -> None:
        # Concurrent journal mode changes can return SQLITE_BUSY without waiting.
        deadline = time.monotonic() + BUSY_TIMEOUT_SECONDS
        while True:
            try:
                connection.execute("PRAGMA journal_mode = WAL").fetchone()
                break
            except sqlite3.OperationalError as error:
                if error.sqlite_errorcode & 0xFF != sqlite3.SQLITE_BUSY or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version == SCHEMA_VERSION:
            return
        if version != 0:
            raise ValueError("unsupported database format; use a current-format or empty data directory")
        connection.execute("BEGIN IMMEDIATE")
        try:
            # Another process may have initialized this empty database while we waited.
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version == SCHEMA_VERSION:
                connection.commit()
                return
            tables = connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
            if version != 0 or tables:
                raise ValueError("unsupported database format; use a current-format or empty data directory")
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    connection.execute(statement)
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            connection.commit()
        except BaseException:
            connection.rollback()
            raise

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_SECONDS)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        existing = getattr(self._local, "connection", None)
        if existing is not None:
            yield existing
            return
        connection = self._connect()
        self._local.connection = connection
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()
            self._local.connection = None

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        existing = getattr(self._local, "connection", None)
        if existing is not None:
            yield existing
            return
        connection = self._connect()
        try:
            yield connection
        finally:
            connection.close()

    @staticmethod
    def _one(connection: sqlite3.Connection, query: str, parameters=()) -> sqlite3.Row | None:
        return connection.execute(query, parameters).fetchone()

    @staticmethod
    def _decode(row: sqlite3.Row | None, json_fields: tuple[str, ...] = ()) -> dict[str, Any] | None:
        if row is None:
            return None
        record = dict(row)
        for field in json_fields:
            record[field] = json.loads(record[field])
        for field in ("resolved", "agent_created", "locked", "pinned"):
            if field in record:
                record[field] = bool(record[field])
        return record

    def cursor(self, source_file: str) -> int:
        with self.read() as connection:
            row = self._one(connection, "SELECT offset FROM cursors WHERE source_file = ?", (source_file,))
        return int(row["offset"]) if row else 0

    def file_cursor_paths(self) -> list[str]:
        with self.read() as connection:
            return [row[0] for row in connection.execute(
                "SELECT source_file FROM cursors WHERE source_file LIKE '%.jsonl'"
            )]

    def move_file_history(self, previous: str, current: str) -> None:
        """Keep event IDs and review references intact when normalizing an old log path."""
        with self.transaction() as connection:
            if self.cursor(current):
                return
            for event in self.transcripts_for_file(previous):
                payload = {**event["payload"], "source_file": current}
                connection.execute(
                    "UPDATE transcripts SET source_file = ?, payload = ? WHERE event_id = ?",
                    (current, canonical_json(payload), event["event_id"]),
                )
            connection.execute("UPDATE cursors SET source_file = ? WHERE source_file = ?", (current, previous))

    def commit_cursor(self, source_file: str, offset: int, session_id: str) -> None:
        if offset < 0:
            raise ValueError("cursor offset cannot be negative")
        with self.transaction() as connection:
            self._commit_cursor(connection, source_file, offset, session_id)

    @staticmethod
    def _commit_cursor(connection, source_file: str, offset: int, session_id: str) -> None:
        connection.execute(
            "INSERT INTO cursors(source_file, offset, session_id) VALUES (?, ?, ?) "
            "ON CONFLICT(source_file) DO UPDATE SET offset = excluded.offset, session_id = excluded.session_id",
            (source_file, offset, session_id),
        )

    def save_transcript(self, event: dict[str, Any]) -> bool:
        payload = event["payload"]
        with self.transaction() as connection:
            if event["source"] == "opencode":
                # Current databases created before native OpenCode support lack this index.
                connection.execute(SESSION_TRANSCRIPTS_INDEX)
            cursor = connection.execute(
                "INSERT OR IGNORE INTO transcripts(event_id, source, source_file, session_id, start_offset, "
                "end_offset, payload, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    event["event_id"], event["source"], payload["source_file"], payload.get("session_id", ""),
                    event["start_offset"], event["end_offset"], canonical_json(payload), event["created_at"],
                ),
            )
            if not cursor.rowcount:
                return False
            self._commit_cursor(
                connection, payload["source_file"], event["end_offset"], payload.get("session_id", "")
            )
            return True

    def get_transcript(self, event_id: str) -> dict[str, Any]:
        with self.read() as connection:
            row = self._one(connection, "SELECT * FROM transcripts WHERE event_id = ?", (event_id,))
        if row is None:
            raise KeyError(f"transcript not found: {event_id}")
        return self._decode(row, ("payload",))

    def transcripts_for_file(self, source_file: str) -> list[dict[str, Any]]:
        with self.read() as connection:
            rows = connection.execute(
                "SELECT * FROM transcripts WHERE source_file = ? ORDER BY start_offset", (source_file,),
            ).fetchall()
        return [self._decode(row, ("payload",)) for row in rows]

    def transcripts_for_session(self, source: str, session_id: str) -> list[dict[str, Any]]:
        with self.read() as connection:
            rows = connection.execute(
                "SELECT * FROM transcripts WHERE source = ? AND session_id = ? ORDER BY rowid",
                (source, session_id),
            ).fetchall()
        return [self._decode(row, ("payload",)) for row in rows]

    def pending_transcripts(self, source: str | None = None, session_id: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM transcripts WHERE reviewed_at IS NULL"
        parameters: list[Any] = []
        if source:
            query += " AND source = ?"
            parameters.append(source)
        if session_id:
            query += " AND session_id = ?"
            parameters.append(session_id)
        # A failed review rejoins the queue at its last attempt, alongside newly queued work.
        query += " ORDER BY COALESCE(last_attempt_at, created_at), created_at, event_id"
        with self.read() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [
            decoded
            for row in rows
            if (decoded := self._decode(row, ("payload",))) and decoded["payload"].get("turns")
        ]

    def mark_reviewed(self, event_id: str, reviewed_at: str) -> None:
        with self.transaction() as connection:
            connection.execute(
                "UPDATE transcripts SET reviewed_at = ?, error = NULL, retry_after = 0 WHERE event_id = ?",
                (reviewed_at, event_id),
            )

    def mark_review_failure(self, event_id: str, error: str, attempted_at: str) -> None:
        with self.transaction() as connection:
            connection.execute(
                "UPDATE transcripts SET error = ?, retry_after = ?, last_attempt_at = ? WHERE event_id = ?",
                (error[-1000:], 0, attempted_at, event_id),
            )

    def recent_failures(self, limit: int = 3) -> list[dict[str, Any]]:
        with self.read() as connection:
            rows = connection.execute(
                "SELECT event_id AS source_event_id, source, error, retry_after, last_attempt_at AS created_at "
                "FROM transcripts WHERE error IS NOT NULL ORDER BY last_attempt_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def transcript_count(self) -> int:
        with self.read() as connection:
            return connection.execute("SELECT COUNT(*) FROM transcripts").fetchone()[0]

    def create_lesson(self, record: dict[str, Any]) -> bool:
        with self.transaction() as connection:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO lessons(lesson_id, statement, scope, status, required_capabilities, "
                "privacy_scope, project, source_lesson_id, public_approved_by, replaces_lesson_id, "
                "repair_attempts, repair_after, repair_error, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                self._lesson_parameters(record),
            )
            return bool(cursor.rowcount)

    def save_lesson(self, record: dict[str, Any]) -> None:
        with self.transaction() as connection:
            connection.execute(
                "INSERT INTO lessons(lesson_id, statement, scope, status, required_capabilities, privacy_scope, "
                "project, source_lesson_id, public_approved_by, replaces_lesson_id, repair_attempts, "
                "repair_after, repair_error, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(lesson_id) DO UPDATE SET statement = excluded.statement, scope = excluded.scope, "
                "status = excluded.status, required_capabilities = excluded.required_capabilities, "
                "privacy_scope = excluded.privacy_scope, project = excluded.project, "
                "source_lesson_id = excluded.source_lesson_id, public_approved_by = excluded.public_approved_by, "
                "replaces_lesson_id = excluded.replaces_lesson_id, repair_attempts = excluded.repair_attempts, "
                "repair_after = excluded.repair_after, repair_error = excluded.repair_error, "
                "updated_at = excluded.updated_at",
                self._lesson_parameters(record),
            )

    @staticmethod
    def _lesson_parameters(record: dict[str, Any]) -> tuple:
        return (
            record["lesson_id"], record["statement"], canonical_json(record["scope"]), record["status"],
            canonical_json(record.get("required_capabilities", [])), record.get("privacy_scope", "project"),
            record.get("project"), record.get("source_lesson_id"), record.get("public_approved_by"),
            record.get("replaces_lesson_id"), record.get("repair_attempts", 0),
            record.get("repair_after", 0), record.get("repair_error"),
            record["created_at"], record.get("updated_at", record["created_at"]),
        )

    def lesson_exists(self, lesson_id: str) -> bool:
        with self.read() as connection:
            row = self._one(connection, "SELECT 1 FROM lessons WHERE lesson_id = ?", (lesson_id,))
        return row is not None

    def get_lesson(self, lesson_id: str) -> dict[str, Any]:
        with self.read() as connection:
            row = self._one(connection, "SELECT * FROM lessons WHERE lesson_id = ?", (lesson_id,))
        if row is None:
            raise KeyError(f"lesson not found: {lesson_id}")
        return self._decode(row, ("scope", "required_capabilities"))

    def replacement_for(self, lesson_id: str) -> dict[str, Any] | None:
        with self.read() as connection:
            row = self._one(
                connection,
                "SELECT * FROM lessons WHERE replaces_lesson_id = ?",
                (lesson_id,),
            )
        return self._decode(row, ("scope", "required_capabilities"))

    def repair_candidates(self) -> list[dict[str, Any]]:
        with self.read() as connection:
            rows = connection.execute(
                "SELECT * FROM lessons AS parent WHERE status = 'quarantined' "
                "AND repair_attempts < 3 "
                "AND NOT EXISTS (SELECT 1 FROM lessons AS child WHERE child.replaces_lesson_id = parent.lesson_id) "
                "ORDER BY updated_at, lesson_id",
            ).fetchall()
        return [self._decode(row, ("scope", "required_capabilities")) for row in rows]

    def list_lessons(self) -> list[dict[str, Any]]:
        with self.read() as connection:
            rows = connection.execute("SELECT * FROM lessons ORDER BY created_at, lesson_id").fetchall()
        return [self._decode(row, ("scope", "required_capabilities")) for row in rows]

    def provisional_public_copy_ids(self) -> list[str]:
        with self.read() as connection:
            rows = connection.execute(
                "SELECT lesson_id FROM lessons WHERE status = 'provisional' AND privacy_scope = 'user' "
                "AND source_lesson_id IS NOT NULL"
            ).fetchall()
        return [row["lesson_id"] for row in rows]

    def recall_lessons(self, project: str | None, include_other_projects: bool) -> list[dict[str, Any]]:
        query = "SELECT * FROM lessons WHERE status IN ('provisional', 'stable')"
        parameters: list[Any] = []
        if not include_other_projects:
            query += " AND (privacy_scope = 'user' OR project = ?)"
            parameters.append(project or "default")
        query += " ORDER BY created_at, lesson_id"
        with self.read() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [self._decode(row, ("scope", "required_capabilities")) for row in rows]

    def review_rules(self, ids: set[str]) -> dict[str, dict]:
        if not ids:
            return {}
        with self.read() as connection:
            rows = connection.execute(
                "SELECT lesson_id, statement, scope FROM lessons WHERE lesson_id IN (SELECT value FROM json_each(?))",
                (json.dumps(sorted(ids)),),
            )
            return {row["lesson_id"]: {"statement": row["statement"], "scope": json.loads(row["scope"])}
                    for row in rows}

    def session_projects(self, source: str, session_id: str) -> set[str]:
        with self.read() as connection:
            rows = connection.execute(
                "SELECT DISTINCT json_extract(payload, '$.cwd') FROM transcripts WHERE source=? AND session_id=?",
                (source, session_id),
            )
            return {row[0] for row in rows if row[0]}

    def add_usage(self, record: dict[str, Any]) -> bool:
        columns = (
            "usage_id", "lesson_id", "task_id", "session_id", "harness", "project", "result",
            "outcome_source", "observation_summary", "query", "recalled_at", "reviewed_at",
            "review_id", "source_event_id", "recall_id", "resolved", "created_at",
        )
        values = (
            record["usage_id"], record["lesson_id"], record["task_id"], record["session_id"],
            record["harness"], record["project"], record["result"],
            record.get("outcome_source", "unknown"), record.get("observation_summary", ""),
            record.get("query", ""), record.get("recalled_at"), record.get("reviewed_at"),
            record.get("review_id"), record.get("source_event_id"), record.get("recall_id"),
            int(record.get("resolved", False)), record["created_at"],
        )
        with self.transaction() as connection:
            cursor = connection.execute(
                f"INSERT OR IGNORE INTO usage_records({', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in columns)})", values,
            )
            return bool(cursor.rowcount)

    def get_usage(self, usage_id: str) -> dict[str, Any]:
        with self.read() as connection:
            row = self._one(connection, "SELECT * FROM usage_records WHERE usage_id = ?", (usage_id,))
        if row is None:
            raise KeyError(f"usage record not found: {usage_id}")
        return self._decode(row)

    def usage_for_lesson(self, lesson_id: str) -> list[dict[str, Any]]:
        with self.read() as connection:
            rows = connection.execute(
                "SELECT * FROM usage_records WHERE lesson_id = ? ORDER BY created_at, usage_id",
                (lesson_id,),
            ).fetchall()
        return [self._decode(row) for row in rows]

    def usage_for_session(
        self, session_id: str, *, recalled_only: bool = False,
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM usage_records WHERE session_id = ?"
        if recalled_only:
            query += " AND result = 'recalled'"
        query += " ORDER BY created_at, usage_id"
        with self.read() as connection:
            rows = connection.execute(query, (session_id,)).fetchall()
        return [self._decode(row) for row in rows]

    def usage_for_review(self, review_id: str) -> list[dict[str, Any]]:
        with self.read() as connection:
            rows = connection.execute(
                "SELECT * FROM usage_records WHERE review_id = ? ORDER BY created_at, usage_id",
                (review_id,),
            ).fetchall()
        return [self._decode(row) for row in rows]

    def list_usage(self) -> list[dict[str, Any]]:
        with self.read() as connection:
            rows = connection.execute("SELECT * FROM usage_records ORDER BY created_at, usage_id").fetchall()
        return [self._decode(row) for row in rows]

    def save_revision(self, record: dict[str, Any]) -> None:
        values = (
            record["revision_id"], record["skill_name"], canonical_json(record["lesson_ids"]), record["content"],
            canonical_json(record.get("files", {})), record["status"], record.get("base_hash"),
            record.get("candidate_hash"), record.get("after_hash"), record.get("approved_by"),
            record.get("eval_report_id"), record.get("revision_type"), record.get("rollback_of"),
            record["created_at"], record.get("published_at"),
        )
        with self.transaction() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO revisions(revision_id, skill_name, lesson_ids, content, files, status, "
                "base_hash, candidate_hash, after_hash, approved_by, eval_report_id, revision_type, rollback_of, "
                "created_at, published_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", values,
            )

    def get_revision(self, revision_id: str) -> dict[str, Any]:
        with self.read() as connection:
            row = self._one(connection, "SELECT * FROM revisions WHERE revision_id = ?", (revision_id,))
        if row is None:
            raise KeyError(f"revision not found: {revision_id}")
        return self._decode(row, ("lesson_ids", "files"))

    def list_revisions(self) -> list[dict[str, Any]]:
        with self.read() as connection:
            rows = connection.execute("SELECT * FROM revisions ORDER BY created_at, revision_id").fetchall()
        return [self._decode(row, ("lesson_ids", "files")) for row in rows]

    def save_revision_base(self, revision_id: str, base_revision_id: str | None) -> None:
        with self.transaction() as connection:
            # Current-format databases predate this link. Add it only on publication.
            connection.execute(
                "CREATE TABLE IF NOT EXISTS revision_bases ("
                "revision_id TEXT PRIMARY KEY REFERENCES revisions(revision_id), "
                "base_revision_id TEXT REFERENCES revisions(revision_id))"
            )
            connection.execute(
                "INSERT OR REPLACE INTO revision_bases VALUES (?, ?)", (revision_id, base_revision_id),
            )

    def recorded_revision_base(self, revision_id: str) -> dict | None:
        with self.read() as connection:
            if not connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'revision_bases'"
            ).fetchone():
                return None
            return self._decode(self._one(
                connection, "SELECT base_revision_id FROM revision_bases WHERE revision_id = ?", (revision_id,),
            ))

    def save_eval_report(self, report: dict[str, Any]) -> None:
        with self.transaction() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO eval_reports(eval_report_id, revision_id, comparison, payload, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    report["eval_report_id"], report["revision_id"], report["comparison"], canonical_json(report),
                    report["created_at"],
                ),
            )

    def get_eval_report(self, eval_report_id: str) -> dict[str, Any]:
        with self.read() as connection:
            row = self._one(connection, "SELECT payload FROM eval_reports WHERE eval_report_id = ?", (eval_report_id,))
        if row is None:
            raise KeyError(f"eval report not found: {eval_report_id}")
        return json.loads(row["payload"])

    def registry(self) -> dict[str, Any]:
        with self.read() as connection:
            rows = connection.execute("SELECT * FROM skill_registry ORDER BY skill_name").fetchall()
        return {"skills": {row["skill_name"]: self._decode(row) for row in rows}}

    def update_skill(self, skill_name: str, changes: dict[str, Any]) -> dict[str, Any]:
        defaults = {
            "current_revision": None,
            "package_hash": None,
            "agent_created": False,
            "state": "active",
            "published_at": None,
            "locked": False,
            "pinned": False,
        }
        unknown = set(changes) - set(defaults)
        if unknown:
            raise ValueError(f"unknown skill fields: {sorted(unknown)}")
        with self.transaction() as connection:
            row = self._one(connection, "SELECT * FROM skill_registry WHERE skill_name = ?", (skill_name,))
            current = self._decode(row) if row else {"skill_name": skill_name, **defaults}
            record = {**current, **changes}
            if row is not None and record == current:
                return record
            columns = tuple(defaults)
            assignments = ", ".join(f"{column} = excluded.{column}" for column in columns)
            connection.execute(
                f"INSERT INTO skill_registry(skill_name, {', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in range(len(columns) + 1))}) "
                f"ON CONFLICT(skill_name) DO UPDATE SET {assignments}",
                (skill_name, *(record[column] for column in columns)),
            )
            return record

    def exports(self) -> dict[str, Any]:
        with self.read() as connection:
            rows = connection.execute("SELECT * FROM exports ORDER BY export_key").fetchall()
        result = {}
        for row in rows:
            record = dict(row)
            result[record.pop("export_key")] = record
        return result

    def save_export(self, export_key: str, record: dict[str, Any]) -> None:
        columns = (
            "harness", "skill_name", "revision_id", "package_hash", "destination",
            "destination_hash", "state", "exported_at",
        )
        with self.transaction() as connection:
            row = self._one(connection, "SELECT * FROM exports WHERE export_key = ?", (export_key,))
            if row is not None and all(row[column] == record[column] for column in columns):
                return
            assignments = ", ".join(f"{column} = excluded.{column}" for column in columns)
            connection.execute(
                f"INSERT INTO exports(export_key, {', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in range(len(columns) + 1))}) "
                f"ON CONFLICT(export_key) DO UPDATE SET {assignments}",
                (export_key, *(record[column] for column in columns)),
            )
