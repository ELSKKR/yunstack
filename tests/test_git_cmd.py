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


class TestFastGitHelpers(GitRepoCase):
    """has_dot_git, fast_git_head, and fast_ref_sha: fast local .git checks and abnormal-input safety."""

    def test_has_dot_git_for_non_git_repo_subdir_worktree_env_and_missing_path(self):
        from tests.git_repo import git
        from tools.git_cmd import has_dot_git

        with mock.patch.dict(os.environ, {}, clear=False):
            for name in ("GIT_DIR", "GIT_WORK_TREE"):
                os.environ.pop(name, None)
            self.assertFalse(has_dot_git(self.root))
            self.assertFalse(has_dot_git(self.root / "no-such-dir" / "file.py"))

            repo = make_repo(self.root / "repo", branch="main")
            sub = repo / "a" / "b"
            sub.mkdir(parents=True)
            self.assertTrue(has_dot_git(repo))
            self.assertTrue(has_dot_git(sub))

            wt = self.root / "wt"
            git(repo, "worktree", "add", "-q", "-b", "feat/wt", str(wt))
            self.addCleanup(lambda: subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(wt)],
                                                   capture_output=True))
            self.assertTrue(has_dot_git(wt))

        with mock.patch.dict(os.environ, {"GIT_DIR": str(self.root / "fake")}, clear=False):
            self.assertTrue(has_dot_git(self.root))

    def test_fast_git_head_and_fast_ref_sha_normal_and_abnormal_inputs(self):
        from tests.git_repo import git
        from tools.git_cmd import fast_git_head, fast_ref_sha

        with mock.patch.dict(os.environ, {}, clear=False):
            for name in ("GIT_DIR", "GIT_WORK_TREE"):
                os.environ.pop(name, None)
            self.assertIsNone(fast_git_head(self.root))
            self.assertIsNone(fast_ref_sha(self.root, "main"))

            repo = make_repo(self.root / "repo", branch="main", feature="feat/demo")
            sha = git(repo, "rev-parse", "HEAD")
            self.assertEqual(fast_git_head(repo), ("feat/demo", sha.lower()))
            self.assertEqual(fast_ref_sha(repo, "feat/demo"), sha.lower())
            self.assertEqual(fast_ref_sha(repo, "main"), sha.lower())
            self.assertIsNone(fast_ref_sha(repo, "no-such-branch"))

            # Linked worktree (.git is file) -> None
            wt = self.root / "wt"
            git(repo, "worktree", "add", "-q", "-b", "feat/wt2", str(wt))
            self.addCleanup(lambda: subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(wt)],
                                                   capture_output=True))
            self.assertIsNone(fast_git_head(wt))

            # Abnormal inputs: path traversal / invalid ref name / corrupt ref file / bare repo / detached HEAD
            (repo / ".git" / "refs" / "heads" / "badsha").write_text("not-40-hex\n", encoding="utf-8")
            self.assertIsNone(fast_ref_sha(repo, "badsha"))
            self.assertIsNone(fast_ref_sha(repo, ""))
            self.assertIsNone(fast_ref_sha(repo, "bad name"))
            outside = repo / ".git" / "fake40"
            outside.write_text("a" * 40 + "\n", encoding="utf-8")
            self.assertIsNone(fast_ref_sha(repo, "../../fake40"))
            self.assertIsNone(fast_ref_sha(repo, str(outside)))

            git(repo, "checkout", "-q", "--detach", sha)
            self.assertIsNone(fast_git_head(repo))

            (repo / ".git" / "HEAD").write_text("ref: refs/heads/../../fake40\n", encoding="utf-8")
            self.assertIsNone(fast_git_head(repo))

            (repo / ".git" / "config").write_text("[core]\n\tbare = true\n", encoding="utf-8")
            (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            self.assertIsNone(fast_git_head(repo))

    def test_find_dot_git_and_has_dot_git_resolve_relative_paths_and_handle_abnormal_inputs(self):
        from tools.git_cmd import _find_dot_git, has_dot_git

        repo = make_repo(self.root / "repo", branch="main")
        sub = repo / "a" / "b"
        sub.mkdir(parents=True)
        outside = self.root / "outside"
        outside.mkdir()
        expected_dot_git = (repo / ".git").resolve()

        orig_cwd = os.getcwd()
        with mock.patch.dict(os.environ, {}, clear=False):
            for name in ("GIT_DIR", "GIT_WORK_TREE"):
                os.environ.pop(name, None)
            try:
                os.chdir(sub)
                self.assertEqual(_find_dot_git(Path(".")), expected_dot_git)
                self.assertTrue(has_dot_git("."))
                self.assertTrue(has_dot_git(Path(".")))

                os.chdir(repo)
                self.assertEqual(_find_dot_git(Path("a/b")), expected_dot_git)
                self.assertTrue(has_dot_git("a/b"))
                self.assertEqual(_find_dot_git(Path("a/b/missing/file.py")), expected_dot_git)
                self.assertTrue(has_dot_git("a/b/missing/file.py"))

                os.chdir(outside)
                self.assertIsNone(_find_dot_git(Path(".")))
                self.assertFalse(has_dot_git("."))

                # Abnormal inputs: invalid/unresolvable path must return None / False without crashing
                self.assertIsNone(_find_dot_git(Path("bad\x00path")))
                self.assertFalse(has_dot_git("bad\x00path"))
                with mock.patch.object(Path, "resolve", side_effect=OSError("symlink loop")):
                    self.assertIsNone(_find_dot_git(Path(".")))
                    self.assertFalse(has_dot_git("."))
            finally:
                os.chdir(orig_cwd)


class TestGitCmdCommitCli(unittest.TestCase):
    """CLI `git_cmd.py commit` accepts git commit flags directly (e.g. `-m "hello"`) without needing `--`."""

    def test_commit_subcommand_accepts_git_flags_without_double_dash(self):
        import io
        import contextlib
        from unittest import mock
        from tools import git_cmd

        captured: list[tuple] = []

        def fake_commit(repo, *commit_args, max_retries=3, delay_seconds=0.25):
            captured.append((repo, commit_args, max_retries, delay_seconds))
            return subprocess.CompletedProcess(["git", "commit", *commit_args], 0, "[main 1234567] hello\n", "")

        with mock.patch.object(git_cmd, "commit_with_retry", side_effect=fake_commit):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc1 = git_cmd.main(["commit", "-m", "hello"])
                rc2 = git_cmd.main(["commit", "--repo", "demo", "--retries", "5", "--delay", "0.1", "-m", "msg", "--amend"])
                rc3 = git_cmd.main(["commit", "--", "-m", "after dash"])

        self.assertEqual((rc1, rc2, rc3), (0, 0, 0))
        self.assertEqual(captured[0], (".", ("-m", "hello"), 3, 0.25))
        self.assertEqual(captured[1], ("demo", ("-m", "msg", "--amend"), 5, 0.1))
        self.assertEqual(captured[2], (".", ("-m", "after dash"), 3, 0.25))


if __name__ == "__main__":
    unittest.main()
