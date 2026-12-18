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
import urllib.parse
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

    # 2. Sandbox & review worktrees inside the repo (`.claude/worktrees/*`) and, from older versions,
    #    next to it (`<name>-sandboxes/*`); standalone clones there are not in git's list.
    # shortcut: only folders that still exist count; a removed worktree's sessions need --also until cost
    # learns to compute folder names the way retro_filter.spec_worktrees does.
    sandbox_parent = resolved.parent / f"{resolved.name}-sandboxes"
    for parent in (resolved / ".claude" / "worktrees", sandbox_parent):
        try:
            if parent.is_dir():
                for entry in sorted(parent.iterdir()):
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


def _dedupe_paths(paths: Iterable[Path]) -> list[Path]:
    seen: set[str] = set()
    result: list[Path] = []
    for raw in paths:
        path = Path(raw).expanduser()
        try:
            key = str(path.resolve()).casefold()
        except OSError:
            key = str(path).casefold()
        if key not in seen:
            seen.add(key)
            result.append(path)
    return result


def discover_claude_config_dirs(home: Path | None = None) -> list[Path]:
    """Read-only discovery of all local Claude config folders (~/.claude, ~/.claude-*, plus CLAUDE_CONFIG_DIR).

    Never reads credentials/OAuth files or writes to any config directory.
    """
    base = Path(home).expanduser() if home is not None else Path.home()
    found: list[Path] = []
    env_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    if env_dir:
        found.append(Path(env_dir).expanduser())
    try:
        entries = sorted(base.iterdir(), key=lambda p: p.name.casefold())
    except OSError:
        entries = []
    for entry in entries:
        try:
            if (entry.name == ".claude" or entry.name.startswith(".claude-")) and entry.is_dir():
                found.append(entry)
        except OSError:
            continue
    if not found:
        found.append(base / ".claude")
    return _dedupe_paths(found)


def default_config_dirs(home: Path | None = None) -> list[Path]:
    return discover_claude_config_dirs(home=home)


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


def _agy_workspaces(agy_dir: Path) -> dict[str, list[str]]:
    """{conversation id: its workspace folders} as Antigravity recorded them; a missing or broken file gives none."""
    try:
        data = json.loads((agy_dir / "cache" / "conversation_metadata.json").read_text(encoding="utf-8"))
        conversations = data["conversations"].items()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}
    found: dict[str, list[str]] = {}
    for conv, info in conversations:
        summary = info.get("summary") if isinstance(info, dict) else None
        uris = summary.get("WorkspaceURIs") if isinstance(summary, dict) else None
        if not isinstance(uris, list):
            continue
        folders = [urllib.parse.unquote(u.removeprefix("file://")) for u in uris if isinstance(u, str)]
        if folders:  # file:///C:/x -> C:/x, file:///home/x -> /home/x
            found[conv] = [re.sub(r"^/(?=[A-Za-z]:)", "", f).rstrip("/") for f in folders]
    return found


def _workspace_in_projects(folder: str, needles: list[str]) -> bool:
    """The folder is a project, sits inside one, or was a project's worktree (`<project>-*`) that is gone now."""
    low = folder.lower()
    return any(low == n or low.startswith(n + "/") or (low.startswith(n + "-") and not os.path.exists(folder))
               for n in needles)


def agy_transcript_files(agy_dirs: Iterable[Path], projects: Iterable[Path],
                         unreadable: list[Path] | None = None) -> list[File]:
    """Antigravity transcripts under `<agy_dir>/brain/<id>/.system_generated/logs/transcript.jsonl` of `projects`:
 by the workspace Antigravity recorded, or by the text when it recorded none (another project's conversation may well
 name ours, e.g. to read a Skill)."""
    project_list = list(projects)
    needles = _normalized_project_needles(project_list)
    found: list[tuple[float, File]] = []
    for agy_dir in agy_dirs:
        brain = Path(agy_dir) / "brain"
        workspaces = _agy_workspaces(Path(agy_dir))
        for conv in _listing(brain, unreadable):
            log_file = conv / ".system_generated" / "logs" / "transcript.jsonl"
            try:
                if not log_file.is_file():
                    continue
                stamp = log_file.stat().st_mtime
                known = workspaces.get(conv.name)
                text = "" if known else log_file.read_text(encoding="utf-8", errors="replace")
            except FileNotFoundError:
                continue
            except OSError:
                if unreadable is not None:
                    unreadable.append(log_file)
                continue
            if (any(_workspace_in_projects(f, needles) for f in known) if known
                    else transcript_matches_projects(text, project_list)):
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
    seen_files: set[str] = set()
    for config in _dedupe_paths(config_dirs):
        for project in projects:
            folder = Path(config) / "projects" / project_key(project)
            for main in _listing(folder, unreadable):
                if main.suffix != ".jsonl" or (stamp := _mtime(main, unreadable)) is None:
                    continue
                main_key = str(main.resolve()).casefold()
                if main_key not in seen_files:
                    seen_files.add(main_key)
                    found.append((stamp, (main.stem, "主體", main)))
                for agent in _listing(folder / main.stem / "subagents", unreadable):
                    if not (agent.name.startswith("agent-") and agent.suffix == ".jsonl"):
                        continue
                    if (stamp := _mtime(agent, unreadable)) is None:
                        continue
                    agent_key = str(agent.resolve()).casefold()
                    if agent_key in seen_files:
                        continue
                    seen_files.add(agent_key)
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
    except (ValueError, OSError, OverflowError):  # the last two: a year this machine's clock cannot convert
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


def session_times(files: list[File], since: dt.datetime | None = None,
                  unreadable: list[Path] | None = None) -> list[dict[str, Any]]:
    """One row per (session, part): records counted since `since`, the first and last time (compared as times), and
 `why` when either is missing: every record before `since`, no time field, a time that cannot be read, no JSON
 record, or a file that cannot be read. Times outside the window are still shown, so no row is left blank."""
    blocked: list[Path] = []
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    for session, part, _ in files:
        rows.setdefault((session, part), {"session": session, "part": part, "count": 0, "records": 0, "bad": None,
                                          "in": [None, None, None, None], "all": [None, None, None, None]})
    for session, part, record in read_records(files, None, blocked):
        row = rows[(session, part)]
        row["records"] += 1
        raw = record.get("timestamp") or record.get("created_at")
        when = parse_time(raw) if raw else None
        if raw and when is None:
            row["bad"] = row["bad"] or str(raw)
        if when is None:
            if since is None:
                row["count"] += 1
            continue
        spans = [row["all"]]
        if since is None or when >= since:
            row["count"] += 1
            spans.append(row["in"])
        for span in spans:  # [earliest, its text, latest, its text]
            if span[0] is None or when < span[0]:
                span[0], span[1] = when, str(raw)
            if span[2] is None or when > span[2]:
                span[2], span[3] = when, str(raw)
    if unreadable is not None:
        unreadable.extend(path for path in blocked if path not in unreadable)
    gone = {str(path) for path in blocked}
    result = []
    for (session, part), row in rows.items():
        paths = [str(path) for s, p, path in files if (s, p) == (session, part)]
        span = row["in"] if row["in"][0] is not None else row["all"]
        row["first"], row["last"] = span[1], span[3]
        if row["first"] is not None:
            why = "" if row["in"][0] is not None else f"紀錄都在基準 {since.isoformat()} 之前，未計入"
        elif paths and all(path in gone for path in paths):
            why = "讀不到時間：讀不了檔案"
        elif not row["records"]:
            why = "讀不到時間：檔案裡沒有 JSON 紀錄（或只重複接續前的紀錄）"
        elif row["bad"]:
            why = f"讀不到時間：時間欄位格式讀不懂（{row['bad'][:40]}）"
        else:
            why = "讀不到時間：紀錄沒有 created_at／timestamp 欄位"
        result.append({key: row[key] for key in ("session", "part", "count", "first", "last")} | {"why": why})
    return result


def time_table(rows: list[dict[str, Any]]) -> list[str]:
    """The markdown table every transcript list prints."""
    lines = ["| session | 部分 | 紀錄數 | 最早 | 最晚 | 備註 |", "|---|---|---:|---|---|---|"]
    lines += [f"| {r['session']} | {r['part']} | {r['count']} | {r['first'] or '—'} | {r['last'] or '—'} | {r['why'] or '—'} |"
              for r in rows]
    return lines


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
    print("\n".join(time_table(session_times(files, since, unreadable))))
    for line in unreadable_lines(unreadable):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
