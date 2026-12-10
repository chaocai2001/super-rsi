from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from .engine import LearningEngine, calculate_lesson_status
from .schema import EXTERNAL_SOURCES, EvidenceError
from .util import content_hash, read_json, utc_now


def _records(root: Path, directory: str) -> list[dict[str, Any]]:
    source = root / directory
    if not source.is_dir():
        return []
    return [read_json(path) for path in sorted(source.glob("*.json"))]


def _episode_context(
    episode: dict[str, Any], review_sources: dict[str, str], lesson: dict[str, Any], *, inherited: bool = True,
) -> dict[str, Any]:
    source_event_id = review_sources.get(episode["episode_id"])
    review_id = source_event_id or episode["episode_id"]
    if inherited and lesson.get("privacy_scope") == "user":
        review_id = f"public:{lesson['lesson_id']}:{review_id}"
    return {
        "task_id": episode["task_id"],
        "session_id": episode["session_id"],
        "harness": episode.get("harness", "manual"),
        "project": episode.get("project", "default"),
        "review_id": review_id,
        "source_event_id": source_event_id,
        "reviewed_at": episode["created_at"],
        "created_at": episode["created_at"],
    }


def migrate(old_root: Path, new_root: Path) -> dict[str, Any]:
    """Import legacy JSON directly into rules and flat usage history."""
    old_root = old_root.resolve()
    new_root = new_root.resolve()
    if not old_root.is_dir():
        raise EvidenceError(f"old Super-RSI home not found: {old_root}")
    engine = LearningEngine(new_root)
    store = engine.store
    events = sorted(
        _records(old_root, "events"),
        key=lambda event: (event.get("created_at", ""), event.get("event_id", "")),
    )
    observations = {item["observation_id"]: item for item in _records(old_root, "observations")}
    episodes = {item["episode_id"]: item for item in _records(old_root, "episodes")}
    applications = _records(old_root, "applications")
    lessons = {item["lesson_id"]: item for item in _records(old_root, "lessons")}
    review_sources = {
        event["episode_id"]: event["source_event_id"]
        for event in events
        if event.get("event_type") == "review.applied" and event.get("episode_id")
    }
    recalled_usages = []
    with store.transaction():
        for event in events:
            if event.get("event_type") != "transcript.synced":
                continue
            payload = dict(event.get("payload") or {})
            payload.setdefault("source", event.get("source", "unknown"))
            payload.setdefault("session_id", "")
            payload.setdefault("turns", [])
            if payload.get("source_file"):
                store.save_transcript({**event, "payload": payload})
        for old_lesson in lessons.values():
            store.create_lesson({
                **old_lesson,
                "status": (
                    "archived" if old_lesson["status"] == "deprecated"
                    else "provisional" if old_lesson["status"] == "hypothesis"
                    else old_lesson["status"]
                ),
                "updated_at": old_lesson.get("updated_at", old_lesson["created_at"]),
            })
        for prediction in _records(old_root, "predictions"):
            old_recall_id = "recall_" + content_hash(prediction["prediction_id"])[:20]
            for lesson_id in sorted(set(prediction.get("recalled_lesson_ids", []))):
                if not store.lesson_exists(lesson_id):
                    continue
                usage = {
                    "usage_id": "usage_" + content_hash({"recall_id": old_recall_id, "lesson_id": lesson_id})[:24],
                    "lesson_id": lesson_id,
                    "task_id": prediction["task_id"],
                    "session_id": prediction.get("session_id", "manual"),
                    "harness": prediction.get("harness", "manual"),
                    "project": prediction.get("project", "default"),
                    "query": prediction["goal"],
                    "result": "recalled",
                    "recalled_at": prediction["created_at"],
                    "created_at": prediction["created_at"],
                }
                store.add_usage(usage)
                recalled_usages.append({**usage, "legacy_recall_id": old_recall_id})
        application_pairs = {(item["lesson_id"], item.get("episode_id")) for item in applications}
        for lesson_id, old_lesson in lessons.items():
            resolved_ids = set(old_lesson.get("resolved_evidence_ids", []))
            for field, result in (("evidence_for", "observed"), ("evidence_against", "harmed")):
                for episode_id in old_lesson.get(field, []):
                    if (lesson_id, episode_id) in application_pairs or episode_id not in episodes:
                        continue
                    episode = episodes[episode_id]
                    external = [
                        observations[key]
                        for key in episode.get("observation_ids", [])
                        if key in observations and observations[key].get("source") in EXTERNAL_SOURCES
                        and observations[key].get("task_id", episode["task_id"]) == episode["task_id"]
                    ]
                    observation = external[0] if external else {"source": "unknown", "summary": ""}
                    store.add_usage({
                        **_episode_context(episode, review_sources, old_lesson),
                        "usage_id": "usage_" + content_hash(f"{lesson_id}:{episode_id}:{result}")[:24],
                        "lesson_id": lesson_id,
                        "result": result,
                        "outcome_source": observation["source"],
                        "observation_summary": observation.get("summary", ""),
                        "resolved": episode_id in resolved_ids,
                    })
        for application in applications:
            episode = episodes.get(application.get("episode_id"))
            old_lesson = lessons.get(application["lesson_id"])
            if episode is None or old_lesson is None:
                continue
            recall = _matching_historical_recall(application, episode, recalled_usages)
            observation = observations.get(application.get("observation_id"), {})
            if observation.get("task_id", episode["task_id"]) != episode["task_id"]:
                observation = {}
            resolved_ids = set(old_lesson.get("resolved_evidence_ids", []))
            store.add_usage({
                **_episode_context(episode, review_sources, old_lesson, inherited=recall is None),
                "usage_id": application["application_id"],
                "lesson_id": application["lesson_id"],
                "recall_id": (
                    recall["usage_id"] if recall else
                    f"legacy:{application['recall_id']}" if application.get("recall_id") else None
                ),
                "recalled_at": recall["recalled_at"] if recall else None,
                "query": recall["query"] if recall else "",
                "result": application["result"],
                "outcome_source": observation.get("source", "unknown"),
                "observation_summary": observation.get("summary", ""),
                "resolved": application["application_id"] in resolved_ids
                or episode["episode_id"] in resolved_ids,
                "created_at": application.get("applied_at", application["created_at"]),
            })
        for lesson_id, lesson in lessons.items():
            if (
                lesson.get("privacy_scope") == "user" and lesson.get("public_approved_by")
                and lesson.get("source_lesson_id")
                and calculate_lesson_status(store.get_lesson(lesson_id), store.usage_for_lesson(lesson_id))
                not in {"quarantined", "archived"}
            ):
                continue
            engine._refresh_status(lesson_id)
        for revision in _records(old_root, "revisions"):
            store.save_revision(revision)
        for report in _records(old_root, "eval_reports"):
            store.save_eval_report(report)
        registry_path = old_root / "registry.json"
        if registry_path.is_file():
            store.write_registry(read_json(registry_path))
        exports_path = old_root / "exports.json"
        if exports_path.is_file():
            store.write_exports(read_json(exports_path))
        for event in events:
            if event.get("event_type") == "review.applied" and event.get("source_event_id"):
                store.mark_reviewed(event["source_event_id"], event.get("created_at", utc_now()))
            elif event.get("event_type") == "review.failed" and event.get("source_event_id"):
                store.mark_review_failure(
                    event["source_event_id"], event.get("error", "previous review failed"),
                    float(event.get("retry_after", 0)), event.get("created_at", utc_now()),
                )
        store.import_cursors(old_root)
    if old_root != new_root:
        for name in ("skills", "candidates", "revision_blobs", "archive"):
            source = old_root / name
            target = new_root / name
            if source.is_dir() and not target.exists():
                shutil.copytree(source, target)
    return {
        "source": str(old_root),
        "home": str(new_root),
        "lessons": len(store.list_lessons()),
        "usage_records": len(store.list_usage()),
        "recalled": len(recalled_usages),
        "transcripts": store.transcript_count(),
        "stable_lessons": sum(item["status"] == "stable" for item in store.list_lessons()),
        "source_unchanged": True,
    }


def _matching_historical_recall(
    application: dict[str, Any], episode: dict[str, Any], usages: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if application["task_id"] != episode["task_id"] or application["session_id"] != episode["session_id"]:
        return None
    applied_at = application.get("applied_at", application["created_at"])
    matches = [
        usage for usage in usages
        if usage["task_id"] == episode["task_id"]
        and usage["session_id"] == episode["session_id"]
        and usage["lesson_id"] == application["lesson_id"]
        and (not application.get("recall_id") or usage["legacy_recall_id"] == application["recall_id"])
        and usage["recalled_at"] <= min(applied_at, episode["created_at"])
    ]
    return max(matches, key=lambda usage: (usage["recalled_at"], usage["usage_id"])) if matches else None
