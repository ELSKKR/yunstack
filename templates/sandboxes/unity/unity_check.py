"""Run a Unity project's EditMode (or PlayMode) tests headless and read the result file.

Standard library only. The editor version comes from ProjectSettings/ProjectVersion.txt; the editor is looked up
in --editor, then $UNITY_EDITOR, then the `unity` CLI's list of installed editors, then Unity Hub's default folders.

Usage:
  python unity_check.py [project] [--platform EditMode|PlayMode] [--results <xml>] [--editor <Unity executable>]
Exit 0: at least one test ran and all passed. Exit 1: a test failed, none ran, or Unity wrote no result file.
Exit 2: not a Unity project, the editor it needs is not on this machine, or the project lacks the Unity Test
Framework package: the sandbox falls back to L3. Unity's own log goes to a .log file beside the results file.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

HUB_DEFAULTS = (  # Unity Hub's default install folders per OS
    "C:/Program Files/Unity/Hub/Editor/{v}/Editor/Unity.exe",
    "/Applications/Unity/Hub/Editor/{v}/Unity.app/Contents/MacOS/Unity",
    "~/Unity/Hub/Editor/{v}/Editor/Unity",
)


def editor_version(project: Path) -> str | None:
    version_file = project / "ProjectSettings" / "ProjectVersion.txt"
    if not version_file.is_file():
        return None
    match = re.search(r"^m_EditorVersion:\s*(\S+)", version_file.read_text(encoding="utf-8"), re.M)
    return match.group(1) if match else None


def _cli_editors() -> dict[str, str]:
    """version -> executable, from the `unity` CLI if it is installed; empty when it is not."""
    cli = shutil.which("unity")
    if not cli:
        return {}
    try:
        out = subprocess.run([cli, "--no-banner", "editors", "-i", "--json"], capture_output=True, text=True,
                             encoding="utf-8", timeout=60).stdout
        items = json.loads(out)["data"]["items"]
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return {}
    return {item["version"]: item["location"] for item in items if item.get("location")}


def find_editor(version: str) -> Path | None:
    if os.environ.get("UNITY_EDITOR"):
        return Path(os.environ["UNITY_EDITOR"])
    location = _cli_editors().get(version)
    if location:
        return Path(location)
    for pattern in HUB_DEFAULTS:
        candidate = Path(pattern.format(v=version)).expanduser()
        if candidate.is_file():
            return candidate
    return None


def read_results(results: Path) -> tuple[bool, str]:
    """NUnit 3 result file that Unity's -testResults writes: the <test-run> root has result/total/passed/failed."""
    run = ET.parse(results).getroot()
    total = int(run.get("total", 0))
    summary = f"結果 {run.get('result')}：共 {total} 個，通過 {run.get('passed')}，失敗 {run.get('failed')}"
    return run.get("result", "").startswith("Passed") and total > 0, summary


def run_tests(editor_cmd: list[str], project: Path, results: Path, platform: str) -> int:
    results.parent.mkdir(parents=True, exist_ok=True)
    results.unlink(missing_ok=True)
    log = results.with_suffix(".log")  # on Windows `-logFile -` does not reach a parent's pipe
    # -runTests quits by itself; adding -quit makes Unity exit before the tests run.
    cmd = [*editor_cmd, "-batchmode", "-nographics", "-projectPath", str(project), "-runTests",
           "-testPlatform", platform, "-testResults", str(results.resolve()), "-logFile", str(log.resolve())]
    code = subprocess.run(cmd).returncode
    if not results.is_file():
        print(f"[FAIL] Unity 沒寫出測試結果（結束碼 {code}）：看 log {log}，常見原因是授權沒啟用或編譯錯誤")
        return 1
    ok, summary = read_results(results)
    if ok:
        print(f"[PASS] {summary}（{results}）")
        return 0
    print(f"[FAIL] {summary}（{results}）" + ("：沒有任何測試，先放一個測試進去" if "共 0 個" in summary else ""))
    return 1


def _fall_back(missing: str) -> int:
    print(f"[L3] 缺 {missing}")
    print("沙盒先降成 L3 人測：workflow.yaml 寫 testing.sandbox_level: L3；裝好後重跑 setup")
    return 2


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")  # Chinese messages stay readable when a Windows parent reads the pipe
    parser = argparse.ArgumentParser(description="無頭跑 Unity 專案的測試並讀結果")
    parser.add_argument("project", nargs="?", default=".", help="Unity 專案根目錄（預設目前資料夾）")
    parser.add_argument("--platform", choices=("EditMode", "PlayMode"), default="EditMode")
    parser.add_argument("--results", help="結果檔路徑（預設 <專案>/sandbox-results/<platform>.xml）")
    parser.add_argument("--editor", help="Unity 執行檔路徑；不給就自己找")
    args = parser.parse_args(argv)

    project = Path(args.project).resolve()
    version = editor_version(project)
    if version is None:
        print(f"[L3] {project} 不是 Unity 專案：找不到 ProjectSettings/ProjectVersion.txt")
        return 2
    editor = Path(args.editor) if args.editor else find_editor(version)
    if editor is None:
        return _fall_back(f"Unity 編輯器 {version}：用 Unity Hub 或 `unity install {version}` 安裝，"
                          "或用 --editor／環境變數 UNITY_EDITOR 指定執行檔")
    if not editor.is_file():
        return _fall_back(f"Unity 執行檔：{editor} 不存在")
    manifest = project / "Packages" / "manifest.json"
    if not manifest.is_file() or "com.unity.test-framework" not in manifest.read_text(encoding="utf-8"):
        return _fall_back("Unity Test Framework 套件：在 Package Manager 加 com.unity.test-framework"
                          "（或寫進 Packages/manifest.json 的 dependencies）")
    results = Path(args.results) if args.results else project / "sandbox-results" / f"{args.platform}.xml"
    print(f"Unity {version}：{editor}")
    return run_tests([str(editor)], project, results, args.platform)


if __name__ == "__main__":
    sys.exit(main())
