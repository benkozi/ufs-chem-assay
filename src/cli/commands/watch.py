"""`ufs-chem-assay watch`: drive the persisted DAG task graph (`<root_dir>/graph.json`)
until every selected target node reaches a terminal state, then log the run report."""

from __future__ import annotations

import argparse
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ConfigDict, Field

from applications.registry import get_application
from cli.commands import Subparsers
from cli.graph import (
    NodeRole,
    NodeState,
    TaskGraph,
    read_graph,
    target_closure,
)
from cli.run_config import IDENTITY_CONVENTIONS, RunConfig
from cli.run_report import (
    RunReport,
    SessionSummary,
    TestsSummary,
    render,
    summarize_session,
    summarize_tests,
)
from cli.scheduler import has_local_worker_here, tick_graph
from cli.selectors import (
    check_builds,
    selected_applications,
    selected_sessions,
    toolchain_configs,
)
from cli.sessions import (
    all_nodes,
    harness_node,
    lane_outcomes,
    lane_test_run_dir,
    load_effective,
    session_log,
    session_root,
    stage_summaries,
)
from logs import as_command, get_logger
from models.base import StrictModel


class WatchCommandConventions(StrictModel):
    """How often `watch` looks."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    local_poll_s: float = Field(
        0.5,
        description="Seconds between looks at a local run's workers",
    )
    default_local_interval_s: int = Field(
        5,
        description=(
            "Seconds between status reports of a local run, unless told otherwise"
        ),
    )
    active_states: frozenset[NodeState] = Field(
        frozenset({NodeState.PENDING, NodeState.RUNNING}),
        description="The node states of a run still going",
    )


WATCH_COMMAND_CONVENTIONS = WatchCommandConventions()


logger = get_logger("cli")


def register(subparsers: Subparsers, name: str) -> None:
    watch_parser = subparsers.add_parser(
        name,
        help=(
            "drive the task graph (<root_dir>/graph.json) written by `run`: reap "
            "finished local workers, poll Slurm once per cluster, start ready "
            "downstream nodes within concurrency caps, and log the run report "
            "once every targeted node settles"
        ),
    )
    watch_parser.add_argument(
        "--root-dir",
        type=Path,
        default=None,
        help="the run root `run` used (default: the harness checkout's parent directory)",
    )
    watch_parser.add_argument(
        "--application",
        action="append",
        default=None,
        metavar="NAME",
        help="watch only this configured application (repeatable)",
    )
    watch_parser.add_argument(
        "--session",
        action="append",
        default=None,
        metavar="NAME",
        help="watch only this configured session (repeatable)",
    )
    watch_parser.add_argument(
        "--toolchain",
        action="extend",
        nargs="+",
        default=None,
        metavar="NAME",
        help=(
            "watch only these toolchains' nodes, or 'all' "
            "(default: every toolchain in the graph)"
        ),
    )
    watch_parser.add_argument(
        "--build",
        action="extend",
        nargs="+",
        default=None,
        metavar="NAME",
        help=(
            "watch only these build variants' nodes, or 'all' "
            "(default: every variant in the graph)"
        ),
    )
    watch_parser.add_argument(
        "--only",
        choices=("sessions", "tests"),
        default=None,
        help=(
            "watch only the sessions (plus their upstream prerequisites), or only "
            "the applications' own test jobs (plus their upstream prerequisites)"
        ),
    )
    watch_parser.add_argument(
        "--interval",
        type=int,
        default=None,
        metavar="S",
        help=(
            "seconds between polls (default: the config's slurm.poll_s, "
            f"else {WATCH_COMMAND_CONVENTIONS.default_local_interval_s})"
        ),
    )
    watch_parser.add_argument(
        "--once",
        action="store_true",
        help="reconcile active nodes and log status once, without starting new nodes, and exit 0",
    )


def watch_root(root_dir: Path) -> int:
    """`watch` with its defaults over one root, under its own command tag:
    what `run --watch` calls after starting the initial ready wave."""
    parser = argparse.ArgumentParser(prog="watch")
    register(parser.add_subparsers(), "watch")
    args = parser.parse_args(["watch", f"--root-dir={root_dir}"])
    with as_command("watch"):
        return handler(args)


def _select_targets(
    config: RunConfig, graph: TaskGraph, args: argparse.Namespace
) -> set[str]:
    applications = selected_applications(config, args.application)
    builds = toolchain_configs(config, args.toolchain)
    selected_builds = check_builds(config, applications, args.build)
    sessions = (
        selected_sessions(config, args.session) if args.session is not None else None
    )

    filtered = any(
        value is not None
        for value in (
            args.application,
            args.toolchain,
            args.build,
            args.session,
            args.only,
        )
    )
    if not filtered:
        targets = set(graph.nodes)
    else:
        app_names = (
            {app.name for app in applications} if args.application is not None else None
        )
        tc_names = {b.toolchain for b in builds} if args.toolchain is not None else None
        build_names = (
            set(selected_builds) if args.build is not None and selected_builds else None
        )
        session_names = {s.name for s in sessions} if sessions is not None else None
        matched: set[str] = set()
        for node_id, node in graph.nodes.items():
            if app_names is not None and node.application not in app_names:
                continue
            if tc_names is not None and node.toolchain not in tc_names:
                continue
            if build_names is not None and node.build not in build_names:
                continue
            if session_names is not None and node.session not in session_names:
                continue
            if args.only == "tests" and node.role is not NodeRole.TEST:
                continue
            if args.only == "sessions" and node.role not in (
                NodeRole.HARNESS,
                NodeRole.RESUME,
            ):
                continue
            matched.add(node_id)
        targets = target_closure(graph, matched)

    if not targets:
        raise ValueError("nothing to watch: no task-graph nodes match the selection")
    return targets


def _status_summary(graph: TaskGraph, targets: set[str]) -> str:
    counts = Counter(graph.nodes[node_id].state for node_id in targets)
    return (
        f"watch: {counts[NodeState.PENDING]} pending, "
        f"{counts[NodeState.RUNNING]} running, "
        f"{counts[NodeState.PASSED]} passed, "
        f"{counts[NodeState.FAILED]} failed, "
        f"{counts[NodeState.BLOCKED]} blocked"
    )


def _any_local_exit_ready(graph: TaskGraph) -> bool:
    return any(
        node.state is NodeState.RUNNING
        and node.exit_file is not None
        and node.exit_file.is_file()
        for node in graph.nodes.values()
    )


def _wait_tick(interval: int, graph: TaskGraph) -> None:
    if not has_local_worker_here(graph):
        time.sleep(interval)
        return
    remaining = float(interval)
    while remaining > 0:
        if _any_local_exit_ready(graph):
            return
        step = min(WATCH_COMMAND_CONVENTIONS.local_poll_s, remaining)
        time.sleep(step)
        remaining -= step


def _build_report(
    root_dir: Path, config: RunConfig, graph: TaskGraph, targets: set[str]
) -> RunReport:
    nodes = all_nodes(graph)
    target_nodes = [node for node_id, node in graph.nodes.items() if node_id in targets]

    session_summaries: list[SessionSummary] = []
    seen_sessions: set[tuple[str | None, str, str | None]] = set()
    test_summaries: list[TestsSummary] = []
    seen_tests: set[tuple[str | None, str, str | None]] = set()
    lanes: list[tuple[str | None, str, str | None]] = []
    seen_lanes: set[tuple[str | None, str, str | None]] = set()

    for node in target_nodes:
        if node.application is None:
            continue
        tc_config = (
            config.for_toolchain(node.toolchain)
            if node.toolchain is not None
            else config
        )
        app = get_application(node.application)
        lane_key = (node.toolchain, node.application, node.build)
        if lane_key not in seen_lanes:
            seen_lanes.add(lane_key)
            lanes.append(lane_key)

        if node.role in (NodeRole.HARNESS, NodeRole.RESUME):
            sess_key = (node.toolchain, node.application, node.session)
            if sess_key not in seen_sessions:
                seen_sessions.add(sess_key)
                resolved = next(
                    s for s in tc_config.resolved_sessions() if s.name == node.session
                )
                sroot = session_root(tc_config, app, resolved, graph)
                session_summaries.append(
                    summarize_session(
                        sroot,
                        application=node.application,
                        session=node.session,
                        toolchain=node.toolchain,
                        log=session_log(
                            graph, node.toolchain, node.application, node.session
                        ),
                        node=harness_node(
                            graph, node.toolchain, node.application, node.session
                        ),
                        all_nodes=nodes,
                    )
                )
        elif node.role is NodeRole.TEST:
            test_key = (node.toolchain, node.application, node.build)
            if test_key not in seen_tests:
                seen_tests.add(test_key)
                variant = tc_config.for_build(app.name, node.build)
                lane = lane_outcomes(
                    graph, node.toolchain, node.application, node.build
                )
                test_summaries.append(
                    summarize_tests(
                        variant.tests_root(app),
                        run_dir=lane_test_run_dir(
                            root_dir,
                            graph,
                            node.toolchain,
                            node.application,
                            node.build,
                        ),
                        application=node.application,
                        toolchain=node.toolchain,
                        build=node.build,
                        lane=lane,
                        all_nodes=nodes,
                    )
                )

    return RunReport(
        root_dir=root_dir,
        generated_at=datetime.now(UTC),
        sessions=session_summaries,
        tests=test_summaries,
        stages=stage_summaries(graph, lanes, target_ids=targets),
    )


def handler(args: argparse.Namespace) -> int:
    """Drive the task graph under `--root-dir` until every targeted node reaches
    a terminal state, then render the run report."""
    root_dir = args.root_dir or IDENTITY_CONVENTIONS.harness_root.parent
    try:
        graph = read_graph(root_dir)
        if graph is None:
            raise ValueError(
                f"{root_dir}: no task graph (graph.json); "
                "run `ufs-chem-assay run` first"
            )
        config = load_effective(root_dir)
        if graph.dry_run:
            raise ValueError(
                f"{root_dir}: task graph was written with --dry-run; "
                "re-run without --dry-run to execute"
            )
        targets = _select_targets(config, graph, args)
    except ValueError as exc:
        logger.error("%s", exc)
        return 1

    interval = args.interval
    if interval is None:
        interval = (
            config.slurm.poll_s
            if config.slurm is not None
            else WATCH_COMMAND_CONVENTIONS.default_local_interval_s
        )
    elif interval <= 0:
        logger.error(
            "--interval must be a positive number of seconds; got %s", interval
        )
        return 1

    logger.info(
        "watching %s node(s) under %s every %ss", len(targets), root_dir, interval
    )
    try:
        while True:
            tick_graph(root_dir, config, graph, target_ids=targets, start=not args.once)
            logger.info("%s", _status_summary(graph, targets))
            if args.once:
                return 0
            if not any(
                graph.nodes[node_id].state in WATCH_COMMAND_CONVENTIONS.active_states
                for node_id in targets
            ):
                break
            _wait_tick(interval, graph)
    except KeyboardInterrupt:
        logger.info(
            "interrupted; in-flight local workers and Slurm jobs continue — "
            "run `ufs-chem-assay watch` to resume or "
            "`ufs-chem-assay cancel --root-dir=%s` to stop them",
            root_dir,
        )
        return 130

    run_report = _build_report(root_dir, config, graph, targets)
    for line in render(run_report):
        logger.info("%s", line)
    all_passed = all(
        graph.nodes[node_id].state is NodeState.PASSED for node_id in targets
    )
    return 0 if all_passed and run_report.ok else 1
