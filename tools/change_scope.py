"""What one change touches, shared by review_plan and ship so each is decided once.

The change = committed since the merge base with <base>, uncommitted, plus untracked new files.
- sensitive: paths matching review.sensitive_paths (fnmatch from the project root: `*` also crosses folders).
 ship lists them in 「等你測」 whatever review.acceptance is; by-risk sends them to deep.
- generated: `.gitattributes` marks them `linguist-generated` (GitHub's convention), or a known lock file.
- readable_code: code or config a reviewer can read, by extension or file name (READABLE_*); generated files are not.
- changed_lines: added + deleted lines, generated and binary files left out (by-risk review.deep_over_lines).
- acceptance: review.acceptance, but result becomes both when readable_code is not empty.

Usage:
 python tools/change_scope.py <base> [--json] [--project DIR]
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import shutil
import sys
from pathlib import Path, PurePosixPath
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.git_cmd import _find_dot_git, fast_git_head, fast_ref_sha, git_missing, run_git, untracked_outside_workspaces
from tools.workflow_config import load_valid_config

# shortcut: a fixed list; a language missing here counts as "not readable code", so add it when a project needs it.
CODE_EXTENSIONS = {
    ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".vue", ".svelte", ".html", ".css", ".scss",
    ".cs", ".java", ".kt", ".swift", ".go", ".rs", ".rb", ".php", ".c", ".h", ".cpp", ".hpp", ".m",
    ".lua", ".gd", ".dart", ".sql", ".sh", ".bash", ".ps1", ".bat", ".cmd", ".gradle",
}
# Config: readable, but a fix round that changes only these sends no reviewer.
CONFIG_EXTENSIONS = {".yaml", ".yml", ".json", ".toml", ".ini", ".cfg", ".conf", ".env", ".xml", ".csproj", ".asmdef"}
READABLE_EXTENSIONS = CODE_EXTENSIONS | CONFIG_EXTENSIONS
READABLE_NAMES = {"Dockerfile", "Makefile", "Jenkinsfile", "Procfile", "Gemfile", "Rakefile"}
LOCK_FILES = {
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "uv.lock", "Pipfile.lock",
    "Cargo.lock", "Gemfile.lock", "composer.lock", "go.sum", "packages.lock.json",
}


class PlanError(Exception):
    """A problem the user fixes (config, roles.yaml, base); printed without a traceback."""


class GitMissing(PlanError):
    """git is not installed or not on PATH: no git question has an answer."""


def _git(root: Path, *args: str) -> str:
    result = run_git(root, *args)
    if git_missing(result):
        raise GitMissing(result.stderr)
    if result.returncode != 0:
        raise PlanError(f"git {' '.join(args)} 失敗：{result.stderr.strip()}")
    return result.stdout


def _diff(root: Path, *args: str) -> str:
    """git diff with rename detection off: a rename is the old path deleted plus the new one added, so renaming
 code to a doc or into the spec folder, or renaming a sensitive file, still shows the old path."""
    return _git(root, "diff", "--no-renames", "--relative", *args)


def _merge_base(root: Path, base: str) -> str:
    if shutil.which("git") is not None:
        fh = fast_git_head(root)
        if fh is not None and fast_ref_sha(root, base) == fh[1]:
            return fh[1]
    try:
        return _git(root, "merge-base", base, "HEAD").strip()
    except GitMissing:
        raise  # not a base problem: there is no git to ask
    except PlanError as exc:
        raise PlanError(f"找不到比對基準 {base}：{exc}") from exc


def _untracked(root: Path) -> list[str]:
    """Untracked new files, minus workspaces and nested repositories (git_cmd.untracked_outside_workspaces)."""
    return untracked_outside_workspaces(_git(root, "ls-files", "--others", "--exclude-standard").splitlines())


def _info_attr_has_rules(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return True
    return any(line.strip() and not line.lstrip().startswith("#") for line in lines)


def _git_dir_has_info_attrs(dot_git: Path) -> bool:
    """Check `info/attributes` under `.git` and, for linked worktrees, under the shared common git dir.
    Fails safe (True) when a `.git` file or `commondir` pointer is unreadable or malformed."""
    candidates: list[Path] = []
    if dot_git.is_dir():
        gitdir = dot_git
    elif dot_git.is_file():
        try:
            text = dot_git.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return True
        if not text.lower().startswith("gitdir:"):
            return True
        raw_target = text.split(":", 1)[1].strip()
        if not raw_target:
            return True
        target = Path(raw_target)
        gitdir = target if target.is_absolute() else (dot_git.parent / target)
        try:
            gitdir = gitdir.resolve()
        except OSError:
            return True
    else:
        return False

    candidates.append(gitdir / "info" / "attributes")
    commondir_file = gitdir / "commondir"
    if commondir_file.is_file():
        try:
            common_raw = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return True
        if not common_raw:
            return True
        common_path = Path(common_raw)
        common_dir = common_path if common_path.is_absolute() else (gitdir / common_path)
        try:
            common_dir = common_dir.resolve()
        except OSError:
            return True
        candidates.append(common_dir / "info" / "attributes")

    return any(_info_attr_has_rules(cand) for cand in candidates)


def _has_attr_files(root: Path, paths: list[str]) -> bool:
    """True when any local, repo (including linked worktree common dir), or user gitattributes file could mark `linguist-generated`."""
    if os.environ.get("GIT_DIR") or os.environ.get("GIT_WORK_TREE"):
        return True
    try:
        root = Path(root).resolve()
    except (OSError, RuntimeError, ValueError):
        return True
    if (root / ".gitattributes").is_file():
        return True
    dot_git = _find_dot_git(root)
    if dot_git is not None:
        if _git_dir_has_info_attrs(dot_git):
            return True
        repo_root = dot_git.parent
        if root != repo_root and repo_root in root.parents:
            cur_up = root.parent
            while True:
                if (cur_up / ".gitattributes").is_file():
                    return True
                if cur_up == repo_root or cur_up == cur_up.parent:
                    break
                cur_up = cur_up.parent
    checked: set[Path] = {root}
    for rel in paths:
        try:
            cur = (root / rel).resolve().parent
        except (OSError, RuntimeError, ValueError):
            return True
        while cur != root and cur not in checked and root in cur.parents:
            checked.add(cur)
            if (cur / ".gitattributes").is_file():
                return True
            cur = cur.parent
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg and (Path(xdg) / "git" / "attributes").is_file():
        return True
    home = Path.home()
    return (home / ".config" / "git" / "attributes").is_file() or (home / ".gitattributes").is_file()


def _generated(root: Path, paths: list[str]) -> set[str]:
    """Paths marked generated; deleted paths included (check-attr reads .gitattributes, not the file)."""
    if not paths:
        return set()
    lock_marked = {p for p in paths if PurePosixPath(p).name in LOCK_FILES}
    if not _has_attr_files(root, paths):
        return lock_marked
    marked = set()
    # check-attr reads the working tree's .gitattributes, so a new or edited one counts too
    for line in _git(root, "check-attr", "linguist-generated", "--", *paths).splitlines():
        path, _, value = line.rsplit(": ", 2)
        if value in ("set", "true"):
            marked.add(path)
    return marked | lock_marked


def _readable(path: str) -> bool:
    name = PurePosixPath(path).name
    return name in READABLE_NAMES or PurePosixPath(name).suffix.lower() in READABLE_EXTENSIONS


def _code(path: str) -> bool:
    return _readable(path) and PurePosixPath(path).suffix.lower() not in CONFIG_EXTENSIONS


def changed_since(root: Path | str, since: str, untracked: list[str] | None = None) -> set[str]:
    """Paths changed since commit `since`, committed or not, new or deleted (relative to the project folder).
 `untracked`: the caller's _untracked list, when it already has one (saves a git process)."""
    root = Path(root)
    if untracked is None:
        untracked = _untracked(root)
    return set(_diff(root, "--name-only", since).splitlines() + untracked)


def changed_code_since(root: Path | str, since: str, skip_folder: str, files: set[str] | None = None) -> list[str]:
    """Code (not config, docs or generated files) changed since commit `since` (or among `files`, when the caller
 already has changed_since); files under `skip_folder` (the spec's folder: documents and evidence) left out.
 For a fix round."""
    root = Path(root)
    if files is None:
        files = changed_since(root, since)
    folder = skip_folder.rstrip("/") + "/"
    code = [p for p in files if not p.startswith(folder) and _code(p)]
    generated = _generated(root, code)  # no code, no git process
    return sorted(p for p in code if p not in generated)


def _changed_lines_from_numstat(root: Path, numstat_lines: list[str], untracked: list[str], skip: set[str]) -> int:
    total = 0
    for line in numstat_lines:
        added, deleted, path = line.split("\t", 2)
        if path not in skip and added != "-":  # "-" = binary
            total += int(added) + int(deleted)
    for path in untracked:
        data = (root / path).read_bytes() if path not in skip else b""
        if b"\0" not in data[:8000]:
            total += len(data.splitlines())
    return total


def _changed_lines(root: Path, merge_base: str, untracked: list[str], skip: set[str]) -> int:
    return _changed_lines_from_numstat(root, _diff(root, "--numstat", merge_base).splitlines(), untracked, skip)


def branch_files(root: Path | str, base: str) -> tuple[str, list[str], list[str]]:
    """(merge base with `base`, every path the change touches sorted, the untracked ones among them)."""
    root = Path(root)
    merge_base = _merge_base(root, base)
    untracked = _untracked(root)
    files = sorted(set(_diff(root, "--name-only", merge_base).splitlines() + untracked))
    return merge_base, files, untracked


def repo_path(path: str) -> str:
    """a path as git lists it: forward slashes, no leading ./ (removeprefix keeps the dot of .github/)."""
    return str(path).strip().replace("\\", "/").removeprefix("./")


def sensitive_paths(files: list[str], review: dict[str, Any]) -> list[str]:
    """files matching review.sensitive_paths; globs written with \\ or a leading ./ match like the plain form."""
    globs = [repo_path(g) for g in review["sensitive_paths"]]
    return [p for p in files if any(fnmatch.fnmatchcase(repo_path(p), g) for g in globs)]


def changed_lines(root: Path | str, merge_base: str, files: list[str], untracked: list[str]) -> int:
    """Added + deleted lines, generated and binary files left out (by-risk review.deep_over_lines)."""
    root = Path(root)
    return _changed_lines(root, merge_base, untracked, _generated(root, files))


def change_scope(root: Path | str, base: str, review: dict[str, Any] | None = None) -> dict[str, Any]:
    root = Path(root)
    if review is None:
        try:
            review = load_valid_config(project_root=root)["review"]
        except (OSError, ValueError) as exc:
            raise PlanError(str(exc)) from exc
    merge_base = _merge_base(root, base)
    untracked = _untracked(root)
    numstat_lines = _diff(root, "--numstat", merge_base).splitlines()
    diff_paths = [line.split("\t", 2)[2] for line in numstat_lines]
    files = sorted(set(diff_paths + untracked))
    present = [p for p in files if (root / p).is_file()]
    generated = _generated(root, files)
    readable = [p for p in present if p not in generated and _readable(p)]
    acceptance, reason = review["acceptance"], "review.acceptance 指定"
    if acceptance == "result" and readable:
        acceptance = "both"
        reason = f"review.acceptance 是 result，但改動含可讀的程式碼或設定檔（{', '.join(readable)}），要補跑程式碼審查"
    return {
        "sensitive": sensitive_paths(files, review),
        "generated": sorted(generated),
        "readable_code": readable,
        "changed_lines": _changed_lines_from_numstat(root, numstat_lines, untracked, generated),
        "acceptance": acceptance,
        "acceptance_reason": reason,
    }


def render_text(scope: dict[str, Any]) -> str:
    return "\n".join([
        f"acceptance: {scope['acceptance']}（{scope['acceptance_reason']}）",
        "sensitive: " + (", ".join(scope["sensitive"]) or "（無）"),
        "readable_code: " + (", ".join(scope["readable_code"]) or "（無）"),
        f"changed_lines: {scope['changed_lines']}（不含自動產生的檔：{', '.join(scope['generated']) or '無'}）",
    ])


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    parser = argparse.ArgumentParser(description="這次改動碰到什麼：敏感檔、可讀程式碼、改動行數、實際驗收方式")
    parser.add_argument("base", help="比對基準分支，例 main")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--project", default=".")
    args = parser.parse_args(argv)
    try:
        scope = change_scope(Path(args.project), args.base)
    except PlanError as exc:
        print(f"[FAIL] {exc}")
        return 1
    print(json.dumps(scope, ensure_ascii=False, indent=2) if args.json else render_text(scope))
    return 0


if __name__ == "__main__":
    sys.exit(main())
