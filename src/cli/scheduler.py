"""DAG task-graph scheduler: detached local workers, Slurm polling, concurrency
caps, failure-to-blocked propagation, and cancellation.

Every tick reconciles running nodes (reaping local exit-code sidecar files and
polling `squeue` once per cluster across all active Slurm jobs), propagates
failures to downstream `BLOCKED` nodes, starts ready `PENDING` nodes within
local and per-QOS concurrency caps, and persists `<root_dir>/graph.json`
atomically.
"""

from __future__ import annotations

import contextlib
import os
import signal
import socket
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import ConfigDict, Field
from ulid import ULID

import apptests
from applications.base import Application
from applications.registry import get_application
from benchmarks import slurm_accounting
from cli.graph import (
    GraphNode,
    NodeKind,
    NodeRole,
    NodeState,
    TaskGraph,
    write_graph,
)
from cli.layout import LAYOUT_CONVENTIONS, RunLayout
from cli.run_config import RunConfig
from cli.sessions import (
    job_script_for_tests,
    new_test_run,
    provenance_for_tests,
    test_run_dir,
)
from cli.shell import create_log, log_header
from cli.stages import STAGE_CONVENTIONS
from jobs import (
    JobLedger,
    SlurmSubmissionError,
    by_cluster,
    queue_states,
    read_ledger,
    scancel,
    submit_job,
)
from logs import get_logger
from models.base import StrictModel


class SchedulerConventions(StrictModel):
    """How the local scheduler runs a worker."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    local_worker_cmd: str = Field(
        '"$1"; rc=$?; printf "%d\\n" "$rc" > "$2.tmp" && mv -f "$2.tmp" "$2"; exit "$rc"',
        description=(
            "The shell a local worker runs its script under: the script ($1), its exit"
            " status written atomically to $2"
        ),
    )


SCHEDULER_CONVENTIONS = SchedulerConventions()


logger = get_logger("cli")

Clock = Callable[[], datetime]


def _clock(now: Clock | None) -> Clock:
    return (lambda: datetime.now(UTC)) if now is None else now


def _toolchain_config(config: RunConfig, node: GraphNode) -> RunConfig:
    return (
        config.for_toolchain(node.toolchain) if node.toolchain is not None else config
    )


def _variant_and_app(
    config: RunConfig, node: GraphNode
) -> tuple[RunConfig, Application]:
    assert node.application is not None
    tc_config = _toolchain_config(config, node)
    app = get_application(node.application)
    return tc_config.for_build(app.name, node.build), app


def _node_session_root(node: GraphNode) -> Path:
    """A harness or resume node's session root, as the graph recorded it."""
    if node.session_root is None:
        raise ValueError(f"{node.id} records no session root")
    return node.session_root


def _try_read_ledger(sroot: Path) -> JobLedger | None:
    try:
        return read_ledger(sroot)
    except ValueError:
        return None


def _pid_alive(pid: int) -> bool:
    try:
        reaped, _ = os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        pass
    else:
        return reaped == 0
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _finish_from_exit_file(node: GraphNode, clock: Clock) -> None:
    assert node.exit_file is not None
    rc = int(node.exit_file.read_text().strip())
    node.exit_file.unlink(missing_ok=True)
    if node.pid is not None:
        with contextlib.suppress(ChildProcessError):
            os.waitpid(node.pid, os.WNOHANG)
    node.pid = None
    node.host = None
    node.exit_file = None

    if node.role is NodeRole.HARNESS and node.kind is NodeKind.SLURM:
        if rc != 0:
            node.state = NodeState.FAILED
            node.exit_status = rc
            node.finished_at = clock()
            return
        ledger = _try_read_ledger(_node_session_root(node))
        if ledger is None or not ledger.jobs:
            node.state = NodeState.PASSED
            node.exit_status = 0
            node.finished_at = clock()
        return

    if node.role is NodeRole.RESUME:
        ledger = _try_read_ledger(_node_session_root(node))
        if (
            rc == 0
            and ledger is not None
            and ledger.evaluated_at is not None
            and ledger.exit_status == 0
        ):
            node.state = NodeState.PASSED
            node.exit_status = 0
        else:
            node.state = NodeState.FAILED
            node.exit_status = (
                ledger.exit_status if ledger and ledger.exit_status else rc
            ) or 1
        node.finished_at = clock()
        return

    node.state = NodeState.PASSED if rc == 0 else NodeState.FAILED
    node.exit_status = rc
    node.finished_at = clock()


def _reap_local_worker(node: GraphNode, clock: Clock, hostname: str) -> bool:
    assert node.pid is not None
    if node.exit_file is not None and node.exit_file.is_file():
        _finish_from_exit_file(node, clock)
        return True
    if node.host != hostname:
        return False
    if _pid_alive(node.pid):
        return False
    if node.exit_file is not None and node.exit_file.is_file():
        _finish_from_exit_file(node, clock)
        return True
    pid, host = node.pid, node.host
    node.pid = None
    node.host = None
    node.exit_file = None
    node.state = NodeState.FAILED
    node.exit_status = 1
    node.detail = f"local worker pid {pid} on {host} exited without recording status"
    node.finished_at = clock()
    return True


def _poll_slurm_nodes(
    graph: TaskGraph,
) -> tuple[dict[str, str], dict[str, JobLedger | None]]:
    pairs: list[tuple[str, str | None]] = []
    harness_ledgers: dict[str, JobLedger | None] = {}
    for node in graph.nodes.values():
        if node.state is not NodeState.RUNNING or node.kind is not NodeKind.SLURM:
            continue
        if node.role in (NodeRole.BUILD, NodeRole.TEST) and node.job_id is not None:
            pairs.append((node.job_id, node.cluster))
        elif node.role is NodeRole.HARNESS and node.pid is None:
            ledger = _try_read_ledger(_node_session_root(node))
            harness_ledgers[node.id] = ledger
            if ledger is not None:
                pairs.extend((j.job_id, j.cluster) for j in ledger.jobs)
    states: dict[str, str] = {}
    for cluster, ids in by_cluster(pairs).items():
        states.update(queue_states(ids, clusters=cluster))
    return states, harness_ledgers


def _cancel_if_overdue(node: GraphNode, now_dt: datetime) -> None:
    if (
        node.job_id is None
        or node.started_at is None
        or node.timeout_s is None
        or node.queue_wait_s is None
    ):
        return
    deadline = node.started_at + timedelta(seconds=node.timeout_s + node.queue_wait_s)
    if deadline <= now_dt:
        logger.error(
            "job %s (%s) still queued past its deadline %s; cancelling",
            node.job_id,
            node.id,
            deadline.isoformat(),
        )
        scancel([node.job_id], clusters=node.cluster)


def _judge_slurm_build(
    config: RunConfig, node: GraphNode, states: dict[str, str], clock: Clock
) -> bool:
    assert node.job_id is not None
    if node.job_id in states:
        _cancel_if_overdue(node, clock())
        return False
    accounting = slurm_accounting(node.job_id, clusters=node.cluster)
    if accounting is not None:
        if accounting.completed and accounting.exit_code == 0:
            node.state = NodeState.PASSED
            node.exit_status = 0
        else:
            node.state = NodeState.FAILED
            node.exit_status = accounting.exit_code or 1
            node.detail = f"Slurm {accounting.state} (exit {accounting.exit_code})"
    else:
        variant, app = _variant_and_app(config, node)
        section = variant.applications[app.name]
        marker = (
            variant.checkout_dir(app)
            / section.build_dirname
            / STAGE_CONVENTIONS.build_ok_marker
        )
        if marker.is_file():
            node.state = NodeState.PASSED
            node.exit_status = 0
        else:
            node.state = NodeState.FAILED
            node.exit_status = 1
            node.detail = f"no sacct record for job {node.job_id} and {STAGE_CONVENTIONS.build_ok_marker} missing"
    node.finished_at = clock()
    return True


def _judge_slurm_test(
    root_dir: Path,
    config: RunConfig,
    node: GraphNode,
    states: dict[str, str],
    clock: Clock,
) -> bool:
    assert node.job_id is not None
    if node.job_id in states:
        _cancel_if_overdue(node, clock())
        return False
    variant, app = _variant_and_app(config, node)
    run_dir = test_run_dir(root_dir, node)
    assert run_dir is not None, "a submitted test node names its test run"
    try:
        evaluated = apptests.evaluate(run_dir, variant.tests_root(app), left_queue=True)
    except ValueError as exc:
        node.state = NodeState.FAILED
        node.exit_status = 1
        node.detail = str(exc)
    else:
        if evaluated.exit_status == 0:
            node.state = NodeState.PASSED
            node.exit_status = 0
        else:
            node.state = NodeState.FAILED
            node.exit_status = evaluated.exit_status
    node.finished_at = clock()
    return True


def _judge_slurm_harness(
    node: GraphNode,
    ledger: JobLedger | None,
    states: dict[str, str],
    clock: Clock,
) -> bool:
    jobs = ledger.jobs if ledger is not None else []
    now_dt = clock()
    overdue = [
        (j.job_id, j.cluster)
        for j in jobs
        if j.job_id in states and now_dt >= j.deadline
    ]
    for cluster, ids in by_cluster(overdue).items():
        logger.error(
            "harness %s job(s) %s still queued past deadline; cancelling",
            node.id,
            ",".join(ids),
        )
        scancel(ids, clusters=cluster)
    if not any(j.job_id in states for j in jobs):
        node.state = NodeState.PASSED
        node.exit_status = 0
        node.finished_at = clock()
        return True
    return False


def _propagate_blocked(graph: TaskGraph, clock: Clock) -> bool:
    changed = False
    for node in graph.nodes.values():
        if node.state is not NodeState.PENDING:
            continue
        for dep_id in node.needs:
            dep = graph.nodes[dep_id]
            if dep.state in (NodeState.FAILED, NodeState.BLOCKED):
                root_cause = dep_id if dep.state is NodeState.FAILED else dep.blocked_by
                node.state = NodeState.BLOCKED
                node.blocked_by = root_cause
                node.finished_at = clock()
                changed = True
                break
    return changed


def _reconcile_graph(
    root_dir: Path,
    config: RunConfig,
    graph: TaskGraph,
    *,
    now: Clock | None = None,
) -> tuple[bool, dict[str, str], dict[str, JobLedger | None]]:
    clock = _clock(now)
    hostname = socket.gethostname()
    changed = False

    for node in graph.nodes.values():
        if (
            node.state is NodeState.RUNNING
            and node.pid is not None
            and _reap_local_worker(node, clock, hostname)
        ):
            changed = True

    states, harness_ledgers = _poll_slurm_nodes(graph)
    for node in graph.nodes.values():
        if node.state is not NodeState.RUNNING or node.kind is not NodeKind.SLURM:
            continue
        if node.role is NodeRole.BUILD:
            if _judge_slurm_build(config, node, states, clock):
                changed = True
        elif node.role is NodeRole.TEST:
            if _judge_slurm_test(root_dir, config, node, states, clock):
                changed = True
        elif (
            node.role is NodeRole.HARNESS
            and node.pid is None
            and _judge_slurm_harness(node, harness_ledgers.get(node.id), states, clock)
        ):
            changed = True

    if _propagate_blocked(graph, clock):
        changed = True
    if changed:
        write_graph(root_dir, graph)
    return changed, states, harness_ledgers


def reconcile_graph(
    root_dir: Path,
    config: RunConfig,
    graph: TaskGraph,
    *,
    now: Clock | None = None,
) -> bool:
    """Reap finished local workers, poll active Slurm jobs once per cluster,
    propagate failures to `BLOCKED`, and persist `graph.json` when anything
    changed."""
    changed, _, _ = _reconcile_graph(root_dir, config, graph, now=now)
    return changed


def _spawn_local_worker(
    root_dir: Path, graph: TaskGraph, node: GraphNode, clock: Clock
) -> None:
    layout = RunLayout(root_dir=root_dir, run_id=graph.run_id)
    logs_dir = layout.logs_dir
    script_path = layout.scripts_dir / node.script
    log_file = create_log(logs_dir, node.id, clock())
    exit_file = logs_dir / f".{node.id}.exit"
    exit_file.unlink(missing_ok=True)
    env = {**os.environ, LAYOUT_CONVENTIONS.graph_run_id_env: graph.run_id}
    if node.role is NodeRole.TEST:
        # A test run in place: its id exists before the stage writes anything
        # (the script's begin-tests takes it); each start is a new run.
        node.test_run_id = str(ULID())
        env[LAYOUT_CONVENTIONS.test_run_id_env] = node.test_run_id
    with open(log_file, "wb") as log_handle:
        log_handle.write(log_header(script_path, graph.run_id).encode())
        log_handle.flush()
        proc = subprocess.Popen(
            [
                "bash",
                "-c",
                SCHEDULER_CONVENTIONS.local_worker_cmd,
                "_",
                str(script_path),
                str(exit_file),
            ],
            start_new_session=True,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )
    node.state = NodeState.RUNNING
    node.host = socket.gethostname()
    node.pid = proc.pid
    node.log = log_file
    node.exit_file = exit_file
    node.started_at = clock()
    write_graph(root_dir, graph)


def _qos_allows(graph: TaskGraph, active_qos: dict[str, int], qos: str | None) -> bool:
    if qos is None or qos not in graph.concurrency.qos:
        return True
    return active_qos.get(qos, 0) < graph.concurrency.qos[qos]


def _active_counts(
    graph: TaskGraph,
    states: dict[str, str] | None,
    harness_ledgers: dict[str, JobLedger | None] | None,
) -> tuple[int, dict[str, int]]:
    active_local = 0
    active_qos: dict[str, int] = {}
    need_phase_b = any(
        n.state is NodeState.RUNNING
        and n.kind is NodeKind.SLURM
        and n.role is NodeRole.HARNESS
        and n.pid is None
        for n in graph.nodes.values()
    )
    if need_phase_b and (states is None or harness_ledgers is None):
        states, harness_ledgers = _poll_slurm_nodes(graph)
    polled_states = states or {}
    polled_ledgers = harness_ledgers or {}

    for node in graph.nodes.values():
        if node.state is not NodeState.RUNNING:
            continue
        if node.pid is not None:
            active_local += 1
        if node.kind is NodeKind.SLURM and node.qos is not None:
            if node.role in (NodeRole.BUILD, NodeRole.TEST) or node.pid is not None:
                active_qos[node.qos] = active_qos.get(node.qos, 0) + 1
            elif node.role is NodeRole.HARNESS:
                ledger = polled_ledgers.get(node.id)
                count = (
                    sum(1 for j in ledger.jobs if j.job_id in polled_states)
                    if ledger is not None
                    else 0
                )
                active_qos[node.qos] = active_qos.get(node.qos, 0) + count
    return active_local, active_qos


def _start_slurm_build(
    root_dir: Path, config: RunConfig, node: GraphNode, clock: Clock
) -> bool:
    layout = RunLayout(root_dir=root_dir, run_id=node.run_id)
    scripts_dir = layout.scripts_dir
    logs_dir = layout.logs_dir
    variant, app = _variant_and_app(config, node)
    section = variant.applications[app.name]
    checkout = variant.checkout_dir(app)
    checkout.mkdir(parents=True, exist_ok=True)
    (checkout / section.build_dirname / STAGE_CONVENTIONS.build_ok_marker).unlink(
        missing_ok=True
    )
    logs_dir.mkdir(parents=True, exist_ok=True)
    assert node.sbatch_script is not None
    try:
        ref = submit_job(scripts_dir / node.sbatch_script)
    except SlurmSubmissionError as exc:
        stderr = (exc.stderr or exc.output or "no message").strip()
        error_log = logs_dir / f"{node.id}-submit-error.log"
        error_log.write_text(stderr + "\n")
        node.state = NodeState.FAILED
        node.exit_status = exc.returncode or 1
        node.detail = stderr
        node.log = error_log
        node.finished_at = clock()
        return False
    node.state = NodeState.RUNNING
    node.job_id = ref.job_id
    node.cluster = ref.cluster
    node.log = logs_dir / f"{node.id}-{ref.job_id}.log"
    node.started_at = clock()
    return True


def _start_slurm_test(
    root_dir: Path, config: RunConfig, graph: TaskGraph, node: GraphNode, clock: Clock
) -> bool:
    scripts_dir = RunLayout(root_dir=root_dir, run_id=node.run_id).scripts_dir
    variant, app = _variant_and_app(config, node)
    section = variant.applications[app.name]
    checkout = variant.checkout_dir(app)
    plan = app.test_plan(section, "junit")
    if plan is not None and not (checkout / plan.requires).is_file():
        node.state = NodeState.FAILED
        node.exit_status = 1
        node.detail = f"no tests built ({checkout / plan.requires} is missing)"
        node.finished_at = clock()
        return False
    assert variant.slurm is not None
    script = job_script_for_tests(
        scripts_dir, app, variant.toolchain, section.build_name
    )
    # The lane's previous run: this node's own earlier start, else the one
    # an earlier graph run's node (carried over) made.
    previous = test_run_dir(root_dir, node) or test_run_dir(
        root_dir, graph.previous_nodes.get(node.id)
    )
    test_run = new_test_run(variant, app)
    try:
        ledger = apptests.submit(
            test_run,
            variant.tests_root(app),
            previous=previous,
            script=script,
            application=app.name,
            toolchain=variant.toolchain,
            build=section.build_name,
            provenance=provenance_for_tests(variant, app),
            timeout_s=section.tests.minutes * 60,
            queue_wait_s=variant.slurm.queue_wait_s,
            passed_marker=plan.passed_marker if plan else None,
            junit_parts=plan.junit_parts if plan else None,
            capture=section.tests.capture,
        )
    except (SlurmSubmissionError, apptests.TestsStillQueued) as exc:
        node.state = NodeState.FAILED
        node.exit_status = (
            exc.returncode or 1 if isinstance(exc, SlurmSubmissionError) else 1
        )
        node.detail = str(exc)
        node.finished_at = clock()
        return False
    assert ledger.job is not None
    node.test_run_id = test_run.test_run_id
    node.state = NodeState.RUNNING
    node.job_id = ledger.job.job_id
    node.cluster = ledger.job.cluster
    node.log = ledger.out_path
    node.started_at = clock()
    return True


def _start_ready_nodes(
    root_dir: Path,
    config: RunConfig,
    graph: TaskGraph,
    *,
    target_ids: set[str] | None = None,
    now: Clock | None = None,
    states: dict[str, str] | None = None,
    harness_ledgers: dict[str, JobLedger | None] | None = None,
) -> tuple[list[str], bool]:
    clock = _clock(now)
    active_local, active_qos = _active_counts(graph, states, harness_ledgers)
    started: list[str] = []
    changed = False
    sync_failed = False

    for node in graph.nodes.values():
        if node.state is not NodeState.PENDING:
            continue
        if target_ids is not None and node.id not in target_ids:
            continue
        if not all(graph.nodes[dep].state is NodeState.PASSED for dep in node.needs):
            continue

        if node.kind is NodeKind.LOCAL:
            if active_local >= graph.concurrency.local:
                continue
            _spawn_local_worker(root_dir, graph, node, clock)
            active_local += 1
            started.append(node.id)
            changed = True
        elif node.role is NodeRole.BUILD:
            if not _qos_allows(graph, active_qos, node.qos):
                continue
            changed = True
            if _start_slurm_build(root_dir, config, node, clock):
                if node.qos is not None:
                    active_qos[node.qos] = active_qos.get(node.qos, 0) + 1
                started.append(node.id)
            else:
                sync_failed = True
        elif node.role is NodeRole.TEST:
            if not _qos_allows(graph, active_qos, node.qos):
                continue
            changed = True
            if _start_slurm_test(root_dir, config, graph, node, clock):
                if node.qos is not None:
                    active_qos[node.qos] = active_qos.get(node.qos, 0) + 1
                started.append(node.id)
            else:
                sync_failed = True
        else:
            # SLURM HARNESS (submit_only): Phase A spawns detached local worker.
            if active_local >= graph.concurrency.local or not _qos_allows(
                graph, active_qos, node.qos
            ):
                continue
            _spawn_local_worker(root_dir, graph, node, clock)
            active_local += 1
            if node.qos is not None:
                active_qos[node.qos] = active_qos.get(node.qos, 0) + 1
            started.append(node.id)
            changed = True

    if sync_failed:
        _propagate_blocked(graph, clock)
    if changed:
        write_graph(root_dir, graph)
    return started, changed


def start_ready_nodes(
    root_dir: Path,
    config: RunConfig,
    graph: TaskGraph,
    *,
    target_ids: set[str] | None = None,
    now: Clock | None = None,
) -> list[str]:
    """Start all ready `PENDING` nodes within local and per-QOS concurrency
    caps, persisting `graph.json` when any node starts or fails synchronously."""
    started, _ = _start_ready_nodes(
        root_dir, config, graph, target_ids=target_ids, now=now
    )
    return started


def tick_graph(
    root_dir: Path,
    config: RunConfig,
    graph: TaskGraph,
    *,
    target_ids: set[str] | None = None,
    start: bool = True,
    now: Clock | None = None,
) -> bool:
    """Run one scheduler tick: reconcile active nodes, optionally start ready
    nodes, and return True if the graph changed."""
    reconciled, states, harness_ledgers = _reconcile_graph(
        root_dir, config, graph, now=now
    )
    if not start:
        return reconciled
    _, start_changed = _start_ready_nodes(
        root_dir,
        config,
        graph,
        target_ids=target_ids,
        now=now,
        states=states,
        harness_ledgers=harness_ledgers,
    )
    return reconciled or start_changed


def live_running_nodes(
    root_dir: Path, config: RunConfig, graph: TaskGraph
) -> list[str]:
    """Reconcile `graph` (without starting new nodes) and return the IDs of
    nodes still in `RUNNING`."""
    reconcile_graph(root_dir, config, graph)
    return [n.id for n in graph.nodes.values() if n.state is NodeState.RUNNING]


def has_local_worker_here(graph: TaskGraph) -> bool:
    """True when at least one `RUNNING` node has a local worker PID on this host."""
    hostname = socket.gethostname()
    return any(
        n.state is NodeState.RUNNING and n.pid is not None and n.host == hostname
        for n in graph.nodes.values()
    )


def cancel_graph(
    root_dir: Path,
    graph: TaskGraph,
    *,
    dry_run: bool = False,
) -> tuple[list[str], list[str]]:
    """Cancel live Slurm jobs and same-host local workers in `graph`.

    Returns `(cancelled_slurm_ids, cancelled_local_node_ids)`.
    """
    states, harness_ledgers = _poll_slurm_nodes(graph)
    live_slurm: list[tuple[str, str | None]] = []
    cancelled_nodes: set[str] = set()

    for node in graph.nodes.values():
        if node.state is not NodeState.RUNNING or node.kind is not NodeKind.SLURM:
            continue
        if node.role in (NodeRole.BUILD, NodeRole.TEST) and node.job_id is not None:
            if node.job_id in states:
                live_slurm.append((node.job_id, node.cluster))
                cancelled_nodes.add(node.id)
        elif node.role is NodeRole.HARNESS and node.pid is None:
            ledger = harness_ledgers.get(node.id)
            if ledger is not None:
                for j in ledger.jobs:
                    if j.job_id in states:
                        live_slurm.append((j.job_id, j.cluster))
                        cancelled_nodes.add(node.id)

    cancelled_slurm_ids = [job_id for job_id, _ in live_slurm]
    if not dry_run:
        for cluster, ids in by_cluster(live_slurm).items():
            scancel(ids, clusters=cluster)

    hostname = socket.gethostname()
    cancelled_local_ids: list[str] = []
    for node in graph.nodes.values():
        if node.state is not NodeState.RUNNING or node.pid is None:
            continue
        if node.host != hostname:
            logger.warning(
                "local worker %s (pid %s) is on host %s (this host is %s); "
                "skipping killpg",
                node.id,
                node.pid,
                node.host,
                hostname,
            )
            continue
        if _pid_alive(node.pid):
            cancelled_local_ids.append(node.id)
            cancelled_nodes.add(node.id)
            if not dry_run:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(node.pid, signal.SIGTERM)

    if not dry_run and cancelled_nodes:
        now_dt = datetime.now(UTC)
        for node_id in cancelled_nodes:
            node = graph.nodes[node_id]
            node.state = NodeState.FAILED
            node.detail = "cancelled by user"
            node.finished_at = now_dt
            node.pid = None
            node.host = None
            node.exit_file = None
        _propagate_blocked(graph, lambda: now_dt)
        write_graph(root_dir, graph)

    return cancelled_slurm_ids, cancelled_local_ids
