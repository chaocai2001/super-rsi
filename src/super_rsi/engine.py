from __future__ import annotations

import re
import time
from datetime import datetime
from functools import wraps
from pathlib import Path
from typing import Any

from .privacy import assert_public_text
from .review import bounded_recalls
from .search import capability_set, expand_query, normalize_queries, retrieval_score
from .schema import (
    APPLICATION_RESULTS,
    EXTERNAL_SOURCES,
    EvidenceError,
    ValidationError,
    require_fields,
    require_enum,
    validate_lesson,
    validate_usage_outcome,
)
from .store import Store
from .util import canonical_json, content_hash, new_id, utc_now


def mutation(method):
    @wraps(method)
    def synchronized(self, *args, **kwargs):
        with self.store.transaction():
            return method(self, *args, **kwargs)
    return synchronized


def lesson_fingerprint(statement: str, scope: dict[str, Any], *, project: str | None = None) -> str:
    normalized = re.sub(r"\s+", " ", statement.strip().lower())
    identity = normalized + canonical_json(scope)
    if project is not None:
        identity = canonical_json({"project": project, "lesson": identity})
    return "lesson_" + content_hash(identity)[:20]


def has_no_effect_streak(usages: list[dict[str, Any]]) -> bool:
    """Require three independent, externally evaluated sessions without helpful results."""
    evaluated = [
        usage for usage in usages
        if usage["outcome_source"] in EXTERNAL_SOURCES
        and usage["result"] in {"helped", "harmed", "no_effect", "unknown"}
        and usage.get("reviewed_at") is not None
    ]
    evaluated.sort(key=lambda usage: (usage["reviewed_at"], usage.get("created_at", ""), usage.get("usage_id", "")))
    latest_by_session = {}
    for usage in evaluated:
        latest_by_session[usage["session_id"]] = usage
    recent = sorted(
        latest_by_session.values(),
        key=lambda usage: (usage["reviewed_at"], usage.get("created_at", ""), usage.get("usage_id", "")),
    )[-3:]
    if len(recent) != 3 or any(usage["result"] != "no_effect" for usage in recent):
        return False
    sessions = {usage["session_id"] for usage in recent}
    return not any(usage["result"] == "helped" and usage["session_id"] in sessions for usage in evaluated)


def calculate_lesson_status(
    lesson: dict[str, Any], usages: list[dict[str, Any]], *, source_created_at: str | None = None,
) -> str:
    """Derive trust from support; stop recall on external harm or repeated no-effect."""
    if lesson["status"] in {"archived", "quarantined"}:
        return lesson["status"]
    supporting_sessions = set()
    prospective_help = False
    for usage in usages:
        if usage["outcome_source"] not in EXTERNAL_SOURCES:
            continue
        if (
            usage["result"] == "observed"
            and lesson.get("privacy_scope", "project") == "project"
            and usage["project"] != lesson.get("project")
        ):
            continue
        if usage["result"] == "harmed" and not usage["resolved"]:
            return "quarantined"
        if usage["result"] in {"observed", "helped"}:
            supporting_sessions.add(usage["session_id"])
        recalled_at = usage.get("recalled_at")
        created_at = lesson["created_at"]
        if source_created_at and (usage.get("review_id") or "").startswith(f"public:{lesson['lesson_id']}:"):
            created_at = source_created_at
        if (
            usage["result"] == "helped"
            and recalled_at is not None
            and usage.get("reviewed_at") is not None
            and created_at <= recalled_at <= usage["reviewed_at"]
        ):
            prospective_help = True
    if has_no_effect_streak(usages):
        return "archived"
    return "stable" if len(supporting_sessions) >= 2 and prospective_help else "provisional"


def _instant(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        instant = datetime.fromisoformat(value)
    except ValueError:
        return None
    return instant if instant.tzinfo is not None else None


EVIDENCE_ROLES = {
    "tool": "tool_output", "test": "tool_output", "user": "user", "self_assessment": "assistant",
}


def _has_observed_evidence(candidate: dict, event: dict) -> bool:
    index = candidate.get("evidence_turn")
    turns = event["payload"].get("turns", [])
    if type(index) is not int or not 1 <= index <= len(turns):
        return False
    turn = turns[index - 1]
    observed = _instant(turn.get("timestamp"))
    collected = _instant(event.get("created_at"))
    return (
        turn["role"] == EVIDENCE_ROLES[candidate["outcome_source"]]
        and bool(turn["text"].strip())
        and observed is not None and collected is not None and observed <= collected
    )


def _prospective_recalls(recalls: list[dict], event: dict, application: dict | None = None) -> list[dict]:
    """Match the time of the evidence in this log, even if review happens much later."""
    collected = _instant(event.get("created_at"))
    if collected is None:
        return []
    turns = event["payload"].get("turns", [])
    if application is not None:
        if "evidence_turn" in application:
            index = application["evidence_turn"]
            if type(index) is not int or not 1 <= index <= len(turns):
                raise EvidenceError("evidence_turn must identify a turn in the transcript")
            turns = [turns[index - 1]]
        role = EVIDENCE_ROLES.get(application["outcome_source"])
        if role:
            turns = [turn for turn in turns if turn["role"] == role]
    times = [_instant(turn.get("timestamp")) for turn in turns]
    valid = [stamp for stamp in times if stamp is not None and stamp <= collected]
    if not valid or (application is not None and len(valid) != len(turns)):
        return []
    # Prompt: any later turn can be cited. Application without a citation: every
    # possible source turn must follow recall so an earlier outcome cannot count.
    cutoff = max(valid) if application is None else min(valid)
    return [
        recall for recall in recalls
        if (stamp := _instant(recall["recalled_at"])) is not None and stamp <= cutoff
    ]


class LearningEngine:
    def __init__(self, root: Path):
        self.store = Store(root)

    def recall(
        self,
        query: str | list[str],
        capabilities: list[str] | None = None,
        limit: int = 3,
        project: str | None = None,
        include_other_projects: bool = False,
        task_id: str | None = None,
        session_id: str = "manual",
        harness: str = "manual",
        *,
        idempotent: bool = False,
    ) -> list[dict[str, Any]]:
        queries = normalize_queries(query)
        expansions = [extra for item in queries if (extra := expand_query(item))]
        available = capability_set(capabilities or [])
        candidates = []
        for lesson in self.store.recall_lessons(project, include_other_projects):
            if not capability_set(lesson.get("required_capabilities", [])).issubset(available):
                continue
            when = lesson["scope"].get("when", "")
            if not isinstance(when, str):
                when = ""
            score = retrieval_score(lesson["statement"], when, queries, expansions)
            if score:
                candidates.append((score, lesson["status"] == "stable", lesson))
        candidates.sort(key=lambda item: (-item[0], not item[1], item[2]["lesson_id"]))
        recalled = [
            {
                "lesson_id": lesson["lesson_id"],
                "statement": lesson["statement"],
                "scope": lesson["scope"],
                "status": lesson["status"],
                "recall_mode": "verified_rule" if lesson["status"] == "stable" else "provisional_hypothesis",
                "match_score": score,
            }
            for score, _, lesson in candidates[:limit]
        ]
        if task_id and recalled:
            with self.store.transaction():
                prior = {}
                if idempotent:
                    for row in self._task_recalls(session_id, harness, project or "default"):
                        if row["task_id"] == task_id:
                            prior.setdefault(row["lesson_id"], row)
                now = utc_now()
                current = []
                for item in recalled:
                    lesson = self.store.get_lesson(item["lesson_id"])
                    if lesson["status"] not in {"provisional", "stable"}:
                        continue
                    item["status"] = lesson["status"]
                    item["recall_mode"] = "verified_rule" if lesson["status"] == "stable" else "provisional_hypothesis"
                    record = prior.get(item["lesson_id"])
                    existing = record is not None
                    if not existing:
                        record = {
                            "usage_id": new_id("usage"), "lesson_id": item["lesson_id"],
                            "task_id": task_id, "session_id": session_id, "harness": harness,
                            "project": project or "default", "result": "recalled",
                            "query": query if isinstance(query, str) else "\n".join(queries),
                            "recalled_at": now, "created_at": now,
                        }
                        if not self.store.add_usage(record):
                            raise EvidenceError("could not record recall")
                    if idempotent:
                        item.update(usage_id=record["usage_id"], recalled_at=record["recalled_at"], existing=existing)
                    current.append(item)
                recalled = current
        return recalled

    def apply_review(
        self,
        review: dict[str, Any],
        review_event_id: str | None = None,
        harness: str = "manual",
        project: str = "default",
        *, supplied_recalls: set[str] | None = None,
    ) -> dict[str, Any]:
        if review_event_id and self.store.get_transcript(review_event_id)["reviewed_at"]:
            return self._review_result(review_event_id, True)
        context, candidate, applications = self._prepare_review(review, review_event_id, harness, project, supplied_recalls)
        with self.store.transaction():
            if review_event_id and self.store.get_transcript(review_event_id)["reviewed_at"]:
                return self._review_result(review_event_id, True)
            self._commit_review(context, candidate, applications)
        return self._review_result(context["review_id"])

    def _task_recalls(self, session_id: str, harness: str, project: str) -> list[dict]:
        # Match where the recall happened, including explicitly shared lessons.
        return [
            item for item in self.store.usage_for_session(session_id, recalled_only=True)
            if item["harness"] == harness and item["project"] == project
        ]

    def recalls_for_event(self, event: dict) -> list[dict]:
        payload = event["payload"]
        recalls = self._task_recalls(payload["session_id"], payload["source"], payload.get("cwd") or "default")
        return _prospective_recalls(recalls, event)

    def review_context_for_event(self, event: dict) -> tuple[list[dict], int]:
        rows = self.recalls_for_event(event)
        rules = self.store.review_rules({row["lesson_id"] for row in rows})
        return bounded_recalls([{**row, **rules[row["lesson_id"]]} for row in rows])

    def _prepare_review(
        self, review: dict[str, Any], review_event_id: str | None, harness: str, project: str,
        supplied_recalls: set[str] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None, list[dict[str, Any]]]:
        """Validate model output and resolve usage references without writing records."""
        require_fields(review, ("task_id", "session_id"))
        if not all(isinstance(review[field], str) for field in ("task_id", "session_id")):
            raise ValidationError("task_id and session_id must be strings")
        event = self.store.get_transcript(review_event_id) if review_event_id else None
        if event is not None:
            payload = event["payload"]
            if payload.get("session_id") and review["session_id"] != payload["session_id"]:
                raise EvidenceError("worker session_id does not match the transcript")
            harness = payload.get("source", harness)
            project = payload.get("cwd") or "default"
        now = utc_now()
        context = {
            "task_id": review["task_id"], "session_id": review["session_id"],
            "harness": harness, "project": project, "source_event_id": review_event_id,
            "review_id": review_event_id or new_id("review"), "reviewed_at": now, "created_at": now,
        }
        review_applications = review.get("applications", [])
        if not isinstance(review_applications, list):
            raise ValidationError("applications must be a list")
        recalls = self._task_recalls(review["session_id"], harness, project)
        if supplied_recalls is not None:
            recalls = [row for row in recalls if row["usage_id"] in supplied_recalls]
        applications = []
        applied_recalls = set()
        for application in review_applications:
            if not isinstance(application, dict):
                raise ValidationError("each application must be an object")
            require_fields(application, ("lesson_id",))
            if not isinstance(application["lesson_id"], str) or not application["lesson_id"].strip():
                raise ValidationError("lesson_id must be a non-empty string")
            if application.get("recall_id") is not None and (
                not isinstance(application["recall_id"], str) or not application["recall_id"].strip()
            ):
                raise ValidationError("recall_id must be a non-empty string when supplied")
            require_enum(application.get("result"), APPLICATION_RESULTS, "result")
            lesson = self.store.get_lesson(application["lesson_id"])
            validate_usage_outcome(application)
            if supplied_recalls is not None and event and application["outcome_source"] in EXTERNAL_SOURCES:
                if not _has_observed_evidence(application, event):
                    raise EvidenceError("external feedback requires a non-empty timestamped evidence_turn")
            eligible = _prospective_recalls(recalls, event, application) if event is not None else recalls
            task_id = application.get("task_id", context["task_id"])
            if not isinstance(task_id, str) or not task_id.strip():
                raise ValidationError("application task_id must be a non-empty string")
            task_context = {**context, "task_id": task_id}
            if supplied_recalls is not None and not application.get("recall_id"):
                if sum(r["task_id"] == task_id and r["lesson_id"] == lesson["lesson_id"] for r in recalls) > 1:
                    raise EvidenceError("ambiguous feedback requires recall_id")
            recall = self._matching_recall(eligible, application, task_context)
            self._validate_disabled_recall(lesson, recall)
            if recall["usage_id"] in applied_recalls:
                raise ValidationError("each recalled usage may have only one result per review")
            applied_recalls.add(recall["usage_id"])
            applications.append({
                **task_context, "lesson_id": lesson["lesson_id"], "result": application["result"],
                "recall_id": recall["usage_id"], "recalled_at": recall["recalled_at"], "query": recall["query"],
                "outcome_source": application["outcome_source"],
                "observation_summary": application["observation_summary"],
            })
        candidate = review.get("lesson")
        if any(
            application["result"] == "harmed" and application["outcome_source"] in EXTERNAL_SOURCES
            for application in applications
        ):
            candidate = None
        if candidate is not None:
            if not isinstance(candidate, dict) or not isinstance(candidate.get("statement"), str):
                raise ValidationError("lesson statement must be a string")
            capabilities = candidate.get("required_capabilities", [])
            if not isinstance(capabilities, list) or not all(isinstance(item, str) for item in capabilities):
                raise ValidationError("required_capabilities must be a list of strings")
            validate_usage_outcome(candidate, required=False)
            if (
                event is not None and candidate.get("outcome_source") in EXTERNAL_SOURCES
                and not _has_observed_evidence(candidate, event)
            ):
                candidate = {**candidate, "outcome_source": "unknown"}
            validate_lesson({
                **candidate, "lesson_id": lesson_fingerprint(candidate["statement"], candidate["scope"], project=project),
                "status": "provisional", "created_at": now,
            })
        return context, candidate, applications

    def _commit_review(
        self, context: dict[str, Any], candidate: dict[str, Any] | None,
        applications: list[dict[str, Any]],
    ) -> None:
        """Save rules and usage history together with the log's reviewed marker."""
        touched = set()
        if candidate is not None and not self._candidate_allowed(candidate, context, applications):
            candidate = None
        if candidate is not None:
            lesson_id = lesson_fingerprint(candidate["statement"], candidate["scope"], project=context["project"])
            self.store.create_lesson({
                "lesson_id": lesson_id, "statement": candidate["statement"].strip(), "scope": candidate["scope"],
                "status": "provisional", "required_capabilities": candidate.get("required_capabilities", []),
                "privacy_scope": "project", "project": context["project"],
                "created_at": context["created_at"], "updated_at": context["created_at"],
            })
            self.store.add_usage({
                **context, "usage_id": new_id("usage"), "lesson_id": lesson_id, "result": "observed",
                "outcome_source": candidate.get("outcome_source", "unknown"),
                "observation_summary": candidate.get("observation_summary", ""),
            })
            touched.add(lesson_id)
        for application in applications:
            lesson_id = application["lesson_id"]
            lesson = self.store.get_lesson(lesson_id)
            self._validate_disabled_recall(lesson, {"recalled_at": application["recalled_at"]})
            self.store.add_usage({**application, "usage_id": new_id("usage")})
            touched.add(lesson_id)
        for lesson_id in touched:
            self._refresh_status(lesson_id)
        if context["source_event_id"]:
            self.store.mark_reviewed(context["source_event_id"], context["reviewed_at"])

    def _candidate_allowed(
        self, candidate: dict[str, Any], context: dict[str, Any], applications: list[dict[str, Any]],
    ) -> bool:
        fingerprint = lesson_fingerprint(candidate["statement"], candidate["scope"])
        recalled_ids = {application["lesson_id"] for application in applications}
        for lesson in self.store.list_lessons():
            if lesson["status"] not in {"quarantined", "archived"}:
                continue
            applicable = (
                lesson.get("privacy_scope") == "user" or lesson.get("project") == context["project"]
                or lesson["lesson_id"] in recalled_ids
            )
            if applicable and fingerprint == lesson_fingerprint(lesson["statement"], lesson["scope"]):
                return False
        return True

    @staticmethod
    def _matching_recall(
        recalls: list[dict[str, Any]], application: dict[str, Any], context: dict[str, Any],
    ) -> dict[str, Any]:
        matches = [
            recall for recall in recalls
            if recall["lesson_id"] == application["lesson_id"]
            and recall["task_id"] == context["task_id"]
            and recall["recalled_at"] <= context["reviewed_at"]
            and (not application.get("recall_id") or recall["usage_id"] == application["recall_id"])
        ]
        if not matches:
            raise EvidenceError("worker attempted to apply a lesson that was not recalled by this session")
        return matches[-1]

    def _review_result(self, review_id: str, already_applied: bool = False) -> dict[str, Any]:
        usages = self.store.usage_for_review(review_id)
        observed = next((item for item in usages if item["result"] == "observed"), None)
        return {
            "review_id": review_id,
            "lesson": self.store.get_lesson(observed["lesson_id"]) if observed else None,
            "applications": [item for item in usages if item["result"] != "observed"],
            "disabled_lesson_ids": sorted({
                item["lesson_id"] for item in usages
                if self.store.get_lesson(item["lesson_id"])["status"] in {"quarantined", "archived"}
            }),
            "already_applied": already_applied,
        }

    def _evidence_status(self, lesson: dict) -> str:
        source = lesson
        while source["privacy_scope"] == "user" and source.get("source_lesson_id"):
            source = self.store.get_lesson(source["source_lesson_id"])
        source_created_at = source["created_at"] if source is not lesson else None
        return calculate_lesson_status(
            lesson, self.store.usage_for_lesson(lesson["lesson_id"]), source_created_at=source_created_at,
        )

    def restore_public_evidence(self) -> None:
        """Repair copies demoted when earlier versions ignored their inherited recall evidence."""
        for lesson_id in self.store.provisional_public_copy_ids():
            with self.store.transaction():
                lesson = self.store.get_lesson(lesson_id)
                if lesson["status"] == "provisional" and self._evidence_status(lesson) == "stable":
                    self.store.save_lesson({**lesson, "status": "stable", "updated_at": utc_now()})

    def _refresh_status(self, lesson_id: str) -> None:
        lesson = self.store.get_lesson(lesson_id)
        if lesson["status"] in {"archived", "quarantined"}:
            return
        status = self._evidence_status(lesson)
        if status == "quarantined" and self.repair_generation(lesson_id) >= 3:
            status = "archived"
            lesson["repair_error"] = "Automatic revision limit reached after three generations"
        lesson["status"] = status
        lesson["updated_at"] = utc_now()
        self.store.save_lesson(lesson)

    def _disable_cutoff(self, lesson: dict[str, Any]) -> str:
        harm_times = [
            usage.get("reviewed_at") or usage["created_at"]
            for usage in self.store.usage_for_lesson(lesson["lesson_id"])
            if usage["result"] == "harmed" and not usage["resolved"]
            and usage["outcome_source"] in EXTERNAL_SOURCES
        ]
        return min([lesson["updated_at"], *harm_times])

    def _validate_disabled_recall(self, lesson: dict[str, Any], recall: dict[str, Any]) -> None:
        if lesson["status"] in {"archived", "quarantined"} and recall["recalled_at"] > self._disable_cutoff(lesson):
            raise EvidenceError("disabled lesson may only receive results from a recall made before disabling")

    def repair_generation(self, lesson_id: str) -> int:
        generation = 0
        seen = set()
        while lesson_id:
            if lesson_id in seen:
                raise EvidenceError("cycle in lesson replacement lineage")
            seen.add(lesson_id)
            lesson = self.store.get_lesson(lesson_id)
            lesson_id = lesson.get("replaces_lesson_id")
            if lesson_id:
                generation += 1
        return generation

    def _replacement(self, lesson_id: str) -> dict[str, Any] | None:
        return self.store.replacement_for(lesson_id)

    def next_repair(self) -> dict[str, Any] | None:
        candidates = [
            lesson for lesson in self.store.repair_candidates()
            if self.repair_generation(lesson["lesson_id"]) < 3
        ]
        return min(candidates, key=lambda lesson: (self._disable_cutoff(lesson), lesson["lesson_id"])) if candidates else None

    @mutation
    def record_repair_failure(self, lesson_id: str, error: str) -> dict[str, Any]:
        lesson = self.store.get_lesson(lesson_id)
        if lesson["status"] != "quarantined" or self._replacement(lesson_id) is not None:
            return lesson
        lesson["repair_attempts"] = min(3, lesson.get("repair_attempts", 0) + 1)
        lesson["repair_after"] = 0
        lesson["repair_error"] = str(error)[-1000:]
        self.store.save_lesson(lesson)
        return self.store.get_lesson(lesson_id)

    @mutation
    def revise(
        self, lesson_id: str, replacement: dict[str, Any], *, project: str | None = None,
    ) -> dict[str, Any]:
        source = self.store.get_lesson(lesson_id)
        if not isinstance(replacement, dict):
            raise ValidationError("replacement must be an object")
        validate_lesson({**replacement, "lesson_id": "replacement", "status": "provisional", "created_at": utc_now()})
        capabilities = replacement.get("required_capabilities", [])
        if not isinstance(capabilities, list) or not all(isinstance(item, str) for item in capabilities):
            raise ValidationError("required_capabilities must be a list of strings")
        if lesson_fingerprint(source["statement"], source["scope"]) == lesson_fingerprint(replacement["statement"], replacement["scope"]):
            raise ValidationError("replacement must change the rule or its scope")
        harms = [
            usage for usage in self.store.usage_for_lesson(lesson_id)
            if usage["result"] == "harmed" and not usage["resolved"]
            and usage["outcome_source"] in EXTERNAL_SOURCES
        ]
        trigger = max(harms, key=lambda usage: (usage["created_at"], usage["usage_id"])) if harms else None
        if source.get("privacy_scope", "project") == "project":
            project = source.get("project") or "default"
        elif project is None:
            project = trigger["project"] if trigger else None
        if not isinstance(project, str) or not project.strip():
            raise ValidationError("revising a public rule requires a task project")
        child = self._replacement(lesson_id)
        target_id = lesson_fingerprint(replacement["statement"], replacement["scope"], project=project)
        if child is not None:
            if child["lesson_id"] != target_id:
                raise EvidenceError("this rule already has a different replacement")
            return {"lesson": child, "replaced_lesson": source, "already_revised": True}
        if self.store.lesson_exists(target_id):
            raise EvidenceError("replacement fingerprint already belongs to another rule")
        now = utc_now()
        lesson = {
            "lesson_id": target_id, "statement": replacement["statement"].strip(), "scope": replacement["scope"],
            "required_capabilities": capabilities, "status": "provisional", "privacy_scope": "project",
            "project": project, "source_lesson_id": None, "public_approved_by": None,
            "replaces_lesson_id": lesson_id, "repair_attempts": 0, "repair_after": 0, "repair_error": None,
            "created_at": now, "updated_at": now,
        }
        if not self.store.create_lesson(lesson):
            raise EvidenceError("replacement creation conflicted with an existing rule")
        self.store.add_usage({
            "usage_id": new_id("usage"), "lesson_id": target_id,
            "task_id": trigger["task_id"] if trigger else "revision",
            "session_id": trigger["session_id"] if trigger else "manual",
            "harness": trigger["harness"] if trigger else "manual", "project": project,
            "result": "observed", "outcome_source": "unknown",
            "observation_summary": "Unverified replacement; external evidence must be collected in later tasks",
            "review_id": f"repair:{lesson_id}", "source_event_id": None,
            "reviewed_at": now, "created_at": now,
        })
        source = self.archive(lesson_id)
        return {"lesson": self.store.get_lesson(target_id), "replaced_lesson": source, "already_revised": False}

    @mutation
    def apply_repair(self, lesson_id: str, response: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(response, dict):
            raise ValidationError("repair response must be an object")
        require_enum(response.get("action"), frozenset({"replace", "archive", "defer"}), "action")
        reason = response.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise ValidationError("repair reason must be a non-empty string")
        source = self.store.get_lesson(lesson_id)
        if source["status"] == "archived":
            child = self._replacement(lesson_id)
            if child is not None and response["action"] == "replace":
                return {"action": "replace", "lesson": child, "replaced_lesson": source, "already_revised": True}
            return {"action": "archive", "lesson": source, "already_applied": True}
        if source["status"] != "quarantined":
            raise EvidenceError("automatic repair requires a quarantined rule")
        if self.repair_generation(lesson_id) >= 3:
            return {"action": "archive", "lesson": self.archive(lesson_id, "Automatic revision limit reached after three generations")}
        if response["action"] == "replace":
            return {"action": "replace", **self.revise(lesson_id, response.get("replacement"))}
        if response["action"] == "archive":
            return {"action": "archive", "lesson": self.archive(lesson_id, reason)}
        raise ValidationError(reason)

    @mutation
    def archive(self, lesson_id: str, reason: str | None = None) -> dict[str, Any]:
        lesson = self.store.get_lesson(lesson_id)
        if lesson["status"] == "archived":
            return lesson
        lesson["status"] = "archived"
        if reason is not None:
            lesson["repair_error"] = str(reason)[-1000:]
        lesson["updated_at"] = utc_now()
        self.store.save_lesson(lesson)
        return self.store.get_lesson(lesson_id)

    @mutation
    def publicize(
        self, lesson_id: str, statement: str, scope: dict[str, Any], approved_by: str,
    ) -> dict[str, Any]:
        source = self.store.get_lesson(lesson_id)
        if source["status"] != "stable":
            raise EvidenceError("only stable lessons can be publicized")
        if not approved_by.strip():
            raise EvidenceError("public promotion requires an explicit approver")
        source_project = "" if source.get("project") == "default" else source.get("project") or ""
        assert_public_text(statement, source_project)
        assert_public_text(canonical_json(scope), source_project)
        public_id = lesson_fingerprint(statement, scope)
        if public_id == lesson_fingerprint(source["statement"], source["scope"]):
            raise EvidenceError("public lesson must be rewritten into a project-independent form")
        if self.store.lesson_exists(public_id):
            public = self.store.get_lesson(public_id)
            if public.get("privacy_scope") == "user":
                return public
            raise EvidenceError("public lesson fingerprint collides with a project-local lesson")
        now = utc_now()
        public = {
            **source,
            "lesson_id": public_id,
            "statement": statement.strip(),
            "scope": scope,
            "privacy_scope": "user",
            "project": None,
            "source_lesson_id": lesson_id,
            "public_approved_by": approved_by,
            "created_at": now,
            "updated_at": now,
            "replaces_lesson_id": None,
            "repair_attempts": 0,
            "repair_after": 0,
            "repair_error": None,
        }
        validate_lesson(public)
        self.store.create_lesson(public)
        for item in self.store.usage_for_lesson(lesson_id):
            if item["result"] != "recalled":
                self.store.add_usage({
                    **item, "usage_id": new_id("usage"), "lesson_id": public_id,
                    "review_id": f"public:{public_id}:{item['review_id']}",
                })
        return public

    def metrics(self) -> dict[str, Any]:
        lessons = self.store.list_lessons()
        usages = self.store.list_usage()
        stable_ids = {lesson["lesson_id"] for lesson in lessons if lesson["status"] == "stable"}
        return {
            "lessons": {
                status: sum(lesson["status"] == status for lesson in lessons)
                for status in ("provisional", "stable", "quarantined", "archived")
            },
            "applications": {
                result: sum(item["result"] == result for item in usages)
                for result in APPLICATION_RESULTS
            },
            "reuse": reuse_metrics(usages),
            "externally_supported_improvement": any(
                item["result"] == "helped"
                and item["outcome_source"] in EXTERNAL_SOURCES
                and item["lesson_id"] in stable_ids
                for item in usages
            ),
        }


def reuse_metrics(usages: list[dict]) -> dict:
    def task(row):
        return row["harness"], row["project"], row["session_id"], row["task_id"]

    recalls = {row["usage_id"]: row for row in usages if row["result"] == "recalled"
               and all(task(row)) and row["harness"] != "manual" and row["session_id"] != "manual"}
    feedback, evaluated = set(), set()
    for row in usages:
        original = recalls.get(row.get("recall_id"))
        if (not original or row["result"] not in APPLICATION_RESULTS or task(row) != task(original)
                or row["lesson_id"] != original["lesson_id"] or (row.get("review_id") or "").startswith("public:")):
            continue
        feedback.add(row["recall_id"])
        if row["outcome_source"] in EXTERNAL_SOURCES and row["result"] != "unknown":
            evaluated.add(row["recall_id"])
    return {
        "tracked_tasks": len({task(row) for row in recalls.values()}),
        "recalled_records": len(recalls), "with_feedback": len(feedback),
        "without_feedback": len(recalls) - len(feedback), "externally_evaluated": len(evaluated),
        "feedback_coverage": len(feedback) / len(recalls) if recalls else None,
    }
