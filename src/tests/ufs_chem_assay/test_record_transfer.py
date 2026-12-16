"""`record-benchmarks --transfer PAYLOAD`: the row of every evaluated test
run a transfer holds (runs/<graph run id>/tests/[<toolchain>/]<application>
[/<build>]/<test run id>/benchmark.csv), in sorted order, appended as
--tests-root appends a root's — on the laptop, from what `transfer` copied.
A tests root's history (its benchmarks.csv, which a payload also carries)
is never read, so a payload offers no other run's rows. The transfer is its
zipped payload (<name>.zip, unzipping to <name>/) or that directory
unzipped. One run failing does not stop the others."""

import logging
import shutil
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pytest_mock import MockerFixture
from ulid import ULID

import apptests
from benchmarks import read_test_benchmarks_csv
from cli.graph import TaskGraph, write_graph
from cli.layout import RunLayout
from cli.main import main
from logs import LOG_CONVENTIONS
from models.conventions import CONVENTIONS
from selection import SELECTION_CONVENTIONS
from tests.ufs_chem_assay.run_configs import make_test_run
from tests.ufs_chem_assay.test_stage_scope import _PROVENANCE

_CLI_LOGGER = f"{LOG_CONVENTIONS.logger_name}.cli"
_RUN = "01JRUN1"


def _started(
    top: Path,
    application: str,
    build: str | None = None,
    toolchain: str | None = "oneapi",
) -> Path:
    """A test run of the lane started under the payload's graph run (its
    ledger, no row yet); its directory."""
    test_run_id = str(ULID())
    run_dir = RunLayout(root_dir=top, run_id=_RUN).test_run_dir(
        toolchain, application, build, test_run_id
    )
    apptests.record_local(
        make_test_run(run_dir, test_run_id),
        application=application,
        toolchain=toolchain,
        build=build,
        provenance=_PROVENANCE,
    )
    (run_dir / "tests.out").write_text("tic: x\ntoc: y\n")
    return run_dir


def _evaluated(
    top: Path,
    application: str,
    build: str | None = None,
    toolchain: str | None = "oneapi",
) -> Path:
    """A test run evaluated (exit 0): its row in its own benchmark.csv and
    in the lane's tests root's history; its directory."""
    run_dir = _started(top, application, build, toolchain)
    tests_root = top
    for part in (toolchain, CONVENTIONS.tests_dirname, application, build):
        if part is not None:
            tests_root = tests_root / part
    apptests.evaluate(run_dir, tests_root, exit_status=0)
    return run_dir


def _payload_top(top: Path) -> None:
    """What makes `top` a transfer payload: its graph run's own copy of its
    task graph, and that run's effective config."""
    layout = RunLayout(root_dir=top, run_id=_RUN)
    layout.scripts_dir.mkdir(parents=True)
    layout.effective_config.write_text("{}\n")
    write_graph(
        top,
        TaskGraph(
            run_id=layout.run_id,
            created_at=datetime(2026, 12, 1, tzinfo=UTC),
            dry_run=False,
            nodes={},
        ),
    )
    (top / CONVENTIONS.task_graph).unlink()  # a payload carries no pointer


@pytest.fixture
def committed(tmp_path: Path, mocker: MockerFixture) -> Path:
    """The committed per-application files, in tmp_path instead of config/."""
    path = tmp_path / "config"
    mocker.patch(
        "cli.commands.record_benchmarks.SELECTION_CONVENTIONS",
        SELECTION_CONVENTIONS.model_copy(update={"builtin_config_dir": path}),
    )
    return path


@pytest.fixture
def transfer(tmp_path: Path) -> Path:
    """A transfer directory: CATChem's two builds and CECE evaluated, a
    MONETIO test run never evaluated, and in CECE's tests root the row of
    an earlier run the payload does not hold."""
    top = tmp_path / "transfer" / "assay-x"
    _payload_top(top)
    for build in ("compute", "musica"):
        _evaluated(top, "catchem", build)
    shutil.rmtree(_evaluated(top, "cece"))  # an earlier run: its row alone
    _evaluated(top, "cece")
    _started(top, "monetio")
    return top


def _lanes(messages: list[str], prefix: str) -> list[str]:
    """The lane each `recording` line names, the test run id dropped."""
    return [
        m.removeprefix("recording ").removeprefix(prefix).rsplit("/", 1)[0]
        for m in messages
        if m.startswith("recording ")
    ]


def _record(caplog: pytest.LogCaptureFixture, *args: str) -> tuple[int, list[str]]:
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        code = main(["record-benchmarks", *args])
    return code, [r.getMessage() for r in caplog.records if r.name == _CLI_LOGGER]


def test_every_test_run_is_recorded_in_order(
    transfer: Path, committed: Path, caplog: pytest.LogCaptureFixture
) -> None:
    code, messages = _record(caplog, f"--transfer={transfer}")
    assert code == 0
    tests = f"/runs/{_RUN}/tests/oneapi/"
    assert _lanes(messages, str(transfer)) == [
        f"{tests}catchem/compute",
        f"{tests}catchem/musica",
        f"{tests}cece",
    ]
    (monetio,) = (m for m in messages if "never evaluated" in m)
    assert monetio.startswith(f"{transfer}{tests}monetio/")
    assert (
        len(read_test_benchmarks_csv(committed / "catchem" / "tests-benchmarks.csv"))
        == 2
    )
    # The earlier run in CECE's history is not this payload's: not offered.
    assert (
        len(
            read_test_benchmarks_csv(
                transfer / "oneapi" / "tests" / "cece" / CONVENTIONS.benchmarks
            )
        )
        == 2
    )
    assert (
        len(read_test_benchmarks_csv(committed / "cece" / "tests-benchmarks.csv")) == 1
    )
    # Again: every run is already recorded.
    code, messages = _record(caplog, f"--transfer={transfer}")
    assert code == 0
    assert sum("0 appended" in m for m in messages) == 3


def test_a_dry_run_appends_nothing(
    transfer: Path, committed: Path, caplog: pytest.LogCaptureFixture
) -> None:
    code, messages = _record(caplog, f"--transfer={transfer}", "--dry-run")
    assert code == 0
    assert not committed.exists()
    assert sum(m.startswith("dry run: would append test run") for m in messages) == 3


def test_a_failing_run_does_not_stop_the_others(
    transfer: Path, committed: Path, caplog: pytest.LogCaptureFixture
) -> None:
    lane = RunLayout(root_dir=transfer, run_id=_RUN).tests_lane_dir(
        "oneapi", "catchem", "musica"
    )
    (musica,) = lane.iterdir()
    (musica / CONVENTIONS.test_run_benchmark).write_text("not,the,columns\n")
    code, messages = _record(caplog, f"--transfer={transfer}")
    assert code == 1
    assert (
        len(read_test_benchmarks_csv(committed / "catchem" / "tests-benchmarks.csv"))
        == 1
    )
    assert (
        len(read_test_benchmarks_csv(committed / "cece" / "tests-benchmarks.csv")) == 1
    )
    assert messages[-1] == f"record-benchmarks: 1 of 4 test runs in {transfer} failed"


def test_a_file_that_will_not_take_the_rows_fails_that_run(
    transfer: Path, committed: Path, caplog: pytest.LogCaptureFixture
) -> None:
    target = committed / "cece" / "tests-benchmarks.csv"
    target.parent.mkdir(parents=True)
    target.write_text("not,the,columns\n")
    code, messages = _record(caplog, f"--transfer={transfer}")
    assert code == 1
    assert messages[-1] == f"record-benchmarks: 1 of 4 test runs in {transfer} failed"


@pytest.mark.usefixtures("committed")
def test_a_transfer_without_a_test_run_records_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    top = tmp_path / "assay-y"
    _payload_top(top)
    code, messages = _record(caplog, f"--transfer={top}")
    assert code == 0
    assert messages == [f"{top} holds no test run (no runs/<id>/tests/…/tests.yaml)"]


@pytest.mark.usefixtures("committed")
def test_a_directory_transfer_did_not_write_is_refused(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    code, messages = _record(caplog, f"--transfer={tmp_path}")
    assert code == 1
    assert "not a transfer directory" in messages[-1]


def test_transfer_excludes_the_other_roots() -> None:
    with pytest.raises(SystemExit) as usage:
        main(["record-benchmarks", "--transfer=a", "--tests-root=b"])
    assert usage.value.code == 2


def _zipped(top: Path) -> Path:
    """The payload `transfer` writes: top's files under <top name>/."""
    archive = top.with_suffix(".zip")
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(top.rglob("*")):
            if path.is_file():
                zf.write(path, f"{top.name}/{path.relative_to(top)}")
    shutil.rmtree(top)
    return archive


def test_the_zipped_payload_is_read_as_its_directory(
    transfer: Path, committed: Path, caplog: pytest.LogCaptureFixture
) -> None:
    archive = _zipped(transfer)
    code, messages = _record(caplog, f"--transfer={archive}")
    assert code == 0
    tests = f"/runs/{_RUN}/tests/oneapi/"
    assert _lanes(messages, f"{archive}:assay-x") == [
        f"{tests}catchem/compute",
        f"{tests}catchem/musica",
        f"{tests}cece",
    ]
    assert (
        len(read_test_benchmarks_csv(committed / "catchem" / "tests-benchmarks.csv"))
        == 2
    )
    assert (
        len(read_test_benchmarks_csv(committed / "cece" / "tests-benchmarks.csv")) == 1
    )
    assert archive.is_file()  # read, never changed or left unpacked beside it
    assert sorted(p.name for p in archive.parent.iterdir()) == ["assay-x.zip"]


@pytest.mark.usefixtures("committed")
def test_a_zip_that_is_not_one_payload_is_refused(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    archive = tmp_path / "two.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("a/scripts/run-config.yaml", "{}\n")
        zf.writestr("b/scripts/run-config.yaml", "{}\n")
    code, messages = _record(caplog, f"--transfer={archive}")
    assert code == 1
    assert messages[-1] == (
        f"{archive} is not a transfer payload: it must hold one top directory "
        "(it holds a, b)"
    )


@pytest.mark.usefixtures("committed")
def test_a_file_that_is_not_a_zip_is_refused(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    archive = tmp_path / "broken.zip"
    archive.write_text("not a zip\n")
    code, messages = _record(caplog, f"--transfer={archive}")
    assert code == 1
    assert messages[-1] == f"{archive} is not a zip file"


def test_a_transfer_of_a_root_without_toolchains_is_recorded(
    tmp_path: Path, committed: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # Without toolchains a lane is runs/<id>/tests/<application>[/<build>],
    # with no toolchain directory in it.
    top = tmp_path / "transfer" / "assay-y"
    _payload_top(top)
    _evaluated(top, "cece", toolchain=None)
    _evaluated(top, "catchem", "compute", toolchain=None)
    code, messages = _record(caplog, f"--transfer={top}")
    assert code == 0
    tests = f"/runs/{_RUN}/tests/"
    assert _lanes(messages, str(top)) == [f"{tests}catchem/compute", f"{tests}cece"]
    assert (
        len(read_test_benchmarks_csv(committed / "cece" / "tests-benchmarks.csv")) == 1
    )
