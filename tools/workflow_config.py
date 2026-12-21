"""Load, merge, and validate `.yunstack/workflow.yaml` and built-in Stable/Beta presets.

Zero external dependencies (Python 3.10+ standard library only).
Supports JSON and the clean YAML subset used by yunstack presets/configs:
nested mappings, indented lists (`- item`), booleans, ints/floats, quoted strings, and `#` comments.

Usage:
 python tools/workflow_config.py --list
 python tools/workflow_config.py --preset personal-app
 python tools/workflow_config.py --show [project_dir]
 python tools/workflow_config.py --validate <workflow.yaml>
 python tools/workflow_config.py --modules [project_dir] # 依開關列出要讀的零件（專案版優先）
 python tools/workflow_config.py --customize <零件名> [project_dir] # 複製預設版到.yunstack/modules/ 自己改
 python tools/workflow_config.py --check-complete [project_dir] # 設定完整檢查
 python tools/workflow_config.py --roles [project_dir] # 印出崗位 → 引擎／模型的文字架構圖
 python tools/workflow_config.py --roles-templates # 列出內建崗位範本
 python tools/workflow_config.py --init-roles [project_dir] [--roles-template auto|dual-claude-agy|single-claude|single-antigravity]
 python tools/workflow_config.py --detect-sandbox [project_dir] # 依特徵檔猜沙盒類型
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.cli_args import parse_or_exit

REPO_ROOT = Path(__file__).resolve().parent.parent
PRESETS_DIR = REPO_ROOT / "presets"
ENGINES_DIR = REPO_ROOT / "engines"
SANDBOXES_DIR = REPO_ROOT / "templates" / "sandboxes"
ROLES_TEMPLATES_DIR = REPO_ROOT / "templates" / "roles"
ROLES_TEMPLATE_NAMES = ("dual-claude-agy", "single-claude", "single-antigravity")
ANALYZERS_DIR = REPO_ROOT / "analyzers"
MODULES_DIR = REPO_ROOT / "modules"
PROJECT_MODULES_REL = Path(".yunstack") / "modules"  # a project's own copy replaces the default as a whole
MODULE_HEADER_RE = re.compile(r"^<!-- yunstack-module: (\S+) sha256=([0-9a-f]+) -->")

USER_HOME_ENV = "YUNSTACK_HOME"  # the user's shared folder, default ~/.yunstack; tests point it at a temp folder
PRESET_INDEX = "_index.json"  # in the user presets folder: {"renamed": {old: new}, "hidden": [built-in names]}
ALLOWED_LANGUAGES = {"zh-TW", "en"}  # ui.language: the settings panel's language; unwritten follows the browser
ALLOWED_STOP_HOOK_FREQUENCIES = {"full", "related", "delivery"}
DEFAULT_STOP_HOOK_FREQUENCY = "related"
ALLOWED_MATURITIES = {"stable", "beta"}
ALLOWED_REMOTE_MODES = {"local-only", "pr-workflow", "upstream-fork"}
ALLOWED_RUNTIME_PLATFORMS = {"subagent", "herdr", "mira", "none"}  # none: no helpers, the main session works itself
RUNTIME_KEYS = ("platform", "auto_handoff", "auto_trust_worktree", "autocompact_tokens",
                "auto_archive", "auto_archive_keep")  # the last two are read by tools/session_archive.py
WORKSPACE_KEYS = ("decisions_doc",)
REMOVED_KEYS = {  # settings taken out; a config that still has one fails with this reason
    ("evidence_grade",): "只是標籤，沒有任何地方顯示或使用",
    ("workspace", "artifacts_location"): "沒有任何工具依它決定產出放哪",
    ("workspace", "onboarding_mode"): "start-project、setup 沒有依它分流",
    ("git", "commit_signing"): "沒有任何工具檢查或設定簽章",
    ("environment", "exclusive_lock"): "沒有任何守門依它鎖環境",
    ("environment", "forbid_checkout_when_locked"): "沒有任何守門依它擋切換分支",
    ("environment", "expected_errors"): "沒有任何工具讀這份清單",
    ("retro", "decision_audit"): "retro 只做 exceptions-only，sampled、full 從沒實作",
    ("verification", "commit_marker"): "commit 蓋章與 CI 查章已刪，改靠 Stop hook 與 CI 重跑測試",
    ("safety_hooks", "require_baseline_tag"): "基準標籤已刪，動工起點由 git 分支與 worktree 記",
    ("verification", "checklist"): "清單 4 項已併進 REVIEW.md，tools/diff_checklist.py 已刪",
    ("verification", "perf_budget"): "效能上限擋關已拿掉，檢查不再計時",
    # valid old values are converted on load (OLD_AI_PR_REVIEW); only an unknown value reaches here
    ("review", "ai_pr_review"): "改用 review.acceptance 當唯一總開關；只認得舊值 off、diff-only、strict-with-spec 並自動轉換",
    # true/false is converted on load (_convert_report_overview); only another value reaches here
    ("review", "report_overview"): "已被 review.completion_report（完成報告開關）取代；舊值 false 對應 completion_report: false",
    ("testing", "sandbox_driver"): "只有 setup Skill 的文字在用，沒有程式讀；沙盒類型改由 workflow_config.py --detect-sandbox 偵測",
}
OLD_AI_PR_REVIEW = ("off", "diff-only", "strict-with-spec")  # converted on load, notice shown once per value
AI_PR_REVIEW_NOTICE = Path("state") / "ai_pr_review_notice.txt"  # under .yunstack/, which .gitignore leaves out
REPORT_OVERVIEW_NOTICE = Path("state") / "report_overview_notice.txt"  # , same once-only notice
OLD_REPORT_SWITCH = "report_overview"  # review.<this> true/false becomes review.completion_report
MIN_AUTOCOMPACT_TOKENS = 100_000  # claude --help: "auto, or at least 100k tokens"
TESTING_KEYS = ("quickstart_required", "sandbox_level", "spec_check_in_ci")
ALLOWED_ACCEPTANCE = {"code", "result", "both"}  # code: review; result: blackbox-test; both: review first
ALLOWED_HUMAN_GATES = {"ui-and-risk", "all-prs", "release-only", "upstream-pr"}
ALLOWED_SANDBOX_LEVELS = {"L0", "L1", "L2", "L3"}
ALLOWED_CICD_TIERS = {"off", "fast", "deep", "full-cd", "upstream-only", "diff-gate"}
ALLOWED_CICD_TRIGGERS = {"pr-and-main", "every-push"}
ALLOWED_QUALITY_PROVIDERS = {"none", "sonarcloud", "codacy", "codeql"}
PINNED_RUNTIME_KEYWORDS = {"none", "lock-existing", "follow-upstream"}  # CI uses its default Python (tools/ci_render.py)
PYTHON_VERSION_RE = re.compile(r"\d+\.\d+(\.\d+)?")
MODULE_NAMES = (  # order is the order `--modules` prints them in
    "decision-rules", "proof", "test-integrity", "tdd", "advisor",
    "experiment-rules", "git-pr", "ci-gate", "rule-maintenance",
)
REVIEWER_ROLES = (  # ; review.levels may only name these
    "reviewer_standards", "reviewer_spec", "reviewer_bugs", "reviewer_security", "reviewer_verifier",
)
ROLE_NAMES = (
    "coordinator", "spec_writer", "implementer", *REVIEWER_ROLES,
    "advisor", "experimenter", "notifier_summary", "retro_writer", "retro_scanner", "blackbox_tester",
)
ROLE_FALLBACKS = {"retro_writer": "retro_scanner"}  # existing roles.yaml without retro_writer falls back
REQUIRED_ROLE_NAMES = tuple(name for name in ROLE_NAMES if name not in ROLE_FALLBACKS)
DEFAULT_ROLE = {"engine": "claude", "model": "opus", "effort": "medium"}
REVIEW_KEYS = (
    "human_merge_gate", "acceptance", "blackbox", "depth", "max_rounds", "static_analysis", "levels",
    "sensitive_paths", "deep_over_lines", "completion_report",
)
MAIN_REVIEWERS = REVIEWER_ROLES[:4]  # every level sends at least one of these; the verifier only checks their findings

BLACKBOX_KEYS = ("hidden_files", "read_allow")  # hooks/blackbox_guard.py
BY_RISK = "by-risk"  # review.depth: deep when the change is high risk, else lite
ANALYZER_REQUIRED = ("name", "results")
# fetch_url, project_key, token_env: what review_plan --write-tasks reads to fetch a PR's results
ANALYZER_KEYS = (*ANALYZER_REQUIRED, "auth", "quality_gate", "notes", "fetch_url", "project_key", "token_env")
ALLOWED_ENGINES = {p.stem for p in ENGINES_DIR.glob("*.yaml")}  # adding an engine = adding engines/<name>.yaml
ALLOWED_EFFORTS = {"low", "medium", "high", "xhigh", "max"}
SAFETY_MODES = ("default", "sleep", "limit")  # .yunstack/state.json mode names (tools/state_ctl.py)
SAFETY_ACTIONS = ("block", "ask", "off")
SAFETY_RULE_DEFAULTS = {  # rule -> (default, sleep); limit follows default unless written
    "push_main": ("ask", "block"),
    "push_blocked_branch": ("block", "block"),
    "push_blocked_remote": ("block", "block"),
    "push_other": ("off", "block"),
    "force_push_protected": ("block", "block"),
    "delete_branch": ("off", "block"),
    "destructive_rm": ("block", "block"),
    "protected_paths": ("block", "block"),
    "publish": ("ask", "block"),
    "direct_merge": ("block", "block"),
    "outbound_write": ("off", "block"),
}
OLD_SAFETY_SWITCHES = {  # compat: old switch -> (rule, value when true, value when false)
    # false never let a sleeping session push (sleep blocked every push), so sleep keeps blocking
    "block_direct_push_main": ("push_main", "block", {"default": "off", "sleep": "block"}),
    "block_destructive_rm": ("destructive_rm", "block", "off"),
}
UPSTREAM_SWITCH = "block_upstream_push"  # true = "upstream" joins blocked_remotes
SAFETY_KEYS = (
    "rules", "custom", "blocked_remotes", "blocked_branches", "protected_paths",
    *OLD_SAFETY_SWITCHES, UPSTREAM_SWITCH,
)
COMPLETE_REQUIRED_FILES = (".yunstack/workflow.yaml", ".yunstack/constitution.md", "AGENTS.md")

DOUBLE_QUOTE_ESCAPE_RE = re.compile(r"\\(.)")
LIST_MAPPING_RE = re.compile(r"^[A-Za-z_][\w-]*:(\s|$)")
DOUBLE_QUOTE_ESCAPES = {"n": "\n", '"': '"', "\\": "\\"}


def _strip_inline_comment(line: str) -> str:
    """Remove trailing `#...` comments outside single/double quotes."""
    in_single = False
    in_double = False
    escaped = False
    for index, ch in enumerate(line):
        if escaped:
            escaped = False
        elif ch == "\\" and in_double:
            escaped = True
        elif ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if index == 0 or line[index - 1].isspace():
                return line[:index].rstrip()
    return line.rstrip()


def _parse_scalar(raw: str) -> Any:
    value = raw.strip()
    if value == "" or value in ("null", "Null", "NULL", "~"):
        return None
    if value in ("true", "True", "TRUE"):
        return True
    if value in ("false", "False", "FALSE"):
        return False
    if (value.startswith('"') and value.endswith('"')) or (
        value.startswith("'") and value.endswith("'")
    ):
        inner = value[1:-1]
        if value.startswith('"'):
            # One left-to-right pass, so an escaped backslash is never re-read as part of "\n".
            return DOUBLE_QUOTE_ESCAPE_RE.sub(
                lambda match: DOUBLE_QUOTE_ESCAPES.get(match.group(1), match.group(0)), inner
            )
        return inner.replace("''", "'")
    if value.startswith("{") and value.endswith("}"):  # flow mapping {a: x, b: y}; values may not hold commas
        pairs = [item.split(":", 1) for item in value[1:-1].split(",") if item.strip()]
        return {key.strip(): _parse_scalar(rest) for key, rest in (p if len(p) == 2 else (p[0], "") for p in pairs)}
    if value.startswith("[") and value.endswith("]"):
        inner = value[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(item) for item in inner.split(",")]
    try:
        return int(value)
    except ValueError:
        pass
    try:
        return float(value)
    except ValueError:
        pass
    return value


def parse_yaml_text(text: str) -> dict[str, Any]:
    """Parse JSON or clean indented YAML subset into a Python dict."""
    stripped = text.strip()
    if not stripped:
        return {}
    if stripped.startswith("{"):
        data = json.loads(stripped)
        if not isinstance(data, dict):
            raise ValueError("workflow config root must be a mapping")
        return data

    raw_lines: list[tuple[int, str]] = []
    for line in text.splitlines():
        cleaned = _strip_inline_comment(line)
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        raw_lines.append((indent, cleaned.lstrip(" ")))

    def parse_block(start_index: int, expected_indent: int) -> tuple[Any, int]:
        if start_index >= len(raw_lines):
            return {}, start_index
        is_list = raw_lines[start_index][1].startswith("- ") or raw_lines[start_index][1] == "-"
        if is_list:
            items: list[Any] = []
            idx = start_index
            while idx < len(raw_lines):
                indent, content = raw_lines[idx]
                if indent < expected_indent:
                    break
                if indent > expected_indent:
                    raise ValueError(f"Unexpected indentation in list at: {content}")
                if not (content.startswith("- ") or content == "-"):
                    break
                rest = content[1:].strip()
                if LIST_MAPPING_RE.match(rest):  # "- key: value": the item is a mapping, its keys aligned with `key`
                    item_indent = indent + len(content) - len(content[1:].lstrip())
                    raw_lines[idx] = (item_indent, rest)
                    nested, idx = parse_block(idx, item_indent)
                    items.append(nested)
                    continue
                idx += 1
                if rest:
                    items.append(_parse_scalar(rest))
                elif idx < len(raw_lines) and raw_lines[idx][0] > indent:
                    nested, idx = parse_block(idx, raw_lines[idx][0])
                    items.append(nested)
                else:
                    items.append(None)
            return items, idx

        mapping: dict[str, Any] = {}
        idx = start_index
        while idx < len(raw_lines):
            indent, content = raw_lines[idx]
            if indent < expected_indent:
                break
            if indent > expected_indent:
                raise ValueError(f"Unexpected indentation in mapping at: {content}")
            if ":" not in content:
                raise ValueError(f"Expected key: value at: {content}")
            key, rest = content.split(":", 1)
            key = key.strip()
            rest = rest.strip()
            idx += 1
            if rest:
                mapping[key] = _parse_scalar(rest)
            elif idx < len(raw_lines) and raw_lines[idx][0] > indent:
                nested, idx = parse_block(idx, raw_lines[idx][0])
                mapping[key] = nested
            else:
                mapping[key] = None
        return mapping, idx

    parsed, _ = parse_block(0, raw_lines[0][0])
    if not isinstance(parsed, dict):
        raise ValueError("workflow config root must be a mapping")
    return parsed


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge override dict into a deep copy of base."""
    result = copy.deepcopy(base)
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def user_presets_dir() -> Path:
    """`~/.yunstack/presets/`: presets every project of this user can pick."""
    home = os.environ.get(USER_HOME_ENV)
    if home:
        return Path(home) / "presets"
    return Path.home() / ".yunstack" / "presets"


def preset_index() -> dict[str, Any]:
    """Renamed user presets (old name -> new) and hidden built-ins, from the user presets folder."""
    path = user_presets_dir() / PRESET_INDEX
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError) as exc:
        raise ValueError(f"{path} 讀不了：{exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path} 讀不了：最外層不是 JSON 物件")
    renamed, hidden = data.get("renamed", {}), data.get("hidden", [])
    if not isinstance(renamed, dict) or not isinstance(hidden, list):
        raise ValueError(f"{path} 讀不了：renamed 要是物件、hidden 要是清單")
    if not all(isinstance(value, str) for value in [*renamed.values(), *hidden]):
        raise ValueError(f"{path} 讀不了：renamed 和 hidden 裡的名稱都要是字串")
    return {"renamed": renamed, "hidden": hidden}


def resolve_preset(name: str) -> str:
    """Follow renames: a project still naming the old preset gets the new one. The optional `beta/` prefix is dropped
 here, so every reader follows `beta/<old name>` the same way as `<old name>`."""
    renamed = preset_index()["renamed"]
    seen = set()
    name = name.removeprefix("beta/")
    while name in renamed and name not in seen:
        seen.add(name)
        name = renamed[name].removeprefix("beta/")
    return name


def model_template(engine: dict[str, Any], model: str) -> str:
    """The full-name pattern of one short model name: `model_names` overrides the engine's `model_name`."""
    return (engine.get("model_names") or {}).get(model) or engine.get("model_name") or ""


def list_presets(presets_dir: Path | None = None) -> dict[str, list[str]]:
    """Preset names: built-in stable and beta tiers; with the default folder also the user's own and hidden built-ins."""
    directory = presets_dir or PRESETS_DIR
    stable = sorted(p.stem for p in directory.glob("*.yaml"))
    beta_dir = directory / "beta"
    beta = sorted(p.stem for p in beta_dir.glob("*.yaml")) if beta_dir.exists() else []
    if presets_dir is not None:
        return {"stable": stable, "beta": beta}
    builtin = set(stable) | set(beta)
    user = sorted(p.stem for p in user_presets_dir().glob("*.yaml") if p.stem not in builtin)
    return {"stable": stable, "beta": beta, "user": user, "hidden": sorted(set(preset_index()["hidden"]) & builtin)}


def preset_base(data: dict[str, Any], name: str) -> str:
    """The preset that preset `name` builds on, from its file's settings: the one reading of `base:`. No key: its own
 name (the factory built-in). Written but not a preset name in text (empty, false, 0, a list): ValueError."""
    if "base" not in data:
        return name
    base = data["base"]
    if base is None or (isinstance(base, str) and not base.strip()):
        raise ValueError("base: 是空的（要寫一個 preset 名稱；想用原廠的同名 preset 當底就刪掉這一行）")
    if not isinstance(base, str):
        raise ValueError(f"base: 要是一個 preset 名稱（文字），讀到 {json.dumps(base, ensure_ascii=False)}"
                         "（名稱是數字或 true 這類字就加雙引號；想用原廠的同名 preset 當底就刪掉這一行）")
    return base


def read_user_preset(name: str) -> tuple[str, dict[str, Any]]:
    """The one reader of a file in the user's presets folder: (text, settings), or ValueError naming the file and
 what to do (審查第 4 輪: unreadable, not UTF-8, bad YAML, root not a mapping, `base:` written but not a name all end
 here). No `base` key at all is fine: the preset then builds on the factory built-in of its own name."""
    path = user_presets_dir() / f"{name}.yaml"
    try:
        text = path.read_text(encoding="utf-8")
        data = parse_yaml_text(text)
        preset_base(data, name)
        return text, data
    except (OSError, ValueError) as exc:  # UnicodeDecodeError and JSONDecodeError are ValueErrors
        raise ValueError(f"{path} 讀不了：{exc}。修好這個檔，或在設定面板 preset 管理刪掉它"
                         f"（用到它的專案先把 .yunstack/workflow.yaml 的 preset: 換成別的）") from exc


def load_preset(preset_name: str, presets_dir: Path | None = None, _seen: tuple[str, ...] = ()) -> dict[str, Any]:
    """Load a preset: the user's own (`base` plus changed values), a user override of a built-in,
 or the built-in from `presets/` (stable) or `presets/beta/` (beta)."""
    clean_name = preset_name.removeprefix("beta/")
    if presets_dir is None:
        user_file = user_presets_dir() / f"{clean_name}.yaml"
        if user_file.is_file():
            if clean_name in _seen:
                raise ValueError(f"preset 的 base 繞成圈：{' → '.join((*_seen, clean_name))}")
            data = read_user_preset(clean_name)[1]
            base = load_base(clean_name, preset_base(data, clean_name), _seen)
            data.pop("base", None)
            data.pop("preset", None)
            merged = deep_merge(base, data)
            merged["preset"] = clean_name
            convert_old_keys(merged, data)
            return merged
    return _load_builtin(clean_name, presets_dir or PRESETS_DIR)


def load_base(preset_name: str, base_name: str, _seen: tuple[str, ...] = ()) -> dict[str, Any]:
    """What a user preset builds on; the one rule every reader uses, the settings panel included.
 The base follows renames. The factory built-in is the base when the file is the built-in's
 override (base is its own name) or the renamed copy of that built-in (the rename points back to it)."""
    resolved = resolve_preset(base_name)
    if base_name == preset_name or resolved == preset_name:
        return _load_builtin(base_name.removeprefix("beta/"), PRESETS_DIR)
    catalog = list_presets()
    if resolved.removeprefix("beta/") not in catalog["stable"] + catalog["beta"] + catalog["user"]:
        raise FileNotFoundError(  # the project's preset: is fine; the preset's own base is what went missing
            f"preset {preset_name} 的底（base: {base_name}）找不到，可能被刪了。改 {user_presets_dir() / preset_name}.yaml "
            f"的 base: 成還在的 preset，或在面板 preset 管理換掉 {preset_name}。"
            f"Stable: {', '.join(catalog['stable'])}; Beta: {', '.join(catalog['beta'])}; Yours: {', '.join(catalog['user']) or '-'}"
        )
    return load_preset(resolved, None, (*_seen, preset_name))


def _load_builtin(clean_name: str, directory: Path) -> dict[str, Any]:
    stable_path = directory / f"{clean_name}.yaml"
    beta_path = directory / "beta" / f"{clean_name}.yaml"

    if stable_path.exists():
        data = parse_yaml_text(stable_path.read_text(encoding="utf-8"))
        data.setdefault("maturity", "stable")
        return data
    if beta_path.exists():
        data = parse_yaml_text(beta_path.read_text(encoding="utf-8"))
        data.setdefault("maturity", "beta")
        return data

    catalog = list_presets(directory)
    yours = list_presets()["user"] if directory == PRESETS_DIR else []
    raise FileNotFoundError(
        f"Unknown preset '{clean_name}' (it may have been deleted). Pick another one: set `preset:` in "
        f".yunstack/workflow.yaml to one of these. Stable: {', '.join(catalog['stable'])}; "
        f"Beta: {', '.join(catalog['beta'])}; Yours: {', '.join(yours) or '-'}"
    )


def load_workflow_config(
    project_root: Path | str | None = None,
    config_path: Path | str | None = None,
    preset_override: str | None = None,
) -> dict[str, Any]:
    """Load effective workflow config by merging base preset + project overrides."""
    if config_path is not None:
        cfg_file = Path(config_path)
        if not cfg_file.exists():
            raise FileNotFoundError(f"找不到設定檔：{cfg_file}")
    elif project_root is not None:
        cfg_file = Path(project_root) / ".yunstack" / "workflow.yaml"
    else:
        cfg_file = Path.cwd() / ".yunstack" / "workflow.yaml"

    override: dict[str, Any] = {}
    if cfg_file.exists():
        override = parse_yaml_text(cfg_file.read_text(encoding="utf-8"))
    return merge_config(override, cfg_file.parent / AI_PR_REVIEW_NOTICE, preset_override,
                        cfg_file.parent / REPORT_OVERVIEW_NOTICE)


def written_preset(cfg: dict[str, Any]) -> str:
    """The preset a settings layer names: personal-app only when the key is missing or null. Every reader of a
 project's `preset:` goes through here, so "" or 0 fails as an unknown preset instead of quietly becoming personal-app."""
    value = cfg.get("preset")
    return "personal-app" if value is None else str(value)


def merge_config(
    override: dict[str, Any], notice_file: Path | None = None, preset_override: str | None = None,
    overview_notice: Path | None = None,
) -> dict[str, Any]:
    """The project's parsed workflow.yaml merged onto its preset; load_workflow_config without reading a file."""
    # "" was given and is wrong: it fails as an unknown preset instead of quietly falling back (only None means not given)
    chosen = preset_override if preset_override is not None else written_preset(override)
    preset_name = str(chosen).removeprefix("beta/")
    new_name = resolve_preset(preset_name)
    if new_name != preset_name:
        print(f"! 注意：preset {preset_name} 已改名為 {new_name}，這次照新名字讀；"
              f"workflow.yaml 的 preset 可以改成 {new_name}。", file=sys.stderr)
        preset_name = new_name
    base = load_preset(preset_name)
    # Old and new safety forms are compared inside one file: across files the project's switch simply wins.
    conflicts = safety_conflicts(base.get("safety_hooks")) + safety_conflicts(override.get("safety_hooks"))
    if conflicts:
        raise ValueError("safety_hooks 新舊寫法矛盾：" + "；".join(conflicts))
    merged = deep_merge(base, override)
    merged["preset"] = str(preset_name).removeprefix("beta/")
    for old, notice in convert_old_keys(merged, override).items():
        _notice_once({"ai_pr_review": notice_file, OLD_REPORT_SWITCH: overview_notice}[old], *notice)
    verification = merged.get("verification")
    if isinstance(verification, dict) and "review_rules_ref" not in verification:  # unwritten: the main branch
        verification["review_rules_ref"] = (merged.get("git") or {}).get("main_branch")
    return merged


def convert_old_keys(merged: dict[str, Any], written: dict[str, Any]) -> dict[str, tuple[str, str]]:
    """The one place old settings keys become new ones, run by every reader of a settings layer on that layer merged
 onto its base: merge_config (the project), load_preset (a user preset) and the settings panel (editing a preset)
. `written` is the layer as written, so a new key it also wrote wins.
 Returns {old key: (value to remember, message)} for what was converted, so a caller can tell the user once."""
    review = merged.get("review")
    if not isinstance(review, dict):
        return {}
    done = {}
    converted = _convert_ai_pr_review(review)
    if converted is not None:
        old, todo = converted
        done["ai_pr_review"] = (old, f"! 注意：review.ai_pr_review: {old} 已拿掉，這次自動{todo}；請刪掉 workflow.yaml 的 "
                                     "review.ai_pr_review，照上面寫進去。這個提示只出現一次。")
    old = _convert_report_overview(review, written.get("review"))
    if old is not None:
        done[OLD_REPORT_SWITCH] = (str(old), "! 注意：review.report_overview 已被 review.completion_report（完成報告開關："
                                   "總覽、report.html、OK 時記下的 commit）取代，這次照 completion_report: "
                                   f"{str(review['completion_report']).lower()} 讀；請刪掉 workflow.yaml 的 "
                                   "review.report_overview，改寫 completion_report。這個提示只出現一次。")
    return done


def _convert_ai_pr_review(review: dict[str, Any]) -> tuple[str, str] | None:
    """turn the old review.ai_pr_review into acceptance / levels; (old value, what was done) or None."""
    old = review.get("ai_pr_review")
    if old not in OLD_AI_PR_REVIEW:
        return None  # absent, or unknown: validate_config reports it as removed
    del review["ai_pr_review"]
    if old == "off":
        if review.get("acceptance") == "both":
            review["acceptance"] = "result"  # off + both only ever ran the blackbox test
        return old, f"改成 review.acceptance: {review.get('acceptance')}；AI 審查不能整個關掉"
    if old == "diff-only":
        for counts in (review.get("levels") or {}).values():
            if isinstance(counts, dict) and "reviewer_spec" in counts:
                counts["reviewer_spec"] = 0
        return old, "改成 review.levels 各級 reviewer_spec: 0"
    return old, "照各級 review.levels 派，不用改別的"


def _convert_report_overview(review: dict[str, Any], written: Any) -> bool | None:
    """the old review.report_overview becomes review.completion_report (false = off), unless the
 layer wrote completion_report itself; the old value, or None when there was nothing to convert."""
    old = review.get(OLD_REPORT_SWITCH)
    if not isinstance(old, bool):
        return None  # absent, or not true/false: validate_config reports it as removed
    del review[OLD_REPORT_SWITCH]
    if not (isinstance(written, dict) and "completion_report" in written):
        review["completion_report"] = old
    return old


def _notice_once(notice_file: Path | None, value: str, message: str) -> None:
    """Print message unless notice_file already holds value; None (an in-memory merge) says nothing."""
    if notice_file is None:
        return  # the settings panel says nothing; the next real load does
    try:
        if notice_file.read_text(encoding="utf-8") == value:
            return
    except OSError:
        pass
    print(message, file=sys.stderr)
    try:
        notice_file.parent.mkdir(parents=True, exist_ok=True)
        notice_file.write_text(value, encoding="utf-8")
    except OSError:
        pass  # read-only project: the notice shows again next time, which is harmless


def load_valid_config(
    project_root: Path | str | None = None, preset_override: str | None = None
) -> dict[str, Any]:
    """load_workflow_config, then ValueError listing every problem: a typo must fail, not fall back (REVIEW Standards 6)."""
    cfg = load_workflow_config(project_root=project_root, preset_override=preset_override)
    errors = validate_config(cfg)
    if errors:
        raise ValueError(".yunstack/workflow.yaml 有誤：" + "；".join(errors))
    return cfg


SCALAR_TOP_KEYS = ("preset", "maturity", "spec", "decisions")  # scalars, or removed sections with their own message below; every other key is a section
REMOVED_TOP_KEYS = {path[0] for path in REMOVED_KEYS if len(path) == 1}  # these get the "已拿掉" message, not a shape error


def validate_config(cfg: dict[str, Any]) -> list[str]:
    """Validate workflow config schema and return a list of human-readable errors."""
    errors: list[str] = []
    catalog = list_presets()
    all_presets = set(catalog["stable"]) | set(catalog["beta"]) | set(catalog["user"])
    preset = cfg.get("preset")
    if not _allowed_str(preset, all_presets):
        errors.append(f"preset 必須是 {sorted(all_presets)} 之一，收到：{preset}")

    maturity = cfg.get("maturity", "stable")
    if not _allowed_str(maturity, ALLOWED_MATURITIES):
        errors.append(f"maturity 必須是 {sorted(ALLOWED_MATURITIES)}，收到：{maturity}")

    shape_errors = [
        f"{key} 必須是設定段（key: value），收到：{value!r}"
        for key, value in cfg.items()
        if key not in SCALAR_TOP_KEYS and key not in REMOVED_TOP_KEYS and value is not None and not isinstance(value, dict)
    ]
    if shape_errors:  # the checks below read every section as a dict; stop here instead of crashing
        return errors + shape_errors

    errors += _removed_key_problems(cfg)
    errors += _validate_ui(cfg.get("ui"))

    workspace = cfg.get("workspace") or {}
    if not _non_empty_str(workspace.get("decisions_doc")):
        errors.append("workspace.decisions_doc 必須是非空字串（需求決定文件的路徑，相對專案根目錄），"
                      f"收到：{workspace.get('decisions_doc')!r}")
    errors += _unknown_keys("workspace", _without_removed("workspace", workspace), WORKSPACE_KEYS)

    git_cfg = cfg.get("git") or {}
    if git_cfg:
        if not _allowed_str(git_cfg.get("remote_mode"), ALLOWED_REMOTE_MODES):
            errors.append(
                f"git.remote_mode 必須是 {sorted(ALLOWED_REMOTE_MODES)}，收到：{git_cfg.get('remote_mode')}"
            )
        if not isinstance(git_cfg.get("open_as_draft"), bool):
            errors.append(f"git.open_as_draft 必須是 true/false（開 PR 時要不要開成草稿），收到：{git_cfg.get('open_as_draft')!r}")
        if not _non_empty_str(git_cfg.get("main_branch")):
            errors.append(f"git.main_branch 必須是非空字串（主幹分支名，例：main），收到：{git_cfg.get('main_branch')!r}")
        if not _str_list(git_cfg.get("workflow_docs")):
            errors.append("git.workflow_docs 必須是路徑字串清單（結尾 / 表示整個資料夾），"
                          f"收到：{git_cfg.get('workflow_docs')!r}")

    runtime = cfg.get("runtime") or {}
    if not _allowed_str(runtime.get("platform"), ALLOWED_RUNTIME_PLATFORMS):
        errors.append(
            f"runtime.platform 必須是 {sorted(ALLOWED_RUNTIME_PLATFORMS)}，收到：{runtime.get('platform')}"
        )

    for key in ("auto_handoff", "auto_trust_worktree", "auto_archive"):
        if key in runtime and not isinstance(runtime[key], bool):
            errors.append(f"runtime.{key} 必須是 true/false，收到：{runtime[key]!r}")
    if "auto_archive_keep" in runtime:
        keep = runtime["auto_archive_keep"]
        if not _str_list(keep):
            errors.append(f"runtime.auto_archive_keep 必須是崗位名稱清單（可為空 []），收到：{keep!r}")
        elif unknown := [role for role in keep if role not in ROLE_NAMES]:
            errors.append(f"runtime.auto_archive_keep 有 .yunstack/roles.yaml 沒有的崗位：{'、'.join(unknown)}"
                          f"（可用：{', '.join(ROLE_NAMES)}）")
    tokens = runtime.get("autocompact_tokens")
    if "autocompact_tokens" in runtime and (
        isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < MIN_AUTOCOMPACT_TOKENS
    ):
        errors.append(f"runtime.autocompact_tokens 必須是 ≥ {MIN_AUTOCOMPACT_TOKENS} 的整數，收到：{tokens!r}")
    if "handoff_context_tokens" in runtime:
        errors.append("runtime.handoff_context_tokens 已拿掉：主 session 改成每份規格做完就換手，"
                      "做事的 Claude session 交給自動壓縮；請改設 runtime.autocompact_tokens")
    errors += _unknown_keys("runtime", {k: v for k, v in runtime.items() if k != "handoff_context_tokens"}, RUNTIME_KEYS)
    errors += _validate_engines(cfg.get("engines") or {})

    if "spec" in cfg:
        errors.append("spec 段已拿掉：只保留精簡規格格式，請刪掉 workflow.yaml 的 spec: 段")
    if "decisions" in cfg:
        errors.append(
            "decisions 段已拿掉：決策分流寫在 modules/decision-rules.md，請刪掉 workflow.yaml 的 decisions: 段；"
            "要改就跑 python tools/workflow_config.py --customize decision-rules，再改 .yunstack/modules/decision-rules.md"
        )
    errors.extend(_validate_modules(cfg.get("modules")))

    review = cfg.get("review") or {}
    if not _allowed_str(review.get("human_merge_gate"), ALLOWED_HUMAN_GATES):
        errors.append(f"review.human_merge_gate 必須是 {sorted(ALLOWED_HUMAN_GATES)}，收到：{review.get('human_merge_gate')}")
    if not _allowed_str(review.get("acceptance"), ALLOWED_ACCEPTANCE):
        errors.append(f"review.acceptance 必須是 {sorted(ALLOWED_ACCEPTANCE)}，收到：{review.get('acceptance')}")
    errors += _validate_review_depth(review)
    errors += _validate_blackbox(review.get("blackbox"))
    if not isinstance(review.get("completion_report", True), bool):  # unwritten = on
        errors.append(f"review.completion_report 必須是 true/false，收到：{review.get('completion_report')!r}")
    if "auto_fix" in review:
        errors.append("review.auto_fix 已拿掉：ship 審查不過一律退回 implement 修，這個值沒有作用；"
                      "請刪掉 workflow.yaml 的 review.auto_fix")
    errors += _unknown_keys("review", {k: v for k, v in _without_removed("review", review).items() if k != "auto_fix"}, REVIEW_KEYS)

    testing = cfg.get("testing") or {}
    if not _allowed_str(testing.get("sandbox_level"), ALLOWED_SANDBOX_LEVELS):
        errors.append(f"testing.sandbox_level 必須是 {sorted(ALLOWED_SANDBOX_LEVELS)}，收到：{testing.get('sandbox_level')}")
    errors += _unknown_keys("testing", _without_removed("testing", testing), TESTING_KEYS)

    cicd = cfg.get("cicd") or {}
    if cicd:
        if not _allowed_str(cicd.get("tier"), ALLOWED_CICD_TIERS):
            errors.append(f"cicd.tier 必須是 {sorted(ALLOWED_CICD_TIERS)}，收到：{cicd.get('tier')}")
        if not _allowed_str(cicd.get("trigger"), ALLOWED_CICD_TRIGGERS):
            errors.append(f"cicd.trigger 必須是 {sorted(ALLOWED_CICD_TRIGGERS)}，收到：{cicd.get('trigger')}")
        raw_qgate = cicd.get("quality_gate")
        if raw_qgate is not None and not isinstance(raw_qgate, dict):
            errors.append(f"cicd.quality_gate 必須是設定段（key: value），收到：{raw_qgate!r}")
            qgate: dict[str, Any] = {}
        else:
            qgate = raw_qgate or {}
        if not _allowed_str(qgate.get("provider"), ALLOWED_QUALITY_PROVIDERS):
            errors.append(
                f"cicd.quality_gate.provider 必須是 {sorted(ALLOWED_QUALITY_PROVIDERS)}，"
                f"收到：{qgate.get('provider')}"
            )
        if not isinstance(qgate.get("allow_small_fix_without_spec", True), bool):  # "false" in quotes is not false
            errors.append("cicd.quality_gate.allow_small_fix_without_spec 必須是 true/false（不加引號），"
                          f"收到：{qgate.get('allow_small_fix_without_spec')!r}")
        commands = qgate.get("coverage_commands", [])
        if not isinstance(commands, list) or not all(_non_empty_str(c) for c in commands):
            errors.append(
                f"cicd.quality_gate.coverage_commands 必須是指令字串清單（選填，掃描前先產生覆蓋率報告），收到：{commands}"
            )
        cov = cicd.get("coverage_min_pct")
        if isinstance(cov, bool) or not isinstance(cov, int) or cov < 0 or cov > 100:
            errors.append(f"cicd.coverage_min_pct 必須是 0–100 的整數，收到：{cov}")
        setup = cicd.get("setup", [])
        if not isinstance(setup, list) or not all(_non_empty_str(c) for c in setup):
            errors.append(f"cicd.setup 必須是指令字串清單（選填，CI 跑 checks 前先執行），收到：{setup}")
        schedule = cicd.get("deep_schedule", "")
        if not isinstance(schedule, str) or (schedule and len(schedule.split()) != 5):
            errors.append(f"cicd.deep_schedule 必須是 5 欄的 cron 字串，或空字串表示不排程（選填），收到：{schedule}")
        if not _non_empty_str(cicd.get("runs_on", "ubuntu-latest")):
            errors.append(f"cicd.runs_on 必須是 GitHub runner 名稱（選填，例：ubuntu-latest），收到：{cicd.get('runs_on')}")

    pinned = (cfg.get("environment") or {}).get("pinned_runtime", "none")
    if not _allowed_str(pinned, PINNED_RUNTIME_KEYWORDS) and not (isinstance(pinned, str) and PYTHON_VERSION_RE.fullmatch(pinned)):
        errors.append(
            f"environment.pinned_runtime 必須是 {sorted(PINNED_RUNTIME_KEYWORDS)} 或加引號的 Python 版本"
            f"（例：\"3.13\"；沒加引號的 3.10 會被讀成 3.1），收到：{pinned!r}"
        )

    retro = cfg.get("retro") or {}
    if not isinstance(retro.get("auto_run", False), bool):
        errors.append(f"retro.auto_run 必須是 true/false（規格合併後要不要自動派 retro_writer），收到：{retro.get('auto_run')!r}")
    max_items = retro.get("max_human_items")
    if isinstance(max_items, bool) or not isinstance(max_items, int) or max_items < 1 or max_items > 20:
        errors.append(f"retro.max_human_items 必須是 1–20 的整數，收到：{max_items}")

    factor = (cfg.get("experiment") or {}).get("stop_factor")
    if isinstance(factor, bool) or not isinstance(factor, (int, float)) or factor <= 1:
        errors.append(f"experiment.stop_factor 必須是大於 1 的數字（實際用量超過估計幾倍就停），收到：{factor!r}")

    hygiene = cfg.get("context_hygiene") or {}
    l0_max = hygiene.get("l0_max_lines")
    l0_hard = hygiene.get("l0_hard_limit")
    if isinstance(l0_max, bool) or not isinstance(l0_max, int) or l0_max < 10:
        errors.append(f"context_hygiene.l0_max_lines 必須為 ≥ 10 的整數，收到：{l0_max}")
    if isinstance(l0_hard, bool) or not isinstance(l0_hard, int) or (
        not isinstance(l0_max, bool) and isinstance(l0_max, int) and l0_hard < l0_max
    ):
        errors.append(f"context_hygiene.l0_hard_limit 必須 ≥ l0_max_lines，收到：{l0_hard}")
    repeats = hygiene.get("promote_min_repeats", 2)
    if isinstance(repeats, bool) or not isinstance(repeats, int) or repeats < 2:
        errors.append(f"context_hygiene.promote_min_repeats 必須是 ≥ 2 的整數（同一類別出現在幾份規格才提議升格），收到：{repeats!r}")

    verification = cfg.get("verification")
    if verification is not None:
        errors.extend(_validate_verification(verification))
    if "safety_hooks" in cfg:
        errors.extend(_validate_safety(cfg["safety_hooks"]))

    return errors


def _removed_key_problems(cfg: dict[str, Any]) -> list[str]:
    errors = []
    for path, reason in REMOVED_KEYS.items():
        section = cfg.get(path[0]) if len(path) == 2 else cfg
        if isinstance(section, dict) and path[-1] in section:
            name = ".".join(path)
            errors.append(f"{name} 已拿掉：{reason}；請刪掉 workflow.yaml 的 {name}")
    return errors


def _without_removed(section_name: str, section: dict[str, Any]) -> dict[str, Any]:
    removed = {path[-1] for path in REMOVED_KEYS if path[0] == section_name and len(path) == 2}
    return {k: v for k, v in section.items() if k not in removed}


def rule_modes(value: Any, base: tuple[str, str]) -> dict[str, str]:
    """One rule's action in every mode: a single value or a {default, sleep, limit} subset over the built-in default."""
    given = {"default": value, "sleep": value} if isinstance(value, str) else value if isinstance(value, dict) else {}
    default = given.get("default", base[0])
    resolved = {"default": default, "sleep": given.get("sleep", base[1]), "limit": given.get("limit", default)}
    for mode, action in resolved.items():
        if action not in SAFETY_ACTIONS or (mode == "sleep" and action == "ask"):
            resolved[mode] = "block"  # nobody is there to answer a prompt in sleep; an unknown value fails closed
    return resolved


def safety_rules(safety: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Every rule -> {mode: block | ask | off}; an old switch, when present, wins over `rules`."""
    rules = safety.get("rules") if isinstance(safety.get("rules"), dict) else {}
    resolved = {}
    for name, base in SAFETY_RULE_DEFAULTS.items():
        value = rules.get(name)
        for old, (rule, on, off) in OLD_SAFETY_SWITCHES.items():
            if rule == name and old in safety:
                value = on if safety[old] else off
        resolved[name] = rule_modes(value, base)
    return resolved


def safety_blocked_remotes(safety: dict[str, Any]) -> list[str]:
    remotes = [str(r) for r in safety.get("blocked_remotes") or []]
    if safety.get(UPSTREAM_SWITCH) and "upstream" not in remotes:
        remotes.append("upstream")
    return remotes


def safety_conflicts(section: Any) -> list[str]:
    """Old switches that say something else than `rules` in the same file."""
    if not isinstance(section, dict) or not isinstance(section.get("rules"), dict):
        return []
    rules, errors = section["rules"], []
    for old, (rule, on, off) in OLD_SAFETY_SWITCHES.items():
        base = SAFETY_RULE_DEFAULTS[rule]
        if old in section and rule in rules and rule_modes(rules[rule], base) != rule_modes(on if section[old] else off, base):
            errors.append(f"{old}: {section[old]} 和 rules.{rule}: {rules[rule]} 不一致，留一種寫法")
    blocks = rule_modes("block", SAFETY_RULE_DEFAULTS["push_blocked_remote"])
    if section.get(UPSTREAM_SWITCH) and "push_blocked_remote" in rules and (
        rule_modes(rules["push_blocked_remote"], SAFETY_RULE_DEFAULTS["push_blocked_remote"]) != blocks
    ):
        errors.append(f"{UPSTREAM_SWITCH}: true 和 rules.push_blocked_remote: {rules['push_blocked_remote']} 不一致；"
                      "改成把 upstream 寫進 blocked_remotes")
    return errors


def _valid_action(value: Any) -> bool:
    if isinstance(value, dict):
        return all(_allowed_str(mode, SAFETY_MODES) and _allowed_str(action, SAFETY_ACTIONS) for mode, action in value.items())
    return _allowed_str(value, SAFETY_ACTIONS)


def _validate_safety(section: Any) -> list[str]:
    """rules, custom, the lists, and the old switches."""
    if not isinstance(section, dict):
        return [f"safety_hooks 必須是設定段（key: value），收到：{section!r}"]
    hint = f"{' / '.join(SAFETY_ACTIONS)}，或 {{{', '.join(SAFETY_MODES)}}} 其中幾個"
    errors = _unknown_keys("safety_hooks", _without_removed("safety_hooks", section), SAFETY_KEYS)
    for key in (*OLD_SAFETY_SWITCHES, UPSTREAM_SWITCH):
        if key in section and not isinstance(section[key], bool):
            errors.append(f"safety_hooks.{key} 必須是 true/false，收到：{section[key]!r}")
    for key in ("blocked_remotes", "blocked_branches", "protected_paths"):
        value = section.get(key, [])
        if value is not None and (not isinstance(value, list) or not all(_non_empty_str(v) for v in value)):
            errors.append(f"safety_hooks.{key} 必須是字串清單（可為空 []），收到：{value!r}")
    rules = section.get("rules", {})
    if not isinstance(rules, dict):
        errors.append(f"safety_hooks.rules 必須是設定段（規則名: {hint}），收到：{rules!r}")
        rules = {}
    for name, value in rules.items():
        if name not in SAFETY_RULE_DEFAULTS:
            errors.append(f"safety_hooks.rules.{name} 不是已知規則（允許：{', '.join(SAFETY_RULE_DEFAULTS)}）")
        elif not _valid_action(value):
            errors.append(f"safety_hooks.rules.{name} 必須是 {hint}，收到：{value!r}")
    custom = section.get("custom") or []
    if not isinstance(custom, list):
        return errors + [f"safety_hooks.custom 必須是清單（每條有 match、reason、action），收到：{custom!r}"]
    for k, entry in enumerate(custom):
        where = f"safety_hooks.custom[{k}]"
        if not isinstance(entry, dict):
            errors.append(f"{where} 必須是設定段（match、reason、action），收到：{entry!r}")
            continue
        errors += _unknown_keys(where, entry, ("match", "reason", "action"))
        for key in ("match", "reason"):
            if not _non_empty_str(entry.get(key)):
                errors.append(f"{where}.{key} 必須是非空字串，收到：{entry.get(key)!r}")
        if not _valid_action(entry.get("action")):
            errors.append(f"{where}.action 必須是 {hint}，收到：{entry.get('action')!r}")
    return errors


def _validate_review_depth(review: dict[str, Any]) -> list[str]:
    """depth, max_rounds, static_analysis, levels, sensitive_paths."""
    errors: list[str] = []
    rounds = review.get("max_rounds")
    if isinstance(rounds, bool) or not isinstance(rounds, int) or rounds < 1:
        errors.append(f"review.max_rounds 必須是 ≥ 1 的整數，收到：{rounds!r}")

    levels = review.get("levels")
    if not isinstance(levels, dict) or not levels:
        errors.append(f"review.levels 必須是設定段（等級名: {{崗位: 派幾個}}），收到：{levels!r}")
        levels = {}
    for level, counts in levels.items():
        if not isinstance(counts, dict):
            errors.append(f"review.levels.{level} 必須是設定段（崗位: 派幾個），收到：{counts!r}")
            continue
        for role, count in counts.items():
            if role not in REVIEWER_ROLES:
                errors.append(f"review.levels.{level}.{role} 不是審查崗位（允許：{', '.join(REVIEWER_ROLES)}）")
            elif isinstance(count, bool) or not isinstance(count, int) or count < 0:
                errors.append(f"review.levels.{level}.{role} 必須是 ≥ 0 的整數，收到：{count!r}")
        errors += _level_contradictions(level, counts)

    depth = review.get("depth")
    if depth == BY_RISK:
        errors += [f"review.depth 是 {BY_RISK}，review.levels 要有 {need}" for need in ("lite", "deep") if need not in levels]
    elif not _allowed_str(depth, levels):
        errors.append(f"review.depth 必須是 {BY_RISK} 或 review.levels 裡的等級 {sorted(levels)}，收到：{depth!r}")

    tools = review.get("static_analysis")
    if not isinstance(tools, list) or not all(_non_empty_str(name) for name in tools):
        errors.append(f"review.static_analysis 必須是工具名稱清單（可為空 []），收到：{tools!r}")
    else:
        for name in tools:
            errors += analyzer_problems(name)

    globs = review.get("sensitive_paths")
    if not isinstance(globs, list) or not all(_non_empty_str(g) for g in globs):
        errors.append(f"review.sensitive_paths 必須是 glob 字串清單（可為空 []），收到：{globs!r}")

    lines = review.get("deep_over_lines")  # null = off
    if lines is not None and (isinstance(lines, bool) or not isinstance(lines, int) or lines < 1):
        errors.append(f"review.deep_over_lines 必須是 null（關閉）或 ≥ 1 的整數（by-risk 改動超過幾行升 deep），收到：{lines!r}")
    return errors


def _level_contradictions(level: str, counts: dict[str, Any]) -> list[str]:
    """a level that sends no reviewer, or only a verifier with nothing to verify."""
    def sent(role: str) -> bool:
        count = counts.get(role, 0)
        return isinstance(count, int) and not isinstance(count, bool) and count > 0

    if any(sent(role) for role in MAIN_REVIEWERS):
        return []
    if sent("reviewer_verifier"):
        return [f"review.levels.{level} 只派 reviewer_verifier，沒有審查者給它確認：{'、'.join(MAIN_REVIEWERS)} 至少要有一個 ≥ 1"]
    return [f"review.levels.{level} 沒派任何審查者：{'、'.join(MAIN_REVIEWERS)} 至少要有一個 ≥ 1（AI 審查不能整個關掉）"]


def _validate_blackbox(section: Any) -> list[str]:
    """what the blackbox tester may not read inside the spec folder, and what it may read outside it."""
    if not isinstance(section, dict):
        return [f"review.blackbox 必須是設定段（{', '.join(BLACKBOX_KEYS)}），收到：{section!r}"]
    errors = _check_keys("review.blackbox", section, BLACKBOX_KEYS)
    hints = {"hidden_files": "檔名清單（規格資料夾裡不准讀的檔）", "read_allow": "相對專案根目錄的 glob 清單（* 不跨資料夾）"}
    for key, hint in hints.items():
        if key in section and not _str_list(section[key]):
            errors.append(f"review.blackbox.{key} 必須是{hint}，收到：{section[key]!r}")
    return errors


def validate_analyzer(name: str, data: Any) -> list[str]:
    """One adapter file `analyzers/<name>.yaml`; fields are described in analyzers/README.md."""
    prefix = f"analyzers/{name}.yaml"
    if not isinstance(data, dict):
        return [f"{prefix} 必須是設定段，收到：{data!r}"]
    errors = [f"{prefix} 缺 {key}" for key in ANALYZER_REQUIRED if key not in data]
    errors += [f"{prefix} 的 {key} 不是已知欄位（允許：{', '.join(ANALYZER_KEYS)}）" for key in data if key not in ANALYZER_KEYS]
    if "name" in data and data["name"] != name:
        errors.append(f"{prefix} 的 name 必須和檔名相同（{name}），收到：{data['name']!r}")
    errors += [
        f"{prefix} 的 {key} 必須是非空字串（沒實測過寫「未驗證」），收到：{data[key]!r}"
        for key in ANALYZER_KEYS
        if key in data and key != "name" and not _non_empty_str(data[key])
    ]
    return errors


def analyzer_problems(name: str) -> list[str]:
    path = ANALYZERS_DIR / f"{name}.yaml"
    if not path.is_file():
        return [f"review.static_analysis 的 {name} 沒有轉接檔 analyzers/{name}.yaml（加法見 analyzers/README.md）"]
    try:
        data = parse_yaml_text(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        return [f"analyzers/{name}.yaml 讀不了：{exc}"]
    return validate_analyzer(name, data)


def _validate_verification(section: Any) -> list[str]:
    if not isinstance(section, dict):
        return [f"verification 必須是設定段（key: value），收到：{section}"]
    errors: list[str] = []
    if not isinstance(section.get("stop_hook"), bool):
        errors.append(f"verification.stop_hook 必須是 true/false，收到：{section.get('stop_hook')}")
    if "stop_hook_frequency" in section and not _allowed_str(
        section.get("stop_hook_frequency"), ALLOWED_STOP_HOOK_FREQUENCIES
    ):
        errors.append(
            f"verification.stop_hook_frequency 必須是 {sorted(ALLOWED_STOP_HOOK_FREQUENCIES)} 之一，"
            f"收到：{section.get('stop_hook_frequency')!r}"
        )
    checks = section.get("checks")
    if not isinstance(checks, list) or not all(isinstance(c, str) and c.strip() for c in checks):
        errors.append(f"verification.checks 必須是指令字串清單（可為空 []），收到：{checks}")
    timeout = section.get("check_timeout_seconds")
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        errors.append(f"verification.check_timeout_seconds 必須是大於 0 的秒數（每條 check 最多跑多久），收到：{timeout!r}")
    max_failures = section.get("max_failures")
    if isinstance(max_failures, bool) or not isinstance(max_failures, int) or not 1 <= max_failures <= 10:
        errors.append(f"verification.max_failures 必須是 1–10 的整數，收到：{max_failures}")
    ref = section.get("review_rules_ref")
    if "review_rules_ref" in section and not _non_empty_str(ref):  # unwritten = git.main_branch
        errors.append(f"verification.review_rules_ref 必須是非空字串，收到：{ref}")
    slow = section.get("slow_checks", [])  # unwritten = every check is fast
    if not isinstance(slow, list) or not all(c in (checks if isinstance(checks, list) else []) for c in slow):
        errors.append(f"verification.slow_checks 必須是 verification.checks 裡的指令清單（Stop hook 不跑，ship 與 CI 才跑），收到：{slow!r}")
    reason = section.get("no_tests_reason")
    if reason is not None and not _non_empty_str(reason):
        errors.append(f"verification.no_tests_reason 必須是非空字串（選填），收到：{reason}")
    return errors


def _validate_engines(section: dict[str, Any]) -> list[str]:
    errors = []
    if "primary" in section and not _allowed_str(section["primary"], ALLOWED_ENGINES):
        errors.append(f"engines.primary 必須是 {sorted(ALLOWED_ENGINES)}，收到：{section['primary']}")
    workers = section.get("workers")
    if workers is not None and not isinstance(workers, list):
        errors.append(f"engines.workers 必須是清單（允許：{sorted(ALLOWED_ENGINES)}），收到：{workers!r}")
    else:
        unknown = [w for w in workers or [] if not _allowed_str(w, ALLOWED_ENGINES)]
        if unknown:
            errors.append(f"engines.workers 必須是 {sorted(ALLOWED_ENGINES)} 之中，收到：{unknown}")
    return errors


def _non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _str_list(value: Any) -> bool:
    """A list of non-empty strings; [] counts."""
    return isinstance(value, list) and all(_non_empty_str(v) for v in value)


def _unknown_keys(prefix: str, section: dict[str, Any], expected: tuple[str, ...]) -> list[str]:
    """Keys a section does not know, e.g. renamed ones that would otherwise be ignored silently."""
    return [f"{prefix}.{key} 不是已知名稱（允許：{', '.join(expected)}）" for key in section if key not in expected]


def _check_keys(prefix: str, section: dict[str, Any], expected: tuple[str, ...]) -> list[str]:
    """Report missing and unknown keys of a section whose keys are a fixed list."""
    errors = [f"{prefix}.{key} 缺少" for key in expected if key not in section]
    errors += [
        f"{prefix}.{key} 不是已知名稱（允許：{', '.join(expected)}）" for key in section if key not in expected
    ]
    return errors


def _validate_ui(section: Any) -> list[str]:
    if section is None:
        return []
    if not isinstance(section, dict):
        return [f"ui 必須是設定段（language），收到：{section}"]
    errors = _unknown_keys("ui", section, ("language",))
    if "language" in section and not _allowed_str(section["language"], ALLOWED_LANGUAGES):
        errors.append(f"ui.language 必須是 {sorted(ALLOWED_LANGUAGES)}，收到：{section['language']}")
    return errors


def _validate_modules(section: Any) -> list[str]:
    if not isinstance(section, dict):
        return [f"modules 必須是設定段（零件名: true/false），收到：{section}"]
    errors = _check_keys("modules", section, MODULE_NAMES)
    errors += [
        f"modules.{key} 必須是 true/false，收到：{value}"
        for key, value in section.items()
        if key in MODULE_NAMES and not isinstance(value, bool)
    ]
    return errors


def project_module(project_root: Path | str, name: str) -> Path | None:
    """The project's own copy `.yunstack/modules/<name>.md`, or None when it has none."""
    path = Path(project_root) / PROJECT_MODULES_REL / f"{name}.md"
    if path.is_file():
        return path
    return None


def enabled_modules(cfg: dict[str, Any], project_root: Path | str | None = None) -> list[str]:
    """Module files to read, in MODULE_NAMES order; assumes `modules` is valid.

 The default is `modules/<name>.md` (relative to yunstack); a project copy is given as an
 absolute path, so a Skill that joins the path to <yunstack> still lands on it.
 """
    paths = []
    for name in MODULE_NAMES:
        if not cfg["modules"][name]:
            continue
        own = project_module(project_root, name) if project_root is not None else None
        if own is None:
            paths.append(f"modules/{name}.md")
        else:
            paths.append(own.resolve().as_posix())
    return paths


def module_sha(name: str) -> str:
    """First 12 hex digits of the default module's sha256; line endings count as LF, so a CRLF checkout matches."""
    text = (MODULES_DIR / f"{name}.md").read_text(encoding="utf-8").replace("\r\n", "\n")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def customize_module(project_root: Path | str, name: str) -> Path:
    """Copy the default module to `.yunstack/modules/<name>.md` with a header naming its version; never overwrites."""
    known = next((module for module in MODULE_NAMES if module == name), None)
    if known is None:
        raise ValueError(f"沒有零件 {name}（可用：{', '.join(MODULE_NAMES)}）")
    name = known  # from the fixed list, never the caller's text: the panel passes a request body here
    target = Path(project_root) / PROJECT_MODULES_REL / f"{name}.md"
    if target.exists():
        raise ValueError(f"{target} 已存在，不覆蓋；要重來先自己刪掉或改名")
    text = (MODULES_DIR / f"{name}.md").read_text(encoding="utf-8").replace("\r\n", "\n")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(f"<!-- yunstack-module: {name} sha256={module_sha(name)} -->\n{text}", encoding="utf-8")
    return target


def role_choices(role: dict[str, Any] | list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A role's settings as a list: the single form counts as a list of one."""
    if isinstance(role, list):
        return role
    return [role]


def role_setting(data: dict[str, Any], name: str) -> dict[str, Any] | list[dict[str, Any]]:
    """One role's setting from a valid roles.yaml; a role with a fallback (e.g. retro_writer in older files)
 resolves consistently across every reader."""
    roles = data["roles"]
    if name in roles:
        return roles[name]
    fallback = ROLE_FALLBACKS.get(name)
    if fallback is not None:
        return roles.get(fallback, DEFAULT_ROLE)
    raise KeyError(name)


def primary_role(data: dict[str, Any], name: str) -> dict[str, Any]:
    """The setting a one-dispatch role uses: the first one listed. Assumes valid roles.yaml."""
    return role_choices(role_setting(data, name))[0]


def validate_roles(data: Any) -> list[str]:
    """Validate parsed `.yunstack/roles.yaml`: each role one {engine, model, effort} or a list of them."""
    roles = data.get("roles") if isinstance(data, dict) else None
    if not isinstance(roles, dict):
        return [f"roles.yaml 必須有 roles 設定段（崗位: engine/model/effort），收到：{roles}"]
    errors = [f"roles.{key} 缺少" for key in REQUIRED_ROLE_NAMES if key not in roles]
    errors += [
        f"roles.{key} 不是已知名稱（允許：{', '.join(ROLE_NAMES)}）" for key in roles if key not in ROLE_NAMES
    ]
    for name in ROLE_NAMES:
        if name not in roles:
            continue
        role = roles[name]
        if isinstance(role, list):
            if not role:
                errors.append(f"roles.{name} 的清單至少要有 1 個設定（engine、model、effort）")
            entries = [(f"roles.{name}[{i}]", item) for i, item in enumerate(role)]
        else:
            entries = [(f"roles.{name}", role)]
        for path, item in entries:
            errors += _role_entry_problems(path, item)
    return errors


def _allowed_str(value: Any, allowed: Any) -> bool:
    """A list or dict would raise TypeError on `in` a set; the shape must come back as a validation error."""
    return isinstance(value, str) and value in allowed


def _role_entry_problems(path: str, role: Any) -> list[str]:
    if not isinstance(role, dict):
        return [f"{path} 必須是設定段（engine、model、effort）或這種設定的清單，收到：{role}"]
    errors = []
    if not _allowed_str(role.get("engine"), ALLOWED_ENGINES):
        errors.append(f"{path}.engine 必須是 {sorted(ALLOWED_ENGINES)}，收到：{role.get('engine')}")
    if not _non_empty_str(role.get("model")):
        errors.append(f"{path}.model 必須是非空字串，收到：{role.get('model')}")
    if not _allowed_str(role.get("effort"), ALLOWED_EFFORTS):
        errors.append(f"{path}.effort 必須是 {sorted(ALLOWED_EFFORTS)}，收到：{role.get('effort')}")
    return errors


ROLES_DIAGRAM = (  # (indent, label, role) — which Skill hands work to which role (text diagram)
    ("", "主 session", "coordinator"),
    ("├─ write-spec → ", "寫規格", "spec_writer"),
    ("├─ dispatch → ", "實作", "implementer"),
    ("│  └─ 卡住時問 → ", "顧問", "advisor"),
    ("├─ ship → ", "審查 Standards 軸", "reviewer_standards"),
    ("├─ ship → ", "審查 Spec 軸", "reviewer_spec"),
    ("├─ ship → ", "審查找 bug", "reviewer_bugs"),
    ("├─ ship → ", "審查安全", "reviewer_security"),
    ("├─ ship → ", "審查確認發現", "reviewer_verifier"),
    ("├─ ship → blackbox-test → ", "結果驗收", "blackbox_tester"),
    ("├─ ship → ", "完成告知總覽", "notifier_summary"),
    ("├─ run-experiment → ", "實驗", "experimenter"),
    ("├─ retro → ", "寫複盤報告", "retro_writer"),
    ("└─ retro → ", "複盤掃描", "retro_scanner"),
)


def roles_diagram(data: dict[str, Any]) -> str:
    """Text diagram of the roles in a valid roles.yaml: who hands work to whom, on which engine and model."""
    lines = []
    for prefix, label, name in ROLES_DIAGRAM:
        models = " ＋ ".join(f"{r['engine']} / {r['model']} / {r['effort']}" for r in role_choices(role_setting(data, name)))
        lines.append(f"{prefix}{label}（{name}）  {models}")
    return "\n".join(lines)


ENGINE_CLIS = {"claude": "claude", "antigravity": "agy"}


def _probe_cli_version(cmd: list[str]) -> tuple[int, str, str]:
    resolved = shutil.which(cmd[0]) if cmd else None
    if not resolved:
        return (127, "", f"{cmd[0] if cmd else ''} not found")
    try:
        completed = subprocess.run(
            [resolved, *cmd[1:]], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8
        )
        return (completed.returncode, completed.stdout.strip(), completed.stderr.strip())
    except (OSError, subprocess.TimeoutExpired) as exc:
        return (124, "", str(exc))


def detect_available_engines(
    runner: Callable[[list[str]], tuple[int, str, str]] | None = None,
    engines_dir: Path = ENGINES_DIR,
) -> set[str]:
    """Probe installed engine CLIs from engines/*.yaml using an injectable runner (never calls real CLIs in tests)."""
    probe = runner or _probe_cli_version
    available: set[str] = set()
    # Fixed CLI names, never commands read from files: detection must not run whatever a yaml names.
    for engine, cli in ENGINE_CLIS.items():
        if not (engines_dir / f"{engine}.yaml").is_file():
            continue
        rc, _, _ = probe([cli, "--version"])
        if rc == 0:
            available.add(engine)
    return available


def select_roles_template(available_engines: set[str] | list[str] | tuple[str, ...]) -> str:
    """Pick default roles template: dual-engine when both claude & antigravity exist, else single-engine."""
    engines = set(available_engines)
    if "claude" in engines and "antigravity" in engines:
        return "dual-claude-agy"
    if "antigravity" in engines:
        return "single-antigravity"
    return "single-claude"


def load_roles_template(name: Any, templates_dir: Path = ROLES_TEMPLATES_DIR) -> str:
    """Read and validate one shipped roles.yaml template by fixed allowlist name."""
    known = next((tpl for tpl in ROLES_TEMPLATE_NAMES if tpl == name), None)
    if known is None:
        raise ValueError(f"未知的崗位範本 {name!r}（可選：{', '.join(ROLES_TEMPLATE_NAMES)}）")
    path = templates_dir / f"{known}.yaml"
    if not path.is_file():
        raise FileNotFoundError(f"找不到崗位範本檔：{path}")
    text = path.read_text(encoding="utf-8")
    errors = validate_roles(parse_yaml_text(text))
    if errors:
        raise ValueError(f"崗位範本 {known} 有誤：" + "；".join(errors))
    return text


def init_roles_file(
    project_root: Path | str,
    template: str = "auto",
    runner: Callable[[list[str]], tuple[int, str, str]] | None = None,
    overwrite: bool = False,
) -> tuple[Path, str, bool]:
    """Create `.yunstack/roles.yaml` from a template (auto-selecting by installed CLIs); preserves existing file."""
    root = Path(project_root)
    roles_path = root / ".yunstack" / "roles.yaml"
    if template != "auto" and template not in ROLES_TEMPLATE_NAMES:
        raise ValueError(f"未知的崗位範本 {template!r}（可選：auto, {', '.join(ROLES_TEMPLATE_NAMES)}）")
    if roles_path.exists() and not overwrite:
        return roles_path, "existing", False
    chosen = select_roles_template(detect_available_engines(runner=runner)) if template == "auto" else template
    text = load_roles_template(chosen)
    roles_path.parent.mkdir(parents=True, exist_ok=True)
    roles_path.write_text(text, encoding="utf-8")
    return roles_path, chosen, True


def sandbox_drivers() -> dict[str, list[str]]:
    """Driver name -> feature-file globs, from templates/sandboxes/<driver>/detect.txt.

 A new project type is a new template folder with a detect.txt; nothing here changes.
 """
    drivers = {}
    for detect in sorted(SANDBOXES_DIR.glob("*/detect.txt")):
        lines = (line.strip() for line in detect.read_text(encoding="utf-8").splitlines())
        drivers[detect.parent.name] = [line for line in lines if line and not line.startswith("#")]
    return drivers


def detect_sandbox_drivers(project_root: Path | str) -> dict[str, list[str]]:
    """Drivers whose feature files exist in the project, with the files that matched. Setup asks the user to confirm."""
    root = Path(project_root)
    found = {}
    for driver, globs in sandbox_drivers().items():
        matched = sorted({path.relative_to(root).as_posix() for pattern in globs for path in root.glob(pattern)})
        if matched:
            found[driver] = matched
    return found


def check_complete(project_root: Path | str) -> list[str]:
    """Setup completeness check, dispatch's precondition. Returns what is missing."""
    root = Path(project_root)
    problems = [f"缺 {rel}" for rel in COMPLETE_REQUIRED_FILES if not (root / rel).is_file()]

    platform = None
    skipped_roles = set()
    try:
        cfg = load_workflow_config(project_root=root)
    except (ValueError, FileNotFoundError) as exc:
        problems.append(f".yunstack/workflow.yaml 讀不了：{exc}")
    else:
        platform = (cfg.get("runtime") or {}).get("platform")
        if (cfg.get("review") or {}).get("completion_report") is False:  # ship never sends it
            skipped_roles.add("notifier_summary")
        if not (cfg.get("retro") or {}).get("auto_run", False):  # auto retro off skips retro_writer
            skipped_roles.add("retro_writer")
        problems.extend(validate_config(cfg))
        verification = cfg.get("verification")
        if not isinstance(verification, dict):
            verification = {}
        if not verification.get("checks") and not _non_empty_str(verification.get("no_tests_reason")):
            problems.append(
                "verification.checks 是空的：填入測試指令，或在 verification.no_tests_reason 寫明此專案為何沒有測試"
            )

    roles_file = root / ".yunstack" / "roles.yaml"
    if not roles_file.is_file():
        problems.append("缺 .yunstack/roles.yaml")
    else:
        try:
            roles_data = parse_yaml_text(roles_file.read_text(encoding="utf-8"))
        except ValueError as exc:  # also covers json.JSONDecodeError
            problems.append(f".yunstack/roles.yaml 讀不了：{exc}")
        else:
            roles_errors = validate_roles(roles_data)
            problems.extend(roles_errors)
            if not roles_errors and platform == "subagent":  # Agent tool spawns claude only (platforms/subagent.md)
                for name in ROLE_NAMES:
                    if name in skipped_roles:
                        continue
                    role = role_setting(roles_data, name)
                    engines = sorted({r["engine"] for r in role_choices(role)} - {"claude"})
                    if engines:
                        problems.append(
                            f"runtime.platform 是 subagent，只派得出 claude：roles.{name}.engine 有 {'、'.join(engines)}，"
                            "請在 .yunstack/roles.yaml 改成 claude（或把平台改成 herdr）"
                        )
    return problems


def _reconfigure_utf8() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass


CLI_COMMANDS = ("--list", "--show", "--validate", "--modules", "--roles", "--roles-templates", "--init-roles",
                "--detect-sandbox", "--check-complete")  # plus --preset NAME and --customize NAME, which take a value


def main() -> None:
    _reconfigure_utf8()
    args = sys.argv[1:]
    parsed = parse_or_exit(args, values={"--preset": "preset 名稱", "--customize": "零件名",
                                         "--roles-template": "崗位範本名（auto 或內建範本）"},
                           switches=(*CLI_COMMANDS, "--force"))
    if not args or parsed.help:
        print(__doc__.strip())
        return
    commands = [flag for flag in ("--preset", "--customize", *CLI_COMMANDS)
                if parsed.has(flag) or parsed.value(flag) is not None]
    for flag in ("--roles-template", "--force"):
        if "--init-roles" not in commands and (parsed.has(flag) or parsed.value(flag) is not None):
            print(f"[FAIL] {flag} 只能和 --init-roles 一起用")
            sys.exit(2)
    if len(commands) != 1:
        print(f"[FAIL] 一次只能給一個指令，收到：{'、'.join(commands) or '沒有指令'}（用法見 --help）")
        sys.exit(2)
    command = commands[0]
    takes_folder = command not in ("--list", "--preset", "--roles-templates")
    if len(parsed.positionals) > int(takes_folder):
        extra = parsed.positionals[int(takes_folder):]
        print(f"[FAIL] 多了參數：{' '.join(extra)}（{command} 最多接 {int(takes_folder)} 個位置參數）")
        sys.exit(2)
    folder = Path(parsed.positionals[0]) if parsed.positionals else None
    root = folder or Path.cwd()
    if command == "--list":
        catalog = list_presets()
        print("Stable presets: " + ", ".join(catalog["stable"]))
        print("Beta presets:   " + ", ".join(catalog["beta"]))
        return
    if command == "--preset":
        try:
            cfg = load_preset(parsed.value("--preset"))
        except (FileNotFoundError, ValueError) as exc:
            print(f"[FAIL] {exc}")
            sys.exit(1)
        if cfg.get("maturity") == "beta":
            print(f"! 注意：{cfg['preset']} 目前為 Beta 測試版，歡迎實測後回報調整。", file=sys.stderr)
        print(json.dumps(cfg, ensure_ascii=False, indent=2))
        return
    if command == "--show":
        cfg = load_workflow_config(project_root=root)
        if cfg.get("maturity") == "beta":
            print(f"! 注意：{cfg['preset']} 目前為 Beta 測試版，歡迎實測後回報調整。", file=sys.stderr)
        print(json.dumps(cfg, ensure_ascii=False, indent=2))
        return
    if command == "--validate":
        target = folder or Path.cwd() / ".yunstack" / "workflow.yaml"
        try:
            cfg = load_workflow_config(config_path=target)
        except (FileNotFoundError, ValueError) as exc:
            print(f"[FAIL] {exc}")
            sys.exit(1)
        errors = validate_config(cfg)
        if errors:
            for err in errors:
                print(f"[FAIL] {err}")
            sys.exit(1)
        note = "（Beta 測試版）" if cfg.get("maturity") == "beta" else "（Stable）"
        print(f"[OK] {target} 驗證通過（preset={cfg['preset']} {note}）")
        return
    if command == "--modules":
        cfg = load_workflow_config(project_root=root)
        errors = _validate_modules(cfg.get("modules"))
        if errors:
            for err in errors:
                print(f"[FAIL] {err}")
            sys.exit(1)
        for path in enabled_modules(cfg, root):
            if path.startswith("modules/"):
                print(path)
            else:
                print(f"{path}  # 專案版，取代 modules/{Path(path).name}")
        return
    if command == "--customize":
        try:
            target = customize_module(root, parsed.value("--customize"))
        except ValueError as exc:
            print(f"[FAIL] {exc}")
            sys.exit(1)
        print(f"[OK] 已複製到 {target.relative_to(root).as_posix()}；改這份就好，doctor 會提醒預設版更新")
        return
    if command == "--roles":
        roles_file = root / ".yunstack" / "roles.yaml"
        if not roles_file.is_file():
            print(f"[FAIL] 缺 {roles_file}")
            sys.exit(1)
        data = parse_yaml_text(roles_file.read_text(encoding="utf-8"))
        errors = validate_roles(data)
        if errors:
            for err in errors:
                print(f"[FAIL] {err}")
            sys.exit(1)
        print(roles_diagram(data))
        return
    if command == "--roles-templates":
        print("Roles templates: " + ", ".join(ROLES_TEMPLATE_NAMES))
        return
    if command == "--init-roles":
        try:
            roles_path, chosen, created = init_roles_file(
                root, template=parsed.value("--roles-template") or "auto", overwrite=parsed.has("--force"))
        except (ValueError, FileNotFoundError) as exc:
            print(f"[FAIL] {exc}")
            sys.exit(1)
        if created:
            print(f"[OK] 已套用範本 {chosen} 建立 {roles_path}")
        else:
            print(f"[OK] 保留既有 {roles_path}（要覆寫可加 --force）")
        return
    if command == "--detect-sandbox":
        found = detect_sandbox_drivers(root)
        for driver, files in found.items():
            print(f"{driver}: {', '.join(files)}")
        if not found:
            print("none: 沒有符合的特徵檔")
        return
    problems = check_complete(root)  # --check-complete, the last command
    if problems:
        for problem in problems:
            print(f"[FAIL] {problem}")
        sys.exit(1)
    print(f"[OK] {root} 設定完整，可以派工")


if __name__ == "__main__":
    main()
