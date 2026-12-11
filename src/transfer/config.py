"""The run config's `transfer:` section: one block per destination kind,
each holding where the payload goes and how large it may be. A destination
whose location is unset is not a destination, so a shared template can
carry the limits while a personal file adds the location (`extends:`
merges the mappings key by key)."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field, field_validator

from models.base import StrictModel

DEFAULT_GIT_MAX_MB = 25.0


class GitDestinationConfig(StrictModel):
    """`transfer.git`: the payload committed and pushed in a git repository."""

    dir: Path | None = Field(
        default=None,
        description=(
            "Directory inside a git checkout that receives <name>.zip, which is "
            "then added, committed and pushed; `~` is expanded. Per person, so it "
            "belongs in a personal file that extends the shared template; null: "
            "git is not a destination"
        ),
    )
    max_mb: float | None = Field(
        default=DEFAULT_GIT_MAX_MB,
        gt=0,
        description=(
            "Largest compressed payload in MiB delivered to git (it protects the "
            "transfer repository); null: no limit. Over it, git is skipped with "
            "the largest entries logged and `transfer` exits nonzero"
        ),
    )

    @field_validator("dir", mode="before")
    @classmethod
    def _expand_home(cls, value: object) -> object:
        if isinstance(value, str | Path):
            return Path(value).expanduser()
        return value


class TransferSection(StrictModel):
    """`transfer:`: where `ufs-chem-assay transfer` delivers a root's payload."""

    git: GitDestinationConfig = Field(
        default_factory=GitDestinationConfig,
        description="The git destination: a directory in a transfer repository",
    )
