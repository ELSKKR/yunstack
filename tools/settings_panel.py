"""Settings panel: a local web page to change this project's yunstack settings.

Usage (in the project folder):
 python <yunstack>/tools/settings_panel.py # open the panel for the project in the current folder
 python <yunstack>/tools/settings_panel.py --setup # setup: pick the choice settings, press Done, panel closes
 python <yunstack>/tools/settings_panel.py --setup --apply [--preset NAME] [--set KEY=VALUE ...] # headless/unattended setup
 python <yunstack>/tools/settings_panel.py --no-browser

Only reads and writes the project's `.yunstack/` and the user's presets folder; listens on
127.0.0.1 only and every request needs the random pass code the opened URL carries.
Setting texts (Chinese and English) live in tools/panel/settings.json.
"""
from __future__ import annotations

import time

T0 = time.perf_counter()  # "open" seconds count from here

import argparse
import copy
import datetime
import hashlib
import hmac
import html
import http.server
import json
import re
import secrets
import shutil
import sys
import threading
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import workflow_config as wc
from tools.git_cmd import detect_default_branch

PANEL_DIR = Path(__file__).resolve().parent / "panel"
TEXTS = json.loads((PANEL_DIR / "settings.json").read_text(encoding="utf-8"))
BACKUP_REL = Path(".yunstack") / "state" / "panel-backups"
KEEP_BACKUPS = 10
RECOMMEND_REL = Path(".yunstack") / "recommendations.json"  # written by start-project / setup
PRESET_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}")
STRICTNESS = {"off": 0, "ask": 1, "block": 2}
UNWRITTEN = {
    "runtime.auto_archive": True,
    "runtime.auto_archive_keep": [],
    "review.completion_report": True,
    "retro.auto_run": False,
    "verification.slow_checks": [],
    "verification.stop_hook_frequency": "related",
}  # what validate_config assumes
MAX_BODY = 16 * 1024 * 1024  # the page sends a few KB; this only stops a huge body from filling memory
DEFAULT_ROLE = {"engine": "claude", "model": "opus", "effort": "medium"}  # setup default for every role (審查第 1 輪使用者定)
DEFAULT_FROM = {"spec_writer": "implementer", "retro_writer": "retro_scanner"}  # old roles.yaml fallback
RESTART_PREFIXES = ("roles.", "runtime.", "modules.")  # running sub-sessions read these only when they start
NO_RESTART_PREFIX = "runtime.auto_archive"  # except these two, read each time a session is accepted


class PanelError(Exception):
    """A request the panel refuses; the message is shown to the user."""


#---------- texts ----------

# (runtime.platform, setting) -> why the setting does nothing there; the panel shows it beside the setting
NO_EFFECT = {
    ("mira", "runtime.autocompact_tokens"): {
        "zh": "此平台無作用：Mira 開對話時傳不進壓縮門檻，要改 Mira 各 claude 帳號自己的設定"
              "（settings.json 的 autoCompactWindow）；python tools/doctor.py 會比對兩邊是否一致。",
        "en": "No effect on this platform: Mira cannot pass the threshold to a new conversation. Change each Mira claude "
              "account's own setting (autoCompactWindow in its settings.json); python tools/doctor.py compares the two.",
    },
    ("mira", "runtime.auto_trust_worktree"): {
        "zh": "此平台無作用：Mira 不會問工作資料夾要不要信任。",
        "en": "No effect on this platform: Mira never asks whether to trust a work folder.",
    },
}


def lang_of(value: str | None) -> str:
    """'zh' for any Chinese browser or setting, else 'en'."""
    if value and value.lower().startswith("zh"):
        return "zh"
    return "en"


def pick(texts: dict[str, str] | list[str], lang: str) -> str:
    if isinstance(texts, list):
        return texts[0] if lang == "zh" else texts[1]
    return texts[lang]


def all_items() -> list[dict[str, Any]]:
    return [item for page in TEXTS["pages"] for item in page["items"]]


def item_kinds() -> dict[str, str]:
    kinds = {item["path"]: item["kind"] for item in all_items()}
    kinds.update({f"safety_hooks.rules.{name}": "rule" for name in wc.SAFETY_RULE_DEFAULTS})
    kinds.update({f"roles.{name}": "role" for name in wc.ROLE_NAMES})
    kinds["preset"] = "choice"
    return kinds


def kind_of(path: str) -> str | None:
    keys = path.split(".")
    if len(keys) == 4 and keys[:2] == ["review", "levels"] and keys[3] in wc.REVIEWER_ROLES:
        return "count"  # reviewers per level, changed on the review chart
    return item_kinds().get(path)


#---------- YAML text edits that keep every other line and comment ----------

def yaml_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = re.sub(r"[\x00-\x1f]", " ", str(value)).strip()
    if text and re.fullmatch(r"[A-Za-z0-9._/@*-]+", text) and text.lower() not in ("null", "true", "false", "yes", "no", "~"):
        try:
            float(text)
        except ValueError:
            return text
    return json.dumps(text, ensure_ascii=False)  # "..." with \" and \\, which parse_yaml_text reads back


def yaml_value_lines(value: Any, kind: str, indent: int) -> tuple[str, list[str]]:
    """(text after 'key:', child lines). Lists are written as blocks: flow lists would split on commas."""
    pad = " " * (indent + 2)
    if kind == "rule":
        return "{" + ", ".join(f"{mode}: {value[mode]}" for mode in wc.SAFETY_MODES) + "}", []
    if isinstance(value, list):
        if not value:
            return "[]", []
        lines = []
        for entry in value:
            if isinstance(entry, dict):
                first = True
                for key, inner in entry.items():
                    lines.append(f"{pad}{'- ' if first else '  '}{key}: {yaml_scalar(inner)}")
                    first = False
            else:
                lines.append(f"{pad}- {yaml_scalar(entry)}")
        return "", lines
    return yaml_scalar(value), []


def _content(line: str) -> tuple[bool, int]:
    stripped = line.lstrip(" ")
    return bool(stripped) and not stripped.startswith("#"), len(line) - len(stripped)


def _find(lines: list[str], keys: list[str]) -> list[tuple[int, int, int]]:
    """For each key found in order: (line index, block end, indent). Stops at the first key not found."""
    start, end, indent, found = 0, len(lines), 0, []
    for key in keys:
        at = None
        for i in range(start, end):
            is_content, ind = _content(lines[i])
            if is_content and ind == indent and re.match(re.escape(key) + r"\s*:", lines[i].strip()):
                at = i
                break
        if at is None:
            break
        block_end = at + 1
        while block_end < end:
            is_content, ind = _content(lines[block_end])
            if is_content and ind <= indent:
                break
            block_end += 1
        found.append((at, block_end, indent))
        child = next((_content(lines[i])[1] for i in range(at + 1, block_end) if _content(lines[i])[0]), indent + 2)
        start, end, indent = at + 1, block_end, child
    return found


def _trim_end(lines: list[str], start: int, end: int) -> int:
    while end > start and not lines[end - 1].strip():
        end -= 1
    return end


def set_yaml_value(text: str, keys: list[str], value: Any, kind: str) -> str:
    """Set keys to value; keeps the line's trailing comment and every other line. Adds missing parents."""
    lines = text.splitlines()
    found = _find(lines, keys)
    if len(found) == len(keys):
        at, block_end, indent = found[-1]
        head = wc._strip_inline_comment(lines[at])
        comment = lines[at][len(head):]
        inline, children = yaml_value_lines(value, kind, indent)
        prefix = head[: head.index(":") + 1]
        lines[at: _trim_end(lines, at + 1, block_end)] = [f"{prefix} {inline}".rstrip() + comment, *children]
        return "\n".join(lines) + "\n"
    depth = len(found)
    if found:
        parent_at, parent_end, parent_indent = found[-1]
        indent = next((_content(lines[i])[1] for i in range(parent_at + 1, parent_end) if _content(lines[i])[0]),
                      parent_indent + 2)
        insert_at = _trim_end(lines, parent_at + 1, parent_end)
    else:
        indent, insert_at = 0, len(lines)
    tail = keys[depth:]
    new = [" " * (indent + 2 * j) + key + ":" for j, key in enumerate(tail[:-1])]
    last_indent = indent + 2 * (len(tail) - 1)
    inline, children = yaml_value_lines(value, kind, last_indent)
    new.append((" " * last_indent + f"{tail[-1]}: {inline}").rstrip())
    new += children
    if not found and lines and lines[-1].strip():
        new.insert(0, "")
    lines[insert_at:insert_at] = new
    return "\n".join(lines) + "\n"


def delete_yaml_key(text: str, keys: list[str]) -> str:
    """Remove keys and its block; a parent left with no content goes too, so it cannot override the preset with null."""
    lines = text.splitlines()
    for depth in range(len(keys), 0, -1):
        found = _find(lines, keys[:depth])
        if len(found) < depth:
            return "\n".join(lines) + "\n"
        at, block_end, _ = found[-1]
        if depth < len(keys) and any(_content(lines[i])[0] for i in range(at + 1, block_end)):
            break
        del lines[at: _trim_end(lines, at + 1, block_end)]
    return "\n".join(lines) + "\n"


def get_path(data: Any, keys: list[str]) -> Any:
    for key in keys:
        if not isinstance(data, dict) or key not in data:
            return None
        data = data[key]
    return data


def has_path(data: Any, keys: list[str]) -> bool:
    for key in keys:
        if not isinstance(data, dict) or key not in data:
            return False
        data = data[key]
    return True


def old_switches(path: str) -> list[list[str]]:
    """Old switches the project file may still use for this setting; they count as its value."""
    keys = [["safety_hooks", old] for old, (rule, _, _) in wc.OLD_SAFETY_SWITCHES.items()
            if path == f"safety_hooks.rules.{rule}"]
    if path == "safety_hooks.blocked_remotes":
        keys.append(["safety_hooks", wc.UPSTREAM_SWITCH])
    if path == "review.completion_report":  # load turns the old key into this switch
        keys.append(["review", wc.OLD_REPORT_SWITCH])
    return keys


def project_has(raw: dict[str, Any], path: str) -> bool:
    return any(has_path(raw, keys) for keys in [path.split("."), *old_switches(path)])


def delete_setting(text: str, path: str, keep_own: bool = False) -> str:
    """Remove the setting and its old switches; keep_own leaves the key itself so an overwrite keeps its comment."""
    for keys in old_switches(path) if keep_own else [path.split("."), *old_switches(path)]:
        text = delete_yaml_key(text, keys)
    return text


def setting_value(cfg: dict[str, Any], path: str) -> Any:
    keys = path.split(".")
    safety = cfg.get("safety_hooks") or {}
    if keys[:2] == ["safety_hooks", "rules"]:
        return wc.safety_rules(safety)[keys[2]]
    if path == "safety_hooks.blocked_remotes" and safety.get(wc.UPSTREAM_SWITCH):
        return wc.safety_blocked_remotes(safety)
    value = get_path(cfg, keys)
    if value is None and path in UNWRITTEN:
        return copy.deepcopy(UNWRITTEN[path])
    return value


#---------- roles.yaml ----------

def role_block(name: str, entries: list[dict[str, Any]], comment: str) -> list[str]:
    lines = [f"  {name}:{comment}"]
    for entry in entries:
        for i, key in enumerate(("engine", "model", "effort")):
            if len(entries) == 1:
                lines.append(f"    {key}: {yaml_scalar(entry.get(key, ''))}")
            else:
                lines.append(f"    {'- ' if i == 0 else '  '}{key}: {yaml_scalar(entry.get(key, ''))}")
    return lines


def set_role(text: str, name: str, entries: list[dict[str, Any]]) -> str:
    lines = text.splitlines()
    at = next((i for i, line in enumerate(lines) if line.startswith(f"  {name}:")), None)
    if at is None:
        return text.rstrip("\n") + "\n" + "\n".join(role_block(name, entries, "")) + "\n"
    head = wc._strip_inline_comment(lines[at])
    end = at + 1
    while end < len(lines) and (not lines[end].strip() or lines[end].startswith("    ")):
        end += 1
    lines[at: _trim_end(lines, at + 1, end)] = role_block(name, entries, lines[at][len(head):])
    return "\n".join(lines) + "\n"


def default_roles_text() -> str:
    head = "# 各崗位用哪個引擎、模型、思考強度；設定面板或 setup 產生。\nroles:\n"
    return head + "".join("\n".join(role_block(name, [DEFAULT_ROLE], "")) + "\n" for name in wc.ROLE_NAMES)


def load_engines() -> dict[str, dict[str, Any]]:
    """engines/*.yaml: `models` maps short model names to their efforts; `model_name` builds the full name;
 `hooks` says whether the engine has full pre-execution / stop hook protection."""
    engines = {}
    for path in sorted(wc.ENGINES_DIR.glob("*.yaml")):
        data = wc.parse_yaml_text(path.read_text(encoding="utf-8"))
        engines[path.stem] = {
            "models": data.get("models") or {},
            "model_name": data.get("model_name"),
            "model_names": data.get("model_names") or {},
            "hooks": data.get("hooks") is True,
        }
    return engines


HOOK_WARNINGS = {
    "_default": (
        "注意：這個引擎缺少完整事前 hook 防護（危險指令與受保護路徑無法在執行前攔截、每回合結束不自動擋紅燈、結果驗收無法在讀檔前攔截讀程式碼）；交件與合併時會由程式補救檢查，仍可選取與存檔。",
        "Warning: this engine lacks full pre-hook protection (dangerous commands and protected paths cannot be blocked before execution, end-of-turn checks do not auto-block red tests, and result acceptance cannot block reading code before file reads). Delivery/merge checks compensate where possible; you can still select and save it.",
    ),
    "blackbox_tester": (
        "注意：這個引擎缺少事前 hook 防護（結果驗收無法在讀檔前攔截讀程式碼，危險指令與受保護路徑也無法在執行前攔截）；建立隔離工作區時會先移除 review.blackbox.hidden_files，仍可選取與存檔。",
        "Warning: this engine lacks pre-hook protection (result acceptance cannot block reading code before file reads, and dangerous commands/protected paths cannot be blocked before execution). Isolated workspaces remove review.blackbox.hidden_files; you can still select and save it.",
    ),
    "implementer": (
        "注意：這個引擎缺少事前 hook 防護（危險指令與受保護路徑無法在執行前攔截、每回合結束不自動擋紅燈）；交件時由 check_spec --stage post 補查受保護路徑與完整測試全綠，仍可選取與存檔。",
        "Warning: this engine lacks pre-hook protection (dangerous commands and protected paths cannot be blocked before execution, and end-of-turn checks do not auto-block red tests). check_spec --stage post compensates on delivery; you can still select and save it.",
    ),
}


def hook_warnings_for(lang: str) -> dict[str, str]:
    return {key: pick(list(pair), lang) for key, pair in HOOK_WARNINGS.items()}


def short_entry(entry: dict[str, Any], engines: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """An old full model name (e.g. gemini-4-carbon-high) split back into short name + effort by its pattern."""
    info = engines.get(entry.get("engine")) or {}
    model = str(entry.get("model", ""))
    if model in info.get("models", {}):
        return entry
    for short in info.get("models", {}):
        if not (template := wc.model_template(info, short)):
            continue
        pattern = re.escape(template.replace("{model}", short)).replace(re.escape("{effort}"), "(?P<effort>[a-z]+)")
        if match := re.fullmatch(pattern, model):
            return {**entry, "model": short, "effort": match.groupdict().get("effort") or entry.get("effort")}
    return entry


#---------- user presets (..018) ----------

def preset_files() -> Path:
    return wc.user_presets_dir()


def builtin_names() -> set[str]:
    catalog = wc.list_presets(wc.PRESETS_DIR)
    return set(catalog["stable"]) | set(catalog["beta"])


def save_index(index: dict[str, Any]) -> None:
    folder = preset_files()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / wc.PRESET_INDEX).write_text(json.dumps(index, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def preset_help(name: str, lang: str) -> str:
    if name in TEXTS["presets"]:
        return pick(TEXTS["presets"][name], lang)
    try:
        first = wc.read_user_preset(name)[0].splitlines()[:1]
    except ValueError:  # missing or broken: preset_problem tells the user
        return ""
    if first and "(" in first[0] and first[0].rstrip().endswith(")"):
        return first[0][first[0].index("(") + 1: first[0].rindex(")")]
    return ""


def check_new_name(name: Any) -> str:
    if not isinstance(name, str) or not PRESET_NAME_RE.fullmatch(name):
        raise PanelError("名稱只能用英文字母、數字、- 和 _，最多 40 個字，不能有路徑字元")
    catalog = wc.list_presets()
    taken = builtin_names() | set(catalog["user"]) | set(wc.preset_index()["renamed"])
    if name in taken:
        raise PanelError(f"已經有叫 {name} 的 preset（或舊名字轉到別處），換一個名字")
    return name


def preset_header(name: str, help_text: str) -> str:
    clean = re.sub(r"[\r\n()]", " ", help_text or "").strip()
    return f"# yunstack preset: {name} ({clean})\n" if clean else f"# yunstack preset: {name}\n"


def create_preset(name: Any, base: Any, help_text: str = "") -> None:
    name = check_new_name(name)
    if base not in all_preset_names():
        raise PanelError(f"沒有 {base} 這個 preset 可以當底")
    if preset_problem(base):
        raise PanelError(preset_problem(base))
    folder = preset_files()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.yaml").write_text(preset_header(name, help_text) + f"base: {yaml_scalar(base)}\n", encoding="utf-8")


def all_preset_names() -> list[str]:
    catalog = wc.list_presets()
    return catalog["stable"] + catalog["beta"] + catalog["user"]


BASE_LINE = re.compile(r"""^base[ \t]*:[ \t]*(?:"[^"\n]*"|'[^'\n]*'|[^#\n]*?)([ \t]+#[^\n]*)?[ \t]*$""", re.M)


def _rebase(text: str, name: str, new: str) -> str:
    """`text` with its `base:` line naming `new`; the line's own comment and every other line stay. Checked by
 reading it back the way load_preset does (021), so a `base:` it cannot rewrite raises ValueError."""
    fixed = BASE_LINE.sub(lambda m: f"base: {yaml_scalar(new)}{m.group(1) or ''}", text, count=1)
    if wc.preset_base(wc.parse_yaml_text(fixed), name) != new:
        raise ValueError("認不出 base: 那一行")
    return fixed


def rename_preset(old: Any, new: Any) -> None:
    """Old name keeps working for other projects through the index."""
    new = check_new_name(new)
    folder = preset_files()
    index = wc.preset_index()
    fixes: dict[str, str] = {}
    texts, problems = {}, []
    for path in sorted(folder.glob("*.yaml")):  # 審查第 4 輪: check every file before touching any
        try:
            texts[path.stem], data = wc.read_user_preset(path.stem)
        except ValueError as exc:
            problems.append(str(exc))
            continue
        # resolved like load_base does: a base still naming an earlier name of `old` follows too
        if path.stem not in (old, new) and wc.resolve_preset(wc.preset_base(data, path.stem)) == old:
            try:
                fixes[path.stem] = _rebase(texts[path.stem], path.stem, new)
            except ValueError as exc:
                problems.append(f"{path} 的 base: 改不了（{exc}），手動改成 base: {new}")
    if problems:
        raise PanelError("改名會動到共用資料夾每個 preset 檔，先處理讀不了的：" + "；".join(problems))
    if old in builtin_names():
        override = folder / f"{old}.yaml"
        body = ""
        if old in texts:
            data_lines = [line for line in texts[old].splitlines()
                          if not line.startswith("#") and not re.match(r"base\s*:", line)]
            body = "\n".join(data_lines).strip("\n")
            override.unlink()
        folder.mkdir(parents=True, exist_ok=True)
        text = preset_header(new, preset_help(old, "zh")) + f"base: {old}\n" + (body + "\n" if body else "")
        (folder / f"{new}.yaml").write_text(text, encoding="utf-8")
        index["hidden"] = sorted(set(index["hidden"]) | {old})
    elif old in texts:
        text = re.sub(r"^# yunstack preset: \S+", f"# yunstack preset: {new}", texts[old], count=1)
        (folder / f"{new}.yaml").write_text(text, encoding="utf-8")
        (folder / f"{old}.yaml").unlink()
    else:
        raise PanelError(f"沒有 {old} 這個 preset")
    for stem, fixed in fixes.items():  # presets built on the old name follow it; the renamed copy keeps its own base
        (folder / f"{stem}.yaml").write_text(fixed, encoding="utf-8")
    renamed = {key: (new if value == old else value) for key, value in index["renamed"].items()}
    renamed[old] = new
    index["renamed"] = renamed
    save_index(index)


def delete_preset(name: Any) -> None:
    """Built-ins are only hidden; the user's own file is deleted, and projects naming it get an error saying
 which preset to pick again (審查第 1 輪使用者定)."""
    folder = preset_files()
    index = wc.preset_index()
    if name in builtin_names():
        index["hidden"] = sorted(set(index["hidden"]) | {name})
        save_index(index)
        return
    path = folder / f"{name}.yaml"
    if not path.is_file():
        raise PanelError(f"沒有 {name} 這個 preset")
    path.unlink()


def preset_problem(name: str) -> str:
    """Why the user's file for this preset cannot be read, or "" (審查第 3 輪: one bad file must not close the panel)."""
    if not (preset_files() / f"{name}.yaml").is_file():
        return ""
    try:
        wc.read_user_preset(name)
    except ValueError as exc:
        return str(exc)
    return ""


def preset_users(name: str, project_preset: str) -> list[str]:
    """Who still uses one of the user's own presets: this project, through its preset or any base up that chain, and
 other presets built on it, old names followed (審查第 2 輪使用者定). Built-ins are only hidden: nobody blocks."""
    if name in builtin_names():
        return []
    folder = preset_files()

    def base_of(preset: str) -> str:
        if preset_problem(preset):  # an unreadable file builds on nothing; preset_problem tells the user which file
            return preset
        return wc.preset_base(wc.read_user_preset(preset)[1], preset)

    users = []
    chain, current = [], wc.resolve_preset(project_preset)
    while current not in chain and (folder / f"{current}.yaml").is_file():
        chain.append(current)
        current = wc.resolve_preset(base_of(current))
    if name in chain:
        depth = chain.index(name)
        how = "" if depth == 0 else f"，{' → '.join(chain[:depth + 1])} 一路以它為底"
        users.append(f"這個專案（.yunstack/workflow.yaml 寫 preset: {project_preset}{how}）")
    for other in sorted(folder.glob("*.yaml")):
        if other.stem != name and wc.resolve_preset(base_of(other.stem)) == name:
            users.append(f"preset {other.stem}（base: {base_of(other.stem)}）")
    return users


def unhide_preset(name: Any) -> None:
    index = wc.preset_index()
    if name not in index["hidden"]:
        raise PanelError(f"{name} 沒有被隱藏")
    index["hidden"] = [n for n in index["hidden"] if n != name]
    renamed = index["renamed"]
    if name in renamed:  # a renamed built-in shows again under its own name
        del renamed[name]
    save_index(index)


def reset_preset(name: Any) -> None:
    """Back to factory: drop the user's override of a built-in."""
    path = preset_files() / f"{name}.yaml"
    if name not in builtin_names() or not path.is_file():
        raise PanelError(f"{name} 沒有覆寫檔，已經是原廠設定")
    path.unlink()


#---------- where settings are written: the project, or a preset being edited ----------

class Target:
    """The project's workflow.yaml (+ roles.yaml), or one preset file in the user's presets folder."""

    def __init__(self, project: "Project", preset: str | None = None):
        self.project = project
        self.preset = preset
        if preset is None:
            self.path = project.cfg_path
        else:
            if preset not in all_preset_names():
                raise PanelError(f"沒有 {preset} 這個 preset")
            self.path = preset_files() / f"{preset}.yaml"

    def text(self) -> str:
        if self.preset is None and self.project.setup_text is not None:
            return self.project.setup_text
        if self.preset is not None and self.path.is_file():
            return wc.read_user_preset(self.preset)[0]
        if self.path.is_file():
            return self.path.read_text(encoding="utf-8")
        if self.preset is not None:  # a built-in nobody changed yet: an override starts empty
            return preset_header(self.preset, "") + f"base: {self.preset}\n"
        return ""

    def raw(self, text: str | None = None) -> dict[str, Any]:
        data = wc.parse_yaml_text(self.text() if text is None else text)
        if self.preset is not None:
            data.pop("base", None)
        return data

    def base(self, text: str | None = None) -> dict[str, Any]:
        """What the values fall back to: the project's preset, or the preset's own base."""
        if self.preset is None:
            name = wc.resolve_preset(wc.written_preset(self.raw(text)))
            return wc.load_preset(name)
        base = wc.preset_base(wc.parse_yaml_text(self.text() if text is None else text), self.preset)
        return wc.load_base(self.preset, base)

    def merged(self, text: str | None = None) -> dict[str, Any]:
        raw = self.raw(text)
        if self.preset is None:
            return wc.merge_config(raw)
        merged = wc.deep_merge(self.base(text), raw)
        merged["preset"] = self.preset
        wc.convert_old_keys(merged, raw)  # the preset file may still use an old key
        return merged


class Project:
    def __init__(self, root: Path | str, setup: bool = False):
        self.root = Path(root).resolve()
        self.yun = self.root / ".yunstack"
        self.cfg_path = self.yun / "workflow.yaml"
        self.roles_path = self.yun / "roles.yaml"
        self.lock = threading.Lock()
        self.setup = setup  # Done writes and closes the panel; bootstrap may have written workflow.yaml already
        self.fresh = not self.cfg_path.is_file()
        self.opened_version = self.version()
        self.setup_text: str | None = None
        if setup:
            self.setup_text = "preset: personal-app\n" if self.fresh else self.cfg_path.read_text(encoding="utf-8")
        if not setup and self.fresh:
            raise PanelError(f"{self.cfg_path} 不存在：這個資料夾還沒有 yunstack 設定，先跑 setup（--setup）")
        self.recommendations = load_recommendations(self.root / RECOMMEND_REL)
        self.setup_roles: str | None = None

    def roles_text(self) -> str:
        if self.setup_roles is not None:
            return self.setup_roles
        if self.roles_path.is_file():
            return self.roles_path.read_text(encoding="utf-8")
        return default_roles_text()

    def version(self) -> str:
        """Changes whenever someone else writes a settings file while the panel is open."""
        digest = hashlib.sha256()
        for path in (self.cfg_path, self.roles_path):
            digest.update(path.read_bytes() if path.is_file() else b"-")
            digest.update(b"\0")
        return digest.hexdigest()[:16]

    #----- state for the page -----
    def preset_name(self) -> str:
        return wc.written_preset(wc.parse_yaml_text(Target(self).text())).removeprefix("beta/")

    def state(self, lang: str, target: Target) -> dict[str, Any]:
        text = target.text()
        raw = target.raw(text)
        merged = target.merged(text)
        base = target.base(text)
        roles_data = wc.parse_yaml_text(self.roles_text())
        engines = load_engines()
        if target.preset is None and "language" in (raw.get("ui") or {}):
            lang = lang_of(raw["ui"]["language"])
        pages = []
        for page in TEXTS["pages"]:
            if page["id"] == "roles" and target.preset is not None:
                continue  # presets hold no roles
            rows = []
            source = page["items"]
            if page["id"] == "roles":
                source = [{"path": f"roles.{name}", "kind": "role"} for name in wc.ROLE_NAMES]
            if page["id"] == "safety":
                source = [{"path": f"safety_hooks.rules.{name}", "kind": "rule"} for group in TEXTS["rule_groups"]
                          for name in group["rules"]] + source
            for spec in source:
                rows.append(self._row(spec, lang, raw, merged, base, roles_data, engines))
            pages.append({"id": page["id"], "title": page["title"][lang], "items": rows})
        catalog = wc.list_presets()
        index = wc.preset_index()
        presets = []
        project_preset = self.preset_name()
        for name in catalog["stable"] + catalog["beta"] + catalog["user"]:
            builtin = name not in catalog["user"]
            presets.append({"value": name, "help": preset_help(name, lang), "builtin": builtin,
                            "hidden": name in catalog["hidden"], "in_use": preset_users(name, project_preset),
                            "broken": preset_problem(name),
                            "overridden": builtin and (preset_files() / f"{name}.yaml").is_file()})
        return {
            "lang": lang, "name": self.root.name, "project": str(self.root), "setup": self.setup, "fresh": self.fresh,
            "target": {"preset": target.preset, "base": None if target.preset is None else
                       wc.preset_base(wc.parse_yaml_text(text), target.preset)},
            "preset": merged.get("preset"), "version": self.version(),
            "presets": presets, "renamed": index["renamed"],
            "modes": [{"value": m, "help": pick(TEXTS["modes"][m], lang)} for m in wc.SAFETY_MODES],
            "rule_groups": [{"title": g[lang], "rules": g["rules"]} for g in TEXTS["rule_groups"]],
            "sections": pages,
            "recommendations": self.recommendations if target.preset is None else {},
            "modules_copied": sorted(p.stem for p in (self.yun / "modules").glob("*.md")) if self.yun.is_dir() else [],
            "roles": {
                "engines": [{"value": name, "hooks": info["hooks"],
                             "models": [{"value": m, "efforts": list(e)} for m, e in info["models"].items()],
                             "efforts": [{"value": e} for e in dict.fromkeys(x for es in info["models"].values() for x in es)]}
                            for name, info in engines.items()],
                "hook_warnings": hook_warnings_for(lang),
                "levels": (merged.get("review") or {}).get("levels") or {},
                "level_presets": (base.get("review") or {}).get("levels") or {},
                "level_help": {name: depth_help(name, lang) for name in level_names(merged)},
                "depth": (merged.get("review") or {}).get("depth"),
                "reviewers": list(wc.REVIEWER_ROLES),
            },
        }

    def _row(self, spec, lang, raw, merged, base, roles_data, engines) -> dict[str, Any]:
        path, kind = spec["path"], spec["kind"]
        keys = path.split(".")
        if kind == "role":
            name = keys[1]
            roles = roles_data.get("roles") or {}
            role = roles.get(name) or roles.get(DEFAULT_FROM.get(name, "")) or DEFAULT_ROLE
            return {"path": path, "label": name, "kind": kind, "help": pick(TEXTS["roles"][name], lang), "options": [],
                    "current": [short_entry(e, engines) for e in wc.role_choices(role)], "preset": None,
                    "modified": False, "default_from": None if name in roles else DEFAULT_FROM.get(name, "default")}
        if kind == "rule":
            name = keys[2]
            help_zh, help_en, act_zh, act_en = TEXTS["rules"][name]
            act = act_zh if lang == "zh" else act_en
            options = [{"value": a, "help": pick(TEXTS["actions"][a], lang).format(act=act)} for a in wc.SAFETY_ACTIONS]
            return {"path": path, "label": name, "kind": kind, "help": help_zh if lang == "zh" else help_en,
                    "options": options, "current": setting_value(merged, path), "preset": setting_value(base, path),
                    "modified": project_has(raw, path), "advanced": False}
        options = [{"value": o["value"], "help": o[lang]} for o in spec.get("options", [])]
        if path == "review.depth":
            options = [{"value": n, "help": depth_help(n, lang)} for n in level_names(merged)] + \
                      [{"value": wc.BY_RISK, "help": depth_help(wc.BY_RISK, lang)}]
        row = {"path": path, "label": spec["label"][lang], "kind": kind, "help": spec["help"][lang], "options": options,
               "current": setting_value(merged, path), "preset": setting_value(base, path),
               "modified": project_has(raw, path), "advanced": bool(spec.get("advanced")),
               "search": " ".join([path, spec["label"]["zh"], spec["label"]["en"], spec["help"]["zh"], spec["help"]["en"]])}
        if kind == "checks":
            row["checks"] = list((merged.get("verification") or {}).get("checks") or [])
        if kind == "role_list":
            row["checks"] = list(wc.ROLE_NAMES)
        if kind == "records":
            row["fields"] = [{"key": f["key"], "label": f[lang], "number": bool(f.get("number"))} for f in spec["fields"]]
        if kind == "bool" and path.startswith("modules."):
            row["module"] = keys[1]
        platform = (merged.get("runtime") or {}).get("platform")
        note = NO_EFFECT.get((platform, path)) if isinstance(platform, str) else None
        row["no_effect"] = note[lang] if note else None
        return row

    #----- saving -----
    def save(self, changes: dict[str, Any], version: str | None, confirm_loosen: bool = False,
             target: Target | None = None, adopt: list[str] | None = None) -> tuple[int, dict[str, Any]]:
        """Write the changed settings; returns (HTTP status, body). Nothing is written unless every check passes."""
        start = time.perf_counter()
        target = target or Target(self)
        with self.lock:
            if version is not None and version != self.version() and target.preset is None:
                return 409, {"conflict": True}
            text, roles_text = target.text(), self.roles_text()
            old_cfg = target.merged(text)
            roles_changed = []
            for path, value in changes.items():
                kind = kind_of(path)
                if kind is None:
                    return 400, {"errors": {path: "不認得這個設定"}}
                keys = path.split(".")
                if kind == "role":
                    if target.preset is not None:
                        return 400, {"errors": {path: "preset 不存崗位模型"}}
                    if not isinstance(value, list) or not value or not all(isinstance(e, dict) for e in value):
                        return 400, {"errors": {path: "崗位設定要是 engine／model／effort 的清單"}}
                    roles_text = set_role(roles_text, keys[1], value)
                    roles_changed.append(path)
                elif isinstance(value, dict) and value.get("$reset"):
                    text = delete_setting(text, path)  # back to the preset value, old switch included
                elif kind == "rule" and not (value and wc._valid_action(value)):
                    return 400, {"errors": {path: "要是 block、ask、off 其中一個，或 {default: …, sleep: …, limit: …}"}}
                else:  # an old switch would override (or contradict) the new value, so it goes
                    text = set_yaml_value(delete_setting(text, path, keep_own=True), keys, normalize(value, kind, path), kind)
            for path in adopt or []:  # take the new preset's value for a setting the project had changed
                if kind_of(path) in (None, "role"):
                    return 400, {"errors": {path: "不認得這個設定"}}
                text = delete_setting(text, path)
            if target.preset is None:
                roles_now = wc.parse_yaml_text(roles_text).get("roles") or {}
                for name in wc.ROLE_NAMES:  # an old roles.yaml missing a role gets it written
                    if name not in roles_now:
                        source = roles_now.get(DEFAULT_FROM.get(name, ""))
                        roles_text = set_role(roles_text, name, wc.role_choices(source) if source else [DEFAULT_ROLE])
            try:
                new_cfg = target.merged(text)
                errors = wc.validate_config(new_cfg)
                if target.preset is None:
                    errors += wc.validate_roles(wc.parse_yaml_text(roles_text))
            except (ValueError, FileNotFoundError) as exc:
                errors = [str(exc)]
            if errors:
                return 400, {"errors": field_errors(errors, [*changes, *(adopt or [])])}
            loosened = loosened_rules(old_cfg, new_cfg)
            if loosened and not confirm_loosen and not self.fresh:  # a new project has no old setting to loosen
                return 409, {"loosen": loosened}
            if self.setup and target.preset is None:
                self.setup_text = text
                self.setup_roles = roles_text
                return 200, {"seconds": time.perf_counter() - start, "restart": []}
            if target.preset is None:
                self.backup()
                if text != self.cfg_path.read_text(encoding="utf-8"):
                    atomic_write(self.cfg_path, text)
                if not self.roles_path.is_file() or roles_text != self.roles_path.read_text(encoding="utf-8"):
                    atomic_write(self.roles_path, roles_text)
            else:
                target.path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write(target.path, text)
        return 200, {"seconds": time.perf_counter() - start,
                     "restart": restart_notes([*changes, *(adopt or [])]) if target.preset is None else []}

    def backup(self) -> None:
        """Copy the current settings into .yunstack/state/panel-backups/<time>/, keep the newest 10."""
        folder = self.root / BACKUP_REL
        folder.mkdir(parents=True, exist_ok=True)
        (folder / ".gitignore").write_text("*\n", encoding="utf-8")  # backups never enter git, whatever the project ignores
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        target = folder / stamp
        target.mkdir()
        for path in (self.cfg_path, self.roles_path):
            if path.is_file():
                shutil.copy2(path, target / path.name)
        for old in sorted(p for p in folder.iterdir() if p.is_dir())[:-KEEP_BACKUPS]:
            shutil.rmtree(old, ignore_errors=True)

    def preset_preview(self, new_preset: str) -> dict[str, Any]:
        """settings whose value changes, old -> new; values the project changed are kept."""
        text = Target(self).text()
        raw = wc.parse_yaml_text(text)
        old = Target(self).merged(text)
        new_text = set_yaml_value(text, ["preset"], new_preset, "choice")
        new = Target(self).merged(new_text)
        old_preset, new_preset_cfg = wc.load_preset(old["preset"]), wc.load_preset(new_preset)
        paths = [i["path"] for i in all_items()] + [f"safety_hooks.rules.{n}" for n in wc.SAFETY_RULE_DEFAULTS]
        labels = {i["path"]: i["label"] for i in all_items()}
        rows = []
        for path in paths:
            kept = project_has(raw, path)
            if setting_value(old_preset, path) == setting_value(new_preset_cfg, path) and not kept:
                continue  # project values are listed even when both presets agree, so the user sees what is kept
            label = labels.get(path, {"zh": path.split(".")[-1], "en": path.split(".")[-1]})
            rows.append({"path": path, "label": label, "old": setting_value(old, path), "new": setting_value(new, path),
                         "new_preset": setting_value(new_preset_cfg, path), "kept": kept})
        return {"from": old["preset"], "to": new_preset, "rows": rows}

    def finish_setup(self) -> list[str]:
        """Write what the panel collected during setup; returns 'path: value' lines to tell the user."""
        with self.lock:
            if not self.setup or self.setup_text is None:
                raise PanelError("面板不是用 --setup 開的，或已經按過「完成」")
            if self.version() != self.opened_version:
                raise PanelError("workflow.yaml 或 roles.yaml 在面板開著時被別人改過，沒有寫入；關掉面板重開一次")
            text = self.setup_text
            roles_text = self.setup_roles or self.roles_text()
            errors = wc.validate_config(Target(self).merged(text)) + wc.validate_roles(wc.parse_yaml_text(roles_text))
            if errors:
                raise PanelError("；".join(errors))
            self.yun.mkdir(parents=True, exist_ok=True)
            if not self.fresh:
                self.backup()
            atomic_write(self.cfg_path, text)
            if not self.roles_path.is_file() or roles_text != self.roles_path.read_text(encoding="utf-8"):
                atomic_write(self.roles_path, roles_text)
            self.setup = False
            self.setup_text = None
        filled = [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]
        return filled


def normalize(value: Any, kind: str, path: str = "") -> Any:
    if kind == "rule" and not (isinstance(value, dict) and set(value) == set(wc.SAFETY_MODES)):
        return wc.rule_modes(value, wc.SAFETY_RULE_DEFAULTS[path.split(".")[2]])  # `block` or some modes -> every mode
    if kind in ("number", "count"):
        if value is None or (isinstance(value, str) and value.strip() == ""):
            return None
        if isinstance(value, str):
            try:
                return int(value.strip())
            except ValueError:
                try:
                    return float(value.strip())
                except ValueError:
                    return value.strip()  # validate_config reports it
        return value
    if kind in ("list", "role_list") and isinstance(value, str):
        return [line.strip() for line in value.splitlines() if line.strip()]
    if kind == "text" and isinstance(value, str) and value.strip() == "":
        return None
    return value


def atomic_write(path: Path, text: str) -> None:
    temp = path.with_name(path.name + ".panel-tmp")
    temp.write_text(text, encoding="utf-8")
    temp.replace(path)


def loosened_rules(old: dict[str, Any], new: dict[str, Any]) -> list[dict[str, str]]:
    """Safety rules that became less strict in any mode."""
    before = wc.safety_rules(old.get("safety_hooks") or {})
    after = wc.safety_rules(new.get("safety_hooks") or {})
    result = []
    for rule, modes in after.items():
        for mode, action in modes.items():
            was = before.get(rule, {}).get(mode, action)
            if STRICTNESS[action] < STRICTNESS[was]:
                result.append({"rule": rule, "mode": mode, "from": was, "to": action})
    return result


def restart_notes(paths: list[str]) -> list[str]:
    """What needs a restart before the new value counts; codes the page turns into sentences."""
    notes = []
    if any(p.startswith(RESTART_PREFIXES) and not p.startswith(NO_RESTART_PREFIX) for p in paths):
        notes.append("sessions")
    if any(p in ("safety_hooks.protected_paths", "safety_hooks.rules.protected_paths") for p in paths):
        notes.append("claude_settings")
    return notes


def field_errors(errors: list[str], paths: list[str]) -> dict[str, str]:
    """Each message goes beside the setting it starts with; the rest go to _general."""
    result: dict[str, str] = {}
    for message in errors:
        path = next((p for p in sorted(paths, key=len, reverse=True) if message.startswith(p)), None)
        if path is None:
            path = next((p for p in sorted(item_kinds(), key=len, reverse=True) if message.startswith(p + " ")
                         or message.startswith(p + "（") or message.startswith(p + "[")), "_general")
        result[path] = result[path] + "；" + message if path in result else message
    return result


def level_names(cfg: dict[str, Any]) -> list[str]:
    levels = (cfg.get("review") or {}).get("levels") or {}
    known = [n for n in ("lite", "standard", "deep") if n in levels]
    return known + sorted(n for n in levels if n not in known)


def depth_help(name: str, lang: str) -> str:
    return pick(TEXTS["depth"].get(name, TEXTS["depth"]["_custom"]), lang)


def known_path(path: str) -> bool:
    return kind_of(path) is not None and path != "preset"


def load_recommendations(path: Path) -> dict[str, dict[str, Any]]:
    """{setting path: {"value", "reason"}}; settings without a reason or not known are skipped."""
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:  # broken JSON or not UTF-8
        print(f"推薦檔讀不了，略過：{exc}", file=sys.stderr)
        return {}
    result = {}
    for key, rec in (data.items() if isinstance(data, dict) else []):
        if not known_path(key) or not isinstance(rec, dict) or "value" not in rec or not str(rec.get("reason", "")).strip():
            print(f"推薦檔略過 {key}：不認得這個設定，或少了 value／reason", file=sys.stderr)
            continue
        result[key] = {"value": rec["value"], "reason": str(rec["reason"]).strip()}
    return result


#---------- HTTP ----------

def html_safe_json(body: Any) -> str:
    """JSON whose text holds no < > &: the same values once parsed, and nothing a browser could read as HTML when an
 answer echoes the request (a preset name in an error; SonarCloud S5131)."""
    return json.dumps(body, ensure_ascii=False).replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")


EXPECTED_ERRORS = (PanelError, ValueError, OSError)  # UnicodeDecodeError is a ValueError, FileNotFoundError an OSError


def make_handler(project: Project, token: str, on_ready, on_finish):
    page = (PANEL_DIR / "index.html").read_bytes()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, code: int, body: Any) -> None:
            # html.escape has nothing left to change; it tells the scanner (S5131) the text is HTML-safe
            self._write(code, html.escape(html_safe_json(body), quote=False).encode("utf-8"), "application/json; charset=utf-8")

        def _write(self, code: int, data: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(data)

        def _allowed(self, query: dict[str, list[str]]) -> bool:
            """Host blocks DNS rebinding; the pass code blocks other local programs and web pages."""
            if self.headers.get("Host") != f"127.0.0.1:{self.server.server_address[1]}":
                return False
            given = self.headers.get("X-Panel-Token") or (query.get("t") or [""])[0]
            return hmac.compare_digest(given.encode(), token.encode())

        def _lang(self) -> str:
            return lang_of(self.headers.get("Accept-Language"))

        def do_GET(self):
            url = urllib.parse.urlsplit(self.path)
            query = urllib.parse.parse_qs(url.query)
            if not self._allowed(query):
                return self._send(403, {"error": "pass code"})
            if url.path in ("/", "/index.html"):
                return self._write(200, page, "text/html; charset=utf-8")
            if url.path == "/api/state":
                try:
                    target = Target(project, (query.get("preset") or [None])[0])
                    return self._send(200, project.state(self._lang(), target))
                except EXPECTED_ERRORS as exc:
                    return self._send(400, {"error": str(exc)})
            self._send(404, {"error": "not found"})

        def do_POST(self):
            url = urllib.parse.urlsplit(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                return self._send(413, {"error": "too large"})
            raw = self.rfile.read(length)  # read before any refusal: Windows resets a socket closed with unread data
            if not self._allowed(urllib.parse.parse_qs(url.query)):
                return self._send(403, {"error": "pass code"})
            try:
                body = json.loads(raw or b"{}")
            except ValueError:  # broken JSON or not UTF-8
                return self._send(400, {"error": "JSON"})
            if not isinstance(body, dict):
                return self._send(400, {"error": "JSON"})
            try:
                return self._route(url.path, body)
            except EXPECTED_ERRORS as exc:  # 審查第 4 輪: answer with the reason, never drop the connection
                return self._send(400, {"error": str(exc)})

        def _route(self, path: str, body: dict[str, Any]) -> None:
            if path == "/api/ready":
                on_ready()
                return self._send(200, {})
            if path == "/api/save":
                changes = body.get("changes") or {}
                if not isinstance(changes, dict):
                    return self._send(400, {"error": "changes"})
                target = Target(project, body.get("preset_target"))
                status, result = project.save(changes, body.get("version"), bool(body.get("confirm_loosen")), target)
                return self._send(status, result)
            if path == "/api/preset-preview":
                name = body.get("preset")
                if name not in all_preset_names():
                    return self._send(400, {"error": f"沒有 {name} 這個 preset"})
                if preset_problem(name):  # 審查第 4 輪: a broken file cannot be picked
                    return self._send(400, {"error": preset_problem(name)})
                return self._send(200, project.preset_preview(name))
            if path == "/api/preset-apply":
                name = body.get("preset")
                if name not in all_preset_names():
                    return self._send(400, {"error": f"沒有 {name} 這個 preset"})
                if preset_problem(name):  # 審查第 4 輪: a broken file cannot be picked
                    return self._send(400, {"error": preset_problem(name)})
                adopt = [p for p in body.get("adopt") or [] if isinstance(p, str)]
                status, result = project.save({"preset": name}, body.get("version"), bool(body.get("confirm_loosen")),
                                              adopt=adopt)
                return self._send(status, result)
            if path == "/api/preset-new":
                create_preset(body.get("name"), body.get("base"), str(body.get("help") or ""))
                return self._send(200, {})
            if path == "/api/preset-rename":
                rename_preset(body.get("old"), body.get("new"))
                old_name = body.get("old")
                written = wc.parse_yaml_text(Target(project).text()).get("preset")
                if not project.setup and str(written).removeprefix("beta/") == old_name:
                    project.save({"preset": body.get("new")}, None, True)  # this project follows the new name
                return self._send(200, {})
            if path == "/api/preset-delete":
                name = body.get("name")
                users = preset_users(str(name), project.preset_name())
                if users:  # the page already says so and offers no delete button; this guards the API too
                    raise PanelError(f"{name} 還在被用，不能刪：" + "；".join(users) + "。先換掉這些再刪")
                delete_preset(name)
                return self._send(200, {})
            if path == "/api/preset-unhide":
                unhide_preset(body.get("name"))
                return self._send(200, {})
            if path == "/api/preset-reset":
                reset_preset(body.get("name"))
                return self._send(200, {})
            if path == "/api/module-copy":
                try:
                    copied = wc.customize_module(project.root, str(body.get("name")))
                except ValueError as exc:
                    raise PanelError(str(exc)) from exc
                return self._send(200, {"path": copied.relative_to(project.root).as_posix()})
            if path == "/api/finish":
                filled = project.finish_setup()
                self._send(200, {"filled": filled})
                on_finish(filled)
                return None
            return self._send(404, {"error": "not found"})

    return Handler


def start_server(project: Project, on_ready=lambda: None, on_finish=lambda filled: None):
    """Serve on a free port of 127.0.0.1; returns (server, URL with the pass code)."""
    token = secrets.token_urlsafe(24)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(project, token, on_ready, on_finish))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/?t={token}"


def parse_set_arg(expr: str) -> tuple[str, Any]:
    """Parse a CLI `--set KEY=VALUE` expression into `(path, value)`."""
    if "=" not in expr:
        raise PanelError(f"--set 格式須為 KEY=VALUE，收到：{expr!r}")
    key, raw = expr.split("=", 1)
    key = key.strip()
    if not key:
        raise PanelError(f"--set 缺少設定路徑：{expr!r}")
    raw_stripped = raw.strip()
    if raw_stripped.startswith(("[", "{")):
        try:
            return key, json.loads(raw_stripped)
        except json.JSONDecodeError:
            pass
    return key, wc._parse_scalar(raw_stripped)


def _resolve_roles_template_text(roles_template: str, runner=None) -> str:
    if roles_template == "auto":
        chosen = wc.select_roles_template(wc.detect_available_engines(runner=runner))
    elif roles_template in wc.ROLES_TEMPLATE_NAMES:
        chosen = roles_template
    else:
        raise PanelError(f"未知的崗位範本 {roles_template!r}（可選：auto, {', '.join(wc.ROLES_TEMPLATE_NAMES)}）")
    return wc.load_roles_template(chosen)


def apply_settings(
    root: Path | str,
    *,
    setup: bool = False,
    preset: str | None = None,
    changes: dict[str, Any] | None = None,
    confirm_loosen: bool = False,
    roles_template: str | None = None,
    runner=None,
) -> list[str]:
    """Apply settings non-interactively without starting an HTTP server or opening a browser."""
    # --setup --apply on a project that has settings is a plain apply
    project = Project(root, setup=setup and not (Path(root) / ".yunstack" / "workflow.yaml").is_file())
    combined: dict[str, Any] = {}
    if preset is not None:
        combined["preset"] = preset
    if changes:
        combined.update(changes)

    if project.setup and "git.main_branch" not in combined:
        detected = detect_default_branch(project.root)
        if detected:
            target_preset = wc.written_preset(combined)
            try:
                preset_main = (wc.load_preset(wc.resolve_preset(target_preset)).get("git") or {}).get("main_branch")
            except (FileNotFoundError, ValueError):
                preset_main = None
            if preset_main and detected != preset_main:
                combined["git.main_branch"] = detected

    has_role_changes = any(k.startswith("roles.") for k in combined)
    if roles_template is not None:
        project.setup_roles = _resolve_roles_template_text(roles_template, runner=runner)
    elif project.setup and not project.roles_path.is_file() and not has_role_changes:
        project.setup_roles = _resolve_roles_template_text("auto", runner=runner)

    status, body = project.save(combined, version=None, confirm_loosen=confirm_loosen)
    if status == 409 and body.get("loosen"):
        details = "；".join(
            f"{item['rule']}.{item['mode']}（{item['from']} → {item['to']}）" for item in body["loosen"]
        )
        raise PanelError(f"安全規則變寬鬆，沒寫入（要確認請加 --confirm-loosen）：{details}")
    if status != 200:
        errors = body.get("errors")
        if isinstance(errors, dict):
            detail = "；".join(f"{k}: {v}" for k, v in errors.items())
        else:
            detail = str(body.get("error") or body)
        raise PanelError(detail)

    if project.setup:
        return project.finish_setup()
    text = project.cfg_path.read_text(encoding="utf-8")
    return [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


def _load_json_changes(source: str) -> dict[str, Any]:
    try:
        raw = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise PanelError(f"無法讀取 --from-json {source}：{exc}") from exc
    if not isinstance(data, dict):
        raise PanelError("--from-json 內容必須是 JSON 物件（{\"設定路徑\": 值}）")
    return data


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except AttributeError:
            pass
    parser = argparse.ArgumentParser(description="yunstack 設定面板")
    parser.add_argument("--project", default=".", help="目標專案資料夾（預設目前資料夾）")
    parser.add_argument("--setup", action="store_true", help="setup：在面板選值（已有的設定與推薦值會先填好），按「完成」才寫檔並關閉")
    parser.add_argument("--no-browser", action="store_true", help="不自動打開瀏覽器，只印網址")
    parser.add_argument("--apply", action="store_true", help="無瀏覽器／無人值守模式：直接套用選值並寫入設定檔，不開瀏覽器")
    parser.add_argument("--preset", default=None, help="搭配 --apply 指定 preset")
    parser.add_argument("--set", dest="sets", action="append", default=[], metavar="KEY=VALUE",
                        help="搭配 --apply 設定單一項目，可重複（例：--set runtime.platform=none）")
    parser.add_argument("--from-json", default=None, metavar="FILE",
                        help="搭配 --apply 從 JSON 檔（或 - 讀標準輸入）批次套用設定")
    parser.add_argument("--roles-template", default=None, choices=("auto", *wc.ROLES_TEMPLATE_NAMES),
                        help="搭配 --apply 套用內建崗位範本")
    parser.add_argument("--confirm-loosen", action="store_true", help="搭配 --apply 確認放寬既有安全規則")
    args = parser.parse_args(argv)

    apply_only_used = any([args.preset is not None, args.sets, args.from_json is not None,
                           args.roles_template is not None, args.confirm_loosen])
    if apply_only_used and not args.apply:
        print("[FAIL] --preset / --set / --from-json / --roles-template / --confirm-loosen 須搭配 --apply 使用",
              file=sys.stderr)
        return 1

    project_dir = Path(args.project)
    if args.apply:
        try:
            changes: dict[str, Any] = _load_json_changes(args.from_json) if args.from_json else {}
            for expr in args.sets:
                key, value = parse_set_arg(expr)
                changes[key] = value
            filled = apply_settings(
                project_dir,
                setup=args.setup,
                preset=args.preset,
                changes=changes,
                confirm_loosen=args.confirm_loosen,
                roles_template=args.roles_template,
            )
        except (PanelError, ValueError, OSError) as exc:
            print(f"[FAIL] {exc}", file=sys.stderr)
            return 1
        print("setup 已填入：" if args.setup else "已套用設定：")
        for line in filled:
            print("  " + line)
        return 0

    try:
        project = Project(project_dir, setup=args.setup)
    except EXPECTED_ERRORS as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 1
    done = threading.Event()
    result: dict[str, Any] = {}

    def on_ready():
        if "opened" not in result:
            result["opened"] = time.perf_counter() - T0
            print(f"打開秒數：{result['opened']:.3f}", flush=True)

    def on_finish(filled):
        result["filled"] = filled
        done.set()

    server, url = start_server(project, on_ready, on_finish)
    print(f"專案：{project.root.name}\n網址：{url}\n按 Ctrl+C 結束", flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        while not done.wait(0.5):
            pass
    except KeyboardInterrupt:
        print("已結束，沒按「完成」的選值沒有寫入。" if project.setup else "已結束。", flush=True)
        return 0 if not project.setup else 1
    finally:
        server.shutdown()
        server.server_close()
    print("setup 已填入：")
    for line in result.get("filled", []):
        print("  " + line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
