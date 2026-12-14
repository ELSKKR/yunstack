"""every test_*.py runs in its own `python -m unittest` process, several at once."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parent.parent / "tools" / "parallel_unittest.py"

PASS = "import unittest\nclass T(unittest.TestCase):\n    def test_a(self): pass\n    def test_b(self): pass\n"
FAIL = "import unittest\nclass T(unittest.TestCase):\n    def test_bad(self): self.assertEqual(1, 2, 'boom-marker')\n"
STUCK = "import time, unittest\nclass T(unittest.TestCase):\n    def test_sleep(self): time.sleep(3600)\n"
# Each file drops a marker and waits until `n` markers exist: passes only if n files run at once, however slow.
TOGETHER = """import time, unittest
from pathlib import Path
D = Path({dir!r})
class T(unittest.TestCase):
    def test_wait(self):
        (D / Path(__file__).stem).touch()
        deadline = time.monotonic() + 60
        while len(list(D.iterdir())) < {n}:
            self.assertLess(time.monotonic(), deadline, "the other files never started")
            time.sleep(0.05)
"""
# Each file is "running" while its marker exists: any other marker seen then means two ran at once.
ALONE = """import time, unittest
from pathlib import Path
D = Path({dir!r})
class T(unittest.TestCase):
    def test_alone(self):
        me = D / Path(__file__).stem
        me.touch()
        time.sleep(0.3)
        others = [p.name for p in D.iterdir() if p != me]
        me.unlink()
        self.assertEqual(others, [])
"""


def run(folder: Path, *args: str) -> subprocess.CompletedProcess:
    #--jobs 2 unless a test says otherwise: this file itself runs inside a parallel run, so do not fan out per core
    return subprocess.run([sys.executable, str(TOOL), str(folder), "--jobs", "2", *args],
                          capture_output=True, text=True, encoding="utf-8", timeout=120)


class TestParallelUnittest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def write(self, name: str, body: str) -> None:
        (self.dir / name).write_text(body, encoding="utf-8")

    def test_all_pass_prints_one_summary_line(self):
        self.write("test_one.py", PASS)
        self.write("test_two.py", PASS)
        self.write("helper.py", FAIL)  # not test_*.py: never run
        result = run(self.dir)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        lines = result.stdout.strip().splitlines()
        self.assertEqual(len(lines), 1, result.stdout)
        self.assertIn("2 個檔", lines[0])
        self.assertIn("4 個測試", lines[0])
        self.assertIn("秒", lines[0])

    def test_a_failing_file_exits_nonzero_and_prints_its_full_output(self):
        self.write("test_ok.py", PASS)
        self.write("test_bad.py", FAIL)
        result = run(self.dir)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("test_bad.py", result.stdout)
        self.assertIn("boom-marker", result.stdout)
        self.assertIn("Traceback", result.stdout)
        self.assertNotIn("\n\nTraceback", result.stdout)  # Windows line ends not doubled into blank lines
        self.assertNotIn("test_ok.py", result.stdout)

    def markers(self) -> str:
        folder = self.dir / "markers"
        folder.mkdir()
        return str(folder)

    def test_files_run_at_the_same_time(self):
        markers = self.markers()
        for i in range(3):
            self.write(f"test_s{i}.py", TOGETHER.format(dir=markers, n=3))
        result = run(self.dir, "--jobs", "3")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_jobs_limits_how_many_run_at_once(self):
        markers = self.markers()
        for i in range(3):
            self.write(f"test_s{i}.py", ALONE.format(dir=markers))
        result = run(self.dir, "--jobs", "1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_a_stuck_file_times_out_and_does_not_hold_up_the_rest(self):
        self.write("test_ok.py", PASS)
        self.write("test_stuck.py", STUCK)
        result = run(self.dir, "--timeout", "10")  # run()'s own 120 s limit fails the test if the hour-long sleep is not cut
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("1/2 個檔失敗：test_stuck.py", result.stdout)
        self.assertIn("逾時", result.stdout)
        self.assertIn("10", result.stdout)

    def test_no_test_files_fails(self):
        result = run(self.dir)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("test_*.py", result.stdout)

    def test_default_jobs_caps_windows_oversubscription(self):
        from tools.parallel_unittest import default_jobs
        self.assertEqual(default_jobs(cpu_count=16, is_windows=True), 12)
        self.assertEqual(default_jobs(cpu_count=4, is_windows=True), 4)
        self.assertEqual(default_jobs(cpu_count=16, is_windows=False), 16)
        self.assertEqual(default_jobs(cpu_count=None, is_windows=True), 1)

    def test_large_multi_class_file_shards_in_parallel_and_preserves_counts(self):
        markers = self.markers()
        padding = "# " + ("x" * 90) + "\n"
        body = (
            "import time, unittest\n"
            "from pathlib import Path\n"
            f"D = Path({markers!r})\n"
            "class FirstCase(unittest.TestCase):\n"
            "    def test_one(self):\n"
            "        (D / 'first').touch()\n"
            "        deadline = time.monotonic() + 30\n"
            "        while len(list(D.iterdir())) < 2:\n"
            "            self.assertLess(time.monotonic(), deadline, 'second class never ran in parallel')\n"
            "            time.sleep(0.05)\n"
            "    def test_two(self): pass\n"
            "class SecondCase(unittest.TestCase):\n"
            "    def test_three(self):\n"
            "        (D / 'second').touch()\n"
            "        deadline = time.monotonic() + 30\n"
            "        while len(list(D.iterdir())) < 2:\n"
            "            self.assertLess(time.monotonic(), deadline, 'first class never ran in parallel')\n"
            "            time.sleep(0.05)\n"
            + (padding * 220)
        )
        self.write("test_big.py", body)
        result = run(self.dir, "--jobs", "2")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("1 個檔", result.stdout)
        self.assertIn("3 個測試", result.stdout)

    def test_sharded_file_failure_reports_file_name_and_output(self):
        padding = "# " + ("x" * 90) + "\n"
        body = (
            "import unittest\n"
            "class PassCase(unittest.TestCase):\n"
            "    def test_ok(self): pass\n"
            "class FailCase(unittest.TestCase):\n"
            "    def test_bad(self): self.assertEqual(1, 2, 'shard-boom')\n"
            + (padding * 220)
        )
        self.write("test_big_fail.py", body)
        result = run(self.dir, "--jobs", "2")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("1/1 個檔失敗：test_big_fail.py", result.stdout)
        self.assertIn("shard-boom", result.stdout)


if __name__ == "__main__":
    unittest.main()


class TestUserFolderIsolation(unittest.TestCase):
    def test_children_get_a_temp_yunstack_home(self):
        # tests never read or write the real ~/.yunstack
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "test_home.py").write_text(
                "import os, unittest\nfrom pathlib import Path\nclass T(unittest.TestCase):\n"
                "    def test_home(self):\n        home = os.environ.get('YUNSTACK_HOME')\n"
                "        self.assertTrue(home)\n        self.assertNotEqual(Path(home), Path.home() / '.yunstack')\n",
                encoding="utf-8")
            done = run(folder)
            self.assertEqual(done.returncode, 0, done.stdout)
