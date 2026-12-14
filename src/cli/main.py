"""The harness CLI.

`ufs-chem-assay run --config-file=X [--session NAME ...] [--override
K:P=V ...] [--watch]`: render the stage scripts and persisted DAG task graph
(`<root_dir>/graph.json`) for the selected applications (the flags, else the
file's selected_* keys, else every one) — per session for the harness and
resume stages — start the initial ready wave (detached local workers and/or
Slurm batch jobs), and return; with --watch, drive the graph to completion
under `watch`. A run config may `extends:` another. Under the slurm runtime
the harness stage's pytest session submits every driver job at once and, with
harness.submit_only, stops; the resume stage (rendered beside it) evaluates
the finished jobs once `watch` observes them leave the queue.

`ufs-chem-assay watch [--root-dir DIR] [--application NAME ...]
[--toolchain NAME ...] [--build NAME ...] [--session NAME ...]
[--only sessions|tests] [--interval S] [--once]`: drive `<root_dir>/graph.json`
until every targeted node settles — reap detached local workers, poll Slurm
once per cluster, start ready downstream nodes within concurrency caps,
evaluate finished test jobs in-process, run resume scripts, and log the run
report. `ufs-chem-assay cancel (--root-dir DIR | --output-root PATH |
--test-run DIR)`: cancel every live Slurm job and same-host local worker in
`graph.json`, or scancel a single session's or test run's jobs. `ufs-chem-assay
report [--root-dir DIR | --output-root PATH | --transfer PATH] [--session NAME ...]
[--tail N] [--write PATH] [--quiet]`: the rollup of what the graph, sessions,
and test runs left behind — from the files alone, exit 1 when anything is
wrong (cli/run_report.py).

`ufs-chem-assay submit-tests --application NAME [--root-dir DIR]
[--resubmit]`, `begin-tests --application NAME [--root-dir DIR]` and
`evaluate-tests --application NAME [--root-dir DIR] [--test-run-id ULID]
[--exit-status N] [--dry-run]`: the halves of an application's own test run
that the rendered test stage calls — submit the test job as a new test run
and record it in the run's directory (slurm), or start a run made in place
(its directory and ledger); turn a finished run into a verdict and a
benchmark row (apptests.py). Each test run has its own directory under its
graph run: runs/<run id>/tests/[<toolchain>/]<application>[/<build>]/<test
run id>/. For ufs-weather-model, evaluate-tests also compares each kept
run directory against rt.sh's baseline directory (wm-artifacts/<test>/);
--dry-run plans that comparison's upload without making it.

`ufs-chem-assay fetch [--application NAME] [--suite-config SELECTOR]
[--dry-run]`: stage the inputs the selected suites declare into the
application checkout's data directory — the same selection and settings a
pytest session would use; the run config's data stage calls it.

`ufs-chem-assay publish-baselines --output-root PATH [--application NAME]
[--suite-config SELECTOR] [--store s3://bucket/prefix] [--dry-run]
[--no-suite-update]`: publish a finished run's compared combinations as
new baselines in the store and repoint the suites at them (baselines.py;
the pytest session's --publish-baselines does the same at session end).

`ufs-chem-assay transfer --config-file=X [--to KIND ...] [--name NAME]
[--dry-run]`: zip one graph run's evidence and report into <name>.zip and
deliver it to each destination of the run config's transfer: section (git:
pull, add, commit and push in transfer.git.dir; the output store:
runs/<graph run id>/<name>.<digest>.zip; cli/commands/transfer.py, the
transfer package). `ufs-chem-assay fetch-transfer [RUN ... | --latest |
--list] [--platform P] [--store STORE | --config-file X] [--dest DIR]
[--unzip]` brings run zips back from the output store
(cli/commands/fetch_transfer.py, transfer/fetch.py).

`ufs-chem-assay clean --config-file=X [--keep N] [--older-than AGE]
[--apply] [--unmirrored] [--legacy] [--working-state checkout|build ...]`:
remove old graph runs' directories once the output store holds them,
keeping the current, carried-over and live runs; a plan unless --apply
(cli/commands/clean.py, cli/clean.py)."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from enum import StrEnum, unique
from typing import Protocol

from cli.commands import (
    Subparsers,
    begin_tests,
    cancel,
    clean,
    download_output,
    evaluate_tests,
    fetch,
    fetch_transfer,
    prepare_wm_rt,
    publish_baselines,
    record_benchmarks,
    report,
    run,
    submit_tests,
    transfer,
    upload_output,
    watch,
)
from logs import configure_logging, set_command
from settings import Settings


@unique
class Command(StrEnum):
    """The subcommands, each the name `argparse` sees and the key of its handler."""

    RUN = "run"
    FETCH = "fetch"
    PUBLISH_BASELINES = "publish-baselines"
    RECORD_BENCHMARKS = "record-benchmarks"
    UPLOAD_OUTPUT = "upload-output"
    DOWNLOAD_OUTPUT = "download-output"
    WATCH = "watch"
    CANCEL = "cancel"
    REPORT = "report"
    SUBMIT_TESTS = "submit-tests"
    BEGIN_TESTS = "begin-tests"
    EVALUATE_TESTS = "evaluate-tests"
    PREPARE_WM_RT = "prepare-wm-rt"
    TRANSFER = "transfer"
    FETCH_TRANSFER = "fetch-transfer"
    CLEAN = "clean"


class CommandModule(Protocol):
    """What every module under cli/commands provides."""

    def register(self, subparsers: Subparsers, name: str) -> None:
        """Add the subcommand's parser under `name`."""

    def handler(self, args: argparse.Namespace) -> int:
        """Run the subcommand; returns its exit code."""


# One module per subcommand, in help order; `argparse` makes an unknown name
# unreachable and the test suite makes a Command without a module a failure.
COMMANDS: dict[Command, CommandModule] = {
    Command.RUN: run,
    Command.FETCH: fetch,
    Command.PUBLISH_BASELINES: publish_baselines,
    Command.RECORD_BENCHMARKS: record_benchmarks,
    Command.UPLOAD_OUTPUT: upload_output,
    Command.DOWNLOAD_OUTPUT: download_output,
    Command.WATCH: watch,
    Command.CANCEL: cancel,
    Command.REPORT: report,
    Command.SUBMIT_TESTS: submit_tests,
    Command.BEGIN_TESTS: begin_tests,
    Command.EVALUATE_TESTS: evaluate_tests,
    Command.PREPARE_WM_RT: prepare_wm_rt,
    Command.TRANSFER: transfer,
    Command.FETCH_TRANSFER: fetch_transfer,
    Command.CLEAN: clean,
}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ufs-chem-assay",
        description=(
            "Assemble and execute a harness run from one YAML run config: "
            "target-driver source and build, input data, the pytest session — "
            "on this node; under the slurm runtime each driver run is a Slurm job. "
            "Command-line arguments are overrides on the file."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command, module in COMMANDS.items():
        module.register(subparsers, command.value)
    return parser


def main(argv: list[str] | None = None) -> int:
    configure_logging(Settings().log_level)
    args = _parser().parse_args(argv)
    set_command(args.command)  # every line from here on says which command
    return HANDLERS[Command(args.command)](args)


# The dispatch table `main` reads at call time (the tests swap entries).
HANDLERS: dict[Command, Callable[[argparse.Namespace], int]] = {
    command: module.handler for command, module in COMMANDS.items()
}
