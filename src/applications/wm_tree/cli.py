"""The wm-tree adapter's side of `ufs-chem-assay run`: its run-config
section and its build stage. The CMake project shipped beside this module
does what the weather model's top level does around its component blocks
and adds the two models with add_subdirectory, so they are configured and
compiled in one tree: one Kokkos, one set of target names, one FetchContent
cache. Nothing is cloned or fetched here (the cece and catchem source stages
do that), nothing is linked into one executable, and nothing is run."""

from __future__ import annotations

from enum import StrEnum, unique
from pathlib import Path

from pydantic import ConfigDict, Field, field_validator

from applications.base import (
    ApplicationRunSection,
    BuildNode,
    CMakeRunSection,
    RunConfigView,
    Stage,
)
from cli.stages import STAGE_CONVENTIONS, cmake_stage, disconnected_arg, gate_lines, q
from models.base import StrictModel
from platforms import Runtime


class WmTreeCliConventions(StrictModel):
    """The wm-tree project shipped with the harness."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    project_dir: Path = Field(
        Path(__file__).resolve().parent / "cmake",
        description="The project: one CMakeLists.txt, shipped with the harness.",
    )


WM_TREE_CLI_CONVENTIONS = WmTreeCliConventions()


@unique
class WmTreeModel(StrEnum):
    """A model the tree adds: the name of its application, and in upper
    case the prefix of its variable in the project (CECE_DIR, CATCHEM_DIR)."""

    CECE = "cece"
    CATCHEM = "catchem"


class WmTreeRunSection(CMakeRunSection):
    git_url: str = Field(
        default="", description="Unused: the project ships with the harness"
    )
    ref: str = Field(
        default="", description="Unused: the project ships with the harness"
    )
    modulepath: list[Path] = Field(
        default_factory=lambda: [Path("modulefiles")],
        description=(
            "Directories `module use`d before the load: by default the harness's "
            "own modulefiles/ (there is no checkout with modulefiles of its own)"
        ),
    )
    order: list[WmTreeModel] = Field(
        default_factory=lambda: [WmTreeModel.CECE, WmTreeModel.CATCHEM],
        description=(
            "The order of the two add_subdirectory calls: both models, once "
            "each. The first to be added decides what the two share (the "
            "Kokkos that is built, the yaml-cpp target)"
        ),
    )
    cmake_args: list[str] = Field(
        default_factory=lambda: ["-DCMAKE_BUILD_TYPE=Release"],
        description=(
            "cmake configure arguments, after the adapter's own (the two "
            "checkouts and the order): what the weather model's build would "
            "pass for the two models, such as -DCATCHEM_ENABLE_KOKKOS=ON"
        ),
    )
    targets: list[str] = Field(
        default_factory=lambda: ["all"],
        description="CMake targets to build: `all` compiles both models",
    )

    @field_validator("order")
    @classmethod
    def _both_models_once(cls, value: list[WmTreeModel]) -> list[WmTreeModel]:
        if sorted(value) != sorted(WmTreeModel):
            given = ", ".join(model.value for model in value) or "nothing"
            raise ValueError(
                "order: both cece and catchem, once each (it is the order in "
                f"which the tree adds them); got {given}"
            )
        return value

    def runtime_problems(self, runtime: Runtime) -> list[str]:
        problems: list[str] = []
        if runtime is Runtime.DOCKER:
            problems.append(
                "the tree builds natively against a module environment (the "
                "native or slurm runtime), not the docker runtime"
            )
        if self.tests.enabled:
            problems.append(
                "tests.enabled: wm-tree has no tests: it configures and "
                "compiles, and its result is the build stage's"
            )
        return problems


def _as_tree(section: ApplicationRunSection) -> WmTreeRunSection:
    assert isinstance(section, WmTreeRunSection), type(section)
    return section


def _checkout_lines(model: WmTreeModel, checkout: Path) -> list[str]:
    """The model's checkout must be there: this adapter clones nothing."""
    top = checkout / "CMakeLists.txt"
    name = model.value
    missing = (
        f"{top} is missing: wm-tree builds from the {name} checkout and clones "
        f"nothing; run the {name} source stage first"
    )
    return [
        f"if [ ! -f {q(top)} ]; then",
        f"  echo {q(missing)} >&2; exit 1",
        "fi",
    ]


def kokkos_agreement_lines(cece: Path, catchem: Path) -> list[str]:
    """One tree builds one Kokkos: the source the first model added points
    at. Each model's fetch script has its own table, and this is the one
    place where the two meet: when both wrote a manifest, the commits of
    their kokkos rows must be the same. A model that fetched nothing (the
    stack has the packages), or whose table has no such row, has nothing to
    disagree about; what each fetched is printed either way."""
    names = {WmTreeModel.CECE: cece, WmTreeModel.CATCHEM: catchem}
    lines: list[str] = []
    for model, checkout in names.items():
        manifest = q(checkout / STAGE_CONVENTIONS.deps_manifest)
        row = f"awk '$1 == \"kokkos\" {{ print $4 }}' {manifest}"
        lines.append(f'{model.value}_kokkos="$(if [ -f {manifest} ]; then {row}; fi)"')
    differ = (
        "cece fetched kokkos $cece_kokkos and catchem $catchem_kokkos: one tree "
        "builds one Kokkos, the first model's; bring the two fetch scripts' "
        "tables into step"
    )
    fetched = (
        "kokkos fetched: cece ${cece_kokkos:-not fetched}, "
        "catchem ${catchem_kokkos:-not fetched}"
    )
    return [
        *lines,
        (
            'if [ -n "$cece_kokkos" ] && [ -n "$catchem_kokkos" ] && '
            '[ "$cece_kokkos" != "$catchem_kokkos" ]; then'
        ),
        f'  echo "{differ}" >&2; exit 1',
        "fi",
        f'echo "{fetched}"',
    ]


def stage_lines(
    stage: Stage,
    config: RunConfigView,
    section: ApplicationRunSection,
    checkout: Path,
    *,
    cece: Path,
    catchem: Path,
) -> list[str]:
    tree = _as_tree(section)
    if stage is not Stage.BUILD:
        raise ValueError(f"the {stage.value} stage is not the adapter's")
    build = checkout / tree.build_dirname
    log = build / "configure.log"
    order = ";".join(model.name for model in tree.order)
    # A compute node has no network, so anything the two fetch scripts did
    # not bring stops the configure at once. Both test stacks are off in the
    # project, so the compute-node build is the whole build: no finish.
    offline = tree.build_node is BuildNode.COMPUTE
    return cmake_stage(
        config,
        tree,
        module_dir=checkout,
        source=WM_TREE_CLI_CONVENTIONS.project_dir,
        build=build,
        cmake_args=[
            f"-DCECE_DIR={cece}",
            f"-DCATCHEM_DIR={catchem}",
            f"-DWM_TREE_ORDER={order}",
            *tree.cmake_args,
            disconnected_arg(offline=offline),
        ],
        targets=tree.targets,
        build_jobs=tree.build_jobs,
        # No gate of the adapter's own: which sources a model read is the
        # run config's premise (configure_gates), not this application's.
        gates=gate_lines(log, tree.configure_gates),
        default_probe="which cmake ${CC:-} ${CXX:-} ${FC:-}",
        prepare=[
            *_checkout_lines(WmTreeModel.CECE, cece),
            *_checkout_lines(WmTreeModel.CATCHEM, catchem),
            *kokkos_agreement_lines(cece, catchem),
        ],
    )
