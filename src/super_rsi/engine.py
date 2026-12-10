from __future__ import annotations

import re
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import Any

from .privacy import assert_public_text
from .search import normalize_queries, score_lesson
from .schema import (
    APPLICATION_RESULTS,
    EXTERNAL_SOURCES,
    EvidenceError,
    ValidationError,
    validate_episode,
    validate_lesson,
    validate_observation,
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


@dataclass
class ValidatedApplication:
    lesson_id: str
    recall_id: str
    result: str
    observation: dict[str, Any]


@dataclass
class PreparedReview:
    episode: dict[str, Any]
    candidate: dict[str, Any] | None
    applications: list[ValidatedApplication]


def calculate_lesson_status(lesson: dict[str, Any], evidence: list[dict[str, Any]]) -> str:
    """Require independent external support, prospective reuse, and no open harm."""
    if lesson["status"] == "archived":
        return "archived"
    supporting_sessions = set()
    prospective_help = False
    unresolved_harm = False
    for item in evidence:
        if item["outcome_source"] not in EXTERNAL_SOURCES:
            continue
        if (
            item["result"] == "observed"
            and lesson.get("privacy_scope", "project") == "project"
            and item["episode_project"] != lesson.get("project")
        ):
            continue
        if item["result"] in {"observed", "helped"}:
            supporting_sessions.add(item["episode_session_id"])
        if item["result"] == "harmed" and not item["resolved"]:
            unresolved_harm = True
        recalled_at = item["recall_created_at"]
        if (
            item["result"] == "helped"
            and item.get("recall_id")
            and recalled_at is not None
            and lesson["created_at"] <= recalled_at <= item["episode_created_at"]
        ):
            prospective_help = True
    if len(supporting_sessions) >= 2 and prospective_help and not unresolved_harm:
        return "stable"
    return "provisional"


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
    ) -> list[dict[str, Any]]:
        queries = normalize_queries(query)
        available = set(capabilities or [])
        candidates = []
        for lesson in self.store.recall_lessons(project, include_other_projects):
            if not set(lesson.get("required_capabilities", [])).issubset(available):
                continue
            when = lesson["scope"].get("when", "")
            if not isinstance(when, str):
                when = ""
            score = max(score_lesson(lesson["statement"], when, item) for item in queries)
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
        if task_id:
            self.store.insert_recall({
                "recall_id": new_id("recall"),
                "task_id": task_id,
                "session_id": session_id,
                "harness": harness,
                "project": project or "default",
                "query": query if isinstance(query, str) else "\n".join(queries),
                "lesson_ids": [lesson["lesson_id"] for lesson in recalled],
                "created_at": utc_now(),
            })
        return recalled

    def apply_review(
        self,
        review: dict[str, Any],
        review_event_id: str | None = None,
        harness: str = "manual",
        project: str = "default",
    ) -> dict[str, Any]:
        if review_event_id:
            existing = self.store.get_episode_by_source(review_event_id)
            if existing:
                return self._review_result(existing, True)
        prepared = self._prepare_review(review, review_event_id, harness, project)
        with self.store.transaction():
            if review_event_id:
                existing = self.store.get_episode_by_source(review_event_id)
                if existing:
                    return self._review_result(existing, True)
            self._commit_review(prepared, review_event_id)
        episode = self.store.get_episode(prepared.episode["episode_id"])
        return self._review_result(episode)

    def _prepare_review(
        self,
        review: dict[str, Any],
        review_event_id: str | None,
        harness: str,
        project: str,
    ) -> PreparedReview:
        """Validate untrusted input and resolve references without writing records."""
        if review_event_id:
            transcript = self.store.get_transcript(review_event_id)
            expected_session = transcript["payload"].get("session_id")
            if expected_session and review.get("session_id") != expected_session:
                raise EvidenceError("worker session_id does not match the transcript")
            harness = transcript["payload"].get("source", harness)
            project = transcript["payload"].get("cwd") or project
        task_id = review["task_id"]
        session_id = review["session_id"]
        observations = review.get("observations", [])
        if not isinstance(observations, list):
            raise ValidationError("observations must be a list")
        for observation in observations:
            if not isinstance(observation, dict):
                raise ValidationError("each observation must be an object")
            validate_observation(observation)
        if not isinstance(review.get("alternative_explanations", []), list):
            raise ValidationError("alternative_explanations must be a list")
        episode_id = review.get("episode_id")
        if not episode_id and review_event_id:
            episode_id = "episode_" + content_hash(review_event_id)[:20]
        episode = {
            "schema_version": 1,
            "episode_id": episode_id or new_id("episode"),
            "task_id": task_id,
            "session_id": session_id,
            "harness": harness,
            "project": project,
            "outcome": review.get("outcome"),
            "surprise": review.get("surprise", ""),
            "causal_hypothesis": review.get("causal_hypothesis", ""),
            "alternative_explanations": review.get("alternative_explanations", []),
            "observations": observations,
            "source_event_id": review_event_id,
            "created_at": utc_now(),
        }
        validate_episode(episode)
        candidate = review.get("lesson")
        if candidate:
            if not isinstance(candidate, dict) or not isinstance(candidate.get("statement"), str):
                raise ValidationError("lesson statement must be a string")
            if not isinstance(candidate.get("required_capabilities", []), list) or not all(
                isinstance(item, str) for item in candidate.get("required_capabilities", [])
            ):
                raise ValidationError("required_capabilities must be a list of strings")
            self._observation_at(candidate, observations, required=False)
            lesson_id = lesson_fingerprint(candidate["statement"], candidate["scope"], project=project)
            validate_lesson({
                "lesson_id": lesson_id,
                "statement": candidate["statement"],
                "scope": candidate["scope"],
                "status": "provisional",
                "created_at": episode["created_at"],
            })
        recalls = self.store.recalls_for_session(session_id)
        applications = []
        review_applications = review.get("applications", [])
        if not isinstance(review_applications, list):
            raise ValidationError("applications must be a list")
        for application in review_applications:
            if not isinstance(application, dict):
                raise ValidationError("each application must be an object")
            lesson = self.store.get_lesson(application["lesson_id"])
            if lesson["status"] == "archived":
                raise EvidenceError(f"archived lesson cannot be applied: {lesson['lesson_id']}")
            if application.get("result") not in APPLICATION_RESULTS:
                raise ValidationError(f"invalid application result: {application.get('result')!r}")
            observation = self._observation_at(application, observations)
            recall = self._matching_recall(recalls, application, task_id)
            applications.append(ValidatedApplication(
                lesson_id=lesson["lesson_id"],
                recall_id=recall["recall_id"],
                result=application["result"],
                observation=observation,
            ))
        return PreparedReview(episode, candidate, applications)

    def _commit_review(self, prepared: PreparedReview, review_event_id: str | None) -> None:
        """Persist the complete review inside the caller's transaction."""
        episode = prepared.episode
        candidate = prepared.candidate
        lesson_id = self._candidate_lesson_id(candidate, episode["project"]) if candidate else None
        for application in prepared.applications:
            if self.store.get_lesson(application.lesson_id)["status"] == "archived":
                raise EvidenceError(f"archived lesson cannot be applied: {application.lesson_id}")
        self.store.insert_episode(episode)
        touched = set()
        if candidate:
            if not self.store.lesson_exists(lesson_id):
                self.store.create_lesson({
                    "schema_version": 1,
                    "lesson_id": lesson_id,
                    "statement": candidate["statement"].strip(),
                    "scope": candidate["scope"],
                    "status": "provisional",
                    "required_capabilities": candidate.get("required_capabilities", []),
                    "privacy_scope": "project",
                    "project": episode["project"],
                    "created_at": episode["created_at"],
                    "updated_at": episode["created_at"],
                })
            source, summary = self._lesson_observation(candidate, episode["observations"])
            self.store.add_evidence({
                "evidence_id": new_id("evidence"),
                "lesson_id": lesson_id,
                "episode_id": episode["episode_id"],
                "result": "observed",
                "outcome_source": source,
                "observation_summary": summary,
                "created_at": episode["created_at"],
            })
            touched.add(lesson_id)
        for application in prepared.applications:
            self.store.add_evidence({
                "evidence_id": new_id("evidence"),
                "lesson_id": application.lesson_id,
                "episode_id": episode["episode_id"],
                "recall_id": application.recall_id,
                "result": application.result,
                "outcome_source": application.observation["source"],
                "observation_summary": application.observation["summary"],
                "created_at": episode["created_at"],
            })
            touched.add(application.lesson_id)
        for touched_id in touched:
            self._refresh_status(touched_id)
        if review_event_id:
            self.store.mark_reviewed(review_event_id, episode["created_at"])

    def _candidate_lesson_id(self, candidate: dict[str, Any], project: str) -> str:
        statement, scope = candidate["statement"], candidate["scope"]
        scoped_id = lesson_fingerprint(statement, scope, project=project)
        legacy_id = lesson_fingerprint(statement, scope)
        for lesson_id in (scoped_id, legacy_id):
            if self.store.project_lesson(lesson_id, project) is not None:
                return lesson_id
        return scoped_id

    @staticmethod
    def _observation_at(record, observations, required: bool = True) -> dict[str, Any] | None:
        index = record.get("observation_index")
        if index is None and not required:
            return None
        if not isinstance(index, int) or not 0 <= index < len(observations):
            raise EvidenceError("observation_index is invalid")
        return observations[index]

    def _lesson_observation(self, candidate, observations) -> tuple[str, str]:
        observation = self._observation_at(candidate, observations, required=False)
        if observation is None:
            return "unknown", ""
        return observation["source"], observation["summary"]

    @staticmethod
    def _matching_recall(recalls: list[dict[str, Any]], application: dict[str, Any], task_id: str) -> dict[str, Any]:
        lesson_id = application["lesson_id"]
        matches = [
            recall for recall in recalls
            if lesson_id in recall["lesson_ids"] and recall["task_id"] == task_id
        ]
        recall_id = application.get("recall_id")
        if recall_id:
            matches = [recall for recall in matches if recall["recall_id"] == recall_id]
        if not matches:
            raise EvidenceError("worker attempted to apply a lesson that was not recalled by this session")
        return matches[-1]

    def _review_result(self, episode, already_applied: bool = False) -> dict[str, Any]:
        evidence = self.store.evidence_for_episode(episode["episode_id"])
        lesson = None
        observed = next((item for item in evidence if item["result"] == "observed"), None)
        if observed:
            lesson = self.store.get_lesson(observed["lesson_id"])
        return {
            "episode": episode,
            "lesson": lesson,
            "applications": [item for item in evidence if item["result"] != "observed"],
            "already_applied": already_applied,
        }

    def _refresh_status(self, lesson_id: str) -> None:
        lesson = self.store.get_lesson(lesson_id)
        if lesson["status"] == "archived":
            return
        evidence = self.store.evidence_for_status(lesson_id)
        lesson["status"] = calculate_lesson_status(lesson, evidence)
        lesson["updated_at"] = utc_now()
        self.store.save_lesson(lesson)

    @mutation
    def resolve_counterexample(self, lesson_id: str, scope: dict[str, Any]) -> dict[str, Any]:
        lesson = self.store.get_lesson(lesson_id)
        validate_lesson({**lesson, "scope": scope})
        lesson["scope"] = scope
        self.store.save_lesson(lesson)
        self.store.resolve_counterexamples(lesson_id)
        self._refresh_status(lesson_id)
        return self.store.get_lesson(lesson_id)

    @mutation
    def archive(self, lesson_id: str) -> dict[str, Any]:
        lesson = self.store.get_lesson(lesson_id)
        lesson["status"] = "archived"
        lesson["updated_at"] = utc_now()
        self.store.save_lesson(lesson)
        return lesson

    @mutation
    def publicize(
        self, lesson_id: str, statement: str, scope: dict[str, Any], approved_by: str,
    ) -> dict[str, Any]:
        source = self.store.get_lesson(lesson_id)
        if source["status"] != "stable":
            raise EvidenceError("only stable lessons can be publicized")
        if not approved_by.strip():
            raise EvidenceError("public promotion requires an explicit approver")
        source_project = "" if source.get("project") == "default" else source.get("project", "")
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
        }
        validate_lesson(public)
        self.store.create_lesson(public)
        for item in self.store.evidence_for_lesson(lesson_id):
            copied = {**item, "evidence_id": new_id("evidence"), "lesson_id": public_id}
            self.store.add_evidence(copied)
        return public

    def metrics(self) -> dict[str, Any]:
        lessons = self.store.list_lessons()
        evidence = self.store.list_evidence()
        stable_ids = {lesson["lesson_id"] for lesson in lessons if lesson["status"] == "stable"}
        return {
            "lessons": {
                status: sum(lesson["status"] == status for lesson in lessons)
                for status in ("provisional", "stable", "archived")
            },
            "applications": {
                result: sum(item["result"] == result for item in evidence)
                for result in APPLICATION_RESULTS
            },
            "externally_supported_improvement": any(
                item["result"] == "helped"
                and item["outcome_source"] in EXTERNAL_SOURCES
                and item["lesson_id"] in stable_ids
                for item in evidence
            ),
        }
