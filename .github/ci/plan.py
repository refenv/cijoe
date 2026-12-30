#!/usr/bin/env python3
"""Decide which groups of jobs a run of the 'verify_and_publish' workflow runs

A group is a set of jobs that runs, or is skipped, as a whole. 'fast' is the
only group, and it runs in every run.

Writes, to $GITHUB_OUTPUT, 'release', and 'run-<group>' as 'true' or 'false'
for each group.
"""

import json
import os
import sys

GROUPS = ["fast"]


def main() -> int:
    env = os.environ
    release = env["EVENT"] == "pull_request" and bool(env.get("VERSION"))

    outputs = {
        "release": str(release).lower(),
        **{f"run-{group}": "true" for group in GROUPS},
    }
    with open(env.get("GITHUB_OUTPUT", os.devnull), "a") as out:
        out.writelines(f"{key}={value}\n" for key, value in outputs.items())
    print(json.dumps(outputs, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
