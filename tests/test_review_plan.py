"""tools/review_plan.py: which reviewers one review sends, from review.depth/levels and roles.yaml."""
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.test_workflow_config import VALID_ROLES, roles_yaml
from tests.git_repo import make_repo
from tests.test_check_spec import REVIEW_HEAD, make_lite_spec
from tools.change_scope import PlanError
from tools.review_plan import FIX_FOCUS, main, review_plan

REPO = Path(__file__).resolve().parent.parent
TWO_BUGS = [
    {"engine": "claude", "model": "opus", "effort": "high"},
    {"engine": "antigravity", "model": "gemini-pro", "effort": "medium"},
]


def _git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout


_TEMPLATES = {}  # (workflow.yaml, roles.yaml) -> a repo built once for the whole module


def _template(workflow, roles):
    """A repo with one commit on main and feat/demo checked out; tests copy it, far cheaper than 7 git processes."""
    key = (workflow, roles)
    if key not in _TEMPLATES:
        folder = tempfile.TemporaryDirectory()
        make_repo(folder.name, files={".yunstack/workflow.yaml": workflow, ".yunstack/roles.yaml": roles,
                                      "app.py": "print(1)\n"}, feature="feat/demo")
        _TEMPLATES[key] = folder
    return _TEMPLATES[key].name


def tearDownModule():
    """Also run by test_review_plan_levels, which shares the cache: empty it so a later module builds afresh."""
    while _TEMPLATES:
        _TEMPLATES.popitem()[1].cleanup()


class ReviewPlanCase(unittest.TestCase):
    roles = VALID_ROLES
    workflow = "preset: personal-app\n"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "repo"
        shutil.copytree(_template(self.workflow, roles_yaml(self.roles)), self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def write_workflow(self, review_lines):
        text = "preset: personal-app\n" + (f"review:\n{review_lines}" if review_lines else "")
        (self.root / ".yunstack" / "workflow.yaml").write_text(text, encoding="utf-8")

    def write_roles(self, roles):
        (self.root / ".yunstack" / "roles.yaml").write_text(roles_yaml(roles), encoding="utf-8")

    def plan(self, **kw):
        return review_plan(self.root, "main", **kw)

    def roles_sent(self, plan):
        return [(r["role"], r["index"]) for r in plan["reviewers"]]


class FixRoundCase(ReviewPlanCase):
    """rounds after the first are fix rounds, read from <spec>/review.md; review_plan takes the spec."""

    roles = {**VALID_ROLES, "reviewer_bugs": TWO_BUGS}
    # (no workflow documents on a feature branch) is check_spec's own test; off here, it saves 5 git processes a plan.
    workflow = "preset: personal-app\ngit:\n  workflow_docs: []\n"
    SPEC = "specs/002-demo"

    def setUp(self):
        super().setUp()
        self.spec_dir = make_lite_spec(self.root, {"tdd-red.md": "不適用：review_plan 測試夾具\n"}, name="002-demo")
        self.rounds = []

    def commit(self, message="work"):
        """Commit everything and return the short hash, read from git commit's own summary line."""
        _git(self.root, "add", "-A")
        summary = _git(self.root, "commit", "--allow-empty", "-m", message)
        return re.search(r"^\[\S+ ([0-9a-f]+)\]", summary, re.M).group(1)

    def reviewed(self, fix=False, level="lite"):
        """One review round on HEAD, written the way the review Skill writes it; review.md goes in the next commit."""
        sha = self.commit("before review")
        kind = "（修正輪）" if fix else ""
        self.rounds.insert(0, f"## 第 {len(self.rounds) + 1} 輪（{sha}）\n審查等級：{level}{kind}\n")
        (self.spec_dir / "review.md").write_text("# 審查紀錄\n\n" + "\n".join(self.rounds) + "\n" + REVIEW_HEAD,
                                                  encoding="utf-8")
        return sha

    def run_cli(self, *args):
        """tools/review_plan.py's main() in this process: the CLI path without starting another Python."""
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main([*args, "--project", str(self.root)])
        return SimpleNamespace(returncode=code, stdout=out.getvalue(), stderr=err.getvalue())

    def plan(self, **kw):
        return review_plan(self.root, "main", spec=self.SPEC, **kw)


class TestFullRound(FixRoundCase):
    def test_first_round_with_a_spec_is_a_full_review(self):
        plan = self.plan()
        self.assertEqual((plan["round"], plan["kind"]), (1, "完整審查"))
        self.assertEqual(self.roles_sent(plan), [("reviewer_bugs", 1), ("reviewer_spec", 1)])

    def test_without_a_spec_nothing_changes(self):
        plan = review_plan(self.root, "main")
        self.assertEqual(plan["kind"], "完整審查")
        self.assertIsNone(plan["round"])
        self.assertEqual(self.roles_sent(plan), [("reviewer_bugs", 1), ("reviewer_spec", 1)])

    def test_full_review_at_deep_keeps_every_role(self):
        plan = self.plan(high_risk=True)
        self.assertEqual(self.roles_sent(plan), [
            ("reviewer_standards", 1), ("reviewer_standards", 2), ("reviewer_bugs", 1), ("reviewer_bugs", 2),
            ("reviewer_verifier", 1), ("reviewer_security", 1), ("reviewer_spec", 1),
        ])


class TestFixRoundDetection(FixRoundCase):
    """a fix round that touches no code sends no reviewer."""

    def test_docs_and_evidence_only_send_nobody(self):
        self.reviewed()
        (self.root / "README.md").write_text("改說明\n", encoding="utf-8")
        (self.spec_dir / "proof.md").write_text((self.spec_dir / "proof.md").read_text(encoding="utf-8") + "\n補證據\n",
                                                encoding="utf-8")
        (self.spec_dir / "after.png").write_bytes(b"\x89PNG new screenshot")
        plan = self.plan()
        self.assertEqual((plan["round"], plan["kind"]), (2, "修正輪"))
        self.assertEqual(plan["reviewers"], [])
        self.assertIn("測試", plan["note"])
        self.assertIn("check_spec", plan["note"])

    def test_config_files_only_send_nobody(self):
        self.reviewed()
        (self.root / "settings.json").write_text("{}\n", encoding="utf-8")
        (self.root / "conf").mkdir()
        (self.root / "conf" / "app.yaml").write_text("a: 1\n", encoding="utf-8")
        (self.root / "setup.toml").write_text("[x]\n", encoding="utf-8")
        self.assertEqual(self.plan()["reviewers"], [])

    def test_code_in_the_spec_folder_is_evidence(self):
        self.reviewed()
        (self.spec_dir / "repro.py").write_text("print(1)\n", encoding="utf-8")
        self.assertEqual(self.plan()["reviewers"], [])


class TestFixRoundRangeAndFocus(FixRoundCase):
    """a fix round that touches code sends one reviewer_bugs, set like round 1's first one."""

    def test_code_change_sends_one_bugs_reviewer_like_round_one(self):
        first = self.plan(high_risk=True)
        since = self.reviewed(level="deep")
        (self.root / "app.py").write_text("print(3)\n", encoding="utf-8")
        self.commit("fix")
        plan = self.plan(high_risk=True)
        self.assertEqual(plan["kind"], "修正輪")
        bugs = [r for r in plan["reviewers"] if r["role"] == "reviewer_bugs"]
        self.assertEqual(len(bugs), 1)
        round_one = next(r for r in first["reviewers"] if r["role"] == "reviewer_bugs" and r["index"] == 1)
        self.assertEqual(bugs[0], round_one)
        roles = {r["role"] for r in plan["reviewers"]}
        self.assertNotIn("reviewer_spec", roles)
        self.assertEqual(roles - {"reviewer_bugs", "reviewer_verifier"}, set())
        self.assertEqual(plan["since"], since)
        self.assertEqual(plan["focus"], FIX_FOCUS)
        self.assertIn("呼叫處", FIX_FOCUS)

    def test_uncommitted_new_or_deleted_code_counts(self):
        self.reviewed()
        (self.root / "new_module.py").write_text("x = 1\n", encoding="utf-8")
        self.assertEqual(self.roles_sent(self.plan()), [("reviewer_bugs", 1)])
        (self.root / "new_module.py").unlink()
        (self.root / "app.py").unlink()
        self.assertEqual(self.roles_sent(self.plan()), [("reviewer_bugs", 1)])

    def test_generated_code_changed_or_deleted_is_not_code(self):
        """Review round 1 (r4):.gitattributes linguist-generated, not only lock files (which are config anyway)."""
        (self.root / ".gitattributes").write_text("dist/* linguist-generated\n", encoding="utf-8")
        (self.root / "dist").mkdir()
        (self.root / "dist" / "bundle.js").write_text("x\n", encoding="utf-8")
        self.reviewed()
        (self.root / "dist" / "bundle.js").write_text("y\n", encoding="utf-8")
        self.assertEqual(self.plan()["reviewers"], [])
        (self.root / "dist" / "bundle.js").unlink()
        self.assertEqual(self.plan()["reviewers"], [])

    def test_generated_files_are_not_code(self):
        self.reviewed()
        (self.root / "package-lock.json").write_text("{}\n", encoding="utf-8")
        self.assertEqual(self.plan()["reviewers"], [])


class TestFixRoundLimit(FixRoundCase):
    """the verifier follows review.levels; in a fix round it is marked 「只在有發現沒附重現時派」."""

    def test_level_with_verifier_lists_it_with_the_condition(self):
        self.reviewed(level="deep")
        (self.root / "app.py").write_text("print(3)\n", encoding="utf-8")
        plan = self.plan(high_risk=True)
        self.assertEqual(self.roles_sent(plan), [("reviewer_bugs", 1), ("reviewer_verifier", 1)])
        verifier = plan["reviewers"][1]
        self.assertIn("只在有發現沒附重現時派", verifier["note"])
        expected = VALID_ROLES["reviewer_verifier"]
        self.assertEqual((verifier["model"], verifier["effort"]), (expected["model"], expected["effort"]))

    def test_level_without_verifier_lists_none(self):
        self.reviewed()
        (self.root / "app.py").write_text("print(3)\n", encoding="utf-8")
        self.assertEqual(self.roles_sent(self.plan()), [("reviewer_bugs", 1)])
        self.assertNotIn("reviewer_verifier", [r for r, _ in self.roles_sent(self.plan())])


class TestFixRoundNonCodeChanges(FixRoundCase):
    """round 1 and an amended spec are full reviews; 2 fix rounds at most, the third stops."""

    def test_third_fix_round_stops_without_reviewers(self):
        self.reviewed()
        self.reviewed(fix=True)
        self.reviewed(fix=True)
        (self.root / "app.py").write_text("print(9)\n", encoding="utf-8")
        with self.assertRaises(PlanError) as caught:
            self.plan()
        for piece in ("修正輪上限", "主 session", "2"):
            self.assertIn(piece, str(caught.exception))

    def test_docs_only_third_fix_round_also_stops(self):
        self.reviewed()
        self.reviewed(fix=True)
        self.reviewed(fix=True)
        with self.assertRaises(PlanError):
            self.plan()

    def test_second_fix_round_is_still_fine(self):
        self.reviewed()
        self.reviewed(fix=True)
        (self.root / "app.py").write_text("print(9)\n", encoding="utf-8")
        plan = self.plan()
        self.assertEqual((plan["round"], plan["kind"]), (3, "修正輪"))

    def test_amended_spec_is_a_full_review_and_starts_the_count_again(self):
        self.reviewed()
        self.reviewed(fix=True)
        self.reviewed(fix=True)
        spec = self.spec_dir / "spec.md"
        spec.write_text(spec.read_text(encoding="utf-8").replace("使用者能匯出報表。", "使用者能匯出報表與圖表。"),
                        encoding="utf-8")
        plan = self.plan()
        self.assertEqual((plan["round"], plan["kind"]), (4, "完整審查"))
        self.assertEqual(self.roles_sent(plan), [("reviewer_bugs", 1), ("reviewer_spec", 1)])
        self.assertEqual(plan["full_rounds"], 1)  # rounds already done; this one is the second full review
        self.reviewed()
        (self.root / "app.py").write_text("print(9)\n", encoding="utf-8")
        self.assertEqual(self.plan()["kind"], "修正輪")

    def test_round_counts_are_reported(self):
        self.reviewed()
        self.reviewed(fix=True)
        plan = self.plan()
        self.assertEqual((plan["full_rounds"], plan["fix_rounds"]), (1, 1))


class TestFixRoundMaxFullRounds(FixRoundCase):
    """a fix after a blackbox-test rejection is a fix round too."""

    def test_fix_after_acceptance_rejection_is_a_fix_round(self):
        self.reviewed()
        (self.spec_dir / "acceptance.md").write_text("# 結果驗收\n\n- FR-002：不過\n", encoding="utf-8")
        self.commit("blackbox rejected")
        (self.root / "app.py").write_text("print(4)\n", encoding="utf-8")
        plan = self.plan()
        self.assertEqual(plan["kind"], "修正輪")
        self.assertEqual(self.roles_sent(plan), [("reviewer_bugs", 1)])


class TestBrokenReviewFile(FixRoundCase):
    """Abnormal review.md: a round whose commit git does not know, a heading without a commit, no headings."""

    def test_unknown_round_commit_fails_and_names_it(self):
        (self.spec_dir / "review.md").write_text("## 第 1 輪（abc1234）\n審查等級：lite\n\n" + REVIEW_HEAD,
                                                  encoding="utf-8")
        with self.assertRaises(PlanError) as caught:
            self.plan()
        self.assertIn("abc1234", str(caught.exception))
        self.assertIn("review.md", str(caught.exception))

    def test_round_commit_left_behind_by_a_rebase_fails(self):
        """Review round 1 (r1): the commit still exists after a rebase but is no longer on the branch."""
        old = self.reviewed()
        self.commit("review.md")
        _git(self.root, "checkout", "-q", "main")
        (self.root / "from_main.py").write_text("y = 1\n", encoding="utf-8")
        self.commit("main moves on")
        _git(self.root, "checkout", "-q", "feat/demo")
        _git(self.root, "rebase", "-q", "main")
        (self.root / "README.md").write_text("doc\n", encoding="utf-8")
        with self.assertRaises(PlanError) as caught:
            self.plan()
        self.assertIn(old, str(caught.exception))
        self.assertIn("rebase", str(caught.exception))

    def test_missing_git_fails_as_a_plan_error(self):
        self.reviewed()
        with mock.patch("tools.git_cmd.subprocess.run", side_effect=FileNotFoundError("git")), \
                mock.patch("tools.git_cmd.subprocess.run", side_effect=FileNotFoundError("git")):
            result = self.run_cli("main", "--spec", self.SPEC)
        self.assertEqual(result.returncode, 1)
        self.assertIn("找不到 git", result.stdout)
        self.assertNotIn("UTF-8", result.stdout)

    def test_heading_without_commit_fails(self):
        (self.spec_dir / "review.md").write_text("## 第 1 輪\n審查等級：lite\n\n" + REVIEW_HEAD, encoding="utf-8")
        with self.assertRaises(PlanError) as caught:
            self.plan()
        self.assertIn("第 1 輪", str(caught.exception))

    def test_spec_outside_the_project_fails(self):
        with tempfile.TemporaryDirectory() as other:
            with self.assertRaises(PlanError) as caught:
                review_plan(self.root, "main", spec=str(make_lite_spec(Path(other))))
        self.assertIn("不在專案", str(caught.exception))

    def test_review_file_not_utf8_fails_without_traceback(self):
        (self.spec_dir / "review.md").write_bytes("## 第 1 輪（abc1234）\n".encode("big5"))
        result = self.run_cli("main", "--spec", self.SPEC)
        self.assertEqual(result.returncode, 1)
        self.assertIn("UTF-8", result.stdout)
        self.assertNotIn("Traceback", result.stderr)

    def test_templates_are_rebuilt_after_the_module_cleans_them(self):
        """Review round 2: test_review_plan_levels shares these templates; after one module's tearDownModule
 the other (same process, e.g. unittest discover) must get a fresh one, not a deleted folder."""
        from tests import test_review_plan as module
        first = module._template(self.workflow, roles_yaml(self.roles))
        module.tearDownModule()
        self.assertEqual(module._TEMPLATES, {})
        again = module._template(self.workflow, roles_yaml(self.roles))
        self.assertTrue((Path(again) / ".git").is_dir())
        self.assertFalse(Path(first).exists())

    def test_review_file_without_rounds_is_round_one(self):
        (self.spec_dir / "review.md").write_text("# 審查紀錄\n\n" + REVIEW_HEAD, encoding="utf-8")
        self.assertEqual(self.plan()["round"], 1)


class TestRenames(FixRoundCase):
    """a fix round that renames code to a non-code name, or moves it into the spec folder,
 still changed code (git's rename detection used to show only the new name)."""

    def test_code_renamed_to_a_doc_sends_bugs(self):
        self.reviewed()
        _git(self.root, "mv", "app.py", "docs.md")
        self.commit("rename")
        self.assertEqual(self.roles_sent(self.plan()), [("reviewer_bugs", 1)])

    def test_git_mv_code_into_docs_folder_sends_bugs(self):
        self.reviewed()
        (self.root / "docs").mkdir()
        _git(self.root, "mv", "app.py", "docs/app.md")
        self.assertEqual(self.roles_sent(self.plan()), [("reviewer_bugs", 1)])

    def test_code_moved_into_the_spec_folder_sends_bugs(self):
        self.reviewed()
        _git(self.root, "mv", "app.py", f"{self.SPEC}/app.py")
        self.commit("move")
        self.assertEqual(self.roles_sent(self.plan()), [("reviewer_bugs", 1)])


class TestLevelLine(FixRoundCase):
    """how review_plan reads the 「審查等級」 line under a round heading."""

    def write_rounds(self, *rounds):
        """rounds: (heading suffix, level line) newest first; every commit is HEAD, which is on the branch."""
        sha = self.commit("before review")
        body = "\n".join(f"## 第 {len(rounds) - i} 輪（{sha}）{gap}\n{line}\n" for i, (gap, line) in enumerate(rounds))
        (self.spec_dir / "review.md").write_text("# 審查紀錄\n\n" + body + "\n" + REVIEW_HEAD, encoding="utf-8")

    def test_whitespace_only_line_before_the_level_line_keeps_the_fix_count(self):
        self.write_rounds(("\n   \t", "審查等級：lite（修正輪）"), ("\n  ", "審查等級：lite（修正輪）"), ("", "審查等級：lite"))
        with self.assertRaises(PlanError) as caught:
            self.plan()
        self.assertIn("修正輪上限", str(caught.exception))

    def test_whitespace_only_line_counts_one_fix_round(self):
        self.write_rounds(("\n \n", "審查等級：lite（修正輪第 1 次，review_plan --spec 判定）"), ("", "審查等級：lite"))
        plan = self.plan()
        self.assertEqual((plan["full_rounds"], plan["fix_rounds"]), (1, 1))

    def test_full_review_note_mentioning_fix_round_is_a_full_review(self):
        self.write_rounds(("", "審查等級：lite（第 3 輪修正輪後 amend，完整審查）"),
                          ("", "審查等級：lite（修正輪第 2 次＝上限）"), ("", "審查等級：lite（修正輪第 1 次）"),
                          ("", "審查等級：lite"))
        plan = self.plan()
        self.assertEqual((plan["full_rounds"], plan["fix_rounds"]), (2, 0))
        self.assertEqual(plan["kind"], "修正輪")

    def test_real_fix_round_notes_still_count(self):
        self.write_rounds(("", "審查等級：lite（修正輪第 2 次＝上限，review_plan --spec 判定）"),
                          ("", "審查等級：deep（修正輪）"), ("", "審查等級：lite（bugs 1、spec 1）"))
        with self.assertRaises(PlanError):
            self.plan()


class TestCheckSpecFirst(FixRoundCase):
    """with a spec, review_plan runs check_spec --stage post first and prints no plan when it fails."""

    def test_failing_check_spec_prints_its_problems_and_no_plan(self):
        (self.spec_dir / "proof.md").unlink()
        result = self.run_cli("main", "--spec", self.SPEC)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("check_spec", result.stdout)
        self.assertIn("缺 proof.md", result.stdout)
        self.assertNotIn("等級：", result.stdout)
        self.assertNotIn("Traceback", result.stderr)

    def test_manual_evidence_from_older_code_blocks_the_plan(self):
        from tools.run_checks import verification_tree_id
        tree = verification_tree_id(self.root)
        proof = (self.spec_dir / "proof.md").read_text(encoding="utf-8")
        proof = proof.replace("- 指令：`python -m unittest tests.test_export`", f"- 程式版本：{tree}\n- 指令：`python -m unittest tests.test_export`")
        proof = proof.replace("- 改前：原本沒有", "- 程式版本：0000000000000000000000000000000000000000\n- 改前：原本沒有")
        (self.spec_dir / "proof.md").write_text(proof, encoding="utf-8")
        with mock.patch.dict(os.environ, {"CI": ""}):  # versions are not compared in CI
            result = self.run_cli("main", "--spec", self.SPEC)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FR-002", result.stdout)
        self.assertIn("重做", result.stdout)
        self.assertNotIn("等級：", result.stdout)

    def test_missing_spec_folder_fails(self):
        result = self.run_cli("main", "--spec", "specs/999-nosuch")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("缺 spec.md", result.stdout)

    def test_passing_check_spec_prints_the_plan_with_round(self):
        result = self.run_cli("main", "--spec", self.SPEC)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("等級：lite", result.stdout)
        self.assertIn("第 1 輪", result.stdout)

    def test_without_spec_check_spec_is_not_run(self):
        (self.spec_dir / "proof.md").unlink()
        result = self.run_cli("main")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("等級：lite", result.stdout)

    def test_stop_prints_reason_and_exit_code(self):
        self.reviewed()
        self.reviewed(fix=True)
        self.reviewed(fix=True)
        result = self.run_cli("main", "--spec", self.SPEC, "--json")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("修正輪上限", result.stdout)
        self.assertNotIn("reviewer_bugs", result.stdout)


class TestTaskFiles(FixRoundCase):
    """review_plan --write-tasks writes each reviewer's task file; nobody hand-writes one."""

    def test_every_reviewer_gets_a_task_file_with_range_role_reproduction_and_spec(self):
        result = self.run_cli("--spec", self.SPEC, "--write-tasks", "--json")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        plan = json.loads(result.stdout)
        self.assertEqual([r["role"] for r in plan["reviewers"]], ["reviewer_bugs", "reviewer_spec"])
        for reviewer in plan["reviewers"]:
            task = self.root / reviewer["task"]
            text = task.read_text(encoding="utf-8")
            self.assertIn(reviewer["role"], text)
            self.assertIn("git merge-base main HEAD", text)
            self.assertIn("git show main:REVIEW.md", text)
            self.assertIn("specs/002-demo/spec.md", text)
            self.assertIn("重現", text)
            self.assertIn("固定詞表", text)
        bugs = (self.root / plan["reviewers"][0]["task"]).read_text(encoding="utf-8")
        self.assertIn("能執行的指令或腳本", bugs)
        spec = (self.root / plan["reviewers"][1]["task"]).read_text(encoding="utf-8")
        self.assertIn("FR／NFR", spec)

    def test_fix_round_task_names_the_range_and_focus(self):
        since = self.reviewed()
        (self.root / "app.py").write_text("print(2)\n", encoding="utf-8")
        result = self.run_cli("--spec", self.SPEC, "--write-tasks", "--json")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        plan = json.loads(result.stdout)
        text = (self.root / plan["reviewers"][0]["task"]).read_text(encoding="utf-8")
        self.assertIn(f"git diff {since}..HEAD", text)
        self.assertIn(FIX_FOCUS, text)


class TestMaxRounds(FixRoundCase):
    """full reviews at review.max_rounds with an important still open: no next round."""

    def three_full_rounds_with_an_open_important(self):
        for _ in range(3):
            self.reviewed()
        text = (self.spec_dir / "review.md").read_text(encoding="utf-8")
        (self.spec_dir / "review.md").write_text(
            text + "| 3 | reviewer_bugs | important | 正確性 | app.py:1 | 還是錯 | |\n", encoding="utf-8")

    def test_stops_and_hands_back_to_the_main_session(self):
        self.three_full_rounds_with_an_open_important()
        result = self.run_cli("main", "--spec", self.SPEC)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("review.max_rounds", result.stdout)
        self.assertIn("重想做法", result.stdout)
        self.assertNotIn("等級：", result.stdout)

    def test_below_the_limit_it_is_check_spec_that_complains(self):
        self.three_full_rounds_with_an_open_important()
        self.write_workflow("  max_rounds: 4\n")
        result = self.run_cli("main", "--spec", self.SPEC)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertNotIn("review.max_rounds", result.stdout)
        self.assertIn("check_spec", result.stdout)


class TestStaticAnalysis(FixRoundCase):
    """with review.static_analysis, task files carry this PR's scan, or why it could not be read."""

    workflow = "preset: personal-app\ngit:\n  workflow_docs: []\nreview:\n  static_analysis: [sonarcloud]\n"
    ISSUES = {"issues": [{"rule": "python:S1481", "severity": "MINOR", "component": "ELSKKR_yunstack:app.py",
                          "line": 1, "message": "Remove the unused local variable"}]}

    def tasks(self, pr=7, issues=None, error=None, key=True):
        if key:
            (self.root / "sonar-project.properties").write_text("sonar.projectKey=ELSKKR_yunstack\n", encoding="utf-8")

        def fetch(url, token):
            if error:
                raise OSError(error)
            self.urls.append(url)
            return issues if issues is not None else self.ISSUES
        self.urls = []
        with mock.patch("tools.review_plan._pr_number", return_value=(pr, "" if pr else "沒有這個分支的 PR")), \
                mock.patch("tools.review_plan._fetch_json", side_effect=fetch):
            result = self.run_cli("--spec", self.SPEC, "--write-tasks", "--json")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        plan = json.loads(result.stdout)
        return (self.root / plan["reviewers"][0]["task"]).read_text(encoding="utf-8")

    def test_issues_of_this_pr_are_in_the_task(self):
        text = self.tasks()
        self.assertIn("sonarcloud", text)
        self.assertIn("python:S1481", text)
        self.assertIn("Remove the unused local variable", text)
        self.assertIn("pullRequest=7", self.urls[0])
        self.assertIn("ELSKKR_yunstack", self.urls[0])

    def test_no_issue_says_so(self):
        self.assertIn("沒有 issue", self.tasks(issues={"issues": []}))

    def test_missing_project_key_says_so_and_sends_no_request(self):
        """Review round 1 nit: no project key, no request (it would read as 「沒有 issue」)."""
        text = self.tasks(key=False)
        self.assertIn("抓不到", text)
        self.assertIn("project_key", text)
        self.assertEqual(self.urls, [])

    def test_without_a_pr_or_when_fetching_fails_the_task_says_why(self):
        text = self.tasks(pr=None)
        self.assertIn("抓不到", text)
        self.assertIn("PR", text)
        text = self.tasks(error="連不上 sonarcloud.io")
        self.assertIn("抓不到", text)
        self.assertIn("連不上 sonarcloud.io", text)


class TestRulesRef(FixRoundCase):
    """the base and REVIEW.md come from verification.review_rules_ref (unwritten: git.main_branch)."""

    def test_rules_ref_is_the_base_and_the_rules_source(self):
        _git(self.root, "branch", "develop", "main")
        with open(self.root / ".yunstack" / "workflow.yaml", "a", encoding="utf-8") as handle:
            handle.write("verification:\n  review_rules_ref: develop\n")
        result = self.run_cli("--spec", self.SPEC, "--write-tasks", "--json")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        plan = json.loads(result.stdout)
        self.assertEqual(plan["base"], "develop")
        text = (self.root / plan["reviewers"][0]["task"]).read_text(encoding="utf-8")
        self.assertIn("git show develop:REVIEW.md", text)
        self.assertIn("git merge-base develop HEAD", text)

    def test_unwritten_rules_ref_is_the_main_branch(self):
        self.assertEqual(review_plan(self.root, spec=self.SPEC)["base"], "main")



class TestReviewRound1Fixes(unittest.TestCase):
    """ nit and SonarCloud S8786 (no backtracking regular expression)."""

    def test_fix_level_line(self):
        from tools.review_plan import FIX_LEVEL_RE
        cases = {"審查等級：lite（修正輪）": True, "審查等級： lite （修正輪第 1 次）": True, "審查等級：（修正輪）": True,
                 "審查等級:lite(修正輪": True, "審查等級：lite（第 3 輪修正輪後 amend，完整審查）": False,
                 "審查等級：lite x（修正輪）": False}
        for line, fix in cases.items():
            self.assertEqual(FIX_LEVEL_RE.match(line) is not None, fix, line)


class TestPackedDiffAndRules(FixRoundCase):
    """review_plan --write-tasks packs the diff (committed, uncommitted, untracked) and base
 REVIEW.md into readable files inside the work dir so reviewers need not run git."""

    def test_full_review_packs_diff_uncommitted_untracked_and_base_review_md(self):
        branch = _git(self.root, "rev-parse", "--abbrev-ref", "HEAD").strip()
        _git(self.root, "checkout", "-q", "main")
        (self.root / "REVIEW.md").write_text("# MAIN RULES v1\n", encoding="utf-8")
        _git(self.root, "add", "REVIEW.md")
        _git(self.root, "commit", "-q", "-m", "add main REVIEW.md")
        _git(self.root, "checkout", "-q", branch)
        _git(self.root, "rebase", "-q", "main")
        (self.root / "app.py").write_text("print('uncommitted_change')\n", encoding="utf-8")
        (self.root / "brand_new.py").write_text("NEW_CONST = 42\n", encoding="utf-8")

        result = self.run_cli("--spec", self.SPEC, "--write-tasks", "--json")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        plan = json.loads(result.stdout)
        diff_file = self.root / plan["diff_file"]
        rules_file = self.root / plan["review_rules_file"]
        self.assertTrue(diff_file.is_file(), plan)
        self.assertTrue(rules_file.is_file(), plan)
        diff_text = diff_file.read_text(encoding="utf-8")
        self.assertIn("uncommitted_change", diff_text)
        self.assertIn("brand_new.py", diff_text)
        self.assertIn("NEW_CONST = 42", diff_text)
        self.assertEqual(rules_file.read_text(encoding="utf-8"), "# MAIN RULES v1\n")

        task_text = (self.root / plan["reviewers"][0]["task"]).read_text(encoding="utf-8")
        self.assertIn(plan["diff_file"], task_text)
        self.assertIn(plan["review_rules_file"], task_text)
        self.assertIn("不需", task_text)

    def test_fix_round_packs_only_since_diff_plus_uncommitted_and_untracked(self):
        self.reviewed()
        (self.root / "app.py").write_text("print('fix_round_edit')\n", encoding="utf-8")
        (self.root / "extra_fix.py").write_text("FIX_VAL = 99\n", encoding="utf-8")
        result = self.run_cli("--spec", self.SPEC, "--write-tasks", "--json")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        plan = json.loads(result.stdout)
        diff_text = (self.root / plan["diff_file"]).read_text(encoding="utf-8")
        self.assertIn("fix_round_edit", diff_text)
        self.assertIn("extra_fix.py", diff_text)
        self.assertIn("FIX_VAL = 99", diff_text)
        self.assertIsNone(plan["review_rules_file"])
        task_text = (self.root / plan["reviewers"][0]["task"]).read_text(encoding="utf-8")
        self.assertIn(plan["diff_file"], task_text)


class TestReviewTemplateFailureClause(unittest.TestCase):
    """templates/REVIEW.md.tmpl item 2 under 什麼算失敗 includes dirty-state-before-validation failures."""

    def test_review_template_includes_dirty_state_clause_on_item_2(self):
        text = (REPO / "templates" / "REVIEW.md.tmpl").read_text(encoding="utf-8")
        section = text.split("## 什麼算失敗", 1)[1].split("## ", 1)[0]
        item2 = next((line for line in section.splitlines() if line.strip().startswith("2.")), "")
        self.assertIn("先寫檔或建資源再驗證輸入致失敗殘留髒狀態，也算", item2)
        self.assertIn("選配設定檔", item2)
        self.assertIn("型別與值域", item2)


if __name__ == "__main__":
    unittest.main()
