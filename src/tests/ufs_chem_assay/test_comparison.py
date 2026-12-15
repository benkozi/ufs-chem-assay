from pathlib import Path
from typing import Literal

import numpy as np
import pytest
import xarray as xr

from comparison import (
    BaselineComparisonResult,
    VariableComparison,
    compare_with_baseline,
    concatenate_comparison_csvs,
    resolve_tolerances,
    write_comparison_csv,
)
from tests.ufs_chem_assay.baseline_runs import maccity_entry


def _write_nc(
    path: Path,
    values: np.ndarray,
    var: str = "co",
    var_attrs: dict[str, str] | None = None,
    global_attrs: dict[str, str] | None = None,
    fmt: Literal["NETCDF4", "NETCDF3_CLASSIC"] = "NETCDF4",
    extra_var: bool = False,
) -> None:
    dataset = xr.Dataset({var: (("time", "lat", "lon"), values)})
    if extra_var:
        dataset["surprise"] = (("time", "lat", "lon"), values)
    dataset[var].attrs.update(
        var_attrs if var_attrs is not None else {"units": "kg m-2 s-1"}
    )
    dataset.attrs.update(
        global_attrs if global_attrs is not None else {"title": "CECE test"}
    )
    encoding = {str(name): {"_FillValue": None} for name in dataset.data_vars}
    dataset.to_netcdf(path, format=fmt, engine="netcdf4", encoding=encoding)


def _values() -> np.ndarray:
    rng = np.random.default_rng(11)
    return rng.random((2, 3, 4))


@pytest.fixture
def pair_dirs(tmp_path: Path) -> tuple[Path, Path]:
    realization = tmp_path / "realization"
    baseline = tmp_path / "baseline"
    realization.mkdir()
    baseline.mkdir()
    return realization, baseline


def _compare(
    realization: Path, baseline: Path, atol: float = 0.0, rtol: float = 0.0
) -> BaselineComparisonResult:
    return compare_with_baseline(
        realization,
        baseline,
        atol=atol,
        rtol=rtol,
        run_id="01JTESTRUN",
        application="cece",
        suite="simple-maccity",
        combo="MACCITY.map-consd",
        combo_id="deadbeefdeadbeef",
        baseline_ulid="01JTESTBASELINE",
    )


def _one_variable(result: BaselineComparisonResult) -> VariableComparison:
    """The single (file, variable) a one-variable pair produced."""
    (variable,) = [v for f in result.files for v in f.variables]
    return variable


def test_identical_pair_passes_bit_for_bit(pair_dirs: tuple[Path, Path]) -> None:
    realization, baseline = pair_dirs
    values = _values()
    _write_nc(realization / "cece_a.nc", values)
    _write_nc(baseline / "cece_a.nc", values)

    result = _compare(realization, baseline)

    assert result.passed
    assert result.file_names_match
    assert result.files[0].passed
    assert result.files[0].variables[0].data_match


def test_perturbed_value_respects_absolute_tolerance(
    pair_dirs: tuple[Path, Path],
) -> None:
    realization, baseline = pair_dirs
    values = _values()
    perturbed = values.copy()
    perturbed[0, 0, 0] += 1e-6
    _write_nc(realization / "cece_a.nc", perturbed)
    _write_nc(baseline / "cece_a.nc", values)

    assert not _compare(realization, baseline, atol=0.0).passed  # bit-for-bit
    assert _compare(realization, baseline, atol=1e-5).passed  # covering atol
    assert not _compare(realization, baseline, atol=1e-7).passed  # tighter atol

    # n_mismatched respects atol: the one perturbed element at 0.0/1e-7,
    # none at the covering tolerance (data_match <=> n_mismatched == 0).
    assert _one_variable(_compare(realization, baseline, atol=0.0)).n_mismatched == 1
    assert _one_variable(_compare(realization, baseline, atol=1e-5)).n_mismatched == 0
    assert _one_variable(_compare(realization, baseline, atol=1e-7)).n_mismatched == 1

    variable = _one_variable(_compare(realization, baseline, atol=0.0))
    assert variable.max_abs_diff == pytest.approx(1e-6, rel=1e-3)


def test_one_ulp_difference_passes_under_a_relative_tolerance(
    pair_dirs: tuple[Path, Path],
) -> None:
    """The cross-machine case: a flux of ~5e-9 one float64 ULP apart. No
    absolute tolerance fits that magnitude generally; a relative one does."""
    realization, baseline = pair_dirs
    values = _values() * 5e-9
    perturbed = values.copy()
    perturbed[1, 2, 3] = np.nextafter(values[1, 2, 3], np.inf)
    _write_nc(realization / "cece_a.nc", perturbed)
    _write_nc(baseline / "cece_a.nc", values)

    assert not _compare(realization, baseline).passed  # bit-for-bit
    assert _compare(realization, baseline, rtol=1e-15).passed
    assert not _compare(realization, baseline, rtol=1e-17).passed  # under one ULP
    assert _one_variable(_compare(realization, baseline, rtol=1e-15)).n_mismatched == 0
    assert _one_variable(_compare(realization, baseline, rtol=1e-17)).n_mismatched == 1


def test_tolerances_add_numpy_style(pair_dirs: tuple[Path, Path]) -> None:
    """|real - base| <= atol + rtol * |base|: a difference neither
    tolerance covers alone passes under their sum."""
    realization, baseline = pair_dirs
    values = np.ones((2, 3, 4))
    perturbed = values.copy()
    perturbed[0, 0, 0] += 1.5e-6
    _write_nc(realization / "cece_a.nc", perturbed)
    _write_nc(baseline / "cece_a.nc", values)

    assert not _compare(realization, baseline, atol=1e-6).passed
    assert not _compare(realization, baseline, rtol=1e-6).passed
    assert _compare(realization, baseline, atol=1e-6, rtol=1e-6).passed


def test_resolve_tolerances_prefers_the_override_and_keeps_zero() -> None:
    entry = maccity_entry(atol=1e-9, rtol=1e-15)
    assert resolve_tolerances(entry, atol=None, rtol=None) == (1e-9, 1e-15)
    assert resolve_tolerances(entry, atol=0.0, rtol=None) == (0.0, 1e-15)
    assert resolve_tolerances(entry, atol=None, rtol=1e-12) == (1e-9, 1e-12)


def test_rtol_is_recorded_in_the_result_and_the_csv(
    pair_dirs: tuple[Path, Path], tmp_path: Path
) -> None:
    realization, baseline = pair_dirs
    values = _values()
    _write_nc(realization / "cece_a.nc", values)
    _write_nc(baseline / "cece_a.nc", values)
    result = _compare(realization, baseline, atol=1e-9, rtol=1e-15)
    assert (result.atol, result.rtol) == (1e-9, 1e-15)
    frame = write_comparison_csv(result, tmp_path / "c.csv")
    assert list(frame.columns)[6:8] == ["atol", "rtol"]
    assert set(frame["rtol"]) == {1e-15}


def test_nan_position_mismatch_fails_even_under_tolerance(
    pair_dirs: tuple[Path, Path],
) -> None:
    realization, baseline = pair_dirs
    values = _values()
    with_nan = values.copy()
    with_nan[0, 1, 1] = np.nan
    _write_nc(realization / "cece_a.nc", values)
    _write_nc(baseline / "cece_a.nc", with_nan)

    assert not _compare(realization, baseline, atol=1.0).passed


def test_changed_variable_attribute_fails(pair_dirs: tuple[Path, Path]) -> None:
    realization, baseline = pair_dirs
    values = _values()
    _write_nc(realization / "cece_a.nc", values, var_attrs={"units": "mol mol-1"})
    _write_nc(baseline / "cece_a.nc", values, var_attrs={"units": "kg m-2 s-1"})

    result = _compare(realization, baseline, atol=1.0)  # attributes are always exact
    assert not result.passed
    assert not result.files[0].variables[0].attributes_match


def test_changed_global_attribute_fails(pair_dirs: tuple[Path, Path]) -> None:
    realization, baseline = pair_dirs
    values = _values()
    _write_nc(realization / "cece_a.nc", values, global_attrs={"title": "changed"})
    _write_nc(baseline / "cece_a.nc", values)

    result = _compare(realization, baseline)
    assert not result.passed
    assert not result.files[0].global_attributes_match


def test_a_missing_volatile_attribute_still_fails(pair_dirs: tuple[Path, Path]) -> None:
    # Volatile means the value is not compared; the attribute is still
    # expected to exist on both sides.
    realization, baseline = pair_dirs
    values = _values()
    _write_nc(realization / "cece_a.nc", values, global_attrs={"title": "t"})
    _write_nc(
        baseline / "cece_a.nc", values, global_attrs={"title": "t", "history": "h"}
    )
    result = compare_with_baseline(
        realization,
        baseline,
        atol=0.0,
        run_id="r",
        application="cece",
        suite="s",
        combo="c",
        combo_id="i",
        baseline_ulid="b",
        ignore_global_attributes=("history",),
    )
    assert not result.passed
    assert not result.files[0].global_attributes_match


def test_volatile_global_attributes_are_ignored(pair_dirs: tuple[Path, Path]) -> None:
    # Run stamps (creation time, a "Simulated on ..." history line) differ
    # between any two runs; the adapter names them and the comparison skips
    # them — every other global attribute stays exact.
    realization, baseline = pair_dirs
    values = _values()
    _write_nc(
        realization / "cece_a.nc",
        values,
        global_attrs={
            "title": "t",
            "date_created": "2026-10-08T22:55:24Z",
            "history": "Simulated on 2026-10-08T22:55:24Z UTC",
        },
    )
    _write_nc(
        baseline / "cece_a.nc",
        values,
        global_attrs={
            "title": "t",
            "date_created": "2026-10-08T22:43:48Z",
            "history": "Simulated on 2026-10-08T22:43:48Z UTC",
        },
    )
    assert not _compare(realization, baseline).passed
    result = compare_with_baseline(
        realization,
        baseline,
        atol=0.0,
        run_id="r",
        application="cece",
        suite="s",
        combo="c",
        combo_id="i",
        baseline_ulid="b",
        ignore_global_attributes=("date_created", "history"),
    )
    assert result.passed
    assert result.files[0].global_attributes_match
    # Only a stamp may differ: a changed title still fails (fresh file
    # names: the first comparison's handles are cached by xarray).
    _write_nc(
        realization / "cece_b.nc",
        values,
        global_attrs={"title": "changed", "history": "x"},
    )
    _write_nc(
        baseline / "cece_b.nc", values, global_attrs={"title": "t", "history": "y"}
    )
    (realization / "cece_a.nc").unlink()
    (baseline / "cece_a.nc").unlink()
    result = compare_with_baseline(
        realization,
        baseline,
        atol=0.0,
        run_id="r",
        application="cece",
        suite="s",
        combo="c",
        combo_id="i",
        baseline_ulid="b",
        ignore_global_attributes=("history",),
    )
    assert not result.passed


def test_dimension_size_change_fails(pair_dirs: tuple[Path, Path]) -> None:
    realization, baseline = pair_dirs
    _write_nc(realization / "cece_a.nc", _values()[:, :2, :])  # lat 2 vs 3
    _write_nc(baseline / "cece_a.nc", _values())

    result = _compare(realization, baseline)
    assert not result.passed
    assert not result.files[0].dimensions_match


def test_variable_added_fails(pair_dirs: tuple[Path, Path]) -> None:
    realization, baseline = pair_dirs
    values = _values()
    _write_nc(realization / "cece_a.nc", values, extra_var=True)
    _write_nc(baseline / "cece_a.nc", values)

    result = _compare(realization, baseline)
    assert not result.passed
    assert not result.files[0].variables_match


def test_file_set_mismatch_fails(pair_dirs: tuple[Path, Path]) -> None:
    realization, baseline = pair_dirs
    values = _values()
    _write_nc(realization / "cece_a.nc", values)
    _write_nc(baseline / "cece_a.nc", values)
    _write_nc(baseline / "cece_b.nc", values)  # baseline has an extra file

    result = _compare(realization, baseline)
    assert not result.passed
    assert not result.file_names_match


def test_format_mismatch_fails(pair_dirs: tuple[Path, Path]) -> None:
    realization, baseline = pair_dirs
    values = _values()
    _write_nc(realization / "cece_a.nc", values, fmt="NETCDF3_CLASSIC")
    _write_nc(baseline / "cece_a.nc", values, fmt="NETCDF4")

    result = _compare(realization, baseline)
    assert not result.passed
    assert not result.files[0].format_match


def test_difference_statistics_match_numpy(pair_dirs: tuple[Path, Path]) -> None:
    realization, baseline = pair_dirs
    values = _values()
    rng = np.random.default_rng(7)
    perturbed = values + rng.normal(0, 1e-3, values.shape)
    _write_nc(realization / "cece_a.nc", perturbed)
    _write_nc(baseline / "cece_a.nc", values)

    variable = _one_variable(_compare(realization, baseline))
    diff = perturbed - values
    assert variable.rmse == pytest.approx(float(np.sqrt(np.nanmean(diff**2))))
    assert variable.n_evaluated == int(np.sum(~np.isnan(diff)))
    assert variable.n_mismatched == int(np.sum(diff != 0))
    assert variable.diff_sum == pytest.approx(float(np.nansum(diff)))
    assert variable.diff_mean == pytest.approx(float(np.nanmean(diff)))
    assert variable.diff_std == pytest.approx(float(np.nanstd(diff)))
    assert variable.diff_min == pytest.approx(float(np.nanmin(diff)))
    assert variable.diff_max == pytest.approx(float(np.nanmax(diff)))
    assert variable.diff_median == pytest.approx(float(np.nanmedian(diff)))


def test_identical_pair_has_zero_difference_statistics(
    pair_dirs: tuple[Path, Path],
) -> None:
    realization, baseline = pair_dirs
    values = _values()
    _write_nc(realization / "cece_a.nc", values)
    _write_nc(baseline / "cece_a.nc", values)

    (variable,) = [
        v for f in _compare(realization, baseline).files for v in f.variables
    ]
    assert variable.rmse == 0.0
    assert variable.diff_min == 0.0
    assert variable.diff_max == 0.0
    assert variable.n_mismatched == 0  # data_match <=> n_mismatched == 0


def test_comparison_csv_one_row_per_file_variable(
    pair_dirs: tuple[Path, Path], tmp_path: Path
) -> None:
    realization, baseline = pair_dirs
    values = _values()
    _write_nc(realization / "cece_a.nc", values + 1.0)
    _write_nc(baseline / "cece_a.nc", values)

    result = _compare(realization, baseline)
    csv_path = tmp_path / "x-stats-comparison.csv"
    frame = write_comparison_csv(result, csv_path)

    assert csv_path.is_file()
    assert len(frame) == 1  # one file, one variable
    row = frame.iloc[0]
    assert (row["run_id"], row["application"], row["suite"], row["combo"]) == (
        "01JTESTRUN",
        "cece",
        "simple-maccity",
        "MACCITY.map-consd",
    )
    assert list(frame.columns)[:4] == ["run_id", "application", "suite", "combo_id"]
    assert row["baseline_ulid"] == "01JTESTBASELINE"
    assert (row["file"], row["variable"]) == ("cece_a.nc", "co")
    assert not row["data_match"]
    assert row["rmse"] == pytest.approx(1.0)
    assert row["n_evaluated"] == 24  # 2 x 3 x 4 elements
    assert row["n_mismatched"] == 24  # every element shifted by 1.0
    assert not row["passed"]


def test_comparison_csvs_concatenate_to_root(
    pair_dirs: tuple[Path, Path], tmp_path: Path
) -> None:
    realization, baseline = pair_dirs
    values = _values()
    _write_nc(realization / "cece_a.nc", values)
    _write_nc(baseline / "cece_a.nc", values)

    result = _compare(realization, baseline)
    path_a = tmp_path / "a-stats-comparison.csv"
    path_b = tmp_path / "b-stats-comparison.csv"
    write_comparison_csv(result, path_a)
    write_comparison_csv(result, path_b)

    combined = concatenate_comparison_csvs(
        [path_a, path_b], tmp_path / "stats-comparison.csv"
    )
    assert (tmp_path / "stats-comparison.csv").is_file()
    assert len(combined) == 2


# ── configuration equality ────────────────────────────────────────────────────


def _cece_config(path: Path, mapalgo: str, directory: str) -> None:
    """A generated CECE config as build_config writes it: the maccity base
    with one mapalgo and the per-run output paths."""
    from pathlib import PurePosixPath

    from applications.cece.config import CeceConfig, Mapalgo

    base = (
        Path(__file__).resolve().parents[1]
        / "config"
        / "cece"
        / "maccity"
        / "maccity.yaml"
    )
    config = CeceConfig.from_yaml(base)
    assert config.cece_data is not None
    assert config.output is not None
    config.cece_data.streams[0].mapalgo = Mapalgo(mapalgo)
    config.output.directory = directory
    config.driver.log_file = str(PurePosixPath(directory) / "cece.log")
    config.to_yaml(path)


def _compare_with_app(realization: Path, baseline: Path) -> BaselineComparisonResult:
    from applications.registry import get_application

    return compare_with_baseline(
        realization,
        baseline,
        atol=0.0,
        run_id="r",
        application="cece",
        suite="s",
        combo="c",
        combo_id="01JREALREALREALREALREALREA",
        baseline_ulid="01JBASEBASEBASEBASEBASEBAS",
        app=get_application("cece"),
    )


def test_identical_configuration_up_to_run_paths_passes(
    pair_dirs: tuple[Path, Path],
) -> None:
    realization, baseline = pair_dirs
    values = _values()
    _write_nc(realization / "cece_a.nc", values)
    _write_nc(baseline / "cece_a.nc", values)
    _cece_config(
        realization / "01JREALREALREALREALREALREA.yaml", "consd", "/combo_runs/01JREAL"
    )
    _cece_config(
        baseline / "01JBASEBASEBASEBASEBASEBAS.yaml", "consd", "/work/out/01JBASE"
    )
    result = _compare_with_app(realization, baseline)
    assert result.passed
    assert result.config_match
    assert result.config_detail is None


def test_changed_configuration_fails_even_with_identical_output(
    pair_dirs: tuple[Path, Path],
) -> None:
    # A baseline is a claim about the output of a configuration: a changed
    # configuration needs a new baseline even when the data did not move.
    realization, baseline = pair_dirs
    values = _values()
    _write_nc(realization / "cece_a.nc", values)
    _write_nc(baseline / "cece_a.nc", values)
    _cece_config(realization / "01JREALREALREALREALREALREA.yaml", "bilinear", "/x")
    _cece_config(baseline / "01JBASEBASEBASEBASEBASEBAS.yaml", "consd", "/x")
    result = _compare_with_app(realization, baseline)
    assert not result.passed
    assert not result.config_match
    assert result.config_detail is not None
    assert "differs" in result.config_detail
    assert "configuration" in result.failure_summary()
    assert all(file.passed for file in result.files)  # the data was identical


def test_baseline_without_a_configuration_fails(pair_dirs: tuple[Path, Path]) -> None:
    realization, baseline = pair_dirs
    values = _values()
    _write_nc(realization / "cece_a.nc", values)
    _write_nc(baseline / "cece_a.nc", values)
    _cece_config(realization / "01JREALREALREALREALREALREA.yaml", "consd", "/x")
    result = _compare_with_app(realization, baseline)
    assert not result.passed
    assert not result.config_match
    assert result.config_detail is not None
    assert "no configuration" in result.config_detail


def test_comparison_csv_carries_config_match(
    pair_dirs: tuple[Path, Path], tmp_path: Path
) -> None:
    realization, baseline = pair_dirs
    values = _values()
    _write_nc(realization / "cece_a.nc", values)
    _write_nc(baseline / "cece_a.nc", values)
    _cece_config(realization / "01JREALREALREALREALREALREA.yaml", "consd", "/x")
    frame = write_comparison_csv(
        _compare_with_app(realization, baseline), tmp_path / "c.csv"
    )
    assert "config_match" in frame.columns
    assert not frame["config_match"].iloc[0]
    assert not frame["passed"].iloc[0]


# ── dtype and integer data ────────────────────────────────────────────────────


def test_dtype_mismatch_is_reported(pair_dirs: tuple[Path, Path]) -> None:
    realization, baseline = pair_dirs
    values = _values()
    _write_nc(realization / "cece_a.nc", values.astype(np.float32))
    _write_nc(baseline / "cece_a.nc", values)
    result = _compare(realization, baseline)
    variable = result.files[0].variables[0]
    assert not variable.dtype_match
    assert variable.detail is not None
    assert "dtype" in variable.detail


def test_integer_data_compares_exactly_and_within_tolerance(
    pair_dirs: tuple[Path, Path],
) -> None:
    realization, baseline = pair_dirs
    base = np.arange(24, dtype=np.int32).reshape(2, 3, 4)
    _write_nc(realization / "cece_a.nc", base + 1)
    _write_nc(baseline / "cece_a.nc", base)
    assert not _compare(realization, baseline).passed
    assert _compare(realization, baseline, atol=1.0).passed


def _write_ugrid_nc(
    path: Path, aod: np.ndarray, siteid: str = "Cart_Site", quality: str = "lev15"
) -> None:
    dataset = xr.Dataset(
        {
            "aod_500nm": (("time", "node"), aod),
            "data_quality_level": (
                ("time", "node"),
                np.full(aod.shape, quality, dtype="<U5"),
            ),
        },
        coords={
            "time": np.arange(aod.shape[0], dtype=np.int64),
            "node": np.arange(aod.shape[1], dtype=np.int64),
            "siteid": ("node", np.array([siteid], dtype="<U9")),
        },
    )
    dataset.to_netcdf(path, format="NETCDF4", engine="netcdf4")


def test_string_variables_compare_by_exact_equality(
    pair_dirs: tuple[Path, Path],
) -> None:
    realization, baseline = pair_dirs
    aod = np.array([[0.1], [0.2]], dtype=np.float64)
    _write_ugrid_nc(realization / "aeronet.nc", aod)
    _write_ugrid_nc(baseline / "aeronet.nc", aod)

    matched = _compare(realization, baseline)
    assert matched.passed
    by_name = {v.name: v for v in matched.files[0].variables}
    assert by_name["siteid"].passed
    assert by_name["siteid"].data_match
    assert by_name["siteid"].n_evaluated == 1
    assert by_name["siteid"].n_mismatched == 0
    assert by_name["data_quality_level"].passed
    assert by_name["data_quality_level"].n_evaluated == 2
    assert by_name["data_quality_level"].n_mismatched == 0

    _write_ugrid_nc(
        realization / "aeronet_diff.nc", aod, siteid="OtherSite", quality="lev20"
    )
    _write_ugrid_nc(baseline / "aeronet_diff.nc", aod)
    (realization / "aeronet.nc").unlink()
    (baseline / "aeronet.nc").unlink()

    mismatched = _compare(realization, baseline)
    assert not mismatched.passed
    diff_by_name = {v.name: v for v in mismatched.files[0].variables}
    assert not diff_by_name["siteid"].passed
    assert not diff_by_name["siteid"].data_match
    assert diff_by_name["siteid"].n_mismatched == 1
    assert diff_by_name["siteid"].detail is not None
    assert "data differs" in diff_by_name["siteid"].detail
    assert not diff_by_name["data_quality_level"].passed
    assert diff_by_name["data_quality_level"].n_mismatched == 2


def test_datetime_variables_treat_matching_nat_as_equal() -> None:
    from comparison import _compare_variable

    times = np.array(["2020-01-01T00:00:00", "NaT"], dtype="datetime64[ns]")
    da = xr.DataArray(times, dims=["time"])
    matched = _compare_variable("valid_time", da, da, atol=0.0, rtol=0.0)
    assert matched.passed
    assert matched.n_mismatched == 0

    da_diff = xr.DataArray(
        np.array(
            ["2020-01-01T00:00:00", "2020-01-02T00:00:00"], dtype="datetime64[ns]"
        ),
        dims=["time"],
    )
    mismatched = _compare_variable("valid_time", da_diff, da, atol=0.0, rtol=0.0)
    assert not mismatched.passed
    assert mismatched.n_mismatched == 1


def _da(values: np.ndarray, chunks: dict[str, int] | None = None) -> xr.DataArray:
    da = xr.DataArray(values, dims=[f"d{i}" for i in range(values.ndim)])
    return da if chunks is None else da.chunk(chunks)


def test_unsigned_integers_never_wrap() -> None:
    from comparison import _compare_variable

    run, base = _da(np.array([1], np.uint8)), _da(np.array([2], np.uint8))
    exact = _compare_variable("mask", run, base, atol=0.0, rtol=0.0, nan_equal=False)
    assert exact.values_match is False
    assert (exact.max_abs_diff, exact.diff_min) == (1.0, -1.0)
    loose = _compare_variable("mask", run, base, atol=1.0, rtol=0.0, nan_equal=False)
    assert loose.values_match is True


def test_signed_integer_extremes_never_wrap_into_a_match() -> None:
    from comparison import _compare_variable

    run, base = _da(np.array([-128], np.int8)), _da(np.array([127], np.int8))
    result = _compare_variable("flag", run, base, atol=1.0, rtol=0.0, nan_equal=False)
    assert result.values_match is False
    assert result.max_abs_diff == 255.0


def test_large_integers_compare_exactly() -> None:
    from comparison import _compare_variable

    big = 2**53
    run = _da(np.array([big + 1], np.int64))
    base = _da(np.array([big], np.int64))
    result = _compare_variable("id", run, base, atol=0.0, rtol=0.0, nan_equal=False)
    assert result.values_match is False


def test_a_float_against_an_integer_keeps_its_maximum_difference() -> None:
    from comparison import _compare_variable

    run = _da(np.array([np.nan, 1.0, 3.0], np.float32))
    base = _da(np.array([0, 1, 1], np.int32))
    result = _compare_variable("x", run, base, atol=0.0, rtol=0.0, nan_equal=False)
    assert result.values_match is False
    assert result.max_abs_diff == 2.0
    assert result.n_mismatched == 2


def test_matching_infinities_match_under_a_tolerance() -> None:
    from comparison import _compare_variable

    values = _da(np.array([np.inf, -np.inf, 1.0]))
    result = _compare_variable(
        "x",
        values,
        values,
        atol=1e-6,
        rtol=0.0,
        nan_equal=False,
        tolerance=(1e-6, 0.0),
    )
    assert result.values_match is True
    assert result.within_tolerance is True


def test_an_empty_variable_compares_as_identical() -> None:
    from comparison import _compare_variable

    empty = _da(np.zeros((0, 3, 4)))
    result = _compare_variable(
        "x", empty, empty, atol=0.0, rtol=0.0, nan_equal=False, tolerance=(1.0, 0.0)
    )
    assert result.passed
    assert result.values_match is True
    assert result.within_tolerance is True
    assert (result.n_evaluated, result.n_mismatched, result.max_abs_diff) == (0, 0, 0.0)
    assert result.rmse is None
    assert result.diff_median is None


def test_an_empty_variable_of_another_dtype_is_reported() -> None:
    from comparison import _compare_variable

    run, base = _da(np.zeros((0, 2), np.float32)), _da(np.zeros((0, 2), np.float64))
    result = _compare_variable("x", run, base, atol=0.0, rtol=0.0, nan_equal=False)
    assert result.values_match is True
    assert result.data_match is False
    assert result.detail == "dtype float32 != float64"


def test_chunking_does_not_change_the_statistics() -> None:
    from comparison import _compare_variable

    values = np.arange(24.0).reshape(2, 3, 4)
    shift = values + np.linspace(0, 1, 24).reshape(2, 3, 4)
    whole = _compare_variable(
        "x", _da(shift), _da(values), atol=0.0, rtol=0.0, nan_equal=False
    )
    chunked = _compare_variable(
        "x",
        _da(shift, {"d0": 1, "d1": 1}),
        _da(values, {"d0": 1, "d1": 1}),
        atol=0.0,
        rtol=0.0,
        nan_equal=False,
    )
    assert chunked == whole
