"""Run zips in the output store: the S3 side of `transfer` and the store
side of `fetch-transfer`.

A graph run's complete record is one zip,
<store>/runs/<graph run id>/<name>.<digest>.zip, the digest being 12 hex
characters of a SHA-256 over the zipped files' paths, sizes and
modification times. The store says by its keys whether it holds a run's
current files, so nothing is recorded locally: a run whose files changed
gets a second zip beside the first. What runs on a root share (root.yaml,
each tests root's benchmarks.csv) is copied as it is to
<store>/roots/<root id>/, never deleted there.

The store is an s3://bucket/prefix (one `aws s3 sync` per upload or
download, one `aws s3 ls --recursive` per listing) or a local directory (a
copy renamed into place)."""

from __future__ import annotations

import fnmatch
import hashlib
import os
import re
import shutil
import tempfile
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from pydantic import ConfigDict, Field

from baselines.store import is_s3
from models.base import StrictModel
from models.conventions import CONVENTIONS
from s3_sync import S3ListConfig, S3SyncConfig, check_reachable, ls, sync
from transfer.payload import PayloadName, human_size


class TransferStoreConventions(StrictModel):
    """How run zips are laid out in the output store."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    digest_chars: int = Field(
        12,
        description="How many hex characters of a run zip's digest its name carries",
    )
    roots_dirname: str = Field(
        "roots",
        description="The output store's directory of run zips",
    )

    @property
    def run_zip(self) -> re.Pattern[str]:
        """A run zip's name: <name>.<digest>.zip, the name a plain file name of its own"""
        return re.compile(
            rf"(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)\.(?P<digest>[0-9a-f]{{{self.digest_chars}}})\.zip"
        )


TRANSFER_STORE_CONVENTIONS = TransferStoreConventions()


class StoredZip(StrictModel):
    """One run zip the store holds."""

    key: str = Field(
        description="Its path below the store: runs/<id>/<name>.<digest>.zip"
    )
    location: str = Field(description="Where it is: <store>/<key>")
    name: PayloadName = Field(
        description="The payload name it unzips to (its top directory)"
    )
    run_id: str = Field(description="The graph run it is filed under")
    digest: str = Field(description="The digest of the run's files it holds")
    size: int = Field(description="Its size in bytes")
    modified: datetime = Field(description="When the store last wrote it")

    def describe(self) -> str:
        """`<payload name> (<platform>, <time>): <location> (<size>)`."""
        return f"{self.name.describe()}: {self.location} ({human_size(self.size)})"


def files_digest(files: list[tuple[Path, Path]]) -> str:
    """The digest of a run's own files among a payload's: each one's path in
    the zip, size and modification time (ns), sorted; TRANSFER_STORE_CONVENTIONS.digest_chars hex
    characters. Only files under runs/ count: the tests roots' histories
    and the CMake caches are the root's, rewritten by later runs and
    rebuilds, and would otherwise change an old run's digest after it was
    sent (they are in each zip as they were, and in roots/<root id>/)."""
    lines = sorted(
        f"{under.as_posix()}\0{path.stat().st_size}\0{path.stat().st_mtime_ns}\n"
        for path, under in files
        if under.parts[:1] == (CONVENTIONS.runs_dirname,)
    )
    return hashlib.sha256("".join(lines).encode()).hexdigest()[
        : TRANSFER_STORE_CONVENTIONS.digest_chars
    ]


def run_zip_key(run_id: str, name: str, digest: str) -> str:
    return f"{CONVENTIONS.runs_dirname}/{run_id}/{name}.{digest}.zip"


def join(store: str, key: str) -> str:
    return f"{store.rstrip('/')}/{key}" if is_s3(store) else str(Path(store) / key)


def reachable(store: str) -> None:
    """ConnectionError at once when the store is S3 and this machine has no
    route to it; a directory store needs nothing."""
    if is_s3(store):
        check_reachable(store)


def _parsed(key: str, size: int, modified: datetime, store: str) -> StoredZip | None:
    parts = PurePosixPath(key).parts
    if len(parts) != 3 or parts[0] != CONVENTIONS.runs_dirname:
        return None  # a session's or a test run's zip, deeper under the run
    match = TRANSFER_STORE_CONVENTIONS.run_zip.fullmatch(parts[2])
    if match is None:
        return None
    return StoredZip(
        key=key,
        location=join(store, key),
        name=PayloadName.parse(match["name"]),
        run_id=parts[1],
        digest=match["digest"],
        size=size,
        modified=modified,
    )


class StoredKey(StrictModel):
    """One object of the store, by its path below the store."""

    key: str = Field(description="Its path below the store")
    size: int = Field(description="Its size in bytes")
    modified: datetime = Field(description="When the store last wrote it")


def keys_under(store: str, under: str, *, profile: str | None) -> list[StoredKey]:
    """Every object below <store>/<under>/, in no particular order: one
    `aws s3 ls --recursive`, or a walk of a directory store. OSError or a
    subprocess error when the listing fails."""
    if is_s3(store):
        prefix = f"{store.rstrip('/')}/"
        return [
            StoredKey(key=o.uri.removeprefix(prefix), size=o.size, modified=o.modified)
            for o in ls(S3ListConfig(uri=f"{prefix}{under}", profile=profile))
        ]
    base = Path(store)
    found = []
    for path in (base / under).rglob("*") if (base / under).is_dir() else []:
        if path.is_file():
            stat = path.stat()
            found.append(
                StoredKey(
                    key=path.relative_to(base).as_posix(),
                    size=stat.st_size,
                    modified=datetime.fromtimestamp(stat.st_mtime, tz=UTC),
                )
            )
    return found


def stored_zips(store: str, keys: list[StoredKey]) -> list[StoredZip]:
    """The run zips among `keys`, newest first."""
    found = [_parsed(k.key, k.size, k.modified, store) for k in keys]
    zips = [z for z in found if z is not None]
    return sorted(zips, key=lambda z: (z.modified, z.key), reverse=True)


def run_zips(
    store: str, *, profile: str | None, run_id: str | None = None
) -> list[StoredZip]:
    """Every run zip under <store>/runs/ (or that one run's), newest first.
    OSError or a subprocess error when the listing fails."""
    runs = CONVENTIONS.runs_dirname
    under = runs if run_id is None else f"{runs}/{run_id}"
    return stored_zips(store, keys_under(store, under, profile=profile))


def put(store: str, key: str, file: Path, *, profile: str | None) -> str:
    """`file` as <store>/<key>; its name must be the key's last part. A
    directory store gets a copy renamed into place. Returns the location."""
    name = PurePosixPath(key).name
    assert file.name == name, "the file is uploaded under its own name"
    location = join(store, key)
    if is_s3(store):
        sync(
            S3SyncConfig(
                source=file.parent,
                destination=location.rsplit("/", 1)[0],
                exclude=["*"],
                include=[name],
                only_show_errors=True,
                profile=profile,
            )
        )
        return location
    atomic_copy(file, Path(location))
    return location


def atomic_copy(source: Path, target: Path) -> None:
    """`source` as `target` (with its metadata, shutil.copy2), copied
    beside it under a scratch name of its own and renamed into place: a
    reader sees the old file or the new, never part of one, and two copies
    at once never share a scratch file. OSError propagates."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, scratch = tempfile.mkstemp(
        dir=target.parent, prefix=f".{target.name}.", suffix=".partial"
    )
    os.close(fd)
    try:
        shutil.copy2(source, scratch)
        os.replace(scratch, target)
    finally:
        Path(scratch).unlink(missing_ok=True)


def get(store: str, key: str, target: Path, *, profile: str | None) -> None:
    """<store>/<key> as `target`, written beside it and renamed into place."""
    name = PurePosixPath(key).name
    location = join(store, key)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".fetch-") as scratch:
        fetched = Path(scratch) / name
        if is_s3(store):
            sync(
                S3SyncConfig(
                    source=location.rsplit("/", 1)[0],
                    destination=Path(scratch),
                    exclude=["*"],
                    include=[name],
                    only_show_errors=True,
                    profile=profile,
                )
            )
            if not fetched.is_file():
                raise FileNotFoundError(f"{location} is not there")
        else:
            shutil.copyfile(location, fetched)
        os.replace(fetched, target)


def get_matching(
    store: str, under: str, pattern: str, target: Path, *, profile: str | None
) -> None:
    """Every file below <store>/<under> whose path under it matches
    `pattern` (fnmatch, `*` crossing `/`, as aws's filters do), into
    `target` at the same path: one `aws s3 sync` for an S3 store."""
    if is_s3(store):
        sync(
            S3SyncConfig(
                source=join(store, under),
                destination=target,
                exclude=["*"],
                include=[pattern],
                only_show_errors=True,
                profile=profile,
            )
        )
        return
    source = Path(store) / under
    for path in sorted(source.rglob("*")):
        relative = path.relative_to(source)
        if path.is_file() and fnmatch.fnmatchcase(relative.as_posix(), pattern):
            (target / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target / relative)


def shared_key(root_id: str) -> str:
    return f"{TRANSFER_STORE_CONVENTIONS.roots_dirname}/{root_id}"


def put_shared(
    store: str, root_id: str, files: list[tuple[Path, Path]], *, profile: str | None
) -> str:
    """Each (file, path) copied as it is to <store>/roots/<root id>/<path>,
    replacing what is there; nothing there is ever deleted. Returns the
    prefix."""
    prefix = join(store, shared_key(root_id))
    if not is_s3(store):
        for path, under in files:
            atomic_copy(path, Path(prefix) / under)
        return prefix
    if not files:
        return prefix
    with tempfile.TemporaryDirectory() as staging:
        for path, under in files:
            target = Path(staging) / under
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
        sync(
            S3SyncConfig(
                source=Path(staging),
                destination=prefix,
                only_show_errors=True,
                profile=profile,
            )
        )
    return prefix
