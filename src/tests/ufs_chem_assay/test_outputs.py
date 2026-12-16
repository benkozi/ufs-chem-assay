"""outputs.py: a session's output root as one zip in the output store —
runs/<graph run id>/sessions/…/<session id>.zip for a session `run` started,
sessions/<session id>.zip for one pytest ran directly — and back by its
session id. S3 through the wrapper (mocked here), a directory store by copy,
dry runs that write nothing, and the upload.yaml record."""

from __future__ import annotations

import re
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest
import yaml
from pytest_mock import MockerFixture

from models.conventions import CONVENTIONS
from outputs import (
    OutputUploadRecord,
    download_output,
    find_output,
    session_key,
    upload_output,
)
from s3_sync import S3SyncConfig, S3SyncResult, sync

_STORE = "s3://ufs-chem/assay-output"
_RUN_ID = "01JRUNRUNRUNRUNRUNRUNRUNRU"
_GRAPH = "01JGRAPHGRAPHGRAPHGRAPHGRA"
_COMBO = "01JCOMBOCOMBOCOMBOCOMBOCOM"


def _root(
    tmp_path: Path,
    run_id: str = _RUN_ID,
    *,
    graph_run_id: str | None = None,
    under: str = "output",
) -> Path:
    """A fabricated output root: run.yaml, a report, a combination directory
    with a NetCDF file, its log and a plot."""
    root = tmp_path / under
    combo = root / _COMBO
    combo.mkdir(parents=True)
    manifest = f"run_id: {run_id}\napplication: cece\n"
    if graph_run_id is not None:
        manifest += f"graph_run_id: {graph_run_id}\n"
    (root / "run.yaml").write_text(manifest)
    (root / "test-report.csv").write_text("pytest_name,result\n")
    (combo / "cece_20100101_010000.nc").write_bytes(b"netcdf" * 2000)
    (combo / f"{_COMBO}.out").write_text("tic\ntoc\n")
    (combo / "co.png").write_bytes(b"\x89PNG" * 10)
    return root


def _run_root(tmp_path: Path) -> Path:
    """A session root `run` started: <root>/runs/<graph>/sessions/oneapi/simple-maccity."""
    return _root(
        tmp_path,
        graph_run_id=_GRAPH,
        under=f"assay/runs/{_GRAPH}/sessions/oneapi/simple-maccity",
    )


def _tree(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _listing(*keys: str) -> str:
    return "".join(f"(dryrun) download: {key} to x/{key}\n" for key in keys)


class _FakeS3:
    """The wrapper against an in-memory bucket: uploads store the included
    files, dry-run downloads list the matching keys, downloads copy them."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.calls: list[S3SyncConfig] = []

    def __call__(self, config: S3SyncConfig) -> S3SyncResult:
        self.calls.append(config)
        output = ""
        if isinstance(config.source, Path):  # an upload
            for path in config.source.iterdir():
                if any(path.match(p) for p in config.include):
                    self.objects[
                        f"{str(config.destination).rstrip('/')}/{path.name}"
                    ] = path.read_bytes()
        else:
            prefix = str(config.source).rstrip("/") + "/"
            for key, data in self.objects.items():
                if not key.startswith(prefix):
                    continue
                relative = key.removeprefix(prefix)
                if not any(_aws_match(relative, p) for p in config.include):
                    continue
                if config.dry_run:
                    output += _listing(key)
                else:
                    assert isinstance(config.destination, Path)
                    target = config.destination / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
        return S3SyncResult(
            argv=config.argv, returncode=0, output=output, dry_run=config.dry_run
        )


def _aws_match(relative: str, pattern: str) -> bool:
    # aws s3 filters: `*` matches across "/".
    return re.fullmatch(re.escape(pattern).replace(r"\*", ".*"), relative) is not None


@pytest.fixture
def s3(mocker: MockerFixture) -> _FakeS3:
    fake = _FakeS3()
    mocker.patch("outputs.sync", side_effect=fake)
    return fake


# ── the key and the record ───────────────────────────────────────────────────


def test_a_run_session_is_keyed_under_its_graph_run(tmp_path: Path) -> None:
    root = _run_root(tmp_path)
    assert session_key(root) == (
        f"runs/{_GRAPH}/sessions/oneapi/simple-maccity/{_RUN_ID}.zip"
    )


def test_a_direct_session_is_keyed_under_sessions(tmp_path: Path) -> None:
    assert session_key(_root(tmp_path)) == f"sessions/{_RUN_ID}.zip"


def test_a_graph_run_root_elsewhere_keeps_its_graph_run(tmp_path: Path) -> None:
    # A graph run id with a root not under runs/<id>/sessions/ (a session
    # given its own --combo-output-root inside a stage script): the zip is
    # still filed under its graph run.
    root = _root(tmp_path, graph_run_id=_GRAPH)
    assert session_key(root) == f"runs/{_GRAPH}/sessions/{_RUN_ID}.zip"


def test_the_key_needs_a_run_root(tmp_path: Path) -> None:
    (tmp_path / "not-a-root").mkdir()
    with pytest.raises(ValueError, match=r"no run\.yaml"):
        session_key(tmp_path / "not-a-root")
    (tmp_path / "no-id").mkdir()
    (tmp_path / "no-id" / "run.yaml").write_text("application: cece\n")
    with pytest.raises(ValueError, match="no run_id"):
        session_key(tmp_path / "no-id")
    (tmp_path / "list").mkdir()
    (tmp_path / "list" / "run.yaml").write_text("- a\n")
    with pytest.raises(ValueError, match="no run_id"):
        session_key(tmp_path / "list")


def test_record_fields_are_described() -> None:
    for field in OutputUploadRecord.model_fields.values():
        assert field.description, field


# ── upload ───────────────────────────────────────────────────────────────────


def test_upload_puts_one_zip_of_the_root_at_its_key(
    tmp_path: Path, s3: _FakeS3
) -> None:
    root = _run_root(tmp_path)
    record = upload_output(root, _STORE)
    key = f"runs/{_GRAPH}/sessions/oneapi/simple-maccity/{_RUN_ID}.zip"
    assert record.key == key
    assert record.destination == f"{_STORE}/{key}"
    assert record.run_id == _RUN_ID
    assert record.graph_run_id == _GRAPH
    assert record.files == 5
    assert record.bytes > 0
    assert record.zip_bytes is not None
    assert 0 < record.zip_bytes < record.bytes  # the NetCDF compresses
    assert "@" in record.uploaded_by
    assert record.uploaded_at.tzinfo is not None
    (config,) = s3.calls
    assert (
        config.destination == f"{_STORE}/runs/{_GRAPH}/sessions/oneapi/simple-maccity"
    )
    assert config.exclude == ["*"]
    assert config.include == [f"{_RUN_ID}.zip"]
    assert not config.delete
    assert list(s3.objects) == [f"{_STORE}/{key}"]
    # The zip holds the whole root, upload.yaml included (written first);
    # logs and NetCDF deflated, plots stored as they are.
    archive = tmp_path / "x.zip"
    archive.write_bytes(s3.objects[f"{_STORE}/{key}"])
    with zipfile.ZipFile(archive) as zipped:
        members = {info.filename: info for info in zipped.infolist()}
        assert set(members) == {*_tree(root)}
        assert CONVENTIONS.upload_record in members
        assert members[f"{_COMBO}/co.png"].compress_type == zipfile.ZIP_STORED
        nc = members[f"{_COMBO}/cece_20100101_010000.nc"]
        assert nc.compress_type == zipfile.ZIP_DEFLATED
    saved = OutputUploadRecord.model_validate(
        yaml.safe_load((root / CONVENTIONS.upload_record).read_text())
    )
    assert saved.key == key
    assert saved.zip_bytes is None  # written before the zip existed


def test_a_direct_session_uploads_under_sessions(tmp_path: Path, s3: _FakeS3) -> None:
    record = upload_output(_root(tmp_path), _STORE)
    assert record.destination == f"{_STORE}/sessions/{_RUN_ID}.zip"
    assert record.graph_run_id is None
    assert list(s3.objects) == [f"{_STORE}/sessions/{_RUN_ID}.zip"]


def test_upload_dry_run_plans_and_writes_nothing(
    tmp_path: Path, s3: _FakeS3, caplog: pytest.LogCaptureFixture
) -> None:
    root = _root(tmp_path)
    record = upload_output(root, _STORE, dry_run=True)
    assert s3.calls == []
    assert not (root / CONVENTIONS.upload_record).exists()
    assert record.zip_bytes is None
    assert any(
        "would zip 5 file(s)" in r.getMessage()
        and f"{_STORE}/sessions/{_RUN_ID}.zip" in r.getMessage()
        for r in caplog.records
    )


def test_upload_to_a_directory_store_copies_the_zip_and_replaces_it(
    tmp_path: Path,
) -> None:
    root = _run_root(tmp_path)
    store = tmp_path / "store"
    record = upload_output(root, str(store))
    copy = store / record.key
    assert record.destination == str(copy)
    assert copy.is_file()
    with zipfile.ZipFile(copy) as zipped:
        assert "run.yaml" in zipped.namelist()
    # A re-upload after a change replaces the zip; nothing is refused.
    (root / "test-report.csv").write_text("pytest_name,result\nx,passed\n")
    again = upload_output(root, str(store))
    with zipfile.ZipFile(copy) as zipped:
        assert zipped.read("test-report.csv").endswith(b"x,passed\n")
    assert again.uploaded_at >= record.uploaded_at
    assert not list(store.rglob("*.tmp"))


def test_upload_to_a_directory_store_dry_run_writes_nothing(tmp_path: Path) -> None:
    root = _root(tmp_path)
    store = tmp_path / "store"
    upload_output(root, str(store), dry_run=True)
    assert not store.exists()
    assert not (root / CONVENTIONS.upload_record).exists()


def test_upload_transfer_errors_propagate(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    mocker.patch(
        "outputs.sync",
        side_effect=subprocess.CalledProcessError(1, ["aws"], output="denied"),
    )
    with pytest.raises(subprocess.CalledProcessError):
        upload_output(_root(tmp_path), _STORE)


# ── finding a session's zip ──────────────────────────────────────────────────


def test_find_output_in_s3(tmp_path: Path, s3: _FakeS3) -> None:
    upload_output(_run_root(tmp_path), _STORE)
    key = f"runs/{_GRAPH}/sessions/oneapi/simple-maccity/{_RUN_ID}.zip"
    # By its graph run, and without one (looked for under runs/*/sessions/).
    assert find_output(_RUN_ID, _STORE, graph_run_id=_GRAPH) == key
    assert find_output(_RUN_ID, _STORE) == key
    with pytest.raises(ValueError, match=f"no output for {_RUN_ID} under"):
        find_output(_RUN_ID, _STORE, graph_run_id="01JOTHER")
    # A direct session's zip under sessions/ is found first.
    direct = tmp_path / "direct"
    direct.mkdir()
    upload_output(_root(direct, run_id="01JDIRECT"), _STORE)
    assert find_output("01JDIRECT", _STORE) == "sessions/01JDIRECT.zip"
    # A name that only ends with the id is not it.
    s3.objects[f"{_STORE}/runs/{_GRAPH}/sessions/x/X{_RUN_ID}.zip"] = b""
    assert find_output(_RUN_ID, _STORE) == key


def test_find_output_refuses_an_ambiguous_session_id(s3: _FakeS3) -> None:
    s3.objects[f"{_STORE}/runs/A/sessions/{_RUN_ID}.zip"] = b""
    s3.objects[f"{_STORE}/runs/B/sessions/{_RUN_ID}.zip"] = b""
    with pytest.raises(ValueError, match=r"2 zips.*--run"):
        find_output(_RUN_ID, _STORE)


def test_find_output_in_a_directory_store(tmp_path: Path) -> None:
    store = tmp_path / "store"
    record = upload_output(_run_root(tmp_path), str(store))
    assert find_output(_RUN_ID, str(store)) == record.key
    assert find_output(_RUN_ID, str(store), graph_run_id=_GRAPH) == record.key
    with pytest.raises(ValueError, match="no output for 01JABSENT"):
        find_output("01JABSENT", str(store))
    with pytest.raises(ValueError, match="no output for"):
        find_output(_RUN_ID, str(tmp_path / "absent-store"))


# ── download ─────────────────────────────────────────────────────────────────


def test_round_trip_through_s3(
    tmp_path: Path, s3: _FakeS3, caplog: pytest.LogCaptureFixture
) -> None:
    root = _run_root(tmp_path)
    upload_output(root, _STORE)
    dest = tmp_path / "back"
    target = download_output(_RUN_ID, _STORE, dest)
    assert target == dest / _RUN_ID
    assert _tree(target) == _tree(root)
    assert not (dest / ".staging").exists()
    assert any("uploaded" in r.getMessage() for r in caplog.records)
    # The download took the one zip: exclude everything else.
    fetch = s3.calls[-1]
    assert not fetch.dry_run
    assert fetch.include == [f"{_RUN_ID}.zip"]
    assert fetch.exclude == ["*"]


def test_round_trip_through_a_directory_store(tmp_path: Path) -> None:
    root = _root(tmp_path)
    store = tmp_path / "store"
    upload_output(root, str(store))
    target = download_output(_RUN_ID, str(store), tmp_path / "back")
    assert _tree(target) == _tree(root)


@pytest.mark.usefixtures("s3")
def test_download_of_an_absent_session_leaves_nothing(tmp_path: Path) -> None:
    dest = tmp_path / "back"
    with pytest.raises(
        ValueError, match=rf"no output for {_RUN_ID} under {re.escape(_STORE)}"
    ):
        download_output(_RUN_ID, _STORE, dest)
    assert not dest.exists()


@pytest.mark.usefixtures("s3")
def test_download_dry_run_names_the_zip_and_writes_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    upload_output(_root(tmp_path), _STORE)
    dest = tmp_path / "back"
    target = download_output(_RUN_ID, _STORE, dest, dry_run=True)
    assert target == dest / _RUN_ID
    assert not dest.exists()
    assert any(
        f"would download {_STORE}/sessions/{_RUN_ID}.zip" in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.usefixtures("s3")
def test_download_into_an_existing_target_refreshes_it(tmp_path: Path) -> None:
    root = _root(tmp_path)
    upload_output(root, _STORE)
    dest = tmp_path / "back"
    (dest / _RUN_ID).mkdir(parents=True)
    (dest / _RUN_ID / "kept.txt").write_text("local")
    (dest / _RUN_ID / "test-report.csv").write_text("stale")
    target = download_output(_RUN_ID, _STORE, dest)
    assert (target / "kept.txt").read_text() == "local"  # nothing local is deleted
    assert (target / "test-report.csv").read_text() == "pytest_name,result\n"


@pytest.mark.usefixtures("s3")
def test_download_cleans_up_only_its_own_staging(tmp_path: Path) -> None:
    upload_output(_root(tmp_path), _STORE)
    dest = tmp_path / "back"
    other = dest / ".staging" / "01JOTHEROTHEROTHEROTHEROTH"
    other.mkdir(parents=True)
    (other / "partial.zip").write_bytes(b"in flight")
    stale = dest / ".staging" / _RUN_ID
    stale.mkdir(parents=True)
    (stale / "leftover").write_text("from a killed download")
    target = download_output(_RUN_ID, _STORE, dest)
    assert not (target / "leftover").exists()
    assert (other / "partial.zip").read_bytes() == b"in flight"
    assert (dest / ".staging").is_dir()  # not empty: left alone
    shutil.rmtree(other)
    download_output(_RUN_ID, _STORE, dest)
    assert not (dest / ".staging").exists()  # empty: removed


def test_a_zip_without_its_record_downloads_too(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # A zip made by hand (no upload.yaml in it) is still a session.
    store = tmp_path / "store"
    _bad_zip(store, {"run.yaml": b"run_id: x\n"})
    target = download_output(_RUN_ID, str(store), tmp_path / "back")
    assert (target / "run.yaml").read_bytes() == b"run_id: x\n"
    assert any(
        r.getMessage() == f"session {_RUN_ID} -> {target}" for r in caplog.records
    )


def _bad_zip(store: Path, members: dict[str, bytes]) -> None:
    path = store / "sessions" / f"{_RUN_ID}.zip"
    path.parent.mkdir(parents=True)
    with zipfile.ZipFile(path, "w") as out:
        for name, data in members.items():
            out.writestr(name, data)


@pytest.mark.parametrize(
    ("members", "match"),
    [
        ({"x.txt": b"x"}, r"no run\.yaml"),
        ({"run.yaml": b"", "../escape": b"x"}, "outside"),
        ({"run.yaml": b"", "/abs": b"x"}, "outside"),
    ],
)
def test_download_refuses_a_zip_that_is_not_a_session(
    tmp_path: Path, members: dict[str, bytes], match: str
) -> None:
    store = tmp_path / "store"
    _bad_zip(store, members)
    dest = tmp_path / "back"
    with pytest.raises(ValueError, match=match):
        download_output(_RUN_ID, str(store), dest)
    assert not (dest / _RUN_ID).exists()
    assert not (tmp_path / "escape").exists()


# ── the live round trip (data_integration; deselected by default) ─────────────


@pytest.mark.data_integration
def test_private_bucket_output_round_trip(tmp_path: Path) -> None:
    """Upload a fabricated run session under the test prefix of
    arn:aws:s3:::ufs-chem as one zip, find it with and without its graph run,
    download it beside it, compare the trees, and empty the prefix. Fails
    (never skips) without credentials the CLI can find, or without the aws
    CLI."""
    from ulid import ULID

    from s3_sync import s3_uri_from_arn
    from tests.ufs_chem_assay.test_s3_sync import TEST_BUCKET_ARN, TEST_PREFIX

    session_id = str(ULID())
    store = f"{s3_uri_from_arn(TEST_BUCKET_ARN)}/{TEST_PREFIX}/{session_id}-output"
    root = _root(
        tmp_path,
        run_id=session_id,
        graph_run_id=_GRAPH,
        under=f"assay/runs/{_GRAPH}/sessions/simple-maccity",
    )
    empty = tmp_path / "empty"
    empty.mkdir()
    try:
        upload_output(root, store, dry_run=True)
        assert not (root / CONVENTIONS.upload_record).exists()
        record = upload_output(root, store)
        assert record.key == f"runs/{_GRAPH}/sessions/simple-maccity/{session_id}.zip"
        assert find_output(session_id, store) == record.key
        assert find_output(session_id, store, graph_run_id=_GRAPH) == record.key
        target = download_output(session_id, store, tmp_path / "back")
        assert _tree(target) == _tree(root)
        with pytest.raises(ValueError, match="no output for"):
            download_output(str(ULID()), store, tmp_path / "absent")
    finally:
        sync(S3SyncConfig(source=empty, destination=f"{store}/", delete=True))
