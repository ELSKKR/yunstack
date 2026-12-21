import contextlib
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import state_ctl
from tools.state_ctl import dispatchable, render_handoff, validate_state
from tools.state_ctl import main as state_main
from tests.test_completion_report import ReadyCase, _git
from tests.git_repo import make_repo

REPO = Path(__file__).resolve().parent.parent

VALID = {
    "milestone": {"name": "v2", "base_commit": "8166edd", "usage_baseline": "週用量 13%"},
    "mode": {
        "name": "sleep", "wake_at": "2026-12-10T08:00:00+08:00",
        "contract": {"done_when": "003-report 進到 ship", "allowed": "只做 003-report、本機 commit", "stuck_minutes": 45},
    },
    "specs": [
        {"id": "001-login", "status": "active", "depends_on": []},
        {"id": "002-export", "status": "todo", "depends_on": ["001-login"]},
        {"id": "003-report", "status": "todo", "depends_on": []},
    ],
    "assumptions": [
        {"id": "A1", "text": "登入 API 回傳 JSON", "made_in": "001-login", "confirmed": False},
    ],
    "sessions": [
        {"spec": "001-login", "role": "implementer", "address": "implementer-001-login", "branch": "feat/001-login"},
    ],
    "questions": [
        {"text": "匯出檔要 CSV 還是 Excel？選錯要重做匯出頁。", "from": "002-export", "row": 2,
         "why": "兩種格式的匯出頁不同", "suggest": "CSV，Excel 也打得開"},
    ],
    "decisions": [
        {"text": "報表先只做月報", "temporary": False},
        {"text": "今晚先跳過截圖", "temporary": True},
    ],
    "next_step": "巡檢 implementer-001-login，再派 003-report",
}


def state(**changes):
    data = copy.deepcopy(VALID)
    data.update(changes)
    return data


class TestValidate(unittest.TestCase):
    def test_valid_state_passes(self):
        self.assertEqual(validate_state(VALID), [])

    def test_missing_and_unknown_top_level_keys(self):
        data = state(extra=1)
        del data["next_step"]
        errors = validate_state(data)
        self.assertTrue(any("next_step" in e for e in errors), errors)
        self.assertTrue(any("extra" in e for e in errors), errors)

    def test_bad_values_are_reported_per_field(self):
        data = state(
            mode={"name": "night", "wake_at": "明天早上"},
            specs=[
                {"id": "001-login", "status": "wip", "depends_on": ["009-ghost"]},
                {"id": "001-login", "status": "todo", "depends_on": []},
            ],
            assumptions=[{"id": "A1", "text": "x", "made_in": "009-ghost", "confirmed": "no"}],
            sessions=[{"spec": "009-ghost", "role": "boss", "address": "", "branch": ""}],
            questions=[{"text": "要不要？", "from": "001-login", "row": 3}],
        )
        errors = validate_state(data)
        for field in (
            "mode.name", "mode.wake_at", "specs[0].status", "009-ghost", "重複",
            "assumptions[0].confirmed", "sessions[0].role", "sessions[0].address",
            "sessions[0].branch", "questions[0].row",
        ):
            self.assertTrue(any(field in e for e in errors), f"missing {field} in {errors}")

    def test_spec_id_must_be_text(self):
        """: platform_ctl matches ids against the branch name, so a number broke it."""
        for bad in (5, None, ""):
            with self.subTest(bad=bad):
                errors = validate_state(state(specs=[{"id": bad, "status": "todo", "depends_on": []}]))
                self.assertTrue(any("specs[0].id" in e for e in errors), errors)

    def test_any_field_of_the_wrong_type_is_an_error_never_a_crash(self):
        """: a list id or reference raised TypeError (unhashable) before being reported.
 Every field, set to each wrong type, is either reported or still renders a handoff."""
        def fields(node, path=()):
            if isinstance(node, dict):
                for key, value in node.items():
                    yield (*path, key)
                    yield from fields(value, (*path, key))
            elif isinstance(node, list):
                for index, value in enumerate(node):
                    yield (*path, index)
                    yield from fields(value, (*path, index))

        for path in list(fields(VALID)):
            for bad in ([], ["x"], {}, {"a": 1}, 5, None, True):
                with self.subTest(path=path, bad=bad):
                    data = copy.deepcopy(VALID)
                    node = data
                    for key in path[:-1]:
                        node = node[key]
                    node[path[-1]] = bad
                    if not validate_state(data):
                        render_handoff(data)
                        dispatchable(data)

    def test_question_row_and_assumption_id_types(self):
        errors = validate_state(state(questions=[{"text": "要不要？", "from": "x", "row": True,
                                                  "why": "w", "suggest": "s"}]))
        self.assertTrue(any("questions[0].row" in e for e in errors), errors)
        errors = validate_state(state(assumptions=[{"id": ["A1"], "text": "t", "made_in": "001-login", "confirmed": True}]))
        self.assertTrue(any("assumptions[0].id" in e for e in errors), errors)

    def test_long_text_is_rejected_no_pasted_conversation(self):
        data = state(next_step="很長的對話" * 100)
        self.assertTrue(any("next_step" in e and "太長" in e for e in validate_state(data)))

    def test_wake_at_may_be_null(self):
        self.assertEqual(validate_state(state(mode={"name": "default", "wake_at": None})), [])

    def test_sleep_without_contract_fails(self):
        errors = validate_state(state(mode={"name": "sleep", "wake_at": None}))
        self.assertTrue(any("mode.contract" in e for e in errors), errors)

    def test_contract_fields_are_checked(self):
        bad = {"name": "sleep", "wake_at": None, "contract": {"done_when": "", "allowed": "只做 003", "stuck_minutes": 0}}
        errors = validate_state(state(mode=bad))
        for field in ("mode.contract.done_when", "mode.contract.stuck_minutes"):
            self.assertTrue(any(field in e for e in errors), f"missing {field} in {errors}")
        self.assertFalse(any("mode.contract.allowed" in e for e in errors), errors)

    def test_sleep_questions_need_why_and_suggestion(self):
        errors = validate_state(state(questions=[{"text": "要不要？", "from": "002-export", "row": 2}]))
        for field in ("questions[0].why", "questions[0].suggest"):
            self.assertTrue(any(field in e for e in errors), f"missing {field} in {errors}")

    def test_default_mode_questions_need_no_suggestion(self):
        data = state(mode={"name": "default", "wake_at": None}, questions=[{"text": "要不要？", "from": "002-export", "row": 2}])
        self.assertEqual(validate_state(data), [])


class TestDispatchable(unittest.TestCase):
    def test_downstream_of_unconfirmed_assumption_is_locked(self):
        data = state(specs=[
            {"id": "001-login", "status": "done", "depends_on": []},
            {"id": "002-export", "status": "todo", "depends_on": ["001-login"]},
            {"id": "003-report", "status": "todo", "depends_on": []},
        ])
        ready, reasons = dispatchable(data)
        self.assertEqual(ready, ["003-report"])
        self.assertIn("A1", reasons["002-export"])

    def test_confirmed_assumption_unlocks(self):
        data = state(specs=[
            {"id": "001-login", "status": "done", "depends_on": []},
            {"id": "002-export", "status": "todo", "depends_on": ["001-login"]},
        ])
        data["assumptions"][0]["confirmed"] = True
        ready, _ = dispatchable(data)
        self.assertEqual(ready, ["002-export"])

    def test_lock_reaches_indirect_downstream(self):
        data = state(specs=[
            {"id": "001-login", "status": "done", "depends_on": []},
            {"id": "002-export", "status": "done", "depends_on": ["001-login"]},
            {"id": "004-share", "status": "todo", "depends_on": ["002-export"]},
        ])
        ready, reasons = dispatchable(data)
        self.assertEqual(ready, [])
        self.assertIn("A1", reasons["004-share"])

    def test_spec_that_made_the_assumption_is_not_locked_by_it(self):
        data = state(specs=[{"id": "001-login", "status": "todo", "depends_on": []}])
        self.assertEqual(dispatchable(data)[0], ["001-login"])

    def test_upstream_not_done_waits(self):
        data = state(assumptions=[])
        ready, reasons = dispatchable(data)
        self.assertEqual(ready, ["003-report"])
        self.assertIn("001-login", reasons["002-export"])

    def test_old_handoff_count_no_longer_blocks(self):
        # (2026-12-10): implementers rely on --autocompact instead of handing off, so there is nothing to split on
        data = state(specs=[{"id": "003-report", "status": "todo", "depends_on": [], "handoffs": 2}])
        ready, _ = dispatchable(data)
        self.assertEqual(ready, ["003-report"])


class TestHandoff(unittest.TestCase):
    def test_next_step_is_done_without_waiting_for_the_user(self):
        first = render_handoff(VALID).split("## 下一棒第一步")[1].split("## ")[0]
        self.assertIn("不用等使用者", first)
        self.assertIn(VALID["next_step"], first)

    def test_handoff_has_every_section_and_next_step_first(self):
        text = render_handoff(VALID)
        for piece in (
            "v2", "8166edd", "週用量 13%", "sleep", "2026-12-10T08:00:00+08:00",
            "002-export", "A1", "implementer-001-login", "feat/001-login",
            "匯出檔要 CSV 還是 Excel", "報表先只做月報",
        ):
            self.assertIn(piece, text)
        self.assertLess(text.index("巡檢 implementer-001-login"), text.index("8166edd"))

    def test_handoff_prints_sleep_contract_and_suggestions(self):
        text = render_handoff(VALID)
        for piece in ("003-report 進到 ship", "只做 003-report、本機 commit", "45", "兩種格式的匯出頁不同", "CSV，Excel 也打得開"):
            self.assertIn(piece, text)

    def test_temporary_decisions_are_left_out(self):
        self.assertNotIn("今晚先跳過截圖", render_handoff(VALID))


class TestReviewTodos(unittest.TestCase):
    """todos: findings a convergence round left, written on the main branch after merging."""

    TODO = {"text": "大檔案匯出很慢，改串流", "from_spec": "001-login", "finding": "第 3 輪 app.py:9"}

    def test_old_state_without_todos_still_passes(self):
        self.assertNotIn("todos", VALID)
        self.assertEqual(validate_state(VALID), [])

    def test_well_formed_todos_pass(self):
        self.assertEqual(validate_state(state(todos=[self.TODO])), [])
        self.assertEqual(validate_state(state(todos=[])), [])

    def test_missing_fields_and_unknown_spec_are_listed(self):
        errors = validate_state(state(todos=[{"text": "x"}, {**self.TODO, "from_spec": "999-nosuch"}]))
        for piece in ("todos[0].from_spec 缺少", "todos[0].finding 缺少", "todos[1].from_spec 指到不存在的規格"):
            self.assertTrue(any(piece in e for e in errors), (piece, errors))

    def test_wrong_types_are_listed(self):
        self.assertTrue(validate_state(state(todos={"text": "x"})))
        self.assertTrue(validate_state(state(todos=["x"])))
        errors = validate_state(state(todos=[{**self.TODO, "text": None, "finding": ["x"]}]))
        self.assertTrue(any("todos[0].text" in e for e in errors), errors)
        self.assertTrue(any("todos[0].finding" in e for e in errors), errors)
        self.assertTrue(validate_state(state(todos=[{**self.TODO, "text": "長" * 301}])))

    def test_handoff_lists_every_todo(self):
        text = render_handoff(state(todos=[self.TODO, {**self.TODO, "text": "錯誤訊息改白話"}]))
        section = text.split("## 待辦（審查留下）")[1].split("\n## ")[0]
        for piece in ("大檔案匯出很慢，改串流", "錯誤訊息改白話", "001-login", "第 3 輪 app.py:9"):
            self.assertIn(piece, section)

    def test_handoff_without_todos_says_none(self):
        section = render_handoff(VALID).split("## 待辦（審查留下）")[1].split("\n## ")[0]
        self.assertEqual(section.strip(), "無")


class TestCli(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, str(REPO / "tools" / "state_ctl.py"), *args],
            capture_output=True, text=True, encoding="utf-8",
        )

    def test_init_then_handoff_writes_file_and_refuses_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = self.run_cli("init", "--project", tmp, "--milestone", "v1", "--usage", "5 小時 20%")
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            saved = json.loads((Path(tmp) / ".yunstack" / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_state(saved), [])
            again = self.run_cli("init", "--project", tmp, "--milestone", "v1", "--usage", "x")
            self.assertNotEqual(again.returncode, 0)
            done = self.run_cli("handoff", "--project", tmp)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertIn("5 小時 20%", (Path(tmp) / "HANDOFF.md").read_text(encoding="utf-8"))

    def test_invalid_state_fails_validate_and_handoff_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".yunstack").mkdir()
            (Path(tmp) / ".yunstack" / "state.json").write_text(json.dumps(state(mode={"name": "x", "wake_at": None})), encoding="utf-8")
            self.assertNotEqual(self.run_cli("validate", "--project", tmp).returncode, 0)
            self.assertNotEqual(self.run_cli("handoff", "--project", tmp).returncode, 0)
            self.assertFalse((Path(tmp) / "HANDOFF.md").exists())

    def test_dispatchable_cli_lists_ready_and_reasons(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".yunstack").mkdir()
            data = state(specs=[
                {"id": "001-login", "status": "done", "depends_on": []},
                {"id": "002-export", "status": "todo", "depends_on": ["001-login"]},
                {"id": "003-report", "status": "todo", "depends_on": []},
            ])
            (Path(tmp) / ".yunstack" / "state.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            result = self.run_cli("dispatchable", "--project", tmp)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            ready_part, _, rest = result.stdout.partition("不可派")
            self.assertIn("003-report", ready_part)
            self.assertNotIn("002-export", ready_part)
            self.assertIn("002-export", rest)


    def test_sleep_then_back_to_default_hands_over_pending_questions(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".yunstack" / "state.json"
            self.assertEqual(self.run_cli("init", "--project", tmp, "--milestone", "v2", "--usage", "x").returncode, 0)
            data = json.loads(path.read_text(encoding="utf-8"))
            data["mode"]["name"] = "sleep"
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            no_contract = self.run_cli("validate", "--project", tmp)
            self.assertNotEqual(no_contract.returncode, 0)
            self.assertIn("mode.contract", no_contract.stdout)

            slept = self.run_cli("mode", "sleep", "--project", tmp, "--done-when", "003 進 ship",
                                 "--allowed", "只做 003、本機 commit", "--stuck-minutes", "30")
            self.assertEqual(slept.returncode, 0, slept.stdout + slept.stderr)
            self.assertEqual(self.run_cli("validate", "--project", tmp).returncode, 0)

            data = json.loads(path.read_text(encoding="utf-8"))
            data["questions"] = [
                {"text": "首頁標題要叫什麼？", "from": "003-report", "row": 2, "why": "名稱人看得到", "suggest": "月報"},
                {"text": "要不要刪舊資料表？", "from": "003-report", "row": 1, "why": "刪除不可逆", "suggest": "先不刪，改名備份"},
            ]
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            woke = self.run_cli("mode", "default", "--project", tmp)
            self.assertEqual(woke.returncode, 0, woke.stdout + woke.stderr)
            for piece in ("首頁標題要叫什麼？", "月報", "要不要刪舊資料表？", "先不刪，改名備份"):
                self.assertIn(piece, woke.stdout)
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["mode"]["name"], "default")
            self.assertNotIn("contract", saved["mode"])
            self.assertEqual(len(saved["questions"]), 2)

    def test_mode_sleep_without_contract_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.run_cli("init", "--project", tmp, "--milestone", "v2", "--usage", "x")
            before = (Path(tmp) / ".yunstack" / "state.json").read_text(encoding="utf-8")
            result = self.run_cli("mode", "sleep", "--project", tmp)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("mode.contract", result.stdout)
            self.assertEqual((Path(tmp) / ".yunstack" / "state.json").read_text(encoding="utf-8"), before)


class TestAddSpec(unittest.TestCase):
    """register a spec without editing state.json by hand."""

    def _run(self, tmp, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = state_main(["add-spec", *args, "--project", tmp])
        return code, out.getvalue()

    def _specs(self, tmp):
        return json.loads((Path(tmp) / ".yunstack" / "state.json").read_text(encoding="utf-8"))["specs"]

    def test_adds_todo_spec_with_dependencies(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".yunstack").mkdir()
            data = state(specs=[{"id": "001-login", "status": "done", "depends_on": []}])
            (Path(tmp) / ".yunstack" / "state.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            code, out = self._run(tmp, "002-export", "--depends-on", "001-login")
            self.assertEqual(code, 0, out)
            self.assertEqual(self._specs(tmp)[-1], {"id": "002-export", "status": "todo", "depends_on": ["001-login"]})
            code, out = self._run(tmp, "003-report")
            self.assertEqual(code, 0, out)
            self.assertEqual(self._specs(tmp)[-1]["depends_on"], [])

    def test_refuses_duplicate_or_unknown_dependency_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".yunstack").mkdir()
            data = state(specs=[{"id": "001-login", "status": "done", "depends_on": []}])
            path = Path(tmp) / ".yunstack" / "state.json"
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            before = path.read_text(encoding="utf-8")
            for args in (("001-login",), ("002-export", "--depends-on", "999-nope")):
                with self.subTest(args=args):
                    code, out = self._run(tmp, *args)
                    self.assertEqual(code, 1, out)
                    self.assertIn("[FAIL]", out)
                    self.assertEqual(path.read_text(encoding="utf-8"), before)


class TestDropSession(unittest.TestCase):
    """sessions live in .yunstack/state/runtime.json: removing one after archive needs no hand-edited JSON."""

    def test_drops_one_session_without_touching_state_json(self):
        from tools.state_store import read_state, write_runtime
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".yunstack").mkdir()
            data = state()
            path = Path(tmp) / ".yunstack" / "state.json"
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            live = read_state(tmp)[0]
            live["sessions"] = [{"spec": None, "role": "implementer", "address": a, "branch": "b", "account": "預設",
                                 "started_at": "2026-12-19T00:00:00+08:00"} for a in ("impl-a", "impl-b")]
            write_runtime(tmp, live)
            before = path.read_bytes()
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = state_main(["drop-session", "impl-a", "--project", tmp])
            self.assertEqual(code, 0, out.getvalue())
            self.assertEqual([s["address"] for s in read_state(tmp)[0]["sessions"]], ["impl-b"])
            self.assertEqual(path.read_bytes(), before)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(state_main(["drop-session", "nobody", "--project", tmp]), 1)


class TestCliFailures(unittest.TestCase):
    def test_init_into_missing_folder_fails_without_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                [sys.executable, str(REPO / "tools" / "state_ctl.py"), "init", "--project", str(Path(tmp) / "nope"),
                 "--milestone", "v2", "--usage", "x"],
                capture_output=True, text=True, encoding="utf-8",
            )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("[FAIL]", result.stdout)
        self.assertNotIn("Traceback", result.stderr)



class TestApproval(unittest.TestCase):
    """an OK only counts for the commit it was given on."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        git = lambda *a: subprocess.run(["git", "-C", str(self.root), *a], check=True, capture_output=True, text=True).stdout.strip()
        make_repo(self.root, files={"a.txt": "1\n"})
        self.first = git("rev-parse", "HEAD")
        (self.root / "a.txt").write_text("2\n", encoding="utf-8")
        git("commit", "-qam", "two")
        self.second = git("rev-parse", "HEAD")
        data = state(mode={"name": "default", "wake_at": None})
        (self.root / ".yunstack").mkdir()
        (self.root / ".yunstack" / "state.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, str(REPO / "tools" / "state_ctl.py"), *args, "--project", str(self.root)],
            capture_output=True, text=True, encoding="utf-8",
        )

    def test_without_git_approve_says_so_without_traceback(self):
        """."""
        result = subprocess.run(
            [sys.executable, str(REPO / "tools" / "state_ctl.py"), "approve", "003-report", self.first, "--project", str(self.root)],
            capture_output=True, text=True, encoding="utf-8", env=no_git_env(),
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("找不到 git", result.stdout)
        self.assertNotIn("Traceback", result.stderr)

    def test_without_git_init_says_so_without_traceback(self):
        (self.root / ".yunstack" / "state.json").unlink()
        result = subprocess.run(
            [sys.executable, str(REPO / "tools" / "state_ctl.py"), "init", "--project", str(self.root), "--milestone", "v1",
             "--usage", "x"], capture_output=True, text=True, encoding="utf-8", env=no_git_env(),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        saved = json.loads((self.root / ".yunstack" / "state.json").read_text(encoding="utf-8"))
        self.assertIn("找不到 git", saved["milestone"]["base_commit"])

    def saved(self):
        return json.loads((self.root / ".yunstack" / "state.json").read_text(encoding="utf-8"))

    def test_approve_records_the_full_commit(self):
        result = self.run_cli("approve", "003-report", self.first[:7])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        spec = next(s for s in self.saved()["specs"] if s["id"] == "003-report")
        self.assertEqual(spec["approved_commit"], self.first)
        self.assertEqual(validate_state(self.saved()), [])

    def test_approval_same_commit_passes_short_or_long(self):
        self.run_cli("approve", "003-report", self.first)
        for given in (self.first, self.first[:8]):
            result = self.run_cli("approval", "003-report", given)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_approval_of_another_commit_fails_with_reason(self):
        self.run_cli("approve", "003-report", self.first)
        result = self.run_cli("approval", "003-report", self.second)
        self.assertEqual(result.returncode, 1)
        self.assertIn(self.first[:7], result.stdout)
        self.assertIn(self.second[:7], result.stdout)

    def test_approval_without_record_fails_with_reason(self):
        result = self.run_cli("approval", "003-report", self.first)
        self.assertEqual(result.returncode, 1)
        self.assertIn("沒有核准紀錄", result.stdout)

    def test_unknown_spec_or_commit_writes_nothing(self):
        before = self.saved()
        self.assertEqual(self.run_cli("approve", "999-nope", self.first).returncode, 1)
        result = self.run_cli("approve", "003-report", "deadbeefdeadbeef")
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.saved(), before)

    def test_approved_commit_must_be_text(self):
        data = state()
        data["specs"][0]["approved_commit"] = ""
        self.assertTrue(any("approved_commit" in e for e in validate_state(data)))


def no_git_env():
    """a PATH that holds only Python's folder, so the tool under test finds no git."""
    return {**os.environ, "PATH": str(Path(sys.executable).parent), "PYTHONIOENCODING": "utf-8"}


class TestReadyAssume(ReadyCase):
    """ready names the assume rows of decisions.md, so the main session reads them before merging."""

    DECISIONS = ("| 問題 | 選擇 | 類別 | 為什麼 |\n|---|---|---|---|\n"
                 "| 檔名 | a | auto | x |\n| 編碼 | UTF-8 | assume | 規格沒寫 |\n"
                 "| 圖示 | b | notify | y |\n| 逾時 | 30 秒 | assume | 沒人說 |\n")

    def test_assume_rows_are_counted_and_numbered(self):
        (self.spec / "decisions.md").write_text(self.DECISIONS, encoding="utf-8")
        code, out = self.ready()
        self.assertEqual(code, 0, out)
        self.assertIn("2 條 assume", out)
        self.assertIn("第 2、4 列", out)
        self.assertIn("編碼", out)

    def test_printed_even_with_the_report_switch_off(self):
        (self.spec / "decisions.md").write_text(self.DECISIONS, encoding="utf-8")
        self.write_workflow("  completion_report: false\n")
        code, out = self.ready()
        self.assertEqual(code, 0, out)
        self.assertIn("2 條 assume", out)

    def test_nothing_printed_without_decisions_or_assume(self):
        code, out = self.ready()
        self.assertNotIn("assume", out)
        (self.spec / "decisions.md").write_text(self.DECISIONS.replace("assume", "auto"), encoding="utf-8")
        code, out = self.ready()
        self.assertNotIn("assume", out)


class TestReadyHumanGate(ReadyCase):
    """review.human_merge_gate decides whether the user's OK is needed before merging."""

    def drop_approval(self):
        data = json.loads((self.root / ".yunstack" / "state.json").read_text(encoding="utf-8"))
        del data["specs"][0]["approved_commit"]
        (self.root / ".yunstack" / "state.json").write_text(json.dumps(data), encoding="utf-8")

    def test_nothing_for_the_user_to_test_needs_no_ok(self):
        self.drop_approval()
        code, out = self.ready()
        self.assertEqual(code, 0, out)

    def test_condition_left_to_the_user_needs_the_ok_and_names_it(self):
        self.need_user_test()
        code, out = self.ready()
        self.assertEqual(code, 0, out)  # the OK is recorded on this very commit
        self.drop_approval()
        code, out = self.ready()
        self.assertEqual(code, 1, out)
        self.assertIn("不准合併", out)
        self.assertIn("待人工驗收", out)
        self.assertIn("FR-002", out)

    def test_all_prs_always_waits(self):
        self.drop_approval()
        self.write_workflow("  human_merge_gate: all-prs\n")
        code, out = self.ready()
        self.assertEqual(code, 1, out)
        self.assertIn("all-prs", out)

    def test_sensitive_file_waits(self):
        workflow = self.root / ".github" / "workflows" / "ci.yml"
        workflow.parent.mkdir(parents=True)
        workflow.write_text("name: ci\n", encoding="utf-8")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "ci")
        head = _git(self.root, "rev-parse", "HEAD")
        self.prs[0]["headRefOid"] = head
        self.drop_approval()
        code, out = self.ready(commit=head)
        self.assertEqual(code, 1, out)
        self.assertIn(".github/workflows/ci.yml", out)

    def test_gate_holds_with_the_report_switch_off(self):
        self.need_user_test()
        self.drop_approval()
        self.write_workflow("  completion_report: false\n")
        code, out = self.ready()
        self.assertEqual(code, 1, out)
        self.assertIn("待人工驗收", out)


class TestReadyRemoteMode(ReadyCase):
    """pr-workflow needs a green PR; local-only asks no PR; upstream-fork never merges here."""

    def test_green_pr_passes(self):
        code, out = self.ready()
        self.assertEqual(code, 0, out)
        self.assertTrue(self.gh_calls.called)

    def test_no_pr_for_the_commit_blocks(self):
        self.prs = []
        code, out = self.ready()
        self.assertEqual(code, 1, out)
        self.assertIn("找不到", out)
        self.assertIn("PR", out)

    def test_failing_or_pending_checks_block_and_are_named(self):
        self.prs[0]["statusCheckRollup"] = [
            {"__typename": "CheckRun", "name": "fast-gate", "status": "COMPLETED", "conclusion": "FAILURE"},
            {"__typename": "CheckRun", "name": "quality-gate", "status": "IN_PROGRESS", "conclusion": ""},
            {"__typename": "StatusContext", "context": "SonarCloud Code Analysis", "state": "SUCCESS"},
        ]
        code, out = self.ready()
        self.assertEqual(code, 1, out)
        self.assertIn("fast-gate", out)
        self.assertIn("quality-gate", out)
        self.assertNotIn("SonarCloud Code Analysis（", out)

    def test_pr_without_any_check_blocks(self):
        self.prs[0]["statusCheckRollup"] = []
        code, out = self.ready()
        self.assertEqual(code, 1, out)
        self.assertIn("CI", out)

    def test_odd_gh_output_blocks_without_a_crash(self):
        self.prs[0]["statusCheckRollup"] = 3
        code, out = self.ready()
        self.assertEqual(code, 1, out)
        self.assertIn("CI", out)
        for self.prs in (3, None, {}, "x"):
            code, out = self.ready()
            self.assertEqual(code, 1, out)
            self.assertIn("不是 JSON 清單", out)

    def test_state_file_in_another_encoding_says_why(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = state_ctl.state_path(Path(tmp))
            path.parent.mkdir(parents=True)
            path.write_bytes(b"\xff\xfe")
            data, problems = state_ctl._load(Path(tmp))
        self.assertIsNone(data)
        self.assertIn("不是合法 JSON", problems[0])

    def test_quality_gate_provider_needs_its_check(self):
        self.write_workflow("", extra="cicd:\n  quality_gate:\n    provider: sonarcloud\n")
        code, out = self.ready()
        self.assertEqual(code, 1, out)
        self.assertIn("sonarcloud", out)
        self.prs[0]["statusCheckRollup"].append(
            {"__typename": "CheckRun", "name": "quality-gate", "status": "COMPLETED", "conclusion": "SUCCESS"})
        code, out = self.ready()
        self.assertEqual(code, 0, out)

    def test_gh_missing_blocks_without_traceback(self):
        self.gh_calls.side_effect = lambda root, *args: subprocess.CompletedProcess(["gh"], 127, "", "找不到 gh")
        code, out = self.ready()
        self.assertEqual(code, 1, out)
        self.assertIn("gh", out)
        self.assertNotIn("Traceback", out)

    def test_local_only_asks_no_pr(self):
        self.prs = []
        self.write_workflow("", extra="git:\n  remote_mode: local-only\n")
        code, out = self.ready()
        self.assertEqual(code, 0, out)
        self.assertFalse(self.gh_calls.called)

    def test_upstream_fork_never_merges_here(self):
        self.write_workflow("", extra="git:\n  remote_mode: upstream-fork\n")
        code, out = self.ready()
        self.assertEqual(code, 1, out)
        self.assertIn("上游", out)
        self.assertFalse(self.gh_calls.called)


class TestPrOpenAsDraft(ReadyCase):
    """ship opens the PR with a tool; git.open_as_draft true opens a draft and marks it ready
 before merging, false opens a ready PR."""

    def setUp(self):
        super().setUp()
        self.calls = []
        self.existing = None  # number of a PR already open for the branch
        self.push = mock.patch("tools.state_ctl._push", return_value=subprocess.CompletedProcess(["git"], 0, "", ""))
        self.pushed = self.push.start()
        self.addCleanup(self.push.stop)

    def fake_gh(self, root, *args):
        self.calls.append(list(args))
        if args[:2] == ("pr", "view"):
            if self.existing is None:
                return subprocess.CompletedProcess(["gh"], 1, "", "no pull requests found")
            return subprocess.CompletedProcess(["gh"], 0, json.dumps({"number": self.existing}), "")
        if args[:2] == ("pr", "list"):
            return subprocess.CompletedProcess(["gh"], 0, json.dumps(self.prs), "")
        return subprocess.CompletedProcess(["gh"], 0, "https://example.invalid/pr/7\n", "")

    def run_state(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = state_main([*args, "--project", str(self.root)])
        return code, out.getvalue()

    def created(self):
        return next(call for call in self.calls if call[:2] == ["pr", "create"])

    def test_open_as_draft_true_opens_a_draft(self):
        self.write_workflow("", extra="git:\n  open_as_draft: true\n")
        code, out = self.run_state("open-pr", "003-report")
        self.assertEqual(code, 0, out)
        self.assertTrue(self.pushed.called)
        self.assertIn("--draft", self.created())
        self.assertIn("main", self.created())

    def test_open_as_draft_false_opens_a_ready_pr(self):
        code, out = self.run_state("open-pr", "003-report")
        self.assertEqual(code, 0, out)
        self.assertNotIn("--draft", self.created())
        self.assertEqual([e for e in state_ctl.read_timeline_events(self.root) if e["event"] == "ci_start"], [])

    def test_open_as_draft_existing_pr_is_not_opened_again(self):
        self.existing = 7
        code, out = self.run_state("open-pr", "003-report")
        self.assertEqual(code, 0, out)
        self.assertIn("#7", out)
        self.assertFalse(any(call[:2] == ["pr", "create"] for call in self.calls))

    def test_open_as_draft_pr_is_marked_ready_before_merging(self):
        self.prs[0]["isDraft"] = True
        code, out = self.run_state("merge", "003-report", self.head)
        self.assertEqual(code, 0, out)
        names = [call[:2] for call in self.calls]
        self.assertLess(names.index(["pr", "ready"]), names.index(["pr", "merge"]))
        merge = next(call for call in self.calls if call[:2] == ["pr", "merge"])
        self.assertIn("--merge", merge)
        self.assertIn(self.head, merge)

    def test_open_as_draft_false_merges_without_marking_ready(self):
        code, out = self.run_state("merge", "003-report", self.head)
        self.assertEqual(code, 0, out)
        self.assertNotIn(["pr", "ready"], [call[:2] for call in self.calls])

    def test_open_as_draft_merge_refused_when_ready_fails(self):
        self.prs = []
        code, out = self.run_state("merge", "003-report", self.head)
        self.assertEqual(code, 1, out)
        self.assertNotIn(["pr", "merge"], [call[:2] for call in self.calls])



class TestUnreviewedCode(ReadyCase):
    """ready / merge / merge-pr refuse code nobody reviewed: no review at all, or a commit after the last round."""

    def commit(self, path, text="x = 1\n"):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        _git(self.root, "add", path)
        _git(self.root, "commit", "-q", "-m", path)
        self.head = _git(self.root, "rev-parse", "HEAD")
        self.prs[0]["headRefOid"] = self.head
        return self.head

    def review_md(self, *commits, path=None):
        target = path or self.spec / "review.md"
        target.write_text("# 審查\n" + "".join(f"\n## 第 {n} 輪（{c[:7]}）\n審查等級：lite\n"
                                              for n, c in enumerate(commits, 1)), encoding="utf-8")
        return target

    def run_state(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = state_main([*args, "--project", str(self.root)])
        return code, out.getvalue()

    def merged(self):
        return [c.args[1:] for c in self.gh_calls.call_args_list if c.args[1:3] == ("pr", "merge")]

    def test_code_without_any_review_blocks(self):
        self.commit("tools/a.py")
        code, out = self.ready()
        self.assertEqual(code, 1, out)
        self.assertIn("沒有審查紀錄", out)
        self.assertIn("tools/a.py", out)

    def test_code_after_the_last_round_blocks_until_a_round_covers_it(self):
        first = self.commit("tools/a.py")
        self.review_md(first)
        self.assertEqual(self.ready()[0], 0)
        second = self.commit("hooks/b.py")
        code, out = self.run_state("merge", "003-report", second)
        self.assertEqual(code, 1, out)
        self.assertIn("hooks/b.py", out)
        self.assertNotIn("tools/a.py", out)
        self.assertEqual(self.merged(), [])
        self.review_md(first, second)
        code, out = self.run_state("merge", "003-report", second)
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.merged()), 1)

    def test_documents_and_code_merged_in_from_main_need_no_review(self):
        first = self.commit("tools/a.py")
        self.review_md(first)
        self.commit("docs/note.md", "hi\n")
        _git(self.root, "checkout", "-q", "main")
        self.commit("tools/from_main.py")
        _git(self.root, "checkout", "-q", "feat/003")
        _git(self.root, "merge", "-q", "--no-edit", "main")
        self.head = _git(self.root, "rev-parse", "HEAD")
        self.prs[0]["headRefOid"] = self.head
        code, out = self.ready()
        self.assertEqual(code, 0, out)

    def test_user_ok_passes_but_still_names_the_files(self):
        self.commit("tools/a.py")
        code, out = self.run_state("ready", "003-report", self.head, "--user-ok")
        self.assertEqual(code, 0, out)
        self.assertIn("[WARN]", out)
        self.assertIn("tools/a.py", out)

    def test_bad_round_heading_or_unknown_commit_blocks_with_the_reason(self):
        self.commit("tools/a.py")
        for text, word in (("## 第 1 輪\n", "標題沒有 commit"), ("## 第 1 輪（deadbee）\n", "deadbee")):
            (self.spec / "review.md").write_text(text, encoding="utf-8")
            code, out = self.ready()
            self.assertEqual(code, 1, out)
            self.assertIn(word, out)
            self.assertNotIn("Traceback", out)

    def test_merge_pr_covers_a_branch_without_a_spec(self):
        head = self.commit("hooks/b.py")
        record = self.root / "review-of-fix.md"
        code, out = self.run_state("merge-pr", head, "--review", str(record))
        self.assertEqual(code, 1, out)
        self.assertIn("沒有審查紀錄", out)
        self.assertEqual(self.merged(), [])
        self.review_md(head, path=record)
        code, out = self.run_state("merge-pr", head, "--review", str(record))
        self.assertEqual(code, 0, out)
        self.assertIn(head, self.merged()[0])

    def test_merging_records_how_long_ci_ran_not_how_long_the_pr_was_open(self):
        head = self.commit("tools/a.py")
        record = self.review_md(head)
        self.prs[0]["statusCheckRollup"] = [
            {"name": "fast", "status": "COMPLETED", "conclusion": "SUCCESS",
             "startedAt": "2026-12-16T05:30:40Z", "completedAt": "2026-12-16T05:32:40Z"},
            {"name": "slow", "status": "COMPLETED", "conclusion": "SUCCESS",
             "startedAt": "2026-12-16T05:32:44Z", "completedAt": "2026-12-16T05:33:55Z"},
            {"context": "no times", "state": "SUCCESS"},
            {"name": "unset", "status": "COMPLETED", "conclusion": "SUCCESS", "startedAt": "0001-01-01T00:00:00Z",
             "completedAt": "0001-01-01T00:00:00Z"},
            {"name": "no end", "status": "COMPLETED", "conclusion": "SUCCESS", "startedAt": "2026-12-16T05:30:00Z",
             "completedAt": "0001-01-01T00:00:00Z"},  # out of range for this machine's clock: must not crash after the merge
        ]
        for args, spec in ((("merge", "003-report", head), "003-report"), (("merge-pr", head, "--review", str(record)), None)):
            state_ctl.timeline_path(self.root).unlink(missing_ok=True)
            code, out = self.run_state(*args)
            self.assertEqual(code, 0, out)
            ci = [e for e in state_ctl.read_timeline_events(self.root) if e["event"].startswith("ci_")]
            self.assertEqual([(e["event"], e["_dt"].timestamp(), e.get("spec")) for e in ci],
                             [("ci_start", state_ctl.parse_time("2026-12-16T05:30:40Z").timestamp(), spec),
                              ("ci_end", state_ctl.parse_time("2026-12-16T05:33:55Z").timestamp(), spec)])

    def test_merge_pr_waits_for_green_ci_and_for_the_user_on_sensitive_files(self):
        head = self.commit("bootstrap.py")
        record = self.review_md(head, path=self.root / "review-of-fix.md")
        code, out = self.run_state("merge-pr", head, "--review", str(record))
        self.assertEqual(code, 1, out)
        self.assertIn("bootstrap.py", out)
        self.prs[0]["statusCheckRollup"][0]["conclusion"] = "FAILURE"
        code, out = self.run_state("merge-pr", head, "--review", str(record), "--user-ok")
        self.assertEqual(code, 1, out)  # the user's OK never covers a red CI
        self.assertIn("fast-gate", out)
        self.prs[0]["statusCheckRollup"][0]["conclusion"] = "SUCCESS"
        code, out = self.run_state("merge-pr", head, "--review", str(record), "--user-ok")
        self.assertEqual(code, 0, out)


class TestHandoffCi(ReadyCase):
    """The handoff looks up every open PR's CI itself, so a red one cannot go unmentioned."""

    def handoff(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = state_main(["handoff", "--project", str(self.root)])
        self.assertEqual(code, 0, out.getvalue())
        return (self.root / "HANDOFF.md").read_text(encoding="utf-8")

    def test_green_red_running_and_missing_checks(self):
        def pr(number, *checks):
            return {"number": number, "title": f"t{number}", "headRefOid": self.head, "statusCheckRollup": [
                {"name": name, "status": status, "conclusion": conclusion} for name, status, conclusion in checks]}
        self.prs = [pr(1, ("fast", "COMPLETED", "SUCCESS")),
                    pr(2, ("fast", "COMPLETED", "FAILURE"), ("slow", "IN_PROGRESS", "")),
                    pr(3, ("slow", "IN_PROGRESS", "")), pr(4),
                    pr(5, ("same", "COMPLETED", "FAILURE"), ("same", "IN_PROGRESS", "")),
                    {"number": 6, "headRefOid": self.head, "statusCheckRollup": 3}]
        text = self.handoff()
        self.assertIn("[FAIL]", next(l for l in text.splitlines() if l.startswith("- PR #5")))
        self.assertIn("還沒有", next(l for l in text.splitlines() if l.startswith("- PR #6")))
        lines = {n: next(l for l in text.splitlines() if l.startswith(f"- PR #{n}")) for n in (1, 2, 3, 4)}
        self.assertIn("全過", lines[1])
        self.assertIn("[FAIL]", lines[2])
        self.assertIn("fast", lines[2])
        self.assertIn("還在跑", lines[3])
        self.assertNotIn("[FAIL]", lines[3])
        self.assertIn("還沒有", lines[4])

    def test_no_pr_no_gh_or_odd_output_still_writes_the_handoff(self):
        self.prs = []
        self.assertIn("沒有開啟中的 PR", self.handoff())
        for result in ((127, "", "找不到 gh"), (0, "{not json", ""), (0, "[3]", "")):
            self.gh_calls.side_effect = lambda root, *args, _r=result, **kw: subprocess.CompletedProcess(["gh"], *_r)
            text = self.handoff()
            self.assertIn("## PR 與 CI", text)
            self.assertNotIn("全過", text)

    def test_local_only_never_calls_gh(self):
        self.write_workflow("", extra="git:\n  remote_mode: local-only\n")
        self.handoff()
        self.assertFalse(self.gh_calls.called)


class TestMergeAlreadyOnMain(ReadyCase):
    """: merge on a spec already on the main branch has nothing to merge, whatever the commit."""

    def test_merged_spec_with_a_bad_commit_merges_nothing(self):
        """fix3: "on the main branch" is about the commit, so a bad commit is a failure, still merging nothing."""
        old = self.root / "specs" / "001-old"
        _git(self.root, "checkout", "-q", "main")
        old.mkdir(parents=True)
        (old / "spec.md").write_text("# 001\n", encoding="utf-8")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "001 merged long ago")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = state_main(["merge", "001-old", "bad-ref", "--project", str(self.root)])
        self.assertEqual(code, 1, out.getvalue() + err.getvalue())
        self.assertNotIn("已在主幹", out.getvalue())
        self.assertFalse(any(call.args[1:3] == ("pr", "merge") for call in self.gh_calls.call_args_list))


class TestSpecWrittenOnMainFirst(ReadyCase):
    """fix3: spec_writer commits spec.md on the main branch before the feature branch starts, so spec.md on main
 does not mean merged: only the commit being merged decides (are not skipped)."""

    def setUp(self):
        super().setUp()
        _git(self.root, "checkout", "-q", "main")
        self.early = self.root / "specs" / "006-early"
        self.early.mkdir(parents=True)
        (self.early / "spec.md").write_text("# 006\n", encoding="utf-8")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "006-early written on main")
        _git(self.root, "checkout", "-q", "-b", "feat/006")
        (self.early / "overview.md").write_text("改前：A。改後：B。\n", encoding="utf-8")
        (self.early / "report.html").write_text("<html></html>\n", encoding="utf-8")
        (self.early / "proof.md").write_text("## FR-002 畫面\n- 待人工驗收：要真機\n", encoding="utf-8")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "006 work on its branch")
        self.head = _git(self.root, "rev-parse", "HEAD")
        self.prs[0]["headRefOid"] = self.head
        data = json.loads((self.root / ".yunstack" / "state.json").read_text(encoding="utf-8"))
        data["specs"].append({"id": "006-early", "status": "active", "depends_on": []})
        (self.root / ".yunstack" / "state.json").write_text(json.dumps(data), encoding="utf-8")

    def test_branch_commit_not_on_main_waits_for_the_users_ok(self):
        code, out = self.ready(spec="006-early")
        self.assertEqual(code, 1, out)
        self.assertNotIn("已在主幹", out)
        self.assertIn("待人工驗收", out)

    def test_branch_commit_not_on_main_needs_the_pr(self):
        (self.early / "proof.md").unlink()
        _git(self.root, "commit", "-q", "-am", "nothing left to the user")
        self.head = _git(self.root, "rev-parse", "HEAD")
        self.prs = []
        code, out = self.ready(spec="006-early")
        self.assertEqual(code, 1, out)
        self.assertNotIn("已在主幹", out)
        self.assertIn("不准合併", out)

    def test_merge_goes_on_to_the_pr(self):
        data = json.loads((self.root / ".yunstack" / "state.json").read_text(encoding="utf-8"))
        data["specs"][-1]["approved_commit"] = self.head
        (self.root / ".yunstack" / "state.json").write_text(json.dumps(data), encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = state_main(["merge", "006-early", self.head, "--project", str(self.root)])
        self.assertEqual(code, 0, out.getvalue())
        self.assertTrue(any(call.args[1:3] == ("pr", "merge") for call in self.gh_calls.call_args_list))

    def test_commit_already_on_main_has_nothing_to_merge(self):
        _git(self.root, "checkout", "-q", "main")
        _git(self.root, "merge", "-q", "--no-ff", "-m", "merge 006", "feat/006")
        code, out = self.ready(spec="006-early", commit=self.head)
        self.assertEqual(code, 0, out)
        self.assertIn("已在主幹", out)


class TestWorktreeState(unittest.TestCase):
    """tools run in a linked git worktree read and write the main repo's .yunstack/state.json,
 never creating or touching state.json inside the worktree, while ready/open-pr/merge still read the worktree."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        tmp = Path(self._tmp.name)
        self.main = make_repo(tmp / "main", files={
            ".yunstack/workflow.yaml": "preset: personal-app\ngit:\n  remote_mode: local-only\nreview:\n  completion_report: false\n",
            "app.py": "v = 1\n",
        })
        self.state_file = self.main / ".yunstack" / "state.json"
        self.state_file.write_text(json.dumps(state(
            mode={"name": "default", "wake_at": None},
            specs=[{"id": "005-wt", "status": "active", "depends_on": []}],
            assumptions=[],
            sessions=[{"spec": "005-wt", "role": "implementer", "address": "impl-005", "branch": "feat/005-wt"}],
            questions=[],
        ), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.wt = tmp / "wt-005"
        _git(self.main, "worktree", "add", "-q", "-b", "feat/005-wt", str(self.wt))
        spec = self.wt / "specs" / "005-wt"
        spec.mkdir(parents=True)
        (spec / "spec.md").write_text("# 005 wt\n", encoding="utf-8")
        (spec / "proof.md").write_text("## FR-001\n- 待人工驗收：示範\n", encoding="utf-8")
        _git(self.wt, "add", "-A")
        _git(self.wt, "commit", "-q", "-m", "work on worktree")
        self.wt_head = _git(self.wt, "rev-parse", "HEAD")

    def run_wt(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = state_main([*args, "--project", str(self.wt)])
        return code, out.getvalue()

    def test_state_ctl_commands_use_main_state_and_worktree_spec(self):
        wt_state = self.wt / ".yunstack" / "state.json"
        self.assertFalse(wt_state.exists())
        self.assertEqual(self.run_wt("validate")[0], 0)
        self.assertEqual(self.run_wt("dispatchable")[0], 0)
        handoff_out = self.wt / "HANDOFF.md"
        self.assertEqual(self.run_wt("handoff", "--out", str(handoff_out))[0], 0)
        self.assertIn("005-wt", handoff_out.read_text(encoding="utf-8"))

        code, out = self.run_wt("mode", "sleep", "--done-when", "done", "--allowed", "local", "--stuck-minutes", "30")
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(self.state_file.read_text(encoding="utf-8"))["mode"]["name"], "sleep")
        self.assertFalse(wt_state.exists())

        from hooks.safety_guard import load_mode
        mode_name, notes = load_mode(self.wt)
        self.assertEqual((mode_name, notes), ("sleep", []))

        self.assertEqual(self.run_wt("mode", "default")[0], 0)
        code, out = self.run_wt("ready", "005-wt", self.wt_head)
        self.assertEqual(code, 1, out)  # proof.md in worktree has 待人工驗收
        self.assertIn("待人工驗收", out)

        code, out = self.run_wt("approve", "005-wt", self.wt_head)
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(self.state_file.read_text(encoding="utf-8"))["specs"][0]["approved_commit"], self.wt_head)
        self.assertFalse(wt_state.exists())

        self.assertEqual(self.run_wt("approval", "005-wt", self.wt_head)[0], 0)
        code, out = self.run_wt("ready", "005-wt", self.wt_head)
        self.assertEqual(code, 0, out)
        code, out = self.run_wt("merge", "005-wt", self.wt_head)
        self.assertEqual(code, 0, out)
        self.assertFalse(wt_state.exists())

    def test_cost_reads_baseline_from_main_repo_when_run_in_worktree(self):
        from tools.cost import main as cost_main, make_baseline
        import datetime as dt
        data = json.loads(self.state_file.read_text(encoding="utf-8"))
        since = dt.datetime(2026, 12, 1, 10, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))
        data["milestone"]["usage_baseline"] = make_baseline(since)
        self.state_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        from tests.test_cost import assistant, usage, write_jsonl
        from tools.transcripts import project_key
        cfg_dir = Path(self._tmp.name) / "claude-cfg"
        write_jsonl(cfg_dir / "projects" / project_key(self.wt) / "aaa.jsonl", [
            assistant("u1", "m1", "claude-opus-5-5", usage(10, 0, 0, 5)),
        ], mtime=1000)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cost_main(["report", "--project", str(self.wt), "--config-dir", str(cfg_dir),
                              "--agy-dir", str(Path(self._tmp.name) / "no-agy")])
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn("合計 15 tokens", out.getvalue())


class TestRetroAutoRun(ReadyCase):
    """state_ctl ready/merge prints auto-dispatch retro_writer reminder iff retro.auto_run is true."""

    def test_retro_auto_run_true_prints_reminder_false_stays_quiet(self):
        self.write_workflow(
            "preset: personal-app\ngit:\n  remote_mode: local-only\n"
            "review:\n  completion_report: false\nretro:\n  auto_run: false\n"
        )
        code, out = self.ready()
        self.assertEqual(code, 0, out)
        self.assertNotIn("retro_writer", out)

        self.write_workflow(
            "preset: personal-app\ngit:\n  remote_mode: local-only\n"
            "review:\n  completion_report: false\nretro:\n  auto_run: true\n"
        )
        code, out = self.ready()
        self.assertEqual(code, 0, out)
        self.assertIn("retro_writer", out)
        self.assertIn("retro.auto_run", out)

        out_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf):
            code = state_main(["merge", "003-report", self.head, "--project", str(self.root)])
        self.assertEqual(code, 0, out_buf.getvalue())
        self.assertIn("retro_writer", out_buf.getvalue())


class TestPostMergeMarkerStateCtl(ReadyCase):
    """「合併後驗證」 does not require user approval (state_ctl approve) and prints a
 post-merge checklist for the main session."""

    def test_post_merge_marker_allows_merge_without_approve_and_prints_checklist(self):
        self.write_workflow(
            "preset: personal-app\ngit:\n  remote_mode: local-only\nreview:\n  completion_report: false\n"
        )
        (self.spec / "proof.md").write_text(
            "## FR-004 主幹架構圖\n- 合併後驗證：合併後在主幹補齊 roles.yaml 再執行 --roles\n",
            encoding="utf-8",
        )
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "post-merge marker proof")
        self.head = _git(self.root, "rev-parse", "HEAD")

        code, out = self.ready()
        self.assertEqual(code, 0, out)
        self.assertIn("不用等使用者測", out)
        self.assertIn("合併後驗證", out)
        self.assertIn("FR-004", out)

        out_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf):
            code = state_main(["merge", "003-report", self.head, "--project", str(self.root)])
        self.assertEqual(code, 0, out_buf.getvalue())
        self.assertIn("FR-004", out_buf.getvalue())

        # Adding 待人工驗收 still requires approve
        (self.spec / "proof.md").write_text(
            "## FR-004 主幹架構圖\n- 合併後驗證：合併後在主幹驗\n\n## FR-005 真機\n- 待人工驗收：要使用者實測\n",
            encoding="utf-8",
        )
        _git(self.root, "commit", "-q", "-am", "also human test")
        self.head = _git(self.root, "rev-parse", "HEAD")
        code, out = self.ready()
        self.assertEqual(code, 1, out)
        self.assertIn("待人工驗收", out)


class TestDefaultModeAssumptionReminder(unittest.TestCase):
    """In default mode, unconfirmed assumptions print a clear reminder to use questions instead."""

    def _run(self, root, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = state_main([*args, "--project", str(root)])
        return code, out.getvalue()

    def test_warns_on_unconfirmed_assumptions_in_default_mode_and_stays_quiet_in_sleep_or_confirmed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".yunstack").mkdir()
            data = state(
                mode={"name": "default", "wake_at": None},
                assumptions=[{"id": "A1", "text": "引擎選項", "made_in": "001-login", "confirmed": False}],
            )
            (root / ".yunstack" / "state.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

            for cmd in (("validate",), ("dispatchable",), ("handoff", "--out", str(root / "H.md"))):
                with self.subTest(cmd=cmd):
                    code, out = self._run(root, *cmd)
                    self.assertEqual(code, 0, out)
                    self.assertIn("[WARN]", out)
                    self.assertIn("questions", out)
                    self.assertIn("A1", out)

            # Confirmed assumptions do not warn
            data["assumptions"][0]["confirmed"] = True
            (root / ".yunstack" / "state.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            code, out = self._run(root, "validate")
            self.assertEqual(code, 0, out)
            self.assertNotIn("questions", out)

            # Sleep mode unconfirmed assumptions do not warn
            data["mode"] = {
                "name": "sleep", "wake_at": None,
                "contract": {"done_when": "done", "allowed": "local", "stuck_minutes": 30},
            }
            data["assumptions"][0]["confirmed"] = False
            data["questions"] = []
            (root / ".yunstack" / "state.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            code, out = self._run(root, "validate")
            self.assertEqual(code, 0, out)
            self.assertNotIn("questions", out)


class TestConsecutiveSpecsHandoffReminder(ReadyCase):
    """After delivering 2+ specs in one main session, state_ctl warns to handoff even when auto_handoff is false, and resets after handoff."""

    extra = "runtime:\n  auto_handoff: false\n"

    def _run_state(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = state_main([*args, "--project", str(self.root)])
        return code, out.getvalue()

    def test_reminds_handoff_at_two_delivered_specs_even_when_auto_handoff_off_and_resets_after_handoff(self):
        # 1 done spec: auto_handoff=false stays silent
        code, out = self.ready()
        self.assertEqual(code, 0, out)
        self.assertNotIn("handoff", out)

        # Mark 2 specs delivered in state.json -> both validate and ready print handoff reminder even with auto_handoff: false
        data = json.loads((self.root / ".yunstack" / "state.json").read_text(encoding="utf-8"))
        data["specs"].append({"id": "002-second", "status": "done", "depends_on": []})
        (self.root / ".yunstack" / "state.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

        code_v, out_v = self._run_state("validate")
        self.assertEqual(code_v, 0, out_v)
        self.assertIn("handoff", out_v)
        self.assertIn("2", out_v)

        code_r, out_r = self.ready()
        self.assertEqual(code_r, 0, out_r)
        self.assertIn("handoff", out_r)

        # Running handoff resets the counter so subsequent validate/ready stay quiet until 2 more are delivered
        code_h, out_h = self._run_state("handoff", "--out", str(self.root / "HANDOFF.md"))
        self.assertEqual(code_h, 0, out_h)

        code_v2, out_v2 = self._run_state("validate")
        self.assertEqual(code_v2, 0, out_v2)
        self.assertNotIn("handoff", out_v2)

        code_r2, out_r2 = self.ready()
        self.assertEqual(code_r2, 0, out_r2)
        self.assertNotIn("handoff", out_r2)


class TestHandoffCountsFixPrs(unittest.TestCase):
    """Small fix PRs merged with merge-pr count toward the handoff reminder together with delivered specs."""

    def data(self, specs=0, prs=0):
        data = state(specs=[{"id": f"00{n}-x", "status": "done", "depends_on": []} for n in range(specs)],
                     assumptions=[], sessions=[], questions=[])
        data["milestone"]["handoff_done_specs"] = []
        data["milestone"]["prs_merged_since_handoff"] = prs
        return data

    def test_one_spec_and_one_pr_reach_the_limit_and_both_counts_are_named(self):
        warnings = state_ctl.consecutive_handoff_warnings(self.data(specs=1, prs=1))
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("handoff", warnings[0])
        self.assertIn("規格 1 次", warnings[0])
        self.assertIn("PR 1 次", warnings[0])

    def test_two_prs_alone_reach_the_limit_one_alone_does_not(self):
        self.assertTrue(state_ctl.consecutive_handoff_warnings(self.data(prs=2)))
        self.assertEqual(state_ctl.consecutive_handoff_warnings(self.data(prs=1)), [])
        self.assertEqual(state_ctl.consecutive_handoff_warnings(self.data(specs=1)), [])
        self.assertIn("規格 2 次", state_ctl.consecutive_handoff_warnings(self.data(specs=2))[0])

    def test_the_pr_counter_is_validated(self):
        for bad in (-1, True, "2", None, 1.5):
            with self.subTest(bad=bad):
                errors = validate_state(self.data(prs=bad))
                self.assertTrue(any("prs_merged_since_handoff" in e for e in errors), errors)
        self.assertEqual(validate_state(self.data(prs=3)), [])


class TestMergePrCountsTowardHandoff(ReadyCase):
    extra = "runtime:\n  auto_handoff: false\n"

    def run_state(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = state_main([*args, "--project", str(self.root)])
        return code, out.getvalue()

    def test_merge_pr_adds_one_warns_with_both_counts_and_handoff_resets(self):
        target = self.root / "hooks" / "fix.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x = 1\n", encoding="utf-8")
        _git(self.root, "add", "hooks/fix.py")
        _git(self.root, "commit", "-q", "-m", "fix")
        head = _git(self.root, "rev-parse", "HEAD")
        self.prs[0]["headRefOid"] = head
        record = self.root / "review-of-fix.md"
        record.write_text(f"# 審查\n\n## 第 1 輪（{head[:7]}）\n審查等級：lite\n", encoding="utf-8")
        state_file = self.root / ".yunstack" / "state.json"
        before = json.loads(state_file.read_text(encoding="utf-8"))
        specs_before = state_ctl.consecutive_delivered_count(before)

        code, out = self.run_state("merge-pr", head, "--review", str(record))
        self.assertEqual(code, 0, out)
        after = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertEqual(after["milestone"]["prs_merged_since_handoff"], 1)
        if specs_before + 1 >= state_ctl.CONSECUTIVE_SPECS_HANDOFF_LIMIT:
            self.assertIn("handoff", out)
            self.assertIn(f"規格 {specs_before} 次", out)
            self.assertIn("PR 1 次", out)

        code_h, out_h = self.run_state("handoff", "--out", str(self.root / "HANDOFF.md"))
        self.assertEqual(code_h, 0, out_h)
        reset = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertEqual(reset["milestone"]["prs_merged_since_handoff"], 0)
        code_v, out_v = self.run_state("validate")
        self.assertEqual(code_v, 0, out_v)
        self.assertNotIn("handoff", out_v)

    def test_a_refused_merge_pr_does_not_count(self):
        head = _git(self.root, "rev-parse", "HEAD")
        self.prs[0]["statusCheckRollup"][0]["conclusion"] = "FAILURE"
        code, out = self.run_state("merge-pr", head, "--review", str(self.root / "missing-review.md"))
        self.assertEqual(code, 1, out)
        state_file = self.root / ".yunstack" / "state.json"
        data = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertEqual(data["milestone"].get("prs_merged_since_handoff", 0), 0, out)


class TestUsageBaselineIso(unittest.TestCase):
    """state_ctl init and baseline always store an ISO 8601 timestamp (keeping optional note), and validate warns on invalid baseline."""

    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = state_main(list(args))
        return code, out.getvalue()

    def test_init_auto_prepends_iso_timestamp_and_preserves_note(self):
        from tools.cost import parse_baseline

        with tempfile.TemporaryDirectory() as tmp:
            code, out = self.run_cli("init", "--project", tmp, "--milestone", "v1", "--usage", "5 小時 20%")
            self.assertEqual(code, 0, out)
            saved = json.loads((Path(tmp) / ".yunstack" / "state.json").read_text(encoding="utf-8"))
            baseline = saved["milestone"]["usage_baseline"]
            self.assertIsNotNone(parse_baseline(baseline), baseline)
            self.assertIn("5 小時 20%", baseline)

        with tempfile.TemporaryDirectory() as tmp:
            code, out = self.run_cli("init", "--project", tmp, "--milestone", "v1")
            self.assertEqual(code, 0, out)
            saved = json.loads((Path(tmp) / ".yunstack" / "state.json").read_text(encoding="utf-8"))
            self.assertIsNotNone(parse_baseline(saved["milestone"]["usage_baseline"]))

        with tempfile.TemporaryDirectory() as tmp:
            given = "2026-12-01T10:00:00+08:00 既有備註"
            code, out = self.run_cli("init", "--project", tmp, "--milestone", "v1", "--usage", given)
            self.assertEqual(code, 0, out)
            saved = json.loads((Path(tmp) / ".yunstack" / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["milestone"]["usage_baseline"], given)

    def test_baseline_subcommand_updates_iso_timestamp_and_validate_warns_on_legacy(self):
        from tools.cost import parse_baseline

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".yunstack").mkdir()
            legacy = state(milestone={"name": "v2", "base_commit": "abc1234", "usage_baseline": "手寫舊基準"})
            (root / ".yunstack" / "state.json").write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")

            code_v, out_v = self.run_cli("validate", "--project", str(root))
            self.assertEqual(code_v, 0, out_v)
            self.assertIn("[WARN]", out_v)
            self.assertIn("usage_baseline", out_v)

            code_bad, out_bad = self.run_cli("baseline", "--project", str(root), "--at", "not-a-time")
            self.assertEqual(code_bad, 1, out_bad)
            self.assertIn("[FAIL]", out_bad)

            code_b, out_b = self.run_cli(
                "baseline", "--project", str(root), "--at", "2026-12-14T12:00:00+08:00", "--note", "新里程碑",
            )
            self.assertEqual(code_b, 0, out_b)
            updated = json.loads((root / ".yunstack" / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(updated["milestone"]["usage_baseline"], "2026-12-14T12:00:00+08:00 新里程碑")
            self.assertIsNotNone(parse_baseline(updated["milestone"]["usage_baseline"]))

            code_v2, out_v2 = self.run_cli("validate", "--project", str(root))
            self.assertEqual(code_v2, 0, out_v2)
            self.assertNotIn("usage_baseline", out_v2)

    def test_baseline_can_repair_empty_or_missing_usage_baseline(self):
        for broken in ("", None):
            with self.subTest(usage_baseline=broken), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / ".yunstack").mkdir()
                ms = {"name": "v2", "base_commit": "abc1234"}
                if broken is not None:
                    ms["usage_baseline"] = broken
                data = state(milestone=ms)
                (root / ".yunstack" / "state.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

                code, out = self.run_cli(
                    "baseline", "--project", str(root), "--at", "2026-12-14T15:00:00+08:00", "--note", "repaired",
                )
                self.assertEqual(code, 0, out)
                self.assertIn("[OK]", out)
                saved = json.loads((root / ".yunstack" / "state.json").read_text(encoding="utf-8"))
                self.assertEqual(saved["milestone"]["usage_baseline"], "2026-12-14T15:00:00+08:00 repaired")

    def test_mark_rejects_nonexistent_project_without_creating_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            ghost = Path(tmp) / "does-not-exist" / "nested"
            code, out = self.run_cli("mark", "spec_start", "--project", str(ghost))
            self.assertEqual(code, 1, out)
            self.assertIn("[FAIL]", out)
            self.assertFalse(ghost.exists(), "mark must not create a missing --project directory")

    def test_read_timeline_events_returns_empty_list_for_missing_project(self):
        from tools.state_ctl import read_timeline_events

        with tempfile.TemporaryDirectory() as tmp:
            ghost = Path(tmp) / "missing-project"
            self.assertEqual(read_timeline_events(ghost), [])
            self.assertFalse(ghost.exists())


class TestHandoffReminderAfterMerge(ReadyCase):
    """Every successful merge ends with a separate handoff block naming the handoff command; failures and
 nothing-to-merge print none. runtime.auto_handoff only changes the wording, never silences it."""

    def run_state(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = state_main([*args, "--project", str(self.root)])
        return code, out.getvalue()

    def assert_reminder_last(self, out, now):
        self.assertIn(state_ctl.HANDOFF_REMINDER_MARK, out)
        tail = out[out.rindex(state_ctl.HANDOFF_REMINDER_MARK):]
        self.assertNotIn("[OK]", tail, out)
        self.assertNotIn("[INFO]", tail, out)
        self.assertIn("state_ctl.py handoff", tail)
        self.assertIn("起新主 session 接手", tail)
        if now:
            self.assertIn("現在換手", tail)
            self.assertNotIn("建議現在換手", tail)
        else:
            self.assertIn("建議現在換手", tail)

    def test_pr_workflow_merge_ends_with_the_reminder_on_and_off(self):
        for flag, now in (("true", True), ("false", False)):
            with self.subTest(auto_handoff=flag):
                self.write_workflow("", extra=f"runtime:\n  auto_handoff: {flag}\n")
                code, out = self.run_state("merge", "003-report", self.head)
                self.assertEqual(code, 0, out)
                self.assertIn("已合併 PR #7", out)
                self.assert_reminder_last(out, now)

    def test_reminder_comes_on_the_first_delivery(self):
        self.write_workflow("", extra="runtime:\n  auto_handoff: false\n")
        code, out = self.run_state("merge", "003-report", self.head)
        self.assertEqual(code, 0, out)
        data = json.loads((self.root / ".yunstack" / "state.json").read_text(encoding="utf-8"))
        data["milestone"]["delivered_since_handoff"] = 0
        data["milestone"]["handoff_done_specs"] = [s["id"] for s in data["specs"]]
        (self.root / ".yunstack" / "state.json").write_text(json.dumps(data), encoding="utf-8")
        code, out = self.run_state("merge", "003-report", self.head)
        self.assertEqual(code, 0, out)
        self.assert_reminder_last(out, now=False)

    def test_local_only_merge_ends_with_the_reminder(self):
        for flag, now in (("true", True), ("false", False)):
            with self.subTest(auto_handoff=flag):
                self.write_workflow("", extra=f"git:\n  remote_mode: local-only\nruntime:\n  auto_handoff: {flag}\n")
                code, out = self.run_state("merge", "003-report", self.head)
                self.assertEqual(code, 0, out)
                self.assertIn("git merge --no-ff", out)
                self.assert_reminder_last(out, now)

    def test_merge_pr_ends_with_the_same_reminder(self):
        target = self.root / "hooks" / "fix.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x = 1\n", encoding="utf-8")
        _git(self.root, "add", "hooks/fix.py")
        _git(self.root, "commit", "-q", "-m", "fix")
        head = _git(self.root, "rev-parse", "HEAD")
        self.prs[0]["headRefOid"] = head
        record = self.root / "review-of-fix.md"
        record.write_text(f"# 審查\n\n## 第 1 輪（{head[:7]}）\n審查等級：lite\n", encoding="utf-8")
        for flag, now in (("true", True), ("false", False)):
            with self.subTest(auto_handoff=flag):
                self.write_workflow("", extra=f"runtime:\n  auto_handoff: {flag}\n")
                code, out = self.run_state("merge-pr", head, "--review", str(record))
                self.assertEqual(code, 0, out)
                self.assert_reminder_last(out, now)

    def test_failed_merges_print_no_reminder(self):
        self.prs = []
        code, out = self.run_state("merge", "003-report", self.head)
        self.assertEqual(code, 1, out)
        self.assertNotIn(state_ctl.HANDOFF_REMINDER_MARK, out)
        self.prs = [{"number": 7, "headRefOid": self.head, "isDraft": False,
                     "statusCheckRollup": [{"__typename": "CheckRun", "name": "fast-gate", "status": "COMPLETED",
                                            "conclusion": "SUCCESS"}]}]
        self.gh_calls.side_effect = lambda root, *args, **kw: (
            subprocess.CompletedProcess(["gh"], 1, "", "merge refused") if args[:2] == ("pr", "merge")
            else self.fake_gh(root, *args))
        code, out = self.run_state("merge", "003-report", self.head)
        self.assertEqual(code, 1, out)
        self.assertIn("合併 PR #7 失敗", out)
        self.assertNotIn(state_ctl.HANDOFF_REMINDER_MARK, out)
        code, out = self.run_state("merge-pr", self.head, "--review", str(self.root / "missing-review.md"))
        self.assertEqual(code, 1, out)
        self.assertNotIn(state_ctl.HANDOFF_REMINDER_MARK, out)

    def test_spec_already_on_main_prints_no_reminder(self):
        _git(self.root, "checkout", "-q", "main")
        _git(self.root, "merge", "-q", "--no-ff", "-m", "merge 003", self.head)
        code, out = self.run_state("merge", "003-report", self.head)
        self.assertEqual(code, 0, out)
        self.assertIn("已在主幹", out)
        self.assertNotIn(state_ctl.HANDOFF_REMINDER_MARK, out)


class TestUnreportedSessions(ReadyCase):
    """A merged spec and a handoff name the sub-sessions nobody reported as accepted yet; neither is blocked by it."""
    run_state = TestHandoffReminderAfterMerge.run_state
    ROWS = [("003-report", "implementer", "impl-003"), ("003-report", "notifier_summary", "sum-003"),
            ("001-login", "implementer", "impl-001"), ("002-export", "spec_writer", "writer-002"),
            (None, "advisor", "advisor-1"), (None, "coordinator", "main-1")]

    def setUp(self):
        super().setUp()
        data = copy.deepcopy(VALID)
        data["specs"][0]["status"] = "done"
        data["sessions"] = [{"spec": spec, "role": role, "address": name, "branch": "b"} for spec, role, name in self.ROWS]
        (self.root / ".yunstack" / "state.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def named(self, out):
        import re
        return re.findall(r"platform_ctl\.py.* accept (\S+)", out)

    def test_merge_names_every_session_of_that_spec_before_the_handoff_block(self):
        for mode in ("pr-workflow", "local-only"):
            with self.subTest(remote_mode=mode):
                self.write_workflow("", extra=f"git:\n  remote_mode: {mode}\n")
                code, out = self.run_state("merge", "003-report", self.head)
                self.assertEqual(code, 0, out)
                self.assertEqual(self.named(out), ["impl-003", "sum-003"])
                self.assertIn("impl-003（implementer）", out)
                self.assertLess(out.index("accept sum-003"), out.index(state_ctl.HANDOFF_REMINDER_MARK))

    def test_a_failed_merge_names_none(self):
        self.prs = []
        code, out = self.run_state("merge", "003-report", self.head)
        self.assertEqual((code, self.named(out)), (1, []), out)

    def test_handoff_names_merged_specs_and_sessions_without_a_spec(self):
        self.assertEqual(self.named(self.run_state("handoff")[1]), ["impl-001", "advisor-1"])
        state_ctl.record_timeline_event(self.root, "spec_merged", spec="003-report")
        code, out = self.run_state("handoff")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.named(out), ["impl-003", "sum-003", "impl-001", "advisor-1"])

    def test_switched_off_kept_or_unreadable_settings_print_none_and_never_block(self):
        for extra, left in (("runtime:\n  auto_archive: false\n", []),
                            ("runtime:\n  auto_archive_keep: [advisor]\n", ["impl-001"]),
                            ("runtime:\n  auto_archive_keep: [nobody]\n", [])):
            with self.subTest(extra=extra):
                self.write_workflow("", extra=extra)
                code, out = self.run_state("handoff")
                self.assertEqual((code, self.named(out)), (0, left), out)


class TestDispatchableHandoffWarning(unittest.TestCase):
    """After one delivered spec without a handoff, dispatchable warns and names the handoff command but still lists
 every dispatchable spec with the same exit code; after handoff it is quiet."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / ".yunstack").mkdir()
        self.data = state(mode={"name": "default", "wake_at": None}, assumptions=[], questions=[])
        self.data["milestone"]["usage_baseline"] = "2026-12-01T00:00:00+00:00"
        self.data["milestone"]["handoff_done_specs"] = []

    def run_dispatchable(self, delivered):
        self.data["milestone"]["delivered_since_handoff"] = delivered
        (self.root / ".yunstack" / "state.json").write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = state_main(["dispatchable", "--project", str(self.root)])
        return code, out.getvalue()

    def test_one_delivery_warns_but_still_lists(self):
        code0, quiet = self.run_dispatchable(0)
        code1, loud = self.run_dispatchable(1)
        self.assertEqual((code0, code1), (0, 0))
        self.assertNotIn("state_ctl.py handoff", quiet)
        self.assertIn("state_ctl.py handoff", loud)
        self.assertIn("[WARN]", loud)
        self.assertIn("可派：\n  003-report\n", loud)
        self.assertEqual(quiet.splitlines()[:4], loud.splitlines()[:4])


if __name__ == "__main__":
    unittest.main()
