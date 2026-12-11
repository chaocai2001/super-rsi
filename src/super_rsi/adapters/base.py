from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

WORKER_PROMPT_PREFIX = "super-rsi review"
MAX_MESSAGE_CHARS = 4000
MAX_TOOL_CHARS = 1200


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
        }


def clip(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit] + f"…[+{len(text) - limit} chars]"


def read_complete_chunk(path: Path, offset: int) -> tuple[bytes, int]:
    size = path.stat().st_size
    if offset > size:
        raise ValueError(f"cursor {offset} exceeds truncated file size {size}: {path}")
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
    for raw in chunk.decode("utf-8", errors="replace").splitlines():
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


def first_user_prompt(path: Path, user_text) -> str:
    """Read only through the first complete, meaningful user message."""
    try:
        with path.open("rb") as handle:
            for line in handle:
                if not line.endswith(b"\n"):
                    break
                for record in decode_records(line):
                    text = user_text(record)
                    if text and text.strip():
                        return text
    except (OSError, ValueError):
        return ""
    return ""


def is_worker_prompt(text: str) -> bool:
    return text.strip().startswith(WORKER_PROMPT_PREFIX)


def render_transcript(transcript: Transcript, max_chars: int = 24000) -> str:
    lines = [
        f"# Source: {transcript.source}",
        f"# Session: {transcript.session_id}",
        f"# Workspace: {transcript.cwd}",
        "",
    ]
    labels = {"user": "USER", "assistant": "ASSISTANT", "tool": "TOOL CALL", "tool_output": "TOOL OUT"}
    for turn in transcript.turns:
        lines.append(f"{labels.get(turn.role, turn.role.upper())}: {turn.text}")
    body = "\n\n".join(lines)
    if len(body) <= max_chars:
        return body
    half = max_chars // 2
    return body[:half] + "\n\n…[middle omitted]…\n\n" + body[-half:]
