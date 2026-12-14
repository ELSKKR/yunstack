"""Give each agent its own git worktree and a free port, so parallel agents never touch each other's files.

The worktree goes next to the project, in <project>-sandboxes/<name>, on a new branch sandbox/<name>.
--base checks out an older commit instead of HEAD: that is how "before" screenshots are taken.

Usage (in the project root):
  python sandbox_worktree.py create <name> [--base <commit>]
  python sandbox_worktree.py remove <path>
create prints path=, branch= and port= lines. remove clears read-only marks first (a synced folder may set them),
then says 已移除 only when both the folder and git's worktree entry are gone; otherwise it exits 1 naming
which one is left.
"""
from __future__ import annotations

import argparse
import ctypes
import fnmatch
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
from pathlib import Path

NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def free_port() -> int:
    # ponytail: free when asked, not reserved; another program may take it before the agent starts its server.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def git(cwd: Path, *args: str) -> str:
    try:
        result = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(f"找不到 git（沒裝或不在 PATH）：{exc}") from None
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"git {' '.join(args)} failed")
    return result.stdout.strip()


def _hidden_patterns(worktree: Path) -> list[str]:
    """Read `review.blackbox.hidden_files` from the project config; defaults to ['proof.md'] only when
    `tools.workflow_config` or the project's config/presets are missing (standalone copy). Config errors fail loud."""
    parents = Path(__file__).resolve().parents
    yunstack_root = parents[3] if len(parents) > 3 else None
    if yunstack_root and (yunstack_root / "tools" / "workflow_config.py").is_file() and str(yunstack_root) not in sys.path:
        sys.path.insert(0, str(yunstack_root))
    try:
        from tools.workflow_config import load_valid_config
    except ImportError:
        return ["proof.md"]
    cfg_file = worktree / ".yunstack" / "workflow.yaml"
    try:
        cfg = load_valid_config(project_root=worktree)
    except FileNotFoundError as exc:
        if not cfg_file.is_file():
            return ["proof.md"]
        raise RuntimeError(
            f"讀取 .yunstack/workflow.yaml 失敗，無法確認 review.blackbox.hidden_files：{exc}"
        ) from None
    except (OSError, ValueError) as exc:
        raise RuntimeError(
            f"讀取 .yunstack/workflow.yaml 失敗，無法確認 review.blackbox.hidden_files：{exc}"
        ) from None
    return [str(p) for p in ((cfg.get("review") or {}).get("blackbox") or {}).get("hidden_files") or []]


def _blackbox_spec_dir(worktree: Path, spec: str) -> Path:
    """Resolve `--blackbox-spec` inside `worktree` and reject empty, absolute, root, or escaping paths."""
    if not spec or not spec.strip():
        raise RuntimeError("--blackbox-spec 不能是空的")
    if Path(spec).is_absolute() or bool(Path(spec).drive) or spec.startswith(("/", "\\")):
        raise RuntimeError(f"--blackbox-spec 不能超出 worktree：{spec}")
    root = worktree.resolve()
    spec_dir = (worktree / spec).resolve()
    try:
        rel = spec_dir.relative_to(root)
    except ValueError:
        raise RuntimeError(f"--blackbox-spec 不能超出 worktree：{spec}") from None
    if rel == Path("."):
        raise RuntimeError(f"--blackbox-spec 必須指向工作區內的規格子資料夾：{spec}")
    return spec_dir


def hide_blackbox_files(worktree: Path, spec: str, patterns: list[str] | None = None) -> list[str]:
    """Remove `review.blackbox.hidden_files` from the isolated worktree's spec folder so
    non-claude testers without a pre-read hook cannot read implementer evidence."""
    root = worktree.resolve()
    spec_dir = _blackbox_spec_dir(worktree, spec)
    pats = _hidden_patterns(worktree) if patterns is None else patterns
    if not spec_dir.is_dir():
        return []
    removed: list[str] = []
    for file in sorted(spec_dir.rglob("*")):
        if not file.is_file():
            continue
        if any(fnmatch.fnmatchcase(file.name.lower(), pattern.lower()) for pattern in pats):
            try:
                if not os.access(file, os.W_OK):
                    os.chmod(file, stat.S_IWRITE | stat.S_IREAD)
            except OSError:
                pass
            file.unlink()
            removed.append(file.relative_to(root).as_posix())
    return removed


def _clear_readonly(path: Path, is_dir: bool = False) -> None:
    """Clear read-only attributes on a file or directory (handles Windows FILE_ATTRIBUTE_READONLY too)."""
    if os.name == "nt":
        try:
            attrs = ctypes.windll.kernel32.GetFileAttributesW(str(path))
            if attrs != -1 and (attrs & 0x1):  # FILE_ATTRIBUTE_READONLY
                ctypes.windll.kernel32.SetFileAttributesW(str(path), attrs & ~0x1)
        except Exception:
            pass
        try:
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass
    else:
        try:
            os.chmod(path, 0o700 if is_dir else 0o600)
        except OSError:
            pass


def _make_writable(target: Path) -> None:
    if not target.exists():
        return
    _clear_readonly(target, is_dir=target.is_dir())
    for folder, dirs, files in os.walk(target, topdown=True):
        folder_path = Path(folder)
        _clear_readonly(folder_path, is_dir=True)
        for name in dirs:
            _clear_readonly(folder_path / name, is_dir=True)
        for name in files:
            _clear_readonly(folder_path / name, is_dir=False)


def _force_rmtree(target: Path) -> None:
    """Delete a directory tree even when Windows read-only bits exist on nested files or folders."""
    if not target.exists():
        return
    _make_writable(target)

    def _on_error(func, raw_path, _exc):
        p = Path(raw_path)
        _clear_readonly(p, is_dir=p.is_dir())
        if p.parent.exists():
            _clear_readonly(p.parent, is_dir=True)
        func(raw_path)

    if sys.version_info >= (3, 12):
        shutil.rmtree(target, onexc=_on_error)
    else:
        shutil.rmtree(target, onerror=_on_error)


def _cleanup_failed_create(root: Path, path: Path, branch: str) -> None:
    """Undo a partially created worktree and branch when a post-add step fails."""
    if path.exists():
        _make_writable(path)
        try:
            git(root, "worktree", "remove", "--force", str(path))
        except RuntimeError:
            pass
        if path.exists():
            try:
                _force_rmtree(path)
            except OSError:
                pass
    try:
        git(root, "worktree", "prune")
    except RuntimeError:
        pass
    try:
        git(root, "branch", "-D", branch)
    except RuntimeError:
        pass


def create(cwd: Path, name: str, base: str = "HEAD", blackbox_spec: str | None = None) -> dict[str, str]:
    root = Path(git(cwd, "rev-parse", "--show-toplevel"))
    path = root.parent / f"{root.name}-sandboxes" / name
    branch = f"sandbox/{name}"
    if blackbox_spec is not None:
        _blackbox_spec_dir(path, blackbox_spec)
    git(root, "worktree", "add", "-q", "-b", branch, str(path), base)
    try:
        info = {"path": str(path), "branch": branch, "port": str(free_port())}
        if blackbox_spec is not None:
            info["hidden"] = ",".join(hide_blackbox_files(path, blackbox_spec))
    except Exception:
        _cleanup_failed_create(root, path, branch)
        raise
    return info


def _registered(cwd: Path) -> list[Path]:
    """Every worktree git lists, the main folder first; the same answer from any folder of the project."""
    listed = git(cwd, "worktree", "list", "--porcelain")
    return [Path(line[len("worktree "):]).resolve() for line in listed.splitlines() if line.startswith("worktree ")]


def _is_locked(cwd: Path, target: Path) -> bool:
    """True when git worktree list --porcelain marks `target` as locked."""
    listed = git(cwd, "worktree", "list", "--porcelain")
    current: Path | None = None
    for line in listed.splitlines():
        if line.startswith("worktree "):
            current = Path(line[len("worktree "):]).resolve()
        elif line == "locked" or line.startswith("locked "):
            if current == target:
                return True
        elif not line.strip():
            current = None
    return False


def remove(cwd: Path, path: str) -> list[str]:
    """Remove one linked worktree; returns what is still there (empty = removed). Nothing is touched before the
    target is known to be a linked worktree: run from inside one, --show-toplevel names that worktree, not the
    main folder (review round 1 #4)."""
    main, *linked = _registered(cwd)
    target = Path(path).resolve()
    if target == main:
        raise RuntimeError(f"{target} 是主資料夾，不是另開的 worktree：不移除")
    if target not in linked:
        raise RuntimeError(f"{target} 不是這個專案登記的 worktree（git worktree list 看得到的才移除）")
    locked = _is_locked(main, target)
    _make_writable(target)
    reason = ""
    if target.exists():
        try:
            git(main, "worktree", "remove", "--force", str(target))
        except RuntimeError as exc:
            reason = f"（git：{exc}）"
        if target.exists() and not locked:
            try:
                _force_rmtree(target)
                reason = ""
            except OSError as exc:
                reason = f"（刪除殘留目錄失敗：{exc}）"
    if not target.exists():
        git(main, "worktree", "prune")  # folder gone (now or before): drop the entry that points at it
    left = []
    if target.exists():
        left.append(f"資料夾還在：{target}{reason}")
    if target in _registered(main):
        left.append(f"git 的 worktree 登記還在：{target}{reason}")
    return left


def _name(value: str) -> str:
    if not NAME_RE.fullmatch(value):
        raise argparse.ArgumentTypeError("只能用英數字、點、底線、連字號，且不能以點開頭")
    return value


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")  # Chinese messages stay readable when a Windows parent reads the pipe
    parser = argparse.ArgumentParser(description="每個 agent 一個獨立的 git worktree")
    sub = parser.add_subparsers(dest="action", required=True)
    make = sub.add_parser("create")
    make.add_argument("name", type=_name)
    make.add_argument("--base", default="HEAD", help="從這個 commit 開（預設 HEAD）")
    make.add_argument("--blackbox-spec", help="結果驗收規格路徑（例 specs/005-demo）：移除工作區裡 review.blackbox.hidden_files")
    drop = sub.add_parser("remove", help="移除一個 worktree：資料夾與 git 登記都沒了才報成功")
    drop.add_argument("path")
    args = parser.parse_args(argv)
    if args.action == "remove":
        try:
            left = remove(Path.cwd(), args.path)
        except RuntimeError as exc:
            print(f"[FAIL] {exc}", file=sys.stderr)
            return 1
        if left:
            print("[FAIL] 沒有完全移除：\n" + "\n".join(f"- {item}" for item in left), file=sys.stderr)
            return 1
        print(f"[OK] 已移除 {Path(args.path).resolve()}（資料夾與 git 登記都沒了）")
        return 0
    try:
        info = create(Path.cwd(), args.name, args.base, blackbox_spec=args.blackbox_spec)
    except RuntimeError as exc:
        print(exc, file=sys.stderr)
        return 1
    for key, value in info.items():
        print(f"{key}={value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
