"""End-to-end workflow demo script: builds a project from zero and every step passes."""
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

DEMO = Path(__file__).resolve().parent.parent / "tools" / "workflow_demo.py"


def run_demo(*args, cwd, extra_env=None, drop_env=()):
    env = dict(os.environ)
    env["CLAUDE_CONFIG_DIR"] = str(Path(cwd) / "no-such-config")  # the demo must not read the real ~/.claude
    env["ANTIGRAVITY_CONFIG_DIR"] = str(Path(cwd) / "no-such-agy")  # nor the real ~/.gemini/antigravity-cli
    for key in drop_env:
        env.pop(key, None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, str(DEMO), *map(str, args)],
        cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8", timeout=300,
    )


class TestWorkflowDemo(unittest.TestCase):
    def assert_all_pass(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        lines = result.stdout.strip().splitlines()
        steps = [line for line in lines if line.startswith(("[PASS]", "[FAIL]"))]
        self.assertGreaterEqual(len(steps), 10, result.stdout)
        self.assertEqual([s for s in steps if not s.startswith("[PASS]")], [])
        self.assertEqual(lines[-1], f"合計：{len(steps)} 步，PASS {len(steps)}，FAIL 0")

    def test_runs_from_zero_in_a_clean_folder_and_leaves_nothing_behind(self):
        with tempfile.TemporaryDirectory() as cwd:
            self.assert_all_pass(run_demo(cwd=cwd))
            self.assertEqual(os.listdir(cwd), [])

    def test_keep_leaves_the_artifacts_for_a_person_to_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            kept = Path(tmp) / "demo"
            self.assert_all_pass(run_demo("--keep", kept, cwd=tmp))
            project = kept / "project"
            for rel in (
                ".yunstack/workflow.yaml", ".yunstack/roles.yaml", ".yunstack/state.json", "HANDOFF.md",
                "specs/001-hello/spec.md", "specs/001-hello/proof.md", "specs/001-hello/report.html",
            ):
                self.assertTrue((project / rel).is_file(), rel)
            self.assertIn("下一棒第一步", (project / "HANDOFF.md").read_text(encoding="utf-8"))

    def test_keep_refuses_a_folder_that_has_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "old.txt").write_text("x", encoding="utf-8")
            result = run_demo("--keep", tmp, cwd=tmp)
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("不是空的", result.stdout)

    def test_demo_ignores_antigravity_transcripts_in_home_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_home = base / "home"
            kept = base / "kept-demo"
            work_cwd = base / "run"
            work_cwd.mkdir()
            when = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=1)).isoformat()
            # 1) Unrelated transcript ending with a period (triggers relative "." matching bug if unresolved)
            log1 = fake_home / ".gemini" / "antigravity-cli" / "brain" / "conv-home" / ".system_generated" / "logs" / "transcript.jsonl"
            log1.parent.mkdir(parents=True)
            log1.write_text(json.dumps({
                "step_index": 0,
                "type": "PLANNER_RESPONSE",
                "created_at": when,
                "model": "gemini-4-neon-high",
                "content": "Done checking another project.",
                "input_tokens": 9000,
                "cache_read_tokens": 0,
                "output_tokens": 1000,
            }) + "\n", encoding="utf-8")
            # 2) Transcript mentioning the demo's own project path (triggers home-dir leak if demo doesn't isolate agy dir)
            log2 = fake_home / ".gemini" / "antigravity-cli" / "brain" / "conv-demo" / ".system_generated" / "logs" / "transcript.jsonl"
            log2.parent.mkdir(parents=True)
            log2.write_text(json.dumps({
                "step_index": 0,
                "type": "PLANNER_RESPONSE",
                "created_at": when,
                "model": "gemini-4-neon-high",
                "input_tokens": 4000,
                "cache_read_tokens": 0,
                "output_tokens": 500,
                "tool_calls": [{"name": "read_file", "args": {"Path": str(kept / "project" / "hello.py")}}],
            }) + "\n", encoding="utf-8")
            result = run_demo(
                "--keep", kept,
                cwd=work_cwd,
                extra_env={"HOME": str(fake_home), "USERPROFILE": str(fake_home)},
                drop_env=("ANTIGRAVITY_CONFIG_DIR",),
            )
            self.assert_all_pass(result)


if __name__ == "__main__":
    unittest.main()
