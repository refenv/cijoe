"""The verdict of 'ci-result', from .github/ci/verdict.py"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

VERDICT = Path(__file__).parents[2] / ".github" / "ci" / "verdict.py"


def verdict(
    plan: str, fast: str, extended: str, run_fast: bool, run_extended: bool
) -> int:
    needs = {
        "plan": {
            "result": plan,
            "outputs": {
                "run-fast": str(run_fast).lower(),
                "run-extended": str(run_extended).lower(),
            },
        },
        "fast": {"result": fast},
        "extended": {"result": extended},
    }
    done = subprocess.run(
        [sys.executable, str(VERDICT)], input=json.dumps(needs), text=True
    )
    return done.returncode


@pytest.mark.parametrize(
    "fast, extended, run_fast, run_extended",
    [
        ("success", "skipped", True, False),
        ("success", "success", True, True),
        ("skipped", "skipped", False, False),
    ],
)
def test_jobs_that_ran_as_planned_pass(fast, extended, run_fast, run_extended):
    assert verdict("success", fast, extended, run_fast, run_extended) == 0


@pytest.mark.parametrize("extended", ["failure", "cancelled", "skipped"])
def test_a_planned_job_that_did_not_succeed_fails(extended):
    assert verdict("success", "success", extended, True, True) == 1


def test_a_job_that_ran_unplanned_fails():
    assert verdict("success", "success", "success", True, False) == 1


def test_a_failed_plan_fails():
    assert verdict("failure", "skipped", "skipped", False, False) == 1
