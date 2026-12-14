"""cli/shell.py: writing rendered scripts and their attachments, naming
timestamped log files, and formatting stage log headers."""

import re
from datetime import UTC, datetime
from pathlib import Path

from cli.shell import create_log, log_header, write_script
from cli.stages import ShellScript


def test_create_log_and_header(tmp_path: Path) -> None:
    script = write_script(
        ShellScript(name="probe-stub", text="#!/bin/bash\necho hello\n"),
        tmp_path / "scripts",
        9,
    )
    assert script.name == "09-probe-stub.sh"
    log = create_log(tmp_path / "logs", script.stem, datetime.now(UTC))
    assert log.parent == tmp_path / "logs"
    assert log.is_file()
    assert re.fullmatch(r"09-probe-stub-\d{8}-\d{6}\.log", log.name)
    header = log_header(script, "01RUN")
    assert header.startswith("# ufs-chem-assay ")
    assert "09-probe-stub.sh" in header
    assert "run 01RUN" in header
    assert header.endswith("\n")


def test_write_script_writes_the_attachments_beside_the_script(tmp_path: Path) -> None:
    # The test stage's job script: same stem, its own suffix, not executable.
    script = write_script(
        ShellScript(
            name="test-cece",
            text="#!/bin/bash\n",
            attachments={".sbatch": "#!/bin/bash\n#SBATCH -n 4\n"},
        ),
        tmp_path / "scripts",
        4,
    )
    job = tmp_path / "scripts" / "04-test-cece.sbatch"
    assert script.name == "04-test-cece.sh"
    assert job.read_text() == "#!/bin/bash\n#SBATCH -n 4\n"
    assert script.stat().st_mode & 0o111
    assert not job.stat().st_mode & 0o111


def test_a_log_name_is_never_reused(tmp_path: Path) -> None:
    # Two starts in one second: the stamp is the same, the file is not.
    now = datetime(2026, 12, 14, 18, 0, 0, tzinfo=UTC)
    stamp = now.astimezone().strftime("%Y%m%d-%H%M%S")
    logs = tmp_path / "logs"
    first = create_log(logs, "05-harness-cece", now)
    first.write_text("the first start\n")
    second = create_log(logs, "05-harness-cece", now)
    third = create_log(logs, "05-harness-cece", now)
    assert first.name == f"05-harness-cece-{stamp}.log"
    assert second.name == f"05-harness-cece-{stamp}-2.log"
    assert third.name == f"05-harness-cece-{stamp}-3.log"
    assert first.read_text() == "the first start\n"
    assert second.is_file()
    assert third.is_file()
