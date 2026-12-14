"""The output-store destination (`transfer.s3`): the run's complete record,
plots included, as runs/<graph run id>/<name>.<digest>.zip in the output
store, uploaded only when no zip of the run there carries the digest
(transfer.store), and the root's shared files to roots/<root id>/.

Preparing an S3 store is one TCP connect to the bucket, so a node with no
route to S3 fails at once instead of after the CLI's retries. `list_keys`
and `why` are shared with the readers of S3 listings."""

from __future__ import annotations

import fnmatch
import shutil
import subprocess
import tempfile
from pathlib import Path, PurePosixPath
from typing import ClassVar

from s3_sync import LISTED_KEY, S3SyncConfig, sync
from transfer import store
from transfer.config import S3DestinationConfig
from transfer.destinations import Delivered, DeliveryError, Destination, Payload
from transfer.manifest import manifest_key, stored_manifest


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
    """One line for a failed `aws s3 sync` or `aws s3 ls`."""
    if isinstance(exc, subprocess.CalledProcessError | subprocess.TimeoutExpired):
        argv = exc.cmd if isinstance(exc.cmd, list) else []
        verb = argv[2] if len(argv) > 2 and argv[1:2] == ["s3"] else "sync"
        if isinstance(exc, subprocess.TimeoutExpired):
            return f"aws s3 {verb} timed out after {exc.timeout:g} seconds"
        lines = [line for line in (exc.output or "").splitlines() if line.strip()]
        last = f": {lines[-1].strip()}" if lines else ""
        return f"aws s3 {verb} exited {exc.returncode}{last}"
    return str(exc)


class S3Destination(Destination):
    """`transfer.s3`: the output store (an s3://bucket/prefix or a local
    directory), holding the run's complete record, plots included."""

    kind: ClassVar[str] = "s3"
    with_plots: ClassVar[bool] = True

    def __init__(self, config: S3DestinationConfig, store: str) -> None:
        self._store = store
        self._max_mb = config.max_mb
        self._profile = config.profile
        self._held: dict[tuple[str, str], str | None] = {}

    @property
    def max_mb(self) -> float | None:
        return self._max_mb

    def prepare(self) -> None:
        try:
            store.reachable(self._store)
        except ConnectionError as exc:
            raise DeliveryError(str(exc)) from exc

    def taken(self, name: str) -> str | None:
        _ = name  # a run zip is told apart by its digest, not its name
        return None

    def held(self, payload: Payload) -> str | None:
        key = (payload.run_id, payload.digest)
        if key not in self._held:
            where = store.join(self._store, f"runs/{payload.run_id}")
            try:
                zips = store.run_zips(
                    self._store, profile=self._profile, run_id=payload.run_id
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise DeliveryError(f"cannot list {where}: {why(exc)}") from exc
            self._held[key] = next(
                (z.location for z in zips if z.digest == payload.digest), None
            )
        return self._held[key]

    def _key(self, payload: Payload) -> str:
        return store.run_zip_key(payload.run_id, payload.name, payload.digest)

    def plan(self, payload: Payload) -> list[str]:
        via = "" if self._profile is None else f" (aws profile {self._profile})"
        held = self.held(payload)
        size = payload.archive.stat().st_size
        upload = (
            f"digest {payload.digest}: already held as {held}; nothing would be uploaded"
            if held is not None
            else (
                f"digest {payload.digest}: would upload {payload.name}.zip "
                f"({size} B) as {store.join(self._store, self._key(payload))}{via}"
            )
        )
        shared = store.join(self._store, store.shared_key(payload.root_id))
        manifest = store.join(self._store, manifest_key(self._key(payload)))
        return [
            upload,
            *([] if held is not None else [f"would upload its manifest as {manifest}"]),
            f"would copy {len(payload.shared)} shared file(s) of the root to {shared}",
            self.limit_line(),
        ]

    def deliver(self, payload: Payload) -> Delivered:
        held = self.held(payload)
        location = held
        try:
            if held is None:
                with tempfile.TemporaryDirectory() as staging:
                    # The manifest first: a zip in the store then always
                    # has its manifest beside it.
                    if payload.manifest is not None:
                        key = manifest_key(self._key(payload))
                        listed = Path(staging) / PurePosixPath(key).name
                        listed.write_text(
                            stored_manifest(
                                payload.manifest,
                                digest=payload.digest,
                                key=self._key(payload),
                                archive=payload.archive,
                            ).model_dump_json(indent=2)
                            + "\n"
                        )
                        store.put(self._store, key, listed, profile=self._profile)
                    named = Path(staging) / PurePosixPath(self._key(payload)).name
                    shutil.copyfile(payload.archive, named)
                    location = store.put(
                        self._store, self._key(payload), named, profile=self._profile
                    )
            store.put_shared(
                self._store, payload.root_id, payload.shared, profile=self._profile
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise DeliveryError(
                f"cannot upload to {store.join(self._store, self._key(payload))}: {why(exc)}"
            ) from exc
        assert location is not None
        return Delivered(location=location, uploaded=held is None)
