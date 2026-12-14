"""Zero-open list: rule files, modules and Skills no transcript ever opened.

Candidates are lint_context.py's default files (`skills/*/SKILL.md`, `modules/*.md`,
`platforms/*.md`) without AGENTS.md and CLAUDE.md, which load on their own. A file counts as
opened when a tool call's input names its path (Read, Grep, a shell `cat`), or, for a Skill,
when the Skill tool or a `/name` command loaded it. Naming a file in plain text does not count.
Read only; context-cleanup uses the list.

Usage:
 python tools/context_usage.py [--project DIR] [--also DIR...] [--config-dir DIR...] [--agy-dir DIR...] [--since ISO]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Iterable

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.git_cmd import state_path
from tools.lint_context import L0_FILENAMES, discover_default_files
from tools.transcripts import (add_source_args, agy_files_from_args, files_from_args, parse_time, read_records,
                               unreadable_lines)
from tools.workflow_config import load_workflow_config, parse_yaml_text, role_choices, validate_roles

READABLE_ENGINES = {"claude", "antigravity"}

COMMAND_RE = re.compile(r"<command-name>/?([^<\s]+)</command-name>")


def candidates(root: Path) -> list[str]:
    return [
        path.relative_to(root).as_posix()
        for path in discover_default_files(root)
        if path.name not in L0_FILENAMES
    ]


def _opened_text(records: Iterable[dict[str, Any]]) -> str:
    """Every tool call's input with '/' separators (Claude Code + Antigravity), plus loaded Skills."""
    parts: list[str] = []
    for record in records:
        message = record.get("message")
        if isinstance(message, dict):
            content = message.get("content")
            for block in content if isinstance(content, list) else [content]:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    inputs = block.get("input") or {}
                    parts.append(json.dumps(inputs, ensure_ascii=False).replace("\\\\", "/"))
                    if block.get("name") == "Skill" and isinstance(inputs, dict):
                        parts.append(f"skills/{str(inputs.get('skill', '')).split(':')[-1]}/SKILL.md")
                elif record.get("type") == "user":
                    text = block.get("text") if isinstance(block, dict) else block
                    if isinstance(text, str):
                        parts += [f"skills/{name.split(':')[-1]}/SKILL.md" for name in COMMAND_RE.findall(text)]
        for call in record.get("tool_calls") or []:
            if isinstance(call, dict):
                args = call.get("args") or {}
                parts.append(json.dumps(args, ensure_ascii=False).replace("\\\\", "/").replace("\\", "/"))
    return "\n".join(parts)


def _missing_engines(root: Path, has_claude: bool, has_agy: bool) -> list[str]:
    """Configured engines that have no readable transcripts for this project."""
    wf_path = root / ".yunstack" / "workflow.yaml"
    roles_path = root / ".yunstack" / "roles.yaml"
    if not wf_path.is_file() and not roles_path.is_file():
        return []
    configured: list[str] = []
    if roles_path.is_file():
        try:
            roles_data = parse_yaml_text(roles_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            roles_data = {}
        if not validate_roles(roles_data):
            for entry in (roles_data.get("roles") or {}).values():
                configured += [r["engine"] for r in role_choices(entry) if r.get("engine")]
    if wf_path.is_file():
        try:
            cfg = load_workflow_config(project_root=root)
        except (OSError, ValueError):
            cfg = {}
        engines = cfg.get("engines") or {}
        if isinstance(engines, dict):
            for name in [engines.get("primary"), *(engines.get("workers") or [])]:
                if isinstance(name, str) and name:
                    configured.append(name)
    found: list[str] = []
    for name in dict.fromkeys(configured):
        if name not in READABLE_ENGINES:
            found.append(name)
        elif name == "claude" and not has_claude:
            found.append(name)
        elif name == "antigravity" and not has_agy:
            found.append(name)
    return found


def zero_open(root: Path, records: Iterable[dict[str, Any]]) -> list[str]:
    # shortcut: matches the path relative to the project, so ~/.claude/skills/<same name>/SKILL.md counts too;
    # errs toward "opened", i.e. fewer deletion candidates. Match the project root too if that hides real waste.
    opened = _opened_text(records)
    return sorted(rel for rel in candidates(root) if rel not in opened)


def _baseline_since(root: Path) -> tuple[Any, str | None]:
    """Read milestone.usage_baseline from .yunstack/state.json when --since is not explicitly given."""
    path = state_path(root)
    if not path.is_file():
        return None, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, None
    milestone = data.get("milestone") if isinstance(data, dict) else None
    if not isinstance(milestone, dict):
        return None, None
    raw = str(milestone.get("usage_baseline") or "").strip()
    if not raw:
        return None, None
    parsed = parse_time(raw.split(maxsplit=1)[0])
    return (parsed, raw) if parsed is not None else (None, None)


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    parser = argparse.ArgumentParser(description="列出從沒被開過的規則檔、零件、Skill")
    add_source_args(parser)
    args = parser.parse_args(argv)
    root = Path(args.project)
    if args.since:
        since = parse_time(args.since)
        since_text = args.since
        if since is None:
            print(f"[FAIL] --since 不是 ISO 8601 時間：{args.since}")
            return 1
    else:
        since, since_text = _baseline_since(root)
    unreadable: list[Path] = []
    claude_files = files_from_args(args, unreadable)
    agy_files = agy_files_from_args(args, unreadable)
    files = claude_files + agy_files
    if not files:
        print("\n".join(unreadable_lines(unreadable)))
        print("[FAIL] 找不到逐字稿：沒有逐字稿時每份都會是零開啟，不產清單。檢查 --project、--also、--config-dir 與 --agy-dir")
        return 1
    missing = _missing_engines(root, has_claude=bool(claude_files), has_agy=bool(agy_files))
    if missing:
        print(f"[WARN] 統計不完整（未計入引擎：{'、'.join(missing)}；讀不到逐字稿或尚未支援），不可直接作為刪除規則依據")
    active_sessions: set[tuple[str, str]] = set()
    records: list[dict[str, Any]] = []
    for session, part, record in read_records(files, since, unreadable):
        active_sessions.add((session, part))
        records.append(record)
    zero = zero_open(root, records)
    scanned = len(active_sessions) if since is not None else len(files)
    window_note = f"（基準 {since_text} 之後）" if since_text else ""
    print(f"{len(candidates(root))} 份規則檔，{len(zero)} 份零開啟，掃了 {scanned} 份逐字稿{window_note}")
    for rel in zero:
        print(f"- {rel}")
    for line in unreadable_lines(unreadable):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
