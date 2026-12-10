from __future__ import annotations

import json
import re
import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from super_rsi.engine import LearningEngine
from super_rsi.store import Store

# Exact 0.3.0 schema: migration tests must start from the old persisted representation.
LEGACY_SCHEMA = """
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

FIRST = "2026-01-01T00:00:00Z"
RECALLED = "2026-01-01T12:00:00Z"
SECOND = "2026-01-02T00:00:00Z"


def add_legacy_lesson(connection, lesson_id="lesson_a", status="stable", **changes):
    record = {
        "lesson_id": lesson_id, "statement": "Inspect test collection", "scope": {"when": "testing"},
        "status": status, "required_capabilities": [], "privacy_scope": "project", "project": "project",
        "source_lesson_id": None, "public_approved_by": None, "created_at": FIRST, "updated_at": FIRST,
        **changes,
    }
    connection.execute("INSERT INTO lessons VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (
        record["lesson_id"], record["statement"], json.dumps(record["scope"]), record["status"],
        json.dumps(record["required_capabilities"]), record["privacy_scope"], record["project"],
        record["source_lesson_id"], record["public_approved_by"], record["created_at"], record["updated_at"],
    ))


def add_legacy_episode(connection, episode_id, task, session, created_at, source_event_id=None):
    connection.execute("INSERT INTO episodes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (
        episode_id, task, session, "codex", "project", "failure", "", "", "[]",
        json.dumps([{"source": "test", "summary": "external result"}]), source_event_id, created_at,
    ))


def add_legacy_recall(connection, recall_id="recall_b", task="task-b", session="session-b", lesson_ids=None, created_at=RECALLED):
    connection.execute("INSERT INTO recalls VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (
        recall_id, task, session, "codex", "project", "test collection", json.dumps(lesson_ids or ["lesson_a", "lesson_b"]), created_at,
    ))


def add_legacy_evidence(connection, evidence_id, episode_id, result, recall_id="", resolved=False, lesson_id="lesson_a"):
    connection.execute("INSERT INTO evidence VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (
        evidence_id, lesson_id, episode_id, recall_id, result, "test", "4 passed" if result == "helped" else "collected 0",
        int(resolved), SECOND,
    ))


def make_legacy_home(root: Path):
    with sqlite3.connect(root / "state.db") as connection:
        connection.executescript(LEGACY_SCHEMA)
        add_legacy_lesson(connection)
        add_legacy_lesson(connection, "lesson_b", "provisional")
        payload = {"source": "codex", "session_id": "session-a", "source_file": "session.jsonl", "cwd": "project", "turns": [{"role": "user", "text": "task", "timestamp": FIRST}]}
        connection.execute("INSERT INTO transcripts(event_id,source,source_file,session_id,start_offset,end_offset,payload,created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (
            "event_a", "codex", "session.jsonl", "session-a", 0, 100, json.dumps(payload), FIRST,
        ))
        connection.execute("INSERT INTO cursors VALUES ('session.jsonl', 100, 'session-a')")
        add_legacy_episode(connection, "episode_a", "task-a", "session-a", FIRST, "event_a")
        add_legacy_episode(connection, "episode_b", "task-b", "session-b", SECOND)
        add_legacy_recall(connection)
        add_legacy_evidence(connection, "evidence_a", "episode_a", "observed")
        add_legacy_evidence(connection, "evidence_b", "episode_b", "helped", "recall_b")
        connection.execute("INSERT INTO revisions(revision_id,skill_name,lesson_ids,content,files,status,created_at) VALUES (?, ?, ?, ?, ?, ?, ?)", (
            "revision_a", "testing", '["lesson_a"]', "# Procedure", '{}', "candidate", FIRST,
        ))
        connection.execute("INSERT INTO skill_registry(skill_name,current_revision,package_hash,state,locked) VALUES ('testing','revision_a','hash','active',1)")


def tables(database: Path) -> set[str]:
    with sqlite3.connect(database) as connection:
        return {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}

# Freeze the previous two-object representation; lifecycle fields did not exist in 0.4.
V04_SCHEMA = re.sub(
    r"CREATE TABLE IF NOT EXISTS (episodes|recalls|evidence) \(.*?;", "", LEGACY_SCHEMA, flags=re.S,
)
V04_SCHEMA = re.sub(r"CREATE INDEX IF NOT EXISTS (episodes_session|recalls_session|evidence_lesson).*?;", "", V04_SCHEMA)
V04_SCHEMA += """
CREATE TABLE usage_records (
    usage_id TEXT PRIMARY KEY,
    lesson_id TEXT NOT NULL REFERENCES lessons(lesson_id) ON DELETE CASCADE,
    task_id TEXT NOT NULL, session_id TEXT NOT NULL, harness TEXT NOT NULL, project TEXT NOT NULL,
    result TEXT NOT NULL, outcome_source TEXT NOT NULL DEFAULT 'unknown',
    observation_summary TEXT NOT NULL DEFAULT '', query TEXT NOT NULL DEFAULT '',
    recalled_at TEXT, reviewed_at TEXT, review_id TEXT, source_event_id TEXT, recall_id TEXT,
    resolved INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX usage_review ON usage_records(lesson_id, review_id, COALESCE(recall_id, ''))
WHERE review_id IS NOT NULL;
"""


def add_v04_usage(connection, usage_id, result, session, timestamp, *, source="test", resolved=False, lesson_id="lesson_a"):
    connection.execute(
        "INSERT INTO usage_records(usage_id,lesson_id,task_id,session_id,harness,project,result,"
        "outcome_source,observation_summary,recalled_at,reviewed_at,review_id,recall_id,resolved,created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (usage_id,lesson_id,session,session,"codex","project",result,source,"external result",
         RECALLED if result == "helped" else None,timestamp,usage_id,"recall_b" if result == "helped" else None,int(resolved),timestamp),
    )


def make_v04_home(root):
    with sqlite3.connect(root / "state.db") as connection:
        connection.executescript(V04_SCHEMA)
        add_legacy_lesson(connection)
        add_v04_usage(connection,"origin","observed","a",FIRST)
        add_v04_usage(connection,"help","helped","b",SECOND)



class DatabaseUpgradeTest(unittest.TestCase):
    def test_v04_lifecycle_upgrade_is_backed_up_and_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);make_v04_home(root)
            with sqlite3.connect(root / "state.db") as connection:
                add_v04_usage(connection,"harm","harmed","c","2026-01-03T00:00:00Z")
            store=Store(root)
            self.assertEqual(store.get_lesson("lesson_a")["status"],"quarantined")
            self.assertEqual(store.get_lesson("lesson_a")["repair_attempts"],0)
            self.assertEqual({item["usage_id"] for item in store.list_usage()},{"origin","help","harm"})
            backup=root / "state.before-lifecycle.db"
            with sqlite3.connect(backup) as connection:
                self.assertEqual(connection.execute("SELECT status FROM lessons").fetchone()[0],"stable")
                self.assertNotIn("repair_attempts",{row[1] for row in connection.execute("PRAGMA table_info(lessons)")})
            before=backup.read_bytes();again=Store(root)
            self.assertEqual(again.list_usage(),store.list_usage())
            self.assertEqual(backup.read_bytes(),before)

    def test_lifecycle_upgrade_preserves_archived_resolved_and_self_assessed_rules(self):
        for status,source,resolved,expected in (("stable","test",True,"stable"),("stable","self_assessment",False,"stable"),("archived","test",False,"archived")):
            with self.subTest(status=status,source=source,resolved=resolved),tempfile.TemporaryDirectory() as directory:
                root=Path(directory);make_v04_home(root)
                with sqlite3.connect(root / "state.db") as connection:
                    connection.execute("UPDATE lessons SET status=?",(status,))
                    add_v04_usage(connection,"harm","harmed","c","2026-01-03T00:00:00Z",source=source,resolved=resolved)
                self.assertEqual(Store(root).get_lesson("lesson_a")["status"],expected)

    def test_lifecycle_upgrade_archives_three_no_effect_sessions(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);make_v04_home(root)
            with sqlite3.connect(root / "state.db") as connection:
                for index in range(3):
                    add_v04_usage(connection,f"no-effect-{index}","no_effect",f"no-effect-{index}",f"2026-01-0{index+3}T00:00:00Z")
            self.assertEqual(Store(root).get_lesson("lesson_a")["status"],"archived")

    def test_public_approval_does_not_hide_an_unresolved_external_harm(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_v04_home(root)
            with sqlite3.connect(root / "state.db") as connection:
                add_legacy_lesson(
                    connection, "lesson_public", privacy_scope="user", project=None,
                    public_approved_by="human", source_lesson_id="lesson_a",
                    created_at="2026-01-10T00:00:00Z",
                )
                add_v04_usage(
                    connection, "public-harm", "harmed", "c", "2026-01-11T00:00:00Z",
                    lesson_id="lesson_public",
                )
            store = Store(root)
            self.assertEqual(store.get_lesson("lesson_public")["status"], "quarantined")
            self.assertEqual(store.get_lesson("lesson_public")["public_approved_by"], "human")
            self.assertFalse(store.get_usage("public-harm")["resolved"])

    def test_lifecycle_upgrade_rolls_back_when_reclassification_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);make_v04_home(root)
            with mock.patch("super_rsi.database_upgrade._refresh_statuses",side_effect=RuntimeError("interrupted")):
                with self.assertRaisesRegex(RuntimeError,"interrupted"):
                    Store(root)
            with sqlite3.connect(root / "state.db") as connection:
                self.assertNotIn("repair_attempts",{row[1] for row in connection.execute("PRAGMA table_info(lessons)")})
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM usage_records").fetchone()[0],2)
            self.assertTrue((root / "state.before-lifecycle.db").exists())

    def test_upgrade_flattens_proof_keeps_ids_and_snapshots_the_old_database(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_legacy_home(root)
            store = Store(root)
            self.assertTrue({"episodes", "recalls", "evidence"}.isdisjoint(tables(store.path)))
            self.assertEqual(len(store.list_usage()), 4)
            recalled = store.usage_for_session("session-b", recalled_only=True)
            self.assertEqual({item["lesson_id"] for item in recalled}, {"lesson_a", "lesson_b"})
            helped = store.get_usage("evidence_b")
            self.assertEqual(helped["recalled_at"], RECALLED)
            self.assertEqual(helped["reviewed_at"], SECOND)
            self.assertEqual(helped["session_id"], "session-b")
            self.assertEqual(helped["task_id"], "task-b")
            self.assertEqual(store.get_usage(helped["recall_id"])["lesson_id"], "lesson_a")
            self.assertEqual(store.get_lesson("lesson_a")["status"], "stable")
            self.assertEqual(store.cursor("session.jsonl"), 100)
            self.assertEqual(store.get_transcript("event_a")["reviewed_at"], FIRST)
            self.assertEqual(store.pending_transcripts(), [])
            self.assertEqual(store.get_revision("revision_a")["lesson_ids"], ["lesson_a"])
            self.assertTrue(store.registry()["skills"]["testing"]["locked"])
            backup = root / "state.before-usage.db"
            self.assertTrue({"episodes", "recalls", "evidence"}.issubset(tables(backup)))
            with sqlite3.connect(backup) as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM evidence").fetchone()[0], 2)
                self.assertIsNone(connection.execute("SELECT reviewed_at FROM transcripts").fetchone()[0])
            before = backup.read_bytes()
            again = Store(root)
            self.assertEqual(again.list_usage(), store.list_usage())
            self.assertEqual(backup.read_bytes(), before)

    def test_relative_home_path_can_be_upgraded_and_backed_up(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_legacy_home(root)
            relative = Path(os.path.relpath(root))
            self.assertFalse(relative.is_absolute())
            store = Store(relative)
            self.assertEqual(store.get_lesson("lesson_a")["status"], "stable")
            self.assertEqual(len(store.list_usage()), 4)
            self.assertTrue((root / "state.before-usage.db").exists())

    def test_invalid_or_missing_recall_never_invents_prospective_support(self):
        cases = {
            "missing": "UPDATE evidence SET recall_id='missing' WHERE evidence_id='evidence_b'",
            "different-session": "UPDATE recalls SET session_id='other-session'",
            "different-task": "UPDATE recalls SET task_id='other-task'",
            "omits-rule": "UPDATE recalls SET lesson_ids='[\"lesson_b\"]'",
            "future": "UPDATE recalls SET created_at='2026-01-03T00:00:00Z'",
        }
        for name, update in cases.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                make_legacy_home(root)
                with sqlite3.connect(root / "state.db") as connection:
                    connection.execute(update)
                store = Store(root)
                self.assertEqual(store.get_lesson("lesson_a")["status"], "provisional")
                if name != "future":
                    self.assertIsNone(store.get_usage("evidence_b")["recalled_at"])
                    reference = store.get_usage("evidence_b")["recall_id"]
                    self.assertTrue(reference.startswith("legacy:"))
                    with self.assertRaises(KeyError):
                        store.get_usage(reference)

    def test_harm_and_its_resolution_survive_conversion(self):
        for resolved in (False, True):
            with self.subTest(resolved=resolved), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                make_legacy_home(root)
                with sqlite3.connect(root / "state.db") as connection:
                    add_legacy_episode(connection, "episode_c", "task-c", "session-c", "2026-01-04T00:00:00Z")
                    add_legacy_recall(connection, "recall_c", "task-c", "session-c", created_at="2026-01-03T00:00:00Z")
                    add_legacy_evidence(connection, "evidence_c", "episode_c", "harmed", "recall_c", resolved)
                store = Store(root)
                self.assertEqual(store.get_usage("evidence_c")["resolved"], resolved)
                self.assertEqual(store.get_lesson("lesson_a")["status"], "stable" if resolved else "quarantined")

    def test_explicitly_approved_public_rule_and_archive_keep_their_status(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_legacy_home(root)
            with sqlite3.connect(root / "state.db") as connection:
                add_legacy_lesson(connection, "lesson_public", privacy_scope="user", project=None,
                                  public_approved_by="human", source_lesson_id="lesson_a", created_at="2026-01-10T00:00:00Z")
                add_legacy_lesson(connection, "lesson_archived", "archived")
                add_legacy_evidence(connection, "public_a", "episode_a", "observed", lesson_id="lesson_public")
                add_legacy_evidence(connection, "public_b", "episode_b", "helped", "recall_b", lesson_id="lesson_public")
            store = Store(root)
            self.assertEqual(store.get_lesson("lesson_public")["status"], "stable")
            self.assertEqual(store.get_lesson("lesson_public")["public_approved_by"], "human")
            self.assertEqual(store.get_lesson("lesson_archived")["status"], "archived")

    def test_public_copy_preserves_observed_and_helped_from_the_same_episode(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_legacy_home(root)
            with sqlite3.connect(root / "state.db") as connection:
                add_legacy_lesson(connection, "lesson_public", privacy_scope="user", project=None,
                                  public_approved_by="human", source_lesson_id="lesson_a")
                add_legacy_evidence(connection, "public_observed", "episode_b", "observed", lesson_id="lesson_public")
                add_legacy_evidence(connection, "public_helped", "episode_b", "helped", "recall_b", lesson_id="lesson_public")
            store = Store(root)
            public_history = store.usage_for_lesson("lesson_public")
            self.assertEqual({item["result"] for item in public_history}, {"observed", "helped"})
            self.assertEqual(len(public_history), 2)
            helped = store.get_usage("public_helped")
            self.assertEqual(helped["recall_id"], "legacy:recall_b")
            self.assertIsNone(helped["recalled_at"])
            self.assertEqual(helped["review_id"], "public:lesson_public:episode_b")
            self.assertEqual(store.get_lesson("lesson_public")["status"], "stable")
            self.assertEqual({item["lesson_id"] for item in store.usage_for_review("episode_b")}, {"lesson_a"})
            self.assertEqual({item["lesson_id"] for item in store.usage_for_session("session-b", recalled_only=True)},
                             {"lesson_a", "lesson_b"})
            with self.assertRaises(KeyError):
                store.get_usage(helped["recall_id"])

    def test_different_unmatched_recall_references_preserve_all_old_outcomes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_legacy_home(root)
            with sqlite3.connect(root / "state.db") as connection:
                connection.execute("UPDATE evidence SET recall_id='missing-a' WHERE evidence_id='evidence_b'")
                add_legacy_evidence(connection, "another_result", "episode_b", "harmed", "missing-b")
            store = Store(root)
            outcomes = store.usage_for_review("episode_b")
            self.assertEqual({item["recall_id"] for item in outcomes}, {"legacy:missing-a", "legacy:missing-b"})
            self.assertEqual({item["result"] for item in outcomes}, {"helped", "harmed"})
            self.assertTrue(all(item["recalled_at"] is None for item in outcomes))
            self.assertEqual(store.get_lesson("lesson_a")["status"], "quarantined")

    def test_actual_public_rule_use_stays_in_the_source_event_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_legacy_home(root)
            with sqlite3.connect(root / "state.db") as connection:
                add_legacy_lesson(connection, "lesson_public", privacy_scope="user", project=None,
                                  public_approved_by="human", source_lesson_id="lesson_a")
                add_legacy_recall(connection, "recall_public", lesson_ids=["lesson_public"])
                payload = {"source": "codex", "session_id": "session-b", "source_file": "session-b.jsonl",
                           "cwd": "project", "turns": [{"role": "user", "text": "task", "timestamp": SECOND}]}
                connection.execute("INSERT INTO transcripts(event_id,source,source_file,session_id,start_offset,end_offset,payload,created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (
                    "event_b", "codex", "session-b.jsonl", "session-b", 0, 100, json.dumps(payload), SECOND,
                ))
                connection.execute("UPDATE episodes SET source_event_id='event_b' WHERE episode_id='episode_b'")
                add_legacy_evidence(connection, "public_actual_helped", "episode_b", "helped", "recall_public",
                                    lesson_id="lesson_public")
            engine = LearningEngine(root)
            store = engine.store
            actual = store.get_usage("public_actual_helped")
            self.assertEqual(actual["review_id"], "event_b")
            self.assertEqual(actual["source_event_id"], "event_b")
            self.assertEqual(actual["recalled_at"], RECALLED)
            self.assertEqual(store.get_usage(actual["recall_id"])["lesson_id"], "lesson_public")
            replay = engine.apply_review({}, "event_b")
            self.assertTrue(replay["already_applied"])
            public_results = [item for item in replay["applications"] if item["lesson_id"] == "lesson_public"]
            self.assertEqual(len(public_results), 1)
            self.assertEqual(public_results[0]["result"], "helped")
            self.assertEqual(public_results[0]["usage_id"], "public_actual_helped")

    def test_conversion_failure_rolls_back_the_schema_and_data(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_legacy_home(root)
            with mock.patch("super_rsi.database_upgrade._refresh_statuses", side_effect=RuntimeError("interrupted")):
                with self.assertRaisesRegex(RuntimeError, "interrupted"):
                    Store(root)
            self.assertTrue({"episodes", "recalls", "evidence"}.issubset(tables(root / "state.db")))
            self.assertNotIn("usage_records", tables(root / "state.db"))
            with sqlite3.connect(root / "state.db") as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM evidence").fetchone()[0], 2)
                self.assertIsNone(connection.execute("SELECT reviewed_at FROM transcripts").fetchone()[0])
            self.assertTrue((root / "state.before-usage.db").exists())

    def test_retry_replaces_backup_with_latest_pre_upgrade_state(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_legacy_home(root)
            with mock.patch("super_rsi.database_upgrade._refresh_statuses", side_effect=RuntimeError("interrupted")):
                with self.assertRaises(RuntimeError):
                    Store(root)
            backup = root / "state.before-usage.db"
            with sqlite3.connect(backup) as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM lessons").fetchone()[0], 2)
            with sqlite3.connect(root / "state.db") as connection:
                add_legacy_lesson(connection, "lesson_after_failure", "provisional")
            store = Store(root)
            self.assertEqual(store.get_lesson("lesson_after_failure")["status"], "provisional")
            with sqlite3.connect(backup) as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM lessons").fetchone()[0], 3)
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM evidence").fetchone()[0], 2)
            self.assertEqual(list(root.glob("state.before-usage*.db")), [backup])

    def test_public_copy_keeps_provenance_without_polluting_source_review_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_legacy_home(root)
            with sqlite3.connect(root / "state.db") as connection:
                add_legacy_lesson(connection, "lesson_public", privacy_scope="user", project=None,
                                  public_approved_by="human", source_lesson_id="lesson_a")
                add_legacy_evidence(connection, "public_a", "episode_a", "observed", lesson_id="lesson_public")
                add_legacy_evidence(connection, "public_b", "episode_b", "helped", "recall_b", lesson_id="lesson_public")
            engine = LearningEngine(root)
            store = engine.store
            self.assertEqual({item["lesson_id"] for item in store.usage_for_review("event_a")}, {"lesson_a"})
            self.assertEqual(store.get_usage("public_a")["review_id"], "public:lesson_public:event_a")
            self.assertEqual(store.get_usage("public_a")["source_event_id"], "event_a")
            replay = engine.apply_review({}, "event_a")
            self.assertTrue(replay["already_applied"])
            self.assertEqual(replay["lesson"]["lesson_id"], "lesson_a")
            self.assertEqual(replay["applications"], [])

    def test_backup_failure_does_not_start_conversion(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_legacy_home(root)
            with mock.patch("super_rsi.database_upgrade._backup_database", side_effect=OSError("disk full")):
                with self.assertRaisesRegex(OSError, "disk full"):
                    Store(root)
            self.assertNotIn("usage_records", tables(root / "state.db"))
            self.assertTrue({"episodes", "recalls", "evidence"}.issubset(tables(root / "state.db")))

    def test_concurrent_open_upgrades_only_once(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_legacy_home(root)
            with ThreadPoolExecutor(max_workers=4) as executor:
                stores = list(executor.map(lambda _: Store(root), range(4)))
            self.assertTrue(all(len(store.list_usage()) == 4 for store in stores))
            self.assertTrue((root / "state.before-usage.db").exists())


if __name__ == "__main__":
    unittest.main()
