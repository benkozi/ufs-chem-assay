"""The S3 destination and fetch-transfer against the real private bucket
(`data_integration`, deselected unless asked for with `-m data_integration`):
deliver a payload, find its name taken, list it, fetch it back through the
command, unzip it. Everything is written under
s3://ufs-chem/ufs-chem-assay-tests/<ULID>/, and exactly that is emptied after,
as test_s3_sync.py's round trip does."""

from __future__ import annotations

import logging
import zipfile
from pathlib import Path

import pytest
from ulid import ULID

from cli.main import main
from logs import LOGGER_NAME
from s3_sync import S3SyncConfig, sync
from s3_sync import logger as s3_logger
from transfer.config import S3DestinationConfig
from transfer.fetch import list_payloads
from transfer.s3 import S3Destination, list_keys

_TEST_PREFIX = "s3://ufs-chem/ufs-chem-assay-tests"
_NAME = "assay-ursa-01M9JBGXB00000000000000000"  # a default name: platform, graph run


@pytest.mark.data_integration
def test_a_payload_goes_to_s3_and_comes_back(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    uri = f"{_TEST_PREFIX}/{ULID()}"
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    payload = scratch / f"{_NAME}.zip"
    with zipfile.ZipFile(payload, "w") as zf:
        zf.writestr(f"{_NAME}/report.txt", f"live round trip under {uri}\n")
    (scratch / "report.txt").write_text("beside the zip; never uploaded\n")
    empty = tmp_path / "empty"
    empty.mkdir()
    destination = S3Destination(S3DestinationConfig(uri=uri))
    body_passed = False
    try:
        destination.prepare()
        assert destination.taken(_NAME) is None
        assert destination.deliver(payload) == f"{uri}/{_NAME}.zip"
        assert destination.taken(_NAME) == f"{uri}/{_NAME}.zip already exists"
        assert list_keys(uri, "*", profile=None) == [f"{_NAME}.zip"]
        assert [p.name for p in list_payloads(uri, profile=None)] == [_NAME]

        dest = tmp_path / ".transfers"
        with caplog.at_level(logging.INFO, logger=f"{LOGGER_NAME}.cli"):
            code = main(
                [
                    "fetch-transfer",
                    "--latest",
                    "--platform=ursa",
                    f"--uri={uri}",
                    f"--dest={dest}",
                    "--unzip",
                ]
            )
        assert code == 0
        assert (dest / f"{_NAME}.zip").read_bytes() == payload.read_bytes()
        assert (dest / _NAME / "report.txt").read_text().startswith("live round trip")
        assert sorted(p.name for p in dest.iterdir()) == [_NAME, f"{_NAME}.zip"]
        body_passed = True
    finally:
        try:
            sync(S3SyncConfig(source=empty, destination=uri, delete=True))
            if body_passed:
                assert list_keys(uri, "*", profile=None) == []
        except Exception:
            if body_passed:
                raise
            s3_logger.exception("cleanup of %s failed after the test body failed", uri)


@pytest.mark.data_integration
def test_a_weather_model_comparison_goes_up_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The test run's comparison.zip against the real bucket: the listing
    # finds no key, the sync uploads the zip alone, the second upload is
    # refused.
    from applications.ufs_weather_model.summary import WmTestComparisonSummary
    from applications.ufs_weather_model.upload import upload_comparison

    store = f"{_TEST_PREFIX}/{ULID()}"
    monkeypatch.setenv("ASSAY_OUTPUT_STORE", store)
    test = "catchem_control_oneapi"
    under = f"runs/{ULID()}/tests/ufs-weather-model/{ULID()}"
    run_dir = tmp_path / under
    csv = run_dir / "wm-artifacts" / test / "baseline-comparison.csv"
    csv.parent.mkdir(parents=True)
    csv.write_text("test,member\ncatchem_control_oneapi,atmf000.nc\n")
    comparison = WmTestComparisonSummary(
        test=test, status="compared", csv=f"wm-artifacts/{test}/baseline-comparison.csv"
    )
    empty = tmp_path / "empty"
    empty.mkdir()
    key = f"{store}/{under}/comparison.zip"
    body_passed = False
    try:
        dry = upload_comparison(tmp_path, run_dir, [comparison], dry_run=True)
        assert (dry.status, dry.destination) == ("dry_run", key)
        first = upload_comparison(tmp_path, run_dir, [comparison])
        assert (first.status, first.files) == ("uploaded", 1)
        again = upload_comparison(tmp_path, run_dir, [comparison])
        assert again.status == "refused"
        assert again.detail == f"{key} already exists"
        body_passed = True
    finally:
        try:
            sync(S3SyncConfig(source=empty, destination=store, delete=True))
        except Exception:
            if body_passed:
                raise
            s3_logger.exception(
                "cleanup of %s failed after the test body failed", store
            )
