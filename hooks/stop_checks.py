"""Claude Code Stop hook: run verification checks when Claude ends a turn.

- Supports verification.stop_hook_frequency:
  - `related` (default): run only tests related to changed files; when no related test matches
    (e.g. config/docs), run lightweight checks (context lint and config validation) without falling
    back to the full suite. Never writes the shared full-green pass record.
  - `full`: run every non-slow check in verification.checks; when no slow_checks are excluded,
    shares the full-green pass record with run_checks.py and check_spec.py --stage post.
  - `delivery`: skip per-turn checks; full checks run at delivery, ship, and CI.
- Skips when the non-evidence working tree matches the last green/full-green run or the last
  released tree after verification.max_failures consecutive failures.

Usage (wired in .claude/settings.json):
 python hooks/stop_checks.py # reads the hook's JSON input on stdin
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.git_cmd import run_git, untracked_outside_workspaces
from tools.run_checks import (
    STATE_FILE,
    fast_checks,
    is_evidence_path,
    last_full_green,
    load_verification,
    record_full_green,
    run_checks,
    verification_tree_id,
    working_tree_id,
)
from tools.workflow_config import DEFAULT_STOP_HOOK_FREQUENCY

WHOLE_SUITE_RE = re.compile(
    r"(?:unittest\s+discover|parallel_unittest\.py\s+\S+|\bpytest\b(?![^\n]*test_))"
)

STEM_TO_TESTS: dict[str, tuple[str, ...]] = {
    "sandbox_worktree": ("tests.test_sandboxes",),
    "unity_check": ("tests.test_sandboxes",),
    "ui_check": ("tests.test_sandboxes",),
    "protect_sync": ("tests.test_protect",),
    "protect_watch": ("tests.test_protect",),
    "export_public": ("release.test_export_public",),
}


def decide(
    state: dict[str, Any], session_id: str, tree: str | None, passed: bool, output_tail: str, max_failures: int
) -> tuple[int, dict[str, Any], dict[str, Any] | None, str]:
    """Return (exit code, new state, JSON to print or None, stderr text)."""
    if passed:
        return 0, {"session_id": session_id, "failures": 0, "last_green_tree": tree}, None, ""

    previous = state.get("failures", 0) if state.get("session_id") == session_id else 0
    failures = previous + 1
    new_state = {"session_id": session_id, "failures": failures}
    if "last_green_tree" in state:
        new_state["last_green_tree"] = state["last_green_tree"]

    if failures >= max_failures:
        new_state["failures"] = 0
        new_state["released_tree"] = tree  # the user took over; stay quiet until the content changes
        message = (
            f"yunstack 驗證已連續失敗 {max_failures} 次，Claude 已停止重試，請人工檢查。"
            f"最後的失敗輸出：\n{output_tail}"
        )
        return 0, new_state, {"systemMessage": message}, ""

    stderr = (
        f"yunstack 驗證失敗（第 {failures}/{max_failures} 次）。請修正後再結束；"
        f"不准改預期值、刪除或跳過測試。\n{output_tail}"
    )
    return 2, new_state, None, stderr


def should_skip(state: dict[str, Any], tree: str, full_green: str | None = None) -> bool:
    return tree in (state.get("last_green_tree"), state.get("released_tree"), full_green)


def changed_working_files(repo: Path) -> list[str] | None:
    """Changed paths (staged, unstaged, untracked; or last commit when clean). None when git is unavailable."""
    status = run_git(repo, "status", "--porcelain", "-uall")
    if status.returncode != 0:
        return None
    paths: list[str] = []
    for line in status.stdout.splitlines():
        if len(line) < 4:
            continue
        raw = line[3:].strip()
        if " -> " in raw:
            raw = raw.split(" -> ", 1)[1].strip()
        raw = raw.strip('"').replace("\\", "/")
        if raw and not is_evidence_path(raw):
            paths.append(raw)
    paths = untracked_outside_workspaces(paths)
    if paths:
        return sorted(set(paths))
    diff_last = run_git(repo, "diff", "--no-renames", "--name-only", "HEAD~1..HEAD")
    if diff_last.returncode == 0:
        return sorted({p.strip().replace("\\", "/") for p in diff_last.stdout.splitlines() if p.strip() and not is_evidence_path(p.strip())})
    return []


def _test_module_exists(repo: Path, dotted: str) -> bool:
    return (repo / (dotted.replace(".", "/") + ".py")).is_file()


def related_test_modules(repo: Path, changed: list[str]) -> list[str]:
    """Map changed repo-relative paths to unittest dotted module names."""
    modules: list[str] = []
    for rel in changed:
        norm = rel.replace("\\", "/")
        p = Path(norm)
        parts = p.parts
        if len(parts) >= 2 and parts[0] in ("tests", "release") and p.name.startswith("test_") and p.suffix == ".py":
            mod = ".".join(p.with_suffix("").parts)
            if _test_module_exists(repo, mod) and mod not in modules:
                modules.append(mod)
            continue
        if norm.startswith("tools/panel/"):
            if _test_module_exists(repo, "tests.test_settings_panel") and "tests.test_settings_panel" not in modules:
                modules.append("tests.test_settings_panel")
            continue
        if norm.startswith("templates/sandboxes/"):
            if _test_module_exists(repo, "tests.test_sandboxes") and "tests.test_sandboxes" not in modules:
                modules.append("tests.test_sandboxes")
            continue
        stem = p.stem
        if stem in STEM_TO_TESTS:
            for mod in STEM_TO_TESTS[stem]:
                if _test_module_exists(repo, mod) and mod not in modules:
                    modules.append(mod)
            continue
        if p.suffix in (".py", ".ps1", ".sh"):
            direct = f"tests.test_{stem}"
            rel_direct = f"release.test_{stem}"
            matched_direct = False
            for mod in (direct, rel_direct):
                if _test_module_exists(repo, mod):
                    if mod not in modules:
                        modules.append(mod)
                    matched_direct = True
            if not matched_direct and p.suffix == ".py" and (repo / "tests").is_dir():
                pattern = re.compile(rf"\b(?:from\s+\S*\.?{re.escape(stem)}\s+import|import\s+{re.escape(stem)})\b")
                hits = 0
                for test_file in sorted((repo / "tests").glob("test_*.py")):
                    try:
                        text = test_file.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        continue
                    if pattern.search(text):
                        mod = f"tests.{test_file.stem}"
                        if mod not in modules:
                            modules.append(mod)
                        hits += 1
                        if hits >= 3:
                            break
    return modules


def _lightweight_checks(repo: Path, other_checks: list[str]) -> list[str]:
    """Format check + config validation test used when changed files have no matching test."""
    cmds = list(other_checks)
    has_lint = any("lint_context.py" in c for c in cmds)
    if not has_lint and (repo / "tools" / "lint_context.py").is_file():
        l0 = [name for name in ("AGENTS.md", "CLAUDE.md") if (repo / name).is_file()]
        lint_cmd = "python tools/lint_context.py" + (f" {' '.join(l0)}" if l0 else "")
        cmds.append(lint_cmd)
    if (repo / "tests" / "test_workflow_config.py").is_file():
        cfg_cmd = "python -m unittest tests.test_workflow_config"
        if cfg_cmd not in cmds:
            cmds.append(cfg_cmd)
    elif (repo / "tools" / "workflow_config.py").is_file() and (repo / ".yunstack" / "workflow.yaml").is_file():
        cfg_cmd = "python tools/workflow_config.py --validate .yunstack/workflow.yaml"
        if cfg_cmd not in cmds:
            cmds.append(cfg_cmd)
    return cmds


def select_checks_for_turn(repo: Path, settings: dict[str, Any]) -> tuple[list[str], bool]:
    """Return (commands to run this turn, whether passing counts as full verification.checks)."""
    if not settings.get("stop_hook"):
        return [], False
    freq = settings.get("stop_hook_frequency", DEFAULT_STOP_HOOK_FREQUENCY)
    if freq == "delivery":
        return [], False
    all_checks = list(settings.get("checks") or [])
    checks = fast_checks(settings)
    if not checks:
        return [], False
    if freq == "full":
        is_full = len(checks) == len(all_checks) and not (settings.get("slow_checks") or [])
        return checks, is_full

    # freq == "related" (default): narrow whole-suite test commands to related tests or lightweight checks;
    # never counts as full verification.checks.
    whole_suite = [c for c in checks if WHOLE_SUITE_RE.search(c)]
    other = [c for c in checks if c not in whole_suite]
    if not whole_suite:
        return checks, False

    changed = changed_working_files(repo)
    if changed is None:
        light = _lightweight_checks(repo, other)
        return (light if light else checks), False

    related = related_test_modules(repo, changed)
    if related:
        return [*other, related_command(whole_suite, related)], False
    return _lightweight_checks(repo, other), False


PYTEST_RE = re.compile(r"\bpytest\b")


def related_command(whole_suite: list[str], modules: list[str]) -> str:
    """The related tests run with the runner the project's whole-suite check uses: a pytest project's tests may
 need its conftest.py, which unittest never loads."""
    if any(PYTEST_RE.search(command) for command in whole_suite):
        return "python -m pytest -q " + " ".join(module.replace(".", "/") + ".py" for module in modules)
    return f"python -m unittest {' '.join(modules)}"


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
        sys.stdin.reconfigure(encoding="utf-8")  # the hook JSON is UTF-8, not the locale code page
    except AttributeError:
        pass
    raw = sys.stdin.read()
    payload = json.loads(raw) if raw.strip() else {}
    session_id = str(payload.get("session_id", ""))
    repo = Path(os.environ.get("CLAUDE_PROJECT_DIR") or Path.cwd())
    try:
        settings = load_verification(repo)
    except ValueError as exc:
        # exit 1 = non-blocking error: Claude can still stop, the user sees why the hook did nothing
        print(f"[FAIL] yunstack Stop hook 沒有執行，verification 設定無效：{exc}", file=sys.stderr)
        sys.exit(1)
    checks, is_full_suite = select_checks_for_turn(repo, settings)
    if not checks:
        return
    state_path = repo / STATE_FILE
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}

    try:
        tree = verification_tree_id(repo)
    except (OSError, subprocess.CalledProcessError):
        tree = None  # no git, or not a repository: nothing to compare, so run the checks
    if tree is not None and should_skip(state, tree, full_green=last_full_green(repo)):
        return
    passed, tail = run_checks(repo, checks, timeout=settings["check_timeout_seconds"])
    code, new_state, out_json, stderr = decide(state, session_id, tree, passed, tail, settings["max_failures"])

    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(new_state, ensure_ascii=False), encoding="utf-8")
    if passed and is_full_suite and tree is not None:
        record_full_green(repo, tree)
    if out_json is not None:
        print(json.dumps(out_json, ensure_ascii=False))
    if stderr:
        print(stderr, file=sys.stderr)
    sys.exit(code)


if __name__ == "__main__":
    main()
