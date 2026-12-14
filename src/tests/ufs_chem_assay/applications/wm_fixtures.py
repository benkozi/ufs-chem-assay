"""Shared by the weather-model comparison and upload tests: a fixture
checkout, test run directory (under a root, as `begin-tests` makes it),
rt.sh run directory and RTPWD for one test (`wm_tree`), the run-config
section, and one evaluation."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import xarray as xr
import yaml

from applications.ufs_weather_model.cli import UfsWeatherModelRunSection
from applications.ufs_weather_model.evaluate import (
    WmEvaluationResult,
    evaluate_wm_run,
)
from applications.ufs_weather_model.summary import WmTestComparisonSummary
from cli.layout import RunLayout
from jobs import TestProvenance
from platforms import Platform, Runtime

TEST = "catchem_control_oneapi"
# The graph run and the test run the fixture's evaluation belongs to.
GRAPH_RUN = "01JGRAPHRUN"
TEST_RUN = "01JFZ0000000000000000000AB"
MEMBERS = ["atmf000.nc", "GFSPRS.GrbF00", "RESTART/fv_core.res.tile1.nc"]

PASSING_LOG = f"""\
PASS -- COMPILE 'catchem_oneapi' [14:22, 13:55]
PASS -- TEST '{TEST}' [06:10, 05:45](4128 MB)
"""
PROVENANCE = TestProvenance(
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


def write_nc(path: Path, *, tracer: float = 1.0, units: str = "kg/kg") -> None:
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


def rt_log(baseline: Path, verdicts: dict[str, str]) -> str:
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


def wm_tree(
    tmp_path: Path,
    *,
    differ: bool = True,
    verdicts: dict[str, str] | None = None,
    manifest: dict[str, object] | None = None,
    regression_log: str = FAILING_LOG,
    test_run: str = TEST_RUN,
) -> tuple[Path, Path, Path, Path]:
    """A checkout, the test run's directory (under the root
    <tmp_path>/root, its graph run GRAPH_RUN, its id `test_run`), RUNDIR_ROOT
    and RTPWD for one test whose so2 in atmf000.nc differs (with `differ`)
    and whose units changed."""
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
    write_nc(baseline / "atmf000.nc")
    write_nc(baseline / "RESTART" / "fv_core.res.tile1.nc")
    (baseline / "GFSPRS.GrbF00").write_bytes(b"GRIB" * 10)

    rundir = tmp_path / "rundirs"
    run = rundir / TEST
    write_nc(run / "atmf000.nc", tracer=2.0 if differ else 1.0, units="ug/kg")
    write_nc(run / "RESTART" / "fv_core.res.tile1.nc")
    (run / "GFSPRS.GrbF00").write_bytes(b"GRIB" * 10)
    (run / "atmf000.nc_nccmp.log").write_text("DIFFER : VARIABLE : so2\n")
    (run / "RESTART" / "fv_core.res.tile1.nc_nccmp.log").write_text("")
    verdicts = verdicts or {
        "atmf000.nc": "NOT IDENTICAL" if differ else "OK",
        "GFSPRS.GrbF00": "OK",
        "RESTART/fv_core.res.tile1.nc": "OK",
    }
    (tests / "logs" / "log_ursa" / f"rt_{TEST}.log").write_text(
        rt_log(baseline, verdicts)
    )

    run_dir = wm_run_dir(tmp_path / "root", test_run)
    run_dir.mkdir(parents=True)
    (run_dir / "wm-rundir.txt").write_text(f"{rundir}\n")
    (run_dir / "wm-run-env.yaml").write_text(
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
    return checkout, run_dir, rundir, rtpwd


def wm_run_dir(root: Path, test_run: str = TEST_RUN) -> Path:
    """The directory of the weather model's test run `test_run` under the
    graph run GRAPH_RUN of root."""
    return RunLayout(root_dir=root, run_id=GRAPH_RUN).test_run_dir(
        None, "ufs-weather-model", None, test_run
    )


def root_of(run_dir: Path) -> Path:
    """The root a test run directory without toolchain or build is under:
    <root>/runs/<graph run>/tests/<application>/<test run>."""
    return run_dir.parents[4]


def wm_section(**comparison: object) -> UfsWeatherModelRunSection:
    return UfsWeatherModelRunSection.model_validate(
        {
            "git_url": "https://github.com/benkozi/ufs-weather-model.git",
            "ref": "feature/cece-nuopc",
            "targets": ["catchem_control"],
            "tests": {"enabled": True},
            "comparison": comparison,
        }
    )


def evaluate_run(
    checkout: Path,
    run_dir: Path,
    section: UfsWeatherModelRunSection,
    exit_status: int = 1,
    *,
    dry_run: bool = False,
) -> WmEvaluationResult:
    """The evaluation of the test run in run_dir (a wm_tree's), under its
    root."""
    return evaluate_wm_run(
        checkout=checkout,
        root_dir=root_of(run_dir),
        run_dir=run_dir,
        platform=Platform.URSA,
        section=section,
        exit_status=exit_status,
        accounting_fn=lambda *_a, **_k: None,
        dry_run=dry_run,
    )


def evaluate_one(
    checkout: Path,
    run_dir: Path,
    section: UfsWeatherModelRunSection,
    exit_status: int = 1,
    *,
    dry_run: bool = False,
) -> tuple[int, WmTestComparisonSummary]:
    result = evaluate_run(checkout, run_dir, section, exit_status, dry_run=dry_run)
    (comparison,) = result.summary.tests_comparison
    return result.exit_status, comparison
