"""tests make git repositories only through tests/git_repo.py."""

import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.git_repo import git, make_repo

TESTS = Path(__file__).resolve().parent
# `state_ctl.py init` is that tool's own subcommand, not git
STATE_CTL_INIT = re.compile(r"""run_cli\("init"|state_ctl\.py"\), "init"|state_ctl\.main\(\["init\"""")


class TestOneSharedRepoMaker(unittest.TestCase):
    def test_no_test_file_runs_git_init_itself(self):
        found = []
        for path in sorted(TESTS.glob("*.py")):
            if path.name in ("git_repo.py", Path(__file__).name):
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if re.search(r"""["']init["']""", line) and not STATE_CTL_INIT.search(line):
                    found.append(f"{path.name}:{number}: {line.strip()}")
        self.assertEqual(found, [], "改用 tests/git_repo.py 的 make_repo")

    def test_make_repo_commits_the_files_and_checks_out_the_feature_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(Path(tmp) / "r", files={"a/b.txt": "x\n"}, feature="feat/demo")
            self.assertEqual(git(root, "branch", "--show-current"), "feat/demo")
            self.assertEqual(git(root, "show", "main:a/b.txt"), "x")
            self.assertEqual(git(root, "config", "core.hooksPath"), "no-hooks")
            empty = make_repo(Path(tmp) / "e", commit=False)
            with self.assertRaises(subprocess.CalledProcessError):
                git(empty, "rev-parse", "HEAD")


if __name__ == "__main__":
    unittest.main()
