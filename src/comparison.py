"""Baseline comparison of combination NetCDF output, modeled on nccmp.

Structural checks (file sets, formats, dimensions, variables, attributes)
are always exact; data compares bit-for-bit (atol and rtol both 0) or within
`atol + rtol * |baseline|` (numpy style: the relative part scales with the
baseline's magnitude, so a few float64 ULPs is `rtol ~ 1e-15` whatever the
field's size). Per-variable
reductions are dask graphs gathered into one dask.compute per file pair,
executed on the active distributed client.
"""

from __future__ import annotations

import filecmp
import shlex
from collections.abc import Collection, Sequence
from pathlib import Path, PurePosixPath
from typing import Literal

import dask.array as dsa
import netCDF4
import numpy as np
import pandas as pd
import xarray as xr
from dask.base import compute
from pydantic import ConfigDict, Field

from applications.base import Application
from combos import Combo
from logs import get_logger
from models.base import StrictModel
from models.suite_config import BaselineComparison


class ComparisonConventions(StrictModel):
    """How comparisons are recorded: the columns of each CSV and the placeholders in them."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    metadata_value_chars: int = Field(
        200,
        description="How long a metadata value may be in a change record.",
    )
    global_variable: str = Field(
        "<global>",
        description="The variable name of a file-level metadata change.",
    )
    absent: str = Field(
        "<absent>",
        description="A value one side does not have.",
    )
    nccmp_lists: dict[str, tuple[str, ...] | tuple[str, None]] = Field(
        {
            "exclude_variables": ("--exclude", "-x"),
            "exclude_global_attributes": ("--globalex", None),
        },
        description=(
            "rt.sh's nccmp options the harness models, by the list each one fills: the"
            " long form (`--exclude=a,b` or `--exclude a,b`) and the short one (`-x "
            "a,b` or `-xa,b`)."
        ),
    )
    statistic_columns: list[str] = Field(
        [
            "dtype_match",
            "data_match",
            "attributes_match",
            "max_abs_diff",
            "rmse",
            "n_evaluated",
            "n_mismatched",
            "diff_sum",
            "diff_mean",
            "diff_std",
            "diff_min",
            "diff_max",
            "diff_median",
        ],
        description=(
            "The per-variable statistic columns, shared by both CSV writers so they "
            "cannot drift."
        ),
    )
    metadata_columns: list[str] = Field(
        [
            "test",
            "member",
            "variable",
            "check",
            "run_value",
            "baseline_value",
        ],
        description="The columns of a weather-model metadata change CSV",
    )

    @property
    def comparison_columns(self) -> list[str]:
        """The columns of a driver run's baseline comparison CSV"""
        return [
            "run_id",
            "application",
            "suite",
            "combo_id",
            "combo",
            "baseline_ulid",
            "atol",
            "rtol",
            "config_match",
            "file",
            "file_names_match",
            "format_match",
            "dimensions_match",
            "variables_match",
            "global_attributes_match",
            "variable",
            *self.statistic_columns,
            "passed",
        ]

    @property
    def directory_columns(self) -> list[str]:
        """The columns of a weather-model directory comparison CSV"""
        return [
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
            *self.statistic_columns,
            "baseline_abs_max",
            "within_tolerance",
            "passed",
            "plotted",
        ]


COMPARISON_CONVENTIONS = ComparisonConventions()


logger = get_logger("comparison")


class VariableComparison(StrictModel):
    """Comparison outcome for one variable of one file pair."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(description="Variable name")
    dtype_match: bool = Field(
        description="Whether realization and baseline dtypes are identical"
    )
    data_match: bool = Field(
        description="Whether the data matched (bit-for-bit or within atol + rtol * |baseline|)"
    )
    attributes_match: bool = Field(
        description="Whether the variable attribute dictionaries are identical"
    )
    max_abs_diff: float | None = Field(
        None,
        description="Maximum absolute elementwise difference; None when shapes/dtypes prevented comparison",
    )
    rmse: float | None = Field(
        None,
        description="Root-mean-square of the difference; None when comparison was prevented",
    )
    n_evaluated: int | None = Field(
        None,
        description="Number of elements evaluated (non-NaN difference values); None when comparison was prevented",
    )
    n_mismatched: int | None = Field(
        None,
        description="Number of elements failing the data check under the tolerances (NaN-position mismatches included); data_match iff 0",
    )
    diff_sum: float | None = Field(
        None, description="Sum of the difference values (nan-aware)"
    )
    diff_mean: float | None = Field(
        None, description="Mean of the difference values (nan-aware)"
    )
    diff_std: float | None = Field(
        None, description="Standard deviation of the difference values (nan-aware)"
    )
    diff_min: float | None = Field(
        None, description="Minimum difference value (nan-aware)"
    )
    diff_max: float | None = Field(
        None, description="Maximum difference value (nan-aware)"
    )
    diff_median: float | None = Field(
        None, description="Median difference value (nan-aware)"
    )
    detail: str | None = Field(
        None, description="Human-readable mismatch detail; None when everything matched"
    )
    baseline_abs_max: float | None = Field(
        None,
        description="Largest |baseline| value (nan-aware); None for non-numeric data or when shapes prevented comparison",
    )
    values_match: bool | None = Field(
        None,
        description=(
            "Whether the values matched under the tolerances, whatever the dtypes "
            "(nccmp -d's view: data only); data_match also requires equal dtypes"
        ),
    )
    within_tolerance: bool | None = Field(
        None,
        description="Whether the values are within a second, looser check's atol + rtol * |baseline|; None when none was asked for",
    )

    @property
    def passed(self) -> bool:
        return self.dtype_match and self.data_match and self.attributes_match


class MetadataChange(StrictModel):
    """One strict check that differs but does not decide an nccmp-rules
    verdict (rt.sh passes no -m): reported, not judged."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    variable: str = Field(
        description=f"The variable, or {COMPARISON_CONVENTIONS.global_variable} for the file"
    )
    check: str = Field(description="format, dimensions, dtype, or attribute:<name>")
    run_value: str = Field(
        description=f"The run's value ({COMPARISON_CONVENTIONS.absent} when missing), cut to {COMPARISON_CONVENTIONS.metadata_value_chars} characters"
    )
    baseline_value: str = Field(
        description=f"The baseline's value ({COMPARISON_CONVENTIONS.absent} when missing), cut to {COMPARISON_CONVENTIONS.metadata_value_chars} characters"
    )


class FileComparison(StrictModel):
    """Comparison outcome for one realization/baseline file pair."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    file: str = Field(description="NetCDF filename (identical on both sides)")
    format_match: bool = Field(
        description="Whether the NetCDF data models (e.g. NETCDF4) are identical"
    )
    dimensions_match: bool = Field(
        description="Whether dimension names and sizes are identical"
    )
    variables_match: bool = Field(
        description="Whether the variable name sets are identical"
    )
    global_attributes_match: bool = Field(
        description="Whether the global attribute dictionaries are identical"
    )
    variables: list[VariableComparison] = Field(
        description="Per-variable outcomes for the common variables"
    )
    passed: bool = Field(description="Whether every check for this file pair passed")
    variables_only_in_run: list[str] = Field(
        default_factory=list,
        description="Variables the realization has and the baseline lacks",
    )
    variables_only_in_baseline: list[str] = Field(
        default_factory=list,
        description="Variables the baseline has and the realization lacks",
    )
    excluded_variables: list[str] = Field(
        default_factory=list,
        description="Variables the nccmp rules excluded, present on a side and not compared",
    )
    rt_parity_passed: bool | None = Field(
        None,
        description=(
            "The verdict under the nccmp rules (data of every compared variable, the "
            "variable name sets, global attributes unless CMP_DATAONLY); None "
            "without rules"
        ),
    )
    within_tolerance: bool | None = Field(
        None,
        description="The same verdict with a looser data check; None when none was asked for",
    )
    metadata_changes: list[MetadataChange] = Field(
        default_factory=list,
        description="Strict checks that differ but do not decide the nccmp-rules verdict",
    )


def _nccmp_options(text: str) -> tuple[dict[str, list[str]], list[str]]:
    """The lists the modeled options fill, and every other option, verbatim."""
    found: dict[str, list[str]] = {
        key: [] for key in COMPARISON_CONVENTIONS.nccmp_lists
    }
    try:
        tokens = shlex.split(text)
    except ValueError:
        return found, [text]
    unsupported: list[str] = []
    position = 0
    while position < len(tokens):
        token = tokens[position]
        position += 1
        value: str | None = None
        for key, (long, short) in COMPARISON_CONVENTIONS.nccmp_lists.items():
            if token.startswith(f"{long}="):
                value = token[len(long) + 1 :]
            elif token == long or (short is not None and token == short):
                if position < len(tokens):
                    value = tokens[position]
                    position += 1
            elif short is not None and token.startswith(short):
                value = token[len(short) :]
            if value is not None:
                found[key] += [part for part in value.split(",") if part]
                break
        if value is None:
            unsupported.append(token)
    return found, unsupported


class NccmpRules(StrictModel):
    """rt.sh's nccmp call as comparison rules: `nccmp -d -S -q -f -B
    --Attribute=checksum --warn=format [-g] ${nccmp_exclude}
    ${nccmp_exclude_attr}`. Without -m, nccmp compares data only: variable
    attributes, dimensions, format and dtype do not decide the verdict."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    compare_global_attributes: bool = Field(
        True, description="nccmp -g: false when the test sets CMP_DATAONLY=true"
    )
    exclude_variables: list[str] = Field(
        default_factory=list,
        description="Variables not compared: --exclude= / -x in nccmp_exclude",
    )
    exclude_global_attributes: list[str] = Field(
        default_factory=list,
        description="Global attributes not compared: --globalex= in nccmp_exclude_attr",
    )
    unsupported_options: list[str] = Field(
        default_factory=list,
        description="nccmp options the harness does not model; parity with rt.sh is not claimed when any",
    )
    nan_equal: bool = Field(
        False, description="nccmp -N: rt.sh does not pass it, so NaN never equals NaN"
    )

    @property
    def parity_claimed(self) -> bool:
        return not self.unsupported_options

    @classmethod
    def from_rt_options(
        cls, *, cmp_dataonly: bool, nccmp_exclude: str, nccmp_exclude_attr: str
    ) -> NccmpRules:
        """The rules of a test's CMP_DATAONLY, nccmp_exclude and
        nccmp_exclude_attr (option strings, passed to nccmp verbatim, so any
        option may sit in either)."""
        lists: dict[str, list[str]] = {
            key: [] for key in COMPARISON_CONVENTIONS.nccmp_lists
        }
        unsupported: list[str] = []
        for text in (nccmp_exclude, nccmp_exclude_attr):
            found, others = _nccmp_options(text)
            for key, values in found.items():
                lists[key] += values
            unsupported += others
        return cls(
            compare_global_attributes=not cmp_dataonly,
            exclude_variables=lists["exclude_variables"],
            exclude_global_attributes=lists["exclude_global_attributes"],
            unsupported_options=unsupported,
        )


class BaselineComparisonResult(StrictModel):
    """The full comparison record for one combination, flattened to CSV rows."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str = Field(
        description="Session ULID of the run that produced the realization"
    )
    application: str = Field(
        description="Registry name of the application the realization was produced by"
    )
    suite: str = Field(description="Unique suite name the realization was produced by")
    combo: str = Field(description="Canonical combination name")
    combo_id: str = Field(description="Content-hash combination id")
    baseline_ulid: str = Field(description="ULID identifying the baseline")
    atol: float = Field(description="Absolute data tolerance used")
    rtol: float = Field(
        description="Relative data tolerance used, scaled by |baseline| (both 0 = bit-for-bit)"
    )
    file_names_match: bool = Field(
        description="Whether the NetCDF file name sets are identical"
    )
    config_match: bool = Field(
        description=(
            "Whether the combination's generated driver configuration equals the "
            "baseline's (run paths normalised by the adapter): a changed "
            "configuration needs a new baseline even with identical output"
        )
    )
    config_detail: str | None = Field(
        None, description="Why the configurations differ; None when they match"
    )
    files: list[FileComparison] = Field(
        description="Per-file outcomes for the common files"
    )
    passed: bool = Field(description="Whether the whole comparison passed")

    def failure_summary(self) -> str:
        parts: list[str] = []
        if not self.config_match:
            parts.append(f"configuration: {self.config_detail}")
        if not self.file_names_match:
            parts.append("file name sets differ")
        for file in self.files:
            if file.passed:
                continue
            checks = [
                name
                for flag, name in (
                    (file.format_match, "format"),
                    (file.dimensions_match, "dimensions"),
                    (file.variables_match, "variables"),
                    (file.global_attributes_match, "global attributes"),
                )
                if not flag
            ]
            checks += [
                f"{variable.name} ({variable.detail})"
                for variable in file.variables
                if not variable.passed
            ]
            parts.append(f"{file.file}: " + ", ".join(checks))
        return "; ".join(parts) or "passed"


def resolve_baseline_comparisons(
    app: Application, comparisons: Sequence[BaselineComparison], combos: list[Combo]
) -> dict[str, BaselineComparison]:
    """Resolve each baseline_comparisons entry to exactly one combination,
    matching selectors through the application adapter (it knows the
    selector's shape and the dimensions' attachment metadata).

    Fails (ValueError) before any container runs when a selector matches no
    combination, a selector matches more than one, or a combination is
    claimed by multiple selectors — ambiguity is surfaced, never guessed.
    Returns combination name -> BaselineComparison entry.
    """
    resolved: dict[str, BaselineComparison] = {}
    for position, entry in enumerate(comparisons):
        selector_repr = entry.sweep_selector.model_dump(exclude_none=True)
        matches = [
            combo
            for combo in combos
            if app.selector_matches(entry.sweep_selector, combo)
        ]
        if not matches:
            raise ValueError(
                f"baseline_comparisons[{position}] (ulid {entry.ulid}, selector {selector_repr}) "
                "matches no combination"
            )
        if len(matches) > 1:
            names = [combo.name for combo in matches]
            raise ValueError(
                f"baseline_comparisons[{position}] (ulid {entry.ulid}, selector {selector_repr}) "
                f"is ambiguous: it matches {names}; refine the selector"
            )
        (combo,) = matches
        if combo.name in resolved:
            raise ValueError(
                f"combination {combo.name!r} is claimed by multiple selectors "
                f"(ulids {resolved[combo.name].ulid} and {entry.ulid})"
            )
        resolved[combo.name] = entry
        logger.debug("baseline %s resolved to combination %s", entry.ulid, combo.name)
    return resolved


def _stringified_attrs(attrs: dict[str, object]) -> dict[str, str]:
    return {str(key): str(value) for key, value in attrs.items()}


def _close(
    real: dsa.Array,
    base: dsa.Array,
    atol: float,
    rtol: float,
    both_nan: dsa.Array | None,
) -> dsa.Array:
    """Elementwise match: equal values (exact, in the arrays' own dtypes, so
    integers never wrap and matching infinities match), or, with a
    tolerance, within `atol + rtol * |base|` computed in float64 as nccmp
    does; positions NaN on both sides matching when `both_nan` is given."""
    equal: dsa.Array = real == base
    if atol != 0.0 or rtol != 0.0:
        real_f, base_f = real.astype(np.float64), base.astype(np.float64)
        equal = equal | (abs(real_f - base_f) <= atol + rtol * abs(base_f))
    if both_nan is not None:
        equal = equal | both_nan
    return equal


def _compare_variable(
    name: str,
    realization: xr.DataArray,
    baseline: xr.DataArray,
    atol: float,
    rtol: float,
    *,
    nan_equal: bool = True,
    tolerance: tuple[float, float] | None = None,
) -> VariableComparison:
    """`nan_equal`: NaN on both sides counts as equal (the combination
    comparison's rule; nccmp without -N says otherwise). `tolerance`: a
    second (atol, rtol) check reported as within_tolerance."""
    dtype_match = realization.dtype == baseline.dtype
    attrs_real = _stringified_attrs(realization.attrs)
    attrs_base = _stringified_attrs(baseline.attrs)
    attributes_match = attrs_real == attrs_base
    detail_parts: list[str] = []
    if not dtype_match:
        detail_parts.append(f"dtype {realization.dtype} != {baseline.dtype}")
    if not attributes_match:
        detail_parts.append(f"attributes {attrs_real} != {attrs_base}")

    if realization.dims != baseline.dims or realization.shape != baseline.shape:
        detail_parts.append(
            f"shape {realization.dims}{realization.shape} != {baseline.dims}{baseline.shape}"
        )
        return VariableComparison(
            name=name,
            dtype_match=dtype_match,
            data_match=False,
            attributes_match=attributes_match,
            max_abs_diff=None,
            detail="; ".join(detail_parts),
            values_match=False,
            within_tolerance=None if tolerance is None else False,
        )

    if not (
        np.issubdtype(realization.dtype, np.number)
        and np.issubdtype(baseline.dtype, np.number)
    ):
        real_arr = np.asarray(realization.values)
        base_arr = np.asarray(baseline.values)
        diff = real_arr != base_arr
        if np.issubdtype(real_arr.dtype, np.datetime64) and np.issubdtype(
            base_arr.dtype, np.datetime64
        ):
            diff = diff & ~(np.isnat(real_arr) & np.isnat(base_arr))
        mismatches = int(np.sum(diff))
        equal = mismatches == 0
        if not equal:
            detail_parts.append(f"data differs ({mismatches} element(s))")
        return VariableComparison(
            name=name,
            dtype_match=dtype_match,
            data_match=equal and dtype_match,
            attributes_match=attributes_match,
            max_abs_diff=0.0 if equal else None,
            rmse=0.0 if equal else None,
            n_evaluated=int(real_arr.size),
            n_mismatched=mismatches,
            diff_sum=0.0 if equal else None,
            diff_mean=0.0 if equal else None,
            diff_std=0.0 if equal else None,
            diff_min=0.0 if equal else None,
            diff_max=0.0 if equal else None,
            diff_median=0.0 if equal else None,
            detail="; ".join(detail_parts) or None,
            values_match=equal,
            within_tolerance=None if tolerance is None else equal,
        )

    if realization.size == 0:
        # Nothing to compare: identical, with no moments to report.
        return VariableComparison(
            name=name,
            dtype_match=dtype_match,
            data_match=dtype_match,
            attributes_match=attributes_match,
            max_abs_diff=0.0,
            n_evaluated=0,
            n_mismatched=0,
            detail="; ".join(detail_parts) or None,
            values_match=True,
            within_tolerance=None if tolerance is None else True,
        )

    real = dsa.asarray(realization.data)
    base = dsa.asarray(baseline.data)
    # Differences in float64: an integer difference never wraps.
    real_f, base_f = real.astype(np.float64), base.astype(np.float64)
    if np.issubdtype(realization.dtype, np.floating) or np.issubdtype(
        baseline.dtype, np.floating
    ):
        nan_positions_equal = dsa.isnan(real_f) == dsa.isnan(base_f)
        both_nan = (dsa.isnan(real_f) & dsa.isnan(base_f)) if nan_equal else None
        elements_ok = _close(real, base, atol, rtol, both_nan) & nan_positions_equal
        loose_ok = (
            None
            if tolerance is None
            else _close(real, base, *tolerance, both_nan) & nan_positions_equal
        )
    else:
        elements_ok = _close(real, base, atol, rtol, None)
        loose_ok = None if tolerance is None else _close(real, base, *tolerance, None)
    diff_graph = dsa.nanmax(abs(real_f - base_f))
    base_max_graph = dsa.nanmax(abs(base_f))
    equal_graph = elements_ok.all()
    mismatch_graph = dsa.sum(~elements_ok)
    loose_graph = True if loose_ok is None else loose_ok.all()

    # Difference statistics: the descriptive set applied to the difference
    # field, plus RMSE — one batched compute alongside the match reductions.
    diff_flat = (real_f - base_f).ravel()
    stats_graphs = (
        dsa.sqrt(dsa.nanmean(diff_flat**2)),
        dsa.sum(~dsa.isnan(diff_flat)),
        dsa.nansum(diff_flat),
        dsa.nanmean(diff_flat),
        dsa.nanstd(diff_flat),
        dsa.nanmin(diff_flat),
        dsa.nanmax(diff_flat),
        dsa.nanmedian(diff_flat, axis=0),
    )
    (
        equal,
        n_mismatched,
        max_diff,
        rmse,
        n_evaluated,
        diff_sum,
        diff_mean,
        diff_std,
        diff_min,
        diff_max,
        diff_median,
        base_max,
        loose,
    ) = compute(
        equal_graph,
        mismatch_graph,
        diff_graph,
        *stats_graphs,
        base_max_graph,
        loose_graph,
    )
    data_match = bool(equal) and dtype_match
    max_abs_diff = float(max_diff) if np.isfinite(max_diff) else None
    if not bool(equal):
        detail_parts.append(f"data differs (max abs diff {max_abs_diff})")

    return VariableComparison(
        name=name,
        dtype_match=dtype_match,
        data_match=data_match,
        attributes_match=attributes_match,
        max_abs_diff=max_abs_diff,
        rmse=float(rmse),
        n_evaluated=int(n_evaluated),
        n_mismatched=int(n_mismatched),
        diff_sum=float(diff_sum),
        diff_mean=float(diff_mean),
        diff_std=float(diff_std),
        diff_min=float(diff_min),
        diff_max=float(diff_max),
        diff_median=float(diff_median),
        detail="; ".join(detail_parts) or None,
        baseline_abs_max=float(base_max) if np.isfinite(base_max) else None,
        values_match=bool(equal),
        within_tolerance=None if tolerance is None else bool(loose),
    )


def _netcdf_data_model(path: Path) -> str:
    with netCDF4.Dataset(path) as ds:
        return str(ds.data_model)


def _cut(value: object) -> str:
    text = str(value)
    if len(text) <= COMPARISON_CONVENTIONS.metadata_value_chars:
        return text
    return text[: COMPARISON_CONVENTIONS.metadata_value_chars - 3] + "..."


def _attribute_changes(
    variable: str,
    real: dict[str, str],
    base: dict[str, str],
    skip: Collection[str] = (),
) -> list[MetadataChange]:
    return [
        MetadataChange(
            variable=variable,
            check=f"attribute:{key}",
            run_value=_cut(real.get(key, COMPARISON_CONVENTIONS.absent)),
            baseline_value=_cut(base.get(key, COMPARISON_CONVENTIONS.absent)),
        )
        for key in sorted(set(real) | set(base))
        if key not in skip and real.get(key) != base.get(key)
    ]


def _compare_file(
    realization_path: Path,
    baseline_path: Path,
    atol: float,
    rtol: float,
    ignore_global_attributes: Sequence[str] = (),
    *,
    rules: NccmpRules | None = None,
    tolerance: tuple[float, float] | None = None,
) -> FileComparison:
    """With `rules`, also the nccmp-rules verdict (rt_parity_passed), the
    excluded variables, and the metadata changes; `tolerance` adds a looser
    data check (within_tolerance)."""
    real_format = _netcdf_data_model(realization_path)
    base_format = _netcdf_data_model(baseline_path)
    format_match = real_format == base_format

    with (
        xr.open_dataset(
            realization_path,
            engine="netcdf4",
            chunks="auto",
            decode_cf=False,
            decode_coords=False,
        ) as real,
        xr.open_dataset(
            baseline_path,
            engine="netcdf4",
            chunks="auto",
            decode_cf=False,
            decode_coords=False,
        ) as base,
    ):
        dimensions_match = dict(real.sizes) == dict(base.sizes)
        excluded = set() if rules is None else set(rules.exclude_variables)
        all_real = set(map(str, real.variables))
        all_base = set(map(str, base.variables))
        real_vars, base_vars = all_real - excluded, all_base - excluded
        variables_match = real_vars == base_vars
        # The adapter's volatile_global_attributes (run stamps) must still be
        # present on both sides — only their values are not compared; every
        # other global attribute is exact, name and value.
        volatile = set(ignore_global_attributes)
        global_attributes_match = set(real.attrs) == set(base.attrs) and (
            _stringified_attrs(
                {k: v for k, v in real.attrs.items() if k not in volatile}
            )
            == _stringified_attrs(
                {k: v for k, v in base.attrs.items() if k not in volatile}
            )
        )

        variables = [
            _compare_variable(
                name,
                real[name],
                base[name],
                atol,
                rtol,
                nan_equal=True if rules is None else rules.nan_equal,
                tolerance=tolerance,
            )
            for name in sorted(real_vars & base_vars)
        ]
        changes: list[MetadataChange] = []
        parity: bool | None = None
        loose: bool | None = None
        if rules is not None:
            judged_globals = rules.compare_global_attributes
            global_skip = set(rules.exclude_global_attributes)
            real_globals = _stringified_attrs(dict(real.attrs))
            base_globals = _stringified_attrs(dict(base.attrs))
            globals_ok = not judged_globals or (
                {k: v for k, v in real_globals.items() if k not in global_skip}
                == {k: v for k, v in base_globals.items() if k not in global_skip}
            )
            if not format_match:
                changes.append(
                    MetadataChange(
                        variable=COMPARISON_CONVENTIONS.global_variable,
                        check="format",
                        run_value=real_format,
                        baseline_value=base_format,
                    )
                )
            if not dimensions_match:
                changes.append(
                    MetadataChange(
                        variable=COMPARISON_CONVENTIONS.global_variable,
                        check="dimensions",
                        run_value=_cut(dict(sorted(real.sizes.items()))),
                        baseline_value=_cut(dict(sorted(base.sizes.items()))),
                    )
                )
            # Global attributes the verdict does not judge are metadata.
            unjudged = (
                set(real_globals) | set(base_globals)
                if not judged_globals
                else global_skip
            )
            changes += _attribute_changes(
                COMPARISON_CONVENTIONS.global_variable,
                real_globals,
                base_globals,
                skip=(set(real_globals) | set(base_globals)) - unjudged,
            )
            for variable in variables:
                if not variable.dtype_match:
                    changes.append(
                        MetadataChange(
                            variable=variable.name,
                            check="dtype",
                            run_value=str(real[variable.name].dtype),
                            baseline_value=str(base[variable.name].dtype),
                        )
                    )
                # A checksum over different data only restates the difference.
                changes += _attribute_changes(
                    variable.name,
                    _stringified_attrs(dict(real[variable.name].attrs)),
                    _stringified_attrs(dict(base[variable.name].attrs)),
                    skip=() if variable.values_match else ("checksum",),
                )
            parity = (
                variables_match
                and globals_ok
                and all(bool(v.values_match) for v in variables)
            )
            if tolerance is not None:
                loose = (
                    variables_match
                    and globals_ok
                    and all(bool(v.within_tolerance) for v in variables)
                )

    passed = (
        format_match
        and dimensions_match
        and variables_match
        and global_attributes_match
        and all(variable.passed for variable in variables)
    )
    comparison = FileComparison(
        file=realization_path.name,
        format_match=format_match,
        dimensions_match=dimensions_match,
        variables_match=variables_match,
        global_attributes_match=global_attributes_match,
        variables=variables,
        passed=passed,
        variables_only_in_run=sorted(real_vars - base_vars),
        variables_only_in_baseline=sorted(base_vars - real_vars),
        excluded_variables=sorted(excluded & (all_real | all_base)),
        rt_parity_passed=parity,
        within_tolerance=loose,
        metadata_changes=changes,
    )
    verdict = passed if parity is None else parity
    logger.info(
        "compared %s: %s", realization_path.name, "passed" if verdict else "FAILED"
    )
    return comparison


def _compare_configuration(
    app: Application,
    combo_dir: Path,
    combo_id: str,
    baseline_dir: Path,
    baseline_ulid: str,
) -> tuple[bool, str | None]:
    realization = app.generated_config_path(combo_dir, combo_id)
    baseline = app.generated_config_path(baseline_dir, baseline_ulid)
    if not baseline.exists():
        return False, (
            f"baseline {baseline_ulid} carries no configuration ({baseline.name}); "
            "published before configurations were part of a baseline — republish"
        )
    if app.config_fingerprint(realization) != app.config_fingerprint(baseline):
        return False, (
            f"the generated configuration differs from the baseline's "
            f"({realization.name} vs {baseline_ulid}/{baseline.name}); a changed "
            "configuration needs a new baseline"
        )
    return True, None


def resolve_tolerances(
    entry: BaselineComparison, *, atol: float | None, rtol: float | None
) -> tuple[float, float]:
    """The tolerances a comparison runs under: a session override (the
    `--baseline-atol` / `--baseline-rtol` options, the `ASSAY_BASELINE_ATOL`
    / `ASSAY_BASELINE_RTOL` settings) applies to every entry; `None` leaves
    the entry's own value. 0 is a value (bit-for-bit), not "unset"."""
    return (
        entry.atol if atol is None else atol,
        entry.rtol if rtol is None else rtol,
    )


def compare_with_baseline(
    combo_dir: Path,
    baseline_dir: Path,
    atol: float,
    run_id: str,
    application: str,
    suite: str,
    combo: str,
    combo_id: str,
    baseline_ulid: str,
    ignore_global_attributes: Sequence[str] = (),
    app: Application | None = None,
    rtol: float = 0.0,
) -> BaselineComparisonResult:
    """Compare every NetCDF of a combination against its baseline, and —
    with `app` — the combination's generated configuration against the
    one the baseline directory carries (the adapter normalises run paths):
    a baseline is a claim about the output of a configuration, so a
    changed configuration fails even when the data is identical, and a
    baseline published without its configuration cannot pass.
    `ignore_global_attributes`: the adapter's per-run stamps (creation
    time, history) — required present on both sides, their values not
    compared. `atol`/`rtol`: the data tolerances (see the module docstring)."""
    logger.info(
        "comparing combo %s against baseline %s (atol=%s, rtol=%s)",
        combo,
        baseline_ulid,
        atol,
        rtol,
    )
    real_names = {path.name for path in combo_dir.glob("*.nc")}
    base_names = {path.name for path in baseline_dir.glob("*.nc")}
    file_names_match = real_names == base_names
    if not file_names_match:
        logger.error(
            "file sets differ for combo %s: missing %s, unexpected %s",
            combo,
            sorted(base_names - real_names),
            sorted(real_names - base_names),
        )

    files = [
        _compare_file(
            combo_dir / name, baseline_dir / name, atol, rtol, ignore_global_attributes
        )
        for name in sorted(real_names & base_names)
    ]
    config_match, config_detail = (
        _compare_configuration(app, combo_dir, combo_id, baseline_dir, baseline_ulid)
        if app is not None
        else (True, None)
    )
    if not config_match:
        logger.error("configuration differs for combo %s: %s", combo, config_detail)
    passed = config_match and file_names_match and all(file.passed for file in files)
    result = BaselineComparisonResult(
        run_id=run_id,
        application=application,
        suite=suite,
        combo=combo,
        combo_id=combo_id,
        baseline_ulid=baseline_ulid,
        atol=atol,
        rtol=rtol,
        file_names_match=file_names_match,
        config_match=config_match,
        config_detail=config_detail,
        files=files,
        passed=passed,
    )
    if passed:
        logger.info("comparison passed for combo %s", combo)
    else:
        logger.error(
            "comparison FAILED for combo %s: %s", combo, result.failure_summary()
        )
    return result


def _statistic_cells(variable: VariableComparison) -> dict[str, object]:
    return {
        column: getattr(variable, column)
        for column in COMPARISON_CONVENTIONS.statistic_columns
    }


def write_comparison_csv(
    result: BaselineComparisonResult, csv_path: Path
) -> pd.DataFrame:
    """Flatten one combination's comparison result to CSV: one row per
    (file, variable), replacing the former YAML artifact."""
    rows = []
    for file in result.files:
        for variable in file.variables:
            rows.append(
                {
                    "run_id": result.run_id,
                    "application": result.application,
                    "suite": result.suite,
                    "combo_id": result.combo_id,
                    "combo": result.combo,
                    "baseline_ulid": result.baseline_ulid,
                    "atol": result.atol,
                    "rtol": result.rtol,
                    "config_match": result.config_match,
                    "file": file.file,
                    "file_names_match": result.file_names_match,
                    "format_match": file.format_match,
                    "dimensions_match": file.dimensions_match,
                    "variables_match": file.variables_match,
                    "global_attributes_match": file.global_attributes_match,
                    "variable": variable.name,
                    **_statistic_cells(variable),
                    "passed": result.passed,
                }
            )
    frame = pd.DataFrame(rows, columns=COMPARISON_CONVENTIONS.comparison_columns)
    frame.to_csv(csv_path, index=False)
    logger.info("wrote %s comparison row(s) to %s", len(frame), csv_path)
    return frame


def concatenate_comparison_csvs(csv_paths: list[Path], out_path: Path) -> pd.DataFrame:
    """Concatenate per-combo comparison CSVs into the suite-level record."""
    combined = pd.concat([pd.read_csv(path) for path in csv_paths], ignore_index=True)
    combined.to_csv(out_path, index=False)
    logger.info(
        "concatenated %s comparison csv file(s) (%s rows) to %s",
        len(csv_paths),
        len(combined),
        out_path,
    )
    return combined


# ── a weather-model run directory against rt.sh's baseline directory ────────


class MemberComparison(StrictModel):
    """One member of rt.sh's LIST_FILES, compared."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    member: str = Field(
        description="The path relative to both directories (RESTART/... included)"
    )
    kind: Literal["netcdf", "bytes"] = Field(
        description="netcdf when the extension starts with nc (rt.sh's rule), else bytes (rt.sh's cmp)"
    )
    status: Literal["compared", "missing_run", "missing_baseline", "error"] = Field(
        description="Whether both sides were there and could be read"
    )
    byte_identical: bool | None = Field(
        None,
        description="A byte member's cmp outcome; None for NetCDF or when not compared",
    )
    file: FileComparison | None = Field(
        None, description="A NetCDF member's comparison; None otherwise"
    )
    rt_verdict: str | None = Field(
        None,
        description="rt.sh's own verdict for the member (OK, NOT IDENTICAL, ...) from the rt_ log; None when not read",
    )
    detail: str | None = Field(
        None, description="Why it was not compared, or `byte comparison only`"
    )

    @property
    def passed(self) -> bool:
        if self.status != "compared":
            return False
        if self.file is not None:
            return bool(self.file.rt_parity_passed)
        return bool(self.byte_identical)

    @property
    def within_tolerance(self) -> bool | None:
        return None if self.file is None else self.file.within_tolerance

    @property
    def parity(self) -> bool | None:
        if self.rt_verdict is None:
            return None
        return (self.rt_verdict == "OK") == self.passed


class MemberMetadataChange(StrictModel):
    """A metadata change, with the member it is in."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    member: str = Field(description="The member the change is in")
    variable: str = Field(
        description=f"The variable, or {COMPARISON_CONVENTIONS.global_variable} for the file"
    )
    check: str = Field(description="format, dimensions, dtype, or attribute:<name>")
    run_value: str = Field(description="The run's value")
    baseline_value: str = Field(description="The baseline's value")


class DirectoryComparison(StrictModel):
    """A run directory against a baseline directory, member by member."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_dir: Path = Field(description="The run directory (rt.sh's RUNDIR)")
    baseline_dir: Path = Field(
        description="The baseline directory rt.sh compared against"
    )
    baseline_dir_exists: bool = Field(
        description="Whether the baseline directory exists; nothing is compared when it does not"
    )
    atol: float = Field(description="The looser check's absolute tolerance (0: none)")
    rtol: float = Field(description="The looser check's relative tolerance (0: none)")
    rules: NccmpRules = Field(description="The nccmp rules the verdict follows")
    members: list[MemberComparison] = Field(
        description="One entry per member, in the order given"
    )

    @property
    def passed(self) -> bool:
        return self.baseline_dir_exists and all(m.passed for m in self.members)

    def metadata_changes(self) -> list[MemberMetadataChange]:
        """Every member's metadata changes, in member order."""
        return [
            MemberMetadataChange(member=m.member, **change.model_dump())
            for m in self.members
            if m.file is not None
            for change in m.file.metadata_changes
        ]


def _is_netcdf(member: str) -> bool:
    # rt.sh: [[ ${i##*.} == nc* ]], the text after the last dot (the whole
    # name when there is none).
    return member.rsplit(".", 1)[-1].startswith("nc")


def _compare_member(
    run_dir: Path,
    baseline_dir: Path,
    member: str,
    rules: NccmpRules,
    tolerance: tuple[float, float] | None,
) -> MemberComparison:
    kind: Literal["netcdf", "bytes"] = "netcdf" if _is_netcdf(member) else "bytes"
    relative = PurePosixPath(member)
    if not member or relative.is_absolute() or ".." in relative.parts:
        return MemberComparison(
            member=member,
            kind=kind,
            status="error",
            detail=f"{member!r} is not a relative path inside the run and baseline directories",
        )
    run_path, base_path = run_dir / member, baseline_dir / member
    if not run_path.is_file():
        return MemberComparison(member=member, kind=kind, status="missing_run")
    if not base_path.is_file():
        return MemberComparison(member=member, kind=kind, status="missing_baseline")
    try:
        if kind == "bytes":
            return MemberComparison(
                member=member,
                kind=kind,
                status="compared",
                byte_identical=filecmp.cmp(run_path, base_path, shallow=False),
                detail="byte comparison only",
            )
        file = _compare_file(
            run_path, base_path, 0.0, 0.0, rules=rules, tolerance=tolerance
        )
    except (OSError, ValueError, RuntimeError) as exc:
        logger.error("cannot compare %s: %s", member, exc)
        return MemberComparison(
            member=member, kind=kind, status="error", detail=str(exc)
        )
    return MemberComparison(member=member, kind=kind, status="compared", file=file)


def compare_directories(
    run_dir: Path,
    baseline_dir: Path,
    members: Sequence[str],
    rules: NccmpRules,
    *,
    atol: float = 0.0,
    rtol: float = 0.0,
) -> DirectoryComparison:
    """Each member of `run_dir` against the same path in `baseline_dir`, as
    rt.sh does: NetCDF by the nccmp `rules` at zero tolerance (plus a looser
    within_tolerance check when atol or rtol is non-zero), anything else
    byte for byte. Never raises for data reasons: a missing side, a
    missing baseline directory or an unreadable file is in the result."""
    tolerance = None if atol == 0.0 and rtol == 0.0 else (atol, rtol)
    exists = baseline_dir.is_dir()
    compared = (
        [_compare_member(run_dir, baseline_dir, m, rules, tolerance) for m in members]
        if exists
        else []
    )
    result = DirectoryComparison(
        run_dir=run_dir,
        baseline_dir=baseline_dir,
        baseline_dir_exists=exists,
        atol=atol,
        rtol=rtol,
        rules=rules,
        members=compared,
    )
    logger.info(
        "compared %s against %s: %s",
        run_dir,
        baseline_dir,
        "passed" if result.passed else "FAILED",
    )
    return result


def write_directory_comparison_csv(
    result: DirectoryComparison,
    test: str,
    baseline_kind: str,
    csv_path: Path,
    plotted: Collection[tuple[str, str]] = (),
) -> pd.DataFrame:
    """One row per (member, variable), and one per member with no variables
    (byte and missing members) with empty statistic cells. `plotted`: the
    (member, variable) pairs a bias plot was made for."""
    rows: list[dict[str, object]] = []
    for member in result.members:
        common: dict[str, object] = {
            "test": test,
            "baseline_dir": str(result.baseline_dir),
            "baseline_kind": baseline_kind,
            "member": member.member,
            "kind": member.kind,
            "status": member.status,
            "rt_verdict": member.rt_verdict,
            "parity": member.parity,
            "byte_identical": member.byte_identical,
            "passed": member.passed,
        }
        file = member.file
        if file is not None:
            common |= {
                "format_match": file.format_match,
                "dimensions_match": file.dimensions_match,
                "variables_match": file.variables_match,
                "global_attributes_match": file.global_attributes_match,
            }
        variables = [] if file is None else file.variables
        if not variables:
            rows.append(common | {"plotted": False})
        for variable in variables:
            rows.append(
                common
                | _statistic_cells(variable)
                | {
                    "variable": variable.name,
                    "baseline_abs_max": variable.baseline_abs_max,
                    "within_tolerance": variable.within_tolerance,
                    "plotted": (member.member, variable.name) in plotted,
                }
            )
    frame = pd.DataFrame(rows, columns=COMPARISON_CONVENTIONS.directory_columns)
    frame.to_csv(csv_path, index=False)
    logger.info("wrote %s directory comparison row(s) to %s", len(frame), csv_path)
    return frame


def write_metadata_changes_csv(
    result: DirectoryComparison, test: str, csv_path: Path
) -> pd.DataFrame:
    """Every metadata change of the comparison, one row each."""
    rows = [
        {"test": test, **change.model_dump()} for change in result.metadata_changes()
    ]
    frame = pd.DataFrame(rows, columns=COMPARISON_CONVENTIONS.metadata_columns)
    frame.to_csv(csv_path, index=False)
    logger.info("wrote %s metadata change(s) to %s", len(frame), csv_path)
    return frame
