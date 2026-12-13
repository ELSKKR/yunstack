"""Claude Code Stop hook: run cheap checks when Claude ends a turn (verification plan V3).

- Skips when the working tree is identical to the last all-green run, or to the tree it last gave up on.
- On failure, exits 2 so Claude keeps working and sees the tail of the failing output.
- After verification.max_failures failures in a row in one session, lets Claude stop and tells the user,
 so a stuck loop never burns tokens forever.
- Reads verification.stop_hook / checks / max_failures from .yunstack/workflow.yaml; off or no checks = do nothing.
- verification.slow_checks are left out: they run only in ship and CI.

Usage (wired in .claude/settings.json):
 python hooks/stop_checks.py # reads the hook's JSON input on stdin
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.run_checks import STATE_FILE, fast_checks, load_verification, run_checks, working_tree_id


def decide(
    state: dict[str, Any], session_id: str, tree: str, passed: bool, output_tail: str, max_failures: int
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


def should_skip(state: dict[str, Any], tree: str) -> bool:
    return tree in (state.get("last_green_tree"), state.get("released_tree"))


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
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
    checks = fast_checks(settings)
    if not settings.get("stop_hook") or not checks:
        return
    state_path = repo / STATE_FILE
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}

    try:
        tree = working_tree_id(repo)
    except (OSError, subprocess.CalledProcessError):
        tree = None  # no git, or not a repository: nothing to compare, so run the checks
    if tree is not None and should_skip(state, tree):
        return
    passed, tail = run_checks(repo, checks, timeout=settings["check_timeout_seconds"])
    code, new_state, out_json, stderr = decide(state, session_id, tree, passed, tail, settings["max_failures"])

    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(new_state, ensure_ascii=False), encoding="utf-8")
    if out_json is not None:
        print(json.dumps(out_json, ensure_ascii=False))
    if stderr:
        print(stderr, file=sys.stderr)
    sys.exit(code)


if __name__ == "__main__":
    main()
