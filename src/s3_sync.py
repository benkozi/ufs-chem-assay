"""One `aws s3 sync` per call, configured by a pydantic model, and one
`aws s3 ls --recursive` per call for a listing with sizes and times.

Stand-alone on purpose: the harness logger is the only harness import (one
line to replace with `logging.getLogger(__name__)` when this module is
reused elsewhere). Sync is the primitive because it is reentrant — an
interrupted transfer resumes by re-running the same configuration, and
unchanged files are skipped. `sync()` is exactly one subprocess call: no
pre-flight aws calls, no retries, no follow-up commands; deleting a prefix
is a sync too (an empty source directory plus `delete=True`).

Credentials are the AWS CLI's business, not this module's: the child
inherits the environment unchanged and the CLI resolves its own chain
(`~/.aws/credentials` and `~/.aws/config` profiles, environment variables,
SSO, instance roles). The one hook is `profile`, a pass-through of
`--profile`. Missing credentials surface as the CLI's own nonzero exit.
Publicly readable buckets are read anonymously with `no_sign_request`
(`--no-sign-request`), which needs no credentials at all.

The AWS CLI (v2) is an external tool, like docker or git: located on PATH,
never installed by this module. See the README for the install per machine.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import socket
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Annotated
from urllib.parse import urlparse

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from logs import get_logger
from models.base import StrictModel


class S3SyncConventions(StrictModel):
    """How S3 locations are spelled and the aws CLI's output read."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    s3_uri_pattern: str = Field(
        r"^s3://[a-z0-9][a-z0-9.-]{1,61}[a-z0-9](/.*)?$",
        description=(
            "Bucket naming rules (lowercase, digits, dots, hyphens, 3-63 chars, no "
            "edge dot/hyphen) plus an optional key prefix."
        ),
    )
    listed_key: re.Pattern[str] = Field(
        re.compile(r"^\(dryrun\) download: (s3://\S+) to ", re.MULTILINE),
        description=(
            "One `(dryrun) download:` line per object a dry-run download lists."
        ),
    )
    s3_scheme: str = Field(
        "s3://",
        description="The scheme of an S3 URI",
    )
    s3_arn_prefix: str = Field(
        "arn:aws:s3:::",
        description="The prefix of an S3 bucket ARN",
    )
    install_hint: str = Field(
        "install AWS CLI v2 and put it on PATH (README: Prerequisites / S3 data sync)",
        description="What to do when the aws CLI is missing",
    )
    ls_line: re.Pattern[str] = Field(
        re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\s+(\d+)\s+(.+)$"),
        description=(
            "`2026-12-14 12:00:00      1234 runs/x/y.zip`: date, time, size, key."
        ),
    )


S3_SYNC_CONVENTIONS = S3SyncConventions()


logger = get_logger("s3_sync")

S3Uri = Annotated[str, StringConstraints(pattern=S3_SYNC_CONVENTIONS.s3_uri_pattern)]


def s3_uri_from_arn(arn: str) -> str:
    """`arn:aws:s3:::bucket[/key]` -> `s3://bucket[/key]`: only S3 bucket and
    object ARNs have this shape."""
    if not arn.startswith(S3_SYNC_CONVENTIONS.s3_arn_prefix) or len(arn) == len(
        S3_SYNC_CONVENTIONS.s3_arn_prefix
    ):
        raise ValueError(f"not an S3 bucket ARN: {arn!r}")
    return S3_SYNC_CONVENTIONS.s3_scheme + arn[len(S3_SYNC_CONVENTIONS.s3_arn_prefix) :]


def check_reachable(uri: str, timeout_s: float = 3.0) -> None:
    """Fail fast when there is no network to S3: one TCP connect to the
    bucket's endpoint (`<bucket>.s3.amazonaws.com:443`, or the host of
    AWS_ENDPOINT_URL when set), no credentials involved. ConnectionError
    with a plain message on failure — before the AWS CLI's own retries with
    backoff turn a dead network (an HPC compute node) into minutes of
    waiting. Says nothing about credentials: that stays the CLI's."""
    if not uri.startswith(S3_SYNC_CONVENTIONS.s3_scheme):
        raise ValueError(f"not an s3:// URI: {uri!r}")
    bucket = uri[len(S3_SYNC_CONVENTIONS.s3_scheme) :].partition("/")[0]
    endpoint = os.environ.get("AWS_ENDPOINT_URL")
    if endpoint:
        parsed = urlparse(endpoint)
        host = parsed.hostname or endpoint
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    else:
        host, port = f"{bucket}.s3.amazonaws.com", 443
    try:
        socket.create_connection((host, port), timeout=timeout_s).close()
    except OSError as exc:
        raise ConnectionError(
            f"cannot reach {host}:{port} ({exc}): no network to S3 from this node"
        ) from exc


def _is_s3(side: str | Path) -> bool:
    return isinstance(side, str)


def _key_prefix(uri: str) -> str:
    """The part after the bucket, without a trailing slash: '' for a root
    (`s3://bucket` and `s3://bucket/` alike)."""
    _, _, rest = uri[len(S3_SYNC_CONVENTIONS.s3_scheme) :].partition("/")
    return rest.rstrip("/")


class S3SyncConfig(BaseModel):
    """One sync: where from, where to, and how. Frozen, unknown keys rejected.
    A string side is an S3 URI when it matches the pattern, otherwise a local
    path; local paths are resolved to absolute at validation so argv and
    logs never depend on the caller's cwd."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source: S3Uri | Path = Field(
        union_mode="left_to_right",
        description="s3://bucket/prefix or an existing local directory",
    )
    destination: S3Uri | Path = Field(
        union_mode="left_to_right",
        description="s3://bucket/prefix or a local directory (created by aws)",
    )
    dry_run: bool = Field(
        False, description="--dryrun: list the operations, move nothing"
    )
    delete: bool = Field(
        False,
        description=(
            "--delete: remove destination files absent from the source; "
            "refused when an S3 side is a bucket root"
        ),
    )
    only_show_errors: bool = Field(
        False,
        description=(
            "--only-show-errors: no per-file lines (large transfers); refused "
            "with dry_run, whose lines are the point"
        ),
    )
    exclude: list[str] = Field(
        default_factory=list, description="--exclude patterns, applied first"
    )
    include: list[str] = Field(
        default_factory=list,
        description="--include patterns, applied after exclude (last match wins)",
    )
    no_sign_request: bool = Field(
        False,
        description=(
            "--no-sign-request: anonymous access for publicly readable buckets; "
            "no credentials are looked up. Refused together with profile"
        ),
    )
    profile: str | None = Field(
        None,
        min_length=1,
        description=(
            "--profile NAME: the AWS CLI named profile to use; None leaves the "
            "choice to the CLI (AWS_PROFILE, else default)"
        ),
    )
    timeout_s: int | None = Field(
        None,
        gt=0,
        description=(
            "subprocess timeout; the child is killed — re-run the same config "
            "to resume. None waits indefinitely"
        ),
    )
    aws_executable: str = Field(
        "aws", description="The AWS CLI to run; resolved on PATH by sync()"
    )

    @field_validator("source", "destination", mode="after")
    @classmethod
    def _absolute_local(cls, side: str | Path) -> str | Path:
        return side.resolve() if isinstance(side, Path) else side

    @model_validator(mode="after")
    def _check_sides(self) -> S3SyncConfig:
        s3_sides = [s for s in (self.source, self.destination) if _is_s3(s)]
        if not s3_sides:
            raise ValueError("at least one of source/destination must be an s3:// URI")
        if len(s3_sides) == 2:
            raise ValueError("S3-to-S3 sync is not supported")
        if isinstance(self.source, Path) and not self.source.is_dir():
            raise ValueError(
                f"a local source must be an existing directory: {self.source}"
            )
        if self.delete:
            for uri in s3_sides:
                assert isinstance(uri, str)
                if not _key_prefix(uri):
                    raise ValueError(
                        f"delete=True is refused on a bucket root ({uri}); "
                        "give a key prefix"
                    )
        if self.only_show_errors and self.dry_run:
            raise ValueError(
                "only_show_errors suppresses exactly the lines a dry_run exists "
                "to show; choose one"
            )
        if self.no_sign_request and self.profile is not None:
            raise ValueError(
                "no_sign_request (anonymous access) and profile (a named "
                "credential profile) contradict each other; choose one"
            )
        return self

    @property
    def argv(self) -> list[str]:
        """[aws, s3, sync, <source>, <destination>, --no-progress, --dryrun?,
        --delete?, --only-show-errors?, --no-sign-request?, --profile NAME?,
        --exclude P..., --include P...]: flags after the positionals, exclude before include
        (aws evaluates filters in order). argv[0] is aws_executable as given;
        sync() swaps in the path shutil.which resolved."""
        argv = [
            self.aws_executable,
            "s3",
            "sync",
            str(self.source),
            str(self.destination),
            "--no-progress",
        ]
        if self.dry_run:
            argv.append("--dryrun")
        if self.delete:
            argv.append("--delete")
        if self.only_show_errors:
            argv.append("--only-show-errors")
        if self.no_sign_request:
            argv.append("--no-sign-request")
        if self.profile is not None:
            argv += ["--profile", self.profile]
        for pattern in self.exclude:
            argv += ["--exclude", pattern]
        for pattern in self.include:
            argv += ["--include", pattern]
        return argv


class S3SyncResult(BaseModel):
    """What one sync() did: the command as executed and what aws said. A dry
    run's output is the plan — one `(dryrun) upload:`/`download:`/`delete:`
    line per operation the real run would perform."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    argv: list[str] = Field(description="The command that ran, as executed")
    returncode: int = Field(description="aws exit status (0 on success)")
    output: str = Field(description="Combined stdout+stderr of the call")
    dry_run: bool = Field(description="Whether the call was a --dryrun")


def sync(config: S3SyncConfig) -> S3SyncResult:
    """Run one `aws s3 sync`, the child inheriting this process's environment
    (credentials and region are resolved by the CLI itself). A nonzero exit —
    including the CLI's own "Unable to locate credentials" — fails the call
    with the output attached. The argv carries no secrets; nothing else is
    logged.
    """
    executable = shutil.which(config.aws_executable)
    if executable is None:
        raise FileNotFoundError(
            f"{config.aws_executable!r} not found on PATH: {S3_SYNC_CONVENTIONS.install_hint}"
        )
    argv = [executable, *config.argv[1:]]
    logger.info(
        "%saws s3 sync: %s", "DRY RUN " if config.dry_run else "", " ".join(argv)
    )
    completed = subprocess.run(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=config.timeout_s,
        check=False,
    )
    output = (completed.stdout or b"").decode("utf-8", errors="replace")
    if completed.returncode != 0:
        logger.error("aws s3 sync failed (exit %s):\n%s", completed.returncode, output)
        raise subprocess.CalledProcessError(completed.returncode, argv, output=output)
    # A dry run's lines are its whole point: INFO; a real run's are DEBUG.
    logger.log(
        logging.INFO if config.dry_run else logging.DEBUG,
        "aws s3 sync %s:\n%s",
        "plan" if config.dry_run else "output",
        output,
    )
    return S3SyncResult(
        argv=argv,
        returncode=completed.returncode,
        output=output,
        dry_run=config.dry_run,
    )


class S3ListConfig(BaseModel):
    """One `aws s3 ls <uri>/ --recursive`: every object under a key prefix."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    uri: S3Uri = Field(
        description="The s3://bucket/prefix listed (a trailing / is added)"
    )
    profile: str | None = Field(
        None, min_length=1, description="--profile NAME; None leaves it to the CLI"
    )
    timeout_s: int | None = Field(
        None, gt=0, description="subprocess timeout; None waits indefinitely"
    )
    aws_executable: str = Field(
        "aws", description="The AWS CLI to run; resolved on PATH by ls()"
    )

    @property
    def argv(self) -> list[str]:
        """[aws, s3, ls, <uri>/, --recursive, --profile NAME?]."""
        argv = [
            self.aws_executable,
            "s3",
            "ls",
            f"{self.uri.rstrip('/')}/",
            "--recursive",
        ]
        if self.profile is not None:
            argv += ["--profile", self.profile]
        return argv


class S3Object(BaseModel):
    """One object an `aws s3 ls --recursive` listed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    uri: str = Field(description="The object's s3://bucket/key")
    size: int = Field(description="Its size in bytes")
    modified: datetime = Field(
        description="When it was last written (aware; the CLI prints local time)"
    )


def ls(config: S3ListConfig) -> list[S3Object]:
    """Every object under the prefix, in the CLI's order. A prefix with no
    object is an empty list (the CLI's exit 1 with no output); any other
    nonzero exit fails as sync() does."""
    executable = shutil.which(config.aws_executable)
    if executable is None:
        raise FileNotFoundError(
            f"{config.aws_executable!r} not found on PATH: {S3_SYNC_CONVENTIONS.install_hint}"
        )
    argv = [executable, *config.argv[1:]]
    logger.info("aws s3 ls: %s", " ".join(argv))
    completed = subprocess.run(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=config.timeout_s,
        check=False,
    )
    output = (completed.stdout or b"").decode("utf-8", errors="replace")
    if completed.returncode == 1 and not output.strip():
        return []
    if completed.returncode != 0:
        logger.error("aws s3 ls failed (exit %s):\n%s", completed.returncode, output)
        raise subprocess.CalledProcessError(completed.returncode, argv, output=output)
    bucket = urlparse(config.uri).netloc
    found: list[S3Object] = []
    for line in output.splitlines():
        match = S3_SYNC_CONVENTIONS.ls_line.match(line.strip())
        if match is not None:
            found.append(
                S3Object(
                    uri=f"s3://{bucket}/{match[3]}",
                    size=int(match[2]),
                    # The CLI prints this machine's local time.
                    modified=datetime.strptime(
                        match[1], "%Y-%m-%d %H:%M:%S"
                    ).astimezone(),
                )
            )
    return found
