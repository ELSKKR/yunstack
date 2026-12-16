"""Every hook reads its stdin JSON as UTF-8, also on a Windows Python whose pipes default to the locale code page."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOOKS = Path(__file__).resolve().parent.parent / "hooks"


class TestUtf8Input(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / ".yunstack").mkdir()
        (self.root / ".yunstack" / "workflow.yaml").write_text(
            "preset: personal-app\nsafety_hooks:\n  protected_paths:\n    - docs/需求決定.md\n"
            "verification:\n  checks: []\nreview:\n  acceptance: both\n", encoding="utf-8")

    def run_hook(self, payload, name, *args):
        # cp950 stands in for a Traditional Chinese Windows without UTF-8 mode, on every system
        env = {k: v for k, v in os.environ.items() if k != "PYTHONUTF8"}
        env.update(PYTHONIOENCODING="cp950:surrogateescape", CLAUDE_PROJECT_DIR=str(self.root))
        return subprocess.run([sys.executable, "-X", "utf8=0", str(HOOKS / name), *args], env=env, cwd=self.root,
                              input=json.dumps(payload, ensure_ascii=False).encode("utf-8"), capture_output=True)

    def test_safety_guard_sees_the_real_path_and_lets_a_chinese_message_through(self):
        def run(command):
            return self.run_hook({"tool_name": "PowerShell", "tool_input": {"command": command}, "cwd": str(self.root)},
                                 "safety_guard.py").returncode
        self.assertEqual(run("rm docs/需求決定.md"), 2)
        self.assertEqual(run('git commit -m "修"'), 0)

    def test_the_other_hooks_do_not_crash(self):
        for name, args, payload in (
            ("blackbox_guard.py", ["--spec", "specs/001"], {"tool_name": "Read", "tool_input": {"file_path": "docs/需求決定.md"}}),
            ("stop_checks.py", [], {"session_id": '"修"'}),
            ("protect_watch.py", [], {"tool_name": "PowerShell", "tool_use_id": "t1", "hook_event_name": "PreToolUse",
                                         "tool_input": {"command": 'git commit -m "修"'}}),
        ):
            with self.subTest(name):
                err = self.run_hook({**payload, "cwd": str(self.root)}, name, *args).stderr.decode("utf-8", "replace")
                self.assertNotIn("Error", err)


if __name__ == "__main__":
    unittest.main()
