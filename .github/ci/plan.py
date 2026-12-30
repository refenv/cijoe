#!/usr/bin/env python3
"""Decide which groups of jobs a run of the 'verify_and_publish' workflow runs

A group is a set of jobs that runs, or is skipped, as a whole. 'fast' is the
only group, and it runs in every run, except in the merge queue, where a group
that has passed on the tree of the queue's commit already is skipped. A group
that passed uploads the artifact 'passed-<group>-<tree>', and that artifact is
what this looks for.

A pull_request run tests the merge of the pull request into its base, not the
pull request's head, so the tree that each run records is that of the commit
it checked out.

The lookup decides only what to skip. When a passed artifact cannot be read, as
when the API answers with an error, the group runs, with a warning, rather than
failing the run: a failed 'plan' would fail 'ci-result' and take the pull
request out of the merge queue.

Writes, to $GITHUB_OUTPUT, 'tree', 'release', and 'run-<group>' as 'true' or
'false' for each group.
"""

import json
import os
import subprocess
import sys

GROUPS = ["fast"]


def run(*cmd: str) -> str:
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout


def passed_on(repo: str, group: str, tree: str) -> bool:
    """Whether a run uploaded passed-<group>-<tree>"""

    name = f"passed-{group}-{tree}"
    found = run(
        "gh", "api", f"repos/{repo}/actions/artifacts?name={name}&per_page=100",
        "--jq", "[.artifacts[] | select(.expired | not)] | length",
    )  # fmt: skip
    return int(found or 0) > 0


def warn(message: str) -> None:
    print(f"::warning title=Running every group::{message}")


def passed(repo: str, group: str, tree: str) -> bool:
    """Whether group passed on tree, or False when the API does not answer"""

    try:
        return passed_on(repo, group, tree)
    except (subprocess.CalledProcessError, ValueError) as error:
        warn(f"cannot look up whether {group} passed: {error}")
        return False


def main() -> int:
    env = os.environ
    repo, event = env["REPO"], env["EVENT"]
    tree = run("git", "rev-parse", "HEAD^{tree}").strip()
    release = event == "pull_request" and bool(env.get("VERSION"))

    runs = {}
    for group in GROUPS:
        if event == "merge_group" and passed(repo, group, tree):
            runs[group] = False
            why = f"passed on tree {tree[:12]} already"
        else:
            runs[group] = True
            why = "runs"
        print(f"{group}: {why}")

    outputs = {
        "tree": tree,
        "release": str(release).lower(),
        **{f"run-{group}": str(ran).lower() for group, ran in runs.items()},
    }
    with open(env.get("GITHUB_OUTPUT", os.devnull), "a") as out:
        out.writelines(f"{key}={value}\n" for key, value in outputs.items())
    print(json.dumps(outputs, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
