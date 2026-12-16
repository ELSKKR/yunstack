"""Exception-driven retro filter: pick which decisions a human must review.

Scans specs/*/decisions.md. Low-risk delegated decisions (A/B/C/auto) are
auto-passed and only counted; the rest are sorted by risk and capped.

Reads both tables: the lite one (categories, required columns 問題、選擇、類別、為什麼,
optional 證據) and the old 6-column one (A–I or auto/assume/experiment/ask), so
decisions written before spec-kit was removed still count.

Given one spec folder (it holds spec.md or decisions.md), only that spec's decisions.md is read,
so other specs' rows take no slots.

With --promote: count each review.md category across specs; one seen in at least
context_hygiene.promote_min_repeats specs is listed with its specs and locations, for retro's
「審查規則」 candidates.

Usage:
 python tools/retro_filter.py specs/ --promote
 python tools/retro_filter.py specs/ [--max-items 5]
 python tools/retro_filter.py specs/003-workflow-tools [--max-items 5]
 python tools/retro_filter.py specs/005-retro-role-agy --pack [--also DIR...] [--config-dir DIR...] [--since ISO] [--estimate TOKENS]
 python tools/retro_filter.py --check-report docs/retro/spec001_retro1.md
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.check_spec import LITE_DECISION_COLUMNS, REVIEW_FILE, parse_decision_rows, read_text, review_findings, table_rows
from tools.context_usage import candidates as rule_candidates, zero_open
from tools.cost import (collect_remote_usage, config_dirs as cost_config_dirs, milestone_usage, parse_baseline,
                        render as render_cost, uncounted_engines)
from tools.git_cmd import git_missing, run_git, state_path
from tools.state_ctl import read_timeline_events
from tools.transcripts import (agy_transcript_files, default_agy_dirs, expand_projects, parse_time, read_records,
                               transcript_files, unreadable_lines)
from tools.workflow_config import load_valid_config

RETRO_PACK_DIR = Path(".yunstack") / "state" / "retro"

# Exception-driven retro priority: higher number = reviewed first by human
EXCEPTION_PRIORITY = {
    "H": 100,
    "I": 95,
    "G": 90,
    "ask-now": 85,
    "ask": 85,
    "ask-later": 80,
    "D": 80,
    "E": 70,
    "F": 65,
    "assume": 60,
    "notify": 55,
    "experiment": 50,
}
UNKNOWN_PRIORITY = 110  # a category typo goes first: nobody knows how risky it is
AUTO_PASS_CATEGORIES = {"A", "B", "C", "auto"}


def _lite_rows(decisions_path: Path) -> list[dict[str, str]] | None:
    """Rows of a lite table, or None when the header is not the lite one; an unknown category is kept as written."""
    rows = table_rows(decisions_path.read_text(encoding="utf-8"))
    if not rows or not all(name in rows[0] for name in LITE_DECISION_COLUMNS):
        return None
    parsed = []
    for number, cells in enumerate(rows[1:], 1):
        row = dict(zip(rows[0], cells))
        parsed.append({
            "id": str(number), "question": row["問題"], "choice": row["選擇"],
            "reason": row["為什麼"], "evidence": row.get("證據", ""), "category": row["類別"].strip("`").lower(),
        })
    return parsed


def _is_spec_folder(path: Path) -> bool:
    return (path / "spec.md").is_file() or (path / "decisions.md").is_file()


def filter_retro_decisions(
    specs_root: Path | str, max_human_items: int = 5
) -> dict[str, Any]:
    """Scan specs/*/decisions.md and produce an exception-driven human review queue.

 Low-risk delegated decisions (A/B/C/auto) are auto-passed and counted only.
 High-impact or assumed decisions (D/E/F/G/H/I/ask/assume/experiment) are sorted
 by risk priority and capped at `max_human_items`.
 """
    root = Path(specs_root)
    counts: dict[str, int] = {}
    exceptions: list[dict[str, Any]] = []
    total = 0
    auto_passed = 0

    if _is_spec_folder(root):
        files = [root / "decisions.md"] if (root / "decisions.md").is_file() else []
    else:
        files = sorted(root.glob("*/decisions.md"))
    for decisions_file in files:
        spec_name = decisions_file.parent.name
        rows = _lite_rows(decisions_file)
        if rows is None:
            rows, _ = parse_decision_rows(decisions_file)
        for row in rows:
            total += 1
            cat = row["category"]
            counts[cat] = counts.get(cat, 0) + 1
            if cat in AUTO_PASS_CATEGORIES:
                auto_passed += 1
            else:
                exceptions.append(
                    {
                        "spec": spec_name,
                        "priority": EXCEPTION_PRIORITY.get(cat, UNKNOWN_PRIORITY),
                        **row,
                    }
                )

    exceptions.sort(key=lambda item: (-item["priority"], item["spec"], item["id"]))
    review_queue = exceptions[:max_human_items]
    overflow_count = max(0, len(exceptions) - len(review_queue))
    return {
        "total": total,
        "auto_passed": auto_passed,
        "exception_total": len(exceptions),
        "max_human_items": max_human_items,
        "overflow_count": overflow_count,
        "counts_by_category": counts,
        "review_queue": review_queue,
    }


def repeated_categories(specs_root: Path | str, min_repeats: int) -> list[dict[str, Any]]:
    """review.md categories found in at least `min_repeats` specs, most specs first, with
 {spec: [locations]}. A review.md that cannot be read counts as none (check_spec reports it)."""
    seen: dict[str, dict[str, list[str]]] = {}
    for review in sorted(Path(specs_root).glob(f"*/{REVIEW_FILE}")):
        try:
            findings, _ = review_findings(read_text(review))
        except ValueError:
            continue
        for row in findings:
            seen.setdefault(row["類別"], {}).setdefault(review.parent.name, []).append(row["位置"])
    found = [{"category": category, "specs": len(where), "where": where}
             for category, where in seen.items() if len(where) >= min_repeats]
    return sorted(found, key=lambda item: (-item["specs"], item["category"]))


def next_retro_report_path(root: Path, spec_name: str) -> Path:
    """Next `docs/retro/spec<編號>_retro<第幾次>.md` relative path for `spec_name`."""
    match = re.match(r"^(\d+)", spec_name)
    num = match.group(1) if match else spec_name
    folder = root / "docs" / "retro"
    highest = 0
    pattern = re.compile(rf"^spec{re.escape(num)}_retro(\d+)\.md$")
    if folder.is_dir():
        for entry in folder.iterdir():
            hit = pattern.match(entry.name)
            if hit:
                highest = max(highest, int(hit.group(1)))
    return Path("docs") / "retro" / f"spec{num}_retro{highest + 1}.md"


def _read_state_milestone(root: Path) -> tuple[str | None, str | None]:
    path = state_path(root)
    if not path.is_file():
        return None, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, None
    milestone = data.get("milestone") if isinstance(data, dict) else None
    if not isinstance(milestone, dict):
        return None, None
    base_commit = milestone.get("base_commit")
    usage_baseline = milestone.get("usage_baseline")
    return (
        base_commit if isinstance(base_commit, str) and base_commit.strip() else None,
        usage_baseline if isinstance(usage_baseline, str) and usage_baseline.strip() else None,
    )


def _collect_commits(root: Path, base_commit: str | None, since_iso: str | None) -> str:
    if base_commit:
        res = run_git(root, "log", "--oneline", f"{base_commit}..HEAD")
        if res.returncode == 0:
            return res.stdout.strip() or "（期間無 commit）"
        if git_missing(res):
            return f"（{res.stderr.strip()}）"
    if since_iso:
        res = run_git(root, "log", "--oneline", f"--since={since_iso}")
        if res.returncode == 0:
            return res.stdout.strip() or "（期間無 commit）"
        if git_missing(res):
            return f"（{res.stderr.strip()}）"
    res = run_git(root, "log", "--oneline", "-n", "50")
    if res.returncode != 0:
        return f"（讀不到 git 紀錄：{res.stderr.strip() or '非 git repo'}）"
    return res.stdout.strip() or "（無 commit 紀錄）"


def _collect_transcript_table(files: list[Any], since: Any, unreadable: list[Path]) -> str:
    if not files:
        lines = ["（找不到逐字稿）", *unreadable_lines(unreadable)]
        return "\n".join(lines)
    counts: dict[tuple[str, str], list[Any]] = {(s, p): [0, None, None] for s, p, _ in files}
    for session, part, record in read_records(files, since, unreadable):
        row = counts[(session, part)]
        row[0] += 1
        when = record.get("timestamp") or record.get("created_at")
        if when:
            row[1] = min(row[1] or when, when)
            row[2] = max(row[2] or when, when)
    lines = ["| session | 部分 | 紀錄數 | 最早 | 最晚 |", "|---|---|---:|---|---|"]
    for (session, part), (count, first, last) in counts.items():
        lines.append(f"| {session} | {part} | {count} | {first or '—'} | {last or '—'} |")
    lines += unreadable_lines(unreadable)
    return "\n".join(lines)


def _rel_posix(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


_PHASE_PAIRS = (
    ("實作", "implement_start", "implement_end"),
    ("審查", "review_start", "review_end"),
    ("跑測試", "tests_start", "tests_end"),
    ("等使用者回覆", "user_wait_start", "user_wait_end"),
    ("等 CI", "ci_start", "ci_end"),
)
_SESSION_START_EVENTS = frozenset({"implement_start", "review_start"})


def _merge_intervals(intervals: list[tuple[float, float]]) -> list[tuple[float, float]]:
    valid = sorted((s, e) for s, e in intervals if e > s)
    if not valid:
        return []
    merged = [valid[0]]
    for start, end in valid[1:]:
        prev_s, prev_e = merged[-1]
        if start <= prev_e:
            merged[-1] = (prev_s, max(prev_e, end))
        else:
            merged.append((start, end))
    return merged


def _clip_intervals(intervals: list[tuple[float, float]], start: float | None,
                    end: float | None) -> list[tuple[float, float]]:
    """The parts inside the spec's own start-end window, so no stage can pass 100%."""
    lo = float("-inf") if start is None else start
    hi = float("inf") if end is None else end
    return [(max(s, lo), min(e, hi)) for s, e in intervals if min(e, hi) > max(s, lo)]


def _pop_earliest_start(
    open_by_detail: dict[str, list[float]],
    anon_starts: list[float],
    closed_details: set[str] | None = None,
) -> float | None:
    best_ts: float | None = anon_starts[0] if anon_starts else None
    best_key: str | None = None
    for key, queue in open_by_detail.items():
        if queue and (best_ts is None or queue[0] < best_ts):
            best_ts = queue[0]
            best_key = key
    if best_ts is None:
        return None
    if best_key is None:
        return anon_starts.pop(0)
    queue = open_by_detail[best_key]
    s_ts = queue.pop(0)
    if not queue:
        del open_by_detail[best_key]
        if closed_details is not None:
            closed_details.add(best_key)
    return s_ts


def _pair_events(
    events: list[dict[str, Any]],
    start_ev: str,
    end_ev: str,
    *,
    match_by_detail: bool | None = None,
) -> list[tuple[float, float]]:
    """Pair start/end timeline events into wall-clock intervals.

    Session phases (`implement_*`, `review_*`) match and deduplicate strictly by `detail` (session address)
    so duplicate end events (`wait_done` + `archive`) never steal another parallel session's start.
    Other phases (`tests_*`, `user_wait_*`, `ci_*`) use `detail` as free-form notes/metadata and fall back
    to the earliest unpaired start when start/end details differ.
    """
    strict_detail = (start_ev in _SESSION_START_EVENTS) if match_by_detail is None else match_by_detail
    open_by_detail: dict[str, list[float]] = {}
    anon_starts: list[float] = []
    closed_details: set[str] = set()
    intervals: list[tuple[float, float]] = []
    for item in events:
        ev = item.get("event")
        ts = item["_dt"].timestamp()
        detail = str(item.get("detail") or "").strip()
        if ev == start_ev:
            if detail:
                if strict_detail:
                    closed_details.discard(detail)
                open_by_detail.setdefault(detail, []).append(ts)
            else:
                anon_starts.append(ts)
        elif ev == end_ev:
            s_ts: float | None = None
            if strict_detail:
                if detail:
                    queue = open_by_detail.get(detail)
                    if queue:
                        s_ts = queue.pop(0)
                        if not queue:
                            del open_by_detail[detail]
                            closed_details.add(detail)
                    elif detail in closed_details:
                        continue
                    elif anon_starts:
                        s_ts = anon_starts.pop(0)
                else:
                    if anon_starts:
                        s_ts = anon_starts.pop(0)
                    else:
                        s_ts = _pop_earliest_start(open_by_detail, anon_starts, closed_details)
            else:
                if detail and detail in open_by_detail:
                    queue = open_by_detail[detail]
                    s_ts = queue.pop(0)
                    if not queue:
                        del open_by_detail[detail]
                else:
                    s_ts = _pop_earliest_start(open_by_detail, anon_starts)
            if s_ts is not None and ts >= s_ts:
                intervals.append((s_ts, ts))
    return _merge_intervals(intervals)


def _extract_content_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                for key in ("text", "content"):
                    val = item.get(key)
                    if isinstance(val, str):
                        parts.append(val)
        return "\n".join(parts)
    if isinstance(value, dict):
        for key in ("text", "content"):
            val = value.get(key)
            if isinstance(val, str):
                return val
    return ""


def _record_text(record: dict[str, Any]) -> str:
    """Extract text from top-level `content` and Claude Code's nested `message.content`."""
    parts: list[str] = []
    top = _extract_content_text(record.get("content"))
    if top:
        parts.append(top)
    msg = record.get("message")
    if isinstance(msg, dict):
        nested = _extract_content_text(msg.get("content"))
        if nested:
            parts.append(nested)
    return "\n".join(parts)


_OPENING_CHARS = 300  # the task sentence; a later mention of a role is talk about it, not the session's own role


def _opens_session(record: dict[str, Any]) -> bool:
    """True for the message that opened a session: Claude Code's has no parent, Antigravity's is step 0."""
    return record.get("type") in ("user", "USER_INPUT") and not record.get("parentUuid") and not record.get("step_index")


def _format_minutes(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    mins = seconds / 60.0
    if mins >= 60.0:
        hours = int(mins // 60)
        rem = mins - hours * 60
        return f"{mins:.1f} 分（{hours} 小時 {rem:.0f} 分）"
    return f"{mins:.1f} 分"


def compute_dev_time(
    root: Path,
    spec_name: str,
    files: list[Any],
    since_dt: Any,
    unreadable: list[Path] | None = None,
) -> dict[str, Any]:
    """Compute spec total elapsed time and 5-stage breakdown from timeline events with legacy fallback."""
    events = read_timeline_events(root, spec=spec_name, since=since_dt)

    # Collect transcript session spans for legacy fallback & total window estimation
    session_spans: dict[tuple[str, str], list[float]] = {}
    session_roles: dict[str, str] = {}
    st_file = state_path(root)
    if st_file.is_file():
        try:
            st_data = json.loads(st_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            st_data = {}
        if isinstance(st_data, dict):
            for s in st_data.get("sessions") or []:
                if isinstance(s, dict) and isinstance(s.get("address"), str) and isinstance(s.get("role"), str):
                    session_roles[s["address"]] = s["role"]

    transcript_role_hints: dict[str, str] = {}
    if files:
        for session, part, record in read_records(files, since_dt, unreadable):
            when = parse_time(record.get("timestamp") or record.get("created_at"))
            if when is not None:
                ts = when.timestamp()
                span = session_spans.setdefault((session, part), [ts, ts])
                span[0] = min(span[0], ts)
                span[1] = max(span[1], ts)
            if session not in transcript_role_hints and _opens_session(record):
                opening = _record_text(record)[:_OPENING_CHARS]
                if "reviewer_" in opening:
                    transcript_role_hints[session] = "review"
                elif "implementer" in opening:
                    transcript_role_hints[session] = "implement"

    # Determine start & end timestamps of spec
    start_candidates: list[float] = []
    end_candidates: list[float] = []
    for item in events:
        ts = item["_dt"].timestamp()
        if item["event"] == "spec_start":
            start_candidates.append(ts)
        elif item["event"] == "spec_merged":
            end_candidates.append(ts)
    if events:
        if not start_candidates:
            start_candidates.append(events[0]["_dt"].timestamp())
        if not end_candidates:
            end_candidates.append(events[-1]["_dt"].timestamp())
    if not start_candidates and session_spans:
        start_candidates.append(min(s for s, _ in session_spans.values()))
    if not end_candidates and session_spans:
        end_candidates.append(max(e for _, e in session_spans.values()))
    if not start_candidates and since_dt is not None:
        start_candidates.append(since_dt.timestamp())

    start_ts = min(start_candidates) if start_candidates else None
    end_ts = max(end_candidates) if end_candidates else None
    total_seconds = (end_ts - start_ts) if (start_ts is not None and end_ts is not None and end_ts > start_ts) else None

    # Compute each of the 5 required buckets
    buckets: list[dict[str, Any]] = []
    known_total = 0.0
    for label, start_ev, end_ev in _PHASE_PAIRS:
        intervals = _clip_intervals(_pair_events(events, start_ev, end_ev), start_ts, end_ts)
        if intervals:
            sec = sum(e - s for s, e in intervals)
            known_total += sec
            buckets.append({
                "stage": label,
                "seconds": sec,
                "percent": round(sec / total_seconds * 100.0, 1) if total_seconds else None,
                "source": "實測時間點",
            })
            continue
        # Legacy fallback for 實作 / 審查 from transcript spans when timeline events are absent
        if label in ("實作", "審查") and session_spans:
            want = "implement" if label == "實作" else "review"
            matched: list[tuple[float, float]] = []
            for (sid, _), (s_ts, e_ts) in session_spans.items():
                role = session_roles.get(sid, "")
                hint = transcript_role_hints.get(sid, "")
                is_rev = role.startswith("reviewer") or role == "blackbox_tester" or hint == "review"
                is_impl = role == "implementer" or hint == "implement"
                if (want == "review" and is_rev) or (want == "implement" and is_impl):
                    matched.append((s_ts, e_ts))
            merged = _clip_intervals(_merge_intervals(matched), start_ts, end_ts)
            if merged:
                sec = sum(e - s for s, e in merged)
                known_total += sec
                buckets.append({
                    "stage": label,
                    "seconds": sec,
                    "percent": round(sec / total_seconds * 100.0, 1) if total_seconds else None,
                    "source": "推估（依逐字稿起訖時間）",
                })
                continue
        buckets.append({
            "stage": label,
            "seconds": None,
            "percent": None,
            "source": "資訊不足（舊資料未記時間點）",
        })

    return {
        "start_ts": start_ts,
        "end_ts": end_ts,
        "total_seconds": total_seconds,
        "known_seconds": known_total,
        "buckets": buckets,
    }


def render_dev_time(summary: dict[str, Any]) -> str:
    total = summary.get("total_seconds")
    if total is not None and total > 0:
        header = f"總經過時間：{_format_minutes(total)}"
    else:
        header = "總經過時間：資訊不足（尚未記錄開工與合併時間點，亦無可用逐字稿時間窗）"
    lines = [
        header,
        "",
        "| 階段 | 耗時 | 占比 | 資料來源／推估依據 |",
        "|---|---:|---:|---|",
    ]
    for item in summary["buckets"]:
        dur = _format_minutes(item["seconds"])
        pct = f"{item['percent']:.1f}%" if item["percent"] is not None else "—"
        lines.append(f"| {item['stage']} | {dur} | {pct} | {item['source']} |")
    if total is not None and total > 0:
        unallocated = max(0.0, total - float(summary.get("known_seconds") or 0.0))
        if unallocated >= 60.0 and any(b["seconds"] is None for b in summary["buckets"]):
            lines.append(
                f"\n（未分配空檔約 {_format_minutes(unallocated)}，因部分區段資訊不足／舊資料未記時間點而未強行拆分）"
            )
    return "\n".join(lines)


def prepare_retro_pack(
    spec_dir: Path | str,
    project_root: Path | str | None = None,
    config_dirs: list[str] | None = None,
    also: list[str] | None = None,
    since: str | None = None,
    estimate: int | None = None,
    out_dir: Path | str | None = None,
    agy_dirs: list[str] | None = None,
) -> dict[str, Any]:
    """collect host-side retro data (cost, transcripts, decisions filter, repeated review
 categories, zero-open rules, period commits) and write pack.md + task.md for `retro_writer`."""
    spec_path = Path(spec_dir)
    if not spec_path.is_dir():
        raise ValueError(f"找不到規格資料夾：{spec_path}")
    specs_root = spec_path.parent if _is_spec_folder(spec_path) else spec_path
    root = Path(project_root) if project_root else specs_root.parent
    cfg = load_valid_config(project_root=root)

    base_commit, baseline_text = _read_state_milestone(root)
    warnings: list[str] = []
    if since:
        since_dt = parse_time(since)
        if since_dt is None:
            raise ValueError(f"--since 不是 ISO 8601 時間：{since}")
        since_text = since
    else:
        since_dt = parse_baseline(baseline_text or "")
        since_text = baseline_text or "未指定"
        if since_dt is None:
            warnings.append(
                f"[WARN] 狀態檔 milestone.usage_baseline 缺少有效 ISO 8601 時間戳（目前：{baseline_text or '未設定'}），"
                "無法套用時間窗；以下花費與零開啟統計可能混入歷史舊對話，請先以 state_ctl.py baseline 更新基準或改傳 --since <ISO 時間>"
            )

    dirs, acct_note = cost_config_dirs(root, list(config_dirs or []))
    resolved_agy = [Path(d).expanduser() for d in agy_dirs] if agy_dirs else default_agy_dirs()
    projects = expand_projects(root, list(also or []))
    unreadable: list[Path] = []
    claude_files = transcript_files(dirs, projects, unreadable)
    agy_files = agy_transcript_files(resolved_agy, projects, unreadable)
    files = claude_files + agy_files
    remote_rows, remote_uncounted = collect_remote_usage(root, projects, since_dt)
    rows = (milestone_usage(files, since_dt, unreadable) if files else []) + remote_rows
    uncounted, _ = uncounted_engines(
        cfg, root, has_claude=bool(claude_files), has_agy=bool(agy_files) or bool(remote_rows)
    )
    uncounted = [*uncounted, *remote_uncounted]
    cost_text = render_cost(rows, uncounted, since_text, estimate, cfg["experiment"]["stop_factor"])
    if warnings:
        cost_text = "\n".join(warnings) + "\n\n" + cost_text
    if acct_note:
        cost_text += "\n" + acct_note
    if unreadable:
        cost_text += "\n" + "\n".join(unreadable_lines(unreadable))

    transcript_text = _collect_transcript_table(files, since_dt, unreadable)
    max_items = int((cfg.get("retro") or {}).get("max_human_items", 5))
    decisions_json = json.dumps(filter_retro_decisions(spec_path, max_human_items=max_items), ensure_ascii=False, indent=2)
    repeats = cfg["context_hygiene"]["promote_min_repeats"]
    promote_json = json.dumps(
        {"promote_min_repeats": repeats, "categories": repeated_categories(specs_root, repeats)},
        ensure_ascii=False, indent=2,
    )
    if files:
        active_sessions: set[tuple[str, str]] = set()
        window_records: list[dict[str, Any]] = []
        for session, part, record in read_records(files, since_dt, unreadable):
            active_sessions.add((session, part))
            window_records.append(record)
        zero_list = zero_open(root, window_records)
        scanned = len(active_sessions) if since_dt is not None else len(files)
        window_note = f"（基準 {since_text} 之後）" if since_dt is not None else ""
        zero_lines = [
            f"{len(rule_candidates(root))} 份規則檔，{len(zero_list)} 份零開啟，掃了 {scanned} 份逐字稿{window_note}",
            *([f"- {rel}" for rel in zero_list] if zero_list else ["（無）"]),
        ]
        if uncounted:
            zero_lines.append(f"[WARN] 統計不完整（未計入：{'、'.join(uncounted)}），不可直接作為刪除規則依據")
        if warnings:
            zero_lines.extend(warnings)
        zero_text = "\n".join(zero_lines)
    else:
        zero_text = "（找不到逐字稿，略過零開啟規則清單）"
    commits_text = _collect_commits(root, base_commit, since_dt.isoformat() if since_dt else None)
    dev_time_summary = compute_dev_time(root, spec_path.name, files, since_dt, unreadable)
    dev_time_text = render_dev_time(dev_time_summary)

    report_rel = next_retro_report_path(root, spec_path.name)
    pack_dir = Path(out_dir) if out_dir else root / RETRO_PACK_DIR / spec_path.name
    pack_dir.mkdir(parents=True, exist_ok=True)
    pack_file = pack_dir / "pack.md"
    task_file = pack_dir / "task.md"
    pack_rel = _rel_posix(pack_file, root)
    task_rel = _rel_posix(task_file, root)
    spec_rel = _rel_posix(spec_path, root)

    pack_content = "\n".join([
        f"# Retro 資料包：{spec_path.name}",
        "",
        "由 `tools/retro_filter.py --pack` 在主機端收集；寫報告崗位不需執行 `git` 或讀逐字稿原文。",
        "",
        "## 1. 花費（cost.py）",
        "",
        cost_text,
        "",
        "## 2. 逐字稿清單（transcripts.py）",
        "",
        transcript_text,
        "",
        "## 3. 單一規格決策篩選（retro_filter.py）",
        "",
        "```json",
        decisions_json,
        "```",
        "",
        "## 4. 跨規格重複審查類別（retro_filter.py --promote）",
        "",
        "```json",
        promote_json,
        "```",
        "",
        "## 5. 零開啟規則清單（context_usage.py）",
        "",
        zero_text,
        "",
        "## 6. 期間 commit 紀錄（git log）",
        "",
        "```text",
        commits_text,
        "```",
        "",
        "## 7. 開發時間統計（自動計算）",
        "",
        dev_time_text,
        "",
    ])
    pack_file.write_text(pack_content, encoding="utf-8")

    task_content = "\n".join([
        f"# Retro 報告任務單：{spec_path.name}",
        "",
        "你是 `retro_writer`（寫複盤報告崗位）。由 `tools/retro_filter.py --pack` 產生。",
        "",
        "## 輸入檔案（不需執行 `git`，也不需讀逐字稿原文）",
        "",
        f"- 主機端已收集的 7 項統計與紀錄：`{pack_rel}`",
        f"- 規格與證據：`{spec_rel}/spec.md`、`{spec_rel}/proof.md`、`{spec_rel}/review.md`、`{spec_rel}/decisions.md`、`{spec_rel}/tdd-red.md`（存在者皆讀）",
        "- 規則維護判斷基準：`modules/rule-maintenance.md` 與 `skills/retro/SKILL.md`",
        "",
        "## 輸出要求（A 版固定範本：正文 ≤ 100 行加附錄）",
        "",
        f"依 `templates/retro/report-A.md.tmpl` 產出複盤報告，寫入 `{report_rel.as_posix()}`：",
        "1. **重點與決定**：須含「3 個最重要的發現」與「要使用者決定的事」。",
        "2. **開發時間**：直接引用資料包第 7 節「開發時間統計」的總經過時間與五階段（實作、審查、跑測試、等使用者回覆、等 CI）耗時、占比（%）及推估／資訊不足依據，不自行重算或猜測。",
        "3. **花費**：照資料包花費表整理，讀不到用量的引擎或遠端帳號標「未計入」與原因，估算差距照抄。",
        "4. **決策**（決策分流）：列出 6 類各幾條（auto 只計數），針對清單判斷哪些停太早、哪些該問沒問。",
        "5. **品質**（品質證據）：`情境：` 結果、TDD 紅燈有沒有缺、審查退回次數與原因，並納入跨規格重複審查類別。",
        "6. **sleep 推定**（sleep 推定核對）：有跑 sleep 才填；沒有則註明「本次無 sleep 模式」。",
        "7. **改進候選**（環境改善候選）：依嚴重度排序，每條標 7 類之一（找檔案、自動檢查、審查規則、規則檔太肥、工具成本、沒作用的規則、缺資訊），並依 rule-maintenance 建議層級與去留；只提案，不直接改規則檔。",
        "8. **格式把關**：正文（`## 附錄` 之前）不超過 100 行、每節第一句為白話結論、術語首次出現附白話說明、正文表格每格不超過 15 字（附錄明細表不受限）；寫完後執行 `python tools/retro_filter.py --check-report " + report_rel.as_posix() + "` 驗證通過。",
        "",
        "## 工作區唯讀時的補救做法",
        "",
        f"- 若工作區唯讀或寫入 `{report_rel.as_posix()}` 被拒（例如另一 Windows 帳號執行 `agy`），**不要卡住**：直接把完整報告全文印在畫面最後（第一行註明目標路徑 `{report_rel.as_posix()}`），由主 session 讀畫面後寫入該檔。",
        "- 最後附上 3 個最重要的發現。",
        "",
    ])
    task_file.write_text(task_content, encoding="utf-8")
    return {
        "spec": spec_path.name,
        "report_path": report_rel.as_posix(),
        "pack": pack_rel,
        "task": task_rel,
        "warnings": warnings,
    }


BODY_MAX_LINES = 100
BODY_CELL_MAX_CHARS = 15
DEV_TIME_BUCKETS = ("跑測試", "審查", "實作", "等使用者回覆", "等 CI")
JARGON_TERMS = (
    "PR", "commit", "tokens", "cache", "worktree", "CI", "hook", "TDD",
    "handoff", "plugin", "repo", "session", "API", "OAuth", "sandbox", "runas",
)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_TABLE_SEP_CELL_RE = re.compile(r"^:?-{2,}:?$")
_NUMBERED_RE = re.compile(r"^\d+[.)]\s+")


def _has_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(text))


def _is_explained_on_line(line: str, match: re.Match[str]) -> bool:
    """Return True if a jargon term at `match` carries a nearby plain-language Chinese explanation."""
    after = line[match.end():]
    before = line[:match.start()]
    # Pattern 1: term followed within 10 chars by （...CJK...） or (...CJK...)
    paren_after = re.match(r"[^（(\n]{0,10}[（(]([^）)\n]+)[）)]", after)
    if paren_after and _has_cjk(paren_after.group(1)):
        return True
    # Pattern 2: Chinese phrase immediately followed by （...term...） or (...term...)
    if re.search(r"[\u4e00-\u9fff][^）)\n]{0,6}[（(][^）)\n]{0,10}$", before):
        return True
    # Pattern 3: term followed by 「是/指/即 + CJK」
    if re.match(r"\s*(?:是|指|即|為)\s*[\u4e00-\u9fff]", after):
        return True
    return False


def _strip_code_spans(line: str) -> str:
    return re.sub(r"`[^`]*`", "", line)


def _clean_cell_text(cell: str) -> str:
    text = cell.strip()
    text = text.replace("**", "").replace("__", "").replace("`", "")
    return text.strip()


def validate_retro_report(text: str) -> list[str]:
    """Validate a Version A retro report (<= 100-line body + appendix, sections, 開發時間, jargon, <= 15-char body cells)."""
    lines = text.splitlines()
    problems: list[str] = []

    appendix_idx: int | None = None
    in_fence = False
    for idx, line in enumerate(lines):
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence and re.match(r"^##\s+附錄\b", line.strip()):
            appendix_idx = idx
            break

    if appendix_idx is None:
        problems.append("缺少「## 附錄」區塊（複盤報告須採正文加附錄結構）")
        body_lines = lines
    else:
        body_lines = lines[:appendix_idx]

    if len(body_lines) > BODY_MAX_LINES:
        problems.append(f"正文超過 {BODY_MAX_LINES} 行上限（目前 {len(body_lines)} 行，含 ## 附錄 之前）")

    # Parse body ## sections
    sections: list[tuple[str, int, list[tuple[int, str]]]] = []
    in_fence = False
    for lineno, line in enumerate(body_lines, 1):
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
        if not in_fence and stripped.startswith("## "):
            sections.append((stripped[3:].strip(), lineno, []))
        elif sections:
            sections[-1][2].append((lineno, line))

    if not sections:
        problems.append("正文缺少任何「## 」章節標題")
    else:
        first_heading, _, first_body = sections[0]
        first_text = "\n".join(line for _, line in first_body)
        if "3 個最重要的發現" not in first_heading and "3 個最重要的發現" not in first_text:
            problems.append("第一節缺少「3 個最重要的發現」")
        if not any(k in first_heading or k in first_text for k in ("要使用者決定的事", "要你決定的事")):
            problems.append("第一節缺少「要使用者決定的事」")

        dev_section = next(((h, b) for h, _, b in sections if "開發時間" in h), None)
        if dev_section is None:
            problems.append("正文缺少「開發時間」節")
        else:
            dev_text = "\n".join(line for _, line in dev_section[1])
            missing_buckets = [bucket for bucket in DEV_TIME_BUCKETS if bucket not in dev_text]
            if missing_buckets:
                problems.append(f"「開發時間」節缺少拆分項目：{'、'.join(missing_buckets)}")
            if "%" not in dev_text and "％" not in dev_text:
                problems.append("「開發時間」節缺少占比（%）")

        headings_joined = "\n".join(h for h, _, _ in sections)
        for label, aliases in (
            ("花費", ("花費",)),
            ("決策", ("決策",)),
            ("品質", ("品質",)),
            ("sleep 推定", ("sleep",)),
            ("改進候選", ("改進候選", "改善候選")),
        ):
            if not any(alias in headings_joined for alias in aliases):
                problems.append(f"正文缺少「{label}」節")

        # Every body section must open with a plain-language conclusion sentence
        for heading, _, sec_lines in sections:
            first_non_blank = next((ln.strip() for _, ln in sec_lines if ln.strip()), "")
            if (
                not first_non_blank
                or first_non_blank.startswith(("#", "|", "- ", "* ", "> ", "```"))
                or _NUMBERED_RE.match(first_non_blank)
                or not _has_cjk(first_non_blank)
            ):
                problems.append(f"章節「{heading}」第一句須為白話結論句（目前開頭非正文結論）")

    # Body table cells <= 15 chars (appendix tables exempt)
    in_fence = False
    for lineno, line in enumerate(body_lines, 1):
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or not (stripped.startswith("|") and stripped.endswith("|")):
            continue
        raw_cells = [c.strip() for c in stripped.strip("|").split("|")]
        if raw_cells and all(_TABLE_SEP_CELL_RE.match(c) for c in raw_cells):
            continue
        for cell in raw_cells:
            cleaned = _clean_cell_text(cell)
            if len(cleaned) > BODY_CELL_MAX_CHARS:
                problems.append(
                    f"正文第 {lineno} 行表格儲存格超過 {BODY_CELL_MAX_CHARS} 字上限（{len(cleaned)} 字）：{cleaned}"
                )

    # First appearance of technical jargon in body must carry plain-language Chinese explanation
    seen_jargon: set[str] = set()
    in_fence = False
    for lineno, line in enumerate(body_lines, 1):
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or stripped.startswith("#"):
            continue
        scan_line = _strip_code_spans(line)
        for term in JARGON_TERMS:
            if term in seen_jargon:
                continue
            pattern = re.compile(rf"(?<![A-Za-z0-9_/.]){re.escape(term)}(?![A-Za-z0-9_/.])")
            hit = pattern.search(scan_line)
            if hit is None:
                continue
            seen_jargon.add(term)
            if not _is_explained_on_line(scan_line, hit):
                problems.append(f"正文第 {lineno} 行術語「{term}」首次出現未附白話中文說明")

    return problems


def _run_check_report_cli(args: list[str]) -> None:
    parser = argparse.ArgumentParser(prog="retro_filter.py --check-report <report_md>")
    parser.add_argument("--check-report", required=True, dest="report_path")
    parsed = parser.parse_args(args)
    if not parsed.report_path.strip():
        print("[FAIL] 找不到複盤報告：（未指定路徑）")
        sys.exit(1)
    report = Path(parsed.report_path)
    if not report.is_file():
        print(f"[FAIL] 找不到複盤報告：{report}")
        sys.exit(1)
    try:
        text = report.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        print(f"[FAIL] 讀不了複盤報告：{report}（{exc}）")
        sys.exit(1)
    problems = validate_retro_report(text)
    if problems:
        print(f"[FAIL] 複盤報告格式檢查未通過（{len(problems)} 項違規）：{report}")
        for item in problems:
            print(f"- {item}")
        sys.exit(1)
    print(f"[OK] 複盤報告符合 A 版格式規範：{report}")


def _run_pack_cli(args: list[str]) -> None:
    parser = argparse.ArgumentParser(prog="retro_filter.py <spec_dir> --pack")
    parser.add_argument("spec_dir")
    parser.add_argument("--pack", action="store_true")
    parser.add_argument("--project")
    parser.add_argument("--also", action="append", default=[])
    parser.add_argument("--config-dir", action="append", default=[])
    parser.add_argument("--agy-dir", action="append", default=[])
    parser.add_argument("--since")
    parser.add_argument("--estimate", type=int)
    parser.add_argument("--out-dir")
    parsed = parser.parse_args(args)
    try:
        info = prepare_retro_pack(
            parsed.spec_dir,
            project_root=parsed.project,
            config_dirs=parsed.config_dir,
            also=parsed.also,
            since=parsed.since,
            estimate=parsed.estimate,
            out_dir=parsed.out_dir,
            agy_dirs=parsed.agy_dir or None,
        )
    except (OSError, ValueError) as exc:
        print(f"[FAIL] {exc}")
        sys.exit(1)
    for warn in info.get("warnings") or []:
        print(warn, file=sys.stderr)
    print(json.dumps(info, ensure_ascii=False, indent=2))


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    args = sys.argv[1:]
    if not args or args[0] in ("-h", "--help"):
        print(__doc__.strip())
        return
    if any(arg == "--check-report" or arg.startswith("--check-report=") for arg in args):
        _run_check_report_cli(args)
        return
    if "--pack" in args:
        _run_pack_cli(args)
        return
    specs_dir = Path(args[0])
    if "--promote" in args:
        try:
            cfg = load_valid_config(project_root=specs_dir.parent)
        except (OSError, ValueError) as exc:
            print(f"[FAIL] {exc}")
            sys.exit(1)
        repeats = cfg["context_hygiene"]["promote_min_repeats"]  # load_valid_config checked it
        print(json.dumps({"promote_min_repeats": repeats, "categories": repeated_categories(specs_dir, repeats)},
                         ensure_ascii=False, indent=2))
        return
    if "--max-items" in args:
        max_items = int(args[args.index("--max-items") + 1])
    else:
        try:
            project = specs_dir.parent.parent if _is_spec_folder(specs_dir) else specs_dir.parent
            cfg = load_valid_config(project_root=project)
        except (OSError, ValueError) as exc:
            print(f"[FAIL] {exc}")
            sys.exit(1)
        max_items = int((cfg.get("retro") or {}).get("max_human_items", 5))
    report = filter_retro_decisions(specs_dir, max_human_items=max_items)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
