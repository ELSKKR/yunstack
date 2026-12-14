"""The one way yunstack's tools and hooks run git: without git installed, or not on PATH, the
result says so (exit code 127, GIT_MISSING in stderr) instead of a FileNotFoundError Traceback."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

GIT_MISSING = "找不到 git（沒裝或不在 PATH）"
MISSING_CODE = 127  # what a shell gives for a command it cannot find
STATE_REL = Path(".yunstack") / "state.json"


def _find_dot_git(path: Path) -> Path | None:
    """Nearest ancestor holding `.git`, or None when outside any git checkout."""
    try:
        resolved = Path(path).resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    try:
        cur = resolved if resolved.is_dir() else resolved.parent
    except (OSError, ValueError):
        return None
    for folder in (cur, *cur.parents):
        dot_git = folder / ".git"
        try:
            if dot_git.exists():
                return dot_git
        except OSError:
            continue
    return None


def has_dot_git(path: Path | str) -> bool:
    """Fast local check: False when GIT_DIR/GIT_WORK_TREE are unset and no ancestor has `.git`."""
    if os.environ.get("GIT_DIR") or os.environ.get("GIT_WORK_TREE"):
        return True
    try:
        resolved = Path(path).resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    return _find_dot_git(resolved) is not None


def _is_hex40(text: str) -> bool:
    return len(text) == 40 and all(ch in "0123456789abcdefABCDEF" for ch in text)


def _safe_head_ref_file(dot_git: Path, ref: str) -> Path | None:
    """Resolve `.git/refs/heads/<ref>` only when `ref` stays strictly inside `refs/heads`."""
    if not _valid_branch_name(ref) or "\\" in ref or ref.startswith("/"):
        return None
    parts = ref.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return None
    heads_dir = dot_git / "refs" / "heads"
    ref_file = heads_dir.joinpath(*parts)
    try:
        if not ref_file.is_file() or not ref_file.resolve().is_relative_to(heads_dir.resolve()):
            return None
    except OSError:
        return None
    return ref_file


def fast_git_head(path: Path | str) -> tuple[str, str] | None:
    """Return `(branch, head_sha)` directly from `.git` for a non-bare main checkout root, or None to fall back."""
    if os.environ.get("GIT_DIR") or os.environ.get("GIT_WORK_TREE"):
        return None
    dot_git = Path(path) / ".git"
    if not dot_git.is_dir():
        return None
    try:
        cfg_text = (dot_git / "config").read_text(encoding="utf-8", errors="replace")
        if "bare = true" in cfg_text.lower():
            return None
        head = (dot_git / "HEAD").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    prefix = "ref: refs/heads/"
    if not head.startswith(prefix):
        return None
    branch = head[len(prefix):].strip()
    ref_file = _safe_head_ref_file(dot_git, branch)
    if ref_file is None:
        return None
    try:
        sha = ref_file.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    return (branch, sha.lower()) if _is_hex40(sha) else None


def fast_ref_sha(path: Path | str, ref: str) -> str | None:
    """Return 40-char lowercase SHA of local branch `ref` directly from `.git/refs/heads/`, or None."""
    if os.environ.get("GIT_DIR") or os.environ.get("GIT_WORK_TREE"):
        return None
    dot_git = Path(path) / ".git"
    if not dot_git.is_dir():
        return None
    ref_file = _safe_head_ref_file(dot_git, ref)
    if ref_file is None:
        return None
    try:
        sha = ref_file.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    return sha.lower() if _is_hex40(sha) else None


def run_git(root: Path | str, *args: str, env: dict[str, str] | None = None,
            timeout: float | None = None) -> subprocess.CompletedProcess:
    command = ["git", "-C", str(root), "-c", "core.quotepath=off", *args]
    try:
        return subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              env=env, timeout=timeout)
    except OSError as exc:
        return subprocess.CompletedProcess(command, MISSING_CODE, "", f"{GIT_MISSING}：{exc}")


def git_missing(result: subprocess.CompletedProcess) -> bool:
    return result.returncode == MISSING_CODE and result.stderr.startswith(GIT_MISSING)


def main_repo(path: Path | str) -> Path | None:
    """The main repository folder when `path` is inside a linked git worktree; None for a main checkout,
 outside git, or without git."""
    folder = Path(path)
    if not folder.exists():
        return None
    if not (os.environ.get("GIT_DIR") or os.environ.get("GIT_WORK_TREE")):
        dot_git = _find_dot_git(folder)
        if dot_git is None or dot_git.is_dir():
            return None  # outside git, or a normal main checkout (linked worktrees use a `.git` file)
    result = run_git(folder, "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir")
    lines = result.stdout.splitlines()
    if result.returncode != 0 or len(lines) != 2:
        return None
    top, common = Path(lines[0]).resolve(), Path(lines[1]).resolve()
    if common.name != ".git" or common.parent == top:
        return None  # a main checkout, or a bare repository's worktree
    return common.parent


def state_path(project: Path | str) -> Path:
    """`.yunstack/state.json` for `project`: inside a linked git worktree, resolves to the main repository's
 state file so worktrees share state without creating a copy inside the worktree."""
    root = Path(project)
    if not root.exists():
        return root / STATE_REL
    if not (os.environ.get("GIT_DIR") or os.environ.get("GIT_WORK_TREE")):
        dot_git = _find_dot_git(root)
        if dot_git is None or dot_git.is_dir():
            return root / STATE_REL
    result = run_git(root, "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir")
    lines = result.stdout.splitlines()
    if result.returncode == 0 and len(lines) == 2:
        top, common = Path(lines[0]).resolve(), Path(lines[1]).resolve()
        if common.name == ".git" and common.parent != top:
            try:
                rel = root.resolve().relative_to(top)
            except ValueError:
                rel = Path(".")
            return common.parent / rel / STATE_REL
    return root / STATE_REL


def _valid_branch_name(name: str) -> bool:
    return bool(name) and "\n" not in name and "\r" not in name and not any(ch.isspace() for ch in name)


def _branch_from_dot_git(folder: Path) -> str | None:
    head_file = folder / ".git" / "HEAD"
    if not head_file.is_file():
        return None
    try:
        head = head_file.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    prefix = "ref: refs/heads/"
    if head.startswith(prefix):
        branch = head[len(prefix):].strip()
        if _valid_branch_name(branch):
            return branch
    return None


def detect_default_branch(project: Path | str) -> str | None:
    """Detect the default/current branch of a git repository (`main`, `master`, or custom); None outside git."""
    folder = Path(project)
    if not folder.is_dir():
        return None
    if not (os.environ.get("GIT_DIR") or os.environ.get("GIT_WORK_TREE")):
        dot_git = _find_dot_git(folder)
        if dot_git is None:
            return None
        if dot_git.is_dir():
            has_origin_head = (dot_git / "refs" / "remotes" / "origin" / "HEAD").is_file()
            if not has_origin_head:
                packed = dot_git / "packed-refs"
                if packed.is_file():
                    try:
                        has_origin_head = "refs/remotes/origin/HEAD" in packed.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        has_origin_head = True
            if not has_origin_head:
                branch = _branch_from_dot_git(dot_git.parent)
                if branch is not None:
                    return branch
    probe = run_git(folder, "rev-parse", "--is-inside-work-tree")
    if probe.returncode == 0 and probe.stdout.strip() == "true":
        origin_head = run_git(folder, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
        if origin_head.returncode == 0:
            raw = origin_head.stdout.strip()
            branch = raw.removeprefix("origin/")
            if _valid_branch_name(branch):
                return branch
        head_ref = run_git(folder, "symbolic-ref", "--short", "HEAD")
        if head_ref.returncode == 0:
            branch = head_ref.stdout.strip()
            if _valid_branch_name(branch):
                return branch
        branches_res = run_git(folder, "branch", "--format=%(refname:short)")
        if branches_res.returncode == 0:
            branches = [line.strip() for line in branches_res.stdout.splitlines() if _valid_branch_name(line.strip())]
            for preferred in ("main", "master"):
                if preferred in branches:
                    return preferred
            if len(branches) == 1:
                return branches[0]
        return None
    return _branch_from_dot_git(folder)
