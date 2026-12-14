"""The output-store destination and fetch-transfer against the real private
bucket (`data_integration`, deselected unless asked for with
`-m data_integration`): deliver a run zip under its digest, find it held the
second time, list it, fetch it back through the command, unzip it.
Everything is written under s3://ufs-chem/ufs-chem-assay-tests/<ULID>/ (the
store of the test), and exactly that is emptied after, as test_s3_sync.py's
round trip does."""

from __future__ import annotations

import logging
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from ulid import ULID

from cli.main import main
from logs import LOGGER_NAME
from platforms import Platform
from s3_sync import S3ListConfig, S3SyncConfig, ls, sync
from s3_sync import logger as s3_logger
from transfer.config import S3DestinationConfig
from transfer.destinations import Payload
from transfer.fetch import list_runs, read_manifest
from transfer.manifest import RunManifest, StoredManifest
from transfer.s3 import S3Destination

_TEST_PREFIX = "s3://ufs-chem/ufs-chem-assay-tests"
_RUN = "01M9JBGXB00000000000000000"
_NAME = f"assay-ursa-{_RUN}"  # a default name: platform, graph run
_DIGEST = "0123456789ab"


@pytest.mark.data_integration
def test_a_run_zip_goes_to_the_store_once_and_comes_back(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = f"{_TEST_PREFIX}/{ULID()}"
    root_id = str(ULID())
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    archive = scratch / f"{_NAME}.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(f"{_NAME}/report.txt", f"live round trip under {store}\n")
    (scratch / "report.txt").write_text("beside the zip; never uploaded\n")
    history = tmp_path / "benchmarks.csv"
    history.write_text("recorded_at\n")
    payload = Payload(
        name=_NAME,
        run_id=_RUN,
        root_id=root_id,
        archive=archive,
        digest=_DIGEST,
        unzipped=1,
        shared=[(history, Path("oneapi/tests/a/benchmarks.csv"))],
        manifest=RunManifest(
            graph_run_id=_RUN,
            root_id=root_id,
            platform=Platform.URSA,
            dry_run=False,
            started_at=datetime(2026, 12, 14, tzinfo=UTC),
            ended_at=None,
            report_ok=True,
            nodes=[],
            tests=[],
            sessions=[],
            comparisons=[],
        ),
    )
    empty = tmp_path / "empty"
    empty.mkdir()
    key = f"{store}/runs/{_RUN}/{_NAME}.{_DIGEST}.zip"
    manifest_key = f"{store}/runs/{_RUN}/{_NAME}.{_DIGEST}.manifest.json"
    body_passed = False
    try:
        destination = S3Destination(S3DestinationConfig(enabled=True), store)
        destination.prepare()
        assert destination.held(payload) is None
        delivered = destination.deliver(payload)
        assert (delivered.location, delivered.uploaded) == (key, True)
        again = S3Destination(S3DestinationConfig(enabled=True), store)
        assert again.held(payload) == key
        assert not again.deliver(payload).uploaded
        assert sorted(o.uri for o in ls(S3ListConfig(uri=store))) == [
            f"{store}/roots/{root_id}/oneapi/tests/a/benchmarks.csv",
            manifest_key,
            key,
        ]
        (stored,) = list_runs(store, profile=None)
        assert stored.location == key
        manifest = read_manifest(store, stored, profile=None)
        assert isinstance(manifest, StoredManifest)
        assert (manifest.digest, manifest.zip_key) == (_DIGEST, stored.key)
        assert manifest.members[0].path == f"{_NAME}/report.txt"
        with caplog.at_level(logging.INFO, logger=f"{LOGGER_NAME}.cli"):
            assert main(["fetch-transfer", "--list", f"--store={store}"]) == 0
        assert any(
            r.getMessage().endswith(": report ok; no nodes; no tests")
            for r in caplog.records
        )

        dest = tmp_path / ".transfers"
        with caplog.at_level(logging.INFO, logger=f"{LOGGER_NAME}.cli"):
            code = main(
                [
                    "fetch-transfer",
                    "--latest",
                    "--platform=ursa",
                    f"--store={store}",
                    f"--dest={dest}",
                    "--unzip",
                ]
            )
        assert code == 0
        assert (dest / f"{_NAME}.zip").read_bytes() == archive.read_bytes()
        assert (dest / _NAME / "report.txt").read_text().startswith("live round trip")
        assert sorted(p.name for p in dest.iterdir()) == [_NAME, f"{_NAME}.zip"]
        body_passed = True
    finally:
        try:
            sync(S3SyncConfig(source=empty, destination=store, delete=True))
            if body_passed:
                assert ls(S3ListConfig(uri=store)) == []
        except Exception:
            if body_passed:
                raise
            s3_logger.exception(
                "cleanup of %s failed after the test body failed", store
            )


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
