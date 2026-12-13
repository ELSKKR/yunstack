"""tools/ci_render.py: GitHub Actions workflows from `cicd` + `verification`.

Every test reads the rendered YAML back with the yunstack YAML parser, never the dicts the
renderer built, so a file GitHub would read differently fails here first.
Not run on GitHub: there is no remote and no `act` here.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.git_repo import make_repo
from tools.ci_render import ACTIONS, render, to_yaml, yunstack_path
from tools.workflow_config import REPO_ROOT, list_presets, load_preset, parse_yaml_text, validate_config

CHECKS = ["python -m unittest discover -s tests", 'python tools/lint_context.py "AGENTS.md"']
FAST, DEEP, CD = "yunstack-fast-gate.yml", "yunstack-deep-gate.yml", "yunstack-cd.yml"
BASH = shutil.which("bash")


def config(preset: str = "personal-app", checks: list[str] | None = None, **cicd) -> dict:
    cfg = load_preset(preset)
    cfg["verification"]["checks"] = list(CHECKS if checks is None else checks)
    quality = cicd.pop("quality_gate", {})
    cfg["cicd"].update(cicd)
    cfg["cicd"]["quality_gate"].update(quality)
    return cfg


def workflows(cfg: dict) -> dict[str, dict]:
    return {name: parse_yaml_text(text) for name, text in render(cfg, yunstack=".").items()}


def job_steps(workflow: dict, job: str) -> list[dict]:
    return workflow["jobs"][job]["steps"]


def runs(workflow: dict, job: str) -> list[str]:
    return [step["run"] for step in job_steps(workflow, job) if "run" in step]


def step_using(workflow: dict, job: str, action: str) -> dict:
    return next(step for step in job_steps(workflow, job) if step.get("uses", "").startswith(action))


class TestStagesByTier(unittest.TestCase):
    def test_each_tier_renders_its_stages(self):
        expected = {
            "off": set(), "upstream-only": set(), "fast": {FAST}, "diff-gate": {FAST},
            "deep": {FAST, DEEP}, "full-cd": {FAST, DEEP, CD},
        }
        for tier, names in expected.items():
            self.assertEqual(set(render(config(tier=tier), yunstack=".")), names, tier)

    def test_personal_app_gets_the_fast_gate_and_prototype_gets_nothing(self):
        self.assertEqual(set(render(config("personal-app"), yunstack=".")), {FAST})
        self.assertEqual(render(config("prototype"), yunstack="."), {})


class TestFastGate(unittest.TestCase):
    def test_runs_every_check_once_in_order(self):
        fast = workflows(config())[FAST]
        commands = [run for run in runs(fast, "fast-gate") if run in CHECKS]
        self.assertEqual(commands, CHECKS)

    def test_checkout_fetches_full_history_for_the_commit_range(self):
        checkout = step_using(workflows(config())[FAST], "fast-gate", "actions/checkout@")
        self.assertEqual(checkout["with"]["fetch-depth"], 0)

    def test_pr_and_main_runs_on_pull_requests_and_pushes_to_main(self):
        on = workflows(config(trigger="pr-and-main"))[FAST]["on"]
        self.assertEqual(on["pull_request"]["branches"], ["main"])
        self.assertEqual(on["push"]["branches"], ["main"])

    def test_every_push_runs_on_all_branches_and_not_again_for_the_pr(self):
        on = workflows(config(trigger="every-push"))[FAST]["on"]
        self.assertEqual(set(on), {"push"})
        self.assertIsNone(on["push"])

    def test_with_a_deep_gate_each_event_runs_the_checks_once(self):
        for trigger in ("pr-and-main", "every-push"):
            files = workflows(config(tier="deep", trigger=trigger))
            main_push = [n for n, wf in files.items() if self._runs_on_push_to_main(wf["on"])]
            self.assertEqual(main_push, [DEEP], trigger)

    @staticmethod
    def _runs_on_push_to_main(on: dict) -> bool:
        if "push" not in on:
            return False
        push = on["push"] or {}
        if "branches" in push:
            return "main" in push["branches"]
        return "main" not in push.get("branches-ignore", [])


class TestQualityGate(unittest.TestCase):
    def _job(self, provider: str, fail_on_missing_token: bool = True, tier: str = "fast") -> dict:
        quality = {"provider": provider, "fail_on_missing_token": fail_on_missing_token}
        return workflows(config(tier=tier, quality_gate=quality))

    def _token_run(self, fail: bool, token: str) -> tuple[int, str]:
        step = next(s for s in job_steps(self._job("sonarcloud", fail)[FAST], "quality-gate") if s.get("id") == "token")
        self.assertEqual(step["env"]["TOKEN"], "${{ secrets.SONAR_TOKEN }}")
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "out"
            output.write_text("", encoding="utf-8")
            env = {**os.environ, "TOKEN": token, "GITHUB_OUTPUT": str(output)}
            result = subprocess.run([BASH, "-c", step["run"]], env=env, capture_output=True, text=True)
            return result.returncode, output.read_text(encoding="utf-8")

    def test_none_has_no_quality_job(self):
        self.assertNotIn("quality-gate", self._job("none")[FAST]["jobs"])

    @unittest.skipUnless(BASH, "needs bash to run the step script")
    def test_missing_token_fails_when_configured_to(self):
        code, _ = self._token_run(fail=True, token="")
        self.assertNotEqual(code, 0)
        self.assertEqual(self._token_run(fail=True, token="abc"), (0, "present=true\n"))

    @unittest.skipUnless(BASH, "needs bash to run the step script")
    def test_missing_token_skips_the_scan_when_allowed(self):
        self.assertEqual(self._token_run(fail=False, token=""), (0, "present=false\n"))
        scan = step_using(self._job("sonarcloud", False)[FAST], "quality-gate", "SonarSource/sonarqube-scan-action@")
        self.assertEqual(scan["if"], "steps.token.outputs.present == 'true'")

    def test_sonarcloud_waits_for_the_quality_gate_result(self):
        scan = step_using(self._job("sonarcloud")[FAST], "quality-gate", "SonarSource/sonarqube-scan-action@")
        self.assertEqual(scan["env"]["SONAR_TOKEN"], "${{ secrets.SONAR_TOKEN }}")
        self.assertIn("-Dsonar.qualitygate.wait=true", scan["with"]["args"])

    def test_codacy_reads_its_project_token(self):
        steps = job_steps(self._job("codacy")[FAST], "quality-gate")
        self.assertEqual(next(s for s in steps if s.get("id") == "token")["env"]["TOKEN"], "${{ secrets.CODACY_PROJECT_TOKEN }}")
        scan = step_using(self._job("codacy")[FAST], "quality-gate", "codacy/codacy-analysis-cli-action@")
        self.assertEqual(scan["with"]["project-token"], "${{ secrets.CODACY_PROJECT_TOKEN }}")

    def test_codeql_needs_no_token_but_may_write_security_events(self):
        job = self._job("codeql")[FAST]["jobs"]["quality-gate"]
        self.assertFalse(any(s.get("id") == "token" for s in job["steps"]))
        uses = [s.get("uses", "") for s in job["steps"]]
        self.assertTrue(any(u.startswith("github/codeql-action/init@") for u in uses))
        self.assertTrue(any(u.startswith("github/codeql-action/analyze@") for u in uses))
        self.assertEqual(job["permissions"]["security-events"], "write")

    def test_deep_gate_also_scans_main(self):
        self.assertIn("quality-gate", self._job("sonarcloud", tier="deep")[DEEP]["jobs"])


class TestCoverageForTheScan(unittest.TestCase):
    """cicd.quality_gate.coverage_commands: write the coverage report the scanner reads, in the scan job."""

    SETUP = "python -m pip install -r requirements-dev.txt"
    COVERAGE = ["python -m coverage run -m unittest", "python -m coverage xml"]

    def _steps(self, coverage_commands: list[str] | None = None) -> list[dict]:
        quality = {"provider": "sonarcloud", "fail_on_missing_token": False}
        if coverage_commands is not None:
            quality["coverage_commands"] = coverage_commands
        cfg = config(quality_gate=quality)
        cfg["cicd"]["setup"] = [self.SETUP]
        return job_steps(workflows(cfg)[FAST], "quality-gate")

    def test_setup_then_coverage_commands_run_before_the_scan(self):
        steps = self._steps(self.COVERAGE)
        order = [s.get("run") or s.get("uses", "") for s in steps]
        scan = next(i for i, s in enumerate(order) if s.startswith("SonarSource/sonarqube-scan-action@"))
        python = next(i for i, s in enumerate(order) if s.startswith("actions/setup-python@"))
        self.assertLess(python, order.index(self.SETUP))
        self.assertLess(order.index(self.SETUP), order.index(self.COVERAGE[0]))
        self.assertLess(order.index(self.COVERAGE[0]), order.index(self.COVERAGE[1]))
        self.assertLess(order.index(self.COVERAGE[1]), scan)

    def test_coverage_steps_are_skipped_with_the_scan_when_the_token_is_missing(self):
        steps = self._steps(self.COVERAGE)
        token = next(i for i, s in enumerate(steps) if s.get("id") == "token")
        for step in steps[token + 1:]:
            self.assertEqual(step["if"], "steps.token.outputs.present == 'true'", step)

    def test_without_coverage_commands_the_job_only_scans(self):
        for commands in (None, []):
            steps = self._steps(commands)
            self.assertFalse(any("run" in s and s.get("id") != "token" for s in steps), commands)
            self.assertFalse(any(s.get("uses", "").startswith("actions/setup-python@") for s in steps), commands)

    def test_validation(self):
        cfg = load_preset("personal-app")
        self.assertEqual([e for e in validate_config(cfg) if "coverage_commands" in e], [])
        for bad in ("coverage xml", ["ok", ""], [3]):
            cfg["cicd"]["quality_gate"]["coverage_commands"] = bad
            self.assertTrue(any("cicd.quality_gate.coverage_commands" in e for e in validate_config(cfg)), bad)


class TestDeepGateAndCd(unittest.TestCase):
    def test_deep_gate_runs_on_main_on_a_schedule_and_by_hand(self):
        on = workflows(config(tier="deep"))[DEEP]["on"]
        self.assertEqual(on["push"]["branches"], ["main"])
        self.assertTrue(on["schedule"][0]["cron"])
        self.assertIn("workflow_dispatch", on)

    def test_coverage_floor_only_when_set(self):
        deep = workflows(config(tier="deep", coverage_min_pct=80))[DEEP]
        self.assertTrue(any("--fail-under=80" in run for run in runs(deep, "deep-gate")))
        deep = workflows(config(tier="deep", coverage_min_pct=0))[DEEP]
        self.assertFalse(any("--fail-under" in run for run in runs(deep, "deep-gate")))

    def test_cd_rechecks_the_tag_then_publishes_a_release(self):
        cd = workflows(config(tier="full-cd"))[CD]
        self.assertEqual(cd["on"]["push"]["tags"], ["v*"])
        commands = runs(cd, "release")
        self.assertEqual([c for c in commands if c in CHECKS], CHECKS)
        self.assertIn("gh release create", commands[-1])
        self.assertEqual(cd["jobs"]["release"]["permissions"]["contents"], "write")


class TestChecksRequired(unittest.TestCase):
    def test_empty_checks_without_a_reason_is_refused(self):
        with self.assertRaisesRegex(ValueError, "verification.checks"):
            render(config(checks=[]), yunstack=".")

    def test_no_tests_reason_renders_a_gate_without_test_steps(self):
        cfg = config(checks=[])
        cfg["verification"]["no_tests_reason"] = "純文件專案"
        fast = workflows(cfg)[FAST]
        self.assertFalse([r for r in runs(fast, "fast-gate") if "check_spec" not in r])


class TestGithubShape(unittest.TestCase):
    def test_every_rendered_workflow_has_the_shape_github_needs(self):
        catalog = list_presets()
        seen = 0
        for preset in catalog["stable"] + catalog["beta"]:
            for tier in ("fast", "deep", "full-cd"):
                for name, wf in workflows(config(preset, tier=tier)).items():
                    seen += 1
                    where = f"{preset}/{tier}/{name}"
                    self.assertTrue(wf["name"] and wf["on"], where)
                    for job_name, job in wf["jobs"].items():
                        self.assertEqual(job["runs-on"], "ubuntu-latest", f"{where}:{job_name}")
                        self.assertTrue(job["steps"], f"{where}:{job_name}")
                        for step in job["steps"]:
                            self.assertEqual(len({"uses", "run"} & set(step)), 1, f"{where}:{job_name}:{step}")
        self.assertEqual(seen, 6 * len(catalog["stable"] + catalog["beta"]))

    def test_yaml_round_trips_tricky_strings(self):
        data = {
            "on": {"push": None, "schedule": [{"cron": "0 18 * * 0"}]},
            "steps": [
                {"run": 'echo "a # b" \\ c: ${{ x }}', "if": "x == 'true'"},
                {"run": "first\nsecond \\ end", "with": {"python-version": "3.12", "n": 0, "b": True}},
            ],
            "empty": [],
        }
        self.assertEqual(parse_yaml_text(to_yaml(data)), data)


class TestSetupCommands(unittest.TestCase):
    """cicd.setup: commands every stage runs before the checks, e.g. installing test dependencies."""

    def test_setup_runs_before_the_checks_in_every_stage(self):
        cfg = config(tier="full-cd")
        cfg["cicd"]["setup"] = ["python -m pip install -r requirements-dev.txt"]
        files = workflows(cfg)
        self.assertEqual(set(files), {FAST, DEEP, CD})
        for name, wf in files.items():
            job = next(iter(wf["jobs"]))
            commands = runs(wf, job)
            self.assertLess(commands.index(cfg["cicd"]["setup"][0]), commands.index(CHECKS[0]), name)

    def test_setup_is_optional_but_must_be_a_list_of_commands(self):
        cfg = load_preset("personal-app")
        self.assertEqual([e for e in validate_config(cfg) if "cicd.setup" in e], [])
        for bad in ("pip install x", ["ok", ""], [3]):
            cfg["cicd"]["setup"] = bad
            self.assertTrue(any("cicd.setup" in e for e in validate_config(cfg)), bad)


class TestDeepSchedule(unittest.TestCase):
    """cicd.deep_schedule: the Deep Gate's cron; "" turns the schedule off."""

    def test_default_is_sunday_18_utc(self):
        on = workflows(config(tier="deep"))[DEEP]["on"]
        self.assertEqual(on["schedule"], [{"cron": "0 18 * * 0"}])

    def test_custom_schedule(self):
        on = workflows(config(tier="deep", deep_schedule="30 2 * * 1-5"))[DEEP]["on"]
        self.assertEqual(on["schedule"], [{"cron": "30 2 * * 1-5"}])

    def test_empty_string_turns_the_schedule_off(self):
        on = workflows(config(tier="deep", deep_schedule=""))[DEEP]["on"]
        self.assertNotIn("schedule", on)
        self.assertEqual(on["push"]["branches"], ["main"])

    def test_validation(self):
        cfg = load_preset("personal-app")
        for good in ("", "0 18 * * 0"):
            cfg["cicd"]["deep_schedule"] = good
            self.assertEqual([e for e in validate_config(cfg) if "deep_schedule" in e], [], good)
        for bad in ("weekly", "0 18 * *", 3):
            cfg["cicd"]["deep_schedule"] = bad
            self.assertTrue(any("cicd.deep_schedule" in e for e in validate_config(cfg)), bad)


class TestRunsOn(unittest.TestCase):
    """cicd.runs_on: the runner every job uses; steps always run in bash so their scripts work on any runner."""

    def test_every_job_uses_the_configured_runner_and_bash(self):
        files = workflows(config(tier="full-cd", runs_on="windows-latest", quality_gate={"provider": "sonarcloud"}))
        for name, wf in files.items():
            self.assertEqual(wf["defaults"]["run"]["shell"], "bash", name)
            for job_name, job in wf["jobs"].items():
                self.assertEqual(job["runs-on"], "windows-latest", f"{name}:{job_name}")

    def test_validation(self):
        cfg = load_preset("personal-app")
        cfg["cicd"]["runs_on"] = "macos-latest"
        self.assertEqual([e for e in validate_config(cfg) if "runs_on" in e], [])
        for bad in ("", 3):
            cfg["cicd"]["runs_on"] = bad
            self.assertTrue(any("cicd.runs_on" in e for e in validate_config(cfg)), bad)


class TestActionVersions(unittest.TestCase):
    """Every action and its version lives in ci_render.ACTIONS."""

    def test_every_uses_comes_from_the_one_table(self):
        seen = set()
        for provider in ("none", "sonarcloud", "codacy", "codeql"):
            for wf in workflows(config(tier="full-cd", quality_gate={"provider": provider})).values():
                for job in wf["jobs"].values():
                    seen |= {step["uses"] for step in job["steps"] if "uses" in step}
        self.assertTrue(seen)
        self.assertLessEqual(seen, set(ACTIONS.values()))
        self.assertEqual(seen, set(ACTIONS.values()), "ACTIONS has an entry no workflow uses")


class TestPythonVersion(unittest.TestCase):
    """environment.pinned_runtime picks the CI Python (+ 3.4)."""

    def _version(self, pinned) -> str:
        cfg = config(tier="full-cd")
        cfg["environment"]["pinned_runtime"] = pinned
        versions = {
            step_using(wf, next(iter(wf["jobs"])), "actions/setup-python@")["with"]["python-version"]
            for wf in workflows(cfg).values()
        }
        self.assertEqual(len(versions), 1)
        return versions.pop()

    def test_a_version_is_used_as_is(self):
        self.assertEqual(self._version("3.10"), "3.10")

    def test_keywords_fall_back_to_the_default(self):
        for keyword in ("none", "lock-existing", "follow-upstream"):
            self.assertEqual(self._version(keyword), "3.12", keyword)

    def test_lock_existing_reads_the_python_version_file(self):
        from tools.ci_render import pin_from_version_file

        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            cfg = config(tier="full-cd")
            cfg["environment"]["pinned_runtime"] = "lock-existing"
            self.assertEqual(pin_from_version_file(cfg, project)["environment"]["pinned_runtime"], "lock-existing")
            (project / ".python-version").write_text("3.11.9\n", encoding="utf-8")
            self.assertEqual(pin_from_version_file(cfg, project)["environment"]["pinned_runtime"], "3.11.9")
            cfg["environment"]["pinned_runtime"] = "none"  # only lock-existing reads the file
            self.assertEqual(pin_from_version_file(cfg, project)["environment"]["pinned_runtime"], "none")

    def test_validation_wants_a_keyword_or_a_quoted_version(self):
        cfg = load_preset("personal-app")
        for good in ("none", "lock-existing", "follow-upstream", "3.13", "3.12.4"):
            cfg["environment"]["pinned_runtime"] = good
            self.assertEqual([e for e in validate_config(cfg) if "pinned_runtime" in e], [], good)
        for bad in (3.1, "python3", "latest", ""):  # 3.1 is what an unquoted 3.10 parses to
            cfg["environment"]["pinned_runtime"] = bad
            self.assertTrue(any("environment.pinned_runtime" in e for e in validate_config(cfg)), bad)


class TestSpecCheckInCi(unittest.TestCase):
    """testing.spec_check_in_ci: the Fast Gate checks specs/<branch name>."""

    def _step(self, on: bool, yunstack: str = ".") -> dict | None:
        cfg = config()
        cfg["testing"]["spec_check_in_ci"] = on
        fast = parse_yaml_text(render(cfg, yunstack=yunstack)[FAST])
        return next((s for s in job_steps(fast, "fast-gate") if "check_spec.py" in s.get("run", "")), None)

    def test_off_has_no_step(self):
        self.assertIsNone(self._step(False))

    def test_on_checks_the_spec_named_after_the_branch(self):
        step = self._step(True)
        self.assertEqual(step["env"]["BRANCH"], "${{ github.head_ref || github.ref_name }}")
        self.assertIn('SPEC="${BRANCH##*/}"', step["run"])  # feat/004-x checks specs/004-x
        self.assertIn('python ./tools/check_spec.py "specs/$SPEC" --stage post', step["run"])

    def test_runs_after_the_checks(self):
        cfg = config()
        fast = workflows(cfg)[FAST]
        commands = runs(fast, "fast-gate")
        spec = next(i for i, r in enumerate(commands) if "check_spec.py" in r)
        self.assertGreater(spec, commands.index(CHECKS[-1]))

    def _git(self, root: Path, *args: str) -> None:
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

    @unittest.skipUnless(BASH, "needs bash to run the step script")
    def test_script_skips_without_a_spec_and_checks_one_that_exists(self):
        step = self._step(True, yunstack=REPO_ROOT.as_posix())
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(tmp)
            # CI shape: a detached checkout, main only as origin/main
            self._git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
            self._git(root, "checkout", "-q", "--detach")
            self._git(root, "branch", "-D", "main")

            def run(branch: str) -> subprocess.CompletedProcess:
                env = {**os.environ, **step["env"], "BRANCH": branch}
                return subprocess.run([BASH, "-e", "-c", step["run"]], cwd=root, env=env,
                                      capture_output=True, text=True, encoding="utf-8")

            skipped = run("001-missing")  # allow_small_fix_without_spec is on in personal-app
            self.assertEqual(skipped.returncode, 0, skipped.stdout + skipped.stderr)
            self.assertIn("specs/001-missing", skipped.stdout)

            (root / "specs" / "001-demo").mkdir(parents=True)
            checked = run("001-demo")  # an empty spec folder fails the check
            self.assertNotEqual(checked.returncode, 0, checked.stdout + checked.stderr)
            self.assertIn("spec.md", checked.stdout)
            main = subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", "refs/heads/main"], capture_output=True)
            self.assertEqual(main.returncode, 0, "main was not made from origin/main")


class TestSmallFixWithoutSpec(unittest.TestCase):
    """a branch without a spec folder passes only with
 cicd.quality_gate.allow_small_fix_without_spec on, and says 「小修，不需規格」."""

    def run_step(self, allow: bool, branch: str, folders=()):
        cfg = config(quality_gate={"allow_small_fix_without_spec": allow})
        cfg["testing"]["spec_check_in_ci"] = True
        fast = parse_yaml_text(render(cfg, yunstack=REPO_ROOT.as_posix())[FAST])
        step = next(s for s in job_steps(fast, "fast-gate") if "check_spec.py" in s.get("run", ""))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in folders:
                (root / "specs" / name).mkdir(parents=True)
            env = {**os.environ, **step["env"], "BRANCH": branch}
            return subprocess.run([BASH, "-e", "-c", step["run"]], cwd=root, env=env,
                                  capture_output=True, text=True, encoding="utf-8")

    @unittest.skipUnless(BASH, "needs bash to run the step script")
    def test_on_passes_and_says_small_fix(self):
        result = self.run_step(True, "fix-typo")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("小修，不需規格", result.stdout)

    @unittest.skipUnless(BASH, "needs bash to run the step script")
    def test_off_fails_and_names_the_setting(self):
        result = self.run_step(False, "fix-typo")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("allow_small_fix_without_spec", result.stdout)

    @unittest.skipUnless(BASH, "needs bash to run the step script")
    def test_the_main_branch_itself_is_not_a_spec_branch(self):
        result = self.run_step(False, "main")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(BASH, "needs bash to run the step script")
    def test_branch_prefix_is_not_part_of_the_folder_name(self):
        """feat/004-retro-fixes checks specs/004-retro-fixes."""
        result = self.run_step(False, "feat/001-demo", folders=["001-demo"])
        self.assertIn("檢查 specs/001-demo", result.stdout)
        self.assertNotIn("allow_small_fix_without_spec", result.stdout)


class TestYunstackPath(unittest.TestCase):
    def test_relative_when_inside_the_project(self):
        self.assertEqual(yunstack_path(REPO_ROOT), ".")
        self.assertEqual(yunstack_path(REPO_ROOT.parent), REPO_ROOT.name)

    def test_placeholder_when_ci_cannot_reach_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(yunstack_path(Path(tmp)), "<yunstack>")


class TestCli(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / ".yunstack").mkdir()
        self.out = self.root / ".github" / "workflows"

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, workflow_yaml: str) -> subprocess.CompletedProcess:
        (self.root / ".yunstack" / "workflow.yaml").write_text(workflow_yaml, encoding="utf-8")
        return subprocess.run(
            [sys.executable, str(REPO_ROOT / "tools" / "ci_render.py"), str(self.root)],
            capture_output=True, text=True, encoding="utf-8",
        )

    def test_writes_the_gate_and_warns_about_the_placeholder(self):
        result = self._run("preset: personal-app\nverification:\n  checks:\n    - python -m unittest\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        text = (self.out / FAST).read_text(encoding="utf-8")
        self.assertIn("tools/ci_render.py", text.splitlines()[0])
        self.assertIn("python <yunstack>/tools/check_spec.py", text)
        self.assertIn("<yunstack>", result.stdout)

    def test_tier_off_writes_nothing(self):
        result = self._run("preset: prototype\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self.out.exists())
        self.assertIn("off", result.stdout)

    def test_warns_about_a_stage_the_config_dropped_and_keeps_the_file(self):
        self.out.mkdir(parents=True)
        (self.out / DEEP).write_text("old", encoding="utf-8")
        result = self._run("preset: personal-app\nverification:\n  checks:\n    - python -m unittest\n")
        self.assertIn(DEEP, result.stdout)
        self.assertTrue((self.out / DEEP).exists())

    def test_invalid_config_fails(self):
        result = self._run("preset: personal-app\ncicd:\n  tier: sometimes\n")
        self.assertEqual(result.returncode, 1)
        self.assertIn("[FAIL]", result.stdout)
        self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main()
