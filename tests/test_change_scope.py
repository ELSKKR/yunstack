"""tools/change_scope.py: what one change touches, shared by review_plan and ship."""
import json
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


if __name__ == "__main__":
    unittest.main()
