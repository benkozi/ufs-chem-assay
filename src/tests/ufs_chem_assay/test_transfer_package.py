"""The `transfer` package's parts on their own: the `transfer:` section, the
payload's name, and the git destination. The command over them is
test_transfer.py."""

import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError
from pytest_mock import MockerFixture

from applications.base import Stage
from cli.graph import GraphNode, NodeKind, NodeRole, TaskGraph
from cli.layout import RunLayout
from platforms import Platform
from s3_sync import S3ListConfig, S3Object, S3SyncConfig, S3SyncResult
from transfer.config import GitDestinationConfig, S3DestinationConfig, TransferSection
from transfer.destinations import Delivered, DeliveryError, DeliveryOutcome, Payload
from transfer.git import GitDestination
from transfer.payload import (
    default_payload_name,
    human_size,
    is_plain_name,
    payload_files,
)
from transfer.registry import TRANSFER_REGISTRY_CONVENTIONS, configured_destinations
from transfer.s3 import S3Destination, why
from transfer.store import atomic_copy, put_shared


def test_the_section_defaults_to_no_destination_and_a_25_mib_git_limit() -> None:
    section = TransferSection()
    assert section.git.dir is None
    assert section.git.max_mb == 25.0
    assert section.s3.enabled is False
    assert section.s3.max_mb == 1024.0
    assert section.s3.profile is None
    assert configured_destinations(section, _URI) == []


def test_unknown_keys_are_refused() -> None:
    with pytest.raises(ValidationError, match="extra"):
        TransferSection.model_validate({"git": {"directory": "/x"}})


def test_the_git_dir_expands_the_home() -> None:
    git = GitDestinationConfig.model_validate({"dir": "~/transfer"})
    assert git.dir == Path.home() / "transfer"


def test_a_configured_git_dir_is_a_destination(tmp_path: Path) -> None:
    section = TransferSection.model_validate({"git": {"dir": str(tmp_path)}})
    (destination,) = configured_destinations(section, _URI)
    assert isinstance(destination, GitDestination)
    assert destination.kind == "git"
    assert destination.max_mb == 25.0
    assert destination.limit_key == "transfer.git.max_mb"
    assert TRANSFER_REGISTRY_CONVENTIONS.destination_kinds == ("git", "s3")


@pytest.mark.parametrize(
    ("platform", "name"),
    [
        (Platform.URSA, "assay-ursa-01M9JBGXB00000000000000000"),
        (Platform.GAEA_C7, "assay-gaea-c7-01M9JBGXB00000000000000000"),
    ],
)
def test_the_default_payload_name_is_the_platform_and_the_graph_run(
    platform: Platform, name: str
) -> None:
    assert default_payload_name(platform, "01M9JBGXB00000000000000000") == name
    assert is_plain_name(name)


@pytest.mark.parametrize("name", ["../escape", "a/b", "-flag", ".hidden", "a b", ""])
def test_a_name_that_is_not_a_plain_file_name_is_not_plain(name: str) -> None:
    assert not is_plain_name(name)


@pytest.mark.parametrize(
    ("size", "text"),
    [
        (0, "0.0 B"),
        (1536, "1.5 KB"),
        (3 * 1024**2, "3.0 MB"),
        (5 * 1024**4, "5120.0 GB"),
    ],
)
def test_human_size_uses_the_largest_unit_up_to_gb(size: int, text: str) -> None:
    assert human_size(size) == text


def _ok(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess(argv, 0)


def _payload(where: Path, name: str = "assay-x", data: bytes = b"zip") -> Payload:
    """A payload as `transfer` makes one: <where>/<name>.zip."""
    archive = where / f"{name}.zip"
    archive.write_bytes(data)
    return Payload(
        name=name,
        run_id=_RUN,
        root_id=_ROOT,
        archive=archive,
        digest="0123456789ab",
        unzipped=len(data),
        shared=[],
    )


def test_git_plans_the_write_and_the_four_commands(tmp_path: Path) -> None:
    git = GitDestination(GitDestinationConfig(dir=tmp_path, max_mb=None))
    assert git.plan(_payload(tmp_path)) == [
        f"would write {tmp_path / 'assay-x.zip'}",
        "would run `git pull --ff-only`",
        "would run `git add -f -- assay-x.zip`",
        "would run `git commit -m assay-x --only -- assay-x.zip`",
        "would run `git push`",
        "transfer.git.max_mb limit: unlimited",
    ]


def test_git_delivers_a_copy_and_leaves_the_source(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    run = mocker.patch("transfer.git.subprocess.run", side_effect=_ok)
    repo = tmp_path / "repo"
    repo.mkdir()
    payload = _payload(tmp_path)
    git = GitDestination(GitDestinationConfig(dir=repo))
    assert git.taken("assay-x") is None
    assert git.held(payload) is None
    assert git.deliver(payload) == Delivered(location=str(repo / "assay-x.zip"))
    assert (repo / "assay-x.zip").read_bytes() == b"zip"
    assert payload.archive.is_file()
    assert [c.args[0][1] for c in run.call_args_list] == ["add", "commit", "push"]
    assert not list(repo.glob(".*partial"))


def test_git_cannot_write_into_a_missing_directory(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    run = mocker.patch("transfer.git.subprocess.run", side_effect=_ok)
    git = GitDestination(GitDestinationConfig(dir=tmp_path / "missing"))
    with pytest.raises(DeliveryError, match=r"cannot write .*missing/assay-x\.zip"):
        git.deliver(_payload(tmp_path))
    run.assert_not_called()


def test_an_outcome_says_whether_it_was_delivered() -> None:
    assert DeliveryOutcome(
        kind="git", status="delivered", location="/r/a.zip"
    ).delivered
    assert not DeliveryOutcome(kind="git", status="over_limit").delivered


# ── the output-store destination ─────────────────────────────────────────────

_URI = "s3://ufs-chem/assay-output"
_RUN = "01M9JBGXB00000000000000000"
_ROOT = "01M9JBGXB0ROOT000000000000"
_KEY = f"runs/{_RUN}/assay-x.0123456789ab.zip"


def test_an_enabled_store_comes_after_git(tmp_path: Path) -> None:
    section = TransferSection.model_validate(
        {"s3": {"enabled": True, "profile": "assay"}, "git": {"dir": str(tmp_path)}}
    )
    git, s3 = configured_destinations(section, _URI)
    assert (git.kind, s3.kind) == ("git", "s3")
    assert (git.with_plots, s3.with_plots) == (False, True)
    assert s3.max_mb == 1024.0
    assert s3.limit_key == "transfer.s3.max_mb"


def test_the_section_no_longer_takes_a_uri() -> None:
    with pytest.raises(ValidationError, match="extra"):
        TransferSection.model_validate({"s3": {"uri": "s3://ufs-chem/assay-logs"}})


def _s3(profile: str | None = None, store: str = _URI) -> S3Destination:
    return S3Destination(S3DestinationConfig(enabled=True, profile=profile), store)


def _listing(*keys: str) -> list[S3Object]:
    return [
        S3Object(
            uri=f"{_URI}/{key}", size=3, modified=datetime(2026, 12, 14, tzinfo=UTC)
        )
        for key in keys
    ]


def _result(config: S3SyncConfig) -> S3SyncResult:
    return S3SyncResult(argv=config.argv, returncode=0, output="", dry_run=False)


def test_s3_is_prepared_by_reaching_the_bucket(
    mocker: MockerFixture, tmp_path: Path
) -> None:
    reach = mocker.patch("transfer.store.check_reachable")
    _s3().prepare()
    reach.assert_called_once_with(_URI)
    _s3(store=str(tmp_path)).prepare()  # a directory needs no route
    reach.assert_called_once()
    mocker.patch(
        "transfer.store.check_reachable",
        side_effect=ConnectionError("cannot reach ufs-chem.s3.amazonaws.com:443"),
    )
    with pytest.raises(DeliveryError, match="cannot reach ufs-chem"):
        _s3().prepare()


def test_a_run_zip_is_told_apart_by_its_digest_not_its_name() -> None:
    assert _s3().taken("assay-x") is None


def test_s3_lists_the_run_once_for_its_digest(
    mocker: MockerFixture, tmp_path: Path
) -> None:
    ls = mocker.patch(
        "transfer.store.ls",
        return_value=_listing(
            f"runs/{_RUN}/assay-x.ffffffffffff.zip",
            f"runs/{_RUN}/sessions/s/01M9.zip",
            f"runs/{_RUN}/notes.txt",
        ),
    )
    s3 = _s3(profile="assay")
    payload = _payload(tmp_path)
    assert s3.held(payload) is None
    assert s3.held(payload) is None
    (call,) = ls.call_args_list
    assert call.args[0] == S3ListConfig(uri=f"{_URI}/runs/{_RUN}", profile="assay")
    ls.return_value = _listing(_KEY)
    assert _s3().held(payload) == f"{_URI}/{_KEY}"


@pytest.mark.parametrize(
    ("error", "detail"),
    [
        (
            subprocess.CalledProcessError(
                255, ["aws", "s3", "ls"], output="x\nUnable to locate credentials\n"
            ),
            "aws s3 ls exited 255: Unable to locate credentials",
        ),
        (FileNotFoundError("'aws' not found on PATH"), "'aws' not found on PATH"),
        (
            subprocess.TimeoutExpired(["aws", "s3", "ls"], 60),
            "aws s3 ls timed out after 60 seconds",
        ),
    ],
)
def test_s3_failures_are_delivery_errors(
    mocker: MockerFixture, tmp_path: Path, error: Exception, detail: str
) -> None:
    mocker.patch("transfer.store.ls", side_effect=error)
    with pytest.raises(
        DeliveryError, match=f"cannot list {_URI}/runs/{_RUN}: {detail}"
    ):
        _s3().held(_payload(tmp_path))


def test_why_reads_the_failed_command() -> None:
    timeout = subprocess.TimeoutExpired(["aws"], 5)
    assert why(timeout) == "aws s3 sync timed out after 5 seconds"
    failed = subprocess.CalledProcessError(1, "aws s3 sync", output="")
    assert why(failed) == "aws s3 sync exited 1"


def test_s3_plans_the_digest_the_upload_and_the_shared_files(
    mocker: MockerFixture, tmp_path: Path
) -> None:
    mocker.patch("transfer.store.ls", return_value=[])
    payload = _payload(tmp_path)
    assert _s3(profile="assay").plan(payload) == [
        (
            f"digest 0123456789ab: would upload assay-x.zip (3 B) as {_URI}/{_KEY} "
            "(aws profile assay)"
        ),
        f"would upload its manifest as {_URI}/{_KEY.removesuffix('.zip')}.manifest.json",
        f"would copy 0 shared file(s) of the root to {_URI}/roots/{_ROOT}",
        "transfer.s3.max_mb limit: 1024.0 MiB",
    ]
    mocker.patch("transfer.store.ls", return_value=_listing(_KEY))
    assert _s3().plan(payload)[0] == (
        f"digest 0123456789ab: already held as {_URI}/{_KEY}; nothing would be uploaded"
    )


def test_s3_uploads_the_zip_under_its_digest_and_the_shared_files_raw(
    mocker: MockerFixture, tmp_path: Path
) -> None:
    mocker.patch("transfer.store.ls", return_value=[])
    seen: list[tuple[S3SyncConfig, dict[str, bytes]]] = []

    def upload(config: S3SyncConfig) -> S3SyncResult:
        assert isinstance(config.source, Path)
        files = {
            p.relative_to(config.source).as_posix(): p.read_bytes()
            for p in config.source.rglob("*")
            if p.is_file()
        }
        seen.append((config, files))
        return _result(config)

    mocker.patch("transfer.store.sync", side_effect=upload)
    history = tmp_path / "benchmarks.csv"
    history.write_text("rows\n")
    payload = _payload(tmp_path).model_copy(
        update={"shared": [(history, Path("oneapi/tests/a/benchmarks.csv"))]}
    )
    delivered = _s3(profile="assay").deliver(payload)
    assert delivered == Delivered(location=f"{_URI}/{_KEY}", uploaded=True)
    (zipped, zip_files), (shared, shared_files) = seen
    assert zipped.destination == f"{_URI}/runs/{_RUN}"
    assert (zipped.exclude, zipped.include) == (["*"], ["assay-x.0123456789ab.zip"])
    assert zip_files == {"assay-x.0123456789ab.zip": b"zip"}
    assert (zipped.profile, zipped.delete, zipped.only_show_errors) == (
        "assay",
        False,
        True,
    )
    assert shared.destination == f"{_URI}/roots/{_ROOT}"
    assert (shared.exclude, shared.include, shared.delete) == ([], [], False)
    assert shared_files == {"oneapi/tests/a/benchmarks.csv": b"rows\n"}


def test_a_held_run_sends_only_the_shared_files(
    mocker: MockerFixture, tmp_path: Path
) -> None:
    mocker.patch("transfer.store.ls", return_value=_listing(_KEY))
    sync = mocker.patch("transfer.store.sync")
    delivered = _s3().deliver(_payload(tmp_path))
    assert delivered == Delivered(location=f"{_URI}/{_KEY}", uploaded=False)
    sync.assert_not_called()  # no shared files either


def test_a_failed_upload_is_a_delivery_error(
    mocker: MockerFixture, tmp_path: Path
) -> None:
    mocker.patch("transfer.store.ls", return_value=[])
    mocker.patch(
        "transfer.store.sync",
        side_effect=subprocess.CalledProcessError(
            1, ["aws", "s3", "sync"], output="AccessDenied\n"
        ),
    )
    with pytest.raises(
        DeliveryError,
        match=f"cannot upload to {_URI}/{_KEY}: aws s3 sync exited 1: AccessDenied",
    ):
        _s3().deliver(_payload(tmp_path))


def test_a_directory_store_keeps_every_zip_and_shared_file(tmp_path: Path) -> None:
    store = tmp_path / "store"
    s3 = _s3(store=str(store))
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    history = tmp_path / "benchmarks.csv"
    history.write_text("rows\n")
    payload = _payload(scratch).model_copy(
        update={"shared": [(history, Path("tests/a/benchmarks.csv"))]}
    )
    assert s3.deliver(payload).uploaded
    assert (store / _KEY).read_bytes() == b"zip"
    assert (store / f"roots/{_ROOT}/tests/a/benchmarks.csv").read_text() == "rows\n"
    changed = payload.model_copy(update={"digest": "ba9876543210"})
    assert _s3(store=str(store)).deliver(changed).uploaded
    assert sorted(p.name for p in (store / "runs" / _RUN).iterdir()) == [
        "assay-x.0123456789ab.zip",
        "assay-x.ba9876543210.zip",
    ]
    assert not list(store.rglob(".*partial"))


def _carried(
    node_id: str, role: NodeRole, *, log: Path | None, test_run_id: str | None = None
) -> GraphNode:
    return GraphNode(
        id=node_id,
        script=f"{node_id}.sh",
        role=role,
        stage=Stage.TEST if role is NodeRole.TEST else Stage.BUILD,
        application="cece",
        toolchain=None,
        build=None,
        session=None,
        kind=NodeKind.LOCAL,
        log=log,
        run_id="01JEARLIER",
        test_run_id=test_run_id,
    )


def test_a_payload_takes_only_what_the_graph_names_and_the_root_holds(
    tmp_path: Path,
) -> None:
    # A run whose directory is gone (cleaned) contributes nothing of its
    # own; of what it carried over, only files that exist under the root:
    # not a log outside it, not a node without a log, not a test run never
    # started or no longer there. A tests root's history only once.
    root = tmp_path / "root"
    earlier = RunLayout(root_dir=root, run_id="01JEARLIER")
    earlier.logs_dir.mkdir(parents=True)
    (earlier.logs_dir / "build.log").write_text("built\n")
    outside = tmp_path / "elsewhere.log"
    outside.write_text("not the root's\n")
    (root / "tests" / "cece").mkdir(parents=True)
    (root / "tests" / "cece" / "benchmarks.csv").write_text("history\n")
    graph = TaskGraph(
        run_id="01JGONE",
        created_at=datetime.now(UTC),
        previous_nodes={
            "build": _carried(
                "build", NodeRole.BUILD, log=earlier.logs_dir / "build.log"
            ),
            "elsewhere": _carried("elsewhere", NodeRole.BUILD, log=outside),
            "silent": _carried("silent", NodeRole.BUILD, log=None),
            "never": _carried("never", NodeRole.TEST, log=None),
            "gone": _carried("gone", NodeRole.TEST, log=None, test_run_id="01JGONERUN"),
        },
    )
    assert [str(under) for _path, under in payload_files(root, graph, [root])] == [
        "runs/01JEARLIER/logs/build.log",
        "tests/cece/benchmarks.csv",
    ]


def test_git_cannot_write_a_copy_it_cannot_finish(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    run = mocker.patch("transfer.git.subprocess.run", side_effect=_ok)
    mocker.patch(
        "transfer.git.atomic_copy", side_effect=OSError(28, "No space left on device")
    )
    repo = tmp_path / "repo"
    repo.mkdir()
    git = GitDestination(GitDestinationConfig(dir=repo))
    with pytest.raises(
        DeliveryError, match=r"cannot write .*assay-x\.zip: No space left on device"
    ):
        git.deliver(_payload(tmp_path))
    run.assert_not_called()


def test_git_failing_to_start_is_a_delivery_error(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    mocker.patch(
        "transfer.git.subprocess.run",
        side_effect=FileNotFoundError(2, "No such file or directory"),
    )
    git = GitDestination(GitDestinationConfig(dir=tmp_path / "missing"))
    with pytest.raises(
        DeliveryError,
        match=r"`git pull --ff-only` failed \(No such file or directory\) in .*missing",
    ):
        git.prepare()


def test_s3_plans_only_when_the_bucket_is_reachable(
    mocker: MockerFixture, tmp_path: Path
) -> None:
    mocker.patch(
        "transfer.store.check_reachable",
        side_effect=ConnectionError("cannot reach ufs-chem.s3.amazonaws.com:443"),
    )
    ls = mocker.patch("transfer.store.ls")
    with pytest.raises(DeliveryError, match="cannot reach ufs-chem"):
        _s3().plan(_payload(tmp_path))
    ls.assert_not_called()


def test_an_atomic_copy_replaces_the_target_whole(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    source, target = tmp_path / "new.csv", tmp_path / "store" / "benchmarks.csv"
    source.write_text("new\n")
    target.parent.mkdir()
    target.write_text("old\n")

    def halfway(_src: str, dst: str, **_kw: object) -> None:
        Path(dst).write_text("ne")
        raise OSError(28, "No space left on device")

    copy = mocker.patch("transfer.store.shutil.copy2", side_effect=halfway)
    with pytest.raises(OSError, match="No space left"):
        atomic_copy(source, target)
    assert target.read_text() == "old\n"
    assert sorted(p.name for p in target.parent.iterdir()) == ["benchmarks.csv"]
    mocker.stopall()
    atomic_copy(source, target)
    atomic_copy(source, target)
    assert target.read_text() == "new\n"
    assert sorted(p.name for p in target.parent.iterdir()) == ["benchmarks.csv"]
    _ = copy


def test_two_atomic_copies_never_share_a_scratch_file(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    source, target = tmp_path / "a.zip", tmp_path / "out" / "a.zip"
    source.write_bytes(b"zip")
    real = shutil.copy2
    scratch: list[str] = []

    def seen(src: str, dst: str, **kw: object) -> object:
        scratch.append(dst)
        return real(src, dst)

    mocker.patch("transfer.store.shutil.copy2", side_effect=seen)
    atomic_copy(source, target)
    atomic_copy(source, target)
    assert len(set(scratch)) == 2
    assert all(Path(p).name.startswith(".a.zip.") for p in scratch)


def test_shared_files_reach_a_directory_store_whole(tmp_path: Path) -> None:
    history = tmp_path / "benchmarks.csv"
    history.write_text("rows\n")
    store = tmp_path / "store"
    prefix = put_shared(
        str(store),
        "ROOT",
        [(history, Path("oneapi/tests/catchem/benchmarks.csv"))],
        profile=None,
    )
    shared = store / "roots" / "ROOT" / "oneapi" / "tests" / "catchem"
    assert prefix == str(store / "roots" / "ROOT")
    assert (shared / "benchmarks.csv").read_text() == "rows\n"
    assert sorted(p.name for p in shared.iterdir()) == ["benchmarks.csv"]
