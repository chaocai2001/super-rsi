from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from super_rsi.engine import LearningEngine
from super_rsi.evaluation import EvaluationRunner
from super_rsi.schema import EvidenceError, ValidationError


class FakeAdapter:
    def __init__(self) -> None:
        self.prompts = []

    def review_command(self, prompt: str) -> list[str]:
        self.prompts.append(prompt)
        script = (
            "import pathlib,sys;"
            "pathlib.Path('candidate.txt').write_text('yes') "
            "if 'assert collected' in sys.argv[-1] else None"
        )
        return [sys.executable, "-c", script, prompt]


class EvaluationRunnerTest(unittest.TestCase):
    def test_fresh_baseline_candidate_and_workspace_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = LearningEngine(root / "store")
            revision_id = "revision_test"
            engine.store.save_revision({
                "revision_id": revision_id,
                "skill_name": "testing",
                "lesson_ids": ["lesson_test"],
                "content": "assert collected > 0",
                "status": "candidate",
                "created_at": "2026-01-01T00:00:00Z",
            })
            workspace = root / "source"
            workspace.mkdir()
            (workspace / "fixture.txt").write_text("fixture")
            case = {
                "case_id": "held-out-test",
                "holdout": True,
                "workspace": str(workspace),
                "prompt": "verify the tests",
                "check": [
                    sys.executable, "-c",
                    "import pathlib,sys;sys.exit(0 if pathlib.Path('candidate.txt').exists() else 1)",
                ],
            }
            runner = EvaluationRunner(engine, FakeAdapter(), allow_execution=True)
            report = runner.run(revision_id, [case])
            self.assertEqual(report["comparison"], "IMPROVED")
            self.assertTrue(runner.adapter.prompts[0].startswith("super-rsi review"))
            self.assertEqual(report["baseline"]["failed"], 1)
            self.assertEqual(report["candidate"]["passed"], 1)
            self.assertEqual(engine.store.get_revision(revision_id)["eval_report_id"], report["eval_report_id"])
            self.assertFalse((workspace / "candidate.txt").exists())

    def test_execution_is_opt_in_and_refinement_is_capped(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            engine = LearningEngine(Path(directory))
            runner = EvaluationRunner(engine, FakeAdapter())
            with self.assertRaises(EvidenceError):
                runner.run("missing", [])
            runner = EvaluationRunner(engine, FakeAdapter(), allow_execution=True)
            with self.assertRaises(ValidationError):
                runner.run("missing", [], refinement_round=4)


if __name__ == "__main__":
    unittest.main()
