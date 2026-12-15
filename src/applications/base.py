"""The Application adapter: everything the shared harness needs from "the
application under test", as one abstract base class plus the generic base
models the shared code types on.

An adapter is one registry entry (applications/registry.py). Each of its
methods exists because the shared code used to contain application-specific
logic at that point; the shared modules (enumeration, session, runtimes,
stats, plots, comparison, reporting) import only this module, never an
adapter. Adapters import the shared modules freely, so this module imports
them for typing only — and never a `cli` module: the stage enum and the
view of the run config that an adapter may read are declared here, so the
`cli` package depends on this module and not the other way round.
"""

from __future__ import annotations

import os
import re
from abc import ABC, abstractmethod
from collections.abc import Callable
from enum import StrEnum, unique
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Annotated, ClassVar, Protocol, Self

from pydantic import (
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationError,
    ValidationInfo,
    field_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from models.base import StrictModel
from platforms import ModuleInit, Runtime
from settings import SETTINGS_CONVENTIONS, parse_env_pairs


class ApplicationBaseConventions(StrictModel):
    """What an application's names and sections may hold."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    repository_name_pattern: re.Pattern[str] = Field(
        re.compile(r"[A-Za-z0-9._-]+"),
        description="What a repository's name may be made of: it names a directory.",
    )
    toolchain_keys: tuple[str, ...] = Field(
        ("modulefile", "modulepath", "module_env", "toolchain_tools"),
        description=(
            "The keys of an application section that a toolchain owns: under a "
            "toolchains: map they may not be set on the section itself."
        ),
    )
    junit_part_pattern: re.Pattern[str] = Field(
        re.compile(r"[a-z0-9][a-z0-9-]*"),
        description=(
            "A further junit report's name, between the report's stem and .xml."
        ),
    )
    build_name_pattern: re.Pattern[str] = Field(
        re.compile(r"^[a-z0-9][a-z0-9-]*$"),
        description=(
            "A build variant's name: it names a directory (build-<name>) and a script."
        ),
    )
    commit_id_pattern: re.Pattern[str] = Field(
        re.compile(r"[0-9a-fA-F]{40}"),
        description=(
            "A commit id written in full (SHA-1); see ApplicationRunSection.commit."
        ),
    )
    cmake_on: frozenset[str] = Field(
        frozenset({"ON", "TRUE", "YES", "Y", "1"}),
        description=(
            "The spellings CMake reads as a true boolean (upper-cased before the "
            "lookup)"
        ),
    )


APPLICATION_BASE_CONVENTIONS = ApplicationBaseConventions()


if TYPE_CHECKING:
    import combos
    from models.suite_config import SuiteConfig


@unique
class Stage(StrEnum):
    """The stages of `ufs-chem-assay run`, in execution order. Declared
    here rather than in cli/stages.py because the adapter interface
    (stage_lines) names it and this module imports nothing from cli."""

    SOURCE = "source"  # clone / update the application checkout
    BUILD = "build"  # configure + build the driver (and, when asked, the tests)
    TEST = "test"  # the application's own test suite, against that build
    DATA = "data"  # input data (the application's) + cartopy cache
    HARNESS = "harness"  # the pytest session, on this node; driver calls per runtime
    RESUME = "resume"  # (harness.submit_only) the session's second half: wait, evaluate


class NoDriverSuite(ValueError):
    """An application that is cloned, built and tested but never swept was
    asked for something only a driver sweep has: a suite, a configuration,
    a combination's expectations."""


def _listed(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


@unique
class BuildNode(StrEnum):
    """Where an application's configure and build run (slurm runtime)."""

    LOGIN = "login"  # where the CLI runs: network access, so fetches work
    COMPUTE = "compute"  # via sbatch: the offline compile probe


def _as_exports(value: object, key: str) -> object:
    """A run-config mapping rendered as `export NAME=value` lines: the names
    must be shell identifiers, and a YAML number (kokkos_ver: 4.5,
    OMP_NUM_THREADS: 8) is as good a value as a string."""
    if not isinstance(value, dict):
        return value
    exports: dict[object, object] = {}
    for name, item in value.items():
        if not isinstance(
            name, str
        ) or not SETTINGS_CONVENTIONS.shell_name_pattern.fullmatch(name):
            raise ValueError(
                f"{key}: {name!r} is not a shell variable name "
                "(letters, digits and underscores, not starting with a digit)"
            )
        is_number = isinstance(item, int | float) and not isinstance(item, bool)
        exports[name] = str(item) if is_number else item
    return exports


class RunConfigView(Protocol):
    """What an adapter may read of the run config (cli/run_config.py's
    RunConfig satisfies it): the effective runtime and its own checkout."""

    @property
    def runtime(self) -> Runtime:
        """The effective runtime: the harness override, else the platform's."""

    @property
    def module_init(self) -> ModuleInit:
        """How the platform clears its module environment before a
        modulefile is loaded (purge, or reset where purge strips the
        machine's own compiler environment)."""

    def checkout_dir(self, app: Application) -> Path:
        """The application's checkout: its section's clone_dir, else
        <root_dir>[/<toolchain>]/<the adapter's checkout_dirname>."""

    def mpi_configure_args(self) -> list[str]:
        """Configure arguments that bake the toolchain's MPI launcher into a
        CMake build, as shell words already quoted (one of them resolves a
        path where the configure runs); none without a toolchain or with
        FindMPI's own default."""


class ApplicationSettings(BaseSettings):
    """An application's environment-derived settings: its checkout, image,
    driver, and module environment, under the adapter's own prefix (the
    subclass sets env_prefix and the defaults; nothing else). Frozen,
    .env-aware, and tolerant of the other prefixes' keys in the same .env
    file."""

    model_config = SettingsConfigDict(frozen=True, env_file=".env", extra="ignore")

    env_prefix: ClassVar[str] = ""  # the subclass's namespace ("CECE_")
    container_workdir: ClassVar[PurePosixPath] = PurePosixPath("/work")

    root_dir: Path | None = Field(
        None,
        description=(
            "Host path of the application checkout (mounted at the adapter's "
            "container_workdir under docker); required to execute the driver. "
            "Unset means not configured — never a guessed path."
        ),
    )
    docker_image: str = Field(
        description="Container image the docker runtime runs the driver in"
    )
    driver_path: str = Field(
        description="Driver executable, relative to the checkout root"
    )
    modulefile: str | None = Field(
        None,
        description=(
            "Modulefile each rendered job script loads before the driver (slurm "
            "runtime), found through modulepath; recorded in run.yaml"
        ),
    )
    # NoDecode: pydantic-settings would otherwise JSON-decode the env value
    # for a complex type; the validator splits on os.pathsep instead.
    modulepath: Annotated[list[Path], NoDecode] = Field(
        default_factory=list,
        description=(
            "Directories each job script `module use`s before loading the "
            "modulefile, in order, os.pathsep-separated in the environment; "
            "empty means <checkout>/modulefiles"
        ),
    )
    module_env: str = Field(
        default="",
        description=(
            "NAME=VALUE pairs, whitespace-separated, exported in each job script "
            "before `module load` — what the modulefile reads (version pins such "
            "as 'kokkos_ver=4.5.01', an environment root)"
        ),
    )

    @field_validator("modulepath", mode="before")
    @classmethod
    def _split_modulepath(cls, value: object) -> object:
        if isinstance(value, str):
            return [Path(part) for part in value.split(os.pathsep) if part]
        return value

    @property
    def module_env_pairs(self) -> dict[str, str]:
        """module_env as a mapping, in the order written; ValueError naming
        the variable for an entry that is not NAME=VALUE."""
        return parse_env_pairs(self.module_env, variable=f"{self.env_prefix}MODULE_ENV")

    def resolved_modulepath(self) -> list[Path]:
        """The directories a job script `module use`s: modulepath as given,
        else the checkout's own modulefiles (none without a checkout)."""
        if self.modulepath:
            return list(self.modulepath)
        return [] if self.root_dir is None else [self.root_dir / "modulefiles"]

    def build_type(self, build_dirname: str = "build") -> str | None:
        """CMAKE_BUILD_TYPE of the checkout's build directory
        (<root_dir>/<build_dirname>/CMakeCache.txt: build, or
        build-<variant>), for run.yaml and the benchmark rows. None without
        a checkout, without a cache (not a CMake build, or not built yet),
        or when the cache leaves it empty."""
        if self.root_dir is None:
            return None
        cache = self.root_dir / build_dirname / "CMakeCache.txt"
        if not cache.is_file():
            return None
        match = re.search(
            r"^CMAKE_BUILD_TYPE:[A-Z]+=(.*)$",
            cache.read_text(errors="replace"),
            re.MULTILINE,
        )
        return (match.group(1).strip() or None) if match else None

    def commit_sha(self) -> str | None:
        """HEAD commit SHA of the application checkout, for run.yaml.

        None when no checkout is configured (root_dir unset). A session
        always runs against a checked-out application, so a configured root
        whose SHA cannot be determined (not a git repository, no commits,
        git missing or failing) is a fatal misconfiguration: ValueError,
        converted to a usage error at sessionstart before any work runs."""
        import subprocess  # local: keeps the module import-light

        if self.root_dir is None:
            return None
        try:
            completed = subprocess.run(
                ["git", "-C", str(self.root_dir), "rev-parse", "HEAD"],
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError(
                f"cannot determine the application commit for {self.root_dir}: {exc}"
            ) from exc
        sha = completed.stdout.strip()
        if completed.returncode != 0 or not sha:
            detail = completed.stderr.strip() or "git produced no output"
            raise ValueError(
                f"cannot determine the application commit for {self.root_dir}: git "
                f"rev-parse HEAD failed ({detail}); the application root must be a "
                "git checkout"
            )
        return sha


class DriverConfig(StrictModel, ABC):
    """The driver's configuration file as a strict pydantic model. Every
    generated config is built as an instance and written only via to_yaml,
    so the driver never receives anything that did not pass validation."""

    @classmethod
    @abstractmethod
    def from_yaml(cls, path: Path) -> Self:
        """Parse and validate the driver's YAML at path."""

    @abstractmethod
    def to_yaml(self, path: Path) -> None:
        """Write the validated config as the driver's YAML at path."""


class SweepBase(StrictModel):
    """Base of every application's sweep schema; the empty sweep — the base
    config as the single combination — is what the base class alone means."""


class SweepSelectorBase(StrictModel):
    """Base of every application's baseline sweep-selector schema."""


@unique
class MpiLauncher(StrEnum):
    """What launches the ranks of an application's MPI tests."""

    MPIEXEC = "mpiexec"  # the MPI's own launcher (CMake FindMPI's default)
    SRUN = "srun"  # Slurm: every MPI test is its own job step


class ModulefilesRepo(StrictModel):
    """Where a toolchain's modulefile is fetched from
    (`toolchains.<name>.modulefiles_repo:`): one directory of a repository
    that is the authority on the environment — the weather model's own
    modulefiles — checked out sparsely under <root_dir>/<toolchain>/<the
    repository's name> and brought to `ref` by every source stage."""

    git_url: str = Field(
        description=(
            "The repository that holds the modulefiles; its last path segment, "
            "without .git, names the checkout. An existing checkout follows a "
            "changed value (a fork has the same name): every source stage sets "
            "the checkout's remote to it before fetching"
        )
    )
    ref: str = Field(
        description=(
            "A branch, a tag or a full commit id. Every source stage fetches it "
            "again and checks it out, so a branch is followed: the environment "
            "is the one the repository names today"
        )
    )
    subdir: Path = Field(
        default=Path("modulefiles"),
        description=(
            "The directory of the repository that holds the toolchain's "
            "modulefile as <modulefile>.lua, relative to its root; the only "
            "directory checked out, and the last one `module use`d"
        ),
    )

    @field_validator("git_url")
    @classmethod
    def _url_names_a_repository(cls, value: str) -> str:
        name = _repository_name(value)
        if not APPLICATION_BASE_CONVENTIONS.repository_name_pattern.fullmatch(
            name
        ) or name in {".", ".."}:
            raise ValueError(
                f"git_url: {value!r} does not end in a repository name (the "
                "checkout is named after it)"
            )
        return value

    @field_validator("subdir")
    @classmethod
    def _subdir_is_inside_the_repository(cls, value: Path) -> Path:
        if value.is_absolute() or ".." in value.parts or not value.parts:
            raise ValueError(
                f"subdir: {str(value)!r} is not a directory inside the "
                "repository (a relative path without '..')"
            )
        return value

    @property
    def name(self) -> str:
        """The repository's name: the directory its checkout is cloned to."""
        return _repository_name(self.git_url)


def _repository_name(url: str) -> str:
    """The last segment of a git URL (scp-like ones included), without .git."""
    return re.split(r"[/:]", url.rstrip("/"))[-1].removesuffix(".git")


class ToolchainSection(StrictModel):
    """One compiler suite of a run config (`toolchains.<name>:`): everything
    that must change together when the compiler does — the module
    environment, the configure flags, the MPI launcher, the tests'
    environment — so no application can pair one suite's modulefile with
    another's flags. `--toolchain NAME` selects it; it is overlaid on every
    application section and names a path segment of its own."""

    modulefile: str = Field(description="The module every application loads")
    modulepath: list[Path] = Field(
        default_factory=list,
        description=(
            "Directories `module use`d before the load, as for an application "
            "section: relative entries are under the harness checkout "
            "(`modulefiles`), absolute ones are used as written (the "
            "environment's modules/Core)"
        ),
    )
    modulefiles_repo: ModulefilesRepo | None = Field(
        default=None,
        description=(
            "A repository the modulefile is fetched from, unchanged: every "
            "source stage brings a sparse checkout of its subdir to its ref, "
            "and that directory is `module use`d after modulepath's, so its "
            "file wins over one of the same name there. null: the modulefile "
            "is in a modulepath directory"
        ),
    )
    module_env: dict[str, str] = Field(
        default_factory=dict,
        description="Variables exported before `module load` (version pins)",
    )
    toolchain_tools: list[str] = Field(
        default_factory=list,
        description="Commands the build stage locates with `which` after the load",
    )
    cmake_args: list[str] = Field(
        default_factory=list,
        description=(
            "Configure arguments appended to every CMake application's own "
            "(a compiler-specific flag such as -DCMAKE_CXX_FLAGS=-fp-model=precise)"
        ),
    )
    mpi_launcher: MpiLauncher = Field(
        default=MpiLauncher.MPIEXEC,
        description=(
            "What launches the MPI tests' ranks: mpiexec (FindMPI's default, "
            "forking inside the allocation) or srun (baked into every CMake "
            "configure as MPIEXEC_EXECUTABLE, so each MPI test is a Slurm step)"
        ),
    )
    mpiexec_preflags: str | None = Field(
        default=None,
        description=(
            "mpi_launcher: srun only: flags placed before the rank count "
            "(MPIEXEC_PREFLAGS), e.g. --mpi=pmi2"
        ),
    )
    tests_env: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Variables merged into every application's tests.env (the "
            "toolchain's value wins): what this MPI needs to launch tests"
        ),
    )
    configure_gates: list[str] = Field(
        default_factory=list,
        description=(
            "Configure-log patterns added to every application's own: what "
            "this environment claims to supply"
        ),
    )

    @field_validator("module_env", "tests_env", mode="before")
    @classmethod
    def _maps_are_exports(cls, value: object, info: ValidationInfo) -> object:
        return _as_exports(value, str(info.field_name))


class TestsSection(StrictModel):
    """An application's own test suite (`applications.<name>.tests:`): what
    the application's developers run — ctest for a CMake project — as
    opposed to the driver sweeps the harness's pytest sessions run."""

    __test__: ClassVar[bool] = False  # a model, not a pytest class

    enabled: bool = Field(
        default=False,
        description=(
            "true: the build stage builds the application's test stack (after a "
            "compute-node build, in a login-node finish) and the test stage runs "
            "it; false: the driver alone is built and there is no test stage"
        ),
    )
    labels: str | None = Field(
        default=None,
        description=(
            "Run only the tests with a label matching this regex (ctest -L), "
            "e.g. '^(ci|c96)$'; null: every label, and tests without one"
        ),
    )
    filter: str | None = Field(
        default=None,
        description="Run only the tests matching this regex (ctest -R); null: all",
    )
    parallel: int | None = Field(
        default=None,
        gt=0,
        description="Tests run at once (ctest -j); null: one at a time",
    )
    ntasks: int = Field(
        default=1,
        gt=0,
        description=(
            "slurm runtime: the test job's task count (sbatch -n) — the largest "
            "MPI rank count any test asks for"
        ),
    )
    cpus: int = Field(
        default=8,
        gt=0,
        description="slurm runtime: the test job's cores per task (sbatch -c)",
    )
    minutes: int = Field(
        default=5,
        gt=0,
        description="slurm runtime: the test job's time limit, in minutes",
    )
    env: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Variables exported before the tests run (inside the job under slurm), "
            "e.g. an MPI bootstrap hint; numbers are exported as strings"
        ),
    )

    capture: list[str] = Field(
        default_factory=list,
        description=(
            "Regular expressions searched for in every test's captured output "
            "when the run is evaluated: the matching lines are kept in the test "
            "ledger and shown by `report` under the run. For a value a test "
            "prints about what it measured, e.g. 'log_check: below': a passing "
            "test's output is otherwise only in its junit record"
        ),
    )

    @field_validator("env", mode="before")
    @classmethod
    def _env_as_exports(cls, value: object) -> object:
        return _as_exports(value, "tests.env")

    @field_validator("capture")
    @classmethod
    def _capture_patterns_compile(cls, value: list[str]) -> list[str]:
        for pattern in value:
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(
                    f"tests.capture: {pattern!r} is not a regular expression ({exc})"
                ) from exc
        return value


class TestPlan(StrictModel):
    """What the test stage launches for one application: the adapter's
    knowledge of its own test suite; where and how it is launched (a Slurm
    job, the image, a launcher prefix) is the shared stage's."""

    __test__: ClassVar[bool] = False  # a model, not a pytest class

    requires: str = Field(
        description=(
            "A file, relative to the checkout, that exists only when the test "
            "stack was built (build/CTestTestfile.cmake): the stage's guard — "
            "the test stage never compiles"
        )
    )
    command: str = Field(
        description=(
            "The shell command that runs the suite from the checkout root and "
            "writes its junit report where the stage asked"
        )
    )
    passed_marker: str | None = Field(
        default=None,
        description=(
            "For a test command that writes no junit report (one executable, one "
            "verdict): the text in its output that means it passed — the run then "
            "counts as one test, passed when the output holds it"
        ),
    )
    junit_parts: list[str] = Field(
        default_factory=list,
        description=(
            "For a test command that runs more than one test runner: the names of "
            "the further junit reports it writes beside the one the stage asked "
            "for, each <that report's stem>.<part>.xml (tests-<job>.pytest.xml "
            "for the part `pytest`). The run's counts are the sum over all of "
            "them, and a declared report that is missing leaves the run without "
            "counts"
        ),
    )
    self_scheduled: bool = Field(
        default=False,
        description=(
            "true: the test command runs on the login node and submits/waits on "
            "its own Slurm jobs (e.g. ufs-weather-model's tests/rt.sh), so the "
            "test stage renders a local script rather than an sbatch job even "
            "under the slurm runtime"
        ),
    )

    @field_validator("junit_parts")
    @classmethod
    def _parts_are_file_name_words(cls, value: list[str]) -> list[str]:
        for part in value:
            if not APPLICATION_BASE_CONVENTIONS.junit_part_pattern.fullmatch(part):
                raise ValueError(
                    f"junit_parts: {part!r} is not a part name (lower-case "
                    "letters, digits and dashes: it names a file)"
                )
        if len(set(value)) != len(value):
            raise ValueError(f"junit_parts: {value} names a part twice")
        return value


class BuildOverlay(StrictModel):
    """One build variant of an application (`applications.<name>.builds.<v>:`):
    the keys that may differ between builds of one checkout, each null when
    the variant leaves the section's value alone. An overlaid key replaces the
    section's value whole, except configure_gates, which are added to the
    section's. A key the application's section does not have (cmake_args for
    an application that is not a CMake build) fails the load."""

    cmake_args: list[str] | None = Field(
        default=None,
        description="cmake configure arguments, replacing the section's whole",
    )
    build_jobs: int | None = Field(
        default=None, gt=0, description="cmake --build --parallel N"
    )
    targets: list[str] | None = Field(
        default=None, description="CMake targets to build, replacing the section's"
    )
    configure_gates: list[str] | None = Field(
        default=None,
        description="grep -E patterns added to the section's configure gates",
    )
    build_node: BuildNode | None = Field(
        default=None, description="Where this variant's compile steps run"
    )
    build_minutes: int | None = Field(
        default=None,
        gt=0,
        description="build_node: compute only: the compile sbatch job's time limit",
    )
    tests: TestsSection | None = Field(
        default=None,
        description="This variant's own tests section, replacing the section's whole",
    )
    compile_args: list[str] | None = Field(
        default=None,
        description=(
            "Extra CMake flags appended to matched COMPILE lines in a generated "
            "ufs-weather-model rt.conf, replacing the section's list"
        ),
    )
    test_vars: dict[str, str] | None = Field(
        default=None,
        description=(
            "Variables assigned after sourcing tests/<target> in a temporary "
            "untracked ufs-weather-model wrapper, merged over the section's test_vars"
        ),
    )
    test_env: dict[str, str] | None = Field(
        default=None,
        description=(
            "Environment variables exported before invoking tests/rt.sh, merged "
            "over the section's test_env"
        ),
    )
    skip_baseline: bool | None = Field(
        default=None,
        description="Override whether tests/rt.sh skips baseline comparison (-w)",
    )
    keep_rundir: bool | None = Field(
        default=None,
        description="Override whether tests/rt.sh keeps RUNDIR_ROOT after completion (-k)",
    )
    create_baseline: bool | None = Field(
        default=None,
        description="Override whether tests/rt.sh creates new baselines (-c)",
    )
    compare_new_baseline: bool | None = Field(
        default=None,
        description="Override whether tests/rt.sh compares against newly created baselines (-m)",
    )
    compile_only: bool | None = Field(
        default=None,
        description="Override whether tests/rt.sh runs compile-only (-o)",
    )
    rt_args: list[str] | None = Field(
        default=None,
        description="Additional verbatim flags forwarded to tests/rt.sh, replacing the section's",
    )

    @field_validator("test_vars", "test_env", mode="before")
    @classmethod
    def _maps_are_exports(cls, value: object, info: ValidationInfo) -> object:
        if value is None:
            return None
        return _as_exports(value, str(info.field_name))


class ApplicationRunSection(StrictModel):
    """An application's section of the run config (`applications.<name>:`):
    where its checkout comes from, plus the mirror of ApplicationSettings —
    null means "not exported; the setting's default applies"."""

    git_url: str = Field(description="Repository cloned when clone_dir is missing")
    ref: str = Field(
        description=(
            "What is checked out: a branch, a tag, or a commit by its full "
            "forty-character id. A commit is a pin: checked out detached and "
            "never pulled, and an existing clone that is used as-is must "
            "already be at it"
        )
    )
    clone_dir: Path | None = Field(
        default=None,
        description=(
            "Path of the application checkout (its ROOT_DIR setting); null means "
            "<root_dir>/<the adapter's checkout_dirname>. An existing checkout is "
            "used as-is unless update_source is set"
        ),
    )
    update_source: bool = Field(
        default=False,
        description=(
            "false: an existing clone is used as-is, no git command touches it "
            "(with a commit for ref, the stage fails when HEAD is another "
            "commit). true: set the clone's remote to git_url, git fetch, "
            "checkout ref, pull --ff-only (a commit: checkout --detach, no "
            "pull), then submodule sync and submodule update --init --recursive, "
            "so a git_url, or a submodule's URL in .gitmodules, moved to a fork "
            "is followed. Never destructive — a dirty or diverged clone makes "
            "git fail. A missing clone is always cloned with its submodules"
        ),
    )
    modulefile: str | None = Field(
        default=None,
        description=(
            "Module loaded after the platform's `module purge` / `module reset` "
            "(the MODULEFILE setting), found through modulepath; null means no "
            "module environment"
        ),
    )
    modulepath: list[Path] = Field(
        default_factory=list,
        description=(
            "Directories `module use`d before the load, in order (the MODULEPATH "
            "setting): a relative entry is under the harness checkout (`modulefiles` "
            "is the harness's own UFS modulefiles), an absolute one is used as "
            "written (a spack-stack environment's modules/Core); empty means "
            "<clone>/modulefiles"
        ),
    )
    module_env: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Variables exported before `module load` (the MODULE_ENV setting) — "
            "what the modulefile reads: version pins (kokkos_ver), an environment "
            "root (ASSAY_SPACK_ENV_ROOT). Names are shell identifiers; numbers are "
            "exported as strings"
        ),
    )
    toolchain_tools: list[str] = Field(
        default_factory=list,
        description=(
            "Commands the build stage locates with `which` after the load, so the "
            "log names the compilers the configure will see (mpiicx, cmake, ...); "
            "empty keeps the adapter's default probe. Build stage only"
        ),
    )
    configure_gates: list[str] = Field(
        default_factory=list,
        description=(
            "Extended regular expressions (grep -E) the configure log must match, "
            "checked after the adapter's own gates and before the build: the "
            "environment's claims ('Using system Kokkos'). Build stage only"
        ),
    )
    docker_image: str | None = Field(
        default=None,
        description="The DOCKER_IMAGE setting; null keeps the adapter's default",
    )
    driver_path: str | None = Field(
        default=None,
        description="The DRIVER_PATH setting; null keeps the adapter's default",
    )
    build_node: BuildNode = Field(
        default=BuildNode.LOGIN,
        description=(
            "Where the configure and the build run. login: where the CLI runs, "
            "with network access. compute (slurm runtime only): submitted as an "
            "sbatch job for an offline compile probe — the adapter turns off what "
            "would fetch at configure time, and with tests.enabled finishes the "
            "build on the login node"
        ),
    )
    build_minutes: int = Field(
        default=10,
        gt=0,
        description=(
            "build_node: compute only: the time limit, in minutes, of the "
            "compile sbatch job"
        ),
    )
    tests: TestsSection = Field(
        default_factory=TestsSection,
        description="The application's own test suite; off by default",
    )
    builds: dict[str, BuildOverlay] = Field(
        default_factory=dict,
        description=(
            "Named build variants of this application, each an overlay on this "
            "section with its own build directory (<checkout>/build-<name>), "
            "tests root and scripts, all from the one checkout. Select with "
            "`run --build NAME ...`; empty means one unnamed build, <checkout>/build"
        ),
    )
    # The variant this section is (with_build), None for the section as
    # written. Never read from or written to a file.
    _build: str | None = PrivateAttr(default=None)

    @field_validator("builds", mode="before")
    @classmethod
    def _build_names(cls, value: object) -> object:
        if isinstance(value, dict):
            for name in value:
                if (
                    not isinstance(name, str)
                    or not APPLICATION_BASE_CONVENTIONS.build_name_pattern.match(name)
                    or name == "all"
                ):
                    raise ValueError(
                        f"builds: {name!r} is not a build name (lower-case letters, "
                        "digits and dashes, and not 'all': it names a directory and "
                        "a script)"
                    )
        return value

    @property
    def commit(self) -> str | None:
        """ref as a commit id, lowercase as git prints it, when ref is one
        written in full; None for a branch or a tag. An abbreviated id is
        not a pin (git resolves it as a name first), so it is not one here."""
        return (
            self.ref.lower()
            if APPLICATION_BASE_CONVENTIONS.commit_id_pattern.fullmatch(self.ref)
            else None
        )

    @property
    def build_name(self) -> str | None:
        """The variant this section is, None for the section as written."""
        return self._build

    @property
    def build_dirname(self) -> str:
        """The build directory's name under the checkout: build, or
        build-<variant>."""
        return "build" if self._build is None else f"build-{self._build}"

    def with_build(self, name: str) -> Self:
        """This section as its variant `name` builds it, re-validated: the
        overlay's keys replace the section's, its gates are added to the
        section's, and the result has no variants of its own. ValueError
        (naming the variant) for a key the section does not have."""
        overlay = self.builds[name]
        updates = overlay.model_dump(exclude_none=True)
        if overlay.configure_gates is not None:
            updates["configure_gates"] = [
                *self.configure_gates,
                *(g for g in overlay.configure_gates if g not in self.configure_gates),
            ]
        for merge_key in ("test_vars", "test_env"):
            overlay_map = getattr(overlay, merge_key)
            if overlay_map is not None and merge_key in type(self).model_fields:
                base_map = getattr(self, merge_key)
                if isinstance(base_map, dict):
                    updates[merge_key] = {**base_map, **overlay_map}
        try:
            built = type(self).model_validate(
                {**self.model_dump(), **updates, "builds": {}}
            )
        except ValidationError as exc:
            first = exc.errors()[0]
            where = ".".join(str(part) for part in first["loc"])
            raise ValueError(f"builds.{name}: {where}: {first['msg']}") from None
        built._build = name
        return built

    @field_validator("module_env", mode="before")
    @classmethod
    def _module_env_as_exports(cls, value: object) -> object:
        return _as_exports(value, "module_env")

    def build_flags(self) -> list[str]:
        """The configure flags this section gives the build, for the record
        of what a test run ran against; none by default."""
        return []

    def toolchain_owned(self) -> list[str]:
        """The keys this section sets that belong to a toolchain when the
        run config has any: the module environment's, and clone_dir (each
        toolchain has its own checkout). Set means different from the
        section's default — an effective config lists every key."""
        fields = type(self).model_fields
        return [
            name
            for name in (*APPLICATION_BASE_CONVENTIONS.toolchain_keys, "clone_dir")
            if getattr(self, name)
            != fields[name].get_default(call_default_factory=True)
        ]

    def toolchain_updates(self, toolchain: ToolchainSection) -> dict[str, object]:
        """What a toolchain changes in this section: the module environment
        replaced whole, its configure gates added to the section's own (a
        union, the section's first), its tests_env merged over tests.env.
        A section with configure arguments extends this with them."""
        gates = [
            *self.configure_gates,
            *(g for g in toolchain.configure_gates if g not in self.configure_gates),
        ]
        return {
            "modulefile": toolchain.modulefile,
            "modulepath": list(toolchain.modulepath),
            "module_env": dict(toolchain.module_env),
            "toolchain_tools": list(toolchain.toolchain_tools),
            "configure_gates": gates,
            "tests": {
                **self.tests.model_dump(),
                "env": {**self.tests.env, **toolchain.tests_env},
            },
        }

    def with_toolchain(self, toolchain: ToolchainSection) -> Self:
        """This section as one toolchain builds it, re-validated; a variant
        stays the variant it is."""
        built = type(self).model_validate(
            {**self.model_dump(), **self.toolchain_updates(toolchain)}
        )
        built._build = self._build
        return built

    def runtime_problems(self, runtime: Runtime) -> list[str]:
        """What is wrong with this section under `runtime`, one sentence
        each — the rules that need more than the section itself (the run
        config raises the first as a validation error). None by default; an
        adapter's section overrides it."""
        _ = runtime
        return []


class CMakeRunSection(ApplicationRunSection):
    """The section of an application built with CMake: its configure
    arguments and build parallelism, the toolchain's arguments after its
    own, and what CMake makes of the arguments — the last definition of a
    name is the one it keeps."""

    cmake_args: list[str] = Field(
        default_factory=list, description="cmake configure arguments"
    )
    build_jobs: int = Field(default=8, gt=0, description="cmake --build --parallel N")

    def build_flags(self) -> list[str]:
        return list(self.cmake_args)

    def toolchain_updates(self, toolchain: ToolchainSection) -> dict[str, object]:
        # The application's configure arguments first, then the toolchain's.
        return {
            **super().toolchain_updates(toolchain),
            "cmake_args": [*self.cmake_args, *toolchain.cmake_args],
        }

    def cmake_value(self, name: str) -> str | None:
        """The value CMake keeps for cache variable `name`: that of the last
        `-D<name>[:<type>]=<value>` in cmake_args; None when none sets it."""
        value: str | None = None
        for arg in self.cmake_args:
            definition, sep, given = arg.partition("=")
            if sep and definition.partition(":")[0] == f"-D{name}":
                value = given
        return value

    def cmake_on(self, name: str) -> bool:
        """Whether CMake reads `name` as true (ON, TRUE, YES, Y, 1; any case)."""
        return (
            self.cmake_value(name) or ""
        ).upper() in APPLICATION_BASE_CONVENTIONS.cmake_on


class Application(ABC):
    """One application the harness can test. Class attributes are the
    adapter's constants; the methods are the points where the shared code
    needs application knowledge. Each adapter narrows the generic base types
    it receives with isinstance once per method — a wrong `application:`
    cannot reach it, since the suite model already validated for it."""

    name: ClassVar[str]  # registry key; the `application:` value
    env_prefix: ClassVar[str]  # "CECE_": its settings namespace and root-dir token
    container_workdir: ClassVar[PurePosixPath]  # checkout mount point under docker
    default_suite: ClassVar[str]  # what a bare `--application=<name>` runs
    checkout_dirname: ClassVar[str]  # default checkout under the CLI's run root
    data_dirname: ClassVar[str]  # input data directory under the checkout ("data")
    standard_dimensions: ClassVar[tuple[str, ...]]  # every output variable's dims
    # Global attributes the driver stamps per run (creation time, a history
    # line): the baseline comparison requires them present but ignores their
    # values; () when none.
    volatile_global_attributes: ClassVar[tuple[str, ...]] = ()
    settings_model: ClassVar[type[ApplicationSettings]]
    config_model: ClassVar[type[DriverConfig]]
    suite_model: ClassVar[type[SuiteConfig]]
    run_section_model: ClassVar[type[ApplicationRunSection]]
    # The stages of `ufs-chem-assay run` the application takes part in:
    # every one for an application with a driver the harness sweeps; fewer
    # for one that is only built and tested (applications/nodriver.py).
    # Everything driver-shaped — a suite, a pytest session, `fetch` — asks
    # for Stage.HARNESS here first.
    stages: ClassVar[frozenset[Stage]] = frozenset(Stage)
    # The applications whose checkouts this one builds from, by name: it has
    # no source of its own, so a run config that has its section must have
    # theirs (checked when the config loads). None for every application
    # that clones what it builds.
    requires_applications: ClassVar[tuple[str, ...]] = ()

    def no_driver_suite(self) -> NoDriverSuite:
        """The refusal an application without a driver suite gives, naming
        what it does take part in."""
        mine = [stage.value for stage in Stage if stage in self.stages]
        return NoDriverSuite(
            f"{self.name} has no driver suite: it takes part in the "
            f"{_listed(mine)} stages only"
        )

    @property
    def root_dir_token(self) -> str:
        """The literal config_path prefix that anchors a suite on the
        application checkout: `${CECE_ROOT_DIR}` — the variable's own name."""
        return "${" + self.env_prefix + "ROOT_DIR}"

    def data_dir(self, root_dir: Path) -> Path:
        """Where a suite's `inputs` are staged: <checkout>/<data_dirname>."""
        return root_dir / self.data_dirname

    def write_config(
        self, config: DriverConfig, combo_dir: Path, combo_id: str
    ) -> PurePosixPath:
        """Write a combination's generated configuration into its directory
        and return the driver's argument relative to that directory. The
        default is the single-file form, `<combo_id>.yaml`; an application
        whose configuration is a directory overrides it."""
        name = f"{combo_id}.yaml"
        config.to_yaml(combo_dir / name)
        return PurePosixPath(name)

    def generated_config_path(self, combo_dir: Path, combo_id: str) -> Path:
        """Where write_config put a combination's generated configuration —
        the same convention read back from a published baseline directory."""
        return combo_dir / f"{combo_id}.yaml"

    def driver_arguments(
        self, driver_yaml: PurePosixPath, *, host_yaml: Path | None = None
    ) -> list[str]:
        """The CLI arguments following `driver_path` for one combination.
        `driver_yaml` is the config path as the runtime sees it; `host_yaml`,
        when provided, is its host-side path so applications that inspect the
        YAML from the host (e.g. under Docker) can read it without resolving
        container paths. The default passes `driver_yaml` as a single
        positional argument; an application whose CLI takes subcommands or
        flags overrides it."""
        _ = host_yaml
        return [str(driver_yaml)]

    def config_fingerprint(self, path: Path) -> str:
        """A generated configuration with its per-run paths normalised, as a
        string two combinations can be compared by: equal fingerprints mean
        the same configuration. The default loads the config model and
        dumps it verbatim; an adapter whose generated configs carry run
        paths (output directory, log file) overrides it to neutralise them."""
        return self.config_model.from_yaml(path).model_dump_json()

    # -- enumeration and config generation (combos.py) ------------------------

    @abstractmethod
    def dimensions(
        self, sweep: SweepBase, base_config: DriverConfig
    ) -> list[tuple[combos.Dimension, tuple[StrEnum, ...]]]:
        """The sweep's dimensions with their value lists, validated against
        the base config (unknown targets fail here, before any run)."""

    @abstractmethod
    def build_config(
        self, combo: combos.Combo, output_directory: str, config_path: Path
    ) -> DriverConfig:
        """A fresh base config with the combo's values applied and every
        output (files, logs) pointed into the combo's own directory."""

    @abstractmethod
    def effective_parameters(
        self, combo: combos.Combo, config: DriverConfig
    ) -> list[combos.ParameterRow]:
        """(target, field, value, swept) for every sweepable dimension of the
        combo, read from its generated config — the combos.csv rows."""

    # -- derived assertions (assertions.py) -----------------------------------

    @abstractmethod
    def expected_output_count(self, config: DriverConfig) -> int:
        """NetCDF files a correct run of this config writes."""

    @abstractmethod
    def expected_output_filenames(self, config: DriverConfig) -> set[str]:
        """Their names."""

    @abstractmethod
    def output_variable_names(self, config: DriverConfig) -> list[str]:
        """The configured output variables, each expected to carry
        standard_dimensions in every file."""

    # -- baseline selectors (comparison.py) -----------------------------------

    @abstractmethod
    def selector_matches(
        self, selector: SweepSelectorBase, combo: combos.Combo
    ) -> bool:
        """Whether a baseline entry's sweep selector matches the combo."""

    # -- CLI stage bodies (cli/stages.py) -------------------------------------

    @abstractmethod
    def stage_lines(
        self, stage: Stage, config: RunConfigView, section: ApplicationRunSection
    ) -> list[str]:
        """The shell lines of the source, build, or data stage for this
        application (the test, harness and resume stages are shared)."""

    def build_finish_lines(
        self, config: RunConfigView, section: ApplicationRunSection
    ) -> list[str]:
        """Login-node finish lines after a compute-node build (e.g. building
        the test stack when the compute node cannot fetch it). Empty by
        default; adapters with a two-phase offline build override it."""
        _ = config, section
        return []

    def test_plan(self, section: ApplicationRunSection, junit: str) -> TestPlan | None:
        """The application's own test suite as the test stage launches it:
        `junit` is the shell word of the junit report the command must
        write. None — the default — means the application has no test suite
        of its own, and tests.enabled is an error for it."""
        _ = section, junit
        return None

    def self_scheduled_test_lines(
        self,
        config: RunConfigView,
        section: ApplicationRunSection,
        *,
        run_dir: str,
        out: str,
        selection: str,
        test_run: str,
        account: str | None,
        harness_command: Callable[[str], list[str]],
    ) -> list[str]:
        """Full login-node test-stage body for a `TestPlan(self_scheduled=True)`
        adapter (e.g. `ufs-weather-model` driving `tests/rt.sh`), after the
        lines that start the test run. `run_dir`: the test run's directory
        and `out` its output file, shell words (known when the stage runs);
        `test_run`: the `--test-run-id ...` arguments naming the run to the
        harness commands. Empty by default."""
        _ = config, section, run_dir, out, selection, test_run, account
        _ = harness_command
        return []
