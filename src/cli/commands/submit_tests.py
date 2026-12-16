"""`ufs-chem-assay submit-tests`: submit an application's own test job as a
new test run and record it in the run's directory, under the graph run
(--run-id, else the one <root_dir>/graph.json names) — what the rendered
test stage calls under the slurm runtime; `run` submits the same job itself."""

from __future__ import annotations

import argparse
from pathlib import Path

import apptests
from cli.commands import Subparsers, add_run_id_argument
from cli.graph import read_graph
from cli.run_config import IDENTITY_CONVENTIONS
from cli.selectors import one_build_config, one_toolchain_config, selected_applications
from cli.sessions import (
    job_script_for_tests,
    lane_test_run_dir,
    load_effective,
    new_test_run,
    provenance_for_tests,
    record_test_run,
)
from cli.stages import tests_enabled
from jobs import SlurmSubmissionError
from logs import get_logger
from platforms import Runtime

logger = get_logger("cli")


def register(subparsers: Subparsers, name: str) -> None:
    submit = subparsers.add_parser(
        name,
        help=(
            "submit an application's own test job (the 04-test-<application>.sbatch "
            "the graph run rendered) as a new test run, recorded in its own "
            "directory, runs/<run id>/tests/[<toolchain>/]<application>[/<build>]/"
            "<test run id>/; refused without a graph run. The rendered test stage "
            "calls this (slurm runtime)"
        ),
    )
    submit.add_argument(
        "--root-dir",
        type=Path,
        default=None,
        help="the run root `run` used (default: the harness checkout's parent directory)",
    )
    add_run_id_argument(submit)
    submit.add_argument(
        "--application",
        required=True,
        metavar="NAME",
        help="the configured application whose tests to submit",
    )
    submit.add_argument(
        "--toolchain",
        default=None,
        metavar="NAME",
        help=(
            "the toolchain whose build to test (the rendered stage passes it); "
            "needed when the run selected several"
        ),
    )
    submit.add_argument(
        "--build",
        default=None,
        metavar="NAME",
        help=(
            "the build variant whose test run to submit (the rendered stage passes "
            "it); needed when the application has several builds:"
        ),
    )
    submit.add_argument(
        "--resubmit",
        action="store_true",
        help=(
            "cancel the application's test job still in the queue and submit "
            "again (without it, a queued job is an error)"
        ),
    )


def handler(args: argparse.Namespace) -> int:
    """Everything from the effective config under --root-dir, so the job
    cannot drift from what `run` rendered: the job script, the time limit
    (tests.minutes), the queue allowance (slurm.queue_wait_s), what the run
    is recorded as running against. Every failure is one ERROR line and
    exit 1; nothing is submitted then."""
    root_dir = args.root_dir or IDENTITY_CONVENTIONS.harness_root.parent
    try:
        config = one_toolchain_config(
            load_effective(root_dir, args.run_id), args.toolchain
        )
        (app,) = selected_applications(config, [args.application])
        config = one_build_config(config, app, args.build)
        if not tests_enabled(config, app):
            raise ValueError(
                f"applications.{app.name}.tests.enabled is false: no tests to submit"
            )
        if config.runtime is not Runtime.SLURM or config.slurm is None:
            raise ValueError(
                f"submit-tests is the slurm runtime's; {config.platform.value} runs "
                f"{config.runtime.value}, where the test stage runs the tests in "
                "place and calls evaluate-tests"
            )
        section = config.applications[app.name]
        script = job_script_for_tests(
            config.layout.scripts_dir, app, config.toolchain, section.build_name
        )
        if not script.is_file():
            raise ValueError(
                f"{script} does not exist: `ufs-chem-assay run --config-file=... "
                "--dry-run` (same config, same --root-dir) renders it"
            )
        plan = app.test_plan(section, "junit")
        test_run = new_test_run(config, app)
        apptests.submit(
            test_run,
            config.tests_root(app),
            previous=lane_test_run_dir(
                root_dir,
                read_graph(root_dir),
                config.toolchain,
                app.name,
                section.build_name,
            ),
            script=script,
            application=app.name,
            toolchain=config.toolchain,
            build=section.build_name,
            provenance=provenance_for_tests(config, app),
            timeout_s=section.tests.minutes * 60,
            queue_wait_s=config.slurm.queue_wait_s,
            passed_marker=plan.passed_marker if plan else None,
            junit_parts=plan.junit_parts if plan else None,
            capture=section.tests.capture,
            resubmit=args.resubmit,
        )
    except SlurmSubmissionError as exc:
        logger.error(
            "sbatch refused the test job (exit %s): %s",
            exc.returncode,
            (exc.stderr or exc.output or "no message").strip(),
        )
        return 1
    except ValueError as exc:
        logger.error("%s", exc)
        return 1
    record_test_run(config, app, test_run.test_run_id)
    logger.info("test run %s: %s", test_run.test_run_id, test_run.run_dir)
    return 0
