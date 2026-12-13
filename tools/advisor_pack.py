"""Pack one question for the advisor role into Markdown the advisor can read on its own.

The advisor gets no conversation, only this file: question, file excerpts, `git diff`, known limits,
answer format. It calls no AI; it only packs. Standard library only.

Over --max-chars, only the excerpts are cut, at line ends: small excerpts stay whole, big ones share
what is left. Each cut excerpt says how much was kept, and a banner at the top says the pack was cut.
Question, limits and answer format are never cut; if they alone are over the limit, it is an error.

Usage:
 python tools/advisor_pack.py --question <問題> [--file 路徑[:起-迄]]... [--diff [REF]]
 [--limit <已知限制>]... [--format <回答格式>] [--max-chars N] [-o 輸出.md]
 --diff without REF means `git diff HEAD` (staged and unstaged changes).
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.git_cmd import run_git

DEFAULT_MAX_CHARS = 30000  # shortcut: counts characters, not tokens; switch to a token count if an engine needs it
DEFAULT_FORMAT = (
    "1. 建議：一句話。\n"
    "2. 理由：最多 5 點。\n"
    "3. 要先查證的地方：你不確定的事實或假設，逐條列。"
)
RANGE_RE = re.compile(r"^(.*):(\d+)-(\d+)$")
BACKTICKS_RE = re.compile(r"`+")
HEADING_RE = re.compile(r"^#{1,6}[ \t]+(\S[^\n]*)", re.M)
HTML_TITLE_RE = re.compile(r"<title[^>]*>\s*([^<]*\S)\s*</title>", re.I)

Excerpt = tuple[str, str, str]  # (title, text, fence language)


class PackError(Exception):
    pass


def read_excerpt(spec: str, cwd: Path) -> Excerpt:
    """`path` or `path:start-end` (1-based, inclusive) relative to cwd."""
    match = RANGE_RE.match(spec)
    if match:
        path_text = match.group(1)
    else:
        path_text = spec
    path = cwd / path_text
    if not path.is_file():
        raise PackError(f"找不到檔案：{path_text}")
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    title = f"`{path_text}`"
    if match:
        start = int(match.group(2))
        end = int(match.group(3))
        if start < 1 or end < start or start > len(lines):
            raise PackError(f"行號範圍不對：{spec}（從 1 算，檔案共 {len(lines)} 行）")
        lines = lines[start - 1:end]
        title += f" 第 {start}–{start + len(lines) - 1} 行"
    return title, "\n".join(lines), path.suffix.lstrip(".")


def article_title(spec: str, cwd: Path) -> str:
    """The title of the whole file an excerpt comes from: its first Markdown heading, an HTML
 <title>, or else its first non-empty line; 「（沒有標題）」 for an empty file."""
    match = RANGE_RE.match(spec)
    text = (cwd / (match.group(1) if match else spec)).read_text(encoding="utf-8", errors="replace")
    found = HEADING_RE.search(text) or HTML_TITLE_RE.search(text) or re.search(r"\S[^\n]*", text)
    return found.group(found.lastindex or 0).strip()[:120] if found else "（沒有標題）"


def git_diff(ref: str, cwd: Path) -> Excerpt:
    result = run_git(cwd, "diff", ref)
    if result.returncode != 0:
        raise PackError(f"git diff {ref} 失敗：{result.stderr.strip()}")
    return f"`git diff {ref}`", result.stdout.rstrip("\n"), "diff"


def _fence(text: str) -> str:
    longest = max((len(run) for run in BACKTICKS_RE.findall(text)), default=0)
    return "`" * max(3, longest + 1)


def _render(question: str, sections: list[tuple[str, str, str, str]], limits: list[str],
            answer_format: str, banner: str) -> str:
    parts = ["# 顧問諮詢包", "", "> 你是顧問：只給建議、不改檔。你拿不到原對話，背景只有這一份。"]
    if banner:
        parts.append("> " + banner)
    parts += ["", "## 問題", "", question.strip(), "", "## 已知限制", ""]
    if limits:
        parts += [f"- {item}" for item in limits]
    else:
        parts.append("（無）")
    parts += ["", "## 相關摘錄", ""]
    if not sections:
        parts += ["（無）", ""]
    for title, body, lang, note in sections:
        fence = _fence(body)
        parts += [f"### {title}", "", fence + lang, body, fence]
        if note:
            parts += ["", f"> {note}"]
        parts.append("")
    parts += ["## 回答格式", "", answer_format.strip(), ""]
    return "\n".join(parts)


def _fit(excerpts: list[Excerpt], budget: int) -> tuple[list[tuple[str, str, str, str]], int]:
    """Share `budget` characters: smallest excerpts first take what they need, the rest split evenly."""
    sizes = [len(text) for _, text, _ in excerpts]
    shares = [0] * len(excerpts)
    left = budget
    order = sorted(range(len(excerpts)), key=lambda index: sizes[index])
    for position, index in enumerate(order):
        shares[index] = min(sizes[index], left // (len(order) - position))
        left -= shares[index]
    sections = []
    cut = 0
    for (title, text, lang), share in zip(excerpts, shares):
        lines = text.split("\n")
        kept: list[str] = []
        used = 0
        for line in lines:
            extra = len(line)
            if kept:
                extra += 1
            if used + extra > share:
                break
            kept.append(line)
            used += extra
        note = ""
        if len(kept) < len(lines):
            cut += 1
            note = f"已截短：原 {len(lines)} 行，只留前 {len(kept)} 行；後面沒附上，當成未知。"
        sections.append((title, "\n".join(kept), lang, note))
    return sections, cut


def pack(question: str, excerpts: list[Excerpt], limits: list[str], answer_format: str = DEFAULT_FORMAT,
         max_chars: int = DEFAULT_MAX_CHARS) -> tuple[str, int]:
    """Return (markdown, number of cut excerpts); the markdown is at most `max_chars` characters."""
    whole = [(title, text, lang, "") for title, text, lang in excerpts]
    doc = _render(question, whole, limits, answer_format, "")
    if len(doc) <= max_chars:
        return doc, 0
    empty = [(title, "", lang, "") for title, _, lang in excerpts]
    budget = max_chars - len(_render(question, empty, limits, answer_format, ""))
    while budget >= 0:  # notes and the banner cost a little; shrink the budget by the overshoot and retry
        sections, cut = _fit(excerpts, budget)
        banner = f"⚠ 本包超過 {max_chars} 字上限，{cut} 段摘錄已截短，各段結尾有說明。"
        doc = _render(question, sections, limits, answer_format, banner)
        if len(doc) <= max_chars:
            return doc, cut
        budget -= len(doc) - max_chars
    raise PackError(f"問題、已知限制、回答格式加上各段標題就超過 {max_chars} 字上限，請縮短或提高 --max-chars")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="把一個問題打包給顧問；不呼叫 AI")
    parser.add_argument("--question", required=True, help="要顧問回答的問題")
    parser.add_argument("--file", action="append", default=[], metavar="路徑[:起-迄]", help="相關檔案摘錄，可重複")
    parser.add_argument("--diff", nargs="?", const="HEAD", metavar="REF", help="附上 git diff REF（預設 HEAD）")
    parser.add_argument("--limit", action="append", default=[], help="已知限制，可重複")
    parser.add_argument("--format", dest="answer_format", default=DEFAULT_FORMAT, help="要顧問照什麼格式回答")
    parser.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS, help="整份字數上限")
    parser.add_argument("-o", "--output", help="輸出檔；不給就印到畫面")
    args = parser.parse_args(argv)
    if args.max_chars < 1:
        parser.error("--max-chars 要大於 0")
    cwd = Path.cwd()
    try:
        excerpts = [read_excerpt(spec, cwd) for spec in args.file]
        for spec in args.file:  # check each is the article you meant before sending the pack
            print(f"標題｜{spec}：{article_title(spec, cwd)}", file=sys.stderr)
        if args.diff:
            excerpts.append(git_diff(args.diff, cwd))
        doc, cut = pack(args.question, excerpts, args.limit, args.answer_format, args.max_chars)
    except PackError as error:
        print(f"[FAIL] {error}", file=sys.stderr)
        return 2
    if args.output:
        Path(args.output).write_text(doc, encoding="utf-8")
    else:
        sys.stdout.write(doc)
    print(f"已打包 {len(doc)} 字（上限 {args.max_chars}），截短 {cut} 段", file=sys.stderr)
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    sys.exit(main())
