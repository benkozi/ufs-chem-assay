"""compare_directories: a weather-model run directory against the baseline
directory rt.sh used, judged by rt.sh's nccmp rules (NccmpRules), with the
strict checks reported as metadata changes, and its CSV writers. The
combination comparison (compare_with_baseline) is test_comparison.py's."""

from __future__ import annotations

from pathlib import Path
from typing import Literal, TypedDict

import numpy as np
import pandas as pd
import pytest
import xarray as xr

from comparison import (
    DirectoryComparison,
    MemberComparison,
    NccmpRules,
    compare_directories,
    write_directory_comparison_csv,
    write_metadata_changes_csv,
)

RULES = NccmpRules()  # rt.sh's defaults: -d -g, no exclusions, NaN != NaN


def _values(shift: float = 0.0) -> np.ndarray:
    return np.arange(24, dtype="float32").reshape(2, 3, 4) + np.float32(shift)


def _write(
    path: Path,
    values: np.ndarray | None = None,
    *,
    variables: dict[str, np.ndarray] | None = None,
    attrs: dict[str, dict[str, str]] | None = None,
    global_attrs: dict[str, str] | None = None,
    fmt: Literal["NETCDF4", "NETCDF4_CLASSIC"] = "NETCDF4",
) -> None:
    """A FV3-shaped file: `tracer` (and any `variables`) on
    (time, grid_yt, grid_xt), with per-variable `attrs` and globals."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"tracer": _values() if values is None else values, **(variables or {})}
    dataset = xr.Dataset(
        {name: (("time", "grid_yt", "grid_xt"), array) for name, array in data.items()}
    )
    for name in dataset.data_vars:
        dataset[name].attrs.update(
            {"units": "kg/kg", **(attrs or {}).get(str(name), {})}
        )
    dataset.attrs.update(
        global_attrs if global_attrs is not None else {"source": "FV3GFS"}
    )
    encoding = {str(name): {"_FillValue": None} for name in dataset.data_vars}
    dataset.to_netcdf(path, format=fmt, engine="netcdf4", encoding=encoding)


@pytest.fixture
def dirs(tmp_path: Path) -> tuple[Path, Path]:
    run, base = tmp_path / "run", tmp_path / "baseline"
    run.mkdir()
    base.mkdir()
    return run, base


class _Side(TypedDict, total=False):
    """What one side of a pair varies (`_write`'s keywords)."""

    values: np.ndarray
    variables: dict[str, np.ndarray]
    attrs: dict[str, dict[str, str]]
    global_attrs: dict[str, str]


def _pair(dirs: tuple[Path, Path], member: str, run_kw: _Side, base_kw: _Side) -> None:
    run, base = dirs
    _write(run / member, **run_kw)
    _write(base / member, **base_kw)


def _one(result: DirectoryComparison) -> MemberComparison:
    (member,) = result.members
    return member


# ── NccmpRules from rt.sh's variables ────────────────────────────────────────


def test_rules_default_to_rt_shs_nccmp_call() -> None:
    assert RULES.compare_global_attributes
    assert (RULES.exclude_variables, RULES.exclude_global_attributes) == ([], [])
    assert RULES.unsupported_options == []
    assert not RULES.nan_equal
    assert RULES.parity_claimed


@pytest.mark.parametrize(
    ("exclude", "exclude_attr", "variables", "globals_", "unsupported"),
    [
        ("", "", [], [], []),
        ("--exclude=oda_incupd_ncount", "", ["oda_incupd_ncount"], [], []),
        ("--exclude=a,b -x c --exclude d", "", ["a", "b", "c", "d"], [], []),
        ("-xa,b", "--globalex=date_created", ["a", "b"], ["date_created"], []),
        ("", "--globalex date_created,history", [], ["date_created", "history"], []),
        ("-m --exclude=a", "--Attribute=units", ["a"], [], ["-m", "--Attribute=units"]),
        ("-x", "", [], [], ["-x"]),
    ],
)
def test_rules_read_rt_shs_option_strings(
    exclude: str,
    exclude_attr: str,
    variables: list[str],
    globals_: list[str],
    unsupported: list[str],
) -> None:
    rules = NccmpRules.from_rt_options(
        cmp_dataonly=False, nccmp_exclude=exclude, nccmp_exclude_attr=exclude_attr
    )
    assert rules.exclude_variables == variables
    assert rules.exclude_global_attributes == globals_
    assert rules.unsupported_options == unsupported
    assert rules.parity_claimed is not bool(unsupported)
    assert rules.compare_global_attributes


def test_cmp_dataonly_drops_the_global_attributes() -> None:
    rules = NccmpRules.from_rt_options(
        cmp_dataonly=True, nccmp_exclude="", nccmp_exclude_attr=""
    )
    assert not rules.compare_global_attributes


def test_an_unbalanced_quote_is_an_unsupported_option() -> None:
    rules = NccmpRules.from_rt_options(
        cmp_dataonly=False, nccmp_exclude="--exclude='a", nccmp_exclude_attr=""
    )
    assert rules.unsupported_options == ["--exclude='a"]


# ── the verdict, member by member ────────────────────────────────────────────


def test_identical_members_pass(dirs: tuple[Path, Path]) -> None:
    _pair(dirs, "atmf000.nc", {}, {})
    result = compare_directories(*dirs, ["atmf000.nc"], RULES)
    member = _one(result)
    assert (member.kind, member.status) == ("netcdf", "compared")
    assert member.passed
    assert member.within_tolerance is None  # no tolerance asked for
    assert member.file is not None
    (variable,) = member.file.variables
    assert variable.baseline_abs_max == 23.0
    assert result.passed
    assert result.metadata_changes() == []


def test_a_data_difference_fails_with_its_statistics(dirs: tuple[Path, Path]) -> None:
    _pair(dirs, "atmf000.nc", {"values": _values(0.5)}, {})
    member = _one(compare_directories(*dirs, ["atmf000.nc"], RULES))
    assert not member.passed
    assert member.file is not None
    (variable,) = member.file.variables
    assert variable.max_abs_diff == pytest.approx(0.5)
    assert variable.n_mismatched == 24
    assert not variable.data_match


def test_tolerance_is_reported_beside_the_zero_tolerance_verdict(
    dirs: tuple[Path, Path],
) -> None:
    _pair(dirs, "atmf000.nc", {"values": _values(0.5)}, {})
    member = _one(compare_directories(*dirs, ["atmf000.nc"], RULES, atol=1.0))
    assert not member.passed
    assert member.within_tolerance
    member = _one(compare_directories(*dirs, ["atmf000.nc"], RULES, rtol=1e-6))
    assert member.within_tolerance is False


def test_a_variable_on_one_side_only_fails(dirs: tuple[Path, Path]) -> None:
    _pair(dirs, "atmf000.nc", {"variables": {"extra": _values()}}, {})
    member = _one(compare_directories(*dirs, ["atmf000.nc"], RULES))
    assert not member.passed
    assert member.file is not None
    assert not member.file.variables_match
    assert member.file.variables_only_in_run == ["extra"]
    assert member.file.variables_only_in_baseline == []


def test_an_excluded_variable_is_neither_compared_nor_required(
    dirs: tuple[Path, Path],
) -> None:
    _pair(
        dirs,
        "atmf000.nc",
        {"variables": {"oda_incupd_ncount": _values(9.0)}},
        {"variables": {"oda_incupd_ncount": _values()}},
    )
    rules = NccmpRules(exclude_variables=["oda_incupd_ncount", "absent"])
    member = _one(compare_directories(*dirs, ["atmf000.nc"], rules))
    assert member.passed
    assert member.file is not None
    assert [v.name for v in member.file.variables] == ["tracer"]
    assert member.file.excluded_variables == ["oda_incupd_ncount"]


def test_a_units_change_over_identical_data_passes_and_is_reported(
    dirs: tuple[Path, Path],
) -> None:
    _pair(dirs, "atmf000.nc", {"attrs": {"tracer": {"units": "ug/kg"}}}, {})
    result = compare_directories(*dirs, ["atmf000.nc"], RULES)
    assert _one(result).passed
    changes = result.metadata_changes()
    assert [
        (c.member, c.variable, c.check, c.run_value, c.baseline_value) for c in changes
    ] == [("atmf000.nc", "tracer", "attribute:units", "ug/kg", "kg/kg")]


def test_a_checksum_is_reported_only_over_identical_data(
    dirs: tuple[Path, Path],
) -> None:
    run, base = dirs
    # Data differs: the checksum change only restates it.
    _write(
        run / "RESTART/fv_tracer.res.tile1.nc",
        _values(1.0),
        attrs={"tracer": {"checksum": "A"}},
    )
    _write(base / "RESTART/fv_tracer.res.tile1.nc", attrs={"tracer": {"checksum": "B"}})
    # Data identical: a checksum mismatch is itself news.
    _write(run / "RESTART/fv_core.res.tile1.nc", attrs={"tracer": {"checksum": "C"}})
    _write(base / "RESTART/fv_core.res.tile1.nc", attrs={"tracer": {"checksum": "D"}})
    result = compare_directories(
        run,
        base,
        ["RESTART/fv_tracer.res.tile1.nc", "RESTART/fv_core.res.tile1.nc"],
        RULES,
    )
    assert [m.passed for m in result.members] == [False, True]
    assert [(c.member, c.check) for c in result.metadata_changes()] == [
        ("RESTART/fv_core.res.tile1.nc", "attribute:checksum")
    ]


def test_global_attributes_decide_unless_cmp_dataonly(dirs: tuple[Path, Path]) -> None:
    _pair(dirs, "atmf000.nc", {"global_attrs": {"source": "FV3GFS", "x": "1"}}, {})
    strict = _one(compare_directories(*dirs, ["atmf000.nc"], RULES))
    assert not strict.passed
    dataonly = compare_directories(
        *dirs, ["atmf000.nc"], NccmpRules(compare_global_attributes=False)
    )
    assert _one(dataonly).passed
    assert [
        (c.variable, c.check, c.run_value, c.baseline_value)
        for c in dataonly.metadata_changes()
    ] == [("<global>", "attribute:x", "1", "<absent>")]


def test_an_excluded_global_attribute_does_not_decide(dirs: tuple[Path, Path]) -> None:
    _pair(
        dirs,
        "atmf000.nc",
        {"global_attrs": {"source": "FV3GFS", "date_created": "today"}},
        {"global_attrs": {"source": "FV3GFS", "date_created": "yesterday"}},
    )
    rules = NccmpRules(exclude_global_attributes=["date_created"])
    result = compare_directories(*dirs, ["atmf000.nc"], rules)
    assert _one(result).passed
    assert [c.check for c in result.metadata_changes()] == ["attribute:date_created"]


def test_format_dimensions_and_dtype_are_reported_not_judged(
    dirs: tuple[Path, Path],
) -> None:
    run, base = dirs
    _write(run / "a.nc", _values().astype("float64"), fmt="NETCDF4_CLASSIC")
    _write(base / "a.nc", _values())
    result = compare_directories(run, base, ["a.nc"], RULES)
    member = _one(result)
    assert member.passed  # same values, as nccmp -d sees them
    assert member.file is not None
    assert not member.file.format_match
    checks = {
        c.check: (c.run_value, c.baseline_value) for c in result.metadata_changes()
    }
    assert checks == {
        "format": ("NETCDF4_CLASSIC", "NETCDF4"),
        "dtype": ("float64", "float32"),
    }


def test_a_dimension_change_fails_and_is_reported(dirs: tuple[Path, Path]) -> None:
    run, base = dirs
    _write(run / "a.nc", np.zeros((2, 3, 5), dtype="float32"))
    _write(base / "a.nc", np.zeros((2, 3, 4), dtype="float32"))
    result = compare_directories(run, base, ["a.nc"], RULES)
    assert not _one(result).passed
    (change,) = result.metadata_changes()
    assert change.check == "dimensions"
    assert "'grid_xt': 5" in change.run_value


def test_nan_never_equals_nan_unless_the_rules_say_so(dirs: tuple[Path, Path]) -> None:
    values = _values()
    values[0, 0, 0] = np.nan
    _pair(dirs, "a.nc", {"values": values}, {"values": values})
    assert not _one(compare_directories(*dirs, ["a.nc"], RULES)).passed
    assert _one(compare_directories(*dirs, ["a.nc"], NccmpRules(nan_equal=True))).passed


def test_long_metadata_values_are_cut_to_200_characters(
    dirs: tuple[Path, Path],
) -> None:
    _pair(dirs, "a.nc", {"attrs": {"tracer": {"long_name": "x" * 500}}}, {})
    (change,) = compare_directories(*dirs, ["a.nc"], RULES).metadata_changes()
    assert len(change.run_value) == 200
    assert change.run_value.endswith("...")
    assert change.baseline_value == "<absent>"


# ── byte members, missing members, errors ───────────────────────────────────


def test_grib_and_coupler_res_are_byte_compared(dirs: tuple[Path, Path]) -> None:
    run, base = dirs
    (run / "GFSPRS.GrbF24").write_bytes(b"GRIB1")
    (base / "GFSPRS.GrbF24").write_bytes(b"GRIB1")
    (run / "RESTART").mkdir()
    (base / "RESTART").mkdir()
    (run / "RESTART/coupler.res").write_text("2026 12 11\n")
    (base / "RESTART/coupler.res").write_text("2026 12 12\n")
    result = compare_directories(
        run, base, ["GFSPRS.GrbF24", "RESTART/coupler.res"], RULES
    )
    assert [(m.kind, m.byte_identical, m.passed) for m in result.members] == [
        ("bytes", True, True),
        ("bytes", False, False),
    ]
    assert result.members[0].detail == "byte comparison only"
    assert not result.passed


def test_missing_members_fail_naming_the_side(dirs: tuple[Path, Path]) -> None:
    run, base = dirs
    _write(run / "only-run.nc")
    _write(base / "only-base.nc")
    result = compare_directories(run, base, ["only-run.nc", "only-base.nc"], RULES)
    assert [(m.status, m.passed) for m in result.members] == [
        ("missing_baseline", False),
        ("missing_run", False),
    ]


def test_a_missing_baseline_directory_compares_nothing(tmp_path: Path) -> None:
    run = tmp_path / "run"
    _write(run / "a.nc")
    result = compare_directories(run, tmp_path / "nowhere", ["a.nc"], RULES)
    assert not result.baseline_dir_exists
    assert result.members == []
    assert not result.passed


@pytest.mark.parametrize("member", ["/etc/passwd", "../outside.nc", ""])
def test_a_member_outside_the_directories_is_an_error(
    dirs: tuple[Path, Path], member: str
) -> None:
    result = compare_directories(*dirs, [member], RULES)
    assert _one(result).status == "error"
    assert "not a relative path inside" in (_one(result).detail or "")


def test_an_unreadable_netcdf_member_is_an_error(dirs: tuple[Path, Path]) -> None:
    run, base = dirs
    (run / "a.nc").write_bytes(b"not netcdf")
    _write(base / "a.nc")
    member = _one(compare_directories(run, base, ["a.nc"], RULES))
    assert (member.status, member.passed) == ("error", False)
    assert member.detail


def test_parity_compares_the_verdict_with_rt_shs(dirs: tuple[Path, Path]) -> None:
    _pair(dirs, "a.nc", {}, {})
    member = _one(compare_directories(*dirs, ["a.nc"], RULES))
    assert member.parity is None  # no rt.sh verdict read yet
    assert member.model_copy(update={"rt_verdict": "OK"}).parity is True
    assert member.model_copy(update={"rt_verdict": "NOT IDENTICAL"}).parity is False


# ── CSV ──────────────────────────────────────────────────────────────────────


def test_the_directory_csv_has_a_row_per_variable_and_per_bare_member(
    dirs: tuple[Path, Path], tmp_path: Path
) -> None:
    run, base = dirs
    _write(run / "atmf000.nc", _values(0.5), variables={"other": _values()})
    _write(base / "atmf000.nc", variables={"other": _values()})
    (run / "GFSPRS.GrbF24").write_bytes(b"GRIB")
    (base / "GFSPRS.GrbF24").write_bytes(b"GRIB")
    result = compare_directories(
        run, base, ["atmf000.nc", "GFSPRS.GrbF24", "gone.nc"], RULES, atol=1.0
    )
    result = result.model_copy(
        update={
            "members": [
                result.members[0].model_copy(update={"rt_verdict": "NOT IDENTICAL"}),
                *result.members[1:],
            ]
        }
    )
    path = tmp_path / "comparison.csv"
    frame = write_directory_comparison_csv(
        result, "catchem_control", "rtpwd", path, plotted={("atmf000.nc", "tracer")}
    )
    assert list(frame.columns[:14]) == [
        "test",
        "baseline_dir",
        "baseline_kind",
        "member",
        "kind",
        "status",
        "rt_verdict",
        "parity",
        "byte_identical",
        "format_match",
        "dimensions_match",
        "variables_match",
        "global_attributes_match",
        "variable",
    ]
    assert list(frame.columns[-4:]) == [
        "baseline_abs_max",
        "within_tolerance",
        "passed",
        "plotted",
    ]
    read = pd.read_csv(path)
    assert len(read) == 4
    rows = {
        (r.member, r.variable if isinstance(r.variable, str) else None): r
        for r in read.itertuples()
    }
    tracer = rows[("atmf000.nc", "tracer")]
    assert (tracer.passed, tracer.parity, tracer.plotted, tracer.within_tolerance) == (
        False,
        True,
        True,
        True,
    )
    assert tracer.max_abs_diff == pytest.approx(0.5)
    assert rows[("atmf000.nc", "other")].plotted == False
    grib = rows[("GFSPRS.GrbF24", None)]
    assert (grib.kind, grib.byte_identical, grib.passed) == ("bytes", True, True)
    assert rows[("gone.nc", None)].status == "missing_run"
    # The statistic columns are the combination CSV's, in its order.
    stats = list(frame.columns[14:-4])
    assert stats[0] == "dtype_match"
    assert stats[-1] == "diff_median"


def test_the_metadata_changes_csv_lists_each_change(
    dirs: tuple[Path, Path], tmp_path: Path
) -> None:
    _pair(dirs, "a.nc", {"attrs": {"tracer": {"units": "ug/kg"}}}, {})
    result = compare_directories(*dirs, ["a.nc"], RULES)
    frame = write_metadata_changes_csv(result, "catchem_control", tmp_path / "m.csv")
    assert frame.to_dict("records") == [
        {
            "test": "catchem_control",
            "member": "a.nc",
            "variable": "tracer",
            "check": "attribute:units",
            "run_value": "ug/kg",
            "baseline_value": "kg/kg",
        }
    ]
    assert pd.read_csv(tmp_path / "m.csv").shape == (1, 6)
