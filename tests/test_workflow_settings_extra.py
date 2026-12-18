""", the rest: the 15 settings gaps, the 7 dead settings removed, and runtime.platform none (baseline tag: removed by).

Item numbers are the 2026-12-10 scan's (docs/需求決定.md).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.git_repo import make_repo
from tools.workflow_config import (
    REPO_ROOT,
    check_complete,
    list_presets,
    load_preset,
    load_workflow_config,
    validate_config,
)

ALL_PRESETS = [*list_presets()["stable"], *(f"beta/{n}" for n in list_presets()["beta"])]
REMOVED = (  # 3.6, 3.8 - 3.13
    ("environment", "exclusive_lock"),
    ("environment", "forbid_checkout_when_locked"),
    ("git", "commit_signing"),
    ("workspace", "artifacts_location"),
    ("workspace", "onboarding_mode"),
    ("retro", "decision_audit"),
    ("environment", "expected_errors"),
    (None, "evidence_grade"),
)
SPEC = "specs/001-demo"


def _repo(root: Path, branch: str | None = "feat/demo") -> Path:
    return make_repo(root, files={"app.py": "print(1)\n"}, feature=branch)


def _write_config(root: Path, text: str) -> None:
    (root / ".yunstack").mkdir(exist_ok=True)
    (root / ".yunstack" / "workflow.yaml").write_text("preset: personal-app\n" + text, encoding="utf-8")


def _errors(section: str | None, key: str, value) -> list[str]:
    cfg = load_preset("personal-app")
    if section is None:
        cfg[key] = value
    else:
        cfg.setdefault(section, {})[key] = value
    return validate_config(cfg)


def _skill(name: str) -> str:
    return (REPO_ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8")


class TestPresets(unittest.TestCase):
    def test_every_preset_has_the_new_settings_and_none_of_the_removed(self):
        for name in ALL_PRESETS:
            cfg = load_preset(name)
            with self.subTest(preset=name):
                self.assertEqual(cfg["verification"]["check_timeout_seconds"], 300)
                self.assertIs(cfg["runtime"]["auto_trust_worktree"], True)
                self.assertEqual(cfg["workspace"]["decisions_doc"], "docs/需求決定.md")
                self.assertEqual(cfg["experiment"]["stop_factor"], 2)
                self.assertIsInstance(cfg["git"]["open_as_draft"], bool)
                for section, key in REMOVED:
                    self.assertNotIn(key, cfg if section is None else cfg[section], key)
                self.assertEqual(validate_config(cfg), [])

    def test_open_as_draft_keeps_each_presets_value(self):
        drafts = {name: load_preset(name)["git"]["open_as_draft"] for name in ALL_PRESETS}
        self.assertEqual({n for n, v in drafts.items() if v}, {"beta/oss-contrib", "beta/team-prod"})



class TestRemovedSettings(unittest.TestCase):
    def test_each_removed_setting_fails_saying_it_was_removed(self):
        for section, key in REMOVED:
            name = key if section is None else f"{section}.{key}"
            with self.subTest(key=name):
                errors = _errors(section, key, True)
                self.assertTrue(any(name in e and "已拿掉" in e for e in errors), errors)

    def test_workspace_has_no_other_keys(self):
        self.assertTrue(any("workspace.typo" in e for e in _errors("workspace", "typo", 1)))


class TestNewSettingsAreChecked(unittest.TestCase):
    def test_bad_values_fail(self):
        cases = {
            ("verification", "check_timeout_seconds"): (0, -5, "60", True),
            ("runtime", "auto_trust_worktree"): ("yes", 1),
            ("workspace", "decisions_doc"): ("", None, 3),
            ("experiment", "stop_factor"): (1, 0.5, "2", True),
            ("git", "open_as_draft"): ("no", None),
        }
        for (section, key), values in cases.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    self.assertTrue(any(f"{section}.{key}" in e for e in _errors(section, key, value)), value)

    def test_platform_none_is_allowed(self):
        self.assertEqual(_errors("runtime", "platform", "none"), [])


class TestCheckTimeout(unittest.TestCase):
    """1.2: a hanging check is killed with a clear message."""

    def test_check_over_the_timeout_fails_naming_the_setting(self):
        from tools.run_checks import run_checks

        passed, tail = run_checks(Path.cwd(), ['python -c "import time; time.sleep(30)"'], timeout=1)
        self.assertFalse(passed)
        self.assertIn("verification.check_timeout_seconds", tail)
        self.assertIn("1", tail)

    def test_cli_reads_the_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write_config(Path(tmp), "verification:\n  check_timeout_seconds: 1\n  checks:\n"
                                     "    - python -c \"import time; time.sleep(30)\"\n")
            done = subprocess.run([sys.executable, str(REPO_ROOT / "tools" / "run_checks.py")], cwd=tmp,
                                  capture_output=True, text=True, encoding="utf-8", timeout=25)
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("check_timeout_seconds", done.stdout)


class TestDoctor(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _report(self, runner=None, engines_dir=None):
        from tools.doctor import run_doctor

        kw = {"engines_dir": engines_dir} if engines_dir else {}
        return run_doctor(project_root=self.root, level=3, runner=runner or (lambda cmd: (0, "1.0", "")), **kw)

    def _check(self, report, check_id):
        return next(c for c in report["checks"] if c["id"] == check_id)

    def test_stop_hook_timeout_too_short_for_the_checks_warns(self):
        """1.3: the hook's timeout has to cover every check running to its own limit."""
        _write_config(self.root, "verification:\n  check_timeout_seconds: 100\n  checks:\n    - a\n    - b\n")
        (self.root / ".claude").mkdir()
        settings = self.root / ".claude" / "settings.json"
        hook = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "python stop_checks.py", "timeout": 180}]}]}}
        settings.write_text(json.dumps(hook), encoding="utf-8")
        timeout = self._check(self._report(), "stop-hook-timeout")
        self.assertEqual(timeout["status"], "WARN")
        self.assertIn("200", timeout["summary"] + timeout["fix"])
        hook["hooks"]["Stop"][0]["hooks"][0]["timeout"] = 200
        settings.write_text(json.dumps(hook), encoding="utf-8")
        self.assertEqual(self._check(self._report(), "stop-hook-timeout")["status"], "OK")

    def test_stop_hook_timeout_counts_only_fast_checks(self):
        """slow checks never run in the Stop hook, so they need no hook time."""
        _write_config(self.root, "verification:\n  check_timeout_seconds: 100\n  checks:\n    - a\n    - b\n"
                                 "  slow_checks:\n    - b\n")
        (self.root / ".claude").mkdir()
        hook = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "python stop_checks.py", "timeout": 100}]}]}}
        (self.root / ".claude" / "settings.json").write_text(json.dumps(hook), encoding="utf-8")
        self.assertEqual(self._check(self._report(), "stop-hook-timeout")["status"], "OK")

    def test_template_covers_the_default_timeout(self):
        template = json.loads((REPO_ROOT / "templates" / "verification" / "claude-settings.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(template["hooks"]["Stop"][0]["hooks"][0]["timeout"], 300)

    def test_ai_cli_comes_from_the_engine_files(self):
        """1.4: adding engines/<name>.yaml is enough for doctor to look for it."""
        engines = self.root / "engines"
        engines.mkdir()
        (engines / "foo.yaml").write_text("name: foo\ncommand:\n  - foocli\n  - --flag\n", encoding="utf-8")
        (engines / "bar.yaml").write_text("name: bar\ncommand:\n  - barcli\n", encoding="utf-8")
        called = []

        def runner(cmd):
            called.append(cmd)
            return (0, "9.9", "") if cmd[0] in ("git", "foocli") else (127, "", "not found")

        report = self._report(runner, engines)
        self.assertIn(["foocli", "--version"], called)
        self.assertIn(["barcli", "--version"], called)
        self.assertNotIn(["claude", "--version"], called)
        ai = self._check(report, "ai-cli")
        self.assertEqual(ai["status"], "OK")
        self.assertIn("foo", ai["summary"])
        both = self._check(report, "dual-engine")
        self.assertEqual(both["status"], "WARN")
        self.assertIn("bar", both["summary"] + both["fix"])

    def test_no_engine_cli_fails_naming_every_engine(self):
        engines = self.root / "engines"
        engines.mkdir()
        (engines / "foo.yaml").write_text("name: foo\ncommand:\n  - foocli\n", encoding="utf-8")
        report = self._report(lambda cmd: (0, "git", "") if cmd[0] == "git" else (127, "", ""), engines)
        ai = self._check(report, "ai-cli")
        self.assertEqual(ai["status"], "FAIL")
        self.assertIn("foocli", ai["summary"])

    def test_shipped_engines_are_still_found(self):
        called = []
        self._report(lambda cmd: called.append(cmd) or (0, "1", ""))
        self.assertIn(["claude", "--version"], called)
        self.assertIn(["agy", "--version"], called)


class TestWeekThreshold(unittest.TestCase):
    """1.19: an account can keep a buffer on the week too."""

    def setUp(self):
        sys.path.insert(0, str(REPO_ROOT / "extras" / "multi-account"))
        import multi_account

        self.ma = multi_account

    def _limits(self, five, week, now=1_800_000_000.0):
        return {"five_hour": {"used_percentage": five, "resets_at": now + 3600},
                "seven_day": {"used_percentage": week, "resets_at": now + 3 * 86400}}

    def test_week_at_its_threshold_is_not_usable(self):
        account = {"id": "a", "config_dir": None, "threshold": 80, "week_threshold": 90}
        row = self.ma.evaluate(account, self._limits(10, 90), 1_800_000_000.0)
        self.assertEqual(row["status"], self.ma.WEEK_FULL)
        row = self.ma.evaluate(account, self._limits(10, 89.9), 1_800_000_000.0)
        self.assertEqual(row["status"], self.ma.USABLE)

    def test_config_reads_week_threshold_default_100(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".yunstack" / "accounts.local.yaml"
            path.parent.mkdir()
            path.write_text("accounts:\n  a:\n    five_hour_threshold: 80\n    week_threshold: 95\n"
                            "  b:\n    five_hour_threshold: 80\n", encoding="utf-8")
            accounts = self.ma.load_config(path)["accounts"]
            self.assertEqual([a["week_threshold"] for a in accounts], [95, 100])
            path.write_text("accounts:\n  a:\n    five_hour_threshold: 80\n    week_threshold: 0\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "week_threshold"):
                self.ma.load_config(path)


class TestPlatformNone(unittest.TestCase):
    """2.1: runtime.platform none = no helpers; the main session does the work itself."""

    def _cli(self, tmp, *args):
        return subprocess.run(
            [sys.executable, str(REPO_ROOT / "tools" / "platform_ctl.py"), "--project", tmp, "--dry-run", *args],
            capture_output=True, text=True, encoding="utf-8",
        )

    def test_spawn_refuses_and_says_do_it_yourself(self):
        from tests.test_workflow_config import VALID_ROLES, roles_yaml

        with tempfile.TemporaryDirectory() as tmp:
            _write_config(Path(tmp), "runtime:\n  platform: none\n")
            (Path(tmp) / ".yunstack" / "roles.yaml").write_text(roles_yaml(VALID_ROLES), encoding="utf-8")
            done = self._cli(tmp, "spawn", "--role", "implementer", "--task", "t.md", "--worktree", "wt")
            send = self._cli(tmp, "send", "x", "hi")
        self.assertEqual(done.returncode, 2, done.stdout)
        self.assertIn("runtime.platform", done.stdout)
        self.assertIn("主 session 自己", done.stdout)
        self.assertNotIn("hc ", done.stdout)
        self.assertEqual(send.returncode, 2, send.stdout)

    def test_rotate_asks_for_a_new_conversation(self):
        from tools.platform_ctl import plan_rotate, load_engine

        steps = plan_rotate("none", {"model": "opus", "effort": "high"}, load_engine("claude"), "HANDOFF.md")
        self.assertEqual([kind for kind, _ in steps], ["note"])
        self.assertIn("新對話", steps[0][1])

    def test_dispatch_skill_and_platform_doc_cover_none(self):
        self.assertIn("沒開幫手，請主 session 自己做", _skill("dispatch"))
        self.assertTrue((REPO_ROOT / "platforms" / "none.md").is_file())
        self.assertIn("none.md", (REPO_ROOT / "platforms" / "README.md").read_text(encoding="utf-8"))


class TestAutoTrust(unittest.TestCase):
    """2.4: spawn may leave the engine's trust file alone."""

    def test_off_means_no_trust_step_only_a_note(self):
        from tools.platform_ctl import load_engine, plan_spawn

        agy = {**load_engine("antigravity"), "trust_file": "~/x.json"}
        role = {"model": "m", "effort": "high"}
        on = plan_spawn("herdr", "implementer", role, agy, "t.md", "wt")
        off = plan_spawn("herdr", "implementer", role, agy, "t.md", "wt", auto_trust=False)
        self.assertIn("trust", [kind for kind, _ in on])
        self.assertNotIn("trust", [kind for kind, _ in off])
        self.assertIn("runtime.auto_trust_worktree", "\n".join(text for kind, text in off if kind == "note"))

    def test_cli_reads_the_setting(self):
        from tests.test_workflow_config import roles_yaml

        with tempfile.TemporaryDirectory() as tmp:
            roles = {name: {"engine": "claude", "model": "opus", "effort": "high"} for name in (
                "coordinator", "spec_writer", "implementer", "reviewer_standards", "reviewer_spec", "reviewer_bugs",
                "reviewer_security", "reviewer_verifier", "advisor", "experimenter", "notifier_summary",
                "retro_scanner", "blackbox_tester")}
            roles["implementer"] = {"engine": "antigravity", "model": "g", "effort": "high"}
            _write_config(Path(tmp), "runtime:\n  auto_trust_worktree: false\n")
            (Path(tmp) / ".yunstack" / "roles.yaml").write_text(roles_yaml(roles), encoding="utf-8")
            (Path(tmp) / "wt").mkdir()
            (Path(tmp) / "wt" / "t.md").write_text("做事\n", encoding="utf-8")  # a real task file
            done = subprocess.run(
                [sys.executable, str(REPO_ROOT / "tools" / "platform_ctl.py"), "--project", tmp, "--dry-run",
                 "spawn", "--role", "implementer", "--task", "t.md", "--worktree", str(Path(tmp) / "wt")],
                capture_output=True, text=True, encoding="utf-8",
            )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("auto_trust_worktree", done.stdout)
        self.assertNotIn("信任清單", done.stdout.replace("auto_trust_worktree", ""))


class TestBlackboxFollowsAcceptance(unittest.TestCase):
    """2.2: with review.acceptance code there is no blackbox test, so the guard stands aside."""

    def _hook(self, acceptance):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / SPEC).mkdir(parents=True)
            (root / SPEC / "proof.md").write_text("x", encoding="utf-8")
            _write_config(root, f"review:\n  acceptance: {acceptance}\n")
            payload = {"tool_name": "Read", "tool_input": {"file_path": str(root / SPEC / "proof.md")}, "cwd": tmp}
            return subprocess.run(
                [sys.executable, str(REPO_ROOT / "hooks" / "blackbox_guard.py"), "--spec", SPEC],
                input=json.dumps(payload), capture_output=True, text=True, encoding="utf-8",
                env={**os.environ, "CLAUDE_PROJECT_DIR": tmp},
            ).returncode

    def test_code_lets_everything_through_result_and_both_guard(self):
        self.assertEqual(self._hook("code"), 0)
        self.assertEqual(self._hook("result"), 2)
        self.assertEqual(self._hook("both"), 2)


class TestCheckSpecSwitches(unittest.TestCase):
    """2.5 decision-rules, 2.6 empty workflow_docs; review.md is checked whenever it exists."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = _repo(Path(self._tmp.name))
        spec = self.root / SPEC
        spec.mkdir(parents=True)
        (spec / "spec.md").write_text("## 目標\ng\n## 完成條件\n- FR-001：示範（使用者定）。\n  指令：`python -m unittest`\n## 限制\n", encoding="utf-8")
        (spec / "tdd-red.md").write_text("不適用：示範\n", encoding="utf-8")
        (spec / "proof.md").write_text("## FR-001\n- 指令：`python -m unittest`\n- 結束碼：0\n", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def _post(self, edit):
        from tools.check_spec import check

        cfg = load_preset("prototype")
        edit(cfg)
        return check(self.root / SPEC, config=cfg, project_root=self.root, stage="post")

    def test_decisions_checked_only_with_the_module_on(self):
        (self.root / SPEC / "decisions.md").write_text("| 問題 | 選擇 |\n|---|---|\n| q | c |\n", encoding="utf-8")
        self.assertTrue(any("decisions.md" in p for p in self._post(lambda c: c["modules"].update({"decision-rules": True}))))
        self.assertEqual(self._post(lambda c: c["modules"].update({"decision-rules": False})), [])

    def test_empty_workflow_docs_turns_branch_doc_check_off(self):
        (self.root / "AGENTS.md").write_text("x\n", encoding="utf-8")
        (self.root / "specs" / "002-other").mkdir(parents=True)
        (self.root / "specs" / "002-other" / "spec.md").write_text("x\n", encoding="utf-8")
        self.assertEqual(len(self._post(lambda c: None)), 2)
        self.assertEqual(self._post(lambda c: c["git"].update({"workflow_docs": []})), [])

    def test_review_findings_checked_whenever_review_md_exists(self):
        """what was actually sent decides, not a static setting; result acceptance writes no review.md."""
        self.assertEqual(self._post(lambda c: c["review"].update({"acceptance": "result"})), [])
        (self.root / SPEC / "review.md").write_text(
            "| 輪次 | 崗位 | 等級 | 類別 | 位置 | 說明 | 處理 |\n|---|---|---|---|---|---|---|\n"
            "| 1 | bugs | important | 邏輯 | app.py:1 | x |  |\n", encoding="utf-8")
        for acceptance in ("code", "result", "both"):
            self.assertTrue(self._post(lambda c: c["review"].update({"acceptance": acceptance})), acceptance)


class TestStopFactor(unittest.TestCase):
    """4.4: the experiment stop factor is one setting; cost.py reads it."""

    def test_render_uses_the_given_factor(self):
        from tools.cost import render

        rows = [("s", "main", "m", [250, 0, 0, 0])]
        self.assertIn("是估算的 2.5 倍", render(rows, [], "t", estimate=100, factor=2))
        self.assertIn("在 3 倍內", render(rows, [], "t", estimate=100, factor=3))

    def test_docs_name_the_key_not_the_number(self):
        texts = {
            "modules/experiment-rules.md": (REPO_ROOT / "modules" / "experiment-rules.md").read_text(encoding="utf-8"),
            "run-experiment": _skill("run-experiment"),
            "retro": _skill("retro"),
        }
        for name, text in texts.items():
            self.assertIn("experiment.stop_factor", text, name)
            self.assertNotIn("2 倍", text, name)


class TestDocsAndSkills(unittest.TestCase):
    def test_duplicate_hook_example_is_gone(self):
        """4.5: templates/verification/claude-settings.json is the one copy."""
        self.assertFalse((REPO_ROOT / "hooks" / "claude-hooks.json.example").exists())
        for folder in ("tools", "hooks", "skills", "templates", "modules", "platforms"):
            for path in (REPO_ROOT / folder).rglob("*"):
                if path.is_file() and path.suffix in (".py", ".md", ".json", ".yaml"):
                    self.assertNotIn("claude-hooks.json.example", path.read_text(encoding="utf-8"), path)

    def test_skills_do_not_restate_defaults(self):
        """4.8: the preset holds the default; the Skill names the key."""
        self.assertNotIn("（預設", _skill("ship"))
        self.assertNotIn("（預設 3）", _skill("verify"))
        self.assertNotIn("（預設 2）", _skill("retro"))

    def test_decisions_doc_is_read_from_the_setting(self):
        """1.6 + 4.3."""
        self.assertIn("workspace.decisions_doc", _skill("amend"))
        self.assertNotIn("需求決定.md", _skill("amend"))
        self.assertIn("workspace.decisions_doc", _skill("start-project"))

    def test_open_as_draft_is_read_when_opening_a_pr(self):
        """3.7."""
        self.assertIn("git.open_as_draft", (REPO_ROOT / "modules" / "git-pr.md").read_text(encoding="utf-8"))

    def test_skills_say_an_empty_workflow_docs_list_is_off(self):
        self.assertIn("空清單", _skill("implement"))



class TestCheckComplete(unittest.TestCase):
    def test_platform_none_passes_with_any_engine(self):
        from tests.test_workflow_config import VALID_ROLES, roles_yaml

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_config(root, "runtime:\n  platform: none\nverification:\n  checks:\n    - python -m unittest\n")
            (root / ".yunstack" / "constitution.md").write_text("x", encoding="utf-8")
            (root / "AGENTS.md").write_text("x", encoding="utf-8")
            (root / ".yunstack" / "roles.yaml").write_text(roles_yaml(VALID_ROLES), encoding="utf-8")
            self.assertEqual(check_complete(root), [])


if __name__ == "__main__":
    unittest.main()
