import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.test_workflow_config import VALID_ROLES, roles_yaml, write_typo_workflow
from tests.git_repo import make_repo
from tools.platform_ctl import (
    main,
    main_repo,
    PlatformError,
    engine_argv,
    execute,
    load_engine,
    plan_archive,
    plan_broadcast,
    plan_exec,
    plan_read,
    plan_rotate,
    plan_send,
    plan_spawn,
    plan_wait_any,
    takeover_confirmed,
    validate_engine,
)

REPO = Path(__file__).resolve().parent.parent
CLAUDE = load_engine("claude")
AGY = load_engine("antigravity")
IMPL = {"engine": "claude", "model": "opus", "effort": "medium"}
GEMINI = {"engine": "antigravity", "model": "gemini-4-carbon-high", "effort": "high"}


def runs(steps):
    return [argv for kind, argv in steps if kind == "run"]


def notes(steps):
    return "\n".join(text for kind, text in steps if kind == "note")


def spawn(platform="herdr", role=IMPL, engine=CLAUDE, **kw):
    kw.setdefault("task", "specs/001-login/task.md")
    kw.setdefault("worktree", "../wt-001")
    return plan_spawn(platform, "implementer", role, engine, **kw)


class TestEngines(unittest.TestCase):
    def test_shipped_engine_files_are_valid(self):
        for path in sorted((REPO / "engines").glob("*.yaml")):
            from tools.workflow_config import parse_yaml_text
            data = parse_yaml_text(path.read_text(encoding="utf-8"))
            self.assertEqual(validate_engine(data, path.stem), [], path.name)

    def test_engine_argv_uses_model_effort_and_prompt_flags(self):
        self.assertEqual(engine_argv(CLAUDE, "opus", "high", "go"), ["claude", "--model", "opus", "--effort", "high", "go"])
        self.assertEqual(
            engine_argv(AGY, "gemini-4-carbon-high", "high", "go"),
            ["agy", "--model", "gemini-4-carbon-high", "--effort", "high", "-i", "go"],
        )

    def test_agy_short_model_name_carries_the_effort(self):
        self.assertEqual(engine_argv(AGY, "carbon", "high", "go"), ["agy", "--model", "gemini-4-carbon-high", "-i", "go"])

    def test_engines_list_their_models_and_efforts(self):
        self.assertEqual(sorted(CLAUDE["models"]), ["fable", "haiku", "opus", "sonnet"])
        self.assertEqual(sorted(AGY["models"]), ["carbon", "hydrogen", "neon"])
        self.assertNotIn("xhigh", AGY["models"]["carbon"])  # agy models has no gemini-4-carbon-xhigh

    def test_models_must_map_names_to_effort_lists(self):
        bad = {**AGY, "models": {"carbon": "high"}}
        self.assertTrue(any("models" in e for e in validate_engine(bad, "antigravity")))

    def test_validate_engine_reports_bad_fields(self):
        errors = validate_engine({"name": "x", "command": [], "hooks": "maybe"}, "claude")
        for field in ("name", "command", "model_flag", "hooks", "context_usage"):
            self.assertTrue(any(field in e for e in errors), f"missing {field} in {errors}")


class TestHerdrSpawn(unittest.TestCase):
    def test_spawn_runs_in_background_outliving_parent_with_role_model(self):
        (argv,) = runs(spawn())
        self.assertEqual(argv[:4], ["hc", "run", "--bg", "--outlive-parent"])
        self.assertIn("--cwd", argv)
        self.assertEqual(argv[argv.index("--cwd") + 1], "../wt-001")
        engine_part = argv[argv.index("--") + 1:]
        self.assertEqual(engine_part[:5], ["claude", "--model", "opus", "--effort", "medium"])
        self.assertIn("specs/001-login/task.md", engine_part[-1])

    def test_default_name_is_role_and_spec_folder_valid_for_hc(self):
        (argv,) = runs(spawn(task="specs/007-登入頁/task.md"))
        name = argv[argv.index("--name") + 1]
        self.assertRegex(name, r"^[a-z0-9_-]{1,32}$")
        self.assertTrue(name.startswith("implementer-007"))

    def test_prompt_says_report_on_screen_not_by_built_in_messaging(self):
        """A child on another account cannot reach the main session by Claude's built-in messaging (issue 7)."""
        prompt = runs(spawn())[0][-1]
        self.assertIn("印在畫面最後", prompt)
        self.assertIn("hc", prompt)
        self.assertIn("不要用 Claude 內建傳訊", prompt)
        self.assertNotIn("內建傳訊", notes(spawn(platform="subagent")))

    def test_antigravity_role_uses_agy(self):
        (argv,) = runs(spawn(role=GEMINI, engine=AGY))
        self.assertIn("agy", argv)
        self.assertIn("gemini-4-carbon-high", argv)

    def test_needed_capability_the_engine_lacks_is_refused(self):
        with self.assertRaises(PlatformError) as ctx:
            spawn(role=GEMINI, engine=AGY, needs=["hooks"])
        self.assertIn("未驗證", str(ctx.exception))
        with self.assertRaises(PlatformError):
            spawn(needs=["teleport"])
        self.assertEqual(len(runs(spawn(needs=["hooks", "context_usage"]))), 1)

    def test_display_goes_to_named_machine_or_warns(self):
        (argv,) = runs(spawn(needs=["display"], on="desk"))
        self.assertEqual(argv[argv.index("--on") + 1], "desk")
        self.assertIn("畫面", notes(spawn(needs=["display"])))


class TestAgyTrust(unittest.TestCase):
    """agy asks to trust every new folder, --dangerously-skip-permissions included; pre-trust it on spawn."""

    def _engine(self, trust_file):
        return {**AGY, "trust_file": str(trust_file)}

    def _run(self, steps, dry_run=False):
        out = io.StringIO()
        code = execute(steps, runner=lambda argv, env: (0, "", ""), dry_run=dry_run, out=out)
        return code, out.getvalue()

    def test_shipped_engines_name_the_trust_file_only_for_agy(self):
        self.assertIn("antigravity-cli", AGY["trust_file"])
        self.assertNotIn("trust_file", CLAUDE)

    def test_spawn_trusts_the_worktree_before_running_agy(self):
        with tempfile.TemporaryDirectory() as tmp:
            steps = spawn(role=GEMINI, engine=self._engine(Path(tmp) / "settings.json"))
            self.assertEqual([kind for kind, _ in steps], ["trust", "run", "note"])
            self.assertEqual(steps[0][1][1], str(Path("../wt-001").resolve()))
            self.assertIn("[WARN]", steps[2][1])
        self.assertNotIn("trust", [kind for kind, _ in spawn()])

    def test_remote_machine_is_not_touched_only_noted(self):
        steps = spawn(role=GEMINI, engine=AGY, on="desk")
        self.assertNotIn("trust", [kind for kind, _ in steps])
        self.assertIn("信任", notes(steps))

    def test_adds_folder_once_and_keeps_other_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Path(tmp) / "settings.json"
            settings.write_text(json.dumps({"model": "x", "trustedWorkspaces": ["C:\\old"]}), encoding="utf-8")
            folder = Path(tmp) / "wt"
            code, out = self._run(spawn(role=GEMINI, engine=self._engine(settings), worktree=str(folder)))
            self.assertEqual(code, 0, out)
            data = json.loads(settings.read_text(encoding="utf-8"))
            self.assertEqual(data["model"], "x")
            self.assertEqual(data["trustedWorkspaces"], ["C:\\old", str(folder.resolve())])
            self._run(spawn(role=GEMINI, engine=self._engine(settings), worktree=str(folder).upper()))
            self.assertEqual(len(json.loads(settings.read_text(encoding="utf-8"))["trustedWorkspaces"]), 2)

    def test_missing_settings_file_is_not_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Path(tmp) / "settings.json"
            code, out = self._run(spawn(role=GEMINI, engine=self._engine(settings)))
            self.assertEqual(code, 0)
            self.assertFalse(settings.exists())
            self.assertIn("手動按同意", out)

    def test_broken_settings_are_left_alone_and_spawn_goes_on(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Path(tmp) / "settings.json"
            for broken in ("{not json", '{"trustedWorkspaces": "C:\\\\x"}', "[]"):
                settings.write_text(broken, encoding="utf-8")
                ran = []
                out = io.StringIO()
                code = execute(spawn(role=GEMINI, engine=self._engine(settings)),
                               runner=lambda argv, env: ran.append(argv) or (0, "", ""), out=out)
                self.assertEqual((code, len(ran)), (0, 1), out.getvalue())
                self.assertEqual(settings.read_text(encoding="utf-8"), broken)
                self.assertIn("[WARN]", out.getvalue())

    def test_dry_run_does_not_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Path(tmp) / "settings.json"
            settings.write_text('{"trustedWorkspaces": []}', encoding="utf-8")
            code, out = self._run(spawn(role=GEMINI, engine=self._engine(settings)), dry_run=True)
            self.assertEqual(json.loads(settings.read_text(encoding="utf-8"))["trustedWorkspaces"], [])
            self.assertIn("信任清單", out)


class TestHerdrPitfalls(unittest.TestCase):
    def test_wait_any_refuses_foreground(self):
        with self.assertRaises(PlatformError) as ctx:
            plan_wait_any("herdr", background=False)
        self.assertIn("背景", str(ctx.exception))
        self.assertEqual(runs(plan_wait_any("herdr", background=True)), [["hc", "wait", "--children", "any"]])

    def test_short_exec_uses_hc_exec_long_one_uses_run_bg(self):
        (short,) = runs(plan_exec(["python", "-m", "unittest"], timeout=600))
        self.assertEqual(short[:4], ["hc", "exec", "--timeout", "600"])
        (long,) = runs(plan_exec(["python", "-m", "unittest"], timeout=601))
        self.assertEqual(long[:4], ["hc", "run", "--bg", "--outlive-parent"])
        self.assertNotIn("exec", long)

    def test_arg_rewritten_by_git_bash_is_caught(self):
        with self.assertRaises(PlatformError) as ctx:
            plan_exec(["cmd", "C:/", "echo", "hi"], timeout=30)
        self.assertIn("MSYS_NO_PATHCONV=1", str(ctx.exception))

    def test_runner_gets_msys_no_pathconv(self):
        seen = []

        def runner(argv, env):
            seen.append(env.get("MSYS_NO_PATHCONV"))
            return 0, "", ""

        code = execute(plan_send("herdr", "t7", "hi"), runner=runner, dry_run=False, out=io.StringIO())
        self.assertEqual((code, seen), (0, ["1"]))

    def test_archive_stops_and_keeps(self):
        argvs = runs(plan_archive("herdr", "t7"))
        self.assertIn(["hc", "kill", "t7"], argvs)
        self.assertFalse(any("rm" in argv for argv in argvs))

    def test_rotate_starts_new_coordinator_outliving_old(self):
        coordinator = {"engine": "claude", "model": "fable", "effort": "high"}
        (argv,) = runs(plan_rotate("herdr", coordinator, CLAUDE, "HANDOFF.md"))
        self.assertEqual(argv[:4], ["hc", "run", "--bg", "--outlive-parent"])
        self.assertIn("fable", argv)
        self.assertIn("HANDOFF.md", argv[-1])
        self.assertIn("已接管", argv[-1])

    def test_takeover_confirmed(self):
        self.assertTrue(takeover_confirmed("...巡檢完畢\n已接管\n"))
        self.assertFalse(takeover_confirmed("正在讀 HANDOFF.md"))

    def test_takeover_confirmed_after_reply_bullet(self):
        """Claude Code puts a reply bullet before the line."""
        for bullet in ("● 已接管", "  ⏺ 已接管", "●已接管"):
            with self.subTest(bullet=bullet):
                self.assertTrue(takeover_confirmed("巡檢完畢\n" + bullet + "\n"))
        self.assertFalse(takeover_confirmed("● 請回覆「已接管」"))


class TestHerdrMessaging(unittest.TestCase):
    def test_read_send_broadcast(self):
        self.assertEqual(runs(plan_read("herdr", "t7", lines=50)), [["hc", "read", "t7", "--lines", "50"]])
        self.assertEqual(runs(plan_send("herdr", "t7", "繼續")), [["hc", "send", "t7", "繼續"]])
        self.assertEqual(
            runs(plan_broadcast("herdr", ["t7", "t8"], "切到 sleep")),
            [["hc", "send", "t7", "切到 sleep"], ["hc", "send", "t8", "切到 sleep"]],
        )


class TestSubagent(unittest.TestCase):
    def test_every_action_only_prints_instructions(self):
        steps = (
            spawn("subagent") + plan_wait_any("subagent", background=False) + plan_read("subagent", "x")
            + plan_send("subagent", "x", "hi") + plan_broadcast("subagent", ["x"], "sleep")
            + plan_archive("subagent", "x") + plan_rotate("subagent", IMPL, CLAUDE, "HANDOFF.md")
        )
        self.assertEqual(runs(steps), [])
        self.assertEqual(len([s for s in steps if s[0] == "note"]), 7)

    def test_spawn_note_names_agent_tool_model_and_task(self):
        text = notes(spawn("subagent"))
        for piece in ("Agent", "opus", "medium", "specs/001-login/task.md", "../wt-001"):
            self.assertIn(piece, text)

    def test_subagent_cannot_run_non_claude_engine(self):
        with self.assertRaises(PlatformError):
            spawn("subagent", role=GEMINI, engine=AGY)


class TestAutocompact(unittest.TestCase):
    """ (2026-12-10): a Claude worker never hands off; it compacts itself at runtime.autocompact_tokens."""

    def test_claude_gets_autocompact_before_the_prompt(self):
        argv = runs(spawn(autocompact_tokens=400000))[0]
        i = argv.index("--autocompact")
        self.assertEqual(argv[i + 1], "400000")
        self.assertIn("任務單", argv[-1])  # the prompt stays the last argument

    def test_engine_without_the_flag_gets_nothing(self):
        argv = runs(spawn(role=GEMINI, engine=AGY, autocompact_tokens=400000))[0]
        self.assertNotIn("--autocompact", argv)

    def test_no_tokens_means_no_flag(self):
        self.assertNotIn("--autocompact", runs(spawn())[0])


def _git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout


class TestSpawnRegisters(unittest.TestCase):
    """a herdr spawn records name, account, role and start time in .yunstack/state.json."""

    def setUp(self):
        from tests.test_state_ctl import VALID
        self._tmp = tempfile.TemporaryDirectory()
        self.root = make_repo(self._tmp.name, feature="feat/002-export")
        (self.root / ".yunstack").mkdir()
        (self.root / ".yunstack" / "workflow.yaml").write_text("preset: personal-app\n", encoding="utf-8")
        (self.root / ".yunstack" / "roles.yaml").write_text(roles_yaml(VALID_ROLES), encoding="utf-8")
        self.state = self.root / ".yunstack" / "state.json"
        self.state.write_text(json.dumps(VALID, ensure_ascii=False), encoding="utf-8")
        (self.root / ".tmp").mkdir()
        (self.root / ".tmp" / "task.md").write_text("做事\n", encoding="utf-8")
        self.ran = []

    def tearDown(self):
        self._tmp.cleanup()

    def spawn(self, *extra, code=0):
        out = io.StringIO()
        runner = lambda argv, env: self.ran.append(argv) or (code, "", "")
        from contextlib import redirect_stdout
        with redirect_stdout(out):
            result = main(["--project", str(self.root), "--platform", "herdr", "spawn", "--role", "implementer",
                           "--task", ".tmp/task.md", "--worktree", str(self.root), *extra], runner=runner)
        return result, out.getvalue()

    def sessions(self):
        return json.loads(self.state.read_text(encoding="utf-8"))["sessions"]

    def test_spawn_adds_the_session_and_keeps_the_rest(self):
        code, out = self.spawn("--name", "impl-002")
        self.assertEqual(code, 0, out)
        added = self.sessions()[-1]
        self.assertEqual((added["address"], added["role"], added["account"]), ("impl-002", "implementer", "預設"))
        self.assertEqual((added["spec"], added["branch"]), ("002-export", "feat/002-export"))
        import datetime as dt
        started = dt.datetime.fromisoformat(added["started_at"])
        self.assertLess(abs((dt.datetime.now(dt.timezone.utc) - started).total_seconds()), 300)
        self.assertEqual(self.sessions()[0]["address"], "implementer-001-login")
        from tools.state_ctl import validate_state
        self.assertEqual(validate_state(json.loads(self.state.read_text(encoding="utf-8"))), [])
        self.assertIn("state.json", out)

    def test_spawning_the_same_name_again_replaces_its_entry(self):
        self.spawn("--name", "impl-002")
        self.spawn("--name", "impl-002")
        self.assertEqual([s["address"] for s in self.sessions()].count("impl-002"), 1)

    def test_spec_flag_and_session_without_a_spec(self):
        self.spawn("--name", "impl-003", "--spec", "003-report")
        self.assertEqual(self.sessions()[-1]["spec"], "003-report")
        _git(self.root, "checkout", "-q", "-b", "chore/retro")
        self.spawn("--name", "scanner")
        self.assertIsNone(self.sessions()[-1]["spec"])
        from tools.state_ctl import validate_state
        self.assertEqual(validate_state(json.loads(self.state.read_text(encoding="utf-8"))), [])

    def test_timeline_events_name_the_branchs_spec_and_the_first_spawn_starts_it(self):
        from tools.state_ctl import read_timeline_events
        self.spawn("--name", "impl-002")  # no --spec: the branch feat/002-export names it
        self.spawn("--name", "impl-002b")
        events = [(e["event"], e.get("spec"), e.get("detail")) for e in read_timeline_events(self.root)]
        self.assertEqual(events, [("spec_start", "002-export", "impl-002"), ("implement_start", "002-export", "impl-002"),
                                  ("implement_start", "002-export", "impl-002b")])

    def test_failed_spawn_and_dry_run_register_nothing(self):
        self.spawn("--name", "impl-002", code=1)
        self.assertEqual(len(self.sessions()), 1)
        out = io.StringIO()
        from contextlib import redirect_stdout
        with redirect_stdout(out):
            main(["--project", str(self.root), "--platform", "herdr", "--dry-run", "spawn", "--role", "implementer",
                  "--task", "t.md", "--worktree", str(self.root)])
        self.assertEqual(len(self.sessions()), 1)

    def test_missing_or_broken_state_does_not_stop_the_spawn(self):
        for content in (None, "{not json"):
            with self.subTest(content=content):
                if content is None:
                    self.state.unlink(missing_ok=True)
                else:
                    self.state.write_text(content, encoding="utf-8")
                self.ran.clear()
                code, out = self.spawn("--name", "impl-002")
                self.assertEqual((code, len(self.ran)), (0, 1), out)
                self.assertIn("沒登記", out)
                if content is not None:
                    self.assertEqual(self.state.read_text(encoding="utf-8"), content)

    def assert_not_registered(self, *extra):
        """The spawn ran and is reported as done (exit 0); state.json is untouched; no temp file is left."""
        before = self.state.read_bytes()
        self.ran.clear()
        code, out = self.spawn("--name", "impl-002", *extra)
        self.assertEqual((code, len(self.ran)), (0, 1), out)
        self.assertIn("沒登記", out)
        self.assertNotIn("Traceback", out)
        self.assertEqual(self.state.read_bytes(), before)
        self.assertEqual(list(self.state.parent.glob("*.yunstack-tmp")), [])

    def test_state_with_bad_entries_does_not_crash_after_the_spawn(self):
        """Review round 1 #3: a null session or a spec id that is not text used to raise after the spawn."""
        from tests.test_state_ctl import VALID
        for name, change in (("null session", lambda d: d["sessions"].append(None)),
                             ("number spec id", lambda d: d["specs"].insert(0, {"id": 5, "status": "todo", "depends_on": []})),
                             ("sessions not a list", lambda d: d.update(sessions={"a": 1})),
                             # review round 2 #1: unhashable references raised TypeError after the spawn
                             ("list spec id", lambda d: d["specs"].insert(0, {"id": ["001"], "status": "todo", "depends_on": []})),
                             ("list in depends_on", lambda d: d["specs"][1].update(depends_on=[[]])),
                             ("list made_in", lambda d: d["assumptions"][0].update(made_in=[])),
                             ("list session spec", lambda d: d["sessions"][0].update(spec=["001-login"]))):
            with self.subTest(name):
                data = json.loads(json.dumps(VALID))
                change(data)
                self.state.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                self.assert_not_registered()

    def test_spec_flag_must_name_a_spec_in_state(self):
        """Review round 2 #3 (REVIEW.md Standards 6): a wrong --spec fails before the session starts."""
        before = self.state.read_bytes()
        for value in ("specs/001-login", "999-none", "", "001-LOGIN"):
            with self.subTest(value=value):
                self.ran.clear()
                code, out = self.spawn("--name", "impl-002", "--spec", value)
                self.assertNotEqual(code, 0, out)
                self.assertEqual(self.ran, [], out)
                self.assertIn("[FAIL]", out)
                self.assertIn("001-login", out)  # names the specs it knows
                self.assertEqual(self.state.read_bytes(), before)

    def test_spec_flag_without_a_readable_state_still_spawns(self):
        """decisions.md: with no state.json to check against, --spec cannot be checked; the spawn goes on unregistered
 as says. An empty --spec is never a spec, so it fails either way."""
        for content in (None, "{not json", "[]"):
            with self.subTest(content=content):
                if content is None:
                    self.state.unlink(missing_ok=True)
                else:
                    self.state.write_text(content, encoding="utf-8")
                self.ran.clear()
                code, out = self.spawn("--name", "impl-002", "--spec", "003-report")
                self.assertEqual((code, len(self.ran)), (0, 1), out)
                self.assertIn("沒登記", out)
                self.ran.clear()
                code, out = self.spawn("--name", "impl-002", "--spec", " ")
                self.assertNotEqual(code, 0, out)
                self.assertEqual(self.ran, [], out)
                self.assertIn("[FAIL]", out)

    def test_read_only_state_is_not_reported_as_a_failed_spawn(self):
        import stat
        os.chmod(self.state, stat.S_IREAD)
        try:
            self.assert_not_registered()
        finally:
            os.chmod(self.state, stat.S_IREAD | stat.S_IWRITE)  # before tearDown removes the folder

    def test_stale_read_only_temp_file_is_not_reported_as_a_failed_spawn(self):
        """Review round 2 #5: removing the leftover temp file can fail too; the spawn is still reported as done."""
        import stat
        temp = self.state.with_name(self.state.name + ".yunstack-tmp")
        temp.write_text("stale", encoding="utf-8")
        os.chmod(temp, stat.S_IREAD)
        folder = self.state.parent
        if os.name != "nt":  # POSIX deletes a read-only file; only a read-only folder keeps it (CI fix)
            os.chmod(folder, stat.S_IREAD | stat.S_IEXEC)
        before = self.state.read_bytes()
        try:
            code, out = self.spawn("--name", "impl-002")
        finally:
            os.chmod(folder, stat.S_IRWXU)
            os.chmod(temp, stat.S_IREAD | stat.S_IWRITE)
        self.assertEqual((code, len(self.ran)), (0, 1), out)
        self.assertIn("沒登記", out)
        self.assertIn(temp.name, out)  # says which leftover to delete by hand
        self.assertEqual(self.state.read_bytes(), before)


class TestTrustMainRepo(unittest.TestCase):
    """an agy spawned in a git worktree also gets the main repo on its trusted list,
 so it reads the main repo's .git (the diff) without a permission prompt."""

    def test_plan_trusts_worktree_then_main_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = {**AGY, "trust_file": str(Path(tmp) / "settings.json")}
            steps = spawn(role=GEMINI, engine=engine, main_repo=str(Path(tmp) / "repo"))
            trusted = [payload[1] for kind, payload in steps if kind == "trust"]
            self.assertEqual(trusted, [str(Path("../wt-001").resolve()), str((Path(tmp) / "repo").resolve())])
            plain = spawn(role=GEMINI, engine=engine, main_repo=None)
            self.assertEqual(len([k for k, _ in plain if k == "trust"]), 1)

    def test_main_repo_of_a_linked_worktree_and_of_a_plain_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = make_repo(Path(tmp) / "repo")
            wt = Path(tmp) / "repo-003"
            _git(repo, "worktree", "add", "-q", "-b", "feat/x", str(wt))
            self.assertEqual(Path(main_repo(str(wt))).resolve(), repo.resolve())
            self.assertIsNone(main_repo(str(repo)))
            self.assertIsNone(main_repo(tmp))  # not a repository

    def test_main_repo_without_git_is_none(self):
        from unittest import mock
        with mock.patch("tools.git_cmd.subprocess.run", side_effect=FileNotFoundError("git")):
            self.assertIsNone(main_repo("."))

    def test_writes_only_the_fake_settings_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Path(tmp) / "settings.json"
            settings.write_text(json.dumps({"trustedWorkspaces": []}), encoding="utf-8")
            engine = {**AGY, "trust_file": str(settings)}
            out = io.StringIO()
            execute(spawn(role=GEMINI, engine=engine, worktree=str(Path(tmp) / "wt"), main_repo=str(Path(tmp) / "repo")),
                    runner=lambda argv, env: (0, "", ""), out=out)
            self.assertEqual(json.loads(settings.read_text(encoding="utf-8"))["trustedWorkspaces"],
                             [str((Path(tmp) / "wt").resolve()), str((Path(tmp) / "repo").resolve())])


class TestCli(unittest.TestCase):
    def test_herdr_dry_run_spawn_passes_autocompact_from_the_preset(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".yunstack").mkdir()
            (root / ".yunstack" / "workflow.yaml").write_text("preset: personal-app\n", encoding="utf-8")
            (root / ".yunstack" / "roles.yaml").write_text(roles_yaml(VALID_ROLES), encoding="utf-8")
            (root / "task.md").write_text("做事\n", encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(REPO / "tools" / "platform_ctl.py"), "--project", tmp, "--dry-run",
                 "spawn", "--role", "implementer", "--task", "task.md", "--worktree", tmp],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("--autocompact 400000", result.stdout)

    def test_herdr_dry_run_spawn_prints_command_with_outlive_parent_and_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".yunstack").mkdir()
            (root / ".yunstack" / "workflow.yaml").write_text("preset: personal-app\n", encoding="utf-8")
            (root / ".yunstack" / "roles.yaml").write_text(roles_yaml(VALID_ROLES), encoding="utf-8")
            (root / "task.md").write_text("做事\n", encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(REPO / "tools" / "platform_ctl.py"), "--project", tmp, "--dry-run",
                 "spawn", "--role", "reviewer_standards", "--task", "task.md", "--worktree", tmp],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("--outlive-parent", result.stdout)
            self.assertIn("gemini-pro", result.stdout)  # VALID_ROLES reviewer_standards model

    def test_role_list_spawns_the_model_at_index_first_by_default(self):
        """a role may list several models; --index picks one (past the end: the last)."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".yunstack").mkdir()
            (root / ".yunstack" / "workflow.yaml").write_text("preset: personal-app\n", encoding="utf-8")
            roles = dict(VALID_ROLES)
            roles["reviewer_bugs"] = [{"engine": "claude", "model": "opus", "effort": "high"},
                                      {"engine": "claude", "model": "sonnet", "effort": "medium"}]
            (root / ".yunstack" / "roles.yaml").write_text(roles_yaml(roles), encoding="utf-8")
            (root / "task.md").write_text("做事\n", encoding="utf-8")

            def dry(*extra):
                return subprocess.run(
                    [sys.executable, str(REPO / "tools" / "platform_ctl.py"), "--project", tmp, "--dry-run",
                     "spawn", "--role", "reviewer_bugs", "--task", "task.md", "--worktree", tmp, *extra],
                    capture_output=True, text=True, encoding="utf-8",
                )
            first, third = dry(), dry("--index", "3")
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            self.assertIn("--model opus", first.stdout)
            self.assertIn("--model sonnet", third.stdout)
            self.assertNotEqual(dry("--index", "0").returncode, 0)

    def test_broadcast_reads_addresses_from_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".yunstack").mkdir()
            from tests.test_state_ctl import VALID
            (root / ".yunstack" / "state.json").write_text(json.dumps(VALID, ensure_ascii=False), encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(REPO / "tools" / "platform_ctl.py"), "--project", tmp, "--platform", "herdr",
                 "--dry-run", "broadcast", "切到 sleep"],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("hc send implementer-001-login", result.stdout)


class TestBroadcastState(unittest.TestCase):
    """Review round 2 #1: broadcast reads the sessions from state.json; a broken file fails with [FAIL], no Traceback."""

    def test_broken_state_fails_cleanly(self):
        from tests.test_state_ctl import VALID
        bad_states = ["{not json", "[]", json.dumps({**VALID, "sessions": [None]}),
                      json.dumps({**VALID, "sessions": [{**VALID["sessions"][0], "address": ["x"]}]})]
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".yunstack").mkdir()
            state = Path(tmp) / ".yunstack" / "state.json"
            for text in bad_states:
                with self.subTest(text=text[:40]):
                    state.write_text(text, encoding="utf-8")
                    out = io.StringIO()
                    from contextlib import redirect_stdout
                    with redirect_stdout(out):
                        code = main(["--project", tmp, "--platform", "herdr", "--dry-run", "broadcast", "hi"])
                    self.assertEqual(code, 2, out.getvalue())
                    self.assertIn("[FAIL]", out.getvalue())
                    self.assertIn("state.json", out.getvalue())


class TestTaskFile(unittest.TestCase):
    """a task file that is missing or empty opens no session."""

    def spawn(self, root, task):
        ran = []
        out = io.StringIO()
        from contextlib import redirect_stdout
        with redirect_stdout(out):
            code = main(["--project", str(root), "--platform", "herdr", "spawn", "--role", "implementer",
                         "--task", task, "--worktree", str(root)], runner=lambda argv, env: ran.append(argv) or (0, "", ""))
        return code, out.getvalue(), ran

    def test_missing_or_empty_task_file_starts_nothing_and_names_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".yunstack").mkdir()
            (root / ".yunstack" / "workflow.yaml").write_text("preset: personal-app\n", encoding="utf-8")
            (root / ".yunstack" / "roles.yaml").write_text(roles_yaml(VALID_ROLES), encoding="utf-8")
            (root / "empty.md").write_text(" \n", encoding="utf-8")
            for task, word in (("nope/task.md", "不存在"), ("empty.md", "空的")):
                with self.subTest(task=task):
                    code, out, ran = self.spawn(root, task)
                    self.assertNotEqual(code, 0, out)
                    self.assertIn(task, out)
                    self.assertIn(word, out)
                    self.assertEqual(ran, [])
            (root / "task.md").write_text("做事\n", encoding="utf-8")
            code, out, ran = self.spawn(root, "task.md")
            self.assertEqual(code, 0, out)
            self.assertTrue(ran)


class TestCliFailures(unittest.TestCase):
    def run_cli(self, tmp, *args):
        return subprocess.run(
            [sys.executable, str(REPO / "tools" / "platform_ctl.py"), "--project", tmp, "--dry-run", *args],
            capture_output=True, text=True, encoding="utf-8",
        )

    def test_typo_platform_fails_instead_of_using_herdr(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_typo_workflow(Path(tmp), "preset: personal-app\nruntime:\n  platform: subagnet\n")
            result = self.run_cli(tmp, "send", "x", "hi")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("[FAIL]", result.stdout)
        self.assertIn("runtime.platform", result.stdout)
        self.assertNotIn("hc send", result.stdout)

    def test_unknown_role_fails_with_the_roles_it_knows(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".yunstack").mkdir()
            (Path(tmp) / ".yunstack" / "roles.yaml").write_text(roles_yaml(VALID_ROLES), encoding="utf-8")
            result = self.run_cli(tmp, "spawn", "--role", "designer", "--task", "a/b.md", "--worktree", "w")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("[FAIL]", result.stdout)
        self.assertIn("designer", result.stdout)
        self.assertIn("reviewer_standards", result.stdout)
        self.assertNotIn("Traceback", result.stderr)


class TestWorktreeState(unittest.TestCase):
    """platform_ctl spawn and broadcast in a linked git worktree use main repo's state.json."""

    def test_spawn_and_broadcast_in_worktree_use_main_state_json(self):
        from contextlib import redirect_stdout
        from tests.test_state_ctl import VALID
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            main_dir = make_repo(root / "main", files={
                ".yunstack/workflow.yaml": "preset: personal-app\n",
                ".yunstack/roles.yaml": roles_yaml(VALID_ROLES),
            })
            state_file = main_dir / ".yunstack" / "state.json"
            state_data = {**VALID, "specs": [{"id": "005-wt", "status": "active", "depends_on": []}],
                          "assumptions": [], "sessions": []}
            state_file.write_text(json.dumps(state_data, ensure_ascii=False), encoding="utf-8")
            wt = root / "wt-005"
            subprocess.run(["git", "-C", str(main_dir), "worktree", "add", "-q", "-b", "feat/005-wt", str(wt)], check=True)
            (wt / "task.md").write_text("實作任務\n", encoding="utf-8")

            ran = []
            out = io.StringIO()
            with redirect_stdout(out):
                code = main(["--project", str(wt), "--platform", "herdr", "spawn", "--role", "implementer",
                             "--task", "task.md", "--worktree", str(wt), "--name", "impl-005"],
                            runner=lambda argv, env: ran.append(argv) or (0, "", ""))
            self.assertEqual(code, 0, out.getvalue())
            self.assertFalse((wt / ".yunstack" / "state.json").exists())
            saved = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual([s["address"] for s in saved["sessions"]], ["impl-005"])

            b_out = io.StringIO()
            with redirect_stdout(b_out):
                code = main(["--project", str(wt), "--platform", "herdr", "--dry-run", "broadcast", "切模式"])
            self.assertEqual(code, 0, b_out.getvalue())
            self.assertIn("hc send impl-005", b_out.getvalue())


class TestAgyAllRoles(unittest.TestCase):
    """agy coordinator rotate/takeover, linked worktree host-commit workflow, and non-hook warnings."""

    def test_rotate_uses_project_cwd_and_trusts_project_when_auto_trust_on(self):
        from contextlib import redirect_stdout
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "proj"
            (root / ".yunstack").mkdir(parents=True)
            (root / ".yunstack" / "workflow.yaml").write_text("preset: personal-app\n", encoding="utf-8")
            agy_roles = {**VALID_ROLES, "coordinator": {"engine": "antigravity", "model": "neon", "effort": "high"}}
            (root / ".yunstack" / "roles.yaml").write_text(roles_yaml(agy_roles), encoding="utf-8")
            settings = Path(tmp) / "agy-settings.json"
            settings.write_text(json.dumps({"trustedWorkspaces": []}), encoding="utf-8")

            steps = plan_rotate("herdr", agy_roles["coordinator"], {**AGY, "trust_file": str(settings)},
                                "HANDOFF.md", cwd=str(root), auto_trust=True)
            self.assertEqual([k for k, _ in steps if k == "trust"], ["trust"])
            trusted = [p[1] for k, p in steps if k == "trust"]
            self.assertEqual(trusted, [str(root.resolve())])
            (argv,) = runs(steps)
            self.assertIn("--cwd", argv)
            self.assertEqual(Path(argv[argv.index("--cwd") + 1]).resolve(), root.resolve())
            self.assertIn("agy", argv)

            # auto_trust=False skips trust step and notes manual confirmation
            steps_no_trust = plan_rotate("herdr", agy_roles["coordinator"], {**AGY, "trust_file": str(settings)},
                                         "HANDOFF.md", cwd=str(root), auto_trust=False)
            self.assertEqual([k for k, _ in steps_no_trust if k == "trust"], [])
            self.assertIn("手動按同意", notes(steps_no_trust))

            # CLI rotate passes project cwd
            out = io.StringIO()
            with redirect_stdout(out):
                code = main(["--project", str(root), "--platform", "herdr", "--dry-run", "rotate"])
            self.assertEqual(code, 0, out.getvalue())
            self.assertIn("--cwd", out.getvalue())
            self.assertIn(str(root.resolve()), out.getvalue())

    def test_takeover_accepts_engine_ui_symbols_and_rejects_prompt_lines(self):
        from contextlib import redirect_stdout
        for line in ("✦ 已接管", "▸ 已接管", "│ 已接管 │", "> 「已接管」。", "\x1b[32m•\x1b[0m 已接管", "  ★ 已接管  "):
            with self.subTest(line=line):
                self.assertTrue(takeover_confirmed("巡檢完畢\n" + line + "\n"))
        for bad in ("你是新的主 session。再回一行「已接管」。", "還沒接管", "已接管（等待中）"):
            with self.subTest(bad=bad):
                self.assertFalse(takeover_confirmed(bad))
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(out):
            (Path(tmp) / ".yunstack").mkdir()
            (Path(tmp) / ".yunstack" / "workflow.yaml").write_text("preset: personal-app\n", encoding="utf-8")
            code = main(["--project", tmp, "--platform", "herdr", "takeover", "coord-1"],
                        runner=lambda argv, env: (0, "巡檢完成\n✦ 已接管\n", ""))
        self.assertEqual(code, 0, out.getvalue())

    def test_agy_spawn_in_worktree_omits_add_dir_and_notes_host_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            main_dir = make_repo(root / "main", files={
                ".yunstack/workflow.yaml": "preset: personal-app\n",
                ".yunstack/roles.yaml": roles_yaml({
                    **VALID_ROLES, "implementer": {"engine": "antigravity", "model": "neon", "effort": "high"},
                }),
            })
            wt = root / "wt-demo"
            _git(main_dir, "worktree", "add", "-q", "-b", "feat/demo", str(wt))
            (wt / "task.md").write_text("做事\n", encoding="utf-8")

            self.assertNotIn("add_dir_flag", AGY)
            steps = spawn(role=GEMINI, engine=AGY, worktree=str(wt), main_repo=str(main_dir))
            (argv,) = runs(steps)
            self.assertNotIn("--add-dir", argv)
            trusted = [payload[1] for kind, payload in steps if kind == "trust"]
            self.assertEqual(trusted, [str(wt.resolve()), str(main_dir.resolve())])
            self.assertIn("主 session", notes(steps))
            self.assertIn("commit", notes(steps))

            # Plain main repo checkout (not a linked worktree) does not emit the linked-worktree host-commit note
            plain_notes = notes(spawn(role=GEMINI, engine=AGY, worktree=str(main_dir), main_repo=None))
            self.assertNotIn("linked worktree", plain_notes)

            # CLI dry-run spawn keeps linked worktree trust, omits --add-dir, and prints host-commit reminder
            out = io.StringIO()
            from contextlib import redirect_stdout
            with redirect_stdout(out):
                code = main(["--project", str(main_dir), "--platform", "herdr", "--dry-run",
                             "spawn", "--role", "implementer", "--task", "task.md", "--worktree", str(wt)])
            self.assertEqual(code, 0, out.getvalue())
            self.assertNotIn("--add-dir", out.getvalue())
            self.assertIn("主 session", out.getvalue())
            self.assertIn("commit", out.getvalue())

    def test_skills_and_herdr_doc_specify_agy_worktree_host_commit_flow(self):
        for rel in (
            "skills/implement/SKILL.md",
            "skills/dispatch/SKILL.md",
            "skills/ship/SKILL.md",
            "platforms/herdr.md",
        ):
            text = (REPO / rel).read_text(encoding="utf-8")
            self.assertIn("linked worktree", text, rel)
            self.assertIn("主 session", text, rel)
            self.assertIn("commit", text, rel)

    def test_non_hook_engine_prints_warning_on_spawn_and_rotate_without_blocking(self):
        steps_spawn = spawn(role=GEMINI, engine=AGY)
        spawn_notes = notes(steps_spawn)
        self.assertIn("[WARN]", spawn_notes)
        self.assertIn("hook", spawn_notes.lower())
        self.assertIn("check_spec", spawn_notes)
        self.assertEqual(len(runs(steps_spawn)), 1)

        steps_rotate = plan_rotate("herdr", GEMINI, AGY, "HANDOFF.md", cwd=".")
        rotate_notes = notes(steps_rotate)
        self.assertIn("[WARN]", rotate_notes)
        self.assertIn("hook", rotate_notes.lower())
        self.assertEqual(len(runs(steps_rotate)), 1)

        # Claude has hooks: true -> no missing-hook warning
        self.assertNotIn("缺少", notes(spawn(role=IMPL, engine=CLAUDE)))
        self.assertNotIn("缺少", notes(plan_rotate("herdr", IMPL, CLAUDE, "HANDOFF.md", cwd=".")))


class TestWaitAuthFalsePositiveFilter(unittest.TestCase):
    """Filter false-positive herdr `blocked (auth)` wakes while never swallowing real auth blocks."""

    def _run_wait(self, runner, *extra):
        from contextlib import redirect_stdout
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".yunstack").mkdir()
            (Path(tmp) / ".yunstack" / "workflow.yaml").write_text("preset: personal-app\n", encoding="utf-8")
            with redirect_stdout(out):
                code = main(["--project", tmp, "--platform", "herdr", "wait_any", "--bg", *extra], runner=runner)
        return code, out.getvalue()

    def test_false_positive_blocked_auth_while_working_continues_waiting(self):
        calls = []
        wait_responses = iter([
            (0, "t16: blocked (auth)", ""),
            (0, "t16: idle (done)", ""),
        ])

        def runner(argv, env):
            calls.append(argv)
            if argv[:2] == ["hc", "wait"]:
                return next(wait_responses)
            if argv[:3] == ["hc", "read", "t16"]:
                # Prose mentions OAuth token from a spec, while child is actively running tests
                return (0, "Reading spec: MUST NOT extract OAuth token\nRunning tests...\n⠋ Working (esc to interrupt)\n", "")
            raise AssertionError(f"unexpected argv: {argv}")

        code, out = self._run_wait(runner)
        self.assertEqual(code, 0, out)
        wait_calls = [c for c in calls if c[:2] == ["hc", "wait"]]
        self.assertEqual(len(wait_calls), 2, calls)
        self.assertIn("t16: idle (done)", out)

    def test_real_auth_block_is_never_swallowed(self):
        real_screens = [
            "Error: Authentication required.\nPlease run `claude login` to authenticate.\n",
            "Session expired. Please sign in to continue:\nhttps://example.com/auth\n",
            "Enter your API key: ",
            "Do you trust this folder? [y/N]\n",
            "Error 401: Unauthorized - invalid api key\n",
        ]
        for screen in real_screens:
            with self.subTest(screen=screen[:35]):
                calls = []

                def runner(argv, env, s=screen):
                    calls.append(argv)
                    if argv[:2] == ["hc", "wait"]:
                        return (0, "t16: blocked (auth)", "")
                    if argv[:3] == ["hc", "read", "t16"]:
                        return (0, s, "")
                    raise AssertionError(f"unexpected argv: {argv}")

                code, out = self._run_wait(runner)
                self.assertEqual(code, 0, out)
                wait_calls = [c for c in calls if c[:2] == ["hc", "wait"]]
                self.assertEqual(len(wait_calls), 1, f"real auth block must not be swallowed: {calls}")
                self.assertIn("blocked (auth)", out)

    def test_unreadable_or_static_ambiguous_screen_is_never_swallowed(self):
        for read_res in ((1, "", "terminal not found"), (0, "waiting at unknown prompt >\n", "")):
            with self.subTest(read_res=read_res):
                calls = []

                def runner(argv, env, res=read_res):
                    calls.append(argv)
                    if argv[:2] == ["hc", "wait"]:
                        return (0, "t16: blocked (auth)", "")
                    if argv[:3] == ["hc", "read", "t16"]:
                        return res
                    raise AssertionError(f"unexpected argv: {argv}")

                code, out = self._run_wait(runner)
                self.assertEqual(code, 0, out)
                wait_calls = [c for c in calls if c[:2] == ["hc", "wait"]]
                self.assertEqual(len(wait_calls), 1, calls)
                self.assertIn("blocked (auth)", out)

    def test_mixed_batch_with_done_child_does_not_swallow_other_terminal(self):
        calls = []

        def runner(argv, env):
            calls.append(argv)
            if argv[:2] == ["hc", "wait"]:
                return (0, "t16: blocked (auth)\nt17: idle (done)\n", "")
            if argv[:3] == ["hc", "read", "t16"]:
                return (0, "Running tests...\n⠋ Working (esc to interrupt)\n", "")
            raise AssertionError(f"unexpected argv: {argv}")

        code, out = self._run_wait(runner)
        self.assertEqual(code, 0, out)
        wait_calls = [c for c in calls if c[:2] == ["hc", "wait"]]
        self.assertEqual(len(wait_calls), 1, calls)
        self.assertIn("t16: blocked (auth)", out)
        self.assertIn("t17: idle (done)", out)

    def test_multiple_false_positive_blocked_auth_lines_continue_waiting(self):
        calls = []
        wait_responses = iter([
            (0, "t16: blocked (auth)\nt17: blocked (auth)\n", ""),
            (0, "t17: idle (done)\n", ""),
        ])

        def runner(argv, env):
            calls.append(argv)
            if argv[:2] == ["hc", "wait"]:
                return next(wait_responses)
            if argv[:2] == ["hc", "read"] and argv[2] in ("t16", "t17"):
                return (0, "⠋ Working (esc to interrupt)\n", "")
            raise AssertionError(f"unexpected argv: {argv}")

        code, out = self._run_wait(runner)
        self.assertEqual(code, 0, out)
        wait_calls = [c for c in calls if c[:2] == ["hc", "wait"]]
        self.assertEqual(len(wait_calls), 2, calls)
        self.assertIn("t17: idle (done)", out)


class TestRemoteSessionResolution(unittest.TestCase):
    """Resolve remote herdr session names across read, archive, send, broadcast, and takeover."""

    def _project(self, tmp, state_data=None):
        root = Path(tmp)
        (root / ".yunstack").mkdir()
        (root / ".yunstack" / "workflow.yaml").write_text("preset: personal-app\n", encoding="utf-8")
        if state_data is not None:
            (root / ".yunstack" / "state.json").write_text(json.dumps(state_data, ensure_ascii=False), encoding="utf-8")
        return root

    def _run(self, root, args, runner):
        from contextlib import redirect_stdout
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(["--project", str(root), "--platform", "herdr", *args], runner=runner)
        return code, out.getvalue()

    def test_read_resolves_remote_session_name_via_hc_ls(self):
        calls = []
        ls_payload = json.dumps([
            {"id": "t3", "address": "gem2/t3", "name": "implementer-009", "machine": "gem2", "state": "live"},
        ])

        def runner(argv, env):
            calls.append(argv)
            if argv[:2] == ["hc", "ls"]:
                return (0, ls_payload, "")
            if argv == ["hc", "read", "gem2/t3", "--lines", "80"]:
                return (0, "remote screen output\n", "")
            raise AssertionError(f"unexpected argv: {argv}")

        with tempfile.TemporaryDirectory() as tmp:
            code, out = self._run(self._project(tmp), ["read", "implementer-009", "--lines", "80"], runner)
        self.assertEqual(code, 0, out)
        self.assertIn("remote screen output", out)
        self.assertIn(["hc", "read", "gem2/t3", "--lines", "80"], calls)

    def test_archive_resolves_remote_name_prefers_live_and_labels_then_kills(self):
        calls = []
        ls_payload = json.dumps({
            "terminals": [
                {"id": "t1", "name": "implementer-009", "machine": "gem2", "state": "finished"},
                {"id": "t5", "name": "implementer-009", "machine": "gem2", "state": "live"},
            ]
        })

        def runner(argv, env):
            calls.append(argv)
            if argv[:2] == ["hc", "ls"]:
                return (0, ls_payload, "")
            if argv in (["hc", "label", "gem2/t5", "archived=1"], ["hc", "kill", "gem2/t5"]):
                return (0, "", "")
            raise AssertionError(f"unexpected argv: {argv}")

        with tempfile.TemporaryDirectory() as tmp:
            code, out = self._run(self._project(tmp), ["archive", "implementer-009"], runner)
        self.assertEqual(code, 0, out)
        self.assertIn(["hc", "label", "gem2/t5", "archived=1"], calls)
        self.assertIn(["hc", "kill", "gem2/t5"], calls)
        self.assertFalse(any("rm" in c for c in calls))

    def test_archive_and_wait_done_record_session_end_on_timeline(self):
        from tools.state_ctl import read_timeline_events

        def session(role, address):
            return {"spec": "011-demo", "role": role, "address": address, "branch": "feat/x",
                    "account": "default", "started_at": "2026-12-14T10:00:00+08:00"}

        state = {"milestone": {"name": "m", "base_commit": "abc", "usage_baseline": "2026-12-14T09:00:00+08:00"},
                 "mode": {"name": "default", "wake_at": None}, "assumptions": [],
                 "specs": [{"id": "011-demo", "status": "active", "depends_on": []}],
                 "sessions": [session("implementer", "impl-1"), session("reviewer_bugs", "rev-1"), session("coordinator", "co-1")],
                 "questions": [], "decisions": [], "next_step": "x"}
        ls_payload = json.dumps([{"id": "t1", "name": "impl-1", "state": "live"},
                                 {"id": "t2", "name": "rev-1", "state": "exited", "exit_code": 0}])

        def runner(argv, env):
            if argv[:2] == ["hc", "ls"]:
                return (0, ls_payload, "")
            if argv[:2] == ["hc", "read"]:
                return (0, "OK\n== DONE ==\n", "")
            return (0, "", "")

        with tempfile.TemporaryDirectory() as tmp:
            root = self._project(tmp, state)
            code, out = self._run(root, ["archive", "impl-1"], runner)
            self.assertEqual(code, 0, out)
            code, out = self._run(root, ["wait_done", "rev-1", "--marker", "== DONE =="], runner)
            self.assertEqual(code, 0, out)
            code, out = self._run(root, ["archive", "co-1"], runner)
            self.assertEqual(code, 0, out)
            events = [(e.get("event"), e.get("detail")) for e in read_timeline_events(root)]
        self.assertEqual(events, [("implement_end", "impl-1"), ("review_end", "rev-1")])

    def test_send_broadcast_and_takeover_resolve_remote_session_names(self):
        from tests.test_state_ctl import VALID

        ls_payload = json.dumps([
            {"id": "t2", "name": "implementer-001-login", "state": "live"},
            {"id": "t3", "address": "gem2/t3", "name": "implementer-remote", "machine": "gem2", "state": "live"},
            {"id": "t8", "address": "gem2/t8", "name": "coord-remote", "machine": "gem2", "state": "live"},
        ])
        state = json.loads(json.dumps(VALID))
        state["sessions"].append({
            "spec": "001-login",
            "role": "reviewer_bugs",
            "address": "implementer-remote",
            "branch": "feat/001-login",
        })

        with tempfile.TemporaryDirectory() as tmp:
            root = self._project(tmp, state)

            # send
            send_calls = []

            def send_runner(argv, env):
                send_calls.append(argv)
                if argv[:2] == ["hc", "ls"]:
                    return (0, ls_payload, "")
                return (0, "", "")

            code, out = self._run(root, ["send", "implementer-remote", "繼續"], send_runner)
            self.assertEqual(code, 0, out)
            self.assertIn(["hc", "send", "gem2/t3", "繼續"], send_calls)

            # broadcast (queries hc ls once and routes both local and remote)
            bcast_calls = []

            def bcast_runner(argv, env):
                bcast_calls.append(argv)
                if argv[:2] == ["hc", "ls"]:
                    return (0, ls_payload, "")
                return (0, "", "")

            code, out = self._run(root, ["broadcast", "切到 sleep"], bcast_runner)
            self.assertEqual(code, 0, out)
            self.assertEqual(sum(1 for c in bcast_calls if c[:2] == ["hc", "ls"]), 1, bcast_calls)
            self.assertIn(["hc", "send", "gem2/t3", "切到 sleep"], bcast_calls)
            self.assertTrue(
                ["hc", "send", "t2", "切到 sleep"] in bcast_calls
                or ["hc", "send", "implementer-001-login", "切到 sleep"] in bcast_calls,
                bcast_calls,
            )

            # takeover
            tk_calls = []

            def tk_runner(argv, env):
                tk_calls.append(argv)
                if argv[:2] == ["hc", "ls"]:
                    return (0, ls_payload, "")
                if argv == ["hc", "read", "gem2/t8", "--lines", "200"]:
                    return (0, "巡檢完畢\n✦ 已接管\n", "")
                raise AssertionError(f"unexpected argv: {argv}")

            code, out = self._run(root, ["takeover", "coord-remote"], tk_runner)
            self.assertEqual(code, 0, out)
            self.assertIn(["hc", "read", "gem2/t8", "--lines", "200"], tk_calls)

    def test_falls_back_to_state_json_hc_address_when_hc_ls_fails(self):
        from tests.test_state_ctl import VALID

        state = json.loads(json.dumps(VALID))
        state["sessions"].append({
            "spec": "001-login",
            "role": "implementer",
            "address": "impl-gem2",
            "branch": "feat/001-login",
            "machine": "gem2",
            "hc_address": "gem2/t11",
        })
        calls = []

        def runner(argv, env):
            calls.append(argv)
            if argv[:2] == ["hc", "ls"]:
                return (1, "", "ls unavailable")
            if argv == ["hc", "read", "gem2/t11", "--lines", "200"]:
                return (0, "ok from fallback\n", "")
            raise AssertionError(f"unexpected argv: {argv}")

        with tempfile.TemporaryDirectory() as tmp:
            code, out = self._run(self._project(tmp, state), ["read", "impl-gem2"], runner)
        self.assertEqual(code, 0, out)
        self.assertIn("ok from fallback", out)
        self.assertIn(["hc", "read", "gem2/t11", "--lines", "200"], calls)

    def test_spawn_on_remote_records_machine_and_hc_address_in_state(self):
        from tests.test_state_ctl import VALID
        from tools.state_ctl import validate_state

        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(Path(tmp) / "repo", feature="feat/002-export")
            (root / ".yunstack").mkdir()
            (root / ".yunstack" / "workflow.yaml").write_text("preset: personal-app\n", encoding="utf-8")
            (root / ".yunstack" / "roles.yaml").write_text(roles_yaml(VALID_ROLES), encoding="utf-8")
            state_file = root / ".yunstack" / "state.json"
            state_file.write_text(json.dumps(VALID, ensure_ascii=False), encoding="utf-8")
            (root / "task.md").write_text("做事\n", encoding="utf-8")

            code, out = self._run(
                root,
                ["spawn", "--role", "implementer", "--task", "task.md", "--worktree", str(root), "--on", "gem2", "--name", "impl-gem2"],
                runner=lambda argv, env: (0, "gem2/t12\n", ""),
            )
            self.assertEqual(code, 0, out)
            saved = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(validate_state(saved), [])
            entry = next(s for s in saved["sessions"] if s["address"] == "impl-gem2")
            self.assertEqual(entry.get("machine"), "gem2")
            self.assertEqual(entry.get("hc_address"), "gem2/t12")

    def test_local_bare_id_never_matches_remote_terminal_with_same_id(self):
        # Remote gem2/t3 appears before local t3: bare "t3" must resolve to local "t3", never "gem2/t3"
        ls_both = json.dumps([
            {"id": "t3", "address": "gem2/t3", "name": "impl-remote", "machine": "gem2", "state": "live"},
            {"id": "t3", "name": "impl-local", "state": "live"},
        ])
        calls_both = []

        def runner_both(argv, env):
            calls_both.append(argv)
            if argv[:2] == ["hc", "ls"]:
                return (0, ls_both, "")
            if argv == ["hc", "read", "t3", "--lines", "200"]:
                return (0, "local screen\n", "")
            raise AssertionError(f"unexpected argv: {argv}")

        with tempfile.TemporaryDirectory() as tmp:
            code, out = self._run(self._project(tmp), ["read", "t3"], runner_both)
        self.assertEqual(code, 0, out)
        self.assertIn(["hc", "read", "t3", "--lines", "200"], calls_both)

        # Only remote gem2/t3 exists: bare "t3" must NOT hijack remote gem2/t3; remote needs "gem2/t3" or name
        ls_remote_only = json.dumps([
            {"id": "t3", "address": "gem2/t3", "name": "impl-remote", "machine": "gem2", "state": "live"},
        ])
        calls_remote_only = []

        def runner_remote_only(argv, env):
            calls_remote_only.append(argv)
            if argv[:2] == ["hc", "ls"]:
                return (0, ls_remote_only, "")
            if argv in (["hc", "label", "t3", "archived=1"], ["hc", "kill", "t3"],
                        ["hc", "read", "gem2/t3", "--lines", "200"]):
                return (0, "", "")
            raise AssertionError(f"unexpected argv: {argv}")

        with tempfile.TemporaryDirectory() as tmp:
            proj = self._project(tmp)
            code, out = self._run(proj, ["archive", "t3"], runner_remote_only)
            self.assertEqual(code, 0, out)
            self.assertIn(["hc", "kill", "t3"], calls_remote_only)
            self.assertNotIn(["hc", "kill", "gem2/t3"], calls_remote_only)

            code2, out2 = self._run(proj, ["read", "gem2/t3"], runner_remote_only)
            self.assertEqual(code2, 0, out2)
            code3, out3 = self._run(proj, ["read", "impl-remote"], runner_remote_only)
            self.assertEqual(code3, 0, out3)
            self.assertIn(["hc", "read", "gem2/t3", "--lines", "200"], calls_remote_only)


class TestAgyMultiAccountSpawn(unittest.TestCase):
    """Automatic Antigravity account picking, stop-dispatch, explicit --on respect, and remote prep integration."""

    def _setup_project(self, tmp, with_accounts=True):
        root = Path(tmp) / "proj"
        (root / ".yunstack").mkdir(parents=True)
        (root / ".yunstack" / "workflow.yaml").write_text("preset: personal-app\n", encoding="utf-8")
        roles = {**VALID_ROLES, "implementer": {"engine": "antigravity", "model": "neon", "effort": "high"}}
        (root / ".yunstack" / "roles.yaml").write_text(roles_yaml(roles), encoding="utf-8")
        (root / "task.md").write_text("實作任務\n", encoding="utf-8")
        if with_accounts:
            (root / ".yunstack" / "accounts.local.yaml").write_text(
                "antigravity:\n"
                "  main:\n"
                "    five_hour_min_remaining: 10\n"
                "  gem2:\n"
                "    on: gem2\n"
                "    user: gem2\n"
                "    five_hour_min_remaining: 10\n",
                encoding="utf-8",
            )
        return root

    def _spawn(self, root, runner, *extra):
        from contextlib import redirect_stdout
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(
                ["--project", str(root), "--platform", "herdr", "spawn", "--role", "implementer",
                 "--task", "task.md", "--worktree", str(root), *extra],
                runner=runner,
            )
        return code, out.getvalue()

    def test_auto_picks_gem2_runs_remote_prep_and_spawns_with_on_gem2(self):
        calls = []
        reset = "2099-12-20T00:00:00Z"

        def runner(argv, env, stdin=None):
            calls.append(argv)
            if argv == ["agy", "usage"]:
                return (0, f"Gemini 4 Neon\tFive Hour Limit Remaining\t5%\t{reset}\nGemini 4 Neon\tWeekly Limit Remaining\t80%\t{reset}\n", "")
            if argv == ["hc", "exec", "--on", "gem2", "--", "agy", "usage"]:
                return (0, f"Gemini 4 Neon\tFive Hour Limit Remaining\t90%\t{reset}\nGemini 4 Neon\tWeekly Limit Remaining\t90%\t{reset}\n", "")
            if argv[0] == "icacls":
                return (0, f"{argv[1]} HOST\\gem2:(OI)(CI)(M)\n", "")
            if argv[:2] == ["hc", "exec"] and "safe.directory" in argv:
                return (0, Path(argv[-1] if "--add" in argv else ".").as_posix() + "\n" if "--add" not in argv else "", "")
            if argv[:3] == ["hc", "file", "read"]:
                return (0, json.dumps({"trustedWorkspaces": []}), "")
            if argv[:3] == ["hc", "file", "write"]:
                return (0, "", "")
            if argv[:2] == ["hc", "run"]:
                return (0, "gem2/t20\n", "")
            if argv[:2] == ["hc", "exec"] and "test" in argv:
                return (0, "", "")
            raise AssertionError(f"unexpected argv: {argv}")

        with tempfile.TemporaryDirectory() as tmp:
            root = self._setup_project(tmp, with_accounts=True)
            code, out = self._spawn(root, runner)
        self.assertEqual(code, 0, out)
        run_cmds = [c for c in calls if c[:2] == ["hc", "run"]]
        self.assertEqual(len(run_cmds), 1, calls)
        self.assertIn("--on", run_cmds[0])
        self.assertEqual(run_cmds[0][run_cmds[0].index("--on") + 1], "gem2")
        self.assertIn("account=gem2", run_cmds[0])
        # Remote trust write happened before hc run
        write_idx = next(i for i, c in enumerate(calls) if c[:3] == ["hc", "file", "write"])
        run_idx = next(i for i, c in enumerate(calls) if c[:2] == ["hc", "run"])
        self.assertLess(write_idx, run_idx)

    def test_all_agy_accounts_exhausted_stops_dispatch_with_nonzero_and_no_hc_run(self):
        calls = []
        reset_a = "2099-12-20T02:00:00Z"
        reset_b = "2099-12-20T01:00:00Z"

        def runner(argv, env, stdin=None):
            calls.append(argv)
            if argv == ["agy", "usage"]:
                return (0, f"Gemini 4 Neon\tFive Hour Limit Remaining\t5%\t{reset_a}\nGemini 4 Neon\tWeekly Limit Remaining\t80%\t{reset_a}\n", "")
            if argv == ["hc", "exec", "--on", "gem2", "--", "agy", "usage"]:
                return (0, f"Gemini 4 Neon\tFive Hour Limit Remaining\t0%\t{reset_b}\nGemini 4 Neon\tWeekly Limit Remaining\t80%\t{reset_b}\n", "")
            raise AssertionError(f"unexpected argv: {argv}")

        with tempfile.TemporaryDirectory() as tmp:
            root = self._setup_project(tmp, with_accounts=True)
            code, out = self._spawn(root, runner)
        self.assertNotEqual(code, 0, out)
        self.assertIn("停派", out)
        self.assertIn("mode.wake_at", out)
        self.assertFalse(any(c[:2] == ["hc", "run"] for c in calls))

    def test_explicit_on_flag_is_respected_and_not_overridden_by_auto_pick(self):
        calls = []

        def runner(argv, env, stdin=None):
            calls.append(argv)
            if argv[0] == "icacls":
                return (0, f"{argv[1]} HOST\\gem2:(OI)(CI)(M)\n", "")
            if argv[:2] == ["hc", "exec"] and "safe.directory" in argv:
                return (0, "", "")
            if argv[:2] == ["hc", "exec"] and "test" in argv:
                return (0, "", "")
            if argv[:3] == ["hc", "file", "read"]:
                return (0, json.dumps({"trustedWorkspaces": []}), "")
            if argv[:3] == ["hc", "file", "write"]:
                return (0, "", "")
            if argv[:2] == ["hc", "run"]:
                return (0, "gem2/t21\n", "")
            raise AssertionError(f"unexpected argv (should not auto-query agy usage when --on is explicit): {argv}")

        with tempfile.TemporaryDirectory() as tmp:
            root = self._setup_project(tmp, with_accounts=True)
            code, out = self._spawn(root, runner, "--on", "gem2")
        self.assertEqual(code, 0, out)
        self.assertNotIn(["agy", "usage"], calls)
        self.assertTrue(any(c[:3] == ["hc", "file", "write"] for c in calls), calls)
        run_cmds = [c for c in calls if c[:2] == ["hc", "run"]]
        self.assertEqual(run_cmds[0][run_cmds[0].index("--on") + 1], "gem2")

    def test_remote_prep_failure_aborts_spawn_before_hc_run(self):
        calls = []
        reset = "2099-12-20T00:00:00Z"

        def runner(argv, env, stdin=None):
            calls.append(argv)
            if argv == ["agy", "usage"]:
                return (0, f"Gemini 4 Neon\tFive Hour Limit Remaining\t5%\t{reset}\nGemini 4 Neon\tWeekly Limit Remaining\t80%\t{reset}\n", "")
            if argv == ["hc", "exec", "--on", "gem2", "--", "agy", "usage"]:
                return (0, f"Gemini 4 Neon\tFive Hour Limit Remaining\t90%\t{reset}\nGemini 4 Neon\tWeekly Limit Remaining\t90%\t{reset}\n", "")
            if argv[0] == "icacls":
                return (5, "", "access denied")
            if argv[:2] == ["hc", "exec"] and "test" in argv:
                return (1, "", "not writable")
            if argv[0] == "setfacl":
                return (1, "", "setfacl denied")
            raise AssertionError(f"unexpected argv: {argv}")

        with tempfile.TemporaryDirectory() as tmp:
            root = self._setup_project(tmp, with_accounts=True)
            code, out = self._spawn(root, runner)
        self.assertNotEqual(code, 0, out)
        self.assertIn("遠端前置補齊失敗", out)
        self.assertFalse(any(c[:2] == ["hc", "run"] for c in calls))

    def test_without_accounts_file_agy_spawn_is_unchanged(self):
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            root = self._setup_project(tmp, with_accounts=False)
            code, out = self._spawn(root, lambda argv, env: calls.append(argv) or (0, "", ""))
        self.assertEqual(code, 0, out)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:2], ["hc", "run"])
        self.assertNotIn("--on", calls[0])
        self.assertNotIn("account=", " ".join(calls[0]))

    def test_remote_spawn_uses_same_resolved_absolute_cwd_as_remote_prep(self):
        rel_wt = "../wt-rel-009"
        expected_abs = str(Path(rel_wt).resolve())
        acct = {
            "id": "gem2",
            "note": "多帳號：選 gem2",
            "prefix": [],
            "on": "gem2",
            "user": "gem2",
            "trust_file": None,
            "remote_prep": True,
        }
        steps = plan_spawn(
            "herdr", "implementer", GEMINI, AGY, "specs/009/task.md", rel_wt, account=acct,
        )
        (prep_payload,) = [payload for kind, payload in steps if kind == "remote_prep"]
        (run_argv,) = runs(steps)
        cwd_arg = run_argv[run_argv.index("--cwd") + 1]
        self.assertEqual(prep_payload["worktree"], expected_abs)
        self.assertEqual(cwd_arg, expected_abs)

        # Explicit --on without remote_prep also resolves relative worktree to absolute path
        steps_explicit = plan_spawn(
            "herdr", "implementer", GEMINI, AGY, "specs/009/task.md", rel_wt, on="gem2",
        )
        (explicit_argv,) = runs(steps_explicit)
        self.assertEqual(explicit_argv[explicit_argv.index("--cwd") + 1], expected_abs)

    def test_invalid_session_name_fails_before_account_pick_trust_or_remote_prep(self):
        bad_names = ("", "   ", "BadUpper", "has space", "gem2/sub", "../evil", "-leading", "a" * 33, "dot.name")
        for bad in bad_names:
            with self.subTest(name=bad), tempfile.TemporaryDirectory() as tmp:
                root = self._setup_project(tmp, with_accounts=True)
                calls = []

                def forbidden_runner(argv, env, stdin=None):
                    calls.append(argv)
                    raise AssertionError(f"must not run any command before name validation: {argv}")

                code, out = self._spawn(root, forbidden_runner, "--on", "gem2", f"--name={bad}")
                self.assertNotEqual(code, 0, out)
                self.assertEqual(calls, [], f"commands ran despite invalid name {bad!r}: {calls}")
                self.assertIn("名稱", out)


class TestBlockedAuthTriageAndMachines(unittest.TestCase):
    """Auto-triage herdr blocked (auth) notifications (real block vs working vs completed) and list herdr machines."""

    def _run_cli(self, runner, *args):
        from contextlib import redirect_stdout
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".yunstack").mkdir()
            (Path(tmp) / ".yunstack" / "workflow.yaml").write_text("preset: personal-app\n", encoding="utf-8")
            with redirect_stdout(out):
                code = main(["--project", tmp, "--platform", "herdr", *args], runner=runner)
        return code, out.getvalue()

    def test_triage_auth_distinguishes_real_block_working_completed_and_unreadable(self):
        # 1. Working (false positive)
        def working_runner(argv, env):
            if argv[:3] == ["hc", "ls", "--all"]:
                return (0, json.dumps([{"id": "t16", "name": "impl-demo", "state": "live"}]), "")
            if argv[:2] == ["hc", "read"]:
                return (0, "Running unittest...\n⠋ Working (esc to interrupt)\n", "")
            raise AssertionError(argv)

        code, out = self._run_cli(working_runner, "triage_auth", "impl-demo", "--json")
        self.assertEqual(code, 0, out)
        data = json.loads(out)
        self.assertEqual(data[0]["status"], "working")
        self.assertTrue(data[0]["false_positive"])

        # 2. Completed awaiting collection (false positive)
        def completed_runner(argv, env):
            if argv[:3] == ["hc", "ls", "--all"]:
                return (0, json.dumps([{"id": "t16", "name": "impl-demo", "state": "exited"}]), "")
            if argv[:2] == ["hc", "read"]:
                return (0, "Ran 12 tests in 0.5s\n\nOK\n已完成交件回報。\n", "")
            raise AssertionError(argv)

        code, out = self._run_cli(completed_runner, "triage_auth", "impl-demo", "--json")
        self.assertEqual(code, 0, out)
        data = json.loads(out)
        self.assertEqual(data[0]["status"], "completed")
        self.assertTrue(data[0]["false_positive"])

        # 3. Real auth block (must NEVER be marked false positive)
        def real_auth_runner(argv, env):
            if argv[:3] == ["hc", "ls", "--all"]:
                return (0, json.dumps([{"id": "t16", "name": "impl-demo", "state": "live"}]), "")
            if argv[:2] == ["hc", "read"]:
                return (0, "Error: Authentication required. Please run `claude login`.\n", "")
            raise AssertionError(argv)

        code, out = self._run_cli(real_auth_runner, "triage_auth", "impl-demo", "--json")
        self.assertNotEqual(code, 0, out)
        data = json.loads(out)
        self.assertEqual(data[0]["status"], "real_auth_block")
        self.assertFalse(data[0]["false_positive"])

        # 4. Unreadable screen (fail-safe: must NEVER be marked false positive)
        def fail_read_runner(argv, env):
            if argv[:3] == ["hc", "ls", "--all"]:
                return (0, json.dumps([{"id": "t16", "name": "impl-demo", "state": "exited"}]), "")
            if argv[:2] == ["hc", "read"]:
                return (1, "", "cannot read terminal")
            raise AssertionError(argv)

        code, out = self._run_cli(fail_read_runner, "triage_auth", "impl-demo", "--json")
        self.assertNotEqual(code, 0, out)
        data = json.loads(out)
        self.assertEqual(data[0]["status"], "uncertain")
        self.assertFalse(data[0]["false_positive"])

    def test_wait_any_reports_completed_false_positive_without_swallowing_or_hanging(self):
        calls = []

        def runner(argv, env):
            calls.append(argv)
            if argv[:2] == ["hc", "wait"]:
                return (0, "t16: blocked (auth)", "")
            if argv[:3] == ["hc", "read", "t16"]:
                return (0, "Ran 8 tests in 0.2s\n\nOK\n[OK] specs/001-demo 通過\n已完成回報\n", "")
            raise AssertionError(argv)

        code, out = self._run_cli(runner, "wait_any", "--bg")
        self.assertEqual(code, 0, out)
        self.assertEqual(len([c for c in calls if c[:2] == ["hc", "wait"]]), 1)
        self.assertIn("已完成待收件", out)

    def test_machines_lists_registered_herdr_machines(self):
        def runner(argv, env):
            if argv[:3] == ["hc", "machine", "ls"]:
                return (0, json.dumps([{"name": "local"}, {"name": "gem2"}]), "")
            raise AssertionError(argv)

        code, out = self._run_cli(runner, "machines")
        self.assertEqual(code, 0, out)
        self.assertIn("gem2", out)

    def test_herdr_platform_doc_documents_auth_triage_and_machines_rule(self):
        herdr_doc = (REPO / "platforms" / "herdr.md").read_text(encoding="utf-8")
        dispatch_doc = (REPO / "skills" / "dispatch" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("triage_auth", herdr_doc)
        self.assertIn("已完成待收件", herdr_doc)
        self.assertIn("runas", herdr_doc)
        self.assertIn("已註冊機器", herdr_doc)
        self.assertIn("triage_auth", dispatch_doc)


class TestDoneMarkerWaitAndCloneWorkspaceMode(unittest.TestCase):
    """Done-marker based waiting (never hc wait --output), prompt echo immunity, fail-loud errors, and clone workspace docs."""

    def test_spawn_prompt_includes_done_marker_and_workspace_mode_maps_engines(self):
        from tools.platform_ctl import DEFAULT_DONE_MARKER, workspace_mode_for_engine

        self.assertEqual(workspace_mode_for_engine("antigravity"), "clone")
        self.assertEqual(workspace_mode_for_engine("claude"), "worktree")

        prompt_default = runs(spawn())[0][-1]
        self.assertIn(DEFAULT_DONE_MARKER, prompt_default)

        prompt_custom = runs(spawn(done_marker="== 修正完成 =="))[0][-1]
        self.assertIn("== 修正完成 ==", prompt_custom)
        self.assertIn("單獨印一行", prompt_custom)

    def test_has_real_done_marker_ignores_task_echo_and_active_work_but_accepts_final_marker(self):
        from tools.platform_ctl import has_real_done_marker

        marker = "== 修正完成 =="
        # Task prompt echo inline / numbered file read / followed by active work -> False
        echo_inline = f"> 請讀 task.md，做完最後單獨印一行：{marker}\nReading files...\n"
        self.assertFalse(has_real_done_marker(echo_inline, marker))

        echo_numbered = f"16: - 全部做完後最後單獨印一行：`{marker}`\nRunning tests...\n"
        self.assertFalse(has_real_done_marker(echo_numbered, marker))

        echo_mid_screen = f"{marker}\nRead(tools/platform_ctl.py)\nEditing file...\n⠋ Working\n"
        self.assertFalse(has_real_done_marker(echo_mid_screen, marker))

        # True standalone marker at end of screen (with or without reply bullet / trailing prompt chrome) -> True
        real_done = f"Ran 10 tests in 0.1s\nOK\n● {marker}\n❯ \n"
        self.assertTrue(has_real_done_marker(real_done, marker))

    def test_wait_done_waits_past_other_sessions_idle_and_echo_until_target_finishes_with_marker(self):
        from tools.platform_ctl import wait_for_done

        marker = "== 實作完成 =="
        polls = iter([
            # Poll 1: unrelated session t99 finished, target t10 is live+idle with ONLY task echo -> must NOT trigger
            (
                [{"id": "t99", "state": "exited"}, {"id": "t10", "name": "impl-011", "state": "live", "agent_state": "idle"}],
                f"請讀 task.md，最後單獨印一行：{marker}\n",
            ),
            # Poll 2: target is live + working -> must NOT trigger
            (
                [{"id": "t10", "name": "impl-011", "state": "live", "agent_state": "working"}],
                f"請讀 task.md，最後單獨印一行：{marker}\n⠋ Running tests...\n",
            ),
            # Poll 3: target printed real marker at end and is idle -> DONE (exit 0)
            (
                [{"id": "t10", "name": "impl-011", "state": "live", "agent_state": "idle"}],
                f"請讀 task.md，最後單獨印一行：{marker}\nRan 5 tests in 0.1s\nOK\n{marker}\n",
            ),
        ])
        current = {"ls": [], "screen": ""}
        seen_cmds: list[list[str]] = []

        def fake_runner(argv, env):
            seen_cmds.append(argv)
            if argv[:2] == ["hc", "ls"]:
                ls_data, screen = next(polls)
                current["ls"], current["screen"] = ls_data, screen
                return (0, json.dumps(ls_data), "")
            if argv[:2] == ["hc", "read"]:
                return (0, current["screen"], "")
            raise AssertionError(f"unexpected command (must never call hc wait --output): {argv}")

        t = [0.0]
        def fake_sleep(sec):
            t[0] += sec

        out = io.StringIO()
        code = wait_for_done(
            "impl-011", marker, runner=fake_runner, timeout=60, poll_interval=2.0,
            out=out, clock=lambda: t[0], sleep_fn=fake_sleep,
        )
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn("[OK]", out.getvalue())
        self.assertFalse(any("--output" in cmd for cmd in seen_cmds))

    def test_wait_done_fails_loudly_on_auth_block_abnormal_exit_read_failure_and_timeout(self):
        from tools.platform_ctl import wait_for_done

        marker = "== 實作完成 =="
        # 1. Real auth block -> non-zero immediately
        def auth_runner(argv, env):
            if argv[:2] == ["hc", "ls"]:
                return (0, json.dumps([{"id": "t10", "state": "live"}]), "")
            return (0, "Error: Authentication required. Please run `claude login`.\n", "")

        out = io.StringIO()
        self.assertNotEqual(wait_for_done("t10", marker, runner=auth_runner, timeout=30, out=out, clock=lambda: 0.0, sleep_fn=lambda _: None), 0)
        self.assertIn("[FAIL]", out.getvalue())

        # 2. Abnormal exit without done marker -> non-zero immediately
        def crash_runner(argv, env):
            if argv[:2] == ["hc", "ls"]:
                return (0, json.dumps([{"id": "t10", "state": "exited", "exit_code": 1}]), "")
            return (0, "Traceback: something broke\n", "")

        out2 = io.StringIO()
        self.assertNotEqual(wait_for_done("t10", marker, runner=crash_runner, timeout=30, out=out2, clock=lambda: 0.0, sleep_fn=lambda _: None), 0)
        self.assertIn("[FAIL]", out2.getvalue())

        # 3. Screen read failure -> non-zero immediately
        def read_fail_runner(argv, env):
            if argv[:2] == ["hc", "ls"]:
                return (0, json.dumps([{"id": "t10", "state": "live"}]), "")
            return (1, "", "read error")

        out3 = io.StringIO()
        self.assertNotEqual(wait_for_done("t10", marker, runner=read_fail_runner, timeout=30, out=out3, clock=lambda: 0.0, sleep_fn=lambda _: None), 0)
        self.assertIn("[FAIL]", out3.getvalue())

        # 4. Timeout when idle without marker -> non-zero
        t = [0.0]
        def idle_forever_runner(argv, env):
            if argv[:2] == ["hc", "ls"]:
                return (0, json.dumps([{"id": "t10", "state": "live", "agent_state": "idle"}]), "")
            return (0, "Still waiting with no marker\n", "")

        out4 = io.StringIO()
        self.assertNotEqual(
            wait_for_done("t10", marker, runner=idle_forever_runner, timeout=10, poll_interval=5.0,
                          out=out4, clock=lambda: t[0], sleep_fn=lambda s: t.__setitem__(0, t[0] + s)),
            0,
        )
        self.assertIn("逾時", out4.getvalue())

    def test_docs_cover_clone_workspace_and_done_marker_wait(self):
        herdr_doc = (REPO / "platforms" / "herdr.md").read_text(encoding="utf-8")
        dispatch_doc = (REPO / "skills" / "dispatch" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("完整複本", herdr_doc)
        self.assertIn("wait_done", herdr_doc)
        self.assertIn("index.lock", herdr_doc)
        self.assertIn("完成標記", dispatch_doc)
        self.assertIn("完整複本", dispatch_doc)

    def test_wait_done_rejects_invalid_poll_interval_and_blank_marker_immediately(self):
        from contextlib import redirect_stdout
        from tools.platform_ctl import wait_for_done

        def forbidden_runner(argv, env):
            raise AssertionError(f"must validate arguments before calling hc: {argv}")

        for bad_marker in ("", "   "):
            out = io.StringIO()
            code = wait_for_done("t10", bad_marker, runner=forbidden_runner, out=out)
            self.assertNotEqual(code, 0, f"marker={bad_marker!r}")
            self.assertIn("[FAIL]", out.getvalue())

        for bad_interval in (0, -1.0, float("nan")):
            out = io.StringIO()
            code = wait_for_done("t10", "== OK ==", poll_interval=bad_interval, runner=forbidden_runner, out=out)
            self.assertNotEqual(code, 0, f"poll_interval={bad_interval!r}")
            self.assertIn("[FAIL]", out.getvalue())

        # CLI wait_done also rejects invalid marker / poll-interval even under --dry-run
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".yunstack").mkdir()
            (Path(tmp) / ".yunstack" / "workflow.yaml").write_text("preset: personal-app\n", encoding="utf-8")
            for extra in (["--marker", "   "], ["--poll-interval", "-2"]):
                out = io.StringIO()
                with redirect_stdout(out):
                    rc = main(["--project", tmp, "--platform", "herdr", "--dry-run", "wait_done", "t10", *extra],
                              runner=forbidden_runner)
                self.assertNotEqual(rc, 0, f"{extra}: {out.getvalue()}")
                self.assertIn("[FAIL]", out.getvalue())

    def test_wait_done_completes_when_marker_already_printed_without_idle_field_and_still_guards_working_echo(self):
        from tools.platform_ctl import wait_for_done

        marker = "== 修正完成 =="
        # 1. Target already finished & printed marker BEFORE wait_for_done started, and `hc ls` has NO idle field
        already_done_screen = f"Ran 12 tests in 0.4s\nOK\n{marker}\n"

        def already_done_runner(argv, env):
            if argv[:2] == ["hc", "ls"]:
                return (0, json.dumps([{"id": "t10", "name": "impl-011", "state": "live"}]), "")
            if argv[:2] == ["hc", "read"]:
                return (0, already_done_screen, "")
            raise AssertionError(argv)

        t1 = [0.0]
        out1 = io.StringIO()
        code1 = wait_for_done(
            "impl-011", marker, runner=already_done_runner, timeout=30.0, poll_interval=2.0,
            out=out1, clock=lambda: t1[0], sleep_fn=lambda s: t1.__setitem__(0, t1[0] + s),
        )
        self.assertEqual(code1, 0, out1.getvalue())
        self.assertIn("[OK]", out1.getvalue())

        # 2. Target is actively working with standalone echoed marker on poll 1 -> must lock echo baseline and wait
        echo_screen = f"Task instructions:\n{marker}\n"
        final_screen = f"Task instructions:\n{marker}\nRan 12 tests in 0.4s\nOK\n{marker}\n"
        polls = iter([
            ([{"id": "t10", "name": "impl-011", "state": "live", "agent_state": "working"}], echo_screen),
            # Poll 2: still same echoed screen (even without agent_state) -> must NOT complete on echo baseline
            ([{"id": "t10", "name": "impl-011", "state": "live"}], echo_screen),
            ([{"id": "t10", "name": "impl-011", "state": "live"}], echo_screen),
            # Poll 4 & 5: agent finishes with new output + real final marker (static across 2 polls) -> DONE
            ([{"id": "t10", "name": "impl-011", "state": "live"}], final_screen),
            ([{"id": "t10", "name": "impl-011", "state": "live"}], final_screen),
        ])
        cur = {"screen": ""}
        ls_count = [0]

        def working_echo_runner(argv, env):
            if argv[:2] == ["hc", "ls"]:
                ls_count[0] += 1
                ls_data, screen = next(polls)
                cur["screen"] = screen
                return (0, json.dumps(ls_data), "")
            if argv[:2] == ["hc", "read"]:
                return (0, cur["screen"], "")
            raise AssertionError(argv)

        t2 = [0.0]
        out2 = io.StringIO()
        code2 = wait_for_done(
            "impl-011", marker, runner=working_echo_runner, timeout=30.0, poll_interval=2.0,
            out=out2, clock=lambda: t2[0], sleep_fn=lambda s: t2.__setitem__(0, t2[0] + s),
        )
        self.assertEqual(code2, 0, out2.getvalue())
        self.assertEqual(ls_count[0], 5, "must wait past working echo baseline until new final marker stabilizes")


class TestDoneMarkerAboveTuiFooter(unittest.TestCase):
    """Real agent TUIs keep a footer (status line, input box, mode hint) below the reply; the marker sits above it."""

    CLAUDE_SCREEN = (Path(__file__).parent / "fixtures" / "claude_code_done_screen.txt").read_text(encoding="utf-8")
    AGY_SCREEN = (
        "> 請讀 task.md 這份任務單並照做。\n"
        "  修改檔案清單\n  • tools/a.py\n\n  == 修正完成 ==\n\n"
        + "─" * 80 + "\n> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n" + "─" * 80
        + "\n? for shortcuts                                    auto · Gemini 4 Neon · high\n"
    )

    def test_marker_above_footer_counts(self):
        from tools.platform_ctl import has_real_done_marker

        self.assertTrue(has_real_done_marker(self.CLAUDE_SCREEN, "== FR9 DONE =="))
        self.assertTrue(has_real_done_marker(self.AGY_SCREEN, "== 修正完成 =="))

    def test_marker_only_inside_prompt_echo_does_not_count(self):
        from tools.platform_ctl import has_real_done_marker

        echo_only = "❯ 做完最後單獨一行只印：== FR9 DONE ==\n" + "─" * 80 + "\n❯\n"
        self.assertFalse(has_real_done_marker(echo_only, "== FR9 DONE =="))

    def test_wait_done_finishes_on_real_claude_code_screen(self):
        from tools.platform_ctl import wait_for_done

        clock = [0.0]
        out = io.StringIO()

        def runner(argv, env):
            if argv[:2] == ["hc", "ls"]:
                return (0, json.dumps([{"address": "t1r3", "name": "fr9", "state": "live", "status": "done"}]), "")
            return (0, self.CLAUDE_SCREEN, "")

        rc = wait_for_done("fr9", "== FR9 DONE ==", runner=runner, timeout=30, poll_interval=5, out=out,
                           clock=lambda: clock[0], sleep_fn=lambda s: clock.__setitem__(0, clock[0] + s))
        self.assertEqual(rc, 0, out.getvalue())


class TestWaitDoneIdlePriority(unittest.TestCase):
    """Agent idle state outranks process status and screen words when judging completion."""

    def _wait(self, polls, screen):
        from tools.platform_ctl import wait_for_done

        polls = iter(polls)
        clock = [0.0]
        out = io.StringIO()

        def runner(argv, env):
            if argv[:2] == ["hc", "ls"]:
                return (0, json.dumps(next(polls)), "")
            return (0, screen, "")

        rc = wait_for_done("t10", "== DONE ==", runner=runner, timeout=10, poll_interval=2, out=out,
                           clock=lambda: clock[0], sleep_fn=lambda s: clock.__setitem__(0, clock[0] + s))
        return rc, out.getvalue()

    def test_agent_idle_wins_over_running_process_status(self):
        entry = {"id": "t10", "state": "live", "agent_state": "idle", "status": "running"}
        rc, out = self._wait([[entry]] * 6, "OK\n== DONE ==\n")
        self.assertEqual(rc, 0, out)

    def test_idle_finished_screen_with_working_word_is_not_locked_as_echo(self):
        polls = [[{"id": "t10", "state": "live", "agent_state": "idle"}],
                 [{"id": "t10", "state": "exited", "exit_code": 0}]]
        rc, out = self._wait(polls, "Fixed working copy bug\nRan 12 tests in 0.4s\nOK\n== DONE ==\n")
        self.assertEqual(rc, 0, out)

    def test_report_words_before_marker_do_not_count_as_working_without_state_fields(self):
        polls = [[{"id": "t10", "state": "live"}], [{"id": "t10", "state": "exited", "exit_code": 0}]]
        rc, out = self._wait(polls, "Fixed working copy bug\nRan 12 tests in 0.4s\nOK\n== DONE ==\n")
        self.assertEqual(rc, 0, out)

    def test_agent_idle_field_wins_over_process_status(self):
        entry = {"id": "t10", "state": "live", "status": "running", "idle": True}
        rc, out = self._wait([[entry]] * 6, "OK\n== DONE ==\n")
        self.assertEqual(rc, 0, out)


if __name__ == "__main__":
    unittest.main()
