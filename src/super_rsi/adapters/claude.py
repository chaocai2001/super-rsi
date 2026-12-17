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


class ClaudeAdapter:
    name = "claude"

    def __init__(self, home: Path | None = None):
        self.home = home or Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        self.projects_dir = self.home / "projects"

    def session_context(self, session_id: str) -> tuple[str | None, bool | None] | None:
        for path in self.projects_dir.glob(f"*/{session_id}.jsonl"):
            return self._metadata(path).get("cwd"), self.worker_session_status(path)
        return None

    def find_log_files(
        self, workspace: Path | None = None, session_id: str | None = None,
    ) -> list[Path]:
        if not self.projects_dir.is_dir():
            return []
        expected = str(workspace.resolve()) if workspace else None
        files = []
        for path in sorted(self.projects_dir.glob("*/*.jsonl")):
            metadata = self._metadata(path)
            if expected and metadata.get("cwd") != expected:
                continue
            if session_id and path.stem != session_id:
                continue
            if self.worker_session_status(path) is not False:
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
            session_id=path.stem,
            cwd=metadata.get("cwd") or "",
            started_at=metadata.get("timestamp") or "",
            source_file=str(path),
        )
        for record in decode_records(chunk):
            if record.get("isSidechain"):
                continue
            if any(tool_runs_auto(name, arguments) for name, arguments in self._tool_calls(record)):
                transcript.runs_auto = True
            record_type = record.get("type")
            if record_type not in {"user", "assistant"}:
                continue
            message = record.get("message") or {}
            if message.get("role") != record_type:
                continue
            timestamp = record.get("timestamp", "")
            content = message.get("content")
            if record_type == "assistant":
                self._append_assistant(transcript, content, timestamp)
            else:
                self._append_user(transcript, record, content, timestamp)
        if not transcript.turns:
            return None, end_offset
        return transcript, end_offset

    def review_command(self, prompt: str) -> list[str]:
        executable = os.environ.get("CLAUDE_BIN") or shutil.which("claude") or "claude"
        return [executable, "-p", prompt]

    def evaluation_command(self, prompt: str) -> list[str]:
        return [*self.review_command(prompt), "--output-format", "json"]

    def worker_session_status(self, path: Path) -> bool | None:
        prompt = first_user_prompt(path, self._user_text)
        if is_worker_prompt(prompt) or file_runs_auto(path, self._tool_calls):
            return True
        return False if prompt else None

    @staticmethod
    def _user_text(record: dict) -> str:
        if record.get("isSidechain") or record.get("isMeta"):
            return ""
        if (record.get("origin") or {}).get("kind") not in (None, "human"):
            return ""
        if record.get("type") == "queue-operation":
            content = record.get("content") or ""
            return strip_context_wrappers(content) if isinstance(content, str) else ""
        if record.get("type") != "user":
            return ""
        message = record.get("message") or {}
        if message.get("role") != "user":
            return ""
        return strip_context_wrappers(content_text(message.get("content")))

    @staticmethod
    def _tool_calls(record: dict):
        if record.get("type") != "assistant" or record.get("isSidechain"):
            return
        message = record.get("message") or {}
        if message.get("role") != "assistant":
            return
        content = message.get("content")
        if not isinstance(content, list):
            return
        for part in content:
            if isinstance(part, dict) and part.get("type") == "tool_use":
                yield part.get("name", ""), part.get("input") or {}

    @staticmethod
    def _metadata(path: Path) -> dict:
        metadata = {}
        try:
            with path.open("rb") as handle:
                for line in handle:
                    if not line.endswith(b"\n"):
                        break
                    for record in decode_records(line):
                        if record.get("isSidechain"):
                            continue
                        for field in ("cwd", "timestamp"):
                            if record.get(field):
                                metadata.setdefault(field, record[field])
                        if metadata.get("cwd") and metadata.get("timestamp"):
                            return metadata
        except OSError:
            pass
        return metadata

    @staticmethod
    def _append_assistant(transcript: Transcript, content, timestamp: str) -> None:
        text = content_text(content)
        if text.strip():
            transcript.turns.append(Turn("assistant", clip(text, MAX_MESSAGE_CHARS), timestamp))
        if not isinstance(content, list):
            return
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "tool_use":
                continue
            arguments = json.dumps(part.get("input") or {}, ensure_ascii=False)
            transcript.turns.append(Turn(
                "tool", f"{part.get('name', '?')}: {clip(arguments, MAX_TOOL_CHARS)}", timestamp,
            ))

    @staticmethod
    def _append_user(transcript: Transcript, record: dict, content, timestamp: str) -> None:
        text = strip_context_wrappers(content_text(content))
        if (
            text.strip() and not record.get("isMeta")
            and (record.get("origin") or {}).get("kind") in (None, "human")
        ):
            transcript.turns.append(Turn("user", clip(text, MAX_MESSAGE_CHARS), timestamp))
        if not isinstance(content, list):
            return
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "tool_result":
                continue
            output = content_text(part.get("content"))
            if not output and part.get("content") is not None:
                output = str(part.get("content"))
            if output.strip():
                transcript.turns.append(Turn("tool_output", clip(output, MAX_TOOL_CHARS), timestamp))
