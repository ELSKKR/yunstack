"""Shared checks runner: the Stop hook, the verify Skill and CI all run verification.checks through it."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.git_repo import make_repo
from tools.run_checks import STATE_FILE, last_full_green, run_checks, working_tree_id

TOOL = Path(__file__).resolve().parent.parent / "tools" / "run_checks.py"
FAIL_SCRIPT = "python -c \"import sys; print('boom', 'here'); sys.exit(1)\""


class TestRunChecks(unittest.TestCase):
    def test_all_passing_checks_pass(self):
        self.assertEqual(run_checks(Path.cwd(), ['python -c "pass"', 'python -c "pass"']), (True, ""))

    def test_no_checks_passes(self):
        self.assertEqual(run_checks(Path.cwd(), []), (True, ""))

    def test_failure_reports_its_output_and_skips_later_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = (Path(tmp) / "ran").as_posix()
            passed, tail = run_checks(
                Path.cwd(), ['python -c "pass"', FAIL_SCRIPT, f"python -c \"open('{marker}', 'w').close()\""]
            )
            self.assertFalse(passed)
            self.assertIn("boom here", tail)
            self.assertFalse(Path(marker).exists())

    def test_python_runs_with_the_current_interpreter(self):
        me = Path(sys.executable).as_posix()
        passed, tail = run_checks(
            Path.cwd(),
            [f"python -c \"import sys, pathlib; sys.exit(0 if pathlib.Path(sys.executable).as_posix() == '{me}' else 1)\""],
        )
        self.assertTrue(passed, tail)


class TestNoTiming(unittest.TestCase):
    """ (2026-12-12): checks are not timed; only the exit code decides."""

    def test_run_checks_takes_no_budget(self):
        import inspect
        self.assertNotIn("budgets", inspect.signature(run_checks).parameters)
        self.assertNotIn("clock", inspect.signature(run_checks).parameters)


class TestCli(unittest.TestCase):
    def _run(self, checks_yaml):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".yunstack").mkdir()
            (root / ".yunstack" / "workflow.yaml").write_text(
                "preset: personal-app\nverification:\n" + checks_yaml, encoding="utf-8"
            )
            return subprocess.run(
                [sys.executable, str(TOOL)], cwd=root, capture_output=True, text=True, encoding="utf-8"
            )

    def test_lists_each_passing_check(self):
        result = self._run('  checks:\n    - python -c "pass"\n')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('[PASS] python -c "pass"', result.stdout)

    def test_failing_check_exits_1_with_its_output(self):
        result = self._run(f"  checks:\n    - '{FAIL_SCRIPT}'\n")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("[FAIL]", result.stdout)
        self.assertIn("boom here", result.stdout)

    def test_invalid_setting_fails_clearly(self):
        result = self._run("  max_failures: 0\n  checks: []\n")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("[FAIL]", result.stdout)
        self.assertIn("max_failures", result.stdout)
        self.assertNotIn("Traceback", result.stderr)

    def test_cli_reports_perf_budget_as_removed(self):
        """ + a project config still naming perf_budget is told it is gone, not silently ignored."""
        result = self._run("  checks:\n    - python -c \"pass\"\n  perf_budget:\n    - check: python -c \"pass\"\n      seconds: 90\n")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("verification.perf_budget 已拿掉", result.stdout)

    def test_empty_checks_warns_and_passes(self):
        result = self._run("  checks: []\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("[WARN]", result.stdout)


class TestCliRecordsGreen(unittest.TestCase):
    """A manual all-green run counts like a Stop hook one, so the Stop hook skips rerunning on the same tree."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = make_repo(self._tmp.name)
        (self.root / ".gitignore").write_text(".yunstack/state/\n", encoding="utf-8")
        self.state = self.root / STATE_FILE
        self.state.parent.mkdir(parents=True)
        self.state.write_text(json.dumps({"session_id": "s1", "failures": 2}), encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, check):
        (self.root / ".yunstack" / "workflow.yaml").write_text(
            f"preset: personal-app\nverification:\n  checks:\n    - '{check}'\n", encoding="utf-8"
        )
        return subprocess.run([sys.executable, str(TOOL)], cwd=self.root, capture_output=True, text=True, encoding="utf-8")

    def test_all_green_records_the_tree_and_keeps_other_state(self):
        result = self._run('python -c "pass"')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(state["last_green_tree"], working_tree_id(self.root))
        self.assertEqual((state["session_id"], state["failures"]), ("s1", 2))

    def test_without_git_runs_checks_and_says_so(self):
        """no git, nothing to mark green, but the checks still run and nothing crashes."""
        (self.root / ".yunstack" / "workflow.yaml").write_text(
            "preset: personal-app\nverification:\n  checks:\n    - python -c \"pass\"\n", encoding="utf-8")
        env = {**os.environ, "PATH": str(Path(sys.executable).parent), "PYTHONIOENCODING": "utf-8"}
        result = subprocess.run([sys.executable, str(TOOL)], cwd=self.root, capture_output=True, text=True,
                                encoding="utf-8", env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("[PASS]", result.stdout)
        self.assertIn("找不到 git", result.stdout)
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn("last_green_tree", json.loads(self.state.read_text(encoding="utf-8")))

    def test_failure_records_nothing(self):
        self._run(FAIL_SCRIPT)
        self.assertNotIn("last_green_tree", json.loads(self.state.read_text(encoding="utf-8")))
        self.assertIsNone(last_full_green(self.root))

    def test_all_green_records_the_full_run_for_check_spec(self):
        """check_spec --stage post reads this; the Stop hook (fast checks only) never writes it."""
        self.assertIsNone(last_full_green(self.root))
        result = self._run('python -c "pass"')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(last_full_green(self.root), working_tree_id(self.root))

    def test_verification_tree_id_ignores_spec_evidence_files_only(self):
        from tools.run_checks import verification_tree_id
        spec_dir = self.root / "specs" / "001-demo"
        spec_dir.mkdir(parents=True)
        (spec_dir / "spec.md").write_text("# demo\n", encoding="utf-8")
        (self.root / "app.py").write_text("x = 1\n", encoding="utf-8")
        before = verification_tree_id(self.root)
        # Updating evidence files under specs/<spec>/ must NOT change verification_tree_id
        for name in ("proof.md", "review.md", "tdd-red.md", "decisions.md"):
            (spec_dir / name).write_text("evidence updated\n", encoding="utf-8")
        self.assertEqual(verification_tree_id(self.root), before)
        # Updating non-evidence files (code, test, or spec.md) MUST invalidate it
        (self.root / "app.py").write_text("x = 2\n", encoding="utf-8")
        self.assertNotEqual(verification_tree_id(self.root), before)


class TestCliTailAndSummary(unittest.TestCase):
    """--tail N and --summary keep output compact while preserving non-zero exit codes on failure."""

    def _run_args(self, checks_yaml, *extra):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".yunstack").mkdir()
            (root / ".yunstack" / "workflow.yaml").write_text(
                "preset: personal-app\nverification:\n" + checks_yaml, encoding="utf-8"
            )
            return subprocess.run(
                [sys.executable, str(TOOL), *extra], cwd=root, capture_output=True, text=True, encoding="utf-8"
            )

    def test_tail_limits_failure_lines_and_preserves_nonzero_exit(self):
        noisy_fail = 'python -c "import sys; [print(f\'row-{i}\') for i in range(1, 11)]; sys.exit(1)"'
        res = self._run_args(f"  checks:\n    - '{noisy_fail}'\n", "--tail", "3")
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("row-10", res.stdout)
        self.assertIn("row-8", res.stdout)
        self.assertNotIn("row-1\n", res.stdout)
        self.assertNotIn("row-5\n", res.stdout)

    def test_summary_prints_compact_pass_and_preserves_fail_exit(self):
        ok_res = self._run_args('  checks:\n    - python -c "pass"\n    - python -c "print(1)"\n', "--summary")
        self.assertEqual(ok_res.returncode, 0, ok_res.stdout + ok_res.stderr)
        self.assertIn("2/2", ok_res.stdout)

        fail_res = self._run_args(f"  checks:\n    - python -c \"pass\"\n    - '{FAIL_SCRIPT}'\n", "--summary", "--tail", "2")
        self.assertEqual(fail_res.returncode, 1, fail_res.stdout + fail_res.stderr)
        self.assertIn("[FAIL]", fail_res.stdout)
        self.assertIn("2/2", fail_res.stdout)
        self.assertIn("boom here", fail_res.stdout)

    def test_invalid_tail_fails_cleanly(self):
        res = self._run_args('  checks:\n    - python -c "pass"\n', "--tail", "0")
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertNotIn("Traceback", res.stderr)


class TestTreeIdIgnoresWorkspaces(unittest.TestCase):
    def test_worktree_inside_repo_keeps_tree_id(self):
        import subprocess, tempfile
        from pathlib import Path
        from tools.run_checks import verification_tree_id, working_tree_ids
        with tempfile.TemporaryDirectory() as tmp:
            from tests.git_repo import make_repo
            r = make_repo(Path(tmp) / "p", files={"app.py": "1\n"})
            g = lambda *a: subprocess.run(["git", "-C", str(r), *a], check=True, capture_output=True, text=True)
            before, pair = verification_tree_id(r), working_tree_ids(r)
            wt = r / ".claude" / "worktrees" / "rev"
            g("worktree", "add", "-q", "-b", "sandbox/rev", str(wt))
            (r / ".claude" / "worktrees" / "loose.txt").write_text("x", encoding="utf-8")
            try:
                self.assertEqual(verification_tree_id(r), before)
                self.assertEqual(working_tree_ids(r), pair)
            finally:
                subprocess.run(["git", "-C", str(r), "worktree", "remove", "--force", str(wt)], capture_output=True)


class TestTreeIdWhenWorkspacesIgnored(unittest.TestCase):
    def test_ignored_workspaces_folder_does_not_break_tree_id(self):
        import tempfile
        from pathlib import Path
        from tests.git_repo import make_repo
        from tools.run_checks import verification_tree_id, working_tree_ids
        with tempfile.TemporaryDirectory() as tmp:
            r = make_repo(Path(tmp) / "p", files={".gitignore": ".claude/worktrees/\n", "app.py": "1\n"})
            before, pair = verification_tree_id(r), working_tree_ids(r)
            (r / ".claude" / "worktrees" / "x").mkdir(parents=True)
            (r / ".claude" / "worktrees" / "x" / "a.txt").write_text("x", encoding="utf-8")
            self.assertEqual(verification_tree_id(r), before)
            self.assertEqual(working_tree_ids(r), pair)


if __name__ == "__main__":
    unittest.main()
