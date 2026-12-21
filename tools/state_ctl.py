"""Validate `.yunstack/state.json`, list dispatchable specs, switch modes, and write `HANDOFF.md`.

The state file holds what a new main session needs instead of the old conversation:
milestone baseline, mode and wake time, specs with dependencies, assumptions (which lock
downstream specs until confirmed), live sub-sessions, plain-language questions, decisions,
the todos a review's convergence round left (optional), and the next step. Sleep mode carries a contract (what to finish, what is allowed, how many
minutes stuck before stopping), and every question then needs why it blocks and a suggested
answer, so the person can decide on waking.

Usage:
 python tools/state_ctl.py init --milestone --usage "<用量讀數>" [--next "<下一步>"] [--project DIR]
 python tools/state_ctl.py validate [--project DIR]
 python tools/state_ctl.py add-spec <規格> [--depends-on 001-a,002-b] [--project DIR] # 登記一份新規格（todo）
 python tools/state_ctl.py drop-session <位址> [--project DIR] # 子 session 封存後從 sessions 移除

Live data (sessions, the coordinator) is kept in the ignored .yunstack/state/runtime.json, the rest in state.json;
see tools/state_store.py.
 python tools/state_ctl.py dispatchable [--project DIR]
 python tools/state_ctl.py handoff [--project DIR] [--out HANDOFF.md]
 python tools/state_ctl.py mode sleep --done-when "<要做完什麼>" --allowed "<准做什麼>" --stuck-minutes N [--project DIR]
 python tools/state_ctl.py mode default|limit [--project DIR] # 離開 sleep 時印出待決定彙整
 python tools/state_ctl.py approve <規格> <commit> [--project DIR] # 使用者回 OK：記下當下的 commit
 python tools/state_ctl.py approval <規格> <commit> [--project DIR] # 合併前：核准的還是這個 commit 才結束碼 0
 python tools/state_ctl.py ready <規格> <commit> [--project DIR] # 合併前檢查：PR、等人測、完成報告
 python tools/state_ctl.py open-pr <規格> [--project DIR] # 推分支、開 PR；git.open_as_draft 開草稿
 python tools/state_ctl.py merge <規格> <commit> [--project DIR] # ready 過了才合併；草稿先轉正式
 python tools/state_ctl.py merge-pr <commit> --review FILE [--project DIR] # 不屬於規格的分支：審過、CI 全綠才合併
 ready / merge / merge-pr take --user-ok: the user knows the listed code was not reviewed and still agrees.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.change_scope import GitMissing, PlanError, changed_code_since, sensitive_paths
from tools.check_spec import POST_MERGE_MARK, PROOF_FILE, _merged, parse_proof, proof_item, table_rows
from tools.cost import make_baseline, parse_baseline
from tools.review_plan import _rounds
from tools.git_cmd import GIT_MISSING, git_missing, run_git, state_path
from tools.session_archive import unreported
from tools.state_store import locked, main_copy, write_runtime, write_state
from tools.state_store import read_state as read_store
from tools.transcripts import parse_time
from tools.workflow_config import ROLE_NAMES, load_valid_config

STATE_REL = Path(".yunstack") / "state.json"
TIMELINE_REL = Path(".yunstack") / "state" / "timeline.jsonl"
TIMELINE_EVENTS = (
    "spec_start",
    "implement_start",
    "implement_end",
    "review_start",
    "review_end",
    "tests_start",
    "tests_end",
    "user_wait_start",
    "user_wait_end",
    "ci_start",
    "ci_end",
    "spec_merged",
)
OPTIONAL_TOP_KEYS = (
    "coordinator",  # who took over last, written by platform_ctl takeover on mira
    "todos",  # importants a convergence round left as known limits; written on the main branch after merging
)
TODO_FIELDS = ("text", "from_spec", "finding")
TOP_KEYS = ("milestone", "mode", "specs", "assumptions", "sessions", "questions", "decisions", "next_step")
MODES = ("default", "sleep", "limit")
SPEC_STATUSES = ("todo", "active", "shipping", "done")  # shipping: implement done, in review / waiting to merge
MAX_TEXT = 300  # a handoff carries summaries, not pasted conversation
CONSECUTIVE_SPECS_HANDOFF_LIMIT = 2  # remind main session to handoff after delivering this many specs in a row


def _text(path: str, value: Any, errors: list[str]) -> None:
    if not isinstance(value, str) or not value.strip():
        errors.append(f"{path} 必須是非空字串，收到：{value!r}")
    elif len(value) > MAX_TEXT:
        errors.append(f"{path} 太長（{len(value)} 字，上限 {MAX_TEXT}）：交接只寫摘要，不貼對話")


def _items(data: dict[str, Any], key: str, fields: tuple[str, ...], errors: list[str]) -> list[dict[str, Any]]:
    """Return the well-formed items of a list section, reporting shape errors."""
    value = data.get(key)
    if not isinstance(value, list):
        errors.append(f"{key} 必須是清單，收到：{value!r}")
        return []
    good = []
    for index, item in enumerate(value):
        path = f"{key}[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{path} 必須是設定段，收到：{item!r}")
            continue
        errors += [f"{path}.{f} 缺少" for f in fields if f not in item]
        good.append(item)
    return good


def _contract(contract: Any, errors: list[str]) -> None:
    if not isinstance(contract, dict):
        errors.append("mode.contract 缺少：sleep 要寫合約（done_when 要做完什麼、allowed 准做什麼、stuck_minutes 卡住幾分鐘就停）")
        return
    _text("mode.contract.done_when", contract.get("done_when"), errors)
    _text("mode.contract.allowed", contract.get("allowed"), errors)
    minutes = contract.get("stuck_minutes")
    if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes <= 0:
        errors.append(f"mode.contract.stuck_minutes 必須是 > 0 的整數（分鐘），收到：{minutes!r}")


def _known(value: Any, known: set[str]) -> bool:
    """A reference to a spec: text naming one in specs. Checked as text first, so a list or an object is an error,
 not a TypeError."""
    return isinstance(value, str) and value in known


def validate_state(data: Any) -> list[str]:
    if not isinstance(data, dict):
        return [f"state.json 最外層必須是物件，收到：{type(data).__name__}"]
    errors = [f"{key} 缺少" for key in TOP_KEYS if key not in data]
    errors += [f"{key} 不是已知欄位（允許：{', '.join(TOP_KEYS)}）" for key in data
               if key not in TOP_KEYS + OPTIONAL_TOP_KEYS]
    if "coordinator" in data:
        coordinator = data["coordinator"]
        if isinstance(coordinator, dict):
            for field in ("mira_address", "taken_over_at"):
                _text(f"coordinator.{field}", coordinator.get(field), errors)
        else:
            errors.append("coordinator 必須是設定段（mira_address、taken_over_at）")

    milestone = data.get("milestone")
    if isinstance(milestone, dict):
        for field in ("name", "base_commit", "usage_baseline"):
            _text(f"milestone.{field}", milestone.get(field), errors)
        if "delivered_since_handoff" in milestone:
            cnt = milestone["delivered_since_handoff"]
            if isinstance(cnt, bool) or not isinstance(cnt, int) or cnt < 0:
                errors.append(f"milestone.delivered_since_handoff 必須是 ≥ 0 的整數，收到：{cnt!r}")
        if "prs_merged_since_handoff" in milestone:
            prs = milestone["prs_merged_since_handoff"]
            if isinstance(prs, bool) or not isinstance(prs, int) or prs < 0:
                errors.append(f"milestone.prs_merged_since_handoff 必須是 ≥ 0 的整數，收到：{prs!r}")
        if "handoff_done_specs" in milestone:
            done_list = milestone["handoff_done_specs"]
            if not isinstance(done_list, list) or not all(isinstance(x, str) and x.strip() for x in done_list):
                errors.append(f"milestone.handoff_done_specs 必須是非空字串清單，收到：{done_list!r}")
    elif "milestone" in data:
        errors.append("milestone 必須是設定段（name、base_commit、usage_baseline）")

    mode = data.get("mode")
    if isinstance(mode, dict):
        if mode.get("name") not in MODES:
            errors.append(f"mode.name 必須是 {list(MODES)} 之一，收到：{mode.get('name')!r}")
        if mode.get("name") == "sleep":
            _contract(mode.get("contract"), errors)
        wake_at = mode.get("wake_at")
        if wake_at is not None:
            try:
                dt.datetime.fromisoformat(str(wake_at))
            except ValueError:
                errors.append(f"mode.wake_at 必須是 ISO 8601 時間（例 2026-01-31T08:00:00+08:00）或 null，收到：{wake_at!r}")
    elif "mode" in data:
        errors.append("mode 必須是設定段（name、wake_at）")

    specs = _items(data, "specs", ("id", "status", "depends_on"), errors) if "specs" in data else []
    ids = [s.get("id") for s in specs]
    known = {i for i in ids if isinstance(i, str)}  # only text is checked against it: a list id is not hashable
    for index, spec in enumerate(specs):
        path = f"specs[{index}]"
        _text(f"{path}.id", spec.get("id"), errors)  # matched against branch names (platform_ctl spawn)
        if ids.count(spec.get("id")) > 1:
            errors.append(f"{path}.id 重複：{spec.get('id')}")
        if "approved_commit" in spec:
            _text(f"{path}.approved_commit", spec.get("approved_commit"), errors)
        if spec.get("status") not in SPEC_STATUSES:
            errors.append(f"{path}.status 必須是 {list(SPEC_STATUSES)} 之一，收到：{spec.get('status')!r}")
        deps = spec.get("depends_on")
        if not isinstance(deps, list):
            errors.append(f"{path}.depends_on 必須是規格編號清單")
        else:
            errors += [f"{path}.depends_on 指到不存在的規格：{d!r}" for d in deps
                       if not _known(d, known) or d == spec.get("id")]

    if "assumptions" in data:
        for index, item in enumerate(_items(data, "assumptions", ("id", "text", "made_in", "confirmed"), errors)):
            path = f"assumptions[{index}]"
            _text(f"{path}.id", item.get("id"), errors)
            _text(f"{path}.text", item.get("text"), errors)
            if not _known(item.get("made_in"), known):
                errors.append(f"{path}.made_in 指到不存在的規格：{item.get('made_in')!r}")
            if not isinstance(item.get("confirmed"), bool):
                errors.append(f"{path}.confirmed 必須是 true/false，收到：{item.get('confirmed')!r}")

    if "todos" in data:
        for index, item in enumerate(_items(data, "todos", TODO_FIELDS, errors)):
            path = f"todos[{index}]"
            for field in ("text", "finding"):
                if field in item:
                    _text(f"{path}.{field}", item[field], errors)
            if "from_spec" in item and not _known(item["from_spec"], known):
                errors.append(f"{path}.from_spec 指到不存在的規格：{item['from_spec']!r}")

    if "sessions" in data:
        for index, item in enumerate(_items(data, "sessions", ("spec", "role", "address", "branch"), errors)):
            path = f"sessions[{index}]"
            if item.get("spec") is not None and not _known(item.get("spec"), known):  # null: not for a spec
                errors.append(f"{path}.spec 指到不存在的規格：{item.get('spec')!r}")
            for field in ("account", "started_at"):  # written by platform_ctl spawn
                if field in item:
                    _text(f"{path}.{field}", item.get(field), errors)
            if item.get("role") not in ROLE_NAMES:
                errors.append(f"{path}.role 必須是 roles.yaml 的崗位之一，收到：{item.get('role')!r}")
            for field in ("address", "branch"):
                _text(f"{path}.{field}", item.get(field), errors)

    if "questions" in data:
        sleeping = isinstance(mode, dict) and mode.get("name") == "sleep"
        for index, item in enumerate(_items(data, "questions", ("text", "from", "row"), errors)):
            path = f"questions[{index}]"
            _text(f"{path}.text", item.get("text"), errors)
            _text(f"{path}.from", item.get("from"), errors)
            for field in ("why", "suggest"):
                if field in item:
                    _text(f"{path}.{field}", item.get(field), errors)
                elif sleeping:
                    errors.append(f"{path}.{field} 缺少：sleep 時待決定要寫為何卡住（why）與建議答案（suggest），人醒來才能直接拍板")
            if isinstance(item.get("row"), bool) or item.get("row") not in (1, 2):  # true == 1 in Python
                errors.append(f"{path}.row 必須是 1 或 2（決策分流第 1、2 列才問人），收到：{item.get('row')!r}")

    if "decisions" in data:
        for index, item in enumerate(_items(data, "decisions", ("text", "temporary"), errors)):
            _text(f"decisions[{index}].text", item.get("text"), errors)
            if not isinstance(item.get("temporary"), bool):
                errors.append(f"decisions[{index}].temporary 必須是 true/false")

    if "next_step" in data:
        _text("next_step", data.get("next_step"), errors)
    return errors


def _upstream(spec_id: str, deps: dict[str, list[str]]) -> set[str]:
    seen: set[str] = set()
    stack = list(deps.get(spec_id, []))
    while stack:
        current = stack.pop()
        if current not in seen:
            seen.add(current)
            stack.extend(deps.get(current, []))
    return seen


def dispatchable(data: dict[str, Any]) -> tuple[list[str], dict[str, str]]:
    """Specs that can be dispatched now, plus why each other `todo` spec cannot. Assumes valid state."""
    specs = data["specs"]
    status = {s["id"]: s["status"] for s in specs}
    deps = {s["id"]: s["depends_on"] for s in specs}
    open_assumptions = [a for a in data["assumptions"] if not a["confirmed"]]
    ready: list[str] = []
    reasons: dict[str, str] = {}
    for spec in specs:
        if spec["status"] != "todo":
            continue
        sid = spec["id"]
        upstream = _upstream(sid, deps)
        locks = [a for a in open_assumptions if a["made_in"] in upstream]
        waiting = [d for d in spec["depends_on"] if status[d] != "done"]
        if locks:
            reasons[sid] = "鎖住，" + "；".join(f"推定 {a['id']}（出自 {a['made_in']}）未確認" for a in locks)
        elif waiting:
            reasons[sid] = "等上游完成，" + "、".join(f"{d}（{status[d]}）" for d in waiting)
        else:
            ready.append(sid)
    return ready, reasons


def _question_lines(questions: list[dict[str, Any]]) -> list[str]:
    lines = []
    for i, q in enumerate(questions, 1):
        lines.append(f"{i}. {q['text']}（來自 {q['from']}，第 {q['row']} 列）")
        if "why" in q:
            lines.append(f"   - 為何卡住：{q['why']}")
        if "suggest" in q:
            lines.append(f"   - 建議答案：{q['suggest']}")
    return lines or ["無"]


def todo_lines(todos: list[dict[str, Any]]) -> list[str]:
    """the todos a convergence round left, as a table; 「無」 without any. Also used by the retro pack."""
    if not todos:
        return ["無"]
    lines = ["| 內容 | 出自 | 哪一條發現 |", "|---|---|---|"]
    for todo in todos:
        lines.append(f"| {todo['text']} | {todo['from_spec']} | {todo['finding']} |")
    return lines


def render_handoff(data: dict[str, Any], ci: list[str] | None = None) -> str:
    """Markdown handoff, next step first. Decisions marked temporary are left out."""
    ready, reasons = dispatchable(data)
    milestone, mode = data["milestone"], data["mode"]
    lines = [
        "# 交接檔",
        "",
        "> 由 `tools/state_ctl.py handoff` 從 `.yunstack/state.json` 產生；要改就改狀態檔再重產。",
        "",
        "## 下一棒第一步",
        "",
        "接手的主 session 巡檢完就直接做，不用等使用者說繼續；只有要使用者決定或驗收的事才停下來問。",
        "",
        data["next_step"],
        "",
        "## 里程碑基準",
        "",
        f"- 里程碑：{milestone['name']}",
        f"- 起點 commit：{milestone['base_commit']}",
        f"- 用量基準：{milestone['usage_baseline']}",
        "",
        "## 模式",
        "",
        f"- 目前：{mode['name']}",
        f"- 排程叫醒：{mode.get('wake_at') or '無'}",
    ]
    if mode["name"] == "sleep":
        contract = mode["contract"]
        lines += [
            f"- sleep 合約・要做完：{contract['done_when']}",
            f"- sleep 合約・准做：{contract['allowed']}",
            f"- sleep 合約・卡住 {contract['stuck_minutes']} 分鐘就停",
        ]
    lines += [
        "",
        "## 規格",
        "",
        "| 規格 | 狀態 | 相依 | 可派 |",
        "|---|---|---|---|",
    ]
    for spec in data["specs"]:
        sid = spec["id"]
        if sid in ready:
            verdict = "可派"
        else:
            verdict = reasons.get(sid, "—")
        lines.append(f"| {sid} | {spec['status']} | {'、'.join(spec['depends_on']) or '—'} | {verdict} |")
    if ci is not None:
        lines += ["", "## PR 與 CI", "", *ci]
    lines += ["", "## 推定", ""]
    if data["assumptions"]:
        lines += ["| 編號 | 內容 | 出自 | 已確認 |", "|---|---|---|---|"]
        for a in data["assumptions"]:
            lines.append(f"| {a['id']} | {a['text']} | {a['made_in']} | {'是' if a['confirmed'] else '否'} |")
    else:
        lines.append("無")
    lines += ["", "## 待辦（審查留下）", ""]
    lines += todo_lines(data.get("todos") or [])
    lines += ["", "## 進行中子 session", ""]
    if data["sessions"]:
        lines += ["| 規格 | 崗位 | 位址 | 分支 |", "|---|---|---|---|"]
        for s in data["sessions"]:
            lines.append(f"| {s['spec']} | {s['role']} | {s['address']} | {s['branch']} |")
    else:
        lines.append("無")
    lines += ["", "## 待問（已改成白話）", ""]
    lines += _question_lines(data["questions"])
    lines += ["", "## 決定", ""]
    lines += [f"- {d['text']}" for d in data["decisions"] if not d["temporary"]] or ["無"]
    return "\n".join(lines) + "\n"


def _head_commit(root: Path) -> str:
    result = run_git(root, "rev-parse", "--short", "HEAD")
    if git_missing(result):
        return f"無（{GIT_MISSING}）"
    return result.stdout.strip() if result.returncode == 0 else "無（還沒有 commit）"


def _load(root: Path) -> tuple[Any, list[str]]:
    """state.json with its runtime part (tools/state_store.py), and what is wrong with it."""
    if not state_path(root).is_file() and main_copy(root, STATE_REL.as_posix()) is None:
        return None, [f"找不到 {STATE_REL.as_posix()}：先跑 state_ctl.py init"]
    data, problem = read_store(root)
    if data is None:
        return None, [f"{STATE_REL.as_posix()} 不是合法 JSON：{problem}"]
    return data, validate_state(data)


def default_mode_assumption_warnings(data: dict[str, Any]) -> list[str]:
    """Warn when unconfirmed assumptions exist in default mode so they are moved to questions."""
    mode = data.get("mode") if isinstance(data.get("mode"), dict) else {}
    if mode.get("name") != "default":
        return []
    unconfirmed = [
        a for a in (data.get("assumptions") or [])
        if isinstance(a, dict) and not a.get("confirmed")
    ]
    if not unconfirmed:
        return []
    ids = "、".join(str(a.get("id", "?")) for a in unconfirmed)
    return [
        f"[WARN] 目前是 default 模式，但 state.json 有 {len(unconfirmed)} 條未確認的 assumptions（{ids}）："
        "default 模式的待答問題請改放 questions；assumptions 僅供 sleep 推定使用並會鎖住下游規格。"
    ]


def consecutive_delivered_count(data: dict[str, Any]) -> int:
    """Count specs delivered since the last handoff (explicit counter or done specs added since handoff)."""
    milestone = data.get("milestone") if isinstance(data.get("milestone"), dict) else {}
    raw_explicit = milestone.get("delivered_since_handoff", 0)
    explicit = raw_explicit if (isinstance(raw_explicit, int) and not isinstance(raw_explicit, bool) and raw_explicit >= 0) else 0
    done_ids = {
        s["id"]
        for s in (data.get("specs") or [])
        if isinstance(s, dict) and s.get("status") == "done" and isinstance(s.get("id"), str)
    }
    recorded_done = milestone.get("handoff_done_specs")
    if isinstance(recorded_done, list):
        inferred = len(done_ids - {x for x in recorded_done if isinstance(x, str)})
    else:
        inferred = len(done_ids)
    return max(explicit, inferred)


def merged_prs_count(data: dict[str, Any]) -> int:
    """Fix PRs (merge-pr, no spec) merged since the last handoff."""
    milestone = data.get("milestone") if isinstance(data.get("milestone"), dict) else {}
    count = milestone.get("prs_merged_since_handoff", 0)
    return count if isinstance(count, int) and not isinstance(count, bool) and count >= 0 else 0


def consecutive_handoff_warnings(data: dict[str, Any]) -> list[str]:
    """Warn when one main session has delivered specs and merged fix PRs >= CONSECUTIVE_SPECS_HANDOFF_LIMIT times
    in all without a handoff.

    Never silenced by runtime.auto_handoff: false; resets when state_ctl.py handoff runs.
    """
    specs, prs = consecutive_delivered_count(data), merged_prs_count(data)
    if specs + prs < CONSECUTIVE_SPECS_HANDOFF_LIMIT:
        return []
    return [
        f"[WARN] 同一個主 session 換手後已交付規格 {specs} 次、合併小修 PR {prs} 次，合計 {specs + prs} 次"
        f"（達 {CONSECUTIVE_SPECS_HANDOFF_LIMIT} 次提醒門檻）："
        "即使 runtime.auto_handoff 關閉，仍建議立即執行 handoff 換新主 session，避免長對話累積過高快取讀成本（換手後重新起算）。"
    ]


HANDOFF_REMINDER_MARK = "==== 換手提醒 ===="


def handoff_command(root: Path) -> str:
    """The command that writes HANDOFF.md for this project, with this copy of the tool."""
    return f"python {Path(__file__).resolve().as_posix()} handoff --project {Path(root).resolve().as_posix()}"


def handoff_reminder(root: Path, auto_handoff: bool) -> list[str]:
    """The block every successful merge ends with: the user decided each merged spec is followed by a handoff, so
 it is printed every time, never counted and never silenced; runtime.auto_handoff only changes the wording."""
    head = ("現在換手：runtime.auto_handoff 開著，這次合併完就換新主 session" if auto_handoff
            else "建議現在換手：runtime.auto_handoff 關著也照印，合併完換新主 session 最省")
    return ["", HANDOFF_REMINDER_MARK, f"[換手] {head}", f"  1. {handoff_command(root)}",
            "  2. 起新主 session 接手（讀 HANDOFF.md 接著做）", "=" * 19]


def dispatch_handoff_warnings(data: dict[str, Any], root: Path) -> list[str]:
    """Warn before dispatching more work once a spec was delivered since the last handoff; it never blocks."""
    delivered = consecutive_delivered_count(data)
    if delivered < 1:
        return []
    return [f"[WARN] 換手後已合併 {delivered} 份規格還沒換手：建議先換手再派工（照樣派工，不擋）。"
            f"換手指令：{handoff_command(root)}"]


def _print_unreported(root: Path, spec: str) -> None:
    for line in unreported(root, lambda of, _role: of == spec):
        print(line)


def _print_handoff_reminder(root: Path, config: dict[str, Any]) -> None:
    print("\n".join(handoff_reminder(root, bool(config["runtime"]["auto_handoff"]))))


def normalize_usage_baseline(raw: str | None = None, now: dt.datetime | None = None) -> str:
    """Ensure milestone.usage_baseline starts with an ISO 8601 timestamp while keeping any optional note."""
    text = (raw or "").strip()
    if text and parse_baseline(text) is not None:
        return text
    return make_baseline(now=now, note=text)


def usage_baseline_warnings(data: dict[str, Any]) -> list[str]:
    """Warn when milestone.usage_baseline lacks a valid ISO 8601 timestamp."""
    milestone = data.get("milestone") if isinstance(data.get("milestone"), dict) else {}
    raw = str(milestone.get("usage_baseline") or "").strip()
    if parse_baseline(raw) is not None:
        return []
    return [
        f"[WARN] milestone.usage_baseline 缺少有效 ISO 8601 時間戳（目前：{raw or '未設定'}）："
        "cost.py 與 retro_filter.py --pack 無法套用時間窗；請執行 python tools/state_ctl.py baseline 更新基準。"
    ]


def timeline_path(root: Path) -> Path:
    """Path to the project's timeline.jsonl beside state.json."""
    return state_path(root).parent / "state" / "timeline.jsonl"


def record_timeline_event(
    root: Path,
    event: str,
    *,
    spec: str | None = None,
    detail: str = "",
    at: dt.datetime | None = None,
    strict: bool = False,
) -> dict[str, Any] | None:
    """Append one phase timestamp event to `.yunstack/state/timeline.jsonl`."""
    if event not in TIMELINE_EVENTS:
        if strict:
            raise ValueError(f"不認識的時間點事件：{event}（允許：{', '.join(TIMELINE_EVENTS)}）")
        return None
    if not root.is_dir():
        if strict:
            raise FileNotFoundError(f"找不到專案資料夾：{root}")
        return None
    path = timeline_path(root)
    if not strict and not path.parent.parent.is_dir():
        return None
    stamp = (at or dt.datetime.now().astimezone()).isoformat(timespec="seconds")
    record: dict[str, Any] = {"ts": stamp, "event": event}
    if spec:
        record["spec"] = spec
    if detail:
        record["detail"] = detail
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        if strict:
            raise
        return None
    return record


def read_timeline_events(
    root: Path,
    *,
    spec: str | None = None,
    since: dt.datetime | None = None,
) -> list[dict[str, Any]]:
    """Read timeline events from `.yunstack/state/timeline.jsonl`, skipping malformed lines."""
    if not root.is_dir():
        return []
    path = timeline_path(root)
    if not path.is_file():
        return []
    events: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for line in lines:
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict) or item.get("event") not in TIMELINE_EVENTS:
            continue
        when = parse_time(item.get("ts"))
        if when is None:
            continue
        if since is not None and when < since:
            continue
        item_spec = item.get("spec")
        if spec and item_spec and item_spec != spec:
            continue
        events.append({**item, "_dt": when})
    events.sort(key=lambda e: e["_dt"])
    return events


def _print_assumption_warnings(data: dict[str, Any], *, include_handoff: bool = True) -> None:
    for msg in default_mode_assumption_warnings(data):
        print(msg)
    for msg in usage_baseline_warnings(data):
        print(msg)
    if include_handoff:
        for msg in consecutive_handoff_warnings(data):
            print(msg)


def _reset_handoff_counter(root: Path) -> None:
    """Re-read under the state lock, so a spawn registered meanwhile is not written back out (021)."""
    try:
        _reset_counter_locked(root)
    except TimeoutError as exc:  # HANDOFF.md is written already; only the counter is behind
        print(f"[WARN] {exc}：交接計數沒歸零，稍後重跑 handoff")


def _reset_counter_locked(root: Path) -> None:
    with locked(root):
        data, errors = _load(root)
        milestone = data.get("milestone") if isinstance(data, dict) else None
        if errors or not isinstance(milestone, dict):
            return
        done_ids = sorted(
            s["id"]
            for s in (data.get("specs") or [])
            if isinstance(s, dict) and s.get("status") == "done" and isinstance(s.get("id"), str)
        )
        milestone["delivered_since_handoff"] = 0
        milestone["prs_merged_since_handoff"] = 0
        milestone["handoff_done_specs"] = done_ids
        if state_path(root).is_file():
            write_state(root, data)


def _record_spec_delivery(root: Path, kind: str = "spec") -> None:
    """One more delivered spec (merge) or merged fix PR (merge-pr, kind "pr") since the last handoff."""
    try:
        with locked(root):
            data = _count_delivery(root, kind)
    except TimeoutError as exc:  # the merge already happened; only the counter is behind
        print(f"[WARN] {exc}：交接計數沒加 1，下次 handoff 前留意")
        return
    for msg in consecutive_handoff_warnings(data) if data is not None else []:
        print(msg)


def _count_delivery(root: Path, kind: str) -> dict[str, Any] | None:
    data, errors = _load(root)
    if errors or not isinstance(data, dict):
        return None
    milestone = data.get("milestone")
    if not isinstance(milestone, dict):
        return None
    if kind == "pr":
        milestone["prs_merged_since_handoff"] = merged_prs_count(data) + 1
    else:
        milestone["delivered_since_handoff"] = consecutive_delivered_count(data) + 1
    write_state(root, data)
    return data


def _switch_mode(root: Path, data: dict[str, Any], args: argparse.Namespace) -> int:
    old = data.get("mode") if isinstance(data.get("mode"), dict) else {}
    mode = {"name": args.name, "wake_at": old.get("wake_at")}
    if args.name == "sleep":
        mode["contract"] = {"done_when": args.done_when, "allowed": args.allowed, "stuck_minutes": args.stuck_minutes}
    new = {**data, "mode": mode}
    errors = validate_state(new)
    if errors:
        for err in errors:
            print(f"[FAIL] {err}")
        return 1
    write_state(root, new)
    print(f"[OK] 模式：{old.get('name')} → {args.name}；接著用 platform_ctl.py broadcast 通知進行中子 session")
    if old.get("name") == "sleep" and args.name != "sleep":
        print(f"\n## 夜間待決定（{len(new['questions'])} 題）\n")
        print("\n".join(_question_lines(new["questions"])))
    return 0


def _resolve_commit(root: Path, commit: str) -> str | None:
    """Full hash of a commit in the project's repo, so a short and a long hash compare equal; None when unknown.
 Raises OSError without git."""
    result = run_git(root, "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}")
    if git_missing(result):
        raise OSError(GIT_MISSING)
    return result.stdout.strip() if result.returncode == 0 else None


def _approval(root: Path, data: dict[str, Any], args: argparse.Namespace) -> int:
    """An OK holds only for the commit it was given on."""
    spec = next((s for s in data["specs"] if s["id"] == args.spec), None)
    if spec is None:
        print(f"[FAIL] state.json 沒有規格 {args.spec}")
        return 1
    try:
        commit = _resolve_commit(root, args.commit)
    except OSError as exc:
        print(f"[FAIL] {exc}：查不了 {args.commit} 是不是這個 repo 的 commit")
        return 1
    if commit is None:
        print(f"[FAIL] {args.commit} 不是這個 repo 的 commit")
        return 1
    if args.action == "approve":
        spec["approved_commit"] = commit
        write_state(root, data)
        record_timeline_event(root, "user_wait_end", spec=args.spec, detail=f"approve {commit[:12]}")
        print(f"[OK] {args.spec} 核准於 {commit[:12]}")
        return 0
    approved = spec.get("approved_commit")
    if approved is None:
        print(f"[FAIL] {args.spec} 沒有核准紀錄：列進「等你測」")
        return 1
    if approved != commit:
        print(f"[FAIL] {args.spec} 核准的是 {approved[:12]}，現在是 {commit[:12]}：核准後又有改動，重新列進「等你測」")
        return 1
    print(f"[OK] {args.spec} 核准的就是 {commit[:12]}")
    return 0


def _gh(root: Path, *args: str, timeout: float | None = None) -> subprocess.CompletedProcess:
    """One gh command in the project; without gh it fails like a command not found (code 127)."""
    try:
        return subprocess.run(["gh", *args], cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(["gh", *args], 124, "", f"gh {timeout} 秒沒回應")
    except OSError as exc:
        return subprocess.CompletedProcess(["gh", *args], 127, "", f"找不到 gh（GitHub CLI）：{exc}")


def assume_rows(folder: Path) -> list[tuple[int, str]]:
    """(row number, question) of every assume row in the spec's decisions.md."""
    path = folder / "decisions.md"
    try:
        rows = table_rows(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return []
    if not rows or "類別" not in rows[0]:
        return []
    header = rows[0]
    found = []
    for number, cells in enumerate(rows[1:], 1):
        row = dict(zip(header, cells))
        if row.get("類別", "").strip("`").lower() == "assume":
            found.append((number, row.get("問題", "")))
    return found


def post_merge_checks(folder: Path) -> list[tuple[str, str]]:
    """(FR/NFR number, note) for every proof.md entry marked 「合併後驗證」 (main session verifies
 on main after merge; does not require user approval)."""
    proof = folder / PROOF_FILE
    if not proof.is_file():
        return []
    _, entries = parse_proof(proof.read_text(encoding="utf-8", errors="replace"))
    found = []
    for number, (_, body) in entries.items():
        note = proof_item(body, POST_MERGE_MARK)
        if note is not None:
            found.append((number, note))
    return found


def human_test_reasons(root: Path, folder: Path, config: dict[str, Any], commit: str) -> list[str]:
    """why this merge waits for the user to test, from ship's merge-gate table
 (review.human_merge_gate); empty when it does not. A condition left to a human (「待人工驗收」) and a sensitive
 file always wait; all-prs waits for every PR. The other values name things no program can see (a screen that
 changed, real money): the implementer marks those conditions 「待人工驗收」."""
    review = config["review"]
    reasons = []
    if review["human_merge_gate"] == "all-prs":
        reasons.append("review.human_merge_gate 是 all-prs：每個 PR 都等使用者測")
    proof = folder / PROOF_FILE
    if proof.is_file():
        _, entries = parse_proof(proof.read_text(encoding="utf-8", errors="replace"))
        pending = [number for number, (_, body) in entries.items() if proof_item(body, "待人工驗收") is not None]
        if pending:
            reasons.append("規格有要使用者親自測的條件（待人工驗收）：" + "、".join(pending))
    result = run_git(root, "diff", "--no-renames", "--name-only", "--relative", f"{config['git']['main_branch']}...{commit}")
    if result.returncode != 0:
        reasons.append(f"查不了改了哪些檔（git diff：{result.stderr.strip() or GIT_MISSING}），當成要等使用者測")
    else:
        sensitive = sensitive_paths(result.stdout.splitlines(), review)
        if sensitive:
            reasons.append("改到敏感檔（review.sensitive_paths）：" + "、".join(sensitive))
    return reasons


def _check_ok(check: dict[str, Any]) -> tuple[str, bool]:
    """(name, passed) of one entry of a PR's statusCheckRollup: a check run or a commit status."""
    if "state" in check and "conclusion" not in check:  # StatusContext
        return str(check.get("context") or "?"), check.get("state") == "SUCCESS"
    passed = check.get("status") == "COMPLETED" and check.get("conclusion") in ("SUCCESS", "NEUTRAL", "SKIPPED")
    return str(check.get("name") or check.get("context") or "?"), passed


def _checks(pr: dict[str, Any]) -> list[dict[str, Any]]:
    rollup = pr.get("statusCheckRollup")
    return [c for c in rollup if isinstance(c, dict)] if isinstance(rollup, list) else []


def find_pr(root: Path, commit: str) -> tuple[dict[str, Any] | None, str]:
    """The open PR whose head is the commit, or None and why not."""
    result = _gh(root, "pr", "list", "--state", "open", "--limit", "100",
                 "--json", "number,url,headRefOid,isDraft,statusCheckRollup")
    if result.returncode != 0:
        return None, f"查不了 PR（gh：{result.stderr.strip() or result.returncode}）：git.remote_mode 是 pr-workflow，要用 gh 查 PR 與 CI"
    try:
        listed = json.loads(result.stdout or "[]")
    except ValueError:
        listed = None
    if not isinstance(listed, list):
        return None, f"gh pr list 的輸出不是 JSON 清單：{result.stdout[:200]}"
    prs = [pr for pr in listed if isinstance(pr, dict) and pr.get("headRefOid") == commit]
    if not prs:
        return None, f"找不到 head 是 {commit[:12]} 的 PR：先推分支、開 PR（state_ctl.py open-pr；git.remote_mode: pr-workflow）"
    return prs[0], ""


def pr_problems(root: Path, commit: str, config: dict[str, Any]) -> list[str]:
    """ (git.remote_mode: pr-workflow): an open PR whose head is the commit, every check finished
 green, and the quality gate (cicd.quality_gate.provider) among them."""
    pr, why = find_pr(root, commit)
    if pr is None:
        return [why]
    checks = [_check_ok(c) for c in _checks(pr)]
    if not checks:
        return [f"PR #{pr.get('number')} 還沒有任何 CI 檢查結果：等 CI 跑完再合併"]
    problems = []
    failed = [name for name, passed in checks if not passed]
    if failed:
        problems.append(f"PR #{pr.get('number')} 的 CI 與品質門檻沒全過（沒跑完或沒過）：" + "、".join(failed))
    provider = ((config.get("cicd") or {}).get("quality_gate") or {}).get("provider") or "none"
    if provider != "none" and not any("quality" in name.lower() or provider in name.lower() for name, _ in checks):
        problems.append(f"PR #{pr.get('number')} 沒有品質門檻（cicd.quality_gate.provider: {provider}）的檢查結果")
    return problems


def ci_lines(root: Path) -> list[str]:
    """One handoff line per open PR with its CI result; never raises, so no network never blocks a handoff."""
    try:
        remote_mode = load_valid_config(project_root=root)["git"]["remote_mode"]
    except (OSError, ValueError) as exc:
        return [f"- 查不到：{exc}"]
    if remote_mode != "pr-workflow":
        return [f"- 沒查：git.remote_mode 是 {remote_mode}"]
    result = _gh(root, "pr", "list", "--state", "open", "--limit", "20",
                 "--json", "number,title,headRefOid,statusCheckRollup", timeout=30)
    try:
        prs = json.loads(result.stdout) if result.returncode == 0 else None
    except ValueError:
        prs = None
    if not isinstance(prs, list) or not all(isinstance(pr, dict) for pr in prs):
        reason = (result.stderr or result.stdout).strip().split("\n", 1)[0][:200]
        return [f"- 查不到，接手後先跑 `gh pr checks`（gh 結束碼 {result.returncode}：{reason}）"]
    lines = []
    for pr in prs:
        checks = _checks(pr)
        running, failed = [], []
        for check in checks:
            name, passed = _check_ok(check)
            if check.get("state") in ("PENDING", "EXPECTED") if "state" in check else check.get("status") != "COMPLETED":
                running.append(name)
            elif not passed:
                failed.append(name)
        if failed:
            verdict = "[FAIL] 沒過：" + "、".join(failed)
        elif running:
            verdict = "還在跑：" + "、".join(running)
        else:
            verdict = "全過" if checks else "還沒有 CI 檢查結果"
        lines.append(f"- PR #{pr.get('number')} {pr.get('title') or ''}（{str(pr.get('headRefOid'))[:7]}）：{verdict}")
    return lines or ["- 沒有開啟中的 PR"]


def unreviewed_code(root: Path, record: Path, skip_folder: str, commit: str, config: dict[str, Any]) -> list[str]:
    """Why the branch's code is not all reviewed: no round in `record` (a review.md), or code changed after its last
 round. Documents, the spec's own folder and code that came in from the main branch do not count."""
    main_branch = config["git"]["main_branch"]

    def code_between(span: str) -> set[str]:
        result = run_git(root, "diff", "--no-renames", "--name-only", "--relative", span)
        if result.returncode != 0:
            raise PlanError(f"git diff {span} 失敗：{result.stderr.strip() or GIT_MISSING}")
        return set(changed_code_since(root, "", skip_folder, set(result.stdout.splitlines())))

    try:
        branch = code_between(f"{main_branch}...{commit}")
        if not branch:
            return []
        rounds = _rounds(record.read_text(encoding="utf-8")) if record.is_file() else []
        if not rounds:
            return [f"沒有審查紀錄（{record.as_posix()} 沒有「## 第 N 輪（<commit>）」），但改了程式：" + "、".join(sorted(branch))]
        last = rounds[-1][1]
        left = sorted(branch & code_between(f"{last}..{commit}"))
    except (OSError, ValueError, GitMissing, PlanError) as exc:
        return [f"查不了有沒有審過：{exc}"]
    return [f"最後一輪審查（{last}）之後又改了程式，還沒審：" + "、".join(left)] if left else []


def _review_gate(problems: list[str], user_ok: bool) -> list[str]:
    """The problems that still block; with the user's OK they are only printed."""
    if user_ok and problems:
        print("[WARN] 使用者知道下列問題仍同意合併（--user-ok）：")
        print("\n".join(f"  - {item}" for item in problems))
        return []
    return problems


def _push(root: Path) -> subprocess.CompletedProcess:
    return run_git(root, "push", "-u", "origin", "HEAD")


def _spec_title(folder: Path) -> str:
    try:
        lines = (folder / "spec.md").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        lines = []
    return next((line.lstrip("#").strip() for line in lines if line.startswith("#")), folder.name)


def _open_pr(root: Path, args: argparse.Namespace) -> int:
    """push this branch and open its PR into git.main_branch; git.open_as_draft opens a draft."""
    try:
        config = load_valid_config(project_root=root)
    except (OSError, ValueError) as exc:
        print(f"[FAIL] {exc}")
        return 1
    if config["git"]["remote_mode"] != "pr-workflow":
        print(f"[FAIL] git.remote_mode 是 {config['git']['remote_mode']}：這個指令只開本專案的 PR（pr-workflow）")
        return 1
    folder = root / "specs" / args.spec
    if not (folder / "spec.md").is_file():
        print(f"[FAIL] 找不到規格 specs/{args.spec}/spec.md")
        return 1
    pushed = _push(root)
    if pushed.returncode != 0:
        print(f"[FAIL] 推分支失敗（git push）：{pushed.stderr.strip() or GIT_MISSING}")
        return 1
    existing = _gh(root, "pr", "view", "--json", "number")
    if existing.returncode == 0:
        try:
            number = json.loads(existing.stdout)["number"]
        except (ValueError, KeyError, TypeError):
            number = "?"
        print(f"[OK] 這個分支已有 PR #{number}，已推上最新 commit，不再開")
        return 0
    command = ["pr", "create", "--base", config["git"]["main_branch"], "--title", _spec_title(folder),
               "--body", f"規格：specs/{args.spec}/spec.md"]
    if config["git"]["open_as_draft"]:
        command.append("--draft")
    created = _gh(root, *command)
    if created.returncode != 0:
        print(f"[FAIL] 開 PR 失敗（gh）：{created.stderr.strip()}")
        return 1
    kind = "草稿 PR（git.open_as_draft: true，合併前由 merge 轉正式）" if config["git"]["open_as_draft"] else "PR"
    print(f"[OK] 已開{kind}：{created.stdout.strip()}")
    return 0


def _merge(root: Path, args: argparse.Namespace) -> int:
    """after ready passes, a draft PR is marked ready, then merged with a merge commit,
 only when its head is still the commit that was checked."""
    if _ready(root, args) != 0:
        print("[FAIL] 合併前檢查沒過，不合併")
        return 1
    config = load_valid_config(project_root=root)
    commit = _resolve_commit(root, args.commit)  # ready resolved it already: not None here
    if _merged(root / "specs" / args.spec, root, config["git"]["main_branch"], commit):
        _print_unreported(root, args.spec)
        return 0  # ready already said the commit is on the main branch
    if config["git"]["remote_mode"] != "pr-workflow":
        print(f"[OK] git.remote_mode 是 {config['git']['remote_mode']}：沒有 PR，照 ship 在本機用 git merge --no-ff 合併")
        _print_unreported(root, args.spec)
        _print_handoff_reminder(root, config)
        return 0
    number = _merge_open_pr(root, commit, args.spec)
    if number is None:
        return 1
    record_timeline_event(root, "spec_merged", spec=args.spec, detail=f"PR #{number}")
    _record_spec_delivery(root)
    _print_unreported(root, args.spec)
    _print_handoff_reminder(root, config)
    return 0


def _merge_pr(root: Path, args: argparse.Namespace) -> int:
    """merge for a branch that belongs to no spec: reviewed, CI green, and the user's OK when a sensitive file changed."""
    try:
        config = load_valid_config(project_root=root)
        commit = _resolve_commit(root, args.commit)
    except (OSError, ValueError) as exc:
        print(f"[FAIL] {exc}")
        return 1
    if config["git"]["remote_mode"] != "pr-workflow":
        print(f"[FAIL] git.remote_mode 是 {config['git']['remote_mode']}：merge-pr 只合併本專案的 PR（pr-workflow）")
        return 1
    if commit is None:
        print(f"[FAIL] {args.commit} 不是這個 repo 的 commit")
        return 1
    record = Path(args.review)
    if not record.is_absolute():
        record = root / record
    missing = _review_gate(unreviewed_code(root, record, ".yunstack", commit, config)
                           + human_test_reasons(root, record.parent, config, commit), args.user_ok)
    missing += pr_problems(root, commit, config)
    if missing:
        print(f"[FAIL] 缺 {len(missing)} 樣，不准合併：")
        print("\n".join(f"- {item}" for item in missing))
        return 1
    if _merge_open_pr(root, commit) is None:
        return 1
    _record_spec_delivery(root, kind="pr")
    _print_handoff_reminder(root, config)
    return 0


def _record_ci_times(root: Path, pr: dict[str, Any], spec: str | None) -> None:
    """How long CI ran on the merged commit, from the checks' own times: an open PR also waits for its review."""
    spans = [(parse_time(c.get("startedAt")), parse_time(c.get("completedAt"))) for c in _checks(pr)
             if not str(c.get("startedAt")).startswith("0001")]  # gh's "not set"
    spans = [(start, end) for start, end in spans if start and end and end >= start]
    if spans:
        detail = f"PR #{pr.get('number')}"
        record_timeline_event(root, "ci_start", spec=spec, detail=detail, at=min(start for start, _ in spans))
        record_timeline_event(root, "ci_end", spec=spec, detail=detail, at=max(end for _, end in spans))


def _merge_open_pr(root: Path, commit: str, spec: str | None = None) -> str | None:
    """Merge the open PR whose head is the checked commit, a draft marked ready first; its number, or None when it failed."""
    pr, why = find_pr(root, commit)
    if pr is None:
        print(f"[FAIL] {why}")
        return None
    number = str(pr.get("number"))
    if pr.get("isDraft"):
        marked = _gh(root, "pr", "ready", number)
        if marked.returncode != 0:
            print(f"[FAIL] 草稿 PR #{number} 轉正式失敗（gh pr ready）：{marked.stderr.strip()}")
            return None
        print(f"[OK] 草稿 PR #{number} 已轉正式")
    merged = _gh(root, "pr", "merge", number, "--merge", "--match-head-commit", commit)
    if merged.returncode != 0:
        print(f"[FAIL] 合併 PR #{number} 失敗（gh pr merge）：{merged.stderr.strip()}")
        return None
    print(f"[OK] 已合併 PR #{number}（merge commit）")
    _record_ci_times(root, pr, spec)
    return number


def _ready(root: Path, args: argparse.Namespace) -> int:
    """The check before ship merges one spec.
 - git.remote_mode upstream-fork never merges here; pr-workflow needs a green PR whose head is
 the commit; local-only asks for no PR.
 - prints the spec's assume decisions, and the handoff reminder when
 runtime.auto_handoff is on; neither blocks.
 - review.human_merge_gate says whether the user tests first; then the commit recorded at the
 user's OK (state_ctl approve) must be the commit being merged. Otherwise no OK is asked for.
 - every code change was in a review round (unreviewed_code), unless the user agreed anyway (--user-ok).
 - to with review.completion_report on, the plain overview and report.html are there.
 A commit already on the main branch has nothing to merge and is not backfilled (predates these);
 spec.md on the main branch alone is not that (fix3)."""
    try:
        config = load_valid_config(project_root=root)
    except (OSError, ValueError) as exc:
        print(f"[FAIL] {exc}")
        return 1
    remote_mode = config["git"]["remote_mode"]
    if remote_mode == "upstream-fork":
        print("[FAIL] git.remote_mode 是 upstream-fork：這裡不合併，PR 送到上游後由上游的維護者合併")
        return 1
    folder = root / "specs" / args.spec
    if not (folder / "spec.md").is_file():
        print(f"[FAIL] 找不到規格 specs/{args.spec}/spec.md")
        return 1
    rows = assume_rows(folder)
    if rows:
        listed = "、".join(str(number) for number, _ in rows)
        print(f"[INFO] decisions.md 有 {len(rows)} 條 assume（第 {listed} 列），合併前看過：")
        print("\n".join(f"  {number}. {question}" for number, question in rows))
    if config["runtime"]["auto_handoff"]:
        print("[INFO] runtime.auto_handoff 開著：合併後要交給 handoff 換主 session")
    state_data, state_errors = _load(root)
    if not state_errors and isinstance(state_data, dict):
        for msg in consecutive_handoff_warnings(state_data):
            print(msg)
    if (config.get("retro") or {}).get("auto_run"):
        print("[INFO] retro.auto_run 開著：合併後要自動派 retro_writer 寫複盤報告")
    after_merge = post_merge_checks(folder)
    if after_merge:
        print(f"[INFO] 合併後由主 session 在主幹驗證（{POST_MERGE_MARK}，共 {len(after_merge)} 條，不用等使用者測）：")
        print("\n".join(f"  - {number}：{note}" for number, note in after_merge))
    try:
        commit = _resolve_commit(root, args.commit)
    except OSError as exc:
        print(f"[FAIL] {exc}：查不了 {args.commit} 是不是這個 repo 的 commit")
        return 1
    if commit is None:
        print(f"[FAIL] {args.commit} 不是這個 repo 的 commit")
        return 1
    if _merged(folder, root, config["git"]["main_branch"], commit):
        print(f"[OK] {args.spec} 的 {commit[:12]} 已在主幹 {config['git']['main_branch']}：沒有要合併的，不補完成報告")
        return 0

    missing = []
    reasons = human_test_reasons(root, folder, config, commit)
    if reasons:
        data, errors = _load(root)
        spec = None if errors else next((s for s in data["specs"] if s["id"] == args.spec), None)
        approved = spec.get("approved_commit") if spec else None
        why = "要等使用者親自測（" + "；".join(reasons) + "）"
        if errors:
            missing += [f"{why}，但讀不了狀態檔：{err}" for err in errors]
        elif spec is None:
            missing.append(f"{why}，但 state.json 沒有規格 {args.spec}")
        elif approved is None:
            missing.append(f"{why}，還沒記下使用者 OK 的 commit（state_ctl.py approve）")
        elif approved != commit:
            missing.append(f"{why}；OK 時記下的是 {approved[:12]}，要合併的是 {commit[:12]}：核准後又有改動，重新列進「等你測」")
    missing += _review_gate(unreviewed_code(root, folder / "review.md", f"specs/{args.spec}", commit, config), args.user_ok)
    if config["review"]["completion_report"]:
        overview = folder / "overview.md"
        if not overview.is_file() or not overview.read_text(encoding="utf-8", errors="replace").strip():
            missing.append(f"白話總覽 {overview.relative_to(root).as_posix()}（notifier_summary 寫；review.completion_report 開著）")
        if not (folder / "report.html").is_file():
            missing.append(f"完成告知 specs/{args.spec}/report.html（tools/report.py 產生；review.completion_report 開著）")
    else:
        print("[INFO] 完成報告開關關著（review.completion_report: false）：不檢查總覽與 report.html")
    if remote_mode == "pr-workflow":
        missing += pr_problems(root, commit, config)
    if missing:
        print(f"[FAIL] {args.spec} 缺 {len(missing)} 樣，不准合併：")
        print("\n".join(f"- {item}" for item in missing))
        return 1
    print(f"[OK] {args.spec} 可以合併 {commit[:12]}" + ("（使用者 OK 過這個 commit）" if reasons else "（不用等使用者測）"))
    return 0


def _add_spec(root: Path, data: dict[str, Any], args: argparse.Namespace) -> int:
    """Append one spec as todo; the whole file is validated first, so a duplicate or unknown dependency writes nothing."""
    deps = [item.strip() for item in args.depends_on.split(",") if item.strip()]
    if any(spec.get("id") == args.spec for spec in data.get("specs") or []):
        print(f"[FAIL] 規格 {args.spec} 已經登記過")
        return 1
    data.setdefault("specs", []).append({"id": args.spec, "status": "todo", "depends_on": deps})
    errors = validate_state(data)
    if errors:
        for err in errors:
            print(f"[FAIL] {err}")
        return 1
    write_state(root, data)
    print(f"[OK] 已登記 {args.spec}（todo，相依：{'、'.join(deps) or '無'}）")
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    parser = argparse.ArgumentParser(description="狀態檔與交接檔")
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("init", "baseline", "mark", "validate", "add-spec", "drop-session", "dispatchable", "handoff", "mode",
                 "approve", "approval", "ready", "open-pr", "merge", "merge-pr"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--project", default=".")
        if name in ("approve", "approval", "ready", "open-pr", "merge", "add-spec"):
            cmd.add_argument("spec", help="規格編號，例 001-due-dates")
        if name == "add-spec":
            cmd.add_argument("--depends-on", default="", help="相依規格編號，逗號分隔")
        if name == "drop-session":
            cmd.add_argument("address", help="sessions 裡的位址（名稱）")
        if name in ("approve", "approval", "ready", "merge", "merge-pr"):
            cmd.add_argument("commit")
        if name in ("ready", "merge", "merge-pr"):
            cmd.add_argument("--user-ok", action="store_true", help="使用者看過列出的未審程式，仍同意合併")
        if name == "merge-pr":
            cmd.add_argument("--review", required=True, help="審查紀錄檔，標題格式同 review.md：## 第 N 輪（<commit>）")
        if name == "mode":
            cmd.add_argument("name", choices=MODES)
            cmd.add_argument("--done-when", help="sleep 合約：要做完什麼")
            cmd.add_argument("--allowed", help="sleep 合約：准做什麼")
            cmd.add_argument("--stuck-minutes", type=int, help="sleep 合約：卡住幾分鐘就停")
        if name == "init":
            cmd.add_argument("--milestone", required=True)
            cmd.add_argument("--usage", default="", help="選填用量備註或 ISO 8601 基準（未含時間時自動補上目前 ISO 時間戳）")
            cmd.add_argument("--next", default="跑 dispatch：讀狀態檔、巡檢子 session、派可派規格")
        if name == "baseline":
            cmd.add_argument("--note", default="", help="選填備註（例：5 小時 20%%、每週 13%%）")
            cmd.add_argument("--at", help="指定 ISO 8601 時間戳（預設目前本機時間）")
            cmd.add_argument("--update-commit", action="store_true", help="同時將 milestone.base_commit 更新為目前 HEAD")
        if name == "mark":
            cmd.add_argument("event", choices=TIMELINE_EVENTS, help="關鍵步驟時間點事件")
            cmd.add_argument("--spec", help="規格編號（例 001-demo）")
            cmd.add_argument("--note", default="", help="選填補充說明")
            cmd.add_argument("--at", help="指定 ISO 8601 時間戳（預設目前本機時間）")
        if name == "handoff":
            cmd.add_argument("--out")
    args = parser.parse_args(argv)
    root = Path(args.project)

    if args.action == "init":
        if not root.is_dir():
            print(f"[FAIL] 找不到專案資料夾：{root}")
            return 1
        path = state_path(root)
        data = {
            "milestone": {
                "name": args.milestone,
                "base_commit": _head_commit(root),
                "usage_baseline": normalize_usage_baseline(args.usage),
            },
            "mode": {"name": "default", "wake_at": None},
            "specs": [], "assumptions": [], "sessions": [], "questions": [], "decisions": [],
            "next_step": args.next,
        }
        errors = validate_state(data)
        if errors:
            for err in errors:
                print(f"[FAIL] {err}")
            return 1
        path.parent.mkdir(parents=True, exist_ok=True)  # the lock lives in it: without the folder there is no lock
        try:
            with locked(root):  # check and write as one step: two init at once must not both win
                if path.exists():
                    print(f"[FAIL] {path} 已存在，不覆蓋")
                    return 1
                write_state(root, data)
        except TimeoutError as exc:
            print(f"[FAIL] {exc}；沒建立 {path}，稍後重跑")
            return 1
        print(f"[OK] 已建立 {path}")
        return 0

    if args.action == "mark":
        if not root.is_dir():
            print(f"[FAIL] 找不到專案資料夾：{root}")
            return 1
        at_dt: dt.datetime | None = None
        if args.at:
            at_dt = parse_time(args.at)
            if at_dt is None:
                print(f"[FAIL] --at 不是有效 ISO 8601 時間：{args.at}")
                return 1
        try:
            rec = record_timeline_event(root, args.event, spec=args.spec, detail=args.note, at=at_dt, strict=True)
        except (OSError, ValueError) as exc:
            print(f"[FAIL] 寫入時間點失敗：{exc}")
            return 1
        print(f"[OK] 已記錄時間點：{rec['event']} @ {rec['ts']}")
        return 0
    if args.action == "ready":
        return _ready(root, args)  # the switch comes first: off needs no state.json
    if args.action == "open-pr":
        return _open_pr(root, args)
    if args.action == "merge":
        return _merge(root, args)
    if args.action == "merge-pr":
        return _merge_pr(root, args)
    if args.action in LOCKED_ACTIONS:
        try:
            with locked(root):  # read, change and write back as one step (021)
                return _loaded_action(root, args)
        except TimeoutError as exc:
            print(f"[FAIL] {exc}；沒有改任何東西，稍後重跑")
            return 1
        except OSError as exc:  # e.g. a read-only runtime.json: _swap names the file and leaves no temp file
            print(f"[FAIL] {exc}；排除原因後重跑")
            return 1
    return _loaded_action(root, args)


LOCKED_ACTIONS = ("mode", "baseline", "approve", "add-spec", "drop-session")


def _loaded_action(root: Path, args: argparse.Namespace) -> int:
    data, errors = _load(root)
    if args.action == "mode" and isinstance(data, dict):
        return _switch_mode(root, data, args)  # rewrites the mode section, so a broken one can be fixed here
    if args.action == "baseline" and isinstance(data, dict) and isinstance(data.get("milestone"), dict):
        now_dt: dt.datetime | None = None
        if args.at:
            # Keep the offset the user gave; parse_time would shift it to this machine's zone.
            try:
                now_dt = dt.datetime.fromisoformat(args.at)
            except ValueError:
                print(f"[FAIL] --at 不是有效 ISO 8601 時間：{args.at}")
                return 1
            if now_dt.tzinfo is None:
                now_dt = now_dt.astimezone()
        data["milestone"]["usage_baseline"] = make_baseline(now=now_dt, note=args.note)
        if args.update_commit:
            data["milestone"]["base_commit"] = _head_commit(root)
        err_after = validate_state(data)
        if err_after:
            for err in err_after:
                print(f"[FAIL] {err}")
            return 1
        write_state(root, data)
        print(f"[OK] 已更新用量基準：{data['milestone']['usage_baseline']}")
        return 0
    if errors:
        for err in errors:
            print(f"[FAIL] {err}")
        return 1
    if args.action in ("approve", "approval"):
        return _approval(root, data, args)
    if args.action == "add-spec":
        return _add_spec(root, data, args)
    if args.action == "drop-session":
        kept = [s for s in data["sessions"] if s.get("address") != args.address]
        if len(kept) == len(data["sessions"]):
            print(f"[FAIL] sessions 裡沒有 {args.address}")
            return 1
        data["sessions"] = kept
        write_runtime(root, data)
        print(f"[OK] 已從 sessions 移除 {args.address}")
        return 0
    if args.action == "validate":
        print(f"[OK] {state_path(root)} 驗證通過")
        _print_assumption_warnings(data)
    elif args.action == "dispatchable":
        ready, reasons = dispatchable(data)
        print("可派：")
        print("\n".join(f"  {sid}" for sid in ready) or "  （無）")
        print("不可派：")
        print("\n".join(f"  {sid}：{why}" for sid, why in reasons.items()) or "  （無）")
        _print_assumption_warnings(data)
        for msg in dispatch_handoff_warnings(data, root):
            print(msg)
    else:
        out = Path(args.out) if args.out else root / "HANDOFF.md"
        out.write_text(render_handoff(data, ci_lines(root)), encoding="utf-8")
        _reset_handoff_counter(root)
        print(f"[OK] 已寫入 {out}")
        merged = {s["id"] for s in data["specs"] if s["status"] == "done"}
        merged |= {e.get("spec") for e in read_timeline_events(root) if e["event"] == "spec_merged"}
        for line in unreported(root, lambda of, _role: of is None or of in merged):
            print(line)
        _print_assumption_warnings(data, include_handoff=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
