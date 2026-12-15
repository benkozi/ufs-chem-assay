"""`ufs-chem-assay clean --config-file FILE`: old graph runs' directories go
once the output store holds them, as `transfer` left them; the current
run, runs it carries over, live runs and the root's own state stay. The
root here is three real dry runs of CATChem on C7, transferred to a
directory store; one test stubs `aws` for an S3 store, and `squeue` is
stubbed wherever a job is named."""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from pytest_mock import MockerFixture
from ulid import ULID

from cli import clean
from cli.graph import GraphNode, NodeState, read_graph, read_run_graph
from cli.layout import RunLayout
from cli.main import main
from jobs import (
    JobLedger,
    TestJob,
    TestLedger,
    TestProvenance,
    write_ledger,
    write_test_ledger,
)
from logs import LOG_CONVENTIONS
from platforms import Platform, Runtime
from tests.ufs_chem_assay.run_configs import TEMPLATES_DIR

_CLI_LOGGER = f"{LOG_CONVENTIONS.logger_name}.cli"
_T0 = datetime(2026, 12, 14, 12, tzinfo=UTC)


def _config(tmp_path: Path, *, s3: bool = True, store: str | None = None) -> Path:
    data: dict[str, object] = {
        "extends": str(TEMPLATES_DIR / "gaea-c7.yaml"),
        "root_dir": str(tmp_path / "root"),
        "selected_applications": ["catchem"],
        "selected_stages": ["source", "build", "test"],
        "outputs": {"store": store or str(tmp_path / "store")},
        "transfer": {"s3": {"enabled": s3}},
    }
    path = tmp_path / "c7.local.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    return path


@pytest.fixture
def runs(tmp_path: Path, mocker: MockerFixture) -> list[str]:
    """Three dry runs on one root, oldest first, with a tests root's
    history, a checkout with two build trees, and the store empty."""
    mocker.patch("cli.commands.run.tick_graph")
    config = _config(tmp_path)
    found = []
    for _ in range(3):
        assert main(["run", f"--config-file={config}", "--dry-run"]) == 0
        graph = read_graph(tmp_path / "root")
        assert graph is not None
        found.append(graph.run_id)
    root = tmp_path / "root"
    history = root / "oneapi" / "tests" / "catchem" / "compute"
    history.mkdir(parents=True)
    (history / "benchmarks.csv").write_text("history\n")
    for build in ("build-compute", "build-musica"):
        tree = root / "oneapi" / "CATChem" / build
        tree.mkdir(parents=True)
        (tree / "CMakeCache.txt").write_text("cache\n")
    (root / "oneapi" / "CATChem" / "src.F90").write_text("! source\n")
    return found


def _run_dir(tmp_path: Path, run_id: str) -> Path:
    return RunLayout(root_dir=tmp_path / "root", run_id=run_id).run_dir


def _mirror(tmp_path: Path, *run_ids: str) -> None:
    """`transfer --run <id> --to s3` of each, as the user's loop does."""
    for run_id in run_ids:
        code = main(
            [
                "transfer",
                f"--config-file={_config(tmp_path)}",
                f"--run={run_id}",
                "--to=s3",
            ]
        )
        assert code == 0


def _clean(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    *args: str,
    config: Path | None = None,
) -> tuple[int, list[str]]:
    caplog.clear()
    config = config or _config(tmp_path)
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        code = main(["clean", f"--config-file={config}", *args])
    return code, [r.getMessage() for r in caplog.records if r.name == _CLI_LOGGER]


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == _CLI_LOGGER and r.levelno == logging.WARNING
    ]


def _ledger(run_dir: Path, *, evaluated: bool, job_id: str | None = None) -> TestLedger:
    """A test run under the run, its ledger written."""
    test_run = (
        run_dir
        / "tests"
        / "oneapi"
        / "catchem"
        / "compute"
        / "01M9V0000000000000000000T1"
    )
    test_run.mkdir(parents=True)
    ledger = TestLedger(
        run_id=test_run.name,
        graph_run_id=run_dir.name,
        application="catchem",
        submitted_by="user@host",
        provenance=TestProvenance(
            platform=Platform.GAEA_C7,
            runtime=Runtime.SLURM,
            modulefile=None,
            build_type=None,
            cmake_args=None,
            application_commit=None,
            harness_version="0.1.0",
            harness_commit=None,
        ),
        job=None
        if job_id is None
        else TestJob(
            job_id=job_id,
            cluster="c7",
            script=test_run / "04-test.sbatch",
            timeout_s=60,
            queue_wait_s=60,
            submitted_at=_T0,
        ),
        out_path=test_run / "tests.out",
        junit_path=test_run / "tests.xml",
        evaluated_at=_T0 if evaluated else None,
        exit_status=0 if evaluated else None,
    )
    write_test_ledger(ledger, test_run)
    return ledger


def _session(tmp_path: Path, run_id: str, *, uploaded: bool) -> Path:
    """A driver session's output root under the run, and its zip in the
    store when `uploaded`."""
    session = _run_dir(tmp_path, run_id) / "sessions" / "catchem" / "default"
    session.mkdir(parents=True)
    session_id = "01M9V0000000000000000000S1"
    (session / "run.yaml").write_text(
        yaml.safe_dump({"run_id": session_id, "graph_run_id": run_id})
    )
    write_ledger(
        JobLedger(run_id=session_id, application="catchem", submitted_by="u@h"),
        session,
    )
    if uploaded:
        key = tmp_path / "store" / "runs" / run_id / "sessions" / "catchem" / "default"
        key.mkdir(parents=True)
        (key / f"{session_id}.zip").write_bytes(b"zip")
    return session


def _carry(tmp_path: Path, by: str, earlier: str) -> None:
    """Make run `by`'s graph copy carry over a node of run `earlier`."""
    graph = read_run_graph(tmp_path / "root", by)
    assert graph is not None
    node = next(iter(graph.nodes.values()))
    carried = GraphNode.model_validate(
        {**node.model_dump(), "run_id": earlier, "state": NodeState.PASSED}
    )
    graph.previous_nodes = {"01-source-earlier": carried}
    copy = RunLayout(root_dir=tmp_path / "root", run_id=by).graph_copy
    copy.write_text(json.dumps(graph.model_dump(mode="json")))


# ── selection and the plan ───────────────────────────────────────────────────


def test_the_plan_lists_exactly_what_apply_removes(
    tmp_path: Path, runs: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    _mirror(tmp_path, *runs)
    code, plan = _clean(tmp_path, caplog, "--keep=1")
    assert code == 0
    assert all(_run_dir(tmp_path, r).is_dir() for r in runs)
    would = [
        m.removeprefix("clean: would remove ")
        for m in plan
        if m.startswith("clean: would remove runs/")
    ]
    assert [w.split(" (")[0] for w in would] == [f"runs/{runs[1]}", f"runs/{runs[0]}"]
    assert plan[0] == "clean: dry run (pass --apply to remove)"
    assert plan[-1].endswith("; nothing removed without --apply")
    code, applied = _clean(tmp_path, caplog, "--keep=1", "--apply")
    assert code == 0
    assert [
        m.removeprefix("clean: removed ") for m in applied if "removed runs/" in m
    ] == would
    assert [r for r in runs if _run_dir(tmp_path, r).is_dir()] == [runs[2]]
    root = tmp_path / "root"
    for kept in (
        "graph.json",
        "root.yaml",
        "oneapi/tests/catchem/compute/benchmarks.csv",
    ):
        assert (root / kept).is_file()
    assert (root / "oneapi" / "CATChem" / "build-compute" / "CMakeCache.txt").is_file()
    assert applied[-1].startswith("clean: removed 2 path(s), ")


def test_a_run_goes_whole_with_its_test_runs_and_sessions(
    tmp_path: Path, runs: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    _ledger(_run_dir(tmp_path, runs[0]), evaluated=True)
    _session(tmp_path, runs[0], uploaded=True)
    _mirror(tmp_path, *runs)
    code, _ = _clean(tmp_path, caplog, "--keep=2", "--apply")
    assert code == 0
    assert not _run_dir(tmp_path, runs[0]).exists()
    assert _run_dir(tmp_path, runs[1]).is_dir()


def test_older_than_and_keep_must_both_select(
    tmp_path: Path, runs: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    _mirror(tmp_path, *runs)
    # The runs are seconds old: --older-than 1h selects none of them.
    code, messages = _clean(tmp_path, caplog, "--keep=1", "--older-than=1h", "--apply")
    assert code == 0
    assert all(_run_dir(tmp_path, r).is_dir() for r in runs)
    assert messages[-1].startswith("clean: removed 0 path(s)")


def test_selection_by_count_and_age() -> None:
    now = datetime(2026, 12, 14, tzinfo=UTC)
    old = str(ULID.from_datetime(now - timedelta(days=20)))
    new = str(ULID.from_datetime(now - timedelta(hours=1)))
    newest = str(ULID.from_datetime(now))
    ids = [newest, new, old]
    assert clean.selected_runs(ids, keep=None, older_than=None, now=now) == []
    assert clean.selected_runs(ids, keep=1, older_than=None, now=now) == [new, old]
    assert clean.selected_runs(
        ids, keep=None, older_than=timedelta(days=14), now=now
    ) == [old]
    assert clean.selected_runs(
        ids, keep=2, older_than=timedelta(minutes=30), now=now
    ) == [old]


@pytest.mark.parametrize(
    ("text", "age"),
    [
        ("14d", timedelta(days=14)),
        ("36h", timedelta(hours=36)),
        (" 1d ", timedelta(days=1)),
    ],
)
def test_an_age_is_days_or_hours(text: str, age: timedelta) -> None:
    assert clean.parse_age(text) == age


@pytest.mark.parametrize("text", ["0d", "2w", "d", "1.5h", ""])
def test_anything_else_is_not_an_age(text: str) -> None:
    with pytest.raises(ValueError, match="is not an age"):
        clean.parse_age(text)


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (
            [],
            "nothing to clean: pass --keep, --older-than or --working-state",
        ),
        (["--keep=0"], "--keep must be at least 1"),
        (["--keep=1", "--application=catchem"], "narrow --working-state"),
        (["--older-than=2w"], "--older-than: '2w' is not an age"),
    ],
)
def test_arguments_that_do_not_fit_are_refused(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, args: list[str], message: str
) -> None:
    code, messages = _clean(tmp_path, caplog, *args)
    assert code == 1
    assert message in messages[-1]


def test_a_config_that_does_not_load_is_an_error(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    code, messages = _clean(
        tmp_path, caplog, "--keep=1", config=tmp_path / "missing.yaml"
    )
    assert code == 1
    assert "missing.yaml" in messages[-1]


def test_a_root_without_runs_has_nothing_to_remove(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    code, messages = _clean(tmp_path, caplog, "--keep=1", "--apply")
    assert code == 0
    assert messages[-1] == (
        "clean: removed 0 path(s), 0.0 B; 0 run(s) in the root, 0 selected, 0 held back"
    )


def test_the_summary_counts_the_runs_keep_protects(
    tmp_path: Path, runs: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    # --keep covering every run selects none: the summary says the root still holds them
    _ = runs
    code, messages = _clean(tmp_path, caplog, "--keep=3", "--apply")
    assert code == 0
    assert messages[-1] == (
        "clean: removed 0 path(s), 0.0 B; 3 run(s) in the root, 0 selected, 0 held back"
    )


# ── what stays ───────────────────────────────────────────────────────────────


def test_the_current_run_and_what_it_carries_over_stay(
    tmp_path: Path, runs: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    _carry(tmp_path, runs[2], runs[0])
    _mirror(tmp_path, *runs)
    code, messages = _clean(tmp_path, caplog, "--keep=1", "--apply")
    assert code == 0
    assert _run_dir(tmp_path, runs[0]).is_dir()
    assert not _run_dir(tmp_path, runs[1]).exists()
    assert (
        f"clean: kept runs/{runs[0]}: its nodes are carried over by {runs[2]}"
        in messages
    )


def test_a_run_carried_over_needs_no_transfer_of_its_own(
    tmp_path: Path,
    runs: list[str],
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _carry(tmp_path, runs[2], runs[0])
    _mirror(tmp_path, runs[1], runs[2])  # the carried-over run never transferred
    gap = mocker.spy(clean, "mirror_gap")
    code, messages = _clean(tmp_path, caplog, "--keep=1", "--apply")
    assert code == 0
    assert _warnings(caplog) == []
    assert _run_dir(tmp_path, runs[0]).is_dir()
    assert not _run_dir(tmp_path, runs[1]).exists()
    assert (
        f"clean: kept runs/{runs[0]}: its nodes are carried over by {runs[2]}"
        in messages
    )
    assert [call.args[1].run_id for call in gap.call_args_list] == [runs[1]]


def test_a_run_carried_over_by_a_run_held_back_is_still_unsafe(
    tmp_path: Path, runs: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    # runs[1] stays because the store lacks it; runs[0], which it carries,
    # is not in the store either, and nothing that stays for good needs it.
    _carry(tmp_path, runs[1], runs[0])
    _mirror(tmp_path, runs[2])
    code, _ = _clean(tmp_path, caplog, "--keep=1", "--apply")
    assert code == 1
    assert all(_run_dir(tmp_path, r).is_dir() for r in runs)
    assert sorted(w.split(":")[1].strip() for w in _warnings(caplog)) == [
        f"kept runs/{runs[0]}",
        f"kept runs/{runs[1]}",
    ]


def test_the_current_run_stays_even_when_selected(
    tmp_path: Path, runs: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    _mirror(tmp_path, *runs)
    graph = read_run_graph(tmp_path / "root", runs[0])
    assert graph is not None
    (tmp_path / "root" / "graph.json").write_text(
        json.dumps(graph.model_dump(mode="json"))
    )
    code, messages = _clean(tmp_path, caplog, "--keep=1", "--apply")
    assert code == 0
    assert f"clean: kept runs/{runs[0]}: the current run" in messages
    assert not _run_dir(tmp_path, runs[1]).exists()
    assert messages[-1].endswith("; 3 run(s) in the root, 2 selected, 1 held back")


def test_a_run_with_an_unevaluated_test_run_stays(
    tmp_path: Path, runs: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    ledger = _ledger(_run_dir(tmp_path, runs[0]), evaluated=False)
    _mirror(tmp_path, *runs)
    code, messages = _clean(tmp_path, caplog, "--keep=1", "--apply")
    assert code == 0
    assert _run_dir(tmp_path, runs[0]).is_dir()
    assert (
        f"clean: kept runs/{runs[0]}: live: test run {ledger.run_id} is not evaluated"
        in messages
    )


def test_a_run_whose_job_is_still_queued_stays(
    tmp_path: Path,
    runs: list[str],
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _ledger(_run_dir(tmp_path, runs[0]), evaluated=True, job_id="4242")
    _mirror(tmp_path, *runs)
    squeue = mocker.patch("cli.clean.queue_states", return_value={"4242": "RUNNING"})
    code, messages = _clean(tmp_path, caplog, "--keep=1", "--apply")
    assert code == 0
    squeue.assert_called_once_with(["4242"], clusters="c7")
    assert (
        f"clean: kept runs/{runs[0]}: live: job(s) still in the queue: 4242" in messages
    )
    assert not _run_dir(tmp_path, runs[1]).exists()


def test_a_session_not_evaluated_keeps_its_run(
    tmp_path: Path,
    runs: list[str],
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    session = _session(tmp_path, runs[0], uploaded=True)
    ledger = yaml.safe_load((session / "jobs.yaml").read_text())
    ledger["jobs"] = [
        {
            "job_id": "77",
            "script": str(session / "x.sbatch"),
            "timeout_s": 60,
            "queue_wait_s": 60,
            "submitted_at": _T0.isoformat(),
            "suite": "s",
            "combo": "c",
            "combo_id": "01M9V0000000000000000000C1",
            "out_path": str(session / "x.out"),
        }
    ]
    (session / "jobs.yaml").write_text(yaml.safe_dump(ledger))
    _mirror(tmp_path, *runs)
    mocker.patch("cli.clean.queue_states", return_value={})
    code, messages = _clean(tmp_path, caplog, "--keep=2", "--apply")
    assert code == 0
    assert (
        f"clean: kept runs/{runs[0]}: live: session 01M9V0000000000000000000S1 "
        "is not evaluated" in messages
    )


def test_a_run_the_store_does_not_hold_stays_with_a_warning(
    tmp_path: Path, runs: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    _mirror(tmp_path, runs[1], runs[2])  # the oldest never transferred
    code, _ = _clean(tmp_path, caplog, "--keep=1", "--apply")
    assert code == 1
    assert _run_dir(tmp_path, runs[0]).is_dir()
    assert not _run_dir(tmp_path, runs[1]).exists()
    (warning,) = _warnings(caplog)
    assert warning.startswith(
        f"clean: kept runs/{runs[0]}: the store holds no zip of its current files (digest "
    )
    assert warning.endswith(f"found: no run zip): run `transfer --run {runs[0]}`")


def test_a_run_changed_since_its_transfer_stays(
    tmp_path: Path, runs: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    _mirror(tmp_path, *runs)
    (_run_dir(tmp_path, runs[0]) / "logs" / "later.log").write_text("after\n")
    code, _ = _clean(tmp_path, caplog, "--keep=1", "--apply")
    assert code == 1
    assert _run_dir(tmp_path, runs[0]).is_dir()
    (warning,) = _warnings(caplog)
    assert f"found: runs/{runs[0]}/assay-gaea-c7-{runs[0]}." in warning


def test_a_later_runs_history_does_not_unmirror_an_earlier_run(
    tmp_path: Path, runs: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    _mirror(tmp_path, *runs)
    history = tmp_path / "root" / "oneapi" / "tests" / "catchem" / "compute"
    (history / "benchmarks.csv").write_text("history\nanother row\n")
    (
        tmp_path / "root" / "oneapi" / "CATChem" / "build-compute" / "CMakeCache.txt"
    ).write_text("rebuilt\n")
    code, _ = _clean(tmp_path, caplog, "--keep=1", "--apply")
    assert code == 0
    assert not _run_dir(tmp_path, runs[0]).exists()


def test_unmirrored_removes_without_asking_the_store(
    tmp_path: Path, runs: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    code, messages = _clean(tmp_path, caplog, "--keep=1", "--unmirrored", "--apply")
    assert code == 0
    assert "clean: --unmirrored: the output store is not checked" in messages
    assert [r for r in runs if _run_dir(tmp_path, r).is_dir()] == [runs[2]]


def test_without_the_store_enabled_unmirrored_is_required(
    tmp_path: Path, runs: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    config = _config(tmp_path, s3=False)
    code, messages = _clean(tmp_path, caplog, "--keep=1", "--apply", config=config)
    assert code == 1
    assert "transfer.s3 is not enabled" in messages[-1]
    assert all(_run_dir(tmp_path, r).is_dir() for r in runs)
    code, _ = _clean(
        tmp_path, caplog, "--keep=1", "--unmirrored", "--apply", config=config
    )
    assert code == 0
    assert not _run_dir(tmp_path, runs[0]).exists()


def test_a_run_whose_session_zip_is_not_in_the_store_stays(
    tmp_path: Path, runs: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    _session(tmp_path, runs[0], uploaded=False)
    _mirror(tmp_path, *runs)
    code, _ = _clean(tmp_path, caplog, "--keep=2", "--apply")
    assert code == 1
    assert _run_dir(tmp_path, runs[0]).is_dir()
    (warning,) = _warnings(caplog)
    assert warning == (
        f"clean: kept runs/{runs[0]}: the store does not list its session zip "
        f"runs/{runs[0]}/sessions/catchem/default/01M9V0000000000000000000S1.zip: "
        "run `upload-output`"
    )


def test_a_session_without_a_run_id_is_not_safe(
    tmp_path: Path, runs: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    session = _session(tmp_path, runs[0], uploaded=True)
    (session / "run.yaml").write_text("graph_run_id: x\n")
    _mirror(tmp_path, *runs)
    code, _ = _clean(tmp_path, caplog, "--keep=2", "--apply")
    assert code == 1
    (warning,) = _warnings(caplog)
    assert warning.endswith("run.yaml has no run_id")


def test_unreadable_records_keep_the_run(
    tmp_path: Path, runs: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    _mirror(tmp_path, *runs)
    tests = _run_dir(tmp_path, runs[0]) / "tests" / "x"
    tests.mkdir(parents=True)
    (tests / "tests.yaml").write_text("- not a ledger\n")
    sessions = _run_dir(tmp_path, runs[0]) / "sessions" / "s"
    sessions.mkdir(parents=True)
    (sessions / "jobs.yaml").write_text("- not a ledger\n")
    (_run_dir(tmp_path, runs[1]) / "graph.json").unlink()
    code, _ = _clean(tmp_path, caplog, "--keep=1", "--apply")
    assert code == 1
    assert all(_run_dir(tmp_path, r).is_dir() for r in runs)
    first, second = _warnings(caplog)
    assert first == f"clean: kept runs/{runs[1]}: it holds no graph.json"
    assert "not a test ledger" in second


def test_a_graph_copy_that_does_not_parse_keeps_the_run(
    tmp_path: Path, runs: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    _mirror(tmp_path, *runs)
    (_run_dir(tmp_path, runs[0]) / "graph.json").write_text("{")
    code, _ = _clean(tmp_path, caplog, "--keep=1", "--apply")
    assert code == 1
    assert _run_dir(tmp_path, runs[0]).is_dir()
    (warning,) = _warnings(caplog)
    assert "not a task graph" in warning


def test_a_removal_that_fails_is_an_error(
    tmp_path: Path,
    runs: list[str],
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _mirror(tmp_path, *runs)
    mocker.patch(
        "cli.clean.remove", side_effect=PermissionError(13, "Permission denied")
    )
    code, messages = _clean(tmp_path, caplog, "--keep=2", "--apply")
    assert code == 1
    assert any(
        m.startswith(f"clean: cannot remove runs/{runs[0]} (")
        and m.endswith("Permission denied")
        for m in messages
    )


# ── an S3 store ──────────────────────────────────────────────────────────────


def test_an_unreachable_store_removes_nothing(
    tmp_path: Path,
    runs: list[str],
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    mocker.patch(
        "transfer.store.check_reachable",
        side_effect=ConnectionError("cannot reach ufs-chem.s3.amazonaws.com:443"),
    )
    config = _config(tmp_path, store="s3://ufs-chem/assay-output")
    code, _ = _clean(tmp_path, caplog, "--keep=1", "--apply", config=config)
    assert code == 1
    assert all(_run_dir(tmp_path, r).is_dir() for r in runs)
    assert len(_warnings(caplog)) == 2
    assert all("the store is unreachable: cannot reach" in w for w in _warnings(caplog))


def test_an_s3_store_is_listed_once_per_run(
    tmp_path: Path,
    runs: list[str],
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from tests.ufs_chem_assay.test_transfer import _Bucket

    bucket = _Bucket(mocker)
    config = _config(tmp_path, store="s3://ufs-chem/assay-output")
    for run_id in runs:
        assert (
            main(["transfer", f"--config-file={config}", f"--run={run_id}", "--to=s3"])
            == 0
        )
    listed = mocker.spy(clean, "keys_under")
    code, _ = _clean(tmp_path, caplog, "--keep=1", "--apply", config=config)
    assert code == 0
    assert [c.args[1] for c in listed.call_args_list] == [
        f"runs/{runs[1]}",
        f"runs/{runs[0]}",
    ]
    assert [r for r in runs if _run_dir(tmp_path, r).is_dir()] == [runs[2]]
    assert len(bucket.run_zips()) == 3  # nothing in the store is touched


def test_a_listing_that_fails_keeps_the_run(
    tmp_path: Path,
    runs: list[str],
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    mocker.patch("transfer.store.check_reachable")
    mocker.patch(
        "transfer.store.ls", side_effect=FileNotFoundError("'aws' not found on PATH")
    )
    config = _config(tmp_path, store="s3://ufs-chem/assay-output")
    code, _ = _clean(tmp_path, caplog, "--keep=2", "--apply", config=config)
    assert code == 1
    assert _run_dir(tmp_path, runs[0]).is_dir()
    (warning,) = _warnings(caplog)
    assert warning.endswith(
        f"cannot list s3://ufs-chem/assay-output/runs/{runs[0]}: 'aws' not found on PATH"
    )


def test_there_is_no_legacy_option(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with pytest.raises(SystemExit):
        _clean(tmp_path, caplog, "--legacy")


# ── --working-state ──────────────────────────────────────────────────────────


def test_working_state_build_removes_that_build_tree_alone(
    tmp_path: Path, runs: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    _ = runs
    checkout = tmp_path / "root" / "oneapi" / "CATChem"
    code, messages = _clean(
        tmp_path,
        caplog,
        "--working-state=build",
        "--application=catchem",
        "--build=compute",
        "--apply",
    )
    assert code == 0
    assert not (checkout / "build-compute").exists()
    assert (checkout / "build-musica" / "CMakeCache.txt").is_file()
    assert (checkout / "src.F90").is_file()
    assert any(
        m.startswith("clean: removed oneapi/CATChem/build-compute (") for m in messages
    )


def test_working_state_checkout_takes_its_build_trees_with_it(
    tmp_path: Path, runs: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    _ = runs
    code, messages = _clean(
        tmp_path, caplog, "--working-state=checkout", "--working-state=build", "--apply"
    )
    assert code == 0
    assert not (tmp_path / "root" / "oneapi" / "CATChem").exists()
    assert [
        m.split(" (")[0] for m in messages if m.startswith("clean: removed oneapi")
    ] == ["clean: removed oneapi/CATChem"]
    assert (
        tmp_path
        / "root"
        / "oneapi"
        / "tests"
        / "catchem"
        / "compute"
        / "benchmarks.csv"
    ).is_file()


def test_working_state_is_refused_while_the_root_is_live(
    tmp_path: Path,
    runs: list[str],
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    graph = read_graph(tmp_path / "root")
    assert graph is not None
    graph.dry_run = False
    (tmp_path / "root" / "graph.json").write_text(
        json.dumps(graph.model_dump(mode="json"))
    )
    running = mocker.patch("cli.commands.clean.live_running_nodes", return_value=[])
    code, messages = _clean(tmp_path, caplog, "--working-state=build")
    assert code == 1
    assert messages[-1].startswith(
        "clean: --working-state refused while the root is live (node(s) not started yet: "
    )
    running.return_value = ["04-test-catchem-oneapi-compute"]
    code, messages = _clean(tmp_path, caplog, "--working-state=build")
    assert code == 1
    assert "node(s) still running: 04-test-catchem-oneapi-compute" in messages[-1]
    assert (tmp_path / "root" / "oneapi" / "CATChem" / "build-compute").is_dir()
    _ledger(_run_dir(tmp_path, runs[0]), evaluated=False)
    graph.dry_run = True
    (tmp_path / "root" / "graph.json").write_text(
        json.dumps(graph.model_dump(mode="json"))
    )
    code, messages = _clean(tmp_path, caplog, "--working-state=build")
    assert code == 1
    assert messages[-1].endswith(
        f"({runs[0]}: test run 01M9V0000000000000000000T1 is not evaluated)"
    )


def test_a_reconcile_that_fails_falls_back_to_the_recorded_states(
    tmp_path: Path,
    runs: list[str],
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _ = runs
    graph = read_graph(tmp_path / "root")
    assert graph is not None
    graph.dry_run = False
    for node in graph.nodes.values():
        node.state = NodeState.PASSED
    (tmp_path / "root" / "graph.json").write_text(
        json.dumps(graph.model_dump(mode="json"))
    )
    mocker.patch("cli.commands.clean.load_effective", side_effect=ValueError("gone"))
    mocker.patch("cli.commands.clean.live_running_nodes", side_effect=KeyError("x"))
    code, _ = _clean(tmp_path, caplog, "--working-state=build", "--apply")
    assert code == 0
    assert not (tmp_path / "root" / "oneapi" / "CATChem" / "build-compute").exists()


def test_working_state_outside_the_root_is_refused(
    tmp_path: Path,
    runs: list[str],
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _ = runs
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    mocker.patch("cli.run_config.RunConfig.checkout_dir", return_value=elsewhere)
    code, messages = _clean(tmp_path, caplog, "--working-state=checkout", "--apply")
    assert code == 1
    assert messages[-1] == (
        f"clean: {elsewhere} is outside the root {tmp_path / 'root'}: never removed"
    )
    assert elsewhere.is_dir()


def test_working_state_is_refused_while_a_ledger_cannot_be_read(
    tmp_path: Path, runs: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    tests = _run_dir(tmp_path, runs[0]) / "tests" / "x"
    tests.mkdir(parents=True)
    (tests / "tests.yaml").write_text("- not a ledger\n")
    code, messages = _clean(tmp_path, caplog, "--working-state=build", "--apply")
    assert code == 1
    assert messages[-1].startswith(
        "clean: --working-state refused while the root is live "
        f"(unreadable: {runs[0]}: "
    )
    assert "not a test ledger" in messages[-1]
    assert (tmp_path / "root" / "oneapi" / "CATChem" / "build-compute").is_dir()


@pytest.mark.parametrize("held", [".", "oneapi", "runs"])
def test_working_state_never_removes_the_roots_own_state(
    tmp_path: Path,
    runs: list[str],
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
    held: str,
) -> None:
    _ = runs
    root = tmp_path / "root"
    checkout = root / held
    mocker.patch("cli.run_config.RunConfig.checkout_dir", return_value=checkout)
    code, messages = _clean(tmp_path, caplog, "--working-state=checkout", "--apply")
    assert code == 1
    assert messages[-1] == (
        f"clean: {checkout} is or holds the root's own state "
        "(root.yaml, graph.json, runs/ or a tests root): never removed"
    )
    assert (root / "graph.json").is_file()
    assert (root / "runs").is_dir()
    assert (
        root / "oneapi" / "tests" / "catchem" / "compute" / "benchmarks.csv"
    ).is_file()


def test_working_state_through_another_path_to_the_root(
    tmp_path: Path,
    runs: list[str],
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _ = runs
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path / "root")
    mocker.patch(
        "cli.run_config.RunConfig.checkout_dir",
        return_value=alias / "oneapi" / "CATChem",
    )
    code, messages = _clean(tmp_path, caplog, "--working-state=checkout", "--apply")
    assert code == 0
    assert not (tmp_path / "root" / "oneapi" / "CATChem").exists()
    assert any(m.startswith("clean: removed oneapi/CATChem (") for m in messages)


def test_size_of_counts_files_without_following_links(tmp_path: Path) -> None:
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "a").write_bytes(b"12345")
    os.symlink(tmp_path / "d" / "a", tmp_path / "d" / "link")
    assert clean.size_of(tmp_path / "d" / "a") == 5
    assert (
        clean.size_of(tmp_path / "d") == 5 + (tmp_path / "d" / "link").lstat().st_size
    )
    clean.remove(tmp_path / "d" / "link")
    assert (tmp_path / "d" / "a").is_file()
