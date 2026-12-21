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

import json
import re
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.cli_args import parse_or_exit
from tools.check_spec import LITE_DECISION_COLUMNS, REVIEW_FILE, parse_decision_rows, read_text, review_findings, table_rows
from tools.context_usage import candidates as rule_candidates, zero_open
from tools.cost import (collect_remote_usage, config_dirs as cost_config_dirs, milestone_usage, parse_baseline,
                        render as render_cost, uncounted_engines)
from tools.git_cmd import git_missing, run_git, state_path
from tools.state_ctl import TODO_FIELDS, read_timeline_events, todo_lines
from tools.state_store import read_state as read_store
from tools.transcripts import (agy_transcript_files, default_agy_dirs, expand_projects, parse_time, project_key,
                               read_records, session_times, time_table, transcript_files, unreadable_lines)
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


def _read_state_todos(root: Path) -> list[dict[str, Any]]:
    """the todos review left in state.json; a missing or broken file, or a malformed item, gives none of it."""
    path = state_path(root)
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, ValueError):
        return []
    todos = data.get("todos") if isinstance(data, dict) else None
    if not isinstance(todos, list):
        return []
    return [t for t in todos if isinstance(t, dict) and all(isinstance(t.get(f), str) for f in TODO_FIELDS)]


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


REMOTE_NO_TIME = "讀不到時間：遠端帳號（hc）只回傳用量，沒有時間"


def _collect_transcript_table(files: list[Any], since: Any, unreadable: list[Path],
                              remote_rows: list[Any] | None = None) -> str:
    """Every conversation with its first and last time, or why it has none; remote Antigravity sessions included."""
    rows = session_times(files, since, unreadable) if files else []
    listed = {(row["session"], row["part"]) for row in rows}
    for session, part, *_ in remote_rows or []:
        if (session, part) not in listed:
            listed.add((session, part))
            rows.append({"session": session, "part": part, "count": "—", "first": None, "last": None, "why": REMOTE_NO_TIME})
    if not rows:
        return "\n".join(["（找不到逐字稿）", *unreadable_lines(unreadable)])
    return "\n".join([*time_table(rows), *unreadable_lines(unreadable)])


def spec_worktrees(root: Path, spec_name: str) -> list[Path]:
    """Folders the spec's implementation may have run in, even when already removed: `.claude/worktrees/<number>`
 and `.claude/worktrees/<spec name>` inside the repository, `<repo>-<number>` next to it (older versions), and every
 linked worktree whose branch ends in the spec's name."""
    # shortcut: a worktree in any other custom folder is found only while `git worktree list` still lists it;
    # add its pattern here if dispatch ever uses another location.
    resolved = Path(root).resolve()  # "." has no name: the sibling folder is named after the real one
    inside = resolved / ".claude" / "worktrees"
    found: list[Path] = []
    number = spec_name.split("-", 1)[0]
    if number.isdigit():
        found.append(inside / number)
    if spec_name not in ("", ".", "..") and Path(spec_name).name == spec_name:  # one folder name, nothing else
        found.append(inside / spec_name)
    if number.isdigit():
        found.append(resolved.parent / f"{resolved.name}-{number}")
    listing = run_git(root, "worktree", "list", "--porcelain")
    if listing.returncode == 0:
        folder: Path | None = None
        for line in listing.stdout.splitlines():
            if line.startswith("worktree "):
                folder = Path(line[len("worktree "):].strip())
            elif line.startswith("branch ") and folder is not None and line.rstrip().endswith("/" + spec_name):
                found.append(folder)
    unique: dict[str, Path] = {}  # one per transcript folder
    for path in found:
        unique.setdefault(project_key(path), path)
    return list(unique.values())


COMMIT_GAP_RATIO = 0.2  # tool time and commit window differ by more than this share of the smaller one ...
COMMIT_GAP_SECONDS = 600  # ... and by more than this: both have to hold for a warning


def spec_commit_times(root: Path, spec_name: str) -> tuple[float, float] | None:
    """(first, last) commit time of the commits that touched specs/<spec>; None without git or with under two times."""
    res = run_git(root, "log", "--format=%ct", "--", f"specs/{spec_name}")
    if res.returncode != 0:
        return None
    stamps = [int(word) for word in res.stdout.split() if word.isdigit()]
    return (float(min(stamps)), float(max(stamps))) if len(stamps) > 1 and max(stamps) > min(stamps) else None


def spec_commit_window(root: Path, spec_name: str) -> float | None:
    """Seconds from the first to the last commit that touched specs/<spec>; None without git or with under two times."""
    times = spec_commit_times(root, spec_name)
    return times[1] - times[0] if times else None


def _subtract_intervals(intervals: list[tuple[float, float]],
                        taken: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """The parts of `intervals` outside every interval in `taken` (both merged first)."""
    left = []
    cuts = _merge_intervals(taken)
    for start, end in _merge_intervals(intervals):
        cursor = start
        for cut_start, cut_end in cuts:
            if cut_end <= cursor or cut_start >= end:
                continue
            if cut_start > cursor:
                left.append((cursor, cut_start))
            cursor = max(cursor, cut_end)
        if cursor < end:
            left.append((cursor, end))
    return left


def commit_gap_warning(total: float | None, commit: float | None) -> str | None:
    if not total or not commit:
        return None
    gap = abs(total - commit)
    if gap <= COMMIT_GAP_SECONDS or gap <= COMMIT_GAP_RATIO * min(total, commit):
        return None
    return (f"[WARN] 工具算的總經過時間 {_format_minutes(total)}，和這份規格的 commit 時間窗（第一個到最後一個 commit）"
            f"{_format_minutes(commit)} 差距超過 {COMMIT_GAP_RATIO:.0%} 且超過 {COMMIT_GAP_SECONDS // 60} 分鐘："
            "兩個數字都列出，引用時對照第 6 節 commit 紀錄，不要只取其中一個；時間點只記到一部分時，建議引用 commit 時間窗")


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
_TEST_RUN_RE = re.compile(
    r"unittest|pytest|run_checks|vitest|\bjest\b|\b(?:npm|pnpm|yarn|cargo|go|dotnet|mvn|gradle)\s+(?:run\s+)?test\b")
_AGY_RAN_RE = re.compile(  # head of Antigravity's tool results
    r"Created At: (\S+)\s+(?:Completed At: (\S+)|Tool is running as a background task with task id: (\S+))")
_AGY_DONE_RE = re.compile(  # (notice time, task id, text up to the next notice)
    r'(?:\[Message\] timestamp=(\S+)[^\n]*)?Task id "([^"]+)" finished with result:(.*?)(?=\[Message\] timestamp=|\Z)', re.DOTALL)
_AGY_TOOK_RE = re.compile(r"^Duration: (?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", re.MULTILINE)
_CLAUDE_DONE_RE = re.compile(r"<tool-use-id>([^<]+)</tool-use-id>")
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
                intervals.append(_span(s_ts, ts))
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


def _span(start: float, end: float) -> tuple[float, float]:
    """Times are kept in whole seconds, so something that began and ended in the same one took 1, not nothing."""
    return start, end if end > start else start + 1


def _timed_stage(name: Any, args: Any) -> str | None:
    """The stage a tool call belongs to, when its own duration counts for one."""
    if name in ("AskUserQuestion", "ask_question"):
        return "等使用者回覆"
    command = (args.get("command") or args.get("CommandLine")) if isinstance(args, dict) else None
    return "跑測試" if _TEST_RUN_RE.search(str(command or "")) else None


def _note_agy_times(session: str, record: dict[str, Any], ts: float, waiting: dict[Any, tuple[str, float]],
                    spans: dict[str, list[tuple[float, float]]], results: dict[str, int]) -> None:
    """Antigravity: a step's results follow it in the order of its calls; a long command's comes later, by task id."""
    kind, content = record.get("type"), str(record.get("content") or "")
    if kind == "PLANNER_RESPONSE":
        results[session] = 0
        calls = record.get("tool_calls")
        for index, call in enumerate(calls if isinstance(calls, list) else []):
            stage = _timed_stage(call.get("name"), call.get("args")) if isinstance(call, dict) else None
            waiting.pop((session, index), None)
            if stage:
                waiting[(session, index)] = (stage, ts)
    elif kind == "GENERIC":
        key = (session, results.get(session, 0))
        results[session] = key[1] + 1
        ran = _AGY_RAN_RE.match(content)
        start = parse_time(ran[1]) if ran else None
        if key not in waiting or start is None:
            return
        stage, _ = waiting.pop(key)
        end = parse_time(ran[2])
        if ran[3]:
            waiting[ran[3]] = (stage, start.timestamp())
        elif end:
            spans.setdefault(stage, []).append(_span(start.timestamp(), end.timestamp()))
    elif kind == "SYSTEM_MESSAGE":
        for sent, task, text in _AGY_DONE_RE.findall(content):
            if task in waiting:
                stage, began = waiting.pop(task)
                took, when = _AGY_TOOK_RE.search(text), parse_time(sent)
                if took:
                    hours, minutes, seconds = (int(part or 0) for part in took.groups())
                    ended = began + hours * 3600 + minutes * 60 + seconds
                else:  # the notice may wait for the running step, so its own time beats the record's
                    ended = when.timestamp() if when else ts
                spans.setdefault(stage, []).append(_span(began, ended))


def _note_claude_times(record: dict[str, Any], ts: float, waiting: dict[Any, tuple[str, float]],
                       spans: dict[str, list[tuple[float, float]]]) -> None:
    """Claude Code: a call ends at its result; a background command's at the notification that names the call."""
    ended = _CLAUDE_DONE_RE.findall(_record_text(record)) if waiting else []
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_use":
            stage = _timed_stage(block.get("name"), block.get("input"))
            if stage:
                waiting[str(block.get("id"))] = (stage, ts)
        elif block.get("type") == "tool_result" and not _extract_content_text(
                block.get("content")).startswith("Command running in background"):
            ended.append(str(block.get("tool_use_id")))
    for call in ended:
        if call in waiting:
            stage, began = waiting.pop(call)
            spans.setdefault(stage, []).append(_span(began, ts))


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
    has_ci: bool = True,
) -> dict[str, Any]:
    """Compute spec total elapsed time and 5-stage breakdown from timeline events and transcripts.

 A stage with no time says why: it did not happen (0), nobody timed it apart, or the data is too old (資訊不足)."""
    events = read_timeline_events(root, spec=spec_name, since=since_dt)

    # Collect transcript session spans for legacy fallback & total window estimation
    session_spans: dict[tuple[str, str], list[float]] = {}
    session_roles: dict[str, str] = {}
    st_data, _ = read_store(root)  # sessions live in the runtime part (tools/state_store.py)
    for s in (st_data.get("sessions") or []) if isinstance(st_data, dict) else []:
        if isinstance(s, dict) and isinstance(s.get("address"), str) and isinstance(s.get("role"), str):
            session_roles[s["address"]] = s["role"]

    transcript_role_hints: dict[str, str] = {}
    waiting: dict[Any, tuple[str, float]] = {}
    results: dict[str, int] = {}
    tool_spans: dict[str, list[tuple[float, float]]] = {}
    if files:
        for session, part, record in read_records(files, since_dt, unreadable):
            when = parse_time(record.get("timestamp") or record.get("created_at"))
            if when is not None:
                ts = when.timestamp()
                span = session_spans.setdefault((session, part), [ts, ts])
                span[0] = min(span[0], ts)
                span[1] = max(span[1], ts)
                if part == "Antigravity":
                    _note_agy_times(session, record, ts, waiting, tool_spans, results)
                else:
                    _note_claude_times(record, ts, waiting, tool_spans)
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

    tracked = any(e.get("spec") == spec_name for e in events)
    # only the main session's transcript can show that something never happened; a reviewer's cannot
    main_seen = not unreadable and any(
        part == "主體" and sid not in transcript_role_hints and _clip_intervals([(s, e)], start_ts, end_ts)
        for (sid, part), (s, e) in session_spans.items())

    def no_time(label: str, start_ev: str) -> tuple[float | None, str]:
        inside = {e["event"] for e in events if start_ts <= e["_dt"].timestamp() <= end_ts}
        if start_ev in inside or any(name == label and start_ts <= ts <= end_ts for name, ts in waiting.values()):
            return None, "有開始、沒記到結束"
        if label == "等 CI" and not has_ci:
            return 0.0, "沒有開 PR，不用等 CI"
        if label == "等 CI" and tracked:
            return None, "沒有記到 CI 的起訖時間"
        if label in ("跑測試", "等使用者回覆") and main_seen:
            return 0.0, "時間點與本機逐字稿裡都沒有"
        if label in ("實作", "審查") and tracked:
            start, end = ("implement_start", "implement_end") if label == "實作" else ("review_start", "review_end")
            return None, f"沒記到，可用 `state_ctl.py mark {start}/{end} --spec {spec_name}` 補記"
        return None, "資訊不足（舊資料未記時間點，或讀不到逐字稿）"

    # Compute each of the 5 required buckets
    buckets: list[dict[str, Any]] = []
    known_total = 0.0
    stage_intervals: dict[str, list[tuple[float, float]]] = {}
    for label, start_ev, end_ev in _PHASE_PAIRS:
        timed = _clip_intervals(_pair_events(events, start_ev, end_ev), start_ts, end_ts)
        seen = _clip_intervals(tool_spans.get(label, []), start_ts, end_ts)
        intervals = _merge_intervals([*timed, *seen])
        if intervals:
            stage_intervals[label] = intervals
            sec = sum(e - s for s, e in intervals)
            known_total += sec
            buckets.append({
                "stage": label,
                "seconds": sec,
                "percent": round(sec / total_seconds * 100.0, 1) if total_seconds else None,
                "source": "＋".join([*(["實測時間點"] if timed else []), *(["逐字稿起訖"] if seen else [])]),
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
                stage_intervals[label] = merged
                sec = sum(e - s for s, e in merged)
                known_total += sec
                buckets.append({
                    "stage": label,
                    "seconds": sec,
                    "percent": round(sec / total_seconds * 100.0, 1) if total_seconds else None,
                    "source": "推估（依逐字稿起訖時間）",
                })
                continue
        if label == "實作" and (found := _worktree_estimate(root, spec_name, files or [], session_spans,
                                                            transcript_role_hints, start_ts, end_ts,
                                                            intervals_out=stage_intervals.setdefault(label, []))):
            sec, source = found
            known_total += sec
            buckets.append({"stage": label, "seconds": sec,
                            "percent": round(sec / total_seconds * 100.0, 1) if total_seconds else None, "source": source})
            continue
        sec, source = no_time(label, start_ev)
        buckets.append({"stage": label, "seconds": sec, "percent": sec, "source": source})  # 0 is 0%, unknown stays unknown

    # 實作 is whatever the spec's sessions were doing that no other stage took: a main session that also ran the tests
    # and waited for the reviewers spans all of it, so counting it whole put the shares far past 100%.
    others = [span for label, spans in stage_intervals.items() if label != "實作" for span in spans]
    for item in buckets:
        if item["stage"] == "實作" and stage_intervals.get("實作") and others:
            sec = sum(e - s for s, e in _subtract_intervals(stage_intervals["實作"], others))
            known_total -= item["seconds"] - sec
            item["seconds"] = sec
            item["percent"] = round(sec / total_seconds * 100.0, 1) if total_seconds else None
            item["source"] += "，扣掉和其他階段重疊的時間"

    return {
        "start_ts": start_ts,
        "end_ts": end_ts,
        "total_seconds": total_seconds,
        "commit_seconds": spec_commit_window(root, spec_name),
        "known_seconds": known_total,
        "buckets": buckets,
    }


def _worktree_estimate(root: Path, spec_name: str, files: list[Any], session_spans: dict[tuple[str, str], list[float]],
                       role_hints: dict[str, str], start_ts: float | None, end_ts: float | None,
                       intervals_out: list[tuple[float, float]] | None = None) -> tuple[float, str] | None:
    """Implementation time from the transcripts of the spec's worktree, for a session no dispatch tool opened."""
    keys = {project_key(path): path.name for path in spec_worktrees(root, spec_name)}
    mains = {session: path for session, part, path in files
             if part == "主體" and Path(path).parent.name in keys and role_hints.get(session) != "review"}
    spans = [tuple(span) for (session, _), span in session_spans.items() if session in mains]
    merged = _clip_intervals(_merge_intervals(spans), start_ts, end_ts)
    if not merged:
        return None
    used = [path for session, path in mains.items()  # only transcripts that put time inside the window
            if any(_clip_intervals([tuple(span)], start_ts, end_ts)
                   for (s, _), span in session_spans.items() if s == session)]
    sources = "、".join(f"{keys[Path(path).parent.name]}/{Path(path).name}" for path in used)
    if intervals_out is not None:
        intervals_out.extend(merged)
    return sum(e - s for s, e in merged), f"由逐字稿推估（{sources}）"


def render_dev_time(summary: dict[str, Any]) -> str:
    total = summary.get("total_seconds")
    if total is not None and total > 0:
        header = f"總經過時間：{_format_minutes(total)}"
    else:
        header = "總經過時間：資訊不足（尚未記錄開工與合併時間點，亦無可用逐字稿時間窗）"
    warning = commit_gap_warning(total, summary.get("commit_seconds"))
    lines = [
        header,
        *([warning] if warning else []),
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
                f"\n（其餘約 {_format_minutes(unallocated)}：主 session 自己做的事、沒分開計時的階段與閒置時間）"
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
    projects = expand_projects(root, [*(also or []), *spec_worktrees(root, spec_path.name)])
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

    transcript_text = _collect_transcript_table(files, since_dt, unreadable, remote_rows)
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
    dev_time_summary = compute_dev_time(root, spec_path.name, files, since_dt, unreadable,
                                        has_ci=cfg["git"]["remote_mode"] != "local-only")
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
        "## 8. 待辦（審查留下）",
        "",
        *todo_lines(_read_state_todos(root)),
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
        f"- 主機端已收集的 8 項統計與紀錄：`{pack_rel}`",
        f"- 規格與證據：`{spec_rel}/spec.md`、`{spec_rel}/proof.md`、`{spec_rel}/review.md`、`{spec_rel}/decisions.md`、`{spec_rel}/tdd-red.md`（存在者皆讀）",
        "- 規則維護判斷基準：`modules/rule-maintenance.md` 與 `skills/retro/SKILL.md`",
        "",
        "## 輸出要求（A 版固定範本：正文 ≤ 100 行加附錄）",
        "",
        f"依 `templates/retro/report-A.md.tmpl` 產出複盤報告，寫入 `{report_rel.as_posix()}`：",
        "1. **重點與決定**：須含「3 個最重要的發現」與「要使用者決定的事」。",
        "2. **開發時間**：直接引用資料包第 7 節「開發時間統計」的總經過時間與五階段（實作、審查、跑測試、等使用者回覆、等 CI）耗時、占比（%）與資料來源（含沒有時間的原因），不自行重算或猜測。",
        "3. **花費**：照抄資料包的引擎表（每個引擎一列、所有帳號合計，含約美金與額度當量；讀／寫／出比重放附錄）與換算說明、額度當量的註明（依實驗比例推估、未驗證），不再依帳號拆列；讀不到用量的引擎或遠端帳號標「未計入」與原因，估算差距照抄。",
        "4. **決策**（決策分流）：列出 6 類各幾條（auto 只計數），針對清單判斷哪些停太早、哪些該問沒問。",
        "5. **品質**（品質證據）：`情境：` 結果、TDD 紅燈有沒有缺、審查退回次數與原因，並納入跨規格重複審查類別；資料包第 8 節的審查待辦照列（沒有寫「無」）。",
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


PACK_VALUES = {"--project": "專案資料夾", "--since": "ISO 時間（例：2026-01-01T00:00:00Z）",
               "--estimate": "預估 token 數（整數）", "--out-dir": "輸出資料夾"}
PACK_MULTI = {"--also": "資料夾", "--config-dir": "設定資料夾", "--agy-dir": "Antigravity 資料夾"}


def _flag_names(args: list[str]) -> set[str]:
    return {arg.partition("=")[0] for arg in args if arg.startswith("--")}


def _int_value(parsed, flag: str) -> int | None:
    given = parsed.value(flag)
    if given is None:
        return None
    try:
        return int(given)
    except ValueError:
        print(f"[FAIL] {flag} 要接整數，收到：{given}")
        sys.exit(2)


def _run_check_report_cli(args: list[str]) -> None:
    parsed = parse_or_exit(args, values={"--check-report": "複盤報告路徑"}, max_positionals=0)
    if parsed.help:
        print(__doc__.strip())
        return
    report = Path(parsed.value("--check-report"))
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
    parsed = parse_or_exit(args, values=PACK_VALUES, multi=PACK_MULTI, switches=("--pack",), max_positionals=1)
    if parsed.help:
        print(__doc__.strip())
        return
    if not parsed.positionals:
        print("[FAIL] --pack 要給規格資料夾（例：python tools/retro_filter.py specs/005-demo --pack）")
        sys.exit(2)
    estimate = _int_value(parsed, "--estimate")
    try:
        info = prepare_retro_pack(
            parsed.positionals[0],
            project_root=parsed.value("--project"),
            config_dirs=parsed.values_of("--config-dir"),
            also=parsed.values_of("--also"),
            since=parsed.value("--since"),
            estimate=estimate,
            out_dir=parsed.value("--out-dir"),
            agy_dirs=parsed.values_of("--agy-dir") or None,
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
    if not args:
        print(__doc__.strip())
        return
    # three modes, each with its own flags; a flag from another mode is unknown in this one
    names = _flag_names(args)
    if "--check-report" in names:
        _run_check_report_cli(args)
        return
    if "--pack" in names:
        _run_pack_cli(args)
        return
    parsed = parse_or_exit(args, values={"--max-items": "人看的決策上限（整數）"}, switches=("--promote",),
                           max_positionals=1)
    if parsed.help:
        print(__doc__.strip())
        return
    if not parsed.positionals:
        print("[FAIL] 要給規格資料夾或 specs/（例：python tools/retro_filter.py specs/）")
        sys.exit(2)
    specs_dir = Path(parsed.positionals[0])
    max_items = _int_value(parsed, "--max-items")
    if parsed.has("--promote"):
        try:
            cfg = load_valid_config(project_root=specs_dir.parent)
        except (OSError, ValueError) as exc:
            print(f"[FAIL] {exc}")
            sys.exit(1)
        repeats = cfg["context_hygiene"]["promote_min_repeats"]  # load_valid_config checked it
        print(json.dumps({"promote_min_repeats": repeats, "categories": repeated_categories(specs_dir, repeats)},
                         ensure_ascii=False, indent=2))
        return
    if max_items is None:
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
