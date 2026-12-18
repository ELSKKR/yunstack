"""Shared bad-command-line cases for the tools that use tools/cli_args.py.

Every case runs the real tool in an empty temp folder and expects: exit 2, `[FAIL]` naming the flag, and the folder
still empty (the tool did none of its work).
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def run_tool(tool: str, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(REPO / "tools" / tool), *args], cwd=cwd or REPO,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
    )


def bad_cases(value_flags, follower: str, switches=(), prefix=(), unknown="--no-such-flag"):
    """(argv, flag named in the error): the three missing-value forms per value flag, an unknown flag,
    and every switch written as --switch=value."""
    prefix = list(prefix)
    cases = []
    for flag in value_flags:
        cases += [
            (prefix + [flag], flag),
            (prefix + [flag, follower], flag),
            (prefix + [f"{flag}="], flag),
        ]
    cases.append((prefix + [unknown], unknown))
    cases += [(prefix + [f"{switch}=1"], switch) for switch in switches]
    return cases


def assert_bad_inputs(case, tool: str, cases) -> None:
    for argv, flag in cases:
        with case.subTest(argv=argv), tempfile.TemporaryDirectory() as tmp:
            result = run_tool(tool, *argv, cwd=Path(tmp))
            case.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            case.assertIn("[FAIL]", result.stdout)
            case.assertIn(flag, result.stdout)
            case.assertNotIn("Traceback", result.stderr)
            case.assertEqual(list(Path(tmp).iterdir()), [], "a bad command line must not do the work")
