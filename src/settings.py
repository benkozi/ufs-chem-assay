"""Harness-wide settings: everything that is about the machine, the runtime,
and the session — never about one application. Application settings (the
checkout, image, driver, modulefile) live on each adapter's
ApplicationSettings subclass under its own prefix (e.g. CECE_*, MONETIO_*).

Environment prefix ASSAY_ (init kwargs > ASSAY_ env > ASSAY_ .env > field
default). Frozen: constructed once at sessionstart and read-only thereafter.
"""

import os
import re
import shlex
from pathlib import Path
from typing import Annotated

from pydantic import Field, ValidationInfo, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    NoDecode,
    SettingsConfigDict,
)

from models.conventions import CONVENTIONS, Conventions
from platforms import Platform, Runtime, default_runtime, detect_platform
from s3_sync import S3_URI_PATTERN

__all__ = ["CONVENTIONS", "SHELL_NAME", "Conventions", "Settings", "parse_env_pairs"]

# A shell variable name: what may follow `export ` in a generated script.
SHELL_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def parse_env_pairs(text: str, *, variable: str) -> dict[str, str]:
    """`NAME=VALUE` pairs, whitespace-separated and word-split like a shell
    (a quoted value may hold spaces), as a mapping in the order written.
    `variable` names the setting in the error an entry raises when it has
    no `=` or its name is not a shell variable name (the names are written
    into `export` lines)."""
    pairs: dict[str, str] = {}
    for token in shlex.split(text):
        name, sep, value = token.partition("=")
        if not sep or not SHELL_NAME.fullmatch(name):
            raise ValueError(f"{variable} entries must be NAME=VALUE, got {token!r}")
        pairs[name] = value
    return pairs


class Settings(BaseSettings):
    """Harness-wide, environment-derived configuration (see the module
    docstring for the prefixes and precedence)."""

    # extra="ignore": the .env file also carries the applications' keys
    # (cece_root_dir, ...), which are not this model's business.
    model_config = SettingsConfigDict(
        env_prefix=CONVENTIONS.env_prefix,
        frozen=True,
        env_file=CONVENTIONS.env_file,
        extra="ignore",
    )

    application: str | None = Field(
        None,
        description=(
            "Registry name of the application this session runs (ASSAY_APPLICATION "
            "or --application, the flag winning); unset infers it from the selected "
            "suites, which must then agree"
        ),
    )
    platform: Platform = Field(
        description=(
            "Machine the harness runs on: an explicit value (ASSAY_PLATFORM or "
            "init kwarg) beats hostname detection, which falls back to local "
            "(filled in by the model validator below, never required)"
        ),
    )
    runtime: Runtime = Field(
        default=Runtime.DOCKER,
        description=(
            "How the driver is spawned: docker (the application's image), native "
            "(a host process), or slurm (one job per driver call). Defaults from "
            "the platform — docker on local, slurm elsewhere — unless "
            "ASSAY_RUNTIME says otherwise"
        ),
    )
    launcher: str = Field(
        default="",
        description=(
            "Command prefix for native driver runs, word-split like a shell "
            "(e.g. 'srun --ntasks=1'); empty runs the driver directly"
        ),
    )
    sbatch_args: str = Field(
        default="",
        description=(
            "slurm runtime: sbatch options for every driver job, word-split "
            "like a shell (e.g. '-A epic -q debug -p u1-compute -N 1 -n 1 -c 8'); "
            "the time limit comes from the suite timeout"
        ),
    )
    srun_args: str = Field(
        default="--ntasks=1",
        description=(
            "slurm runtime: options for the srun that launches the driver inside "
            "each job, word-split like a shell (e.g. '--ntasks=4 --cpu-bind=cores'); "
            "the task count is never derived from sbatch_args — the run config "
            "renders both from its slurm.ntasks"
        ),
    )
    slurm_queue_wait_s: int = Field(
        default=3600,
        gt=0,
        description=(
            "slurm runtime: seconds allowed for a driver job to wait in the "
            "queue, added to the suite timeout for the outer bound; the job's "
            "own limit is the suite timeout rounded up to minutes"
        ),
    )
    slurm_poll_s: int = Field(
        default=30,
        gt=0,
        description=(
            "slurm runtime: seconds between squeue polls while a driver job is "
            "queued or running (every job is submitted up front and waited for "
            "by polling, never with sbatch --wait)"
        ),
    )
    job_env: str = Field(
        default="",
        description=(
            "slurm runtime: NAME=VALUE pairs, whitespace-separated, exported "
            "inside every driver job before the driver (e.g. 'I_MPI_FABRICS=shm "
            "FI_PROVIDER=tcp'); the login-node shell never needs them"
        ),
    )
    run_timeout_s: int = Field(
        300, gt=0, description="Caps every suite's timeout_s when smaller"
    )
    log_level: str = Field(
        "INFO", description="Harness logger level (DEBUG, INFO, ...)"
    )
    baseline_root_dir: Path | None = Field(
        None,
        description="Directory holding baselines as <root>/<ulid>/; None means the current working directory",
    )
    enable_baseline_comparisons: bool = Field(
        True,
        description="Global switch for baseline comparisons; false skips every test_baseline_comparison regardless of suite config",
    )
    baseline_store: str = Field(
        CONVENTIONS.default_baseline_store,
        description=(
            "Where baselines are published, append-only, as <store>/<ulid>/: an "
            "S3 prefix (s3://bucket/prefix, never a bucket root) or a local "
            "directory (a Dropbox folder, a scratch area)"
        ),
    )
    output_store: str = Field(
        CONVENTIONS.default_output_store,
        description=(
            "Where upload-output puts a session's whole output root as one zip, "
            "runs/<graph run id>/sessions/…/<session id>.zip or "
            "sessions/<session id>.zip: an S3 prefix (s3://bucket/prefix, never "
            "a bucket root) or a local directory"
        ),
    )
    transfer_s3_uri: str | None = Field(
        None,
        description=(
            "Where fetch-transfer finds payloads when neither --uri nor a run "
            "config names one: an s3://bucket/prefix (never a bucket root), e.g. "
            "s3://ufs-chem/assay-logs; empty: none"
        ),
    )
    baseline_atol: float | None = Field(
        None,
        ge=0,
        description=(
            "Absolute data tolerance applied to every baseline comparison of the "
            "session in place of the entries' own atol; None = the entries' values"
        ),
    )
    baseline_rtol: float | None = Field(
        None,
        ge=0,
        description=(
            "Relative data tolerance (scaled by |baseline|) applied to every baseline "
            "comparison in place of the entries' own rtol; None = the entries' values"
        ),
    )
    dask_nworkers: int | None = Field(
        None,
        gt=0,
        description="Workers for the stats dask cluster; None sizes it to all available cores",
    )
    config_search_path: Path | None = Field(
        None,
        description=(
            "When set, prepended to a suite's relative config_path (kept whole, "
            "so nested and ../ paths work); absolute config paths are used as-is"
        ),
    )
    # NoDecode: pydantic-settings would otherwise JSON-decode the env value
    # for a complex type; the validator splits on os.pathsep instead.
    suite_config_search_path: Annotated[list[Path], NoDecode] = Field(
        default_factory=list,
        description=(
            "Directories searched recursively for --suite-config selection, "
            "os.pathsep-separated in the environment; the built-in suite "
            "directory is always searched last"
        ),
    )
    cartopy_data_dir: Path | None = Field(
        None,
        description=(
            "Directory cartopy downloads the plots' Natural Earth map data "
            "into; None keeps cartopy's own ($XDG_DATA_HOME/cartopy, else "
            "~/.local/share/cartopy)"
        ),
    )
    input_search_path: Annotated[list[Path], NoDecode] = Field(
        default_factory=list,
        description=(
            "Directories `fetch` searches recursively, by basename, for a "
            "source-less input (url null) absent from the data directory, "
            "linking the one match into place; os.pathsep-separated in the "
            "environment; per-machine, never in a suite"
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _resolve_platform_and_runtime(cls, data: object) -> object:
        # The model is frozen, so the detected platform and the
        # platform-derived runtime are filled in before construction; explicit
        # values (env, .env, or init kwarg) are left alone. Sources are merged
        # before validation, so `data` carries the env/.env values too.
        if isinstance(data, dict):
            data = dict(data)
            data.setdefault("platform", detect_platform())
            data.setdefault("runtime", default_runtime(Platform(data["platform"])))
        return data

    @property
    def launcher_argv(self) -> list[str]:
        return shlex.split(self.launcher)

    @property
    def job_env_pairs(self) -> dict[str, str]:
        return parse_env_pairs(self.job_env, variable=CONVENTIONS.env_var("job_env"))

    @field_validator("baseline_store", "output_store", mode="after")
    @classmethod
    def _store_is_a_prefix_or_directory(cls, value: str, info: ValidationInfo) -> str:
        # An S3 prefix: normalised (no trailing slash) and never a bucket
        # root, so a store stays apart from anything else the bucket holds.
        # Anything else is a local directory (a Dropbox folder, a scratch
        # area): kept absolute; it need not exist until used.
        if value.startswith("s3://"):
            value = value.rstrip("/")
            if (
                not re.fullmatch(S3_URI_PATTERN, value)
                or not value[len("s3://") :].partition("/")[2]
            ):
                raise ValueError(
                    f"{info.field_name} must be an s3://bucket/prefix (a key prefix, "
                    f"not a bucket root) or a local directory, got {value!r}"
                )
            return value
        if "://" in value or not value.strip():
            raise ValueError(
                f"{info.field_name} must be an s3://bucket/prefix or a local directory, "
                f"got {value!r}"
            )
        return str(Path(value).expanduser().resolve())

    @field_validator("transfer_s3_uri", mode="after")
    @classmethod
    def _transfer_prefix(cls, value: str | None) -> str | None:
        if not value:
            return None
        value = value.rstrip("/")
        if not re.fullmatch(S3_URI_PATTERN, value) or not value[5:].partition("/")[2]:
            raise ValueError(
                "transfer_s3_uri must be an s3://bucket/prefix (a key prefix, not "
                f"a bucket root), got {value!r}"
            )
        return value

    @field_validator("suite_config_search_path", "input_search_path", mode="before")
    @classmethod
    def _split_search_path(cls, value: object) -> object:
        if isinstance(value, str):
            return [Path(part) for part in value.split(os.pathsep) if part]
        return value
