"""CLI checks for project .yunstack/ settings: valid configs load and unknown keys/roles fail."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tools.workflow_config import ROLE_NAMES

REPO = Path(__file__).resolve().parent.parent
TOOL = REPO / "tools" / "workflow_config.py"


def project_config_problems(project: Path) -> list[str]:
    """`--roles`, `--show` and `--validate` run in `project`; each failure with its output.
 `--show` only merges; `--validate` is what fails on a key the program does not know."""
    problems = []
    for flag in ("--roles", "--show", "--validate"):
        result = subprocess.run(
            [sys.executable, str(TOOL), flag],
            cwd=project,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if result.returncode != 0:
            problems.append(f"workflow_config.py {flag} 結束碼 {result.returncode}：{(result.stdout + result.stderr)[-500:]}")
    return problems


def write_valid_project_config(project: Path) -> None:
    cfg_dir = project / ".yunstack"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "workflow.yaml").write_text(
        "preset: personal-app\nreview:\n  depth: lite\n",
        encoding="utf-8",
    )
    roles_lines = ["roles:"]
    for role in ROLE_NAMES:
        roles_lines.append(f"  {role}:")
        roles_lines.append("    engine: claude")
        roles_lines.append("    model: sonnet")
        roles_lines.append("    effort: medium")
    (cfg_dir / "roles.yaml").write_text("\n".join(roles_lines) + "\n", encoding="utf-8")


class TestProjectConfigCli(unittest.TestCase):
    def test_valid_project_settings_load(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            write_valid_project_config(project)
            self.assertEqual(project_config_problems(project), [])
            result = subprocess.run(
                [sys.executable, str(TOOL), "--roles"],
                cwd=project,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("（retro_writer）", result.stdout)

    def test_a_setting_the_program_does_not_know_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            write_valid_project_config(project)
            roles = project / ".yunstack" / "roles.yaml"
            roles.write_text(
                roles.read_text(encoding="utf-8") + "  not_a_role:\n    engine: claude\n",
                encoding="utf-8",
            )
            workflow = project / ".yunstack" / "workflow.yaml"
            text = workflow.read_text(encoding="utf-8").replace("\nreview:\n", "\nreview:\n  not_a_key: 1\n", 1)
            self.assertIn("not_a_key", text)
            workflow.write_text(text, encoding="utf-8")
            problems = "\n".join(project_config_problems(project))
            self.assertIn("--roles", problems)
            self.assertIn("--validate", problems)
            self.assertIn("review.not_a_key", problems)


if __name__ == "__main__":
    unittest.main()
