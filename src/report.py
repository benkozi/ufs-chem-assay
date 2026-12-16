"""test-report.csv: one row per executed combo-parameterized test.

The integration conftest collects outcomes via a pytest_runtest_makereport
hookwrapper and writes the CSV at session end; the row model, the outcome
precedence, and the artifact writing live here so they are testable without
a pytest session.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import pandas as pd
from pydantic import ConfigDict, Field

from logs import get_logger
from models.base import StrictModel


class ReportConventions(StrictModel):
    """How the test report merges and lays out results."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    result_precedence: dict[str, int] = Field(
        {"passed": 0, "skipped": 1, "failed": 2},
        description=(
            "Which result wins when one test reports several: failed over skipped over"
            " passed"
        ),
    )
    report_columns: list[str] = Field(
        ["pytest_name", "application", "suite", "combo_id", "combo", "result"],
        description="The test report's columns, in order",
    )


REPORT_CONVENTIONS = ReportConventions()


logger = get_logger("report")

TestResult = Literal["passed", "failed", "skipped"]


class TestReportRow(StrictModel):
    """One combo-parameterized test's final outcome."""

    __test__ = False  # a model, not a pytest class

    pytest_name: str = Field(
        description="Test name including the combo parameter id, e.g. test_driver_execution[MACCITY.map-consd]"
    )
    application: str = Field(
        description="Registry name of the application the session ran"
    )
    suite: str = Field(
        description="Unique name of the suite the combination belongs to"
    )
    combo_id: str = Field(
        description="Runtime ULID of the combination (joins combos.csv and the combo directory within this run)"
    )
    combo: str = Field(description="Canonical combination name")
    result: TestResult = Field(
        description="Final test outcome across its setup/call/teardown phases"
    )


def worst_result(current: TestResult, new: TestResult) -> TestResult:
    """Combine a test's phase outcomes into one result: failed > skipped >
    passed (a setup skip or a teardown failure wins over a passing call)."""
    return (
        new
        if REPORT_CONVENTIONS.result_precedence[new]
        > REPORT_CONVENTIONS.result_precedence[current]
        else current
    )


def write_test_report_csv(rows: list[TestReportRow], csv_path: Path) -> pd.DataFrame:
    """Write the session's test report: one row per combo-parameterized test,
    in execution order."""
    frame = pd.DataFrame(
        [row.model_dump() for row in rows], columns=REPORT_CONVENTIONS.report_columns
    )
    frame.to_csv(csv_path, index=False)
    logger.info("wrote %s test-report row(s) to %s", len(frame), csv_path)
    return frame
