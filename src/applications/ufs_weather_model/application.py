"""The ufs-weather-model adapter: cloned recursively on the login node and built
and tested via `tests/rt.sh`; never swept by the pytest driver harness."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import ClassVar

from applications.base import ApplicationRunSection, RunConfigView, Stage, TestPlan
from applications.nodriver import NoDriverApplication
from applications.ufs_weather_model import cli
from applications.ufs_weather_model.settings import UfsWeatherModelSettings


class UfsWeatherModelApplication(NoDriverApplication):
    name = "ufs-weather-model"
    env_prefix = UfsWeatherModelSettings.env_prefix
    checkout_dirname = "ufs-weather-model"
    settings_model = UfsWeatherModelSettings
    run_section_model = cli.UfsWeatherModelRunSection
    stages: ClassVar[frozenset[Stage]] = frozenset({Stage.SOURCE, Stage.TEST})

    def stage_lines(
        self, stage: Stage, config: RunConfigView, section: ApplicationRunSection
    ) -> list[str]:
        return cli.stage_lines(stage, config, section, config.checkout_dir(self))

    def test_plan(self, section: ApplicationRunSection, junit: str) -> TestPlan:
        return cli.test_plan(section, junit)

    def self_scheduled_test_lines(
        self,
        config: RunConfigView,
        section: ApplicationRunSection,
        *,
        tests_root: Path,
        out: str,
        selection: str,
        test_run: str,
        account: str | None,
        harness_command: Callable[[str], list[str]],
    ) -> list[str]:
        return cli.self_scheduled_test_lines(
            section,
            config.checkout_dir(self),
            tests_root=tests_root,
            out=out,
            selection=selection,
            test_run=test_run,
            account=account,
            harness_command=harness_command,
        )
