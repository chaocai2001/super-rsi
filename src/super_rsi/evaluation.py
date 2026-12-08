from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

from .adapters.base import WORKER_PROMPT_PREFIX
from .engine import LearningEngine
from .schema import EvidenceError, ValidationError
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
        revision = self.engine.store.get_revision(revision_id)
        results = []
        for case in cases:
            if not case.get("holdout"):
                raise ValidationError("evaluation cases must be explicit holdout cases")
            results.append(self._run_case(revision["content"], case, timeout))
        report = {
            "schema_version": 1,
            "eval_report_id": new_id("eval_report"),
            "revision_id": revision_id,
            "refinement_round": refinement_round,
            "created_at": utc_now(),
            "cases": results,
            "baseline": self._summary(results, "baseline"),
            "candidate": self._summary(results, "candidate"),
        }
        report["comparison"] = self._comparison(report)
        self.engine.store.save_eval_report(report)
        revision["eval_report_id"] = report["eval_report_id"]
        self.engine.store.save_revision(revision)
        return report

    def _run_case(self, skill_content: str, case: dict, timeout: int) -> dict:
        baseline = self._run_side(case, "", timeout)
        candidate = self._run_side(case, skill_content, timeout)
        return {"case_id": case["case_id"], "baseline": baseline, "candidate": candidate}

    def _run_side(self, case: dict, skill_content: str, timeout: int) -> dict:
        with tempfile.TemporaryDirectory(prefix="super-rsi-eval-") as directory:
            workspace = Path(directory) / "workspace"
            shutil.copytree(Path(case["workspace"]), workspace)
            prompt = WORKER_PROMPT_PREFIX + " evaluation — held-out case; do not learn from this run.\n" + case["prompt"]
            if skill_content:
                prompt += "\n\nApply the following candidate skill:\n" + skill_content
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
            try:
                check = subprocess.run(
                    case["check"], cwd=workspace, capture_output=True, text=True, timeout=timeout, check=False
                )
            except subprocess.TimeoutExpired:
                return {"status": "unknown", "error": "check_timeout"}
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
