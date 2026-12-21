"""Whether a finished conversation is archived or kept (runtime.auto_archive, runtime.auto_archive_keep),
and which registered sub-sessions nobody reported as accepted yet (platform_ctl.py accept)."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Callable

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import state_store
from tools.workflow_config import load_valid_config


def keep_reason(config: dict[str, Any], role: str) -> str | None:
    """Why a conversation of `role` is kept, or None when it is archived. Unwritten settings: archive every role."""
    runtime = config.get("runtime") or {}
    if not runtime.get("auto_archive", True):
        return "runtime.auto_archive 是 false，做完的對話全部保留"
    if role in (runtime.get("auto_archive_keep") or []):
        return f"runtime.auto_archive_keep 有 {role}"
    return None


def unreported(root: Path, wanted: Callable[[str | None, str], bool]) -> list[str]:
    """Reminder lines naming each registered sub-session `wanted(spec, role)` picks that `accept` would archive.
    A hint only: a missing or broken state.json gives no lines, broken settings one line saying so."""
    if not state_store.state_path(root).is_file() and not state_store.runtime_path(root).is_file():
        return []  # no state at all: skip the git calls reading it would make
    state, _ = state_store.read_state(root)
    sessions = state.get("sessions") if isinstance(state, dict) else None
    found = [(s["address"], s["role"]) for s in (sessions if isinstance(sessions, list) else [])
             if isinstance(s, dict) and isinstance(s.get("address"), str) and isinstance(s.get("role"), str)
             and s["role"] != "coordinator" and wanted(s.get("spec"), s["role"])]
    if not found:
        return []
    try:
        config = load_valid_config(project_root=root)
    except (OSError, ValueError) as exc:
        return [f"[提醒] 查不了哪些子 session 還沒回報驗收通過：{exc}"]
    if config["runtime"]["platform"] == "none":
        return []
    tool = f'python "{Path(__file__).resolve().with_name("platform_ctl.py").as_posix()}" --project "{Path(root).resolve().as_posix()}"'
    lines = [f"  {name}（{role}）：{tool} accept {name}" for name, role in found if not keep_reason(config, role)]
    return ["[提醒] 這些子 session 還沒回報驗收通過；產出已經收下的就補做（還沒驗收的不用理）：", *lines] if lines else []
