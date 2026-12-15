"""An application's own tests — what its developers run (ctest for a CMake
project), as opposed to the driver sweeps the pytest sessions run — as the
harness launches and judges them.

One run is one test run directory, under the graph run that started it
(`runs/<graph run id>/tests/[<toolchain>/]<application>[/<build>]/<test run
id>/`), with its test ledger there (`tests.yaml`, jobs.py); its id exists
before any of its files. Under the slurm runtime the run is a job: `submit`
settles the lane's previous run, submits with the run's directory as the
job's output directory, and records it. Under native and docker the stage
script starts the run (`record_local`, through `begin-tests`) and then runs
the tests in place. Either way `evaluate` turns the finished run into a
verdict — Slurm's accounting where there is a job, the command's exit status
otherwise, the junit report's counts in both — and one benchmark row,
appended to the tests root's `benchmarks.csv` (`<root_dir>/[<toolchain>/]
tests/<application>/`, the history of every evaluated run) and written to
the run's own `benchmark.csv`. `ufs-chem-assay submit-tests`, `evaluate-tests`,
`watch`, `report` and `cancel` are the callers.
"""

from __future__ import annotations

import contextlib
import math
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import ConfigDict, Field

from benchmarks import (
    SlurmAccounting,
    TestBenchmarkRow,
    append_test_benchmarks,
    parse_tic_toc,
    slurm_accounting,
)
from jobs import (
    CapturedLine,
    TestCounts,
    TestJob,
    TestLedger,
    TestProvenance,
    path_of_test_ledger,
    queue_states,
    read_test_ledger,
    scancel,
    submit_job,
    submitted_by,
    write_test_ledger,
)
from logs import get_logger
from models.base import StrictModel
from models.conventions import CONVENTIONS


class AppTestsConventions(StrictModel):
    """How an application's own test run is read and recorded."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    problems: frozenset[str] = Field(
        frozenset({"failure", "error"}),
        description="The elements of a junit test case that say it failed.",
    )
    failed_names_limit: int = Field(
        50,
        description=(
            "The most failed tests a benchmark row names: a run where everything "
            "failed is not a list anyone counts from."
        ),
    )
    capture_limit: int = Field(
        200,
        description=(
            "The most lines one run's capture patterns keep in its ledger: the ledger "
            "is a record to read, the junit reports stay the full text."
        ),
    )
    test_run_id_env: str = Field(
        CONVENTIONS.env_var("TEST_RUN_ID"),
        description="The environment variable a test job carries: which test run it is",
    )
    graph_run_id_env: str = Field(
        CONVENTIONS.env_var("GRAPH_RUN_ID"),
        description=(
            "The environment variable a test job carries: which graph run started it"
        ),
    )


APPTESTS_CONVENTIONS = AppTestsConventions()


logger = get_logger("apptests")

Clock = Callable[[], datetime]


class TestsStillQueued(ValueError):
    """A tests root's job is still in the Slurm queue: nothing to evaluate
    yet, and nothing to submit beside it."""

    __test__ = False  # an exception, not a pytest class


def _clock(now: Clock | None) -> Clock:
    return (lambda: datetime.now(UTC)) if now is None else now


# ── the junit report ─────────────────────────────────────────────────────────


class JunitFailure(StrictModel):
    """One failed test of a junit report, with what its record says about
    why."""

    name: str = Field(description="The test's name as the report has it")
    message: str = Field(
        description=(
            "The <failure> or <error> element's message; empty without one "
            "(ctest writes none, or the bare word 'Failed')"
        )
    )
    output: list[str] = Field(
        description=(
            "The record's text, non-blank lines in its order: the element's "
            "own text (pytest's traceback), then the captured <system-out> "
            "and <system-err> (ctest's output of the test)"
        )
    )


class JunitCase(StrictModel):
    """One test of a junit report as two runs of it are compared."""

    key: str = Field(
        description=(
            "The test's name, behind its class and '::' when the report gives "
            "a class other than the name (pytest repeats names across modules; "
            "ctest's class is the name)"
        )
    )
    state: Literal["passed", "failed", "skipped"] = Field(description="How it ended")
    seconds: float = Field(description="Its duration; 0 without a usable one")


class JunitReport(StrictModel):
    """One junit report: its counts, its failed tests and its skipped tests'
    names, each in report order."""

    counts: TestCounts = Field(description="The report's totals")
    failed: list[JunitFailure] = Field(description="The failed tests")
    skipped: list[str] = Field(description="The skipped tests' names")
    cases: list[JunitCase] = Field(description="Every test, in report order")


class JunitDetails(StrictModel):
    """What a run's junit reports say beyond the counts, over every report of
    the run that can still be read."""

    failed: list[JunitFailure] = Field(description="The failed tests, report by report")
    skipped: list[str] = Field(description="The skipped tests' names, likewise")
    cases: list[JunitCase] = Field(description="Every test, likewise")


def _lines(text: str | None) -> list[str]:
    return [line.strip() for line in (text or "").splitlines() if line.strip()]


def parse_junit(path: Path) -> JunitReport:
    """A junit report (ctest --output-junit, pytest --junitxml) as its counts,
    its failed tests and its skipped tests' names, in report order. A test
    with a <failure> or <error> (or status "fail") failed; one with <skipped>
    (or status "notrun" / "disabled") was skipped; any other passed.
    ValueError naming the path when the file is not a junit report — a job
    killed while writing it."""
    try:
        # The report is the test command's own output in the harness's tests
        # root, never a document from elsewhere.
        root = ET.parse(path).getroot()
    except ET.ParseError as exc:
        raise ValueError(f"{path}: not a junit report ({exc})") from exc
    if root.tag not in {"testsuite", "testsuites"}:
        raise ValueError(f"{path}: not a junit report (root element <{root.tag}>)")
    passed = 0
    seconds = 0.0
    failed: list[JunitFailure] = []
    skipped: list[str] = []
    cases: list[JunitCase] = []
    for case in root.iter("testcase"):
        status = case.get("status", "")
        name = case.get("name", "(unnamed)")
        problem = case.find("failure")
        if problem is None:
            problem = case.find("error")
        state: Literal["passed", "failed", "skipped"]
        if problem is not None or status == "fail":
            state = "failed"
            failed.append(
                JunitFailure(
                    name=name,
                    message=(
                        "" if problem is None else problem.get("message", "").strip()
                    ),
                    output=[
                        *_lines(None if problem is None else problem.text),
                        *_lines(case.findtext("system-out")),
                        *_lines(case.findtext("system-err")),
                    ],
                )
            )
        elif case.find("skipped") is not None or status in {"notrun", "disabled"}:
            state = "skipped"
            skipped.append(name)
        else:
            state = "passed"
            passed += 1
        # A report without a usable duration for a test still counts it.
        elapsed = 0.0
        with contextlib.suppress(ValueError):
            elapsed = float(case.get("time", "0"))
        if not (math.isfinite(elapsed) and elapsed >= 0):
            elapsed = 0.0
        seconds += elapsed
        classname = case.get("classname", "")
        cases.append(
            JunitCase(
                key=f"{classname}::{name}" if classname not in ("", name) else name,
                state=state,
                seconds=elapsed,
            )
        )
    counts = TestCounts(
        total=passed + len(skipped) + len(failed),
        passed=passed,
        failed=len(failed),
        skipped=len(skipped),
        ctest_s=seconds,
    )
    return JunitReport(counts=counts, failed=failed, skipped=skipped, cases=cases)


def junit_reports(ledger: TestLedger) -> list[Path]:
    """Every junit report of the ledger's run: the one the stage asked the
    test command for, then one per declared part beside it,
    <stem>.<part>.xml (tests-4242.xml, tests-4242.pytest.xml)."""
    main = ledger.junit_path
    return [
        main,
        *(main.with_name(f"{main.stem}.{part}.xml") for part in ledger.junit_parts),
    ]


def junit_details(ledger: TestLedger) -> JunitDetails:
    """The run's failed tests and skipped tests' names, report after report
    in the order of junit_reports. For `report`, long after the evaluation: a
    report that is gone or no longer a junit report is passed over (the
    recorded counts stand)."""
    failed: list[JunitFailure] = []
    skipped: list[str] = []
    cases: list[JunitCase] = []
    for path in junit_reports(ledger):
        if not path.is_file():
            continue
        with contextlib.suppress(ValueError):
            report = parse_junit(path)
            failed += report.failed
            skipped += report.skipped
            cases += report.cases
    return JunitDetails(failed=failed, skipped=skipped, cases=cases)


def _failed_names(ledger: TestLedger, counts: TestCounts | None) -> str | None:
    """The run's failed tests for its benchmark row: the names in report
    order joined by ';' (one inside a name written ','), the ones beyond
    APPTESTS_CONVENTIONS.failed_names_limit as '(+N more)'. None when no test failed or no
    report says which."""
    if counts is None or not counts.failed:
        return None
    names = [failure.name.replace(";", ",") for failure in junit_details(ledger).failed]
    if not names:
        return None
    more = len(names) - APPTESTS_CONVENTIONS.failed_names_limit
    return ";".join(
        [
            *names[: APPTESTS_CONVENTIONS.failed_names_limit],
            *([f"(+{more} more)"] if more > 0 else []),
        ]
    )


def captured_lines(ledger: TestLedger) -> list[CapturedLine]:
    """The lines of any test's junit record (its failure's text, its
    captured output) that one of the ledger's capture patterns is found in,
    over every report of the run that can be read, in report order and at
    most APPTESTS_CONVENTIONS.capture_limit of them (a warning says how many matched). A passing
    test's output is in its junit record and nowhere else — ctest keeps
    about a kilobyte of it — so this is where a value a test printed about
    what it measured is kept."""
    if not ledger.capture:
        return []
    patterns = [re.compile(pattern) for pattern in ledger.capture]
    found: list[CapturedLine] = []
    for path in junit_reports(ledger):
        if not path.is_file():
            continue
        try:
            root = ET.parse(path).getroot()
        except ET.ParseError:
            continue  # judged by _counts, which logs it
        for case in root.iter("testcase"):
            name = case.get("name", "(unnamed)")
            texts = [
                *(
                    element.text
                    for element in case
                    if element.tag in APPTESTS_CONVENTIONS.problems
                ),
                case.findtext("system-out"),
                case.findtext("system-err"),
            ]
            found += [
                CapturedLine(test=name, line=line)
                for text in texts
                for line in _lines(text)
                if any(pattern.search(line) for pattern in patterns)
            ]
    if len(found) > APPTESTS_CONVENTIONS.capture_limit:
        logger.warning(
            "tests.capture matched %s lines; the first %s are kept in the ledger "
            "(the junit reports have them all): narrow the patterns",
            len(found),
            APPTESTS_CONVENTIONS.capture_limit,
        )
    return found[: APPTESTS_CONVENTIONS.capture_limit]


def _counts(ledger: TestLedger, out_text: str) -> TestCounts | None:
    """The run's counts: the junit report's, summed over every report of a
    run with parts; for a test command that writes none, its pass marker —
    one test, passed when the output holds the marker. None without either
    (a killed job) or with an unreadable report (logged). None, too, when a
    declared part is missing (logged): the reports that are there would
    otherwise speak for a runner that never finished."""
    if ledger.passed_marker is not None:
        passed = int(ledger.passed_marker in out_text)
        return TestCounts(
            total=1, passed=passed, failed=1 - passed, skipped=0, ctest_s=None
        )
    if not ledger.junit_path.is_file():
        return None
    total = passed = failed = skipped = 0
    seconds = 0.0
    for path in junit_reports(ledger):
        if not path.is_file():
            logger.warning(
                "%s is missing (a declared part of the run's junit reports); the "
                "run is judged without its counts",
                path,
            )
            return None
        try:
            counts = parse_junit(path).counts
        except ValueError as exc:
            logger.warning("%s; the run is judged without its counts", exc)
            return None
        total += counts.total
        passed += counts.passed
        failed += counts.failed
        skipped += counts.skipped
        seconds += counts.ctest_s or 0.0
    return TestCounts(
        total=total, passed=passed, failed=failed, skipped=skipped, ctest_s=seconds
    )


# ── launching ────────────────────────────────────────────────────────────────


def _settle_previous(
    previous: Path | None, tests_root: Path, *, resubmit: bool
) -> None:
    """Before a new submission, the lane's previous test run (its directory,
    None for none): a job still queued is refused (TestsStillQueued) or, with
    `resubmit`, cancelled; one that finished without being evaluated is
    evaluated first, so its row is not lost."""
    if previous is None or not path_of_test_ledger(previous).is_file():
        return
    ledger = read_test_ledger(previous)
    if ledger.job is None or ledger.evaluated_at is not None:
        return
    job_id, cluster = ledger.job.job_id, ledger.job.cluster
    if job_id not in queue_states([job_id], clusters=cluster):
        logger.info(
            "test job %s finished without being evaluated; evaluating it before "
            "the new submission",
            job_id,
        )
        evaluate(previous, tests_root)
        return
    if not resubmit:
        raise TestsStillQueued(
            f"{previous}: test job {job_id} is still in the queue; "
            f"`ufs-chem-assay cancel --test-run {previous}` cancels it, and "
            "--resubmit cancels it and submits again"
        )
    logger.info("cancelling queued test job %s (--resubmit)", job_id)
    scancel([job_id], clusters=cluster)


class TestRun(StrictModel):
    """Who a test run is and where it lives: its ids and its directory."""

    __test__ = False  # a model, not a pytest class

    test_run_id: str = Field(description="The test run's ULID (its directory's name)")
    graph_run_id: str = Field(description="The graph run it belongs to")
    run_dir: Path = Field(
        description="Its directory: runs/<graph run id>/tests/…/<test run id>/"
    )


def submit(
    test_run: TestRun,
    tests_root: Path,
    *,
    script: Path,
    application: str,
    toolchain: str | None,
    provenance: TestProvenance,
    timeout_s: int,
    queue_wait_s: int,
    previous: Path | None = None,
    passed_marker: str | None = None,
    junit_parts: list[str] | None = None,
    capture: list[str] | None = None,
    resubmit: bool = False,
    build: str | None = None,
    now: Clock | None = None,
) -> TestLedger:
    """Submit an application's test job as `test_run` and record it: the
    lane's previous run settled (_settle_previous), the run's directory
    created (it is the job's --output directory), `sbatch --parsable
    --output=<dir>/tests-%j.out --export=ALL,<the two ids> <script>`, the
    ledger written whole in the directory. A refused sbatch raises
    SlurmSubmissionError and leaves an empty directory."""
    _settle_previous(previous, tests_root, resubmit=resubmit)
    run_dir = test_run.run_dir
    run_dir.mkdir(parents=True, exist_ok=True)
    stem = CONVENTIONS.tests_stem
    job_id, cluster = submit_job(
        script,
        [
            f"--output={run_dir / f'{stem}-%j.out'}",
            (
                f"--export=ALL,{APPTESTS_CONVENTIONS.test_run_id_env}={test_run.test_run_id},"
                f"{APPTESTS_CONVENTIONS.graph_run_id_env}={test_run.graph_run_id}"
            ),
        ],
    )
    ledger = TestLedger(
        run_id=test_run.test_run_id,
        graph_run_id=test_run.graph_run_id,
        application=application,
        toolchain=toolchain,
        build=build,
        submitted_by=submitted_by(),
        provenance=provenance,
        job=TestJob(
            job_id=job_id,
            cluster=cluster,
            script=script,
            timeout_s=timeout_s,
            queue_wait_s=queue_wait_s,
            submitted_at=_clock(now)(),
        ),
        out_path=run_dir / f"{stem}-{job_id}.out",
        junit_path=run_dir / f"{stem}-{job_id}.xml",
        junit_parts=list(junit_parts or []),
        passed_marker=passed_marker,
        capture=list(capture or []),
    )
    write_test_ledger(ledger, run_dir)
    logger.info(
        "submitted test job %s for %s (sbatch --parsable %s); ledger: %s",
        job_id,
        application,
        script,
        path_of_test_ledger(run_dir),
    )
    return ledger


def record_local(
    test_run: TestRun,
    *,
    application: str,
    toolchain: str | None,
    provenance: TestProvenance,
    passed_marker: str | None = None,
    junit_parts: list[str] | None = None,
    capture: list[str] | None = None,
    build: str | None = None,
) -> TestLedger:
    """Start a test run made in place (native, docker, a self-scheduled
    weather model) before it runs: its directory created and its ledger
    written there, naming the tests.out and tests.xml the stage script then
    writes beside it; `evaluate` completes it with the command's exit
    status (`begin-tests` calls this at the start of the stage)."""
    run_dir = test_run.run_dir
    run_dir.mkdir(parents=True, exist_ok=True)
    stem = CONVENTIONS.tests_stem
    ledger = TestLedger(
        run_id=test_run.test_run_id,
        graph_run_id=test_run.graph_run_id,
        application=application,
        toolchain=toolchain,
        build=build,
        submitted_by=submitted_by(),
        provenance=provenance,
        job=None,
        out_path=run_dir / f"{stem}.out",
        junit_path=run_dir / f"{stem}.xml",
        junit_parts=list(junit_parts or []),
        passed_marker=passed_marker,
        capture=list(capture or []),
    )
    write_test_ledger(ledger, run_dir)
    return ledger


# ── judging ──────────────────────────────────────────────────────────────────


def _job_verdict(accounting: SlurmAccounting | None, counts: TestCounts | None) -> int:
    """A job's exit status. With accounting: its exit code when nonzero;
    else 1 for a job that did not complete (a time limit, a cancel) or whose
    report shows failures; else 0. Without accounting — a machine whose
    sacct does not answer — the report is the evidence: 0 only for a report
    with no failure."""
    if accounting is None:
        return 0 if counts is not None and counts.failed == 0 else 1
    if accounting.exit_code:
        return accounting.exit_code
    if not accounting.completed:
        return 1
    return 1 if counts is not None and counts.failed else 0


def evaluate(
    run_dir: Path,
    tests_root: Path,
    *,
    exit_status: int | None = None,
    left_queue: bool = False,
    accounting: SlurmAccounting | None = None,
    now: Clock | None = None,
) -> TestLedger:
    """Evaluate the test run in `run_dir`: the verdict, the junit counts,
    one benchmark row appended to the tests root's benchmarks.csv (the
    history) and written alone to the run's own benchmark.csv, the ledger
    rewritten with them. A job is judged by Slurm's accounting
    (_job_verdict) and must have left the queue (TestsStillQueued
    otherwise; `left_queue` says the caller's own poll just showed it gone,
    sparing a second squeue); a run in place by `exit_status`, the test
    command's own — or 1 when that is 0 and the counts show a failure (a
    pass marker that never appeared). An already evaluated run is returned
    as it is: one run, one row."""
    ledger = read_test_ledger(run_dir)
    if ledger.evaluated_at is not None:
        return ledger
    out_text = (
        ledger.out_path.read_text(errors="replace") if ledger.out_path.is_file() else ""
    )
    counts = _counts(ledger, out_text)
    if ledger.job is not None:
        job_id = ledger.job.job_id
        cluster = ledger.job.cluster
        if not left_queue and job_id in queue_states([job_id], clusters=cluster):
            raise TestsStillQueued(
                f"{run_dir}: test job {job_id} is still in the queue; nothing "
                "to evaluate yet"
            )
        accounting = slurm_accounting(job_id, clusters=cluster)
        if accounting is None:
            logger.warning(
                "no accounting for job %s: judging the test run by its junit report",
                job_id,
            )
        status = _job_verdict(accounting, counts)
    elif exit_status is None:
        raise ValueError(
            f"{run_dir}: a test run in place needs the test command's exit "
            "status (--exit-status)"
        )
    else:
        status = exit_status or int(counts is not None and counts.failed > 0)
    recorded_at = _clock(now)()
    provenance = ledger.provenance
    job_id_value = (
        ledger.job.job_id
        if ledger.job
        else (accounting.job_id if accounting and accounting.job_id else None)
    )
    row = TestBenchmarkRow(
        recorded_at=recorded_at,
        run_id=ledger.run_id,
        graph_run_id=ledger.graph_run_id,
        application=ledger.application,
        toolchain=ledger.toolchain,
        build=ledger.build,
        platform=provenance.platform,
        runtime=provenance.runtime,
        modulefile=provenance.modulefile,
        build_type=provenance.build_type,
        cmake_args=provenance.cmake_args,
        application_commit=provenance.application_commit,
        harness_version=provenance.harness_version,
        harness_commit=provenance.harness_commit,
        slurm_job_id=job_id_value,
        slurm_state=accounting.state if accounting else None,
        exit_code=status,
        wall_s=parse_tic_toc(out_text),
        queue_s=accounting.queue_s if accounting else None,
        elapsed_s=accounting.elapsed_s if accounting else None,
        max_rss_kb=accounting.max_rss_kb if accounting else None,
        tests_total=counts.total if counts else None,
        tests_passed=counts.passed if counts else None,
        tests_failed=counts.failed if counts else None,
        tests_skipped=counts.skipped if counts else None,
        ctest_s=counts.ctest_s if counts else None,
        failed_tests=_failed_names(ledger, counts),
        tests_root=tests_root,
    )
    append_test_benchmarks(tests_root / CONVENTIONS.benchmarks, [row])
    append_test_benchmarks(run_dir / CONVENTIONS.test_run_benchmark, [row])
    evaluated = ledger.model_copy(
        update={
            "evaluated_at": recorded_at,
            "exit_status": status,
            "tests": counts,
            "captured": captured_lines(ledger),
        }
    )
    write_test_ledger(evaluated, run_dir)
    return evaluated


# ── cancelling ───────────────────────────────────────────────────────────────


def _queued_job(ledger: TestLedger) -> str | None:
    """The ledger's job id when that job is unevaluated and still queued."""
    if ledger.job is None or ledger.evaluated_at is not None:
        return None
    job_id = ledger.job.job_id
    queued = queue_states([job_id], clusters=ledger.job.cluster)
    return job_id if job_id in queued else None


def cancel(run_dir: Path, *, dry_run: bool = False) -> list[str]:
    """scancel the test run's job when it is still in the queue; returns
    the ids that were (or, dry run, would be) cancelled — none for a
    directory without a ledger, a run in place, or a job already gone."""
    if not path_of_test_ledger(run_dir).is_file():
        return []
    ledger = read_test_ledger(run_dir)
    job_id = _queued_job(ledger)
    if job_id is None or ledger.job is None:
        return []
    if not dry_run:
        scancel([job_id], clusters=ledger.job.cluster)
    return [job_id]


def cancel_overdue(ledger: TestLedger, now: datetime) -> bool:
    """Give up on a job still queued past its deadline (submission + time
    limit + queue allowance): scancel it and return True, so the caller
    evaluates what is left (Slurm's accounting says CANCELLED)."""
    if ledger.job is None or now < ledger.job.deadline:
        return False
    job_id = _queued_job(ledger)
    if job_id is None:
        return False
    logger.error(
        "test job %s still queued past its deadline %s; cancelling",
        job_id,
        ledger.job.deadline.isoformat(),
    )
    scancel([job_id], clusters=ledger.job.cluster)
    return True
