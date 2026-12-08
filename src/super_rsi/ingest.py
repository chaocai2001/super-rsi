from __future__ import annotations

from pathlib import Path
import time

from .store import Store
from .util import content_hash, utc_now


class HarnessIngest:
    def __init__(self, store: Store):
        self.store = store

    def sync(
        self, adapter, workspace: Path | None = None, idle_seconds: int = 0,
        session_id: str | None = None,
    ) -> list[dict]:
        synced = []
        for path in adapter.find_log_files(workspace, session_id):
            if idle_seconds and time.time() - path.stat().st_mtime < idle_seconds:
                continue
            source_file = str(path)
            offset = self.store.cursor(source_file)
            transcript, end_offset = adapter.parse_file(path, offset)
            if end_offset == offset:
                continue
            payload = transcript.as_dict() if transcript else {
                "source": adapter.name,
                "session_id": path.stem,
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
            if self.store.save_transcript(event):
                synced.append(event)
        return synced
