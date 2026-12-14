"""Sandbox templates: the files are there, and the worktree script keeps agents apart.

Playwright itself is not run here: it is not a yunstack dependency. It was tried in a throwaway venv.
"""
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.git_repo import make_repo

SANDBOXES = Path(__file__).resolve().parent.parent / "templates" / "sandboxes"
WORKTREE_SCRIPT = SANDBOXES / "worktree" / "sandbox_worktree.py"
UNITY_SCRIPT = SANDBOXES / "unity" / "unity_check.py"


def _git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True, encoding="utf-8"
    ).stdout.strip()


class TestTemplateFiles(unittest.TestCase):
    def test_each_sandbox_has_its_files(self):
        for name in ("worktree/README.md", "worktree/sandbox_worktree.py",
                     "docker/README.md", "docker/Dockerfile",
                     "playwright/README.md", "playwright/ui_check.py", "playwright/example.html",
                     "playwright/detect.txt", "unity/README.md", "unity/unity_check.py", "unity/detect.txt",
                     "unity/SandboxSmokeTest.cs", "unity/SandboxSmokeTests.asmdef"):
            self.assertTrue((SANDBOXES / name).is_file(), name)

    def test_each_readme_says_level_prerequisites_and_how_to_wire_checks(self):
        for kind in ("worktree", "docker", "playwright", "unity"):
            text = (SANDBOXES / kind / "README.md").read_text(encoding="utf-8")
            for needed in ("sandbox_level", "先裝", "verification.checks"):
                self.assertIn(needed, text, f"{kind}: {needed}")

    def test_docker_is_marked_unverified(self):
        self.assertIn("未驗證", (SANDBOXES / "docker" / "README.md").read_text(encoding="utf-8"))

    def test_docker_follows_the_sonarcloud_docker_rules(self):
        lines = [line.strip() for line in (SANDBOXES / "docker" / "Dockerfile").read_text(encoding="utf-8").splitlines()]
        code = [line for line in lines if line and not line.startswith("#")]
        users = [line.split()[1] for line in code if line.startswith("USER ")]
        self.assertTrue(users and users[-1] != "root", "docker:S6471 不以 root 跑")
        copies = [line.split()[-2] for line in code if line.startswith(("COPY ", "ADD "))]
        self.assertTrue(copies)
        for source in copies:  # docker:S6470 不整包複製、不用萬用字元
            self.assertNotIn(source.rstrip("/"), (".", "*", "/"), source)
            self.assertNotIn("*", source)
        installs = [line for line in code if "pip install" in line]
        self.assertTrue(installs)
        for line in installs:
            self.assertIn("--only-binary :all:", line)  # docker:S8541 不跑套件的安裝腳本
            self.assertIn("--require-hashes", line)  # docker:S8544 只裝鎖定的版本

    def test_python_templates_compile(self):
        for script in (WORKTREE_SCRIPT, SANDBOXES / "playwright" / "ui_check.py", UNITY_SCRIPT):
            compile(script.read_text(encoding="utf-8"), str(script), "exec")


FAKE_UNITY = r"""
import sys
from pathlib import Path
args = sys.argv[1:]
Path(sys.argv[0]).with_suffix(".args").write_text("\n".join(args), encoding="utf-8")
xml = Path(sys.argv[0]).with_suffix(".xml")
if xml.exists():
    Path(args[args.index("-testResults") + 1]).write_text(xml.read_text(encoding="utf-8"), encoding="utf-8")
"""


def _results_xml(result, total, failed):
    return (f'<?xml version="1.0" encoding="utf-8"?>\n<test-run id="2" result="{result}" total="{total}" '
            f'passed="{total - failed}" failed="{failed}" skipped="0"></test-run>\n')


class TestUnitySandbox(unittest.TestCase):
    """Unity itself is not run here: the trial against a real editor is listed as 待人工驗收 in the report."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = self.root / "game"
        (self.project / "ProjectSettings").mkdir(parents=True)
        (self.project / "ProjectSettings" / "ProjectVersion.txt").write_text(
            "m_EditorVersion: 0.0.0x-yunstack-test\nm_EditorVersionWithRevision: 0.0.0x (abc)\n", encoding="utf-8")
        spec = importlib.util.spec_from_file_location("unity_check", UNITY_SCRIPT)
        self.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.mod)

    def _cli(self, *args):
        env = {k: v for k, v in os.environ.items() if k != "UNITY_EDITOR"}
        return subprocess.run([sys.executable, str(UNITY_SCRIPT), *args], capture_output=True, text=True,
                              encoding="utf-8", env=env)

    def test_reads_the_editor_version_the_project_needs(self):
        self.assertEqual(self.mod.editor_version(self.project), "0.0.0x-yunstack-test")
        self.assertIsNone(self.mod.editor_version(self.root))

    def test_not_a_unity_project_says_so(self):
        result = self._cli(str(self.root))
        self.assertEqual(result.returncode, 2)
        self.assertIn("ProjectVersion.txt", result.stdout)

    def test_missing_editor_falls_back_to_l3_and_names_what_is_missing(self):
        result = self._cli(str(self.project))
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        for needed in ("0.0.0x-yunstack-test", "L3", "sandbox_level: L3"):
            self.assertIn(needed, result.stdout)

    def test_missing_test_framework_package_falls_back_to_l3(self):
        (self.project / "Packages").mkdir()
        (self.project / "Packages" / "manifest.json").write_text('{"dependencies": {}}', encoding="utf-8")
        result = self._cli(str(self.project), "--editor", sys.executable)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        for needed in ("com.unity.test-framework", "L3"):
            self.assertIn(needed, result.stdout)

    def test_unity_log_goes_to_a_file_beside_the_results(self):
        self._run_fake(_results_xml("Passed", 1, 0))
        args = (self.root / "fake_unity.args").read_text(encoding="utf-8").splitlines()
        self.assertEqual(args[args.index("-logFile") + 1], str((self.root / "out" / "editmode.log").resolve()))

    def test_editor_path_that_does_not_exist_is_reported(self):
        missing = self.root / "nowhere" / "Unity.exe"
        result = self._cli(str(self.project), "--editor", str(missing))
        self.assertEqual(result.returncode, 2)
        self.assertIn(str(missing), result.stdout)

    def _run_fake(self, xml_text):
        fake = self.root / "fake_unity.py"
        fake.write_text(FAKE_UNITY, encoding="utf-8")
        if xml_text is not None:
            fake.with_suffix(".xml").write_text(xml_text, encoding="utf-8")
        results = self.root / "out" / "editmode.xml"
        code = self.mod.run_tests([sys.executable, str(fake)], self.project, results, "EditMode")
        return code, fake.with_suffix(".args").read_text(encoding="utf-8").splitlines()

    def test_passing_run_exits_0_and_runs_unity_headless(self):
        code, args = self._run_fake(_results_xml("Passed", 1, 0))
        self.assertEqual(code, 0)
        for flag in ("-batchmode", "-nographics", "-runTests", "-testResults"):
            self.assertIn(flag, args)
        self.assertEqual(args[args.index("-projectPath") + 1], str(self.project))
        self.assertEqual(args[args.index("-testPlatform") + 1], "EditMode")

    def test_failed_tests_exit_1(self):
        self.assertEqual(self._run_fake(_results_xml("Failed(Child)", 2, 1))[0], 1)

    def test_zero_tests_is_not_a_pass(self):
        self.assertEqual(self._run_fake(_results_xml("Passed", 0, 0))[0], 1)

    def test_no_results_file_exits_1(self):
        self.assertEqual(self._run_fake(None)[0], 1)


class WorktreeRepoCase(unittest.TestCase):
    """A repository with one commit; no tests of its own."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = make_repo(Path(self._tmp.name) / "proj", files={"app.txt": "v1\n"})

    def tearDown(self):
        self._tmp.cleanup()

    def _create(self, *args):
        return subprocess.run([sys.executable, str(WORKTREE_SCRIPT), "create", *args], cwd=self.repo,
                              capture_output=True, text=True, encoding="utf-8")

    def _created(self, *args):
        result = self._create(*args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)


class TestWorktreeSandbox(WorktreeRepoCase):
    def test_two_agents_edit_without_seeing_each_other(self):
        alpha, beta = self._created("alpha"), self._created("beta")
        a, b = Path(alpha["path"]), Path(beta["path"])
        self.assertNotEqual(a, b)
        self.assertEqual(a.parent, self.repo.parent / "proj-sandboxes")
        self.assertEqual((alpha["branch"], beta["branch"]), ("sandbox/alpha", "sandbox/beta"))
        self.assertTrue(1 <= int(alpha["port"]) <= 65535)

        (a / "app.txt").write_text("alpha edit\n", encoding="utf-8")
        (a / "only_alpha.txt").write_text("x\n", encoding="utf-8")
        (b / "app.txt").write_text("beta edit\n", encoding="utf-8")

        self.assertEqual((a / "app.txt").read_text(encoding="utf-8"), "alpha edit\n")
        self.assertEqual((b / "app.txt").read_text(encoding="utf-8"), "beta edit\n")
        self.assertFalse((b / "only_alpha.txt").exists())
        self.assertEqual((self.repo / "app.txt").read_text(encoding="utf-8"), "v1\n")
        self.assertEqual(_git(self.repo, "status", "--porcelain"), "")

    def test_base_checks_out_an_older_commit_for_before_screenshots(self):
        (self.repo / "app.txt").write_text("v2\n", encoding="utf-8")
        _git(self.repo, "commit", "-qam", "v2")
        before = self._created("before", "--base", "HEAD~1")
        self.assertEqual((Path(before["path"]) / "app.txt").read_text(encoding="utf-8"), "v1\n")

    def test_same_name_twice_fails_with_gits_reason(self):
        self._created("alpha")
        result = self._create("alpha")
        self.assertEqual(result.returncode, 1)
        self.assertIn("sandbox/alpha", result.stderr)

    def test_name_cannot_leave_the_sandboxes_folder(self):
        result = self._create("../escape")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.repo.parent / "escape").exists())



class TestWorktreeRemove(WorktreeRepoCase):
    """remove reports success only when both the folder and git's worktree entry are gone;
 read-only files do not stop it (retro 2026-12-11 A7: Google Drive left folders read-only)."""

    def _remove(self, path):
        return subprocess.run([sys.executable, str(WORKTREE_SCRIPT), "remove", str(path)], cwd=self.repo,
                              capture_output=True, text=True, encoding="utf-8")

    def _listed(self, path):
        listed = _git(self.repo, "worktree", "list", "--porcelain")
        return any(Path(line[len("worktree "):]).resolve() == Path(path).resolve()
                   for line in listed.splitlines() if line.startswith("worktree "))

    def test_removes_folder_and_entry(self):
        path = Path(self._created("alpha")["path"])
        (path / "scratch.txt").write_text("not committed\n", encoding="utf-8")
        result = self._remove(path)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(path.exists())
        self.assertFalse(self._listed(path))
        self.assertIn("已移除", result.stdout)

    def test_read_only_files_do_not_stop_it(self):
        import os
        import stat
        path = Path(self._created("alpha")["path"])
        (path / "sub").mkdir()
        for file in (path / "app.txt", path / "sub" / "locked.txt"):
            file.write_text("x\n", encoding="utf-8")
            os.chmod(file, stat.S_IREAD)
        result = self._remove(path)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(path.exists())
        self.assertFalse(self._listed(path))

    def test_failed_removal_is_not_reported_as_success(self):
        path = Path(self._created("alpha")["path"])
        _git(self.repo, "worktree", "lock", str(path))  # git refuses to remove a locked worktree
        result = self._remove(path)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(path.exists())
        self.assertIn("資料夾還在", result.stderr)
        self.assertIn("登記還在", result.stderr)
        self.assertNotIn("已移除", result.stdout)

    def test_folder_already_gone_clears_the_leftover_entry(self):
        import shutil
        path = Path(self._created("alpha")["path"])
        shutil.rmtree(path)
        self.assertTrue(self._listed(path))
        result = self._remove(path)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self._listed(path))

    def test_main_repo_is_refused_from_inside_a_linked_worktree_and_left_untouched(self):
        """Review round 1 #4: run in a linked worktree, show-toplevel named the worktree, so the main-folder check
 passed and the main repo's read-only files (.git/objects included) were made writable before git refused."""
        import stat
        path = Path(self._created("alpha")["path"])
        locked = self.repo / "locked.txt"
        locked.write_text("x\n", encoding="utf-8")
        os.chmod(locked, stat.S_IREAD)
        try:
            objects = [p for p in (self.repo / ".git" / "objects").rglob("*") if p.is_file()]
            self.assertTrue(objects)
            self.assertTrue(all(not os.access(p, os.W_OK) for p in objects))  # git writes objects read-only
            for target in (self.repo, self.repo / "."):
                result = subprocess.run([sys.executable, str(WORKTREE_SCRIPT), "remove", str(target)], cwd=path,
                                        capture_output=True, text=True, encoding="utf-8")
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("主資料夾", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
            self.assertFalse(os.access(locked, os.W_OK))
            self.assertTrue(all(not os.access(p, os.W_OK) for p in objects))
        finally:
            os.chmod(locked, stat.S_IREAD | stat.S_IWRITE)

    def test_without_git_it_fails_saying_so(self):
        path = Path(self._created("alpha")["path"])
        env = {**os.environ, "PATH": os.path.dirname(sys.executable)}  # python only, no git
        result = subprocess.run([sys.executable, str(WORKTREE_SCRIPT), "remove", str(path)], cwd=self.repo,
                                env=env, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("找不到 git", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertTrue(path.exists())

    def test_main_checkout_and_unknown_folder_are_refused(self):
        for target in (self.repo, Path(self._tmp.name) / "nowhere"):
            result = self._remove(target)
            self.assertNotEqual(result.returncode, 0, target)
            self.assertNotIn("Traceback", result.stderr)
        self.assertTrue((self.repo / ".git").exists())


class TestBlackboxHiddenFiles(WorktreeRepoCase):
    """creating a blackbox acceptance worktree removes review.blackbox.hidden_files from it
 so non-claude testers without pre-read hooks cannot read implementer evidence."""

    def test_blackbox_spec_removes_hidden_files_only_in_new_worktree(self):
        (self.repo / ".yunstack").mkdir()
        (self.repo / ".yunstack" / "workflow.yaml").write_text(
            "preset: personal-app\nreview:\n  blackbox:\n    hidden_files:\n      - proof.md\n      - \"*.secret.md\"\n"
            "    read_allow:\n      - README*\n",
            encoding="utf-8",
        )
        spec = self.repo / "specs" / "005-demo"
        spec.mkdir(parents=True)
        (spec / "spec.md").write_text("# 005\n", encoding="utf-8")
        (spec / "proof.md").write_text("implementer evidence\n", encoding="utf-8")
        (spec / "notes.secret.md").write_text("secret\n", encoding="utf-8")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "add spec and proof")

        info = self._created("accept-005", "--blackbox-spec", "specs/005-demo")
        wt = Path(info["path"])
        self.assertTrue((wt / "specs" / "005-demo" / "spec.md").is_file())
        self.assertFalse((wt / "specs" / "005-demo" / "proof.md").exists())
        self.assertFalse((wt / "specs" / "005-demo" / "notes.secret.md").exists())
        # Main repo is untouched
        self.assertTrue((self.repo / "specs" / "005-demo" / "proof.md").is_file())
        self.assertTrue((self.repo / "specs" / "005-demo" / "notes.secret.md").is_file())

    def _prepare_spec_with_evidence(self):
        spec = self.repo / "specs" / "005-demo"
        spec.mkdir(parents=True, exist_ok=True)
        (spec / "spec.md").write_text("# 005\n", encoding="utf-8")
        (spec / "proof.md").write_text("implementer proof\n", encoding="utf-8")
        (spec / "tdd-red.md").write_text("red output\n", encoding="utf-8")

    def _worktree_listed(self, path: Path) -> bool:
        listed = _git(self.repo, "worktree", "list", "--porcelain")
        return any(Path(line[len("worktree "):]).resolve() == path.resolve()
                   for line in listed.splitlines() if line.startswith("worktree "))

    def test_broken_workflow_yaml_fails_loud_and_cleans_up_worktree_and_branch(self):
        """Review round 1 #1 & #3: broken workflow.yaml must not silently fall back to proof.md and leak custom
 hidden_files; failed create must also remove the worktree folder, git registration, and branch."""
        self._prepare_spec_with_evidence()
        (self.repo / ".yunstack").mkdir(exist_ok=True)
        bad_configs = [
            ("invalid_value", (
                "preset: personal-app\nreview:\n  level: bogus\n  blackbox:\n    hidden_files:\n"
                "      - proof.md\n      - tdd-red.md\n"
            ).encode("utf-8")),
            ("bad_yaml", b"preset: personal-app\nreview:\n  blackbox:\n  - broken: [[\n"),
            ("non_utf8", b"\xff\xfe\x00\x01"),
            ("unknown_preset", b"preset: nonexistent-preset-xyz\n"),
        ]
        wt_path = self.repo.parent / "proj-sandboxes" / "bad-cfg"
        for label, payload in bad_configs:
            with self.subTest(case=label):
                (self.repo / ".yunstack" / "workflow.yaml").write_bytes(payload)
                _git(self.repo, "add", "-A")
                _git(self.repo, "commit", "-q", "-m", f"broken config {label}")

                result = self._create("bad-cfg", "--blackbox-spec", "specs/005-demo")
                self.assertEqual(result.returncode, 1, f"{label}: {result.stdout}\n{result.stderr}")
                self.assertIn("workflow.yaml", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertFalse(wt_path.exists(), f"{label}: worktree folder leaked")
                self.assertFalse(self._worktree_listed(wt_path), f"{label}: git worktree entry leaked")
                self.assertEqual(_git(self.repo, "branch", "--list", "sandbox/bad-cfg"), "",
                                 f"{label}: sandbox/bad-cfg branch leaked")

        # After fixing workflow.yaml, reusing the exact same name succeeds and hides tdd-red.md too.
        (self.repo / ".yunstack" / "workflow.yaml").write_text(
            "preset: personal-app\nreview:\n  blackbox:\n    hidden_files:\n      - proof.md\n      - tdd-red.md\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "fix config")
        info = self._created("bad-cfg", "--blackbox-spec", "specs/005-demo")
        wt = Path(info["path"])
        self.assertFalse((wt / "specs" / "005-demo" / "proof.md").exists())
        self.assertFalse((wt / "specs" / "005-demo" / "tdd-red.md").exists())

    def test_hidden_patterns_falls_back_only_on_import_or_missing_config(self):
        """Review round 1 #1: _hidden_patterns falls back to ['proof.md'] on ImportError or missing config,
 but raises RuntimeError on config errors."""
        from unittest import mock

        spec = importlib.util.spec_from_file_location("sandbox_worktree_under_test", WORKTREE_SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        real_import = __import__

        def fail_workflow_import(name, *args, **kwargs):
            if name == "tools.workflow_config":
                raise ImportError("standalone")
            return real_import(name, *args, **kwargs)

        with mock.patch("builtins.__import__", side_effect=fail_workflow_import):
            self.assertEqual(mod._hidden_patterns(self.repo), ["proof.md"])

        # Missing workflow.yaml + FileNotFoundError (e.g. missing presets folder in standalone layout) -> fallback
        with mock.patch("tools.workflow_config.load_valid_config", side_effect=FileNotFoundError("no presets")):
            self.assertEqual(mod._hidden_patterns(self.repo), ["proof.md"])

        # Existing workflow.yaml + FileNotFoundError (unknown preset) -> explicit RuntimeError
        (self.repo / ".yunstack").mkdir(exist_ok=True)
        (self.repo / ".yunstack" / "workflow.yaml").write_text("preset: ghost\n", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            mod._hidden_patterns(self.repo)

    def test_out_of_bounds_blackbox_spec_fails_before_creating_worktree_or_branch(self):
        """Review round 1 #3: invalid or escaping --blackbox-spec must fail before `git worktree add`,
 leaving no folder, worktree registration, or branch so retrying the same name succeeds."""
        self._prepare_spec_with_evidence()
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "add spec")

        wt_path = self.repo.parent / "proj-sandboxes" / "oob"
        bad_specs = [
            "../escape",
            "specs/../../escape",
            ".",
            "",
            "   ",
            str((self.repo / "specs" / "005-demo").resolve()),
        ]
        for bad in bad_specs:
            with self.subTest(blackbox_spec=bad):
                result = self._create("oob", "--blackbox-spec", bad)
                self.assertEqual(result.returncode, 1, f"{bad!r}: {result.stdout}\n{result.stderr}")
                self.assertNotIn("Traceback", result.stderr)
                self.assertFalse(wt_path.exists(), f"{bad!r}: worktree folder left behind")
                self.assertFalse(self._worktree_listed(wt_path), f"{bad!r}: git worktree entry left behind")
                self.assertEqual(_git(self.repo, "branch", "--list", "sandbox/oob"), "",
                                 f"{bad!r}: sandbox/oob branch left behind")

        # Retrying the same name with a valid spec succeeds cleanly.
        info = self._created("oob", "--blackbox-spec", "specs/005-demo")
        self.assertTrue(Path(info["path"]).is_dir())
        self.assertFalse((Path(info["path"]) / "specs" / "005-demo" / "proof.md").exists())

    def test_remove_clears_readonly_directories_and_prunes_when_git_remove_leaves_residue(self):
        """Remove clears read-only attributes on both files and nested directories and leaves no residue or git entry."""
        import stat
        from unittest import mock

        spec = importlib.util.spec_from_file_location("sandbox_worktree_ro", WORKTREE_SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        info = self._created("ro-dir-test")
        wt = Path(info["path"])
        nested = wt / "locked_dir" / "sub_dir"
        nested.mkdir(parents=True)
        ro_file = nested / "locked.txt"
        ro_file.write_text("locked\n", encoding="utf-8")
        os.chmod(ro_file, stat.S_IREAD)
        os.chmod(nested, stat.S_IREAD)
        os.chmod(wt / "locked_dir", stat.S_IREAD)

        # Simulate Windows git worktree remove failing to delete a read-only directory
        real_git = mod.git

        def flaky_git(cwd, *args):
            if args[:2] == ("worktree", "remove"):
                raise RuntimeError("failed to delete read-only directory")
            return real_git(cwd, *args)

        with mock.patch.object(mod, "git", side_effect=flaky_git):
            left = mod.remove(self.repo, str(wt))

        self.assertEqual(left, [], f"expected clean removal without residue: {left}")
        self.assertFalse(wt.exists(), "worktree directory must be completely deleted")
        self.assertFalse(self._worktree_listed(wt), "git worktree registration must be pruned")


if __name__ == "__main__":
    unittest.main()
