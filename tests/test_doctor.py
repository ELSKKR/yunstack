import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.cli_bad_inputs import assert_bad_inputs, bad_cases, run_tool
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


class TestMiraPlatform(unittest.TestCase):
    """runtime.platform: mira checks the Mira CLI and host instead of Herdr."""

    AGENTS = '{"agents": [{"id": "claude", "installed": true}, {"id": "antigravity", "installed": false}]}'

    def _report(self, mira=(0, AGENTS, ""), platform="mira", level=2, env=None, find_cli=lambda: "mirasim"):
        calls = []

        def runner(cmd):
            calls.append(cmd)
            if "ui-cli" in cmd:
                if isinstance(mira, Exception):
                    raise mira
                return mira
            return (0, "ok 1.0", "") if cmd[0] in ("git", "claude", "agy") else (127, "", "not found")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".yunstack").mkdir()
            (root / ".yunstack" / "workflow.yaml").write_text(
                f"preset: prototype\nruntime:\n  platform: {platform}\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"MIRASIM_HOST_PORT": "4970"} if env is None else env):
                if env == {}:
                    os.environ.pop("MIRASIM_HOST_PORT", None)
                from tools import platform_mira
                with mock.patch("tools.platform_mira.find_cli", find_cli or platform_mira.find_cli):
                    report = run_doctor(project_root=root, level=level, runner=runner, herdr_app_detector=lambda: None,
                                        home=root)
        return {c["id"]: c for c in report["checks"]}, calls

    def test_ready_mira_is_ok_and_herdr_is_not_required(self):
        for level in (1, 2):
            with self.subTest(level=level):
                checks, _ = self._report(level=level)
                self.assertEqual(checks["mira"]["status"], "OK", checks["mira"])
                self.assertIn("claude", checks["mira"]["summary"])
                self.assertFalse([i for i in checks if i.startswith("herdr")])

    def test_missing_or_unreadable_mira_fails(self):
        for answer in ((127, "", "not found"), (1, "", "no host"), (0, "oops", ""), (0, "[]", ""), (0, '{"agents": null}', ""),
                       (0, '{"agents": ["claude"]}', ""), (0, '{"agents": [{"id": 3, "installed": true}]}', ""),
                       (0, '{"agents": [{"id": "claude", "installed": "yes"}]}', ""), OSError("not executable")):
            with self.subTest(answer=answer):
                checks, _ = self._report(mira=answer)
                self.assertEqual(checks["mira"]["status"], "FAIL")
                self.assertTrue(checks["mira"]["fix"])

    def test_outside_a_mira_conversation_warns_without_starting_a_private_server(self):
        checks, calls = self._report(env={})
        self.assertEqual(checks["mira"]["status"], "WARN")
        self.assertIn("MIRASIM_HOST_PORT", checks["mira"]["summary"])
        self.assertFalse([c for c in calls if "ui-cli" in c])

    def test_named_cli_that_does_not_exist_fails_like_the_platform_actions_do(self):
        """MIRASIM_CLI pointing nowhere must not be answered by another CLI on PATH."""
        checks, calls = self._report(env={"MIRASIM_HOST_PORT": "4970", "MIRASIM_CLI": "/nope/mirasim"}, find_cli=None)
        self.assertEqual(checks["mira"]["status"], "FAIL", checks["mira"])
        self.assertIn("/nope/mirasim", checks["mira"]["summary"])
        self.assertIn("MIRASIM_CLI", checks["mira"]["summary"])
        self.assertFalse([c for c in calls if "ui-cli" in c])

    def test_answers_of_the_wrong_type_fail_without_a_crash(self):
        for out in (None, "", "null", "[]", '{"agents": {}}', '{"agents": [{"id": "", "installed": true}]}'):
            with self.subTest(out=out):
                checks, _ = self._report(mira=(0, out, ""))
                self.assertEqual(checks["mira"]["status"], "FAIL", checks["mira"])

    def test_other_platforms_never_call_mira(self):
        for platform in ("herdr", "subagent", "none"):
            with self.subTest(platform=platform):
                checks, calls = self._report(platform=platform)
                self.assertNotIn("mira", checks)
                self.assertIn("herdr-cli", checks)
                self.assertFalse([c for c in calls if "ui-cli" in c])


ROLES = """roles:
  coordinator:
    engine: claude
    model: opus
    effort: high
  implementer:
    - engine: claude
      model: sonnet
      effort: medium
  reviewer_bugs:
    engine: antigravity
    model: neon
    effort: high
"""


def opus_and_sonnet(opus=400000, sonnet=400000, top=None, plugins=None):
    data = {"modelSettings": {"claude-opus-5-5": {"autoCompactWindow": opus}, "claude-opus-5": {"autoCompactWindow": "auto"},
                              "claude-opus-4-8": {"autoCompactWindow": 1}, "claude-sonnet-5-5": {"autoCompactWindow": sonnet}}}
    if top is not None:
        data["autoCompactWindow"] = top
    if plugins is not None:
        data["enabledPlugins"] = plugins
    return data


class TestMiraAccountSettings(unittest.TestCase):
    """runtime.platform: mira compares each Mira claude account's own settings.json, read only."""

    def run_doctor(self, accounts, platform="mira", roles=ROLES, project_settings=None, extra=None):
        """accounts: {name: dict (written as JSON) | str (written as is) | None (folder without settings.json)}."""
        import hashlib
        import json

        with tempfile.TemporaryDirectory() as tmp:
            root, home = Path(tmp) / "proj", Path(tmp) / "home"
            (root / ".yunstack").mkdir(parents=True)
            (root / ".yunstack" / "workflow.yaml").write_text(
                f"preset: prototype\nruntime:\n  platform: {platform}\n  autocompact_tokens: 400000\n", encoding="utf-8")
            if roles is not None:
                (root / ".yunstack" / "roles.yaml").write_text(roles, encoding="utf-8")
            for name, text in (project_settings or {}).items():
                (root / ".claude").mkdir(exist_ok=True)
                (root / ".claude" / name).write_text(json.dumps(text), encoding="utf-8")
            base = home / ".mirasim" / "agent-accounts"
            for name, data in accounts.items():
                folder = base / "claude" / name
                folder.mkdir(parents=True)
                (folder / ".credentials.json").write_text('{"token": "secret"}', encoding="utf-8")
                if data is not None:
                    (folder / "settings.json").write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
            agy = base / "antigravity" / "agy-1"
            agy.mkdir(parents=True)
            (agy / "settings.json").write_text('{"autoCompactWindow": 5}', encoding="utf-8")
            for rel, text in (extra or {}).items():
                (home / rel).parent.mkdir(parents=True, exist_ok=True)
                (home / rel).write_text(text, encoding="utf-8")

            def digest():
                return {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(home.rglob("*")) if p.is_file()}

            before = digest()
            opened = []
            real_read_text, real_open = Path.read_text, Path.open

            def read_text(path, *a, **k):
                opened.append(Path(path).name)
                return real_read_text(path, *a, **k)

            def open_(path, *a, **k):
                opened.append(Path(path).name)
                return real_open(path, *a, **k)

            def runner(cmd):
                if cmd[:3] == ["claude", "plugin", "list"]:
                    return (1, "", "no")
                if "ui-cli" in cmd:
                    return (0, '{"agents": [{"id": "claude", "installed": true}]}', "")
                return (0, "ok 1.0", "") if cmd[0] in ("git", "claude") else (127, "", "not found")

            with mock.patch.dict(os.environ, {"MIRASIM_HOST_PORT": "4970"}), \
                    mock.patch("tools.platform_mira.find_cli", lambda *a, **k: "mirasim"), \
                    mock.patch.object(Path, "read_text", read_text), mock.patch.object(Path, "open", open_):
                report = run_doctor(project_root=root, level=1, runner=runner, herdr_app_detector=lambda: None, home=home)
            self.assertEqual(digest(), before, "doctor must not change any account file")
            self.assertNotIn(".credentials.json", opened)
        return {c["id"]: c for c in report["checks"]}

    def test_every_account_matching_is_ok(self):
        checks = self.run_doctor({"claude-a": opus_and_sonnet(), "claude-b": opus_and_sonnet()})
        self.assertEqual(checks["mira-compact"]["status"], "OK", checks["mira-compact"])
        self.assertIn("2", checks["mira-compact"]["summary"])

    def test_top_level_window_is_read_when_the_model_has_none(self):
        checks = self.run_doctor({"claude-a": {"autoCompactWindow": 400000}})
        self.assertEqual(checks["mira-compact"]["status"], "OK", checks["mira-compact"])

    def test_a_full_model_name_in_roles_is_matched_exactly(self):
        roles = "roles:\n  coordinator:\n    engine: claude\n    model: claude-opus-5\n    effort: high\n"
        checks = self.run_doctor({"claude-a": opus_and_sonnet()}, roles=roles)
        self.assertEqual(checks["mira-compact"]["status"], "WARN", checks["mira-compact"])
        self.assertIn("claude-opus-5", checks["mira-compact"]["summary"])

    def test_a_different_or_missing_window_warns_with_account_model_and_both_values(self):
        checks = self.run_doctor({"claude-a": opus_and_sonnet(), "claude-b": opus_and_sonnet(sonnet="auto")})
        item = checks["mira-compact"]
        self.assertEqual(item["status"], "WARN", item)
        for word in ("claude-b", "sonnet", "auto", "400000"):
            self.assertIn(word, item["summary"])
        self.assertNotIn("claude-a", item["summary"])
        self.assertTrue(item["fix"])
        checks = self.run_doctor({"claude-a": {"modelSettings": {}}})
        self.assertEqual(checks["mira-compact"]["status"], "WARN")
        self.assertIn("claude-a", checks["mira-compact"]["summary"])

    def test_a_broken_or_missing_settings_file_warns_for_that_account_only(self):
        for broken in ("{oops", None, "[]", '{"modelSettings": []}', '{"modelSettings": {"claude-opus-5-5": 3}}'):
            with self.subTest(broken=broken):
                checks = self.run_doctor({"claude-a": opus_and_sonnet(), "claude-bad": broken})
                self.assertEqual(checks["mira-compact"]["status"], "WARN", checks["mira-compact"])
                self.assertIn("claude-bad", checks["mira-compact"]["summary"])
                self.assertNotIn("claude-a", checks["mira-compact"]["summary"])
                self.assertIn("mira-plugin", checks)
                self.assertIn("mira", checks)

    def test_a_broken_roles_file_falls_back_to_the_top_level_window_without_a_crash(self):
        for roles in ("roles: x\n", "roles:\n  a:\n    - 1\n    - s\n", "nothing: here\n", None):
            with self.subTest(roles=roles):
                checks = self.run_doctor({"claude-a": {"autoCompactWindow": 400000}}, roles=roles)
                self.assertEqual(checks["mira-compact"]["status"], "OK", checks["mira-compact"])

    def test_no_account_folder_warns(self):
        checks = self.run_doctor({})
        self.assertEqual(checks["mira-compact"]["status"], "WARN")
        self.assertEqual(checks["mira-plugin"]["status"], "WARN")
        self.assertIn(".mirasim", checks["mira-compact"]["summary"])

    def test_plugin_enabled_in_the_project_or_in_every_account(self):
        on = {"yunstack@yunstack": True}
        for case, kwargs in (
                ("project settings", {"project_settings": {"settings.json": {"enabledPlugins": on}}}),
                ("project local settings", {"project_settings": {"settings.local.json": {"enabledPlugins": on}}})):
            with self.subTest(case):
                checks = self.run_doctor({"claude-a": opus_and_sonnet()}, **kwargs)
                self.assertEqual(checks["mira-plugin"]["status"], "OK", checks["mira-plugin"])
        checks = self.run_doctor({"claude-a": opus_and_sonnet(plugins=on), "claude-b": opus_and_sonnet(plugins=on)})
        self.assertEqual(checks["mira-plugin"]["status"], "OK", checks["mira-plugin"])

    def test_plugin_missing_in_some_account_warns_and_names_it(self):
        checks = self.run_doctor({"claude-a": opus_and_sonnet(plugins={"yunstack@yunstack": True}),
                                  "claude-b": opus_and_sonnet(plugins={"yunstack@yunstack": False, "other@x": True})},
                                 project_settings={"settings.json": {"enabledPlugins": {"yunstack@yunstack": False}}})
        item = checks["mira-plugin"]
        self.assertEqual(item["status"], "WARN", item)
        self.assertIn("claude-b", item["summary"])
        self.assertNotIn("claude-a", item["summary"])
        self.assertTrue(item["fix"])

    def test_the_user_level_install_record_alone_is_not_ok_on_mira(self):
        record = {".claude/plugins/installed_plugins.json": '{"plugins": {"yunstack@yunstack": []}}'}
        checks = self.run_doctor({"claude-a": opus_and_sonnet()}, extra=record)
        self.assertEqual(checks["mira-plugin"]["status"], "WARN")
        self.assertNotEqual(checks.get("skill-claude", {}).get("status"), "OK", checks.get("skill-claude"))

    def test_other_platforms_have_neither_check(self):
        checks = self.run_doctor({"claude-a": opus_and_sonnet(opus="auto")}, platform="herdr")
        self.assertNotIn("mira-compact", checks)
        self.assertNotIn("mira-plugin", checks)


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
            "delete_branch", "destructive_rm", "protected_paths", "publish", "outbound_write", "direct_merge"))
        self.assertNotIn("safety-hook", self._report("  checks: []\nsafety_hooks:\n  rules:\n" + rules))

    def test_old_switches_off_still_need_the_hook_for_sleep(self):
        # sleep still blocks pushes and outbound actions, so the hook has work to do
        off = (
            "  checks: []\nsafety_hooks:\n  block_direct_push_main: false\n  block_destructive_rm: false\n"
            "  block_upstream_push: false\n  blocked_remotes: []\n"
            "  blocked_branches: []\n  protected_paths: []\n"
        )
        self.assertEqual(self._report(off)["safety-hook"], "WARN")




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


class TestHerdrDesktopAppCheck(unittest.TestCase):
    """Doctor checks whether the Herdr desktop app is installed; missing is WARN (not FAIL) with official install command."""

    def _base_project(self, tmp):
        root = Path(tmp)
        (root / "AGENTS.md").write_text("# rules\n", encoding="utf-8")
        (root / "CLAUDE.md").write_text("@AGENTS.md\n", encoding="utf-8")
        (root / ".yunstack").mkdir()
        (root / ".yunstack" / "workflow.yaml").write_text("preset: prototype\n", encoding="utf-8")
        return root

    def test_missing_herdr_app_warns_with_official_install_command_and_never_fails(self):
        for target_os, expected_url in (
            ("windows", "https://releases.herdr.dev/app/install.ps1"),
            ("macos", "https://releases.herdr.dev/app/install.sh"),
            ("linux", "https://releases.herdr.dev/app/install.sh"),
        ):
            with self.subTest(os=target_os), tempfile.TemporaryDirectory() as tmp:
                root = self._base_project(tmp)
                report = run_doctor(
                    project_root=root,
                    level=1,
                    runner=lambda cmd: (0, "1.0.0", ""),
                    herdr_app_detector=lambda: None,
                    target_os=target_os,
                )
                app_checks = [c for c in report["checks"] if c["id"] == "herdr-app"]
                self.assertEqual(len(app_checks), 1, report["checks"])
                self.assertEqual(app_checks[0]["status"], "WARN")
                self.assertIn(expected_url, app_checks[0]["fix"])
                self.assertEqual(report["fail_count"], 0, report["checks"])

    def test_installed_herdr_app_reports_ok(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._base_project(tmp)
            report = run_doctor(
                project_root=root,
                level=1,
                runner=lambda cmd: (0, "1.0.0", ""),
                herdr_app_detector=lambda: "/Applications/Herdr.app",
                target_os="macos",
            )
            app_checks = [c for c in report["checks"] if c["id"] == "herdr-app"]
            self.assertEqual(len(app_checks), 1)
            self.assertEqual(app_checks[0]["status"], "OK")
            self.assertIn("Herdr.app", app_checks[0]["summary"])

    def test_detect_herdr_app_checks_os_paths_and_which(self):
        from tools.doctor import detect_herdr_app

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            local_app = Path(tmp) / "localappdata"
            # Missing everywhere
            self.assertIsNone(detect_herdr_app(target_os="windows", which=lambda _: None, home=home, env={"LOCALAPPDATA": str(local_app)}))
            self.assertIsNone(detect_herdr_app(target_os="macos", which=lambda _: None, home=home, app_dirs=()))
            self.assertIsNone(detect_herdr_app(target_os="linux", which=lambda _: None, home=home))

            # Windows standard path
            win_exe = local_app / "Programs" / "herdr-app" / "herdr-app.exe"
            win_exe.parent.mkdir(parents=True)
            win_exe.write_text("", encoding="utf-8")
            self.assertEqual(
                detect_herdr_app(target_os="windows", which=lambda _: None, home=home, env={"LOCALAPPDATA": str(local_app)}),
                str(win_exe),
            )

            # macOS user Applications bundle
            mac_app = home / "Applications" / "Herdr.app"
            mac_app.mkdir(parents=True)
            self.assertEqual(detect_herdr_app(target_os="macos", which=lambda _: None, home=home, app_dirs=()), str(mac_app))

            # Linux PATH binary
            self.assertEqual(
                detect_herdr_app(target_os="linux", which=lambda name: "/usr/local/bin/herdr-app" if name == "herdr-app" else None, home=home),
                "/usr/local/bin/herdr-app",
            )


class TestHerdrRegisteredMachines(unittest.TestCase):
    """Doctor lists registered herdr machines when hc is available."""

    def test_level2_lists_registered_herdr_machines(self):
        import json

        def fake_runner(cmd):
            if cmd[:3] == ["hc", "machine", "ls"]:
                return (0, json.dumps([{"name": "local", "status": "online"}, {"name": "gem2", "status": "online"}]), "")
            if cmd[0] in ("git", "claude", "agy", "hc"):
                return (0, "1.0.0", "")
            return (127, "", "not found")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "AGENTS.md").write_text("# rules\n", encoding="utf-8")
            (root / "CLAUDE.md").write_text("@AGENTS.md\n", encoding="utf-8")
            report = run_doctor(project_root=root, level=2, runner=fake_runner)
            checks = [c for c in report["checks"] if c["id"] == "herdr-machines"]
            self.assertEqual(len(checks), 1, report["checks"])
            self.assertEqual(checks[0]["status"], "OK")
            self.assertIn("gem2", checks[0]["summary"])


class TestSkillPluginLoadCheck(unittest.TestCase):
    """Doctor checks whether yunstack Skill/plugin is actually loaded in installed Claude Code and Antigravity CLIs."""

    def test_warns_when_cli_installed_but_yunstack_plugin_not_loaded_and_ok_when_loaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "proj"
            fake_home = Path(tmp) / "home"
            root.mkdir()
            fake_home.mkdir()
            (root / "AGENTS.md").write_text("# rules\n", encoding="utf-8")
            (root / "CLAUDE.md").write_text("@AGENTS.md\n", encoding="utf-8")
            (root / ".claude").mkdir()
            (root / ".claude" / "settings.json").write_text('{"hooks": {}}', encoding="utf-8")

            def missing_plugin_runner(cmd):
                if cmd == ["claude", "--version"]:
                    return (0, "2.0.0", "")
                if cmd == ["agy", "--version"]:
                    return (0, "0.2.0", "")
                if cmd[:3] == ["claude", "plugin", "list"]:
                    return (0, "other-plugin@official\n", "")
                if cmd[:3] == ["agy", "plugin", "list"]:
                    return (0, "No plugins installed\n", "")
                if cmd[0] == "git":
                    return (0, "git version 2.47", "")
                return (127, "", "not found")

            report = run_doctor(project_root=root, level=1, runner=missing_plugin_runner, home=fake_home)
            by_id = {c["id"]: c for c in report["checks"]}
            self.assertIn("skill-claude", by_id, report["checks"])
            self.assertEqual(by_id["skill-claude"]["status"], "WARN")
            self.assertIn("claude plugin install", by_id["skill-claude"]["fix"])
            self.assertIn("重開", by_id["skill-claude"]["fix"])
            self.assertIn("skill-antigravity", by_id, report["checks"])
            self.assertEqual(by_id["skill-antigravity"]["status"], "WARN")
            self.assertIn("agy plugin install", by_id["skill-antigravity"]["fix"])

            def loaded_plugin_runner(cmd):
                if cmd[:3] == ["claude", "plugin", "list"]:
                    return (0, "yunstack@yunstack (enabled)\n", "")
                if cmd[:3] == ["agy", "plugin", "list"]:
                    return (0, "yunstack 1.0.0\n", "")
                return missing_plugin_runner(cmd)

            ok_report = run_doctor(project_root=root, level=1, runner=loaded_plugin_runner, home=fake_home)
            ok_by_id = {c["id"]: c for c in ok_report["checks"]}
            self.assertEqual(ok_by_id["skill-claude"]["status"], "OK")
            self.assertEqual(ok_by_id["skill-antigravity"]["status"], "OK")


class TestCompactWindowNullFallsBack(unittest.TestCase):
    def test_model_null_uses_top_level(self):
        from tools.doctor import _compact_window
        value, where, _ = _compact_window(
            {"modelSettings": {"claude-opus-5-5": {"autoCompactWindow": None}}, "autoCompactWindow": 400000}, "opus")
        self.assertEqual((value, where), (400000, "頂層"))


class TestCommandLine(unittest.TestCase):
    def test_bad_command_lines_exit_2_without_diagnosing(self):
        cases = bad_cases(("--level", "--project"), "--json", switches=("--json",))
        cases += [(["--level", "4"], "--level"), (["--level=x"], "--level"), (["extra"], "extra")]
        assert_bad_inputs(self, "doctor.py", cases)

    def test_help_prints_the_usage(self):
        result = run_tool("doctor.py", "--help")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertTrue(result.stdout.startswith("Cross-platform environment diagnostics"), result.stdout)


if __name__ == "__main__":
    unittest.main()
