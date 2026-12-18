import tempfile
import unittest
from pathlib import Path

from tools.external_cli import ExternalError, field, find_program, parse_json


class TestField(unittest.TestCase):
    def test_wrong_field_types_fail_and_optional_missing_is_none(self):
        bad = ((None, "id", str), ([], "id", str), ("", "id", str), ({"id": None}, "id", str), ({"id": ""}, "id", str),
               ({"id": 3}, "id", str), ({"n": True}, "n", int), ({"n": "1"}, "n", int), ({"x": {}}, "x", list))
        for data, name, kind in bad:
            with self.subTest(data=data, name=name):
                with self.assertRaises(ExternalError):
                    field(data, name, kind, "agents")
        self.assertIsNone(field({}, "id", str, "agents", optional=True))
        self.assertIsNone(field({"id": None}, "id", str, "agents", optional=True))
        self.assertEqual(field({"id": ""}, "id", str, "agents", optional=True), "")
        self.assertEqual(field({"n": 2}, "n", int, "agents"), 2)


class TestFindProgram(unittest.TestCase):
    def test_find_program_order_and_a_missing_named_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "tool.exe"
            exe.write_text("", encoding="utf-8")
            self.assertEqual(find_program("tool", "TOOL_CLI", env={"TOOL_CLI": str(exe)}, which=lambda _: "/bin/tool"),
                             str(exe))
            self.assertEqual(find_program("tool", "TOOL_CLI", env={}, which=lambda _: "/bin/tool"), "/bin/tool")
            self.assertEqual(find_program("tool", "TOOL_CLI", env={}, which=lambda _: None, fallbacks=[exe]), str(exe))
            self.assertIsNone(find_program("tool", "TOOL_CLI", env={}, which=lambda _: None))
            for named in (str(Path(tmp) / "nope"), tmp):  # missing, or a folder
                with self.subTest(named=named):
                    with self.assertRaises(ExternalError) as caught:
                        find_program("tool", "TOOL_CLI", env={"TOOL_CLI": named}, which=lambda _: "/bin/tool")
                    self.assertIn("TOOL_CLI", str(caught.exception))
                    self.assertIn(named, str(caught.exception))

    def test_a_missing_named_path_raises_the_callers_error(self):
        class Mine(ExternalError):
            pass

        with self.assertRaises(Mine):
            find_program("tool", "TOOL_CLI", env={"TOOL_CLI": "/nope/tool"}, error=Mine)


class TestParseJson(unittest.TestCase):
    def test_bad_raw_answers_raise_and_good_ones_parse(self):
        for raw in (None, [], "", "   ", "oops", b"{}", 3):
            with self.subTest(raw=raw), self.assertRaises(ExternalError):
                parse_json(raw, "x")
        self.assertEqual(parse_json('{"a": [1]}', "x"), {"a": [1]})
        self.assertIsNone(parse_json("null", "x"))  # valid JSON: the caller's field() checks the shape


if __name__ == "__main__":
    unittest.main()
