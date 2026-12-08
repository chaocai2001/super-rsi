from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from .engine import LearningEngine
from .schema import EXTERNAL_SOURCES, EvidenceError
from .util import content_hash, read_json, utc_now


def _records(root: Path, directory: str) -> list[dict[str, Any]]:
    source = root / directory
    if not source.is_dir():
        return []
    return [read_json(path) for path in sorted(source.glob("*.json"))]


def migrate(old_root: Path, new_root: Path) -> dict[str, Any]:
    old_root = old_root.resolve()
    new_root = new_root.resolve()
    if not old_root.is_dir():
        raise EvidenceError(f"old Super-RSI home not found: {old_root}")
    engine = LearningEngine(new_root)
    store = engine.store
    events = _records(old_root, "events")
    events.sort(key=lambda event: (event.get("created_at", ""), event.get("event_id", "")))
    observations = {item["observation_id"]: item for item in _records(old_root, "observations")}
    old_applications = _records(old_root, "applications")
    old_lessons = _records(old_root, "lessons")
    review_sources = {
        event["episode_id"]: event["source_event_id"]
        for event in events
        if event.get("event_type") == "review.applied" and event.get("episode_id")
    }
    recall_by_prediction = {}
    with store.transaction():
        for event in events:
            if event.get("event_type") != "transcript.synced":
                continue
            payload = event.get("payload") or {}
            payload.setdefault("source", event.get("source", "unknown"))
            payload.setdefault("session_id", "")
            payload.setdefault("turns", [])
            if not payload.get("source_file"):
                continue
            store.save_transcript({**event, "payload": payload})
        for prediction in _records(old_root, "predictions"):
            recall = {
                "recall_id": "recall_" + content_hash(prediction["prediction_id"])[:20],
                "task_id": prediction["task_id"],
                "session_id": prediction.get("session_id", "manual"),
                "harness": prediction.get("harness", "manual"),
                "project": prediction.get("project", "default"),
                "query": prediction["goal"],
                "lesson_ids": prediction.get("recalled_lesson_ids", []),
                "created_at": prediction["created_at"],
            }
            recall_by_prediction[prediction["prediction_id"]] = recall
            store.insert_recall(recall)
        for old_episode in _records(old_root, "episodes"):
            try:
                store.get_episode(old_episode["episode_id"])
                continue
            except KeyError:
                pass
            episode_observations = [
                observations[observation_id]
                for observation_id in old_episode.get("observation_ids", [])
                if observation_id in observations
            ]
            store.insert_episode({
                "episode_id": old_episode["episode_id"],
                "task_id": old_episode["task_id"],
                "session_id": old_episode["session_id"],
                "harness": old_episode.get("harness", "manual"),
                "project": old_episode.get("project", "default"),
                "outcome": old_episode["outcome"],
                "surprise": old_episode.get("surprise", ""),
                "causal_hypothesis": old_episode.get("causal_hypothesis", ""),
                "alternative_explanations": old_episode.get("alternative_explanations", []),
                "observations": episode_observations,
                "source_event_id": review_sources.get(old_episode["episode_id"]),
                "created_at": old_episode["created_at"],
            })
        application_episodes = {item.get("episode_id") for item in old_applications}
        for old_lesson in old_lessons:
            lesson = {
                **old_lesson,
                "status": (
                    "archived" if old_lesson["status"] == "deprecated"
                    else "provisional" if old_lesson["status"] == "hypothesis"
                    else old_lesson["status"]
                ),
                "updated_at": old_lesson.get("updated_at", old_lesson["created_at"]),
            }
            store.save_lesson(lesson)
            for episode_id in old_lesson.get("evidence_for", []):
                if episode_id in application_episodes:
                    continue
                try:
                    episode = store.get_episode(episode_id)
                except KeyError:
                    continue
                external = [
                    item for item in episode["observations"] if item.get("source") in EXTERNAL_SOURCES
                ]
                observation = external[0] if external else {"source": "unknown", "summary": ""}
                store.add_evidence({
                    "evidence_id": "evidence_" + content_hash(f"{lesson['lesson_id']}:{episode_id}:observed")[:20],
                    "lesson_id": lesson["lesson_id"],
                    "episode_id": episode_id,
                    "result": "observed",
                    "outcome_source": observation["source"],
                    "observation_summary": observation.get("summary", ""),
                    "created_at": episode["created_at"],
                })
        for application in old_applications:
            if not application.get("episode_id"):
                continue
            try:
                store.get_episode(application["episode_id"])
            except KeyError:
                continue
            recall = _matching_historical_recall(application, list(recall_by_prediction.values()))
            observation = observations.get(application.get("observation_id"), {})
            lesson = store.get_lesson(application["lesson_id"])
            resolved_ids = set(lesson.get("resolved_evidence_ids", []))
            store.add_evidence({
                "evidence_id": application["application_id"],
                "lesson_id": application["lesson_id"],
                "episode_id": application["episode_id"],
                "recall_id": recall["recall_id"] if recall else "",
                "result": application["result"],
                "outcome_source": observation.get("source", "unknown"),
                "observation_summary": observation.get("summary", ""),
                "resolved": application["application_id"] in resolved_ids
                or application.get("episode_id") in resolved_ids,
                "created_at": application.get("applied_at", application["created_at"]),
            })
        for lesson in old_lessons:
            engine._refresh_status(lesson["lesson_id"])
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
        "episodes": len(_records(old_root, "episodes")),
        "lessons": len(store.list_lessons()),
        "recalls": len(recall_by_prediction),
        "transcripts": store.transcript_count(),
        "stable_lessons": sum(item["status"] == "stable" for item in store.list_lessons()),
        "source_unchanged": True,
    }


def _matching_historical_recall(application: dict[str, Any], recalls: list[dict[str, Any]]) -> dict | None:
    matches = [
        recall for recall in recalls
        if recall["task_id"] == application["task_id"]
        and recall["session_id"] == application["session_id"]
        and application["lesson_id"] in recall["lesson_ids"]
        and recall["created_at"] <= application.get("applied_at", application["created_at"])
    ]
    return matches[-1] if matches else None
