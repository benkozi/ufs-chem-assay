"""CATChem's side of `ufs-chem-assay run`: its run-config section and the
source and build stage bodies (clone with submodules — MUSICA is one —
then cmake against a module environment), and its own tests (ctest).
CATChem is built and tested, never swept: no data stage, no pytest session."""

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


class CatchemCliConventions(StrictModel):
    """The CMake options and configure lines the CATChem adapter relies on."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    build_type: str = Field(
        "CMAKE_BUILD_TYPE",
        description=(
            "The CMake variable naming the build type CATChem's unit tests are built "
            "and run against"
        ),
    )
    kokkos: str = Field(
        "CATCHEM_ENABLE_KOKKOS",
        description="CATChem's CMake option that turns Kokkos on",
    )
    kokkos_gate: str = Field(
        "Using system Kokkos",
        description=(
            "The configure line saying CATChem found the module environment's Kokkos "
            "(required with Kokkos on; ufs-chem-coupling-protos holds CATChem to it "
            "too)"
        ),
    )
    fetch_script: str = Field(
        "util/fetch_deps.sh",
        description="CATChem's own fetch_deps script, checkout-relative",
    )
    fetched_sources_gate: str = Field(
        "Using fetched dependency sources",
        description=(
            "The configure line saying CATChem read what fetch_deps fetched "
            "(<checkout>/deps/catchem-deps.cmake)"
        ),
    )
    kokkos_fetched_gate: str = Field(
        "fetching and building Kokkos",
        description=(
            "The configure line saying CATChem builds Kokkos from source: required "
            "with fetch_deps, whose premise is an environment without Kokkos"
        ),
    )
    musica: str = Field(
        "-DCATCHEM_BUILD_MUSICA",
        description=(
            "CATChem's CMake option for a MUSICA build, which fetches its own "
            "dependencies (micm, tuv-x, MechanismConfiguration) at configure time: a "
            "login-node build"
        ),
    )
    musica_submodule: str = Field(
        "src/external/musica/CMakeLists.txt",
        description="A file that exists once the MUSICA submodule is initialized",
    )
    system_yaml_cpp: str = Field(
        "-DCATCHEM_USE_SYSTEM_YAML_CPP",
        description=(
            "CATChem's CMake option to take an installed yaml-cpp in its NUOPC build "
            "instead of its vendored, namespaced copy"
        ),
    )
    yaml_cpp_fallback: str = Field(
        "yaml-cpp not found on system, using internal version",
        description=(
            "The one status line CATChem prints when it falls back to its vendored "
            "yaml-cpp (it prints nothing when it finds one)"
        ),
    )

    @property
    def debug(self) -> str:
        """The CMake argument for a Debug build"""
        return f"-D{self.build_type}=Debug"

    @property
    def kokkos_on(self) -> str:
        """The CMake argument that turns Kokkos on"""
        return f"-D{self.kokkos}=ON"


CATCHEM_CLI_CONVENTIONS = CatchemCliConventions()


class CatchemRunSection(CMakeRunSection):
    cmake_args: list[str] = Field(
        default_factory=lambda: [
            CATCHEM_CLI_CONVENTIONS.debug,
            CATCHEM_CLI_CONVENTIONS.kokkos_on,
            f"{CATCHEM_CLI_CONVENTIONS.musica}=ON",
            "-DCATCHEM_BUILD_NUOPC=ON",
        ],
        description=(
            "cmake configure arguments: by default a Debug build (what the unit "
            "tests need) with Kokkos, MUSICA and NUOPC on"
        ),
    )
    targets: list[str] = Field(
        default_factory=lambda: ["all"],
        description="CMake targets to build; `all` includes CATChem's test stack",
    )

    fetch_deps: bool = Field(
        default=False,
        description=(
            "true: the source stage runs CATChem's util/fetch_deps.sh, which "
            "fetches the sources CATChem would download at configure time "
            "(Kokkos, and MUSICA's MechanismConfiguration, micm, miam and "
            "TUV-x) into <checkout>/deps; the build passes nothing for them "
            "(CATChem's CMake reads its deps/ by itself), requires the configure "
            "lines that say it did and that Kokkos was built from source, and "
            "configures a compute-node build fully disconnected, which is what "
            "lets a MUSICA build run there. For a module environment without "
            "Kokkos"
        ),
    )

    def runtime_problems(self, runtime: Runtime) -> list[str]:
        """CATChem's rules: no container build; Kokkos always on; MUSICA,
        which fetches at configure time, on the login node only unless its
        sources were fetched before (fetch_deps); and its own tests need a
        Debug build with the test stack (part of `all`)."""
        problems: list[str] = []
        if runtime is Runtime.DOCKER:
            problems.append(
                "CATChem builds natively against a module environment (the native "
                "or slurm runtime), not the docker runtime: there is no container "
                "build for it"
            )
        if not self.cmake_on(CATCHEM_CLI_CONVENTIONS.kokkos):
            kokkos = (
                "with fetch_deps it is built from the fetched source"
                if self.fetch_deps
                else "the harness builds it against the environment's Kokkos"
            )
            problems.append(
                f"every CATChem build needs {CATCHEM_CLI_CONVENTIONS.kokkos_on} in cmake_args: {kokkos} "
                "(and MUSICA requires it)"
            )
        musica = self.cmake_on(CATCHEM_CLI_CONVENTIONS.musica.removeprefix("-D"))
        if musica and self.build_node is BuildNode.COMPUTE and not self.fetch_deps:
            problems.append(
                f"{CATCHEM_CLI_CONVENTIONS.musica}=ON needs the network at configure time: build it on "
                "the login node (build_node: login), or turn MUSICA off for a "
                "compute-node build"
            )
        if (
            self.tests.enabled
            and self.cmake_value(CATCHEM_CLI_CONVENTIONS.build_type) != "Debug"
        ):
            problems.append(
                f"tests.enabled requires {CATCHEM_CLI_CONVENTIONS.debug} in cmake_args (missing: {CATCHEM_CLI_CONVENTIONS.debug}): "
                "CATChem's unit tests are built and run against a Debug build"
            )
        if self.tests.enabled and "all" not in self.targets:
            problems.append(
                "tests.enabled requires `all` among targets: CATChem's test stack "
                "is part of it"
            )
        return problems


def _as_catchem(section: ApplicationRunSection) -> CatchemRunSection:
    assert isinstance(section, CatchemRunSection), type(section)
    return section


def system_yaml_cpp_lines(log: Path, cache: Path) -> list[str]:
    """After a configure with the system yaml-cpp asked for: the fallback to
    the vendored copy must not have happened, and the cache must name the
    install found (printed, so the log says which)."""
    fallback = f"configure fell back to CATChem's vendored yaml-cpp ({CATCHEM_CLI_CONVENTIONS.yaml_cpp_fallback})"
    missing = "configure found no system yaml-cpp (yaml-cpp_DIR in CMakeCache.txt)"
    entry = "'^yaml-cpp_DIR:[A-Z]+='"
    return [
        f"if grep -q {q(CATCHEM_CLI_CONVENTIONS.yaml_cpp_fallback)} {q(log)}; then echo {q(fallback)} >&2; exit 1; fi",
        (
            f"grep -Eq {entry} {q(cache)} && ! grep -Eq '^yaml-cpp_DIR:[A-Z]+=.*-NOTFOUND$' "
            f"{q(cache)} || {{ echo {q(missing)} >&2; exit 1; }}"
        ),
        f"grep -E '^yaml-cpp_DIR:' {q(cache)}",
    ]


def _build(
    config: RunConfigView, checkout: Path, section: CatchemRunSection
) -> list[str]:
    build = checkout / section.build_dirname
    log = build / "configure.log"
    system_yaml_cpp = section.cmake_on(
        CATCHEM_CLI_CONVENTIONS.system_yaml_cpp.removeprefix("-D")
    )
    if section.fetch_deps:
        # No argument names the sources. The configure is told whether its
        # node has a network: on a compute node a source the script did not
        # bring stops it at once. The configure must have read
        # <checkout>/deps, and Kokkos must have come from there: where the
        # environment has one, the key is out of date and the gate says so.
        compute = section.build_node is BuildNode.COMPUTE
        fetch_args = [disconnected_arg(offline=compute)]
        kokkos_gates = [
            CATCHEM_CLI_CONVENTIONS.fetched_sources_gate,
            CATCHEM_CLI_CONVENTIONS.kokkos_fetched_gate,
        ]
    else:
        # With Kokkos on, it must be the environment's, never a fetched one.
        fetch_args = []
        kokkos_gates = [CATCHEM_CLI_CONVENTIONS.kokkos_gate]
    return cmake_stage(
        config,
        section,
        module_dir=checkout,
        source=checkout,
        build=build,
        cmake_args=[*section.cmake_args, *fetch_args],
        targets=section.targets,
        build_jobs=section.build_jobs,
        gates=[
            *gate_lines(log, kokkos_gates),
            # The run config's gates: what this module environment claims to supply.
            *gate_lines(log, section.configure_gates),
            *(
                system_yaml_cpp_lines(log, build / "CMakeCache.txt")
                if system_yaml_cpp
                else []
            ),
        ],
        default_probe="which cmake ${CC:-} ${CXX:-} ${FC:-}",
        # Nothing is fetched once MUSICA is off, or once fetch_deps has put
        # its sources on disk (a MUSICA build is refused on a compute node
        # otherwise), so a compute-node build is the whole build, its test
        # stack included: no login-node finish.
    )


def test_plan(section: ApplicationRunSection, junit: str) -> TestPlan:
    """CATChem's own tests: ctest over the build directory. Every test is
    single-rank; the job's cores are for its OpenMP Kokkos tests."""
    return ctest_plan(section.tests, junit, section.build_dirname)


def stage_lines(
    stage: Stage, config: RunConfigView, section: ApplicationRunSection, checkout: Path
) -> list[str]:
    catchem = _as_catchem(section)
    if stage is Stage.SOURCE:
        lines = source_lines(
            checkout,
            catchem,
            recurse_submodules=True,
            extra_checks=[
                # An uninitialized submodule shows up much later as a confusing
                # configure error — fail fast instead.
                f"if [ ! -e {q(checkout / CATCHEM_CLI_CONVENTIONS.musica_submodule)} ]; then",
                f"  echo {q(f'musica submodule not initialized in {checkout}')} >&2; exit 1",
                "fi",
            ],
        )
        fetch = (
            fetch_deps_lines(checkout, CATCHEM_CLI_CONVENTIONS.fetch_script)
            if catchem.fetch_deps
            else []
        )
        return [*lines, *fetch]
    if stage is Stage.BUILD:
        return _build(config, checkout, catchem)
    raise ValueError(f"the {stage.value} stage is shared, not the adapter's")
