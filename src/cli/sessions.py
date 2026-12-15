"""The sessions and test runs of a run as `watch` and `report` see them: the
effective config `run` wrote (`<root_dir>/runs/<run id>/scripts/run-config.yaml`,
the current run the one graph.json names — never a
config file and overrides of their own, so the resume session's exports cannot
drift from the submit session's), each (application, session) with its output
root and rendered resume script, and TaskGraph lane/stage helpers. No command
logic: cli/commands/watch.py is the loop, cli/commands/report.py the rollup."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from pydantic import ConfigDict, Field, ValidationError
from ulid import ULID

from applications.base import Application, Stage
from applications.registry import get_application
from apptests import TestRun
from cli.graph import (
    GraphNode,
    NodeRole,
    TaskGraph,
    graph_path,
    read_graph,
    read_run_graph,
    write_graph,
)
from cli.layout import RunLayout
from cli.run_config import ResolvedSession, RunConfig
from cli.run_report import RUN_REPORT_CONVENTIONS, StageSummary, summarize_stage
from cli.selectors import build_configs
from cli.stages import STAGE_CONVENTIONS, stage_name, tests_enabled
from identity import harness_commit, harness_version
from jobs import TestLedger, TestProvenance
from logs import get_logger
from models.base import StrictModel
from models.conventions import CONVENTIONS


class SessionsConventions(StrictModel):
    """Which scripts and lane roles a session's graph is built from."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    resume_index: int = Field(
        STAGE_CONVENTIONS.script_index[Stage.RESUME],
        description="The script slot of the harness stage's resume half",
    )
    stage_roles: tuple[NodeRole, ...] = Field(
        (
            NodeRole.MODULEFILES,
            NodeRole.SOURCE,
            NodeRole.BUILD,
            NodeRole.BUILD_FINISH,
            NodeRole.DATA,
        ),
        description="The lane roles a session runs before its driver tests, in order",
    )


SESSIONS_CONVENTIONS = SessionsConventions()


logger = get_logger("cli")


class WatchedSession(StrictModel):
    """One (application, session) of the effective config as `report` sees it."""

    application: str = Field(description="The application's registry name")
    session: str | None = Field(description="The sessions: key; None when nameless")
    toolchain: str | None = Field(
        default=None,
        description="The toolchain the session's build used; None without one",
    )
    root: Path = Field(description="The session's output root (host path)")
    script: Path = Field(description="The rendered resume script for this session")

    @property
    def label(self) -> str:
        label = self.session or self.application
        return label if self.toolchain is None else f"{self.toolchain}/{label}"


def session_root(
    config: RunConfig,
    app: Application,
    session: ResolvedSession,
    graph: TaskGraph | None = None,
) -> Path:
    """The session's output root: the one its harness node in `graph`
    records (a session an earlier graph run started keeps its root), else
    the path under the config's own graph run."""
    node = harness_node(graph, config.toolchain, app.name, session.name)
    if node is not None and node.session_root is not None:
        return node.session_root
    return config.session_output_root(app, session)


def configured_sessions(
    config: RunConfig,
    applications: list[Application],
    sessions: list[ResolvedSession],
    scripts_dir: Path,
    graph: TaskGraph | None = None,
) -> list[WatchedSession]:
    """Every (application, session) pair in config order, with its root (as
    the graph's harness node records it, see session_root) and its resume
    script's path (rendered or not: `report` summarizes a session evaluated
    in place too)."""
    watched: list[WatchedSession] = []
    for app in applications:
        if Stage.HARNESS not in app.stages:
            continue  # built and tested, never swept: no session, no root
        for session in sessions:
            name = stage_name(Stage.RESUME, app.name, config.toolchain, session.name)
            watched.append(
                WatchedSession(
                    application=app.name,
                    session=session.name,
                    toolchain=config.toolchain,
                    root=session_root(config, app, session, graph),
                    script=scripts_dir
                    / f"{SESSIONS_CONVENTIONS.resume_index:02d}-{name}.sh",
                )
            )
    return watched


# ── the applications' own tests ──────────────────────────────────────────────


class WatchedTests(StrictModel):
    """One application's own tests as `report` sees them."""

    application: str = Field(description="The application's registry name")
    toolchain: str | None = Field(
        default=None, description="The build's toolchain; None without one"
    )
    build: str | None = Field(
        default=None, description="The build variant; None for the unnamed build"
    )
    root: Path = Field(
        description=(
            "The tests root (<root_dir>/[<toolchain>/]tests/<application>): the "
            "benchmark history"
        )
    )

    @property
    def label(self) -> str:
        parts = [self.application, self.toolchain, self.build]
        return "tests " + "/".join(part for part in parts if part)


def new_test_run(
    config: RunConfig, app: Application, test_run_id: str | None = None
) -> TestRun:
    """A test run of the application under the config's graph run (its
    toolchain and build): `test_run_id`, or a new ULID; its directory is
    not created here."""
    if config.run_id is None:
        raise ValueError(
            f"{config.root_dir}: the effective config names no graph run; "
            "`ufs-chem-assay run` writes one that does"
        )
    test_run_id = test_run_id or str(ULID())
    return TestRun(
        test_run_id=test_run_id,
        graph_run_id=config.run_id,
        run_dir=config.test_run_dir(app, test_run_id),
    )


def configured_tests(
    config: RunConfig,
    applications: list[Application],
    builds: list[str] | None = None,
) -> list[WatchedTests]:
    """The test run of every selected application — of every selected
    variant of one with builds: (`builds`, as `--build` gives them; default
    the recorded selection, else all) — whose own tests are enabled, in
    config order."""
    return [
        WatchedTests(
            application=app.name,
            toolchain=variant.toolchain,
            build=variant.applications[app.name].build_name,
            root=variant.tests_root(app),
        )
        for app in applications
        for variant in build_configs(config, app, builds)
        if tests_enabled(variant, app)
    ]


# ── the task graph, by lane ──────────────────────────────────────────────────


def all_nodes(graph: TaskGraph | None) -> dict[str, GraphNode]:
    """Every latest node in `graph` (`previous_nodes` overlaid by active
    `nodes`; dry-run graphs contribute only carried-over `previous_nodes`)."""
    if graph is None:
        return {}
    if graph.dry_run:
        return dict(graph.previous_nodes)
    return {**graph.previous_nodes, **graph.nodes}


def harness_node(
    graph: TaskGraph | None,
    toolchain: str | None,
    application: str,
    session: str | None,
) -> GraphNode | None:
    """The HARNESS node for `(toolchain, application, session)`, or None."""
    for node in all_nodes(graph).values():
        if (
            node.role is NodeRole.HARNESS
            and node.toolchain == toolchain
            and node.application == application
            and node.session == session
        ):
            return node
    return None


def session_log(
    graph: TaskGraph | None,
    toolchain: str | None,
    application: str,
    session: str | None,
) -> Path | None:
    """The session's stage log, as its graph nodes name it: its resume
    node's (the evaluation), else its harness node's (a session evaluated
    in place, or one not resumed yet); None when neither has run."""
    nodes = all_nodes(graph).values()
    for role in (NodeRole.RESUME, NodeRole.HARNESS):
        for node in nodes:
            if (
                node.role is role
                and node.toolchain == toolchain
                and node.application == application
                and node.session == session
                and node.log is not None
            ):
                return node.log
    return None


def session_started(
    config: RunConfig, graph: TaskGraph | None, watched: WatchedSession
) -> bool:
    """Whether a session is part of what was run under the root: the last
    run selected the harness or resume stage, the task graph holds the
    session's harness or resume node from any run, or its root has a
    run manifest or job ledger."""
    selected = config.selected_stages
    if not selected or Stage.HARNESS in selected or Stage.RESUME in selected:
        return True
    if any(
        node.role in (NodeRole.HARNESS, NodeRole.RESUME)
        and node.toolchain == watched.toolchain
        and node.application == watched.application
        and node.session == watched.session
        for node in all_nodes(graph).values()
    ):
        return True
    return (watched.root / CONVENTIONS.run_manifest).is_file() or (
        watched.root / CONVENTIONS.job_ledger
    ).is_file()


def tests_started(
    config: RunConfig, graph: TaskGraph | None, watched: WatchedTests
) -> bool:
    """Whether a test run is part of what was run under the root: the test
    stage selected, or its lane's test node in the graph (carried over too:
    a later build-only run keeps the test runs an earlier one started, so
    their staleness shows)."""
    selected = config.selected_stages
    if not selected or Stage.TEST in selected:
        return True
    return any(
        node.role is NodeRole.TEST
        and node.toolchain == watched.toolchain
        and node.application == watched.application
        and node.build == watched.build
        for node in all_nodes(graph).values()
    )


def configured_lanes(
    config: RunConfig, applications: list[Application], builds: list[str] | None
) -> list[tuple[str | None, str, str | None]]:
    """(toolchain, application, variant) for every selected application and
    variant of a toolchain's config, in config order."""
    return [
        (variant.toolchain, app.name, variant.applications[app.name].build_name)
        for app in applications
        for variant in build_configs(config, app, builds)
    ]


def lane_outcomes(
    graph: TaskGraph | None,
    toolchain: str | None,
    application: str,
    build: str | None,
) -> dict[NodeRole, GraphNode]:
    """The lane's latest modulefiles, source, build, build-finish, test and
    data nodes in `graph`."""
    found: dict[NodeRole, GraphNode] = {}
    for node in all_nodes(graph).values():
        if node.toolchain != toolchain:
            continue
        if node.role is NodeRole.MODULEFILES:
            found[NodeRole.MODULEFILES] = node
        elif node.application != application:
            continue
        elif node.role in (NodeRole.SOURCE, NodeRole.DATA) or (
            node.role in (NodeRole.BUILD, NodeRole.BUILD_FINISH, NodeRole.TEST)
            and node.build == build
        ):
            found[node.role] = node
    return found


def test_run_dir(root_dir: Path, node: GraphNode | None) -> Path | None:
    """The directory of the test run a test node's latest start made, under
    the node's own graph run (a carried-over node's stays in its run); None
    without a node or for one never started."""
    if node is None or node.test_run_id is None:
        return None
    assert node.application is not None, "a test node names its application"
    return RunLayout(root_dir=root_dir, run_id=node.run_id).test_run_dir(
        node.toolchain, node.application, node.build, node.test_run_id
    )


def current_test_run_dir(
    config: RunConfig, app: Application, test_run_id: str | None
) -> Path:
    """The test run a command acts on: `test_run_id`'s directory under the
    config's graph run, else the one the lane's test node in
    <root_dir>/graph.json names; ValueError when neither names one."""
    if test_run_id is not None:
        return config.test_run_dir(app, test_run_id)
    found = lane_test_run_dir(
        config.root_dir,
        read_graph(config.root_dir),
        config.toolchain,
        app.name,
        config.applications[app.name].build_name,
    )
    if found is None:
        raise ValueError(
            f"{graph_path(config.root_dir)} names no test run of {app.name}: "
            "its test node has not started (pass --test-run-id to name one)"
        )
    return found


def record_test_run(config: RunConfig, app: Application, test_run_id: str) -> None:
    """A test run started by hand (submit-tests, begin-tests outside the
    scheduler) named on the lane's test node, when <root_dir>/graph.json is
    the config's graph run and holds the node, so that evaluate-tests,
    report, watch and cancel find it as they find the scheduler's."""
    graph = read_graph(config.root_dir)
    if graph is None or graph.run_id != config.run_id:
        return
    build = config.applications[app.name].build_name
    for node in graph.nodes.values():
        if (
            node.role is NodeRole.TEST
            and node.toolchain == config.toolchain
            and node.application == app.name
            and node.build == build
        ):
            node.test_run_id = test_run_id
            write_graph(config.root_dir, graph)
            return


def lane_test_run_dir(
    root_dir: Path,
    graph: TaskGraph | None,
    toolchain: str | None,
    application: str,
    build: str | None,
) -> Path | None:
    """The lane's current test run: the one its test node names (lane_test_node);
    None when it names none."""
    return test_run_dir(root_dir, lane_test_node(graph, toolchain, application, build))


def lane_test_node(
    graph: TaskGraph | None,
    toolchain: str | None,
    application: str,
    build: str | None,
) -> GraphNode | None:
    """The lane's test node that names its current test run: the graph's
    own (a dry-run graph's too: a test run started by hand after `run
    --dry-run` is named there), else the one carried over; None without."""
    if graph is None:
        return None
    for nodes in (graph.nodes, graph.previous_nodes):
        for node in nodes.values():
            if (
                node.role is NodeRole.TEST
                and node.toolchain == toolchain
                and node.application == application
                and node.build == build
                and node.test_run_id is not None
            ):
                return node
    return None


def stage_summaries(
    graph: TaskGraph | None,
    lanes: Iterable[tuple[str | None, str, str | None]],
    *,
    tail: int = RUN_REPORT_CONVENTIONS.default_tail,
    target_ids: set[str] | None = None,
) -> list[StageSummary]:
    """The report's stage lines: each lane's modulefiles, source, build,
    build-finish, and data nodes in that order, deduplicated by node ID
    (optionally scoped to `target_ids`)."""
    nodes = all_nodes(graph)
    seen: set[str] = set()
    summaries: list[StageSummary] = []
    for toolchain, application, build in lanes:
        found = lane_outcomes(graph, toolchain, application, build)
        for role in SESSIONS_CONVENTIONS.stage_roles:
            node = found.get(role)
            if (
                node is not None
                and node.id not in seen
                and (target_ids is None or node.id in target_ids)
            ):
                seen.add(node.id)
                summaries.append(summarize_stage(node, nodes, tail=tail))
    return summaries


def job_script_for_tests(
    scripts_dir: Path,
    app: Application,
    toolchain: str | None,
    build: str | None = None,
) -> Path:
    """The test job script `run` rendered beside the application's test
    stage script:
    <scripts_dir>/04-test-<application>[-<toolchain>][-<build>].sbatch."""
    name = stage_name(Stage.TEST, app.name, toolchain, build=build)
    return (
        scripts_dir / f"{STAGE_CONVENTIONS.script_index[Stage.TEST]:02d}-{name}.sbatch"
    )


def provenance_for_tests(config: RunConfig, app: Application) -> TestProvenance:
    """What a test run of `app` runs against, read now: the config's
    platform, runtime, modulefile and configure flags; the checkout's commit
    and CMake build type; the harness's own identity. A checkout whose
    commit cannot be read (not there yet, not a git checkout) records null
    with a warning — the stage's guard, not this record, is what requires a
    build."""
    section = config.applications[app.name]
    settings = app.settings_model(root_dir=config.checkout_dir(app))
    try:
        commit = settings.commit_sha()
    except ValueError as exc:
        logger.warning("%s; the test run records application_commit: null", exc)
        commit = None
    return TestProvenance(
        platform=config.platform,
        runtime=config.runtime,
        modulefile=section.modulefile,
        build_type=settings.build_type(section.build_dirname),
        cmake_args=" ".join(section.build_flags()) or None,
        application_commit=commit,
        harness_version=harness_version(),
        harness_commit=harness_commit(),
    )


def tests_line(ledger: TestLedger) -> str:
    """An evaluated test run's ledger as the half-line `evaluate-tests`
    prints after its label."""
    line = f"evaluated (exit {ledger.exit_status})"
    counts = ledger.tests
    if counts is None:
        return f"{line}, no junit report"
    return (
        f"{line}, {counts.passed} passed / {counts.failed} failed / "
        f"{counts.skipped} skipped"
    )


def current_layout(root_dir: Path) -> RunLayout:
    """The current run's layout: the run <root_dir>/graph.json names;
    ValueError naming the command that writes it when absent."""
    graph = read_graph(root_dir)
    if graph is None:
        raise ValueError(
            f"{graph_path(root_dir)} does not exist: `ufs-chem-assay run "
            "--config-file=... [--dry-run]` writes it (pass the same --root-dir)"
        )
    return RunLayout(root_dir=root_dir, run_id=graph.run_id)


def run_graph(root_dir: Path, run_id: str) -> TaskGraph:
    """Graph run `run_id`'s task graph, from its own copy under
    <root_dir>/runs/<run id>/; ValueError when the root holds no such run."""
    try:
        graph = read_run_graph(root_dir, run_id)
    except ValidationError:
        raise ValueError(
            f"{run_id!r} is not a graph run id (a plain directory name)"
        ) from None
    if graph is None:
        raise ValueError(
            f"{root_dir} holds no graph run {run_id} (no "
            f"{CONVENTIONS.runs_dirname}/{run_id}/{CONVENTIONS.task_graph})"
        )
    return graph


def load_effective(root_dir: Path, run_id: str | None = None) -> RunConfig:
    """The effective config `run` wrote for the graph run `run_id` (a stage
    script's harness command passes its own), else for the current run;
    ValueError naming the command that writes it when absent."""
    layout = (
        current_layout(root_dir)
        if run_id is None
        else RunLayout(root_dir=root_dir, run_id=run_id)
    )
    effective = layout.effective_config
    if not effective.is_file():
        raise ValueError(
            f"{effective} does not exist: `ufs-chem-assay run --config-file=... "
            f"[--dry-run]` writes it (pass the same --root-dir)"
        )
    return RunConfig.from_yaml(effective, resolve_application=get_application)
