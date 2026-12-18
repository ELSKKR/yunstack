"""Turn `safety_hooks.protected_paths` into Claude Code's own permission rules, so the built-in Edit, Write and
NotebookEdit tools are stopped too (hooks/safety_guard.py only reads Bash / PowerShell text).

`safety_hooks.rules.protected_paths` in the default mode picks the list: block -> `permissions.deny`, ask ->
`permissions.ask`, off -> none. Each entry becomes `Edit(/<entry>)` and `Edit(/<entry>/**)`: `/` is the project
root and "Edit rules apply to all built-in tools that edit files" (https://code.claude.com/docs/en/permissions).
Only rules this tool added are ever removed; it remembers them in .yunstack/state/protect_rules.json.

Usage:
  python tools/protect_sync.py [--project <dir>]           # write .claude/settings.json
  python tools/protect_sync.py [--project <dir>] --check   # exit 1 when settings.json is out of step
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.cli_args import parse_or_exit
from tools.workflow_config import load_workflow_config, safety_rules

SETTINGS_REL = Path(".claude") / "settings.json"
RECORD_REL = Path(".yunstack") / "state" / "protect_rules.json"
BUCKETS = {"block": "deny", "ask": "ask"}


def desired_rules(entries: list[str]) -> list[str]:
    rules = []
    for entry in entries:
        # shortcut: absolute entries are skipped (the rule form for them differs by OS); add when a preset needs one
        path = str(entry).replace("\\", "/").strip("/")
        while path.startswith("./"):
            path = path[2:]
        if path and not Path(str(entry)).is_absolute():
            rules += [f"Edit(/{path})", f"Edit(/{path}/**)"]
    return rules


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"{path} 不是合法的 JSON（{exc}），沒有改它；修好後重跑") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path} 最外層不是物件，沒有改它")
    return data


def plan(project: Path | str) -> tuple[dict[str, Any], dict[str, Any], dict[str, list[str]]]:
    """(current settings, settings after sync, rules this tool owns after sync)."""
    root = Path(project)
    safety = load_workflow_config(project_root=root).get("safety_hooks") or {}
    bucket = BUCKETS.get(safety_rules(safety)["protected_paths"]["default"])
    current = _read_json(root / SETTINGS_REL)
    record = _read_json(root / RECORD_REL)
    after = json.loads(json.dumps(current))
    perms = after.get("permissions") if isinstance(after.get("permissions"), dict) else {}
    for key in BUCKETS.values():
        if key in perms:
            perms[key] = [r for r in perms[key] if r not in set(record.get(key) or [])]
    owned: dict[str, list[str]] = {}
    if bucket:
        have = perms.setdefault(bucket, [])
        owned[bucket] = [r for r in desired_rules(safety.get("protected_paths") or []) if r not in have]
        have.extend(owned[bucket])
    for key in BUCKETS.values():  # drop a list left empty, but only one the file did not already have empty
        if key in perms and not perms[key] and perms[key] != (current.get("permissions") or {}).get(key):
            del perms[key]
    if perms:
        after["permissions"] = perms
    elif current.get("permissions") != {}:
        after.pop("permissions", None)
    return current, after, owned


def sync(project: Path | str) -> bool:
    """Write the rules into .claude/settings.json; True when something changed."""
    root = Path(project)
    current, after, owned = plan(root)
    record = root / RECORD_REL
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps(owned, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if after == current:
        return False
    (root / SETTINGS_REL).parent.mkdir(parents=True, exist_ok=True)
    (root / SETTINGS_REL).write_text(json.dumps(after, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return True


def drift(project: Path | str) -> list[str]:
    """Rules .claude/settings.json is missing or still has; empty when in step."""
    current, after, _ = plan(project)
    perms_now = current.get("permissions") or {}
    perms_after = after.get("permissions") or {}
    lines = []
    for key in BUCKETS.values():
        now, want = perms_now.get(key) or [], perms_after.get(key) or []
        lines += [f"permissions.{key} 少了 {r}" for r in want if r not in now]
        lines += [f"permissions.{key} 多了 {r}（protected_paths 已經沒有）" for r in now if r not in want]
    return lines


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    parsed = parse_or_exit(sys.argv[1:], values={"--project": "專案資料夾"}, switches=("--check",), max_positionals=0)
    if parsed.help:
        print(__doc__.strip())
        return
    project = Path(given) if (given := parsed.value("--project")) is not None else Path.cwd()
    try:
        if parsed.has("--check"):
            lines = drift(project)
            print("\n".join(lines) if lines else ".claude/settings.json 的規則和 protected_paths 一致")
            sys.exit(1 if lines else 0)
        print("已更新 .claude/settings.json" if sync(project) else ".claude/settings.json 已經一致，沒有改")
    except ValueError as exc:
        print(exc, file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
