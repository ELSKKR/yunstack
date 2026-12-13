"""tools/review_plan.py without a spec: level from review.depth, counts from review.levels, models from roles.yaml.

Split from test_review_plan.py so the two files run side by side under tools/parallel_unittest.py (perf_budget);
the fix-round tests stay there, where specs/002-review-gate/spec.md's commands run them.
"""
import json
import subprocess
import sys
import unittest

from tests.test_review_plan import REPO, TWO_BUGS, VALID_ROLES, ReviewPlanCase, _git, tearDownModule  # noqa: F401 (cleans the templates)


class TestByRisk(ReviewPlanCase):
    def test_plain_change_goes_lite(self):
        (self.root / "app.py").write_text("print(2)\n", encoding="utf-8")
        plan = self.plan()
        self.assertEqual(plan["level"], "lite")
        self.assertEqual(plan["sensitive"], [])
        self.assertEqual(self.roles_sent(plan), [("reviewer_bugs", 1), ("reviewer_spec", 1)])

    def test_sensitive_file_goes_deep_committed_or_untracked(self):
        workflows = self.root / ".github" / "workflows"
        workflows.mkdir(parents=True)
        (workflows / "ci.yml").write_text("on: push\n", encoding="utf-8")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "ci")
        (self.root / "install.sh").write_text("echo hi\n", encoding="utf-8")  # untracked new file
        plan = self.plan()
        self.assertEqual(plan["level"], "deep")
        self.assertEqual(plan["sensitive"], [".github/workflows/ci.yml", "install.sh"])
        self.assertEqual(self.roles_sent(plan), [
            ("reviewer_standards", 1), ("reviewer_standards", 2), ("reviewer_bugs", 1), ("reviewer_bugs", 2),
            ("reviewer_verifier", 1), ("reviewer_security", 1), ("reviewer_spec", 1),
        ])

    def test_bootstrap_in_a_subfolder_is_not_sensitive(self):
        (self.root / "docs").mkdir()
        (self.root / "docs" / "bootstrap.md").write_text("x\n", encoding="utf-8")
        self.assertEqual(self.plan()["sensitive"], [])

    def test_high_risk_flag_goes_deep(self):
        plan = self.plan(high_risk=True)
        self.assertEqual(plan["level"], "deep")
        self.assertEqual(plan["sensitive"], [])

    def test_fixed_depth_ignores_risk_but_still_reports_sensitive(self):
        self.write_workflow("  depth: standard\n")
        (self.root / "bootstrap.ps1").write_text("x\n", encoding="utf-8")
        plan = self.plan(high_risk=True)
        self.assertEqual(plan["level"], "standard")
        self.assertEqual(plan["sensitive"], ["bootstrap.ps1"])
        self.assertEqual(len(plan["reviewers"]), 5)


class TestModelsAndSwitches(ReviewPlanCase):
    def test_more_dispatches_than_models_reuse_the_last(self):
        roles = dict(VALID_ROLES)
        roles["reviewer_bugs"] = TWO_BUGS
        self.write_roles(roles)
        self.write_workflow("  depth: deep\n  levels:\n    deep:\n      reviewer_bugs: 3\n")
        bugs = [r for r in self.plan()["reviewers"] if r["role"] == "reviewer_bugs"]
        self.assertEqual([(r["index"], r["model"]) for r in bugs], [(1, "opus"), (2, "gemini-pro"), (3, "gemini-pro")])
        self.assertEqual(bugs[1]["engine"], "antigravity")
        self.assertEqual(bugs[1]["effort"], "medium")

    def test_fewer_dispatches_than_models_take_them_in_order(self):
        roles = dict(VALID_ROLES)
        roles["reviewer_bugs"] = TWO_BUGS
        self.write_roles(roles)
        bugs = [r for r in self.plan()["reviewers"] if r["role"] == "reviewer_bugs"]
        self.assertEqual([r["model"] for r in bugs], ["opus"])

    def test_zero_count_sends_none(self):
        self.write_workflow("  depth: standard\n  levels:\n    standard:\n      reviewer_security: 0\n")
        self.assertNotIn("reviewer_security", [r["role"] for r in self.plan()["reviewers"]])

    def test_old_diff_only_is_converted_to_no_spec_reviewer(self):
        self.write_workflow("  ai_pr_review: diff-only\n")
        self.assertEqual(self.roles_sent(self.plan()), [("reviewer_bugs", 1)])


class TestDeepOverLines(ReviewPlanCase):
    """by-risk goes deep past review.deep_over_lines changed lines; generated files do not count."""

    def test_off_by_default(self):
        (self.root / "app.py").write_text("x\n" * 500, encoding="utf-8")
        self.assertEqual(self.plan()["level"], "lite")

    # workflow.yaml gains 2 lines (review: + deep_over_lines) and app.py 1 deleted + 3 added: 6 in all
    def test_over_the_limit_goes_deep(self):
        self.write_workflow("  deep_over_lines: 5\n")
        (self.root / "app.py").write_text("a\nb\nc\n", encoding="utf-8")
        plan = self.plan()
        self.assertEqual(plan["level"], "deep")
        self.assertIn("review.deep_over_lines", plan["reason"])

    def test_at_the_limit_stays_lite(self):
        self.write_workflow("  deep_over_lines: 6\n")
        (self.root / "app.py").write_text("a\nb\nc\n", encoding="utf-8")
        self.assertEqual(self.plan()["level"], "lite")

    def test_generated_lines_do_not_count(self):
        self.write_workflow("  deep_over_lines: 3\n")
        (self.root / "package-lock.json").write_text("x\n" * 500, encoding="utf-8")
        self.assertEqual(self.plan()["level"], "lite")


class TestCli(ReviewPlanCase):
    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, str(REPO / "tools" / "review_plan.py"), *args],
            cwd=self.root, capture_output=True, text=True, encoding="utf-8",
        )

    def test_text_output_lists_level_reviewers_and_sensitive(self):
        (self.root / "install.ps1").write_text("x\n", encoding="utf-8")
        result = self.run_cli("main")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("等級：deep", result.stdout)
        self.assertIn("reviewer_standards #2", result.stdout)
        self.assertIn("claude / opus / high", result.stdout)
        self.assertIn("sensitive: install.ps1", result.stdout)

    def test_json_output(self):
        result = self.run_cli("main", "--high-risk", "--json")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["level"], "deep")
        self.assertEqual(data["sensitive"], [])
        self.assertEqual(data["reviewers"][0], {"role": "reviewer_standards", "index": 1,
                                                "engine": "antigravity", "model": "gemini-pro", "effort": "medium"})

    def test_unknown_base_fails_without_traceback(self):
        result = self.run_cli("nosuch-branch")
        self.assertEqual(result.returncode, 1)
        self.assertIn("nosuch-branch", result.stdout)
        self.assertNotIn("Traceback", result.stderr)

    def test_bad_roles_file_fails(self):
        (self.root / ".yunstack" / "roles.yaml").write_text("roles:\n  coordinator: opus\n", encoding="utf-8")
        result = self.run_cli("main")
        self.assertEqual(result.returncode, 1)
        self.assertIn("roles.yaml", result.stdout)


if __name__ == "__main__":
    unittest.main()
