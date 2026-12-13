"""Claude Code PreToolUse hook: stop dangerous shell commands before they run (rules).

Each `.yunstack/workflow.yaml` `safety_hooks.rules` entry is block / ask / off per mode (`.yunstack/state.json`:
default, sleep, limit; sleep turns ask into block). The rules:
- `push_main`: a push to `git.main_branch`, main or master (the setting adds a branch, never unprotects one);
 `push_blocked_branch`: to a `blocked_branches` branch; `push_other`: to any other branch;
 `force_push_protected`: a force push to one of those main branches or a blocked branch;
- `push_blocked_remote`: a push to a `blocked_remotes` remote; `delete_branch`: git branch -d / -D;
- `destructive_rm`: a recursive delete that reaches the repo root or a parent of it, the home folder or `.git`;
- `protected_paths`: any command that deletes or rewrites a `protected_paths` entry;
- `publish`: gh release, npm / pnpm / yarn publish, twine upload, cargo publish, docker push, gem push;
- `outbound_write`: other writes that leave the machine (gh comments and PRs, gh api writes, curl / wget /
 Invoke-WebRequest sending data, git send-email);
- `safety_hooks.custom`: any command whose text contains `match`.
The old switches `block_direct_push_main`, `block_destructive_rm`, `block_upstream_push` still work.

Reads the hook JSON on stdin (tool_name Bash or PowerShell, tool_input.command). To block it exits 2 with the reason
on stderr, which Claude Code hands to Claude; to ask it exits 0 with a `permissionDecision: "ask"` JSON on stdout, so
Claude Code shows the user a confirm prompt (https://code.claude.com/docs/en/hooks, PreToolUse decision control).
Block wins over ask. When unsure it blocks: quoted
text is not a command, but `bash -c`, `$(...)`, `eval`, `cmd /c` and `pwsh -Command` are read inside; a target it
cannot resolve counts as dangerous; a broken config falls back to the strictest switches; a broken state.json or an
unknown mode counts as sleep; a crash blocks.

Usage (wired in .claude/settings.json, see templates/verification/claude-settings.json):
 python hooks/safety_guard.py # reads the hook's JSON input on stdin
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterator

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.git_cmd import GIT_MISSING, git_missing, run_git, state_path
from tools.workflow_config import SAFETY_ACTIONS, SAFETY_MODES, load_workflow_config, rule_modes, safety_blocked_remotes, safety_rules

SHELL_TOOLS = {"Bash": "bash", "PowerShell": "powershell"}
ESCAPE = {"bash": "\\", "powershell": "`", "cmd": "^"}
STRICT = {
    "block_direct_push_main": True, "block_destructive_rm": True, "block_upstream_push": True,
    "blocked_remotes": [], "blocked_branches": [], "protected_paths": [".env"], "rules": {"publish": "block"},
}
MAIN_BRANCHES = {"main", "master"}  # always protected; git.main_branch joins them
WRAPPERS = {
    "sudo", "doas", "env", "command", "builtin", "exec", "nohup", "time", "nice", "timeout", "stdbuf", "xargs",
    "!", "if", "then", "else", "elif", "do", "while", "until",
}
SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
CD = {"cd", "chdir", "pushd", "set-location", "sl", "push-location"}
RM = {"rm", "unlink", "rmdir", "remove-item", "ri", "del", "erase", "rd"}
WRITE_ALL = {  # every path argument gets rewritten or moved away
    "tee", "truncate", "shred", "mv", "move", "move-item", "mi", "rename-item", "ren", "rni",
    "set-content", "add-content", "ac", "out-file", "clear-content", "clc",
}
WRITE_LAST = {"cp", "copy", "copy-item", "cpi", "install", "ln"}  # only the destination gets written
PS_VALUE_PARAMS = {"-include", "-exclude", "-filter", "-stream"}  # Remove-Item params whose value is not a path
GH_READ_ACTIONS = {"list", "view", "status", "diff", "checks", "watch", "download"}
GH_READ_COMMANDS = {"search", "help", "version", "status", "browse", "completion"}
PUBLISH = {("npm", "publish"), ("pnpm", "publish"), ("yarn", "publish"), ("twine", "upload"),
           ("docker", "push"), ("cargo", "publish"), ("gem", "push")}
WEB_PS = {"invoke-webrequest", "iwr", "invoke-restmethod", "irm"}
SAFE_METHODS = {"GET", "HEAD"}
HEREDOC_RE = re.compile(r"<<(-?)\s*(['\"]?)([^\s'\"<>;&|()]+)\2")
HOME_RE = re.compile(r"\$\{HOME\}|\$HOME\b|\$env:(?:USERPROFILE|HOME)\b|%USERPROFILE%", re.IGNORECASE)

STRICTNESS = {action: rank for rank, action in enumerate(reversed(SAFETY_ACTIONS))}  # off < ask < block
WHO_SLEEP = "（目前模式 sleep，見 .yunstack/state.json；睡覺時只准本機 commit）"
HOW_SLEEP = "先只做本機 commit，把這件事寫進待決定等人醒來；人醒來後用 python tools/state_ctl.py mode default 切回"


class Op(str):
    """Lexer operator: ';' (any command separator), '(' and ')', '>' (next word is written), '<' (next word is read)."""


#---------- lexing: text -> words and operators, honouring quotes, escapes, heredocs and $(...) ----------

def lex(text: str, shell: str) -> tuple[list[str], list[list[str]]]:
    """Return the top-level tokens and the token lists of every command substitution found inside."""
    nested: list[list[str]] = []
    tokens, _ = _lex(text, 0, shell, nested, in_sub=False)
    return tokens, nested


def _skip_heredocs(text: str, i: int, docs: list[tuple[str, bool]]) -> int:
    for delim, dash in docs:
        while i < len(text):
            j = text.find("\n", i)
            j = len(text) if j < 0 else j
            line = text[i:j].rstrip("\r")
            i = j + 1
            if (line.lstrip("\t") if dash else line) == delim:
                break
    return i


def _lex(text: str, i: int, shell: str, nested: list[list[str]], in_sub: bool) -> tuple[list[str], int]:
    tokens: list[str] = []
    word: list[str] = []
    started = False
    depth = 0
    heredocs: list[tuple[str, bool]] = []
    esc = ESCAPE[shell]
    n = len(text)

    def flush() -> None:
        nonlocal word, started
        if started:
            tokens.append("".join(word))
        word, started = [], False

    def substitute(j: int) -> int:  # text[j:] follows '$(' — lex it as its own command, return where it ends
        sub, end = _lex(text, j, shell, nested, in_sub=True)
        nested.append(sub)
        word.append("$(sub)")  # the value is unknown, so a path built from it never resolves
        return end

    def backtick(j: int) -> int:  # text[j:] follows a bash backtick
        end = text.find("`", j)
        end = n if end < 0 else end
        nested.append(_lex(text[j:end], 0, shell, nested, in_sub=False)[0])
        word.append("$(sub)")
        return end + 1

    while i < n:
        c = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if c == "'" and shell != "cmd":
            end = text.find("'", i + 1)
            end = n if end < 0 else end
            word.append(text[i + 1:end])
            started, i = True, end + 1
        elif c == '"':
            started, i = True, i + 1
            while i < n and text[i] != '"':
                ch = text[i]
                if shell == "bash" and ch == "\\" and text[i + 1:i + 2] in ('"', "\\", "$", "`"):
                    word.append(text[i + 1])
                    i += 2
                elif shell == "powershell" and ch == "`" and i + 1 < n:
                    word.append(text[i + 1])
                    i += 2
                elif shell != "cmd" and ch == "$" and text[i + 1:i + 2] == "(":
                    i = substitute(i + 2)
                elif shell == "bash" and ch == "`":
                    i = backtick(i + 1)
                else:
                    word.append(ch)
                    i += 1
            i += 1
        elif c in " \t\r":
            flush()
            i += 1
        elif c == esc:
            if nxt != "\n":
                word.append(nxt)
                started = True
            i += 2
        elif c == "#" and not started and shell != "cmd":
            end = text.find("\n", i)
            i = n if end < 0 else end
        elif c == "$" and nxt == "(" and shell != "cmd":
            started, i = True, substitute(i + 2)
        elif c == "$" and nxt == "{":
            end = text.find("}", i)
            end = n - 1 if end < 0 else end
            word.append(text[i:end + 1])
            started, i = True, end + 1
        elif c == "`" and shell == "bash":
            started, i = True, backtick(i + 1)
        elif c == "@" and shell == "powershell" and nxt in ("'", '"') and text[i + 2:i + 3] in ("\n", "\r"):
            end = text.find("\n" + nxt + "@", i + 2)  # here-string: literal text up to a line starting '@
            end = n if end < 0 else end
            word.append(text[i + 3:end])
            started, i = True, end + 3
        elif c == "(":
            flush()
            depth += 1
            tokens.append(Op("("))
            i += 1
        elif c == ")":
            flush()
            i += 1
            if in_sub and depth == 0:
                return tokens, i
            depth -= 1
            tokens.append(Op(")"))
        elif c == "{" and nxt == "}":  # find -exec... {} placeholder
            word.append("{}")
            started, i = True, i + 2
        elif c == ">":
            if started and ("".join(word) == "*" or "".join(word).isdigit()):
                word, started = [], False  # 2> or *>: a stream number, not an argument
            flush()
            j = i + 1
            while j < n and text[j] in ">|":
                j += 1
            if text[j:j + 1] == "&":  # 2>&1 duplicates a stream, writes no file
                j += 1
                while j < n and (text[j].isdigit() or text[j] == "-"):
                    j += 1
            else:
                tokens.append(Op(">"))
            i = j
        elif c == "<":
            flush()
            heredoc = HEREDOC_RE.match(text, i) if shell == "bash" and nxt == "<" and text[i + 2:i + 3] != "<" else None
            if heredoc:
                heredocs.append((heredoc.group(3), heredoc.group(1) == "-"))
                i = heredoc.end()
            elif shell == "powershell" and nxt == "#":
                end = text.find("#>", i)
                i = n if end < 0 else end + 2
            else:
                while i < n and text[i] == "<":
                    i += 1
                tokens.append(Op("<"))
        elif c in ";|&\n{}":
            flush()
            i += 1
            if c == "&" and nxt == ">":
                continue  # bash &>: the '>' comes next
            tokens.append(Op(";"))
            if c == "\n" and heredocs:
                i = _skip_heredocs(text, i, heredocs)
                heredocs = []
        else:
            word.append(c)
            started = True
            i += 1
    flush()
    return tokens, i


def _commands(tokens: list[str]) -> Iterator[Any]:
    """Yield (words, written_files) for each simple command, and the '(' / ')' operators between them."""
    words: list[str] = []
    outs: list[str] = []
    k = 0
    while k < len(tokens):
        token = tokens[k]
        if not isinstance(token, Op):
            words.append(token)
        elif token in ("<", ">"):
            if k + 1 < len(tokens) and not isinstance(tokens[k + 1], Op):
                if token == ">":
                    outs.append(tokens[k + 1])
                k += 1
        else:
            if words or outs:
                yield words, outs
            words, outs = [], []
            if token in ("(", ")"):
                yield token
        k += 1
    if words or outs:
        yield words, outs


#---------- small helpers ----------

def _prog(word: str) -> str:
    name = word.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


def _norm(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def _within(child: str, parent: str) -> bool:
    return child == parent or child.startswith(parent.rstrip(os.sep) + os.sep)


def _has_glob(word: str) -> bool:
    return any(ch in word for ch in "*?[")


def _glob_base(pattern: str) -> str:
    parts = pattern.split(os.sep)
    for k, part in enumerate(parts):
        if _has_glob(part):
            return os.sep.join(parts[:k]) or os.sep
    return pattern


def _strip_wrappers(words: list[str]) -> list[str]:
    """Drop VAR=value, sudo/env/timeout/xargs and shell keywords in front of the real program."""
    k, xargs = 0, False
    while k < len(words):
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", words[k]):
            k += 1
        elif _prog(words[k]) in WRAPPERS:
            xargs = xargs or _prog(words[k]) == "xargs"
            k += 1
            while k < len(words) and (words[k].startswith("-") or re.fullmatch(r"\d+(\.\d+)?[smhd]?", words[k])):
                k += 1
        else:
            break
    rest = words[k:]
    return rest + ["$XARGS"] if xargs and rest else rest  # xargs feeds targets nobody can see


def _is_flag(arg: str, shell: str) -> bool:
    return arg.startswith("-") or (shell == "cmd" and re.fullmatch(r"/[A-Za-z]", arg) is not None)


def _is_recursive(arg: str, shell: str) -> bool:
    low = arg.lower()
    if shell == "cmd":
        return low == "/s"
    if low == "--recursive":
        return True
    if shell == "powershell":  #-Recurse, -r, -rf; but not -Force
        return low.startswith("-r") or (re.fullmatch(r"-[a-z]{1,2}", low) is not None and "r" in low)
    return re.fullmatch(r"-[a-z]+", low) is not None and "r" in low


def _git_out(cwd: str | None, *args: str) -> str | None:
    if cwd is None:
        return None
    try:
        done = run_git(cwd, *args, timeout=10)
    except subprocess.TimeoutExpired:
        return None
    return done.stdout.strip() or None if done.returncode == 0 else None


def _toplevel(cwd: str | None) -> str | None:
    """The repository root around cwd. Without git the nearest folder holding .git stands in,
 so a recursive delete of a repository's root stays blocked."""
    if cwd is None:
        return None
    try:
        done = run_git(cwd, "rev-parse", "--show-toplevel", timeout=10)
    except subprocess.TimeoutExpired:
        return None
    if not git_missing(done):
        return done.stdout.strip() or None if done.returncode == 0 else None
    return next((str(folder) for folder in (Path(cwd), *Path(cwd).parents) if (folder / ".git").exists()), None)


#---------- the guard ----------

class Guard:
    def __init__(self, safety: dict[str, Any], mode: str, project: Path | str, home: Path | str, main_branch: str):
        self.safety = safety
        self.main_branch = main_branch
        self.main_branches = MAIN_BRANCHES | {main_branch}
        self.mode = mode
        self.rules = safety_rules(safety)
        self.project = _norm(str(project))
        self.home = _norm(str(home))
        self.protected = [(p, _norm(os.path.join(self.project, p))) for p in self._list("protected_paths")]
        self.reasons: list[str] = []  # block
        self.asks: list[str] = []

    def _on(self, rule: str) -> bool:
        return self.rules[rule][self.mode] != "off"

    def _list(self, key: str) -> list[str]:
        return [str(x) for x in (self.safety.get(key, STRICT[key]) or [])]

    def _source(self, rule: str) -> str:
        """Where the rule is set: an old switch when the config still uses one, else safety_hooks.rules.<rule>."""
        old = {"push_main": "block_direct_push_main", "destructive_rm": "block_destructive_rm"}.get(rule)
        return f".yunstack/workflow.yaml 的 safety_hooks.{old if old in self.safety else 'rules.' + rule}"

    def _hit(self, rule: str, what: str, how: str, who: str | None = None) -> None:
        self._act(self.rules[rule][self.mode], what, who or self._source(rule), how,
                  sleepy=self.rules[rule]["default"] != "block")

    def _act(self, action: str, what: str, who: str, how: str, sleepy: bool) -> None:
        if self.mode == "sleep" and sleepy:  # blocked only because nobody is awake
            who, how = who + WHO_SLEEP, HOW_SLEEP
        if action == "block":
            reason = f"{what}。誰擋的：{who}。怎麼做：{how}"
            bucket = self.reasons
        elif action == "ask":
            reason = f"{what}（{who} 設為 ask：人按允許才執行）"
            bucket = self.asks
        else:
            return
        if reason not in bucket:
            bucket.append(reason)

    def custom(self, command: str) -> None:
        for entry in self.safety.get("custom") or []:
            if isinstance(entry, dict) and entry.get("match") and str(entry["match"]) in command:
                action = rule_modes(entry.get("action"), ("off", "block"))[self.mode]
                self._act(action, f"指令含「{entry['match']}」：{entry.get('reason') or '專案自訂規則'}",
                          ".yunstack/workflow.yaml 的 safety_hooks.custom", "請人看過再自己執行，或請人改 safety_hooks.custom",
                          sleepy=False)

    def run(self, text: str, shell: str, cwd: str | None) -> None:
        tokens, nested = lex(text, shell)
        for toks in (tokens, *nested):
            stack = [cwd]
            for item in _commands(toks):
                if item == "(":
                    stack.append(stack[-1])
                elif item == ")":
                    if len(stack) > 1:
                        stack.pop()
                else:
                    stack[-1] = self._command(item[0], item[1], shell, stack[-1])

    def _resolve(self, word: str, cwd: str | None, shell: str) -> str | None:
        """Absolute, case-normalised path of `word`, or None when a variable or unknown cwd hides it."""
        path = word if shell == "bash" else word.replace("\\", "/")
        if path == "~" or path.startswith("~/"):
            path = self.home + path[1:]
        path = HOME_RE.sub(lambda _: self.home.replace("\\", "/"), path)
        if "$" in path or re.search(r"%\w+%", path):
            return None
        if os.name == "nt" and shell == "bash":
            path = re.sub(r"^/([A-Za-z])(?=/|$)", r"\1:", path)  # Git Bash /c/Users -> c:/Users
        if not (os.path.isabs(path) or re.match(r"[A-Za-z]:", path)):
            if cwd is None:
                return None
            path = os.path.join(cwd, path)
        return _norm(path)

    def _command(self, words: list[str], outs: list[str], shell: str, cwd: str | None) -> str | None:
        """Check one simple command; return the working folder after it (cd changes it, None = unknown)."""
        for target in outs:
            self._protect(target, cwd, shell, "寫入", recursive=False)
        words = _strip_wrappers(words)
        if not words:
            return cwd
        prog, args = _prog(words[0]), words[1:]
        if prog in CD:
            targets = [a for a in args if not a.startswith("-") or a == "-"]
            if not targets:
                return self.home
            return None if targets[0] == "-" else self._resolve(targets[0], cwd, shell)
        if prog in SHELLS:
            for k, arg in enumerate(args[:-1]):
                if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", arg):
                    self.run(args[k + 1], "bash", cwd)
                    break
        elif prog in ("pwsh", "powershell"):
            for k, arg in enumerate(args):
                if arg.lower().startswith("-c") and "-command".startswith(arg.lower()):
                    self.run(" ".join(args[k + 1:]), "powershell", cwd)
                    break
        elif prog == "cmd":
            for k, arg in enumerate(args):
                if arg.lower() in ("/c", "/k", "//c", "//k"):
                    self.run(" ".join(args[k + 1:]), "cmd", cwd)
                    break
        elif prog == "eval":
            self.run(" ".join(args), "bash", cwd)
        elif prog in ("invoke-expression", "iex"):
            self.run(" ".join(args), "powershell", cwd)
        elif prog == "find":
            self._find(args, shell, cwd)
        elif prog == "git":
            self._git(args, shell, cwd)
        elif prog in RM:
            self._rm(args, shell, cwd)
        elif prog in WRITE_ALL or (prog == "sed" and any(a.startswith(("-i", "--in-place")) for a in args)):
            for target in (a for a in args if not _is_flag(a, shell)):
                self._protect(target, cwd, shell, "改寫或搬走", recursive=prog in ("mv", "move", "move-item", "mi"))
        elif prog in WRITE_LAST:
            targets = [a for a in args if not _is_flag(a, shell)]
            if targets:
                self._protect(targets[-1], cwd, shell, "覆寫", recursive=False)
        self._outbound(prog, args)
        return cwd

    def _find(self, args: list[str], shell: str, cwd: str | None) -> None:
        for k, arg in enumerate(args):
            if arg in ("-exec", "-execdir", "-ok", "-okdir"):
                sub: list[str] = []
                for word in args[k + 1:]:
                    if word in (";", "+"):
                        break
                    sub.append("$FIND" if "{}" in word else word)  # find fills in targets nobody can see
                if sub:
                    self._command(sub, [], shell, cwd)

    #----- git -----

    def _git(self, args: list[str], shell: str, cwd: str | None) -> None:
        k, gcwd = 0, cwd
        while k < len(args) and args[k].startswith("-"):
            if args[k] == "-C" and k + 1 < len(args):
                gcwd = self._resolve(args[k + 1], cwd, shell)
                k += 2
            elif args[k] in ("-c", "--git-dir", "--work-tree", "--namespace", "--config-env"):
                k += 2
            else:
                k += 1
        if k >= len(args):
            return
        sub, rest = args[k], args[k + 1:]
        if sub == "push":
            self._push(rest, gcwd)
        elif sub == "branch" and any(
            a == "--delete" or (re.fullmatch(r"-[A-Za-z]+", a) and "d" in a.lower()) for a in rest
        ):
            self._hit("delete_branch", "刪分支（git branch -d）", "請人確認後自己刪")
        elif sub in ("rm", "mv"):
            for target in (a for a in rest if not a.startswith("-")):
                self._protect(target, cwd, shell, f"git {sub} 會改動", recursive=True)
        elif sub == "restore" or (sub == "checkout" and "--" in rest):
            paths = rest[rest.index("--") + 1:] if "--" in rest else [a for a in rest if not a.startswith("-")]
            for target in paths:
                self._protect(target, cwd, shell, f"git {sub} 會蓋掉", recursive=False)

    def _push(self, rest: list[str], gcwd: str | None) -> None:
        remote: str | None = None
        refspecs: list[str] = []
        force = every = False
        k = 0
        while k < len(rest):
            arg = rest[k]
            if arg in ("--repo", "-o", "--push-option", "--receive-pack", "--exec"):
                if arg == "--repo" and k + 1 < len(rest):
                    remote = rest[k + 1]
                k += 2
                continue
            if arg.startswith("--repo="):
                remote = arg.split("=", 1)[1]
            elif arg == "-f" or arg.startswith("--force"):
                force = True
            elif arg in ("--all", "--mirror", "--branches"):
                every = True
            elif re.fullmatch(r"-[A-Za-z]+", arg):
                force = force or "f" in arg
            elif arg.startswith("-"):
                pass
            elif remote is None:
                remote = arg
            else:
                refspecs.append(arg)
            k += 1

        if remote and remote in safety_blocked_remotes(self.safety):
            if remote in self._list("blocked_remotes"):
                who = self._source("push_blocked_remote") + "（清單在 safety_hooks.blocked_remotes）"
            else:  # only the old switch put it there
                who = ".yunstack/workflow.yaml 的 safety_hooks.block_upstream_push"
            if remote == "upstream":
                self._hit("push_blocked_remote", "推到 upstream（原作者的 repo）",
                          "推到自己的 fork（通常是 origin）再開 PR；送給原作者前請人看過", who)
            else:
                self._hit("push_blocked_remote", f"推到被封鎖的遠端 {remote}",
                          "推到自己的遠端（通常是 origin）；真的要推，請人自己在終端機執行", who)

        branches: list[str | None] = []
        for spec in refspecs:
            if spec.startswith("+"):
                force, spec = True, spec[1:]
            src, _, dst = spec.partition(":")
            dst = dst or src
            if dst in ("HEAD", "@"):
                dst = _git_out(gcwd, "symbolic-ref", "--short", "-q", "HEAD")
            branches.append(dst.removeprefix("refs/heads/") if dst else None)
        if every:
            branches.append(self.main_branch)  #--all / --mirror push main too
        if not refspecs and not every:
            branches.append(_git_out(gcwd, "symbolic-ref", "--short", "-q", "HEAD"))

        blocked = self._list("blocked_branches")
        direct_how = "推到功能分支再開 PR，例如 git push origin feat/xxx；真的要直推，請人自己在終端機執行"
        for branch in branches:
            if branch is None:  # could be any branch: the strictest rule it might hit decides
                candidates = ["push_main", "push_other", *(["push_blocked_branch"] if blocked else []),
                              *(["force_push_protected"] if force else [])]
                rule = max(candidates, key=lambda r: STRICTNESS[self.rules[r][self.mode]])
                self._hit(rule, "看不出這次 push 會推到哪個分支（可能是受保護的分支）",
                          "寫明遠端與分支，例如 git push origin feat/xxx")
            elif branch in self.main_branches:
                self._hit("push_main", f"直接推到受保護的分支 {branch}", direct_how)
            elif branch in blocked:
                self._hit("push_blocked_branch", f"直接推到受保護的分支 {branch}", direct_how,
                          self._source("push_blocked_branch") + "（清單在 safety_hooks.blocked_branches）")
            else:
                self._hit("push_other", f"push 到分支 {branch}", "先只做本機 commit，請人確認後再推")
            if branch in self.main_branches | set(blocked) and force:
                self._hit("force_push_protected", f"強制推送（--force 或 +）到受保護的分支 {branch}，會蓋掉遠端的 commit",
                          "改用一般 push 或開 PR；真的要強推，請人自己在終端機執行")

    #----- deletes and writes -----

    def _rm(self, args: list[str], shell: str, cwd: str | None) -> None:
        targets: list[str] = []
        skip = False
        for arg in args:
            if skip:
                skip = False
            elif shell == "powershell" and arg.lower() in PS_VALUE_PARAMS:
                skip = True
            elif not _is_flag(arg, shell):
                targets.extend(arg.split(",") if shell == "powershell" else [arg])
        recursive = any(_is_recursive(a, shell) for a in args)
        guard_rm = recursive and self._on("destructive_rm")
        if guard_rm and not targets:
            targets = ["$PIPE"]  # Remove-Item fed by a pipe: targets nobody can see
        for target in targets:
            if guard_rm:
                self._danger(target, cwd, shell)
            self._protect(target, cwd, shell, "刪除", recursive)

    def _danger(self, word: str, cwd: str | None, shell: str) -> None:
        how = "寫明要刪的子資料夾，例如 rm -rf build；真的要刪，請人自己在終端機執行"
        unresolved_how = (
            "改用展開後的字面路徑重寫刪除指令（例如先把變數展開，改寫成 rm -rf build 或明確暫存資料夾字面路徑，"
            "不要把變數或管線直接交給 rm -rf）；真的要刪，也可請人自己在終端機執行"
        )
        path = self._resolve(word, cwd, shell)
        if path is None:
            self._hit(
                "destructive_rm",
                f"遞迴刪除的目標 {word} 看不出實際路徑（含變數、管線、xargs，或先 cd 到不明位置）",
                unresolved_how,
            )
            return
        if _has_glob(word):
            path = _glob_base(path)
        roots = {self.project, *([_norm(top)] if (top := _toplevel(cwd)) else [])}
        if any(_within(root, path) for root in roots):
            self._hit("destructive_rm", f"遞迴刪除 {word} 會刪到專案根目錄或它的上層", how)
        elif _within(self.home, path):
            self._hit("destructive_rm", f"遞迴刪除 {word} 會刪到家目錄或它的上層", how)
        elif ".git" in path.split(os.sep):
            self._hit("destructive_rm", f"遞迴刪除 {word} 會刪到 .git（版本紀錄）", how)

    def _protect(self, word: str, cwd: str | None, shell: str, action: str, recursive: bool) -> None:
        path = self._resolve(word, cwd, shell)
        if path is None or not self._on("protected_paths"):
            return
        for raw, protected in self.protected:
            if _has_glob(word):
                hit = (fnmatch.fnmatchcase(protected, path) or _within(_glob_base(path), protected)
                       or (recursive and fnmatch.fnmatchcase(protected, path + os.sep + "*")))
            else:
                hit = _within(path, protected) or (recursive and _within(protected, path))
            if hit:
                self._hit("protected_paths", f"{action}受保護的路徑 {raw}（指令寫的是 {word}）",
                          "這個檔請人自己改；或請人把它從 protected_paths 拿掉")

    #----- things that leave the machine: publish, outbound_write -----

    def _outbound(self, prog: str, args: list[str]) -> None:
        what, rule = None, "outbound_write"
        if prog == "gh":
            what = self._gh(args)
            rule = "publish" if what and what.startswith("gh release") else rule
        elif prog == "curl":
            what = self._curl(args)
        elif prog == "wget" and any(a.startswith(("--post-", "--method", "--body-")) for a in args):
            what = "wget 送出資料"
        elif prog in WEB_PS:
            what = self._web_ps(prog, args)
        elif prog == "git" and args[:1] == ["send-email"]:
            what = "git send-email 寄出 patch"
        elif args and (prog, args[0]) in PUBLISH:
            what, rule = f"{prog} {args[0]}（對外發布）", "publish"
        if what:
            self._hit(rule, f"對外動作：{what}", "先只做本機的事，請人確認後自己執行")

    @staticmethod
    def _gh(args: list[str]) -> str | None:
        words = [a for a in args if not a.startswith("-")]
        if not words or words[0] in GH_READ_COMMANDS or words[:2] == ["auth", "status"]:
            return None
        if words[0] == "api":
            for k, arg in enumerate(args):
                method = args[k + 1] if arg in ("-X", "--method") and k + 1 < len(args) else None
                if arg.startswith("--method="):
                    method = arg.split("=", 1)[1]
                if (method is not None and method.upper() not in SAFE_METHODS) or arg in (
                    "-f", "-F", "--field", "--raw-field", "--input"
                ) or arg.startswith(("--field=", "--raw-field=", "--input=")):
                    return "gh api 寫入"
            return None
        if len(words) > 1 and words[1] in GH_READ_ACTIONS:
            return None
        return "gh " + " ".join(words[:2])

    @staticmethod
    def _curl(args: list[str]) -> str | None:
        for k, arg in enumerate(args):
            nxt = args[k + 1] if k + 1 < len(args) else ""
            if arg.startswith(("--data", "--form", "--json", "--upload-file")):
                return "curl 送出資料"
            method = nxt if arg == "--request" else arg.split("=", 1)[1] if arg.startswith("--request=") else None
            if re.fullmatch(r"-[A-Za-z]+.*", arg) and not arg.startswith("--"):
                for pos, ch in enumerate(arg[1:], start=1):
                    if ch in "dFT":
                        return "curl 送出資料"
                    if ch == "X":
                        method = arg[pos + 1:] or nxt
                        break
            if method is not None and method.upper() not in SAFE_METHODS:
                return f"curl {method}"
        return None

    @staticmethod
    def _web_ps(prog: str, args: list[str]) -> str | None:
        for k, arg in enumerate(args):
            low = arg.lower()
            if low.startswith(("-b", "-inf")):
                return f"{prog} 送出資料"
            if low.startswith("-me"):
                method = arg.split(":", 1)[1] if ":" in arg else (args[k + 1] if k + 1 < len(args) else "")
                if method.upper() not in SAFE_METHODS:
                    return f"{prog} {method}"
        return None


def evaluate(
    command: str, shell: str, cwd: Path | str | None, project: Path | str, safety: dict[str, Any],
    mode: str = "default", home: Path | str | None = None, main_branch: str = "main",
) -> tuple[list[str], list[str]]:
    """Return (reasons to block, reasons to ask the user) for `command`; both empty = let it run."""
    guard = Guard(safety, mode, project, home or Path.home(), main_branch)
    guard.custom(command)
    guard.run(command, shell, _norm(str(cwd)) if cwd else None)
    return guard.reasons, guard.asks


def check(
    command: str, shell: str, cwd: Path | str | None, project: Path | str, safety: dict[str, Any],
    sleeping: bool = False, home: Path | str | None = None,
) -> list[str]:
    """Return the reasons to block `command` (empty = no block; asks are left out)."""
    return evaluate(command, shell, cwd, project, safety, "sleep" if sleeping else "default", home)[0]


def load_safety(project: Path | str) -> tuple[dict[str, Any], list[str]]:
    try:
        return dict(load_workflow_config(project_root=project).get("safety_hooks") or {}), []
    except Exception as exc:  # a broken config must not switch the guard off
        return dict(STRICT), [f".yunstack/workflow.yaml 讀不到（{exc}），先用最嚴格的設定"]


def load_main_branch(project: Path | str) -> str:
    """git.main_branch; "main" when the config cannot be read (main and master stay protected anyway)."""
    try:
        return str((load_workflow_config(project_root=project).get("git") or {}).get("main_branch") or "main")
    except Exception:  # load_safety already reports the broken config
        return "main"


def load_mode(project: Path | str) -> tuple[str, list[str]]:
    """The mode in .yunstack/state.json: default when there is none, sleep when it cannot be read."""
    path = state_path(project)
    if not path.exists():
        return "default", []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:  # OSError: e.g. a folder named state.json
        return "sleep", [f".yunstack/state.json 讀不到（{exc}），先當成 sleep 模式"]
    # : any field may hold the wrong type; unwritten (absent or null) is default
    if not isinstance(data, dict):
        return "sleep", [f".yunstack/state.json 最外層不是物件（{type(data).__name__}），先當成 sleep 模式"]
    mode = data.get("mode")
    if mode is None:
        mode = {}
    if not isinstance(mode, dict):
        return "sleep", [f".yunstack/state.json 的 mode 不是設定段（{mode!r}），先當成 sleep 模式"]
    name = mode.get("name")
    if name is None:
        name = "default"
    if not isinstance(name, str) or name not in SAFETY_MODES:
        return "sleep", [f".yunstack/state.json 的模式 {name!r} 不認得，先當成 sleep 模式"]
    return name, []


def load_sleeping(project: Path | str) -> tuple[bool, list[str]]:
    mode, notes = load_mode(project)
    return mode == "sleep", notes


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    notes: list[str] = []
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        shell = SHELL_TOOLS.get(payload.get("tool_name"))
        if shell is None:
            return
        command = str((payload.get("tool_input") or {}).get("command") or "")
        project = Path(os.environ.get("CLAUDE_PROJECT_DIR") or payload.get("cwd") or Path.cwd())
        safety, notes = load_safety(project)
        mode, mode_notes = load_mode(project)
        notes += mode_notes
        reasons, asks = evaluate(command, shell, payload.get("cwd") or project, project, safety, mode,
                                 main_branch=load_main_branch(project))
    except Exception as exc:  # fail closed: a broken guard must not wave commands through
        reasons, asks = [f"safety_guard 自己出錯（{type(exc).__name__}: {exc}），先擋下。誰擋的：hooks/safety_guard.py。"
                         "怎麼做：修好後重試；急用時請人暫時從 .claude/settings.json 拿掉 PreToolUse 段"], []
    if (reasons or asks) and shutil.which("git") is None:
        notes.append(f"{GIT_MISSING}：看不出分支或 repo 根目錄的規則照最嚴格的處理")
    if reasons:  # block wins over ask
        lines = ["yunstack safety_guard 擋下這個指令（還沒執行）："] + [f"- {r}" for r in reasons]
        lines += [f"註：{n}" for n in notes]
        print("\n".join(lines), file=sys.stderr)
        sys.exit(2)
    if asks:
        reason = "yunstack safety_guard 要先問你：" + "；".join(asks + [f"註：{n}" for n in notes])
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "ask", "permissionDecisionReason": reason,
        }}, ensure_ascii=False))


if __name__ == "__main__":
    main()
