"""The `transfer` package's parts on their own: the `transfer:` section, the
payload's name, and the git destination. The command over them is
test_transfer.py."""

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
from s3_sync import S3SyncConfig, S3SyncResult
from transfer.config import GitDestinationConfig, S3DestinationConfig, TransferSection
from transfer.destinations import DeliveryError, DeliveryOutcome
from transfer.git import GitDestination
from transfer.payload import (
    default_payload_name,
    human_size,
    is_plain_name,
    payload_files,
)
from transfer.registry import DESTINATION_KINDS, configured_destinations
from transfer.s3 import S3Destination


def test_the_section_defaults_to_no_destination_and_a_25_mib_git_limit() -> None:
    section = TransferSection()
    assert section.git.dir is None
    assert section.git.max_mb == 25.0
    assert section.s3.uri is None
    assert section.s3.max_mb == 1024.0
    assert section.s3.profile is None
    assert configured_destinations(section) == []


def test_unknown_keys_are_refused() -> None:
    with pytest.raises(ValidationError, match="extra"):
        TransferSection.model_validate({"git": {"directory": "/x"}})


def test_the_git_dir_expands_the_home() -> None:
    git = GitDestinationConfig.model_validate({"dir": "~/transfer"})
    assert git.dir == Path.home() / "transfer"


def test_a_configured_git_dir_is_a_destination(tmp_path: Path) -> None:
    section = TransferSection.model_validate({"git": {"dir": str(tmp_path)}})
    (destination,) = configured_destinations(section)
    assert isinstance(destination, GitDestination)
    assert destination.kind == "git"
    assert destination.max_mb == 25.0
    assert destination.limit_key == "transfer.git.max_mb"
    assert DESTINATION_KINDS == ("git", "s3")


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


def test_git_plans_the_write_and_the_four_commands(tmp_path: Path) -> None:
    git = GitDestination(GitDestinationConfig(dir=tmp_path, max_mb=None))
    assert git.plan("assay-x") == [
        f"would write {tmp_path / 'assay-x.zip'}",
        "would run `git pull --ff-only`",
        "would run `git add -f -- assay-x.zip`",
        "would run `git commit -m assay-x`",
        "would run `git push`",
        "transfer.git.max_mb limit: unlimited",
    ]


def test_git_delivers_a_copy_and_leaves_the_source(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    run = mocker.patch("transfer.git.subprocess.run", side_effect=_ok)
    repo = tmp_path / "repo"
    repo.mkdir()
    payload = tmp_path / "assay-x.zip"
    payload.write_bytes(b"zip")
    git = GitDestination(GitDestinationConfig(dir=repo))
    assert git.taken("assay-x") is None
    assert git.deliver(payload) == str(repo / "assay-x.zip")
    assert (repo / "assay-x.zip").read_bytes() == b"zip"
    assert payload.is_file()
    assert [c.args[0][1] for c in run.call_args_list] == ["add", "commit", "push"]
    assert not list(repo.glob(".*partial"))


def test_git_cannot_write_into_a_missing_directory(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    run = mocker.patch("transfer.git.subprocess.run", side_effect=_ok)
    payload = tmp_path / "assay-x.zip"
    payload.write_bytes(b"zip")
    git = GitDestination(GitDestinationConfig(dir=tmp_path / "missing"))
    with pytest.raises(DeliveryError, match=r"cannot write .*missing/assay-x\.zip"):
        git.deliver(payload)
    run.assert_not_called()


def test_an_outcome_says_whether_it_was_delivered() -> None:
    assert DeliveryOutcome(
        kind="git", status="delivered", location="/r/a.zip"
    ).delivered
    assert not DeliveryOutcome(kind="git", status="over_limit").delivered


# ── the S3 destination ───────────────────────────────────────────────────────

_URI = "s3://ufs-chem/assay-logs"


@pytest.mark.parametrize(
    ("given", "kept"),
    [(_URI, _URI), (f"{_URI}/", _URI), ("s3://ufs-chem/a/b/", "s3://ufs-chem/a/b")],
)
def test_the_s3_uri_is_a_prefix_without_its_trailing_slash(
    given: str, kept: str
) -> None:
    assert S3DestinationConfig(uri=given).uri == kept


@pytest.mark.parametrize(
    "uri", ["s3://ufs-chem", "s3://ufs-chem/", "/a/directory", "s3://Bad_Bucket/x", ""]
)
def test_an_s3_uri_that_is_not_a_bucket_prefix_is_refused(uri: str) -> None:
    with pytest.raises(ValidationError, match=r"s3://bucket/prefix"):
        S3DestinationConfig(uri=uri)


def test_configured_destinations_come_in_registry_order(tmp_path: Path) -> None:
    section = TransferSection.model_validate(
        {"s3": {"uri": _URI, "profile": "assay"}, "git": {"dir": str(tmp_path)}}
    )
    git, s3 = configured_destinations(section)
    assert (git.kind, s3.kind) == ("git", "s3")
    assert s3.max_mb == 1024.0
    assert s3.limit_key == "transfer.s3.max_mb"


def _s3(profile: str | None = None) -> S3Destination:
    return S3Destination(S3DestinationConfig(uri=_URI, profile=profile))


def _result(config: S3SyncConfig, output: str = "") -> S3SyncResult:
    return S3SyncResult(
        argv=config.argv, returncode=0, output=output, dry_run=config.dry_run
    )


def test_s3_is_prepared_by_reaching_the_bucket(mocker: MockerFixture) -> None:
    reach = mocker.patch("transfer.s3.check_reachable")
    _s3().prepare()
    reach.assert_called_once_with(_URI)
    mocker.patch(
        "transfer.s3.check_reachable",
        side_effect=ConnectionError("cannot reach ufs-chem.s3.amazonaws.com:443"),
    )
    with pytest.raises(DeliveryError, match="cannot reach ufs-chem"):
        _s3().prepare()


def test_s3_plans_the_check_and_the_upload() -> None:
    assert _s3(profile="assay").plan("assay-x") == [
        f"would check that {_URI}/assay-x.zip does not exist",
        f"would upload assay-x.zip as {_URI}/assay-x.zip (aws profile assay)",
        "transfer.s3.max_mb limit: 1024.0 MiB",
    ]
    assert _s3().plan("assay-x")[1] == f"would upload assay-x.zip as {_URI}/assay-x.zip"


def test_s3_lists_the_name_with_a_dry_run_download(mocker: MockerFixture) -> None:
    mocker.patch("transfer.s3.check_reachable")
    seen: list[S3SyncConfig] = []

    def listing(config: S3SyncConfig) -> S3SyncResult:
        seen.append(config)
        assert isinstance(config.destination, Path)
        assert not any(config.destination.iterdir())  # an empty scratch directory
        return _result(config)

    mocker.patch("transfer.s3.sync", side_effect=listing)
    assert _s3(profile="assay").taken("assay-x") is None
    (config,) = seen
    assert (config.source, config.dry_run) == (_URI, True)
    assert (config.exclude, config.include) == (["*"], ["assay-x.zip"])
    assert config.profile == "assay"


def test_s3_says_when_the_name_is_taken(mocker: MockerFixture) -> None:
    mocker.patch("transfer.s3.check_reachable")
    mocker.patch(
        "transfer.s3.sync",
        side_effect=lambda config: _result(
            config, f"(dryrun) download: {_URI}/assay-x.zip to /tmp/x/assay-x.zip\n"
        ),
    )
    assert _s3().taken("assay-x") == f"{_URI}/assay-x.zip already exists"


@pytest.mark.parametrize(
    ("error", "detail"),
    [
        (
            subprocess.CalledProcessError(
                255, ["aws"], output="x\nUnable to locate credentials\n"
            ),
            "aws s3 sync exited 255: Unable to locate credentials",
        ),
        (FileNotFoundError("'aws' not found on PATH"), "'aws' not found on PATH"),
        (subprocess.TimeoutExpired(["aws"], 60), "timed out after 60 seconds"),
    ],
)
def test_s3_failures_are_delivery_errors(
    mocker: MockerFixture, tmp_path: Path, error: Exception, detail: str
) -> None:
    mocker.patch("transfer.s3.check_reachable")
    mocker.patch("transfer.s3.sync", side_effect=error)
    with pytest.raises(
        DeliveryError, match=f"cannot check {_URI}/assay-x.zip: .*{detail}"
    ):
        _s3().taken("assay-x")
    payload = tmp_path / "assay-x.zip"
    payload.write_bytes(b"zip")
    with pytest.raises(
        DeliveryError, match=f"cannot upload to {_URI}/assay-x.zip: .*{detail}"
    ):
        _s3().deliver(payload)


def test_s3_uploads_only_the_payload_from_its_directory(
    mocker: MockerFixture, tmp_path: Path
) -> None:
    seen: list[S3SyncConfig] = []

    def upload(config: S3SyncConfig) -> S3SyncResult:
        seen.append(config)
        return _result(config)

    mocker.patch("transfer.s3.sync", side_effect=upload)
    payload = tmp_path / "assay-x.zip"
    payload.write_bytes(b"zip")
    (tmp_path / "report.txt").write_text("not uploaded")
    assert _s3(profile="assay").deliver(payload) == f"{_URI}/assay-x.zip"
    (config,) = seen
    assert (config.source, config.destination) == (tmp_path.resolve(), _URI)
    assert (config.exclude, config.include) == (["*"], ["assay-x.zip"])
    assert (config.delete, config.dry_run, config.only_show_errors) == (
        False,
        False,
        True,
    )
    assert config.profile == "assay"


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
