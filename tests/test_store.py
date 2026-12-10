from __future__ import annotations

import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from super_rsi.store import Store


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

    def test_transaction_rolls_back_partial_episode(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory))
            episode = {
                "episode_id": "episode_a", "task_id": "task", "session_id": "session",
                "harness": "codex", "project": "project", "outcome": "success",
                "observations": [], "created_at": "2026-01-01T00:00:00Z",
            }
            with self.assertRaises(RuntimeError):
                with store.transaction():
                    store.insert_episode(episode)
                    raise RuntimeError("stop")
            self.assertEqual(store.list_episodes(), [])

    def test_failure_backoff_and_reviewed_state(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory))
            store.save_transcript(transcript_event())
            store.mark_review_failure("event_1", "unavailable", 4102444800, "2026-01-01T00:00:00Z")
            self.assertEqual(store.pending_transcripts(respect_backoff=True), [])
            self.assertEqual(store.recent_failures()[0]["error"], "unavailable")
            store.mark_reviewed("event_1", "2026-01-02T00:00:00Z")
            self.assertEqual(store.pending_transcripts(), [])
            self.assertEqual(store.recent_failures(), [])


if __name__ == "__main__":
    unittest.main()
