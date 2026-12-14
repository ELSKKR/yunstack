"""The one place tests make git repositories.

make_repo builds one; TemplateRepoCase builds it once per class and gives each test a copy
(copying is far cheaper than git processes)."""

import atexit
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

_CACHE_DIR: tempfile.TemporaryDirectory[str] | None = None
_BASE_CACHE: dict[tuple[str, bool, str | None], Path] = {}
_CACHE_SEQ = 0


def _get_cache_dir() -> Path:
    shared = os.environ.get("YUNSTACK_GIT_CACHE_DIR")
    if shared:
        p = Path(shared)
        p.mkdir(parents=True, exist_ok=True)
        return p
    global _CACHE_DIR
    if _CACHE_DIR is None:
        _CACHE_DIR = tempfile.TemporaryDirectory(prefix="yunstack-git-cache-")
        atexit.register(_CACHE_DIR.cleanup)
    return Path(_CACHE_DIR.name)


def _cache_slot_name(branch: str, empty_commit: bool, feature: str | None) -> str:
    safe_branch = re.sub(r"[^A-Za-z0-9._-]", "_", branch)
    safe_feat = re.sub(r"[^A-Za-z0-9._-]", "_", feature) if feature else "none"
    return f"base_{safe_branch}_{int(empty_commit)}_{safe_feat}"


def _cached_base(branch: str, empty_commit: bool, feature: str | None) -> Path:
    global _CACHE_SEQ
    key = (branch, empty_commit, feature)
    cached = _BASE_CACHE.get(key)
    if cached is not None and cached.is_dir():
        return cached
    cache_dir = _get_cache_dir()
    shared_mode = bool(os.environ.get("YUNSTACK_GIT_CACHE_DIR"))
    slot = cache_dir / _cache_slot_name(branch, empty_commit, feature) if shared_mode else None
    if slot is not None and (slot / ".git" / "config").is_file():
        _BASE_CACHE[key] = slot
        return slot
    if empty_commit or feature:
        init_base = _cached_base(branch, False, None)
        _CACHE_SEQ += 1
        target = Path(tempfile.mkdtemp(prefix=f"tmp_{_CACHE_SEQ}_", dir=cache_dir))
        shutil.copytree(init_base, target, dirs_exist_ok=True)
        git(target, "commit", "-q", "--allow-empty", "-m", "base")
        if feature:
            git(target, "checkout", "-q", "-b", feature)
    else:
        _CACHE_SEQ += 1
        target = Path(tempfile.mkdtemp(prefix=f"tmp_{_CACHE_SEQ}_", dir=cache_dir))
        git(target, "init", "-q", "-b", branch)
        shutil.rmtree(target / ".git" / "hooks", ignore_errors=True)  # hooksPath is no-hooks; avoid copying sample files
        # Write test config directly to .git/config instead of spawning 5 separate `git config` processes per repo.
        # No background maintenance: a detached `git maintenance` deleting its lock mid-copytree broke template copies.
        with (target / ".git" / "config").open("a", encoding="utf-8") as cfg:
            cfg.write(
                "[user]\n\temail = test@example.invalid\n\tname = test\n"
                "[core]\n\thooksPath = no-hooks\n"
                "[maintenance]\n\tauto = false\n"
                "[gc]\n\tauto = 0\n"
            )
    if slot is not None:
        try:
            target.rename(slot)
            target = slot
        except OSError:
            shutil.rmtree(target, ignore_errors=True)
            if (slot / ".git" / "config").is_file():
                target = slot
            else:
                return _cached_base(branch, empty_commit, feature)
    _BASE_CACHE[key] = target
    return target


def warm_base_cache() -> None:
    """Pre-build the two most common base git templates in YUNSTACK_GIT_CACHE_DIR before workers fan out."""
    _cached_base("main", False, None)
    _cached_base("main", True, None)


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
    if not (root / ".git").exists():
        if commit and not files:
            shutil.copytree(_cached_base(branch, True, feature), root, dirs_exist_ok=True)
            return root
        shutil.copytree(_cached_base(branch, False, None), root, dirs_exist_ok=True)
    else:
        git(root, "init", "-q", "-b", branch)
        with (root / ".git" / "config").open("a", encoding="utf-8") as cfg:
            cfg.write(
                "[user]\n\temail = test@example.invalid\n\tname = test\n"
                "[core]\n\thooksPath = no-hooks\n"
                "[maintenance]\n\tauto = false\n"
                "[gc]\n\tauto = 0\n"
            )
    for path, text in (files or {}).items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    if commit:
        if files:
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
