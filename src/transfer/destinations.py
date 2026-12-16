"""What every destination kind does for `transfer`, and what came of it.

A destination is prepared (brought up to date, reached), asked whether a
payload name is free there and whether it already holds the run's files,
planned for a dry run, and delivered to. The command writes each payload
(the slim one, the one with plots) once and hands it to each destination
that takes it and whose size limit it fits."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import ClassVar, Literal

from pydantic import Field

from models.base import StrictModel
from transfer.manifest import RunManifest


class DeliveryError(RuntimeError):
    """A destination could not be prepared or delivered to; the message is
    one line naming what failed and where."""


class Payload(StrictModel):
    """One zip `transfer` wrote, and what a destination needs to know of it."""

    name: str = Field(description="The payload name: the zip's top directory")
    run_id: str = Field(description="The graph run it holds")
    root_id: str = Field(description="The id of the root it came from (root.yaml)")
    archive: Path = Field(description="The zip, in scratch")
    digest: str = Field(
        description="The digest of its files (transfer.store.files_digest)"
    )
    unzipped: int = Field(description="The size of its files, unzipped")
    shared: list[tuple[Path, Path]] = Field(
        description="The root's shared files (root.yaml, the tests roots' histories) and their paths under the root"
    )
    manifest: RunManifest | None = Field(
        default=None,
        description=(
            "The run's manifest, also in the zip as <name>/manifest.json; "
            "None for a dry run, whose zip has none"
        ),
    )


class Delivered(StrictModel):
    """Where a delivered payload is, and whether anything was sent."""

    location: str = Field(description="Where the payload now is")
    uploaded: bool = Field(
        default=True,
        description="False when the destination already held the run's files",
    )


class DeliveryOutcome(StrictModel):
    """What one destination ended with, for the summary and the exit code."""

    kind: str = Field(description="Destination kind (git, ...)")
    status: Literal["delivered", "over_limit", "failed"] = Field(
        description="Whether the payload was delivered, too large for this destination, or failed"
    )
    location: str | None = Field(
        default=None, description="Where the payload now is; None unless delivered"
    )

    @property
    def delivered(self) -> bool:
        return self.status == "delivered"


class Destination(ABC):
    """One configured destination of a transfer."""

    kind: ClassVar[str]
    # Whether it takes the payload with the weather-model plots.
    with_plots: ClassVar[bool] = False

    @property
    @abstractmethod
    def max_mb(self) -> float | None:
        """The largest compressed payload in MiB this destination takes; None: any."""

    @property
    def limit_key(self) -> str:
        """The run-config key of the limit, for messages."""
        return f"transfer.{self.kind}.max_mb"

    def limit_line(self) -> str:
        limit = "unlimited" if self.max_mb is None else f"{self.max_mb:.1f} MiB"
        return f"{self.limit_key} limit: {limit}"

    @abstractmethod
    def prepare(self) -> None:
        """Make the destination ready (raises DeliveryError)."""

    @abstractmethod
    def taken(self, name: str) -> str | None:
        """Why `name` cannot be delivered here, or None when it is free."""

    def held(self, payload: Payload) -> str | None:
        """Where the destination already holds the payload's files, or None
        (raises DeliveryError when it cannot say)."""
        _ = payload
        return None

    @abstractmethod
    def plan(self, payload: Payload) -> list[str]:
        """The lines a dry run logs for this destination."""

    @abstractmethod
    def deliver(self, payload: Payload) -> Delivered:
        """Deliver the payload; says where it is (raises DeliveryError)."""
