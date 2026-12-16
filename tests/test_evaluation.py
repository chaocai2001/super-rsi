from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from super_rsi.engine import LearningEngine
from super_rsi.evaluation import EvaluationRunner, _worker_status
from super_rsi.schema import EvidenceError, ValidationError, compare_evaluation_cases
from super_rsi.skills import package_hash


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


class PackageAdapter:
    def __init__(self) -> None:
        self.prompts = []

    def review_command(self, prompt: str) -> list[str]:
        self.prompts.append(prompt)
        script = (
            "import pathlib,re,subprocess,sys\n"
            "match = re.search(r'Candidate package directory: (.+)', sys.argv[-1])\n"
            "if match:\n"
            "    package = pathlib.Path(match.group(1))\n"
            "    subprocess.run([sys.executable, str(package / 'scripts' / 'run.py')], check=True)\n"
        )
        return [sys.executable, "-c", script, prompt]


class EvaluationRunnerTest(unittest.TestCase):
    def package_revision(self, engine: LearningEngine) -> dict:
        candidate = engine.store.root / "candidates" / "revision_package"
        candidate.mkdir(parents=True)
        (candidate / "SKILL.md").write_text("Run scripts/run.py to verify the task.")
        (candidate / "scripts").mkdir()
        (candidate / "scripts" / "run.py").write_text(
            "from pathlib import Path\n"
            "package = Path(__file__).resolve().parents[1]\n"
            "assert (package / 'references' / 'procedure.txt').read_text() == 'verify'\n"
            "Path('candidate.txt').write_bytes((package / 'assets' / 'fixture.bin').read_bytes())\n"
        )
        (candidate / "references").mkdir()
        (candidate / "references" / "procedure.txt").write_text("verify")
        (candidate / "assets").mkdir()
        (candidate / "assets" / "fixture.bin").write_bytes(b"\x00\xffverified\n")
        revision = {
            "revision_id": "revision_package", "skill_name": "testing", "lesson_ids": ["lesson_test"],
            "content": "Run scripts/run.py to verify the task.", "files": {"scripts/run.py": "metadata"},
            "candidate_hash": package_hash(candidate), "status": "candidate",
            "created_at": "2026-01-01T00:00:00Z",
        }
        engine.store.save_revision(revision)
        return revision

    def package_case(self, root: Path) -> dict:
        workspace = root / "source"
        workspace.mkdir()
        (workspace / "fixture.txt").write_text("fixture")
        return {
            "case_id": "complete-package", "holdout": True, "workspace": str(workspace),
            "prompt": "verify the result", "check": [
                sys.executable, "-c",
                "from pathlib import Path; assert Path('candidate.txt').read_bytes() == b'\\x00\\xffverified\\n'",
            ],
        }

    def test_fresh_baseline_candidate_and_workspace_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = LearningEngine(root / "store")
            revision_id = "revision_test"
            candidate = engine.store.root / "candidates" / revision_id
            candidate.mkdir(parents=True)
            (candidate / "SKILL.md").write_text("assert collected > 0")
            engine.store.save_revision({
                "revision_id": revision_id,
                "skill_name": "testing",
                "lesson_ids": ["lesson_test"],
                "content": "assert collected > 0",
                "candidate_hash": package_hash(candidate),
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
            self.assertTrue(report["candidate_hash"])
            self.assertEqual((candidate / "SKILL.md").read_text(), "assert collected > 0")
            self.assertFalse((workspace / "candidate.txt").exists())

    def test_evaluation_uses_complete_package_and_preserves_sources(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = LearningEngine(root / "store")
            revision = self.package_revision(engine)
            case = self.package_case(root)
            candidate = engine.store.root / "candidates" / revision["revision_id"]
            original = {path.relative_to(candidate): path.read_bytes() for path in candidate.rglob("*") if path.is_file()}
            runner = EvaluationRunner(engine, PackageAdapter(), allow_execution=True)
            report = runner.run(revision["revision_id"], [case])
            self.assertEqual(report["candidate_hash"], revision["candidate_hash"])
            self.assertEqual(report["comparison"], "IMPROVED")
            self.assertEqual(report["baseline"]["passed"], 0)
            self.assertEqual(report["candidate"]["passed"], 1)
            self.assertEqual(original, {path.relative_to(candidate): path.read_bytes() for path in candidate.rglob("*") if path.is_file()})
            self.assertEqual([path.name for path in Path(case["workspace"]).iterdir()], ["fixture.txt"])

    def test_failed_worker_and_failed_candidate_check_are_unverifiable(self) -> None:
        class BaselineUnavailable:
            def review_command(self, prompt):
                code = 0 if "Candidate package directory:" in prompt else 1
                return [sys.executable, "-c", f"raise SystemExit({code})"]

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = LearningEngine(root / "store")
            revision = self.package_revision(engine)
            case = self.package_case(root)
            report = EvaluationRunner(engine, BaselineUnavailable(), allow_execution=True).run(
                revision["revision_id"], [case],
            )
            self.assertEqual(report["baseline"]["unknown"], 1)
            self.assertEqual(report["candidate"]["failed"], 1)
            self.assertEqual(report["comparison"], "UNVERIFIABLE")

    def test_zero_exit_worker_error_skips_checks_and_is_unverifiable(self) -> None:
        class Unavailable:
            def review_command(self, prompt):
                stream = "sys.stderr" if "Candidate package directory:" in prompt else "sys.stdout"
                error = '{"type":"error","message":"model unavailable"}'
                return [sys.executable, "-c", f"import sys; print({error!r}, file={stream})"]

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = LearningEngine(root / "store")
            revision = self.package_revision(engine)
            case = self.package_case(root)
            marker = root / "check-called"
            case["check"] = [
                sys.executable, "-c", "from pathlib import Path; import sys; Path(sys.argv[1]).touch()", str(marker),
            ]
            report = EvaluationRunner(engine, Unavailable(), True).run(revision["revision_id"], [case])
            self.assertFalse(marker.exists())
            for side in ("baseline", "candidate"):
                self.assertEqual(report["cases"][0][side], {"status": "unknown", "error": "worker_reported_error"})
            self.assertEqual(report["comparison"], "UNVERIFIABLE")

    def test_terminal_worker_error_formats(self) -> None:
        for output in (
            '{"error": {"message": "model unavailable"}}',
            '{\n  "type": "error"\n}',
            '{"type":"turn.started"}\n{"type":"turn.failed"}',
            '{"type":"result","subtype":"error_during_execution","is_error":true}',
        ):
            with self.subTest(output=output):
                self.assertEqual(_worker_status(output), "error")
        for output in (
            '{"type":"error"}\n{"type":"turn.completed"}',
            '{"type":"result","is_error":false,"result":"handled an error"}',
        ):
            with self.subTest(output=output):
                self.assertEqual(_worker_status(output), "ok")
        for output in (
            "Fixed an error in the input.",
            '{"status":"failed","case_count":2}',
            '{"error":"bad input","row":7}',
            '{"type":"text","part":{"text":"model unavailable"}}',
            '{"error": null}',
        ):
            with self.subTest(output=output):
                self.assertIsNone(_worker_status(output))

    def test_only_paired_results_contribute_to_comparison(self) -> None:
        cases = [
            {"baseline": {"status": "passed"}, "candidate": {"status": "unknown"}},
            {"baseline": {"status": "failed"}, "candidate": {"status": "passed"}},
        ]
        self.assertEqual(compare_evaluation_cases(cases), "IMPROVED")

    def test_changed_candidate_cannot_start_evaluation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = LearningEngine(root / "store")
            revision = self.package_revision(engine)
            case = self.package_case(root)
            script = engine.store.root / "candidates" / revision["revision_id"] / "scripts" / "run.py"
            script.write_text("raise RuntimeError('changed')")
            adapter = PackageAdapter()
            with self.assertRaises(EvidenceError):
                EvaluationRunner(engine, adapter, True).run(revision["revision_id"], [case])
            self.assertEqual(adapter.prompts, [])
            self.assertIsNone(engine.store.get_revision(revision["revision_id"])["eval_report_id"])

    def test_missing_package_or_hash_is_not_rebuilt_from_metadata(self) -> None:
        for missing in ("package", "hash"):
            with self.subTest(missing=missing), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                engine = LearningEngine(root / "store")
                revision = self.package_revision(engine)
                case = self.package_case(root)
                candidate = engine.store.root / "candidates" / revision["revision_id"]
                if missing == "package":
                    import shutil
                    shutil.rmtree(candidate)
                else:
                    engine.store.save_revision({**revision, "candidate_hash": None})
                adapter = PackageAdapter()
                with self.assertRaises(EvidenceError):
                    EvaluationRunner(engine, adapter, True).run(revision["revision_id"], [case])
                self.assertEqual(adapter.prompts, [])
                self.assertEqual(candidate.exists(), missing != "package")

    def test_worker_cannot_validate_a_modified_staged_package(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = LearningEngine(root / "store")
            revision = self.package_revision(engine)
            case = self.package_case(root)

            class ModifyingPackageAdapter(PackageAdapter):
                def review_command(self, prompt):
                    command = super().review_command(prompt)
                    command[2] += (
                        "if match:\n"
                        "    (package / 'scripts' / 'run.py').write_text('modified by worker')\n"
                    )
                    return command

            report = EvaluationRunner(engine, ModifyingPackageAdapter(), True).run(revision["revision_id"], [case])
            self.assertEqual(report["comparison"], "UNVERIFIABLE")
            self.assertEqual(report["cases"][0]["candidate"], {
                "status": "unknown", "error": "candidate_package_modified",
            })
            self.assertEqual(package_hash(engine.store.root / "candidates" / revision["revision_id"]), revision["candidate_hash"])

    def test_all_cases_use_one_snapshot_but_changed_candidate_is_not_attached(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = LearningEngine(root / "store")
            revision = self.package_revision(engine)
            case = self.package_case(root)
            script = engine.store.root / "candidates" / revision["revision_id"] / "scripts" / "run.py"
            results = []

            class ChangingCandidateRunner(EvaluationRunner):
                def _run_case(self, package, case, timeout):
                    result = super()._run_case(package, case, timeout)
                    results.append(result)
                    script.write_text("raise RuntimeError('changed during evaluation')")
                    return result

            runner = ChangingCandidateRunner(engine, PackageAdapter(), True)
            with self.assertRaises(EvidenceError):
                runner.run(revision["revision_id"], [case, {**case, "case_id": "second-case"}])
            self.assertEqual([result["candidate"]["status"] for result in results], ["passed", "passed"])
            self.assertIsNone(engine.store.get_revision(revision["revision_id"])["eval_report_id"])
            with engine.store.read() as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM eval_reports").fetchone()[0], 0)

    def test_revision_published_during_evaluation_is_not_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = LearningEngine(root / "store")
            revision = self.package_revision(engine)
            case = self.package_case(root)

            class PublishedDuringEvaluationRunner(EvaluationRunner):
                def _run_case(self, package, case, timeout):
                    result = super()._run_case(package, case, timeout)
                    engine.store.save_revision({**revision, "status": "published"})
                    return result

            runner = PublishedDuringEvaluationRunner(engine, PackageAdapter(), True)
            with self.assertRaises(EvidenceError):
                runner.run(revision["revision_id"], [case])
            current = engine.store.get_revision(revision["revision_id"])
            self.assertEqual(current["status"], "published")
            self.assertIsNone(current["eval_report_id"])

    def test_only_candidates_can_be_evaluated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = LearningEngine(root / "store")
            revision = self.package_revision(engine)
            case = self.package_case(root)
            engine.store.save_revision({**revision, "status": "published"})
            adapter = PackageAdapter()
            with self.assertRaisesRegex(EvidenceError, "candidate"):
                EvaluationRunner(engine, adapter, True).run(revision["revision_id"], [case])
            self.assertEqual(adapter.prompts, [])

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
