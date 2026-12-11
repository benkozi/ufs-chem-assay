"""The payload: a root's evidence — its logs, rendered scripts and records,
tests roots, CMake caches, and the report — zipped into <name>.zip, which
unzips to <name>/. The same file goes to every destination."""

from __future__ import annotations

import os
import re
import zipfile
from datetime import datetime
from pathlib import Path

from models.conventions import CONVENTIONS
from platforms import Platform

# What is archived, as <name>/<prefix>/<the match's path under the root>: the
# evidence a run leaves, and nothing it checked out or built. COPIES are
# globs under the root; BUILD_COPIES are globs under each build root — the
# root itself, or each toolchain's directory under it (build_roots) — named
# from the run config, never by a wildcard: without toolchains a checkout
# sits directly under the root, and `*/tests` would be its source tree's.
COPIES: tuple[tuple[str, str], ...] = (
    ("logs", "."),  # stage logs and run transcripts
    ("scripts/run-config.yaml", "."),  # the effective run config
    ("graph.json", "."),  # the DAG task graph and node outcomes
    ("scripts/*.sh", "."),  # the rendered scripts
    ("scripts/*.sbatch", "."),
)
BUILD_COPIES: tuple[tuple[str, str], ...] = (
    (CONVENTIONS.tests_dirname, "."),  # the tests roots
    ("*/build*/CMakeCache.txt", "cmake"),  # each build's configured options
)
REPORT = "report.txt"
# A payload's name: a plain file name. It is a path at every destination,
# the top directory in the zip and an argument to git.
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
TOP_LARGEST = 10


def default_payload_name(platform: Platform, now: datetime) -> str:
    """assay-<platform>-<YYYYmmdd-HHMM>: the machine in the name, so payloads
    from several machines can share one destination."""
    return f"assay-{platform.value}-{now.strftime('%Y%m%d-%H%M')}"


def is_plain_name(name: str) -> bool:
    """Letters, digits, `.`, `_` and `-`, starting with a letter or digit."""
    return _NAME.fullmatch(name) is not None


def build_roots(root: Path, toolchains: list[str]) -> list[Path]:
    """Where a run's builds keep their checkouts and tests roots: each
    toolchain's directory under the root, or the root itself without any."""
    return [root / name for name in toolchains] or [root]


def payload_files(root: Path, roots: list[Path]) -> list[tuple[Path, Path]]:
    """(file, path under the payload's top directory) for every file COPIES
    names under the root and BUILD_COPIES names under each build root, a
    matched directory contributing every file under it."""
    found: list[tuple[Path, Path]] = []
    globs = [(root, COPIES), *((build_root, BUILD_COPIES) for build_root in roots)]
    for base, copies in globs:
        for pattern, prefix in copies:
            for source in sorted(base.glob(pattern)):
                sources = sorted(p for p in source.rglob("*") if p.is_file())
                for path in sources if source.is_dir() else [source]:
                    found.append((path, Path(prefix) / path.relative_to(root)))
    return found


def write_payload(archive: Path, files: list[tuple[Path, Path]], report: Path) -> None:
    """<archive>, its top directory the archive's stem, written beside its
    name and renamed once complete, so a failed write never leaves something
    that looks finished (OSError propagates)."""
    name = archive.stem
    partial = archive.with_name(f".{archive.name}.partial")
    try:
        with zipfile.ZipFile(partial, "w", zipfile.ZIP_DEFLATED) as zf:
            for path, under in files:
                zf.write(path, f"{name}/{under.as_posix()}")
            zf.write(report, f"{name}/{REPORT}")
        os.replace(partial, archive)
    finally:
        partial.unlink(missing_ok=True)


def largest_entries(archive: Path, count: int = TOP_LARGEST) -> list[str]:
    """The `count` largest members by compressed size, one line each."""
    with zipfile.ZipFile(archive) as zf:
        infos = sorted(zf.infolist(), key=lambda info: info.compress_size, reverse=True)
    return [
        f"  - {info.filename} "
        f"({human_size(info.compress_size)} compressed, {human_size(info.file_size)} raw)"
        for info in infos[:count]
    ]


def human_size(total_bytes: int) -> str:
    """A size in the largest unit (to GB) that keeps it at or above 1."""
    total = float(total_bytes)
    units = ["B", "KB", "MB", "GB"]
    while total >= 1024 and len(units) > 1:
        total /= 1024
        units.pop(0)
    return f"{total:.1f} {units[0]}"
