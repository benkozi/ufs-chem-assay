"""Tests for ufs-weather-model post-run evaluation: RegressionTests_<machine>.log
parsing, multi-cluster sacct accounting, JUnit XML synthesis, wm-artifacts/
staging, and evaluate-tests CLI integration."""

from __future__ import annotations

import contextlib
import io
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from pytest_mock import MockerFixture

from apptests import parse_junit
from benchmarks import SlurmAccounting, read_test_benchmarks_csv
from jobs import read_test_ledger
from platforms import Platform
from tests.ufs_chem_assay.run_configs import write_effective

PASSING_RT_LOG = """\
====START OF URSA REGRESSION TESTING LOG====

PASS -- COMPILE 'catchem_oneapi' [14:22, 13:55]
PASS -- TEST 'catchem_control_oneapi' [06:10, 05:45](4128 MB)

SYNOPSIS:
Starting Date/Time: Wed Dec 9 10:00:00 UTC 2026
Ending Date/Time: Wed Dec 9 10:21:00 UTC 2026
Total Time: 00h:21m:00s
Compiles Completed: 1/1
Tests Completed: 1/1
====END OF URSA REGRESSION TESTING LOG====
"""

FAILED_BASELINE_RT_LOG = """\
====START OF URSA REGRESSION TESTING LOG====

PASS -- COMPILE 'catchem_oneapi' [14:00, 13:30]
FAILED: BASELINE NOT IDENTICAL -- TEST 'catchem_control_oneapi' [05:30, 05:10](3900 MB)

SYNOPSIS:
Compiles Completed: 1/1
Tests Completed: 0/1
====END OF URSA REGRESSION TESTING LOG====
"""

TESTS_OUT_WITH_JOBS = """\
tic: 2026-12-09T10:00:00Z
rt_utils.sh: Submitting job on scheduler: slurm
rt_utils.sh: Submitted Job. ID is 10001.
rt_utils.sh: Submitting job on scheduler: slurm
rt_utils.sh: Submitted Job. ID is 10002.
toc: 2026-12-09T10:21:00Z
"""


def _acct(
    job_id: str,
    *,
    elapsed_s: float = 300.0,
    queue_s: float = 15.0,
    max_rss_kb: int = 4_200_000,
    state: str = "COMPLETED",
    exit_code: int = 0,
) -> SlurmAccounting:
    now = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
    return SlurmAccounting(
        job_id=job_id,
        submit=now,
        start=now,
        end=now,
        elapsed_s=elapsed_s,
        queue_s=queue_s,
        max_rss_kb=max_rss_kb,
        state=state,
        exit_code=exit_code,
    )


def _begun(root: Path, tests_root: Path) -> Path:
    """What the rendered stage does before rt.sh: `begin-tests` starts the
    test run (its directory, under the graph run, is printed); rt.sh's
    output and the files prepare-wm-rt and the stage write are then in the
    run's directory (here: copies of the ones _populate_wm_tree left)."""
    from cli.main import main
    from cli.sessions import current_layout

    printed = io.StringIO()
    with contextlib.redirect_stdout(printed):
        assert (
            main(
                [
                    "begin-tests",
                    f"--root-dir={root}",
                    "--application=ufs-weather-model",
                    "--toolchain=oneapi",
                ]
            )
            == 0
        )
    run_dir = Path(printed.getvalue().strip())
    lane = current_layout(root).run_dir / "tests" / "oneapi" / "ufs-weather-model"
    assert run_dir.parent == lane
    for name in ("tests.out", "rt.conf", "wm-rundir.txt", "wm-run-env.yaml"):
        if (tests_root / name).is_file():
            shutil.copy(tests_root / name, run_dir / name)
    return run_dir


def _populate_wm_tree(
    tmp_path: Path,
    *,
    machine: str = "ursa",
    rt_log: str = PASSING_RT_LOG,
    include_profile: bool = True,
    skip_baseline: bool = False,
    compile_only: bool = False,
) -> tuple[Path, Path, Path]:
    checkout = tmp_path / "oneapi" / "ufs-weather-model"
    logs_dir = checkout / "tests" / "logs"
    logs_dir.mkdir(parents=True)
    (logs_dir / f"RegressionTests_{machine}.log").write_text(rt_log)
    log_sub = logs_dir / f"log_{machine}"
    log_sub.mkdir(parents=True)
    (log_sub / "rt_catchem_control_oneapi.log").write_text(
        "The total amount of wall time = 345.2\n"
        "The maximum resident set size = 4128000\n"
        "PASS\n"
    )

    rundir = tmp_path / "rundir_rt_1234"
    compile_dir = rundir / "compile_catchem_oneapi"
    compile_dir.mkdir(parents=True)
    (compile_dir / "out").write_text("compile ok\n")
    (compile_dir / "err").write_text("")

    run_dir = rundir / "catchem_control_oneapi"
    (run_dir / "RESTART").mkdir(parents=True)
    (run_dir / "out").write_text(
        "The total amount of wall time = 345.2\n"
        "The maximum resident set size = 4128000\n"
    )
    (run_dir / "err").write_text("some warning\n")
    (run_dir / "job_card").write_text("#!/bin/bash\n#SBATCH --nodes=2\n")
    (run_dir / "ufs.configure").write_text("EARTH_component_list: ATM CHM CECE\n")
    (run_dir / "fd_ufs.yaml").write_text("fields: []\n")
    (run_dir / "PET0.ESMF_LogFile").write_text("ESMF PET0 log\n")
    (run_dir / "PET1.ESMF_LogFile").write_text("ESMF PET1 log\n")
    if include_profile:
        (run_dir / "ESMF_Profile.summary").write_text("ESMF profile summary\n")
    # Large outputs that must NEVER be copied into wm-artifacts/
    (run_dir / "atmf000.nc").write_bytes(b"FAKE_NETCDF" * 100)
    (run_dir / "RESTART" / "fv_core.res.nc").write_bytes(b"FAKE_RESTART" * 100)

    tests_root = tmp_path / "oneapi" / "tests" / "ufs-weather-model"
    tests_root.mkdir(parents=True)
    (tests_root / "tests.out").write_text(TESTS_OUT_WITH_JOBS)
    (tests_root / "rt.conf").write_text(
        "COMPILE | catchem | oneapi | -DAPP=CATCHEM |\n"
    )
    (tests_root / "wm-rundir.txt").write_text(f"{rundir}\n")
    (tests_root / "wm-run-env.yaml").write_text(
        yaml.safe_dump(
            {
                "compiler": "oneapi",
                "targets": ["catchem_control"],
                "compile_ids": ["catchem_oneapi"],
                "run_names": {"catchem_control": "catchem_control"},
                "skip_baseline": skip_baseline,
                "compile_only": compile_only,
            },
            sort_keys=False,
        )
    )
    return checkout, tests_root, rundir


def test_evaluate_wm_run_passing_writes_junit_accounting_and_curated_artifacts(
    tmp_path: Path,
) -> None:
    from applications.ufs_weather_model.cli import UfsWeatherModelRunSection
    from applications.ufs_weather_model.evaluate import evaluate_wm_run

    checkout, tests_root, _ = _populate_wm_tree(tmp_path)
    section = UfsWeatherModelRunSection.model_validate(
        {
            "git_url": "https://github.com/benkozi/ufs-weather-model.git",
            "ref": "feature/cece-nuopc",
            "targets": ["catchem_control"],
            "tests": {"enabled": True},
        }
    )

    queried: list[tuple[str, str | None]] = []

    def fake_sacct(job_id: str, *, clusters: str | None = None) -> SlurmAccounting:
        queried.append((job_id, clusters))
        if job_id == "10001":
            return _acct(job_id, elapsed_s=835.0, queue_s=20.0, max_rss_kb=2_000_000)
        return _acct(job_id, elapsed_s=345.0, queue_s=10.0, max_rss_kb=4_250_000)

    result = evaluate_wm_run(
        checkout=checkout,
        root_dir=tmp_path,
        run_dir=tests_root,
        platform=Platform.URSA,
        section=section,
        exit_status=0,
        accounting_fn=fake_sacct,
    )
    assert result.exit_status == 0
    assert result.summary.rt_exit_status == 0
    assert result.summary.evaluated_exit_status == 0
    assert result.summary.regression_log == "RegressionTests_ursa.log"
    assert queried == [("10001", None), ("10002", None)]
    assert result.accounting is not None
    assert result.accounting.max_rss_kb == 4_250_000
    assert result.accounting.elapsed_s == 1180.0
    assert result.accounting.queue_s == 30.0

    # Standard JUnit XML is written and readable by apptests.parse_junit
    junit = parse_junit(tests_root / "tests.xml")
    assert junit.counts.total == 2
    assert junit.counts.passed == 2
    assert junit.counts.failed == 0

    # Curated artifacts staged without NetCDF / RESTART files
    art = tests_root / "wm-artifacts"
    assert (art / "wm-summary.yaml").is_file()
    assert (art / "rt.conf").is_file()
    assert (art / "RegressionTests_ursa.log").is_file()
    assert (art / "compile_catchem_oneapi" / "out").is_file()
    assert (art / "compile_catchem_oneapi" / "err").is_file()
    run_art = art / "catchem_control_oneapi"
    for expected in (
        "out",
        "err",
        "job_card",
        "ufs.configure",
        "fd_ufs.yaml",
        "PET0.ESMF_LogFile",
        "PET1.ESMF_LogFile",
        "ESMF_Profile.summary",
    ):
        assert (run_art / expected).is_file(), expected
    assert not (run_art / "atmf000.nc").exists()
    assert not (run_art / "RESTART").exists()


def test_evaluate_wm_run_routes_gaea_c7_sacct_to_es_and_c7_clusters(
    tmp_path: Path,
) -> None:
    from applications.ufs_weather_model.cli import UfsWeatherModelRunSection
    from applications.ufs_weather_model.evaluate import evaluate_wm_run

    checkout, tests_root, _ = _populate_wm_tree(
        tmp_path, machine="gaeac7", include_profile=False
    )
    section = UfsWeatherModelRunSection.model_validate(
        {
            "git_url": "https://github.com/benkozi/ufs-weather-model.git",
            "ref": "feature/cece-nuopc",
            "targets": ["catchem_control"],
            "tests": {"enabled": True},
        }
    )

    queried: list[tuple[str, str | None]] = []

    def fake_sacct(job_id: str, *, clusters: str | None = None) -> SlurmAccounting:
        queried.append((job_id, clusters))
        return _acct(job_id)

    result = evaluate_wm_run(
        checkout=checkout,
        root_dir=tmp_path,
        run_dir=tests_root,
        platform=Platform.GAEA_C7,
        section=section,
        exit_status=0,
        accounting_fn=fake_sacct,
    )
    assert result.exit_status == 0
    assert queried == [("10001", "es"), ("10002", "c7")]
    assert not (
        tests_root / "wm-artifacts" / "catchem_control_oneapi" / "ESMF_Profile.summary"
    ).exists()


def test_evaluate_wm_run_catches_baseline_failure_even_when_rt_exits_zero(
    tmp_path: Path,
) -> None:
    from applications.ufs_weather_model.cli import UfsWeatherModelRunSection
    from applications.ufs_weather_model.evaluate import evaluate_wm_run

    checkout, tests_root, _ = _populate_wm_tree(tmp_path, rt_log=FAILED_BASELINE_RT_LOG)
    section = UfsWeatherModelRunSection.model_validate(
        {
            "git_url": "https://github.com/benkozi/ufs-weather-model.git",
            "ref": "feature/cece-nuopc",
            "targets": ["catchem_control"],
            "tests": {"enabled": True},
        }
    )

    def fake_sacct(job_id: str, *, clusters: str | None = None) -> SlurmAccounting:
        _ = clusters
        return _acct(job_id)

    result = evaluate_wm_run(
        checkout=checkout,
        root_dir=tmp_path,
        run_dir=tests_root,
        platform=Platform.URSA,
        section=section,
        exit_status=0,
        accounting_fn=fake_sacct,
    )
    assert result.exit_status == 1
    junit = parse_junit(tests_root / "tests.xml")
    assert junit.counts.total == 2
    assert junit.counts.passed == 1
    assert junit.counts.failed == 1
    assert junit.failed[0].name == "catchem_control_oneapi"
    assert "BASELINE NOT IDENTICAL" in junit.failed[0].message


def test_evaluate_tests_cli_handles_self_scheduled_wm_under_slurm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from applications.registry import get_application
    from cli.main import main
    from cli.run_config import RunConfig

    _checkout, tests_root, _ = _populate_wm_tree(tmp_path)
    cfg_data: dict[str, object] = {
        "platform": "ursa",
        "root_dir": str(tmp_path),
        "toolchains": {"oneapi": {"modulefile": "ufs_ursa.oneapi"}},
        "applications": {
            "ufs-weather-model": {
                "git_url": "https://github.com/benkozi/ufs-weather-model.git",
                "ref": "feature/cece-nuopc",
                "targets": ["catchem_control"],
                "tests": {
                    "enabled": True,
                    "capture": ["The maximum resident set size"],
                },
            }
        },
        "slurm": {"account": "epic", "qos": "batch", "partition": "u1-compute"},
    }
    cfg_path = tmp_path / "wm.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg_data, sort_keys=False))
    config = RunConfig.from_yaml(cfg_path, resolve_application=get_application)
    write_effective(tmp_path, config)

    def fake_slurm_acct(job_id: str, *, clusters: str | None = None) -> SlurmAccounting:
        _ = clusters
        return _acct(job_id, max_rss_kb=4_250_000)

    monkeypatch.setattr(
        "applications.ufs_weather_model.evaluate.slurm_accounting",
        fake_slurm_acct,
    )

    run_dir = _begun(tmp_path, tests_root)
    rc = main(
        [
            "evaluate-tests",
            "--root-dir",
            str(tmp_path),
            "--application",
            "ufs-weather-model",
            "--toolchain",
            "oneapi",
            "--test-run-id",
            run_dir.name,
            "--exit-status",
            "0",
        ]
    )
    assert rc == 0
    ledger = read_test_ledger(run_dir)
    assert (run_dir / "tests.xml").is_file()  # the junit is the run's
    assert ledger.exit_status == 0
    assert ledger.tests is not None
    assert ledger.tests.passed == 2
    assert ledger.tests.failed == 0
    assert any("4128000" in item.line for item in ledger.captured)

    rows = read_test_benchmarks_csv(tests_root / "benchmarks.csv")
    assert len(rows) == 1
    assert rows[0].max_rss_kb == 4_250_000
    assert rows[0].tests_passed == 2


def test_wm_eval_conventions_is_frozen_pydantic_model() -> None:
    from pydantic import ValidationError

    from applications.ufs_weather_model.evaluate import (
        WM_EVAL_CONVENTIONS,
        WmRunEvaluator,
    )

    assert WmRunEvaluator is not None
    with pytest.raises(ValidationError):
        WM_EVAL_CONVENTIONS.failure_tail_lines = 10  # type: ignore[misc]


def test_evaluate_wm_run_skip_baseline_reads_weekly_log_over_stale_standard(
    tmp_path: Path,
) -> None:
    from applications.ufs_weather_model.cli import UfsWeatherModelRunSection
    from applications.ufs_weather_model.evaluate import evaluate_wm_run

    checkout, tests_root, _ = _populate_wm_tree(
        tmp_path, rt_log=PASSING_RT_LOG, skip_baseline=True
    )
    # Write a failing weekly log alongside the stale passing standard log.
    (checkout / "tests" / "logs" / "RegressionTests_weekly_ursa.log").write_text(
        FAILED_BASELINE_RT_LOG
    )
    section = UfsWeatherModelRunSection.model_validate(
        {
            "git_url": "https://github.com/benkozi/ufs-weather-model.git",
            "ref": "feature/cece-nuopc",
            "targets": ["catchem_control"],
            "skip_baseline": True,
            "tests": {"enabled": True},
        }
    )

    def fake_sacct(job_id: str, *, clusters: str | None = None) -> SlurmAccounting:
        _ = clusters
        return _acct(job_id)

    result = evaluate_wm_run(
        checkout=checkout,
        root_dir=tmp_path,
        run_dir=tests_root,
        platform=Platform.URSA,
        section=section,
        exit_status=0,
        accounting_fn=fake_sacct,
    )
    assert result.exit_status == 1
    assert result.summary.regression_log == "RegressionTests_weekly_ursa.log"


def test_evaluate_wm_run_skip_baseline_missing_weekly_log_does_not_fallback(
    tmp_path: Path,
) -> None:
    from applications.ufs_weather_model.cli import UfsWeatherModelRunSection
    from applications.ufs_weather_model.evaluate import evaluate_wm_run

    checkout, tests_root, _ = _populate_wm_tree(
        tmp_path, rt_log=PASSING_RT_LOG, skip_baseline=True
    )
    section = UfsWeatherModelRunSection.model_validate(
        {
            "git_url": "https://github.com/benkozi/ufs-weather-model.git",
            "ref": "feature/cece-nuopc",
            "targets": ["catchem_control"],
            "skip_baseline": True,
            "tests": {"enabled": True},
        }
    )

    def fake_sacct(job_id: str, *, clusters: str | None = None) -> SlurmAccounting:
        _ = clusters
        return _acct(job_id)

    result = evaluate_wm_run(
        checkout=checkout,
        root_dir=tmp_path,
        run_dir=tests_root,
        platform=Platform.URSA,
        section=section,
        exit_status=0,
        accounting_fn=fake_sacct,
    )
    assert result.exit_status == 1
    assert result.summary.regression_log is None


def test_evaluate_wm_run_rollup_preserves_first_non_completed_state(
    tmp_path: Path,
) -> None:
    from applications.ufs_weather_model.cli import UfsWeatherModelRunSection
    from applications.ufs_weather_model.evaluate import evaluate_wm_run

    checkout, tests_root, _ = _populate_wm_tree(tmp_path)
    section = UfsWeatherModelRunSection.model_validate(
        {
            "git_url": "https://github.com/benkozi/ufs-weather-model.git",
            "ref": "feature/cece-nuopc",
            "targets": ["catchem_control"],
            "tests": {"enabled": True},
        }
    )

    def fake_sacct(job_id: str, *, clusters: str | None = None) -> SlurmAccounting:
        _ = clusters
        state = "TIMEOUT" if job_id == "10001" else "COMPLETED"
        return _acct(job_id, state=state)

    result = evaluate_wm_run(
        checkout=checkout,
        root_dir=tmp_path,
        run_dir=tests_root,
        platform=Platform.URSA,
        section=section,
        exit_status=0,
        accounting_fn=fake_sacct,
    )
    assert result.accounting is not None
    assert result.accounting.state == "TIMEOUT"


def test_evaluate_wm_run_gaea_c7_compile_only_and_cluster_fallback(
    tmp_path: Path,
) -> None:
    from applications.ufs_weather_model.cli import UfsWeatherModelRunSection
    from applications.ufs_weather_model.evaluate import evaluate_wm_run

    checkout, tests_root, _ = _populate_wm_tree(
        tmp_path, machine="gaeac7", compile_only=True
    )
    # Single job submitted (compile only) and no regression log written yet.
    (checkout / "tests" / "logs" / "RegressionTests_gaeac7.log").unlink()
    (tests_root / "tests.out").write_text("rt_utils.sh: Submitted Job. ID is 20001.\n")

    section = UfsWeatherModelRunSection.model_validate(
        {
            "git_url": "https://github.com/benkozi/ufs-weather-model.git",
            "ref": "feature/cece-nuopc",
            "targets": ["catchem_control"],
            "compile_only": True,
            "tests": {"enabled": True},
        }
    )

    queried: list[tuple[str, str | None]] = []

    def fake_sacct_compile(
        job_id: str, *, clusters: str | None = None
    ) -> SlurmAccounting | None:
        queried.append((job_id, clusters))
        return _acct(job_id) if clusters == "es" else None

    result = evaluate_wm_run(
        checkout=checkout,
        root_dir=tmp_path,
        run_dir=tests_root,
        platform=Platform.GAEA_C7,
        section=section,
        exit_status=1,
        accounting_fn=fake_sacct_compile,
    )
    assert queried == [("20001", "es")]
    assert result.summary.jobs[0].role == "compile"
    assert result.summary.jobs[0].cluster == "es"

    # Now test fallback when manifest is absent (compile_count=0) and primary
    # cluster ('es') returns None while 'c7' succeeds.
    queried.clear()
    (tests_root / "wm-run-env.yaml").unlink()

    def fake_sacct_fallback(
        job_id: str, *, clusters: str | None = None
    ) -> SlurmAccounting | None:
        queried.append((job_id, clusters))
        return _acct(job_id) if clusters == "c7" else None

    non_compile_only = section.model_copy(update={"compile_only": False})
    result_fb = evaluate_wm_run(
        checkout=checkout,
        root_dir=tmp_path,
        run_dir=tests_root,
        platform=Platform.GAEA_C7,
        section=non_compile_only,
        exit_status=1,
        accounting_fn=fake_sacct_fallback,
    )
    assert queried == [("20001", "es"), ("20001", "c7")]
    assert result_fb.summary.jobs[0].role == "test"
    assert result_fb.summary.jobs[0].cluster == "c7"


# ── the evaluator's fallbacks, one by one ─────────────────────────────────────


def _no_accounting(job_id: str, *, clusters: str | None = None) -> None:
    """sacct knows none of the jobs."""
    _ = job_id, clusters


def _completed(job_id: str, *, clusters: str | None = None) -> SlurmAccounting:
    _ = clusters
    return _acct(job_id)


@pytest.mark.parametrize(
    ("text", "seconds"),
    [
        ("06:10, 05:45", 370.0),
        ("01:02:03", 3723.0),
        ("12", None),
        ("aa:bb", None),
    ],
)
def test_parse_mmss_reads_minutes_or_hours_and_rejects_the_rest(
    text: str, seconds: float | None
) -> None:
    from applications.ufs_weather_model.evaluate import _parse_mmss

    assert _parse_mmss(text) == seconds


def test_a_manifest_that_is_not_a_mapping_is_ignored(tmp_path: Path) -> None:
    from applications.ufs_weather_model.evaluate import _read_manifest

    (tmp_path / "wm-run-env.yaml").write_text("- a list\n")
    assert _read_manifest(tmp_path) is None


def test_the_rundir_falls_back_to_the_checkouts_run_dir_link(tmp_path: Path) -> None:
    from applications.ufs_weather_model.evaluate import _resolve_rundir

    checkout, tests_root = tmp_path / "checkout", tmp_path / "tests-root"
    (checkout / "tests").mkdir(parents=True)
    tests_root.mkdir()
    # No record at all, then an empty one: nothing found either way.
    assert _resolve_rundir(checkout, tests_root) is None
    (tests_root / "wm-rundir.txt").write_text("\n")
    assert _resolve_rundir(checkout, tests_root) is None
    # A link to a file is not a run directory; a link to a directory is.
    target = tmp_path / "rt_1234"
    target.write_text("not a directory")
    (checkout / "tests" / "run_dir").symlink_to(target)
    assert _resolve_rundir(checkout, tests_root) is None
    target.unlink()
    target.mkdir()
    assert _resolve_rundir(checkout, tests_root) == target.resolve()


def test_a_failure_tail_stops_at_its_line_budget(tmp_path: Path) -> None:
    from applications.ufs_weather_model.evaluate import (
        WM_EVAL_CONVENTIONS,
        _failure_tail,
    )

    checkout, rundir = tmp_path / "checkout", tmp_path / "rundir"
    log_dir = checkout / "tests" / "logs" / "log_ursa"
    log_dir.mkdir(parents=True)
    (rundir / "t").mkdir(parents=True)
    lines = "".join(f"line {i}\n" for i in range(30))
    (log_dir / "rt_t.log").write_text(lines)
    (rundir / "t" / "err").write_text(lines)
    (rundir / "t" / "PET0.ESMF_LogFile").write_text("never reached\n")
    tail = _failure_tail(checkout, rundir, "ursa", "t", "test")
    assert len(tail) == WM_EVAL_CONVENTIONS.failure_tail_lines
    assert "--- PET0.ESMF_LogFile ---" not in tail


def test_diagnostic_lines_skip_sources_that_are_missing(tmp_path: Path) -> None:
    from applications.ufs_weather_model.evaluate import _diagnostic_lines

    assert _diagnostic_lines(tmp_path, tmp_path / "rundir", "ursa", "t") == []


def test_jobs_without_ids_or_accounting_roll_up_to_nothing(tmp_path: Path) -> None:
    from applications.ufs_weather_model.evaluate import _collect_jobs

    # No tests.out: no job ids at all.
    assert _collect_jobs(tmp_path, Platform.URSA, 1, _no_accounting) == ([], None)
    # Job ids, but sacct knows none of them: the jobs are listed, unaccounted.
    (tmp_path / "tests.out").write_text(TESTS_OUT_WITH_JOBS)
    jobs, rollup = _collect_jobs(tmp_path, Platform.URSA, 1, _no_accounting)
    assert [(job.job_id, job.role, job.state) for job in jobs] == [
        ("10001", "compile", None),
        ("10002", "test", None),
    ]
    assert rollup is None


def test_without_accounting_the_rollup_comes_from_rt_sh_reported_memory(
    tmp_path: Path,
) -> None:
    from applications.ufs_weather_model.cli import UfsWeatherModelRunSection
    from applications.ufs_weather_model.evaluate import evaluate_wm_run

    checkout, tests_root, _ = _populate_wm_tree(tmp_path)
    result = evaluate_wm_run(
        checkout=checkout,
        root_dir=tmp_path,
        run_dir=tests_root,
        platform=Platform.URSA,
        section=UfsWeatherModelRunSection(
            git_url="https://github.com/benkozi/ufs-weather-model.git",
            ref="feature/cece-nuopc",
        ),
        exit_status=0,
        accounting_fn=_no_accounting,
    )
    assert result.accounting is not None
    assert result.accounting.job_id == ""
    assert result.accounting.max_rss_kb == 4128 * 1024
    assert result.accounting.exit_code == 0


def test_staging_skips_a_test_whose_run_directory_is_missing(tmp_path: Path) -> None:
    from applications.ufs_weather_model.evaluate import _stage_artifacts

    tests_root, rundir = tmp_path / "tests-root", tmp_path / "rundir"
    tests_root.mkdir()
    rundir.mkdir()
    (tests_root / "rt.conf").write_text("COMPILE | catchem | oneapi |\n")
    staged = _stage_artifacts(tests_root, rundir, None, [], ["missing_oneapi"])
    assert staged == ["rt.conf"]
    assert not (tests_root / "wm-artifacts" / "missing_oneapi").exists()


def test_evaluate_tests_exits_with_a_failed_self_scheduled_runs_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The rendered stage exits with evaluate-tests' status: a baseline
    # failure that rt.sh itself exited 0 on still fails the stage.
    from applications.registry import get_application
    from cli.main import main
    from cli.run_config import RunConfig

    _checkout, tests_root, _ = _populate_wm_tree(
        tmp_path, rt_log=FAILED_BASELINE_RT_LOG
    )
    cfg_path = tmp_path / "wm.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "platform": "ursa",
                "root_dir": str(tmp_path),
                "toolchains": {"oneapi": {"modulefile": "ufs_ursa.oneapi"}},
                "applications": {
                    "ufs-weather-model": {
                        "git_url": "https://github.com/benkozi/ufs-weather-model.git",
                        "ref": "feature/cece-nuopc",
                        "tests": {"enabled": True},
                    }
                },
                "slurm": {"account": "epic", "qos": "batch", "partition": "u1-compute"},
            },
            sort_keys=False,
        )
    )
    config = RunConfig.from_yaml(cfg_path, resolve_application=get_application)
    write_effective(tmp_path, config)
    monkeypatch.setattr(
        "applications.ufs_weather_model.evaluate.slurm_accounting",
        _completed,
    )
    run_dir = _begun(tmp_path, tests_root)
    rc = main(
        [
            "evaluate-tests",
            "--root-dir",
            str(tmp_path),
            "--application",
            "ufs-weather-model",
            "--toolchain",
            "oneapi",
            f"--test-run-id={run_dir.name}",
            "--exit-status",
            "0",
        ]
    )
    assert rc == 1
    assert read_test_ledger(run_dir).exit_status == 1


def test_evaluate_tests_evaluates_the_named_runs_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    # The stage names the run begin-tests started: the evaluation reads and
    # writes that run's directory, and its comparison output goes up at the
    # directory's own path in the store.
    from applications.registry import get_application
    from applications.ufs_weather_model import evaluate as wm_evaluate
    from cli.main import main
    from cli.run_config import RunConfig

    _checkout, tests_root, _ = _populate_wm_tree(tmp_path)
    cfg_path = tmp_path / "wm.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "platform": "ursa",
                "root_dir": str(tmp_path),
                "toolchains": {"oneapi": {"modulefile": "ufs_ursa.oneapi"}},
                "applications": {
                    "ufs-weather-model": {
                        "git_url": "https://github.com/benkozi/ufs-weather-model.git",
                        "ref": "feature/cece-nuopc",
                        "tests": {"enabled": True},
                    }
                },
                "slurm": {"account": "epic", "qos": "batch", "partition": "u1-compute"},
            },
            sort_keys=False,
        )
    )
    config = RunConfig.from_yaml(cfg_path, resolve_application=get_application)
    write_effective(tmp_path, config)
    monkeypatch.setattr(wm_evaluate, "slurm_accounting", _completed)
    spy = mocker.patch(
        "cli.commands.evaluate_tests.evaluate_wm_run", wraps=wm_evaluate.evaluate_wm_run
    )
    argv = [
        "evaluate-tests",
        f"--root-dir={tmp_path}",
        "--application=ufs-weather-model",
        "--toolchain=oneapi",
        "--exit-status=0",
    ]
    first = _begun(tmp_path, tests_root)
    assert main([*argv, f"--test-run-id={first.name}", "--dry-run"]) == 0
    kwargs = spy.call_args.kwargs
    assert kwargs["dry_run"] is True
    # The upload goes to the run directory's own path under the root.
    assert (kwargs["root_dir"], kwargs["run_dir"]) == (tmp_path, first)
    assert read_test_ledger(first).run_id == first.name
    second = _begun(tmp_path, tests_root)
    assert main([*argv, f"--test-run-id={second.name}"]) == 0
    assert spy.call_args.kwargs["dry_run"] is False
    assert spy.call_args.kwargs["run_dir"] == second
