"""One driver invocation per combination: docker run against the
application's image (local); a host process behind an optional launcher
prefix (native, inside an allocation); or one Slurm job submitted from a
login node (slurm — RDHPC machines have no docker, and the harness's
Python must never see the driver's module environment) in two halves:
`submit_driver_job` (sbatch --parsable, the job id) and `finish_driver_job`
(poll until the job leaves the queue, judge it by its accounting), so a
session can submit every job up front and a later session can finish them
from the ledger (jobs.py).

The application adapter supplies the image, driver path, checkout, and
container mount point (through its settings and constants); everything
about *how* to run is here and shared."""

from __future__ import annotations

import math
import shlex
import subprocess
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from jinja2 import Environment, StrictUndefined
from pydantic import BaseModel, ConfigDict, Field, InstanceOf

from applications.base import Application, ApplicationSettings
from applications.driver_config import DriverConfig
from benchmarks import SlurmAccounting
from combos import Combo
from identity import IDENTITY_CONVENTIONS
from jobs import (
    JobRef,
    SlurmJobError,
    SlurmJobTimeout,
    SubmittedJob,
    submission_command,
    submit_job,
    wait_for_job,
)
from lmod import module_lines as lmod_lines
from logs import get_logger
from models.base import StrictModel
from models.conventions import CONVENTIONS
from platforms import Runtime, module_init
from settings import Settings


class RunnerConventions(StrictModel):
    """The driver runner's job templates and the answers it recognizes."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    mounts_denied: bytes = Field(
        b"mounts denied",
        description=(
            "What `docker run` prints when Docker Desktop does not share a bind "
            "mount's host path (Settings > Resources > File sharing)."
        ),
    )
    template_path: Path = Field(
        Path(__file__).resolve().parent / "templates" / "driver-job.sbatch.j2",
        description=(
            "The slurm job-script template: one rendered `<combo_id>.sbatch` per "
            "driver call, written beside the combo's yaml and out so a job is "
            "reproducible by hand (`sbatch <combo_id>.sbatch`). StrictUndefined: a "
            "missing variable fails the render, never the job."
        ),
    )
    job_name_prefix: str = Field(
        f"{IDENTITY_CONVENTIONS.harness_name}-",
        description="What every harness job's name starts with",
    )

    @property
    def tests_template_path(self) -> Path:
        """The test stage's job template: the driver job's without the srun, the test runner (ctest) the launcher there"""
        return self.template_path.with_name("tests-job.sbatch.j2")

    @property
    def build_template_path(self) -> Path:
        """The compute-node build stage's job template: a body under `set -euo pipefail` with an EXIT trap for toc/report-mem and the build marker"""
        return self.template_path.with_name("build-job.sbatch.j2")


RUNNER_CONVENTIONS = RunnerConventions()


logger = get_logger("runner")


def slurm_minutes(timeout_s: int) -> int:
    """Slurm time limits are whole minutes: round the suite timeout up, floor 1."""
    return max(1, math.ceil(timeout_s / 60))


def sbatch_directives(sbatch_args: str) -> list[str]:
    """ASSAY_SBATCH_ARGS as one directive per option: an option followed by a
    value that is not itself an option pairs with it (`-A epic`); anything
    else stands alone (`--exclusive`, `--mem=4g`)."""
    tokens = shlex.split(sbatch_args)
    directives: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        nxt = tokens[index + 1] if index + 1 < len(tokens) else None
        if (
            token.startswith("-")
            and "=" not in token
            and nxt is not None
            and not nxt.startswith("-")
        ):
            directives.append(f"{token} {nxt}")
            index += 2
        else:
            directives.append(token)
            index += 1
    return directives


def render_job_script(
    *,
    job_name: str,
    out_path: Path,
    root_dir: Path,
    minutes: int,
    directives: list[str],
    module_lines: list[str],
    env: dict[str, str],
    command: str,
    srun_args: str,
    template_text: str | None = None,
    extra: dict[str, object] | None = None,
) -> str:
    """The job script text for one command: every per-job setting as a
    #SBATCH directive, the module block (`module_lines`: lmod.module_lines,
    empty for no module environment), the exports, then `srun <srun_args> <command>` — MPI programs inside a batch
    job need Slurm's PMI endpoint, which only srun provides — bracketed by
    tic/toc timestamps and followed by RDHPCS's report-mem when present, so
    the job's output records its own wall time and memory."""
    text = (
        RUNNER_CONVENTIONS.template_path.read_text()
        if template_text is None
        else template_text
    )
    # Not HTML: the template is a bash/Slurm batch script and the values are
    # the harness's own validated config. Autoescaping would corrupt shell
    # operators and quotes; CodeQL's py/jinja2/autoescape-false is dismissed
    # as a false positive for this site (design/fix/20261016-1547-codeql-dependabot-alerts).
    template = Environment(
        undefined=StrictUndefined, keep_trailing_newline=True
    ).from_string(text)
    return template.render(
        job_name=job_name,
        out_path=str(out_path),
        root_dir=str(root_dir),
        minutes=minutes,
        directives=directives,
        module_lines=module_lines,
        env=env,
        command=command,
        srun_args=srun_args,
        **(extra or {}),
    )


def driver_command(
    app_settings: ApplicationSettings,
    driver_yaml: PurePosixPath,
    *,
    app: Application | None = None,
    host_yaml: Path | None = None,
) -> list[str]:
    """The driver invocation as the job (or host process) runs it, relative
    to the checkout it runs in."""
    args = (
        [str(driver_yaml)]
        if app is None
        else app.driver_arguments(driver_yaml, host_yaml=host_yaml)
    )
    return [app_settings.driver_path, *args]


def job_module_lines(
    settings: Settings, app_settings: ApplicationSettings
) -> list[str]:
    """The module block of a driver job: the application's modulefile loaded
    from its module paths (default: the checkout's own modulefiles) after
    its module_env exports, cleared the platform's way — what the build
    stage loaded, read back from the settings the harness stage exported.
    Empty without a modulefile."""
    if app_settings.modulefile is None:
        return []
    return lmod_lines(
        init=module_init(settings.platform),
        env=app_settings.module_env_pairs,
        paths=app_settings.resolved_modulepath(),
        modulefile=app_settings.modulefile,
    )


def job_script_path(out_path: Path) -> Path:
    """<combo_dir>/<combo_id>.sbatch, beside the .out and .yaml."""
    return out_path.with_suffix(".sbatch")


def write_job_script(
    settings: Settings,
    app_settings: ApplicationSettings,
    driver_yaml: PurePosixPath,
    out_path: Path,
    timeout_s: int,
    *,
    app: Application | None = None,
    host_yaml: Path | None = None,
) -> Path:
    """Render and write the combo's job script from the settings; returns
    its path. Idempotent — the dry run writes it as a recorded artifact and
    the real run writes the same text before submitting."""
    assert app_settings.root_dir is not None  # guarded at collection
    script = job_script_path(out_path)
    script.write_text(
        render_job_script(
            job_name=f"{RUNNER_CONVENTIONS.job_name_prefix}{out_path.stem}",
            out_path=out_path,
            root_dir=app_settings.root_dir,
            minutes=slurm_minutes(timeout_s),
            directives=sbatch_directives(settings.sbatch_args),
            module_lines=job_module_lines(settings, app_settings),
            env=settings.job_env_pairs,
            command=" ".join(
                shlex.quote(part)
                for part in driver_command(
                    app_settings, driver_yaml, app=app, host_yaml=host_yaml
                )
            ),
            srun_args=settings.srun_args,
        )
    )
    return script


def _clock_line(label: str) -> bytes:
    # The two clock lines the launch writes around the driver, in every
    # runtime: the slurm template echoes them in the job; docker and native
    # get them from the runner around the subprocess (CONVENTIONS.clock_format,
    # which benchmarks.parse_tic_toc reads back).
    return f"{label}: {datetime.now(UTC).strftime(CONVENTIONS.clock_format)}\n".encode()


__all__ = ["SlurmJobError", "SlurmJobTimeout"]  # defined in jobs; re-exported


class DriverExecution(BaseModel):
    """What the runner knows about how one driver call was launched: the
    Slurm job id and, once the job has ended, its accounting under the
    slurm runtime; None elsewhere."""

    model_config = ConfigDict(frozen=True)

    job_id: str | None
    accounting: SlurmAccounting | None = None


class DriverRunResult(BaseModel):
    """Outcome of one driver invocation. The driver-run fixture never raises;
    execution failure is reported explicitly by test_driver_execution and
    downstream assertion tests skip."""

    model_config = ConfigDict(frozen=True)

    # InstanceOf: Combo is enumeration machinery (callables, enum members),
    # validated by isinstance rather than deep pydantic validation.
    combo: InstanceOf[Combo]
    combo_dir: Path
    out_path: Path
    config: InstanceOf[DriverConfig]  # the adapter's subclass, kept as-is
    error: InstanceOf[Exception] | None
    execution: DriverExecution = DriverExecution(job_id=None)
    duration_s: float = 0.0  # docker/native: the harness clock around the call; slurm: submission to end, queue included
    timeout_s: int = 0  # the effective per-combination timeout


def docker_prefix(
    app_settings: ApplicationSettings,
    workdir: PurePosixPath,
    output_mount: tuple[Path, PurePosixPath] | None = None,
) -> list[str]:
    """`docker run` up to and including the image: the checkout bind-mounted
    at the application's workdir (plus the output root when it lies outside
    it), cwd there, and the run-as-root MPI environment (harmless where not
    needed)."""
    command = [
        "docker",
        "run",
        "--rm",
        "-v",
        f"{app_settings.root_dir}:{workdir}",  # bind mount: <host path>:<container path>
    ]
    if output_mount is not None:
        # An output root outside the checkout mount (under `run` a session's
        # root, else the pytest tmp default) needs its own bind mount so
        # artifacts survive --rm.
        host_root, container_root = output_mount
        command += ["-v", f"{host_root}:{container_root}"]
    command += [
        "-w",
        str(workdir),
        "-e",
        "OMPI_ALLOW_RUN_AS_ROOT=1",
        "-e",
        "OMPI_ALLOW_RUN_AS_ROOT_CONFIRM=1",
        app_settings.docker_image,
    ]
    return command


def build_command(
    settings: Settings,
    app: Application,
    app_settings: ApplicationSettings,
    driver_yaml: PurePosixPath,
    output_mount: tuple[Path, PurePosixPath] | None = None,
    *,
    job_script: Path | None = None,
    host_yaml: Path | None = None,
) -> list[str]:
    """The command the harness runs for one combination, per settings.runtime.

    docker: the shared docker prefix, then the driver; driver_yaml is a
    container path.
    native: the launcher prefix, the driver resolved against the checkout,
    and driver_yaml as a host path; output_mount is meaningless and ignored.
    slurm: the submission of the combo's rendered job script (no --wait:
    the session polls for the job) — everything else (cwd, output, time
    limit, directives, modules, the srun launch) is inside the script.
    """
    if settings.runtime is Runtime.NATIVE:
        assert app_settings.root_dir is not None  # guarded at collection
        driver = app_settings.root_dir / app_settings.driver_path
        return [
            *settings.launcher_argv,
            str(driver),
            *app.driver_arguments(driver_yaml, host_yaml=host_yaml),
        ]
    if settings.runtime is Runtime.SLURM:
        assert job_script is not None, "slurm submits a rendered job script"
        return submission_command(job_script)
    return [
        *docker_prefix(app_settings, app.container_workdir, output_mount),
        *driver_command(app_settings, driver_yaml, app=app, host_yaml=host_yaml),
    ]


def _print_output(out_path: Path, output: bytes) -> None:
    # out_path.stem is the combo name. Visibility is delegated to pytest's
    # capture model: shown live with -s, in failure reports otherwise.
    print(f"----- driver output [{out_path.stem}] -----")
    print(output.decode("utf-8", errors="replace"), end="")
    print(f"----- end driver output [{out_path.stem}] -----")


def run_driver(
    settings: Settings,
    app: Application,
    app_settings: ApplicationSettings,
    driver_yaml: PurePosixPath,
    out_path: Path,
    timeout_s: int,
    output_mount: tuple[Path, PurePosixPath] | None = None,
    *,
    host_yaml: Path | None = None,
) -> DriverExecution:
    """Run one driver invocation (a fresh container, a host process, or a
    Slurm job); returns what the runner knows about the launch (the job id
    under slurm).

    Combined stdout/stderr is written to out_path and printed whether the run
    passes or fails, bracketed by `tic:`/`toc:` clock lines (the slurm job
    writes its own; a failed or timed-out call has tic and no toc); a nonzero
    exit re-raises CalledProcessError to fail the test, and a hung driver
    fails with TimeoutExpired after timeout_s. Natively the process runs in
    the checkout (cwd = root_dir), so the relative driver path and
    cwd-relative data paths resolve as they do under docker's -w <workdir>;
    the environment is inherited as-is (modules, MPI hints are the caller's
    job). The slurm runtime is not run here: the session submits every job
    (submit_driver_job) and finishes each one (finish_driver_job).
    """
    if settings.runtime is Runtime.SLURM:
        raise RuntimeError(
            "the slurm runtime is asynchronous: the session submits with "
            "submit_driver_job and evaluates with finish_driver_job"
        )
    command = build_command(
        settings,
        app,
        app_settings,
        driver_yaml,
        output_mount=output_mount,
        host_yaml=host_yaml,
    )
    cwd = app_settings.root_dir if settings.runtime is Runtime.NATIVE else None
    tic = _clock_line("tic")
    try:
        output = subprocess.check_output(
            command, stderr=subprocess.STDOUT, timeout=timeout_s, cwd=cwd
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        captured = tic + (exc.output or b"")
        out_path.write_bytes(captured)
        _print_output(out_path, captured)
        if (
            settings.runtime is Runtime.DOCKER
            and RUNNER_CONVENTIONS.mounts_denied in (exc.output or b"").lower()
        ):
            mounted = (
                output_mount[0] if output_mount is not None else app_settings.root_dir
            )
            logger.error(
                "docker cannot mount %s: Docker Desktop does not share it; add it "
                "(or a directory above it) under Settings > Resources > File sharing, "
                "or use a root under a shared directory (/Users, /Volumes, /private, "
                "/tmp, /var/folders by default)",
                mounted,
            )
        raise
    captured = tic + output + _clock_line("toc")
    out_path.write_bytes(captured)
    _print_output(out_path, captured)
    return DriverExecution(job_id=None)


def submit_driver_job(
    settings: Settings,
    app_settings: ApplicationSettings,
    driver_yaml: PurePosixPath,
    out_path: Path,
    timeout_s: int,
    *,
    app: Application | None = None,
    host_yaml: Path | None = None,
) -> tuple[Path, JobRef]:
    """The first half of a slurm driver call: write the combo's job script
    (`<combo_id>.sbatch`, kept beside the yaml and out so the job is
    reproducible by hand) and submit it; returns the script and the job's
    id and cluster. Nothing waits: the job is the ledger's from here
    (jobs.py)."""
    script = write_job_script(
        settings,
        app_settings,
        driver_yaml,
        out_path,
        timeout_s,
        app=app,
        host_yaml=host_yaml,
    )
    return script, submit_job(script)


def finish_driver_job(job: SubmittedJob, settings: Settings) -> DriverExecution:
    """The second half: wait for the job to leave the queue (polling every
    settings.slurm_poll_s; past the deadline it is cancelled and
    SlurmJobTimeout raised), then judge it by its accounting. Slurm writes
    the job's output to out_path itself; the harness reads it back. A job
    Slurm ended by its limit (TIMEOUT) or that was cancelled is a timeout;
    any other nonzero exit, and any other job that did not complete
    whatever its exit code (out of memory, a lost node), is SlurmJobError
    with the output; a job whose
    .out never appeared gets one explaining itself from the accounting."""
    accounting = wait_for_job(job, poll_s=settings.slurm_poll_s)
    command = submission_command(job.script)
    if not job.out_path.is_file():
        # The job never wrote (failed before start, cancelled in the queue):
        # keep what Slurm says so the .out exists and explains itself.
        job.out_path.write_bytes(
            f"job {job.job_id}: {accounting.state} (exit code {accounting.exit_code})\n".encode()
        )
    output = job.out_path.read_bytes()
    _print_output(job.out_path, output)
    state = accounting.state or ""
    if state.startswith(("TIMEOUT", "CANCELLED")):
        raise SlurmJobTimeout(command, job.timeout_s + job.queue_wait_s, job.job_id)
    if accounting.exit_code not in (0, None) or not accounting.completed:
        raise SlurmJobError(accounting.exit_code or 1, command, output, job.job_id)
    return DriverExecution(job_id=job.job_id, accounting=accounting)
