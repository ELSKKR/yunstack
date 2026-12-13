"""Tests for removed settings: commit_marker and require_baseline_tag are rejected and dropped from presets."""
from __future__ import annotations

import unittest

from tools.ci_render import render
from tools.workflow_config import REPO_ROOT, list_presets, load_preset, validate_config

ALL_PRESETS = [*list_presets()["stable"], *(f"beta/{n}" for n in list_presets()["beta"])]
REMOVED = (("verification", "commit_marker"), ("safety_hooks", "require_baseline_tag"))
GONE_FILES = ("hooks/commit_marker.py", "hooks/git/prepare-commit-msg", "tools/check_verified.py", "tools/baseline_tag.py")


class TestRemoved(unittest.TestCase):
    def test_removed_settings_fail_saying_they_were_removed(self):
        for section, key in REMOVED:
            cfg = load_preset("personal-app")
            cfg[section][key] = True
            errors = validate_config(cfg)
            with self.subTest(key=key):
                self.assertTrue(any(f"{section}.{key}" in e and "已拿掉" in e for e in errors), errors)
                self.assertEqual(len([e for e in errors if key in e]), 1, errors)  # not also "unknown key"

    def test_presets_drop_them(self):
        for name in ALL_PRESETS:
            cfg = load_preset(name)
            for section, key in REMOVED:
                self.assertNotIn(key, cfg[section], name)

    def test_files_are_gone(self):
        for rel in GONE_FILES:
            self.assertFalse((REPO_ROOT / rel).exists(), rel)

    def test_fast_gate_has_no_verified_by_step(self):
        cfg = load_preset("personal-app")
        cfg["verification"]["checks"] = ["python -m unittest"]
        for text in render(cfg, yunstack=".").values():
            self.assertNotIn("check_verified", text)

    def test_start_project_has_no_baseline_tag_step(self):
        text = (REPO_ROOT / "skills" / "start-project" / "SKILL.md").read_text(encoding="utf-8")
        self.assertNotIn("baseline_tag", text)


if __name__ == "__main__":
    unittest.main()
