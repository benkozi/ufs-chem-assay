"""The destination kinds and the destinations a `transfer:` section
configures, in a fixed order. A new kind is a config block, a Destination
subclass and one entry here."""

from __future__ import annotations

from transfer.config import TransferSection
from transfer.destinations import Destination
from transfer.git import GitDestination
from transfer.s3 import S3Destination

DESTINATION_KINDS: tuple[str, ...] = (GitDestination.kind, S3Destination.kind)


def location_key(kind: str) -> str:
    """The run-config key that makes `kind` a destination, for messages."""
    return {
        GitDestination.kind: "transfer.git.dir",
        S3Destination.kind: "transfer.s3.enabled",
    }[kind]


def configured_destinations(section: TransferSection, store: str) -> list[Destination]:
    """Every destination whose location is set (or, for the output store
    `store`, that is enabled)."""
    destinations: list[Destination] = []
    if section.git.dir is not None:
        destinations.append(GitDestination(section.git))
    if section.s3.enabled:
        destinations.append(S3Destination(section.s3, store))
    return destinations
