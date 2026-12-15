"""benchmarks.py: the per-combination benchmark row, the job-output clocks,
Slurm accounting (sacct mocked), and the CSV files — per run, per
combination, and the append-only committed copy."""

from __future__ import annotations

import csv
import logging
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError
from pytest_mock import MockerFixture

from benchmarks import (
    BENCHMARK_CONVENTIONS,
    AppendResult,
    BenchmarkRow,
    SlurmAccounting,
    TestBenchmarkRow,
    append_benchmarks,
    append_test_benchmarks,
    collect_row,
    parse_sacct,
    parse_tic_toc,
    read_benchmarks_csv,
    read_test_benchmarks_csv,
    slurm_accounting,
    write_benchmarks_csv,
)
from models.conventions import CONVENTIONS
from models.suite_config import LaunchRecord, RunManifest
from platforms import Platform, Runtime
from selection import SELECTION_CONVENTIONS

_RECORDED = datetime(2026, 10, 23, 15, 0, tzinfo=UTC)
_RUN = RunManifest(
    run_id="01JRUNRUNRUNRUNRUNRUNRUNRU",
    application="cece",
    application_commit="36da92e0f02ec9aa05d4261596927527350509b8",
    harness_version="0.1.0-rc.8",
    harness_commit="abc123-dirty",
    platform=Platform.URSA,
    runtime=Runtime.SLURM,
    modulefile="cece_ursa.intelllvm",
    build_type="Release",
    launch=LaunchRecord(
        sbatch_args="-A epic -q debug -p u1-compute -N 1 -n 1 -c 1 --mem=0",
        srun_args="--ntasks=1 --cpu-bind=cores",
        job_env={"OMP_NUM_THREADS": "1", "I_MPI_FABRICS": "shm"},
    ),
    suites=[],
)
_SACCT = (
    "123|2026-10-23T14:00:00|2026-10-23T14:05:30|2026-10-23T14:35:30|00:30:00||TIMEOUT|0:0\n"
    "123.batch|2026-10-23T14:05:30|2026-10-23T14:05:30|2026-10-23T14:35:30|00:30:00|2048K|CANCELLED|0:15\n"
    "123.extern|2026-10-23T14:05:30|2026-10-23T14:05:30|2026-10-23T14:35:30|00:30:00|1024K|COMPLETED|0:0\n"
    "123.0|2026-10-23T14:05:31|2026-10-23T14:05:31|2026-10-23T14:35:30|00:29:59|3.5G|CANCELLED|0:15\n"
)


def _row(**overrides: object) -> BenchmarkRow:
    values: dict[str, object] = {
        "recorded_at": _RECORDED,
        "run_id": _RUN.run_id,
        "application": "cece",
        "suite": "gcafs-anthro",
        "combo": "base",
        "combo_id": "01JCOMBOCOMBOCOMBOCOMBOCOM",
        "config_sha256": "a" * 64,
        "application_commit": _RUN.application_commit,
        "build_type": "Release",
        "harness_version": _RUN.harness_version,
        "harness_commit": _RUN.harness_commit,
        "platform": Platform.URSA,
        "runtime": Runtime.SLURM,
        "modulefile": "cece_ursa.intelllvm",
        "sbatch_args": "-A epic -N 1 -n 1 -c 1 --mem=0",
        "srun_args": "--ntasks=1 --cpu-bind=cores",
        "job_env": "OMP_NUM_THREADS=1 I_MPI_FABRICS=shm",
        "timeout_s": 1800,
        "driver_result": "timeout",
        "exit_code": None,
        "duration_s": 2130.5,
        "wall_s": None,
        "queue_s": 330.0,
        "elapsed_s": 1800.0,
        "max_rss_kb": 3670016,
        "slurm_job_id": "123",
        "slurm_state": "TIMEOUT",
        "nc_files": 12,
        "output_bytes": 300_000_000,
        "baseline_ulid": None,
        "baseline_state": "unpublished",
        "comparison_result": "skipped",
    }
    values.update(overrides)
    return BenchmarkRow.model_validate(values)


# ── the row and its columns ──────────────────────────────────────────────────


def test_columns_are_the_model_fields_in_order() -> None:
    assert list(BenchmarkRow.model_fields) == BENCHMARK_CONVENTIONS.benchmark_columns
    assert BENCHMARK_CONVENTIONS.benchmark_columns[:6] == [
        "recorded_at",
        "run_id",
        "application",
        "suite",
        "combo",
        "combo_id",
    ]
    assert BENCHMARK_CONVENTIONS.benchmark_columns[-3:] == [
        "baseline_ulid",
        "baseline_state",
        "comparison_result",
    ]
    for model in (BenchmarkRow, type(BENCHMARK_CONVENTIONS)):
        for field in model.model_fields.values():
            assert field.description, field
    assert BENCHMARK_CONVENTIONS.sacct_fields[0] == "JobID"
    assert BENCHMARK_CONVENTIONS.rss_units["G"] == 1024**2


def test_row_rejects_unknown_results_and_extra_keys() -> None:
    with pytest.raises(ValidationError, match="driver_result"):
        _row(driver_result="crashed")
    with pytest.raises(ValidationError, match="extra"):
        BenchmarkRow.model_validate({**_row().model_dump(), "extra": 1})


# ── tic/toc ──────────────────────────────────────────────────────────────────


def test_parse_tic_toc_reads_the_two_lines_in_seconds() -> None:
    text = "noise\ntic: 2026-10-23T14:05:31Z\n...driver output...\ntoc: 2026-10-23T14:35:01Z\n"
    assert parse_tic_toc(text) == 1770.0


@pytest.mark.parametrize(
    "text",
    [
        "",
        "tic: 2026-10-23T14:05:31Z\nkilled",
        "toc: 2026-10-23T14:35:01Z\n",
        "tic: garbage\ntoc: 2026-10-23T14:35:01Z\n",
    ],
)
def test_parse_tic_toc_is_none_without_both_lines(text: str) -> None:
    assert parse_tic_toc(text) is None


# ── sacct ────────────────────────────────────────────────────────────────────


def test_parse_sacct_takes_the_job_row_and_the_largest_step_rss() -> None:
    accounting = parse_sacct(_SACCT, "123")
    assert accounting is not None
    assert accounting.job_id == "123"
    assert accounting.state == "TIMEOUT"
    assert accounting.exit_code == 0
    assert accounting.elapsed_s == 1800.0
    assert accounting.queue_s == 330.0  # 14:05:30 - 14:00:00
    assert accounting.max_rss_kb == int(3.5 * 1024 * 1024)  # the 3.5G step


def test_parse_sacct_handles_days_unknown_starts_and_missing_rows() -> None:
    text = "7|2026-10-23T14:00:00|Unknown|Unknown|1-02:03:04||CANCELLED by 1000|0:0\n"
    accounting = parse_sacct(text, "7")
    assert accounting is not None
    assert accounting.elapsed_s == 1 * 86400 + 2 * 3600 + 3 * 60 + 4
    assert accounting.queue_s is None
    assert accounting.max_rss_kb is None
    assert accounting.state == "CANCELLED by 1000"
    assert parse_sacct("", "7") is None
    assert parse_sacct(_SACCT, "999") is None


def test_parse_sacct_skips_malformed_lines_and_unreadable_fields() -> None:
    text = "garbage line without pipes\n9|notatime|notatime||weird|lots|RUNNING|x\n"
    accounting = parse_sacct(text, "9")
    assert accounting is not None
    assert (
        accounting.submit,
        accounting.start,
        accounting.elapsed_s,
        accounting.max_rss_kb,
    ) == (
        None,
        None,
        None,
        None,
    )
    assert accounting.exit_code is None


def test_slurm_accounting_queries_sacct_and_retries_once(mocker: MockerFixture) -> None:
    run = mocker.patch(
        "benchmarks.subprocess.run",
        side_effect=[
            subprocess.CompletedProcess(["sacct"], 0, stdout="", stderr=""),
            subprocess.CompletedProcess(["sacct"], 0, stdout=_SACCT, stderr=""),
        ],
    )
    sleep = mocker.patch("benchmarks.time.sleep")
    accounting = slurm_accounting("123")
    assert accounting is not None
    assert accounting.state == "TIMEOUT"
    assert run.call_count == 2
    argv = run.call_args.args[0]
    assert argv[:3] == ["sacct", "-j", "123"]
    assert "-M" not in argv
    assert "-P" in argv
    assert "-n" in argv
    sleep.assert_called_once()


def test_slurm_accounting_asks_the_jobs_own_cluster(
    mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    """A job on a named cluster is asked about there, and the hint for a
    job sacct does not know yet names the cluster too."""
    found = subprocess.CompletedProcess(["sacct"], 0, stdout=_SACCT, stderr="")
    empty = subprocess.CompletedProcess(["sacct"], 0, stdout="", stderr="")
    run = mocker.patch("benchmarks.subprocess.run", side_effect=[found, empty, empty])
    mocker.patch("benchmarks.time.sleep")
    assert slurm_accounting("123", clusters="c7") is not None
    assert run.call_args.args[0][:5] == ["sacct", "-M", "c7", "-j", "123"]
    with caplog.at_level("WARNING"):
        assert slurm_accounting("123", clusters="c7") is None
    assert "(sacct -M c7 -j 123 by hand)" in caplog.text


def test_slurm_accounting_is_none_when_sacct_is_missing_or_fails(
    mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    mocker.patch("benchmarks.time.sleep")
    mocker.patch("benchmarks.subprocess.run", side_effect=FileNotFoundError("sacct"))
    assert slurm_accounting("1") is None
    mocker.patch(
        "benchmarks.subprocess.run",
        return_value=subprocess.CompletedProcess(
            ["sacct"], 1, stdout="", stderr="boom"
        ),
    )
    assert slurm_accounting("1") is None
    mocker.patch(
        "benchmarks.subprocess.run",
        return_value=subprocess.CompletedProcess(["sacct"], 0, stdout="", stderr=""),
    )
    assert slurm_accounting("1") is None  # no rows, even after the retry
    assert any("sacct" in r.getMessage() for r in caplog.records)


# ── the files ────────────────────────────────────────────────────────────────


def test_write_and_read_round_trip_with_empty_cells_as_none(tmp_path: Path) -> None:
    rows = [_row(), _row(combo_id="01JOTHEROTHEROTHEROTHEROTH", wall_s=12.5)]
    path = tmp_path / CONVENTIONS.benchmarks
    frame = write_benchmarks_csv(rows, path)
    assert list(frame.columns) == BENCHMARK_CONVENTIONS.benchmark_columns
    with open(path, newline="") as f:
        header = next(csv.reader(f))
    assert header == BENCHMARK_CONVENTIONS.benchmark_columns
    assert read_benchmarks_csv(path) == rows
    text = path.read_text()
    assert ",," in text  # None cells are empty (exit_code), never "None" or "nan"
    assert "None" not in text
    assert "nan" not in text


def test_write_an_empty_file_is_the_header_only(tmp_path: Path) -> None:
    path = tmp_path / CONVENTIONS.benchmarks
    write_benchmarks_csv([], path)
    assert path.read_text().splitlines() == [
        ",".join(BENCHMARK_CONVENTIONS.benchmark_columns)
    ]
    assert read_benchmarks_csv(path) == []


def test_read_refuses_a_foreign_header(tmp_path: Path) -> None:
    path = tmp_path / CONVENTIONS.benchmarks
    path.write_text("run_id,combo_id\nx,y\n")
    with pytest.raises(ValueError, match="header"):
        read_benchmarks_csv(path)


def test_append_creates_appends_and_skips_duplicates(tmp_path: Path) -> None:
    repo = tmp_path / "cece" / "gcafs-anthro" / CONVENTIONS.benchmarks
    first = _row()
    result = append_benchmarks(repo, [first])
    assert result == AppendResult(appended=1, skipped=0)
    assert read_benchmarks_csv(repo) == [first]
    before = repo.read_text()
    # The same row again: skipped; a new run's row: appended as one line.
    second = _row(run_id="01JRUN2RUN2RUN2RUN2RUN2RUN")
    result = append_benchmarks(repo, [first, second])
    assert result == AppendResult(appended=1, skipped=1)
    after = repo.read_text()
    assert after.startswith(before)  # existing lines are never touched
    assert len(after.splitlines()) == 3
    # Idempotent: nothing new, nothing changed.
    assert append_benchmarks(repo, [first, second]) == AppendResult(
        appended=0, skipped=2
    )
    assert repo.read_text() == after


def test_append_writes_a_key_once_per_batch(tmp_path: Path) -> None:
    repo = tmp_path / CONVENTIONS.benchmarks
    first, second = _row(), _row(run_id="01JRUN2RUN2RUN2RUN2RUN2RUN")
    result = append_benchmarks(repo, [first, first])  # the file's first rows
    assert result == AppendResult(appended=1, skipped=1)
    result = append_benchmarks(repo, [second, first, second])
    assert result == AppendResult(appended=1, skipped=2)
    assert read_benchmarks_csv(repo) == [first, second]


def test_an_append_of_nothing_new_does_not_write(tmp_path: Path) -> None:
    repo = tmp_path / CONVENTIONS.benchmarks
    append_benchmarks(repo, [_row()])
    os.utime(repo, ns=(1_000, 1_000))
    assert append_benchmarks(repo, [_row()]) == AppendResult(appended=0, skipped=1)
    assert repo.stat().st_mtime_ns == 1_000


def test_rows_end_with_a_line_feed_and_existing_lines_are_left_alone(
    tmp_path: Path,
) -> None:
    # One line ending for what the harness writes, on every machine; lines
    # already in the file are appended after, never rewritten.
    repo = tmp_path / CONVENTIONS.benchmarks
    write_benchmarks_csv([_row()], repo)
    assert b"\r" not in repo.read_bytes()
    append_benchmarks(repo, [_row(run_id="01JRUN2RUN2RUN2RUN2RUN2RUN")])
    assert b"\r" not in repo.read_bytes()
    earlier = repo.read_bytes().replace(b"\n", b"\r\n")  # as an older harness wrote it
    repo.write_bytes(earlier)
    append_benchmarks(repo, [_row(run_id="01JRUN3RUN3RUN3RUN3RUN3RUN")])
    after = repo.read_bytes()
    assert after.startswith(earlier)
    assert b"\r" not in after[len(earlier) :]
    assert len(read_benchmarks_csv(repo)) == 3


def test_no_committed_benchmarks_file_has_a_carriage_return() -> None:
    committed = sorted(
        SELECTION_CONVENTIONS.builtin_config_dir.rglob("*benchmarks.csv")
    )
    assert committed
    for path in committed:
        assert b"\r" not in path.read_bytes(), path


def test_append_to_a_file_without_a_trailing_newline(tmp_path: Path) -> None:
    repo = tmp_path / CONVENTIONS.benchmarks
    write_benchmarks_csv([_row()], repo)
    repo.write_text(repo.read_text().rstrip("\n"))  # hand-edited: no final newline
    result = append_benchmarks(repo, [_row(run_id="01JRUN2RUN2RUN2RUN2RUN2RUN")])
    assert result.appended == 1
    assert len(read_benchmarks_csv(repo)) == 2


def test_a_failed_reload_takes_the_file_back_to_exactly_what_it_was(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    repo = tmp_path / CONVENTIONS.benchmarks
    write_benchmarks_csv([_row()], repo)
    repo.write_bytes(repo.read_bytes().rstrip(b"\n"))  # no final newline either
    original = repo.read_bytes()
    mocker.patch("benchmarks._read_csv", side_effect=[[_row()], ValueError("bad")])
    with pytest.raises(ValueError, match="restored"):
        append_benchmarks(repo, [_row(run_id="01JRUN2RUN2RUN2RUN2RUN2RUN")])
    assert repo.read_bytes() == original


def test_append_refuses_a_foreign_header_and_restores_on_a_bad_reload(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    repo = tmp_path / CONVENTIONS.benchmarks
    repo.write_text("run_id,combo_id\nx,y\n")
    with pytest.raises(ValueError, match="header"):
        append_benchmarks(repo, [_row()])
    assert repo.read_text() == "run_id,combo_id\nx,y\n"
    write_benchmarks_csv([_row()], repo)
    original = repo.read_text()
    mocker.patch("benchmarks._read_csv", side_effect=[[_row()], ValueError("bad")])
    with pytest.raises(ValueError, match="restored"):
        append_benchmarks(repo, [_row(run_id="01JRUN2RUN2RUN2RUN2RUN2RUN")])
    assert repo.read_text() == original


def test_append_treats_an_empty_file_as_absent(tmp_path: Path) -> None:
    # locked() creates the file when absent, so a zero-byte file is the
    # "never written" case too: header plus rows, no header check.
    repo = tmp_path / CONVENTIONS.benchmarks
    repo.touch()
    assert append_benchmarks(repo, [_row()]) == AppendResult(appended=1, skipped=0)
    assert repo.read_text().startswith(
        ",".join(BENCHMARK_CONVENTIONS.benchmark_columns) + "\n"
    )
    assert read_benchmarks_csv(repo) == [_row()]


def test_append_from_two_threads_keeps_both_sets_and_one_header(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    # Two sessions ending at once append under the exclusive lock: every
    # row of both lands, the header is written once, nothing interleaves.
    import threading
    import time

    repo = tmp_path / "cece" / "maccity" / CONVENTIONS.benchmarks
    original_write = write_benchmarks_csv

    def slow_write(rows: object, path: Path) -> object:
        time.sleep(0.05)  # widen the window inside the critical section
        return original_write(rows, path)  # type: ignore[arg-type]

    mocker.patch("benchmarks.write_benchmarks_csv", side_effect=slow_write)
    first = [_row(combo_id=f"01JCOMBOA{i:017d}") for i in range(3)]
    second = [
        _row(run_id="01JRUN2RUN2RUN2RUN2RUN2RUN", combo_id=f"01JCOMBOB{i:017d}")
        for i in range(3)
    ]
    errors: list[Exception] = []

    def append(rows: list[BenchmarkRow]) -> None:
        try:
            append_benchmarks(repo, rows)
        except Exception as exc:  # noqa: BLE001 - surfaced by the assert below
            errors.append(exc)

    threads = [
        threading.Thread(target=append, args=(first,)),
        threading.Thread(target=append, args=(second,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not errors
    lines = repo.read_text().splitlines()
    assert lines[0] == ",".join(BENCHMARK_CONVENTIONS.benchmark_columns)
    assert lines.count(",".join(BENCHMARK_CONVENTIONS.benchmark_columns)) == 1
    assert sorted(
        (row.run_id, row.combo_id) for row in read_benchmarks_csv(repo)
    ) == sorted((row.run_id, row.combo_id) for row in first + second)


# ── collect_row ──────────────────────────────────────────────────────────────


def _combo_dir(tmp_path: Path, *, toc: bool = True) -> Path:
    combo_dir = tmp_path / "01JCOMBOCOMBOCOMBOCOMBOCOM"
    combo_dir.mkdir()
    for hour in (12, 13):
        (combo_dir / f"cece_20211220_{hour}00.nc").write_bytes(b"x" * 10)
    (combo_dir / "sub").mkdir()
    (combo_dir / "sub" / "not-counted.nc").write_bytes(b"y")
    out = "tic: 2026-10-23T14:05:31Z\nrunning\n" + (
        "toc: 2026-10-23T14:35:01Z\n" if toc else ""
    )
    (combo_dir / "01JCOMBOCOMBOCOMBOCOMBOCOM.out").write_text(out)
    return combo_dir


def test_collect_row_joins_run_outcome_files_accounting_and_baseline(
    tmp_path: Path,
) -> None:
    combo_dir = _combo_dir(tmp_path)
    row = collect_row(
        recorded_at=_RECORDED,
        run=_RUN,
        suite="gcafs-anthro",
        combo="base",
        combo_id="01JCOMBOCOMBOCOMBOCOMBOCOM",
        config_sha256="a" * 64,
        timeout_s=1800,
        duration_s=2130.5,
        error=None,
        combo_dir=combo_dir,
        accounting=parse_sacct(_SACCT.replace("TIMEOUT", "COMPLETED"), "123"),
        test_results={
            "test_driver_execution": "passed",
            "test_baseline_comparison": "passed",
        },
        baseline=("01JBASEBASEBASEBASEBASEBAS", "synced"),
    )
    assert row.driver_result == "passed"
    assert row.exit_code == 0
    assert row.wall_s == 1770.0
    assert (row.queue_s, row.elapsed_s, row.max_rss_kb) == (
        330.0,
        1800.0,
        int(3.5 * 1024 * 1024),
    )
    assert (row.slurm_job_id, row.slurm_state) == ("123", "COMPLETED")
    assert (row.nc_files, row.output_bytes) == (2, 20)
    assert (row.baseline_ulid, row.baseline_state, row.comparison_result) == (
        "01JBASEBASEBASEBASEBASEBAS",
        "synced",
        "passed",
    )
    assert row.job_env == "OMP_NUM_THREADS=1 I_MPI_FABRICS=shm"
    assert row.sbatch_args == _RUN.launch.sbatch_args if _RUN.launch else False


def test_collect_row_timeout_and_failure_verdicts(tmp_path: Path) -> None:
    combo_dir = _combo_dir(tmp_path, toc=False)
    common = {
        "recorded_at": _RECORDED,
        "run": _RUN,
        "suite": "gcafs-anthro",
        "combo": "base",
        "combo_id": "01JCOMBOCOMBOCOMBOCOMBOCOM",
        "config_sha256": "a" * 64,
        "timeout_s": 1800,
        "duration_s": 10.0,
        "combo_dir": combo_dir,
        "test_results": {"test_driver_execution": "failed"},
        "baseline": None,
    }
    # Slurm killed it: the state says TIMEOUT even though the harness saw a nonzero exit.
    row = collect_row(
        error=subprocess.CalledProcessError(1, ["sbatch"]),
        accounting=parse_sacct(_SACCT, "123"),
        **common,  # type: ignore[arg-type]
    )
    assert row.driver_result == "timeout"
    assert row.wall_s is None  # no toc
    assert row.exit_code == 0  # sacct's ExitCode for the job
    assert (row.baseline_ulid, row.baseline_state, row.comparison_result) == (
        None,
        None,
        None,
    )
    # The harness's own outer timeout, no accounting (docker/native).
    row = collect_row(
        error=subprocess.TimeoutExpired(["docker"], 10),
        accounting=None,
        **common,  # type: ignore[arg-type]
    )
    assert row.driver_result == "timeout"
    assert (row.queue_s, row.elapsed_s, row.max_rss_kb, row.slurm_job_id) == (
        None,
        None,
        None,
        None,
    )
    # A plain failure with an exit code.
    row = collect_row(
        error=subprocess.CalledProcessError(3, ["docker"]),
        accounting=None,
        **common,  # type: ignore[arg-type]
    )
    assert (row.driver_result, row.exit_code) == ("failed", 3)


def test_collect_row_without_a_launch_record(tmp_path: Path) -> None:
    combo_dir = _combo_dir(tmp_path)
    run = _RUN.model_copy(
        update={"launch": None, "runtime": Runtime.DOCKER, "platform": Platform.LOCAL}
    )
    row = collect_row(
        recorded_at=_RECORDED,
        run=run,
        suite="simple-maccity",
        combo="MACCITY.map-consd",
        combo_id="01JCOMBOCOMBOCOMBOCOMBOCOM",
        config_sha256="b" * 64,
        timeout_s=10,
        duration_s=3.2,
        error=None,
        combo_dir=combo_dir,
        accounting=None,
        test_results={
            "test_driver_execution": "passed",
            "test_baseline_comparison": "skipped",
        },
        baseline=(None, "unpublished"),
    )
    assert (row.sbatch_args, row.srun_args, row.job_env) == (None, None, None)
    assert row.runtime is Runtime.DOCKER
    assert (row.baseline_ulid, row.baseline_state, row.comparison_result) == (
        None,
        "unpublished",
        "skipped",
    )


def test_accounting_model_is_frozen() -> None:
    accounting = SlurmAccounting(
        job_id="1",
        submit=None,
        start=None,
        end=None,
        elapsed_s=None,
        max_rss_kb=None,
        state=None,
        exit_code=None,
        queue_s=None,
    )
    with pytest.raises(ValidationError):
        accounting.state = "x"  # type: ignore[misc]


# ── build_type: which build a row measured ───────────────────────────────────


def test_build_type_sits_after_the_application_commit() -> None:
    commit = BENCHMARK_CONVENTIONS.benchmark_columns.index("application_commit")
    assert BENCHMARK_CONVENTIONS.benchmark_columns[commit + 1] == "build_type"
    assert BenchmarkRow.model_fields["build_type"].description


def test_collect_row_records_the_runs_build_type(tmp_path: Path) -> None:
    for build_type in ("Debug", None):
        run = _RUN.model_copy(update={"build_type": build_type})
        row = collect_row(
            recorded_at=_RECORDED,
            run=run,
            suite="s",
            combo="base",
            combo_id="01JCOMBOCOMBOCOMBOCOMBOCOM",
            config_sha256="a" * 64,
            timeout_s=60,
            duration_s=1.0,
            error=None,
            combo_dir=tmp_path,
            accounting=None,
            test_results={"test_driver_execution": "passed"},
            baseline=None,
        )
        assert row.build_type == build_type


def test_a_file_older_than_build_type_still_reads(tmp_path: Path) -> None:
    # Output roots and published baselines written before the column: read
    # with build_type null. Any other header mismatch is still an error.
    current = tmp_path / "current.csv"
    write_benchmarks_csv([_row()], current)
    header, line = current.read_text().splitlines()
    position = BENCHMARK_CONVENTIONS.benchmark_columns.index("build_type")
    legacy = tmp_path / "legacy.csv"
    legacy.write_text(
        "\n".join(
            ",".join(cell for i, cell in enumerate(text.split(",")) if i != position)
            for text in (header, line)
        )
        + "\n"
    )
    assert "build_type" not in legacy.read_text()
    (row,) = read_benchmarks_csv(legacy)
    assert row.build_type is None
    assert row.model_dump(exclude={"build_type"}) == _row().model_dump(
        exclude={"build_type"}
    )
    # Appending to a legacy file is refused: the committed files are migrated.
    with pytest.raises(ValueError, match="is not the benchmark columns"):
        append_benchmarks(legacy, [_row(combo_id="01JOTHER00000000000000000X")])


def test_the_committed_files_carry_the_current_header() -> None:

    committed = sorted(
        SELECTION_CONVENTIONS.builtin_config_dir.rglob(CONVENTIONS.benchmarks)
    )
    assert committed  # maccity and gcafs-anthro at least
    for path in committed:
        assert (
            path.read_text().splitlines()[0].split(",")
            == BENCHMARK_CONVENTIONS.benchmark_columns
        ), path
        assert read_benchmarks_csv(path)


# ── the application's own tests: one row per test run ────────────────────────


def _test_row(**overrides: object) -> TestBenchmarkRow:
    values: dict[str, object] = {
        "recorded_at": _RECORDED,
        "run_id": "01JTESTRUNTESTRUNTESTRUNTE",
        "graph_run_id": None,
        "application": "cece",
        "toolchain": None,
        "build": None,
        "platform": Platform.URSA,
        "runtime": Runtime.SLURM,
        "modulefile": "ufs_ursa.oneapi",
        "build_type": "Debug",
        "cmake_args": "-DCMAKE_BUILD_TYPE=Debug -DENABLE_ESMF=ON",
        "application_commit": _RUN.application_commit,
        "harness_version": "0.1.0-rc.11",
        "harness_commit": "abc123",
        "slurm_job_id": "777",
        "slurm_state": "COMPLETED",
        "exit_code": 0,
        "wall_s": 312.0,
        "queue_s": 40.0,
        "elapsed_s": 320.0,
        "max_rss_kb": 2_000_000,
        "tests_total": 577,
        "tests_passed": 577,
        "tests_failed": 0,
        "tests_skipped": 0,
        "ctest_s": 301.5,
        "failed_tests": None,
        "tests_root": Path("/root/tests/cece"),
    }
    values.update(overrides)
    return TestBenchmarkRow.model_validate(values)


def test_test_benchmark_columns_are_described_and_ordered() -> None:
    assert (
        list(TestBenchmarkRow.model_fields)
        == BENCHMARK_CONVENTIONS.test_benchmark_columns
    )
    assert BENCHMARK_CONVENTIONS.test_benchmark_columns[:6] == [
        "recorded_at",
        "run_id",
        "graph_run_id",  # the test run's graph run (2026-12-14); empty before
        "application",
        "toolchain",
        "build",  # the build variant (2026-11-20); empty for the unnamed build
    ]
    assert BENCHMARK_CONVENTIONS.test_benchmark_columns[-1] == "tests_root"
    for field in TestBenchmarkRow.model_fields.values():
        assert field.description, field
    assert not {"suite", "combo", "combo_id", "nc_files"} & set(
        BENCHMARK_CONVENTIONS.test_benchmark_columns
    )


def test_test_benchmarks_append_one_row_per_run(tmp_path: Path) -> None:
    path = tmp_path / "tests" / "cece" / "benchmarks.csv"
    first = append_test_benchmarks(path, [_test_row()])  # creates it, parents too
    assert (first.appended, first.skipped) == (1, 0)
    again = append_test_benchmarks(path, [_test_row()])  # same run: left alone
    assert (again.appended, again.skipped) == (0, 1)
    second = _test_row(
        run_id="01JTESTRUNTESTRUNTESTRUN02",
        tests_failed=2,
        tests_passed=575,
        exit_code=8,
    )
    assert append_test_benchmarks(path, [second]).appended == 1
    rows = read_test_benchmarks_csv(path)
    assert rows == [_test_row(), second]
    assert rows[0].toolchain is None  # an empty cell
    assert (
        path.read_text().splitlines()[0].split(",")
        == BENCHMARK_CONVENTIONS.test_benchmark_columns
    )


def test_test_benchmarks_refuse_another_schema(tmp_path: Path) -> None:
    # The driver rows' file is not a test rows' file, and the reverse.
    path = tmp_path / "benchmarks.csv"
    write_benchmarks_csv([_row()], path)
    with pytest.raises(ValueError, match="is not the test benchmark columns"):
        read_test_benchmarks_csv(path)
    with pytest.raises(ValueError, match="is not the test benchmark columns"):
        append_test_benchmarks(path, [_test_row()])


def test_a_tests_root_file_older_than_build_reads_and_is_migrated_on_append(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # A tests root evaluated before the build column existed (every C7 run of
    # 2026-11-18/20): it reads with build null, and the next evaluation's
    # append rewrites it with the current header, its rows kept, rather than
    # refusing the run's row.
    current = tmp_path / "current.csv"
    append_test_benchmarks(current, [_test_row()])
    header, line = current.read_text().splitlines()
    # As such a file was written: without build, and without what came later.
    later = {
        BENCHMARK_CONVENTIONS.test_benchmark_columns.index(name)
        for name in ("build", "failed_tests", "graph_run_id")
    }
    legacy = tmp_path / "tests" / "cece" / "benchmarks.csv"
    legacy.parent.mkdir(parents=True)
    legacy.write_text(
        "\n".join(
            ",".join(cell for i, cell in enumerate(text.split(",")) if i not in later)
            for text in (header, line)
        )
        + "\n"
    )
    (old,) = read_test_benchmarks_csv(legacy)
    assert old == _test_row()  # build: null
    newer = _test_row(run_id="01JTESTRUNTESTRUNTESTRUN02", build="musica")
    with caplog.at_level(logging.WARNING):
        assert append_test_benchmarks(legacy, [newer]).appended == 1
    # Such a file is three columns behind: failed_tests came after build,
    # graph_run_id after both.
    assert "added the graph_run_id, build, failed_tests columns" in caplog.text
    assert (
        legacy.read_text().splitlines()[0].split(",")
        == BENCHMARK_CONVENTIONS.test_benchmark_columns
    )
    assert read_test_benchmarks_csv(legacy) == [_test_row(), newer]


def test_a_tests_root_file_older_than_failed_tests_reads_and_is_migrated(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # Every tests root and transfer payload written before the failed_tests
    # column has build and not failed_tests: it reads with the names null,
    # and the root's next evaluation rewrites it with the current header.
    current = tmp_path / "current.csv"
    failed = _test_row(exit_code=8, tests_passed=575, tests_failed=2)
    append_test_benchmarks(current, [failed])
    header, line = current.read_text().splitlines()
    later = {
        BENCHMARK_CONVENTIONS.test_benchmark_columns.index(name)
        for name in ("failed_tests", "graph_run_id")
    }
    assert BENCHMARK_CONVENTIONS.test_benchmark_columns.index("failed_tests") == (
        BENCHMARK_CONVENTIONS.test_benchmark_columns.index("tests_root") - 1
    )
    legacy = tmp_path / "tests" / "cece" / "benchmarks.csv"
    legacy.parent.mkdir(parents=True)
    legacy.write_text(
        "\n".join(
            ",".join(cell for i, cell in enumerate(text.split(",")) if i not in later)
            for text in (header, line)
        )
        + "\n"
    )
    assert read_test_benchmarks_csv(legacy) == [failed]
    newer = _test_row(
        run_id="01JTESTRUNTESTRUNTESTRUN02",
        exit_code=8,
        tests_passed=576,
        tests_failed=1,
        failed_tests="CeceAxis.Decode",
    )
    with caplog.at_level(logging.WARNING):
        assert append_test_benchmarks(legacy, [newer]).appended == 1
    assert "added the graph_run_id, failed_tests columns to its 1 row(s)" in caplog.text
    assert (
        legacy.read_text().splitlines()[0].split(",")
        == BENCHMARK_CONVENTIONS.test_benchmark_columns
    )
    assert read_test_benchmarks_csv(legacy) == [failed, newer]
    # A file older only than graph_run_id (every tests root before the test
    # run directories) reads with it null and gains it on the next append.
    before = tmp_path / "before.csv"
    gone = BENCHMARK_CONVENTIONS.test_benchmark_columns.index("graph_run_id")
    header, line = current.read_text().splitlines()[:2]
    before.write_text(
        "\n".join(
            ",".join(cell for i, cell in enumerate(text.split(",")) if i != gone)
            for text in (header, line)
        )
        + "\n"
    )
    assert read_test_benchmarks_csv(before) == [failed]
    caplog.clear()
    linked = _test_row(
        run_id="01JTESTRUNTESTRUNTESTRUN03", graph_run_id="01JGRAPHRUNGRAPHRUNGRAPHRU"
    )
    with caplog.at_level(logging.WARNING):
        assert append_test_benchmarks(before, [linked]).appended == 1
    assert "added the graph_run_id column to its 1 row(s)" in caplog.text
    assert read_test_benchmarks_csv(before) == [failed, linked]
    # A header that is no generation of the columns is still refused: build
    # without what came before it never existed.
    odd = tmp_path / "odd.csv"
    odd.write_text(
        ",".join(
            c for c in BENCHMARK_CONVENTIONS.test_benchmark_columns if c != "build"
        )
        + "\n"
    )
    with pytest.raises(ValueError, match="is not the test benchmark columns"):
        read_test_benchmarks_csv(odd)
