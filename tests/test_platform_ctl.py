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

    def test_agy_helium_full_name_has_no_generation_number(self):  # agy models: gemini-helium-high
        for effort in ("low", "medium", "high", "xhigh"):
            self.assertEqual(engine_argv(AGY, "helium", effort, "go"),
                             ["agy", "--model", f"gemini-helium-{effort}", "-i", "go"])

    def test_shipped_antigravity_roles_only_name_listed_models(self):
        from tools.workflow_config import parse_yaml_text
        for path in sorted((REPO / "templates" / "roles").glob("*.yaml")):
            for name, role in parse_yaml_text(path.read_text(encoding="utf-8"))["roles"].items():
                for entry in role if isinstance(role, list) else [role]:
                    if entry["engine"] == "antigravity":
                        with self.subTest(file=path.name, role=name):
                            self.assertIn(entry["model"], AGY["models"])

    def test_a_removed_model_fails_naming_its_replacement(self):  # old roles.yaml still says hydrogen
        role = {"engine": "antigravity", "model": "hydrogen", "effort": "high"}
        for build in (lambda: engine_argv(AGY, "hydrogen", "high", "go"),
                      lambda: plan_spawn("mira", "implementer", role, AGY, "t.md", ".")):
            with self.assertRaisesRegex(PlatformError, "hydrogen.*helium"):
                build()
        bad = {**AGY, "removed_models": {"hydrogen": "argon"}}
        self.assertTrue(any("removed_models" in e for e in validate_engine(bad, "antigravity")))

    def test_model_names_must_be_templates_for_listed_models(self):
        for bad in ("gemini-{model}", {"helium": "gemini-helium"}, {"argon": "gemini-{model}-{effort}"}):
            with self.subTest(bad=bad):
                errors = validate_engine({**AGY, "model_names": bad}, "antigravity")
                self.assertTrue(any("model_names" in e for e in errors), errors)

    def test_engines_list_their_models_and_efforts(self):
        self.assertEqual(sorted(CLAUDE["models"]), ["fable", "haiku", "opus", "sonnet"])
        self.assertEqual(sorted(AGY["models"]), ["carbon", "helium", "neon"])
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
        self.assertIn("接管", argv[-1])

    def test_rotate_tells_new_coordinator_to_continue_without_waiting(self):
        for platform in ("herdr", "none"):
            with self.subTest(platform=platform):
                steps = plan_rotate(platform, {"engine": "claude", "model": "opus", "effort": "high"}, CLAUDE, "HANDOFF.md")
                prompt = runs(steps)[0][-1] if platform == "herdr" else notes(steps)
                self.assertIn("下一棒第一步", prompt)
                self.assertIn("不用等使用者", prompt)

    def test_takeover_is_a_label_the_new_coordinator_sets(self):
        """Claude Code folds mid-turn text into summaries, so a word on the screen cannot be the signal."""
        from contextlib import redirect_stdout
        from unittest import mock
        prompt = runs(plan_rotate("herdr", {"engine": "claude", "model": "opus", "effort": "high"}, CLAUDE, "HANDOFF.md"))[0][-1]
        self.assertIn('/tools/platform_ctl.py" --platform herdr takeover`', prompt)
        waiting = (0, '{"state": "live", "labels": {"role": "coordinator"}}', "")
        taken = (0, '{"state": "live", "labels": {"takeover": "1"}}', "")
        ended = (0, '{"state": "finished", "labels": {"takeover": "1"}}', "")
        cases = [  # name, extra args, hc get answers, exit code, sleeps, text in the output
            ("reported", [], [taken], 0, 0, "可以退出"),
            ("one look without --timeout", [], [waiting], 1, 0, "還沒回報"),
            ("waits for the label", ["--timeout", "60"], [waiting, taken], 0, 1, "可以退出"),
            ("ended session stops the wait", ["--timeout", "60"], [ended], 1, 0, "已經結束"),
            ("unknown address stops the wait", ["--timeout", "60"], [(3, "", "no terminal")], 1, 0, "no terminal"),
            ("unreadable answer stops the wait", ["--timeout", "60"], [(0, "oops", "")], 1, 0, "oops"),
            ("bad timeout", ["--timeout", "nan"], [], 1, 0, "--timeout"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".yunstack").mkdir()
            (Path(tmp) / ".yunstack" / "workflow.yaml").write_text("preset: personal-app\n", encoding="utf-8")
            base = ["--project", tmp, "--platform", "herdr", "takeover"]

            def call(args, answers, calls):
                def runner(argv, env):
                    calls.append(argv)
                    return answers.pop(0) if argv[:2] == ["hc", "get"] else (0, "[]", "")
                out = io.StringIO()
                with redirect_stdout(out):
                    return main([*base, *args], runner=runner), out.getvalue()

            for name, args, answers, code, sleeps, text in cases:
                with self.subTest(name), mock.patch("tools.platform_ctl.time.sleep") as sleep:
                    got, out = call(["t9", *args], list(answers), [])
                    self.assertEqual((got, sleep.call_count), (code, sleeps), out)
                    self.assertIn(text, out)
            calls = []
            with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t9"}):
                self.assertEqual(call([], [], calls)[0], 0)
                self.assertEqual(calls, [["hc", "label", "t9", "takeover=1"]])
                # The old coordinator forgot the address: it must not label itself and leave.
                self.assertEqual(call(["--timeout", "900"], [], calls)[0], 1)
            with mock.patch.dict(os.environ):
                os.environ.pop("HC_TERMINAL_ID", None)
                self.assertEqual(call([], [], calls)[0], 1)
            self.assertEqual(len(calls), 1)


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


class SpawnCase(unittest.TestCase):
    """A git project with a valid state.json, roles and a task file; spawns go to a fake herdr."""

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
        from tools.state_store import read_state
        return read_state(self.root)[0]["sessions"]


class TestSpawnRegisters(SpawnCase):
    """a herdr spawn records name, account, role and start time in .yunstack/state.json."""

    def test_spawn_adds_the_session_and_keeps_the_rest(self):
        before = self.state.read_bytes()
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
        from tools.state_store import read_state
        self.assertEqual(validate_state(read_state(self.root)[0]), [])
        self.assertEqual(self.state.read_bytes(), before)  # registering never changes the version-controlled file
        self.assertIn("runtime.json", out)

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
        self.assertEqual(list((self.state.parent / "state").glob("*.yunstack-tmp")), [])

    def test_state_with_bad_entries_does_not_crash_after_the_spawn(self):
        """Review round 1 #3: a null session or a spec id that is not text used to raise after the spawn. Since 021
 the spawn refuses such a state.json first; the state can still break between that check and the registration,
 so registering itself is checked directly."""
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
                before = self.state.read_bytes()
                from tools.platform_ctl import register_session
                out = register_session(self.root, "impl-002", "implementer", str(self.root), None, None)
                self.assertIn("沒登記", out)
                self.assertEqual(self.state.read_bytes(), before)
                code, out = self.spawn("--name", "impl-002")
                self.assertNotEqual(code, 0, out)
                self.assertNotIn("Traceback", out)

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

    def test_spec_flag_without_a_readable_state_opens_nothing(self):
        """021: with no readable state.json the spawn is refused whatever --spec says (it used to go on
 unregistered). An empty --spec is never a spec, so it fails either way."""
        for content in (None, "{not json", "[]"):
            with self.subTest(content=content):
                if content is None:
                    self.state.unlink(missing_ok=True)
                else:
                    self.state.write_text(content, encoding="utf-8")
                self.ran.clear()
                code, out = self.spawn("--name", "impl-002", "--spec", "003-report")
                self.assertNotEqual(code, 0, out)
                self.assertEqual(self.ran, [], out)
                self.assertIn("沒開 session", out)
                self.ran.clear()
                code, out = self.spawn("--name", "impl-002", "--spec", " ")
                self.assertNotEqual(code, 0, out)
                self.assertEqual(self.ran, [], out)
                self.assertIn("[FAIL]", out)

    def test_read_only_state_is_not_reported_as_a_failed_spawn(self):
        import stat
        from tools.state_store import read_state, runtime_path, write_runtime
        write_runtime(self.root, read_state(self.root)[0])
        runtime = runtime_path(self.root)
        os.chmod(runtime, stat.S_IREAD)
        try:
            self.assert_not_registered()
        finally:
            os.chmod(runtime, stat.S_IREAD | stat.S_IWRITE)  # before tearDown removes the folder

    def test_stale_read_only_temp_file_does_not_block_registering(self):
        """Review round 2 #5 once had a leftover temp file fail the write; since 021 every write uses a temp file of
 its own, so a leftover one is simply left alone."""
        import stat
        from tools.state_store import runtime_path
        temp = runtime_path(self.root).with_name("runtime.json.yunstack-tmp")
        temp.parent.mkdir(parents=True, exist_ok=True)
        temp.write_text("stale", encoding="utf-8")
        os.chmod(temp, stat.S_IREAD)
        try:
            code, out = self.spawn("--name", "impl-002")
        finally:
            if temp.exists():  # POSIX may already have removed it; Windows keeps it read-only until tearDown
                os.chmod(temp, stat.S_IREAD | stat.S_IWRITE)
        self.assertEqual((code, len(self.ran)), (0, 1), out)
        self.assertIn("已登記 impl-002", out)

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
            from tests.test_state_ctl import VALID
            (root / ".yunstack" / "state.json").write_text(json.dumps(VALID, ensure_ascii=False), encoding="utf-8")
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
            from tools.state_store import read_state
            saved = read_state(main_dir)[0]
            self.assertEqual([s["address"] for s in saved["sessions"]], ["impl-005"])
            self.assertTrue((main_dir / ".yunstack" / "state" / "runtime.json").is_file())  # the main repo's, not wt's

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
                if argv == ["hc", "get", "gem2/t8"]:
                    return (0, '{"state": "live", "labels": {"takeover": "1"}}', "")
                raise AssertionError(f"unexpected argv: {argv}")

            code, out = self._run(root, ["takeover", "coord-remote"], tk_runner)
            self.assertEqual(code, 0, out)
            self.assertIn(["hc", "get", "gem2/t8"], tk_calls)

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
            from tools.state_store import read_state
            saved = read_state(root)[0]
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
        from tests.test_state_ctl import VALID
        (root / ".yunstack" / "state.json").write_text(json.dumps(VALID, ensure_ascii=False), encoding="utf-8")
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


class TestUnifiedPlatformOutput(unittest.TestCase):
    """Unified platform_ctl output, exit codes, and capability queries across herdr, subagent, and none."""

    def _make_project(self, tmp: str, platform: str = "herdr") -> Path:
        root = Path(tmp)
        (root / ".yunstack").mkdir(exist_ok=True)
        (root / ".yunstack" / "workflow.yaml").write_text(
            f"preset: personal-app\nruntime:\n  platform: {platform}\n",
            encoding="utf-8",
        )
        (root / ".yunstack" / "roles.yaml").write_text(roles_yaml(VALID_ROLES), encoding="utf-8")
        (root / "task.md").write_text("實作任務\n", encoding="utf-8")
        return root

    def _run_main(self, root: Path, args: list[str], runner=None) -> tuple[int, str]:
        from contextlib import redirect_stdout

        out = io.StringIO()
        with redirect_stdout(out):
            if runner is None:
                code = main(["--project", str(root), *args])
            else:
                code = main(["--project", str(root), *args], runner=runner)
        return code, out.getvalue()

    def test_capabilities_cover_every_registered_platform_and_reject_unknown(self):
        from tools.platform_ctl import PLATFORM_CAPABILITIES, platform_capabilities
        from tools.workflow_config import ALLOWED_RUNTIME_PLATFORMS

        self.assertEqual(set(PLATFORM_CAPABILITIES), set(ALLOWED_RUNTIME_PLATFORMS))

        herdr = platform_capabilities("herdr")
        self.assertEqual(herdr["doc"], "platforms/herdr.md")
        for key in ("helpers", "auto_register_sessions", "auto_rotate", "multi_account",
                    "multi_engine", "worktree_hooks", "auth_triage", "remote_machines"):
            self.assertTrue(herdr[key], key)

        sub = platform_capabilities("subagent")
        self.assertEqual(sub["doc"], "platforms/subagent.md")
        self.assertTrue(sub["helpers"])
        for key in ("auto_register_sessions", "auto_rotate", "multi_account",
                    "multi_engine", "worktree_hooks", "auth_triage", "remote_machines"):
            self.assertFalse(sub[key], key)

        mira = platform_capabilities("mira")
        self.assertEqual({k for k, v in mira.items() if v is False}, {"multi_account", "auth_triage", "remote_machines"})

        none_cap = platform_capabilities("none")
        self.assertEqual(none_cap["doc"], "platforms/none.md")
        for key in ("helpers", "auto_register_sessions", "auto_rotate", "multi_account",
                    "multi_engine", "worktree_hooks", "auth_triage", "remote_machines"):
            self.assertFalse(none_cap[key], key)

        with self.assertRaises(PlatformError):
            platform_capabilities("unknown")

    def test_capabilities_cli_supports_json_check_flag_equals_and_rejects_bad_capability(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._make_project(tmp, platform="none")

            code, out = self._run_main(root, ["--platform=none", "capabilities", "--json"])
            self.assertEqual(code, 0, out)
            data = json.loads(out)
            self.assertEqual(data["platform"], "none")
            self.assertFalse(data["helpers"])
            self.assertFalse(data["multi_account"])

            code_ok, out_ok = self._run_main(root, ["--platform=herdr", "capabilities", "--check=multi_account"])
            self.assertEqual(code_ok, 0, out_ok)
            self.assertIn("[OK]", out_ok)

            code_sub, out_sub = self._run_main(root, ["--platform=subagent", "capabilities", "--check=worktree_hooks"])
            self.assertEqual(code_sub, 1, out_sub)
            self.assertIn("不支援", out_sub)

            code_none, out_none = self._run_main(root, ["--platform=none", "capabilities", "--check", "helpers"])
            self.assertEqual(code_none, 1, out_none)
            self.assertIn("沒開幫手，請主 session 自己做", out_none)

            code_bad, out_bad = self._run_main(root, ["--platform=herdr", "capabilities", "--check=teleport"])
            self.assertEqual(code_bad, 2, out_bad)
            self.assertIn("[FAIL]", out_bad)

            code_empty, out_empty = self._run_main(root, ["--platform=herdr", "capabilities", "--check="])
            self.assertEqual(code_empty, 2, out_empty)
            self.assertIn("[FAIL]", out_empty)

            code_cj_ok, out_cj_ok = self._run_main(root, ["--platform=herdr", "capabilities", "--check=multi_account", "--json"])
            self.assertEqual(code_cj_ok, 0, out_cj_ok)
            self.assertTrue(json.loads(out_cj_ok)["supported"])

            code_cj_no, out_cj_no = self._run_main(root, ["--platform=subagent", "capabilities", "--check=multi_account", "--json"])
            self.assertEqual(code_cj_no, 1, out_cj_no)
            self.assertFalse(json.loads(out_cj_no)["supported"])

            code_txt, out_txt = self._run_main(root, ["--platform=subagent", "capabilities"])
            self.assertEqual(code_txt, 0, out_txt)
            self.assertIn("平台：subagent", out_txt)
            self.assertIn("不支援", out_txt)

    def test_plan_helpers_reject_none_and_unknown_platform_explicitly(self):
        from tools.platform_ctl import platform_capabilities

        with self.assertRaises(PlatformError):
            platform_capabilities(None)  # type: ignore[arg-type]
        for bad_plat in ("none", "unknown"):
            with self.subTest(platform=bad_plat):
                with self.assertRaises(PlatformError):
                    spawn(platform=bad_plat)
                with self.assertRaises(PlatformError):
                    plan_wait_any(bad_plat, background=True)
                with self.assertRaises(PlatformError):
                    plan_read(bad_plat, "t1")
                with self.assertRaises(PlatformError):
                    plan_send(bad_plat, "t1", "hi")
                with self.assertRaises(PlatformError):
                    plan_broadcast(bad_plat, ["t1"], "hi")
                with self.assertRaises(PlatformError):
                    plan_archive(bad_plat, "t1")
        with self.assertRaises(PlatformError):
            plan_rotate("unknown", IMPL, CLAUDE, "HANDOFF.md")

    def test_capabilities_cli_works_in_linked_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = make_repo(base / "main", files={
                ".yunstack/workflow.yaml": "preset: personal-app\nruntime:\n  platform: subagent\n",
            })
            wt = base / "wt-cap"
            _git(repo, "worktree", "add", "-q", "-b", "feat/cap", str(wt))
            code, out = self._run_main(wt, ["capabilities", "--json"])
            self.assertEqual(code, 0, out)
            self.assertEqual(json.loads(out)["platform"], "subagent")

    def test_spawn_reports_unified_registration_and_no_helper_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._make_project(tmp, platform="subagent")
            code_sub, out_sub = self._run_main(
                root,
                ["--platform=subagent", "spawn", "--role", "implementer", "--task", "task.md", "--worktree", str(root)],
            )
            self.assertEqual(code_sub, 0, out_sub)
            self.assertIn("沒登記", out_sub)
            self.assertIn("請手動寫", out_sub)

            code_none, out_none = self._run_main(
                root,
                ["--platform=none", "spawn", "--role", "implementer", "--task", "task.md", "--worktree", str(root)],
            )
            self.assertEqual(code_none, 2, out_none)
            self.assertIn("沒開幫手，請主 session 自己做", out_none)

            code_herdr, out_herdr = self._run_main(
                root,
                ["--platform=herdr", "spawn", "--role", "implementer", "--task", "task.md", "--worktree", str(root)],
                runner=lambda argv, env: (0, "", ""),
            )
            self.assertEqual(code_herdr, 2, out_herdr)  # 021: herdr registers, so no state.json opens nothing
            self.assertIn("沒開 session", out_herdr)
            self.assertIn("state_ctl.py", out_herdr)

    def test_rotate_and_takeover_report_unified_manual_handoff_on_non_auto_rotate_platforms(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._make_project(tmp, platform="subagent")
            for plat in ("subagent", "none"):
                with self.subTest(platform=plat):
                    rc_rot, out_rot = self._run_main(root, ["--platform", plat, "rotate"])
                    self.assertEqual(rc_rot, 0, out_rot)
                    self.assertIn("無法起新主，請使用者轉告", out_rot)

                    rc_tk, out_tk = self._run_main(root, ["--platform", plat, "takeover"])
                    self.assertEqual(rc_tk, 0, out_tk)
                    self.assertIn("無法起新主，請使用者轉告", out_tk)

    def test_rotate_on_a_feature_branch_hands_over_the_main_branchs_handoff(self):
        """the main session sits on a feature branch; HANDOFF.md was committed on the main branch only."""
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(Path(tmp) / "p", files={"README.md": "x\n"})
            self._make_project(str(root), platform="none")
            _git(root, "add", "-A")
            _git(root, "commit", "-qm", "project")
            (root / "HANDOFF.md").write_text("# 交接檔\n主幹寫的\n", encoding="utf-8")
            _git(root, "add", "-A")
            _git(root, "commit", "-qm", "handoff on main")
            _git(root, "checkout", "-q", "-b", "feat/009-x", "HEAD~1")
            self.assertFalse((root / "HANDOFF.md").exists())
            code, out = self._run_main(root, ["--platform", "none", "rotate"])
            self.assertEqual(code, 0, out)
            self.assertIn(".yunstack/state/HANDOFF.md", out)
            self.assertIn("主幹寫的", (root / ".yunstack" / "state" / "HANDOFF.md").read_text(encoding="utf-8"))

    def test_subagent_and_none_handle_wait_done_triage_auth_and_machines_uniformly(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._make_project(tmp, platform="subagent")

            rc_wd, out_wd = self._run_main(root, ["--platform=subagent", "wait_done", "impl-1"])
            self.assertEqual(rc_wd, 0, out_wd)
            self.assertNotIn("herdr", out_wd.lower())

            rc_wd_bad, out_wd_bad = self._run_main(
                root, ["--platform=subagent", "wait_done", "impl-1", "--marker=", "--poll-interval=0"]
            )
            self.assertEqual(rc_wd_bad, 1, out_wd_bad)
            self.assertIn("[FAIL]", out_wd_bad)

            rc_ta_json, out_ta_json = self._run_main(root, ["--platform=subagent", "triage_auth", "impl-1", "--json"])
            self.assertEqual(rc_ta_json, 0, out_ta_json)
            parsed_ta = json.loads(out_ta_json)
            self.assertEqual(len(parsed_ta), 1)
            self.assertTrue(parsed_ta[0]["false_positive"])
            self.assertNotIn("herdr", out_ta_json.lower())

            rc_ta, out_ta = self._run_main(root, ["--platform=subagent", "triage_auth", "impl-1"])
            self.assertEqual(rc_ta, 0, out_ta)
            self.assertNotIn("herdr", out_ta.lower())

            rc_m_json, out_m_json = self._run_main(root, ["--platform=subagent", "machines", "--json"])
            self.assertEqual(rc_m_json, 0, out_m_json)
            self.assertEqual(json.loads(out_m_json), {"machines": []})

            for action_args in (["wait_done", "impl-1"], ["triage_auth", "impl-1"], ["machines"]):
                with self.subTest(none_action=action_args[0]):
                    rc_n, out_n = self._run_main(root, ["--platform=none", *action_args])
                    self.assertEqual(rc_n, 2, out_n)
                    self.assertIn("沒開幫手，請主 session 自己做", out_n)


class FakeMira:
    """Answers `mirasim ui-cli` the way the real one was measured to: exit 0 even for errors and unknown sessions."""

    def __init__(self):
        self.calls, self.rows, self.turns, self.live, self.next = [], {}, {}, {}, {"settled": False, "phase": "streaming"}
        self.on_poll = None

    def add(self, key, state="completed", text="", task="t1", error=None, interactions=(), **row):
        self.rows[key] = {"sessionKey": key, "runState": state, **row}
        self.live[key] = {"phase": "streaming", "text": text, "interactions": list(interactions)}
        self.turns[key] = [] if state == "running" else [
            {"phase": "done", "text": text, "taskId": task, "error": error, "incomplete": bool(error)}]

    def verbs(self):
        return [" ".join(c[2:4]) if c[2] == "session" else c[2] for c in self.calls]

    def __call__(self, argv, env=None, stdin_text=None):
        self.calls.append(argv)
        if argv[:2] != ["mirasim", "ui-cli"]:
            raise AssertionError(f"not a Mira command: {argv}")
        verb, flag = argv[2], lambda name: argv[argv.index(name) + 1] if name in argv else None
        key = flag("--session")
        if verb == "sessions":
            if self.on_poll:
                self.on_poll(self)
            answer = [r for k, r in self.rows.items() if flag("--query") in k]
        elif verb == "prompt":
            answer = {"sessionKey": "claude:new-1", "error": None, "incomplete": False, **self.next}
            if answer.get("sessionKey"):
                self.add(answer["sessionKey"], "running")
        elif verb == "send":
            answer = {"sessionKey": key, "error": None, "incomplete": False, **self.next}
        elif verb == "history":
            answer = {"sessionKey": key, "turns": self.turns.get(key, [])}
        elif verb == "watch":
            answer = {"sessionKey": key, "final": self.live.get(key)}
        elif verb == "stop":
            self.rows[key]["runState"] = "incomplete"
            answer = {"stopped": key, "wasRunning": True}
        elif argv[2:4] == ["session", "archive"]:
            if key in self.rows:
                self.rows[key]["archived"] = True
            answer = {"sessionKey": key, "archived": True}
        else:
            raise AssertionError(f"unexpected Mira call: {argv}")
        return 0, json.dumps(answer, ensure_ascii=False), ""


class MiraCase(unittest.TestCase):
    KEY = "claude:aaa-1"
    NAME = "implementer-001-login"

    def setUp(self):
        from unittest import mock
        from tests.test_state_ctl import VALID
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = make_repo(self._tmp.name, feature="feat/002-export")
        (self.root / ".yunstack").mkdir()
        (self.root / ".yunstack" / "workflow.yaml").write_text(
            "preset: personal-app\nruntime:\n  platform: mira\n", encoding="utf-8")
        (self.root / ".yunstack" / "roles.yaml").write_text(roles_yaml(VALID_ROLES), encoding="utf-8")
        (self.root / "task.md").write_text("做事\n", encoding="utf-8")
        (self.root / "HANDOFF.md").write_text("交接\n", encoding="utf-8")
        self.state = self.root / ".yunstack" / "state.json"
        data = json.loads(json.dumps(VALID))
        data["sessions"][0]["mira_address"] = self.KEY
        self.write_state(data)
        self.mira = FakeMira()
        self.slept = []
        self.now = 0.0
        for target, new in (("sleep", self._sleep), ("monotonic", lambda: self.now)):
            patcher = mock.patch(f"tools.platform_mira.time.{target}", new)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds
        if len(self.slept) > 500:
            raise AssertionError("waits forever")

    def write_state(self, data):
        self.state.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def read_state(self):
        """state.json with its runtime part: sessions and the coordinator live in .yunstack/state/runtime.json."""
        from tools.state_store import read_state
        return read_state(self.root)[0]

    def add_session(self, name, key=None, role="reviewer_bugs"):
        data = self.read_state()
        entry = {"spec": "001-login", "role": role, "address": name, "branch": "feat/001-login"}
        data["sessions"].append({**entry, "mira_address": key} if key else entry)
        self.write_state(data)

    def run_main(self, *args, runner=None, env=None):
        from contextlib import redirect_stdout
        from unittest import mock
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.dict(os.environ, env or {}):
            code = main(["--project", str(self.root), *args], runner=runner or self.mira)
        return code, out.getvalue()

    def text_of(self, argv):
        """Joined with `=`: the CLI refuses a separate value that starts with `--` (measured)."""
        (text,) = [arg.removeprefix("--text=") for arg in argv if arg.startswith("--text=")]
        return text

    def events(self):
        from tools.state_ctl import read_timeline_events
        return [e["event"] for e in read_timeline_events(self.root)]


class TestMiraSpawn(MiraCase):
    def spawn(self, *extra, task="task.md", dry=(), **kw):
        return self.run_main(*dry, "spawn", "--role", "implementer", "--task", task, "--worktree", str(self.root), *extra, **kw)

    def flag(self, name):
        argv = next(c for c in self.mira.calls if c[2] == "prompt")
        if name == "--text":
            return self.text_of(argv)
        return argv[argv.index(name) + 1]

    def test_spawn_opens_a_conversation_and_registers_its_address(self):
        from tools.state_ctl import validate_state
        code, out = self.spawn("--name", "impl-2", "--spec=002-export", "--done-marker", "== 好了 ==")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.flag("--cwd"), str(self.root.resolve()))
        self.assertEqual(self.flag("--agent"), "claude")
        self.assertIn("task.md", self.flag("--text"))
        self.assertIn("== 好了 ==", self.flag("--text"))
        self.assertNotIn("hc", self.flag("--text"))
        entry = self.read_state()["sessions"][-1]
        self.assertEqual((entry["address"], entry["mira_address"], entry["spec"]), ("impl-2", "claude:new-1", "002-export"))
        self.assertEqual(validate_state(self.read_state()), [])
        self.assertIn("claude:new-1", out)
        self.assertIn("implement_start", self.events())

    def test_antigravity_gets_the_full_model_name_and_effort_separately(self):
        for model in ("neon", "gemini-4-neon-high"):
            with self.subTest(model=model):
                (argv,) = runs(plan_spawn("mira", "implementer", {"engine": "antigravity", "model": model, "effort": "high"},
                                          AGY, "t.md", str(self.root)))
                self.assertEqual(argv[argv.index("--agent") + 1], "antigravity")
                self.assertEqual(argv[argv.index("--model") + 1], "gemini-4-neon")
                self.assertEqual(argv[argv.index("--effort") + 1], "high")

    def test_antigravity_helium_keeps_its_own_name_on_mira(self):
        for model in ("helium", "gemini-helium-high"):
            with self.subTest(model=model):
                (argv,) = runs(plan_spawn("mira", "implementer", {"engine": "antigravity", "model": model, "effort": "high"},
                                          AGY, "t.md", str(self.root)))
                self.assertEqual(argv[argv.index("--model") + 1], "gemini-helium")

    def test_index_picks_the_listed_model(self):
        from unittest import mock
        picked = []

        def role(root, name, index=1):
            picked.append(index)
            return {"engine": "claude", "model": "sonnet", "effort": "low"}, CLAUDE

        with mock.patch("tools.platform_ctl._role", role):
            code, out = self.spawn("--index", "2")
        self.assertEqual(code, 0, out)
        self.assertEqual(picked, [2])
        self.assertEqual((self.flag("--model"), self.flag("--effort")), ("sonnet", "low"))

    def test_bad_input_opens_nothing(self):
        (self.root / "empty.md").write_text(" \n", encoding="utf-8")
        (self.root / "bad.md").write_bytes(b"\xff\xfe\x00")
        before = self.state.read_text(encoding="utf-8")
        cases = [
            ("none.md", (), "不存在"), ("empty.md", (), "空的"), ("bad.md", (), "讀不了"),
            ("task.md", ("--name=Bad Name",), "不合法"), ("task.md", ("--name=",), "不合法"),
            ("task.md", ("--spec", "nope"), "nope"),
            ("task.md", ("--on", "desk"), "跨機器"), ("task.md", ("--on=",), "跨機器"),
        ]
        for dry in ((), ("--dry-run",)):
            for task, extra, text in cases:
                with self.subTest(task=task, extra=extra, dry=dry):
                    code, out = self.spawn(*extra, task=task, dry=dry)
                    self.assertNotEqual(code, 0)
                    self.assertIn("[FAIL]", out)
                    self.assertIn(text, out)
        self.assertEqual(self.mira.calls, [])
        self.assertEqual(self.state.read_text(encoding="utf-8"), before)

    def test_failed_or_unreadable_answers_fail_and_register_nothing(self):
        before = self.state.read_text(encoding="utf-8")
        answers = [
            {"settled": True, "phase": "done", "error": "issue with the selected model", "incomplete": True},
            {"settled": True, "phase": "done", "error": None, "incomplete": True},
            {"sessionKey": None}, {"sessionKey": 5},
        ]
        for answer in answers:
            with self.subTest(answer=answer):
                self.mira.next = answer
                code, out = self.spawn("--name", "impl-2")
                self.assertNotEqual(code, 0, out)
                self.assertIn("[FAIL]", out)
        for raw in ((1, "", "no host"), (0, "oops", ""), (0, "[]", ""), (0, "", "")):
            with self.subTest(raw=raw):
                code, out = self.spawn("--name", "impl-2", runner=lambda argv, env: raw)
                self.assertNotEqual(code, 0, out)
                self.assertIn("[FAIL]", out)
        self.assertEqual(self.state.read_text(encoding="utf-8"), before)

    def test_missing_cli_or_host_is_a_clear_failure(self):
        from unittest import mock
        from tools.platform_ctl import _default_runner
        with mock.patch("tools.platform_mira.find_cli", lambda *a, **k: None):
            code, out = self.spawn(runner=_default_runner, env={"MIRASIM_HOST_PORT": "4970"})
        self.assertNotEqual(code, 0)
        self.assertIn("MIRASIM_CLI", out)
        with mock.patch("tools.platform_mira.find_cli", lambda *a, **k: "never-run"):
            code, out = self.spawn(runner=_default_runner, env={"MIRASIM_HOST_PORT": ""})
        self.assertNotEqual(code, 0)
        self.assertIn("MIRASIM_HOST_PORT", out)

    def test_name_of_a_conversation_still_open_is_refused(self):
        self.mira.add(self.KEY, "running")
        code, out = self.spawn("--name", self.NAME)
        self.assertNotEqual(code, 0)
        self.assertIn("還沒封存", out)
        self.assertNotIn("prompt", self.mira.verbs())
        self.mira.rows[self.KEY]["archived"] = True
        self.assertEqual(self.spawn("--name", self.NAME)[0], 0)
        self.assertEqual(len([s for s in self.read_state()["sessions"] if s["address"] == self.NAME]), 1)

    def test_dry_run_prints_and_changes_nothing(self):
        before = self.state.read_text(encoding="utf-8")
        code, out = self.spawn(dry=("--dry-run",))
        self.assertEqual(code, 0, out)
        self.assertIn("mirasim ui-cli prompt", out)
        self.assertEqual(self.mira.calls, [])
        self.assertEqual(self.state.read_text(encoding="utf-8"), before)

    def test_exec_on_another_machine_is_refused(self):
        code, out = self.run_main("exec", "--on", "desk", "--", "git", "status")
        self.assertNotEqual(code, 0)
        self.assertIn("跨機器", out)


class TestMiraWaitAndRead(MiraCase):
    MARK = "== 任務完成 =="

    def test_wait_done_by_name_or_address_waits_until_the_turn_settles_with_the_marker(self):
        for target in (self.NAME, self.KEY):
            with self.subTest(target=target):
                self.slept.clear()
                self.mira.add(self.KEY, "running")
                self.mira.on_poll = lambda m: len(self.slept) >= 2 and m.add(self.KEY, text=f"回報\n{self.MARK}")
                code, out = self.run_main("wait_done", target, "--bg")
                self.assertEqual(code, 0, out)
                self.assertGreaterEqual(len(self.slept), 2)
                self.assertIn("[OK]", out)
        self.assertIn("implement_end", self.events())

    def test_wait_done_never_calls_a_stopped_turn_done(self):
        cases = [
            ("limit", dict(text=self.MARK, error="You've hit your 5-hour limit"), "5-hour limit"),
            ("no marker", dict(text="先停一下"), "完成標記"),
            ("marker inside a sentence", dict(text=f"最後會印 {self.MARK} 這行"), "完成標記"),
            ("asks for permission", dict(state="running", interactions=[{"promptId": "p"}]), "等人"),
        ]
        for name, row, text in cases:
            with self.subTest(name):
                self.mira.add(self.KEY, **row)
                code, out = self.run_main("wait_done", self.NAME)
                self.assertNotEqual(code, 0, out)
                self.assertIn("[FAIL]", out)
                self.assertIn(text, out)
        self.assertNotIn("implement_end", self.events())

    def test_wait_done_keeps_waiting_while_background_jobs_run(self):
        self.mira.add(self.KEY, text="等背景測試", backgroundJobs=[{"status": "running"}])
        self.mira.on_poll = lambda m: self.slept and m.add(self.KEY, text=self.MARK, backgroundJobs=[{"status": "completed"}])
        code, out = self.run_main("wait_done", self.NAME)
        self.assertEqual(code, 0, out)
        self.assertTrue(self.slept)

    def test_wait_done_times_out_and_rejects_unknown_targets(self):
        self.mira.add(self.KEY, "running")
        code, out = self.run_main("wait_done", self.NAME, "--timeout", "12")
        self.assertNotEqual(code, 0)
        self.assertIn("逾時", out)
        for target in ("nobody", "claude:gone", ""):
            with self.subTest(target=target):
                code, out = self.run_main("wait_done", target)
                self.assertNotEqual(code, 0)
                self.assertIn("找不到", out)

    def test_wait_any_wakes_once_per_finished_turn(self):
        self.add_session("rev-1", "claude:bbb-2")
        self.mira.add(self.KEY, "running")
        self.mira.add("claude:bbb-2", text="審完")
        code, out = self.run_main("wait_any", "--bg")
        self.assertEqual(code, 0, out)
        self.assertIn("rev-1", out)
        self.assertNotIn(self.NAME, out)
        self.mira.on_poll = lambda m: len(self.slept) >= 2 and m.add(self.KEY, text="做完")
        code, out = self.run_main("wait_any", "--bg")
        self.assertEqual(code, 0, out)
        self.assertIn(self.NAME, out)
        self.assertNotIn("rev-1", out)
        code, out = self.run_main("wait_any", "--bg")
        self.assertNotEqual(code, 0)
        self.assertIn("沒有進行中", out)
        self.mira.add("claude:bbb-2", text="第二輪", task="t2")
        self.assertEqual(self.run_main("wait_any", "--bg")[0], 0)

    def test_wait_any_reports_failures_and_bad_input(self):
        self.mira.add(self.KEY, text="", error="You've hit your 5-hour limit")
        code, out = self.run_main("wait_any", "--bg")
        self.assertNotEqual(code, 0)
        self.assertIn("5-hour limit", out)
        self.mira.add(self.KEY, "running", interactions=[{"promptId": "p"}])
        self.assertIn("等人", self.run_main("wait_any", "--bg")[1])
        self.mira.add(self.KEY, "running")
        code, out = self.run_main("wait_any", "--bg", "--timeout", "20")
        self.assertNotEqual(code, 0)
        self.assertIn("逾時", out)
        self.assertNotEqual(self.run_main("wait_any")[0], 0)
        self.assertNotEqual(self.run_main("wait_any", "--bg", "--timeout=-1")[0], 0)
        del self.mira.rows[self.KEY]
        code, out = self.run_main("wait_any", "--bg")
        self.assertNotEqual(code, 0)
        self.assertIn("找不到", out)

    def test_wait_any_names_sessions_without_a_mira_address(self):
        self.add_session("old-herdr")
        self.mira.add(self.KEY, text="做完")
        code, out = self.run_main("wait_any", "--bg")
        self.assertIn("old-herdr", out)
        self.assertIn("[WARN]", out)
        self.state.write_text("{", encoding="utf-8")
        code, out = self.run_main("wait_any", "--bg")
        self.assertNotEqual(code, 0)
        self.assertIn("[FAIL]", out)

    def test_read_prints_the_last_reply(self):
        self.mira.add(self.KEY, text="甲\n乙\n丙")
        code, out = self.run_main("read", self.NAME, "--lines", "2")
        self.assertEqual(code, 0, out)
        self.assertIn("乙\n丙", out)
        self.assertNotIn("甲", out)
        self.mira.add(self.KEY, "running", text="做到一半")
        code, out = self.run_main("read", self.KEY)
        self.assertEqual(code, 0, out)
        self.assertIn("做到一半", out)
        self.assertIn("還在跑", out)

    def test_read_failures(self):
        self.mira.add(self.KEY, text="寫到這", error="limit")
        code, out = self.run_main("read", self.NAME)
        self.assertNotEqual(code, 0)
        self.assertIn("寫到這", out)
        self.assertIn("limit", out)
        for target in ("nobody", "claude:gone"):
            self.assertNotEqual(self.run_main("read", target)[0], 0)
        self.assertNotEqual(self.run_main("read", self.NAME, "--lines", "0")[0], 0)
        for raw in ((0, "oops", ""), (0, "{}", ""), (0, "null", ""), (1, "", "down")):
            with self.subTest(raw=raw):
                code, out = self.run_main("read", self.KEY, runner=lambda argv, env: raw)
                self.assertNotEqual(code, 0)
                self.assertIn("[FAIL]", out)

    def test_dry_run_only_prints(self):
        for args in (["wait_any", "--bg"], ["wait_done", self.NAME], ["read", self.NAME]):
            with self.subTest(args=args):
                code, out = self.run_main("--dry-run", *args)
                self.assertEqual(code, 0, out)
                self.assertIn("mirasim ui-cli", out)
                self.assertIn(self.KEY, out)
        self.assertEqual(self.mira.calls, [])
        self.assertNotEqual(self.run_main("--dry-run", "read", "nobody")[0], 0)


class TestMiraSendBroadcastArchive(MiraCase):
    def test_send_reaches_the_named_conversation(self):
        for target in (self.NAME, self.KEY):
            self.mira.add(self.KEY)
            code, out = self.run_main("send", target, "--- 改這裡")
            self.assertEqual(code, 0, out)
            argv = self.mira.calls[-1]
            self.assertEqual(argv[argv.index("--session") + 1], self.KEY)
            self.assertEqual(self.text_of(argv), "--- 改這裡")

    def test_send_never_opens_a_new_conversation_by_mistake(self):
        self.mira.add("claude:archived-1", archived=True)
        for target, text in (("nobody", "hi"), ("claude:gone", "hi"), ("claude:archived-1", "hi"), (self.NAME, "  ")):
            with self.subTest(target=target):
                code, out = self.run_main("send", target, text)
                self.assertNotEqual(code, 0)
                self.assertIn("[FAIL]", out)
        self.assertNotIn("send", self.mira.verbs())

    def test_send_reports_an_error_answer(self):
        self.mira.add(self.KEY)
        for answer in ({"settled": True, "error": "limit", "incomplete": True}, {"sessionKey": "claude:other"}):
            with self.subTest(answer=answer):
                self.mira.next = answer
                code, out = self.run_main("send", self.NAME, "hi")
                self.assertNotEqual(code, 0)
                self.assertIn("[FAIL]", out)

    def test_broadcast_reaches_everyone_open_and_reports_the_ones_it_could_not(self):
        self.add_session("rev-1", "claude:bbb-2")
        self.add_session("rev-old", "claude:ccc-3")
        self.mira.add(self.KEY, "running")
        self.mira.add("claude:bbb-2")
        self.mira.add("claude:ccc-3", archived=True)
        code, out = self.run_main("broadcast", "模式換了")
        self.assertEqual(code, 0, out)
        sent = [c[c.index("--session") + 1] for c in self.mira.calls if c[2] == "send"]
        self.assertEqual(sent, [self.KEY, "claude:bbb-2"])
        del self.mira.rows[self.KEY]
        self.add_session("no-address")
        self.mira.calls.clear()
        code, out = self.run_main("broadcast", "模式換了")
        self.assertNotEqual(code, 0)
        self.assertIn(self.NAME, out)
        self.assertIn("no-address", out)
        self.assertEqual(self.mira.verbs().count("send"), 1)

    def test_broadcast_without_sessions_says_so(self):
        data = self.read_state()
        data["sessions"] = []
        self.write_state(data)
        code, out = self.run_main("broadcast", "hi")
        self.assertEqual(code, 0)
        self.assertIn("沒有進行中", out)

    def test_archive_stops_keeps_and_records(self):
        self.mira.add(self.KEY, "running")
        code, out = self.run_main("archive", self.NAME)
        self.assertEqual(code, 0, out)
        self.assertEqual([v for v in self.mira.verbs() if v in ("stop", "session archive", "session delete")],
                         ["stop", "session archive"])
        self.assertIn(self.KEY, self.mira.rows)
        self.assertIn("implement_end", self.events())

    def test_archive_failures_are_not_swallowed(self):
        for target in ("nobody", "claude:gone"):
            code, out = self.run_main("archive", target)
            self.assertNotEqual(code, 0)
            self.assertIn("找不到", out)
        self.mira.add(self.KEY)

        def keeps_open(argv, env=None):
            answer = self.mira(argv, env)
            self.mira.rows[self.KEY].pop("archived", None)
            return answer

        code, out = self.run_main("archive", self.NAME, runner=keeps_open)
        self.assertNotEqual(code, 0)
        self.assertIn("[FAIL]", out)
        self.assertEqual(self.events(), [])

    def test_dry_run_only_prints(self):
        for args in (["send", self.NAME, "hi"], ["broadcast", "hi"], ["archive", self.NAME]):
            with self.subTest(args=args):
                code, out = self.run_main("--dry-run", *args)
                self.assertEqual(code, 0, out)
                self.assertIn(self.KEY, out)
        self.assertEqual(self.mira.calls, [])
        self.assertEqual(self.events(), [])


class TestMiraRotate(MiraCase):
    NEW = "claude:new-1"

    def take(self, key=None):
        return self.run_main("takeover", env={"MIRASIM_SESSION_KEY": key or self.NEW})

    def test_rotate_opens_a_visible_coordinator_and_says_how_to_wait(self):
        code, out = self.run_main("rotate", env={"HC_TERMINAL_ID": ""})
        self.assertEqual(code, 0, out)
        argv = next(c for c in self.mira.calls if c[2] == "prompt")
        self.assertEqual(argv[argv.index("--quiet") + 1], "false")
        self.assertEqual(argv[argv.index("--cwd") + 1], str(self.root.resolve()))
        prompt = self.text_of(argv)
        self.assertIn("HANDOFF.md", prompt)
        self.assertIn('platform_ctl.py" --platform mira takeover`', prompt)
        self.assertIn("下一棒第一步", prompt)
        self.assertIn(f"takeover {self.NEW} --timeout 900", out)

    def test_rotate_refuses_before_opening_when_the_handover_cannot_work(self):
        (self.root / "HANDOFF.md").unlink()
        code, out = self.run_main("rotate")
        self.assertNotEqual(code, 0)
        self.assertIn("HANDOFF.md", out)
        (self.root / "HANDOFF.md").write_text("交接\n", encoding="utf-8")
        self.state.unlink()
        code, out = self.run_main("rotate")
        self.assertNotEqual(code, 0)
        self.assertIn("state.json", out)
        self.assertEqual(self.mira.calls, [])

    def test_old_coordinator_leaves_only_after_the_new_one_reports(self):
        from tools.state_ctl import validate_state
        self.mira.add(self.NEW, "running")
        code, out = self.run_main("takeover", self.NEW)
        self.assertNotEqual(code, 0)
        self.assertIn("先別退出", out)
        self.mira.on_poll = lambda m: len(self.slept) >= 2 and not self.read_state().get("coordinator") and self.take()
        code, out = self.run_main("takeover", self.NEW, "--timeout", "900")
        self.assertEqual(code, 0, out)
        self.assertIn("可以退出", out)
        self.assertEqual(self.read_state()["coordinator"]["mira_address"], self.NEW)
        self.assertEqual(validate_state(self.read_state()), [])

    def test_another_conversations_takeover_does_not_count(self):
        self.mira.add(self.NEW, "running")
        self.assertEqual(self.take("claude:someone")[0], 0)
        code, out = self.run_main("takeover", self.NEW, "--timeout", "30")
        self.assertNotEqual(code, 0)
        self.assertIn("先別退出", out)

    def test_dead_new_coordinator_stops_the_wait(self):
        cases = [("limit", dict(error="limit")), ("finished without taking over", dict(text="好")),
                 ("archived", dict(state="running", archived=True)),
                 ("asks", dict(state="running", interactions=[{"promptId": "p"}]))]
        for name, row in cases:
            with self.subTest(name):
                self.slept.clear()
                self.mira.add(self.NEW, **row)
                code, out = self.run_main("takeover", self.NEW, "--timeout", "900")
                self.assertNotEqual(code, 0)
                self.assertIn("先別退出", out)
                self.assertEqual(self.slept, [])
        self.assertNotEqual(self.run_main("takeover", "claude:gone", "--timeout", "900")[0], 0)

    def test_taken_over_but_cut_off_is_not_a_handover(self):
        self.take()
        self.mira.add(self.NEW, error="limit")
        self.assertNotEqual(self.run_main("takeover", self.NEW)[0], 0)
        self.mira.add(self.NEW, text="接手後做完一輪")
        self.assertEqual(self.run_main("takeover", self.NEW)[0], 0)

    def test_takeover_bad_input(self):
        self.assertNotEqual(self.run_main("takeover", env={"MIRASIM_SESSION_KEY": ""})[0], 0)
        self.assertNotEqual(self.run_main("takeover", "--timeout", "5", env={"MIRASIM_SESSION_KEY": self.NEW})[0], 0)
        self.assertNotEqual(self.run_main("takeover", self.NEW, "--timeout=-1")[0], 0)
        self.state.write_text("{", encoding="utf-8")
        code, out = self.take()
        self.assertNotEqual(code, 0)
        self.assertIn("[FAIL]", out)

    def test_coordinator_of_the_wrong_shape_is_rejected(self):
        from tools.state_ctl import validate_state
        data = self.read_state()
        for bad in ("claude:x", None, {}, {"mira_address": 3}, {"mira_address": " "}):
            with self.subTest(bad=bad):
                self.assertTrue([e for e in validate_state({**data, "coordinator": bad}) if "coordinator" in e])

    def test_dry_run_previews_the_handover(self):
        before = self.state.read_text(encoding="utf-8")
        for args in (["rotate"], ["takeover"], ["takeover", self.NEW, "--timeout", "900"]):
            with self.subTest(args=args):
                code, out = self.run_main("--dry-run", *args, env={"MIRASIM_SESSION_KEY": self.NEW})
                self.assertEqual(code, 0, out)
                self.assertTrue(out.strip())
        self.assertEqual(self.mira.calls, [])
        self.assertEqual(self.state.read_text(encoding="utf-8"), before)


class TestMiraAccept(MiraCase):
    """accept <address>: the main session says a sub-session's work passed; the settings decide archive or keep."""
    REVIEWER = "reviewer_bugs-r1"
    REVIEWER_KEY = "claude:rev-1"

    def setUp(self):
        super().setUp()
        self.add_session(self.REVIEWER, self.REVIEWER_KEY)
        self.mira.add(self.KEY, text="好")
        self.mira.add(self.REVIEWER_KEY, text="好")

    def settings(self, lines):
        (self.root / ".yunstack" / "workflow.yaml").write_text(
            f"preset: personal-app\nruntime:\n  platform: mira\n{lines}", encoding="utf-8")

    def names(self):
        return [s["address"] for s in self.read_state()["sessions"]]

    def archived(self):
        return [k for k, row in self.mira.rows.items() if row.get("archived")]

    def changed(self):
        return [v for v in self.mira.verbs() if v not in ("sessions", "history", "watch")]

    def test_unwritten_settings_archive_every_role_and_drop_it_from_sessions(self):
        for name, key in ((self.NAME, self.KEY), (self.REVIEWER, self.REVIEWER_KEY)):
            with self.subTest(name=name):
                code, out = self.run_main("accept", name)
                self.assertEqual(code, 0, out)
                self.assertIn("已封存", out)
                self.assertIn(key, self.archived())
                self.assertNotIn(name, self.names())
        self.assertNotIn("stop", self.mira.verbs())
        self.assertEqual(self.events(), ["implement_end", "review_end"])

    def test_off_keeps_every_role_untouched_but_drops_it_and_records_the_end(self):
        self.settings("  auto_archive: false\n")
        self.mira.rows[self.KEY]["runState"] = "running"
        for name in (self.NAME, self.REVIEWER):
            code, out = self.run_main("accept", name)
            self.assertEqual(code, 0, out)
            self.assertIn("已保留", out)
            self.assertIn("runtime.auto_archive", out)
        self.assertEqual((self.names(), self.mira.calls), ([], []))
        self.assertEqual(self.events(), ["implement_end", "review_end"])

    def test_a_kept_role_stays_and_the_others_are_archived(self):
        self.settings("  auto_archive_keep:\n    - reviewer_bugs\n")
        code, out = self.run_main("accept", self.REVIEWER)
        self.assertEqual(code, 0, out)
        self.assertIn("reviewer_bugs", out)
        self.assertEqual(self.run_main("accept", self.NAME)[0], 0)
        self.assertEqual((self.archived(), self.names()), ([self.KEY], []))

    def test_nothing_but_accept_archives_a_finished_session(self):
        self.mira.add(self.KEY, text="報告\n== 任務完成 ==")
        for args in (["wait_done", self.NAME], ["wait_any", "--bg"], ["read", self.NAME], ["send", self.NAME, "退回：補測試"]):
            with self.subTest(args=args):
                self.assertEqual(self.run_main(*args)[0], 0)
        self.assertEqual((self.archived(), self.names()), ([], [self.NAME, self.REVIEWER]))

    def test_mira_address_and_an_already_archived_conversation_work(self):
        self.mira.rows[self.KEY]["archived"] = True
        code, out = self.run_main("accept", self.KEY)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.changed(), [])
        self.assertEqual(self.names(), [self.REVIEWER])

    def test_failed_archive_keeps_the_session_and_can_be_redone(self):
        def down(argv, env=None):
            return (1, "", "host is not answering") if argv[2:4] == ["session", "archive"] else self.mira(argv, env)

        code, out = self.run_main("accept", self.NAME, runner=down)
        self.assertNotEqual(code, 0)
        self.assertIn("host is not answering", out)
        self.assertIn("accept", out)
        self.assertIn(self.NAME, self.names())
        self.assertEqual(self.events(), [])
        self.assertEqual(self.run_main("accept", self.NAME)[0], 0)
        self.assertNotIn(self.NAME, self.names())

    def test_a_conversation_gone_from_mira_fails_and_says_how_to_drop_it(self):
        del self.mira.rows[self.KEY]
        code, out = self.run_main("accept", self.NAME)
        self.assertNotEqual(code, 0)
        self.assertIn("drop-session", out)
        self.assertIn(self.NAME, self.names())

    def test_only_registered_sub_sessions_are_touched(self):
        self.mira.add("claude:users-own", text="我的對話")
        for target in ("claude:users-own", "nobody", ""):
            with self.subTest(target=target):
                code, out = self.run_main("accept", target)
                self.assertNotEqual(code, 0)
                self.assertIn("sessions", out)
        self.assertEqual(self.mira.calls, [])

    def test_this_conversation_and_the_main_session_are_never_archived(self):
        self.add_session("main", "claude:main-1", role="coordinator")
        self.mira.add("claude:main-1", "running")
        code, out = self.run_main("accept", self.NAME, env={"MIRASIM_SESSION_KEY": self.KEY})
        self.assertNotEqual(code, 0)
        self.assertEqual(self.run_main("takeover", env={"MIRASIM_SESSION_KEY": self.REVIEWER_KEY})[0], 0)
        self.assertNotEqual(self.run_main("accept", self.REVIEWER, env={"MIRASIM_SESSION_KEY": ""})[0], 0)
        self.assertNotEqual(self.run_main("accept", "main")[0], 0)
        self.assertEqual((self.archived(), len(self.names())), ([], 3))

    def test_this_conversation_is_refused_when_the_settings_keep_it_too(self):
        before = self.state.read_text(encoding="utf-8")
        for lines in ("  auto_archive: false\n", "  auto_archive_keep:\n    - implementer\n"):
            self.settings(lines)
            for args in (["accept", self.NAME], ["accept", self.KEY], ["--dry-run", "accept", self.NAME]):
                with self.subTest(lines=lines, args=args):
                    code, out = self.run_main(*args, env={"MIRASIM_SESSION_KEY": self.KEY})
                    self.assertNotEqual(code, 0, out)
                    self.assertIn("目前這個對話", out)
                    self.assertEqual((self.state.read_text(encoding="utf-8"), self.events()), (before, []))

    def test_bad_settings_or_state_change_nothing(self):
        for lines in ("  auto_archive_keep:\n    - advizor\n", "  auto_archive: maybe\n"):
            self.settings(lines)
            for extra in ([], ["--platform=mira"]):
                with self.subTest(lines=lines, extra=extra):
                    code, out = self.run_main(*extra, "accept", self.NAME)
                    self.assertNotEqual(code, 0)
                    self.assertIn("runtime.auto_archive", out)
        self.settings("")
        good = self.state.read_text(encoding="utf-8")
        for text in (b"{", b"\xff\xfe", b"[]"):
            self.state.write_bytes(text)
            self.assertNotEqual(self.run_main("accept", self.NAME)[0], 0)
        self.state.unlink()
        self.assertNotEqual(self.run_main("accept", self.NAME)[0], 0)
        self.state.write_text(good, encoding="utf-8")
        self.assertEqual(self.mira.calls, [])
        self.assertEqual(self.names(), [self.NAME, self.REVIEWER])

    def test_dry_run_says_what_would_happen_and_changes_nothing(self):
        code, out = self.run_main("--dry-run", "accept", self.NAME)
        self.assertEqual(code, 0, out)
        self.assertIn("session archive", out)
        self.settings("  auto_archive: false\n")
        code, out = self.run_main("--dry-run", "accept", self.NAME)
        self.assertEqual(code, 0, out)
        self.assertIn("保留", out)
        self.assertEqual((self.mira.calls, self.events(), len(self.names())), ([], [], 2))

    def test_direct_archive_ignores_the_settings(self):
        self.settings("  auto_archive: false\n  auto_archive_keep:\n    - implementer\n")
        self.mira.rows[self.KEY]["runState"] = "running"
        self.assertEqual(self.run_main("archive", self.NAME)[0], 0)
        self.assertEqual(self.archived(), [self.KEY])

    def test_works_from_a_linked_worktree(self):
        tree = self.root / ".claude" / "worktrees" / "x"
        _git(self.root, "worktree", "add", "-q", str(tree), "-b", "feat/x")
        self.addCleanup(_git, self.root, "worktree", "remove", "--force", str(tree))
        (tree / ".yunstack").mkdir(exist_ok=True)
        (tree / ".yunstack" / "workflow.yaml").write_text("preset: personal-app\nruntime:\n  platform: mira\n", encoding="utf-8")
        code, out = self.run_main("--project", str(tree), "accept", self.NAME)
        self.assertEqual(code, 0, out)
        self.assertNotIn(self.NAME, self.names())


class AcceptCase(unittest.TestCase):
    STATE = {"milestone": {"name": "m", "base_commit": "abc", "usage_baseline": "x"},
             "mode": {"name": "default", "wake_at": None}, "assumptions": [],
             "specs": [{"id": "011-demo", "status": "active", "depends_on": []}],
             "sessions": [{"spec": "011-demo", "role": "implementer", "address": "impl-1", "branch": "feat/x"}],
             "questions": [], "decisions": [], "next_step": "x"}

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / ".yunstack").mkdir()
        (self.root / ".yunstack" / "state.json").write_text(json.dumps(self.STATE), encoding="utf-8")
        self.calls = []
        self.fail_at = None

    def run_main(self, platform, *args, runtime="", env=None):
        from contextlib import redirect_stdout
        from unittest import mock
        (self.root / ".yunstack" / "workflow.yaml").write_text(
            f"preset: personal-app\nruntime:\n  platform: {platform}\n{runtime}", encoding="utf-8")

        def runner(argv, env):
            self.calls.append(argv)
            if argv[:2] == ["hc", "ls"]:
                return 0, json.dumps([{"id": "t1", "name": "impl-1", "state": "live"}]), ""
            return (3, "", "daemon is down") if argv[1] == self.fail_at else (0, "", "")

        out = io.StringIO()
        with redirect_stdout(out), mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "", **(env or {})}):
            code = main(["--project", str(self.root), *args], runner=runner)
        return code, out.getvalue()

    def names(self):
        from tools.state_store import read_state
        return [s["address"] for s in read_state(self.root)[0]["sessions"]]

    def events(self):
        from tools.state_ctl import read_timeline_events
        return [e["event"] for e in read_timeline_events(self.root)]


class TestAcceptOnOtherPlatforms(AcceptCase):
    def test_herdr_labels_then_stops_the_terminal(self):
        code, out = self.run_main("herdr", "accept", "impl-1")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.calls[1:], [["hc", "label", "t1", "archived=1"], ["hc", "kill", "t1"]])
        self.assertEqual((self.names(), self.events()), ([], ["implement_end"]))

    def test_herdr_kept_session_is_not_stopped_and_its_end_is_recorded(self):
        for runtime in ("  auto_archive: false\n", "  auto_archive_keep: [implementer]\n"):
            with self.subTest(runtime=runtime):
                self.setUp()
                code, out = self.run_main("herdr", "accept", "impl-1", runtime=runtime)
                self.assertEqual(code, 0, out)
                self.assertEqual((self.calls, self.names(), self.events()), ([], [], ["implement_end"]))

    def test_herdr_failure_keeps_the_session(self):
        for verb in ("label", "kill"):
            with self.subTest(verb=verb):
                self.fail_at = verb
                code, out = self.run_main("herdr", "accept", "impl-1")
                self.assertNotEqual(code, 0)
                self.assertIn("daemon is down", out)
                self.assertIn("[FAIL]", out)
                self.assertEqual((self.names(), self.events()), (["impl-1"], []))

    def test_herdr_never_stops_its_own_terminal(self):
        for runtime in ("", "  auto_archive: false\n", "  auto_archive_keep: [implementer]\n"):
            for hc_address in (None, "t1"):  # only a session opened on another machine has hc_address written
                with self.subTest(runtime=runtime, hc_address=hc_address):
                    self.setUp()
                    if hc_address:
                        state = json.loads(json.dumps(self.STATE))
                        state["sessions"][0]["hc_address"] = hc_address
                        (self.root / ".yunstack" / "state.json").write_text(json.dumps(state), encoding="utf-8")
                    code, out = self.run_main("herdr", "accept", "impl-1", runtime=runtime, env={"HC_TERMINAL_ID": "t1"})
                    self.assertNotEqual(code, 0, out)
                    self.assertEqual([c for c in self.calls if c[1] != "ls"], [])
                    self.assertEqual((self.names(), self.events()), (["impl-1"], []))

    def test_subagent_only_drops_the_entry(self):
        for runtime in ("", "  auto_archive: false\n"):
            with self.subTest(runtime=runtime):
                self.setUp()
                code, out = self.run_main("subagent", "accept", "impl-1", runtime=runtime)
                self.assertEqual(code, 0, out)
                self.assertIn("沒有對話可封存", out)
                self.assertEqual((self.calls, self.names()), ([], []))

    def test_none_has_no_sub_session_and_still_exits_0(self):
        code, out = self.run_main("none", "accept", "impl-1")
        self.assertEqual(code, 0, out)
        self.assertIn("沒有子 session", out)
        self.assertEqual(self.calls, [])

    def test_accept_needs_an_address(self):
        from contextlib import redirect_stderr
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.run_main("mira", "accept")


class TestMiraOldMainArchivesItself(MiraCase):
    """takeover <new address>, run in the old main session: once the new one reported, the old one leaves the list."""
    OLD, NEW = "claude:old-main", "claude:new-1"

    def setUp(self):
        super().setUp()
        self.mira.add(self.OLD, "running")
        self.mira.add(self.NEW, "running", spawnedFrom=self.OLD)
        self.assertEqual(self.run_main("takeover", env={"MIRASIM_SESSION_KEY": self.NEW})[0], 0)

    def wait(self, *args, runtime="", mine=None, runner=None):
        (self.root / ".yunstack" / "workflow.yaml").write_text(
            f"preset: personal-app\nruntime:\n  platform: mira\n{runtime}", encoding="utf-8")
        return self.run_main("takeover", self.NEW, *args, runner=runner,
                             env={"MIRASIM_SESSION_KEY": self.OLD if mine is None else mine})

    def archived(self):
        return [k for k, row in self.mira.rows.items() if row.get("archived")]

    def test_confirmed_takeover_archives_the_old_one_without_stopping_this_command(self):
        code, out = self.wait("--timeout", "900")
        self.assertEqual(code, 0, out)
        self.assertIn("可以退出", out)
        self.assertEqual(self.archived(), [self.OLD])
        self.assertNotIn("stop", self.mira.verbs())  # stopping its own turn would end this command before it archives
        self.assertEqual(self.wait()[0], 0)  # archived already: still a success
        self.assertEqual(self.mira.verbs().count("session archive"), 1)

    def test_switched_off_or_coordinator_kept_stays(self):
        for runtime, why in (("  auto_archive: false\n", "runtime.auto_archive 是 false"),
                             ("  auto_archive_keep: [coordinator]\n", "coordinator")):
            with self.subTest(runtime=runtime):
                code, out = self.wait(runtime=runtime)
                self.assertEqual(code, 0, out)
                self.assertIn(why, out)
                self.assertEqual(self.archived(), [])

    def test_unconfirmed_takeover_archives_nothing_and_says_why(self):
        data = self.read_state()
        data["coordinator"]["mira_address"] = "claude:someone"
        from tools.state_store import write_runtime
        write_runtime(self.root, data)
        for name, row, why in (("timeout", dict(state="running"), "還沒回報"), ("cut off", dict(error="limit"), "limit")):
            with self.subTest(name):
                self.mira.add(self.NEW, spawnedFrom=self.OLD, **row)
                code, out = self.wait("--timeout", "20")
                self.assertNotEqual(code, 0)
                self.assertIn(why, out)
                self.assertIn("沒封存", out)
                self.assertEqual(self.archived(), [])

    def test_a_conversation_that_did_not_open_the_new_one_is_never_archived(self):
        self.mira.add("claude:users-own", text="我的對話")
        for mine, row in (("claude:users-own", self.OLD), ("", self.OLD), (self.OLD, None), (self.NEW, self.OLD)):
            with self.subTest(mine=mine, opened_by=row):
                self.mira.add(self.NEW, "running", **({"spawnedFrom": row} if row else {}))
                code, out = self.wait(mine=mine)
                self.assertEqual(code, 0, out)
                self.assertIn("沒封存", out)
                self.assertIn("認不出", out)
                self.assertEqual(self.archived(), [])

    def test_failed_archive_is_non_zero_names_the_command_and_the_takeover_stands(self):
        def down(argv, env=None):
            return (1, "", "host is not answering") if argv[2:4] == ["session", "archive"] else self.mira(argv, env)

        code, out = self.wait(runner=down)
        self.assertNotEqual(code, 0)
        self.assertIn("host is not answering", out)
        self.assertIn(f"archive {self.OLD}", out)
        self.assertIn("已接管", out)
        self.assertEqual(self.archived(), [])
        self.assertEqual(self.read_state()["coordinator"]["mira_address"], self.NEW)

    def test_bad_settings_archive_nothing(self):
        code, out = self.wait(runtime="  auto_archive_keep: [advizor]\n")
        self.assertNotEqual(code, 0)
        self.assertIn("advizor", out)
        self.assertEqual(self.archived(), [])

    def test_dry_run_says_it_would_archive(self):
        code, out = self.run_main("--dry-run", "takeover", self.NEW, env={"MIRASIM_SESSION_KEY": self.OLD})
        self.assertEqual(code, 0, out)
        self.assertIn("封存", out)
        self.assertEqual(self.archived(), [])


class TestOldMainOnOtherPlatforms(unittest.TestCase):
    def call(self, platform, answer, runtime="", mine="t1t1", fail_at=None):
        from contextlib import redirect_stdout
        from unittest import mock
        calls = []

        def runner(argv, env):
            calls.append(argv)
            if argv[1] == "get":
                return 0, json.dumps(answer), ""
            if argv[1] == fail_at:
                return 3, "", "daemon is down"
            return 0, "[]" if argv[1] == "ls" else "", ""

        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".yunstack").mkdir()
            (Path(tmp) / ".yunstack" / "workflow.yaml").write_text(
                f"preset: personal-app\nruntime:\n  platform: {platform}\n{runtime}", encoding="utf-8")
            out = io.StringIO()
            with redirect_stdout(out), mock.patch.dict(os.environ, {"HC_TERMINAL_ID": mine}):
                code = main(["--project", tmp, "takeover", "t1t2"], runner=runner)
        return code, out.getvalue(), [c for c in calls if c[1] in ("label", "kill")]

    TAKEN = {"address": "t1t2", "state": "live", "labels": {"takeover": "1"}, "parent": "t1t1"}

    def test_herdr_labels_and_stops_the_old_terminal_after_the_report(self):
        code, out, calls = self.call("herdr", self.TAKEN)
        self.assertEqual(code, 0, out)
        self.assertEqual(calls, [["hc", "label", "t1t1", "archived=1"], ["hc", "kill", "t1t1"]])

    def test_herdr_keeps_it_when_off_kept_unconfirmed_or_unknown(self):
        cases = [("off", self.TAKEN, "  auto_archive: false\n", "t1t1", 0, "auto_archive"),
                 ("kept", self.TAKEN, "  auto_archive_keep: [coordinator]\n", "t1t1", 0, "coordinator"),
                 ("not reported", {**self.TAKEN, "labels": {}}, "", "t1t1", 1, "沒封存"),
                 ("ended", {**self.TAKEN, "state": "finished"}, "", "t1t1", 1, "沒封存"),
                 ("opened by someone else", {**self.TAKEN, "parent": "t9"}, "", "t1t1", 0, "認不出"),
                 ("no parent", {**self.TAKEN, "parent": None}, "", "t1t1", 0, "認不出"),
                 ("not in a terminal", self.TAKEN, "", "", 0, "認不出")]
        for name, answer, runtime, mine, want, text in cases:
            with self.subTest(name):
                code, out, calls = self.call("herdr", answer, runtime, mine)
                self.assertEqual((code, calls), (want, []), out)
                self.assertIn(text, out)

    def test_herdr_failure_is_non_zero_and_names_the_command(self):
        for verb in ("label", "kill"):
            with self.subTest(verb=verb):
                code, out, _ = self.call("herdr", self.TAKEN, fail_at=verb)
                self.assertNotEqual(code, 0)
                self.assertIn("daemon is down", out)
                self.assertIn("archive t1t1", out)

    def test_subagent_and_none_cannot_archive_the_main_conversation(self):
        for platform in ("subagent", "none"):
            with self.subTest(platform=platform):
                code, out, calls = self.call(platform, {})
                self.assertEqual((code, calls), (0, []), out)
                self.assertIn("封存不了", out)


class TestMiraBadAnswers(MiraCase):
    """Every answer read from Mira: a wrong type is a [FAIL] with a non-zero exit, never a crash or a success."""

    def answering(self, verb, answer):
        def runner(argv, env=None):
            if " ".join(argv[2:4]).startswith(verb):
                return 0, json.dumps(answer), ""
            return self.mira(argv, env)
        return runner

    def check(self, cases, state, actions):
        for verb, answers in cases.items():
            for answer in answers:
                for args in actions:
                    with self.subTest(verb=verb, answer=answer, action=args[0]):
                        self.mira.add(self.KEY, state, text="== 任務完成 ==")
                        code, out = self.run_main(*args, runner=self.answering(verb, answer))
                        self.assertNotEqual(code, 0, out)
                        self.assertIn("[FAIL]", out)
                        self.assertIn("非預期格式", out)

    LOOKS = (["read", NAME := "implementer-001-login"], ["wait_done", NAME, "--timeout", "5"],
             ["wait_any", "--bg", "--timeout", "5"], ["takeover", "claude:aaa-1", "--timeout", "5"])

    def test_running_conversation(self):
        self.check({"watch": [[], "x", None, 3, {}, {"final": "bad"}, {"final": []}, {"final": {"interactions": "p"}},
                              {"final": {"interactions": {}}}, {"final": {"text": 5}}]}, "running", self.LOOKS)

    def test_settled_conversation(self):
        turn = {"phase": "done", "text": "== 任務完成 ==", "taskId": "t", "error": None, "incomplete": False}
        self.check({"history": [[], "x", None, {}, {"turns": None}, {"turns": {}}, {"turns": ["x"]},
                                *({"turns": [{**turn, **bad}]} for bad in (
                                    {"text": 5}, {"text": []}, {"error": {"m": 1}}, {"error": False},
                                    {"incomplete": "no"}, {"taskId": 7}))]}, "completed", self.LOOKS)

    def test_session_rows(self):
        row = {"sessionKey": self.KEY, "runState": "completed"}
        bad = [{}, "x", None, ["x"], [None], *([{**row, **b}] for b in (
            {"runState": None}, {"runState": 1}, {"archived": "no"}, {"backgroundJobs": {}}, {"backgroundJobs": "x"},
            {"backgroundJobs": ["x"]}, {"backgroundJobs": [{"status": 1}]}))]
        self.check({"sessions": bad}, "completed", self.LOOKS)
        self.check({"sessions": [{}, "x", None, ["x"], [{**row, "archived": "no"}], [{**row, "runState": 1}]]}, "completed",
                   (["send", self.NAME, "hi"], ["archive", self.NAME], ["broadcast", "hi"]))

    def test_prompt_send_stop_and_archive(self):
        started = [[], "x", None, {}, {"sessionKey": []}, {"sessionKey": self.KEY, "error": {"m": 1}},
                   {"sessionKey": self.KEY, "incomplete": "no"}]
        self.check({"send": started}, "completed", (["send", self.NAME, "hi"], ["broadcast", "hi"]))
        self.check({"prompt": started}, "completed", (
            ["spawn", "--role", "implementer", "--task", "task.md", "--worktree", str(self.root), "--name", "impl-9"],
            ["rotate"]))
        self.check({"stop": [[], None, {}, {"stopped": 1}], "session archive": [[], None, {}, {"archived": "yes"}]},
                   "running", (["archive", self.NAME],))

    def test_a_running_conversation_without_a_snapshot_yet_is_still_running(self):
        self.mira.add(self.KEY, "running")
        code, out = self.run_main("read", self.NAME, runner=self.answering("watch", {"final": None}))
        self.assertEqual(code, 0, out)
        self.assertIn("還在跑", out)


class TestSpawnHandoffWarning(TestSpawnRegisters):
    """After one delivered spec without a handoff, spawning an implementer or spec_writer warns and names the
 handoff command, but still spawns with the same exit code; other roles and a reset counter stay quiet."""

    def spawn_role(self, role, delivered):
        data = json.loads(self.state.read_text(encoding="utf-8"))
        data["milestone"]["delivered_since_handoff"] = delivered
        data["milestone"]["handoff_done_specs"] = []
        self.state.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        self.ran = []
        out = io.StringIO()
        runner = lambda argv, env: self.ran.append(argv) or (0, "", "")
        from contextlib import redirect_stdout
        with redirect_stdout(out):
            code = main(["--project", str(self.root), "--platform", "herdr", "spawn", "--role", role,
                         "--task", ".tmp/task.md", "--worktree", str(self.root), "--name", f"{role[:10]}-x"],
                        runner=runner)
        return code, out.getvalue()

    def test_implementer_and_spec_writer_warn_but_still_spawn(self):
        for role in ("implementer", "spec_writer"):
            with self.subTest(role=role):
                code, out = self.spawn_role(role, 1)
                self.assertEqual(code, 0, out)
                self.assertIn("[WARN]", out)
                self.assertIn("state_ctl.py handoff", out)
                self.assertTrue(self.ran, out)
                self.assertIn(f"{role[:10]}-x", [s["address"] for s in self.sessions()])

    def test_quiet_after_handoff_and_for_other_roles(self):
        for role, delivered in (("implementer", 0), ("spec_writer", 0), ("reviewer_bugs", 3)):
            with self.subTest(role=role, delivered=delivered):
                code, out = self.spawn_role(role, delivered)
                self.assertEqual(code, 0, out)
                self.assertNotIn("state_ctl.py handoff", out)
                self.assertTrue(self.ran, out)


class TestConcurrentDispatch(SpawnCase):
    """021: spawns, accept, seen turns and a takeover at the same moment in real processes all keep their change."""

    SPAWN = ("from tools.platform_ctl import main\n"
             "buf = io.StringIO()\n"
             "with contextlib.redirect_stdout(buf):\n"
             "    code = main(['--project', str(root), '--platform', 'herdr', 'spawn', '--role', 'implementer',\n"
             "                 '--task', '.tmp/task.md', '--worktree', str(root), '--name', NAME],\n"
             "                runner=lambda argv, env: (0, '', ''))\n"
             "out = buf.getvalue()")

    def test_spawns_at_once_all_stay_registered(self):
        from tests.test_state_store import run_together
        before = [s["address"] for s in self.sessions()]
        names = [f"impl-{i}" for i in range(6)]
        results = run_together(self.root, [self.SPAWN.replace("NAME", repr(n)) for n in names])
        self.assertTrue(all("已登記" in r["out"] for r in results), results)
        self.assertEqual(sorted(s["address"] for s in self.sessions()), sorted(before + names))

    def test_register_accept_seen_and_takeover_at_once_all_stay(self):
        from tests.test_state_store import run_together
        from tools.state_store import read_state, write_runtime
        data = read_state(self.root)[0]
        data["sessions"].append({"spec": "001-login", "role": "reviewer_bugs", "address": "watch-1",
                                 "branch": "feat/001-login", "mira_address": "claude:w-1"})
        write_runtime(self.root, data)
        gone = data["sessions"][0]["address"]
        names = [f"impl-{i}" for i in range(4)]
        bodies = [self.SPAWN.replace("NAME", repr(n)) for n in names]
        bodies.append("from tools.platform_ctl import main\n"
                      "buf = io.StringIO()\n"
                      "with contextlib.redirect_stdout(buf):\n"
                      f"    main(['--project', str(root), '--platform', 'subagent', 'accept', {gone!r}])\n"
                      "out = buf.getvalue()")
        bodies.append("from tools import platform_ctl\n"
                      "platform_ctl._mark_seen(root, {'claude:w-1': 'turn-9'})\nout = 'seen'")
        bodies.append("from tools import platform_ctl\n"
                      "platform_ctl._update_state(root, lambda d: d.update(coordinator={'mira_address': 'claude:new',"
                      " 'taken_over_at': 't'}))\nout = 'took over'")
        results = run_together(self.root, bodies)
        self.assertIn("驗收通過", results[4]["out"], results)
        now = read_state(self.root)[0]
        addresses = [s["address"] for s in now["sessions"]]
        self.assertNotIn(gone, addresses)
        self.assertTrue(set(names) | {"watch-1"} <= set(addresses), addresses)
        self.assertEqual(next(s for s in now["sessions"] if s["address"] == "watch-1").get("mira_seen"), "turn-9")
        self.assertEqual(now["coordinator"]["mira_address"], "claude:new")

    def test_a_lock_that_never_frees_leaves_the_spawn_done_but_unregistered(self):
        from unittest import mock
        from tests.test_state_store import hold_lock, stop
        from tools import state_store
        holder = hold_lock(self.root)
        try:
            with mock.patch.object(state_store, "LOCK_TIMEOUT", 0.3):
                code, out = self.spawn("--name", "impl-9")
        finally:
            stop(holder)  # before tearDown: Windows cannot delete a lock file another process holds
        self.assertEqual((code, len(self.ran)), (0, 1), out)  # the session was opened: not a failed spawn
        self.assertIn("沒登記 impl-9", out)
        self.assertIn("輪不到", out)  # why
        self.assertIn("runtime.json", out)  # where to add it by hand
        self.assertNotIn("已登記", out)
        from tools.platform_ctl import register_session
        with mock.patch.object(state_store, "LOCK_TIMEOUT", 0.3):
            holder = hold_lock(self.root)
            try:
                out = register_session(self.root, "impl-m", "implementer", str(self.root), None, None,
                                       mira_address="claude:m-1")
            finally:
                stop(holder)
        self.assertIn("mira_address claude:m-1", out)  # what accept needs to find it later


class TestSpawnNeedsState(SpawnCase):
    """021: on platforms that register (herdr, mira) a spawn without a readable state.json opens nothing."""

    def check_refused(self, content, platform):
        if content is None:
            self.state.unlink(missing_ok=True)
        else:
            self.state.write_text(content, encoding="utf-8")
        self.ran.clear()
        mira = FakeMira()
        out = io.StringIO()
        from contextlib import redirect_stdout
        with redirect_stdout(out):
            code = main(["--project", str(self.root), "--platform", platform, "spawn", "--role", "implementer",
                         "--task", ".tmp/task.md", "--worktree", str(self.root), "--name", "impl-002"],
                        runner=lambda argv, env=None, stdin_text=None: self.ran.append(argv) or mira(argv)
                        if platform == "mira" else self.ran.append(argv) or (0, "", ""))
        out = out.getvalue()
        self.assertNotEqual(code, 0, out)
        self.assertEqual(self.ran, [], out)
        self.assertIn("[FAIL]", out)
        self.assertIn("沒開", out)
        self.assertNotIn("Traceback", out)
        return out

    def test_missing_state_names_the_init_command(self):
        for platform in ("herdr", "mira"):
            with self.subTest(platform=platform):
                out = self.check_refused(None, platform)
                self.assertIn("state_ctl.py", out)
                self.assertIn(" init --project", out)
                self.assertFalse(self.state.exists())

    def test_broken_state_names_the_file_to_fix(self):
        for platform in ("herdr", "mira"):
            for content in ("{not json", "[]", json.dumps({"specs": 5})):
                with self.subTest(platform=platform, content=content):
                    out = self.check_refused(content, platform)
                    self.assertIn("state.json", out)
                    self.assertEqual(self.state.read_text(encoding="utf-8"), content)

    def test_broken_runtime_names_that_file(self):
        from tools.state_store import runtime_path
        runtime = runtime_path(self.root)
        runtime.parent.mkdir(parents=True, exist_ok=True)
        runtime.write_text("{half", encoding="utf-8")
        out = self.check_refused(self.state.read_text(encoding="utf-8"), "herdr")
        self.assertIn("runtime.json", out)

    def test_preview_warns_and_other_platforms_are_not_blocked(self):
        self.state.unlink()
        from contextlib import redirect_stdout
        for args, want in ((["--platform", "subagent", "spawn"], 0), (["--platform", "herdr", "--dry-run", "spawn"], 0),
                           (["--platform", "mira", "--dry-run", "spawn"], 0)):
            with self.subTest(args=args):
                out = io.StringIO()
                with redirect_stdout(out):
                    code = main(["--project", str(self.root), *args, "--role", "implementer", "--task", ".tmp/task.md",
                                 "--worktree", str(self.root)], runner=lambda argv, env: (0, "", ""))
                self.assertEqual(code, want, out.getvalue())
                if "--dry-run" in args:  # the preview opens nothing but says the real run would refuse
                    self.assertIn("正式執行會拒絕", out.getvalue())


class TestAcceptPreviewMatches(AcceptCase):
    """021: `--dry-run accept` names the same target and refuses for the same reason as accept,
 and only looks things up."""

    def test_preview_names_the_terminal_accept_archives(self):
        code, preview = self.run_main("herdr", "--dry-run", "accept", "impl-1")
        self.assertEqual(code, 0, preview)
        self.assertIn("hc label t1 archived=1", preview)
        self.assertIn("hc kill t1", preview)
        self.assertEqual([c[:2] for c in self.calls], [["hc", "ls"]])  # a lookup only
        self.assertEqual((self.names(), self.events()), (["impl-1"], []))
        self.calls.clear()
        code, out = self.run_main("herdr", "accept", "impl-1")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.calls[1:], [["hc", "label", "t1", "archived=1"], ["hc", "kill", "t1"]])

    def test_preview_refuses_this_very_terminal_like_accept(self):
        for runtime in ("", "  auto_archive: false\n"):
            with self.subTest(runtime=runtime):
                self.setUp()
                env = {"HC_TERMINAL_ID": "t1"}
                code, preview = self.run_main("herdr", "--dry-run", "accept", "impl-1", runtime=runtime, env=env)
                code2, real = self.run_main("herdr", "accept", "impl-1", runtime=runtime, env=env)
                self.assertNotEqual(code, 0, preview)
                self.assertNotEqual(code2, 0, real)
                self.assertIn("不封存", preview)
                self.assertEqual(preview, real)
                self.assertEqual([c for c in self.calls if c[1] != "ls"], [])
                self.assertEqual((self.names(), self.events()), (["impl-1"], []))


if __name__ == "__main__":
    unittest.main()
