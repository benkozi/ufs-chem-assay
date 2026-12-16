"""Writing rendered scripts and creating/heading their timestamped logs under
<root>/runs/<run id>/logs/, whose first line names the command that ran them."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from cli.stages import ShellScript
from identity import IDENTITY_CONVENTIONS, harness_commit, harness_version
from logs import current_command


def write_script(script: ShellScript, scripts_dir: Path, index: int) -> Path:
    """<scripts_dir>/<NN>-<stage>-<application>.sh, executable, overwritten
    per invocation; the script's attachments beside it under the same stem
    (the test stage's job script, <NN>-test-<application>.sbatch)."""
    scripts_dir.mkdir(parents=True, exist_ok=True)
    path = scripts_dir / f"{index:02d}-{script.name}.sh"
    path.write_text(script.text)
    path.chmod(0o755)
    for suffix, text in script.attachments.items():
        path.with_suffix(suffix).write_text(text)
    return path


def create_log(logs_dir: Path, name: str, now: datetime) -> Path:
    """A new, empty `<name>-<stamp>.log` under logs_dir, the stamp `now` in
    local time; created exclusively, so a name is never reused: when it is
    taken (two starts in one second), `<name>-<stamp>-2.log`, `-3`, ….
    Readers take a log from the graph node that names it, never by name."""
    logs_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{name}-{now.astimezone().strftime('%Y%m%d-%H%M%S')}"
    path = logs_dir / f"{stem}.log"
    attempt = 1
    while True:
        try:
            path.open("xb").close()
        except FileExistsError:
            attempt += 1
            path = logs_dir / f"{stem}-{attempt}.log"
        else:
            return path


def log_header(path: Path, run_id: str | None) -> str:
    """The stage log's first line: the command that ran the script (`run`,
    or `watch` for a resume script), the script, the run, the harness."""
    parts = [f"run {run_id}"] if run_id is not None else []
    parts.append(f"harness {harness_version()} {harness_commit() or 'unknown'}")
    parts.append(f"started {datetime.now().astimezone().isoformat(timespec='seconds')}")
    return f"# {IDENTITY_CONVENTIONS.harness_name} {current_command()}: {path.name} ({', '.join(parts)})\n"
