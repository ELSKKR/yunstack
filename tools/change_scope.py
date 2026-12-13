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
import sys
from pathlib import Path, PurePosixPath
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.git_cmd import git_missing, run_git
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
    try:
        return _git(root, "merge-base", base, "HEAD").strip()
    except GitMissing:
        raise  # not a base problem: there is no git to ask
    except PlanError as exc:
        raise PlanError(f"找不到比對基準 {base}：{exc}") from exc


def _untracked(root: Path) -> list[str]:
    return _git(root, "ls-files", "--others", "--exclude-standard").splitlines()


def _generated(root: Path, paths: list[str]) -> set[str]:
    """Paths marked generated; deleted paths included (check-attr reads .gitattributes, not the file)."""
    if not paths:
        return set()
    marked = set()
    # check-attr reads the working tree's .gitattributes, so a new or edited one counts too
    for line in _git(root, "check-attr", "linguist-generated", "--", *paths).splitlines():
        path, _, value = line.rsplit(": ", 2)
        if value in ("set", "true"):
            marked.add(path)
    return marked | {p for p in paths if PurePosixPath(p).name in LOCK_FILES}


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


def _changed_lines(root: Path, merge_base: str, untracked: list[str], skip: set[str]) -> int:
    total = 0
    for line in _diff(root, "--numstat", merge_base).splitlines():
        added, deleted, path = line.split("\t", 2)
        if path not in skip and added != "-":  # "-" = binary
            total += int(added) + int(deleted)
    for path in untracked:
        data = (root / path).read_bytes() if path not in skip else b""
        if b"\0" not in data[:8000]:
            total += len(data.splitlines())
    return total


def branch_files(root: Path | str, base: str) -> tuple[str, list[str], list[str]]:
    """(merge base with `base`, every path the change touches sorted, the untracked ones among them)."""
    root = Path(root)
    merge_base = _merge_base(root, base)
    untracked = _untracked(root)
    files = sorted(set(_diff(root, "--name-only", merge_base).splitlines() + untracked))
    return merge_base, files, untracked


def sensitive_paths(files: list[str], review: dict[str, Any]) -> list[str]:
    return [p for p in files if any(fnmatch.fnmatchcase(p, g) for g in review["sensitive_paths"])]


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
    merge_base, files, untracked = branch_files(root, base)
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
        "changed_lines": _changed_lines(root, merge_base, untracked, generated),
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
