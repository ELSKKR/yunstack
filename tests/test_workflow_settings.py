"""the first five settings gaps from the 2026-12-10 scan.

1. runtime.auto_handoff is a real switch (dispatch / handoff read it).
2. git.main_branch replaces the five hard-coded "main"s.
3. review.auto_fix is gone; a config that still has it fails with where it went.
4. review.blackbox.hidden_files / read_allow drive hooks/blackbox_guard.py.
5. git.workflow_docs is the one list of files a feature branch may not carry.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from hooks.blackbox_guard import blocked
from hooks.safety_guard import evaluate
from tests.git_repo import make_repo
from tools.check_spec import check
from tools.ci_render import render
from tools.workflow_config import REPO_ROOT, list_presets, load_preset, load_workflow_config, parse_yaml_text, validate_config

ALL_PRESETS = [*list_presets()["stable"], *(f"beta/{n}" for n in list_presets()["beta"])]
DEFAULT_DOCS = ["AGENTS.md", "CLAUDE.md", "REVIEW.md", "HANDOFF.md", ".yunstack/", ".claude/"]
SPEC = "specs/001-demo"


def _repo(root: Path, base: str = "main") -> Path:
    return make_repo(root, branch=base, files={"app.py": "print(1)\n"}, feature="feat/demo")


def _errors_with(section: str, **values) -> list[str]:
    cfg = load_preset("personal-app")
    cfg[section].update(values)
    return validate_config(cfg)


class TestPresetsAndValidation(unittest.TestCase):
    def test_every_preset_has_the_new_defaults_and_no_auto_fix(self):
        for name in ALL_PRESETS:
            cfg = load_preset(name)
            with self.subTest(preset=name):
                self.assertEqual(cfg["git"]["main_branch"], "main")
                self.assertEqual(cfg["git"]["workflow_docs"], DEFAULT_DOCS)
                self.assertEqual(cfg["review"]["blackbox"],
                                 {"hidden_files": ["proof.md"], "read_allow": ["README*", ".yunstack/workflow.yaml"]})
                self.assertNotIn("auto_fix", cfg["review"])
                self.assertIsInstance(cfg["runtime"]["auto_handoff"], bool)

    def test_main_branch_must_be_a_non_empty_string(self):
        for bad in ("", 3, None):
            self.assertTrue(any("git.main_branch" in e for e in _errors_with("git", main_branch=bad)), bad)

    def test_workflow_docs_must_be_a_list_of_paths(self):
        for bad in ("AGENTS.md", ["AGENTS.md", ""], None):
            self.assertTrue(any("git.workflow_docs" in e for e in _errors_with("git", workflow_docs=bad)), bad)

    def test_auto_handoff_must_be_true_or_false(self):
        self.assertTrue(any("runtime.auto_handoff" in e for e in _errors_with("runtime", auto_handoff="yes")))

    def test_removed_auto_fix_says_it_was_removed(self):
        errors = _errors_with("review", auto_fix=True)
        self.assertTrue(any("review.auto_fix" in e and "已拿掉" in e for e in errors), errors)

    def test_blackbox_lists_are_checked(self):
        bad = {"hidden_files": "proof.md", "read_allow": [""], "typo": []}
        errors = "；".join(_errors_with("review", blackbox=bad))
        for key in ("review.blackbox.hidden_files", "review.blackbox.read_allow", "review.blackbox.typo"):
            self.assertIn(key, errors)



class TestMainBranch(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()

    def tearDown(self):
        self._tmp.cleanup()

    def _config(self, text):
        (self.root / ".yunstack").mkdir(exist_ok=True)
        (self.root / ".yunstack" / "workflow.yaml").write_text("preset: personal-app\n" + text, encoding="utf-8")
        return load_workflow_config(project_root=self.root)

    def test_review_rules_ref_follows_main_branch_unless_written(self):
        for name in ALL_PRESETS:
            self.assertNotIn("review_rules_ref", load_preset(name)["verification"], name)
        self.assertEqual(self._config("")["verification"]["review_rules_ref"], "main")
        cfg = self._config("git:\n  main_branch: trunk\n")
        self.assertEqual(cfg["verification"]["review_rules_ref"], "trunk")
        self.assertEqual(validate_config(cfg), [])
        written = self._config("git:\n  main_branch: trunk\nverification:\n  review_rules_ref: release\n")
        self.assertEqual(written["verification"]["review_rules_ref"], "release")

    def _push(self, command, main_branch="trunk"):
        safety = {"rules": {"push_main": "block", "push_other": "off", "force_push_protected": "block"}}
        return evaluate(command, "bash", self.root, self.root, safety, main_branch=main_branch)[0]

    def test_safety_guard_protects_the_configured_main_and_still_master(self):
        self.assertTrue(self._push("git push origin trunk"))
        self.assertTrue(self._push("git push origin master"))
        self.assertTrue(self._push("git push origin main"))  # protection never shrinks: main stays protected
        self.assertEqual(self._push("git push origin feat/x"), [])
        self.assertIn("trunk", "".join(self._push("git push --all origin")))

    def test_safety_guard_hook_reads_main_branch_from_the_config(self):
        (self.root / ".yunstack").mkdir()
        (self.root / ".yunstack" / "workflow.yaml").write_text(
            "preset: personal-app\ngit:\n  main_branch: trunk\nsafety_hooks:\n  rules:\n    push_main: block\n",
            encoding="utf-8",
        )
        payload = {"tool_name": "Bash", "tool_input": {"command": "git push origin trunk"}, "cwd": str(self.root)}
        done = subprocess.run(
            [sys.executable, str(REPO_ROOT / "hooks" / "safety_guard.py")], input=json.dumps(payload),
            capture_output=True, text=True, encoding="utf-8", env={**os.environ, "CLAUDE_PROJECT_DIR": str(self.root)},
        )
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn("trunk", done.stderr)

    def test_ci_render_uses_the_configured_main(self):
        cfg = load_preset("personal-app")
        cfg["verification"]["checks"] = ["python -m unittest"]
        cfg["cicd"]["tier"] = "deep"
        cfg["git"]["main_branch"] = "trunk"
        files = {name: parse_yaml_text(text) for name, text in render(cfg, yunstack=".").items()}
        self.assertEqual(files["yunstack-fast-gate.yml"]["on"]["pull_request"]["branches"], ["trunk"])
        self.assertEqual(files["yunstack-deep-gate.yml"]["on"]["push"]["branches"], ["trunk"])



class TestWorkflowDocs(unittest.TestCase):
    """check_spec reads git.main_branch and git.workflow_docs."""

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

    def _post(self, **git):
        cfg = load_preset("prototype")
        cfg["git"].update(git)
        return check(self.root / SPEC, config=cfg, project_root=self.root, stage="post")

    def test_the_list_comes_from_the_config(self):
        for rel in ("NOTES.md", "AGENTS.md", "docs/需求決定.md"):
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.root / rel).write_text("x\n", encoding="utf-8")
        default = "\n".join(self._post())
        self.assertIn("AGENTS.md", default)
        self.assertNotIn("需求決定", default)  # yunstack's own doc is not in the generic default
        custom = "\n".join(self._post(workflow_docs=["NOTES.md", "docs/"]))
        self.assertIn("NOTES.md", custom)
        self.assertIn("docs/需求決定.md", custom)
        self.assertNotIn("AGENTS.md", custom)

    def test_base_is_the_configured_main(self):
        problems = self._post(main_branch="trunk")
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("git.main_branch", problems[0])


class TestBlackboxSettings(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        for rel in (f"{SPEC}/spec.md", f"{SPEC}/proof.md", f"{SPEC}/evidence.md", "README.md", "src/README.md",
                    "docs/guide.md", "docs/other.md"):
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.root / rel).write_text("x", encoding="utf-8")
        (self.root / ".yunstack").mkdir()
        (self.root / ".yunstack" / "workflow.yaml").write_text(
            "preset: personal-app\nreview:\n  acceptance: result\n  blackbox:\n    hidden_files:\n      - evidence.md\n"
            "    read_allow:\n      - README*\n      - docs/guide.md\n", encoding="utf-8",
        )
        self.blackbox = load_workflow_config(project_root=self.root)["review"]["blackbox"]

    def tearDown(self):
        self._tmp.cleanup()

    def _read(self, rel):
        payload = {"tool_name": "Read", "tool_input": {"file_path": str(self.root / rel)}, "cwd": str(self.root)}
        return blocked(payload, self.root, SPEC, self.blackbox)

    def test_hidden_files_and_read_allow_come_from_the_config(self):
        for rel in (f"{SPEC}/spec.md", f"{SPEC}/proof.md", "README.md", "docs/guide.md"):
            self.assertIsNone(self._read(rel), rel)
        for rel in (f"{SPEC}/evidence.md", "docs/other.md", ".yunstack/workflow.yaml", "src/README.md"):
            self.assertIsNotNone(self._read(rel), rel)

    def test_hook_message_is_built_from_the_config(self):
        payload = {"tool_name": "Read", "tool_input": {"file_path": str(self.root / SPEC / "evidence.md")},
                   "cwd": str(self.root)}
        done = subprocess.run(
            [sys.executable, str(REPO_ROOT / "hooks" / "blackbox_guard.py"), "--spec", SPEC],
            input=json.dumps(payload), capture_output=True, text=True, encoding="utf-8",
            env={**os.environ, "CLAUDE_PROJECT_DIR": str(self.root)},
        )
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn("evidence.md", done.stderr)
        self.assertIn("docs/guide.md", done.stderr)
        self.assertNotIn("proof.md", done.stderr)


class TestSkillsReadTheSettings(unittest.TestCase):
    def test_skills_name_the_keys_instead_of_hard_coding(self):
        expected = {
            "dispatch": ["runtime.auto_handoff"],
            "handoff": ["runtime.auto_handoff", "git.workflow_docs"],
            "implement": ["git.workflow_docs"],
            "blackbox-test": ["review.blackbox.hidden_files", "review.blackbox.read_allow"],
        }
        for skill, keys in expected.items():
            text = (REPO_ROOT / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")
            for key in keys:
                self.assertIn(key, text, skill)
        self.assertNotIn("需求決定", (REPO_ROOT / "skills" / "implement" / "SKILL.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
