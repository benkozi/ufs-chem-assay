"""A manifest beside each run zip: what the zip holds and how the run
went, readable without downloading or unzipping it. The copy inside the
zip (<name>/manifest.json) records the run's content, from the report's
own data, and is the same for an unchanged run; the copy in the output
store (runs/<id>/<name>.<digest>.manifest.json) adds what is known once
the zip exists: the digest, the zip's key and size, and its members.
`fetch-transfer --list` reads the store's copies."""

from __future__ import annotations

import json
import logging
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pytest_mock import MockerFixture
from ulid import ULID

from applications.ufs_weather_model.summary import (
    WmMemberDifference,
    WmTestComparisonSummary,
    WmTopVariable,
)
from cli.graph import NodeState, read_graph
from cli.main import main
from cli.run_report import RunReport, SessionState, SessionSummary, TestsSummary
from cli.sessions import current_layout
from jobs import TestCounts
from logs import LOG_CONVENTIONS
from platforms import Platform
from tests.ufs_chem_assay.test_transfer import (
    _URI,
    _Bucket,
    _config,
    _git,
    _transfer,
    root,
)
from transfer import fetch
from transfer import store as transfer_store
from transfer.config import S3DestinationConfig
from transfer.destinations import Payload
from transfer.manifest import (
    TRANSFER_MANIFEST_CONVENTIONS,
    RunManifest,
    StoredManifest,
    build_manifest,
    manifest_key,
)
from transfer.payload import PAYLOAD_CONVENTIONS
from transfer.s3 import S3Destination
from transfer.store import StoredZip, run_zips

_ = root  # the fixture, imported for use by name
_CLI_LOGGER = f"{LOG_CONVENTIONS.logger_name}.cli"
_T0 = datetime(2026, 12, 14, 12, tzinfo=UTC)


def _in_zip(archive: Path) -> dict[str, object]:
    with zipfile.ZipFile(archive) as zf:
        data: dict[str, object] = json.loads(
            zf.read(f"{archive.stem}/{PAYLOAD_CONVENTIONS.manifest}")
        )
    return data


def _store_transfer(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, *args: str
) -> tuple[int, Path]:
    store = tmp_path / "store"
    config = _config(tmp_path, transfer=False, s3={}, store=str(store))
    code, _ = _transfer(tmp_path, caplog, *args, config=config)
    return code, store


# ── the content ──────────────────────────────────────────────────────────────


@pytest.mark.usefixtures("root")
def test_the_zip_holds_the_runs_manifest(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    _git(mocker)
    assert _transfer(tmp_path, caplog, "--name=assay-x")[0] == 0
    data = _in_zip(tmp_path / "transfer" / "assay-x.zip")
    manifest = RunManifest.model_validate(data)
    graph = read_graph(tmp_path / "root")
    assert graph is not None
    assert manifest.schema_version == TRANSFER_MANIFEST_CONVENTIONS.schema_version
    assert manifest.graph_run_id == graph.run_id
    assert manifest.root_id == graph.root_id
    assert manifest.platform is Platform.GAEA_C7
    assert manifest.dry_run is True
    assert manifest.started_at == ULID.from_str(graph.run_id).datetime
    assert [n.id for n in manifest.nodes] == sorted(graph.nodes)
    assert all(n.run_id == graph.run_id and not n.carried for n in manifest.nodes)
    assert {n.state for n in manifest.nodes} == {NodeState.PENDING}
    # What only the store's copy knows is not in the zip's.
    assert not {"digest", "zip_key", "zip_size", "members"} & set(data)
    assert "generated_at" not in json.dumps(data)


def _tests(**fields: object) -> TestsSummary:
    base: dict[str, object] = {
        "application": "ufs-weather-model",
        "toolchain": "oneapi",
        "root": Path("/r/oneapi/tests/ufs-weather-model"),
        "run_id": "01M9V0000000000000000000T1",
        "state": SessionState.EVALUATED,
        "exit_status": 1,
        "evaluated_at": _T0,
        "submitted_by": "u@h",
        "job_id": "42",
        "tests": TestCounts(total=4, passed=2, failed=1, skipped=1, ctest_s=3.0),
        "wall_s": 3.0,
        "out": None,
        "junit": None,
        "issues": [],
    }
    return TestsSummary.model_validate(base | fields)


def test_test_counts_and_comparisons_come_from_the_report(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    mocker.patch("cli.commands.run.tick_graph")
    assert main(["run", f"--config-file={_config(tmp_path)}", "--dry-run"]) == 0
    graph = read_graph(tmp_path / "root")
    assert graph is not None
    differing = WmMemberDifference(
        member="sfcf024.nc",
        status="compared",
        rt_verdict="NOT OK",
        top_variables=[
            WmTopVariable(variable="t2m", max_abs_diff=0.5),
            WmTopVariable(variable="q2m", max_abs_diff=0.1),
        ],
    )
    again = WmMemberDifference(
        member="atmf024.nc",
        status="compared",
        rt_verdict="NOT OK",
        top_variables=[WmTopVariable(variable="t2m", max_abs_diff=0.2)],
    )
    # The full comparison results: more variables differ than the members'
    # top variables name (t2m, q2m), and a variable differing in two
    # members counts once.
    run_dir = tmp_path / "test-run"
    results = run_dir / "wm-artifacts" / "other_oneapi" / "baseline-comparison.csv"
    results.parent.mkdir(parents=True)
    results.write_text(
        "member,variable,data_match\n"
        "sfcf024.nc,t2m,False\n"
        "atmf024.nc,t2m,False\n"
        "sfcf024.nc,q2m,False\n"
        "sfcf024.nc,u10,False\n"
        "sfcf024.nc,v10,True\n"
        "missing.nc,,\n"
    )
    report = RunReport(
        root_dir=tmp_path / "root",
        generated_at=_T0,
        sessions=[
            SessionSummary(
                application="cece",
                session="maccity",
                root=Path("/r/s"),
                run_id="01M9V0000000000000000000S1",
                state=SessionState.EVALUATED,
                exit_status=0,
                evaluated_at=_T0,
                submitted_by="u@h",
                combinations=3,
                jobs=3,
                tests={"passed": 5, "failed": 0, "skipped": 1},
                clean=3,
                not_run=0,
                uploaded_to=None,
                comparisons={"passed": 3},
                log=None,
                issues=[],
            )
        ],
        tests=[
            _tests(
                run_dir=run_dir,
                comparisons=[
                    WmTestComparisonSummary(
                        test="control_oneapi",
                        status="compared",
                        passed=True,
                        members_compared=4,
                    ),
                    WmTestComparisonSummary(
                        test="other_oneapi",
                        status="compared",
                        passed=False,
                        members_compared=4,
                        members_differing=[differing, again],
                        csv="wm-artifacts/other_oneapi/baseline-comparison.csv",
                    ),
                    WmTestComparisonSummary(
                        test="gone_oneapi",
                        status="compared",
                        passed=False,
                        members_compared=1,
                        csv="wm-artifacts/gone_oneapi/baseline-comparison.csv",
                    ),
                    WmTestComparisonSummary(
                        test="skipped_oneapi", status="skipped", reason="no baseline"
                    ),
                ],
            ),
            _tests(application="catchem", tests=None, state=SessionState.NOT_EVALUATED),
        ],
    )
    manifest = build_manifest(graph, "ROOT", Platform.URSA, report)
    assert manifest.report_ok is False
    wm, catchem = manifest.tests
    assert (wm.total, wm.passed, wm.failed, wm.skipped) == (4, 2, 1, 1)
    assert wm.test_run_id == "01M9V0000000000000000000T1"
    assert (catchem.total, catchem.passed) == (None, None)
    (session,) = manifest.sessions
    assert (session.passed, session.failed, session.skipped) == (5, 0, 1)
    assert session.comparisons == {"passed": 3}
    assert session.session_run_id == "01M9V0000000000000000000S1"
    identical, differs, gone, skipped = manifest.comparisons
    assert (identical.test, identical.identical, identical.variables_differing) == (
        "control_oneapi",
        True,
        None,  # no comparison results to count from
    )
    assert (differs.identical, differs.members_differing) == (False, 2)
    assert differs.variables_differing == 3  # t2m, q2m and u10, each once
    assert gone.variables_differing is None  # its results are not there
    assert (skipped.status, skipped.identical) == ("skipped", None)
    assert manifest.summary() == (
        f"report has issues; nodes {len(graph.nodes)} pending; tests 2 passed, "
        "1 failed, 1 skipped; sessions 5 passed, 1 skipped; "
        "wm 1 of 3 compared identical"
    )


def test_without_a_report_the_manifest_has_the_graph_only(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    mocker.patch("cli.commands.run.tick_graph")
    assert main(["run", f"--config-file={_config(tmp_path)}", "--dry-run"]) == 0
    graph = read_graph(tmp_path / "root")
    assert graph is not None
    for node in graph.nodes.values():
        node.state = NodeState.PASSED
        node.finished_at = _T0
    manifest = build_manifest(graph, "ROOT", Platform.URSA, None)
    assert (manifest.report_ok, manifest.tests, manifest.sessions) == (None, [], [])
    assert manifest.ended_at == _T0
    assert manifest.summary() == (
        f"no report; nodes {len(graph.nodes)} passed; no tests"
    )


@pytest.mark.usefixtures("root")
def test_the_manifest_of_an_unchanged_run_does_not_change(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    _git(mocker)
    assert _transfer(tmp_path, caplog, "--name=assay-a")[0] == 0
    assert _transfer(tmp_path, caplog, "--name=assay-b")[0] == 0
    first = tmp_path / "transfer" / "assay-a.zip"
    second = tmp_path / "transfer" / "assay-b.zip"
    with zipfile.ZipFile(first) as a, zipfile.ZipFile(second) as b:
        assert a.read(f"assay-a/{PAYLOAD_CONVENTIONS.manifest}") == b.read(
            f"assay-b/{PAYLOAD_CONVENTIONS.manifest}"
        )


@pytest.mark.usefixtures("root")
def test_a_carried_node_says_whose_it_is(tmp_path: Path) -> None:
    graph = read_graph(tmp_path / "root")
    assert graph is not None
    node = next(iter(graph.nodes.values()))
    earlier = node.model_copy(update={"run_id": "01M9V0000000000000000000E1"})
    graph.previous_nodes = {"01-earlier": earlier}
    manifest = build_manifest(graph, "ROOT", Platform.URSA, None)
    carried = [n for n in manifest.nodes if n.carried]
    assert [(n.id, n.run_id) for n in carried] == [
        ("01-earlier", "01M9V0000000000000000000E1")
    ]


# ── the store's copy ─────────────────────────────────────────────────────────


@pytest.mark.usefixtures("root")
def test_the_store_has_the_manifest_beside_its_zip(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    code, store = _store_transfer(tmp_path, caplog)
    assert code == 0
    (stored,) = run_zips(str(store), profile=None)
    path = store / manifest_key(stored.key)
    assert path.name == f"{stored.name.name}.{stored.digest}.manifest.json"
    manifest = StoredManifest.model_validate_json(path.read_text())
    assert (manifest.digest, manifest.zip_key, manifest.zip_size) == (
        stored.digest,
        stored.key,
        stored.size,
    )
    with zipfile.ZipFile(stored.location) as zf:
        infos = zf.infolist()
        inside = json.loads(
            zf.read(f"{stored.name.name}/{PAYLOAD_CONVENTIONS.manifest}")
        )
    assert [(m.path, m.size, m.compressed) for m in manifest.members] == [
        (i.filename, i.file_size, i.compress_size) for i in infos
    ]
    assert (
        manifest.model_dump(
            mode="json", exclude={"digest", "zip_key", "zip_size", "members"}
        )
        == inside
    )


@pytest.mark.usefixtures("root")
def test_the_manifest_goes_up_first_and_an_unchanged_run_uploads_nothing(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    bucket = _Bucket(mocker)
    config = _config(tmp_path, transfer=False, s3={})
    assert _transfer(tmp_path, caplog, config=config)[0] == 0
    run_id = current_layout(tmp_path / "root").run_id
    first, second, *_shared = bucket.uploads
    assert first.startswith(f"runs/{run_id}/")
    assert first.endswith(".manifest.json")
    assert second == first.removesuffix(".manifest.json") + ".zip"
    uploaded = [k for k in bucket.uploads if k.startswith("runs/")]
    assert _transfer(tmp_path, caplog, config=config)[0] == 0
    assert [k for k in bucket.uploads if k.startswith("runs/")] == uploaded


@pytest.mark.usefixtures("root")
def test_a_dry_run_plans_the_manifest(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    _Bucket(mocker)
    config = _config(tmp_path, transfer=False, s3={})
    code, messages = _transfer(tmp_path, caplog, "--dry-run", config=config)
    assert code == 0
    assert any(
        m.startswith("dry run: s3: would upload its manifest as ")
        and m.endswith(".manifest.json")
        for m in messages
    )


def test_a_payload_without_a_manifest_uploads_the_zip_alone(tmp_path: Path) -> None:
    archive = tmp_path / "scratch" / "assay-x.zip"
    archive.parent.mkdir()
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("assay-x/report.txt", "r\n")
    payload = Payload(
        name="assay-x",
        run_id="01M9V0000000000000000000R1",
        root_id="ROOT",
        archive=archive,
        digest="0123456789ab",
        unzipped=2,
        shared=[],
    )
    store = tmp_path / "store"
    S3Destination(S3DestinationConfig(enabled=True), str(store)).deliver(payload)
    assert sorted(p.name for p in (store / "runs" / payload.run_id).iterdir()) == [
        "assay-x.0123456789ab.zip"
    ]


# ── fetch-transfer --list ────────────────────────────────────────────────────


def _list(caplog: pytest.LogCaptureFixture, store: Path) -> tuple[int, list[str]]:
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        code = main(["fetch-transfer", "--list", f"--store={store}"])
    return code, [r.getMessage() for r in caplog.records if r.name == _CLI_LOGGER]


@pytest.mark.usefixtures("root")
def test_list_shows_each_runs_manifest_summary(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    code, store = _store_transfer(tmp_path, caplog)
    assert code == 0
    (stored,) = run_zips(str(store), profile=None)
    get = mocker.spy(transfer_store, "get")
    matching = mocker.spy(transfer_store, "get_matching")
    code, messages = _list(caplog, store)
    assert code == 0
    manifest = StoredManifest.model_validate_json(
        (store / manifest_key(stored.key)).read_text()
    )
    assert messages == [f"fetch-transfer: {stored.describe()}: {manifest.summary()}"]
    # One download for every run's manifest, never a zip.
    get.assert_not_called()
    assert [c.args[1:3] for c in matching.call_args_list] == [
        ("runs", "*.manifest.json")
    ]


@pytest.mark.usefixtures("root")
def test_list_says_when_a_manifest_is_missing_or_unreadable(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    code, store = _store_transfer(tmp_path, caplog)
    assert code == 0
    (stored,) = run_zips(str(store), profile=None)
    path = store / manifest_key(stored.key)
    path.write_text("{")
    code, messages = _list(caplog, store)
    assert code == 0
    (line,) = messages
    assert line.startswith(
        f"fetch-transfer: {stored.describe()}: manifest unreadable: "
    )
    path.unlink()
    code, messages = _list(caplog, store)
    assert code == 0
    assert messages == [f"fetch-transfer: {stored.describe()}: no manifest"]


def test_a_manifest_that_cannot_be_fetched_is_unreadable(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    (stored,) = _one_zip(tmp_path)
    mocker.patch(
        "transfer.fetch.store.get_matching", side_effect=PermissionError("denied")
    )
    assert fetch.read_manifests(str(tmp_path), [stored], profile=None) == {
        stored.key: "manifest unreadable: denied"
    }


def _one_zip(tmp_path: Path) -> list[StoredZip]:
    run = "01M9V0000000000000000000R1"
    where = tmp_path / "runs" / run
    where.mkdir(parents=True)
    (where / f"assay-ursa-{run}.0123456789ab.zip").write_bytes(b"zip")
    return run_zips(str(tmp_path), profile=None)


def test_manifest_key_is_the_zips_key_with_its_own_suffix() -> None:
    assert manifest_key("runs/R/assay-x.0123456789ab.zip") == (
        "runs/R/assay-x.0123456789ab.manifest.json"
    )
    with pytest.raises(ValueError, match="not a run zip key"):
        manifest_key("runs/R/assay-x.json")


def test_the_store_listing_skips_manifests(tmp_path: Path) -> None:
    (stored,) = _one_zip(tmp_path)
    (tmp_path / manifest_key(stored.key)).write_text("{}")
    assert [z.key for z in run_zips(str(tmp_path), profile=None)] == [stored.key]


def test_the_s3_store_gets_the_manifest_under_its_key(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    bucket = _Bucket(mocker)
    archive = tmp_path / "scratch" / "assay-x.zip"
    archive.parent.mkdir()
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(f"assay-x/{PAYLOAD_CONVENTIONS.manifest}", "{}")
    manifest = RunManifest(
        graph_run_id="01M9V0000000000000000000R1",
        root_id="ROOT",
        platform=Platform.URSA,
        dry_run=False,
        started_at=_T0,
        ended_at=None,
        report_ok=True,
        nodes=[],
        tests=[],
        sessions=[],
        comparisons=[],
    )
    payload = Payload(
        name="assay-x",
        run_id=manifest.graph_run_id,
        root_id="ROOT",
        archive=archive,
        digest="0123456789ab",
        unzipped=2,
        shared=[],
        manifest=manifest,
    )
    S3Destination(S3DestinationConfig(enabled=True), _URI).deliver(payload)
    key = f"runs/{manifest.graph_run_id}/assay-x.0123456789ab.manifest.json"
    stored = StoredManifest.model_validate_json(bucket.objects[key])
    assert stored.zip_key == key.removesuffix(".manifest.json") + ".zip"
    assert [m.path for m in stored.members] == [
        f"assay-x/{PAYLOAD_CONVENTIONS.manifest}"
    ]


def test_an_empty_run_says_so() -> None:
    manifest = RunManifest(
        graph_run_id="01M9V0000000000000000000R1",
        root_id="ROOT",
        platform=Platform.URSA,
        dry_run=False,
        started_at=_T0,
        ended_at=None,
        report_ok=True,
        nodes=[],
        tests=[],
        sessions=[],
        comparisons=[],
    )
    assert manifest.summary() == "report ok; no nodes; no tests"
