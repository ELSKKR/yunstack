import tempfile
import unittest
from pathlib import Path

from tools.external_cli import ExternalError, parse_json
from tools.platform_mira import MiraError, find_cli, installed_agents


class TestFindCli(unittest.TestCase):
    def test_named_path_then_path_then_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            self.assertIsNone(find_cli(env={}, which=lambda _: None, home=home))
            exe = home / ".mirasim" / "bin" / "mirasim.exe"
            exe.parent.mkdir(parents=True)
            exe.write_text("", encoding="utf-8")
            self.assertEqual(find_cli(env={}, which=lambda _: None, home=home), str(exe))
            on_path = "/usr/bin/mirasim"
            self.assertEqual(find_cli(env={}, which=lambda _: on_path, home=home), on_path)
            self.assertEqual(find_cli(env={"MIRASIM_CLI": str(exe)}, which=lambda _: on_path, home=home), str(exe))

    def test_a_named_path_that_does_not_exist_fails_and_names_the_variable(self):
        def which(_):
            raise AssertionError("a named path that is missing must not fall back to PATH")

        with self.assertRaises(MiraError) as caught:
            find_cli(env={"MIRASIM_CLI": "/nope/mirasim"}, which=which)
        self.assertIn("MIRASIM_CLI", str(caught.exception))
        self.assertIn("/nope/mirasim", str(caught.exception))


class TestInstalledAgents(unittest.TestCase):
    def test_lists_only_installed_and_rejects_bad_answers(self):
        self.assertEqual(installed_agents('{"agents": [{"id": "claude", "installed": true}, {"id": "x"}]}'), ["claude"])
        for raw in ("", "oops", "[]", "null", '{"agents": 3}'):
            with self.subTest(raw=raw), self.assertRaises(MiraError):
                installed_agents(raw)


class TestSharedAnswerHelpers(unittest.TestCase):
    """One set of helpers reads every external CLI's JSON answer and every program path an environment variable names."""

    BAD_RAW = (None, [], "", "   ", "oops", b"{}", 3)

    def test_unreadable_raw_answers_fail_with_the_callers_error(self):
        for raw in self.BAD_RAW:
            with self.subTest(raw=raw):
                with self.assertRaises(ExternalError):
                    parse_json(raw, "agents")
                with self.assertRaises(MiraError):
                    parse_json(raw, "agents", error=MiraError)
                with self.assertRaises(MiraError):
                    installed_agents(raw)

    def test_mira_reads_answers_through_the_shared_helpers(self):
        from tools import platform_mira

        for raw in self.BAD_RAW:
            with self.subTest(raw=raw), self.assertRaises(MiraError):
                platform_mira.parse(raw, "agents")
        with self.assertRaises(MiraError):
            platform_mira.field({"sessionKey": ""}, "sessionKey", str, "prompt")


if __name__ == "__main__":
    unittest.main()
