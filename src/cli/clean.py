"""What `clean` removes from a root, and why it keeps what it keeps.

Old graph runs go whole, `runs/<graph run id>/` with its test runs and
driver sessions, once nothing argues for keeping them:

- the current run (the one <root_dir>/graph.json names) and any run whose
  nodes a kept run carries over always stay;
- a live run stays: a test run whose ledger is not evaluated, a session
  whose job ledger is not evaluated, or a job of either still in `squeue`;
- a run the output store does not hold stays: no key under
  `runs/<graph run id>/` carries the digest of its current files (computed
  as `transfer` computes it), or a session's zip is not listed under the
  run there. `--unmirrored` skips that check. An unreachable store, or a
  listing that fails, keeps the run.

The root's own state (`root.yaml`, `graph.json`, every `benchmarks.csv`,
checkouts and build trees) is never removed with a run. `--legacy` removes
the layout from before runs had their own directory, and `--working-state`
a checkout or build tree, each only when asked."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import Field
from ulid import ULID

from cli.graph import NodeState, TaskGraph, read_run_graph
from cli.layout import RunLayout
from jobs import by_cluster, queue_states, read_ledger, read_test_ledger
from logs import get_logger
from models.base import StrictModel
from models.conventions import CONVENTIONS
from outputs import session_key
from transfer import store
from transfer.payload import human_size, payload_files
from transfer.s3 import why
from transfer.store import files_digest, keys_under, stored_zips

logger = get_logger("cli")

_AGE = re.compile(r"(?P<count>[1-9][0-9]*)(?P<unit>[dh])")
_GRAPH_RUN = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")

# The layout from before runs had their own directory: at the root, and
# directly in a tests root ([<toolchain>/]tests/<application>[/<build>]/).
LEGACY_ROOT_DIRS = ("logs", "scripts")
LEGACY_TESTS_ROOT_FILES = (
    "tests.yaml",
    "tests*.out",
    "tests*.xml",
    "rt.conf",
    "wm-run-env.yaml",
    "wm-rundir.txt",
)
LEGACY_TESTS_ROOT_DIRS = ("wm-artifacts", "wm-plots")


def parse_age(text: str) -> timedelta:
    """`14d` or `36h`; ValueError otherwise."""
    match = _AGE.fullmatch(text.strip())
    if match is None:
        raise ValueError(f"{text!r} is not an age: give days or hours, e.g. 14d or 36h")
    count = int(match["count"])
    return timedelta(days=count) if match["unit"] == "d" else timedelta(hours=count)


def size_of(path: Path) -> int:
    """The bytes of a file, or of every file under a directory (links not
    followed)."""
    if not path.is_dir() or path.is_symlink():
        return path.lstat().st_size
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for name in files:
            total += (Path(dirpath) / name).lstat().st_size
    return total


class RunDecision(StrictModel):
    """What `clean` does with one graph run directory."""

    run_id: str = Field(description="The graph run (its directory's name)")
    path: Path = Field(description="runs/<graph run id>/ under the root")
    remove: bool = Field(description="True: it goes; False: it stays, for `reason`")
    reason: str | None = Field(
        default=None, description="Why a selected run stays; None for one that goes"
    )
    unsafe: bool = Field(
        default=False,
        description=(
            "True when it stays because its evidence may not be anywhere else "
            "(not in the store, the store unreachable, unreadable): exit 1"
        ),
    )


def graph_runs(root: Path) -> list[str]:
    """The graph run directories under <root>/runs/, newest first."""
    runs = root / CONVENTIONS.runs_dirname
    if not runs.is_dir():
        return []
    names = [
        p.name for p in runs.iterdir() if p.is_dir() and _GRAPH_RUN.fullmatch(p.name)
    ]
    return sorted(names, reverse=True)


def selected_runs(
    run_ids: list[str],
    *,
    keep: int | None,
    older_than: timedelta | None,
    now: datetime,
) -> list[str]:
    """The runs `--keep` and `--older-than` select (both, when both are
    given), newest first; none when neither is."""
    if keep is None and older_than is None:
        return []
    chosen = []
    for index, run_id in enumerate(run_ids):
        by_count = keep is None or index >= keep
        by_age = older_than is None or (
            ULID.from_str(run_id).datetime < now - older_than
        )
        if by_count and by_age:
            chosen.append(run_id)
    return chosen


def current_graph_live(graph: TaskGraph, running: list[str]) -> str | None:
    """Why the current graph (not a dry run's) is live (`running`: its nodes
    still running after a reconcile), or None."""
    pending = [n.id for n in graph.nodes.values() if n.state is NodeState.PENDING]
    if running:
        return f"node(s) still running: {', '.join(running)}"
    if pending:
        return f"node(s) not started yet: {', '.join(pending)}"
    return None


class Liveness(StrictModel):
    """What a run's ledgers say about whether it is still going."""

    reason: str | None = Field(
        default=None, description="Why it is live (an unevaluated ledger); None if not"
    )
    unreadable: str | None = Field(
        default=None, description="A ledger that does not read; None if all read"
    )
    jobs: list[tuple[str, str | None]] = Field(
        default_factory=list,
        description="The Slurm jobs (id, cluster) its ledgers name, for one squeue",
    )


def run_liveness(run_dir: Path) -> Liveness:
    """Read every test ledger (tests.yaml) and session job ledger (jobs.yaml)
    under a run directory."""
    live = Liveness()
    tests = run_dir / CONVENTIONS.tests_dirname
    for path in sorted(tests.rglob(CONVENTIONS.test_ledger)) if tests.is_dir() else []:
        try:
            ledger = read_test_ledger(path.parent)
        except ValueError as exc:
            live.unreadable = live.unreadable or str(exc)
            continue
        if ledger.job is not None:
            live.jobs.append((ledger.job.job_id, ledger.job.cluster))
        if ledger.evaluated_at is None and live.reason is None:
            live.reason = f"test run {ledger.run_id} is not evaluated"
    sessions = run_dir / CONVENTIONS.sessions_dirname
    found = sessions.rglob(CONVENTIONS.job_ledger) if sessions.is_dir() else []
    for path in sorted(found):
        try:
            jobs = read_ledger(path.parent)
        except ValueError as exc:
            live.unreadable = live.unreadable or str(exc)
            continue
        live.jobs += [(job.job_id, job.cluster) for job in jobs.jobs]
        if jobs.jobs and jobs.evaluated_at is None and live.reason is None:
            live.reason = f"session {jobs.run_id} is not evaluated"
    return live


def queued(jobs: Iterable[tuple[str, str | None]]) -> dict[str, str]:
    """The given jobs still in the queue (or that squeue could not say
    about), with their state: one squeue per cluster."""
    states: dict[str, str] = {}
    for cluster, ids in by_cluster(jobs).items():
        states.update(queue_states(ids, clusters=cluster))
    return states


def carried_runs(graph: TaskGraph) -> set[str]:
    """The earlier graph runs whose nodes `graph` carries over."""
    return {n.run_id for n in graph.previous_nodes.values()} - {graph.run_id}


def session_roots(run_dir: Path) -> list[Path]:
    """The driver session output roots under a run (each has its run.yaml)."""
    sessions = run_dir / CONVENTIONS.sessions_dirname
    if not sessions.is_dir():
        return []
    return sorted(p.parent for p in sessions.rglob(CONVENTIONS.run_manifest))


def mirror_gap(
    root: Path,
    graph: TaskGraph,
    roots: list[Path],
    where: str,
    *,
    profile: str | None,
) -> str | None:
    """Why the store does not hold this run as it is now, or None when it
    does: its current digest among the run zips under runs/<id>/, and each
    session's zip listed there."""
    digest = files_digest(payload_files(root, graph, roots, plots=True))
    under = f"{CONVENTIONS.runs_dirname}/{graph.run_id}"
    try:
        keys = keys_under(where, under, profile=profile)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"cannot list {store.join(where, under)}: {why(exc)}"
    zips = stored_zips(where, keys)
    if not any(z.digest == digest for z in zips):
        found = ", ".join(z.key for z in zips) or "no run zip"
        return (
            f"the store holds no zip of its current files (digest {digest}; "
            f"found: {found}): run `transfer --run {graph.run_id}`"
        )
    listed = {k.key for k in keys}
    for session in session_roots(RunLayout(root_dir=root, run_id=graph.run_id).run_dir):
        try:
            key = session_key(session)
        except ValueError as exc:
            return str(exc)
        if key not in listed:
            return f"the store does not list its session zip {key}: run `upload-output`"
    return None


def decide(
    root: Path,
    candidates: list[str],
    *,
    current: str | None,
    kept: list[str],
    live: dict[str, str],
    gaps: dict[str, tuple[str, bool]],
) -> list[RunDecision]:
    """The decision on each selected run. `kept`: the runs not selected;
    `live`: why a run is live; `gaps`: why a run is not safely elsewhere,
    and whether that makes the command fail. A run carried over by any run
    that stays, stays too (to a fixed point)."""
    reasons: dict[str, tuple[str, bool]] = {}
    for run_id in candidates:
        if run_id == current:
            reasons[run_id] = ("the current run", False)
        elif run_id in live:
            reasons[run_id] = (f"live: {live[run_id]}", False)
        elif run_id in gaps:
            reasons[run_id] = gaps[run_id]
    staying = set(kept) | set(reasons)
    changed = True
    while changed:
        changed = False
        for run_id in sorted(staying):
            try:
                graph = read_run_graph(root, run_id)
            except ValueError:
                continue
            for earlier in sorted(carried_runs(graph) if graph else ()):
                if earlier in candidates and earlier not in staying:
                    reasons[earlier] = (
                        f"its nodes are carried over by {run_id}",
                        False,
                    )
                    staying.add(earlier)
                    changed = True
    return [
        RunDecision(
            run_id=run_id,
            path=RunLayout(root_dir=root, run_id=run_id).run_dir,
            remove=run_id not in reasons,
            reason=reasons[run_id][0] if run_id in reasons else None,
            unsafe=reasons[run_id][1] if run_id in reasons else False,
        )
        for run_id in candidates
    ]


def legacy_paths(root: Path, build_roots: list[Path]) -> list[Path]:
    """What is left of the layout from before runs had their own directory:
    the root's logs/ and scripts/, and in each tests root its ledger,
    outputs, reports and weather-model files (never benchmarks.csv)."""
    found = [root / name for name in LEGACY_ROOT_DIRS if (root / name).is_dir()]
    for build_root in build_roots:
        tests = build_root / CONVENTIONS.tests_dirname
        for depth in ("*", "*/*"):
            for pattern in LEGACY_TESTS_ROOT_FILES:
                found += [p for p in tests.glob(f"{depth}/{pattern}") if p.is_file()]
            for name in LEGACY_TESTS_ROOT_DIRS:
                found += [p for p in tests.glob(f"{depth}/{name}") if p.is_dir()]
    return sorted(set(found))


def remove(path: Path) -> None:
    """A directory with everything under it, or a file; OSError on failure."""
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def now_utc() -> datetime:
    return datetime.now(UTC)


def describe(path: Path, root: Path, size: int) -> str:
    return f"{path.relative_to(root)} ({human_size(size)})"
