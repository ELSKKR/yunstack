import io
import os
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools.check_spec import (
    REVIEW_CATEGORIES, SCENARIO_RE, check, collect_proof, condition_command, file_mentions, main, warnings,
)
from tools.run_checks import record_full_green, working_tree_id
from tests.cli_bad_inputs import assert_bad_inputs, bad_cases, run_tool
from tests.git_repo import TemplateRepoCase
from tests.test_workflow_config import write_typo_workflow
from tools.workflow_config import load_preset

REPO = Path(__file__).resolve().parent.parent


LITE_SPEC = (
    "# 001 示範\n\n"
    "## 目標\n使用者能匯出報表。\n\n"
    "## 完成條件\n"
    "- FR-001：在跑匯出測試時，產生正確的報表（使用者定）。\n  指令：`python -m unittest tests.test_export`\n"
    "- FR-002：在使用者按「匯出」時，產生 report.csv（拷問第 2 題）。\n  情境：開啟 App → 按「匯出」→ 看到 report.csv\n"
    "  多行步驟寫在縮排的下一行\n\n"
    "## 限制\n- CON-001：系統 MUST NOT 加新套件，因為要能離線安裝（使用者定）\n"
)
LITE_DECISIONS = (
    "| # | 問題 | 選擇 | 類別 | 為什麼 | 證據 |\n"
    "|---|---|---|---|---|---|\n"
    "| 1 | 檔名 | report.csv | auto | 和舊版一致 | |\n"
    "| 2 | 欄位順序 | 照畫面 | notify | 使用者看得到 | `export.py:12` |\n"
    "| 3 | 編碼 | UTF-8 | assume | 規格沒寫 | |\n"
    "| 4 | 快取 | 不做 | experiment | 用資料比 | |\n"
    "| 5 | 圖示 | 待定 | ask-later | 改變外觀 | |\n"
    "| 6 | 刪舊檔 | 待定 | ask-now | 不可逆 | |\n"
)


LITE_PROOF = (
    "# 證據\n\n"
    "## FR-001：在跑匯出測試時，產生正確的報表\n"
    "- 指令：`python -m unittest tests.test_export`\n"
    "- 結束碼：0\n"
    "- 輸出末段：\n\n"
    "```text\nRan 1 test\n- 未驗證\nOK\n```\n\n"  # marks inside the output block are not marks
    "## FR-002 匯出畫面\n"
    "- 改前：原本沒有\n"
    "- 改後：![改後](after.png)\n"
)
PNG_BYTES = b"\x89PNG\r\n\x1a\n fake but enough for a path check"


def make_lite_spec(root: Path, overrides=None, name="001-demo"):
    spec_dir = root / "specs" / name
    spec_dir.mkdir(parents=True)
    files = {
        "spec.md": LITE_SPEC,
        "decisions.md": LITE_DECISIONS,
        "tdd-red.md": "## US1\nFAILED\n",
        "proof.md": LITE_PROOF,
        "after.png": PNG_BYTES,
    }
    files.update(overrides or {})
    for file_name, content in files.items():
        if isinstance(content, bytes):
            (spec_dir / file_name).write_bytes(content)
        elif content is not None:
            (spec_dir / file_name).write_text(content, encoding="utf-8")
    return spec_dir


class TestCheckSpecLite(unittest.TestCase):
    """The checks split into --stage pre and post."""

    def _make_spec(self, root: Path, overrides=None):
        return make_lite_spec(root, overrides)

    def _check(self, spec_dir, stage, preset="personal-app"):
        cfg = load_preset(preset)
        return check(spec_dir, config=cfg, stage=stage)

    def test_good_spec_passes_both_stages(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec_dir = self._make_spec(Path(tmp))
            self.assertEqual(self._check(spec_dir, "pre"), [])
            self.assertEqual(self._check(spec_dir, "post"), [])

    def test_post_is_the_default_stage(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec_dir = self._make_spec(Path(tmp), overrides={"tdd-red.md": None})
            self.assertEqual(len(check(spec_dir, config=load_preset("personal-app"))), 1)

    def test_item1_needs_three_sections_and_non_empty_goal_and_conditions(self):
        with tempfile.TemporaryDirectory() as tmp:
            text = "## 目標\n\n## 完成條件\n\n"
            spec_dir = self._make_spec(Path(tmp), overrides={"spec.md": text})
            joined = "\n".join(self._check(spec_dir, "pre", preset="prototype"))
            self.assertIn("「限制」", joined)
            self.assertIn("「目標」段是空的", joined)
            self.assertIn("「完成條件」段是空的", joined)

    def test_item1_missing_spec_md(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec_dir = self._make_spec(Path(tmp), overrides={"spec.md": None})
            self.assertEqual(self._check(spec_dir, "pre"), ["缺 spec.md"])

    def test_item2_every_condition_needs_a_method_with_text_after_colon(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = LITE_SPEC.replace("指令：`python -m unittest tests.test_export`", "跑測試") + ""
            bad = bad.replace("## 限制", "- FR-003：示範（使用者定）。\n  指令：   \n\n## 限制")
            spec_dir = self._make_spec(Path(tmp), overrides={"spec.md": bad})
            problems = self._check(spec_dir, "pre")
            self.assertEqual(len(problems), 2, problems)
            self.assertIn("FR-001", problems[0])
            self.assertIn("指令：", problems[1])

    def test_item2_accepts_half_width_colon_and_method_on_next_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            text = LITE_SPEC.replace("指令：`", "指令: `").replace(
                "  情境：開啟 App", "  情境：\n  開啟 App"
            )
            spec_dir = self._make_spec(Path(tmp), overrides={"spec.md": text})
            self.assertEqual(self._check(spec_dir, "pre"), [])

    def test_item3_scenario_required_only_when_quickstart_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            text = LITE_SPEC.replace(
                "- FR-002：在使用者按「匯出」時，產生 report.csv（拷問第 2 題）。\n  情境：開啟 App → 按「匯出」→ 看到 report.csv\n"
                "  多行步驟寫在縮排的下一行\n", ""
            )
            spec_dir = self._make_spec(Path(tmp), overrides={"spec.md": text})
            problems = self._check(spec_dir, "pre")
            self.assertEqual(len(problems), 1, problems)
            self.assertIn("情境：", problems[0])
            self.assertEqual(self._check(spec_dir, "pre", preset="prototype"), [])

    def test_item6_rejects_todo_and_tbd_placeholders(self):
        with tempfile.TemporaryDirectory() as tmp:
            text = LITE_SPEC.replace("匯出報表。", "匯出報表，格式TBD。").replace("加新套件", "加新套件 TODO")
            spec_dir = self._make_spec(Path(tmp), overrides={"spec.md": text})
            problems = self._check(spec_dir, "pre")
            self.assertEqual(len(problems), 2, problems)
            self.assertIn("TBD", problems[0])
            self.assertIn("TODO", problems[1])

    def test_pre_skips_decisions_and_tdd_red_but_post_checks_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad_decisions = LITE_DECISIONS.replace("| auto |", "| ask |")
            spec_dir = self._make_spec(
                Path(tmp), overrides={"decisions.md": bad_decisions, "tdd-red.md": None}
            )
            self.assertEqual(self._check(spec_dir, "pre"), [])
            joined = "\n".join(self._check(spec_dir, "post"))
            self.assertIn("tdd-red.md", joined)
            self.assertIn("ask", joined)
            self.assertEqual(len(self._check(spec_dir, "post", preset="prototype")), 1)

    def test_item4_decisions_is_optional(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec_dir = self._make_spec(Path(tmp), overrides={"decisions.md": None})
            self.assertEqual(self._check(spec_dir, "post"), [])

    def test_item4_requires_question_choice_category_and_why(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_format = (
                "| # | 問題 | 選擇 | 理由 | 在哪個階段發現 | 類別 |\n"
                "|---|---|---|---|---|---|\n"
                "| 1 | q | c | r | plan | auto |\n"
            )
            spec_dir = self._make_spec(Path(tmp), overrides={"decisions.md": old_format})
            problems = self._check(spec_dir, "post")
            self.assertEqual(len(problems), 1, problems)
            self.assertIn("為什麼", problems[0])

            empty_why = LITE_DECISIONS.replace("| 和舊版一致 |", "|  |")
            (spec_dir / "decisions.md").write_text(empty_why, encoding="utf-8")
            problems = self._check(spec_dir, "post")
            self.assertEqual(len(problems), 1, problems)
            self.assertIn("為什麼", problems[0])
            self.assertIn("檔名", problems[0])

    def test_item4_accepts_only_the_six_decision_categories(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec_dir = self._make_spec(Path(tmp))
            for old in ("ask", "A", "D"):
                table = LITE_DECISIONS.replace("| auto |", f"| {old} |")
                (spec_dir / "decisions.md").write_text(table, encoding="utf-8")
                problems = self._check(spec_dir, "post")
                self.assertEqual(len(problems), 1, (old, problems))
                self.assertIn("ask-later", problems[0])


class TestCheckSpecStandardFormat(unittest.TestCase):
    """conditions are FR-NNN / NFR-NNN, constraints CON-NNN with MUST and 因為; numbers do not repeat."""

    def _pre(self, spec_text):
        with tempfile.TemporaryDirectory() as tmp:
            spec_dir = make_lite_spec(Path(tmp), {"spec.md": spec_text})
            return check(spec_dir, config=load_preset("personal-app"), stage="pre")

    def test_nfr_and_half_width_colon_are_accepted(self):
        text = LITE_SPEC.replace(
            "## 限制", "- NFR-001: 在 1 萬筆資料下，匯出須在 2 秒內完成（Q1）。\n  指令：`python bench.py`\n\n## 限制"
        )
        self.assertEqual(self._pre(text), [])

    def test_empty_constraints_are_allowed(self):
        text = LITE_SPEC.split("## 限制")[0] + "## 限制\n"
        self.assertEqual(self._pre(text), [])

    def test_condition_without_number_says_how_to_fix(self):
        text = LITE_SPEC.replace("- FR-001：", "- ")
        problems = self._pre(text)
        self.assertEqual(len(problems), 1, problems)
        for piece in ("在跑匯出測試時", "FR-", "NFR-", "規格格式"):
            self.assertIn(piece, problems[0])

    def test_badly_formed_number_is_not_a_number(self):
        for bad in ("FR-1：", "FR001：", "FR-001 ", "CON-001："):
            problems = self._pre(LITE_SPEC.replace("FR-001：", bad, 1))
            self.assertEqual(len(problems), 1, (bad, problems))

    def test_old_format_spec_is_rejected_with_format_hint(self):
        old = (
            "## 目標\n匯出報表\n\n## 完成條件\n- 匯出成功。指令：`python -m unittest`\n"
            "- 情境：按匯出看到檔案\n\n## 限制\n- 不加新套件\n"
        )
        problems = self._pre(old)
        self.assertEqual(len(problems), 3, problems)
        self.assertTrue(all("規格格式" in problem for problem in problems), problems)

    def test_constraint_needs_con_number_must_and_because(self):
        cases = {
            "- 系統 MUST NOT 加新套件，因為要離線安裝（使用者定）\n": "CON-",
            "- CON-001：不加新套件，因為要離線安裝（使用者定）\n": "MUST",
            "- CON-001：系統 MUST NOT 加新套件（使用者定）\n": "因為",
        }
        for line, hint in cases.items():
            text = LITE_SPEC.split("## 限制")[0] + "## 限制\n" + line
            problems = self._pre(text)
            self.assertEqual(len(problems), 1, (line, problems))
            self.assertIn(hint, problems[0])
            self.assertIn("規格格式", problems[0])

    def test_numbers_do_not_repeat(self):
        text = LITE_SPEC.replace("FR-002：", "FR-001：") + "- CON-001：系統 MUST 用 UTF-8，因為 Windows 預設不是（使用者定）\n"
        problems = self._pre(text)
        self.assertEqual(len(problems), 2, problems)
        joined = "\n".join(problems)
        self.assertIn("重複", joined)
        self.assertIn("FR-001", joined)
        self.assertIn("CON-001", joined)

    def test_same_digits_in_different_kinds_are_fine(self):
        text = LITE_SPEC.replace("FR-002：", "NFR-001：")
        self.assertEqual(self._pre(text), [])


class TestBlackboxWarnings(unittest.TestCase):
    """ (a 情境 needs a file the blackbox tester cannot read) and (screens need sandbox L2):
 warnings printed before work starts; they never fail the check."""

    ROLES = ("- FR-003：在改崗位時，面板照著變（使用者定）。\n"
             "  情境：改 `.yunstack/roles.yaml` 的 reviewer_bugs → 重開面板看到新模型\n\n## 限制")

    def run_cli(self, spec_dir, stage):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with mock.patch.object(sys, "argv", ["check_spec.py", str(spec_dir), "--stage", stage]), \
                redirect_stdout(out), redirect_stderr(err):
            try:
                main()
            except SystemExit as exc:
                code = exc.code
        return SimpleNamespace(returncode=code, stdout=out.getvalue(), stderr=err.getvalue())

    def spec(self, tmp, text, acceptance="code", level="L2"):
        root = Path(tmp)
        (root / ".yunstack").mkdir(exist_ok=True)
        (root / ".yunstack" / "workflow.yaml").write_text(
            f"preset: personal-app\nreview:\n  acceptance: {acceptance}\ntesting:\n  sandbox_level: {level}\n",
            encoding="utf-8")
        return make_lite_spec(root, {"spec.md": text})

    def test_file_outside_read_allow_warns_with_number_and_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec_dir = self.spec(tmp, LITE_SPEC.replace("## 限制", self.ROLES))
            found = warnings(spec_dir, stage="pre")
            self.assertEqual(len(found), 1, found)
            self.assertIn("FR-003", found[0])
            self.assertIn(".yunstack/roles.yaml", found[0])
            self.assertEqual(check(spec_dir, stage="pre"), [])
            result = self.run_cli(spec_dir, "pre")
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn("[WARN]", result.stdout)
            self.assertIn("FR-003", result.stdout)

    def test_read_allow_spec_folder_and_written_setup_do_not_warn(self):
        cases = {
            "read_allow": self.ROLES.replace(".yunstack/roles.yaml", ".yunstack/workflow.yaml"),
            "spec folder": self.ROLES.replace(".yunstack/roles.yaml", "after.png"),
            "setup written": self.ROLES.replace("\n\n## 限制", "\n  前置：派工前把 roles.yaml 複製進規格資料夾\n\n## 限制"),
        }
        for name, condition in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                spec_dir = self.spec(tmp, LITE_SPEC.replace("## 限制", condition))
                self.assertEqual(warnings(spec_dir, stage="pre"), [])

    PARSE = "- FR-003：在使用者輸入指令時，解析管線語法並判斷結束碼（使用者定）。\n  指令：`python -m unittest tests.test_pipe`\n\n## 限制"

    def test_parsing_condition_without_unsupported_list_warns(self):
        with tempfile.TemporaryDirectory() as tmp:
            found = warnings(self.spec(tmp, LITE_SPEC.replace("## 限制", self.PARSE)), stage="pre")
            self.assertEqual(len(found), 1, found)
            self.assertIn("FR-003", found[0])
            self.assertIn("不支援", found[0])

    def test_parsing_condition_with_known_limits_does_not_warn(self):
        for limits in ("- CON-002：系統 MUST NOT 解析程序替換，因為不支援（使用者定）\n",
                       "- CON-002：系統 MUST 把少見語法列為已知限制，因為不追加剖析器（使用者定）\n"):
            with self.subTest(limits), tempfile.TemporaryDirectory() as tmp:
                text = LITE_SPEC.replace("## 限制", self.PARSE) + limits
                self.assertEqual(warnings(self.spec(tmp, text), stage="pre"), [])
            with tempfile.TemporaryDirectory() as tmp:  # the post stage never repeats pre reminders
                self.assertEqual(warnings(self.spec(tmp, LITE_SPEC.replace("## 限制", self.PARSE)), stage="post"), [])

    def test_numbers_and_commands_are_not_files(self):
        text = LITE_SPEC.replace("## 限制", "- FR-003：在 0.3 秒內回應 v2.1 版（使用者定）。\n  情境：連按 3 次，等 1.5 秒\n\n## 限制")
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(warnings(self.spec(tmp, text), stage="pre"), [])

    def test_dotted_names_are_read_whole(self):
        """Review round 1 #5: a dot inside the name cut it short (accounts.local) or hid it (docker-compose.override)."""
        for name in (".yunstack/accounts.local.yaml", "deploy/docker-compose.override.yml", "a.b.c.txt"):
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                spec_dir = self.spec(tmp, LITE_SPEC.replace("## 限制", self.ROLES.replace(".yunstack/roles.yaml", name)))
                (Path(tmp) / "a.b.c.txt").write_text("x\n", encoding="utf-8")  # a bare name counts when it is in the project
                found = warnings(spec_dir, stage="pre")
                self.assertEqual(len(found), 1, found)
                self.assertIn(f"提到 {name}：", found[0])

    def test_dot_dot_out_of_the_spec_folder_still_warns(self):
        """Review round 2 #4:../ paths that resolve outside the spec folder were taken for spec files."""
        for name in ("../../.yunstack/roles.yaml", "../002-other/spec.md", "./../002-other/spec.md",
                     "specs/001-demo/../002-other/spec.md"):
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                spec_dir = self.spec(tmp, LITE_SPEC.replace("## 限制", self.ROLES.replace(".yunstack/roles.yaml", name)))
                (Path(tmp) / "specs" / "002-other").mkdir()
                (Path(tmp) / "specs" / "002-other" / "spec.md").write_text("x\n", encoding="utf-8")
                (Path(tmp) / ".yunstack" / "roles.yaml").write_text("roles: {}\n", encoding="utf-8")  # every target exists
                found = warnings(spec_dir, stage="pre")
                self.assertEqual(len(found), 1, found)

    def test_dot_dot_back_into_the_spec_folder_does_not_warn(self):
        with tempfile.TemporaryDirectory() as tmp:
            text = LITE_SPEC.replace("## 限制", self.ROLES.replace(".yunstack/roles.yaml", "../001-demo/after.png"))
            self.assertEqual(warnings(self.spec(tmp, text), stage="pre"), [])

    def test_spec_folder_file_written_from_the_project_root_does_not_warn(self):
        with tempfile.TemporaryDirectory() as tmp:
            text = LITE_SPEC.replace("## 限制", self.ROLES.replace(".yunstack/roles.yaml", "specs/001-demo/after.png"))
            spec_dir = self.spec(tmp, text)
            self.assertEqual(spec_dir.name, "001-demo")
            self.assertEqual(warnings(spec_dir, stage="pre"), [])

    def test_sentence_end_and_versions_are_not_part_of_a_name(self):
        text = self.ROLES.replace("改 `.yunstack/roles.yaml` 的", "改 .yunstack/roles.yaml. 然後 v1.2.3 與 1.5.x 的")
        with tempfile.TemporaryDirectory() as tmp:
            found = warnings(self.spec(tmp, LITE_SPEC.replace("## 限制", text)), stage="pre")
            self.assertEqual(len(found), 1, found)
            self.assertIn("提到 .yunstack/roles.yaml：", found[0])

    def test_screen_scenario_with_result_below_l2_warns(self):
        for acceptance in ("result", "both"):
            for level in ("L0", "L1"):
                with self.subTest(acceptance=acceptance, level=level), tempfile.TemporaryDirectory() as tmp:
                    spec_dir = self.spec(tmp, LITE_SPEC, acceptance, level)  # 按「匯出」
                    for stage in ("pre", "post"):
                        found = [w for w in warnings(spec_dir, stage=stage) if "sandbox_level" in w]
                        self.assertEqual(len(found), 1, found)
                        self.assertIn(level, found[0])
                        self.assertIn("畫面", found[0])

    def test_no_warning_at_l2_for_code_or_without_screens(self):
        no_screen = LITE_SPEC.replace("開啟 App → 按「匯出」→ 看到 report.csv", "跑 export 指令 → 結束碼 0")
        for text, acceptance, level in ((LITE_SPEC, "result", "L2"), (LITE_SPEC, "code", "L1"), (no_screen, "result", "L1")):
            with self.subTest(acceptance=acceptance, level=level), tempfile.TemporaryDirectory() as tmp:
                found = warnings(self.spec(tmp, text, acceptance, level), stage="post")
                self.assertEqual([w for w in found if "sandbox_level" in w], [])

    def test_cli_post_prints_the_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec_dir = self.spec(tmp, LITE_SPEC, "result", "L1")
            result = self.run_cli(spec_dir, "post")
            self.assertIn("[WARN]", result.stdout)
            self.assertIn("sandbox_level", result.stdout)


class TestCheckSpecProof(unittest.TestCase):
    """Post stage: every condition has evidence or 「待人工驗收」, read from proof.md."""

    def _post(self, overrides=None, preset="personal-app", stage="post", **cfg_changes):
        with tempfile.TemporaryDirectory() as tmp:
            spec_dir = make_lite_spec(Path(tmp), overrides)
            cfg = load_preset(preset)
            for module, value in cfg_changes.items():
                cfg["modules"][module] = value
            return check(spec_dir, config=cfg, stage=stage)

    def test_good_proof_passes(self):
        self.assertEqual(self._post(), [])

    def test_missing_proof_md_fails_only_when_proof_module_is_on(self):
        problems = self._post({"proof.md": None})
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("proof.md", problems[0])
        self.assertEqual(self._post({"proof.md": None}, proof=False), [])

    def test_pre_stage_ignores_proof(self):
        self.assertEqual(self._post({"proof.md": None}, stage="pre"), [])

    def test_each_condition_needs_an_entry(self):
        only_first = LITE_PROOF.split("## FR-002")[0]
        problems = self._post({"proof.md": only_first})
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("FR-002", problems[0])
        self.assertIn("report.csv", problems[0])  # the condition's first line is shown

    def test_empty_entry_counts_as_no_evidence(self):
        problems = self._post({"proof.md": LITE_PROOF.split("## FR-002")[0] + "## FR-002\n\n"})
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("FR-002", problems[0])

    def test_command_condition_fails_on_non_zero_exit_code(self):
        problems = self._post({"proof.md": LITE_PROOF.replace("結束碼：0", "結束碼：1")})
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("FR-001", problems[0])
        self.assertIn("結束碼 1", problems[0])

    def test_command_condition_needs_an_exit_code(self):
        problems = self._post({"proof.md": LITE_PROOF.replace("- 結束碼：0\n", "")})
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("結束碼", problems[0])

    def test_command_condition_cannot_be_unverified_or_left_to_a_human(self):
        for mark in ("- 未驗證", "- 待人工驗收：這台沒有資料庫"):
            problems = self._post({"proof.md": LITE_PROOF.replace("- 結束碼：0", mark)})
            self.assertEqual(len(problems), 1, (mark, problems))
            self.assertIn("FR-001", problems[0])

    def test_command_in_proof_must_be_the_spec_command(self):
        problems = self._post({"proof.md": LITE_PROOF.replace("tests.test_export`", "tests`")})
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("python -m unittest tests.test_export", problems[0])

    def test_scenario_may_be_left_to_a_human(self):
        manual = LITE_PROOF.split("## FR-002")[0] + "## FR-002\n- 待人工驗收：要真機\n"
        self.assertEqual(self._post({"proof.md": manual, "after.png": None}), [])

    def test_missing_screenshot_is_flagged(self):
        problems = self._post({"after.png": None})
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("after.png", problems[0])


def _git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), "-c", "core.quotepath=off", *args],
        check=True, capture_output=True, text=True, encoding="utf-8",
    ).stdout


# AGENTS.md and app.py committed on main, feat/demo checked out
COMMITTED = {"files": {"AGENTS.md": "# 索引\n", "app.py": "print(1)\n"}, "feature": "feat/demo"}


class TestCheckSpecWorkflowDocs(TemplateRepoCase):
    """Post stage: a feature branch carries no workflow documents."""

    template = COMMITTED

    def setUp(self):
        super().setUp()
        self.spec_dir = make_lite_spec(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def _post(self, base="main"):
        cfg = load_preset("personal-app")
        cfg["git"]["main_branch"] = base
        cfg["git"]["workflow_docs"].append("docs/需求決定.md")  # a project adds its own
        return check(self.spec_dir, config=cfg, stage="post")

    def test_code_and_own_spec_folder_are_fine(self):
        (self.root / "app.py").write_text("print(2)\n", encoding="utf-8")
        (self.root / "new_module.py").write_text("x = 1\n", encoding="utf-8")
        self.assertEqual(self._post(), [])
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "feature")
        self.assertEqual(self._post(), [])

    def test_flags_workflow_documents_committed_or_not(self):
        (self.root / "AGENTS.md").write_text("# 索引\n- 新規則\n", encoding="utf-8")
        (self.root / ".yunstack").mkdir()
        (self.root / ".yunstack" / "roles.yaml").write_text("roles: {}\n", encoding="utf-8")
        (self.root / "docs").mkdir()
        (self.root / "docs" / "需求決定.md").write_text("# 需求\n", encoding="utf-8")
        _git(self.root, "add", "docs")
        _git(self.root, "commit", "-q", "-m", "mixed in")
        other = self.root / "specs" / "002-other"
        other.mkdir()
        (other / "spec.md").write_text("## 目標\n", encoding="utf-8")
        joined = "\n".join(self._post())
        for path in ("AGENTS.md", ".yunstack/roles.yaml", "docs/需求決定.md", "specs/002-other/spec.md"):
            self.assertIn(path, joined)
        self.assertNotIn("001-demo", joined)

    def test_renamed_workflow_document_is_flagged(self):
        """ 's sibling: git's rename detection used to hide the old name of a renamed document."""
        _git(self.root, "mv", "AGENTS.md", "notes.md")
        _git(self.root, "commit", "-q", "-m", "rename")
        self.assertIn("AGENTS.md", "\n".join(self._post()))

    def test_working_on_the_base_branch_itself_is_not_a_feature_branch(self):
        _git(self.root, "checkout", "-q", "main")
        (self.root / "AGENTS.md").write_text("# 索引\n- 主 session 改的\n", encoding="utf-8")
        self.assertEqual(self._post(), [])

    def test_missing_base_fails_loudly(self):
        problems = self._post(base="trunk")
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("trunk", problems[0])

    def test_stacked_branch_compares_with_given_base(self):
        """on a branch stacked on another feature branch, --base names the lower branch."""
        lower = self.root / "specs" / "000-lower"
        lower.mkdir()
        (lower / "spec.md").write_text("## 目標\n", encoding="utf-8")
        _git(self.root, "add", "specs/000-lower")
        _git(self.root, "commit", "-q", "-m", "lower branch work")
        lower_branch = _git(self.root, "branch", "--show-current").strip()
        _git(self.root, "checkout", "-q", "-b", "upper")
        (self.root / "app.py").write_text("print(3)\n", encoding="utf-8")
        self.assertIn("specs/000-lower/spec.md", "\n".join(self._post()))
        cfg = load_preset("personal-app")
        self.assertEqual(check(self.spec_dir, config=cfg, stage="post", base=lower_branch), [])

    def test_untracked_folder_in_info_exclude_is_not_a_change(self):
        """a local-only folder listed in .git/info/exclude is neither in the diff nor in the code version."""
        from tools.check_spec import _branch_changes
        from tools.run_checks import verification_tree_id
        before = verification_tree_id(self.root)
        preview = self.root / "docs" / "preview"
        preview.mkdir(parents=True)
        (preview / "page.html").write_text("<p>draft</p>\n", encoding="utf-8")
        self.assertIn("docs/preview/page.html", _branch_changes(self.root, "main"))
        with open(self.root / ".git" / "info" / "exclude", "a", encoding="utf-8") as handle:
            handle.write("\ndocs/preview/\n")
        self.assertNotIn("docs/preview/page.html", _branch_changes(self.root, "main"))
        self.assertEqual(verification_tree_id(self.root), before)

    def test_missing_base_fails_even_with_workflow_docs_off(self):
        cfg = load_preset("personal-app")
        cfg["git"]["workflow_docs"] = []
        problems = check(self.spec_dir, config=cfg, stage="post", base="no-such-branch")
        self.assertTrue(any("no-such-branch" in p for p in problems), problems)

    def test_missing_git_on_feature_branch_is_treated_as_not_in_git(self):
        from tools.check_spec import _branch_changes

        (self.root / "app.py").write_text("print(2)\n", encoding="utf-8")
        _git(self.root, "commit", "-qam", "ahead of main")

        # 1. git absent from PATH (shutil.which returns None): must not treat repo as in git
        with mock.patch("shutil.which", return_value=None), \
             mock.patch("tools.git_cmd.subprocess.run", side_effect=FileNotFoundError("git")):
            git_ctx: dict = {}
            self.assertIsNone(_branch_changes(self.root, "main", git_ctx))
            self.assertFalse(git_ctx.get("in_git"))
            self.assertEqual(self._post(base="main"), [])
            self.assertEqual(self._post(base="trunk"), [])

        # 2. git binary fails to execute (FileNotFoundError / PermissionError) during merge-base: must return None
        for err in (FileNotFoundError("git"), PermissionError("git")):
            with self.subTest(err=type(err).__name__), \
                 mock.patch("tools.git_cmd.subprocess.run", side_effect=err):
                git_ctx2: dict = {}
                self.assertIsNone(_branch_changes(self.root, "main", git_ctx2))
                self.assertEqual(self._post(base="main"), [])

        # 3. Abnormal input: corrupted .git/HEAD while git is missing must not crash or misreport
        (self.root / ".git" / "HEAD").write_text("not a valid head\n", encoding="utf-8")
        with mock.patch("shutil.which", return_value=None), \
             mock.patch("tools.git_cmd.subprocess.run", side_effect=FileNotFoundError("git")):
            self.assertIsNone(_branch_changes(self.root, "main", {}))
            self.assertEqual(self._post(base="main"), [])


class TestStaleCommits(TemplateRepoCase):
    """commits that review.md and proof.md cite must be in HEAD's history (a rebase drops them)."""

    template = COMMITTED

    def setUp(self):
        super().setUp()
        self.spec_dir = make_lite_spec(self.root)
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "spec")
        self.head = _git(self.root, "rev-parse", "--short", "HEAD").strip()

    def tearDown(self):
        self._tmp.cleanup()

    def _post(self):
        cfg = load_preset("personal-app")
        cfg["git"]["workflow_docs"] = []
        return check(self.spec_dir, config=cfg, stage="post")

    def write_review(self, commit, fixed):
        (self.spec_dir / "review.md").write_text(
            f"## 第 1 輪（{commit}）\n審查等級：lite\n\n### 根因掃描（第 1 輪）\n\n- app.py:1：不用修：唯一呼叫處\n\n{REVIEW_HEAD}"
            f"| 1 | reviewer_bugs | important | 正確性 | `app.py:1` | 少判斷 | 已修 {fixed} |\n", encoding="utf-8")

    def test_commits_on_the_branch_pass(self):
        self.write_review(self.head, self.head)
        self.assertEqual(self._post(), [])

    def test_commit_left_behind_by_a_rebase_is_listed_with_its_file(self):
        (self.root / "app.py").write_text("print(2)\n", encoding="utf-8")
        _git(self.root, "commit", "-qam", "fix")
        fix = _git(self.root, "rev-parse", "--short", "HEAD").strip()
        self.write_review(self.head, fix)
        (self.spec_dir / "proof.md").write_text(LITE_PROOF + f"\n修在 {fix}\n", encoding="utf-8")
        _git(self.root, "reset", "-q", "--hard", self.head)  # the fix commit is no longer on the branch
        self.write_review(self.head, fix)
        (self.spec_dir / "proof.md").write_text(LITE_PROOF + f"\n修在 {fix}\n", encoding="utf-8")
        problems = self._post()
        self.assertEqual(len(problems), 1, problems)
        for piece in (fix, "review.md", "proof.md", "HEAD"):
            self.assertIn(piece, problems[0])

    def test_unknown_commit_is_listed(self):
        self.write_review("abc1234", self.head)
        problems = self._post()
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("abc1234", problems[0])

    def test_hashes_inside_output_blocks_and_plain_numbers_are_not_commits(self):
        self.write_review(self.head, self.head)
        (self.spec_dir / "proof.md").write_text(
            LITE_PROOF + "\n```text\nobject deadbeef1234 at 0x7f\n```\n共 1234567 個 token\n", encoding="utf-8")
        self.assertEqual(self._post(), [])

    def test_uuids_and_hex_quoted_in_a_finding_are_not_commits(self):
        """Review round 1 #6: a UUID's pieces, or hex a finding quotes in its 說明, were taken for stale commits."""
        (self.spec_dir / "review.md").write_text(
            f"## 第 1 輪（{self.head}）\n審查等級：lite\n\n### 根因掃描（第 1 輪）\n\n- app.py:1：不用修：唯一呼叫處\n\n{REVIEW_HEAD}"
            "| 1 | reviewer_bugs | important | 正確性 | `app.py:1` | UUID 片段（550e8400）、['446655440000'] 被當 commit"
            f" | 已修 {self.head} |\n", encoding="utf-8")
        (self.spec_dir / "proof.md").write_text(
            LITE_PROOF + "\n請求 id 550e8400-e29b-41d4-a716-446655440000 照樣回 200\n", encoding="utf-8")
        self.assertEqual(self._post(), [])

    def test_upper_case_commits_are_checked_too(self):
        for cited in ("ABC1234", "（ABC1234）", "DEADBEE1"):
            with self.subTest(cited=cited):
                self.write_review(self.head, cited)
                problems = self._post()
                self.assertEqual(len(problems), 1, problems)
                self.assertIn(cited.strip("（）"), problems[0])
        self.write_review(self.head.upper(), self.head.upper())
        self.assertEqual(self._post(), [])

    def test_unknown_commit_in_the_handled_column_and_round_heading_are_both_found(self):
        self.write_review("abc1234", "已修 def5678")
        joined = "\n".join(self._post())
        for token in ("abc1234", "def5678"):
            self.assertIn(token, joined)

    def test_review_without_a_table_header_still_checks_its_headings(self):
        (self.spec_dir / "review.md").write_text("## 第 1 輪（abc1234）\n沒有表格\n", encoding="utf-8")
        self.assertTrue(any("abc1234" in p for p in self._post()))

    def test_without_git_nothing_is_flagged_and_nothing_crashes(self):
        self.write_review("abc1234", self.head)
        with mock.patch("tools.git_cmd.subprocess.run", side_effect=FileNotFoundError("git")):
            self.assertEqual(self._post(), [])


class TestCollectProof(unittest.TestCase):
    """--collect runs every 指令： condition and writes its entry; other entries stay as written."""

    def test_collect_then_fix_then_pass(self):
        spec_text = (
            "## 目標\n示範\n\n## 完成條件\n"
            "- FR-001：會打招呼（使用者定）。\n  指令：`python -c \"print('hello')\"`\n"
            "- FR-002：答案對（使用者定）。\n  指令：`python answer.py`\n"
            "- NFR-001：真機上按下按鈕 0.1 秒內震動（使用者定）。\n  情境：按下按鈕\n\n## 限制\n"
        )
        manual = "# 證據\n\n## NFR-001 震動\n- 待人工驗收：要真機\n"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "answer.py").write_text("import sys\nprint('wrong')\nsys.exit(1)\n", encoding="utf-8")
            spec_dir = make_lite_spec(root, {"spec.md": spec_text, "proof.md": manual, "after.png": None})
            cfg = load_preset("personal-app")

            results = collect_proof(spec_dir, root)
            self.assertEqual([(n, code) for n, _, code in results], [("FR-001", 0), ("FR-002", 1)])
            proof = (spec_dir / "proof.md").read_text(encoding="utf-8")
            for piece in ("hello", "wrong", "結束碼：1", "待人工驗收：要真機", "python answer.py"):
                self.assertIn(piece, proof)
            problems = check(spec_dir, config=cfg, stage="post")
            self.assertEqual(len(problems), 1, problems)
            self.assertIn("FR-002", problems[0])

            (root / "answer.py").write_text("print('right')\n", encoding="utf-8")
            collect_proof(spec_dir, root)
            self.assertEqual(check(spec_dir, config=cfg, stage="post"), [])
            self.assertIn("待人工驗收：要真機", (spec_dir / "proof.md").read_text(encoding="utf-8"))

    def test_numbered_conditions_do_not_repeat_the_number_in_headings(self):
        spec_text = (
            "## 目標\n示範\n\n## 完成條件\n1. FR-001：會打招呼。指令：`python -c \"print(1)\"`\n"
            "2) FR-002：情境：看到 1\n\n## 限制\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec_dir = make_lite_spec(root, {"spec.md": spec_text, "proof.md": None, "after.png": None})
            collect_proof(spec_dir, root)
            proof = (spec_dir / "proof.md").read_text(encoding="utf-8")
        self.assertIn("## FR-001：會打招呼。", proof)
        self.assertNotIn("## 1.", proof)

    def test_old_numbered_entries_are_not_evidence(self):
        """A proof.md written before has 「## 1」 headings: they do not count for."""
        spec_text = "## 目標\n示範\n\n## 完成條件\n- FR-001：會打招呼（使用者定）。\n  情境：看到 hello\n\n## 限制\n"
        with tempfile.TemporaryDirectory() as tmp:
            spec_dir = make_lite_spec(
                Path(tmp), {"spec.md": spec_text, "proof.md": "## 1\n- 待人工驗收：舊格式\n", "after.png": None}
            )
            problems = check(spec_dir, config=load_preset("personal-app"), stage="post")
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("FR-001", problems[0])

    def test_manual_block_in_a_command_entry_survives_collect(self):
        """hand-written evidence between <!-- manual --> markers stays when the command reruns."""
        spec_text = "## 目標\n示範\n\n## 完成條件\n- FR-001：會打招呼（使用者定）。\n  指令：`python -c \"print(1)\"`\n\n## 限制\n"
        proof = ("# 證據\n\n## FR-001：會打招呼（使用者定）。\n- 指令：`old`\n- 結束碼：0\n"
                 "<!-- manual -->\n- 瀏覽器：打開首頁看到招呼，截圖 shots/hello.png\n<!-- /manual -->\n")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec_dir = make_lite_spec(root, {"spec.md": spec_text, "proof.md": proof, "after.png": None})
            collect_proof(spec_dir, root)
            collect_proof(spec_dir, root)  # twice: the block is kept once, not doubled
            text = (spec_dir / "proof.md").read_text(encoding="utf-8")
        self.assertEqual(text.count("瀏覽器：打開首頁看到招呼"), 1, text)
        self.assertIn("<!-- /manual -->", text)
        self.assertNotIn("`old`", text)

    def test_restamp_marks_redone_manual_evidence_with_current_code(self):
        """--restamp replaces an old 程式版本 line instead of deleting it by hand."""
        from tests.git_repo import make_repo
        spec_text = "## 目標\n示範\n\n## 完成條件\n- FR-001：看得到（使用者定）。\n  情境：打開看到 X\n\n## 限制\n"
        proof = "# 證據\n\n## FR-001：看得到（使用者定）。\n- 程式版本：" + "0" * 40 + "\n- 改後：看到 X\n"
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"CI": ""}):
            root = make_repo(Path(tmp) / "p", files={"app.py": "1\n"})
            spec_dir = make_lite_spec(root, {"spec.md": spec_text, "proof.md": proof, "after.png": None})
            from tools.run_checks import verification_tree_id
            tree = verification_tree_id(root)
            collect_proof(spec_dir, root, restamp={"FR-001"})
            text = (spec_dir / "proof.md").read_text(encoding="utf-8")
        self.assertIn(f"程式版本：{tree}", text)
        self.assertNotIn("0" * 40, text)
        self.assertIn("改後：看到 X", text)

    def test_manual_marker_inside_command_output_is_not_copied_out(self):
        spec_text = "## 目標\n示範\n\n## 完成條件\n- FR-001：印標記（使用者定）。\n  指令：`python emit.py`\n\n## 限制\n"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "emit.py").write_text("print('<!-- manual -->x<!-- /manual -->')\n", encoding="utf-8")
            spec_dir = make_lite_spec(root, {"spec.md": spec_text, "proof.md": None, "after.png": None})
            for _ in range(3):
                collect_proof(spec_dir, root)
            text = (spec_dir / "proof.md").read_text(encoding="utf-8")
        self.assertEqual(text.count("<!-- manual -->x<!-- /manual -->"), 1, text)

    def test_fenced_text_inside_a_manual_block_survives_collect(self):
        spec_text = "## 目標\n示範\n\n## 完成條件\n- FR-001：會打招呼（使用者定）。\n  指令：`python -c \"print(1)\"`\n\n## 限制\n"
        proof = ("# 證據\n\n## FR-001：會打招呼（使用者定）。\n<!-- manual -->\n```text\nconsole: hello\n```\n"
                 "<!-- /manual -->\n")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec_dir = make_lite_spec(root, {"spec.md": spec_text, "proof.md": proof, "after.png": None})
            collect_proof(spec_dir, root)
            collect_proof(spec_dir, root)
            text = (spec_dir / "proof.md").read_text(encoding="utf-8")
        self.assertEqual(text.count("console: hello"), 1, text)

    def test_restamp_refuses_a_number_without_manual_evidence(self):
        spec_text = "## 目標\n示範\n\n## 完成條件\n- FR-001：看得到（使用者定）。\n  情境：打開看到 X\n\n## 限制\n"
        proof = "# 證據\n\n## FR-001：看得到（使用者定）。\n- 改後：看到 X\n"
        with tempfile.TemporaryDirectory() as tmp:
            spec_dir = make_lite_spec(Path(tmp), {"spec.md": spec_text, "proof.md": proof, "after.png": None})
            with self.assertRaisesRegex(ValueError, "FR-999"):
                collect_proof(spec_dir, Path(tmp), restamp={"FR-999"})
            self.assertEqual((spec_dir / "proof.md").read_text(encoding="utf-8"), proof)

    def test_restamp_replaces_a_half_width_colon_stamp_too(self):
        from tests.git_repo import make_repo
        spec_text = "## 目標\n示範\n\n## 完成條件\n- FR-001：看得到（使用者定）。\n  情境：打開看到 X\n\n## 限制\n"
        proof = "# 證據\n\n## FR-001：看得到（使用者定）。\n  - 程式版本: " + "0" * 40 + "\n- 改後：看到 X\n"
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"CI": ""}):
            root = make_repo(Path(tmp) / "p", files={"app.py": "1\n"})
            spec_dir = make_lite_spec(root, {"spec.md": spec_text, "proof.md": proof, "after.png": None})
            collect_proof(spec_dir, root, restamp={"FR-001"})
            text = (spec_dir / "proof.md").read_text(encoding="utf-8")
        self.assertNotIn("0" * 40, text)
        self.assertEqual(text.count("程式版本"), 1, text)

    def test_collect_refuses_a_spec_without_numbers(self):
        spec_text = "## 目標\n示範\n\n## 完成條件\n- 會打招呼。指令：`python -c \"print(1)\"`\n\n## 限制\n"
        with tempfile.TemporaryDirectory() as tmp:
            spec_dir = make_lite_spec(Path(tmp), {"spec.md": spec_text, "proof.md": None, "after.png": None})
            with self.assertRaisesRegex(ValueError, "規格格式"):
                collect_proof(spec_dir, Path(tmp))
            self.assertFalse((spec_dir / "proof.md").exists())


class TestCheckSpecCli(unittest.TestCase):
    def test_typo_in_workflow_fails_instead_of_running_lite(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec_dir = make_lite_spec(Path(tmp))
            write_typo_workflow(Path(tmp))
            result = subprocess.run(
                [sys.executable, str(REPO / "tools" / "check_spec.py"), str(spec_dir), "--stage", "pre"],
                capture_output=True, text=True, encoding="utf-8",
            )
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("[FAIL]", result.stdout)
        self.assertIn("review.acceptance", result.stdout)


class TestCheckSpecSources(unittest.TestCase):
    """every FR/NFR/CON names its source in brackets; 「Claude 加」 needs 「使用者同意 <日期>」."""

    def _pre(self, spec_text, stage="pre"):
        with tempfile.TemporaryDirectory() as tmp:
            spec_dir = make_lite_spec(Path(tmp), {"spec.md": spec_text})
            return check(spec_dir, config=load_preset("personal-app"), stage=stage)

    def _sources(self, ending):
        """Problems when 's first line ends with `ending` (it has no other source)."""
        return self._pre(LITE_SPEC.replace("（拷問第 2 題）。", ending, 1))

    def assertMissing(self, ending):
        problems = self._sources(ending)
        self.assertEqual(len(problems), 1, (ending, problems))
        self.assertIn("FR-002", problems[0])
        self.assertIn("來源", problems[0])

    def assertUnasked(self, ending):
        problems = self._sources(ending)
        self.assertEqual(len(problems), 1, (ending, problems))
        self.assertIn("FR-002", problems[0])
        self.assertIn("使用者同意", problems[0])

    def test_every_kind_of_source_passes(self):
        for source in ("（使用者定）", "（拷問第 3 題）", "（原型第 2 輪使用者定）", "（Q2）", "（憲法）",
                       "（Claude 加，使用者同意 2026-12-12）", "（Claude 提、使用者同意）"):
            self.assertEqual(self._sources(source + "。"), [], source)
            self.assertEqual(self._sources(source), [], source + " without 。")

    def test_missing_source_names_every_number(self):
        text = LITE_SPEC.replace("（使用者定）。", "。", 1).replace("（拷問第 2 題）。", "。").replace(
            "因為要能離線安裝（使用者定）", "因為要能離線安裝")
        problems = self._pre(text)
        self.assertEqual(len(problems), 1, problems)
        for piece in ("FR-001", "FR-002", "CON-001", "來源", "全形括號"):
            self.assertIn(piece, problems[0])

    def test_post_stage_checks_sources_too(self):
        self.assertEqual(len(self._pre(LITE_SPEC.replace("（拷問第 2 題）", ""), stage="post")), 1)

    def test_bracket_without_a_source_word_is_not_a_source(self):
        for bracket in ("（例：NFR-001）", "（見下方）", "（1）", "（）"):
            self.assertMissing(bracket + "。")

    def test_only_the_last_full_width_bracket_of_the_first_line_is_the_source(self):
        """ after review round 3: the source is that one bracket; earlier brackets and later lines are text."""
        self.assertMissing("（使用者定）會產生檔案。")            # a bracket mid-sentence
        self.assertMissing("（使用者定）（見下方）。")            # the last bracket names no source
        self.assertEqual(self._sources("（見下方）（使用者定）。"), [])
        self.assertMissing("（使用者定）。另見說明")               # text after the 。
        self.assertMissing("（使用者定）。。")
        self.assertMissing("。\n  多行的第二行（使用者定）")     # a source on the next line does not count
        self.assertEqual(self._sources("（使用者定）。  "), [])  # trailing spaces are not text

    def test_half_width_brackets_are_never_the_source(self):
        for ending in ("(使用者定)。", "(Q26)", "（Q1)", "(Q1）。", "（使用者定）(註)。"):
            self.assertMissing(ending)
        # half-width brackets inside the full-width source are just text
        self.assertEqual(self._sources("（使用者定，見 (a) 與 1) 2) 條列）。"), [])
        self.assertEqual(self._sources("（Claude 加：支援 1) CSV，使用者同意 2026-12-12）。"), [])

    def test_brackets_ending_in_a_number_close_the_source(self):
        """Review round 3: 「（65）」「上限 2）」 were taken as list markers and lost."""
        for ending in ("（Q64、65）。", "（使用者定，上限 2）。", "（使用者定（上限 2））。", "（拷問第 2 題）。",
                       "（Claude 加，使用者同意 2026-12-12）。"):
            self.assertEqual(self._sources(ending), [], ending)
        for ending in ("（Claude 加：上限 2）。", "（Claude 加（上限 2））。", "（使用者定）（Claude 加：步驟 1）2））。"):
            self.assertUnasked(ending)

    def test_full_width_list_markers_inside_the_source_are_counted_as_brackets(self):
        """No guessing at list markers: a lone 「1）」 inside the source is a closing bracket like any other."""
        self.assertMissing("（Claude 加：1）CSV，使用者同意 2026-12-12）。")  # two 「）」, one 「（」: unmatched
        self.assertEqual(self._sources("（使用者定：（1）CSV（2）JSON）。"), [])

    def test_nested_brackets_belong_to_the_source(self):
        """Review round 1 (r3): a bracket inside the source bracket is part of it."""
        self.assertEqual(self._sources("（使用者定（含 CSV 格式））。"), [])
        self.assertUnasked("（拷問第 2 題，Claude 加：補檢核（含 JSON 格式））。")
        self.assertEqual(self._sources("（Claude 加：補檢核（含 JSON 格式），使用者同意 2026-12-12）。"), [])

    def test_unmatched_brackets_are_no_source_and_do_not_crash(self):
        for ending in ("（使用者定。", "使用者定）。", "（見（使用者定。", "（使用者定））。", "）。", "（"):
            self.assertMissing(ending)
        self.assertEqual(self._sources("（見（使用者定）。"), [])  # the unmatched 「（見」 lies outside the source

    def test_claude_addition_outside_the_source_is_not_checked(self):
        """「Claude 加」 in running text or an earlier bracket is reviewer_spec's, not the program's."""
        self.assertEqual(self._sources("（Claude 加）會產生檔案（使用者定）。"), [])
        text = ("狀態：「Claude 加」已由使用者回覆。\n\n"
                + LITE_SPEC.replace("產生正確的報表（使用者定）", "標「Claude 加」的要問過（使用者定）"))
        self.assertEqual(self._pre(text), [])

    def test_unasked_claude_addition_fails_and_lists_numbers(self):
        text = (LITE_SPEC.replace("（使用者定）。", "（Claude 加）。", 1)
                .replace("因為要能離線安裝（使用者定）", "因為要能離線安裝（Q26，Claude 加：理由）"))
        problems = self._pre(text)
        self.assertEqual(len(problems), 1, problems)
        for piece in ("FR-001", "CON-001", "Claude 加", "使用者同意"):
            self.assertIn(piece, problems[0])
        self.assertNotIn("FR-002", problems[0])

    def test_claude_addition_needs_a_date(self):
        for bad in ("（Claude 加，使用者同意）。", "（Claude 加，使用者同意 昨天）。", "（Claude加）。"):
            self.assertUnasked(bad)

    def test_brackets_inside_backticks_are_code(self):
        self.assertEqual(self._sources("（使用者定 `x)` 與 `y（` 與 `z）`）。"), [])
        self.assertMissing("`（Q1）`。")
        self.assertMissing("（使用者定）`x`。")  # code after the bracket: it is not the last thing on the line
        self.assertUnasked("（使用者定）（Claude 加：`a)` 補檢核）。")
        self.assertEqual(self._sources("`（Claude 加）` 輸出（使用者定）。"), [])

    def test_unnumbered_lines_are_reported_once_by_format_check_not_again_here(self):
        problems = self._pre(LITE_SPEC.replace("- FR-001：", "- ").replace("（使用者定）。指令", "。指令"))
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("規格格式", problems[0])


class TestCheckSpecSourcesMerged(TemplateRepoCase):
    """a spec already merged into git.main_branch is not checked for sources."""

    def setUp(self):
        super().setUp()
        self.no_source = LITE_SPEC.replace("（拷問第 2 題）", "")

    def tearDown(self):
        self._tmp.cleanup()

    def _pre(self, spec_dir, base="main"):
        cfg = load_preset("personal-app")
        cfg["git"]["main_branch"] = base
        return check(spec_dir, config=cfg, project_root=self.root, stage="pre")

    def test_merged_spec_is_skipped_new_spec_is_checked(self):
        old = make_lite_spec(self.root, {"spec.md": self.no_source}, name="001-old")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "001-old merged")
        _git(self.root, "checkout", "-q", "-b", "feat/new")
        new = make_lite_spec(self.root, {"spec.md": self.no_source}, name="002-new")
        self.assertEqual(self._pre(old), [])
        self.assertEqual(len(self._pre(new)), 1)
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "002-new on its branch")
        self.assertEqual(len(self._pre(new)), 1, "committed on the feature branch is not merged")

    def test_spec_written_on_main_then_changed_on_its_branch_is_checked(self):
        """fix3: spec.md on main is not "merged" when the branch has commits on the spec main lacks."""
        spec = make_lite_spec(self.root, {"spec.md": self.no_source}, name="003-early")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "003-early written on main")
        _git(self.root, "checkout", "-q", "-b", "feat/003")
        (spec / "spec.md").write_text(self.no_source + "\n", encoding="utf-8")
        _git(self.root, "commit", "-q", "-am", "003-early changed on its branch")
        self.assertEqual(len(self._pre(spec)), 1)

    def test_merged_spec_in_a_project_inside_a_git_subfolder(self):
        """Review round 1 (r5): the project root is a subfolder of the git repository."""
        project = self.root / "apps" / "demo"
        old = make_lite_spec(project, {"spec.md": self.no_source}, name="001-old")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "001-old merged")
        _git(self.root, "checkout", "-q", "-b", "feat/new")
        cfg = load_preset("personal-app")
        self.assertEqual(check(old, config=cfg, project_root=project, stage="pre"), [])

    def test_no_git_installed_counts_as_not_merged(self):
        old = make_lite_spec(self.root, {"spec.md": self.no_source}, name="001-old")
        cfg = load_preset("personal-app")
        with mock.patch("tools.git_cmd.subprocess.run", side_effect=FileNotFoundError("git")):
            self.assertEqual(len(check(old, config=cfg, project_root=self.root, stage="pre")), 1)
            # post: the check treats it as no git repository too, instead of raising
            fixed = make_lite_spec(self.root, name="002-fixed")
            self.assertEqual(check(fixed, config=cfg, project_root=self.root, stage="post"), [])

    def test_unknown_base_or_no_git_still_checks(self):
        old = make_lite_spec(self.root, {"spec.md": self.no_source}, name="001-old")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "001-old merged")
        self.assertEqual(len(self._pre(old, base="trunk")), 1)
        with tempfile.TemporaryDirectory() as tmp:
            spec_dir = make_lite_spec(Path(tmp), {"spec.md": self.no_source})
            self.assertEqual(len(check(spec_dir, config=load_preset("personal-app"), stage="pre")), 1)

    def test_uncommitted_edit_or_untracked_file_is_not_merged(self):
        old = make_lite_spec(self.root, {"spec.md": self.no_source}, name="001-old")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "001-old merged")
        self.assertEqual(self._pre(old), [])
        # Uncommitted modification to spec.md (including unasked Claude 加)
        unasked = LITE_SPEC.replace("（拷問第 2 題）", "（Claude 加）")
        (old / "spec.md").write_text(unasked, encoding="utf-8")
        problems = self._pre(old)
        self.assertTrue(any("Claude 加" in p for p in problems), problems)
        _git(self.root, "checkout", "--", "specs/001-old/spec.md")
        self.assertEqual(self._pre(old), [])
        # Untracked file inside spec folder
        (old / "notes.md").write_text("untracked\n", encoding="utf-8")
        self.assertEqual(len(self._pre(old)), 1)

    def test_draft_spec_committed_on_main_is_not_merged(self):
        import json
        draft = self.root / "specs" / "005-draft"
        draft.mkdir(parents=True)
        unasked = LITE_SPEC.replace("（拷問第 2 題）", "（Claude 加）")
        (draft / "spec.md").write_text(unasked, encoding="utf-8")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "005-draft on main")
        problems = self._pre(draft)
        self.assertTrue(any("Claude 加" in p for p in problems), problems)
        # Even with proof.md committed, state.json saying status != done means not merged
        (draft / "proof.md").write_text(LITE_PROOF, encoding="utf-8")
        (self.root / ".yunstack").mkdir(exist_ok=True)
        state_file = self.root / ".yunstack" / "state.json"
        state_file.write_text(json.dumps({
            "specs": [{"id": "005-draft", "status": "todo", "depends_on": []}],
        }), encoding="utf-8")
        _git(self.root, "add", "specs/005-draft/proof.md")
        _git(self.root, "commit", "-q", "-m", "add proof while still todo")
        problems = self._pre(draft)
        self.assertTrue(any("Claude 加" in p for p in problems), problems)
        # Once state.json marks it done and folder is clean, it counts as merged
        state_file.write_text(json.dumps({
            "specs": [{"id": "005-draft", "status": "done", "depends_on": []}],
        }), encoding="utf-8")
        self.assertEqual(self._pre(draft), [])



class TestUnreadableSpecFiles(unittest.TestCase):
    """Review round 1 (r2): a spec file that is not UTF-8 (or not a file) is a problem naming it, not a Traceback."""

    BIG5 = "## 目標\n不是 UTF-8\n".encode("big5")

    def test_every_spec_file_not_utf8_is_named(self):
        for name in ("spec.md", "review.md", "proof.md", "decisions.md", "tdd-red.md"):
            with tempfile.TemporaryDirectory() as tmp:
                spec_dir = make_lite_spec(Path(tmp), {name: self.BIG5})
                problems = check(spec_dir, config=load_preset("personal-app"), stage="post")
                self.assertEqual(len(problems), 1, (name, problems))
                self.assertIn(name, problems[0])
                self.assertIn("UTF-8", problems[0])

    def test_folder_where_a_file_should_be(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec_dir = make_lite_spec(Path(tmp))
            (spec_dir / "review.md").mkdir()
            problems = check(spec_dir, config=load_preset("personal-app"), stage="post")
            self.assertEqual(len(problems), 1, problems)
            self.assertIn("review.md", problems[0])

    def run_cli(self, *args):
        """check_spec's main() in this process (argv, exit code, stdout, stderr), without starting another Python."""
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with mock.patch.object(sys, "argv", ["check_spec.py", *args]), redirect_stdout(out), redirect_stderr(err):
            try:
                main()
            except SystemExit as exc:
                code = exc.code
        return SimpleNamespace(returncode=code, stdout=out.getvalue(), stderr=err.getvalue())

    def test_cli_stage_post_and_collect_fail_without_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec_dir = make_lite_spec(Path(tmp), {"review.md": self.BIG5})
            result = self.run_cli(str(spec_dir), "--stage", "post")
            self.assertEqual(result.returncode, 1)
            self.assertIn("review.md", result.stdout)
            self.assertNotIn("Traceback", result.stderr)
            (spec_dir / "proof.md").write_bytes(self.BIG5)
            result = self.run_cli(str(spec_dir), "--collect")
            self.assertEqual(result.returncode, 1)
            self.assertIn("proof.md", result.stdout)
            self.assertNotIn("Traceback", result.stderr)


REVIEW_HEAD = "| 輪次 | 崗位 | 等級 | 類別 | 位置 | 說明 | 處理 |\n|---|---|---|---|---|---|---|\n"
SCAN_1 = "### 根因掃描（第 1 輪）\n\n- app.py:12：已修 abc1234\n- export.py:40：不用修：已先檢查空值\n\n"


class TestCheckSpecReview(unittest.TestCase):
    """Post stage: every important finding in review.md was fixed or closed with a reason."""

    def _post(self, review, stage="post"):
        with tempfile.TemporaryDirectory() as tmp:
            spec_dir = make_lite_spec(Path(tmp), {"review.md": review})
            return check(spec_dir, config=load_preset("personal-app"), stage=stage)

    def test_no_review_file_is_fine(self):
        self.assertEqual(self._post(None), [])

    def test_handled_findings_pass(self):
        review = (
            "審查等級：lite\n\n" + SCAN_1 + REVIEW_HEAD
            + "| 1 | reviewer_bugs | important | 正確性 | `app.py:12` | 少判斷空值 | 已修 abc1234 |\n"
            + "| 1 | reviewer_bugs | important | 正確性 | app.py:30-34 | 誤報？ | 關掉：呼叫端已檢查 |\n"
            + "| 1 | reviewer_spec | nit | 違反規則 | app.py:3 | 名稱可更清楚 | |\n"
            + "| 1 | reviewer_bugs | pre-existing | 正確性 | old.py:9 | 舊 bug | |\n"
        )
        self.assertEqual(self._post(review), [])

    def test_open_important_finding_fails(self):
        review = REVIEW_HEAD + "| 2 | reviewer_security | important | 安全 | app.py:5 | 寫死金鑰 | |\n"
        problems = self._post(review)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("處理", problems[0])
        self.assertIn("app.py:5", problems[0])

    def test_handling_must_say_fixed_or_closed_with_reason(self):
        for bad in ("看過了", "關掉", "關掉：", "已修"):
            review = REVIEW_HEAD + f"| 1 | reviewer_bugs | important | 正確性 | app.py:5 | x | {bad} |\n"
            self.assertEqual(len(self._post(review)), 1, bad)

    def test_a_table_per_round_is_read_as_one_table(self):
        """a later round's own table repeats the header; it is a header, not a finding."""
        review = (
            "## 第 2 輪（def5678）\n審查等級：lite（修正輪）\n\n" + REVIEW_HEAD
            + "| 2 | reviewer_spec | nit | 規格不過 | app.py:7 | 截圖舊 | |\n\n"
            + "## 第 1 輪（abc1234）\n審查等級：lite\n\n" + REVIEW_HEAD
            + "| 1 | reviewer_spec | nit | 規格不過 | app.py:3 | 證據缺 | |\n"
        )
        self.assertEqual(self._post(review), [])

    def test_unknown_severity_location_or_header_fails(self):
        self.assertTrue(self._post(REVIEW_HEAD + "| 1 | reviewer_bugs | Important | 邏輯 | app.py:5 | x | |\n"))
        self.assertTrue(self._post(REVIEW_HEAD + "| 1 | reviewer_bugs | nit | 正確性 | app.py | x | |\n"))
        self.assertTrue(self._post("| 輪次 | 等級 | 說明 |\n|---|---|---|\n| 1 | nit | x |\n"))

    def test_spec_axis_rows_name_numbers_that_exist(self):
        """the Spec axis matches conditions by FR/NFR number; a number spec.md lacks is a mistake."""
        good = SCAN_1 + REVIEW_HEAD + "| 1 | reviewer_spec | important | 規格不過 | spec.md:5 | FR-002 不過：截圖是舊版 | 已修 abc1234 |\n"
        self.assertEqual(self._post(good), [])
        bad = SCAN_1 + REVIEW_HEAD + "| 1 | reviewer_spec | important | 規格不過 | spec.md:5 | NFR-009 不過：太慢 | 已修 abc1234 |\n"
        problems = self._post(bad)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("NFR-009", problems[0])

    def test_pre_stage_ignores_review(self):
        self.assertEqual(self._post(REVIEW_HEAD + "| 1 | reviewer_bugs | important | 正確性 | a.py:1 | x | |\n", stage="pre"), [])


class TestCheckSpecStopLoss(unittest.TestCase):
    """root-cause scans for fixed importants, and 「轉待辦」 only after a convergence round and never for the stops."""

    FIXED = "| 1 | reviewer_bugs | important | 正確性 | app.py:12 | 少判斷空值 | 已修 abc1234 |\n"
    CONVERGED = "## 第 2 輪（abc1234）\n審查等級：lite（收斂輪）\n\n### 根因掃描（第 2 輪）\n\n- app.py:1：不用修：唯一入口\n\n"

    def _post(self, review, config=None):
        with tempfile.TemporaryDirectory() as tmp:
            spec_dir = make_lite_spec(Path(tmp), {"review.md": review})
            return check(spec_dir, config=config or load_preset("personal-app"), stage="post")

    def todo_row(self, role="reviewer_bugs", category="正確性", location="app.py:9", handling="轉待辦：下一份規格改串流"):
        return f"| 2 | {role} | important | {category} | {location} | 大檔案很慢 | {handling} |\n"

    def test_fixed_important_without_scan_fails_naming_round_and_finding(self):
        problems = self._post(REVIEW_HEAD + self.FIXED)
        self.assertEqual(len(problems), 1, problems)
        for piece in ("根因掃描", "第 1 輪", "app.py:12"):
            self.assertIn(piece, problems[0])

    def test_scan_section_needs_a_fixed_form_line(self):
        for body in ("", "都看過了\n", "- app.py:12 已修 abc1234\n", "- app.py:12：修好了\n", "- 已修 abc1234\n"):
            review = "### 根因掃描（第 1 輪）\n\n" + body + "\n" + REVIEW_HEAD + self.FIXED
            self.assertEqual(len(self._post(review)), 1, body)

    def test_scan_under_another_name_or_round_does_not_count(self):
        for heading in ("### 根因（第 1 輪）", "### 根因掃描（第 2 輪）", "## 根因掃描", "根因掃描（第 1 輪）"):
            review = f"{heading}\n\n- app.py:12：已修 abc1234\n\n" + REVIEW_HEAD + self.FIXED
            self.assertEqual(len(self._post(review)), 1, heading)

    def test_closed_or_minor_findings_need_no_scan(self):
        review = REVIEW_HEAD + (
            "| 1 | reviewer_bugs | important | 正確性 | app.py:3 | 誤報 | 關掉：呼叫端已檢查 |\n"
            "| 1 | reviewer_bugs | nit | 正確性 | app.py:4 | 名稱 | 已修 abc1234 |\n")
        self.assertEqual(self._post(review), [])

    def test_convergence_round_needs_its_scan(self):
        review = "## 第 2 輪（abc1234）\n審查等級：lite（收斂輪）\n\n" + REVIEW_HEAD
        problems = self._post(review)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("根因掃描（第 2 輪）", problems[0])

    def test_todo_after_convergence_counts_as_handled(self):
        self.assertEqual(self._post(self.CONVERGED + REVIEW_HEAD + self.todo_row()), [])

    def test_todo_without_convergence_round_fails(self):
        problems = self._post(REVIEW_HEAD + self.todo_row())
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("收斂輪", problems[0])

    def test_todo_without_text_is_not_handled(self):
        problems = self._post(self.CONVERGED + REVIEW_HEAD + self.todo_row(handling="轉待辦："))
        self.assertEqual(len(problems), 1, problems)

    def test_each_stop_condition_alone_blocks_a_todo(self):
        rows = {
            "reviewer_security": self.todo_row(role="reviewer_security"),
            "類別「安全」": self.todo_row(category="安全"),
            "review.sensitive_paths": self.todo_row(location="install.sh:3"),
        }
        for reason, row in rows.items():
            problems = self._post(self.CONVERGED + REVIEW_HEAD + row)
            self.assertEqual(len(problems), 1, (reason, problems))
            self.assertIn(reason, problems[0])
            self.assertIn("轉待辦", problems[0])

    def test_project_sensitive_paths_block_a_todo(self):
        config = load_preset("personal-app")
        config["review"]["sensitive_paths"] = [*config["review"]["sensitive_paths"], "hooks/*"]
        self.assertEqual(len(self._post(self.CONVERGED + REVIEW_HEAD + self.todo_row(location="hooks/a.py:1"), config)), 1)
        self.assertEqual(self._post(self.CONVERGED + REVIEW_HEAD + self.todo_row(location="tools/a.py:1"), config), [])

    def test_sensitive_location_written_other_ways_still_blocks_a_todo(self):
        config = load_preset("personal-app")
        config["review"]["sensitive_paths"] = [*config["review"]["sensitive_paths"], "hooks/safety_guard.py"]
        for location in ("hooks\\safety_guard.py:10", "./install.sh:1", "tools/a.py:2、hooks/safety_guard.py:10",
                         "`./hooks/safety_guard.py:3-9`", "`hooks/safety_guard.py`:10", "hooks/safety_guard.py:10:5"):
            problems = self._post(self.CONVERGED + REVIEW_HEAD + self.todo_row(location=location), config)
            self.assertEqual(len(problems), 1, (location, problems))
            self.assertIn("review.sensitive_paths", problems[0])


class TestProjectFlag(unittest.TestCase):
    """--project DIR: the spec folder is read relative to that project, as review_plan --project does."""

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with mock.patch.object(sys, "argv", ["check_spec.py", *args]), redirect_stdout(out), redirect_stderr(err):
            try:
                main()
            except SystemExit as exc:
                code = exc.code
        return SimpleNamespace(returncode=code, stdout=out.getvalue(), stderr=err.getvalue())

    def test_spec_relative_to_the_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_lite_spec(Path(tmp))
            for args in (["--project", tmp], [f"--project={tmp}"]):
                result = self.run_cli("specs/001-demo", "--stage", "pre", *args)
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertIn("通過", result.stdout)

    def test_project_before_the_spec_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_lite_spec(Path(tmp))
            for args in (["--project", tmp, "specs/001-demo", "--stage", "pre"],
                         [f"--project={tmp}", "--stage", "pre", "specs/001-demo"]):
                result = self.run_cli(*args)
                self.assertEqual(result.returncode, 0, (args, result.stdout))
                self.assertIn("通過", result.stdout)

    def test_stage_and_preset_written_with_equals(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_lite_spec(Path(tmp))
            (Path(tmp) / "specs/001-demo/proof.md").unlink(missing_ok=True)
            result = self.run_cli(f"--project={tmp}", "--stage=pre", "specs/001-demo")
            self.assertEqual(result.returncode, 0, result.stdout)
            result = self.run_cli(f"--project={tmp}", "--stage=later", "specs/001-demo")
            self.assertEqual(result.returncode, 2, result.stdout)

    def test_project_without_a_value_fails(self):
        for args in (["--project"], ["--project="]):
            result = self.run_cli("specs/001-demo", "--stage", "pre", *args)
            self.assertEqual(result.returncode, 2, result.stdout)
            self.assertIn("--project", result.stdout)

    def test_preset_without_a_value_fails_before_checking(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_lite_spec(Path(tmp))
            for args in (["--preset"], ["--preset="], ["--preset", "--stage", "pre"]):
                with self.subTest(args=args):
                    result = self.run_cli("specs/001-demo", f"--project={tmp}", *args)
                    self.assertEqual(result.returncode, 2, result.stdout)
                    self.assertIn("--preset", result.stdout)
                    self.assertIn("preset 名稱", result.stdout)
                    self.assertNotIn("[OK]", result.stdout)

    def test_missing_project_folder_fails_without_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_cli("specs/001-demo", "--stage", "post", "--project", str(Path(tmp) / "nosuch"))
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertIn("[FAIL]", result.stdout)
            self.assertNotIn("Traceback", result.stderr)


class TestCommandLine(unittest.TestCase):
    """The shared flag rule: a bad command line is exit 2 and nothing is checked or collected."""

    def test_bad_command_lines_exit_2(self):
        assert_bad_inputs(self, "check_spec.py", bad_cases(
            ("--project", "--stage", "--preset", "--base", "--restamp"), "--collect", switches=("--collect", "--selftest"),
            prefix=["specs/001-demo"]))

    def test_restamp_without_collect_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec_dir = make_lite_spec(Path(tmp))
            for extra in (["--restamp", "FR-001"], ["--collect", "--restamp", ","]):
                with self.subTest(extra=extra):
                    result = run_tool("check_spec.py", str(spec_dir), *extra, cwd=Path(tmp))
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertIn("--restamp", result.stdout)

    def test_without_a_spec_folder_or_with_two(self):
        for argv, needle in ((["--stage", "pre"], "規格資料夾"), (["specs/a", "specs/b"], "specs/b")):
            with self.subTest(argv=argv), tempfile.TemporaryDirectory() as tmp:
                result = run_tool("check_spec.py", *argv, cwd=Path(tmp))
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertIn(needle, result.stdout)

    def test_help_prints_the_usage(self):
        for argv in ([], ["-h"], ["specs/001-demo", "--help"]):
            with self.subTest(argv=argv):
                result = run_tool("check_spec.py", *argv)
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertTrue(result.stdout.startswith("Config-driven mechanical spec checker."), result.stdout)


class TestFullChecks(TemplateRepoCase):
    """local post fails until run_checks.py (every check, untimed since) passed on these very files; CI is not held."""

    template = COMMITTED

    def setUp(self):
        super().setUp()
        self.spec_dir = make_lite_spec(self.root)
        (self.root / ".gitignore").write_text(".yunstack/state/\n", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def _post(self, ci=None):
        cfg = load_preset("personal-app")
        cfg["verification"]["checks"] = ['python -c "pass"']
        env = {key: value for key, value in os.environ.items() if key != "CI"}
        if ci:
            env["CI"] = ci
        with mock.patch.dict(os.environ, env, clear=True):
            return [p for p in check(self.spec_dir, config=cfg, stage="post") if "run_checks.py" in p]

    def test_post_fails_until_the_full_checks_passed_on_these_files(self):
        found = self._post()
        self.assertEqual(len(found), 1, found)
        self.assertNotIn("perf_budget", found[0])  # untimed
        record_full_green(self.root, working_tree_id(self.root))
        self.assertEqual(self._post(), [])
        (self.root / "app.py").write_text("print(3)\n", encoding="utf-8")
        self.assertEqual(len(self._post()), 1)

    def test_post_ignores_evidence_updates_after_full_green(self):
        from tools.run_checks import verification_tree_id
        record_full_green(self.root, verification_tree_id(self.root))
        self.assertEqual(self._post(), [])
        # Editing proof.md / review.md / tdd-red.md / decisions.md keeps full-green valid
        (self.spec_dir / "proof.md").write_text(LITE_PROOF + "\n", encoding="utf-8")
        (self.spec_dir / "tdd-red.md").write_text("## R2\nfail\n", encoding="utf-8")
        (self.spec_dir / "decisions.md").write_text(LITE_DECISIONS + "\n", encoding="utf-8")
        self.assertEqual(self._post(), [])
        # Editing code invalidates full-green
        (self.root / "app.py").write_text("print(99)\n", encoding="utf-8")
        self.assertEqual(len(self._post()), 1)

    def test_ci_is_not_held(self):
        self.assertEqual(self._post(ci="true"), [])

    def test_without_checks_there_is_nothing_to_run(self):
        cfg = load_preset("personal-app")
        with mock.patch.dict(os.environ, {"CI": ""}):
            self.assertEqual([p for p in check(self.spec_dir, config=cfg, stage="post") if "run_checks.py" in p], [])


class TestMissingTests(TemplateRepoCase):
    """a tools/*.py or hooks/*.py the branch adds or changes needs tests/test_<same name>.py."""

    template = COMMITTED

    def setUp(self):
        super().setUp()
        self.spec_dir = make_lite_spec(self.root)
        for name in ("tools/old.py", "tools/__init__.py", "tests/test_old.py"):
            (self.root / name).parent.mkdir(exist_ok=True)
            (self.root / name).write_text("x = 1\n", encoding="utf-8")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "base files")
        _git(self.root, "branch", "-f", "main")

    def tearDown(self):
        self._tmp.cleanup()

    def _missing(self):
        return [p for p in check(self.spec_dir, config=load_preset("personal-app"), stage="post") if "測試檔" in p]

    def test_new_or_changed_program_without_test_file_fails_and_is_listed(self):
        (self.root / "tools" / "new_tool.py").write_text("x = 1\n", encoding="utf-8")
        (self.root / "hooks").mkdir()
        (self.root / "hooks" / "guard.py").write_text("x = 1\n", encoding="utf-8")
        _git(self.root, "add", "hooks/guard.py")
        _git(self.root, "commit", "-q", "-m", "hook")
        found = self._missing()
        self.assertEqual(len(found), 1, found)
        self.assertIn("tools/new_tool.py", found[0])
        self.assertIn("hooks/guard.py", found[0])
        (self.root / "tests" / "test_new_tool.py").write_text("x = 1\n", encoding="utf-8")
        (self.root / "tests" / "test_guard.py").write_text("x = 1\n", encoding="utf-8")
        self.assertEqual(self._missing(), [])

    def test_changed_program_with_test_file_init_and_deleted_files_pass(self):
        (self.root / "tools" / "old.py").write_text("x = 2\n", encoding="utf-8")
        (self.root / "tools" / "__init__.py").write_text("# pkg\n", encoding="utf-8")
        (self.root / "app.py").write_text("print(5)\n", encoding="utf-8")
        self.assertEqual(self._missing(), [])
        (self.root / "tests" / "test_old.py").unlink()
        (self.root / "tools" / "old.py").unlink()
        self.assertEqual(self._missing(), [])


class TestCollectOnceAndMask(unittest.TestCase):
    """one command written by several conditions runs once; home and temp folders are masked in proof.md."""

    def test_same_command_runs_once_and_the_others_share_it(self):
        spec_text = (
            "## 目標\n示範\n\n## 完成條件\n"
            "- FR-001：甲（使用者定）。\n  指令：`python -c \"print(1)\"`\n"
            "- FR-002：乙（使用者定）。\n  指令：`python -c \"print(1)\"`\n\n## 限制\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            spec_dir = make_lite_spec(Path(tmp), {"spec.md": spec_text, "proof.md": None, "after.png": None})
            with mock.patch("tools.check_spec._run_command", return_value=(0, "1")) as run:
                results = collect_proof(spec_dir, Path(tmp))
            self.assertEqual(run.call_count, 1)
            self.assertEqual([(n, code) for n, _, code in results], [("FR-001", 0), ("FR-002", 0)])
            proof = (spec_dir / "proof.md").read_text(encoding="utf-8")
            self.assertIn("和 FR-001 同一個指令", proof)
            problems = check(spec_dir, config=load_preset("personal-app"), stage="post")
            self.assertEqual([p for p in problems if "FR-00" in p], [])

    def test_home_and_temp_folders_are_masked(self):
        spec_text = (
            "## 目標\n示範\n\n## 完成條件\n"
            "- FR-001：甲（使用者定）。\n  指令：`python -c \"print(1)\"`\n\n## 限制\n"
        )
        home, temp = str(Path.home()), tempfile.gettempdir()
        tail = f"{temp}{os.sep}x.py:3\n{home}{os.sep}proj\\a.py\n{Path(home).as_posix()}/b.py"
        with tempfile.TemporaryDirectory() as tmp:
            spec_dir = make_lite_spec(Path(tmp), {"spec.md": spec_text, "proof.md": None, "after.png": None})
            with mock.patch("tools.check_spec._run_command", return_value=(0, tail)):
                collect_proof(spec_dir, Path(tmp))
            proof = (spec_dir / "proof.md").read_text(encoding="utf-8")
        self.assertNotIn(home, proof)
        self.assertNotIn(Path(home).as_posix(), proof)
        self.assertIn("<暫存>", proof)
        self.assertIn("~", proof)


class TestPreWarnings(unittest.TestCase):
    """reminders before work starts; never a failure."""

    def spec(self, tmp, conditions, decisions_doc=None):
        root = Path(tmp)
        if decisions_doc is not None:
            (root / "docs").mkdir(exist_ok=True)
            (root / "docs" / "需求決定.md").write_text(decisions_doc, encoding="utf-8")
        text = "## 目標\n示範\n\n## 完成條件\n" + "".join(conditions) + "\n## 限制\n"
        return make_lite_spec(root, {"spec.md": text, "proof.md": None, "after.png": None})

    def warn(self, spec_dir):
        cfg = load_preset("personal-app")
        cfg["testing"]["quickstart_required"] = False  # these specs have no 情境
        self.assertEqual(check(spec_dir, config=cfg, stage="pre"), [])  # reminders never fail the check
        return warnings(spec_dir, config=cfg, stage="pre")

    @staticmethod
    def cond(number, command):
        return f"- FR-{number:03d}：條件（使用者定）。\n  指令：`{command}`\n"

    def test_more_than_15_conditions_suggests_splitting(self):
        with tempfile.TemporaryDirectory() as tmp:
            found = self.warn(self.spec(tmp, [self.cond(n, f"python -c \"print({n})\"") for n in range(1, 17)]))
        self.assertEqual(len(found), 1, found)
        self.assertIn("16", found[0])
        self.assertIn("拆", found[0])
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self.warn(self.spec(tmp, [self.cond(n, "python -m unittest tests.test_a") for n in range(1, 16)])), [])

    def test_two_whole_suite_commands_suggest_single_modules(self):
        whole = [self.cond(1, "python -m unittest discover -s tests"), self.cond(2, "python tools/parallel_unittest.py tests"),
                 self.cond(3, "python -m unittest discover -s tests -k only_this")]
        with tempfile.TemporaryDirectory() as tmp:
            found = self.warn(self.spec(tmp, whole))
        self.assertEqual(len(found), 1, found)
        self.assertIn("FR-001", found[0])
        self.assertIn("FR-002", found[0])
        self.assertNotIn("FR-003", found[0])
        self.assertIn("單一測試模組", found[0])
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self.warn(self.spec(tmp, whole[:1] + whole[2:])), [])

    def test_grep_that_must_print_nothing(self):
        conditions = ["- FR-001：程式裡沒有 print（使用者定）。\n  指令：`git grep -n print tools/`（沒有輸出）\n",
                      "- FR-002：有 main（使用者定）。\n  指令：`grep -n main app.py`\n"]
        with tempfile.TemporaryDirectory() as tmp:
            found = self.warn(self.spec(tmp, conditions))
        self.assertEqual(len(found), 1, found)
        self.assertIn("FR-001", found[0])
        self.assertIn("結束碼", found[0])

    def test_command_naming_a_workflow_document(self):
        conditions = [self.cond(1, "python tools/lint_context.py AGENTS.md"), self.cond(2, "python tools/x.py .claude/settings.json"),
                      self.cond(3, "python tools/lint_context.py docs/MY_AGENTS.md")]
        with tempfile.TemporaryDirectory() as tmp:
            found = self.warn(self.spec(tmp, conditions))
        self.assertEqual(len(found), 2, found)
        self.assertIn("FR-001", found[0])
        self.assertIn("AGENTS.md", found[0])
        self.assertIn("情境", found[0])
        self.assertIn("FR-002", found[1])

    def test_q_number_missing_from_the_decisions_doc(self):
        conditions = ["- FR-001：甲（Q1）。\n  指令：`python -c \"print(1)\"`\n",
                      "- FR-002：乙（Q999；使用者定）。\n  指令：`python -c \"print(2)\"`\n",
                      "- FR-003：丙（Q10）。\n  指令：`python -c \"print(3)\"`\n"]
        with tempfile.TemporaryDirectory() as tmp:
            found = self.warn(self.spec(tmp, conditions, decisions_doc="**Q1 第一題**\n**Q100 別題**\n"))
        self.assertEqual(len(found), 1, found)
        self.assertIn("FR-002", found[0])
        self.assertIn("Q999", found[0])
        self.assertIn("FR-003", found[0])
        self.assertIn("Q10", found[0])
        self.assertIn("docs/需求決定.md", found[0])


class TestReviewCategories(unittest.TestCase):
    """a review.md category outside the review Skill's fixed list fails post."""

    def _post(self, category):
        review = ("| 輪次 | 崗位 | 等級 | 類別 | 位置 | 說明 | 處理 |\n|---|---|---|---|---|---|---|\n"
                  f"| 1 | bugs | nit | {category} | app.py:3 | 小事 | |\n")
        with tempfile.TemporaryDirectory() as tmp:
            spec_dir = make_lite_spec(Path(tmp), {"review.md": review})
            return check(spec_dir, config=load_preset("personal-app"), stage="post")

    def test_category_outside_the_list_fails_and_is_listed(self):
        found = self._post("亂寫的類別")
        self.assertEqual(len(found), 1, found)
        self.assertIn("亂寫的類別", found[0])
        self.assertEqual(self._post("邊界條件"), [])

    def test_review_skill_lists_every_category(self):
        skill = (REPO / "skills" / "review" / "SKILL.md").read_text(encoding="utf-8")
        for category in REVIEW_CATEGORIES:
            self.assertIn(category, skill)


class TestQuotedLabelIsNotAMethod(unittest.TestCase):
    """ implement: a condition that names `指令：` or `情境：` in backticks is talking about the label;
 its own method is the unquoted one (of read 「是整套測試（」 as their command)."""

    CONDITION = ("- FR-009：`check_spec --stage pre` 遇到 2 條以上的 `指令：` 是整套測試（`unittest discover`）時，"
                 "應改成合併後的 `情境：`。\n  指令：`python -m unittest tests.test_check_spec`")

    def test_quoted_label_is_skipped_for_the_real_command(self):
        self.assertEqual(condition_command(self.CONDITION), "python -m unittest tests.test_check_spec")

    def test_quoted_scenario_label_is_not_a_scenario(self):
        self.assertIsNone(SCENARIO_RE.search(self.CONDITION))



class TestMissingAndUnreadableSpec(unittest.TestCase):
    """: a folder without spec.md, an unreadable spec.md, a label only in backticks."""

    def test_pre_on_a_folder_without_spec_md_fails_without_traceback(self):
        result = subprocess.run([sys.executable, "tools/check_spec.py", "specs/nonexistent-000", "--stage", "pre"],
                                cwd=REPO, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("[FAIL]", result.stdout)
        self.assertNotIn("Traceback", result.stderr)

    def test_warnings_on_a_missing_or_non_utf8_spec_md_are_left_to_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec_dir = make_lite_spec(Path(tmp), {"spec.md": None})
            self.assertEqual(warnings(spec_dir, config=load_preset("personal-app"), stage="pre"), [])
            (spec_dir / "spec.md").write_bytes(b"\xff\xfe\x00bad")
            self.assertEqual(warnings(spec_dir, config=load_preset("personal-app"), stage="pre"), [])
            self.assertTrue(check(spec_dir, config=load_preset("personal-app"), stage="pre"))

    def test_label_only_in_backticks_is_no_method(self):
        condition = "- FR-001：檢查 `指令：` 格式（使用者定）。\n"
        text = LITE_SPEC.replace(
            "- FR-001：在跑匯出測試時，產生正確的報表（使用者定）。\n  指令：`python -m unittest tests.test_export`\n",
            condition)
        self.assertIsNone(condition_command(condition))
        with tempfile.TemporaryDirectory() as tmp:
            spec_dir = make_lite_spec(Path(tmp), {"spec.md": text})
            problems = check(spec_dir, config=load_preset("personal-app"), stage="pre")
        self.assertTrue(any("缺驗法" in p and "FR-001" in p for p in problems), problems)


class TestFileMentions(unittest.TestCase):
    """ file names in a 情境, found without a backtracking regular expression (SonarCloud S8786)."""

    def test_names_and_non_names(self):
        text = ("看到 report.csv。改 .yunstack/roles.yaml 與 accounts.local.yaml. 再看 ./a/b.md、"
                "../x/y.txt；不是檔：0.3、v2.1、/abs/z.md、a//b.md、foo.abcdefghij、dir/")
        self.assertEqual(file_mentions(text), ["report.csv", ".yunstack/roles.yaml", "accounts.local.yaml",
                                               "./a/b.md", "../x/y.txt"])

    def test_long_input_is_fast(self):
        import time
        started = time.perf_counter()
        file_mentions("a." * 50_000 + "1")
        self.assertLess(time.perf_counter() - started, 1)


class TestProtectedPathsPost(TemplateRepoCase):
    """check_spec --stage post blocks feature branch edits to safety_hooks.protected_paths
 when the rule is not off in the current mode."""

    template = {"commit": True}

    def test_protected_path_edit_blocked_unless_rule_off_in_current_mode(self):
        import json
        _git(self.root, "checkout", "-q", "-b", "feat/005-prot")
        spec = make_lite_spec(self.root, name="005-prot")
        (self.root / ".env").write_text("SECRET=1\n", encoding="utf-8")
        (self.root / "secrets").mkdir()
        (self.root / "secrets" / "key.txt").write_text("k\n", encoding="utf-8")
        cfg = load_preset("personal-app")
        cfg["verification"]["checks"] = []
        cfg["safety_hooks"]["protected_paths"] = [".env", "secrets"]
        problems = check(spec, config=cfg, project_root=self.root, stage="post")
        self.assertTrue(any(".env" in p and "protected_paths" in p for p in problems), problems)
        self.assertTrue(any("secrets/key.txt" in p and "protected_paths" in p for p in problems), problems)

        cfg["safety_hooks"]["rules"]["protected_paths"] = {"default": "off", "sleep": "block"}
        self.assertEqual(check(spec, config=cfg, project_root=self.root, stage="post"), [])
        (self.root / ".yunstack").mkdir(exist_ok=True)
        (self.root / ".yunstack" / "state.json").write_text(json.dumps({"mode": {"name": "sleep"}}), encoding="utf-8")
        problems = check(spec, config=cfg, project_root=self.root, stage="post")
        self.assertTrue(any(".env" in p for p in problems), problems)


class TestPostMergeMarker(unittest.TestCase):
    """proof.md supports 「合併後驗證」 on 情境 conditions and rejects it on 指令 conditions."""

    def test_scenario_allows_post_merge_marker_and_command_rejects_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            proof_ok = (
                "# 證據\n\n"
                "## FR-001 測試\n"
                "- 指令：`python -m unittest tests.test_export`\n"
                "- 結束碼：0\n\n"
                "## FR-002 主幹驗證\n"
                "- 合併後驗證：合併後由主 session 在主幹補 roles.yaml 再執行 --roles\n"
            )
            spec = make_lite_spec(Path(tmp), {"proof.md": proof_ok})
            self.assertEqual(check(spec, config=load_preset("personal-app"), stage="post"), [])

            # Empty reason rejected
            proof_empty = proof_ok.replace("合併後由主 session 在主幹補 roles.yaml 再執行 --roles", "")
            (spec / "proof.md").write_text(proof_empty, encoding="utf-8")
            self.assertTrue(any("合併後驗證" in p for p in check(spec, config=load_preset("personal-app"), stage="post")))

            # Command condition cannot use 合併後驗證
            proof_bad_cmd = (
                "# 證據\n\n"
                "## FR-001 測試\n"
                "- 指令：`python -m unittest tests.test_export`\n"
                "- 合併後驗證：不能用在指令條件\n\n"
                "## FR-002 主幹驗證\n"
                "- 合併後驗證：合併後由主 session 驗\n"
            )
            (spec / "proof.md").write_text(proof_bad_cmd, encoding="utf-8")
            problems = check(spec, config=load_preset("personal-app"), stage="post")
            self.assertTrue(any("指令條件" in p and "合併後驗證" in p for p in problems), problems)


class TestSkippedTestsBlocked(unittest.TestCase):
    """Both --collect and --stage post reject skipped tests as passing evidence."""

    def test_post_rejects_skipped_in_proof_and_allows_zero_skipped(self):
        for output_line, should_fail in (
            ("Ran 5 tests in 0.02s\n\nOK (skipped=1)", True),
            ("3 passed, 2 skipped in 0.1s", True),
            ("Ran 5 tests in 0.02s\n\nOK", False),
            ("Ran 5 tests in 0.02s\n\nOK (skipped=0)", False),
        ):
            with self.subTest(output=output_line), tempfile.TemporaryDirectory() as tmp:
                proof = (
                    "# 證據\n\n"
                    "## FR-001 測試\n"
                    "- 指令：`python -m unittest tests.test_export`\n"
                    "- 結束碼：0\n"
                    "- 輸出末段：\n\n"
                    f"```text\n{output_line}\n```\n\n"
                    "## FR-002 畫面\n"
                    "- 待人工驗收：示範\n"
                )
                spec = make_lite_spec(Path(tmp), {"proof.md": proof})
                problems = check(spec, config=load_preset("personal-app"), stage="post")
                if should_fail:
                    self.assertTrue(any("skipped" in p.lower() for p in problems), problems)
                else:
                    self.assertEqual(problems, [])

    def test_collect_cli_fails_when_command_output_contains_skipped_tests(self):
        spec_text = (
            "## 目標\n示範\n\n## 完成條件\n"
            "- FR-001：跑測試（使用者定）。\n"
            '  指令：`python -c "print(\'Ran 2 tests\\n\\nOK (skipped=1)\')"`\n\n## 限制\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec = make_lite_spec(root, {"spec.md": spec_text, "proof.md": None, "after.png": None})
            res = subprocess.run(
                [sys.executable, str(REPO / "tools" / "check_spec.py"), str(spec), "--collect"],
                cwd=root, capture_output=True, text=True, encoding="utf-8",
            )
            out = res.stdout + res.stderr
            self.assertNotEqual(res.returncode, 0, out)
            self.assertIn("skipped", out.lower())


class TestStaleTddRed(TemplateRepoCase):
    """When tdd module is enabled, code edits after tdd-red.md's last update fail --stage post."""

    template = {"commit": True}

    def _post(self, spec, preset="personal-app"):
        cfg = load_preset(preset)
        cfg["verification"]["checks"] = []
        return check(spec, config=cfg, project_root=self.root, stage="post")

    def test_code_change_after_tdd_red_commit_fails_until_tdd_red_updated(self):
        _git(self.root, "checkout", "-q", "-b", "feat/demo")
        spec = make_lite_spec(self.root, name="009-demo")
        (self.root / "tools").mkdir()
        (self.root / "tests").mkdir()
        (self.root / "tools" / "demo.py").write_text("x = 1\n", encoding="utf-8")
        (self.root / "tests" / "test_demo.py").write_text("assert True\n", encoding="utf-8")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "round 1 delivery")
        self.assertEqual(self._post(spec), [])

        # Subsequent code commit without updating tdd-red.md -> must fail
        (self.root / "tools" / "demo.py").write_text("x = 2\n", encoding="utf-8")
        _git(self.root, "add", "tools/demo.py")
        _git(self.root, "commit", "-q", "-m", "review fix without tdd-red")
        problems = self._post(spec)
        self.assertTrue(any("tdd-red.md" in p for p in problems), problems)

        # Updating tdd-red.md in working tree or commit resolves it
        (spec / "tdd-red.md").write_text("## R1\nfail\n## R2 fix\nAssertionError\n", encoding="utf-8")
        self.assertEqual(self._post(spec), [])
        _git(self.root, "add", str(spec / "tdd-red.md"))
        _git(self.root, "commit", "-q", "-m", "add fix red light")
        self.assertEqual(self._post(spec), [])

        # Uncommitted code edit while tdd-red.md is clean -> must fail
        (self.root / "tools" / "demo.py").write_text("x = 3\n", encoding="utf-8")
        problems = self._post(spec)
        self.assertTrue(any("tdd-red.md" in p for p in problems), problems)

        # Prototype preset (tdd=false) is not held
        self.assertEqual(self._post(spec, preset="prototype"), [])

        # Explicit N/A reason in tdd-red.md passes
        (spec / "tdd-red.md").write_text("不適用：僅調整註解與文件\n", encoding="utf-8")
        _git(self.root, "add", str(spec / "tdd-red.md"))
        _git(self.root, "commit", "-q", "-m", "mark na")
        self.assertEqual(self._post(spec), [])

    def test_doc_only_commit_after_tdd_red_does_not_false_fail(self):
        _git(self.root, "checkout", "-q", "-b", "feat/doc-only")
        spec = make_lite_spec(self.root, name="010-doc")
        (self.root / "tools").mkdir()
        (self.root / "tests").mkdir()
        (self.root / "tools" / "demo.py").write_text("x = 1\n", encoding="utf-8")
        (self.root / "tests" / "test_demo.py").write_text("assert True\n", encoding="utf-8")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "round 1")
        (spec / "decisions.md").write_text(
            "| 問題 | 選擇 | 類別 | 為什麼 |\n|---|---|---|---|\n| q | c | auto | r |\n",
            encoding="utf-8",
        )
        _git(self.root, "add", str(spec / "decisions.md"))
        _git(self.root, "commit", "-q", "-m", "update decisions only")
        self.assertEqual(self._post(spec), [])

    def test_review_record_and_evidence_after_tdd_red_do_not_fail(self):
        """only program and test files call for a newer red light; review.md, proof.md, screenshots
 and style sheets after tdd-red.md do not."""
        _git(self.root, "checkout", "-q", "-b", "feat/review-only")
        spec = make_lite_spec(self.root, name="012-review")
        (self.root / "tools").mkdir()
        (self.root / "tests").mkdir()
        (self.root / "tools" / "demo.py").write_text("x = 1\n", encoding="utf-8")
        (self.root / "tests" / "test_demo.py").write_text("assert True\n", encoding="utf-8")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "delivery")
        (spec / "review.md").write_text(REVIEW_HEAD + "| 1 | reviewer_spec | nit | 證據 | app.py:1 | x | |\n",
                                        encoding="utf-8")
        (spec / "proof.md").write_text((spec / "proof.md").read_text(encoding="utf-8") + "\n補一句\n",
                                       encoding="utf-8")
        (spec / "shots").mkdir()
        (spec / "shots" / "after.png").write_bytes(b"png")
        (self.root / "style.css").write_text("a { color: red; }\n", encoding="utf-8")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "review round 1 record")
        self.assertEqual([p for p in self._post(spec) if "tdd-red" in p], [])
        (self.root / "tests" / "test_demo.py").write_text("assert 1\n", encoding="utf-8")
        self.assertTrue(any("tests/test_demo.py" in p for p in self._post(spec)))

    def test_na_reason_inside_fenced_code_block_does_not_bypass_stale_check(self):
        _git(self.root, "checkout", "-q", "-b", "feat/fenced-na")
        spec = make_lite_spec(self.root, name="011-fenced")
        (spec / "tdd-red.md").write_text(
            "## 測試\n\n```text\nFAIL: test_demo\nAssertionError: '不適用：理由' not found\n```\n",
            encoding="utf-8",
        )
        (self.root / "tools").mkdir()
        (self.root / "tests").mkdir()
        (self.root / "tools" / "demo.py").write_text("x = 1\n", encoding="utf-8")
        (self.root / "tests" / "test_demo.py").write_text("assert True\n", encoding="utf-8")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "initial delivery")
        self.assertEqual(self._post(spec), [])

        (self.root / "tools" / "demo.py").write_text("x = 2\n", encoding="utf-8")
        _git(self.root, "add", "tools/demo.py")
        _git(self.root, "commit", "-q", "-m", "follow-up code fix without updating tdd-red")
        problems = self._post(spec)
        self.assertTrue(any("tdd-red.md" in p for p in problems), problems)


class TestEvidenceVersionStamp(TemplateRepoCase):
    """Evidence carries the code version it ran on; changed code reruns command evidence and blocks stale manual
    evidence before review (user decision 2026-12-16: rerun all commands, block stale scenarios)."""
    template = {"files": {".gitignore": ".yunstack/state/\n", "app.py": "VAL = 1\n"}}
    SPEC = ("## 目標\n示範\n\n## 完成條件\n"
            "- FR-001：會打招呼（使用者定）。\n  指令：`python -c \"print('hello')\"`\n"
            "- FR-002：畫面看到 hello（使用者定）。\n  情境：開啟 App → 看到 hello\n"
            "- FR-003：真機震動（使用者定）。\n  情境：按下按鈕\n\n## 限制\n")
    MANUAL = "# 證據\n\n## FR-002 畫面\n- 實測：看到 hello\n\n## FR-003 震動\n- 待人工驗收：要真機\n"

    def setUp(self):
        super().setUp()
        self.spec_dir = make_lite_spec(self.root, {"spec.md": self.SPEC, "proof.md": self.MANUAL, "after.png": None})
        os.environ.pop("CI", None)

    def stamp_of(self, number):
        from tools.check_spec import parse_proof, proof_item
        _, entries = parse_proof((self.spec_dir / "proof.md").read_text(encoding="utf-8"))
        return proof_item(entries[number][1], "程式版本")

    def test_collect_stamps_commands_and_new_manual_evidence_but_not_exempt_ones(self):
        from tools.run_checks import verification_tree_id
        collect_proof(self.spec_dir, self.root)
        tree = verification_tree_id(self.root)
        self.assertEqual(self.stamp_of("FR-001"), tree)
        self.assertEqual(self.stamp_of("FR-002"), tree)
        self.assertIsNone(self.stamp_of("FR-003"))

    def test_changed_code_reruns_commands_and_blocks_stale_manual_evidence(self):
        from tools.check_spec import evidence_freshness
        from tools.run_checks import verification_tree_id
        collect_proof(self.spec_dir, self.root)
        self.assertEqual(evidence_freshness(self.spec_dir, self.root), ([], []))
        (self.root / "app.py").write_text("VAL = 2\n", encoding="utf-8")
        refreshed, problems = evidence_freshness(self.spec_dir, self.root)
        self.assertEqual(refreshed, ["FR-001"])
        self.assertEqual(self.stamp_of("FR-001"), verification_tree_id(self.root))
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("FR-002", problems[0])
        self.assertIn("重做", problems[0])

    def test_manual_evidence_added_after_collect_is_blocked_until_stamped(self):
        from tools.check_spec import evidence_freshness
        (self.spec_dir / "proof.md").write_text("# 證據\n\n## FR-003 震動\n- 待人工驗收：要真機\n", encoding="utf-8")
        collect_proof(self.spec_dir, self.root)
        with (self.spec_dir / "proof.md").open("a", encoding="utf-8") as f:
            f.write("\n## FR-002 畫面\n- 實測：看到 hello\n")
        refreshed, problems = evidence_freshness(self.spec_dir, self.root)
        self.assertEqual(refreshed, [])
        self.assertTrue(any("FR-002" in p and "--collect" in p for p in problems), problems)

    def test_stamp_is_not_read_as_a_cited_commit(self):
        collect_proof(self.spec_dir, self.root)
        problems = check(self.spec_dir, config=load_preset("personal-app"), project_root=self.root, stage="post")
        self.assertFalse([p for p in problems if "HEAD 的歷史" in p], problems)

    def test_unreadable_or_unnumbered_spec_is_left_to_check(self):
        from tools.check_spec import evidence_freshness
        collect_proof(self.spec_dir, self.root)
        (self.root / "app.py").write_text("VAL = 9\n", encoding="utf-8")
        spec = (self.spec_dir / "spec.md").read_text(encoding="utf-8")
        (self.spec_dir / "spec.md").write_text(spec.replace("- FR-001：", "- "), encoding="utf-8")
        self.assertEqual(evidence_freshness(self.spec_dir, self.root), ([], []))
        (self.spec_dir / "proof.md").write_bytes(b"\xff\xfe")
        self.assertEqual(evidence_freshness(self.spec_dir, self.root), ([], []))

    def test_proof_that_cannot_be_written_is_a_problem_not_a_crash(self):
        from tools.check_spec import evidence_freshness
        collect_proof(self.spec_dir, self.root)
        (self.root / "app.py").write_text("VAL = 9\n", encoding="utf-8")
        with mock.patch("tools.check_spec.collect_proof", side_effect=PermissionError(13, "Permission denied", "proof.md")):
            refreshed, problems = evidence_freshness(self.spec_dir, self.root)
        self.assertEqual(refreshed, [])
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("proof.md", problems[0])

    def test_proof_without_any_stamp_is_old_format_and_left_alone(self):
        from tools.check_spec import evidence_freshness
        self.assertEqual(evidence_freshness(self.spec_dir, self.root), ([], []))

    def test_ci_and_non_git_folders_are_left_alone(self):
        from tools.check_spec import evidence_freshness
        os.environ["CI"] = "1"
        self.addCleanup(os.environ.pop, "CI", None)
        self.assertEqual(evidence_freshness(self.spec_dir, self.root), ([], []))
        os.environ.pop("CI")
        with tempfile.TemporaryDirectory() as tmp:
            spec_dir = make_lite_spec(Path(tmp), {"spec.md": self.SPEC, "proof.md": self.MANUAL, "after.png": None})
            self.assertEqual(evidence_freshness(spec_dir, Path(tmp)), ([], []))

    def test_post_cli_reruns_stale_command_evidence(self):
        collect_proof(self.spec_dir, self.root)
        (self.root / "app.py").write_text("VAL = 3\n", encoding="utf-8")
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["check_spec.py", str(self.spec_dir), "--stage", "post"]), \
                redirect_stdout(out), redirect_stderr(io.StringIO()):
            try:
                main()
            except SystemExit:
                pass
        self.assertIn("已自動重跑", out.getvalue())
        self.assertIn("FR-002", out.getvalue())


if __name__ == "__main__":
    unittest.main()
