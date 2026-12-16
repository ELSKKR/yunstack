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
        "| session | 部分 | 模型 | input | cache 寫 | cache 讀 | output | 合計 |",
        "|---|---|---|---:|---:|---:|---:|---:|",
    ]
    for session, part, model, counts in rows:
        numbers = " | ".join(f"{n:,}" for n in counts)
        lines.append(f"| {session} | {part} | {model} | {numbers} | {sum(counts):,} |")
    for engine in uncounted:
        if "：" in engine and "未計入" in engine:
            label, note = engine.split("：", 1)
            lines.append(f"| {label} | — | — | {note} | | | | |")
        else:
            lines.append(f"| {engine} | — | — | 未計入（讀不到用量） | | | | |")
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


def _engines(cfg: dict) -> list[str]:
    engines = cfg.get("engines") or {}
    names = [engines.get("primary"), *(engines.get("workers") or [])]
    return [name for name in dict.fromkeys(names) if name and name not in READABLE_ENGINES]


def _configured_engines(cfg: dict, root: Path) -> tuple[list[str], list[str]]:
    """(active engines from roles.yaml or workflow.yaml, all configured engines across both)."""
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
    active = list(dict.fromkeys(role_names or cfg_names))
    all_names = list(dict.fromkeys([*role_names, *cfg_names]))
    return active, all_names


def uncounted_engines(cfg: dict, root: Path, has_claude: bool, has_agy: bool) -> tuple[list[str], bool]:
    """(uncounted engine names, whether project actively uses claude)."""
    active_engines, all_engines = _configured_engines(cfg, root)
    uncounted = [name for name in all_engines if name not in READABLE_ENGINES]
    if "antigravity" in all_engines and not has_agy and "antigravity" not in uncounted:
        uncounted.append("antigravity")
    if "claude" in active_engines and not has_claude and has_agy and "claude" not in uncounted:
        uncounted.append("claude")
    return uncounted, ("claude" in active_engines)


def _project_engines(cfg: dict, root: Path) -> tuple[list[str], bool]:
    """(uncounted unsupported engines, whether the project uses any readable engine)."""
    active, all_names = _configured_engines(cfg, root)
    uses_readable = any(name in READABLE_ENGINES for name in active)
    uncounted = [name for name in all_names if name not in READABLE_ENGINES]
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
