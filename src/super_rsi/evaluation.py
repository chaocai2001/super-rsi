from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

from .adapters.base import WORKER_PROMPT_PREFIX
from .engine import LearningEngine
from .schema import EvidenceError, ValidationError
from .skills import (
    SkillManager,
    copy_package,
    materialize_revision,
    package_hash,
    revision_package_hash,
    skill_lock,
)
from .util import new_id, utc_now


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
        report["comparison"] = self._comparison(report)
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
            if candidate.is_dir():
                copy_package(candidate, snapshot)
            else:
                # Older metadata-only revisions can be evaluated without modifying their home.
                materialize_revision(revision, snapshot)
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
                worker = subprocess.run(
                    self.adapter.review_command(prompt),
                    cwd=workspace,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return {"status": "unknown", "error": "worker_timeout"}
            if worker.returncode:
                return {"status": "unknown", "worker_exit_code": worker.returncode}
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

    @staticmethod
    def _comparison(report: dict) -> str:
        if report["candidate"]["unknown"] == len(report["cases"]):
            return "UNVERIFIABLE"
        candidate = report["candidate"]["pass_rate"]
        baseline = report["baseline"]["pass_rate"]
        if candidate > baseline:
            return "IMPROVED"
        if candidate < baseline:
            return "REGRESSION"
        return "NO_CHANGE"
