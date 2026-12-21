"""Settings panel (specs/001-settings-panel): server, saving, presets, setup.

Every test works in a temp project and a temp YUNSTACK_HOME, never the real ~/.yunstack.
"""
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from tools import settings_panel as sp
from tools import workflow_config as wc

REPO = Path(__file__).resolve().parent.parent
WORKFLOW = """# 專案設定
preset: personal-app  # 從這個 preset 開始
review:
  depth: by-risk  # 註解要留著
retro:
  max_human_items: 4
"""


def roles_text():
    return sp.default_roles_text()


class PanelCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        patcher = mock.patch.dict(os.environ, {"YUNSTACK_HOME": str(self.tmp / "home")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.root = self.tmp / "my-proj"
        (self.root / ".yunstack").mkdir(parents=True)
        (self.root / ".yunstack" / "workflow.yaml").write_text(WORKFLOW, encoding="utf-8")
        (self.root / ".yunstack" / "roles.yaml").write_text(roles_text(), encoding="utf-8")

    def serve(self, setup=False, finish_delay=0.0):
        """finish_delay: on_finish runs that much later, as a busy machine can make it."""
        self.project = sp.Project(self.root, setup=setup)
        self.finished = []
        self.finish_seen = threading.Event()  # set once on_finish has run: tests wait for it, never for a time

        def on_finish(filled):
            time.sleep(finish_delay)
            self.finished.append(filled)
            self.finish_seen.set()

        server, self.url = sp.start_server(self.project, on_finish=on_finish)
        self.addCleanup(server.server_close)  # cleanups run last-in first: shutdown, then close the socket
        self.addCleanup(server.shutdown)
        self.token = self.url.split("?t=")[1]
        self.base = self.url.split("?")[0].rstrip("/")
        return self.project

    def call(self, path, body=None, token=None, lang="zh-TW", host=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(self.base + path, data=data, method="POST" if data is not None else "GET")
        request.add_header("X-Panel-Token", self.token if token is None else token)
        request.add_header("Accept-Language", lang)
        if host:
            request.add_header("Host", host)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            with exc:  # an error response holds the socket open until closed
                return exc.code, json.loads(exc.read() or b"{}")

    def state(self, lang="zh-TW", preset=None):
        status, data = self.call("/api/state" + (f"?preset={preset}" if preset else ""), lang=lang)
        self.assertEqual(status, 200, data)
        return data

    def items(self, state=None):
        state = state or self.state()
        return {item["path"]: item for section in state["sections"] for item in section["items"]}

    def save(self, changes, **extra):
        body = {"changes": changes, "version": self.state()["version"], **extra}
        return self.call("/api/save", body)

    def workflow(self):
        return (self.root / ".yunstack" / "workflow.yaml").read_text(encoding="utf-8")


class TestServer(PanelCase):
    def test_cli_serves_this_folder_on_localhost_only(self):
        proc = subprocess.Popen([sys.executable, str(REPO / "tools" / "settings_panel.py"), "--no-browser"],
                                cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                encoding="utf-8", env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.wait, 10)  # Windows keeps the folder locked until the killed process is gone
        self.addCleanup(proc.kill)
        url = None
        deadline = time.monotonic() + 20
        while url is None and time.monotonic() < deadline:
            line = proc.stdout.readline()
            match = re.search(r"(http://\S+)", line)
            if match:
                url = match.group(1)
        self.assertIsNotNone(url, "沒印出網址")
        self.assertTrue(url.startswith("http://127.0.0.1:"))
        with urllib.request.urlopen(url, timeout=10) as response:
            page = response.read().decode("utf-8")
        self.assertIn("<title>", page)
        token = url.split("?t=")[1]
        request = urllib.request.Request(url.split("?")[0] + "api/state", headers={"X-Panel-Token": token})
        with urllib.request.urlopen(request, timeout=10) as response:
            state = json.loads(response.read())
        self.assertEqual(state["name"], "my-proj")  # the project the command was started in (拷問第 2 題)

    def test_wrong_or_missing_pass_code_is_refused_and_writes_nothing(self):
        self.serve()
        before = self.workflow()
        for token in ("", "wrong"):
            status, _ = self.call("/api/save", {"changes": {"retro.max_human_items": 9}}, token=token)
            self.assertEqual(status, 403)
            self.assertEqual(self.call("/api/state", token=token)[0], 403)
        self.assertEqual(self.workflow(), before)
        status, _ = self.call("/api/state", host="evil.example:80")
        self.assertEqual(status, 403)  # DNS rebinding: only 127.0.0.1:<port>
        other = sp.start_server(self.project)
        self.addCleanup(other[0].server_close)
        self.addCleanup(other[0].shutdown)
        self.assertNotEqual(other[1].split("?t=")[1], self.token)  # a new pass code every start

    def test_refusal_reads_the_request_first_so_the_client_gets_the_403(self):
        self.serve()  # Windows resets a connection closed with unread data: the client saw WinError 10053, not 403
        body = {"changes": {"retro.max_human_items": 9}, "pad": "x" * 8_000_000}  # big enough to reset every time
        for _ in range(3):
            self.assertEqual(self.call("/api/save", body, token="wrong")[0], 403)

    def test_every_setting_has_one_sentence_in_both_languages(self):
        missing = []
        for item in sp.all_items():
            for lang in ("zh", "en"):
                if not item["help"].get(lang) or not item["label"].get(lang):
                    missing.append(f"{item['path']} {lang}")
                for option in item.get("options", []):
                    if not item.get("nohelp") and not option.get(lang):
                        missing.append(f"{item['path']}={option['value']} {lang}")
        for name in wc.ROLE_NAMES:
            if name not in sp.TEXTS["roles"]:
                missing.append(f"roles.{name}")
        for name in wc.SAFETY_RULE_DEFAULTS:
            if name not in sp.TEXTS["rules"]:
                missing.append(f"rules.{name}")
        self.assertEqual(missing, [])

    def test_panel_covers_every_workflow_setting(self):
        """Every leaf of a preset, every role, every rule and module is on a page."""
        self.serve()
        on_page = set(self.items())

        def leaves(data, prefix=""):
            for key, value in data.items():
                path = prefix + key
                if path in ("preset", "maturity", "review.levels", "safety_hooks.rules"):
                    continue
                if isinstance(value, dict):
                    yield from leaves(value, path + ".")
                else:
                    yield path

        missing = set()
        for name in ("personal-app", "prototype", "research"):
            missing |= set(leaves(wc.load_preset(name))) - on_page
        self.assertEqual(missing, set())
        for name in wc.ROLE_NAMES:
            self.assertIn(f"roles.{name}", on_page)
        for name in wc.SAFETY_RULE_DEFAULTS:
            self.assertIn(f"safety_hooks.rules.{name}", on_page)
        for name in wc.MODULE_NAMES:
            self.assertIn(f"modules.{name}", on_page)

    def test_sandbox_driver_is_off_the_panel(self):
        self.serve()
        self.assertNotIn("testing.sandbox_driver", self.items())

    def test_engines_setting_is_off_the_panel_because_roles_decide(self):
        self.serve()
        self.assertFalse([path for path in self.items() if path.startswith("engines.")])
        with self.assertRaises(sp.PanelError):
            sp.apply_settings(self.root, changes={"engines.primary": "antigravity"})

    def test_choice_options_match_what_the_config_check_allows(self):
        allowed = {
            "runtime.platform": wc.ALLOWED_RUNTIME_PLATFORMS,
            "review.acceptance": wc.ALLOWED_ACCEPTANCE, "review.human_merge_gate": wc.ALLOWED_HUMAN_GATES,
            "testing.sandbox_level": wc.ALLOWED_SANDBOX_LEVELS, "cicd.tier": wc.ALLOWED_CICD_TIERS,
            "cicd.trigger": wc.ALLOWED_CICD_TRIGGERS, "git.remote_mode": wc.ALLOWED_REMOTE_MODES,
            "cicd.quality_gate.provider": wc.ALLOWED_QUALITY_PROVIDERS, "ui.language": wc.ALLOWED_LANGUAGES,
            "verification.stop_hook_frequency": wc.ALLOWED_STOP_HOOK_FREQUENCIES,
        }
        self.serve()
        items = self.items()
        for path, values in allowed.items():
            self.assertEqual({o["value"] for o in items[path]["options"]}, set(values), path)

    def test_stop_hook_frequency_unwritten_default_save_and_abnormal_value_rejection(self):
        # UNWRITTEN default applies when verification.stop_hook_frequency is absent
        self.assertEqual(sp.UNWRITTEN["verification.stop_hook_frequency"], "related")
        self.assertEqual(sp.setting_value({"verification": {}}, "verification.stop_hook_frequency"), "related")
        self.assertEqual(sp.setting_value({"verification": {"stop_hook_frequency": "full"}}, "verification.stop_hook_frequency"), "full")

        self.serve()
        self.assertEqual(self.items()["verification.stop_hook_frequency"]["current"], "related")

        # Valid save persists to workflow.yaml
        status, data = self.save({"verification.stop_hook_frequency": "delivery"})
        self.assertEqual(status, 200, data)
        self.assertEqual(self.items()["verification.stop_hook_frequency"]["current"], "delivery")

        # Abnormal inputs (unknown choice / wrong type) rejected with 400 and leave workflow.yaml untouched
        before = self.workflow()
        for bad in ("hourly", 123, True):
            with self.subTest(bad=bad):
                st, err = self.save({"verification.stop_hook_frequency": bad})
                self.assertEqual(st, 400)
                self.assertIn("verification.stop_hook_frequency", err["errors"])
                self.assertEqual(self.workflow(), before)

    def test_start_server_uses_short_poll_interval(self):
        project = sp.Project(self.root, setup=False)
        captured = {}

        class FakeThread:
            def __init__(self, target=None, kwargs=None, daemon=None):
                captured["target"] = target
                captured["kwargs"] = kwargs
                captured["daemon"] = daemon

            def start(self):
                captured["started"] = True

        with mock.patch("tools.settings_panel.threading.Thread", FakeThread):
            server, url = sp.start_server(project)
        self.addCleanup(server.server_close)
        self.assertTrue(url.startswith("http://127.0.0.1:"))
        self.assertTrue(captured.get("started"))
        self.assertEqual(captured.get("kwargs"), {"poll_interval": 0.01})

    def test_module_copy_makes_the_project_version(self):
        self.serve()
        status, data = self.call("/api/module-copy", {"name": "tdd"})
        self.assertEqual(status, 200, data)
        self.assertTrue((self.root / ".yunstack" / "modules" / "tdd.md").is_file())
        self.assertEqual(self.call("/api/module-copy", {"name": "../x"})[0], 400)

    def test_seven_pages_and_advanced_items(self):
        self.serve()
        state = self.state()
        self.assertEqual([s["title"] for s in state["sections"]],
                         ["派工與帳號", "審查", "崗位與模型", "安全", "測試與 CI", "零件", "Git 與其他"])
        timeout = self.items(state)["verification.check_timeout_seconds"]
        self.assertTrue(timeout["advanced"])
        self.assertIn("逾時", timeout["search"])
        self.assertIn("timeout", timeout["search"])

    def test_language_follows_browser_until_saved(self):
        self.serve()
        self.assertEqual(self.state(lang="en-US")["lang"], "en")
        self.assertEqual(self.state(lang="en-US")["sections"][0]["title"], "Dispatch & accounts")
        self.assertEqual(self.state(lang="zh-TW,zh;q=0.9")["lang"], "zh")
        status, data = self.save({"ui.language": "zh-TW"})
        self.assertEqual(status, 200, data)
        state = self.state(lang="en-US")
        self.assertEqual(state["lang"], "zh")
        self.assertEqual(state["sections"][0]["title"], "派工與帳號")

    def test_open_and_save_work_without_spawning_subprocesses(self):
        self.serve()
        initial = self.state()
        version = initial["version"]
        with mock.patch("subprocess.run", side_effect=AssertionError("save must not spawn subprocesses")), \
             mock.patch("subprocess.Popen", side_effect=AssertionError("save must not spawn subprocesses")):
            status, data = self.call("/api/save", {"changes": {"retro.max_human_items": 7}, "version": version})
            reloaded = self.state()
        self.assertEqual(status, 200, data)
        self.assertIsInstance(data.get("seconds"), float)
        self.assertGreaterEqual(data["seconds"], 0.0)
        self.assertEqual(self.items(reloaded)["retro.max_human_items"]["current"], 7)


class TestSaving(PanelCase):
    def test_errors_write_nothing_and_sit_beside_the_setting(self):
        self.serve()
        before = self.workflow()
        status, data = self.save({"retro.max_human_items": "abc"})
        self.assertEqual(status, 400)
        self.assertIn("retro.max_human_items", data["errors"])
        self.assertEqual(self.workflow(), before)
        status, data = self.save({"roles.advisor": [{"engine": "nope", "model": "x", "effort": "high"}]})
        self.assertEqual(status, 400)
        self.assertIn("roles.advisor", data["errors"])

    def test_only_changed_settings_change_and_comments_stay(self):
        self.serve()
        status, data = self.save({"retro.max_human_items": 6, "review.depth": "deep"})
        self.assertEqual(status, 200, data)
        expected = WORKFLOW.replace("max_human_items: 4", "max_human_items: 6").replace("depth: by-risk", "depth: deep")
        self.assertEqual(self.workflow(), expected)
        cfg = wc.load_workflow_config(project_root=self.root)  # the next tool run reads the new value
        self.assertEqual(cfg["review"]["depth"], "deep")

    def test_lists_with_commas_and_new_sections_round_trip(self):
        self.serve()
        checks = ["python -m unittest", "python tools/x.py --a 1,2"]
        status, data = self.save({"verification.checks": checks, "verification.slow_checks": [checks[1]],
                                  "safety_hooks.rules.publish": {"default": "block", "sleep": "block", "limit": "block"},
                                  "review.levels.lite.reviewer_bugs": 2})
        self.assertEqual(status, 200, data)
        cfg = wc.load_workflow_config(project_root=self.root)
        self.assertEqual(cfg["verification"]["checks"], checks)
        self.assertEqual(cfg["verification"]["slow_checks"], [checks[1]])
        self.assertEqual(cfg["review"]["levels"]["lite"]["reviewer_bugs"], 2)
        self.assertNotIn("verification.perf_budget", self.items())  # gone from the panel
        self.assertEqual(wc.validate_config(cfg), [])

    def test_reset_removes_the_project_value(self):
        self.serve()
        self.assertTrue(self.items()["review.depth"]["modified"])
        status, data = self.save({"review.depth": {"$reset": True}})
        self.assertEqual(status, 200, data)
        item = self.items()["review.depth"]
        self.assertFalse(item["modified"])
        self.assertEqual(item["current"], item["preset"])
        self.assertIn("# 專案設定", self.workflow())
        self.assertIn("max_human_items: 4", self.workflow())

    def test_changed_on_disk_refuses_to_save(self):
        self.serve()
        version = self.state()["version"]
        (self.root / ".yunstack" / "workflow.yaml").write_text(WORKFLOW + "# 別人改的\n", encoding="utf-8")
        status, data = self.call("/api/save", {"changes": {"retro.max_human_items": 9}, "version": version})
        self.assertEqual(status, 409)
        self.assertTrue(data["conflict"])
        self.assertTrue(self.workflow().endswith("# 別人改的\n"))

    def test_backup_before_each_save_newest_ten_outside_git(self):
        self.serve()
        for n in range(12):
            status, data = self.save({"retro.max_human_items": n % 5 + 1})
            self.assertEqual(status, 200, data)
        folder = self.root / sp.BACKUP_REL
        backups = sorted(p for p in folder.iterdir() if p.is_dir())
        self.assertEqual(len(backups), 10)
        self.assertEqual((folder / ".gitignore").read_text(encoding="utf-8"), "*\n")
        self.assertTrue((backups[-1] / "workflow.yaml").is_file())
        self.assertTrue((backups[-1] / "roles.yaml").is_file())

    def test_loosening_a_rule_needs_confirmation_tightening_does_not(self):
        self.serve()
        before = self.workflow()
        loose = {"default": "off", "sleep": "block", "limit": "ask"}  # push_main default ask -> off
        status, data = self.save({"safety_hooks.rules.push_main": loose})
        self.assertEqual(status, 409)
        self.assertEqual(data["loosen"], [{"rule": "push_main", "mode": "default", "from": "ask", "to": "off"}])
        self.assertEqual(self.workflow(), before)
        status, data = self.save({"safety_hooks.rules.push_main": loose}, confirm_loosen=True)
        self.assertEqual(status, 200, data)
        tight = {"default": "block", "sleep": "block", "limit": "block"}
        status, data = self.save({"safety_hooks.rules.push_main": tight})
        self.assertEqual(status, 200, data)

    def test_says_what_needs_a_restart(self):
        self.serve()
        status, data = self.save({"retro.max_human_items": 2})
        self.assertEqual(data["restart"], [])
        status, data = self.save({"runtime.auto_handoff": False})
        self.assertEqual(data["restart"], ["sessions"])
        status, data = self.save({"safety_hooks.protected_paths": [".env", "secret.txt"]})
        self.assertEqual(data["restart"], ["claude_settings"])

    def test_role_models_saved_to_roles_yaml(self):
        self.serve()
        status, data = self.save({"roles.reviewer_spec": [{"engine": "claude", "model": "sonnet", "effort": "medium"}],
                                  "roles.advisor": [{"engine": "antigravity", "model": "carbon", "effort": "high"}]})
        self.assertEqual(status, 200, data)
        roles = wc.parse_yaml_text((self.root / ".yunstack" / "roles.yaml").read_text(encoding="utf-8"))["roles"]
        self.assertEqual(roles["reviewer_spec"], {"engine": "claude", "model": "sonnet", "effort": "medium"})
        self.assertEqual(roles["advisor"], {"engine": "antigravity", "model": "carbon", "effort": "high"})
        self.assertEqual(wc.validate_roles({"roles": roles}), [])

    def test_recommendations_are_read_not_written(self):
        rec = {"review.depth": {"value": "deep", "reason": "需求決定 Q3：上線服務"},
               "not.a.setting": {"value": 1, "reason": "x"}, "review.max_rounds": {"value": 2}}
        (self.root / sp.RECOMMEND_REL).write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
        before = self.workflow()
        self.serve()
        self.assertEqual(self.state()["recommendations"], {"review.depth": rec["review.depth"]})
        self.assertEqual(self.workflow(), before)


class TestOldSafetySwitches(PanelCase):
    """Review round 5: an old switch drives a rule (or blocked_remotes), so it counts as the project's value."""

    def setUp(self):
        super().setUp()
        (self.root / ".yunstack" / "workflow.yaml").write_text(
            WORKFLOW + "safety_hooks:\n  block_destructive_rm: false\n  block_upstream_push: true\n", encoding="utf-8")

    def test_old_switch_marks_the_rule_modified(self):
        self.serve()
        items = self.items()
        rule = items["safety_hooks.rules.destructive_rm"]
        self.assertNotEqual(rule["current"], rule["preset"])
        self.assertTrue(rule["modified"])
        remotes = items["safety_hooks.blocked_remotes"]
        self.assertIn("upstream", remotes["current"])
        self.assertTrue(remotes["modified"])

    def test_reset_removes_the_old_switch_too(self):
        self.serve()  # the page sends $reset even when the user had an unsaved change first
        status, data = self.save({"safety_hooks.rules.destructive_rm": {"$reset": True},
                                  "safety_hooks.blocked_remotes": {"$reset": True}})
        self.assertEqual(status, 200, data)
        self.assertNotIn("block_destructive_rm", self.workflow())
        self.assertNotIn("block_upstream_push", self.workflow())
        items = self.items()
        for path in ("safety_hooks.rules.destructive_rm", "safety_hooks.blocked_remotes"):
            self.assertFalse(items[path]["modified"], path)
            self.assertEqual(items[path]["current"], items[path]["preset"], path)

    def test_setting_the_rule_replaces_the_old_switch(self):
        self.serve()
        value = {"default": "ask", "sleep": "block", "limit": "ask"}
        status, data = self.save({"safety_hooks.rules.destructive_rm": value})
        self.assertEqual(status, 200, data)
        self.assertNotIn("block_destructive_rm", self.workflow())
        self.assertEqual(self.items()["safety_hooks.rules.destructive_rm"]["current"], value)

    def test_preset_switch_keeps_the_old_switch_value(self):
        self.serve()
        status, preview = self.call("/api/preset-preview", {"preset": "prototype"})
        self.assertEqual(status, 200, preview)
        rows = {row["path"]: row for row in preview["rows"]}
        self.assertTrue(rows["safety_hooks.rules.destructive_rm"]["kept"])


class TestOldReportOverviewKey(PanelCase):
    """: the old review.report_overview drives review.completion_report on load,
 so like an old switch it counts as the project's value, and a reset or a save takes it away."""

    def write_old(self, value):
        (self.root / ".yunstack" / "workflow.yaml").write_text(
            WORKFLOW.replace("review:\n", f"review:\n  report_overview: {value}\n"), encoding="utf-8")

    def test_old_false_marks_the_new_switch_modified(self):
        self.write_old("false")
        self.serve()
        item = self.items()["review.completion_report"]
        self.assertIs(item["current"], False)
        self.assertTrue(item["modified"])

    def test_reset_removes_the_old_key(self):
        self.write_old("false")
        self.serve()
        status, data = self.save({"review.completion_report": {"$reset": True}})
        self.assertEqual(status, 200, data)
        self.assertNotIn("report_overview", self.workflow())
        self.assertIn("depth: by-risk  # 註解要留著", self.workflow())
        item = self.items()["review.completion_report"]
        self.assertFalse(item["modified"])
        self.assertIs(item["current"], True)

    def test_saving_the_new_switch_replaces_the_old_key(self):
        for old in ("false", "true"):
            with self.subTest(old=old):
                self.write_old(old)
                self.serve()
                status, data = self.save({"review.completion_report": True})
                self.assertEqual(status, 200, data)
                self.assertNotIn("report_overview", self.workflow())
                self.assertIs(wc.parse_yaml_text(self.workflow())["review"]["completion_report"], True)

    def test_preset_switch_keeps_the_old_key_value(self):
        self.write_old("false")
        self.serve()
        status, preview = self.call("/api/preset-preview", {"preset": "prototype"})
        self.assertEqual(status, 200, preview)
        rows = {row["path"]: row for row in preview["rows"]}
        self.assertTrue(rows["review.completion_report"]["kept"])

    def test_old_key_with_a_wrong_value_is_cleared_by_saving_the_new_switch(self):
        self.write_old("maybe")  # not true/false: load leaves it, validate_config names it as removed
        self.serve()
        self.assertTrue(self.items()["review.completion_report"]["modified"])
        status, data = self.save({"review.completion_report": False})
        self.assertEqual(status, 200, data)
        self.assertNotIn("report_overview", self.workflow())
        self.assertIs(self.items()["review.completion_report"]["current"], False)


class TestOldReportOverviewKeyInPresets(PanelCase):
    """: a user preset still writing review.report_overview is converted wherever settings
 are read (wc.convert_old_keys): the project using it, the preset editor, and the preset-switch preview.
 Calls the Project directly, no server."""

    def setUp(self):
        super().setUp()
        presets = self.tmp / "home" / "presets"
        presets.mkdir(parents=True)
        (presets / "mine.yaml").write_text("# yunstack preset: mine\nbase: personal-app\nreview:\n"
                                           "  report_overview: false\n", encoding="utf-8")
        (self.root / ".yunstack" / "workflow.yaml").write_text("preset: mine\n", encoding="utf-8")
        self.project = sp.Project(self.root)

    def rows(self, target):
        return {i["path"]: i for s in self.project.state("zh", target)["sections"] for i in s["items"]}

    def test_load_preset_converts_the_old_key(self):
        cfg = wc.load_preset("mine")
        self.assertIs(cfg["review"]["completion_report"], False)
        self.assertNotIn(wc.OLD_REPORT_SWITCH, cfg["review"])
        self.assertIs(wc.load_workflow_config(project_root=self.root)["review"]["completion_report"], False)

    def test_project_on_the_preset_shows_the_preset_value(self):
        item = self.rows(sp.Target(self.project))["review.completion_report"]
        self.assertEqual((item["current"], item["preset"], item["modified"]), (False, False, False))

    def test_preset_editor_shows_and_saves(self):
        target = sp.Target(self.project, preset="mine")
        item = self.rows(target)["review.completion_report"]
        self.assertEqual((item["current"], item["preset"], item["modified"]), (False, True, True))
        status, body = self.project.save({"retro.max_human_items": 7}, version=None, target=target)
        self.assertEqual(status, 200, body)

    def test_preset_switch_preview_lists_the_change(self):
        rows = {r["path"]: r for r in self.project.preset_preview("prototype")["rows"]}
        self.assertEqual((rows["review.completion_report"]["old"], rows["review.completion_report"]["new"]),
                         (False, True))

    def test_written_new_key_in_the_same_preset_wins(self):
        (self.tmp / "home" / "presets" / "mine.yaml").write_text(
            "# yunstack preset: mine\nbase: personal-app\nreview:\n  report_overview: false\n  completion_report: true\n",
            encoding="utf-8")
        self.assertIs(wc.load_preset("mine")["review"]["completion_report"], True)
        item = self.rows(sp.Target(self.project, preset="mine"))["review.completion_report"]
        self.assertIs(item["current"], True)

    def test_old_key_with_a_wrong_value_is_still_reported(self):
        (self.tmp / "home" / "presets" / "mine.yaml").write_text(
            "# yunstack preset: mine\nbase: personal-app\nreview:\n  report_overview: maybe\n", encoding="utf-8")
        errors = wc.validate_config(wc.load_workflow_config(project_root=self.root))
        self.assertTrue(any("review.report_overview" in e for e in errors), errors)
        status, body = self.project.save({"retro.max_human_items": 7}, version=None,
                                         target=sp.Target(self.project, preset="mine"))
        self.assertEqual(status, 400, body)


class TestPresets(PanelCase):
    def test_switch_lists_changes_and_keeps_project_values(self):
        self.serve()
        self.save({"review.depth": "deep"})
        status, preview = self.call("/api/preset-preview", {"preset": "prototype"})
        self.assertEqual(status, 200, preview)
        rows = {row["path"]: row for row in preview["rows"]}
        self.assertTrue(rows)
        self.assertTrue(rows["review.depth"]["kept"])  # listed even though both presets say by-risk (spec scenario)
        self.assertEqual((rows["review.depth"]["old"], rows["review.depth"]["new"]), ("deep", "deep"))
        status, data = self.call("/api/preset-apply", {"preset": "prototype", "version": self.state()["version"],
                                                       "confirm_loosen": True})
        self.assertEqual(status, 200, data)
        cfg = wc.load_workflow_config(project_root=self.root)
        self.assertEqual((cfg["preset"], cfg["review"]["depth"]), ("prototype", "deep"))
        status, data = self.call("/api/preset-apply", {"preset": "personal-app", "version": self.state()["version"],
                                                       "adopt": ["review.depth"], "confirm_loosen": True})
        self.assertEqual(status, 200, data)
        self.assertNotIn("depth:", self.workflow())  # took the new preset's value

    def test_new_preset_is_base_plus_changes_for_every_project(self):
        self.serve()
        for bad in ("../x", "a/b", "personal-app", ""):
            self.assertEqual(self.call("/api/preset-new", {"name": bad, "base": "personal-app"})[0], 400, bad)
        status, data = self.call("/api/preset-new", {"name": "mine", "base": "personal-app", "help": "我的"})
        self.assertEqual(status, 200, data)
        status, data = self.call("/api/save", {"changes": {"review.max_rounds": 7}, "preset_target": "mine"})
        self.assertEqual(status, 200, data)
        text = (wc.user_presets_dir() / "mine.yaml").read_text(encoding="utf-8")
        self.assertIn("base: personal-app", text)
        self.assertEqual(wc.load_preset("mine")["review"]["max_rounds"], 7)
        self.assertIn("mine", [p["value"] for p in self.state()["presets"]])

    def test_builtin_edit_is_an_override_and_factory_reset_drops_it(self):
        self.serve()
        builtin_file = wc.PRESETS_DIR / "personal-app.yaml"
        before = builtin_file.read_bytes()
        status, data = self.call("/api/save", {"changes": {"review.max_rounds": 8}, "preset_target": "personal-app"})
        self.assertEqual(status, 200, data)
        self.assertEqual(builtin_file.read_bytes(), before)
        self.assertEqual(wc.load_preset("personal-app")["review"]["max_rounds"], 8)
        self.assertEqual(self.call("/api/preset-reset", {"name": "personal-app"})[0], 200)
        self.assertNotEqual(wc.load_preset("personal-app")["review"]["max_rounds"], 8)

    def test_rename_keeps_old_name_working_and_moves_this_project(self):
        self.serve()
        self.call("/api/preset-new", {"name": "mine", "base": "personal-app"})
        self.save({"preset": "mine"})
        other = self.tmp / "other" / ".yunstack"
        other.mkdir(parents=True)
        (other / "workflow.yaml").write_text("preset: mine\n", encoding="utf-8")
        status, data = self.call("/api/preset-rename", {"old": "mine", "new": "ours"})
        self.assertEqual(status, 200, data)
        self.assertIn("preset: ours", self.workflow())
        cfg = wc.load_workflow_config(project_root=other.parent)
        self.assertEqual(cfg["preset"], "ours")
        self.assertEqual(wc.validate_config(cfg), [])

    def test_delete_hides_builtins_and_really_deletes_your_own(self):
        self.serve()
        self.assertEqual(self.call("/api/preset-delete", {"name": "research"})[0], 200)
        presets = {p["value"]: p for p in self.state()["presets"]}
        self.assertTrue(presets["research"]["hidden"])
        self.assertEqual(self.call("/api/preset-unhide", {"name": "research"})[0], 200)
        self.assertFalse({p["value"]: p for p in self.state()["presets"]}["research"]["hidden"])
        self.call("/api/preset-new", {"name": "mine", "base": "prototype"})
        self.assertEqual(self.save({"preset": "mine"}, confirm_loosen=True)[0], 200)
        status, data = self.call("/api/preset-delete", {"name": "mine"})
        self.assertEqual(status, 400)  # this project uses it: pick another one first, or the panel could not read it
        self.assertIn("mine", data["error"])
        self.assertEqual(self.save({"preset": "personal-app"})[0], 200)
        other = self.tmp / "other-proj"  # another project still naming it
        (other / ".yunstack").mkdir(parents=True)
        (other / ".yunstack" / "workflow.yaml").write_text("preset: mine\n", encoding="utf-8")
        self.assertEqual(self.call("/api/preset-delete", {"name": "mine"})[0], 200)
        self.assertNotIn("mine", [p["value"] for p in self.state()["presets"]])
        home = Path(os.environ["YUNSTACK_HOME"]) / "presets"
        self.assertEqual(sorted(p.name for p in home.iterdir() if p.name != "_index.json"), [])  # gone, no _deleted/
        with self.assertRaises(FileNotFoundError) as caught:  # the project using it now says which preset and how to pick again
            wc.load_workflow_config(project_root=other)
        message = str(caught.exception)
        self.assertIn("'mine'", message)
        self.assertIn("preset:", message)
        self.assertIn("personal-app", message)  # lists what can be picked instead


class TestPresetBase(PanelCase):
    def test_renamed_builtin_keeps_presets_built_on_it_and_panel_agrees(self):
        self.serve()
        home = Path(os.environ["YUNSTACK_HOME"]) / "presets"
        self.assertEqual(self.save({"retro.max_human_items": 9}, preset_target="personal-app")[0], 200)  # override of a built-in
        self.call("/api/preset-new", {"name": "mine", "base": "personal-app"})
        self.assertEqual(self.call("/api/preset-rename", {"old": "personal-app", "new": "yy"})[0], 200)
        self.assertIn("base: yy", (home / "mine.yaml").read_text(encoding="utf-8"))
        self.assertEqual(wc.load_preset("mine")["retro"]["max_human_items"], 9)  # not the factory value
        panel_base = sp.Target(self.project, "mine").base()
        self.assertEqual(panel_base["retro"], wc.load_preset("yy")["retro"])

    def test_old_base_name_in_a_preset_file_follows_the_rename_table(self):
        home = Path(os.environ["YUNSTACK_HOME"]) / "presets"
        home.mkdir(parents=True)
        (home / "yy.yaml").write_text("base: personal-app\nretro:\n  max_human_items: 9\n", encoding="utf-8")
        (home / "mine.yaml").write_text("base: personal-app\n", encoding="utf-8")  # written before the rename
        (home / "_index.json").write_text('{"renamed": {"personal-app": "yy"}, "hidden": ["personal-app"]}', encoding="utf-8")
        self.serve()
        self.assertEqual(wc.load_preset("mine")["retro"]["max_human_items"], 9)
        self.assertEqual(wc.load_preset("yy")["retro"]["max_human_items"], 9)  # yy's own base is still the factory one
        self.assertEqual(sp.Target(self.project, "mine").base()["retro"], wc.load_preset("yy")["retro"])


    def test_rename_follows_every_way_base_can_be_written(self):
        """021: quotes or a trailing comment on `base:` used to keep the old name, so unhiding the old one
 later changed what the preset reads."""
        home = Path(os.environ["YUNSTACK_HOME"]) / "presets"
        home.mkdir(parents=True)
        files = {
            "plain": "base: personal-app\n",
            "commented": "# my notes\nbase: personal-app  # built on the app preset\nretro:\n  max_human_items: 9  # keep\n",
            "double": 'base: "personal-app" # quoted\n',
            "single": "base: 'personal-app'\n",
            "spaced": "base  :   personal-app   \n",
            "other": "base: team-prod  # personal-app is not its base\n",
        }
        for stem, text in files.items():
            (home / f"{stem}.yaml").write_text(text, encoding="utf-8")
        (home / "personal-app.yaml").write_text("git:\n  main_branch: trunk\n", encoding="utf-8")
        before = {stem: wc.load_preset(stem) for stem in files}
        sp.rename_preset("personal-app", "yy")
        for stem in files:
            with self.subTest(stem=stem):
                text = (home / f"{stem}.yaml").read_text(encoding="utf-8")
                data = wc.parse_yaml_text(text)
                self.assertEqual(wc.preset_base(data, stem), "team-prod" if stem == "other" else "yy")
                old_lines = [l for l in files[stem].splitlines() if not l.lstrip().startswith("base")]
                self.assertEqual([l for l in text.splitlines() if not l.lstrip().startswith("base")], old_lines)
        self.assertIn("# built on the app preset", (home / "commented.yaml").read_text(encoding="utf-8"))
        self.assertIn("# quoted", (home / "double.yaml").read_text(encoding="utf-8"))
        self.assertEqual((home / "other.yaml").read_text(encoding="utf-8"), files["other"])
        sp.unhide_preset("personal-app")
        for stem in files:
            with self.subTest(after_unhide=stem):
                after = wc.load_preset(stem)
                self.assertEqual({k: v for k, v in after.items() if k != "preset"},
                                 {k: v for k, v in before[stem].items() if k != "preset"})

    def test_rename_follows_a_base_written_under_an_earlier_name(self):
        """A file still naming the built-in that was renamed to yy reads yy; renaming yy again must move it too,
 or unhiding the built-in later sends it back to the factory values."""
        home = Path(os.environ["YUNSTACK_HOME"]) / "presets"
        home.mkdir(parents=True)
        (home / "yy.yaml").write_text("base: personal-app\ngit:\n  main_branch: trunk\n", encoding="utf-8")
        (home / "mine.yaml").write_text("base: personal-app  # written before the first rename\n", encoding="utf-8")
        (home / "_index.json").write_text('{"renamed": {"personal-app": "yy"}, "hidden": ["personal-app"]}',
                                          encoding="utf-8")
        before = wc.load_preset("mine")
        self.assertEqual(before["git"]["main_branch"], "trunk")
        sp.rename_preset("yy", "zz")
        sp.unhide_preset("personal-app")
        after = wc.load_preset("mine")
        self.assertEqual(after["git"]["main_branch"], "trunk")
        self.assertIn("# written before the first rename", (home / "mine.yaml").read_text(encoding="utf-8"))

class TestAutoArchivePanel(PanelCase):
    KEEP = "runtime.auto_archive_keep"

    def test_shows_the_default_and_saves_both_settings(self):
        self.serve()
        rows = self.items()
        self.assertEqual((rows["runtime.auto_archive"]["current"], rows["runtime.auto_archive"]["preset"]), (True, True))
        self.assertEqual((rows[self.KEEP]["current"], rows[self.KEEP]["preset"]), ([], []))
        self.assertEqual(rows[self.KEEP]["checks"], list(wc.ROLE_NAMES))  # picked from a list, not typed
        status, data = self.save({"runtime.auto_archive": False, self.KEEP: ["advisor", "coordinator"]})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["restart"], [])  # read every time a session is accepted: nothing to restart
        cfg = wc.load_valid_config(project_root=self.root)
        self.assertIs(cfg["runtime"]["auto_archive"], False)
        self.assertEqual(cfg["runtime"]["auto_archive_keep"], ["advisor", "coordinator"])
        self.assertEqual(self.items()[self.KEEP]["current"], ["advisor", "coordinator"])

    def test_unknown_role_is_not_saved_and_is_named_beside_the_setting(self):
        self.serve()
        before = self.workflow()
        status, data = self.save({self.KEEP: ["advizor"]})
        self.assertEqual(status, 400)
        self.assertIn("advizor", data["errors"][self.KEEP])
        self.assertEqual(self.workflow(), before)

    def test_unattended_apply_takes_one_role_or_a_json_list(self):
        for value, want in (("advisor", ["advisor"]), ('["advisor", "implementer"]', ["advisor", "implementer"])):
            with self.subTest(value=value):
                path, parsed = sp.parse_set_arg(f"{self.KEEP}={value}")
                sp.apply_settings(self.root, changes={path: parsed})
                self.assertEqual(wc.load_valid_config(project_root=self.root)["runtime"]["auto_archive_keep"], want)
        with self.assertRaisesRegex(sp.PanelError, "advizor"):
            sp.apply_settings(self.root, changes={self.KEEP: "advizor"})

    def test_a_preset_can_hold_the_settings(self):
        self.serve()
        self.call("/api/preset-new", {"name": "mine", "base": "personal-app"})
        status, data = self.save({self.KEEP: ["advisor"]}, preset_target="mine")
        self.assertEqual(status, 200, data)
        self.assertEqual(wc.load_preset("mine")["runtime"]["auto_archive_keep"], ["advisor"])


class TestRenamedPresetWithBetaPrefix(PanelCase):
    """`preset: beta/<old name>` reads the renamed preset everywhere, the same as `preset: <old name>`."""

    def setUp(self):
        super().setUp()
        home = Path(os.environ["YUNSTACK_HOME"]) / "presets"
        home.mkdir(parents=True)
        (home / "newname.yaml").write_text("base: personal-app\ngit:\n  main_branch: trunk\nretro:\n  max_human_items: 9\n",
                                           encoding="utf-8")
        (home / "_index.json").write_text('{"renamed": {"team-prod": "newname"}, "hidden": ["team-prod"]}', encoding="utf-8")

    def rows(self, preset):
        (self.root / ".yunstack" / "workflow.yaml").write_text(f"preset: {preset}\n", encoding="utf-8")
        project = sp.Project(self.root)
        state = project.state("zh", sp.Target(project))
        return {i["path"]: (i["current"], i["preset"]) for s in state["sections"] for i in s["items"]}

    def test_current_and_preset_values_both_follow_the_new_name(self):
        rows = self.rows("beta/team-prod")
        self.assertEqual(rows["retro.max_human_items"], (9, 9))
        self.assertEqual(rows["git.main_branch"], ("trunk", "trunk"))
        self.assertEqual(rows, self.rows("team-prod"))

    def test_setup_compares_the_main_branch_with_the_renamed_preset(self):
        for detected, written in (("trunk", False), ("main", True)):
            with self.subTest(detected=detected), tempfile.TemporaryDirectory() as tmp:
                with mock.patch("tools.settings_panel.detect_default_branch", return_value=detected):
                    lines = sp.apply_settings(tmp, setup=True, preset="beta/team-prod", roles_template="single-claude")
                self.assertEqual(any("main_branch" in line for line in lines), written, lines)

    def test_renaming_moves_a_project_written_with_the_prefix(self):
        (self.root / ".yunstack" / "workflow.yaml").write_text("preset: beta/newname\n", encoding="utf-8")
        self.serve()
        self.assertEqual(self.call("/api/preset-rename", {"old": "newname", "new": "third"})[0], 200)
        self.assertIn("preset: third", self.workflow())


class TestBlankPresetBase(PanelCase):
    """`base:` written but not a preset name is a mistake in that file: the panel stays open and says so, like load_preset."""

    def test_marked_broken_with_the_same_reason_and_editing_says_it(self):
        home = Path(os.environ["YUNSTACK_HOME"]) / "presets"
        home.mkdir(parents=True)
        cases = [("mine", 'base: ""\n'), ("research", "base:\nreview:\n  max_rounds: 9\n")]
        cases += [(name, f"base: {value}\n") for name in ("mine", "research") for value in ("false", "0", "[]", "{}")]
        for name, text in cases:
            with self.subTest(name=name, text=text):
                (home / f"{name}.yaml").write_text(text, encoding="utf-8")
                with self.assertRaises(ValueError) as caught:
                    wc.load_preset(name)
                self.serve()
                broken = {p["value"]: p for p in self.state()["presets"]}[name]["broken"]
                self.assertEqual(broken, str(caught.exception))
                self.assertIn("base:", broken)
                status, data = self.call(f"/api/state?preset={name}")
                self.assertEqual((status, data.get("error")), (400, broken))
                status, data = self.call("/api/save", {"changes": {"review.max_rounds": 8}, "preset_target": name})
                self.assertEqual((status, data.get("error")), (400, broken))

    def test_edited_text_with_a_wrong_base_is_never_read_as_its_own_base(self):
        target = sp.Target(sp.Project(self.root), "research")
        for value in ("false", "0", "[]", "{}", '""', ""):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "base:"):
                target.base(f"base: {value}\n")

    def test_a_preset_named_like_a_number_or_true_can_still_be_a_base(self):
        self.serve()
        for name in ("123", "true", "null"):
            with self.subTest(name=name):
                child, renamed = f"on-{name}", f"new-{name}"
                for body in ({"name": name, "base": "personal-app"}, {"name": child, "base": name}):
                    status, data = self.call("/api/preset-new", body)
                    self.assertEqual(status, 200, data)
                self.assertEqual(wc.load_preset(child)["preset"], child)
                self.assertEqual(self.state(preset=child)["target"]["base"], name)
                self.assertEqual(self.call("/api/preset-rename", {"old": name, "new": renamed})[0], 200)
                self.assertEqual(self.state(preset=child)["target"]["base"], renamed)
        self.assertEqual(self.call("/api/preset-rename", {"old": "new-123", "new": "456"})[0], 200)
        self.assertEqual(self.state(preset="on-123")["target"]["base"], "456")

    def test_unwritten_base_edits_an_override_on_the_factory_preset(self):
        home = Path(os.environ["YUNSTACK_HOME"]) / "presets"
        home.mkdir(parents=True)
        factory = wc.load_preset("research")
        (home / "research.yaml").write_text("review:\n  max_rounds: 9\n", encoding="utf-8")
        self.serve()
        state = self.state(preset="research")
        self.assertEqual(state["target"]["base"], "research")
        rows = self.items(state)
        self.assertEqual((rows["review.max_rounds"]["current"], rows["review.max_rounds"]["preset"]),
                         (9, factory["review"]["max_rounds"]))
        self.assertEqual({p["value"]: p for p in state["presets"]}["research"]["broken"], "")


class TestDeleteInUse(PanelCase):
    """ (審查第 2 輪使用者定): a preset anything visible still uses cannot be deleted, and the panel says who
 before the delete button is pressed."""

    def in_use(self, name):
        return {p["value"]: p for p in self.state()["presets"]}[name]["in_use"]

    def test_a_base_of_the_project_preset_is_blocked(self):
        self.serve()
        self.call("/api/preset-new", {"name": "a", "base": "personal-app"})
        self.call("/api/preset-new", {"name": "mine", "base": "a"})
        self.assertEqual(self.save({"preset": "mine"})[0], 200)
        status, data = self.call("/api/preset-delete", {"name": "a"})
        self.assertEqual(status, 400, data)
        self.assertIn("mine", data["error"])
        self.assertTrue(any("mine" in why for why in self.in_use("a")), self.in_use("a"))
        self.assertTrue((wc.user_presets_dir() / "a.yaml").is_file())
        self.state()  # the panel still opens

    def test_b_project_naming_the_old_name_of_a_renamed_preset_is_blocked(self):
        self.serve()
        self.call("/api/preset-new", {"name": "a", "base": "personal-app"})
        self.assertEqual(self.call("/api/preset-rename", {"old": "a", "new": "b"})[0], 200)
        (self.root / ".yunstack" / "workflow.yaml").write_text("preset: a\n", encoding="utf-8")  # written before the rename
        status, data = self.call("/api/preset-delete", {"name": "b"})
        self.assertEqual(status, 400, data)
        self.assertIn("a", data["error"])
        self.assertTrue(self.in_use("b"))
        self.state()

    def test_another_preset_built_on_it_is_blocked(self):
        self.serve()
        self.call("/api/preset-new", {"name": "a", "base": "personal-app"})
        self.call("/api/preset-new", {"name": "x", "base": "a"})
        status, data = self.call("/api/preset-delete", {"name": "a"})
        self.assertEqual(status, 400, data)
        self.assertIn("x", data["error"])
        self.assertTrue(any("x" in why for why in self.in_use("a")), self.in_use("a"))
        self.assertEqual(self.in_use("x"), [])
        self.assertEqual(self.call("/api/preset-delete", {"name": "x"})[0], 200)  # nothing uses x
        self.assertEqual(self.call("/api/preset-delete", {"name": "a"})[0], 200)  # nor a, now

    def test_a_broken_preset_file_does_not_stop_the_panel_and_says_which_file(self):
        home = Path(os.environ["YUNSTACK_HOME"]) / "presets"  # 審查第 3 輪: one bad file nobody uses
        home.mkdir(parents=True)
        (home / "bad.yaml").write_text("- a\n", encoding="utf-8")
        self.serve()
        self.call("/api/preset-new", {"name": "ok", "base": "personal-app"})
        presets = {p["value"]: p for p in self.state()["presets"]}
        self.assertIn("bad.yaml", presets["bad"]["broken"])
        self.assertEqual(presets["ok"]["broken"], "")
        self.assertEqual(self.call("/api/preset-delete", {"name": "bad"})[0], 200)  # the panel can remove it
        self.assertFalse((home / "bad.yaml").exists())

    def test_missing_base_error_points_at_the_preset_file_not_the_project(self):
        home = Path(os.environ["YUNSTACK_HOME"]) / "presets"
        home.mkdir(parents=True)
        (home / "mine.yaml").write_text("base: a\n", encoding="utf-8")  # a deleted by hand
        (self.root / ".yunstack" / "workflow.yaml").write_text("preset: mine\n", encoding="utf-8")
        with self.assertRaises(FileNotFoundError) as caught:
            wc.load_workflow_config(project_root=self.root)
        message = str(caught.exception)
        self.assertIn("mine", message)
        self.assertIn("base: a", message)
        self.assertIn("mine.yaml", message)
        self.assertNotIn("workflow.yaml", message)


BROKEN = {"wrong": "- a\n".encode("utf-8"), "not-utf8": b"\xff\xfe\x00base: x\n"}  # root not a mapping; not UTF-8


class TestBrokenPresetFiles(PanelCase):
    """審查第 4 輪: every read of a preset file goes through one function; every endpoint answers JSON naming the file."""

    def folder(self):
        home = Path(os.environ["YUNSTACK_HOME"]) / "presets"
        home.mkdir(parents=True, exist_ok=True)
        return home

    def use_preset(self, name):
        (self.root / ".yunstack" / "workflow.yaml").write_text(f"preset: {name}\n", encoding="utf-8")

    def test_non_utf8_file_does_not_stop_the_panel_and_can_be_deleted(self):
        (self.folder() / "bin.yaml").write_bytes(BROKEN["not-utf8"])
        self.serve()
        presets = {p["value"]: p for p in self.state()["presets"]}
        self.assertIn("bin.yaml", presets["bin"]["broken"])
        self.assertEqual(self.call("/api/preset-delete", {"name": "bin"})[0], 200)

    def test_preview_apply_and_edit_of_a_broken_preset_answer_json_naming_the_file(self):
        (self.folder() / "bad.yaml").write_bytes(BROKEN["wrong"])
        self.serve()
        for path, body in (("/api/preset-preview", {"preset": "bad"}),
                           ("/api/preset-apply", {"preset": "bad", "version": self.state()["version"]}),
                           ("/api/state?preset=bad", None)):
            with self.subTest(path):
                status, data = self.call(path, body)
                self.assertEqual(status, 400, data)
                self.assertIn("bad.yaml", data["error"])

    def test_project_preset_or_its_base_broken_says_which_file_and_what_to_do(self):
        (self.folder() / "bad.yaml").write_bytes(BROKEN["wrong"])
        (self.folder() / "mine.yaml").write_text("base: bad\n", encoding="utf-8")
        for name in ("bad", "mine"):
            with self.subTest(name):
                self.use_preset(name)
                self.serve()
                status, data = self.call("/api/state")
                self.assertEqual(status, 400, data)
                self.assertIn("bad.yaml", data["error"])
                self.assertIn("preset:", data["error"])  # how: fix the file, or pick another preset

    def test_rename_with_a_broken_file_changes_nothing(self):
        folder = self.folder()
        (folder / "bin.yaml").write_bytes(BROKEN["not-utf8"])
        (folder / "ok.yaml").write_text("base: personal-app\n", encoding="utf-8")
        self.serve()
        for old in ("bin", "ok"):  # the broken one itself, and another one while a broken file sits beside it
            with self.subTest(old):
                before = {p.name: p.read_bytes() for p in folder.iterdir()}
                status, data = self.call("/api/preset-rename", {"old": old, "new": old + "2"})
                self.assertEqual(status, 400, data)
                self.assertIn("bin.yaml", data["error"])
                self.assertEqual({p.name: p.read_bytes() for p in folder.iterdir()}, before)

    def test_every_endpoint_answers_json_for_a_broken_file(self):
        self.serve()
        version = self.state()["version"]
        calls = [("/api/state", None), ("/api/state?preset=bad", None),
                 ("/api/save", {"changes": {"retro.max_human_items": 3}, "preset_target": "bad"}),
                 ("/api/preset-preview", {"preset": "bad"}), ("/api/preset-apply", {"preset": "bad", "version": version}),
                 ("/api/preset-new", {"name": "n1", "base": "bad"}), ("/api/preset-rename", {"old": "bad", "new": "b2"}),
                 ("/api/preset-unhide", {"name": "bad"}), ("/api/preset-reset", {"name": "bad"}),
                 ("/api/preset-delete", {"name": "bad"})]
        for kind, content in BROKEN.items():
            for path, body in calls:
                with self.subTest(kind=kind, path=path):
                    (self.folder() / "bad.yaml").write_bytes(content)
                    status, data = self.call(path, body)  # a dropped connection raises here
                    self.assertIsInstance(data, dict)
                    if status != 200:
                        self.assertTrue("error" in data or "errors" in data, data)


class TestSetup(PanelCase):
    def test_setup_default_roles_are_opus_medium(self):
        roles = wc.parse_yaml_text(sp.default_roles_text())["roles"]  # 審查第 1 輪使用者定
        for name in wc.ROLE_NAMES:
            self.assertEqual(wc.role_choices(roles[name])[0], {"engine": "claude", "model": "opus", "effort": "medium"}, name)

    def test_setup_writes_only_after_done(self, finish_delay=0.0):
        for name in ("workflow.yaml", "roles.yaml"):
            (self.root / ".yunstack" / name).unlink()
        (self.root / ".yunstack").rmdir()
        project = self.serve(setup=True, finish_delay=finish_delay)
        state = self.state()
        self.assertTrue(state["setup"])
        self.assertTrue(all(p["help"] for p in state["presets"] if p["builtin"]))
        status, data = self.save({"preset": "prototype", "runtime.platform": "none"})
        self.assertEqual(status, 200, data)
        self.assertFalse((self.root / ".yunstack").exists())  # nothing written before Done
        status, data = self.call("/api/finish", {})
        self.assertEqual(status, 200, data)
        self.assertIn("preset: prototype", data["filled"])
        cfg = wc.load_workflow_config(project_root=self.root)
        self.assertEqual((cfg["preset"], cfg["runtime"]["platform"]), ("prototype", "none"))
        roles = wc.parse_yaml_text((self.root / ".yunstack" / "roles.yaml").read_text(encoding="utf-8"))
        self.assertEqual(wc.validate_roles(roles), [])
        self.assertTrue(self.finish_seen.wait(10), "on_finish never ran")
        self.assertEqual(self.finished, [data["filled"]])
        self.assertFalse(project.setup)

    def test_finish_report_may_come_after_the_response(self):
        """the server answers /api/finish, then calls on_finish on its own thread."""
        self.test_setup_writes_only_after_done(finish_delay=0.3)


class TestSetupWithExistingConfig(PanelCase):
    """bootstrap already writes workflow.yaml, so setup must still open the panel as a setup: prefilled, and Done ends it."""

    def test_done_keeps_untouched_settings_and_writes_the_chosen_one(self):
        before = self.workflow()
        project = self.serve(setup=True)
        state = self.state()
        self.assertTrue(state["setup"])
        self.assertFalse(state["fresh"])
        status, data = self.save({"retro.max_human_items": 4})
        self.assertEqual(status, 200, data)
        self.assertEqual(self.workflow(), before)  # nothing written before Done
        status, data = self.call("/api/finish", {})
        self.assertEqual(status, 200, data)
        self.assertTrue(self.finish_seen.wait(10), "on_finish never ran")
        after = wc.parse_yaml_text(self.workflow())
        self.assertEqual(after["retro"]["max_human_items"], 4)
        del after["retro"]["max_human_items"]
        old = wc.parse_yaml_text(before)
        old.setdefault("retro", {}).pop("max_human_items", None)
        after_rest = {k: v for k, v in after.items() if v}
        self.assertEqual(after_rest, {k: v for k, v in old.items() if v})
        self.assertFalse(project.setup)
        self.assertEqual(len(list((self.root / sp.BACKUP_REL).glob("*/workflow.yaml"))), 1)

    def test_done_without_changes_leaves_the_file_as_it_was(self):
        before = self.workflow()
        self.serve(setup=True)
        status, data = self.call("/api/finish", {})
        self.assertEqual(status, 200, data)
        self.assertEqual(self.workflow(), before)

    def test_recommendations_are_offered(self):
        (self.root / ".yunstack" / "recommendations.json").write_text(
            json.dumps({"retro.max_human_items": {"value": 4, "reason": "要看多一點"}}), encoding="utf-8")
        self.serve(setup=True)
        self.assertEqual(self.state()["recommendations"]["retro.max_human_items"]["value"], 4)

    def test_recommendations_in_another_encoding_are_skipped_not_fatal(self):
        (self.root / ".yunstack" / "recommendations.json").write_bytes(b"\xff\xfe")
        with contextlib.redirect_stderr(io.StringIO()):
            self.serve(setup=True)
        self.assertEqual(self.state()["recommendations"], {})

    def test_looser_safety_rule_still_asks(self):
        self.serve(setup=True)
        rule = self.items()["safety_hooks.rules.push_main"]["current"]
        loose = {mode: "off" for mode in rule}
        status, data = self.save({"safety_hooks.rules.push_main": loose})
        self.assertEqual(status, 409, data)
        self.assertTrue(data["loosen"])

    def test_file_changed_while_the_panel_is_open_is_not_overwritten(self):
        self.serve(setup=True)
        path = self.root / ".yunstack" / "workflow.yaml"
        changed = self.workflow() + "# someone else\n"
        path.write_text(changed, encoding="utf-8")
        status, data = self.call("/api/finish", {})
        self.assertEqual(status, 400, data)
        self.assertIn("workflow.yaml", data["error"])
        self.assertEqual(self.workflow(), changed)

    def test_unreadable_settings_file_fails_with_the_reason_not_a_traceback(self):
        (self.root / ".yunstack" / "workflow.yaml").write_bytes(b"\xff\xfe")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = sp.main(["--setup", "--no-browser", "--project", str(self.root)])
        self.assertEqual(code, 1)
        self.assertIn("[FAIL]", err.getvalue())

    def test_finish_outside_setup_writes_nothing(self):
        before = self.workflow()
        self.serve()
        status, data = self.call("/api/finish", {})
        self.assertEqual(status, 400, data)
        self.assertEqual(self.workflow(), before)

    def test_skills_open_the_panel_every_time(self):
        setup = (REPO / "skills" / "setup" / "SKILL.md").read_text(encoding="utf-8")
        self.assertNotIn("專案還沒有 `.yunstack/workflow.yaml` 時跑", setup)
        start = (REPO / "skills" / "start-project" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("settings_panel.py --setup", start)


class TestDocs(unittest.TestCase):
    def test_yun_help_lists_the_command(self):
        text = (REPO / "skills" / "yun-help" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("tools/settings_panel.py", text)

    def test_setup_skill_opens_the_panel(self):
        text = (REPO / "skills" / "setup" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("settings_panel.py --setup", text)

    def test_start_project_writes_recommendations(self):
        text = (REPO / "skills" / "start-project" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn(".yunstack/recommendations.json", text)


class TestPage(unittest.TestCase):
    """The browser page itself; clicking through it runs in a headless browser outside the test suite."""

    def setUp(self):
        self.page = (REPO / "tools" / "panel" / "index.html").read_text(encoding="utf-8")

    def test_every_request_carries_the_pass_code(self):
        self.assertIn('"X-Panel-Token": TOKEN', self.page)
        self.assertEqual(self.page.count("fetch("), 1)  # the only fetch is in api(), which adds the header

    def test_only_the_rack_art_and_layout_e_remain(self):
        for gone in ("theme-base", "?theme=", "layout-a", "layout-b", "layout-c", "layout-d", "flow-v", "flow-h"):
            self.assertFalse(gone in self.page, gone)
        self.assertIn('class="theme-rack layout-u layout-e"', self.page)

    def test_restore_default_sends_the_reset_marker(self):
        self.assertIn("{ $reset: true }", self.page)

    def test_every_screen_text_has_english(self):
        english = set(re.findall(r'^\s*"([^"]+)":', self.page.split("const EN = {")[1].split("\n};")[0], re.M))
        english |= set(re.findall(r'"([^"]+)": "[^"]*",? ?(?="|$)', self.page.split("const EN = {")[1].split("\n};")[0], re.M))
        used = set(re.findall(r'\bT\("([^"]+)"', self.page))
        missing = sorted(text for text in used if re.search(r"[\u4e00-\u9fff]", text) and text not in english)
        self.assertEqual(missing, [])

    def test_conflict_and_loosen_answers_are_handled(self):
        self.assertIn("result.data.conflict", self.page)
        self.assertIn("result.data.loosen", self.page)
        self.assertIn("confirm_loosen", self.page)

    def function_body(self, name):
        start = self.page.index("function " + name + "(")
        return self.page[start:self.page.index("\n}\n", start)]

    def test_both_charts_dash_the_same_roles(self):
        rule = self.function_body("roleOff")
        for case in ('"blackbox_tester"', 'acceptance === "code"', '"notifier_summary"', '"review.completion_report"',
                     'acceptance === "result"', "allZero(name)"):
            self.assertIn(case, rule)
        self.assertIn("roleOff(", self.function_body("reviewChart"))  # review page
        self.assertIn("roleOff(", self.function_body("refreshNode"))  # roles page
        self.assertNotIn("allZero(", self.function_body("reviewChart"))  # no second copy of the rule

    def test_roles_page_shows_how_many_each_level_sends(self):
        body = self.function_body("refreshNode")  # 審查第 1 輪使用者定: counts are changed on the review page, shown here
        self.assertIn("levelCount(", body)
        self.assertIn("countcap", body)

    def test_deleting_your_own_preset_warns_first(self):
        self.assertIn("其他專案用這個 preset 的，下次讀設定會報錯，要重選 preset", self.page)

    def test_preset_in_use_says_who_before_delete_is_pressed(self):
        body = self.function_body("renderPresetDetail")  # 審查第 2 輪使用者定: no delete button, the reason beside it
        self.assertIn("p.in_use", body)
        self.assertIn("還在被用，不能刪", body)

    def test_broken_preset_file_is_named_in_preset_management(self):
        body = self.function_body("renderPresetDetail")  # 審查第 3 輪: the user sees which file to fix or delete
        self.assertIn("p.broken", body)

    def test_broken_preset_is_not_offered_to_pick(self):
        line = next(l for l in self.page.splitlines() if l.startswith("function visiblePresets("))  # 審查第 4 輪
        self.assertIn("!p.broken", line)

    def test_tab_onto_a_review_setting_opens_it(self):
        body = self.function_body("settingBlock")  # 結果驗收: Tab to the next setting shows every option line without Enter
        self.assertIn("onfocus:", body)

    def test_restore_default_shows_whenever_the_value_differs_from_the_preset(self):
        body = self.function_body("resetButton")  # 結果驗收使用者定: saved or not
        self.assertIn("same(valueOf(item), item.preset)", body)
        self.assertNotIn("!item.modified ||", body)

    def test_unused_model_says_unused_once(self):
        self.assertNotIn('content: "用不到"', self.page)  # 結果驗收: the tag already says it

    def test_preset_edit_mode_and_setup_done(self):
        self.assertIn("preset_target", self.page)
        self.assertIn('"/api/finish"', self.page)
        self.assertIn('"/api/preset-new"', self.page)


class TestEverySettingIsRead(unittest.TestCase):
    """every setting on the panel has a program that reads it. A setting counts as read
 when a tools/ or hooks/ program other than the panel and the config checker quotes its key; the two the
 audit found read elsewhere are listed with their reader and checked too."""

    def test_every_panel_setting_has_a_program_reader(self):
        texts = json.loads((REPO / "tools" / "panel" / "settings.json").read_text(encoding="utf-8"))
        paths = [item["path"] for page in texts["pages"] for item in page["items"]]
        sources = [path.read_text(encoding="utf-8") for path in [*(REPO / "tools").rglob("*.py"), *(REPO / "hooks").glob("*.py")]
                   if path.name not in ("settings_panel.py", "workflow_config.py")]
        missing = []
        for path in paths:
            if path.startswith("modules."):  # workflow_config.py --modules decides which module files are read
                self.assertIn(path.split(".", 1)[1], wc.MODULE_NAMES, path)
                continue
            if path == "ui.language":  # the panel's own language (tools/settings_panel.py)
                self.assertIn('"language"', (REPO / "tools" / "settings_panel.py").read_text(encoding="utf-8"))
                continue
            key = re.escape(path.rsplit(".", 1)[-1])
            if not any(re.search(rf"[\"']{key}[\"']", text) for text in sources):
                missing.append(path)
        self.assertEqual(missing, [], "這些設定只有文字在用，沒有程式讀")



class TestHtmlSafeJson(PanelCase):
    """SonarCloud S5131: a JSON answer that echoes the request carries no raw < > &, so no browser reads it as HTML."""

    def test_echoed_name_is_escaped_and_still_decodes(self):
        self.serve()
        name = "<script>alert(1)</script>&"
        request = urllib.request.Request(self.base + "/api/preset-preview", method="POST",
                                         data=json.dumps({"preset": name}).encode("utf-8"),
                                         headers={"X-Panel-Token": self.token})
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=10)
        with caught.exception as response:
            raw = response.read()
        self.assertEqual(caught.exception.code, 400)
        for char in b"<>&":
            self.assertNotIn(char, raw)
        self.assertIn(name, json.loads(raw)["error"])

    def test_json_that_is_not_utf8_is_refused_with_a_reason(self):
        self.serve()
        request = urllib.request.Request(self.base + "/api/save", method="POST", data=b"\x80\x81",
                                         headers={"X-Panel-Token": self.token})
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=10)
        with caught.exception:
            self.assertEqual(caught.exception.code, 400)

    def test_from_json_file_that_is_not_utf8_is_refused_with_a_reason(self):
        path = self.root / "changes.json"
        path.write_bytes(b"\x80\x81")
        with self.assertRaises(sp.PanelError):
            sp._load_json_changes(str(path))


class TestRetroRoleAndSwitchPanel(PanelCase):
    """ & settings panel exposes retro_writer and retro.auto_run, and dashes retro_writer when off."""

    def test_retro_writer_and_auto_run_in_panel_state_and_save(self):
        self.serve()
        state = self.state()
        by_path = {item["path"]: item for sec in state["sections"] for item in sec["items"]}
        self.assertIn("roles.retro_writer", by_path)
        self.assertIn("retro.auto_run", by_path)
        self.assertIs(by_path["retro.auto_run"]["current"], False)
        status, data = self.save({
            "retro.auto_run": True,
            "roles.retro_writer": [{"engine": "antigravity", "model": "neon", "effort": "high"}],
        })
        self.assertEqual(status, 200, data)
        self.assertIs(wc.load_valid_config(project_root=self.root)["retro"]["auto_run"], True)
        saved_roles = wc.parse_yaml_text((self.root / ".yunstack" / "roles.yaml").read_text(encoding="utf-8"))["roles"]
        self.assertEqual(saved_roles["retro_writer"], {"engine": "antigravity", "model": "neon", "effort": "high"})

    def test_index_html_marks_retro_writer_off_when_auto_run_false(self):
        page = (REPO / "tools" / "panel" / "index.html").read_text(encoding="utf-8")
        start = page.index("function roleOff(")
        body = page[start:page.index("\n}\n", start)]
        self.assertIn('"retro_writer"', body)
        self.assertIn('"retro.auto_run"', body)
        self.assertIn("retro_writer", page.split("const BRANCHES =")[1].split("\n")[0])


class TestNonHookEngineWarning(PanelCase):
    """selecting a non-hook engine (e.g. antigravity) shows a warning naming all three missing
 pre-hook protections while still allowing selection and saving."""

    def test_state_exposes_engine_hooks_and_warnings_and_save_still_succeeds(self):
        self.serve()
        state = self.state()
        engines = {e["value"]: e for e in state["roles"]["engines"]}
        self.assertIs(engines["claude"]["hooks"], True)
        self.assertIs(engines["antigravity"]["hooks"], False)
        warnings_map = state["roles"]["hook_warnings"]
        joined = "\n".join(warnings_map.values())
        for phrase in ("危險指令", "受保護路徑", "紅燈", "讀檔前"):
            self.assertIn(phrase, joined, joined)

        # Selecting antigravity on any role is still allowed and saves cleanly
        status, data = self.save({
            "roles.implementer": [{"engine": "antigravity", "model": "neon", "effort": "high"}],
            "roles.blackbox_tester": [{"engine": "antigravity", "model": "neon", "effort": "high"}],
        })
        self.assertEqual(status, 200, data)

    def test_page_renders_hook_warning_in_role_detail(self):
        page = (REPO / "tools" / "panel" / "index.html").read_text(encoding="utf-8")
        start = page.index("function renderRoleDetail(")
        body = page[start:page.index("\n}\n", start)]
        self.assertIn("hook_warnings", body)
        self.assertIn("hooks", body)


class TestAgyModelList(PanelCase):
    """The panel offers helium with its own full-name pattern (no generation number) and no hydrogen."""

    def test_role_picker_offers_helium_and_not_hydrogen(self):
        self.serve()
        engines = {e["value"]: e for e in self.state()["roles"]["engines"]}
        models = {m["value"]: m["efforts"] for m in engines["antigravity"]["models"]}
        self.assertEqual(sorted(models), ["carbon", "helium", "neon"])
        self.assertEqual(models["helium"], ["low", "medium", "high", "xhigh"])

    def test_full_helium_name_splits_back_into_short_name_and_effort(self):
        entry = sp.short_entry({"engine": "antigravity", "model": "gemini-helium-xhigh", "effort": "high"},
                               sp.load_engines())
        self.assertEqual(entry, {"engine": "antigravity", "model": "helium", "effort": "xhigh"})


class TestUnattendedSetupApply(PanelCase):
    """Headless / unattended setup via --apply writes valid workflow.yaml without opening a browser."""

    def _fresh_dir(self, name="fresh"):
        folder = self.tmp / name
        folder.mkdir()
        return folder

    def test_cli_setup_apply_writes_valid_config_without_opening_browser(self):
        folder = self._fresh_dir()
        env = {**os.environ, "YUNSTACK_HOME": str(self.tmp / "home"), "PYTHONIOENCODING": "utf-8"}
        res = subprocess.run(
            [
                sys.executable, str(REPO / "tools" / "settings_panel.py"),
                "--project", str(folder), "--setup", "--apply",
                "--preset", "prototype",
                "--set", "runtime.platform=none",
                "--set", "review.completion_report=false",
                "--set", "retro.max_human_items=3",
                "--roles-template", "single-claude",
            ],
            cwd=self.tmp, env=env, capture_output=True, text=True, encoding="utf-8",
        )
        out = res.stdout + res.stderr
        self.assertEqual(res.returncode, 0, out)
        self.assertNotIn("http://127.0.0.1:", out)
        cfg = wc.load_valid_config(project_root=folder)
        self.assertEqual(cfg["preset"], "prototype")
        self.assertEqual(cfg["runtime"]["platform"], "none")
        self.assertIs(cfg["review"]["completion_report"], False)
        self.assertEqual(cfg["retro"]["max_human_items"], 3)
        roles = wc.parse_yaml_text((folder / ".yunstack" / "roles.yaml").read_text(encoding="utf-8"))
        self.assertEqual(wc.validate_roles(roles), [])

    def test_apply_from_json_and_auto_branch_alignment_without_server(self):
        from tests.git_repo import make_repo

        repo = make_repo(self.tmp / "master-app", branch="master")
        payload = self.tmp / "setup.json"
        payload.write_text(
            json.dumps({
                "git.remote_mode": "local-only",
                "verification.checks": ["python -m unittest"],
            }),
            encoding="utf-8",
        )
        with mock.patch("tools.settings_panel.webbrowser.open") as open_mock, \
             mock.patch("tools.settings_panel.start_server") as server_mock:
            code = sp.main([
                "--project", str(repo), "--setup", "--apply",
                "--preset", "personal-app",
                "--from-json", str(payload),
                "--roles-template", "dual-claude-agy",
            ])
        self.assertEqual(code, 0)
        open_mock.assert_not_called()
        server_mock.assert_not_called()
        cfg = wc.load_valid_config(project_root=repo)
        self.assertEqual(cfg["git"]["main_branch"], "master")
        self.assertEqual(cfg["git"]["remote_mode"], "local-only")
        self.assertEqual(cfg["verification"]["checks"], ["python -m unittest"])
        roles = wc.parse_yaml_text((repo / ".yunstack" / "roles.yaml").read_text(encoding="utf-8"))
        self.assertEqual(wc.primary_role(roles, "coordinator")["engine"], "claude")
        self.assertEqual(wc.primary_role(roles, "implementer")["engine"], "antigravity")

    def test_apply_rejects_invalid_values_and_unconfirmed_loosen_without_writing(self):
        folder = self._fresh_dir("bad-setup")
        res = subprocess.run(
            [
                sys.executable, str(REPO / "tools" / "settings_panel.py"),
                "--project", str(folder), "--setup", "--apply",
                "--set", "retro.max_human_items=not-a-number",
            ],
            cwd=self.tmp, capture_output=True, text=True, encoding="utf-8",
            env={**os.environ, "YUNSTACK_HOME": str(self.tmp / "home"), "PYTHONIOENCODING": "utf-8"},
        )
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse((folder / ".yunstack" / "workflow.yaml").exists())

        before = self.workflow()
        with self.assertRaises(sp.PanelError):
            sp.apply_settings(
                self.root,
                changes={"safety_hooks.rules.push_main": {"default": "off", "sleep": "block", "limit": "ask"}},
                confirm_loosen=False,
            )
        self.assertEqual(self.workflow(), before)

        sp.apply_settings(
            self.root,
            changes={"safety_hooks.rules.push_main": {"default": "off", "sleep": "block", "limit": "ask"}},
            confirm_loosen=True,
        )
        cfg = wc.load_valid_config(project_root=self.root)
        self.assertEqual(wc.safety_rules(cfg["safety_hooks"])["push_main"]["default"], "off")

    def test_apply_settings_takes_the_one_word_form_of_a_safety_rule(self):
        def saved(rule):
            return wc.load_valid_config(project_root=self.root)["safety_hooks"]["rules"][rule]

        sp.apply_settings(self.root, changes={"safety_hooks.rules.push_main": "block"})
        self.assertEqual(saved("push_main"), {"default": "block", "sleep": "block", "limit": "block"})
        # sleep has nobody to ask, so `ask` blocks there
        sp.apply_settings(self.root, changes={"safety_hooks.rules.push_main": "ask"}, confirm_loosen=True)
        self.assertEqual(saved("push_main"), {"default": "ask", "sleep": "block", "limit": "ask"})
        sp.apply_settings(self.root, changes={"safety_hooks.rules.push_main": {"default": "block", "sleep": "block"}})
        self.assertEqual(saved("push_main"), {"default": "block", "sleep": "block", "limit": "block"})

        before = self.workflow()
        with self.assertRaises(sp.PanelError):  # looser than the file, not confirmed
            sp.apply_settings(self.root, changes={"safety_hooks.rules.push_main": "off"})
        for bad in ("blok", None, 3, ["block"], {"default": "nope"}, {"night": "block"}, {}):
            with self.subTest(bad=bad), self.assertRaisesRegex(sp.PanelError, "block、ask、off"):
                sp.apply_settings(self.root, changes={"safety_hooks.rules.push_main": bad})
        self.assertEqual(self.workflow(), before)

    def test_apply_settings_auto_selects_roles_template_using_fake_runner(self):
        folder = self._fresh_dir("auto-roles")

        def fake_dual(cmd):
            return (0, f"{cmd[0]} 1.0", "") if cmd and cmd[0] in ("claude", "agy") else (127, "", "no")

        sp.apply_settings(folder, setup=True, preset="personal-app", runner=fake_dual)
        roles = wc.parse_yaml_text((folder / ".yunstack" / "roles.yaml").read_text(encoding="utf-8"))
        self.assertEqual(wc.validate_roles(roles), [])
        self.assertEqual(wc.primary_role(roles, "coordinator")["engine"], "claude")
        self.assertEqual(wc.primary_role(roles, "implementer")["engine"], "antigravity")

    def test_setup_flag_on_existing_project_still_requires_confirm_loosen(self):
        before = self.workflow()
        with self.assertRaises(sp.PanelError):
            sp.apply_settings(
                self.root,
                setup=True,
                changes={"safety_hooks.rules.push_main": {"default": "off", "sleep": "block", "limit": "ask"}},
                confirm_loosen=False,
            )
        self.assertEqual(self.workflow(), before)

    def test_roles_template_on_existing_project_backs_up_once_with_original_roles(self):
        roles_path = self.root / ".yunstack" / "roles.yaml"
        original_roles = roles_path.read_text(encoding="utf-8")
        backup_root = self.root / sp.BACKUP_REL
        self.assertFalse(backup_root.exists())

        sp.apply_settings(self.root, roles_template="dual-claude-agy")

        backups = sorted(p for p in backup_root.iterdir() if p.is_dir())
        self.assertEqual(len(backups), 1, backups)
        self.assertEqual((backups[0] / "roles.yaml").read_text(encoding="utf-8"), original_roles)
        self.assertEqual(roles_path.read_text(encoding="utf-8"), wc.load_roles_template("dual-claude-agy"))


class TestYamlScalarReservedWords(unittest.TestCase):
    """Case-insensitive YAML reserved words must be quoted so re-parsing keeps them as strings."""

    def test_quotes_case_insensitive_reserved_words_and_roundtrips_as_string(self):
        reserved = (
            "true", "True", "TRUE", "tRuE",
            "false", "False", "FALSE",
            "null", "Null", "NULL",
            "yes", "Yes", "YES",
            "no", "No", "NO",
            "~",
        )
        for word in reserved:
            with self.subTest(word=word):
                rendered = sp.yaml_scalar(word)
                self.assertTrue(rendered.startswith('"') and rendered.endswith('"'), f"{word!r} -> {rendered!r}")
                parsed = wc.parse_yaml_text(f"val: {rendered}\n")["val"]
                self.assertIsInstance(parsed, str)
                self.assertEqual(parsed, word)

    def test_keeps_plain_identifiers_unquoted(self):
        for word in ("main", "master", "personal-app", "off", "herdr"):
            with self.subTest(word=word):
                self.assertEqual(sp.yaml_scalar(word), word)


class TestNoEffectOnThisPlatform(PanelCase):
    """Settings Mira never reads are marked on the panel when runtime.platform is mira."""

    def rows(self, platform, lang="zh"):
        (self.root / ".yunstack" / "workflow.yaml").write_text(
            f"preset: personal-app\nruntime:\n  platform: {platform}\n", encoding="utf-8")
        project = sp.Project(self.root)
        return {i["path"]: i for s in project.state(lang, sp.Target(project))["sections"] for i in s["items"]}

    def test_mira_marks_the_two_runtime_settings(self):
        rows = self.rows("mira")
        for path in ("runtime.autocompact_tokens", "runtime.auto_trust_worktree"):
            with self.subTest(path=path):
                self.assertIn("此平台無作用", rows[path]["no_effect"])
        compact = rows["runtime.autocompact_tokens"]["no_effect"]
        self.assertIn("Mira", compact)
        self.assertIn("帳號", compact)
        self.assertIn("doctor", compact)
        self.assertIsNone(rows["runtime.auto_handoff"].get("no_effect"))
        self.assertIn("Mira", self.rows("mira", lang="en")["runtime.autocompact_tokens"]["no_effect"])

    def test_other_platforms_mark_nothing(self):
        for platform in ("herdr", "none"):
            with self.subTest(platform=platform):
                rows = self.rows(platform)
                self.assertFalse([p for p, r in rows.items() if r.get("no_effect")])

    def test_the_page_shows_the_mark(self):
        html = (Path(sp.__file__).parent / "panel" / "index.html").read_text(encoding="utf-8")
        self.assertIn("no_effect", html)


class TestWrittenPresetRule(PanelCase):
    """審查第 1 輪：the panel reads the project's preset by the same rule as merge_config: only missing or null is
 personal-app; an empty or falsy value is an unknown preset, not a quiet personal-app."""

    def project_with(self, text):
        (self.root / ".yunstack" / "workflow.yaml").write_text(text, encoding="utf-8")
        return sp.Project(self.root)

    def test_empty_preset_is_not_read_as_personal_app(self):
        for text in ('preset: ""\n', "preset: 0\n"):
            with self.subTest(text=text):
                project = self.project_with(text)
                self.assertNotEqual(project.preset_name(), "personal-app")
                with self.assertRaisesRegex(FileNotFoundError, "Unknown preset"):
                    sp.Target(project).base()

    def test_missing_or_null_preset_is_personal_app(self):
        for text in ("retro:\n  max_human_items: 4\n", "preset:\n", "preset: null\n"):
            with self.subTest(text=text):
                project = self.project_with(text)
                self.assertEqual(project.preset_name(), "personal-app")
                self.assertEqual(sp.Target(project).base()["preset"], "personal-app")


if __name__ == "__main__":
    unittest.main()
