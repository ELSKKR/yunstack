"""Cross-platform environment diagnostics for yunstack (Level 1 / 2 / 3).

Usage:
 python tools/doctor.py [--level 1|2|3] [--project <dir>] [--json]
"""
from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Mapping

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.platform_ctl import parse_herdr_machines
from tools.protect_sync import drift
from tools.run_checks import fast_checks
from tools.workflow_config import (
    ENGINES_DIR,
    MODULE_HEADER_RE,
    MODULE_NAMES,
    MODULES_DIR,
    PROJECT_MODULES_REL,
    load_workflow_config,
    module_sha,
    parse_yaml_text,
    safety_rules,
    validate_config,
)

CommandRunner = Callable[[list[str]], tuple[int, str, str]]

HERDR_APP_INSTALL_CMD = {
    "windows": 'powershell -NoProfile -Command "irm https://releases.herdr.dev/app/install.ps1 | iex"',
    "macos": "curl -fsSL https://releases.herdr.dev/app/install.sh | sh",
    "linux": "curl -fsSL https://releases.herdr.dev/app/install.sh | sh",
}


def _detect_os_key() -> str:
    sys_name = platform.system().lower()
    if sys_name.startswith("win"):
        return "windows"
    if sys_name == "darwin":
        return "macos"
    return "linux"


def detect_herdr_app(
    target_os: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    app_dirs: tuple[Path, ...] | None = None,
) -> str | None:
    """Detect whether the Herdr desktop app is installed locally without launching it."""
    os_key = target_os or _detect_os_key()
    env_map = os.environ if env is None else env
    user_home = Path.home() if home is None else home

    found = which("herdr-app")
    if found:
        return found

    candidates: list[Path] = []
    if os_key == "windows":
        local_app = env_map.get("LOCALAPPDATA")
        if local_app:
            candidates.append(Path(local_app) / "Programs" / "herdr-app" / "herdr-app.exe")
        candidates.append(user_home / "AppData" / "Local" / "Programs" / "herdr-app" / "herdr-app.exe")
    elif os_key == "macos":
        roots = (Path("/Applications"),) if app_dirs is None else app_dirs
        candidates.extend(root / "Herdr.app" for root in roots)
        candidates.append(user_home / "Applications" / "Herdr.app")
    else:
        candidates.append(user_home / ".local" / "bin" / "herdr-app")
        candidates.append(user_home / ".local" / "share" / "herdr-app")

    for path in candidates:
        if path.exists():
            return str(path)
    return None


def _default_runner(cmd: list[str]) -> tuple[int, str, str]:
    resolved = shutil.which(cmd[0]) if cmd else None
    argv = [resolved, *cmd[1:]] if resolved else cmd
    try:
        completed = subprocess.run(
            argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8
        )
        return (completed.returncode, completed.stdout.strip(), completed.stderr.strip())
    except FileNotFoundError:
        return (127, "", f"{cmd[0]} not found")
    except subprocess.TimeoutExpired:
        return (124, "", f"{cmd[0]} timed out")


def _record(check_id: str, status: str, summary: str, fix: str = "") -> dict[str, str]:
    return {"id": check_id, "status": status, "summary": summary, "fix": fix}


def _verification_wiring(root: Path, settings: dict) -> list[dict[str, str]]:
    """Is the verification section actually connected: checks filled, Stop hook wired?"""
    found: list[dict[str, str]] = []
    if settings.get("stop_hook"):
        if settings.get("checks"):
            found.append(_record("verification-checks", "OK", f"verification.checks 共 {len(settings['checks'])} 條"))
        else:
            found.append(_record(
                "verification-checks", "WARN", "verification.checks 是空的，Stop hook 不會擋任何東西",
                "在 .yunstack/workflow.yaml 的 verification.checks 填入測試指令",
            ))
        claude_settings = root / ".claude" / "settings.json"
        if claude_settings.exists() and "stop_checks.py" in claude_settings.read_text(encoding="utf-8"):
            found.append(_record("stop-hook", "OK", ".claude/settings.json 已掛 Stop hook"))
            found += _stop_hook_timeout(claude_settings, settings)
        else:
            found.append(_record(
                "stop-hook", "WARN", ".claude/settings.json 沒有掛 Stop hook（stop_checks.py）",
                "照 templates/verification/claude-settings.json 加進 .claude/settings.json",
            ))
    return found


def _stop_hook_timeout(claude_settings: Path, settings: dict) -> list[dict[str, str]]:
    """the Stop hook's timeout covers every check it runs (slow_checks excluded) to check_timeout_seconds."""
    need = settings.get("check_timeout_seconds", 0) * len(fast_checks(settings))
    try:
        groups = json.loads(claude_settings.read_text(encoding="utf-8"))["hooks"]["Stop"]
        timeouts = [h.get("timeout") for g in groups for h in g["hooks"] if "stop_checks.py" in h.get("command", "")]
    except (ValueError, KeyError, TypeError, AttributeError):
        timeouts = []
    have = timeouts[0] if timeouts else None
    if isinstance(have, (int, float)) and have >= need:
        return [_record("stop-hook-timeout", "OK", f"Stop hook timeout {have} 秒 ≥ checks 全部跑到上限的 {need:g} 秒")]
    return [_record(
        "stop-hook-timeout", "WARN",
        f"Stop hook timeout 是 {have} 秒，checks 全部跑到上限要 {need:g} 秒，hook 可能先被停掉、看不到是哪條卡住",
        f".claude/settings.json 的 Stop hook timeout 改成至少 {need:g}（verification.check_timeout_seconds × 不在 slow_checks 的 checks 條數）",
    )]


def _engine_clis(engines_dir: Path) -> dict[str, str]:
    """Engine name -> its CLI program, from engines/<name>.yaml: a new engine file is all doctor needs."""
    clis = {}
    for path in sorted(engines_dir.glob("*.yaml")):
        command = parse_yaml_text(path.read_text(encoding="utf-8")).get("command") or []
        if command:
            clis[path.stem] = str(command[0])
    return clis


def _safety_wiring(root: Path, safety: dict) -> list[dict[str, str]]:
    """With any safety_hooks rule on in any mode, or a custom rule, is hooks/safety_guard.py wired as a PreToolUse hook?"""
    on = any(action != "off" for modes in safety_rules(safety).values() for action in modes.values())
    if not on and not safety.get("custom"):
        return []
    claude_settings = root / ".claude" / "settings.json"
    text = claude_settings.read_text(encoding="utf-8") if claude_settings.exists() else ""
    if "PreToolUse" in text and "safety_guard.py" in text:
        return [_record("safety-hook", "OK", ".claude/settings.json 已掛 Safety hook")]
    return [_record(
        "safety-hook", "WARN", ".claude/settings.json 沒有掛 Safety hook（safety_guard.py），safety_hooks 的開關不會生效",
        "照 templates/verification/claude-settings.json 把 PreToolUse 段加進 .claude/settings.json",
    )]


def _protect_wiring(root: Path, safety: dict) -> list[dict[str, str]]:
    """protected_paths beyond shell text: native Edit rules in step (tools/protect_sync.py), protect_watch.py wired."""
    try:
        lines = drift(root)
    except ValueError as exc:
        lines = [str(exc)]
    sync_cmd = "python <yunstack>/tools/protect_sync.py --project ."
    found = [_record("protected-deny", "OK", ".claude/settings.json 的 Edit 規則和 protected_paths 一致") if not lines
             else _record("protected-deny", "WARN", "；".join(lines), f"執行 {sync_cmd}（只改它自己加的規則）")]
    if all(action == "off" for action in safety_rules(safety)["protected_paths"].values()):
        return found
    claude_settings = root / ".claude" / "settings.json"
    text = claude_settings.read_text(encoding="utf-8") if claude_settings.exists() else ""
    if "PostToolUse" in text and "protect_watch.py" in text:
        return found + [_record("protect-watch", "OK", ".claude/settings.json 已掛 protect_watch.py")]
    return found + [_record(
        "protect-watch", "WARN", ".claude/settings.json 沒有掛 protect_watch.py，腳本改受保護的檔不會被發現",
        "照 templates/verification/claude-settings.json 把 protect_watch.py 加進 PreToolUse 與 PostToolUse 段",
    )]


def _module_copies(root: Path) -> list[dict[str, str]]:
    """is each project copy in .yunstack/modules/ made from the current default? Reminds only, never FAIL."""
    found = []
    for path in sorted((root / PROJECT_MODULES_REL).glob("*.md")):
        name = path.stem
        check_id = f"module-{name}"
        rel = (PROJECT_MODULES_REL / path.name).as_posix()
        if name not in MODULE_NAMES:
            found.append(_record(check_id, "WARN", f"{rel} 不是已知零件，不會被讀", f"檔名改成其中之一：{', '.join(MODULE_NAMES)}"))
            continue
        lines = path.read_text(encoding="utf-8").splitlines()
        header = MODULE_HEADER_RE.match(lines[0]) if lines else None
        diff = f"git diff --no-index {(MODULES_DIR / path.name).as_posix()} {rel}"
        if header is None:
            found.append(_record(
                check_id, "WARN", f"{name} 的專案版沒有 yunstack-module 檔頭，無法判斷是否過期",
                f"對照預設版：{diff}；跟上後在第一行補檔頭 <!-- yunstack-module: {name} sha256={module_sha(name)} -->",
            ))
        elif header.group(2) != module_sha(name):
            found.append(_record(
                check_id, "WARN", f"{name} 的預設版有更新，你的專案版沒跟上",
                f"看差異：{diff}；跟上後把檔頭的 sha256 改成 {module_sha(name)}",
            ))
        else:
            found.append(_record(check_id, "OK", f"{name} 用專案版（{rel}），和目前預設版同一版"))
    return found


def _skill_plugin_checks(
    installed_engines: set[str],
    runner: CommandRunner,
    home: Path | None = None,
    yunstack_dir: Path | None = None,
) -> list[dict[str, str]]:
    """Verify yunstack Skill/plugin is actually loaded in installed Claude Code and Antigravity CLIs."""
    user_home = Path.home() if home is None else home
    ys_posix = (yunstack_dir or Path(__file__).resolve().parent.parent).resolve().as_posix()
    found: list[dict[str, str]] = []

    if "claude" in installed_engines:
        rc, out, _ = runner(["claude", "plugin", "list"])
        loaded = rc == 0 and "yunstack" in out.lower()
        if not loaded and rc != 0:
            installed_json = user_home / ".claude" / "plugins" / "installed_plugins.json"
            if installed_json.is_file():
                try:
                    loaded = "yunstack" in installed_json.read_text(encoding="utf-8", errors="replace").lower()
                except OSError:
                    loaded = False
        if loaded:
            found.append(_record("skill-claude", "OK", "Claude Code 已載入 yunstack Skill／plugin"))
        else:
            found.append(
                _record(
                    "skill-claude",
                    "WARN",
                    "Claude Code 尚未載入 yunstack Skill／plugin（僅有 .claude/settings.json 的 hook 接線不算已載入 Skill）",
                    f'執行 claude plugin marketplace add "{ys_posix}" 再執行 claude plugin install yunstack@yunstack，裝完重開 Claude Code',
                )
            )

    if "antigravity" in installed_engines:
        rc, out, _ = runner(["agy", "plugin", "list"])
        loaded = rc == 0 and "yunstack" in out.lower()
        if not loaded and rc != 0:
            agy_plugin = user_home / ".gemini" / "antigravity-cli" / "plugins" / "yunstack"
            loaded = agy_plugin.exists()
        if loaded:
            found.append(_record("skill-antigravity", "OK", "Antigravity 已載入 yunstack Skill／plugin"))
        else:
            found.append(
                _record(
                    "skill-antigravity",
                    "WARN",
                    "Antigravity 尚未載入 yunstack Skill／plugin",
                    f'執行 agy plugin install "{ys_posix}"，裝完重開 Antigravity（git pull 更新後重跑一次）',
                )
            )

    return found


def run_doctor(
    project_root: Path | str | None = None,
    level: int = 1,
    runner: CommandRunner = _default_runner,
    engines_dir: Path = ENGINES_DIR,
    herdr_app_detector: Callable[[], str | None] | None = None,
    target_os: str | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """Run tiered diagnostics (Level 1 MVP / Level 2 Herdr / Level 3 Dual-Engine)."""
    root = Path(project_root) if project_root else Path.cwd()
    checks: list[dict[str, str]] = []

    # Level 1: Python >= 3.10
    py_ver = sys.version_info
    if (py_ver.major, py_ver.minor) >= (3, 10):
        checks.append(_record("python", "OK", f"Python {py_ver.major}.{py_ver.minor}.{py_ver.micro}"))
    else:
        checks.append(
            _record(
                "python",
                "FAIL",
                f"Python 版本過舊：{py_ver.major}.{py_ver.minor}",
                "安裝 Python 3.10 以上版本",
            )
        )

    # Level 1: Git
    rc, out, _ = runner(["git", "--version"])
    if rc == 0:
        checks.append(_record("git", "OK", out.splitlines()[0] if out else "git available"))
    else:
        checks.append(_record("git", "FAIL", "找不到 git", "安裝 Git 並確認加入 PATH"))

    # Level 1: at least one engine CLI, one per engines/<name>.yaml
    clis = _engine_clis(engines_dir)
    found_clis: list[str] = []
    installed_engines: set[str] = set()
    missing: list[str] = []
    for name, program in clis.items():
        rc, out, _ = runner([program, "--version"])
        if rc == 0:
            installed_engines.add(name)
            found_clis.append(f"{name} ({out.splitlines()[0] if out else 'ok'})")
        else:
            missing.append(f"{name}（{program}）")
    if found_clis:
        checks.append(_record("ai-cli", "OK", "偵測到 AI CLI：" + ", ".join(found_clis)))
    else:
        checks.append(
            _record(
                "ai-cli",
                "FAIL",
                "找不到任何引擎的 CLI：" + "、".join(missing),
                "至少安裝其中一個並登入（引擎清單在 engines/*.yaml）",
            )
        )
    checks.extend(_skill_plugin_checks(installed_engines, runner=runner, home=home))

    # Level 1: Project AGENTS.md & CLAUDE.md
    agents_file = root / "AGENTS.md"
    claude_file = root / "CLAUDE.md"
    if agents_file.exists():
        checks.append(_record("agents-md", "OK", f"已找到 {agents_file.name}"))
    else:
        checks.append(
            _record(
                "agents-md",
                "WARN",
                f"專案根目錄缺少 AGENTS.md（{root}）",
                "執行 setup Skill 產生 AGENTS.md",
            )
        )
    if claude_file.exists():
        checks.append(_record("claude-md", "OK", f"已找到 {claude_file.name}"))
    else:
        checks.append(
            _record(
                "claude-md",
                "WARN",
                "缺少 CLAUDE.md（建議放一行 @AGENTS.md）",
                "建立 CLAUDE.md 並寫入 @AGENTS.md",
            )
        )

    # Level 1: workflow.yaml validation
    wf_path = root / ".yunstack" / "workflow.yaml"
    if wf_path.exists():
        try:
            cfg = load_workflow_config(config_path=wf_path)
            errs = validate_config(cfg)
            if errs:
                checks.append(
                    _record(
                        "workflow-yaml",
                        "FAIL",
                        "workflow.yaml 驗證失敗：" + "；".join(errs),
                        "修正 .yunstack/workflow.yaml 後重跑 doctor.py",
                    )
                )
            else:
                checks.append(
                    _record(
                        "workflow-yaml",
                        "OK",
                        f".yunstack/workflow.yaml 有效（preset={cfg['preset']}）",
                    )
                )
                checks.extend(_verification_wiring(root, cfg.get("verification", {})))
                checks.extend(_safety_wiring(root, cfg.get("safety_hooks", {})))
                checks.extend(_protect_wiring(root, cfg.get("safety_hooks", {})))
        except Exception as exc:
            checks.append(
                _record(
                    "workflow-yaml",
                    "FAIL",
                    f"無法解析 workflow.yaml：{exc}",
                    "檢查 YAML 縮排與鍵名",
                )
            )
    else:
        checks.append(
            _record(
                "workflow-yaml",
                "WARN",
                "尚未建立 .yunstack/workflow.yaml（將套用預設 preset）",
                "複製 presets/*.yaml 到 .yunstack/workflow.yaml 或執行 /yunstack:setup",
            )
        )

    # Level 1: project copies of modules
    checks.extend(_module_copies(root))

    # Herdr desktop app check (advisory WARN when absent, never FAIL)
    os_key = target_os or _detect_os_key()
    app_path = herdr_app_detector() if herdr_app_detector is not None else detect_herdr_app(target_os=os_key)
    if app_path:
        checks.append(_record("herdr-app", "OK", f"已安裝 Herdr 桌面 App（{app_path}）"))
    else:
        install_cmd = HERDR_APP_INSTALL_CMD.get(os_key, HERDR_APP_INSTALL_CMD["linux"])
        checks.append(
            _record(
                "herdr-app",
                "WARN",
                "尚未安裝 Herdr 桌面 App（會一併安裝 herdr-core）",
                f"執行官方安裝指令：{install_cmd}",
            )
        )

    # Level 2: Herdr CLI + registered machines
    if level >= 2:
        hc_rc, hc_out, _ = runner(["hc", "--version"])
        if hc_rc == 0:
            checks.append(_record("herdr-cli", "OK", hc_out.splitlines()[0] if hc_out else "hc available"))
            m_rc, m_out, m_err = runner(["hc", "machine", "ls", "--json"])
            if m_rc != 0:
                m_rc, m_out, m_err = runner(["hc", "machine", "ls"])
            if m_rc == 0:
                machines = parse_herdr_machines(m_out)
                summary = (
                    "已註冊 herdr 機器：" + "、".join(machines)
                    if machines
                    else "已註冊 herdr 機器：（無遠端機器，僅本機）"
                )
                checks.append(_record("herdr-machines", "OK", summary))
            else:
                checks.append(
                    _record(
                        "herdr-machines",
                        "WARN",
                        f"查不到 herdr 已註冊機器清單（{m_err or f'結束碼 {m_rc}'}）",
                        "確認 herdr 背景服務已啟動後再跑 hc machine ls",
                    )
                )
        else:
            checks.append(
                _record(
                    "herdr-cli",
                    "FAIL",
                    "Level 2 需要 Herdr (hc)，但找不到 hc 指令",
                    "安裝 herdr-core 並確認 hc 在 PATH 中，或先以 --level 1 使用",
                )
            )

    # Level 3: Dual-engine + GitHub CLI
    if level >= 3:
        if not missing:
            checks.append(_record("dual-engine", "OK", "engines/ 列的引擎 CLI 都就緒：" + "、".join(clis)))
        else:
            checks.append(
                _record(
                    "dual-engine",
                    "WARN",
                    "Level 3 跨引擎派工缺 CLI：" + "、".join(missing),
                    "補裝缺的 CLI 以啟用跨引擎派工",
                )
            )
        gh_rc, gh_out, _ = runner(["gh", "--version"])
        if gh_rc == 0:
            checks.append(_record("gh-cli", "OK", gh_out.splitlines()[0] if gh_out else "gh available"))
        else:
            checks.append(
                _record(
                    "gh-cli",
                    "WARN",
                    "找不到 gh (GitHub CLI)，PR 自動化與 CI 檢查將受限",
                    "安裝 GitHub CLI 並執行 gh auth login",
                )
            )

    ok_count = sum(1 for c in checks if c["status"] == "OK")
    warn_count = sum(1 for c in checks if c["status"] == "WARN")
    fail_count = sum(1 for c in checks if c["status"] == "FAIL")
    return {
        "os": platform.system(),
        "level": level,
        "project_root": str(root),
        "ok_count": ok_count,
        "warn_count": warn_count,
        "fail_count": fail_count,
        "checks": checks,
    }


def _reconfigure_utf8() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass


def main() -> None:
    _reconfigure_utf8()
    args = sys.argv[1:]
    if "-h" in args or "--help" in args:
        print(__doc__.strip())
        return
    level = 1
    project: Path | None = None
    as_json = "--json" in args
    if "--level" in args:
        level = int(args[args.index("--level") + 1])
    if "--project" in args:
        project = Path(args[args.index("--project") + 1])

    report = run_doctor(project_root=project, level=level)
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(
            f"yunstack doctor（Level {report['level']}｜{report['os']}｜{report['project_root']}）"
        )
        print("-" * 64)
        for item in report["checks"]:
            print(f"[{item['status']:4}] {item['id']:14} {item['summary']}")
            if item["fix"]:
                print(f"       -> 建議：{item['fix']}")
        print("-" * 64)
        print(
            f"合計：OK {report['ok_count']}｜WARN {report['warn_count']}｜FAIL {report['fail_count']}"
        )
    if report["fail_count"] > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
