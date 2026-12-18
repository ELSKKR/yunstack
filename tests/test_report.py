"""tools/report.py: the completion notice HTML for one spec folder."""
import base64
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.cli_bad_inputs import assert_bad_inputs, bad_cases, run_tool
from tools.report import build_report

SPEC = (
    "# 001 匯出報表\n\n"
    "## 目標\n使用者能匯出報表。\n\n"
    "## 完成條件\n"
    "- FR-001：測試通過。指令：`python -m unittest`\n"
    "- FR-002：在按「匯出」時，產生 report.csv。情境：按「匯出」→ 看到 report.csv\n"
    "- NFR-001：在真機上按下按鈕，0.1 秒內震動。情境：真機上按下按鈕會震動\n\n"
    "## 限制\n- CON-001：系統 MUST NOT 加新套件，因為要離線安裝\n"
)
DECISIONS = (
    "| 問題 | 選擇 | 類別 | 為什麼 | 證據 |\n"
    "|---|---|---|---|---|\n"
    "| 檔名 | report.csv | auto | 和舊版一致 | |\n"
    "| 欄位順序 | 照畫面 | notify | 使用者看得到的順序 | `export.py:12` |\n"
    "| 編碼 | UTF-8 | assume | 規格沒寫，常見預設 | |\n"
    "| 圖示 | 先用文字 | ask-later | 改變外觀要你定 | |\n"
    "| <script>alert(1)</script> | x | auto | 跳脫測試 | |\n"
    "| 快取大小 | LRU | experiment | 比過 2 種，命中率高 | |\n"
)
LONG_OUTPUT = "\n".join(f"line {n}" for n in range(1, 31))
PROOF = (
    "# 證據\n\n"
    "## FR-001 測試通過\n"
    "- 指令：`python -m unittest`\n"
    "- 結束碼：0\n"
    "- 輸出末段：\n\n"
    f"```text\n{LONG_OUTPUT}\n```\n\n"
    "## FR-002 匯出畫面\n"
    "- 改前：原本沒有\n"
    "- 改後：![改後](shots/after.png)\n\n"
    "## NFR-001\n"
    "- 待人工驗收：要真機才能感覺震動\n"
)
PNG = b"\x89PNG\r\n\x1a\nnot a real picture"
ORDER = ["總覽", "要你回答", "待確認", "怎麼測（證據 proof）", "風險", "怎麼還原", "已自行決定", "原始紀錄"]


def section(html, section_id):
    found = re.search(rf'<section id="{section_id}">(.*?)</section>', html, re.S)
    assert found, section_id
    return found.group(1)


class TestReport(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.spec = Path(self._tmp.name) / "specs" / "001-export"
        (self.spec / "shots").mkdir(parents=True)
        for name, text in {"spec.md": SPEC, "decisions.md": DECISIONS, "proof.md": PROOF}.items():
            (self.spec / name).write_text(text, encoding="utf-8")
        (self.spec / "shots" / "after.png").write_bytes(PNG)

    def tearDown(self):
        self._tmp.cleanup()

    def test_sections_come_in_the_fixed_order(self):
        headings = re.findall(r"<h2>(.*?)</h2>", build_report(self.spec))
        self.assertEqual(headings, ORDER)

    def test_overview_is_never_made_up(self):
        self.assertIn("總覽未提供", section(build_report(self.spec), "overview"))

    def test_overview_file_is_rendered_with_its_pictures(self):
        (self.spec / "overview.md").write_text(
            "## 改了什麼\n- 多了匯出按鈕\n\n| 改前 | 改後 |\n|---|---|\n| 沒有 | ![](shots/after.png) |\n",
            encoding="utf-8",
        )
        overview = section(build_report(self.spec), "overview")
        self.assertNotIn("總覽未提供", overview)
        self.assertIn("多了匯出按鈕", overview)
        self.assertIn("<table>", overview)
        self.assertIn("data:image/png;base64,", overview)

    def test_each_row_lands_in_its_section(self):
        html = build_report(self.spec)
        ask = section(html, "ask")
        self.assertIn("圖示", ask)
        self.assertIn("要真機才能感覺震動", ask)
        self.assertIn("NFR-001", ask)
        self.assertNotIn("欄位順序", ask)
        confirm = section(html, "confirm")
        self.assertIn("編碼", confirm)
        self.assertNotIn("圖示", confirm)
        decided = section(html, "decided")
        for piece in ("圖示", "編碼"):
            self.assertNotIn(piece, decided)
        shown, _, folded = decided.partition("<details>")
        for piece in ("欄位順序", "使用者看得到的順序", "notify"):
            self.assertIn(piece, shown)
        self.assertNotIn("檔名", shown)
        self.assertNotIn("快取大小", shown)
        self.assertIn("<summary>其他自行決定（3 條）</summary>", folded)
        for piece in ("檔名", "和舊版一致", "快取大小", "比過 2 種，命中率高", "auto", "experiment"):
            self.assertIn(piece, folded)

    def test_proof_shows_each_condition_with_its_verdict(self):
        proof = section(build_report(self.spec), "proof")
        for piece in ("FR-001", "FR-002", "NFR-001", "過", "待人工驗收", "按「匯出」"):
            self.assertIn(piece, proof)

    def test_screenshot_is_embedded(self):
        html = build_report(self.spec)
        self.assertIn("data:image/png;base64," + base64.b64encode(PNG).decode("ascii"), html)
        self.assertNotIn('src="shots/after.png"', html)

    def test_only_pictures_are_embedded(self):
        (self.spec / "secret.txt").write_text("TOKEN=abc", encoding="utf-8")
        (self.spec / "proof.md").write_text(PROOF + "\n![x](secret.txt)\n", encoding="utf-8")
        html = build_report(self.spec)
        self.assertNotIn(base64.b64encode(b"TOKEN=abc").decode("ascii"), html)

    def test_long_output_and_raw_records_are_folded(self):
        html = build_report(self.spec)
        self.assertRegex(section(html, "proof"), r"<details><summary>[^<]*30 行[^<]*</summary><pre>line 1\n")
        raw = section(html, "raw")
        self.assertEqual(raw.count("<details>"), 3)  # spec.md, decisions.md, proof.md
        self.assertNotIn("<details open", html)

    def test_text_is_escaped(self):
        html = build_report(self.spec)
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("&lt;script&gt;", html)

    def test_missing_files_still_give_a_page(self):
        (self.spec / "decisions.md").unlink()
        (self.spec / "proof.md").unlink()
        html = build_report(self.spec)
        self.assertEqual(re.findall(r"<h2>(.*?)</h2>", html), ORDER)
        self.assertIn("沒有證據", section(html, "proof"))



REVIEW = (
    "審查等級：deep\n\n"
    "| 輪次 | 崗位 | 等級 | 類別 | 位置 | 說明 | 處理 |\n|---|---|---|---|---|---|---|\n"
    "| 1 | reviewer_bugs | important | 邏輯 | app.py:12 | 少判斷空值 | 已修 abc1234 |\n"
    "| 1 | reviewer_spec | nit | 命名 | app.py:3 | 變數名可更清楚 | |\n"
    "| 2 | reviewer_bugs | nit | 註解 | app.py:9 | 註解過時 | |\n"
    "| 1 | reviewer_bugs | pre-existing | 邏輯 | old.py:9 | 舊 bug | |\n"
)


class TestReportRiskAndRevert(unittest.TestCase):
    """the notice also says how it was tested, where the risk is, and how to undo it."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.spec = Path(self._tmp.name) / "specs" / "001-export"
        self.spec.mkdir(parents=True)
        (self.spec / "spec.md").write_text(SPEC, encoding="utf-8")
        (self.spec / "proof.md").write_text(PROOF.replace("![改後](shots/after.png)", "看到檔案"), encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def test_risk_counts_findings_and_lists_every_nit(self):
        (self.spec / "review.md").write_text(REVIEW, encoding="utf-8")
        risk = section(build_report(self.spec), "risk")
        self.assertIn("deep", risk)
        self.assertRegex(risk, r"important 1.*nit 2.*pre-existing 1")
        self.assertIn("變數名可更清楚", risk)
        self.assertIn("註解過時", risk)
        self.assertNotIn("少判斷空值", risk)

    def test_review_level_is_shown_whole(self):
        """a level with spaces in its note is not cut at the first space."""
        level = "lite（完整審查：amend 後重送）"
        (self.spec / "review.md").write_text(REVIEW.replace("審查等級：deep", "審查等級：" + level), encoding="utf-8")
        self.assertIn(level, section(build_report(self.spec), "risk"))

    def test_nit_table_marks_fixed_and_not_fixed(self):
        """a fixed nit no longer looks open."""
        text = REVIEW.replace("| 變數名可更清楚 | |", "| 變數名可更清楚 | 已修 def5678 |")
        (self.spec / "review.md").write_text(text, encoding="utf-8")
        risk = section(build_report(self.spec), "risk")
        self.assertRegex(risk, r"變數名可更清楚</td><td>[^<]*</td><td>已修 def5678")
        self.assertRegex(risk, r"註解過時</td><td>[^<]*</td><td>未修")

    def test_importants_turned_into_todos_are_listed_as_known_limits(self):
        text = REVIEW + "| 3 | reviewer_bugs | important | 正確性 | app.py:40 | 大檔案很慢 | 轉待辦：下一份規格改串流 |\n"
        (self.spec / "review.md").write_text(text, encoding="utf-8")
        risk = section(build_report(self.spec), "risk")
        self.assertIn("已知限制", risk)
        self.assertRegex(risk, r"app.py:40</td><td>大檔案很慢</td><td>[^<]*</td><td>轉待辦：下一份規格改串流")
        self.assertNotIn("少判斷空值", risk)

    def test_no_todo_no_known_limit_table(self):
        (self.spec / "review.md").write_text(REVIEW, encoding="utf-8")
        self.assertNotIn("已知限制", section(build_report(self.spec), "risk"))

    def test_risk_without_review_file_says_so(self):
        self.assertIn("沒有審查紀錄", section(build_report(self.spec), "risk"))

    def test_review_level_not_recorded_is_said(self):
        (self.spec / "review.md").write_text(REVIEW.replace("審查等級：deep\n\n", ""), encoding="utf-8")
        self.assertIn("未記錄", section(build_report(self.spec), "risk"))

    def test_revert_before_and_after_merge(self):
        self.assertIn("尚未合併", section(build_report(self.spec), "revert"))
        revert = section(build_report(self.spec, merge_commit="1a2b3c4"), "revert")
        self.assertIn("git revert -m 1 1a2b3c4", revert)

    def test_how_tested_is_the_proof_section(self):
        self.assertIn("FR-001", section(build_report(self.spec), "proof"))

    def test_review_file_is_in_the_raw_records(self):
        (self.spec / "review.md").write_text(REVIEW, encoding="utf-8")
        self.assertIn("<summary>review.md</summary>", section(build_report(self.spec), "raw"))

    def test_cli_merge_commit_flag(self):
        import subprocess, sys
        out = Path(self._tmp.name) / "r.html"
        result = subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parent.parent / "tools" / "report.py"), str(self.spec),
             "--out", str(out), "--merge-commit", "9f9f9f9"],
            capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("git revert -m 1 9f9f9f9", out.read_text(encoding="utf-8"))


class TestReport_2(unittest.TestCase):
    """ (no git) and (a spec file that is not UTF-8): a message, not a Traceback."""

    TOOL = Path(__file__).resolve().parent.parent / "tools" / "report.py"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.spec = Path(self._tmp.name) / "specs" / "001-export"
        self.spec.mkdir(parents=True)
        (self.spec / "spec.md").write_text(SPEC, encoding="utf-8")
        (self.spec / "proof.md").write_text(PROOF.replace("![改後](shots/after.png)", "看到檔案"), encoding="utf-8")
        (self.spec / "review.md").write_text(REVIEW, encoding="utf-8")
        (self.spec / "overview.md").write_text("# 總覽\n改好了\n", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def run_cli(self, env=None):
        return subprocess.run([sys.executable, str(self.TOOL), str(self.spec), "--out", str(Path(self._tmp.name) / "r.html")],
                              capture_output=True, text=True, encoding="utf-8", env=env)

    def test_without_git_no_traceback(self):
        result = self.run_cli(no_git_env())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_spec_file_not_utf8_names_it_and_fails(self):
        for name in ("spec.md", "proof.md", "review.md", "overview.md", "decisions.md"):
            with self.subTest(name=name):
                before = (self.spec / name).read_bytes() if (self.spec / name).exists() else None
                (self.spec / name).write_bytes("## 目標\n不是 UTF-8\n".encode("big5"))
                result = self.run_cli()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(name, result.stdout)
                self.assertIn("UTF-8", result.stdout)
                self.assertNotIn("Traceback", result.stderr)
                if before is None:
                    (self.spec / name).unlink()
                else:
                    (self.spec / name).write_bytes(before)


def no_git_env():
    """a PATH that holds only Python's folder, so the tool under test finds no git."""
    return {**os.environ, "PATH": str(Path(sys.executable).parent), "PYTHONIOENCODING": "utf-8"}



class TestReviewLevelLine(unittest.TestCase):
    def test_level_is_stripped_and_trailing_spaces_dropped(self):
        from tools.report import review_level
        self.assertEqual(review_level("# x\n審查等級：  lite（完整審查：amend 後重送）  \n"), "lite（完整審查：amend 後重送）")
        self.assertIsNone(review_level("# x\n沒有等級\n"))
        self.assertEqual(review_level("審查等級：" + " " * 50_000 + "x"), "x")


class TestPostMergeMarkerReport(unittest.TestCase):
    """report.py keeps 「合併後驗證」 out of 「要你回答」 and shows its own badge in proof."""

    def test_post_merge_marker_is_not_in_ask_section_and_has_own_badge(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / "specs" / "005-demo"
            spec.mkdir(parents=True)
            (spec / "spec.md").write_text(SPEC, encoding="utf-8")
            (spec / "proof.md").write_text(
                "# 證據\n\n"
                "## FR-001 測試通過\n- 指令：`python -m unittest`\n- 結束碼：0\n\n"
                "## FR-002 主幹驗證\n- 合併後驗證：合併後由主 session 在主幹補好 roles.yaml 並驗\n\n"
                "## NFR-001 真機\n- 待人工驗收：要真機才能感覺震動\n",
                encoding="utf-8",
            )
            html = build_report(spec)
            ask = section(html, "ask")
            self.assertNotIn("FR-002", ask)
            self.assertNotIn("合併後驗證", ask)
            self.assertIn("NFR-001", ask)
            proof = section(html, "proof")
            self.assertIn('class="badge postmerge">合併後驗證', proof)


class TestCommandLine(unittest.TestCase):
    def test_bad_command_lines_exit_2_without_writing(self):
        cases = bad_cases(("--out", "--merge-commit"), "--merge-commit", prefix=["specs/001-demo"])
        cases += [(["specs/a", "specs/b"], "specs/b"), (["--out", "x.html"], "規格資料夾")]
        assert_bad_inputs(self, "report.py", cases)


if __name__ == "__main__":
    unittest.main()
