"""`ufs-chem-assay cancel --root-dir`: cancels live Slurm jobs and same-host
local workers recorded in `<root_dir>/graph.json`, updating node states to
`failed` and downstream dependents to `blocked`."""

from __future__ import annotations

import logging
import signal
import socket
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pytest_mock import MockerFixture

from applications.base import Stage
from cli.graph import (
    GraphNode,
    NodeKind,
    NodeRole,
    NodeState,
    TaskGraph,
    read_graph,
    write_graph,
)
from cli.main import main
from cli.sessions import current_layout
from logs import LOG_CONVENTIONS
from tests.ufs_chem_assay.run_configs import run_config_file

_CLI_LOGGER = f"{LOG_CONVENTIONS.logger_name}.cli"


def _messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == _CLI_LOGGER]


def _setup_root(tmp_path: Path) -> Path:
    root = tmp_path / "root"
    config = run_config_file(tmp_path, root_dir=root)
    assert (
        main(["run", f"--config-file={config}", "--application=cece", "--dry-run"]) == 0
    )
    return root


def _running_graph(root: Path) -> TaskGraph:
    """The rendered run, started: its graph run keeps its id."""
    rendered = read_graph(root)
    assert rendered is not None
    run_id = rendered.run_id
    now = datetime.now(UTC)
    host = socket.gethostname()
    graph = TaskGraph(
        run_id=run_id,
        created_at=now,
        dry_run=False,
        nodes={
            "01-source-cece": GraphNode(
                id="01-source-cece",
                script="01-source-cece.sh",
                role=NodeRole.SOURCE,
                stage=Stage.SOURCE,
                application="cece",
                kind=NodeKind.LOCAL,
                state=NodeState.RUNNING,
                host=host,
                pid=99999,
                started_at=now,
                run_id=run_id,
            ),
            "02-build-cece": GraphNode(
                id="02-build-cece",
                script="02-build-cece.sh",
                sbatch_script="02-build-cece.sbatch",
                role=NodeRole.BUILD,
                stage=Stage.BUILD,
                application="cece",
                kind=NodeKind.SLURM,
                qos="batch",
                state=NodeState.RUNNING,
                job_id="4242",
                started_at=now,
                run_id=run_id,
            ),
            "04-test-cece": GraphNode(
                id="04-test-cece",
                script="04-test-cece.sh",
                sbatch_script="04-test-cece.sbatch",
                role=NodeRole.TEST,
                stage=Stage.TEST,
                application="cece",
                kind=NodeKind.SLURM,
                qos="batch",
                needs=["02-build-cece"],
                state=NodeState.PENDING,
                run_id=run_id,
            ),
        },
    )
    write_graph(root, graph)
    return graph


def test_cancel_root_dir_without_effective_config_or_graph_is_noop(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert main(["cancel", f"--root-dir={empty}"]) == 0
    assert any("nothing to cancel" in m for m in _messages(caplog))

    # A graph whose run has no effective config: the graph alone says what
    # runs (the nodes record their session roots), and nothing does.
    root = _setup_root(tmp_path)
    current_layout(root).effective_config.unlink()
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert main(["cancel", f"--root-dir={root}"]) == 0
    assert any("nothing running; nothing to cancel" in m for m in _messages(caplog))

    # An unreadable graph.json.
    (root / "graph.json").write_text("{not json")
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert main(["cancel", f"--root-dir={root}"]) == 0
    assert any("nothing to cancel" in m for m in _messages(caplog))


def test_cancel_root_dir_when_nothing_is_running(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    root = _setup_root(tmp_path)
    mocker.patch("cli.scheduler.queue_states", return_value={})
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert main(["cancel", f"--root-dir={root}"]) == 0
    assert any("nothing to cancel" in m for m in _messages(caplog))


def test_cancel_root_dir_dry_run_reports_without_cancelling(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    root = _setup_root(tmp_path)
    _running_graph(root)
    mocker.patch("cli.scheduler.queue_states", return_value={"4242": "RUNNING"})
    mocker.patch("cli.scheduler._pid_alive", return_value=True)
    scancel = mocker.patch("cli.scheduler.scancel")
    killpg = mocker.patch("cli.scheduler.os.killpg")

    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert main(["cancel", f"--root-dir={root}", "--dry-run"]) == 0

    scancel.assert_not_called()
    killpg.assert_not_called()
    msgs = _messages(caplog)
    assert any("dry run" in m and "4242" in m for m in msgs)
    assert any("dry run" in m and "01-source-cece" in m for m in msgs)
    persisted = read_graph(root)
    assert persisted is not None
    assert persisted.nodes["02-build-cece"].state is NodeState.RUNNING


def test_cancel_root_dir_cancels_slurm_and_local_and_blocks_downstream(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    root = _setup_root(tmp_path)
    _running_graph(root)
    mocker.patch("cli.scheduler.queue_states", return_value={"4242": "RUNNING"})
    mocker.patch("cli.scheduler._pid_alive", return_value=True)
    scancel = mocker.patch("cli.scheduler.scancel")
    killpg = mocker.patch("cli.scheduler.os.killpg")

    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert main(["cancel", f"--root-dir={root}"]) == 0

    scancel.assert_called_once_with(["4242"], clusters=None)
    killpg.assert_called_once_with(99999, signal.SIGTERM)
    msgs = _messages(caplog)
    assert any("cancelled" in m and "4242" in m for m in msgs)
    assert any("cancelled" in m and "01-source-cece" in m for m in msgs)
    persisted = read_graph(root)
    assert persisted is not None
    assert persisted.nodes["01-source-cece"].state is NodeState.FAILED
    assert persisted.nodes["02-build-cece"].state is NodeState.FAILED
    assert persisted.nodes["04-test-cece"].state is NodeState.BLOCKED
    assert persisted.nodes["04-test-cece"].blocked_by == "02-build-cece"


def test_cancel_root_dir_is_mutually_exclusive_with_other_roots(
    tmp_path: Path,
) -> None:
    with pytest.raises(SystemExit):
        main(["cancel", f"--root-dir={tmp_path}", f"--output-root={tmp_path}"])
