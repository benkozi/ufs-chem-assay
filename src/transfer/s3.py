"""The S3 destination: <uri>/<name>.zip uploaded with `aws s3 sync`.

Preparing is one TCP connect to the bucket, so a node with no route to S3
fails at once instead of after the CLI's retries. The name is checked with a
dry-run download of that one key into an empty directory: a listed key is
taken. The upload syncs the payload's directory with every file excluded but
the payload, so nothing else in it (the report written beside it) goes up."""

from __future__ import annotations

import fnmatch
import re
import subprocess
import tempfile
from pathlib import Path
from typing import ClassVar

from s3_sync import S3SyncConfig, check_reachable, sync
from transfer.config import S3DestinationConfig
from transfer.destinations import DeliveryError, Destination

# One `(dryrun) download:` line per object a dry-run download lists.
LISTED_KEY = re.compile(r"^\(dryrun\) download: (s3://\S+) to ", re.MULTILINE)


def list_keys(uri: str, pattern: str, *, profile: str | None) -> list[str]:
    """The names of the objects directly under the prefix `uri` that match
    `pattern`, sorted: a dry-run download into an empty directory, one
    `(dryrun) download:` line per object (no `aws s3 ls`, no boto3). The
    sync's own errors propagate (OSError, subprocess errors)."""
    with tempfile.TemporaryDirectory() as empty:
        result = sync(
            S3SyncConfig(
                source=uri,
                destination=Path(empty),
                dry_run=True,
                exclude=["*"],
                include=[pattern],
                profile=profile,
            )
        )
    names = []
    for key in LISTED_KEY.findall(result.output):
        relative = key.removeprefix(f"{uri}/")
        if "/" not in relative and fnmatch.fnmatchcase(relative, pattern):
            names.append(relative)
    return sorted(names)


def why(exc: Exception) -> str:
    """One line for an `aws s3 sync` failure."""
    if isinstance(exc, subprocess.CalledProcessError):
        lines = [line for line in (exc.output or "").splitlines() if line.strip()]
        last = f": {lines[-1].strip()}" if lines else ""
        return f"aws s3 sync exited {exc.returncode}{last}"
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"aws s3 sync timed out after {exc.timeout:g} seconds"
    return str(exc)


class S3Destination(Destination):
    """`transfer.s3`: a key prefix in a bucket."""

    kind: ClassVar[str] = "s3"

    def __init__(self, config: S3DestinationConfig) -> None:
        assert config.uri is not None, "an unset transfer.s3.uri is not a destination"
        self._uri = config.uri
        self._max_mb = config.max_mb
        self._profile = config.profile

    @property
    def max_mb(self) -> float | None:
        return self._max_mb

    def _key(self, name: str) -> str:
        return f"{self._uri}/{name}.zip"

    def prepare(self) -> None:
        try:
            check_reachable(self._uri)
        except ConnectionError as exc:
            raise DeliveryError(str(exc)) from exc

    def taken(self, name: str) -> str | None:
        key = self._key(name)
        try:
            listed = list_keys(self._uri, f"{name}.zip", profile=self._profile)
        except (OSError, subprocess.SubprocessError) as exc:
            raise DeliveryError(f"cannot check {key}: {why(exc)}") from exc
        return f"{key} already exists" if listed else None

    def plan(self, name: str) -> list[str]:
        via = "" if self._profile is None else f" (aws profile {self._profile})"
        return [
            f"would check that {self._key(name)} does not exist",
            f"would upload {name}.zip as {self._key(name)}{via}",
            self.limit_line(),
        ]

    def deliver(self, payload: Path) -> str:
        key = self._key(payload.stem)
        config = S3SyncConfig(
            source=payload.parent,
            destination=self._uri,
            only_show_errors=True,
            exclude=["*"],
            include=[payload.name],
            profile=self._profile,
        )
        try:
            sync(config)
        except (OSError, subprocess.SubprocessError) as exc:
            raise DeliveryError(f"cannot upload to {key}: {why(exc)}") from exc
        return key
