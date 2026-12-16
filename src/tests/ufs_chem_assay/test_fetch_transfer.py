"""`ufs-chem-assay fetch-transfer` and the pieces under it: payload names
(transfer/payload.py), the store's run zips (transfer/store.py) and the
download side (transfer/fetch.py). `aws` is never run: `_Bucket` stands in
for `aws s3 ls` and `aws s3 sync` on one bucket, a directory store needs no
stand-in, and test_transfer_s3_live.py makes the same round trip against
the real bucket."""

from __future__ import annotations

import fnmatch
import io
import logging
import os
import shutil
import subprocess
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from pytest_mock import MockerFixture

from cli.main import main
from logs import LOG_CONVENTIONS
from platforms import Platform
from s3_sync import S3ListConfig, S3Object, S3SyncConfig, S3SyncResult
from transfer.fetch import FetchError, fetch_run, find_run, list_runs, unzip_payload
from transfer.payload import PayloadName
from transfer.store import get, run_zips

_CLI_LOGGER = f"{LOG_CONVENTIONS.logger_name}.cli"
_URI = "s3://ufs-chem/assay-output"
_URSA_NEW = "01M9JBGXB00000000000000000"
_URSA_OLD = "01M9FJWKM00000000000000000"
_GAEA = "01M9J1VF000000000000000000"


def _zip(name: str, body: str = "report") -> bytes:
    """A payload's bytes: <name>/report.txt."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr(f"{name}/report.txt", body)
    return buffer.getvalue()


def _key(run_id: str, name: str, digest: str) -> str:
    return f"runs/{run_id}/{name}.{digest}.zip"


# key -> (bytes, minute of 2026-12-14 12:mm it was written)
_OBJECTS = {
    _key(_URSA_NEW, f"assay-ursa-{_URSA_NEW}", "aaaaaaaaaaaa"): 1,
    _key(_URSA_NEW, f"assay-ursa-{_URSA_NEW}", "bbbbbbbbbbbb"): 5,  # rerun, newer
    _key(_GAEA, f"assay-gaea-c7-{_GAEA}", "cccccccccccc"): 2,
    _key(_URSA_OLD, f"assay-ursa-{_URSA_OLD}", "dddddddddddd"): 3,
    _key("01M9KRS9000000000000000000", "by-hand", "eeeeeeeeeeee"): 4,
    # Not run zips: a session's and a test run's zips, other files.
    f"runs/{_URSA_NEW}/sessions/s/01M9KRS9000000000000000001.zip": 6,
    f"runs/{_URSA_NEW}/tests/a/01M9/comparison.zip": 6,
    f"runs/{_URSA_NEW}/notes.txt": 6,
    f"runs/{_URSA_NEW}/assay-ursa-{_URSA_NEW}.zip": 6,
    "roots/01M9ROOT000000000000000000/root.yaml": 6,
    "assay-ursa-01M8QEDC000000000000000000.zip": 6,
}


class _Bucket:
    """`aws s3 ls --recursive` and `aws s3 sync` (downloads) on one bucket,
    in memory: keys are paths under the store."""

    def __init__(self, mocker: MockerFixture) -> None:
        self.objects: dict[str, tuple[bytes, int]] = {
            key: (_zip(Path(key).name.split(".")[0]), minute)
            for key, minute in _OBJECTS.items()
        }
        self.listed: list[S3ListConfig] = []
        self.synced: list[S3SyncConfig] = []
        mocker.patch("transfer.store.ls", side_effect=self._ls)
        mocker.patch("transfer.store.sync", side_effect=self._sync)
        self.reach = mocker.patch("transfer.store.check_reachable")

    def _ls(self, config: S3ListConfig) -> list[S3Object]:
        self.listed.append(config)
        under = config.uri.removeprefix(f"{_URI}/") + "/"
        return [
            S3Object(
                uri=f"{_URI}/{key}",
                size=len(data),
                modified=datetime(2026, 12, 14, 12, minute, tzinfo=UTC),
            )
            for key, (data, minute) in self.objects.items()
            if key.startswith(under)
        ]

    def _sync(self, config: S3SyncConfig) -> S3SyncResult:
        self.synced.append(config)
        assert isinstance(config.source, str)
        assert isinstance(config.destination, Path)
        assert config.exclude == ["*"]
        (pattern,) = config.include
        under = f"{config.source.removeprefix(f'{_URI}/')}/"
        for key, (data, _minute) in self.objects.items():
            relative = key.removeprefix(under)
            if key.startswith(under) and fnmatch.fnmatchcase(relative, pattern):
                (config.destination / relative).parent.mkdir(
                    parents=True, exist_ok=True
                )
                (config.destination / relative).write_bytes(data)
        return S3SyncResult(argv=config.argv, returncode=0, output="", dry_run=False)


@pytest.fixture
def bucket(mocker: MockerFixture) -> _Bucket:
    return _Bucket(mocker)


def _directory_store(where: Path) -> Path:
    """The same objects in a directory store, each file's time its minute."""
    for key, minute in _OBJECTS.items():
        path = where / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(_zip(Path(key).name.split(".")[0]))
        stamp = datetime(2026, 12, 14, 12, minute, tzinfo=UTC).timestamp()
        os.utime(path, (stamp, stamp))
    return where


# ── payload names ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "platform", "stamp"),
    [
        (
            "assay-ursa-01M9JBGXB00000000000000000",
            Platform.URSA,
            datetime(2026, 12, 11, 10, 49, tzinfo=UTC),
        ),
        (
            "assay-gaea-c7-01M9J1VF000000000000000000.zip",
            Platform.GAEA_C7,
            datetime(2026, 12, 11, 8, tzinfo=UTC),
        ),
        ("by-hand", None, None),
        ("assay-nowhere-01M9JBGXB00000000000000000", None, None),
        # A stamp, as names were before they named the graph run.
        ("assay-ursa-20261211-1049", None, None),
        # 26 characters of the ULID alphabet whose time overflows.
        ("assay-ursa-80000000000000000000000000", None, None),
    ],
)
def test_a_payload_name_says_its_platform_and_graph_run_when_it_has_them(
    text: str, platform: Platform | None, stamp: datetime | None
) -> None:
    name = PayloadName.parse(text)
    assert name.name == text.removesuffix(".zip")
    assert (name.platform, name.stamp) == (platform, stamp)
    run_id = text.removesuffix(".zip")[-26:] if platform is not None else None
    assert name.run_id == run_id


@pytest.mark.parametrize("text", ["", "../x", "a/b", ".hidden", "x.zip.zip/"])
def test_a_payload_name_is_a_plain_file_name(text: str) -> None:
    with pytest.raises(ValueError, match="not a plain file name"):
        PayloadName.parse(text)


def test_payload_names_sort_newest_first_then_the_others() -> None:
    names = [
        PayloadName.parse(n)
        for n in (
            "b-by-hand",
            "assay-ursa-01M9FJWKM00000000000000000",
            "a-by-hand",
            "assay-ursa-01M9JBGXB00000000000000000",
        )
    ]
    assert [n.name for n in sorted(names, key=PayloadName.newest_first)] == [
        "assay-ursa-01M9JBGXB00000000000000000",
        "assay-ursa-01M9FJWKM00000000000000000",
        "a-by-hand",
        "b-by-hand",
    ]


# ── listing ──────────────────────────────────────────────────────────────────


def test_run_zips_are_the_zips_directly_under_a_run(bucket: _Bucket) -> None:
    zips = run_zips(_URI, profile="assay")
    assert [z.key for z in zips] == [
        _key(_URSA_NEW, f"assay-ursa-{_URSA_NEW}", "bbbbbbbbbbbb"),
        _key("01M9KRS9000000000000000000", "by-hand", "eeeeeeeeeeee"),
        _key(_URSA_OLD, f"assay-ursa-{_URSA_OLD}", "dddddddddddd"),
        _key(_GAEA, f"assay-gaea-c7-{_GAEA}", "cccccccccccc"),
        _key(_URSA_NEW, f"assay-ursa-{_URSA_NEW}", "aaaaaaaaaaaa"),
    ]
    assert bucket.listed == [S3ListConfig(uri=f"{_URI}/runs", profile="assay")]
    newest = zips[0]
    assert (newest.run_id, newest.digest, newest.name.name) == (
        _URSA_NEW,
        "bbbbbbbbbbbb",
        f"assay-ursa-{_URSA_NEW}",
    )
    assert newest.location == f"{_URI}/{newest.key}"


@pytest.mark.parametrize("kind", ["s3", "directory"])
def test_list_runs_is_each_runs_newest_zip_newest_run_first(
    mocker: MockerFixture, tmp_path: Path, kind: str
) -> None:
    where = _URI if kind == "s3" else str(_directory_store(tmp_path / "store"))
    if kind == "s3":
        _Bucket(mocker)
    every = list_runs(where, profile=None)
    assert [(z.name.name, z.digest) for z in every] == [
        (f"assay-ursa-{_URSA_NEW}", "bbbbbbbbbbbb"),
        (f"assay-gaea-c7-{_GAEA}", "cccccccccccc"),
        (f"assay-ursa-{_URSA_OLD}", "dddddddddddd"),
        ("by-hand", "eeeeeeeeeeee"),
    ]
    ursa = list_runs(where, profile=None, platform=Platform.URSA)
    assert [z.run_id for z in ursa] == [_URSA_NEW, _URSA_OLD]


def test_an_empty_directory_store_has_no_runs(tmp_path: Path) -> None:
    assert list_runs(str(tmp_path), profile=None) == []


@pytest.mark.usefixtures("bucket")
def test_a_run_is_found_by_its_id_or_its_payload_name() -> None:
    runs = list_runs(_URI, profile=None)
    by_id = find_run(_URI, runs, PayloadName.parse(_GAEA))
    by_name = find_run(_URI, runs, PayloadName.parse(f"assay-gaea-c7-{_GAEA}.zip"))
    assert by_id == by_name
    assert by_id.digest == "cccccccccccc"
    with pytest.raises(
        FetchError, match=f"no run zip of nope under {_URI}/runs"
    ) as caught:
        find_run(_URI, runs, PayloadName.parse("nope"))
    assert f"newest: assay-ursa-{_URSA_NEW}, assay-gaea-c7-{_GAEA}" in str(caught.value)
    with pytest.raises(FetchError, match=f"{_URI}/runs holds none"):
        find_run(_URI, [], PayloadName.parse("nope"))


# ── fetching ─────────────────────────────────────────────────────────────────


def test_fetch_downloads_the_run_zip_without_its_digest(
    bucket: _Bucket, tmp_path: Path
) -> None:
    (newest, *_) = list_runs(_URI, profile=None)
    dest = tmp_path / "fetched"
    path = fetch_run(_URI, newest, dest, profile="assay")
    assert path == dest / f"assay-ursa-{_URSA_NEW}.zip"
    assert path.read_bytes() == bucket.objects[newest.key][0]
    assert [p.name for p in dest.iterdir()] == [path.name]  # no scratch left
    (config,) = bucket.synced
    assert config.source == f"{_URI}/runs/{_URSA_NEW}"
    assert config.include == [f"assay-ursa-{_URSA_NEW}.bbbbbbbbbbbb.zip"]
    assert config.profile == "assay"


def test_a_directory_store_is_fetched_by_copying(tmp_path: Path) -> None:
    where = str(_directory_store(tmp_path / "store"))
    (newest, *_) = list_runs(where, profile=None)
    path = fetch_run(where, newest, tmp_path / "d", profile=None)
    assert path.read_bytes() == (tmp_path / "store" / newest.key).read_bytes()


def test_an_existing_zip_is_refused_unless_forced(
    bucket: _Bucket, tmp_path: Path
) -> None:
    (newest, *_) = list_runs(_URI, profile=None)
    (tmp_path / f"assay-ursa-{_URSA_NEW}.zip").write_bytes(b"old")
    with pytest.raises(FetchError, match=r"\.zip exists: pass --force"):
        fetch_run(_URI, newest, tmp_path, profile=None)
    assert bucket.synced == []
    path = fetch_run(_URI, newest, tmp_path, profile=None, force=True)
    assert path.read_bytes() == bucket.objects[newest.key][0]


def test_a_dry_run_writes_nothing(bucket: _Bucket, tmp_path: Path) -> None:
    (newest, *_) = list_runs(_URI, profile=None)
    dest = tmp_path / "not-yet"
    assert fetch_run(_URI, newest, dest, profile=None, dry_run=True) == (
        dest / f"assay-ursa-{_URSA_NEW}.zip"
    )
    assert not dest.exists()
    assert bucket.synced == []


def test_a_key_that_went_away_is_not_fetched(bucket: _Bucket, tmp_path: Path) -> None:
    (newest, *_) = list_runs(_URI, profile=None)
    del bucket.objects[newest.key]
    with pytest.raises(
        FetchError, match=f"cannot fetch {_URI}/{newest.key}: .*is not there"
    ):
        fetch_run(_URI, newest, tmp_path, profile=None)
    assert list(tmp_path.iterdir()) == []
    with pytest.raises(FileNotFoundError):
        get(str(tmp_path / "empty-store"), newest.key, tmp_path / "x.zip", profile=None)


@pytest.mark.parametrize(
    ("error", "detail"),
    [
        (
            subprocess.CalledProcessError(
                255, ["aws", "s3", "ls"], output="Unable to locate credentials\n"
            ),
            "aws s3 ls exited 255: Unable to locate credentials",
        ),
        (FileNotFoundError("'aws' not found on PATH"), "'aws' not found on PATH"),
    ],
)
@pytest.mark.usefixtures("bucket")
def test_listing_and_download_failures_are_fetch_errors(
    mocker: MockerFixture,
    tmp_path: Path,
    error: Exception,
    detail: str,
) -> None:
    (newest, *_) = list_runs(_URI, profile=None)
    mocker.patch("transfer.store.ls", side_effect=error)
    mocker.patch("transfer.store.sync", side_effect=error)
    with pytest.raises(FetchError, match=f"cannot list {_URI}/runs: {detail}"):
        list_runs(_URI, profile=None)
    with pytest.raises(FetchError, match=f"cannot fetch {_URI}/{newest.key}: "):
        fetch_run(_URI, newest, tmp_path, profile=None)
    assert list(tmp_path.iterdir()) == []


def test_unzip_extracts_beside_the_zip_and_refuses_what_is_there(
    tmp_path: Path,
) -> None:
    archive = tmp_path / "assay-x.zip"
    archive.write_bytes(_zip("assay-x", "new"))
    target = unzip_payload(archive)
    assert target == tmp_path / "assay-x"
    assert (target / "report.txt").read_text() == "new"
    with pytest.raises(FetchError, match="assay-x exists: pass --force"):
        unzip_payload(archive)
    (target / "stale.txt").write_text("from before")
    unzip_payload(archive, force=True)
    assert sorted(p.name for p in target.iterdir()) == ["report.txt"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["assay-x", "assay-x.zip"]


@pytest.mark.parametrize(
    "member", ["other/report.txt", "assay-x/../../escape.txt", "/abs.txt"]
)
def test_unzip_refuses_members_outside_the_payloads_directory(
    tmp_path: Path, member: str
) -> None:
    archive = tmp_path / "assay-x.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("assay-x/report.txt", "ok")
        zf.writestr(member, "no")
    with pytest.raises(FetchError, match=f"{member!r} is not under assay-x/"):
        unzip_payload(archive)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["assay-x.zip"]


def test_unzip_replaces_a_link_or_a_file_where_the_payload_goes(
    tmp_path: Path,
) -> None:
    archive = tmp_path / "assay-x.zip"
    archive.write_bytes(_zip("assay-x", "new"))
    target = tmp_path / "assay-x"
    # A broken link is something there, as anything else is.
    target.symlink_to(tmp_path / "gone")
    with pytest.raises(FetchError, match="assay-x exists: pass --force"):
        unzip_payload(archive)
    unzip_payload(archive, force=True)
    assert target.is_dir()
    assert not target.is_symlink()
    # A link to a directory is replaced, never followed.
    shutil.rmtree(target)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "keep.txt").write_text("keep")
    target.symlink_to(elsewhere, target_is_directory=True)
    unzip_payload(archive, force=True)
    assert not target.is_symlink()
    assert (target / "report.txt").read_text() == "new"
    assert (elsewhere / "keep.txt").is_file()
    shutil.rmtree(target)
    target.write_text("a file")
    unzip_payload(archive, force=True)
    assert (target / "report.txt").read_text() == "new"


def test_a_payload_that_cannot_be_put_in_place_is_a_fetch_error(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    archive = tmp_path / "assay-x.zip"
    archive.write_bytes(_zip("assay-x"))
    mocker.patch(
        "transfer.fetch.os.replace",
        side_effect=PermissionError(13, "Permission denied"),
    )
    with pytest.raises(FetchError, match=r"cannot put .*assay-x in place: .*denied"):
        unzip_payload(archive)


def test_a_zip_with_nothing_in_it_is_not_unzipped(tmp_path: Path) -> None:
    archive = tmp_path / "assay-x.zip"
    with zipfile.ZipFile(archive, "w"):
        pass
    with pytest.raises(FetchError, match="holds nothing under assay-x/"):
        unzip_payload(archive)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["assay-x.zip"]


def test_a_zip_that_cannot_be_read_is_a_fetch_error(tmp_path: Path) -> None:
    archive = tmp_path / "assay-x.zip"
    archive.write_bytes(b"not a zip")
    with pytest.raises(FetchError, match=r"cannot unzip .*assay-x\.zip"):
        unzip_payload(archive)


# ── the command ──────────────────────────────────────────────────────────────


def _fetch(caplog: pytest.LogCaptureFixture, *args: str) -> tuple[int, list[str]]:
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        code = main(["fetch-transfer", *args])
    return code, [r.getMessage() for r in caplog.records if r.name == _CLI_LOGGER]


@pytest.fixture(autouse=True)
def _no_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ASSAY_OUTPUT_STORE", raising=False)


def test_runs_are_fetched_by_id_or_name_and_unzipped(
    bucket: _Bucket, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    code, messages = _fetch(
        caplog,
        _URSA_NEW,
        "by-hand.zip",
        f"--store={_URI}",
        f"--dest={tmp_path}",
        "--unzip",
    )
    assert code == 0
    bucket.reach.assert_called_once_with(_URI)
    assert (tmp_path / f"assay-ursa-{_URSA_NEW}" / "report.txt").is_file()
    assert (tmp_path / "by-hand" / "report.txt").is_file()
    assert any(
        m.startswith(f"fetch-transfer: fetched {tmp_path / 'by-hand.zip'} (")
        for m in messages
    )
    assert f"fetch-transfer: unzipped {tmp_path / 'by-hand'}" in messages
    assert len(bucket.listed) == 1  # one listing for every run named


@pytest.mark.usefixtures("bucket")
def test_latest_is_the_newest_run_of_a_platform(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    code, _ = _fetch(
        caplog,
        "--latest",
        "--platform=gaea-c7",
        f"--store={_URI}",
        f"--dest={tmp_path}",
    )
    assert code == 0
    assert [p.name for p in tmp_path.iterdir()] == [f"assay-gaea-c7-{_GAEA}.zip"]
    code, _ = _fetch(caplog, "--latest", f"--store={_URI}", f"--dest={tmp_path}")
    assert code == 0
    assert (tmp_path / f"assay-ursa-{_URSA_NEW}.zip").is_file()


@pytest.mark.usefixtures("bucket")
def test_latest_with_nothing_there_is_an_error(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    code, messages = _fetch(
        caplog,
        "--latest",
        "--platform=gaea-c6",
        f"--store={_URI}",
        f"--dest={tmp_path}",
    )
    assert code == 1
    assert messages[-1] == f"fetch-transfer: no gaea-c6 runs under {_URI}/runs"


@pytest.mark.usefixtures("bucket")
def test_list_shows_run_zips_only_newest_first(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    code, messages = _fetch(
        caplog, "--list", "--platform=ursa", f"--store={_URI}", f"--dest={tmp_path}"
    )
    assert code == 0
    new = _key(_URSA_NEW, f"assay-ursa-{_URSA_NEW}", "bbbbbbbbbbbb")
    old = _key(_URSA_OLD, f"assay-ursa-{_URSA_OLD}", "dddddddddddd")
    assert [m.rsplit(" (", 1)[0] for m in messages] == [
        f"fetch-transfer: assay-ursa-{_URSA_NEW} (ursa, 2026-12-11 10:49 UTC): {_URI}/{new}",
        f"fetch-transfer: assay-ursa-{_URSA_OLD} (ursa, 2026-12-10 09:00 UTC): {_URI}/{old}",
    ]
    assert list(tmp_path.iterdir()) == []
    code, messages = _fetch(caplog, "--list", "--platform=gaea-c6", f"--store={_URI}")
    assert (code, messages) == (
        0,
        [f"fetch-transfer: no gaea-c6 runs under {_URI}/runs"],
    )


def test_the_store_comes_from_the_config_file_then_the_setting(
    bucket: _Bucket,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = tmp_path / "laptop.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "extends": str(
                    Path(__file__).resolve().parents[3] / "config" / "gaea-c7.yaml"
                ),
                "root_dir": str(tmp_path / "root"),
                "outputs": {"store": _URI},
                "transfer": {"s3": {"profile": "assay"}},
            }
        )
    )
    code, _ = _fetch(caplog, "--list", f"--config-file={config}")
    assert code == 0
    assert bucket.listed[-1].profile == "assay"
    monkeypatch.setenv("ASSAY_OUTPUT_STORE", _URI)
    code, _ = _fetch(caplog, "--list")
    assert code == 0
    assert bucket.listed[-1].profile is None
    directory = _directory_store(tmp_path / "store")
    code, messages = _fetch(caplog, "--list", f"--store={directory}")
    assert code == 0
    assert len(messages) == 4


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ([], "pass RUN ..., --latest or --list"),
        (["x", "--latest"], "pass RUN ..., --latest or --list, not more than one"),
        (["--latest", "--list"], "pass RUN ..., --latest or --list, not more than one"),
        (["x", "--platform=ursa"], "--platform applies to --latest and --list"),
        (["../x"], "'../x' is not a plain file name"),
        (["--list", "--store=s3://ufs-chem"], "s3://bucket/prefix"),
        (["--list", "--unzip"], "--unzip, --force and --dry-run apply to fetching"),
    ],
)
def test_arguments_that_do_not_fit_are_refused(
    bucket: _Bucket, caplog: pytest.LogCaptureFixture, args: list[str], message: str
) -> None:
    store = [] if any(a.startswith("--store") for a in args) else [f"--store={_URI}"]
    code, messages = _fetch(caplog, *args, *store)
    assert code == 1
    assert message in messages[-1]
    assert bucket.listed == []


def test_a_config_file_that_does_not_load_is_an_error(
    caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    code, messages = _fetch(
        caplog, "--list", f"--config-file={tmp_path / 'missing.yaml'}"
    )
    assert code == 1
    assert "missing.yaml" in messages[-1]


def test_an_unreachable_bucket_stops_it(
    bucket: _Bucket, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    mocker.patch(
        "transfer.store.check_reachable",
        side_effect=ConnectionError("cannot reach ufs-chem.s3.amazonaws.com:443"),
    )
    code, messages = _fetch(caplog, "--list", f"--store={_URI}")
    assert code == 1
    assert messages[-1] == "fetch-transfer: cannot reach ufs-chem.s3.amazonaws.com:443"
    assert bucket.listed == []


@pytest.mark.usefixtures("bucket")
def test_each_run_is_tried_and_any_failure_fails_the_command(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "by-hand.zip").write_bytes(b"old")
    code, messages = _fetch(
        caplog, "nope", "by-hand", _GAEA, f"--store={_URI}", f"--dest={tmp_path}"
    )
    assert code == 1
    assert (tmp_path / f"assay-gaea-c7-{_GAEA}.zip").is_file()
    assert any(
        m.startswith("fetch-transfer: no run zip of nope under") for m in messages
    )
    assert any(
        m.endswith("by-hand.zip exists: pass --force to replace it") for m in messages
    )


@pytest.mark.usefixtures("bucket")
def test_a_listing_that_fails_is_an_error(
    mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    mocker.patch(
        "transfer.store.ls", side_effect=FileNotFoundError("'aws' not found on PATH")
    )
    code, messages = _fetch(caplog, "--latest", f"--store={_URI}")
    assert code == 1
    assert messages[-1] == (
        f"fetch-transfer: cannot list {_URI}/runs: 'aws' not found on PATH"
    )


@pytest.mark.usefixtures("bucket")
def test_a_dry_run_says_where_each_would_land(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    code, messages = _fetch(
        caplog,
        "by-hand",
        "--unzip",
        "--dry-run",
        f"--store={_URI}",
        f"--dest={tmp_path / 'd'}",
    )
    assert code == 0
    key = _key("01M9KRS9000000000000000000", "by-hand", "eeeeeeeeeeee")
    assert messages[0].startswith(f"dry run: would fetch {_URI}/{key} (")
    assert messages[0].endswith(f") to {tmp_path / 'd' / 'by-hand.zip'}")
    assert messages[1:] == [f"dry run: would unzip it to {tmp_path / 'd' / 'by-hand'}"]
    assert not (tmp_path / "d").exists()


def test_list_reads_every_manifest_in_one_download(
    bucket: _Bucket, caplog: pytest.LogCaptureFixture
) -> None:
    manifests = [
        key.removesuffix(".zip") + ".manifest.json"
        for key in bucket.objects
        if key.startswith("runs/") and key.endswith(".zip") and key.count("/") == 2
    ]
    for key in manifests:
        bucket.objects[key] = (b"{", 0)
    code, messages = _fetch(caplog, "--list", f"--store={_URI}")
    assert code == 0
    assert len(messages) >= 3
    assert all(": manifest unreadable: " in m for m in messages)
    (synced,) = bucket.synced
    assert (synced.source, synced.include) == (f"{_URI}/runs", ["*.manifest.json"])


def test_list_says_why_no_manifest_could_be_read(
    bucket: _Bucket, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    _ = bucket
    mocker.patch(
        "transfer.store.sync", side_effect=FileNotFoundError("'aws' not found on PATH")
    )
    code, messages = _fetch(caplog, "--list", f"--store={_URI}")
    assert code == 0
    assert messages
    assert all(
        m.endswith(": manifest unreadable: 'aws' not found on PATH") for m in messages
    )
