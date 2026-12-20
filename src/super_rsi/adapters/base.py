from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from ..invocations import tool_runs_auto

WORKER_PROMPT_PREFIX = "super-rsi review"
LEGACY_MEMORY_WORKER_PREFIX = "你是 super-memory 记忆系统的无人值守消化 worker"
MEMORY_WORKER_PROMPT_PREFIXES = ("super-memory digest", LEGACY_MEMORY_WORKER_PREFIX)
WORKER_PROMPT_PREFIXES = (WORKER_PROMPT_PREFIX, "super-rsi learning", *MEMORY_WORKER_PROMPT_PREFIXES)
MAX_MESSAGE_CHARS = 4000
MAX_TOOL_CHARS = 1200
CONTEXT_WRAPPER = re.compile(
    r"^(?:# AGENTS\.md instructions(?: for [^\n]+)?\r?\n\s*<INSTRUCTIONS>.*?</INSTRUCTIONS>"
    r"|<(?P<tag>environment_context|app-context|user_instructions)(?:\s[^>]*|)>.*?</(?P=tag)>)",
    re.DOTALL,
)
CONTEXT_WRAPPER_START = re.compile(
    r"^(?:# AGENTS\.md instructions(?: for [^\n]+)?\r?\n\s*<INSTRUCTIONS>"
    r"|<(?:environment_context|app-context|user_instructions)(?:\s|>))",
)


@dataclass
class Turn:
    role: str
    text: str
    timestamp: str = ""


@dataclass
class Transcript:
    source: str
    session_id: str
    cwd: str
    started_at: str
    source_file: str
    turns: list[Turn] = field(default_factory=list)
    runs_auto: bool = False

    def as_dict(self) -> dict:
        return {
            "source": self.source,
            "session_id": self.session_id,
            "cwd": self.cwd,
            "started_at": self.started_at,
            "source_file": self.source_file,
            "turns": [
                {"role": turn.role, "text": turn.text, "timestamp": turn.timestamp}
                for turn in self.turns
            ],
            "runs_auto": self.runs_auto,
        }


def clip(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit] + f"…[+{len(text) - limit} chars]"


class TruncatedLogError(ValueError):
    """A saved byte offset no longer fits the source log."""


class LogReadError(ValueError):
    def __init__(self, path: Path, error: Exception):
        super().__init__(f"cannot read log {path}: {error}")
        self.path = path

    def as_dict(self) -> dict:
        return {"stage": "sync", "source_file": str(self.path), "error": str(self)}


def read_complete_chunk(path: Path, offset: int) -> tuple[bytes, int]:
    size = path.stat().st_size
    if offset > size:
        raise TruncatedLogError(f"cursor {offset} exceeds truncated file size {size}: {path}")
    if offset == size:
        return b"", offset
    with path.open("rb") as handle:
        handle.seek(offset)
        chunk = handle.read()
    if not chunk.endswith(b"\n"):
        last_newline = chunk.rfind(b"\n")
        if last_newline < 0:
            return b"", offset
        chunk = chunk[:last_newline + 1]
    return chunk, offset + len(chunk)


def decode_records(chunk: bytes):
    for raw in chunk.decode("utf-8", errors="replace").split("\n"):
        if not raw.strip():
            continue
        try:
            record = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            yield record


def content_text(content, text_types: frozenset[str] = frozenset({"text"})) -> str:
    if isinstance(content, str):
        return content
    parts = []
    for item in content or []:
        if isinstance(item, dict) and item.get("type") in text_types:
            parts.append(item.get("text", ""))
    return "\n".join(part for part in parts if part)


def first_user_prompt(path: Path, user_text, start: int = 0) -> str:
    """Read only through the first complete, meaningful user message."""
    try:
        with path.open("rb") as handle:
            for ordinal, line in enumerate(handle):
                if ordinal < start:
                    continue
                if not line.endswith(b"\n"):
                    break
                for record in decode_records(line):
                    text = user_text(record)
                    if text and text.strip():
                        return text
    except (OSError, ValueError):
        return ""
    return ""


def file_runs_auto(path: Path, tool_calls) -> bool:
    try:
        with path.open("rb") as handle:
            for line in handle:
                if not line.endswith(b"\n"):
                    break
                for record in decode_records(line):
                    if any(tool_runs_auto(name, arguments) for name, arguments in tool_calls(record)):
                        return True
    except (OSError, ValueError):
        pass
    return False


def transcript_runs_auto(transcript: Transcript) -> bool:
    return transcript.runs_auto or any(
        tool_runs_auto(name, arguments)
        for turn in transcript.turns if turn.role == "tool"
        for name, separator, arguments in [turn.text.partition(": ")] if separator
    )


def is_worker_prompt(text: str) -> bool:
    text = text.strip()
    return any(
        text == prefix or (text.startswith(prefix) and (
            text[len(prefix):len(prefix) + 1].isspace()
            or (prefix == LEGACY_MEMORY_WORKER_PREFIX and text[len(prefix):len(prefix) + 1] in {"。", ".", "：", ":"})
        ))
        for prefix in WORKER_PROMPT_PREFIXES
    )


def is_memory_worker_prompt(text: str) -> bool:
    return is_worker_prompt(text) and text.strip().startswith(MEMORY_WORKER_PROMPT_PREFIXES)


def strip_context_wrappers(text: str) -> str:
    text = text.strip()
    while match := CONTEXT_WRAPPER.match(text):
        text = text[match.end():].strip()
    # Old stored messages can end inside a wrapper after transcript clipping.
    return "" if CONTEXT_WRAPPER_START.match(text) else text


def transcript_prompt(transcript: Transcript) -> str:
    return next((
        prompt for turn in transcript.turns
        if turn.role == "user" and (prompt := strip_context_wrappers(turn.text))
    ), "")


def render_transcript(transcript: Transcript, max_chars: int = 24000) -> str:
    lines = [
        f"# Source: {transcript.source}",
        f"# Session: {transcript.session_id}",
        f"# Workspace: {transcript.cwd}",
        "",
    ]
    labels = {"user": "USER", "assistant": "ASSISTANT", "tool": "TOOL CALL", "tool_output": "TOOL OUT"}
    for index, turn in enumerate(transcript.turns, start=1):
        label = labels.get(turn.role, turn.role.upper())
        lines.append(f"[turn {index}, {turn.timestamp or 'time unknown'}] {label}: {turn.text}")
    body = "\n\n".join(lines)
    if len(body) <= max_chars:
        return body
    half = max_chars // 2
    return body[:half] + "\n\n…[middle omitted]…\n\n" + body[-half:]
