"""Run the project's verification.checks in order and stop at the first failure.

One runner for the Stop hook, the verify Skill, ship and CI, so they never drift apart.
This CLI runs every check; the Stop hook leaves out verification.slow_checks (fast_checks).
A leading `python` runs with the current interpreter. Checks are not timed.

Usage:
 python tools/run_checks.py [--summary] [--tail N] # in the project root; reads .yunstack/workflow.yaml
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.git_cmd import GIT_MISSING, WORKTREES_PREFIX, git_missing, run_git
from tools.workflow_config import load_workflow_config, validate_config

WORKSPACES_EXCLUDE = f":(exclude){WORKTREES_PREFIX.rstrip('/')}"


def _workspaces_pathspec(repo: Path) -> list[str]:
    """Extra `git add` arguments that keep workspaces inside the project out of the tree. When git already ignores the
 folder, `add -A` skips it and naming it in a pathspec would fail ("paths are ignored"), so nothing is added."""
    ignored = run_git(repo, "check-ignore", "-q", WORKTREES_PREFIX)
    return [] if ignored.returncode == 0 else ["--", ".", WORKSPACES_EXCLUDE]

TAIL_LINES = 20
STATE_FILE = Path(".yunstack") / "state" / "stop_checks.json"
# the tree that last passed every verification.checks command (written by run_checks.py,
# and by the Stop hook only when it actually ran the full checks with no slow_checks skipped).
FULL_GREEN_FILE = Path(".yunstack") / "state" / "run_checks.json"
EVIDENCE_FILENAMES = frozenset({
    "proof.md", "review.md", "tdd-red.md", "decisions.md", "overview.md", "report.html", "acceptance.md",
})


def is_evidence_path(rel_path: str) -> bool:
    """True for spec-folder evidence files (specs/<spec>/proof.md, review.md, tdd-red.md, decisions.md, etc.)."""
    parts = Path(rel_path.replace("\\", "/")).parts
    if len(parts) == 3 and parts[0] == "specs" and parts[2] in EVIDENCE_FILENAMES:
        return True
    return len(parts) >= 4 and parts[0] == "specs" and parts[2] == "shots"


def _argv(command: str) -> list[str]:
    # shortcut: POSIX quoting, so write paths in checks with forward slashes; switch parsers if a Windows-only check needs backslashes.
    argv = shlex.split(command)
    if argv and argv[0] == "python":
        argv[0] = sys.executable
    return argv


def load_verification(repo: Path) -> dict:
    """The project's verification settings; ValueError with a readable reason when the config is unusable."""
    try:
        cfg = load_workflow_config(project_root=repo)
    except (OSError, ValueError) as exc:
        raise ValueError(f"無法讀取 .yunstack/workflow.yaml：{exc}") from exc
    errors = [e for e in validate_config(cfg) if e.startswith("verification")]
    if errors:
        raise ValueError("；".join(errors))
    return cfg.get("verification", {})


def working_tree_id(repo: Path, *, ignore_evidence: bool = False) -> str:
    """Git tree hash of the working tree (tracked + untracked, minus ignored), without touching the real index.

    When `ignore_evidence` is True, spec-folder evidence files (proof.md, review.md, tdd-red.md, decisions.md, etc.)
    are excluded from the temporary index so writing delivery evidence never invalidates a full-green check pass.
    """
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")}

        def git(*args: str) -> str:
            result = run_git(repo, *args, env=env)
            if git_missing(result):
                raise FileNotFoundError(GIT_MISSING)  # callers say so instead of a Traceback
            if result.returncode != 0:
                raise subprocess.CalledProcessError(result.returncode, result.args, result.stdout, result.stderr)
            return result.stdout.strip()

        git("read-tree", "HEAD")
        git("add", "-A", *_workspaces_pathspec(repo))  # workspaces inside the project are not its change
        if ignore_evidence and (repo / "specs").is_dir():
            listed = git("ls-files", "--", "specs").splitlines()
            evidence = [p for p in listed if is_evidence_path(p)]
            if evidence:
                git("rm", "--cached", "-q", "--", *evidence)
        return git("write-tree")


def working_tree_ids(repo: Path) -> tuple[str, str]:
    """Compute `(full_tree_id, verification_tree_id)` in a single temporary git index."""
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")}

        def git(*args: str) -> str:
            result = run_git(repo, *args, env=env)
            if git_missing(result):
                raise FileNotFoundError(GIT_MISSING)
            if result.returncode != 0:
                raise subprocess.CalledProcessError(result.returncode, result.args, result.stdout, result.stderr)
            return result.stdout.strip()

        git("read-tree", "HEAD")
        git("add", "-A", *_workspaces_pathspec(repo))  # workspaces inside the project are not its change
        full = git("write-tree")
        if (repo / "specs").is_dir():
            listed = git("ls-files", "--", "specs").splitlines()
            evidence = [p for p in listed if is_evidence_path(p)]
            if evidence:
                git("rm", "--cached", "-q", "--", *evidence)
                return full, git("write-tree")
        return full, full


def verification_tree_id(repo: Path) -> str:
    """Git tree hash of all non-evidence files (code, tests, config, spec.md) for shared full-green tracking."""
    return working_tree_id(repo, ignore_evidence=True)


def record_green(repo: Path, tree: str) -> None:
    """Remember this working tree as all green, so the Stop hook skips rerunning the checks on it."""
    path = repo / STATE_FILE
    state = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    state["last_green_tree"] = tree
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def record_full_green(repo: Path, tree: str) -> None:
    """Remember this working tree as passing the full verification.checks."""
    path = repo / FULL_GREEN_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"tree": tree}), encoding="utf-8")


def last_full_green(repo: Path) -> str | None:
    try:
        data = json.loads((repo / FULL_GREEN_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data.get("tree") if isinstance(data, dict) else None


def fast_checks(verification: dict) -> list[str]:
    """verification.checks without verification.slow_checks: what the per-turn Stop hook runs."""
    slow = verification.get("slow_checks") or []
    return [c for c in verification.get("checks") or [] if c not in slow]


def run_checks(repo: Path, commands: list[str], timeout: float | None = None, tail_lines: int = TAIL_LINES) -> tuple[bool, str]:
    """Return (passed, tail of the first failing check's output).

 timeout is verification.check_timeout_seconds: a check running longer is stopped and fails.
 """
    for command in commands:
        # ponytail: kills only the check itself; a grandchild holding the pipes can still delay this on Windows.
        try:
            result = subprocess.run(
                _argv(command), cwd=repo, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:  # subprocess.run kills the child before raising
            result = subprocess.CompletedProcess(command, 1, "", f"跑超過 {timeout} 秒被停掉（verification.check_timeout_seconds）")
        if result.returncode != 0:
            lines = (result.stdout + result.stderr).strip().splitlines()
            return False, "\n".join([f"$ {command}", *lines[-tail_lines:]])
    return True, ""


def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"必須是正整數，收到：{raw!r}") from exc
    if value < 1:
        raise argparse.ArgumentTypeError(f"必須是 ≥ 1 的整數，收到：{raw!r}")
    return value


def main(argv: list[str] | None = None) -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    parser = argparse.ArgumentParser(description="依序執行 verification.checks 並在失敗時保留非 0 結束碼")
    parser.add_argument("--summary", action="store_true", help="精簡摘要模式（通過只印合計，失敗保留非 0 結束碼）")
    parser.add_argument("--tail", type=_positive_int, default=TAIL_LINES, metavar="N",
                        help=f"失敗輸出最多顯示最後 N 行（預設 {TAIL_LINES}）")
    args = parser.parse_args(argv)

    repo = Path.cwd()
    try:
        verification = load_verification(repo)
    except ValueError as exc:
        print(f"[FAIL] verification 設定無效：{exc}")
        sys.exit(1)
    checks = verification.get("checks", [])
    if not checks:
        print("[WARN] verification.checks 是空的，沒有檢查可跑；請在 .yunstack/workflow.yaml 填入測試指令")
        return
    try:
        tree = verification_tree_id(repo)  # before the checks run, ignoring spec evidence files
    except OSError as exc:
        print(f"[WARN] {exc}：照跑檢查，但全綠不記錄，Stop hook 下回合會重跑")
        tree = None
    except subprocess.CalledProcessError:
        tree = None  # not a git repo or no commit yet: nothing to mark
    total = len(checks)
    started_at = dt.datetime.now().astimezone()
    all_passed = False
    try:
        for idx, command in enumerate(checks, start=1):
            passed, tail = run_checks(repo, [command], timeout=verification["check_timeout_seconds"], tail_lines=args.tail)
            if not passed:
                if args.summary:
                    print(f"[FAIL] 第 {idx}/{total} 條失敗：{command}\n{tail}")
                else:
                    print(f"[FAIL] {command}\n{tail}")
                sys.exit(1)
            if not args.summary:
                print(f"[PASS] {command}")
        all_passed = True
    finally:
        if (repo / ".yunstack").is_dir():
            from tools.state_ctl import record_timeline_event

            ended_at = dt.datetime.now().astimezone()
            record_timeline_event(repo, "tests_start", detail=f"run_checks ({total})", at=started_at)
            record_timeline_event(
                repo, "tests_end", detail="pass" if all_passed else "fail", at=ended_at,
            )
    if args.summary:
        print(f"[PASS] {total}/{total} 條檢查全過")
    if tree:
        record_green(repo, tree)
        record_full_green(repo, tree)


if __name__ == "__main__":
    main()
