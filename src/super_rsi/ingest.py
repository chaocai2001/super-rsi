from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
import time

from .adapters.base import TruncatedLogError
from .store import Store
from .util import content_hash, utc_now


class HarnessIngest:
    def __init__(self, store: Store):
        self.store = store
        self.errors: list[dict] = []

    def sync(
        self, adapter, workspace: Path | None = None, idle_seconds: int = 0,
        session_id: str | None = None,
    ) -> list[dict]:
        synced = []
        self.errors.clear()
        for path in adapter.find_log_files(workspace, session_id):
            modified = adapter.log_mtime(path) if hasattr(adapter, "log_mtime") else path.stat().st_mtime
            if idle_seconds and time.time() - modified < idle_seconds:
                continue
            incremental = hasattr(adapter, "parse_incremental")
            # OpenCode edits messages in place. Read its prior versions and persist
            # the delta under one lock, including when the active storage changes.
            try:
                with self.store.transaction() if incremental else nullcontext():
                    event = self._sync_log(adapter, path, incremental)
            except TruncatedLogError as error:
                self.errors.append({"stage": "sync", "source_file": str(path), "error": str(error)})
                continue
            if event:
                synced.append(event)
        return synced

    def _sync_log(self, adapter, path, incremental: bool) -> dict | None:
        source_file = adapter.log_key(path) if hasattr(adapter, "log_key") else str(path)
        offset = self.store.cursor(source_file)
        if incremental:
            history = adapter.session_history(self.store, source_file, adapter.log_session_id(path))
            transcript, end_offset = adapter.parse_incremental(path, offset, history)
        else:
            transcript, end_offset = adapter.parse_file(path, offset)
        if end_offset == offset:
            return None
        payload = transcript.as_dict() if transcript else {
            "source": adapter.name,
            "session_id": adapter.log_session_id(path) if hasattr(adapter, "log_session_id") else path.stem,
            "cwd": "",
            "source_file": source_file,
            "turns": [],
        }
        event = {
            "event_id": "event_" + content_hash(f"{source_file}:{offset}")[:24],
            "event_type": "transcript.synced",
            "created_at": utc_now(),
            "source": adapter.name,
            "start_offset": offset,
            "end_offset": end_offset,
            "payload": payload,
        }
        if self.store.save_transcript(event) and (not incremental or payload["turns"]):
            return event
        return None
