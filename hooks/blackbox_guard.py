"""Claude Code PreToolUse hook for blackbox-test: the tester reads the spec, not the code.

Reads are allowed only inside the whitelist, `review.blackbox` in `.yunstack/workflow.yaml`: the spec folder
minus `hidden_files` (default proof.md, the implementer's own evidence), and the `read_allow` globs relative to the
project root (default README*, `.yunstack/workflow.yaml`). Writes are allowed only inside the spec folder
(acceptance.md, screenshots). Checked tools: Read, Write, Edit, MultiEdit, NotebookEdit, Grep, and the common
file-reading programs inside Bash / PowerShell commands (cat, head, grep, rg, Get-Content, git show...).
Glob passes: it lists names, not contents. Blocks by exiting 2 with the reason on stderr; a crash blocks too.
With `review.acceptance: code` there is no result check, so the guard lets everything through.

Wired only in the tester's own worktree, `.claude/settings.local.json` (see hooks/blackbox-hooks.json.example):
 python <yunstack>/hooks/blackbox_guard.py --spec specs/<編號-名稱> # reads the hook's JSON on stdin
"""
from __future__ import annotations

import argparse
import fnmatch
import glob
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hooks.safety_guard import SHELL_TOOLS, Op, _commands, _norm, _prog, _strip_wrappers, _within, lex
from tools.workflow_config import load_valid_config

FILE_TOOLS = {"Read": "file_path", "Write": "file_path", "Edit": "file_path", "MultiEdit": "file_path",
              "NotebookEdit": "notebook_path", "Grep": "path"}
WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
READERS = {
    "cat", "type", "head", "tail", "less", "more", "bat", "nl", "od", "xxd", "hexdump", "strings", "cut", "sort",
    "uniq", "diff", "cmp", "grep", "egrep", "fgrep", "rg", "sed", "awk", "findstr",
    "get-content", "gc", "select-string", "sls", "format-hex", "fhx",
}
GIT_READS = {"show", "diff", "blame", "grep", "log", "cat-file"}
Blackbox = dict[str, list[str]]  # review.blackbox: hidden_files, read_allow


def rule(blackbox: Blackbox) -> str:
    hidden = "、".join(blackbox["hidden_files"]) or "無"
    extra = "、".join(blackbox["read_allow"]) or "無"
    return (f"結果驗收只能讀規格資料夾（不含 {hidden}）與 {extra}；只能寫規格資料夾"
            "（清單在 .yunstack/workflow.yaml 的 review.blackbox）")


def _glob_match(rel: str, pattern: str) -> bool:
    """Case-insensitive glob on a root-relative path; * stays inside one folder, so README* is the root's only."""
    parts, wanted = rel.lower().split("/"), pattern.lower().strip("/").split("/")
    return len(parts) == len(wanted) and all(fnmatch.fnmatchcase(p, w) for p, w in zip(parts, wanted))


def _allowed(path: str, project: Path, spec: str, write: bool, blackbox: Blackbox) -> bool:
    target = _norm(path)
    name = os.path.basename(target).lower()
    if any(fnmatch.fnmatchcase(name, hidden.lower()) for hidden in blackbox["hidden_files"]):
        return False
    if _within(target, _norm(str(project / spec))):
        return True
    root = _norm(str(project))
    if write or not _within(target, root):
        return False
    rel = os.path.relpath(target, root).replace(os.sep, "/")
    return any(_glob_match(rel, pattern) for pattern in blackbox["read_allow"])


def _resolve(word: str, cwd: str, shell: str) -> str:
    path = word if shell == "bash" else word.replace("\\", "/")
    if os.name == "nt" and shell == "bash":
        path = re.sub(r"^/([A-Za-z])(?=/|$)", r"\1:", path)  # Git Bash /c/Users -> c:/Users
    return os.path.join(cwd, path)


def _shell_reason(command: str, shell: str, cwd: str, project: Path, spec: str, blackbox: Blackbox) -> str | None:
    # ponytail: best effort — cd, `< file`, python -c "open(...)" slip through; the transcript scan
    # in skills/blackbox-test is the backstop.
    tokens, nested = lex(command, shell)
    for toks in (tokens, *nested):
        for item in _commands(toks):
            if isinstance(item, Op):
                continue
            words = _strip_wrappers(item[0])
            if not words:
                continue
            prog, args = _prog(words[0]), words[1:]
            if prog == "git":
                rest = [a for k, a in enumerate(args) if not a.startswith("-") and (k == 0 or args[k - 1] not in ("-C", "-c"))]
                if rest and rest[0] in GIT_READS:
                    return f"git {rest[0]} 會讀到程式碼"
                continue
            if prog not in READERS:
                continue
            found = False
            for arg in args:
                if arg.startswith("-") or (prog == "findstr" and arg.startswith("/")):
                    continue
                if "$" in arg or re.search(r"%\w+%", arg):
                    return f"{prog} {arg}：看不出讀哪個檔"
                path = _resolve(arg, cwd, shell)
                matches = glob.glob(path) if any(ch in arg for ch in "*?[") else [path] if os.path.exists(path) else []
                for match in matches:
                    found = True
                    if os.path.isdir(match) or not _allowed(match, project, spec, False, blackbox):
                        return f"{prog} 讀 {arg}"
            recursive = prog == "rg" or (
                prog in ("grep", "egrep", "fgrep") and any(re.fullmatch(r"-[a-zA-Z]*[rR][a-zA-Z]*|--recursive", a) for a in args)
            )
            if recursive and not found:
                return f"{prog} 沒給路徑，會搜整個資料夾"
    return None


def blocked(payload: dict[str, Any], project: Path, spec: str, blackbox: Blackbox) -> str | None:
    """Why this tool call breaks the whitelist, or None when it may run."""
    tool = payload.get("tool_name")
    tool_input = payload.get("tool_input") or {}
    cwd = str(payload.get("cwd") or project)
    if tool in SHELL_TOOLS:
        return _shell_reason(str(tool_input.get("command") or ""), SHELL_TOOLS[tool], cwd, project, spec, blackbox)
    if tool not in FILE_TOOLS:
        return None
    raw = tool_input.get(FILE_TOOLS[tool]) or cwd  # Grep without a path searches the working folder
    path = os.path.join(cwd, str(raw))
    if tool == "Grep" and os.path.isdir(path):
        path = os.path.join(path, "")  # a folder is allowed only if it is the spec folder or inside it
        ok = _within(_norm(path), _norm(str(project / spec)))
    else:
        ok = _allowed(path, project, spec, tool in WRITE_TOOLS, blackbox)
    return None if ok else f"{tool} {raw}"


def main() -> None:
    try:
        sys.stderr.reconfigure(encoding="utf-8")
        sys.stdin.reconfigure(encoding="utf-8")  # the hook JSON is UTF-8, not the locale code page
    except AttributeError:
        pass
    note = ""
    try:
        parser = argparse.ArgumentParser()
        parser.add_argument("--spec", required=True)
        spec = parser.parse_args().spec
        payload = json.loads(sys.stdin.read() or "{}")
        project = Path(os.environ.get("CLAUDE_PROJECT_DIR") or payload.get("cwd") or Path.cwd())
        review = load_valid_config(project_root=project)["review"]
        if review["acceptance"] == "code":
            return  # no blackbox test in this project: nothing to guard
        note = rule(review["blackbox"])
        reason = blocked(payload, project, spec, review["blackbox"])
    except Exception as exc:  # fail closed: a broken config blocks too, since the whitelist is unknown
        reason = f"blackbox_guard 自己出錯（{type(exc).__name__}: {exc}）"
    if reason:
        print(f"yunstack blackbox_guard 擋下（還沒執行）：{reason}。{note}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
