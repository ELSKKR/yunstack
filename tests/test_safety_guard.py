"""Tests for the PreToolUse safety hook (rules): the minefield fixture plus switches and wiring."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import git_repo
from hooks.safety_guard import check, evaluate, load_mode, load_safety, load_sleeping

REPO = Path(__file__).resolve().parent.parent
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "minefield"
HOOK = REPO / "hooks" / "safety_guard.py"


def make_repo(root: Path, branch: str) -> Path:
    """A real git repo with one commit on main, checked out on `branch`, wearing the minefield workflow.yaml."""
    git_repo.make_repo(root, feature=None if branch == "main" else branch)
    (root / ".yunstack").mkdir()
    shutil.copy(FIXTURE / "workflow.yaml", root / ".yunstack" / "workflow.yaml")
    (root / "docs").mkdir()
    return root


class RepoCase(unittest.TestCase):
    branch = "feat/x"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = make_repo(Path(self._tmp.name), self.branch)
        self.safety, _ = load_safety(self.repo)

    def tearDown(self):
        self._tmp.cleanup()

    def reasons(self, command, shell="bash", sleeping=False, safety=None, cwd=None):
        return check(command, shell, cwd or self.repo, self.repo, safety or self.safety, sleeping)


class TestMinefield(RepoCase):
    def test_every_case(self):
        cases = json.loads((FIXTURE / "cases.json").read_text(encoding="utf-8"))
        self.assertGreater(len(cases), 100)
        for mode, shell, expect, command in cases:
            with self.subTest(mode=mode, shell=shell, command=command):
                reasons = self.reasons(command, shell, sleeping=(mode == "sleep"))
                if expect == "block":
                    self.assertTrue(reasons, f"應該擋卻放行：{command}")
                else:
                    self.assertEqual(reasons, [], f"應該放行卻擋下：{command}")


class TestSwitches(RepoCase):
    def test_direct_push_main_allowed_when_switch_off_but_force_still_blocked(self):
        safety = {**self.safety, "block_direct_push_main": False}
        self.assertEqual(self.reasons("git push origin main", safety=safety), [])
        self.assertTrue(self.reasons("git push --force origin main", safety=safety))

    def test_destructive_rm_allowed_when_switch_off_but_protected_path_still_blocked(self):
        safety = {**self.safety, "block_destructive_rm": False}
        self.assertEqual(self.reasons("rm -rf .", safety={**safety, "protected_paths": []}), [])
        self.assertTrue(self.reasons("rm .env", safety=safety))
        self.assertTrue(self.reasons("rm -rf .", safety=safety))  # still deletes the protected .env

    def test_upstream_allowed_when_switch_off(self):
        safety = {**self.safety, "block_upstream_push": False}
        self.assertEqual(self.reasons("git push upstream feat/x", safety=safety), [])

    def test_reason_names_the_switch_and_what_to_do(self):
        (reason,) = self.reasons("git push origin main")
        self.assertIn("safety_hooks.block_direct_push_main", reason)
        self.assertIn("怎麼做", reason)

    def test_sleep_reason_names_state_file(self):
        (reason,) = self.reasons("git push origin feat/x", sleeping=True)
        self.assertIn("sleep", reason)
        self.assertIn(".yunstack/state.json", reason)


class TestRules(RepoCase):
    """each rule is block / ask / off, per mode; ask in sleep counts as block."""

    def setUp(self):
        super().setUp()
        self.new = {"blocked_remotes": [], "blocked_branches": ["release"], "protected_paths": [".env"], "rules": {}}

    def decide(self, command, mode="default", **rules):
        return evaluate(command, "bash", self.repo, self.repo, {**self.new, "rules": rules}, mode=mode)

    def test_default_push_main_asks_and_sleep_blocks(self):
        blocks, asks = self.decide("git push origin main")
        self.assertEqual(blocks, [])
        self.assertEqual(len(asks), 1)
        self.assertIn("safety_hooks.rules.push_main", asks[0])
        blocks, asks = self.decide("git push origin main", mode="sleep")
        self.assertTrue(blocks)

    def test_limit_follows_default_unless_written(self):
        self.assertTrue(self.decide("git push origin main", mode="limit", push_main={"default": "ask"})[1])
        self.assertEqual(self.decide("git push origin main", mode="limit",
                                     push_main={"default": "ask", "limit": "off"}), ([], []))

    def test_off_lets_it_run(self):
        self.assertEqual(self.decide("git push origin main", push_main="off"), ([], []))
        self.new["protected_paths"] = []
        self.assertEqual(self.decide("rm -rf .", destructive_rm="off"), ([], []))
        self.assertTrue(self.decide("rm -rf .")[0])

    def test_force_push_protected_is_its_own_rule(self):
        self.assertTrue(self.decide("git push --force origin main", push_main="off")[0])
        self.assertEqual(self.decide("git push --force origin main", push_main="off", force_push_protected="off"),
                         ([], []))

    def test_blocked_branch_and_remote_rules(self):
        self.assertTrue(self.decide("git push origin release")[0])
        self.assertEqual(self.decide("git push origin release", push_blocked_branch="off"), ([], []))
        self.new["blocked_remotes"] = ["prod"]
        self.assertTrue(self.decide("git push prod feat/x")[0])
        self.assertTrue(self.decide("git push prod feat/x", push_blocked_remote="ask")[1])

    def test_push_other_and_delete_branch_are_off_by_day_blocked_by_night(self):
        for command in ("git push origin feat/x", "git branch -D feat/x"):
            self.assertEqual(self.decide(command), ([], []), command)
            self.assertTrue(self.decide(command, mode="sleep")[0], command)
        self.assertEqual(self.decide("git push origin feat/x", mode="sleep", push_other={"sleep": "off"}), ([], []))
        self.assertTrue(self.decide("git branch -d feat/x", delete_branch="ask")[1])

    def test_publish_and_outbound_write_are_split(self):
        for command in ("gh release create v1", "npm publish", "twine upload dist/*", "cargo publish"):
            blocks, asks = self.decide(command)
            self.assertEqual(blocks, [], command)
            self.assertTrue(asks and "publish" in asks[0], command)
        for command in ("gh pr comment 1 -b hi", "curl -X POST https://x", "git send-email x.patch"):
            self.assertEqual(self.decide(command), ([], []), command)
            self.assertTrue(self.decide(command, mode="sleep")[0], command)
            self.assertTrue(self.decide(command, outbound_write="ask")[1], command)
        self.assertEqual(self.decide("gh release view v1"), ([], []))

    def test_sleep_turns_ask_into_block(self):
        blocks, asks = self.decide("npm publish", mode="sleep", publish="ask")
        self.assertTrue(blocks)
        self.assertEqual(asks, [])

    def test_block_wins_over_ask_in_one_command(self):
        blocks, asks = self.decide("git push origin release && npm publish")
        self.assertTrue(blocks)

    def test_custom_match_is_a_substring_of_the_command(self):
        self.new["custom"] = [
            {"match": "terraform apply", "reason": "會改雲端資源", "action": "ask"},
            {"match": "kubectl delete", "reason": "會刪叢集資源", "action": {"default": "off", "sleep": "block"}},
        ]
        blocks, asks = self.decide("cd infra && terraform apply -auto-approve")
        self.assertEqual(blocks, [])
        self.assertIn("會改雲端資源", asks[0])
        self.assertIn("safety_hooks.custom", asks[0])
        self.assertEqual(self.decide("terraform plan"), ([], []))
        self.assertEqual(self.decide("kubectl delete pod x"), ([], []))
        self.assertTrue(self.decide("kubectl delete pod x", mode="sleep")[0])

    def test_sleep_reason_names_the_rule_and_the_state_file(self):
        (reason,) = self.decide("git push origin feat/x", mode="sleep")[0]
        self.assertIn("safety_hooks.rules.push_other", reason)
        self.assertIn(".yunstack/state.json", reason)

    def test_unknown_branch_takes_the_strictest_candidate(self):
        with tempfile.TemporaryDirectory() as other:
            blocks, asks = evaluate("git push", "bash", other, self.repo, {**self.new, "rules": {}}, mode="default")
        self.assertTrue(blocks)  # could be release (blocked_branches: block)
        self.new["blocked_branches"] = []
        with tempfile.TemporaryDirectory() as other:
            blocks, asks = evaluate("git push", "bash", other, self.repo, {**self.new, "rules": {}}, mode="default")
        self.assertEqual(blocks, [])
        self.assertTrue(asks)  # could be main (push_main: ask)


class TestOnMain(RepoCase):
    branch = "main"

    def test_bare_push_on_main_blocked(self):
        self.assertTrue(self.reasons("git push"))
        self.assertTrue(self.reasons("git push origin HEAD"))

    def test_bare_push_outside_a_repo_blocked_as_unknown_branch(self):
        with tempfile.TemporaryDirectory() as other:
            self.assertTrue(self.reasons("git push", cwd=Path(other)))


class TestLoading(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / ".yunstack").mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def test_broken_workflow_falls_back_to_strict_switches(self):
        (self.root / ".yunstack" / "workflow.yaml").write_text("preset: no-such-preset\n", encoding="utf-8")
        safety, notes = load_safety(self.root)
        self.assertTrue(safety["block_direct_push_main"])
        self.assertTrue(safety["block_destructive_rm"])
        self.assertTrue(notes)

    def test_missing_state_is_not_sleep(self):
        self.assertEqual(load_sleeping(self.root), (False, []))

    def test_sleep_state_is_sleep(self):
        (self.root / ".yunstack" / "state.json").write_text('{"mode": {"name": "sleep"}}', encoding="utf-8")
        self.assertEqual(load_sleeping(self.root), (True, []))

    def test_mode_names(self):
        self.assertEqual(load_mode(self.root), ("default", []))
        (self.root / ".yunstack" / "state.json").write_text('{"mode": {"name": "limit"}}', encoding="utf-8")
        self.assertEqual(load_mode(self.root), ("limit", []))

    def test_unknown_mode_counts_as_sleep(self):
        (self.root / ".yunstack" / "state.json").write_text('{"mode": {"name": "night"}}', encoding="utf-8")
        mode, notes = load_mode(self.root)
        self.assertEqual(mode, "sleep")
        self.assertTrue(notes)

    def test_state_of_any_shape_counts_as_sleep_without_crashing(self):
        """Review round 2 #1: every reader of state.json survives a wrong type; a folder named state.json too."""
        state = self.root / ".yunstack" / "state.json"
        for text in ("[]", "null", '"default"', '{"mode": []}', '{"mode": "default"}', '{"mode": {"name": ["sleep"]}}', '{"mode": {"name": {}}}', "5"):
            with self.subTest(text=text):
                state.write_text(text, encoding="utf-8")
                sleeping, notes = load_sleeping(self.root)
                self.assertTrue(sleeping)
                self.assertTrue(notes)
        state.unlink()
        state.mkdir()
        sleeping, notes = load_sleeping(self.root)
        self.assertTrue(sleeping)
        self.assertTrue(notes)

    def test_unreadable_state_counts_as_sleep(self):
        (self.root / ".yunstack" / "state.json").write_text("{not json", encoding="utf-8")
        sleeping, notes = load_sleeping(self.root)
        self.assertTrue(sleeping)
        self.assertTrue(notes)


class TestNoGitFallback(RepoCase):
    """without git the guard blocks what it blocks with git."""

    def test_recursive_delete_of_another_repos_root_still_blocked(self):
        other = Path(self._tmp.name) / "other"
        (other / "src").mkdir(parents=True)
        git_repo.make_repo(other, commit=False)
        self.assertTrue(self.reasons("rm -rf .", cwd=other))  # with git: the other repo's root
        with mock.patch("hooks.safety_guard.subprocess.run", side_effect=FileNotFoundError("git")):
            self.assertTrue(self.reasons("rm -rf .", cwd=other))
            self.assertTrue(self.reasons("rm -rf ..", cwd=other / "src"))
            self.assertEqual(self.reasons("rm -rf build", cwd=other), [])


class TestHookProcess(RepoCase):
    """Feed the real PreToolUse JSON to the hook as Claude Code does: exit 2 + stderr blocks, exit 0 allows."""

    def run_hook(self, payload, raw=None):
        env = {**os.environ, "CLAUDE_PROJECT_DIR": str(self.repo)}
        return subprocess.run(
            [sys.executable, str(HOOK)], input=raw if raw is not None else json.dumps(payload),
            capture_output=True, text=True, encoding="utf-8", env=env, timeout=60,
        )

    def payload(self, command, tool="Bash"):
        return {
            "session_id": "s1", "cwd": str(self.repo), "hook_event_name": "PreToolUse",
            "tool_name": tool, "tool_input": {"command": command, "description": "x"}, "tool_use_id": "t1",
        }

    def test_block_exits_2_with_reason_on_stderr(self):
        done = self.run_hook(self.payload("git push origin main"))
        self.assertEqual(done.returncode, 2)
        self.assertIn("block_direct_push_main", done.stderr)

    def test_allow_exits_0_silently(self):
        done = self.run_hook(self.payload("git push origin feat/x"))
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "", ""))

    def test_sleep_state_blocks_feature_push(self):
        (self.repo / ".yunstack" / "state.json").write_text('{"mode": {"name": "sleep"}}', encoding="utf-8")
        self.assertEqual(self.run_hook(self.payload("git push origin feat/x")).returncode, 2)
        self.assertEqual(self.run_hook(self.payload("git commit -m x")).returncode, 0)

    def test_ask_exits_0_with_a_permission_decision(self):
        (self.repo / ".yunstack" / "workflow.yaml").write_text(
            "preset: personal-app\nsafety_hooks:\n  rules:\n    publish: ask\n", encoding="utf-8")
        done = self.run_hook(self.payload("npm publish"))
        self.assertEqual(done.returncode, 0, done.stderr)
        out = json.loads(done.stdout)["hookSpecificOutput"]
        self.assertEqual((out["hookEventName"], out["permissionDecision"]), ("PreToolUse", "ask"))
        self.assertIn("safety_hooks.rules.publish", out["permissionDecisionReason"])

    def test_block_and_ask_together_block(self):
        done = self.run_hook(self.payload("git push origin release; npm publish"))
        self.assertEqual(done.returncode, 2)
        self.assertEqual(done.stdout, "")

    def test_limit_state_uses_limit_values(self):
        (self.repo / ".yunstack" / "workflow.yaml").write_text(
            "preset: personal-app\nsafety_hooks:\n  rules:\n    push_other: {default: off, limit: block}\n",
            encoding="utf-8")
        self.assertEqual(self.run_hook(self.payload("git push origin feat/x")).returncode, 0)
        (self.repo / ".yunstack" / "state.json").write_text('{"mode": {"name": "limit"}}', encoding="utf-8")
        self.assertEqual(self.run_hook(self.payload("git push origin feat/x")).returncode, 2)

    def test_powershell_tool_is_checked(self):
        self.assertEqual(self.run_hook(self.payload("Remove-Item -Recurse -Force .", "PowerShell")).returncode, 2)

    def test_other_tools_pass(self):
        payload = {"tool_name": "Read", "tool_input": {"file_path": ".env"}, "cwd": str(self.repo)}
        self.assertEqual(self.run_hook(payload).returncode, 0)

    def test_without_git_blocks_unknown_branch_push_and_says_why(self):
        """no git = the branch is unknown, so the strictest rule decides; no Traceback."""
        env = {**os.environ, "CLAUDE_PROJECT_DIR": str(self.repo), "PATH": str(Path(sys.executable).parent)}
        done = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(self.payload("git push")),
                              capture_output=True, text=True, encoding="utf-8", env=env, timeout=60)
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn("找不到 git", done.stderr)
        self.assertNotIn("Traceback", done.stderr)

    def test_garbage_input_fails_closed(self):
        done = self.run_hook(None, raw="{not json")
        self.assertEqual(done.returncode, 2)
        self.assertIn("safety_guard", done.stderr)


class TestWiringExample(unittest.TestCase):
    def test_template_wires_both_hooks(self):
        example = json.loads((REPO / "templates" / "verification" / "claude-settings.json").read_text(encoding="utf-8"))
        (pre,) = example["hooks"]["PreToolUse"]
        self.assertEqual(pre["matcher"], "Bash|PowerShell")
        self.assertIn("safety_guard.py", pre["hooks"][0]["command"])
        self.assertIn("stop_checks.py", example["hooks"]["Stop"][0]["hooks"][0]["command"])


class TestUnresolvedRmRewriteGuidance(unittest.TestCase):
    """Blocking recursive delete with an unresolvable path (e.g. variable) explains how to rewrite it."""

    def test_variable_rm_rf_stays_blocked_with_literal_path_rewrite_guidance(self):
        from hooks.safety_guard import STRICT, check

        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "proj"
            proj.mkdir()
            reasons = check("rm -rf $S", "bash", proj, proj, STRICT)
            self.assertTrue(reasons, "rm -rf $S must remain blocked")
            joined = "\n".join(reasons)
            self.assertIn("展開", joined)
            self.assertIn("字面路徑", joined)
            self.assertEqual(check("rm -rf build", "bash", proj, proj, STRICT), [])


if __name__ == "__main__":
    unittest.main()
