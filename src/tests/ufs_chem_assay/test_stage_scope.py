"""`report` and `watch` cover only what a run started: `run` records the
stages it selected, and a session or test run is covered when the last run
selected its stage, the stage record holds its script from any run, or its
root already has a ledger. A C7 run of source, build and test then reports
no driver session it never meant to start, and a later build-only run keeps
the test runs an earlier one started (and their staleness) in view."""

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from pytest_mock import MockerFixture
from ulid import ULID

import apptests
from cli.graph import NodeRole, NodeState, read_graph, write_graph
from cli.layout import RunLayout
from cli.main import main
from cli.sessions import current_layout
from jobs import TestProvenance
from logs import LOG_CONVENTIONS
from platforms import Platform, Runtime
from tests.ufs_chem_assay.run_configs import (
    TEMPLATES_DIR,
    load_run_config,
    make_test_run,
    run_config_file,
)

_CLI_LOGGER = f"{LOG_CONVENTIONS.logger_name}.cli"
_GAEA_C7 = TEMPLATES_DIR / "gaea-c7.yaml"
_C7_RUN = ("--stage=source", "--stage=build", "--stage=test")
_PROVENANCE = TestProvenance(
    platform=Platform.GAEA_C7,
    runtime=Runtime.SLURM,
    modulefile="cece_gaea.oneapi",
    build_type="Debug",
    cmake_args=None,
    application_commit="abc1234",
    harness_version="0.1.0-rc.14",
    harness_commit="def5678",
)


def _messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == _CLI_LOGGER]


def _run_c7(
    root: Path, mocker: MockerFixture, *args: str, application: str = "all"
) -> int:
    """`run` of the C7 template with `tick_graph` stubbed."""
    mocker.patch("cli.commands.run.tick_graph")
    return main(
        [
            "run",
            f"--config-file={_GAEA_C7}",
            f"--root-dir={root}",
            f"--application={application}",
            *args,
        ]
    )


def _pass_all_nodes(root: Path) -> None:
    graph = read_graph(root)
    assert graph is not None
    now = datetime.now(UTC) - timedelta(seconds=5)
    for node in graph.nodes.values():
        node.state = NodeState.PASSED
        node.exit_status = 0
        node.started_at = now
        node.finished_at = now
    write_graph(root, graph)


def _report(
    root: Path, caplog: pytest.LogCaptureFixture, *args: str
) -> tuple[int, list[str]]:
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        code = main(["report", f"--root-dir={root}", *args])
    return code, _messages(caplog)


def _watch(
    root: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture, *args: str
) -> tuple[int, list[str]]:
    mocker.patch("cli.scheduler.queue_states", return_value={})
    mocker.patch("cli.commands.watch.time.sleep")
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        code = main(["watch", f"--root-dir={root}", *args])
    return code, _messages(caplog)


def _effective(root: Path) -> dict[str, object]:
    data = yaml.safe_load(current_layout(root).effective_config.read_text())
    assert isinstance(data, dict)
    return data


def _evaluated(root: Path, application: str, build: str | None = None) -> None:
    """A test run of the lane recorded and evaluated (exit 0) in its own
    directory under the graph run, its test node naming it, its row in the
    lane's tests root."""
    graph = read_graph(root)
    assert graph is not None
    (node,) = (
        node
        for node in graph.nodes.values()
        if node.role is NodeRole.TEST
        and node.application == application
        and node.build == build
    )
    test_run_id = str(ULID())
    run_dir = RunLayout(root_dir=root, run_id=node.run_id).test_run_dir(
        "oneapi", application, build, test_run_id
    )
    apptests.record_local(
        make_test_run(run_dir, test_run_id),
        application=application,
        toolchain="oneapi",
        build=build,
        provenance=_PROVENANCE,
    )
    (run_dir / "tests.out").write_text("tic: x\ntoc: y\n")
    tests_root = root / "oneapi" / "tests" / application
    apptests.evaluate(
        run_dir, tests_root / build if build else tests_root, exit_status=0
    )
    node.test_run_id = test_run_id
    write_graph(root, graph)


# ── the recorded selection ──────────────────────────────────────────────────


def test_run_records_the_stages_it_selected(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    root = tmp_path / "root"
    assert _run_c7(root, mocker, *_C7_RUN, "--dry-run") == 0
    assert _effective(root)["selected_stages"] == ["source", "build", "test"]
    assert _run_c7(root, mocker, "--stage=test", "--stage=build", "--dry-run") == 0
    assert _effective(root)["selected_stages"] == ["build", "test"]  # canonical order
    # A plain run selects every stage but resume (CECE alone: CATChem's
    # variants take no driver stage).
    assert _run_c7(root, mocker, "--dry-run", application="cece") == 0
    assert _effective(root)["selected_stages"] == [
        "source",
        "build",
        "test",
        "data",
        "harness",
    ]


def test_an_effective_config_without_the_selection_covers_every_stage(
    tmp_path: Path,
) -> None:
    # Written before the field existed (or by hand): empty, so everything is
    # covered as before.
    config = load_run_config(run_config_file(tmp_path))
    assert config.selected_stages == []


# ── report ──────────────────────────────────────────────────────────────────


def test_report_leaves_out_a_session_no_run_started(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    # The C7 run: source, build and test. CECE's nameless session was never
    # part of it, so the report does not flag it as not submitted.
    root = tmp_path / "root"
    assert _run_c7(root, mocker, *_C7_RUN) == 0
    _pass_all_nodes(root)
    for name, build in (
        ("cece", None),
        ("catchem", "compute"),
        ("catchem", "musica"),
        ("ufs-chem-coupling-protos", None),
    ):
        _evaluated(root, name, build)
    code, lines = _report(root, caplog)
    assert code == 0
    assert lines[0].startswith("report: 0 session(s), 4 test run(s), 8 stage(s) ")
    assert not any("oneapi/cece" in line for line in lines)
    assert (
        lines[-1]
        == "report: no issue in 0 session(s) and 4 test run(s) and 8 stage(s); exit 0"
    )


def test_run_carries_previous_terminal_nodes_into_graph(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    root = tmp_path / "root"
    assert _run_c7(root, mocker, *_C7_RUN) == 0
    _pass_all_nodes(root)
    # A later rebuild of CECE alone selects only the build stage; the earlier
    # terminal test node is preserved in previous_nodes.
    assert _run_c7(root, mocker, "--stage=build", application="cece") == 0
    assert _effective(root)["selected_stages"] == ["build"]
    graph = read_graph(root)
    assert graph is not None
    assert "04-test-cece-oneapi" in graph.previous_nodes


def test_report_covers_the_test_run_a_later_build_only_run_carried_over(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    # A test run, then a build-only run (no test stage selected): the earlier
    # run's test node is carried over, and the test run it names, under the
    # earlier graph run, is still reported.
    root = tmp_path / "root"
    assert _run_c7(root, mocker, *_C7_RUN, application="cece") == 0
    _pass_all_nodes(root)
    _evaluated(root, "cece")
    earlier = current_layout(root).run_id
    assert _run_c7(root, mocker, "--stage=source", "--stage=build") == 0
    assert current_layout(root).run_id != earlier
    _code, lines = _report(root, caplog, "--only", "tests")
    assert any(line.startswith("tests cece/oneapi ") for line in lines)
    assert not any("not submitted" in line for line in lines if "cece" in line)
    # A lane whose test stage no run started is left out.
    assert not any(line.startswith("tests catchem") for line in lines)


def test_report_covers_a_dry_run_selection(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    # A dry run records nothing, but its selection says what a run of the
    # same scripts would start: the test runs, not the session.
    root = tmp_path / "root"
    assert _run_c7(root, mocker, *_C7_RUN, "--dry-run") == 0
    code, lines = _report(root, caplog)
    assert code == 1
    assert lines[0].startswith("report: 0 session(s), 4 test run(s) under ")


# ── watch ───────────────────────────────────────────────────────────────────


def test_watch_follows_the_test_runs_of_a_run_without_sessions(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "root"
    assert _run_c7(root, mocker, *_C7_RUN) == 0
    _pass_all_nodes(root)
    for name, build in (
        ("cece", None),
        ("catchem", "compute"),
        ("catchem", "musica"),
        ("ufs-chem-coupling-protos", None),
    ):
        _evaluated(root, name, build)
    code, lines = _watch(root, mocker, caplog)
    assert code == 0
    assert any("0 session(s) and 4 test run(s)" in line for line in lines)


def test_watch_drives_source_and_build_only_runs(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "root"
    assert _run_c7(root, mocker, "--stage=source", "--stage=build") == 0
    _pass_all_nodes(root)
    code, lines = _watch(root, mocker, caplog)
    assert code == 0
    assert any(line.startswith("watching ") for line in lines)


def test_watch_refuses_a_dry_run_graph(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "root"
    assert _run_c7(root, mocker, "--dry-run", application="cece") == 0
    code, lines = _watch(root, mocker, caplog)
    assert code == 1
    assert "--dry-run" in lines[-1]
