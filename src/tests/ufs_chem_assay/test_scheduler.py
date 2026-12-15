"""Tests for cli.scheduler: detached local workers, Slurm polling, concurrency
caps, failure/blocked propagation, and cancellation."""

from __future__ import annotations

import contextlib
import os
import signal
import socket
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import apptests
from applications.base import Stage
from benchmarks import SlurmAccounting
from cli.graph import (
    GraphNode,
    NodeKind,
    NodeRole,
    NodeState,
    TaskGraph,
    read_graph,
    write_graph,
)
from cli.layout import LAYOUT_CONVENTIONS
from cli.run_config import ConcurrencySection, RunConfig
from cli.scheduler import (
    cancel_graph,
    has_local_worker_here,
    live_running_nodes,
    reconcile_graph,
    start_ready_nodes,
    tick_graph,
)
from cli.sessions import session_root
from cli.stages import STAGE_CONVENTIONS
from jobs import (
    JobLedger,
    JobRef,
    SlurmSubmissionError,
    SubmittedJob,
    TestJob,
    TestLedger,
    TestProvenance,
    write_ledger,
)
from platforms import Platform, Runtime
from tests.ufs_chem_assay.run_configs import (
    TOOLCHAIN_OVERRIDES,
    load_run_config,
    run_config_file,
)

T0 = datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC)


def _make_config(
    tmp_path: Path,
    overrides: dict[str, object] | None = None,
) -> RunConfig:
    path = run_config_file(
        tmp_path,
        template="ursa.yaml",
        overrides=overrides,
        root_dir=tmp_path,
    )
    return load_run_config(path, platform=Platform.URSA, root_dir=tmp_path)


def _node(
    node_id: str,
    *,
    role: NodeRole = NodeRole.SOURCE,
    stage: Stage = Stage.SOURCE,
    application: str | None = "cece",
    toolchain: str | None = None,
    build: str | None = None,
    session: str | None = None,
    kind: NodeKind = NodeKind.LOCAL,
    qos: str | None = None,
    sbatch_script: str | None = None,
    timeout_s: int | None = None,
    queue_wait_s: int | None = None,
    needs: list[str] | None = None,
    state: NodeState = NodeState.PENDING,
    started_at: datetime | None = None,
    host: str | None = None,
    pid: int | None = None,
    exit_file: Path | None = None,
    job_id: str | None = None,
    cluster: str | None = None,
    run_id: str = "RUN1",
    test_run_id: str | None = None,
    session_root: Path | None = None,
) -> GraphNode:
    return GraphNode(
        id=node_id,
        script=f"{node_id}.sh",
        sbatch_script=sbatch_script,
        role=role,
        stage=stage,
        application=application,
        toolchain=toolchain,
        build=build,
        session=session,
        kind=kind,
        qos=qos,
        timeout_s=timeout_s,
        queue_wait_s=queue_wait_s,
        needs=needs or [],
        state=state,
        started_at=started_at,
        host=host,
        pid=pid,
        exit_file=exit_file,
        job_id=job_id,
        cluster=cluster,
        run_id=run_id,
        test_run_id=test_run_id,
        session_root=session_root,
    )


def _graph(
    nodes: list[GraphNode],
    *,
    concurrency: ConcurrencySection | None = None,
    run_id: str = "RUN1",
) -> TaskGraph:
    return TaskGraph(
        run_id=run_id,
        created_at=T0,
        dry_run=False,
        concurrency=concurrency or ConcurrencySection(),
        nodes={n.id: n for n in nodes},
        previous_nodes={},
    )


def _write_exec_script(root_dir: Path, name: str, body: str) -> Path:
    scripts_dir = root_dir / "runs" / "RUN1" / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    path = scripts_dir / name
    path.write_text(f"#!/bin/bash\n{body}\n")
    path.chmod(0o755)
    return path


def _make_job_ledger(
    sroot: Path,
    jobs: list[SubmittedJob],
    *,
    evaluated_at: datetime | None = None,
    exit_status: int | None = None,
) -> JobLedger:
    sroot.mkdir(parents=True, exist_ok=True)
    ledger = JobLedger(
        run_id="RUN1",
        application="cece",
        submitted_by="user@host",
        jobs=jobs,
        evaluated_at=evaluated_at,
        exit_status=exit_status,
    )
    write_ledger(ledger, sroot)
    return ledger


def _submitted_job(
    sroot: Path,
    job_id: str,
    *,
    cluster: str | None = None,
    submitted_at: datetime = T0,
    timeout_s: int = 60,
    queue_wait_s: int = 60,
) -> SubmittedJob:
    return SubmittedJob(
        job_id=job_id,
        cluster=cluster,
        script=sroot / f"{job_id}.sbatch",
        timeout_s=timeout_s,
        queue_wait_s=queue_wait_s,
        submitted_at=submitted_at,
        suite="s1",
        combo="c1",
        combo_id=f"id-{job_id}",
        out_path=sroot / f"{job_id}.out",
    )


def _accounting(
    job_id: str,
    *,
    state: str = "COMPLETED",
    exit_code: int = 0,
) -> SlurmAccounting:
    return SlurmAccounting(
        job_id=job_id,
        submit=T0,
        start=T0,
        end=T0 + timedelta(seconds=10),
        elapsed_s=10.0,
        queue_s=0.0,
        max_rss_kb=1024,
        state=state,
        exit_code=exit_code,
    )


def _test_ledger(
    tests_root: Path,
    job_id: str,
    *,
    cluster: str | None = None,
    exit_status: int | None = None,
) -> TestLedger:
    return TestLedger(
        run_id="TESTRUN1",
        graph_run_id="RUN1",
        application="cece",
        submitted_by="user@host",
        provenance=TestProvenance(
            platform=Platform.URSA,
            runtime=Runtime.SLURM,
            modulefile=None,
            build_type=None,
            cmake_args=None,
            application_commit=None,
            harness_version="0.1.0",
            harness_commit=None,
        ),
        job=TestJob(
            job_id=job_id,
            cluster=cluster,
            script=tests_root / "04-test-cece.sbatch",
            timeout_s=600,
            queue_wait_s=600,
            submitted_at=T0,
        ),
        out_path=tests_root / f"tests-{job_id}.out",
        junit_path=tests_root / f"tests-{job_id}.xml",
        evaluated_at=T0 if exit_status is not None else None,
        exit_status=exit_status,
    )


def _wait_for_exit_file(path: Path, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not path.is_file():
        assert time.monotonic() < deadline, f"timed out waiting for {path}"
        time.sleep(0.02)


class TestLocalWorkers:
    def test_spawn_and_reap_passing_local_worker(self, tmp_path: Path) -> None:
        config = _make_config(tmp_path)
        # The worker knows its graph run: harness commands it calls take it.
        _write_exec_script(
            tmp_path,
            "01-source-cece.sh",
            f"echo hello-from-${LAYOUT_CONVENTIONS.graph_run_id_env}",
        )
        # Stale exit file must be unlinked on spawn.
        stale = tmp_path / "runs" / "RUN1" / "logs" / ".01-source-cece.exit"
        stale.parent.mkdir(parents=True, exist_ok=True)
        stale.write_text("99\n")

        node = _node("01-source-cece")
        graph = _graph([node])

        started = start_ready_nodes(tmp_path, config, graph, now=lambda: T0)
        assert started == ["01-source-cece"]
        assert node.state is NodeState.RUNNING
        assert node.host == socket.gethostname()
        assert node.pid is not None
        assert node.log is not None
        assert node.log.is_file()
        assert node.exit_file == stale
        assert node.started_at == T0
        assert read_graph(tmp_path) == graph

        _wait_for_exit_file(stale)
        t1 = T0 + timedelta(seconds=5)
        changed = reconcile_graph(tmp_path, config, graph, now=lambda: t1)
        assert changed is True
        assert graph.nodes[node.id].state is NodeState.PASSED
        assert node.exit_status == 0
        assert node.finished_at == t1
        assert node.pid is None
        assert node.host is None
        assert node.exit_file is None
        assert not stale.exists()
        log_lines = node.log.read_text().splitlines()
        assert log_lines[0].startswith("# ufs-chem-assay ")
        assert "hello-from-RUN1" in log_lines

    def test_a_local_test_node_gets_a_new_test_run_each_start(
        self, tmp_path: Path
    ) -> None:
        # A test run in place: the scheduler mints its id, records it on the
        # node and exports it, so begin-tests makes that run's directory.
        config = _make_config(tmp_path)
        _write_exec_script(
            tmp_path,
            "04-test-cece.sh",
            f"echo run-${LAYOUT_CONVENTIONS.test_run_id_env}",
        )
        node = _node("04-test-cece", role=NodeRole.TEST, stage=Stage.TEST)
        graph = _graph([node])
        ids: list[str] = []
        for _ in range(2):
            node.state = NodeState.PENDING
            assert start_ready_nodes(tmp_path, config, graph, now=lambda: T0) == [
                node.id
            ]
            assert node.test_run_id is not None
            assert node.exit_file is not None
            _wait_for_exit_file(node.exit_file)
            assert reconcile_graph(tmp_path, config, graph, now=lambda: T0)
            assert node.log is not None
            assert f"run-{node.test_run_id}" in node.log.read_text().splitlines()
            ids.append(node.test_run_id)
        assert ids[0] != ids[1]
        assert read_graph(tmp_path) == graph
        # A node of another role names no test run.
        other = _node("01-source-cece")
        _write_exec_script(tmp_path, "01-source-cece.sh", "true")
        assert start_ready_nodes(tmp_path, config, _graph([other]), now=lambda: T0)
        assert other.test_run_id is None
        assert other.exit_file is not None
        _wait_for_exit_file(other.exit_file)

    def test_a_node_started_twice_in_one_second_keeps_both_logs(
        self, tmp_path: Path
    ) -> None:
        config = _make_config(tmp_path)
        _write_exec_script(tmp_path, "01-source-cece.sh", "echo once")
        node = _node("01-source-cece")
        graph = _graph([node])
        logs: list[Path] = []
        for _ in range(2):
            node.state = NodeState.PENDING
            assert start_ready_nodes(tmp_path, config, graph, now=lambda: T0) == [
                node.id
            ]
            assert node.log is not None
            assert node.exit_file is not None
            _wait_for_exit_file(node.exit_file)
            assert reconcile_graph(tmp_path, config, graph, now=lambda: T0)
            logs.append(node.log)
        first, second = logs
        assert first != second
        assert second.name == first.name.replace(".log", "-2.log")
        # Both runs' output is kept; the node names the second.
        assert "once" in first.read_text().splitlines()
        assert "once" in second.read_text().splitlines()
        assert graph.nodes[node.id].log == second

    def test_spawn_and_reap_failing_local_worker(self, tmp_path: Path) -> None:
        config = _make_config(tmp_path)
        _write_exec_script(tmp_path, "01-source-cece.sh", "echo boom >&2\nexit 7")
        node = _node("01-source-cece")
        graph = _graph([node])

        start_ready_nodes(tmp_path, config, graph, now=lambda: T0)
        assert node.exit_file is not None
        _wait_for_exit_file(node.exit_file)

        assert reconcile_graph(tmp_path, config, graph, now=lambda: T0) is True
        assert node.state is NodeState.FAILED
        assert node.exit_status == 7

    def test_running_local_worker_alive_and_permission_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = _make_config(tmp_path)
        exit_file = tmp_path / "runs" / "RUN1" / "logs" / ".01-source-cece.exit"
        node = _node(
            "01-source-cece",
            state=NodeState.RUNNING,
            host=socket.gethostname(),
            pid=os.getpid(),
            exit_file=exit_file,
            started_at=T0,
        )
        graph = _graph([node])

        # Alive (real current PID)
        assert reconcile_graph(tmp_path, config, graph, now=lambda: T0) is False
        assert node.state is NodeState.RUNNING

        # PermissionError -> treated as alive
        def _perm(_pid: int, _sig: int) -> None:
            raise PermissionError("not permitted")

        monkeypatch.setattr(os, "kill", _perm)
        assert reconcile_graph(tmp_path, config, graph, now=lambda: T0) is False
        assert node.state is NodeState.RUNNING

    def test_dead_local_worker_race_rechecks_exit_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review Focus #2: if os.kill raises ProcessLookupError, re-check exit_file once."""
        config = _make_config(tmp_path)
        exit_file = tmp_path / "runs" / "RUN1" / "logs" / ".01-source-cece.exit"
        exit_file.parent.mkdir(parents=True, exist_ok=True)
        node = _node(
            "01-source-cece",
            state=NodeState.RUNNING,
            host=socket.gethostname(),
            pid=999999,
            exit_file=exit_file,
            started_at=T0,
        )
        graph = _graph([node])

        def _kill_race(_pid: int, _sig: int) -> None:
            # Worker wrote exit_file right as it exited, between first check and os.kill.
            exit_file.write_text("0\n")
            raise ProcessLookupError

        monkeypatch.setattr(os, "kill", _kill_race)
        assert reconcile_graph(tmp_path, config, graph, now=lambda: T0) is True
        assert node.state is NodeState.PASSED
        assert node.exit_status == 0
        assert node.pid is None
        assert not exit_file.exists()

    def test_dead_local_worker_without_exit_file_marks_failed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = _make_config(tmp_path)
        host = socket.gethostname()
        exit_file = tmp_path / "runs" / "RUN1" / "logs" / ".01-source-cece.exit"
        node = _node(
            "01-source-cece",
            state=NodeState.RUNNING,
            host=host,
            pid=888888,
            exit_file=exit_file,
            started_at=T0,
        )
        graph = _graph([node])

        def _kill_gone(_pid: int, _sig: int) -> None:
            raise ProcessLookupError

        monkeypatch.setattr(os, "kill", _kill_gone)
        assert reconcile_graph(tmp_path, config, graph, now=lambda: T0) is True
        assert node.state is NodeState.FAILED
        assert node.exit_status == 1
        assert node.detail == (
            f"local worker pid 888888 on {host} exited without recording status"
        )
        assert node.pid is None
        assert node.host is None
        assert node.exit_file is None
        assert node.finished_at == T0

    def test_sigkilled_child_local_worker_reaped_and_marked_failed(
        self, tmp_path: Path
    ) -> None:
        """A child local worker killed by SIGKILL becomes a zombie until reaped;
        reconcile_graph must reap it and mark FAILED instead of hanging."""
        config = _make_config(tmp_path)
        _write_exec_script(tmp_path, "01-source-cece.sh", "exec sleep 60")
        node = _node("01-source-cece")
        graph = _graph([node])

        started = start_ready_nodes(tmp_path, config, graph, now=lambda: T0)
        assert started == ["01-source-cece"]
        assert node.pid is not None
        pid = node.pid

        try:
            # While still alive, reconcile_graph sees it as RUNNING.
            assert reconcile_graph(tmp_path, config, graph, now=lambda: T0) is False
            assert node.state is NodeState.RUNNING

            # Kill with SIGKILL so the bash wrapper cannot write .exit and the
            # child sits as a zombie until waitpid reaps it.
            os.kill(pid, signal.SIGKILL)

            deadline = time.monotonic() + 2.0
            changed = False
            while time.monotonic() < deadline:
                if reconcile_graph(tmp_path, config, graph, now=lambda: T0):
                    changed = True
                    break
                time.sleep(0.02)
            assert changed is True
            assert graph.nodes[node.id].state is NodeState.FAILED
            assert node.exit_status == 1
            assert node.pid is None
            assert node.exit_file is None
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
            with contextlib.suppress(ChildProcessError):
                os.waitpid(pid, os.WNOHANG)

    def test_other_host_local_worker_never_calls_os_kill(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review Focus #1: never call os.kill for a PID launched on another host."""
        config = _make_config(tmp_path)
        exit_file = tmp_path / "runs" / "RUN1" / "logs" / ".01-source-cece.exit"
        node = _node(
            "01-source-cece",
            state=NodeState.RUNNING,
            host="other-login-node.example",
            pid=12345,
            exit_file=exit_file,
            started_at=T0,
        )
        graph = _graph([node])

        def _boom(_pid: int, _sig: int) -> None:
            raise AssertionError("os.kill must not be called for remote host")

        monkeypatch.setattr(os, "kill", _boom)
        assert reconcile_graph(tmp_path, config, graph, now=lambda: T0) is False
        assert node.state is NodeState.RUNNING

        # Once exit_file arrives on shared FS, it is reaped cleanly.
        exit_file.parent.mkdir(parents=True, exist_ok=True)
        exit_file.write_text("0\n")
        assert reconcile_graph(tmp_path, config, graph, now=lambda: T0) is True
        assert graph.nodes[node.id].state is NodeState.PASSED
        assert node.exit_status == 0

    def test_resume_node_reaping_outcomes(self, tmp_path: Path) -> None:
        config = _make_config(tmp_path)
        from applications.registry import get_application

        app = get_application("cece")
        resolved = config.resolved_sessions()[0]
        sroot = session_root(config, app, resolved)

        # 1. rc == 0 and ledger evaluated with exit_status == 0 -> PASSED
        _make_job_ledger(sroot, [], evaluated_at=T0, exit_status=0)
        ef1 = tmp_path / "runs" / "RUN1" / "logs" / ".resume1.exit"
        ef1.parent.mkdir(parents=True, exist_ok=True)
        ef1.write_text("0\n")
        n1 = _node(
            "06-resume-cece",
            role=NodeRole.RESUME,
            session_root=sroot,
            stage=Stage.RESUME,
            session=resolved.name,
            state=NodeState.RUNNING,
            host=socket.gethostname(),
            pid=111,
            exit_file=ef1,
        )
        assert reconcile_graph(tmp_path, config, _graph([n1]), now=lambda: T0) is True
        assert n1.state is NodeState.PASSED
        assert n1.exit_status == 0

        # 2. rc == 0 but ledger evaluated with nonzero exit_status -> FAILED
        _make_job_ledger(sroot, [], evaluated_at=T0, exit_status=3)
        ef2 = tmp_path / "runs" / "RUN1" / "logs" / ".resume2.exit"
        ef2.write_text("0\n")
        n2 = _node(
            "06-resume-cece",
            role=NodeRole.RESUME,
            session_root=sroot,
            stage=Stage.RESUME,
            session=resolved.name,
            state=NodeState.RUNNING,
            host=socket.gethostname(),
            pid=112,
            exit_file=ef2,
        )
        assert reconcile_graph(tmp_path, config, _graph([n2]), now=lambda: T0) is True
        assert n2.state is NodeState.FAILED
        assert n2.exit_status == 3

        # 3. rc == 0 but ledger missing (ValueError) -> FAILED with exit_status 1
        (sroot / "jobs.yaml").unlink()
        ef3 = tmp_path / "runs" / "RUN1" / "logs" / ".resume3.exit"
        ef3.write_text("0\n")
        n3 = _node(
            "06-resume-cece",
            role=NodeRole.RESUME,
            session_root=sroot,
            stage=Stage.RESUME,
            session=resolved.name,
            state=NodeState.RUNNING,
            host=socket.gethostname(),
            pid=113,
            exit_file=ef3,
        )
        assert reconcile_graph(tmp_path, config, _graph([n3]), now=lambda: T0) is True
        assert n3.state is NodeState.FAILED
        assert n3.exit_status == 1

        # 4. rc == 5 and ledger missing -> FAILED with exit_status 5
        ef4 = tmp_path / "runs" / "RUN1" / "logs" / ".resume4.exit"
        ef4.write_text("5\n")
        n4 = _node(
            "06-resume-cece",
            role=NodeRole.RESUME,
            session_root=sroot,
            stage=Stage.RESUME,
            session=resolved.name,
            state=NodeState.RUNNING,
            host=socket.gethostname(),
            pid=114,
            exit_file=ef4,
        )
        assert reconcile_graph(tmp_path, config, _graph([n4]), now=lambda: T0) is True
        assert n4.state is NodeState.FAILED
        assert n4.exit_status == 5


class TestSlurmPollingAndJudging:
    def test_zero_squeue_calls_when_no_slurm_jobs_active(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = _make_config(tmp_path)
        calls: list[tuple[list[str], str | None]] = []

        def _fake_q(ids: list[str], clusters: str | None = None) -> dict[str, str]:
            calls.append((list(ids), clusters))
            return {}

        monkeypatch.setattr("cli.scheduler.queue_states", _fake_q)
        graph = _graph([_node("01-source-cece")])
        assert reconcile_graph(tmp_path, config, graph, now=lambda: T0) is False
        assert calls == []

    def test_single_squeue_per_cluster_across_build_test_and_harness(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = _make_config(tmp_path, overrides={"harness.submit_only": True})
        from applications.registry import get_application

        app = get_application("cece")
        resolved = config.resolved_sessions()[0]
        sroot = session_root(config, app, resolved)
        _make_job_ledger(
            sroot,
            [
                _submitted_job(sroot, "301", cluster="c6"),
                _submitted_job(sroot, "302", cluster="c7"),
            ],
        )

        calls: list[tuple[list[str], str | None]] = []

        def _fake_q(ids: list[str], clusters: str | None = None) -> dict[str, str]:
            calls.append((list(ids), clusters))
            return dict.fromkeys(ids, "RUNNING")

        monkeypatch.setattr("cli.scheduler.queue_states", _fake_q)
        b = _node(
            "02-build-cece",
            role=NodeRole.BUILD,
            stage=Stage.BUILD,
            kind=NodeKind.SLURM,
            qos="debug",
            timeout_s=600,
            queue_wait_s=600,
            state=NodeState.RUNNING,
            started_at=T0,
            job_id="101",
            cluster="c6",
        )
        t = _node(
            "04-test-cece",
            role=NodeRole.TEST,
            stage=Stage.TEST,
            kind=NodeKind.SLURM,
            qos="debug",
            timeout_s=600,
            queue_wait_s=600,
            state=NodeState.RUNNING,
            started_at=T0,
            job_id="201",
            cluster="c7",
        )
        h = _node(
            "05-harness-cece",
            role=NodeRole.HARNESS,
            session_root=sroot,
            stage=Stage.HARNESS,
            session=resolved.name,
            kind=NodeKind.SLURM,
            qos="batch",
            state=NodeState.RUNNING,
            started_at=T0,
        )
        graph = _graph([b, t, h])
        assert reconcile_graph(tmp_path, config, graph, now=lambda: T0) is False
        assert calls == [(["101", "301"], "c6"), (["201", "302"], "c7")]

    def test_slurm_build_overdue_and_verdicts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = _make_config(tmp_path)
        from applications.registry import get_application

        app = get_application("cece")
        build_dir = config.checkout_dir(app) / config.applications["cece"].build_dirname

        cancelled: list[tuple[list[str], str | None]] = []
        monkeypatch.setattr(
            "cli.scheduler.scancel",
            lambda ids, clusters=None: cancelled.append((list(ids), clusters)),
        )

        # 0. In queue without timeout_s -> stays RUNNING, no scancel
        b0 = _node(
            "02-build-cece",
            role=NodeRole.BUILD,
            stage=Stage.BUILD,
            kind=NodeKind.SLURM,
            state=NodeState.RUNNING,
            started_at=T0,
            job_id="100",
        )
        monkeypatch.setattr(
            "cli.scheduler.queue_states", lambda *_a, **_kw: {"100": "PENDING"}
        )
        assert reconcile_graph(tmp_path, config, _graph([b0]), now=lambda: T0) is False
        assert cancelled == []

        # 1. Overdue while in queue -> scancel
        b1 = _node(
            "02-build-cece",
            role=NodeRole.BUILD,
            stage=Stage.BUILD,
            kind=NodeKind.SLURM,
            timeout_s=60,
            queue_wait_s=30,
            state=NodeState.RUNNING,
            started_at=T0,
            job_id="101",
            cluster="c6",
        )
        monkeypatch.setattr(
            "cli.scheduler.queue_states", lambda *_a, **_kw: {"101": "PENDING"}
        )
        assert (
            reconcile_graph(
                tmp_path, config, _graph([b1]), now=lambda: T0 + timedelta(seconds=90)
            )
            is False
        )
        assert cancelled == [(["101"], "c6")]

        # 2. Left queue + sacct COMPLETED exit 0 -> PASSED
        monkeypatch.setattr("cli.scheduler.queue_states", lambda *_a, **_kw: {})
        monkeypatch.setattr(
            "cli.scheduler.slurm_accounting",
            lambda job_id, **_kw: _accounting(job_id, state="COMPLETED", exit_code=0),
        )
        assert reconcile_graph(tmp_path, config, _graph([b1]), now=lambda: T0) is True
        assert b1.state is NodeState.PASSED
        assert b1.exit_status == 0

        # 3. Left queue + sacct TIMEOUT exit 0 -> FAILED (exit_status = 1)
        b2 = _node(
            "02-build-cece",
            role=NodeRole.BUILD,
            stage=Stage.BUILD,
            kind=NodeKind.SLURM,
            state=NodeState.RUNNING,
            started_at=T0,
            job_id="102",
        )
        monkeypatch.setattr(
            "cli.scheduler.slurm_accounting",
            lambda job_id, **_kw: _accounting(job_id, state="TIMEOUT", exit_code=0),
        )
        assert reconcile_graph(tmp_path, config, _graph([b2]), now=lambda: T0) is True
        assert b2.state is NodeState.FAILED
        assert b2.exit_status == 1
        assert b2.detail == "Slurm TIMEOUT (exit 0)"

        # 4. Left queue + sacct None + build marker present -> PASSED
        build_dir.mkdir(parents=True, exist_ok=True)
        marker = build_dir / STAGE_CONVENTIONS.build_ok_marker
        marker.write_text("ok\n")
        b3 = _node(
            "02-build-cece",
            role=NodeRole.BUILD,
            stage=Stage.BUILD,
            kind=NodeKind.SLURM,
            state=NodeState.RUNNING,
            started_at=T0,
            job_id="103",
        )
        monkeypatch.setattr("cli.scheduler.slurm_accounting", lambda *_a, **_kw: None)
        assert reconcile_graph(tmp_path, config, _graph([b3]), now=lambda: T0) is True
        assert b3.state is NodeState.PASSED
        assert b3.exit_status == 0

        # 5. Left queue + sacct None + build marker missing -> FAILED
        marker.unlink()
        b4 = _node(
            "02-build-cece",
            role=NodeRole.BUILD,
            stage=Stage.BUILD,
            kind=NodeKind.SLURM,
            state=NodeState.RUNNING,
            started_at=T0,
            job_id="104",
        )
        assert reconcile_graph(tmp_path, config, _graph([b4]), now=lambda: T0) is True
        assert b4.state is NodeState.FAILED
        assert b4.exit_status == 1
        assert (
            b4.detail
            == f"no sacct record for job 104 and {STAGE_CONVENTIONS.build_ok_marker} missing"
        )

    def test_slurm_test_overdue_and_evaluate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = _make_config(tmp_path)
        cancelled: list[tuple[list[str], str | None]] = []
        monkeypatch.setattr(
            "cli.scheduler.scancel",
            lambda ids, clusters=None: cancelled.append((list(ids), clusters)),
        )

        # 1. Overdue in queue -> scancel
        t1 = _node(
            "04-test-cece",
            role=NodeRole.TEST,
            stage=Stage.TEST,
            kind=NodeKind.SLURM,
            timeout_s=60,
            queue_wait_s=60,
            state=NodeState.RUNNING,
            started_at=T0,
            job_id="201",
            cluster="c6",
            test_run_id="TESTRUN1",
        )
        monkeypatch.setattr(
            "cli.scheduler.queue_states", lambda *_a, **_kw: {"201": "RUNNING"}
        )
        assert (
            reconcile_graph(
                tmp_path, config, _graph([t1]), now=lambda: T0 + timedelta(seconds=120)
            )
            is False
        )
        assert cancelled == [(["201"], "c6")]

        # 2. Left queue + evaluate exit_status 0 -> PASSED: the run the node
        # names is evaluated, its row going to the tests root's history too.
        monkeypatch.setattr("cli.scheduler.queue_states", lambda *_a, **_kw: {})
        evaluated: list[tuple[Path, Path]] = []

        def _evaluate(run_dir: Path, tests_root: Path, **_kw: object) -> TestLedger:
            evaluated.append((run_dir, tests_root))
            return _test_ledger(run_dir, "201", exit_status=0)

        monkeypatch.setattr(apptests, "evaluate", _evaluate)
        assert reconcile_graph(tmp_path, config, _graph([t1]), now=lambda: T0) is True
        from applications.registry import get_application

        app = get_application("cece")
        assert evaluated == [
            (config.test_run_dir(app, "TESTRUN1"), config.tests_root(app))
        ]
        assert config.test_run_dir(app, "TESTRUN1") == (
            tmp_path / "runs" / "RUN1" / "tests" / "cece" / "TESTRUN1"
        )
        assert t1.state is NodeState.PASSED
        assert t1.exit_status == 0

        # 3. Left queue + evaluate nonzero exit_status -> FAILED
        t2 = _node(
            "04-test-cece",
            role=NodeRole.TEST,
            stage=Stage.TEST,
            kind=NodeKind.SLURM,
            state=NodeState.RUNNING,
            started_at=T0,
            job_id="202",
            test_run_id="TESTRUN2",
        )
        monkeypatch.setattr(
            apptests,
            "evaluate",
            lambda run_dir, _root, **_kw: _test_ledger(run_dir, "202", exit_status=4),
        )
        assert reconcile_graph(tmp_path, config, _graph([t2]), now=lambda: T0) is True
        assert t2.state is NodeState.FAILED
        assert t2.exit_status == 4

        # 4. Left queue + evaluate raises ValueError -> FAILED
        t3 = _node(
            "04-test-cece",
            role=NodeRole.TEST,
            stage=Stage.TEST,
            kind=NodeKind.SLURM,
            state=NodeState.RUNNING,
            started_at=T0,
            job_id="203",
            test_run_id="TESTRUN3",
        )

        def _bad_eval(
            _run_dir: Path, _root: Path, *, left_queue: bool = False
        ) -> TestLedger:
            del left_queue
            raise ValueError("corrupt test ledger")

        monkeypatch.setattr(apptests, "evaluate", _bad_eval)
        assert reconcile_graph(tmp_path, config, _graph([t3]), now=lambda: T0) is True
        assert t3.state is NodeState.FAILED
        assert t3.exit_status == 1
        assert t3.detail == "corrupt test ledger"

    def test_harness_phase_a_and_phase_b_lifecycle(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = _make_config(tmp_path, overrides={"harness.submit_only": True})
        from applications.registry import get_application

        app = get_application("cece")
        resolved = config.resolved_sessions()[0]
        sroot = session_root(config, app, resolved)

        # 1. Phase A fails (rc != 0) -> FAILED
        ef_fail = tmp_path / "runs" / "RUN1" / "logs" / ".h-fail.exit"
        ef_fail.parent.mkdir(parents=True, exist_ok=True)
        ef_fail.write_text("2\n")
        h_fail = _node(
            "05-harness-cece",
            role=NodeRole.HARNESS,
            session_root=sroot,
            stage=Stage.HARNESS,
            session=resolved.name,
            kind=NodeKind.SLURM,
            qos="batch",
            state=NodeState.RUNNING,
            host=socket.gethostname(),
            pid=501,
            exit_file=ef_fail,
        )
        assert (
            reconcile_graph(tmp_path, config, _graph([h_fail]), now=lambda: T0) is True
        )
        assert h_fail.state is NodeState.FAILED
        assert h_fail.exit_status == 2

        # 2. Phase A succeeds with empty ledger.jobs -> PASSED immediately
        _make_job_ledger(sroot, [])
        ef_empty = tmp_path / "runs" / "RUN1" / "logs" / ".h-empty.exit"
        ef_empty.write_text("0\n")
        h_empty = _node(
            "05-harness-cece",
            role=NodeRole.HARNESS,
            session_root=sroot,
            stage=Stage.HARNESS,
            session=resolved.name,
            kind=NodeKind.SLURM,
            qos="batch",
            state=NodeState.RUNNING,
            host=socket.gethostname(),
            pid=502,
            exit_file=ef_empty,
        )
        assert (
            reconcile_graph(tmp_path, config, _graph([h_empty]), now=lambda: T0) is True
        )
        assert h_empty.state is NodeState.PASSED
        assert h_empty.exit_status == 0

        # 3. Phase A succeeds with queued jobs -> transitions to Phase B (RUNNING, pid=None)
        _make_job_ledger(
            sroot,
            [
                _submitted_job(
                    sroot,
                    "401",
                    cluster="c6",
                    submitted_at=T0,
                    timeout_s=60,
                    queue_wait_s=60,
                )
            ],
        )
        ef_ok = tmp_path / "runs" / "RUN1" / "logs" / ".h-ok.exit"
        ef_ok.write_text("0\n")
        h_ok = _node(
            "05-harness-cece",
            role=NodeRole.HARNESS,
            session_root=sroot,
            stage=Stage.HARNESS,
            session=resolved.name,
            kind=NodeKind.SLURM,
            qos="batch",
            state=NodeState.RUNNING,
            host=socket.gethostname(),
            pid=503,
            exit_file=ef_ok,
        )
        monkeypatch.setattr(
            "cli.scheduler.queue_states", lambda *_a, **_kw: {"401": "PENDING"}
        )
        assert reconcile_graph(tmp_path, config, _graph([h_ok]), now=lambda: T0) is True
        assert h_ok.state is NodeState.RUNNING
        assert h_ok.pid is None
        assert h_ok.host is None
        assert h_ok.exit_file is None

        # 4. Phase B overdue job -> scancel
        cancelled: list[tuple[list[str], str | None]] = []
        monkeypatch.setattr(
            "cli.scheduler.scancel",
            lambda ids, clusters=None: cancelled.append((list(ids), clusters)),
        )
        assert (
            reconcile_graph(
                tmp_path,
                config,
                _graph([h_ok]),
                now=lambda: T0 + timedelta(seconds=120),
            )
            is False
        )
        assert cancelled == [(["401"], "c6")]

        # 5. Phase B all jobs left queue -> PASSED
        monkeypatch.setattr("cli.scheduler.queue_states", lambda *_a, **_kw: {})
        g_ok = _graph([h_ok])
        assert reconcile_graph(tmp_path, config, g_ok, now=lambda: T0) is True
        assert g_ok.nodes[h_ok.id].state is NodeState.PASSED
        assert h_ok.exit_status == 0


class TestBlockedPropagation:
    def test_root_cause_propagates_transitively(self, tmp_path: Path) -> None:
        """Review Focus #4: C blocked by B blocked by A records blocked_by == 'A'."""
        config = _make_config(tmp_path)
        a = _node("a", state=NodeState.FAILED)
        b = _node("b", needs=["a"], state=NodeState.PENDING)
        c = _node("c", needs=["b"], state=NodeState.PENDING)
        d = _node("d", needs=[], state=NodeState.PENDING)
        graph = _graph([a, b, c, d])

        assert reconcile_graph(tmp_path, config, graph, now=lambda: T0) is True
        assert b.state is NodeState.BLOCKED
        assert b.blocked_by == "a"
        assert b.finished_at == T0
        assert c.state is NodeState.BLOCKED
        assert c.blocked_by == "a"
        assert c.finished_at == T0
        assert d.state is NodeState.PENDING


class TestStartReadyNodesAndConcurrency:
    def test_local_concurrency_cap_and_target_ids(self, tmp_path: Path) -> None:
        config = _make_config(tmp_path)
        _write_exec_script(tmp_path, "n1.sh", "sleep 0.01")
        _write_exec_script(tmp_path, "n2.sh", "sleep 0.01")
        _write_exec_script(tmp_path, "n3.sh", "sleep 0.01")
        n1, n2, n3 = _node("n1"), _node("n2"), _node("n3")
        graph = _graph([n1, n2, n3], concurrency=ConcurrencySection(local=1))

        # target_ids excludes n1, cap=1 starts only n2
        started = start_ready_nodes(
            tmp_path, config, graph, target_ids={"n2", "n3"}, now=lambda: T0
        )
        assert started == ["n2"]
        assert n1.state is NodeState.PENDING
        assert n2.state is NodeState.RUNNING
        assert n3.state is NodeState.PENDING

        assert n2.exit_file is not None
        _wait_for_exit_file(n2.exit_file)
        assert (
            tick_graph(tmp_path, config, graph, target_ids={"n2", "n3"}, now=lambda: T0)
            is True
        )
        assert graph.nodes["n2"].state is NodeState.PASSED
        assert graph.nodes["n3"].state is NodeState.RUNNING
        assert n3.exit_file is not None
        _wait_for_exit_file(n3.exit_file)
        assert tick_graph(tmp_path, config, graph, start=False, now=lambda: T0) is True
        loaded = read_graph(tmp_path)
        assert loaded is not None
        assert loaded.nodes["n3"].state is NodeState.PASSED
        assert loaded.nodes["n1"].state is NodeState.PENDING

    def test_slurm_build_clears_stale_ok_marker_before_submit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = _make_config(tmp_path)
        from applications.registry import get_application

        app = get_application("cece")
        marker = (
            config.checkout_dir(app)
            / config.applications["cece"].build_dirname
            / STAGE_CONVENTIONS.build_ok_marker
        )
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("stale\n")

        b = _node(
            "02-build-cece",
            role=NodeRole.BUILD,
            stage=Stage.BUILD,
            kind=NodeKind.SLURM,
            qos="debug",
            sbatch_script="02-build-cece.sbatch",
            timeout_s=600,
            queue_wait_s=600,
        )
        graph = _graph([b])

        def _fake_submit(_script: Path) -> JobRef:
            assert not marker.exists()
            return JobRef(job_id="515", cluster="c6")

        monkeypatch.setattr("cli.scheduler.submit_job", _fake_submit)
        assert start_ready_nodes(tmp_path, config, graph, now=lambda: T0) == [
            "02-build-cece"
        ]
        assert not marker.exists()

        # If job disappears before script runs and sacct returns None, build must FAIL.
        monkeypatch.setattr("cli.scheduler.queue_states", lambda *_a, **_kw: {})
        monkeypatch.setattr("cli.scheduler.slurm_accounting", lambda *_a, **_kw: None)
        assert reconcile_graph(tmp_path, config, graph, now=lambda: T0) is True
        assert b.state is NodeState.FAILED

    def test_slurm_build_start_qos_cap_and_submission_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = _make_config(tmp_path, overrides=TOOLCHAIN_OVERRIDES)
        b1 = _node(
            "02-build-cece-oneapi",
            role=NodeRole.BUILD,
            stage=Stage.BUILD,
            toolchain="oneapi",
            kind=NodeKind.SLURM,
            qos="debug",
            sbatch_script="02-build-cece-oneapi.sbatch",
            timeout_s=600,
            queue_wait_s=600,
        )
        b2 = _node(
            "02-build-cece-gnu",
            role=NodeRole.BUILD,
            stage=Stage.BUILD,
            toolchain="gnu",
            kind=NodeKind.SLURM,
            qos="debug",
            sbatch_script="02-build-cece-gnu.sbatch",
            timeout_s=600,
            queue_wait_s=600,
        )
        child = _node("04-test-cece-gnu", needs=["02-build-cece-gnu"])
        graph = _graph(
            [b1, b2, child], concurrency=ConcurrencySection(qos={"debug": 1})
        )

        submitted: list[Path] = []

        def _fake_submit(script: Path) -> JobRef:
            submitted.append(script)
            return JobRef(job_id="501", cluster="c6")

        monkeypatch.setattr("cli.scheduler.submit_job", _fake_submit)
        started = start_ready_nodes(tmp_path, config, graph, now=lambda: T0)
        assert started == ["02-build-cece-oneapi"]
        assert b1.state is NodeState.RUNNING
        assert b1.job_id == "501"
        assert b1.cluster == "c6"
        assert (
            b1.log
            == tmp_path / "runs" / "RUN1" / "logs" / "02-build-cece-oneapi-501.log"
        )
        assert b2.state is NodeState.PENDING  # QOS debug capped at 1

        # Now b1 passes, b2 tries to submit and gets SlurmSubmissionError -> child BLOCKED
        b1.state = NodeState.PASSED

        def _fail_submit(script: Path) -> JobRef:
            raise SlurmSubmissionError(
                2, ["sbatch", str(script)], output="", stderr="QOS limit"
            )

        monkeypatch.setattr("cli.scheduler.submit_job", _fail_submit)
        started2 = start_ready_nodes(tmp_path, config, graph, now=lambda: T0)
        assert started2 == []
        assert graph.nodes[b2.id].state is NodeState.FAILED
        assert b2.exit_status == 2
        assert b2.detail == "QOS limit"
        assert (
            b2.log
            == tmp_path
            / "runs"
            / "RUN1"
            / "logs"
            / "02-build-cece-gnu-submit-error.log"
        )
        assert b2.log.read_text().strip() == "QOS limit"
        assert child.state is NodeState.BLOCKED
        assert child.blocked_by == "02-build-cece-gnu"

    def test_slurm_test_missing_requires_and_submit_paths(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = _make_config(tmp_path)
        from applications.registry import get_application

        app = get_application("cece")
        section = config.applications["cece"]
        plan = app.test_plan(section, "junit")
        assert plan is not None
        req_file = config.checkout_dir(app) / plan.requires

        # 1. Missing requires -> FAILED without calling apptests.submit, child BLOCKED
        t1 = _node(
            "04-test-cece",
            role=NodeRole.TEST,
            stage=Stage.TEST,
            kind=NodeKind.SLURM,
            qos="debug",
            sbatch_script="04-test-cece.sbatch",
        )
        c1 = _node("after", needs=["04-test-cece"])
        monkeypatch.setattr(
            apptests,
            "submit",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not submit")),
        )
        assert (
            start_ready_nodes(tmp_path, config, _graph([t1, c1]), now=lambda: T0) == []
        )
        assert t1.state is NodeState.FAILED
        assert t1.exit_status == 1
        assert t1.detail == f"no tests built ({req_file} is missing)"
        assert c1.state is NodeState.BLOCKED
        assert c1.blocked_by == "04-test-cece"

        # 2. Present requires + submit succeeds -> RUNNING
        req_file.parent.mkdir(parents=True, exist_ok=True)
        req_file.write_text("ok\n")
        t2 = _node(
            "04-test-cece",
            role=NodeRole.TEST,
            stage=Stage.TEST,
            kind=NodeKind.SLURM,
            qos="debug",
            sbatch_script="04-test-cece.sbatch",
        )
        submitted: list[tuple[apptests.TestRun, Path | None]] = []

        def _submit(
            test_run: apptests.TestRun, _root: Path, **kw: object
        ) -> TestLedger:
            previous = kw["previous"]
            assert previous is None or isinstance(previous, Path)
            submitted.append((test_run, previous))
            return _test_ledger(test_run.run_dir, "601", cluster="c7")

        monkeypatch.setattr(apptests, "submit", _submit)
        # QOS capped at 1 with an active BUILD on debug blocks start
        active_b = _node(
            "02-build-cece",
            role=NodeRole.BUILD,
            stage=Stage.BUILD,
            kind=NodeKind.SLURM,
            qos="debug",
            state=NodeState.RUNNING,
            job_id="599",
        )
        assert (
            start_ready_nodes(
                tmp_path,
                config,
                _graph(
                    [active_b, t2], concurrency=ConcurrencySection(qos={"debug": 1})
                ),
                now=lambda: T0,
            )
            == []
        )
        assert t2.state is NodeState.PENDING
        # Uncapped starts
        g_t2 = _graph([t2])
        assert start_ready_nodes(tmp_path, config, g_t2, now=lambda: T0) == [
            "04-test-cece"
        ]
        assert g_t2.nodes[t2.id].state is NodeState.RUNNING
        assert t2.job_id == "601"
        assert t2.cluster == "c7"
        # A new test run under the node's graph run, named on the node.
        ((first, previous),) = submitted
        assert previous is None  # the lane's first
        assert t2.test_run_id == first.test_run_id
        assert first.graph_run_id == "RUN1"
        assert first.run_dir == config.test_run_dir(app, first.test_run_id)
        assert t2.log == first.run_dir / "tests-601.out"
        # A retry is a new test run in a new directory; the one before is
        # the previous run its submission settles.
        t2.state = NodeState.PENDING
        assert start_ready_nodes(tmp_path, config, g_t2, now=lambda: T0) == [t2.id]
        second, previous = submitted[1]
        assert second.test_run_id != first.test_run_id
        assert previous == first.run_dir
        assert t2.test_run_id == second.test_run_id

        # 3. apptests.submit raises TestsStillQueued -> FAILED
        t3 = _node(
            "04-test-cece",
            role=NodeRole.TEST,
            stage=Stage.TEST,
            kind=NodeKind.SLURM,
            qos="debug",
            sbatch_script="04-test-cece.sbatch",
        )
        monkeypatch.setattr(
            apptests,
            "submit",
            lambda *_a, **_kw: (_ for _ in ()).throw(
                apptests.TestsStillQueued("still queued")
            ),
        )
        assert start_ready_nodes(tmp_path, config, _graph([t3]), now=lambda: T0) == []
        assert t3.state is NodeState.FAILED
        assert t3.detail == "still queued"
        assert t3.test_run_id is None  # nothing was submitted

    def test_slurm_harness_requires_both_local_and_qos_caps_and_counts_phase_b_jobs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = _make_config(
            tmp_path,
            overrides={
                "harness.submit_only": True,
                "sessions": {"s1": {}, "s2": {}},
            },
        )
        from applications.registry import get_application

        app = get_application("cece")
        s1, _s2 = config.resolved_sessions()
        s1_root = session_root(config, app, s1)
        _make_job_ledger(
            s1_root,
            [
                _submitted_job(s1_root, "701"),
                _submitted_job(s1_root, "702"),
            ],
        )
        _write_exec_script(tmp_path, "05-harness-cece-s2.sh", "true")

        # s1 is in Phase B with 2 queued jobs on qos=batch -> active_qos["batch"] == 2
        h1 = _node(
            "05-harness-cece-s1",
            role=NodeRole.HARNESS,
            session_root=s1_root,
            stage=Stage.HARNESS,
            session="s1",
            kind=NodeKind.SLURM,
            qos="batch",
            state=NodeState.RUNNING,
        )
        h2 = _node(
            "05-harness-cece-s2",
            role=NodeRole.HARNESS,
            session_root=session_root(config, app, _s2),
            stage=Stage.HARNESS,
            session="s2",
            kind=NodeKind.SLURM,
            qos="batch",
            state=NodeState.PENDING,
        )
        monkeypatch.setattr(
            "cli.scheduler.queue_states",
            lambda *_a, **_kw: {"701": "RUNNING", "702": "PENDING"},
        )

        # Cap batch=2 -> h2 cannot start because h1 has 2 queued jobs
        g_capped = _graph(
            [h1, h2], concurrency=ConcurrencySection(local=2, qos={"batch": 2})
        )
        assert start_ready_nodes(tmp_path, config, g_capped, now=lambda: T0) == []
        assert h2.state is NodeState.PENDING

        # Cap batch=3, local=1, with a Phase-A harness already occupying local=1 -> h2 blocked by local cap
        h_phase_a = _node(
            "05-harness-cece-a",
            role=NodeRole.HARNESS,
            session_root=s1_root,
            stage=Stage.HARNESS,
            session="s1",
            kind=NodeKind.SLURM,
            qos="other",
            state=NodeState.RUNNING,
            host=socket.gethostname(),
            pid=os.getpid(),
        )
        g_local_capped = _graph(
            [h_phase_a, h2], concurrency=ConcurrencySection(local=1, qos={"batch": 3})
        )
        assert start_ready_nodes(tmp_path, config, g_local_capped, now=lambda: T0) == []
        assert h2.state is NodeState.PENDING

        # Cap batch=3, local=2 -> h2 starts!
        g_ok = _graph(
            [h1, h2], concurrency=ConcurrencySection(local=2, qos={"batch": 3})
        )
        assert start_ready_nodes(tmp_path, config, g_ok, now=lambda: T0) == [
            "05-harness-cece-s2"
        ]
        assert g_ok.nodes[h2.id].state is NodeState.RUNNING
        assert h2.pid is not None
        assert h2.exit_file is not None
        _wait_for_exit_file(h2.exit_file)


class TestLiveHelpersAndCancel:
    def test_live_running_nodes_and_has_local_worker_here(self, tmp_path: Path) -> None:
        config = _make_config(tmp_path)
        n_here = _node(
            "n-here",
            state=NodeState.RUNNING,
            host=socket.gethostname(),
            pid=os.getpid(),
            exit_file=tmp_path / "runs" / "RUN1" / "logs" / ".none.exit",
        )
        n_other = _node(
            "n-other",
            state=NodeState.RUNNING,
            host="other-host",
            pid=1234,
            exit_file=tmp_path / "runs" / "RUN1" / "logs" / ".none2.exit",
        )
        n_pending = _node("n-pending", state=NodeState.PENDING)
        graph = _graph([n_here, n_other, n_pending])

        assert has_local_worker_here(graph) is True
        assert live_running_nodes(tmp_path, config, graph) == ["n-here", "n-other"]
        assert n_pending.state is NodeState.PENDING  # never starts new nodes

        assert has_local_worker_here(_graph([n_other])) is False

    def test_cancel_graph_dry_run_and_real(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        config = _make_config(tmp_path, overrides={"harness.submit_only": True})
        from applications.registry import get_application

        app = get_application("cece")
        resolved = config.resolved_sessions()[0]
        sroot = session_root(config, app, resolved)
        _make_job_ledger(
            sroot,
            [
                _submitted_job(sroot, "801", cluster="c6"),
                _submitted_job(sroot, "802", cluster="c7"),
            ],
        )

        n_build = _node(
            "02-build-cece",
            role=NodeRole.BUILD,
            stage=Stage.BUILD,
            kind=NodeKind.SLURM,
            state=NodeState.RUNNING,
            job_id="800",
            cluster="c6",
        )
        n_harness = _node(
            "05-harness-cece",
            role=NodeRole.HARNESS,
            session_root=sroot,
            stage=Stage.HARNESS,
            session=resolved.name,
            kind=NodeKind.SLURM,
            state=NodeState.RUNNING,
        )
        n_local_here = _node(
            "01-source-here",
            state=NodeState.RUNNING,
            host=socket.gethostname(),
            pid=44444,
            exit_file=tmp_path / "runs" / "RUN1" / "logs" / ".here.exit",
        )
        n_local_dead = _node(
            "01-source-dead",
            state=NodeState.RUNNING,
            host=socket.gethostname(),
            pid=55555,
            exit_file=tmp_path / "runs" / "RUN1" / "logs" / ".dead.exit",
        )
        n_local_remote = _node(
            "01-source-remote",
            state=NodeState.RUNNING,
            host="remote-node",
            pid=66666,
            exit_file=tmp_path / "runs" / "RUN1" / "logs" / ".remote.exit",
        )
        n_child = _node("06-resume-cece", needs=["05-harness-cece"])
        graph = _graph(
            [n_build, n_harness, n_local_here, n_local_dead, n_local_remote, n_child]
        )
        write_graph(tmp_path, graph)

        monkeypatch.setattr(
            "cli.scheduler.queue_states",
            lambda ids, **_kw: dict.fromkeys(ids, "RUNNING"),
        )
        scancel_calls: list[tuple[list[str], str | None]] = []
        monkeypatch.setattr(
            "cli.scheduler.scancel",
            lambda ids, clusters=None: scancel_calls.append((list(ids), clusters)),
        )
        killpg_calls: list[tuple[int, int]] = []
        monkeypatch.setattr(
            os, "killpg", lambda pid, sig: killpg_calls.append((pid, sig))
        )

        def _fake_kill(pid: int, _sig: int) -> None:
            if pid == 55555:
                raise ProcessLookupError

        monkeypatch.setattr(os, "kill", _fake_kill)

        # Dry run: reports what would be cancelled, performs no actions, does not mutate graph
        slurm_ids, local_ids = cancel_graph(tmp_path, graph, dry_run=True)
        assert slurm_ids == ["800", "801", "802"]
        assert local_ids == ["01-source-here"]
        assert scancel_calls == []
        assert killpg_calls == []
        assert n_build.state is NodeState.RUNNING
        assert n_local_here.state is NodeState.RUNNING
        assert "remote-node" in caplog.text

        # Real cancel
        slurm_ids2, local_ids2 = cancel_graph(tmp_path, graph, dry_run=False)
        assert slurm_ids2 == ["800", "801", "802"]
        assert local_ids2 == ["01-source-here"]
        assert scancel_calls == [(["800", "801"], "c6"), (["802"], "c7")]
        assert killpg_calls == [(44444, signal.SIGTERM)]
        assert graph.nodes[n_build.id].state is NodeState.FAILED
        assert n_build.detail == "cancelled by user"
        assert graph.nodes[n_harness.id].state is NodeState.FAILED
        assert n_harness.detail == "cancelled by user"
        assert graph.nodes[n_local_here.id].state is NodeState.FAILED
        assert n_local_here.detail == "cancelled by user"
        assert n_local_here.pid is None
        assert n_local_here.host is None
        assert n_local_here.exit_file is None
        assert n_child.state is NodeState.BLOCKED
        assert n_child.blocked_by == "05-harness-cece"
        assert read_graph(tmp_path) == graph


def test_a_harness_node_without_a_session_root_is_refused(tmp_path: Path) -> None:
    # The graph is where a session's root is found: a harness node `run`
    # did not give one cannot be followed.
    config = _make_config(tmp_path, overrides={"harness.submit_only": True})
    harness = _node(
        "05-harness-cece",
        role=NodeRole.HARNESS,
        stage=Stage.HARNESS,
        kind=NodeKind.SLURM,
        qos="batch",
        state=NodeState.RUNNING,
    )
    with pytest.raises(ValueError, match="05-harness-cece records no session root"):
        reconcile_graph(tmp_path, config, _graph([harness]))
