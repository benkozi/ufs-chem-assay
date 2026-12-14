"""`ufs-chem-assay evaluate-tests`: turn a finished run of an application's
own tests into a verdict and a benchmark row — what the rendered test stage
calls under docker and native (after begin-tests started the run), and the
by-hand path under slurm when `watch` is not used. The run: --test-run-id's
directory under the graph run, else the one the lane's test node in
<root_dir>/graph.json names."""

from __future__ import annotations

import argparse
from pathlib import Path

import apptests
from applications.ufs_weather_model.cli import UfsWeatherModelRunSection
from applications.ufs_weather_model.evaluate import evaluate_wm_run
from benchmarks import SlurmAccounting
from cli.commands import Subparsers, add_run_id_argument
from cli.run_config import HARNESS_ROOT
from cli.selectors import one_build_config, one_toolchain_config, selected_applications
from cli.sessions import current_test_run_dir, load_effective, tests_line
from cli.stages import tests_enabled
from logs import get_logger
from platforms import Runtime

logger = get_logger("cli")


def register(subparsers: Subparsers, name: str) -> None:
    evaluate = subparsers.add_parser(
        name,
        help=(
            "record the verdict of an application's own test run in its "
            "directory (--test-run-id, else the lane's latest): the junit counts, "
            "one benchmark row (in the run's benchmark.csv and the tests root's "
            "benchmarks.csv). "
            "slurm: the submitted job, once it has left the queue (`watch` does "
            "this by itself); docker and native: the run the test stage just "
            "made, with --exit-status"
        ),
    )
    evaluate.add_argument(
        "--root-dir",
        type=Path,
        default=None,
        help="the run root `run` used (default: the harness checkout's parent directory)",
    )
    add_run_id_argument(evaluate)
    evaluate.add_argument(
        "--application",
        required=True,
        metavar="NAME",
        help="the configured application whose test run to evaluate",
    )
    evaluate.add_argument(
        "--toolchain",
        default=None,
        metavar="NAME",
        help=(
            "the toolchain whose test run to evaluate (the rendered stage passes "
            "it); needed when the run selected several"
        ),
    )
    evaluate.add_argument(
        "--build",
        default=None,
        metavar="NAME",
        help=(
            "the build variant whose test run to evaluate (the rendered stage passes "
            "it); needed when the application has several builds:"
        ),
    )
    evaluate.add_argument(
        "--test-run-id",
        default=None,
        metavar="ULID",
        help=(
            "the test run to evaluate, under the graph run (the rendered stage "
            "passes the one begin-tests started); default: the one the lane's "
            "test node in <root_dir>/graph.json names"
        ),
    )
    evaluate.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "ufs-weather-model with comparison.upload_evaluation: plan the "
            "comparison output's upload without uploading; the evaluation itself "
            "is recorded as usual"
        ),
    )
    evaluate.add_argument(
        "--exit-status",
        type=int,
        default=None,
        metavar="N",
        help=(
            "docker and native: the test command's exit status (the rendered "
            "stage passes it); ignored under slurm, where the job's accounting decides"
        ),
    )


def handler(args: argparse.Namespace) -> int:
    """Exit 0 when the run was evaluated and recorded — whatever its
    verdict, which the log line and the ledger carry (the stage script
    exits with the tests' own status). Every failure to evaluate is one
    ERROR line and exit 1."""
    root_dir = args.root_dir or HARNESS_ROOT.parent
    try:
        config = one_toolchain_config(
            load_effective(root_dir, args.run_id), args.toolchain
        )
        (app,) = selected_applications(config, [args.application])
        config = one_build_config(config, app, args.build)
        if not tests_enabled(config, app):
            raise ValueError(
                f"applications.{app.name}.tests.enabled is false: no tests to evaluate"
            )
        tests_root = config.tests_root(app)
        run_dir = current_test_run_dir(config, app, args.test_run_id)
        section = config.applications[app.name]
        plan = app.test_plan(section, "junit")
        self_scheduled = bool(plan and plan.self_scheduled)
        if config.runtime is Runtime.SLURM and not self_scheduled:
            ledger = apptests.evaluate(run_dir, tests_root)
        else:
            if args.exit_status is None:
                raise ValueError(
                    f"evaluate-tests needs --exit-status under the "
                    f"{config.runtime.value} runtime: the test command's exit "
                    "status (the rendered test stage passes it)"
                )
            effective_exit = args.exit_status
            wm_accounting: SlurmAccounting | None = None
            if isinstance(section, UfsWeatherModelRunSection):
                wm_result = evaluate_wm_run(
                    checkout=config.checkout_dir(app),
                    tests_root=tests_root,
                    run_dir=run_dir,
                    platform=config.platform,
                    section=section,
                    exit_status=args.exit_status,
                    run_id=run_dir.name,
                    dry_run=args.dry_run,
                )
                effective_exit = wm_result.exit_status
                wm_accounting = wm_result.accounting
            ledger = apptests.evaluate(
                run_dir,
                tests_root,
                exit_status=effective_exit,
                accounting=wm_accounting,
            )
    except ValueError as exc:
        logger.error("%s", exc)
        return 1
    parts = [app.name, config.toolchain, config.applications[app.name].build_name]
    label = "/".join(part for part in parts if part)
    logger.info("tests %s: %s", label, tests_line(ledger))
    if self_scheduled and ledger.exit_status:
        return ledger.exit_status
    return 0
