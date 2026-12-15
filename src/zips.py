"""How the harness compresses what it zips: deflated, except members that are
already compressed (images, archives), which are stored as they are, since
deflating them again saves nothing and costs time. Shared by the session
output zips (`outputs.py`) and the transfer payloads (`transfer/payload.py`),
and what reads them back (`transfer/read.py`, `transfer/fetch.py`): a
member that would land outside the directory it is unpacked into."""

from __future__ import annotations

import zipfile
from pathlib import PurePath, PurePosixPath

from pydantic import ConfigDict, Field

from models.base import StrictModel


class ZipConventions(StrictModel):
    """How the harness writes zips."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    stored_suffixes: frozenset[str] = Field(
        frozenset({".png", ".gif", ".jpg", ".jpeg", ".zip", ".gz"}),
        description="Already compressed: stored in a zip as they are.",
    )


ZIP_CONVENTIONS = ZipConventions()


def compress_type(path: PurePath) -> int:
    """ZIP_STORED for an already compressed member, ZIP_DEFLATED otherwise."""
    if path.suffix.lower() in ZIP_CONVENTIONS.stored_suffixes:
        return zipfile.ZIP_STORED
    return zipfile.ZIP_DEFLATED


def unsafe_member(archive: zipfile.ZipFile) -> str | None:
    """The first member whose path is not a plain one inside the directory
    the archive is unpacked into (absolute, empty, or with a `..` part);
    None when there is none."""
    for member in archive.namelist():
        parts = PurePosixPath(member).parts
        if member.startswith("/") or not parts or ".." in parts:
            return member
    return None
