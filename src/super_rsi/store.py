from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Iterator

from .util import canonical_json, read_json

SCHEMA = """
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
CREATE TABLE IF NOT EXISTS cursors (
    source_file TEXT PRIMARY KEY,
    offset INTEGER NOT NULL,
    session_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS episodes (
    episode_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    harness TEXT NOT NULL,
    project TEXT NOT NULL,
    outcome TEXT NOT NULL,
    surprise TEXT NOT NULL,
    causal_hypothesis TEXT NOT NULL,
    alternative_explanations TEXT NOT NULL,
    observations TEXT NOT NULL,
    source_event_id TEXT UNIQUE,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS episodes_session ON episodes(session_id);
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
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS lessons_recall ON lessons(status, privacy_scope, project);
CREATE TABLE IF NOT EXISTS recalls (
    recall_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    harness TEXT NOT NULL,
    project TEXT NOT NULL,
    query TEXT NOT NULL,
    lesson_ids TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS recalls_session ON recalls(session_id, created_at);
CREATE TABLE IF NOT EXISTS evidence (
    evidence_id TEXT PRIMARY KEY,
    lesson_id TEXT NOT NULL REFERENCES lessons(lesson_id) ON DELETE CASCADE,
    episode_id TEXT NOT NULL REFERENCES episodes(episode_id) ON DELETE CASCADE,
    recall_id TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL,
    outcome_source TEXT NOT NULL,
    observation_summary TEXT NOT NULL,
    resolved INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE(lesson_id, episode_id, recall_id)
);
CREATE INDEX IF NOT EXISTS evidence_lesson ON evidence(lesson_id, result, outcome_source);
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
    last_used_at TEXT,
    locked INTEGER NOT NULL DEFAULT 0,
    pinned INTEGER NOT NULL DEFAULT 0,
    archived_at TEXT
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
            connection.executescript(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA busy_timeout = 30000")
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

    locked = transaction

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

    def pending_transcripts(
        self, source: str | None = None, session_id: str | None = None, respect_backoff: bool = False
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM transcripts WHERE reviewed_at IS NULL"
        parameters: list[Any] = []
        if source:
            query += " AND source = ?"
            parameters.append(source)
        if session_id:
            query += " AND session_id = ?"
            parameters.append(session_id)
        if respect_backoff:
            query += " AND retry_after <= ?"
            parameters.append(time.time())
        query += " ORDER BY created_at, event_id"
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

    def mark_review_failure(self, event_id: str, error: str, retry_after: float, attempted_at: str) -> None:
        with self.transaction() as connection:
            connection.execute(
                "UPDATE transcripts SET error = ?, retry_after = ?, last_attempt_at = ? WHERE event_id = ?",
                (error[-1000:], retry_after, attempted_at, event_id),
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

    def insert_episode(self, record: dict[str, Any]) -> None:
        with self.transaction() as connection:
            connection.execute(
                "INSERT INTO episodes(episode_id, task_id, session_id, harness, project, outcome, surprise, "
                "causal_hypothesis, alternative_explanations, observations, source_event_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record["episode_id"], record["task_id"], record["session_id"], record["harness"],
                    record["project"], record["outcome"], record.get("surprise", ""),
                    record.get("causal_hypothesis", ""), canonical_json(record.get("alternative_explanations", [])),
                    canonical_json(record["observations"]), record.get("source_event_id"), record["created_at"],
                ),
            )

    def get_episode(self, episode_id: str) -> dict[str, Any]:
        with self.read() as connection:
            row = self._one(connection, "SELECT * FROM episodes WHERE episode_id = ?", (episode_id,))
        if row is None:
            raise KeyError(f"episode not found: {episode_id}")
        return self._decode(row, ("alternative_explanations", "observations"))

    def get_episode_by_source(self, source_event_id: str) -> dict[str, Any] | None:
        with self.read() as connection:
            row = self._one(connection, "SELECT * FROM episodes WHERE source_event_id = ?", (source_event_id,))
        return self._decode(row, ("alternative_explanations", "observations"))

    def list_episodes(self) -> list[dict[str, Any]]:
        with self.read() as connection:
            rows = connection.execute("SELECT * FROM episodes ORDER BY created_at, episode_id").fetchall()
        return [self._decode(row, ("alternative_explanations", "observations")) for row in rows]

    def create_lesson(self, record: dict[str, Any]) -> bool:
        with self.transaction() as connection:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO lessons(lesson_id, statement, scope, status, required_capabilities, "
                "privacy_scope, project, source_lesson_id, public_approved_by, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                self._lesson_parameters(record),
            )
            return bool(cursor.rowcount)

    def save_lesson(self, record: dict[str, Any]) -> None:
        with self.transaction() as connection:
            connection.execute(
                "INSERT INTO lessons(lesson_id, statement, scope, status, required_capabilities, privacy_scope, "
                "project, source_lesson_id, public_approved_by, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(lesson_id) DO UPDATE SET statement = excluded.statement, scope = excluded.scope, "
                "status = excluded.status, required_capabilities = excluded.required_capabilities, "
                "privacy_scope = excluded.privacy_scope, project = excluded.project, "
                "source_lesson_id = excluded.source_lesson_id, public_approved_by = excluded.public_approved_by, "
                "updated_at = excluded.updated_at",
                self._lesson_parameters(record),
            )

    @staticmethod
    def _lesson_parameters(record: dict[str, Any]) -> tuple:
        return (
            record["lesson_id"], record["statement"], canonical_json(record["scope"]), record["status"],
            canonical_json(record.get("required_capabilities", [])), record.get("privacy_scope", "project"),
            record.get("project"), record.get("source_lesson_id"), record.get("public_approved_by"),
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

    def project_lesson(self, lesson_id: str, project: str) -> dict[str, Any] | None:
        with self.read() as connection:
            row = self._one(
                connection,
                "SELECT * FROM lessons WHERE lesson_id = ? AND privacy_scope = 'project' AND project = ?",
                (lesson_id, project),
            )
        return self._decode(row, ("scope", "required_capabilities"))

    def list_lessons(self) -> list[dict[str, Any]]:
        with self.read() as connection:
            rows = connection.execute("SELECT * FROM lessons ORDER BY created_at, lesson_id").fetchall()
        return [self._decode(row, ("scope", "required_capabilities")) for row in rows]

    def recall_lessons(self, project: str | None, include_other_projects: bool) -> list[dict[str, Any]]:
        query = "SELECT * FROM lessons WHERE status IN ('provisional', 'stable')"
        parameters: list[Any] = []
        if project is not None and not include_other_projects:
            query += " AND (privacy_scope = 'user' OR project = ?)"
            parameters.append(project)
        query += " ORDER BY created_at, lesson_id"
        with self.read() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [self._decode(row, ("scope", "required_capabilities")) for row in rows]

    def insert_recall(self, record: dict[str, Any]) -> None:
        with self.transaction() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO recalls(recall_id, task_id, session_id, harness, project, query, "
                "lesson_ids, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record["recall_id"], record["task_id"], record["session_id"], record["harness"],
                    record["project"], record["query"], canonical_json(record["lesson_ids"]), record["created_at"],
                ),
            )

    def recalls_for_session(self, session_id: str) -> list[dict[str, Any]]:
        with self.read() as connection:
            rows = connection.execute(
                "SELECT * FROM recalls WHERE session_id = ? ORDER BY created_at, recall_id", (session_id,)
            ).fetchall()
        return [self._decode(row, ("lesson_ids",)) for row in rows]

    def add_evidence(self, record: dict[str, Any]) -> bool:
        with self.transaction() as connection:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO evidence(evidence_id, lesson_id, episode_id, recall_id, result, "
                "outcome_source, observation_summary, resolved, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record["evidence_id"], record["lesson_id"], record["episode_id"], record.get("recall_id", ""),
                    record["result"], record["outcome_source"], record.get("observation_summary", ""),
                    int(record.get("resolved", False)), record["created_at"],
                ),
            )
            return bool(cursor.rowcount)

    def evidence_for_lesson(self, lesson_id: str) -> list[dict[str, Any]]:
        with self.read() as connection:
            rows = connection.execute(
                "SELECT * FROM evidence WHERE lesson_id = ? ORDER BY created_at, evidence_id", (lesson_id,)
            ).fetchall()
        return [self._decode(row) for row in rows]

    def evidence_for_status(self, lesson_id: str) -> list[dict[str, Any]]:
        """Load external-evidence context in one consistent database read."""
        with self.read() as connection:
            rows = connection.execute(
                "SELECT evidence.*, episodes.session_id AS episode_session_id, "
                "episodes.project AS episode_project, episodes.created_at AS episode_created_at, "
                "recalls.created_at AS recall_created_at "
                "FROM evidence JOIN episodes ON episodes.episode_id = evidence.episode_id "
                "LEFT JOIN recalls ON recalls.recall_id = evidence.recall_id "
                "AND recalls.session_id = episodes.session_id "
                "WHERE evidence.lesson_id = ? ORDER BY evidence.created_at, evidence.evidence_id",
                (lesson_id,),
            ).fetchall()
        return [self._decode(row) for row in rows]

    def evidence_for_episode(self, episode_id: str) -> list[dict[str, Any]]:
        with self.read() as connection:
            rows = connection.execute(
                "SELECT * FROM evidence WHERE episode_id = ? ORDER BY created_at, evidence_id", (episode_id,)
            ).fetchall()
        return [self._decode(row) for row in rows]

    def list_evidence(self) -> list[dict[str, Any]]:
        with self.read() as connection:
            rows = connection.execute("SELECT * FROM evidence ORDER BY created_at, evidence_id").fetchall()
        return [self._decode(row) for row in rows]

    def resolve_counterexamples(self, lesson_id: str) -> None:
        with self.transaction() as connection:
            connection.execute(
                "UPDATE evidence SET resolved = 1 WHERE lesson_id = ? AND result = 'harmed'", (lesson_id,)
            )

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
            "last_used_at": None,
            "locked": False,
            "pinned": False,
            "archived_at": None,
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

    def write_registry(self, registry: dict[str, Any]) -> None:
        with self.transaction() as connection:
            connection.execute("DELETE FROM skill_registry")
            for name, record in registry.get("skills", {}).items():
                connection.execute(
                    "INSERT INTO skill_registry(skill_name, current_revision, package_hash, agent_created, state, "
                    "published_at, last_used_at, locked, pinned, archived_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        name, record.get("current_revision"), record.get("package_hash"),
                        int(record.get("agent_created", False)), record.get("state", "active"),
                        record.get("published_at"), record.get("last_used_at"), int(record.get("locked", False)),
                        int(record.get("pinned", False)), record.get("archived_at"),
                    ),
                )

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

    def write_exports(self, exports: dict[str, Any]) -> None:
        with self.transaction() as connection:
            connection.execute("DELETE FROM exports")
            for key, record in exports.items():
                connection.execute(
                    "INSERT INTO exports(export_key, harness, skill_name, revision_id, package_hash, destination, "
                    "destination_hash, state, exported_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        key, record["harness"], record["skill_name"], record["revision_id"], record["package_hash"],
                        record["destination"], record["destination_hash"], record["state"], record["exported_at"],
                    ),
                )

    def import_cursors(self, old_root: Path) -> None:
        path = old_root / "cursors.json"
        if not path.is_file():
            return
        state = read_json(path)
        for source_file, record in state.get("files", {}).items():
            self.commit_cursor(source_file, int(record["offset"]), record.get("session_id", ""))
