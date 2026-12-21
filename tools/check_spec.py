"""Config-driven mechanical spec checker.

Reads `.yunstack/workflow.yaml` (or `--preset`) and runs the checks on a lite spec:
`--stage pre` before work starts (items 1, 2, 3, 6, and the numbers: every condition is
FR-NNN or NFR-NNN, every constraint CON-NNN with MUST and 因為, no number twice), `--stage post` before delivery (all
six, plus: every condition has evidence in proof.md, every important finding in review.md
was fixed or closed with a reason (or, after a convergence round, turned into a todo unless it is one that always
stops), every round with a fixed important has its root-cause scan, and the feature branch carries no workflow
documents). `--collect` runs every `指令：` condition from the project root
and writes its proof.md entry, keeping the entries written by hand.

Usage:
 python tools/check_spec.py specs/001-demo [--stage pre|post]
 python tools/check_spec.py specs/001-demo --collect [--restamp <編號>,<編號>]   (情境 evidence redone on this code)
 python tools/check_spec.py specs/001-demo --preset prototype
 python tools/check_spec.py specs/001-demo --stage post --project ../my-app   (spec folder relative to that project)
 python tools/check_spec.py specs/014-demo --stage post --base feat/013-demo   (stacked branches: compare with the lower branch)
 python tools/check_spec.py --selftest
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hooks.blackbox_guard import _glob_match
from hooks.safety_guard import load_mode
from tools.change_scope import repo_path, sensitive_paths
from tools.cli_args import parse_or_exit
from tools.git_cmd import (
    fast_git_head, fast_ref_sha, git_missing, has_dot_git, run_git, state_path, untracked_outside_workspaces,
)
from tools.run_checks import TAIL_LINES, _argv, last_full_green, verification_tree_id, working_tree_id, working_tree_ids
from tools.workflow_config import load_preset, load_valid_config, safety_rules

LEGACY_CATEGORIES = set("ABCDEFGHI")
ACTION_CATEGORIES = {"auto", "assume", "experiment", "ask"}
# lite only takes the categories: its table needs the 「為什麼」 column anyway, so an
# old table cannot pass, and the old `ask` does not say whether everything stops (ask-now).
LITE_CATEGORIES = ("auto", "notify", "assume", "experiment", "ask-later", "ask-now")
LITE_DECISION_COLUMNS = ("問題", "選擇", "類別", "為什麼")  # 「證據」 is optional
LITE_SECTIONS = ("目標", "完成條件", "限制")
STAGES = ("pre", "post")
HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)\s*$")
METHOD_RE = re.compile(r"(?<!`)(指令|情境)[：:]\s*\S")  # \s* may cross into the next line; `指令：` names the label
SCENARIO_RE = re.compile(r"(?<!`)情境[：:]\s*\S")  # `情境：` in backticks names the label
PLACEHOLDER_RE = re.compile(r"(?<![A-Za-z])(TODO|TBD)(?![A-Za-z])")  # no \b: 中文 counts as \w
LIST_MARK_RE = re.compile(r"^(?:[-*+]\s*|\d+[.)]\s+)")
CONDITION_ID_RE = re.compile(r"((?:FR|NFR)-\d{3})[：:]\s*")  # , matched after the list mark
CONSTRAINT_ID_RE = re.compile(r"(CON-\d{3})[：:]\s*")
ANY_ID_RE = re.compile(r"(?<![A-Za-z])((?:FR|NFR|CON)-\d{3})(?!\d)")
CONDITION_FORMAT = (
    "（規格格式：「FR-001：在［觸發條件］時做［動作］，產生［結果］。指令：…」"
    "或「NFR-001：在［情境］下，［結果］須達到［量化目標值］。情境：…」）"
)
CONSTRAINT_FORMAT = "（規格格式：「CON-001：系統 MUST／MUST NOT［內容］，因為［原因］」）"
PROOF_FILE = "proof.md"
STAMP = "程式版本"  # code version (tree of non-evidence files) the evidence was made on
POST_MERGE_MARK = "合併後驗證"  # 情境 verified on main by main session after merge (not user)
SKIPPED_TEST_RE = re.compile(r"\bskipped\s*=\s*[1-9]\d*|\b[1-9]\d*\s+skipped\b", re.I)
CODE_SUFFIXES = frozenset({
    ".py", ".ps1", ".sh", ".js", ".ts", ".jsx", ".tsx", ".cs", ".go", ".rs", ".java", ".c", ".cpp", ".h", ".rb", ".php",
})
NA_REASON_RE = re.compile(r"不適用[：:]\s*\S")
PROOF_ENTRY_RE = re.compile(r"^(##[ \t]+((?:FR|NFR)-\d{3})(?!\d).*)$", re.M)  # "## " or "## 匯出畫面"
FENCE_RE = re.compile(r"^(`{3,}|~{3,})[^\n]*\n.*?^\1[ \t]*$", re.S | re.M)
COMMAND_RE = re.compile(r"(?<!`)指令[：:]\s*(?:`([^`]+)`|(\S[^\n]*))")
IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)\)")
REVIEW_FILE = "review.md"
REVIEW_COLUMNS = ("輪次", "崗位", "等級", "類別", "位置", "說明", "處理")
SEVERITIES = ("important", "nit", "pre-existing")
# the fixed category list of review.md, also listed in skills/review/SKILL.md, so retro can count
# one category across specs (context_hygiene.promote_min_repeats).
REVIEW_CATEGORIES = ("正確性", "邊界條件", "異常處理", "根因", "舊鍵相容", "參數驗證", "測試", "測試改弱",
                     "安全", "效能", "違反規則", "規格不過", "規格寫了做法", "證據")
MAX_CONDITIONS = 15  # more conditions than this suggests splitting the spec
# a command that runs the whole suite; one narrowed with -k is not the whole suite
WHOLE_SUITE_RE = re.compile(r"unittest\s+discover|parallel_unittest\.py\s+tests/?(?:\s|$)")
NARROWED_RE = re.compile(r"\s-k\s")
GREP_RE = re.compile(r"^(?:git\s+)?grep\b")  # exits 1 when it finds nothing
NO_OUTPUT_WORDS = ("沒有輸出", "無輸出")
Q_NUMBER_RE = re.compile(r"(?<![A-Za-z0-9])Q\d+(?!\d)")
PROGRAM_RE = re.compile(r"(?:tools|hooks)/([^/]+)\.py")
LOCATION_RE = re.compile(r"\S.*:\d+(-\d+)?")  # 檔案:行號, or a line range 檔案:12-20
LOCATION_SPLIT_RE = re.compile(r"[、，,;；]\s*|\s+")  # several places in one 位置 cell
LINE_SUFFIX_RE = re.compile(r"(?::\d+(?:-\d+)?)+$")  # :10, :10:5, :12-20
HANDLED_RE = re.compile(r"已修\s+\S|關掉[：:]\s*\S")
TODO_RE = re.compile(r"轉待辦[：:]\s*\S")  # a third way to handle an important, after a convergence round only
BROUGHT_IN = "修正帶出："  # a finding the previous round's fix brought in opens its note with this
ROUND_RE = re.compile(r"^##[ \t]*第[ \t]*(\d+)[ \t]*輪(.*)$", re.M)
# A fix round's note starts with 修正輪 (「lite（修正輪）」「lite（修正輪第 1 次，…）」); a full review's note may
# mention the word later (「lite（第 3 輪修正輪後 amend，完整審查）」). A convergence round is the same with 收斂輪.
FIX_LEVEL_RE = re.compile(r"審查等級[：:]\s*(?:[^（(\s]+\s*)?[（(]\s*修正輪")  # no two \s* side by side (S8786)
CONVERGE_LEVEL_RE = re.compile(r"審查等級[：:]\s*(?:[^（(\s]+\s*)?[（(]\s*收斂輪")
SCAN_HEADING_RE = re.compile(r"^###[ \t]*根因掃描（第[ \t]*(\d+)[ \t]*輪）[ \t]*$", re.M)
UNHANDLED_PREFIX = f"{REVIEW_FILE} important 發現沒處理"
TODO_REFUSED_PREFIX = f"{REVIEW_FILE} important 發現不能轉待辦"
# the source is the last full-width bracket of an item's first line; other text is not a source.
SOURCE_WORD_RE = re.compile(r"使用者(?:事後)?(?:定|同意)|拷問第|原型第|Claude\s*加|憲法|Q\d+")
CLAUDE_ADDED_RE = re.compile(r"Claude\s*加")
USER_AGREED_RE = re.compile(r"使用者(?:事後)?同意\s*\d{4}-\d{1,2}-\d{1,2}")
CODE_SPAN_RE = re.compile(r"`[^`\n]*`")
# a commit an evidence file cites, in either case; plain digits count only when git knows them (they are
# usually numbers). A piece of a UUID (550e8400-e29b-...) is not one.
COMMIT_TOKEN_RE = re.compile(r"(?<![0-9A-Za-z-])[0-9a-fA-F]{7,40}(?![0-9A-Za-z-])")
FILE_TOKEN_RE = re.compile(r"[A-Za-z0-9_./-]+")  # ASCII only, so 中文 around a file name is not part of it
FILE_EXTENSION_RE = re.compile(r"[A-Za-z][A-Za-z0-9]{0,7}")
SETUP_WORD = "前置"  # the condition says how the file is made or put in place (「前置：…」)
# a 情境 a blackbox tester can only check by looking at a screen.
SCREEN_WORDS = ("畫面", "截圖", "按鈕", "按「", "點「", "點選", "點擊", "頁面", "網頁", "瀏覽器", "視窗", "面板")
SCREEN_LEVELS = ("L0", "L1")  # below L2 (L2 adds the headless-browser screenshots)
SOURCE_FORMAT = "（例：（使用者定）（拷問第 3 題）（原型第 2 輪使用者定）（Q1）（Claude 加，使用者同意 2026-12-12））"


def file_mentions(text: str) -> list[str]:
    """the file names a 情境 mentions: an extension starting with a letter (not 0.3 or v2.1), folders that are
 not empty (not /abs or a//b). The name may hold dots (accounts.local.yaml); a dot that ends a sentence is not in it.
 Checked in code rather than one regular expression, which backtracks on long dotted text (SonarCloud S8786)."""
    names = []
    for token in FILE_TOKEN_RE.findall(text):
        name = token.rstrip(".")
        *folders, last = name.split("/")
        _, dot, extension = last.rpartition(".")
        if dot and all(folders) and FILE_EXTENSION_RE.fullmatch(extension):
            names.append(name)
    return names


class UnreadableFile(ValueError):
    """A spec file that is not UTF-8 text, or not a readable file: reported as a problem, not a Traceback."""


def read_text(path: Path) -> str:
    """The one way this module reads a spec file (spec.md, proof.md, review.md, decisions.md, tdd-red.md)."""
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise UnreadableFile(f"{path} 不是 UTF-8 文字檔（第 {exc.start} 個位元組）：存成 UTF-8 再跑") from None
    except OSError as exc:
        raise UnreadableFile(f"{path} 讀不了（{exc.strerror or exc}）：要是一般文字檔") from None


def _normalize_category(raw: str) -> str:
    cleaned = raw.strip()
    lowered = cleaned.lower()
    if lowered in ACTION_CATEGORIES:
        return lowered
    if cleaned and cleaned[0] in LEGACY_CATEGORIES:
        return cleaned[0]
    return ""


def parse_decision_rows(decisions_path: Path) -> tuple[list[dict[str, str]], list[str]]:
    problems: list[str] = []
    parsed_rows: list[dict[str, str]] = []
    lines = [
        line
        for line in read_text(decisions_path).splitlines()
        if line.strip().startswith("|")
    ]
    if not lines or "類別" not in lines[0]:
        problems.append("decisions.md 表頭沒有「類別」欄")
        return parsed_rows, problems

    for line in lines[2:]:
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != 6:
            problems.append("decisions.md 這列不是 6 欄：" + line.strip())
            continue
        category = _normalize_category(cells[5])
        if not category:
            problems.append(
                "decisions.md 類別必須是 A–I 或 auto/assume/experiment/ask：" + line.strip()
            )
            category = cells[5].lower()  # kept so retro_filter counts it and shows it first
        parsed_rows.append(
            {
                "id": cells[0],
                "question": cells[1],
                "choice": cells[2],
                "reason": cells[3],
                "stage": cells[4],
                "category": category,
            }
        )
    return parsed_rows, problems


def _sections(text: str) -> dict[str, list[str]]:
    """Lines under each Markdown heading, keyed by the heading text."""
    sections: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in text.splitlines():
        heading = HEADING_RE.match(line)
        if heading:
            current = sections.setdefault(heading.group(1), [])
        elif current is not None:
            current.append(line)
    return sections


def _conditions(lines: list[str]) -> list[str]:
    """One condition per top-level line; indented lines continue the one above."""
    conditions: list[str] = []
    for line in lines:
        if not line.strip():
            continue
        if line[0] in " \t" and conditions:
            conditions[-1] += "\n" + line
        else:
            conditions.append(line)
    return conditions


def table_rows(text: str) -> list[list[str]]:
    """Cells of every Markdown table row, header first, separator rows left out."""
    return [
        [cell.strip() for cell in line.strip().strip("|").split("|")]
        for line in text.splitlines()
        if line.strip().startswith("|") and not set(line.strip()) <= set("|-: ")
    ]


def _check_lite_decisions(decisions_path: Path) -> list[str]:
    """ item 4 with the columns; a file without a table counts as not written."""
    rows = table_rows(read_text(decisions_path))
    if not rows:
        return []
    header = rows[0]
    missing = [name for name in LITE_DECISION_COLUMNS if name not in header]
    if missing:
        return ["decisions.md 表頭缺欄：" + "、".join(missing) + "（必填：問題、選擇、類別、為什麼；證據選填）"]
    problems: list[str] = []
    for cells in rows[1:]:
        line = "| " + " | ".join(cells) + " |"
        if len(cells) != len(header):
            problems.append("decisions.md 這列欄數和表頭不同：" + line)
            continue
        row = dict(zip(header, cells))
        empty = [name for name in LITE_DECISION_COLUMNS if not row[name]]
        if empty:
            problems.append("decisions.md 這列「" + "、".join(empty) + "」是空的：" + line)
        elif row["類別"].strip("`").lower() not in LITE_CATEGORIES:
            problems.append("decisions.md 類別必須是 " + "/".join(LITE_CATEGORIES) + "：" + line)
    return problems


def spec_conditions(spec_path: Path) -> list[str]:
    """The 完成條件 of spec.md, one per condition, in order."""
    text = read_text(spec_path / "spec.md")
    return _conditions(_sections(text).get("完成條件", []))


def first_line(condition: str) -> str:
    return LIST_MARK_RE.sub("", condition.strip().splitlines()[0]).strip()


def condition_id(condition: str) -> str | None:
    """FR-NNN or NFR-NNN at the start of a condition, else None."""
    found = CONDITION_ID_RE.match(first_line(condition))
    return found.group(1) if found else None


def _numbering_problems(conditions: list[str], constraints: list[str]) -> list[str]:
    """every condition FR/NFR-numbered, every constraint CON-numbered with MUST and 因為, no number twice."""
    problems: list[str] = []
    seen: list[str] = []
    for condition in conditions:
        number = condition_id(condition)
        if number is None:
            problems.append("完成條件沒有 FR／NFR 編號" + CONDITION_FORMAT + "：" + first_line(condition))
        else:
            seen.append(number)
    for constraint in constraints:
        line = first_line(constraint)
        found = CONSTRAINT_ID_RE.match(line)
        if found is None:
            problems.append("限制沒有 CON 編號" + CONSTRAINT_FORMAT + "：" + line)
            continue
        seen.append(found.group(1))
        if "MUST" not in constraint:
            problems.append("限制沒寫 MUST 或 MUST NOT" + CONSTRAINT_FORMAT + "：" + line)
        elif "因為" not in constraint:
            problems.append("限制沒寫「因為」" + CONSTRAINT_FORMAT + "：" + line)
    for number in sorted({n for n in seen if seen.count(n) > 1}):
        problems.append(f"spec.md 編號重複：{number}（同一份規格每個編號只用一次）")
    return problems


def item_number(item: str) -> str | None:
    """FR/NFR/CON number at the start of a condition or constraint, else None."""
    found = CONDITION_ID_RE.match(first_line(item)) or CONSTRAINT_ID_RE.match(first_line(item))
    return found.group(1) if found else None


def source_bracket(item: str) -> str | None:
    """the text of the last full-width bracket on the item's first line (a 。 may follow), nested full-width
 pairs included, paired back from the line end; None when the line does not end that way or the 「）」 is unmatched.
 Half-width brackets are plain text; a code span counts as text, so brackets inside it are not brackets."""
    line = CODE_SPAN_RE.sub("`", first_line(item)).rstrip().removesuffix("。")
    if not line.endswith("）"):
        return None
    depth = 0
    for index in range(len(line) - 1, -1, -1):
        if line[index] == "）":
            depth += 1
        elif line[index] == "（":
            depth -= 1
            if depth == 0:
                return line[index + 1:-1]
    return None


def _source_problems(items: list[str]) -> list[str]:
    """every numbered item has a source bracket; one marked 「Claude 加」 carries 「使用者同意 <日期>」.
 Unnumbered items are left out: already reports them."""
    missing, unasked = [], []
    for item in items:
        number = item_number(item)
        if number is None:
            continue
        source = source_bracket(item)
        if source is None or not SOURCE_WORD_RE.search(source):
            missing.append(number)
        elif CLAUDE_ADDED_RE.search(source) and not USER_AGREED_RE.search(source):
            unasked.append(number)
    problems = []
    if missing:
        problems.append("這些條目第一行最後一個全形括號沒寫來源" + SOURCE_FORMAT + "：" + "、".join(missing))
    if unasked:
        problems.append(
            "這些條目標「Claude 加」但還沒寫「使用者同意 <日期>」（主 session 派實作前用選項框問使用者，"
            "同意的改標「Claude 加，使用者同意 <日期>」，不同意的刪掉）：" + "、".join(unasked)
        )
    return problems


def _state_spec_status(root: Path, spec_id: str) -> str | None:
    """Status of `spec_id` in .yunstack/state.json (main repo's in a worktree), or None when absent/unreadable."""
    path = state_path(root)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    specs = data.get("specs") if isinstance(data, dict) else None
    if not isinstance(specs, list):
        return None
    for item in specs:
        if isinstance(item, dict) and item.get("id") == spec_id:
            status = item.get("status")
            return status if isinstance(status, str) else ""
    return None


def _merged(spec_path: Path, root: Path, base: str, commit: str | None = None) -> bool:
    """the commit is already in the base branch (git.main_branch). spec.md being on the base branch says
 nothing: spec_writer commits it there before the feature branch starts (fix3).
 commit None: the spec folder is clean, completed (state.json status done, or has delivered proof.md when unlisted),
 and the last commit on HEAD that touched it is already on `base`. No git, no base, no commit = not merged."""
    if not has_dot_git(root):
        return False
    if commit is None:
        try:
            own = spec_path.resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            return False
        dirty = _git(root, "status", "--porcelain", "-uall", "--", f"./{own}")
        if dirty.returncode != 0 or dirty.stdout.strip():
            return False
        status = _state_spec_status(root, spec_path.name)
        if status is not None:
            if status != "done":
                return False
        elif not (spec_path / PROOF_FILE).is_file():
            return False
        # "./": relative to the project folder, which may be a subfolder of the git repository
        last = _git(root, "log", "-1", "--format=%H", "HEAD", "--", f"./{own}")
        commit = last.stdout.strip() if last.returncode == 0 else ""
        if not commit:
            return False
    return _git(root, "merge-base", "--is-ancestor", commit, base).returncode == 0


def condition_command(condition: str) -> str | None:
    """The command of a `指令：` condition (inside backticks when there are any), else None."""
    found = COMMAND_RE.search(condition)
    if not found:
        return None
    return (found.group(1) or found.group(2)).strip()


def parse_proof(text: str) -> tuple[str, dict[str, tuple[str, str]]]:
    """Split proof.md into the text before the first entry and {FR/NFR number: (heading line, body)}."""
    parts = PROOF_ENTRY_RE.split(text)  # [before, heading, number, body, heading, number, body,...]
    entries = {parts[i + 1]: (parts[i], parts[i + 2]) for i in range(1, len(parts), 3)}
    return parts[0], entries


def proof_item(body: str, name: str) -> str | None:
    """Value of the list item `- name：value` outside output blocks ("" when it has none); None when absent."""
    found = re.search(rf"^[ \t]*-[ \t]*{name}[ \t]*(?:[：:][ \t]*(.*))?$", FENCE_RE.sub("", body), re.M)
    if found is None:
        return None
    return (found.group(1) or "").strip()


def _proof_output_text(body: str) -> str:
    """Concatenate fenced output blocks inside one proof.md entry."""
    return "\n".join(match.group(0) for match in FENCE_RE.finditer(body))


def has_skipped_tests(text: str) -> bool:
    """True when test output reports one or more skipped tests (e.g. `OK (skipped=1)` or `1 skipped`)."""
    return bool(SKIPPED_TEST_RE.search(text))


def proof_problems(number: str, condition: str, body: str | None, spec_path: Path) -> list[str]:
    """Why one condition's evidence does not pass; empty when it passes or is left to a human."""
    label = f"完成條件 {number}（{CONDITION_ID_RE.sub('', first_line(condition), count=1)}）"
    if body is None or not body.strip():
        return [f"{label}沒有證據，也沒標「待人工驗收」"]
    problems: list[str] = []
    command = condition_command(condition)
    post_merge = proof_item(body, POST_MERGE_MARK)
    if command is not None:
        if proof_item(body, "待人工驗收") is not None or proof_item(body, "未驗證") is not None or post_merge is not None:
            problems.append(f"{label}是指令條件，不准標「待人工驗收」「{POST_MERGE_MARK}」或「未驗證」；跑不了就算不過")
        else:
            code = proof_item(body, "結束碼")
            if code is None or not re.fullmatch(r"-?\d+", code):
                problems.append(f"{label}的證據缺結束碼")
            elif int(code) != 0:
                problems.append(f"{label}結束碼 {code}，不過")
            elif has_skipped_tests(_proof_output_text(body)):
                problems.append(f"{label}的測試輸出含有跳過的測試（skipped），不可視為通過證據（須在未受限環境重跑確認）")
        recorded = (proof_item(body, "指令") or "").strip("`").strip()
        if recorded != command:
            problems.append(f"{label}證據的指令「{recorded}」和規格的「{command}」不同")
    elif post_merge == "":
        problems.append(f"{label}標了「{POST_MERGE_MARK}」但沒寫原因與主幹驗證步驟")
    for _, path in IMAGE_RE.findall(FENCE_RE.sub("", body)):
        if not (spec_path / path).is_file():
            problems.append(f"{label}的截圖不存在：{path}")
    return problems


def _proof_check(spec_path: Path, conditions: list[str]) -> list[str]:
    proof = spec_path / PROOF_FILE
    if not proof.exists():
        return ["缺 proof.md（每條完成條件要有證據或「待人工驗收」；指令條件可用 --collect 收）"]
    _, entries = parse_proof(read_text(proof))
    problems: list[str] = []
    for condition in conditions:
        number = condition_id(condition)
        if number is None:
            continue  # already reported as unnumbered: there is no heading to match it with
        entry = entries.get(number)
        problems.extend(proof_problems(number, condition, entry[1] if entry else None, spec_path))
    return problems


def review_findings(text: str) -> tuple[list[dict[str, str]], list[str]]:
    """Rows of the review.md table and why any of them is malformed."""
    rows = table_rows(text)
    if not rows or tuple(rows[0]) != REVIEW_COLUMNS:
        return [], [f"{REVIEW_FILE} 表頭必須是「" + "｜".join(REVIEW_COLUMNS) + "」"]
    findings, problems = [], []
    for cells in rows[1:]:
        if tuple(cells) == REVIEW_COLUMNS:
            continue  # a round written with its own table repeats the header: still one list of findings
        line = "| " + " | ".join(cells) + " |"
        if len(cells) != len(REVIEW_COLUMNS):
            problems.append(f"{REVIEW_FILE} 這列欄數和表頭不同：{line}")
            continue
        row = dict(zip(REVIEW_COLUMNS, cells))
        row["位置"] = row["位置"].strip("`")
        if row["等級"] not in SEVERITIES:
            problems.append(f"{REVIEW_FILE} 等級必須是 {'/'.join(SEVERITIES)}：{line}")
        if not LOCATION_RE.fullmatch(row["位置"]):
            problems.append(f"{REVIEW_FILE} 位置必須是「檔案:行號」：{line}")
        findings.append(row)
    return findings, problems


def review_round_kinds(text: str) -> dict[int, str]:
    """round number → 完整審查, 修正輪 or 收斂輪, read from each `## 第 N 輪` heading's next non-blank line."""
    kinds = {}
    for found in ROUND_RE.finditer(text):
        level_line = text[found.end():].lstrip().split("\n", 1)[0]
        kinds[int(found.group(1))] = (
            "修正輪" if FIX_LEVEL_RE.match(level_line) else "收斂輪" if CONVERGE_LEVEL_RE.match(level_line) else "完整審查")
    return kinds


def _scan_item(line: str) -> bool:
    """「- <呼叫處>：已修 <commit>」 or 「- <呼叫處>：不用修：<理由>」, nothing else."""
    if not line.startswith("- "):
        return False
    place, sep, rest = line[2:].partition("：")
    if not (sep and place.strip()):
        return False
    if rest.startswith("已修 "):
        return bool(rest[3:].strip())
    return rest.startswith("不用修：") and bool(rest[4:].strip())


def scanned_rounds(text: str) -> set[int]:
    """rounds whose `### 根因掃描（第 N 輪）` section holds at least one call site in the fixed form."""
    done = set()
    for found in SCAN_HEADING_RE.finditer(text):
        for line in text[found.end():].splitlines()[1:]:
            if line.startswith(("#", "|")):
                break
            if _scan_item(line.strip()):
                done.add(int(found.group(1)))
                break
    return done


def _round_number(row: dict[str, str]) -> int | None:
    value = row["輪次"].strip()
    return int(value) if value.isdigit() else None


def missing_scan_problems(text: str, findings: list[dict[str, str]]) -> list[str]:
    """a round with an important marked 「已修」, and every convergence round, needs its root-cause scan:
 every call site of the same check, fixed or why not."""
    scanned = scanned_rounds(text)
    problems = []
    for number in sorted({n for n, kind in review_round_kinds(text).items() if kind == "收斂輪"} - scanned):
        problems.append(f"{REVIEW_FILE} 第 {number} 輪是收斂輪，缺「### 根因掃描（第 {number} 輪）」（涵蓋整份改動，"
                        "一行一個呼叫處：「- <呼叫處>：已修 <commit>」或「- <呼叫處>：不用修：<理由>」）")
    for row in findings:
        number = _round_number(row)
        fixed = HANDLED_RE.match(row["處理"]) and row["處理"].startswith("已修")
        if row["等級"] == "important" and fixed and number not in scanned:
            problems.append(
                f"{REVIEW_FILE} 第 {row['輪次']} 輪缺根因掃描：這條 important 標了已修，該輪標題底下要有"
                f"「### 根因掃描（第 {row['輪次']} 輪）」，用到同一個判斷的每個呼叫處一行"
                f"（「- <呼叫處>：已修 <commit>」或「- <呼叫處>：不用修：<理由>」）：{row['崗位']} {row['位置']} {row['說明']}")
    return problems


def stop_reasons(row: dict[str, str], sensitive_globs: list[str]) -> list[str]:
    """why an important left after the convergence round must wait for the user rather than become a todo."""
    reasons = []
    if row["崗位"] == "reviewer_security":
        reasons.append("安全崗位 reviewer_security 報的")
    if row["類別"] == "安全":
        reasons.append("類別「安全」")
    hits = sensitive_paths(location_files(row["位置"]), {"sensitive_paths": sensitive_globs})
    if hits:
        reasons.append(f"位置在敏感檔 {'、'.join(hits)}（review.sensitive_paths）")
    return reasons


def location_files(location: str) -> list[str]:
    """every file a 位置 cell names: 檔案:行號 (or :行:欄, :12-20), one or several joined by 、，,; or spaces, with
 backticks anywhere, \\ or a leading ./ as written."""
    files = []
    for part in LOCATION_SPLIT_RE.split(location.replace("`", "")):
        if file := repo_path(LINE_SUFFIX_RE.sub("", part.strip())):
            files.append(file)
    return files


def _review_problems(spec_path: Path, numbers: set[str], sensitive_globs: list[str] | None = None) -> list[str]:
    """Every important finding is fixed (「已修 <commit>」) or closed with a reason (「關掉：理由」), or after a
 convergence round turned into a todo (「轉待辦：…」) unless one of stop_reasons holds; every round with a fixed
 important has its root-cause scan; and every FR/NFR/CON number a finding names is one spec.md has."""
    path = spec_path / REVIEW_FILE
    if not path.exists():
        return []
    text = read_text(path)
    findings, problems = review_findings(text)
    converged = "收斂輪" in review_round_kinds(text).values()
    problems += missing_scan_problems(text, findings)
    for row in findings:
        if row["類別"] not in REVIEW_CATEGORIES:
            problems.append(f"{REVIEW_FILE} 類別「{row['類別']}」不在 review Skill 的固定詞表（"
                            + "、".join(REVIEW_CATEGORIES) + f"）：第 {row['輪次']} 輪 {row['崗位']} {row['位置']}")
        for number in ANY_ID_RE.findall(row["說明"]):
            if number not in numbers:
                problems.append(f"{REVIEW_FILE} 提到的 {number} 不在 spec.md：第 {row['輪次']} 輪 {row['崗位']} {row['說明']}")
        if row["等級"] != "important" or HANDLED_RE.match(row["處理"]):
            continue
        where = f"第 {row['輪次']} 輪 {row['崗位']} {row['位置']} {row['說明']}"
        if not TODO_RE.match(row["處理"]):
            problems.append(f"{UNHANDLED_PREFIX}（「處理」要寫「已修 <commit>」或「關掉：理由」；收斂輪之後也可寫"
                            f"「轉待辦：<一句話>」）：{where}")
        elif not converged:
            problems.append(f"{TODO_REFUSED_PREFIX}：還沒有收斂輪（review.md 沒有「審查等級：<等級>（收斂輪）」），"
                            f"只能已修或關掉：{where}")
        elif reasons := stop_reasons(row, sensitive_globs or []):
            problems.append(f"{TODO_REFUSED_PREFIX}：{'、'.join(reasons)}，一定停下等使用者決定修或關掉：{where}")
    return problems


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    """A git command in the project; without git installed it fails like one outside a repository (code 127)."""
    return run_git(root, *args)


def _probe_git_head(root: Path, git_ctx: dict[str, Any] | None) -> None:
    """Populate `in_git`, `head_branch`, and `head_sha` in `git_ctx` with minimal git subprocesses."""
    if git_ctx is None or "in_git" in git_ctx:
        return
    if not has_dot_git(root) or shutil.which("git") is None:
        git_ctx["in_git"] = False
        git_ctx["head_branch"] = ""
        git_ctx["head_sha"] = None
        return
    fast = fast_git_head(root)
    if fast is not None:
        git_ctx["in_git"] = True
        git_ctx["head_branch"], git_ctx["head_sha"] = fast
        return
    res = _git(root, "rev-parse", "--is-inside-work-tree", "--abbrev-ref", "HEAD", "HEAD")
    lines = res.stdout.splitlines()
    if res.returncode == 0 and len(lines) == 3 and lines[0].strip() == "true":
        git_ctx["in_git"] = True
        git_ctx["head_branch"] = lines[1].strip()
        git_ctx["head_sha"] = lines[2].strip()
        return
    in_git = _git(root, "rev-parse", "--is-inside-work-tree").returncode == 0
    git_ctx["in_git"] = in_git
    if not in_git:
        git_ctx["head_branch"] = ""
        git_ctx["head_sha"] = None


def _inside_work_tree(root: Path, git_ctx: dict[str, Any] | None = None) -> bool:
    if git_ctx is not None:
        _probe_git_head(root, git_ctx)
        return bool(git_ctx["in_git"])
    return has_dot_git(root) and shutil.which("git") is not None and _git(root, "rev-parse", "--is-inside-work-tree").returncode == 0


def _head_branch(root: Path, git_ctx: dict[str, Any] | None = None) -> str:
    if git_ctx is not None:
        _probe_git_head(root, git_ctx)
        if "head_branch" in git_ctx:
            return str(git_ctx["head_branch"])
    branch = _git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if git_ctx is not None:
        git_ctx["head_branch"] = branch
    return branch


def _head_sha(root: Path, git_ctx: dict[str, Any] | None = None) -> str | None:
    if git_ctx is not None:
        _probe_git_head(root, git_ctx)
        if "head_sha" in git_ctx:
            return git_ctx["head_sha"]
    res = _git(root, "rev-parse", "--verify", "--quiet", "HEAD")
    sha = res.stdout.strip() if res.returncode == 0 else None
    if git_ctx is not None:
        git_ctx["head_sha"] = sha
    return sha


def _cached_merge_base(root: Path, base: str, git_ctx: dict[str, Any] | None = None) -> subprocess.CompletedProcess:
    key = ("merge_base", base)
    if git_ctx is not None and key in git_ctx:
        return git_ctx[key]
    head = _head_sha(root, git_ctx)
    if head and fast_ref_sha(root, base) == head:
        res = subprocess.CompletedProcess(["git", "merge-base", base, "HEAD"], 0, head + "\n", "")
    else:
        res = _git(root, "merge-base", base, "HEAD")
    if git_ctx is not None:
        git_ctx[key] = res
    return res


def _untracked_files(root: Path, git_ctx: dict[str, Any] | None = None) -> list[str]:
    if git_ctx is not None and "untracked" in git_ctx:
        return list(git_ctx["untracked"])
    files = untracked_outside_workspaces(_git(root, "ls-files", "--others", "--exclude-standard").stdout.splitlines())
    if git_ctx is not None:
        git_ctx["untracked"] = files
    return files


def _branch_changes(root: Path, base: str, git_ctx: dict[str, Any] | None = None) -> list[str] | str | None:
    """Paths the feature branch changed since it left `base` (committed or not, untracked included), relative to
 the project; None outside git or on the base branch itself; a message when the base is not found."""
    if not _inside_work_tree(root, git_ctx):
        return None
    if _head_branch(root, git_ctx) == base:
        return None  # working on the base branch itself: there is no feature branch
    merge_base = _cached_merge_base(root, base, git_ctx)
    if git_missing(merge_base):
        if git_ctx is not None:
            git_ctx["in_git"] = False
        return None
    if merge_base.returncode != 0:
        return f"找不到比對基準 {base}（--base，沒給時是 git.main_branch），查不了功能分支有沒有混進工作流文件"
    mb = merge_base.stdout.strip()
    diff_res = _git(root, "diff", "--no-renames", "--name-only", "--relative", mb)
    if git_missing(diff_res):
        if git_ctx is not None:
            git_ctx["in_git"] = False
        return None
    changed = diff_res.stdout.splitlines()
    if git_ctx is not None:
        git_ctx[("diff_files", mb)] = list(changed)
    return changed + _untracked_files(root, git_ctx)


def _workflow_doc_problems(spec_path: Path, root: Path, changes: list[str] | str | None, docs: list[str]) -> list[str]:
    """paths a feature branch changed (committed or not) that are workflow documents.

 `docs` is git.workflow_docs: files every spec shares and the main session owns; an entry ending in /
 is a whole folder. A feature branch that edits them conflicts with the other branches, and REVIEW.md edits
 would not count until merged. Another spec's folder belongs to its own branch, or to the main session.
 """
    if changes is None:
        return []
    if isinstance(changes, str):
        return [changes]
    own = spec_path.resolve().relative_to(root.resolve()).as_posix() + "/"
    mixed = sorted(
        {
            path
            for path in changes
            if any(path == doc or (doc.endswith("/") and path.startswith(doc)) for doc in docs)
            or (path.startswith("specs/") and not path.startswith(own))
        }
    )
    return [f"功能分支混進工作流文件（交給主 session 在主幹改）：{path}" for path in mixed]


def _protected_path_problems(root: Path, config: dict[str, Any], changes: list[str] | str | None) -> list[str]:
    """when a non-claude engine lacks pre-execution hooks, post-check still blocks feature
 branch edits to `safety_hooks.protected_paths` unless the rule is `off` in the current mode."""
    if not isinstance(changes, list):
        return []
    safety = config.get("safety_hooks") or {}
    mode, _ = load_mode(root)
    if safety_rules(safety)["protected_paths"][mode] == "off":
        return []
    entries = [
        str(entry).replace("\\", "/").removeprefix("./").strip("/")
        for entry in (safety.get("protected_paths") or [])
        if str(entry).strip()
    ]
    if not entries:
        return []

    def matches(path: str, entry: str) -> bool:
        if any(ch in entry for ch in "*?["):
            return fnmatch.fnmatchcase(path.lower(), entry.lower())
        return path == entry or path.startswith(entry + "/")

    hit = sorted({path for path in changes if any(matches(path, entry) for entry in entries)})
    return [
        f"功能分支改到受保護的路徑（safety_hooks.protected_paths，目前模式 {mode}；交件補救檢查）：{path}"
        for path in hit
    ]


def _missing_test_problems(root: Path, changes: list[str] | str | None) -> list[str]:
    """a tools/*.py or hooks/*.py the branch adds or changes has tests/test_<same name>.py."""
    if not isinstance(changes, list):
        return []
    missing = sorted({
        path for path in changes
        if (found := PROGRAM_RE.fullmatch(path)) and found.group(1) != "__init__" and (root / path).is_file()
        and not (root / "tests" / f"test_{found.group(1)}.py").is_file()
    })
    if not missing:
        return []
    return ["這些程式檔是這個分支新增或改的，沒有對應的測試檔 tests/test_<同名>.py：" + "、".join(missing)]


def _full_checks_problems(config: dict[str, Any], root: Path, git_ctx: dict[str, Any] | None = None) -> list[str]:
    """locally, these very files passed run_checks.py (every check, untimed).
 CI runs the checks itself, so it is not held; without git there is no tree to compare."""
    if os.environ.get("CI") or not (config.get("verification") or {}).get("checks"):
        return []
    if not _inside_work_tree(root, git_ctx):
        return []
    recorded = last_full_green(root)
    if recorded is None:
        if _head_sha(root, git_ctx) is None:
            return []  # unborn HEAD: working_tree_id cannot read-tree HEAD
        return ["目前的檔案內容還沒通過完整的 verification.checks："
                "先跑 python <yunstack>/tools/run_checks.py 全綠，再跑這個檢查"]
    try:
        full_tree, v_tree = working_tree_ids(root)
    except (OSError, subprocess.CalledProcessError):
        return []
    if recorded in (v_tree, full_tree):
        return []
    return ["目前的檔案內容還沒通過完整的 verification.checks："
            "先跑 python <yunstack>/tools/run_checks.py 全綠，再跑這個檢查"]


def _run_command(command: str, root: Path) -> tuple[int, str]:
    """Exit code and output tail of one command run from the project root."""
    # shortcut: no timeout, a hanging command hangs --collect; add one when a spec needs it.
    try:
        result = subprocess.run(
            _argv(command), cwd=root, capture_output=True, text=True, encoding="utf-8",
            errors="replace", env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
    except (OSError, ValueError) as exc:  # program not found, or quotes that do not close
        return 127, f"跑不起來：{exc}"
    lines = (result.stdout + result.stderr).strip().splitlines()
    return result.returncode, "\n".join(lines[-TAIL_LINES:])


def mask_paths(text: str) -> str:
    """the user's home and the system temp folder become 「~」 and 「<暫存>」, so proof.md holds
 no personal path (constitution). Longest first: the temp folder usually sits inside home."""
    pairs: dict[str, str] = {}
    for real, alias in ((str(Path.home()), "~"), (tempfile.gettempdir(), "<暫存>")):
        for path in (Path(real), Path(real).resolve()):
            pairs[str(path)] = alias
            pairs[path.as_posix()] = alias
    flags = re.IGNORECASE if os.name == "nt" else 0  # Windows paths come in any case
    for form in sorted(pairs, key=len, reverse=True):
        if len(form) > 3:  # never a bare drive or "/"
            text = re.sub(re.escape(form), lambda _match, alias=pairs[form]: alias, text, flags=flags)
    return text


def _code_version(root: Path) -> str | None:
    """The tree id evidence is stamped with; None in CI (it runs the checks itself) or outside a git work tree."""
    if os.environ.get("CI") or not _inside_work_tree(root):
        return None
    try:
        return verification_tree_id(root)
    except (OSError, subprocess.CalledProcessError):
        return None


def _exempt(body: str) -> bool:
    return any(proof_item(body, name) is not None for name in ("待人工驗收", "未驗證", POST_MERGE_MARK))


def _stamped(body: str, tree: str) -> str:
    return f"\n- {STAMP}：{tree}\n" + body.lstrip("\n")


# a manual block whole (fences inside it included), or a fence outside one (its text is command output, skipped)
MANUAL_OR_FENCE_RE = re.compile(
    r"(?P<manual><!-- manual -->.*?<!-- /manual -->)|^(?P<fence>`{3,}|~{3,})[^\n]*\n.*?^(?P=fence)[ \t]*$", re.S | re.M)
STAMP_LINE_RE = re.compile(rf"^[ \t]*-[ \t]*{STAMP}[ \t]*[：:].*\n?", re.M)  # the forms proof_item reads


def collect_proof(spec_dir: Path | str, project_root: Path | str, stamp_manual: bool = True,
                  restamp: set[str] | frozenset[str] = frozenset()) -> list[tuple[str, str, int]]:
    """Run every `指令：` condition and write its proof.md entry; returns (FR/NFR number, command, exit code).

 Entries get the code version they ran on; with stamp_manual, hand-written 情境 evidence without one gets it too
 (run --collect right after making it). evidence_freshness passes False so old manual evidence is never re-stamped.
 A command entry is rewritten, but text between `<!-- manual -->` and `<!-- /manual -->` in it is kept (browser
 evidence written next to a command). `restamp` numbers: 情境 evidence redone on the current code gets its
 程式版本 line replaced with the current one instead of being deleted by hand first.

 Raises ValueError, before running anything, when a condition has no FR/NFR number (a pre-spec).
 """
    spec_path = Path(spec_dir)
    conditions = spec_conditions(spec_path)
    unnumbered = [first_line(condition) for condition in conditions if condition_id(condition) is None]
    if unnumbered:
        raise ValueError("完成條件沒有 FR／NFR 編號，收不了證據" + CONDITION_FORMAT + "：" + "；".join(unnumbered))
    proof = spec_path / PROOF_FILE
    before, entries = parse_proof(read_text(proof)) if proof.exists() else ("# 證據（proof）\n\n", {})
    manual = {condition_id(c) for c in conditions if condition_command(c) is None and condition_id(c) in entries}
    if unknown := sorted(set(restamp) - manual):
        raise ValueError("--restamp 只收已經寫了證據的情境條件，這些不是：" + "、".join(unknown))
    results = []
    tree = _code_version(Path(project_root))
    stamp = f"- {STAMP}：{tree}\n" if tree else ""
    ran: dict[str, tuple[int, str, str]] = {}  # command -> (exit code, masked tail, first number)
    for condition in conditions:
        command = condition_command(condition)
        if command is None:
            continue
        number = condition_id(condition)
        shared = ""
        if command in ran:
            code, tail, first = ran[command]
            shared = f"- 共用：和 {first} 同一個指令，只跑一次，結果照抄\n"
        else:
            code, tail = _run_command(command, Path(project_root))
            tail = mask_paths(tail)
            ran[command] = (code, tail, number)
        fence = "~~~" if "```" in tail else "```"
        body = f"\n{stamp}- 指令：`{command}`\n- 結束碼：{code}\n{shared}- 輸出末段：\n\n{fence}text\n{tail}\n{fence}\n"
        kept = [found.group("manual") for found in MANUAL_OR_FENCE_RE.finditer(entries[number][1])
                if found.group("manual")] if number in entries else []
        body += "".join(f"\n{block}\n" for block in kept)
        entries[number] = (f"## {first_line(condition)}", body)
        results.append((number, command, code))
    for condition in conditions:
        number = condition_id(condition)
        if tree and stamp_manual and condition_command(condition) is None and number in entries:
            heading, body = entries[number]
            if number in restamp and body.strip():
                body = STAMP_LINE_RE.sub("", body)
                entries[number] = (heading, _stamped(body, tree))
            elif body.strip() and not _exempt(body) and proof_item(body, STAMP) is None:
                entries[number] = (heading, _stamped(body, tree))
    order = {condition_id(condition): index for index, condition in enumerate(conditions)}
    ordered = sorted(entries.items(), key=lambda item: order.get(item[0], len(order)))  # spec order; stray entries last
    text = before + "".join(heading + body.rstrip() + "\n\n" for _, (heading, body) in ordered)
    proof.write_text(text.rstrip() + "\n", encoding="utf-8")
    return results


def evidence_freshness(spec_dir: Path | str, project_root: Path | str) -> tuple[list[str], list[str]]:
    """Before review: rerun every command condition when any command evidence is missing or from other code,
 and report 情境 evidence that is unstamped or from other code. Returns (rerun numbers, problems).
 An unreadable file or an unnumbered condition returns nothing: check() reports those itself."""
    try:
        return _evidence_freshness(Path(spec_dir), Path(project_root))
    except ValueError:  # UnreadableFile is one
        return [], []
    except OSError as exc:  # e.g. a read-only proof.md
        return [], [f"證據過期但重跑後更新不了 {PROOF_FILE}：{exc}"]


def _evidence_freshness(spec_dir: Path, project_root: Path) -> tuple[list[str], list[str]]:
    spec_path, root = Path(spec_dir), Path(project_root)
    proof = spec_path / PROOF_FILE
    tree = _code_version(root)
    if tree is None or not (spec_path / "spec.md").is_file():
        return [], []
    conditions = spec_conditions(spec_path)
    _, entries = parse_proof(read_text(proof)) if proof.exists() else ("", {})
    if not any(proof_item(body, STAMP) is not None for _, body in entries.values()):
        return [], []  # evidence from before versions were stamped: --collect starts tracking
    commands = [c for c in conditions if condition_command(c) is not None]
    refreshed: list[str] = []
    if any(proof_item(entries.get(condition_id(c), ("", ""))[1], STAMP) != tree for c in commands):
        refreshed = [number for number, _, _ in collect_proof(spec_path, root, stamp_manual=False)]
        _, entries = parse_proof(read_text(proof))
    problems = []
    for condition in conditions:
        number = condition_id(condition)
        if condition_command(condition) is not None or number not in entries:
            continue
        body = entries[number][1]
        if not body.strip() or _exempt(body):
            continue
        version = proof_item(body, STAMP)
        if version is None:
            problems.append(f"{number} 的情境證據沒記程式版本：確認是用目前程式做的，就跑 --collect 補上")
        elif version != tree:
            problems.append(f"{number} 的情境證據是程式改動前做的，要重做：重做後跑 --collect --restamp {number}，"
                            "或改標「待人工驗收」")
    return refreshed, problems


def _check_lite(
    spec_path: Path, config: dict[str, Any], stage: str, root: Path, git_ctx: dict[str, Any] | None = None,
    base: str | None = None,
) -> list[str]:
    spec = spec_path / "spec.md"
    if not spec.exists():
        return ["缺 spec.md"]
    text = read_text(spec)
    sections = _sections(text)
    problems: list[str] = []

    # Item 1: three sections; goal and conditions not empty.
    for name in LITE_SECTIONS:
        if name not in sections:
            problems.append(f"spec.md 缺「{name}」段（只寫目標、完成條件、限制三段）")
        elif name != "限制" and not any(line.strip() for line in sections[name]):
            problems.append(f"spec.md 的「{name}」段是空的")

    # Item 2: every condition carries a method with text after the colon.
    conditions = _conditions(sections.get("完成條件", []))
    for condition in conditions:
        if not METHOD_RE.search(condition):
            problems.append("完成條件缺驗法（要含「指令：」或「情境：」，冒號後不空）：" + condition.strip())

    # Item 3: at least one scenario when the project asks for human-run scenarios.
    if (config.get("testing") or {}).get("quickstart_required", True) and not any(
        SCENARIO_RE.search(condition) for condition in conditions
    ):
        problems.append("testing.quickstart_required 開著，完成條件至少要有一條「情境：」")

    # FR/NFR/CON numbers, MUST and 因為 in constraints, no number twice.
    constraints = _conditions(sections.get("限制", []))
    problems.extend(_numbering_problems(conditions, constraints))

    # sources in brackets; a spec already merged into the main branch is not checked again.
    # git is asked only when there is a problem to forgive: a good spec spawns no process.
    sources = _source_problems(conditions + constraints)
    if sources and not _merged(spec_path, root, config["git"]["main_branch"]):
        problems.extend(sources)

    # Item 6: no placeholder words.
    for number, line in enumerate(text.splitlines(), start=1):
        found = PLACEHOLDER_RE.search(line)
        if found:
            problems.append(f"spec.md 第 {number} 行有佔位字 {found.group(1)}：{line.strip()}")

    if stage == "pre":
        return problems

    # Item 4: decisions.md is checked only when it exists and the decision-rules module is on.
    decisions = spec_path / "decisions.md"
    if decisions.exists() and bool((config.get("modules") or {}).get("decision-rules", True)):
        problems.extend(_check_lite_decisions(decisions))

    if git_ctx is None:
        git_ctx = {}

    git_cfg = config["git"]
    compare = base or git_cfg["main_branch"]  # --base: a branch stacked on another feature branch compares with it
    changes = _branch_changes(root, compare, git_ctx)

    # Item 5: red-light evidence when the tdd module is on.
    if bool((config.get("modules") or {}).get("tdd", True)):
        problems.extend(_tdd_red_problems(spec_path, root, compare, git_ctx))

    # every condition has evidence or 「待人工驗收」.
    if bool((config.get("modules") or {}).get("proof", True)):
        problems.extend(_proof_check(spec_path, conditions))

    # every important review finding is handled. what this run actually wrote decides, not a setting;
    # a run without review (acceptance result, no readable code) has no review.md and _review_problems passes.
    numbers = {condition_id(c) for c in conditions} | {
        found.group(1) for c in constraints if (found := CONSTRAINT_ID_RE.match(first_line(c)))
    }
    problems.extend(_review_problems(spec_path, numbers, (config.get("review") or {}).get("sensitive_paths") or []))

    # the commits review.md and proof.md cite are still in HEAD's history.
    problems.extend(_stale_commit_problems(spec_path, root, git_ctx))

    # the feature branch carries no workflow documents; an empty git.workflow_docs turns this off.
    if isinstance(changes, str):
        problems.append(changes)  # the base is not found: every branch check below would pass unseen
    elif git_cfg["workflow_docs"]:
        problems.extend(_workflow_doc_problems(spec_path, root, changes, git_cfg["workflow_docs"]))

    # compensating check for safety_hooks.protected_paths when pre-hook is absent.
    problems.extend(_protected_path_problems(root, config, changes))

    # every program the branch touches has its test file.
    problems.extend(_missing_test_problems(root, changes))

    # run_checks.py passed on these files before delivery.
    problems.extend(_full_checks_problems(config, root, git_ctx))
    return problems


def _citing_text(name: str, text: str) -> str:
    """The part of an evidence file that cites commits. review.md cites them in its headings and prose and in the
 處理 column (已修 <commit>); the other columns describe a finding and may quote any hex (UUIDs, addresses)."""
    if name != REVIEW_FILE:  # the code-version stamp is a tree id, not a cited commit
        return re.sub(rf"^[ \t]*-[ \t]*{STAMP}[ \t]*[：:].*$", "", text, flags=re.M)
    findings, _ = review_findings(text)
    prose = [line for line in text.splitlines() if not line.lstrip().startswith("|")]
    return "\n".join([*prose, *(row["處理"] for row in findings)])


def _stale_commit_problems(spec_path: Path, root: Path, git_ctx: dict[str, Any] | None = None) -> list[str]:
    """commits cited in review.md and proof.md (outside output blocks) that HEAD's history does not
 hold, e.g. left behind by a rebase. Without git or outside a repository there is nothing to ask."""
    cited: dict[str, list[str]] = {}
    for name in (REVIEW_FILE, PROOF_FILE):
        path = spec_path / name
        if path.is_file():
            for token in COMMIT_TOKEN_RE.findall(_citing_text(name, FENCE_RE.sub("", read_text(path)))):
                files = cited.setdefault(token, [])
                if name not in files:
                    files.append(name)
    if not cited or not _inside_work_tree(root, git_ctx):
        return []
    head = _head_sha(root, git_ctx)
    unresolved = [(tok, files) for tok, files in cited.items() if not (head and head.startswith(tok.lower()))]
    if not unresolved:
        return []
    rev_list = _git(root, "rev-list", "--max-count=501", "HEAD")
    if git_missing(rev_list) or rev_list.returncode != 0:
        return []
    ancestors = rev_list.stdout.splitlines()
    complete = len(ancestors) <= 500
    problems = []
    for token, files in unresolved:
        low = token.lower()
        if any(sha.startswith(low) for sha in ancestors):
            continue
        if not complete and _git(root, "merge-base", "--is-ancestor", low, "HEAD").returncode == 0:
            continue
        if token.isdigit() and _git(root, "rev-parse", "--verify", "--quiet", f"{token}^{{commit}}").returncode != 0:
            continue  # a number, not a commit
        problems.append(f"{'、'.join(files)} 引用的 commit {token} 不在目前 HEAD 的歷史裡（rebase 過？）：改成分支上的 commit")
    return problems


def warnings(
    spec_dir: Path | str, config: dict[str, Any] | None = None, project_root: Path | str | None = None,
    stage: str = "post",
) -> list[str]:
    """Things to fix before a blackbox tester is sent; printed as [WARN], never failing the check.
 (stage pre): a 情境 names a file outside the spec folder that review.blackbox.read_allow does not let the
 tester read, and the condition does not say how it gets there (「前置：…」).
 (both stages): a 情境 needs a screen, acceptance includes result, and testing.sandbox_level is below L2.
 A missing or unreadable spec.md gives no warning: check() reports it."""
    try:
        return _warnings(Path(spec_dir), config, project_root, stage)
    except UnreadableFile:
        return []


def _warnings(spec_path: Path, config: dict[str, Any] | None, project_root: Path | str | None, stage: str) -> list[str]:
    root = Path(project_root) if project_root else spec_path.parent.parent
    if config is None:
        config = load_valid_config(project_root=root)
    conditions = spec_conditions(spec_path)
    # (number, whole condition, the 情境 text from 「情境：」 on)
    scenarios = [(condition_id(c) or first_line(c), c, c[found.start():]) for c in conditions if (found := SCENARIO_RE.search(c))]
    found = []
    if stage == "pre":
        allow = config["review"]["blackbox"]["read_allow"]
        inside = spec_path.resolve()
        for number, condition, scenario in scenarios:
            if SETUP_WORD in condition:
                continue
            for name in dict.fromkeys(file_mentions(scenario)):
                # a bare name that is not in the project (「看到 report.csv」) is what the scenario itself makes
                in_project = "/" in name or (root / name).exists()
                # written from the spec folder (an existing file) or from the project root; either way it has to
                # resolve inside the spec folder, so../ out of it still counts as outside
                in_spec = (((spec_path / name).exists() and (spec_path / name).resolve().is_relative_to(inside))
                           or (root / name).resolve().is_relative_to(inside))
                if not in_project or in_spec or any(_glob_match(name, p) for p in allow):
                    continue
                found.append(f"{number} 的情境提到 {name}：不在 review.blackbox.read_allow，同一條也沒寫前置方式"
                             f"（「{SETUP_WORD}：怎麼產生或放進去」），結果驗收的黑箱讀不到它")
        found.extend(_pre_reminders(spec_path, conditions, config, root))
    level = (config.get("testing") or {}).get("sandbox_level")
    if config["review"]["acceptance"] in ("result", "both") and level in SCREEN_LEVELS:
        screens = [number for number, _, scenario in scenarios if any(word in scenario for word in SCREEN_WORDS)]
        if screens:
            found.append(f"{'、'.join(screens)} 的情境要看畫面，但 testing.sandbox_level 是 {level}，黑箱點不了畫面"
                         "（L2 才有無頭瀏覽器截圖）：派黑箱前改成 L2，或把這幾條標「待人工驗收」")
    return found


def _names_doc(command: str, doc: str) -> bool:
    """The command names this git.workflow_docs entry as a project-relative path (a folder entry: anything in it)."""
    tail = "/" if doc.endswith("/") else r"(?![\w.-])"
    return re.search(r"(?<![\w./~-])" + re.escape(doc.rstrip("/")) + tail, command) is not None


PARSE_WORDS = ("解析", "剖析", "語法", "parse")  # conditions that read input themselves
LIMIT_WORDS = ("不支援", "已知限制")


def _pre_reminders(spec_path: Path, conditions: list[str], config: dict[str, Any], root: Path) -> list[str]:
    """ reminders before work starts; they never fail the check.
 more than MAX_CONDITIONS conditions, or two or more whole-suite commands.
 a grep that must print nothing (it exits 1 then), a command naming a workflow document.
 a source's Q number that workspace.decisions_doc does not hold."""
    found: list[str] = []
    numbered = [(condition_id(c) or first_line(c), c, condition_command(c)) for c in conditions]
    if len(conditions) > MAX_CONDITIONS:
        found.append(f"完成條件有 {len(conditions)} 條，超過 {MAX_CONDITIONS} 條：建議拆成幾份規格")
    whole = [number for number, _, command in numbered
             if command and WHOLE_SUITE_RE.search(command) and not NARROWED_RE.search(command)]
    if len(whole) >= 2:
        found.append(f"{'、'.join(whole)} 的指令都跑整套測試：建議改跑單一測試模組"
                     "（例：python -m unittest tests.test_<名稱>），整套留給 run_checks.py")
    greps = [number for number, condition, command in numbered
             if command and GREP_RE.match(command) and any(word in condition for word in NO_OUTPUT_WORDS)]
    if greps:
        found.append(f"{'、'.join(greps)} 要求沒有輸出卻直接跑 grep：找不到時結束碼是 1，--collect 會記成不過；"
                     "改成測試裡檢查，或改寫成「情境：」")
    for number, _, command in numbered:
        docs = [doc for doc in config["git"]["workflow_docs"] if command and _names_doc(command, doc)]
        if docs:
            found.append(f"{number} 的指令點名工作流文件 {'、'.join(docs)}（git.workflow_docs，分支上不准改）："
                         "改成合併後的「情境：」")
    spec_text = read_text(spec_path / "spec.md")
    parsing = [number for number, condition, _ in numbered if any(word in condition for word in PARSE_WORDS)]
    if parsing and not any(word in spec_text for word in LIMIT_WORDS):
        found.append(f"{'、'.join(parsing)} 要自己解析輸入，規格卻沒寫不支援哪些（已知限制）："
                     "加一條 CON 列出支援範圍與不支援的，免得審查逐輪補例外")
    doc_name = config["workspace"]["decisions_doc"]
    try:
        doc_text = read_text(root / doc_name)
    except UnreadableFile:
        doc_text = ""
    known = set(Q_NUMBER_RE.findall(doc_text))
    items = conditions + _conditions(_sections(read_text(spec_path / "spec.md")).get("限制", []))
    missing = []
    for item in items:
        source = source_bracket(item) or ""
        absent = [q for q in dict.fromkeys(Q_NUMBER_RE.findall(source)) if q not in known]
        if absent:
            missing.append(f"{item_number(item) or first_line(item)} {'、'.join(absent)}")
    if missing:
        found.append(f"這些來源的 Q 編號在 {doc_name}（workspace.decisions_doc）找不到"
                     f"{'' if doc_text else '（檔案不存在或讀不了）'}：{'；'.join(missing)}")
    return found


def _is_code_change(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    if norm.startswith("specs/"):
        return False
    return Path(norm).suffix.lower() in CODE_SUFFIXES


def _tdd_red_problems(
    spec_path: Path, root: Path | None = None, main_branch: str | None = None, git_ctx: dict[str, Any] | None = None,
) -> list[str]:
    tdd_red = spec_path / "tdd-red.md"
    if not tdd_red.exists():
        return ["缺 tdd-red.md（每個 user story 第一次失敗的測試輸出最後 20 行；不適用就寫「不適用：理由」）"]
    text = read_text(tdd_red)
    if not text.strip():
        return ["缺 tdd-red.md（每個 user story 第一次失敗的測試輸出最後 20 行；不適用就寫「不適用：理由」）"]
    if NA_REASON_RE.search(FENCE_RE.sub("", text)) or root is None or not main_branch:
        return []
    if not _inside_work_tree(root, git_ctx):
        return []
    if _head_branch(root, git_ctx) == main_branch:
        return []
    merge_base = _cached_merge_base(root, main_branch, git_ctx)
    if merge_base.returncode != 0:
        return []
    try:
        tdd_rel = tdd_red.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return []
    if tdd_rel in _untracked_files(root, git_ctx):
        return []
    dirty_tdd = _git(root, "status", "--porcelain", "--", f"./{tdd_rel}")
    if dirty_tdd.returncode != 0 or dirty_tdd.stdout.strip():
        return []
    tdd_log = _git(root, "log", "-1", "--format=%H", "HEAD", "--", f"./{tdd_rel}")
    tdd_commit = tdd_log.stdout.strip() if tdd_log.returncode == 0 else ""
    if not tdd_commit:
        return []
    head = _head_sha(root, git_ctx)
    committed_after = (
        []
        if head and tdd_commit == head
        else _git(root, "diff", "--no-renames", "--name-only", "--relative", f"{tdd_commit}..HEAD").stdout.splitlines()
    )
    uncommitted = (
        _git(root, "diff", "--no-renames", "--name-only", "--relative", "HEAD").stdout.splitlines()
        + _untracked_files(root, git_ctx)
    )
    newer_code = sorted({p for p in (*committed_after, *uncommitted) if _is_code_change(p)})
    if newer_code:
        shown = "、".join(newer_code[:5])
        return [f"tdd-red.md 在最後一次程式改動之後未更新（修正輪或後續改動漏補紅燈紀錄；不適用須寫明「不適用：理由」）：{shown}"]
    return []


def check(
    spec_dir: Path | str,
    config: dict[str, Any] | None = None,
    project_root: Path | str | None = None,
    stage: str = "post",
    _git_ctx: dict[str, Any] | None = None,
    base: str | None = None,
) -> list[str]:
    """Validate one spec directory according to workflow config; `base` (default git.main_branch) is the branch the
 feature branch is compared with, the lower branch when branches are stacked."""
    spec_path = Path(spec_dir)
    root = Path(project_root) if project_root else spec_path.parent.parent
    if config is None:
        config = load_valid_config(project_root=root)
    try:
        return _check_lite(spec_path, config, stage, root, _git_ctx, base)
    except UnreadableFile as exc:
        return [str(exc)]


def selftest() -> None:
    with tempfile.TemporaryDirectory() as folder:
        spec_dir = Path(folder)
        good = {
            "decisions.md": "| 問題 | 選擇 | 類別 | 為什麼 |\n|---|---|---|---|\n| q | c | auto | r |\n",
            "spec.md": "## 目標\ng\n## 完成條件\n- FR-001：示範（使用者定）。\n  指令：`python -m unittest`\n- FR-002：示範（使用者定）。\n  情境：打開看到 X\n## 限制\n",
            "tdd-red.md": "## US1\n1 failed\n",
            "proof.md": "## FR-001\n- 指令：`python -m unittest`\n- 結束碼：0\n\n## FR-002\n- 待人工驗收：示範\n",
        }
        for name, text in good.items():
            (spec_dir / name).write_text(text, encoding="utf-8")
        assert check(spec_dir, config=load_preset("personal-app")) == []
        (spec_dir / "tdd-red.md").unlink()
        assert check(spec_dir, config=load_preset("prototype")) == []
        assert len(check(spec_dir, config=load_preset("personal-app"))) == 1
        assert check(spec_dir, config=load_preset("personal-app"), stage="pre") == []
    print("selftest OK")


VALUE_FLAGS = {  # flag -> what its value is, for the missing-value error
    "--project": "專案資料夾（例：--project ../my-app）",
    "--stage": "pre 或 post",
    "--preset": "preset 名稱（例：--preset prototype）",
    "--base": "比對基準分支（例：--base feat/013-ui-polish）",
    "--restamp": "重做過的情境證據編號，逗號分隔（例：--restamp <編號>,<編號>）",
}


def _reconfigure_utf8() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass


def main() -> None:
    _reconfigure_utf8()
    args = sys.argv[1:]
    parsed = parse_or_exit(args, values=VALUE_FLAGS, switches=("--collect", "--selftest"), max_positionals=1)
    if not args or parsed.help:
        print(__doc__.strip())
        return
    if parsed.has("--selftest"):
        selftest()
        return
    if not parsed.positionals:
        print("[FAIL] 要給規格資料夾（例：python tools/check_spec.py specs/001-demo）")
        sys.exit(2)
    project = parsed.value("--project")
    spec_target = Path(parsed.positionals[0])
    if project is not None and not spec_target.is_absolute():
        spec_target = Path(project) / spec_target
    root = Path(project) if project is not None else spec_target.parent.parent
    restamp_value = parsed.value("--restamp")
    if restamp_value is not None and (not parsed.has("--collect") or not restamp_value.strip(", ")):
        print("[FAIL] --restamp 要和 --collect 一起用，並給重做過的情境證據編號（例：--collect --restamp <編號>）")
        sys.exit(2)
    if parsed.has("--collect"):
        if not (spec_target / "spec.md").is_file():
            print(f"[FAIL] 找不到 {spec_target / 'spec.md'}")
            sys.exit(1)
        restamp = {item.strip() for item in (parsed.value("--restamp") or "").split(",") if item.strip()}
        try:
            results = collect_proof(spec_target, root, restamp=restamp)
        except ValueError as exc:
            print(f"[FAIL] {exc}")
            sys.exit(1)
        _, entries = parse_proof(read_text(spec_target / PROOF_FILE))
        skipped_ids: list[str] = []
        for number, command, code in results:
            entry = entries.get(number)
            skipped = bool(entry and has_skipped_tests(_proof_output_text(entry[1])))
            tag = f"[FAIL 含 skipped]" if skipped else f"[結束碼 {code}]"
            print(f"{tag} {number}：{command}")
            if skipped:
                skipped_ids.append(number)
        if skipped_ids:
            print(
                f"[FAIL] 已寫入 {spec_target / PROOF_FILE}，但 {'、'.join(skipped_ids)} 的輸出含跳過的測試（skipped），"
                "不可視為通過證據（請在未受限環境重跑 --collect）"
            )
            sys.exit(1)
        print(f"[OK] 已寫入 {spec_target / PROOF_FILE}；情境條件的證據自己補，再跑 --stage post")
        return
    preset_override = parsed.value("--preset")
    stage = parsed.value("--stage") or "post"
    if stage not in STAGES:
        print(f"[FAIL] --stage 必須是 pre 或 post，收到：{stage}")
        sys.exit(2)
    try:
        cfg = load_valid_config(project_root=root, preset_override=preset_override)
    except (OSError, ValueError) as exc:
        print(f"[FAIL] {exc}")
        sys.exit(1)
    found = []
    if stage == "post":
        refreshed, found = evidence_freshness(spec_target, root)
        if refreshed:
            print(f"[INFO] 程式在證據之後改過，已自動重跑指令證據：{'、'.join(refreshed)}")
    found += check(spec_target, config=cfg, project_root=root, stage=stage, base=parsed.value("--base"))
    for warning in warnings(spec_target, config=cfg, project_root=root, stage=stage):
        print("[WARN] " + warning)
    for problem in found:
        print("[FAIL] " + problem)
    if found:
        sys.exit(1)
    print(f"[OK] {spec_target} 通過（preset={cfg['preset']}，stage={stage}）")


if __name__ == "__main__":
    main()
