from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

from .adapters.base import WORKER_PROMPT_PREFIX
from .engine import LearningEngine
from .schema import EvidenceError, ValidationError, compare_evaluation_cases
from .skills import (
    SkillManager,
    copy_package,
    package_hash,
    revision_package_hash,
    skill_lock,
)
from .util import new_id, utc_now, worker_environment


def _worker_events(output: str):
    """Read a single JSON result or JSONL events, most recent first."""
    if not output.strip():
        return
    try:
        yield json.loads(output)
    except json.JSONDecodeError:
        for line in reversed(output.split("\n")):
            if line.lstrip().startswith("{"):
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue


def _worker_status(output: str) -> str | None:
    for event in _worker_events(output):
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind in ("error", "turn.failed") or (set(event) == {"error"} and event["error"]):
            return "error"
        if kind == "result":
            if event.get("is_error") is True or str(event.get("subtype", "")).startswith("error"):
                return "error"
            if event.get("is_error") is False or event.get("subtype") == "success":
                return "ok"
        if kind == "turn.completed":
            return "ok"
        if kind == "step_finish" and isinstance(event.get("part"), dict):
            reason = event["part"].get("reason")
            if reason == "error":
                return "error"
            if reason == "stop":
                return "ok"
    return None


class EvaluationRunner:
    def __init__(self, engine: LearningEngine, adapter, allow_execution: bool = False):
        self.engine = engine
        self.adapter = adapter
        self.allow_execution = allow_execution

    def run(self, revision_id: str, cases: list[dict], refinement_round: int = 1, timeout: int = 600) -> dict:
        if not self.allow_execution:
            raise EvidenceError("evaluation execution requires explicit --allow-execution")
        if refinement_round not in {1, 2, 3}:
            raise ValidationError("refinement_round must be between 1 and 3")
        if not cases:
            raise ValidationError("at least one held-out evaluation case is required")
        for case in cases:
            if not case.get("holdout"):
                raise ValidationError("evaluation cases must be explicit holdout cases")
        # Every case evaluates the same package, even if the original candidate changes.
        with tempfile.TemporaryDirectory(prefix="super-rsi-candidate-") as directory:
            snapshot = Path(directory) / "skill"
            candidate_hash = self._snapshot_candidate(revision_id, snapshot)
            results = [self._run_case(snapshot, case, timeout) for case in cases]
        report = {
            "schema_version": 1,
            "eval_report_id": new_id("eval_report"),
            "revision_id": revision_id,
            "candidate_hash": candidate_hash,
            "refinement_round": refinement_round,
            "created_at": utc_now(),
            "cases": results,
            "baseline": self._summary(results, "baseline"),
            "candidate": self._summary(results, "candidate"),
        }
        report["comparison"] = compare_evaluation_cases(results)
        manager = SkillManager(self.engine.store.root, self.engine)
        with skill_lock(manager.root), self.engine.store.transaction():
            self.engine.store.save_eval_report(report)
            manager._attach_evaluation(revision_id, report["eval_report_id"])
        return report

    def _snapshot_candidate(self, revision_id: str, snapshot: Path) -> str:
        with skill_lock(self.engine.store.root):
            revision = self.engine.store.get_revision(revision_id)
            if revision["status"] != "candidate":
                raise EvidenceError("evaluation requires a candidate revision")
            candidates = self.engine.store.root / "candidates"
            candidate = candidates / revision_id
            expected_hash = revision_package_hash(candidates, revision)
            copy_package(candidate, snapshot)
            snapshot_hash = package_hash(snapshot)
            if snapshot_hash != expected_hash:
                raise EvidenceError("candidate changed while creating the evaluation snapshot")
            return expected_hash

    def _run_case(self, candidate_package: Path, case: dict, timeout: int) -> dict:
        baseline = self._run_side(case, None, timeout)
        candidate = self._run_side(case, candidate_package, timeout)
        return {"case_id": case["case_id"], "baseline": baseline, "candidate": candidate}

    def _run_side(self, case: dict, candidate_package: Path | None, timeout: int) -> dict:
        with tempfile.TemporaryDirectory(prefix="super-rsi-eval-") as directory:
            workspace = Path(directory) / "workspace"
            shutil.copytree(Path(case["workspace"]), workspace)
            prompt = WORKER_PROMPT_PREFIX + " evaluation — held-out case; do not learn from this run.\n" + case["prompt"]
            skill = None
            expected_hash = None
            if candidate_package is not None:
                skill = Path(directory) / "candidate-skill"
                copy_package(candidate_package, skill)
                expected_hash = package_hash(candidate_package)
                prompt += "\n\nApply the following candidate skill:\n" + (skill / "SKILL.md").read_text(encoding="utf-8")
                prompt += f"\n\nCandidate package directory: {skill}\nRead its supporting files relative to this directory."
            try:
                command = getattr(self.adapter, "evaluation_command", self.adapter.review_command)
                worker = subprocess.run(
                    command(prompt),
                    cwd=workspace,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                    env=worker_environment(),
                )
            except subprocess.TimeoutExpired:
                return {"status": "unknown", "error": "worker_timeout"}
            if worker.returncode:
                return {"status": "unknown", "worker_exit_code": worker.returncode}
            if (_worker_status(worker.stdout) or _worker_status(worker.stderr)) == "error":
                return {"status": "unknown", "error": "worker_reported_error"}
            if skill is not None and package_hash(skill) != expected_hash:
                return {"status": "unknown", "error": "candidate_package_modified"}
            try:
                check = subprocess.run(
                    case["check"], cwd=workspace, capture_output=True, text=True, timeout=timeout, check=False
                )
            except subprocess.TimeoutExpired:
                return {"status": "unknown", "error": "check_timeout"}
            if skill is not None and package_hash(skill) != expected_hash:
                return {"status": "unknown", "error": "candidate_package_modified"}
            return {"status": "passed" if check.returncode == 0 else "failed", "check_exit_code": check.returncode}

    @staticmethod
    def _summary(results: list[dict], side: str) -> dict:
        outcomes = [result[side]["status"] for result in results]
        return {
            "passed": outcomes.count("passed"),
            "failed": outcomes.count("failed"),
            "unknown": outcomes.count("unknown"),
            "pass_rate": outcomes.count("passed") / len(outcomes),
        }
