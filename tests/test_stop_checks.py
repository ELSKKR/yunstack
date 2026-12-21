"""Tests for the Stop hook that runs cheap checks when Claude ends a turn (V3)."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.git_repo import TemplateRepoCase, make_repo
from hooks.stop_checks import decide, should_skip, working_tree_id

MAX_FAILURES = 3


class TestDecide(unittest.TestCase):
    def test_pass_resets_failures_and_records_green_tree(self):
        code, state, payload, stderr = decide({"session_id": "s1", "failures": 2}, "s1", "tree-a", True, "", MAX_FAILURES)
        self.assertEqual(code, 0)
        self.assertEqual(state, {"session_id": "s1", "failures": 0, "last_green_tree": "tree-a"})
        self.assertIsNone(payload)
        self.assertEqual(stderr, "")

    def test_first_failure_blocks_with_output(self):
        code, state, payload, stderr = decide({}, "s1", "tree-a", False, "FAIL: test_x", MAX_FAILURES)
        self.assertEqual(code, 2)
        self.assertEqual(state["failures"], 1)
        self.assertIn(f"1/{MAX_FAILURES}", stderr)
        self.assertIn("FAIL: test_x", stderr)
        self.assertIsNone(payload)

    def test_failure_keeps_last_green_tree(self):
        _, state, _, _ = decide({"session_id": "s1", "failures": 0, "last_green_tree": "old"}, "s1", "new", False, "x", MAX_FAILURES)
        self.assertEqual(state["last_green_tree"], "old")

    def test_failures_count_up_within_session(self):
        code, state, _, stderr = decide({"session_id": "s1", "failures": 1}, "s1", "t", False, "x", MAX_FAILURES)
        self.assertEqual((code, state["failures"]), (2, 2))
        self.assertIn(f"2/{MAX_FAILURES}", stderr)

    def test_new_session_restarts_count(self):
        code, state, _, _ = decide({"session_id": "old", "failures": 2}, "s2", "t", False, "x", MAX_FAILURES)
        self.assertEqual((code, state["failures"], state["session_id"]), (2, 1, "s2"))

    def test_max_failures_lets_claude_stop_and_tells_user(self):
        code, state, payload, stderr = decide(
            {"session_id": "s1", "failures": MAX_FAILURES - 1}, "s1", "t", False, "FAIL: test_x", MAX_FAILURES
        )
        self.assertEqual(code, 0)
        self.assertEqual(state["failures"], 0)
        self.assertIn("systemMessage", payload)
        self.assertIn(str(MAX_FAILURES), payload["systemMessage"])
        self.assertEqual(stderr, "")


    def test_limit_of_one_releases_on_first_failure(self):
        code, _, payload, _ = decide({}, "s1", "t", False, "x", 1)
        self.assertEqual(code, 0)
        self.assertIn("systemMessage", payload)


class TestShouldSkip(unittest.TestCase):
    def test_skip_only_when_tree_matches_last_green(self):
        self.assertTrue(should_skip({"last_green_tree": "abc"}, "abc"))
        self.assertFalse(should_skip({"last_green_tree": "abc"}, "def"))
        self.assertFalse(should_skip({}, "abc"))

    def _release(self, tree):
        state = {}
        for _ in range(MAX_FAILURES):
            _, state, _, _ = decide(state, "s1", tree, False, "x", MAX_FAILURES)
        return state

    def test_released_tree_is_not_blocked_again(self):
        self.assertTrue(should_skip(self._release("t"), "t"))

    def test_edit_after_release_checks_again(self):
        self.assertFalse(should_skip(self._release("t"), "t2"))

    def test_release_does_not_count_as_green(self):
        self.assertNotEqual(self._release("t").get("last_green_tree"), "t")


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


class TestWorkingTreeId(TemplateRepoCase):
    template = {"files": {".gitignore": "ignored.txt\n", "a.txt": "one\n"}}

    def setUp(self):
        super().setUp()
        self.repo = self.root

    def test_same_content_same_id(self):
        first = working_tree_id(self.repo)
        second = working_tree_id(self.repo)
        self.assertEqual(first, second)

    def test_edit_changes_id(self):
        before = working_tree_id(self.repo)
        (self.repo / "a.txt").write_text("two\n", encoding="utf-8")
        self.assertNotEqual(working_tree_id(self.repo), before)

    def test_untracked_file_changes_id(self):
        before = working_tree_id(self.repo)
        (self.repo / "new.txt").write_text("x\n", encoding="utf-8")
        self.assertNotEqual(working_tree_id(self.repo), before)

    def test_ignored_file_keeps_id(self):
        before = working_tree_id(self.repo)
        (self.repo / "ignored.txt").write_text("x\n", encoding="utf-8")
        self.assertEqual(working_tree_id(self.repo), before)

    def test_does_not_touch_real_index(self):
        (self.repo / "new.txt").write_text("x\n", encoding="utf-8")
        working_tree_id(self.repo)
        self.assertEqual(_git(self.repo, "diff", "--cached", "--name-only"), "")


HOOK = Path(__file__).resolve().parent.parent / "hooks" / "stop_checks.py"
FAILING_CHECK = "python -c \"import sys; sys.exit(1)\""
PASSING_CHECK = "python -c \"import sys; sys.exit(0)\""


class TestHookReadsConfig(TemplateRepoCase):
    template = {"files": {".gitignore": ".yunstack/state/\n"}}

    def setUp(self):
        super().setUp()
        self.repo = self.root

    def _end_turn_subprocess(self, verification_yaml):
        (self.repo / ".yunstack").mkdir(exist_ok=True)
        (self.repo / ".yunstack" / "workflow.yaml").write_text(
            "preset: personal-app\nverification:\n" + verification_yaml, encoding="utf-8"
        )
        return subprocess.run(
            [sys.executable, str(HOOK)], input='{"session_id": "s1"}', cwd=self.repo,
            env={**os.environ, "CLAUDE_PROJECT_DIR": str(self.repo)},
            capture_output=True, text=True, encoding="utf-8",
        )

    def _end_turn(self, verification_yaml):
        """Run hooks.stop_checks.main() in-process with identical stdin/stdout/stderr/exit-code contract."""
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from types import SimpleNamespace
        from unittest import mock
        from hooks import stop_checks as sc

        (self.repo / ".yunstack").mkdir(exist_ok=True)
        (self.repo / ".yunstack" / "workflow.yaml").write_text(
            "preset: personal-app\nverification:\n" + verification_yaml, encoding="utf-8"
        )
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with (
            mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": str(self.repo)}),
            mock.patch.object(sys, "stdin", io.StringIO('{"session_id": "s1"}')),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            try:
                sc.main()
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return SimpleNamespace(returncode=code, stdout=out.getvalue(), stderr=err.getvalue())

    def test_failing_check_blocks(self):
        result = self._end_turn_subprocess(f"  checks:\n    - '{FAILING_CHECK}'\n")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("1/3", result.stderr)

    def test_stop_hook_off_never_blocks(self):
        result = self._end_turn(f"  stop_hook: false\n  checks:\n    - '{FAILING_CHECK}'\n")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_max_failures_comes_from_config(self):
        result = self._end_turn(f"  max_failures: 1\n  checks:\n    - '{FAILING_CHECK}'\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("systemMessage", result.stdout)

    def test_invalid_setting_fails_clearly(self):
        result = self._end_turn(f"  max_failures: abc\n  checks:\n    - '{FAILING_CHECK}'\n")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("[FAIL]", result.stderr)
        self.assertIn("max_failures", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_unknown_preset_fails_clearly(self):
        (self.repo / ".yunstack").mkdir(exist_ok=True)
        (self.repo / ".yunstack" / "workflow.yaml").write_text("preset: no-such-preset\n", encoding="utf-8")
        result = subprocess.run(
            [sys.executable, str(HOOK)], input='{"session_id": "s1"}', cwd=self.repo,
            env={**os.environ, "CLAUDE_PROJECT_DIR": str(self.repo)},
            capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("[FAIL]", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_slow_checks_are_skipped(self):
        """verification.slow_checks run only in ship and CI, not every turn."""
        result = self._end_turn(f"  checks:\n    - '{FAILING_CHECK}'\n  slow_checks:\n    - '{FAILING_CHECK}'\n")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_no_checks_never_blocks(self):
        result = self._end_turn("  checks: []\n")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_delivery_frequency_skips_turn_checks(self):
        result = self._end_turn(f"  stop_hook_frequency: delivery\n  checks:\n    - '{FAILING_CHECK}'\n")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_related_frequency_runs_only_matching_tests_and_never_records_full_green(self):
        from tools.run_checks import last_full_green
        (self.repo / "tools").mkdir()
        (self.repo / "tests").mkdir()
        (self.repo / "tools" / "__init__.py").write_text("", encoding="utf-8")
        (self.repo / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (self.repo / "tools" / "alpha.py").write_text("VAL = 1\n", encoding="utf-8")
        (self.repo / "tests" / "test_alpha.py").write_text(
            "import unittest\nfrom tools.alpha import VAL\n"
            "class T(unittest.TestCase):\n    def test_ok(self): self.assertEqual(VAL, 1)\n",
            encoding="utf-8",
        )
        (self.repo / "tests" / "test_unrelated.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_boom(self): self.fail('should not run')\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "initial")
        # Edit tools/alpha.py -> related mode runs test_alpha (passes), skips test_unrelated (would fail)
        (self.repo / "tools" / "alpha.py").write_text("VAL = 1  # edited\n", encoding="utf-8")
        result = self._end_turn(
            "  stop_hook_frequency: related\n"
            "  checks:\n"
            "    - python -m unittest discover -s tests\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        # Partial/related check pass MUST NOT write full-green pass record
        self.assertIsNone(last_full_green(self.repo))

    def test_related_frequency_config_change_runs_lightweight_not_full_suite(self):
        from tools.run_checks import last_full_green
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (self.repo / "tests" / "test_unrelated.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_boom(self): self.fail('full suite must not run')\n",
            encoding="utf-8",
        )
        (self.repo / "tests" / "test_workflow_config.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_cfg(self): self.assertTrue(True)\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "initial")
        # Edit only a config file with no matching test -> runs lightweight config validation, NOT full suite
        (self.repo / "README.md").write_text("# updated\n", encoding="utf-8")
        result = self._end_turn(
            "  stop_hook_frequency: related\n"
            "  checks:\n"
            "    - python -m unittest discover -s tests\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNone(last_full_green(self.repo))

    def test_full_frequency_without_slow_checks_shares_full_green_record(self):
        from tools.run_checks import last_full_green, verification_tree_id
        result = self._end_turn(f"  stop_hook_frequency: full\n  checks:\n    - '{PASSING_CHECK}'\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(last_full_green(self.repo), verification_tree_id(self.repo))

    def test_full_frequency_with_slow_checks_never_records_full_green(self):
        from tools.run_checks import last_full_green
        result = self._end_turn(
            f"  stop_hook_frequency: full\n  checks:\n    - '{PASSING_CHECK}'\n    - '{FAILING_CHECK}'\n"
            f"  slow_checks:\n    - '{FAILING_CHECK}'\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNone(last_full_green(self.repo))


class TestHookWithoutGit(unittest.TestCase):
    """, review round 1 #9: no git installed, or not a repository, means there is no working tree to
 compare, so the hook still runs the checks (and blocks on a failure) instead of crashing."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)  # no git init: not a repository
        (self.root / ".yunstack").mkdir()

    def end_turn(self, check, path=None):
        (self.root / ".yunstack" / "workflow.yaml").write_text(
            f"preset: personal-app\nverification:\n  checks:\n    - '{check}'\n", encoding="utf-8")
        env = {**os.environ, "CLAUDE_PROJECT_DIR": str(self.root)}
        if path is not None:
            env["PATH"] = path
        return subprocess.run([sys.executable, str(HOOK)], input='{"session_id": "s1"}', cwd=self.root, env=env,
                              capture_output=True, text=True, encoding="utf-8")

    def test_not_a_repository_still_runs_the_checks(self):
        result = self.end_turn(FAILING_CHECK)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("1/3", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.end_turn(PASSING_CHECK).returncode, 0)

    def test_git_not_installed_still_runs_the_checks(self):
        python_only = os.path.dirname(sys.executable)
        for check, code in ((FAILING_CHECK, 2), (PASSING_CHECK, 0)):
            with self.subTest(code=code):
                result = self.end_turn(check, path=python_only)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_a_green_run_without_git_is_not_skipped_next_time(self):
        self.assertEqual(self.end_turn(PASSING_CHECK).returncode, 0)
        self.assertEqual(self.end_turn(FAILING_CHECK).returncode, 2)  # no tree id: nothing to call "unchanged"


class TestChangedFilesLeaveOutWorkspaces(unittest.TestCase):
    """The related-tests reading of the working tree leaves out .claude/worktrees/ like every other reader of
 untracked files, even when the project does not ignore that folder."""

    def test_worktree_files_are_not_changed_files(self):
        from hooks.stop_checks import changed_working_files
        with tempfile.TemporaryDirectory() as tmp:
            repo = make_repo(Path(tmp) / "p", files={"app.py": "1\n"})
            wt = repo / ".claude" / "worktrees" / "a"
            subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", "sandbox/a", str(wt)],
                           check=True, capture_output=True)
            loose = repo / ".claude" / "worktrees" / "b" / "tests"
            loose.mkdir(parents=True)
            (loose / "test_x.py").write_text("1\n", encoding="utf-8")
            (repo / "app.py").write_text("2\n", encoding="utf-8")
            try:
                self.assertEqual(changed_working_files(repo), ["app.py"])
            finally:
                subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(wt)], capture_output=True)


if __name__ == "__main__":
    unittest.main()


class TestRelatedRunnerFollowsChecks(unittest.TestCase):
    """related mode runs the related tests with the runner the whole-suite check uses."""

    def _select(self, checks):
        from hooks.stop_checks import select_checks_for_turn
        with tempfile.TemporaryDirectory() as tmp:
            repo = make_repo(Path(tmp) / "p", files={
                "tools/__init__.py": "", "tests/__init__.py": "", "tools/alpha.py": "VAL = 1\n",
                "tests/test_alpha.py": "from tools.alpha import VAL\ndef test_ok():\n    assert VAL == 1\n",
            })
            (repo / "tools" / "alpha.py").write_text("VAL = 1  # edited\n", encoding="utf-8")
            return select_checks_for_turn(repo, {"stop_hook": True, "stop_hook_frequency": "related",
                                                 "checks": checks})

    def test_pytest_suite_runs_related_tests_with_pytest(self):
        checks, full = self._select(["python -m pytest -q"])
        self.assertEqual(checks, ["python -m pytest -q tests/test_alpha.py"])
        self.assertFalse(full)

    def test_unittest_suite_keeps_unittest(self):
        checks, _ = self._select(["python -m unittest discover -s tests"])
        self.assertEqual(checks, ["python -m unittest tests.test_alpha"])
