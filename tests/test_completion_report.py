""" to the completion report switch (review.completion_report) and ship's merge check.

The report is three things: the plain overview (overview.md), report.html, and the commit recorded when the user
said OK. On: `state_ctl.py ready` refuses the merge and names what is missing. Off: none of the three is made or
checked. Unwritten: on. It replaces review.report_overview (false maps to off).
"""
import atexit
import contextlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.git_repo import make_repo
from tools.state_ctl import main as state_main
from tools.workflow_config import (
    PRESETS_DIR, check_complete, load_preset, load_workflow_config, validate_config,
)

REPO = Path(__file__).resolve().parent.parent
ALL_PRESETS = sorted(p.relative_to(PRESETS_DIR).with_suffix("").as_posix() for p in PRESETS_DIR.rglob("*.yaml"))


def _git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout.strip()


_READY_TEMPLATES: dict[str, tuple[tempfile.TemporaryDirectory, str]] = {}


def _cleanup_ready_templates() -> None:
    while _READY_TEMPLATES:
        _READY_TEMPLATES.popitem()[1][0].cleanup()


atexit.register(_cleanup_ready_templates)


def _ready_template(workflow: str) -> tuple[str, str]:
    """Build one ready-case template repo per workflow text; copying beats spawning git per test."""
    if workflow not in _READY_TEMPLATES:
        folder = tempfile.TemporaryDirectory()
        root = make_repo(folder.name, files={".yunstack/workflow.yaml": workflow}, feature="feat/003")
        spec = root / "specs" / "003-report"
        spec.mkdir(parents=True)
        (spec / "spec.md").write_text("# 003\n", encoding="utf-8")
        (spec / "overview.md").write_text("改前：沒有匯出。改後：按一下就匯出。\n", encoding="utf-8")
        (spec / "report.html").write_text("<html></html>\n", encoding="utf-8")
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", "spec")
        head = _git(root, "rev-parse", "HEAD")
        state = {
            "milestone": {"name": "M", "base_commit": "x", "usage_baseline": "y"},
            "mode": {"name": "default", "wake_at": None},
            "specs": [{"id": "003-report", "status": "active", "depends_on": [], "approved_commit": head},
                      {"id": "001-old", "status": "done", "depends_on": []}],
            "assumptions": [], "sessions": [], "questions": [], "decisions": [], "next_step": "ship",
        }
        (root / ".yunstack" / "state.json").write_text(json.dumps(state), encoding="utf-8")
        _READY_TEMPLATES[workflow] = (folder, head)
    folder, head = _READY_TEMPLATES[workflow]
    return folder.name, head


class ReadyCase(unittest.TestCase):
    """A repo with on feat/003 (not merged), its state.json entry, and every piece of the report.
 gh is faked: one open PR whose head is the commit, every check green."""

    review = ""
    extra = ""  # more workflow.yaml sections

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        workflow = "preset: personal-app\n" + (f"review:\n{self.review}" if self.review else "") + self.extra
        tpl_dir, self.head = _ready_template(workflow)
        self.root = Path(self._tmp.name) / "repo"
        shutil.copytree(tpl_dir, self.root)
        self.spec = self.root / "specs" / "003-report"
        self.prs = [{"number": 7, "url": "https://example.invalid/pr/7", "headRefOid": self.head, "isDraft": False,
                     "statusCheckRollup": [{"__typename": "CheckRun", "name": "fast-gate", "status": "COMPLETED",
                                            "conclusion": "SUCCESS"}]}]
        self.gh = mock.patch("tools.state_ctl._gh", side_effect=self.fake_gh)
        self.gh_calls = self.gh.start()
        self.addCleanup(self.gh.stop)

    def fake_gh(self, root, *args, **kwargs):
        return subprocess.CompletedProcess(["gh", *args], 0, json.dumps(self.prs), "")

    def need_user_test(self):
        """a condition left to the user makes the OK commit required."""
        (self.spec / "proof.md").write_text("## FR-002 匯出畫面\n- 待人工驗收：要真機\n", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def write_workflow(self, review, extra=None):
        extra = self.extra if extra is None else extra
        (self.root / ".yunstack" / "workflow.yaml").write_text(
            "preset: personal-app\n" + (f"review:\n{review}" if review else "") + extra, encoding="utf-8")

    def ready(self, spec="003-report", commit=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = state_main(["ready", spec, commit or self.head, "--project", str(self.root)])
        return code, out.getvalue() + err.getvalue()


class TestOnBlocks(ReadyCase):
    def test_all_three_present_passes(self):
        code, out = self.ready()
        self.assertEqual(code, 0, out)

    def test_each_missing_piece_blocks_and_is_named(self):
        for missing, word in (("overview.md", "總覽"), ("report.html", "report.html")):
            with self.subTest(missing=missing):
                saved = (self.spec / missing).read_text(encoding="utf-8")
                (self.spec / missing).unlink()
                code, out = self.ready()
                self.assertEqual(code, 1, out)
                self.assertIn(word, out)
                self.assertIn("不准合併", out)
                (self.spec / missing).write_text(saved, encoding="utf-8")

    def test_empty_overview_counts_as_missing(self):
        (self.spec / "overview.md").write_text(" \n", encoding="utf-8")
        code, out = self.ready()
        self.assertEqual(code, 1, out)
        self.assertIn("總覽", out)

    def test_no_ok_commit_or_a_newer_commit_blocks(self):
        self.need_user_test()
        data = json.loads((self.root / ".yunstack" / "state.json").read_text(encoding="utf-8"))
        del data["specs"][0]["approved_commit"]
        (self.root / ".yunstack" / "state.json").write_text(json.dumps(data), encoding="utf-8")
        code, out = self.ready()
        self.assertEqual(code, 1, out)
        self.assertIn("OK", out)
        data["specs"][0]["approved_commit"] = self.head
        (self.root / ".yunstack" / "state.json").write_text(json.dumps(data), encoding="utf-8")
        _git(self.root, "commit", "-q", "--allow-empty", "-m", "after OK")
        code, out = self.ready(commit=_git(self.root, "rev-parse", "HEAD"))
        self.assertEqual(code, 1, out)
        self.assertIn("核准後又有改動", out)

    def test_all_missing_lists_all_three(self):
        self.need_user_test()
        (self.spec / "overview.md").unlink()
        (self.spec / "report.html").unlink()
        data = json.loads((self.root / ".yunstack" / "state.json").read_text(encoding="utf-8"))
        del data["specs"][0]["approved_commit"]
        (self.root / ".yunstack" / "state.json").write_text(json.dumps(data), encoding="utf-8")
        code, out = self.ready()
        self.assertEqual(code, 1)
        for word in ("總覽", "report.html", "OK"):
            self.assertIn(word, out)

    def test_on_without_or_with_a_broken_state_json_fails_saying_why(self):
        self.need_user_test()
        for content, word in ((None, "state_ctl.py init"), ("{not json", "JSON")):
            with self.subTest(content=content):
                path = self.root / ".yunstack" / "state.json"
                if content is None:
                    path.unlink(missing_ok=True)
                else:
                    path.write_text(content, encoding="utf-8")
                code, out = self.ready()
                self.assertEqual(code, 1, out)
                self.assertIn(word, out)
                self.assertNotIn("Traceback", out)

    def test_auto_handoff_reminds_to_hand_over(self):
        code, out = self.ready()
        self.assertEqual(code, 0, out)
        self.assertIn("合併後要交給 handoff 換主 session", out)
        self.write_workflow(self.review, extra="runtime:\n  auto_handoff: false\n")
        code, out = self.ready()
        self.assertEqual(code, 0, out)
        self.assertNotIn("handoff", out)

    def test_unknown_spec_and_unknown_commit_fail_without_traceback(self):
        code, out = self.ready(spec="999-none")
        self.assertEqual(code, 1, out)
        code, out = self.ready(commit="deadbeefdeadbeef")
        self.assertEqual(code, 1, out)
        self.assertNotIn("Traceback", out)


class TestOffDoesNothing(ReadyCase):
    review = "  completion_report: false\n"

    def test_nothing_is_checked_when_off(self):
        for name in ("overview.md", "report.html"):
            (self.spec / name).unlink()
        data = json.loads((self.root / ".yunstack" / "state.json").read_text(encoding="utf-8"))
        del data["specs"][0]["approved_commit"]
        (self.root / ".yunstack" / "state.json").write_text(json.dumps(data), encoding="utf-8")
        code, out = self.ready()
        self.assertEqual(code, 0, out)
        self.assertIn("completion_report", out)

    def test_off_needs_no_state_json(self):
        """Review round 1 #7: ready read state.json before the switch, so off without state.json blocked the merge."""
        (self.root / ".yunstack" / "state.json").unlink()
        code, out = self.ready()
        self.assertEqual(code, 0, out)
        self.assertIn("completion_report", out)

    def test_off_with_a_broken_state_json_still_passes(self):
        (self.root / ".yunstack" / "state.json").write_text("{not json", encoding="utf-8")
        code, out = self.ready()
        self.assertEqual(code, 0, out)
        self.assertNotIn("Traceback", out)

    def complete_problems(self, review):
        """check_complete on a project where notifier_summary runs on antigravity under subagent, which only spawns
 claude: the role is reported unless the switch says ship never sends it."""
        from tools.workflow_config import ROLE_NAMES
        roles = ["roles:"]
        for name in ROLE_NAMES:
            engine = "antigravity" if name == "notifier_summary" else "claude"
            roles += [f"  {name}:", f"    engine: {engine}", "    model: sonnet", "    effort: low"]
        (self.root / ".yunstack" / "roles.yaml").write_text("\n".join(roles) + "\n", encoding="utf-8")
        (self.root / ".yunstack" / "constitution.md").write_text("x\n", encoding="utf-8")
        (self.root / "AGENTS.md").write_text("x\n", encoding="utf-8")
        (self.root / ".yunstack" / "workflow.yaml").write_text(
            "preset: personal-app\nruntime:\n  platform: subagent\nverification:\n  checks:\n    - python -m unittest\n"
            + (f"review:\n{review}" if review else ""), encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            return check_complete(self.root)

    def test_off_means_notifier_summary_is_never_sent(self):
        self.assertEqual(self.complete_problems(self.review), [])

    def test_on_or_unwritten_still_checks_notifier_summary(self):
        for review in ("  completion_report: true\n", ""):
            with self.subTest(review=review):
                problems = self.complete_problems(review)
                self.assertEqual(len(problems), 1, problems)
                self.assertIn("roles.notifier_summary", problems[0])

    def test_old_report_overview_key_maps_the_same_way(self):
        self.assertEqual(self.complete_problems("  report_overview: false\n"), [])
        self.assertTrue(any("notifier_summary" in p for p in self.complete_problems("  report_overview: true\n")))

    def test_ship_says_off_skips_all_three(self):
        text = (REPO / "skills" / "ship" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("review.completion_report", text)
        self.assertIn("state_ctl.py ready", text)
        self.assertNotIn("report_overview", text)


class TestUnwrittenIsOn(unittest.TestCase):
    def test_every_preset_has_it_on(self):
        for name in ALL_PRESETS:
            with self.subTest(name):
                self.assertIs(load_preset(name)["review"]["completion_report"], True)

    def test_unwritten_in_the_merged_config_is_on(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".yunstack").mkdir()
            (Path(tmp) / ".yunstack" / "workflow.yaml").write_text("preset: personal-app\n", encoding="utf-8")
            self.assertIs(load_workflow_config(project_root=tmp)["review"]["completion_report"], True)
        cfg = load_preset("personal-app")
        del cfg["review"]["completion_report"]
        self.assertEqual(validate_config(cfg), [])

    def test_must_be_a_bool(self):
        cfg = load_preset("personal-app")
        cfg["review"]["completion_report"] = "yes"
        self.assertTrue(any("review.completion_report" in e for e in validate_config(cfg)))


class TestReplacesReportOverview(unittest.TestCase):
    def load(self, review):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".yunstack").mkdir()
            (Path(tmp) / ".yunstack" / "workflow.yaml").write_text("preset: personal-app\nreview:\n" + review,
                                                                    encoding="utf-8")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                cfg = load_workflow_config(project_root=tmp)
            return cfg, err.getvalue()

    def test_old_false_turns_the_new_switch_off_and_says_so(self):
        cfg, err = self.load("  report_overview: false\n")
        self.assertIs(cfg["review"]["completion_report"], False)
        self.assertNotIn("report_overview", cfg["review"])
        self.assertEqual(validate_config(cfg), [])
        self.assertIn("review.report_overview", err)
        self.assertIn("review.completion_report", err)

    def test_old_true_keeps_it_on(self):
        cfg, err = self.load("  report_overview: true\n")
        self.assertIs(cfg["review"]["completion_report"], True)
        self.assertIn("review.completion_report", err)

    def test_the_new_key_written_wins(self):
        cfg, _ = self.load("  report_overview: false\n  completion_report: true\n")
        self.assertIs(cfg["review"]["completion_report"], True)

    def test_old_key_with_a_bad_value_is_an_error_naming_the_new_key(self):
        cfg, _ = self.load("  report_overview: maybe\n")
        errors = validate_config(cfg)
        self.assertTrue(any("review.report_overview" in e and "review.completion_report" in e for e in errors), errors)

    def test_presets_panel_and_ship_no_longer_name_the_old_key(self):
        for path in [*PRESETS_DIR.rglob("*.yaml"), REPO / "tools" / "panel" / "settings.json",
                     REPO / "tools" / "panel" / "index.html", REPO / "tools" / "settings_panel.py",
                     REPO / "skills" / "ship" / "SKILL.md"]:
            with self.subTest(path.name):
                self.assertNotIn("report_overview", path.read_text(encoding="utf-8"))
        texts = json.loads((REPO / "tools" / "panel" / "settings.json").read_text(encoding="utf-8"))
        self.assertIn('"review.completion_report"', json.dumps(texts, ensure_ascii=False))


class TestOnlyUnmergedSpecs(ReadyCase):
    def test_spec_already_on_the_main_branch_is_not_blocked(self):
        old = self.root / "specs" / "001-old"
        _git(self.root, "checkout", "-q", "main")
        old.mkdir(parents=True)
        (old / "spec.md").write_text("# 001\n", encoding="utf-8")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "001 merged long ago")
        main_head = _git(self.root, "rev-parse", "HEAD")
        code, out = self.ready(spec="001-old", commit=main_head)
        self.assertEqual(code, 0, out)
        self.assertIn("不補", out)


if __name__ == "__main__":
    unittest.main()
