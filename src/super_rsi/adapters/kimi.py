from __future__ import annotations

import json
import os
import shutil
from datetime import datetime, timezone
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


class KimiAdapter:
    name = "kimi"

    def __init__(self, home: Path | None = None):
        self.home = home or Path(os.environ.get("KIMI_CODE_HOME") or Path.home() / ".kimi-code")

    def session_context(self, session_id: str) -> tuple[str | None, bool | None] | None:
        for path in (self.home / "sessions").glob(f"*/{session_id}/agents/main/wire.jsonl"):
            state = self._state(path)
            if state.get("id") == session_id:
                return state.get("cwd"), self.worker_session_status(path, state)
        return None

    def find_log_files(
        self, workspace: Path | None = None, session_id: str | None = None,
    ) -> list[Path]:
        sessions = self.home / "sessions"
        if not sessions.is_dir():
            return []
        expected = str(workspace.resolve()) if workspace else None
        files = []
        for path in sorted(sessions.glob("*/*/agents/main/wire.jsonl")):
            state = self._state(path)
            if expected and state.get("cwd") != expected:
                continue
            if session_id and state.get("id") != session_id:
                continue
            if self.worker_session_status(path, state) is not False:
                continue
            files.append(path)
        return files

    def parse_file(self, path: Path, offset: int = 0) -> tuple[Transcript | None, int]:
        chunk, end_offset = read_complete_chunk(path, offset)
        if not chunk:
            return None, offset
        state = self._state(path)
        session_dir = path.parent.parent.parent
        transcript = Transcript(
            source=self.name,
            session_id=state.get("id") or session_dir.name,
            cwd=state.get("cwd") or "",
            started_at=self._iso(state.get("createdAt")),
            source_file=str(path),
        )
        for record in decode_records(chunk):
            if any(tool_runs_auto(name, arguments) for name, arguments in self._tool_calls(record)):
                transcript.runs_auto = True
            timestamp = self._iso(record.get("time"))
            event_type = record.get("type")
            if event_type == "agent.message.appended":
                envelope = record.get("message") or {}
                self._append_message(
                    transcript,
                    envelope.get("message") or {},
                    (envelope.get("meta") or {}).get("origin") or {},
                    timestamp,
                )
            elif event_type == "context.append_message":
                message = record.get("message") or {}
                self._append_message(transcript, message, message.get("origin") or {}, timestamp)
            elif event_type == "context.append_loop_event":
                event = record.get("event") or {}
                self._append_loop_event(transcript, event, timestamp)
        if not transcript.turns:
            return None, end_offset
        return transcript, end_offset

    def review_command(self, prompt: str) -> list[str]:
        executable = os.environ.get("KIMI_BIN") or shutil.which("kimi") or str(self.home / "bin" / "kimi")
        return [executable, "-p", prompt]

    def evaluation_command(self, prompt: str) -> list[str]:
        return [*self.review_command(prompt), "--output-format", "stream-json"]

    @staticmethod
    def _session_dir(path: Path) -> Path:
        return path.parent.parent.parent

    def _state(self, path: Path) -> dict:
        try:
            return json.loads((self._session_dir(path) / "state.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    def worker_session_status(self, path: Path, state: dict | None = None) -> bool | None:
        prompt = first_user_prompt(path, self._user_text)
        if is_worker_prompt(prompt) or file_runs_auto(path, self._tool_calls):
            return True
        if prompt:
            return False
        state = self._state(path) if state is None else state
        if any(is_worker_prompt(str(state.get(key) or "")) for key in ("title", "lastPrompt")):
            return True
        return None

    @staticmethod
    def _tool_calls(record: dict):
        event_type = record.get("type")
        if event_type == "context.append_loop_event":
            call = record.get("event") or {}
            if call.get("type") == "tool.call":
                yield call.get("name", ""), call.get("arguments", call.get("argsRaw", call.get("args", "")))
            return
        if event_type == "agent.message.appended":
            message = (record.get("message") or {}).get("message") or {}
        elif event_type == "context.append_message":
            message = record.get("message") or {}
        else:
            return
        if message.get("role") == "assistant":
            for call in message.get("toolCalls") or []:
                if isinstance(call, dict):
                    yield call.get("name", ""), call.get("arguments", call.get("argsRaw", call.get("args", "")))

    @staticmethod
    def _user_text(record: dict) -> str:
        if record.get("type") == "agent.message.appended":
            envelope = record.get("message") or {}
            message = envelope.get("message") or {}
            origin = (envelope.get("meta") or {}).get("origin") or {}
        elif record.get("type") == "context.append_message":
            message = record.get("message") or {}
            origin = message.get("origin") or {}
        else:
            return ""
        if message.get("role") != "user" or origin.get("kind", "user") != "user":
            return ""
        return strip_context_wrappers(content_text(message.get("content")))

    @staticmethod
    def _iso(value) -> str:
        if not value:
            return ""
        if isinstance(value, str):
            return value
        return datetime.fromtimestamp(value / 1000, timezone.utc).isoformat(timespec="milliseconds")

    def _append_message(self, transcript: Transcript, message: dict, origin: dict, timestamp: str) -> None:
        role = message.get("role", "")
        if role not in {"user", "assistant", "tool"}:
            return
        if role == "user" and origin.get("kind", "user") != "user":
            return
        text = content_text(message.get("content"))
        if role == "user":
            text = strip_context_wrappers(text)
        if text.strip():
            transcript.turns.append(Turn(
                "tool_output" if role == "tool" else role,
                clip(text, MAX_TOOL_CHARS if role == "tool" else MAX_MESSAGE_CHARS),
                timestamp,
            ))
        if role == "assistant":
            for call in message.get("toolCalls") or []:
                if isinstance(call, dict):
                    transcript.turns.append(Turn("tool", self._tool_call(call), timestamp))

    def _append_loop_event(self, transcript: Transcript, event: dict, timestamp: str) -> None:
        event_type = event.get("type")
        if event_type == "content.part":
            part = event.get("part") or {}
            text = part.get("text", "") if part.get("type") == "text" else ""
            if text.strip():
                transcript.turns.append(Turn("assistant", clip(text, MAX_MESSAGE_CHARS), timestamp))
        elif event_type == "tool.call":
            transcript.turns.append(Turn("tool", self._tool_call(event), timestamp))
        elif event_type == "tool.result":
            result = event.get("result") or {}
            output = content_text(result.get("output"))
            if output.strip():
                transcript.turns.append(Turn("tool_output", clip(output, MAX_TOOL_CHARS), timestamp))

    @staticmethod
    def _tool_call(call: dict) -> str:
        name = call.get("name", "?")
        arguments = call.get("arguments", call.get("argsRaw", call.get("args", "")))
        if not isinstance(arguments, str):
            arguments = json.dumps(arguments, ensure_ascii=False)
        return f"{name}: {clip(arguments, MAX_TOOL_CHARS)}"
