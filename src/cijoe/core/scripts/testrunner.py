"""
testrunner
==========

This is the CIJOE testrunner, it is implemented as a pytest-plugin. By doing
so, then there is little to nothing to learn, assuming, that you have used
pytest before.

The "special" thing is the pytest-plugin, it provides pytest command-line
arguments: ``-c / --config`` and ``-o / --output``. These behave just like the
``cijoe`` counter-part. Within, your tests, then a ``cijoe`` fixture is
provided. It will give the tests access to a cijoe-instance with the given
config. Quite neat :)

Thus, arbitrary testing of third-party test-suites, tools benchmarks etc. is
possible with something as simple as::

    def test_foo(cijoe):

        err, state = cijoe.run("execute-some-testsuite")
        assert not err

Requires the following pytest plugins for correct behaviour:

* cijoe, fixtures providing 'cijoe' object and "--config" and "--output"
  pytest-arguments to instantiate cijoe.

* report-log, dump testnode-status as JSON, this is consumed by 'core.report'
  to produce an overview of testcases and link them with the cijoe-captured
  output and auxiliary files.

Invocation of pytest is done in one of the following two ways, and controlled
by ``args.run_local``, with boolean value True / False. The default is
True.

* ``args.run_local: True``

  This is the most common, invoking pytest locally, which in turn will be using
  the same config as all other cijoe-scripts. To clarify, cijoe will execute
  'pytest' in the same environment/system where the ``cijoe`` cli was executed.

* ``args.run_local: False``

  This is a special-case, where a collection of pytests uses cijoe, but only the
  configuration, the that the pytest verify is Python code / statements /
  expressions, not CIJOE command executions cijoe.run(). In order ot run these
  remotely, then the code must be available, and then it does the following:

  - Create a copy of the currently used cijoe-config and remove the transport section if any is there
  - Transfer cijoe-config-copy to remote
  - Invoke pytest remotely using cijoe-config-copy
  - Download the testreport.log from remote

  Why this? This allows for executing pytests on a remote system which does not
  use cijoe.run(). Such as tests implemented in Python.

With ``args.retry: true``, the tests that failed are run once more, with
pytest's ``--last-failed``, and the step passes when they pass then. Each test
that was retried is logged as a warning, and its failure is recorded in
testreport.log with the outcome 'rerun', as pytest-rerunfailures records it.
The first run then clears pytest's cache, which keeps the failures of
earlier sessions for tests that a session did not run. The retry needs
pytest's cache provider, so arguments with ``-p no:cacheprovider`` leave
nothing to retry.
"""

import copy
import json
import logging as log
import uuid
from argparse import ArgumentParser, _StoreAction
from pathlib import Path

from cijoe.core.facts import Facts
from cijoe.core.resources import dict_from_tomlfile, dict_to_tomlfile

# pytest's exit code when tests ran and some of them failed
TESTS_FAILED = 1


def add_args(parser: ArgumentParser):
    class StringToBoolAction(_StoreAction):
        def __call__(self, parser, namespace, values, option_string=None):
            setattr(namespace, self.dest, values == "true")

    parser.add_argument(
        "--run_local",
        choices=["true", "false"],
        default=True,
        action=StringToBoolAction,
        help="Whether 'pytest' should be executed in same environment as 'cijoe'",
    )
    parser.add_argument(
        "--random_order",
        choices=["true", "false"],
        default=True,
        action=StringToBoolAction,
        help=(
            "Whether the tests should be run in random order. "
            "This is generally recommended, as it helps reduce inter-test "
            "dependencies and assumptions about the environment's state"
        ),
    )
    parser.add_argument(
        "--args", type=str, help="Additional arguments passed verbatim to 'pytest'."
    )
    parser.add_argument(
        "--retry",
        choices=["true", "false"],
        default=False,
        action=StringToBoolAction,
        help="Whether to run the tests that failed once more, passing when they pass",
    )


def pytest_cmdline(args, config_path, output_path, reportlog_path):
    """Contruct pytest command-line arguments given args and paths"""

    log.info(f"config_path({config_path})")
    log.info(f"output_path({output_path})")
    log.info(f"reportlog_path({reportlog_path})")

    cmdline = ["pytest"]
    if args.config:
        cmdline.append("--config")
        cmdline.append(config_path)
    cmdline += ["--output", output_path]
    cmdline += ["--report-log", reportlog_path]

    if args.args:
        cmdline += args.args.split(" ")

    random_order = args.random_order
    cmdline += ["--random-order"] if random_order else []

    return cmdline


def first_cmdline(args, config_path, output_path, reportlog_path):
    """The pytest command-line of the first run, which clears the failures of
    earlier sessions from pytest's cache when a retry may follow"""

    cmdline = pytest_cmdline(args, config_path, output_path, reportlog_path)
    return cmdline + ["--cache-clear"] if args.retry else cmdline


def failed_tests(reportlog: Path) -> list:
    """The tests that failed in the pytest-reportlog at 'reportlog', in order"""

    failed: list = []
    if not reportlog.exists():
        return failed
    for line in reportlog.read_text().splitlines():
        record = json.loads(line)
        if record.get("$report_type") != "TestReport":
            continue
        if record.get("outcome") == "failed" and record["nodeid"] not in failed:
            failed.append(record["nodeid"])
    return failed


def merge_retry(reportlog: Path, retry_reportlog: Path, retried: list):
    """Record the failures of 'retried' in 'reportlog' as reruns, and add the
    test reports of the retry, at 'retry_reportlog', after them"""

    lines = []
    for line in reportlog.read_text().splitlines():
        record = json.loads(line)
        if (
            record.get("$report_type") == "TestReport"
            and record.get("outcome") == "failed"
            and record["nodeid"] in retried
        ):
            record["outcome"] = "rerun"
            line = json.dumps(record)
        lines.append(line)

    if retry_reportlog.exists():
        for line in retry_reportlog.read_text().splitlines():
            if json.loads(line).get("$report_type") == "TestReport":
                lines.append(line)
        retry_reportlog.unlink()

    reportlog.write_text("\n".join(lines) + "\n")


def retry_cmdline(args, config_path, output_path, reportlog_path, retried):
    """The pytest command-line that runs the tests of 'retried' once more"""

    for nodeid in retried:
        log.warning(f"retrying the failed test: {nodeid}")

    return pytest_cmdline(args, config_path, output_path, reportlog_path) + [
        "--last-failed",
        "--last-failed-no-failures",
        "none",
    ]


def pytest_remote(args, cijoe):
    """
    Run pytest on remote, that is, transfer config, execute pytest on the
    remote and transfer the testreport.log from remote to local
    """

    err, state = cijoe.run("pwd")
    if err:
        log.error("Failed querying 'pwd'")
        return err

    cwd = Path(state.output().strip())
    rand = str(uuid.uuid4())[:8]

    # Construct config based on current config, but without its targets, since
    # pytest runs on the target, where the initiator is the only one
    config_stem = f"cijoe-config-{rand}.toml"
    config_path = cwd / config_stem
    config_path_local = args.output / cijoe.output_ident / config_stem

    config = copy.deepcopy(cijoe.config.options)
    for key in ["transport", "targets", "default_target"]:
        config.get("cijoe", {}).pop(key, None)

    dict_to_tomlfile(config, config_path_local)
    cijoe.put(str(config_path_local), config_path)

    # Construct pytest command-line and execute it
    reportlog_stem = f"cijoe-testreport-{rand}.log"
    reportlog_path = cwd / reportlog_stem
    reportlog_path_local = args.output / cijoe.output_ident / "testreport.log"

    # Construct the output-path and the equivalent local-path
    output_stem = f"cijoe-output-{rand}"
    output_path = cwd / output_stem
    output_path_local = args.output / cijoe.output_ident / "output_pytest"

    cmdline = first_cmdline(
        args,
        str(config_path),
        str(output_path),
        str(reportlog_path),
    )

    # The run's facts, where the tests' cijoe loads them
    if cijoe.facts.data:
        facts_path_local = args.output / cijoe.output_ident / f"facts-{rand}.toml"
        Facts(facts_path_local, cijoe.facts.data).save()
        cijoe.run(f"mkdir -p {output_path}")
        cijoe.put(str(facts_path_local), str(output_path / Facts.FILENAME))

    err, _ = cijoe.run(" ".join(cmdline))

    # Retrieve testlog
    cijoe.get(str(reportlog_path), str(reportlog_path_local))
    log.info(reportlog_path_local)

    retried = failed_tests(reportlog_path_local) if args.retry else []
    if err == TESTS_FAILED and retried:
        retry_path = cwd / f"cijoe-testreport-{rand}-retry.log"
        retry_path_local = reportlog_path_local.with_name("testreport-retry.log")
        cmdline = retry_cmdline(
            args, str(config_path), str(output_path), str(retry_path), retried
        )
        err, _ = cijoe.run(" ".join(cmdline))
        cijoe.get(str(retry_path), str(retry_path_local))
        cijoe.run(f"rm {retry_path}")
        merge_retry(reportlog_path_local, retry_path_local, retried)

    # TODO: Retrieve output
    cijoe.get(str(output_path), str(output_path_local))

    # get() puts a directory in 'output_path_local', or inside it when it exists
    for retrieved in [output_path_local, output_path_local / output_stem]:
        merge_tests_facts(cijoe, retrieved / Facts.FILENAME)

    # Cleanup: remove "artifacts" on remote
    cijoe.run(f"rm {config_path}")
    cijoe.run(f"rm {reportlog_path}")
    cijoe.run(f"rm -r {output_path}")

    return err


def pytest_local(args, cijoe):
    """
    Run pytest locally, that is, execute on the same system on which cijoe-cli
    was executed. The cijoe config provided via 'args.config' is forwarded to
    the pytest-cijoe-plugin unmodified.
    """

    output_path = args.output / cijoe.output_ident
    cmdline = first_cmdline(
        args,
        str(args.config),
        str(output_path),
        str(output_path / "testreport.log"),
    )

    # The run's facts, where the tests' cijoe loads them
    if cijoe.facts.data:
        Facts(output_path / Facts.FILENAME, cijoe.facts.data).save()

    err, _ = cijoe.run_local(" ".join(cmdline))

    reportlog = output_path / "testreport.log"
    retried = failed_tests(reportlog) if args.retry else []
    if err == TESTS_FAILED and retried:
        retry_reportlog = output_path / "testreport-retry.log"
        cmdline = retry_cmdline(
            args, str(args.config), str(output_path), str(retry_reportlog), retried
        )
        err, _ = cijoe.run_local(" ".join(cmdline))
        merge_retry(reportlog, retry_reportlog, retried)

    merge_tests_facts(cijoe, output_path / Facts.FILENAME)

    return err


def merge_tests_facts(cijoe, path: Path):
    """
    Merge the facts at 'path', where the tests' own cijoe saved them, into the
    run's. They started as the run's, so only what the tests wrote differs; a
    fact the tests deleted stays in the run's.
    """

    if path.exists():
        cijoe.facts.merge(dict_from_tomlfile(path))


def main(args, cijoe):
    """Invoke the pytest + cijoe-plugin test-runner"""
    return (pytest_local if args.run_local else pytest_remote)(args, cijoe)
