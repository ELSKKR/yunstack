import datetime as dt
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.cli_bad_inputs import assert_bad_inputs, bad_cases, run_tool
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

    def test_lint_files_rejects_a_bad_ssot_like_the_command_line_does(self):
        from tools.lint_context import load_ssot

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            doc = root / "workflow.md"
            doc.write_text("目前有 3 個 Claude Pro 帳號。\n", encoding="utf-8")
            (root / "bad.json").write_bytes(b"\xff{")
            (root / "oops.json").write_text("{oops", encoding="utf-8")
            (root / "list.json").write_text("[]", encoding="utf-8")
            (root / "null.json").write_text("null", encoding="utf-8")
            for name in ("nope.json", ".", "bad.json", "oops.json", "list.json", "null.json"):
                bad = root / name
                with self.subTest(ssot=name):
                    with self.assertRaises(ValueError) as caught:
                        lint_files([doc], root=root, ssot_path=bad)
                    self.assertIn("ssot", str(caught.exception))
                    self.assertIn(str(bad), str(caught.exception))
                    with self.assertRaises(ValueError):
                        load_ssot(bad)
            good = root / "ok.json"
            good.write_text('{"accounts": {"1": {}}}', encoding="utf-8")
            self.assertEqual(load_ssot(good), {"accounts": {"1": {}}})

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


class TestWorktreesInsideRepoAreNotLinted(unittest.TestCase):
    def test_default_scan_skips_files_inside_claude_worktrees(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "skills" / "a").mkdir(parents=True)
            (root / "skills" / "a" / "SKILL.md").write_text("---\nname: a\ndescription: 做某件事。\n---\n# a\n",
                                                           encoding="utf-8")
            copy = root / ".claude" / "worktrees" / "alpha"
            for rel in ("AGENTS.md", "skills/b/SKILL.md", "modules/m.md", "platforms/p.md"):
                path = copy / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("x\n" * 500, encoding="utf-8")
            names = [p.relative_to(root).as_posix() for p in discover_default_files(root)]
            self.assertEqual(names, ["skills/a/SKILL.md"])


class TestReviewStopLossSkillText(unittest.TestCase):
    """the review and ship Skills describe the stop-loss flow, not the old stop for the main session to rethink."""

    def read(self, name):
        return (REPO / "skills" / name / "SKILL.md").read_text(encoding="utf-8")

    def test_review_and_ship_describe_the_stop_loss_flow(self):
        both = self.read("review") + self.read("ship")
        for piece in ("根因掃描", "### 根因掃描（第 N 輪）", "修正帶出：", "收斂輪", "分流", "轉待辦",
                      "reviewer_security", "類別「安全」", "review.sensitive_paths", "停下等使用者"):
            self.assertIn(piece, both)
        for old in ("重想做法", "修正輪另外最多 2 次", "修正輪上限"):
            self.assertNotIn(old, both)

    def test_dispatch_asks_about_todos_before_the_next_spec(self):
        text = self.read("dispatch")
        self.assertIn("todos", text)
        self.assertIn("要不要", text)



class TestCommandLine(unittest.TestCase):
    def test_bad_command_lines_exit_2_without_linting(self):
        assert_bad_inputs(self, "lint_context.py", bad_cases(
            ("--root", "--ssot", "--files"), "--json", switches=("--json", "--inventory")))

    def test_files_before_or_after_flags_and_equals_forms(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "a.md").write_text("# a\n", encoding="utf-8")
            for argv in (["--root", tmp, "a.md"], ["a.md", f"--root={tmp}"], [f"--root={tmp}", "--files=a.md"]):
                with self.subTest(argv=argv):
                    result = run_tool("lint_context.py", *argv, cwd=Path(tmp))
                    self.assertEqual(result.returncode, 0, result.stdout)
                    self.assertIn("檢查 1 份檔案", result.stdout)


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


class TestDispatchedWorkIsReported(unittest.TestCase):
    """A Skill or module that dispatches a sub-session also says when to report it accepted."""
    FLOWS = {"spec_writer": "skills/write-spec/SKILL.md", "implementer": "skills/dispatch/SKILL.md",
             "reviewer": "skills/review/SKILL.md", "blackbox_tester": "skills/blackbox-test/SKILL.md",
             "notifier_summary": "skills/ship/SKILL.md", "retro": "skills/retro/SKILL.md",
             "experimenter": "skills/run-experiment/SKILL.md", "advisor": "modules/advisor.md"}

    def found(self, files):
        with tempfile.TemporaryDirectory() as tmp:
            for name, text in files.items():
                write(Path(tmp) / name, text)
            return {Path(i["file"]).relative_to(tmp).as_posix() for i in check_consistency(tmp)
                    if i["code"] == "DISPATCH_WITHOUT_ACCEPT"}

    def test_a_file_that_dispatches_without_a_report_step_is_flagged(self):
        call = "派工：`<平台> spawn --role experimenter --task <任務單>`\n"
        files = {"skills/a/SKILL.md": skill("a", call), "modules/b.md": "`platform_ctl.py spawn --role advisor`\n",
                 "skills/c/SKILL.md": skill("c", call + "收下後 `<平台> accept <位址>`\n"),
                 "modules/d.md": call + "收下後 `python <yunstack>/tools/platform_ctl.py accept <位址>`\n",
                 "skills/e/SKILL.md": skill("e", "不派工\n"),
                 "skills/f/SKILL.md": skill("f", call + "驗收通過（accept）就好\n")}
        self.assertEqual(self.found(files), {"skills/a/SKILL.md", "modules/b.md", "skills/f/SKILL.md"})

    def test_every_flow_of_this_repo_dispatches_and_reports(self):
        for flow, name in self.FLOWS.items():
            with self.subTest(flow=flow):
                text = (REPO / name).read_text(encoding="utf-8")
                self.assertRegex(text, r"spawn --role")
                self.assertRegex(text, r"(<平台>|platform_ctl\.py) accept <位址>")

    def test_fixes_after_the_archive_go_to_a_new_session_and_handoff_names_the_old_main(self):
        for name in ("dispatch", "ship"):
            self.assertIn("另開新的實作 session", (REPO / "skills" / name / "SKILL.md").read_text(encoding="utf-8"))
        handoff = (REPO / "skills" / "handoff" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("自動封存舊主", handoff)
        self.assertIn("runtime.auto_archive", handoff)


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


class TestSkillPlatformLeakCheck(unittest.TestCase):
    """skills/*/SKILL.md must not mention registered platform names or known platform CLIs; platforms/ is exempt."""

    def _minimal_repo(self, root: Path, skill_body: str, skill_name: str = "demo") -> Path:
        write(root / "modules" / "proof.md", "# proof\n")
        help_map = (
            "\n## 流程地圖\n\n| Skill | 類 |\n|---|---|\n"
            f"| `{skill_name}` | 主線 |\n| `yun-help` | 獨立 |\n"
        )
        write(root / "skills" / "yun-help" / "SKILL.md", skill("yun-help", help_map))
        skill_path = root / "skills" / skill_name / "SKILL.md"
        write(skill_path, skill(skill_name, skill_body))
        return skill_path

    def test_catches_registered_platforms_and_known_clis_with_file_line_and_token(self):
        from tools.lint_context import KNOWN_PLATFORM_CLIS
        from tools.workflow_config import ALLOWED_RUNTIME_PLATFORMS

        self.assertIn("hc", KNOWN_PLATFORM_CLIS)
        self.assertIn("mirasim", KNOWN_PLATFORM_CLIS)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            body = "\n".join([
                "## 目標",
                "使用 herdr 開終端機。",
                "改用 `subagent` 或 `none` 退路。",
                "背景跑 hc wait 或 mirasim send。",
                "大小寫與中文相鄰：用Herdr和HC讀畫面。",
            ]) + "\n"
            skill_path = self._minimal_repo(root, body)
            issues = [i for i in check_consistency(root) if i["code"] == "SKILL_PLATFORM_LEAK"]
            self.assertTrue(issues, "expected platform leak findings")
            self.assertTrue(all(i["severity"] == "FAIL" for i in issues))
            self.assertTrue(all(Path(i["file"]) == skill_path for i in issues))
            lines_seen = {i["line"] for i in issues}
            # skill() adds 6 header lines before body lines
            self.assertEqual(lines_seen, {8, 9, 10, 11})
            joined_msgs = "\n".join(i["message"].lower() for i in issues)
            for term in (*ALLOWED_RUNTIME_PLATFORMS, *KNOWN_PLATFORM_CLIS):
                self.assertIn(term.lower(), joined_msgs)

    def test_exempts_platforms_dir_generic_placeholders_and_substrings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            body = (
                "## 目標\n\n"
                "- 動作說明見 `platforms/<runtime.platform>.md` 與 `platforms/README.md`。\n"
                "- 正常字詞：anyone, nonetheless, hcmd, platform_ctl.py, thirdparty_tool。\n"
            )
            self._minimal_repo(root, body)
            write(root / "platforms" / "README.md", "# 平台層\n")
            write(root / "platforms" / "herdr.md", "# herdr\n使用 hc run 與 subagent、none、mirasim 對照。\n")
            write(root / "platforms" / "subagent.md", "# subagent\n")
            write(root / "platforms" / "none.md", "# none\n")

            self.assertEqual(check_consistency(root), [])
            plat_report = lint_files([root / "platforms" / "herdr.md"], root=root)
            self.assertEqual(plat_report["fail_count"], 0, plat_report["issues"])

            result = subprocess.run(
                [sys.executable, str(REPO / "tools" / "lint_context.py"), "--root", str(root)],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("FAIL 0", result.stdout)

    def test_cli_reports_leak_without_duplicates_and_supports_flag_equals_and_bad_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skill_path = self._minimal_repo(root, "## 目標\n\n派工用 `hc` 指令。\n")

            default_run = subprocess.run(
                [sys.executable, str(REPO / "tools" / "lint_context.py"), f"--root={root}", "--json"],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(default_run.returncode, 1, default_run.stdout + default_run.stderr)
            data = json.loads(default_run.stdout)
            leaks = [i for i in data["issues"] if i["code"] == "SKILL_PLATFORM_LEAK"]
            self.assertEqual(len(leaks), 1, leaks)
            self.assertEqual(Path(leaks[0]["file"]).resolve(), skill_path.resolve())
            self.assertEqual(leaks[0]["line"], 9)

            explicit_run = subprocess.run(
                [sys.executable, str(REPO / "tools" / "lint_context.py"), f"--root={root}", str(skill_path)],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(explicit_run.returncode, 1, explicit_run.stdout + explicit_run.stderr)
            self.assertIn("SKILL_PLATFORM_LEAK", explicit_run.stdout)

            # Non-UTF-8 bytes in a skill file still fail cleanly without Traceback
            skill_path.write_bytes(b"---\nname: demo\ndescription: x\n---\n# demo\n\xff\xfe herdr\n")
            non_utf8 = subprocess.run(
                [sys.executable, str(REPO / "tools" / "lint_context.py"), f"--root={root}", str(skill_path)],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(non_utf8.returncode, 1, non_utf8.stdout + non_utf8.stderr)
            self.assertIn("SKILL_PLATFORM_LEAK", non_utf8.stdout)
            self.assertNotIn("Traceback", non_utf8.stderr)

            # Missing flag value fails explicitly instead of silently defaulting
            clean = root / "clean"
            clean.mkdir()
            (clean / "bad.json").write_bytes(b"\xff{")
            (clean / "list.json").write_text("[]", encoding="utf-8")
            for bad_args, code in (
                # a bad command line is exit 2, like every tool on the shared flag rule
                (["--root"], 2), (["--root="], 2), (["--ssot"], 2), (["--ssot="], 2), (["--files="], 2),
                # A following flag is not a value; empty space-form --files must not fall back to defaults
                (["--root", "--json"], 2), (["--root", "--files", str(skill_path)], 2), (["--ssot", "--json"], 2),
                (["--files", "--json"], 2), (["--json", "--files"], 2),
                (["--root=--json"], 2), ([f"--root={clean}", "--ssot=--json"], 2),
                # The path itself is checked after parsing, whatever form the flag took
                (["--root", str(root / "nope")], 1), (["--root", str(skill_path)], 1),
                # clean root (no leak) so only the --ssot check can fail
                ([f"--root={clean}", "--ssot", str(clean / "nope.json")], 1),
                ([f"--root={clean}", "--ssot", str(clean)], 1),
                ([f"--root={clean}", "--ssot", str(clean / "bad.json")], 1),
                ([f"--root={clean}", "--ssot", str(clean / "list.json")], 1),
            ):
                with self.subTest(bad_args=bad_args):
                    bad = subprocess.run(
                        [sys.executable, str(REPO / "tools" / "lint_context.py"), *bad_args],
                        capture_output=True, text=True, encoding="utf-8",
                    )
                    self.assertEqual(bad.returncode, code, bad.stdout + bad.stderr)
                    self.assertIn("[FAIL] --", bad.stdout)
                    self.assertNotIn("Traceback", bad.stderr)

            files_eq = subprocess.run(
                [sys.executable, str(REPO / "tools" / "lint_context.py"), f"--root={root}", f"--files={skill_path}"],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(files_eq.returncode, 1, files_eq.stdout + files_eq.stderr)
            self.assertIn("SKILL_PLATFORM_LEAK", files_eq.stdout)
