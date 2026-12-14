"""How the harness compresses what it zips: deflated, except members that are
already compressed (images, archives), which are stored as they are, since
deflating them again saves nothing and costs time. Shared by the session
output zips (`outputs.py`) and the transfer payloads (`transfer/payload.py`)."""

from __future__ import annotations

import zipfile
from pathlib import PurePath

# Already compressed: stored in a zip as they are.
STORED_SUFFIXES = frozenset({".png", ".gif", ".jpg", ".jpeg", ".zip", ".gz"})


def compress_type(path: PurePath) -> int:
    """ZIP_STORED for an already compressed member, ZIP_DEFLATED otherwise."""
    if path.suffix.lower() in STORED_SUFFIXES:
        return zipfile.ZIP_STORED
    return zipfile.ZIP_DEFLATED
