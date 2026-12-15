"""The git destination: <dir>/<name>.zip pulled into, added, committed and
pushed in the transfer repository. The pull comes first, so a repository
that cannot be brought up to date gets no untracked payload, and the name
is checked after it, since the pull may be what brings the name in."""

from __future__ import annotations

import subprocess
from typing import ClassVar

from pydantic import ConfigDict, Field

from logs import get_logger
from models.base import StrictModel
from transfer.config import GitDestinationConfig
from transfer.destinations import Delivered, DeliveryError, Destination, Payload
from transfer.store import atomic_copy


class GitTransferConventions(StrictModel):
    """How the git destination updates its clone."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    pull: list[str] = Field(
        ["pull", "--ff-only"],
        description=(
            "The git arguments that bring the clone up to date: fast-forward only"
        ),
    )


GIT_TRANSFER_CONVENTIONS = GitTransferConventions()


logger = get_logger("cli")


class GitDestination(Destination):
    """`transfer.git`: a directory inside a git checkout."""

    kind: ClassVar[str] = "git"

    def __init__(self, config: GitDestinationConfig) -> None:
        assert config.dir is not None, "an unset transfer.git.dir is not a destination"
        self._dir = config.dir
        self._max_mb = config.max_mb

    @property
    def max_mb(self) -> float | None:
        return self._max_mb

    def _commands(self, name: str) -> list[list[str]]:
        # The commit takes the payload alone, never what else is staged.
        return [
            ["add", "-f", "--", f"{name}.zip"],
            ["commit", "-m", name, "--only", "--", f"{name}.zip"],
            ["push"],
        ]

    def _git(self, command: list[str], after: str = "") -> None:
        shown = " ".join(["git", *command])
        logger.info("transfer: git: %s", shown)
        try:
            result = subprocess.run(["git", *command], cwd=self._dir, check=False)
        except OSError as exc:  # no such directory, or no git
            raise DeliveryError(
                f"`{shown}` failed ({exc.strerror or exc}) in {self._dir}{after}"
            ) from exc
        if result.returncode != 0:
            raise DeliveryError(
                f"`{shown}` failed (exit {result.returncode}) in {self._dir}{after}"
            )

    def prepare(self) -> None:
        self._git(GIT_TRANSFER_CONVENTIONS.pull)

    def taken(self, name: str) -> str | None:
        # The directory too: unzipping the payload would land on it.
        for existing in (self._dir / f"{name}.zip", self._dir / name):
            if existing.exists():
                return f"{existing} already exists"
        return None

    def plan(self, payload: Payload) -> list[str]:
        name = payload.name
        return [
            f"would write {self._dir / f'{name}.zip'}",
            *(
                f"would run `git {' '.join(command)}`"
                for command in (GIT_TRANSFER_CONVENTIONS.pull, *self._commands(name))
            ),
            self.limit_line(),
        ]

    def deliver(self, payload: Payload) -> Delivered:
        target = self._dir / f"{payload.name}.zip"
        if not self._dir.is_dir():
            raise DeliveryError(f"cannot write {target}: no such directory")
        try:
            atomic_copy(payload.archive, target)
        except OSError as exc:
            raise DeliveryError(
                f"cannot write {target}: {exc.strerror or exc}"
            ) from exc
        for command in self._commands(payload.name):
            self._git(command, after=f"; the payload stays in {target}")
        return Delivered(location=str(target))
