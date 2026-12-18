"""tools/ci_render.py, the spec check step as text; test_ci_templates runs the rendered
workflows and the step script itself, which needs bash."""

import unittest

from tests.cli_bad_inputs import assert_bad_inputs, bad_cases, run_tool
from tests.test_ci_templates import FAST, config
from tools.ci_render import render
from tools.workflow_config import parse_yaml_text


def spec_step(allow: bool) -> str:
    cfg = config(quality_gate={"allow_small_fix_without_spec": allow})
    cfg["testing"]["spec_check_in_ci"] = True
    fast = parse_yaml_text(render(cfg, yunstack=".")[FAST])
    steps = fast["jobs"]["fast-gate"]["steps"]
    return next(step["run"] for step in steps if "check_spec.py" in step.get("run", ""))


class TestSpecStep(unittest.TestCase):
    def test_folder_is_the_branch_name_after_the_last_slash(self):
        self.assertIn('SPEC="${BRANCH##*/}"', spec_step(True))

    def test_small_fix_on_passes_and_says_so(self):
        self.assertIn("小修，不需規格", spec_step(True))
        self.assertNotIn("exit 1", spec_step(True))

    def test_small_fix_off_fails_and_names_the_setting(self):
        run = spec_step(False)
        self.assertIn("allow_small_fix_without_spec 關著", run)
        self.assertIn("exit 1", run)



class TestAllowSmallFixValidated(unittest.TestCase):
    """Review round 1: allow_small_fix_without_spec must be true/false; "false" in quotes must not pass as on."""

    def test_non_bool_fails_the_config_check(self):
        from tools.workflow_config import load_preset, validate_config
        for bad in ("false", "true", 0, "no"):
            cfg = load_preset("personal-app")
            cfg["cicd"]["quality_gate"]["allow_small_fix_without_spec"] = bad
            self.assertTrue(any("allow_small_fix_without_spec" in e for e in validate_config(cfg)), bad)
        for good in (True, False):
            cfg = load_preset("personal-app")
            cfg["cicd"]["quality_gate"]["allow_small_fix_without_spec"] = good
            self.assertEqual(validate_config(cfg), [])


class TestCommandLine(unittest.TestCase):
    def test_bad_command_lines_exit_2_without_writing(self):
        assert_bad_inputs(self, "ci_render.py", [
            (["--no-such-flag"], "--no-such-flag"), (["-x"], "-x"), (["a", "b"], "b"), (["--help=1"], "--help")])

    def test_help_prints_the_usage(self):
        result = run_tool("ci_render.py", "-h")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertTrue(result.stdout.startswith("Render the project's GitHub Actions workflows"), result.stdout)


if __name__ == "__main__":
    unittest.main()
