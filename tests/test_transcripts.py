import datetime as dt
import json
import os
import tempfile
import unittest
import contextlib
import io
from pathlib import Path
from unittest import mock

from tools.transcripts import main, project_key, read_records, transcript_files


def write_jsonl(path: Path, records: list, mtime: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))


class TestProjectKey(unittest.TestCase):
    def test_every_non_alphanumeric_character_becomes_a_dash(self):
        # Claude Code's folder name for C:\Users\alice\Projects\demo_v2.s6
        self.assertEqual(
            project_key(r"C:\Users\alice\Projects\demo_v2.s6", resolve=False),
            "C--Users-alice-Projects-demo-v2-s6",
        )


class TestTranscriptFiles(unittest.TestCase):
    def test_finds_sessions_and_subagents_in_every_config_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            project = tmp / "work" / "demo"
            project.mkdir(parents=True)
            key = project_key(project)
            one, two = tmp / "acc1", tmp / "acc2"
            write_jsonl(one / "projects" / key / "aaa.jsonl", [{"uuid": "1"}], mtime=1000)
            write_jsonl(one / "projects" / key / "aaa" / "subagents" / "agent-x1.jsonl", [{"uuid": "2"}], mtime=1001)
            (one / "projects" / key / "aaa" / "subagents" / "agent-x1.meta.json").write_text(
                json.dumps({"description": "掃出錯的 session"}), encoding="utf-8"
            )
            write_jsonl(two / "projects" / key / "bbb.jsonl", [{"uuid": "3"}], mtime=1002)
            write_jsonl(two / "projects" / "other-project" / "ccc.jsonl", [{"uuid": "4"}])

            found = [(sid, part) for sid, part, _ in transcript_files([one, two], [project])]
            self.assertEqual(found, [("aaa", "主體"), ("aaa", "子代理：掃出錯的 session"), ("bbb", "主體")])

    def test_missing_config_dir_finds_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(transcript_files([Path(tmp) / "nope"], [Path(tmp)]), [])


class TestReadRecords(unittest.TestCase):
    def test_continued_session_copy_is_read_once_and_old_records_are_dropped(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            first, second = tmp / "s1.jsonl", tmp / "s2.jsonl"
            write_jsonl(first, [
                {"uuid": "u1", "timestamp": "2026-12-01T09:00:00Z"},
                {"uuid": "u2", "timestamp": "2026-12-01T11:00:00Z"},
            ])
            # the continued session repeats u2 and adds u3; one broken line is skipped
            second.write_text(
                json.dumps({"uuid": "u2", "timestamp": "2026-12-01T11:00:00Z"}) + "\n{broken\n"
                + json.dumps({"uuid": "u3", "timestamp": "2026-12-01T12:00:00Z"}) + "\n",
                encoding="utf-8",
            )
            files = [("s1", "主體", first), ("s2", "主體", second)]

            everything = [(sid, rec["uuid"]) for sid, _, rec in read_records(files)]
            self.assertEqual(everything, [("s1", "u1"), ("s1", "u2"), ("s2", "u3")])

            since = dt.datetime(2026, 12, 1, 10, 0, tzinfo=dt.timezone.utc)
            later = [rec["uuid"] for _, _, rec in read_records(files, since=since)]
            self.assertEqual(later, ["u2", "u3"])


class TestUnreadable(unittest.TestCase):
    """a folder or file the sandbox blocks is listed as 未計入, never a Traceback."""

    def make(self, tmp: Path):
        project = tmp / "proj"
        project.mkdir()
        config = tmp / "acc"
        folder = config / "projects" / project_key(project)
        write_jsonl(folder / "aaa.jsonl", [{"uuid": "1"}], mtime=1000)
        write_jsonl(folder / "bbb.jsonl", [{"uuid": "2"}], mtime=1001)
        return project, config, folder

    def test_folder_without_permission_is_listed_and_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            project, config, folder = self.make(Path(tmp))
            real = Path.iterdir

            def blocked(self):
                if self == folder:
                    raise PermissionError(13, "Permission denied", str(self))
                return real(self)

            unreadable: list = []
            with mock.patch.object(Path, "iterdir", blocked):
                self.assertEqual(transcript_files([config], [project], unreadable), [])
            self.assertEqual(unreadable, [folder])

    def test_file_without_permission_is_listed_and_the_rest_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            project, config, folder = self.make(Path(tmp))
            real = Path.open

            def blocked(self, *args, **kwargs):
                if self.name == "aaa.jsonl":
                    raise PermissionError(13, "Permission denied", str(self))
                return real(self, *args, **kwargs)

            out = io.StringIO()
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONFIG_DIR": str(Path(tmp) / "empty-agy")}), \
                 mock.patch.object(Path, "open", blocked), contextlib.redirect_stdout(out):
                code = main(["--project", str(project), "--config-dir", str(config)])
            text = out.getvalue()
            self.assertEqual(code, 0, text)
            self.assertNotIn("Traceback", text)
            self.assertIn("未計入", text)
            self.assertIn(str(folder / "aaa.jsonl"), text)
            self.assertIn("| bbb | 主體 | 1 |", text)


class TestAntigravityCli(unittest.TestCase):
    def test_cli_lists_agy_transcripts_and_reads_created_at(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            project = base / "proj"
            project.mkdir()
            empty_claude = base / "empty-claude"
            empty_claude.mkdir()
            agy_dir = base / "fake-agy"
            log_path = agy_dir / "brain" / "conv-1" / ".system_generated" / "logs" / "transcript.jsonl"
            write_jsonl(log_path, [
                {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-01T02:00:00Z",
                 "content": f"Work in {project.resolve().as_posix()}"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-01T03:30:00Z",
                 "model": "gemini-4-neon-high"},
            ], mtime=2000)

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = main([
                    "--project", str(project),
                    "--config-dir", str(empty_claude),
                    "--agy-dir", str(agy_dir),
                ])
            text = out.getvalue()
            self.assertEqual(code, 0, text)
            self.assertIn("| conv-1 | Antigravity | 2 | 2026-12-01T02:00:00Z | 2026-12-01T03:30:00Z |", text)

            out_since = io.StringIO()
            with contextlib.redirect_stdout(out_since):
                code_since = main([
                    "--project", str(project),
                    "--config-dir", str(empty_claude),
                    "--agy-dir", str(agy_dir),
                    "--since", "2026-12-01T03:00:00Z",
                ])
            text_since = out_since.getvalue()
            self.assertEqual(code_since, 0, text_since)
            self.assertIn("| conv-1 | Antigravity | 1 | 2026-12-01T03:30:00Z | 2026-12-01T03:30:00Z |", text_since)


class TestDirectCliExecution(unittest.TestCase):
    def test_transcripts_direct_cli_help_runs_without_pythonpath(self):
        import re
        import subprocess
        import sys

        repo = Path(__file__).resolve().parent.parent
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        res = subprocess.run(
            [sys.executable, str(repo / "tools" / "transcripts.py"), "--help"],
            cwd=repo, capture_output=True, text=True, encoding="utf-8", env=env,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("--project", res.stdout)

        # Also guard every tools/hooks/release CLI script that imports from tools.*
        missing = []
        for folder in ("tools", "hooks", "release"):
            for py in sorted((repo / folder).glob("*.py")):
                text = py.read_text(encoding="utf-8")
                if re.search(r"^\s*(?:from|import)\s+tools\b", text, re.M) and "sys.path" not in text:
                    missing.append(py.relative_to(repo).as_posix())
        self.assertEqual(missing, [], f"CLI scripts importing tools.* without sys.path guard: {missing}")


if __name__ == "__main__":
    unittest.main()
