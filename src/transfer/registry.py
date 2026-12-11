"""The destination kinds and the destinations a `transfer:` section
configures, in a fixed order. A new kind is a config block, a Destination
subclass and one entry here."""

from __future__ import annotations

from transfer.config import TransferSection
from transfer.destinations import Destination
from transfer.git import GitDestination

DESTINATION_KINDS: tuple[str, ...] = (GitDestination.kind,)


def location_key(kind: str) -> str:
    """The run-config key that makes `kind` a destination, for messages."""
    return {GitDestination.kind: "transfer.git.dir"}[kind]


def configured_destinations(section: TransferSection) -> list[Destination]:
    """Every destination whose location is set."""
    destinations: list[Destination] = []
    if section.git.dir is not None:
        destinations.append(GitDestination(section.git))
    return destinations
