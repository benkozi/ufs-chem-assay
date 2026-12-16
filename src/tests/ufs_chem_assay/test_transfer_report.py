"""`report --transfer`: the report of a transfer payload on another machine
than the one that ran — the stage record and the tests roots read where the
payload is, although every path they hold is the remote root's — and
`--against`, what changed since an earlier payload. The payloads are built
from real roots (a rendered run, a ledger, an evaluation), copied the way
`transfer` copies them, and the root is then removed."""

import logging
import shutil
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from pytest_mock import MockerFixture

from applications.base import Stage
from cli.graph import (
    GraphNode,
    NodeKind,
    NodeRole,
    NodeState,
    TaskGraph,
    read_graph,
    read_run_graph,
    write_graph,
)
from cli.layout import RunLayout
from cli.main import main
from cli.sessions import current_layout, lane_test_run_dir
from jobs import TestJob, TestProvenance
from models.conventions import CONVENTIONS
from platforms import Platform, Runtime
from tests.ufs_chem_assay.test_tests_watch import (
    _CLI_LOGGER,
    _FAILING_WITH_REASONS,
    _MEASURING,
    _PASSING,
    _SUBMITTED,
    _TESTS_ENABLED,
    _accounting,
    _finish,
    _messages,
    _render,
    _submitted,
)
from transfer.payload import build_roots, payload_files
from transfer.read import _remap_log, opened, runs

_T0 = datetime(2026, 12, 1, 18, 0, tzinfo=UTC)


def _graph_run(root: Path, run_id: str) -> RunLayout:
    """The graph run `run_id` on root, given its own copy of the current
    run's effective config and scripts when it has none: another `run`."""
    layout = RunLayout(root_dir=root, run_id=run_id)
    if not layout.effective_config.is_file():
        shutil.copytree(current_layout(root).scripts_dir, layout.scripts_dir)
    layout.logs_dir.mkdir(parents=True, exist_ok=True)
    return layout


def _set_node(
    root: Path,
    node_id: str,
    role: NodeRole,
    stage: Stage,
    *,
    run_id: str = "01JRUN1",
    state: NodeState = NodeState.PASSED,
    log: Path | None = None,
    started_at: datetime = _T0,
    replace_graph_run: bool = False,
) -> None:
    _graph_run(root, run_id)
    graph = read_graph(root)
    assert graph is not None
    graph.dry_run = False
    node = GraphNode(
        id=node_id,
        script=f"{node_id}.sh",
        role=role,
        stage=stage,
        application="cece",
        toolchain=None,
        build=None,
        session=None,
        kind=NodeKind.LOCAL,
        state=state,
        exit_status=0 if state is NodeState.PASSED else 2,
        started_at=started_at,
        finished_at=started_at,
        log=log,
        run_id=run_id,
    )
    if replace_graph_run:
        previous = {
            nid: n
            for nid, n in {**graph.previous_nodes, **graph.nodes}.items()
            if nid != node_id
        }
        graph = TaskGraph(
            run_id=run_id,
            created_at=started_at,
            dry_run=False,
            nodes={node_id: node},
            previous_nodes=previous,
        )
    else:
        graph.run_id = run_id
        graph.nodes[node_id] = node
    write_graph(root, graph)


def _root(
    tmp_path: Path,
    mocker: MockerFixture,
    name: str,
    junit: str | None,
    *,
    failed: bool,
    overrides: dict[str, object] | None = None,
    run_id: str = "01JTESTRUNTESTRUNTESTRUNTE",
    job_id: str = "4242",
    capture: list[str] | None = None,
    **ledger: object,
) -> Path:
    """A root after source, build and an evaluated test run."""
    mocker.patch("apptests.scancel")
    mocker.patch("apptests.queue_states", return_value={})
    (tmp_path / name).mkdir()
    root = _render(tmp_path / name, mocker, {**_TESTS_ENABLED, **(overrides or {})})
    layout = _graph_run(root, "01JRUN1")
    (layout.logs_dir / "02-build-cece-1.log").write_text("configuring\nbuilt\n")
    write_graph(
        root,
        TaskGraph(run_id="01JRUN1", created_at=_T0, dry_run=False, nodes={}),
    )
    _set_node(root, "01-source-cece", NodeRole.SOURCE, Stage.SOURCE)
    _set_node(
        root,
        "02-build-cece",
        NodeRole.BUILD,
        Stage.BUILD,
        log=layout.logs_dir / "02-build-cece-1.log",
    )
    _set_node(
        root,
        "04-test-cece",
        NodeRole.TEST,
        Stage.TEST,
        log=layout.test_run_dir(None, "cece", None, run_id) / f"tests-{job_id}.out",
    )
    _submitted(
        root,
        job_id,
        run_id=run_id,
        capture=capture or [],
        job=TestJob(
            job_id=job_id,
            script=layout.scripts_dir / "04-test-cece.sbatch",
            timeout_s=300,
            queue_wait_s=3600,
            submitted_at=_SUBMITTED,
        ),
        **ledger,
    )
    _finish(root, junit, job_id)
    if failed:
        _accounting(mocker, state="FAILED", exit_code=8)
    else:
        _accounting(mocker)
    assert main(["evaluate-tests", f"--root-dir={root}", "--application=cece"]) == 0
    return root


def _lane_copy(payload: Path, application: str, test_run_id: str) -> Path:
    """Another lane in a payload: a copy of cece's test run as
    `application`'s run `test_run_id`, its test node naming it; the copied
    run's ledger is returned."""
    graph = _graph(payload)
    cece = lane_test_run_dir(payload, graph, None, "cece", None)
    assert cece is not None
    run_dir = cece.parent.parent / application / test_run_id
    shutil.copytree(cece, run_dir)
    node = graph.nodes["04-test-cece"]
    graph.nodes[f"04-test-{application}"] = node.model_copy(
        update={
            "id": f"04-test-{application}",
            "application": application,
            "test_run_id": test_run_id,
        }
    )
    _write_graph(payload, graph)
    return run_dir / CONVENTIONS.test_ledger


def _graph(payload: Path) -> TaskGraph:
    """The task graph of the one graph run a payload holds."""
    (copy,) = payload.glob(f"runs/*/{CONVENTIONS.task_graph}")
    graph = read_run_graph(payload, copy.parent.name)
    assert graph is not None
    return graph


def _write_graph(payload: Path, graph: TaskGraph) -> None:
    """`graph` as the payload's run's own copy; a payload has no pointer."""
    write_graph(payload, graph)
    (payload / CONVENTIONS.task_graph).unlink()


def _payload(root: Path, name: str, *, zipped: bool = False) -> Path:
    """What `transfer` copies of a root's current run (payload_files), as
    <name>/ beside it; the root is removed, so nothing can be read where
    the records say it is."""
    graph = read_graph(root)
    assert graph is not None
    payload = root.parent / name
    for path, under in payload_files(root, graph, build_roots(root, [])):
        (payload / under).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, payload / under)
    shutil.rmtree(root)
    if not zipped:
        return payload
    archive = payload.with_suffix(".zip")
    with zipfile.ZipFile(archive, "w") as out:
        for path in sorted(payload.rglob("*")):
            if path.is_file():
                out.write(path, f"{name}/{path.relative_to(payload)}")
    shutil.rmtree(payload)
    return archive


def _report(
    caplog: pytest.LogCaptureFixture, *args: object, expect: int = 0
) -> list[str]:
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert main(["report", *map(str, args)]) == expect
    return _messages(caplog)


# --- one payload ------------------------------------------------------------


@pytest.mark.parametrize("zipped", [False, True], ids=["directory", "zip"])
def test_a_failed_payload_is_reported_where_it_is(
    tmp_path: Path,
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
    zipped: bool,
) -> None:
    root = _root(tmp_path, mocker, "a", _FAILING_WITH_REASONS, failed=True)
    payload = _payload(root, "assay-20261201-1307", zipped=zipped)
    written = tmp_path / "report.yaml"
    messages = _report(caplog, f"--transfer={payload}", f"--write={written}", expect=1)
    # The payload is named, not the scratch directory a zip is read in.
    assert messages[1].startswith(
        f"report: 0 session(s), 1 test run(s), 2 stage(s) under {payload} "
    )
    assert any(m.startswith("source cece") and "passed" in m for m in messages)
    line = next(i for i, m in enumerate(messages) if m.startswith("tests cece  run"))
    assert "evaluated (exit 8)  1 passed / 2 failed / 2 skipped  60 s" in messages[line]
    # What the run ran against: on this machine the checkout is not at hand.
    assert messages[line + 1] == (
        "  ran: commit 36da92e, harness abc123 (0.1.0-rc.11), Debug, "
        "-DCMAKE_BUILD_TYPE=Debug -DENABLE_ESMF=ON"
    )
    assert messages[line + 2] == "  skipped (2): CeceMpi.Four, CeceMpi.Six"
    # The reasons come from the junit report beside the ledger, whose own
    # junit_path is the removed root's.
    assert "      log_check:" in messages
    assert (
        "        | log_check: value 1639284 exceeds 1200000: below 1200000 run:"
        in messages
    )
    assert "    .out tail (15):" in messages
    # Where to look next is in the payload, under the name it was given: a
    # zip is read in a scratch directory that no longer exists.
    inside = f"{payload}:assay-20261201-1307" if zipped else str(payload)
    # The test run's own directory, under the graph run that started it.
    run_dir = f"{inside}/runs/01JRUN1/tests/cece/01JTESTRUNTESTRUNTESTRUNTE"
    assert (f"    see: {run_dir}/tests-4242.out, {run_dir}/tests-4242.xml") in messages
    assert messages[-2].startswith("report: 1 issue(s) in 1 of 0 session(s)")
    (tests,) = yaml.safe_load(written.read_text())["tests"]
    assert tests["provenance"]["harness_commit"] == "abc123"


def test_a_failed_stages_log_is_read_from_the_payload(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    root = _root(tmp_path, mocker, "a", _PASSING, failed=False)
    second = _graph_run(root, "01JRUN2").logs_dir / "02-build-cece-2.log"
    second.write_text("configuring\nerror: no ESMF\n")
    _set_node(
        root,
        "02-build-cece",
        NodeRole.BUILD,
        Stage.BUILD,
        run_id="01JRUN2",
        state=NodeState.FAILED,
        log=second,
        started_at=_T0 + timedelta(hours=1),
        replace_graph_run=True,
    )
    payload = _payload(root, "p")
    messages = _report(caplog, f"--transfer={payload}", expect=1)
    assert any(m.startswith("  [stage-failed] 02-build-cece.sh") for m in messages)
    assert "      | error: no ESMF" in messages
    assert f"    see: {payload}/runs/01JRUN2/logs/02-build-cece-2.log" in messages
    # The test run the failed build's run carried over, from the run before,
    # in the payload at its own run's path.
    line = next(i for i, m in enumerate(messages) if m.startswith("tests cece  run"))
    assert messages[line + 1].startswith("  ran: commit 36da92e")
    assert (payload / "runs/01JRUN1/tests/cece/01JTESTRUNTESTRUNTESTRUNTE").is_dir()
    # Of the run before, only what the graph carried over: no scripts.
    assert not (payload / "runs/01JRUN1/scripts").exists()


def test_capture_pulls_lines_out_of_a_payloads_junit_reports(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    # A payload from before the run config had a pattern for them: the lines
    # are still in its junit reports. With the ledger's own patterns too.
    root = _root(tmp_path, mocker, "a", _MEASURING, failed=False, capture=["28 check"])
    payload = _payload(root, "p", zipped=True)
    assert not any(
        "captured (" in m for m in _report(caplog, f"--transfer={payload}", "--tail=0")
    )
    messages = _report(caplog, f"--transfer={payload}")
    assert "  captured (1):" in messages
    messages = _report(
        caplog, f"--transfer={payload}", "--capture=largest value 9", "--capture", "^x"
    )
    start = messages.index("  captured (2):")
    assert messages[start + 1 : start + 3] == [
        "    log_c48: -- log_check: 28 check(s) passed",
        (
            "    log_realistic: -- log_check: below 2000000: largest value 961832 in 6 "
            "match(es)"
        ),
    ]


def test_capture_works_on_a_root_too(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    root = _root(tmp_path, mocker, "a", _MEASURING, failed=False)
    messages = _report(
        caplog, f"--root-dir={root}", "--only=tests", "--capture=largest value 8"
    )
    assert "  captured (1):" in messages
    assert not any(m.startswith("  ran: ") for m in messages)  # the checkout is here
    assert "is not a regular expression" in "\n".join(
        _report(caplog, f"--root-dir={root}", "--only=tests", "--capture=(", expect=1)
    )


def test_what_is_not_a_transfer_is_refused(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    root = _root(tmp_path, mocker, "a", _PASSING, failed=False)
    payload = _payload(root, "p")
    not_zip = tmp_path / "notes.zip"
    not_zip.write_text("x")
    two_tops = tmp_path / "two.zip"
    with zipfile.ZipFile(two_tops, "w") as out:
        out.writestr("a/x", "x")
        out.writestr("b/x", "x")
    empty = tmp_path / "empty"
    empty.mkdir()
    garbled = tmp_path / "garbled"
    garbled.mkdir()
    (garbled / "runs" / "01JRUN1").mkdir(parents=True)
    (garbled / "runs" / "01JRUN1" / "graph.json").write_text("not json")
    # Two runs' graphs: not one payload.
    two_runs = tmp_path / "two-runs"
    shutil.copytree(payload, two_runs)
    shutil.copytree(two_runs / "runs" / "01JRUN1", two_runs / "runs" / "01JRUN2")
    said_no_run = "is not a transfer directory (no runs/<graph run id>/graph.json"
    for path, said in (
        (garbled, said_no_run),
        (two_runs, said_no_run),
        (not_zip, "is not a zip file"),
        (two_tops, "is not a transfer payload: it must hold one top directory"),
        (empty, said_no_run),
        (tmp_path / "nowhere.zip", "does not exist"),
    ):
        assert said in "\n".join(_report(caplog, f"--transfer={path}", expect=1))
    # A payload is reported whole; a comparison needs one to compare.
    for flags, said in (
        (
            (f"--transfer={payload}", "--application=cece"),
            "--transfer reports the whole",
        ),
        ((f"--transfer={payload}", "--only=tests"), "--transfer reports the whole"),
        ((f"--transfer={payload}", "--run=01JRUN1"), "--transfer reports the whole"),
        ((f"--against={payload}",), "--against compares with --transfer"),
        (
            (f"--transfer={payload}", f"--against={empty}"),
            "is not a transfer directory",
        ),
    ):
        assert said in "\n".join(_report(caplog, *flags, expect=1))


def test_a_payload_with_sessions_says_where_they_are(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    # The Ursa template has sessions; a transfer carries no output roots.
    root = _root(tmp_path, mocker, "a", _PASSING, failed=False)
    payload = _payload(root, "p")
    messages = _report(caplog, f"--transfer={payload}")
    assert (
        "a transfer carries no output roots: its sessions are in its own "
        f"report ({payload}/report.txt)"
    ) in messages
    assert (
        messages[-1]
        == "report: no issue in 0 session(s) and 1 test run(s) and 2 stage(s); exit 0"
    )


# --- against an earlier payload ---------------------------------------------

_BEFORE = (
    "<testsuite>"
    '<testcase name="CeceCore.Init" time="90"/>'
    '<testcase name="log_c48" time="0.2" status="fail"><failure message="Failed"/>'
    "<system-out>log_check: value 1639284 exceeds 1200000</system-out></testcase>"
    '<testcase name="retired" time="1"/>'
    '<testcase classname="tools.tests.a" name="test_x" time="1"/>'
    '<testcase classname="tools.tests.b" name="test_x" time="1"><skipped/></testcase>'
    "</testsuite>"
)
_AFTER = (
    "<testsuite>"
    '<testcase name="CeceCore.Init" time="30"/>'
    '<testcase name="log_c48" time="0.2"><system-out>'
    "-- log_check: below 2000000: largest value 839160 in 6 match(es)\n"
    "</system-out></testcase>"
    '<testcase name="memory_ceiling_default" time="0.1"/>'
    '<testcase classname="tools.tests.a" name="test_x" time="1"/>'
    '<testcase classname="tools.tests.b" name="test_x" time="1"/>'
    "</testsuite>"
)


def _edit_config(payload: Path, **tests: object) -> None:
    """Change the payload's effective config as another run would have had it."""
    path = RunLayout(root_dir=payload, run_id=_graph(payload).run_id).effective_config
    raw = yaml.safe_load(path.read_text())
    raw["applications"]["cece"]["ref"] = "feature/x"
    raw["applications"]["cece"]["tests"].update(tests)
    path.write_text(yaml.safe_dump(raw))


def test_against_says_what_changed_since_the_earlier_payload(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    old_root = _root(
        tmp_path,
        mocker,
        "old",
        _BEFORE,
        failed=True,
        run_id="01JTESTRUNBEFORE",
        job_id="4100",
        capture=["log_check"],
    )
    old = _payload(old_root, "assay-20261201-1307")
    _edit_config(old, ntasks=2, minutes=3)
    new_root = _root(
        tmp_path,
        mocker,
        "new",
        _AFTER,
        failed=False,
        provenance=TestProvenance(
            platform=Platform.URSA,
            runtime=Runtime.SLURM,
            modulefile="cece_ursa.intelllvm",
            build_type="Debug",
            cmake_args="-DCMAKE_BUILD_TYPE=Debug -DENABLE_ESMF=ON -DHEADROOM=1",
            application_commit="93af18eb57fe0f7910c95cdca76e1d5785614f93",
            harness_version="0.1.0-rc.12",
            harness_commit="323b3b4c38e7266cb1bf92ef8603ebd0238ed846-dirty",
        ),
        capture=["log_check"],
    )
    new = _payload(new_root, "assay-20261201-1505", zipped=True)
    messages = _report(caplog, f"--transfer={new}", f"--against={old}")
    start = messages.index(f"changes since {old}:")
    # The verdict line stays the reported payload's, before the comparison.
    assert messages[start - 1].startswith("report: no issue in 0 session(s)")
    assert messages[start + 1 :] == [
        "  cece ref: feature/x -> develop",
        "  cece tests.ntasks: 2 -> 4",
        "  cece tests.minutes: 3 -> 5",
        (
            "  tests cece: 3 passed / 1 failed / 1 skipped -> 5 passed / 0 failed / "
            "0 skipped"
        ),
        "    commit: 36da92e -> 93af18e",
        "    harness: abc123 -> 323b3b4-dirty",
        (
            "    cmake_args: -DCMAKE_BUILD_TYPE=Debug -DENABLE_ESMF=ON -> "
            "-DCMAKE_BUILD_TYPE=Debug -DENABLE_ESMF=ON -DHEADROOM=1"
        ),
        "    exit: 8 -> 0",
        "    Slurm state: FAILED -> COMPLETED",
        "    1 test(s) added: memory_ceiling_default",
        "    1 test(s) removed: retired",
        "    log_c48: failed -> passed",
        "    tools.tests.b::test_x: skipped -> passed",
        "    CeceCore.Init: 90.0 s -> 30.0 s",
        (
            "    captured log_c48: log_check: value 1639284 exceeds 1200000 -> "
            "-- log_check: below 2000000: largest value 839160 in 6 match(es)"
        ),
    ]


def test_against_compares_captured_lines_read_with_the_newer_runs_patterns(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    # The earlier payload is from before the run config had a pattern: its
    # ledger kept nothing, and the values are still in its junit report.
    before = _MEASURING.replace("839160", "1639284").replace("961832", "960000")
    old = _payload(
        _root(tmp_path, mocker, "old", before, failed=False, run_id="01JTESTRUNBEFORE"),
        "old-payload",
        zipped=True,
    )
    new = _payload(
        _root(
            tmp_path,
            mocker,
            "new",
            _MEASURING,
            failed=False,
            capture=["log_check: below"],
        ),
        "new-payload",
    )
    head = [
        "  refs and test job sizes: unchanged",
        (
            "  tests cece: 2 passed / 0 failed / 0 skipped -> 2 passed / 0 failed / "
            "0 skipped"
        ),
    ]
    high = "-- log_check: below 2000000: largest value 1639284 in 6 match(es)"
    low = "-- log_check: below 2000000: largest value 839160 in 6 match(es)"
    was = "-- log_check: below 2000000: largest value 960000 in 6 match(es)"
    now = "-- log_check: below 2000000: largest value 961832 in 6 match(es)"
    messages = _report(caplog, f"--transfer={new}", f"--against={old}")
    start = messages.index(f"changes since {old}:")
    assert messages[start + 1 :] == [
        *head,
        f"    captured log_c48: {high} -> {low}",
        f"    captured log_realistic: {was} -> {now}",
    ]
    # The other way round the newer run kept nothing, so nothing is compared:
    # the patterns are the newer run's and --capture's, never the earlier's.
    messages = _report(caplog, f"--transfer={old}", f"--against={new}")
    start = messages.index(f"changes since {new}:")
    assert messages[start + 1 :] == [
        *head,
        "    no change in commits, arguments, results or durations",
    ]
    # --capture reaches both payloads of the comparison.
    messages = _report(
        caplog, f"--transfer={old}", f"--against={new}", "--capture=value 1?[68]3"
    )
    start = messages.index(f"changes since {new}:")
    assert messages[start + 1 :] == [*head, f"    captured log_c48: {low} -> {high}"]


def test_against_says_when_there_is_nothing_to_compare(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    root = _root(tmp_path, mocker, "a", _PASSING, failed=False)
    payload = _payload(root, "p")
    same = tmp_path / "same"
    shutil.copytree(payload, same)
    # The same run in both: a rerun of something else re-sent this root.
    messages = _report(caplog, f"--transfer={payload}", f"--against={same}")
    start = messages.index(f"changes since {same}:")
    assert messages[start + 1 :] == [
        "  refs and test job sizes: unchanged",
        (
            "  tests cece: 2 passed / 0 failed / 1 skipped -> 2 passed / 0 failed / "
            "1 skipped"
        ),
        "    the same run in both transfers: nothing to compare",
    ]
    # A tests root only one of the two has; and an earlier payload whose own
    # run did not run the root compared.
    ledger = _lane_copy(same, "other", "01JTESTRUNOTHER")
    ledger.write_text(
        ledger.read_text()
        .replace("application: cece", "application: other")
        .replace("01JTESTRUNTESTRUNTESTRUNTE", "01JTESTRUNOTHER")
    )
    messages = _report(caplog, f"--transfer={same}", f"--against={payload}")
    assert "  tests other: not in the earlier transfer" in messages
    messages = _report(caplog, f"--transfer={payload}", f"--against={same}")
    assert "  tests other: only in the earlier transfer" in messages


def test_a_lane_whose_test_node_names_no_run_has_nothing_to_compare(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    payload = _payload(_root(tmp_path, mocker, "a", _PASSING, failed=False), "p")
    graph = _graph(payload)
    node = graph.nodes["04-test-cece"]
    graph.nodes["04-test-idle"] = node.model_copy(
        update={"id": "04-test-idle", "application": "idle", "test_run_id": None}
    )
    _write_graph(payload, graph)
    assert [run.ledger.application for run in runs(payload).values()] == ["cece"]


def test_against_compares_a_test_run_the_earlier_payload_carried_over(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    # The earlier payload's run rebuilt and carried the test node over: its
    # test run, at its own run's path in that payload, is compared as any.
    old_root = _root(
        tmp_path, mocker, "old", _PASSING, failed=False, run_id="01JOLD", job_id="4100"
    )
    _set_node(
        old_root,
        "02-build-cece",
        NodeRole.BUILD,
        Stage.BUILD,
        run_id="01JRUN2",
        started_at=_T0 + timedelta(hours=1),
        replace_graph_run=True,
    )
    old = _payload(old_root, "old-payload")
    assert _graph(old).run_id == "01JRUN2"
    assert (old / "runs/01JRUN1/tests/cece/01JOLD/tests.yaml").is_file()
    new = _payload(
        _root(tmp_path, mocker, "new", _PASSING, failed=False), "new-payload"
    )
    messages = _report(caplog, f"--transfer={new}", f"--against={old}", "--tail=1")
    start = messages.index(f"changes since {old}:")
    assert messages[start + 1 :] == [
        "  refs and test job sizes: unchanged",
        (
            "  tests cece: 2 passed / 0 failed / 1 skipped -> 2 passed / 0 failed / "
            "1 skipped"
        ),
        "    no change in commits, arguments, results or durations",
    ]


def test_payloads_that_lack_things_are_still_read_and_compared(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    # The earlier run was killed before it wrote a junit report, on a
    # checkout whose commit was not known.
    old_root = _root(
        tmp_path,
        mocker,
        "old",
        None,
        failed=True,
        run_id="01JOLD",
        job_id="4100",
        provenance=TestProvenance(
            platform=Platform.URSA,
            runtime=Runtime.SLURM,
            modulefile=None,
            build_type=None,
            cmake_args=None,
            application_commit=None,
            harness_version="0.1.0-rc.11",
            harness_commit="abc123",
        ),
    )
    old = _payload(old_root, "old-payload")
    new = _payload(
        _root(tmp_path, mocker, "new", _PASSING, failed=False), "new-payload"
    )
    # The newer payload: a task graph with only its test node (nothing says
    # which other stages ran), a run twice as long with twice the memory (its
    # own row, in its directory), and a second lane whose ledger cannot be
    # read.
    graph = _graph(new)
    _write_graph(
        new,
        graph.model_copy(
            update={
                "nodes": {"04-test-cece": graph.nodes["04-test-cece"]},
                "previous_nodes": {},
            }
        ),
    )
    run_dir = lane_test_run_dir(new, _graph(new), None, "cece", None)
    assert run_dir is not None
    rows = run_dir / CONVENTIONS.test_run_benchmark
    rows.write_text(
        rows.read_text().replace(",60.0,", ",120.0,").replace(",1000,", ",2000,")
    )
    _lane_copy(new, "broken", "01JTESTRUNBROKEN").write_text("jobs: []\n")
    messages = _report(caplog, f"--transfer={new}", f"--against={old}", expect=1)
    assert any(m.startswith("tests broken  not evaluated") for m in messages)
    assert any("not a test ledger" in m for m in messages)
    assert not any("not this run's" in m for m in messages)
    start = messages.index(f"changes since {old}:")
    assert messages[start + 1 : start + 9] == [
        "  refs and test job sizes: unchanged",
        "  tests cece: no junit report -> 2 passed / 0 failed / 1 skipped",
        "    commit: unknown -> 36da92e",
        "    cmake_args: None -> -DCMAKE_BUILD_TYPE=Debug -DENABLE_ESMF=ON",
        "    exit: 8 -> 0",
        "    Slurm state: FAILED -> COMPLETED",
        "    wall time: 60 s -> 120 s (+100%)",
        "    job peak memory: 1000 KB -> 2000 KB (+100%)",
    ]
    assert messages[start + 9] == (
        "    3 test(s) added: CeceCore.Init, CeceIo.Write, CeceMpi.Four"
    )
    # The unreadable root is in neither comparison.
    assert not any("broken" in m for m in messages[start:])


@pytest.mark.parametrize(
    "member",
    [
        "../runs/01JRUN1/graph.json",
        "/abs/report.txt",
        "p/../../escape.txt",
        "p/a/../../../x",
    ],
)
def test_a_payload_with_a_member_outside_it_is_refused(
    tmp_path: Path, member: str
) -> None:
    archive = tmp_path / "p.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("p/report.txt", "ok")
        zf.writestr(member, "no")
    with (
        pytest.raises(ValueError, match="is not a plain path inside it"),
        opened(archive),
    ):
        pass


def test_a_payload_of_only_dot_dot_is_refused(tmp_path: Path) -> None:
    archive = tmp_path / "p.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("../runs/01JRUN1/graph.json", "{}")
    with (
        pytest.raises(ValueError, match="is not a plain path inside it"),
        opened(archive),
    ):
        pass


def test_a_log_path_that_does_not_map_into_the_payload_is_not_read(
    tmp_path: Path,
) -> None:
    assert _remap_log(tmp_path, None) is None
    assert _remap_log(tmp_path, Path("/etc/passwd")) is None
    assert _remap_log(tmp_path, Path("/r/runs/01J/logs/../../../etc/passwd")) is None
    assert _remap_log(tmp_path, Path("/r/runs/01J/logs/a.log")) == (
        tmp_path / "runs" / "01J" / "logs" / "a.log"
    )
