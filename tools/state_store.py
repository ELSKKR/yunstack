"""Where `.yunstack/state.json` is read from and written to.

- Slow-changing data (milestone, mode, specs, questions, decisions, ...) stays in `.yunstack/state.json`: version
 controlled, committed by the main session on the main branch.
- Live data the dispatch tools write all the time (RUNTIME_KEYS: registered sessions and what was seen of them, the
 coordinator that took over) goes to `.yunstack/state/runtime.json`, kept out of git by a `.gitignore` this module
 writes in that folder. Once that file exists its keys win; until then the ones in state.json are read, and the first
 write moves them (an old project migrates the first time a tool writes).
- On a feature branch that has not changed state.json since it left the main branch, the main branch's copy is read
 (the branch's copy is only as new as the branch); the same goes for the handoff file.

- Every write goes through one cross-process lock (`.yunstack/state/state.lock`) and an atomic file swap; a tool that
 reads, changes and writes back holds `locked(root)` around all three, so two writers at once never lose a change
 (021). The OS drops the lock of a process that dies, so a killed writer never blocks the next one. Only the same
 machine, a local disk and this version of the tools are covered (021).

Readers validate the data themselves (state_ctl.validate_state); this module only reads, merges and writes.
"""
from __future__ import annotations

import contextlib
import json
import os
import stat
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.git_cmd import STATE_REL, run_git, state_path

RUNTIME_KEYS = ("sessions", "coordinator")
RUNTIME_NAME = "runtime.json"
LOCK_NAME = "state.lock"
LOCK_TIMEOUT = 10.0  # seconds a writer waits for the lock before giving up with TimeoutError
_held = threading.local()  # lock files this thread holds -> depth, so a holder may call write_runtime inside


def runtime_path(root: Path | str) -> Path:
    return state_path(root).parent / "state" / RUNTIME_NAME


def _repo_of(root: Path | str) -> Path:
    return state_path(root).parent.parent  # inside a linked worktree: the main repository


def _main_branch(repo: Path) -> str:
    try:
        from tools.workflow_config import load_workflow_config
        return str((load_workflow_config(project_root=repo).get("git") or {}).get("main_branch") or "main")
    except Exception:  # a broken config is reported by the tools that read it
        return "main"


def main_copy(root: Path | str, rel: str) -> str | None:
    """The main branch's text of `rel` when HEAD is another branch that has not changed `rel` since it left the main
 branch and the working copy is unchanged too; None otherwise (on the main branch, outside git, or changed here)."""
    repo = _repo_of(root)
    if not (repo / ".git").exists():
        return None
    main = _main_branch(repo)
    head = run_git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    if head.returncode != 0 or head.stdout.strip() in (main, "HEAD"):
        return None
    dirty = run_git(repo, "status", "--porcelain", "--", rel)
    if dirty.returncode != 0 or dirty.stdout.strip():
        return None
    base = run_git(repo, "merge-base", main, "HEAD")
    if base.returncode != 0:
        return None
    blobs = [run_git(repo, "rev-parse", "--verify", "--quiet", f"{ref}:{rel}").stdout.strip()
             for ref in ("HEAD", base.stdout.strip())]
    if blobs[0] != blobs[1]:
        return None  # the branch changed it: its own copy is the one meant
    return _main_blob(repo, main, rel)


def _main_blob(repo: Path, main: str, rel: str) -> str | None:
    """The text of `rel` on the main branch when it is a file there (a folder or nothing gives None)."""
    kind = run_git(repo, "cat-file", "-t", f"{main}:{rel}")
    if kind.returncode != 0 or kind.stdout.strip() != "blob":
        return None
    shown = run_git(repo, "show", f"{main}:{rel}")
    return shown.stdout if shown.returncode == 0 else None


def read_state(root: Path | str) -> tuple[dict[str, Any] | None, str]:
    """state.json (the main branch's copy when the rule above says so) with the runtime keys laid over it;
 (None, why) when a file is missing or not JSON. Not validated."""
    path = state_path(root)
    text = main_copy(root, STATE_REL.as_posix())
    try:
        if text is None:
            if not path.is_file():
                return None, f"找不到 {path}（先跑 state_ctl.py init）"
            text = path.read_text(encoding="utf-8")
        data = json.loads(text)
    except (OSError, ValueError) as exc:
        return None, f"{path} 讀不了（{exc}）"
    runtime = runtime_path(root)
    if runtime.is_file() and isinstance(data, dict):
        try:
            live = json.loads(runtime.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return None, f"{runtime} 讀不了（{exc}）"
        if not isinstance(live, dict):
            return None, f"{runtime} 最外層不是物件（{type(live).__name__}）：刪掉它會改讀 state.json 的 sessions"
        for key in RUNTIME_KEYS:
            if key in live:
                data[key] = live[key]
    return data, ""


def _swap(path: Path, text: str) -> None:
    """Write `text` to a temp file of its own, then swap it in: a reader sees the old file or the new, never half.
 Called under the lock, so any other temp file of `path` is a leftover of a killed writer and is removed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    for stale in [*path.parent.glob(path.name + ".*.yunstack-tmp"), path.with_name(path.name + ".yunstack-tmp")]:
        try:
            stale.unlink(missing_ok=True)
        except OSError:  # e.g. read-only: a name of our own is used anyway
            pass
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode)
    except FileNotFoundError:
        mode = 0o644
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".yunstack-tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(temp, mode)  # mkstemp makes it owner-only; keep what the file had
        for attempt in range(20):
            try:
                os.replace(temp, path)
                return
            except PermissionError as exc:  # Windows: a reader has the target open this instant, or it is read-only
                if attempt == 19:
                    raise PermissionError(f"{path} 寫不進去（唯讀，或正被別的程式開著：{exc.strerror}）") from exc
                time.sleep(0.05)
    finally:
        try:  # the temp file may carry the target's read-only mode; a failed cleanup must not hide the real error
            os.chmod(temp, stat.S_IREAD | stat.S_IWRITE)
            os.unlink(temp)
        except OSError:
            pass


def _try_lock(handle: Any) -> bool:
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock(handle: Any) -> None:
    if os.name == "nt":
        import msvcrt
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextlib.contextmanager
def locked(root: Path | str, timeout: float | None = None):
    """Hold the state lock of `root` (reentrant in one thread); TimeoutError after `timeout` (LOCK_TIMEOUT) seconds."""
    path = runtime_path(root).parent / LOCK_NAME
    key = str(path.resolve())
    depth = _held.__dict__.setdefault("depth", {})
    if not path.parent.parent.is_dir():  # no .yunstack folder: no state to guard, and no folder to create
        yield
        return
    if depth.get(key):
        depth[key] += 1
        try:
            yield
        finally:
            depth[key] -= 1
        return
    _ignore_folder(path.parent)
    limit = LOCK_TIMEOUT if timeout is None else timeout
    with open(path, "a+b") as handle:
        deadline = time.monotonic() + limit
        while not _try_lock(handle):
            if time.monotonic() >= deadline:
                raise TimeoutError(f"等了 {limit:g} 秒還輪不到寫 {path.parent}（另一個工具正在寫狀態檔）")
            time.sleep(0.01)
        depth[key] = 1
        try:
            yield
        finally:
            depth[key] = 0
            _unlock(handle)


def _ignore_folder(folder: Path) -> None:
    ignore = folder / ".gitignore"
    if not ignore.exists():
        folder.mkdir(parents=True, exist_ok=True)
        ignore.write_text("*\n", encoding="utf-8")


def write_runtime(root: Path | str, data: dict[str, Any]) -> Path:
    """Write the runtime keys of `data` to runtime.json; state.json is not touched."""
    path = runtime_path(root)
    live = {key: data[key] for key in RUNTIME_KEYS if key in data}
    with locked(root):
        _swap(path, json.dumps(live, ensure_ascii=False, indent=2) + "\n")
    return path


def write_state(root: Path | str, data: dict[str, Any]) -> Path:
    """Write `data`: runtime keys to runtime.json, the rest to state.json (sessions left as an empty list)."""
    slow = {key: value for key, value in data.items() if key not in RUNTIME_KEYS}
    slow["sessions"] = []
    path = state_path(root)
    with locked(root):
        write_runtime(root, data)
        _swap(path, json.dumps(slow, ensure_ascii=False, indent=2) + "\n")
    return path


def handoff_file(root: Path | str, handoff: str, write: bool = True) -> str | None:
    """The handoff file a new main session reads: the main branch's copy (written under .yunstack/state/) when the
 rule above says so or the file is only on the main branch, else the file itself; None when there is none.
 With write=False (a dry run) the path is returned but the copy is not written."""
    repo = _repo_of(root)
    rel = Path(handoff).as_posix()
    local = Path(root) / handoff
    text = main_copy(root, rel)
    if text is None and not local.is_file() and (repo / ".git").exists():
        text = _main_blob(repo, _main_branch(repo), rel)
    if text is None:
        return str(local) if local.is_file() else None
    target = state_path(root).parent / "state" / Path(handoff).name
    if write:
        _ignore_folder(target.parent)
        target.write_text(text, encoding="utf-8")
    return str(target)
