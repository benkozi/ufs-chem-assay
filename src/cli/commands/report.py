"""`ufs-chem-assay report`: the rollup of what a run's sessions left behind,
from the files alone (cli/run_report.py does the reading and the lines)."""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
from pathlib import Path

import yaml

from cli.commands import Subparsers
from cli.graph import read_graph
from cli.run_config import IDENTITY_CONVENTIONS
from cli.run_report import (
    RUN_REPORT_CONVENTIONS,
    RunReport,
    SessionSummary,
    StageSummary,
    TestsSummary,
    render,
    summarize_session,
    summarize_tests,
)
from cli.selectors import (
    check_builds,
    selected_applications,
    selected_sessions,
    toolchain_configs,
)
from cli.sessions import (
    all_nodes,
    configured_lanes,
    configured_sessions,
    configured_tests,
    harness_node,
    lane_outcomes,
    lane_test_run_dir,
    load_effective,
    run_graph,
    session_log,
    session_started,
    stage_summaries,
    tests_started,
)
from logs import as_command, get_logger, log_to_file
from models.conventions import CONVENTIONS
from transfer import read as transfers

logger = get_logger("cli")


def register(subparsers: Subparsers, name: str) -> None:
    report_parser = subparsers.add_parser(
        name,
        help=(
            "summarize what the last `run`'s sessions left behind (or one output "
            "root): one line per session, one block per issue with the reasons and "
            "the paths to open; files only, no Slurm; exit 1 when anything is wrong "
            "or not finished"
        ),
    )
    roots = report_parser.add_mutually_exclusive_group()
    roots.add_argument(
        "--root-dir",
        type=Path,
        default=None,
        help=(
            "the run root `run` used: its effective config names the sessions, its "
            "runs/<run id>/logs/ supply the details (default: the harness checkout's parent)"
        ),
    )
    report_parser.add_argument(
        "--run",
        default=None,
        metavar="GRAPH_RUN_ID",
        help=(
            "with --root-dir: report this graph run, from its own copy of its "
            "task graph and its effective config under runs/<id>/, instead of "
            "the current one (the run <root_dir>/graph.json names)"
        ),
    )
    roots.add_argument(
        "--output-root",
        type=Path,
        default=None,
        help=(
            "one session's output root instead (a downloaded one works): no "
            "effective config, no logs; excludes --application and --session"
        ),
    )
    report_parser.add_argument(
        "--application",
        action="append",
        default=None,
        metavar="NAME",
        help="report only this configured application (repeatable)",
    )
    report_parser.add_argument(
        "--session",
        action="append",
        default=None,
        metavar="NAME",
        help="report only this configured session (repeatable)",
    )
    report_parser.add_argument(
        "--toolchain",
        action="extend",
        nargs="+",
        default=None,
        metavar="NAME",
        help=(
            "with --root-dir: report only these toolchains' sessions and test "
            "runs, or 'all' (default: the ones the last `run` selected)"
        ),
    )
    report_parser.add_argument(
        "--build",
        action="extend",
        nargs="+",
        default=None,
        metavar="NAME",
        help=(
            "with --root-dir: report only these build variants' test runs, or 'all' "
            "(default: the ones the last `run` selected, else every variant)"
        ),
    )
    roots.add_argument(
        "--transfer",
        type=Path,
        default=None,
        metavar="PAYLOAD",
        help=(
            "report a transfer payload where it is, on another machine than the "
            "one that ran: the .zip `transfer` wrote (read in place) or the "
            "directory it unzips to. Its stages and test runs, each from the "
            "payload's own records and files; its sessions are in its report.txt"
        ),
    )
    report_parser.add_argument(
        "--against",
        type=Path,
        default=None,
        metavar="PAYLOAD",
        help=(
            "with --transfer: an earlier payload, to say what changed since it "
            "(refs, job sizes, commits, arguments, tests added, removed, with "
            "another result or a much different duration, measured values)"
        ),
    )
    report_parser.add_argument(
        "--capture",
        action="append",
        default=[],
        metavar="REGEX",
        help=(
            "also show the lines of any test's output that match (repeatable): "
            "tests.capture after the fact, read from the junit reports now; with "
            "--against, from the earlier payload's too"
        ),
    )
    report_parser.add_argument(
        "--only",
        choices=("sessions", "tests"),
        default=None,
        help=(
            "with --root-dir: report only the sessions, or only the applications' "
            "own test runs (default: both)"
        ),
    )
    report_parser.add_argument(
        "--tail",
        type=int,
        default=RUN_REPORT_CONVENTIONS.default_tail,
        metavar="N",
        help=(
            f"lines of a failed combination's .out to show, and failed tests of a "
            f"test run to name (default {RUN_REPORT_CONVENTIONS.default_tail}; 0: none)"
        ),
    )
    report_parser.add_argument(
        "--write",
        type=Path,
        default=None,
        metavar="PATH",
        help="also write the report as YAML to this path (nothing is written into a root)",
    )
    report_parser.add_argument(
        "--quiet",
        action="store_true",
        help="the session lines and the verdict only; no issue blocks",
    )


def handler(args: argparse.Namespace) -> int:
    """The run report: the sessions of the effective config under --root-dir
    (every configured one, submit-only or not; logs from the session's run
    under <root_dir>/runs/),
    or the one root --output-root names (application from its run.yaml, the
    directory name as the session, no logs). Exit 0 when every session is
    evaluated, exited 0 and has no issue; 1 otherwise."""
    if args.transfer is not None or args.against is not None:
        return _report_transfer(args)
    report = build_report(args)
    return 1 if report is None else _emit(report, args)


def build_report(args: argparse.Namespace) -> RunReport | None:
    """The run report `handler` renders for --root-dir or --output-root;
    None, logged, when the arguments or the root do not allow one."""
    tests: list[TestsSummary] = []
    summaries: list[SessionSummary] = []
    stages: list[StageSummary] = []
    if args.output_root is not None:
        if (
            args.application
            or args.session
            or args.only
            or args.toolchain
            or args.build
            or args.run
        ):
            logger.error(
                "--output-root takes one root; --application/--session/--only/"
                "--toolchain/--build/--run select from the effective config "
                "(use --root-dir)"
            )
            return None
        root = args.output_root.resolve()
        manifest = root / CONVENTIONS.run_manifest
        application = "unknown"
        if manifest.is_file():
            with open(manifest) as f:
                application = str(yaml.safe_load(f).get("application", application))
        logger.info("logs: none (output root given directly)")
        summaries = [
            summarize_session(
                root, application=application, session=root.name, tail=args.tail
            )
        ]
        root_dir = None
    else:
        root_dir = args.root_dir or IDENTITY_CONVENTIONS.harness_root.parent
        try:
            # The current run, or the one --run names (its graph first: it
            # says whether the root holds the run at all).
            graph = (
                read_graph(root_dir)
                if args.run is None
                else run_graph(root_dir, args.run)
            )
            config = load_effective(root_dir, args.run)
            applications = selected_applications(config, args.application)
            sessions = selected_sessions(config, args.session)
            builds = toolchain_configs(config, args.toolchain)
            check_builds(config, applications, args.build)
            nodes = all_nodes(graph)
            dry_run = graph.dry_run if graph is not None else False
            stages = stage_summaries(
                graph,
                [
                    lane
                    for build in builds
                    for lane in configured_lanes(build, applications, args.build)
                ],
                tail=args.tail,
            )
            # Only what a run started: not a session or test run whose stage
            # no run selected or recorded (cli/sessions.*_started).
            watched_tests = (
                []
                if args.only == "sessions"
                else [
                    t
                    for build in builds
                    for t in configured_tests(build, applications, args.build)
                    if tests_started(config, graph, t)
                ]
            )
        except ValueError as exc:
            logger.error("%s", exc)
            return None
        if args.only != "tests":
            summaries = [
                summarize_session(
                    w.root,
                    application=w.application,
                    session=w.session,
                    toolchain=w.toolchain,
                    log=session_log(graph, w.toolchain, w.application, w.session),
                    tail=args.tail,
                    node=harness_node(graph, w.toolchain, w.application, w.session),
                    all_nodes=nodes,
                )
                for build in builds
                for w in configured_sessions(
                    build, applications, sessions, config.layout.scripts_dir, graph
                )
                if session_started(config, graph, w)
            ]
        try:
            tests = [
                summarize_tests(
                    t.root,
                    run_dir=lane_test_run_dir(
                        root_dir, graph, t.toolchain, t.application, t.build
                    ),
                    application=t.application,
                    toolchain=t.toolchain,
                    build=t.build,
                    tail=args.tail,
                    lane=lane_outcomes(graph, t.toolchain, t.application, t.build),
                    all_nodes=nodes,
                    dry_run=dry_run,
                    capture=args.capture,
                )
                for t in watched_tests
            ]
        except ValueError as exc:  # a --capture that is not a pattern
            logger.error("%s", exc)
            return None
    return RunReport(
        root_dir=root_dir,
        generated_at=datetime.now(UTC),
        sessions=summaries,
        tests=tests,
        stages=stages,
    )


def _emit(report: RunReport, args: argparse.Namespace) -> int:
    for line in render(report, quiet=args.quiet):
        logger.info("%s", line)
    if args.write is not None:
        args.write.parent.mkdir(parents=True, exist_ok=True)
        with open(args.write, "w") as f:
            yaml.safe_dump(report.model_dump(mode="json"), f, sort_keys=False)
        logger.info("wrote %s", args.write)
    return 0 if report.ok else 1


def _report_transfer(args: argparse.Namespace) -> int:
    """`report --transfer <payload> [--against <payload>]`: the payload's
    stages and test runs from its own records, read where the payload is,
    then what changed since the earlier one. Exit status as for a root:
    the reported payload's."""
    if args.transfer is None:
        logger.error("--against compares with --transfer: name the payload to report")
        return 1
    if (
        args.application
        or args.session
        or args.only
        or args.toolchain
        or args.build
        or args.run
    ):
        logger.error(
            "--transfer reports the whole payload; --application/--session/--only/"
            "--toolchain/--build/--run select from a root's effective config "
            "(--root-dir)"
        )
        return 1
    try:
        with transfers.opened(args.transfer) as (transfer, label):
            report = transfers.report(
                transfer, label, args.transfer, tail=args.tail, capture=args.capture
            )
            if transfers.run_config(transfer).get("sessions"):
                logger.info(
                    "a transfer carries no output roots: its sessions are in its "
                    "own report (%s/%s)",
                    args.transfer,
                    transfers.TRANSFER_READ_CONVENTIONS.report,
                )
            status = _emit(report, args)
            if args.against is not None:
                with transfers.opened(args.against) as (earlier, _earlier_label):
                    for line in transfers.changes(
                        transfer,
                        earlier,
                        args.against,
                        tail=args.tail,
                        capture=args.capture,
                    ):
                        logger.info("%s", line)
    except ValueError as exc:
        logger.error("%s", exc)
        return 1
    return status


def report_to(root_dir: Path, path: Path, run_id: str) -> tuple[int, RunReport | None]:
    """`report` with its defaults over graph run `run_id` of one root, under
    its own command tag, its lines also written to `path`: what `transfer`
    writes as report.txt. Returns report's exit status and the report it
    rendered (None when it could not build one), for the run's manifest."""
    parser = argparse.ArgumentParser(prog="report")
    register(parser.add_subparsers(), "report")
    args = parser.parse_args(["report", f"--root-dir={root_dir}", f"--run={run_id}"])
    with as_command("report"), log_to_file(path):
        report = build_report(args)
        return (1 if report is None else _emit(report, args)), report
