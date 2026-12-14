"""Run every test_*.py in a folder as its own `python -m unittest` process, several at once.

Each file runs like `python -m unittest discover -s <folder> -p <file>`, from the current directory,
so a suite that passes here also passes run one file after another. Large or subprocess-heavy test
files are sharded across workers and scheduled heaviest-first to eliminate straggler tails.

Usage:
 python tools/parallel_unittest.py tests [--jobs N] [--timeout SECONDS]
"""
from __future__ import annotations

import argparse
import json
import locale
import os
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

DEFAULT_TIMEOUT = 300  # seconds per task
WINDOWS_DEFAULT_MAX_JOBS = 12  # avoids Windows subprocess/AV oversubscription on high-core hosts
SHARD_MIN_BYTES = 16_000  # shard large multi-class test files into parallel class buckets
HEAVY_SHARD_MIN_BYTES = 6_000  # subprocess/git-heavy test files shard even below 16 KB
HEAVY_METHOD_SPLIT_MIN = 8  # split a single-class heavy test file with >= 8 tests into method chunks
_HEAVY_MARKERS = ("subprocess", "make_repo", "TemplateRepoCase", "run_git", "start_server", "parallel_unittest")
_UNSET = object()

_DISCOVER_CODE = """
import json, sys, unittest
from pathlib import Path

def _run():
    folder = Path(sys.argv[1]).resolve()
    is_pkg = (folder / "__init__.py").is_file()
    top = str(Path.cwd().resolve()) if is_pkg else str(folder)
    if not is_pkg:
        sys.path.insert(0, top)
    out = {}
    for name in sys.argv[2:]:
        try:
            loader = unittest.TestLoader()
            suite = loader.discover(start_dir=str(folder), pattern=name, top_level_dir=top)
            by_cls = {}
            bad = False
            def walk(s):
                nonlocal bad
                for item in s:
                    if isinstance(item, unittest.TestSuite):
                        walk(item)
                    else:
                        cls = item.__class__
                        if cls.__module__ == "unittest.loader":
                            bad = True
                            return
                        key = f"{cls.__module__}.{cls.__qualname__}"
                        by_cls.setdefault(key, []).append(item.id())
            walk(suite)
            if not bad and by_cls:
                out[name] = sorted(by_cls.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        except Exception:
            pass
    print(json.dumps(out))

_run()
"""


def default_jobs(cpu_count: int | None | object = _UNSET, is_windows: bool | None = None) -> int:
    """Default worker count: caps Windows oversubscription where nested git/python spawns contend."""
    cores = os.cpu_count() if cpu_count is _UNSET else cpu_count
    count = max(1, int(cores) if isinstance(cores, int) else 1)
    win = (os.name == "nt") if is_windows is None else is_windows
    return min(count, WINDOWS_DEFAULT_MAX_JOBS) if win else count


def _is_heavy_file(path: Path) -> bool:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return any(marker in text for marker in _HEAVY_MARKERS)


def _discover_classes(folder: Path, names: list[str]) -> dict[str, list[list[object]]]:
    if not names:
        return {}
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _DISCOVER_CODE, str(folder), *names],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if proc.returncode != 0 or not proc.stdout.strip():
        return {}
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _build_tasks(folder: Path, names: list[str], jobs: int) -> list[tuple[float, str, list[str] | None]]:
    """Build (weight, file_name, unittest_targets_or_None) tasks ordered heaviest-first."""
    sizes = {name: (folder / name).stat().st_size for name in names}
    heavy = {name: _is_heavy_file(folder / name) for name in names}
    candidates = [
        name for name in names
        if sizes[name] >= SHARD_MIN_BYTES or (heavy[name] and sizes[name] >= HEAVY_SHARD_MIN_BYTES)
    ] if jobs > 1 else []
    discovered = _discover_classes(folder, candidates)
    tasks: list[tuple[float, str, list[str] | None]] = []
    for name in names:
        size = sizes[name]
        is_heavy = heavy[name]
        weight_scale = 4.0 if is_heavy else 1.0
        classes = discovered.get(name)
        units: list[tuple[int, list[str]]] = []
        if jobs > 1 and isinstance(classes, list) and classes:
            single_class = len(classes) == 1
            for cls_name, method_ids in classes:
                methods = [str(m) for m in method_ids] if isinstance(method_ids, list) else []
                count = len(methods)
                if is_heavy and single_class and count >= HEAVY_METHOD_SPLIT_MIN:
                    chunks = min(3, max(2, count // 6))
                    step = (count + chunks - 1) // chunks
                    for pos in range(0, count, step):
                        part = methods[pos:pos + step]
                        if part:
                            units.append((len(part), part))
                elif count > 0:
                    units.append((count, [str(cls_name)]))
        if jobs > 1 and len(units) >= 2:
            total_tests = sum(count for count, _ in units)
            if is_heavy and size >= SHARD_MIN_BYTES:
                shard_count = min(len(units), jobs, max(2, min(4, size // 12_000 + 1)))
            else:
                shard_count = min(len(units), jobs, 2)
            buckets: list[tuple[int, list[str]]] = [(0, []) for _ in range(shard_count)]
            for count, targets in sorted(units, key=lambda u: -u[0]):
                buckets.sort(key=lambda item: item[0])
                load, items = buckets[0]
                items.extend(targets)
                buckets[0] = (load + count, items)
            for load, items in buckets:
                if items:
                    weight = weight_scale * max(size, 8_000) * (load / max(1, total_tests))
                    tasks.append((weight, name, items))
        else:
            tasks.append((weight_scale * float(size), name, None))
    tasks.sort(key=lambda item: (-item[0], item[1]))
    return tasks


def run_task(folder: Path, name: str, targets: list[str] | None, timeout: float) -> tuple[str, bool, str]:
    """(file name, passed, its whole output)."""
    is_pkg = (folder / "__init__.py").is_file()
    env = None
    if targets is None:
        cmd = [sys.executable, "-m", "unittest", "discover", "-s", str(folder), "-p", name]
    else:
        cmd = [sys.executable, "-m", "unittest", *targets]
        if not is_pkg:
            existing = os.environ.get("PYTHONPATH", "")
            folder_str = str(folder.resolve())
            env = {**os.environ, "PYTHONPATH": f"{folder_str}{os.pathsep}{existing}" if existing else folder_str}
    with tempfile.TemporaryFile() as out:  # a file, not a pipe: a leftover grandchild cannot block the read
        proc = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT, env=env)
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


def run_file(folder: Path, name: str, timeout: float) -> tuple[str, bool, str]:
    """(file name, passed, its whole output)."""
    return run_task(folder, name, None, timeout)


def _warm_git_cache(folder: Path, cache_dir: str) -> None:
    """Pre-seed shared base git repos once before workers fan out, avoiding redundant git init/commit per process."""
    if not (folder / "git_repo.py").is_file():
        return
    env = {**os.environ, "YUNSTACK_GIT_CACHE_DIR": cache_dir}
    try:
        subprocess.run(
            [sys.executable, "-c", "from tests.git_repo import warm_base_cache; warm_base_cache()"],
            capture_output=True,
            timeout=30,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", type=Path)
    parser.add_argument("--jobs", type=int, default=default_jobs(), help="同時跑幾個任務（Windows 預設上限 12，其餘為 CPU 核數）")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help=f"每項秒數上限（預設 {DEFAULT_TIMEOUT}）")
    args = parser.parse_args(argv)

    names = sorted(p.name for p in args.folder.glob("test_*.py"))
    if not names:
        print(f"[FAIL] {args.folder} 裡沒有 test_*.py")
        return 1
    jobs = max(1, args.jobs)
    start = time.perf_counter()
    home = tempfile.TemporaryDirectory(prefix="yunstack-home-")  # tests never touch the real ~/.yunstack
    git_cache = tempfile.TemporaryDirectory(prefix="yunstack-git-cache-")
    prev_home = os.environ.get("YUNSTACK_HOME")
    prev_git_cache = os.environ.get("YUNSTACK_GIT_CACHE_DIR")
    os.environ["YUNSTACK_HOME"] = home.name
    os.environ["YUNSTACK_GIT_CACHE_DIR"] = git_cache.name
    try:
        with home, git_cache:
            _warm_git_cache(args.folder, git_cache.name)
            tasks = _build_tasks(args.folder, names, jobs)
            with ThreadPoolExecutor(max_workers=jobs) as pool:
                task_results = list(pool.map(lambda t: run_task(args.folder, t[1], t[2], args.timeout), tasks))
    finally:
        if prev_home is None:
            os.environ.pop("YUNSTACK_HOME", None)
        else:
            os.environ["YUNSTACK_HOME"] = prev_home
        if prev_git_cache is None:
            os.environ.pop("YUNSTACK_GIT_CACHE_DIR", None)
        else:
            os.environ["YUNSTACK_GIT_CACHE_DIR"] = prev_git_cache
    seconds = time.perf_counter() - start

    grouped: dict[str, list[tuple[bool, str]]] = {name: [] for name in names}
    for name, passed, output in task_results:
        grouped[name].append((passed, output))

    failed: list[tuple[str, str]] = []
    all_outputs: list[str] = []
    for name in names:
        shards = grouped[name]
        all_outputs.extend(output for _, output in shards)
        if not all(passed for passed, _ in shards):
            fail_out = "\n".join(output.rstrip() for passed, output in shards if not passed)
            failed.append((name, fail_out))

    for name, output in failed:
        print(f"===== [FAIL] {name} =====\n{output.rstrip()}\n")
    if failed:
        print(f"[FAIL] {len(failed)}/{len(names)} 個檔失敗：{'、'.join(name for name, _ in failed)}（{seconds:.1f} 秒）")
        return 1
    tests = sum(int(m.group(1)) for output in all_outputs for m in re.finditer(r"^Ran (\d+) tests?", output, re.M))
    print(f"[PASS] {len(names)} 個檔、{tests} 個測試，全部通過，{seconds:.1f} 秒")
    return 0


if __name__ == "__main__":
    sys.exit(main())
