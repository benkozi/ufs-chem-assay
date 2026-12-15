"""`ufs-chem-assay clean --config-file FILE`: remove old graph runs'
evidence from the root once the output store holds it (cli/clean.py says
what is kept and why). It plans by default and removes only with --apply;
the plan and the removal log the same lines."""

from __future__ import annotations

import argparse
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import ConfigDict, Field

from applications.registry import get_application
from cli import clean
from cli.commands import Subparsers
from cli.graph import NodeState, TaskGraph, read_graph, read_run_graph
from cli.run_config import RunConfig
from cli.scheduler import live_running_nodes
from cli.selectors import build_configs, selected_applications, toolchain_configs
from cli.sessions import load_effective
from logs import get_logger
from models.base import StrictModel
from models.conventions import CONVENTIONS
from settings import Settings
from transfer import store
from transfer.payload import build_roots, human_size


class CleanCommandConventions(StrictModel):
    """The choices of the `clean` command."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    working_state: tuple[str, ...] = Field(
        ("checkout", "build"),
        description=(
            "The working state `clean --working-state` may remove: a checkout, a build"
        ),
    )


CLEAN_COMMAND_CONVENTIONS = CleanCommandConventions()


logger = get_logger("cli")


def register(subparsers: Subparsers, name: str) -> None:
    command = subparsers.add_parser(
        name,
        help="remove old runs' evidence that the output store holds (a plan unless --apply)",
    )
    command.add_argument(
        "--config-file",
        type=Path,
        required=True,
        help="the run config whose root_dir is cleaned and whose outputs.store is checked",
    )
    command.add_argument(
        "--keep",
        type=int,
        default=None,
        metavar="N",
        help="select every graph run but the newest N (by graph run id)",
    )
    command.add_argument(
        "--older-than",
        default=None,
        metavar="AGE",
        help="select graph runs started more than AGE ago (14d, 36h); with --keep, both must select",
    )
    command.add_argument(
        "--apply",
        action="store_true",
        help="remove what the plan lists; without it nothing is removed",
    )
    command.add_argument(
        "--unmirrored",
        action="store_true",
        help=(
            "remove selected runs without checking the output store holds them "
            "(required when transfer.s3 is not enabled)"
        ),
    )
    command.add_argument(
        "--working-state",
        action="append",
        choices=CLEAN_COMMAND_CONVENTIONS.working_state,
        default=None,
        help=(
            "also remove checkouts (with their deps/) or build trees of the "
            "selected applications, toolchains and builds; refused while the root is live"
        ),
    )
    command.add_argument(
        "--application",
        action="append",
        default=None,
        help="--working-state: only these applications (default: the config's selection)",
    )
    command.add_argument(
        "--toolchain",
        action="append",
        default=None,
        help="--working-state: only these toolchains (default: the config's selection)",
    )
    command.add_argument(
        "--build",
        action="append",
        default=None,
        help="--working-state: only these build variants (default: every one selected)",
    )


def _usage_problem(args: argparse.Namespace) -> str | None:
    if args.keep is not None and args.keep < 1:
        return "--keep must be at least 1: the current run always stays"
    if args.working_state is None and (
        args.application or args.toolchain or args.build
    ):
        return "--application, --toolchain and --build narrow --working-state"
    if args.keep is None and args.older_than is None and args.working_state is None:
        return "nothing to clean: pass --keep, --older-than or --working-state"
    return None


class _Plan:
    """What the command removes and keeps, and whether it must exit 1."""

    def __init__(self, root: Path, apply: bool) -> None:
        self.root = root.resolve()
        self.apply = apply
        self.removed = 0
        self.freed = 0
        self.held_back = 0
        self.failed = False

    def remove(self, path: Path) -> None:
        size = clean.size_of(path)
        line = f"{self._shown(path)} ({human_size(size)})"
        if self.apply:
            try:
                clean.remove(path)
            except OSError as exc:
                logger.error("clean: cannot remove %s: %s", line, exc.strerror or exc)
                self.failed = True
                return
            logger.info("clean: removed %s", line)
        else:
            logger.info("clean: would remove %s", line)
        self.removed += 1
        self.freed += size

    def keep(self, path: Path, reason: str, *, unsafe: bool) -> None:
        self.held_back += 1
        what = self._shown(path)
        if unsafe:
            logger.warning("clean: kept %s: %s", what, reason)
            self.failed = True
        else:
            logger.info("clean: kept %s: %s", what, reason)

    def _shown(self, path: Path) -> Path:
        """`path` relative to the root, whichever path to the root it was
        given by."""
        return path.resolve().relative_to(self.root)

    def close(self, *, runs: int, selected: int) -> int:
        """Log the summary: what went, how many runs the root holds, how many
        --keep/--older-than selected and how many of those were held back."""
        verb = "removed" if self.apply else "would remove"
        logger.info(
            "clean: %s %s path(s), %s; %s run(s) in the root, %s selected, %s held back%s",
            verb,
            self.removed,
            human_size(self.freed),
            runs,
            selected,
            self.held_back,
            "" if self.apply else "; nothing removed without --apply",
        )
        return 1 if self.failed else 0


def _current(root: Path, config: RunConfig) -> tuple[TaskGraph | None, str | None]:
    """The current graph and why it is live (reconciled as `run` does)."""
    graph = read_graph(root)
    if graph is None or graph.dry_run:
        return graph, None
    try:
        effective = load_effective(root)
    except ValueError:
        effective = config
    try:
        running = live_running_nodes(root, effective, graph)
    except (KeyError, ValueError):
        running = [n.id for n in graph.nodes.values() if n.state is NodeState.RUNNING]
    return graph, clean.current_graph_live(graph, running)


def _liveness(root: Path, run_ids: list[str]) -> tuple[dict[str, str], dict[str, str]]:
    """(why each live run is live, why each unreadable run is unreadable),
    over `run_ids`, with one squeue per cluster for all their jobs."""
    live: dict[str, str] = {}
    unreadable: dict[str, str] = {}
    jobs: dict[str, list[tuple[str, str | None]]] = {}
    for run_id in run_ids:
        found = clean.run_liveness(root / CONVENTIONS.runs_dirname / run_id)
        if found.reason is not None:
            live[run_id] = found.reason
        if found.unreadable is not None:
            unreadable[run_id] = found.unreadable
        jobs[run_id] = found.jobs
    states = clean.queued(job for run_jobs in jobs.values() for job in run_jobs)
    for run_id, run_jobs in jobs.items():
        waiting = [job_id for job_id, _ in run_jobs if job_id in states]
        if waiting and run_id not in live:
            live[run_id] = f"job(s) still in the queue: {', '.join(waiting)}"
    return live, unreadable


def _gaps(
    root: Path,
    config: RunConfig,
    candidates: list[str],
    unmirrored: bool,
) -> dict[str, tuple[str, bool]]:
    """Why each candidate is not safely in the store (all unsafe)."""
    gaps: dict[str, tuple[str, bool]] = {}
    graphs: dict[str, TaskGraph] = {}
    for run_id in candidates:
        try:
            graph = read_run_graph(root, run_id)
        except ValueError as exc:
            gaps[run_id] = (str(exc), True)
            continue
        if graph is None:
            gaps[run_id] = ("it holds no graph.json", True)
        else:
            graphs[run_id] = graph
    if unmirrored or not graphs:
        return gaps
    where = Settings(output_store=config.outputs.store).output_store
    try:
        store.reachable(where)
    except ConnectionError as exc:
        return gaps | {
            run_id: (f"the store is unreachable: {exc}", True) for run_id in graphs
        }
    roots = build_roots(root, list(config.toolchains))
    for run_id, graph in graphs.items():
        gap = clean.mirror_gap(
            root, graph, roots, where, profile=config.transfer.s3.profile
        )
        if gap is not None:
            gaps[run_id] = (gap, True)
    return gaps


def _working_state(
    args: argparse.Namespace, config: RunConfig, root: Path
) -> list[Path]:
    """The checkouts or build trees --working-state names, inside the root."""
    found: list[Path] = []
    for build in toolchain_configs(config, args.toolchain):
        for app in selected_applications(build, args.application):
            for variant in build_configs(build, app, args.build):
                checkout = variant.checkout_dir(app)
                if "checkout" in args.working_state:
                    found.append(checkout)
                if "build" in args.working_state:
                    found.append(
                        checkout / variant.applications[app.name].build_dirname
                    )
    within = root.resolve()
    own = [
        within / CONVENTIONS.root_record,
        within / CONVENTIONS.task_graph,
        within / CONVENTIONS.runs_dirname,
        *(
            variant.tests_root(app).resolve()
            for build in toolchain_configs(config, None)
            for app in selected_applications(build, None)
            for variant in build_configs(build, app, None)
        ),
    ]
    resolved: list[Path] = []
    for path in found:
        target = path.resolve()
        if not target.is_relative_to(within):
            raise ValueError(f"{path} is outside the root {root}: never removed")
        if any(state.is_relative_to(target) for state in own):
            raise ValueError(
                f"{path} is or holds the root's own state (root.yaml, "
                "graph.json, runs/ or a tests root): never removed"
            )
        resolved.append(target)
    present = [path for path in dict.fromkeys(resolved) if path.exists()]
    # A checkout removed takes its build trees with it.
    return [
        p for p in present if not any(p != q and p.is_relative_to(q) for q in present)
    ]


def handler(args: argparse.Namespace) -> int:
    problem = _usage_problem(args)
    older_than: timedelta | None = None
    if problem is None and args.older_than is not None:
        try:
            older_than = clean.parse_age(args.older_than)
        except ValueError as exc:
            problem = f"--older-than: {exc}"
    if problem is not None:
        logger.error("clean: %s", problem)
        return 1
    try:
        config = RunConfig.from_yaml(
            args.config_file, resolve_application=get_application
        )
        root = config.root_dir
        graph, current_live = _current(root, config)
        everything = clean.graph_runs(root)
        candidates = clean.selected_runs(
            everything, keep=args.keep, older_than=older_than, now=datetime.now(UTC)
        )
        working = _working_state(args, config, root) if args.working_state else []
    except ValueError as exc:
        logger.error("clean: %s", exc)
        return 1
    if candidates and not args.unmirrored and not config.transfer.s3.enabled:
        logger.error(
            "clean: transfer.s3 is not enabled, so the output store cannot say "
            "which runs it holds: enable it and `transfer` first, or pass --unmirrored"
        )
        return 1

    current = None if graph is None else graph.run_id
    scanned = everything if args.working_state else candidates
    live, unreadable = _liveness(root, scanned)
    # A ledger that cannot be read leaves liveness unknown: as good as live.
    if args.working_state and (current_live or live or unreadable):
        why = (
            current_live
            or next((f"{k}: {v}" for k, v in live.items()), None)
            or next(f"unreadable: {k}: {v}" for k, v in unreadable.items())
        )
        logger.error("clean: --working-state refused while the root is live (%s)", why)
        return 1

    plan = _Plan(root, args.apply)
    if not args.apply:
        logger.info("clean: dry run (pass --apply to remove)")
    gaps = {run_id: (reason, True) for run_id, reason in unreadable.items()}
    if args.unmirrored and candidates:
        logger.info("clean: --unmirrored: the output store is not checked")
    kept = [r for r in everything if r not in candidates]
    # Runs carried over by a run that stays for good stay too: the store
    # need not hold them, so it is not asked.
    staying = set(kept) | set(live) | ({current} if current else set())
    carried = clean.carried_over(root, staying, candidates)
    pending = [
        r
        for r in candidates
        if r != current and r not in live and r not in gaps and r not in carried
    ]
    gaps |= _gaps(root, config, pending, args.unmirrored)
    for decision in clean.decide(
        root, candidates, current=current, kept=kept, live=live, gaps=gaps
    ):
        if decision.remove:
            plan.remove(decision.path)
        else:
            assert decision.reason is not None
            plan.keep(decision.path, decision.reason, unsafe=decision.unsafe)

    for path in working:
        plan.remove(path)
    return plan.close(runs=len(everything), selected=len(candidates))
