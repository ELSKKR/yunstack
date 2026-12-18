"""Render the project's GitHub Actions workflows from `.yunstack/workflow.yaml`.

`cicd.tier` picks the stages: Fast Gate on every PR, Deep Gate on main / `cicd.deep_schedule`,
CD on a `v*` tag. Each stage runs `cicd.setup` then `verification.checks` on `cicd.runs_on`
with the Python `environment.pinned_runtime` names; the Fast Gate also checks specs/<branch>
when `testing.spec_check_in_ci` is on.
`cicd.quality_gate` adds a scan job; a missing token fails or skips it per
`fail_on_missing_token`, and `coverage_commands` run first to write the coverage report the scanner reads. Files go to `.github/workflows/yunstack-*.yml`; rerun after a change.

Usage:
 python tools/ci_render.py [project_dir]
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.cli_args import parse_or_exit
from tools.workflow_config import REPO_ROOT, load_valid_config

STAGES_BY_TIER = {
    "off": (),
    "upstream-only": (),  # the upstream project's own CI is the gate; we never add workflows to it
    "fast": ("fast",),
    "diff-gate": ("fast",),  # the Fast Gate already judges only this branch's commits
    "deep": ("fast", "deep"),
    "full-cd": ("fast", "deep", "cd"),
}
STAGE_FILES = {"fast": "yunstack-fast-gate.yml", "deep": "yunstack-deep-gate.yml", "cd": "yunstack-cd.yml"}
DEFAULT_PYTHON = "3.12"  # environment.pinned_runtime that is a keyword, not a version (none, lock-existing, follow-upstream)
DEFAULT_DEEP_SCHEDULE = "0 18 * * 0"  # cicd.deep_schedule when unset: Sunday 18:00 UTC
DEFAULT_RUNS_ON = "ubuntu-latest"  # cicd.runs_on when unset
ACTIONS = {  # every action the workflows use, with its version: bump versions here only
    "checkout": "actions/checkout@v5",
    "setup-python": "actions/setup-python@v6",
    "sonarcloud": "SonarSource/sonarqube-scan-action@v6",
    "codacy": "codacy/codacy-analysis-cli-action@v4",
    "codeql-init": "github/codeql-action/init@v4",
    "codeql-analyze": "github/codeql-action/analyze@v4",
}
TOKEN_SCANS = {  # provider: (secret name, scan step)
    "sonarcloud": ("SONAR_TOKEN", {
        "uses": ACTIONS["sonarcloud"],
        "env": {"SONAR_TOKEN": "${{ secrets.SONAR_TOKEN }}"},
        "with": {"args": "-Dsonar.qualitygate.wait=true"},  # the step fails when the quality gate fails
    }),
    "codacy": ("CODACY_PROJECT_TOKEN", {
        "uses": ACTIONS["codacy"],
        "with": {"project-token": "${{ secrets.CODACY_PROJECT_TOKEN }}", "upload": True},
    }),
}


def render(cfg: dict[str, Any], yunstack: str) -> dict[str, str]:
    """{file name: workflow YAML} for a valid config; yunstack is the yunstack folder as CI sees it."""
    cicd, verification = cfg["cicd"], cfg["verification"]
    stages = STAGES_BY_TIER[cicd["tier"]]
    if not stages:
        return {}
    if not verification.get("checks") and not str(verification.get("no_tests_reason") or "").strip():
        raise ValueError(
            "verification.checks 是空的：CI 沒有測試可跑；填入測試指令，或在 verification.no_tests_reason 寫明理由"
        )
    builders = {
        "fast": lambda: _fast_gate(cfg, "deep" in stages, yunstack),
        "deep": lambda: _deep_gate(cfg),
        "cd": lambda: _cd(cfg),
    }
    header = (
        f"# 由 tools/ci_render.py 依 .yunstack/workflow.yaml 產生（cicd.tier: {cicd['tier']}）。"
        "改設定後重新執行，不要手改這個檔。\n"
    )
    return {STAGE_FILES[stage]: header + to_yaml(builders[stage]()) for stage in stages}


def _workflow(name: str, on: dict[str, Any], jobs: dict[str, Any]) -> dict[str, Any]:
    # bash on every runner (Windows too), so the step scripts below work wherever cicd.runs_on points
    return {"name": name, "on": on, "permissions": {"contents": "read"}, "defaults": {"run": {"shell": "bash"}}, "jobs": jobs}


def _job(cfg: dict[str, Any], steps: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return {"runs-on": cfg["cicd"].get("runs_on", DEFAULT_RUNS_ON), **extra, "steps": steps}


def python_version(cfg: dict[str, Any]) -> str:
    """environment.pinned_runtime when it is a version, else DEFAULT_PYTHON."""
    pinned = str((cfg.get("environment") or {}).get("pinned_runtime", "none"))
    return pinned if pinned[:1].isdigit() else DEFAULT_PYTHON


def pin_from_version_file(cfg: dict[str, Any], project: Path) -> dict[str, Any]:
    """lock-existing uses the project's.python-version; without the file CI falls back to DEFAULT_PYTHON."""
    env = cfg.get("environment") or {}
    version_file = project / ".python-version"
    if env.get("pinned_runtime") != "lock-existing" or not version_file.is_file():
        return cfg
    # shortcut: read when the workflow is rendered, so re-run ci_render after changing.python-version.
    pinned = version_file.read_text(encoding="utf-8").strip().splitlines()[0].strip()
    return {**cfg, "environment": {**env, "pinned_runtime": pinned}}


def _checkout(full_history: bool = False) -> dict[str, Any]:
    return {"uses": ACTIONS["checkout"], "with": {"fetch-depth": 0}} if full_history else {"uses": ACTIONS["checkout"]}


def _test_steps(cfg: dict[str, Any], full_history: bool = False) -> list[dict[str, Any]]:
    """Checkout, Python, cicd.setup, the coverage tool when a floor is set, then every check once."""
    steps = [_checkout(full_history), {"uses": ACTIONS["setup-python"], "with": {"python-version": python_version(cfg)}}]
    steps += [{"run": command} for command in cfg["cicd"].get("setup", [])]
    if cfg["cicd"]["coverage_min_pct"]:
        steps.append({"run": "python -m pip install coverage"})
    return steps + [{"run": command} for command in cfg["verification"]["checks"]]


def _fast_gate(cfg: dict[str, Any], has_deep: bool, yunstack: str) -> dict[str, Any]:
    # With a Deep Gate, pushes to main belong to it, so each suite runs once per event.
    main_branch = cfg["git"]["main_branch"]
    if cfg["cicd"]["trigger"] == "every-push":
        on: dict[str, Any] = {"push": {"branches-ignore": [main_branch]} if has_deep else None}
    else:
        on = {"pull_request": {"branches": [main_branch]}}
        if not has_deep:
            on["push"] = {"branches": [main_branch]}
    steps = _test_steps(cfg, full_history=True)  # the spec check builds the main branch from origin
    if (cfg.get("testing") or {}).get("spec_check_in_ci"):
        allow = ((cfg.get("cicd") or {}).get("quality_gate") or {}).get("allow_small_fix_without_spec", True) is True
        steps.append(_spec_step(main_branch, yunstack, allow))
    return _workflow("yunstack Fast Gate", on, {"fast-gate": _job(cfg, steps), **_quality_jobs(cfg)})


def _spec_step(main_branch: str, yunstack: str, allow_small_fix: bool) -> dict[str, Any]:
    """Check specs/<branch name>; the part after the last / is the folder (feat/004-x -> specs/004-x).
 No such folder: a small fix, passed only with cicd.quality_gate.allow_small_fix_without_spec.
 The main branch itself (a push after merging) is not a spec branch."""
    if allow_small_fix:
        missing = 'echo "沒有規格資料夾 specs/$SPEC：小修，不需規格（cicd.quality_gate.allow_small_fix_without_spec）"; exit 0'
    else:
        missing = ('echo "沒有規格資料夾 specs/$SPEC（分支名最後一段＝規格資料夾名）：'
                   'cicd.quality_gate.allow_small_fix_without_spec 關著，沒有規格不准過"; exit 1')
    return {
        "name": "規格檢查（testing.spec_check_in_ci）",
        "env": {"BRANCH": "${{ github.head_ref || github.ref_name }}", "MAIN": main_branch},
        "run": (
            'if [ "$BRANCH" = "$MAIN" ]; then echo "主幹 $MAIN 不是規格分支，略過規格檢查"; exit 0; fi; '
            'SPEC="${BRANCH##*/}"; '
            f'if [ ! -d "specs/$SPEC" ]; then {missing}; fi; '
            'echo "檢查 specs/$SPEC"; '
            # check_spec compares with the local main branch, which a CI checkout only has as origin/<main>
            'git rev-parse --verify --quiet "refs/heads/$MAIN" >/dev/null || git branch "$MAIN" "origin/$MAIN"; '
            f'python {yunstack}/tools/check_spec.py "specs/$SPEC" --stage post'
        ),
    }


def _deep_gate(cfg: dict[str, Any]) -> dict[str, Any]:
    on: dict[str, Any] = {"push": {"branches": [cfg["git"]["main_branch"]]}}
    schedule = cfg["cicd"].get("deep_schedule", DEFAULT_DEEP_SCHEDULE)
    if schedule:
        on["schedule"] = [{"cron": schedule}]
    on["workflow_dispatch"] = None
    steps = _test_steps(cfg)
    pct = cfg["cicd"]["coverage_min_pct"]
    if pct:
        # shortcut: Python coverage only, and a check must write the data (python -m coverage run...); add other languages when a project needs them.
        steps.append({"name": f"覆蓋率至少 {pct}%", "run": f"python -m coverage report --fail-under={pct}"})
    return _workflow("yunstack Deep Gate", on, {"deep-gate": _job(cfg, steps), **_quality_jobs(cfg)})


def _cd(cfg: dict[str, Any]) -> dict[str, Any]:
    steps = _test_steps(cfg) + [{
        "name": "發布 GitHub Release",
        "env": {"GH_TOKEN": "${{ github.token }}"},
        "run": 'gh release create "$GITHUB_REF_NAME" --generate-notes',
    }]
    release = _job(cfg, steps, permissions={"contents": "write"})
    return _workflow("yunstack CD", {"push": {"tags": ["v*"]}}, {"release": release})


def _quality_jobs(cfg: dict[str, Any]) -> dict[str, Any]:
    gate = cfg["cicd"]["quality_gate"]
    provider = gate["provider"]
    if provider == "none":
        return {}
    if provider == "codeql":  # uses the built-in GITHUB_TOKEN, so there is no token to miss
        steps = [_checkout(), {"uses": ACTIONS["codeql-init"]}, {"uses": ACTIONS["codeql-analyze"]}]
        return {"quality-gate": _job(cfg, steps, permissions={"contents": "read", "security-events": "write"})}
    secret, scan = TOKEN_SCANS[provider]
    if gate["fail_on_missing_token"]:
        missing = f'echo "::error::缺 secret {secret}（cicd.quality_gate.fail_on_missing_token: true）"; exit 1'
    else:
        missing = f'echo "present=false" >> "$GITHUB_OUTPUT"; echo "::warning::缺 secret {secret}，跳過品質門檻"'
    token = {
        "id": "token",
        "env": {"TOKEN": f"${{{{ secrets.{secret} }}}}"},
        "run": f'if [ -n "$TOKEN" ]; then echo "present=true" >> "$GITHUB_OUTPUT"; else {missing}; fi',
    }
    coverage = gate.get("coverage_commands") or []
    later = [{"run": command} for command in coverage] + [scan]
    if coverage:  # the scanner reads the report these write; the setup they need comes first
        setup = [{"uses": ACTIONS["setup-python"], "with": {"python-version": python_version(cfg)}}]
        later = setup + [{"run": command} for command in cfg["cicd"].get("setup", [])] + later
    steps = [_checkout(full_history=True), token] + [{**step, "if": "steps.token.outputs.present == 'true'"} for step in later]
    return {"quality-gate": _job(cfg, steps)}


def to_yaml(data: dict[str, Any]) -> str:
    """Block-style YAML that GitHub reads and parse_yaml_text reads back the same (strings without `'`)."""
    return "\n".join(_yaml_lines(data, 0)) + "\n"


def _yaml_lines(value: dict[str, Any] | list[Any], indent: int):
    pad = " " * indent
    items = value.items() if isinstance(value, dict) else ((None, item) for item in value)
    for key, item in items:
        lead = f"{pad}{key}:" if isinstance(value, dict) else f"{pad}-"
        if isinstance(item, (dict, list)) and item:
            yield lead
            yield from _yaml_lines(item, indent + 2)
        else:
            yield f"{lead} {_yaml_scalar(item)}".rstrip()


def _yaml_scalar(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if value == []:
        return "[]"
    text = str(value)
    if "\n" in text or ("'" in text and '"' not in text):
        # shortcut: parse_yaml_text treats `\"` + ` #` as a comment, so a multi-line string with both breaks only our own read-back.
        return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'
    return "'" + text.replace("'", "''") + "'"  # quoted so "3.12" stays a string and `#`/`:` stay text


def yunstack_path(project: Path) -> str:
    """The yunstack folder relative to the project root, or `<yunstack>` when CI cannot reach it."""
    try:
        return REPO_ROOT.relative_to(project.resolve()).as_posix()
    except ValueError:
        return "<yunstack>"  # outside the repo: how CI gets yunstack is the bootstrap's call


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    parsed = parse_or_exit(sys.argv[1:], max_positionals=1)
    if parsed.help:
        print(__doc__.strip())
        return
    project = Path(parsed.positionals[0]) if parsed.positionals else Path.cwd()
    try:
        cfg = pin_from_version_file(load_valid_config(project), project)
        files = render(cfg, yunstack_path(project))
    except (ValueError, FileNotFoundError) as exc:
        print(f"[FAIL] {exc}")
        sys.exit(1)
    tier = cfg["cicd"]["tier"]
    out = project / ".github" / "workflows"
    if not files:
        print(f"[OK] cicd.tier 是 {tier}，不產生 workflow")
    for name, text in files.items():
        out.mkdir(parents=True, exist_ok=True)
        (out / name).write_text(text, encoding="utf-8", newline="\n")
        print(f"[OK] 寫入 {out / name}")
    for name in STAGE_FILES.values():
        if name not in files and (out / name).exists():
            print(f"[WARN] {out / name} 不在目前設定（cicd.tier: {tier}）裡，GitHub 仍會跑它；不要的話請手動刪除")
    if any("<yunstack>" in text for text in files.values()):
        print(
            "[WARN] yunstack 不在這個專案資料夾裡，CI 找不到 tools/check_spec.py："
            "把 workflow 裡的 <yunstack> 換成 CI 上 yunstack 的路徑（安裝方式見 bootstrap 腳本）"
        )


if __name__ == "__main__":
    main()
