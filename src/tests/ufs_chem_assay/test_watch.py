"""`ufs-chem-assay watch`, `cancel` and `report`: the monitor loop over the
effective config's sessions — one squeue per tick, the resume scripts run
serially as sessions' jobs finish, exit = the sessions' pytest statuses,
the run report at the end — the scancel of a session's live jobs, and the
report command over the same roots. Slurm (queue_states) and the resume
scripts (run_bash) are mocked; the ledgers and the roots are real files."""

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from pytest_mock import MockerFixture

from cli.graph import NodeRole, NodeState, read_graph, write_graph
from cli.layout import RunLayout
from cli.main import main
from cli.run_report import RunReport
from cli.sessions import current_layout
from jobs import JobLedger, SubmittedJob, read_ledger, write_ledger
from logs import LOG_CONVENTIONS
from models.conventions import CONVENTIONS
from tests.ufs_chem_assay.report_roots import (
    COMBOS,
    RUN_ID,
    benchmark,
    clean_root,
    manifest,
    report_rows,
    write_log,
    write_outcomes,
    write_run,
    write_session_ledger,
)
from tests.ufs_chem_assay.run_configs import run_config_file

_CLI_LOGGER = f"{LOG_CONVENTIONS.logger_name}.cli"


def _job(combo: str, combo_id: str, job_id: str, root: Path) -> SubmittedJob:
    return SubmittedJob(
        suite="s",
        combo=combo,
        combo_id=combo_id,
        job_id=job_id,
        script=root / combo_id / f"{combo_id}.sbatch",
        out_path=root / combo_id / f"{combo_id}.out",
        timeout_s=300,
        queue_wait_s=3600,
        submitted_at=datetime(2026, 11, 4, 10, tzinfo=UTC),
    )


@pytest.fixture
def rendered(tmp_path: Path) -> Path:
    """A `run --dry-run` of the Ursa template at tmp_path/root: the
    effective config and the scripts are on disk, nothing executed."""
    config = run_config_file(tmp_path, root_dir=tmp_path / "root")
    assert (
        main(["run", f"--config-file={config}", "--application=cece", "--dry-run"]) == 0
    )
    return tmp_path / "root"


def _activate_sessions(
    root: Path, *, harness_state: NodeState = NodeState.RUNNING
) -> None:
    """Turn a dry-run graph into a live graph where upstream source/build/data
    nodes have passed and harness nodes are in `harness_state` (Phase B, pid=None)."""
    graph = read_graph(root)
    assert graph is not None
    graph.dry_run = False
    now = datetime.now(UTC)
    for node in graph.nodes.values():
        if node.role in (NodeRole.SOURCE, NodeRole.BUILD, NodeRole.DATA):
            node.state = NodeState.PASSED
            node.exit_status = 0
            node.started_at = now
            node.finished_at = now
        elif node.role is NodeRole.HARNESS:
            node.state = harness_state
            node.started_at = now
            if harness_state is NodeState.PASSED:
                node.exit_status = 0
                node.finished_at = now
    write_graph(root, graph)


def _fake_local_resume(
    root: Path,
    *,
    exit_status: int = 0,
    write_clean: bool = False,
    fail_session: str | None = None,
) -> Callable[..., None]:
    """Stand-in for `cli.scheduler._spawn_local_worker` that immediately writes
    the exit file and evaluates the session's ledger."""

    def _spawn(
        root_dir: Path, graph: object, node: object, clock: Callable[[], datetime]
    ) -> None:
        from cli.graph import GraphNode, TaskGraph

        assert isinstance(graph, TaskGraph)
        assert isinstance(node, GraphNode)
        logs_dir = RunLayout(root_dir=root_dir, run_id=graph.run_id).logs_dir
        logs_dir.mkdir(parents=True, exist_ok=True)
        exit_file = logs_dir / f".{node.id}.exit"
        rc = 0
        if node.session is not None:
            sroot = _session_root(root, node.session)
            if node.session == fail_session:
                rc = 3
            elif write_clean:
                clean_root(sroot)
            else:
                ledger = read_ledger(sroot)
                ledger.evaluated_at = datetime.now(UTC)
                ledger.exit_status = exit_status
                write_ledger(ledger, sroot)
        exit_file.write_text(f"{rc}\n")
        node.state = NodeState.RUNNING
        node.host = "localhost"
        node.pid = 12345
        node.exit_file = exit_file
        node.started_at = clock()
        write_graph(root_dir, graph)

    return _spawn


def _session_root(root: Path, session: str) -> Path:
    # <root>/runs/<graph run id>/sessions/<session>: the session's harness
    # node names it, under the graph run that rendered it.
    graph = read_graph(root)
    assert graph is not None
    path = root / "runs" / graph.run_id / "sessions" / session
    assert any(node.session_root == path for node in graph.nodes.values())
    return path


def _ledger(root: Path, session: str, job_ids: list[str]) -> Path:
    session_root = _session_root(root, session)
    session_root.mkdir(parents=True, exist_ok=True)
    ledger = JobLedger(
        run_id=f"RUN-{session}",
        application="cece",
        submitted_by="t@h",
        jobs=[
            _job(f"c{i}", f"ID{session}{i}", job_id, session_root)
            for i, job_id in enumerate(job_ids)
        ],
    )
    return write_ledger(ledger, session_root)


def _watch(root: Path, *args: str) -> int:
    return main(["watch", f"--root-dir={root}", *args])


def test_watch_once_reports_status_without_starting(
    rendered: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    _activate_sessions(rendered, harness_state=NodeState.PENDING)
    spawn = mocker.patch("cli.scheduler._spawn_local_worker")
    states = mocker.patch("cli.scheduler.queue_states", return_value={})
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _watch(rendered, "--once") == 0
    spawn.assert_not_called()
    states.assert_not_called()  # nothing running to ask about
    messages = [r.getMessage() for r in caplog.records]
    assert any(
        "watch: 4 pending, 0 running, 3 passed, 0 failed, 0 blocked" in m
        for m in messages
    )


def test_watch_evaluates_each_session_when_its_jobs_are_gone(
    rendered: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    _activate_sessions(rendered)
    _ledger(rendered, "simple-maccity", ["10", "11", "12"])
    _ledger(rendered, "gcafs-anthro", ["20"])
    states = mocker.patch(
        "cli.scheduler.queue_states", side_effect=[{"20": "RUNNING"}, {}, {}]
    )
    spawn = mocker.patch(
        "cli.scheduler._spawn_local_worker",
        side_effect=_fake_local_resume(rendered, write_clean=True),
    )
    mocker.patch("cli.commands.watch.time.sleep")
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _watch(rendered, "--interval", "7") == 0
    assert states.call_count == 2
    assert sorted(states.call_args_list[0].args[0]) == ["10", "11", "12", "20"]
    assert sorted(states.call_args_list[1].args[0]) == ["20"]
    ran = [call.args[2].script for call in spawn.call_args_list]
    assert ran == ["06-resume-cece-simple-maccity.sh", "06-resume-cece-gcafs-anthro.sh"]
    messages = [r.getMessage() for r in caplog.records]
    assert messages[-1] == "report: no issue in 2 session(s) and 3 stage(s); exit 0"
    for session in ("simple-maccity", "gcafs-anthro"):
        assert read_ledger(_session_root(rendered, session)).evaluated_at is not None


def test_watch_exit_follows_the_sessions_statuses_and_skips_evaluated_ones(
    rendered: Path, mocker: MockerFixture
) -> None:
    _activate_sessions(rendered)
    _ledger(rendered, "simple-maccity", ["10"])
    _ledger(rendered, "gcafs-anthro", ["20"])
    mocker.patch("cli.scheduler.queue_states", return_value={})
    spawn = mocker.patch(
        "cli.scheduler._spawn_local_worker",
        side_effect=_fake_local_resume(rendered, exit_status=1),
    )
    mocker.patch("cli.commands.watch.time.sleep")
    assert _watch(rendered) == 1  # a failed test somewhere
    assert spawn.call_count == 2
    # Already terminal: nothing to start, still returns 1.
    spawn.reset_mock()
    assert _watch(rendered) == 1
    spawn.assert_not_called()


def test_watch_reports_a_resume_that_died_and_moves_on(
    rendered: Path, mocker: MockerFixture
) -> None:
    _activate_sessions(rendered)
    _ledger(rendered, "simple-maccity", ["10"])
    _ledger(rendered, "gcafs-anthro", ["20"])
    mocker.patch("cli.scheduler.queue_states", return_value={})
    spawn = mocker.patch(
        "cli.scheduler._spawn_local_worker",
        side_effect=_fake_local_resume(rendered, fail_session="simple-maccity"),
    )
    mocker.patch("cli.commands.watch.time.sleep")
    assert _watch(rendered) == 1
    assert spawn.call_count == 2
    graph = read_graph(rendered)
    assert graph is not None
    assert graph.nodes["06-resume-cece-simple-maccity"].state is NodeState.FAILED
    assert graph.nodes["06-resume-cece-gcafs-anthro"].state is NodeState.PASSED
    assert read_ledger(_session_root(rendered, "simple-maccity")).evaluated_at is None


def test_watch_narrows_to_sessions_and_applications(
    rendered: Path, mocker: MockerFixture
) -> None:
    _activate_sessions(rendered)
    _ledger(rendered, "gcafs-anthro", ["20"])
    mocker.patch("cli.scheduler.queue_states", return_value={})
    spawn = mocker.patch(
        "cli.scheduler._spawn_local_worker",
        side_effect=_fake_local_resume(rendered, write_clean=True),
    )
    mocker.patch("cli.commands.watch.time.sleep")
    assert _watch(rendered, "--session", "gcafs-anthro", "--application", "cece") == 0
    ran = [call.args[2].script for call in spawn.call_args_list]
    assert ran == ["06-resume-cece-gcafs-anthro.sh"]


def test_watch_chains_local_workers_with_subsecond_polling(
    rendered: Path, mocker: MockerFixture
) -> None:
    """When a local worker is active on this host, _wait_tick sleeps in 0.5s
    increments and returns immediately once the exit file appears."""
    import socket

    graph = read_graph(rendered)
    assert graph is not None
    graph.dry_run = False
    now = datetime.now(UTC)
    exit_file = current_layout(rendered).logs_dir / ".01-source-cece.exit"
    node = graph.nodes["01-source-cece"]
    node.state = NodeState.RUNNING
    node.host = socket.gethostname()
    node.pid = 99999
    node.exit_file = exit_file
    node.started_at = now
    graph.nodes = {"01-source-cece": node}
    write_graph(rendered, graph)

    mocker.patch("cli.scheduler._pid_alive", return_value=True)
    mocker.patch("cli.scheduler.queue_states", return_value={})
    sleeps: list[float] = []

    def _sleep(sec: float) -> None:
        sleeps.append(sec)
        if len(sleeps) == 2:
            exit_file.write_text("0\n")

    mocker.patch("cli.commands.watch.time.sleep", side_effect=_sleep)

    assert _watch(rendered, "--interval", "10") == 0
    assert sleeps == [0.5, 0.5]  # broke out early instead of sleeping 10s


def test_watch_clean_errors(
    tmp_path: Path,
    rendered: Path,
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    mocker.patch("cli.scheduler.queue_states", return_value={})
    mocker.patch("cli.commands.watch.time.sleep")
    # No task graph (so no run): `run` writes it.
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _watch(tmp_path / "elsewhere") == 1
    assert "ufs-chem-assay run" in caplog.records[-1].getMessage()
    assert CONVENTIONS.task_graph in caplog.records[-1].getMessage()
    # A dry-run graph is refused with instructions to drop --dry-run.
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _watch(rendered) == 1
    assert "--dry-run" in caplog.records[-1].getMessage()
    # Missing graph.json is refused naming `ufs-chem-assay run`.
    (rendered / "graph.json").unlink()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _watch(rendered) == 1
    assert "ufs-chem-assay run" in caplog.records[-1].getMessage()
    # Re-create live graph to test selector errors.
    config = run_config_file(tmp_path, root_dir=rendered)
    assert (
        main(["run", f"--config-file={config}", "--application=cece", "--dry-run"]) == 0
    )
    _activate_sessions(rendered)
    # An unconfigured session or application.
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _watch(rendered, "--session", "nope") == 1
    assert "nope" in caplog.records[-1].getMessage()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _watch(rendered, "--application", "catchem") == 1
    assert "catchem" in caplog.records[-1].getMessage()
    # Filter matching no nodes (no test nodes in this graph).
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _watch(rendered, "--only", "tests") == 1
    assert "nothing to watch" in caplog.records[-1].getMessage()


def test_watch_refuses_a_non_positive_interval(
    rendered: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    _activate_sessions(rendered)
    states = mocker.patch("cli.scheduler.queue_states", return_value={})
    sleep = mocker.patch("cli.commands.watch.time.sleep")
    for interval in ("0", "-5"):
        with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
            assert _watch(rendered, "--interval", interval) == 1
        assert "--interval must be a positive" in caplog.records[-1].getMessage()
    states.assert_not_called()
    sleep.assert_not_called()


def test_watch_interrupt_ends_the_tick(
    rendered: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    _activate_sessions(rendered)
    _ledger(rendered, "gcafs-anthro", ["20"])
    mocker.patch("cli.scheduler.queue_states", return_value={"20": "PENDING"})
    mocker.patch("cli.commands.watch.time.sleep", side_effect=KeyboardInterrupt)
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _watch(rendered, "--session", "gcafs-anthro") == 130
    assert any(
        f"ufs-chem-assay cancel --root-dir={rendered}" in r.getMessage()
        for r in caplog.records
    )


def test_watch_ends_with_the_report_of_the_evaluated_roots(
    rendered: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    # A resume that leaves a clean root behind: the report says so.
    _activate_sessions(rendered)
    _ledger(rendered, "gcafs-anthro", ["20"])
    mocker.patch("cli.scheduler.queue_states", return_value={})
    mocker.patch(
        "cli.scheduler._spawn_local_worker",
        side_effect=_fake_local_resume(rendered, write_clean=True),
    )
    mocker.patch("cli.commands.watch.time.sleep")
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _watch(rendered, "--session", "gcafs-anthro") == 0
    messages = [r.getMessage() for r in caplog.records]
    assert messages[-1] == "report: no issue in 1 session(s) and 3 stage(s); exit 0"
    assert any(
        m.startswith(f"gcafs-anthro  run {RUN_ID}  evaluated (exit 0)  tests 12 passed")
        for m in messages
    )


# ── report ───────────────────────────────────────────────────────────────────


def _report(root: Path, *args: str) -> int:
    return main(["report", f"--root-dir={root}", *args])


def _cli_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The CLI's own lines (the fabricated roots' writers log too)."""
    return [r.getMessage() for r in caplog.records if r.name == _CLI_LOGGER]


def test_report_over_the_effective_config(
    rendered: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # Nothing submitted yet: two not-submitted sessions, exit 1.
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _report(rendered) == 1
    messages = [r.getMessage() for r in caplog.records]
    assert messages[0].startswith(f"report: 2 session(s) under {rendered}")
    assert messages[1] == "simple-maccity  not submitted"
    assert messages[2].startswith("  [not-submitted] no run.yaml at ")
    assert messages[3] == "gcafs-anthro    not submitted"
    assert messages[-1] == "report: 2 issue(s) in 2 of 2 session(s); exit 1"
    # One clean session, narrowed to: exit 0; the other still counts without it.
    clean_root(_session_root(rendered, "simple-maccity"))
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert (
            _report(rendered, "--session", "simple-maccity", "--application", "cece")
            == 0
        )
    messages = [r.getMessage() for r in caplog.records]
    assert messages[-1] == "report: no issue in 1 session(s); exit 0"
    assert _report(rendered) == 1


def test_report_reads_the_logs_and_writes_yaml(
    rendered: Path, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    root = _session_root(rendered, "simple-maccity")
    write_run(root, manifest(), COMBOS[:1])
    write_session_ledger(root, COMBOS[:1], exit_status=1)
    bilinear = COMBOS[0]
    rows = report_rows(bilinear, failed=("test_nc_file_count",))
    write_outcomes(root, rows, [benchmark(bilinear, "100")])
    logs = current_layout(rendered).logs_dir
    log = write_log(
        logs,
        "05-harness-cece-simple-maccity-20261105-073000.log",
        f"FAILED test_driver_combos.py::test_nc_file_count[{bilinear.name}] - "
        "AssertionError: 2 != 3\n",
    )
    # The session's log is the one its graph node names, never the newest
    # name beside it.
    write_log(
        logs,
        "06-resume-cece-simple-maccity-20261105-080000.log",
        "not this session's run\n",
    )
    _activate_sessions(rendered, harness_state=NodeState.PASSED)
    graph = read_graph(rendered)
    assert graph is not None
    graph.nodes["05-harness-cece-simple-maccity"].log = log
    write_graph(rendered, graph)
    out = tmp_path / "keep" / "report.yaml"
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _report(rendered, "--session", "simple-maccity", f"--write={out}") == 1
    messages = [r.getMessage() for r in caplog.records]
    assert "    test_nc_file_count: AssertionError: 2 != 3" in messages
    assert f"    see: {log}" in messages
    assert messages[-2] == (
        "report: 1 issue(s) in 1 of 1 session(s) and 3 stage(s); exit 1"
    )
    assert messages[-1] == f"wrote {out}"
    with open(out) as f:
        loaded = RunReport.model_validate(yaml.safe_load(f))
    assert loaded.root_dir == rendered
    assert loaded.sessions[0].log == log
    assert [i.kind for i in loaded.sessions[0].issues] == ["test-failed"]
    # --quiet keeps the session lines and the verdict only.
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _report(rendered, "--session", "simple-maccity", "--quiet") == 1
    messages = [r.getMessage() for r in caplog.records]
    assert len(messages) == 6  # header, 3 stages, the session, the verdict
    assert not any(m.startswith("  [") for m in messages)


def test_report_output_root(
    rendered: Path, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    root = _session_root(rendered, "simple-maccity")
    clean_root(root)
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert main(["report", f"--output-root={root}", "--tail", "0"]) == 0
    messages = _cli_messages(caplog)
    assert messages[0] == "logs: none (output root given directly)"
    assert (
        messages[1]
        == "report: 1 session(s) (generated " + messages[1].split("(generated ")[1]
    )
    # The directory name stands in for the session; the application is run.yaml's.
    assert messages[2].startswith(f"simple-maccity  run {RUN_ID}  evaluated (exit 0)")
    assert messages[-1] == "report: no issue in 1 session(s); exit 0"
    # A root that is not a run: unknown application, not submitted, exit 1.
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert main(["report", f"--output-root={tmp_path / 'nothing'}"]) == 1
    messages = _cli_messages(caplog)
    assert messages[2] == "nothing  not submitted"
    # The selection flags belong to --root-dir.
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert main(["report", f"--output-root={root}", "--session", "x"]) == 1
    assert "--root-dir" in caplog.records[-1].getMessage()
    with pytest.raises(SystemExit):
        main(["report", f"--output-root={root}", f"--root-dir={rendered}"])


def test_report_clean_errors(
    tmp_path: Path,
    rendered: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _report(tmp_path / "elsewhere") == 1
    assert CONVENTIONS.task_graph in caplog.records[-1].getMessage()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _report(rendered, "--session", "nope") == 1
    assert "nope" in caplog.records[-1].getMessage()
    # A config without submit_only is reportable (unlike watchable): its
    # nameless session renders as the application.
    local = run_config_file(tmp_path, "local.yaml", root_dir=tmp_path / "local-root")
    assert (
        main(["run", f"--config-file={local}", "--application=cece", "--dry-run"]) == 0
    )
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert _report(tmp_path / "local-root") == 1
    messages = [r.getMessage().split() for r in caplog.records]
    # Only cece: the run selected it, so the report covers no other application.
    assert ["cece", "not", "submitted"] in messages


# ── cancel ───────────────────────────────────────────────────────────────────


def test_cancel_scancels_the_live_jobs(
    rendered: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    root = _session_root(rendered, "gcafs-anthro")
    _ledger(rendered, "gcafs-anthro", ["20", "21"])
    cancel = mocker.patch("cli.commands.cancel.cancel_jobs", return_value=["21"])
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert main(["cancel", f"--output-root={root}"]) == 0
    assert cancel.call_args.kwargs == {"dry_run": False}
    assert [job.job_id for job in cancel.call_args.args[0].jobs] == ["20", "21"]
    messages = [r.getMessage() for r in caplog.records]
    assert any("cancelled 1 job(s): 21" in m for m in messages)
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert main(["cancel", f"--output-root={root}", "--dry-run"]) == 0
    assert cancel.call_args.kwargs == {"dry_run": True}
    assert "dry run: would cancel 1 job(s): 21" in caplog.records[-1].getMessage()


def test_cancel_without_a_ledger_or_live_jobs_is_a_no_op(
    rendered: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    root = _session_root(rendered, "simple-maccity")
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert main(["cancel", f"--output-root={root}"]) == 0
    assert "nothing submitted" in caplog.records[-1].getMessage()
    _ledger(rendered, "simple-maccity", ["10"])
    mocker.patch("cli.commands.cancel.cancel_jobs", return_value=[])
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert main(["cancel", f"--output-root={root}"]) == 0
    assert "no job in the queue" in caplog.records[-1].getMessage()
