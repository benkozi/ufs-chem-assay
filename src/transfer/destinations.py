"""What every destination kind does for `transfer`, and what came of it.

A destination is prepared (brought up to date, reached), asked whether a
payload name is free there, planned for a dry run, and delivered to. The
command writes the payload once and hands it to each destination whose
size limit it fits."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import ClassVar, Literal

from pydantic import Field

from models.base import StrictModel


class DeliveryError(RuntimeError):
    """A destination could not be prepared or delivered to; the message is
    one line naming what failed and where."""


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

    @abstractmethod
    def plan(self, name: str) -> list[str]:
        """The lines a dry run logs for this destination."""

    @abstractmethod
    def deliver(self, payload: Path) -> str:
        """Deliver the payload file; returns where it is (raises DeliveryError)."""
