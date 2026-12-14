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
    if since:
        since_dt = parse_time(since)
        if since_dt is None:
            raise ValueError(f"--since 不是 ISO 8601 時間：{since}")
        since_text = since
    else:
        since_dt = parse_baseline(baseline_text or "")
        since_text = baseline_text or "未指定"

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
        zero_text = "\n".join(zero_lines)
    else:
        zero_text = "（找不到逐字稿，略過零開啟規則清單）"
    commits_text = _collect_commits(root, base_commit, since_dt.isoformat() if since_dt else None)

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
    ])
    pack_file.write_text(pack_content, encoding="utf-8")

    task_content = "\n".join([
        f"# Retro 報告任務單：{spec_path.name}",
        "",
        "你是 `retro_writer`（寫複盤報告崗位）。由 `tools/retro_filter.py --pack` 產生。",
        "",
        "## 輸入檔案（不需執行 `git`，也不需讀逐字稿原文）",
        "",
        f"- 主機端已收集的 6 項統計與紀錄：`{pack_rel}`",
        f"- 規格與證據：`{spec_rel}/spec.md`、`{spec_rel}/proof.md`、`{spec_rel}/review.md`、`{spec_rel}/decisions.md`、`{spec_rel}/tdd-red.md`（存在者皆讀）",
        "- 規則維護判斷基準：`modules/rule-maintenance.md` 與 `skills/retro/SKILL.md`",
        "",
        "## 輸出要求（A 版固定範本：正文 ≤ 100 行加附錄）",
        "",
        f"依 `templates/retro/report-A.md.tmpl` 產出複盤報告，寫入 `{report_rel.as_posix()}`：",
        "1. **重點與決定**：須含「3 個最重要的發現」與「要使用者決定的事」。",
        "2. **開發時間**：列出本規格從開工到合併的實際經過時間，拆成跑測試、審查、實作、等使用者回覆、等 CI 各花多少時間與占比（%）。",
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
