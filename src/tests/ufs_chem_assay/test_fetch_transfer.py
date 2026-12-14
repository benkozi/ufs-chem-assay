"""`ufs-chem-assay fetch-transfer` and the pieces under it: payload names
(transfer/payload.py), the S3 listing (transfer/s3.py) and the download
side (transfer/fetch.py). `aws` is never run: `_Bucket` stands in for
`s3_sync.sync` on one bucket, and test_transfer_s3_live.py makes the same
round trip against the real one."""

from __future__ import annotations

import fnmatch
import logging
import subprocess
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError
from pytest_mock import MockerFixture

from cli.main import main
from logs import LOGGER_NAME
from platforms import Platform
from s3_sync import S3SyncConfig, S3SyncResult
from settings import Settings
from transfer.fetch import FetchError, fetch_payload, list_payloads, unzip_payload
from transfer.payload import PayloadName
from transfer.s3 import list_keys

_CLI_LOGGER = f"{LOGGER_NAME}.cli"
_URI = "s3://ufs-chem/assay-logs"


def _zip(name: str, body: str = "report") -> bytes:
    """A payload's bytes: <name>/report.txt."""
    path = Path(f"/dev/null/{name}")  # only its name is used
    import io

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr(f"{path.name}/report.txt", body)
    return buffer.getvalue()


class _Bucket:
    """`aws s3 sync` on one bucket, in memory: keys are paths under the
    bucket; filters apply in order (exclude then include), as aws does."""

    def __init__(self, mocker: MockerFixture, objects: dict[str, bytes]) -> None:
        self.objects = dict(objects)
        self.calls: list[S3SyncConfig] = []
        for target in ("transfer.s3.sync", "transfer.fetch.sync"):
            mocker.patch(target, side_effect=self._sync)
        self.reach = mocker.patch("transfer.fetch.check_reachable")

    @staticmethod
    def _wanted(relative: str, config: S3SyncConfig) -> bool:
        keep = True
        for pattern in config.exclude:
            if fnmatch.fnmatchcase(relative, pattern):
                keep = False
        for pattern in config.include:
            if fnmatch.fnmatchcase(relative, pattern):
                keep = True
        return keep

    def _sync(self, config: S3SyncConfig) -> S3SyncResult:
        self.calls.append(config)
        assert isinstance(config.source, str)
        assert isinstance(config.destination, Path)
        prefix = config.source.removeprefix("s3://ufs-chem/") + "/"
        lines = []
        for key, data in sorted(self.objects.items()):
            if not key.startswith(prefix):
                continue
            relative = key[len(prefix) :]
            if not self._wanted(relative, config):
                continue
            target = config.destination / relative
            if config.dry_run:
                lines.append(f"(dryrun) download: s3://ufs-chem/{key} to {target}\n")
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
        return S3SyncResult(
            argv=config.argv,
            returncode=0,
            output="".join(lines),
            dry_run=config.dry_run,
        )


_NAMES = [
    "assay-logs/assay-ursa-01M9FJWKM00000000000000000.zip",
    "assay-logs/assay-gaea-c7-01M9J1VF000000000000000000.zip",
    "assay-logs/assay-ursa-01M9JBGXB00000000000000000.zip",
    "assay-logs/by-hand.zip",
    "assay-logs/notes.txt",
    "assay-logs/old/assay-ursa-01M8QEDC000000000000000000.zip",
    "assay-output/assay-ursa-01M9KRS9000000000000000000.zip",
]


@pytest.fixture
def bucket(mocker: MockerFixture) -> _Bucket:
    return _Bucket(mocker, {key: _zip(Path(key).stem) for key in _NAMES})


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


def test_list_keys_keeps_only_the_prefixs_own_matching_keys(bucket: _Bucket) -> None:
    assert list_keys(_URI, "*.zip", profile=None) == [
        "assay-gaea-c7-01M9J1VF000000000000000000.zip",
        "assay-ursa-01M9FJWKM00000000000000000.zip",
        "assay-ursa-01M9JBGXB00000000000000000.zip",
        "by-hand.zip",
    ]
    (config,) = bucket.calls
    assert (config.dry_run, config.exclude, config.include) == (True, ["*"], ["*.zip"])


def test_list_payloads_is_newest_first_and_filters_by_platform(bucket: _Bucket) -> None:
    every = list_payloads(_URI, profile="assay")
    assert [p.name for p in every] == [
        "assay-ursa-01M9JBGXB00000000000000000",
        "assay-gaea-c7-01M9J1VF000000000000000000",
        "assay-ursa-01M9FJWKM00000000000000000",
        "by-hand",
    ]
    assert bucket.calls[0].profile == "assay"
    ursa = list_payloads(_URI, profile=None, platform=Platform.URSA)
    assert [p.name for p in ursa] == [
        "assay-ursa-01M9JBGXB00000000000000000",
        "assay-ursa-01M9FJWKM00000000000000000",
    ]


# ── fetching ─────────────────────────────────────────────────────────────────


def test_fetch_downloads_one_payload_and_leaves_no_scratch(
    bucket: _Bucket, tmp_path: Path
) -> None:
    dest = tmp_path / "fetched"
    path = fetch_payload(
        _URI, "assay-ursa-01M9JBGXB00000000000000000", dest, profile=None
    )
    assert path == dest / "assay-ursa-01M9JBGXB00000000000000000.zip"
    assert (
        path.read_bytes()
        == bucket.objects["assay-logs/assay-ursa-01M9JBGXB00000000000000000.zip"]
    )
    assert sorted(p.name for p in dest.iterdir()) == [
        "assay-ursa-01M9JBGXB00000000000000000.zip"
    ]
    (config,) = bucket.calls
    assert (config.exclude, config.include) == (
        ["*"],
        ["assay-ursa-01M9JBGXB00000000000000000.zip"],
    )


@pytest.mark.usefixtures("bucket")
def test_fetching_a_missing_payload_names_the_newest(tmp_path: Path) -> None:
    with pytest.raises(
        FetchError, match=r"no s3://ufs-chem/assay-logs/nope\.zip"
    ) as caught:
        fetch_payload(_URI, "nope", tmp_path, profile=None)
    assert (
        "newest: assay-ursa-01M9JBGXB00000000000000000, assay-gaea-c7-01M9J1VF000000000000000000"
        in str(caught.value)
    )
    assert list(tmp_path.iterdir()) == []


def test_an_existing_payload_is_refused_unless_forced(
    bucket: _Bucket, tmp_path: Path
) -> None:
    (tmp_path / "by-hand.zip").write_bytes(b"old")
    with pytest.raises(FetchError, match=r"by-hand\.zip exists: pass --force"):
        fetch_payload(_URI, "by-hand", tmp_path, profile=None)
    assert bucket.calls == []
    path = fetch_payload(_URI, "by-hand", tmp_path, profile=None, force=True)
    assert path.read_bytes() == bucket.objects["assay-logs/by-hand.zip"]


def test_a_dry_run_checks_the_payload_and_writes_nothing(
    bucket: _Bucket, tmp_path: Path
) -> None:
    dest = tmp_path / "not-yet"
    path = fetch_payload(_URI, "by-hand", dest, profile=None, dry_run=True)
    assert path == dest / "by-hand.zip"
    assert not dest.exists()
    assert bucket.calls[0].dry_run
    with pytest.raises(FetchError, match=r"no s3://ufs-chem/assay-logs/nope\.zip"):
        fetch_payload(_URI, "nope", dest, profile=None, dry_run=True)


@pytest.mark.parametrize(
    ("error", "detail"),
    [
        (
            subprocess.CalledProcessError(
                255, ["aws"], output="Unable to locate credentials\n"
            ),
            "aws s3 sync exited 255: Unable to locate credentials",
        ),
        (FileNotFoundError("'aws' not found on PATH"), "'aws' not found on PATH"),
    ],
)
def test_sync_failures_are_fetch_errors(
    mocker: MockerFixture, tmp_path: Path, error: Exception, detail: str
) -> None:
    mocker.patch("transfer.fetch.sync", side_effect=error)
    mocker.patch("transfer.s3.sync", side_effect=error)
    with pytest.raises(FetchError, match=f"cannot fetch {_URI}/x.zip: {detail}"):
        fetch_payload(_URI, "x", tmp_path, profile=None)
    with pytest.raises(FetchError, match=f"cannot fetch {_URI}/x.zip: {detail}"):
        fetch_payload(_URI, "x", tmp_path, profile=None, dry_run=True)
    with pytest.raises(FetchError, match=f"cannot list {_URI}: {detail}"):
        list_payloads(_URI, profile=None)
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


# ── the setting ──────────────────────────────────────────────────────────────


def test_the_transfer_s3_uri_setting_is_empty_or_a_bucket_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ASSAY_TRANSFER_S3_URI", raising=False)
    assert Settings().transfer_s3_uri is None
    monkeypatch.setenv("ASSAY_TRANSFER_S3_URI", "")
    assert Settings().transfer_s3_uri is None
    monkeypatch.setenv("ASSAY_TRANSFER_S3_URI", f"{_URI}/")
    assert Settings().transfer_s3_uri == _URI
    monkeypatch.setenv("ASSAY_TRANSFER_S3_URI", "s3://ufs-chem")
    with pytest.raises(ValidationError, match=r"s3://bucket/prefix"):
        Settings()


# ── the command ──────────────────────────────────────────────────────────────


def _fetch(caplog: pytest.LogCaptureFixture, *args: str) -> tuple[int, list[str]]:
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        code = main(["fetch-transfer", *args])
    return code, [r.getMessage() for r in caplog.records if r.name == _CLI_LOGGER]


@pytest.fixture(autouse=True)
def _no_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ASSAY_TRANSFER_S3_URI", raising=False)


def test_names_are_fetched_and_unzipped(
    bucket: _Bucket, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    code, messages = _fetch(
        caplog,
        "assay-ursa-01M9JBGXB00000000000000000",
        "by-hand.zip",
        f"--uri={_URI}",
        f"--dest={tmp_path}",
        "--unzip",
    )
    assert code == 0
    bucket.reach.assert_called_once_with(_URI)
    assert (tmp_path / "assay-ursa-01M9JBGXB00000000000000000" / "report.txt").is_file()
    assert (tmp_path / "by-hand" / "report.txt").is_file()
    assert any(
        m.startswith(f"fetch-transfer: fetched {tmp_path / 'by-hand.zip'} (")
        for m in messages
    )
    assert f"fetch-transfer: unzipped {tmp_path / 'by-hand'}" in messages


@pytest.mark.usefixtures("bucket")
def test_latest_is_the_newest_of_a_platform(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    code, _ = _fetch(
        caplog, "--latest", "--platform=gaea-c7", f"--uri={_URI}", f"--dest={tmp_path}"
    )
    assert code == 0
    assert [p.name for p in tmp_path.iterdir()] == [
        "assay-gaea-c7-01M9J1VF000000000000000000.zip"
    ]
    code, _ = _fetch(caplog, "--latest", f"--uri={_URI}", f"--dest={tmp_path}")
    assert code == 0
    assert (tmp_path / "assay-ursa-01M9JBGXB00000000000000000.zip").is_file()


@pytest.mark.usefixtures("bucket")
def test_latest_with_nothing_there_is_an_error(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    code, messages = _fetch(
        caplog, "--latest", "--platform=gaea-c6", f"--uri={_URI}", f"--dest={tmp_path}"
    )
    assert code == 1
    assert messages[-1] == f"fetch-transfer: no gaea-c6 payloads at {_URI}"


@pytest.mark.usefixtures("bucket")
def test_list_names_each_payload_and_downloads_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    code, messages = _fetch(caplog, "--list", f"--uri={_URI}", f"--dest={tmp_path}")
    assert code == 0
    assert messages == [
        "fetch-transfer: assay-ursa-01M9JBGXB00000000000000000 (ursa, 2026-12-11 10:49 UTC)",
        (
            "fetch-transfer: assay-gaea-c7-01M9J1VF000000000000000000 "
            "(gaea-c7, 2026-12-11 08:00 UTC)"
        ),
        "fetch-transfer: assay-ursa-01M9FJWKM00000000000000000 (ursa, 2026-12-10 09:00 UTC)",
        "fetch-transfer: by-hand (no platform or graph run)",
    ]
    assert list(tmp_path.iterdir()) == []
    code, messages = _fetch(caplog, "--list", "--platform=gaea-c6", f"--uri={_URI}")
    assert (code, messages) == (0, [f"fetch-transfer: no gaea-c6 payloads at {_URI}"])


def test_the_location_comes_from_the_config_file_then_the_setting(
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
                "transfer": {"s3": {"uri": _URI, "profile": "assay"}},
            }
        )
    )
    code, _ = _fetch(caplog, "--list", f"--config-file={config}")
    assert code == 0
    assert bucket.calls[-1].profile == "assay"
    monkeypatch.setenv("ASSAY_TRANSFER_S3_URI", _URI)
    code, _ = _fetch(caplog, "--list")
    assert code == 0
    assert bucket.calls[-1].profile is None


def test_without_a_location_it_is_an_error(
    caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    code, messages = _fetch(caplog, "--list")
    assert code == 1
    assert messages[-1] == (
        "fetch-transfer: no S3 location: pass --uri or --config-file "
        "(with transfer.s3.uri), or set ASSAY_TRANSFER_S3_URI"
    )
    config = tmp_path / "laptop.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "extends": str(
                    Path(__file__).resolve().parents[3] / "config" / "gaea-c7.yaml"
                ),
                "root_dir": str(tmp_path / "root"),
            }
        )
    )
    code, messages = _fetch(caplog, "--list", f"--config-file={config}")
    assert code == 1
    assert "no S3 location" in messages[-1]


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ([], "pass NAME ..., --latest or --list"),
        (["x", "--latest"], "pass NAME ..., --latest or --list, not more than one"),
        (
            ["--latest", "--list"],
            "pass NAME ..., --latest or --list, not more than one",
        ),
        (["x", "--platform=ursa"], "--platform applies to --latest and --list"),
        (["../x"], "'../x' is not a plain file name"),
        (["--list", "--uri=s3://ufs-chem"], "s3://bucket/prefix"),
        (["--list", "--unzip"], "--unzip, --force and --dry-run apply to fetching"),
    ],
)
def test_arguments_that_do_not_fit_are_refused(
    bucket: _Bucket, caplog: pytest.LogCaptureFixture, args: list[str], message: str
) -> None:
    uri = [] if any(a.startswith("--uri") for a in args) else [f"--uri={_URI}"]
    code, messages = _fetch(caplog, *args, *uri)
    assert code == 1
    assert message in messages[-1]
    assert bucket.calls == []


def test_a_config_file_that_does_not_load_is_an_error(
    caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    code, messages = _fetch(
        caplog, "--list", f"--config-file={tmp_path / 'missing.yaml'}"
    )
    assert code == 1
    assert "missing.yaml" in messages[-1]


@pytest.mark.usefixtures("bucket")
def test_an_unreachable_bucket_stops_it(
    mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    mocker.patch(
        "transfer.fetch.check_reachable",
        side_effect=ConnectionError("cannot reach ufs-chem.s3.amazonaws.com:443"),
    )
    code, messages = _fetch(caplog, "--list", f"--uri={_URI}")
    assert code == 1
    assert messages[-1] == "fetch-transfer: cannot reach ufs-chem.s3.amazonaws.com:443"


@pytest.mark.usefixtures("bucket")
def test_each_name_is_tried_and_any_failure_fails_the_command(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    code, messages = _fetch(
        caplog, "nope", "by-hand", f"--uri={_URI}", f"--dest={tmp_path}"
    )
    assert code == 1
    assert (tmp_path / "by-hand.zip").is_file()
    assert any(m.startswith(f"fetch-transfer: no {_URI}/nope.zip") for m in messages)


def test_a_listing_that_fails_is_an_error(
    mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    mocker.patch("transfer.fetch.check_reachable")
    mocker.patch(
        "transfer.s3.sync", side_effect=FileNotFoundError("'aws' not found on PATH")
    )
    code, messages = _fetch(caplog, "--latest", f"--uri={_URI}")
    assert code == 1
    assert (
        messages[-1] == f"fetch-transfer: cannot list {_URI}: 'aws' not found on PATH"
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
        f"--uri={_URI}",
        f"--dest={tmp_path / 'd'}",
    )
    assert code == 0
    assert messages == [
        f"dry run: would fetch {_URI}/by-hand.zip to {tmp_path / 'd' / 'by-hand.zip'}",
        f"dry run: would unzip it to {tmp_path / 'd' / 'by-hand'}",
    ]
    assert not (tmp_path / "d").exists()


@pytest.mark.usefixtures("bucket")
def test_from_names_the_only_fetchable_destination(
    caplog: pytest.LogCaptureFixture,
) -> None:
    code, _ = _fetch(caplog, "--list", "--from=s3", f"--uri={_URI}")
    assert code == 0
    with pytest.raises(SystemExit):
        main(["fetch-transfer", "--list", "--from=git", f"--uri={_URI}"])
