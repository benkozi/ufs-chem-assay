"""A second, inert application adapter for the tests that need "several
applications in one run" (stage rendering, the CLI, the run config): every
method raises, the constants are real. Registered per test via
monkeypatch.setitem(REGISTRY, "stub", stub_application())."""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path, PurePosixPath

from applications.base import (
    Application,
    ApplicationRunSection,
    ApplicationSettings,
    Stage,
    SweepBase,
    SweepSelectorBase,
)
from applications.driver_config import DriverConfig
from combos import Combo, Dimension, ParameterRow
from models.suite_config import SuiteConfig


class StubSection(ApplicationRunSection):
    pass


class StubSettings(ApplicationSettings):
    docker_image: str = "stub/image"
    driver_path: str = "./stub"


class StubSuiteConfig(SuiteConfig):
    pass


class StubConfig(DriverConfig):
    """A one-field driver config: enough to load, dump, and fingerprint."""

    x: int = 0

    @classmethod
    def from_yaml(cls, path: Path) -> StubConfig:
        import yaml

        return cls.model_validate(yaml.safe_load(path.read_text()))

    def to_yaml(self, path: Path) -> None:
        import yaml

        path.write_text(yaml.safe_dump(self.model_dump()))


class StubApplication(Application):
    name = "stub"
    env_prefix = "STUB_"
    container_workdir = PurePosixPath("/opt/stub")
    default_suite = "stub-suite.yaml"
    checkout_dirname = "STUB"
    data_dirname = "data"
    standard_dimensions = ("time",)
    settings_model = StubSettings
    config_model = StubConfig
    suite_model = StubSuiteConfig
    run_section_model = StubSection

    def dimensions(
        self, sweep: SweepBase, base_config: DriverConfig
    ) -> list[tuple[Dimension, tuple[StrEnum, ...]]]:
        raise NotImplementedError

    def build_config(
        self, combo: Combo, output_directory: str, config_path: Path
    ) -> DriverConfig:
        raise NotImplementedError

    def effective_parameters(
        self, combo: Combo, config: DriverConfig
    ) -> list[ParameterRow]:
        raise NotImplementedError

    def expected_output_count(self, config: DriverConfig) -> int:
        raise NotImplementedError

    def expected_output_filenames(self, config: DriverConfig) -> set[str]:
        raise NotImplementedError

    def output_variable_names(self, config: DriverConfig) -> list[str]:
        raise NotImplementedError

    def selector_matches(self, selector: SweepSelectorBase, combo: Combo) -> bool:
        raise NotImplementedError

    def stage_lines(
        self, stage: Stage, _config: object, _section: ApplicationRunSection
    ) -> list[str]:
        return [f"echo stub {stage.value}"]


def stub_application() -> Application:
    return StubApplication()
