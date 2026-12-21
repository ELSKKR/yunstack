"""Zero-token Context Hygiene linter for agent Markdown files.

Detects the five classic modes of Context Rot before spending any LLM tokens:
 1. L0 line budget bloat (AGENTS.md / CLAUDE.md > l0_max_lines / l0_hard_limit)
 2. Hardcoded absolute personal paths (C:\\Users\\..., /Users/..., /home/...)
 3. Personal email leaks
 4. Dead local file references in backticks (e.g. `docs/missing.md`)
 5. Stale temporary/pending markers older than `stale_days`
 6. Optional SSOT count drift against a JSON config file (e.g. Gemini/Claude account counts)
 7. Without --files, in a root with skills/ and modules/ (yunstack's own layout): every Skill's
 front matter has name (= folder) and description, the yun-help map lists exactly the Skill
 folders, every module a Skill names is in MODULE_NAMES with a modules/<name>.md, and every
.claude/skills/<name> shortcut has the original's description and disable-model-invocation

`--inventory` lists instead each file's lines and approximate tokens, biggest first, for
context-cleanup.

Usage:
 python tools/lint_context.py [--root <dir>] [--files f1 f2...] [--ssot config.json] [--json]
 python tools/lint_context.py [--root <dir>] [--files f1 f2...] --inventory
"""
from __future__ import annotations

import datetime as dt
import json
import re
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.cli_args import parse_or_exit
from tools.workflow_config import ALLOWED_RUNTIME_PLATFORMS, MODULE_NAMES, load_valid_config

L0_FILENAMES = {"AGENTS.md", "CLAUDE.md"}
HARDCODED_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\Users\\[^\s`\"'<>]+|/Users/[^\s`\"'<>]+|/home/[^\s`\"'<>]+)"
)
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@(?!example\.com\b)[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
BACKTICK_REF_RE = re.compile(
    r"`((?:docs|tools|skills|modules|platforms|presets|engines|experiments|hooks|templates|extras|tests|specs)/[A-Za-z0-9_.\-/\u4e00-\u9fff]+\.[A-Za-z0-9]+)`"
)
DATE_RE = re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})\b")
TEMP_MARKERS = ("待確認", "臨時", "尚未實測", "還沒確定", "憑記憶", "TODO", "FIXME")
GEMINI_COUNT_RE = re.compile(r"(\d+)\s*個\s*Gemini")
CLAUDE_COUNT_RE = re.compile(r"(\d+)\s*個\s*Claude")
# shortcut: 僅比對已登記平台名稱（ALLOWED_RUNTIME_PLATFORMS）與已知平台 CLI 名稱，
# 不做自然語言語意判斷或攔截未登記的第三方工具名稱；日後新增平台 CLI 時再補入此清單。
KNOWN_PLATFORM_CLIS: tuple[str, ...] = ("hc", "mirasim")


def _platform_leak_re() -> re.Pattern[str]:
    terms = sorted(
        {str(t).strip() for t in (*ALLOWED_RUNTIME_PLATFORMS, *KNOWN_PLATFORM_CLIS) if str(t).strip()},
        key=len,
        reverse=True,
    )
    return re.compile(rf"(?<![A-Za-z0-9_])(?:{'|'.join(re.escape(t) for t in terms)})(?![A-Za-z0-9_])", re.I)


def _is_skill_doc(path: Path, root: Path) -> bool:
    try:
        rel = path.resolve().relative_to(root.resolve()).parts
    except ValueError:
        return False
    return len(rel) == 3 and rel[0] == "skills" and rel[2] == "SKILL.md"


def check_skill_platform_leaks(path: Path, lines: list[str]) -> list[dict[str, Any]]:
    """Flag registered platform names or known platform CLIs inside skills/*/SKILL.md."""
    pattern = _platform_leak_re()
    folder = path.parent.name
    issues: list[dict[str, Any]] = []
    for line_no, text in enumerate(lines, start=1):
        seen: set[str] = set()
        for match in pattern.finditer(text):
            token = match.group(0)
            key = token.lower()
            if key in seen:
                continue
            seen.add(key)
            issues.append(
                _issue(
                    "FAIL",
                    "SKILL_PLATFORM_LEAK",
                    path,
                    line_no,
                    f"{folder}：Skill 不得出現平台名稱或平台 CLI「{token}」（平台細節移至 platforms/<runtime.platform>.md）",
                )
            )
    return issues


def _issue(severity: str, code: str, path: Path, line: int, message: str) -> dict[str, Any]:
    return {
        "severity": severity,
        "code": code,
        "file": str(path),
        "line": line,
        "message": message,
    }


def _check_ssot_drift(
    path: Path, lines: list[str], ssot_data: dict[str, Any]
) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    actual_gemini = (
        len(ssot_data["gemini"]) if isinstance(ssot_data.get("gemini"), dict) else None
    )
    actual_claude = (
        len(ssot_data["accounts"]) if isinstance(ssot_data.get("accounts"), dict) else None
    )
    for line_no, text in enumerate(lines, start=1):
        if actual_gemini is not None:
            for match in GEMINI_COUNT_RE.finditer(text):
                claimed = int(match.group(1))
                if claimed != actual_gemini:
                    issues.append(
                        _issue(
                            "FAIL",
                            "SSOT_COUNT_DRIFT",
                            path,
                            line_no,
                            f"文件寫 {claimed} 個 Gemini，但 SSOT 設定檔實際有 {actual_gemini} 個",
                        )
                    )
        if actual_claude is not None:
            for match in CLAUDE_COUNT_RE.finditer(text):
                claimed = int(match.group(1))
                if claimed != actual_claude:
                    issues.append(
                        _issue(
                            "FAIL",
                            "SSOT_COUNT_DRIFT",
                            path,
                            line_no,
                            f"文件寫 {claimed} 個 Claude，但 SSOT 設定檔實際有 {actual_claude} 個",
                        )
                    )
    return issues


def load_ssot(path: Path | str) -> dict[str, Any]:
    """The SSOT settings file as a JSON object; the one check both lint_files and --ssot use (ValueError otherwise)."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):  # missing, a folder, not UTF-8 (UnicodeDecodeError) or not JSON
        data = None
    if not isinstance(data, dict):
        raise ValueError(f"--ssot 必須是存在的 UTF-8 JSON 物件檔：{path}")
    return data


def lint_files(
    files: list[Path | str],
    root: Path | str | None = None,
    l0_max_lines: int = 60,
    l0_hard_limit: int = 80,
    stale_days: int = 30,
    ssot_path: Path | str | None = None,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """Lint a list of agent Markdown files and return structured findings."""
    base_root = Path(root) if root else Path.cwd()
    current_date = today or dt.date.today()
    ssot_data = load_ssot(ssot_path) if ssot_path is not None else None

    issues: list[dict[str, Any]] = []
    checked_files: list[str] = []

    for raw_file in files:
        path = Path(raw_file)
        if not path.exists() or not path.is_file():
            issues.append(_issue("FAIL", "MISSING_FILE", path, 0, "找不到指定檔案"))
            continue
        checked_files.append(str(path))
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()

        # 1. L0 line budget
        if path.name in L0_FILENAMES:
            line_count = len(lines)
            if line_count > l0_hard_limit:
                issues.append(
                    _issue(
                        "FAIL",
                        "L0_OVER_HARD_LIMIT",
                        path,
                        line_count,
                        f"L0 熱啟動檔共 {line_count} 行，超過硬上限 {l0_hard_limit} 行（建議將細節下沉至 L1 Skill）",
                    )
                )
            elif line_count > l0_max_lines:
                issues.append(
                    _issue(
                        "WARN",
                        "L0_OVER_BUDGET",
                        path,
                        line_count,
                        f"L0 熱啟動檔共 {line_count} 行，超過建議預算 {l0_max_lines} 行",
                    )
                )

        # 2–5. Line-level hygiene checks
        for line_no, text in enumerate(lines, start=1):
            if HARDCODED_PATH_RE.search(text):
                issues.append(
                    _issue(
                        "WARN",
                        "HARDCODED_PATH",
                        path,
                        line_no,
                        "偵測到硬編碼本機絕對路徑，建議改為相對路徑或 ~/ 變數",
                    )
                )
            if EMAIL_RE.search(text):
                issues.append(
                    _issue(
                        "WARN",
                        "PERSONAL_EMAIL",
                        path,
                        line_no,
                        "偵測到電子郵件地址，開源前建議移至本地設定檔並脫敏",
                    )
                )
            try:
                is_inside_root = path.resolve().is_relative_to(base_root.resolve())
            except ValueError:
                is_inside_root = False
            if is_inside_root:
                for ref in BACKTICK_REF_RE.findall(text):
                    if "*" in ref or "<" in ref:
                        continue
                    target = base_root / ref
                    if not target.exists():
                        issues.append(
                            _issue(
                                "FAIL",
                                "DEAD_LOCAL_REF",
                                path,
                                line_no,
                                f"引用的檔案不存在：{ref}",
                            )
                        )
            if any(marker in text for marker in TEMP_MARKERS):
                date_match = DATE_RE.search(text)
                if date_match:
                    try:
                        marked = dt.date(
                            int(date_match.group(1)),
                            int(date_match.group(2)),
                            int(date_match.group(3)),
                        )
                        age = (current_date - marked).days
                        if age > stale_days:
                            issues.append(
                                _issue(
                                    "WARN",
                                    "STALE_TEMP_MARKER",
                                    path,
                                    line_no,
                                    f"臨時／待確認標記已過 {age} 天（超過 {stale_days} 天），建議結案或刪除",
                                )
                            )
                    except ValueError:
                        pass

        # 6. Optional SSOT drift check
        if ssot_data is not None:
            issues.extend(_check_ssot_drift(path, lines, ssot_data))

        # 7. Skill platform leak check (scoped strictly to skills/*/SKILL.md; platforms/ is exempt)
        if _is_skill_doc(path, base_root):
            issues.extend(check_skill_platform_leaks(path, lines))

    fail_count = sum(1 for i in issues if i["severity"] == "FAIL")
    warn_count = sum(1 for i in issues if i["severity"] == "WARN")
    return {
        "files_checked": len(checked_files),
        "fail_count": fail_count,
        "warn_count": warn_count,
        "issues": issues,
    }


def discover_default_files(root: Path) -> list[Path]:
    """Find standard L0/L1 agent Markdown files inside a project root."""
    candidates: list[Path] = []
    for name in ("AGENTS.md", "CLAUDE.md"):
        p = root / name
        if p.exists():
            candidates.append(p)
    for pattern in ("skills/*/SKILL.md", "modules/*.md", "platforms/*.md"):
        candidates.extend(sorted(root.glob(pattern)))
    return candidates


def front_matter(text: str) -> dict[str, str]:
    """`key: value` lines between the leading `---` lines; {} when there are none."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    fields: dict[str, str] = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return fields
        key, sep, value = line.partition(":")
        if sep:
            fields[key.strip()] = value.strip()
    return {}


def section(text: str, heading: str) -> str:
    """Body of the `## <heading>` section, up to the next `## `; '' when absent."""
    match = re.search(rf"^## {re.escape(heading)}[ \t]*\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    return match.group(1) if match else ""


HELP_MAP_ROW_RE = re.compile(r"^\|\s*`([a-z0-9-]+)`\s*\|", re.M)


def _check_help_map(root: Path, folders: list[str]) -> list[dict[str, Any]]:
    path = root / "skills" / "yun-help" / "SKILL.md"
    if not path.is_file():
        return [_issue("FAIL", "HELP_MAP_DRIFT", path, 0, "找不到 skills/yun-help/SKILL.md，無法核對流程地圖")]
    listed = HELP_MAP_ROW_RE.findall(section(path.read_text(encoding="utf-8", errors="replace"), "流程地圖"))
    issues = [_issue("FAIL", "HELP_MAP_DRIFT", path, 0, f"yun-help 流程地圖漏了 Skill：{name}")
              for name in folders if name not in listed]
    issues += [_issue("FAIL", "HELP_MAP_DRIFT", path, 0, f"yun-help 流程地圖列了不存在的 Skill：{name}")
               for name in dict.fromkeys(listed) if name not in folders]
    issues += [_issue("FAIL", "HELP_MAP_DRIFT", path, 0, f"yun-help 流程地圖重複列了 Skill：{name}")
               for name in dict.fromkeys(listed) if listed.count(name) > 1]
    return issues


MODULE_AFTER_WORD_RE = re.compile(r"零件[ \t]*`?([a-z][a-z0-9-]*)")
NAME_RE = re.compile(r"[a-z][a-z0-9-]*")


def _module_names(text: str) -> list[str] | None:
    """Modules a Skill names: `零件 <名>` anywhere, plus the list after 「用到」 in its `## 零件` section
 (up to the first ；，or blank line, notes in （） dropped). None when that section names none."""
    names = MODULE_AFTER_WORD_RE.findall(text)
    parts = section(text, "零件")
    if parts:
        span = parts.partition("用到")[2].split("\n\n")[0]
        span = re.split(r"[；，]", re.sub(r"（[^）]*）", "", span))[0]
        listed = NAME_RE.findall(span)
        if not listed:
            return None
        names += listed
    return list(dict.fromkeys(names))


def _check_modules(root: Path, path: Path, text: str) -> list[dict[str, Any]]:
    folder = path.parent.name
    names = _module_names(text)
    if names is None:
        return [_issue("FAIL", "MODULE_DRIFT", path, 0, f"{folder}：## 零件 段找不到「用到」後面的零件名")]
    issues = []
    for name in names:
        if name not in MODULE_NAMES:
            message = f"{folder}：零件 {name} 不在 tools/workflow_config.py 的 MODULE_NAMES"
        elif not (root / "modules" / f"{name}.md").is_file():
            message = f"{folder}：零件 {name} 沒有對應的 modules/{name}.md"
        else:
            continue
        issues.append(_issue("FAIL", "MODULE_DRIFT", path, 0, message))
    return issues


def check_consistency(root: Path | str, *, include_platform_leaks: bool = True) -> list[dict[str, Any]]:
    """yunstack's own layout: Skill front matter, the yun-help map, module names, and platform leak checks."""
    root = Path(root)
    skill_files = sorted(root.glob("skills/*/SKILL.md"))
    issues = _check_help_map(root, [p.parent.name for p in skill_files])
    for path in skill_files:
        text = path.read_text(encoding="utf-8", errors="replace")
        issues += _check_modules(root, path, text)
        if include_platform_leaks:
            issues += check_skill_platform_leaks(path, text.splitlines())
        meta = front_matter(text)
        folder = path.parent.name
        if meta.get("name") != folder:
            issues.append(_issue("FAIL", "SKILL_FRONTMATTER", path, 1,
                                 f"檔頭 name 必須等於資料夾名 {folder}，收到：{meta.get('name')}"))
        if not meta.get("description"):
            issues.append(_issue("FAIL", "SKILL_FRONTMATTER", path, 1, f"{folder}：檔頭缺 description"))
    for path in [*skill_files, *sorted(root.glob("modules/*.md"))]:
        issues += _check_dispatch_reports(path)
    return issues + _check_shortcuts(root)


DISPATCH_RE = re.compile(r"\bspawn --role\b")
REPORT_RE = re.compile(r"(?:<平台>|platform_ctl\.py) accept\b")


def _check_dispatch_reports(path: Path) -> list[dict[str, Any]]:
    """A file that dispatches a sub-session must also say to report it accepted, or it is never archived."""
    text = path.read_text(encoding="utf-8", errors="replace")
    call = DISPATCH_RE.search(text)
    if not call or REPORT_RE.search(text):
        return []
    return [_issue("FAIL", "DISPATCH_WITHOUT_ACCEPT", path, text.count("\n", 0, call.start()) + 1,
                   "有派工步驟（spawn --role），卻沒寫收下產出後用 `<平台> accept <位址>` 回報驗收通過")]


SHORTCUT_FIELDS = ("description", "disable-model-invocation")


def _check_shortcuts(root: Path) -> list[dict[str, Any]]:
    """`.claude/skills/<name>/SKILL.md` lets this repo use a Skill without the plugin: same front matter as the original."""
    issues = []
    for path in sorted(root.glob(".claude/skills/*/SKILL.md")):
        name = path.parent.name
        original = root / "skills" / name / "SKILL.md"
        if not original.is_file():
            issues.append(_issue("FAIL", "SHORTCUT_DRIFT", path, 1, f"捷徑 .claude/skills/{name} 沒有正本 skills/{name}/SKILL.md"))
            continue
        mine = front_matter(path.read_text(encoding="utf-8", errors="replace"))
        theirs = front_matter(original.read_text(encoding="utf-8", errors="replace"))
        issues += [_issue("FAIL", "SHORTCUT_DRIFT", path, 1,
                          f"捷徑 .claude/skills/{name} 的 {field} 和 skills/{name}/SKILL.md 不同")
                   for field in SHORTCUT_FIELDS if mine.get(field) != theirs.get(field)]
    return issues


def approx_tokens(text: str) -> int:
    """Rough token count: ASCII characters / 4 rounded up, plus 1 per other character (CJK runs ~1 each)."""
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    return -(-ascii_chars // 4) + len(text) - ascii_chars


def inventory(files: list[Path], root: Path) -> list[tuple[str, int, int]]:
    """(path, lines, approximate tokens) per file, biggest first."""
    rows = []
    for path in files:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
        try:
            name = Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
        except ValueError:
            name = str(path)
        rows.append((name, len(text.splitlines()), approx_tokens(text)))
    return sorted(rows, key=lambda row: (-row[2], row[0]))


def _reconfigure_utf8() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass


def main() -> None:
    _reconfigure_utf8()
    parsed = parse_or_exit(sys.argv[1:], values={"--root": "資料夾路徑", "--ssot": "設定檔路徑"},
                           lists={"--files": "檔案路徑"}, switches=("--json", "--inventory"))
    if parsed.help:
        print(__doc__.strip())
        return
    root = Path(parsed.value("--root") or Path.cwd())
    ssot = Path(given) if (given := parsed.value("--ssot")) is not None else None
    explicit_files = [Path(item).expanduser() for item in parsed.positionals]
    as_json = parsed.has("--json")

    # Validate the paths themselves, whatever form the flag took
    if not root.is_dir():
        print(f"[FAIL] --root 必須是存在的資料夾：{root}")
        sys.exit(1)
    if ssot is not None:
        try:
            load_ssot(ssot)
        except ValueError as exc:
            print(f"[FAIL] {exc}")
            sys.exit(1)

    targets = explicit_files if explicit_files else discover_default_files(root)
    if parsed.has("--inventory"):
        missing = [path for path in targets if not path.is_file()]
        for path in missing:
            print(f"[FAIL] 找不到指定檔案：{path}")
        if missing:
            sys.exit(1)
        rows = inventory(targets, root)
        print(f"合計：{len(rows)} 份，{sum(r[1] for r in rows)} 行，約 {sum(r[2] for r in rows)} token")
        print("")
        print("| 檔案 | 行數 | 約 token |")
        print("|---|---:|---:|")
        for name, lines, tokens in rows:
            print(f"| {name} | {lines} | {tokens} |")
        return

    try:
        cfg = load_valid_config(project_root=root)
    except (OSError, ValueError) as exc:
        print(f"[FAIL] {exc}")
        sys.exit(1)
    hygiene = cfg.get("context_hygiene") or {}

    report = lint_files(
        targets,
        root=root,
        l0_max_lines=int(hygiene.get("l0_max_lines", 60)),
        l0_hard_limit=int(hygiene.get("l0_hard_limit", 80)),
        stale_days=int(hygiene.get("stale_days", 30)),
        ssot_path=ssot,
    )
    if not explicit_files and (root / "skills").is_dir() and (root / "modules").is_dir():
        extra = check_consistency(root, include_platform_leaks=False)
        report["issues"] += extra
        report["fail_count"] += len(extra)  # every consistency issue is a FAIL
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"yunstack lint_context（檢查 {report['files_checked']} 份檔案）")
        print("-" * 64)
        for item in report["issues"]:
            loc = f"{Path(item['file']).name}:{item['line']}"
            print(f"[{item['severity']:4}] {item['code']:18} {loc} — {item['message']}")
        if not report["issues"]:
            print("[OK  ] 未發現膨脹、漂移、死連結或個人路徑洩漏")
        print("-" * 64)
        print(f"合計：FAIL {report['fail_count']}｜WARN {report['warn_count']}")
    if report["fail_count"] > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
