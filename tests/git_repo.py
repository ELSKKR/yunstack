"""The one place tests make git repositories.

make_repo builds one; TemplateRepoCase builds it once per class and gives each test a copy
(copying is far cheaper than git processes)."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


def git(root: Path | str, *args: str) -> str:
    """Run git in root; fail the test on a non-zero exit; return stdout without the trailing newline."""
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True,
                          text=True, encoding="utf-8").stdout.strip()


def make_repo(root: Path | str, *, branch: str = "main", files: dict[str, str] | None = None,
              commit: bool = True, feature: str | None = None) -> Path:
    """A repository at root with a test identity and hooks off. `files` ({path: text}) are written, then with
 `commit` committed on `branch` (an empty commit when there are none) and `feature` checked out."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q", "-b", branch)
    # No background maintenance: a detached `git maintenance` deleting its lock mid-copytree broke template copies.
    for name, value in (("user.email", "test@example.invalid"), ("user.name", "test"), ("core.hooksPath", "no-hooks"),
                        ("maintenance.auto", "false"), ("gc.auto", "0")):
        git(root, "config", name, value)
    for path, text in (files or {}).items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    if commit:
        git(root, "add", "-A")
        git(root, "commit", "-q", "--allow-empty", "-m", "base")
        if feature:
            git(root, "checkout", "-q", "-b", feature)
    return root


class TemplateRepoCase(unittest.TestCase):
    """Each test gets self.root, a copy of a repository made once per class with `template` (make_repo's
 keyword arguments)."""

    template: dict = {"commit": False}

    @classmethod
    def setUpClass(cls):
        cls._template = tempfile.TemporaryDirectory()
        cls._template_root = make_repo(Path(cls._template.name) / "repo", **cls.template)

    @classmethod
    def tearDownClass(cls):
        cls._template.cleanup()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "repo"
        shutil.copytree(self._template_root, self.root)
