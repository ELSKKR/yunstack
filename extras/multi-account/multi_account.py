"""Optional multi-account add-on: pick which Claude account a new session runs on.

Not part of the core. It reads only the usage files its own status line writer leaves behind,
never a login token (see README.md for the terms-of-service disclaimer).

Rules:
- Among accounts whose 5-hour usage is below their threshold, pick the one furthest behind on
  the week (week used % minus the share of the week gone); ties go to config order.
- An account with no usable reading is 未計入. It is picked only when no account with a
  reading is usable, so a fresh setup can still start and get its first reading.
- week_threshold (default 100) does the same for the week: at or over it the account counts as a full week.
- Every account at its threshold (or a full week): 停派, with the reason and refresh time per account
  and the earliest refresh, which dispatch writes into state.json's mode.wake_at and wakes at.

Usage:
  python extras/multi-account/multi_account.py pick [--config .yunstack/accounts.local.yaml]
  python extras/multi-account/multi_account.py statusline --account <代號> [--dir <讀數資料夾>]
"""
from __future__ import annotations

import argparse
import datetime as dt
import inspect
import json
import math
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.workflow_config import parse_yaml_text  # noqa: E402

HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = Path(".yunstack") / "accounts.local.yaml"
DEFAULT_READINGS_DIR = "~/.yunstack/usage"
WEEK_SECONDS = 7 * 24 * 3600
ACCOUNT_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,32}")  # it becomes a file name
ACCOUNT_KEYS = ("config_dir", "five_hour_threshold", "week_threshold")
AGY_ACCOUNT_KEYS = ("on", "user", "five_hour_min_remaining", "week_min_remaining", "trust_file")
DEFAULT_AGY_TRUST_FILE = "~/.gemini/antigravity-cli/settings.json"
EFFORT_TOKENS = frozenset({"none", "low", "medium", "high", "xhigh", "max"})
USABLE, AT_THRESHOLD, WEEK_FULL, NOT_COUNTED = "可用", "到門檻", "週用量已滿", "未計入"


def _default_runner(argv: list[str], env: dict[str, str], stdin_text: str | None = None) -> tuple[int, str, str]:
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


def _invoke_runner(runner: Callable[..., tuple[int, str, str]], argv: list[str], env: dict[str, str],
                   stdin_text: str | None = None) -> tuple[int, str, str]:
    if stdin_text is None:
        return runner(argv, env)
    if runner is _default_runner:
        return _default_runner(argv, env, stdin_text)
    try:
        params = list(inspect.signature(runner).parameters.values())
    except (TypeError, ValueError):
        params = []
    positional = [
        p for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if len(positional) >= 3 or any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params):
        return runner(argv, env, stdin_text)
    if any(p.kind == inspect.Parameter.KEYWORD_ONLY and p.name == "stdin_text" for p in params) or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params
    ):
        return runner(argv, env, stdin_text=stdin_text)
    raise ValueError("runner 不支援傳入 stdin_text，拒絕執行寫入指令以免寫成空檔")


def load_config(path: Path) -> dict[str, Any]:
    data = parse_yaml_text(path.read_text(encoding="utf-8"))
    errors = [
        f"不認得的欄位 {key}（認得：readings_dir、accounts、antigravity）"
        for key in data
        if key not in ("readings_dir", "accounts", "antigravity")
    ]
    raw_readings_dir = data.get("readings_dir")
    if "readings_dir" in data and raw_readings_dir is not None:
        if not isinstance(raw_readings_dir, str) or not raw_readings_dir.strip():
            errors.append(f"readings_dir 必須是非空資料夾路徑字串，收到：{raw_readings_dir!r}")
    raw = data.get("accounts")
    raw_agy = data.get("antigravity")
    if "accounts" in data and (not isinstance(raw, dict) or not raw):
        errors.append("accounts 必須至少有一個帳號")
        raw = {}
    elif "accounts" not in data and "antigravity" not in data:
        errors.append("accounts 必須至少有一個帳號")
        raw = {}
    else:
        raw = raw or {}

    accounts = []
    for name, fields in raw.items():
        if not ACCOUNT_ID_RE.fullmatch(str(name)):
            errors.append(f"帳號代號 {name} 只能用英數、- 與 _（最多 32 字）")
        if not isinstance(fields, dict):
            errors.append(f"{name} 必須是設定段")
            continue
        errors += [f"{name} 不認得的欄位 {key}（認得：{'、'.join(ACCOUNT_KEYS)}）" for key in fields if key not in ACCOUNT_KEYS]
        threshold = fields.get("five_hour_threshold")
        if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not math.isfinite(threshold) or not 0 < threshold <= 100:
            errors.append(f"{name} 的 five_hour_threshold 必須是 0 到 100 之間的百分比，收到：{threshold!r}")
        week = fields.get("week_threshold", 100)
        if isinstance(week, bool) or not isinstance(week, (int, float)) or not math.isfinite(week) or not 0 < week <= 100:
            errors.append(f"{name} 的 week_threshold 必須是 0 到 100 之間的百分比（選填，預設 100），收到：{week!r}")
        config_dir = fields.get("config_dir")
        if config_dir is not None and not (isinstance(config_dir, str) and config_dir.strip()):
            errors.append(f"{name} 的 config_dir 必須是資料夾路徑，收到：{config_dir!r}")
        accounts.append({"id": str(name), "threshold": threshold, "week_threshold": week,
                         "config_dir": str(Path(config_dir).expanduser()) if isinstance(config_dir, str) and config_dir else None})

    agy_accounts = []
    if "antigravity" in data:
        if not isinstance(raw_agy, dict) or not raw_agy:
            errors.append("antigravity 必須至少有一個帳號")
            raw_agy = {}
        for name, fields in raw_agy.items():
            if not ACCOUNT_ID_RE.fullmatch(str(name)):
                errors.append(f"antigravity 帳號代號 {name} 只能用英數、- 與 _（最多 32 字）")
            if fields is None:
                fields = {}
            if not isinstance(fields, dict):
                errors.append(f"antigravity.{name} 必須是設定段")
                continue
            errors += [
                f"antigravity.{name} 不認得的欄位 {key}（認得：{'、'.join(AGY_ACCOUNT_KEYS)}）"
                for key in fields
                if key not in AGY_ACCOUNT_KEYS
            ]
            on = fields.get("on")
            if on is not None and not (isinstance(on, str) and on.strip()):
                errors.append(f"antigravity.{name} 的 on 必須是非空字串，收到：{on!r}")
            user = fields.get("user")
            if user is not None and not (isinstance(user, str) and user.strip()):
                errors.append(f"antigravity.{name} 的 user 必須是非空字串，收到：{user!r}")
            five_min = fields.get("five_hour_min_remaining", 10)
            five_min_valid = (
                not isinstance(five_min, bool)
                and isinstance(five_min, (int, float))
                and math.isfinite(five_min)
                and 0 < five_min <= 100
            )
            if not five_min_valid:
                errors.append(f"antigravity.{name} 的 five_hour_min_remaining 必須是 0 到 100 之間的百分比，收到：{five_min!r}")
            week_min = fields.get("week_min_remaining", 0)
            week_min_valid = (
                not isinstance(week_min, bool)
                and isinstance(week_min, (int, float))
                and math.isfinite(week_min)
                and 0 <= week_min < 100
            )
            if not week_min_valid:
                errors.append(f"antigravity.{name} 的 week_min_remaining 必須是 0 到 100（不含 100）之間的百分比，收到：{week_min!r}")
            trust_file = fields.get("trust_file")
            if trust_file is not None and not (isinstance(trust_file, str) and trust_file.strip()):
                errors.append(f"antigravity.{name} 的 trust_file 必須是非空字串，收到：{trust_file!r}")
            on_str = on.strip() if isinstance(on, str) else None
            user_str = user.strip() if isinstance(user, str) else on_str
            if five_min_valid and week_min_valid:
                agy_accounts.append({
                    "id": str(name),
                    "on": on_str,
                    "user": user_str,
                    "five_hour_min_remaining": float(five_min),
                    "week_min_remaining": float(week_min),
                    "trust_file": trust_file.strip() if isinstance(trust_file, str) else None,
                })

    if errors:
        raise ValueError(f"{path} 有誤：" + "；".join(errors))
    # A relative readings_dir is relative to the project (the folder holding .yunstack/).
    readings_dir = path.resolve().parent.parent / Path(str(data.get("readings_dir") or DEFAULT_READINGS_DIR)).expanduser()
    return {"accounts": accounts, "antigravity": agy_accounts, "readings_dir": readings_dir}


def read_usage(readings_dir: Path, account_id: str) -> Any:
    try:
        return json.loads((readings_dir / f"{account_id}.json").read_text(encoding="utf-8")).get("rate_limits")
    except (OSError, ValueError, AttributeError):
        return None


def evaluate(account: dict[str, Any], rate_limits: Any, now: float) -> dict[str, Any]:
    row = {"id": account["id"], "threshold": account["threshold"], "config_dir": account["config_dir"],
           "week_threshold": account.get("week_threshold", 100),
           "five": None, "week": None, "pace": None, "resets_at": None, "status": NOT_COUNTED}
    try:
        five, week = rate_limits["five_hour"], rate_limits["seven_day"]
        five_used, five_reset = float(five["used_percentage"]), float(five["resets_at"])
        week_used, week_reset = float(week["used_percentage"]), float(week["resets_at"])
    except (KeyError, TypeError, ValueError):
        return row
    if five_reset <= now:  # the window reset after the reading was written
        five_used = 0.0
    if week_reset <= now:
        week_used = 0.0
        week_reset += WEEK_SECONDS * ((now - week_reset) // WEEK_SECONDS + 1)
    week_gone = max(0.0, min(100.0, (WEEK_SECONDS - (week_reset - now)) / WEEK_SECONDS * 100))
    row.update(five=five_used, week=week_used, pace=week_used - week_gone)
    if week_used >= row["week_threshold"]:
        row.update(status=WEEK_FULL, resets_at=week_reset)
    elif five_used >= account["threshold"]:
        row.update(status=AT_THRESHOLD, resets_at=five_reset)
    else:
        row["status"] = USABLE
    return row


def _parse_utc_timestamp(raw: str) -> tuple[float | None, bool]:
    """Parse optional UTC timestamp from `agy usage`. Returns (unix_seconds_or_None, is_invalid)."""
    text = raw.strip()
    if not text:
        return None, False
    cleaned = text
    if cleaned.endswith("UTC"):
        cleaned = cleaned[:-3].strip()
    if cleaned.endswith("Z") or cleaned.endswith("z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(cleaned)
    except ValueError:
        return None, True
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.timestamp(), False


def parse_agy_usage(text: str | None) -> dict[str, dict[str, Any]]:
    """Parse tab-separated 4-column `agy usage` output and retain Gemini model groups."""
    groups: dict[str, dict[str, Any]] = {}
    if not isinstance(text, str) or not text.strip():
        return groups
    for line in text.splitlines():
        if "\t" not in line:
            continue
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        group = parts[0].strip()
        label = parts[1].strip().lower()
        pct_raw = parts[2].strip()
        reset_raw = parts[3].strip() if len(parts) >= 4 else ""
        if "gemini" not in group.lower():
            continue
        if label == "five hour limit remaining":
            window = "five_hour"
        elif label == "weekly limit remaining":
            window = "seven_day"
        else:
            continue
        if not pct_raw.endswith("%"):
            continue
        try:
            remaining = float(pct_raw[:-1].strip())
        except ValueError:
            continue
        if not 0.0 <= remaining <= 100.0:
            continue
        resets_at, invalid_reset = _parse_utc_timestamp(reset_raw)
        groups.setdefault(group, {})[window] = {
            "remaining": remaining,
            "resets_at": resets_at,
            "invalid_reset": invalid_reset,
        }
    return groups


def _model_tokens(name: str) -> list[str]:
    return [tok for tok in re.findall(r"[a-z0-9.]+", name.lower()) if tok not in EFFORT_TOKENS]


def _group_remaining_key(group_data: dict[str, Any]) -> tuple[float, float, float]:
    five = group_data.get("five_hour", {}).get("remaining")
    week = group_data.get("seven_day", {}).get("remaining")
    vals = [v for v in (five, week) if isinstance(v, (int, float))]
    lowest = min(vals) if vals else 101.0
    return (lowest, five if isinstance(five, (int, float)) else 101.0, week if isinstance(week, (int, float)) else 101.0)


def select_agy_group(groups: dict[str, dict[str, Any]], model: str | None) -> tuple[str | None, dict[str, Any] | None]:
    """Match the role's model to its Gemini quota group; when unmatched, pick the group with the lowest remaining quota."""
    if not groups:
        return None, None
    if model:
        norm_model = re.sub(r"[^a-z0-9]", "", model.lower())
        for name, data in groups.items():
            if re.sub(r"[^a-z0-9]", "", name.lower()) == norm_model:
                return name, data
        tokens = _model_tokens(model)
        distinctive = [t for t in tokens if t != "gemini"]
        non_num = [t for t in distinctive if not re.fullmatch(r"[0-9.]+", t)]
        exact_matches: list[tuple[int, tuple[float, float, float], str]] = []
        partial_matches: list[tuple[int, tuple[float, float, float], str]] = []
        for name, data in groups.items():
            g_tokens = set(re.findall(r"[a-z0-9.]+", name.lower()))
            if distinctive and all(t in g_tokens for t in distinctive):
                exact_matches.append((-len(distinctive), _group_remaining_key(data), name))
            elif non_num and any(t in g_tokens for t in non_num):
                hits = sum(1 for t in non_num if t in g_tokens)
                partial_matches.append((-hits, _group_remaining_key(data), name))
        candidates = exact_matches or partial_matches
        if candidates:
            candidates.sort()
            chosen = candidates[0][2]
            return chosen, groups[chosen]
    lowest_name = min(groups, key=lambda name: _group_remaining_key(groups[name]))
    return lowest_name, groups[lowest_name]


def evaluate_agy(account: dict[str, Any], usage_text: str | None, now: float,
                 model: str | None = None) -> dict[str, Any]:
    five_min = float(account.get("five_hour_min_remaining", 10))
    week_min = float(account.get("week_min_remaining", 0))
    groups = parse_agy_usage(usage_text)
    group_name, group_data = select_agy_group(groups, model)
    row: dict[str, Any] = {
        "id": account["id"],
        "engine": "antigravity",
        "on": account.get("on"),
        "user": account.get("user") or account.get("on"),
        "trust_file": account.get("trust_file"),
        "config_dir": None,
        "threshold": 100.0 - five_min,
        "five_min_remaining": five_min,
        "week_min_remaining": week_min,
        "week_threshold": 100.0 - week_min,
        "group": group_name,
        "five": None,
        "week": None,
        "five_rem": None,
        "week_rem": None,
        "pace": None,
        "week_unstarted": False,
        "resets_at": None,
        "status": NOT_COUNTED,
    }
    if not group_data or "five_hour" not in group_data or "seven_day" not in group_data:
        return row
    five = group_data["five_hour"]
    week = group_data["seven_day"]
    if five["invalid_reset"] or week["invalid_reset"]:
        return row

    five_rem, five_reset = float(five["remaining"]), five["resets_at"]
    week_rem, week_reset = float(week["remaining"]), week["resets_at"]
    if five_reset is not None and five_reset <= now:
        five_rem = 100.0
    if week_reset is not None and week_reset <= now:
        week_rem = 100.0
        week_reset += WEEK_SECONDS * ((now - week_reset) // WEEK_SECONDS + 1)

    five_used = 100.0 - five_rem
    week_used = 100.0 - week_rem
    week_is_full = (week_rem <= week_min) if week_min == 0 else (week_rem < week_min)
    five_is_low = five_rem < five_min
    if week_is_full:
        row.update(five=five_used, week=week_used, five_rem=five_rem, week_rem=week_rem,
                   status=WEEK_FULL, resets_at=week_reset)
        return row
    if five_is_low:
        row.update(five=five_used, week=week_used, five_rem=five_rem, week_rem=week_rem,
                   status=AT_THRESHOLD, resets_at=five_reset)
        return row

    if five_reset is None and five_rem < 100.0:
        return row
    if week_reset is None:
        if week_rem < 100.0:
            return row
        pace = -100.0
        week_unstarted = True
    else:
        week_gone = max(0.0, min(100.0, (WEEK_SECONDS - (week_reset - now)) / WEEK_SECONDS * 100))
        pace = week_used - week_gone
        week_unstarted = False

    row.update(five=five_used, week=week_used, five_rem=five_rem, week_rem=week_rem,
               pace=pace, week_unstarted=week_unstarted, status=USABLE)
    return row


def fetch_agy_usage(account: dict[str, Any], runner: Callable[..., tuple[int, str, str]] | None = None,
                    env: dict[str, str] | None = None) -> str | None:
    run = runner or _default_runner
    run_env = {**os.environ, "MSYS_NO_PATHCONV": "1"} if env is None else env
    on = account.get("on")
    argv = ["hc", "exec", "--on", on, "--", "agy", "usage"] if on else ["agy", "usage"]
    code, stdout, _ = _invoke_runner(run, argv, run_env)
    return stdout if code == 0 else None


_REMOTE_AGY_USAGE_CODE = """
import datetime as dt, json, os, re, sys, urllib.parse
from pathlib import Path

since_raw = sys.argv[1]
since = dt.datetime.fromisoformat(since_raw).astimezone() if since_raw else None
needles = [p.replace("\\\\", "/").rstrip("/").lower() for p in sys.argv[2:] if p]
cont = set("abcdefghijklmnopqrstuvwxyz0123456789_.-")

def matches(text):
    nt = text.replace("\\\\\\\\", "/").replace("\\\\", "/").lower()
    for n in needles:
        s = 0
        while True:
            i = nt.find(n, s)
            if i == -1:
                break
            e = i + len(n)
            if e == len(nt) or nt[e] not in cont:
                return True
            s = i + 1
    return False

def to_int(val):
    if val is None or isinstance(val, bool):
        return 0
    try:
        return int(val)
    except (TypeError, ValueError):
        return 0

base = Path.home() / ".gemini" / "antigravity-cli"
brain = base / "brain"
# the workspace Antigravity recorded decides (same rule as tools/transcripts.py); the text only when it recorded none
try:
    convs = dict(json.loads((base / "cache" / "conversation_metadata.json").read_text(encoding="utf-8"))["conversations"])
except (OSError, ValueError, KeyError, TypeError):
    convs = {}

def folders(conv):
    info = convs.get(conv)
    summary = info.get("summary") if isinstance(info, dict) else None
    uris = summary.get("WorkspaceURIs") if isinstance(summary, dict) else None
    if not isinstance(uris, list):
        return []
    return [re.sub("^/(?=[A-Za-z]:)", "", urllib.parse.unquote(u[len("file://"):])).rstrip("/")
            for u in uris if isinstance(u, str) and u.startswith("file://")]

def ours(folder):
    low = folder.lower()
    return any(low == n or low.startswith(n + "/") or (low.startswith(n + "-") and not os.path.exists(folder))
               for n in needles)

files = []
if brain.is_dir():
    for conv in sorted(brain.iterdir()):
        log = conv / ".system_generated" / "logs" / "transcript.jsonl"
        try:
            if not log.is_file():
                continue
            stamp = log.stat().st_mtime
            text = log.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        known = folders(conv.name)
        if any(ours(f) for f in known) if known else matches(text):
            files.append((stamp, str(log), conv.name, text))
files.sort(key=lambda item: (item[0], item[1]))

seen_uuids = set()
replies = {}
seq = 0
for _stamp, _log_path, session, text in files:
    for line in text.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        uid = rec.get("uuid")
        if uid and isinstance(uid, (str, int)) and not isinstance(uid, bool):
            if uid in seen_uuids:
                continue
            seen_uuids.add(uid)
        if not isinstance(rec.get("model"), str):
            continue
        if not any(k in rec for k in ("input_tokens", "cache_read_tokens", "output_tokens")):
            continue
        if since is not None:
            raw_t = rec.get("timestamp") or rec.get("created_at")
            try:
                when = dt.datetime.fromisoformat(str(raw_t)).astimezone()
            except ValueError:
                continue
            if when < since:
                continue
        step = rec.get("step_index")
        if step is not None and not isinstance(step, (dict, list)):
            key = ("step", session, step)
        else:
            key = ("seq", session, seq)
            seq += 1
        replies[key] = (session, rec["model"] or "?", [
            to_int(rec.get("input_tokens")),
            to_int(rec.get("cache_creation_input_tokens") or rec.get("cache_write_tokens")),
            to_int(rec.get("cache_read_tokens") or rec.get("cache_read_input_tokens")),
            to_int(rec.get("output_tokens")),
        ])

totals = {}
for session, model, vals in replies.values():
    c = totals.setdefault((session, model), [0, 0, 0, 0])
    for i in range(4):
        c[i] += vals[i]
rows = [{"session": s, "model": m, "counts": c} for (s, m), c in totals.items()]
print(json.dumps(rows))
"""


def collect_remote_agy_usage(
    config_path: Path,
    projects: list[Path],
    since: dt.datetime | None = None,
    runner: Callable[..., tuple[int, str, str]] | None = None,
) -> tuple[list[tuple[str, str, str, list[int]]], list[str]]:
    """Collect Antigravity token usage from remote accounts in accounts.local.yaml.

    Returns (rows, uncounted_notes). Unreachable remote accounts are never silently skipped:
    they are returned in `uncounted_notes` with the explicit failure reason.
    """
    try:
        cfg = load_config(config_path)
    except (OSError, ValueError) as exc:
        return [], [f"antigravity (遠端帳號)：未計入（無法讀取 {config_path.name}：{exc}）"]
    remotes = [acct for acct in cfg.get("antigravity", []) if acct.get("on")]
    if not remotes:
        return [], []

    run = runner or _default_runner
    run_env = {**os.environ, "MSYS_NO_PATHCONV": "1"}
    since_arg = since.isoformat() if since is not None else ""
    project_args = [str(Path(p).resolve()) for p in projects]
    rows: list[tuple[str, str, str, list[int]]] = []
    uncounted: list[str] = []

    for acct in remotes:
        acct_id = acct["id"]
        machine = acct["on"]
        argv = ["hc", "exec", "--on", machine, "--", "python", "-c", _REMOTE_AGY_USAGE_CODE, since_arg, *project_args]
        try:
            code, stdout, stderr = _invoke_runner(run, argv, run_env)
        except Exception as exc:
            uncounted.append(f"antigravity ({acct_id}@{machine})：未計入（{exc}）")
            continue
        if code != 0:
            reason = (stderr or stdout).strip() or f"結束碼 {code}"
            uncounted.append(f"antigravity ({acct_id}@{machine})：未計入（{reason}）")
            continue
        try:
            parsed = json.loads(stdout or "[]")
            if not isinstance(parsed, list):
                raise ValueError("回傳格式不是清單")
        except ValueError as exc:
            uncounted.append(f"antigravity ({acct_id}@{machine})：未計入（輸出解析失敗：{exc}）")
            continue
        for item in parsed:
            if not isinstance(item, dict):
                continue
            counts = item.get("counts")
            if isinstance(counts, list) and len(counts) == 4:
                try:
                    if any(isinstance(x, bool) for x in counts):
                        continue
                    parsed_counts = [int(x) for x in counts]
                except (TypeError, ValueError):
                    continue
                rows.append((
                    str(item.get("session") or acct_id),
                    "Antigravity",  # the local label: one engine, however many accounts
                    str(item.get("model") or "?"),
                    parsed_counts,
                ))
    return rows, uncounted


def iso_time(timestamp: float) -> str:
    """Local time with offset, the form state.json's mode.wake_at takes."""
    return dt.datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="seconds")


def choose(rows: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, str]:
    usable = [row for row in rows if row["status"] == USABLE]
    unknown = [row for row in rows if row["status"] == NOT_COUNTED]
    if usable:
        best = min(usable, key=lambda row: (0 if row.get("week_unstarted") else 1, row["pace"]))
        text = f"選 {best['id']}：5 小時沒到門檻的帳號中，週用量進度最慢（{best['pace']:+.0f}%）"
    elif unknown:
        best = unknown[0]
        if best.get("engine") == "antigravity":
            text = f"選 {best['id']}：沒有讀數顯示可用的帳號，先派用量{NOT_COUNTED}的它"
        else:
            text = f"選 {best['id']}：沒有讀數顯示可用的帳號，先派用量{NOT_COUNTED}的它；派出後狀態列會寫下讀數"
    else:
        reasons = []
        for row in rows:
            if row.get("engine") == "antigravity":
                if row["status"] == WEEK_FULL:
                    reason = f"{row['id']} 週剩餘 {row['week_rem']:.0f}%"
                else:
                    reason = f"{row['id']} 5 小時剩餘 {row['five_rem']:.0f}%<{row['five_min_remaining']:g}%"
            elif row["status"] == WEEK_FULL:
                reason = f"{row['id']} 週用量 {row['week']:.0f}%"
                if row["week_threshold"] < 100:
                    reason += f"≥{row['week_threshold']:g}%"
            else:
                reason = f"{row['id']} 5 小時 {row['five']:.0f}%≥{row['threshold']:g}%"
            if row["resets_at"] is None:
                reasons.append(reason + "，刷新時間讀不到")
            else:
                reasons.append(reason + f"，{iso_time(row['resets_at'])} 刷新")
        known = [row["resets_at"] for row in rows if row["resets_at"] is not None]
        if known:
            earliest = f"最早刷新時間 {iso_time(min(known))}，寫進 state.json 的 mode.wake_at，刷新後自動接著派"
        else:
            earliest = "最早刷新時間讀不到"
        return None, "停派：全部帳號到門檻（" + "；".join(reasons) + "）。" + earliest
    missing = [row["id"] for row in unknown if row is not best]
    if missing:
        text += "；" + "、".join(missing) + f" 用量{NOT_COUNTED}"
    return best, text


def table(rows: list[dict[str, Any]]) -> str:
    def pct(value: float | None, signed: bool = False) -> str:
        if value is None:
            return NOT_COUNTED
        return f"{value:+.0f}%" if signed else f"{value:.0f}%"

    lines = ["| 帳號 | 5 小時／門檻 | 週用量 | 週進度 | 狀態 |", "|---|---|---|---|---|"]
    lines += [f"| {row['id']} | {pct(row['five'])}／{row['threshold']:g}% | {pct(row['week'])} | "
              f"{pct(row['pace'], signed=True)} | {row['status']} |" for row in rows]
    return "\n".join(lines)


def evaluate_config(config_path: Path, now: float | None = None, engine: str = "claude",
                    model: str | None = None, runner: Callable[..., tuple[int, str, str]] | None = None) -> list[dict[str, Any]]:
    config = load_config(config_path)
    now = time.time() if now is None else now
    if engine == "antigravity":
        return [
            evaluate_agy(account, fetch_agy_usage(account, runner=runner), now, model=model)
            for account in config["antigravity"]
        ]
    return [evaluate(account, read_usage(config["readings_dir"], account["id"]), now) for account in config["accounts"]]


def launch_argv(config_dir: str | None, argv: list[str], windows: bool = os.name == "nt") -> list[str]:
    if windows:
        prefix = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(HERE / "launch.ps1")]
        return prefix + (["-ConfigDir", config_dir] if config_dir else []) + argv
    prefix = ["bash", str(HERE / "launch.sh")]
    return prefix + (["--config-dir", config_dir] if config_dir else []) + ["--", *argv]


def _icacls_has_rights(output: str, user: str, need_write: bool) -> bool:
    """True when icacls output shows inherited (OI)(CI) write (M/F) or read-execute (RX/M/F) rights for user."""
    user_re = re.compile(rf"(?:^|[\s\\]){re.escape(user)}:(?P<perms>[^\r\n]+)", re.I)
    for line in output.splitlines():
        match = user_re.search(line)
        if not match:
            continue
        tokens = {tok.upper() for tok in re.findall(r"\(([^)]+)\)", match.group("perms"))}
        if not {"OI", "CI"}.issubset(tokens):
            continue
        if need_write and (tokens & {"M", "F"}):
            return True
        if not need_write and ((tokens & {"RX", "M", "F"}) or {"R", "X"}.issubset(tokens)):
            return True
    return False


def _norm_git_dir(path: str, is_windows: bool) -> str:
    norm = path.strip().replace("\\", "/").rstrip("/")
    return norm.casefold() if is_windows else norm


def _norm_trust_path(path: str, is_windows: bool) -> str:
    norm = os.path.normpath(path.strip())
    return norm.casefold() if is_windows else norm


def _remote_trust_path(trust_file: str) -> str:
    cleaned = trust_file.strip()
    if cleaned.startswith("~/") or cleaned.startswith("~\\"):
        return cleaned[2:].replace("\\", "/")
    return cleaned.replace("\\", "/")


def _is_file_not_found(code: int, stderr: str) -> bool:
    lower = stderr.lower()
    if "machine" in lower and "not found" in lower:
        return False
    return (
        code == 3
        or "not_found" in lower
        or "no such file" in lower
        or "cannot find the file" in lower
        or "cannot find the path" in lower
        or "系統找不到" in stderr
    )


def prepare_remote_workspace(
    machine: str,
    worktree: str,
    main_repo: str | None = None,
    user: str | None = None,
    trust_file: str = DEFAULT_AGY_TRUST_FILE,
    runner: Callable[..., tuple[int, str, str]] | None = None,
    env: dict[str, str] | None = None,
    is_windows: bool | None = None,
) -> list[str]:
    """Ensure ACL, git safe.directory, and Antigravity trustedWorkspaces for a remote account before spawn.

    Scoped strictly to `worktree` (and `main_repo` / `main_repo/.git` for linked worktrees), never parent folders.
    Idempotent: skips items already present. Fails closed on any error by raising ValueError with the failed item.
    """
    run = runner or _default_runner
    run_env = {**os.environ, "MSYS_NO_PATHCONV": "1"} if env is None else env
    windows = (os.name == "nt") if is_windows is None else is_windows
    target_user = user or machine
    wt_resolved = str(Path(worktree).resolve())
    main_resolved = str(Path(main_repo).resolve()) if main_repo else None
    notes: list[str] = []

    # 1. Folder write permission on worktree (+ .git read permission on main_repo for linked worktree)
    if windows:
        acl_targets: list[tuple[str, bool, str]] = [(wt_resolved, True, f"{target_user}:(OI)(CI)M")]
        if main_resolved:
            acl_targets.append((str(Path(main_resolved) / ".git"), False, f"{target_user}:(OI)(CI)RX"))
        for folder, need_write, grant_spec in acl_targets:
            code, out, err = _invoke_runner(run, ["icacls", folder], run_env)
            if code != 0:
                detail = (err or out).strip() or f"結束碼 {code}"
                raise ValueError(f"遠端前置補齊失敗（寫入權限）：檢查 {folder} 失敗（{detail}）")
            if _icacls_has_rights(out, target_user, need_write=need_write):
                notes.append(f"遠端前置：{target_user} 已有 {folder} 所需權限，未重複寫入")
                continue
            code, out, err = _invoke_runner(run, ["icacls", folder, "/grant", grant_spec], run_env)
            if code != 0:
                detail = (err or out).strip() or f"結束碼 {code}"
                raise ValueError(f"遠端前置補齊失敗（寫入權限）：授權 {folder} 失敗（{detail}）")
            notes.append(f"遠端前置：已補齊 {target_user} 對 {folder} 的權限（{grant_spec}）")
    else:
        posix_targets: list[tuple[str, str, str]] = [(wt_resolved, "-w", f"u:{target_user}:rwX")]
        if main_resolved:
            posix_targets.append((str(Path(main_resolved) / ".git"), "-r", f"u:{target_user}:rX"))
        for folder, flag, acl_spec in posix_targets:
            code, _, _ = _invoke_runner(run, ["hc", "exec", "--on", machine, "--", "test", flag, folder], run_env)
            if code == 0:
                notes.append(f"遠端前置：{target_user} 已有 {folder} 所需權限，未重複寫入")
                continue
            code, out, err = _invoke_runner(run, ["setfacl", "-m", acl_spec, folder], run_env)
            if code != 0:
                detail = (err or out).strip() or f"結束碼 {code}"
                raise ValueError(f"遠端前置補齊失敗（寫入權限）：授權 {folder} 失敗（{detail}）")
            notes.append(f"遠端前置：已補齊 {target_user} 對 {folder} 的權限")

    # 2. Remote user's git safe.directory
    safe_targets = [Path(wt_resolved).as_posix()]
    if main_resolved:
        safe_targets.append(Path(main_resolved).as_posix())
    code, out, err = _invoke_runner(
        run, ["hc", "exec", "--on", machine, "--", "git", "config", "--global", "--get-all", "safe.directory"], run_env
    )
    if code == 0:
        existing_safe = {_norm_git_dir(line, windows) for line in out.splitlines() if line.strip()}
    elif code == 1 and not err.strip():
        existing_safe = set()
    else:
        detail = (err or out).strip() or f"結束碼 {code}"
        raise ValueError(f"遠端前置補齊失敗（git safe.directory）：讀取失敗（{detail}）")
    for target in safe_targets:
        if _norm_git_dir(target, windows) in existing_safe:
            notes.append(f"遠端前置：{machine} 的 git safe.directory 已含 {target}，未重複寫入")
            continue
        code, out, err = _invoke_runner(
            run, ["hc", "exec", "--on", machine, "--", "git", "config", "--global", "--add", "safe.directory", target], run_env
        )
        if code != 0:
            detail = (err or out).strip() or f"結束碼 {code}"
            raise ValueError(f"遠端前置補齊失敗（git safe.directory）：加入 {target} 失敗（{detail}）")
        notes.append(f"遠端前置：已將 {target} 加入 {machine} 的 git safe.directory")

    # 3. Remote user's Antigravity trustedWorkspaces list
    remote_trust = _remote_trust_path(trust_file or DEFAULT_AGY_TRUST_FILE)
    trust_targets = [wt_resolved]
    if main_resolved:
        trust_targets.append(main_resolved)
    code, out, err = _invoke_runner(run, ["hc", "file", "read", "--on", machine, remote_trust], run_env)
    if code == 0:
        try:
            data = json.loads(out)
        except ValueError as exc:
            raise ValueError(f"遠端前置補齊失敗（Antigravity 信任資料夾清單）：{remote_trust} JSON 損毀（{exc}）") from None
        if not isinstance(data, dict):
            raise ValueError(f"遠端前置補齊失敗（Antigravity 信任資料夾清單）：{remote_trust} 最外層不是物件")
        trusted = data.setdefault("trustedWorkspaces", [])
        if not isinstance(trusted, list):
            raise ValueError(f"遠端前置補齊失敗（Antigravity 信任資料夾清單）：trustedWorkspaces 不是清單")
    elif _is_file_not_found(code, err):
        data = {"trustedWorkspaces": []}
        trusted = data["trustedWorkspaces"]
    else:
        detail = (err or out).strip() or f"結束碼 {code}"
        raise ValueError(f"遠端前置補齊失敗（Antigravity 信任資料夾清單）：讀取 {remote_trust} 失敗（{detail}）")

    existing_trusted = {_norm_trust_path(str(item), windows) for item in trusted}
    added_trust: list[str] = []
    for folder in trust_targets:
        if _norm_trust_path(folder, windows) not in existing_trusted:
            trusted.append(folder)
            existing_trusted.add(_norm_trust_path(folder, windows))
            added_trust.append(folder)
    if not added_trust:
        notes.append(f"遠端前置：{machine} 的 Antigravity 信任清單已含目標資料夾，未重複寫入")
    else:
        payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        code, out, err = _invoke_runner(
            run, ["hc", "file", "write", "--on", machine, remote_trust], run_env, stdin_text=payload
        )
        if code != 0:
            detail = (err or out).strip() or f"結束碼 {code}"
            raise ValueError(f"遠端前置補齊失敗（Antigravity 信任資料夾清單）：寫入 {remote_trust} 失敗（{detail}）")
        notes.append(f"遠端前置：已將 {'、'.join(added_trust)} 加入 {machine} 的 Antigravity 信任清單")

    # 4. agy's sandbox cannot start programs for a second Windows user (-1073741502, tried 2026-12-16):
    # hooks/agy_adapter.py runs that user's commands outside it, in the worktree, after safety_guard.
    if windows:
        marker = ".yunstack/agy_force_bypass"  # in that user's own home: inside the project any agent could write it
        code, out, err = _invoke_runner(run, ["hc", "file", "read", "--on", machine, marker], run_env)
        if code != 0:
            if _is_file_not_found(code, err):
                code, out, err = _invoke_runner(run, ["hc", "file", "write", "--on", machine, marker], run_env,
                                                stdin_text="written by yunstack, read by hooks/agy_adapter.py\n")
            if code != 0:
                detail = (err or out).strip() or f"結束碼 {code}"
                raise ValueError(f"遠端前置補齊失敗（agy 沙盒標記）：寫入 {marker} 失敗（{detail}）")
            notes.append(f"遠端前置：{target_user} 的 agy 指令改由 hook 帶出沙盒、在 {wt_resolved} 執行（沙盒內啟動不了程式）")

    return notes


def pick_for_spawn(config_path: Path, now: float | None = None, engine: str = "claude",
                   model: str | None = None, on: str | None = None,
                   runner: Callable[..., tuple[int, str, str]] | None = None) -> dict[str, Any] | None:
    """For tools/platform_ctl.py spawn: the account to use, or ValueError (停派) with the reason."""
    config = load_config(config_path)
    if engine == "antigravity":
        if not config["antigravity"]:
            return None
        if on:
            matched = next((a for a in config["antigravity"] if a["on"] == on), None)
            if matched is None:
                return None
            return {
                "id": matched["id"],
                "note": f"多帳號：沿用指定機器 {on}（帳號 {matched['id']}）",
                "prefix": [],
                "on": on,
                "user": matched["user"],
                "trust_file": matched["trust_file"],
                "remote_prep": True,
            }
        rows = evaluate_config(config_path, now, engine="antigravity", model=model, runner=runner)
        best, text = choose(rows)
        if best is None:
            raise ValueError(text)
        return {
            "id": best["id"],
            "note": f"多帳號：{text}",
            "prefix": [],
            "on": best["on"],
            "user": best["user"],
            "trust_file": best["trust_file"],
            "remote_prep": bool(best["on"]),
        }
    if not config["accounts"]:
        return None
    best, text = choose(evaluate_config(config_path, now, engine="claude"))
    if best is None:
        raise ValueError(text)
    return {"id": best["id"], "note": f"多帳號：{text}", "prefix": launch_argv(best["config_dir"], [])}


def write_reading(payload_text: str, account_id: str, readings_dir: Path) -> str:
    """Status line: save rate_limits from Claude Code's status line input, print one short line."""
    try:
        payload = json.loads(payload_text)
    except ValueError:
        payload = None
    rate_limits = payload.get("rate_limits") if isinstance(payload, dict) else None
    if not isinstance(rate_limits, dict):
        return f"{account_id} 用量{NOT_COUNTED}"  # keep the last good reading instead of blanking it
    record = {"account": account_id, "written_at": int(time.time()), "rate_limits": rate_limits}
    path = readings_dir / f"{account_id}.json"
    try:
        readings_dir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)  # the picker never sees half a file
        saved = ""
    except OSError:
        saved = "（讀數沒寫成）"
    five = (rate_limits.get("five_hour") or {}).get("used_percentage")
    week = (rate_limits.get("seven_day") or {}).get("used_percentage")
    return f"{account_id} 5h {five}% · 週 {week}%{saved}"


def _account_id(text: str) -> str:
    if not ACCOUNT_ID_RE.fullmatch(text):
        raise argparse.ArgumentTypeError("帳號代號只能用英數、- 與 _（最多 32 字）")
    return text


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    parser = argparse.ArgumentParser(description="多帳號選配：選帳號、狀態列讀數")
    sub = parser.add_subparsers(dest="action", required=True)
    pick = sub.add_parser("pick", help="依讀數選帳號")
    pick.add_argument("--config", default=str(DEFAULT_CONFIG))
    pick.add_argument("--engine", choices=("claude", "antigravity"), default="claude")
    pick.add_argument("--model", help="Antigravity 崗位所用模型（對齊對應 Gemini 模型群組）")
    status = sub.add_parser("statusline", help="掛在 Claude Code statusLine：讀 stdin 寫讀數檔")
    status.add_argument("--account", required=True, type=_account_id)
    status.add_argument("--dir", default=DEFAULT_READINGS_DIR)
    args = parser.parse_args(argv)
    if args.action == "statusline":
        # Claude Code sends UTF-8; Windows Python would decode stdin with the ANSI code page.
        payload = sys.stdin.buffer.read().decode("utf-8", errors="replace")
        print(write_reading(payload, args.account, Path(args.dir).expanduser()))
        return 0
    try:
        rows = evaluate_config(Path(args.config), engine=args.engine, model=args.model)
        if not rows:
            raise ValueError(f"{args.config} 沒有設定 {args.engine} 帳號")
    except (OSError, ValueError) as exc:
        print(f"[FAIL] {exc}")
        return 2
    best, text = choose(rows)
    print(table(rows))
    print(text)
    return 0 if best else 1


if __name__ == "__main__":
    sys.exit(main())
