"""Descriptive statistics for NetCDF output.

Modeled on the stats portions of cece-data-viewer/app/analysis.py: nan-aware
per-variable reductions built as dask graphs and gathered into a single
dask.compute call (executed on the active distributed client).
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import TypedDict, cast

import dask.array as dsa
import numpy as np
import pandas as pd
import xarray as xr
from dask.base import compute
from pydantic import BaseModel, ConfigDict, Field

from logs import get_logger
from models.base import StrictModel


class AnalysisConventions(StrictModel):
    """The shape of the per-variable statistics."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    stats_per_variable: int = Field(
        8,
        description=(
            "How many statistics each variable gets: count, sum, mean, std, min, max, "
            "median"
        ),
    )


ANALYSIS_CONVENTIONS = AnalysisConventions()


logger = get_logger("analysis")


class RunContext(BaseModel):
    """Run-level identity stamped into every stats row. Extend here (not the
    compute_file_stats signature) when future identity columns arrive."""

    model_config = ConfigDict(frozen=True)

    run_id: str  # session ULID
    application: str  # registry name of the application the session runs
    suite: str  # unique suite name (SuiteConfig.name)


class VariableStats(BaseModel):
    """Descriptive statistics for one data variable of one NetCDF file, all
    values flattened (a lev dimension, when present, is flattened too).

    The timestamp columns carry the file's time coordinate (first value) —
    what the data claims, not what the filename says — split into parts down
    to seconds for easy time summaries; null when the file has no datetime
    time coordinate."""

    model_config = ConfigDict(frozen=True)

    run_id: str  # session ULID; differentiates runs when CSVs accumulate
    application: str  # which application produced this row
    suite: str  # which suite produced this row
    combo_id: str  # content hash of the combination; stable across runs
    combo: str  # human-readable canonical combination string
    file: str  # NetCDF filename, not path
    time: str | None  # ISO-8601
    year: int | None
    month: int | None
    day: int | None
    hour: int | None
    minute: int | None
    second: int | None
    variable: str
    count: int
    sum: float
    mean: float
    std: float
    min: float
    min_positive: (
        float | None
    )  # smallest value > 0; None when the field has none (the log floor's input)
    max: float
    median: float


def _file_time(ds: xr.Dataset) -> datetime | None:
    """First value of the dataset's time coordinate, if present and datetime."""
    if "time" not in ds.coords or ds["time"].size == 0:
        return None
    value = np.asarray(ds["time"].values).ravel()[0]
    if not np.issubdtype(np.asarray(value).dtype, np.datetime64):
        return None
    return pd.Timestamp(cast(np.datetime64, value)).to_pydatetime()


class _TimeFields(TypedDict):
    """Timestamp columns of VariableStats, as **kwargs for its construction."""

    time: str | None
    year: int | None
    month: int | None
    day: int | None
    hour: int | None
    minute: int | None
    second: int | None


def _time_fields(when: datetime | None) -> _TimeFields:
    if when is None:
        return {
            "time": None,
            "year": None,
            "month": None,
            "day": None,
            "hour": None,
            "minute": None,
            "second": None,
        }
    return {
        "time": when.isoformat(),
        "year": when.year,
        "month": when.month,
        "day": when.day,
        "hour": when.hour,
        "minute": when.minute,
        "second": when.second,
    }


def spatial_variables(ds: xr.Dataset) -> list[str]:
    """The data variables that are spatial or UGRID point fields — numeric
    data variables carrying either `(lat, lon)` or UGRID `node` dimensions —
    in file order. Anything else (CF cell bounds, scalar mesh topology
    variables, or string metadata columns) is skipped."""
    fields: list[str] = []
    for name, var in ds.data_vars.items():
        dims = set(var.dims)
        if np.issubdtype(var.dtype, np.number) and (
            {"lat", "lon"} <= dims or "node" in dims
        ):
            fields.append(str(name))
        else:
            logger.debug("skipping non-spatial variable %s %s", name, tuple(dims))
    return fields


def compute_file_stats(
    nc_path: Path, combo: str, combo_id: str, run: RunContext
) -> list[VariableStats]:
    """Nan-aware descriptive stats for every spatial field in one NetCDF file."""
    with xr.open_dataset(nc_path, chunks="auto", engine="netcdf4") as ds:
        time_fields = _time_fields(_file_time(ds))
        deferred: list[object] = []
        names: list[str] = []
        for name in spatial_variables(ds):
            flat = dsa.asarray(ds[str(name)].data).ravel().astype(float)
            deferred.extend(
                [
                    dsa.sum(~dsa.isnan(flat)),
                    dsa.nansum(flat),
                    dsa.nanmean(flat),
                    dsa.nanstd(flat),
                    dsa.nanmin(flat),
                    dsa.nanmin(dsa.where(flat > 0, flat, np.nan)),
                    dsa.nanmax(flat),
                    dsa.nanmedian(flat, axis=0),
                ]
            )
            names.append(str(name))
        computed = compute(*deferred)

    stats = []
    for index, name in enumerate(names):
        count, total, mean, std, minimum, min_positive, maximum, median = computed[
            index * ANALYSIS_CONVENTIONS.stats_per_variable : (index + 1)
            * ANALYSIS_CONVENTIONS.stats_per_variable
        ]
        stats.append(
            VariableStats(
                run_id=run.run_id,
                application=run.application,
                suite=run.suite,
                combo_id=combo_id,
                combo=combo,
                file=nc_path.name,
                **time_fields,
                variable=name,
                count=int(count),
                sum=float(total),
                mean=float(mean),
                std=float(std),
                min=float(minimum),
                min_positive=(
                    None if np.isnan(float(min_positive)) else float(min_positive)
                ),
                max=float(maximum),
                median=float(median),
            )
        )
        logger.info(
            "computed stats for %s:%s (count=%s mean=%.6g)",
            nc_path.name,
            name,
            int(count),
            float(mean),
        )
    return stats


def write_combo_stats_csv(stats: list[VariableStats], csv_path: Path) -> pd.DataFrame:
    """Write one combination's stats (all its NetCDF files) to a single CSV."""
    frame = pd.DataFrame(
        [entry.model_dump() for entry in stats],
        columns=list(VariableStats.model_fields),
    )
    frame.to_csv(csv_path, index=False)
    logger.info("wrote %s stats row(s) to %s", len(frame), csv_path)
    return frame


def concatenate_stats_csvs(csv_paths: list[Path], out_path: Path) -> pd.DataFrame:
    """Concatenate per-combo stats CSVs into the suite-level CSV."""
    combined = pd.concat([pd.read_csv(path) for path in csv_paths], ignore_index=True)
    combined.to_csv(out_path, index=False)
    logger.info(
        "concatenated %s csv file(s) (%s rows) to %s",
        len(csv_paths),
        len(combined),
        out_path,
    )
    return combined
