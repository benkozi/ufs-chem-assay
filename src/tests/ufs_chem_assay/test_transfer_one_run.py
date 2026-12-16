"""A transfer payload holds one graph run: the current one (the run the
root's graph.json names) or the one `--run` names. On a root with three
runs, the zip holds that run's directory, the logs of the nodes its graph
carried over and the test runs it carried over, each at its own
runs/<graph run id>/ path, and nothing else of the other runs; its default
name is assay-<platform>-<graph run id>. `report --transfer` on it says
what `report` says on the root for that run, and `record-benchmarks
--transfer` offers only the rows of the test runs it holds."""

import logging
import re
import subprocess
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from pytest_mock import MockerFixture

from applications.ufs_weather_model.summary import WM_SUMMARY_CONVENTIONS
from cli.graph import NodeRole, NodeState, read_graph, write_graph
from cli.layout import RunLayout
from cli.main import main
from cli.sessions import current_layout
from logs import LOG_CONVENTIONS
from tests.ufs_chem_assay.run_configs import TEMPLATES_DIR
from tests.ufs_chem_assay.test_stage_scope import _C7_RUN, _evaluated, _run_c7

_CLI_LOGGER = f"{LOG_CONVENTIONS.logger_name}.cli"


class _Runs:
    """A root after three graph runs of CECE on C7: one of source, build and
    test (test run `t1`), a `--stage test` rerun (`t2`), and a `--stage
    build` rerun that carries the second run's test node over."""

    def __init__(self, root: Path, ids: list[str], tests: list[str]) -> None:
        self.root = root
        self.first, self.second, self.third = ids
        self.t1, self.t2 = tests


def _ran(root: Path) -> str:
    """Every active node of the current run passed, each with a log under
    the run's logs/; the run's id."""
    graph = read_graph(root)
    assert graph is not None
    layout = RunLayout(root_dir=root, run_id=graph.run_id)
    layout.logs_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC) - timedelta(seconds=5)
    for node in graph.nodes.values():
        node.state = NodeState.PASSED
        node.exit_status = 0
        node.started_at = now
        node.finished_at = now
        node.log = layout.logs_dir / f"{node.id}-1.log"
        node.log.write_text(f"{node.id} ran\n")
    write_graph(root, graph)
    return graph.run_id


def _test_run_id(root: Path) -> str:
    graph = read_graph(root)
    assert graph is not None
    (node,) = (n for n in graph.nodes.values() if n.role is NodeRole.TEST)
    assert node.test_run_id is not None
    return node.test_run_id


@pytest.fixture
def runs(tmp_path: Path, mocker: MockerFixture) -> _Runs:
    root = tmp_path / "root"
    ids: list[str] = []
    tests: list[str] = []
    assert _run_c7(root, mocker, *_C7_RUN, application="cece") == 0
    ids.append(_ran(root))
    _evaluated(root, "cece")
    tests.append(_test_run_id(root))
    assert _run_c7(root, mocker, "--stage=test", application="cece") == 0
    ids.append(_ran(root))
    _evaluated(root, "cece")
    tests.append(_test_run_id(root))
    assert _run_c7(root, mocker, "--stage=build", application="cece") == 0
    ids.append(_ran(root))
    # What no payload holds: a session's output (it goes to the output
    # store), and a test run's weather-model plots.
    session = RunLayout(root_dir=root, run_id=ids[2]).session_dir("oneapi", "cece", "s")
    session.mkdir(parents=True)
    (session / "out.nc").write_bytes(b"netcdf")
    plots = (
        RunLayout(root_dir=root, run_id=ids[1]).test_run_dir(
            "oneapi", "cece", None, tests[1]
        )
        / WM_SUMMARY_CONVENTIONS.plots_dirname
    )
    plots.mkdir()
    (plots / "bias.png").write_bytes(b"png")
    (tmp_path / "transfer").mkdir()
    return _Runs(root, ids, tests)


def _config(tmp_path: Path) -> Path:
    path = tmp_path / "c7.local.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "extends": str(TEMPLATES_DIR / "gaea-c7.yaml"),
                "root_dir": str(tmp_path / "root"),
                "transfer": {"git": {"dir": str(tmp_path / "transfer")}},
            },
            sort_keys=False,
        )
    )
    return path


def _cli(caplog: pytest.LogCaptureFixture, *argv: str) -> tuple[int, list[str]]:
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        code = main(list(argv))
    return code, [r.getMessage() for r in caplog.records if r.name == _CLI_LOGGER]


def _transfer(
    tmp_path: Path,
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
    *args: str,
) -> tuple[int, list[str]]:
    mocker.patch(
        "transfer.git.subprocess.run",
        side_effect=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0),
    )
    return _cli(caplog, "transfer", f"--config-file={_config(tmp_path)}", *args)


def _members(archive: Path) -> list[str]:
    with zipfile.ZipFile(archive) as zf:
        names = [n for n in zf.namelist() if not n.endswith("/")]
    assert {name.split("/", 1)[0] for name in names} == {archive.stem}
    return sorted(name.split("/", 1)[1] for name in names)


def _body(lines: list[str]) -> list[str]:
    """A report's lines without those that name where it was read (the
    header, the YAML written) or that only a transfer's report has (what a
    test run ran against, since its checkout is not at hand)."""
    return [
        line
        for line in lines
        if not line.startswith(("report: ", "  ran: ", "wrote ", "a transfer "))
    ]


def _report_txt(archive: Path) -> str:
    with zipfile.ZipFile(archive) as zf:
        return zf.read(f"{archive.stem}/report.txt").decode()


def _recorded(caplog: pytest.LogCaptureFixture, payload: Path) -> list[str]:
    code, lines = _cli(
        caplog, "record-benchmarks", f"--transfer={payload}", "--dry-run"
    )
    assert code == 0
    return [
        line.split()[6]
        for line in lines
        if line.startswith("dry run: would append test run ")
    ]


def test_the_payload_holds_the_current_run_and_what_it_carried_over(
    tmp_path: Path,
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
    runs: _Runs,
) -> None:
    code, _lines = _transfer(tmp_path, mocker, caplog)
    assert code == 0
    # The default name is the platform and the graph run.
    archive = tmp_path / "transfer" / f"assay-gaea-c7-{runs.third}.zip"
    files = _members(archive)
    third, first, second = (
        f"runs/{runs.third}",
        f"runs/{runs.first}",
        f"runs/{runs.second}",
    )
    # The run's own directory, whole: its graph copy, scripts and logs.
    assert f"{third}/graph.json" in files
    assert f"{third}/scripts/run-config.yaml" in files
    assert f"{third}/logs/02-build-cece-oneapi-1.log" in files
    # What it carried over: the source node's log from the first run, the
    # test node's log and test run from the second; nothing else of them.
    carried = [f for f in files if not f.startswith(f"{third}/")]
    t2 = f"{second}/tests/oneapi/cece/{runs.t2}"
    assert carried == sorted(
        [
            f"{first}/logs/01-source-cece-oneapi-1.log",
            f"{second}/logs/04-test-cece-oneapi-1.log",
            f"{t2}/benchmark.csv",
            f"{t2}/tests.out",
            f"{t2}/tests.yaml",
            "manifest.json",
            "oneapi/tests/cece/benchmarks.csv",
            "report.txt",
        ]
    )
    # No pointer, no session output, no plots.
    assert "graph.json" not in files
    assert not any(
        "/sessions/" in f or WM_SUMMARY_CONVENTIONS.plots_dirname in f for f in files
    )
    # Only the test run it holds is offered for recording.
    assert _recorded(caplog, archive) == [runs.t2]


def test_report_transfer_says_what_report_says_on_the_root(
    tmp_path: Path,
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
    runs: _Runs,
) -> None:
    assert _transfer(tmp_path, mocker, caplog, "--name=now")[0] == 0
    archive = tmp_path / "transfer" / "now.zip"
    _code, on_root = _cli(caplog, "report", f"--root-dir={runs.root}")
    _code, of_payload = _cli(caplog, "report", f"--transfer={archive}")
    assert _body(of_payload) == _body(on_root)
    assert any(line.startswith("tests cece/oneapi ") for line in _body(on_root))
    # The report in the payload is the root's, for the run it holds.
    assert all(line in _report_txt(archive) for line in _body(on_root))


def test_run_names_an_earlier_graph_run(
    tmp_path: Path,
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
    runs: _Runs,
) -> None:
    code, _lines = _transfer(tmp_path, mocker, caplog, f"--run={runs.first}")
    assert code == 0
    archive = tmp_path / "transfer" / f"assay-gaea-c7-{runs.first}.zip"
    files = _members(archive)
    # The first run carried nothing over: its own directory, the tests
    # root's history, the manifest and the report.
    assert [f for f in files if not f.startswith(f"runs/{runs.first}/")] == [
        "manifest.json",
        "oneapi/tests/cece/benchmarks.csv",
        "report.txt",
    ]
    assert f"runs/{runs.first}/tests/oneapi/cece/{runs.t1}/tests.yaml" in files
    assert _recorded(caplog, archive) == [runs.t1]
    # Its report is the first run's, as `report --run` gives it on the root.
    _code, on_root = _cli(
        caplog, "report", f"--root-dir={runs.root}", f"--run={runs.first}"
    )
    _code, of_payload = _cli(caplog, "report", f"--transfer={archive}")
    assert _body(of_payload) == _body(on_root)
    assert all(line in _report_txt(archive) for line in _body(on_root))
    # That run's test run, and no later one counted as earlier.
    (tests,) = (line for line in _body(on_root) if line.startswith("tests "))
    assert f"run {runs.t1} " in tests
    assert not any("earlier runs" in line for line in _body(on_root))
    # The pointer still names the third run: --run reads, never moves it.
    assert current_layout(runs.root).run_id == runs.third


@pytest.mark.parametrize("run", ["01JNOSUCHRUN", "../escape"])
def test_run_must_name_a_graph_run_of_the_root(
    tmp_path: Path,
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
    runs: _Runs,
    run: str,
) -> None:
    code, lines = _transfer(tmp_path, mocker, caplog, f"--run={run}")
    assert code == 1
    assert re.fullmatch(rf"transfer: --run {re.escape(run)}: .*", lines[-1]), lines[-1]
    assert not any((tmp_path / "transfer").iterdir())
    code, lines = _cli(caplog, "report", f"--root-dir={runs.root}", f"--run={run}")
    assert code == 1


def test_report_run_goes_with_root_dir_only(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    code, lines = _cli(caplog, "report", f"--output-root={tmp_path}", "--run=01JRUN1")
    assert code == 1
    assert "--run" in lines[-1]
