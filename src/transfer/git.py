"""The git destination: <dir>/<name>.zip pulled into, added, committed and
pushed in the transfer repository. The pull comes first, so a repository
that cannot be brought up to date gets no untracked payload, and the name
is checked after it, since the pull may be what brings the name in."""

from __future__ import annotations

import os
import shutil
import subprocess
from typing import ClassVar

from logs import get_logger
from transfer.config import GitDestinationConfig
from transfer.destinations import Delivered, DeliveryError, Destination, Payload

logger = get_logger("cli")

_PULL = ["pull", "--ff-only"]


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
        return [["add", "-f", "--", f"{name}.zip"], ["commit", "-m", name], ["push"]]

    def _git(self, command: list[str], after: str = "") -> None:
        shown = " ".join(["git", *command])
        logger.info("transfer: git: %s", shown)
        result = subprocess.run(["git", *command], cwd=self._dir, check=False)
        if result.returncode != 0:
            raise DeliveryError(
                f"`{shown}` failed (exit {result.returncode}) in {self._dir}{after}"
            )

    def prepare(self) -> None:
        self._git(_PULL)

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
                for command in (_PULL, *self._commands(name))
            ),
            self.limit_line(),
        ]

    def deliver(self, payload: Payload) -> Delivered:
        target = self._dir / f"{payload.name}.zip"
        partial = target.with_name(f".{target.name}.partial")
        try:
            shutil.copyfile(payload.archive, partial)
            os.replace(partial, target)
        except OSError as exc:
            partial.unlink(missing_ok=True)
            raise DeliveryError(
                f"cannot write {target}: {exc.strerror or exc}"
            ) from exc
        for command in self._commands(payload.name):
            self._git(command, after=f"; the payload stays in {target}")
        return Delivered(location=str(target))
