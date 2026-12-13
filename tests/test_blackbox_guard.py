"""Tests for the blackbox-test PreToolUse hook: the tester reads only the whitelist, never the code."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from hooks.blackbox_guard import blocked
from tools.workflow_config import load_preset

REPO = Path(__file__).resolve().parent.parent
HOOK = REPO / "hooks" / "blackbox_guard.py"
SPEC = "specs/001-hello"
BLACKBOX = load_preset("personal-app")["review"]["blackbox"]  # the defaults: hide proof.md, allow README*, workflow.yaml


class GuardCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        for rel in (f"{SPEC}/spec.md", f"{SPEC}/proof.md", "README.md", ".yunstack/workflow.yaml",
                    ".yunstack/roles.yaml", "src/app.py"):
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.root / rel).write_text("x", encoding="utf-8")
        (self.root / ".yunstack" / "workflow.yaml").write_text(  # the hook reads it; with acceptance code it stands aside
            "preset: personal-app\nreview:\n  acceptance: result\n", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def check(self, tool, **tool_input):
        return blocked({"tool_name": tool, "tool_input": tool_input, "cwd": str(self.root)}, self.root, SPEC, BLACKBOX)

    def assertAllowed(self, tool, **tool_input):
        self.assertIsNone(self.check(tool, **tool_input), (tool, tool_input))

    def assertBlocked(self, tool, **tool_input):
        self.assertIsNotNone(self.check(tool, **tool_input), (tool, tool_input))

    def test_file_tools_read_only_the_whitelist(self):
        for rel in (f"{SPEC}/spec.md", "README.md", ".yunstack/workflow.yaml"):
            self.assertAllowed("Read", file_path=str(self.root / rel))
        self.assertAllowed("Read", file_path=f"{SPEC}/spec.md")  # relative to cwd
        for rel in ("src/app.py", ".yunstack/roles.yaml", f"{SPEC}/../../src/app.py"):
            self.assertBlocked("Read", file_path=str(self.root / rel))
        self.assertBlocked("Read", file_path=str(self.root.parent / "elsewhere.py"))

    def test_proof_is_hidden_inside_the_spec_folder(self):
        self.assertBlocked("Read", file_path=str(self.root / SPEC / "proof.md"))

    def test_writes_go_only_to_the_spec_folder(self):
        self.assertAllowed("Write", file_path=str(self.root / SPEC / "acceptance.md"))
        self.assertBlocked("Write", file_path=str(self.root / "src" / "app.py"))
        self.assertBlocked("Edit", file_path=str(self.root / "src" / "app.py"))
        self.assertBlocked("NotebookEdit", notebook_path=str(self.root / "src" / "n.ipynb"))

    def test_grep_needs_a_whitelisted_path_and_glob_only_lists_names(self):
        self.assertBlocked("Grep", pattern="def")  # no path = whole project
        self.assertBlocked("Grep", pattern="def", path=str(self.root / "src"))
        self.assertAllowed("Grep", pattern="Given", path=str(self.root / SPEC))
        self.assertAllowed("Glob", pattern="**/*")

    def test_shell_read_commands_are_checked(self):
        for command in (f"cat {SPEC}/spec.md", "head -n 5 README.md", "grep -n Given specs/001-hello/spec.md",
                        "npm start", "python -m http.server 8000", "ls src", "git status"):
            self.assertAllowed("Bash", command=command)
        for command in ("cat src/app.py", "npm start && cat src/app.py", "tail $FILE", "cat src/*.py",
                        "grep -rn def", "rg def", "git show HEAD", "git diff main", f"cat {SPEC}/proof.md"):
            self.assertBlocked("Bash", command=command)
        self.assertBlocked("PowerShell", command="Get-Content src\\app.py")
        self.assertAllowed("PowerShell", command=f"Get-Content {SPEC}\\spec.md")

    def test_hook_exits_2_with_the_reason_on_stderr(self):
        env = {k: v for k, v in os.environ.items() if k != "CLAUDE_PROJECT_DIR"}  # we may run inside Claude Code

        def run(path):
            payload = {"tool_name": "Read", "tool_input": {"file_path": str(path)}, "cwd": str(self.root)}
            return subprocess.run([sys.executable, str(HOOK), "--spec", SPEC], input=json.dumps(payload),
                                  capture_output=True, text=True, encoding="utf-8", cwd=self.root, env=env)
        result = run(self.root / "src" / "app.py")
        self.assertEqual(result.returncode, 2)
        self.assertIn("blackbox_guard", result.stderr)
        self.assertEqual(run(self.root / SPEC / "spec.md").returncode, 0)

    def test_broken_input_blocks(self):
        result = subprocess.run([sys.executable, str(HOOK), "--spec", SPEC], input="not json",
                                capture_output=True, text=True, encoding="utf-8", cwd=self.root)
        self.assertEqual(result.returncode, 2)


if __name__ == "__main__":
    unittest.main()
