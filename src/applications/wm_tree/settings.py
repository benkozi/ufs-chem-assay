"""The wm-tree adapter's settings: the WM_TREE_* namespace."""

from typing import ClassVar

from pydantic import Field
from pydantic_settings import SettingsConfigDict

from applications.base import ApplicationSettings


class WmTreeSettings(ApplicationSettings):
    env_prefix: ClassVar[str] = "WM_TREE_"

    model_config = SettingsConfigDict(env_prefix=env_prefix)

    docker_image: str = Field(
        "", description="Unused: the tree builds natively; there is no image"
    )
    driver_path: str = Field(
        "", description="Unused: the tree is built and nothing of it is run"
    )

    def commit_sha(self) -> str | None:
        """None: the project ships with the harness, so its version is the
        harness's own commit. The two models' commits are their own
        applications' to report."""
        return None
