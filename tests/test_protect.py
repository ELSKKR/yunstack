"""Protected paths beyond shell text: native Edit deny rules (A) and a before/after hash check around shell commands (D)."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tools.doctor import run_doctor
from tools.protect_sync import desired_rules, sync

REPO = Path(__file__).resolve().parent.parent
WATCH = REPO / "hooks" / "protect_watch.py"


def _config(root: Path, action: str = "block", paths=(".env", "migrations")) -> None:
    (root / ".yunstack").mkdir(exist_ok=True)
    listed = "".join(f'    - "{p}"\n' for p in paths)
    (root / ".yunstack" / "workflow.yaml").write_text(
        f"preset: personal-app\nsafety_hooks:\n  rules:\n    protected_paths: {action}\n  protected_paths:\n{listed}",
        encoding="utf-8")


class ProjectCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        _config(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def settings(self) -> dict:
        return json.loads((self.root / ".claude" / "settings.json").read_text(encoding="utf-8"))

    def write_settings(self, data: dict) -> None:
        (self.root / ".claude").mkdir(exist_ok=True)
        (self.root / ".claude" / "settings.json").write_text(json.dumps(data), encoding="utf-8")


class TestDenyRules(ProjectCase):
    def test_each_entry_covers_the_path_and_everything_under_it(self):
        self.assertEqual(desired_rules([".env", "./migrations/", "docs\\a.md"]), [
            "Edit(/.env)", "Edit(/.env/**)", "Edit(/migrations)", "Edit(/migrations/**)",
            "Edit(/docs/a.md)", "Edit(/docs/a.md/**)"])

    def test_sync_adds_rules_and_keeps_hooks_and_hand_written_rules(self):
        self.write_settings({"hooks": {"Stop": []}, "permissions": {"deny": ["Bash(rm -rf *)"]}})
        sync(self.root)
        data = self.settings()
        self.assertEqual(data["hooks"], {"Stop": []})
        self.assertEqual(data["permissions"]["deny"], [
            "Bash(rm -rf *)", "Edit(/.env)", "Edit(/.env/**)", "Edit(/migrations)", "Edit(/migrations/**)"])

    def test_sync_creates_settings_when_missing(self):
        sync(self.root)
        self.assertIn("Edit(/.env)", self.settings()["permissions"]["deny"])

    def test_removed_entry_loses_its_rule_but_hand_written_lookalike_stays(self):
        self.write_settings({"permissions": {"deny": ["Edit(/secret.txt)"]}})
        sync(self.root)
        _config(self.root, paths=(".env",))
        sync(self.root)
        self.assertEqual(self.settings()["permissions"]["deny"], ["Edit(/secret.txt)", "Edit(/.env)", "Edit(/.env/**)"])

    def test_ask_goes_to_the_ask_list_and_off_removes_everything(self):
        _config(self.root, action="ask")
        sync(self.root)
        self.assertNotIn("deny", self.settings().get("permissions", {}))
        self.assertIn("Edit(/.env)", self.settings()["permissions"]["ask"])
        _config(self.root, action="off")
        sync(self.root)
        self.assertNotIn("permissions", self.settings())

    def test_broken_settings_is_left_alone(self):
        (self.root / ".claude").mkdir()
        (self.root / ".claude" / "settings.json").write_text("{broken", encoding="utf-8")
        with self.assertRaises(ValueError):
            sync(self.root)
        self.assertEqual((self.root / ".claude" / "settings.json").read_text(encoding="utf-8"), "{broken")

    def test_cli_check_reports_drift(self):
        cli = [sys.executable, str(REPO / "tools" / "protect_sync.py"), "--project", str(self.root)]
        self.assertEqual(subprocess.run(cli + ["--check"], capture_output=True).returncode, 1)
        self.assertEqual(subprocess.run(cli, capture_output=True).returncode, 0)
        self.assertEqual(subprocess.run(cli + ["--check"], capture_output=True).returncode, 0)


class TestDoctor(ProjectCase):
    def status(self) -> dict:
        report = run_doctor(project_root=self.root, level=1, runner=lambda cmd: (0, "1.0.0", ""))
        return {c["id"]: c for c in report["checks"]}

    def test_drift_warns_with_the_sync_command(self):
        check = self.status()["protected-deny"]
        self.assertEqual(check["status"], "WARN")
        self.assertIn("protect_sync.py", check["fix"])

    def test_synced_is_ok(self):
        sync(self.root)
        self.assertEqual(self.status()["protected-deny"]["status"], "OK")

    def test_watch_hook_wiring(self):
        self.assertEqual(self.status()["protect-watch"]["status"], "WARN")
        self.write_settings({"hooks": {"PostToolUse": [{"matcher": "Bash|PowerShell", "hooks": [
            {"type": "command", "command": "python hooks/protect_watch.py"}]}]}})
        self.assertEqual(self.status()["protect-watch"]["status"], "OK")


class TestWatch(ProjectCase):
    def setUp(self):
        super().setUp()
        (self.root / ".env").write_text("A=1", encoding="utf-8")
        (self.root / "migrations").mkdir()
        (self.root / "migrations" / "001.sql").write_text("create", encoding="utf-8")

    def hook(self, event: str, tool: str = "Bash", tool_use_id: str = "toolu_1") -> subprocess.CompletedProcess:
        payload = {"hook_event_name": event, "tool_name": tool, "tool_use_id": tool_use_id,
                   "tool_input": {"command": "python -c ..."}, "cwd": str(self.root)}
        env = {**os.environ, "CLAUDE_PROJECT_DIR": str(self.root)}
        return subprocess.run([sys.executable, str(WATCH)], input=json.dumps(payload), capture_output=True,
                              text=True, encoding="utf-8", env=env)

    def around(self, change) -> str:
        self.assertEqual(self.hook("PreToolUse").returncode, 0)
        change()
        done = self.hook("PostToolUse")
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def test_changed_created_and_deleted_files_are_reported(self):
        def change():
            (self.root / ".env").write_text("A=2", encoding="utf-8")
            (self.root / "migrations" / "001.sql").unlink()
            (self.root / "migrations" / "002.sql").write_text("new", encoding="utf-8")
        out = json.loads(self.around(change))
        self.assertEqual(out["decision"], "block")
        reason = out["reason"]
        for text in (".env：內容改了", "migrations/001.sql：被刪除", "migrations/002.sql：新建",
                     "safety_hooks.rules.protected_paths", "使用者"):
            self.assertIn(text, reason)

    def test_new_file_where_nothing_was(self):
        (self.root / ".env").unlink()
        out = json.loads(self.around(lambda: (self.root / ".env").write_text("x", encoding="utf-8")))
        self.assertIn(".env：新建", out["reason"])

    def test_no_change_says_nothing_and_cleans_up(self):
        self.assertEqual(self.around(lambda: None), "")
        self.assertEqual(list((self.root / ".yunstack" / "state").rglob("*.json")), [])

    def test_off_takes_no_snapshot(self):
        _config(self.root, action="off")
        self.assertEqual(self.around(lambda: (self.root / ".env").write_text("A=2", encoding="utf-8")), "")
        self.assertFalse((self.root / ".yunstack" / "state").exists())

    def test_other_tools_are_ignored(self):
        self.assertEqual(self.hook("PreToolUse", tool="Edit").stdout, "")
        self.assertFalse((self.root / ".yunstack" / "state").exists())


class TestWiring(unittest.TestCase):
    def test_template_wires_the_watch(self):
        path = REPO / "templates" / "verification" / "claude-settings.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertIn("protect_watch.py", json.dumps(data["hooks"]["PreToolUse"]))
        (post,) = data["hooks"]["PostToolUse"]
        self.assertEqual(post["matcher"], "Bash|PowerShell")
        self.assertIn("protect_watch.py", post["hooks"][0]["command"])


if __name__ == "__main__":
    unittest.main()
