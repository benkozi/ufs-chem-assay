"""`ufs-chem-assay evaluate-tests`: turn a finished run of an application's
own tests into a verdict and a benchmark row — what the rendered test stage
calls under docker and native, and the by-hand path under slurm when
`watch` is not used."""

from __future__ import annotations

import argparse
from pathlib import Path

from ulid import ULID

import apptests
from applications.ufs_weather_model.cli import UfsWeatherModelRunSection
from applications.ufs_weather_model.evaluate import evaluate_wm_run
from benchmarks import SlurmAccounting
from cli.commands import Subparsers, add_run_id_argument
from cli.run_config import HARNESS_ROOT
from cli.selectors import one_build_config, one_toolchain_config, selected_applications
from cli.sessions import load_effective, provenance_for_tests, tests_line
from cli.stages import tests_enabled
from logs import get_logger
from platforms import Runtime

logger = get_logger("cli")


def register(subparsers: Subparsers, name: str) -> None:
    evaluate = subparsers.add_parser(
        name,
        help=(
            "record the verdict of an application's own test run under "
            "<root_dir>/tests/<application>/: the junit counts, one benchmark row. "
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
        section = config.applications[app.name]
        plan = app.test_plan(section, "junit")
        self_scheduled = bool(plan and plan.self_scheduled)
        if config.runtime is Runtime.SLURM and not self_scheduled:
            ledger = apptests.evaluate(tests_root)
        else:
            if args.exit_status is None:
                raise ValueError(
                    f"evaluate-tests needs --exit-status under the "
                    f"{config.runtime.value} runtime: the test command's exit "
                    "status (the rendered test stage passes it)"
                )
            effective_exit = args.exit_status
            wm_accounting: SlurmAccounting | None = None
            # Minted first: a weather-model comparison is uploaded under it
            # before the ledger is written.
            run_id = str(ULID())
            if isinstance(section, UfsWeatherModelRunSection):
                wm_result = evaluate_wm_run(
                    checkout=config.checkout_dir(app),
                    tests_root=tests_root,
                    platform=config.platform,
                    section=section,
                    exit_status=args.exit_status,
                    run_id=run_id,
                    dry_run=args.dry_run,
                )
                effective_exit = wm_result.exit_status
                wm_accounting = wm_result.accounting
            apptests.record_local(
                tests_root,
                application=app.name,
                toolchain=config.toolchain,
                build=section.build_name,
                provenance=provenance_for_tests(config, app),
                passed_marker=plan.passed_marker if plan else None,
                junit_parts=plan.junit_parts if plan else None,
                capture=section.tests.capture,
                run_id=run_id,
            )
            ledger = apptests.evaluate(
                tests_root, exit_status=effective_exit, accounting=wm_accounting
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
