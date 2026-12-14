import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.test_workflow_config import write_typo_workflow
from tools.retro_filter import filter_retro_decisions, repeated_categories


class TestRetroFilter(unittest.TestCase):
    def test_retro_filter_skips_auto_and_caps_human_items(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rows = [
                "| # | 問題 | 選擇 | 理由 | 在哪個階段發現 | 類別 |",
                "|---|---|---|---|---|---|",
            ]
            for i in range(1, 11):
                rows.append(f"| {i} | 細節{i} | x | y | plan | A |")
            for i in range(11, 18):
                rows.append(f"| {i} | 推定{i} | x | y | implement | E |")
            spec_dir = root / "specs" / "001-demo"
            spec_dir.mkdir(parents=True)
            (spec_dir / "decisions.md").write_text("\n".join(rows) + "\n", encoding="utf-8")

            result = filter_retro_decisions(root / "specs", max_human_items=5)
            self.assertEqual(result["total"], 17)
            self.assertEqual(result["auto_passed"], 10)
            self.assertEqual(result["exception_total"], 7)
            self.assertEqual(len(result["review_queue"]), 5)
            self.assertEqual(result["overflow_count"], 2)

    def test_lite_table_with_the_six_decision_categories(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec_dir = Path(tmp) / "specs" / "002-lite"
            spec_dir.mkdir(parents=True)
            (spec_dir / "decisions.md").write_text(
                "# 決策紀錄\n\n"
                "| 問題 | 選擇 | 類別 | 為什麼 | 證據 |\n"
                "|---|---|---|---|---|\n"
                "| 變數名 | snake | auto | 照慣例 | |\n"
                "| 迴圈寫法 | for | auto | 好讀 | |\n"
                "| 錯誤訊息語氣 | 白話 | `notify` | 使用者看得到 | a.py:3 |\n"
                "| API 回 JSON | 推定是 | assume | 文件沒寫 | |\n"
                "| 快取大小 | 比 2 種 | experiment | 可量測 | |\n"
                "| 匯出格式 | 待問 | ask-later | 改變人看到的結果 | |\n"
                "| 刪舊資料表 | 停下 | ask-now | 不可逆 | |\n",
                encoding="utf-8",
            )
            result = filter_retro_decisions(Path(tmp) / "specs", max_human_items=5)
            self.assertEqual(result["total"], 7)
            self.assertEqual(result["auto_passed"], 2)
            self.assertEqual(result["counts_by_category"], {
                "auto": 2, "notify": 1, "assume": 1, "experiment": 1, "ask-later": 1, "ask-now": 1,
            })
            self.assertEqual(
                [item["category"] for item in result["review_queue"]],
                ["ask-now", "ask-later", "assume", "notify", "experiment"],
            )
            self.assertEqual(result["review_queue"][0]["reason"], "不可逆")


class TestUnknownCategory(unittest.TestCase):
    """A category typo must not drop the row: it counts and is reviewed first."""

    def _filter(self, table):
        with tempfile.TemporaryDirectory() as tmp:
            spec_dir = Path(tmp) / "specs" / "001-demo"
            spec_dir.mkdir(parents=True)
            (spec_dir / "decisions.md").write_text(table, encoding="utf-8")
            return filter_retro_decisions(Path(tmp) / "specs", max_human_items=5)

    def test_lite_table(self):
        result = self._filter(
            "| 問題 | 選擇 | 類別 | 為什麼 | 證據 |\n|---|---|---|---|---|\n"
            "| 變數名 | snake | auto | 照慣例 | |\n"
            "| 刪舊資料表 | 停下 | ask-now | 不可逆 | |\n"
            "| 匯出格式 | 待問 | ask-nwo | 打錯字 | |\n"
        )
        self.assertEqual(result["total"], 3)
        self.assertEqual([item["category"] for item in result["review_queue"]], ["ask-nwo", "ask-now"])

    def test_old_table(self):
        result = self._filter(
            "| # | 問題 | 選擇 | 理由 | 在哪個階段發現 | 類別 |\n|---|---|---|---|---|---|\n"
            "| 1 | 細節 | x | y | plan | A |\n"
            "| 2 | 推定 | x | y | plan | H |\n"
            "| 3 | 打錯 | x | y | plan | ask-nwo |\n"
        )
        self.assertEqual(result["total"], 3)
        self.assertEqual([item["category"] for item in result["review_queue"]], ["ask-nwo", "H"])


class TestOneSpec(unittest.TestCase):
    """a single spec folder reads only its decisions.md, so other specs' assume rows take no slots."""

    def test_single_spec_folder_reads_only_its_own_decisions(self):
        header = "| 問題 | 選擇 | 類別 | 為什麼 |\n|---|---|---|---|\n"
        with tempfile.TemporaryDirectory() as tmp:
            specs = Path(tmp) / "specs"
            for name, rows in (("001-old", 6), ("002-new", 2)):
                (specs / name).mkdir(parents=True)
                (specs / name / "decisions.md").write_text(
                    header + "".join(f"| {name} 推定{i} | x | assume | y |\n" for i in range(rows)), encoding="utf-8")
            result = filter_retro_decisions(specs / "002-new", max_human_items=5)
            self.assertEqual(result["total"], 2)
            self.assertEqual({item["spec"] for item in result["review_queue"]}, {"002-new"})

            cli = subprocess.run(
                [sys.executable, str(Path(__file__).resolve().parent.parent / "tools" / "retro_filter.py"),
                 str(specs / "002-new")],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(cli.returncode, 0, cli.stdout + cli.stderr)
            self.assertIn('"total": 2', cli.stdout)


class TestPromoteMinRepeats(unittest.TestCase):
    """the tool counts each review.md category across specs; one seen in at least
 context_hygiene.promote_min_repeats specs is listed with its specs and locations."""

    HEAD = "| 輪次 | 崗位 | 等級 | 類別 | 位置 | 說明 | 處理 |\n|---|---|---|---|---|---|---|\n"
    REVIEWS = {
        "001-a": [("根因", "a.py:3")],
        "002-b": [("根因", "b.py:5"), ("正確性", "b.py:9"), ("根因", "b.py:7")],
        "003-c": [("正確性", "c.py:1")],
        "004-d": [("安全", "d.py:2")],
    }

    def specs(self, tmp):
        root = Path(tmp) / "specs"
        for name, rows in self.REVIEWS.items():
            (root / name).mkdir(parents=True)
            (root / name / "review.md").write_text(
                self.HEAD + "".join(f"| 1 | bugs | nit | {cat} | {where} | x | |\n" for cat, where in rows), encoding="utf-8")
        return root

    def test_promote_min_repeats_lists_categories_seen_in_enough_specs(self):
        with tempfile.TemporaryDirectory() as tmp:
            found = repeated_categories(self.specs(tmp), 2)
        self.assertEqual([item["category"] for item in found], ["根因", "正確性"])
        self.assertEqual(found[0]["specs"], 2)
        self.assertEqual(found[0]["where"], {"001-a": ["a.py:3"], "002-b": ["b.py:5", "b.py:7"]})
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(repeated_categories(self.specs(tmp), 3), [])

    def test_promote_min_repeats_cli_reads_the_setting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self.specs(tmp)
            (Path(tmp) / ".yunstack").mkdir()
            (Path(tmp) / ".yunstack" / "workflow.yaml").write_text(
                "preset: personal-app\ncontext_hygiene:\n  promote_min_repeats: 3\n", encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(Path(__file__).resolve().parent.parent / "tools" / "retro_filter.py"),
                 str(root), "--promote"], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["promote_min_repeats"], 3)
        self.assertEqual(data["categories"], [])


class TestCli(unittest.TestCase):
    def test_typo_in_workflow_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "specs").mkdir()
            write_typo_workflow(Path(tmp))
            result = subprocess.run(
                [sys.executable, str(Path(__file__).resolve().parent.parent / "tools" / "retro_filter.py"),
                 str(Path(tmp) / "specs")],
                capture_output=True, text=True, encoding="utf-8",
            )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("[FAIL]", result.stdout)
        self.assertIn("review.acceptance", result.stdout)



class TestPromoteMinRepeatsValidated(unittest.TestCase):
    """Review round 1: context_hygiene.promote_min_repeats must be an integer ≥ 2; the config check says so."""

    def test_bad_values_fail_the_config_check_and_the_cli(self):
        from tools.workflow_config import load_preset, validate_config
        for bad in ("abc", 0, -1, 1, True, 2.5):
            cfg = load_preset("personal-app")
            cfg["context_hygiene"]["promote_min_repeats"] = bad
            self.assertTrue(any("promote_min_repeats" in e for e in validate_config(cfg)), bad)
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "specs").mkdir()
            (Path(tmp) / ".yunstack").mkdir()
            (Path(tmp) / ".yunstack" / "workflow.yaml").write_text(
                "preset: personal-app\ncontext_hygiene:\n  promote_min_repeats: abc\n", encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(Path(__file__).resolve().parent.parent / "tools" / "retro_filter.py"),
                 str(Path(tmp) / "specs"), "--promote"], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("[FAIL]", result.stdout)
        self.assertIn("promote_min_repeats", result.stdout)
        self.assertNotIn("Traceback", result.stderr)


class TestRetroPack(unittest.TestCase):
    """host-side collector packs all 6 retro inputs and writes a task prompt for retro_writer."""

    def test_pack_collects_six_inputs_and_writes_task_with_readonly_fallback(self):
        import datetime as dt
        from tests.git_repo import make_repo
        from tests.test_cost import assistant, usage, write_jsonl
        from tools.cost import make_baseline
        from tools.transcripts import project_key

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            since = dt.datetime(2026, 12, 1, 10, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))
            repo = make_repo(tmp_path / "proj", files={
                ".yunstack/workflow.yaml": "preset: personal-app\n",
                "skills/demo/SKILL.md": "# demo skill\n",
                "specs/001-a/review.md": (
                    "| 輪次 | 崗位 | 等級 | 類別 | 位置 | 說明 | 處理 |\n"
                    "|---|---|---|---|---|---|---|\n"
                    "| 1 | bugs | nit | 根因 | a.py:1 | x | |\n"
                ),
                "specs/005-demo/spec.md": "# 005 demo\n",
                "specs/005-demo/decisions.md": (
                    "| 問題 | 選擇 | 類別 | 為什麼 |\n|---|---|---|---|\n"
                    "| 命名 | retro_writer | notify | 使用者會看到 |\n"
                ),
                "specs/005-demo/review.md": (
                    "| 輪次 | 崗位 | 等級 | 類別 | 位置 | 說明 | 處理 |\n"
                    "|---|---|---|---|---|---|---|\n"
                    "| 1 | bugs | nit | 根因 | b.py:2 | y | |\n"
                ),
                "docs/retro/spec005_retro1.md": "# old\n",
            })
            base_commit = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "--short", "HEAD"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            (repo / "app.py").write_text("print('ok')\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "feat: add app"], check=True)
            (repo / ".yunstack" / "state.json").write_text(json.dumps({
                "milestone": {"name": "v1", "base_commit": base_commit, "usage_baseline": make_baseline(since)},
            }), encoding="utf-8")

            cfg_dir = tmp_path / "claude-cfg"
            write_jsonl(cfg_dir / "projects" / project_key(repo) / "sess1.jsonl", [
                assistant("u1", "m1", "claude-opus-5-5", usage(100, 0, 0, 50)),
            ], mtime=1000)

            result = subprocess.run(
                [sys.executable, str(Path(__file__).resolve().parent.parent / "tools" / "retro_filter.py"),
                 str(repo / "specs" / "005-demo"), "--pack", "--config-dir", str(cfg_dir),
                 "--agy-dir", str(tmp_path / "no-agy")],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            info = json.loads(result.stdout)
            self.assertEqual(info["report_path"], "docs/retro/spec005_retro2.md")
            pack_text = (repo / info["pack"]).read_text(encoding="utf-8")
            task_text = (repo / info["task"]).read_text(encoding="utf-8")

            # Pack contains all 6 collected inputs
            for expected in ("合計 150 tokens", "sess1", "retro_writer", "根因", "skills/demo/SKILL.md", "feat: add app"):
                self.assertIn(expected, pack_text, expected)
            # Task points to pack, forbids git/transcript reads, requires 5 sections, and includes read-only screen fallback
            self.assertIn(info["pack"], task_text)
            self.assertIn("docs/retro/spec005_retro2.md", task_text)
            self.assertIn("不需執行", task_text)
            self.assertIn("唯讀", task_text)
            self.assertIn("印在畫面", task_text)
            for section in ("花費", "決策分流", "品質證據", "sleep 推定核對", "環境改善候選"):
                self.assertIn(section, task_text)

    def test_pack_succeeds_without_claude_transcripts_or_git(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".yunstack").mkdir()
            (root / ".yunstack" / "workflow.yaml").write_text(
                "preset: personal-app\nengines:\n  primary: antigravity\n  workers:\n    - antigravity\n",
                encoding="utf-8",
            )
            spec = root / "specs" / "005-agy"
            spec.mkdir(parents=True)
            (spec / "spec.md").write_text("# 005 agy\n", encoding="utf-8")
            empty_cfg = root / "no-claude"
            empty_cfg.mkdir()
            result = subprocess.run(
                [sys.executable, str(Path(__file__).resolve().parent.parent / "tools" / "retro_filter.py"),
                 str(spec), "--pack", "--config-dir", str(empty_cfg),
                 "--agy-dir", str(root / "no-agy"), "--since", "2026-12-01T10:00:00+08:00"],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            info = json.loads(result.stdout)
            self.assertEqual(info["report_path"], "docs/retro/spec005_retro1.md")
            pack_text = (root / info["pack"]).read_text(encoding="utf-8")
            self.assertIn("未計入（讀不到用量）", pack_text)

    def test_pack_lists_uncounted_engine_from_roles_yaml_when_workers_empty(self):
        """Review round 1 #2: --pack uses cost._project_engines(cfg, root)[0], so when engines.workers is empty
 and roles.yaml assigns antigravity, pack.md still lists antigravity as 未計入（讀不到用量）."""
        from tests.test_workflow_config import VALID_ROLES, roles_yaml

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".yunstack").mkdir()
            (root / ".yunstack" / "workflow.yaml").write_text(
                "preset: personal-app\nengines:\n  primary: claude\n  workers: []\n",
                encoding="utf-8",
            )
            roles = dict(VALID_ROLES)
            roles["implementer"] = {"engine": "antigravity", "model": "neon", "effort": "high"}
            roles["retro_writer"] = {"engine": "antigravity", "model": "neon", "effort": "medium"}
            (root / ".yunstack" / "roles.yaml").write_text(roles_yaml(roles), encoding="utf-8")
            spec = root / "specs" / "005-roles"
            spec.mkdir(parents=True)
            (spec / "spec.md").write_text("# 005 roles\n", encoding="utf-8")
            empty_cfg = root / "no-claude"
            empty_cfg.mkdir()

            result = subprocess.run(
                [sys.executable, str(Path(__file__).resolve().parent.parent / "tools" / "retro_filter.py"),
                 str(spec), "--pack", "--config-dir", str(empty_cfg),
                 "--agy-dir", str(root / "no-agy"), "--since", "2026-12-01T10:00:00+08:00"],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            info = json.loads(result.stdout)
            pack_text = (root / info["pack"]).read_text(encoding="utf-8")
            self.assertIn("| antigravity | — | — | 未計入（讀不到用量） | | | | |", pack_text)

    def test_pack_handles_missing_or_broken_roles_yaml_gracefully(self):
        """Review round 1 #2 abnormal inputs: missing, non-UTF-8, malformed, or schema-invalid roles.yaml
 must not crash --pack and must fall back cleanly to workflow.yaml's engines."""
        cases = [
            ("missing", None),
            ("non_utf8", b"\xff\xfe\x00"),
            ("bad_yaml", b"- not-a-mapping\n"),
            ("invalid_schema", b"roles:\n  implementer:\n    engine: antigravity\n    effort: ultra\n"),
        ]
        for label, payload in cases:
            with self.subTest(roles_yaml=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / ".yunstack").mkdir()
                (root / ".yunstack" / "workflow.yaml").write_text(
                    "preset: personal-app\nengines:\n  primary: claude\n  workers: []\n",
                    encoding="utf-8",
                )
                if payload is not None:
                    (root / ".yunstack" / "roles.yaml").write_bytes(payload)
                spec = root / "specs" / "005-bad-roles"
                spec.mkdir(parents=True)
                (spec / "spec.md").write_text("# 005\n", encoding="utf-8")
                empty_cfg = root / "no-claude"
                empty_cfg.mkdir()

                result = subprocess.run(
                    [sys.executable, str(Path(__file__).resolve().parent.parent / "tools" / "retro_filter.py"),
                     str(spec), "--pack", "--config-dir", str(empty_cfg),
                     "--agy-dir", str(root / "no-agy"), "--since", "2026-12-01T10:00:00+08:00"],
                    capture_output=True, text=True, encoding="utf-8",
                )
                self.assertEqual(result.returncode, 0, f"{label}: {result.stdout}\n{result.stderr}")
                self.assertNotIn("Traceback", result.stderr)
                info = json.loads(result.stdout)
                pack_text = (root / info["pack"]).read_text(encoding="utf-8")
                self.assertIn("花費：合計 0 tokens", pack_text)
                self.assertNotIn("| antigravity |", pack_text)


VALID_VERSION_A_REPORT = """# 示範複盤報告

> 範圍：示範規格交付回顧，完整明細見文末附錄。

## 一、重點與決定

本輪順利交付核心功能並降低返工，僅剩一項設定調整待確認。

### 3 個最重要的發現
1. 程式把關有效減少重複犯錯。
2. 測試平行切分大幅縮短驗證等待時間。
3. 遠端帳號花費補齊讓成本視角更完整。

### 要使用者決定的事
1. 確認是否保留預設測試分片數量。

## 二、開發時間

本次從開工到合併共耗時 2 小時，主要時間花在實作與跑測試。

| 階段 | 耗時 | 占比 |
|---|---:|---:|
| 實作 | 50 分 | 41.7% |
| 跑測試 | 30 分 | 25.0% |
| 審查 | 20 分 | 16.7% |
| 等使用者回覆 | 10 分 | 8.3% |
| 等 CI（自動測試） | 10 分 | 8.3% |

## 三、花費

本輪合計消耗 12,000 tokens（AI 讀寫文字計量單位），本機與遠端均已核對。

| 引擎 | 對話數 | 總用量 |
|---|---:|---:|
| Claude | 1 | 7,000 |
| AGY | 2 | 5,000 |

## 四、決策

本輪共記 4 筆決策，全數依分流規則執行且無多餘停頓。

| 類別 | 數量 |
|---|---:|
| auto | 4 |

## 五、品質

自動測試與審查皆一次通過，沒有漏補紅燈紀錄。

| 規格 | 結果 |
|---|---|
| 001 | 全部通過 |

## 六、sleep 推定

本次全程採一般互動模式，沒有開啟 sleep 夜間模式。

## 七、改進候選

本輪整理 1 項自動檢查改善提案，優先寫成程式把關。

| 嚴重度 | 類別 | 重點 |
|---|---|---|
| 中 | 自動檢查 | 補測試分片快取 |

---

## 附錄

### 附錄 A：完整明細

| 項目 | 說明（附錄表格不受每格十五字上限限制可以放很長的完整路徑與描述） |
|---|---|
| 明細一 | 這裡可以放非常長而且詳細的證據描述、檔案路徑與行號資訊完全不應被正文十五字規則擋下 |
"""


class TestRetroReportVersionAValidator(unittest.TestCase):
    """Validate Version A retro reports (<= 100-line body + appendix, required sections, 開發時間, jargon, <= 15-char body cells)."""

    def _run_check(self, text: str) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "spec001_retro1.md"
            report.write_text(text, encoding="utf-8")
            return subprocess.run(
                [sys.executable, str(Path(__file__).resolve().parent.parent / "tools" / "retro_filter.py"),
                 "--check-report", str(report)],
                capture_output=True, text=True, encoding="utf-8",
            )

    def test_valid_version_a_report_passes_including_long_appendix_table_cells(self):
        res = self._run_check(VALID_VERSION_A_REPORT)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("[OK]", res.stdout)

    def test_rejects_body_over_100_lines(self):
        bloated = VALID_VERSION_A_REPORT.replace("## 附錄", ("\n" * 60) + "## 附錄")
        res = self._run_check(bloated)
        self.assertNotEqual(res.returncode, 0, res.stdout)
        self.assertIn("100", res.stdout + res.stderr)

    def test_rejects_missing_section1_items_or_dev_time_breakdown(self):
        no_decide = VALID_VERSION_A_REPORT.replace("### 要使用者決定的事", "### 其他")
        res1 = self._run_check(no_decide)
        self.assertNotEqual(res1.returncode, 0, res1.stdout)
        self.assertIn("要使用者決定的事", res1.stdout + res1.stderr)

        no_dev_time = VALID_VERSION_A_REPORT.replace("## 二、開發時間", "## 二、進度").replace("等使用者回覆", "其他項目")
        res2 = self._run_check(no_dev_time)
        self.assertNotEqual(res2.returncode, 0, res2.stdout)
        self.assertIn("開發時間", res2.stdout + res2.stderr)

    def test_rejects_body_table_cell_over_15_chars_and_missing_section_conclusion(self):
        long_cell = VALID_VERSION_A_REPORT.replace("補測試分片快取", "這是一個超過十五個字的正文表格儲存格內容應該要被擋下")
        res1 = self._run_check(long_cell)
        self.assertNotEqual(res1.returncode, 0, res1.stdout)
        self.assertIn("15", res1.stdout + res1.stderr)

        no_conclusion = VALID_VERSION_A_REPORT.replace(
            "## 四、決策\n\n本輪共記 4 筆決策，全數依分流規則執行且無多餘停頓。\n",
            "## 四、決策\n",
        )
        res2 = self._run_check(no_conclusion)
        self.assertNotEqual(res2.returncode, 0, res2.stdout)
        self.assertIn("結論", res2.stdout + res2.stderr)

    def test_rejects_unexplained_jargon_on_first_appearance(self):
        unexplained = VALID_VERSION_A_REPORT.replace(
            "本輪整理 1 項自動檢查改善提案，優先寫成程式把關。",
            "本輪整理 1 項針對 worktree 的改善提案，優先寫成程式把關。",
        )
        res = self._run_check(unexplained)
        self.assertNotEqual(res.returncode, 0, res.stdout)
        self.assertIn("worktree", res.stdout + res.stderr)

    def test_retro_skill_and_pack_task_use_version_a_template_and_check_report(self):
        repo = Path(__file__).resolve().parent.parent
        skill = (repo / "skills" / "retro" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("開發時間", skill)
        self.assertIn("100 行", skill)
        self.assertIn("--check-report", skill)

    def test_check_report_equals_form_and_missing_files_fail_nonzero(self):
        script = str(Path(__file__).resolve().parent.parent / "tools" / "retro_filter.py")
        with tempfile.TemporaryDirectory() as tmp:
            valid = Path(tmp) / "ok.md"
            valid.write_text(VALID_VERSION_A_REPORT, encoding="utf-8")
            bad = Path(tmp) / "bad.md"
            bad.write_text("# 空報告\n", encoding="utf-8")
            missing = Path(tmp) / "nope.md"

            res_ok = subprocess.run(
                [sys.executable, script, f"--check-report={valid}"],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(res_ok.returncode, 0, res_ok.stdout + res_ok.stderr)
            self.assertIn("[OK]", res_ok.stdout)

            for args in (
                [f"--check-report={bad}"],
                [f"--check-report={missing}"],
                ["--check-report", str(missing)],
                ["--check-report="],
            ):
                with self.subTest(args=args):
                    res = subprocess.run(
                        [sys.executable, script, *args],
                        capture_output=True, text=True, encoding="utf-8",
                    )
                    self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
                    self.assertIn("[FAIL]", res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()
