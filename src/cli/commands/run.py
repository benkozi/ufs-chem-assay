"""`ufs-chem-assay run`: render the stage scripts and DAG task graph of a run
config, start the first ready wave, and optionally watch to completion."""

from __future__ import annotations

import argparse
import os
import socket
from contextlib import ExitStack
from pathlib import Path

from pydantic import ConfigDict, Field
from ulid import ULID

from applications.base import Application, Stage
from applications.registry import get_application
from cli.commands import Subparsers
from cli.commands.watch import watch_root
from cli.graph import NodeState, TaskGraph, build_task_graph, read_graph, write_graph
from cli.layout import root_record
from cli.run_config import ResolvedSession, RunConfig
from cli.run_config.config import load_extended
from cli.scheduler import live_running_nodes, tick_graph
from cli.selectors import (
    build_configs,
    check_builds,
    selected_applications,
    selected_sessions,
    selected_stages,
    toolchain_configs,
)
from cli.sessions import load_effective
from cli.stages import tests_enabled
from identity import harness_commit, harness_version
from logs import get_logger, log_to_file
from models.base import StrictModel
from platforms import Platform


class RunCommandConventions(StrictModel):
    """What the `run` command says."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    resume_needs_submit_only: str = Field(
        "resume is rendered only with harness.submit_only: true",
        description="The error when resume is asked of a run that does not submit only",
    )


RUN_COMMAND_CONVENTIONS = RunCommandConventions()


logger = get_logger("cli")


def register(subparsers: Subparsers, name: str) -> None:
    run = subparsers.add_parser(
        name, help="render the stage scripts and task graph, and start ready nodes"
    )
    run.add_argument(
        "--config-file",
        required=True,
        type=Path,
        help="run config YAML (templates in config/)",
    )
    run.add_argument(
        "--platform",
        type=Platform,
        choices=list(Platform),
        default=None,
        help="override the config file's platform (and hostname detection)",
    )
    run.add_argument(
        "--root-dir",
        type=Path,
        default=None,
        help=(
            "override the run root (default: the config file's root_dir, else the "
            "harness checkout's parent directory)"
        ),
    )
    run.add_argument(
        "--application",
        action="extend",
        nargs="+",
        default=None,
        metavar="NAME",
        help=(
            "configured application(s) to run, or 'all' for every application in "
            "the config's applications: map (repeatable or space-separated, e.g. "
            "--application cece, --application 'monetio cece', or --application all); "
            "default: the config's selected_applications, else every application"
        ),
    )
    run.add_argument(
        "--toolchain",
        action="extend",
        nargs="+",
        default=None,
        metavar="NAME",
        help=(
            "toolchain(s) of the config's toolchains: map to build and run with, "
            "or 'all' (repeatable or space-separated); each is its own set of "
            "scripts, checkouts and results under <root_dir>/<NAME>. Required when "
            "the config names several; an error when it names none"
        ),
    )
    run.add_argument(
        "--build",
        action="extend",
        nargs="+",
        default=None,
        metavar="NAME",
        help=(
            "build variant(s) of the applications' builds: maps to build and "
            "test, or 'all' (repeatable or space-separated); default every "
            "variant. An application without builds: has its one build either way"
        ),
    )
    run.add_argument(
        "--session",
        action="append",
        default=None,
        metavar="NAME",
        help=(
            "run only this configured session (repeatable); default: every "
            "entry of the config's sessions: map"
        ),
    )
    run.add_argument(
        "--stage",
        action="append",
        type=Stage,
        choices=list(Stage),
        default=None,
        metavar="STAGE",
        help=(
            "run only this stage (repeatable, executed in canonical order); "
            f"one of {', '.join(stage.value for stage in Stage)}. test runs an "
            "application's own tests against its build, where its tests are "
            "enabled; resume (the evaluation of a submit-only session, which "
            "`watch` runs) is rendered by default beside harness. "
            "Default: the config's selected_stages, else every stage but resume"
        ),
    )
    run.add_argument(
        "-o",
        "--override",
        action="extend",
        nargs="+",
        default=[],
        metavar="KEY:PATH=VALUE",
        help=(
            "override a run-config value before validation (repeatable; several "
            "per flag), e.g. harness:suite_config=ex3-suite.yaml "
            "applications:cece:ref=develop slurm:qos=batch; values are YAML "
            "scalars (true/false, null, [a, b])"
        ),
    )
    run.add_argument(
        "--dry-run",
        action="store_true",
        help="write every script and graph.json under <root_dir> and stop: nothing executes",
    )
    run.add_argument(
        "--watch",
        action="store_true",
        help=(
            "after starting the initial ready wave, watch this root as "
            "`ufs-chem-assay watch` does with its defaults until every node settles; "
            "skipped under --dry-run"
        ),
    )


def _refuse_driver_stages_with_builds(
    config: RunConfig, applications: list[Application], stages: list[Stage]
) -> None:
    """A driver session runs against one build, and a run config cannot yet
    say which variant: an application with builds: takes no driver stage."""
    driver = [s for s in (Stage.DATA, Stage.HARNESS, Stage.RESUME) if s in stages]
    for app in applications:
        variants = config.applications[app.name].builds
        if variants and any(stage in app.stages for stage in driver):
            raise ValueError(
                f"applications.{app.name} has builds: ({', '.join(variants)}), and "
                "the data and harness stages run a driver against one build, which "
                "a run config cannot name yet: run the source, build and test "
                "stages (--stage source --stage build --stage test)"
            )


def handler(args: argparse.Namespace) -> int:
    # The transcript, opened once the root is known, lasts until run returns.
    with ExitStack() as transcript:
        return _run(args, transcript)


def _start_facts(config_file: Path) -> list[str]:
    """What the transcript opens with: where and what ran (the file and each
    one it extends), and the library paths the shell handed the harness
    (after the bootstrap's module reset)."""
    _, files = load_extended(config_file)  # it loaded once already
    sources = [f"config {files[0]}", *(f"extends {path}" for path in files[1:])]
    return [
        (
            f"assay-run on {socket.gethostname()}: harness {harness_version()} "
            f"{harness_commit() or 'unknown'}"
        ),
        "; ".join(sources),
        (
            f"LD_LIBRARY_PATH=[{os.environ.get('LD_LIBRARY_PATH', '')}] "
            f"PYTHONPATH=[{os.environ.get('PYTHONPATH', '')}]"
        ),
    ]


def _disabled_test_apps(
    builds: list[RunConfig],
    applications: list[Application],
    stages: list[Stage],
    build_names: list[str] | None,
) -> list[str]:
    if Stage.TEST not in stages:
        return []
    return [
        app.name
        for build in builds
        for app in applications
        if Stage.TEST in app.stages
        for variant in build_configs(build, app, build_names)
        if not tests_enabled(variant, app)
    ]


def _check_live_root(config: RunConfig) -> tuple[TaskGraph | None, bool]:
    """Live-root guard: refuse to overwrite scripts or graph.json (even under
    --dry-run) while a previous non-dry-run graph still has running nodes."""
    try:
        existing = read_graph(config.root_dir)
    except ValueError as exc:
        logger.error("%s", exc)
        return None, False
    if existing is not None and not existing.dry_run:
        try:
            existing_config = load_effective(config.root_dir)
        except ValueError:
            existing_config = config
        try:
            running = live_running_nodes(config.root_dir, existing_config, existing)
        except (KeyError, ValueError):
            running = [n.id for n in existing.nodes.values() if n.state is NodeState.RUNNING]
        if running:
            logger.error(
                "cannot start a new run under %s: active node(s) still running: %s "
                "(run `ufs-chem-assay watch --root-dir=%s` to follow them or "
                "`ufs-chem-assay cancel --root-dir=%s` to stop them)",
                config.root_dir,
                ", ".join(running),
                config.root_dir,
                config.root_dir,
            )
            return None, False
    return existing, True


def _log_run_start(
    args: argparse.Namespace,
    config: RunConfig,
    applications: list[Application],
    sessions: list[ResolvedSession],
    stages: list[Stage],
    toolchains: list[str],
    disabled_test_apps: list[str],
) -> None:
    for fact in _start_facts(args.config_file):
        logger.info("%s", fact)
    logger.info(
        "run %s: platform %s / runtime %s; root %s; applications: %s; sessions: %s; stages: %s%s",
        config.layout.run_id,
        config.platform.value,
        config.runtime.value,
        config.root_dir,
        ", ".join(app.name for app in applications),
        ", ".join(session.name or "(nameless)" for session in sessions),
        ", ".join(stage.value for stage in stages),
        f"; toolchains: {', '.join(toolchains)}" if toolchains else "",
    )
    if args.override:
        logger.info("overrides: %s", " ".join(args.override))
    render = list(stages)
    if Stage.HARNESS in render and Stage.RESUME not in render:
        render.append(Stage.RESUME)
    for app in applications:
        skipped = [stage.value for stage in render if stage not in app.stages]
        if skipped:
            logger.info("%s takes no part in the %s stage(s)", app.name, ", ".join(skipped))
    for app_name in disabled_test_apps:
        logger.info(
            "tests disabled for %s (applications.%s.tests.enabled): no test stage",
            app_name,
            app_name,
        )


def _execute_graph(
    args: argparse.Namespace, config: RunConfig, graph: TaskGraph, graph_file: Path
) -> int:
    if args.dry_run:
        logger.info(
            "dry run: wrote %s node(s) to %s; nothing executed",
            len(graph.nodes),
            graph_file,
        )
        if args.watch:
            logger.info("run: dry run, watch skipped")
        return 0

    tick_graph(config.root_dir, config, graph, start=True)
    started = [node.id for node in graph.nodes.values() if node.state is NodeState.RUNNING]
    if started:
        logger.info("started %s node(s): %s", len(started), ", ".join(started))

    if args.watch:
        watch_status = watch_root(config.root_dir)
        logger.info("run: watch exit %s", watch_status)
        return watch_status

    if any(node.state in (NodeState.PENDING, NodeState.RUNNING) for node in graph.nodes.values()):
        logger.info(
            "run: started initial ready node(s); run `ufs-chem-assay watch` "
            "to drive remaining stages"
        )
        return 0

    return 0 if all(node.state is NodeState.PASSED for node in graph.nodes.values()) else 1


def _run(args: argparse.Namespace, transcript: ExitStack) -> int:
    try:
        config = RunConfig.from_yaml(
            args.config_file,
            platform=args.platform,
            root_dir=args.root_dir,
            overrides=args.override,
            resolve_application=get_application,
        )
        # The run's id, first: everything it writes goes under its own
        # <root>/runs/<id>/, and the stage scripts are rendered with it.
        config = config.model_copy(update={"run_id": str(ULID())})
        applications = selected_applications(config, args.application)
        sessions = selected_sessions(config, args.session)
        stages = selected_stages(args.stage, config.selected_stages)
        # One build per selected toolchain; the config itself without any.
        builds = toolchain_configs(config, args.toolchain)
        selected_builds = check_builds(config, applications, args.build)
        if Stage.RESUME in stages and not all(session.harness.submit_only for session in sessions):
            raise ValueError(RUN_COMMAND_CONVENTIONS.resume_needs_submit_only)
        _refuse_driver_stages_with_builds(config, applications, stages)
        # The test stage is an error for an application with no test suite
        # to enable: ask every variant that will be rendered, before any is.
        disabled_test_apps = _disabled_test_apps(builds, applications, stages, args.build)
    except ValueError as exc:
        logger.error("%s", exc)
        return 1

    existing, root_idle = _check_live_root(config)
    if not root_idle:
        return 1

    toolchains = [build.toolchain for build in builds if build.toolchain is not None]
    layout = config.layout
    scripts_dir = layout.scripts_dir

    # A bad root_dir: say so instead of tracing back from mkdir.
    try:
        scripts_dir.mkdir(parents=True, exist_ok=True)
        layout.logs_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.error(
            "cannot create root_dir %s: %s (edit root_dir in the run config or pass --root-dir)",
            config.root_dir,
            exc.strerror,
        )
        return 1
    transcript.enter_context(log_to_file(layout.transcript))
    _log_run_start(args, config, applications, sessions, stages, toolchains, disabled_test_apps)

    # The effective configuration — the file plus every override, as
    # validated, and the toolchains this run selected — beside the scripts
    # it produced: re-runs the same run with no override list, and `watch`
    # and `report` read it for the sessions' and the tests' roots.
    effective = layout.effective_config
    config.model_copy(
        update={
            "selected_toolchains": toolchains,
            "selected_builds": selected_builds,
            "selected_applications": [app.name for app in applications],
            "selected_stages": stages,
        }
    ).to_yaml(effective)
    logger.info("wrote %s", effective)

    try:
        graph = build_task_graph(
            config,
            builds,
            applications,
            sessions,
            stages,
            args.build,
            scripts_dir,
            run_id=layout.run_id,
            dry_run=args.dry_run,
            previous=existing,
        )
    except ValueError as exc:  # a resume-only run with nothing to resume
        logger.error("%s", exc)
        return 1
    try:
        graph.root_id = root_record(config.root_dir, config.platform).root_id
    except ValueError as exc:
        logger.error("%s", exc)
        return 1
    graph_file = write_graph(config.root_dir, graph)
    return _execute_graph(args, config, graph, graph_file)
