"""Claude Code PreToolUse + PostToolUse hook: tell Claude when a shell command changed a protected path.

hooks/safety_guard.py reads the command text, so a script that opens the file itself (`python -c`, a heredoc,
`node -e`) slips past it. Before each Bash / PowerShell command this hook hashes every `safety_hooks.protected_paths`
entry (a folder: every file under it; "missing" counts too) into .yunstack/state/protect_watch/<tool_use_id>.json;
after it, compares. A change (edited, created, deleted) comes back to Claude as a PostToolUse `decision: "block"`
with the reason (https://code.claude.com/docs/en/hooks). It only reports: an automatic restore could undo a change
the user meant to make. `safety_hooks.rules.protected_paths` off in the current mode turns it off.

Usage (wired in .claude/settings.json, see templates/verification/claude-settings.json):
  python hooks/protect_watch.py   # reads the hook's JSON input on stdin
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hooks.safety_guard import SHELL_TOOLS, load_mode, load_safety
from tools.workflow_config import safety_rules

STATE_REL = Path(".yunstack") / "state" / "protect_watch"


def snapshot(project: Path, entries: list[str]) -> dict[str, str | None]:
    """Relative path -> sha256 of its bytes, None when the entry does not exist."""
    # shortcut: hashes every file under a protected folder on every command; switch to size+mtime if a big folder slows it
    found: dict[str, str | None] = {}
    for entry in entries:
        path = project / entry
        files = sorted(p for p in path.rglob("*") if p.is_file()) if path.is_dir() else [path] if path.is_file() else []
        if not files:
            found[Path(entry).as_posix().strip("/")] = None
        for file in files:
            found[file.relative_to(project).as_posix()] = hashlib.sha256(file.read_bytes()).hexdigest()
    return found


def changes(before: dict[str, str | None], after: dict[str, str | None]) -> list[str]:
    lines = []
    for name in sorted(set(before) | set(after)):
        old, new = before.get(name), after.get(name)
        if old == new:
            continue
        how = "新建" if old is None else "被刪除" if new is None else "內容改了"
        lines.append(f"- {name}：{how}")
    return lines


def report(lines: list[str]) -> str:
    return "\n".join([
        "yunstack protect_watch：剛才的指令動到受保護的路徑（指令已經跑完，沒有自動還原）：", *lines,
        "誰查到的：hooks/protect_watch.py，依 .yunstack/workflow.yaml 的 safety_hooks.rules.protected_paths。",
        "怎麼做：停下來告訴使用者哪個檔怎麼變了，請使用者自己確認要保留還是還原（例：git diff、git status）；"
        "不要自己改回去，也不要再動這些檔。",
    ])


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stdin.reconfigure(encoding="utf-8")  # the hook JSON is UTF-8, not the locale code page
    except AttributeError:
        pass
    payload = json.loads(sys.stdin.read() or "{}")
    if payload.get("tool_name") not in SHELL_TOOLS:
        return
    project = Path(os.environ.get("CLAUDE_PROJECT_DIR") or payload.get("cwd") or Path.cwd())
    safety, _ = load_safety(project)
    mode, _ = load_mode(project)
    if safety_rules(safety)["protected_paths"][mode] == "off":
        return
    entries = [str(p) for p in safety.get("protected_paths") or []]
    # tool_use_id keeps commands that run side by side apart
    state = project / STATE_REL / f"{payload.get('tool_use_id') or 'unknown'}.json"
    if payload.get("hook_event_name") == "PreToolUse":
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(json.dumps(snapshot(project, entries)), encoding="utf-8")
        return
    if not state.exists():
        return
    before = json.loads(state.read_text(encoding="utf-8"))
    state.unlink()
    lines = changes(before, snapshot(project, entries))
    if lines:
        print(json.dumps({"decision": "block", "reason": report(lines)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
