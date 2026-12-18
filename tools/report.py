"""Build the completion notice HTML of one spec folder. Standard library only; it only writes a file.

Sections, always in this order: 總覽 → 要你回答 → 待確認 → 怎麼測（證據 proof） → 風險 → 怎麼還原 → 已自行決定 → 原始紀錄.
- 總覽 comes from the folder's overview.md, written by the notifier_summary role; without it the
 page says 「總覽未提供」 and nothing is made up.
- The other sections are converted from spec.md, decisions.md, proof.md and review.md.
- 風險: the review level (a line 「審查等級：<等級>」 in review.md) and the finding counts; every nit is listed, marked fixed or 未修.
- 怎麼還原: `git revert -m 1 <merge commit>` when --merge-commit is given, else 「尚未合併」 (ship merges with a merge commit).
- Pictures are embedded as base64, so the page opens anywhere; long outputs and raw files are folded.

Usage:
 python tools/report.py specs/001-demo [--out <file.html>] [--merge-commit <commit>] # default: <spec folder>/report.html
"""
from __future__ import annotations

import base64
import html
import mimetypes
import re
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.cli_args import parse_or_exit
from tools.check_spec import (
    HANDLED_RE,
    IMAGE_RE,
    POST_MERGE_MARK,
    PROOF_FILE,
    REVIEW_FILE,
    SEVERITIES,
    TODO_RE,
    condition_command,
    condition_id,
    first_line,
    parse_proof,
    proof_item,
    proof_problems,
    read_text,
    review_findings,
    spec_conditions,
    table_rows,
)

OVERVIEW_FILE = "overview.md"
RAW_FILES = ("spec.md", "decisions.md", PROOF_FILE, "tdd-red.md", REVIEW_FILE)
REVIEW_LEVEL_RE = re.compile(r"^審查等級[：:](.*)$", re.M)  # the whole line: the note in brackets may hold spaces
FOLD_LINES = 10  # outputs longer than this start folded
ASK = ("ask-now", "ask-later")
CONFIRM = ("assume",)
NOTIFY = ("notify",)  # the main session's interface decisions are logged as notify
FOLDED_DECIDED = ("auto", "experiment")  # listed folded: only counts auto, still wants the why
FENCE_OPEN_RE = re.compile(r"^(`{3,}|~{3,})")
CODE_RE = re.compile(r"`([^`]+)`")
BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
STYLE = """
body{font-family:system-ui,"Microsoft JhengHei",sans-serif;max-width:960px;margin:2em auto;padding:0 1em;line-height:1.6;color:#222}
h1{border-bottom:2px solid #444}h2{margin-top:2em;border-bottom:1px solid #bbb}
table{border-collapse:collapse;width:100%;margin:.5em 0}th,td{border:1px solid #ccc;padding:.3em .6em;vertical-align:top;text-align:left}
th{background:#f3f3f3}pre{background:#f6f6f6;padding:.6em;overflow-x:auto}code{background:#f0f0f0;padding:0 .2em}
img{max-width:100%;border:1px solid #ccc}article{border:1px solid #ddd;border-radius:6px;padding:.4em 1em;margin:1em 0}
blockquote{margin:.3em 0;padding-left:.8em;border-left:3px solid #ccc;color:#555}
.badge{display:inline-block;padding:0 .5em;border-radius:4px;color:#fff;font-size:.9em}
.pass{background:#2e7d32}.fail{background:#c62828}.human{background:#ef6c00}.postmerge{background:#1565c0}.seen{background:#546e7a}
.missing{color:#c62828}summary{cursor:pointer}
"""


def _image(alt: str, path: str, base: Path) -> str:
    file = base / path
    mime = mimetypes.guess_type(path)[0] or ""
    if not mime.startswith("image/") or not file.is_file():  # only pictures: never inline other local files
        return f'<span class="missing">[缺圖：{html.escape(path)}]</span>'
    data = base64.b64encode(file.read_bytes()).decode("ascii")
    return f'<img alt="{html.escape(alt)}" src="data:{mime};base64,{data}">'


def _inline(text: str, base: Path) -> str:
    def plain(part: str) -> str:
        return BOLD_RE.sub(r"<strong>\1</strong>", CODE_RE.sub(r"<code>\1</code>", html.escape(part)))

    out, position = [], 0
    for found in IMAGE_RE.finditer(text):
        out.append(plain(text[position:found.start()]))
        out.append(_image(found.group(1), found.group(2), base))
        position = found.end()
    out.append(plain(text[position:]))
    return "".join(out)


def _pre(lines: list[str]) -> str:
    body = "<pre>" + html.escape("\n".join(lines)) + "</pre>"
    if len(lines) <= FOLD_LINES:
        return body
    return f"<details><summary>輸出 {len(lines)} 行（點開看）</summary>{body}</details>"


def _table(rows: list[list[str]], base: Path) -> str:
    head = "".join(f"<th>{_inline(cell, base)}</th>" for cell in rows[0])
    body = "".join(
        "<tr>" + "".join(f"<td>{_inline(cell, base)}</td>" for cell in row) + "</tr>" for row in rows[1:]
    )
    return f"<table><tr>{head}</tr>{body}</table>"


def markdown(text: str, base: Path) -> str:
    """The small Markdown subset these files use: headings, lists, tables, code blocks, pictures."""
    out: list[str] = []
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        fence = FENCE_OPEN_RE.match(line)
        if fence:
            block, index = [], index + 1
            while index < len(lines) and lines[index].strip() != fence.group(1):
                block.append(lines[index])
                index += 1
            out.append(_pre(block))
        elif line.lstrip().startswith("|"):
            start = index
            while index + 1 < len(lines) and lines[index + 1].lstrip().startswith("|"):
                index += 1
            out.append(_table(table_rows("\n".join(lines[start:index + 1])), base))
        elif re.match(r"^#{1,6}\s", line):
            level = min(6, len(line) - len(line.lstrip("#")) + 2)  # page h1/h2 are taken
            out.append(f"<h{level}>{_inline(line.lstrip('#').strip(), base)}</h{level}>")
        elif re.match(r"^\s*[-*+]\s", line):
            out.append(f"<ul><li>{_inline(line.strip()[1:].strip(), base)}</li></ul>")
        elif line.strip():
            out.append(f"<p>{_inline(line.strip(), base)}</p>")
        index += 1
    return "\n".join(out).replace("</ul>\n<ul>", "\n")


def _decisions(spec: Path) -> list[dict[str, str]]:
    path = spec / "decisions.md"
    rows = table_rows(read_text(path)) if path.exists() else []
    if not rows:
        return []
    header = rows[0]
    return [dict(zip(header, cells)) for cells in rows[1:] if len(cells) == len(header)]


def _category(row: dict[str, str]) -> str:
    return row.get("類別", "").strip("`").lower()


def _rows_table(header: list[str], rows: list[list[str]], base: Path) -> str:
    if not rows:
        return "<p>無</p>"
    return _table([header, *rows], base)


def _proof_section(spec: Path, conditions: list[str], entries: dict[str, tuple[str, str]]) -> tuple[str, dict[str, int]]:
    """One card per condition, headed by its FR/NFR number, and the counts for the one-line total."""
    cards, counts = [], {"過": 0, "不過": 0, "待人工驗收": 0, POST_MERGE_MARK: 0, "有證據": 0}
    for condition in conditions:
        number = condition_id(condition) or "沒有編號"
        body = entries[number][1] if number in entries else None
        problems = proof_problems(number, condition, body, spec)
        if problems:
            verdict, css = "不過", "fail"
        elif proof_item(body, "待人工驗收") is not None:
            verdict, css = "待人工驗收", "human"
        elif proof_item(body, POST_MERGE_MARK) is not None:
            verdict, css = POST_MERGE_MARK, "postmerge"
        elif condition_command(condition) is not None:
            verdict, css = "過", "pass"
        else:
            verdict, css = "有證據", "seen"  # pass or fail of a 情境 is the Spec reviewer's call
        counts[verdict] += 1
        detail = "".join(f'<p class="missing">{html.escape(problem)}</p>' for problem in problems)
        if body and body.strip():
            detail += markdown(body, spec)
        else:
            detail += "<p>沒有證據</p>"
        cards.append(
            f'<article><h3>{html.escape(number)} <span class="badge {css}">{verdict}</span></h3>'
            f"<blockquote>{_inline(condition.strip().lstrip('-*+ '), spec)}</blockquote>{detail}</article>"
        )
    return "\n".join(cards), counts


def review_level(text: str) -> str | None:
    """The 審查等級 line of review.md without the label and outer spaces; None when it is missing or empty."""
    found = REVIEW_LEVEL_RE.search(text)
    level = found.group(1).strip() if found else ""
    return level or None


def _risk_section(spec: Path) -> str:
    """ 風險: which review level ran, findings per severity, and every nit (nits never send work back)."""
    path = spec / REVIEW_FILE
    if not path.exists():
        return f"<p>沒有審查紀錄（{REVIEW_FILE}）</p>"
    text = read_text(path)
    level = review_level(text)
    findings, problems = review_findings(text)
    counts = "、".join(f"{name} {sum(f['等級'] == name for f in findings)}" for name in SEVERITIES)
    out = [f"<p>審查等級：{html.escape(level) if level else '未記錄'}｜發現：{counts}</p>"]
    out += [f'<p class="missing">{html.escape(problem)}</p>' for problem in problems]
    nits = [[f["位置"], f["說明"], f["崗位"], f["處理"] if HANDLED_RE.match(f["處理"]) else "未修"]
            for f in findings if f["等級"] == "nit"]
    if nits:
        out.append("<h3>nit（只列出，不退回）</h3>" + _table([["位置", "說明", "崗位", "處理"], *nits], spec))
    todos = [[f["位置"], f["說明"], f["崗位"], f["處理"]]
             for f in findings if f["等級"] == "important" and TODO_RE.match(f["處理"])]
    if todos:
        out.append("<h3>已知限制（收斂輪後轉待辦的 important）</h3>"
                   + _table([["位置", "說明", "崗位", "處理"], *todos], spec))
    return "\n".join(out)


def _revert_section(merge_commit: str | None) -> str:
    if merge_commit is None:
        return "<p>尚未合併</p>"
    return f"<pre>git revert -m 1 {html.escape(merge_commit)}</pre>"


def build_report(spec_dir: Path | str, merge_commit: str | None = None) -> str:
    spec = Path(spec_dir)
    spec_text = read_text(spec / "spec.md") if (spec / "spec.md").exists() else ""
    title_match = re.search(r"^#\s+(.+)$", spec_text, re.M)
    title = title_match.group(1).strip() if title_match else spec.name
    conditions = spec_conditions(spec) if spec_text else []
    proof_path = spec / PROOF_FILE
    _, entries = parse_proof(read_text(proof_path)) if proof_path.exists() else ("", {})
    decisions = _decisions(spec)

    overview_path = spec / OVERVIEW_FILE
    if overview_path.exists():
        overview = markdown(read_text(overview_path), spec)
    else:
        overview = '<p class="missing">總覽未提供</p>'

    ask_rows = [[_category(r), r.get("問題", ""), r.get("選擇", ""), r.get("為什麼", "")] for r in decisions if _category(r) in ASK]
    for condition in conditions:
        number = condition_id(condition)
        reason = proof_item(entries[number][1], "待人工驗收") if number in entries else None
        if reason is not None:
            ask_rows.append(["待人工驗收", first_line(condition), "請你實測", reason])
    confirm_rows = [[r.get("問題", ""), r.get("選擇", ""), r.get("為什麼", ""), r.get("證據", "")] for r in decisions if _category(r) in CONFIRM]
    decided_header = ["類別", "問題", "選擇", "為什麼", "證據"]
    notify_rows, folded_rows = [], []
    for r in decisions:
        row = [_category(r), r.get("問題", ""), r.get("選擇", ""), r.get("為什麼", ""), r.get("證據", "")]
        if _category(r) in NOTIFY:
            notify_rows.append(row)
        elif _category(r) in FOLDED_DECIDED:
            folded_rows.append(row)
    decided = _rows_table(decided_header, notify_rows, spec) if notify_rows or not folded_rows else ""
    if folded_rows:
        decided += (
            f"<details><summary>其他自行決定（{len(folded_rows)} 條）</summary>"
            f"{_table([decided_header, *folded_rows], spec)}</details>"
        )
    proof_html, counts = _proof_section(spec, conditions, entries)
    total = "、".join(f"{name} {count}" for name, count in counts.items() if count)
    raw = "\n".join(
        f"<details><summary>{name}</summary><pre>{html.escape(read_text(spec / name))}</pre></details>"
        for name in RAW_FILES
        if (spec / name).exists()
    )

    sections = [
        ("overview", "總覽", overview),
        ("ask", "要你回答", _rows_table(["類型", "問題", "目前做法", "為什麼"], ask_rows, spec)),
        ("confirm", "待確認", _rows_table(["問題", "推定", "為什麼", "證據"], confirm_rows, spec)),
        ("proof", "怎麼測（證據 proof）", proof_html or "<p>規格沒有完成條件</p>"),
        ("risk", "風險", _risk_section(spec)),
        ("revert", "怎麼還原", _revert_section(merge_commit)),
        ("decided", "已自行決定", decided),
        ("raw", "原始紀錄", raw or "<p>無</p>"),
    ]
    body = "\n".join(f'<section id="{sid}"><h2>{name}</h2>\n{content}\n</section>' for sid, name, content in sections)
    return (
        '<!DOCTYPE html>\n<html lang="zh-Hant"><head><meta charset="utf-8">'
        f"<title>完成告知：{html.escape(title)}</title><style>{STYLE}</style></head><body>\n"
        f"<h1>完成告知：{html.escape(title)}</h1>\n"
        f"<p>規格資料夾 <code>{html.escape(spec.name)}</code>｜完成條件 {len(conditions)} 條：{total or '無'}</p>\n"
        f"{body}\n</body></html>\n"
    )


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    args = sys.argv[1:]
    parsed = parse_or_exit(args, values={"--out": "檔案路徑", "--merge-commit": "合併那筆 commit"}, max_positionals=1)
    if not args or parsed.help:
        print(__doc__.strip())
        return
    if not parsed.positionals:
        print("[FAIL] 要給規格資料夾（例：python tools/report.py specs/001-demo）")
        sys.exit(2)
    spec = Path(parsed.positionals[0])
    if not (spec / "spec.md").is_file():
        print(f"[FAIL] 找不到 {spec / 'spec.md'}，這不是規格資料夾")
        sys.exit(1)
    out = Path(given) if (given := parsed.value("--out")) is not None else spec / "report.html"
    merge_commit = parsed.value("--merge-commit")
    try:
        page = build_report(spec, merge_commit)
    except ValueError as exc:  # check_spec.read_text: a spec file that is not UTF-8
        print(f"[FAIL] {exc}")
        sys.exit(1)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(page, encoding="utf-8")
    print(f"[OK] 已寫入 {out}")


if __name__ == "__main__":
    main()
