"""The comparison output's upload (comparison.upload_evaluation): one zip
per test run, comparison.zip, at the run's own path in the output store
(<store>/runs/<graph run id>/tests/.../<test run id>/comparison.zip), its
members the compared tests' CSVs, nccmp logs and plots at the paths they
have under the root (the run zip's); never model output; refused when the
key exists; the dry run; failures recorded and never the run's verdict; and
the report line."""

from __future__ import annotations

import subprocess
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pytest_mock import MockerFixture

from applications.ufs_weather_model.summary import (
    WmTestComparisonSummary,
    WmUploadSummary,
)
from applications.ufs_weather_model.upload import staged_files
from apptests import evaluate, record_local
from cli.run_report import RunReport, render, summarize_tests
from s3_sync import S3SyncConfig, S3SyncResult
from tests.ufs_chem_assay.applications.wm_fixtures import (
    GRAPH_RUN,
    PROVENANCE,
    TEST,
    TEST_RUN,
    evaluate_run,
    wm_section,
    wm_tree,
)
from tests.ufs_chem_assay.run_configs import make_test_run

# The test run's directory under the root, as in the run zip.
RUN_PATH = f"runs/{GRAPH_RUN}/tests/ufs-weather-model/{TEST_RUN}"
MEMBERS = [
    f"{RUN_PATH}/wm-artifacts/{TEST}/baseline-comparison.csv",
    f"{RUN_PATH}/wm-artifacts/{TEST}/metadata-changes.csv",
    f"{RUN_PATH}/wm-artifacts/{TEST}/nccmp/RESTART/fv_core.res.tile1.nc_nccmp.log",
    f"{RUN_PATH}/wm-artifacts/{TEST}/nccmp/atmf000.nc_nccmp.log",
    f"{RUN_PATH}/wm-plots/{TEST}/atmf000.nc__so2.png",
]


@pytest.fixture(autouse=True)
def no_natural_earth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "cartopy.feature.NaturalEarthFeature.geometries", lambda _self: iter(())
    )


def _members(archive: Path) -> list[str]:
    with zipfile.ZipFile(archive) as opened:
        return sorted(opened.namelist())


def _upload(
    tmp_path: Path, *, dry_run: bool = False, **options: object
) -> tuple[int, WmUploadSummary | None]:
    checkout, run_dir, _r, _b = wm_tree(tmp_path)
    result = evaluate_run(
        checkout,
        run_dir,
        wm_section(**{"upload_evaluation": True, "plot": "differing", **options}),
        dry_run=dry_run,
    )
    return result.exit_status, result.summary.comparison_upload


# ── a directory store ───────────────────────────────────────────────────────


def test_the_comparison_output_goes_to_the_store_as_one_zip_at_the_runs_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    monkeypatch.setenv("ASSAY_OUTPUT_STORE", str(store))
    exit_status, upload = _upload(tmp_path)
    assert exit_status == 1  # rt.sh's verdict
    key = store / RUN_PATH / "comparison.zip"
    assert upload == WmUploadSummary(
        status="uploaded", destination=str(key), files=len(MEMBERS)
    )
    assert [
        p.relative_to(store).as_posix() for p in store.rglob("*") if p.is_file()
    ] == [f"{RUN_PATH}/comparison.zip"]
    assert _members(key) == MEMBERS
    # Text deflated, plots stored as they are.
    with zipfile.ZipFile(key) as opened:
        kinds = {
            i.filename.rsplit(".", 1)[-1]: i.compress_type for i in opened.infolist()
        }
    assert kinds == {
        "csv": zipfile.ZIP_DEFLATED,
        "log": zipfile.ZIP_DEFLATED,
        "png": zipfile.ZIP_STORED,
    }


def test_an_existing_key_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    monkeypatch.setenv("ASSAY_OUTPUT_STORE", str(store))
    key = store / RUN_PATH / "comparison.zip"
    key.parent.mkdir(parents=True)
    key.write_text("an earlier upload\n")
    _s, upload = _upload(tmp_path)
    assert upload is not None
    assert (upload.status, upload.files) == ("refused", len(MEMBERS))
    assert upload.detail == f"{key} already exists"
    assert key.read_text() == "an earlier upload\n"


def test_a_dry_run_plans_and_uploads_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    monkeypatch.setenv("ASSAY_OUTPUT_STORE", str(store))
    _s, upload = _upload(tmp_path, dry_run=True)
    assert upload is not None
    assert (upload.status, upload.files) == ("dry_run", len(MEMBERS))
    assert not store.exists()


def test_without_the_option_or_a_compared_test_nothing_is_uploaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ASSAY_OUTPUT_STORE", str(tmp_path / "store"))
    checkout, run_dir, _r, _b = wm_tree(tmp_path)
    result = evaluate_run(checkout, run_dir, wm_section())
    assert result.summary.comparison_upload is None
    # A skipped comparison has nothing to upload.
    result = evaluate_run(
        checkout, run_dir, wm_section(enabled=False, upload_evaluation=True)
    )
    (comparison,) = result.summary.tests_comparison
    assert (comparison.status, result.summary.comparison_upload) == ("skipped", None)
    assert not (tmp_path / "store").exists()


def test_an_unreadable_store_setting_is_a_failed_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ASSAY_OUTPUT_STORE", "s3://bucket-root-only")
    _s, upload = _upload(tmp_path, plot="off")
    assert upload is not None
    assert upload.status == "failed"
    assert upload.detail is not None
    assert "output_store must be an s3://bucket/prefix" in upload.detail


def test_only_comparison_output_is_ever_staged() -> None:
    comparison = WmTestComparisonSummary(
        test=TEST,
        status="compared",
        csv=f"wm-artifacts/{TEST}/baseline-comparison.csv",
        nccmp_logs=[f"wm-artifacts/{TEST}/nccmp/atmf000.nc_nccmp.log"],
        plots=[f"wm-plots/{TEST}/atmf000.nc", f"wm-plots/{TEST}/a.png"],
    )
    assert staged_files(comparison) == [
        f"wm-artifacts/{TEST}/baseline-comparison.csv",
        f"wm-artifacts/{TEST}/nccmp/atmf000.nc_nccmp.log",
        f"wm-plots/{TEST}/a.png",
    ]


# ── an S3 store ─────────────────────────────────────────────────────────────

_STORE = "s3://ufs-chem/assay-output"
_PREFIX = f"{_STORE}/{RUN_PATH}"


class _FakeS3:
    """sync() stand-in: the listing prints `existing`, an upload records
    which files it was given and the zip's members."""

    def __init__(self, existing: list[str], fail: bool = False) -> None:
        self.existing = existing
        self.fail = fail
        self.calls: list[S3SyncConfig] = []
        self.members: list[str] = []

    def __call__(self, config: S3SyncConfig) -> S3SyncResult:
        self.calls.append(config)
        if isinstance(config.source, str):  # the listing
            output = "".join(
                f"(dryrun) download: {key} to /tmp/x\n" for key in self.existing
            )
        else:
            if self.fail:
                raise subprocess.CalledProcessError(1, ["aws"], output="AccessDenied\n")
            self.members = _members(config.source / "comparison.zip")
            output = ""
        return S3SyncResult(
            argv=["aws"], returncode=0, output=output, dry_run=config.dry_run
        )


@pytest.fixture
def s3(monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture) -> _FakeS3:
    monkeypatch.setenv("ASSAY_OUTPUT_STORE", _STORE)
    mocker.patch("applications.ufs_weather_model.upload.check_reachable")
    fake = _FakeS3([])
    mocker.patch("transfer.s3.sync", side_effect=fake)
    mocker.patch("applications.ufs_weather_model.upload.sync", side_effect=fake)
    return fake


def test_an_s3_upload_lists_the_key_then_uploads_the_zip_alone(
    tmp_path: Path, s3: _FakeS3
) -> None:
    _s, upload = _upload(tmp_path)
    key = f"{_PREFIX}/comparison.zip"
    assert upload == WmUploadSummary(
        status="uploaded", destination=key, files=len(MEMBERS)
    )
    listing, upload_call = s3.calls
    assert (listing.source, listing.dry_run) == (_PREFIX, True)
    assert listing.include == ["comparison.zip"]
    assert (upload_call.destination, upload_call.dry_run) == (_PREFIX, False)
    assert (upload_call.exclude, upload_call.include) == (["*"], ["comparison.zip"])
    assert s3.members == MEMBERS


def test_an_s3_dry_run_lists_and_plans(tmp_path: Path, s3: _FakeS3) -> None:
    _s, upload = _upload(tmp_path, dry_run=True)
    assert upload is not None
    assert upload.status == "dry_run"
    assert [call.dry_run for call in s3.calls] == [True, True]


def test_an_existing_s3_key_is_refused(tmp_path: Path, s3: _FakeS3) -> None:
    # Another object under the run's prefix is not the zip: only the key is
    # checked.
    s3.existing = [f"{_PREFIX}/tests.yaml"]
    _s, upload = _upload(tmp_path / "a")
    assert upload is not None
    assert upload.status == "uploaded"
    s3.calls.clear()
    s3.existing = [f"{_PREFIX}/comparison.zip"]
    _s, upload = _upload(tmp_path / "b")
    assert upload is not None
    assert upload.status == "refused"
    assert upload.detail == f"{_PREFIX}/comparison.zip already exists"
    assert len(s3.calls) == 1


def test_s3_failures_are_recorded_and_never_the_verdict(
    tmp_path: Path, s3: _FakeS3, mocker: MockerFixture
) -> None:
    s3.fail = True
    exit_status, upload = _upload(tmp_path / "a")
    assert exit_status == 1
    assert upload is not None
    assert (upload.status, upload.detail) == (
        "failed",
        "aws s3 sync exited 1: AccessDenied",
    )
    mocker.patch(
        "applications.ufs_weather_model.upload.check_reachable",
        side_effect=ConnectionError("cannot reach ufs-chem.s3.amazonaws.com:443"),
    )
    _s, upload = _upload(tmp_path / "b")
    assert upload is not None
    assert (upload.status, upload.detail) == (
        "failed",
        "cannot reach ufs-chem.s3.amazonaws.com:443",
    )


# ── report ──────────────────────────────────────────────────────────────────


def test_report_prints_the_upload_once_for_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    monkeypatch.setenv("ASSAY_OUTPUT_STORE", str(store))
    checkout, run_dir, _r, _b = wm_tree(tmp_path)
    key = store / RUN_PATH / "comparison.zip"
    tests_root = tmp_path / "root" / "tests" / "ufs-weather-model"
    for expected in (
        f"uploaded -> {key} (4 file(s))",
        f"refused ({key} already exists)",
    ):
        evaluate_run(checkout, run_dir, wm_section(upload_evaluation=True))
        record_local(
            make_test_run(run_dir, TEST_RUN),
            application="ufs-weather-model",
            toolchain=None,
            provenance=PROVENANCE,
        )
        evaluate(run_dir, tests_root, exit_status=1)
        summary = summarize_tests(
            tests_root, run_dir=run_dir, application="ufs-weather-model"
        )
        text = "\n".join(
            render(
                RunReport(
                    root_dir=None,
                    generated_at=datetime(2026, 12, 11, tzinfo=UTC),
                    sessions=[],
                    tests=[summary],
                )
            )
        )
        assert text.count("comparison upload: ") == 1
        assert f"  comparison upload: {expected}" in text
