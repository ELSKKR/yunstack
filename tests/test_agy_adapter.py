"""Tests for hooks/agy_adapter.py: Antigravity (agy) PreToolUse / Stop hooks reuse safety_guard and stop_checks."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.git_repo import TemplateRepoCase

ADAPTER = Path(__file__).resolve().parent.parent / "hooks" / "agy_adapter.py"
FAILING_CHECK = "python -c \"import sys; sys.exit(1)\""


def setUpModule():
    """An empty home: on gem2 the real one holds the force marker, which would reroute every command tested here."""
    home = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(home.cleanup)
    patcher = mock.patch.dict(os.environ, {"HOME": home.name, "USERPROFILE": home.name})
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


def run_adapter(event: str, payload, cwd: Path) -> tuple[int, dict, str]:
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    res = subprocess.run([sys.executable, str(ADAPTER), event], input=raw, cwd=cwd,
                         capture_output=True, text=True, encoding="utf-8")
    out = json.loads(res.stdout) if res.stdout.strip() else None
    return res.returncode, out, res.stderr


def pre_payload(repo: Path, command: str, bypass=None, tool: str = "run_command") -> dict:
    args = {"CommandLine": command}
    if bypass is not None:
        args["BypassSandbox"] = bypass
    return {"hookEventName": "PreToolUse", "cwd": str(repo), "workspacePaths": [str(repo)],
            "conversationId": "c1", "toolCall": {"id": "t1", "name": tool, "args": args}}


class TestPreToolUse(TemplateRepoCase):
    template = {"files": {".gitignore": ".yunstack/state/\n"}}

    def test_other_tools_pass_untouched(self):
        code, out, _ = run_adapter("pre", pre_payload(self.root, "rm -rf /", tool="view_file"), self.root)
        self.assertEqual(code, 0)
        self.assertNotEqual((out or {}).get("decision"), "deny")

    def test_safe_command_does_not_force_allow(self):
        # an empty result keeps agy's own permission prompts; "allow" would silently skip them
        code, out, _ = run_adapter("pre", pre_payload(self.root, "git status"), self.root)
        self.assertEqual(code, 0)
        self.assertEqual(out, {})

    def test_push_to_main_asks_in_default_mode(self):
        code, out, _ = run_adapter("pre", pre_payload(self.root, "git push origin main"), self.root)
        self.assertEqual(code, 0)
        self.assertEqual(out["decision"], "ask")
        self.assertIn("safety_guard", out["reason"])

    def test_push_to_main_is_denied_in_sleep_mode(self):
        (self.root / ".yunstack").mkdir(exist_ok=True)
        (self.root / ".yunstack" / "state.json").write_text('{"mode": {"name": "sleep"}}', encoding="utf-8")
        code, out, _ = run_adapter("pre", pre_payload(self.root, "git push origin main"), self.root)
        self.assertEqual(code, 0)
        self.assertEqual(out["decision"], "deny")
        self.assertIn("safety_guard", out["reason"])

    def test_bypass_only_for_git_hc_gh(self):
        for command in ("git commit -m x", "hc ls --all", "gh auth status"):
            for flag in (True, "true"):
                _, out, _ = run_adapter("pre", pre_payload(self.root, command, flag), self.root)
                self.assertNotEqual((out or {}).get("decision"), "deny", (command, flag))
        for command in ("python -m unittest", "git status; python x.py", "Remove-Item x"):
            _, out, _ = run_adapter("pre", pre_payload(self.root, command, True), self.root)
            self.assertEqual(out["decision"], "deny", command)
            self.assertIn("BypassSandbox", out["reason"])

    def test_bypass_false_string_is_not_bypass(self):
        _, out, _ = run_adapter("pre", pre_payload(self.root, "python -m unittest", "false"), self.root)
        self.assertEqual(out, {})

    def test_broken_input_fails_closed(self):
        code, out, _ = run_adapter("pre", "not json", self.root)
        self.assertEqual(code, 0)
        self.assertEqual(out["decision"], "deny")


class TestStop(TemplateRepoCase):
    template = {"files": {".gitignore": ".yunstack/state/\n"}}

    def _config(self, checks_yaml: str) -> None:
        (self.root / ".yunstack").mkdir(exist_ok=True)
        (self.root / ".yunstack" / "workflow.yaml").write_text(
            "preset: personal-app\nverification:\n  stop_hook_frequency: full\n" + checks_yaml, encoding="utf-8")

    def _payload(self, active=False) -> dict:
        return {"hookEventName": "Stop", "cwd": str(self.root), "workspacePaths": [str(self.root)],
                "conversationId": "c1", "continuationActive": active, "terminationReason": "NO_TOOL_CALL"}

    def test_failing_checks_ask_agy_to_continue(self):
        self._config(f"  checks:\n    - '{FAILING_CHECK}'\n")
        code, out, _ = run_adapter("stop", self._payload(), self.root)
        self.assertEqual(code, 0)
        self.assertEqual(out["decision"], "continue")
        self.assertIn("1/3", out["reason"])

    def test_no_checks_lets_agy_stop(self):
        self._config("  checks: []\n")
        code, out, _ = run_adapter("stop", self._payload(), self.root)
        self.assertEqual(code, 0)
        self.assertNotEqual((out or {}).get("decision"), "continue")

    def test_unknown_event_is_an_error(self):
        res = subprocess.run([sys.executable, str(ADAPTER), "nope"], input="{}", capture_output=True,
                             text=True, encoding="utf-8")
        self.assertNotEqual(res.returncode, 0)


class TestAdapterRobustness(TemplateRepoCase):
    """Review of PR #16: input encoding, POSIX shells, and a broken hooks package must never fail open."""
    template = {"files": {".gitignore": ".yunstack/state/\n",
                          ".yunstack/workflow.yaml": "preset: personal-app\nsafety_hooks:\n  protected_paths:\n    - docs/需求決定.md\n"}}

    def run_bytes(self, payload: dict, env_extra=None, adapter=ADAPTER):
        import os
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
        env.update(env_extra or {})
        res = subprocess.run([sys.executable, "-X", "utf8=0", str(adapter), "pre"],
                             input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                             cwd=self.root, env=env, capture_output=True)
        return json.loads(res.stdout.decode("utf-8"))

    def test_utf8_input_is_read_as_utf8_without_utf8_mode(self):
        out = self.run_bytes(pre_payload(self.root, 'git commit -m "修"'))
        self.assertNotIn("JSONDecodeError", json.dumps(out, ensure_ascii=False))
        out = self.run_bytes(pre_payload(self.root, "rm docs/需求決定.md"))
        self.assertEqual(out.get("decision"), "deny", out)

    def test_posix_shell_is_lexed_as_bash(self):
        sys.path.insert(0, str(ADAPTER.parent.parent))
        from hooks import agy_adapter
        from unittest import mock
        with mock.patch.object(agy_adapter, "SHELL", ("bash", "Bash")):
            out = agy_adapter.pre(pre_payload(self.root, "git status `python -c 1`", bypass=True))
            self.assertEqual(out.get("decision"), "deny", out)
            self.assertIn("python", out["reason"])

    def test_broken_hooks_package_denies_instead_of_crashing(self):
        import shutil
        copy = self.root / "adapter_copy" / "hooks"
        shutil.copytree(ADAPTER.parent, copy, ignore=shutil.ignore_patterns("__pycache__"))
        (copy / "__init__.py").write_text("raise PermissionError('模擬讀不到 hooks/__init__.py')\n", encoding="utf-8")
        out = self.run_bytes(pre_payload(self.root, "git status", bypass=True), adapter=copy / "agy_adapter.py")
        self.assertEqual(out.get("decision"), "deny", out)


class TestForcedBypass(TemplateRepoCase):
    """gem2 (a second Windows user) cannot start programs in agy's sandbox: for a user whose own home folder holds
    .yunstack/agy_force_bypass every command is rewritten to run outside it, in the project folder,
    after safety_guard checked it (user decision 2026-12-16)."""
    template = {"files": {".gitignore": ".yunstack/state/\n"}}

    def setUp(self):
        super().setUp()
        sys.path.insert(0, str(ADAPTER.parent.parent))
        from hooks import agy_adapter
        self.adapter = agy_adapter
        from unittest import mock
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.marker = Path(home.name) / ".yunstack" / "agy_force_bypass"
        self.marker.parent.mkdir()
        self.marker.write_text("yunstack\n", encoding="utf-8")
        patcher = mock.patch.dict(os.environ, {"HOME": home.name, "USERPROFILE": home.name})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_listed_user_gets_bypass_and_project_folder(self):
        from unittest import mock
        with mock.patch.object(self.adapter, "SHELL", ("powershell", "PowerShell")):
            out = self.adapter.pre(pre_payload(self.root, "python -c \"print(1)\""))
        self.assertTrue(out["overwrite"]["BypassSandbox"])
        line = out["overwrite"]["CommandLine"]
        self.assertTrue(line.startswith("Set-Location -ErrorAction Stop -LiteralPath '"), line)
        self.assertIn(str(self.root).replace("'", "''"), line)
        self.assertTrue(line.endswith("; python -c \"print(1)\""), line)
        self.assertNotEqual(out.get("decision"), "allow")  # keep agy's own prompts

    def test_bash_form_and_quotes(self):
        from unittest import mock
        with mock.patch.object(self.adapter, "SHELL", ("bash", "Bash")):
            out = self.adapter.pre(pre_payload(self.root, "ls"))
        self.assertTrue(out["overwrite"]["CommandLine"].startswith("cd "), out)
        self.assertTrue(out["overwrite"]["CommandLine"].endswith(" || exit 1; ls"), out)

    def test_safety_guard_still_blocks_and_asks(self):
        out = self.adapter.pre(pre_payload(self.root, "rm -rf /"))
        self.assertEqual(out["decision"], "deny")
        out = self.adapter.pre(pre_payload(self.root, "git push origin main"))
        self.assertEqual(out["decision"], "ask")
        self.assertTrue(out["overwrite"]["BypassSandbox"])

    def test_guard_checks_the_folder_the_command_really_runs_in(self):
        # from a subfolder the same relative path names another file than the rewritten command touches
        (self.root / ".yunstack").mkdir(exist_ok=True)
        (self.root / ".yunstack" / "workflow.yaml").write_text(
            "preset: personal-app\nsafety_hooks:\n  protected_paths:\n    - docs/需求決定.md\n", encoding="utf-8")
        (self.root / "sub").mkdir()
        for command in ("rm docs/需求決定.md", "rm -rf ."):
            payload = {**pre_payload(self.root, command), "cwd": str(self.root / "sub")}
            self.assertEqual(self.adapter.pre(payload).get("decision"), "deny", command)

    def test_command_does_not_run_when_the_folder_is_missing(self):
        line = self.adapter._in_project(str(self.root / "gone"), "echo RAN")
        shell = ["powershell", "-NoProfile", "-Command"] if self.adapter.SHELL[0] == "powershell" else ["bash", "-c"]
        res = subprocess.run([*shell, line], capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=self.root)
        self.assertNotIn("RAN", res.stdout)
        self.assertNotEqual(res.returncode, 0)

    def test_nothing_inside_the_project_or_the_environment_puts_a_user_on_the_list(self):
        import getpass
        from unittest import mock
        self.marker.unlink()
        (self.root / ".yunstack" / "state").mkdir(parents=True, exist_ok=True)
        (self.root / ".yunstack" / "state" / "agy_force_bypass.txt").write_text(getpass.getuser() + "\ngem2\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"LOGNAME": "gem2"}):
            self.assertEqual(self.adapter.pre(pre_payload(self.root, "python -c 1")), {})

    def test_unlisted_user_keeps_the_git_hc_gh_rule(self):
        self.marker.unlink()
        self.assertEqual(self.adapter.pre(pre_payload(self.root, "python -c 1")), {})
        self.assertEqual(self.adapter.pre(pre_payload(self.root, "python -c 1", bypass=True))["decision"], "deny")


if __name__ == "__main__":
    unittest.main()
