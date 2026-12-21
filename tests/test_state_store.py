"""state.json split: slow-changing data stays in .yunstack/state.json, live session data goes to the ignored
.yunstack/state/runtime.json; on a feature branch that never touched state.json, the main branch's copy is read."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.git_repo import make_repo
from tools import state_store


def _state(**over):
    data = {
        "milestone": {"name": "m", "base_commit": "abc", "usage_baseline": "2026-12-19T00:00:00+08:00"},
        "mode": {"name": "default", "wake_at": None},
        "specs": [{"id": "001-a", "status": "todo", "depends_on": []}],
        "assumptions": [], "sessions": [], "questions": [], "decisions": [], "next_step": "x",
    }
    data.update(over)
    return data


SESSION = {"spec": "001-a", "role": "implementer", "address": "impl-a", "branch": "feat/001-a",
           "account": "預設", "started_at": "2026-12-19T00:00:00+08:00"}


def _git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True,
                          encoding="utf-8").stdout


class TestSplit(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / ".yunstack").mkdir()
        self.state = self.root / ".yunstack" / "state.json"

    def tearDown(self):
        self._tmp.cleanup()

    def write(self, data):
        self.state.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def test_old_state_with_sessions_still_reads(self):
        self.write(_state(sessions=[SESSION]))
        data, problem = state_store.read_state(self.root)
        self.assertEqual(problem, "")
        self.assertEqual(data["sessions"], [SESSION])

    def test_runtime_write_leaves_state_json_alone_and_is_ignored(self):
        self.write(_state())
        before = self.state.read_bytes()
        data, _ = state_store.read_state(self.root)
        data["sessions"] = [SESSION]
        data["coordinator"] = {"mira_address": "claude:x", "taken_over_at": "t"}
        state_store.write_runtime(self.root, data)
        self.assertEqual(self.state.read_bytes(), before)
        self.assertEqual((self.root / ".yunstack" / "state" / ".gitignore").read_text(encoding="utf-8").strip(), "*")
        again, _ = state_store.read_state(self.root)
        self.assertEqual(again["sessions"], [SESSION])
        self.assertEqual(again["coordinator"]["mira_address"], "claude:x")

    def test_first_runtime_write_moves_old_sessions_and_state_write_drops_them(self):
        self.write(_state(sessions=[SESSION]))
        data, _ = state_store.read_state(self.root)
        data["specs"].append({"id": "002-b", "status": "todo", "depends_on": []})
        state_store.write_state(self.root, data)
        saved = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(saved["sessions"], [])
        self.assertNotIn("coordinator", saved)
        self.assertEqual([s["id"] for s in saved["specs"]], ["001-a", "002-b"])
        again, _ = state_store.read_state(self.root)
        self.assertEqual(again["sessions"], [SESSION])

    def test_runtime_file_that_is_not_an_object_is_a_message(self):
        self.write(_state(sessions=[SESSION]))
        (self.root / ".yunstack" / "state").mkdir()
        for text in ("[]", "null", "3"):
            with self.subTest(text=text):
                (self.root / ".yunstack" / "state" / "runtime.json").write_text(text, encoding="utf-8")
                data, problem = state_store.read_state(self.root)
                self.assertIsNone(data)
                self.assertIn("runtime.json", problem)

    def test_broken_runtime_file_is_a_message(self):
        self.write(_state())
        (self.root / ".yunstack" / "state").mkdir()
        (self.root / ".yunstack" / "state" / "runtime.json").write_text("{", encoding="utf-8")
        data, problem = state_store.read_state(self.root)
        self.assertIsNone(data)
        self.assertIn("runtime.json", problem)


class TestMainBranchCopy(unittest.TestCase):
    """the main session sitting on a feature branch reads the main branch's state.json, not the branch's old copy."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = make_repo(Path(self._tmp.name) / "p", files={
            ".yunstack/state.json": json.dumps(_state(), ensure_ascii=False),
            ".yunstack/workflow.yaml": "preset: personal-app\n",
            "HANDOFF.md": "# 交接檔\n舊\n",
        })
        _git(self.root, "checkout", "-q", "-b", "feat/001-a")
        _git(self.root, "checkout", "-q", "main")
        newer = _state(specs=[{"id": "001-a", "status": "done", "depends_on": []}])
        (self.root / ".yunstack" / "state.json").write_text(json.dumps(newer, ensure_ascii=False), encoding="utf-8")
        (self.root / "HANDOFF.md").write_text("# 交接檔\n新\n", encoding="utf-8")
        _git(self.root, "commit", "-qam", "main moved on")
        _git(self.root, "checkout", "-q", "feat/001-a")

    def tearDown(self):
        self._tmp.cleanup()

    def test_untouched_branch_reads_main_copy(self):
        data, problem = state_store.read_state(self.root)
        self.assertEqual(problem, "")
        self.assertEqual(data["specs"][0]["status"], "done")

    def test_branch_that_changed_state_json_reads_its_own(self):
        mine = _state(specs=[{"id": "001-a", "status": "active", "depends_on": []}])
        (self.root / ".yunstack" / "state.json").write_text(json.dumps(mine, ensure_ascii=False), encoding="utf-8")
        data, _ = state_store.read_state(self.root)
        self.assertEqual(data["specs"][0]["status"], "active")

    def test_handoff_comes_from_main_when_branch_lacks_a_newer_one(self):
        path = state_store.handoff_file(self.root, "HANDOFF.md")
        self.assertIn("新", Path(path).read_text(encoding="utf-8"))
        (self.root / "HANDOFF.md").unlink()
        path = state_store.handoff_file(self.root, "HANDOFF.md")
        self.assertIn("新", Path(path).read_text(encoding="utf-8"))

    def test_a_folder_on_main_is_not_a_handoff_file(self):
        (self.root / ".yunstack" / "state").mkdir(exist_ok=True)
        self.assertIsNone(state_store.handoff_file(self.root, ".yunstack"))
        self.assertFalse((self.root / ".yunstack" / "state" / ".yunstack").exists())

    def test_without_write_the_main_copy_is_not_saved(self):
        (self.root / "HANDOFF.md").unlink()
        path = state_store.handoff_file(self.root, "HANDOFF.md", write=False)
        self.assertTrue(path.replace("\\", "/").endswith(".yunstack/state/HANDOFF.md"), path)
        self.assertFalse(Path(path).exists())

    def test_no_handoff_anywhere_is_none(self):
        self.assertIsNone(state_store.handoff_file(self.root, "NOPE.md"))


if __name__ == "__main__":
    unittest.main()


class TestDocsPointAtRuntime(unittest.TestCase):
    """skills and platform notes no longer send anyone to state.json for the sessions."""

    STALE = ("state.json 的 sessions", "state.json 的 `sessions`", "state.json 每個", "state.json 裡每個",
             "state.json 的 `mira_seen`", "state.json 的 `coordinator`", "照 state.json 巡檢")

    def test_no_stale_session_wording(self):
        repo = Path(__file__).resolve().parent.parent
        hits = []
        for path in [*repo.glob("skills/*/SKILL.md"), *repo.glob("platforms/*.md")]:
            text = path.read_text(encoding="utf-8")
            hits += [f"{path.relative_to(repo).as_posix()}：{phrase}" for phrase in self.STALE if phrase in text]
        self.assertEqual(hits, [])


REPO = Path(__file__).resolve().parent.parent


def valid_state():
    from tests.test_state_ctl import VALID
    return json.loads(json.dumps(VALID))


def run_together(root, bodies, prelude="", timeout=120):
    """Start one real Python process per body, release them at the same instant and return what each printed
 (a dict: `out` is what the body put in `out`, `elapsed` the seconds from release to the end of the body)."""
    import sys
    import time
    go = Path(root) / "go.flag"
    go.unlink(missing_ok=True)
    procs = []
    for body in bodies:
        code = "\n".join([
            "import sys, time, json, io, contextlib",
            f"sys.path.insert(0, {str(REPO)!r})",
            "from pathlib import Path",
            f"root = Path({str(root)!r})",
            prelude,
            f"go = Path({str(go)!r})",
            "print('ready', flush=True)",
            "while not go.exists(): time.sleep(0.002)",
            "t0 = time.monotonic()",
            "out = None",
            body,
            "print(json.dumps({'out': out, 'elapsed': time.monotonic() - t0}, ensure_ascii=False))",
        ])
        procs.append(subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      text=True, encoding="utf-8"))
    for proc in procs:  # every child has imported everything before any starts
        line = proc.stdout.readline().strip()
        if line != "ready":
            raise AssertionError(f"child did not start: {line} {proc.stderr.read()}")
    go.write_text("", encoding="utf-8")
    results = []
    deadline = time.monotonic() + timeout
    for proc in procs:
        stdout, stderr = proc.communicate(timeout=max(1, deadline - time.monotonic()))
        if proc.returncode != 0:
            raise AssertionError(f"child failed ({proc.returncode}): {stderr}")
        results.append(json.loads(stdout.strip().splitlines()[-1]))
    return results


REGISTER = ("from tools import platform_ctl\n"
            "out = platform_ctl.register_session(root, NAME, 'implementer', str(root), None, None)")


def hold_lock(root):
    """A real process that holds the state lock until killed."""
    import sys
    code = "\n".join([f"import sys; sys.path.insert(0, {str(REPO)!r})", "import time",
                      "from tools import state_store",
                      f"with state_store.locked({str(root)!r}):",
                      "    print('held', flush=True)", "    time.sleep(60)"])
    holder = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    line = holder.stdout.readline().strip()
    if line != "held":
        holder.kill()
        raise AssertionError(f"lock holder did not start: {line} {holder.stderr.read()}")
    return holder


def stop(holder):
    holder.kill()
    holder.wait()
    holder.stdout.close()
    holder.stderr.close()


class TestConcurrentWrites(unittest.TestCase):
    """021: every writer of the state goes through one cross-process lock, so no change is lost."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / ".yunstack").mkdir()
        state_store.write_state(self.root, valid_state())
        self.before = [s["address"] for s in valid_state()["sessions"]]

    def sessions(self):
        return [s["address"] for s in state_store.read_state(self.root)[0]["sessions"]]

    def test_twelve_registrations_at_once_all_stay_and_each_is_quick(self):
        results = run_together(self.root, [REGISTER.replace("NAME", repr(f"s{i:02d}")) for i in range(12)])
        self.assertTrue(all(r["out"].startswith("已登記") for r in results), results)
        self.assertEqual(sorted(self.sessions()), sorted(self.before + [f"s{i:02d}" for i in range(12)]))
        slowest = max(r["elapsed"] for r in results)
        self.assertLessEqual(slowest, 5.0, results)  # 12 at once, each within 5 seconds

    def test_a_writer_killed_while_holding_the_lock_does_not_block_the_next(self):
        import time
        stop(hold_lock(self.root))
        start = time.monotonic()
        data, _ = state_store.read_state(self.root)
        data["sessions"] = data["sessions"] + [SESSION]
        state_store.write_runtime(self.root, data)
        self.assertLess(time.monotonic() - start, 3.0)
        live = json.loads(state_store.runtime_path(self.root).read_text(encoding="utf-8"))
        self.assertIn("impl-a", [s["address"] for s in live["sessions"]])

    def test_a_leftover_temp_file_from_a_dead_writer_is_harmless(self):
        folder = state_store.runtime_path(self.root).parent
        (folder / "runtime.json.yunstack-tmp").write_text("{half", encoding="utf-8")
        data, _ = state_store.read_state(self.root)
        (folder / "runtime.json.abc123.yunstack-tmp").write_text("{half", encoding="utf-8")
        state_store.write_runtime(self.root, data)
        self.assertEqual(state_store.read_state(self.root)[1], "")
        self.assertEqual(list(folder.glob("*.yunstack-tmp")), [])  # the next writer clears what a dead one left

    def test_lock_wait_has_a_limit(self):
        from unittest import mock
        holder = hold_lock(self.root)
        self.addCleanup(stop, holder)
        with mock.patch.object(state_store, "LOCK_TIMEOUT", 0.3), self.assertRaises(TimeoutError):
            state_store.write_runtime(self.root, state_store.read_state(self.root)[0])

    def test_state_ctl_writes_and_registrations_at_once_keep_both(self):
        bodies = [REGISTER.replace("NAME", repr(f"s{i}")) for i in range(4)]
        ctl = ("from tools import state_ctl\n"
               "buf = io.StringIO()\n"
               "with contextlib.redirect_stdout(buf): state_ctl.main(ARGS)\n"
               "out = buf.getvalue()")
        for i in range(3):
            bodies.append(ctl.replace("ARGS", repr(["add-spec", "--project", str(self.root), f"09{i}-x"])))
        bodies.append(ctl.replace("ARGS", repr(["drop-session", "--project", str(self.root), self.before[0]])))
        bodies.append(ctl.replace("ARGS", repr(["mode", "--project", str(self.root), "default"])))
        results = run_together(self.root, bodies)
        self.assertTrue(all("[OK]" in r["out"] or r["out"].startswith("已登記") for r in results), results)
        data, _ = state_store.read_state(self.root)
        self.assertEqual(sorted(s["address"] for s in data["sessions"]),
                         sorted(self.before[1:] + ["s0", "s1", "s2", "s3"]))
        self.assertTrue({"090-x", "091-x", "092-x"} <= {s["id"] for s in data["specs"]})
        self.assertEqual(data["mode"]["name"], "default")


class TestLockTimeoutEveryEntry(unittest.TestCase):
    """A lock that never frees ends each writing command with a message, never a traceback, and changes nothing."""

    def setUp(self):
        from unittest import mock
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / ".yunstack").mkdir()
        (self.root / ".yunstack" / "workflow.yaml").write_text("preset: personal-app\n", encoding="utf-8")
        patcher = mock.patch.object(state_store, "LOCK_TIMEOUT", 0.3)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_held(self, fn):
        import contextlib
        import io
        holder = hold_lock(self.root)
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                code = fn()
        finally:
            stop(holder)  # before the temp folder goes: Windows cannot delete a held lock file
        return code, out.getvalue()

    def test_state_ctl_commands(self):
        from tools import state_ctl
        create = "init --milestone m".split() + ["--project", str(self.root)]  # state_ctl's own subcommand, not git
        code, out = self.run_held(lambda: state_ctl.main(create))
        self.assertEqual(code, 1, out)
        self.assertIn("輪不到", out)
        self.assertFalse((self.root / ".yunstack" / "state.json").exists())
        state_store.write_state(self.root, valid_state())
        before = (self.root / ".yunstack" / "state.json").read_bytes()
        for args in (["mode", "default"], ["add-spec", "099-x"], ["drop-session", "implementer-001-login"]):
            with self.subTest(args=args):
                code, out = self.run_held(lambda: state_ctl.main([args[0], "--project", str(self.root), *args[1:]]))
                self.assertEqual(code, 1, out)
                self.assertIn("[FAIL]", out)
                self.assertEqual((self.root / ".yunstack" / "state.json").read_bytes(), before)
        code, out = self.run_held(lambda: state_ctl._record_spec_delivery(self.root))
        self.assertIn("[WARN]", out)
        code, out = self.run_held(lambda: state_ctl.main(["handoff", "--project", str(self.root),
                                                          "--out", str(self.root / "H.md")]))
        self.assertEqual(code, 0, out)
        self.assertIn("[WARN]", out)
        self.assertTrue((self.root / "H.md").is_file())
        self.assertEqual((self.root / ".yunstack" / "state.json").read_bytes(), before)

    def test_platform_ctl_accept(self):
        from tools import platform_ctl
        state_store.write_state(self.root, valid_state())
        name = valid_state()["sessions"][0]["address"]
        code, out = self.run_held(lambda: platform_ctl.main(["--project", str(self.root), "--platform", "subagent",
                                                             "accept", name]))
        self.assertNotEqual(code, 0, out)
        self.assertIn("[FAIL]", out)
        self.assertNotIn("Traceback", out)
        self.assertIn(name, [s["address"] for s in state_store.read_state(self.root)[0]["sessions"]])


class TestReadOnlyTarget(unittest.TestCase):
    """021 review round 1: a read-only runtime.json fails with a message naming it, and no temp file stays behind."""

    def setUp(self):
        import os
        import stat
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / ".yunstack").mkdir()
        (self.root / ".yunstack" / "workflow.yaml").write_text("preset: personal-app\n", encoding="utf-8")
        state_store.write_state(self.root, valid_state())
        self.runtime = state_store.runtime_path(self.root)
        self.name = valid_state()["sessions"][0]["address"]
        os.chmod(self.runtime, stat.S_IREAD)
        self.addCleanup(lambda: [os.chmod(p, stat.S_IREAD | stat.S_IWRITE) for p in self.runtime.parent.iterdir()])

    def run_quiet(self, fn):
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = fn()
        return code, out.getvalue()

    def check(self, code, out):
        import os
        self.assertEqual(list(self.runtime.parent.glob("*.yunstack-tmp")), [], out)
        if os.name == "nt":  # POSIX lets os.replace swap a read-only file, so only Windows fails here
            self.assertNotEqual(code, 0, out)
            self.assertIn("[FAIL]", out)
            self.assertIn(str(self.runtime), out)
            self.assertNotIn("yunstack-tmp", out)
            self.assertIn(self.name, [s["address"] for s in state_store.read_state(self.root)[0]["sessions"]])

    def test_platform_ctl_accept(self):
        from tools import platform_ctl
        self.check(*self.run_quiet(lambda: platform_ctl.main(
            ["--project", str(self.root), "--platform", "subagent", "accept", self.name])))

    def test_state_ctl_drop_session(self):
        from tools import state_ctl
        self.check(*self.run_quiet(lambda: state_ctl.main(["drop-session", self.name, "--project", str(self.root)])))


class TestInitAtOnce(unittest.TestCase):
    """021 review round 1: several init at the same instant: one creates state.json, the others refuse to overwrite it."""

    def test_only_one_init_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            body = ("from tools import state_ctl\n"
                    "buf = io.StringIO()\n"
                    "with contextlib.redirect_stdout(buf):\n"
                    '    state_ctl.main(["init", "--project", ROOT, "--milestone", NAME, "--usage", "x"])\n'
                    "out = buf.getvalue()")
            bodies = [body.replace("ROOT", repr(tmp)).replace("NAME", repr(f"m{i}")) for i in range(8)]
            results = run_together(tmp, bodies)
            wins = [r["out"] for r in results if "[OK]" in r["out"]]
            self.assertEqual(len(wins), 1, results)
            self.assertTrue(all("已存在" in r["out"] for r in results if "[OK]" not in r["out"]), results)
