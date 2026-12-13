import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.git_repo import make_repo
from tools.advisor_pack import PackError, pack, read_excerpt

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "tools" / "advisor_pack.py"
QUESTION = "state.json 要不要進 git？"


def run_cli(args, cwd):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=cwd, capture_output=True, text=True, encoding="utf-8",
    )


class TestPack(unittest.TestCase):
    def test_small_pack_has_every_part_and_no_cut_notice(self):
        doc, cut = pack(QUESTION, [("`a.py`", "x = 1", "py")], ["不可改 hooks/"], "一句話回答")
        self.assertEqual(cut, 0)
        for part in ("## 問題", QUESTION, "## 已知限制", "- 不可改 hooks/",
                     "## 相關摘錄", "### `a.py`", "x = 1", "## 回答格式", "一句話回答"):
            self.assertIn(part, doc)
        self.assertNotIn("已截短", doc)

    def test_no_limits_and_no_excerpts_say_none(self):
        doc, _ = pack(QUESTION, [], [], "一句話回答")
        self.assertEqual(doc.count("（無）"), 2)

    def test_over_limit_cuts_excerpts_keeps_question_and_says_so(self):
        big = "\n".join(f"line {n}" for n in range(1, 2001))
        doc, cut = pack(QUESTION, [("`big.py`", big, "py")], ["限制甲"], "格式乙", max_chars=2000)
        self.assertLessEqual(len(doc), 2000)
        self.assertEqual(cut, 1)
        self.assertIn("2000 字上限", doc)
        self.assertIn("原 2000 行", doc)
        self.assertIn("line 1\n", doc)
        self.assertNotIn("line 2000", doc)
        for part in (QUESTION, "限制甲", "格式乙"):
            self.assertIn(part, doc)

    def test_small_excerpt_stays_whole_when_a_big_one_is_cut(self):
        big = "\n".join("y" * 50 for _ in range(500))
        doc, cut = pack(QUESTION, [("`big.py`", big, "py"), ("`small.py`", "keep me", "py")],
                        [], "格式", max_chars=3000)
        self.assertLessEqual(len(doc), 3000)
        self.assertEqual(cut, 1)
        self.assertIn("keep me", doc)

    def test_fixed_parts_over_limit_is_an_error(self):
        with self.assertRaises(PackError):
            pack("問" * 500, [], [], "格式", max_chars=300)

    def test_excerpt_with_backtick_fence_gets_a_longer_fence(self):
        doc, _ = pack(QUESTION, [("`r.md`", "```py\nx\n```", "md")], [], "格式")
        self.assertIn("````md\n```py", doc)


class TestReadExcerpt(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "f.py").write_text("\n".join(f"line{n}" for n in range(1, 11)), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_line_range_keeps_only_those_lines(self):
        title, text, lang = read_excerpt("f.py:3-5", self.root)
        self.assertEqual(text, "line3\nline4\nline5")
        self.assertIn("第 3–5 行", title)
        self.assertEqual(lang, "py")

    def test_missing_file_and_bad_range_are_errors(self):
        for spec in ("nope.py", "f.py:5-3", "f.py:20-30"):
            with self.assertRaises(PackError, msg=spec):
                read_excerpt(spec, self.root)


class TestCli(unittest.TestCase):
    def test_writes_output_file_with_git_diff(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(tmp, files={"s.txt": "old\n"})
            (root / "s.txt").write_text("new\n", encoding="utf-8")
            result = run_cli(["--question", QUESTION, "--file", "s.txt", "--diff",
                              "--limit", "不准新增套件", "-o", "pack.md"], root)
            self.assertEqual(result.returncode, 0, result.stderr)
            doc = (root / "pack.md").read_text(encoding="utf-8")
            self.assertIn("### `git diff HEAD`", doc)
            self.assertIn("+new", doc)
            self.assertIn("截短 0 段", result.stderr)

    def test_bad_input_exits_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_cli(["--question", QUESTION, "--file", "nope.py"], tmp)
        self.assertEqual(result.returncode, 2)
        self.assertIn("找不到檔案", result.stderr)
        self.assertTrue(result.stderr.startswith("[FAIL] "), result.stderr)


class TestTitles(unittest.TestCase):
    """every packed article's title is printed, so a wrong article is caught before dispatch."""

    def test_each_file_title_is_printed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.md").write_text("\n# Effective harnesses for long-running agents\n本文…\n", encoding="utf-8")
            (root / "b.html").write_text("<html><head><title>Building effective agents</title></head></html>\n",
                                         encoding="utf-8")
            (root / "c.txt").write_text("\n\n  Plain article first line  \nsecond\n", encoding="utf-8")
            result = run_cli(["--question", QUESTION, "--file", "a.md:2-3", "--file", "b.html", "--file", "c.txt",
                              "-o", "pack.md"], root)
            self.assertEqual(result.returncode, 0, result.stderr)
            for name, title in (("a.md", "Effective harnesses for long-running agents"),
                                ("b.html", "Building effective agents"), ("c.txt", "Plain article first line")):
                line = next((l for l in result.stderr.splitlines() if name in l and "標題" in l), "")
                self.assertIn(title, line, result.stderr)

    def test_empty_file_says_no_title(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "e.md").write_text("\n", encoding="utf-8")
            result = run_cli(["--question", QUESTION, "--file", "e.md"], tmp)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("沒有標題", result.stderr)

    def test_diff_without_git_fails_without_traceback(self):
        """ 's sibling: --diff needs git."""
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "PATH": str(Path(sys.executable).parent), "PYTHONIOENCODING": "utf-8"}
            result = subprocess.run([sys.executable, str(SCRIPT), "--question", QUESTION, "--diff"], cwd=tmp,
                                    capture_output=True, text=True, encoding="utf-8", env=env)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("找不到 git", result.stderr)
        self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
