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
    first_user_prompt,
    is_worker_prompt,
    read_complete_chunk,
)

TEXT_TYPES = frozenset({"input_text", "output_text", "text"})


class CodexAdapter:
    name = "codex"

    def __init__(self, sessions_dir: Path | None = None):
        self.sessions_dir = sessions_dir or Path.home() / ".codex" / "sessions"

    def find_log_files(
        self, workspace: Path | None = None, session_id: str | None = None,
    ) -> list[Path]:
        if not self.sessions_dir.is_dir():
            return []
        expected = str(workspace.resolve()) if workspace else None
        files = []
        for path in sorted(self.sessions_dir.rglob("*.jsonl")):
            metadata = self._metadata(path)
            if expected and metadata.get("cwd") != expected:
                continue
            if session_id and metadata.get("id") != session_id:
                continue
            if is_worker_prompt(first_user_prompt(path, self._user_text)):
                continue
            files.append(path)
        return files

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
        for record in decode_records(chunk):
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
                if not text.strip() or self._is_wrapper(text):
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

    @staticmethod
    def _user_text(record: dict) -> str:
        payload = record.get("payload") or {}
        if (
            record.get("type") != "response_item" or not isinstance(payload, dict)
            or payload.get("type") != "message" or payload.get("role") != "user"
        ):
            return ""
        text = content_text(payload.get("content"), TEXT_TYPES)
        return "" if CodexAdapter._is_wrapper(text) else text

    @staticmethod
    def _session_id(path: Path) -> str:
        return path.stem.rsplit("-", 5)[-1] if "-" in path.stem else path.stem

    @staticmethod
    def _metadata(path: Path) -> dict:
        try:
            with path.open("rb") as handle:
                chunk = handle.read(65536)
        except OSError:
            return {}
        for record in decode_records(chunk):
            if record.get("type") == "session_meta":
                return record.get("payload") or {}
        return {}

    @staticmethod
    def _is_wrapper(text: str) -> bool:
        head = text.lstrip()[:120]
        return head.startswith(("<environment_context", "<app-context", "<user_instructions"))
