"""Pure suite-selection and output-root resolution rules.

Kept free of pytest so the rules are unit-testable; the integration conftest
converts errors to pytest.UsageError at the boundary.
"""

import re
from pathlib import Path, PurePosixPath

from pydantic import BaseModel, ConfigDict, Field

from models.base import StrictModel
from platforms import Runtime


class ResolutionConventions(StrictModel):
    """How suites are found and output roots mounted."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    container_output_root: PurePosixPath = Field(
        PurePosixPath("/combo_runs"),
        description=(
            "The container path an output root outside the application's checkout is "
            "bind-mounted at (docker only): one fixed path, wherever the host root is."
        ),
    )
    suite_suffix: str = Field(
        "-suite.yaml",
        description=(
            "The suite naming rule: suite X lives in X-suite.yaml. Discovery globs it,"
            " so a configuration's own YAML files beside a suite are never mistaken "
            "for one."
        ),
    )


RESOLUTION_CONVENTIONS = ResolutionConventions()


class ComboRoots(BaseModel):
    """The output root as the harness sees it (host) and as the driver sees
    it (driver): under docker the container path, natively the same host
    path."""

    model_config = ConfigDict(frozen=True)

    host: Path = Field(description="The output root on the host")
    driver: PurePosixPath = Field(description="The output root as the driver sees it")
    needs_mount: bool = Field(
        description=(
            "docker only: the host root is outside the checkout mount, so it is "
            "bind-mounted at RESOLUTION_CONVENTIONS.container_output_root"
        )
    )

    @property
    def output_mount(self) -> tuple[Path, PurePosixPath] | None:
        """(host, container) of the extra bind mount; None without one."""
        return (self.host, self.driver) if self.needs_mount else None


def resolve_output_roots(
    option: str,
    root_dir: Path,
    runtime: Runtime = Runtime.DOCKER,
    *,
    container_workdir: PurePosixPath,
) -> ComboRoots:
    """Map an explicit --combo-output-root, a host path, to its ComboRoots.

    A relative path resolves against the checkout (root_dir) on every
    runtime. native / slurm: the driver sees host paths, so both sides are
    the same path. docker: a root inside the checkout (judged on the
    resolved paths) is seen under the application's container workdir with
    no extra mount; any other is bind-mounted read-write at
    RESOLUTION_CONVENTIONS.container_output_root.
    """
    host = Path(option) if Path(option).is_absolute() else root_dir / option
    if runtime is not Runtime.DOCKER:
        return ComboRoots(host=host, driver=PurePosixPath(host), needs_mount=False)
    resolved, checkout = host.resolve(), root_dir.resolve()
    if resolved.is_relative_to(checkout):
        relative = PurePosixPath(resolved.relative_to(checkout).as_posix())
        return ComboRoots(
            host=host, driver=container_workdir / relative, needs_mount=False
        )
    return ComboRoots(
        host=host, driver=RESOLUTION_CONVENTIONS.container_output_root, needs_mount=True
    )


def select_suites(option: str, search_paths: list[Path]) -> list[Path]:
    """Select every suite file matching --suite-config.

    An existing file path is used verbatim (escape hatch). Otherwise the
    option is a regex matched (fullmatch, like sweep regexes) against every
    *-suite.yaml found recursively under the search roots — against each
    file's name and its posix path relative to its root; the same file
    reachable via overlapping roots counts once. Only files ending in
    -suite.yaml are suites: a configuration's own YAML files sit beside the
    suites that sweep them and are never candidates. Every match is selected — one match
    is a single-suite session, several a multi-suite session — ordered by
    file name (then path) for determinism. Zero matches raise ValueError
    listing the candidates.
    """
    if Path(option).is_file():
        return [Path(option)]
    try:
        pattern = re.compile(option)
    except re.error as exc:
        raise ValueError(
            f"--suite-config {option!r} is neither an existing file nor a "
            f"valid regex: {exc}"
        ) from exc

    seen: set[Path] = set()
    candidates: list[str] = []
    matches: list[Path] = []
    for root in search_paths:
        for path in sorted(root.rglob(f"*{RESOLUTION_CONVENTIONS.suite_suffix}")):
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            relative = path.relative_to(root).as_posix()
            candidates.append(f"{relative}  [{root}]")
            if pattern.fullmatch(path.name) or pattern.fullmatch(relative):
                matches.append(path)

    if not matches:
        listing = "\n  ".join(candidates) if candidates else "<none>"
        raise ValueError(
            f"--suite-config {option!r} matches no suite; discovered suites:\n  {listing}"
        )
    return sorted(matches, key=lambda path: (path.name, path.as_posix()))
