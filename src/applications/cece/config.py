from __future__ import annotations

from enum import StrEnum, unique
from pathlib import Path
from typing import Any, Self

import yaml
from pydantic import Field, model_validator

from applications.driver_config import DriverConfig
from models.base import StrictModel
from models.strict_yaml import StrictBoolLoader

# ── Enums ────────────────────────────────────────────────────────────────────


@unique
class Operation(StrEnum):
    add = "add"
    replace = "replace"  # type: ignore[assignment]  # shadows str.replace


@unique
class Taxmode(StrEnum):
    cycle = "cycle"
    extend = "extend"


@unique
class Tintalgo(StrEnum):
    linear = "linear"
    nearest = "nearest"


# Canonical regridder values only (the driver also accepts aliases, e.g.
# "bilin"). The regridder has no unknown-value error branch — anything else
# silently regrids with the default method — so no other values may live here.
@unique
class Mapalgo(StrEnum):
    consd = "consd"
    bilinear = "bilinear"
    passthrough = "passthrough"
    nn = "nn"
    cubic = "cubic"
    conss = "conss"


# A pure label: the driver passes category through without ever reading it,
# so execution is identical for every value. "undefined" exists for suites
# that need a category dimension without meaning (e.g. pinned instead of
# swept in the exhaustive run-only suite).
@unique
class Category(StrEnum):
    anthropogenic = "anthropogenic"
    biomass_burning = "biomass_burning"
    transportation = "transportation"
    energy = "energy"
    natural = "natural"
    biogenic = "biogenic"
    undefined = "undefined"


# Lowercase, exactly as the driver's parser matches them (its uppercase
# validator whitelist checks a schema that doesn't exist in this config and
# never fires). Unknown strings — including uppercase — silently run as single.
@unique
class VdistMethod(StrEnum):
    single = "single"
    range = "range"
    pressure = "pressure"
    height = "height"
    pbl = "pbl"


# How a stream's file records are addressed, as the driver validates them
# (case-insensitively; canonical lowercase only here, and not its `step`
# alias). hourly/weekly are profiles selected by hour-of-day / day-of-week
# and ignore the year fields; series/daily/monthly decode the file's time
# axis (daily/monthly fall back to arithmetic when it cannot be decoded);
# stepwise walks record indices and ignores time. Absent means series.
@unique
class Cadence(StrEnum):
    hourly = "hourly"
    daily = "daily"
    weekly = "weekly"
    monthly = "monthly"
    series = "series"
    stepwise = "stepwise"


# Where a decoded time coordinate sits in the interval its record describes;
# the driver validates these four (case-insensitively), canonical lowercase.
@unique
class TimeLabel(StrEnum):
    auto = "auto"
    start = "start"
    center = "center"  # type: ignore[assignment]  # shadows str.center
    end = "end"


# AMIO data-model selection per stream; unknown values warn and silently fall
# back to auto, so only the canonical (lowercase) values may live here.
@unique
class DataModel(StrEnum):
    classic = "classic"
    enhanced = "enhanced"
    auto = "auto"


# ── Sub-models ────────────────────────────────────────────────────────────────


class Grid(StrictModel):
    # A pattern, not an enum: named grids are parameterized (family x any
    # positive integer). Only families F and R are accepted — the axis
    # registry also knows O, N, and NOAA grid<num> names, but main.cpp
    # rejects those as structured CECE target grids.
    grid_name: str | None = Field(
        None,
        pattern=r"^[FR][1-9][0-9]*$",
        description=(
            "Named target grid (family F or R + resolution number, e.g. F360 -> "
            "nx=4N, ny=2N); alternative to explicit nx/ny"
        ),
    )
    nx: int | None = Field(None, description="Number of longitude grid cells")
    ny: int | None = Field(None, description="Number of latitude grid cells")
    nz: int | None = Field(
        None,
        ge=1,
        description=(
            "Number of vertical levels (every export field spans 1:nz); None "
            "means the driver default (1)"
        ),
    )
    lon_min: float = Field(description="Western boundary of the domain (degrees east)")
    lon_max: float = Field(description="Eastern boundary of the domain (degrees east)")
    lat_min: float = Field(
        description="Southern boundary of the domain (degrees north)"
    )
    lat_max: float = Field(
        description="Northern boundary of the domain (degrees north)"
    )

    @model_validator(mode="after")
    def _named_or_dimensioned(self) -> Grid:
        # Matches the intended driver contract (its silent 4x4 fallback for
        # neither-given is a known driver bug with a fix in flight). Both
        # given is legal: the driver validates the dimensions against the
        # name at startup. The F/R arithmetic stays the driver's job.
        if self.grid_name is None and (self.nx is None or self.ny is None):
            raise ValueError(
                "grid requires either grid_name or both nx and ny; a config "
                "with neither would silently run the driver's 4x4 default grid"
            )
        return self


class Driver(StrictModel):
    start_time: str = Field(description="Simulation start time (ISO-8601)")
    end_time: str = Field(description="Simulation end time (ISO-8601)")
    timestep_seconds: int = Field(description="Model timestep in seconds")
    log_file: str | None = Field(
        None,
        description=(
            "Path the driver tees its run output to (in addition to the "
            "console); relative paths resolve against the container cwd. "
            "Generated combo configs always point this into the combo's "
            "output directory."
        ),
    )
    amio_worker_threads: int | None = Field(
        None,
        ge=1,
        description=(
            "AMIO worker-pool size for async I/O; None means the driver "
            "default (1). Values < 1 are rejected here — the driver would "
            "silently correct them to 1."
        ),
    )
    # The three driver-level AMIO input knobs the driver reads (it rejects
    # values < 1 for each, as the model does). Deliberately absent:
    # amio_read_timeout_s and amio_staging_timeout_ms — CECE develop reads
    # neither at the driver level (its AMIO manifest hard-codes 120 s and
    # 30000 ms; amio_staging_timeout_ms is an `output:` key), so a config
    # carrying them would document settings with no effect. Revisited at
    # pull-request time (design/feat/20261019-1447-global-anthro-use-case).
    amio_staging_buffer_count: int | None = Field(
        None,
        ge=1,
        description=(
            "AMIO input staging buffers per stream read; None means the driver "
            "default (8)"
        ),
    )
    amio_staging_buffer_capacity_bytes: int | None = Field(
        None,
        ge=1,
        description=(
            "Minimum bytes per AMIO input staging buffer; None means the driver "
            "default (33554432, 32 MiB)"
        ),
    )
    amio_prefetch_depth: int | None = Field(
        None,
        ge=1,
        description=(
            "AMIO read look-ahead depth (in-flight slabs); None means the driver "
            "default (2)"
        ),
    )
    grid: Grid = Field(description="Spatial grid definition")


class Vdist(StrictModel):
    """Vertical distribution block nested under a species entry — the driver
    parses `vdist:` as a map (flat vdist_* keys are silently ignored by it)."""

    method: VdistMethod = Field(description="Vertical distribution method")
    layer_start: int | None = Field(
        None,
        description="First model-level index (0-based, inclusive); used by single and range",
    )
    layer_end: int | None = Field(
        None,
        description="Last model-level index (inclusive); used by range",
    )
    p_start: float | None = Field(
        None,
        description="Lower bound of the vertical injection layer (Pa); used by pressure",
    )
    p_end: float | None = Field(
        None,
        description="Upper bound of the vertical injection layer (Pa); used by pressure",
    )
    h_start: float | None = Field(
        None,
        description="Lower bound of the vertical injection layer (metres); used by height",
    )
    h_end: float | None = Field(
        None,
        description="Upper bound of the vertical injection layer (metres); used by height",
    )


class SpeciesEntry(StrictModel):
    field: str = Field(description="Name of the source field in the export state")
    operation: Operation = Field(
        description="How this entry combines with prior entries for the same species"
    )
    scale: float | None = Field(
        None, description="Multiplicative scale factor applied to the field"
    )
    category: Category | None = Field(None, description="Emission source category")
    hierarchy: int | None = Field(
        None,
        description="Priority level; higher values override lower when operation is 'replace'",
    )
    mask: str | None = Field(
        None,
        description="Name of the mask field (defined in meteorology) limiting where this entry applies",
    )
    diurnal_cycle: str | None = Field(
        None,
        description="Key into temporal_profiles for an hourly (24-element) scaling profile",
    )
    weekly_cycle: str | None = Field(
        None,
        description="Key into temporal_profiles for a day-of-week (7-element) scaling profile",
    )
    seasonal_cycle: str | None = Field(
        None,
        description="Key into temporal_profiles for a monthly (12-element) scaling profile",
    )
    scale_fields: list[str] | None = Field(
        None,
        description="Export-state fields used as additional multiplicative scaling (e.g. temperature, LAI)",
    )
    vdist: Vdist | None = Field(
        None,
        description="Vertical distribution of this entry's emissions across model levels",
    )


class StreamVariable(StrictModel):
    file: str = Field(description="Variable name in the source NetCDF file")
    model: str = Field(description="Corresponding field name in the export state")


class Stream(StrictModel):
    name: str = Field(description="Unique identifier for this data stream")
    file: Path = Field(
        description="Path to the source NetCDF file (glob patterns supported)"
    )
    yearFirst: int = Field(description="First year of data available in the file")
    yearLast: int = Field(description="Last year of data available in the file")
    yearAlign: int = Field(
        description="Simulation year to align the data to when cycling or extending"
    )
    taxmode: Taxmode = Field(
        description="Behaviour when the simulation time falls outside [yearFirst, yearLast]"
    )
    tintalgo: Tintalgo = Field(description="Temporal interpolation algorithm")
    mapalgo: Mapalgo = Field(description="Horizontal regridding algorithm")
    cadence: Cadence | None = Field(
        None,
        description=(
            "How the file's records are addressed: hourly/weekly profiles, "
            "series/daily/monthly on the decoded time axis, or stepwise record "
            "walking; None means the driver's series"
        ),
    )
    time_label: TimeLabel | None = Field(
        None,
        description=(
            "Where each time coordinate sits in the interval its record "
            "describes (auto, start, center, end); None means the driver's auto"
        ),
    )
    data_model: DataModel | None = Field(
        None,
        description=(
            "AMIO data model for reading this stream's file; None means the "
            "driver's auto behavior (enhanced, then classic fallback)"
        ),
    )
    refresh_interval_seconds: int | None = Field(
        None,
        description="How often to re-read the file during a run; None means read once at start",
    )
    variables: list[StreamVariable] = Field(
        description="Mapping from file variable names to export-state field names"
    )


class CeceData(StrictModel):
    streams: list[Stream] = Field(
        description="Ordered list of external data streams ingested by the stacking engine"
    )


class PhysicsScheme(StrictModel):
    name: str = Field(description="Registered name of the physics scheme")
    language: str | None = Field(
        None,
        description="Implementation language (e.g. 'cpp'); defaults to the engine's native language",
    )
    refresh_interval_seconds: int | None = Field(
        None,
        description="How often the scheme is re-evaluated during a timestep; None means once per timestep",
    )
    # Any deliberately: scheme options are an open driver surface (arbitrary
    # nested YAML passed through untouched) — the sanctioned exception to the
    # avoid-Any rule.
    options: dict[str, Any] | None = Field(
        None, description="Scheme-specific configuration options"
    )
    input_mapping: dict[str, str] | None = Field(
        None,
        description="Maps scheme input parameter names to export-state field names",
    )
    output_mapping: dict[str, str] | None = Field(
        None,
        description="Maps scheme output parameter names to export-state field names",
    )


class Diagnostics(StrictModel):
    output_interval_seconds: int = Field(
        description="How frequently diagnostic output is written, in seconds"
    )
    variables: list[str] = Field(
        default=[], description="Export-state fields to include in diagnostic output"
    )
    enabled: bool | None = Field(
        None,
        description="Whether diagnostic output is active; defaults to True when this section is present",
    )


class OutputField(StrictModel):
    """The map form of an output.fields entry: a field to write paired with
    its NetCDF attributes."""

    name: str = Field(description="Export field name to write")
    attributes: dict[str, str] | None = Field(
        None,
        description="NetCDF attributes (name -> value) for this field; fields without configured attributes get none",
    )


class Output(StrictModel):
    enabled: bool = Field(description="Whether NetCDF output is written")
    directory: str = Field(description="Directory where output files are written")
    filename_pattern: str = Field(
        description="Filename template; supports {YYYY}, {MM}, {DD}, {HH}, {mm}, {ss} tokens"
    )
    frequency_steps: int = Field(
        description="Number of timesteps between output writes"
    )
    fields: list[str | OutputField] = Field(
        description="Fields to write; a plain string is shorthand for a field with no configured attributes"
    )


# ── Top-level ─────────────────────────────────────────────────────────────────


class CeceConfig(DriverConfig):
    driver: Driver = Field(description="Simulation time and spatial grid settings")
    meteorology: dict[str, str] | None = Field(
        None,
        description="Maps logical meteorology variable names to export-state field names",
    )
    scale_factors: dict[str, str] | None = Field(
        None, description="Maps logical scale-factor names to export-state field names"
    )
    masks: dict[str, str] | None = Field(
        None, description="Maps logical mask names to export-state field names"
    )
    temporal_profiles: dict[str, list[float]] | None = Field(
        None,
        description="Named temporal scaling profiles (diurnal, weekly, seasonal) referenced by species entries",
    )
    species: dict[str, list[SpeciesEntry]] = Field(
        description="Per-species stacking instructions; keys are species names (e.g. 'co', 'nox')"
    )
    physics_schemes: list[PhysicsScheme] | None = Field(
        None, description="Physics schemes executed each timestep, in order"
    )
    cece_data: CeceData = Field(
        description="External data streams ingested by the stacking engine"
    )
    diagnostics: Diagnostics | None = Field(
        None, description="Diagnostic output configuration"
    )
    output: Output | None = Field(None, description="NetCDF output configuration")

    @classmethod
    def from_yaml(cls, path: Path) -> Self:
        with open(path) as f:
            return cls.model_validate(yaml.load(f, Loader=StrictBoolLoader))

    def to_yaml(self, path: Path) -> None:
        with open(path, "w") as f:
            yaml.dump(
                self.model_dump(exclude_none=True, mode="json"),
                f,
                default_flow_style=False,
                sort_keys=False,
            )
