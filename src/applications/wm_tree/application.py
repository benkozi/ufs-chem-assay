"""The wm-tree adapter: a CMake project shipped with the harness that adds
the cece and catchem checkouts as subdirectories of one tree. A build stage
and nothing else: no source of its own, no tests, no driver suite."""

from __future__ import annotations

from typing import ClassVar

from applications.base import ApplicationRunSection, RunConfigView, Stage
from applications.catchem.application import CatchemApplication
from applications.cece.application import CeceApplication
from applications.nodriver import NoDriverApplication
from applications.wm_tree import cli
from applications.wm_tree.settings import WmTreeSettings

# The two applications whose checkouts the tree is made of: asked for their
# checkout through the run config, so a clone_dir and a toolchain's
# directory are honoured and no path is built here.
_CECE = CeceApplication()
_CATCHEM = CatchemApplication()


class WmTreeApplication(NoDriverApplication):
    name = "wm-tree"
    env_prefix = WmTreeSettings.env_prefix
    checkout_dirname = "wm-tree"  # holds only build/: nothing is cloned
    settings_model = WmTreeSettings
    run_section_model = cli.WmTreeRunSection
    stages: ClassVar[frozenset[Stage]] = frozenset({Stage.BUILD})
    requires_applications: ClassVar[tuple[str, ...]] = (_CECE.name, _CATCHEM.name)

    def stage_lines(
        self, stage: Stage, config: RunConfigView, section: ApplicationRunSection
    ) -> list[str]:
        return cli.stage_lines(
            stage,
            config,
            section,
            config.checkout_dir(self),
            cece=config.checkout_dir(_CECE),
            catchem=config.checkout_dir(_CATCHEM),
        )
