"""Cross-platform project bootstrapper for yunstack.

Installs ONLY project-side yunstack config into a target project directory
(`.yunstack/workflow.yaml`, `.claude/settings.json` hook wiring pointing to
`<yunstack>`, and `protect_sync` permissions) without touching `~/.claude/` or
other existing project folders.

Two layers:
 - Default: install yunstack config only, then report missing external tools
 with OS-specific install commands and Level 1 `doctor.py` diagnostics.
 - `--install-tools`: additionally auto-install missing external tools
 (`git`, `herdr`, `gh`, `claude`, `agy`), skipping already-installed tools
 and continuing past individual install failures with manual instructions.

Usage:
 python tools/bootstrap.py [--project <dir>] [--preset <name>] [--install-tools] [--os windows|macos|linux]
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.doctor import _default_runner as doctor_default_runner
from tools.doctor import run_doctor
from tools.git_cmd import detect_default_branch
from tools.protect_sync import sync as sync_protected_paths
from tools.workflow_config import (
    ROLES_TEMPLATE_NAMES,
    init_roles_file,
    list_presets,
    load_preset,
    load_valid_config,
)

YUNSTACK_DIR = Path(__file__).resolve().parent.parent
TEMPLATE_SETTINGS = YUNSTACK_DIR / "templates" / "verification" / "claude-settings.json"
TEMPLATE_AGY_HOOKS = YUNSTACK_DIR / "templates" / "verification" / "agy-hooks.json"
DEFAULT_PRESET = "personal-app"
INSTALLER_ENV = "YUNSTACK_BOOTSTRAP_INSTALLER"

CommandRunner = Callable[[list[str]], tuple[int, str, str]]

_GH_LINUX_APT_CMD = (
    "(type -p curl >/dev/null || (sudo apt-get update && sudo apt-get install -y curl)) "
    "&& curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg "
    "| sudo dd of=/usr/share/keyrings/githubcli-archive-keyring.gpg "
    "&& sudo chmod go+r /usr/share/keyrings/githubcli-archive-keyring.gpg "
    '&& echo "deb [arch=$(dpkg --print-architecture) '
    'signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] '
    'https://cli.github.com/packages stable main" '
    "| sudo tee /etc/apt/sources.list.d/github-cli.list > /dev/null "
    "&& sudo apt-get update && sudo apt-get install -y gh"
)

TOOL_SPECS: tuple[dict[str, Any], ...] = (
    {
        "name": "git",
        "cli": "git",
        "level": 1,
        "summary": "版本控制（Level 1 必備）",
        "install": {
            "windows": {
                "manual": "winget install --id Git.Git -e --source winget --accept-package-agreements --accept-source-agreements",
                "argv": [
                    "winget", "install", "--id", "Git.Git", "-e", "--source", "winget",
                    "--accept-package-agreements", "--accept-source-agreements",
                ],
                "source": "https://git-scm.com/downloads/win",
            },
            "macos": {
                "manual": "brew install git",
                "argv": ["brew", "install", "git"],
                "source": "https://git-scm.com/downloads/mac",
            },
            "linux": {
                "manual": "sudo apt-get update && sudo apt-get install -y git",
                "argv": ["sh", "-c", "sudo apt-get update && sudo apt-get install -y git"],
                "requires": "apt-get",
                "fallback_note": "非 Debian/Ubuntu 請改用發行版套件管理器（例如 sudo dnf install -y git 或 sudo pacman -S git）",
                "source": "https://git-scm.com/downloads/linux",
            },
        },
    },
    {
        "name": "herdr",
        "cli": "hc",
        "level": 2,
        "summary": "Herdr 桌面 App 與非同步多代理平台（Level 2；無 herdr-core 時會一併安裝）",
        "install": {
            "windows": {
                "manual": 'powershell -NoProfile -Command "irm https://releases.herdr.dev/app/install.ps1 | iex"',
                "argv": [
                    "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
                    "irm https://releases.herdr.dev/app/install.ps1 | iex",
                ],
                "source": "https://herdr.dev",
            },
            "macos": {
                "manual": "curl -fsSL https://releases.herdr.dev/app/install.sh | sh",
                "argv": ["sh", "-c", "curl -fsSL https://releases.herdr.dev/app/install.sh | sh"],
                "source": "https://herdr.dev",
            },
            "linux": {
                "manual": "curl -fsSL https://releases.herdr.dev/app/install.sh | sh",
                "argv": ["sh", "-c", "curl -fsSL https://releases.herdr.dev/app/install.sh | sh"],
                "source": "https://herdr.dev",
            },
        },
    },
    {
        "name": "gh",
        "cli": "gh",
        "level": 3,
        "summary": "GitHub CLI（PR 與 CI 自動化，Level 3）",
        "install": {
            "windows": {
                "manual": "winget install --id GitHub.cli -e --source winget --accept-package-agreements --accept-source-agreements",
                "argv": [
                    "winget", "install", "--id", "GitHub.cli", "-e", "--source", "winget",
                    "--accept-package-agreements", "--accept-source-agreements",
                ],
                "source": "https://github.com/cli/cli#installation",
            },
            "macos": {
                "manual": "brew install gh",
                "argv": ["brew", "install", "gh"],
                "source": "https://github.com/cli/cli#installation",
            },
            "linux": {
                "manual": _GH_LINUX_APT_CMD,
                "argv": ["sh", "-c", _GH_LINUX_APT_CMD],
                "requires": "apt-get",
                "fallback_note": "非 Debian/Ubuntu 請參考 https://github.com/cli/cli/blob/trunk/docs/install_linux.md",
                "source": "https://github.com/cli/cli/blob/trunk/docs/install_linux.md",
            },
        },
    },
    {
        "name": "claude",
        "cli": "claude",
        "level": 1,
        "summary": "Claude Code CLI（AI 引擎，至少安裝一個 AI CLI）",
        "install": {
            "windows": {
                "manual": 'powershell -NoProfile -Command "irm https://claude.ai/install.ps1 | iex"',
                "argv": [
                    "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
                    "irm https://claude.ai/install.ps1 | iex",
                ],
                "source": "https://code.claude.com/docs/en/setup",
            },
            "macos": {
                "manual": "curl -fsSL https://claude.ai/install.sh | bash",
                "argv": ["bash", "-c", "curl -fsSL https://claude.ai/install.sh | bash"],
                "source": "https://code.claude.com/docs/en/setup",
            },
            "linux": {
                "manual": "curl -fsSL https://claude.ai/install.sh | bash",
                "argv": ["bash", "-c", "curl -fsSL https://claude.ai/install.sh | bash"],
                "source": "https://code.claude.com/docs/en/setup",
            },
        },
    },
    {
        "name": "agy",
        "cli": "agy",
        "level": 1,
        "summary": "Google Antigravity CLI（AI 引擎，雙引擎派工用）",
        "install": {
            "windows": {
                "manual": 'powershell -NoProfile -Command "irm https://antigravity.google/cli/install.ps1 | iex"',
                "argv": [
                    "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
                    "irm https://antigravity.google/cli/install.ps1 | iex",
                ],
                "source": "https://antigravity.google/cli",
            },
            "macos": {
                "manual": "curl -fsSL https://antigravity.google/cli/install.sh | bash",
                "argv": ["bash", "-c", "curl -fsSL https://antigravity.google/cli/install.sh | bash"],
                "source": "https://antigravity.google/cli",
            },
            "linux": {
                "manual": "curl -fsSL https://antigravity.google/cli/install.sh | bash",
                "argv": ["bash", "-c", "curl -fsSL https://antigravity.google/cli/install.sh | bash"],
                "source": "https://antigravity.google/cli",
            },
        },
    },
)

KNOWN_HOOK_SCRIPTS = ("safety_guard.py", "protect_watch.py", "stop_checks.py")


def detect_os() -> str:
    sys_name = platform.system().lower()
    if sys_name.startswith("win"):
        return "windows"
    if sys_name == "darwin":
        return "macos"
    return "linux"


def _read_json_object(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"{path} 不是合法的 JSON（{exc}），沒有改它；修好後重跑") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path} 最外層不是 JSON 物件，沒有改它")
    return data


def _script_markers(command: str) -> set[str]:
    return {name for name in KNOWN_HOOK_SCRIPTS if name in command}


def _existing_event_markers(groups: list[Any]) -> set[str]:
    markers: set[str] = set()
    for group in groups:
        if not isinstance(group, dict):
            continue
        for hook in group.get("hooks") or []:
            if isinstance(hook, dict) and isinstance(hook.get("command"), str):
                markers.update(_script_markers(hook["command"]))
    return markers


def _merge_hooks(existing: dict[str, Any], yunstack_dir: Path) -> tuple[dict[str, Any], bool]:
    raw_template = TEMPLATE_SETTINGS.read_text(encoding="utf-8")
    rendered = raw_template.replace("<yunstack>", yunstack_dir.resolve().as_posix())
    template_hooks = json.loads(rendered).get("hooks") or {}

    after = json.loads(json.dumps(existing))
    hooks = after.get("hooks")
    if hooks is None:
        hooks = {}
    elif not isinstance(hooks, dict):
        raise ValueError(".claude/settings.json 的 hooks 欄位不是物件，沒有改它")

    changed = False
    for event_name, tpl_groups in template_hooks.items():
        current_groups = hooks.get(event_name)
        if current_groups is None:
            current_groups = []
        elif not isinstance(current_groups, list):
            raise ValueError(f".claude/settings.json 的 hooks.{event_name} 不是清單，沒有改它")
        present = _existing_event_markers(current_groups)
        for group in tpl_groups:
            needed_hooks = [
                h for h in group.get("hooks") or []
                if not (_script_markers(str(h.get("command", ""))) & present)
            ]
            if not needed_hooks:
                continue
            new_group = {k: v for k, v in group.items() if k != "hooks"}
            new_group["hooks"] = needed_hooks
            current_groups.append(new_group)
            for h in needed_hooks:
                present.update(_script_markers(str(h.get("command", ""))))
            changed = True
        hooks[event_name] = current_groups

    if changed or "hooks" not in after:
        after["hooks"] = hooks
    return after, changed


def _merge_agy_hooks(existing: dict[str, Any], yunstack_dir: Path) -> tuple[dict[str, Any], bool]:
    """Add the yunstack agy hooks (hooks/agy_adapter.py) unless some hook already runs the adapter."""
    if "agy_adapter.py" in json.dumps(existing):
        return existing, False
    rendered = TEMPLATE_AGY_HOOKS.read_text(encoding="utf-8").replace("<yunstack>", yunstack_dir.resolve().as_posix())
    after = dict(existing)
    for name, spec in json.loads(rendered).items():
        key, n = name, 2
        while key in after:  # keep a hook the user already named this way
            key, n = f"{name}-{n}", n + 1
        after[key] = spec
    return after, True


def install_yunstack_config(
    project_root: Path,
    preset: str = DEFAULT_PRESET,
    yunstack_dir: Path = YUNSTACK_DIR,
    runner: CommandRunner = doctor_default_runner,
    roles_template: str = "auto",
) -> list[str]:
    """Write `.yunstack/workflow.yaml` and `.yunstack/roles.yaml` (if absent), wire hooks into `.claude/settings.json`, sync protected paths."""
    if project_root.exists() and not project_root.is_dir():
        raise ValueError(f"目標路徑不是資料夾：{project_root}")

    if roles_template != "auto" and roles_template not in ROLES_TEMPLATE_NAMES:
        raise ValueError(f"未知的崗位範本「{roles_template}」（可選：auto, {', '.join(ROLES_TEMPLATE_NAMES)}）")

    try:
        preset_cfg = load_preset(preset)
    except (FileNotFoundError, ValueError) as exc:
        tiers = list_presets()
        valid = ", ".join(tiers.get("stable", []) + tiers.get("beta", []) + tiers.get("user", []))
        raise ValueError(f"未知的 preset「{preset}」（可選：{valid}）：{exc}") from exc

    wf_existing = project_root / ".yunstack" / "workflow.yaml"
    if wf_existing.is_file():  # check the project's own config before writing anything, so a bad one leaves no half-done setup
        try:
            load_valid_config(project_root=project_root)
        except (FileNotFoundError, ValueError) as exc:
            raise ValueError(f"既有設定 {wf_existing} 有誤，先修正再跑：{exc}") from exc

    settings_path = project_root / ".claude" / "settings.json"
    existing_settings = _read_json_object(settings_path)
    merged_settings, hooks_changed = _merge_hooks(existing_settings, yunstack_dir)
    agy_path = project_root / ".agents" / "hooks.json"
    merged_agy, agy_changed = _merge_agy_hooks(_read_json_object(agy_path), yunstack_dir)

    project_root.mkdir(parents=True, exist_ok=True)
    notes: list[str] = []

    wf_path = project_root / ".yunstack" / "workflow.yaml"
    if wf_path.exists():
        notes.append(f"保留既有設定：{wf_path}")
    else:
        wf_path.parent.mkdir(parents=True, exist_ok=True)
        detected_branch = detect_default_branch(project_root)
        preset_main = (preset_cfg.get("git") or {}).get("main_branch")
        wf_lines = [
            "# yunstack 專案設定（由 bootstrap 建立；可用 setup Skill 或 settings_panel.py 調整）",
            f"preset: {preset}",
        ]
        branch_note = ""
        if detected_branch and detected_branch != preset_main:
            wf_lines.extend(["git:", f"  main_branch: {json.dumps(detected_branch, ensure_ascii=False)}"])
            branch_note = f"，git.main_branch={detected_branch}"
        wf_path.write_text("\n".join(wf_lines) + "\n", encoding="utf-8")
        notes.append(f"已建立：{wf_path}（preset={preset}{branch_note}）")

    roles_path, chosen_roles, roles_created = init_roles_file(project_root, template=roles_template, runner=runner)
    if roles_created:
        notes.append(f"已建立：{roles_path}（範本={chosen_roles}）")
    else:
        notes.append(f"保留既有崗位設定：{roles_path}")

    if hooks_changed or not settings_path.exists():
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(
            json.dumps(merged_settings, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        notes.append(f"已接線 hooks：{settings_path}（指向 {yunstack_dir.resolve().as_posix()}）")
    else:
        notes.append(f"hooks 已接線，未重複寫入：{settings_path}")

    if agy_changed:
        agy_path.parent.mkdir(parents=True, exist_ok=True)
        agy_path.write_text(json.dumps(merged_agy, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        notes.append(f"已接線 agy hooks：{agy_path}（指向 {yunstack_dir.resolve().as_posix()}）")
    else:
        notes.append(f"agy hooks 已接線，未重複寫入：{agy_path}")

    if sync_protected_paths(project_root):
        notes.append(f"已同步受保護路徑規則：{settings_path}")
    return notes


def probe_external_tools(runner: CommandRunner = doctor_default_runner) -> dict[str, dict[str, Any]]:
    """Probe availability of the five external tools (`git`, `herdr`, `gh`, `claude`, `agy`)."""
    status: dict[str, dict[str, Any]] = {}
    for spec in TOOL_SPECS:
        rc, out, _ = runner([spec["cli"], "--version"])
        status[spec["name"]] = {
            "spec": spec,
            "installed": rc == 0,
            "version": out.splitlines()[0] if rc == 0 and out else "",
        }
    return status


def _run_install_command(spec: dict[str, Any], target_os: str) -> tuple[bool, str]:
    info = spec["install"][target_os]
    manual = info["manual"]
    override = os.environ.get(INSTALLER_ENV, "").strip()
    if override:
        override_path = Path(override)
        if override_path.suffix.lower() == ".py":
            cmd_argv = [sys.executable, str(override_path), spec["name"], target_os, manual]
        else:
            cmd_argv = [shutil.which(override) or override, spec["name"], target_os, manual]
        try:
            proc = subprocess.run(
                cmd_argv,
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
            )
        except OSError as exc:
            return False, f"無法執行安裝器 {override}：{exc}"
        except subprocess.TimeoutExpired:
            return False, f"安裝器 {override} 逾時"
        if proc.returncode == 0:
            return True, proc.stdout.strip()
        detail = (proc.stderr or proc.stdout).strip() or f"結束碼 {proc.returncode}"
        return False, detail

    required_bin = info.get("requires")
    if required_bin and not shutil.which(required_bin):
        note = info.get("fallback_note") or f"找不到 {required_bin}"
        return False, f"找不到 {required_bin}（{note}）"

    argv = info["argv"]
    resolved = shutil.which(argv[0])
    if not resolved:
        return False, f"找不到安裝所需指令：{argv[0]}"
    try:
        proc = subprocess.run(
            [resolved, *argv[1:]],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
        )
    except OSError as exc:
        return False, f"執行安裝指令失敗：{exc}"
    except subprocess.TimeoutExpired:
        return False, "安裝指令逾時"
    if proc.returncode == 0:
        return True, proc.stdout.strip()
    detail = (proc.stderr or proc.stdout).strip().splitlines()
    return False, detail[-1] if detail else f"結束碼 {proc.returncode}"


def install_missing_tools(
    target_os: str,
    runner: CommandRunner = doctor_default_runner,
) -> dict[str, list[dict[str, str]]]:
    """Install missing external tools one by one; skip installed ones and never abort on a single failure."""
    probed = probe_external_tools(runner=runner)
    skipped: list[dict[str, str]] = []
    installed: list[dict[str, str]] = []
    failed: list[dict[str, str]] = []

    for spec in TOOL_SPECS:
        name = spec["name"]
        entry = probed[name]
        manual = spec["install"][target_os]["manual"]
        if entry["installed"]:
            skipped.append({"name": name, "cli": spec["cli"], "version": entry["version"]})
            continue
        ok, detail = _run_install_command(spec, target_os)
        if ok:
            installed.append({"name": name, "cli": spec["cli"], "detail": detail})
        else:
            failed.append({"name": name, "cli": spec["cli"], "reason": detail, "manual": manual})
    return {"skipped": skipped, "installed": installed, "failed": failed}


def _reconfigure_utf8() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except AttributeError:
        pass


def main(argv: list[str] | None = None) -> int:
    _reconfigure_utf8()
    parser = argparse.ArgumentParser(
        description="yunstack 一鍵安裝：只在專案寫設定與 hook 接線（指向 <yunstack>），不修改 ~/.claude/。",
    )
    parser.add_argument("target", nargs="?", help="目標專案資料夾（與 --project 同義，預設目前資料夾）")
    parser.add_argument("--project", help="目標專案資料夾（預設目前資料夾）")
    parser.add_argument("--preset", default=DEFAULT_PRESET, help=f"初始 preset（預設：{DEFAULT_PRESET}）")
    parser.add_argument(
        "--roles-template",
        default="auto",
        choices=("auto", *ROLES_TEMPLATE_NAMES),
        help="崗位設定範本（預設 auto：依本機 claude／agy 自動選雙引擎或單引擎）",
    )
    parser.add_argument(
        "--install-tools",
        action="store_true",
        help="全裝模式：自動安裝缺少的外部工具（git、herdr、gh、claude、agy）；已裝的不重裝",
    )
    parser.add_argument(
        "--os",
        dest="target_os",
        choices=("windows", "macos", "linux"),
        default=None,
        help="指定目標作業系統（預設自動偵測）",
    )
    args = parser.parse_args(argv)

    project = Path(args.project or args.target or ".").resolve()
    target_os = args.target_os or detect_os()
    yunstack_posix = YUNSTACK_DIR.resolve().as_posix()

    print(f"=== yunstack bootstrap（{target_os}）===")
    print(f"yunstack 路徑（<yunstack>）：{yunstack_posix}")
    print(f"目標專案：{project}")

    try:
        notes = install_yunstack_config(project, preset=args.preset, roles_template=args.roles_template)
    except ValueError as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 1
    for line in notes:
        print(f"  [OK] {line}")

    had_install_failure = False
    if args.install_tools:
        print("\n=== 外部工具自動安裝（全裝模式）===")
        result = install_missing_tools(target_os)
        for item in result["skipped"]:
            ver = f"（{item['version']}）" if item["version"] else ""
            print(f"  [SKIP] {item['name']} ({item['cli']}) 已安裝{ver}，不重裝")
        for item in result["installed"]:
            print(f"  [OK  ] {item['name']} ({item['cli']}) 已執行安裝")
        if result["installed"]:
            print("  [NOTE] 若剛安裝完的工具還沒出現在下方健檢結果，請重開終端機刷新 PATH 後再跑 doctor.py")
        for item in result["failed"]:
            had_install_failure = True
            print(f"  [FAIL] {item['name']} ({item['cli']}) 安裝失敗：{item['reason']}")
            print(f"         手動安裝指令：{item['manual']}")

    print("\n=== 環境健檢（doctor.py --level 1）===")
    doc_l1 = run_doctor(project_root=project, level=1)
    for item in doc_l1["checks"]:
        print(f"  [{item['status']:4}] {item['id']:18} {item['summary']}")
        if item["fix"]:
            print(f"         -> 建議：{item['fix']}")
    print(
        f"Level 1 合計：OK {doc_l1['ok_count']}｜WARN {doc_l1['warn_count']}｜FAIL {doc_l1['fail_count']}"
    )

    skill_checks = [c for c in doc_l1["checks"] if c["id"].startswith("skill-")]
    if skill_checks:
        print("\n=== Skill／plugin 載入檢查 ===")
        for item in skill_checks:
            print(f"  [{item['status']:4}] {item['id']:18} {item['summary']}")
            if item["fix"]:
                print(f"         -> 建議：{item['fix']}")

    probed = probe_external_tools()
    missing_tools = [probed[spec["name"]]["spec"] for spec in TOOL_SPECS if not probed[spec["name"]]["installed"]]
    if missing_tools:
        print(f"\n=== 缺少的外部工具與安裝指令（{target_os}）===")
        for spec in missing_tools:
            info = spec["install"][target_os]
            print(f"  - {spec['name']}（指令：{spec['cli']}｜{spec['summary']}）")
            print(f"    安裝指令：{info['manual']}")
            if info.get("fallback_note"):
                print(f"    備註：{info['fallback_note']}")
    else:
        print("\n=== 外部工具檢查 ===")
        print("  [OK] 全部 5 項外部工具（git、herdr、gh、claude、agy）均已就緒")

    print("\n=== 下一步 ===")
    print(f'  1. 把 yunstack 裝成 Claude Code plugin（裝一次，之後每次開都在）：claude plugin marketplace add "{yunstack_posix}"，再執行 claude plugin install yunstack@yunstack；裝完重開 Claude Code')
    print(f'     Antigravity：agy plugin install "{yunstack_posix}"（會自動轉成 agy 格式；git pull 更新後重跑一次）')
    print(f'  2. 執行設定面板完成專案設定：python "{yunstack_posix}/tools/settings_panel.py" --setup')
    print("  3. 或在 AI CLI 中執行 setup Skill 產生 AGENTS.md、CLAUDE.md、roles.yaml 與 constitution.md")
    return 1 if had_install_failure else 0


if __name__ == "__main__":
    sys.exit(main())
