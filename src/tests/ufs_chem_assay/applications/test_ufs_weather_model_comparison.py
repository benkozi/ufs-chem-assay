"""The weather-model evaluation's own comparison of kept run directories
against the baseline directory rt.sh used: rt.sh's per-member verdicts, the
per-test outputs under wm-artifacts/<test>/, WmRunSummary.tests_comparison,
the skip and error paths (none changes the exit status), and `report`."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import xarray as xr
import yaml
from pytest_mock import MockerFixture

from applications.ufs_weather_model.baseline import read_rt_verdicts
from applications.ufs_weather_model.cli import UfsWeatherModelRunSection
from applications.ufs_weather_model.evaluate import evaluate_wm_run
from applications.ufs_weather_model.summary import (
    WmTestComparisonSummary,
    read_comparisons,
)
from apptests import evaluate, record_local
from cli.run_report import IssueKind, RunReport, TestsSummary, render, summarize_tests
from jobs import TestProvenance
from platforms import Platform, Runtime

TEST = "catchem_control_oneapi"
MEMBERS = ["atmf000.nc", "GFSPRS.GrbF00", "RESTART/fv_core.res.tile1.nc"]

PASSING_LOG = f"""\
PASS -- COMPILE 'catchem_oneapi' [14:22, 13:55]
PASS -- TEST '{TEST}' [06:10, 05:45](4128 MB)
"""
_PROVENANCE = TestProvenance(
    platform=Platform.URSA,
    runtime=Runtime.NATIVE,
    modulefile=None,
    build_type=None,
    cmake_args=None,
    application_commit=None,
    harness_version="0.1.0",
    harness_commit=None,
)
FAILING_LOG = f"""\
PASS -- COMPILE 'catchem_oneapi' [14:22, 13:55]
FAILED: BASELINE NOT IDENTICAL -- TEST '{TEST}' [06:10, 05:45](4128 MB)
"""


def _write_nc(path: Path, *, tracer: float = 1.0, units: str = "kg/kg") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    values = np.arange(12, dtype="float32").reshape(1, 3, 4)
    dataset = xr.Dataset(
        {
            "so2": (("time", "grid_yt", "grid_xt"), values * tracer),
            "o3": (("time", "grid_yt", "grid_xt"), values),
            "lon": (("grid_yt", "grid_xt"), np.tile(np.linspace(0, 270, 4), (3, 1))),
            "lat": (("grid_yt", "grid_xt"), np.tile(np.linspace(-60, 60, 3), (4, 1)).T),
        }
    )
    dataset["so2"].attrs["units"] = units
    dataset["o3"].attrs["units"] = "kg/kg"
    encoding = {name: {"_FillValue": None} for name in ("so2", "o3", "lon", "lat")}
    dataset.to_netcdf(path, engine="netcdf4", encoding=encoding)


def _rt_log(baseline: Path, verdicts: dict[str, str]) -> str:
    lines = [
        f"baseline dir = {baseline}",
        f"working dir  = /rundirs/{TEST}",
        f"Checking test {TEST} results ....",
    ]
    for member, verdict in verdicts.items():
        how = (
            ""
            if verdict.startswith("MISSING")
            else ("USING CMP.." if member.endswith("GrbF00") else "USING NCCMP..")
        )
        lines.append(f" Comparing {member} .....{how}.......{verdict}")
    return "\n".join(lines) + "\n"


def _tree(
    tmp_path: Path,
    *,
    differ: bool = True,
    verdicts: dict[str, str] | None = None,
    manifest: dict[str, object] | None = None,
    regression_log: str = FAILING_LOG,
) -> tuple[Path, Path, Path, Path]:
    """A checkout, tests root, RUNDIR_ROOT and RTPWD for one test whose
    so2 in atmf000.nc differs (with `differ`) and whose units changed."""
    checkout = tmp_path / "ufs-weather-model"
    tests = checkout / "tests"
    (tests / "tests").mkdir(parents=True)
    (tests / "tests" / "catchem_control").write_text(
        'CNTL_DIR=catchem_control\nLIST_FILES="' + " ".join(MEMBERS) + '"\n'
    )
    (tests / "default_vars.sh").write_text("CMP_DATAONLY=false\n")
    (tests / "bl_date.conf").write_text("export BL_DATE=20261124\n")
    (tests / "logs").mkdir()
    (tests / "logs" / "RegressionTests_ursa.log").write_text(regression_log)
    (tests / "logs" / "log_ursa").mkdir()

    rtpwd = tmp_path / "NEMSfv3gfs" / "develop-20261124"
    baseline = rtpwd / TEST
    _write_nc(baseline / "atmf000.nc")
    _write_nc(baseline / "RESTART" / "fv_core.res.tile1.nc")
    (baseline / "GFSPRS.GrbF00").write_bytes(b"GRIB" * 10)

    rundir = tmp_path / "rundirs"
    run = rundir / TEST
    _write_nc(run / "atmf000.nc", tracer=2.0 if differ else 1.0, units="ug/kg")
    _write_nc(run / "RESTART" / "fv_core.res.tile1.nc")
    (run / "GFSPRS.GrbF00").write_bytes(b"GRIB" * 10)
    (run / "atmf000.nc_nccmp.log").write_text("DIFFER : VARIABLE : so2\n")
    (run / "RESTART" / "fv_core.res.tile1.nc_nccmp.log").write_text("")
    verdicts = verdicts or {
        "atmf000.nc": "NOT IDENTICAL" if differ else "OK",
        "GFSPRS.GrbF00": "OK",
        "RESTART/fv_core.res.tile1.nc": "OK",
    }
    (tests / "logs" / "log_ursa" / f"rt_{TEST}.log").write_text(
        _rt_log(baseline, verdicts)
    )

    tests_root = tmp_path / "tests-root"
    tests_root.mkdir()
    (tests_root / "wm-rundir.txt").write_text(f"{rundir}\n")
    (tests_root / "wm-run-env.yaml").write_text(
        yaml.safe_dump(
            {
                "compiler": "oneapi",
                "targets": ["catchem_control"],
                "compile_ids": ["catchem_oneapi"],
                "run_names": {"catchem_control": "catchem_control"},
                **(manifest or {}),
            }
        )
    )
    return checkout, tests_root, rundir, rtpwd


def _section(**comparison: object) -> UfsWeatherModelRunSection:
    return UfsWeatherModelRunSection.model_validate(
        {
            "git_url": "https://github.com/benkozi/ufs-weather-model.git",
            "ref": "feature/cece-nuopc",
            "targets": ["catchem_control"],
            "tests": {"enabled": True},
            "comparison": comparison,
        }
    )


def _evaluate(
    checkout: Path,
    tests_root: Path,
    section: UfsWeatherModelRunSection,
    exit_status: int = 1,
) -> tuple[int, WmTestComparisonSummary]:
    result = evaluate_wm_run(
        checkout=checkout,
        tests_root=tests_root,
        platform=Platform.URSA,
        section=section,
        exit_status=exit_status,
        accounting_fn=lambda *_a, **_k: None,
    )
    (comparison,) = result.summary.tests_comparison
    return result.exit_status, comparison


# ── rt.sh's own verdicts ────────────────────────────────────────────────────


def test_rt_verdicts_are_read_from_the_comparing_lines(tmp_path: Path) -> None:
    log = tmp_path / "rt.log"
    log.write_text(
        "baseline dir = /b\n"
        " Comparing atmf000.nc .....USING NCCMP........OK\n"
        " Comparing sfcf000.nc .....USING NCCMP......ERROR....NOT IDENTICAL\n"
        " Comparing GFSPRS.GrbF00 .....USING CMP......NOT IDENTICAL\n"
        " Comparing RESTART/a.nc ............MISSING file\n"
        " Comparing RESTART/b.nc ............MISSING baseline\n"
        " Comparing odd.nc .....\n"
        "+ printf %s ' Comparing atmf000.nc .....'\n"
    )
    assert read_rt_verdicts(log) == {
        "atmf000.nc": "OK",
        "sfcf000.nc": "ERROR",
        "GFSPRS.GrbF00": "NOT IDENTICAL",
        "RESTART/a.nc": "MISSING file",
        "RESTART/b.nc": "MISSING baseline",
    }
    assert read_rt_verdicts(tmp_path / "absent.log") == {}


# ── the evaluation ──────────────────────────────────────────────────────────


def test_a_differing_run_is_compared_and_reported_beside_rt_shs_verdict(
    tmp_path: Path,
) -> None:
    checkout, tests_root, _rundir, rtpwd = _tree(tmp_path)
    exit_status, comparison = _evaluate(checkout, tests_root, _section(atol=20.0))
    assert exit_status == 1  # rt.sh's verdict, unchanged
    art = tests_root / "wm-artifacts" / TEST
    assert comparison.status == "compared"
    assert comparison.reason is None
    assert comparison.baseline_dir == str(rtpwd / TEST)
    assert (comparison.baseline_kind, comparison.rtpwd_source, comparison.bl_date) == (
        "rtpwd",
        "default",
        "20261124",
    )
    assert comparison.rt_baseline_dir == str(rtpwd / TEST)
    assert comparison.passed is False
    assert comparison.within_tolerance is True
    assert comparison.members_compared == 3
    (differing,) = comparison.members_differing
    assert (differing.member, differing.status, differing.rt_verdict) == (
        "atmf000.nc",
        "compared",
        "NOT IDENTICAL",
    )
    assert [v.variable for v in differing.top_variables] == ["so2"]
    assert differing.top_variables[0].max_abs_diff == pytest.approx(11.0)
    assert comparison.parity_mismatches == []
    assert comparison.metadata_changes == 1
    assert comparison.metadata_examples == ["atmf000.nc: so2 units 'kg/kg' -> 'ug/kg'"]
    assert comparison.csv == f"wm-artifacts/{TEST}/baseline-comparison.csv"
    assert comparison.metadata_csv == f"wm-artifacts/{TEST}/metadata-changes.csv"
    frame = pd.read_csv(art / "baseline-comparison.csv")
    assert set(frame["member"]) == set(MEMBERS)
    assert frame["parity"].all()
    assert len(pd.read_csv(art / "metadata-changes.csv")) == 1
    # nccmp logs are staged with their RESTART/ subpath; no model output.
    assert comparison.nccmp_logs == [
        f"wm-artifacts/{TEST}/nccmp/atmf000.nc_nccmp.log",
        f"wm-artifacts/{TEST}/nccmp/RESTART/fv_core.res.tile1.nc_nccmp.log",
    ]
    assert (art / "nccmp" / "RESTART" / "fv_core.res.tile1.nc_nccmp.log").is_file()
    assert not list(tests_root.joinpath("wm-artifacts").rglob("*.nc"))
    summary = yaml.safe_load(
        (tests_root / "wm-artifacts" / "wm-summary.yaml").read_text()
    )
    staged = summary["staged_artifacts"]
    assert f"{TEST}/baseline-comparison.csv" in staged
    assert f"{TEST}/nccmp/RESTART/fv_core.res.tile1.nc_nccmp.log" in staged
    assert read_comparisons(tests_root) == [comparison]


def test_an_identical_run_passes_and_a_disagreement_is_a_parity_mismatch(
    tmp_path: Path,
) -> None:
    # rt.sh said NOT IDENTICAL for a member the harness finds identical.
    checkout, tests_root, _r, _b = _tree(
        tmp_path,
        differ=False,
        verdicts={
            "atmf000.nc": "NOT IDENTICAL",
            "GFSPRS.GrbF00": "OK",
            "RESTART/fv_core.res.tile1.nc": "OK",
        },
        regression_log=PASSING_LOG,
    )
    exit_status, comparison = _evaluate(checkout, tests_root, _section(), exit_status=0)
    assert exit_status == 0
    assert comparison.passed is True
    assert comparison.within_tolerance is None
    assert comparison.members_differing == []
    assert comparison.parity_mismatches == ["atmf000.nc"]


def test_a_missing_member_is_listed_without_variables(tmp_path: Path) -> None:
    checkout, tests_root, rundir, _b = _tree(tmp_path)
    (rundir / TEST / "GFSPRS.GrbF00").unlink()
    _status, comparison = _evaluate(checkout, tests_root, _section())
    missing = next(
        m for m in comparison.members_differing if m.member == "GFSPRS.GrbF00"
    )
    assert (missing.status, missing.top_variables) == ("missing_run", [])


def test_top_variables_are_capped_and_largest_first(tmp_path: Path) -> None:
    checkout, tests_root, rundir, _b = _tree(tmp_path)
    path = rundir / TEST / "atmf000.nc"
    with xr.open_dataset(path) as opened:
        dataset = opened.load()
    dataset["o3"] = dataset["o3"] + 100.0
    path.unlink()
    dataset.to_netcdf(path, engine="netcdf4")
    _s, comparison = _evaluate(checkout, tests_root, _section(report_top_variables=1))
    (differing,) = comparison.members_differing
    assert [v.variable for v in differing.top_variables] == ["o3"]


@pytest.mark.parametrize(
    ("manifest", "comparison", "reason"),
    [
        ({"compile_only": True}, {}, "compile_only: no test ran"),
        ({"skip_baseline": True}, {}, "skip_baseline: rt.sh compared nothing"),
        (
            {"keep_rundir": False},
            {},
            "keep_rundir is false: rt.sh removed the run directory",
        ),
        ({}, {"enabled": False}, "comparison.enabled is false"),
        ({"create_baseline": True}, {}, "create_baseline: rt.sh compared nothing"),
    ],
)
def test_a_comparison_is_skipped_with_its_reason(
    tmp_path: Path,
    manifest: dict[str, object],
    comparison: dict[str, object],
    reason: str,
) -> None:
    checkout, tests_root, _r, _b = _tree(tmp_path, manifest=manifest)
    _status, result = _evaluate(checkout, tests_root, _section(**comparison))
    assert (result.status, result.reason) == ("skipped", reason)
    assert not (tests_root / "wm-artifacts" / TEST / "baseline-comparison.csv").exists()


def test_a_missing_run_directory_or_manifest_is_a_skip(tmp_path: Path) -> None:
    checkout, tests_root, rundir, _b = _tree(tmp_path)
    for path in sorted((rundir / TEST).rglob("*"), reverse=True):
        path.rmdir() if path.is_dir() else path.unlink()
    (rundir / TEST).rmdir()
    _s, result = _evaluate(checkout, tests_root, _section())
    assert result.status == "skipped"
    assert result.reason == f"no run directory {rundir / TEST}"
    (tests_root / "wm-run-env.yaml").unlink()
    _s, result = _evaluate(checkout, tests_root, _section())
    assert (result.status, result.reason) == (
        "skipped",
        "no wm-run-env.yaml: the run's flags are unknown",
    )


def test_an_unknown_rundir_root_is_a_skip(tmp_path: Path) -> None:
    checkout, tests_root, _r, _b = _tree(tmp_path)
    (tests_root / "wm-rundir.txt").unlink()
    _s, result = _evaluate(checkout, tests_root, _section())
    assert (result.status, result.reason) == (
        "skipped",
        "RUNDIR_ROOT is unknown: no wm-rundir.txt and no tests/run_dir",
    )


def test_a_missing_baseline_directory_is_compared_with_the_reason(
    tmp_path: Path,
) -> None:
    checkout, tests_root, _r, _b = _tree(tmp_path)
    missing = tmp_path / "nowhere"
    _s, result = _evaluate(checkout, tests_root, _section(baseline_dir=str(missing)))
    assert (result.status, result.passed, result.members_compared) == (
        "compared",
        False,
        0,
    )
    assert result.reason == f"the baseline directory {missing / TEST} does not exist"
    _summary, text = _reported(tests_root)
    assert (
        f"; 0 of 0 member(s) differ; the baseline directory {missing / TEST} "
        "does not exist"
    ) in text


def test_a_test_that_is_not_a_configured_target_is_a_skip(tmp_path: Path) -> None:
    log = FAILING_LOG + "PASS -- TEST 'other_oneapi' [01:00, 00:50](100 MB)\n"
    checkout, tests_root, _r, _b = _tree(tmp_path, regression_log=log)
    result = evaluate_wm_run(
        checkout=checkout,
        tests_root=tests_root,
        platform=Platform.URSA,
        section=_section(),
        exit_status=1,
        accounting_fn=lambda *_a, **_k: None,
    )
    other = result.summary.tests_comparison[1]
    assert (other.test, other.status, other.reason) == (
        "other_oneapi",
        "skipped",
        "not a configured target of this run",
    )


def test_an_override_names_both_directories(tmp_path: Path) -> None:
    checkout, tests_root, _r, rtpwd = _tree(tmp_path)
    _s, result = _evaluate(checkout, tests_root, _section(baseline_dir=str(rtpwd)))
    assert (result.baseline_kind, result.status) == ("override", "compared")
    assert result.baseline_dir == result.rt_baseline_dir == str(rtpwd / TEST)


def test_a_refused_definition_or_a_crash_is_an_error_and_never_the_verdict(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    checkout, tests_root, _r, _b = _tree(tmp_path, regression_log=PASSING_LOG)
    test_file = checkout / "tests" / "tests" / "catchem_control"
    test_file.write_text(test_file.read_text() + "CNTL_DIR=$OTHER\n")
    exit_status, result = _evaluate(checkout, tests_root, _section(), exit_status=0)
    assert exit_status == 0
    assert result.status == "error"
    assert result.reason is not None
    assert "CNTL_DIR" in result.reason
    test_file.write_text('CNTL_DIR=catchem_control\nLIST_FILES="atmf000.nc"\n')
    mocker.patch(
        "applications.ufs_weather_model.evaluate.compare_directories",
        side_effect=RuntimeError("dask fell over"),
    )
    exit_status, result = _evaluate(checkout, tests_root, _section(), exit_status=0)
    assert exit_status == 0
    assert (result.status, result.reason) == ("error", "RuntimeError: dask fell over")


def test_read_comparisons_tolerates_a_summary_without_them(tmp_path: Path) -> None:
    assert read_comparisons(tmp_path) == []
    art = tmp_path / "wm-artifacts"
    art.mkdir()
    (art / "wm-summary.yaml").write_text("machine: ursa\n")
    assert read_comparisons(tmp_path) == []
    (art / "wm-summary.yaml").write_text("- not a mapping\n")
    assert read_comparisons(tmp_path) == []
    (art / "wm-summary.yaml").write_text("tests_comparison: [{test: 1}]\n")
    assert read_comparisons(tmp_path) == []


# ── plots ───────────────────────────────────────────────────────────────────


@pytest.fixture
def no_natural_earth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "cartopy.feature.NaturalEarthFeature.geometries", lambda _self: iter(())
    )


@pytest.mark.usefixtures("no_natural_earth")
def test_differing_variables_over_the_threshold_are_plotted(tmp_path: Path) -> None:
    checkout, tests_root, _r, _b = _tree(tmp_path)
    plots = tests_root / "wm-plots" / TEST
    plots.mkdir(parents=True)
    (plots / "stale.png").write_bytes(b"old")
    _s, comparison = _evaluate(checkout, tests_root, _section(plot="differing"))
    assert comparison.plots == [f"wm-plots/{TEST}/atmf000.nc__so2.png"]
    assert (tests_root / comparison.plots[0]).is_file()
    assert not (plots / "stale.png").exists()
    frame = pd.read_csv(tests_root / "wm-artifacts" / TEST / "baseline-comparison.csv")
    plotted = frame.loc[frame["plotted"], ["member", "variable"]]
    assert plotted.values.tolist() == [["atmf000.nc", "so2"]]
    _summary, text = _reported(tests_root)
    assert f"    plots: 1 in wm-plots/{TEST}/" in text


@pytest.mark.usefixtures("no_natural_earth")
def test_the_plot_threshold_and_cap_choose_the_largest(tmp_path: Path) -> None:
    checkout, tests_root, rundir, _b = _tree(tmp_path)
    path = rundir / TEST / "RESTART" / "fv_core.res.tile1.nc"
    with xr.open_dataset(path) as opened:
        dataset = opened.load()
    dataset["o3"] = dataset["o3"] + 100.0
    dataset["so2"] = dataset["so2"] + 1.0
    path.unlink()
    dataset.to_netcdf(path, engine="netcdf4")
    _s, comparison = _evaluate(
        checkout, tests_root, _section(plot="differing", plot_max_variables=1)
    )
    assert comparison.plots == [
        f"wm-plots/{TEST}/atmf000.nc__so2.png",
        f"wm-plots/{TEST}/RESTART__fv_core.res.tile1.nc__o3.png",
    ]
    # so2 differs by at most 11 in atmf000.nc and 1 in the restart: above
    # 5 + 0 * |baseline| only the first; o3's 100 in the restart.
    _s, comparison = _evaluate(
        checkout, tests_root, _section(plot="differing", plot_atol=5.0)
    )
    assert comparison.plots == [
        f"wm-plots/{TEST}/atmf000.nc__so2.png",
        f"wm-plots/{TEST}/RESTART__fv_core.res.tile1.nc__o3.png",
    ]
    _s, comparison = _evaluate(
        checkout, tests_root, _section(plot="differing", plot_atol=1.0, plot_rtol=5.0)
    )
    assert comparison.plots == [
        f"wm-plots/{TEST}/RESTART__fv_core.res.tile1.nc__o3.png"
    ]
    _s, comparison = _evaluate(checkout, tests_root, _section())
    assert comparison.plots == []
    assert not (tests_root / "wm-plots" / TEST).exists()


def test_a_plot_that_fails_is_logged_and_left_out(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    checkout, tests_root, _r, _b = _tree(tmp_path)
    mocker.patch(
        "applications.ufs_weather_model.evaluate.render_wm_bias_plot",
        side_effect=[RuntimeError("no cartopy"), False],
    )
    _s, comparison = _evaluate(
        checkout, tests_root, _section(plot="differing", plot_max_variables=2)
    )
    assert comparison.status == "compared"
    assert comparison.plots == []
    assert "cannot plot so2 of atmf000.nc" in caplog.text


# ── report ──────────────────────────────────────────────────────────────────


def _report(summary: TestsSummary) -> RunReport:
    return RunReport(
        root_dir=None,
        generated_at=datetime(2026, 12, 11, tzinfo=UTC),
        sessions=[],
        tests=[summary],
    )


def _reported(tests_root: Path) -> tuple[TestsSummary, str]:
    record_local(
        tests_root,
        application="ufs-weather-model",
        toolchain=None,
        provenance=_PROVENANCE,
    )
    evaluate(tests_root, exit_status=1)
    summary = summarize_tests(tests_root, application="ufs-weather-model")
    return summary, "\n".join(render(_report(summary)))


def test_report_prints_the_baseline_differences_and_metadata_changes(
    tmp_path: Path,
) -> None:
    checkout, tests_root, _r, rtpwd = _tree(tmp_path)
    _evaluate(checkout, tests_root, _section())
    summary, text = _reported(tests_root)
    assert summary.comparisons == read_comparisons(tests_root)
    assert (
        f"  comparison {TEST}: baseline {rtpwd / TEST} (rtpwd default, BL_DATE 20261124)"
        "; 1 of 3 member(s) differ"
    ) in text
    assert "    atmf000.nc (rt.sh NOT IDENTICAL): so2 11" in text
    assert "    metadata changed: 1 (atmf000.nc: so2 units 'kg/kg' -> 'ug/kg')" in text
    assert IssueKind.TESTS_PARITY not in {issue.kind for issue in summary.issues}


def test_report_flags_parity_and_prints_skips_and_errors(tmp_path: Path) -> None:
    checkout, tests_root, _r, _b = _tree(
        tmp_path,
        differ=False,
        verdicts={"atmf000.nc": "NOT IDENTICAL", "GFSPRS.GrbF00": "OK"},
    )
    _evaluate(checkout, tests_root, _section(atol=1.0))
    summary, text = _reported(tests_root)
    (parity,) = [i for i in summary.issues if i.kind is IssueKind.TESTS_PARITY]
    assert parity.detail == (
        f"{TEST}: the harness's comparison and rt.sh disagree on atmf000.nc"
    )
    assert "; 0 of 3 member(s) differ; within tolerance" in text
    assert f"  [tests-parity] {TEST}: the harness" in text

    art = tests_root / "wm-artifacts" / "wm-summary.yaml"
    raw = yaml.safe_load(art.read_text())
    raw["tests_comparison"] = [
        {
            "test": "a_oneapi",
            "status": "skipped",
            "reason": "skip_baseline: rt.sh compared nothing",
        },
        {"test": "b_oneapi", "status": "error", "reason": "RuntimeError: boom"},
        {
            "test": "c_oneapi",
            "status": "compared",
            "baseline_dir": "/x/c_oneapi",
            "baseline_kind": "override",
            "rt_baseline_dir": "/y/c_oneapi",
            "passed": False,
            "members_compared": 2,
            "members_differing": [
                {
                    "member": "a.nc",
                    "status": "compared",
                    "top_variables": [{"variable": "v", "max_abs_diff": None}],
                },
                {
                    "member": "b.grb",
                    "status": "missing_baseline",
                    "rt_verdict": "MISSING baseline",
                },
            ],
            "metadata_changes": 4,
            "metadata_examples": ["a.nc: v units 'a' -> 'b'"],
        },
        {
            "test": "f_oneapi",
            "status": "compared",
            "baseline_dir": "/x/f_oneapi",
            "baseline_kind": "override",
            "passed": True,
            "members_compared": 1,
        },
        {
            "test": "d_oneapi",
            "status": "compared",
            "baseline_dir": "/m/d_oneapi",
            "baseline_kind": "new_baseline",
            "passed": True,
            "within_tolerance": False,
            "members_compared": 1,
        },
        {
            "test": "e_oneapi",
            "status": "compared",
            "baseline_dir": "/t/e_oneapi",
            "baseline_kind": "rtpwd",
            "rtpwd_source": "test_env",
            "passed": True,
            "members_compared": 1,
        },
    ]
    art.write_text(yaml.safe_dump(raw))
    summary = summarize_tests(tests_root, application="ufs-weather-model")
    text = "\n".join(render(_report(summary)))
    assert (
        "  comparison a_oneapi: skipped (skip_baseline: rt.sh compared nothing)" in text
    )
    assert "  comparison b_oneapi: error (RuntimeError: boom)" in text
    assert (
        "  comparison c_oneapi: baseline /x/c_oneapi (override; rt.sh used /y/c_oneapi)"
        "; 2 of 2 member(s) differ"
    ) in text
    assert "    a.nc: v n/a" in text
    assert "    b.grb (rt.sh MISSING baseline): missing_baseline" in text
    assert "    metadata changed: 4 (a.nc: v units 'a' -> 'b', ...)" in text
    assert "comparison f_oneapi: baseline /x/f_oneapi (override); 0 of 1" in text
    assert (
        "comparison d_oneapi: baseline /m/d_oneapi (new_baseline); 0 of 1 member(s) differ; not within tolerance"
        in text
    )
    assert "comparison e_oneapi: baseline /t/e_oneapi (rtpwd test_env)" in text
    quiet = render(_report(summary), quiet=True)
    assert not any("comparison" in line for line in quiet)


def test_a_ledger_without_a_wm_summary_has_no_comparisons(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    record_local(
        root, application="ufs-weather-model", toolchain=None, provenance=_PROVENANCE
    )
    assert summarize_tests(root, application="ufs-weather-model").comparisons == []
