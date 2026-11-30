"""The coupling prototypes' side of `ufs-chem-assay run`: their run-config
section, the source and build stage bodies, and their tests.

The prototypes (CECE, an analytic MET and CATChem under one NUOPC driver)
link CECE and CATChem from build trees. Their repository builds both itself:
`superbuild/CMakeLists.txt` there is one CMake build of three external
projects, the two models from the submodules and then the prototypes against
those two trees, with the recipe of each model inside it. So the build stage
here is one configure and one build of that superbuild, and the two models
are always the commits the prototypes pin, built inside this checkout: never
the cece or catchem applications' builds.

What the tests would download is fetched in the source stage, because the
test job runs where there is no network: the Python environment (the tests
and the build call `uv run --no-sync`) and the FV3 fix files of the mock-data
fixtures. The tests are the repository's two suites in one job: its Python
suite (pytest) and its CTest tests, whose MPI runs each launch their own
ranks. Built and tested, never swept: no data stage, no pytest session."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field

from applications.base import (
    ApplicationRunSection,
    CMakeRunSection,
    RunConfigView,
    Stage,
    TestPlan,
)
from applications.catchem.cli import KOKKOS_GATE, system_yaml_cpp_lines
from applications.cece.cli import ESMF_GATE
from cli.stages import (
    HARNESS_VENV_OFF,
    cmake_stage,
    ctest_plan,
    gate_lines,
    q,
    source_lines,
)
from platforms import Runtime

_NAME = "ufs-chem-coupling-protos"
# The superbuild in the checkout, and the names of its three projects: each
# one's configure output is <build>/logs/<project>-configure.log.
_SUPERBUILD = "superbuild"
_PROJECTS = ("cece", "catchem", "protos")
# The two models: the name the prototypes' configure prints, the submodule,
# and the superbuild's project. The tree of each is <build>/<project>/build.
_MODELS = (("CECE", "extern/CECE", "cece"), ("CATChem", "extern/CATChem", "catchem"))
# The superbuild's two roots: inside its own build directory, never elsewhere.
_ROOTS = ("CECE_ROOT", "CATCHEM_ROOT")
# What must exist once the submodules are initialized, nested ones included.
_SUBMODULE_FILES = (
    "extern/CECE/CMakeLists.txt",
    "extern/CECE/extern/helm/libs",
    "extern/CATChem/CMakeLists.txt",
)
# uv is installed per user; the prototypes' configure requires it, and their
# build and a third of their tests run Python through it.
_UV_ON_PATH = 'export PATH="$HOME/.local/bin:$PATH"'
# The mock-data fixtures of the CTest tests, by their own arguments: each
# downloads the fix files into its own <out>/fix unless they are there.
_FIXTURES = (
    "--resolution C48 --out data/C48",
    "--resolution C96 --out data/C96",
    "--resolution C48 --out data/C48_realistic --profile realistic --grid-factor 10",
    "--resolution C96 --out data/C96_realistic --profile realistic --grid-factor 5",
)
# The three real files the Python suite's one downloading fixture wants, by
# the names they have in the C48 fix set.
_PYTEST_FIXTURE_DIR = "data/fixtures/C48"
_PYTEST_FIXTURE_FILES = ("C48_mosaic.nc", "C48_grid.tile1.nc", "C48_grid_spec.tile1.nc")
# The Python suite's report, beside the CTest one (TestPlan.junit_parts).
_PYTEST_PART = "pytest"


class UfsChemCouplingProtosRunSection(CMakeRunSection):
    cmake_args: list[str] = Field(
        default_factory=lambda: ["-DCMAKE_BUILD_TYPE=RelWithDebInfo"],
        description=(
            "Arguments of the superbuild's configure, which forwards the build "
            "type, the compiler flags and the MPI launcher to CECE, CATChem and "
            "the prototypes; the recipe of each model is the superbuild's own"
        ),
    )
    targets: list[str] = Field(
        default_factory=lambda: ["all"],
        description=(
            "The superbuild's targets to build: `all`, or `cece`, `catchem`, "
            "`protos` (which builds the two models first)"
        ),
    )

    def runtime_problems(self, runtime: Runtime) -> list[str]:
        """No container build; the two model roots are the superbuild's own;
        the tests are the prototypes', so their target must be built."""
        problems: list[str] = []
        if runtime is Runtime.DOCKER:
            problems.append(
                "the coupling prototypes build natively against a module "
                "environment (the native or slurm runtime), not the docker "
                "runtime: the harness has no container build for them"
            )
        for root in _ROOTS:
            if self.cmake_value(root) is not None:
                problems.append(
                    f"-D{root} is not this section's to set: the superbuild "
                    "builds CECE and CATChem from the prototypes' submodules "
                    "inside its own build directory, and the prototypes link "
                    "those two trees and no other"
                )
        if self.tests.enabled and not {"all", "protos"} & set(self.targets):
            problems.append(
                "tests.enabled requires `all` or `protos` among targets: the "
                "tests are the prototypes' own"
            )
        return problems


def _as_protos(section: ApplicationRunSection) -> UfsChemCouplingProtosRunSection:
    assert isinstance(section, UfsChemCouplingProtosRunSection), type(section)
    return section


def _source(checkout: Path, section: UfsChemCouplingProtosRunSection) -> list[str]:
    guards: list[str] = []
    for path in _SUBMODULE_FILES:
        missing = f"{path}: submodule not initialized in {checkout}"
        guards += [
            f"if [ ! -e {q(checkout / path)} ]; then",
            f"  echo {q(missing)} >&2; exit 1",
            "fi",
        ]
    fixture_files = " ".join(f"data/C48/fix/{name}" for name in _PYTEST_FIXTURE_FILES)
    return [
        *source_lines(checkout, section, recurse_submodules=True, extra_checks=guards),
        # The commits of the two models this run builds, for the log.
        f"git -C {q(checkout)} submodule status --recursive",
        # Everything else the tests would download, here where there is a
        # network. Each step is skipped by its own tool when already done.
        # uv must not take the harness's venv for the active one.
        *HARNESS_VENV_OFF,
        _UV_ON_PATH,
        f"cd {q(checkout)}",
        "uv sync --frozen",
        *(
            f"uv run --no-sync python -m tools.make_mock_data {fixture} --fetch-only"
            for fixture in _FIXTURES
        ),
        f"mkdir -p {_PYTEST_FIXTURE_DIR}",
        f"cp -p {fixture_files} {_PYTEST_FIXTURE_DIR}/",
    ]


def _pins(checkout: Path) -> list[str]:
    """Each model's submodule checkout must be at the commit the prototypes'
    checkout records for it: the build is of what the prototypes pin, not of
    whatever a hand-moved checkout holds."""
    lines: list[str] = []
    for _, path, project in _MODELS:
        pin, at = f"pin_{project}", f"at_{project}"
        lines += [
            f'{pin}="$(git -C {q(checkout)} rev-parse HEAD:{path})"',
            f'{at}="$(git -C {q(checkout / path)} rev-parse HEAD)"',
            (
                f'if [ "${at}" = "${pin}" ]; then echo "{path} at its pin ${pin}"; '
                f'else echo "{path} is at ${at}; {_NAME} pins ${pin}: run git '
                'submodule update --init --recursive in the checkout" >&2; exit 1; fi'
            ),
        ]
    return lines


def _gates(build: Path, section: UfsChemCouplingProtosRunSection) -> list[str]:
    """What the three sub-configures must have said, checked after the build:
    they run inside it, so their logs do not exist before."""
    logs = {name: build / "logs" / f"{name}-configure.log" for name in _PROJECTS}
    together = build / "configure-projects.log"
    lines = [
        # Into the stage log too, as every other build's configure output is:
        # the superbuild shows a sub-configure's output only when it fails.
        f"cat {' '.join(q(log) for log in logs.values())} | tee {q(together)}",
        # The adapter's own: ESMF and Kokkos from the environment, never
        # fetched. Then the run config's: what this environment claims.
        *gate_lines(together, [ESMF_GATE, KOKKOS_GATE, *section.configure_gates]),
        # CATChem took an installed yaml-cpp, as its recipe asks.
        *system_yaml_cpp_lines(
            logs["catchem"], build / "catchem" / "build" / "CMakeCache.txt"
        ),
    ]
    # The prototypes linked the two trees this build made, and no other.
    for name, _, project in _MODELS:
        tree = f"{name} build tree: {build / project / 'build'} ("
        failed = f"the prototypes did not link {tree.removesuffix(' (')}"
        lines.append(
            f"grep -F {q(tree)} {q(logs['protos'])} || "
            f"{{ echo {q(failed)} >&2; exit 1; }}"
        )
    return lines


def _build(
    config: RunConfigView, checkout: Path, section: UfsChemCouplingProtosRunSection
) -> list[str]:
    build = checkout / section.build_dirname
    return [
        *_pins(checkout),
        *cmake_stage(
            config,
            section,
            module_dir=checkout,
            source=checkout / _SUPERBUILD,
            build=build,
            cmake_args=section.cmake_args,
            targets=section.targets,
            build_jobs=section.build_jobs,
            gates=[],
            default_probe="which cmake ${CC:-} ${CXX:-} ${FC:-}",
            prepare=[
                _UV_ON_PATH,
                # The venv's Python must not see the module environment's
                # packages (spack-stack's PYTHONPATH shadows the venv's numpy),
                # and no model root may come from the environment: the
                # prototypes' CMake defaults its roots from it.
                f"unset PYTHONPATH {' '.join(_ROOTS)} KOKKOS_ROOT",
            ],
            # Nothing is fetched: the models' test stacks and MUSICA are off in
            # the superbuild's recipe, and the source stage synced the venv. A
            # compute-node build is the whole build.
        ),
        *_gates(build, section),
    ]


def test_plan(section: ApplicationRunSection, junit: str) -> TestPlan:
    """The prototypes' two suites as one command: their Python suite, then
    ctest over the prototypes' tree inside the superbuild's build directory,
    with the section's labels, filter and parallelism. Both run whatever the
    first says; the status is the last one that failed. One simple command
    (`bash -c <script> <name> <junit>`), so it also works behind a launcher;
    pytest's report is the part `pytest` beside the one the stage asked for."""
    tree = f"{section.build_dirname}/protos"
    ctest = ctest_plan(section.tests, '"$1"', tree)
    script = "; ".join(
        [
            "rc=0",
            _UV_ON_PATH,
            "unset PYTHONPATH",  # as in the build: the venv's Python, alone
            (
                "uv run --no-sync pytest tools/tests --cov --cov-report=term "
                f'--junitxml="${{1%.xml}}.{_PYTEST_PART}.xml" || rc=$?'
            ),
            f"{ctest.command} || rc=$?",
            'exit "$rc"',
        ]
    )
    return TestPlan(
        requires=ctest.requires,
        command=f"bash -c {q(script)} assay-tests {junit}",
        junit_parts=[_PYTEST_PART],
    )


def stage_lines(
    stage: Stage, config: RunConfigView, section: ApplicationRunSection, checkout: Path
) -> list[str]:
    protos = _as_protos(section)
    if stage is Stage.SOURCE:
        return _source(checkout, protos)
    if stage is Stage.BUILD:
        return _build(config, checkout, protos)
    raise ValueError(f"the {stage.value} stage is shared, not the adapter's")
