"""`ufs-chem-assay cancel`: cancel what is still running — a task-graph root's
live Slurm jobs and same-host local workers (`--root-dir`), a session's driver
jobs (`--output-root`), or an application's own test job (`--test-run`, the
test run's directory)."""

from __future__ import annotations

import argparse
from pathlib import Path

import apptests
from cli.commands import Subparsers
from cli.graph import read_graph
from cli.scheduler import cancel_graph
from cli.sessions import load_effective
from jobs import cancel_jobs, read_ledger
from logs import get_logger

logger = get_logger("cli")


def register(subparsers: Subparsers, name: str) -> None:
    cancel_parser = subparsers.add_parser(
        name,
        help=(
            "cancel what is still running: a run root's task graph (--root-dir), "
            "a session's driver jobs (--output-root, its jobs.yaml), or an "
            "application's own test job (--test-run, the test run's directory)"
        ),
    )
    roots = cancel_parser.add_mutually_exclusive_group(required=True)
    roots.add_argument(
        "--root-dir",
        type=Path,
        default=None,
        help="the run root holding graph.json (cancels live Slurm jobs and same-host local workers)",
    )
    roots.add_argument(
        "--output-root",
        type=Path,
        default=None,
        help="the session's output root (the directory holding jobs.yaml)",
    )
    roots.add_argument(
        "--test-run",
        type=Path,
        default=None,
        metavar="DIR",
        help=(
            "a test run's directory (runs/<run id>/tests/…/<test run id>/, the "
            "directory holding its tests.yaml)"
        ),
    )
    cancel_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="name the jobs/workers that would be cancelled; cancel nothing",
    )


def _cancel_root(root_dir: Path, *, dry_run: bool) -> int:
    resolved = root_dir.resolve()
    try:
        graph = read_graph(resolved)
        if graph is None:
            logger.info("%s: no task graph; nothing to cancel", resolved)
            return 0
        config = load_effective(resolved, graph.run_id)
    except ValueError as exc:
        logger.info("%s; nothing to cancel", exc)
        return 0
    slurm_ids, local_ids = cancel_graph(resolved, config, graph, dry_run=dry_run)
    if not slurm_ids and not local_ids:
        logger.info("%s: nothing running; nothing to cancel", resolved)
        return 0
    verb = "dry run: would cancel" if dry_run else "cancelled"
    if slurm_ids:
        logger.info(
            "%s %s Slurm job(s): %s", verb, len(slurm_ids), ", ".join(slurm_ids)
        )
    if local_ids:
        logger.info(
            "%s %s local worker(s): %s", verb, len(local_ids), ", ".join(local_ids)
        )
    return 0


def handler(args: argparse.Namespace) -> int:
    """Cancel a run root's active task-graph work, a session's jobs, or a tests
    root's job; a root with no graph/ledger or nothing running is a no-op."""
    if args.root_dir is not None:
        return _cancel_root(args.root_dir, dry_run=args.dry_run)
    if args.test_run is not None:
        output_root = args.test_run.resolve()
        try:
            live = apptests.cancel(output_root, dry_run=args.dry_run)
        except ValueError as exc:  # a tests.yaml that is not a test ledger
            logger.info("%s; nothing to cancel", exc)
            return 0
    else:
        output_root = args.output_root.resolve()
        try:
            ledger = read_ledger(output_root)
        except ValueError as exc:
            logger.info("%s; nothing to cancel", exc)
            return 0
        live = cancel_jobs(ledger, dry_run=args.dry_run)
    if not live:
        logger.info("%s: no job in the queue; nothing to cancel", output_root)
    elif args.dry_run:
        logger.info("dry run: would cancel %s job(s): %s", len(live), ", ".join(live))
    else:
        logger.info("cancelled %s job(s): %s", len(live), ", ".join(live))
    return 0
