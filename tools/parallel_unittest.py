"""Run every test_*.py in a folder as its own `python -m unittest` process, several at once.

Each file runs exactly like `python -m unittest discover -s <folder> -p <file>`, from the current directory,
so a suite that passes here also passes run one file after another.

Usage:
 python tools/parallel_unittest.py tests [--jobs N] [--timeout SECONDS]
"""
from __future__ import annotations

import argparse
import locale
import os
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

DEFAULT_TIMEOUT = 300  # seconds per file; the slowest file takes about 15 s alone


def run_file(folder: Path, name: str, timeout: float) -> tuple[str, bool, str]:
    """(file name, passed, its whole output)."""
    with tempfile.TemporaryFile() as out:  # a file, not a pipe: a leftover grandchild cannot block the read
        proc = subprocess.Popen([sys.executable, "-m", "unittest", "discover", "-s", str(folder), "-p", name],
                                stdout=out, stderr=subprocess.STDOUT)
        try:
            passed = proc.wait(timeout=timeout) == 0
            note = ""
        except subprocess.TimeoutExpired:
            proc.kill()  # ponytail: kills only the direct child; kill the process tree if stuck grandchildren pile up
            proc.wait()
            passed, note = False, f"\n逾時：超過 {timeout:g} 秒沒跑完，已中止（--timeout 可調）"
        out.seek(0)
        text = out.read().decode(locale.getpreferredencoding(False), errors="replace").replace("\r\n", "\n")
        return name, passed, text + note


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", type=Path)
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 1, help="同時跑幾個檔（預設 CPU 核數）")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help=f"每檔秒數上限（預設 {DEFAULT_TIMEOUT}）")
    args = parser.parse_args(argv)

    names = sorted(p.name for p in args.folder.glob("test_*.py"))
    if not names:
        print(f"[FAIL] {args.folder} 裡沒有 test_*.py")
        return 1
    start = time.perf_counter()
    home = tempfile.TemporaryDirectory(prefix="yunstack-home-")  # tests never touch the real ~/.yunstack
    os.environ["YUNSTACK_HOME"] = home.name
    with home, ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        results = list(pool.map(lambda name: run_file(args.folder, name, args.timeout), names))
    seconds = time.perf_counter() - start

    failed = [(name, output) for name, passed, output in results if not passed]
    for name, output in failed:
        print(f"===== [FAIL] {name} =====\n{output.rstrip()}\n")
    if failed:
        print(f"[FAIL] {len(failed)}/{len(names)} 個檔失敗：{'、'.join(name for name, _ in failed)}（{seconds:.1f} 秒）")
        return 1
    tests = sum(int(m.group(1)) for _, _, output in results for m in re.finditer(r"^Ran (\d+) tests?", output, re.M))
    print(f"[PASS] {len(names)} 個檔、{tests} 個測試，全部通過，{seconds:.1f} 秒")
    return 0


if __name__ == "__main__":
    sys.exit(main())
