"""`watch` settles deterministically over the persisted DAG task graph:
it watches only the nodes in `graph.json` (plus transitive prerequisites when
filtered with `--only`, `--application`, `--toolchain`, `--build`, or
`--session`), settles blocked downstream nodes immediately when an upstream
build fails, and no longer carries `--not-submitted-ticks`."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError
from pytest_mock import MockerFixture

from cli.graph import NodeRole, NodeState, read_graph, write_graph
from cli.main import main
from cli.sessions import current_layout
from logs import LOG_CONVENTIONS
from tests.ufs_chem_assay.run_configs import (
    TEMPLATES_DIR,
    load_run_config,
    run_config_file,
)

_CLI_LOGGER = f"{LOG_CONVENTIONS.logger_name}.cli"
_KOKKOS = TEMPLATES_DIR / "ursa-kokkos.yaml"


def _messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == _CLI_LOGGER]


def _watch(
    root: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture, *args: str
) -> tuple[int, list[str], int]:
    """watch under root with squeue answering nothing queued and sleep stubbed."""
    mocker.patch("cli.scheduler.queue_states", return_value={})
    sleep = mocker.patch("cli.commands.watch.time.sleep")
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        code = main(["watch", f"--root-dir={root}", *args])
    return code, _messages(caplog), sleep.call_count


# ── 1. the applications the last run selected ────────────────────────────────


def test_run_records_its_applications_and_watch_and_report_follow(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "root"
    mocker.patch("cli.commands.run.tick_graph")
    assert (
        main(
            [
                "run",
                f"--config-file={_KOKKOS}",
                f"--root-dir={root}",
                "--toolchain=oneapi",
                "--application=catchem",
                "--stage=build",
                "--stage=test",
            ]
        )
        == 0
    )
    effective = yaml.safe_load(current_layout(root).effective_config.read_text())
    assert effective["selected_applications"] == ["catchem"]
    graph = read_graph(root)
    assert graph is not None
    assert all(node.application == "catchem" for node in graph.nodes.values())
    # watch --only tests --once covers CATChem's test nodes + their build ancestors.
    code, lines, _ = _watch(root, mocker, caplog, "--only", "tests", "--once")
    assert code == 0
    assert any("watching " in line for line in lines)
    # --application cece matches no nodes in a catchem-only graph.
    code, lines, _ = _watch(
        root, mocker, caplog, "--only", "tests", "--application", "cece"
    )
    assert code == 1
    assert any("nothing to watch" in line for line in lines)


def test_selected_applications_must_be_configured(tmp_path: Path) -> None:
    path = run_config_file(tmp_path, overrides={"selected_applications": ["nope"]})
    with pytest.raises(ValidationError, match=r"selected_applications: \['nope'\]"):
        load_run_config(path)


# ── 2. settled at once when an upstream node failed ──────────────────────────


def test_a_test_run_whose_build_failed_settles_on_the_first_check(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "root"
    mocker.patch("cli.commands.run.tick_graph")
    assert (
        main(
            [
                "run",
                f"--config-file={_KOKKOS}",
                f"--root-dir={root}",
                "--toolchain=oneapi",
                "--application=cece",
                "--stage=build",
                "--stage=test",
            ]
        )
        == 0
    )
    graph = read_graph(root)
    assert graph is not None
    now = datetime.now(UTC)
    build_node = graph.nodes["02-build-cece-oneapi"]
    build_node.state = NodeState.FAILED
    build_node.exit_status = 2
    build_node.started_at = now
    build_node.finished_at = now
    write_graph(root, graph)

    code, lines, slept = _watch(
        root, mocker, caplog, "--only", "tests", "--application", "cece"
    )
    assert code == 1
    assert slept == 0  # build failed -> test immediately blocked -> settled
    persisted = read_graph(root)
    assert persisted is not None
    assert persisted.nodes["04-test-cece-oneapi"].state is NodeState.BLOCKED
    assert persisted.nodes["04-test-cece-oneapi"].blocked_by == "02-build-cece-oneapi"
    text = "\n".join(lines)
    assert "[stage-failed] 02-build-cece-oneapi.sh failed (exit 2)" in text


def test_a_session_whose_build_failed_settles_on_the_first_check(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "root"
    path = run_config_file(tmp_path, root_dir=root)
    mocker.patch("cli.commands.run.tick_graph")
    assert main(["run", f"--config-file={path}", "--application=cece"]) == 0
    graph = read_graph(root)
    assert graph is not None
    now = datetime.now(UTC)
    graph.nodes["01-source-cece"].state = NodeState.PASSED
    graph.nodes["01-source-cece"].exit_status = 0
    graph.nodes["01-source-cece"].started_at = now
    graph.nodes["01-source-cece"].finished_at = now
    graph.nodes["02-build-cece"].state = NodeState.FAILED
    graph.nodes["02-build-cece"].exit_status = 2
    graph.nodes["02-build-cece"].started_at = now
    graph.nodes["02-build-cece"].finished_at = now
    graph.nodes["03-data-cece"].state = NodeState.PASSED
    graph.nodes["03-data-cece"].exit_status = 0
    graph.nodes["03-data-cece"].started_at = now
    graph.nodes["03-data-cece"].finished_at = now
    write_graph(root, graph)

    code, _lines, slept = _watch(root, mocker, caplog, "--only", "sessions")
    assert code == 1
    assert slept == 0
    persisted = read_graph(root)
    assert persisted is not None
    assert persisted.nodes["05-harness-cece-simple-maccity"].state is NodeState.BLOCKED
    assert persisted.nodes["06-resume-cece-simple-maccity"].state is NodeState.BLOCKED


# ── 3. target_closure for --only tests + removal of --not-submitted-ticks ───


def test_watch_only_tests_includes_transitive_ancestors(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "root"
    mocker.patch("cli.commands.run.tick_graph")
    assert (
        main(
            [
                "run",
                f"--config-file={_KOKKOS}",
                f"--root-dir={root}",
                "--toolchain=oneapi",
                "--application=cece",
                "--stage=source",
                "--stage=build",
                "--stage=test",
            ]
        )
        == 0
    )
    graph = read_graph(root)
    assert graph is not None
    # Verify modulefiles + source + build + test are all targeted by --only tests.
    expected_roles = {
        node.role
        for node in graph.nodes.values()
        if node.role
        in (
            NodeRole.MODULEFILES,
            NodeRole.SOURCE,
            NodeRole.BUILD,
            NodeRole.BUILD_FINISH,
            NodeRole.TEST,
        )
    }
    assert NodeRole.TEST in expected_roles
    code, lines, _ = _watch(root, mocker, caplog, "--only", "tests", "--once")
    assert code == 0
    assert any(f"watching {len(graph.nodes)} node(s)" in line for line in lines)


def test_not_submitted_ticks_flag_is_removed(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        main(["watch", f"--root-dir={tmp_path}", "--not-submitted-ticks", "3"])


def test_watch_build_flag_narrows_to_matching_variant(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "root"
    mocker.patch("cli.commands.run.tick_graph")
    assert (
        main(
            [
                "run",
                f"--config-file={_KOKKOS}",
                f"--root-dir={root}",
                "--toolchain=oneapi",
                "--application=catchem",
                "--stage=build",
                "--stage=test",
            ]
        )
        == 0
    )
    code, lines, _ = _watch(root, mocker, caplog, "--build=musica", "--once")
    assert code == 0
    assert any("watching 2 node(s)" in line for line in lines)


def test_watch_completes_graph_with_modulefiles_node(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "root"
    mocker.patch("cli.commands.run.tick_graph")
    assert (
        main(
            [
                "run",
                f"--config-file={TEMPLATES_DIR / 'ursa-wm.yaml'}",
                f"--root-dir={root}",
                "--toolchain=oneapi",
                "--application=cece",
                "--stage=source",
                "--stage=build",
            ]
        )
        == 0
    )
    graph = read_graph(root)
    assert graph is not None
    assert "00-modulefiles-oneapi" in graph.nodes
    now = datetime.now(UTC)
    for node in graph.nodes.values():
        node.state = NodeState.PASSED
        node.exit_status = 0
        node.started_at = now
        node.finished_at = now
    write_graph(root, graph)

    code, _lines, _ = _watch(root, mocker, caplog)
    assert code == 0
