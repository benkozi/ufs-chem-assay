"""CECE's side of `ufs-chem-assay run`: its run-config section and the
source and build stage bodies (clone with submodules, cmake against its
modulefiles or its container build script). Input data is the shared data
stage's business (the suites declare it; `ufs-chem-assay fetch` stages it),
so CECE adds no data lines."""

from __future__ import annotations

from pathlib import Path

from pydantic import ConfigDict, Field

from applications.base import (
    ApplicationRunSection,
    BuildNode,
    CMakeRunSection,
    RunConfigView,
    Stage,
    TestPlan,
)
from cli.stages import (
    OfflineBuild,
    cmake_finish_lines,
    cmake_stage,
    ctest_plan,
    disconnected_arg,
    fetch_deps_lines,
    gate_lines,
    q,
    source_lines,
)
from models.base import StrictModel
from platforms import Runtime


class CeceCliConventions(StrictModel):
    """The CMake options and configure lines the CECE adapter relies on."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    build_type: str = Field(
        "CMAKE_BUILD_TYPE",
        description=(
            "The CMake variable naming the build type CECE's unit tests are built and "
            "run against"
        ),
    )
    esmf: str = Field(
        "ENABLE_ESMF",
        description="CECE's CMake option that turns ESMF on",
    )
    esmf_gate: str = Field(
        "CECE dependency ESMF: system",
        description=(
            "The configure line saying CECE took ESMF from the environment (`system "
            "<version>`, not `FetchContent (...)`); ufs-chem-coupling-protos holds "
            "CECE to it too"
        ),
    )
    testing: str = Field(
        "-DCECE_BUILD_TESTING",
        description=(
            "CECE's CMake option for its test stack; GTest and RapidCheck are fetched "
            "at configure time when it is on"
        ),
    )
    fetch_script: str = Field(
        "scripts/fetch_deps.sh",
        description="CECE's own fetch_deps script, checkout-relative",
    )
    fetched_sources_gate: str = Field(
        "CECE dependency fetched sources:",
        description=(
            "The configure line saying CECE read what fetch_deps fetched "
            "(<checkout>/deps/cece-deps.cmake)"
        ),
    )

    @property
    def debug(self) -> str:
        """The CMake argument for a Debug build"""
        return f"-D{self.build_type}=Debug"

    @property
    def esmf_on(self) -> str:
        """The CMake argument that turns ESMF on"""
        return f"-D{self.esmf}=ON"


CECE_CLI_CONVENTIONS = CeceCliConventions()


class CeceRunSection(CMakeRunSection):
    cmake_args: list[str] = Field(
        default_factory=lambda: ["-DCMAKE_BUILD_TYPE=Release"],
        description="Extra cmake configure arguments (native build only)",
    )
    targets: list[str] = Field(
        default_factory=lambda: ["cece_standalone_driver"],
        description=(
            "CMake targets to build; `all` also builds CECE's test stack, which "
            "tests.enabled requires and the test stage runs"
        ),
    )

    fetch_deps: bool = Field(
        default=False,
        description=(
            "true: the source stage runs CECE's scripts/fetch_deps.sh, which "
            "fetches the sources of the dependencies CECE would download at "
            "configure time (Kokkos, kokkos-kernels, ArborX) into <checkout>/deps; "
            "the build passes nothing for them (CECE's CMake reads its deps/ by "
            "itself), requires the configure line that says it did, and "
            "configures a compute-node build fully disconnected. For a module "
            "environment that lacks those packages; native builds only"
        ),
    )

    def runtime_problems(self, runtime: Runtime) -> list[str]:
        """The rules of fetch_deps and of CECE's own tests. Under docker the
        container build script owns the configure, so the flags are not this
        section's to require there, and there is nothing to fetch for; the
        test stack is part of `all` everywhere."""
        problems: list[str] = []
        if self.fetch_deps and runtime is Runtime.DOCKER:
            problems.append(
                "fetch_deps is for a native build against a module environment "
                "that lacks CECE's dependencies; the docker runtime builds in "
                "CECE's own image, which has them"
            )
        if not self.tests.enabled:
            return problems
        # As CMake reads the arguments: the last definition of each.
        missing = [
            flag
            for flag, met in (
                (
                    CECE_CLI_CONVENTIONS.debug,
                    self.cmake_value(CECE_CLI_CONVENTIONS.build_type) == "Debug",
                ),
                (
                    CECE_CLI_CONVENTIONS.esmf_on,
                    self.cmake_on(CECE_CLI_CONVENTIONS.esmf),
                ),
            )
            if not met
        ]
        if missing and runtime is not Runtime.DOCKER:
            problems.append(
                f"tests.enabled requires {CECE_CLI_CONVENTIONS.debug} and {CECE_CLI_CONVENTIONS.esmf_on} in cmake_args "
                f"(missing: {', '.join(missing)}): CECE's unit tests are built and "
                "run against a Debug build with ESMF; other builds keep tests off"
            )
        if "all" not in self.targets:
            problems.append(
                "tests.enabled requires `all` among targets: CECE's test stack is "
                "part of it"
            )
        return problems


def _as_cece(section: ApplicationRunSection) -> CeceRunSection:
    assert isinstance(section, CeceRunSection), type(section)
    return section


def _gates(log: Path, section: CeceRunSection) -> list[str]:
    return [
        # Configure-log gates: the toolchain must come from the modules.
        f'grep -q "Found MPI" {q(log)} || {{ echo "configure did not find MPI" >&2; exit 1; }}',
        f'grep -qi "netcdf" {q(log)} || {{ echo "configure did not mention netCDF" >&2; exit 1; }}',
        # With ESMF on, it must be the environment's, never a fetched one.
        *gate_lines(
            log,
            [CECE_CLI_CONVENTIONS.esmf_gate]
            if section.cmake_on(CECE_CLI_CONVENTIONS.esmf)
            else [],
        ),
        *gate_lines(
            log,
            [CECE_CLI_CONVENTIONS.fetched_sources_gate] if section.fetch_deps else [],
        ),
        # The run config's gates: what this module environment claims to supply.
        *gate_lines(log, section.configure_gates),
    ]


def _offline(section: CeceRunSection) -> OfflineBuild:
    online = [disconnected_arg(offline=False)] if section.fetch_deps else []
    offline = [disconnected_arg(offline=True)] if section.fetch_deps else []
    # A compute node cannot fetch: the test stack is off for the probe
    # and back on for the login-node finish; the test stage never compiles.
    return OfflineBuild(
        args=[*section.cmake_args, f"{CECE_CLI_CONVENTIONS.testing}=OFF", *offline],
        note=(
            f"compute-node configure with {CECE_CLI_CONVENTIONS.testing}=OFF: GTest and RapidCheck "
            "are fetched at configure time and a compute node has no network"
        ),
        finish_args=[
            *section.cmake_args,
            f"{CECE_CLI_CONVENTIONS.testing}=ON",
            *online,
        ],
        finish_note=(
            f"login-node finish with {CECE_CLI_CONVENTIONS.testing}=ON: the test stack, built "
            "into the same build directory"
        ),
    )


def _build(config: RunConfigView, checkout: Path, section: CeceRunSection) -> list[str]:
    clone = checkout
    targets = " ".join(f"--target {q(target)}" for target in section.targets)
    if config.runtime is Runtime.DOCKER:
        # CECE's own container build entrypoint owns configure + build in
        # cece/cece-dev; nothing to reinvent locally.
        return [
            (
                f"python3 {q(clone / 'scripts/build-and-test-container.py')} --no-test "
                f"{targets} --jobs {section.build_jobs}"
            )
        ]
    build = clone / section.build_dirname
    # fetch_deps: no argument names the sources; each configure is told
    # whether its node has a network, and must have read <checkout>/deps.
    online = [disconnected_arg(offline=False)] if section.fetch_deps else []
    return cmake_stage(
        config,
        section,
        module_dir=clone,
        source=clone,
        build=build,
        cmake_args=[*section.cmake_args, *online],
        targets=section.targets,
        build_jobs=section.build_jobs,
        gates=_gates(build / "configure.log", section),
        default_probe="which cmake ${CC:-} ${CXX:-} ${FC:-}",
        offline=_offline(section),
    )


def build_finish_lines(
    config: RunConfigView, section: ApplicationRunSection, checkout: Path
) -> list[str]:
    """Login-node finish for a compute-node CECE build with tests enabled."""
    cece = _as_cece(section)
    if (
        config.runtime is not Runtime.SLURM
        or cece.build_node is not BuildNode.COMPUTE
        or not cece.tests.enabled
    ):
        return []
    build = checkout / cece.build_dirname
    return cmake_finish_lines(
        config,
        cece,
        module_dir=checkout,
        source=checkout,
        build=build,
        targets=cece.targets,
        build_jobs=cece.build_jobs,
        gates=_gates(build / "configure-finish.log", cece),
        default_probe="which cmake ${CC:-} ${CXX:-} ${FC:-}",
        offline=_offline(cece),
    )


def test_plan(section: ApplicationRunSection, junit: str) -> TestPlan:
    """CECE's own tests: ctest over the build directory, from the checkout
    root (cli/stages.ctest_plan)."""
    return ctest_plan(section.tests, junit, section.build_dirname)


def stage_lines(
    stage: Stage, config: RunConfigView, section: ApplicationRunSection, checkout: Path
) -> list[str]:
    """The adapter passes its own checkout (config.checkout_dir(self)): this
    module never names the adapter, so the registry is not needed here."""
    cece = _as_cece(section)
    if stage is Stage.SOURCE:
        lines = source_lines(
            checkout,
            cece,
            recurse_submodules=True,
            extra_checks=[
                # An uninitialized submodule shows up much later as a confusing
                # configure error — fail fast instead.
                f"if [ ! -e {q(checkout / 'extern/helm/libs')} ]; then",
                f"  echo {q(f'extern/helm submodule not initialized in {checkout}')} >&2; exit 1",
                "fi",
            ],
        )
        fetch = (
            fetch_deps_lines(checkout, CECE_CLI_CONVENTIONS.fetch_script)
            if cece.fetch_deps
            else []
        )
        return [*lines, *fetch]
    if stage is Stage.BUILD:
        return _build(config, checkout, cece)
    if stage is Stage.DATA:
        # Nothing beyond the shared stage's fetch: CECE's inputs are declared
        # by its suites.
        return []
    raise ValueError(f"the {stage.value} stage is shared, not the adapter's")
