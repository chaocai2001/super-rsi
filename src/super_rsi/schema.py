from __future__ import annotations

from typing import Any

EXTERNAL_SOURCES = frozenset({"tool", "test", "user"})
OUTCOME_SOURCES = EXTERNAL_SOURCES | {"self_assessment", "unknown"}
OUTCOMES = frozenset({"success", "failure", "partial", "unknown"})
LESSON_STATUSES = frozenset({"provisional", "stable", "archived"})
APPLICATION_RESULTS = frozenset({"helped", "harmed", "no_effect", "unknown"})


class ValidationError(ValueError):
    pass


class EvidenceError(ValueError):
    pass


def require_fields(record: dict[str, Any], fields: tuple[str, ...]) -> None:
    missing = [field for field in fields if record.get(field) in (None, "", [])]
    if missing:
        raise ValidationError(f"missing required fields: {', '.join(missing)}")


def require_enum(value: str, allowed: frozenset[str], field: str) -> None:
    if value not in allowed:
        raise ValidationError(f"{field} must be one of {sorted(allowed)}, got {value!r}")


def validate_observation(record: dict[str, Any]) -> None:
    require_fields(record, ("source", "summary"))
    require_enum(record["source"], OUTCOME_SOURCES, "source")


def validate_episode(record: dict[str, Any]) -> None:
    require_fields(record, ("episode_id", "task_id", "session_id", "outcome"))
    require_enum(record["outcome"], OUTCOMES, "outcome")
    if record.get("surprise") and not record.get("causal_hypothesis"):
        raise ValidationError("a surprising episode requires causal_hypothesis")


def validate_lesson(record: dict[str, Any]) -> None:
    require_fields(record, ("lesson_id", "statement", "scope", "status", "created_at"))
    require_enum(record["status"], LESSON_STATUSES, "status")
    if not isinstance(record["scope"], dict) or not record["scope"].get("when"):
        raise ValidationError("scope must be an object with a non-empty 'when' field")


def validate_revision(record: dict[str, Any]) -> None:
    require_fields(record, ("revision_id", "skill_name", "content", "lesson_ids", "created_at"))
    if not record["lesson_ids"]:
        raise ValidationError("a skill revision must cite at least one lesson")
