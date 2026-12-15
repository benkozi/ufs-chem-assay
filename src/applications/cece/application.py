"""The CECE adapter: the wiring of applications/cece/* behind the
Application surface."""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path

from applications.base import (
    Application,
    ApplicationRunSection,
    RunConfigView,
    Stage,
    SweepBase,
    SweepSelectorBase,
    TestPlan,
)
from applications.cece import assertions, cli, combos, suite
from applications.cece.config import CeceConfig
from applications.cece.settings import CeceSettings
from applications.driver_config import DriverConfig
from combos import Combo, Dimension, ParameterRow


def _config(config: DriverConfig) -> CeceConfig:
    # The one generic-to-concrete narrowing per method: a wrong application
    # cannot reach here (the suite model validated the sweep for this adapter).
    assert isinstance(config, CeceConfig), type(config)
    return config


class CeceApplication(Application):
    name = "cece"
    env_prefix = CeceSettings.env_prefix
    container_workdir = CeceSettings.container_workdir
    default_suite = "simple-maccity-suite.yaml"
    checkout_dirname = "CECE"
    data_dirname = "data"
    standard_dimensions = assertions.CECE_ASSERTION_CONVENTIONS.standard_dimensions
    volatile_global_attributes = (
        assertions.CECE_ASSERTION_CONVENTIONS.volatile_global_attributes
    )
    settings_model = CeceSettings
    config_model = CeceConfig
    suite_model = suite.CeceSuiteConfig
    run_section_model = cli.CeceRunSection

    def dimensions(
        self, sweep: SweepBase, base_config: DriverConfig
    ) -> list[tuple[Dimension, tuple[StrEnum, ...]]]:
        assert isinstance(sweep, suite.CeceSweep), type(sweep)
        return combos.dimensions(sweep, _config(base_config))

    def build_config(
        self, combo: Combo, output_directory: str, config_path: Path
    ) -> CeceConfig:
        return combos.build_config(combo, output_directory, config_path)

    def effective_parameters(
        self, combo: Combo, config: DriverConfig
    ) -> list[ParameterRow]:
        return combos.effective_parameters(combo, _config(config))

    def expected_output_count(self, config: DriverConfig) -> int:
        return assertions.expected_output_count(_config(config))

    def expected_output_filenames(self, config: DriverConfig) -> set[str]:
        return assertions.expected_output_filenames(_config(config))

    def output_variable_names(self, config: DriverConfig) -> list[str]:
        return assertions.output_variable_names(_config(config))

    def config_fingerprint(self, path: Path) -> str:
        # build_config points output.directory and driver.log_file at the
        # combination's own directory: run paths, not configuration.
        config = CeceConfig.from_yaml(path)
        assert config.output is not None
        config.output.directory = "<combo>"
        config.driver.log_file = "<combo>/cece.log"
        return config.model_dump_json()

    def selector_matches(self, selector: SweepSelectorBase, combo: Combo) -> bool:
        assert isinstance(selector, suite.CeceSweepSelector), type(selector)
        return suite.selector_matches(selector, combo)

    def stage_lines(
        self, stage: Stage, config: RunConfigView, section: ApplicationRunSection
    ) -> list[str]:
        return cli.stage_lines(stage, config, section, config.checkout_dir(self))

    def build_finish_lines(
        self, config: RunConfigView, section: ApplicationRunSection
    ) -> list[str]:
        return cli.build_finish_lines(config, section, config.checkout_dir(self))

    def test_plan(self, section: ApplicationRunSection, junit: str) -> TestPlan:
        return cli.test_plan(section, junit)
