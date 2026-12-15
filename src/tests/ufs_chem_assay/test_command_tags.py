"""Which harness command wrote a log: every harness log line carries the
command in brackets (`ufs-chem-assay.cli [watch]: ...`, `[pytest]` for the
pytest session), and every stage log `run` or `watch` writes under
<root>/runs/<run id>/logs starts with a header line naming the command, the script, the
run and the harness."""

import logging
import re
from pathlib import Path

from pytest_mock import MockerFixture

import logs
from cli.main import main
from cli.shell import log_header, write_script
from cli.stages import ShellScript
from identity import harness_commit, harness_version
from tests.ufs_chem_assay.run_configs import TEMPLATES_DIR

_GAEA_C7 = TEMPLATES_DIR / "gaea-c7.yaml"


def _formatted(message: str, name: str = "cli") -> str:
    """A record as the harness's own handler renders it."""
    (handler,) = [
        h
        for h in logging.getLogger(logs.LOG_CONVENTIONS.logger_name).handlers
        if not isinstance(h, logging.FileHandler)
    ]
    record = logging.getLogger(f"{logs.LOG_CONVENTIONS.logger_name}.{name}").makeRecord(
        f"{logs.LOG_CONVENTIONS.logger_name}.{name}",
        logging.INFO,
        __file__,
        1,
        message,
        (),
        None,
    )
    assert handler.filter(record)
    return handler.format(record)


def _probe(tmp_path: Path) -> Path:
    return write_script(
        ShellScript(name="probe-stub", text="#!/bin/bash\necho hello\n"),
        tmp_path / "scripts",
        9,
    )


# ── log lines ───────────────────────────────────────────────────────────────


def test_the_pytest_session_tags_its_lines() -> None:
    assert logs.current_command() == "pytest"
    assert _formatted("hello").endswith(" INFO ufs-chem-assay.cli [pytest]: hello")


def test_each_command_tags_its_lines(tmp_path: Path) -> None:
    # report on a root with no effective config: it fails at once, but the
    # command is set before anything is logged.
    assert main(["report", f"--root-dir={tmp_path}"]) == 1
    assert logs.current_command() == "report"
    assert _formatted("x").endswith(" ufs-chem-assay.cli [report]: x")
    # Any logger in the namespace, not only the CLI's: submit-tests runs
    # inside a test stage script, and its apptests line says so.
    logs.set_command("submit-tests")
    assert _formatted("submitted", name="apptests").endswith(
        " ufs-chem-assay.apptests [submit-tests]: submitted"
    )


# ── stage log headers ───────────────────────────────────────────────────────


def test_a_stage_log_starts_with_the_command_and_the_run(tmp_path: Path) -> None:
    logs.set_command("run")
    header = log_header(_probe(tmp_path), "01ABC").rstrip("\n")
    commit = harness_commit() or "unknown"
    assert re.fullmatch(
        rf"# ufs-chem-assay run: 09-probe-stub\.sh \(run 01ABC, harness "
        rf"{re.escape(harness_version())} {re.escape(commit)}, started "
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}\)",
        header,
    ), header


def test_a_resume_log_names_watch(tmp_path: Path) -> None:
    logs.set_command("watch")
    header = log_header(_probe(tmp_path), None).rstrip("\n")
    assert header.startswith("# ufs-chem-assay watch: 09-probe-stub.sh (harness ")


def test_run_records_one_run_id_across_every_graph_node(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    from cli.graph import read_graph

    mocker.patch("cli.commands.run.tick_graph")
    root = tmp_path / "root"
    code = main(
        [
            "run",
            f"--config-file={_GAEA_C7}",
            f"--root-dir={root}",
            "--application=all",
            "--stage=source",
            "--stage=build",
        ]
    )
    assert code == 0
    graph = read_graph(root)
    assert graph is not None
    assert {n.run_id for n in graph.nodes.values()} == {graph.run_id}
    assert len(graph.nodes) == 8  # 3 source, 4 build, 1 build-finish
