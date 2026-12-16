"""RunConfig: the whole file as one model — loading with the platform and
root resolved and overrides merged (`from_yaml`), the derived values
(runtime, cache, checkouts), the sessions resolved, the effective
configuration written back."""

from __future__ import annotations

import os
import shlex
from collections.abc import Callable, Iterable
from pathlib import Path

import yaml
from pydantic import (
    ConfigDict,
    Field,
    PrivateAttr,
    SerializeAsAny,
    ValidationInfo,
    field_validator,
    model_validator,
)

from applications.base import (
    Application,
    ApplicationRunSection,
    BuildNode,
    ModulefilesRepo,
    MpiLauncher,
    Stage,
    ToolchainSection,
)
from cli.layout import RunLayout
from cli.override import apply_overrides
from cli.run_config.sections import (
    BaselinesSection,
    ConcurrencySection,
    DataSection,
    HarnessSection,
    OutputsSection,
    SlurmSection,
    UvSection,
)
from cli.run_config.sessions import (
    SESSION_CONFIG_CONVENTIONS,
    ResolvedSession,
    SessionOverlay,
    overlaid,
)
from identity import IDENTITY_CONVENTIONS
from models.base import StrictModel
from models.conventions import CONVENTIONS
from models.strict_yaml import load_yaml
from platforms import (
    ModuleInit,
    Platform,
    Runtime,
    default_runtime,
    detect_platform,
    module_init,
)
from transfer.config import TransferSection


class RunConfigConventions(StrictModel):
    """The keys a run config treats specially."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    extends: str = Field(
        "extends",
        description="The key naming the run config a run config extends",
    )


RUN_CONFIG_CONVENTIONS = RunConfigConventions()


# name -> adapter, or ValueError naming the registered ones: the registry's
# get_application. Injected by the caller (cli/main.py, the tests) because
# this module must never import the registry: the registry imports the
# adapters, which import this module (design/fix/20261016-1547-codeql-dependabot-alerts).
ResolveApplication = Callable[[object], Application]


class RunConfig(StrictModel):
    """Everything `ufs-chem-assay run` needs. Load through from_yaml, which
    resolves the platform and root and merges overrides; the model itself
    never guesses."""

    platform: Platform = Field(
        description=(
            "Machine this config targets. Optional in the file: from_yaml "
            "resolves --platform > the file > hostname detection"
        )
    )
    root_dir: Path = Field(
        description=(
            "Directory holding everything the CLI creates: the checkouts, one "
            "runs/<graph run id>/ per run (its logs and scripts), uv caches. Optional in the file: from_yaml resolves "
            "--root-dir > the file > the harness checkout's parent directory"
        )
    )
    transfer: TransferSection = Field(
        default_factory=TransferSection,
        description=(
            "Where `ufs-chem-assay transfer` delivers this root's evidence, one "
            "zip: a block per destination (git: dir and max_mb); a destination "
            "whose location is unset is skipped, and none set makes `transfer` refuse"
        ),
    )
    # SerializeAsAny: each section dumps with its adapter's schema.
    applications: dict[str, SerializeAsAny[ApplicationRunSection]] = Field(
        description=(
            "One section per application in the run, keyed by registry name "
            "(cece, ...); a comprehensive run lists several, each getting its "
            "own stages and pytest session"
        )
    )
    data: DataSection = Field(default_factory=DataSection)
    baselines: BaselinesSection = Field(default_factory=BaselinesSection)
    outputs: OutputsSection = Field(default_factory=OutputsSection)
    harness: HarnessSection = Field(default_factory=HarnessSection)
    slurm: SlurmSection | None = Field(
        default=None,
        description="Batch-job settings; null runs the driver directly",
    )
    sessions: dict[str, SessionOverlay] = Field(
        default_factory=dict,
        description=(
            "Named sessions, each one pytest session under "
            "<root_dir>/runs/<graph run id>/sessions/[<toolchain>/][<application>/]<name>, "
            "as overlays on harness:/slurm:/baselines:; empty means one nameless "
            "session with today's paths. Select with `run --session NAME`"
        ),
    )
    uv: UvSection = Field(default_factory=UvSection)
    concurrency: ConcurrencySection = Field(
        default_factory=ConcurrencySection,
        description="Concurrency limits for local tasks and per-QOS Slurm jobs",
    )
    toolchains: dict[str, ToolchainSection] = Field(
        default_factory=dict,
        description=(
            "Named compiler suites, each overlaid on every application section "
            "(its module environment whole; its configure arguments, gates and "
            "tests environment added) and given its own checkouts, builds and "
            "results under <root_dir>/<name>. Select with `run --toolchain NAME "
            "...` or `all`; empty means one unnamed build with today's paths"
        ),
    )
    selected_toolchains: list[str] = Field(
        default_factory=list,
        description=(
            "The toolchains this run selects (`run --toolchain` wins); empty "
            "means every toolchain. `run` records what it ran here in the "
            "effective config, so `watch` and `report` cover the same ones and "
            "the effective config reruns the same run"
        ),
    )
    selected_applications: list[str] = Field(
        default_factory=list,
        description=(
            "The applications this run selects (`run --application` wins); "
            "empty means every application. `run` records what it ran here in "
            "the effective config, so `watch` and `report` cover the same ones "
            "and the effective config reruns the same run"
        ),
    )
    selected_stages: list[Stage] = Field(
        default_factory=list,
        description=(
            "The stages this run selects (`run --stage` wins); empty means "
            "every stage but resume. `run` records what it ran here in the "
            "effective config, so `watch` and `report` cover only the sessions "
            "and test runs a run started (or the stage record or a ledger shows)"
        ),
    )
    selected_builds: list[str] = Field(
        default_factory=list,
        description=(
            "The build variants this run selects (`run --build` wins); empty "
            "means every variant. `run` records what it ran here in the "
            "effective config, so `watch` and `report` cover the same ones and "
            "the effective config reruns the same run"
        ),
    )
    run_id: str | None = Field(
        default=None,
        description=(
            "The graph run this effective config belongs to: `run` records the "
            "ULID it minted, and its scripts, logs and task-graph copy live under "
            "<root_dir>/runs/<run_id>/. Null in a run config file; a value there "
            "is replaced by the next `run`"
        ),
    )
    # The toolchain a derived config (for_toolchain) builds with; None for
    # the config as loaded. Never read from or written to a file.
    _toolchain: str | None = PrivateAttr(default=None)
    # The config as loaded, for a derived one: a variant is overlaid on the
    # section as written, before the toolchain (for_build).
    _loaded: RunConfig | None = PrivateAttr(default=None)

    @field_validator("toolchains", mode="before")
    @classmethod
    def _toolchain_names(cls, value: object) -> object:
        if isinstance(value, dict):
            for name in value:
                if (
                    not isinstance(name, str)
                    or not SESSION_CONFIG_CONVENTIONS.session_name_pattern.match(name)
                    or name in ("all", CONVENTIONS.runs_dirname)
                ):
                    raise ValueError(
                        f"toolchains: {name!r} is not a toolchain name (lower-case "
                        "letters, digits and dashes, and not 'all' or "
                        f"{CONVENTIONS.runs_dirname!r}: it names a directory "
                        "beside the run directories, and a script)"
                    )
        return value

    @model_validator(mode="after")
    def _toolchains_own_the_module_keys(self) -> RunConfig:
        unknown = [n for n in self.selected_toolchains if n not in self.toolchains]
        if unknown:
            raise ValueError(
                f"selected_toolchains: {unknown} not in toolchains "
                f"({list(self.toolchains)})"
            )
        if not self.toolchains:
            return self
        # What a toolchain decides may not be decided per application too:
        # that is the drift a toolchain exists to prevent. And an explicit
        # checkout would be shared by every toolchain's build.
        for name, section in self.applications.items():
            for key in section.toolchain_owned():
                if key == "clone_dir":
                    raise ValueError(
                        f"applications.{name}: under toolchains:, `clone_dir` "
                        "cannot be set: each toolchain has its own checkout, "
                        "<root_dir>/<toolchain>/<checkout>"
                    )
                raise ValueError(
                    f"applications.{name}: under toolchains:, `{key}` belongs to "
                    "the toolchain (set it under toolchains.<name>:, once for "
                    "every application)"
                )
        return self

    @field_validator("sessions", mode="before")
    @classmethod
    def _session_names(cls, value: object) -> object:
        if isinstance(value, dict):
            for name in value:
                if not isinstance(
                    name, str
                ) or not SESSION_CONFIG_CONVENTIONS.session_name_pattern.match(name):
                    raise ValueError(
                        f"sessions: {name!r} is not a session name (lower-case "
                        "letters, digits and dashes: it names a directory and a script)"
                    )
        return value

    @model_validator(mode="after")
    def _sessions_resolve(self) -> RunConfig:
        # Every session resolves once at load, so a bad overlay fails
        # from_yaml, not the harness stage; the same check guards the base.
        for session in self.resolved_sessions():
            runtime = session.harness.effective_runtime(self.runtime)
            if session.harness.submit_only and runtime is not Runtime.SLURM:
                where = "" if session.name is None else f"sessions.{session.name}: "
                raise ValueError(
                    f"{where}submit_only needs the slurm runtime; "
                    f"{self.platform.value} runs {runtime.value} "
                    "(--override harness:submit_only=false to run this config here)"
                )
        return self

    @model_validator(mode="after")
    def _selected_applications_are_configured(self) -> RunConfig:
        unknown = [n for n in self.selected_applications if n not in self.applications]
        if unknown:
            raise ValueError(
                f"selected_applications: {unknown} not in applications "
                f"({list(self.applications)})"
            )
        return self

    @model_validator(mode="after")
    def _builds_resolve(self) -> RunConfig:
        # Every variant resolves once at load, so an overlay key the section
        # does not have fails from_yaml, not the build stage.
        known = {v for section in self.applications.values() for v in section.builds}
        unknown = [n for n in self.selected_builds if n not in known]
        if unknown:
            raise ValueError(
                f"selected_builds: {unknown} not among the applications' builds "
                f"({sorted(known)})"
            )
        for name, section in self.applications.items():
            for variant in section.builds:
                try:
                    section.with_build(variant)
                except ValueError as exc:
                    raise ValueError(f"applications.{name}.{exc}") from None
        return self

    def _sections_as_built(self) -> list[tuple[str, ApplicationRunSection]]:
        """Every section this config builds, labelled for an error message:
        the section itself, or each of its variants instead."""
        built: list[tuple[str, ApplicationRunSection]] = []
        for name, section in self.applications.items():
            if not section.builds:
                built.append((f"applications.{name}", section))
                continue
            built += [
                (f"applications.{name}.builds.{variant}", variant_section)
                for variant in section.builds
                for variant_section in [
                    self.for_build(name, variant).applications[name]
                ]
            ]
        return built

    @model_validator(mode="after")
    def _compute_builds_have_somewhere_to_go(self) -> RunConfig:
        # build_node: compute is an sbatch job submitted from a login node: it
        # needs the slurm runtime (docker builds in the container; native is
        # already inside an allocation) and the slurm: section's account to charge.
        for where, section in self._sections_as_built():
            if section.build_node is not BuildNode.COMPUTE:
                continue
            if self.runtime is not Runtime.SLURM:
                raise ValueError(
                    f"{where}: build_node: compute needs the slurm "
                    f"runtime; {self.platform.value} runs {self.runtime.value} "
                    "(there is no compute node to build on)"
                )
            if self.slurm is None:
                raise ValueError(
                    f"{where}: build_node: compute needs a slurm: "
                    "section (the account, QOS and partition of the compile sbatch job)"
                )
        return self

    @model_validator(mode="after")
    def _sections_fit_the_runtime(self) -> RunConfig:
        # The rules a section cannot check alone (they depend on how the
        # application is built and run here): the adapter's section states
        # them, the first one fails the load.
        # Under toolchains a section is judged as each toolchain builds it
        # (a flag a rule requires may be the toolchain's).
        builds: list[tuple[str, RunConfig]] = [("", self)]
        if self.toolchains:
            builds = [
                (f"toolchains.{name}: ", self.for_toolchain(name))
                for name in self.toolchains
            ]
        for prefix, config in builds:
            for where, section in config._sections_as_built():
                problems = section.runtime_problems(self.runtime)
                if problems:
                    raise ValueError(f"{prefix}{where}: {problems[0]}")
        return self

    @model_validator(mode="after")
    def _the_slurm_runtime_has_its_section(self) -> RunConfig:
        # Every job script (a driver's, a test run's) is rendered from the
        # slurm: section; every field of it has a default.
        needs = [("", self.runtime)]
        needs += [
            (
                "" if session.name is None else f"sessions.{session.name}: ",
                session.harness.effective_runtime(self.runtime),
            )
            for session in self.resolved_sessions()
        ]
        for where, runtime in needs:
            if runtime is Runtime.SLURM and self.slurm is None:
                raise ValueError(
                    f"{where}the slurm runtime needs a slurm: section (the "
                    "account, QOS and partition of its jobs); `slurm: {}` takes "
                    "every default"
                )
        return self

    @field_validator("root_dir", mode="before")
    @classmethod
    def _expand_root(cls, value: object) -> object:
        if isinstance(value, str | Path):
            return Path(value).expanduser()
        return value

    @field_validator("applications", mode="before")
    @classmethod
    def _dispatch_sections(cls, value: object, info: ValidationInfo) -> object:
        # The registry dispatch for the run config: each raw section validates
        # against its adapter's model. The resolver arrives in the validation
        # context (from_yaml passes it); sections that are already models
        # pass through, so a dump can be re-validated without one.
        if not isinstance(value, dict):
            return value
        if not value:
            raise ValueError(
                "applications: at least one application section is required"
            )
        resolve = (info.context or {}).get("resolve_application")
        sections: dict[str, ApplicationRunSection] = {}
        resolved: list[Application] = []
        for name, raw in value.items():
            if isinstance(raw, ApplicationRunSection):
                sections[name] = raw
                continue
            if resolve is None:
                raise ValueError(
                    "applications: validating a raw section needs the application "
                    "resolver; load through RunConfig.from_yaml"
                )
            app = resolve(name)
            sections[app.name] = app.run_section_model.model_validate(raw)
            resolved.append(app)
        # An application with no source of its own builds from other
        # applications' checkouts: their sections must be here too.
        for app in resolved:
            missing = [n for n in app.requires_applications if n not in sections]
            if missing:
                raise ValueError(
                    f"applications.{app.name}: needs the "
                    f"{' and '.join(app.requires_applications)} sections too (it "
                    f"builds from their checkouts); missing: {', '.join(missing)}"
                )
        return sections

    @classmethod
    def from_yaml(
        cls,
        path: Path,
        platform: Platform | None = None,
        root_dir: Path | None = None,
        overrides: Iterable[str] = (),
        *,
        resolve_application: ResolveApplication,
    ) -> RunConfig:
        """Load a run config. Precedence, highest first: `overrides`
        (KEY:PATH=VALUE entries, in order), the named flags (`platform`,
        `root_dir`), the file, then the derived defaults — hostname detection
        for the platform, the harness checkout's parent for the root — so
        the shipped templates run as-is from a checkout laid out like the
        runbook. `resolve_application` (the registry's get_application) turns
        each `applications:` key into its adapter, whose run-section model
        validates that section. A file may `extends:` another
        (load_extended): the merged result is what the rest applies to."""
        loaded, _ = load_extended(path)
        if platform is not None:
            loaded["platform"] = platform
        if root_dir is not None:
            loaded["root_dir"] = root_dir
        apply_overrides(overrides, loaded)
        loaded["platform"] = loaded.get("platform") or detect_platform()
        loaded["root_dir"] = (
            loaded.get("root_dir") or IDENTITY_CONVENTIONS.harness_root.parent
        )
        return cls.model_validate(
            loaded, context={"resolve_application": resolve_application}
        )

    @property
    def runtime(self) -> Runtime:
        return self.harness.runtime or default_runtime(self.platform)

    @property
    def module_init(self) -> ModuleInit:
        """How this platform clears its module environment (purge or reset)."""
        return module_init(self.platform)

    @property
    def uv_cache_dir(self) -> Path:
        return self.uv.cache_dir or self.root_dir / "uv-cache"

    @property
    def cartopy_data_dir(self) -> Path:
        """Where the plots' Natural Earth data is downloaded: under the run
        root, like everything else a run generates, unless named."""
        return self.data.cartopy_dir or self.root_dir / "cartopy"

    @property
    def application_names(self) -> list[str]:
        return list(self.applications)

    # ── toolchains ───────────────────────────────────────────────────────

    @property
    def toolchain(self) -> str | None:
        """The toolchain this config builds with: None for the config as
        loaded, the name for one derived by for_toolchain."""
        return self._toolchain

    def for_toolchain(self, name: str) -> RunConfig:
        """This config as one toolchain builds it: every application section
        with the toolchain overlaid (ApplicationRunSection.with_toolchain)
        and every path the build touches under <root_dir>/<name>. The
        result is for rendering and for locating roots — it is never
        written; the effective config is the config as loaded."""
        if name not in self.toolchains:
            raise ValueError(
                f"no toolchain {name!r} in the run config "
                f"(toolchains: {list(self.toolchains)})"
            )
        toolchain = self._toolchain_as_built(name)
        derived = self.model_copy(
            update={
                "applications": {
                    app: section.with_toolchain(toolchain)
                    for app, section in self.applications.items()
                }
            }
        )
        derived._toolchain = name
        derived._loaded = self._loaded or self
        return derived

    def _toolchain_as_built(self, name: str) -> ToolchainSection:
        """The toolchain an application section is overlaid with: the one
        written, its fetched modulefiles directory (modulefiles_repo) added
        to modulepath. Last, because `module use` prepends: the last
        directory named is the first Lmod searches, so the repository's
        file wins over one of the same name in another directory."""
        toolchain = self.toolchains[name]
        repo = toolchain.modulefiles_repo
        if repo is None:
            return toolchain
        fetched = self.root_dir / name / repo.name / repo.subdir
        return toolchain.model_copy(
            update={"modulepath": [*toolchain.modulepath, fetched]}
        )

    @property
    def modulefiles_repo(self) -> ModulefilesRepo | None:
        """The repository this config's toolchain fetches its modulefile
        from; None without a toolchain or without the key."""
        if self._toolchain is None:
            return None
        return self.toolchains[self._toolchain].modulefiles_repo

    @property
    def modulefiles_dir(self) -> Path | None:
        """The checkout of modulefiles_repo:
        <root_dir>/<toolchain>/<the repository's name>; None without one."""
        repo = self.modulefiles_repo
        return None if repo is None else self._build_root / repo.name

    # ── build variants ───────────────────────────────────────────────────

    def build_names(self, app_name: str) -> list[str | None]:
        """The application's variants in the config's order; [None] — its
        one unnamed build — without a builds: map."""
        return list(self.applications[app_name].builds) or [None]

    def for_build(self, app_name: str, name: str | None) -> RunConfig:
        """This config with one application's section as its variant `name`
        builds it (None: the config itself): the overlay on the section as
        written, then this config's toolchain on top, so the toolchain's
        configure arguments still come last. The other applications are
        untouched. For rendering and locating roots; never written."""
        if name is None:
            return self
        loaded = self._loaded or self
        section = loaded.applications[app_name].with_build(name)
        if self._toolchain is not None:
            section = section.with_toolchain(self._toolchain_as_built(self._toolchain))
        derived = self.model_copy(
            update={"applications": {**self.applications, app_name: section}}
        )
        derived._toolchain = self._toolchain
        derived._loaded = loaded
        return derived

    @property
    def layout(self) -> RunLayout:
        """Where this config's graph run keeps its evidence; ValueError for a
        config `run` has not given a run id."""
        if self.run_id is None:
            raise ValueError(
                f"{self.root_dir}: this run config has no run id (`run` mints one)"
            )
        return RunLayout(root_dir=self.root_dir, run_id=self.run_id)

    @property
    def _build_root(self) -> Path:
        """Where a build's checkouts and tests roots live: the run root, or
        the toolchain's directory under it."""
        if self._toolchain is None:
            return self.root_dir
        return self.root_dir / self._toolchain

    def mpi_configure_args(self) -> list[str]:
        """The toolchain's MPI launcher as CMake configure arguments, shell
        words already quoted: srun as MPIEXEC_EXECUTABLE (its path resolved
        where the configure runs) with -n as the rank-count flag and the
        toolchain's preflags; nothing without a toolchain or for mpiexec,
        which is FindMPI's own default."""
        if self._toolchain is None:
            return []
        toolchain = self.toolchains[self._toolchain]
        if toolchain.mpi_launcher is not MpiLauncher.SRUN:
            return []
        args = [
            '-DMPIEXEC_EXECUTABLE="$(command -v srun)"',
            "-DMPIEXEC_NUMPROC_FLAG=-n",
        ]
        if toolchain.mpiexec_preflags:
            args.append(f"-DMPIEXEC_PREFLAGS={shlex.quote(toolchain.mpiexec_preflags)}")
        return args

    def checkout_dir(self, app: Application) -> Path:
        """The application's checkout: its section's clone_dir, else
        <root_dir>[/<toolchain>]/<the adapter's checkout_dirname>."""
        section = self.applications[app.name]
        return section.clone_dir or self._build_root / app.checkout_dirname

    def tests_root(self, app: Application) -> Path:
        """What the application's test runs keep across graph runs: the
        benchmark history (benchmarks.csv) —
        <root_dir>[/<toolchain>]/tests/<application>[/<variant>]. Each run's
        own files are in its test run directory (test_run_dir)."""
        root = self._build_root / CONVENTIONS.tests_dirname / app.name
        variant = self.applications[app.name].build_name
        return root if variant is None else root / variant

    def tests_lane_dir(self, app: Application) -> Path:
        """This graph run's directory of the application's test runs (this
        toolchain, this build): runs/<run id>/tests/[<toolchain>/]<app>[/<build>]."""
        return self.layout.tests_lane_dir(
            self.toolchain, app.name, self.applications[app.name].build_name
        )

    def test_run_dir(self, app: Application, test_run_id: str) -> Path:
        """One test run's directory under this graph run (tests_lane_dir)."""
        return self.layout.test_run_dir(
            self.toolchain,
            app.name,
            self.applications[app.name].build_name,
            test_run_id,
        )

    # ── sessions ─────────────────────────────────────────────────────────

    @property
    def session_names(self) -> list[str | None]:
        return [session.name for session in self.resolved_sessions()]

    def resolved_sessions(self) -> list[ResolvedSession]:
        """One entry per `sessions:` key in file order, each section built
        as the base section's values with the overlay's on top and
        re-validated (so an unknown key, a wrong type or a section rule
        fails with the usual message under `sessions.<name>.<section>:`);
        without `sessions:`, the one nameless session of the base sections."""
        if not self.sessions:
            return [
                ResolvedSession(
                    name=None,
                    harness=self.harness,
                    slurm=self.slurm,
                    baselines=self.baselines,
                )
            ]
        return [
            self._resolve_session(name, overlay)
            for name, overlay in self.sessions.items()
        ]

    def _resolve_session(self, name: str, overlay: SessionOverlay) -> ResolvedSession:
        if overlay.slurm and self.slurm is None:
            raise ValueError(
                f"session {name} overlays slurm: but the config has no slurm: section"
            )
        return ResolvedSession(
            name=name,
            harness=overlaid(self.harness, overlay.harness, f"sessions.{name}.harness"),
            slurm=(
                None
                if self.slurm is None
                else overlaid(self.slurm, overlay.slurm, f"sessions.{name}.slurm")
            ),
            baselines=overlaid(
                self.baselines, overlay.baselines, f"sessions.{name}.baselines"
            ),
        )

    def session_output_root(
        self,
        app: Application,
        session: ResolvedSession,
        *,
        graph_run_id: str | None = None,
    ) -> Path:
        """The session's --combo-output-root, an absolute host path under the
        graph run that started it (`graph_run_id`, default this config's
        run): <root_dir>/runs/<graph run id>/sessions, then /<toolchain>
        under a toolchain, /<application> when several applications share the
        run, /<session> when the session is named. ValueError for a config
        `run` has not given a run id."""
        run_id = self.layout.run_id if graph_run_id is None else graph_run_id
        layout = RunLayout(root_dir=self.root_dir, run_id=run_id)
        application = app.name if len(self.applications) > 1 else None
        return layout.session_dir(self._toolchain, application, session.name)

    def to_yaml(self, path: Path) -> None:
        """The effective configuration, as validated, keys in model order."""
        with open(path, "w") as f:
            yaml.dump(
                self.model_dump(mode="json"),
                f,
                default_flow_style=False,
                sort_keys=False,
            )


def _merged(base: dict[str, object], over: dict[str, object]) -> dict[str, object]:
    """`over` deep-merged onto `base`: mappings key by key, anything else
    (scalars, lists, null) replacing."""
    merged = dict(base)
    for key, value in over.items():
        below = merged.get(key)
        if isinstance(below, dict) and isinstance(value, dict):
            merged[key] = _merged(below, value)
        else:
            merged[key] = value
    return merged


def load_extended(
    path: Path, chain: tuple[Path, ...] = ()
) -> tuple[dict[str, object], tuple[Path, ...]]:
    """A run config file as one mapping, and the files read for it (this one
    first, then each it extends). With `extends: <file>`, that file is
    loaded first (relative paths against the harness checkout, where
    config/ is; it may extend another in turn) and this one is merged over
    it; the `extends` key itself is dropped, so the effective config is
    complete without it. A cycle, a missing file, text that is not YAML or
    not a mapping is a ValueError naming the files."""
    path = path.resolve()
    if path in chain:
        raise ValueError(
            "run config extends cycle: " + " -> ".join(str(p) for p in (*chain, path))
        )
    if not path.is_file():
        if chain:
            raise ValueError(f"{chain[-1]}: extends {path}, which does not exist")
        raise ValueError(f"run config {path} does not exist")
    try:
        # YAML 1.2 booleans, as --override values are read (cli/override).
        loaded = load_yaml(path.read_text())
    except yaml.YAMLError as exc:
        raise ValueError(f"run config {path} is not valid YAML ({exc})") from exc
    if not isinstance(loaded, dict):
        raise ValueError(f"run config {path} is not a mapping")
    if RUN_CONFIG_CONVENTIONS.extends not in loaded:
        return loaded, (path,)
    base = loaded.pop(RUN_CONFIG_CONVENTIONS.extends)
    if not isinstance(base, str) or not base.strip():
        raise ValueError(
            f"{RUN_CONFIG_CONVENTIONS.extends}: {path} must name one run config file path, got {base!r}"
        )
    base_path = Path(base).expanduser()
    if not base_path.is_absolute():
        base_path = IDENTITY_CONVENTIONS.harness_root / base_path
    below, files = load_extended(base_path, (*chain, path))
    return _merged(below, loaded), (path, *files)


def search_path_value(paths: list[Path]) -> str:
    """ASSAY_SUITE_CONFIG_SEARCH_PATH's os.pathsep-joined form."""
    return os.pathsep.join(str(path) for path in paths)
