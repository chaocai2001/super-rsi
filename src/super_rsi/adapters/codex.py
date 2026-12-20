from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from .base import (
    MAX_MESSAGE_CHARS,
    MAX_TOOL_CHARS,
    Transcript,
    Turn,
    clip,
    content_text,
    decode_records,
    file_runs_auto,
    first_user_prompt,
    is_worker_prompt,
    read_complete_chunk,
    strip_context_wrappers,
)
from ..invocations import tool_runs_auto

TEXT_TYPES = frozenset({"input_text", "output_text", "text"})


class CodexAdapter:
    name = "codex"

    def __init__(self, sessions_dir: Path | None = None):
        self.sessions_dir = sessions_dir or Path.home() / ".codex" / "sessions"

    def session_context(self, session_id: str) -> tuple[str | None, bool | None] | None:
        for path in self.sessions_dir.rglob(f"*{session_id}.jsonl"):
            meta = self._metadata(path)
            if (meta.get("id") or meta.get("session_id")) == session_id:
                return meta.get("cwd"), self.worker_session_status(path)
        return None

    def find_log_files(
        self, workspace: Path | None = None, session_id: str | None = None,
    ) -> list[Path]:
        if not self.sessions_dir.is_dir():
            return []
        expected = str(workspace.resolve()) if workspace else None
        files = []
        entries = [(path, self._metadata(path)) for path in sorted(self.sessions_dir.rglob("*.jsonl"))]
        metadata_index = {metadata.get("id") or metadata.get("session_id"): (path, metadata)
                          for path, metadata in entries}
        for path, metadata in entries:
            if expected and metadata.get("cwd") != expected:
                continue
            if session_id and (metadata.get("id") or metadata.get("session_id")) != session_id:
                continue
            if self.worker_session_status(path, metadata_index) is not False:
                continue
            files.append(path)
        return files

    def worker_session_status(self, path: Path, metadata_index: dict | None = None) -> bool | None:
        prompt = first_user_prompt(path, self._user_text)
        metadata = self._metadata(path)
        if self._internal(path, metadata, prompt):
            return True
        parent = self._parent_id(metadata)
        if parent:
            if metadata_index is None:
                metadata_index = {}
                for candidate in self.sessions_dir.rglob("*.jsonl"):
                    meta = self._metadata(candidate)
                    metadata_index[meta.get("id") or meta.get("session_id")] = (candidate, meta)
            visited = set()
            while parent and parent not in visited:
                visited.add(parent)
                entry = metadata_index.get(parent)
                if entry is None:
                    break
                parent_path, parent_meta = entry
                if self._internal(parent_path, parent_meta):
                    return True
                parent = self._parent_id(parent_meta)
        return False if prompt else None

    def _internal(self, path: Path, metadata: dict, prompt: str | None = None) -> bool:
        if prompt is None:
            prompt = first_user_prompt(path, self._user_text)
        if is_worker_prompt(prompt):
            return True
        start = self._history_end(metadata)
        if start and is_worker_prompt(first_user_prompt(path, self._user_text, start)):
            return True
        return file_runs_auto(path, self._tool_calls)

    @staticmethod
    def _history_end(metadata: dict) -> int:
        ordinal = metadata.get("subagent_history_start_ordinal")
        return ordinal if type(ordinal) is int and ordinal > 0 else 0

    @staticmethod
    def _parent_id(metadata: dict) -> str | None:
        parent = metadata.get("parent_thread_id") or metadata.get("forked_from_id")
        source = metadata.get("source") or {}
        subagent = source.get("subagent") if isinstance(source, dict) else None
        if not parent and isinstance(subagent, dict):
            spawn = subagent.get("thread_spawn") or {}
            parent = subagent.get("parent_thread_id") or (spawn.get("parent_thread_id") if isinstance(spawn, dict) else None)
        if not parent and metadata.get("id") and metadata.get("session_id") != metadata["id"]:
            parent = metadata.get("session_id")
        return parent

    @staticmethod
    def _tool_calls(record: dict):
        payload = record.get("payload") or {}
        if (
            record.get("type") == "response_item" and isinstance(payload, dict)
            and payload.get("type") in {"custom_tool_call", "function_call"}
        ):
            yield payload.get("name", ""), payload.get("input") or payload.get("arguments") or ""

    def parse_file(self, path: Path, offset: int = 0) -> tuple[Transcript | None, int]:
        chunk, end_offset = read_complete_chunk(path, offset)
        if not chunk:
            return None, offset
        metadata = self._metadata(path)
        transcript = Transcript(
            source=self.name,
            session_id=metadata.get("id") or metadata.get("session_id") or self._session_id(path),
            cwd=metadata.get("cwd") or "",
            started_at=metadata.get("timestamp") or "",
            source_file=str(path),
        )
        # Forked rollouts copy parent records with new timestamps. The native
        # ordinal is absolute, including the child's own metadata at line zero.
        start = self._history_end(metadata)
        if start:
            with path.open("rb") as handle:
                for _ in range(start):
                    if not handle.readline():
                        break
                chunk = chunk[max(0, handle.tell() - offset):]
        for record in decode_records(chunk):
            if any(tool_runs_auto(name, arguments) for name, arguments in self._tool_calls(record)):
                transcript.runs_auto = True
            payload = record.get("payload") or {}
            if record.get("type") != "response_item" or not isinstance(payload, dict):
                continue
            payload_type = payload.get("type")
            timestamp = record.get("timestamp", "")
            if payload_type == "message":
                role = payload.get("role", "")
                if role not in {"user", "assistant"}:
                    continue
                text = content_text(payload.get("content"), TEXT_TYPES)
                if role == "user":
                    text = strip_context_wrappers(text)
                if not text.strip():
                    continue
                transcript.turns.append(Turn(role, clip(text, MAX_MESSAGE_CHARS), timestamp))
            elif payload_type in {"custom_tool_call", "function_call"}:
                arguments = payload.get("input") or payload.get("arguments") or ""
                if not isinstance(arguments, str):
                    arguments = json.dumps(arguments, ensure_ascii=False)
                transcript.turns.append(Turn(
                    "tool", f"{payload.get('name', '?')}: {clip(arguments, MAX_TOOL_CHARS)}", timestamp
                ))
            elif payload_type in {"custom_tool_call_output", "function_call_output"}:
                output = content_text(payload.get("output"), TEXT_TYPES) or str(payload.get("output") or "")
                transcript.turns.append(Turn("tool_output", clip(output, MAX_TOOL_CHARS), timestamp))
        if not transcript.turns:
            return None, end_offset
        return transcript, end_offset

    def review_command(self, prompt: str) -> list[str]:
        executable = os.environ.get("CODEX_BIN") or shutil.which("codex")
        if not executable:
            candidates = (
                Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"),
                Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"),
                Path("/Applications/ChatGPT.app/Contents/Resources/codex"),
            )
            executable = str(next((path for path in candidates if path.exists()), "codex"))
        return [executable, "exec", "--ephemeral", prompt]

    def evaluation_command(self, prompt: str) -> list[str]:
        return [*self.review_command(prompt), "--json"]

    @staticmethod
    def _user_text(record: dict) -> str:
        payload = record.get("payload") or {}
        if (
            record.get("type") != "response_item" or not isinstance(payload, dict)
            or payload.get("type") != "message" or payload.get("role") != "user"
        ):
            return ""
        return strip_context_wrappers(content_text(payload.get("content"), TEXT_TYPES))

    @staticmethod
    def _session_id(path: Path) -> str:
        return path.stem.rsplit("-", 5)[-1] if "-" in path.stem else path.stem

    @staticmethod
    def _metadata(path: Path) -> dict:
        try:
            with path.open("rb") as handle:
                for line in handle:
                    if not line.endswith(b"\n"):
                        break
                    for record in decode_records(line):
                        if record.get("type") == "session_meta":
                            return record.get("payload") or {}
        except OSError:
            pass
        return {}
