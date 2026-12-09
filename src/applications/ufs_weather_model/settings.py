"""UFS Weather Model settings: the UFS_WEATHER_MODEL_* namespace."""

from typing import ClassVar

from pydantic import Field
from pydantic_settings import SettingsConfigDict

from applications.base import ApplicationSettings


class UfsWeatherModelSettings(ApplicationSettings):
    env_prefix: ClassVar[str] = "UFS_WEATHER_MODEL_"

    model_config = SettingsConfigDict(env_prefix=env_prefix)

    docker_image: str = Field(
        "",
        description="Unused: ufs-weather-model runs natively via tests/rt.sh on HPC",
    )
    driver_path: str = Field(
        "",
        description="Unused: ufs-weather-model has no driver the harness sweeps",
    )
