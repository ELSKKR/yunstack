import datetime as dt
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.test_workflow_config import write_typo_workflow
from tools.lint_context import check_consistency, discover_default_files, inventory, lint_files

REPO = Path(__file__).resolve().parent.parent


class TestLintContext(unittest.TestCase):
    def test_flags_l0_bloat_hardcoded_path_email_dead_link_and_stale_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lines = ["# Rules"] + [f"- rule {i}" for i in range(85)]
            lines.append("- secret path: `C:\\Users\\Alice\\secret.txt`")
            lines.append("- email: alice@gmail.com")
            lines.append("- missing doc: `docs/not-exist.md`")
            lines.append("- 2026-01-01 臨時待確認：這條規則還沒驗證")
            md = root / "AGENTS.md"
            md.write_text("\n".join(lines) + "\n", encoding="utf-8")

            report = lint_files(
                [md],
                root=root,
                l0_max_lines=60,
                l0_hard_limit=80,
                stale_days=30,
                today=dt.date(2026, 12, 1),
            )
            codes = {issue["code"] for issue in report["issues"]}
            self.assertIn("L0_OVER_HARD_LIMIT", codes)
            self.assertIn("HARDCODED_PATH", codes)
            self.assertIn("PERSONAL_EMAIL", codes)
            self.assertIn("DEAD_LOCAL_REF", codes)
            self.assertIn("STALE_TEMP_MARKER", codes)

    def test_detects_ssot_gemini_count_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ssot = root / "config.json"
            ssot.write_text(
                json.dumps({"gemini": {"1": {}, "2": {}}, "accounts": {"1": {}, "2": {}, "3": {}}}),
                encoding="utf-8",
            )
            doc = root / "workflow.md"
            doc.write_text("目前有 3 個 Claude Pro 帳號＋1 個 Gemini 帳號。\n", encoding="utf-8")

            report = lint_files([doc], root=root, ssot_path=ssot)
            codes = {issue["code"] for issue in report["issues"]}
            self.assertIn("SSOT_COUNT_DRIFT", codes)

    def test_clean_l0_file_passes_with_zero_issues(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir()
            (root / "docs" / "guide.md").write_text("# Guide\n", encoding="utf-8")
            md = root / "AGENTS.md"
            md.write_text("# Clean Rules\n- See `docs/guide.md`\n", encoding="utf-8")
            report = lint_files([md], root=root)
            self.assertEqual(report["issues"], [])

    def test_external_file_outside_root_skips_dead_local_ref_false_positive(self):
        with tempfile.TemporaryDirectory() as tmp_root, tempfile.TemporaryDirectory() as tmp_ext:
            ext_doc = Path(tmp_ext) / "global.md"
            ext_doc.write_text("- Check project `docs/需求決定.md`\n", encoding="utf-8")
            report = lint_files([ext_doc], root=Path(tmp_root))
            codes = {issue["code"] for issue in report["issues"]}
            self.assertNotIn("DEAD_LOCAL_REF", codes)


class TestCliFailures(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, str(REPO / "tools" / "lint_context.py"), *args],
            capture_output=True, text=True, encoding="utf-8",
        )

    def test_inventory_of_missing_file_fails_without_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_cli("--root", tmp, "--inventory", "--files", str(Path(tmp) / "nope.md"))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("[FAIL]", result.stdout)
        self.assertIn("nope.md", result.stdout)
        self.assertNotIn("Traceback", result.stderr)

    def test_typo_in_workflow_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_typo_workflow(Path(tmp))
            (Path(tmp) / "AGENTS.md").write_text("# 規則\n", encoding="utf-8")
            result = self.run_cli("--root", tmp, str(Path(tmp) / "AGENTS.md"))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("[FAIL]", result.stdout)
        self.assertIn("review.acceptance", result.stdout)


if __name__ == "__main__":
    unittest.main()


class TestDefaultFiles(unittest.TestCase):
    def test_module_files_are_linted_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "modules").mkdir()
            (root / "modules" / "proof.md").write_text("# proof\n", encoding="utf-8")
            names = [p.relative_to(root).as_posix() for p in discover_default_files(root)]
            self.assertIn("modules/proof.md", names)

    def test_platform_files_are_linted_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "platforms").mkdir()
            (root / "platforms" / "herdr.md").write_text("# herdr\n", encoding="utf-8")
            names = [p.relative_to(root).as_posix() for p in discover_default_files(root)]
            self.assertIn("platforms/herdr.md", names)


class TestInventory(unittest.TestCase):
    """Approximate tokens: ASCII characters / 4 rounded up, plus 1 per other character."""

    def make_files(self, root: Path) -> None:
        (root / "modules").mkdir()
        (root / "modules" / "a.md").write_text("abcd" * 10 + "\n", encoding="utf-8")  # 41 ASCII -> 11
        (root / "modules" / "b.md").write_text("中文規則\nabcdefgh\n", encoding="utf-8")  # 4 + ceil(10/4) -> 7

    def test_lines_and_tokens_per_file_biggest_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_files(root)
            rows = inventory([root / "modules" / "b.md", root / "modules" / "a.md"], root)
            self.assertEqual(rows, [("modules/a.md", 1, 11), ("modules/b.md", 2, 7)])

    def test_cli_prints_total_then_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_files(root)
            result = subprocess.run(
                [sys.executable, str(REPO / "tools" / "lint_context.py"), "--root", str(root), "--inventory"],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            lines = result.stdout.splitlines()
            self.assertEqual(lines[0], "合計：2 份，3 行，約 18 token")
            self.assertIn("| modules/a.md | 1 | 11 |", lines)


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def skill(name: str, body: str = "", description: str = "做某件事。") -> str:
    return f"---\nname: {name}\ndescription: {description}\n---\n\n# {name}\n{body}"


class TestConsistency(unittest.TestCase):
    """check_consistency: Skill front matter, yun-help map, module names."""

    def codes_by_file(self, issues, code):
        return {Path(i["file"]).parent.name for i in issues if i["code"] == code}

    def test_skill_needs_name_equal_to_folder_and_a_description(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root / "skills" / "alpha" / "SKILL.md", skill("beta"))
            write(root / "skills" / "gamma" / "SKILL.md", "---\nname: gamma\n---\n\n# gamma\n")
            write(root / "skills" / "delta" / "SKILL.md", "# delta，沒有檔頭\n")
            write(root / "skills" / "ok" / "SKILL.md", skill("ok"))
            issues = check_consistency(root)
            self.assertEqual(self.codes_by_file(issues, "SKILL_FRONTMATTER"), {"alpha", "gamma", "delta"})

    def test_help_map_lists_exactly_the_skill_folders(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root / "skills" / "alpha" / "SKILL.md", skill("alpha"))
            write(root / "skills" / "beta" / "SKILL.md", skill("beta"))
            help_map = (
                "\n## 流程地圖\n\n| Skill | 類 |\n|---|---|\n"
                "| `alpha` | 主線 |\n| `yun-help` | 獨立 |\n| `ghost` | 入口 |\n"
                "\n## 狀況對照\n\n| `beta` | 不在地圖段，不算 |\n"
            )
            write(root / "skills" / "yun-help" / "SKILL.md", skill("yun-help", help_map))
            messages = sorted(i["message"] for i in check_consistency(root) if i["code"] == "HELP_MAP_DRIFT")
            self.assertEqual(messages, [
                "yun-help 流程地圖列了不存在的 Skill：ghost",
                "yun-help 流程地圖漏了 Skill：beta",
            ])

    def test_missing_help_skill_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root / "skills" / "alpha" / "SKILL.md", skill("alpha"))
            messages = [i["message"] for i in check_consistency(root) if i["code"] == "HELP_MAP_DRIFT"]
            self.assertEqual(messages, ["找不到 skills/yun-help/SKILL.md，無法核對流程地圖"])

    def test_modules_named_by_skills_exist_in_module_names_and_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root / "modules" / "decision-rules.md", "# decision-rules\n")
            write(root / "modules" / "proof.md", "# proof\n")
            parts = {
                "good": "## 零件\n\n執行 `--modules` 印出開著的零件（路徑相對）。本 Skill 用到 decision-rules、proof；沒印出來的不讀。\n",
                "listed": "## 零件\n\n本 Skill 用到：\n- decision-rules（各 preset 預設開）。\n- `proof`（看開關）。\n\n沒印出來的不讀。git-pr 在 local-only 時不適用。\n",
                "typo": "## 零件\n\n本 Skill 用到 decision-rule；沒印出來的不讀。\n",
                "nofile": "證據格式見零件 tdd。\n\n## 零件\n\n本 Skill 用到 proof；\n",
                "empty": "## 零件\n\n沒印出來的不讀。\n",
                "none": "## 目標\n\n沒有零件段的 Skill 不檢查。\n",
            }
            for name, body in parts.items():
                write(root / "skills" / name / "SKILL.md", skill(name, body))
            messages = sorted(i["message"] for i in check_consistency(root) if i["code"] == "MODULE_DRIFT")
            self.assertEqual(messages, [
                "empty：## 零件 段找不到「用到」後面的零件名",
                "nofile：零件 tdd 沒有對應的 modules/tdd.md",
                "typo：零件 decision-rule 不在 tools/workflow_config.py 的 MODULE_NAMES",
            ])

    def test_repo_shortcut_skills_match_their_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root / "skills" / "alpha" / "SKILL.md", skill("alpha", description="正本說明。"))
            write(root / "skills" / "beta" / "SKILL.md",
                  "---\nname: beta\ndescription: 說明。\ndisable-model-invocation: true\n---\n")
            write(root / ".claude" / "skills" / "alpha" / "SKILL.md", skill("alpha", description="舊說明。"))
            write(root / ".claude" / "skills" / "beta" / "SKILL.md", skill("beta", description="說明。"))
            write(root / ".claude" / "skills" / "ghost" / "SKILL.md", skill("ghost"))
            messages = sorted(i["message"] for i in check_consistency(root) if i["code"] == "SHORTCUT_DRIFT")
            self.assertEqual(messages, [
                "捷徑 .claude/skills/alpha 的 description 和 skills/alpha/SKILL.md 不同",
                "捷徑 .claude/skills/beta 的 disable-model-invocation 和 skills/beta/SKILL.md 不同",
                "捷徑 .claude/skills/ghost 沒有正本 skills/ghost/SKILL.md",
            ])


class TestDeadRefPrefixes(unittest.TestCase):
    def test_dead_refs_under_modules_experiments_platforms_engines_are_caught(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            refs = ["modules/missing.md", "experiments/001-x/plan.md", "platforms/missing.md", "engines/missing.yaml"]
            md = root / "AGENTS.md"
            md.write_text("".join(f"- 見 `{ref}`\n" for ref in refs), encoding="utf-8")
            report = lint_files([md], root=root)
            dead = sorted(i["message"] for i in report["issues"] if i["code"] == "DEAD_LOCAL_REF")
            self.assertEqual(dead, sorted(f"引用的檔案不存在：{ref}" for ref in refs))


class TestConsistencyWiring(unittest.TestCase):
    def test_cli_default_run_includes_consistency_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root / "skills" / "alpha" / "SKILL.md", skill("beta"))
            write(root / "modules" / "proof.md", "# proof\n")
            result = subprocess.run(
                [sys.executable, str(REPO / "tools" / "lint_context.py"), "--root", str(root)],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("SKILL_FRONTMATTER", result.stdout)
            self.assertIn("HELP_MAP_DRIFT", result.stdout)

    def test_this_repo_is_consistent(self):
        self.assertEqual([i["message"] for i in check_consistency(REPO)], [])
