#!/usr/bin/env python3
"""The verdict of 'ci-result', the one check that main's ruleset requires

Reads the 'needs' context of 'ci-result' as JSON on stdin. Fails unless
'plan' succeeded, each job that 'plan' set to run succeeded, and each job it
did not set to run was skipped. A group 'plan' skipped in the merge queue has
passed on the same tree in an earlier run, so a skipped job verifies as much
as one that ran. Writes a table of the jobs to the job summary.
"""

import json
import os
import sys


def main() -> int:
    needs = json.load(sys.stdin)
    plan = needs.pop("plan")
    lines = ["| Job | Planned | Result |", "| --- | --- | --- |"]
    failed = plan["result"] != "success"
    lines.append(f"| plan | yes | {plan['result']} |")

    for job, need in sorted(needs.items()):
        planned = plan.get("outputs", {}).get(f"run-{job}") == "true"
        expected = "success" if planned else "skipped"
        if need["result"] != expected:
            failed = True
        lines.append(f"| {job} | {'yes' if planned else 'no'} | {need['result']} |")

    with open(os.environ.get("GITHUB_STEP_SUMMARY", os.devnull), "a") as summary:
        summary.write("\n".join(lines) + "\n")
    print("\n".join(lines))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
