"""Read Claude Code transcripts for one or more project folders; shared by cost.py and context_usage.py.

Transcripts live in `<config dir>/projects/<project key>/<session id>.jsonl`, sub-agents in
`<session id>/subagents/agent-*.jsonl`. The session id is the file name, not the app's id.
A continued session gets a second file that repeats the first one's records; every record is
read once, by its `uuid`. Read only: nothing here writes.

Usage:
 python tools/transcripts.py [--project DIR...] [--config-dir DIR...] [--agy-dir DIR...] [--since ISO]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Iterable, Iterator

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.git_cmd import run_git

File = tuple[str, str, Path]  # (session id, part, path)


def discover_related_worktrees(root: Path) -> list[Path]:
    """Auto-discover local review/sandbox worktrees and review task folders belonging to `root`."""
    resolved = Path(root).resolve()
    found: list[Path] = []
    seen = {str(resolved).casefold()}

    def add(candidate: Path) -> None:
        try:
            c = candidate.resolve()
        except OSError:
            return
        key = str(c).casefold()
        if c.exists() and key not in seen:
            seen.add(key)
            found.append(c)

    # 1. Linked git worktrees reported by git
    wt = run_git(resolved, "worktree", "list", "--porcelain")
    if wt.returncode == 0:
        for line in wt.stdout.splitlines():
            if line.startswith("worktree "):
                add(Path(line[len("worktree "):].strip()))

    # 2. Sandbox & review worktrees created next to the repo (`<name>-sandboxes/*`)
    sandbox_parent = resolved.parent / f"{resolved.name}-sandboxes"
    if sandbox_parent.is_dir():
        try:
            for entry in sorted(sandbox_parent.iterdir()):
                if entry.is_dir():
                    add(entry)
        except OSError:
            pass

    # 3. Review task directory inside the repo (`.yunstack/state/review`)
    review_dir = resolved / ".yunstack" / "state" / "review"
    if review_dir.is_dir():
        add(review_dir)

    # 4. Sibling linked worktrees (`<name>-*` whose `.git` file points into `root/.git/worktrees`)
    git_dir_marker = str(resolved / ".git").replace("\\", "/").casefold()
    try:
        for entry in sorted(resolved.parent.glob(f"{resolved.name}-*")):
            if not entry.is_dir() or entry == sandbox_parent:
                continue
            dot_git = entry / ".git"
            if dot_git.is_file():
                try:
                    content = dot_git.read_text(encoding="utf-8", errors="replace").replace("\\", "/").casefold()
                except OSError:
                    continue
                if git_dir_marker in content:
                    add(entry)
    except OSError:
        pass

    return found


def expand_projects(project: Path | str, also: Iterable[Path | str] = ()) -> list[Path]:
    """Return `[project, *also, *discovered_worktrees]` deduplicated in order."""
    root = Path(project)
    items: list[Path] = [root, *(Path(p) for p in also), *discover_related_worktrees(root)]
    deduped: list[Path] = []
    seen: set[str] = set()
    for p in items:
        key = str(p.resolve()).casefold()
        if key not in seen:
            seen.add(key)
            deduped.append(p)
    return deduped


def project_key(path: Path | str, resolve: bool = True) -> str:
    """The folder name Claude Code gives a project: every non-alphanumeric character becomes '-'."""
    text = str(Path(path).resolve()) if resolve else str(path)
    return re.sub(r"[^A-Za-z0-9]", "-", text)


def default_config_dirs() -> list[Path]:
    return [Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")]


def default_agy_dirs() -> list[Path]:
    env_dir = os.environ.get("ANTIGRAVITY_CONFIG_DIR")
    return [Path(env_dir).expanduser()] if env_dir else [Path.home() / ".gemini" / "antigravity-cli"]


_PATH_CONT = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_.-")


def _normalized_project_needles(projects: Iterable[Path]) -> list[str]:
    needles: list[str] = []
    for project in projects:
        path = Path(project)
        variants = (path, path.resolve()) if path.is_absolute() else (path.resolve(),)
        for variant in variants:
            norm = str(variant).replace("\\", "/").rstrip("/").lower()
            if norm and not norm.endswith(":") and norm not in needles:
                needles.append(norm)
    return needles


def transcript_matches_projects(text: str, projects: Iterable[Path]) -> bool:
    """True when `text` references any project/worktree path (bounded so `proj` does not match `proj-other`)."""
    needles = _normalized_project_needles(projects)
    if not needles:
        return False
    norm_text = text.replace("\\\\", "/").replace("\\", "/").lower()
    for needle in needles:
        start = 0
        while True:
            idx = norm_text.find(needle, start)
            if idx == -1:
                break
            end = idx + len(needle)
            if end == len(norm_text) or norm_text[end] not in _PATH_CONT:
                return True
            start = idx + 1
    return False


def agy_transcript_files(agy_dirs: Iterable[Path], projects: Iterable[Path],
                         unreadable: list[Path] | None = None) -> list[File]:
    """Antigravity transcripts under `<agy_dir>/brain/<id>/.system_generated/logs/transcript.jsonl` matching `projects`."""
    project_list = list(projects)
    found: list[tuple[float, File]] = []
    for agy_dir in agy_dirs:
        brain = Path(agy_dir) / "brain"
        for conv in _listing(brain, unreadable):
            log_file = conv / ".system_generated" / "logs" / "transcript.jsonl"
            try:
                if not log_file.is_file():
                    continue
                stamp = log_file.stat().st_mtime
                text = log_file.read_text(encoding="utf-8", errors="replace")
            except FileNotFoundError:
                continue
            except OSError:
                if unreadable is not None:
                    unreadable.append(log_file)
                continue
            if transcript_matches_projects(text, project_list):
                found.append((stamp, (conv.name, "Antigravity", log_file)))
    found.sort(key=lambda item: (item[0], str(item[1][2])))
    return [file for _, file in found]


def _listing(folder: Path, unreadable: list[Path] | None) -> list[Path]:
    """The folder's entries; a missing folder is empty, a blocked one is added to `unreadable`."""
    try:
        return sorted(folder.iterdir())
    except FileNotFoundError:
        return []
    except OSError:
        if unreadable is not None:
            unreadable.append(folder)
        return []


def _mtime(path: Path, unreadable: list[Path] | None) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        if unreadable is not None:
            unreadable.append(path)
        return None


def transcript_files(config_dirs: Iterable[Path], projects: Iterable[Path],
                     unreadable: list[Path] | None = None) -> list[File]:
    """Main and sub-agent transcripts, oldest file first so a continued session's copies count once, under the original.

 A folder or file that cannot be read is skipped and added to `unreadable`."""
    found: list[tuple[float, File]] = []
    for config in config_dirs:
        for project in projects:
            folder = Path(config) / "projects" / project_key(project)
            for main in _listing(folder, unreadable):
                if main.suffix != ".jsonl" or (stamp := _mtime(main, unreadable)) is None:
                    continue
                found.append((stamp, (main.stem, "主體", main)))
                for agent in _listing(folder / main.stem / "subagents", unreadable):
                    if not (agent.name.startswith("agent-") and agent.suffix == ".jsonl"):
                        continue
                    if (stamp := _mtime(agent, unreadable)) is None:
                        continue
                    label = agent.stem
                    meta = agent.with_suffix(".meta.json")
                    try:
                        label = json.loads(meta.read_text(encoding="utf-8")).get("description") or label
                    except (OSError, ValueError, AttributeError):
                        pass
                    found.append((stamp, (main.stem, "子代理：" + label, agent)))
    found.sort(key=lambda item: (item[0], str(item[1][2])))
    return [file for _, file in found]


def unreadable_lines(unreadable: Iterable[Path]) -> list[str]:
    """One line per path that could not be read, for every report."""
    return [f"讀不了（未計入）：{path}" for path in dict.fromkeys(unreadable)]


def parse_time(text: Any) -> dt.datetime | None:
    """Aware datetime from ISO 8601; a time without zone is local time."""
    try:
        return dt.datetime.fromisoformat(str(text)).astimezone()
    except ValueError:
        return None


def read_records(files: Iterable[File], since: dt.datetime | None = None,
                 unreadable: list[Path] | None = None) -> Iterator[tuple[str, str, dict[str, Any]]]:
    """Every JSON record once across all files; with `since`, only records stamped at or after it.

 A file that cannot be opened is skipped and added to `unreadable`."""
    seen: set[str] = set()
    for session, part, path in files:
        try:
            handle = Path(path).open(encoding="utf-8", errors="replace")
        except OSError:
            if unreadable is not None:
                unreadable.append(Path(path))
            continue
        with handle:
            for line in handle:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                uuid = record.get("uuid")
                if uuid:
                    if uuid in seen:
                        continue
                    seen.add(uuid)
                if since is not None:
                    when = parse_time(record.get("timestamp") or record.get("created_at"))
                    if when is None or when < since:
                        continue
                yield session, part, record


def add_source_args(parser: argparse.ArgumentParser) -> None:
    """The arguments every transcript reader takes."""
    parser.add_argument("--project", default=".", help="專案資料夾（預設目前資料夾）")
    parser.add_argument("--also", action="append", default=[], help="也讀這個資料夾的逐字稿（例：worktree），可重複")
    parser.add_argument("--config-dir", action="append", default=[],
                        help="Claude Code 設定資料夾，可重複（例：其他帳號）；預設 CLAUDE_CONFIG_DIR 或 ~/.claude")
    parser.add_argument("--agy-dir", action="append", default=[],
                        help="Antigravity 設定資料夾，可重複；預設 ANTIGRAVITY_CONFIG_DIR 或 ~/.gemini/antigravity-cli")
    parser.add_argument("--since", help="只算這個時間之後（ISO 8601）")


def files_from_args(args: argparse.Namespace, unreadable: list[Path] | None = None) -> list[File]:
    configs = [Path(c).expanduser() for c in args.config_dir] or default_config_dirs()
    return transcript_files(configs, expand_projects(args.project, args.also), unreadable)


def agy_files_from_args(args: argparse.Namespace, unreadable: list[Path] | None = None) -> list[File]:
    dirs = [Path(d).expanduser() for d in getattr(args, "agy_dir", [])] or default_agy_dirs()
    return agy_transcript_files(dirs, expand_projects(args.project, args.also), unreadable)


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    parser = argparse.ArgumentParser(description="列出專案的逐字稿（session id 取自檔名，接續的 session 已去重）")
    add_source_args(parser)
    args = parser.parse_args(argv)
    since = parse_time(args.since) if args.since else None
    if args.since and since is None:
        print(f"[FAIL] --since 不是 ISO 8601 時間：{args.since}")
        return 1
    unreadable: list[Path] = []
    files = files_from_args(args, unreadable) + agy_files_from_args(args, unreadable)
    if not files:
        print("\n".join(unreadable_lines(unreadable)))
        print("[FAIL] 找不到逐字稿：檢查 --project、--config-dir 與 --agy-dir")
        return 1
    counts: dict[tuple[str, str], list[Any]] = {(s, p): [0, None, None] for s, p, _ in files}
    for session, part, record in read_records(files, since, unreadable):
        row = counts[(session, part)]
        row[0] += 1
        when = record.get("timestamp") or record.get("created_at")
        if isinstance(when, str) and when:
            row[1] = min(row[1] or when, when)
            row[2] = max(row[2] or when, when)
    print("| session | 部分 | 紀錄數 | 最早 | 最晚 |")
    print("|---|---|---:|---|---|")
    for (session, part), (count, first, last) in counts.items():
        print(f"| {session} | {part} | {count} | {first or '—'} | {last or '—'} |")
    for line in unreadable_lines(unreadable):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
