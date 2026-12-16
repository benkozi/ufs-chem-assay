"""The run config's `transfer:` section: one block per destination kind,
each holding where the payload goes and how large it may be. A destination
whose location is unset is not a destination, so a shared template can
carry the limits while a personal file adds the location (`extends:`
merges the mappings key by key)."""

from __future__ import annotations

from pathlib import Path

from pydantic import ConfigDict, Field, field_validator

from models.base import StrictModel


class TransferConfigConventions(StrictModel):
    """The transfer destinations' default size limits."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    default_git_max_mb: float = Field(
        25.0,
        description=(
            "The largest payload a git destination takes, in MB, unless configured "
            "otherwise"
        ),
    )
    default_s3_max_mb: float = Field(
        1024.0,
        description=(
            "The largest payload an S3 destination takes, in MB, unless configured "
            "otherwise"
        ),
    )


TRANSFER_CONFIG_CONVENTIONS = TransferConfigConventions()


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
        default=TRANSFER_CONFIG_CONVENTIONS.default_git_max_mb,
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
    """`transfer.s3`: the run's complete record as one zip in the output store
    (`outputs.store`, ASSAY_OUTPUT_STORE), under runs/<graph run id>/."""

    enabled: bool = Field(
        default=False,
        description=(
            "Deliver to the output store: the run zip, with the weather-model "
            "plots, as runs/<graph run id>/<name>.<digest>.zip (uploaded only "
            "when no key there carries the digest), and the root's root.yaml "
            "and tests-root histories to roots/<root id>/; false: not a destination"
        ),
    )
    max_mb: float | None = Field(
        default=TRANSFER_CONFIG_CONVENTIONS.default_s3_max_mb,
        gt=0,
        description=(
            "Largest compressed run zip in MiB uploaded; null: no limit. Over "
            "it, the store is skipped with the largest entries logged and "
            "`transfer` exits nonzero"
        ),
    )
    profile: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "AWS CLI named profile for the listing and the upload of an S3 "
            "store; null leaves the choice to the CLI (AWS_PROFILE, else default)"
        ),
    )


class TransferSection(StrictModel):
    """`transfer:`: where `ufs-chem-assay transfer` delivers a root's payload."""

    git: GitDestinationConfig = Field(
        default_factory=GitDestinationConfig,
        description="The git destination: a directory in a transfer repository",
    )
    s3: S3DestinationConfig = Field(
        default_factory=S3DestinationConfig,
        description="The output-store destination: the run zip under runs/<graph run id>/",
    )
