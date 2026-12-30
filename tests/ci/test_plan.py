"""The groups of jobs that .github/ci/plan.py selects"""

import importlib.util
from pathlib import Path

PLAN = Path(__file__).parents[2] / ".github" / "ci" / "plan.py"
spec = importlib.util.spec_from_file_location("plan", PLAN)
assert spec and spec.loader
plan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plan)


def outputs(monkeypatch, tmp_path, **env) -> dict:
    """The outputs that plan.py writes with the environment 'env'"""

    path = tmp_path / "outputs"
    path.unlink(missing_ok=True)
    monkeypatch.setenv("GITHUB_OUTPUT", str(path))
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert plan.main() == 0
    return dict(line.split("=", 1) for line in path.read_text().splitlines())


def test_every_run_runs_the_fast_jobs(monkeypatch, tmp_path):
    for event in ["pull_request", "workflow_dispatch"]:
        assert (
            outputs(monkeypatch, tmp_path, EVENT=event, VERSION="")["run-fast"]
            == "true"
        )


def test_a_pull_request_that_bumps_the_version_releases(monkeypatch, tmp_path):
    found = outputs(monkeypatch, tmp_path, EVENT="pull_request", VERSION="1.2.3")
    assert found["release"] == "true"

    found = outputs(monkeypatch, tmp_path, EVENT="pull_request", VERSION="")
    assert found["release"] == "false"
