"""A transfer payload read on another machine than the one that ran: what
`ufs-chem-assay transfer` wrote — <name>.zip, or the directory it unzips to
— opened where it is, its tests roots found, and its report made from its
own records (`report --transfer`).

Every path a payload's records hold is the remote root's: a stage's log, a
test run's output and junit report. Each is read by its name where the
payload keeps it (runs/<run id>/logs/, the tests root), never where the
record says.
The payload's run config is read as plain YAML and never validated: a
payload outlives the harness version that wrote it.
"""

from __future__ import annotations

import tempfile
import zipfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import yaml
from pydantic import Field

from apptests import JunitCase, captured_lines, junit_details
from benchmarks import TestBenchmarkRow, read_test_benchmarks_csv
from cli.graph import GraphNode, NodeRole, TaskGraph, read_graph
from cli.layout import RunLayout
from cli.run_report import (
    Issue,
    RunReport,
    TestsSummary,
    short_commit,
    summarize_tests,
)
from cli.sessions import (
    all_nodes,
    lane_outcomes,
    lane_test_node,
    stage_summaries,
    test_run_dir,
)
from jobs import CapturedLine, TestLedger, read_test_ledger
from models.base import StrictModel
from models.conventions import CONVENTIONS

# Where a transfer keeps its report (cli/commands/transfer.REPORT).
REPORT = "report.txt"


@contextmanager
def opened(payload: Path) -> Iterator[tuple[Path, str]]:
    """The payload as a directory, and what to call that directory in a
    log: a directory is itself; a .zip is unpacked into a scratch directory
    that is removed afterwards (the archive is only read) and called
    <archive>:<name>. ValueError when it is neither a zip file with one top
    directory nor a transfer directory."""
    if payload.is_dir():
        yield _checked(payload.resolve(), str(payload.resolve()))
        return
    archive = payload.resolve()
    if not archive.is_file():
        raise ValueError(f"{archive} does not exist")
    try:
        zf = zipfile.ZipFile(archive)
    except zipfile.BadZipFile:
        raise ValueError(f"{archive} is not a zip file") from None
    with zf, tempfile.TemporaryDirectory() as scratch:
        tops = sorted({name.split("/", 1)[0] for name in zf.namelist()})
        if len(tops) != 1:
            raise ValueError(
                f"{archive} is not a transfer payload: it must hold one top "
                f"directory (it holds {', '.join(tops)})"
            )
        zf.extractall(scratch)  # strips absolute paths and `..`
        yield _checked(Path(scratch) / tops[0], f"{archive}:{tops[0]}")


def _checked(transfer: Path, label: str) -> tuple[Path, str]:
    if _effective_config(transfer) is None:
        raise ValueError(
            f"{label} is not a transfer directory (no {CONVENTIONS.task_graph} "
            f"naming a run with its {CONVENTIONS.effective_config}): pass the "
            "payload `ufs-chem-assay transfer` wrote, or the directory it unzips to"
        )
    return transfer, label


def _effective_config(transfer: Path) -> Path | None:
    """The effective config of the run the payload's graph.json names; None
    without a readable graph or that run's config."""
    try:
        graph = read_graph(transfer)
    except ValueError:
        return None
    if graph is None:
        return None
    path = RunLayout(root_dir=transfer, run_id=graph.run_id).effective_config
    return path if path.is_file() else None


def roots_with_tests(transfer: Path) -> list[Path]:
    """Every tests root of a transfer that has benchmark rows, sorted:
    [<toolchain>/]tests/<application>[/<build>], a root without toolchains
    and one with."""
    return sorted(
        rows.parent
        for pattern in (
            "tests/*/" + CONVENTIONS.benchmarks,
            "tests/*/*/" + CONVENTIONS.benchmarks,
            "*/tests/*/" + CONVENTIONS.benchmarks,
            "*/tests/*/*/" + CONVENTIONS.benchmarks,
        )
        for rows in transfer.glob(pattern)
    )


class LaneTests(StrictModel):
    """One lane's latest test node in a transfer and where its files are."""

    node: GraphNode = Field(description="The lane's latest test node")
    root: Path = Field(description="The lane's tests root in the payload")
    run_dir: Path | None = Field(
        description="The node's test run directory in the payload; None if it names none"
    )


def tested_lanes(transfer: Path, graph: TaskGraph) -> list[LaneTests]:
    """Every lane whose test node the payload's graph holds (its own run's,
    a dry run's too, or carried over), each with its tests root and the
    directory of the test run the node names (lane_test_node), in node
    order."""
    lanes: dict[tuple[str | None, str, str | None], GraphNode] = {}
    for node in [*graph.previous_nodes.values(), *graph.nodes.values()]:
        if node.role is NodeRole.TEST and node.application is not None:
            key = (node.toolchain, node.application, node.build)
            lanes[key] = lane_test_node(graph, *key) or node
    found: list[LaneTests] = []
    for (toolchain, application, build), node in lanes.items():
        root = transfer
        for part in (toolchain, CONVENTIONS.tests_dirname, application, build):
            if part is not None:
                root = root / part
        found.append(
            LaneTests(node=node, root=root, run_dir=test_run_dir(transfer, node))
        )
    return found


def run_config(transfer: Path) -> dict[str, object]:
    """The payload's effective run config as plain YAML; empty when it is
    not a mapping."""
    path = _effective_config(transfer)
    assert path is not None, "a checked transfer has its effective config"
    with open(path) as f:
        raw = yaml.safe_load(f)
    return raw if isinstance(raw, dict) else {}


def _remap_log(transfer: Path, log: Path | None) -> Path | None:
    if log is None:
        return None
    # <root>/runs/<run id>/logs/<name> on the remote machine.
    runs = log.parent.parent.parent
    if (
        log.parent.name == CONVENTIONS.logs_dirname
        and runs.name == CONVENTIONS.runs_dirname
    ):
        return transfer / log.relative_to(runs.parent)
    return log


def _remap_nodes(transfer: Path, nodes: dict[str, GraphNode]) -> dict[str, GraphNode]:
    return {
        node_id: node.model_copy(update={"log": _remap_log(transfer, node.log)})
        for node_id, node in nodes.items()
    }


def task_graph(transfer: Path) -> TaskGraph:
    """The payload's task graph with each log under a run's logs/ remapped
    into the payload."""
    graph = read_graph(transfer)
    assert graph is not None, "a checked transfer has its task graph"
    return graph.model_copy(
        update={
            "nodes": _remap_nodes(transfer, graph.nodes),
            "previous_nodes": _remap_nodes(transfer, graph.previous_nodes),
        }
    )


def _last_run(graph: TaskGraph) -> str | None:
    """The run id of the transfer's own run; None without an active task graph."""
    return graph.run_id if graph.nodes else None


def summaries_of_tests(
    transfer: Path, graph: TaskGraph, *, tail: int, capture: Sequence[str] = ()
) -> list[TestsSummary]:
    """One summary per lane whose test node the payload's graph holds, each
    from the test run its node names (the ledger and the files beside it,
    under the run's graph run) and the lane's tests root. A lane whose test
    stage the graph's last run did not run is marked carried over."""
    last = _last_run(graph)
    nodes = all_nodes(graph)
    summaries: list[TestsSummary] = []
    for tests in tested_lanes(transfer, graph):
        tested = tests.node
        assert tested.application is not None, "tested_lanes keeps named nodes"
        lane = lane_outcomes(graph, tested.toolchain, tested.application, tested.build)
        summary = summarize_tests(
            tests.root,
            run_dir=tests.run_dir,
            application=tested.application,
            toolchain=tested.toolchain,
            build=tested.build,
            tail=tail,
            lane=lane,
            all_nodes=nodes,
            dry_run=graph.dry_run,
            relocated=True,
            capture=capture,
        )
        summaries.append(
            summary.model_copy(
                update={"carried_over": last is not None and tested.run_id != last}
            )
        )
    return summaries


def _named(issues: list[Issue], transfer: Path, label: str) -> list[Issue]:
    """The issues with their paths under the payload's name: a zip is read
    in a scratch directory that is gone when the report is read, so a path
    there is shown as <archive>:<name>/<path>."""
    return [
        issue.model_copy(
            update={
                "paths": [
                    Path(label) / path.relative_to(transfer)
                    if path.is_relative_to(transfer)
                    else path
                    for path in issue.paths
                ]
            }
        )
        for issue in issues
    ]


def report(
    transfer: Path,
    label: str,
    shown: Path,
    *,
    tail: int,
    capture: Sequence[str] = (),
) -> RunReport:
    """The report of a payload: its stages (every lane the stage record
    has) and its test runs. No sessions: a transfer carries no output
    roots. `transfer` and `label` are what `opened` gave; `shown` is the
    payload as the user named it."""
    graph = task_graph(transfer)
    nodes = all_nodes(graph)
    lanes = list(
        dict.fromkeys(
            (node.toolchain, node.application, node.build)
            for node in nodes.values()
            if node.application is not None
        )
    )
    return RunReport(
        root_dir=shown,
        generated_at=datetime.now(UTC),
        sessions=[],
        tests=[
            summary.model_copy(
                update={"issues": _named(summary.issues, transfer, label)}
            )
            for summary in summaries_of_tests(
                transfer, graph, tail=tail, capture=capture
            )
        ],
        stages=[
            stage.model_copy(update={"issues": _named(stage.issues, transfer, label)})
            for stage in stage_summaries(graph, lanes, tail=tail)
        ],
    )


# ── what changed since an earlier payload ────────────────────────────────────

# The run-config keys compared per application: where its source came from,
# and its test job's size.
_SOURCE_KEYS = ("git_url", "ref")
_JOB_KEYS = ("ntasks", "cpus", "minutes")
# A whole run's wall time or peak memory is said to have changed beyond this
# fraction; one test's duration beyond both of these.
_RUN_MARGIN = 0.10
_TEST_SECONDS = 5.0
_TEST_FACTOR = 1.5


class TransferRun(StrictModel):
    """One tests root of a payload, as much of it as two payloads are
    compared by."""

    ledger: TestLedger = Field(description="The run's ledger, its paths in the payload")
    row: TestBenchmarkRow | None = Field(
        description="The run's benchmark row; None when the root's rows lack it"
    )
    cases: list[JunitCase] = Field(description="Every test of the run's junit reports")
    carried_over: bool = Field(
        description="The payload's last run did not run these tests"
    )


def _label(ledger: TestLedger) -> str:
    parts = [ledger.application, ledger.toolchain, ledger.build]
    return "tests " + "/".join(part for part in parts if part)


def runs(transfer: Path) -> dict[str, TransferRun]:
    """The payload's test runs by the label the report gives them: each
    lane's latest, the one its test node names. A run whose ledger or rows
    cannot be read has nothing to compare and is left out (the report says
    what is wrong with it)."""
    graph = task_graph(transfer)
    last = _last_run(graph)
    found: dict[str, TransferRun] = {}
    for tests in tested_lanes(transfer, graph):
        if tests.run_dir is None:
            continue
        try:
            ledger = read_test_ledger(tests.run_dir)
            rows = read_test_benchmarks_csv(
                tests.run_dir / CONVENTIONS.test_run_benchmark
            )
        except ValueError:
            continue
        ledger = ledger.model_copy(
            update={
                "out_path": tests.run_dir / ledger.out_path.name,
                "junit_path": tests.run_dir / ledger.junit_path.name,
            }
        )
        found[_label(ledger)] = TransferRun(
            ledger=ledger,
            row=next((r for r in rows if r.run_id == ledger.run_id), None),
            cases=junit_details(ledger).cases,
            carried_over=last is not None and tests.node.run_id != last,
        )
    return found


def _mapping(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


def _config_changes(new: dict[str, object], old: dict[str, object]) -> list[str]:
    """Per application, in the newer config's order: the source keys and the
    test job's size where the two effective configs differ."""
    new_apps, old_apps = (
        _mapping(new.get("applications")),
        _mapping(old.get("applications")),
    )
    lines: list[str] = []
    for name in dict.fromkeys([*new_apps, *old_apps]):
        now, was = _mapping(new_apps.get(name)), _mapping(old_apps.get(name))
        pairs = [(key, was.get(key), now.get(key)) for key in _SOURCE_KEYS]
        now_tests, was_tests = _mapping(now.get("tests")), _mapping(was.get("tests"))
        pairs += [
            (f"tests.{key}", was_tests.get(key), now_tests.get(key))
            for key in _JOB_KEYS
        ]
        lines += [
            f"  {name} {key}: {before} -> {after}"
            for key, before, after in pairs
            if before != after
        ]
    return lines


def _counts(run: TransferRun) -> str:
    counts = run.ledger.tests
    if counts is None:
        return "no junit report"
    return f"{counts.passed} passed / {counts.failed} failed / {counts.skipped} skipped"


def _names(names: list[str], tail: int) -> str:
    shown = names[:tail] if tail > 0 else []
    more = len(names) - len(shown)
    return ", ".join([*shown, *([f"and {more} more"] if more else [])])


def _moved(
    what: str, unit: str, before: float | None, after: float | None
) -> list[str]:
    if not before or not after or abs(after - before) / before <= _RUN_MARGIN:
        return []
    return [
        (
            f"{what}: {before:.0f} {unit} -> {after:.0f} {unit} "
            f"({(after - before) / before:+.0%})"
        )
    ]


def _captured(run: TransferRun, patterns: list[str]) -> list[CapturedLine]:
    """The lines `patterns` are found in, over the run's junit reports: the
    ledger's own when it kept exactly these, read from the reports now
    otherwise (a ledger from before the run config had a pattern kept
    nothing, and its reports still have the lines)."""
    if patterns == run.ledger.capture:
        return run.ledger.captured
    return captured_lines(run.ledger.model_copy(update={"capture": patterns}))


def _run_changes(
    run: TransferRun, before: TransferRun, tail: int, capture: Sequence[str] = ()
) -> list[str]:
    """What differs between two runs of one tests root, the general before
    the particular: what they ran against, how they ended, which tests came
    and went, changed result or took much longer or shorter, and what the
    capture patterns kept. Both runs are read with the same patterns, the
    newer run's own and then `capture`: one question, asked of both."""
    notes: list[str] = []
    if before.carried_over:
        job = before.ledger.job
        which = (
            f"job {job.job_id}'s"
            if job is not None
            else f"run {before.ledger.run_id}'s"
        )
        notes.append(
            "the earlier transfer's own run did not run these tests: its numbers "
            f"are {which}, from a run before it"
        )
    if run.ledger.run_id == before.ledger.run_id:
        return [*notes, "the same run in both transfers: nothing to compare"]
    found: list[str] = []
    ran, had = run.ledger.provenance, before.ledger.provenance
    for what, was, now in (
        (
            "commit",
            short_commit(had.application_commit),
            short_commit(ran.application_commit),
        ),
        ("harness", short_commit(had.harness_commit), short_commit(ran.harness_commit)),
        ("cmake_args", had.cmake_args, ran.cmake_args),
        ("exit", before.ledger.exit_status, run.ledger.exit_status),
        (
            "Slurm state",
            before.row.slurm_state if before.row else None,
            run.row.slurm_state if run.row else None,
        ),
    ):
        if was != now:
            found.append(f"{what}: {was} -> {now}")
    if run.row is not None and before.row is not None:
        found += _moved("wall time", "s", before.row.wall_s, run.row.wall_s)
        found += _moved(
            "job peak memory", "KB", before.row.max_rss_kb, run.row.max_rss_kb
        )
    now_cases = {case.key: case for case in run.cases}
    was_cases = {case.key: case for case in before.cases}
    added = [key for key in now_cases if key not in was_cases]
    removed = [key for key in was_cases if key not in now_cases]
    if added:
        found.append(f"{len(added)} test(s) added: {_names(added, tail)}")
    if removed:
        found.append(f"{len(removed)} test(s) removed: {_names(removed, tail)}")
    both = [key for key in now_cases if key in was_cases]
    found += [
        f"{key}: {was_cases[key].state} -> {now_cases[key].state}"
        for key in both
        if was_cases[key].state != now_cases[key].state
    ]
    for key in both:
        was_s, now_s = was_cases[key].seconds, now_cases[key].seconds
        if abs(now_s - was_s) > _TEST_SECONDS and (
            now_s > _TEST_FACTOR * was_s or was_s > _TEST_FACTOR * now_s
        ):
            found.append(f"{key}: {was_s:.1f} s -> {now_s:.1f} s")
    patterns = [*run.ledger.capture, *capture]
    kept: dict[str, list[str]] = {}
    for captured in _captured(before, patterns):
        kept.setdefault(captured.test, []).append(captured.line)
    seen: dict[str, int] = {}
    for captured in _captured(run, patterns):
        index = seen.get(captured.test, 0)
        seen[captured.test] = index + 1
        earlier = kept.get(captured.test, [])
        if index < len(earlier) and earlier[index] != captured.line:
            found.append(
                f"captured {captured.test}: {earlier[index]} -> {captured.line}"
            )
    return [
        *notes,
        *(found or ["no change in commits, arguments, results or durations"]),
    ]


def changes(
    new: Path, old: Path, old_shown: Path, *, tail: int, capture: Sequence[str] = ()
) -> list[str]:
    """What changed between two payloads, as lines: the run configs (refs,
    test job sizes), then each tests root of the newer one against the same
    root of the earlier one, then the roots only the earlier one has.
    `old_shown` is the earlier payload as the user named it; `capture`,
    more patterns than each newer run's own, for the captured lines."""
    lines = [f"changes since {old_shown}:"]
    lines += _config_changes(run_config(new), run_config(old)) or [
        "  refs and test job sizes: unchanged"
    ]
    now, was = runs(new), runs(old)
    for label, run in now.items():
        before = was.get(label)
        if before is None:
            lines.append(f"  {label}: not in the earlier transfer")
            continue
        lines.append(f"  {label}: {_counts(before)} -> {_counts(run)}")
        lines += [f"    {note}" for note in _run_changes(run, before, tail, capture)]
    lines += [
        f"  {label}: only in the earlier transfer" for label in was if label not in now
    ]
    return lines
