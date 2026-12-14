"""One directory per graph run: everything `run` produces as evidence —
its transcript, effective config, rendered scripts, stage logs and a copy
of its task graph — under <root>/runs/<graph run id>/, so runs on one root
never overwrite or mix with each other; <root>/graph.json stays the pointer
to the current run that watch, cancel and report read."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError
from pytest_mock import MockerFixture

from applications.base import Stage
from applications.registry import get_application
from cli.graph import (
    GraphNode,
    NodeKind,
    NodeRole,
    NodeState,
    TaskGraph,
    read_graph,
    write_graph,
)
from cli.layout import GRAPH_RUN_ID_ENV, RunLayout
from cli.main import main
from cli.run_config import RunConfig
from cli.sessions import (
    all_nodes,
    current_layout,
    load_effective,
    session_logs_dir,
)
from models.conventions import CONVENTIONS
from tests.ufs_chem_assay.run_configs import TEMPLATES_DIR


def _daily(tmp_path: Path, **keys: object) -> Path:
    """A personal file over the C7 template, its root under tmp_path."""
    data: dict[str, object] = {
        "extends": str(TEMPLATES_DIR / "gaea-c7.yaml"),
        "root_dir": str(tmp_path / "root"),
        **keys,
    }
    path = tmp_path / "c7.local.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    return path


def _run(mocker: MockerFixture, config: Path, *args: str) -> int:
    mocker.patch("cli.commands.run.tick_graph")
    return main(["run", f"--config-file={config}", *args])


def _runs(root: Path) -> list[Path]:
    return sorted(p for p in (root / CONVENTIONS.runs_dirname).iterdir() if p.is_dir())


def test_the_layout_names_every_path_of_a_run(tmp_path: Path) -> None:
    layout = RunLayout(root_dir=tmp_path, run_id="01ABC")
    run_dir = tmp_path / "runs" / "01ABC"
    assert layout.run_dir == run_dir
    assert layout.logs_dir == run_dir / "logs"
    assert layout.scripts_dir == run_dir / "scripts"
    assert layout.graph_copy == run_dir / "graph.json"
    assert layout.effective_config == run_dir / "scripts" / "run-config.yaml"
    assert layout.transcript == run_dir / "logs" / "assay-run.log"


def test_the_layout_names_are_conventions() -> None:
    assert CONVENTIONS.runs_dirname == "runs"
    assert CONVENTIONS.logs_dirname == "logs"
    assert CONVENTIONS.scripts_dirname == "scripts"
    assert CONVENTIONS.run_transcript == "assay-run.log"
    assert GRAPH_RUN_ID_ENV == "ASSAY_GRAPH_RUN_ID"


def test_a_run_id_must_be_a_plain_name(tmp_path: Path) -> None:
    for bad in ("", "../up", "a/b", ".hidden"):
        with pytest.raises(ValidationError, match="run_id"):
            RunLayout(root_dir=tmp_path, run_id=bad)


def test_a_config_knows_its_run_layout(tmp_path: Path) -> None:
    config = RunConfig.from_yaml(_daily(tmp_path), resolve_application=get_application)
    assert config.run_id is None
    with pytest.raises(ValueError, match="no run id"):
        _ = config.layout
    stamped = config.model_copy(update={"run_id": "01XYZ"})
    assert stamped.layout == RunLayout(root_dir=config.root_dir, run_id="01XYZ")
    # A derived config keeps its run.
    assert stamped.for_toolchain("oneapi").layout == stamped.layout


def test_a_toolchain_cannot_be_named_runs(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="'runs'"):
        RunConfig.from_yaml(
            _daily(tmp_path, toolchains={"runs": {"modulefile": "x"}}),
            resolve_application=get_application,
        )


def test_write_graph_writes_the_pointer_and_the_runs_copy(tmp_path: Path) -> None:
    graph = TaskGraph(run_id="01RUN", created_at=datetime(2026, 12, 14, tzinfo=UTC))
    path = write_graph(tmp_path, graph)
    assert path == tmp_path / "graph.json"
    copy = RunLayout(root_dir=tmp_path, run_id="01RUN").graph_copy
    assert copy.read_text() == path.read_text()
    assert read_graph(tmp_path) == graph


def test_two_runs_in_one_second_keep_their_own_directories(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    # Names no longer carry a timestamp, so the same second cannot collide.
    config = _daily(tmp_path, selected_applications=["catchem"])
    root = tmp_path / "root"
    assert _run(mocker, config, "--dry-run") == 0
    (first,) = _runs(root)
    first_files = {
        p.relative_to(first): p.read_bytes() for p in first.rglob("*") if p.is_file()
    }
    assert _run(mocker, config, "--stage=build") == 0
    second = next(p for p in _runs(root) if p != first)
    # The first run's evidence is untouched by the second.
    assert {
        p.relative_to(first): p.read_bytes() for p in first.rglob("*") if p.is_file()
    } == first_files
    for run_dir in (first, second):
        layout = RunLayout(root_dir=root, run_id=run_dir.name)
        assert layout.transcript.is_file()
        assert layout.effective_config.is_file()
        assert list(layout.scripts_dir.glob("*.sh"))
        assert read_graph(root) is not None
        assert layout.graph_copy.is_file()
    assert (
        "dry run: wrote"
        in RunLayout(root_dir=root, run_id=first.name).transcript.read_text()
    )
    # The pointer names the latest run, whose copy it equals.
    pointer = read_graph(root)
    assert pointer is not None
    assert pointer.run_id == second.name
    assert (root / "graph.json").read_text() == (second / "graph.json").read_text()
    # Nothing is written to the root's old shared directories.
    assert not (root / "logs").exists()
    assert not (root / "scripts").exists()


def test_the_effective_config_records_its_run(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    assert _run(mocker, _daily(tmp_path), "--dry-run") == 0
    root = tmp_path / "root"
    (run_dir,) = _runs(root)
    effective = yaml.safe_load(
        RunLayout(root_dir=root, run_id=run_dir.name).effective_config.read_text()
    )
    assert effective["run_id"] == run_dir.name
    graph = read_graph(root)
    assert graph is not None
    assert graph.run_id == run_dir.name
    assert all(node.run_id == run_dir.name for node in graph.nodes.values())


def test_load_effective_reads_the_named_run_or_the_current_one(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    root = tmp_path / "root"
    assert _run(mocker, _daily(tmp_path, selected_stages=["source"]), "--dry-run") == 0
    (first,) = _runs(root)
    assert _run(mocker, _daily(tmp_path, selected_stages=["build"]), "--dry-run") == 0
    (second,) = (p for p in _runs(root) if p != first)
    # A harness command rendered by the first run reads the first run's
    # config even though graph.json names the second.
    assert load_effective(root, first.name).selected_stages == ["source"]
    assert load_effective(root, first.name).run_id == first.name
    assert load_effective(root).selected_stages == ["build"]
    assert current_layout(root) == RunLayout(root_dir=root, run_id=second.name)


def test_load_effective_without_a_run_names_the_command(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"graph\.json does not exist"):
        load_effective(tmp_path)
    with pytest.raises(ValueError, match=r"run-config\.yaml does not exist"):
        load_effective(tmp_path, "01NONE")


def test_a_bad_root_dir_is_one_error(tmp_path: Path, mocker: MockerFixture) -> None:
    blocker = tmp_path / "root"
    blocker.write_text("a file, not a directory")
    assert _run(mocker, _daily(tmp_path), "--dry-run") == 1


def _session_node(role: NodeRole, run_id: str, session: str = "s") -> GraphNode:
    return GraphNode(
        id=f"{role.value}-{session}-{run_id}",
        script=f"{role.value}.sh",
        role=role,
        stage=Stage.RESUME if role is NodeRole.RESUME else Stage.HARNESS,
        application="cece",
        toolchain=None,
        build=None,
        session=session,
        kind=NodeKind.LOCAL,
        state=NodeState.PASSED,
        run_id=run_id,
    )


def test_a_sessions_logs_are_where_its_last_run_wrote_them(tmp_path: Path) -> None:
    def logs(run_id: str) -> Path:
        return RunLayout(root_dir=tmp_path, run_id=run_id).logs_dir

    t0 = datetime(2026, 12, 14, tzinfo=UTC)
    assert session_logs_dir(tmp_path, None, None, "cece", "s") is None
    assert all_nodes(None) == {}
    # A dry run ran nothing: the current run's logs.
    dry = TaskGraph(run_id="03NOW", created_at=t0, dry_run=True)
    assert session_logs_dir(tmp_path, dry, None, "cece", "s") == logs("03NOW")
    # The harness node's run, unless a resume node ran the session since.
    graph = TaskGraph(
        run_id="03NOW",
        created_at=t0,
        previous_nodes={"h": _session_node(NodeRole.HARNESS, "01HARNESS")},
    )
    assert session_logs_dir(tmp_path, graph, None, "cece", "s") == logs("01HARNESS")
    graph.previous_nodes["r"] = _session_node(NodeRole.RESUME, "02RESUME")
    assert session_logs_dir(tmp_path, graph, None, "cece", "s") == logs("02RESUME")
    # Another session's nodes are not this one's.
    assert session_logs_dir(tmp_path, graph, None, "cece", "other") == logs("03NOW")
    assert session_logs_dir(tmp_path, graph, "gnu", "cece", "s") == logs("03NOW")


def test_a_harness_command_reads_the_run_it_is_given(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    # A stage script's harness command names its own graph run: an unknown
    # run is one error naming that run's effective config, whatever
    # graph.json names.
    root = tmp_path / "root"
    assert _run(mocker, _daily(tmp_path), "--dry-run") == 0
    missing = RunLayout(root_dir=root, run_id="01NONE").effective_config
    for command in (
        ["submit-tests", "--application=cece"],
        ["evaluate-tests", "--application=cece"],
        ["prepare-wm-rt", "--application=ufs-weather-model"],
    ):
        caplog.clear()
        args = [*command, f"--root-dir={root}", "--run-id=01NONE"]
        assert main(args) == 1, command
        assert any(str(missing) in r.getMessage() for r in caplog.records), command
