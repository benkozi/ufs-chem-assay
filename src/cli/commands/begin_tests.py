"""`ufs-chem-assay begin-tests`: start a test run made in place (native,
docker, a self-scheduled application) — its directory under the graph run
and its ledger there — and print the directory, which the rendered test
stage then writes the run's output and junit report into."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import apptests
from cli.commands import Subparsers, add_run_id_argument
from cli.layout import LAYOUT_CONVENTIONS
from cli.run_config import IDENTITY_CONVENTIONS
from cli.selectors import one_build_config, one_toolchain_config, selected_applications
from cli.sessions import (
    load_effective,
    new_test_run,
    provenance_for_tests,
    record_test_run,
)
from cli.stages import tests_enabled
from logs import get_logger
from platforms import Runtime

logger = get_logger("cli")


def register(subparsers: Subparsers, name: str) -> None:
    begin = subparsers.add_parser(
        name,
        help=(
            "start a test run of an application's own tests made in place "
            "(docker, native, a self-scheduled application): make its directory, "
            "runs/<run id>/tests/[<toolchain>/]<application>[/<build>]/<test run "
            f"id>/, named by ${LAYOUT_CONVENTIONS.test_run_id_env} (the scheduler exports it) or a "
            "new id, write its ledger there and print the directory. The "
            "rendered test stage calls this before the tests run"
        ),
    )
    begin.add_argument(
        "--root-dir",
        type=Path,
        default=None,
        help="the run root `run` used (default: the harness checkout's parent directory)",
    )
    add_run_id_argument(begin)
    begin.add_argument(
        "--application",
        required=True,
        metavar="NAME",
        help="the configured application whose test run to start",
    )
    begin.add_argument(
        "--toolchain",
        default=None,
        metavar="NAME",
        help=(
            "the toolchain whose build to test (the rendered stage passes it); "
            "needed when the run selected several"
        ),
    )
    begin.add_argument(
        "--build",
        default=None,
        metavar="NAME",
        help=(
            "the build variant whose test run to start (the rendered stage passes "
            "it); needed when the application has several builds:"
        ),
    )


def handler(args: argparse.Namespace) -> int:
    """The directory on stdout, alone (the log goes to stderr), exit 0;
    every failure is one ERROR line and exit 1, with nothing written."""
    root_dir = args.root_dir or IDENTITY_CONVENTIONS.harness_root.parent
    try:
        config = one_toolchain_config(
            load_effective(root_dir, args.run_id), args.toolchain
        )
        (app,) = selected_applications(config, [args.application])
        config = one_build_config(config, app, args.build)
        if not tests_enabled(config, app):
            raise ValueError(
                f"applications.{app.name}.tests.enabled is false: no tests to begin"
            )
        section = config.applications[app.name]
        plan = app.test_plan(section, "junit")
        assert plan is not None  # tests_enabled checked
        if config.runtime is Runtime.SLURM and not plan.self_scheduled:
            raise ValueError(
                "begin-tests starts a test run made in place; under the slurm "
                "runtime submit-tests starts the run as a job"
            )
        exported = os.environ.get(LAYOUT_CONVENTIONS.test_run_id_env) or None
        test_run = new_test_run(config, app, exported)
        apptests.record_local(
            test_run,
            application=app.name,
            toolchain=config.toolchain,
            build=section.build_name,
            provenance=provenance_for_tests(config, app),
            passed_marker=plan.passed_marker,
            junit_parts=plan.junit_parts,
            capture=section.tests.capture,
        )
        if exported is None:
            # By hand: the scheduler, which exports the id, records its own.
            record_test_run(config, app, test_run.test_run_id)
    except ValueError as exc:
        logger.error("%s", exc)
        return 1
    logger.info("test run %s: %s", test_run.test_run_id, test_run.run_dir)
    sys.stdout.write(f"{test_run.run_dir}\n")
    return 0
