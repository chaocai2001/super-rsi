from __future__ import annotations

import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest import mock

from super_rsi.store import SCHEMA_VERSION, Store


def transcript_event(event_id="event_1", offset=0):
    return {
        "event_id": event_id,
        "source": "codex",
        "start_offset": offset,
        "end_offset": offset + 100,
        "created_at": "2026-01-01T00:00:00Z",
        "payload": {
            "source": "codex", "source_file": "session.jsonl", "session_id": "session-a",
            "cwd": "/project", "turns": [{"role": "user", "text": "task", "timestamp": ""}],
        },
    }


class StoreTest(unittest.TestCase):
    def test_first_open_retries_wal_switch_while_another_connection_holds_a_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "state.db"
            with closing(sqlite3.connect(database)) as other:
                other.execute("BEGIN IMMEDIATE")
                contender = sqlite3.connect(database, timeout=0)
                with mock.patch("super_rsi.store.sqlite3.connect", return_value=contender), mock.patch(
                    "super_rsi.store.time.sleep", side_effect=lambda _: other.rollback(),
                ) as retry:
                    Store(root)
                retry.assert_called_once()
                self.assertEqual(other.execute("PRAGMA journal_mode").fetchone()[0], "wal")
                self.assertEqual(other.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)

    def test_concurrent_initialization_rechecks_version_after_taking_the_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with sqlite3.connect(root / "state.db") as connection:
                first_read = True
                def execute(query, *args):
                    nonlocal first_read
                    if query == "PRAGMA user_version" and first_read:
                        first_read = False
                        old_version = connection.execute(query).fetchone()
                        Store(root)
                        result = mock.Mock()
                        result.fetchone.return_value = old_version
                        return result
                    return connection.execute(query, *args)
                delayed = mock.Mock(wraps=connection)
                delayed.execute.side_effect = execute
                Store._initialize(delayed)
                self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)

    def test_existing_database_opens_without_a_write_transaction(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = Store(root)
            with store.transaction() as connection:
                self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
                reopened = Store(root)
                self.assertEqual(reopened.list_lessons(), [])

    def test_unversioned_data_is_rejected_without_conversion(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with sqlite3.connect(root / "state.db") as connection:
                connection.execute("CREATE TABLE lessons (lesson_id TEXT)")
                connection.execute("INSERT INTO lessons VALUES ('existing')")
            with self.assertRaisesRegex(ValueError, "unsupported database format"):
                Store(root)
            with sqlite3.connect(root / "state.db") as connection:
                self.assertEqual(connection.execute("SELECT * FROM lessons").fetchall(), [("existing",)])
                self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertEqual(list(root.glob("*.before*")), [])

    def test_unknown_database_version_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with sqlite3.connect(root / "state.db") as connection:
                connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
            with self.assertRaisesRegex(ValueError, "unsupported database format"):
                Store(root)

    def test_initialization_closes_its_schema_connection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            connection = sqlite3.connect(root / "state.db")
            with mock.patch.object(Store, "_connect", return_value=connection):
                Store(root)
            with self.assertRaises(sqlite3.ProgrammingError):
                connection.execute("SELECT 1")

    def test_skill_update_preserves_other_rows_and_skips_unchanged_writes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory))
            store.update_skill("first", {"current_revision": "revision-a", "locked": True})
            store.update_skill("second", {"current_revision": "revision-b"})
            with store.transaction() as connection:
                updated = store.update_skill("first", {"pinned": True})
                writes = connection.total_changes
                self.assertEqual(store.update_skill("first", {"pinned": True}), updated)
                self.assertEqual(connection.total_changes, writes)
            records = store.registry()["skills"]
            self.assertTrue(records["first"]["locked"])
            self.assertTrue(records["first"]["pinned"])
            self.assertEqual(records["second"]["current_revision"], "revision-b")

    def test_export_update_preserves_other_rows_and_skips_unchanged_writes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory))
            record = {
                "harness": "codex", "skill_name": "testing", "revision_id": "revision-a",
                "package_hash": "hash-a", "destination": "/native/testing",
                "destination_hash": "hash-a", "state": "active", "exported_at": "2026-01-01T00:00:00Z",
            }
            store.save_export("codex:testing", record)
            store.save_export("kimi:testing", {**record, "harness": "kimi"})
            updated = {**record, "state": "archived"}
            with store.transaction() as connection:
                store.save_export("codex:testing", updated)
                writes = connection.total_changes
                store.save_export("codex:testing", updated)
                self.assertEqual(connection.total_changes, writes)
            self.assertEqual(store.exports()["codex:testing"], updated)
            self.assertEqual(store.exports()["kimi:testing"]["state"], "active")

    def test_transcript_and_cursor_commit_atomically_and_idempotently(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory))
            event = transcript_event()
            self.assertTrue(store.save_transcript(event))
            self.assertFalse(store.save_transcript(event))
            self.assertEqual(store.cursor("session.jsonl"), 100)
            self.assertEqual(store.transcript_count(), 1)
            self.assertEqual(len(store.pending_transcripts()), 1)

    def test_concurrent_duplicate_sync_has_one_winner(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory))
            with ThreadPoolExecutor(max_workers=6) as executor:
                results = list(executor.map(lambda _: store.save_transcript(transcript_event()), range(6)))
            self.assertEqual(sum(results), 1)
            self.assertEqual(store.transcript_count(), 1)

    def test_fresh_schema_has_only_rule_and_usage_business_tables(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory))
            with store.read() as connection:
                tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            self.assertTrue({"lessons", "usage_records"}.issubset(tables))
            self.assertTrue({"episodes", "recalls", "evidence"}.isdisjoint(tables))
            self.assertFalse((Path(directory) / "state.before-usage.db").exists())

    @staticmethod
    def lesson_record() -> dict:
        return {
            "lesson_id": "lesson_a", "statement": "Check test collection", "scope": {"when": "testing"},
            "status": "provisional", "project": "project", "created_at": "2026-01-01T00:00:00Z",
        }

    @staticmethod
    def usage_record(usage_id="usage_a", result="recalled") -> dict:
        return {
            "usage_id": usage_id, "lesson_id": "lesson_a", "task_id": "task", "session_id": "session",
            "harness": "codex", "project": "project", "result": result,
            "recalled_at": "2026-01-02T00:00:00Z", "created_at": "2026-01-02T00:00:00Z",
        }

    def test_transaction_rolls_back_rule_and_usage_together(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory))
            with self.assertRaises(RuntimeError):
                with store.transaction():
                    store.create_lesson(self.lesson_record())
                    store.add_usage(self.usage_record())
                    raise RuntimeError("stop")
            self.assertEqual(store.list_lessons(), [])
            self.assertEqual(store.list_usage(), [])

    def test_recall_history_is_retained_when_results_are_appended(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory))
            store.create_lesson(self.lesson_record())
            store.add_usage(self.usage_record())
            store.add_usage(self.usage_record("usage_repeated"))
            outcome = {
                **self.usage_record("usage_helped", "helped"), "recall_id": "usage_a", "review_id": "review_a",
                "reviewed_at": "2026-01-03T00:00:00Z", "outcome_source": "test",
                "observation_summary": "4 passed", "created_at": "2026-01-03T00:00:00Z",
            }
            self.assertTrue(store.add_usage(outcome))
            self.assertFalse(store.add_usage({**outcome, "usage_id": "usage_duplicate"}))
            harmed = {**outcome, "usage_id": "usage_harmed", "result": "harmed", "review_id": "review_b"}
            self.assertTrue(store.add_usage(harmed))
            self.assertEqual(len(store.list_usage()), 4)
            self.assertEqual(len(store.usage_for_session("session", recalled_only=True)), 2)
            self.assertEqual(len(store.usage_for_lesson("lesson_a")), 4)
            self.assertEqual(store.usage_for_review("review_a")[0]["result"], "helped")
            self.assertEqual(store.get_usage("usage_a")["result"], "recalled")
            self.assertIsNone(store.get_usage("usage_a")["review_id"])
            self.assertFalse(store.get_usage("usage_harmed")["resolved"])
            self.assertFalse(store.get_usage("usage_harmed")["resolved"])
            self.assertFalse(store.get_usage("usage_helped")["resolved"])

    def test_replacement_and_retry_metadata_survive_reopening(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = Store(root)
            parent = self.lesson_record()
            store.create_lesson(parent)
            updated = store.get_lesson(parent["lesson_id"])
            self.assertEqual(updated["repair_attempts"], 0)
            updated.update({"status": "quarantined", "repair_attempts": 2, "repair_after": 1234.5, "repair_error": "deferred"})
            store.save_lesson(updated)
            child = {**parent, "lesson_id": "lesson_child", "replaces_lesson_id": parent["lesson_id"]}
            self.assertTrue(store.create_lesson(child))
            self.assertFalse(store.create_lesson({**child, "lesson_id": "lesson_duplicate"}))
            reopened = Store(root)
            self.assertEqual(reopened.get_lesson(parent["lesson_id"]), updated)
            self.assertEqual(reopened.get_lesson("lesson_child")["replaces_lesson_id"], parent["lesson_id"])

    def test_usage_requires_an_existing_rule_and_duplicate_writes_are_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory))
            with self.assertRaises(sqlite3.IntegrityError):
                store.add_usage(self.usage_record())
            store.create_lesson(self.lesson_record())
            with ThreadPoolExecutor(max_workers=6) as executor:
                inserted = list(executor.map(lambda _: store.add_usage(self.usage_record()), range(6)))
            self.assertEqual(sum(inserted), 1)
            self.assertEqual(len(store.list_usage()), 1)
            with self.assertRaises(KeyError):
                store.get_usage("missing")

    def test_failure_has_no_cooldown_and_reviewed_state_clears_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory))
            store.save_transcript(transcript_event())
            store.mark_review_failure("event_1", "unavailable", "2026-01-01T00:00:00Z")
            pending = store.pending_transcripts()
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]["retry_after"], 0)
            with store.transaction() as connection:
                connection.execute("UPDATE transcripts SET retry_after = 4102444800 WHERE event_id = 'event_1'")
            self.assertEqual(len(store.pending_transcripts()), 1)
            self.assertEqual(store.recent_failures()[0]["error"], "unavailable")
            store.mark_reviewed("event_1", "2026-01-02T00:00:00Z")
            self.assertEqual(store.pending_transcripts(), [])
            self.assertEqual(store.recent_failures(), [])


if __name__ == "__main__":
    unittest.main()
