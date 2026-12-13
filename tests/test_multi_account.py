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


if __name__ == "__main__":
    unittest.main()
