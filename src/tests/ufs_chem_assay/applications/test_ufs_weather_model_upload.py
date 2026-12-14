"""The comparison output's upload (comparison.upload_evaluation) to
<output store>/<test run id>/<test>/: what is staged (never model output),
refusal of an occupied destination, the dry run, failures recorded and never
the run's verdict, and the report line."""

from __future__ import annotations

import subprocess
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
    PROVENANCE,
    TEST,
    evaluate_one,
    wm_section,
    wm_tree,
)

RUN_ID = "01JFZ0000000000000000000AB"
STAGED = [
    "baseline-comparison.csv",
    "metadata-changes.csv",
    "nccmp/RESTART/fv_core.res.tile1.nc_nccmp.log",
    "nccmp/atmf000.nc_nccmp.log",
    "plots/atmf000.nc__so2.png",
]
from tests.ufs_chem_assay.run_configs import make_test_run


@pytest.fixture(autouse=True)
def no_natural_earth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "cartopy.feature.NaturalEarthFeature.geometries", lambda _self: iter(())
    )


def _files(directory: Path) -> list[str]:
    return sorted(
        p.relative_to(directory).as_posix() for p in directory.rglob("*") if p.is_file()
    )


def _upload(
    tmp_path: Path,
    *,
    run_id: str | None = RUN_ID,
    dry_run: bool = False,
    **options: object,
) -> tuple[int, WmUploadSummary | None]:
    checkout, tests_root, _r, _b = wm_tree(tmp_path)
    exit_status, comparison = evaluate_one(
        checkout,
        tests_root,
        wm_section(**{"upload_evaluation": True, "plot": "differing", **options}),
        run_id=run_id,
        dry_run=dry_run,
    )
    return exit_status, comparison.upload


# ── a directory store ───────────────────────────────────────────────────────


def test_the_comparison_output_goes_to_the_store_under_the_run_and_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    monkeypatch.setenv("ASSAY_OUTPUT_STORE", str(store))
    exit_status, upload = _upload(tmp_path)
    assert exit_status == 1  # rt.sh's verdict
    destination = store / RUN_ID / TEST
    assert upload == WmUploadSummary(
        status="uploaded", destination=str(destination), files=len(STAGED)
    )
    assert _files(destination) == STAGED
    assert not list(store.rglob("*.nc"))


def test_an_occupied_destination_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    monkeypatch.setenv("ASSAY_OUTPUT_STORE", str(store))
    (store / RUN_ID / TEST).mkdir(parents=True)
    (store / RUN_ID / TEST / "old.csv").write_text("x\n")
    _s, upload = _upload(tmp_path)
    assert upload is not None
    assert (upload.status, upload.files) == ("refused", 0)
    assert upload.detail == f"{store / RUN_ID / TEST} already holds 1 file(s)"
    assert _files(store / RUN_ID / TEST) == ["old.csv"]


def test_a_dry_run_plans_and_uploads_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    monkeypatch.setenv("ASSAY_OUTPUT_STORE", str(store))
    _s, upload = _upload(tmp_path, dry_run=True)
    assert upload is not None
    assert (upload.status, upload.files) == ("dry_run", len(STAGED))
    assert not store.exists()


def test_without_a_run_id_or_the_option_nothing_is_uploaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ASSAY_OUTPUT_STORE", str(tmp_path / "store"))
    _s, upload = _upload(tmp_path / "a", run_id=None)
    assert upload == WmUploadSummary(
        status="failed", detail="no test run id to upload under", files=0
    )
    checkout, tests_root, _r, _b = wm_tree(tmp_path / "b")
    _s, comparison = evaluate_one(checkout, tests_root, wm_section(), run_id=RUN_ID)
    assert comparison.upload is None
    # A skipped comparison has nothing to upload.
    _s, comparison = evaluate_one(
        checkout, tests_root, wm_section(enabled=False, upload_evaluation=True)
    )
    assert (comparison.status, comparison.upload) == ("skipped", None)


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
        (f"wm-artifacts/{TEST}/baseline-comparison.csv", "baseline-comparison.csv"),
        (
            f"wm-artifacts/{TEST}/nccmp/atmf000.nc_nccmp.log",
            "nccmp/atmf000.nc_nccmp.log",
        ),
        (f"wm-plots/{TEST}/a.png", "plots/a.png"),
    ]


# ── an S3 store ─────────────────────────────────────────────────────────────


class _FakeS3:
    """sync() stand-in: the listing prints `existing`, an upload records
    what was staged."""

    def __init__(self, existing: list[str], fail: bool = False) -> None:
        self.existing = existing
        self.fail = fail
        self.calls: list[S3SyncConfig] = []
        self.staged: list[str] = []

    def __call__(self, config: S3SyncConfig) -> S3SyncResult:
        self.calls.append(config)
        if isinstance(config.source, str):  # the listing
            output = "".join(
                f"(dryrun) download: {key} to /tmp/x\n" for key in self.existing
            )
        else:
            if self.fail:
                raise subprocess.CalledProcessError(1, ["aws"], output="AccessDenied\n")
            self.staged = _files(config.source)
            output = ""
        return S3SyncResult(
            argv=["aws"], returncode=0, output=output, dry_run=config.dry_run
        )


@pytest.fixture
def s3(monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture) -> _FakeS3:
    monkeypatch.setenv("ASSAY_OUTPUT_STORE", "s3://ufs-chem/assay-output")
    mocker.patch("applications.ufs_weather_model.upload.check_reachable")
    fake = _FakeS3([])
    mocker.patch("applications.ufs_weather_model.upload.sync", side_effect=fake)
    return fake


def test_an_s3_upload_lists_the_prefix_then_syncs_the_staging(
    tmp_path: Path, s3: _FakeS3
) -> None:
    _s, upload = _upload(tmp_path)
    destination = f"s3://ufs-chem/assay-output/{RUN_ID}/{TEST}/"
    assert upload == WmUploadSummary(
        status="uploaded", destination=destination, files=len(STAGED)
    )
    listing, upload_call = s3.calls
    assert (listing.source, listing.dry_run) == (destination, True)
    assert (upload_call.destination, upload_call.dry_run) == (destination, False)
    assert s3.staged == STAGED


def test_an_s3_dry_run_lists_and_plans(tmp_path: Path, s3: _FakeS3) -> None:
    _s, upload = _upload(tmp_path, dry_run=True)
    assert upload is not None
    assert upload.status == "dry_run"
    assert [call.dry_run for call in s3.calls] == [True, True]


def test_an_occupied_s3_prefix_is_refused(tmp_path: Path, s3: _FakeS3) -> None:
    s3.existing = [f"s3://ufs-chem/assay-output/{RUN_ID}/{TEST}/old.csv"]
    _s, upload = _upload(tmp_path)
    assert upload is not None
    assert upload.status == "refused"
    assert upload.detail == (
        f"s3://ufs-chem/assay-output/{RUN_ID}/{TEST}/ already holds 1 object(s)"
    )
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


def test_report_prints_the_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    monkeypatch.setenv("ASSAY_OUTPUT_STORE", str(store))
    checkout, tests_root, _r, _b = wm_tree(tmp_path)
    destination = store / RUN_ID / TEST
    for expected in (
        f"uploaded -> {destination} (4 file(s))",
        f"refused ({destination} already holds 4 file(s))",
    ):
        evaluate_one(
            checkout,
            tests_root,
            wm_section(upload_evaluation=True),
            run_id=RUN_ID,
        )
        record_local(
            make_test_run(tests_root),
            application="ufs-weather-model",
            toolchain=None,
            provenance=PROVENANCE,
        )
        evaluate(tests_root, tests_root, exit_status=1)
        summary = summarize_tests(
            tests_root, run_dir=tests_root, application="ufs-weather-model"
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
        assert f"    upload: {expected}" in text
