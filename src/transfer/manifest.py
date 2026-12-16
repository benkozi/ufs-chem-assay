"""A run zip's manifest: what the zip holds and how the run went, readable
without downloading or unzipping it.

Two copies, so neither has to hold something it cannot know:

- inside the zip, <name>/manifest.json (a RunManifest): the run's content,
  built from the graph and the same RunReport `report` renders into
  report.txt, so the two cannot disagree. It holds nothing about when it
  was written and nothing from outside the run's own files, so an unchanged
  run (an unchanged digest) gets the same manifest;
- in the output store, beside its zip,
  runs/<graph run id>/<name>.<digest>.manifest.json (a StoredManifest): the
  same, plus what is known only once the zip exists: the digest, the
  zip's key and size, and its members. It goes up just before its zip and
  only with it, so an unchanged run uploads nothing.

`fetch-transfer --list` reads the store's copies (transfer/fetch.py)."""

from __future__ import annotations

import csv
import zipfile
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import ConfigDict, Field
from ulid import ULID

from applications.base import Stage
from cli.graph import GraphNode, NodeState, TaskGraph
from cli.run_report import RunReport, SessionState
from models.base import StrictModel
from platforms import Platform


class TransferManifestConventions(StrictModel):
    """How a run's transfer manifest is named and versioned."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    manifest_suffix: str = Field(
        ".manifest.json",
        description="The suffix of a manifest beside its run zip in the output store",
    )
    schema_version: Literal[1] = Field(
        1,
        description="The manifest schema's version",
    )


TRANSFER_MANIFEST_CONVENTIONS = TransferManifestConventions()


class ManifestNode(StrictModel):
    """One task-graph node: what ran and how it ended."""

    id: str = Field(description="The node's id in the graph")
    stage: Stage = Field(description="The pipeline stage it ran")
    application: str | None = Field(description="Its application; None for none")
    toolchain: str | None = Field(description="Its toolchain; None without one")
    build: str | None = Field(
        description="Its build variant; None for the unnamed build"
    )
    session: str | None = Field(description="Its driver session; None for none")
    state: NodeState = Field(description="Its state when the zip was written")
    exit_status: int | None = Field(description="Its exit status; None until it ended")
    run_id: str = Field(description="The graph run that ran it")
    carried: bool = Field(
        description="True for a node an earlier run ran and this one carried over"
    )


class ManifestTests(StrictModel):
    """One lane's own test run (an application on a toolchain and build)."""

    application: str = Field(description="The application's registry name")
    toolchain: str | None = Field(description="The build's toolchain; None without one")
    build: str | None = Field(
        description="The build variant; None for the unnamed build"
    )
    test_run_id: str | None = Field(description="The test run's id; None without one")
    state: SessionState = Field(description="Not submitted, not evaluated, evaluated")
    exit_status: int | None = Field(
        description="The run's verdict (0: every test passed); None until evaluated"
    )
    total: int | None = Field(
        description="Tests in its junit reports; None without them"
    )
    passed: int | None = Field(description="Tests that passed; None without reports")
    failed: int | None = Field(
        description="Tests that failed or errored (junit errors count here); None without reports"
    )
    skipped: int | None = Field(
        description="Tests skipped or not run; None without reports"
    )
    issues: list[str] = Field(
        description="The report's issue kinds for the run (tests-failed, tests-stale, ...)"
    )


class ManifestSession(StrictModel):
    """One driver session the run started."""

    application: str = Field(description="The application's registry name")
    session: str | None = Field(description="The sessions: key; None when nameless")
    toolchain: str | None = Field(
        description="The session's toolchain; None without one"
    )
    session_run_id: str | None = Field(description="run.yaml's run_id; None without it")
    state: SessionState = Field(description="Where the session stands, from its files")
    exit_status: int | None = Field(
        description="The session's exit status; None when unknown"
    )
    passed: int = Field(description="Tests that passed")
    failed: int = Field(description="Tests that failed")
    skipped: int = Field(description="Tests skipped")
    comparisons: dict[str, int] = Field(
        description="How the combinations' comparisons went: passed, failed, unpublished, off"
    )
    issues: list[str] = Field(description="The report's issue kinds for the session")


class ManifestComparison(StrictModel):
    """One weather-model test's comparison against rt.sh's baseline."""

    application: str = Field(description="The application (ufs-weather-model)")
    toolchain: str | None = Field(description="The build's toolchain; None without one")
    build: str | None = Field(
        description="The build variant; None for the unnamed build"
    )
    test: str = Field(description="The test as rt.sh names it (<run name>_<compiler>)")
    status: Literal["compared", "skipped", "error"] = Field(
        description="compared, skipped (nothing to compare) or error"
    )
    identical: bool | None = Field(
        description="True when every member matched at zero tolerance; None when not compared"
    )
    members_compared: int = Field(description="Members looked at")
    members_differing: int = Field(description="Members that did not pass")
    variables_differing: int | None = Field(
        description=(
            "Distinct variables whose data differ in any member, counted from the "
            "test's full comparison results (baseline-comparison.csv: data_match "
            "False); None when those results are not at hand"
        )
    )


class RunManifest(StrictModel):
    """The copy inside the zip: one graph run's content."""

    schema_version: Literal[1] = Field(
        default=TRANSFER_MANIFEST_CONVENTIONS.schema_version,
        description="This manifest's format version",
    )
    graph_run_id: str = Field(description="The graph run the zip holds")
    root_id: str = Field(description="The id of the root it ran on (root.yaml)")
    platform: Platform = Field(description="The machine it ran on")
    dry_run: bool = Field(description="True for a run that only rendered its scripts")
    started_at: datetime = Field(description="When the graph run started (its ULID)")
    ended_at: datetime | None = Field(
        description="When its last node finished; None while none has"
    )
    report_ok: bool | None = Field(
        description="True when the report found nothing wrong; None without a report"
    )
    nodes: list[ManifestNode] = Field(
        description="This run's nodes by id, then the carried-over ones by id"
    )
    tests: list[ManifestTests] = Field(description="Each lane's own test run")
    sessions: list[ManifestSession] = Field(description="Each driver session")
    comparisons: list[ManifestComparison] = Field(
        description="Each weather-model test's comparison, lane by lane"
    )

    def summary(self) -> str:
        """One line: the report's verdict, nodes by state, test counts,
        sessions' counts and the weather-model comparisons."""
        verdict = {
            None: "no report",
            True: "report ok",
            False: "report has issues",
        }[self.report_ok]
        states = Counter(n.state.value for n in self.nodes)
        nodes = ", ".join(f"{n} {state}" for state, n in sorted(states.items()))
        parts = [verdict, f"nodes {nodes}" if nodes else "no nodes"]
        counted = [t for t in self.tests if t.total is not None]
        if counted:
            parts.append("tests " + _counts(counted))
        else:
            parts.append("no tests")
        if self.sessions:
            parts.append("sessions " + _counts(self.sessions))
        compared = [c for c in self.comparisons if c.status == "compared"]
        if compared:
            same = sum(1 for c in compared if c.identical)
            parts.append(f"wm {same} of {len(compared)} compared identical")
        return "; ".join(parts)


def _counts(rows: list[ManifestTests] | list[ManifestSession]) -> str:
    totals = {
        "passed": sum(r.passed or 0 for r in rows),
        "failed": sum(r.failed or 0 for r in rows),
        "skipped": sum(r.skipped or 0 for r in rows),
    }
    shown = [f"{n} {what}" for what, n in totals.items() if n]
    return ", ".join(shown) or "none"


class ManifestMember(StrictModel):
    """One member of the zip."""

    path: str = Field(
        description="Its path in the zip, under the payload's top directory"
    )
    size: int = Field(description="Its size unzipped, in bytes")
    compressed: int = Field(description="Its size in the zip, in bytes")


class StoredManifest(RunManifest):
    """The copy in the output store: the run's content and its zip."""

    digest: str = Field(description="The digest of the run's files the zip holds")
    zip_key: str = Field(description="The zip's path below the store")
    zip_size: int = Field(description="The zip's size in bytes")
    members: list[ManifestMember] = Field(
        description="Every member of the zip, in zip order"
    )


def _node(node: GraphNode, node_id: str, *, carried: bool) -> ManifestNode:
    return ManifestNode(
        id=node_id,
        stage=node.stage,
        application=node.application,
        toolchain=node.toolchain,
        build=node.build,
        session=node.session,
        state=node.state,
        exit_status=node.exit_status,
        run_id=node.run_id,
        carried=carried,
    )


def build_manifest(
    graph: TaskGraph, root_id: str, platform: Platform, report: RunReport | None
) -> RunManifest:
    """The run's manifest from its graph and its report (None when the
    report could not be built)."""
    finished = [
        n.finished_at for n in graph.nodes.values() if n.finished_at is not None
    ]
    nodes = [_node(graph.nodes[i], i, carried=False) for i in sorted(graph.nodes)]
    nodes += [
        _node(graph.previous_nodes[i], i, carried=True)
        for i in sorted(graph.previous_nodes)
    ]
    tests: list[ManifestTests] = []
    sessions: list[ManifestSession] = []
    comparisons: list[ManifestComparison] = []
    for summary in [] if report is None else report.tests:
        counts = summary.tests
        tests.append(
            ManifestTests(
                application=summary.application,
                toolchain=summary.toolchain,
                build=summary.build,
                test_run_id=summary.run_id,
                state=summary.state,
                exit_status=summary.exit_status,
                total=None if counts is None else counts.total,
                passed=None if counts is None else counts.passed,
                failed=None if counts is None else counts.failed,
                skipped=None if counts is None else counts.skipped,
                issues=[issue.kind.value for issue in summary.issues],
            )
        )
        for comparison in summary.comparisons:
            results = (
                None
                if comparison.csv is None or summary.run_dir is None
                else summary.run_dir / comparison.csv
            )
            comparisons.append(
                ManifestComparison(
                    application=summary.application,
                    toolchain=summary.toolchain,
                    build=summary.build,
                    test=comparison.test,
                    status=comparison.status,
                    identical=comparison.passed,
                    members_compared=comparison.members_compared,
                    members_differing=len(comparison.members_differing),
                    variables_differing=_variables_differing(results),
                )
            )
    for session in [] if report is None else report.sessions:
        sessions.append(
            ManifestSession(
                application=session.application,
                session=session.session,
                toolchain=session.toolchain,
                session_run_id=session.run_id,
                state=session.state,
                exit_status=session.exit_status,
                passed=session.tests.get("passed", 0),
                failed=session.tests.get("failed", 0),
                skipped=session.tests.get("skipped", 0),
                comparisons=dict(session.comparisons),
                issues=[issue.kind.value for issue in session.issues],
            )
        )
    return RunManifest(
        graph_run_id=graph.run_id,
        root_id=root_id,
        platform=platform,
        dry_run=graph.dry_run,
        started_at=ULID.from_str(graph.run_id).datetime,
        ended_at=max(finished, default=None),
        report_ok=None if report is None else report.ok,
        nodes=nodes,
        tests=tests,
        sessions=sessions,
        comparisons=comparisons,
    )


def _variables_differing(results: Path | None) -> int | None:
    """Distinct variables with data_match False in a test's
    baseline-comparison.csv (one row per member and variable), every one
    and not only the report's top few; None without the file."""
    if results is None or not results.is_file():
        return None
    with results.open(newline="") as f:
        return len(
            {
                row["variable"]
                for row in csv.DictReader(f)
                if row.get("data_match") == "False" and row.get("variable")
            }
        )


def write_manifest(manifest: RunManifest, path: Path) -> None:
    """The manifest as indented JSON, fields in model order."""
    path.write_text(manifest.model_dump_json(indent=2) + "\n")


def stored_manifest(
    manifest: RunManifest, *, digest: str, key: str, archive: Path
) -> StoredManifest:
    """The store's copy of `manifest` for the zip `archive` stored as `key`."""
    with zipfile.ZipFile(archive) as zf:
        members = [
            ManifestMember(
                path=i.filename, size=i.file_size, compressed=i.compress_size
            )
            for i in zf.infolist()
        ]
    return StoredManifest(
        **manifest.model_dump(),
        digest=digest,
        zip_key=key,
        zip_size=archive.stat().st_size,
        members=members,
    )


def manifest_key(zip_key: str) -> str:
    """runs/<id>/<name>.<digest>.manifest.json for the zip key
    runs/<id>/<name>.<digest>.zip."""
    if not zip_key.endswith(".zip"):
        raise ValueError(f"{zip_key} is not a run zip key")
    return zip_key.removesuffix(".zip") + TRANSFER_MANIFEST_CONVENTIONS.manifest_suffix
