"""The per-test comparison entries and the comparison upload of a test
run's `wm-artifacts/wm-summary.yaml`, apart from the evaluator so `report`
can read them without importing it (they depend on nothing but the
models)."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import Field, ValidationError

from logs import get_logger
from models.base import StrictModel

logger = get_logger("wm_eval")

WM_SUMMARY = Path("wm-artifacts") / "wm-summary.yaml"
# Bias plots of a weather-model test run, in its directory: uploaded with
# the comparison output, never carried in a transfer payload.
WM_PLOTS_DIRNAME = "wm-plots"


class WmTopVariable(StrictModel):
    """One of a differing member's largest differences."""

    variable: str = Field(description="The variable's name")
    max_abs_diff: float | None = Field(
        description="Its maximum absolute difference; None when shapes or dtypes prevented one"
    )


class WmMemberDifference(StrictModel):
    """A member the harness's comparison did not pass."""

    member: str = Field(description="The member, relative to the run directory")
    status: Literal["compared", "missing_run", "missing_baseline", "error"] = Field(
        description="Whether both sides were there and could be read"
    )
    rt_verdict: str | None = Field(
        default=None, description="rt.sh's own verdict for it; None when not logged"
    )
    top_variables: list[WmTopVariable] = Field(
        default_factory=list,
        description="The differing variables, largest max_abs_diff first, at most report_top_variables",
    )


class WmUploadSummary(StrictModel):
    """The test run's comparison output, one zip, uploaded to its own path
    in the output store: <store>/runs/<graph run id>/tests/.../<test run
    id>/comparison.zip."""

    status: Literal["uploaded", "dry_run", "refused", "failed"] = Field(
        description=(
            "uploaded; dry_run (planned, nothing moved); refused (the key "
            "already exists); failed (see detail)"
        )
    )
    destination: str | None = Field(
        default=None, description="The zip's key; None when unknown"
    )
    files: int = Field(
        default=0,
        description="Files in the zip: the compared tests' CSVs, nccmp logs and plots",
    )
    detail: str | None = Field(
        default=None, description="Why it was refused or failed; None otherwise"
    )


class WmTestComparisonSummary(StrictModel):
    """One test's comparison against rt.sh's baseline directory, as
    `wm-summary.yaml` and `report` carry it."""

    test: str = Field(description="The test as rt.sh names it (<run name>_<compiler>)")
    status: Literal["compared", "skipped", "error"] = Field(
        description="compared; skipped (nothing to compare, see reason); error (see reason)"
    )
    reason: str | None = Field(
        default=None, description="Why it was skipped or failed; None when compared"
    )
    baseline_dir: str | None = Field(
        default=None, description="The directory compared against"
    )
    baseline_kind: Literal["rtpwd", "new_baseline", "override"] | None = Field(
        default=None,
        description="rt.sh's name for it, or override (comparison.baseline_dir)",
    )
    rtpwd_source: Literal["default", "test_env"] | None = Field(
        default=None,
        description="For rtpwd: rt.sh's staged default or test_env's RTPWD",
    )
    bl_date: str | None = Field(
        default=None, description="For the default rtpwd: its BL_DATE"
    )
    rt_baseline_dir: str | None = Field(
        default=None,
        description="The directory rt.sh's log names; differs from baseline_dir for an override",
    )
    passed: bool | None = Field(
        default=None,
        description="The harness's verdict by rt.sh's nccmp rules at zero tolerance; None when not compared",
    )
    within_tolerance: bool | None = Field(
        default=None,
        description="Every member within comparison.atol/rtol; None at zero tolerance or when not compared",
    )
    members_compared: int = Field(
        default=0, description="How many LIST_FILES members were looked at"
    )
    members_differing: list[WmMemberDifference] = Field(
        default_factory=list,
        description="The members that did not pass, in LIST_FILES order",
    )
    parity_mismatches: list[str] = Field(
        default_factory=list,
        description="Members where the harness's verdict and rt.sh's disagree",
    )
    metadata_changes: int = Field(
        default=0,
        description="Format, dimension, dtype and attribute changes, which rt.sh does not judge",
    )
    metadata_examples: list[str] = Field(
        default_factory=list,
        description="The first few metadata changes, as `<member>: <variable> <check> '<baseline>' -> '<run>'`",
    )
    csv: str | None = Field(
        default=None,
        description="baseline-comparison.csv, relative to the test run directory",
    )
    metadata_csv: str | None = Field(
        default=None,
        description="metadata-changes.csv, relative to the test run directory",
    )
    nccmp_logs: list[str] = Field(
        default_factory=list,
        description="rt.sh's <member>_nccmp.log files staged, relative to the test run directory",
    )
    plots: list[str] = Field(
        default_factory=list,
        description="Bias plots made (comparison.plot: differing), relative to the test run directory",
    )


def _summary(run_dir: Path) -> dict[str, object]:
    path = run_dir / WM_SUMMARY
    raw = yaml.safe_load(path.read_text()) if path.is_file() else None
    return raw if isinstance(raw, dict) else {}


def read_comparisons(run_dir: Path) -> list[WmTestComparisonSummary]:
    """The test run's comparison entries; empty without a summary, or with
    one that has none or cannot be read (logged)."""
    entries = _summary(run_dir).get("tests_comparison", [])
    try:
        if not isinstance(entries, list):
            raise ValueError(f"a list is expected, not {type(entries).__name__}")
        return [WmTestComparisonSummary.model_validate(entry) for entry in entries]
    except ValueError as exc:  # a ValidationError too
        logger.warning(
            "%s: cannot read tests_comparison: %s", run_dir / WM_SUMMARY, exc
        )
        return []


def read_comparison_upload(run_dir: Path) -> WmUploadSummary | None:
    """The test run's comparison upload; None without one, or when it
    cannot be read (logged)."""
    raw = _summary(run_dir).get("comparison_upload")
    if raw is None:
        return None
    try:
        return WmUploadSummary.model_validate(raw)
    except ValidationError as exc:
        logger.warning(
            "%s: cannot read comparison_upload: %s", run_dir / WM_SUMMARY, exc
        )
        return None
