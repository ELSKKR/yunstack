import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from tests.test_workflow_config import VALID_ROLES, roles_yaml
from tools.platform_ctl import load_engine, plan_spawn

REPO = Path(__file__).resolve().parent.parent
EXTRA = REPO / "extras" / "multi-account"
sys.path.insert(0, str(EXTRA))
import multi_account as ma  # noqa: E402

NOW = 1_800_000_000.0
DAY = 86400
CLAUDE = load_engine("claude")
IMPL = {"engine": "claude", "model": "opus", "effort": "medium"}
CHILD_VARS = ("CLAUDECODE", "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_SESSION_ID",
              "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN")
PROMPT = "請讀 specs/001-a/task.md 這份任務單並照做。"


def limits(five, week, week_left_days=3.5, five_left=3600, now=NOW):
    return {"five_hour": {"used_percentage": five, "resets_at": now + five_left},
            "seven_day": {"used_percentage": week, "resets_at": now + week_left_days * DAY}}


def account(name, threshold=80):
    return {"id": name, "config_dir": None, "threshold": threshold}


def rows(*pairs):
    return [ma.evaluate(account(name), reading, NOW) for name, reading in pairs]


def write_reading(folder, name, reading):
    folder.mkdir(parents=True, exist_ok=True)
    record = {"account": name, "written_at": int(time.time()), "rate_limits": reading}
    (folder / f"{name}.json").write_text(json.dumps(record), encoding="utf-8")


def accounts_yaml(usage_dir, thresholds=(("acc1", 80), ("acc2", 80), ("acc3", 80))):
    lines = [f"readings_dir: {Path(usage_dir).as_posix()}", "accounts:"]
    for name, threshold in thresholds:
        lines += [f"  {name}:", f"    config_dir: ~/.claude-{name}", f"    five_hour_threshold: {threshold}"]
    return "\n".join(lines) + "\n"


class TestEvaluate(unittest.TestCase):
    def test_pace_is_week_used_minus_share_of_week_gone(self):
        row = ma.evaluate(account("a"), limits(10, 60, week_left_days=3.5), NOW)
        self.assertEqual(row["status"], ma.USABLE)
        self.assertAlmostEqual(row["pace"], 10.0)

    def test_five_hour_at_threshold_is_not_usable(self):
        self.assertEqual(ma.evaluate(account("a", 80), limits(80, 10), NOW)["status"], ma.AT_THRESHOLD)
        self.assertEqual(ma.evaluate(account("a", 80), limits(79.9, 10), NOW)["status"], ma.USABLE)

    def test_full_week_is_not_usable(self):
        self.assertEqual(ma.evaluate(account("a"), limits(0, 100), NOW)["status"], ma.WEEK_FULL)

    def test_expired_five_hour_window_counts_as_zero(self):
        row = ma.evaluate(account("a"), limits(95, 10, five_left=-1), NOW)
        self.assertEqual(row["status"], ma.USABLE)
        self.assertEqual(row["five"], 0)

    def test_expired_week_window_rolls_to_the_next_week(self):
        row = ma.evaluate(account("a"), limits(0, 90, week_left_days=-1), NOW)
        self.assertEqual(row["week"], 0)
        self.assertAlmostEqual(row["pace"], -100 / 7)

    def test_missing_or_broken_reading_is_not_counted(self):
        for reading in (None, {"five_hour": {"used_percentage": 1}}, {"five_hour": "x", "seven_day": {}}):
            row = ma.evaluate(account("a"), reading, NOW)
            self.assertEqual(row["status"], ma.NOT_COUNTED, reading)
            self.assertIsNone(row["pace"])


class TestChoose(unittest.TestCase):
    def test_picks_the_slowest_week_among_usable(self):
        best, text = ma.choose(rows(("acc1", limits(10, 70)), ("acc2", limits(10, 40)), ("acc3", limits(10, 55))))
        self.assertEqual(best["id"], "acc2")
        self.assertIn("acc2", text)
        self.assertIn("週用量進度最慢", text)

    def test_skips_account_at_threshold_even_if_slowest(self):
        best, _ = ma.choose(rows(("acc1", limits(10, 70)), ("acc2", limits(90, 5)), ("acc3", limits(10, 55))))
        self.assertEqual(best["id"], "acc3")

    def test_all_at_threshold_stops_and_says_why(self):
        best, text = ma.choose(rows(("acc1", limits(85, 70)), ("acc2", limits(90, 5, five_left=600)),
                                    ("acc3", limits(0, 100))))
        self.assertIsNone(best)
        self.assertTrue(text.startswith("停派"), text)
        for part in ("acc1 5 小時 85%≥80%", "acc2 5 小時 90%≥80%", "acc3 週用量 100%"):
            self.assertIn(part, text)
        # The earliest refresh is acc2's 5-hour window, in the form state.json's mode.wake_at takes.
        self.assertIn(f"最早刷新時間 {ma.iso_time(NOW + 600)}", text)
        self.assertIn(f"acc3 週用量 100%，{ma.iso_time(NOW + 3.5 * DAY)} 刷新", text)
        self.assertNotIn("通知使用者", text)  # 2026-12-10: wake and carry on, do not wait for the user
        self.assertNotIn("等使用者", text)

    def test_stop_names_accounts_whose_refresh_time_is_unreadable(self):
        stopped = rows(("acc1", limits(85, 70)), ("acc2", limits(90, 5, five_left=600)))
        stopped[1]["resets_at"] = None
        _, text = ma.choose(stopped)
        self.assertIn("acc2 5 小時 90%≥80%，刷新時間讀不到", text)
        self.assertIn(f"最早刷新時間 {ma.iso_time(NOW + 3600)}", text)
        stopped[0]["resets_at"] = None
        _, text = ma.choose(stopped)
        self.assertIn("最早刷新時間讀不到", text)

    def test_tie_goes_to_config_order(self):
        best, _ = ma.choose(rows(("acc1", limits(10, 50)), ("acc2", limits(10, 50))))
        self.assertEqual(best["id"], "acc1")

    def test_not_counted_is_named_and_only_a_fallback(self):
        best, text = ma.choose(rows(("acc1", None), ("acc2", limits(10, 50))))
        self.assertEqual(best["id"], "acc2")
        self.assertIn(f"acc1 用量{ma.NOT_COUNTED}", text)
        best, text = ma.choose(rows(("acc1", limits(90, 50)), ("acc2", None)))
        self.assertEqual(best["id"], "acc2")
        self.assertIn(ma.NOT_COUNTED, text)


class TestConfig(unittest.TestCase):
    def load(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".yunstack" / "accounts.local.yaml"
            path.parent.mkdir()
            path.write_text(text, encoding="utf-8")
            return ma.load_config(path), Path(tmp)

    def test_loads_accounts_in_order_and_expands_paths(self):
        config, root = self.load("readings_dir: usage\naccounts:\n  b:\n    config_dir: ~/.claude-b\n"
                                 "    five_hour_threshold: 75.5\n  a:\n    five_hour_threshold: 80\n")
        self.assertEqual([a["id"] for a in config["accounts"]], ["b", "a"])
        self.assertEqual(config["accounts"][0]["config_dir"], str(Path("~/.claude-b").expanduser()))
        self.assertIsNone(config["accounts"][1]["config_dir"])
        self.assertEqual(config["accounts"][0]["threshold"], 75.5)
        self.assertEqual(config["readings_dir"], root / "usage")

    def test_shipped_example_is_valid(self):
        config = ma.load_config(EXTRA / "accounts.example.yaml")
        self.assertEqual([a["id"] for a in config["accounts"]], ["main", "acc2"])
        self.assertIsNone(config["accounts"][0]["config_dir"])

    def test_default_readings_dir_is_in_home(self):
        config, _ = self.load("accounts:\n  a:\n    five_hour_threshold: 80\n")
        self.assertEqual(config["readings_dir"], Path(ma.DEFAULT_READINGS_DIR).expanduser())

    def test_rejects_bad_config(self):
        cases = {
            "accounts: {}\n": "accounts",
            "accounts:\n  a/b:\n    five_hour_threshold: 80\n": "a/b",
            "accounts:\n  a:\n    five_hour_threshold: 0\n": "five_hour_threshold",
            "accounts:\n  a:\n    five_hour_threshold: 150\n": "five_hour_threshold",
            "accounts:\n  a:\n    config_dir: x\n": "five_hour_threshold",
            "accounts:\n  a:\n    five_hour_threshold: 80\n    token: x\n": "token",
            "accounts:\n  a:\n    five_hour_threshold: 80\nextra: 1\n": "extra",
        }
        for text, field in cases.items():
            with self.assertRaises(ValueError, msg=text) as caught:
                self.load(text)
            self.assertIn(field, str(caught.exception), text)


class TestStatusline(unittest.TestCase):
    PAYLOAD = {"session_id": "s", "rate_limits": limits(12, 63)}

    def test_writes_reading_and_prints_short_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            line = ma.write_reading(json.dumps(self.PAYLOAD), "acc2", Path(tmp) / "usage")
            record = json.loads((Path(tmp) / "usage" / "acc2.json").read_text(encoding="utf-8"))
        self.assertEqual(record["rate_limits"], self.PAYLOAD["rate_limits"])
        self.assertEqual(record["account"], "acc2")
        self.assertNotIn("session_id", record)
        self.assertIn("5h 12%", line)
        self.assertIn("63%", line)

    def test_payload_without_usage_keeps_the_last_reading(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            ma.write_reading(json.dumps(self.PAYLOAD), "acc2", folder)
            for text in (json.dumps({"session_id": "s"}), "not json", "[]"):
                self.assertIn(ma.NOT_COUNTED, ma.write_reading(text, "acc2", folder))
            record = json.loads((folder / "acc2.json").read_text(encoding="utf-8"))
        self.assertEqual(record["rate_limits"], self.PAYLOAD["rate_limits"])

    def test_cli_reads_stdin_and_rejects_unsafe_account_names(self):
        script = str(EXTRA / "multi_account.py")
        with tempfile.TemporaryDirectory() as tmp:
            ok = subprocess.run([sys.executable, script, "statusline", "--account", "acc2", "--dir", tmp],
                                input=json.dumps(self.PAYLOAD), capture_output=True, text=True, encoding="utf-8")
            bad = subprocess.run([sys.executable, script, "statusline", "--account", "../x", "--dir", tmp],
                                 input=json.dumps(self.PAYLOAD), capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertTrue((Path(tmp) / "acc2.json").is_file())
        self.assertNotEqual(bad.returncode, 0)


class TestPickCli(unittest.TestCase):
    def run_pick(self, readings):
        with tempfile.TemporaryDirectory() as tmp:
            usage = Path(tmp) / "usage"
            for name, reading in readings.items():
                write_reading(usage, name, reading)
            config = Path(tmp) / "accounts.local.yaml"
            config.write_text(accounts_yaml(usage), encoding="utf-8")
            return subprocess.run([sys.executable, str(EXTRA / "multi_account.py"), "pick", "--config", str(config)],
                                  capture_output=True, text=True, encoding="utf-8")

    def test_pick_prints_table_and_choice(self):
        now = time.time()
        result = self.run_pick({"acc1": limits(10, 70, now=now), "acc2": limits(10, 40, now=now)})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("選 acc2", result.stdout)
        self.assertIn(ma.NOT_COUNTED, result.stdout)  # acc3 has no reading

    def test_all_at_threshold_exits_1(self):
        now = time.time()
        result = self.run_pick({name: limits(90, 10, now=now) for name in ("acc1", "acc2", "acc3")})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("停派", result.stdout)


class TestLaunchArgv(unittest.TestCase):
    def test_windows_uses_powershell_launcher(self):
        argv = ma.launch_argv("D:/acc2", ["claude", "--model", "opus"], windows=True)
        self.assertEqual(argv[0], "powershell")
        self.assertTrue(argv[argv.index("-File") + 1].endswith("launch.ps1"))
        self.assertEqual(argv[-5:], ["-ConfigDir", "D:/acc2", "claude", "--model", "opus"])
        self.assertNotIn("-ConfigDir", ma.launch_argv(None, ["claude"], windows=True))

    def test_posix_uses_bash_launcher(self):
        argv = ma.launch_argv("/acc2", ["claude"], windows=False)
        self.assertEqual(argv[0], "bash")
        self.assertTrue(argv[1].endswith("launch.sh"))
        self.assertEqual(argv[2:], ["--config-dir", "/acc2", "--", "claude"])
        self.assertEqual(ma.launch_argv(None, ["claude"], windows=False)[2:], ["--", "claude"])


DUMP = "import json, os, sys\nkeys = sys.argv[2].split(',')\n" \
       "json.dump({'env': {k: os.environ.get(k) for k in keys}, 'argv': sys.argv[3:]}, " \
       "open(sys.argv[1], 'w', encoding='utf-8'), ensure_ascii=False)\n"


class LauncherCase:
    """Runs a real launcher with a child-session environment and a Python stand-in for claude."""
    shell: list[str]
    config_flag: str
    end_flag: list[str]
    dry_flag: str

    def run_launcher(self, config_dir, *, dry_run=False, extra_args=()):
        tmp = Path(self.tmp.name)
        (tmp / "dump.py").write_text(DUMP, encoding="utf-8")
        out = tmp / "out.json"
        env = {**os.environ, **{k: "1" for k in CHILD_VARS}, "CLAUDE_CONFIG_DIR": "old"}
        args = [*self.shell]
        if dry_run:
            args.append(self.dry_flag)
        if config_dir:
            args += [self.config_flag, config_dir]
        args += [*self.end_flag, sys.executable, str(tmp / "dump.py"), str(out),
                 ",".join((*CHILD_VARS, "CLAUDE_CONFIG_DIR")), "--model", "opus", PROMPT, *extra_args]
        result = subprocess.run(args, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
        data = json.loads(out.read_text(encoding="utf-8")) if out.exists() else None
        return result, data

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_sets_config_dir_clears_child_vars_and_keeps_args(self):
        result, data = self.run_launcher("new-dir")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(data["env"]["CLAUDE_CONFIG_DIR"], "new-dir")
        self.assertEqual([data["env"][k] for k in CHILD_VARS], [None] * len(CHILD_VARS))
        self.assertEqual(data["argv"], ["--model", "opus", PROMPT])

    def test_default_account_unsets_config_dir(self):
        result, data = self.run_launcher(None)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIsNone(data["env"]["CLAUDE_CONFIG_DIR"])

    def test_dry_run_prints_and_runs_nothing(self):
        result, data = self.run_launcher("new-dir", dry_run=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIsNone(data)
        self.assertIn("CLAUDE_CONFIG_DIR=new-dir", result.stdout)
        self.assertIn("CLAUDECODE", result.stdout)
        self.assertIn("--model opus", result.stdout)
        self.assertIn("清除", result.stdout)


@unittest.skipUnless(os.name == "nt" and shutil.which("powershell"), "needs Windows PowerShell")
class TestLaunchPs1(LauncherCase, unittest.TestCase):
    shell = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(EXTRA / "launch.ps1")]
    config_flag, end_flag, dry_flag = "-ConfigDir", [], "-DryRun"

    def test_refuses_double_quotes_that_powershell_5_would_mangle(self):
        result, data = self.run_launcher("new-dir", extra_args=['say "hi"'])
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIsNone(data)


BASH = shutil.which("bash")  # full path: on Windows a bare "bash" may start the WSL stub in System32


@unittest.skipUnless(BASH and "system32" not in BASH.lower(), "needs bash (not the WSL stub)")
class TestLaunchSh(LauncherCase, unittest.TestCase):
    shell = [BASH or "bash", (EXTRA / "launch.sh").as_posix()]
    config_flag, end_flag, dry_flag = "--config-dir", ["--"], "--dry-run"


class TestSpawnHook(unittest.TestCase):
    def test_plan_spawn_wraps_claude_with_the_account_launcher(self):
        chosen = {"id": "acc2", "prefix": ["launcher", "-ConfigDir", "d"], "note": "多帳號：選 acc2"}
        steps = plan_spawn("herdr", "implementer", IMPL, CLAUDE, "specs/001-a/task.md", "w", account=chosen)
        self.assertEqual(steps[0], ("note", "多帳號：選 acc2"))
        (argv,) = [payload for kind, payload in steps if kind == "run"]
        command = argv[argv.index("--") + 1:]
        self.assertEqual(command[:4], ["launcher", "-ConfigDir", "d", "claude"])
        self.assertIn("account=acc2", argv)

    def project(self, tmp, readings=None, platform="herdr"):
        root = Path(tmp)
        (root / ".yunstack").mkdir()
        (root / ".yunstack" / "workflow.yaml").write_text(
            f"preset: personal-app\nruntime:\n  platform: {platform}\n", encoding="utf-8")
        (root / ".yunstack" / "roles.yaml").write_text(roles_yaml(VALID_ROLES), encoding="utf-8")
        if readings is not None:
            for name, reading in readings.items():
                write_reading(root / "usage", name, reading)
            (root / ".yunstack" / "accounts.local.yaml").write_text(accounts_yaml(root / "usage"), encoding="utf-8")
        return root

    def spawn(self, root, role="implementer"):
        task = Path(root) / "specs" / "001-a" / "task.md"  # spawn reads the task file first
        task.parent.mkdir(parents=True, exist_ok=True)
        task.write_text("做事\n", encoding="utf-8")
        return subprocess.run(
            [sys.executable, str(REPO / "tools" / "platform_ctl.py"), "--project", str(root), "--dry-run",
             "spawn", "--role", role, "--task", "specs/001-a/task.md", "--worktree", "."],
            capture_output=True, text=True, encoding="utf-8", cwd=root,
        )

    def test_without_accounts_file_spawn_is_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.spawn(self.project(tmp))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("launch.", result.stdout)
        self.assertNotIn("account=", result.stdout)

    def test_with_accounts_file_spawn_uses_the_picked_account(self):
        now = time.time()
        with tempfile.TemporaryDirectory() as tmp:
            result = self.spawn(self.project(tmp, {"acc1": limits(90, 10, now=now), "acc2": limits(10, 40, now=now),
                                                   "acc3": limits(10, 60, now=now)}))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("選 acc2", result.stdout)
        self.assertIn("account=acc2", result.stdout)
        self.assertIn("launch.", result.stdout)
        self.assertIn(".claude-acc2", result.stdout)

    def test_all_accounts_at_threshold_stops_the_spawn(self):
        now = time.time()
        with tempfile.TemporaryDirectory() as tmp:
            result = self.spawn(self.project(tmp, {n: limits(90, 10, now=now) for n in ("acc1", "acc2", "acc3")}))
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("停派", result.stdout)
        self.assertNotIn("hc run", result.stdout)

    def test_non_claude_engine_and_subagent_platform_skip_accounts(self):
        now = time.time()
        readings = {n: limits(90, 10, now=now) for n in ("acc1", "acc2", "acc3")}
        with tempfile.TemporaryDirectory() as tmp:
            gemini = self.spawn(self.project(tmp, readings), role="reviewer_standards")
        with tempfile.TemporaryDirectory() as tmp:
            subagent = self.spawn(self.project(tmp, readings, platform="subagent"))
        for result in (gemini, subagent):
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertNotIn("停派", result.stdout)
            self.assertNotIn("account=", result.stdout)


class TestCompliance(unittest.TestCase):
    def test_readme_carries_the_tos_disclaimer(self):
        text = (EXTRA / "README.md").read_text(encoding="utf-8")
        for part in ("選配", "服務條款", "自負", "主核心不依賴"):
            self.assertIn(part, text)

    def test_code_never_touches_credential_files(self):
        for path in [*EXTRA.glob("*.py"), *EXTRA.glob("*.ps1"), *EXTRA.glob("*.sh")]:
            text = path.read_text(encoding="utf-8-sig").lower()
            for word in ("credentials", "oauth", "keychain"):
                self.assertNotIn(word, text, path.name)


def agy_tsv(*entries):
    """Build tab-separated four-column `agy usage` output."""
    lines = []
    for group, five_rem, five_reset, week_rem, week_reset in entries:
        lines.append(f"{group}\tFive Hour Limit Remaining\t{five_rem}%\t{five_reset}")
        lines.append(f"{group}\tWeekly Limit Remaining\t{week_rem}%\t{week_reset}")
    return "\n".join(lines) + "\n"


def utc_iso(ts):
    import datetime as dt
    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class TestAntigravityQuotaAndPicking(unittest.TestCase):
    """Parse local and remote `agy usage` TSV output and pick the right Antigravity account."""

    def _agy_config_yaml(self):
        return (
            "antigravity:\n"
            "  main:\n"
            "    five_hour_min_remaining: 10\n"
            "  gem2:\n"
            "    on: gem2\n"
            "    user: gem2\n"
            "    five_hour_min_remaining: 10\n"
        )

    def test_parses_tsv_matches_role_model_group_and_ignores_non_gemini(self):
        five_reset = utc_iso(NOW + 3600)
        week_reset = utc_iso(NOW + 3.5 * DAY)
        raw = (
            "Model Group\tLimit\tRemaining\tReset Time\n"
            f"Claude Sonnet 4.5\tFive Hour Limit Remaining\t5%\t{five_reset}\n"
            f"Claude Sonnet 4.5\tWeekly Limit Remaining\t5%\t{week_reset}\n"
            + agy_tsv(
                ("Gemini 4 Carbon", 90, five_reset, 40, week_reset),
                ("Gemini 4 Neon", 80, five_reset, 80, week_reset),
            )
        )
        groups = ma.parse_agy_usage(raw)
        self.assertEqual(sorted(groups), ["Gemini 4 Carbon", "Gemini 4 Neon"])

        row_neon = ma.evaluate_agy(
            {"id": "main", "on": None, "user": None, "five_hour_min_remaining": 10, "week_min_remaining": 0, "trust_file": None},
            raw,
            NOW,
            model="neon",
        )
        self.assertEqual(row_neon["group"], "Gemini 4 Neon")
        self.assertEqual(row_neon["status"], ma.USABLE)
        self.assertAlmostEqual(row_neon["week"], 20.0)
        self.assertAlmostEqual(row_neon["pace"], -30.0)

        # Unmatched model falls back to the lowest-remaining Gemini group (Carbon: 40% vs Neon: 80%)
        row_fallback = ma.evaluate_agy(
            {"id": "main", "on": None, "user": None, "five_hour_min_remaining": 10, "week_min_remaining": 0, "trust_file": None},
            raw,
            NOW,
            model="gemini-9-unknown",
        )
        self.assertEqual(row_fallback["group"], "Gemini 4 Carbon")
        self.assertAlmostEqual(row_fallback["week_rem"], 40.0)

    def test_five_hour_below_10_percent_blocked_but_10_percent_usable(self):
        five_reset = utc_iso(NOW + 1800)
        week_reset = utc_iso(NOW + 3.5 * DAY)
        acct = {"id": "main", "on": None, "user": None, "five_hour_min_remaining": 10, "week_min_remaining": 0, "trust_file": None}
        low = ma.evaluate_agy(acct, agy_tsv(("Gemini 4 Neon", 9.9, five_reset, 90, week_reset)), NOW, model="neon")
        at_ten = ma.evaluate_agy(acct, agy_tsv(("Gemini 4 Neon", 10, five_reset, 90, week_reset)), NOW, model="neon")
        self.assertEqual(low["status"], ma.AT_THRESHOLD)
        self.assertAlmostEqual(low["resets_at"], NOW + 1800)
        self.assertEqual(at_ten["status"], ma.USABLE)

    def test_blank_reset_time_100_percent_is_slowest_and_non_100_is_not_counted(self):
        five_reset = utc_iso(NOW + 3600)
        week_reset = utc_iso(NOW + 1.0 * DAY)  # 6/7 week gone -> pace = 0 - 85.7% = -85.7%
        acct_main = {"id": "main", "on": None, "user": None, "five_hour_min_remaining": 10, "week_min_remaining": 0, "trust_file": None}
        acct_gem2 = {"id": "gem2", "on": "gem2", "user": "gem2", "five_hour_min_remaining": 10, "week_min_remaining": 0, "trust_file": None}

        # main has started timer (100% remaining, 1 day left); gem2 is untouched (100% remaining, blank reset) -> gem2 wins as slowest
        row_main = ma.evaluate_agy(acct_main, agy_tsv(("Gemini 4 Neon", 100, five_reset, 100, week_reset)), NOW, model="neon")
        row_gem2 = ma.evaluate_agy(acct_gem2, agy_tsv(("Gemini 4 Neon", 100, "", 100, "")), NOW, model="neon")
        best, _ = ma.choose([row_main, row_gem2])
        self.assertEqual(best["id"], "gem2")

        # Tie between two untouched 100%-blank accounts follows config order
        row_main_blank = ma.evaluate_agy(acct_main, agy_tsv(("Gemini 4 Neon", 100, "", 100, "")), NOW, model="neon")
        best_tie, _ = ma.choose([row_main_blank, row_gem2])
        self.assertEqual(best_tie["id"], "main")

        # Non-100% with blank reset time -> incomplete reading -> NOT_COUNTED
        row_incomplete = ma.evaluate_agy(acct_main, agy_tsv(("Gemini 4 Neon", 80, five_reset, 80, "")), NOW, model="neon")
        self.assertEqual(row_incomplete["status"], ma.NOT_COUNTED)

    def test_picks_remote_gem2_via_fake_runner_and_stops_when_all_exhausted(self):
        five_soon = utc_iso(NOW + 900)
        five_later = utc_iso(NOW + 3600)
        week_reset = utc_iso(NOW + 3.5 * DAY)
        seen = []

        def runner_pick(argv, env):
            seen.append(argv)
            if argv == ["agy", "usage"]:
                return (0, agy_tsv(("Gemini 4 Neon", 5, five_later, 70, week_reset)), "")
            if argv == ["hc", "exec", "--on", "gem2", "--", "agy", "usage"]:
                return (0, agy_tsv(("Gemini 4 Neon", 80, five_later, 90, week_reset)), "")
            raise AssertionError(f"unexpected argv: {argv}")

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "accounts.local.yaml"
            cfg.write_text(self._agy_config_yaml(), encoding="utf-8")
            picked = ma.pick_for_spawn(cfg, now=NOW, engine="antigravity", model="neon", runner=runner_pick)
            self.assertEqual(picked["id"], "gem2")
            self.assertEqual(picked["on"], "gem2")
            self.assertIn(["agy", "usage"], seen)
            self.assertIn(["hc", "exec", "--on", "gem2", "--", "agy", "usage"], seen)

            # All exhausted: main has blank reset time (unreadable), gem2 resets in 900s -> stop dispatch with earliest reset
            def runner_all_exhausted(argv, env):
                if argv == ["agy", "usage"]:
                    return (0, agy_tsv(("Gemini 4 Neon", 5, "", 60, week_reset)), "")
                if argv == ["hc", "exec", "--on", "gem2", "--", "agy", "usage"]:
                    return (0, agy_tsv(("Gemini 4 Neon", 0, five_soon, 80, week_reset)), "")
                raise AssertionError(f"unexpected argv: {argv}")

            with self.assertRaises(ValueError) as ctx:
                ma.pick_for_spawn(cfg, now=NOW, engine="antigravity", model="neon", runner=runner_all_exhausted)
            msg = str(ctx.exception)
            self.assertTrue(msg.startswith("停派"), msg)
            self.assertIn("main", msg)
            self.assertIn("刷新時間讀不到", msg)
            self.assertIn("gem2", msg)
            self.assertIn(f"最早刷新時間 {ma.iso_time(NOW + 900)}", msg)
            self.assertIn("mode.wake_at", msg)


class TestRemoteWorkspacePrerequisites(unittest.TestCase):
    """Remote account dispatch prepares ACL, git safe.directory, and agy trust idempotently and fail-closed."""

    def test_prepares_worktree_and_linked_main_repo_without_touching_parents(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp).resolve()
            wt = parent / "proj-009"
            main_dir = parent / "proj"
            wt.mkdir()
            (main_dir / ".git").mkdir(parents=True)
            calls = []
            written = {}

            def runner(argv, env, stdin=None):
                calls.append((argv, stdin))
                if argv == ["icacls", str(wt)]:
                    return (0, f"{wt} BUILTIN\\Administrators:(OI)(CI)(F)\n", "")
                if argv == ["icacls", str(wt), "/grant", "gem2:(OI)(CI)M"]:
                    return (0, "processed 1 files\n", "")
                if argv == ["icacls", str(main_dir / ".git")]:
                    return (0, f"{main_dir / '.git'} BUILTIN\\Administrators:(OI)(CI)(F)\n", "")
                if argv == ["icacls", str(main_dir / ".git"), "/grant", "gem2:(OI)(CI)RX"]:
                    return (0, "processed 1 files\n", "")
                if argv == ["hc", "exec", "--on", "gem2", "--", "git", "config", "--global", "--get-all", "safe.directory"]:
                    return (1, "", "")
                if argv[:9] == ["hc", "exec", "--on", "gem2", "--", "git", "config", "--global", "--add"] and argv[9] == "safe.directory":
                    return (0, "", "")
                if argv == ["hc", "file", "read", "--on", "gem2", ".gemini/antigravity-cli/settings.json"]:
                    return (0, json.dumps({"model": "neon", "trustedWorkspaces": []}), "")
                if argv == ["hc", "file", "write", "--on", "gem2", ".gemini/antigravity-cli/settings.json"]:
                    written["settings"] = json.loads(stdin)
                    return (0, "", "")
                if argv == ["hc", "file", "read", "--on", "gem2", ".yunstack/agy_force_bypass"]:
                    return (3, "", '{"error":{"kind":"not_found"}}')
                if argv == ["hc", "file", "write", "--on", "gem2", ".yunstack/agy_force_bypass"]:
                    written["marker"] = stdin
                    return (0, "", "")
                raise AssertionError(f"unexpected argv: {argv}")

            notes = ma.prepare_remote_workspace(
                machine="gem2",
                worktree=str(wt),
                main_repo=str(main_dir),
                user="gem2",
                runner=runner,
                is_windows=True,
            )
            self.assertTrue(notes)
            # Parent folder must never be granted or added
            for argv, _ in calls:
                self.assertNotIn(str(parent), argv)
                self.assertNotIn(parent.as_posix(), argv)
            self.assertIn((["icacls", str(wt), "/grant", "gem2:(OI)(CI)M"], None), calls)
            self.assertIn((["icacls", str(main_dir / ".git"), "/grant", "gem2:(OI)(CI)RX"], None), calls)
            self.assertIn((["hc", "exec", "--on", "gem2", "--", "git", "config", "--global", "--add", "safe.directory", wt.as_posix()], None), calls)
            self.assertIn((["hc", "exec", "--on", "gem2", "--", "git", "config", "--global", "--add", "safe.directory", main_dir.as_posix()], None), calls)
            self.assertEqual(written["settings"]["model"], "neon")
            self.assertEqual(written["settings"]["trustedWorkspaces"], [str(wt), str(main_dir)])
            # the remote Windows user's agy sandbox cannot start programs: its hook reroutes every command
            self.assertTrue(written["marker"])
            self.assertFalse((wt / ".yunstack").exists())  # never inside the project, where an agent could add itself

    def test_idempotent_skips_already_configured_items(self):
        with tempfile.TemporaryDirectory() as tmp:
            wt = (Path(tmp) / "wt").resolve()
            wt.mkdir()
            calls = []

            def runner(argv, env, stdin=None):
                calls.append(argv)
                if argv == ["icacls", str(wt)]:
                    return (0, f"{wt} HOST\\gem2:(OI)(CI)(M)\n", "")
                if argv == ["hc", "exec", "--on", "gem2", "--", "git", "config", "--global", "--get-all", "safe.directory"]:
                    return (0, wt.as_posix() + "\n", "")
                if argv == ["hc", "file", "read", "--on", "gem2", ".gemini/antigravity-cli/settings.json"]:
                    return (0, json.dumps({"trustedWorkspaces": [str(wt)]}), "")
                if argv == ["hc", "file", "read", "--on", "gem2", ".yunstack/agy_force_bypass"]:
                    return (0, "x\n", "")
                raise AssertionError(f"should not write already-configured item: {argv}")

            ma.prepare_remote_workspace(machine="gem2", worktree=str(wt), user="gem2", runner=runner, is_windows=True)
            ma.prepare_remote_workspace(machine="gem2", worktree=str(wt), user="gem2", runner=runner, is_windows=True)
            self.assertEqual(len(calls), 8)

    def test_aborts_with_failed_item_and_reason_when_any_prerequisite_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            wt = (Path(tmp) / "wt").resolve()
            wt.mkdir()

            # 1. ACL failure
            with self.assertRaises(ValueError) as ctx1:
                ma.prepare_remote_workspace(
                    machine="gem2", worktree=str(wt), user="gem2", is_windows=True,
                    runner=lambda argv, env, stdin=None: (5, "", "access denied"),
                )
            self.assertIn("寫入權限", str(ctx1.exception))
            self.assertIn("access denied", str(ctx1.exception))

            # 2. git safe.directory failure
            def fail_git(argv, env, stdin=None):
                if argv[0] == "icacls":
                    return (0, f"{wt} HOST\\gem2:(OI)(CI)(M)\n", "")
                return (128, "", "git config failed")

            with self.assertRaises(ValueError) as ctx2:
                ma.prepare_remote_workspace(machine="gem2", worktree=str(wt), user="gem2", is_windows=True, runner=fail_git)
            self.assertIn("safe.directory", str(ctx2.exception))
            self.assertIn("git config failed", str(ctx2.exception))

            # 3. agy trust list failure (corrupt JSON)
            def fail_trust(argv, env, stdin=None):
                if argv[0] == "icacls":
                    return (0, f"{wt} HOST\\gem2:(OI)(CI)(M)\n", "")
                if argv[:2] == ["hc", "exec"]:
                    return (0, wt.as_posix() + "\n", "")
                if argv[:3] == ["hc", "file", "read"]:
                    return (0, "{broken json", "")
                raise AssertionError(argv)

            with self.assertRaises(ValueError) as ctx3:
                ma.prepare_remote_workspace(machine="gem2", worktree=str(wt), user="gem2", is_windows=True, runner=fail_trust)
            self.assertIn("信任", str(ctx3.exception))

            # 4. missing settings.json on fresh remote user initializes it; machine-not-found fails closed
            written = {}

            def fresh_remote(argv, env, stdin=None):
                if argv[0] == "icacls":
                    return (0, f"{wt} HOST\\gem2:(OI)(CI)(M)\n", "")
                if argv[:2] == ["hc", "exec"]:
                    return (0, wt.as_posix() + "\n", "")
                if argv[:3] == ["hc", "file", "read"]:
                    return (3, "", '{"error":{"kind":"not_found","message":"no such file"}}')
                if argv[:3] == ["hc", "file", "write"]:
                    if argv[-1].endswith("settings.json"):
                        written["data"] = json.loads(stdin)
                    return (0, "", "")
                raise AssertionError(argv)

            ma.prepare_remote_workspace(machine="gem2", worktree=str(wt), user="gem2", is_windows=True, runner=fresh_remote)
            self.assertEqual(written["data"]["trustedWorkspaces"], [str(wt)])

            def machine_missing(argv, env, stdin=None):
                if argv[0] == "icacls":
                    return (0, f"{wt} HOST\\gem2:(OI)(CI)(M)\n", "")
                if argv[:2] == ["hc", "exec"]:
                    return (0, wt.as_posix() + "\n", "")
                if argv[:3] == ["hc", "file", "read"]:
                    return (3, "", "machine 'gem2' not found")
                raise AssertionError(argv)

            with self.assertRaises(ValueError) as ctx4:
                ma.prepare_remote_workspace(machine="gem2", worktree=str(wt), user="gem2", is_windows=True, runner=machine_missing)
            self.assertIn("信任", str(ctx4.exception))

    def test_agy_config_validation_and_unreadable_quota_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad_cases = (
                ("antigravity: {}\n", "antigravity"),
                ("antigravity:\n  a/b:\n    on: gem2\n", "a/b"),
                ("antigravity:\n  a:\n    five_hour_min_remaining: 0\n", "five_hour_min_remaining"),
                ("antigravity:\n  a:\n    week_min_remaining: 100\n", "week_min_remaining"),
                ("antigravity:\n  a:\n    extra_field: 1\n", "extra_field"),
            )
            for text, expected in bad_cases:
                cfg = Path(tmp) / "accounts.local.yaml"
                cfg.write_text(text, encoding="utf-8")
                with self.assertRaises(ValueError, msg=text) as ctx:
                    ma.load_config(cfg)
                self.assertIn(expected, str(ctx.exception))

            # Unreadable remote quota falls back cleanly when local is exhausted
            cfg = Path(tmp) / "accounts.local.yaml"
            cfg.write_text("antigravity:\n  main:\n  gem2:\n    on: gem2\n", encoding="utf-8")
            reset = utc_iso(NOW + 3600)

            def runner(argv, env):
                if argv == ["agy", "usage"]:
                    return (0, agy_tsv(("Gemini 4 Carbon", 5, reset, 50, utc_iso(NOW + 3 * DAY))), "")
                return (1, "", "remote offline")

            picked = ma.pick_for_spawn(cfg, now=NOW, engine="antigravity", model="gemini-4-carbon-high", runner=runner)
            self.assertEqual(picked["id"], "gem2")
            self.assertIn(ma.NOT_COUNTED, picked["note"])

    def test_invoke_runner_rejects_two_arg_runner_when_stdin_text_is_required(self):
        called = []

        def two_arg_runner(argv, env):
            called.append(argv)
            return (0, "", "")

        with self.assertRaises(ValueError):
            ma._invoke_runner(
                two_arg_runner,
                ["hc", "file", "write", "--on", "gem2", ".gemini/antigravity-cli/settings.json"],
                {},
                stdin_text='{"trustedWorkspaces": ["C:\\\\wt"]}\n',
            )
        self.assertEqual(called, [])

        with tempfile.TemporaryDirectory() as tmp:
            wt = (Path(tmp) / "wt").resolve()
            wt.mkdir()
            prep_calls = []

            def two_arg_prep_runner(argv, env):
                prep_calls.append(argv)
                if argv[0] == "icacls":
                    return (0, f"{wt} HOST\\gem2:(OI)(CI)(M)\n", "")
                if argv[:2] == ["hc", "exec"]:
                    return (0, wt.as_posix() + "\n", "")
                if argv[:3] == ["hc", "file", "read"]:
                    return (0, json.dumps({"trustedWorkspaces": []}), "")
                raise AssertionError(f"must not call write without stdin_text: {argv}")

            with self.assertRaises(ValueError):
                ma.prepare_remote_workspace(
                    machine="gem2", worktree=str(wt), user="gem2", runner=two_arg_prep_runner, is_windows=True
                )
            self.assertFalse(any(c[:3] == ["hc", "file", "write"] for c in prep_calls))

    def test_platform_ctl_default_runner_forwards_stdin_text_even_as_main(self):
        from unittest import mock
        import tools.platform_ctl as pctl

        fake_proc = mock.Mock(returncode=0, stdout="ok", stderr="")
        with mock.patch.object(pctl.subprocess, "run", return_value=fake_proc) as mock_run:
            orig_module = pctl._default_runner.__module__
            try:
                pctl._default_runner.__module__ = "__main__"
                code, out, err = ma._invoke_runner(
                    pctl._default_runner,
                    ["hc", "file", "write", "--on", "gem2", ".gemini/antigravity-cli/settings.json"],
                    {"MSYS_NO_PATHCONV": "1"},
                    stdin_text='{"trustedWorkspaces": ["C:\\\\wt"]}\n',
                )
            finally:
                pctl._default_runner.__module__ = orig_module
        self.assertEqual((code, out, err), (0, "ok", ""))
        mock_run.assert_called_once()
        self.assertEqual(mock_run.call_args.kwargs.get("input"), '{"trustedWorkspaces": ["C:\\\\wt"]}\n')

    def test_agy_non_numeric_null_and_bool_thresholds_fail_cleanly_with_exit_2(self):
        import io
        from contextlib import redirect_stdout

        bad_cases = (
            ("antigravity:\n  a:\n    five_hour_min_remaining: null\n", "five_hour_min_remaining"),
            ("antigravity:\n  a:\n    five_hour_min_remaining: true\n", "five_hour_min_remaining"),
            ("antigravity:\n  a:\n    five_hour_min_remaining: abc\n", "five_hour_min_remaining"),
            ("antigravity:\n  a:\n    week_min_remaining: null\n", "week_min_remaining"),
            ("antigravity:\n  a:\n    week_min_remaining: false\n", "week_min_remaining"),
            ("antigravity:\n  a:\n    week_min_remaining: xyz\n", "week_min_remaining"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "accounts.local.yaml"
            for text, field in bad_cases:
                with self.subTest(text=text.strip()):
                    cfg.write_text(text, encoding="utf-8")
                    with self.assertRaises(ValueError) as ctx:
                        ma.load_config(cfg)
                    self.assertIn(field, str(ctx.exception))
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        code = ma.main(["pick", "--config", str(cfg), "--engine", "antigravity"])
                    self.assertEqual(code, 2, buf.getvalue())
                    self.assertIn("[FAIL]", buf.getvalue())
                    self.assertIn(field, buf.getvalue())

    def test_all_optional_config_fields_reject_wrong_types_and_out_of_range_values(self):
        """Parametrized type & range validation for every field of accounts.local.yaml (never crashes with TypeError)."""
        bad_cases = (
            ("readings_dir: 123\naccounts:\n  a:\n    five_hour_threshold: 80\n", "readings_dir"),
            ("readings_dir: true\naccounts:\n  a:\n    five_hour_threshold: 80\n", "readings_dir"),
            ("readings_dir: [a, b]\naccounts:\n  a:\n    five_hour_threshold: 80\n", "readings_dir"),
            ('readings_dir: ""\naccounts:\n  a:\n    five_hour_threshold: 80\n', "readings_dir"),
            ("accounts:\n  a:\n    five_hour_threshold: true\n", "five_hour_threshold"),
            ("accounts:\n  a:\n    five_hour_threshold: -1\n", "five_hour_threshold"),
            ("accounts:\n  a:\n    five_hour_threshold: 101\n", "five_hour_threshold"),
            ("accounts:\n  a:\n    five_hour_threshold: [80]\n", "five_hour_threshold"),
            ("accounts:\n  a:\n    five_hour_threshold: 80\n    week_threshold: null\n", "week_threshold"),
            ("accounts:\n  a:\n    five_hour_threshold: 80\n    week_threshold: false\n", "week_threshold"),
            ("accounts:\n  a:\n    five_hour_threshold: 80\n    week_threshold: 0\n", "week_threshold"),
            ("accounts:\n  a:\n    five_hour_threshold: 80\n    week_threshold: 101\n", "week_threshold"),
            ("accounts:\n  a:\n    five_hour_threshold: 80\n    config_dir: 123\n", "config_dir"),
            ("accounts:\n  a:\n    five_hour_threshold: 80\n    config_dir: true\n", "config_dir"),
            ('accounts:\n  a:\n    five_hour_threshold: 80\n    config_dir: ""\n', "config_dir"),
            ("antigravity: []\n", "antigravity"),
            ("antigravity:\n  a: 123\n", "antigravity.a"),
            ("antigravity:\n  a:\n    on: 123\n", "on"),
            ("antigravity:\n  a:\n    on: true\n", "on"),
            ('antigravity:\n  a:\n    on: "   "\n', "on"),
            ("antigravity:\n  a:\n    user: 456\n", "user"),
            ("antigravity:\n  a:\n    user: false\n", "user"),
            ('antigravity:\n  a:\n    user: ""\n', "user"),
            ("antigravity:\n  a:\n    trust_file: 789\n", "trust_file"),
            ("antigravity:\n  a:\n    trust_file: true\n", "trust_file"),
            ('antigravity:\n  a:\n    trust_file: ""\n', "trust_file"),
            ("antigravity:\n  a:\n    five_hour_min_remaining: 0\n", "five_hour_min_remaining"),
            ("antigravity:\n  a:\n    five_hour_min_remaining: 101\n", "five_hour_min_remaining"),
            ("antigravity:\n  a:\n    five_hour_min_remaining: [10]\n", "five_hour_min_remaining"),
            ("antigravity:\n  a:\n    week_min_remaining: -1\n", "week_min_remaining"),
            ("antigravity:\n  a:\n    week_min_remaining: 100\n", "week_min_remaining"),
            ("antigravity:\n  a:\n    week_min_remaining: [0]\n", "week_min_remaining"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "accounts.local.yaml"
            for text, field in bad_cases:
                with self.subTest(text=text.strip()):
                    cfg.write_text(text, encoding="utf-8")
                    with self.assertRaises(ValueError) as ctx:
                        ma.load_config(cfg)
                    self.assertIn(field, str(ctx.exception))


class TestRemoteAgyUsageDedup(unittest.TestCase):
    """Remote Antigravity usage collection deduplicates by uuid and step_index and tolerates abnormal records."""

    def _write_transcript(self, home: Path, conv_id: str, lines: list[str], mtime: int) -> Path:
        path = home / ".gemini" / "antigravity-cli" / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.utime(path, (mtime, mtime))
        return path

    def test_remote_agy_usage_deduplicates_uuid_and_step_index_and_handles_abnormal_lines(self):
        import datetime as dt
        import subprocess
        import sys

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            proj = (base / "proj").resolve()
            proj.mkdir()
            fake_home = base / "remote-home"
            cfg = base / "accounts.local.yaml"
            cfg.write_text("antigravity:\n  gem2:\n    on: gem2\n", encoding="utf-8")

            # Older session:
            # - uuid u1 appears twice (must count once)
            # - step_index 2 appears twice with streaming partial -> final (must keep latest: 250/50/20, not 350/60/30)
            # - abnormal records: corrupt json, non-dict json, unhashable uuid/step_index, non-numeric tokens
            self._write_transcript(fake_home, "conv-old", [
                json.dumps({"step_index": 0, "created_at": "2026-12-01T03:00:00Z", "content": str(proj)}),
                json.dumps({"uuid": "u1", "step_index": 1, "created_at": "2026-12-01T03:01:00Z",
                            "model": "gemini-4-neon-high", "input_tokens": 100, "cache_read_tokens": 40, "output_tokens": 10}),
                json.dumps({"uuid": "u1", "step_index": 1, "created_at": "2026-12-01T03:01:05Z",
                            "model": "gemini-4-neon-high", "input_tokens": 100, "cache_read_tokens": 40, "output_tokens": 10}),
                json.dumps({"step_index": 2, "created_at": "2026-12-01T03:02:00Z",
                            "model": "gemini-4-neon-high", "input_tokens": 100, "cache_read_tokens": 10, "output_tokens": 10}),
                json.dumps({"step_index": 2, "created_at": "2026-12-01T03:02:10Z",
                            "model": "gemini-4-neon-high", "input_tokens": 250, "cache_read_tokens": 50, "output_tokens": 20}),
                "{corrupt json",
                "[]",
                json.dumps({"uuid": ["unhashable"], "step_index": {"bad": 1}, "created_at": "2026-12-01T03:03:00Z",
                            "model": "gemini-4-neon-high", "input_tokens": "bad-int", "output_tokens": 5}),
            ], mtime=1000)

            # Continued newer session repeating uuid u1 plus one new record u2
            self._write_transcript(fake_home, "conv-new", [
                json.dumps({"step_index": 0, "created_at": "2026-12-01T03:00:00Z", "content": str(proj)}),
                json.dumps({"uuid": "u1", "step_index": 1, "created_at": "2026-12-01T03:01:00Z",
                            "model": "gemini-4-neon-high", "input_tokens": 100, "cache_read_tokens": 40, "output_tokens": 10}),
                json.dumps({"uuid": "u2", "step_index": 3, "created_at": "2026-12-01T03:04:00Z",
                            "model": "gemini-4-neon-high", "input_tokens": 50, "cache_read_tokens": 0, "output_tokens": 5}),
            ], mtime=2000)

            def local_exec_runner(argv, env, stdin_text=None):
                # argv = ["hc", "exec", "--on", "gem2", "--", "python", "-c", code, since_arg, *projects]
                cmd = [sys.executable, *argv[6:]]
                proc_env = {**env, "HOME": str(fake_home), "USERPROFILE": str(fake_home)}
                res = subprocess.run(cmd, env=proc_env, capture_output=True, text=True, encoding="utf-8")
                return (res.returncode, res.stdout, res.stderr)

            since = dt.datetime.fromisoformat("2026-12-01T02:00:00+00:00")
            rows, uncounted = ma.collect_remote_agy_usage(cfg, [proj], since=since, runner=local_exec_runner)
            self.assertEqual(uncounted, [])
            self.assertEqual({part for _session, part, _model, _counts in rows}, {"Antigravity"})  # same label as local
            by_session = {session: counts for session, _part, _model, counts in rows}
            # conv-old: u1 (100,0,40,10) + step 2 latest (250,0,50,20) + abnormal record output 5 -> (350, 0, 90, 35)
            # or abnormal non-numeric record skipped -> let's check both valid records are exact and u1 is NOT in conv-new
            self.assertIn("conv-old", by_session)
            self.assertIn("conv-new", by_session)
            self.assertEqual(by_session["conv-old"][:3], [350, 0, 90])
            self.assertIn(by_session["conv-old"][3], (30, 35))
            # conv-new: only u2 (50, 0, 0, 5), u1 deduplicated across files
            self.assertEqual(by_session["conv-new"], [50, 0, 0, 5])

            # the workspace Antigravity recorded decides; a conversation of another project that mentions ours is left out
            meta = fake_home / ".gemini" / "antigravity-cli" / "cache" / "conversation_metadata.json"
            meta.parent.mkdir(parents=True)
            meta.write_text(json.dumps({"conversations": {
                "conv-old": {"summary": {"WorkspaceURIs": [(base / "other").as_uri()]}},
                "conv-new": {"summary": {"WorkspaceURIs": [proj.as_uri()]}}}}), encoding="utf-8")
            rows, uncounted = ma.collect_remote_agy_usage(cfg, [proj], since=since, runner=local_exec_runner)
            self.assertEqual(uncounted, [])
            self.assertEqual({row[0] for row in rows}, {"conv-new"})

            # Abnormal remote payload: malformed count element does not crash collect_remote_agy_usage
            bad_rows, bad_uncounted = ma.collect_remote_agy_usage(
                cfg, [proj], since=since,
                runner=lambda argv, env, stdin_text=None: (0, json.dumps([
                    {"session": "s1", "model": "m", "counts": ["bad", 0, 0, 0]},
                    {"session": "s2", "model": "m", "counts": [1, 2, 3, 4]},
                ]), ""),
            )
            self.assertEqual(bad_uncounted, [])
            self.assertEqual(len(bad_rows), 1)
            self.assertEqual(bad_rows[0][0], "s2")


if __name__ == "__main__":
    unittest.main()
