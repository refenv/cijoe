"""The groups of jobs that .github/ci/plan.py selects"""

import importlib.util
import subprocess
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
    monkeypatch.setenv("REPO", "refenv/cijoe")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert plan.main() == 0
    return dict(line.split("=", 1) for line in path.read_text().splitlines())


def passing(*groups):
    """A passed_on() under which the given groups passed on every tree"""

    return lambda repo, group, tree: group in groups


def test_a_pull_request_runs_the_fast_jobs_whatever_passed(monkeypatch, tmp_path):
    monkeypatch.setattr(plan, "passed_on", passing("fast"))
    for event in ["pull_request", "workflow_dispatch"]:
        found = outputs(monkeypatch, tmp_path, EVENT=event, VERSION="")
        assert found["run-fast"] == "true"


def test_the_queue_skips_a_group_that_passed_on_its_tree(monkeypatch, tmp_path):
    monkeypatch.setattr(plan, "passed_on", passing("fast"))
    found = outputs(monkeypatch, tmp_path, EVENT="merge_group", VERSION="")
    assert found["run-fast"] == "false"

    monkeypatch.setattr(plan, "passed_on", passing())
    found = outputs(monkeypatch, tmp_path, EVENT="merge_group", VERSION="")
    assert found["run-fast"] == "true"


def test_a_run_records_the_tree_it_checked_out(monkeypatch, tmp_path):
    tree = subprocess.run(
        ["git", "rev-parse", "HEAD^{tree}"], capture_output=True, text=True
    ).stdout.strip()
    found = outputs(monkeypatch, tmp_path, EVENT="pull_request", VERSION="")
    assert found["tree"] == tree


def test_a_failed_lookup_of_a_passed_group_runs_the_group(monkeypatch):
    def unanswered(*cmd):
        raise subprocess.CalledProcessError(1, cmd, stderr="HTTP 502")

    monkeypatch.setattr(plan, "run", unanswered)

    assert plan.passed("refenv/cijoe", "fast", "0" * 40) is False


def test_a_pull_request_that_bumps_the_version_releases(monkeypatch, tmp_path):
    found = outputs(monkeypatch, tmp_path, EVENT="pull_request", VERSION="1.2.3")
    assert found["release"] == "true"

    found = outputs(monkeypatch, tmp_path, EVENT="pull_request", VERSION="")
    assert found["release"] == "false"
