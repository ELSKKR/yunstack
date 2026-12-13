"""Tests for README.md hygiene, install instructions, and core compliance boundaries."""
from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from tools.lint_context import lint_files

REPO = Path(__file__).resolve().parent.parent
README_MD = REPO / "README.md"
PUBLIC_DIRS = (
    "skills",
    "tools",
    "hooks",
    "modules",
    "presets",
    "engines",
    "platforms",
    "analyzers",
    "templates",
    "extras",
)
PUBLIC_FILES = ("bootstrap.ps1", "bootstrap.sh", "README.md", "LICENSE")


class TestReadmeConstraints(unittest.TestCase):
    def test_readme_passes_lint_and_install_and_compliance_rules(self):
        self.assertTrue(README_MD.is_file(), "缺少專案根目錄 README.md")
        with tempfile.TemporaryDirectory(prefix="yunstack-readme-") as tmp:
            dst = Path(tmp)
            for folder in PUBLIC_DIRS:
                src = REPO / folder
                if src.is_dir():
                    shutil.copytree(src, dst / folder, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            for name in PUBLIC_FILES:
                src = REPO / name
                if src.is_file():
                    shutil.copy2(src, dst / name)

            report = lint_files([dst / "README.md"], root=dst)
            self.assertEqual(report["fail_count"], 0, report["issues"])
            self.assertEqual(report["warn_count"], 0, report["issues"])

            text = (dst / "README.md").read_text(encoding="utf-8")
            lower = text.lower()
            for required in ("bootstrap.ps1", "bootstrap.sh", "-InstallTools", "--install-tools", "doctor.py"):
                self.assertIn(required, text, f"README.md 缺少必要安裝資訊：{required}")
            for forbidden in ("multi-account", "extras/multi-account", "多帳號", "oauth"):
                self.assertNotIn(forbidden, lower, f"README.md 不可出現合規邊界外項目：{forbidden}")

    def test_readme_has_public_repo_download_and_paste_to_ai_install_without_placeholder(self):
        text = README_MD.read_text(encoding="utf-8")
        self.assertIn("https://github.com/ELSKKR/yunstack", text)
        self.assertIn("git clone https://github.com/ELSKKR/yunstack", text)
        self.assertIn("貼給 AI", text)
        self.assertIn("--setup --apply", text)
        # --plugin-dir only lasts one launch and an AI cannot relaunch itself, so the paste must install the plugin for good.
        paste = text.split("```text", 1)[1].split("```", 1)[0]
        self.assertIn("claude plugin marketplace add", paste)
        self.assertIn("claude plugin install yunstack@yunstack", paste)
        self.assertIn("agy plugin install", paste)
        self.assertNotIn("<yunstack>", text, "README.md 不應依賴未解釋的 <yunstack> 佔位符")

    def test_paste_to_ai_defaults_to_install_tools_while_manual_default_unchanged(self):
        text = README_MD.read_text(encoding="utf-8")
        paste = text.split("```text", 1)[1].split("```", 1)[0]
        self.assertIn("bootstrap.ps1 -Project . -InstallTools", paste)
        self.assertIn("bootstrap.sh --project . --install-tools", paste)

        manual_default = text.split("### 第一層：預設模式", 1)[1].split("### 第二層：全裝模式", 1)[0]
        self.assertIn("bootstrap.ps1\" -Project .", manual_default)
        self.assertIn("bootstrap.sh --project .", manual_default)
        self.assertNotIn("-InstallTools", manual_default)
        self.assertNotIn("--install-tools", manual_default)


if __name__ == "__main__":
    unittest.main()
