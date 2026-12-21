import contextlib
import datetime as dt
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.test_workflow_config import write_typo_workflow
from tools import workflow_config as wc
from tools.cost import main, make_baseline, milestone_usage, parse_baseline, render, usd
from tools.transcripts import project_key, transcript_files

TZ = dt.timezone(dt.timedelta(hours=8))
SINCE = dt.datetime(2026, 12, 1, 10, 0, tzinfo=TZ)


def assistant(uuid, msg_id, model, usage, when="2026-12-01T03:00:00Z"):
    return {"type": "assistant", "uuid": uuid, "timestamp": when,
            "message": {"id": msg_id, "model": model, "usage": usage, "content": []}}


def usage(inp, write, read, out):
    return {"input_tokens": inp, "cache_creation_input_tokens": write,
            "cache_read_input_tokens": read, "output_tokens": out}


def markdown_tables(text):
    """Each markdown table in text as its rows (header, separator, body), outside code fences."""
    tables, current, fenced = [], [], False
    for line in [*text.splitlines(), ""]:
        if line.strip().startswith("```"):
            fenced = not fenced
        row = line.strip()
        if not fenced and row.startswith("|") and row.endswith("|") and len(row) > 1:
            current.append(row)
            continue
        if current:
            tables.append(current)
            current = []
    return tables


def assert_tables_aligned(case, text):
    """Every row of every table has as many cells as its header; returns the tables."""
    tables = markdown_tables(text)
    for table in tables:
        width = table[0].count("|")
        for row in table[1:]:
            case.assertEqual(row.count("|"), width, f"{row}\n不合表頭：{table[0]}")
    return tables


def write_jsonl(path, records, mtime):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    os.utime(path, (mtime, mtime))


def fake_milestone(tmp: Path) -> tuple[Path, Path]:
    """A project with two sessions (the second continues the first) and one sub-agent."""
    project, config = tmp / "proj", tmp / "acc"
    project.mkdir()
    folder = config / "projects" / project_key(project)
    m1 = usage(100, 1000, 5000, 50)
    write_jsonl(folder / "aaa.jsonl", [
        assistant("u0", "m0", "claude-opus-5-5", usage(9, 9, 9, 9), when="2026-12-01T01:00:00Z"),  # before baseline
        assistant("u1", "m1", "claude-opus-5-5", m1),
        assistant("u2", "m1", "claude-opus-5-5", m1),  # same reply, second content block
        assistant("u3", "s1", "<synthetic>", usage(7, 7, 7, 7)),
    ], mtime=1000)
    write_jsonl(folder / "aaa" / "subagents" / "agent-x.jsonl", [
        assistant("u4", "m2", "claude-haiku-5-5", usage(10, 0, 0, 5)),
    ], mtime=1001)
    write_jsonl(folder / "bbb.jsonl", [
        assistant("u2", "m1", "claude-opus-5-5", m1),  # copied from aaa when continued
        assistant("u5", "m3", "claude-sonnet-5-5", usage(200, 0, 0, 100)),
    ], mtime=1002)
    return project, config


class TestBaseline(unittest.TestCase):
    def test_baseline_round_trips_and_keeps_the_note(self):
        text = make_baseline(SINCE, note="5 小時 20%、每週 13%")
        self.assertEqual(text, "2026-12-01T10:00:00+08:00 5 小時 20%、每週 13%")
        self.assertEqual(parse_baseline(text), SINCE)

    def test_free_text_baseline_from_before_cost_py_has_no_time(self):
        self.assertIsNone(parse_baseline("週用量 13%"))


class TestMilestoneUsage(unittest.TestCase):
    def test_sums_tokens_after_baseline_once_per_reply(self):
        with tempfile.TemporaryDirectory() as tmp:
            project, config = fake_milestone(Path(tmp))
            rows = milestone_usage(transcript_files([config], [project]), SINCE)
            self.assertEqual(rows, [
                ("aaa", "主體", "claude-opus-5-5", [100, 1000, 5000, 50]),
                ("aaa", "子代理：agent-x", "claude-haiku-5-5", [10, 0, 0, 5]),
                ("bbb", "主體", "claude-sonnet-5-5", [200, 0, 0, 100]),
            ])


class TestRender(unittest.TestCase):
    ROWS = [
        ("aaa", "主體", "claude-opus-5-5", [100, 1000, 5000, 50]),
        ("bbb", "主體", "claude-sonnet-5-5", [200, 0, 0, 100]),
    ]

    def test_total_first_then_table_and_uncounted_engines(self):
        text = render(self.ROWS, ["antigravity"], "2026-12-01T10:00:00+08:00")
        lines = text.splitlines()
        self.assertIn("合計 6,450 tokens", lines[0])
        self.assertIn("| antigravity | — | — | 未計入（讀不到用量） | | | | | — |", lines)
        self.assertNotIn("估算差距", text)

    def test_estimate_off_by_two_times_or_more_lists_the_gap(self):
        text = render(self.ROWS, [], "x", estimate=2000)
        self.assertIn("估算差距：估 2,000 tokens，實際 6,450 tokens，是估算的 3.2 倍", text)

    def test_estimate_within_two_times_says_so(self):
        text = render(self.ROWS, [], "x", estimate=6000)
        self.assertNotIn("估算差距", text)
        self.assertIn("在 2 倍內", text)


class TestEngineSummary(unittest.TestCase):
    """One row per engine, all its accounts together, with what the tokens would cost at API list prices."""

    def test_accounts_of_one_engine_share_a_row_and_cost_is_estimated(self):
        mtok = 1_000_000
        text = render([
            ("a", "主體", "claude-opus-5-5", [mtok, mtok, mtok, mtok]),  # 4 + 8 (1h write) + 0.2 + 20
            ("a", "子代理：x", "claude-haiku-4-5-20251001", [0, mtok, 0, 0]),  # 1.25 (5m write)
            ("b", "Antigravity", "gemini-4-neon-high", [mtok, 0, mtok, mtok]),  # 3 + 0.15 + 15
            ("c", "Antigravity", "gemini-4-carbon-medium", [0, 0, 0, mtok]),  # 20
        ], [], "x")
        self.assertIn("| Claude | 1 | 5,000,000 | 55.6% | $33.45 |", text)
        self.assertIn("| AGY | 2 | 4,000,000 | 44.4% | $38.15 |", text)
        self.assertIn("約 71.60 美元", text)
        self.assertNotIn("無定價", text)

    def test_helium_is_priced(self):  # aistudio pricing page, 2026-12-21: 1.5 / 0.075 / 7.5
        mtok = 1_000_000
        self.assertAlmostEqual(usd("子代理", "gemini-helium-high", [mtok, 0, mtok, mtok]), 9.075)

    def test_a_model_without_a_known_price_is_named_not_guessed(self):
        text = render([("a", "主體", "claude-opus-5-9", [10, 0, 0, 0]), ("a", "主體", "claude-opus-5", [0, 0, 0, 10**6])], [], "x")
        self.assertIn("約 25.00 美元", text)
        self.assertIn("無定價、沒算進美金：claude-opus-5-9", text)

    def test_no_usage_has_no_percent_crash(self):
        self.assertIn("合計 0 tokens", render([], [], "x"))


class TestCli(unittest.TestCase):
    def run_cli(self, argv):
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as isolated_agy:
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONFIG_DIR": isolated_agy}), contextlib.redirect_stdout(out):
                code = main(argv)
        return code, out.getvalue()

    def test_report_reads_baseline_from_state_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            project, config = fake_milestone(Path(tmp))
            (project / ".yunstack").mkdir()
            (project / ".yunstack" / "state.json").write_text(json.dumps(
                {"milestone": {"name": "v1", "base_commit": "abc", "usage_baseline": make_baseline(SINCE)}}
            ), encoding="utf-8")
            (project / ".yunstack" / "roles.yaml").write_text(wc.load_roles_template("dual-claude-agy"), encoding="utf-8")
            code, text = self.run_cli(["report", "--project", str(project), "--config-dir", str(config)])
            self.assertEqual(code, 0, text)
            self.assertIn("合計 6,465 tokens", text.splitlines()[0])
            self.assertIn("antigravity", text)  # roles.yaml gives it jobs

    def test_state_of_the_wrong_shape_fails_cleanly(self):
        """Review round 2 #1: every reader of state.json reports a wrong type with [FAIL], no Traceback."""
        with tempfile.TemporaryDirectory() as tmp:
            project, config = fake_milestone(Path(tmp))
            (project / ".yunstack").mkdir()
            for text in ("[]", '{"milestone": ["x"]}', '{"milestone": {"usage_baseline": ["x"]}}', "{not json"):
                with self.subTest(text=text):
                    (project / ".yunstack" / "state.json").write_text(text, encoding="utf-8")
                    code, out = self.run_cli(["report", "--project", str(project), "--config-dir", str(config)])
                    self.assertEqual(code, 1, out)
                    self.assertIn("[FAIL]", out)

    def test_free_text_baseline_asks_for_since(self):
        with tempfile.TemporaryDirectory() as tmp:
            project, config = fake_milestone(Path(tmp))
            (project / ".yunstack").mkdir()
            (project / ".yunstack" / "state.json").write_text(json.dumps(
                {"milestone": {"name": "v1", "base_commit": "abc", "usage_baseline": "週用量 13%"}}
            ), encoding="utf-8")
            code, text = self.run_cli(["report", "--project", str(project), "--config-dir", str(config)])
            self.assertEqual(code, 1)
            self.assertIn("--since", text)
            code, text = self.run_cli(["report", "--project", str(project), "--config-dir", str(config),
                                       "--since", "2026-12-01T10:00:00+08:00"])
            self.assertEqual(code, 0, text)


class TestCliConfig(unittest.TestCase):
    def test_typo_in_workflow_fails_before_reading_transcripts(self):
        with tempfile.TemporaryDirectory() as tmp:
            project, config = fake_milestone(Path(tmp))
            write_typo_workflow(project)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = main(["report", "--project", str(project), "--config-dir", str(config),
                             "--agy-dir", str(Path(tmp) / "no-agy"),
                             "--since", "2026-12-01T10:00:00+08:00"])
        self.assertEqual(code, 1, out.getvalue())
        self.assertIn("[FAIL]", out.getvalue())
        self.assertIn("review.acceptance", out.getvalue())


class TestConfigDirs(unittest.TestCase):
    """without --config-dir, every account in accounts.local.yaml is read; the report names the folders."""

    def run_cli(self, argv, env):
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as isolated_agy:
            merged = {"ANTIGRAVITY_CONFIG_DIR": isolated_agy, **env}
            with mock.patch.dict(os.environ, merged), contextlib.redirect_stdout(out):
                code = main(argv)
        return code, out.getvalue()

    def test_accounts_file_adds_every_account_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            project, config = fake_milestone(tmp)
            other = tmp / "acc2"
            write_jsonl(other / "projects" / project_key(project) / "ccc.jsonl", [
                assistant("u9", "m9", "claude-opus-5-5", usage(1, 0, 0, 1)),
            ], mtime=1003)
            (project / ".yunstack").mkdir()
            (project / ".yunstack" / "accounts.local.yaml").write_text(
                "accounts:\n  main:\n    five_hour_threshold: 80\n"
                f"  acc2:\n    config_dir: {other.as_posix()}\n    five_hour_threshold: 80\n",
                encoding="utf-8")
            code, text = self.run_cli(["report", "--project", str(project), "--since", "2026-12-01T10:00:00+08:00"],
                                      {"CLAUDE_CONFIG_DIR": str(config)})
            self.assertEqual(code, 0, text)
            self.assertIn("合計 6,467 tokens", text.splitlines()[0])
            self.assertIn("讀了這些 Claude Code 設定資料夾", text)
            self.assertIn(str(config), text)
            self.assertIn(str(other), text)

    def test_without_accounts_file_still_names_the_folder_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            project, config = fake_milestone(Path(tmp))
            code, text = self.run_cli(["report", "--project", str(project), "--since", "2026-12-01T10:00:00+08:00"],
                                      {"CLAUDE_CONFIG_DIR": str(config)})
            self.assertEqual(code, 0, text)
            self.assertIn("讀了這些 Claude Code 設定資料夾", text)
            self.assertIn(str(config), text)

    def test_unreadable_file_is_listed_as_not_counted(self):
        """ through cost.py: the blocked file is named, the rest is summed."""
        with tempfile.TemporaryDirectory() as tmp:
            project, config = fake_milestone(Path(tmp))
            real = Path.open

            def blocked(self, *args, **kwargs):
                if self.name == "bbb.jsonl":
                    raise PermissionError(13, "Permission denied", str(self))
                return real(self, *args, **kwargs)

            with mock.patch.object(Path, "open", blocked):
                code, text = self.run_cli(["report", "--project", str(project), "--config-dir", str(config),
                                           "--since", "2026-12-01T10:00:00+08:00"], {})
            self.assertEqual(code, 0, text)
            self.assertIn("未計入", text)
            self.assertIn("bbb.jsonl", text)



class TestHelp(unittest.TestCase):
    def test_baseline_help_prints(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as caught:
            main(["baseline", "--help"])
        self.assertEqual(caught.exception.code, 0)
        self.assertIn("--note", out.getvalue())


class TestConfigDirsDefaultAccount(unittest.TestCase):
    """an account without config_dir is ~/.claude even when CLAUDE_CONFIG_DIR points elsewhere."""

    def test_account_without_config_dir_is_the_default_folder(self):
        from tools.cost import config_dirs
        with tempfile.TemporaryDirectory() as tmp:
            root, home = Path(tmp) / "proj", Path(tmp) / "home"
            (root / ".yunstack").mkdir(parents=True)
            (root / ".yunstack" / "accounts.local.yaml").write_text(
                "accounts:\n  main:\n    five_hour_threshold: 80\n  acc2:\n    config_dir: ~/.claude-acc2\n",
                encoding="utf-8")
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(home / ".claude-acc2"), "HOME": str(home),
                                              "USERPROFILE": str(home)}):
                dirs, note = config_dirs(root, [])
        self.assertEqual(note, "")
        self.assertEqual(sorted(d.name for d in dirs), [".claude", ".claude-acc2"])

    def test_broken_accounts_file_still_reads_the_default(self):
        from tools.cost import config_dirs
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".yunstack").mkdir()
            (root / ".yunstack" / "accounts.local.yaml").write_bytes(b"\xff\xfe")
            dirs, note = config_dirs(root, [])
        self.assertTrue(dirs)
        self.assertIn("讀不了", note)


class TestAllUncountedEngines(unittest.TestCase):
    """when all roles use engines whose transcripts cannot be read (e.g. antigravity) and there
 are no Claude transcripts, cost.py report exits 0 and lists those engines as 未計入（讀不到用量）."""

    def run_cli(self, argv):
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as isolated_agy:
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONFIG_DIR": isolated_agy}), contextlib.redirect_stdout(out):
                code = main(argv)
        return code, out.getvalue()

    def test_all_roles_antigravity_without_claude_transcripts_exits_0(self):
        from tests.test_workflow_config import VALID_ROLES, roles_yaml
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "proj"
            empty_cfg = Path(tmp) / "empty-claude"
            (root / ".yunstack").mkdir(parents=True)
            empty_cfg.mkdir()
            (root / ".yunstack" / "workflow.yaml").write_text("preset: personal-app\n", encoding="utf-8")
            all_agy = {name: {"engine": "antigravity", "model": "neon", "effort": "high"} for name in VALID_ROLES}
            (root / ".yunstack" / "roles.yaml").write_text(roles_yaml(all_agy), encoding="utf-8")
            code, out = self.run_cli([
                "report", "--project", str(root), "--config-dir", str(empty_cfg),
                "--since", "2026-12-01T10:00:00+08:00",
            ])
            self.assertEqual(code, 0, out)
            self.assertIn("| antigravity | — | — | 未計入（讀不到用量） | | | | | — |", out)
            self.assertNotIn("[FAIL]", out)

    def test_workflow_only_antigravity_without_roles_yaml_exits_0(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "proj"
            empty_cfg = Path(tmp) / "empty-claude"
            (root / ".yunstack").mkdir(parents=True)
            empty_cfg.mkdir()
            (root / ".yunstack" / "workflow.yaml").write_text(
                "preset: personal-app\nengines:\n  primary: antigravity\n  workers:\n    - antigravity\n",
                encoding="utf-8",
            )
            code, out = self.run_cli([
                "report", "--project", str(root), "--config-dir", str(empty_cfg),
                "--since", "2026-12-01T10:00:00+08:00",
            ])
            self.assertEqual(code, 0, out)
            self.assertIn("antigravity", out)
            self.assertIn("未計入（讀不到用量）", out)

    def test_project_using_claude_still_fails_when_no_transcripts_exist(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "proj"
            empty_cfg = Path(tmp) / "empty-claude"
            (root / ".yunstack").mkdir(parents=True)
            empty_cfg.mkdir()
            (root / ".yunstack" / "workflow.yaml").write_text("preset: personal-app\n", encoding="utf-8")
            code, out = self.run_cli([
                "report", "--project", str(root), "--config-dir", str(empty_cfg),
                "--since", "2026-12-01T10:00:00+08:00",
            ])
            self.assertEqual(code, 1, out)
            self.assertIn("[FAIL]", out)

    def test_project_engines_handles_missing_or_broken_roles_yaml(self):
        from tools.cost import _project_engines

        cfg = {"engines": {"primary": "claude", "workers": []}}
        cases = [
            ("missing", None),
            ("non_utf8", b"\xff\xfe\x00"),
            ("bad_yaml", b"- not-a-mapping\n"),
            ("invalid_schema", b"roles:\n  implementer:\n    engine: antigravity\n    effort: ultra\n"),
        ]
        for label, payload in cases:
            with self.subTest(roles_yaml=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / ".yunstack").mkdir()
                if payload is not None:
                    (root / ".yunstack" / "roles.yaml").write_bytes(payload)
                uncounted, uses_readable = _project_engines(cfg, root)
                self.assertEqual(uncounted, [])
                self.assertTrue(uses_readable)


class TestAntigravityTranscriptCost(unittest.TestCase):
    """cost.py reads fake Antigravity transcripts filtered by project/worktree path and warns when missing."""

    def _write_agy_transcript(self, agy_dir: Path, conv_id: str, records: list[dict], mtime: int = 2000) -> Path:
        path = agy_dir / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
        write_jsonl(path, records, mtime=mtime)
        return path

    def _run_cli(self, argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(argv)
        return code, out.getvalue()

    def test_counts_matching_project_and_worktree_agy_transcripts_and_ignores_unrelated(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            project, config = fake_milestone(base)
            wt = base / "proj-wt"
            wt.mkdir()
            other = base / "proj-other"
            other.mkdir()
            agy_dir = base / "fake-agy"

            # Matching main project (includes one record before SINCE and two after)
            self._write_agy_transcript(agy_dir, "conv-main", [
                {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-01T01:00:00Z",
                 "content": f"Work in {project.resolve().as_posix()}"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-01T01:30:00Z",
                 "model": "gemini-4-neon-high", "input_tokens": 999, "cache_read_tokens": 0, "output_tokens": 99},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "created_at": "2026-12-01T03:05:00Z",
                 "model": "gemini-4-neon-high", "input_tokens": 1000, "cache_read_tokens": 500, "output_tokens": 200},
            ], mtime=2000)

            # Matching worktree via --also
            self._write_agy_transcript(agy_dir, "conv-wt", [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "created_at": "2026-12-01T03:10:00Z",
                 "model": "gemini-4-hydrogen-high", "input_tokens": 300, "cache_read_tokens": 100, "output_tokens": 50,
                 "tool_calls": [{"name": "read_file", "args": {"Path": str(wt / "app.py")}}]},
            ], mtime=2001)

            # Unrelated project with similar prefix ("proj-other" must NOT match "proj")
            self._write_agy_transcript(agy_dir, "conv-other", [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "created_at": "2026-12-01T03:15:00Z",
                 "model": "gemini-4-carbon-high", "input_tokens": 8888, "cache_read_tokens": 0, "output_tokens": 888,
                 "tool_calls": [{"name": "read_file", "args": {"Path": str(other / "secret.py")}}]},
            ], mtime=2002)

            code, out = self._run_cli([
                "report", "--project", str(project), "--also", str(wt),
                "--config-dir", str(config), "--agy-dir", str(agy_dir),
                "--since", "2026-12-01T10:00:00+08:00",
            ])
            self.assertEqual(code, 0, out)
            # Claude: 6,465 + AGY main: 1,700 + AGY wt: 450 = 8,615
            self.assertIn("合計 8,615 tokens", out.splitlines()[0])
            self.assertIn("gemini-4-neon-high", out)
            self.assertIn("gemini-4-hydrogen-high", out)
            self.assertNotIn("gemini-4-carbon-high", out)
            self.assertNotIn("| antigravity | — | — | 未計入", out)

    def test_warns_when_agy_transcripts_missing_and_allows_agy_only_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            project = base / "proj-agy-only"
            (project / ".yunstack").mkdir(parents=True)
            (project / ".yunstack" / "workflow.yaml").write_text(
                "preset: personal-app\nengines:\n  primary: antigravity\n  workers:\n    - antigravity\n",
                encoding="utf-8",
            )
            empty_claude = base / "empty-claude"
            empty_claude.mkdir()
            agy_dir = base / "fake-agy"
            self._write_agy_transcript(agy_dir, "conv-1", [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "created_at": "2026-12-01T03:05:00Z",
                 "model": "gemini-4-neon-high", "input_tokens": 400, "cache_read_tokens": 100, "output_tokens": 50,
                 "tool_calls": [{"name": "read_file", "args": {"Path": str(project / "README.md")}}]},
            ])
            code, out = self._run_cli([
                "report", "--project", str(project),
                "--config-dir", str(empty_claude), "--agy-dir", str(agy_dir),
                "--since", "2026-12-01T10:00:00+08:00",
            ])
            self.assertEqual(code, 0, out)
            self.assertIn("合計 550 tokens", out.splitlines()[0])
            self.assertIn("gemini-4-neon-high", out)

            # Empty agy dir -> warns uncounted
            empty_agy = base / "empty-agy"
            empty_agy.mkdir()
            code2, out2 = self._run_cli([
                "report", "--project", str(project),
                "--config-dir", str(empty_claude), "--agy-dir", str(empty_agy),
                "--since", "2026-12-01T10:00:00+08:00",
            ])
            self.assertEqual(code2, 0, out2)
            self.assertIn("未計入", out2)
            self.assertIn("antigravity", out2)

    def test_default_dot_project_ignores_unrelated_home_agy_and_env_overrides_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            project, config = fake_milestone(base)
            (project / ".yunstack").mkdir()
            (project / ".yunstack" / "roles.yaml").write_text(wc.load_roles_template("dual-claude-agy"), encoding="utf-8")
            other = base / "unrelated-proj"
            other.mkdir()
            fake_home = base / "home"
            home_agy = fake_home / ".gemini" / "antigravity-cli"
            # Transcript in fake home references another project (contains sentence ending with ".")
            self._write_agy_transcript(home_agy, "conv-unrelated", [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "created_at": "2026-12-01T03:15:00Z",
                 "model": "gemini-4-carbon-high", "content": "Finished another task.",
                 "input_tokens": 7000, "cache_read_tokens": 0, "output_tokens": 700,
                 "tool_calls": [{"name": "read_file", "args": {"Path": str(other / "app.py")}}]},
            ])
            old_cwd = Path.cwd()
            try:
                os.chdir(project)
                env_home = {k: v for k, v in os.environ.items() if k != "ANTIGRAVITY_CONFIG_DIR"}
                env_home["HOME"] = str(fake_home)
                env_home["USERPROFILE"] = str(fake_home)
                with mock.patch.dict(os.environ, env_home, clear=True):
                    code, out = self._run_cli([
                        "report", "--config-dir", str(config),
                        "--since", "2026-12-01T10:00:00+08:00",
                    ])
            finally:
                os.chdir(old_cwd)
            self.assertEqual(code, 0, out)
            self.assertIn("合計 6,465 tokens", out.splitlines()[0])
            self.assertNotIn("gemini-4-carbon-high", out)
            self.assertIn("未計入", out)

            # Even when fake home has a transcript matching this project, ANTIGRAVITY_CONFIG_DIR overrides it
            self._write_agy_transcript(home_agy, "conv-matching-home", [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "created_at": "2026-12-01T03:20:00Z",
                 "model": "gemini-4-neon-high", "input_tokens": 5000, "cache_read_tokens": 0, "output_tokens": 500,
                 "tool_calls": [{"name": "read_file", "args": {"Path": str(project / "main.py")}}]},
            ])
            isolated_agy = base / "isolated-empty-agy"
            isolated_agy.mkdir()
            with mock.patch.dict(os.environ, {
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "ANTIGRAVITY_CONFIG_DIR": str(isolated_agy),
            }):
                code2, out2 = self._run_cli([
                    "report", "--project", str(project), "--config-dir", str(config),
                    "--since", "2026-12-01T10:00:00+08:00",
                ])
            self.assertEqual(code2, 0, out2)
            self.assertIn("合計 6,465 tokens", out2.splitlines()[0])
            self.assertNotIn("gemini-4-neon-high", out2)
            self.assertIn("未計入", out2)

    def test_remote_agy_account_counted_when_readable_and_marked_uncounted_with_reason_when_unreadable(self):
        import tools.cost as cost_mod

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            project, config = fake_milestone(base)
            (project / ".yunstack").mkdir(parents=True, exist_ok=True)
            (project / ".yunstack" / "accounts.local.yaml").write_text(
                "antigravity:\n  gem2:\n    on: gem2\n", encoding="utf-8"
            )
            empty_agy = base / "empty-agy"
            empty_agy.mkdir()

            # 1. Remote readable via fake runner -> counted in total & table
            remote_payload = json.dumps([
                {"session": "rem-01", "model": "gemini-4-neon-high", "counts": [100, 0, 400, 50]}
            ])

            def ok_runner(argv, env, stdin_text=None):
                self.assertEqual(argv[:4], ["hc", "exec", "--on", "gem2"])
                return (0, remote_payload, "")

            with mock.patch.object(cost_mod, "_remote_runner", ok_runner):
                code, out = self._run_cli([
                    "report", "--project", str(project),
                    "--config-dir", str(config), "--agy-dir", str(empty_agy),
                    "--since", "2026-12-01T10:00:00+08:00",
                ])
            self.assertEqual(code, 0, out)
            self.assertIn("合計 7,015 tokens", out.splitlines()[0])  # 6465 + 550
            self.assertIn("| rem-01 | Antigravity |", out)  # one engine, no account name

            # 2. Remote unreadable -> explicitly marked 未計入 with reason
            def fail_runner(argv, env, stdin_text=None):
                return (1, "", "machine gem2 offline")

            with mock.patch.object(cost_mod, "_remote_runner", fail_runner):
                code2, out2 = self._run_cli([
                    "report", "--project", str(project),
                    "--config-dir", str(config), "--agy-dir", str(empty_agy),
                    "--since", "2026-12-01T10:00:00+08:00",
                ])
            self.assertEqual(code2, 0, out2)
            self.assertIn("未計入", out2)
            self.assertIn("gem2", out2)
            self.assertIn("machine gem2 offline", out2)

    def test_local_review_worktree_sessions_auto_discovered_without_manual_also(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            project, config = fake_milestone(base)
            review_wt = base / f"{project.name}-sandboxes" / "review-bugs"
            review_wt.mkdir(parents=True)
            agy_dir = base / "agy-home"
            self._write_agy_transcript(agy_dir, "rev-local-01", [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "created_at": "2026-12-01T03:30:00Z",
                 "model": "gemini-4-neon-high", "content": "Review done",
                 "input_tokens": 200, "cache_read_tokens": 300, "output_tokens": 35,
                 "tool_calls": [{"name": "read_file", "args": {"Path": str(review_wt / "app.py")}}]},
            ])
            code, out = self._run_cli([
                "report", "--project", str(project),
                "--config-dir", str(config), "--agy-dir", str(agy_dir),
                "--since", "2026-12-01T10:00:00+08:00",
            ])
            self.assertEqual(code, 0, out)
            self.assertIn("合計 7,000 tokens", out.splitlines()[0])  # 6465 + 535
            self.assertIn("rev-local-01", out)


class TestAutoScanAllClaudeAccounts(unittest.TestCase):
    """Without --config-dir, cost.py scans all ~/.claude and ~/.claude-* folders (even without accounts.local.yaml) and deduplicates."""

    def test_auto_scans_all_home_claude_dirs_deduplicates_and_respects_explicit_config_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_home = base / "home"
            project = base / "proj"
            project.mkdir()
            (project / ".yunstack").mkdir()
            (project / ".yunstack" / "workflow.yaml").write_text("preset: personal-app\n", encoding="utf-8")
            empty_agy = base / "empty-agy"
            empty_agy.mkdir()
            key = project_key(project)

            # Three Claude account config folders under fake home; accounts.local.yaml does NOT exist (.off)
            shared_msg = assistant("u-shared", "m-shared", "claude-opus-5-5", usage(100, 0, 0, 50))
            write_jsonl(fake_home / ".claude" / "projects" / key / "s1.jsonl", [shared_msg], mtime=1000)
            write_jsonl(fake_home / ".claude-acc2" / "projects" / key / "s2.jsonl", [
                shared_msg,  # duplicate record across config dirs must NOT double-count
                assistant("u-acc2", "m-acc2", "claude-opus-5-5", usage(200, 0, 0, 50)),
            ], mtime=1001)
            write_jsonl(fake_home / ".claude-acc3" / "projects" / key / "s3.jsonl", [
                assistant("u-acc3", "m-acc3", "claude-sonnet-5-5", usage(300, 0, 0, 100)),
            ], mtime=1002)

            env = {
                k: v for k, v in os.environ.items() if k != "CLAUDE_CONFIG_DIR"
            }
            env.update({"HOME": str(fake_home), "USERPROFILE": str(fake_home), "ANTIGRAVITY_CONFIG_DIR": str(empty_agy)})

            out = io.StringIO()
            with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(out):
                code = main(["report", "--project", str(project), "--since", "2026-12-01T10:00:00+08:00"])
            text = out.getvalue()
            self.assertEqual(code, 0, text)
            # 150 + 250 + 400 = 800 (shared_msg counted only once!)
            self.assertIn("合計 800 tokens", text.splitlines()[0])
            self.assertIn(".claude-acc2", text)
            self.assertIn(".claude-acc3", text)

            # Explicit --config-dir restricts scan strictly to the specified list
            out_explicit = io.StringIO()
            with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(out_explicit):
                code2 = main([
                    "report", "--project", str(project),
                    "--config-dir", str(fake_home / ".claude"),
                    "--since", "2026-12-01T10:00:00+08:00",
                ])
            text2 = out_explicit.getvalue()
            self.assertEqual(code2, 0, text2)
            self.assertIn("合計 150 tokens", text2.splitlines()[0])
            self.assertNotIn(".claude-acc2", text2)
            self.assertNotIn(".claude-acc3", text2)


class TestQuotaUnits(unittest.TestCase):
    """Each row's share of the subscription quota, in Sonnet 1-hour-write million-token equivalents, from the
 ratios measured in an experiment; a row without a coefficient shows a dash, never 0."""

    NOTE = "依實驗比例推估、未驗證，僅供相對比較"

    @staticmethod
    def row_of(text, start):
        return next(line for line in text.splitlines() if line.startswith(start))

    def test_opus_row_and_engine_shares(self):
        text = render([
            ("a", "主體", "claude-opus-5-5", [0, 100_000, 1_000_000, 10_000]),
            ("a", "子代理：x", "claude-haiku-5-5", [10, 20, 30, 40]),
        ], [], "x")
        header = self.row_of(text, "| 引擎 |")
        self.assertIn("| 額度當量 | 讀／寫／出比重 |", header)
        self.assertTrue(self.row_of(text, "| Claude |").endswith("| 0.24 | 讀 12.5%／寫 62.5%／出 25.0% |"))
        self.assertIn("額度當量", self.row_of(text, "| session |"))
        self.assertTrue(self.row_of(text, "| a | 主體 |").endswith("| 0.24 |"))
        self.assertTrue(self.row_of(text, "| a | 子代理：x |").endswith("| — |"))
        self.assertIn(self.NOTE, text)
        self.assertIn("Sonnet 1 小時寫入百萬 token 當量", text)
        self.assertIn("非快取輸入沒算進去", text)
        self.assertIn("沒有額度係數的模型：claude-haiku-5-5", text)

    def test_sonnet_counts_once_and_a_dated_name_is_still_known(self):
        text = render([("a", "主體", "claude-sonnet-4-5-20250929", [5, 500_000, 0, 125_000])], [], "x")
        self.assertTrue(self.row_of(text, "| a | 主體 |").endswith("| 1.00 |"))
        self.assertTrue(self.row_of(text, "| Claude |").endswith("| 1.00 | 讀 0.0%／寫 50.0%／出 50.0% |"))

    def test_rows_without_a_coefficient_show_a_dash(self):
        text = render([
            ("a", "主體", "claude-haiku-4-5-20251001", [0, 1000, 1000, 1000]),
            ("b", "主體", "claude-fable-5-2", [0, 1000, 1000, 1000]),
            ("c", "主體", "claude-opus-5-5", [1000, 0, 0, 0]),  # non-cached input only
            ("d", "Antigravity", "gemini-4-neon-high", [0, 1000, 1000, 1000]),
            ("e", "Antigravity", "claude-opus-5-5", [0, 1000, 1000, 1000]),  # Claude run by another engine
        ], [], "x")
        for start in ("| a |", "| b |", "| c |", "| d |", "| e |"):
            with self.subTest(row=start):
                self.assertTrue(self.row_of(text, start).endswith("| — |"), self.row_of(text, start))
        for engine in ("| Claude |", "| AGY |"):
            with self.subTest(engine=engine):
                self.assertTrue(self.row_of(text, engine).endswith("| — | — |"), self.row_of(text, engine))
        self.assertNotIn("| 0.00 |", text)

    def test_every_row_of_every_table_has_the_header_width(self):
        """審查第 1 輪：the uncounted rows (both forms) once had 8 cells under a 9-cell header."""
        text = render([
            ("a", "主體", "claude-opus-5-5", [0, 100_000, 1_000_000, 10_000]),
            ("b", "主體", "claude-unknown-model", [1, 2, 3, 4]),  # no price, no coefficient
            ("c", "Antigravity", "gemini-4-neon-high", [0, 1000, 1000, 1000]),
            ("d", "主體", "claude-opus-5-5", [0, 0, 0, 0]),  # empty row
        ], ["codex", "AGY：未計入 遠端 session", ""], "x", estimate=10)
        tables = assert_tables_aligned(self, text)
        self.assertEqual(len(tables), 2, text)
        self.assertTrue(any(row.startswith("| codex |") for table in tables for row in table), text)

    def test_only_uncounted_engines_still_align(self):
        assert_tables_aligned(self, render([], ["codex", "AGY：未計入 x"], "x"))

    def test_no_five_hour_percentages(self):
        text = render([("a", "主體", "claude-opus-5-5", [0, 100_000, 1_000_000, 10_000])], [], "x")
        self.assertNotIn("5 小時", text)
        self.assertNotIn("額度 %", text)


if __name__ == "__main__":
    unittest.main()
