"""`run` + `watch` DAG wiring: `run` builds `graph.json`, guards against a live
root, starts the first ready wave via `tick_graph`, and under `--watch` always
delegates to `watch_root` (even for `source`/`build`-only runs)."""

from __future__ import annotations

import logging
import re
from pathlib import Path

import pytest
import yaml
from pytest_mock import MockerFixture

import logs
from cli.graph import NodeState, TaskGraph, read_graph, write_graph
from cli.main import main
from cli.sessions import current_layout
from cli.stages import STAGE_CONVENTIONS
from tests.ufs_chem_assay.run_configs import REMOVE, TEMPLATES_DIR, run_config_file

_CLI_LOGGER = f"{logs.LOG_CONVENTIONS.logger_name}.cli"


def _daily(tmp_path: Path, stages: list[str]) -> Path:
    path = tmp_path / "c7.local.yaml"
    data = {
        "extends": str(TEMPLATES_DIR / "gaea-c7.yaml"),
        "root_dir": str(tmp_path / "root"),
        "selected_applications": ["catchem"],
        "selected_stages": stages,
    }
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    return path


def _mark_all_running(
    _root_dir: Path, _config: object, graph: TaskGraph, **_kw: object
) -> bool:
    for node in graph.nodes.values():
        if not node.needs:
            node.state = NodeState.RUNNING
    return True


def _mark_all_failed(
    _root_dir: Path, _config: object, graph: TaskGraph, **_kw: object
) -> bool:
    for node in graph.nodes.values():
        node.state = NodeState.FAILED
        node.exit_status = 1
    return True


def _mark_all_passed(
    _root_dir: Path, _config: object, graph: TaskGraph, **_kw: object
) -> bool:
    for node in graph.nodes.values():
        node.state = NodeState.PASSED
        node.exit_status = 0
    return True


def _run(
    config: Path,
    caplog: pytest.LogCaptureFixture,
    *args: str,
) -> tuple[int, list[str]]:
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        code = main(["run", f"--config-file={config}", *args])
    return code, [r.getMessage() for r in caplog.records if r.name == _CLI_LOGGER]


def test_run_watches_its_root_after_starting_ready_wave(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    tick = mocker.patch("cli.commands.run.tick_graph", side_effect=_mark_all_running)
    watch = mocker.patch("cli.commands.run.watch_root", return_value=0)
    config = _daily(tmp_path, ["build", "test"])
    code, _messages = _run(config, caplog, "--watch")
    assert code == 0
    tick.assert_called_once()
    watch.assert_called_once_with(tmp_path / "root")


def test_run_watch_runs_for_source_and_build_only(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    mocker.patch("cli.commands.run.tick_graph", side_effect=_mark_all_running)
    watch = mocker.patch("cli.commands.run.watch_root", return_value=0)
    code, _messages = _run(_daily(tmp_path, ["source", "build"]), caplog, "--watch")
    assert code == 0
    watch.assert_called_once_with(tmp_path / "root")


def test_watchs_status_is_the_runs_status(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    mocker.patch("cli.commands.run.tick_graph", side_effect=_mark_all_running)
    mocker.patch("cli.commands.run.watch_root", return_value=1)
    code, _ = _run(_daily(tmp_path, ["test"]), caplog, "--watch")
    assert code == 1


def test_a_dry_run_skips_watch_and_writes_graph(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    tick = mocker.patch("cli.commands.run.tick_graph")
    watch = mocker.patch("cli.commands.run.watch_root")
    code, messages = _run(_daily(tmp_path, ["test"]), caplog, "--watch", "--dry-run")
    assert code == 0
    tick.assert_not_called()
    watch.assert_not_called()
    assert any("dry run: wrote" in m and "nothing executed" in m for m in messages)
    assert messages[-1] == "run: dry run, watch skipped"
    graph = read_graph(tmp_path / "root")
    assert graph is not None
    assert graph.dry_run is True


def test_without_watch_logs_hint_when_nodes_still_active(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    mocker.patch("cli.commands.run.tick_graph", side_effect=_mark_all_running)
    watch = mocker.patch("cli.commands.run.watch_root")
    code, messages = _run(_daily(tmp_path, ["test"]), caplog)
    assert code == 0
    watch.assert_not_called()
    assert (
        "run: started initial ready node(s); run `ufs-chem-assay watch` to drive remaining stages"
        in messages
    )


def test_without_watch_returns_nonzero_when_tick_zero_settles_failed(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    mocker.patch("cli.commands.run.tick_graph", side_effect=_mark_all_failed)
    code, _messages = _run(_daily(tmp_path, ["test"]), caplog)
    assert code == 1


def test_without_watch_returns_zero_when_tick_zero_settles_passed(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    mocker.patch("cli.commands.run.tick_graph", side_effect=_mark_all_passed)
    code, _messages = _run(_daily(tmp_path, ["test"]), caplog)
    assert code == 0


def test_live_root_guard_blocks_run_and_dry_run(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    config = _daily(tmp_path, ["source"])
    root = tmp_path / "root"
    # Seed a non-dry-run graph on disk.
    mocker.patch("cli.commands.run.tick_graph", side_effect=_mark_all_running)
    code, _ = _run(config, caplog)
    assert code == 0
    existing = read_graph(root)
    assert existing is not None
    original_run_id = existing.run_id

    # Simulate an active node still running on that root.
    mocker.patch(
        "cli.commands.run.live_running_nodes", return_value=["01-source-catchem-oneapi"]
    )
    for extra in ((), ("--dry-run",)):
        code, messages = _run(config, caplog, *extra)
        assert code == 1
        combined = "\n".join(messages)
        assert "01-source-catchem-oneapi" in combined
        assert f"ufs-chem-assay watch --root-dir={root}" in combined
        assert f"ufs-chem-assay cancel --root-dir={root}" in combined
        after = read_graph(root)
        assert after is not None
        assert after.run_id == original_run_id


def test_the_real_watch_lands_in_the_transcript_under_its_own_tag(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    # A test-only run where the test binary is missing -> fails synchronously on
    # tick 0; watch then runs, reports the failed graph, and returns 1.
    mocker.patch("cli.scheduler.queue_states", return_value={})
    mocker.patch("cli.commands.watch.time.sleep")
    code, _messages = _run(_daily(tmp_path, ["test"]), caplog, "--watch")
    assert code == 1
    assert logs.current_command() == "run"  # restored after the watch
    (transcript,) = current_layout(tmp_path / "root").logs_dir.glob("assay-run.log")
    lines = transcript.read_text().splitlines()
    assert any("[watch]" in line for line in lines)
    assert re.search(r"\[run\]: run: watch exit 1$", lines[-1])


def test_live_root_guard_reconciles_against_existing_effective_config(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "root"
    cece_cfg = run_config_file(
        tmp_path,
        "ursa.yaml",
        overrides={
            "applications.cece.build_node": "compute",
            "selected_applications": ["cece"],
            "selected_stages": ["build"],
        },
        root_dir=root,
    )
    monetio_cfg = run_config_file(
        tmp_path,
        "local.yaml",
        overrides={
            "applications.cece": REMOVE,
            "selected_applications": ["monetio"],
            "selected_stages": ["source"],
        },
        root_dir=root,
    )

    def _seed_running_cece_build() -> None:
        mocker.patch("cli.commands.run.tick_graph", side_effect=_mark_all_running)
        code, _ = _run(cece_cfg, caplog)
        assert code == 0
        graph = read_graph(root)
        assert graph is not None
        node = graph.nodes["02-build-cece"]
        node.state = NodeState.RUNNING
        node.job_id = "9001"
        write_graph(root, graph)

    _seed_running_cece_build()

    # 1. Still running in Slurm: refuses cleanly with exit 1 (no KeyError).
    mocker.patch("cli.scheduler.queue_states", return_value={"9001": "RUNNING"})
    code, messages = _run(monetio_cfg, caplog, "--dry-run")
    assert code == 1
    assert "02-build-cece" in "\n".join(messages)

    # 2. Finished in Slurm, no sacct record, marker present: reconciles against
    # the root's cece run-config.yaml (not monetio's config!) and settles cleanly.
    marker = root / "CECE" / "build" / STAGE_CONVENTIONS.build_ok_marker
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("")
    mocker.patch("cli.scheduler.queue_states", return_value={})
    mocker.patch("cli.scheduler.slurm_accounting", return_value=None)
    code, _ = _run(monetio_cfg, caplog, "--dry-run")
    assert code == 0

    # 3. Effective run-config.yaml missing: falls back to incoming monetio
    # config, catches KeyError in live_running_nodes, and refuses cleanly.
    _seed_running_cece_build()
    current_layout(root).effective_config.unlink()
    mocker.patch("cli.scheduler.queue_states", return_value={})
    mocker.patch("cli.scheduler.slurm_accounting", return_value=None)
    code, messages = _run(monetio_cfg, caplog, "--dry-run")
    assert code == 1
    assert "02-build-cece" in "\n".join(messages)
