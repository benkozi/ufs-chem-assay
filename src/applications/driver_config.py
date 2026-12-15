"""The abstract driver configuration every application's config model extends.

It lives apart from applications.base so that combos, which needs it at
runtime, does not import applications.base, which names combos' types in
its own type hints.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Self

from models.base import StrictModel


class DriverConfig(StrictModel, ABC):
    """The driver's configuration file as a strict pydantic model. Every
    generated config is built as an instance and written only via to_yaml,
    so the driver never receives anything that did not pass validation."""

    @classmethod
    @abstractmethod
    def from_yaml(cls, path: Path) -> Self:
        """Parse and validate the driver's YAML at path."""

    @abstractmethod
    def to_yaml(self, path: Path) -> None:
        """Write the validated config as the driver's YAML at path."""
