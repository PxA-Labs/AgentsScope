"""A hung job or test must fail fast and say where it hung (#379).

A server test job once ran for 6 hours, until GitHub's 360-minute default
cancelled it, without printing which test was stuck. Every job therefore
declares its own `timeout-minutes`, and pytest dumps all thread stacks and
exits when a single test outlives `faulthandler_timeout`.
"""

import subprocess
import sys
import textwrap
import tomllib
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
PYPROJECT = REPO_ROOT / "pyproject.toml"

# The slowest job (benchmarks) takes ~19 min. Anything allowed to run past an
# hour is a hang, not a slow job.
MAX_JOB_MINUTES = 60
# The slowest tests take ~2 s; a test running for minutes is stuck.
MAX_TEST_SECONDS = 300


def missing_or_bad_timeouts(workflows: dict[str, dict]) -> list[str]:
    """Jobs without an integer timeout-minutes in 1..MAX_JOB_MINUTES."""
    problems = []
    for name, workflow in workflows.items():
        for job_id, job in (workflow.get("jobs") or {}).items():
            if "uses" in job:
                continue  # reusable workflow call: the callee sets timeouts
            value = job.get("timeout-minutes")
            if value is None:
                problems.append(f"{name}:{job_id}: no timeout-minutes")
            elif (
                not isinstance(value, int)
                or isinstance(value, bool)
                or not 1 <= value <= MAX_JOB_MINUTES
            ):
                problems.append(
                    f"{name}:{job_id}: timeout-minutes {value!r} not in "
                    f"1..{MAX_JOB_MINUTES}"
                )
    return problems


def _workflows() -> dict[str, dict]:
    return {
        p.name: yaml.safe_load(p.read_text()) or {}
        for p in sorted(WORKFLOWS_DIR.glob("*.y*ml"))
    }


def _pytest_ini() -> dict:
    data = tomllib.loads(PYPROJECT.read_text())
    return data["tool"]["pytest"]["ini_options"]


def test_every_job_declares_a_timeout():
    problems = missing_or_bad_timeouts(_workflows())
    assert not problems, problems


def test_pytest_fails_a_hung_test_and_dumps_its_stack():
    ini = _pytest_ini()
    timeout = float(ini.get("faulthandler_timeout", 0))
    assert 0 < timeout <= MAX_TEST_SECONDS, ini.get("faulthandler_timeout")
    assert ini.get("faulthandler_exit_on_timeout") is True


def test_the_repo_config_really_ends_a_hung_test(tmp_path):
    """Run pytest with the repository's own config on a test that never
    finishes: it must exit with the stuck frame in the output. Only the
    timeout value is shortened so the check takes seconds."""
    hung = tmp_path / "test_hung.py"
    hung.write_text(textwrap.dedent("""
            import threading

            def test_waits_forever():
                threading.Event().wait()  # never set
            """))
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            str(PYPROJECT),
            "--rootdir",
            str(tmp_path),
            "-p",
            "no:cacheprovider",
            "-o",
            "faulthandler_timeout=1",
            str(hung),
        ],
        capture_output=True,
        text=True,
        timeout=60,  # without the exit setting this would wait forever
    )
    output = proc.stdout + proc.stderr
    assert proc.returncode != 0, output
    assert "Timeout (0:00:01)!" in output, output
    assert "test_waits_forever" in output, output


# --- the check itself ---------------------------------------------------------

WORKFLOW = """
jobs:
  ok:
    timeout-minutes: 15
  missing:
    runs-on: ubuntu-latest
  too_long:
    timeout-minutes: 360
  expression:
    timeout-minutes: ${{ inputs.minutes }}
  reusable:
    uses: ./.github/workflows/other.yml
"""


@pytest.mark.parametrize(
    "job, expected",
    [
        ("ok", None),
        ("missing", "x.yml:missing: no timeout-minutes"),
        ("too_long", "x.yml:too_long: timeout-minutes 360 not in 1..60"),
        (
            "expression",
            "x.yml:expression: timeout-minutes '${{ inputs.minutes }}' not in 1..60",
        ),
        ("reusable", None),
    ],
)
def test_timeout_check_flags_each_bad_shape(job, expected):
    problems = missing_or_bad_timeouts({"x.yml": yaml.safe_load(WORKFLOW)})
    mine = [p for p in problems if p.startswith(f"x.yml:{job}:")]
    assert mine == ([expected] if expected else [])
