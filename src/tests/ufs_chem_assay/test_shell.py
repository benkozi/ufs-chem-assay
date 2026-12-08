"""cli/shell.py: writing rendered scripts and their attachments, naming
timestamped log files, and formatting stage log headers."""

import re
from pathlib import Path

from cli.shell import log_header, log_path, write_script
from cli.stages import ShellScript


def test_log_path_and_header(tmp_path: Path) -> None:
    script = write_script(
        ShellScript(name="probe-stub", text="#!/bin/bash\necho hello\n"),
        tmp_path / "scripts",
        9,
    )
    assert script.name == "09-probe-stub.sh"
    log = log_path(tmp_path / "logs", script.stem)
    assert log.parent == tmp_path / "logs"
    assert (tmp_path / "logs").is_dir()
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
