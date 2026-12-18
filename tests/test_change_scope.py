"""tools/change_scope.py: what one change touches, shared by review_plan and ship."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from unittest import mock

from tests.git_repo import make_repo
from tools.change_scope import GitMissing, PlanError, change_scope, changed_code_since
from tools.workflow_config import load_preset

REPO = Path(__file__).resolve().parent.parent


def _git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True)


_TEMPLATE = []  # one repo for the whole module, built in setUpModule


def setUpModule():
    folder = tempfile.TemporaryDirectory()
    _TEMPLATE.append(folder)
    make_repo(folder.name, files={".yunstack/workflow.yaml": "preset: personal-app\n", "app.py": "print(1)\n"},
              feature="feat/demo")


def tearDownModule():
    _TEMPLATE.pop().cleanup()


class ScopeCase(unittest.TestCase):
    """Each test copies the module's repo: copying is far cheaper than 7 git processes."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "repo"
        shutil.copytree(_TEMPLATE[0].name, self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def write_review(self, review_lines):
        text = "preset: personal-app\n" + (f"review:\n{review_lines}" if review_lines else "")
        (self.root / ".yunstack" / "workflow.yaml").write_text(text, encoding="utf-8")

    def write(self, rel, text):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def scope(self, acceptance=None):
        if acceptance is None:
            return change_scope(self.root, "main")
        review = {**load_preset("personal-app")["review"], "acceptance": acceptance}
        return change_scope(self.root, "main", review)  # not via workflow.yaml: editing it is a config change itself


class TestSensitive(ScopeCase):
    def test_sensitive_files_committed_or_untracked(self):
        self.write(".github/workflows/ci.yml", "on: push\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "ci")
        self.write("install.sh", "echo hi\n")  # untracked new file
        self.assertEqual(self.scope()["sensitive"], [".github/workflows/ci.yml", "install.sh"])

    def test_sensitive_is_found_whatever_the_acceptance(self):
        self.write("bootstrap.ps1", "x\n")
        self.assertEqual(self.scope("result")["sensitive"], ["bootstrap.ps1"])


class TestRenames(ScopeCase):
    """renaming a sensitive file is still a change to the sensitive file."""

    def test_renamed_sensitive_file_is_sensitive(self):
        _git(self.root, "checkout", "-q", "main")
        self.write("install.sh", "echo hi\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "installer")
        _git(self.root, "checkout", "-q", "feat/demo")
        _git(self.root, "merge", "-q", "main")
        (self.root / "docs").mkdir()
        _git(self.root, "mv", "install.sh", "docs/install.md")
        self.assertIn("install.sh", self.scope()["sensitive"])
        _git(self.root, "commit", "-q", "-m", "rename")
        self.assertIn("install.sh", self.scope()["sensitive"])

    def test_renamed_code_counts_its_lines_once_per_side(self):
        _git(self.root, "mv", "app.py", "app.md")
        self.assertEqual(self.scope()["changed_lines"], 2)  # print(1) deleted from app.py, added to app.md


class TestReadableCode(ScopeCase):
    def test_code_and_config_are_readable_docs_and_images_are_not(self):
        self.write("app.py", "print(2)\n")
        self.write("settings.yaml", "a: 1\n")
        self.write("Dockerfile", "FROM x\n")
        self.write("README.md", "hi\n")
        (self.root / "Assets").mkdir()
        (self.root / "Assets" / "logo.png").write_bytes(b"\x89PNG\x00\x01")
        self.assertEqual(self.scope()["readable_code"], ["Dockerfile", "app.py", "settings.yaml"])

    def test_generated_files_are_not_readable_code(self):
        self.write("package-lock.json", "{}\n")
        self.write(".gitattributes", "gen/** linguist-generated\n")
        self.write("gen/api.py", "x = 1\n")
        self.assertEqual(self.scope()["readable_code"], [])
        self.assertEqual(self.scope()["generated"], ["gen/api.py", "package-lock.json"])

    def test_result_with_readable_code_becomes_both(self):
        self.write("app.py", "print(2)\n")
        scope = self.scope("result")
        self.assertEqual(scope["acceptance"], "both")
        self.assertIn("app.py", scope["acceptance_reason"])

    def test_result_without_readable_code_stays_result(self):
        self.write("docs/guide.md", "x\n")
        self.assertEqual(self.scope("result")["acceptance"], "result")

    def test_code_and_both_are_kept(self):
        self.write("app.py", "print(2)\n")
        for acceptance in ("code", "both"):
            self.assertEqual(self.scope(acceptance)["acceptance"], acceptance)


class TestChangedLines(ScopeCase):
    def test_added_and_deleted_lines_tracked_and_untracked(self):
        self.write("app.py", "a\nb\n")  # 1 deleted, 2 added
        self.write("new.py", "1\n2\n3\n")  # untracked: 3
        self.assertEqual(self.scope()["changed_lines"], 6)

    def test_generated_and_binary_files_do_not_count(self):
        self.write("package-lock.json", "x\n" * 50)
        self.write(".gitattributes", "*.g.cs linguist-generated=true\n")
        self.write("Foo.g.cs", "x\n" * 50)
        (self.root / "pic.png").write_bytes(b"\x89PNG\x00" * 10)
        self.assertEqual(self.scope()["changed_lines"], 1)  # the .gitattributes line itself

    def test_deleted_generated_file_does_not_count(self):
        """Review round 1 (r4): a generated file that the change deletes is still generated."""
        _git(self.root, "checkout", "-q", "main")  # the generated file is already on the base branch
        self.write(".gitattributes", "dist/* linguist-generated\n")
        self.write("dist/bundle.js", "x\n" * 50)
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "bundle")
        _git(self.root, "checkout", "-q", "feat/demo")
        _git(self.root, "merge", "-q", "main")
        (self.root / "dist" / "bundle.js").unlink()
        scope = self.scope()
        self.assertIn("dist/bundle.js", scope["generated"])
        self.assertEqual(scope["changed_lines"], 0)  # its 50 deleted lines do not count


class TestChangedCodeSince(ScopeCase):
    """changed_code_since: what a fix round looks at."""

    def setUp(self):
        super().setUp()
        self.write(".gitattributes", "dist/* linguist-generated\n")
        self.write("dist/bundle.js", "x\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "bundle")
        self.since = subprocess.run(["git", "-C", str(self.root), "rev-parse", "HEAD"],
                                    capture_output=True, text=True, check=True).stdout.strip()

    def test_generated_code_changed_or_deleted_is_not_code(self):
        self.write("dist/bundle.js", "y\n")
        self.assertEqual(changed_code_since(self.root, self.since, "specs/001-x"), [])
        (self.root / "dist" / "bundle.js").unlink()
        self.assertEqual(changed_code_since(self.root, self.since, "specs/001-x"), [])

    def test_deleted_hand_written_code_is_code(self):
        (self.root / "app.py").unlink()
        self.assertEqual(changed_code_since(self.root, self.since, "specs/001-x"), ["app.py"])


class TestNoGit(ScopeCase):
    def test_missing_git_is_a_plan_error_not_a_traceback(self):
        with mock.patch("tools.git_cmd.subprocess.run", side_effect=FileNotFoundError("git")):
            with self.assertRaises(GitMissing) as caught:
                change_scope(self.root, "main")
        self.assertIn("找不到 git", str(caught.exception))
        self.assertNotIn("比對基準", str(caught.exception))  # review round 2: not reported as a missing base branch


class TestLinkedWorktreeAndHelpers(ScopeCase):
    """Linked worktree reads shared main repo info/attributes; unit tests for _has_attr_files & _changed_lines_from_numstat."""

    def test_linked_worktree_reads_main_repo_info_attributes_consistently(self):
        info_attr = self.root / ".git" / "info" / "attributes"
        info_attr.parent.mkdir(parents=True, exist_ok=True)
        info_attr.write_text("*.gen.py linguist-generated\n", encoding="utf-8")

        wt = self.root.parent / "wt"
        _git(self.root, "worktree", "add", "-q", "-b", "feat/wt", str(wt), "main")
        self.addCleanup(lambda: subprocess.run(["git", "-C", str(self.root), "worktree", "remove", "--force", str(wt)],
                                               capture_output=True))
        self.assertTrue((wt / ".git").is_file())

        self.write("a.gen.py", "x = 1\n")
        (wt / "a.gen.py").write_text("x = 1\n", encoding="utf-8")

        main_scope = change_scope(self.root, "main")
        wt_scope = change_scope(wt, "main")
        self.assertEqual(main_scope["generated"], ["a.gen.py"])
        self.assertEqual(wt_scope["generated"], ["a.gen.py"])
        self.assertEqual(main_scope["readable_code"], wt_scope["readable_code"])
        self.assertNotIn("a.gen.py", wt_scope["readable_code"])
        self.assertEqual(wt_scope["changed_lines"], 0)

    def test_has_attr_files_covers_normal_comment_only_and_malformed_git_file(self):
        from tools.change_scope import _has_attr_files

        fake_home = self.root.parent / "empty-home"
        fake_home.mkdir()
        with mock.patch("tools.change_scope.Path.home", return_value=fake_home), \
             mock.patch.dict(os.environ, {}, clear=False):
            for name in ("GIT_DIR", "GIT_WORK_TREE", "XDG_CONFIG_HOME"):
                os.environ.pop(name, None)
            # Clean repo with comment-only info/attributes -> False
            info_attr = self.root / ".git" / "info" / "attributes"
            info_attr.parent.mkdir(parents=True, exist_ok=True)
            info_attr.write_text("# only comment\n\n", encoding="utf-8")
            self.assertFalse(_has_attr_files(self.root, ["app.py"]))

            # Nested subdir .gitattributes -> True
            self.write("sub/.gitattributes", "*.gen.py linguist-generated\n")
            self.assertTrue(_has_attr_files(self.root, ["sub/a.gen.py"]))
            (self.root / "sub" / ".gitattributes").unlink()
            self.assertFalse(_has_attr_files(self.root, ["sub/a.gen.py"]))

            # Abnormal input: malformed/broken .git file fails safe (True) instead of crashing
            bad_wt = self.root.parent / "bad-wt"
            bad_wt.mkdir()
            (bad_wt / ".git").write_text("garbage pointer without gitdir prefix\n", encoding="utf-8")
            self.assertTrue(_has_attr_files(bad_wt, ["a.gen.py"]))

    def test_has_attr_files_resolves_relative_paths_checks_repo_root_and_handles_abnormal_inputs(self):
        from tools.change_scope import _has_attr_files

        fake_home = self.root.parent / "empty-home-rel"
        fake_home.mkdir()
        sub = self.root / "sub" / "deep"
        sub.mkdir(parents=True)
        info_attr = self.root / ".git" / "info" / "attributes"
        info_attr.parent.mkdir(parents=True, exist_ok=True)
        info_attr.write_text("# comment only\n", encoding="utf-8")
        self.write(".gitattributes", "*.gen.py linguist-generated\n")

        orig_cwd = os.getcwd()
        with mock.patch("tools.change_scope.Path.home", return_value=fake_home), \
             mock.patch.dict(os.environ, {}, clear=False):
            for name in ("GIT_DIR", "GIT_WORK_TREE", "XDG_CONFIG_HOME"):
                os.environ.pop(name, None)
            try:
                # Relative subdir from repo root must not skip repo root .gitattributes
                os.chdir(self.root)
                self.assertTrue(_has_attr_files(Path("sub"), ["a.gen.py"]))
                self.assertTrue(_has_attr_files(Path("sub/deep"), ["a.gen.py"]))

                # Relative "." from inside subdir must resolve and walk up to repo root .gitattributes
                os.chdir(sub)
                self.assertTrue(_has_attr_files(Path("."), ["a.gen.py"]))

                # Abnormal inputs: non-existent subdir inside repo still finds root .gitattributes;
                # escaping path does not crash; unresolvable path fails safe (True)
                self.assertTrue(_has_attr_files(Path("no-such-nested"), ["a.gen.py"]))

                # Removing root .gitattributes returns False from subdir "." and escaping rel path
                (self.root / ".gitattributes").unlink()
                self.assertFalse(_has_attr_files(Path("."), ["a.gen.py"]))
                self.assertFalse(_has_attr_files(Path("."), ["../../outside.py"]))

                with mock.patch.object(Path, "resolve", side_effect=OSError("symlink loop")):
                    self.assertTrue(_has_attr_files(Path("."), ["a.gen.py"]))
            finally:
                os.chdir(orig_cwd)

    def test_changed_lines_from_numstat_handles_text_binary_skip_and_abnormal_inputs(self):
        from tools.change_scope import _changed_lines_from_numstat

        self.write("new.py", "a\nb\nc\n")
        (self.root / "bin.dat").write_bytes(b"\x00\x01\x02\n")
        lines = ["3\t2\tapp.py", "10\t0\tgen.py", "-\t-\tlogo.png"]
        total = _changed_lines_from_numstat(
            self.root, lines, ["new.py", "bin.dat", "skip_missing.py"], {"gen.py", "skip_missing.py"}
        )
        self.assertEqual(total, 8)  # app.py (5) + new.py (3); gen.py, logo.png, bin.dat, skip_missing skipped
        self.assertEqual(_changed_lines_from_numstat(self.root, [], [], set()), 0)


class TestWorktreesLeftOutEverywhere(unittest.TestCase):
    """Every reader of untracked files leaves out .claude/worktrees/ the same way, even when the project does not
 ignore that folder: the feature-branch check of check_spec and the diff packed for reviewers."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = make_repo(Path(self._tmp.name) / "p", files={"a.py": "1\n"}, feature="feat/001")
        (self.root / "specs" / "001").mkdir(parents=True)
        (self.root / "specs" / "001" / "spec.md").write_text("# s\n", encoding="utf-8")
        wt = self.root / ".claude" / "worktrees" / "a"
        _git(self.root, "worktree", "add", "-q", "-b", "sandbox/a", str(wt))
        self.addCleanup(lambda: subprocess.run(["git", "-C", str(self.root), "worktree", "remove", "--force", str(wt)],
                                               capture_output=True))
        loose = self.root / ".claude" / "worktrees" / "b"
        loose.mkdir(parents=True)
        (loose / "s.py").write_text("1\n", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def test_shared_filter_drops_workspaces_and_nested_repositories(self):
        from tools.git_cmd import untracked_outside_workspaces
        listed = [".claude/worktrees/a/", ".claude/worktrees/b/s.py", ".claude/worktrees", "vendor/x/", "new.py",
                  ".claude/settings.json"]
        self.assertEqual(untracked_outside_workspaces(listed), ["new.py", ".claude/settings.json"])

    def test_check_spec_does_not_report_worktree_files_as_workflow_docs(self):
        from tools.check_spec import _branch_changes, _workflow_doc_problems
        changes = _branch_changes(self.root, "main")
        self.assertEqual(_workflow_doc_problems(self.root / "specs" / "001", self.root, changes, [".claude/"]), [])

    def test_packed_review_diff_leaves_out_worktree_files(self):
        from tools.review_plan import _pack_diff
        packed = _pack_diff(self.root, {"kind": "完整審查", "base": "main", "since": None})
        self.assertNotIn(".claude/worktrees", packed)
        self.assertIn("specs/001/spec.md", packed)


class TestCli(ScopeCase):
    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, str(REPO / "tools" / "change_scope.py"), *args],
            cwd=self.root, capture_output=True, text=True, encoding="utf-8",
        )

    def test_text_output(self):
        self.write("install.ps1", "x\n")
        result = self.run_cli("main")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("sensitive: install.ps1", result.stdout)
        self.assertIn("acceptance: code", result.stdout)

    def test_json_output(self):
        result = self.run_cli("main", "--json")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["sensitive"], [])

    def test_unknown_base_fails_without_traceback(self):
        result = self.run_cli("nosuch-branch")
        self.assertEqual(result.returncode, 1)
        self.assertIn("nosuch-branch", result.stdout)
        self.assertNotIn("Traceback", result.stderr)


class TestWorktreesInsideRepo(ScopeCase):
    """A workspace under .claude/worktrees/ is not part of the change, ignored by .gitignore or not."""

    def test_untracked_files_inside_a_worktree_folder_are_left_out(self):
        self.write("new.py", "print(2)\n")
        before = self.scope()
        self.write(".claude/worktrees/alpha/tools/leak.py", "print(3)\n" * 50)
        self.write(".claude/worktrees/alpha/install.sh", "x\n")
        after = self.scope()
        self.assertEqual(after["readable_code"], ["new.py"])
        self.assertEqual(after["changed_lines"], before["changed_lines"])
        self.assertEqual(after["sensitive"], before["sensitive"])

    def test_a_linked_worktree_inside_the_repo_is_left_out(self):
        wt = self.root / ".claude" / "worktrees" / "alpha"
        _git(self.root, "worktree", "add", "-q", "-b", "sandbox/alpha", str(wt))
        (wt / "extra.py").write_text("print(4)\n", encoding="utf-8")
        scope = self.scope()
        self.assertFalse([p for p in scope["readable_code"] if p.startswith(".claude/")])



class TestSensitiveGlobsAsWritten(unittest.TestCase):
    """review.sensitive_paths written with backslashes or a leading ./ still match the paths git lists."""

    def test_backslash_and_dot_slash_globs_match(self):
        from tools.change_scope import sensitive_paths
        for glob in ("hooks\\safety_guard.py", "./hooks/safety_guard.py", "hooks/safety_guard.py"):
            self.assertEqual(sensitive_paths(["hooks/safety_guard.py", "app.py"], {"sensitive_paths": [glob]}),
                             ["hooks/safety_guard.py"], glob)
        self.assertEqual(sensitive_paths([".github/workflows/ci.yml"], {"sensitive_paths": [".github/workflows/**"]}),
                         [".github/workflows/ci.yml"])

if __name__ == "__main__":
    unittest.main()
