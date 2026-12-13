"""tools/git_cmd.py: the one way tools and hooks run git; without git it says so, no Traceback."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.git_repo import make_repo
from tools.git_cmd import GIT_MISSING, MISSING_CODE, git_missing, run_git


class GitRepoCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)


class TestRunGit(GitRepoCase):
    def test_runs_in_the_given_folder_and_returns_its_output(self):
        make_repo(self.root, commit=False)
        result = run_git(self.root, "symbolic-ref", "--short", "HEAD")
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "main"))
        self.assertFalse(git_missing(result))

    def test_non_ascii_paths_are_not_escaped(self):
        make_repo(self.root, commit=False)
        (self.root / "需求.md").write_text("x\n", encoding="utf-8")
        result = run_git(self.root, "ls-files", "--others")
        self.assertEqual(result.stdout.strip(), "需求.md")

    def test_git_failing_is_not_git_missing(self):
        result = run_git(self.root, "rev-parse", "--show-toplevel")  # not a repository
        self.assertNotEqual(result.returncode, 0)
        self.assertNotEqual(result.returncode, MISSING_CODE)
        self.assertFalse(git_missing(result))

    def test_folder_that_does_not_exist_is_a_git_failure_not_a_crash(self):
        result = run_git(self.root / "nowhere", "status")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(git_missing(result))

    def test_env_is_passed_to_git(self):
        make_repo(self.root, commit=False)
        env = {**os.environ, "GIT_INDEX_FILE": str(self.root / "other-index")}
        (self.root / "a.txt").write_text("x\n", encoding="utf-8")
        run_git(self.root, "add", "a.txt", env=env)
        self.assertTrue((self.root / "other-index").is_file())
        self.assertEqual(run_git(self.root, "diff", "--cached", "--name-only").stdout, "")


class TestGitMissing(GitRepoCase):
    def test_no_git_on_path_gives_127_and_says_so(self):
        for error in (FileNotFoundError("git"), PermissionError("git")):
            with self.subTest(error=type(error).__name__), mock.patch("tools.git_cmd.subprocess.run", side_effect=error):
                result = run_git(self.root, "status")
            self.assertEqual(result.returncode, MISSING_CODE)
            self.assertTrue(result.stderr.startswith(GIT_MISSING))
            self.assertEqual(result.stdout, "")
            self.assertTrue(git_missing(result))

    def test_a_real_run_without_git_on_path(self):
        code = "from tools.git_cmd import run_git, git_missing; r = run_git('.', 'status'); print(git_missing(r), r.returncode)"
        env = {**os.environ, "PATH": os.path.dirname(sys.executable)}  # python only, no git
        result = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parent.parent, env=env,
                                capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.stdout.strip(), f"True {MISSING_CODE}", result.stderr)

    def test_exit_127_from_git_itself_is_not_missing(self):
        fake = subprocess.CompletedProcess(["git"], MISSING_CODE, "", "fatal: something else")
        self.assertFalse(git_missing(fake))

    def test_timeout_is_not_swallowed(self):
        with mock.patch("tools.git_cmd.subprocess.run", side_effect=subprocess.TimeoutExpired("git", 1)):
            with self.assertRaises(subprocess.TimeoutExpired):
                run_git(self.root, "status", timeout=1)


class TestDetectDefaultBranch(GitRepoCase):
    def test_detects_non_git_as_none_and_reads_dot_git_head_without_git_binary(self):
        from tools.git_cmd import detect_default_branch

        self.assertIsNone(detect_default_branch(self.root))
        self.assertIsNone(detect_default_branch(self.root / "missing"))
        repo = make_repo(self.root / "repo", branch="master", commit=False)
        with mock.patch("tools.git_cmd.subprocess.run", side_effect=FileNotFoundError("git")):
            self.assertEqual(detect_default_branch(repo), "master")

    def test_detects_detached_head_falls_back_to_local_branch(self):
        from tests.git_repo import git
        from tools.git_cmd import detect_default_branch

        repo = make_repo(self.root / "repo", branch="master")
        sha = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "--detach", sha)
        self.assertEqual(detect_default_branch(repo), "master")


if __name__ == "__main__":
    unittest.main()
