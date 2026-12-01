"""The ufs-chem-coupling-protos adapter: cloned, built and tested by the
CLI; never swept."""

from __future__ import annotations

from typing import ClassVar

from applications.base import ApplicationRunSection, RunConfigView, Stage, TestPlan
from applications.nodriver import NoDriverApplication
from applications.ufs_chem_coupling_protos import cli
from applications.ufs_chem_coupling_protos.settings import (
    UfsChemCouplingProtosSettings,
)


class UfsChemCouplingProtosApplication(NoDriverApplication):
    name = "ufs-chem-coupling-protos"
    env_prefix = UfsChemCouplingProtosSettings.env_prefix
    checkout_dirname = "ufs-chem-coupling-protos"
    settings_model = UfsChemCouplingProtosSettings
    run_section_model = cli.UfsChemCouplingProtosRunSection
    stages: ClassVar[frozenset[Stage]] = frozenset(
        {Stage.SOURCE, Stage.BUILD, Stage.TEST}
    )

    def stage_lines(
        self, stage: Stage, config: RunConfigView, section: ApplicationRunSection
    ) -> list[str]:
        return cli.stage_lines(stage, config, section, config.checkout_dir(self))

    def test_plan(self, section: ApplicationRunSection, junit: str) -> TestPlan:
        return cli.test_plan(section, junit)
