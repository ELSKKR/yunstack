"""End-to-end acceptance demo: build a small project from zero in a temp folder and run the workflow tools on it.

Plays every Skill's part by writing the files a person or an agent would write, then runs the
tool that checks that part: setup (two passes), start-project (usage baseline, state file),
write-spec (check_spec pre), implement (verify, collect evidence, check_spec post), ship
(report.py), set-mode and handoff (state_ctl), retro (cost.py on a fake transcript, retro_filter).
Calls no AI and starts no hc. Prints [PASS] or [FAIL] per step and the total last; exit 1 on any FAIL.

Usage:
 python tools/workflow_demo.py # in a temp folder, removed afterwards
 python tools/workflow_demo.py --keep DIR # build in DIR (missing or empty) and keep it, e.g. to open report.html
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.transcripts import project_key
from tools.workflow_config import ROLE_NAMES

TOOLS = Path(__file__).resolve().parent
SPEC = "specs/001-hello"
TAIL_LINES = 15

SETUP_FIRST = """preset: personal-app
runtime:
  platform: subagent
git:
  remote_mode: local-only
cicd:
  tier: off
"""
SETUP_SECOND = """verification:
  checks:
    - python -m unittest discover -s tests
"""
SPEC_MD = """## 目標
hello() 回傳問候語，執行 hello.py 會印出來。

## 完成條件
- FR-001：在跑單元測試時，hello() 回傳問候語（使用者定）。
  指令：`python -m unittest discover -s tests`
- FR-002：在執行 hello.py 時，畫面印出問候語（使用者定）。
  情境：執行 `python hello.py`，畫面印出 `Hello, yunstack!`

## 限制
- CON-001：系統 MUST 只用標準函式庫，因為示範要在乾淨的 Python 上跑（使用者定）。
"""
HELLO_PY = '''def hello() -> str:
    return "Hello, yunstack!"


if __name__ == "__main__":
    print(hello())
'''
TEST_HELLO_PY = '''import unittest

from hello import hello


class TestHello(unittest.TestCase):
    def test_greets(self):
        self.assertEqual(hello(), "Hello, yunstack!")
'''
DECISIONS_MD = """| 問題 | 選擇 | 類別 | 為什麼 |
|---|---|---|---|
| 問候語放哪 | 寫死在 hello() | auto | 只有一句，不值得做設定檔 |
| 問候語的字 | Hello, yunstack! | notify | 規格沒寫字，照專案名取，完成告知時給人看 |
| 終端機編碼 | 假設是 UTF-8 | assume | 本機驗不了使用者的終端機，先推定再請人確認 |
"""
SCENARIO_PROOF = """
## FR-002 印出問候
- 改前：原本沒有 hello.py
- 改後：執行 `python hello.py`，印出 `Hello, yunstack!`
"""


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _edit_state(project: Path, change: Callable[[dict], None]) -> None:
    path = project / ".yunstack" / "state.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    change(data)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _fake_transcript(config: Path, project: Path) -> None:
    """Two replies after the baseline (1,200 + 600 tokens) where Claude Code would keep them."""
    when = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=1)).isoformat()
    records = [
        {"type": "assistant", "uuid": f"u{n}", "timestamp": when,
         "message": {"id": f"m{n}", "model": "claude-sonnet-5-5", "content": [],
                     "usage": {"input_tokens": inp, "cache_creation_input_tokens": 0,
                               "cache_read_input_tokens": 0, "output_tokens": out}}}
        for n, (inp, out) in enumerate([(1000, 200), (500, 100)])
    ]
    _write(config / "projects" / project_key(project) / "demo-session.jsonl",
           "\n".join(json.dumps(r) for r in records) + "\n")


class Demo:
    def __init__(self, work: Path):
        self.work = work
        self.project = work / "project"
        self.config = work / "claude-config"  # stands in for ~/.claude, so the real one is never read
        self.agy_config = work / "agy-config"  # stands in for ~/.gemini/antigravity-cli, so the real one is never read
        self.results: list[bool] = []
        # git must not climb out of the demo folder into a repo around it (check_spec, state_ctl ask git).
        self.env = {
            **os.environ,
            "GIT_CEILING_DIRECTORIES": str(work),
            "PYTHONUTF8": "1",
            "CLAUDE_CONFIG_DIR": str(self.config),
            "ANTIGRAVITY_CONFIG_DIR": str(self.agy_config),
        }

    def run(self, label: str, *args: str, expect: int = 0, needs: tuple[str, ...] = (),
            files: tuple[str, ...] = ()) -> str:
        result = subprocess.run(
            [sys.executable, str(TOOLS / args[0]), *args[1:]],
            cwd=self.project, env=self.env, capture_output=True, text=True, encoding="utf-8",
        )
        output = result.stdout + result.stderr
        missing = [n for n in needs if n not in output] + [f for f in files if not (self.project / f).is_file()]
        ok = result.returncode == expect and not missing
        self.results.append(ok)
        print(f"[{'PASS' if ok else 'FAIL'}] {label}")
        if not ok:
            print(f"    指令：{' '.join(args)}；結束碼 {result.returncode}，預期 {expect}")
            for item in missing:
                print(f"    缺：{item}")
            for line in output.strip().splitlines()[-TAIL_LINES:]:
                print(f"    | {line}")
        return result.stdout

    def main(self) -> int:
        p, spec = self.project, self.project / SPEC
        p.mkdir(parents=True)

        print("\n== setup 第一段：preset、平台、崗位 ==")
        _write(p / ".yunstack" / "workflow.yaml", SETUP_FIRST)
        _write(p / ".yunstack" / "roles.yaml", "roles:\n" + "".join(
            f"  {role}:\n    engine: claude\n    model: sonnet\n    effort: medium\n" for role in ROLE_NAMES))
        self.run("設定檔可讀", "workflow_config.py", "--show", needs=('"platform": "subagent"',))
        self.run("第二段還沒跑，設定完整檢查擋下派工", "workflow_config.py", "--check-complete",
                 expect=1, needs=("verification.checks", "constitution.md"))

        print("\n== setup 第二段：測試指令、constitution、AGENTS.md ==")
        _write(p / ".yunstack" / "workflow.yaml", SETUP_FIRST + SETUP_SECOND)
        _write(p / ".yunstack" / "constitution.md", "# 專案限制\n\n開關管不到的專案限制寫這裡。\n")
        _write(p / "AGENTS.md", "# demo\n\n- 規格在 specs/，設定在 .yunstack/。\n")
        _write(p / "CLAUDE.md", "@AGENTS.md\n")
        self.run("設定完整檢查通過，可以派工", "workflow_config.py", "--check-complete", needs=("[OK]",))
        self.run("依開關列出要讀的零件", "workflow_config.py", "--modules", needs=("modules/decision-rules.md",))

        print("\n== start-project：用量基準、狀態檔、規格先後 ==")
        baseline = self.run("記下用量基準", "cost.py", "baseline", "--note", "示範：5 小時 0%").strip()
        self.run("建立狀態檔", "state_ctl.py", "init", "--milestone", "demo", "--usage", baseline,
                 files=(".yunstack/state.json",))
        _edit_state(p, lambda d: d.update(
            specs=[
                {"id": "001-hello", "status": "todo", "depends_on": []},
                {"id": "002-greet-name", "status": "todo", "depends_on": ["001-hello"]},
                {"id": "003-theme", "status": "todo", "depends_on": []},
                {"id": "004-dark-mode", "status": "todo", "depends_on": ["003-theme"]},
            ],
            assumptions=[{"id": "A1", "text": "主題色沿用系統設定", "made_in": "003-theme", "confirmed": False}],
        ))
        self.run("狀態檔驗證通過", "state_ctl.py", "validate", needs=("[OK]",))
        self.run("可派清單：002 等上游，004 被推定鎖住", "state_ctl.py", "dispatchable",
                 needs=("  001-hello", "  003-theme", "002-greet-name：等上游", "004-dark-mode：鎖住"))

        print("\n== write-spec：001-hello ==")
        _write(spec / "spec.md", SPEC_MD)
        self.run("動工前檢查（check_spec --stage pre）", "check_spec.py", SPEC, "--stage", "pre", needs=("stage=pre",))

        print("\n== implement：寫程式、驗證、收證據 ==")
        _write(p / "hello.py", HELLO_PY)
        _write(p / "tests" / "test_hello.py", TEST_HELLO_PY)
        _write(spec / "tdd-red.md", "## US1\n\nImportError: cannot import name 'hello'（寫程式前第一次跑）\n")
        _write(spec / "decisions.md", DECISIONS_MD)
        self.run("verify：照 verification.checks 跑檢查", "run_checks.py", needs=("[PASS]",))
        self.run("收指令條件的證據（check_spec --collect）", "check_spec.py", SPEC, "--collect",
                 files=(f"{SPEC}/proof.md",))
        with (spec / "proof.md").open("a", encoding="utf-8") as proof:
            proof.write(SCENARIO_PROOF)
        self.run("交付前檢查（check_spec --stage post）", "check_spec.py", SPEC, "--stage", "post", needs=("[OK]",))

        print("\n== ship：完成告知 ==")
        _write(spec / "overview.md", "改前：沒有 hello.py。改後：執行 hello.py 會印出問候語。\n")
        self.run("產生完成告知 HTML", "report.py", SPEC, files=(f"{SPEC}/report.html",))
        _edit_state(p, lambda d: d["specs"][0].update(status="done"))
        self.run("001 交付後，002 變成可派", "state_ctl.py", "dispatchable", needs=("  002-greet-name",))

        print("\n== set-mode 與 handoff ==")
        self.run("沒寫合約就進 sleep，被擋", "state_ctl.py", "mode", "sleep", expect=1, needs=("mode.contract",))
        self.run("帶合約進 sleep", "state_ctl.py", "mode", "sleep", "--done-when", "002、003 做完",
                 "--allowed", "只准本機 commit", "--stuck-minutes", "30", needs=("[OK]",))
        _edit_state(p, lambda d: d["questions"].append({
            "text": "主題色要不要跟系統走？", "from": "003-theme", "row": 2,
            "why": "會改變使用者看到的畫面", "suggest": "先跟系統走，設定頁再加切換",
        }))
        self.run("切回 default，印出夜間待決定", "state_ctl.py", "mode", "default", needs=("夜間待決定", "建議答案"))
        self.run("產生交接檔", "state_ctl.py", "handoff", files=("HANDOFF.md",))

        print("\n== retro：花費與決策 ==")
        _fake_transcript(self.config, p)
        self.run("算里程碑花了多少 token", "cost.py", "report",
                 "--config-dir", str(self.config), "--agy-dir", str(self.agy_config),
                 needs=("合計 1,800 tokens", "約美金"))
        out = self.run("篩出要人看的決策", "retro_filter.py", "specs")
        try:
            report = json.loads(out)
            counts = (report["total"], report["auto_passed"], report["exception_total"])
        except (ValueError, KeyError):
            counts = None
        ok = counts == (3, 1, 2)
        self.results.append(ok)
        print(f"[{'PASS' if ok else 'FAIL'}] 決策 3 條：auto 1 條自動放行，2 條留給人看")
        if not ok:
            print(f"    收到：{counts}")

        passed = sum(self.results)
        print(f"\n合計：{len(self.results)} 步，PASS {passed}，FAIL {len(self.results) - passed}")
        return 0 if passed == len(self.results) else 1


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    parser = argparse.ArgumentParser(description="流程驗收示範：在暫存資料夾從零跑一遍，不呼叫 AI、不啟動 hc")
    parser.add_argument("--keep", help="在這個資料夾跑並保留（要不存在或是空的）")
    args = parser.parse_args(argv)
    print("流程驗收示範：在暫存資料夾從零跑一遍（不呼叫 AI、不啟動 hc）")
    if args.keep:
        work = Path(args.keep).resolve()
        if work.exists() and any(work.iterdir()):
            print(f"[FAIL] {work} 不是空的：換一個不存在或空的資料夾")
            return 2
        work.mkdir(parents=True, exist_ok=True)
        print(f"保留在：{work / 'project'}（完成告知：{work / 'project' / SPEC / 'report.html'}）")
        return Demo(work).main()
    with tempfile.TemporaryDirectory(prefix="yunstack-workflow-demo-") as tmp:
        return Demo(Path(tmp)).main()


if __name__ == "__main__":
    sys.exit(main())
