import io
import unittest
from contextlib import redirect_stdout

from tools.cli_args import CliError, parse, parse_or_exit

VALUES = {"--project": "專案資料夾", "--stage": "pre 或 post"}


class TestParseGood(unittest.TestCase):
    def test_space_and_equals_forms_give_the_same_value(self):
        for argv in (["spec", "--project", "a"], ["spec", "--project=a"], ["--project", "a", "spec"], ["--project=a", "spec"]):
            with self.subTest(argv=argv):
                parsed = parse(argv, values=VALUES)
                self.assertEqual(parsed.value("--project"), "a")
                self.assertEqual(parsed.positionals, ["spec"])

    def test_absent_value_flag_is_none_and_switch_is_false(self):
        parsed = parse(["spec"], values=VALUES, switches=("--json",))
        self.assertIsNone(parsed.value("--project"))
        self.assertFalse(parsed.has("--json"))

    def test_switch_anywhere(self):
        parsed = parse(["--json", "spec", "--collect"], switches=("--json", "--collect"))
        self.assertTrue(parsed.has("--json"))
        self.assertTrue(parsed.has("--collect"))
        self.assertEqual(parsed.positionals, ["spec"])

    def test_repeatable_flag_collects_every_value(self):
        parsed = parse(["--also", "a", "--also=b"], multi={"--also": "資料夾"})
        self.assertEqual(parsed.values_of("--also"), ["a", "b"])
        self.assertEqual(parse([], multi={"--also": "資料夾"}).values_of("--also"), [])

    def test_list_flag_adds_the_following_items_to_positionals(self):
        parsed = parse(["x.md", "--files", "a.md", "b.md", "--json", "c.md"], switches=("--json",), lists={"--files": "檔案"})
        self.assertEqual(parsed.positionals, ["x.md", "a.md", "b.md", "c.md"])
        self.assertEqual(parse(["--files=a.md", "b.md"], lists={"--files": "檔案"}).positionals, ["a.md", "b.md"])

    def test_help_is_seen_anywhere(self):
        for argv in (["-h"], ["spec", "--help"], ["--project", "a", "-h"]):
            with self.subTest(argv=argv):
                self.assertTrue(parse(argv, values=VALUES).help)
        self.assertFalse(parse(["spec"], values=VALUES).help)

    def test_value_may_start_with_a_single_dash(self):
        self.assertEqual(parse(["--project", "-x"], values=VALUES).value("--project"), "-x")


class TestParseBad(unittest.TestCase):
    def assert_fails(self, argv, *needles, **kwargs):
        with self.assertRaises(CliError) as caught:
            parse(argv, **({"values": VALUES} | kwargs))
        for needle in needles:
            self.assertIn(needle, str(caught.exception))

    def test_value_missing_in_every_form(self):
        for argv in (["spec", "--project"], ["--project", "--stage", "pre"], ["--project=", "spec"], ["--project", " "]):
            with self.subTest(argv=argv):
                self.assert_fails(argv, "--project", "沒給值", "專案資料夾")

    def test_unknown_long_and_short_flags(self):
        for flag in ("--nope", "--proj", "-x", "-hx", "--nope=1"):
            with self.subTest(flag=flag):
                self.assert_fails(["spec", flag], "不認識的旗標", flag.partition("=")[0])

    def test_switch_written_with_a_value(self):
        self.assert_fails(["--json=yes"], "--json", "不收值", switches=("--json",))
        self.assert_fails(["--help=1"], "--help", "不收值")

    def test_list_flag_without_any_item(self):
        for argv in (["--files"], ["--files", "--json"], ["--files="]):
            with self.subTest(argv=argv):
                self.assert_fails(argv, "--files", "沒給值", switches=("--json",), lists={"--files": "檔案"})

    def test_too_many_positionals(self):
        self.assert_fails(["a", "b"], "多了參數", "b", max_positionals=1)
        self.assertEqual(parse(["a"], values=VALUES, max_positionals=1).positionals, ["a"])


class TestParseOrExit(unittest.TestCase):
    def test_bad_input_prints_fail_and_exits_2(self):
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit) as caught:
            parse_or_exit(["--project"], values=VALUES)
        self.assertEqual(caught.exception.code, 2)
        self.assertTrue(out.getvalue().startswith("[FAIL] --project"), out.getvalue())

    def test_good_input_returns_the_parse(self):
        self.assertEqual(parse_or_exit(["--project", "a"], values=VALUES).value("--project"), "a")


TOOLS = ("check_spec.py", "doctor.py", "lint_context.py", "protect_sync.py", "report.py", "retro_filter.py",
         "workflow_config.py", "ci_render.py")


class TestHelpGoesThroughTheParser(unittest.TestCase):
    """審查第 1 輪：no tool answers -h/--help before the shared parser has read the whole command line."""

    def test_help_with_a_bad_command_line_exits_2(self):
        from tests.cli_bad_inputs import assert_bad_inputs
        cases = [
            (["--help", "--no-such-flag"], "--no-such-flag"),
            (["-h", "--no-such-flag"], "--no-such-flag"),
            (["--no-such-flag", "--help"], "--no-such-flag"),
            (["--help=1"], "--help"),
            (["-h=1"], "-h"),
            (["-h", "-x"], "-x"),
        ]
        retro = [(["--help", "--pack="], "--pack"), (["-h", "--pack", "s", "--since="], "--since"),
                 (["--help", "--check-report"], "--check-report"), (["-h", "--max-items"], "--max-items")]
        for tool in TOOLS:
            with self.subTest(tool=tool):
                assert_bad_inputs(self, tool, cases + (retro if tool == "retro_filter.py" else []))

    def test_help_alone_still_prints_the_usage(self):
        from tests.cli_bad_inputs import run_tool
        for tool in TOOLS:
            for flag in ("-h", "--help"):
                with self.subTest(tool=tool, flag=flag):
                    result = run_tool(tool, flag)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertTrue(result.stdout.strip(), "usage expected")


if __name__ == "__main__":
    unittest.main()
