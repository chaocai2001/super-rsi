from __future__ import annotations

import json
import os
import shutil
import sqlite3
from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .base import MAX_MESSAGE_CHARS, MAX_TOOL_CHARS, LogReadError, Transcript, Turn, clip, is_worker_prompt, strip_context_wrappers
from ..invocations import tool_runs_auto
from ..util import content_hash

DB_KEY_PREFIX = "sqlite://"


@dataclass(frozen=True)
class OpenCodeLog:
    key: str
    session_id: str
    cwd: str
    updated: int


@dataclass
class OpenCodeTranscript(Transcript):
    # Keys identify individual turns through in-place edits and storage migrations.
    turn_versions: dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {**super().as_dict(), "opencode_turn_versions": self.turn_versions}


class OpenCodeAdapter:
    name = "opencode"

    def __init__(self, data_dir: Path | None = None):
        data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
        self.data_dir = (data_dir or data_home / "opencode").resolve()
        self.db_path = self.data_dir / "opencode.db"
        self.storage_dir = self.data_dir / "storage"
        self._last_parse = {}

    @staticmethod
    def stored_worker_prompt(prompt: str) -> bool:
        return is_worker_prompt(_task_prompt_text(prompt))

    def session_context(self, session_id: str) -> tuple[str | None, bool | None] | None:
        if self.db_path.is_file():
            with _read_db(self.db_path) as conn:
                session = _db_sessions(conn, session_id).get(session_id)
                if session:
                    return session["directory"], _db_worker_status(conn, session_id)
        for path in (self.storage_dir / "session").glob(f"*/{session_id}.json"):
            data = _load_json(path)
            if data and data.get("id", path.stem) == session_id:
                return data.get("directory"), _json_worker_status(self.storage_dir, data, path.stem)
        return None

    def find_log_files(
        self, workspace: Path | None = None, session_id: str | None = None,
    ) -> list[OpenCodeLog]:
        expected = str(workspace.resolve()) if workspace else None
        db_logs, db_sessions = _find_db_logs(self.db_path, expected, session_id)
        return [*db_logs, *_find_json_logs(self.storage_dir, db_sessions, expected, session_id)]

    def parse_file(self, log: OpenCodeLog | str, offset: int = 0) -> tuple[Transcript | None, int]:
        key = log.key if isinstance(log, OpenCodeLog) else str(log)
        last_offset, previous = self._last_parse.get(key, (0, {}))
        # A standalone timestamp cursor lacks per-turn versions after restart.
        # Ingestion has stored versions; direct callers can still recover native
        # messages/parts modified after their timestamp.
        since = offset if offset and offset != last_offset else 0
        transcript, updated = self._snapshot(key, since)
        if transcript is None:
            return None, offset
        versions = transcript.turn_versions.copy()
        result, end = _changed_turns(transcript, updated, offset, previous if offset == last_offset else {})
        if not since:
            self._last_parse[key] = (end, versions)
        return result, end

    @staticmethod
    def _snapshot(key: str, since: int = 0) -> tuple[OpenCodeTranscript | None, int]:
        if key.startswith(DB_KEY_PREFIX):
            db_path, session_id = _split_db_key(key)
            return _parse_db_session(db_path, session_id, since)
        return _parse_json_session(Path(key), since)

    def parse_incremental(
        self, log: OpenCodeLog, offset: int, history: list[dict],
    ) -> tuple[OpenCodeTranscript | None, int]:
        transcript, updated = self._snapshot(log.key)
        if transcript is None:
            return None, offset
        versions = {}
        legacy_turns = []
        for event in history:
            payload = event["payload"]
            if "opencode_turn_versions" in payload:
                versions.update(payload["opencode_turn_versions"])
            else:
                # Before per-turn checkpoints each event contained the entire session.
                legacy_turns = payload["turns"]
        legacy = None
        if legacy_turns and not versions:
            legacy = Counter((turn["role"], turn["text"]) for turn in legacy_turns)
        migrated = bool(history and history[-1]["source_file"] != log.key)
        return _changed_turns(transcript, updated, offset, versions, legacy, migrated)

    def session_history(self, store, key: str, session_id: str) -> list[dict]:
        data_dir = _source_data_dir(key)
        return [
            event for event in store.transcripts_for_session(self.name, session_id)
            if event["source_file"] == key or _source_data_dir(event["source_file"]) == data_dir
        ]

    def _same_data_dir(self, key: str) -> bool:
        return _source_data_dir(key) == self.data_dir.resolve()

    def review_command(self, prompt: str) -> list[str]:
        executable = (
            os.environ.get("OPENCODE_BIN") or shutil.which("opencode")
            or str(Path.home() / ".opencode" / "bin" / "opencode")
        )
        return [executable, "run", prompt]

    def evaluation_command(self, prompt: str) -> list[str]:
        return [*self.review_command(prompt), "--format", "json"]

    def log_key(self, log: OpenCodeLog) -> str:
        return log.key

    def log_session_id(self, log: OpenCodeLog) -> str:
        return log.session_id

    def log_mtime(self, log: OpenCodeLog | str) -> float:
        if isinstance(log, OpenCodeLog):
            return log.updated / 1000
        key = self._active_key(str(log))
        if key.startswith(DB_KEY_PREFIX):
            db_path, session_id = _split_db_key(key)
            if not db_path.is_file():
                return 0
            with _read_db(db_path) as conn:
                return _db_activities(conn, session_id).get(session_id, 0) / 1000
        path = Path(key)
        return _json_session_activity(path) / 1000 if path.is_file() else 0

    def log_exists(self, key: str) -> bool:
        key = self._active_key(key)
        if key.startswith(DB_KEY_PREFIX):
            db_path, session_id = _split_db_key(key)
            if not db_path.is_file():
                return False
            with _read_db(db_path) as conn:
                return bool(_db_sessions(conn, session_id))
        return Path(key).is_file()

    def worker_session_status(self, log: OpenCodeLog | str) -> bool | None:
        key = self._active_key(log.key if isinstance(log, OpenCodeLog) else str(log))
        if key.startswith(DB_KEY_PREFIX):
            db_path, session_id = _split_db_key(key)
            if not db_path.is_file():
                return None
            with _read_db(db_path) as conn:
                return _db_worker_status(conn, session_id)
        path = Path(key)
        data = _load_json(path)
        if data is None:
            return None
        return _json_worker_status(path.parent.parent.parent, data, path.stem)

    def _active_key(self, key: str) -> str:
        # A pending event may still name JSON after OpenCode migrated the session.
        if key.startswith(DB_KEY_PREFIX) or not self.db_path.is_file() or not self._same_data_dir(key):
            return key
        path = Path(key)
        sid = (_load_json(path) or {}).get("id") or path.stem
        with _read_db(self.db_path) as conn:
            if _db_sessions(conn, sid):
                return _db_key(self.db_path, sid)
        return key


def _changed_turns(
    transcript: OpenCodeTranscript, updated: int, offset: int, previous: dict,
    legacy: Counter | None = None, migrated: bool = False,
) -> tuple[OpenCodeTranscript | None, int]:
    aliases = Counter()
    if migrated:
        # A migrated part can lose its native ID. Match identical contents within
        # the same message and role, preserving the multiplicity of repeated parts.
        for old_key in previous.keys() - transcript.turn_versions.keys():
            message, _, role = json.loads(old_key)
            aliases[(message, role, previous[old_key])] += 1
    changed, versions = [], {}
    for (key, version), turn in zip(transcript.turn_versions.items(), transcript.turns, strict=True):
        if previous.get(key) == version:
            continue
        versions[key] = version
        if legacy is not None and legacy[(turn.role, turn.text)]:
            legacy[(turn.role, turn.text)] -= 1
            continue
        if aliases:
            alias = (json.loads(key)[0], turn.role, version)
            if aliases[alias]:
                aliases[alias] -= 1
                continue
        changed.append(turn)
    if not versions:
        return None, offset
    # Legacy snapshots have no native IDs. Save their mapping once, even if all
    # observed content was already reviewed. An empty checkpoint has no review.
    transcript.turns = changed
    transcript.turn_versions = versions
    return transcript, max(offset + 1, updated)


def _db_key(db_path: Path, session_id: str) -> str:
    return f"{DB_KEY_PREFIX}{db_path}#{session_id}"


def _split_db_key(key: str) -> tuple[Path, str]:
    db_path, _, session_id = key[len(DB_KEY_PREFIX):].rpartition("#")
    return Path(db_path), session_id


def _source_data_dir(key: str) -> Path:
    if key.startswith(DB_KEY_PREFIX):
        return _split_db_key(key)[0].resolve().parent
    # <data>/storage/session/<project>/<session>.json
    return Path(key).resolve().parent.parent.parent.parent


class _OpenCodeConnection(sqlite3.Connection):
    columns: dict[str, set[str]]


@contextmanager
def _read_db(db_path: Path):
    try:
        uri = db_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, factory=_OpenCodeConnection)) as conn:
            conn.execute("BEGIN")
            conn.columns = {}
            for table, column in conn.execute(
                "SELECT m.name, p.name FROM sqlite_master m JOIN pragma_table_info(m.name) p WHERE m.type = 'table' "
                "AND m.name IN ('session', 'session_v2', 'message', 'session_message', 'part', 'session_part')"
            ):
                conn.columns.setdefault(table, set()).add(column)
            yield conn
    except sqlite3.Error as error:
        raise LogReadError(db_path, error) from error


def _db_sessions(conn: _OpenCodeConnection, only_id: str | None = None) -> dict[str, dict]:
    sessions = {}
    for table in ("session", "session_v2"):
        columns = conn.columns.get(table, set())
        if not columns:
            continue
        parent = "parent_id" if "parent_id" in columns else "NULL"
        title = "title" if "title" in columns else "NULL"
        query = f"SELECT id, directory, time_created, {parent}, {title} FROM {table}"
        for session_id, directory, created, parent_id, label in conn.execute(
            query + (" WHERE id = ?" if only_id else ""), (only_id,) if only_id else (),
        ):
            sessions[session_id] = {
                "directory": directory or "",
                "created": created or 0, "parent": parent_id, "title": label,
            }
    return sessions


def _db_activities(conn: _OpenCodeConnection, only_id: str | None = None) -> dict[str, int]:
    activity = {}
    for table, columns in conn.columns.items():
        key = "id" if table in ("session", "session_v2") else "session_id"
        maxima = [f"MAX({name})" for name in ("time_created", "time_updated") if name in columns]
        if not maxima:
            continue
        sql = f"SELECT {key}, {', '.join(maxima)} FROM {table}"
        if only_id:
            sql += f" WHERE {key} = ?"
        for sid, *times in conn.execute(sql + f" GROUP BY {key}", (only_id,) if only_id else ()):
            activity[sid] = max(activity.get(sid, 0), *(int(value or 0) for value in times))
    return activity


def _db_messages(conn: _OpenCodeConnection, session_id: str) -> dict[str, tuple]:
    messages = {}
    if "message" in conn.columns:
        for message_id, created, data in conn.execute(
            "SELECT id, time_created, data FROM message WHERE session_id = ?", (session_id,),
        ):
            messages[message_id] = (created, 0, "", data)
    if "session_message" in conn.columns:
        for message_id, created, sequence, role, data in conn.execute(
            "SELECT id, time_created, seq, type, data FROM session_message WHERE session_id = ?", (session_id,),
        ):
            messages[message_id] = (created, sequence, role, data)
    return messages


def _session_parts(conn: _OpenCodeConnection, table: str, session_id: str) -> dict[str, list[dict]]:
    if table not in conn.columns:
        return {}
    columns = conn.columns[table]
    order = "ordinal" if table == "session_part" else "time_created"
    if "id" in columns:
        order += ", id"
    part_id = "id" if "id" in columns else "NULL"
    call_id = "call_id" if "call_id" in columns else "NULL"
    sql = f"SELECT message_id, {part_id}, {call_id}, data FROM {table} WHERE session_id = ? ORDER BY message_id, {order}"
    parts = {}
    for message_id, native_id, native_call_id, data in conn.execute(sql, (session_id,)):
        try:
            part = json.loads(data)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(part, dict):
            if native_id:
                part.setdefault("id", native_id)
            if native_call_id:
                part.setdefault("callID", native_call_id)
            parts.setdefault(message_id, []).append(part)
    return parts


def _db_entries(conn: _OpenCodeConnection, session_id: str):
    current = _session_parts(conn, "session_part", session_id)
    legacy = _session_parts(conn, "part", session_id)
    rows = sorted(_db_messages(conn, session_id).items(), key=lambda item: (item[1][0], item[1][1], item[0]))
    for message_id, (created, _, message_type, data) in rows:
        try:
            message = json.loads(data)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(message, dict):
            continue
        role = message_type or message.get("role", "")
        if role in {"user", "assistant"}:
            parts, old = current.get(message_id, []), legacy.get(message_id, [])
            yield message_id, created, role, message, parts or old, (old if parts else [])


def _inline_parts(message: dict) -> list[dict]:
    parts = []
    if isinstance(message.get("text"), str) and message["text"].strip():
        parts.append({"type": "text", "text": message["text"]})
    content = message.get("content")
    if isinstance(content, str):
        parts.append({"type": "text", "text": content})
    elif isinstance(content, list):
        parts.extend(part for part in content if isinstance(part, dict))
    return parts


def _part_key(part: dict) -> tuple:
    if part.get("type") == "text":
        return "text", (part.get("text") or "").strip()
    if part.get("type") == "tool":
        call_id = part.get("callID") or part.get("call_id") or part.get("id")
        if call_id:
            return "tool", call_id
        return "tool", part.get("tool") or part.get("name"), json.dumps(
            (part.get("state") or {}).get("input") or {}, sort_keys=True,
        )
    return part.get("type"), json.dumps(part, sort_keys=True)


def _merge_parts(inline: list[dict], external: list[dict]) -> list[dict]:
    copies = {}
    for index, part in enumerate(external):
        copies.setdefault(_part_key(part), []).append(index)
    used = set()
    merged = []
    for part in inline:
        matches = copies.get(_part_key(part), [])
        if matches:
            index = matches.pop(0)
            used.add(index)
            copy = external[index]
            if part.get("type") == "tool":
                external_state = copy.get("state") or {}
                inline_state = part.get("state") or {}
                if not _tool_output(external_state) and _tool_output(inline_state):
                    copy = {**copy, "state": {**external_state, "output": _tool_output(inline_state)}}
            part = copy
        merged.append(part)
    merged.extend(part for index, part in enumerate(external) if index not in used)
    return merged


def _task_prompt_text(text: str) -> str:
    while True:
        text = strip_context_wrappers(text)
        if not text.startswith('"'):
            return text
        try:
            decoded, end = json.JSONDecoder().raw_decode(text)
        except json.JSONDecodeError:
            # OpenCode run can surround a multi-line argument with literal
            # quotes without escaping newlines or the JSON inside the prompt.
            inner = text[1:-1].strip()
            if text.endswith('"') and "\n" in text and is_worker_prompt(inner):
                return inner
            return text
        if not isinstance(decoded, str):
            return text
        trailing = text[end:].strip()
        if trailing and strip_context_wrappers(decoded):
            return text
        text = decoded + ("\n" + trailing if trailing else "")


def _prompt_text(message: dict, external: list[dict]) -> str:
    if message.get("synthetic") or message.get("isMeta"):
        return ""
    return _task_prompt_text("\n".join(
        part.get("text") or ""
        for part in _merge_parts(_inline_parts(message), external)
        if part.get("type") == "text" and not part.get("synthetic") and not part.get("ignored")
    ))


def _tool_output(state: dict) -> str:
    if state.get("error"):
        return str(state["error"])
    if state.get("output"):
        return str(state["output"])
    content = state.get("content")
    return "\n".join(
        item.get("text") or "" for item in (content if isinstance(content, list) else [])
        if isinstance(item, dict) and item.get("type") == "text"
    )


def _parts_run_auto(parts: list[dict]) -> bool:
    return any(
        part.get("type") == "tool" and tool_runs_auto(
            part.get("tool") or part.get("name") or "", (part.get("state") or {}).get("input") or {},
        )
        for part in parts
    )


def _worker_status(session_id, get_session, classify, own_statuses) -> bool | None:
    visited = set()
    target_status = None
    while session_id and session_id not in visited:
        visited.add(session_id)
        session = get_session(session_id)
        if session is None:
            break
        if session.get("title") in ("super-memory digest", "super-memory digest readiness"):
            return True
        if session_id not in own_statuses:
            own_statuses[session_id] = classify(session_id)
        status = own_statuses[session_id]
        if status is True:
            return True
        if len(visited) == 1:
            target_status = status
        session_id = session.get("parent")
    return target_status


def _db_own_status(conn: _OpenCodeConnection, session_id: str) -> bool | None:
    prompt = ""
    for _, _, role, message, parts, legacy in _db_entries(conn, session_id):
        if role == "user" and not prompt:
            prompt = _prompt_text(message, parts)
            if is_worker_prompt(prompt):
                return True
        if role == "assistant" and _parts_run_auto(_inline_parts(message) + parts + legacy):
            return True
    return False if prompt else None


def _db_worker_status(conn: _OpenCodeConnection, session_id: str) -> bool | None:
    return _worker_status(
        session_id, lambda sid: _db_sessions(conn, sid).get(sid),
        lambda sid: _db_own_status(conn, sid), {},
    )


def _find_db_logs(db_path: Path, cwd: str | None, only_id: str | None) -> tuple[list[OpenCodeLog], set[str]]:
    if not db_path.is_file():
        return [], set()
    with _read_db(db_path) as conn:
        sessions = _db_sessions(conn)
        statuses = {}
        activities = _db_activities(conn, only_id)
        logs = []
        for sid, session in sorted(sessions.items(), key=lambda item: item[1]["created"]):
            if (cwd and session["directory"] != cwd) or (only_id and sid != only_id):
                continue
            status = _worker_status(
                sid, sessions.get, lambda target: _db_own_status(conn, target), statuses,
            )
            if status is False:
                logs.append(OpenCodeLog(_db_key(db_path, sid), sid, session["directory"], activities.get(sid, 0)))
        return logs, set(sessions)


def _parse_db_session(
    db_path: Path, session_id: str, since: int = 0,
) -> tuple[OpenCodeTranscript | None, int]:
    with _read_db(db_path) as conn:
        sessions = _db_sessions(conn, session_id)
        if session_id not in sessions:
            return None, 0
        session = sessions[session_id]
        updated = _db_activities(conn, session_id).get(session_id, 0)
        turns, versions = [], {}
        runs_auto = False
        changed_ids = _db_changed_messages(conn, session_id, since) if since else None
        for message_id, created, role, message, native, legacy in _db_entries(conn, session_id):
            if changed_ids is not None and message_id not in changed_ids:
                continue
            timestamp = _iso((message.get("time") or {}).get("created") or created)
            parts = _merge_parts(_inline_parts(message), native)
            runs_auto = runs_auto or (role == "assistant" and _parts_run_auto(parts + legacy))
            _append_parts(turns, versions, message_id, message, role, timestamp, parts)
    if not turns:
        return None, updated
    return OpenCodeTranscript(
        source="opencode", session_id=session_id, cwd=session["directory"],
        started_at=_iso(session["created"]), source_file=_db_key(db_path, session_id), turns=turns,
        runs_auto=runs_auto, turn_versions=versions,
    ), updated


def _db_changed_messages(conn: _OpenCodeConnection, sid: str, since: int) -> set[str]:
    ids = set()
    for table in ("message", "session_message", "part", "session_part"):
        columns = conn.columns.get(table, set())
        times = [name for name in ("time_created", "time_updated") if name in columns]
        if times:
            key = "message_id" if table in ("part", "session_part") else "id"
            changed = " OR ".join(f"{name} > ?" for name in times)
            rows = conn.execute(f"SELECT {key} FROM {table} WHERE session_id = ? AND ({changed})",
                                (sid, *[since] * len(times)))
            ids.update(row[0] for row in rows)
    return ids


def _load_json(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _json_activity(path: Path, data: dict) -> int:
    timestamps = data.get("time") or {}
    try:
        modified = path.stat().st_mtime_ns // 1_000_000
    except OSError:
        modified = 0
    return max(int(timestamps.get("created") or 0), int(timestamps.get("updated") or 0), modified)


def _json_sessions(storage_dir: Path) -> dict[str, dict]:
    sessions = {}
    for path in (storage_dir / "session").glob("*/*.json"):
        data = _load_json(path)
        if data is None:
            continue
        session_id = data.get("id") or path.stem
        sessions[session_id] = {
            "path": path, "parent": data.get("parentID"), "title": data.get("title"),
            "directory": data.get("directory") or "", "created": (data.get("time") or {}).get("created") or 0,
        }
    return sessions


def _json_messages(storage_dir: Path, session_id: str, since: int = 0) -> list[tuple[dict, list[dict]]]:
    messages = []
    for path in (storage_dir / "message" / session_id).glob("*.json"):
        message = _load_json(path)
        if message is None:
            continue
        message_id = message.setdefault("id", path.stem)
        changed = not since or _json_activity(path, message) > since
        parts = []
        for part_path in sorted((storage_dir / "part" / message_id).glob("*.json")):
            part = _load_json(part_path)
            if part is not None:
                part.setdefault("id", part_path.stem)
                parts.append(part)
                if since and _json_activity(part_path, part) > since:
                    changed = True
        if changed:
            messages.append((message, parts))
    messages.sort(key=lambda item: ((item[0].get("time") or {}).get("created") or 0, item[0].get("id") or ""))
    return messages


def _json_own_status(storage_dir: Path, session_id: str) -> bool | None:
    prompt = ""
    for message, parts in _json_messages(storage_dir, session_id):
        if message.get("role") == "user" and not prompt:
            prompt = _prompt_text(message, parts)
            if is_worker_prompt(prompt):
                return True
        if message.get("role") == "assistant" and _parts_run_auto(_inline_parts(message) + parts):
            return True
    return False if prompt else None


def _json_worker_status(storage_dir: Path, data: dict, stem: str) -> bool | None:
    session_id = data.get("id") or stem

    def get_session(sid):
        if sid == session_id:
            return {"parent": data.get("parentID"), "title": data.get("title")}
        if not isinstance(sid, str) or Path(sid).name != sid:
            return None
        for directory in (storage_dir / "session").glob("*"):
            path = directory / f"{sid}.json"
            if path.is_file() and (parent := _load_json(path)) is not None:
                return {"parent": parent.get("parentID"), "title": parent.get("title")}
        return None

    return _worker_status(session_id, get_session, lambda sid: _json_own_status(storage_dir, sid), {})


def _find_json_logs(storage_dir: Path, db_sessions: set[str], cwd: str | None, only_id: str | None) -> list[OpenCodeLog]:
    sessions = _json_sessions(storage_dir)
    statuses = {}
    logs = []
    for sid, session in sorted(sessions.items(), key=lambda item: item[1]["created"]):
        if sid in db_sessions or (cwd and session["directory"] != cwd) or (only_id and sid != only_id):
            continue
        status = _worker_status(sid, sessions.get, lambda target: _json_own_status(storage_dir, target), statuses)
        if status is False:
            logs.append(OpenCodeLog(str(session["path"]), sid, session["directory"], _json_session_activity(session["path"])))
    return logs


def _json_session_activity(session_path: Path) -> int:
    metadata = _load_json(session_path)
    if metadata is None:
        return 0
    updated = _json_activity(session_path, metadata)
    storage_dir = session_path.parent.parent.parent
    session_id = metadata.get("id") or session_path.stem
    for path in (storage_dir / "message" / session_id).glob("*.json"):
        message = _load_json(path)
        if message is None:
            continue
        updated = max(updated, _json_activity(path, message))
        message_id = message.get("id") or path.stem
        for part_path in (storage_dir / "part" / message_id).glob("*.json"):
            part = _load_json(part_path)
            if part is not None:
                updated = max(updated, _json_activity(part_path, part))
    return updated


def _parse_json_session(session_path: Path, since: int = 0) -> tuple[OpenCodeTranscript | None, int]:
    metadata = _load_json(session_path)
    if metadata is None:
        return None, 0
    updated = _json_session_activity(session_path)
    storage_dir = session_path.parent.parent.parent
    session_id = metadata.get("id") or session_path.stem
    turns, versions = [], {}
    runs_auto = False
    for message, external in _json_messages(storage_dir, session_id, since):
        role = message.get("role", "")
        if role not in {"user", "assistant"}:
            continue
        parts = _merge_parts(_inline_parts(message), external)
        runs_auto = runs_auto or (role == "assistant" and _parts_run_auto(parts))
        timestamp = _iso((message.get("time") or {}).get("created"))
        _append_parts(turns, versions, message["id"], message, role, timestamp, parts)
    if not turns:
        return None, updated
    return OpenCodeTranscript(
        source="opencode", session_id=session_id, cwd=metadata.get("directory") or "",
        started_at=_iso((metadata.get("time") or {}).get("created")), source_file=str(session_path),
        turns=turns, runs_auto=runs_auto, turn_versions=versions,
    ), updated


def _append_parts(
    turns: list[Turn], versions: dict, message_id: str, message: dict,
    role: str, timestamp: str, parts: list[dict],
) -> None:
    def append(part_key: str | int, turn: Turn) -> None:
        key = json.dumps([message_id, part_key, turn.role], separators=(",", ":"))
        versions[key] = content_hash([turn.text, turn.timestamp])
        turns.append(turn)

    for index, part in enumerate(parts):
        part_type = part.get("type")
        # Some current SQLite parts and inline text expose only an ordinal.
        part_key = part.get("id") or part.get("callID") or part.get("call_id") or index
        if part_type == "text":
            if role == "user" and (
                message.get("synthetic") or message.get("isMeta") or part.get("synthetic") or part.get("ignored")
            ):
                continue
            text = part.get("text") or ""
            if role == "user":
                text = _task_prompt_text(text)
            if text.strip():
                append(part_key, Turn(role, clip(text, MAX_MESSAGE_CHARS), timestamp))
        elif part_type == "tool":
            state = part.get("state") or {}
            name = part.get("tool") or part.get("name") or "?"
            arguments = json.dumps(state.get("input") or {}, ensure_ascii=False)
            append(part_key, Turn("tool", f"{name}: {clip(arguments, MAX_TOOL_CHARS)}", timestamp))
            output = _tool_output(state)
            if output.strip():
                ended = (state.get("time") or {}).get("end")
                append(part_key, Turn("tool_output", clip(output, MAX_TOOL_CHARS), _iso(ended) or timestamp))


def _iso(value: int | float | None) -> str:
    if not value:
        return ""
    instant = datetime.fromtimestamp(value / 1000, timezone.utc)
    return instant.isoformat(timespec="milliseconds").replace("+00:00", "Z")
