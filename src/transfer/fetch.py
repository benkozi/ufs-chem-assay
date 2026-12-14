"""The download side of the output store, for `fetch-transfer`: list the
run zips under <store>/runs/, download one into a directory as
<name>.zip, unzip it there.

A download lands in a scratch directory beside its target and is renamed
into place, as `transfer` writes its zip, so a failed or interrupted fetch
never leaves something that looks complete. Unzipping does the same, and
refuses a member outside the payload's own top directory."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

from pydantic import ValidationError

from platforms import Platform
from transfer import store
from transfer.manifest import StoredManifest, manifest_key
from transfer.payload import PayloadName
from transfer.s3 import why
from transfer.store import StoredZip

# How many names a missing payload's error offers.
NEWEST_OFFERED = 5


class FetchError(RuntimeError):
    """A payload that could not be listed, fetched or unzipped; the message
    is the whole explanation."""


def reachable(where: str) -> None:
    """FetchError, at once, when the store is S3 and this machine has no
    route to the bucket."""
    try:
        store.reachable(where)
    except ConnectionError as exc:
        raise FetchError(str(exc)) from exc


def _newest_first(stored: StoredZip) -> tuple[tuple[bool, float, str], float]:
    """By the graph run's time, newest first, then the newest zip of a run;
    as a key for an ascending sort."""
    return (PayloadName.newest_first(stored.name), -stored.modified.timestamp())


def list_runs(
    where: str, *, profile: str | None, platform: Platform | None = None
) -> list[StoredZip]:
    """The newest zip of every run under <store>/runs/, the newest run first
    (names without a graph run last), only `platform`'s when given."""
    try:
        zips = store.run_zips(where, profile=profile)
    except (OSError, subprocess.SubprocessError) as exc:
        raise FetchError(
            f"cannot list {store.join(where, 'runs')}: {why(exc)}"
        ) from exc
    if platform is not None:
        zips = [z for z in zips if z.name.platform is platform]
    newest: dict[str, StoredZip] = {}
    for stored in sorted(zips, key=_newest_first):
        newest.setdefault(stored.run_id, stored)
    return list(newest.values())


def find_run(where: str, runs: list[StoredZip], wanted: PayloadName) -> StoredZip:
    """The newest zip of the run `wanted` names (a graph run id or a payload
    name) among `runs` (list_runs'); FetchError naming the newest runs when
    there is none."""
    for stored in runs:
        if wanted.name in (stored.run_id, stored.name.name):
            return stored
    newest = [z.name.name for z in runs[:NEWEST_OFFERED]]
    under = store.join(where, "runs")
    offered = f"; newest: {', '.join(newest)}" if newest else f"; {under} holds none"
    raise FetchError(f"no run zip of {wanted.name} under {under}{offered}")


def read_manifest(
    where: str, stored: StoredZip, *, profile: str | None
) -> StoredManifest | str:
    """The manifest beside the run zip `stored` (one small download, never
    the zip), or why there is none to read: `no manifest` (a zip from before
    manifests) or `manifest unreadable: <why>`."""
    with tempfile.TemporaryDirectory() as scratch:
        target = Path(scratch) / "manifest.json"
        try:
            store.get(where, manifest_key(stored.key), target, profile=profile)
        except FileNotFoundError:
            return "no manifest"
        except (OSError, subprocess.SubprocessError) as exc:
            return f"manifest unreadable: {why(exc)}"
        try:
            return StoredManifest.model_validate_json(target.read_text())
        except (ValidationError, ValueError) as exc:
            first = str(exc).splitlines()[0]
            return f"manifest unreadable: {first}"


def _refuse_existing(path: Path, force: bool) -> None:
    if path.exists() and not force:
        raise FetchError(f"{path} exists: pass --force to replace it")


def target_of(stored: StoredZip, dest: Path) -> Path:
    """Where a fetched run zip lands: <dest>/<name>.zip, the digest dropped."""
    return dest / f"{stored.name.name}.zip"


def fetch_run(
    where: str,
    stored: StoredZip,
    dest: Path,
    *,
    profile: str | None,
    force: bool = False,
    dry_run: bool = False,
) -> Path:
    """<dest>/<name>.zip from the run zip `stored`; `dest` is made when
    missing. A dry run writes nothing."""
    target = target_of(stored, dest)
    _refuse_existing(target, force)
    if dry_run:
        return target
    try:
        store.get(where, stored.key, target, profile=profile)
    except (OSError, subprocess.SubprocessError) as exc:
        raise FetchError(f"cannot fetch {stored.location}: {why(exc)}") from exc
    return target


def _members_under(archive: zipfile.ZipFile, top: str) -> None:
    for member in archive.namelist():
        parts = PurePosixPath(member).parts
        if member.startswith("/") or not parts or parts[0] != top or ".." in parts:
            raise FetchError(
                f"{archive.filename}: member {member!r} is not under {top}/; not unzipped"
            )


def unzip_payload(archive: Path, *, force: bool = False) -> Path:
    """<archive's directory>/<name>/ from <name>.zip, written in scratch and
    renamed into place; with `force`, an existing <name>/ is replaced."""
    top = archive.stem
    target = archive.parent / top
    _refuse_existing(target, force)
    with tempfile.TemporaryDirectory(dir=archive.parent, prefix=".unzip-") as scratch:
        try:
            with zipfile.ZipFile(archive) as zf:
                _members_under(zf, top)
                zf.extractall(scratch)
        except (OSError, zipfile.BadZipFile) as exc:
            raise FetchError(f"cannot unzip {archive}: {exc}") from exc
        extracted = Path(scratch) / top
        if not extracted.is_dir():
            raise FetchError(f"{archive}: holds nothing under {top}/; not unzipped")
        if target.exists():
            shutil.rmtree(target)
        os.replace(extracted, target)
    return target
