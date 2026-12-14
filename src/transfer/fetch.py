"""The download side of the S3 destination, for `fetch-transfer`: list the
payloads under a prefix, download one into a directory, unzip it there.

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

from platforms import Platform
from s3_sync import S3SyncConfig, check_reachable, sync
from transfer.payload import PayloadName
from transfer.s3 import list_keys, why

# How many names a missing payload's error offers.
NEWEST_OFFERED = 5


class FetchError(RuntimeError):
    """A payload that could not be listed, fetched or unzipped; the message
    is the whole explanation."""


def reachable(uri: str) -> None:
    """FetchError, at once, when this machine has no route to the bucket."""
    try:
        check_reachable(uri)
    except ConnectionError as exc:
        raise FetchError(str(exc)) from exc


def list_payloads(
    uri: str, *, profile: str | None, platform: Platform | None = None
) -> list[PayloadName]:
    """Every `<name>.zip` directly under `uri`, newest first (names without
    a graph run last), only `platform`'s when given."""
    try:
        keys = list_keys(uri, "*.zip", profile=profile)
    except (OSError, subprocess.SubprocessError) as exc:
        raise FetchError(f"cannot list {uri}: {why(exc)}") from exc
    names = [PayloadName.parse(key) for key in keys]
    if platform is not None:
        names = [name for name in names if name.platform is platform]
    return sorted(names, key=PayloadName.newest_first)


def _missing(uri: str, name: str, profile: str | None) -> FetchError:
    newest = [p.name for p in list_payloads(uri, profile=profile)[:NEWEST_OFFERED]]
    offered = f"; newest: {', '.join(newest)}" if newest else f"; {uri} holds none"
    return FetchError(f"no {uri}/{name}.zip{offered}")


def _refuse_existing(path: Path, force: bool) -> None:
    if path.exists() and not force:
        raise FetchError(f"{path} exists: pass --force to replace it")


def fetch_payload(
    uri: str,
    name: str,
    dest: Path,
    *,
    profile: str | None,
    force: bool = False,
    dry_run: bool = False,
) -> Path:
    """<dest>/<name>.zip from <uri>/<name>.zip; `dest` is made when missing.
    A dry run checks the payload is there and writes nothing."""
    target = dest / f"{name}.zip"
    _refuse_existing(target, force)
    key = f"{uri}/{name}.zip"
    if dry_run:
        try:
            listed = list_keys(uri, f"{name}.zip", profile=profile)
        except (OSError, subprocess.SubprocessError) as exc:
            raise FetchError(f"cannot fetch {key}: {why(exc)}") from exc
        if not listed:
            raise _missing(uri, name, profile)
        return target
    dest.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest, prefix=".fetch-") as scratch:
        try:
            sync(
                S3SyncConfig(
                    source=uri,
                    destination=Path(scratch),
                    only_show_errors=True,
                    exclude=["*"],
                    include=[f"{name}.zip"],
                    profile=profile,
                )
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise FetchError(f"cannot fetch {key}: {why(exc)}") from exc
        fetched = Path(scratch) / f"{name}.zip"
        if not fetched.is_file():
            raise _missing(uri, name, profile)
        os.replace(fetched, target)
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
