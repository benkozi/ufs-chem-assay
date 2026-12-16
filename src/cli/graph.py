"""Task-graph model, atomic JSON persistence, and DAG builder for `ufs-chem-assay run`.

Each runnable unit (modulefiles fetch, source checkout, build, login-node build
finish, data fetch, application tests, harness submission, and submit-only
resume) is one `GraphNode` with explicit `needs` edges within its toolchain.
Toolchains share zero edges. Omitted stages are contracted transitively so
partial `--stage` runs preserve upstream dependencies among rendered nodes.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from enum import StrEnum, unique
from pathlib import Path

from pydantic import ConfigDict, Field

from applications.base import Application, BuildNode, Stage
from cli.layout import RunLayout
from cli.run_config import ConcurrencySection, ResolvedSession, RunConfig
from cli.selectors import build_configs
from cli.shell import write_script
from cli.stages import (
    STAGE_CONVENTIONS,
    render_build_finish,
    render_modulefiles,
    render_stage,
    stage_name,
    tests_enabled,
)
from logs import get_logger
from models.base import StrictModel
from models.conventions import CONVENTIONS
from platforms import Runtime

logger = get_logger("cli")


@unique
class NodeKind(StrEnum):
    """Where a task-graph node executes."""

    LOCAL = "local"
    SLURM = "slurm"


@unique
class NodeState(StrEnum):
    """Lifecycle state of a task-graph node."""

    PENDING = "pending"
    RUNNING = "running"
    PASSED = "passed"
    FAILED = "failed"
    BLOCKED = "blocked"


class GraphConventions(StrictModel):
    """The task graph's node states that end a node."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    terminal_states: frozenset[NodeState] = Field(
        frozenset({NodeState.PASSED, NodeState.FAILED, NodeState.BLOCKED}),
        description="The node states a node never leaves",
    )


GRAPH_CONVENTIONS = GraphConventions()


@unique
class NodeRole(StrEnum):
    """Logical role of a task-graph node."""

    MODULEFILES = "modulefiles"
    SOURCE = "source"
    BUILD = "build"
    BUILD_FINISH = "build-finish"
    DATA = "data"
    TEST = "test"
    HARNESS = "harness"
    RESUME = "resume"


class GraphNode(StrictModel):
    """One node in a persisted DAG task graph."""

    id: str = Field(
        description="Unique node identifier (script stem, e.g. 02-build-cece-oneapi)"
    )
    script: str = Field(description="Rendered shell script filename (<id>.sh)")
    sbatch_script: str | None = Field(
        default=None,
        description="Rendered Slurm job script filename (<id>.sbatch) for single-job Slurm nodes",
    )
    role: NodeRole = Field(description="Logical role of this node in the pipeline")
    stage: Stage = Field(
        description="Pipeline stage this node belongs to (MODULEFILES -> source, BUILD_FINISH -> build)"
    )
    application: str | None = Field(
        default=None,
        description="Application registry name; None for toolchain-wide modulefiles nodes",
    )
    toolchain: str | None = Field(
        default=None, description="Toolchain name; None for configs without toolchains"
    )
    build: str | None = Field(
        default=None,
        description="Build variant name; None for unnamed builds and non-build-variant nodes",
    )
    session: str | None = Field(
        default=None, description="Session name for per-session nodes; None otherwise"
    )
    kind: NodeKind = Field(description="Execution kind: local process or Slurm job")
    qos: str | None = Field(
        default=None,
        description="Effective Slurm QOS when kind is slurm; None for local nodes",
    )
    timeout_s: int | None = Field(
        default=None,
        gt=0,
        description="Per-job runtime timeout in seconds for single-job Slurm build/test nodes",
    )
    queue_wait_s: int | None = Field(
        default=None,
        gt=0,
        description="Maximum Slurm queue wait in seconds for single-job Slurm build/test nodes",
    )
    needs: list[str] = Field(
        default_factory=list,
        description="IDs of upstream nodes that must pass before this node may start",
    )
    state: NodeState = Field(
        default=NodeState.PENDING, description="Current lifecycle state of this node"
    )
    blocked_by: str | None = Field(
        default=None,
        description="Upstream node ID that caused this node to enter the blocked state",
    )
    exit_status: int | None = Field(
        default=None, description="Process or Slurm job exit status once finished"
    )
    detail: str | None = Field(
        default=None, description="Short human-readable detail on failure or state"
    )
    started_at: datetime | None = Field(
        default=None, description="UTC timestamp when execution started"
    )
    finished_at: datetime | None = Field(
        default=None, description="UTC timestamp when execution finished"
    )
    log: Path | None = Field(
        default=None,
        description=(
            "Path to the node's log file under its graph run's "
            "<root_dir>/runs/<run id>/logs"
        ),
    )
    host: str | None = Field(
        default=None, description="Hostname where a local node process was launched"
    )
    pid: int | None = Field(
        default=None, description="Process ID of a launched local node"
    )
    exit_file: Path | None = Field(
        default=None,
        description="Path to the sidecar file recording a local node's exit code",
    )
    job_id: str | None = Field(
        default=None, description="Slurm job ID for a single-job Slurm node"
    )
    cluster: str | None = Field(
        default=None, description="Slurm cluster name for a single-job Slurm node"
    )
    run_id: str = Field(
        description="ULID of the `run` invocation that created this node"
    )
    test_run_id: str | None = Field(
        default=None,
        description=(
            "A test node: the ULID of the test run its latest start made "
            "(runs/<run_id>/tests/…/<test_run_id>/); null before it starts"
        ),
    )
    session_root: Path | None = Field(
        default=None,
        description=(
            "A harness or resume node: its session's output root, "
            "<root_dir>/runs/<graph run id>/sessions/…, under the graph run "
            "whose harness node started the session; null for other nodes"
        ),
    )


class TaskGraph(StrictModel):
    """Persisted DAG task graph written to `<root_dir>/graph.json`."""

    schema_version: int = Field(default=1, description="Task-graph JSON schema version")
    run_id: str = Field(
        description="ULID of the `run` invocation that wrote this graph"
    )
    created_at: datetime = Field(
        description="UTC timestamp when this graph was created"
    )
    root_id: str | None = Field(
        default=None,
        description="The id of the root it ran on (<root_dir>/root.yaml); None in a graph written before roots had one",
    )
    dry_run: bool = Field(
        default=False,
        description="True when written by `--dry-run`; dry-run graphs are never carried into previous_nodes",
    )
    concurrency: ConcurrencySection = Field(
        default_factory=ConcurrencySection,
        description="Local and per-QOS Slurm concurrency caps for executing this graph",
    )
    nodes: dict[str, GraphNode] = Field(
        default_factory=dict,
        description="Active nodes of this run, keyed by node ID in topological order",
    )
    previous_nodes: dict[str, GraphNode] = Field(
        default_factory=dict,
        description="Terminal nodes carried over from earlier non-dry-run graphs",
    )


def graph_path(root_dir: Path) -> Path:
    """Path to the persisted task graph under `root_dir`."""
    return root_dir / CONVENTIONS.task_graph


def read_graph(root_dir: Path) -> TaskGraph | None:
    """Read and validate `<root_dir>/graph.json`; return None if absent.

    Raises ValueError naming the path when the file contains invalid JSON or
    fails TaskGraph validation.
    """
    return _read_graph_file(graph_path(root_dir))


def read_run_graph(root_dir: Path, run_id: str) -> TaskGraph | None:
    """Read and validate graph run `run_id`'s own copy of its task graph,
    `<root_dir>/runs/<run id>/graph.json`, as the run left it; None if
    absent. ValueError for a run id that is not a plain directory name or a
    file that is not a task graph."""
    return _read_graph_file(RunLayout(root_dir=root_dir, run_id=run_id).graph_copy)


def _read_graph_file(path: Path) -> TaskGraph | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text())
        return TaskGraph.model_validate(data)
    except (
        ValueError
    ) as exc:  # json.JSONDecodeError and ValidationError are ValueErrors
        raise ValueError(f"{path}: not a task graph ({exc})") from exc


def write_graph(root_dir: Path, graph: TaskGraph) -> Path:
    """Atomically write `graph` as pretty-printed JSON to the run's own copy,
    `<root_dir>/runs/<run id>/graph.json`, then to the pointer
    `<root_dir>/graph.json`; returns the pointer. The copy is always the
    run's latest state, so it holds the graph as the run ended."""
    text = json.dumps(graph.model_dump(mode="json"), indent=2) + "\n"
    _write_atomically(
        RunLayout(root_dir=root_dir, run_id=graph.run_id).graph_copy, text
    )
    path = graph_path(root_dir)
    _write_atomically(path, text)
    return path


def _write_atomically(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def target_closure(graph: TaskGraph, selected_ids: set[str]) -> set[str]:
    """Return `selected_ids` union all transitive `needs` ancestors present in `graph.nodes`."""
    closure = set(selected_ids)
    stack = list(selected_ids)
    while stack:
        node_id = stack.pop()
        node = graph.nodes.get(node_id)
        if node is not None:
            for parent_id in node.needs:
                if parent_id in graph.nodes and parent_id not in closure:
                    closure.add(parent_id)
                    stack.append(parent_id)
    return closure


def _apps_for(applications: list[Application], stage: Stage) -> list[Application]:
    return [app for app in applications if stage in app.stages]


def _stage_node_id(
    stage: Stage,
    application: str,
    toolchain: str | None = None,
    *,
    session: str | None = None,
    build: str | None = None,
) -> str:
    name = stage_name(stage, application, toolchain, session=session, build=build)
    return f"{STAGE_CONVENTIONS.script_index[stage]:02d}-{name}"


def _build_finish_node_id(
    application: str,
    toolchain: str | None = None,
    *,
    build: str | None = None,
) -> str:
    parts = ["build-finish", application, toolchain, build]
    name = "-".join(part for part in parts if part is not None)
    return f"{STAGE_CONVENTIONS.script_index[Stage.BUILD]:02d}-{name}"


def _canonical_parents_for_toolchain(
    tc_config: RunConfig,
    applications: list[Application],
    sessions: list[ResolvedSession],
    requested_builds: list[str] | None,
) -> dict[str, list[str]]:
    """Build the full-pipeline parent adjacency map for one toolchain."""
    tc = tc_config.toolchain
    canonical: dict[str, list[str]] = {}
    mod_id: str | None = None
    if tc is not None and tc_config.modulefiles_repo is not None:
        mod_id = f"00-modulefiles-{tc}"
        canonical[mod_id] = []

    for app in applications:
        source_id = (
            _stage_node_id(Stage.SOURCE, app.name, tc)
            if Stage.SOURCE in app.stages
            else None
        )
        if source_id is not None:
            canonical[source_id] = []

        prev_self_scheduled_test: str | None = None
        for variant in build_configs(tc_config, app, requested_builds):
            section = variant.applications[app.name]
            build_name = section.build_name
            build_id = _stage_node_id(Stage.BUILD, app.name, tc, build=build_name)
            build_parents: list[str] = []
            if mod_id is not None:
                build_parents.append(mod_id)
            if source_id is not None:
                build_parents.append(source_id)
            for req in app.requires_applications:
                build_parents.append(_stage_node_id(Stage.SOURCE, req, tc))
            canonical[build_id] = build_parents

            if app.build_finish_lines(variant, section):
                finish_id = _build_finish_node_id(app.name, tc, build=build_name)
                canonical[finish_id] = [build_id]
                post_build_id = finish_id
            else:
                post_build_id = build_id

            test_id = _stage_node_id(Stage.TEST, app.name, tc, build=build_name)
            test_parents = [post_build_id]
            plan = app.test_plan(section, "junit") if Stage.TEST in app.stages else None
            if plan is not None and plan.self_scheduled:
                if prev_self_scheduled_test is not None:
                    test_parents.append(prev_self_scheduled_test)
                prev_self_scheduled_test = test_id
            canonical[test_id] = test_parents

        data_id = _stage_node_id(Stage.DATA, app.name, tc)
        canonical[data_id] = [source_id] if source_id is not None else []

        app_section = tc_config.applications[app.name]
        unnamed_build_id = _stage_node_id(Stage.BUILD, app.name, tc)
        unnamed_post_build = (
            _build_finish_node_id(app.name, tc)
            if app.build_finish_lines(tc_config, app_section)
            else unnamed_build_id
        )
        harness_parents: list[str] = []
        if Stage.BUILD in app.stages:
            harness_parents.append(unnamed_post_build)
        if Stage.DATA in app.stages:
            harness_parents.append(data_id)

        for session in sessions:
            harness_id = _stage_node_id(
                Stage.HARNESS, app.name, tc, session=session.name
            )
            canonical[harness_id] = list(harness_parents)
            resume_id = _stage_node_id(Stage.RESUME, app.name, tc, session=session.name)
            canonical[resume_id] = [harness_id]

    return canonical


def _contract_needs(
    node_id: str,
    canonical_parents: dict[str, list[str]],
    rendered_ids: set[str],
) -> list[str]:
    """Resolve `node_id`'s direct needs among `rendered_ids`, contracting omitted ancestors."""
    resolved: list[str] = []
    seen: set[str] = set()

    def visit(parent_id: str) -> None:
        if parent_id in seen:
            return
        seen.add(parent_id)
        if parent_id in rendered_ids:
            resolved.append(parent_id)
            return
        for grandparent_id in canonical_parents.get(parent_id, ()):
            visit(grandparent_id)

    for parent_id in canonical_parents.get(node_id, ()):
        visit(parent_id)
    return resolved


class _TaskGraphBuilder:
    """Assemble rendered stage scripts and contracted DAG edges into a `TaskGraph`."""

    def __init__(
        self,
        config: RunConfig,
        builds: list[RunConfig],
        applications: list[Application],
        sessions: list[ResolvedSession],
        stages: list[Stage],
        requested_builds: list[str] | None,
        scripts_dir: Path,
        *,
        run_id: str,
        dry_run: bool,
        previous: TaskGraph | None = None,
    ) -> None:
        self._config = config
        self._builds = builds
        self._applications = applications
        self._sessions = sessions
        self._stages = stages
        self._requested_builds = requested_builds
        self._scripts_dir = scripts_dir
        self._run_id = run_id
        self._dry_run = dry_run
        self._previous = previous
        self._shared_data_emitted = False

    def build(self) -> TaskGraph:
        nodes: dict[str, GraphNode] = {}
        for tc_config in self._builds:
            nodes.update(self._build_toolchain(tc_config))
        return TaskGraph(
            run_id=self._run_id,
            created_at=datetime.now(UTC),
            dry_run=self._dry_run,
            concurrency=self._config.concurrency,
            nodes=nodes,
            previous_nodes=self._carry_over_previous(nodes),
        )

    def _build_toolchain(self, tc_config: RunConfig) -> dict[str, GraphNode]:
        tc_nodes: dict[str, GraphNode] = {}
        if Stage.SOURCE in self._stages:
            self._add_modulefiles(tc_config, tc_nodes)
            self._add_source(tc_config, tc_nodes)
        if Stage.BUILD in self._stages:
            self._add_build(tc_config, tc_nodes)
        if Stage.DATA in self._stages:
            self._add_data(tc_config, tc_nodes)
        if Stage.TEST in self._stages:
            self._add_test(tc_config, tc_nodes)
        if Stage.HARNESS in self._stages:
            self._add_harness(tc_config, tc_nodes)
        if Stage.HARNESS in self._stages or Stage.RESUME in self._stages:
            self._add_resume(tc_config, tc_nodes)

        canonical = _canonical_parents_for_toolchain(
            tc_config, self._applications, self._sessions, self._requested_builds
        )
        rendered_ids = set(tc_nodes)
        for node_id, node in tc_nodes.items():
            node.needs = _contract_needs(node_id, canonical, rendered_ids)
        return tc_nodes

    def _add_modulefiles(
        self, tc_config: RunConfig, tc_nodes: dict[str, GraphNode]
    ) -> None:
        if tc_config.modulefiles_repo is None:
            return
        mod_script = render_modulefiles(tc_config)
        assert mod_script is not None
        path = write_script(mod_script, self._scripts_dir, 0)
        logger.info("wrote %s", path)
        tc_nodes[path.stem] = GraphNode(
            id=path.stem,
            script=path.name,
            role=NodeRole.MODULEFILES,
            stage=Stage.SOURCE,
            application=None,
            toolchain=tc_config.toolchain,
            kind=NodeKind.LOCAL,
            run_id=self._run_id,
        )

    def _add_source(self, tc_config: RunConfig, tc_nodes: dict[str, GraphNode]) -> None:
        for app in _apps_for(self._applications, Stage.SOURCE):
            path = write_script(
                render_stage(Stage.SOURCE, tc_config, app),
                self._scripts_dir,
                STAGE_CONVENTIONS.script_index[Stage.SOURCE],
            )
            logger.info("wrote %s", path)
            tc_nodes[path.stem] = GraphNode(
                id=path.stem,
                script=path.name,
                role=NodeRole.SOURCE,
                stage=Stage.SOURCE,
                application=app.name,
                toolchain=tc_config.toolchain,
                kind=NodeKind.LOCAL,
                run_id=self._run_id,
            )

    def _add_build(self, tc_config: RunConfig, tc_nodes: dict[str, GraphNode]) -> None:
        tc = tc_config.toolchain
        for app in _apps_for(self._applications, Stage.BUILD):
            for variant in build_configs(tc_config, app, self._requested_builds):
                section = variant.applications[app.name]
                path = write_script(
                    render_stage(Stage.BUILD, variant, app),
                    self._scripts_dir,
                    STAGE_CONVENTIONS.script_index[Stage.BUILD],
                )
                logger.info("wrote %s", path)
                node_id = path.stem
                is_slurm = (
                    tc_config.runtime is Runtime.SLURM
                    and section.build_node is BuildNode.COMPUTE
                )
                if is_slurm:
                    assert tc_config.slurm is not None
                tc_nodes[node_id] = GraphNode(
                    id=node_id,
                    script=path.name,
                    sbatch_script=f"{node_id}.sbatch" if is_slurm else None,
                    role=NodeRole.BUILD,
                    stage=Stage.BUILD,
                    application=app.name,
                    toolchain=tc,
                    build=section.build_name,
                    kind=NodeKind.SLURM if is_slurm else NodeKind.LOCAL,
                    qos=tc_config.slurm.qos if is_slurm and tc_config.slurm else None,
                    timeout_s=section.build_minutes * 60 if is_slurm else None,
                    queue_wait_s=(
                        tc_config.slurm.queue_wait_s
                        if is_slurm and tc_config.slurm
                        else None
                    ),
                    run_id=self._run_id,
                )

                finish_script = render_build_finish(variant, app)
                if finish_script is not None:
                    finish_path = write_script(
                        finish_script,
                        self._scripts_dir,
                        STAGE_CONVENTIONS.script_index[Stage.BUILD],
                    )
                    logger.info("wrote %s", finish_path)
                    tc_nodes[finish_path.stem] = GraphNode(
                        id=finish_path.stem,
                        script=finish_path.name,
                        role=NodeRole.BUILD_FINISH,
                        stage=Stage.BUILD,
                        application=app.name,
                        toolchain=tc,
                        build=section.build_name,
                        kind=NodeKind.LOCAL,
                        run_id=self._run_id,
                    )

    def _add_data(self, tc_config: RunConfig, tc_nodes: dict[str, GraphNode]) -> None:
        for app in _apps_for(self._applications, Stage.DATA):
            shared = not self._shared_data_emitted
            self._shared_data_emitted = True
            path = write_script(
                render_stage(
                    Stage.DATA,
                    tc_config,
                    app,
                    shared_data=shared,
                    sessions=self._sessions,
                ),
                self._scripts_dir,
                STAGE_CONVENTIONS.script_index[Stage.DATA],
            )
            logger.info("wrote %s", path)
            tc_nodes[path.stem] = GraphNode(
                id=path.stem,
                script=path.name,
                role=NodeRole.DATA,
                stage=Stage.DATA,
                application=app.name,
                toolchain=tc_config.toolchain,
                kind=NodeKind.LOCAL,
                run_id=self._run_id,
            )

    def _add_test(self, tc_config: RunConfig, tc_nodes: dict[str, GraphNode]) -> None:
        tc = tc_config.toolchain
        for app in _apps_for(self._applications, Stage.TEST):
            for variant in build_configs(tc_config, app, self._requested_builds):
                if not tests_enabled(variant, app):
                    continue
                section = variant.applications[app.name]
                script = render_stage(Stage.TEST, variant, app)
                path = write_script(
                    script,
                    self._scripts_dir,
                    STAGE_CONVENTIONS.script_index[Stage.TEST],
                )
                logger.info("wrote %s", path)
                node_id = path.stem
                is_slurm = ".sbatch" in script.attachments
                if is_slurm:
                    assert tc_config.slurm is not None
                tc_nodes[node_id] = GraphNode(
                    id=node_id,
                    script=path.name,
                    sbatch_script=f"{node_id}.sbatch" if is_slurm else None,
                    role=NodeRole.TEST,
                    stage=Stage.TEST,
                    application=app.name,
                    toolchain=tc,
                    build=section.build_name,
                    kind=NodeKind.SLURM if is_slurm else NodeKind.LOCAL,
                    qos=tc_config.slurm.qos if is_slurm and tc_config.slurm else None,
                    timeout_s=section.tests.minutes * 60 if is_slurm else None,
                    queue_wait_s=(
                        tc_config.slurm.queue_wait_s
                        if is_slurm and tc_config.slurm
                        else None
                    ),
                    run_id=self._run_id,
                )

    def _harness_run_id(
        self, tc_config: RunConfig, app: Application, session: ResolvedSession
    ) -> str:
        """The graph run whose harness node starts (this run) or started
        (an earlier run's, carried over) the session a resume node resumes.
        ValueError when a resume-only run has no such node to resume."""
        if Stage.HARNESS in self._stages:
            return self._run_id
        harness_id = _stage_node_id(
            Stage.HARNESS, app.name, tc_config.toolchain, session=session.name
        )
        previous = self._previous
        earlier: dict[str, GraphNode] = {}
        if previous is not None:
            earlier = (
                dict(previous.previous_nodes)
                if previous.dry_run
                else {**previous.previous_nodes, **previous.nodes}
            )
        if harness_id not in earlier:
            raise ValueError(
                f"nothing to resume: no earlier {harness_id} under "
                f"{tc_config.root_dir} (run the harness stage first)"
            )
        return earlier[harness_id].run_id

    def _add_harness(
        self, tc_config: RunConfig, tc_nodes: dict[str, GraphNode]
    ) -> None:
        for app in _apps_for(self._applications, Stage.HARNESS):
            for session in self._sessions:
                path = write_script(
                    render_stage(
                        Stage.HARNESS,
                        tc_config,
                        app,
                        session,
                        graph_run_id=self._run_id,
                    ),
                    self._scripts_dir,
                    STAGE_CONVENTIONS.script_index[Stage.HARNESS],
                )
                logger.info("wrote %s", path)
                if session.harness.submit_only:
                    assert session.slurm is not None
                    kind = NodeKind.SLURM
                    qos: str | None = session.slurm.qos
                else:
                    kind = NodeKind.LOCAL
                    qos = None
                tc_nodes[path.stem] = GraphNode(
                    id=path.stem,
                    script=path.name,
                    role=NodeRole.HARNESS,
                    stage=Stage.HARNESS,
                    application=app.name,
                    toolchain=tc_config.toolchain,
                    session=session.name,
                    kind=kind,
                    qos=qos,
                    run_id=self._run_id,
                    session_root=tc_config.session_output_root(
                        app, session, graph_run_id=self._run_id
                    ),
                )

    def _add_resume(self, tc_config: RunConfig, tc_nodes: dict[str, GraphNode]) -> None:
        for app in _apps_for(self._applications, Stage.RESUME):
            for session in self._sessions:
                if not session.harness.submit_only:
                    continue
                harness_run_id = self._harness_run_id(tc_config, app, session)
                path = write_script(
                    render_stage(
                        Stage.RESUME,
                        tc_config,
                        app,
                        session,
                        graph_run_id=harness_run_id,
                    ),
                    self._scripts_dir,
                    STAGE_CONVENTIONS.script_index[Stage.RESUME],
                )
                logger.info("wrote %s", path)
                tc_nodes[path.stem] = GraphNode(
                    id=path.stem,
                    script=path.name,
                    role=NodeRole.RESUME,
                    stage=Stage.RESUME,
                    application=app.name,
                    toolchain=tc_config.toolchain,
                    session=session.name,
                    kind=NodeKind.LOCAL,
                    run_id=self._run_id,
                    session_root=tc_config.session_output_root(
                        app, session, graph_run_id=harness_run_id
                    ),
                )

    def _carry_over_previous(self, nodes: dict[str, GraphNode]) -> dict[str, GraphNode]:
        if self._previous is None:
            return {}
        combined = (
            dict(self._previous.previous_nodes)
            if self._previous.dry_run
            else {**self._previous.previous_nodes, **self._previous.nodes}
        )
        return {
            node_id: node
            for node_id, node in combined.items()
            if (self._dry_run or node_id not in nodes)
            and node.state in GRAPH_CONVENTIONS.terminal_states
        }


def build_task_graph(
    config: RunConfig,
    builds: list[RunConfig],
    applications: list[Application],
    sessions: list[ResolvedSession],
    stages: list[Stage],
    requested_builds: list[str] | None,
    scripts_dir: Path,
    *,
    run_id: str,
    dry_run: bool,
    previous: TaskGraph | None = None,
) -> TaskGraph:
    """Render stage scripts for every selected toolchain and assemble the DAG `TaskGraph`."""
    return _TaskGraphBuilder(
        config,
        builds,
        applications,
        sessions,
        stages,
        requested_builds,
        scripts_dir,
        run_id=run_id,
        dry_run=dry_run,
        previous=previous,
    ).build()
