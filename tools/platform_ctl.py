"""The 7 platform actions the core uses (spawn, wait_any, read, send, broadcast, archive, rotate).

Platforms (`runtime.platform` in workflow.yaml):
- herdr: builds `hc` commands and runs them (or prints them with --dry-run).
- mira: opens Mira conversations through `mirasim ui-cli` (tools/platform_mira.py); this machine only.
- subagent: only the AI in the conversation can call the Agent tool, so every action prints
 what the main session should do instead.
- none: no helpers at all; the main session does the work itself. Every helper action fails
 saying so; rotate asks the user for a new conversation, exec runs locally.
- Optional: with .yunstack/accounts.local.yaml, herdr spawn of a claude engine first lets
 extras/multi-account pick the account (or stop, 停派); without it nothing changes.

Each action is first turned into a plan: a list of ("run", argv) and ("note", text) steps.
`execute` runs or prints the plan; tests inspect plans and inject a fake runner, never `hc`.

Usage:
 python tools/platform_ctl.py [--project DIR] [--platform herdr|mira|subagent|none] [--dry-run] <action>...
 spawn --role <崗位> --task <任務單> --worktree <資料夾> [--needs hooks|context_usage|display] [--on <機器>] [--name <名稱>] [--index N]
 wait_any --bg [--timeout <秒>] # herdr 一律背景執行
 read <位址> [--lines N]
 send <位址> <文字>
 broadcast <文字> # 送給 state.json 裡全部進行中子 session
 accept <位址> # 主 session 驗收通過後回報：照 runtime.auto_archive／auto_archive_keep 封存或保留，並從 sessions 移除
 archive <位址> # 停機保留，不刪（不看上面兩項設定）
 rotate [--handoff HANDOFF.md] # 起新主 session
 takeover # 新主在自己的分頁執行：回報已接管
 takeover <位址> [--timeout 秒] # 舊主執行：新主回報接管了沒（有 --timeout 就等到它回報）；結束碼 0 才可退出舊主；接管後照設定封存舊主自己
 capabilities [--json] [--check <能力>] # 查詢目前平台支援的能力與退路
 exec [--timeout 秒] [--on 機器] -- <指令...> # herdr 輔助：超過 600 秒改用 hc run --bg
"""
from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import json
import math
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, TextIO

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import platform_mira, state_store
from tools.git_cmd import STATE_REL, main_repo as _main_repo, run_git, state_path
from tools.session_archive import keep_reason
from tools.state_ctl import dispatch_handoff_warnings, read_timeline_events, record_timeline_event, validate_state
from tools.workflow_config import (
    ALLOWED_RUNTIME_PLATFORMS,
    ENGINES_DIR,
    ROLE_NAMES,
    load_valid_config,
    model_template,
    parse_yaml_text,
    role_choices,
    role_setting,
    validate_roles,
)

HC_EXEC_MAX_SECONDS = 600  # hc exec ends anything longer (measured 2026-12-09)
CAPABILITIES = ("hooks", "context_usage", "display")
ENGINE_KEYS = ("name", "command", "model_flag", "effort_flag", "prompt_flag", "hooks", "context_usage")
OPTIONAL_ENGINE_KEYS = ("trust_file", "autocompact_flag", "models", "model_name", "model_names", "removed_models")  # trust_file: worktree trust list
TRUST_LIST_KEY = "trustedWorkspaces"  # agy's key in its settings.json (exact paths, no parent match)
UNVERIFIED = "未驗證"
TAKEOVER_WORD = "已接管"
TAKEOVER_LABEL = "takeover=1"  # set by the new coordinator: text it prints mid-turn may be folded off the screen
DEFAULT_DONE_MARKER = "== 任務完成 =="
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
NO_PLATFORM = "none"  # runtime.platform: none
MIRA_LOCAL_ONLY = "mira 平台只在本機派工，不支援跨機器（--on）：跨機器請改用 herdr"
NO_PLATFORM_OK = ("accept", "rotate", "takeover", "exec", "capabilities")  # actions that need no helper
NO_HELPER_MSG = (
    "沒開幫手，請主 session 自己做（runtime.platform 為 none，不派工，說明見 platforms/none.md；"
    "要派工請在設定改成支援派工的平台）"
)
PLATFORM_CAPABILITIES: dict[str, dict[str, bool]] = {
    "herdr": {
        "helpers": True,
        "auto_register_sessions": True,
        "auto_rotate": True,
        "multi_account": True,
        "multi_engine": True,
        "worktree_hooks": True,
        "auth_triage": True,
        "remote_machines": True,
    },
    "mira": {
        "helpers": True,
        "auto_register_sessions": True,
        "auto_rotate": True,
        "multi_account": False,  # this means accounts.local.yaml, not read here: Mira's own "auto" picks the account
        "multi_engine": True,
        "worktree_hooks": True,
        "auth_triage": False,
        "remote_machines": False,
    },
    "subagent": {
        "helpers": True,
        "auto_register_sessions": False,
        "auto_rotate": False,
        "multi_account": False,
        "multi_engine": False,
        "worktree_hooks": False,
        "auth_triage": False,
        "remote_machines": False,
    },
    "none": {
        "helpers": False,
        "auto_register_sessions": False,
        "auto_rotate": False,
        "multi_account": False,
        "multi_engine": False,
        "worktree_hooks": False,
        "auth_triage": False,
        "remote_machines": False,
    },
}
CAPABILITY_LABELS: dict[str, str] = {
    "helpers": "派工幫手",
    "auto_register_sessions": "自動登記 sessions",
    "auto_rotate": "自動起新主換手",
    "multi_account": "多帳號派工",
    "multi_engine": "多引擎派工",
    "worktree_hooks": "獨立工作區 hook",
    "auth_triage": "認證阻塞誤報處置",
    "remote_machines": "遠端機器派工",
}
CAPABILITY_FALLBACKS: dict[str, str] = {
    "helpers": "沒開幫手，請主 session 自己做",
    "auto_register_sessions": "沒登記請手動寫進 .yunstack/state/runtime.json 的 sessions",
    "auto_rotate": "無法起新主，請使用者轉告",
    "multi_account": "須改用支援多帳號的平台才有效（支援清單見 platforms/README.md）",
    "multi_engine": "只支援預設引擎，跨引擎須改用支援多引擎的平台",
    "worktree_hooks": "改用交回後逐字稿檢查",
    "auth_triage": "此平台不會產生認證阻塞通知，不用處置",
    "remote_machines": "僅支援本機執行",
}


def platform_capabilities(platform: str) -> dict[str, Any]:
    """Return structured capability flags for a registered runtime.platform."""
    if not isinstance(platform, str) or platform not in PLATFORM_CAPABILITIES:
        allowed = ", ".join(sorted(PLATFORM_CAPABILITIES))
        raise PlatformError(f"不認得的平台 {platform!r}（可用：{allowed}）")
    return {"platform": platform, "doc": f"platforms/{platform}.md", **PLATFORM_CAPABILITIES[platform]}


def _require_helper_platform(platform: str) -> None:
    cap = platform_capabilities(platform)
    if not cap["helpers"]:
        raise PlatformError(NO_HELPER_MSG)


def format_capabilities(cap: dict[str, Any]) -> str:
    lines = [f"平台：{cap['platform']}（說明：{cap['doc']}）"]
    for key, label in CAPABILITY_LABELS.items():
        if cap[key]:
            lines.append(f"- {label}（{key}）：支援")
        else:
            lines.append(f"- {label}（{key}）：不支援（{CAPABILITY_FALLBACKS[key]}）")
    return "\n".join(lines)
GIT_BASH_DRIVE_RE = re.compile(r"[A-Za-z]:/")  # what Git Bash turns `/c` into
ACCOUNTS_CONFIG = Path(".yunstack") / "accounts.local.yaml"
MULTI_ACCOUNT = Path(__file__).resolve().parent.parent / "extras" / "multi-account" / "multi_account.py"


Step = tuple[str, Any]
Runner = Callable[..., tuple[int, str, str]]


class PlatformError(Exception):
    pass


def validate_engine(data: Any, name: str) -> list[str]:
    if not isinstance(data, dict):
        return [f"engines/{name}.yaml 必須是設定段"]
    errors = [f"{key} 缺少" for key in ENGINE_KEYS if key not in data]
    known = ENGINE_KEYS + OPTIONAL_ENGINE_KEYS
    errors += [f"{key} 不是已知欄位（允許：{', '.join(known)}）" for key in data if key not in known]
    if "trust_file" in data and not (isinstance(data["trust_file"], str) and data["trust_file"]):
        errors.append(f"trust_file 必須是非空字串，收到：{data['trust_file']!r}")
    models = data.get("models", {})
    if not (isinstance(models, dict) and all(
            isinstance(v, list) and v and all(isinstance(e, str) and e for e in v) for v in models.values())):
        errors.append(f"models 必須是「模型短名: 強度清單」，收到：{models!r}")
    if "model_name" in data and not (isinstance(data["model_name"], str) and "{model}" in data["model_name"]):
        errors.append(f"model_name 必須是含 {{model}} 的字串，收到：{data['model_name']!r}")
    names = data.get("model_names", {})
    if not (isinstance(names, dict) and all(
            key in (models if isinstance(models, dict) else {}) and isinstance(v, str) and "{model}" in v
            and "{effort}" in v for key, v in names.items())):
        errors.append(f"model_names 必須是「models 裡的短名: 含 {{model}} 和 {{effort}} 的字串」，收到：{names!r}")
    removed = data.get("removed_models", {})
    if not (isinstance(removed, dict) and all(
            isinstance(v, str) and v in (models if isinstance(models, dict) else {}) for v in removed.values())):
        errors.append(f"removed_models 必須是「拿掉的短名: models 裡的短名」，收到：{removed!r}")
    if data.get("name") != name:
        errors.append(f"name 必須和檔名一樣（{name}），收到：{data.get('name')!r}")
    command = data.get("command")
    if not isinstance(command, list) or not command or not all(isinstance(c, str) and c for c in command):
        errors.append(f"command 必須是非空的字串清單，收到：{command!r}")
    for key in ("model_flag", "effort_flag"):
        if key in data and not (isinstance(data[key], str) and data[key]):
            errors.append(f"{key} 必須是非空字串，收到：{data[key]!r}")
    if data.get("prompt_flag") is not None and not isinstance(data.get("prompt_flag"), str):
        errors.append(f"prompt_flag 必須是字串或 null，收到：{data.get('prompt_flag')!r}")
    for key in ("hooks", "context_usage"):
        if key in data and data[key] not in (True, False, UNVERIFIED):
            errors.append(f"{key} 必須是 true、false 或「{UNVERIFIED}」，收到：{data[key]!r}")
    return errors


def load_engine(name: str, engines_dir: Path = ENGINES_DIR) -> dict[str, Any]:
    path = engines_dir / f"{name}.yaml"
    if not path.is_file():
        raise PlatformError(f"找不到引擎設定 engines/{name}.yaml")
    data = parse_yaml_text(path.read_text(encoding="utf-8"))
    errors = validate_engine(data, name)
    if errors:
        raise PlatformError(f"engines/{name}.yaml 有誤：" + "；".join(errors))
    return data


def _reject_removed_model(engine: dict[str, Any], model: str) -> None:
    """A dropped short name must not reach the CLI as if it were a full model name."""
    if replacement := engine.get("removed_models", {}).get(model):
        raise PlatformError(f"{engine['name']} 的模型 {model} 已移除，把 roles.yaml 的 model 改成 {replacement}")


def engine_argv(engine: dict[str, Any], model: str, effort: str, prompt: str,
                autocompact_tokens: int | None = None) -> list[str]:
    _reject_removed_model(engine, model)
    template = model_template(engine, model)
    if template and model in engine.get("models", {}):  # agy: the effort lives in the model name
        argv = [*engine["command"], engine["model_flag"], template.format(model=model, effort=effort)]
    else:
        argv = [*engine["command"], engine["model_flag"], model, engine["effort_flag"], effort]
    if autocompact_tokens and engine.get("autocompact_flag"):  # the worker compacts itself instead of handing off
        argv += [engine["autocompact_flag"], str(autocompact_tokens)]
    if engine["prompt_flag"]:
        argv.append(engine["prompt_flag"])
    return argv + [prompt]


def hook_warning(engine: dict[str, Any], role_name: str) -> str | None:
    """warn when spawning/rotating an engine without full pre-hook protection; never blocks."""
    if engine.get("hooks") is True:
        return None
    if role_name == "blackbox_tester":
        return (
            f"[WARN] {role_name} 使用的引擎 {engine['name']} 缺少事前 hook 防護（讀檔前無法攔截讀取程式碼）；"
            "補救檢查：隔離工作區會移除 review.blackbox.hidden_files，交件後由主 session 確認驗收結果。"
        )
    return (
        f"[WARN] {role_name} 使用的引擎 {engine['name']} 缺少事前 hook 防護"
        "（危險指令與受保護路徑無法在執行前攔截、每回合結束不自動擋紅燈）；"
        "補救檢查：交件與合併時由 check_spec --stage post（補查受保護路徑與完整測試全綠）、"
        "run_checks.py 與 state_ctl ready 把關。"
    )


def workspace_mode_for_engine(engine_name: str) -> str:
    """Antigravity uses standalone full clone so it can git commit inside its sandbox; Claude keeps linked worktree."""
    return "clone" if (engine_name or "").strip().lower() == "antigravity" else "worktree"


def _task_prompt(task: str, platform: str, done_marker: str | None = None) -> str:
    marker = (done_marker or DEFAULT_DONE_MARKER).strip() or DEFAULT_DONE_MARKER
    prompt = f"請讀 {task} 這份任務單並照做。做完把回報印在畫面最後。"
    if platform == "herdr":  # built-in messaging cannot reach a main session on another account
        prompt += (
            f"全部做完後最後單獨印一行：{marker}。"
            "主 session 會用 hc 讀你的畫面；不要用 Claude 內建傳訊或其他方式找主 session。"
        )
    if platform == "mira":
        prompt += (
            f"沒做完前不要結束這一輪；全部做完後，最後一則回覆的結尾單獨印一行：{marker}。"
            "主 session 會自己來讀你的回覆，不用另外傳訊。"
        )
    return prompt


SESSION_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def validate_session_name(name: str) -> str:
    """Validate an explicit herdr session name before account picking, trust edits, or remote prep."""
    if not isinstance(name, str) or not SESSION_NAME_RE.fullmatch(name):
        raise PlatformError(
            f"不合法的 session 名稱 {name!r}：只能用 1–32 個小寫英數、- 與 _，且須以小寫英數開頭（例 implementer-001）"
        )
    return name


def _terminal_name(role_name: str, task: str) -> str:
    """hc names: 1-32 of a-z 0-9 - _. Role plus the task's folder (the spec), e.g. implementer-001-login."""
    folder = Path(task).parent.name
    raw = f"{role_name}-{folder}" if folder else role_name
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9_-]", "-", raw.lower())).strip("-")[:32]


def _check_needs(engine: dict[str, Any], needs: list[str]) -> None:
    for need in needs:
        if need not in CAPABILITIES:
            raise PlatformError(f"不認得的能力 {need}（認得：{', '.join(CAPABILITIES)}）")
        if need != "display" and engine[need] is not True:
            state = UNVERIFIED if engine[need] == UNVERIFIED else "沒有"
            raise PlatformError(
                f"引擎 {engine['name']} 的 {need} {state}：這份工作要它，改 .yunstack/roles.yaml 換成有的引擎"
            )


def _herdr_run(name: str | None, cwd: str | None, on: str | None, argv: list[str], labels: tuple[str, ...] = ()) -> list[str]:
    #--outlive-parent on every child: otherwise it ends when its parent ends.
    cmd = ["hc", "run", "--bg", "--outlive-parent"]
    if name:
        cmd += ["--name", name]
    if cwd:
        cmd += ["--cwd", cwd]
    for label in labels:
        cmd += ["--label", label]
    if on:
        cmd += ["--on", on]
    return cmd + ["--", *argv]


def check_task_file(task: str, worktree: str) -> None:
    """the spawned session reads `task` from its working folder; a missing or empty file starts
 nothing. A relative path is read from the worktree, where the session runs."""
    path = Path(task) if Path(task).is_absolute() else Path(worktree) / task
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise PlatformError(f"任務單 {task} 不存在（從工作資料夾 {worktree} 找）：不開 session；先用工具寫好任務單") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise PlatformError(f"任務單 {task} 讀不了（{exc}）：不開 session") from None
    if not text.strip():
        raise PlatformError(f"任務單 {task} 是空的：不開 session；先用工具寫好任務單")


def plan_spawn(platform: str, role_name: str, role: dict[str, Any], engine: dict[str, Any], task: str,
               worktree: str, needs: list[str] = (), name: str | None = None, on: str | None = None,
               account: dict[str, Any] | None = None, autocompact_tokens: int | None = None,
               auto_trust: bool = True, main_repo: str | None = None,
               done_marker: str | None = None) -> list[Step]:
    """main_repo: the main repository when `worktree` is a linked git worktree (main_repo()); an engine with a
 trust_file trusts it too, so it reads the main repo's .git (the diff) without asking."""
    _require_helper_platform(platform)
    needs = list(needs)
    if name is not None:
        validate_session_name(name)
    _check_needs(engine, needs)
    prompt = _task_prompt(task, platform, done_marker=done_marker)
    if platform == "subagent":
        if engine["name"] != "claude":
            raise PlatformError(
                f"subagent 平台只能派 claude 引擎；{role_name} 設的是 {engine['name']}：改 roles.yaml 或改用 herdr"
            )
        return [("note", f"用 Agent 工具派 {role_name}：model={role['model']}、effort={role['effort']}、"
                         f"run_in_background=true；prompt 寫「先到 {worktree} 工作。{prompt}」；"
                         "沒登記請手動寫進 .yunstack/state/runtime.json 的 sessions")]
    linked_note = [(
        "note",
        "偵測到 antigravity 跑在 linked worktree：建議改用獨立完整複本（sandbox_worktree.py create <名> --engine antigravity）"
        "讓 agy 自行 git commit（git、hc、gh 被沙盒拒時只對該指令用 BypassSandbox 重跑）；若續用 linked worktree，交件後由主 session 在主機代為 commit。",
    )] if main_repo and engine["name"] == "antigravity" else []
    if platform == "mira":
        if on is not None:
            raise PlatformError(MIRA_LOCAL_ONLY)
        steps = [("run", _mira_open(role, engine, str(Path(worktree).resolve()), prompt))]
        if warn := hook_warning(engine, role_name):
            steps.append(("note", warn))
        return steps + linked_note
    argv = engine_argv(engine, role["model"], role["effort"], prompt, autocompact_tokens)
    labels = (f"role={role_name}",)
    steps: list[Step] = []
    effective_on = on or (account.get("on") if account else None)
    if account:  # picked by extras/multi-account (see _pick_account): its launcher or remote target runs the engine
        if account.get("prefix"):
            argv = [*account["prefix"], *argv]
        labels += (f"account={account['id']}",)
        steps.append(("note", account["note"]))
    resolved_worktree = str(Path(worktree).resolve())
    remote_prep = bool(account and account.get("remote_prep") and effective_on)
    if remote_prep:
        steps.append((
            "remote_prep",
            {
                "machine": effective_on,
                "user": account.get("user") or effective_on,
                "worktree": resolved_worktree,
                "main_repo": str(Path(main_repo).resolve()) if main_repo else None,
                "trust_file": account.get("trust_file") or engine.get("trust_file") or "~/.gemini/antigravity-cli/settings.json",
            },
        ))
    elif engine.get("trust_file"):
        if not auto_trust:
            steps.append(("note", f"runtime.auto_trust_worktree 是 false：{engine['name']} 會問要不要信任 {worktree}，"
                                  "請到那個分頁手動按同意"))
        elif effective_on:
            steps.append(("note", f"{engine['name']} 會在 {effective_on} 上問要不要信任 {resolved_worktree}：請到那個分頁手動按同意"))
        else:
            steps.append(("trust", (engine["trust_file"], resolved_worktree)))
            if main_repo:
                steps.append(("trust", (engine["trust_file"], str(Path(main_repo).resolve()))))
    run_cwd = resolved_worktree if effective_on else worktree
    steps.append(("run", _herdr_run(name or _terminal_name(role_name, task), run_cwd, effective_on, argv, labels)))
    if warn := hook_warning(engine, role_name):
        steps.append(("note", warn))
    steps += linked_note
    if "display" in needs and not effective_on:
        steps.append(("note", "這份工作要畫面：目前機器若是無頭機器，改加 --on <有畫面的機器> 重派"))
    return steps


def _mira_open(role: dict[str, Any], engine: dict[str, Any], cwd: str, prompt: str, visible: bool = False) -> list[str]:
    """Mira takes the effort separately, so an agy model name loses its effort suffix."""
    model, effort = role["model"], role["effort"]
    _reject_removed_model(engine, model)
    template = model_template(engine, model)
    if model in engine.get("models", {}) and template:
        model = template.replace("{model}", model).replace("-{effort}", "").replace("{effort}", "")
    elif template.endswith("-{effort}"):
        model = model.removesuffix(f"-{effort}")
    return platform_mira.open_argv(engine["name"], model, effort, cwd, prompt, visible)


def plan_wait_any(platform: str, background: bool, timeout: int | None = None) -> list[Step]:
    _require_helper_platform(platform)
    if platform == "subagent":
        return [("note", "子代理在背景跑完會自動通知主 session，不用等也不用輪詢；被叫醒時照 state.json 的 sessions 巡檢全部")]
    if not background:
        raise PlatformError(
            "等待要背景執行才叫得醒主 session："
            "在 Claude Code 用 run_in_background 跑 "
            "`python tools/platform_ctl.py wait_any --bg`"
        )
    if platform == "mira":
        return [("note", "每 10 秒看一次 state.json 的每個子對話，有任一個新結算就回報")]
    argv = ["hc", "wait", "--children", "any"]
    if timeout:
        argv += ["--timeout", str(timeout)]
    return [("run", argv)]


BLOCKED_AUTH_RE = re.compile(r"blocked\s*\(\s*auth\s*\)", re.I)
WAIT_ADDR_RE = re.compile(r"^\s*([a-zA-Z0-9][a-zA-Z0-9_-]{0,31}(?:/[a-zA-Z0-9][a-zA-Z0-9_-]{0,31})?)(?:\s*[:：]|\s+)")
REAL_AUTH_PROMPT_RE = re.compile(
    r"please\s+(?:log\s*in|sign\s*in|authenticate|authorize)"
    r"|authentication\s+required|login\s+required|not\s+logged\s+in|re-?authenticate"
    r"|session\s+expired|token\s+expired|invalid\s+api\s+key|\bunauthorized\b|\berror\s*401\b|\b401\s*:"
    r"|enter\s+(?:your\s+)?(?:api\s*key|token|code|password)|device\s+code|paste\s+(?:the\s+)?code"
    r"|run\s+[`'\"]?[a-z0-9_-]+\s+login\b"
    r"|do\s+you\s+trust|trust\s+this\s+(?:folder|workspace|directory)|allow\s+(?:once|always)"
    r"|\[\s*y\s*/\s*n\s*\]|\(\s*y\s*/\s*n\s*\)",
    re.I,
)
ACTIVE_WORK_RE = re.compile(
    r"[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]"
    r"|(?:esc|ctrl\+c)\s+to\s+(?:interrupt|cancel)"
    r"|\b(?:thinking|working|running\s+tests|executing)\b",
    re.I,
)
COMPLETED_WORK_RE = re.compile(
    r"\[OK\]\s+\S+.*通過"
    r"|已完成(?:交件|回報|實作|任務)"
    r"|Ran\s+\d+\s+tests?\s+in\s+\d+(?:\.\d+)?s",
    re.I,
)


def _clean_screen_lines(screen: str) -> list[str]:
    return [ANSI_RE.sub("", line).strip() for line in (screen or "").splitlines()]


def _strip_reply_bullet(line: str) -> str:
    text = line.strip()
    while text and text[0] in REPLY_BULLETS:
        text = text[1:].lstrip()
    return text


def has_real_done_marker(screen: str, marker: str, baseline_screen: str | None = None) -> bool:
    """True when `marker` stands alone on a line anywhere on the screen.

    A prompt echo is never standalone (it carries the prompt sign and the rest of the task text). Agent TUIs keep a
    footer (status line, input box, mode hint) under the reply, so the marker is not at the screen's end; whether the
    agent is done is judged from its state fields by wait_for_done, not from the marker's position.
    """
    target = (marker or "").strip()
    if not target or not screen:
        return False
    if baseline_screen is not None and screen == baseline_screen:
        return False
    lines = _clean_screen_lines(screen)
    hits = [idx for idx, line in enumerate(lines) if _strip_reply_bullet(line) == target]
    if not hits:
        return False
    # Work shown after the last marker (spinner, "Working", file edits) means it was not the final output.
    return not any(ACTIVE_WORK_RE.search(line) for line in lines[hits[-1] + 1:])


def _terminal_activity(entry: dict[str, Any]) -> str | None:
    """'idle', 'working' or None; agent-level fields (agent_state, activity, idle) outrank process status."""

    def word(key: str) -> str | None:
        val = entry.get(key)
        if isinstance(val, str):
            val = val.strip().lower()
            if val in ("idle", "waiting", "ready", "done"):
                return "idle"
            if val in ("working", "running", "busy", "active", "thinking"):
                return "working"
        return None

    for verdict in (word("agent_state"), word("activity")):
        if verdict:
            return verdict
    if entry.get("idle") is True:
        return "idle"
    if entry.get("idle") is False:
        return "working"
    return word("status")


def _is_idle_terminal(entry: dict[str, Any]) -> bool:
    return _terminal_activity(entry) == "idle"


def _is_working_terminal(entry: dict[str, Any]) -> bool:
    return _terminal_activity(entry) == "working"


def _find_terminal_entry(target: str, terminals: list[dict[str, Any]]) -> dict[str, Any] | None:
    for entry in terminals:
        if _terminal_address(entry) == target:
            return entry
    matches = [entry for entry in terminals if entry.get("name") == target]
    if not matches:
        return None
    live = [entry for entry in matches if _is_live_terminal(entry)]
    return live[0] if live else matches[0]


def _validate_wait_done_args(marker: str, poll_interval: float, timeout: float) -> str | None:
    if not isinstance(marker, str) or not marker.strip():
        return "完成標記（--marker）不能為空或純空白"
    if isinstance(poll_interval, bool) or not isinstance(poll_interval, (int, float)) or not math.isfinite(poll_interval) or poll_interval <= 0:
        return f"輪詢間隔（--poll-interval）必須大於 0，收到：{poll_interval!r}"
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or math.isnan(timeout) or timeout < 0:
        return f"逾時秒數（--timeout）必須大於等於 0，收到：{timeout!r}"
    return None


def wait_for_done(
    target: str,
    marker: str,
    *,
    runner: Runner | None = None,
    root: Path | None = None,
    timeout: float = 1800.0,
    poll_interval: float = 5.0,
    out: TextIO | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> int:
    """Wait for ONE target herdr session to print a real standalone `marker` AND exit or become idle-completed.

    Never relies on `hc wait --output` (which does not support agents). Never triggered by other parallel
    sessions, pure `idle` without the marker, or task prompt echo. Fails loudly on auth block, abnormal exit,
    unreadable screen/status, missing terminal, or timeout.
    """
    out = out or sys.stdout
    err = _validate_wait_done_args(marker, poll_interval, timeout)
    if err is not None:
        print(f"[FAIL] {err}", file=out)
        return 1
    marker = marker.strip()
    run = runner or _default_runner
    env = {**os.environ, "MSYS_NO_PATHCONV": "1"}
    start = clock()
    initial_screen: str | None = None
    last_marker_screen: str | None = None
    stable_marker_polls = 0

    while True:
        ls_code, ls_stdout, ls_stderr = run(["hc", "ls", "--all", "--json"], env)
        if ls_code != 0:
            print(f"[FAIL] 查詢 herdr 狀態失敗（hc ls）：{(ls_stderr or ls_stdout).strip()}", file=out)
            return 1
        terminals = _extract_terminals(ls_stdout)
        if terminals is None:
            print(f"[FAIL] hc ls --all --json 回傳非預期格式：{ls_stdout[:200]}", file=out)
            return 1
        entry = _find_terminal_entry(target, terminals)
        if entry is None:
            fallback = _state_address_fallback(root, target) if "/" not in target else None
            if fallback:
                entry = _find_terminal_entry(fallback, terminals)
        if entry is None:
            print(f"[FAIL] 找不到目標子 session：{target}（可能已移除或名稱錯誤）", file=out)
            return 1

        resolved = _terminal_address(entry) or target
        r_code, screen, r_err = run(["hc", "read", resolved, "--lines", "60"], env)
        if r_code != 0:
            print(f"[FAIL] 畫面讀取失敗（hc read {resolved}）：{(r_err or screen).strip()}", file=out)
            return 1
        if is_real_auth_block(screen):
            print(f"[FAIL] 目標子 session {resolved} 遭遇真實認證／授權或信任阻塞，請人工介入", file=out)
            return 1

        live = _is_live_terminal(entry)
        # Only state fields decide "working": report text before the marker (e.g. "working copy") is not a signal.
        # Without fields, the two-identical-polls rule below still keeps a moving screen from completing early.
        working = _is_working_terminal(entry)
        if initial_screen is None:
            # Capture initial echo only when session is live and actively working;
            # already-exited or already-finished quiet screens are judged directly.
            if live and working and has_real_done_marker(screen, marker):
                initial_screen = screen
            else:
                initial_screen = ""

        done_seen = has_real_done_marker(screen, marker, baseline_screen=initial_screen or None)
        if not live:
            if done_seen:
                print(f"[OK] {resolved} 已印出完成標記「{marker}」且 session 已結束", file=out)
                return 0
            exit_code = entry.get("exit_code")
            detail = f"（exit_code={exit_code}）" if exit_code is not None else ""
            print(f"[FAIL] {resolved} 已結束{detail}但畫面未出現完成標記「{marker}」（可能異常中止）", file=out)
            return 1

        if done_seen and not working:
            if _is_idle_terminal(entry):
                print(f"[OK] {resolved} 已印出完成標記「{marker}」且已閒置完成", file=out)
                return 0
            if last_marker_screen == screen:
                stable_marker_polls += 1
            else:
                last_marker_screen = screen
                stable_marker_polls = 1
            if stable_marker_polls >= 2:
                print(f"[OK] {resolved} 已印出完成標記「{marker}」且畫面已靜止完成", file=out)
                return 0
        else:
            last_marker_screen = None
            stable_marker_polls = 0

        elapsed = clock() - start
        if elapsed >= timeout:
            print(f"[FAIL] 等待 {resolved} 完成逾時（已等 {int(elapsed)} 秒，未出現完成標記「{marker}」）", file=out)
            return 1
        sleep_fn(min(poll_interval, max(0.0, timeout - elapsed)))


def _tail_lines(screen: str, count: int = 15) -> list[str]:
    cleaned = [ANSI_RE.sub("", line).strip() for line in screen.splitlines()]
    return [line for line in cleaned if line][-count:]


def is_real_auth_block(screen: str) -> bool:
    """True when the terminal tail contains an interactive auth/login/trust/401 prompt (must never be swallowed)."""
    return any(REAL_AUTH_PROMPT_RE.search(line) for line in _tail_lines(screen))


def is_actively_working(screen: str) -> bool:
    """True when the terminal tail shows positive signs of active work (spinner, running status, interrupt hint)."""
    return any(ACTIVE_WORK_RE.search(line) for line in _tail_lines(screen))


def is_completed_output(screen: str) -> bool:
    """True when the terminal tail shows clear completion output without active work or auth prompts."""
    tail = "\n".join(_tail_lines(screen, count=20))
    return bool(COMPLETED_WORK_RE.search(tail))


def classify_blocked_auth(screen: str | None, *, read_ok: bool = True, terminal_live: bool | None = None) -> dict[str, Any]:
    """Classify a `blocked (auth)` signal fail-safely: real_auth_block | working | completed | uncertain.

    Fail-safe rule: unreadable screen, real auth/trust prompts, or ambiguous static screens are NEVER false positives.
    """
    if not read_ok or not isinstance(screen, str) or not screen.strip():
        return {"status": "uncertain", "false_positive": False, "action": "無法讀出畫面，不可當成誤報，請人工確認"}
    if is_real_auth_block(screen):
        return {"status": "real_auth_block", "false_positive": False, "action": "真實認證／授權或信任確認阻塞，請人工介入"}
    if terminal_live is False:
        return {"status": "completed", "false_positive": True, "action": "誤報：子 session 已結束（已完成待收件），可直接收件驗證"}
    if is_actively_working(screen):
        return {"status": "working", "false_positive": True, "action": "誤報：子 session 仍在工作中，繼續等待"}
    if is_completed_output(screen):
        return {"status": "completed", "false_positive": True, "action": "誤報：子 session 已完成待收件，可直接收件驗證"}
    return {"status": "uncertain", "false_positive": False, "action": "畫面靜止且無法判讀，不可當成誤報，請人工確認"}


def _blocked_auth_addresses(text: str) -> list[str]:
    """Return addresses only when every non-empty status line is a `blocked (auth)` line with a terminal address."""
    found: list[str] = []
    for line in text.splitlines():
        clean = ANSI_RE.sub("", line).strip()
        if not clean:
            continue
        if not BLOCKED_AUTH_RE.search(clean):
            return []
        match = WAIT_ADDR_RE.match(clean)
        if not match:
            return []
        if match.group(1) not in found:
            found.append(match.group(1))
    return found


def wait_herdr(argv: list[str], runner: Runner | None = None, out: TextIO | None = None,
               max_false_auth: int = 20) -> int:
    """Run `hc wait` and auto-triage `blocked (auth)` wakes (working vs completed vs real auth block).

    Fail-safe: any real auth prompt, unreadable screen, or ambiguous static screen returns immediately."""
    out = out or sys.stdout
    run = runner or _default_runner
    env = {**os.environ, "MSYS_NO_PATHCONV": "1"}
    for attempt in range(max_false_auth + 1):
        code, stdout, stderr = run(argv, env)
        combined = "\n".join(part for part in (stdout, stderr) if part)
        if code == 0 and BLOCKED_AUTH_RE.search(combined) and attempt < max_false_auth:
            addrs = _blocked_auth_addresses(combined)
            if addrs:
                verdicts: list[tuple[str, dict[str, Any]]] = []
                for addr in addrs:
                    r_code, screen, _ = run(["hc", "read", addr, "--lines", "40"], env)
                    verdicts.append((addr, classify_blocked_auth(screen, read_ok=(r_code == 0))))
                if all(v["status"] == "working" for _, v in verdicts):
                    print(f"[INFO] 過濾 herdr 誤報 blocked (auth)（{'、'.join(addrs)} 仍在執行），繼續等待", file=out)
                    continue
                completed_addrs = [a for a, v in verdicts if v["status"] == "completed"]
                if completed_addrs and all(v["false_positive"] for _, v in verdicts):
                    if stdout:
                        print(stdout.rstrip(), file=out)
                    print(
                        f"[INFO] {'、'.join(completed_addrs)} 為誤報 blocked (auth)：目標子 session 已完成待收件，請直接收件並驗證",
                        file=out,
                    )
                    return code
        if stdout:
            print(stdout.rstrip(), file=out)
        if stderr:
            print(stderr.rstrip(), file=out)
        return code
    return 0


def triage_blocked_auth(
    targets: list[str],
    runner: Runner | None = None,
    root: Path | None = None,
) -> list[dict[str, Any]]:
    """Inspect one or more herdr targets after a `blocked (auth)` notification (including proactive push)."""
    run = runner or _default_runner
    env = {**os.environ, "MSYS_NO_PATHCONV": "1"}
    ls_code, ls_stdout, _ = run(["hc", "ls", "--all", "--json"], env)
    terminals = _extract_terminals(ls_stdout) if ls_code == 0 and ls_stdout else None

    results: list[dict[str, Any]] = []
    for raw in targets:
        resolved = raw
        terminal_live: bool | None = None
        if terminals is not None:
            matched_entry = next(
                (e for e in terminals if _terminal_address(e) == raw),
                None,
            )
            if matched_entry is None and "/" not in raw:
                matches = [e for e in terminals if e.get("name") == raw]
                if matches:
                    live_matches = [e for e in matches if _is_live_terminal(e)]
                    matched_entry = live_matches[0] if live_matches else matches[0]
            if matched_entry is not None:
                resolved = _terminal_address(matched_entry) or raw
                terminal_live = _is_live_terminal(matched_entry)
        elif "/" not in raw:
            resolved = _state_address_fallback(root, raw) or raw
        r_code, screen, _ = run(["hc", "read", resolved, "--lines", "40"], env)
        verdict = classify_blocked_auth(screen, read_ok=(r_code == 0), terminal_live=terminal_live)
        results.append({"target": raw, "address": resolved, **verdict})
    return results


def parse_herdr_machines(raw_stdout: str) -> list[str]:
    """Extract registered machine names from `hc machine ls --json` or plain-text output."""
    text = (raw_stdout or "").strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except ValueError:
        names: list[str] = []
        for line in text.splitlines():
            clean = ANSI_RE.sub("", line).strip()
            if not clean or clean.lower().startswith(("name", "machine", "---")):
                continue
            token = clean.split()[0]
            if token not in names:
                names.append(token)
        return names
    items = data if isinstance(data, list) else (data.get("machines") if isinstance(data, dict) else [])
    names = []
    if isinstance(items, list):
        for item in items:
            if isinstance(item, str) and item.strip():
                name = item.strip()
            elif isinstance(item, dict):
                name = str(item.get("name") or item.get("id") or item.get("machine") or "").strip()
            else:
                name = ""
            if name and name not in names:
                names.append(name)
    return names


def list_herdr_machines(runner: Runner | None = None) -> tuple[int, list[str], str]:
    """Query `hc machine ls` and return (exit_code, machine_names, error_text)."""
    run = runner or _default_runner
    env = {**os.environ, "MSYS_NO_PATHCONV": "1"}
    code, stdout, stderr = run(["hc", "machine", "ls", "--json"], env)
    if code != 0:
        code, stdout, stderr = run(["hc", "machine", "ls"], env)
    if code != 0:
        return code, [], (stderr or stdout).strip()
    return 0, parse_herdr_machines(stdout), ""


def plan_read(platform: str, address: str, lines: int = 200) -> list[Step]:
    _require_helper_platform(platform)
    if platform == "subagent":
        return [("note", f"讀子代理 {address} 的最終回傳（背景完成通知裡的結果）；子代理沒有畫面可讀")]
    if platform == "mira":
        return [("run", platform_mira.row_argv(address)), ("run", platform_mira.history_argv(address))]
    return [("run", ["hc", "read", address, "--lines", str(lines)])]


def _extract_terminals(raw_stdout: str) -> list[dict[str, Any]] | None:
    try:
        data = json.loads(raw_stdout)
    except ValueError:
        return None
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict) and isinstance(data.get("terminals"), list):
        return [item for item in data["terminals"] if isinstance(item, dict)]
    return None


def _terminal_address(entry: dict[str, Any]) -> str | None:
    addr = entry.get("address")
    if isinstance(addr, str) and addr.strip():
        return addr.strip()
    machine = entry.get("machine")
    machine_str = machine.strip() if isinstance(machine, str) and machine.strip() and machine.strip().lower() != "local" else None
    tid = entry.get("id")
    if isinstance(tid, str) and tid.strip():
        tid_str = tid.strip()
        if "/" in tid_str or not machine_str:
            return tid_str
        return f"{machine_str}/{tid_str}"
    name = entry.get("name")
    if isinstance(name, str) and name.strip() and machine_str:
        return f"{machine_str}/{name.strip()}"
    return None


def _is_live_terminal(entry: dict[str, Any]) -> bool:
    state = entry.get("state")
    if isinstance(state, str):
        return state.strip().lower() == "live"
    return not bool(entry.get("finished"))


def _resolve_from_terminals(target: str, terminals: list[dict[str, Any]]) -> str | None:
    for entry in terminals:
        addr = _terminal_address(entry)
        if addr == target:
            return addr
    matches = [entry for entry in terminals if entry.get("name") == target]
    if not matches:
        return None
    live = [entry for entry in matches if _is_live_terminal(entry)]
    chosen = live[0] if live else matches[0]
    return _terminal_address(chosen)


def _state_address_fallback(root: Path | None, target: str) -> str | None:
    if root is None:
        return None
    data, _ = read_state(root)
    if data is None:
        return None
    for session in data.get("sessions") or []:
        if not isinstance(session, dict) or session.get("address") != target:
            continue
        hc_addr = session.get("hc_address")
        if isinstance(hc_addr, str) and hc_addr.strip():
            return hc_addr.strip()
        machine = session.get("machine")
        if isinstance(machine, str) and machine.strip():
            return f"{machine.strip()}/{target}"
    return None


def resolve_herdr_addresses(
    targets: list[str],
    runner: Runner | None = None,
    root: Path | None = None,
    dry_run: bool = False,
) -> list[str]:
    """Resolve bare session names (including remote `--on <machine>` sessions) to addressable herdr targets."""
    if not targets:
        return []
    if dry_run:
        return [t if "/" in t else (_state_address_fallback(root, t) or t) for t in targets]
    if all("/" in t for t in targets):
        return list(targets)
    run = runner or _default_runner
    env = {**os.environ, "MSYS_NO_PATHCONV": "1"}
    code, stdout, _ = run(["hc", "ls", "--all", "--json"], env)
    terminals = _extract_terminals(stdout) if code == 0 and stdout else None
    resolved: list[str] = []
    for target in targets:
        if "/" in target:
            resolved.append(target)
            continue
        found = _resolve_from_terminals(target, terminals) if terminals is not None else None
        resolved.append(found or _state_address_fallback(root, target) or target)
    return resolved


def _capture_remote_address(outputs: list[str], machine: str | None) -> str | None:
    if not machine:
        return None
    pattern = re.compile(rf"(?<![A-Za-z0-9_/-])({re.escape(machine)}/[A-Za-z0-9][A-Za-z0-9_-]*)")
    for text in outputs:
        match = pattern.search(text)
        if match:
            return match.group(1)
    return None


def plan_send(platform: str, address: str, text: str) -> list[Step]:
    _require_helper_platform(platform)
    if platform == "subagent":
        return [("note", f"子代理收不到訊息：重派一個新子代理接 {address} 的工作，prompt 附原任務單與這段話：{text}")]
    if platform == "mira":
        return [("run", platform_mira.row_argv(address)), ("run", platform_mira.send_argv(address, text))]
    return [("run", ["hc", "send", address, text])]


def plan_broadcast(platform: str, addresses: list[str], text: str) -> list[Step]:
    _require_helper_platform(platform)
    if platform == "subagent":
        return [("note", "子代理收不到訊息：模式已寫在 .yunstack/state.json，之後派的子代理會照它；進行中的跑完再處理")]
    if not addresses:
        return [("note", "state.json 沒有進行中子 session，不用通知")]
    if platform == "mira":
        return [step for address in addresses for step in plan_send(platform, address, text)]
    return [("run", ["hc", "send", address, text]) for address in addresses]


def plan_archive(platform: str, address: str) -> list[Step]:
    _require_helper_platform(platform)
    if platform == "subagent":
        return [("note", f"子代理 {address} 的紀錄留在對話裡，不用動作；用 state_ctl.py drop-session 從 sessions 移除")]
    if platform == "mira":
        return [("run", platform_mira.stop_argv(address)), ("run", platform_mira.archive_argv(address))]
    # Stop and keep, never `hc rm`: the user must still be able to read it.
    return [("run", ["hc", "label", address, "archived=1"]), ("run", ["hc", "kill", address])]


def plan_rotate(platform: str, role: dict[str, Any], engine: dict[str, Any], handoff: str,
                cwd: str | None = None, auto_trust: bool = True) -> list[Step]:
    platform_capabilities(platform)
    report = (f'執行 `python "{Path(__file__).resolve().as_posix()}" --platform {platform} takeover` 回報已接管'
              if platform in ("herdr", "mira")
              else f"單獨印一行「{TAKEOVER_WORD}」（前後不加字）")
    prompt = (f"你是新的主 session。讀 {handoff} 接手：先巡檢全部子 session，再{report}，"
              "接著不用等使用者說繼續，同一回合直接照「下一棒第一步」往下做；只有要使用者決定或驗收的事才停下來問。")
    if platform in ("subagent", NO_PLATFORM):
        return [("note", f"無法起新主，請使用者轉告（{platform} 平台）：請使用者開新對話，第一句貼「{prompt}」；"
                         f"使用者轉告新對話已回「{TAKEOVER_WORD}」後，這個對話才停止派工")]
    resolved_cwd = str(Path(cwd).resolve()) if cwd else None
    if platform == "mira":
        steps = [("run", _mira_open(role, engine, resolved_cwd or str(Path.cwd()), prompt, visible=True))]
        if warn := hook_warning(engine, "coordinator"):
            steps.append(("note", warn))
        return steps
    argv = engine_argv(engine, role["model"], role["effort"], prompt)
    steps: list[Step] = []
    if engine.get("trust_file") and resolved_cwd:
        if not auto_trust:
            steps.append(("note", f"runtime.auto_trust_worktree 是 false：{engine['name']} 會問要不要信任 {resolved_cwd}，"
                                  "請到那個分頁手動按同意"))
        else:
            steps.append(("trust", (engine["trust_file"], resolved_cwd)))
    steps.append(("run", _herdr_run("coordinator-" + _stamp(), resolved_cwd, None, argv, ("role=coordinator",))))
    if warn := hook_warning(engine, "coordinator"):
        steps.append(("note", warn))
    steps.append(("note", "背景跑 `platform_ctl.py takeover <新主位址> --timeout 900`，結束碼 0 後舊主才退出"))
    return steps


def _stamp() -> str:
    return dt.datetime.now().strftime("%m%d%H%M%S")


REPLY_BULLETS = "●⏺"  # Claude Code starts each reply with one of these


def plan_exec(argv: list[str], timeout: int, on: str | None = None) -> list[Step]:
    """herdr helper for one command: `hc exec` caps at 600 s, so longer ones run in a kept terminal."""
    mangled = [arg for arg in argv if GIT_BASH_DRIVE_RE.fullmatch(arg)]
    if mangled:
        raise PlatformError(
            f"參數 {mangled[0]} 像是 Git Bash 把 /c 這類參數改寫成磁碟路徑：先設 MSYS_NO_PATHCONV=1 再跑"
            "（例 MSYS_NO_PATHCONV=1 python tools/platform_ctl.py exec -- cmd /c dir）"
        )
    if timeout <= HC_EXEC_MAX_SECONDS:
        cmd = ["hc", "exec", "--timeout", str(timeout)]
        if on:
            cmd += ["--on", on]
        return [("run", cmd + ["--", *argv])]
    return [
        ("run", _herdr_run(None, None, on, argv)),
        ("note", f"超過 {HC_EXEC_MAX_SECONDS} 秒，hc exec 會中斷它，改在保留的 terminal 跑；用 wait_any 等、read 看結果"),
    ]


def trust_folder(trust_file: str, folder: str) -> str:
    """Add folder to the engine's trusted list once; never creates the file, keeps every other setting."""
    path = Path(trust_file).expanduser()
    if not path.is_file():
        return f"找不到 {path}，沒加信任：分頁會問要不要信任 {folder}，請手動按同意"
    data = json.loads(path.read_text(encoding="utf-8"))
    trusted = data.setdefault(TRUST_LIST_KEY, []) if isinstance(data, dict) else None
    if not isinstance(trusted, list):
        raise PlatformError(f"{path} 的 {TRUST_LIST_KEY} 不是清單，沒動它")
    if any(str(item).casefold() == folder.casefold() for item in trusted):
        return f"{folder} 已在信任清單"
    trusted.append(folder)
    temp = path.with_name(path.name + ".yunstack-tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, path)  # whole-file swap: a failed write never leaves a half-written settings file
    return f"已把 {folder} 加進信任清單（{path}）"


def main_repo(worktree: str) -> str | None:
    """The main repository's folder when `worktree` is a linked git worktree; None for a main checkout, a folder
 outside git, or without git."""
    found = _main_repo(worktree)
    return str(found) if found is not None else None


def _record_session_start(root: Path, role: str, name: str, spec: str | None) -> None:
    """Timeline start event of a spawned session, under the spec register_session found for it (--spec or the branch);
 the first session of a spec also starts the spec."""
    data, _ = read_state(root)
    entry = next((s for s in (data or {}).get("sessions") or [] if s.get("address") == name), {})
    spec = entry.get("spec") or spec
    if spec and not any(e["event"] == "spec_start" and e.get("spec") == spec for e in read_timeline_events(root)):
        record_timeline_event(root, "spec_start", spec=spec, detail=name)
    if role == "implementer":
        record_timeline_event(root, "implement_start", spec=spec, detail=name)
    elif role.startswith("reviewer") or role == "blackbox_tester":
        record_timeline_event(root, "review_start", spec=spec, detail=name)


def _record_session_end(root: Path, addresses: set[str], keys: tuple[str, ...]) -> None:
    """Timeline end event (implement_end / review_end) for each state.json session whose `keys` match `addresses`."""
    data, _ = read_state(root)
    for sess in (data or {}).get("sessions") or []:
        if not isinstance(sess, dict) or not any(sess.get(k) in addresses for k in keys):
            continue
        role = str(sess.get("role") or "")
        if role == "implementer":
            event = "implement_end"
        elif role.startswith("reviewer") or role == "blackbox_tester":
            event = "review_end"
        else:
            continue
        record_timeline_event(root, event, spec=sess.get("spec"), detail=str(sess.get("address")))


HANDOFF_WARNED_ROLES = ("implementer", "spec_writer")  # roles that start a new spec's work


def _warn_handoff(root: Path) -> None:
    """Remind to hand off before starting more spec work after a delivery; the spawn goes on either way."""
    data, _ = read_state(root)
    for msg in dispatch_handoff_warnings(data, root) if data is not None else []:
        print(msg)


def read_state(root: Path) -> tuple[dict[str, Any] | None, str]:
    """.yunstack/state.json once validate_state passed it, or (None, why not): every reader of it here goes through
 this, so a field of the wrong type is a message, never a crash."""
    data, problem = state_store.read_state(root)
    if data is None:
        return None, problem
    errors = validate_state(data)
    if errors:
        return None, f"{state_path(root)} 格式不對（{'；'.join(errors[:3])}）"
    return data, ""


REGISTERING_PLATFORMS = ("herdr", "mira")


def require_state(root: Path) -> None:
    """021: on a platform that registers its sessions, no readable state.json means no spawn, since a
 session that cannot be registered is missed by accept, the unreported reminder and archiving."""
    data, problem = read_state(root)
    if data is not None:
        return
    path = state_path(root)
    if not path.is_file() and state_store.main_copy(root, STATE_REL.as_posix()) is None:
        ctl = (Path(__file__).resolve().parent / "state_ctl.py").as_posix()
        raise PlatformError(f"沒有 {path}，沒開 session（開了也登記不了，驗收與巡檢都看不到它）；先跑："
                            f'python "{ctl}" init --project "{root.resolve().as_posix()}" --milestone <里程碑名稱>')
    raise PlatformError(f"{problem}，沒開 session（開了也登記不了，驗收與巡檢都看不到它）；先修好這個檔再派")


def check_spec_flag(root: Path, spec: str | None) -> None:
    """Review round 2 #3 (REVIEW.md Standards 6): a --spec naming no spec raises before the session starts.
 Without a readable state.json there is nothing to check it against here; herdr and mira then refuse in
 require_state (021), other platforms go on unregistered; an empty --spec is never a spec id and always fails."""
    if spec is None:
        return
    data, _ = read_state(root)
    if data is None:
        if not spec.strip():
            raise PlatformError("--spec 是空的：給 state.json 的規格編號（例 003-report）；不是做規格的 session 就別給 --spec")
        return
    known = [item["id"] for item in data["specs"]]
    if spec not in known:
        raise PlatformError(f"--spec {spec!r} 不是 state.json 的規格（可用：{'、'.join(known) or '無'}），沒開 session")


def register_session(root: Path, name: str, role: str, worktree: str, spec: str | None,
                     account: dict[str, Any] | None, machine: str | None = None,
                     hc_address: str | None = None, mira_address: str | None = None) -> str:
    """record a spawned session in .yunstack/state/runtime.json (tools/state_store.py; an entry with the same name
 is replaced), so dispatching never changes the version-controlled state.json. Read, change and write happen under
 the state lock, so spawns at the same moment all stay (021).
 The spawn already happened, so nothing here fails it: a missing, unreadable, invalid or read-only state.json,
 a --spec that is not one of its specs (changed since check_spec_flag), or a lock that never comes free, is left
 as it is with a note to add the entry by hand."""
    path = state_store.runtime_path(root)
    skipped = f"沒登記 {name}：請手動寫進 .yunstack/state/runtime.json 的 sessions"
    result = run_git(worktree, "rev-parse", "--abbrev-ref", "HEAD")
    branch = result.stdout.strip() if result.returncode == 0 else "未知"
    try:
        with state_store.locked(root):
            data, problem = read_state(root)
            if data is None:
                return f"[WARN] {problem}，{skipped}"
            known = [item["id"] for item in data["specs"]]
            if spec is not None and spec not in known:
                return f"[WARN] --spec {spec!r} 不是 state.json 的規格（可用：{'、'.join(known) or '無'}），{skipped}"
            if spec is None:  # the branch names it, e.g. feat/003-workflow-tools
                spec = next((s for s in known if branch == s or branch.endswith("/" + s)), None)
            entry = {"spec": spec, "role": role, "address": name, "branch": branch,
                     "account": account["id"] if account else "預設",
                     "started_at": dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")}
            if machine:
                entry["machine"] = machine
            if hc_address:
                entry["hc_address"] = hc_address
            if mira_address:
                entry["mira_address"] = mira_address
            data["sessions"] = [s for s in data["sessions"] if s["address"] != name] + [entry]
            if path.exists() and not os.access(path, os.W_OK):  # POSIX lets os.replace swap a read-only file; Windows not
                return f"[WARN] {path} 是唯讀，{skipped}"
            state_store.write_runtime(root, data)
    except TimeoutError as exc:  # the session is open; only the entry is missing
        known = {"address": name, "role": role, "branch": branch, "spec": spec, "machine": machine,
                 "hc_address": hc_address, "mira_address": mira_address}
        fields = "、".join(f"{key} {value}" for key, value in known.items() if value)
        return f"[WARN] {exc}，{skipped}（子 session 已經開了，不用重派；其他工具寫完後補上這一筆：{fields}）"
    except OSError as exc:  # e.g. a read-only state folder
        return f"[WARN] 寫不進 {path}（{exc}），{skipped}"
    return f"已登記 {name}（{role}，帳號 {entry['account']}）進 {path}"


def _update_state(root: Path, change: Callable[[dict[str, Any]], Any]) -> None:
    """Apply `change` to the runtime part in one swap, read and written under the state lock (021); raises when it
 cannot be read, checked or written (TimeoutError, an OSError, when the lock never comes free)."""
    with state_store.locked(root):
        data, problem = read_state(root)
        if data is None:
            raise PlatformError(problem)
        change(data)
        if errors := validate_state(data):
            raise PlatformError(f"寫進 state.json 的內容不對（{'；'.join(errors[:3])}）")
        state_store.write_runtime(root, data)  # only runtime keys change here (seen turns, the coordinator)


def _default_runner(argv: list[str], env: dict[str, str], stdin_text: str | None = None) -> tuple[int, str, str]:
    if argv[0] == platform_mira.CLI:
        argv = [platform_mira.executable(), *argv[1:]]
    result = subprocess.run(
        argv,
        input=stdin_text,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return result.returncode, result.stdout, result.stderr


def execute(steps: list[Step], runner: Runner = _default_runner, dry_run: bool = False,
            out: TextIO | None = None, captured: list[str] | None = None) -> int:
    out = out or sys.stdout
    # A Git Bash child (e.g. `hc run -- bash`) would rewrite `/c` into `C:/` without this.
    env = {**os.environ, "MSYS_NO_PATHCONV": "1"}
    for kind, payload in steps:
        if kind == "note":
            print(payload, file=out)
        elif kind == "trust":
            if dry_run:
                print(f"會把 {payload[1]} 加進信任清單（{payload[0]}）", file=out)
            else:
                try:
                    print(trust_folder(*payload), file=out)
                except (PlatformError, OSError, ValueError) as exc:  # still spawn; the user answers the prompt
                    print(f"[WARN] 沒加信任（{exc}）：分頁會問要不要信任 {payload[1]}，請手動按同意", file=out)
        elif kind == "remote_prep":
            if dry_run:
                extra = f"（含主 repo {payload['main_repo']}）" if payload.get("main_repo") else ""
                print(
                    f"會在派工前為遠端 {payload['machine']} 補齊 {payload['worktree']}{extra} 的寫入權限、git safe.directory 與 Antigravity 信任清單",
                    file=out,
                )
            else:
                try:
                    module = _load_multi_account()
                    for note in module.prepare_remote_workspace(
                        machine=payload["machine"],
                        worktree=payload["worktree"],
                        main_repo=payload.get("main_repo"),
                        user=payload.get("user"),
                        trust_file=payload.get("trust_file"),
                        runner=runner,
                        env=env,
                    ):
                        print(note, file=out)
                except (PlatformError, OSError, ValueError) as exc:
                    print(f"[FAIL] {exc}", file=out)
                    return 2
        elif dry_run:
            print(shlex.join(payload), file=out)
        else:
            code, stdout, stderr = runner(payload, env)
            if captured is not None and stdout:
                captured.append(stdout)
            if stdout:
                print(stdout.rstrip(), file=out)
            if stderr:
                print(stderr.rstrip(), file=out)
            if code != 0:
                return code
    return 0


def _role(root: Path, role_name: str, index: int = 1) -> tuple[dict[str, Any], dict[str, Any]]:
    """The role's index-th listed setting (1-based; past the end: the last, as review_plan.py does)."""
    path = root / ".yunstack" / "roles.yaml"
    if not path.is_file():
        raise PlatformError("找不到 .yunstack/roles.yaml：先跑 setup")
    data = parse_yaml_text(path.read_text(encoding="utf-8"))
    errors = validate_roles(data)
    if errors:
        raise PlatformError("roles.yaml 有誤：" + "；".join(errors))
    if role_name not in ROLE_NAMES:
        raise PlatformError(f"roles.yaml 沒有崗位 {role_name}；可用：{', '.join(ROLE_NAMES)}")
    choices = role_choices(role_setting(data, role_name))
    role = choices[min(index, len(choices)) - 1]
    return role, load_engine(role["engine"])


def _load_multi_account() -> Any:
    spec = importlib.util.spec_from_file_location("multi_account", MULTI_ACCOUNT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _pick_account(root: Path, engine: dict[str, Any], role: dict[str, Any] | None = None,
                  on: str | None = None, runner: Runner | None = None) -> dict[str, Any] | None:
    """Optional add-on hook: only with .yunstack/accounts.local.yaml does extras/multi-account pick
 the account; the core itself never reads accounts or tokens (constitution)."""
    path = root / ACCOUNTS_CONFIG
    if engine["name"] not in ("claude", "antigravity") or not path.is_file():
        return None
    module = _load_multi_account()
    return module.pick_for_spawn(
        path,
        engine=engine["name"],
        model=(role or {}).get("model"),
        on=on,
        runner=runner,
    )  # ValueError (停派) when every account is at its threshold


def _session_addresses(root: Path) -> list[str]:
    data, problem = read_state(root)
    if data is None:
        raise PlatformError(f"{problem}：broadcast 要從這裡讀進行中子 session")
    return [s["address"] for s in data["sessions"]]


def _positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"必須是 ≥ 1 的整數，收到：{text}")
    return value


def _mira_key(root: Path, target: str) -> str:
    """A registered name or a Mira address -> the address."""
    if platform_mira.KEY_RE.fullmatch(target):
        return target
    data, problem = read_state(root)
    if data is None:
        raise PlatformError(f"找不到 {target!r}：{problem}")
    entry = next((s for s in data["sessions"] if s["address"] == target), None)
    if entry is None:
        raise PlatformError(f"在 state.json 的 sessions 找不到 {target!r}；也可以直接給 Mira 位址（例 claude:<編號>）")
    return _entry_key(entry)


def _entry_key(entry: dict[str, Any]) -> str:
    key = entry.get("mira_address")
    if not isinstance(key, str) or not platform_mira.KEY_RE.fullmatch(key):
        raise PlatformError(f"{entry['address']} 沒有 Mira 位址（不是在這個平台開的？），無法操作")
    return key


def _accept(root: Path, platform: str, args: argparse.Namespace, runner: Runner) -> int:
    """The main session says this sub-session's work passed: archive or keep it per the settings, then drop it from
    sessions. Only a registered sub-session is touched; on failure it stays registered, so the same command can be rerun."""
    if platform == NO_PLATFORM:
        print("none 平台沒有子 session 可封存，不用動作")
        return 0
    data, problem = read_state(root)
    if data is None:
        raise PlatformError(f"{problem}：要從這裡找 {args.address!r}")
    keys = ("address", "mira_address", "hc_address")
    entry = next((s for s in data["sessions"] if args.address and args.address in [s.get(k) for k in keys]), None)
    if entry is None:
        raise PlatformError(f"在 state.json 的 sessions 找不到 {args.address!r}：沒登記，或已經回報過；沒有動任何對話")
    name = entry["address"]
    reason = keep_reason(load_valid_config(project_root=root), entry["role"])
    mine = [v for v in (os.environ.get(platform_mira.SESSION_ENV), os.environ.get("HC_TERMINAL_ID")) if v]
    target = name
    # herdr: only a lookup turns the name into a terminal id, so a kept session needs it too to tell whether it is this one
    if platform == "herdr" and (not reason or os.environ.get("HC_TERMINAL_ID")):
        # the preview looks it up too (only `hc ls`), so it names the terminal accept archives (021)
        target = resolve_herdr_addresses([name], runner=runner, root=root)[0]
    elif platform == "mira" and not reason:
        target = _entry_key(entry)
    main_session = (data.get("coordinator") or {}).get("mira_address")
    its_own = any(a in mine for a in (target, entry.get("mira_address"), entry.get("hc_address")))
    if entry["role"] == "coordinator" or its_own or (main_session and entry.get("mira_address") == main_session):
        raise PlatformError(f"{name} 是主 session 或目前這個對話，不封存；accept 只收子 session")
    if platform == "subagent":
        done = "子代理沒有對話可封存"
    elif reason:
        done = f"已保留對話（{reason}）"
    else:
        done = f"已封存對話（{target}），內容仍可讀"
    if args.dry_run:
        if platform != "subagent" and not reason:
            execute(plan_archive(platform, target), dry_run=True)
        print(f"（不執行）{name}（{entry['role']}）：{done}，並從 sessions 移除")
        return 0
    try:
        if platform == "mira" and not reason:
            platform_mira.archive(runner, target)
        elif platform == "herdr" and not reason and (code := execute(plan_archive(platform, target), runner=runner)):
            raise PlatformError(f"hc 失敗（結束碼 {code}，原因見上一行）")
        if platform != "subagent":
            _record_session_end(root, {name}, keys=("address",))
        _update_state(root, lambda now: now.update(
            sessions=[s for s in now["sessions"] if [s.get(k) for k in keys] != [entry.get(k) for k in keys]]))
    except (PlatformError, OSError, ValueError) as exc:
        raise PlatformError(f"{name} 沒處理完：{exc}。它仍在 sessions；排除原因後重跑 accept {name}，"
                            f"對話已經不存在就改用 state_ctl.py drop-session {name}") from exc
    print(f"[OK] {name}（{entry['role']}）驗收通過：{done}，已從 sessions 移除")
    return 0


def _archive_old_main(root: Path, platform: str, opener: Callable[[], Any], runner: Runner) -> int:
    """The new main session reported its takeover: archive the conversation this command runs in, per the settings.
    `opener` gives the conversation the new one was opened from; any other conversation is left alone."""
    mine = os.environ.get(platform_mira.SESSION_ENV if platform == "mira" else "HC_TERMINAL_ID") or ""
    try:
        if reason := keep_reason(load_valid_config(project_root=root), "coordinator"):
            print(f"舊主對話保留（{reason}）")
            return 0
        if not mine or opener() != mine:
            print("沒封存舊主：認不出舊主（這個指令不是在開出新主的那個對話裡跑的）；要封存請自己來")
            return 0
        print(f"封存舊主 {mine}（內容仍可讀）", flush=True)  # before the archive: on herdr it ends this very terminal
        if platform == "mira":
            platform_mira.archive(runner, mine, stop=False)
        elif code := execute(plan_archive(platform, mine), runner=runner):
            raise PlatformError(f"hc 失敗（結束碼 {code}，原因見上一行）")
    except (PlatformError, OSError, ValueError) as exc:
        print(f"[FAIL] 舊主沒封存：{exc}。新主{TAKEOVER_WORD}仍然有效，舊主照樣停止派工；排除原因後補做："
              f'python "{Path(__file__).resolve().as_posix()}" --project "{root.resolve().as_posix()}" '
              f"archive {mine or '<舊主位址>'}")
        return 1
    return 0


def _mira_sessions(root: Path) -> list[dict[str, Any]]:
    data, problem = read_state(root)
    if data is None:
        raise PlatformError(f"{problem}：要從這裡讀進行中子 session")
    return data["sessions"]


def _mark_seen(root: Path, seen: dict[str, str]) -> None:
    """Remember which turn of each conversation was reported, so wait_any wakes the main session once per turn."""
    def mark(data: dict[str, Any]) -> None:
        for session in data["sessions"]:
            if session.get("mira_address") in seen:
                session["mira_seen"] = seen[session["mira_address"]]
    _update_state(root, mark)


def _mira_wait_any(root: Path, args: argparse.Namespace, runner: Runner) -> int:
    if problem := _validate_wait_done_args(DEFAULT_DONE_MARKER, 1, args.timeout or 0):
        raise PlatformError(problem)
    keys: dict[str, dict[str, Any]] = {}
    for session in _mira_sessions(root):
        try:
            keys[_entry_key(session)] = session
        except PlatformError as exc:
            print(f"[WARN] 略過：{exc}")

    def look() -> list[tuple[str, dict[str, Any]]] | None:
        found, running = [], False
        for key, session in keys.items():
            try:
                now = platform_mira.status(runner, key)
            except platform_mira.MiraError as exc:
                found.append((session["address"], {"key": key, "state": "failed", "why": str(exc), "task": None}))
                continue
            if now["archived"]:
                continue
            if now["state"] == "running":
                running = True
            elif now["state"] == "asking" or now["task"] != session.get("mira_seen"):
                found.append((session["address"], now))
        return found if found or not running else None

    found = platform_mira.poll(look, args.timeout, 10)
    if found is None:
        print(f"[FAIL] 等待逾時（已等 {args.timeout} 秒），還沒有子 session 結算")
        return 1
    if not found:
        print("[FAIL] 沒有進行中的子 session 可等（都看過或已封存）")
        return 1
    for name, now in found:
        if now["state"] == "done":
            print(f"[OK] {name}（{now['key']}）這一輪已結算，請讀回報並巡檢全部 sessions")
        else:
            print(f"[FAIL] {name}（{now['key']}）：{now['why']}")
    if seen := {now["key"]: now["task"] for _, now in found if now["task"]}:
        _mark_seen(root, seen)
    return 0 if all(now["state"] == "done" for _, now in found) else 1


def _mira_wait_done(root: Path, args: argparse.Namespace, key: str, runner: Runner) -> int:
    marker = args.marker.strip()

    def look() -> dict[str, Any] | None:
        now = platform_mira.status(runner, key)
        return None if now["state"] == "running" else now

    now = platform_mira.poll(look, args.timeout, args.poll_interval)
    if now is None:
        print(f"[FAIL] 等待 {args.address} 完成逾時（已等 {int(args.timeout)} 秒）")
        return 1
    if now["state"] != "done":
        print(f"[FAIL] {args.address}（{key}）：{now['why']}")
        return 1
    if not has_real_done_marker(now["text"], marker):
        print(f"[FAIL] {args.address}（{key}）這一輪已結束，但回覆沒有單獨一行完成標記「{marker}」，不算做完；請 read 看它停在哪")
        return 1
    print(f"[OK] {args.address}（{key}）已印出完成標記「{marker}」且已結算")
    if any(s.get("mira_address") == key for s in (read_state(root)[0] or {}).get("sessions") or []):
        _mark_seen(root, {key: now["task"]})
    _record_session_end(root, {key}, keys=("mira_address",))
    return 0


def _mira_read(args: argparse.Namespace, key: str, runner: Runner) -> int:
    if args.lines < 1:
        raise PlatformError(f"--lines 必須 ≥ 1，收到：{args.lines}")
    now = platform_mira.status(runner, key)
    print("\n".join(now["text"].splitlines()[-args.lines:]))
    if now["state"] == "running":
        print(f"[INFO] {args.address} 還在跑，以上是目前的文字")
    elif now["state"] != "done":
        print(f"[FAIL] {args.address}（{key}）：{now['why']}")
        return 1
    return 0


def _mira_broadcast(root: Path, text: str, runner: Runner) -> int:
    sessions = _mira_sessions(root)
    if not sessions:
        print("state.json 沒有進行中子 session，不用通知")
        return 0
    failed = 0
    for session in sessions:  # one that cannot be reached never hides the message from the rest
        try:
            key = _entry_key(session)
            if platform_mira.get_row(runner, key).get("archived"):
                print(f"[INFO] {session['address']} 已封存，不用通知")
                continue
            platform_mira.send(runner, key, text)
            print(f"[OK] 已通知 {session['address']}")
        except (PlatformError, platform_mira.MiraError) as exc:
            failed += 1
            print(f"[FAIL] 沒通知到 {session['address']}：{exc}")
    return 1 if failed else 0


def _mira_takeover(root: Path, args: argparse.Namespace, runner: Runner) -> int:
    if not args.address:
        if args.timeout is not None:
            raise PlatformError("等新主接管要給它的位址：takeover <新主位址> --timeout <秒>")
        mine = os.environ.get(platform_mira.SESSION_ENV) or ""
        if not platform_mira.KEY_RE.fullmatch(mine):
            raise PlatformError(f"這個對話不在 Mira 裡（沒有 {platform_mira.SESSION_ENV}），沒辦法回報接管；"
                                "舊主請給位址：takeover <新主位址>")
        if args.dry_run:
            print(f"會把 {mine} 寫進 state.json 的 coordinator.mira_address（回報已接管）")
            return 0
        now = dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")
        _update_state(root, lambda data: data.update(coordinator={"mira_address": mine, "taken_over_at": now}))
        print(f"[OK] {TAKEOVER_WORD}：{mine}")
        return 0
    key = _mira_key(root, args.address)
    timeout = args.timeout or 0
    if problem := _validate_wait_done_args(TAKEOVER_WORD, 5, timeout):
        raise PlatformError(problem)
    if args.dry_run:
        print(f"每 5 秒看一次 state.json 的 coordinator.mira_address 是不是 {key}，最多等 {timeout:g} 秒；是才可退出舊主，並照設定封存舊主")
        return 0

    def look() -> tuple[bool, str] | None:
        data, problem = read_state(root)
        if data is None:
            return False, problem
        taken = (data.get("coordinator") or {}).get("mira_address") == key
        now = platform_mira.status(runner, key)
        if now["archived"]:
            return False, "已經封存，沒有人接手"
        if now["state"] in ("failed", "asking"):
            return False, str(now["why"])
        if taken:
            return True, ""
        return (False, "這一輪已經結束卻沒有接管") if now["state"] == "done" else None

    ok, why = platform_mira.poll(look, timeout, 5) or (False, f"還沒回報「{TAKEOVER_WORD}」")
    if ok:
        print(f"[OK] {args.address} 已回報「{TAKEOVER_WORD}」，舊主可以退出")
        return _archive_old_main(root, "mira", lambda: platform_mira.field(
            platform_mira.get_row(runner, key), "spawnedFrom", str, "sessions", optional=True), runner)
    print(f"[FAIL] {args.address}：{why}，舊主先別退出，也沒封存舊主")
    return 1


def _rotate_handoff(root: Path, handoff: str, required: bool = True, dry_run: bool = False) -> str:
    """The handoff file the new coordinator reads: the main branch's copy when the main session sits on a feature
 branch (tools/state_store.py); when there is none anywhere, raises, or with required=False keeps the name given."""
    found = state_store.handoff_file(root, handoff, write=not dry_run)
    if found is None and not required:
        return handoff
    if found is None:
        raise PlatformError(f"找不到交接檔 {handoff}（工作目錄和主幹都沒有）：沒開新主；先寫好交接檔")
    return Path(found).resolve().relative_to(root.resolve()).as_posix() if Path(found).resolve().is_relative_to(
        root.resolve()) else found


def _mira_rotate(root: Path, args: argparse.Namespace, runner: Runner) -> int:
    role, engine = _role(root, "coordinator")
    _mira_sessions(root)  # the new coordinator reports through state.json: unusable means nothing is opened
    handoff = _rotate_handoff(root, args.handoff, dry_run=args.dry_run)
    steps = plan_rotate("mira", role, engine, handoff, cwd=str(root.resolve()))
    if args.dry_run:
        return execute(steps, dry_run=True)
    key = platform_mira.open_session(runner, steps[0][1])
    print(f"[OK] 已開新主 {key}")
    execute(steps[1:])
    print(f"背景跑 `platform_ctl.py takeover {key} --timeout 900`，結束碼 0 後舊主才退出")
    return 0


def _mira_spawn(root: Path, args: argparse.Namespace, name: str, steps: list[Step], runner: Runner) -> int:
    if args.dry_run:
        return execute(steps, dry_run=True)
    data, _ = read_state(root)
    old = next((s for s in (data or {}).get("sessions") or [] if s["address"] == name and s.get("mira_address")), None)
    if old:  # registering replaces the entry: a conversation still open would drop out of every patrol
        row = platform_mira.find_row(runner, _entry_key(old))
        if row is not None and not row.get("archived"):
            raise PlatformError(f"{name} 已經有一個還沒封存的對話（{old['mira_address']}）：先 archive 它，或用 --name 換名稱")
    key = platform_mira.open_session(runner, next(payload for kind, payload in steps if kind == "run"))
    print(f"[OK] 已開 {name}（Mira 位址 {key}）")
    execute([step for step in steps if step[0] == "note"])
    print(register_session(root, name, args.role, args.worktree, args.spec, None, mira_address=key))
    _record_session_start(root, args.role, name, args.spec)
    return 0


def _mira_action(root: Path, args: argparse.Namespace, runner: Runner) -> int:
    """wait_any, wait_done, read, send, broadcast, archive, rotate and takeover on runtime.platform: mira."""
    if args.action == "rotate":
        return _mira_rotate(root, args, runner)
    if args.action == "takeover":
        return _mira_takeover(root, args, runner)
    if args.action in ("wait_any", "broadcast"):
        if args.action == "wait_any":
            steps = plan_wait_any("mira", args.bg, args.timeout)
        if args.dry_run:
            keys = [_entry_key(s) for s in _mira_sessions(root)]
            if args.action == "broadcast":
                steps = plan_broadcast("mira", keys, args.text)
            else:
                steps += [("run", platform_mira.row_argv(key)) for key in keys]
            return execute(steps, dry_run=True)
        return _mira_wait_any(root, args, runner) if args.action == "wait_any" else _mira_broadcast(root, args.text, runner)
    key = _mira_key(root, args.address)
    if args.action == "wait_done":
        if args.dry_run:
            print(f"輪詢到結算且回覆有完成標記「{args.marker.strip()}」：")
            return execute(plan_read("mira", key), dry_run=True)
        return _mira_wait_done(root, args, key, runner)
    if args.action == "read":
        return execute(plan_read("mira", key), dry_run=True) if args.dry_run else _mira_read(args, key, runner)
    if args.action == "send":
        if args.dry_run:
            return execute(plan_send("mira", key, args.text), dry_run=True)
        platform_mira.send(runner, key, args.text)
        print(f"[OK] 已傳給 {args.address}（{key}）")
        return 0
    if args.dry_run:
        return execute(plan_archive("mira", key), dry_run=True)
    platform_mira.archive(runner, key)
    print(f"[OK] 已封存 {args.address}（{key}），對話保留在 Mira")
    _record_session_end(root, {key}, keys=("mira_address",))
    return 0


MIRA_ACTIONS = ("wait_any", "wait_done", "read", "send", "broadcast", "archive", "rotate", "takeover")


def main(argv: list[str] | None = None, runner: Runner = _default_runner) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    parser = argparse.ArgumentParser(description="平台動作")
    parser.add_argument("--project", default=".")
    parser.add_argument("--platform", choices=sorted(ALLOWED_RUNTIME_PLATFORMS))
    parser.add_argument("--dry-run", action="store_true", help="只印指令，不執行")
    sub = parser.add_subparsers(dest="action", required=True)
    spawn = sub.add_parser("spawn")
    spawn.add_argument("--role", required=True)
    spawn.add_argument("--task", required=True)
    spawn.add_argument("--worktree", required=True)
    spawn.add_argument("--needs", action="append", default=[], choices=CAPABILITIES)
    spawn.add_argument("--on")
    spawn.add_argument("--name")
    spawn.add_argument("--spec", help="這個 session 做哪份規格（state.json 的 specs id）；不給就照工作資料夾的分支名猜")
    spawn.add_argument("--done-marker", help=f"要求子 session 結束時單獨印在畫面最後的完成標記（預設 {DEFAULT_DONE_MARKER}）")
    spawn.add_argument("--index", type=_positive_int, default=1, help="崗位列了多個模型時用第幾個（從 1 算）")
    wait = sub.add_parser("wait_any")
    wait.add_argument("--bg", action="store_true", help="宣告這個指令已在背景執行")
    wait.add_argument("--timeout", type=int)
    wdone = sub.add_parser("wait_done", help="等待指定子 session 印出完成標記且已結束或閒置完成（不使用 hc wait --output）")
    wdone.add_argument("address", help="目標子 session 名稱或位址")
    wdone.add_argument("--marker", default=DEFAULT_DONE_MARKER, help=f"完成標記文字（預設 {DEFAULT_DONE_MARKER}）")
    wdone.add_argument("--bg", action="store_true", help="背景執行相容旗標")
    wdone.add_argument("--timeout", type=float, default=1800.0, help="最長等待秒數（預設 1800）")
    wdone.add_argument("--poll-interval", type=float, default=5.0, help="輪詢間隔秒數（預設 5）")
    read = sub.add_parser("read")
    read.add_argument("address")
    read.add_argument("--lines", type=int, default=200)
    send = sub.add_parser("send")
    send.add_argument("address")
    send.add_argument("text")
    broadcast = sub.add_parser("broadcast")
    broadcast.add_argument("text")
    accept = sub.add_parser("accept", help="主 session 驗收通過後回報：照設定封存或保留，並從 sessions 移除")
    accept.add_argument("address", help="子 session 名稱或位址（要登記在 sessions）")
    archive = sub.add_parser("archive")
    archive.add_argument("address")
    rotate = sub.add_parser("rotate")
    rotate.add_argument("--handoff", default="HANDOFF.md")
    takeover = sub.add_parser("takeover")
    takeover.add_argument("address", nargs="?", help="新主位址；新主回報自己接管時不填")
    takeover.add_argument("--timeout", type=float, help="舊主最多等幾秒（不填只看一次）")
    triage = sub.add_parser("triage_auth", help="自動分辨 herdr 的 blocked (auth) 通知真假（真實阻塞／仍在工作／已完成待收件）")
    triage.add_argument("addresses", nargs="+")
    triage.add_argument("--json", action="store_true")
    machines = sub.add_parser("machines", help="列出目前已註冊的遠端機器清單")
    machines.add_argument("--json", action="store_true")
    caps = sub.add_parser("capabilities", help="查詢目前平台支援的能力與退路")
    caps.add_argument("--json", action="store_true")
    caps.add_argument("--check", help=f"檢查單一能力是否支援（可用：{', '.join(CAPABILITY_LABELS)}）")
    run = sub.add_parser("exec")
    run.add_argument("--timeout", type=int, default=60)
    run.add_argument("--on")
    run.add_argument("argv", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    root = Path(args.project)

    try:
        platform = args.platform or load_valid_config(project_root=root)["runtime"]["platform"]
        if platform == NO_PLATFORM and args.action not in NO_PLATFORM_OK:
            raise PlatformError(NO_HELPER_MSG)
        if args.action == "capabilities":
            cap = platform_capabilities(platform)
            if args.check is not None:
                if args.check not in CAPABILITY_LABELS:
                    raise PlatformError(
                        f"不認得的平台能力 {args.check!r}（可用：{', '.join(CAPABILITY_LABELS)}）"
                    )
                supported = bool(cap[args.check])
                label = CAPABILITY_LABELS[args.check]
                msg = (
                    f"[OK] 目前平台支援 {label}（{args.check}）"
                    if supported
                    else f"[INFO] 目前平台不支援 {label}（{args.check}）：{CAPABILITY_FALLBACKS[args.check]}"
                )
                if args.json:
                    print(json.dumps({
                        "platform": platform,
                        "capability": args.check,
                        "supported": supported,
                        "doc": cap["doc"],
                        "message": msg,
                    }, ensure_ascii=False, indent=2))
                else:
                    print(msg)
                return 0 if supported else 1
            if args.json:
                print(json.dumps(cap, ensure_ascii=False, indent=2))
            else:
                print(format_capabilities(cap))
            return 0
        if args.action == "accept":
            return _accept(root, platform, args, runner)
        if args.action == "spawn":
            if args.name is not None:
                validate_session_name(args.name)
            check_spec_flag(root, args.spec)  # before anything starts
            if args.role in HANDOFF_WARNED_ROLES:
                _warn_handoff(root)
            role, engine = _role(root, args.role, args.index)
            check_task_file(args.task, args.worktree)
            if platform in REGISTERING_PLATFORMS:  # before an account is picked: that may already prepare a machine
                try:
                    require_state(root)
                except PlatformError as exc:
                    if not args.dry_run:
                        raise
                    print(f"[WARN] 正式執行會拒絕：{exc}")
            account = _pick_account(root, engine, role=role, on=args.on, runner=runner) if platform == "herdr" else None
            effective_on = args.on or (account.get("on") if account else None)
            runtime = load_valid_config(project_root=root)["runtime"]
            name = args.name or _terminal_name(args.role, args.task)
            steps = plan_spawn(platform, args.role, role, engine, args.task, args.worktree, args.needs, name,
                               args.on, account, runtime.get("autocompact_tokens"),
                               runtime.get("auto_trust_worktree", True), main_repo(args.worktree),
                               done_marker=args.done_marker)
            if platform == "mira":
                return _mira_spawn(root, args, name, steps, runner)
            captured: list[str] = []
            code = execute(steps, runner=runner, dry_run=args.dry_run, captured=captured)
            if code == 0 and platform == "herdr" and not args.dry_run:
                hc_addr = _capture_remote_address(captured, effective_on)
                print(register_session(root, name, args.role, args.worktree, args.spec, account,
                                       machine=effective_on, hc_address=hc_addr))
                _record_session_start(root, args.role, name, args.spec)
            return code
        elif platform == "mira" and args.action in MIRA_ACTIONS:
            if args.action == "wait_done" and (problem := _validate_wait_done_args(args.marker, args.poll_interval, args.timeout)):
                raise PlatformError(problem)
            return _mira_action(root, args, runner)
        elif args.action == "wait_any":
            steps = plan_wait_any(platform, args.bg, args.timeout)
            if platform == "herdr" and not args.dry_run:
                return wait_herdr(steps[0][1], runner=runner)
        elif args.action == "wait_done":
            arg_err = _validate_wait_done_args(args.marker, args.poll_interval, args.timeout)
            if arg_err is not None:
                print(f"[FAIL] {arg_err}")
                return 1
            if platform != "herdr":
                print(f"[INFO] 幫手完成時會自動通知，不用輪詢（{platform} 平台）；收到通知後讀回報並巡檢全部 sessions")
                return 0
            if args.dry_run:
                print(f"輪詢 hc ls --all --json 與 hc read {args.address}，直到出現完成標記「{args.marker.strip()}」且已結束／閒置完成")
                return 0
            code = wait_for_done(
                args.address,
                args.marker,
                runner=runner,
                root=root,
                timeout=args.timeout,
                poll_interval=args.poll_interval,
            )
            if code == 0:
                _record_session_end(root, {args.address}, keys=("address", "hc_address"))
            return code
        elif args.action == "read":
            target = resolve_herdr_addresses([args.address], runner=runner, root=root, dry_run=args.dry_run)[0] if platform == "herdr" else args.address
            steps = plan_read(platform, target, args.lines)
        elif args.action == "send":
            target = resolve_herdr_addresses([args.address], runner=runner, root=root, dry_run=args.dry_run)[0] if platform == "herdr" else args.address
            steps = plan_send(platform, target, args.text)
        elif args.action == "broadcast":
            addrs = _session_addresses(root)
            if platform == "herdr":
                addrs = resolve_herdr_addresses(addrs, runner=runner, root=root, dry_run=args.dry_run)
            steps = plan_broadcast(platform, addrs, args.text)
        elif args.action == "archive":
            target = resolve_herdr_addresses([args.address], runner=runner, root=root, dry_run=args.dry_run)[0] if platform == "herdr" else args.address
            steps = plan_archive(platform, target)
            code = execute(steps, runner=runner, dry_run=args.dry_run)
            if code == 0 and platform == "herdr" and not args.dry_run:
                _record_session_end(root, {args.address, target}, keys=("address",))
            return code
        elif args.action == "rotate":
            role, engine = _role(root, "coordinator")
            runtime = load_valid_config(project_root=root)["runtime"]
            steps = plan_rotate(platform, role, engine, _rotate_handoff(root, args.handoff, required=False, dry_run=args.dry_run),
                                cwd=str(root.resolve()),
                                auto_trust=runtime.get("auto_trust_worktree", True))
        elif args.action == "takeover":
            if platform != "herdr":
                print(
                    f"無法起新主，請使用者轉告（{platform} 平台）：新對話單獨印一行「{TAKEOVER_WORD}」，"
                    "由使用者轉告後舊主才停止派工；舊主的對話程式封存不了，留給使用者自己處理"
                )
                return 0
            if not args.address and args.timeout is not None:
                print("[FAIL] 等新主接管要給它的位址：takeover <新主位址> --timeout <秒>")
                return 1
            if not args.address:
                mine = os.environ.get("HC_TERMINAL_ID")
                if not mine:
                    print("[FAIL] 這個對話不在 herdr 分頁裡（沒有 HC_TERMINAL_ID），沒辦法回報接管；舊主請給位址：takeover <新主位址>")
                    return 1
                return execute([("run", ["hc", "label", mine, TAKEOVER_LABEL])], runner, args.dry_run)
            target = resolve_herdr_addresses([args.address], runner=runner, root=root, dry_run=args.dry_run)[0]
            get_argv = ["hc", "get", target]
            if args.dry_run:
                return execute([("run", get_argv)], dry_run=True)
            timeout = args.timeout or 0
            if problem := _validate_wait_done_args(TAKEOVER_LABEL, 5, timeout):
                print(f"[FAIL] {problem}")
                return 1
            deadline = time.monotonic() + timeout
            while True:
                code, answer, err = runner(get_argv, {**os.environ, "MSYS_NO_PATHCONV": "1"})
                try:
                    terminal = json.loads(answer) if code == 0 else None
                except ValueError:
                    terminal = None
                if not isinstance(terminal, dict):
                    print(f"[FAIL] 查不到 {args.address}，舊主先別退出，也沒封存舊主：{(err or answer).strip()[:200]}")
                    return 1
                if not _is_live_terminal(terminal):
                    print(f"[FAIL] {args.address} 已經結束，沒有人接手，舊主先別退出，也沒封存舊主")
                    return 1
                if (terminal.get("labels") or {}).get("takeover") == "1":
                    print(f"[OK] {args.address} 已回報「{TAKEOVER_WORD}」，舊主可以退出")
                    return _archive_old_main(root, "herdr", lambda: terminal.get("parent"), runner)
                left = deadline - time.monotonic()
                if left <= 0:
                    print(f"[FAIL] {args.address} 還沒回報「{TAKEOVER_WORD}」，舊主先別退出，也沒封存舊主")
                    return 1
                time.sleep(min(5, left))
        elif args.action == "triage_auth":
            if platform != "herdr":
                results = [
                    {
                        "target": addr,
                        "address": addr,
                        "status": "not_applicable",
                        "false_positive": True,
                        "action": "此平台不會產生認證阻塞通知，不用處置",
                    }
                    for addr in args.addresses
                ]
                if args.json:
                    print(json.dumps(results, ensure_ascii=False, indent=2))
                else:
                    print(f"[INFO] 此平台不會產生認證阻塞通知，不用處置（{platform} 平台）")
                return 0
            if args.dry_run:
                for addr in args.addresses:
                    print(f"hc read {addr} --lines 40")
                return 0
            results = triage_blocked_auth(args.addresses, runner=runner, root=root)
            if args.json:
                print(json.dumps(results, ensure_ascii=False, indent=2))
            else:
                for item in results:
                    tag = "[INFO]" if item["false_positive"] else "[WARN]"
                    print(f"{tag} {item['address']}（{item['status']}）：{item['action']}")
            return 0 if all(item["false_positive"] for item in results) else 1
        elif args.action == "machines":
            if platform != "herdr":
                if args.json:
                    print(json.dumps({"machines": []}, ensure_ascii=False, indent=2))
                else:
                    print(f"[INFO] 此平台不支援遠端機器清單，僅本機執行（{platform} 平台）")
                return 0
            if args.dry_run:
                print("hc machine ls --json")
                return 0
            code, names, err = list_herdr_machines(runner=runner)
            if code != 0:
                print(f"[FAIL] 查不到 herdr 已註冊機器：{err}")
                return code
            if args.json:
                print(json.dumps({"machines": names}, ensure_ascii=False, indent=2))
            elif names:
                print("已註冊 herdr 機器：" + "、".join(names))
            else:
                print("已註冊 herdr 機器：（無，僅本機）")
            return 0
        else:
            if platform == "mira" and args.on is not None:
                raise PlatformError(MIRA_LOCAL_ONLY)
            command = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
            if platform != "herdr":
                print(f"{platform} 平台直接在本機跑：{shlex.join(command)}")
                return 0
            steps = plan_exec(command, args.timeout, args.on)
    except (PlatformError, OSError, ValueError) as exc:
        print(f"[FAIL] {exc}")
        return 2
    return execute(steps, runner=runner, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
