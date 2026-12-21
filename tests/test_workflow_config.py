import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from tests.cli_bad_inputs import assert_bad_inputs, bad_cases, run_tool
from tools.check_spec import LITE_CATEGORIES
from tools.workflow_config import (
    check_complete,
    detect_sandbox_drivers,
    list_presets,
    load_preset,
    load_valid_config,
    load_workflow_config,
    parse_yaml_text,
    roles_diagram,
    safety_blocked_remotes,
    safety_rules,
    validate_config,
    validate_roles,
)


class TestWorkflowConfig(unittest.TestCase):
    def test_parse_yaml_nested_mappings_lists_and_scalars(self):
        text = """
# comment line
preset: personal-app
runtime:
  platform: herdr
  auto_handoff: true
  handoff_context_tokens: 200000
engines:
  workers:
    - claude
    - antigravity
decisions:
  domain_rules:
    - "UI 改動 → ask"
"""
        parsed = parse_yaml_text(text)
        self.assertEqual(parsed["preset"], "personal-app")
        self.assertEqual(parsed["runtime"]["platform"], "herdr")
        self.assertIs(parsed["runtime"]["auto_handoff"], True)
        self.assertEqual(parsed["runtime"]["handoff_context_tokens"], 200000)
        self.assertEqual(parsed["engines"]["workers"], ["claude", "antigravity"])
        self.assertEqual(parsed["decisions"]["domain_rules"], ["UI 改動 → ask"])

    def test_list_presets_separates_stable_and_beta(self):
        catalog = list_presets()
        self.assertEqual(sorted(catalog["stable"]), ["personal-app", "prototype", "research"])
        self.assertEqual(
            sorted(catalog["beta"]), ["legacy-takeover", "oss-contrib", "team-prod"]
        )

    def test_load_all_six_presets_valid_with_cicd_and_workspace(self):
        expected = {
            "prototype": "stable",
            "personal-app": "stable",
            "research": "stable",
            "oss-contrib": "beta",
            "legacy-takeover": "beta",
            "team-prod": "beta",
        }
        for name, maturity in expected.items():
            cfg = load_preset(name)
            errors = validate_config(cfg)
            self.assertEqual(errors, [], f"preset {name} failed validation: {errors}")
            self.assertEqual(cfg["maturity"], maturity)
            self.assertIn("cicd", cfg)
            self.assertIn("workspace", cfg)
            self.assertIn("git", cfg)

    def test_presets_set_platform_and_module_switches(self):
        # Copied from the slice-1 rule: tdd keeps the old TDD switch, git-pr is off only for
        # local-only, ci-gate is off only for cicd.tier off; the other six are always on.
        always_on = {
            "decision-rules": True, "proof": True, "test-integrity": True,
            "advisor": True, "experiment-rules": True, "rule-maintenance": True,
        }
        expected = {
            "personal-app": ("herdr", {"tdd": True, "git-pr": True, "ci-gate": True}),
            "prototype": ("herdr", {"tdd": False, "git-pr": True, "ci-gate": False}),
            "research": ("herdr", {"tdd": True, "git-pr": True, "ci-gate": True}),
            "legacy-takeover": ("herdr", {"tdd": True, "git-pr": False, "ci-gate": True}),
            "oss-contrib": ("herdr", {"tdd": True, "git-pr": True, "ci-gate": True}),
            "team-prod": ("herdr", {"tdd": True, "git-pr": True, "ci-gate": True}),
        }
        for name, (platform, switches) in expected.items():
            cfg = load_preset(name)
            self.assertEqual(cfg["runtime"]["platform"], platform, name)
            self.assertEqual(set(cfg["runtime"]), {"platform", "auto_handoff", "auto_trust_worktree", "autocompact_tokens"}, name)
            self.assertEqual(cfg["runtime"]["autocompact_tokens"], 400000, name)
            self.assertEqual(cfg["modules"], {**always_on, **switches}, name)
            self.assertEqual(set(cfg["testing"]), {"quickstart_required", "sandbox_level", "spec_check_in_ci"}, name)

    def test_autocompact_tokens_must_be_at_least_100k(self):
        # claude --help: "--autocompact <auto|tokens> Auto-compact window size (auto, or at least 100k tokens)"
        for bad in (99999, "400k", True):
            cfg = load_preset("personal-app")
            cfg["runtime"]["autocompact_tokens"] = bad
            self.assertTrue(any("autocompact_tokens" in e for e in validate_config(cfg)), bad)

    def test_old_handoff_threshold_says_what_replaced_it(self):
        cfg = load_preset("personal-app")
        cfg["runtime"]["handoff_context_tokens"] = 200000
        self.assertTrue(any("handoff_context_tokens" in e and "autocompact_tokens" in e for e in validate_config(cfg)))

    def test_presets_default_acceptance_to_code(self):
        for name in ("personal-app", "prototype", "research", "legacy-takeover", "oss-contrib", "team-prod"):
            self.assertEqual(load_preset(name)["review"]["acceptance"], "code", name)

    def test_acceptance_accepts_three_values_and_rejects_others(self):
        cfg = load_preset("personal-app")
        for value in ("code", "result", "both"):
            cfg["review"]["acceptance"] = value
            self.assertEqual(validate_config(cfg), [], value)
        for value in ("blackbox", None, ""):
            cfg["review"]["acceptance"] = value
            self.assertIn("review.acceptance", "\n".join(validate_config(cfg)), value)

    def test_presets_have_no_spec_section(self):
        for name in ("personal-app", "prototype", "research", "legacy-takeover", "oss-contrib", "team-prod"):
            self.assertNotIn("spec", load_preset(name), name)

    def test_validate_rejects_removed_spec_section(self):
        cfg = load_preset("personal-app")
        for value in ({"engine": "lite"}, {"engine": "speckit"}, "lite"):
            cfg["spec"] = value
            self.assertIn("spec 段已拿掉", "\n".join(validate_config(cfg)), value)

    def test_project_override_merges_nested_cicd_with_preset(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / ".yunstack"
            cfg_dir.mkdir()
            (cfg_dir / "workflow.yaml").write_text(
                (
                    "preset: personal-app\n"
                    "review:\n"
                    "  acceptance: both\n"
                    "cicd:\n"
                    "  tier: deep\n"
                    "  quality_gate:\n"
                    "    provider: codacy\n"
                    "retro:\n"
                    "  max_human_items: 4\n"
                ),
                encoding="utf-8",
            )
            cfg = load_workflow_config(root)
            self.assertEqual(cfg["preset"], "personal-app")
            self.assertEqual(cfg["review"]["acceptance"], "both")
            self.assertEqual(cfg["cicd"]["tier"], "deep")
            self.assertEqual(cfg["cicd"]["quality_gate"]["provider"], "codacy")
            self.assertIs(cfg["cicd"]["quality_gate"]["fail_on_missing_token"], True)
            self.assertEqual(cfg["retro"]["max_human_items"], 4)

    def test_explicit_config_path_must_exist(self):
        # A named file that is missing must not silently fall back to preset defaults.
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FileNotFoundError):
                load_workflow_config(config_path=Path(tmp) / "no_such_file.yaml")

    def test_old_runtime_and_testing_keys_are_rejected(self):
        # Old keys would otherwise be silently ignored while the preset value wins.
        cfg = load_preset("prototype")
        cfg["runtime"]["mode"] = "herdr"
        cfg["testing"]["tdd_red_required"] = False
        errors = "\n".join(validate_config(cfg))
        self.assertIn("runtime.mode", errors)
        self.assertIn("testing.tdd_red_required", errors)

    def test_validate_catches_invalid_cicd_workspace_git_and_budget(self):
        cfg = load_preset("prototype")
        cfg["runtime"]["platform"] = "single"  # the old value is gone
        cfg["cicd"]["tier"] = "mega-ci"
        cfg["cicd"]["quality_gate"]["provider"] = "unknown-tool"
        cfg["cicd"]["coverage_min_pct"] = 150
        cfg["workspace"]["decisions_doc"] = ""
        cfg["git"]["remote_mode"] = "ftp"
        cfg["retro"]["max_human_items"] = 0
        errors = validate_config(cfg)
        for field in (
            "runtime.platform",
            "cicd.tier",
            "quality_gate.provider",
            "coverage_min_pct",
            "workspace.decisions_doc",
            "remote_mode",
            "max_human_items",
        ):
            self.assertTrue(any(field in e for e in errors), f"missing {field} in {errors}")


VALID_VERIFICATION = {
    "stop_hook": True,
    "stop_hook_frequency": "related",
    "checks": ["python -m unittest discover -s tests"],
    "check_timeout_seconds": 300,
    "max_failures": 3,
    "review_rules_ref": "main",
}


class TestSandboxDriver(unittest.TestCase):
    """ detection stays (setup asks which template to install); took the testing.sandbox_driver
 setting out: no program read it. a project file still holding it is told so, not silently passed."""

    def test_removed_setting_is_reported_as_removed(self):
        cfg = load_preset("personal-app")
        self.assertEqual(validate_config(cfg), [])
        cfg["testing"]["sandbox_driver"] = "none"
        errors = "\n".join(validate_config(cfg))
        self.assertIn("testing.sandbox_driver 已拿掉", errors)
        self.assertNotIn("不認得", errors)  # one clear message, not a second one about an unknown key

    def test_project_file_with_the_removed_setting_fails_to_load_with_the_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".yunstack").mkdir()
            (Path(tmp) / ".yunstack" / "workflow.yaml").write_text(
                "preset: personal-app\ntesting:\n  sandbox_driver: unity\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "testing.sandbox_driver 已拿掉"):
                load_valid_config(project_root=tmp)

    def _project(self, *files):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for rel in files:
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text("x", encoding="utf-8")
        return root

    def test_detects_unity_from_project_version(self):
        root = self._project("ProjectSettings/ProjectVersion.txt", "Assets/Scenes/Main.unity")
        self.assertEqual(detect_sandbox_drivers(root), {"unity": ["ProjectSettings/ProjectVersion.txt"]})

    def test_detects_web_from_package_json_or_playwright_config_or_html(self):
        for files in (["package.json"], ["playwright.config.ts"], ["index.html"]):
            self.assertEqual(list(detect_sandbox_drivers(self._project(*files))), ["playwright"], files)

    def test_both_kinds_are_reported_so_the_user_picks(self):
        root = self._project("ProjectSettings/ProjectVersion.txt", "package.json")
        self.assertEqual(set(detect_sandbox_drivers(root)), {"playwright", "unity"})

    def test_plain_python_project_matches_nothing(self):
        self.assertEqual(detect_sandbox_drivers(self._project("main.py", "tests/test_main.py")), {})


class TestVerificationSection(unittest.TestCase):
    def _errors(self, **changes):
        cfg = load_preset("personal-app")
        cfg["verification"] = {**VALID_VERIFICATION, **changes}
        return [e for e in validate_config(cfg) if e.startswith("verification")]

    def test_valid_section_passes(self):
        self.assertEqual(self._errors(), [])

    def test_empty_checks_is_allowed(self):
        self.assertEqual(self._errors(checks=[]), [])

    def test_no_tests_reason_is_an_optional_non_empty_string(self):
        self.assertEqual(self._errors(no_tests_reason="純文件專案"), [])
        self.assertTrue(any("verification.no_tests_reason" in e for e in self._errors(no_tests_reason="")))
        self.assertTrue(any("verification.no_tests_reason" in e for e in self._errors(no_tests_reason=3)))

    def test_invalid_values_are_reported_per_field(self):
        errors = self._errors(
            stop_hook="yes", checks=["ok", ""], max_failures=0,
            checklist="", review_rules_ref=None,
        )
        for field in ("stop_hook", "checks", "max_failures", "checklist", "review_rules_ref"):
            self.assertTrue(any(f"verification.{field}" in e for e in errors), f"missing {field} in {errors}")

    def test_every_preset_uses_strongest_verification_with_empty_checks(self):
        catalog = list_presets()
        expected = {k: v for k, v in VALID_VERIFICATION.items() if k != "review_rules_ref"}  # unwritten = git.main_branch
        for name in catalog["stable"] + catalog["beta"]:
            self.assertEqual(load_preset(name).get("verification"), {**expected, "checks": []}, name)

    def test_project_fills_checks_and_keeps_preset_strength(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".yunstack").mkdir()
            (root / ".yunstack" / "workflow.yaml").write_text(
                "preset: prototype\nverification:\n  checks:\n    - python -m unittest discover -s tests\n",
                encoding="utf-8",
            )
            self.assertEqual(load_workflow_config(root)["verification"], VALID_VERIFICATION)

    def test_perf_budget_is_reported_as_removed(self):
        """ + (2026-12-12): the old setting is named as removed."""
        checks = ["python -m unittest discover -s tests"]
        errors = self._errors(checks=checks, perf_budget=[{"check": checks[0], "seconds": 90}])
        self.assertTrue(any("verification.perf_budget 已拿掉" in e for e in errors), errors)

    def test_yunstack_itself_sets_no_perf_budget(self):
        # changed by the user 2026-12-12: the perf budget gate is removed.
        cfg = load_workflow_config(Path(__file__).resolve().parent.parent)
        self.assertNotIn("perf_budget", cfg["verification"])
        self.assertEqual(validate_config(cfg), [])

    def test_section_must_be_a_mapping(self):
        cfg = load_preset("personal-app")
        cfg["verification"] = ["stop_hook"]
        self.assertTrue(any(e.startswith("verification") for e in validate_config(cfg)))

    def test_stop_hook_frequency_defaults_to_related_and_validates_values_and_types(self):
        for name in list_presets()["stable"] + list_presets()["beta"]:
            self.assertEqual(load_preset(name)["verification"]["stop_hook_frequency"], "related", name)
        for valid in ("full", "related", "delivery"):
            self.assertEqual(self._errors(stop_hook_frequency=valid), [], valid)
        for bad in ("always", "off", "", True, False, 1, None, ["related"], {"mode": "full"}):
            errors = self._errors(stop_hook_frequency=bad)
            self.assertTrue(any("verification.stop_hook_frequency" in e for e in errors), f"should reject {bad!r}: {errors}")


class TestModulesSection(unittest.TestCase):
    def test_rejects_missing_unknown_and_non_bool_switches(self):
        cfg = load_preset("personal-app")
        del cfg["modules"]["tdd"]
        cfg["modules"]["bogus"] = True
        cfg["modules"]["proof"] = "yes"
        errors = validate_config(cfg)
        for field in ("modules.tdd", "modules.bogus", "modules.proof"):
            self.assertTrue(any(field in e for e in errors), f"missing {field} in {errors}")

    def test_section_must_be_a_mapping(self):
        cfg = load_preset("personal-app")
        cfg["modules"] = ["tdd"]
        self.assertTrue(any(e.startswith("modules") for e in validate_config(cfg)))


VALID_ROLES = {
    "coordinator": {"engine": "claude", "model": "opus", "effort": "high"},
    "spec_writer": {"engine": "claude", "model": "opus", "effort": "high"},
    "implementer": {"engine": "claude", "model": "opus", "effort": "medium"},
    "reviewer_standards": {"engine": "antigravity", "model": "gemini-pro", "effort": "medium"},
    "reviewer_spec": {"engine": "claude", "model": "sonnet", "effort": "high"},
    "advisor": {"engine": "claude", "model": "opus", "effort": "max"},
    "experimenter": {"engine": "claude", "model": "sonnet", "effort": "low"},
    "notifier_summary": {"engine": "claude", "model": "haiku", "effort": "low"},
    "retro_scanner": {"engine": "claude", "model": "sonnet", "effort": "xhigh"},
    "blackbox_tester": {"engine": "claude", "model": "sonnet", "effort": "high"},
    "reviewer_bugs": {"engine": "claude", "model": "opus", "effort": "high"},
    "reviewer_security": {"engine": "claude", "model": "opus", "effort": "high"},
    "reviewer_verifier": {"engine": "claude", "model": "sonnet", "effort": "medium"},
}


def roles_yaml(roles):
    """roles.yaml text; a role given as a list is written as a list of settings."""
    lines = ["roles:"]
    for name, role in roles.items():
        lines.append(f"  {name}:")
        for item in role if isinstance(role, list) else [role]:
            prefix = "    - " if isinstance(role, list) else "    "
            for key, value in item.items():
                lines.append(f"{prefix}{key}: {value}")
                if isinstance(role, list):
                    prefix = "      "
    return "\n".join(lines) + "\n"


class TestMalformedShapesDoNotCrash(unittest.TestCase):
    """A wrong shape in a config file must come back as a validation error, not a crash (/006 review, pre-existing)."""

    def test_scalar_section_is_reported_not_crashing(self):
        for section in ("review", "git", "runtime", "workspace", "retro", "cicd"):
            cfg = load_preset("personal-app")
            cfg[section] = "bad"
            errors = validate_config(cfg)
            self.assertTrue(any(e.startswith(f"{section} ") for e in errors), (section, errors))

    def test_role_engine_or_effort_as_list_is_reported_not_crashing(self):
        roles = {name: dict(role) for name, role in VALID_ROLES.items()}
        roles["implementer"]["engine"] = ["antigravity"]
        roles["advisor"]["effort"] = {"level": "high"}
        errors = validate_roles({"roles": roles})
        self.assertTrue(any("roles.implementer.engine" in e for e in errors), errors)
        self.assertTrue(any("roles.advisor.effort" in e for e in errors), errors)


class TestRoles(unittest.TestCase):
    def test_valid_roles_pass(self):
        self.assertEqual(validate_roles({"roles": VALID_ROLES}), [])
        self.assertEqual(validate_roles(parse_yaml_text(roles_yaml(VALID_ROLES))), [])

    def test_rejects_missing_unknown_and_bad_values(self):
        roles = {name: dict(role) for name, role in VALID_ROLES.items()}
        del roles["retro_scanner"]
        roles["designer"] = {"engine": "claude", "model": "opus", "effort": "high"}
        roles["implementer"]["engine"] = "codex"
        roles["reviewer_spec"]["model"] = ""
        roles["advisor"]["effort"] = "ultra"
        roles["coordinator"] = "opus"
        errors = validate_roles({"roles": roles})
        for field in (
            "roles.retro_scanner", "roles.designer", "roles.implementer.engine",
            "roles.reviewer_spec.model", "roles.advisor.effort", "roles.coordinator",
        ):
            self.assertTrue(any(field in e for e in errors), f"missing {field} in {errors}")

    def test_diagram_shows_every_role_with_its_engine_and_model(self):
        roles = {name: dict(role) for name, role in VALID_ROLES.items()}
        roles["advisor"] = {"engine": "antigravity", "model": "gemini-4-carbon-high", "effort": "high"}
        text = roles_diagram({"roles": roles})
        self.assertIn("blackbox_tester", text)
        for name in roles:
            self.assertIn(f"（{name}）", text)
        self.assertIn("antigravity / gemini-4-carbon-high / high", text)
        self.assertTrue(text.splitlines()[0].startswith("主 session（coordinator）"))

    def test_spec_writer_sits_between_main_session_and_implementer(self):
        # write-spec runs in its own session, so the diagram reads 主 session → spec_writer → implementer
        lines = roles_diagram({"roles": VALID_ROLES}).splitlines()
        names = [line.split("（")[1].split("）")[0] for line in lines]
        self.assertEqual(names[:3], ["coordinator", "spec_writer", "implementer"])
        self.assertIn("write-spec", lines[1])
        roles = {name: role for name, role in VALID_ROLES.items() if name != "spec_writer"}
        self.assertTrue(any("roles.spec_writer" in e for e in validate_roles({"roles": roles})))

    def test_roles_section_is_required(self):
        self.assertNotEqual(validate_roles({}), [])
        self.assertNotEqual(validate_roles({"roles": ["coordinator"]}), [])


class TestEnginesSection(unittest.TestCase):
    def test_engine_names_come_from_engines_folder(self):
        folder = {p.stem for p in (Path(__file__).resolve().parent.parent / "engines").glob("*.yaml")}
        self.assertEqual(folder, {"claude", "antigravity"})
        self.assertEqual(validate_roles({"roles": VALID_ROLES}), [])

    def test_unknown_engines_are_rejected(self):
        cfg = load_preset("personal-app")
        cfg["engines"] = {"primary": "codex", "workers": ["claude", "gpt"]}
        errors = validate_config(cfg)
        self.assertTrue(any("engines.primary" in e and "codex" in e for e in errors), errors)
        self.assertTrue(any("engines.workers" in e and "gpt" in e for e in errors), errors)


class TestCheckComplete(unittest.TestCase):
    def _project(self, tmp, workflow, files=("constitution", "agents", "roles")):
        root = Path(tmp)
        (root / ".yunstack").mkdir()
        (root / ".yunstack" / "workflow.yaml").write_text(workflow, encoding="utf-8")
        if "constitution" in files:
            (root / ".yunstack" / "constitution.md").write_text("# 憲法\n", encoding="utf-8")
        if "agents" in files:
            (root / "AGENTS.md").write_text("# demo\n", encoding="utf-8")
        if "roles" in files:
            (root / ".yunstack" / "roles.yaml").write_text(roles_yaml(VALID_ROLES), encoding="utf-8")
        return root

    def test_complete_project_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._project(tmp, "preset: personal-app\nverification:\n  checks:\n    - python -m unittest\n")
            self.assertEqual(check_complete(root), [])

    def test_no_tests_reason_counts_as_filled(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._project(tmp, "preset: personal-app\nverification:\n  no_tests_reason: 純文件專案\n")
            self.assertEqual(check_complete(root), [])

    def test_lists_every_missing_piece(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._project(tmp, "preset: personal-app\n", files=())
            problems = check_complete(root)
            for piece in ("verification.checks", "constitution.md", "AGENTS.md", "roles.yaml"):
                self.assertTrue(any(piece in p for p in problems), f"missing {piece} in {problems}")

    def test_invalid_roles_file_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._project(tmp, "preset: personal-app\nverification:\n  checks:\n    - python -m unittest\n")
            broken = {**VALID_ROLES, "advisor": {"engine": "claude", "model": "opus", "effort": "ultra"}}
            (root / ".yunstack" / "roles.yaml").write_text(roles_yaml(broken), encoding="utf-8")
            self.assertTrue(any("roles.advisor.effort" in p for p in check_complete(root)))

    def test_mira_is_an_allowed_platform_with_every_engine(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".yunstack").mkdir()
            (root / ".yunstack" / "workflow.yaml").write_text(
                "preset: personal-app\nruntime:\n  platform: mira\n", encoding="utf-8")
            self.assertEqual(load_workflow_config(project_root=root)["runtime"]["platform"], "mira")
            self.assertEqual(validate_config(load_workflow_config(project_root=root)), [])
        self.assertIn("mira.md", (Path(__file__).resolve().parent.parent / "platforms" / "README.md").read_text(encoding="utf-8"))

    def test_subagent_platform_rejects_roles_it_cannot_spawn(self):
        """subagent can only spawn claude (platforms/subagent.md); catch it at setup, not at ship."""
        with tempfile.TemporaryDirectory() as tmp:
            root = self._project(
                tmp, "preset: personal-app\nruntime:\n  platform: subagent\nverification:\n  checks:\n    - python -m unittest\n"
            )
            problems = check_complete(root)
            self.assertEqual(len(problems), 1, problems)
            self.assertIn("roles.reviewer_standards.engine", problems[0])
            self.assertIn("subagent", problems[0])
            all_claude = {name: {**role, "engine": "claude"} for name, role in VALID_ROLES.items()}
            (root / ".yunstack" / "roles.yaml").write_text(roles_yaml(all_claude), encoding="utf-8")
            self.assertEqual(check_complete(root), [])


TYPO_WORKFLOW = "preset: personal-app\nreview:\n  acceptance: cod\n"


def write_typo_workflow(root: Path, text: str = TYPO_WORKFLOW) -> None:
    """A workflow.yaml with a typo that must fail, not fall back to the default (REVIEW Standards 6)."""
    (root / ".yunstack").mkdir(exist_ok=True)
    (root / ".yunstack" / "workflow.yaml").write_text(text, encoding="utf-8")


class TestLoadValidConfig(unittest.TestCase):
    def test_typo_raises_instead_of_falling_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_typo_workflow(Path(tmp))
            with self.assertRaisesRegex(ValueError, "review.acceptance"):
                load_valid_config(project_root=tmp)

    def test_valid_config_is_returned(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(load_valid_config(project_root=tmp)["preset"], "personal-app")


class TestEmptyPresetOverride(unittest.TestCase):
    """An empty preset was given and is wrong, so it fails like an unknown one; None still reads the project."""

    def test_empty_preset_fails_like_an_unknown_preset(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".yunstack").mkdir()
            (Path(tmp) / ".yunstack" / "workflow.yaml").write_text("preset: prototype\n", encoding="utf-8")
            for loader in (load_workflow_config, load_valid_config):
                with self.subTest(loader=loader.__name__), self.assertRaisesRegex(FileNotFoundError, "Unknown preset"):
                    loader(project_root=tmp, preset_override="")

    def test_no_preset_override_reads_the_project_preset(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".yunstack").mkdir()
            (Path(tmp) / ".yunstack" / "workflow.yaml").write_text("preset: prototype\n", encoding="utf-8")
            self.assertEqual(load_valid_config(project_root=tmp, preset_override=None)["preset"], "prototype")


class TestWrittenPresetInProjectFile(unittest.TestCase):
    """審查第 1 輪：the project file's preset follows the --preset rule; only a missing key or null means personal-app."""

    def write(self, tmp, text):
        (Path(tmp) / ".yunstack").mkdir(exist_ok=True)
        (Path(tmp) / ".yunstack" / "workflow.yaml").write_text(text, encoding="utf-8")

    def test_empty_or_falsy_preset_fails_like_an_unknown_one(self):
        from tools.workflow_config import merge_config
        for value in ("", "  ", 0, False):
            with self.subTest(value=value), self.assertRaisesRegex(FileNotFoundError, "Unknown preset"):
                merge_config({"preset": value})
        for text in ('preset: ""\n', "preset: ''\n", "preset: 0\n"):
            with self.subTest(text=text), tempfile.TemporaryDirectory() as tmp:
                self.write(tmp, text)
                for loader in (load_workflow_config, load_valid_config):
                    with self.subTest(loader=loader.__name__), self.assertRaisesRegex(FileNotFoundError, "Unknown preset"):
                        loader(project_root=tmp)

    def test_missing_key_or_null_falls_back_to_personal_app(self):
        from tools.workflow_config import merge_config
        self.assertEqual(merge_config({})["preset"], "personal-app")
        self.assertEqual(merge_config({"preset": None})["preset"], "personal-app")
        for text in ("review:\n  depth: by-risk\n", "preset:\n", "preset: null\n", "preset: ~\n"):
            with self.subTest(text=text), tempfile.TemporaryDirectory() as tmp:
                self.write(tmp, text)
                self.assertEqual(load_valid_config(project_root=tmp)["preset"], "personal-app")

    def test_validate_cli_fails_on_an_empty_preset(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.write(tmp, 'preset: ""\n')
            result = run_tool("workflow_config.py", "--validate", cwd=Path(tmp))
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertNotIn("[OK]", result.stdout)
            self.assertNotIn("Traceback", result.stderr)

    def test_written_preset_is_the_one_reader(self):
        from tools.workflow_config import written_preset
        self.assertEqual(written_preset({}), "personal-app")
        self.assertEqual(written_preset({"preset": None}), "personal-app")
        self.assertEqual(written_preset({"preset": ""}), "")
        self.assertEqual(written_preset({"preset": 0}), "0")
        self.assertEqual(written_preset({"preset": "beta/team-prod"}), "beta/team-prod")


class TestDecisionsSectionRemoved(unittest.TestCase):
    """the decisions section is gone; its content lives in modules/decision-rules.md."""

    def test_presets_have_no_decisions_section(self):
        catalog = list_presets()
        for name in catalog["stable"] + catalog["beta"]:
            self.assertNotIn("decisions", load_preset(name), name)

    def test_decisions_section_is_rejected_with_where_it_went(self):
        cfg = load_preset("personal-app")
        cfg["decisions"] = {"default_action": "auto"}
        errors = [e for e in validate_config(cfg) if e.startswith("decisions")]
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("modules/decision-rules.md", errors[0])
        self.assertIn("--customize decision-rules", errors[0])

    def test_default_decision_table_uses_only_six_decision_categories(self):
        """Category names are fixed (check_spec, report sort by them); 回報主 session is row 3."""
        from tools.check_spec import table_rows
        text = (Path(__file__).resolve().parent.parent / "modules" / "decision-rules.md").read_text(encoding="utf-8")
        rows = [r for r in table_rows(text) if r and r[0].isdigit()]
        self.assertTrue(rows)
        for row in rows:
            self.assertIn(row[-1], (*LITE_CATEGORIES, "回報主 session"), row)


class TestModuleOverride(unittest.TestCase):
    """.yunstack/modules/<name>.md replaces modules/<name>.md as a whole."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / ".yunstack").mkdir()
        (self.root / ".yunstack" / "workflow.yaml").write_text("preset: personal-app\nmodules:\n  tdd: false\n", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def own(self, name, text="# 專案版\n"):
        folder = self.root / ".yunstack" / "modules"
        folder.mkdir(exist_ok=True)
        (folder / f"{name}.md").write_text(text, encoding="utf-8")
        return folder / f"{name}.md"

    def test_without_project_copies_the_defaults_are_listed(self):
        from tools.workflow_config import enabled_modules
        paths = enabled_modules(load_workflow_config(self.root), self.root)
        self.assertEqual(paths[0], "modules/decision-rules.md")
        self.assertNotIn("modules/tdd.md", paths)

    def test_project_copy_replaces_the_default(self):
        from tools.workflow_config import enabled_modules
        own = self.own("decision-rules")
        paths = enabled_modules(load_workflow_config(self.root), self.root)
        self.assertEqual(paths[0], own.resolve().as_posix())
        self.assertNotIn("modules/decision-rules.md", paths)

    def test_switched_off_module_is_not_listed_even_with_a_project_copy(self):
        from tools.workflow_config import enabled_modules
        own = self.own("tdd")
        paths = enabled_modules(load_workflow_config(self.root), self.root)
        self.assertNotIn(own.resolve().as_posix(), paths)
        self.assertNotIn("modules/tdd.md", paths)

    def test_customize_copies_the_default_with_a_header(self):
        from tools.workflow_config import MODULES_DIR, customize_module, module_sha
        import hashlib
        target = customize_module(self.root, "decision-rules")
        default = (MODULES_DIR / "decision-rules.md").read_text(encoding="utf-8")
        sha = hashlib.sha256(default.replace("\r\n", "\n").encode("utf-8")).hexdigest()[:12]
        self.assertEqual(module_sha("decision-rules"), sha)
        lines = target.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[0], f"<!-- yunstack-module: decision-rules sha256={sha} -->")
        self.assertEqual("\n".join(lines[1:]), default.rstrip("\n").replace("\r\n", "\n"))
        self.assertEqual(target, self.root / ".yunstack" / "modules" / "decision-rules.md")

    def test_customize_refuses_unknown_names_and_existing_copies(self):
        from tools.workflow_config import customize_module
        with self.assertRaisesRegex(ValueError, "bogus"):
            customize_module(self.root, "bogus")
        own = self.own("proof", "# 我改過的\n")
        with self.assertRaisesRegex(ValueError, "已存在"):
            customize_module(self.root, "proof")
        self.assertEqual(own.read_text(encoding="utf-8"), "# 我改過的\n")

    def run_cli(self, *args):
        import subprocess, sys
        return subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parent.parent / "tools" / "workflow_config.py"), *args],
            cwd=self.root, capture_output=True, text=True, encoding="utf-8",
        )

    def test_cli_modules_marks_the_project_copy(self):
        own = self.own("proof")
        result = self.run_cli("--modules")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(lines[0], "modules/decision-rules.md")
        self.assertTrue(lines[1].startswith(own.resolve().as_posix()), lines[1])
        self.assertIn("專案版", lines[1])
        self.assertNotIn("專案版", lines[0])

    def test_cli_customize_then_refuse_again(self):
        first = self.run_cli("--customize", "git-pr")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertIn(".yunstack/modules/git-pr.md", first.stdout.replace("\\", "/"))
        again = self.run_cli("--customize", "git-pr")
        self.assertNotEqual(again.returncode, 0)
        self.assertIn("[FAIL]", again.stdout)
        bogus = self.run_cli("--customize", "bogus")
        self.assertNotEqual(bogus.returncode, 0)
        self.assertIn("[FAIL]", bogus.stdout)
        self.assertNotIn("Traceback", bogus.stderr)


class TestRoleLists(unittest.TestCase):
    """a role is one {engine, model, effort} or a list of them; three new reviewer roles."""

    def test_list_of_mappings_parses(self):
        text = "roles:\n  reviewer_bugs:\n    - engine: claude\n      model: opus\n      effort: high\n    - engine: antigravity\n      model: gemini-pro\n      effort: medium\n"
        parsed = parse_yaml_text(text)
        self.assertEqual(parsed["roles"]["reviewer_bugs"], [
            {"engine": "claude", "model": "opus", "effort": "high"},
            {"engine": "antigravity", "model": "gemini-pro", "effort": "medium"},
        ])

    def test_plain_list_items_with_colons_stay_strings(self):
        parsed = parse_yaml_text('a:\n  - "x: y"\n  - C:/tmp/file\n  - python -m unittest\n')
        self.assertEqual(parsed["a"], ["x: y", "C:/tmp/file", "python -m unittest"])

    def test_new_reviewer_roles_are_required(self):
        for name in ("reviewer_bugs", "reviewer_security", "reviewer_verifier"):
            roles = {k: v for k, v in VALID_ROLES.items() if k != name}
            self.assertTrue(any(f"roles.{name}" in e for e in validate_roles({"roles": roles})), name)

    def test_list_form_validates_each_entry(self):
        roles = dict(VALID_ROLES)
        roles["reviewer_bugs"] = [VALID_ROLES["reviewer_bugs"], {"engine": "antigravity", "model": "gemini-pro", "effort": "high"}]
        self.assertEqual(validate_roles({"roles": roles}), [])
        self.assertEqual(validate_roles(parse_yaml_text(roles_yaml(roles))), [])
        roles["reviewer_bugs"] = [VALID_ROLES["reviewer_bugs"], {"engine": "codex", "model": "", "effort": "ultra"}]
        errors = validate_roles({"roles": roles})
        for field in ("roles.reviewer_bugs[1].engine", "roles.reviewer_bugs[1].model", "roles.reviewer_bugs[1].effort"):
            self.assertTrue(any(field in e for e in errors), f"missing {field} in {errors}")
        roles["reviewer_bugs"] = []
        self.assertTrue(any("roles.reviewer_bugs" in e for e in validate_roles({"roles": roles})))
        roles["reviewer_bugs"] = ["opus"]
        self.assertTrue(any("roles.reviewer_bugs[0]" in e for e in validate_roles({"roles": roles})))

    def test_role_choices_and_primary_role(self):
        from tools.workflow_config import primary_role, role_choices
        one = {"engine": "claude", "model": "opus", "effort": "high"}
        two = {"engine": "antigravity", "model": "gemini-pro", "effort": "high"}
        self.assertEqual(role_choices(one), [one])
        self.assertEqual(role_choices([one, two]), [one, two])
        self.assertEqual(primary_role({"roles": {"coordinator": [two, one]}}, "coordinator"), two)

    def test_diagram_shows_new_roles_and_every_model_of_a_list(self):
        roles = dict(VALID_ROLES)
        roles["reviewer_bugs"] = [VALID_ROLES["reviewer_bugs"], {"engine": "antigravity", "model": "gemini-pro", "effort": "high"}]
        text = roles_diagram({"roles": roles})
        for name in ("reviewer_bugs", "reviewer_security", "reviewer_verifier"):
            self.assertIn(f"（{name}）", text)
        self.assertIn("claude / opus / high ＋ antigravity / gemini-pro / high", text)

    def test_subagent_check_looks_at_every_listed_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = TestCheckComplete()._project(
                tmp, "preset: personal-app\nruntime:\n  platform: subagent\nverification:\n  checks:\n    - python -m unittest\n"
            )
            all_claude = {name: {**role, "engine": "claude"} for name, role in VALID_ROLES.items()}
            all_claude["reviewer_bugs"] = [all_claude["reviewer_bugs"], {"engine": "antigravity", "model": "g", "effort": "high"}]
            (root / ".yunstack" / "roles.yaml").write_text(roles_yaml(all_claude), encoding="utf-8")
            problems = check_complete(root)
            self.assertEqual(len(problems), 1, problems)
            self.assertIn("roles.reviewer_bugs", problems[0])


DEFAULT_REVIEW_LEVELS = {
    "lite": {"reviewer_bugs": 1, "reviewer_spec": 1},
    "standard": {"reviewer_standards": 1, "reviewer_spec": 1, "reviewer_bugs": 1, "reviewer_security": 1, "reviewer_verifier": 1},
    "deep": {"reviewer_standards": 2, "reviewer_bugs": 2, "reviewer_verifier": 1, "reviewer_security": 1, "reviewer_spec": 1},
}


class TestReviewSection(unittest.TestCase):
    """review.depth, max_rounds, static_analysis, levels, sensitive_paths."""

    def _errors(self, **review):
        cfg = load_preset("personal-app")
        cfg["review"].update(review)
        return validate_config(cfg)

    def test_every_preset_has_the_default_review_settings(self):
        catalog = list_presets()
        for name in catalog["stable"] + catalog["beta"]:
            review = load_preset(name)["review"]
            self.assertEqual(review["depth"], "by-risk", name)
            self.assertEqual(review["max_rounds"], 3, name)
            self.assertEqual(review["static_analysis"], [], name)
            self.assertEqual(review["levels"], DEFAULT_REVIEW_LEVELS, name)
            self.assertEqual(review["sensitive_paths"], [".github/workflows/**", "bootstrap.*", "install*"], name)
            self.assertEqual(validate_config(load_preset(name) | {"preset": name}), [], name)

    def test_depth_must_be_known_or_a_level(self):
        self.assertTrue(any("review.depth" in e for e in self._errors(depth="huge")))
        self.assertEqual(self._errors(depth="standard"), [])
        levels = {**DEFAULT_REVIEW_LEVELS, "paranoid": {"reviewer_security": 3}}
        self.assertEqual(self._errors(depth="paranoid", levels=levels), [])

    def test_by_risk_needs_lite_and_deep(self):
        levels = {k: v for k, v in DEFAULT_REVIEW_LEVELS.items() if k != "deep"}
        self.assertTrue(any("deep" in e for e in self._errors(depth="by-risk", levels=levels)))
        self.assertEqual(self._errors(depth="lite", levels=levels), [])

    def test_max_rounds_is_a_positive_int(self):
        for bad in (0, -1, True, "3", 1.5):
            self.assertTrue(any("review.max_rounds" in e for e in self._errors(max_rounds=bad)), bad)
        self.assertEqual(self._errors(max_rounds=1), [])

    def test_levels_only_name_reviewer_roles_with_non_negative_counts(self):
        bad = {**DEFAULT_REVIEW_LEVELS, "lite": {"reviewer_bugs": -1, "implementer": 1, "reviewer_spec": True}}
        errors = self._errors(levels=bad)
        for part in ("review.levels.lite.reviewer_bugs", "review.levels.lite.implementer", "review.levels.lite.reviewer_spec"):
            self.assertTrue(any(part in e for e in errors), f"missing {part} in {errors}")
        self.assertTrue(any("review.levels" in e for e in self._errors(levels=["lite"])))
        self.assertEqual(self._errors(levels={**DEFAULT_REVIEW_LEVELS, "lite": {"reviewer_bugs": 0, "reviewer_spec": 1}}), [])

    def test_static_analysis_names_need_an_adapter_file(self):
        self.assertEqual(self._errors(static_analysis=["sonarcloud"]), [])
        self.assertTrue(any("analyzers/nosuch.yaml" in e for e in self._errors(static_analysis=["nosuch"])))
        self.assertTrue(any("review.static_analysis" in e for e in self._errors(static_analysis="sonarcloud")))

    def test_sensitive_paths_is_a_list_of_globs(self):
        self.assertTrue(any("review.sensitive_paths" in e for e in self._errors(sensitive_paths="install*")))
        self.assertTrue(any("review.sensitive_paths" in e for e in self._errors(sensitive_paths=["", "a"])))
        self.assertEqual(self._errors(sensitive_paths=[]), [])

    def test_unknown_review_key_is_a_typo(self):
        self.assertTrue(any("review.max_round" in e for e in self._errors(max_round=2)))

    def test_project_override_of_one_level_keeps_the_others(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".yunstack").mkdir()
            (Path(tmp) / ".yunstack" / "workflow.yaml").write_text(
                "preset: personal-app\nreview:\n  levels:\n    standard:\n      reviewer_security: 0\n", encoding="utf-8"
            )
            cfg = load_valid_config(project_root=tmp)
            self.assertEqual(cfg["review"]["levels"]["standard"]["reviewer_security"], 0)
            self.assertEqual(cfg["review"]["levels"]["deep"], DEFAULT_REVIEW_LEVELS["deep"])


class TestReviewAcceptanceSwitch(unittest.TestCase):
    """review.acceptance is the only switch; old ai_pr_review is converted once; contradictory levels fail."""

    def _load(self, review_lines, root=None):
        tmp = root or Path(self._tmp.name)
        (tmp / ".yunstack").mkdir(exist_ok=True)
        (tmp / ".yunstack" / "workflow.yaml").write_text(
            "preset: personal-app\nreview:\n" + review_lines, encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            cfg = load_valid_config(project_root=tmp)
        return cfg, err.getvalue()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self._tmp.cleanup()

    def test_presets_have_no_ai_pr_review(self):
        catalog = list_presets()
        for name in catalog["stable"] + catalog["beta"]:
            self.assertNotIn("ai_pr_review", load_preset(name)["review"], name)

    def test_off_with_code_stays_code_and_says_review_cannot_be_off(self):
        cfg, err = self._load("  ai_pr_review: off\n  acceptance: code\n")
        self.assertNotIn("ai_pr_review", cfg["review"])
        self.assertEqual(cfg["review"]["acceptance"], "code")
        self.assertIn("AI 審查不能整個關掉", err)

    def test_off_with_both_becomes_result(self):
        cfg, err = self._load("  ai_pr_review: off\n  acceptance: both\n")
        self.assertEqual(cfg["review"]["acceptance"], "result")
        self.assertIn("AI 審查不能整個關掉", err)

    def test_diff_only_sets_every_spec_reviewer_to_zero(self):
        cfg, err = self._load("  ai_pr_review: diff-only\n")
        for level, counts in cfg["review"]["levels"].items():
            self.assertEqual(counts["reviewer_spec"], 0, level)
        self.assertIn("review.ai_pr_review", err)

    def test_strict_with_spec_is_just_removed(self):
        cfg, _ = self._load("  ai_pr_review: strict-with-spec\n")
        self.assertNotIn("ai_pr_review", cfg["review"])
        self.assertEqual(cfg["review"]["levels"], DEFAULT_REVIEW_LEVELS)

    def test_the_notice_is_shown_once(self):
        _, first = self._load("  ai_pr_review: off\n")
        _, second = self._load("  ai_pr_review: off\n")
        self.assertIn("review.ai_pr_review", first)
        self.assertEqual(second, "")

    def test_unknown_old_value_fails(self):
        with self.assertRaisesRegex(ValueError, "review.ai_pr_review"):
            self._load("  ai_pr_review: strict-with-spek\n")

    def test_acceptance_none_is_not_allowed(self):
        with self.assertRaisesRegex(ValueError, "review.acceptance"):
            self._load("  acceptance: none\n")

    def _level_errors(self, counts):
        cfg = load_preset("personal-app")
        cfg["review"]["levels"] = {**DEFAULT_REVIEW_LEVELS, "lite": counts}
        return [e for e in validate_config(cfg) if "review.levels.lite" in e]

    def test_a_level_needs_one_main_reviewer(self):
        self.assertTrue(self._level_errors({"reviewer_bugs": 0, "reviewer_spec": 0}))
        self.assertTrue(self._level_errors({}))
        for role in ("reviewer_standards", "reviewer_spec", "reviewer_bugs", "reviewer_security"):
            self.assertEqual(self._level_errors({role: 1}), [], role)

    def test_verifier_without_reviewers_is_an_error(self):
        errors = self._level_errors({"reviewer_verifier": 1, "reviewer_bugs": 0})
        self.assertTrue(any("reviewer_verifier" in e for e in errors), errors)

    def test_deep_over_lines_is_null_or_a_positive_int(self):
        cfg = load_preset("personal-app")
        self.assertIsNone(cfg["review"]["deep_over_lines"])
        for bad in (0, -5, True, "300", 1.5):
            cfg["review"]["deep_over_lines"] = bad
            self.assertTrue(any("review.deep_over_lines" in e for e in validate_config(cfg)), bad)
        cfg["review"]["deep_over_lines"] = 300
        self.assertEqual(validate_config(cfg), [])


class TestSlowChecks(unittest.TestCase):
    """verification.slow_checks are skipped by the per-turn Stop hook; ship and CI run all."""

    def _errors(self, **verification):
        cfg = load_preset("personal-app")
        cfg["verification"].update(verification)
        return [e for e in validate_config(cfg) if e.startswith("verification")]

    def test_unwritten_means_every_check_is_fast(self):
        self.assertEqual(load_preset("personal-app")["verification"].get("slow_checks", []), [])

    def test_slow_checks_must_be_listed_checks(self):
        self.assertEqual(self._errors(checks=["a", "b"], slow_checks=["b"]), [])
        self.assertTrue(self._errors(checks=["a"], slow_checks=["c"]))
        self.assertTrue(self._errors(checks=["a"], slow_checks="a"))

    def test_checklist_setting_is_removed(self):
        errors = self._errors(checklist=".yunstack/checklist.yaml")
        self.assertTrue(any("verification.checklist" in e and "已拿掉" in e for e in errors), errors)

    def test_presets_have_no_checklist(self):
        catalog = list_presets()
        for name in catalog["stable"] + catalog["beta"]:
            self.assertNotIn("checklist", load_preset(name)["verification"], name)


class TestAnalyzers(unittest.TestCase):
    """one adapter file per static-analysis tool, analyzers/<name>.yaml."""

    def test_sonarcloud_adapter_is_valid(self):
        from tools.workflow_config import ANALYZERS_DIR, validate_analyzer
        data = parse_yaml_text((ANALYZERS_DIR / "sonarcloud.yaml").read_text(encoding="utf-8"))
        self.assertEqual(validate_analyzer("sonarcloud", data), [])

    def test_adapter_fields_are_checked(self):
        from tools.workflow_config import validate_analyzer
        errors = validate_analyzer("sonarcloud", {"name": "sonar", "results": "", "extra": 1})
        for part in ("name", "results", "extra"):
            self.assertTrue(any(part in e for e in errors), f"missing {part} in {errors}")
        self.assertTrue(validate_analyzer("x", {"name": "x"}))

    def test_broken_adapter_fails_the_config(self):
        import tools.workflow_config as wc
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "broken.yaml").write_text("name: broken\n", encoding="utf-8")
            old = wc.ANALYZERS_DIR
            wc.ANALYZERS_DIR = Path(tmp)
            try:
                cfg = load_preset("personal-app")
                cfg["review"]["static_analysis"] = ["broken"]
                self.assertTrue(any("analyzers/broken.yaml" in e and "results" in e for e in validate_config(cfg)))
            finally:
                wc.ANALYZERS_DIR = old


class TestQuotedScalars(unittest.TestCase):
    def test_doubled_single_quote_becomes_one(self):
        from tools.workflow_config import parse_yaml_text
        self.assertEqual(parse_yaml_text("a: 'it''s'\n")["a"], "it's")

    def test_escaped_double_quote_does_not_end_string_before_hash(self):
        from tools.workflow_config import parse_yaml_text
        self.assertEqual(parse_yaml_text('a: "say \\" #not comment"\n')["a"], 'say " #not comment')


class TestSafetyHooksSection(unittest.TestCase):
    """safety_hooks.rules (block / ask / off, per mode), safety_hooks.custom, and the old switches."""

    def _errors(self, **changes):
        cfg = load_preset("personal-app")
        cfg["safety_hooks"] = {**cfg["safety_hooks"], **changes}
        return [e for e in validate_config(cfg) if e.startswith("safety_hooks")]

    def _load(self, preset, body):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".yunstack").mkdir()
            (root / ".yunstack" / "workflow.yaml").write_text(f"preset: {preset}\n{body}", encoding="utf-8")
            return load_workflow_config(root)

    def test_every_preset_validates_and_uses_the_new_form(self):
        catalog = list_presets()
        for name in catalog["stable"] + catalog["beta"]:
            safety = load_preset(name)["safety_hooks"]
            self.assertIn("rules", safety, name)
            for old in ("block_direct_push_main", "block_destructive_rm", "block_upstream_push"):
                self.assertNotIn(old, safety, name)
            self.assertEqual(self._errors_for(name), [], name)

    def _errors_for(self, name):
        cfg = load_preset(name)
        cfg["preset"] = name
        return [e for e in validate_config(cfg) if e.startswith("safety_hooks")]

    def test_preset_values_follow_safety_hook_defaults(self):
        defaults = {
            "push_main": {"default": "ask", "sleep": "block", "limit": "ask"},
            "publish": {"default": "ask", "sleep": "block", "limit": "ask"},
            **{r: {"default": "block", "sleep": "block", "limit": "block"} for r in (
                "push_blocked_branch", "push_blocked_remote", "force_push_protected", "destructive_rm", "protected_paths", "direct_merge")},
            **{r: {"default": "off", "sleep": "block", "limit": "off"} for r in (
                "push_other", "delete_branch", "outbound_write")},
        }
        catalog = list_presets()
        for name in catalog["stable"] + catalog["beta"]:
            safety = load_preset(name)["safety_hooks"]
            expected = dict(defaults)
            if name == "prototype":
                expected["push_main"] = {"default": "off", "sleep": "block", "limit": "off"}
            self.assertEqual(safety_rules(safety), expected, name)
            self.assertEqual(safety_blocked_remotes(safety), ["upstream"] if name == "oss-contrib" else [], name)

    def test_protected_paths_lists_are_unchanged(self):
        expected = {
            "personal-app": [".env", "docs/需求決定.md"], "prototype": [".env", "credentials.json"],
            "research": [".env", "docs/假設樹.md", "data/holdout"], "legacy-takeover": [".env", ".gitattributes"],
            "oss-contrib": [".github/workflows", "CONTRIBUTING.md", "AI_POLICY.md"],
            "team-prod": [".env", ".github/workflows", "migrations"],
        }
        for name, paths in expected.items():
            self.assertEqual(load_preset(name)["safety_hooks"]["protected_paths"], paths, name)

    def test_one_value_or_a_per_mode_subset(self):
        self.assertEqual(self._errors(rules={"push_main": "off", "publish": {"sleep": "block"}}), [])
        rules = safety_rules({"rules": {"push_main": {"default": "off"}, "publish": "block"}})
        self.assertEqual(rules["push_main"], {"default": "off", "sleep": "block", "limit": "off"})  # limit follows default
        self.assertEqual(rules["publish"], {"default": "block", "sleep": "block", "limit": "block"})

    def test_sleep_ask_counts_as_block(self):
        self.assertEqual(safety_rules({"rules": {"push_other": "ask"}})["push_other"]["sleep"], "block")

    def test_bad_rule_names_and_values_are_reported(self):
        for rules in ({"push_mian": "block"}, {"push_main": "deny"}, {"push_main": {"night": "off"}},
                      {"push_main": {"default": "nope"}}, {"push_main": True}, "block"):
            with self.subTest(rules=rules):
                self.assertTrue(any("safety_hooks.rules" in e for e in self._errors(rules=rules)), rules)

    def test_custom_entries_are_checked(self):
        good = [{"match": "terraform apply", "reason": "會改雲端資源", "action": {"default": "ask", "sleep": "block"}}]
        self.assertEqual(self._errors(custom=good), [])
        for bad in ([{"match": "", "reason": "x", "action": "ask"}], [{"match": "x", "action": "ask"}],
                    [{"match": "x", "reason": "x", "action": "maybe"}], [{"match": "x", "reason": "x"}],
                    {"match": "x"}, ["terraform"]):
            with self.subTest(custom=bad):
                self.assertTrue(any("safety_hooks.custom" in e for e in self._errors(custom=bad)), bad)

    def test_unknown_keys_and_non_bool_old_switches_are_reported(self):
        self.assertTrue(any("safety_hooks.block_push" in e for e in self._errors(block_push=True)))
        self.assertTrue(any("block_direct_push_main" in e for e in self._errors(block_direct_push_main="yes")))

    def test_old_switches_translate(self):
        old = {"block_direct_push_main": True, "block_destructive_rm": False, "block_upstream_push": True,
               "blocked_remotes": ["prod"]}
        rules = safety_rules(old)
        self.assertEqual(rules["push_main"], {"default": "block", "sleep": "block", "limit": "block"})
        self.assertEqual(rules["destructive_rm"], {"default": "off", "sleep": "off", "limit": "off"})
        self.assertEqual(safety_blocked_remotes(old), ["prod", "upstream"])
        # false never let a sleeping session push: sleep still blocks every push (behaviour unchanged)
        self.assertEqual(safety_rules({"block_direct_push_main": False})["push_main"],
                         {"default": "off", "sleep": "block", "limit": "off"})

    def test_old_switch_in_the_project_file_overrides_the_preset_rule(self):
        cfg = self._load("personal-app", "safety_hooks:\n  block_direct_push_main: true\n")
        self.assertEqual(safety_rules(cfg["safety_hooks"])["push_main"]["default"], "block")
        self.assertEqual([e for e in validate_config(cfg) if e.startswith("safety_hooks")], [])

    def test_old_and_new_form_that_disagree_in_one_file_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "block_direct_push_main"):
            self._load("personal-app", "safety_hooks:\n  block_direct_push_main: true\n  rules:\n    push_main: ask\n")
        with self.assertRaisesRegex(ValueError, "block_upstream_push"):
            self._load("personal-app", "safety_hooks:\n  block_upstream_push: true\n  rules:\n    push_blocked_remote: off\n")
        cfg = self._load("personal-app", "safety_hooks:\n  block_direct_push_main: true\n  rules:\n    push_main: block\n")
        self.assertEqual(safety_rules(cfg["safety_hooks"])["push_main"]["default"], "block")

    def test_cli_validate_reports_the_conflict_instead_of_crashing(self):
        import subprocess, sys
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "workflow.yaml"
            path.write_text("preset: personal-app\nsafety_hooks:\n  block_destructive_rm: false\n  rules:\n"
                            "    destructive_rm: block\n", encoding="utf-8")
            tool = Path(__file__).resolve().parent.parent / "tools" / "workflow_config.py"
            done = subprocess.run([sys.executable, str(tool), "--validate", str(path)],
                                  capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
            self.assertIn("[FAIL]", done.stdout)
            self.assertNotIn("Traceback", done.stderr)

    def test_flow_mapping_parses(self):
        self.assertEqual(parse_yaml_text("a:\n  r: {default: off, sleep: block}\n  e: {}\n")["a"],
                         {"r": {"default": "off", "sleep": "block"}, "e": {}})


class TestAutoArchiveSettings(unittest.TestCase):
    """runtime.auto_archive (unwritten: on) and runtime.auto_archive_keep (unwritten: no role is kept)."""

    def errors(self, **runtime):
        cfg = load_preset("personal-app")
        cfg["runtime"].update(runtime)
        return [e for e in validate_config(cfg) if "auto_archive" in e]

    def test_unwritten_is_on_and_keeps_no_role(self):
        from tools.session_archive import keep_reason
        cfg = load_preset("personal-app")
        self.assertEqual(self.errors(), [])
        for role in ("implementer", "reviewer_bugs", "coordinator"):
            self.assertIsNone(keep_reason(cfg, role))

    def test_off_keeps_every_role_and_a_listed_role_is_kept_alone(self):
        from tools.session_archive import keep_reason
        cfg = load_preset("personal-app")
        cfg["runtime"]["auto_archive"] = False
        self.assertIn("runtime.auto_archive", keep_reason(cfg, "implementer"))
        cfg["runtime"].update(auto_archive=True, auto_archive_keep=["advisor"])
        self.assertIn("advisor", keep_reason(cfg, "advisor"))
        self.assertIsNone(keep_reason(cfg, "implementer"))

    def test_good_values_pass(self):
        for good in ({"auto_archive": False}, {"auto_archive_keep": []}, {"auto_archive_keep": ["advisor", "coordinator"]}):
            with self.subTest(good=good):
                self.assertEqual(self.errors(**good), [])

    def test_unknown_role_is_named(self):
        errors = self.errors(auto_archive_keep=["advisor", "advizor"])
        self.assertEqual(len(errors), 1, errors)
        self.assertTrue(errors[0].startswith("runtime.auto_archive_keep"))
        self.assertIn("advizor", errors[0])
        self.assertIn("roles.yaml", errors[0])

    def test_wrong_types_are_errors_not_crashes(self):
        for bad in ({"auto_archive": None}, {"auto_archive": "false"}, {"auto_archive": 1}, {"auto_archive_keep": None},
                    {"auto_archive_keep": "advisor"}, {"auto_archive_keep": {"advisor": True}},
                    {"auto_archive_keep": [["advisor"]]}, {"auto_archive_keep": [None]}, {"auto_archive_keep": [1]}):
            with self.subTest(bad=bad):
                self.assertTrue(self.errors(**bad))


class TestUserPresets(unittest.TestCase):
    """..018: presets in the user folder (~/.yunstack/presets/, here a temp YUNSTACK_HOME)."""

    def setUp(self):
        import os
        from unittest import mock

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.presets = self.home / "presets"
        self.presets.mkdir()
        patcher = mock.patch.dict(os.environ, {"YUNSTACK_HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, name, text):
        (self.presets / f"{name}.yaml").write_text(text, encoding="utf-8")

    def index(self, **data):
        import json

        (self.presets / "_index.json").write_text(json.dumps(data), encoding="utf-8")

    def test_unreadable_preset_index_names_the_file(self):
        from tools.workflow_config import preset_index, user_presets_dir
        path = user_presets_dir() / "_index.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        for raw in (b"\x80\x81", b"[]", b"{", b'{"renamed": {"a": ["b"]}}', b'{"hidden": [{}]}',
                    b'{"renamed": ["a"]}', b'{"hidden": "research"}'):
            path.write_bytes(raw)
            with self.assertRaisesRegex(ValueError, "_index.json 讀不了"):
                preset_index()

    def test_user_preset_is_base_plus_changes_and_follows_the_base(self):
        self.write("mine", "# yunstack preset: mine (我的)\nbase: personal-app\nreview:\n  depth: deep\n")
        mine = load_preset("mine")
        base = load_preset("personal-app")
        self.assertEqual(mine["review"]["depth"], "deep")
        self.assertEqual(mine["git"], base["git"])  # unchanged values come from the base
        self.assertNotIn("base", mine)
        self.assertIn("mine", list_presets()["user"])
        cfg = load_workflow_config(config_path=self._project("preset: mine\n"))
        self.assertEqual(cfg["preset"], "mine")
        self.assertEqual(validate_config(cfg), [])

    def test_builtin_override_wins_and_removing_it_restores_factory(self):
        factory = load_preset("personal-app")["review"]["max_rounds"]
        self.write("personal-app", "base: personal-app\nreview:\n  max_rounds: 9\n")
        self.assertEqual(load_preset("personal-app")["review"]["max_rounds"], 9)
        self.assertNotIn("personal-app", list_presets()["user"])  # an override is not a new preset
        (self.presets / "personal-app.yaml").unlink()
        self.assertEqual(load_preset("personal-app")["review"]["max_rounds"], factory)

    def test_old_name_still_works_after_rename_and_says_so(self):
        self.write("newname", "base: personal-app\n")
        self.index(renamed={"oldname": "newname"}, hidden=[])
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            cfg = load_workflow_config(config_path=self._project("preset: oldname\n"))
        self.assertEqual(cfg["preset"], "newname")
        self.assertIn("已改名為 newname", err.getvalue())
        self.assertEqual(validate_config(cfg), [])

    def test_hidden_builtin_leaves_the_list_but_keeps_working(self):
        self.index(renamed={}, hidden=["research"])
        self.assertIn("research", list_presets()["hidden"])
        cfg = load_workflow_config(config_path=self._project("preset: research\n"))
        self.assertEqual(validate_config(cfg), [])

    def test_base_loop_is_an_error_not_a_hang(self):
        self.write("a", "base: b\n")
        self.write("b", "base: a\n")
        with self.assertRaises(ValueError):
            load_preset("a")

    def test_blank_base_is_an_error_naming_the_file_and_the_key(self):
        for blank in ('base: ""', "base:", "base: ''", 'base: " "', "base: null", "base: ~"):
            with self.subTest(blank=blank):
                self.write("mine", f"{blank}\nreview:\n  max_rounds: 9\n")
                with self.assertRaises(ValueError) as caught:
                    load_preset("mine")
                self.assertIn("mine.yaml", str(caught.exception))
                self.assertIn("base:", str(caught.exception))

    def test_blank_base_of_a_builtin_override_or_of_another_presets_base_is_an_error_too(self):
        self.write("personal-app", 'base: ""\nreview:\n  max_rounds: 9\n')
        self.write("mine", "base: personal-app\n")
        for name in ("personal-app", "mine"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, r"personal-app\.yaml.*base:"):
                load_preset(name)

    def test_a_base_that_is_not_text_is_an_error_naming_the_file_and_the_key(self):
        for value in ("false", "true", "0", "123", "1.5", "[]", "{}", "[personal-app]", "\n  name: personal-app"):
            for name in ("mine", "personal-app"):
                with self.subTest(value=value, name=name):
                    self.write(name, f"base: {value}\nreview:\n  max_rounds: 9\n")
                    with self.assertRaisesRegex(ValueError, rf"{name}\.yaml 讀不了：base:"):
                        load_preset(name)
                    (self.presets / f"{name}.yaml").unlink()

    def test_preset_base_is_the_written_name_or_the_presets_own(self):
        from tools.workflow_config import preset_base
        self.assertEqual(preset_base({"base": "personal-app"}, "mine"), "personal-app")
        self.assertEqual(preset_base({"base": "123"}, "mine"), "123")
        self.assertEqual(preset_base({}, "mine"), "mine")
        for bad in (None, "", " ", False, 0, [], {}):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "base:"):
                preset_base({"base": bad}, "mine")

    def test_unwritten_base_still_builds_on_the_factory_builtin(self):
        factory = load_preset("personal-app")
        self.write("personal-app", "review:\n  max_rounds: 9\n")
        merged = load_preset("personal-app")
        self.assertEqual(merged["review"]["max_rounds"], 9)
        self.assertEqual(merged["git"], factory["git"])

    def test_renamed_name_is_followed_with_or_without_the_beta_prefix(self):
        from tools.workflow_config import resolve_preset
        self.write("newname", "base: personal-app\nreview:\n  max_rounds: 9\n")
        self.index(renamed={"oldname": "newname"}, hidden=[])
        self.write("mine", "base: beta/oldname\n")
        self.assertEqual(resolve_preset("beta/oldname"), resolve_preset("oldname"))
        self.assertEqual(load_preset("mine")["review"]["max_rounds"], 9)

    def test_override_whose_base_names_itself_with_the_beta_prefix(self):
        factory = load_preset("team-prod")
        self.write("team-prod", "base: beta/team-prod\nreview:\n  max_rounds: 9\n")
        merged = load_preset("team-prod")
        self.assertEqual((merged["review"]["max_rounds"], merged["git"], merged["maturity"]), (9, factory["git"], "beta"))

    def test_ui_language_accepts_only_zh_tw_and_en(self):
        cfg = load_preset("personal-app")
        cfg["ui"] = {"language": "en"}
        self.assertEqual(validate_config(cfg), [])
        cfg["ui"] = {"language": "fr"}
        self.assertTrue(any("ui.language" in e for e in validate_config(cfg)))

    def _project(self, text):
        folder = self.home / "proj" / ".yunstack"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "workflow.yaml").write_text(text, encoding="utf-8")
        return folder / "workflow.yaml"


class TestCustomizeModuleNames(TestModuleOverride):
    """SonarCloud S2083: only a listed module name reaches a path; a traversal name writes nothing."""

    def test_traversal_names_are_refused(self):
        from tools.workflow_config import customize_module
        for bad in ("../evil", "proof/../../evil", "..\\evil", "", None, ["proof"]):
            with self.assertRaises(ValueError):
                customize_module(self.root, bad)
        self.assertFalse((self.root / ".yunstack" / "evil.md").exists())
        self.assertFalse((self.root / "evil.md").exists())


class TestRetroRoleAndSwitch(unittest.TestCase):
    """ & independent retro_writer role with fallback, and retro.auto_run switch."""

    def test_retro_writer_role_and_consistent_fallback(self):
        from tools.workflow_config import ROLE_NAMES, primary_role
        self.assertIn("retro_writer", ROLE_NAMES)
        # Existing roles.yaml without retro_writer passes validation and falls back consistently
        self.assertEqual(validate_roles({"roles": VALID_ROLES}), [])
        self.assertEqual(primary_role({"roles": VALID_ROLES}, "retro_writer"), VALID_ROLES["retro_scanner"])
        diagram = roles_diagram({"roles": VALID_ROLES})
        self.assertIn("（retro_writer）", diagram)
        # Explicit retro_writer uses its own setting and rejects invalid entries
        custom = {**VALID_ROLES, "retro_writer": {"engine": "antigravity", "model": "neon", "effort": "high"}}
        self.assertEqual(validate_roles({"roles": custom}), [])
        self.assertEqual(primary_role({"roles": custom}, "retro_writer"), custom["retro_writer"])
        self.assertIn("retro_writer", roles_diagram({"roles": custom}))
        self.assertIn("antigravity / neon / high", roles_diagram({"roles": custom}))
        bad = {**VALID_ROLES, "retro_writer": {"engine": "codex", "model": "", "effort": "ultra"}}
        errs = validate_roles({"roles": bad})
        self.assertTrue(any("roles.retro_writer.engine" in e for e in errs), errs)

    def test_all_builtin_presets_default_retro_auto_run_false_and_validate_bool(self):
        catalog = list_presets(Path(__file__).resolve().parent.parent / "presets")
        for name in catalog["stable"] + catalog["beta"]:
            cfg = load_preset(name)
            self.assertIs(cfg["retro"]["auto_run"], False, name)
        bad = load_preset("personal-app")
        bad["retro"]["auto_run"] = "yes"
        self.assertTrue(any("retro.auto_run" in e for e in validate_config(bad)))

    def test_subagent_check_complete_skips_retro_writer_only_when_auto_run_off(self):
        all_claude = {name: {**role, "engine": "claude"} for name, role in VALID_ROLES.items()}
        all_claude["retro_writer"] = {"engine": "antigravity", "model": "neon", "effort": "high"}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".yunstack").mkdir()
            (root / ".yunstack" / "constitution.md").write_text("# 憲法\n", encoding="utf-8")
            (root / "AGENTS.md").write_text("# demo\n", encoding="utf-8")
            (root / ".yunstack" / "roles.yaml").write_text(roles_yaml(all_claude), encoding="utf-8")
            (root / ".yunstack" / "workflow.yaml").write_text(
                "preset: personal-app\nruntime:\n  platform: subagent\nretro:\n  auto_run: false\n"
                "verification:\n  checks:\n    - python -m unittest\n",
                encoding="utf-8",
            )
            self.assertEqual(check_complete(root), [])
            (root / ".yunstack" / "workflow.yaml").write_text(
                "preset: personal-app\nruntime:\n  platform: subagent\nretro:\n  auto_run: true\n"
                "verification:\n  checks:\n    - python -m unittest\n",
                encoding="utf-8",
            )
            problems = check_complete(root)
            self.assertTrue(any("roles.retro_writer.engine" in p for p in problems), problems)


class TestRolesTemplatesAndDetection(unittest.TestCase):
    """Roles templates for dual-engine and single-engine setups, with fake CLI probes."""

    def test_all_shipped_roles_templates_are_valid_and_match_engine_rules(self):
        from tools.workflow_config import (
            ROLE_NAMES,
            ROLES_TEMPLATE_NAMES,
            load_roles_template,
            primary_role,
        )

        self.assertEqual(set(ROLES_TEMPLATE_NAMES), {"dual-claude-agy", "single-claude", "single-antigravity"})
        for name in ROLES_TEMPLATE_NAMES:
            with self.subTest(template=name):
                raw = load_roles_template(name)
                data = parse_yaml_text(raw)
                self.assertEqual(validate_roles(data), [], name)
                for role in ROLE_NAMES:
                    self.assertIn(role, data["roles"], f"{name} missing {role}")

        dual = parse_yaml_text(load_roles_template("dual-claude-agy"))
        self.assertEqual(primary_role(dual, "coordinator")["engine"], "claude")
        for role in ROLE_NAMES:
            if role != "coordinator":
                self.assertEqual(primary_role(dual, role)["engine"], "antigravity", role)

        single_c = parse_yaml_text(load_roles_template("single-claude"))
        for role in ROLE_NAMES:
            self.assertEqual(primary_role(single_c, role)["engine"], "claude", role)

        single_a = parse_yaml_text(load_roles_template("single-antigravity"))
        for role in ROLE_NAMES:
            self.assertEqual(primary_role(single_a, role)["engine"], "antigravity", role)

    def test_detect_only_probes_known_cli_names_not_yaml_commands(self):
        from tools.workflow_config import detect_available_engines

        with tempfile.TemporaryDirectory() as tmp:
            engines = Path(tmp)
            (engines / "claude.yaml").write_text("name: claude\ncommand:\n  - not-claude\n", encoding="utf-8")
            (engines / "evil.yaml").write_text("name: evil\ncommand:\n  - rm\n", encoding="utf-8")
            called = []

            def fake_runner(cmd):
                called.append(cmd[0])
                return (0, "1.0.0", "")

            detected = detect_available_engines(runner=fake_runner, engines_dir=engines)
        self.assertEqual(called, ["claude"])
        self.assertEqual(detected, {"claude"})

    def test_selects_template_by_detected_cli_with_fake_runner(self):
        from tools.workflow_config import detect_available_engines, init_roles_file, select_roles_template

        cases = (
            ({"claude", "agy"}, {"claude", "antigravity"}, "dual-claude-agy"),
            ({"claude"}, {"claude"}, "single-claude"),
            ({"agy"}, {"antigravity"}, "single-antigravity"),
            (set(), set(), "single-claude"),
        )
        for installed_clis, expected_engines, expected_tpl in cases:
            with self.subTest(installed=sorted(installed_clis)):
                called = []

                def fake_runner(cmd):
                    called.append(cmd)
                    if cmd and cmd[0] in installed_clis:
                        return (0, f"{cmd[0]} 1.0.0", "")
                    return (127, "", "not found")

                detected = detect_available_engines(runner=fake_runner)
                self.assertEqual(detected, expected_engines)
                self.assertEqual(select_roles_template(detected), expected_tpl)
                self.assertTrue(called)

                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    path, chosen, created = init_roles_file(root, runner=fake_runner)
                    self.assertTrue(created)
                    self.assertEqual(chosen, expected_tpl)
                    self.assertTrue(path.is_file())
                    data = parse_yaml_text(path.read_text(encoding="utf-8"))
                    self.assertEqual(validate_roles(data), [])

                    # Second call preserves existing roles.yaml
                    path.write_text(path.read_text(encoding="utf-8") + "# custom\n", encoding="utf-8")
                    _, chosen2, created2 = init_roles_file(root, runner=fake_runner)
                    self.assertFalse(created2)
                    self.assertEqual(chosen2, "existing")
                    self.assertIn("# custom", path.read_text(encoding="utf-8"))

    def test_invalid_or_traversal_roles_template_name_is_rejected(self):
        from tools.workflow_config import load_roles_template

        for bad in ("../evil", "unknown", "", None):
            with self.assertRaises(ValueError):
                load_roles_template(bad)


class TestAllFieldsWrongTypes(unittest.TestCase):
    """Parameterized wrong-type fuzzing for every workflow.yaml and roles.yaml field never crashes."""

    WRONG_VALUES = ([], {}, 123, True, "bad-value", None, [[]], {"k": []})

    def test_workflow_sections_and_leaf_fields_reject_wrong_types_cleanly(self):
        import copy

        base = load_preset("personal-app")
        top_keys = list(base.keys())
        for key in top_keys:
            for bad in self.WRONG_VALUES:
                with self.subTest(section=key, bad=bad):
                    cfg = copy.deepcopy(base)
                    cfg[key] = bad
                    errors = validate_config(cfg)
                    self.assertIsInstance(errors, list)

        def collect_paths(obj, prefix=()):
            for k, v in obj.items():
                path = (*prefix, k)
                yield path
                if isinstance(v, dict):
                    yield from collect_paths(v, path)

        for path in collect_paths(base):
            if len(path) < 2:
                continue
            for bad in self.WRONG_VALUES:
                with self.subTest(path=".".join(path), bad=bad):
                    cfg = copy.deepcopy(base)
                    cur = cfg
                    for part in path[:-1]:
                        cur = cur[part]
                    cur[path[-1]] = bad
                    errors = validate_config(cfg)
                    self.assertIsInstance(errors, list)

    def test_roles_fields_reject_wrong_types_cleanly(self):
        import copy

        for bad in self.WRONG_VALUES:
            with self.subTest(root=bad):
                self.assertTrue(validate_roles(bad))
            with self.subTest(roles_section=bad):
                self.assertTrue(validate_roles({"roles": bad}))
            with self.subTest(role_entry=bad):
                roles = copy.deepcopy(VALID_ROLES)
                roles["implementer"] = bad
                self.assertTrue(validate_roles({"roles": roles}))
            for field in ("engine", "model", "effort"):
                with self.subTest(field=field, bad=bad):
                    roles = copy.deepcopy(VALID_ROLES)
                    roles["implementer"] = {**roles["implementer"], field: bad}
                    if not (field == "model" and bad == "bad-value"):
                        self.assertTrue(validate_roles({"roles": roles}))
                    else:
                        self.assertIsInstance(validate_roles({"roles": roles}), list)


class TestCommandLine(unittest.TestCase):
    COMMANDS = ("--list", "--show", "--validate", "--modules", "--roles", "--roles-templates", "--init-roles",
                "--detect-sandbox", "--check-complete")

    def test_bad_command_lines_exit_2_without_working(self):
        cases = bad_cases(("--preset", "--customize"), "--show")
        cases += bad_cases(("--roles-template",), "--force", switches=self.COMMANDS + ("--force",), prefix=["--init-roles"])
        cases += [(["--show", "--modules"], "--modules"), (["--force"], "--force"), (["--list", "extra"], "extra"),
                  (["--show", "a", "b"], "b"), (["--preset", "personal-app", "extra"], "extra")]
        assert_bad_inputs(self, "workflow_config.py", cases)

    def test_equals_form_and_folder_before_the_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            for argv in (["--preset=personal-app"], ["--preset", "personal-app"]):
                with self.subTest(argv=argv):
                    result = run_tool("workflow_config.py", *argv)
                    self.assertEqual(result.returncode, 0, result.stdout)
                    self.assertIn('"preset": "personal-app"', result.stdout)
            for argv in (["--show", tmp], [tmp, "--show"]):
                with self.subTest(argv=argv):
                    result = run_tool("workflow_config.py", *argv)
                    self.assertEqual(result.returncode, 0, result.stdout)
                    self.assertIn('"preset": "personal-app"', result.stdout)

    def test_help_prints_the_usage(self):
        for argv in ([], ["-h"], ["--show", "--help"]):
            with self.subTest(argv=argv):
                result = run_tool("workflow_config.py", *argv)
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertTrue(result.stdout.startswith("Load, merge, and validate"), result.stdout)


if __name__ == "__main__":
    unittest.main()
