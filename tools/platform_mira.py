"""Mira client for platform_ctl: every `mirasim ui-cli` call and how its answers are judged.

The CLI exits 0 for things that did not work (a bad model, an unknown conversation), so nothing here trusts the exit
code alone: an unreadable answer, an `error`, an `incomplete` turn or a conversation that does not exist raises
MiraError (a ValueError: platform_ctl prints it as [FAIL] and exits non-zero).
"""
from __future__ import annotations

import math
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import external_cli
from tools.external_cli import ExternalError, find_program, parse_json

CLI = "mirasim"
CLI_ENV = "MIRASIM_CLI"  # full path of the CLI, for a machine where it is neither on PATH nor in the home folder
HOST_ENV = "MIRASIM_HOST_PORT"  # Mira sets it in every conversation it starts
OPEN_WAIT_MS = 15000  # long enough to catch a bad model or a full account; past it the turn runs on in the background
SEND_WAIT_MS = 5000
KEY_RE = re.compile(r"[a-z0-9_-]+:\S+")  # <agent>:<id>; a registered name never has a colon
SESSION_ENV = "MIRASIM_SESSION_KEY"  # this conversation's own address
HOST_HINT = (f"不在 Mira 對話裡（沒有 {HOST_ENV}）：CLI 會另開只活一次指令的伺服器，對話會跟著消失；"
             f"請在 Mira 對話裡執行，或把 {HOST_ENV} 設成 Mira 的埠號")

Runner = Callable[..., tuple[int, str, str]]


class MiraError(ExternalError):
    pass


def find_cli(env: Mapping[str, str] | None = None, which: Callable[[str], str | None] = shutil.which,
             home: Path | None = None) -> str | None:
    """The CLI's path: MIRASIM_CLI, then PATH, then Mira's own folder in the home directory; None when nowhere.
 MIRASIM_CLI naming a missing file raises MiraError (never silently another CLI)."""
    folder = (home or Path.home()) / ".mirasim" / "bin"
    return find_program(CLI, CLI_ENV, env=os.environ if env is None else env, which=which,
                        fallbacks=[folder / f"{CLI}.exe", folder / CLI], error=MiraError)


def installed_agents(raw: str) -> list[str]:
    """Agent ids `ui-cli agents` reports as installed."""
    agents = field(parse(raw, "agents"), "agents", list, "agents")
    return [field(a, "id", str, "agents") for a in agents if field(a, "installed", bool, "agents", optional=True)]


def field(data: Any, name: str, kind: type, what: str, optional: bool = False) -> Any:
    """The only way an answer's field is read (tools/external_cli.py): a wrong type raises, so a changed or broken
    answer never passes for a normal one. optional: missing or null is allowed and comes back as None."""
    return external_cli.field(data, name, kind, f"Mira 的 {what}", optional, error=MiraError)


def parse(raw: Any, what: str) -> Any:
    return parse_json(raw, f"Mira 的 {what}", error=MiraError)


def executable() -> str:
    """The CLI to run, or MiraError when this shell cannot reach the running Mira."""
    if not os.environ.get(HOST_ENV):
        raise MiraError(HOST_HINT)
    if not (cli := find_cli()):
        raise MiraError(f"找不到 {CLI}（PATH 與家目錄的 .mirasim/bin 都沒有）：安裝 Mira，或用 {CLI_ENV} 指定完整路徑")
    return cli


# ---- commands (also what --dry-run prints) ----

def open_argv(agent: str, model: str, effort: str, cwd: str, text: str, visible: bool = False) -> list[str]:
    argv = [CLI, "ui-cli", "prompt", "--cwd", cwd, "--agent", agent, "--model", model, "--effort", effort,
            "--timeout", str(OPEN_WAIT_MS)]
    if visible:
        argv += ["--quiet", "false"]  # inside a conversation the default keeps the new one out of the user's inbox
    return [*argv, f"--text={text}"]  # with a space the CLI refuses a text that starts with `--`


def send_argv(key: str, text: str) -> list[str]:
    return [CLI, "ui-cli", "send", "--session", key, "--timeout", str(SEND_WAIT_MS), f"--text={text}"]


def row_argv(key: str) -> list[str]:
    return [CLI, "ui-cli", "sessions", "--query", key, "--scope", "global", "--full"]


def history_argv(key: str) -> list[str]:
    return [CLI, "ui-cli", "history", "--session", key, "--limit", "1"]


def watch_argv(key: str) -> list[str]:
    return [CLI, "ui-cli", "watch", "--session", key, "--seconds", "1"]


def stop_argv(key: str) -> list[str]:
    return [CLI, "ui-cli", "stop", "--session", key]


def archive_argv(key: str) -> list[str]:
    return [CLI, "ui-cli", "session", "archive", "--session", key]


# ---- calls ----

def call(runner: Runner, argv: list[str]) -> Any:
    code, out, err = runner(argv, dict(os.environ))
    if code != 0:
        raise MiraError(f"Mira 的 {argv[2]} 失敗（結束碼 {code}）：{(err or out).strip()[:300]}")
    return parse(out, argv[2])


def _failure(turn: Any, what: str) -> str | None:
    """Why a settled turn did not finish (bad model, usage limit, stopped), or None."""
    error = field(turn, "error", str, what, optional=True)
    incomplete = field(turn, "incomplete", bool, what, optional=True)
    return error or ("這一輪沒跑完就停了（incomplete）" if incomplete else None)


def _started(answer: Any, what: str) -> str:
    """The conversation a prompt/send answered for; raises when its turn already failed."""
    key = field(answer, "sessionKey", str, what)
    if not KEY_RE.fullmatch(key):
        raise MiraError(f"Mira 的 {what} 回傳非預期格式（sessionKey 不是對話位址）：{key[:200]!r}")
    if why := _failure(answer, what):
        raise MiraError(f"{key} 的這一輪失敗：{why}")
    return key


def open_session(runner: Runner, argv: list[str]) -> str:
    """Run an open_argv command; returns the new conversation's address."""
    return _started(call(runner, argv), "prompt")


def find_row(runner: Runner, key: str) -> dict[str, Any] | None:
    """The conversation's row with every field used here checked, or None when Mira does not know it."""
    rows = call(runner, row_argv(key))
    if not isinstance(rows, list):
        raise MiraError(f"Mira 的 sessions 回傳非預期格式：{str(rows)[:200]}")
    row = next((r for r in rows if field(r, "sessionKey", str, "sessions") == key), None)
    if row is not None:
        field(row, "runState", str, "sessions")
        field(row, "archived", bool, "sessions", optional=True)
        for job in field(row, "backgroundJobs", list, "sessions", optional=True) or []:
            field(job, "status", str, "sessions", optional=True)
    return row


def get_row(runner: Runner, key: str) -> dict[str, Any]:
    """Mira accepts verbs on unknown conversations (send even opens a new one), so every verb looks here first."""
    row = find_row(runner, key)
    if row is None:
        raise MiraError(f"在 Mira 找不到對話 {key}（可能已刪除或位址打錯）")
    return row


def send(runner: Runner, key: str, text: str) -> None:
    if not text.strip():
        raise MiraError("要傳的文字是空的，沒傳")
    if get_row(runner, key).get("archived"):
        raise MiraError(f"對話 {key} 已封存，沒傳；要繼續請先在 Mira 取消封存")
    if (got := _started(call(runner, send_argv(key, text)), "send")) != key:
        raise MiraError(f"傳給 {key} 卻由 {got} 回應，請到 Mira 確認")


def archive(runner: Runner, key: str, stop: bool = True) -> None:
    """Stop a running turn, then archive; the conversation stays readable. stop=False: the conversation running this
    command archives itself, and stopping its turn would end the command first."""
    row = get_row(runner, key)
    if row.get("archived"):
        return
    if stop and row.get("runState") == "running":
        field(call(runner, stop_argv(key)), "stopped", str, "stop")
    field(call(runner, archive_argv(key)), "archived", bool, "session archive")
    if not get_row(runner, key).get("archived"):
        raise MiraError(f"對話 {key} 封存後仍顯示未封存")


def status(runner: Runner, key: str) -> dict[str, Any]:
    """One look: state is running, asking (waits for a person), failed or done; with text, task and why."""
    row = get_row(runner, key)
    base = {"key": key, "archived": bool(row.get("archived")), "text": "", "task": None, "why": None}
    if row["runState"] == "running":
        answer = call(runner, watch_argv(key))
        if not isinstance(answer, dict) or "final" not in answer:
            raise MiraError(f"Mira 的 watch 回傳非預期格式（沒有 final）：{str(answer)[:200]}")
        live = field(answer, "final", dict, "watch", optional=True) or {}  # null: no snapshot yet
        asking = bool(field(live, "interactions", list, "watch", optional=True))
        return {**base, "state": "asking" if asking else "running", "text": field(live, "text", str, "watch", optional=True) or "",
                "why": "停下來等人按允許或回答問題，請到 Mira 處理" if asking else None}
    turns = field(call(runner, history_argv(key)), "turns", list, "history")
    if not turns:
        return {**base, "state": "running"}  # opened, first turn not recorded yet
    turn = turns[-1]
    base.update(text=field(turn, "text", str, "history", optional=True) or "", task=field(turn, "taskId", str, "history"))
    if why := _failure(turn, "history"):
        return {**base, "state": "failed", "why": why}
    if any(job.get("status") == "running" for job in row.get("backgroundJobs") or []):
        return {**base, "state": "running"}  # ended its turn only to wait for its own background work
    return {**base, "state": "done"}


def poll(look: Callable[[], Any], timeout: float | None, interval: float) -> Any:
    """Call `look` until it returns something other than None; None when `timeout` seconds ran out."""
    start = time.monotonic()
    while True:
        if (found := look()) is not None:
            return found
        left = math.inf if timeout is None else timeout - (time.monotonic() - start)
        if left <= 0:
            return None
        time.sleep(min(interval, left))
