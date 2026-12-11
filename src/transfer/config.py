"""The run config's `transfer:` section: one block per destination kind,
each holding where the payload goes and how large it may be. A destination
whose location is unset is not a destination, so a shared template can
carry the limits while a personal file adds the location (`extends:`
merges the mappings key by key)."""

from __future__ import annotations

import re
from pathlib import Path

from pydantic import Field, field_validator

from models.base import StrictModel
from s3_sync import S3_URI_PATTERN

DEFAULT_GIT_MAX_MB = 25.0
DEFAULT_S3_MAX_MB = 1024.0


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


class S3DestinationConfig(StrictModel):
    """`transfer.s3`: the payload uploaded as <uri>/<name>.zip."""

    uri: str | None = Field(
        default=None,
        description=(
            "s3://bucket/prefix receiving <name>.zip (a key prefix, never a "
            "bucket root; a trailing slash is dropped), e.g. "
            "s3://ufs-chem/assay-logs; null: S3 is not a destination"
        ),
    )
    max_mb: float | None = Field(
        default=DEFAULT_S3_MAX_MB,
        gt=0,
        description=(
            "Largest compressed payload in MiB uploaded to S3; null: no limit. "
            "Over it, S3 is skipped with the largest entries logged and "
            "`transfer` exits nonzero"
        ),
    )
    profile: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "AWS CLI named profile for the check and the upload; null leaves "
            "the choice to the CLI (AWS_PROFILE, else default)"
        ),
    )

    @field_validator("uri", mode="after")
    @classmethod
    def _bucket_prefix(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.rstrip("/")
        if not re.fullmatch(S3_URI_PATTERN, value) or not value[5:].partition("/")[2]:
            raise ValueError(
                "transfer.s3.uri must be an s3://bucket/prefix (a key prefix, "
                f"not a bucket root), got {value!r}"
            )
        return value


class TransferSection(StrictModel):
    """`transfer:`: where `ufs-chem-assay transfer` delivers a root's payload."""

    git: GitDestinationConfig = Field(
        default_factory=GitDestinationConfig,
        description="The git destination: a directory in a transfer repository",
    )
    s3: S3DestinationConfig = Field(
        default_factory=S3DestinationConfig,
        description="The S3 destination: a key prefix in a bucket",
    )
