"""Give each agent its own git worktree and a free port, so parallel agents never touch each other's files.

The worktree goes inside the project, in .claude/worktrees/<name> (where Claude Code puts its own worktrees),
on a new branch sandbox/<name>. That folder is added to .git/info/exclude unless git already ignores it, so the
main checkout's `git status` stays clean. Workspaces older versions made one level above the project can still
be fetched and removed; they are never moved or deleted on their own.
--base checks out an older commit instead of HEAD: that is how "before" screenshots are taken.

Usage (in the project root):
  python sandbox_worktree.py create <name> [--base <commit>]
  python sandbox_worktree.py fetch <path> [--branch <name>] [--force]
  python sandbox_worktree.py remove <path>
create prints path=, branch= and port= lines. remove clears read-only marks first (a synced folder may set them),
then says 已移除 only when both the folder and git's worktree entry are gone; otherwise it exits 1 naming
which one is left.
"""
from __future__ import annotations

import argparse
import ctypes
import fnmatch
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
CLONE_MARKER_NAME = "yunstack-sandbox-clone.json"
VALID_MODES = ("worktree", "clone")
WORKTREES_DIR = (".claude", "worktrees")  # inside the project, one level: <project>/.claude/worktrees/<name>
LEGACY_DIR_SUFFIX = "-sandboxes"  # older versions put workspaces in a folder beside the project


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


def _cleanup_failed_create(root: Path, path: Path, branch: str, *, mode: str = "worktree") -> None:
    """Undo a partially created worktree/clone and branch when a post-add step fails."""
    if path.exists():
        _make_writable(path)
        if mode == "worktree":
            try:
                git(root, "worktree", "remove", "--force", str(path))
            except RuntimeError:
                pass
        if path.exists():
            try:
                _force_rmtree(path)
            except OSError:
                pass
    if mode == "worktree":
        try:
            git(root, "worktree", "prune")
        except RuntimeError:
            pass
        try:
            git(root, "branch", "-D", branch)
        except RuntimeError:
            pass


def worktrees_dir(root: Path) -> Path:
    return root.joinpath(*WORKTREES_DIR)


def _check_name(name: object) -> str:
    """One folder name: letters, digits, '.', '_', '-'; no leading dot, no '..', no path separator."""
    if not isinstance(name, str) or not NAME_RE.fullmatch(name) or ".." in name:
        raise RuntimeError(f"工作區名稱不合法：{name!r}（只能用英數字、點、底線、連字號，不能以點開頭、不能含 ..）")
    return name


def _workspace_path(root: Path, name: str) -> Path:
    parent = worktrees_dir(root)
    path = parent / _check_name(name)
    if path.resolve().parent != parent.resolve():
        raise RuntimeError(f"工作區名稱會跑出 {parent}：{name!r}")
    return path


def _ensure_excluded(root: Path, name: str) -> None:
    """Add `.claude/worktrees/` to the repo's local .git/info/exclude unless git already ignores the folder.

    Local only (never committed), so a workspace inside the project neither shows in `git status` nor gets
    picked up by `git add -A` in the main checkout."""
    rel = "/".join((*WORKTREES_DIR, name))
    try:
        probe = subprocess.run(["git", "-C", str(root), "check-ignore", "-q", rel], capture_output=True)
    except OSError as exc:
        raise RuntimeError(f"找不到 git（沒裝或不在 PATH）：{exc}") from None
    if probe.returncode == 0:
        return
    common = Path(git(root, "rev-parse", "--git-common-dir"))
    exclude = (common if common.is_absolute() else root / common) / "info" / "exclude"
    line = "/" + "/".join(WORKTREES_DIR) + "/"
    try:
        text = exclude.read_text(encoding="utf-8") if exclude.is_file() else ""
        if line in text.splitlines():
            return
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with exclude.open("a", encoding="utf-8") as fh:
            fh.write(("" if not text or text.endswith("\n") else "\n") + line + "\n")
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"無法把 {line} 寫進 {exclude}：{exc}") from None


def _resolve_mode(mode: str | None, engine: str | None) -> str:
    if mode is not None:
        if mode not in VALID_MODES:
            raise RuntimeError(f"不支援的工作區模式 {mode!r}（允許：{', '.join(VALID_MODES)}）")
        return mode
    if engine and engine.strip().lower() == "antigravity":
        return "clone"
    return "worktree"


def _clone_marker_path(target: Path) -> Path:
    return target / ".git" / CLONE_MARKER_NAME


def _is_managed_clone(main: Path, target: Path) -> bool:
    """True only when `target` is a standalone clone directly inside `<main>/.claude/worktrees` (or the older
 folder beside the project) stamped for `main`."""
    resolved_main = main.resolve()
    resolved_target = target.resolve()
    parents = (worktrees_dir(resolved_main).resolve(),
               (resolved_main.parent / f"{resolved_main.name}{LEGACY_DIR_SUFFIX}").resolve())
    if resolved_target.parent not in parents or not (resolved_target / ".git").is_dir():
        return False
    marker = _clone_marker_path(resolved_target)
    if not marker.is_file():
        return False
    try:
        meta = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(meta, dict) or meta.get("managed") is not True or meta.get("mode") != "clone":
        return False
    recorded_main = meta.get("main_repo")
    return isinstance(recorded_main, str) and Path(recorded_main).resolve() == resolved_main


def _create_standalone_clone(root: Path, path: Path, branch: str, base: str, name: str) -> None:
    if path.exists():
        raise RuntimeError(f"目標完整複本資料夾已存在：{path}")
    base_sha = git(root, "rev-parse", "--verify", f"{base}^{{commit}}")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        cloned = subprocess.run(
            ["git", "clone", "--no-hardlinks", "--quiet", str(root), str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        if cloned.returncode != 0:
            if path.exists():
                _force_rmtree(path)
            # Fallback for restricted sandboxes where local `git-upload-pack` transport is blocked
            with tempfile.TemporaryDirectory(prefix="yunstack-bundle-") as btmp:
                bundle = Path(btmp) / "repo.bundle"
                git(root, "bundle", "create", str(bundle), "--all")
                path.mkdir(parents=True, exist_ok=True)
                git(path, "init", "-q")
                git(path, "remote", "add", "origin", str(root.resolve()))
                git(path, "bundle", "unbundle", str(bundle))
        git(path, "checkout", "-q", "-b", branch, base_sha)
        # Propagate local git user identity if configured in main repo so clone can commit immediately
        for key in ("user.name", "user.email"):
            probe = subprocess.run(["git", "-C", str(root), "config", "--get", key], capture_output=True, text=True, encoding="utf-8")
            if probe.returncode == 0 and probe.stdout.strip():
                git(path, "config", key, probe.stdout.strip())
        marker_data = {
            "managed": True,
            "mode": "clone",
            "main_repo": str(root.resolve()),
            "name": name,
            "branch": branch,
        }
        _clone_marker_path(path).write_text(json.dumps(marker_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except Exception:
        _cleanup_failed_create(root, path, branch, mode="clone")
        raise


def fetch_clone(cwd: Path, path: str, branch: str | None = None, force: bool = False) -> tuple[str, str]:
    """Fetch committed branch changes from a managed standalone clone back into the main repository."""
    main = _registered(cwd)[0]
    target = Path(path).resolve()
    if not _is_managed_clone(main, target):
        raise RuntimeError(f"{target} 不是這個專案受管的完整複本工作區，不執行 fetch")
    branch_name = branch or git(target, "rev-parse", "--abbrev-ref", "HEAD")
    if not branch_name or branch_name == "HEAD":
        raise RuntimeError(f"{target} 目前不在任何具名分支上（detached HEAD），請加 --branch 指定")
    target_sha = git(target, "rev-parse", "--verify", f"refs/heads/{branch_name}^{{commit}}")
    refspec = f"{'+' if force else ''}refs/heads/{branch_name}:refs/heads/{branch_name}"
    res = subprocess.run(
        ["git", "-C", str(main), "fetch", str(target), refspec],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if res.returncode != 0:
        if "could not read from remote repository" in (res.stderr or "").lower():
            # Sandbox-safe bundle fallback when local upload-pack is blocked
            with tempfile.TemporaryDirectory(prefix="yunstack-fetch-") as btmp:
                bundle = Path(btmp) / "branch.bundle"
                git(target, "bundle", "create", str(bundle), f"refs/heads/{branch_name}")
                git(main, "bundle", "unbundle", str(bundle))
                existing = subprocess.run(
                    ["git", "-C", str(main), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch_name}"],
                    capture_output=True, text=True, encoding="utf-8",
                )
                if existing.returncode == 0 and not force:
                    old_sha = existing.stdout.strip()
                    anc = subprocess.run(
                        ["git", "-C", str(main), "merge-base", "--is-ancestor", old_sha, target_sha],
                        capture_output=True, text=True, encoding="utf-8",
                    )
                    if anc.returncode != 0:
                        raise RuntimeError(f"主專案分支 {branch_name} 非快轉更新（加 --force 覆寫）")
                git(main, "update-ref", f"refs/heads/{branch_name}", target_sha)
        else:
            raise RuntimeError((res.stderr or res.stdout).strip() or f"git fetch {branch_name} 失敗")
    return branch_name, target_sha


def create(
    cwd: Path,
    name: str,
    base: str = "HEAD",
    blackbox_spec: str | None = None,
    *,
    mode: str | None = None,
    engine: str | None = None,
    branch_name: str | None = None,
) -> dict[str, str]:
    root = _registered(cwd)[0]
    effective_mode = _resolve_mode(mode, engine)
    path = _workspace_path(root, name)
    branch = branch_name or f"sandbox/{name}"
    if blackbox_spec is not None:
        _blackbox_spec_dir(path, blackbox_spec)
    base_sha = git(cwd, "rev-parse", "--verify", f"{base}^{{commit}}")
    if effective_mode == "clone":
        _create_standalone_clone(root, path, branch, base_sha, name)
    else:
        git(root, "worktree", "add", "-q", "-b", branch, str(path), base_sha)
    try:
        info = {"path": str(path), "branch": branch, "port": str(free_port()), "mode": effective_mode}
        if blackbox_spec is not None:
            info["hidden"] = ",".join(hide_blackbox_files(path, blackbox_spec))
        _ensure_excluded(root, name)  # the last step that can fail: a failed create leaves no exclude line behind
    except Exception:
        _cleanup_failed_create(root, path, branch, mode=effective_mode)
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
    """Remove one linked worktree or managed standalone clone; returns what is still there (empty = removed).

    Refuses the main repository and any unmanaged external folder before touching any file or permission."""
    main, *linked = _registered(cwd)
    target = Path(path).resolve()
    if target == main:
        raise RuntimeError(f"{target} 是主資料夾，不是另開的工作區：不移除")
    if target not in linked:
        if _is_managed_clone(main, target):
            reason = ""
            try:
                _force_rmtree(target)
            except OSError as exc:
                reason = f"（刪除完整複本殘留目錄失敗：{exc}）"
            return [f"資料夾還在：{target}{reason}"] if target.exists() else []
        raise RuntimeError(f"{target} 不是這個專案登記的 worktree 或受管完整複本工作區：不移除")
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
    try:
        return _check_name(value)
    except RuntimeError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")  # Chinese messages stay readable when a Windows parent reads the pipe
    parser = argparse.ArgumentParser(
        description="每個 agent 一個獨立的 git worktree 或完整複本（clone），建在專案裡的 .claude/worktrees/<名稱>")
    sub = parser.add_subparsers(dest="action", required=True)
    make = sub.add_parser("create")
    make.add_argument("name", type=_name)
    make.add_argument("--base", default="HEAD", help="從這個 commit 開（預設 HEAD）")
    make.add_argument("--branch", help="指定新建分支名（預設 sandbox/<name>）")
    make.add_argument("--mode", choices=VALID_MODES, help="工作區模式：worktree（預設）或 clone（獨立完整複本）")
    make.add_argument("--engine", help="依引擎自動選擇模式：antigravity 用 clone，claude 用 worktree")
    make.add_argument("--blackbox-spec", help="結果驗收規格路徑（例 specs/005-demo）：移除工作區裡 review.blackbox.hidden_files")
    pull = sub.add_parser("fetch", help="將受管完整複本（clone）的分支提交帶回主專案")
    pull.add_argument("path")
    pull.add_argument("--branch", help="要帶回的分支名（預設該完整複本目前 HEAD 分支）")
    pull.add_argument("--force", action="store_true", help="允許非快轉覆寫主專案同名分支")
    drop = sub.add_parser("remove", help="移除一個 worktree 或受管完整複本：確認徹底清除才報成功")
    drop.add_argument("path")
    args = parser.parse_args(argv)
    if args.action == "fetch":
        try:
            branch, sha = fetch_clone(Path.cwd(), args.path, branch=args.branch, force=args.force)
        except RuntimeError as exc:
            print(f"[FAIL] {exc}", file=sys.stderr)
            return 1
        print(f"[OK] 已將分支 {branch}（{sha[:12]}）帶回主專案")
        return 0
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
        info = create(
            Path.cwd(),
            args.name,
            args.base,
            blackbox_spec=args.blackbox_spec,
            mode=args.mode,
            engine=args.engine,
            branch_name=args.branch,
        )
    except RuntimeError as exc:
        print(exc, file=sys.stderr)
        return 1
    for key, value in info.items():
        print(f"{key}={value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
