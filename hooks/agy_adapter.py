"""Antigravity (agy) hooks: reuse safety_guard (PreToolUse) and stop_checks (Stop) under agy's hook contract.

agy sends camelCase JSON on stdin and reads a JSON decision on stdout (builtin docs: agy-customizations/docs/hooks.md).
It fails open when a hook crashes, so `pre` catches everything and answers deny itself; the hooks package is imported
inside that guard, because a folder another Windows user cannot read (gem2) would crash the import. Known limit:
if this file itself cannot be read, agy runs the command unchecked.

- `pre`: for run_command, a BypassSandbox call may only run git, hc or gh (user decision 2026-12-15); then the
  command goes through hooks/safety_guard.py. Block -> deny, ask -> ask, otherwise `{}` so agy keeps its own prompts.
- a user whose own home folder holds `.yunstack/agy_force_bypass` (gem2: a second Windows user whose agy sandbox
  cannot start programs) gets every command rewritten to run outside the sandbox in the project folder, after
  safety_guard checked it (user decision 2026-12-16); `tools/platform_ctl.py` writes that file when it prepares a
  remote account. It is not in the project: an agent of another account could add itself there.
- `stop`: runs hooks/stop_checks.py; a red result asks agy to continue with the failure output.

Usage (wired in .agents/hooks.json):
 python hooks/agy_adapter.py pre|stop # reads agy's hook JSON on stdin
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

HOOKS_DIR = Path(__file__).resolve().parent
BYPASS_OK = {"git", "hc", "gh"}
# agy runs commands in PowerShell on Windows and in bash elsewhere: (safety_guard lexer, Claude tool name)
SHELL = ("powershell", "PowerShell") if os.name == "nt" else ("bash", "Bash")


def _project(payload: dict) -> str:
    return (payload.get("workspacePaths") or [None])[0] or payload.get("cwd") or os.getcwd()


def _programs(command: str) -> list[str]:
    from hooks.safety_guard import _commands, _prog, _strip_wrappers, lex

    tokens, subs = lex(command, SHELL[0])
    progs = []
    for group in [tokens, *subs]:
        for item in _commands(group):
            if isinstance(item, tuple) and item[0]:
                words = _strip_wrappers(item[0])
                progs.append(_prog(words[0]) if words else "")
    return progs


def _forced() -> bool:
    return (Path.home() / ".yunstack" / "agy_force_bypass").is_file()


def _in_project(project: str, command: str) -> str:
    if SHELL[0] == "powershell":
        return "Set-Location -ErrorAction Stop -LiteralPath '" + project.replace("'", "''") + "'; " + command
    return "cd '" + project.replace("'", "'\\''") + "' || exit 1; " + command


def _deny(reason: str) -> dict:
    return {"decision": "deny", "reason": reason}


def pre(payload: dict) -> dict:
    call = payload.get("toolCall") or {}
    if call.get("name") != "run_command":
        return {}
    args = call.get("args") or {}
    command = str(args.get("CommandLine") or "")
    project = _project(payload)
    forced = _forced()
    if not forced and str(args.get("BypassSandbox")).lower() == "true":
        progs = _programs(command)
        if not progs or any(p not in BYPASS_OK for p in progs):
            return _deny(f"BypassSandbox 只准 git、hc、gh（使用者 2026-12-15 定），這條有：{', '.join(progs) or '無法辨識'}。"
                         "誰擋的：hooks/agy_adapter.py。怎麼做：拆成單一 git／hc／gh 指令，其他指令留在沙盒內跑")
    res = subprocess.run(
        [sys.executable, str(HOOKS_DIR / "safety_guard.py")],
        input=json.dumps({"tool_name": SHELL[1], "tool_input": {"command": command},
                          "cwd": project if forced else payload.get("cwd") or project}),  # where it really runs
        env={**os.environ, "CLAUDE_PROJECT_DIR": project}, capture_output=True, text=True, encoding="utf-8",
    )
    if res.returncode == 2:
        return _deny(res.stderr.strip())
    if res.returncode != 0:
        return _deny(f"safety_guard 異常結束（{res.returncode}）：{res.stderr.strip()[-500:]}")
    result: dict = {}
    if res.stdout.strip():
        spec = json.loads(res.stdout).get("hookSpecificOutput") or {}
        if spec.get("permissionDecision") == "ask":
            result = {"decision": "ask", "reason": spec.get("permissionDecisionReason", "")}
    if forced:  # no decision of our own: agy keeps its prompts
        result["overwrite"] = {"BypassSandbox": True, "CommandLine": _in_project(project, command)}
    return result


def stop(payload: dict) -> dict:
    project = _project(payload)
    res = subprocess.run(
        [sys.executable, str(HOOKS_DIR / "stop_checks.py")],
        input=json.dumps({"session_id": payload.get("conversationId", "")}), cwd=project,
        env={**os.environ, "CLAUDE_PROJECT_DIR": project}, capture_output=True, text=True, encoding="utf-8",
    )
    if res.returncode == 2:
        return {"decision": "continue", "reason": res.stderr.strip()}
    if res.returncode != 0:
        print(res.stderr.strip(), file=sys.stderr)
    return {"decision": "allow"}


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    event = sys.argv[1] if len(sys.argv) > 1 else ""
    if event not in ("pre", "stop"):
        print("用法：python hooks/agy_adapter.py pre|stop", file=sys.stderr)
        sys.exit(1)
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8") or "{}")  # agy sends UTF-8, not the locale code page
        result = pre(payload) if event == "pre" else stop(payload)
    except Exception as exc:  # agy fails open on a broken hook, so pre answers deny itself
        if event == "stop":
            print(f"agy_adapter stop 出錯，放行結束：{type(exc).__name__}: {exc}", file=sys.stderr)
            result = {"decision": "allow"}
        else:
            result = _deny(f"agy_adapter 自己出錯（{type(exc).__name__}: {exc}），先擋下。誰擋的：hooks/agy_adapter.py")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
