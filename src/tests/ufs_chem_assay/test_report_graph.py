"""`graph.json`-backed reporting: StageSummary, outcome_text, summarize_stage,
summarize_tests, summarize_session, and `ufs-chem-assay report --root-dir`."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pytest_mock import MockerFixture
from ulid import ULID

import apptests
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
from cli.run_report import (
    IssueKind,
    RunReport,
    StageSummary,
    outcome_text,
    render,
    summarize_session,
    summarize_stage,
    summarize_tests,
)
from cli.sessions import current_layout
from jobs import TestProvenance
from logs import LOG_CONVENTIONS
from platforms import Platform, Runtime
from tests.ufs_chem_assay.run_configs import (
    TEMPLATES_DIR,
    make_test_run,
    run_config_file,
)

_CLI_LOGGER = f"{LOG_CONVENTIONS.logger_name}.cli"
_T0 = datetime(2026, 12, 1, 18, 0, tzinfo=UTC)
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


def _node(
    node_id: str,
    role: NodeRole,
    stage: Stage,
    *,
    application: str | None = "cece",
    toolchain: str | None = "oneapi",
    build: str | None = None,
    session: str | None = None,
    state: NodeState = NodeState.PASSED,
    blocked_by: str | None = None,
    exit_status: int | None = 0,
    detail: str | None = None,
    started_at: datetime | None = _T0,
    finished_at: datetime | None = _T0,
    log: Path | None = None,
    run_id: str = "01JRUN1",
) -> GraphNode:
    return GraphNode(
        id=node_id,
        script=f"{node_id}.sh",
        role=role,
        stage=stage,
        application=application,
        toolchain=toolchain,
        build=build,
        session=session,
        kind=NodeKind.LOCAL,
        state=state,
        blocked_by=blocked_by,
        exit_status=exit_status,
        detail=detail,
        started_at=started_at,
        finished_at=finished_at,
        log=log,
        run_id=run_id,
    )


def _messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == _CLI_LOGGER]


# ── StageSummary.label & outcome_text ────────────────────────────────────────


def test_stage_summary_labels() -> None:
    mod_tc = _node(
        "00-modulefiles-oneapi", NodeRole.MODULEFILES, Stage.SOURCE, application=None
    )
    mod_none = _node(
        "00-modulefiles",
        NodeRole.MODULEFILES,
        Stage.SOURCE,
        application=None,
        toolchain=None,
    )
    finish = _node(
        "02-build-finish-catchem-oneapi-compute",
        NodeRole.BUILD_FINISH,
        Stage.BUILD,
        application="catchem",
        build="compute",
    )
    build = _node("02-build-cece-oneapi", NodeRole.BUILD, Stage.BUILD)
    assert StageSummary(node=mod_tc, issues=[]).label == "modulefiles oneapi"
    assert StageSummary(node=mod_none, issues=[]).label == "modulefiles"
    assert (
        StageSummary(node=finish, issues=[]).label
        == "build-finish catchem/oneapi/compute"
    )
    assert StageSummary(node=build, issues=[]).label == "build cece/oneapi"


def test_outcome_text_for_all_states() -> None:
    assert (
        outcome_text(_node("n", NodeRole.BUILD, Stage.BUILD, state=NodeState.PASSED))
        == "passed"
    )
    assert (
        outcome_text(
            _node(
                "n",
                NodeRole.BUILD,
                Stage.BUILD,
                state=NodeState.PENDING,
                exit_status=None,
            )
        )
        == "pending"
    )
    assert (
        outcome_text(
            _node(
                "n",
                NodeRole.BUILD,
                Stage.BUILD,
                state=NodeState.RUNNING,
                exit_status=None,
            )
        )
        == "running"
    )
    assert (
        outcome_text(
            _node(
                "n", NodeRole.BUILD, Stage.BUILD, state=NodeState.FAILED, exit_status=2
            )
        )
        == "failed (exit 2)"
    )
    assert (
        outcome_text(
            _node(
                "n",
                NodeRole.BUILD,
                Stage.BUILD,
                state=NodeState.FAILED,
                exit_status=None,
            )
        )
        == "failed"
    )
    assert (
        outcome_text(
            _node(
                "n",
                NodeRole.BUILD,
                Stage.BUILD,
                state=NodeState.BLOCKED,
                blocked_by="01-source-cece",
                exit_status=None,
            )
        )
        == "blocked (by 01-source-cece)"
    )
    assert (
        outcome_text(
            _node(
                "n",
                NodeRole.BUILD,
                Stage.BUILD,
                state=NodeState.BLOCKED,
                blocked_by=None,
                exit_status=None,
            )
        )
        == "blocked"
    )


# ── summarize_stage & _stage_line ────────────────────────────────────────────


def test_summarize_stage_handles_every_node_state(tmp_path: Path) -> None:
    log = tmp_path / "02-build-cece-oneapi.log"
    log.write_text("line1\nerror: link failed\n")

    passed = _node("01-source-cece-oneapi", NodeRole.SOURCE, Stage.SOURCE)
    failed = _node(
        "02-build-cece-oneapi",
        NodeRole.BUILD,
        Stage.BUILD,
        state=NodeState.FAILED,
        exit_status=2,
        detail="compile failed",
        log=log,
    )
    blocked = _node(
        "02-build-finish-cece-oneapi",
        NodeRole.BUILD_FINISH,
        Stage.BUILD,
        state=NodeState.BLOCKED,
        blocked_by=failed.id,
        exit_status=None,
    )
    blocked_orphan = _node(
        "03-data-cece-oneapi",
        NodeRole.DATA,
        Stage.DATA,
        state=NodeState.BLOCKED,
        blocked_by=None,
        exit_status=None,
    )
    pending = _node(
        "01-source-catchem-oneapi",
        NodeRole.SOURCE,
        Stage.SOURCE,
        application="catchem",
        state=NodeState.PENDING,
        exit_status=None,
        started_at=None,
        finished_at=None,
    )
    running = _node(
        "02-build-catchem-oneapi",
        NodeRole.BUILD,
        Stage.BUILD,
        application="catchem",
        state=NodeState.RUNNING,
        exit_status=None,
        started_at=_T0,
        finished_at=None,
    )
    nodes = {
        n.id: n for n in (passed, failed, blocked, blocked_orphan, pending, running)
    }

    s_passed = summarize_stage(passed, nodes)
    assert s_passed.ok
    assert not s_passed.issues

    s_failed = summarize_stage(failed, nodes)
    assert not s_failed.ok
    assert s_failed.issues[0].kind is IssueKind.STAGE_FAILED
    assert "compile failed" in s_failed.issues[0].detail
    assert s_failed.issues[0].out_tail == ["line1", "error: link failed"]
    assert s_failed.issues[0].paths == [log]

    s_blocked = summarize_stage(blocked, nodes)
    assert not s_blocked.ok
    assert s_blocked.issues[0].kind is IssueKind.STAGE_BLOCKED
    assert s_blocked.issues[0].detail == (
        "02-build-finish-cece-oneapi.sh blocked by 02-build-cece-oneapi (failed (exit 2))"
    )

    s_orphan = summarize_stage(blocked_orphan, nodes)
    assert s_orphan.issues[0].kind is IssueKind.STAGE_BLOCKED
    assert "blocked" in s_orphan.issues[0].detail

    s_pending = summarize_stage(pending, nodes)
    assert not s_pending.ok
    assert s_pending.issues[0].kind is IssueKind.NOT_EVALUATED
    assert s_pending.issues[0].detail == "01-source-catchem-oneapi.sh is pending"

    s_running = summarize_stage(running, nodes)
    assert not s_running.ok
    assert s_running.issues[0].kind is IssueKind.NOT_EVALUATED
    assert s_running.issues[0].detail == "02-build-catchem-oneapi.sh is running"

    rendered = render(
        RunReport(
            root_dir=tmp_path,
            generated_at=_T0,
            sessions=[],
            stages=[s_passed, s_failed, s_blocked, s_pending, s_running],
        )
    )
    text = "\n".join(rendered)
    assert "2026-12-01 18:00 UTC  01-source-cece-oneapi.sh" in text
    assert "2026-12-01 18:00 UTC  02-build-catchem-oneapi.sh" in text
    assert "pending  01-source-catchem-oneapi.sh" in text
    assert "[stage-blocked]" in text
    assert "[not-evaluated]" in text
    assert rendered[-1].endswith("exit 1")


# ── summarize_tests & summarize_session with GraphNodes ──────────────────────


def test_summarize_tests_missing_ledger_names_blocked_and_upstream_causes(
    tmp_path: Path,
) -> None:
    build = _node(
        "02-build-cece-oneapi",
        NodeRole.BUILD,
        Stage.BUILD,
        state=NodeState.FAILED,
        exit_status=2,
    )
    test_blocked = _node(
        "04-test-cece-oneapi",
        NodeRole.TEST,
        Stage.TEST,
        state=NodeState.BLOCKED,
        blocked_by=build.id,
        exit_status=None,
    )
    summary = summarize_tests(
        tmp_path / "tests" / "cece",
        run_dir=None,
        application="cece",
        toolchain="oneapi",
        lane={NodeRole.BUILD: build, NodeRole.TEST: test_blocked},
    )
    assert summary.issues[0].kind is IssueKind.NOT_SUBMITTED
    assert summary.issues[0].detail == (
        "no test run: blocked by 02-build-cece-oneapi (failed (exit 2))"
    )

    mod_pending = _node(
        "00-modulefiles-oneapi",
        NodeRole.MODULEFILES,
        Stage.SOURCE,
        application=None,
        state=NodeState.PENDING,
        exit_status=None,
        started_at=None,
        finished_at=None,
    )
    summary_mod = summarize_tests(
        tmp_path / "tests" / "cece",
        run_dir=None,
        application="cece",
        toolchain="oneapi",
        lane={NodeRole.MODULEFILES: mod_pending},
    )
    assert summary_mod.issues[0].detail == (
        "no test run: 00-modulefiles-oneapi.sh pending"
    )


def test_summarize_tests_stale_checks_build_finish_and_respects_dry_run(
    tmp_path: Path,
) -> None:
    tests_root = tmp_path / "tests" / "cece"
    apptests.record_local(
        make_test_run(tests_root),
        application="cece",
        toolchain="oneapi",
        provenance=_PROVENANCE,
    )
    (tests_root / "tests.out").write_text("tic: x\ntoc: y\n")
    apptests.evaluate(tests_root, tests_root, exit_status=0)

    later = datetime.now(UTC) + timedelta(hours=1)
    finish = _node(
        "02-build-finish-cece-oneapi",
        NodeRole.BUILD_FINISH,
        Stage.BUILD,
        started_at=later,
        finished_at=later,
    )
    stale = summarize_tests(
        tests_root,
        run_dir=tests_root,
        application="cece",
        toolchain="oneapi",
        lane={NodeRole.BUILD_FINISH: finish},
    )
    assert [i.kind for i in stale.issues] == [IssueKind.TESTS_STALE]
    assert "02-build-finish-cece-oneapi.sh" in stale.issues[0].detail

    # A later failed test stage also marks an earlier result stale.
    failed_test = _node(
        "04-test-cece-oneapi",
        NodeRole.TEST,
        Stage.TEST,
        state=NodeState.FAILED,
        exit_status=1,
        started_at=later,
        finished_at=later,
    )
    stale_test = summarize_tests(
        tests_root,
        run_dir=tests_root,
        application="cece",
        toolchain="oneapi",
        lane={NodeRole.TEST: failed_test},
    )
    assert [i.kind for i in stale_test.issues] == [IssueKind.TESTS_STALE]
    assert "04-test-cece-oneapi.sh" in stale_test.issues[0].detail

    # dry_run=True suppresses TESTS_STALE.
    not_stale_dry = summarize_tests(
        tests_root,
        run_dir=tests_root,
        application="cece",
        toolchain="oneapi",
        lane={NodeRole.BUILD_FINISH: finish},
        dry_run=True,
    )
    assert not not_stale_dry.issues

    # Nodes with started_at=None are ignored for staleness.
    pending_build = _node(
        "02-build-cece-oneapi",
        NodeRole.BUILD,
        Stage.BUILD,
        state=NodeState.PENDING,
        exit_status=None,
        started_at=None,
        finished_at=None,
    )
    not_stale_pending = summarize_tests(
        tests_root,
        run_dir=tests_root,
        application="cece",
        toolchain="oneapi",
        lane={NodeRole.BUILD: pending_build},
    )
    assert not not_stale_pending.issues


def test_a_test_run_the_latest_test_node_names_is_never_stale(
    tmp_path: Path,
) -> None:
    """The Ursa run 01M9V6M4T54641G6KJK9JZEBBN: the test node started in the
    same millisecond as the test run it minted, its clock finer than the
    ULID's, and failed; the run was flagged stale against its own node."""
    tests_root = tmp_path / "tests" / "cece"
    run = make_test_run(tests_root)
    apptests.record_local(
        run, application="cece", toolchain="oneapi", provenance=_PROVENANCE
    )
    (tests_root / "tests.out").write_text("tic: x\ntoc: y\n")
    apptests.evaluate(tests_root, tests_root, exit_status=1)
    minted = ULID.from_str(run.test_run_id).datetime
    own = _node(
        "04-test-cece-oneapi",
        NodeRole.TEST,
        Stage.TEST,
        state=NodeState.FAILED,
        exit_status=1,
        started_at=minted + timedelta(microseconds=899),
        finished_at=minted + timedelta(minutes=18),
    ).model_copy(update={"test_run_id": run.test_run_id})

    def kinds(node: GraphNode) -> list[IssueKind]:
        summary = summarize_tests(
            tests_root,
            run_dir=tests_root,
            application="cece",
            toolchain="oneapi",
            lane={NodeRole.TEST: node},
        )
        return [i.kind for i in summary.issues]

    assert IssueKind.TESTS_STALE not in kinds(own)
    # Naming another test run, the node's result is not this one: stale,
    # whatever the times say.
    other = own.model_copy(
        update={"test_run_id": str(ULID()), "started_at": minted - timedelta(hours=1)}
    )
    assert IssueKind.TESTS_STALE in kinds(other)


def test_summarize_session_missing_run_yaml_includes_harness_node_cause(
    tmp_path: Path,
) -> None:
    build = _node(
        "02-build-cece",
        NodeRole.BUILD,
        Stage.BUILD,
        toolchain=None,
        state=NodeState.FAILED,
        exit_status=2,
    )
    harness_blocked = _node(
        "05-harness-cece-s1",
        NodeRole.HARNESS,
        Stage.HARNESS,
        toolchain=None,
        session="s1",
        state=NodeState.BLOCKED,
        blocked_by=build.id,
        exit_status=None,
    )
    summary = summarize_session(
        tmp_path / "out",
        application="cece",
        session="s1",
        node=harness_blocked,
        all_nodes={build.id: build, harness_blocked.id: harness_blocked},
    )
    assert summary.issues[0].kind is IssueKind.NOT_SUBMITTED
    assert "05-harness-cece-s1.sh blocked by 02-build-cece (failed (exit 2))" in (
        summary.issues[0].detail
    )

    harness_pending = _node(
        "05-harness-cece-s1",
        NodeRole.HARNESS,
        Stage.HARNESS,
        toolchain=None,
        session="s1",
        state=NodeState.PENDING,
        exit_status=None,
        started_at=None,
        finished_at=None,
    )
    summary_pending = summarize_session(
        tmp_path / "out",
        application="cece",
        session="s1",
        node=harness_pending,
    )
    assert "05-harness-cece-s1.sh pending" in summary_pending.issues[0].detail


# ── CLI `report --root-dir` backed by graph.json ─────────────────────────────


def test_report_exits_one_for_pending_graph_nodes(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    mocker.patch("cli.commands.run.tick_graph")
    root = tmp_path / "root"
    config = run_config_file(tmp_path, root_dir=root)
    assert (
        main(
            [
                "run",
                f"--config-file={config}",
                "--application=cece",
                "--stage=source",
                "--stage=build",
            ]
        )
        == 0
    )
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        code = main(["report", f"--root-dir={root}"])
    assert code == 1
    text = "\n".join(_messages(caplog))
    assert "[not-evaluated] 01-source-cece.sh is pending" in text
    assert "[not-evaluated] 02-build-cece.sh is pending" in text


def test_report_shows_modulefiles_and_blocked_downstream_from_graph(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    mocker.patch("cli.commands.run.tick_graph")
    root = tmp_path / "root"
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
    assert isinstance(graph, TaskGraph)
    log = current_layout(root).logs_dir / "00-modulefiles-oneapi.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("git fetch failed\n")
    mod = graph.nodes["00-modulefiles-oneapi"]
    mod.state = NodeState.FAILED
    mod.exit_status = 128
    mod.started_at = _T0
    mod.finished_at = _T0
    mod.log = log
    src = graph.nodes["01-source-cece-oneapi"]
    src.state = NodeState.PASSED
    src.exit_status = 0
    src.started_at = _T0
    src.finished_at = _T0
    bld = graph.nodes["02-build-cece-oneapi"]
    bld.state = NodeState.BLOCKED
    bld.blocked_by = mod.id
    bld.finished_at = _T0
    write_graph(root, graph)

    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        code = main(["report", f"--root-dir={root}"])
    assert code == 1
    text = "\n".join(_messages(caplog))
    assert "modulefiles oneapi" in text
    assert "[stage-failed] 00-modulefiles-oneapi.sh failed (exit 128)" in text
    assert "git fetch failed" in text
    assert (
        "[stage-blocked] 02-build-cece-oneapi.sh blocked by 00-modulefiles-oneapi "
        "(failed (exit 128))"
    ) in text


def test_report_includes_previous_nodes_for_started_and_handles_missing_graph(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    mocker.patch("cli.commands.run.tick_graph")
    root = tmp_path / "root"
    config = run_config_file(
        tmp_path,
        root_dir=root,
        overrides={
            "applications.cece.cmake_args": [
                "-DCMAKE_BUILD_TYPE=Debug",
                "-DENABLE_ESMF=ON",
            ],
            "applications.cece.targets": ["all"],
            "applications.cece.tests": {"enabled": True, "ntasks": 4},
        },
    )
    # Run full pipeline first and mark all nodes passed.
    assert main(["run", f"--config-file={config}", "--application=cece"]) == 0
    graph = read_graph(root)
    assert graph is not None
    for node in graph.nodes.values():
        node.state = NodeState.PASSED
        node.exit_status = 0
        node.started_at = _T0
        node.finished_at = _T0
    write_graph(root, graph)

    # A subsequent build-only run carries previous TEST and HARNESS nodes into
    # previous_nodes, keeping both test runs and sessions in `report`'s view.
    assert (
        main(
            [
                "run",
                f"--config-file={config}",
                "--application=cece",
                "--stage=build",
            ]
        )
        == 0
    )
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        code = main(["report", f"--root-dir={root}"])
    assert code == 1
    header = _messages(caplog)[0]
    assert "2 session(s), 1 test run(s)" in header

    # Without graph.json there is no current run to report: `report` names
    # the command that writes it.
    (root / "graph.json").unlink()
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        code = main(["report", f"--root-dir={root}"])
    assert code == 1
    assert "graph.json does not exist" in _messages(caplog)[-1]
