"""Public repository hygiene checks: internal dev IDs, test naming, public context lint, and public CI workflow."""
from __future__ import annotations

import ast
import io
import re
import shutil
import subprocess
import sys
import tempfile
import tokenize
import unittest
from pathlib import Path

from tools.workflow_config import parse_yaml_text

REPO = Path(__file__).resolve().parent.parent

WHITELIST_DIRS = (
    "skills",
    "tools",
    "hooks",
    "modules",
    "presets",
    "engines",
    "platforms",
    "analyzers",
    "templates",
    "extras",
    "tests",
    ".claude-plugin",
)
WHITELIST_FILES = (
    "bootstrap.ps1",
    "bootstrap.sh",
    "README.md",
    "LICENSE",
    "requirements-dev.txt",
    ".gitignore",
    ".gitattributes",
)
TEXT_SUFFIXES = {
    ".py", ".md", ".yaml", ".yml", ".json", ".html", ".ps1", ".sh",
    ".txt", ".cs", ".asmdef", ".gitignore", ".gitattributes", "",
}

Q_ID_RE = re.compile(r"(?<![A-Za-z0-9_])Q\d{1,3}(?![A-Za-z0-9_])")
REQ_ID_RE = re.compile(r"(?<![A-Za-z0-9_])(?:FR|NFR|CON)-\d{3}(?![A-Za-z0-9_])")
SPEC_ID_RE = re.compile(r"(?<![A-Za-z0-9_])(?:spec\s*0\d{2}|規格\s*0\d{2}|spec0\d{2}(?!_retro\d))(?![A-Za-z0-9_])", re.I)
RULE_HIGH_RE = re.compile(r"(?<![A-Za-z0-9_])(?:L(?:[4-9]|\d{2,})|W\d{1,2}|H\d{1,2})(?![A-Za-z0-9_])")
RULE_LOW_L_RE = re.compile(r"(?<![A-Za-z0-9_])L[1-3](?![A-Za-z0-9_])")
MILESTONE_RE = re.compile(r"(?<![A-Za-z0-9_])M[1-4](?![A-Za-z0-9_])|(?<![A-Za-z0-9_])m[1-4](?:_|-)")
SLICE_RE = re.compile(r"(?<![A-Za-z0-9_])slice\s+\d+(?![A-Za-z0-9_])", re.I)

SANDBOX_OR_LAYER_HINTS = (
    "沙盒", "sandbox", "熱啟動", "預算", "分層", "脈絡", "等級", "層",
    "L0", "L0–L3", "L0～L3", "L0-L3", "L0/L1", "L1/L2", "L2/L3",
    "fallback", "降級", "降成", "Skill", "skill", "browser", "playwright", "docker", "unity",
    "worktree", "無頭", "截圖", "screen", "SCREEN_LEVELS", "sandbox_level",
)
RULE_LOW_L_CONTEXT_RE = re.compile(
    r"舊規則[^\n]*\bL[1-3]\b|規則\s*L[1-3]\b|[（(][^）)\n]*\bL[1-3]\b[^）)\n]*[）)]|、\s*L[1-3]\b|\bL[1-3]\s*、"
)

TEST_NAME_DEV_ID_RE = re.compile(
    r"(?:^|_)(?:q\d{1,3}|fr\d{3}|nfr\d{3}|con\d{3}|spec0\d{2}|l(?:[4-9]|\d{2,})|w\d{1,2}|h\d{1,2}|m[1-4])(?:$|_)"
    r"|(?:Q\d{1,3}|Fr\d{3}|FR\d{3}|Nfr\d{3}|NFR\d{3}|Con\d{3}|CON\d{3}|Spec0\d{2}|M[1-4](?=[A-Z0-9_]|$))"
)

SELF_REL = "tests/test_public_hygiene.py"


def iter_whitelist_files(root: Path) -> list[Path]:
    found: list[Path] = []
    for folder in WHITELIST_DIRS:
        base = root / folder
        if base.is_dir():
            for path in sorted(base.rglob("*")):
                if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
                    found.append(path)
    for name in WHITELIST_FILES:
        path = root / name
        if path.is_file():
            found.append(path)
    return found


def _is_low_l_rule_ref(line: str) -> bool:
    if not RULE_LOW_L_RE.search(line):
        return False
    if any(hint in line for hint in SANDBOX_OR_LAYER_HINTS):
        # Even if a hint is present, catch explicit "舊規則 L1" or parenthesized rule-only citations.
        return bool(re.search(r"舊規則[^\n]*\bL[1-3]\b|[（(]\s*L[1-3](?:\s*[、,]\s*[LWHQ]\d+)*\s*[）)]", line))
    return bool(RULE_LOW_L_CONTEXT_RE.search(line))


def _docstring_ranges(source: str) -> set[tuple[int, int]]:
    ranges: set[tuple[int, int]] = set()
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return ranges
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                expr = node.body[0]
                ranges.add((expr.lineno, expr.end_lineno or expr.lineno))
    return ranges


def _allowed_q_symbol_ranges(source: str, rel_path: str) -> set[tuple[int, int]]:
    """Line ranges of specific symbols whose string literals are explicit user-format examples or Q-parser fixtures."""
    ranges: set[tuple[int, int]] = set()
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return ranges
    if rel_path == "tools/check_spec.py":
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                if any(isinstance(t, ast.Name) and t.id == "SOURCE_FORMAT" for t in node.targets):
                    ranges.add((node.lineno, node.end_lineno or node.lineno))
    elif rel_path == "tests/test_check_spec.py":
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name == "TestCheckSpecSources":
                ranges.add((node.lineno, node.end_lineno or node.lineno))
            elif isinstance(node, ast.FunctionDef) and node.name == "test_q_number_missing_from_the_decisions_doc":
                ranges.add((node.lineno, node.end_lineno or node.lineno))
    return ranges


def _is_product_req_string(val: str, in_spec_fixture: bool = False) -> bool:
    """Return True when a Python string literal represents user-spec format/example/fixture data."""
    if SPEC_ID_RE.search(val):
        return False
    # Assertion failure prefixes like "CON-002: 不可建立..." are internal requirement citations.
    if re.match(r"^\s*(?:FR|NFR|CON)-\d{3}\s*:\s*(?!系統\s*MUST)", val):
        return False
    if in_spec_fixture:
        return True
    # User-spec format markers, markdown spec/proof entries, review-spec output examples, or short fixture tokens.
    if re.search(r"(?:^|\n)\s*(?:[-*+]\s+|##\s+)(?:FR|NFR|CON)-\d{3}\b", val):
        return True
    if re.search(r"(?:FR|NFR|CON)-\d{3}[：:]", val):
        return True
    if re.search(r"「(?:FR|NFR|CON)-\d{3}\s+(?:過|不過)[：:]", val):
        return True
    if re.fullmatch(r"\s*(?:FR|NFR|CON)-\d{3}\s*", val):
        return True
    if re.search(r"規格格式|格式[：:]|proof\.md|spec\.md|##\s+|同一個指令", val):
        return True
    return False


def _is_product_q_string(val: str, rel_path: str, in_q_fixture: bool = False) -> bool:
    """Return True only for explicit user-format examples or user decisions_doc Q-number parser test inputs."""
    if in_q_fixture:
        return True
    if rel_path.startswith("tests/"):
        # User spec item fixture (e.g. "- NFR-001: ...（Q1）。") or user decisions_doc / recommendation reason fixture.
        if re.search(r"(?:^|\n)\s*[-*+]\s+(?:FR|NFR|CON)-\d{3}[：:]", val):
            return True
        if re.search(r"^\s*需求決定\s+Q\d+[：:]", val):
            return True
        if re.search(r"(?:^|\n)\s*(?:##\s+|\*\*|-\s+)Q\d+\s+", val):
            return True
    return False


def _scan_prose_chunk(text: str, line_no: int, rel_path: str, allow_req: bool = False, allow_q_example: bool = False) -> list[str]:
    findings: list[str] = []
    for m in SPEC_ID_RE.finditer(text):
        findings.append(f"{rel_path}:{line_no}: spec id ({m.group(0)})")
    for m in RULE_HIGH_RE.finditer(text):
        findings.append(f"{rel_path}:{line_no}: rule id ({m.group(0)})")
    if _is_low_l_rule_ref(text):
        for m in RULE_LOW_L_RE.finditer(text):
            findings.append(f"{rel_path}:{line_no}: low L rule id ({m.group(0)})")
    for m in MILESTONE_RE.finditer(text):
        findings.append(f"{rel_path}:{line_no}: milestone id ({m.group(0)})")
    for m in SLICE_RE.finditer(text):
        findings.append(f"{rel_path}:{line_no}: slice id ({m.group(0)})")
    if not allow_req:
        for m in REQ_ID_RE.finditer(text):
            findings.append(f"{rel_path}:{line_no}: req id ({m.group(0)})")
    if not allow_q_example:
        for m in Q_ID_RE.finditer(text):
            findings.append(f"{rel_path}:{line_no}: Q id ({m.group(0)})")
    return findings


def scan_python(source: str, rel_path: str) -> list[str]:
    findings: list[str] = []
    doc_ranges = _docstring_ranges(source)
    q_fixture_ranges = _allowed_q_symbol_ranges(source, rel_path)

    def in_docstring(lineno: int) -> bool:
        return any(start <= lineno <= end for start, end in doc_ranges)

    def in_q_fixture(lineno: int) -> bool:
        return any(start <= lineno <= end for start, end in q_fixture_ranges)

    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except tokenize.TokenError:
        return [f"{rel_path}:1: tokenize error"]

    for tok_type, tok_str, (start_line, _), _, _ in tokens:
        if tok_type == tokenize.COMMENT:
            findings.extend(_scan_prose_chunk(tok_str, start_line, rel_path, allow_req=False, allow_q_example=False))
        elif tok_type == tokenize.FSTRING_MIDDLE:
            if not in_docstring(start_line):
                in_fixture = in_q_fixture(start_line)
                allow_req = _is_product_req_string(tok_str, in_spec_fixture=in_fixture)
                allow_q = _is_product_q_string(tok_str, rel_path, in_q_fixture=in_fixture)
                for offset, subline in enumerate(tok_str.splitlines()):
                    findings.extend(_scan_prose_chunk(subline, start_line + offset, rel_path, allow_req=allow_req, allow_q_example=allow_q))
        elif tok_type == tokenize.STRING:
            if in_docstring(start_line):
                for offset, subline in enumerate(tok_str.splitlines()):
                    findings.extend(_scan_prose_chunk(subline, start_line + offset, rel_path, allow_req=False, allow_q_example=False))
            else:
                try:
                    val = ast.literal_eval(tok_str)
                except Exception:
                    val = tok_str
                if not isinstance(val, str):
                    continue
                in_fixture = in_q_fixture(start_line)
                allow_req = _is_product_req_string(val, in_spec_fixture=in_fixture)
                allow_q = _is_product_q_string(val, rel_path, in_q_fixture=in_fixture)
                for offset, subline in enumerate(val.splitlines()):
                    findings.extend(_scan_prose_chunk(subline, start_line + offset, rel_path, allow_req=allow_req, allow_q_example=allow_q))
        elif tok_type == tokenize.NAME:
            if re.fullmatch(r"Q\d{1,3}_[A-Za-z0-9_]+|[A-Za-z0-9_]*_Q\d{1,3}(?:_[A-Za-z0-9_]+)?", tok_str):
                findings.append(f"{rel_path}:{start_line}: identifier ({tok_str})")
    return findings


def scan_markdown(source: str, rel_path: str) -> list[str]:
    findings: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    for line_no, line in enumerate(source.splitlines(), start=1):
        stripped = line.lstrip()
        fence_match = re.match(r"^(`{3,}|~{3,})", stripped)
        if fence_match:
            marker = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
                continue
            if marker[0] == fence_char and len(marker) >= fence_len:
                in_fence = False
                continue

        if in_fence:
            # Inside example fences, user-spec FR/NFR/CON examples and Q-number examples are allowed;
            # internal spec/rule/milestone/slice ids are still disallowed.
            findings.extend(_scan_prose_chunk(line, line_no, rel_path, allow_req=True, allow_q_example=True))
            continue

        # Outside fences: never strip arbitrary backtick spans (so `spec 004` / `Q58` inside backticks are caught).
        # Only exempt exact standalone user-spec format tokens like `FR-001` / `NFR-001` / `CON-002`.
        line_for_scan = re.sub(r"`(?:FR|NFR|CON)-\d{3}`", "", line)
        allow_req = bool(re.search(r"範例|格式[：:]|如\s*`?(?:FR|NFR|CON)-\d{3}", line)) and not re.search(
            r"（(?:FR|NFR|CON)-\d{3}", line
        )
        findings.extend(_scan_prose_chunk(line_for_scan, line_no, rel_path, allow_req=allow_req, allow_q_example=False))
    return findings


def scan_plain(source: str, rel_path: str) -> list[str]:
    findings: list[str] = []
    for line_no, line in enumerate(source.splitlines(), start=1):
        # Ignore SVG path data attributes (e.g. d="M3 8h10") so MoveTo commands are not mistaken for milestones.
        cleaned_line = re.sub(r'\bd="[^"]*"', "", line) if Path(rel_path).suffix.lower() in (".html", ".svg") else line
        findings.extend(_scan_prose_chunk(cleaned_line, line_no, rel_path, allow_req=False, allow_q_example=False))
    return findings


def scan_content(source: str, rel_path: str) -> list[str]:
    suffix = Path(rel_path).suffix.lower()
    if suffix == ".py":
        return scan_python(source, rel_path)
    if suffix == ".md":
        return scan_markdown(source, rel_path)
    return scan_plain(source, rel_path)


def scan_test_names(root: Path) -> list[str]:
    findings: list[str] = []
    tests_dir = root / "tests"
    for path in sorted(tests_dir.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if TEST_NAME_DEV_ID_RE.search(path.stem):
            findings.append(f"{rel}: filename contains dev id ({path.stem})")
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                if TEST_NAME_DEV_ID_RE.search(node.name):
                    findings.append(f"{rel}:{node.lineno}: symbol contains dev id ({node.name})")
    return findings


def find_public_ci_workflow(root: Path) -> Path | None:
    for candidate in (root / ".github" / "workflows" / "ci.yml", root / "release" / "public-ci.yml"):
        if candidate.is_file():
            return candidate
    return None


class TestHygieneScannerAccuracy(unittest.TestCase):
    """Verify the hygiene scanner distinguishes product numbering from internal dev IDs without false positives or misses."""

    def test_allows_product_numbering_and_terminology(self):
        md_sample = "\n".join([
            "# 脈絡分層 L0 / L1 與沙盒等級 L0～L3",
            "沙盒依序支援 L0、L1、L2、L3；缺少套件時降級為 L3。",
            "格式：`FR-001`、`NFR-001`、`CON-001`。",
            "```markdown",
            "- FR-001：在執行匯出時產生檔案（使用者定）。",
            "- CON-001：系統 MUST 只用標準函式庫，因為要保持精簡（Q1）。",
            "```",
        ])
        self.assertEqual(scan_content(md_sample, "skills/demo/SKILL.md"), [])

        py_sample = "\n".join([
            '"""Parse user spec conditions and sandbox levels L0-L3."""',
            'SPEC = "- FR-001：在執行時回傳清單（使用者定）。\\n- CON-001：系統 MUST 通過，因為要穩定（Q1）。"',
            'REASON = "需求決定 Q3：上線服務"',
            'LEVELS = ("L0", "L1", "L2", "L3")',
            'HTML = "<h1>Title</h1><h2>Sub</h2>"',
        ])
        self.assertEqual(scan_content(py_sample, "tests/test_sample.py"), [])

    def test_catches_internal_dev_ids(self):
        # Construct tokens via concatenation so this test file itself stays clean.
        q_tok = "Q" + "58"
        q_tok2 = "Q" + "62"
        q_tok3 = "Q" + "54"
        q_tok4 = "Q" + "50"
        fr_tok = "FR-" + "019"
        con_tok = "CON-" + "004"
        spec_tok = "spec " + "004"
        rule_l = "L" + "13"
        rule_w = "W" + "16"
        rule_h = "H" + "3"
        ms_tok = "M" + "2"

        md_bad = "\n".join([
            f"規則說明（{q_tok}）。",
            f"說明 ({q_tok}) 與（{q_tok}、{q_tok2}）。",
            f"反引號內 `{spec_tok}` 與 `{q_tok}` 也要抓。",
            f"規則掃描工具（例：SonarCloud）對應轉接檔（{q_tok3}）。",
            f"限制說明（{fr_tok}、{con_tok}）。",
            f"見 {spec_tok} 與 {rule_l}、{rule_w}、{rule_h}。",
            f"里程碑 {ms_tok} 實作。",
            "出處：舊規則 " + "L" + "1。",
        ])
        hits = scan_content(md_bad, "modules/sample.md")
        joined = "\n".join(hits)
        for token in (q_tok, q_tok2, q_tok3, fr_tok, spec_tok, rule_l, rule_w, rule_h, ms_tok, "L" + "1"):
            self.assertIn(token, joined, hits)
        self.assertTrue(any(":3:" in h and spec_tok in h for h in hits), hits)
        self.assertTrue(any(":3:" in h and q_tok in h for h in hits), hits)
        self.assertTrue(any(":4:" in h and q_tok3 in h for h in hits), hits)

        py_bad = "\n".join([
            f'"""Docstring for {spec_tok} {fr_tok} ({q_tok})."""',
            f"# {rule_l} comment",
            f'MSG1 = "這些設定沒有程式讀（{q_tok4}）"',
            f'MSG2 = "（例：python -m unittest），整套留給 run_checks.py（{q_tok}）"',
            f'MSG3 = "rules ({q_tok}) and （{q_tok}、{q_tok2}）"',
        ])
        py_hits = scan_content(py_bad, "tests/test_sample.py")
        py_joined = "\n".join(py_hits)
        for token in (spec_tok, fr_tok, q_tok, q_tok2, q_tok4, rule_l):
            self.assertIn(token, py_joined, py_hits)
        self.assertTrue(any(":3:" in h and q_tok4 in h for h in py_hits), py_hits)
        self.assertTrue(any(":4:" in h and q_tok in h for h in py_hits), py_hits)
        self.assertTrue(any(":5:" in h and q_tok2 in h for h in py_hits), py_hits)

        tool_bad = f'MSG = "（例：python -m unittest），整套留給 run_checks.py（{q_tok3}）"\n'
        tool_hits = scan_content(tool_bad, "tools/check_spec.py")
        self.assertTrue(any(q_tok3 in h for h in tool_hits), tool_hits)


class TestPublicProductHygiene(unittest.TestCase):
    def test_whitelist_files_have_no_internal_dev_ids(self):
        violations: list[str] = []
        for path in iter_whitelist_files(REPO):
            rel = path.relative_to(REPO).as_posix()
            if rel == SELF_REL:
                continue
            if path.suffix.lower() not in TEXT_SUFFIXES:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            violations.extend(scan_content(text, rel))
        self.assertEqual(violations, [], f"Found {len(violations)} internal dev ID violations:\n" + "\n".join(violations[:60]))

    def test_test_files_and_symbols_have_no_internal_dev_ids(self):
        violations = scan_test_names(REPO)
        self.assertEqual(violations, [], f"Found {len(violations)} test naming violations:\n" + "\n".join(violations[:60]))

    def test_product_code_and_tests_do_not_read_private_repo_files(self):
        private_access_re = re.compile(
            r"""(?:REPO|REPO_ROOT)\s*/\s*["'](?:\.yunstack|\.claude|docs|specs|experiments|AGENTS\.md|CLAUDE\.md|HANDOFF\.md|REVIEW\.md)["']"""
            r"""|project_root\s*=\s*(?:REPO|REPO_ROOT)\b"""
        )
        violations: list[str] = []
        for folder in ("tools", "hooks", "extras", "tests"):
            base = REPO / folder
            if not base.is_dir():
                continue
            for path in sorted(base.rglob("*.py")):
                rel = path.relative_to(REPO).as_posix()
                if rel == SELF_REL:
                    continue
                for line_no, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
                    if private_access_re.search(line):
                        violations.append(f"{rel}:{line_no}: {line.strip()}")
        self.assertEqual(violations, [], "Product code/tests must not read private repo files:\n" + "\n".join(violations))


class TestPublicContextLint(unittest.TestCase):
    def test_lint_context_passes_in_public_only_directory(self):
        with tempfile.TemporaryDirectory(prefix="yunstack-public-lint-") as tmp:
            dst = Path(tmp)
            for folder in WHITELIST_DIRS:
                src = REPO / folder
                if src.is_dir():
                    shutil.copytree(src, dst / folder, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            for name in WHITELIST_FILES:
                src = REPO / name
                if src.is_file():
                    shutil.copy2(src, dst / name)

            for private_path in ("AGENTS.md", "CLAUDE.md", ".yunstack", "docs", "specs", ".claude"):
                self.assertFalse((dst / private_path).exists())

            default_run = subprocess.run(
                [sys.executable, str(dst / "tools" / "lint_context.py"), "--root", str(dst)],
                cwd=dst,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(default_run.returncode, 0, default_run.stdout + default_run.stderr)
            self.assertIn("FAIL 0", default_run.stdout)

            readme_run = subprocess.run(
                [sys.executable, str(dst / "tools" / "lint_context.py"), "--root", str(dst), str(dst / "README.md")],
                cwd=dst,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(readme_run.returncode, 0, readme_run.stdout + readme_run.stderr)
            self.assertIn("FAIL 0", readme_run.stdout)
            self.assertIn("WARN 0", readme_run.stdout)


class TestPublicCiWorkflow(unittest.TestCase):
    def test_public_ci_workflow_is_self_contained_and_free_of_private_deps(self):
        workflow_path = find_public_ci_workflow(REPO)
        self.assertIsNotNone(workflow_path, "Missing public CI workflow (.github/workflows/ci.yml or release/public-ci.yml)")
        raw = workflow_path.read_text(encoding="utf-8")
        data = parse_yaml_text(raw)

        events = data.get("on")
        if isinstance(events, dict):
            self.assertIn("push", events)
            self.assertIn("pull_request", events)
        elif isinstance(events, list):
            self.assertIn("push", events)
            self.assertIn("pull_request", events)
        else:
            self.fail(f"Unexpected `on` structure in public CI workflow: {events!r}")

        jobs = data.get("jobs") or {}
        self.assertTrue(jobs, "Public CI workflow must define at least one job")
        run_cmds = [
            step["run"]
            for job in jobs.values()
            if isinstance(job, dict)
            for step in (job.get("steps") or [])
            if isinstance(step, dict) and isinstance(step.get("run"), str)
        ]
        joined_runs = "\n".join(run_cmds)
        self.assertIn("requirements-dev.txt", joined_runs)
        self.assertIn("parallel_unittest.py", joined_runs)
        self.assertIn("lint_context.py", joined_runs)
        self.assertIn("README.md", joined_runs)

        lower = raw.lower()
        for forbidden in (
            "sonar",
            "coverage",
            "agents.md",
            "claude.md",
            ".yunstack",
            "specs/",
            "check_spec.py",
        ):
            self.assertNotIn(forbidden, lower, f"Public CI workflow must not depend on {forbidden}")


class TestWorktreesInsideRepoAreNotScanned(unittest.TestCase):
    def test_whitelist_walk_skips_claude_worktrees(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tools").mkdir()
            (root / "tools" / "ok.py").write_text("x = 1\n", encoding="utf-8")
            leak = root / ".claude" / "worktrees" / "alpha" / "tools" / "leak.py"
            leak.parent.mkdir(parents=True)
            leak.write_text("p = 'C:/Users/someone/private'\n", encoding="utf-8")
            files = [p.relative_to(root).as_posix() for p in iter_whitelist_files(root)]
            self.assertEqual(files, ["tools/ok.py"])


if __name__ == "__main__":
    unittest.main()
