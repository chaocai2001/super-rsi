from __future__ import annotations

from typing import Any

EXTERNAL_SOURCES = frozenset({"tool", "test", "user"})
OUTCOME_SOURCES = EXTERNAL_SOURCES | {"self_assessment", "unknown"}
LESSON_STATUSES = frozenset({"provisional", "stable", "quarantined", "archived"})
APPLICATION_RESULTS = frozenset({"helped", "harmed", "no_effect", "unknown"})


class ValidationError(ValueError):
    pass


class EvidenceError(ValueError):
    pass


def compare_evaluation_cases(cases: list[dict]) -> str:
    """Compare only holdouts for which both workers produced a test result."""
    comparable = 0
    gain = 0
    for case in cases:
        baseline = case["baseline"]["status"]
        candidate = case["candidate"]["status"]
        if baseline in {"passed", "failed"} and candidate in {"passed", "failed"}:
            comparable += 1
            gain += (candidate == "passed") - (baseline == "passed")
    if not comparable:
        return "UNVERIFIABLE"
    if gain > 0:
        return "IMPROVED"
    if gain < 0:
        return "REGRESSION"
    return "NO_CHANGE"


def require_fields(record: dict[str, Any], fields: tuple[str, ...]) -> None:
    missing = [field for field in fields if record.get(field) in (None, "", [])]
    if missing:
        raise ValidationError(f"missing required fields: {', '.join(missing)}")


def require_enum(value: str, allowed: frozenset[str], field: str) -> None:
    if not isinstance(value, str) or value not in allowed:
        raise ValidationError(f"{field} must be one of {sorted(allowed)}, got {value!r}")


def validate_usage_outcome(record: dict[str, Any], required: bool = True) -> None:
    if required:
        require_fields(record, ("outcome_source", "observation_summary"))
    require_enum(record.get("outcome_source", "unknown"), OUTCOME_SOURCES, "outcome_source")
    summary = record.get("observation_summary", "")
    if not isinstance(summary, str) or (required and not summary.strip()):
        raise ValidationError("observation_summary must be a non-empty string")
    if record.get("outcome_source", "unknown") in EXTERNAL_SOURCES and not summary.strip():
        raise ValidationError("external support requires observation_summary")


def validate_lesson(record: dict[str, Any]) -> None:
    require_fields(record, ("lesson_id", "statement", "scope", "status", "created_at"))
    require_enum(record["status"], LESSON_STATUSES, "status")
    if not isinstance(record["statement"], str) or not record["statement"].strip():
        raise ValidationError("statement must be a non-empty string")
    if (
        not isinstance(record["scope"], dict)
        or not isinstance(record["scope"].get("when"), str)
        or not record["scope"]["when"].strip()
    ):
        raise ValidationError("scope must be an object with a non-empty 'when' field")
    if "not_when" in record["scope"] and not isinstance(record["scope"]["not_when"], str):
        raise ValidationError("scope.not_when must be a string")


def validate_revision(record: dict[str, Any]) -> None:
    require_fields(record, ("revision_id", "skill_name", "content", "lesson_ids", "created_at"))
    if not record["lesson_ids"]:
        raise ValidationError("a skill revision must cite at least one lesson")
