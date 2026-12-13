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
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.workflow_config import parse_yaml_text  # noqa: E402

HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = Path(".yunstack") / "accounts.local.yaml"
DEFAULT_READINGS_DIR = "~/.yunstack/usage"
WEEK_SECONDS = 7 * 24 * 3600
ACCOUNT_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,32}")  # it becomes a file name
ACCOUNT_KEYS = ("config_dir", "five_hour_threshold", "week_threshold")
USABLE, AT_THRESHOLD, WEEK_FULL, NOT_COUNTED = "可用", "到門檻", "週用量已滿", "未計入"


def load_config(path: Path) -> dict[str, Any]:
    data = parse_yaml_text(path.read_text(encoding="utf-8"))
    errors = [f"不認得的欄位 {key}（認得：readings_dir、accounts）" for key in data if key not in ("readings_dir", "accounts")]
    raw = data.get("accounts")
    if not isinstance(raw, dict) or not raw:
        errors.append("accounts 必須至少有一個帳號")
        raw = {}
    accounts = []
    for name, fields in raw.items():
        if not ACCOUNT_ID_RE.fullmatch(str(name)):
            errors.append(f"帳號代號 {name} 只能用英數、- 與 _（最多 32 字）")
        if not isinstance(fields, dict):
            errors.append(f"{name} 必須是設定段")
            continue
        errors += [f"{name} 不認得的欄位 {key}（認得：{'、'.join(ACCOUNT_KEYS)}）" for key in fields if key not in ACCOUNT_KEYS]
        threshold = fields.get("five_hour_threshold")
        if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not 0 < threshold <= 100:
            errors.append(f"{name} 的 five_hour_threshold 必須是 0 到 100 之間的百分比，收到：{threshold!r}")
        week = fields.get("week_threshold", 100)
        if isinstance(week, bool) or not isinstance(week, (int, float)) or not 0 < week <= 100:
            errors.append(f"{name} 的 week_threshold 必須是 0 到 100 之間的百分比（選填，預設 100），收到：{week!r}")
        config_dir = fields.get("config_dir")
        if config_dir is not None and not (isinstance(config_dir, str) and config_dir):
            errors.append(f"{name} 的 config_dir 必須是資料夾路徑，收到：{config_dir!r}")
        accounts.append({"id": str(name), "threshold": threshold, "week_threshold": week,
                         "config_dir": str(Path(config_dir).expanduser()) if config_dir else None})
    if errors:
        raise ValueError(f"{path} 有誤：" + "；".join(errors))
    # A relative readings_dir is relative to the project (the folder holding .yunstack/).
    readings_dir = path.resolve().parent.parent / Path(str(data.get("readings_dir") or DEFAULT_READINGS_DIR)).expanduser()
    return {"accounts": accounts, "readings_dir": readings_dir}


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


def iso_time(timestamp: float) -> str:
    """Local time with offset, the form state.json's mode.wake_at takes."""
    return dt.datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="seconds")


def choose(rows: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, str]:
    usable = [row for row in rows if row["status"] == USABLE]
    unknown = [row for row in rows if row["status"] == NOT_COUNTED]
    if usable:
        best = min(usable, key=lambda row: row["pace"])  # min keeps the first of equals: config order
        text = f"選 {best['id']}：5 小時沒到門檻的帳號中，週用量進度最慢（{best['pace']:+.0f}%）"
    elif unknown:
        best = unknown[0]
        text = f"選 {best['id']}：沒有讀數顯示可用的帳號，先派用量{NOT_COUNTED}的它；派出後狀態列會寫下讀數"
    else:
        reasons = []
        for row in rows:
            if row["status"] == WEEK_FULL:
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


def evaluate_config(config_path: Path, now: float | None = None) -> list[dict[str, Any]]:
    config = load_config(config_path)
    now = time.time() if now is None else now
    return [evaluate(account, read_usage(config["readings_dir"], account["id"]), now) for account in config["accounts"]]


def launch_argv(config_dir: str | None, argv: list[str], windows: bool = os.name == "nt") -> list[str]:
    if windows:
        prefix = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(HERE / "launch.ps1")]
        return prefix + (["-ConfigDir", config_dir] if config_dir else []) + argv
    prefix = ["bash", str(HERE / "launch.sh")]
    return prefix + (["--config-dir", config_dir] if config_dir else []) + ["--", *argv]


def pick_for_spawn(config_path: Path, now: float | None = None) -> dict[str, Any]:
    """For tools/platform_ctl.py spawn: the account to use, or ValueError (停派) with the reason."""
    best, text = choose(evaluate_config(config_path, now))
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
        rows = evaluate_config(Path(args.config))
    except (OSError, ValueError) as exc:
        print(f"[FAIL] {exc}")
        return 2
    best, text = choose(rows)
    print(table(rows))
    print(text)
    return 0 if best else 1


if __name__ == "__main__":
    sys.exit(main())
