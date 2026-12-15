"""An application's own test runs (apptests.py): the junit report read into
counts, the submission of the test job with its guard, and the evaluation
that turns a finished run into a verdict and one benchmark row. Slurm
(sbatch, squeue, sacct, scancel) is mocked; the ledgers and reports are real
files."""

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pytest_mock import MockerFixture
from ulid import ULID

import apptests
from applications.base import TestPlan
from apptests import (
    JunitFailure,
    TestRun,
    TestsStillQueued,
    evaluate,
    junit_details,
    junit_reports,
    parse_junit,
    record_local,
    submit,
)
from benchmarks import SlurmAccounting, read_test_benchmarks_csv
from jobs import (
    CapturedLine,
    JobRef,
    SlurmSubmissionError,
    TestCounts,
    TestJob,
    TestLedger,
    TestProvenance,
    path_of_test_ledger,
    read_test_ledger,
    write_test_ledger,
)
from logs import LOG_CONVENTIONS
from models.conventions import CONVENTIONS
from platforms import Platform, Runtime

_T0 = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)
_PROVENANCE = TestProvenance(
    platform=Platform.URSA,
    runtime=Runtime.SLURM,
    modulefile="ufs_ursa.oneapi",
    build_type="Debug",
    cmake_args="-DCMAKE_BUILD_TYPE=Debug -DENABLE_ESMF=ON",
    application_commit="36da92e0f02ec9aa05d4261596927527350509b8",
    harness_version="0.1.0-rc.11",
    harness_commit="abc123",
)
_JUNIT = """<?xml version="1.0" encoding="UTF-8"?>
<testsuite name="Linux-c++" BuildName="Linux-c++" tests="4" failures="1"
           disabled="0" skipped="1" hostname="u01" time="4" timestamp="2026-11-16T12:01:00">
  <testcase name="CeceCore.Init" classname="CeceCore.Init" time="1.25" status="run">
    <system-out>ok</system-out>
  </testcase>
  <testcase name="CeceAxis.Decode" classname="CeceAxis.Decode" time="0.5" status="fail">
    <failure message=""/>
    <system-out>expected 1.0, got 0.99</system-out>
  </testcase>
  <testcase name="CeceMpi.Four" classname="CeceMpi.Four" time="0" status="notrun">
    <skipped message="SKIP_RETURN_CODE=77"/>
  </testcase>
  <testcase name="CeceIo.Write" classname="CeceIo.Write" time="2" status="run"/>
</testsuite>
"""
_PASSING = _JUNIT.replace('<failure message=""/>', "").replace(
    'status="fail"', 'status="run"'
)


def _accounting(
    job_id: str = "4242", state: str = "COMPLETED", exit_code: int = 0
) -> SlurmAccounting:
    return SlurmAccounting(
        job_id=job_id,
        submit=datetime(2026, 11, 16, 12, 0, tzinfo=UTC),
        start=datetime(2026, 11, 16, 12, 0, 40, tzinfo=UTC),
        end=datetime(2026, 11, 16, 12, 6, tzinfo=UTC),
        elapsed_s=320.0,
        queue_s=40.0,
        max_rss_kb=2_000_000,
        state=state,
        exit_code=exit_code,
    )


@pytest.fixture
def slurm(mocker: MockerFixture) -> MockerFixture:
    """Slurm as apptests sees it: sbatch returns 4242, nothing is queued,
    sacct says COMPLETED 0, scancel is recorded."""
    mocker.patch("apptests.submit_job", return_value=JobRef("4242", None))
    mocker.patch("apptests.queue_states", return_value={})
    mocker.patch("apptests.slurm_accounting", return_value=_accounting())
    mocker.patch("apptests.scancel")
    return mocker


_GRAPH_RUN = "01JGRAPHRUNGRAPHRUNGRAPHRU"


def _run(run_dir: Path, test_run_id: str | None = None) -> TestRun:
    """A test run in `run_dir` (a new id unless named): the unit tests keep
    the run's files and the tests root's rows in one directory."""
    return TestRun(
        test_run_id=test_run_id or str(ULID()),
        graph_run_id=_GRAPH_RUN,
        run_dir=run_dir,
    )


def _submit(root: Path, **overrides: object) -> TestLedger:
    """A submission into `root`, which is the new run's directory, the tests
    root and the previous run's directory at once."""
    values: dict[str, object] = {
        "previous": root,
        "script": root.parent / "04-test-cece.sbatch",
        "application": "cece",
        "toolchain": None,
        "provenance": _PROVENANCE,
        "timeout_s": 300,
        "queue_wait_s": 3600,
        "now": lambda: _T0,
    }
    values.update(overrides)
    return submit(_run(root), root, **values)  # type: ignore[arg-type]


def _finish(root: Path, junit: str | None = _PASSING, job_id: str = "4242") -> None:
    """What a finished job leaves in the tests root."""
    (root / f"tests-{job_id}.out").write_text(
        "tic: 2026-11-16T12:00:40Z\n100% tests passed\ntoc: 2026-11-16T12:05:52Z\n"
    )
    if junit is not None:
        (root / f"tests-{job_id}.xml").write_text(junit)


# ── the junit report ─────────────────────────────────────────────────────────


def test_parse_junit_counts_and_names_the_failures(tmp_path: Path) -> None:
    path = tmp_path / "tests.xml"
    path.write_text(_JUNIT)
    report = parse_junit(path)
    assert report.counts == TestCounts(
        total=4, passed=2, failed=1, skipped=1, ctest_s=3.75
    )
    # A failed test keeps what says why: ctest's message is empty or the bare
    # word, the reason is in the captured output. A skipped one keeps its name.
    assert report.failed == [
        JunitFailure(
            name="CeceAxis.Decode", message="", output=["expected 1.0, got 0.99"]
        )
    ]
    assert report.skipped == ["CeceMpi.Four"]
    # Every test, for comparing two runs: ctest's class is the name, so the
    # key is the name alone.
    assert [(c.key, c.state, c.seconds) for c in report.cases] == [
        ("CeceCore.Init", "passed", 1.25),
        ("CeceAxis.Decode", "failed", 0.5),
        ("CeceMpi.Four", "skipped", 0.0),
        ("CeceIo.Write", "passed", 2.0),
    ]
    (tmp_path / "pytest.xml").write_text(_PYTEST)
    assert [c.key for c in parse_junit(tmp_path / "pytest.xml").cases] == [
        "tools.tests.test_cli::test_a",
        "tools.tests.test_cli::test_b",
        "tools.tests.test_cli::test_c",
    ]


def test_parse_junit_refuses_what_is_not_a_report(tmp_path: Path) -> None:
    path = tmp_path / "tests.xml"
    path.write_text("<testsuite><testcase name='a'")  # a job killed mid-write
    with pytest.raises(ValueError, match=r"tests\.xml: not a junit report"):
        parse_junit(path)
    path.write_text("<html/>")
    with pytest.raises(ValueError, match="not a junit report"):
        parse_junit(path)


def test_parse_junit_reads_errors_and_disabled_tests(tmp_path: Path) -> None:
    path = tmp_path / "tests.xml"
    path.write_text(
        "<testsuites><testsuite>"
        '<testcase name="a" time="1"><error message="segv"/></testcase>'
        '<testcase name="b" status="disabled"/>'
        '<testcase name="c" time="not-a-number"/>'
        "</testsuite></testsuites>"
    )
    report = parse_junit(path)
    assert report.counts == TestCounts(
        total=3, passed=1, failed=1, skipped=1, ctest_s=1.0
    )
    assert report.failed == [JunitFailure(name="a", message="segv", output=[])]
    assert report.skipped == ["b"]


def test_parse_junit_keeps_a_failures_message_text_and_output(tmp_path: Path) -> None:
    # pytest writes the assertion as the message and the traceback as the
    # element's text; ctest writes neither and the reason goes to the output.
    # Blank lines carry nothing and are dropped; the order is the record's.
    path = tmp_path / "tests.xml"
    path.write_text(
        "<testsuite>"
        '<testcase name="test_b"><failure message="AssertionError: 1 != 2">'
        "def test_b():\n\n&gt;   assert 1 == 2\n</failure>"
        "<system-out>  printed  \n\n</system-out>"
        "<system-err>warned</system-err></testcase>"
        '<testcase name="unnamed_error"><error>segv\nat 0x0</error></testcase>'
        "</testsuite>"
    )
    first, second = parse_junit(path).failed
    assert first == JunitFailure(
        name="test_b",
        message="AssertionError: 1 != 2",
        output=["def test_b():", ">   assert 1 == 2", "printed", "warned"],
    )
    assert second == JunitFailure(
        name="unnamed_error", message="", output=["segv", "at 0x0"]
    )


# ── the ledger ───────────────────────────────────────────────────────────────


def test_test_ledger_round_trips_and_names_its_file(tmp_path: Path) -> None:
    assert CONVENTIONS.test_ledger == "tests.yaml"
    assert path_of_test_ledger(tmp_path) == tmp_path / "tests.yaml"
    with pytest.raises(ValueError, match=r"no tests\.yaml: no test run recorded"):
        read_test_ledger(tmp_path)
    ledger = TestLedger(
        run_id="01JTESTRUNTESTRUNTESTRUNTE",
        graph_run_id=_GRAPH_RUN,
        application="cece",
        submitted_by="me@ufe01",
        provenance=_PROVENANCE,
        job=TestJob(
            job_id="4242",
            script=tmp_path / "x.sbatch",
            timeout_s=300,
            queue_wait_s=60,
            submitted_at=_T0,
        ),
        out_path=tmp_path / "tests-4242.out",
        junit_path=tmp_path / "tests-4242.xml",
    )
    assert ledger.job is not None
    assert ledger.job.deadline == _T0 + timedelta(seconds=360)
    write_test_ledger(ledger, tmp_path)
    assert read_test_ledger(tmp_path) == ledger
    assert not list(tmp_path.glob(".*.tmp"))  # written through a rename
    path_of_test_ledger(tmp_path).write_text("jobs: []\n")
    with pytest.raises(ValueError, match="not a test ledger"):
        read_test_ledger(tmp_path)
    for model in (TestLedger, TestJob, TestProvenance, TestCounts):
        for field in model.model_fields.values():
            assert field.description, field


# ── submission ───────────────────────────────────────────────────────────────


@pytest.mark.usefixtures("slurm")
def test_submit_creates_the_root_submits_and_records_the_job(tmp_path: Path) -> None:
    root = tmp_path / "tests" / "cece"  # Slurm needs the --output directory
    ledger = _submit(root)
    assert root.is_dir()
    apptests.submit_job.assert_called_once_with(  # type: ignore[attr-defined]
        tmp_path / "tests/04-test-cece.sbatch",
        [
            f"--output={root / 'tests-%j.out'}",
            (
                f"--export=ALL,ASSAY_TEST_RUN_ID={ledger.run_id},"
                f"ASSAY_GRAPH_RUN_ID={_GRAPH_RUN}"
            ),
        ],
    )
    assert read_test_ledger(root) == ledger
    assert ledger.job == TestJob(
        job_id="4242",
        script=tmp_path / "tests/04-test-cece.sbatch",
        timeout_s=300,
        queue_wait_s=3600,
        submitted_at=_T0,
    )
    # The job's files carry its id: a resubmission overwrites nothing.
    assert ledger.out_path == root / "tests-4242.out"
    assert ledger.junit_path == root / "tests-4242.xml"
    assert len(ledger.run_id) == 26
    assert "@" in ledger.submitted_by
    assert ledger.provenance == _PROVENANCE
    assert (ledger.evaluated_at, ledger.exit_status, ledger.tests) == (None, None, None)


@pytest.mark.usefixtures("slurm")
def test_each_test_run_keeps_its_own_directory_and_row(tmp_path: Path) -> None:
    # Two runs of one lane: two complete directories, the tests root's
    # benchmarks.csv the history of both, each run's benchmark.csv its own.
    tests_root = tmp_path / "tests" / "cece"
    lane = tmp_path / "runs" / _GRAPH_RUN / "tests" / "cece"
    first_run = _run(lane / "01JFZ0000000000000000000A1", "01JFZ0000000000000000000A1")
    values: dict[str, object] = {
        "script": tmp_path / "04-test-cece.sbatch",
        "application": "cece",
        "toolchain": None,
        "provenance": _PROVENANCE,
        "timeout_s": 300,
        "queue_wait_s": 3600,
    }
    first = submit(first_run, tests_root, **values)  # type: ignore[arg-type]
    assert first.graph_run_id == _GRAPH_RUN
    assert first.out_path == first_run.run_dir / "tests-4242.out"
    _finish(first_run.run_dir)
    # Not evaluated yet: the next submission evaluates it first.
    second_run = _run(lane / "01JFZ0000000000000000000A2", "01JFZ0000000000000000000A2")
    second = submit(
        second_run,
        tests_root,
        previous=first_run.run_dir,
        **values,  # type: ignore[arg-type]
    )
    assert read_test_ledger(first_run.run_dir).evaluated_at is not None
    _finish(second_run.run_dir)
    evaluate(second_run.run_dir, tests_root)
    history = read_test_benchmarks_csv(tests_root / CONVENTIONS.benchmarks)
    assert [row.run_id for row in history] == [first.run_id, second.run_id]
    assert {row.graph_run_id for row in history} == {_GRAPH_RUN}
    for run, ledger in ((first_run, first), (second_run, second)):
        (own,) = read_test_benchmarks_csv(run.run_dir / CONVENTIONS.test_run_benchmark)
        assert own.run_id == ledger.run_id
        assert own.tests_root == tests_root
        assert path_of_test_ledger(run.run_dir).is_file()
    assert not path_of_test_ledger(tests_root).exists()


def test_submit_refuses_while_a_job_is_queued(
    tmp_path: Path, slurm: MockerFixture
) -> None:
    first = _submit(tmp_path)
    slurm.patch("apptests.queue_states", return_value={"4242": "PENDING"})
    apptests.submit_job.reset_mock()  # type: ignore[attr-defined]
    with pytest.raises(TestsStillQueued) as refused:
        _submit(tmp_path)
    message = str(refused.value)
    assert "job 4242" in message
    assert f"ufs-chem-assay cancel --test-run {tmp_path}" in message
    assert "--resubmit" in message
    apptests.submit_job.assert_not_called()  # type: ignore[attr-defined]
    assert read_test_ledger(tmp_path) == first


def test_resubmit_cancels_the_queued_job_first(
    tmp_path: Path, slurm: MockerFixture
) -> None:
    first = _submit(tmp_path)
    slurm.patch("apptests.queue_states", return_value={"4242": "RUNNING"})
    slurm.patch("apptests.submit_job", return_value=JobRef("4300", None))
    second = _submit(tmp_path, resubmit=True)
    apptests.scancel.assert_called_once_with(["4242"], clusters=None)  # type: ignore[attr-defined]
    assert second.job is not None
    assert second.job.job_id == "4300"
    assert second.run_id != first.run_id
    assert second.out_path == tmp_path / "tests-4300.out"
    # The cancelled run was never evaluated: no row for it.
    assert not (tmp_path / CONVENTIONS.benchmarks).exists()


def test_submit_evaluates_a_finished_unevaluated_run_first(
    tmp_path: Path, slurm: MockerFixture
) -> None:
    # The job left the queue and nobody ran `watch`: its row is not lost.
    first = _submit(tmp_path)
    _finish(tmp_path)
    slurm.patch("apptests.submit_job", return_value=JobRef("4300", None))
    second = _submit(tmp_path)
    (row,) = read_test_benchmarks_csv(tmp_path / CONVENTIONS.benchmarks)
    assert row.run_id == first.run_id
    assert row.slurm_job_id == "4242"
    assert second.job is not None
    assert second.job.job_id == "4300"
    assert second.evaluated_at is None


@pytest.mark.usefixtures("slurm")
def test_submit_replaces_an_evaluated_run(tmp_path: Path) -> None:
    _submit(tmp_path)
    _finish(tmp_path)
    evaluate(tmp_path, tmp_path, now=lambda: _T0)
    second = _submit(tmp_path)
    assert second.evaluated_at is None
    assert len(read_test_benchmarks_csv(tmp_path / CONVENTIONS.benchmarks)) == 1


def test_a_refused_sbatch_leaves_no_ledger(
    tmp_path: Path, slurm: MockerFixture
) -> None:
    slurm.patch(
        "apptests.submit_job",
        side_effect=SlurmSubmissionError(1, ["sbatch"], output="", stderr="bad QOS"),
    )
    with pytest.raises(SlurmSubmissionError):
        _submit(tmp_path / "root")
    assert not path_of_test_ledger(tmp_path / "root").exists()


# ── evaluation ───────────────────────────────────────────────────────────────


@pytest.mark.usefixtures("slurm")
def test_evaluate_records_the_verdict_and_one_benchmark_row(tmp_path: Path) -> None:
    submitted = _submit(tmp_path)
    _finish(tmp_path)
    later = _T0 + timedelta(minutes=7)
    ledger = evaluate(tmp_path, tmp_path, now=lambda: later)
    assert ledger == read_test_ledger(tmp_path)
    assert ledger.evaluated_at == later
    assert ledger.exit_status == 0
    assert ledger.tests == TestCounts(
        total=4, passed=3, failed=0, skipped=1, ctest_s=3.75
    )
    (row,) = read_test_benchmarks_csv(tmp_path / CONVENTIONS.benchmarks)
    assert row.model_dump() == {
        "recorded_at": later,
        "run_id": submitted.run_id,
        "graph_run_id": _GRAPH_RUN,
        "application": "cece",
        "toolchain": None,
        "build": None,
        "platform": Platform.URSA,
        "runtime": Runtime.SLURM,
        "modulefile": "ufs_ursa.oneapi",
        "build_type": "Debug",
        "cmake_args": "-DCMAKE_BUILD_TYPE=Debug -DENABLE_ESMF=ON",
        "application_commit": "36da92e0f02ec9aa05d4261596927527350509b8",
        "harness_version": "0.1.0-rc.11",
        "harness_commit": "abc123",
        "slurm_job_id": "4242",
        "slurm_state": "COMPLETED",
        "exit_code": 0,
        "wall_s": 312.0,  # toc - tic, from the job's own output
        "queue_s": 40.0,
        "elapsed_s": 320.0,
        "max_rss_kb": 2_000_000,
        "tests_total": 4,
        "tests_passed": 3,
        "tests_failed": 0,
        "tests_skipped": 1,
        "ctest_s": 3.75,
        "failed_tests": None,  # none failed
        "tests_root": tmp_path,
    }
    # Evaluating again changes nothing: one run, one row.
    assert (
        evaluate(tmp_path, tmp_path, now=lambda: later + timedelta(hours=1)) == ledger
    )
    assert len(read_test_benchmarks_csv(tmp_path / CONVENTIONS.benchmarks)) == 1


@pytest.mark.parametrize(
    ("state", "code", "junit", "expected", "total"),
    [
        ("COMPLETED", 0, _JUNIT, 1, 4),  # a failure the exit code did not carry
        ("FAILED", 8, _JUNIT, 8, 4),  # ctest's own exit: 8 = tests failed
        ("TIMEOUT", 0, None, 1, None),  # killed by the limit: no report
        ("CANCELLED by 1234", 0, None, 1, None),
        ("COMPLETED", 0, None, 0, None),  # no report to read: the exit decides
    ],
)
def test_evaluate_judges_by_the_accounting_and_the_report(
    tmp_path: Path,
    slurm: MockerFixture,
    state: str,
    code: int,
    junit: str | None,
    expected: int,
    total: int | None,
) -> None:
    _submit(tmp_path)
    _finish(tmp_path, junit)
    slurm.patch(
        "apptests.slurm_accounting",
        return_value=_accounting(state=state, exit_code=code),
    )
    ledger = evaluate(tmp_path, tmp_path)
    assert ledger.exit_status == expected
    (row,) = read_test_benchmarks_csv(tmp_path / CONVENTIONS.benchmarks)
    assert row.exit_code == expected
    assert row.slurm_state == state
    assert row.tests_total == total


@pytest.mark.parametrize(("junit", "expected"), [(_PASSING, 0), (_JUNIT, 1), (None, 1)])
def test_evaluate_without_accounting_judges_by_the_report(
    tmp_path: Path,
    slurm: MockerFixture,
    caplog: pytest.LogCaptureFixture,
    junit: str | None,
    expected: int,
) -> None:
    # A machine whose sacct does not answer: the report is the evidence.
    _submit(tmp_path)
    _finish(tmp_path, junit)
    slurm.patch("apptests.slurm_accounting", return_value=None)
    with caplog.at_level(
        logging.WARNING, logger=f"{LOG_CONVENTIONS.logger_name}.apptests"
    ):
        ledger = evaluate(tmp_path, tmp_path)
    assert ledger.exit_status == expected
    assert "no accounting for job 4242" in caplog.text
    (row,) = read_test_benchmarks_csv(tmp_path / CONVENTIONS.benchmarks)
    assert (row.slurm_state, row.elapsed_s, row.max_rss_kb) == (None, None, None)
    assert row.slurm_job_id == "4242"


def test_evaluate_refuses_a_job_still_in_the_queue(
    tmp_path: Path, slurm: MockerFixture
) -> None:
    _submit(tmp_path)
    slurm.patch("apptests.queue_states", return_value={"4242": "RUNNING"})
    with pytest.raises(TestsStillQueued, match="job 4242 is still in the queue"):
        evaluate(tmp_path, tmp_path)
    assert read_test_ledger(tmp_path).evaluated_at is None


@pytest.mark.usefixtures("slurm")
def test_evaluate_survives_an_unreadable_report(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _submit(tmp_path)
    _finish(tmp_path, "<testsuite><testcase")
    with caplog.at_level(
        logging.WARNING, logger=f"{LOG_CONVENTIONS.logger_name}.apptests"
    ):
        ledger = evaluate(tmp_path, tmp_path)
    assert ledger.tests is None
    assert ledger.exit_status == 0  # sacct: COMPLETED 0
    assert "not a junit report" in caplog.text


def test_evaluate_needs_a_ledger(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no test run recorded"):
        evaluate(tmp_path, tmp_path)


# ── runs in place (native, docker) ───────────────────────────────────────────


def test_a_run_in_place_is_recorded_with_its_exit_status(tmp_path: Path) -> None:
    root = tmp_path / "tests" / "cece"
    root.mkdir(parents=True)
    (root / "tests.out").write_text(
        "tic: 2026-11-16T12:00:00Z\n1 test failed\ntoc: 2026-11-16T12:00:30Z\n"
    )
    (root / "tests.xml").write_text(_JUNIT)
    local = _PROVENANCE.model_copy(
        update={
            "platform": Platform.LOCAL,
            "runtime": Runtime.DOCKER,
            "modulefile": None,
        }
    )
    started = record_local(
        _run(root), application="cece", toolchain=None, provenance=local
    )
    assert started.job is None
    assert (started.out_path, started.junit_path) == (
        root / "tests.out",
        root / "tests.xml",
    )
    with pytest.raises(ValueError, match="needs the test command's exit status"):
        evaluate(root, root)
    ledger = evaluate(root, root, exit_status=8, now=lambda: _T0)
    assert ledger.exit_status == 8
    assert ledger.tests is not None
    assert ledger.tests.failed == 1
    (row,) = read_test_benchmarks_csv(root / CONVENTIONS.benchmarks)
    assert row.exit_code == 8
    assert row.wall_s == 30.0
    assert (row.tests_passed, row.tests_skipped) == (2, 1)
    assert row.runtime is Runtime.DOCKER
    assert (row.slurm_job_id, row.slurm_state, row.queue_s) == (None, None, None)
    # The next run in place starts a new record; the rows accumulate.
    again = record_local(
        _run(root), application="cece", toolchain=None, provenance=local
    )
    assert again.run_id != started.run_id
    evaluate(root, root, exit_status=0)
    assert len(read_test_benchmarks_csv(root / CONVENTIONS.benchmarks)) == 2
    # The test run's ids are the ledger's: its own (minted before anything
    # of it is written) and its graph run's.
    named = record_local(
        _run(root, "01JFZ0000000000000000000AB"),
        application="cece",
        toolchain=None,
        provenance=local,
    )
    assert (named.run_id, named.graph_run_id) == (
        "01JFZ0000000000000000000AB",
        _GRAPH_RUN,
    )


# ── cancelling ───────────────────────────────────────────────────────────────


def test_cancel_scancels_a_queued_test_job(
    tmp_path: Path, slurm: MockerFixture
) -> None:
    assert apptests.cancel(tmp_path) == []  # no ledger: nothing to cancel
    _submit(tmp_path)
    assert apptests.cancel(tmp_path) == []  # nothing queued
    slurm.patch("apptests.queue_states", return_value={"4242": "PENDING"})
    assert apptests.cancel(tmp_path, dry_run=True) == ["4242"]
    apptests.scancel.assert_not_called()  # type: ignore[attr-defined]
    assert apptests.cancel(tmp_path) == ["4242"]
    apptests.scancel.assert_called_once_with(["4242"], clusters=None)  # type: ignore[attr-defined]
    # An evaluated run has nothing left to cancel, whatever squeue says.
    slurm.patch("apptests.queue_states", return_value={})
    _finish(tmp_path)
    evaluate(tmp_path, tmp_path)
    slurm.patch("apptests.queue_states", return_value={"4242": "PENDING"})
    assert apptests.cancel(tmp_path) == []


def test_cancel_overdue_gives_up_on_a_job_past_its_deadline(
    tmp_path: Path, slurm: MockerFixture
) -> None:
    ledger = _submit(tmp_path, timeout_s=300, queue_wait_s=60)
    slurm.patch("apptests.queue_states", return_value={"4242": "PENDING"})
    assert apptests.cancel_overdue(ledger, _T0 + timedelta(seconds=359)) is False
    apptests.scancel.assert_not_called()  # type: ignore[attr-defined]
    assert apptests.cancel_overdue(ledger, _T0 + timedelta(seconds=360)) is True
    apptests.scancel.assert_called_once_with(["4242"], clusters=None)  # type: ignore[attr-defined]
    local = ledger.model_copy(update={"job": None})
    assert apptests.cancel_overdue(local, _T0 + timedelta(days=1)) is False
    # Past the deadline but already gone: nothing to cancel, evaluate instead.
    slurm.patch("apptests.queue_states", return_value={})
    assert apptests.cancel_overdue(ledger, _T0 + timedelta(days=1)) is False
    apptests.scancel.assert_called_once()  # type: ignore[attr-defined]


def test_nothing_here_shells_out_for_real() -> None:
    # The fixture's patch targets exist: a renamed import would silently
    # let a test reach Slurm.
    for name in ("submit_job", "queue_states", "slurm_accounting", "scancel"):
        assert callable(getattr(apptests, name))


# ── a test command that writes no junit report ───────────────────────────────


@pytest.mark.parametrize(
    ("output", "passed", "expected"),
    [("SMOKE TEST PASSED\n", 1, 0), ("SMOKE TEST FAILED\n", 0, 1)],
)
@pytest.mark.usefixtures("slurm")
def test_a_pass_marker_stands_in_for_the_report(
    tmp_path: Path, output: str, passed: int, expected: int
) -> None:
    # One executable, one verdict: the marker in its output is the test.
    ledger = _submit(tmp_path, passed_marker="SMOKE TEST PASSED")
    assert ledger.passed_marker == "SMOKE TEST PASSED"
    (tmp_path / "tests-4242.out").write_text(
        "tic: 2026-11-16T12:00:00Z\nKokkos version: 4.5.01\n"
        + output
        + "toc: 2026-11-16T12:00:02Z\n"
    )
    evaluated = evaluate(tmp_path, tmp_path)
    assert evaluated.tests == TestCounts(
        total=1, passed=passed, failed=1 - passed, skipped=0, ctest_s=None
    )
    assert evaluated.exit_status == expected  # sacct said COMPLETED 0 either way
    (row,) = read_test_benchmarks_csv(tmp_path / CONVENTIONS.benchmarks)
    assert (row.tests_total, row.tests_passed, row.ctest_s) == (1, passed, None)
    assert row.wall_s == 2.0


def test_a_run_in_place_without_its_marker_is_not_a_pass(tmp_path: Path) -> None:
    local = _PROVENANCE.model_copy(update={"runtime": Runtime.NATIVE})
    record_local(
        _run(tmp_path),
        application="kokkos-smoke",
        toolchain=None,
        provenance=local,
        passed_marker="SMOKE TEST PASSED",
    )
    (tmp_path / "tests.out").write_text("Kokkos version: 4.5.01\n")
    assert evaluate(tmp_path, tmp_path, exit_status=0).exit_status == 1
    record_local(
        _run(tmp_path),
        application="kokkos-smoke",
        toolchain=None,
        provenance=local,
        passed_marker="SMOKE TEST PASSED",
    )
    (tmp_path / "tests.out").write_text("SMOKE TEST PASSED\n")
    assert evaluate(tmp_path, tmp_path, exit_status=0).exit_status == 0


# ── a test job on a named cluster ────────────────────────────────────────────


def test_a_test_job_is_followed_on_its_own_cluster(
    tmp_path: Path, slurm: MockerFixture
) -> None:
    # sbatch said where the job went; every later question goes there.
    slurm.patch("apptests.submit_job", return_value=JobRef("4242", "c7"))
    ledger = _submit(tmp_path)
    assert ledger.job is not None
    assert ledger.job.cluster == "c7"
    assert read_test_ledger(tmp_path).job == ledger.job
    states = slurm.patch("apptests.queue_states", return_value={"4242": "PENDING"})
    assert apptests.cancel(tmp_path) == ["4242"]
    states.assert_called_once_with(["4242"], clusters="c7")
    apptests.scancel.assert_called_once_with(["4242"], clusters="c7")  # type: ignore[attr-defined]
    with pytest.raises(TestsStillQueued):
        _submit(tmp_path)  # the guard asks the same cluster
    assert states.call_args.kwargs == {"clusters": "c7"}
    states.return_value = {}
    _finish(tmp_path)
    accounting = slurm.patch("apptests.slurm_accounting", return_value=_accounting())
    assert evaluate(tmp_path, tmp_path).exit_status == 0
    accounting.assert_called_once_with("4242", clusters="c7")
    assert TestJob.model_fields["cluster"].description


@pytest.mark.usefixtures("slurm")
def test_a_variants_run_records_the_variant(tmp_path: Path) -> None:
    # The ledger and the benchmark row name the build variant they ran; a
    # ledger written before the field reads with it null.
    submitted = _submit(tmp_path, build="musica")
    assert submitted.build == "musica"
    assert read_test_ledger(tmp_path).build == "musica"
    _finish(tmp_path)
    evaluate(tmp_path, tmp_path, now=lambda: _T0)
    (row,) = read_test_benchmarks_csv(tmp_path / CONVENTIONS.benchmarks)
    assert row.build == "musica"
    local = tmp_path / "local"
    started = record_local(
        _run(local),
        application="cece",
        toolchain=None,
        build="compute",
        provenance=_PROVENANCE,
    )
    assert started.build == "compute"
    assert _submit(tmp_path / "plain").build is None


@pytest.mark.parametrize("time", ["NaN", "inf", "-0.5", "soon"])
def test_a_test_without_a_usable_duration_is_still_counted(
    tmp_path: Path, time: str
) -> None:
    # float() takes NaN, inf and a negative number: none is a duration, and
    # one of them must not cost the run its counts.
    report = tmp_path / "junit.xml"
    report.write_text(
        "<testsuite>"
        f'<testcase name="a" time="{time}"/>'
        '<testcase name="b" time="1.5"/>'
        '<testcase name="c" time="0.5"><failure message=""/></testcase>'
        "</testsuite>"
    )
    counts = parse_junit(report).counts
    assert (counts.total, counts.passed, counts.failed) == (3, 2, 1)
    assert counts.ctest_s == 2.0
    assert [failure.name for failure in parse_junit(report).failed] == ["c"]


# ── several reports for one run (junit parts) ────────────────────────────────

# What pytest --junitxml writes: a second runner's report beside ctest's.
_PYTEST = """<?xml version="1.0" encoding="utf-8"?>
<testsuites name="pytest tests">
  <testsuite name="pytest" errors="0" failures="1" skipped="1" tests="3" time="0.9">
    <testcase classname="tools.tests.test_cli" name="test_a" time="0.25"/>
    <testcase classname="tools.tests.test_cli" name="test_b" time="0.5">
      <failure message="assert 1 == 2">boom</failure>
    </testcase>
    <testcase classname="tools.tests.test_cli" name="test_c" time="0">
      <skipped message="no network"/>
    </testcase>
  </testsuite>
</testsuites>
"""


@pytest.mark.usefixtures("slurm")
def test_evaluate_sums_the_counts_of_every_declared_report(tmp_path: Path) -> None:
    ledger = _submit(tmp_path, junit_parts=["pytest"])
    assert ledger.junit_parts == ["pytest"]
    # A part is named after the main report: <stem>.<part>.xml beside it.
    assert junit_reports(ledger) == [
        tmp_path / "tests-4242.xml",
        tmp_path / "tests-4242.pytest.xml",
    ]
    _finish(tmp_path, _JUNIT)
    (tmp_path / "tests-4242.pytest.xml").write_text(_PYTEST)
    evaluated = evaluate(tmp_path, tmp_path, now=lambda: _T0)
    assert evaluated.tests == TestCounts(
        total=7, passed=3, failed=2, skipped=2, ctest_s=4.5
    )
    # sacct says COMPLETED 0, the reports say two tests failed.
    assert evaluated.exit_status == 1
    details = junit_details(evaluated)
    assert [f.name for f in details.failed] == ["CeceAxis.Decode", "test_b"]
    assert details.skipped == ["CeceMpi.Four", "test_c"]
    (row,) = read_test_benchmarks_csv(tmp_path / CONVENTIONS.benchmarks)
    assert (row.tests_total, row.tests_passed, row.tests_failed) == (7, 3, 2)
    # The row names them, report after report: how often a test fails can
    # then be counted from rows alone.
    assert row.failed_tests == "CeceAxis.Decode;test_b"
    assert (row.tests_skipped, row.ctest_s) == (2, 4.5)


@pytest.mark.usefixtures("slurm")
def test_a_missing_part_leaves_the_run_without_counts(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # The second runner died before it wrote its report: the first runner's
    # counts alone would read as "nothing failed".
    _submit(tmp_path, junit_parts=["pytest"])
    _finish(tmp_path, _PASSING)
    with caplog.at_level(
        logging.WARNING, logger=f"{LOG_CONVENTIONS.logger_name}.apptests"
    ):
        ledger = evaluate(tmp_path, tmp_path)
    assert ledger.tests is None
    assert ledger.exit_status == 0  # sacct: COMPLETED 0, as without a report
    assert "tests-4242.pytest.xml is missing" in caplog.text
    (row,) = read_test_benchmarks_csv(tmp_path / CONVENTIONS.benchmarks)
    assert row.tests_total is None


@pytest.mark.usefixtures("slurm")
def test_an_unreadable_part_leaves_the_run_without_counts(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _submit(tmp_path, junit_parts=["pytest"])
    _finish(tmp_path, _PASSING)
    (tmp_path / "tests-4242.pytest.xml").write_text("<testsuites><testsuite")
    with caplog.at_level(
        logging.WARNING, logger=f"{LOG_CONVENTIONS.logger_name}.apptests"
    ):
        ledger = evaluate(tmp_path, tmp_path)
    assert ledger.tests is None
    assert "tests-4242.pytest.xml: not a junit report" in caplog.text


def test_a_run_in_place_records_and_sums_its_parts(tmp_path: Path) -> None:
    (tmp_path / "tests.out").write_text(
        "tic: 2026-11-16T12:00:00Z\ntoc: 2026-11-16T12:00:30Z\n"
    )
    (tmp_path / "tests.xml").write_text(_PASSING)
    (tmp_path / "tests.pytest.xml").write_text(_PYTEST)
    started = record_local(
        _run(tmp_path),
        application="cece",
        toolchain=None,
        provenance=_PROVENANCE,
        junit_parts=["pytest"],
    )
    assert junit_reports(started) == [
        tmp_path / "tests.xml",
        tmp_path / "tests.pytest.xml",
    ]
    ledger = evaluate(tmp_path, tmp_path, exit_status=0)
    assert ledger.tests is not None
    assert (ledger.tests.total, ledger.tests.failed) == (7, 1)
    # The command said 0 and a report says a test failed: not a pass.
    assert ledger.exit_status == 1


def test_a_ledger_from_before_the_parts_has_one_report(tmp_path: Path) -> None:
    (tmp_path / "tests.xml").write_text(_PASSING)
    record_local(
        _run(tmp_path), application="cece", toolchain=None, provenance=_PROVENANCE
    )
    path = path_of_test_ledger(tmp_path)
    kept = [line for line in path.read_text().splitlines() if "junit_parts" not in line]
    assert len(kept) < len(path.read_text().splitlines())  # the key was written
    path.write_text("\n".join(kept) + "\n")
    ledger = read_test_ledger(tmp_path)
    assert ledger.junit_parts == []
    assert junit_reports(ledger) == [tmp_path / "tests.xml"]


def test_evaluate_keeps_the_lines_the_capture_patterns_match(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # ctest keeps a passing test's output in its junit record and nowhere
    # else: a measured value a test printed is kept in the ledger, from every
    # report of the run that is there and readable, whatever the test's
    # result. A pattern is a search.
    (tmp_path / "tests.xml").write_text(_JUNIT)
    (tmp_path / "tests.pytest.xml").write_text(_PYTEST)
    (tmp_path / "tests.other.xml").write_text("<not a report")
    recorded = record_local(
        _run(tmp_path),
        application="cece",
        toolchain=None,
        provenance=_PROVENANCE,
        junit_parts=["pytest", "other", "gone"],
        capture=["^ok$", "expected .* got", "boo"],
    )
    assert recorded.capture == ["^ok$", "expected .* got", "boo"]
    assert recorded.captured == []
    evaluated = evaluate(tmp_path, tmp_path, exit_status=1, now=lambda: _T0)
    assert evaluated.captured == [
        CapturedLine(test="CeceCore.Init", line="ok"),
        CapturedLine(test="CeceAxis.Decode", line="expected 1.0, got 0.99"),
        CapturedLine(test="test_b", line="boom"),
    ]
    assert read_test_ledger(tmp_path).captured == evaluated.captured
    assert "capture" not in caplog.text


def test_evaluate_bounds_what_it_captures(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    # A pattern that matches everything must not turn the ledger into the
    # junit report: the first lines are kept and the rest is said.
    mocker.patch(
        "apptests.APPTESTS_CONVENTIONS",
        apptests.APPTESTS_CONVENTIONS.model_copy(update={"capture_limit": 1}),
    )
    (tmp_path / "tests.xml").write_text(_JUNIT)
    record_local(
        _run(tmp_path),
        application="cece",
        toolchain=None,
        provenance=_PROVENANCE,
        capture=["."],
    )
    with caplog.at_level(logging.WARNING):
        evaluated = evaluate(tmp_path, tmp_path, exit_status=1, now=lambda: _T0)
    assert evaluated.captured == [CapturedLine(test="CeceCore.Init", line="ok")]
    assert "tests.capture matched 2 lines; the first 1 are kept" in caplog.text


@pytest.mark.usefixtures("slurm")
def test_a_run_without_capture_patterns_captures_nothing(tmp_path: Path) -> None:
    # Also what a ledger written before the key reads as.
    ledger = _submit(tmp_path)
    assert (ledger.capture, ledger.captured) == ([], [])
    _finish(tmp_path)
    assert evaluate(tmp_path, tmp_path, now=lambda: _T0).captured == []
    assert _submit(tmp_path / "other", capture=["x"]).capture == ["x"]


def test_the_rows_failed_names_are_one_bounded_cell(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    # Names are joined by ';' (one inside a name is written ','), and a run
    # where everything failed does not write a cell of a thousand names.
    mocker.patch(
        "apptests.APPTESTS_CONVENTIONS",
        apptests.APPTESTS_CONVENTIONS.model_copy(update={"failed_names_limit": 2}),
    )
    (tmp_path / "tests.xml").write_text(
        "<testsuite>"
        '<testcase name="a;b"><failure/></testcase>'
        '<testcase name="c"><failure/></testcase>'
        '<testcase name="d"><failure/></testcase>'
        '<testcase name="e"><failure/></testcase>'
        "</testsuite>"
    )
    record_local(
        _run(tmp_path), application="cece", toolchain=None, provenance=_PROVENANCE
    )
    evaluate(tmp_path, tmp_path, exit_status=8, now=lambda: _T0)
    (row,) = read_test_benchmarks_csv(tmp_path / CONVENTIONS.benchmarks)
    assert row.failed_tests == "a,b;c;(+2 more)"


def test_junit_details_reads_what_is_still_there(tmp_path: Path) -> None:
    # The report command reads the names long after the evaluation: a report
    # removed or rewritten since then is passed over, the others still speak.
    (tmp_path / "tests.xml").write_text(_JUNIT)
    ledger = record_local(
        _run(tmp_path),
        application="cece",
        toolchain=None,
        provenance=_PROVENANCE,
        junit_parts=["pytest", "other"],
    )
    (tmp_path / "tests.pytest.xml").write_text("<not a report")
    assert [f.name for f in junit_details(ledger).failed] == ["CeceAxis.Decode"]
    (tmp_path / "tests.other.xml").write_text(_PYTEST)
    details = junit_details(ledger)
    assert [f.name for f in details.failed] == ["CeceAxis.Decode", "test_b"]
    assert details.skipped == ["CeceMpi.Four", "test_c"]


def test_a_part_names_a_file_so_it_is_a_plain_word() -> None:
    plan = TestPlan(requires="build/x", command="ctest", junit_parts=["pytest"])
    assert plan.junit_parts == ["pytest"]
    assert TestPlan(requires="build/x", command="ctest").junit_parts == []
    for bad in ("", "py test", "../up", "a.b", "Pytest"):
        with pytest.raises(ValueError, match="junit_parts"):
            TestPlan(requires="build/x", command="ctest", junit_parts=[bad])
    with pytest.raises(ValueError, match="junit_parts"):
        TestPlan(requires="build/x", command="ctest", junit_parts=["a", "a"])
    assert TestPlan.model_fields["junit_parts"].description
