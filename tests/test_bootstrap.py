"""Tests for one-click bootstrap.

Uses isolated temp directories and fake CLI shims / fake installers so real
user home directories (~/.claude/) and real external tool installations are
never touched.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
BOOTSTRAP_PS1 = REPO / "bootstrap.ps1"
BOOTSTRAP_SH = REPO / "bootstrap.sh"
BOOTSTRAP_PY = REPO / "tools" / "bootstrap.py"
DOCTOR_PY = REPO / "tools" / "doctor.py"


def _working_bash() -> str | None:
    """Return a usable bash executable path if bash can actually run here, else None."""
    candidates = []
    found = shutil.which("bash")
    if found:
        candidates.append(found)
    if os.name == "nt":
        for p in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files\Git\usr\bin\bash.exe"):
            if Path(p).is_file() and p not in candidates:
                candidates.append(p)
    for exe in candidates:
        try:
            res = subprocess.run([exe, "-c", "echo ok"], capture_output=True, text=True, timeout=5)
            if res.returncode == 0 and "ok" in res.stdout:
                return exe
        except OSError:
            continue
    return None


def _make_fake_cli(bin_dir: Path, name: str, version_text: str) -> None:
    """Create a tiny fake CLI executable that responds to `--version`."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        cmd = bin_dir / f"{name}.cmd"
        cmd.write_text(f"@echo off\r\necho {version_text}\r\n", encoding="utf-8")
    sh = bin_dir / name
    sh.write_text(f"#!/usr/bin/env sh\necho \"{version_text}\"\n", encoding="utf-8", newline="\n")
    try:
        sh.chmod(sh.stat().st_mode | stat.S_IEXEC)
    except OSError:
        pass


def _make_fake_installer(work_dir: Path, fail_tools: tuple[str, ...] = ()) -> tuple[Path, Path]:
    """Create a fake external-tool installer script that logs calls instead of installing anything."""
    log_file = work_dir / "installer_calls.jsonl"
    py_script = work_dir / "fake_installer.py"
    py_script.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        f"LOG = Path({str(log_file)!r})\n"
        f"FAIL = set({list(fail_tools)!r})\n"
        "tool, os_name, cmd = sys.argv[1], sys.argv[2], sys.argv[3]\n"
        "with LOG.open('a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps({'tool': tool, 'os': os_name, 'cmd': cmd}, ensure_ascii=False) + '\\n')\n"
        "if tool in FAIL:\n"
        "    sys.stderr.write(f'simulated install failure for {tool}\\n')\n"
        "    sys.exit(1)\n"
        "print(f'fake installed {tool}')\n",
        encoding="utf-8",
    )
    return py_script, log_file


def _isolated_env(fake_home: Path, fake_bin: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    """Build an env whose HOME/USERPROFILE is isolated and PATH only exposes Python + fake_bin + OS shell."""
    if os.name == "nt":
        py_dir = str(Path(sys.executable).resolve().parent)
        sys32 = str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32")
        ps_dir = str(Path(sys32) / "WindowsPowerShell" / "v1.0")
        parts = [str(fake_bin), py_dir, sys32, ps_dir]
    else:
        # Not /usr/bin itself: real git/gh live there on CI runners and would leak into "missing tool" tests.
        sys_bin = fake_bin.parent / "sys-bin"
        sys_bin.mkdir(parents=True, exist_ok=True)
        links = {name: shutil.which(name) for name in ("sh", "bash", "env", "uname")}
        links["python"] = sys.executable
        links["python3"] = sys.executable
        for name, target in links.items():
            link = sys_bin / name
            if target and not link.exists():
                link.symlink_to(target)
        parts = [str(fake_bin), str(sys_bin)]
    env = {
        **os.environ,
        "HOME": str(fake_home),
        "USERPROFILE": str(fake_home),
        "YUNSTACK_HOME": str(fake_home / ".yunstack"),
        "PATH": os.pathsep.join(parts),
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
    }
    env.pop("YUNSTACK_BOOTSTRAP_INSTALLER", None)
    if extra:
        env.update(extra)
    return env


def _read_calls(log_file: Path) -> list[dict[str, str]]:
    if not log_file.is_file():
        return []
    return [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]


class TestBootstrapScriptsStructure(unittest.TestCase):
    def test_scripts_exist_and_no_agents_template_or_oauth(self):
        self.assertTrue(BOOTSTRAP_PS1.is_file(), "缺少 bootstrap.ps1")
        self.assertTrue(BOOTSTRAP_SH.is_file(), "缺少 bootstrap.sh")
        self.assertTrue(BOOTSTRAP_PY.is_file(), "缺少 tools/bootstrap.py")
        self.assertFalse((REPO / "templates" / "AGENTS.md.tmpl").exists(), "不可建立 templates/AGENTS.md.tmpl")

        sh_raw = BOOTSTRAP_SH.read_bytes()
        self.assertTrue(sh_raw.startswith(b"#!/usr/bin/env bash\n"), "bootstrap.sh 必須以 #!/usr/bin/env bash 與 LF 開頭")
        self.assertNotIn(b"\r\n", sh_raw, "bootstrap.sh 必須使用 LF 換行，不可含 CRLF")

        for path in (BOOTSTRAP_PS1, BOOTSTRAP_SH, BOOTSTRAP_PY):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("oauth", text.lower(), f"{path.name} 不可讀取或提及 OAuth token 抽取")
            self.assertNotIn("credentials.json", text.lower(), f"{path.name} 不可讀取本機憑證檔")


class TestBootstrapWindowsPs1(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "bootstrap.ps1 真機測試只在 Windows 執行")
    def test_default_install_only_sets_up_yunstack_and_reports_missing_tools(self):
        with tempfile.TemporaryDirectory(prefix="yunstack-bs-win-") as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            sibling = root / "other-project"
            sibling.mkdir()
            sibling_marker = sibling / "keep.txt"
            sibling_marker.write_text("untouched", encoding="utf-8")
            project = root / "fresh-project"
            fake_bin = root / "bin"
            _make_fake_cli(fake_bin, "git", "git version 2.47.0")
            _make_fake_cli(fake_bin, "claude", "2.0.0 (Claude Code)")
            installer, log_file = _make_fake_installer(root)
            env = _isolated_env(fake_home, fake_bin, {"YUNSTACK_BOOTSTRAP_INSTALLER": str(installer)})

            res = subprocess.run(
                [
                    "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                    "-File", str(BOOTSTRAP_PS1), "-Project", str(project),
                ],
                cwd=root, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            out = res.stdout + res.stderr
            self.assertEqual(res.returncode, 0, out)

            # Only yunstack config created in target project, hooks point to <yunstack>
            wf = project / ".yunstack" / "workflow.yaml"
            settings_path = project / ".claude" / "settings.json"
            self.assertTrue(wf.is_file(), out)
            self.assertIn("preset: personal-app", wf.read_text(encoding="utf-8"))
            self.assertTrue(settings_path.is_file(), out)
            settings_text = settings_path.read_text(encoding="utf-8")
            self.assertNotIn("<yunstack>", settings_text)
            self.assertIn(REPO.resolve().as_posix(), settings_text)
            settings = json.loads(settings_text)
            self.assertIn("Stop", settings["hooks"])
            self.assertIn("PreToolUse", settings["hooks"])
            self.assertIn("PostToolUse", settings["hooks"])
            self.assertIn("Edit(/.env)", settings.get("permissions", {}).get("deny", []))

            # Default mode MUST NOT install any external tool
            self.assertEqual(_read_calls(log_file), [], "不加全裝選項時不可執行任何外部工具安裝")
            self.assertIn("claude plugin install yunstack@yunstack", out, "下一步要教永久安裝 plugin，不是只對一次啟動有效的 --plugin-dir")
            self.assertIn("agy plugin install", out, "Antigravity 也要教永久安裝 plugin")

            # Must list missing tools and Windows install commands
            self.assertIn("herdr", out)
            self.assertIn("releases.herdr.dev/app/install.ps1", out)
            self.assertIn("gh", out)
            self.assertIn("GitHub.cli", out)
            self.assertIn("agy", out)
            self.assertIn("antigravity.google/cli/install.ps1", out)

            # Must NOT touch fake ~/.claude/ or sibling project
            self.assertFalse((fake_home / ".claude").exists(), "不可建立或修改 ~/.claude/")
            self.assertEqual(sibling_marker.read_text(encoding="utf-8"), "untouched")

            # doctor.py --level 1 FAIL count must be 0
            doc = subprocess.run(
                [sys.executable, str(DOCTOR_PY), "--level", "1", "--project", str(project), "--json"],
                cwd=project, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(doc.returncode, 0, doc.stdout + doc.stderr)
            report = json.loads(doc.stdout)
            self.assertEqual(report["fail_count"], 0, report)

    @unittest.skipUnless(os.name == "nt", "bootstrap.ps1 真機測試只在 Windows 執行")
    def test_ps1_install_tools_skips_installed_and_continues_on_failure(self):
        with tempfile.TemporaryDirectory(prefix="yunstack-bs-win-full-") as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            project = root / "fresh-project"
            fake_bin = root / "bin"
            _make_fake_cli(fake_bin, "git", "git version 2.47.0")
            _make_fake_cli(fake_bin, "claude", "2.0.0 (Claude Code)")
            installer, log_file = _make_fake_installer(root, fail_tools=("herdr",))
            env = _isolated_env(fake_home, fake_bin, {"YUNSTACK_BOOTSTRAP_INSTALLER": str(installer)})

            res = subprocess.run(
                [
                    "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                    "-File", str(BOOTSTRAP_PS1), "-Project", str(project), "-InstallTools",
                ],
                cwd=root, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            out = res.stdout + res.stderr
            self.assertNotEqual(res.returncode, 0, "有工具安裝失敗時應回非 0 結束碼")

            calls = _read_calls(log_file)
            called_tools = [c["tool"] for c in calls]
            self.assertEqual(called_tools, ["herdr", "gh", "agy"], f"應跳過已裝的 git/claude，失敗後繼續裝其餘工具：{calls}")
            self.assertTrue(all(c["os"] == "windows" for c in calls))
            self.assertIn("simulated install failure for herdr", out)
            self.assertIn("releases.herdr.dev/app/install.ps1", out)
            self.assertTrue((project / ".yunstack" / "workflow.yaml").is_file())
            self.assertFalse((fake_home / ".claude").exists())


class TestBootstrapCrossPlatformAndEdgeCases(unittest.TestCase):
    def test_macos_and_linux_parity_via_bootstrap_py(self):
        for target_os, expected_snippets in (
            ("macos", ("brew install git", "releases.herdr.dev/app/install.sh", "brew install gh", "claude.ai/install.sh", "antigravity.google/cli/install.sh")),
            ("linux", ("apt-get install -y git", "releases.herdr.dev/app/install.sh", "githubcli-archive-keyring.gpg", "claude.ai/install.sh", "antigravity.google/cli/install.sh")),
        ):
            with self.subTest(os=target_os), tempfile.TemporaryDirectory(prefix=f"yunstack-bs-{target_os}-") as tmp:
                root = Path(tmp)
                fake_home = root / "home"
                fake_home.mkdir()
                project = root / "app"
                fake_bin = root / "bin"
                fake_bin.mkdir()
                installer, log_file = _make_fake_installer(root)
                env = _isolated_env(fake_home, fake_bin, {"YUNSTACK_BOOTSTRAP_INSTALLER": str(installer)})

                # Default mode: no external tools installed, lists all 5 missing tools with OS commands
                res = subprocess.run(
                    [sys.executable, str(BOOTSTRAP_PY), "--project", str(project), "--os", target_os],
                    cwd=root, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
                )
                out = res.stdout + res.stderr
                self.assertEqual(res.returncode, 0, out)
                self.assertEqual(_read_calls(log_file), [])
                for snippet in expected_snippets:
                    self.assertIn(snippet, out)
                self.assertFalse((fake_home / ".claude").exists())

                # Full install mode: installs all 5 missing tools with OS-specific commands
                res2 = subprocess.run(
                    [sys.executable, str(BOOTSTRAP_PY), "--project", str(project), "--os", target_os, "--install-tools"],
                    cwd=root, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
                )
                out2 = res2.stdout + res2.stderr
                self.assertEqual(res2.returncode, 0, out2)
                calls = _read_calls(log_file)
                self.assertEqual([c["tool"] for c in calls], ["git", "herdr", "gh", "claude", "agy"])
                self.assertTrue(all(c["os"] == target_os for c in calls))

    def test_idempotent_rerun_preserves_existing_workflow_and_custom_settings(self):
        with tempfile.TemporaryDirectory(prefix="yunstack-bs-idem-") as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            project = root / "existing"
            (project / ".yunstack").mkdir(parents=True)
            (project / ".yunstack" / "workflow.yaml").write_text("preset: prototype\n", encoding="utf-8")
            (project / ".claude").mkdir(parents=True)
            (project / ".claude" / "settings.json").write_text(
                json.dumps({"customFlag": True, "permissions": {"deny": ["Bash(secret)"]}}, indent=2),
                encoding="utf-8",
            )
            fake_bin = root / "bin"
            _make_fake_cli(fake_bin, "git", "git version 2.47.0")
            _make_fake_cli(fake_bin, "claude", "2.0.0")
            env = _isolated_env(fake_home, fake_bin)

            for _ in range(2):
                res = subprocess.run(
                    [sys.executable, str(BOOTSTRAP_PY), "--project", str(project), "--os", "linux"],
                    cwd=root, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
                )
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

            self.assertEqual((project / ".yunstack" / "workflow.yaml").read_text(encoding="utf-8"), "preset: prototype\n")
            settings = json.loads((project / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertTrue(settings["customFlag"])
            self.assertIn("Bash(secret)", settings["permissions"]["deny"])
            self.assertEqual(len(settings["hooks"]["Stop"]), 1, "重複執行不可重複加入 Stop hook")
            self.assertEqual(len(settings["hooks"]["PreToolUse"]), 1, "重複執行不可重複加入 PreToolUse hook")
            self.assertEqual(len(settings["hooks"]["PostToolUse"]), 1, "重複執行不可重複加入 PostToolUse hook")

    def test_invalid_preset_and_corrupt_settings_fail_cleanly(self):
        with tempfile.TemporaryDirectory(prefix="yunstack-bs-err-") as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            fake_bin = root / "bin"
            fake_bin.mkdir()
            env = _isolated_env(fake_home, fake_bin)

            bad_preset_proj = root / "bad-preset"
            res1 = subprocess.run(
                [sys.executable, str(BOOTSTRAP_PY), "--project", str(bad_preset_proj), "--preset", "no-such-preset"],
                cwd=root, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertNotEqual(res1.returncode, 0)
            self.assertIn("no-such-preset", res1.stdout + res1.stderr)
            self.assertIn("[FAIL]", res1.stderr)  # review round 1: must fail cleanly, not crash
            self.assertNotIn("Traceback", res1.stdout + res1.stderr)
            self.assertIn("personal-app", res1.stderr)  # lists the valid presets
            self.assertFalse((bad_preset_proj / ".yunstack" / "workflow.yaml").exists())

            corrupt_proj = root / "corrupt"
            (corrupt_proj / ".claude").mkdir(parents=True)
            (corrupt_proj / ".claude" / "settings.json").write_text("{not json", encoding="utf-8")
            res2 = subprocess.run(
                [sys.executable, str(BOOTSTRAP_PY), "--project", str(corrupt_proj)],
                cwd=root, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertNotEqual(res2.returncode, 0)
            self.assertIn("JSON", res2.stdout + res2.stderr)
            self.assertEqual((corrupt_proj / ".claude" / "settings.json").read_text(encoding="utf-8"), "{not json")

            file_target = root / "not-a-dir.txt"
            file_target.write_text("hi", encoding="utf-8")
            res3 = subprocess.run(
                [sys.executable, str(BOOTSTRAP_PY), "--project", str(file_target)],
                cwd=root, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertNotEqual(res3.returncode, 0)
            self.assertIn("不是資料夾", res3.stdout + res3.stderr)

    def test_existing_workflow_with_unknown_preset_fails_before_writing(self):
        with tempfile.TemporaryDirectory(prefix="yunstack-bs-badwf-") as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            fake_bin = root / "bin"
            fake_bin.mkdir()
            env = _isolated_env(fake_home, fake_bin)
            project = root / "bad-wf"
            (project / ".yunstack").mkdir(parents=True)
            (project / ".yunstack" / "workflow.yaml").write_text("preset: no-such-preset\n", encoding="utf-8")
            res = subprocess.run(
                [sys.executable, str(BOOTSTRAP_PY), "--project", str(project)],
                cwd=root, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            out = res.stdout + res.stderr
            self.assertNotEqual(res.returncode, 0, out)
            self.assertIn("[FAIL]", res.stderr)
            self.assertNotIn("Traceback", out)
            self.assertFalse((project / ".claude" / "settings.json").exists())  # nothing half-written

    @unittest.skipUnless(os.name == "nt", "bootstrap.ps1 真機測試只在 Windows 執行")
    def test_ps1_project_path_with_space_and_trailing_backslash(self):
        with tempfile.TemporaryDirectory(prefix="yunstack-bs-space-") as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            fake_bin = root / "bin"
            fake_bin.mkdir()
            env = _isolated_env(fake_home, fake_bin)
            project = root / "dir with space"
            project.mkdir()
            res = subprocess.run(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(BOOTSTRAP_PS1),
                 "-Project", str(project) + "\\", "-Preset", "prototype"],
                cwd=root, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            out = res.stdout + res.stderr
            self.assertNotIn("WinError 123", out)
            self.assertTrue((project / ".yunstack" / "workflow.yaml").is_file(), out)

    def test_bootstrap_sh_when_bash_is_available(self):
        bash = _working_bash()
        if bash is None:
            self.skipTest("此環境的 bash 無法啟動（例如 Windows 沙盒限制）；CI ubuntu-latest 與本機會實際執行")
        with tempfile.TemporaryDirectory(prefix="yunstack-bs-sh-") as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            project = root / "sh-project"
            fake_bin = root / "bin"
            _make_fake_cli(fake_bin, "git", "git version 2.47.0")
            _make_fake_cli(fake_bin, "agy", "0.1.0")
            installer, log_file = _make_fake_installer(root, fail_tools=("gh",))
            env = _isolated_env(fake_home, fake_bin, {"YUNSTACK_BOOTSTRAP_INSTALLER": str(installer)})

            res = subprocess.run(
                [bash, str(BOOTSTRAP_SH), "--project", str(project), "--os", "linux"],
                cwd=root, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            out = res.stdout + res.stderr
            self.assertEqual(res.returncode, 0, out)
            self.assertEqual(_read_calls(log_file), [])
            self.assertTrue((project / ".yunstack" / "workflow.yaml").is_file())
            self.assertTrue((project / ".claude" / "settings.json").is_file())
            self.assertFalse((fake_home / ".claude").exists())

            doc = subprocess.run(
                [sys.executable, str(DOCTOR_PY), "--level", "1", "--project", str(project), "--json"],
                cwd=project, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(doc.returncode, 0, doc.stdout + doc.stderr)
            self.assertEqual(json.loads(doc.stdout)["fail_count"], 0)

            res2 = subprocess.run(
                [bash, str(BOOTSTRAP_SH), "--project", str(project), "--os", "linux", "--install-tools"],
                cwd=root, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            out2 = res2.stdout + res2.stderr
            self.assertNotEqual(res2.returncode, 0, out2)
            calls = _read_calls(log_file)
            self.assertEqual([c["tool"] for c in calls], ["herdr", "gh", "claude"])
            self.assertIn("simulated install failure for gh", out2)


class TestBootstrapGitMainBranchAlignment(unittest.TestCase):
    """Bootstrap aligns git.main_branch with the repository's default branch (master, main, or custom)."""

    def test_aligns_main_branch_for_master_main_and_custom_repos(self):
        from tests.git_repo import make_repo
        from tools.bootstrap import install_yunstack_config
        from tools.workflow_config import load_valid_config

        for branch in ("master", "main", "trunk"):
            with self.subTest(branch=branch), tempfile.TemporaryDirectory(prefix=f"yunstack-bs-br-{branch}-") as tmp:
                repo = make_repo(Path(tmp) / "proj", branch=branch)
                install_yunstack_config(repo, preset="personal-app")
                cfg = load_valid_config(project_root=repo)
                self.assertEqual(cfg["git"]["main_branch"], branch)
                self.assertEqual(cfg["verification"]["review_rules_ref"], branch)

    def test_aligns_unborn_head_master_repo(self):
        from tests.git_repo import make_repo
        from tools.bootstrap import install_yunstack_config
        from tools.workflow_config import load_valid_config

        with tempfile.TemporaryDirectory(prefix="yunstack-bs-unborn-") as tmp:
            repo = make_repo(Path(tmp) / "proj", branch="master", commit=False)
            install_yunstack_config(repo, preset="personal-app")
            cfg = load_valid_config(project_root=repo)
            self.assertEqual(cfg["git"]["main_branch"], "master")

    def test_master_repo_branch_diff_and_post_check_work_after_bootstrap(self):
        from tests.git_repo import git, make_repo
        from tools.bootstrap import install_yunstack_config
        from tools.check_spec import _branch_changes
        from tools.workflow_config import load_valid_config

        with tempfile.TemporaryDirectory(prefix="yunstack-bs-diff-") as tmp:
            repo = make_repo(Path(tmp) / "proj", branch="master")
            install_yunstack_config(repo, preset="personal-app")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "init yunstack")
            git(repo, "checkout", "-q", "-b", "feat/demo")
            (repo / "app.py").write_text("print('ok')\n", encoding="utf-8")
            git(repo, "add", "app.py")
            git(repo, "commit", "-q", "-m", "add app")

            cfg = load_valid_config(project_root=repo)
            self.assertEqual(cfg["git"]["main_branch"], "master")
            changes = _branch_changes(repo, cfg["git"]["main_branch"])
            self.assertIn("app.py", changes)

    def test_quotes_yaml_scalar_like_branch_names(self):
        from tests.git_repo import make_repo
        from tools.bootstrap import install_yunstack_config
        from tools.workflow_config import load_valid_config

        for branch in ("1.0", "true", "null"):
            with self.subTest(branch=branch), tempfile.TemporaryDirectory(prefix="yunstack-bs-qbr-") as tmp:
                repo = make_repo(Path(tmp) / "proj", branch=branch)
                install_yunstack_config(repo, preset="personal-app")
                cfg = load_valid_config(project_root=repo)
                self.assertIsInstance(cfg["git"]["main_branch"], str)
                self.assertEqual(cfg["git"]["main_branch"], branch)


class TestBootstrapRolesTemplateSelection(unittest.TestCase):
    """Bootstrap auto-generates .yunstack/roles.yaml from dual/single templates using fake CLI shims."""

    def test_bootstrap_creates_dual_or_single_roles_based_on_installed_clis(self):
        from tools.workflow_config import ROLE_NAMES, parse_yaml_text, primary_role, validate_roles

        cases = (
            (("claude", "agy"), "claude", "antigravity"),
            (("claude",), "claude", "claude"),
            (("agy",), "antigravity", "antigravity"),
        )
        for clis, expected_coord, expected_worker in cases:
            with self.subTest(clis=clis), tempfile.TemporaryDirectory(prefix="yunstack-bs-roles-") as tmp:
                root = Path(tmp)
                fake_home = root / "home"
                fake_home.mkdir()
                fake_bin = root / "bin"
                _make_fake_cli(fake_bin, "git", "git version 2.47.0")
                for cli in clis:
                    _make_fake_cli(fake_bin, cli, f"{cli} 1.0.0")
                project = root / "app"
                env = _isolated_env(fake_home, fake_bin)

                res = subprocess.run(
                    [sys.executable, str(BOOTSTRAP_PY), "--project", str(project), "--os", "linux"],
                    cwd=root, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
                )
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                roles_path = project / ".yunstack" / "roles.yaml"
                self.assertTrue(roles_path.is_file(), res.stdout)
                data = parse_yaml_text(roles_path.read_text(encoding="utf-8"))
                self.assertEqual(validate_roles(data), [])
                self.assertEqual(primary_role(data, "coordinator")["engine"], expected_coord)
                for role in ROLE_NAMES:
                    if role != "coordinator":
                        self.assertEqual(primary_role(data, role)["engine"], expected_worker, role)

    def test_bootstrap_preserves_existing_roles_yaml_on_rerun(self):
        with tempfile.TemporaryDirectory(prefix="yunstack-bs-roles-keep-") as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            fake_bin = root / "bin"
            _make_fake_cli(fake_bin, "git", "git version 2.47.0")
            _make_fake_cli(fake_bin, "claude", "2.0.0")
            _make_fake_cli(fake_bin, "agy", "0.1.0")
            project = root / "app"
            (project / ".yunstack").mkdir(parents=True)
            custom = "# keep custom roles\nroles:\n  coordinator:\n    engine: claude\n    model: opus\n    effort: high\n"
            (project / ".yunstack" / "roles.yaml").write_text(custom, encoding="utf-8")
            env = _isolated_env(fake_home, fake_bin)

            res = subprocess.run(
                [sys.executable, str(BOOTSTRAP_PY), "--project", str(project), "--os", "linux"],
                cwd=root, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertEqual((project / ".yunstack" / "roles.yaml").read_text(encoding="utf-8"), custom)


def _find_crlf_shell_scripts(root: Path) -> list[str]:
    found: list[str] = []
    for path in sorted(root.rglob("*.sh")):
        if ".git" in path.parts or "__pycache__" in path.parts:
            continue
        if b"\r\n" in path.read_bytes():
            found.append(path.relative_to(root).as_posix())
    return found


class TestShellScriptsLineEndings(unittest.TestCase):
    """Every .sh script in the repository must use LF line endings (no CRLF)."""

    def test_all_repo_shell_scripts_have_no_crlf(self):
        sh_files = [p for p in REPO.rglob("*.sh") if ".git" not in p.parts and "__pycache__" not in p.parts]
        self.assertTrue(sh_files, "repo 應至少包含一個 .sh 檔")
        self.assertEqual(_find_crlf_shell_scripts(REPO), [], "下列 .sh 檔含有 CRLF（\\r\\n），請改回 LF")

    def test_detector_catches_crlf_shell_script(self):
        with tempfile.TemporaryDirectory(prefix="yunstack-crlf-") as tmp:
            root = Path(tmp)
            (root / "ok.sh").write_bytes(b"#!/usr/bin/env bash\necho ok\n")
            (root / "sub").mkdir()
            (root / "sub" / "bad.sh").write_bytes(b"#!/usr/bin/env bash\r\necho bad\r\n")
            self.assertEqual(_find_crlf_shell_scripts(root), ["sub/bad.sh"])


class TestHerdrAppInstallUrls(unittest.TestCase):
    """Herdr installation uses the official desktop app installer scripts across Windows, macOS, and Linux."""

    def test_herdr_tool_spec_uses_official_app_install_scripts(self):
        from tools.bootstrap import TOOL_SPECS

        herdr = next(spec for spec in TOOL_SPECS if spec["name"] == "herdr")
        win = herdr["install"]["windows"]
        self.assertIn("https://releases.herdr.dev/app/install.ps1", win["manual"])
        self.assertIn("https://releases.herdr.dev/app/install.ps1", " ".join(win["argv"]))
        self.assertNotIn("releases.herdr.dev/core/", win["manual"])
        for unix_os in ("macos", "linux"):
            info = herdr["install"][unix_os]
            self.assertIn("https://releases.herdr.dev/app/install.sh", info["manual"])
            self.assertIn("https://releases.herdr.dev/app/install.sh", " ".join(info["argv"]))
            self.assertNotIn("releases.herdr.dev/core/", info["manual"])


class TestBootstrapSkillLoadCheck(unittest.TestCase):
    """Bootstrap checks whether yunstack Skill/plugin is loaded in installed CLIs and prints install/restart guidance."""

    def test_bootstrap_reports_missing_skill_load_for_installed_claude_and_agy(self):
        with tempfile.TemporaryDirectory(prefix="yunstack-bs-skill-") as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            fake_bin = root / "bin"
            _make_fake_cli(fake_bin, "git", "git version 2.47.0")
            _make_fake_cli(fake_bin, "claude", "2.0.0")
            _make_fake_cli(fake_bin, "agy", "0.2.0")
            project = root / "app"
            env = _isolated_env(fake_home, fake_bin)
            res = subprocess.run(
                [sys.executable, str(BOOTSTRAP_PY), "--project", str(project), "--os", "linux"],
                cwd=root, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("skill-claude", res.stdout)
            self.assertIn("skill-antigravity", res.stdout)
            self.assertIn("claude plugin install", res.stdout)
            self.assertIn("agy plugin install", res.stdout)
            self.assertIn("重開", res.stdout)


class TestBootstrapAgyHooks(unittest.TestCase):
    """bootstrap wires .agents/hooks.json so agy commands also go through safety_guard (user decision 2026-12-15)."""

    def _run(self, root: Path, project: Path) -> subprocess.CompletedProcess:
        fake_home = root / "home"
        fake_home.mkdir(exist_ok=True)
        fake_bin = root / "bin"
        _make_fake_cli(fake_bin, "git", "git version 2.47.0")
        return subprocess.run(
            [sys.executable, str(BOOTSTRAP_PY), "--project", str(project), "--os", "linux"],
            cwd=root, env=_isolated_env(fake_home, fake_bin), capture_output=True, text=True,
            encoding="utf-8", errors="replace",
        )

    def test_agy_hooks_wired_with_absolute_path_and_rerun_is_idempotent(self):
        with tempfile.TemporaryDirectory(prefix="yunstack-bs-agy-") as tmp:
            root = Path(tmp)
            project = root / "proj"
            (project / ".agents").mkdir(parents=True)
            (project / ".agents" / "hooks.json").write_text(json.dumps({"mine": {"PreInvocation": []}}), encoding="utf-8")
            for _ in range(2):
                res = self._run(root, project)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            hooks = json.loads((project / ".agents" / "hooks.json").read_text(encoding="utf-8"))
            self.assertIn("mine", hooks, "既有的 agy hook 要保留")
            text = json.dumps(hooks)
            commands = [h["command"] for g in hooks["yunstack-safety"]["PreToolUse"] for h in g["hooks"]]
            self.assertEqual(len(commands), 1, "重複執行不可重複加入")
            self.assertIn(REPO.resolve().as_posix(), commands[0])
            self.assertNotIn("<yunstack>", text)
            self.assertIn("agy_adapter.py", hooks["yunstack-safety"]["Stop"][0]["command"])

    def test_corrupt_agy_hooks_fail_cleanly_before_writing(self):
        with tempfile.TemporaryDirectory(prefix="yunstack-bs-agy-bad-") as tmp:
            root = Path(tmp)
            project = root / "proj"
            (project / ".agents").mkdir(parents=True)
            (project / ".agents" / "hooks.json").write_text("{not json", encoding="utf-8")
            res = self._run(root, project)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("[FAIL]", res.stderr)
            self.assertIn("hooks.json", res.stderr)
            self.assertNotIn("Traceback", res.stdout + res.stderr)
            self.assertFalse((project / ".yunstack" / "workflow.yaml").exists())


if __name__ == "__main__":
    unittest.main()
