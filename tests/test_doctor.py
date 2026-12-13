import tempfile
import unittest
from pathlib import Path

from tools.doctor import run_doctor


class TestDoctor(unittest.TestCase):
    def _fake_runner(self, available):
        def runner(cmd):
            exe = cmd[0]
            if exe in available:
                return (0, available[exe], "")
            return (127, "", "not found")

        return runner

    def test_level1_passes_with_git_python_claude_and_valid_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "AGENTS.md").write_text("# rules\n", encoding="utf-8")
            (root / "CLAUDE.md").write_text("@AGENTS.md\n", encoding="utf-8")
            (root / ".yunstack").mkdir()
            (root / ".yunstack" / "workflow.yaml").write_text(
                "preset: prototype\n", encoding="utf-8"
            )
            fake = self._fake_runner(
                {"git": "git version 2.45", "claude": "1.0.0"}
            )
            report = run_doctor(project_root=root, level=1, runner=fake)
            self.assertEqual(report["fail_count"], 0, report["checks"])

    def test_level2_flags_missing_herdr_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "AGENTS.md").write_text("# rules\n", encoding="utf-8")
            (root / "CLAUDE.md").write_text("@AGENTS.md\n", encoding="utf-8")
            fake = self._fake_runner({"git": "git version 2.45", "claude": "1.0.0"})
            report = run_doctor(project_root=root, level=2, runner=fake)
            hc_checks = [c for c in report["checks"] if c["id"] == "herdr-cli"]
            self.assertEqual(len(hc_checks), 1)
            self.assertEqual(hc_checks[0]["status"], "FAIL")

    def test_level1_fails_when_no_ai_cli_installed(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = self._fake_runner({"git": "git version 2.45"})
            report = run_doctor(project_root=Path(tmp), level=1, runner=fake)
            ai_checks = [c for c in report["checks"] if c["id"] == "ai-cli"]
            self.assertEqual(ai_checks[0]["status"], "FAIL")


class TestVerificationWiring(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "AGENTS.md").write_text("# rules\n", encoding="utf-8")
        (self.root / "CLAUDE.md").write_text("@AGENTS.md\n", encoding="utf-8")
        (self.root / ".yunstack").mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def _report(self, verification_yaml, settings=None):
        (self.root / ".yunstack" / "workflow.yaml").write_text(
            "preset: personal-app\nverification:\n" + verification_yaml, encoding="utf-8"
        )
        if settings is not None:
            (self.root / ".claude").mkdir(exist_ok=True)
            (self.root / ".claude" / "settings.json").write_text(settings, encoding="utf-8")

        report = run_doctor(project_root=self.root, level=1, runner=lambda cmd: (0, "1.0.0", ""))
        return {c["id"]: c["status"] for c in report["checks"]}

    def test_empty_checks_warns(self):
        self.assertEqual(self._report("  checks: []\n")["verification-checks"], "WARN")

    def test_configured_checks_ok(self):
        self.assertEqual(self._report("  checks:\n    - python -m unittest\n")["verification-checks"], "OK")

    def test_missing_stop_hook_wiring_warns(self):
        self.assertEqual(self._report("  checks: []\n")["stop-hook"], "WARN")

    def test_stop_hook_wired_in_settings_ok(self):
        settings = '{"hooks": {"Stop": [{"hooks": [{"command": "python hooks/stop_checks.py"}]}]}}'
        self.assertEqual(self._report("  checks: []\n", settings)["stop-hook"], "OK")

    def test_switches_off_skip_wiring_checks(self):
        statuses = self._report("  stop_hook: false\n  checks: []\n")
        for check_id in ("verification-checks", "stop-hook"):
            self.assertNotIn(check_id, statuses)

    def test_missing_safety_hook_wiring_warns(self):
        self.assertEqual(self._report("  checks: []\n")["safety-hook"], "WARN")

    def test_safety_hook_wired_in_settings_ok(self):
        settings = '{"hooks": {"PreToolUse": [{"matcher": "Bash|PowerShell", "hooks": [{"command": "python hooks/safety_guard.py"}]}]}}'
        self.assertEqual(self._report("  checks: []\n", settings)["safety-hook"], "OK")

    def test_all_safety_rules_off_skips_safety_check(self):
        rules = "".join(f"    {r}: off\n" for r in (
            "push_main", "push_blocked_branch", "push_blocked_remote", "push_other", "force_push_protected",
            "delete_branch", "destructive_rm", "protected_paths", "publish", "outbound_write"))
        self.assertNotIn("safety-hook", self._report("  checks: []\nsafety_hooks:\n  rules:\n" + rules))

    def test_old_switches_off_still_need_the_hook_for_sleep(self):
        # sleep still blocks pushes and outbound actions, so the hook has work to do
        off = (
            "  checks: []\nsafety_hooks:\n  block_direct_push_main: false\n  block_destructive_rm: false\n"
            "  block_upstream_push: false\n  blocked_remotes: []\n"
            "  blocked_branches: []\n  protected_paths: []\n"
        )
        self.assertEqual(self._report(off)["safety-hook"], "WARN")


if __name__ == "__main__":
    unittest.main()


class TestNoStaleTemplateHint(unittest.TestCase):
    def test_doctor_does_not_point_to_removed_agents_template(self):
        source = (Path(__file__).resolve().parent.parent / "tools" / "doctor.py").read_text(encoding="utf-8")
        self.assertNotIn("AGENTS.md.tmpl", source)


class TestModuleCopies(unittest.TestCase):
    """doctor reminds when a project copy of a module may be out of date; it never blocks."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / ".yunstack" / "modules").mkdir(parents=True)

    def tearDown(self):
        self._tmp.cleanup()

    def report(self):
        report = run_doctor(project_root=self.root, level=1, runner=lambda cmd: (0, "1.0.0", ""))
        return report, {c["id"]: c for c in report["checks"] if c["id"].startswith("module")}

    def own(self, name, text):
        (self.root / ".yunstack" / "modules" / f"{name}.md").write_text(text, encoding="utf-8")

    def test_fresh_copy_is_ok(self):
        from tools.workflow_config import customize_module
        customize_module(self.root, "proof")
        _, found = self.report()
        self.assertEqual(found["module-proof"]["status"], "OK")

    def test_stale_copy_warns_with_a_diff_command_but_does_not_fail(self):
        self.own("decision-rules", "<!-- yunstack-module: decision-rules sha256=000000000000 -->\n# 舊版\n")
        report, found = self.report()
        item = found["module-decision-rules"]
        self.assertEqual(item["status"], "WARN")
        self.assertIn("decision-rules 的預設版有更新", item["summary"])
        self.assertIn("diff", item["fix"])
        self.assertIn("modules/decision-rules.md", item["fix"])
        others = [c for c in report["checks"] if not c["id"].startswith("module")]
        self.assertEqual(report["fail_count"], sum(c["status"] == "FAIL" for c in others))

    def test_copy_without_header_cannot_be_judged(self):
        self.own("tdd", "# 自己寫的\n")
        _, found = self.report()
        self.assertEqual(found["module-tdd"]["status"], "WARN")
        self.assertIn("無法判斷是否過期", found["module-tdd"]["summary"])

    def test_unknown_name_is_never_read(self):
        self.own("decision-rule", "# 打錯字\n")
        _, found = self.report()
        self.assertEqual(found["module-decision-rule"]["status"], "WARN")
        self.assertIn("不是已知零件", found["module-decision-rule"]["summary"])

    def test_no_project_copies_no_lines(self):
        _, found = self.report()
        self.assertEqual(found, {})
