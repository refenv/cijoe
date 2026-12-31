import copy
import json
import os
import subprocess
import sys
from pathlib import Path

import yaml

from cijoe.core import processing

TESTS = """
from pathlib import Path


def test_fails_on_its_first_run():
    tried = Path(__file__).with_name("tried")
    if not tried.exists():
        tried.write_text("")
        assert False, "the first run fails"


def test_fails_always():
    assert Path(__file__).with_name("broken").exists() is False


def test_passes():
    pass
"""

TASK: dict = {
    "doc": "Tests of which some fail",
    "steps": [
        {
            "name": "tests",
            "uses": "core.testrunner",
            "with": {"run_local": True, "random_order": False, "args": "tests"},
        }
    ],
}

FLAKY = "tests/test_some_fail.py::test_fails_on_its_first_run"
BROKEN = "tests/test_some_fail.py::test_fails_always"
PASSES = "tests/test_some_fail.py::test_passes"


def run(cwd: Path, broken=False, **step) -> subprocess.CompletedProcess:
    (cwd / "tests").mkdir()
    (cwd / "tests" / "test_some_fail.py").write_text(TESTS)
    if broken:
        (cwd / "tests" / "broken").write_text("")
    task = copy.deepcopy(TASK)
    task["steps"][0]["with"].update(step)
    (cwd / "task.yaml").write_text(yaml.dump(task))
    (cwd / "config.toml").write_text("")

    # core.testrunner runs 'pytest' from PATH: the one beside this cijoe
    path = f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"
    return subprocess.run(
        ["cijoe", "task.yaml", "--config", "config.toml", "--output", "out"],
        cwd=cwd,
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": path},
    )


def outcomes(cwd: Path) -> dict:
    """The outcomes of each test's calls, in order, as testreport.log has them"""

    [log] = (cwd / "out").glob("*/testreport.log")
    found: dict = {}
    for line in log.read_text().splitlines():
        record = json.loads(line)
        if record.get("$report_type") == "TestReport" and record["when"] == "call":
            found.setdefault(record["nodeid"], []).append(record["outcome"])
    return found


def test_a_test_that_passes_on_its_retry_passes_the_step(tmp_path):
    result = run(tmp_path, retry=True)
    assert result.returncode == 0, result.stderr

    assert outcomes(tmp_path) == {
        FLAKY: ["rerun", "passed"],
        BROKEN: ["passed"],
        PASSES: ["passed"],
    }
    [step] = (tmp_path / "out").glob("*/testreport.log")
    report = processing.testreport_from_file(step.parent)
    assert report["status"]["failed"] == 0
    assert report["status"]["passed"] == 3


def test_a_test_that_fails_on_its_retry_fails_the_step(tmp_path):
    result = run(tmp_path, broken=True, retry=True)
    assert result.returncode != 0

    assert outcomes(tmp_path) == {
        FLAKY: ["rerun", "passed"],
        BROKEN: ["rerun", "failed"],
        PASSES: ["passed"],
    }


def test_without_retry_a_failed_test_fails_the_step(tmp_path):
    result = run(tmp_path)
    assert result.returncode != 0

    assert outcomes(tmp_path) == {
        FLAKY: ["failed"],
        BROKEN: ["passed"],
        PASSES: ["passed"],
    }
