import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import workflow_config as wc
from tools.context_usage import main, zero_open
from tools.transcripts import project_key

RULE_FILES = (
    "AGENTS.md",
    "skills/retro/SKILL.md", "skills/write-spec/SKILL.md", "skills/setup/SKILL.md", "skills/ship/SKILL.md",
    "modules/proof.md", "modules/tdd.md",
    "platforms/herdr.md", "platforms/subagent.md",
)


def tool(name, **inputs):
    return {"type": "assistant", "uuid": name, "message": {"content": [{"type": "tool_use", "name": name, "input": inputs}]}}


RECORDS = [
    tool("Read", file_path="C:\\Users\\someone\\proj\\modules\\proof.md"),
    tool("Bash", command="sed -n 1,20p platforms/herdr.md"),
    tool("Skill", skill="write-spec"),
    {"type": "user", "uuid": "c", "message": {"content": "<command-name>/retro</command-name>"}},
    # naming a file in plain text is not opening it
    {"type": "assistant", "uuid": "t", "message": {"content": [{"type": "text", "text": "see modules/tdd.md"}]}},
]


def make_rules(root: Path) -> None:
    for rel in RULE_FILES:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("# x\n", encoding="utf-8")


class TestZeroOpen(unittest.TestCase):
    def test_lists_rule_files_no_tool_call_or_command_ever_opened(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_rules(root)
            self.assertEqual(zero_open(root, RECORDS), [
                "modules/tdd.md",
                "platforms/subagent.md",
                "skills/setup/SKILL.md",
                "skills/ship/SKILL.md",
            ])


class TestCli(unittest.TestCase):
    def run_cli(self, argv):
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as isolated_agy:
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONFIG_DIR": isolated_agy}), contextlib.redirect_stdout(out):
                code = main(argv)
        return code, out.getvalue()

    def test_scans_project_transcripts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, config = Path(tmp) / "proj", Path(tmp) / "acc"
            make_rules(root)
            folder = config / "projects" / project_key(root)
            folder.mkdir(parents=True)
            (folder / "s1.jsonl").write_text("\n".join(json.dumps(r) for r in RECORDS) + "\n", encoding="utf-8")
            code, text = self.run_cli(["--project", str(root), "--config-dir", str(config)])
            self.assertEqual(code, 0, text)
            self.assertIn("8 份規則檔，4 份零開啟，掃了 1 份逐字稿", text)
            self.assertIn("- skills/ship/SKILL.md", text)

    def test_no_transcripts_is_an_error_not_an_all_unused_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "proj"
            make_rules(root)
            code, text = self.run_cli(["--project", str(root), "--config-dir", str(Path(tmp) / "acc")])
            self.assertEqual(code, 1)
            self.assertIn("找不到逐字稿", text)


class TestAntigravityContextUsage(unittest.TestCase):
    """context_usage.py reads Antigravity tool_calls filtered by project/worktree and warns on missing engines."""

    def _run_cli(self, argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(argv)
        return code, out.getvalue()

    def test_counts_files_opened_by_antigravity_tool_calls_and_filters_by_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "proj"
            other = base / "proj-other"
            make_rules(root)
            other.mkdir()
            empty_claude = base / "empty-claude"
            empty_claude.mkdir()
            agy_dir = base / "fake-agy"

            # Matching project transcript opens skills/setup/SKILL.md and modules/tdd.md
            t_match = agy_dir / "brain" / "conv-1" / ".system_generated" / "logs" / "transcript.jsonl"
            t_match.parent.mkdir(parents=True)
            t_match.write_text("\n".join(json.dumps(r) for r in [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "created_at": "2026-12-01T03:00:00Z",
                 "tool_calls": [
                     {"name": "read_file", "args": {"Path": f'"{(root / "skills" / "setup" / "SKILL.md").as_posix()}"'}},
                     {"name": "read_file", "args": {"Path": str(root / "modules" / "tdd.md")}},
                 ]},
            ]) + "\n", encoding="utf-8")

            # Unrelated project transcript opens skills/ship/SKILL.md (must NOT be counted for root)
            t_other = agy_dir / "brain" / "conv-2" / ".system_generated" / "logs" / "transcript.jsonl"
            t_other.parent.mkdir(parents=True)
            t_other.write_text("\n".join(json.dumps(r) for r in [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "created_at": "2026-12-01T03:00:00Z",
                 "tool_calls": [
                     {"name": "read_file", "args": {"Path": str(other / "skills" / "ship" / "SKILL.md")}},
                 ]},
            ]) + "\n", encoding="utf-8")

            code, text = self._run_cli([
                "--project", str(root), "--config-dir", str(empty_claude), "--agy-dir", str(agy_dir),
            ])
            self.assertEqual(code, 0, text)
            self.assertNotIn("- skills/setup/SKILL.md", text)
            self.assertNotIn("- modules/tdd.md", text)
            self.assertIn("- skills/ship/SKILL.md", text)

    def test_warns_when_configured_engine_transcripts_are_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "proj"
            config = base / "acc"
            empty_agy = base / "empty-agy"
            empty_agy.mkdir()
            make_rules(root)
            (root / ".yunstack").mkdir()
            (root / ".yunstack" / "workflow.yaml").write_text("preset: personal-app\n", encoding="utf-8")
            (root / ".yunstack" / "roles.yaml").write_text(wc.load_roles_template("dual-claude-agy"), encoding="utf-8")
            folder = config / "projects" / project_key(root)
            folder.mkdir(parents=True)
            (folder / "s1.jsonl").write_text("\n".join(json.dumps(r) for r in RECORDS) + "\n", encoding="utf-8")

            code, text = self._run_cli([
                "--project", str(root), "--config-dir", str(config), "--agy-dir", str(empty_agy),
            ])
            self.assertEqual(code, 0, text)
            self.assertIn("[WARN]", text)
            self.assertIn("antigravity", text)
            self.assertIn("未計入", text)

    def test_default_dot_project_ignores_unrelated_home_agy_and_env_overrides_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "proj"
            other = base / "other-proj"
            make_rules(root)
            other.mkdir()
            (root / ".yunstack").mkdir()
            (root / ".yunstack" / "workflow.yaml").write_text("preset: personal-app\n", encoding="utf-8")
            (root / ".yunstack" / "roles.yaml").write_text(wc.load_roles_template("dual-claude-agy"), encoding="utf-8")
            config = base / "acc"
            folder = config / "projects" / project_key(root)
            folder.mkdir(parents=True)
            (folder / "s1.jsonl").write_text("\n".join(json.dumps(r) for r in RECORDS) + "\n", encoding="utf-8")

            fake_home = base / "home"
            home_log = fake_home / ".gemini" / "antigravity-cli" / "brain" / "conv-other" / ".system_generated" / "logs" / "transcript.jsonl"
            home_log.parent.mkdir(parents=True)
            home_log.write_text(json.dumps({
                "step_index": 0, "type": "PLANNER_RESPONSE", "created_at": "2026-12-01T03:00:00Z",
                "content": "Checked another project.",
                "tool_calls": [{"name": "read_file", "args": {"Path": str(other / "skills" / "ship" / "SKILL.md")}}],
            }) + "\n", encoding="utf-8")

            old_cwd = Path.cwd()
            try:
                os.chdir(root)
                env_home = {k: v for k, v in os.environ.items() if k != "ANTIGRAVITY_CONFIG_DIR"}
                env_home["HOME"] = str(fake_home)
                env_home["USERPROFILE"] = str(fake_home)
                with mock.patch.dict(os.environ, env_home, clear=True):
                    code, text = self._run_cli(["--config-dir", str(config)])
            finally:
                os.chdir(old_cwd)
            self.assertEqual(code, 0, text)
            self.assertIn("- skills/ship/SKILL.md", text)
            self.assertIn("掃了 1 份逐字稿", text)
            self.assertIn("未計入", text)

            # Even with a matching transcript in fake home, ANTIGRAVITY_CONFIG_DIR isolates it
            match_log = fake_home / ".gemini" / "antigravity-cli" / "brain" / "conv-match" / ".system_generated" / "logs" / "transcript.jsonl"
            match_log.parent.mkdir(parents=True)
            match_log.write_text(json.dumps({
                "step_index": 0, "type": "PLANNER_RESPONSE", "created_at": "2026-12-01T03:00:00Z",
                "tool_calls": [{"name": "read_file", "args": {"Path": str(root / "skills" / "ship" / "SKILL.md")}}],
            }) + "\n", encoding="utf-8")
            empty_agy = base / "empty-agy"
            empty_agy.mkdir()
            with mock.patch.dict(os.environ, {
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "ANTIGRAVITY_CONFIG_DIR": str(empty_agy),
            }):
                code2, text2 = self._run_cli(["--project", str(root), "--config-dir", str(config)])
            self.assertEqual(code2, 0, text2)
            self.assertIn("- skills/ship/SKILL.md", text2)
            self.assertIn("掃了 1 份逐字稿", text2)
            self.assertIn("未計入", text2)

    def test_since_window_excludes_older_milestone_reads_and_defaults_to_state_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "proj"
            (root / "skills" / "ship").mkdir(parents=True)
            (root / "skills" / "implement").mkdir(parents=True)
            (root / "skills" / "ship" / "SKILL.md").write_text("# ship\n", encoding="utf-8")
            (root / "skills" / "implement" / "SKILL.md").write_text("# implement\n", encoding="utf-8")
            (root / ".yunstack").mkdir()
            (root / ".yunstack" / "state.json").write_text(
                json.dumps({
                    "milestone": {"name": "cur", "base_commit": "abc", "usage_baseline": "2026-12-10T00:00:00+08:00"},
                    "mode": {"name": "default", "wake_at": None},
                    "specs": [], "assumptions": [], "sessions": [], "questions": [], "decisions": [], "next_step": "ok",
                }),
                encoding="utf-8",
            )
            config = base / "claude"
            folder = config / "projects" / project_key(root)
            folder.mkdir(parents=True)
            # Old milestone session read skills/ship/SKILL.md
            (folder / "old-session.jsonl").write_text(
                json.dumps({
                    "uuid": "u-old", "timestamp": "2026-11-01T10:00:00+08:00",
                    "message": {"content": [{"type": "tool_use", "name": "Read", "input": {"file_path": str(root / "skills" / "ship" / "SKILL.md")}}]},
                }) + "\n",
                encoding="utf-8",
            )
            # Current round session read skills/implement/SKILL.md
            (folder / "cur-session.jsonl").write_text(
                json.dumps({
                    "uuid": "u-cur", "timestamp": "2026-12-14T10:00:00+08:00",
                    "message": {"content": [{"type": "tool_use", "name": "Read", "input": {"file_path": str(root / "skills" / "implement" / "SKILL.md")}}]},
                }) + "\n",
                encoding="utf-8",
            )
            empty_agy = base / "empty-agy"
            empty_agy.mkdir()
            code, out = self._run_cli([
                "--project", str(root), "--config-dir", str(config), "--agy-dir", str(empty_agy),
            ])
            self.assertEqual(code, 0, out)
            self.assertIn("- skills/ship/SKILL.md", out)
            self.assertNotIn("- skills/implement/SKILL.md", out)
            self.assertIn("掃了 1 份", out)  # only the 1 in-window transcript, not the 0-record old file

    def test_auto_scans_all_home_claude_dirs_and_warns_on_invalid_state_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_home = base / "home"
            root = base / "proj"
            for rel in ("skills/ship/SKILL.md", "skills/implement/SKILL.md", "skills/retro/SKILL.md"):
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text("# doc\n", encoding="utf-8")
            (root / ".yunstack").mkdir()
            (root / ".yunstack" / "state.json").write_text(json.dumps({
                "milestone": {"name": "cur", "base_commit": "abc", "usage_baseline": "手寫無時間基準"},
                "mode": {"name": "default", "wake_at": None},
                "specs": [], "assumptions": [], "sessions": [], "questions": [], "decisions": [], "next_step": "ok",
            }, ensure_ascii=False), encoding="utf-8")

            key = project_key(root)
            for folder_name, sid, rel in (
                (".claude", "s1", "skills/ship/SKILL.md"),
                (".claude-acc2", "s2", "skills/implement/SKILL.md"),
            ):
                p = fake_home / folder_name / "projects" / key / f"{sid}.jsonl"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(json.dumps({
                    "uuid": f"u-{sid}", "timestamp": "2026-12-14T10:00:00+08:00",
                    "message": {"content": [{"type": "tool_use", "name": "Read", "input": {"file_path": str(root / rel)}}]},
                }) + "\n", encoding="utf-8")

            empty_agy = base / "empty-agy"
            empty_agy.mkdir()
            env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CONFIG_DIR"}
            env.update({"HOME": str(fake_home), "USERPROFILE": str(fake_home), "ANTIGRAVITY_CONFIG_DIR": str(empty_agy)})

            out = io.StringIO()
            with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(out):
                code = main(["--project", str(root), "--agy-dir", str(empty_agy)])
            text = out.getvalue()
            self.assertEqual(code, 0, text)
            self.assertIn("[WARN]", text)
            self.assertIn("usage_baseline", text)
            self.assertNotIn("- skills/ship/SKILL.md", text)
            self.assertNotIn("- skills/implement/SKILL.md", text)
            self.assertIn("- skills/retro/SKILL.md", text)

            # Explicit --config-dir scans only the requested directory
            out2 = io.StringIO()
            with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(out2):
                code2 = main([
                    "--project", str(root), "--config-dir", str(fake_home / ".claude"),
                    "--agy-dir", str(empty_agy), "--since", "2026-12-10T00:00:00+08:00",
                ])
            text2 = out2.getvalue()
            self.assertEqual(code2, 0, text2)
            self.assertNotIn("- skills/ship/SKILL.md", text2)
            self.assertIn("- skills/implement/SKILL.md", text2)


if __name__ == "__main__":
    unittest.main()
