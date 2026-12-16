"""The payload: one graph run's evidence — its run directory, what its graph
carried over from earlier runs, the tests roots' histories, CMake caches,
and the report — zipped into <name>.zip, which unzips to <name>/. The same
file goes to every destination."""

from __future__ import annotations

import os
import re
import secrets
import zipfile
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ConfigDict, Field
from ulid import ULID

from applications.ufs_weather_model.summary import WM_SUMMARY_CONVENTIONS
from cli.graph import NodeRole, TaskGraph
from cli.layout import RunLayout
from cli.sessions import test_run_dir
from models.base import StrictModel
from models.conventions import CONVENTIONS
from platforms import Platform
from zips import compress_type


class PayloadConventions(StrictModel):
    """What a transfer payload holds and how it is named."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    cmake_caches: str = Field(
        "*/build*/CMakeCache.txt",
        description=(
            "Each build's configured options, under each build root — the root itself,"
            " or each toolchain's directory under it (build_roots) — named from the "
            "run config, never by a wildcard: without toolchains a checkout sits "
            "directly under the root. Archived as cmake/<path under the root>."
        ),
    )
    cmake_prefix: str = Field(
        "cmake",
        description="The payload directory the CMake caches are archived under",
    )
    excluded_dirs: frozenset[str] = Field(
        frozenset({WM_SUMMARY_CONVENTIONS.plots_dirname}),
        description=(
            "Directories the slim payload (git's) never archives wherever they sit: "
            "the weather-model bias plots. The output store's run zip has them."
        ),
    )
    report: str = Field(
        "report.txt",
        description="The payload's report file",
    )
    manifest: str = Field(
        "manifest.json",
        description="The run's manifest in the zip (transfer/manifest.py).",
    )
    name_pattern: re.Pattern[str] = Field(
        re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*"),
        description=(
            "A payload's name: a plain file name. It is a path at every destination, "
            "the top directory in the zip and an argument to git."
        ),
    )
    default_name_pattern: re.Pattern[str] = Field(
        re.compile(r"assay-(?P<platform>[a-z0-9-]+)-(?P<run>[0-9A-HJKMNP-TV-Z]{26})"),
        description=(
            "The default name's shape; the platform part may itself hold `-` "
            "(gaea-c7), the graph run id is a ULID (Crockford base32, 26 characters)."
        ),
    )
    top_largest: int = Field(
        10,
        description="How many of the largest files the report lists",
    )


PAYLOAD_CONVENTIONS = PayloadConventions()


class PayloadName(StrictModel):
    """A payload's name, and what a default name says: the machine it came
    from and the graph run it holds, whose ULID carries the run's start. A
    name given with --name is valid but says neither."""

    name: str = Field(description="The plain file name, without `.zip`")
    platform: Platform | None = Field(
        default=None, description="The platform a default name carries; None otherwise"
    )
    run_id: str | None = Field(
        default=None,
        description="The graph run id a default name carries; None otherwise",
    )
    stamp: datetime | None = Field(
        default=None,
        description=(
            "When that graph run started, from its ULID (UTC, to the "
            "millisecond); None without a run id"
        ),
    )

    @classmethod
    def parse(cls, text: str) -> PayloadName:
        """`text`, with or without `.zip`; ValueError unless a plain file name."""
        name = text.removesuffix(".zip")
        if not is_plain_name(name):
            raise ValueError(f"{text!r} is not a plain file name")
        match = PAYLOAD_CONVENTIONS.default_name_pattern.fullmatch(name)
        if match is None:
            return cls(name=name)
        run_id = match["run"]
        try:
            platform = Platform(match["platform"])
            stamp = ULID.from_str(run_id).datetime
        except ValueError:  # another platform, or 26 characters but no ULID
            return cls(name=name)
        return cls(name=name, platform=platform, run_id=run_id, stamp=stamp)

    def newest_first(self) -> tuple[bool, float, str]:
        """Sort key: named runs newest first, then the rest by name."""
        if self.stamp is None:
            return (True, 0.0, self.name)
        return (False, -self.stamp.timestamp(), self.name)

    def describe(self) -> str:
        """`<name> (<platform>, <YYYY-mm-dd HH:MM> UTC)`, for listings."""
        if self.platform is None or self.stamp is None:
            return f"{self.name} (no platform or graph run)"
        return (
            f"{self.name} ({self.platform.value}, "
            f"{self.stamp.astimezone(UTC):%Y-%m-%d %H:%M} UTC)"
        )


def default_payload_name(platform: Platform, run_id: str) -> str:
    """assay-<platform>-<graph run id>: the machine in the name, so payloads
    from several machines can share one destination, and the run it holds,
    named as everywhere else."""
    return f"assay-{platform.value}-{run_id}"


def is_plain_name(name: str) -> bool:
    """Letters, digits, `.`, `_` and `-`, starting with a letter or digit."""
    return PAYLOAD_CONVENTIONS.name_pattern.fullmatch(name) is not None


def build_roots(root: Path, toolchains: list[str]) -> list[Path]:
    """Where a run's builds keep their checkouts and tests roots: each
    toolchain's directory under the root, or the root itself without any."""
    return [root / name for name in toolchains] or [root]


def _files_under(base: Path, *, plots: bool) -> list[Path]:
    """Every file under `base`, sorted, except, without `plots`, those under
    an excluded_dirs directory below it."""
    excluded = frozenset() if plots else PAYLOAD_CONVENTIONS.excluded_dirs
    return sorted(
        path
        for path in base.rglob("*")
        if path.is_file() and not excluded.intersection(path.relative_to(base).parts)
    )


def _tests_root(
    root: Path, toolchain: str | None, application: str, build: str | None
) -> Path:
    """A lane's tests root: [<toolchain>/]tests/<application>[/<build>]."""
    path = root
    for part in (toolchain, CONVENTIONS.tests_dirname, application, build):
        if part is not None:
            path = path / part
    return path


def payload_files(
    root: Path, graph: TaskGraph, roots: list[Path], *, plots: bool = False
) -> list[tuple[Path, Path]]:
    """(file, path under the payload's top directory) for one graph run's
    evidence, each at its path under the root:

    - the run's directory, runs/<graph run id>/, but its sessions/ (session
      output goes to the output store);
    - the log of every node the graph carried over, that file only, at its
      own runs/<earlier id>/logs/ path, and the test run of every carried-over
      test node;
    - the history (benchmarks.csv) of each tests root a test node names;
    - each build's CMakeCache.txt under each build root, as cmake/<path>.

    Files under an excluded_dirs directory are left out unless `plots`
    (the output store's complete record)."""
    found: dict[Path, Path] = {}

    def add(path: Path, prefix: Path = Path()) -> None:
        if path.is_file() and path.is_relative_to(root):
            found.setdefault(path, prefix / path.relative_to(root))

    run_dir = RunLayout(root_dir=root, run_id=graph.run_id).run_dir
    if run_dir.is_dir():
        for path in _files_under(run_dir, plots=plots):
            if path.relative_to(run_dir).parts[0] != CONVENTIONS.sessions_dirname:
                add(path)
    for node in graph.previous_nodes.values():
        if node.log is not None:
            add(node.log)
        carried = test_run_dir(root, node) if node.role is NodeRole.TEST else None
        if carried is not None and carried.is_dir():
            for path in _files_under(carried, plots=plots):
                add(path)
    for node in [*graph.nodes.values(), *graph.previous_nodes.values()]:
        if node.role is NodeRole.TEST and node.application is not None:
            history = _tests_root(root, node.toolchain, node.application, node.build)
            add(history / CONVENTIONS.benchmarks)
    for build_root in roots:
        for path in sorted(build_root.glob(PAYLOAD_CONVENTIONS.cmake_caches)):
            add(path, Path(PAYLOAD_CONVENTIONS.cmake_prefix))
    return sorted(found.items(), key=lambda item: item[1])


def shared_files(root: Path, roots: list[Path]) -> list[tuple[Path, Path]]:
    """What the runs on a root share, with its path under the root: its
    root.yaml and each tests root's history ([<toolchain>/]tests/
    <application>[/<build>]/benchmarks.csv); for the output store's
    roots/<root id>/."""
    found = [root / CONVENTIONS.root_record]
    for build_root in roots:
        for depth in ("*", "*/*"):
            found += sorted(
                build_root.glob(
                    f"{CONVENTIONS.tests_dirname}/{depth}/{CONVENTIONS.benchmarks}"
                )
            )
    return [(path, path.relative_to(root)) for path in found if path.is_file()]


def write_payload(
    archive: Path,
    files: list[tuple[Path, Path]],
    report: Path,
    top: str | None = None,
    manifest: Path | None = None,
) -> None:
    """<archive>, its top directory `top` (default: the archive's stem),
    written beside its name and renamed once complete, so a failed write
    never leaves something that looks finished (OSError propagates).
    Already compressed members (ZIP_CONVENTIONS.stored_suffixes) are stored, the rest
    deflated. The report goes in as <top>/report.txt and a `manifest` as
    <top>/manifest.json."""
    name = top or archive.stem
    # A scratch name of its own: two writers of one archive never share it.
    partial = archive.with_name(f".{archive.name}.{secrets.token_hex(6)}.partial")
    try:
        with zipfile.ZipFile(partial, "w", zipfile.ZIP_DEFLATED) as zf:
            for path, under in files:
                zf.write(path, f"{name}/{under.as_posix()}", compress_type(under))
            zf.write(report, f"{name}/{PAYLOAD_CONVENTIONS.report}")
            if manifest is not None:
                zf.write(manifest, f"{name}/{PAYLOAD_CONVENTIONS.manifest}")
        os.replace(partial, archive)
    finally:
        partial.unlink(missing_ok=True)


def largest_entries(
    archive: Path, count: int = PAYLOAD_CONVENTIONS.top_largest
) -> list[str]:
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
