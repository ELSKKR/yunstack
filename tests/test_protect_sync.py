"""protect_sync.py command line: the shared flag rule (bad inputs exit 2, --check never writes)."""
import tempfile
import unittest
from pathlib import Path

from tests.cli_bad_inputs import assert_bad_inputs, bad_cases, run_tool


class TestCommandLine(unittest.TestCase):
    def test_bad_command_lines_exit_2_without_writing(self):
        cases = bad_cases(("--project",), "--check", switches=("--check",)) + [(["extra"], "extra")]
        assert_bad_inputs(self, "protect_sync.py", cases)

    def test_project_with_equals_checks_that_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            for argv in (["--check", "--project", tmp], [f"--project={tmp}", "--check"]):
                with self.subTest(argv=argv):
                    result = run_tool("protect_sync.py", *argv)
                    self.assertIn(result.returncode, (0, 1), result.stdout + result.stderr)
                    self.assertFalse((Path(tmp) / ".claude").exists(), "--check must not write")


if __name__ == "__main__":
    unittest.main()
