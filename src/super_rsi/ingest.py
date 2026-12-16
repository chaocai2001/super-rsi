from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
import time

from .adapters.base import LogReadError, TruncatedLogError
from .store import Store
from .util import content_hash, utc_now


class HarnessIngest:
    def __init__(self, store: Store):
        self.store = store
        self.errors: list[dict] = []
        self._legacy_paths: dict[str, list[str]] | None = None

    def sync(
        self, adapter, workspace: Path | None = None, idle_seconds: int = 0,
        session_id: str | None = None,
    ) -> list[dict]:
        synced = []
        self.errors.clear()
        self._legacy_paths = None
        try:
            paths = adapter.find_log_files(workspace, session_id)
        except LogReadError as error:
            self.errors.append(error.as_dict())
            return []
        incremental = hasattr(adapter, "parse_incremental")
        for path in paths:
            try:
                modified = adapter.log_mtime(path) if hasattr(adapter, "log_mtime") else path.stat().st_mtime
                if idle_seconds and time.time() - modified < idle_seconds:
                    continue
                # Keep OpenCode's in-place edits and their checkpoints under one lock.
                with self.store.transaction() if incremental else nullcontext():
                    event = self._sync_log(adapter, path, incremental)
            except LogReadError as error:
                self.errors.append(error.as_dict())
                continue
            except TruncatedLogError as error:
                self.errors.append({"stage": "sync", "source_file": str(path), "error": str(error)})
                continue
            if event:
                synced.append(event)
        return synced

    def _legacy_offset(self, adapter, path: Path, current: str) -> int:
        # Only scan old paths on a cursor miss. A relative name alone cannot
        # identify a session once the caller has changed working directories.
        if self._legacy_paths is None:
            self._legacy_paths = {}
            for key in self.store.file_cursor_paths():
                try:
                    resolved = str(Path(key).resolve())
                except (OSError, RuntimeError):
                    continue
                if key != resolved:
                    self._legacy_paths.setdefault(resolved, []).append(key)
        for old in self._legacy_paths.get(current, []):
            history = self.store.transcripts_for_file(old)
            saved = next((item["payload"] for item in history if item["payload"].get("turns")), None)
            if not saved or saved["source"] != adapter.name:
                continue
            log, _ = adapter.parse_file(path, 0)
            if log and log.session_id == saved["session_id"] and log.cwd == saved.get("cwd", ""):
                self.store.move_file_history(old, current)
                return self.store.cursor(current)
        return 0

    def _sync_log(self, adapter, path, incremental: bool) -> dict | None:
        source_file = adapter.log_key(path) if hasattr(adapter, "log_key") else str(path.resolve())
        offset = self.store.cursor(source_file)
        if incremental:
            history = adapter.session_history(self.store, source_file, adapter.log_session_id(path))
            transcript, end_offset = adapter.parse_incremental(path, offset, history)
        else:
            if not offset:
                offset = self._legacy_offset(adapter, path, source_file)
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
        payload["source_file"] = source_file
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
