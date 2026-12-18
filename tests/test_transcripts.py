import datetime as dt
import json
import os
import tempfile
import unittest
import contextlib
import io
from pathlib import Path
from unittest import mock

from tools.transcripts import agy_transcript_files, main, project_key, read_records, transcript_files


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


class TestAgyWorkspace(unittest.TestCase):
    """Antigravity records each conversation's workspace; that decides the project, not a path the text mentions."""

    def test_workspace_decides_and_text_only_counts_without_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            project, other = base / "proj", base / "other"
            project.mkdir()
            other.mkdir()
            agy = base / "agy"
            spaces = {
                "reads-our-skill": [other.as_uri()],
                "ours-relative-task": [project.as_uri()],
                "ours-subfolder": [(project / "my dir").as_uri()],
                "removed-worktree": [(base / "proj-011").as_uri()],
                "removed-other": [(base / "projector").as_uri()],
                "no-workspace": [],
            }
            for number, name in enumerate([*spaces, "not-listed"]):
                text = "請讀 specs/001/task.md" if name == "ours-relative-task" else f"see {project.as_posix()}/skills/x.md"
                write_jsonl(agy / "brain" / name / ".system_generated" / "logs" / "transcript.jsonl",
                            [{"step_index": 0, "type": "USER_INPUT", "content": text}], mtime=1000 + number)
            meta = agy / "cache" / "conversation_metadata.json"
            meta.parent.mkdir(parents=True)
            meta.write_text(json.dumps({"conversations": {
                name: {"summary": {"WorkspaceURIs": uris}} for name, uris in spaces.items()}}), encoding="utf-8")
            expected = ["ours-relative-task", "ours-subfolder", "removed-worktree", "no-workspace", "not-listed"]
            self.assertEqual([sid for sid, _, _ in agy_transcript_files([agy], [project])], expected)

            for broken in ("{not json", "[]", '{"conversations": []}',
                           '{"conversations": {"reads-our-skill": 3, "ours-subfolder": {"summary": {"WorkspaceURIs": [5]}}}}'):
                meta.write_text(broken, encoding="utf-8")  # falls back to the text, never crashes
                self.assertIn("ours-subfolder", [sid for sid, _, _ in agy_transcript_files([agy], [project])], broken)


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


class TestDiscoverClaudeConfigDirs(unittest.TestCase):
    """Auto-discover ~/.claude and all ~/.claude-* directories strictly read-only without reading OAuth tokens."""

    def test_discovers_all_dot_claude_dirs_under_home_and_ignores_files_and_other_dirs(self):
        from tools.transcripts import discover_claude_config_dirs

        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            for name in (".claude", ".claude-acc2", ".claude-acc3", ".config", "notes"):
                (fake_home / name).mkdir(parents=True)
            (fake_home / ".claude-lock").write_text("not a dir", encoding="utf-8")

            env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CONFIG_DIR"}
            with mock.patch.dict(os.environ, env, clear=True):
                found = discover_claude_config_dirs(home=fake_home)
            self.assertEqual([p.name for p in found], [".claude", ".claude-acc2", ".claude-acc3"])

            # CLAUDE_CONFIG_DIR outside home is included once, deduplicated with existing ones
            extra = Path(tmp) / "custom-claude"
            extra.mkdir()
            with mock.patch.dict(os.environ, {**env, "CLAUDE_CONFIG_DIR": str(extra)}, clear=True):
                found_extra = discover_claude_config_dirs(home=fake_home)
            self.assertIn(extra.resolve(), [p.resolve() for p in found_extra])
            self.assertEqual(len(found_extra), 4)

    def test_scan_is_strictly_readonly_and_never_opens_credentials(self):
        from tools.transcripts import discover_claude_config_dirs

        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            project = Path(tmp) / "proj"
            project.mkdir()
            key = project_key(project)
            for name, sid in ((".claude", "s1"), (".claude-acc2", "s2")):
                cfg = fake_home / name
                write_jsonl(cfg / "projects" / key / f"{sid}.jsonl", [{"uuid": f"u-{sid}"}], mtime=1000)
                (cfg / ".credentials.json").write_text('{"oauth_token": "secret"}', encoding="utf-8")

            opened: list[str] = []
            real_open = Path.open

            def spy_open(self, *args, **kwargs):
                opened.append(self.name)
                return real_open(self, *args, **kwargs)

            before_snapshots = {
                p.relative_to(fake_home).as_posix(): p.read_bytes()
                for p in fake_home.rglob("*") if p.is_file()
            }
            env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CONFIG_DIR"}
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(Path, "open", spy_open):
                dirs = discover_claude_config_dirs(home=fake_home)
                files = transcript_files(dirs, [project])
                recs = list(read_records(files))

            self.assertEqual(len(recs), 2)
            self.assertNotIn(".credentials.json", opened)
            after_snapshots = {
                p.relative_to(fake_home).as_posix(): p.read_bytes()
                for p in fake_home.rglob("*") if p.is_file()
            }
            self.assertEqual(before_snapshots, after_snapshots)


class TestSessionTimes(unittest.TestCase):
    """Every listed conversation gets its first and last time, or says why it has none."""

    def test_times_or_the_reason_there_are_none(self):
        from tools.transcripts import parse_time, session_times

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ok, old, untimed, odd, empty = (base / f"{n}.jsonl" for n in ("ok", "old", "untimed", "odd", "empty"))
            write_jsonl(ok, [{"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-14T03:00:00+08:00"},
                             {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-13T20:00:00Z"}], mtime=1)
            write_jsonl(old, [{"step_index": 0, "created_at": "2026-12-01T02:00:00Z"},
                              {"step_index": 1, "created_at": "2026-12-01T05:00:00Z"}], mtime=2)
            write_jsonl(untimed, [{"step_index": 0, "type": "USER_INPUT"}], mtime=3)
            write_jsonl(odd, [{"step_index": 0, "created_at": "yesterday"}], mtime=4)
            empty.write_text("not json\n", encoding="utf-8")
            missing = base / "gone.jsonl"
            files = [("ok", "Antigravity", ok), ("old", "Antigravity", old), ("untimed", "Antigravity", untimed),
                     ("odd", "Antigravity", odd), ("empty", "Antigravity", empty), ("gone", "Antigravity", missing)]
            rows = {r["session"]: r for r in session_times(files, parse_time("2026-12-10T00:00:00Z"), [])}

            self.assertEqual((rows["ok"]["count"], rows["ok"]["first"], rows["ok"]["last"], rows["ok"]["why"]),
                             (2, "2026-12-14T03:00:00+08:00", "2026-12-13T20:00:00Z", ""))  # compared as times, not text
            self.assertEqual((rows["old"]["count"], rows["old"]["first"], rows["old"]["last"]),
                             (0, "2026-12-01T02:00:00Z", "2026-12-01T05:00:00Z"))
            self.assertIn("基準", rows["old"]["why"])
            self.assertIn("created_at", rows["untimed"]["why"])
            self.assertIn("yesterday", rows["odd"]["why"])
            self.assertIn("JSON", rows["empty"]["why"])
            self.assertIn("讀不了", rows["gone"]["why"])
            for name in ("untimed", "odd", "empty", "gone"):
                self.assertEqual((rows[name]["first"], rows[name]["last"]), (None, None), name)

    def test_cli_prints_the_reason_column(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            project = base / "proj"
            project.mkdir()
            (base / "empty-claude").mkdir()
            agy_dir = base / "fake-agy"
            log_path = agy_dir / "brain" / "conv-1" / ".system_generated" / "logs" / "transcript.jsonl"
            write_jsonl(log_path, [{"step_index": 0, "type": "USER_INPUT", "content": f"Work in {project.resolve().as_posix()}"}],
                        mtime=2000)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = main(["--project", str(project), "--config-dir", str(base / "empty-claude"), "--agy-dir", str(agy_dir)])
            self.assertEqual(code, 0, out.getvalue())
            self.assertIn("| conv-1 | Antigravity | 1 | — | — | 讀不到時間", out.getvalue())


class TestDiscoverWorktreesInsideRepo(unittest.TestCase):
    """Worktrees under <repo>/.claude/worktrees/ are found next to the old <repo>-sandboxes/* ones, once each."""

    def test_new_and_old_locations_are_both_found_without_duplicates(self):
        import subprocess
        from tests.git_repo import make_repo
        from tools.transcripts import discover_related_worktrees, expand_projects
        with tempfile.TemporaryDirectory() as tmp:
            repo = make_repo(Path(tmp) / "proj", files={"a.txt": "1\n"})
            inside = repo / ".claude" / "worktrees"
            linked = inside / "001"
            subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", "feat/001-demo", str(linked)],
                           check=True, capture_output=True)
            clone = inside / "review-bugs"  # a standalone clone: git does not list it
            clone.mkdir(parents=True)
            old = Path(tmp) / "proj-sandboxes" / "old-review"
            old.mkdir(parents=True)
            (inside / "note.txt").write_text("not a folder\n", encoding="utf-8")
            found = [p.resolve() for p in discover_related_worktrees(repo)]
            for folder in (linked, clone, old):
                self.assertIn(folder.resolve(), found)
            self.assertEqual(len(found), len(set(str(p).casefold() for p in found)))
            self.assertNotIn((inside / "note.txt").resolve(), found)
            expanded = [str(p.resolve()).casefold() for p in expand_projects(repo)]
            self.assertEqual(expanded.count(str(linked.resolve()).casefold()), 1)

    def test_missing_worktrees_folder_is_fine(self):
        from tests.git_repo import make_repo
        from tools.transcripts import discover_related_worktrees
        with tempfile.TemporaryDirectory() as tmp:
            repo = make_repo(Path(tmp) / "proj", files={"a.txt": "1\n"})
            (repo / ".claude").mkdir()
            (repo / ".claude" / "worktrees").write_text("a file, not a folder\n", encoding="utf-8")
            self.assertEqual(discover_related_worktrees(repo), [])


if __name__ == "__main__":
    unittest.main()
