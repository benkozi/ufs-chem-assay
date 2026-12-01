"""The coupling prototypes' settings: the UFS_CHEM_COUPLING_PROTOS_*
namespace. Not PROTOS_*: that prefix is the prototypes' own tooling's
(tools/settings.py there), and the two must not meet in one environment."""

from typing import ClassVar

from pydantic import Field
from pydantic_settings import SettingsConfigDict

from applications.base import ApplicationSettings


class UfsChemCouplingProtosSettings(ApplicationSettings):
    env_prefix: ClassVar[str] = "UFS_CHEM_COUPLING_PROTOS_"

    model_config = SettingsConfigDict(env_prefix=env_prefix)

    docker_image: str = Field(
        "",
        description="Unused: the prototypes build natively; the harness uses no image",
    )
    driver_path: str = Field(
        "", description="Unused: the prototypes have no driver the harness sweeps"
    )
