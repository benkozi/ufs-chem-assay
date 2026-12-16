"""The applications' own test runs as `watch`, `report`, `cancel` and
`record-benchmarks` see them: the test job in the same squeue tick as the
sessions' jobs, evaluated in-process when it leaves the queue; the report's
line and issues from the tests root's files; the scancel; the committed
per-application rows. Slurm is mocked; ledgers, reports and rows are real."""

import logging
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from pytest_mock import MockerFixture

from apptests import JunitFailure, evaluate
from benchmarks import SlurmAccounting, read_test_benchmarks_csv
from cli.graph import NodeRole, NodeState, read_graph, write_graph
from cli.layout import RunLayout
from cli.main import main
from cli.run_report import (
    FailureReason,
    IssueKind,
    RunReport,
    SessionState,
    TestsSummary,
    reason_lines,
    render,
    summarize_tests,
)
from jobs import (
    TestJob,
    TestLedger,
    TestProvenance,
    read_test_ledger,
    write_test_ledger,
)
from logs import LOG_CONVENTIONS
from models.conventions import CONVENTIONS
from platforms import Platform, Runtime
from selection import SELECTION_CONVENTIONS
from tests.ufs_chem_assay.run_configs import run_config_file
from tests.ufs_chem_assay.test_watch import _ledger

_CLI_LOGGER = f"{LOG_CONVENTIONS.logger_name}.cli"
_TESTS_ENABLED: dict[str, object] = {
    "applications.cece.cmake_args": ["-DCMAKE_BUILD_TYPE=Debug", "-DENABLE_ESMF=ON"],
    "applications.cece.targets": ["all"],
    "applications.cece.tests": {"enabled": True, "ntasks": 4},
}
_PASSING = (
    "<testsuite>"
    '<testcase name="CeceCore.Init" time="1.5"/><testcase name="CeceIo.Write" time="0.5"/>'
    '<testcase name="CeceMpi.Four" status="notrun"><skipped/></testcase>'
    "</testsuite>"
)
_FAILING = _PASSING.replace(
    '<testcase name="CeceIo.Write" time="0.5"/>',
    '<testcase name="CeceIo.Write" time="0.5"><failure message=""/></testcase>',
)
_SUBMITTED = datetime.now(UTC)  # within its deadline: nothing is overdue


def _render(
    tmp_path: Path, mocker: MockerFixture, overrides: dict[str, object] | None
) -> Path:
    mocker.patch("cli.commands.run.tick_graph")
    config = run_config_file(tmp_path, overrides=overrides, root_dir=tmp_path / "root")
    assert (
        main(["run", f"--config-file={config}", "--application=cece", "--dry-run"]) == 0
    )
    return tmp_path / "root"


def _activate_test_node(
    root: Path,
    *,
    test_state: NodeState = NodeState.RUNNING,
    job_id: str | None = "4242",
    cluster: str | None = None,
    started_at: datetime | None = None,
    harness_running: bool = False,
) -> None:
    """Turn a dry-run graph into a live graph with upstream nodes passed and
    `04-test-cece` configured for watch tests."""
    graph = read_graph(root)
    assert graph is not None
    graph.dry_run = False
    now = started_at or datetime.now(UTC)
    for node in graph.nodes.values():
        if node.role in (NodeRole.SOURCE, NodeRole.BUILD, NodeRole.DATA):
            node.state = NodeState.PASSED
            node.exit_status = 0
            node.started_at = now
            node.finished_at = now
        elif node.role is NodeRole.TEST:
            node.state = test_state
            node.job_id = job_id
            if job_id is not None:
                node.test_run_id = node.test_run_id or _TEST_RUN
            node.cluster = cluster
            node.started_at = now
            if test_state is NodeState.PASSED:
                node.exit_status = 0
                node.finished_at = now
        elif node.role is NodeRole.HARNESS and harness_running:
            node.state = NodeState.RUNNING
            node.started_at = now
    write_graph(root, graph)


@pytest.fixture
def rendered(tmp_path: Path, mocker: MockerFixture) -> Path:
    """A `run --dry-run` of the Ursa template with CECE's tests enabled."""
    mocker.patch("apptests.scancel")
    mocker.patch("cli.commands.watch.time.sleep")
    return _render(tmp_path, mocker, _TESTS_ENABLED)


def _tests_root(root: Path) -> Path:
    return root / "tests" / "cece"


_TEST_RUN = "01JTESTRUNTESTRUNTESTRUNTE"


def _point_test_node(root: Path, test_run_id: str = _TEST_RUN) -> None:
    """The graph live, its test lane passed and its test node naming the
    test run `test_run_id`: what the scheduler records when it starts the
    node (_activate_test_node sets another state)."""
    graph = read_graph(root)
    assert graph is not None
    if graph.dry_run:
        graph.dry_run = False
        now = datetime.now(UTC)
        for node in graph.nodes.values():
            if node.role in (
                NodeRole.SOURCE,
                NodeRole.BUILD,
                NodeRole.DATA,
                NodeRole.TEST,
            ):
                node.state = NodeState.PASSED
                node.exit_status = 0
                node.started_at = now
                node.finished_at = now
    graph.nodes["04-test-cece"].test_run_id = test_run_id
    write_graph(root, graph)


def _run_dir(root: Path, test_run_id: str | None = None) -> Path:
    """A test run's directory under the root's graph run: `test_run_id`'s,
    else the one the graph's test node names (else the default run's)."""
    graph = read_graph(root)
    assert graph is not None
    named = graph.nodes["04-test-cece"].test_run_id
    return RunLayout(root_dir=root, run_id=graph.run_id).test_run_dir(
        None, "cece", None, test_run_id or named or _TEST_RUN
    )


def _submitted(root: Path, job_id: str = "4242", **overrides: object) -> TestLedger:
    """The ledger `submit-tests` leaves, in its test run's directory, the
    graph's test node naming the run."""
    test_run_id = str(overrides.get("run_id", _TEST_RUN))
    run_dir = _run_dir(root, test_run_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    graph = read_graph(root)
    assert graph is not None
    values: dict[str, object] = {
        "run_id": test_run_id,
        "graph_run_id": graph.run_id,
        "application": "cece",
        "submitted_by": "me@ufe01",
        "provenance": TestProvenance(
            platform=Platform.URSA,
            runtime=Runtime.SLURM,
            modulefile="cece_ursa.intelllvm",
            build_type="Debug",
            cmake_args="-DCMAKE_BUILD_TYPE=Debug -DENABLE_ESMF=ON",
            application_commit="36da92e0f02ec9aa05d4261596927527350509b8",
            harness_version="0.1.0-rc.11",
            harness_commit="abc123",
        ),
        "job": TestJob(
            job_id=job_id,
            script=root / "scripts" / "04-test-cece.sbatch",
            timeout_s=300,
            queue_wait_s=3600,
            submitted_at=_SUBMITTED,
        ),
        "out_path": run_dir / f"tests-{job_id}.out",
        "junit_path": run_dir / f"tests-{job_id}.xml",
    }
    values.update(overrides)
    ledger = TestLedger.model_validate(values)
    write_test_ledger(ledger, run_dir)
    _point_test_node(root, test_run_id)
    return ledger


def _finish(root: Path, junit: str | None = _PASSING, job_id: str = "4242") -> None:
    run_dir = _run_dir(root)
    (run_dir / f"tests-{job_id}.out").write_text(
        "tic: 2026-11-16T12:00:00Z\n"
        + "".join(f"line {i}\n" for i in range(30))
        + "toc: 2026-11-16T12:01:00Z\n"
    )
    if junit is not None:
        (run_dir / f"tests-{job_id}.xml").write_text(junit)


def _accounting(
    mocker: MockerFixture, state: str = "COMPLETED", exit_code: int = 0
) -> None:
    mocker.patch(
        "apptests.slurm_accounting",
        return_value=SlurmAccounting(
            job_id="4242",
            submit=None,
            start=None,
            end=None,
            elapsed_s=62.0,
            queue_s=5.0,
            max_rss_kb=1000,
            state=state,
            exit_code=exit_code,
        ),
    )


def _messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == _CLI_LOGGER]


def _watch(root: Path, *args: str) -> int:
    return main(["watch", f"--root-dir={root}", *args])


def _report(root: Path, *args: str) -> int:
    return main(["report", f"--root-dir={root}", *args])


# ── watch ────────────────────────────────────────────────────────────────────


def test_watch_once_reports_an_unsubmitted_test_run(
    rendered: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    _activate_test_node(rendered, test_state=NodeState.PENDING, job_id=None)
    states = mocker.patch("cli.scheduler.queue_states", return_value={})
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _watch(rendered, "--only", "tests", "--once") == 0
    states.assert_not_called()
    assert any("1 pending" in m for m in _messages(caplog))


def test_watch_waits_for_the_test_job_then_evaluates_it_in_process(
    rendered: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    _submitted(rendered)
    _finish(rendered)
    _accounting(mocker)
    _activate_test_node(rendered)
    states = mocker.patch(
        "cli.scheduler.queue_states",
        side_effect=[{"4242": "PENDING"}, {"4242": "RUNNING"}, {}],
    )
    again = mocker.patch("apptests.queue_states")
    spawn = mocker.patch("cli.scheduler._spawn_local_worker")
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _watch(rendered, "--only", "tests") == 0
    assert [call.args[0] for call in states.call_args_list] == [["4242"]] * 3
    again.assert_not_called()  # the tick's poll is the evidence: no second squeue
    spawn.assert_not_called()  # no resume script: the evaluation is in-process
    messages = _messages(caplog)
    assert (
        messages[-1]
        == "report: no issue in 0 session(s) and 1 test run(s) and 2 stage(s); exit 0"
    )
    ledger = read_test_ledger(_run_dir(rendered))
    assert ledger.exit_status == 0
    (row,) = read_test_benchmarks_csv(_tests_root(rendered) / CONVENTIONS.benchmarks)
    assert (row.wall_s, row.elapsed_s) == (60.0, 62.0)


def test_watch_only_tests_exits_zero_when_untargeted_data_is_pending(
    rendered: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    _submitted(rendered)
    _finish(rendered)
    _accounting(mocker)
    _activate_test_node(rendered)
    # Leave 03-data-cece PENDING (untargeted by --only tests).
    graph = read_graph(rendered)
    assert graph is not None
    data_node = graph.nodes["03-data-cece"]
    data_node.state = NodeState.PENDING
    data_node.exit_status = None
    data_node.started_at = None
    data_node.finished_at = None
    write_graph(rendered, graph)

    mocker.patch("cli.scheduler.queue_states", return_value={})
    mocker.patch("cli.scheduler._spawn_local_worker")
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _watch(rendered, "--only", "tests") == 0
    messages = _messages(caplog)
    assert (
        messages[-1]
        == "report: no issue in 0 session(s) and 1 test run(s) and 2 stage(s); exit 0"
    )


def test_watch_exit_follows_the_tests_verdict(
    rendered: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    _submitted(rendered)
    _finish(rendered, _FAILING)
    _accounting(mocker, state="FAILED", exit_code=8)
    _activate_test_node(rendered)
    mocker.patch("cli.scheduler.queue_states", return_value={})
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _watch(rendered, "--only", "tests") == 1
    messages = _messages(caplog)
    assert any(m.startswith("  [tests-failed] 1 of 3 tests failed") for m in messages)
    assert "    failed (1): CeceIo.Write" in messages
    assert messages[-1] == (
        "report: 1 issue(s) in 1 of 0 session(s) and 1 test run(s) and 2 stage(s); exit 1"
    )


def test_watch_polls_the_sessions_and_the_tests_in_one_squeue(
    rendered: Path, mocker: MockerFixture
) -> None:
    _ledger(rendered, "simple-maccity", ["10"])
    _ledger(rendered, "gcafs-anthro", ["20"])
    _submitted(rendered)
    _activate_test_node(rendered, harness_running=True)
    states = mocker.patch(
        "cli.scheduler.queue_states",
        return_value={"10": "RUNNING", "20": "PENDING", "4242": "PENDING"},
    )
    assert _watch(rendered, "--once") == 0
    states.assert_called_once()
    assert sorted(states.call_args.args[0]) == ["10", "20", "4242"]


def test_watch_leaves_an_evaluated_test_run_alone(
    rendered: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    _submitted(rendered)
    _finish(rendered)
    _accounting(mocker)
    mocker.patch("apptests.queue_states", return_value={})
    assert main(["evaluate-tests", f"--root-dir={rendered}", "--application=cece"]) == 0
    _activate_test_node(rendered, test_state=NodeState.PASSED)
    states = mocker.patch("cli.scheduler.queue_states")
    eval_fn = mocker.patch("cli.scheduler.apptests.evaluate")
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _watch(rendered, "--only", "tests") == 0
    states.assert_not_called()  # nothing running to ask about
    eval_fn.assert_not_called()
    assert any("2 passed / 0 failed / 1 skipped" in m for m in _messages(caplog))


def test_watch_polls_each_cluster_once(rendered: Path, mocker: MockerFixture) -> None:
    # Sessions' jobs recorded without a cluster and a test job on c7: one
    # squeue per cluster per tick, each naming its own.
    _ledger(rendered, "simple-maccity", ["10"])
    _ledger(rendered, "gcafs-anthro", ["20"])
    ledger = _submitted(rendered)
    assert ledger.job is not None
    write_test_ledger(
        ledger.model_copy(
            update={"job": ledger.job.model_copy(update={"cluster": "c7"})}
        ),
        _run_dir(rendered),
    )
    _activate_test_node(rendered, cluster="c7", harness_running=True)
    mocker.patch("cli.scheduler.scancel")
    states = mocker.patch(
        "cli.scheduler.queue_states",
        side_effect=[{"4242": "PENDING"}, {"10": "RUNNING", "20": "PENDING"}],
    )
    assert _watch(rendered, "--once") == 0
    assert [(sorted(c.args[0]), c.kwargs) for c in states.call_args_list] == [
        (["4242"], {"clusters": "c7"}),
        (["10", "20"], {"clusters": None}),
    ]


def test_watch_only_narrows_to_one_kind(
    rendered: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    _ledger(rendered, "simple-maccity", ["10"])
    _submitted(rendered)
    _activate_test_node(rendered, harness_running=True)
    mocker.patch(
        "cli.scheduler.queue_states",
        return_value={"10": "RUNNING", "4242": "PENDING"},
    )
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _watch(rendered, "--only", "sessions", "--once") == 0
    # 01-source + 02-build + 03-data + 2 harness + 2 resume = 7 nodes (excludes 04-test).
    assert any("watching 7 node(s)" in m for m in _messages(caplog))
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _watch(rendered, "--only", "tests", "--once") == 0
    # 01-source + 02-build + 04-test = 3 nodes (excludes data/harness/resume).
    assert any("watching 3 node(s)" in m for m in _messages(caplog))


def test_watch_reports_an_evaluation_that_failed(
    rendered: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    _submitted(rendered)
    _activate_test_node(rendered)
    mocker.patch("cli.scheduler.queue_states", return_value={})
    mocker.patch("cli.scheduler.apptests.evaluate", side_effect=ValueError("no row"))
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _watch(rendered, "--only", "tests") == 1
    graph = read_graph(rendered)
    assert graph is not None
    assert graph.nodes["04-test-cece"].state is NodeState.FAILED
    assert graph.nodes["04-test-cece"].detail == "no row"


def test_watch_reports_an_unreadable_ledger_instead_of_raising(
    rendered: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    root = _run_dir(rendered)
    root.mkdir(parents=True)
    (root / CONVENTIONS.test_ledger).write_text("jobs: [\n")
    _activate_test_node(rendered)
    mocker.patch("cli.scheduler.queue_states", return_value={})
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _watch(rendered, "--only", "tests") == 1
    graph = read_graph(rendered)
    assert graph is not None
    assert graph.nodes["04-test-cece"].state is NodeState.FAILED
    assert graph.nodes["04-test-cece"].detail is not None
    assert "not a test ledger" in graph.nodes["04-test-cece"].detail


def test_report_survives_an_unreadable_ledger(rendered: Path) -> None:
    _point_test_node(rendered)
    root = _run_dir(rendered)
    root.mkdir(parents=True)
    (root / CONVENTIONS.test_ledger).write_text("jobs: []\n")
    summary = summarize_tests(_tests_root(rendered), run_dir=root, application="cece")
    assert summary.state is SessionState.NOT_EVALUATED
    assert (summary.run_id, summary.exit_status, summary.job_id) == (None, None, None)
    (issue,) = summary.issues
    assert issue.kind is IssueKind.NOT_EVALUATED
    assert "not a test ledger" in issue.detail
    assert _report(rendered, "--only", "tests") == 1


def test_watch_gives_up_on_a_test_job_queued_past_its_deadline(
    rendered: Path, mocker: MockerFixture
) -> None:
    # Submitted long ago, still pending: cancelled at the tick, evaluated at
    # the next one (Slurm says CANCELLED).
    old = datetime.now(UTC) - timedelta(hours=2)
    _submitted(
        rendered,
        job=TestJob(
            job_id="4242",
            script=rendered / "x.sbatch",
            timeout_s=300,
            queue_wait_s=60,
            submitted_at=old,
        ),
    )
    _activate_test_node(rendered, started_at=old)
    mocker.patch("cli.scheduler.queue_states", side_effect=[{"4242": "PENDING"}, {}])
    scancel = mocker.patch("cli.scheduler.scancel")
    _accounting(mocker, state="CANCELLED by 1234")
    assert _watch(rendered, "--only", "tests") == 1
    scancel.assert_called_once_with(["4242"], clusters=None)
    assert read_test_ledger(_run_dir(rendered)).exit_status == 1


def test_watch_clean_errors_for_tests(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    plain = _render(tmp_path, mocker, None)  # tests off, as shipped
    graph = read_graph(plain)
    assert graph is not None
    graph.dry_run = False
    write_graph(plain, graph)
    with caplog.at_level(logging.ERROR, logger=_CLI_LOGGER):
        assert _watch(plain, "--only", "tests") == 1
    assert "nothing to watch" in caplog.text


# ── report ───────────────────────────────────────────────────────────────────


def test_summarize_tests_reads_the_roots_files(
    rendered: Path, mocker: MockerFixture
) -> None:
    root = _tests_root(rendered)
    none = summarize_tests(root, run_dir=None, application="cece")
    assert none.state is SessionState.NOT_SUBMITTED
    assert [issue.kind for issue in none.issues] == [IssueKind.NOT_SUBMITTED]
    assert not none.ok

    _submitted(rendered)
    run_dir = _run_dir(rendered)
    waiting = summarize_tests(root, run_dir=run_dir, application="cece")
    assert waiting.state is SessionState.NOT_EVALUATED
    assert waiting.job_id == "4242"
    assert [issue.kind for issue in waiting.issues] == [IssueKind.NOT_EVALUATED]
    assert "ufs-chem-assay watch" in waiting.issues[0].detail

    _finish(rendered)
    _accounting(mocker)
    mocker.patch("apptests.queue_states", return_value={})
    assert main(["evaluate-tests", f"--root-dir={rendered}", "--application=cece"]) == 0
    done = summarize_tests(root, run_dir=run_dir, application="cece")
    assert done.state is SessionState.EVALUATED
    assert done.ok
    assert done.issues == []
    assert done.tests is not None
    assert (done.tests.passed, done.tests.failed, done.tests.skipped) == (2, 0, 1)
    assert done.wall_s == 60.0
    assert done.out == run_dir / "tests-4242.out"
    assert done.junit == run_dir / "tests-4242.xml"
    assert done.run_dir == run_dir
    assert done.label == "tests cece"


def test_report_names_the_failed_tests_and_tails_the_output(
    rendered: Path,
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    _submitted(rendered)
    _finish(rendered, _FAILING)
    _accounting(mocker, state="FAILED", exit_code=8)
    mocker.patch("apptests.queue_states", return_value={})
    assert main(["evaluate-tests", f"--root-dir={rendered}", "--application=cece"]) == 0
    written = tmp_path / "report.yaml"
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert (
            _report(rendered, "--only", "tests", "--tail", "3", f"--write={written}")
            == 1
        )
    messages = _messages(caplog)
    root = _run_dir(rendered)
    assert messages[0].startswith(
        f"report: 0 session(s), 1 test run(s), 3 stage(s) under {rendered}"
    )
    assert (
        "tests cece  run 01JTESTRUNTESTRUNTESTRUNTE  evaluated (exit 8)  "
        "1 passed / 1 failed / 1 skipped  60 s"
    ) in messages
    assert "  [tests-failed] 1 of 3 tests failed  job 4242 FAILED exit 8" in messages
    assert "    failed (1): CeceIo.Write" in messages
    assert "    .out tail (3):" in messages
    assert "      | toc: 2026-11-16T12:01:00Z" in messages
    assert f"    see: {root}/tests-4242.out, {root}/tests-4242.xml" in messages
    assert messages[-2] == (
        "report: 1 issue(s) in 1 of 0 session(s) and 1 test run(s) and 3 stage(s); "
        "exit 1"
    )
    dumped = yaml.safe_load(written.read_text())
    assert dumped["sessions"] == []
    (tests,) = dumped["tests"]
    assert tests["application"] == "cece"
    assert tests["issues"][0]["kind"] == "tests-failed"
    assert tests["issues"][0]["failed_tests"] == ["CeceIo.Write"]


def test_report_names_the_failed_tests_of_every_report(
    rendered: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    # Two runners, two reports: the failed names of both, and both paths.
    _submitted(rendered, junit_parts=["pytest"])
    _finish(rendered, _FAILING)
    root = _run_dir(rendered)
    (root / "tests-4242.pytest.xml").write_text(
        '<testsuites><testsuite><testcase name="test_b"><failure/></testcase>'
        '<testcase name="test_a" time="1"/></testsuite></testsuites>'
    )
    _accounting(mocker, state="FAILED", exit_code=8)
    mocker.patch("apptests.queue_states", return_value={})
    assert main(["evaluate-tests", f"--root-dir={rendered}", "--application=cece"]) == 0
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _report(rendered, "--only", "tests", "--tail", "3") == 1
    messages = _messages(caplog)
    assert "  [tests-failed] 2 of 5 tests failed  job 4242 FAILED exit 8" in messages
    assert "    failed (2): CeceIo.Write, test_b" in messages
    assert (
        f"    see: {root}/tests-4242.out, {root}/tests-4242.xml, "
        f"{root}/tests-4242.pytest.xml"
    ) in messages


# A ctest failure as C7 wrote one: the message is the bare word, the reason
# is in the captured output, and the line that says what was measured follows
# the error line.
_LOG_CHECK = (
    "CMake Error at tests/log_check.cmake:99 (message):\n"
    "  log_check: value 1639284 exceeds 1200000: below 1200000 run:\n"
    "  memory per PET max virt [0-9]+ KB\n"
)
_FAILING_WITH_REASONS = (
    "<testsuite>"
    '<testcase name="CeceCore.Init" time="1.5"/>'
    '<testcase name="log_check" time="0.4" status="fail">'
    f'<failure message="Failed"/><system-out>{_LOG_CHECK}</system-out></testcase>'
    '<testcase name="ring_np24" time="0" status="fail"><failure message="Failed"/>'
    "<system-out>"
    + "".join(f"step {i} ok\n" for i in range(20))
    + "srun: error: Unable to create step for job 4242\nthe line after\n"
    + "".join(f"more {i}\n" for i in range(20))
    + "</system-out></testcase>"
    '<testcase name="CeceMpi.Four" status="notrun"><skipped/></testcase>'
    '<testcase name="CeceMpi.Six" status="disabled"/>'
    "</testsuite>"
)


def render_tests(summary: TestsSummary, *, tail: int | None) -> list[str]:
    """One test run's lines of a report: between the header and the verdict."""
    report = RunReport(
        root_dir=None, generated_at=datetime.now(UTC), sessions=[], tests=[summary]
    )
    return render(report, tail=tail)[1:-1]


def _evaluated(
    rendered: Path, mocker: MockerFixture, junit: str, *, failed: bool = True
) -> None:
    _submitted(rendered)
    _finish(rendered, junit)
    if failed:
        _accounting(mocker, state="FAILED", exit_code=8)
    else:
        _accounting(mocker)
    mocker.patch("apptests.queue_states", return_value={})
    assert main(["evaluate-tests", f"--root-dir={rendered}", "--application=cece"]) == 0


def test_report_says_why_each_test_failed(
    rendered: Path,
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    _evaluated(rendered, mocker, _FAILING_WITH_REASONS)
    written = tmp_path / "report.yaml"
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _report(rendered, "--only", "tests", f"--write={written}") == 1
    messages = _messages(caplog)
    start = messages.index("    failed (2): log_check, ring_np24")
    # A short output whole, ctest's bare "Failed" left out; a long one cut to
    # the line that looks like a reason and the line after it, with what was
    # left behind. Then the job's output, as before.
    assert messages[start + 1 : start + 10] == [
        "      log_check:",
        "        | CMake Error at tests/log_check.cmake:99 (message):",
        "        | log_check: value 1639284 exceeds 1200000: below 1200000 run:",
        "        | memory per PET max virt [0-9]+ KB",
        "      ring_np24:",
        "        | srun: error: Unable to create step for job 4242",
        "        | the line after",
        "        | (42 lines of output in the junit report)",
        "    .out tail (15):",
    ]
    (tests,) = yaml.safe_load(written.read_text())["tests"]
    (issue,) = tests["issues"]
    assert issue["failed_tests"] == ["log_check", "ring_np24"]
    assert [reason["name"] for reason in issue["reasons"]] == ["log_check", "ring_np24"]
    assert issue["reasons"][0]["lines"][1].startswith("log_check: value 1639284")


def test_report_bounds_the_reasons_by_the_tail(
    rendered: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    _evaluated(rendered, mocker, _FAILING_WITH_REASONS)
    # --tail 1: one failed test named, its three-line output cut to its one
    # telling line.
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _report(rendered, "--only", "tests", "--tail", "1") == 1
    messages = _messages(caplog)
    start = messages.index("    failed (1): log_check")
    assert messages[start + 1 : start + 5] == [
        "      log_check:",
        "        | CMake Error at tests/log_check.cmake:99 (message):",
        "        | (3 lines of output in the junit report)",
        "    .out tail (1):",
    ]
    # --tail 0: no names, no reasons, no output; --quiet: no issue block.
    for flag in (("--tail", "0"), ("--quiet",)):
        caplog.clear()
        with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
            assert _report(rendered, "--only", "tests", *flag) == 1
        messages = _messages(caplog)
        assert not any("log_check" in m or "skipped (" in m for m in messages)


def test_report_names_a_failed_test_without_a_reason_only_once(
    rendered: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    # A junit record with no message and no output has nothing to add.
    _evaluated(rendered, mocker, _FAILING)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _report(rendered, "--only", "tests") == 1
    messages = _messages(caplog)
    start = messages.index("    failed (1): CeceIo.Write")
    assert messages[start + 1] == "    .out tail (15):"
    (issue,) = summarize_tests(
        _tests_root(rendered), run_dir=_run_dir(rendered), application="cece"
    ).issues
    assert issue.reasons == []


def test_report_names_the_skipped_tests(
    rendered: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    # On a green run too: a new skip is otherwise only a count that moved.
    _evaluated(
        rendered,
        mocker,
        _FAILING_WITH_REASONS.replace(
            ' status="fail"><failure message="Failed"/>', ">"
        ),
        failed=False,
    )
    summary = summarize_tests(
        _tests_root(rendered), run_dir=_run_dir(rendered), application="cece"
    )
    assert summary.ok
    assert summary.skipped_tests == ["CeceMpi.Four", "CeceMpi.Six"]
    # The renderer's own cap, over what the summary kept.
    assert render_tests(summary, tail=1)[1] == "  skipped (2): CeceMpi.Four, and 1 more"
    assert len(render_tests(summary, tail=0)) == 1
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _report(rendered, "--only", "tests") == 0
    messages = _messages(caplog)
    line = next(i for i, m in enumerate(messages) if m.startswith("tests cece  run"))
    assert "3 passed / 0 failed / 2 skipped" in messages[line]
    assert messages[line + 1] == "  skipped (2): CeceMpi.Four, CeceMpi.Six"
    # Capped like everything else the report lists, with what was left out.
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _report(rendered, "--only", "tests", "--tail", "1") == 0
    assert "  skipped (2): CeceMpi.Four, and 1 more" in _messages(caplog)
    # A report gone since the evaluation: the count stands, without names.
    (_run_dir(rendered) / "tests-4242.xml").unlink()
    assert (
        summarize_tests(
            _tests_root(rendered), run_dir=_run_dir(rendered), application="cece"
        ).skipped_tests
        == []
    )


# Two passing tests that print what they measured, as the prototypes' log
# checks do.
_MEASURING = (
    "<testsuite>"
    '<testcase name="log_c48" time="0.2"><system-out>'
    "-- log_check: below 2000000: largest value 839160 in 6 match(es)\n"
    "-- log_check: 28 check(s) passed\n</system-out></testcase>"
    '<testcase name="log_realistic" time="0.3"><system-out>'
    "-- log_check: below 2000000: largest value 961832 in 6 match(es)\n"
    "</system-out></testcase>"
    "</testsuite>"
)


def test_report_shows_what_the_capture_patterns_kept(
    rendered: Path,
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    _submitted(rendered, capture=["log_check: below"])
    _finish(rendered, _MEASURING)
    _accounting(mocker)
    mocker.patch("apptests.queue_states", return_value={})
    assert main(["evaluate-tests", f"--root-dir={rendered}", "--application=cece"]) == 0
    written = tmp_path / "report.yaml"
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _report(rendered, "--only", "tests", f"--write={written}") == 0
    messages = _messages(caplog)
    start = next(i for i, m in enumerate(messages) if m.startswith("tests cece  run"))
    assert messages[start + 1 : start + 4] == [
        "  captured (2):",
        "    log_c48: -- log_check: below 2000000: largest value 839160 in 6 match(es)",
        (
            "    log_realistic: -- log_check: below 2000000: largest value 961832 in 6 "
            "match(es)"
        ),
    ]
    (tests,) = yaml.safe_load(written.read_text())["tests"]
    assert tests["captured_total"] == 2
    assert tests["captured"][0] == {
        "test": "log_c48",
        "line": "-- log_check: below 2000000: largest value 839160 in 6 match(es)",
    }
    # Capped by the tail, with what was left out; gone under --tail 0 and
    # --quiet. The ledger has them all either way.
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _report(rendered, "--only", "tests", "--tail", "1") == 0
    messages = _messages(caplog)
    assert "  captured (2), the first 1:" in messages
    assert not any(m.startswith("    log_realistic:") for m in messages)
    for flag in (("--tail", "0"), ("--quiet",)):
        caplog.clear()
        with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
            assert _report(rendered, "--only", "tests", *flag) == 0
        assert not any("captured" in m for m in _messages(caplog))
    summary = summarize_tests(
        _tests_root(rendered), run_dir=_run_dir(rendered), application="cece"
    )
    assert render_tests(summary, tail=1)[1:3] == [
        "  captured (2), the first 1:",
        "    log_c48: -- log_check: below 2000000: largest value 839160 in 6 match(es)",
    ]


def test_report_says_when_the_tests_root_has_earlier_runs(
    rendered: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    # A root's benchmarks.csv keeps every evaluated run: a run on a root that
    # ran before is not the evidence a fresh root is, and the report says so
    # in one line, with the run before this one.
    mocker.patch("apptests.queue_states", return_value={})
    _evaluated(rendered, mocker, _FAILING)
    summary = summarize_tests(
        _tests_root(rendered), run_dir=_run_dir(rendered), application="cece"
    )
    assert (summary.earlier_runs, summary.previous_run) == (0, None)
    assert not any("earlier run" in line for line in render_tests(summary, tail=15))
    # A second run, in place this time (no job); then a third, green.
    for run_id, job_id in (("01JTESTRUN2", None), ("01JTESTRUN3", "4300")):
        job = (
            None
            if job_id is None
            else TestJob(
                job_id=job_id,
                script=rendered / "x.sbatch",
                timeout_s=300,
                queue_wait_s=3600,
                submitted_at=_SUBMITTED,
            )
        )
        _submitted(rendered, job_id or "0", run_id=run_id, job=job)
        _finish(rendered, _PASSING, job_id or "0")
        _accounting(mocker)
        if job is None:
            evaluate(_run_dir(rendered), _tests_root(rendered), exit_status=0)
        else:
            assert (
                main(["evaluate-tests", f"--root-dir={rendered}", "--application=cece"])
                == 0
            )
    summary = summarize_tests(
        _tests_root(rendered), run_dir=_run_dir(rendered), application="cece"
    )
    assert summary.ok  # a note, not an issue
    assert summary.earlier_runs == 2
    assert summary.previous_run is not None
    assert (summary.previous_run.run_id, summary.previous_run.job_id) == (
        "01JTESTRUN2",
        None,
    )
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _report(rendered, "--only", "tests") == 0
    assert any(
        m.startswith(
            "  earlier runs on this root: 2, the last one run 01JTESTRUN2 exit 0, "
            "2 of 3 passed, evaluated "
        )
        for m in _messages(caplog)
    )
    # The first run had a job and failed: as the last earlier one it reads so
    # (the root's file with the second run's row taken out).
    rows_file = _tests_root(rendered) / CONVENTIONS.benchmarks
    assert len(read_test_benchmarks_csv(rows_file)) == 3
    header, first, _second, third = rows_file.read_text().splitlines()
    rows_file.write_text(f"{header}\n{first}\n{third}" + "\n")
    summary = summarize_tests(
        _tests_root(rendered), run_dir=_run_dir(rendered), application="cece"
    )
    line = render_tests(summary, tail=None)[2]
    assert line.startswith(
        "  earlier runs on this root: 1, the last one job 4242 exit 8, 1 of 3 passed "
        "(failed: CeceIo.Write), evaluated "
    )
    # A dead job leaves a row without counts.
    rows_file.write_text(
        "\n".join([header, re.sub(r",3,1,1,1,[0-9.]+,[^,]*,", ",,,,,,,", first), third])
        + "\n"
    )
    summary = summarize_tests(
        _tests_root(rendered), run_dir=_run_dir(rendered), application="cece"
    )
    assert "exit 8, no junit report, evaluated" in render_tests(summary, tail=None)[2]
    # A root whose rows cannot be read says nothing.
    (_tests_root(rendered) / CONVENTIONS.benchmarks).write_text("not,the,columns\n")
    summary = summarize_tests(
        _tests_root(rendered), run_dir=_run_dir(rendered), application="cece"
    )
    assert (summary.earlier_runs, summary.previous_run, summary.wall_s) == (
        0,
        None,
        None,
    )


def test_reason_lines_keep_a_message_and_cut_a_long_output() -> None:
    noise = [f"step {i}" for i in range(40)]
    # A message that is not ctest's bare word leads, three lines at most.
    told = JunitFailure(
        name="t",
        message="AssertionError: ranks\nline 2\nline 3\nline 4",
        output=[*noise[:20], "Fatal: no such file", *noise[20:], "x: timeout"],
    )
    assert reason_lines(told, 15) == [
        "AssertionError: ranks",
        "line 2",
        "line 3",
        "Fatal: no such file",
        "step 20",
        "x: timeout",
        "(42 lines of output in the junit report)",
    ]
    # Nothing looks like a reason: the last lines, as many as the tail allows.
    silent = JunitFailure(name="t", message="Failed", output=noise)
    assert reason_lines(silent, 2) == [
        "step 38",
        "step 39",
        "(40 lines of output in the junit report)",
    ]
    # More telling lines than the tail allows: the first ones.
    loud = JunitFailure(name="t", message="", output=[f"error {i}" for i in range(9)])
    assert reason_lines(loud, 3) == [
        "error 0",
        "error 1",
        "error 2",
        "(9 lines of output in the junit report)",
    ]
    # A line of any length is one line of the report.
    wide = JunitFailure(name="t", message="", output=["e" * 500])
    assert reason_lines(wide, 3) == ["e" * 240 + " ..."]
    assert FailureReason(name="t", lines=["a"]).lines == ["a"]


def test_report_tells_a_dead_job_from_failing_tests(
    rendered: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    # Killed by its time limit: no junit report, nothing to name.
    _submitted(rendered)
    _finish(rendered, None)
    _accounting(mocker, state="TIMEOUT")
    mocker.patch("apptests.queue_states", return_value={})
    assert main(["evaluate-tests", f"--root-dir={rendered}", "--application=cece"]) == 0
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _report(rendered, "--only", "tests", "--quiet") == 1
    messages = _messages(caplog)
    assert (
        "tests cece  run 01JTESTRUNTESTRUNTESTRUNTE  evaluated (exit 1)  "
        "no junit report  60 s"
    ) in messages
    assert not any(m.startswith("  [") for m in messages)  # --quiet
    summary = summarize_tests(
        _tests_root(rendered), run_dir=_run_dir(rendered), application="cece"
    )
    (issue,) = summary.issues
    assert issue.kind is IssueKind.TESTS_JOB_FAILED
    assert issue.detail == "the test job ended TIMEOUT (exit 1) with no junit report"
    assert (issue.job_id, issue.slurm_state, issue.exit_code) == ("4242", "TIMEOUT", 1)
    assert issue.out_tail[-1] == "toc: 2026-11-16T12:01:00Z"


def test_report_survives_files_changed_since_the_evaluation(
    rendered: Path, mocker: MockerFixture
) -> None:
    # The ledger's verdict and counts stand; what decorates them is read
    # best-effort: an unreadable rows file gives no wall time or Slurm
    # state, an unreadable junit report no names.
    _submitted(rendered)
    _finish(rendered, _FAILING)
    _accounting(mocker, state="FAILED", exit_code=8)
    mocker.patch("apptests.queue_states", return_value={})
    assert main(["evaluate-tests", f"--root-dir={rendered}", "--application=cece"]) == 0
    root = _tests_root(rendered)
    (root / CONVENTIONS.benchmarks).write_text("not,the,columns\n")
    (_run_dir(rendered) / "tests-4242.xml").write_text("<testsuite><testcase")
    summary = summarize_tests(root, run_dir=_run_dir(rendered), application="cece")
    (issue,) = summary.issues
    assert issue.kind is IssueKind.TESTS_FAILED
    assert issue.detail == "1 of 3 tests failed"
    assert issue.failed_tests == []
    assert (summary.wall_s, issue.slurm_state) == (None, None)
    assert summary.exit_status == 8


def test_report_covers_sessions_and_tests_by_default(
    rendered: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _report(rendered) == 1  # nothing ran
    messages = _messages(caplog)
    assert messages[0].startswith(
        f"report: 2 session(s), 1 test run(s) under {rendered}"
    )
    assert any(m.startswith("tests cece") and "not submitted" in m for m in messages)
    assert messages[-1] == (
        "report: 3 issue(s) in 3 of 2 session(s) and 1 test run(s); exit 1"
    )
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _report(rendered, "--only", "sessions") == 1
    assert _messages(caplog)[-1] == "report: 2 issue(s) in 2 of 2 session(s); exit 1"


# ── cancel ───────────────────────────────────────────────────────────────────


def test_cancel_scancels_a_queued_test_job(
    rendered: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    _submitted(rendered)
    root = _run_dir(rendered)
    mocker.patch("apptests.queue_states", return_value={"4242": "PENDING"})
    scancel = mocker.patch("apptests.scancel")
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert main(["cancel", f"--test-run={root}", "--dry-run"]) == 0
    scancel.assert_not_called()
    assert "dry run: would cancel 1 job(s): 4242" in _messages(caplog)[-1]
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert main(["cancel", f"--test-run={root}"]) == 0
    scancel.assert_called_once_with(["4242"], clusters=None)
    assert "cancelled 1 job(s): 4242" in _messages(caplog)[-1]
    mocker.patch("apptests.queue_states", return_value={})
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert main(["cancel", f"--test-run={root}"]) == 0
    assert "no job in the queue" in _messages(caplog)[-1]


def test_cancel_of_a_root_without_a_readable_ledger_is_a_no_op(
    rendered: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = _run_dir(rendered)
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert main(["cancel", f"--test-run={root}"]) == 0  # no ledger at all
    assert "no job in the queue" in _messages(caplog)[-1]
    root.mkdir(parents=True)
    (root / CONVENTIONS.test_ledger).write_text("jobs: []\n")
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert main(["cancel", f"--test-run={root}"]) == 0
    assert "not a test ledger" in _messages(caplog)[-1]
    assert "nothing to cancel" in _messages(caplog)[-1]


def test_cancel_takes_one_kind_of_root() -> None:
    for argv in (["cancel"], ["cancel", "--output-root=a", "--test-run=b"]):
        with pytest.raises(SystemExit) as usage:
            main(argv)
        assert usage.value.code == 2


# ── record-benchmarks ────────────────────────────────────────────────────────


def test_record_benchmarks_appends_a_tests_roots_rows_per_application(
    rendered: Path,
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    committed = tmp_path / "config"
    mocker.patch(
        "cli.commands.record_benchmarks.SELECTION_CONVENTIONS",
        SELECTION_CONVENTIONS.model_copy(update={"builtin_config_dir": committed}),
    )
    root = _tests_root(rendered)
    target = committed / "cece" / "tests-benchmarks.csv"
    with caplog.at_level(logging.ERROR, logger=_CLI_LOGGER):
        assert main(["record-benchmarks", f"--tests-root={root}"]) == 1
    assert "no benchmarks.csv" in caplog.text  # nothing evaluated there yet
    _submitted(rendered)
    _finish(rendered)
    _accounting(mocker)
    mocker.patch("apptests.queue_states", return_value={})
    assert main(["evaluate-tests", f"--root-dir={rendered}", "--application=cece"]) == 0
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert main(["record-benchmarks", f"--tests-root={root}", "--dry-run"]) == 0
    assert not target.exists()
    assert (
        f"dry run: would append test run 01JTESTRUNTESTRUNTESTRUNTE to {target}"
        in (_messages(caplog)[-1])
    )
    assert main(["record-benchmarks", f"--tests-root={root}"]) == 0
    assert read_test_benchmarks_csv(target) == read_test_benchmarks_csv(
        root / CONVENTIONS.benchmarks
    )
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert main(["record-benchmarks", f"--tests-root={root}"]) == 0  # idempotent
    assert "0 appended, 1 already recorded" in _messages(caplog)[-1]
    assert len(read_test_benchmarks_csv(target)) == 1


def test_record_benchmarks_reports_unreadable_and_unappendable_rows(
    rendered: Path,
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    mocker.patch(
        "cli.commands.record_benchmarks.SELECTION_CONVENTIONS",
        SELECTION_CONVENTIONS.model_copy(
            update={"builtin_config_dir": tmp_path / "config"}
        ),
    )
    root = _tests_root(rendered)
    root.mkdir(parents=True)
    (root / CONVENTIONS.benchmarks).write_text("not,the,columns\n")
    with caplog.at_level(logging.ERROR, logger=_CLI_LOGGER):
        assert main(["record-benchmarks", f"--tests-root={root}"]) == 1
    assert "is not the test benchmark columns" in caplog.text
    (root / CONVENTIONS.benchmarks).unlink()
    _submitted(rendered)
    _finish(rendered)
    _accounting(mocker)
    mocker.patch("apptests.queue_states", return_value={})
    assert main(["evaluate-tests", f"--root-dir={rendered}", "--application=cece"]) == 0
    mocker.patch(
        "cli.commands.record_benchmarks.append_test_benchmarks",
        side_effect=ValueError("reload after the append failed; restored"),
    )
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger=_CLI_LOGGER):
        assert main(["record-benchmarks", f"--tests-root={root}"]) == 1
    assert "restored" in caplog.text


def test_record_benchmarks_takes_one_kind_of_root() -> None:
    for argv in (
        ["record-benchmarks"],
        ["record-benchmarks", "--output-root=a", "--tests-root=b"],
    ):
        with pytest.raises(SystemExit) as usage:
            main(argv)
        assert usage.value.code == 2
