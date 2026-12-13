"""End-to-end smoke test (V2): run every CLI tool as a user would, on a throwaway project.

The project is built in a temp dir outside git, so check_spec's git-tracking check stays out of the way.
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent.parent / "tools"

WORKFLOW_YAML = """preset: personal-app
modules:
  tdd: true
testing:
  quickstart_required: false
retro:
  max_human_items: 5
"""
# 6 columns with 類別 last, so both check_spec (lite, columns) and retro_filter can read it.
DECISIONS = (
    "| # | 問題 | 選擇 | 為什麼 | 在哪個階段發現 | 類別 |\n"
    "|---|---|---|---|---|---|\n"
    "| 1 | q1 | c | r | plan | auto |\n"
    "| 2 | q2 | c | r | plan | assume |\n"
    "| 3 | q3 | c | r | implement | experiment |\n"
)
SPEC_MD = "## 目標\n示範\n\n## 完成條件\n- FR-001：測試通過（使用者定）。\n  指令：`python -m unittest`\n\n## 限制\n"
PROOF_MD = "## FR-001\n- 指令：`python -m unittest`\n- 結束碼：0\n"
SPEC_FILES = {
    "decisions.md": DECISIONS,
    "spec.md": SPEC_MD,
    "tdd-red.md": "## US1\n1 failed\n",
    "proof.md": PROOF_MD,
}


def run_tool(script, *args, cwd):
    return subprocess.run(
        [sys.executable, str(TOOLS / script), *map(str, args)],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


class TestEndToEndSmoke(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.project = Path(self._tmp.name)
        (self.project / ".yunstack").mkdir()
        (self.project / ".yunstack" / "workflow.yaml").write_text(WORKFLOW_YAML, encoding="utf-8")
        (self.project / "AGENTS.md").write_text("# demo\n\n- rule one\n", encoding="utf-8")
        self.spec = self.project / "specs" / "001-demo"
        self.spec.mkdir(parents=True)
        for name, text in SPEC_FILES.items():
            (self.spec / name).write_text(text, encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def assertExit(self, result, code):
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)

    def test_workflow_config_validates_project(self):
        result = run_tool("workflow_config.py", "--validate", ".yunstack/workflow.yaml", cwd=self.project)
        self.assertExit(result, 0)
        self.assertIn("[OK]", result.stdout)

    def test_workflow_config_rejects_broken_config(self):
        (self.project / "bad.yaml").write_text("preset: personal-app\nretro:\n  max_human_items: 0\n", encoding="utf-8")
        result = run_tool("workflow_config.py", "--validate", "bad.yaml", cwd=self.project)
        self.assertExit(result, 1)
        self.assertIn("max_human_items", result.stdout)

    def test_workflow_config_rejects_missing_file(self):
        result = run_tool("workflow_config.py", "--validate", "no_such_file.yaml", cwd=self.project)
        self.assertExit(result, 1)
        self.assertIn("[FAIL]", result.stdout)
        self.assertNotIn("Traceback", result.stderr)

    def test_workflow_config_lists_presets(self):
        result = run_tool("workflow_config.py", "--list", cwd=self.project)
        self.assertExit(result, 0)
        self.assertIn("personal-app", result.stdout)

    def test_workflow_config_lists_enabled_modules_in_order(self):
        (self.project / ".yunstack" / "workflow.yaml").write_text(
            "preset: personal-app\nmodules:\n  tdd: false\n", encoding="utf-8"
        )
        result = run_tool("workflow_config.py", "--modules", cwd=self.project)
        self.assertExit(result, 0)
        self.assertEqual(
            result.stdout.splitlines(),
            [
                "modules/decision-rules.md",
                "modules/proof.md",
                "modules/test-integrity.md",
                "modules/advisor.md",
                "modules/experiment-rules.md",
                "modules/git-pr.md",
                "modules/ci-gate.md",
                "modules/rule-maintenance.md",
            ],
        )

    def test_workflow_config_modules_rejects_bad_switch(self):
        (self.project / ".yunstack" / "workflow.yaml").write_text(
            "preset: personal-app\nmodules:\n  tdd: maybe\n", encoding="utf-8"
        )
        result = run_tool("workflow_config.py", "--modules", cwd=self.project)
        self.assertExit(result, 1)
        self.assertIn("modules.tdd", result.stdout)

    def test_workflow_config_check_complete(self):
        result = run_tool("workflow_config.py", "--check-complete", cwd=self.project)
        self.assertExit(result, 1)
        for piece in ("verification.checks", "constitution.md", "roles.yaml"):
            self.assertIn(piece, result.stdout)

        yun = self.project / ".yunstack"
        (yun / "workflow.yaml").write_text(
            WORKFLOW_YAML + "verification:\n  no_tests_reason: 示範專案\n", encoding="utf-8"
        )
        (yun / "constitution.md").write_text("# 憲法\n", encoding="utf-8")
        roles = "".join(
            f"  {name}:\n    engine: claude\n    model: opus\n    effort: high\n"
            for name in (
                "coordinator", "spec_writer", "implementer", "reviewer_standards", "reviewer_spec",
                "reviewer_bugs", "reviewer_security", "reviewer_verifier", "advisor", "experimenter", "notifier_summary", "retro_scanner", "blackbox_tester",
            )
        )
        (yun / "roles.yaml").write_text("roles:\n" + roles, encoding="utf-8")
        result = run_tool("workflow_config.py", "--check-complete", cwd=self.project)
        self.assertExit(result, 0)
        self.assertIn("[OK]", result.stdout)

    def test_check_spec_passes_complete_spec(self):
        result = run_tool("check_spec.py", self.spec, cwd=self.project)
        self.assertExit(result, 0)
        self.assertIn("[OK]", result.stdout)

    def test_check_spec_fails_incomplete_spec(self):
        (self.spec / "tdd-red.md").unlink()
        result = run_tool("check_spec.py", self.spec, cwd=self.project)
        self.assertExit(result, 1)
        self.assertIn("tdd-red.md", result.stdout)

    def test_check_spec_stage_pre_blocks_a_condition_without_method(self):
        (self.spec / "tdd-red.md").unlink()  # pre does not look at evidence files
        (self.spec / "spec.md").write_text(SPEC_MD.replace("指令：", ""), encoding="utf-8")
        result = run_tool("check_spec.py", self.spec, "--stage", "pre", cwd=self.project)
        self.assertExit(result, 1)
        self.assertIn("測試通過", result.stdout)

        (self.spec / "spec.md").write_text(SPEC_MD, encoding="utf-8")
        result = run_tool("check_spec.py", self.spec, "--stage", "pre", cwd=self.project)
        self.assertExit(result, 0)
        self.assertIn("stage=pre", result.stdout)

    def test_check_spec_collect_writes_proof_then_post_reads_it(self):
        failing = SPEC_MD.replace("python -m unittest", 'python -c "import sys; sys.exit(3)"')
        (self.spec / "spec.md").write_text(failing, encoding="utf-8")
        result = run_tool("check_spec.py", self.spec, "--collect", cwd=self.project)
        self.assertExit(result, 0)
        self.assertIn("結束碼 3", result.stdout)
        result = run_tool("check_spec.py", self.spec, "--stage", "post", cwd=self.project)
        self.assertExit(result, 1)
        self.assertIn("結束碼 3", result.stdout)

    def test_report_writes_html_next_to_the_spec(self):
        result = run_tool("report.py", self.spec, cwd=self.project)
        self.assertExit(result, 0)
        html = (self.spec / "report.html").read_text(encoding="utf-8")
        self.assertIn("總覽未提供", html)
        out = self.project / "out" / "notice.html"
        result = run_tool("report.py", self.spec, "--out", out, cwd=self.project)
        self.assertExit(result, 0)
        self.assertIn(str(out), result.stdout)
        self.assertTrue(out.is_file())

    def test_report_rejects_missing_spec_folder(self):
        result = run_tool("report.py", self.project / "specs" / "999-none", cwd=self.project)
        self.assertExit(result, 1)
        self.assertIn("[FAIL]", result.stdout)
        self.assertNotIn("Traceback", result.stderr)

    def test_check_spec_rejects_unknown_stage(self):
        result = run_tool("check_spec.py", self.spec, "--stage", "later", cwd=self.project)
        self.assertExit(result, 2)
        self.assertIn("--stage", result.stdout)

    def test_retro_filter_reports_exceptions(self):
        result = run_tool("retro_filter.py", "specs", cwd=self.project)
        self.assertExit(result, 0)
        report = json.loads(result.stdout)
        self.assertEqual((report["total"], report["auto_passed"], report["exception_total"]), (3, 1, 2))

    def test_lint_context_passes_small_rules_file(self):
        result = run_tool("lint_context.py", "--root", self.project, "AGENTS.md", cwd=self.project)
        self.assertExit(result, 0)

    def test_doctor_emits_json_report(self):
        # Exit code depends on the machine's installed CLIs, so only the report shape is checked.
        result = run_tool("doctor.py", "--project", self.project, "--level", "1", "--json", cwd=self.project)
        report = json.loads(result.stdout)
        self.assertIn("checks", report)
        self.assertEqual(report["fail_count"] > 0, result.returncode == 1)


if __name__ == "__main__":
    unittest.main()
