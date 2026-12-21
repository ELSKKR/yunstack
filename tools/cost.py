"""Milestone cost: record a usage baseline, then sum the tokens spent since it.

Tokens, not usage percentages: Claude Code transcripts carry each reply's token counts, so
the cost can be computed after the fact. The 5-hour and weekly percentages only show in the
app, and reading them by program would need the subscription's OAuth token, which the core
must not touch (AGENTS.md); write them into the baseline note by hand if you want them.

The baseline is the `milestone.usage_baseline` string of `.yunstack/state.json`: an ISO time,
then an optional note. A baseline written by hand before this tool has no time; pass --since.
Engines whose usage cannot be read (every engine but claude) are listed as 未計入.
With --estimate, an actual total 2 times the estimate or more, or half or less, is listed as a gap.

Usage:
 python tools/cost.py baseline [--note "5 小時 20%、每週 13%"]
 python tools/state_ctl.py init --milestone --usage "$(python tools/cost.py baseline)"
 python tools/cost.py report [--project DIR] [--also DIR...] [--config-dir DIR...] [--agy-dir DIR...] [--since ISO] [--estimate TOKENS]

Without --config-dir, report also reads every account folder of .yunstack/accounts.local.yaml.
"""
from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any, Callable, Iterable

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.git_cmd import state_path
from tools.transcripts import (File, add_source_args, agy_files_from_args, default_config_dirs, expand_projects,
                               files_from_args, parse_time, read_records, unreadable_lines)
from tools.workflow_config import load_valid_config, parse_yaml_text, role_choices, validate_roles

FIELDS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
READABLE_ENGINES = {"claude", "antigravity"}
Row = tuple[str, str, str, list[int]]  # (session, part, model, counts in FIELDS order)
MULTI_ACCOUNT = Path(__file__).resolve().parent.parent / "extras" / "multi-account" / "multi_account.py"
# API list price in USD per million tokens: (input, cache read, output). Copied 2026-12-16 from
# https://platform.claude.com/docs/en/about-claude/pricing and https://aistudio.google.com/docs/pricing
PRICES_DATE = "2026-12-16"
PRICES = {
    "claude-fable-5-2": (8, 0.2, 40), "claude-fable-5-1": (10, 0.25, 50), "claude-fable-5": (10, 1, 50),
    "claude-opus-5-5": (4, 0.2, 20), "claude-opus-5": (5, 0.5, 25), "claude-opus-4-8": (5, 0.5, 25),
    "claude-opus-4-7": (5, 0.5, 25), "claude-opus-4-6": (5, 0.5, 25), "claude-opus-4-5": (5, 0.5, 25),
    "claude-sonnet-5-5": (2, 0.1, 10), "claude-sonnet-5": (2, 0.2, 10), "claude-sonnet-4-6": (3, 0.3, 15),
    "claude-sonnet-4-5": (3, 0.3, 15), "claude-haiku-5-5": (0.1, 0.01, 0.5), "claude-haiku-4-5": (1, 0.1, 5),
    "gemini-4-carbon": (4, 0.2, 20), "gemini-4-neon": (3, 0.15, 15), "gemini-4-hydrogen": (1.5, 0.075, 7.5),
    "gemini-helium": (1.5, 0.075, 7.5),  # copied 2026-12-21, same page
}
MODEL_SUFFIX_RE = re.compile(r"-(?:\d{8}|minimal|low|medium|high|xhigh|max)$")  # a release date, or agy's effort
# Relative weight of each token kind against the subscription quota, in Sonnet 1-hour-cache-write tokens, from the
# ratios one experiment measured: an estimate, not verified, for comparing rows only (never 5-hour percentages).
# Both cache-write lifetimes weigh 1, so a usage record's cache_creation total is weighed without its 1h/5m split.
QUOTA_WEIGHTS = {"cache_read": 0.020, "cache_write_1h": 1, "cache_write_5m": 1, "output": 4}
QUOTA_MODEL_FACTORS = (("claude-opus-", 1.49), ("claude-sonnet-", 1.0))  # per token, by model family
QUOTA_UNIT = "Sonnet 1 小時寫入百萬 token 當量"
QUOTA_NOTE = (f"額度當量：單位是「{QUOTA_UNIT}」（讀快取 {QUOTA_WEIGHTS['cache_read']:.3f}、快取寫入 1、輸出 {QUOTA_WEIGHTS['output']}，"
              f"Opus 每 token 再乘 {QUOTA_MODEL_FACTORS[0][1]}），依實驗比例推估、未驗證，僅供相對比較；"
              "非快取輸入沒算進去，沒有係數的模型（例：Haiku）和 Claude 以外的引擎標「—」。")
_remote_runner: Callable[..., tuple[int, str, str]] | None = None


def collect_remote_usage(
    root: Path,
    projects: list[Path],
    since: dt.datetime | None = None,
    runner: Callable[..., tuple[int, str, str]] | None = None,
) -> tuple[list[Row], list[str]]:
    """Collect remote Antigravity usage via extras/multi-account when .yunstack/accounts.local.yaml exists."""
    accounts_path = root / ".yunstack" / "accounts.local.yaml"
    if not accounts_path.is_file() or not MULTI_ACCOUNT.is_file():
        return [], []
    spec = importlib.util.spec_from_file_location("multi_account", MULTI_ACCOUNT)
    if spec is None or spec.loader is None:
        return [], []
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.collect_remote_agy_usage(accounts_path, projects, since=since, runner=runner or _remote_runner)


def make_baseline(now: dt.datetime | None = None, note: str = "") -> str:
    stamp = (now or dt.datetime.now().astimezone()).isoformat(timespec="seconds")
    return f"{stamp} {note}".strip()


def parse_baseline(text: str) -> dt.datetime | None:
    stripped = (text or "").strip()
    if not stripped:
        return None
    token = stripped.split(maxsplit=1)[0]
    if "T" not in token and "t" not in token:
        return None
    return parse_time(token)


def milestone_usage(files: Iterable[File], since: dt.datetime | None, unreadable: list[Path] | None = None) -> list[Row]:
    """Token counts per session, part and model; supports both Claude Code and Antigravity transcripts."""
    replies: dict[str, tuple[str, str, str, dict[str, Any]]] = {}
    for session, part, record in read_records(files, since, unreadable):
        message = record.get("message")
        if isinstance(message, dict) and message.get("usage") and message.get("model") != "<synthetic>":
            key = message.get("id") or record.get("uuid") or str(len(replies))
            owner = replies.get(key, (session, part))
            replies[key] = (owner[0], owner[1], message.get("model") or "?", message["usage"])
            continue
        if isinstance(record.get("model"), str) and any(
            k in record for k in ("input_tokens", "cache_read_tokens", "output_tokens")
        ):
            step = record.get("step_index")
            key = f"agy:{session}:{step}" if step is not None else f"agy:{session}:{len(replies)}"
            agy_usage = {
                "input_tokens": record.get("input_tokens") or 0,
                "cache_creation_input_tokens": record.get("cache_creation_input_tokens") or record.get("cache_write_tokens") or 0,
                "cache_read_input_tokens": record.get("cache_read_tokens") or record.get("cache_read_input_tokens") or 0,
                "output_tokens": record.get("output_tokens") or 0,
            }
            replies[key] = (session, part, record["model"] or "?", agy_usage)
    totals: dict[tuple[str, str, str], list[int]] = {}
    for session, part, model, usage in replies.values():
        counts = totals.setdefault((session, part, model), [0, 0, 0, 0])
        for index, field in enumerate(FIELDS):
            counts[index] += int(usage.get(field) or 0)
    return [(s, p, m, c) for (s, p, m), c in totals.items()]


def usd(part: str, model: str, counts: list[int]) -> float | None:
    """What these tokens would cost at API list price; None when the model's price is not in PRICES.

 shortcut: a cache write is priced as 1-hour (2x input) in a main session and 5-minute (1.25x) elsewhere, and Haiku 5.5
 at its price up to 100K-token prompts; price each reply by its own usage record if an exact figure is ever needed."""
    name = MODEL_SUFFIX_RE.sub("", model)
    if name not in PRICES:
        return None
    given, read, output = PRICES[name]
    write = given * (2 if part == "主體" else 1.25)
    return sum(n * price for n, price in zip(counts, (given, write, read, output))) / 1_000_000


def quota_factor(model: str) -> float | None:
    """The per-token factor of a model family (a release date or effort suffix dropped); None when not measured."""
    name = MODEL_SUFFIX_RE.sub("", model)
    return next((f for prefix, f in QUOTA_MODEL_FACTORS if name.startswith(prefix)), None)


def quota_parts(part: str, model: str, counts: list[int]) -> tuple[float, float, float] | None:
    """(cache read, cache write, output) of one row in QUOTA_UNIT; None without a coefficient: a model family not in
 QUOTA_MODEL_FACTORS, a row of another engine (Antigravity, even running Claude), or non-cached input only."""
    factor = quota_factor(model)
    _, write, read, output = counts
    if factor is None or part.startswith("Antigravity") or not (write or read or output):
        return None
    assert QUOTA_WEIGHTS["cache_write_1h"] == QUOTA_WEIGHTS["cache_write_5m"]  # else the split must be kept
    return (read * QUOTA_WEIGHTS["cache_read"] * factor / 1_000_000,
            write * QUOTA_WEIGHTS["cache_write_1h"] * factor / 1_000_000,
            output * QUOTA_WEIGHTS["output"] * factor / 1_000_000)


def _quota_cells(found: list[tuple[float, float, float]]) -> tuple[str, str]:
    """The quota cell and the read/write/output share cell of the rows that have a coefficient."""
    total = sum(sum(p) for p in found)
    if not found or not total:
        return "—", "—"
    read, write, output = (sum(p[i] for p in found) / total for i in range(3))
    return f"{total:.2f}", f"讀 {read:.1%}／寫 {write:.1%}／出 {output:.1%}"


def engine_summary(rows: list[Row]) -> list[str]:
    """The estimated cost and one table row per engine, whatever account the sessions ran under."""
    total = sum(sum(counts) for *_, counts in rows)
    table, cost, unpriced = [], 0.0, set()
    for engine in ("Claude", "AGY"):
        own = [row for row in rows if row[1].startswith("Antigravity") == (engine == "AGY") and sum(row[3])]
        if not own:
            continue
        prices = [usd(part, model, counts) for _, part, model, counts in own]
        unpriced |= {row[2] for row, price in zip(own, prices) if price is None}
        known = [price for price in prices if price is not None]
        cost += sum(known)
        used = sum(sum(row[3]) for row in own)
        money = f"${sum(known):,.2f}" if known else "無定價"
        found = [q for q in (quota_parts(part, model, counts) for _, part, model, counts in own) if q is not None]
        units, shares = _quota_cells(found)
        table.append(f"| {engine} | {len({row[0] for row in own})} | {used:,} | {used / total:.1%} | {money} "
                     f"| {units} | {shares} |")
    if not table:
        return []
    note = f"；無定價、沒算進美金：{'、'.join(sorted(unpriced))}" if unpriced else ""
    return [f"照 API 定價換算約 {cost:,.2f} 美元（官網 {PRICES_DATE} 的價格；訂閱方案不是這樣收費，只供比較{note}）", "",
            "| 引擎 | session 數 | 總用量 | 占比 | 約美金 | 額度當量 | 讀／寫／出比重 |",
            "|---|---:|---:|---:|---:|---:|---:|", *table, ""]


def _no_quota_models(rows: list[Row]) -> str:
    """The Claude models in the table that have no quota coefficient, named like the unpriced ones."""
    missing = sorted({model for _, part, model, counts in rows
                      if not part.startswith("Antigravity") and sum(counts) and quota_factor(model) is None})
    return f"本表沒有額度係數的模型：{'、'.join(missing)}。" if missing else ""


def render(rows: list[Row], uncounted: list[str], since_text: str, estimate: int | None = None,
           factor: float = 2) -> str:
    """factor is experiment.stop_factor, the same factor as run-experiment's stop rule."""
    total = sum(sum(counts) for *_, counts in rows)
    sessions = len({row[0] for row in rows})
    has_agy = any(part.startswith("Antigravity") for _, part, _, _ in rows)
    has_claude = any(not part.startswith("Antigravity") for _, part, _, _ in rows)
    if has_claude and has_agy:
        scope = "含 Claude Code、Antigravity"
    elif has_agy:
        scope = "含 Antigravity"
    else:
        scope = "只含 Claude Code"
    lines = [
        f"花費：合計 {total:,} tokens（{sessions} 個 session，基準 {since_text} 之後，{scope}）",
        "",
        *engine_summary(rows),
        QUOTA_NOTE + _no_quota_models(rows),
        "",
        "| session | 部分 | 模型 | input | cache 寫 | cache 讀 | output | 合計 | 額度當量 |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for session, part, model, counts in rows:
        numbers = " | ".join(f"{n:,}" for n in counts)
        found = quota_parts(part, model, counts)
        units = _quota_cells([found])[0] if found else "—"
        lines.append(f"| {session} | {part} | {model} | {numbers} | {sum(counts):,} | {units} |")
    for engine in uncounted:
        if "：" in engine and "未計入" in engine:
            label, note = engine.split("：", 1)
            lines.append(f"| {label} | — | — | {note} | | | | | — |")
        else:
            lines.append(f"| {engine} | — | — | 未計入（讀不到用量） | | | | | — |")
    if uncounted:
        lines.append(f"\n[WARN] 以下引擎或帳號未計入（讀不到逐字稿或尚未支援）：{'、'.join(uncounted)}")
    if estimate:
        ratio = total / estimate
        if ratio >= factor or ratio <= 1 / factor:
            lines.append(f"\n估算差距：估 {estimate:,} tokens，實際 {total:,} tokens，是估算的 {ratio:.1f} 倍")
        else:
            lines.append(f"\n估算 {estimate:,} tokens，實際 {total:,} tokens，在 {factor:g} 倍內")
    return "\n".join(lines)


def config_dirs(root: Path, given: list[str], home: Path | None = None) -> tuple[list[Path], str]:
    """The Claude Code config folders to read and a note on the accounts file.

 When --config-dir is given, only those folders are scanned. Otherwise, all local ~/.claude and
 ~/.claude-* folders are discovered automatically (read-only) and merged with any config_dir in
 .yunstack/accounts.local.yaml; only config_dir is read from that file, never OAuth tokens."""
    from tools.transcripts import _dedupe_paths

    if given:
        return _dedupe_paths(Path(c).expanduser() for c in given), ""
    dirs = default_config_dirs(home=home)
    accounts = root / ".yunstack" / "accounts.local.yaml"
    if not accounts.is_file():
        return dirs, ""
    try:
        raw = parse_yaml_text(accounts.read_text(encoding="utf-8")).get("accounts")
    except (OSError, ValueError, AttributeError) as exc:
        return dirs, f"讀不了 {accounts}（{exc}），改用自動掃描的本機 Claude 設定資料夾"
    base_home = Path(home).expanduser() if home is not None else Path.home()
    for fields in (raw.values() if isinstance(raw, dict) else []):
        config_dir = fields.get("config_dir") if isinstance(fields, dict) else None
        if isinstance(config_dir, str) and config_dir:
            dirs.append(Path(config_dir).expanduser())
        else:  # this session may run with CLAUDE_CONFIG_DIR set to another account's folder
            dirs.append(base_home / ".claude")
    return _dedupe_paths(dirs), ""


def _configured_engines(cfg: dict, root: Path) -> list[str]:
    """The engines roles.yaml names, because it decides who is spawned; workflow.yaml's only without a usable one."""
    engines = cfg.get("engines") or {}
    cfg_names = [n for n in [engines.get("primary"), *(engines.get("workers") or [])] if n]
    role_names: list[str] = []
    roles_file = root / ".yunstack" / "roles.yaml"
    if roles_file.is_file():
        try:
            roles_data = parse_yaml_text(roles_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            roles_data = {}
        if not validate_roles(roles_data):
            for entry in (roles_data.get("roles") or {}).values():
                role_names += [r["engine"] for r in role_choices(entry) if r.get("engine")]
    return list(dict.fromkeys(role_names or cfg_names))


def uncounted_engines(cfg: dict, root: Path, has_claude: bool, has_agy: bool) -> tuple[list[str], bool]:
    """(uncounted engine names, whether project actively uses claude)."""
    engines = _configured_engines(cfg, root)
    uncounted = [name for name in engines if name not in READABLE_ENGINES]
    if "antigravity" in engines and not has_agy and "antigravity" not in uncounted:
        uncounted.append("antigravity")
    if "claude" in engines and not has_claude and has_agy and "claude" not in uncounted:
        uncounted.append("claude")
    return uncounted, ("claude" in engines)


def _project_engines(cfg: dict, root: Path) -> tuple[list[str], bool]:
    """(uncounted unsupported engines, whether the project uses any readable engine)."""
    engines = _configured_engines(cfg, root)
    uses_readable = any(name in READABLE_ENGINES for name in engines)
    uncounted = [name for name in engines if name not in READABLE_ENGINES]
    return uncounted, uses_readable


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    parser = argparse.ArgumentParser(description="里程碑花費：記基準、算 token")
    sub = parser.add_subparsers(dest="action", required=True)
    base = sub.add_parser("baseline", help="印出用量基準字串，給 state_ctl.py init --usage")
    base.add_argument("--note", default="", help="手抄的用量讀數，例：5 小時 20%%、每週 13%%")
    report = sub.add_parser("report", help="算基準之後花了多少 token")
    add_source_args(report)
    report.add_argument("--estimate", type=int, help="事前估的總 token 數（四欄合計）")
    args = parser.parse_args(argv)

    if args.action == "baseline":
        print(make_baseline(note=args.note))
        return 0

    root = Path(args.project)
    try:
        cfg = load_valid_config(project_root=root)
    except (OSError, ValueError) as exc:
        print(f"[FAIL] {exc}")
        return 1
    if args.since:
        since, since_text = parse_time(args.since), args.since
        if since is None:
            print(f"[FAIL] --since 不是 ISO 8601 時間：{args.since}")
            return 1
    else:
        state = state_path(root)
        if not state.is_file():
            print(f"[FAIL] 找不到 {state}：先在開工時記基準（cost.py baseline），或用 --since 指定起點")
            return 1
        try:
            data = json.loads(state.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"[FAIL] {state} 讀不了（{exc}）：修好它，或用 --since 指定里程碑起點")
            return 1
        milestone = data.get("milestone") if isinstance(data, dict) else None
        if not isinstance(milestone, dict):  # : any field may hold the wrong type
            print(f"[FAIL] {state} 沒有 milestone 設定段：先跑 cost.py baseline，或用 --since 指定里程碑起點")
            return 1
        baseline = str(milestone.get("usage_baseline", ""))
        since, since_text = parse_baseline(baseline), baseline
        if since is None:
            print(f"[FAIL] 用量基準「{baseline}」沒有時間（cost.py 之前手寫的）：用 --since 指定里程碑起點")
            return 1
    dirs, note = config_dirs(root, args.config_dir)
    args.config_dir = [str(d) for d in dirs]
    unreadable: list[Path] = []
    projects = expand_projects(root, args.also)
    claude_files = files_from_args(args, unreadable)
    agy_files = agy_files_from_args(args, unreadable)
    files = claude_files + agy_files
    remote_rows, remote_uncounted = collect_remote_usage(root, projects, since)
    folders_line = "讀了這些 Claude Code 設定資料夾：" + "、".join(str(d) for d in dirs)
    uncounted, uses_claude = uncounted_engines(
        cfg, root, has_claude=bool(claude_files), has_agy=bool(agy_files) or bool(remote_rows)
    )
    uncounted = [*uncounted, *remote_uncounted]
    if not files and not remote_rows:
        if not uses_claude and uncounted:
            print(render([], uncounted, since_text, args.estimate, cfg["experiment"]["stop_factor"]))
            print("\n" + "\n".join([folders_line, *([note] if note else []), *unreadable_lines(unreadable)]))
            return 0
        print("\n".join([folders_line, *([note] if note else []), *unreadable_lines(unreadable)]))
        print("[FAIL] 找不到逐字稿：檢查 --project、--also、--config-dir 與 --agy-dir")
        return 1
    rows = (milestone_usage(files, since, unreadable) if files else []) + remote_rows
    print(render(rows, uncounted, since_text, args.estimate, cfg["experiment"]["stop_factor"]))
    print("\n" + "\n".join([folders_line, *([note] if note else []), *unreadable_lines(unreadable)]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
