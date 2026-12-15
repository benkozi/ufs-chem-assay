"""One shell script per stage per application — per session for the
harness and resume stages — rendered from a RunConfig.

The scripts are the deliverable as much as their execution: they are written
under <root_dir>/runs/<run id>/scripts/ for review, `--dry-run` stops after rendering, and
the Ursa runbook (docs/ursa-runbook.md) is the same commands by hand — when
one changes, the other does. Every stage runs where the CLI runs; under the
slurm runtime the harness stage's pytest session submits every driver job
at once and, with harness.submit_only, stops there: the resume stage
(rendered beside it, run by `ufs-chem-assay watch` or `--stage resume`)
reopens the session's root and evaluates the finished jobs. Paths and
values are shell-quoted. The source and build bodies are the application
adapter's; the data, harness and resume stages are shared — one export
block per session, rendered from the settings' field names, precedes the
harness's `fetch` (data: one block per session) and its pytest session
(harness, resume), so all resolve the same suites — with an adapter hook
for application-specific data lines.
"""

from __future__ import annotations

import shlex
from enum import StrEnum
from pathlib import Path, PurePosixPath

from pydantic import ConfigDict, Field

from applications.base import (
    Application,
    ApplicationRunSection,
    ApplicationSettings,
    BuildNode,
    CMakeRunSection,
    RunConfigView,
    Stage,
    TestPlan,
    TestsSection,
)
from cli.layout import LAYOUT_CONVENTIONS
from cli.run_config import (
    ResolvedSession,
    RunConfig,
    search_path_value,
)
from identity import IDENTITY_CONVENTIONS
from lmod import LMOD_CONVENTIONS, module_lines
from models.base import StrictModel
from models.conventions import CONVENTIONS
from platforms import Runtime
from runner import (
    RUNNER_CONVENTIONS,
    docker_prefix,
    render_job_script,
    sbatch_directives,
)
from settings import Settings


class StageConventions(StrictModel):
    """How stage scripts are named, numbered and written."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    driver_combos: str = Field(
        "src/tests/test_driver_combos.py",
        description="The driver tests' module, checkout-relative",
    )
    shebang: str = Field(
        "#!/bin/bash",
        description="Every stage script's first line",
    )
    build_ok_marker: str = Field(
        ".assay-build-ok",
        description=(
            "The file a build stage leaves in its build directory once the build "
            "succeeded"
        ),
    )
    settings_not_mirrored: frozenset[str] = Field(
        frozenset(
            {
                "application",  # the applications: map's keys
                "platform",  # top level
                "baseline_root_dir",  # baselines.root_dir
                "enable_baseline_comparisons",  # baselines.enabled
                "baseline_store",  # baselines.store
                "baseline_atol",  # baselines.atol
                "baseline_rtol",  # baselines.rtol
                "sbatch_args",  # slurm: (account, qos, partition, ntasks, cpus, extra_args)
                "srun_args",  # slurm: (ntasks, srun_args)
                "slurm_queue_wait_s",  # slurm.queue_wait_s
                "slurm_poll_s",  # slurm.poll_s
                "job_env",  # harness.env under the slurm runtime
                "input_search_path",  # data.input_search_path
                "output_store",  # outputs.store
                "cartopy_data_dir",  # data.cartopy_dir
            }
        ),
        description=(
            "Harness settings that the harness: section does not mirror one-to-one: "
            "top-level keys, the baselines: section, and the slurm/env-derived ones."
        ),
    )
    harness_venv_off: list[str] = Field(
        [
            (
                'if [ -n "${VIRTUAL_ENV:-}" ]; then _venv_bin=":$VIRTUAL_ENV/bin:"; '
                'PATH=":$PATH:"; PATH="${PATH//"$_venv_bin"/:}"; PATH="${PATH#:}"; '
                'PATH="${PATH%:}"; unset _venv_bin; fi'
            ),
            "unset VIRTUAL_ENV CONDA_PREFIX",
        ],
        description=(
            "The first lines of every build stage, test stage and test job: leave the "
            "harness's venv before anything of the application's runs. `uv run` "
            "exports VIRTUAL_ENV and puts <venv>/bin first on PATH, every stage script"
            " (and, through sbatch, every test job) inherits both, and `module reset` "
            "touches neither. CMake projects read them: HELM's AXIS prepends "
            "$CONDA_PREFIX, else $VIRTUAL_ENV, to CMAKE_PREFIX_PATH, so every "
            "find_package after it searched the harness venv first. The harness's own "
            "`uv run --no-sync` lines later in a script need neither: uv finds the "
            "project venv from the checkout. The entry is matched through a variable: "
            "a `/` in the pattern itself would end it, even quoted."
        ),
    )
    application_stages: frozenset[Stage] = Field(
        frozenset({Stage.BUILD, Stage.TEST}),
        description="The stages whose scripts build or run the application itself.",
    )
    deps_manifest: Path = Field(
        Path("deps") / "manifest.txt",
        description=(
            "Where a model's fetch script lists what it fetched, under its checkout: "
            "one row per source (name, repository, ref, commit)."
        ),
    )
    disconnected: str = Field(
        "-DFETCHCONTENT_FULLY_DISCONNECTED",
        description="The CMake argument that keeps FetchContent from going online",
    )
    per_session: frozenset[Stage] = Field(
        frozenset({Stage.HARNESS, Stage.RESUME}),
        description=(
            "The stages rendered once per session (the others once per application)."
        ),
    )
    script_index: dict[Stage, int] = Field(
        {
            Stage.SOURCE: 1,
            Stage.BUILD: 2,
            Stage.DATA: 3,
            Stage.TEST: 4,
            Stage.HARNESS: 5,
            Stage.RESUME: 6,
        },
        description=(
            "Script file numbering (<NN>-<stage>-...): fixed slots, so the harness "
            "stage is always 05 and its resume half 06. The application's own tests "
            'hold slot 04 — the number says "after the build", though the stage runs '
            "before the data stage (execution order is the Stage enum's, not the "
            "slots')."
        ),
    )
    tests_mount: PurePosixPath = Field(
        PurePosixPath("/assay-tests"),
        description=(
            "Where a tests root is mounted in the application's image (docker runtime)."
        ),
    )
    clock: str = Field(
        "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
        description=(
            "The shell expression a script stamps its clock lines with (UTC, ISO 8601)"
        ),
    )


STAGE_CONVENTIONS = StageConventions()


class ShellScript(StrictModel):
    """A rendered stage script: its name and full text."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(
        description=(
            "Stage name, application-qualified — <stage>-<application> — then "
            "toolchain-qualified for a config built with one, then "
            "session-qualified for the per-session stages of a named session: "
            "<stage>-<application>[-<toolchain>][-<session>] (stage_name)"
        )
    )
    text: str = Field(description="Complete bash source, shebang included")
    attachments: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Files written beside the script under its stem, by suffix: the test "
            "stage's Slurm job script (.sbatch), so a dry run shows the whole job"
        ),
    )


def q(value: object) -> str:
    return shlex.quote(str(value))


def harness_paths(paths: list[Path]) -> list[Path]:
    """Run-config module directories as the scripts name them: an absolute
    entry as written, a relative one under the harness checkout
    (`modulefiles` is the harness's own UFS modulefiles)."""
    return [
        path if path.is_absolute() else IDENTITY_CONVENTIONS.harness_root / path
        for path in paths
    ]


def module_block(
    config: RunConfigView, checkout: Path, section: ApplicationRunSection
) -> list[str]:
    """Load the application's modulefile in this shell — only where compiled
    code runs in-process (the build stage): the platform's purge or reset,
    the section's module_env exports, its modulepath (default: the
    checkout's own modulefiles), the load. Returns `[]` when no modulefile
    is configured. The job scripts render the same block from the settings
    the harness stage exports (runner.py)."""
    if section.modulefile is None:
        return []
    return module_lines(
        init=config.module_init,
        env=section.module_env,
        paths=harness_paths(section.modulepath) or [checkout / "modulefiles"],
        modulefile=section.modulefile,
    )


def toolchain_probe(section: ApplicationRunSection, default: str) -> str:
    """The build stage's `which` line: the section's toolchain_tools when it
    names any, else the adapter's `default` probe."""
    if not section.toolchain_tools:
        return default
    return "which " + " ".join(q(tool) for tool in section.toolchain_tools)


def gate_lines(log: Path, gates: list[str]) -> list[str]:
    """Two lines per configure gate: fail the stage, naming the gate, when
    the configure log does not match it (grep -E); then print the matching
    lines so the stage log shows what satisfied it."""
    lines: list[str] = []
    for gate in gates:
        message = q(f"configure gate failed: {gate}")
        lines += [
            f"grep -Eq {q(gate)} {q(log)} || {{ echo {message} >&2; exit 1; }}",
            f"grep -E {q(gate)} {q(log)}",
        ]
    return lines


class OfflineBuild(StrictModel):
    """What a CMake build changes for the compute-node probe, where nothing
    can be fetched, and how the login node then finishes it for the tests."""

    args: list[str] = Field(description="The compute-node configure's arguments")
    note: str = Field(description="One line for the log: what is off and why")
    finish_args: list[str] = Field(
        description=(
            "The login-node finish's configure arguments (rendered with "
            "tests.enabled): what the probe turned off, back on"
        )
    )
    finish_note: str = Field(description="One line for the log: what the finish adds")


def _cmake_body(
    config: RunConfigView,
    section: ApplicationRunSection,
    *,
    module_dir: Path,
    source: Path,
    build: Path,
    cmake_args: list[str],
    targets: list[str],
    build_jobs: int,
    gates: list[str],
    default_probe: str,
    log_name: str,
    prepare: list[str] | None = None,
    pre_configure: list[str] | None = None,
) -> list[str]:
    """Shared shell lines for CMake setup, configure, gates, and parallel build."""
    log = build / log_name
    # The toolchain's MPI launcher last, as the shell words they are
    # (one resolves a path where this line runs): never quoted here.
    command = " ".join(
        [
            f"cmake -S {q(source)} -B {q(build)}",
            *(q(arg) for arg in cmake_args),
            *config.mpi_configure_args(),
        ]
    )
    compile_targets = " ".join(
        [
            f"cmake --build {q(build)}",
            *(f"--target {q(target)}" for target in targets),
            f"--parallel {build_jobs}",
        ]
    )
    return [
        *module_block(config, module_dir, section),
        toolchain_probe(section, default_probe),
        f"mkdir -p {q(build)}",
        *(prepare or []),
        *(pre_configure or []),
        f"{command} 2>&1 | tee {q(log)}",
        *gates,
        compile_targets,
    ]


def cmake_stage(
    config: RunConfigView,
    section: ApplicationRunSection,
    *,
    module_dir: Path,
    source: Path,
    build: Path,
    cmake_args: list[str],
    targets: list[str],
    build_jobs: int,
    gates: list[str],
    default_probe: str,
    offline: OfflineBuild | None = None,
    prepare: list[str] | None = None,
) -> list[str]:
    """The build stage of a CMake application: on the login node, one
    configure with `cmake_args`, teed to <build>/configure.log, the `gates`,
    and the build. On a compute node (rendered into its own `.sbatch` job by
    `render_stage`), the same pure shell lines without `srun` prefixes, using
    `offline.args` when the application must turn something off to configure
    without a network (a two-phase login-node finish, if any, is rendered
    separately via `cmake_finish_lines` / `render_build_finish`)."""
    compute = (
        config.runtime is Runtime.SLURM and section.build_node is BuildNode.COMPUTE
    )
    banner = "build node: compute" if compute else "build node: login"
    active_args = cmake_args if not compute or offline is None else offline.args
    pre_configure = (
        [f"echo {q(offline.note)}"] if compute and offline is not None else None
    )
    return [
        f"echo {q(banner)}",
        *_cmake_body(
            config,
            section,
            module_dir=module_dir,
            source=source,
            build=build,
            cmake_args=active_args,
            targets=targets,
            build_jobs=build_jobs,
            gates=gates,
            default_probe=default_probe,
            log_name="configure.log",
            prepare=prepare,
            pre_configure=pre_configure,
        ),
    ]


def cmake_finish_lines(
    config: RunConfigView,
    section: ApplicationRunSection,
    *,
    module_dir: Path,
    source: Path,
    build: Path,
    targets: list[str],
    build_jobs: int,
    gates: list[str],
    default_probe: str,
    offline: OfflineBuild,
    prepare: list[str] | None = None,
) -> list[str]:
    """Login-node finish after an offline compute-node build: re-configure
    into the same build directory with `offline.finish_args` teed to
    `<build>/configure-finish.log`, check `gates`, and compile `targets`."""
    return [
        f"echo {q(offline.finish_note)}",
        *_cmake_body(
            config,
            section,
            module_dir=module_dir,
            source=source,
            build=build,
            cmake_args=offline.finish_args,
            targets=targets,
            build_jobs=build_jobs,
            gates=gates,
            default_probe=default_probe,
            log_name="configure-finish.log",
            prepare=prepare,
        ),
    ]


def ctest_plan(tests: TestsSection, junit: str, build_dir: str = "build") -> TestPlan:
    """A CMake application's own tests: ctest over the build directory
    (`build_dir`, under the checkout: build, or build-<variant>), from the
    checkout root, with the section's labels, filter and parallelism. Every
    MPI test launches its own ranks (the launcher is baked in at configure
    time), so ctest itself is never behind one."""
    words = ["ctest", "--test-dir", build_dir, "--output-on-failure"]
    words += ["--output-junit", junit]
    if tests.labels is not None:
        words += ["-L", q(tests.labels)]
    if tests.filter is not None:
        words += ["-R", q(tests.filter)]
    if tests.parallel is not None:
        words += ["-j", str(tests.parallel)]
    return TestPlan(
        requires=f"{build_dir}/CTestTestfile.cmake", command=" ".join(words)
    )


def source_lines(
    checkout: Path,
    section: ApplicationRunSection,
    *,
    recurse_submodules: bool = False,
    extra_checks: list[str] | None = None,
) -> list[str]:
    """Clone or update an application checkout from `section`. A ref that is
    a commit (section.commit) is a pin: checked out detached and never
    pulled, and an existing clone that is used as-is must already be at it —
    a config that pins a commit does not build another one silently. An
    update is from git_url: the clone's remote is set to it first, because
    the checkout is the application's whatever the repository, and a clone
    made from another one (the upstream, before git_url moved to a fork)
    would otherwise be updated from where it was cloned. For the same reason
    an update syncs the submodules' remotes to the checkout's .gitmodules
    before updating them."""
    clone = q(checkout)
    commit = section.commit
    fetch = [
        f"  git -C {clone} remote set-url origin {q(section.git_url)}",
        f"  git -C {clone} fetch origin",
    ]
    submodules = (
        [f"  git -C {clone} submodule update --init --recursive"]
        if recurse_submodules
        else []
    )
    # An existing clone keeps each submodule's remote from when it was first
    # initialized: sync it to the checkout's .gitmodules, so a submodule moved
    # to a fork is fetched from the fork.
    sync = (
        [f"  git -C {clone} submodule sync --recursive"] if recurse_submodules else []
    )
    lines = [f"if [ ! -d {clone}/.git ]; then"]
    if commit is None:
        ref = q(section.ref)
        flag = "--recurse-submodules " if recurse_submodules else ""
        lines.append(f"  git clone {flag}--branch {ref} {q(section.git_url)} {clone}")
        update = [
            *fetch,
            f"  git -C {clone} checkout {ref}",
            f"  git -C {clone} pull --ff-only origin {ref}",
            *sync,
            *submodules,
        ]
        as_is: list[str] = []
    else:
        # The submodules after the checkout: the commit's, not the ones of
        # the branch a clone starts on.
        checkout_commit = [f"  git -C {clone} checkout --detach {commit}", *submodules]
        lines += [f"  git clone {q(section.git_url)} {clone}", *checkout_commit]
        update = [
            *fetch,
            f"  git -C {clone} checkout --detach {commit}",
            *sync,
            *submodules,
        ]
        message = (
            "%s is at %s and the run config pins %s: set update_source: true "
            "to check the pin out, or move the checkout to it yourself\\n"
        )
        as_is = [
            f'  head="$(git -C {clone} rev-parse HEAD)"',
            f'  if [ "$head" != {commit} ]; then',
            f'    printf {q(message)} {clone} "$head" {commit} >&2; exit 1',
            "  fi",
        ]
    lines.append("else")
    if section.update_source:
        lines += update
    else:
        lines += [f"  echo {q(f'using existing clone at {checkout} as-is')}", *as_is]
    lines.append("fi")
    if extra_checks:
        lines += extra_checks
    lines.append(f"git -C {clone} log -1 --oneline")
    return lines


def fetch_deps_lines(checkout: Path, script: str) -> list[str]:
    """The source stage's lines under an application's `fetch_deps`: run the
    model's own fetch script (`script`, relative to the checkout), which
    puts dependency sources in <checkout>/deps where the model's CMake reads
    them by itself, then print the manifest it wrote, so the stage log has
    the commit of each. A checkout from before the script fails by name."""
    path = checkout / script
    missing = (
        f"{script} is not in {checkout}: fetch_deps needs a commit that has the script"
    )
    return [
        f"if [ ! -f {q(path)} ]; then",
        f"  echo {q(missing)} >&2; exit 1",
        "fi",
        f"bash {q(path)}",
        f"cat {q(checkout / STAGE_CONVENTIONS.deps_manifest)}",
    ]


def disconnected_arg(*, offline: bool) -> str:
    """The configure argument that tells FetchContent whether this configure
    has a network: ON where it has none, so a source the fetch script did
    not bring stops the configure at once instead of waiting on a download;
    OFF where it has one, said out loud because the build directory's cache
    keeps the last value given."""
    return f"{STAGE_CONVENTIONS.disconnected}={'ON' if offline else 'OFF'}"


def modulefiles_lines(config: RunConfig) -> list[str]:
    """Bring the toolchain's fetched modulefiles (modulefiles_repo) to their
    ref: a sparse, shallow, blobless checkout of the one directory, cloned
    when missing and always fetched — the same lines serve a branch, a tag
    and a commit. The fetch is from origin, which is set to git_url each
    time: the checkout is named after the repository, so a fork has the same
    one, and a checkout made from another repository of that name would
    otherwise be fetched from where it was cloned. The commit goes to the
    stage log, so a run records which commit of the repository its
    environment came from. Nothing without a toolchain or without the key."""
    repo = config.modulefiles_repo
    directory = config.modulefiles_dir
    if repo is None or directory is None or config.toolchain is None:
        return []
    clone = q(directory)
    modulefile = f"{config.toolchains[config.toolchain].modulefile}.lua"
    missing = f"{modulefile} is not in {repo.subdir} of {repo.git_url} at {repo.ref}"
    sparse = "--no-checkout --depth 1 --filter=blob:none --sparse"
    return [
        f"if [ ! -d {clone}/.git ]; then",
        f"  git clone {sparse} {q(repo.git_url)} {clone}",
        "fi",
        f"git -C {clone} remote set-url origin {q(repo.git_url)}",
        f"git -C {clone} sparse-checkout set {q(repo.subdir)}",
        f"git -C {clone} fetch --depth 1 origin {q(repo.ref)}",
        f"git -C {clone} checkout --detach FETCH_HEAD",
        f"git -C {clone} log -1 --format={q('modulefiles: %H %cs %s')}",
        f"if [ ! -f {q(directory / repo.subdir / modulefile)} ]; then",
        f"  echo {q(missing)} >&2; exit 1",
        "fi",
    ]


def _source(
    config: RunConfig, app: Application, section: ApplicationRunSection
) -> list[str]:
    """The source stage: verify modulefiles_repo does not collide with this
    checkout, then return the adapter's own source lines."""
    directory = config.modulefiles_dir
    if directory is not None and directory == config.checkout_dir(app):
        raise ValueError(
            f"toolchains.{config.toolchain}.modulefiles_repo: its checkout "
            f"{directory} is also the checkout of {app.name}; the modulefiles "
            "are a sparse checkout of one directory and cannot share it"
        )
    return app.stage_lines(Stage.SOURCE, config, section)


def render_modulefiles(config: RunConfig) -> ShellScript | None:
    """Stand-alone script that fetches a toolchain's `modulefiles_repo`:
    None when the config has no toolchain or no `modulefiles_repo`."""
    if config.toolchain is None or config.modulefiles_repo is None:
        return None
    lines = [
        STAGE_CONVENTIONS.shebang,
        "set -euo pipefail",
        f'echo ">>> stage: modulefiles ({config.toolchain})"',
        *modulefiles_lines(config),
    ]
    return ShellScript(
        name=f"modulefiles-{config.toolchain}",
        text="\n".join(lines) + "\n",
    )


def render_build_finish(config: RunConfig, app: Application) -> ShellScript | None:
    """Login-node finish script for a two-phase compute build (e.g. CECE's
    test stack); None when the application has no finish lines for `config`."""
    section = config.applications[app.name]
    body = app.build_finish_lines(config, section)
    if not body:
        return None
    parts = ["build-finish", app.name, config.toolchain, section.build_name]
    name = "-".join(part for part in parts if part is not None)
    who = app.name
    if config.toolchain is not None:
        who = f"{who}, {config.toolchain}"
    if section.build_name is not None:
        who = f"{who}, {section.build_name}"
    lines = [
        STAGE_CONVENTIONS.shebang,
        "set -euo pipefail",
        f'echo ">>> stage: build-finish ({who})"',
        *STAGE_CONVENTIONS.harness_venv_off,
        *body,
    ]
    return ShellScript(name=name, text="\n".join(lines) + "\n")


def clean_python_env(
    config: RunConfigView, section: ApplicationRunSection
) -> list[str]:
    """The harness venv must never see the module environment (spack-stack
    sets PYTHONPATH to python3.11 site-packages that shadow the venv's
    numpy): undo any modules the calling shell had loaded, the platform's
    way (purge, or reset where purge strips the machine's own environment)."""
    if section.modulefile is None:
        return []
    return [
        LMOD_CONVENTIONS.lmod_init,
        f"module {config.module_init.value}",
        "unset PYTHONPATH",
    ]


def settings_mirror_fields() -> list[str]:
    """The Settings fields the harness: section mirrors, in Settings order."""
    return [
        name
        for name in Settings.model_fields
        if name not in STAGE_CONVENTIONS.settings_not_mirrored
    ]


def stage_name(
    stage: Stage,
    application: str,
    toolchain: str | None = None,
    session: str | None = None,
    build: str | None = None,
) -> str:
    """A rendered script's name (and its log's stem, after the slot number):
    <stage>-<application>[-<toolchain>][-<build>][-<session>] — the
    toolchain for a config built with one, the build variant for the build
    and test stages of one, the session for the per-session stages of a
    named session."""
    parts = [stage.value, application, toolchain, build, session]
    return "-".join(part for part in parts if part is not None)


def _env_value(value: object) -> str | None:
    """The export's value for one mirrored field; None means "not set"."""
    if value is None or value == "" or value == [] or value == {}:
        return None
    if isinstance(value, list):
        return q(search_path_value(value))
    if isinstance(value, dict):
        # NAME=VALUE pairs, each a shell word (ASSAY_JOB_ENV's spelling).
        return q(" ".join(q(f"{name}={item}") for name, item in value.items()))
    if isinstance(value, StrEnum):
        return q(value.value)
    return q(value)


def _exports(
    config: RunConfig,
    app: Application,
    section: ApplicationRunSection,
    session: ResolvedSession,
) -> list[tuple[str, str]]:
    """The environment the shared stages export for one session: the
    application's settings under its prefix, every mirrored harness setting
    under ASSAY_, the slurm bits, uv's cache, and the user's env — the
    per-session ones (timeout cap, job geometry, baselines) from the
    session's effective sections, the rest config-wide."""
    harness = session.harness
    slurm = session.slurm
    baselines = session.baselines
    runtime = session.harness.effective_runtime(config.runtime)
    prefix = app.env_prefix
    exports: list[tuple[str, str]] = [
        (f"{prefix}ROOT_DIR", q(config.checkout_dir(app)))
    ]
    for field in ApplicationSettings.model_fields:
        if field == "root_dir":
            continue
        setting: object = getattr(section, field)
        if field == "modulepath":
            # As the scripts name them: the jobs run from the checkout, not
            # from the harness.
            setting = harness_paths(section.modulepath)
        value = _env_value(setting)
        if value is not None:
            exports.append((f"{prefix}{field.upper()}", value))
    exports += [
        (CONVENTIONS.env_var("PLATFORM"), config.platform.value),
        (CONVENTIONS.env_var("RUNTIME"), runtime.value),
    ]
    for field in settings_mirror_fields():
        if field == "runtime":
            continue  # resolved above
        value = _env_value(getattr(harness, field))
        if value is not None:
            exports.append((CONVENTIONS.env_var(field), value))
    if runtime is Runtime.SLURM:
        assert slurm is not None, "slurm runtime needs a slurm: section"
        exports.append((CONVENTIONS.env_var("SBATCH_ARGS"), q(slurm.sbatch_args)))
        exports.append((CONVENTIONS.env_var("SRUN_ARGS"), q(slurm.srun_args_value)))
        exports.append(
            (CONVENTIONS.env_var("SLURM_QUEUE_WAIT_S"), str(slurm.queue_wait_s))
        )
        exports.append((CONVENTIONS.env_var("SLURM_POLL_S"), str(slurm.poll_s)))
        if harness.env:
            # The driver jobs' environment; the login-node shell never needs it.
            pairs = " ".join(f"{key}={value}" for key, value in harness.env.items())
            exports.append((CONVENTIONS.env_var("JOB_ENV"), q(pairs)))
    exports.append(
        (
            CONVENTIONS.env_var("ENABLE_BASELINE_COMPARISONS"),
            "true" if baselines.enabled else "false",
        )
    )
    if baselines.root_dir is not None:
        exports.append(
            (CONVENTIONS.env_var("BASELINE_ROOT_DIR"), q(baselines.root_dir))
        )
    exports.append((CONVENTIONS.env_var("BASELINE_STORE"), q(baselines.store)))
    exports.append((CONVENTIONS.env_var("OUTPUT_STORE"), q(config.outputs.store)))
    for tolerance, override in (
        ("ATOL", baselines.atol),
        ("RTOL", baselines.rtol),
    ):
        if override is not None:
            exports.append(
                (CONVENTIONS.env_var(f"baseline_{tolerance}"), str(override))
            )
    if config.data.input_search_path:
        # Where fetch links source-less inputs from (this machine's trees).
        exports.append(
            (
                CONVENTIONS.env_var("INPUT_SEARCH_PATH"),
                q(search_path_value(config.data.input_search_path)),
            )
        )
    exports.append(
        (CONVENTIONS.env_var("CARTOPY_DATA_DIR"), q(config.cartopy_data_dir))
    )
    exports.append(("PATH", '"$HOME/.local/bin:$PATH"'))
    exports.append(("UV_CACHE_DIR", q(config.uv_cache_dir)))
    if runtime is not Runtime.SLURM:
        # docker/native run the driver as a local process: env applies here.
        exports += [(key, q(value)) for key, value in harness.env.items()]
    return exports


def _pytest_stage(
    config: RunConfig,
    app: Application,
    section: ApplicationRunSection,
    session: ResolvedSession,
    *,
    resume: bool,
    graph_run_id: str | None,
) -> list[str]:
    """The harness stage's body, or the resume stage's: the same exports and
    cd, then the pytest session. The session's output root is new, under the
    graph run that starts it (`graph_run_id`, default the config's; a
    resume-only rerun names the harness node's run), so nothing is ever
    cleaned. The harness line carries --dry-run and --submit-only as
    configured; the resume line carries --resume on the same root and
    neither of those. The session flags
    (publish, record, upload, no_suite_update) and pytest_args appear on
    both: the submit session performs the start-of-session probes and defers
    the actions, and -k must select the same combinations in both halves."""
    harness = session.harness
    pytest_args = [
        f"--application={app.name}",
        f"--suite-config={harness.suite_config}",
    ]
    if resume:
        pytest_args.append("--resume")
    root = config.session_output_root(app, session, graph_run_id=graph_run_id)
    pytest_args.append(f"--combo-output-root={root}")
    if not resume:
        if harness.pytest_dry_run:
            pytest_args.append("--dry-run")
        if harness.submit_only:
            pytest_args.append("--submit-only")
    if harness.publish_baselines:
        pytest_args.append("--publish-baselines")
    if harness.no_suite_update:
        pytest_args.append("--no-suite-update")
    if harness.record_benchmarks:
        pytest_args.append("--record-benchmarks")
    if harness.upload_output:
        pytest_args.append("--upload-output")
    pytest_args += harness.pytest_args
    return [
        *clean_python_env(config, section),
        *(
            f"export {key}={value}"
            for key, value in _exports(config, app, section, session)
        ),
        f"cd {q(IDENTITY_CONVENTIONS.harness_root)}",
        f"uv run --no-sync pytest {STAGE_CONVENTIONS.driver_combos} "
        + " ".join(q(arg) for arg in pytest_args),
    ]


def _data(
    config: RunConfig,
    app: Application,
    section: ApplicationRunSection,
    shared: bool,
    sessions: list[ResolvedSession],
) -> list[str]:
    # The harness's own fetch, once per session under that session's exports
    # (so it resolves the same suites against the same checkout, with the
    # same baseline settings), from the harness checkout — sessions that
    # fetch the same thing fetch once; then whatever data lines the adapter
    # adds, and the harness-wide cartopy warm-up.
    lines = [*clean_python_env(config, section)]
    seen: set[tuple[tuple[tuple[str, str], ...], str]] = set()
    for session in sessions:
        exports = tuple(_exports(config, app, section, session))
        key = (exports, session.harness.suite_config)
        if key in seen:
            continue
        seen.add(key)
        lines += [
            *(f"export {key}={value}" for key, value in exports),
            f"cd {q(IDENTITY_CONVENTIONS.harness_root)}",
            (
                "uv run --no-sync ufs-chem-assay fetch "
                f"--application={app.name} --suite-config={q(session.harness.suite_config)}"
            ),
        ]
    lines += app.stage_lines(Stage.DATA, config, section)
    if shared and config.data.warm_cartopy:
        # The harness's own warm-up, so that it downloads into the directory
        # the session exports name (ASSAY_CARTOPY_DATA_DIR, above).
        snippet = "from plotting import warm_natural_earth; warm_natural_earth()"
        lines.append(f"uv run --no-sync python -c {q(snippet)}")
    return lines


def tests_enabled(config: RunConfig, app: Application) -> bool:
    """Whether `app` has a test stage in this run: its section's
    tests.enabled. ValueError when tests are enabled for an application that
    has no test suite of its own."""
    section = config.applications[app.name]
    if not section.tests.enabled:
        return False
    if app.test_plan(section, "junit") is None:
        raise ValueError(
            f"applications.{app.name}.tests.enabled is true, but {app.name} has no "
            "test suite of its own"
        )
    return True


def _harness_command(
    config: RunConfig, section: ApplicationRunSection, command: str
) -> list[str]:
    """One `ufs-chem-assay` subcommand from a stage script: the harness venv
    clean of the module environment, uv on the PATH with its cache, from the
    harness checkout — as the data stage calls `fetch`."""
    return [
        *clean_python_env(config, section),
        'export PATH="$HOME/.local/bin:$PATH"',
        f"export UV_CACHE_DIR={q(config.uv_cache_dir)}",
        f"cd {q(IDENTITY_CONVENTIONS.harness_root)}",
        f"uv run --no-sync ufs-chem-assay {command}",
    ]


def _begin_test_run(
    config: RunConfig, section: ApplicationRunSection, selection: str
) -> list[str]:
    """Start a test run made in place: `begin-tests` creates its directory
    (under the graph run, named by the id the scheduler exported, else a new
    one) and writes its ledger, and prints the directory, which the script
    keeps as $TEST_RUN_DIR (and its name as $TEST_RUN_ID)."""
    *setup, run = _harness_command(config, section, f"begin-tests {selection}")
    return [
        *setup,
        f'TEST_RUN_DIR="$({run})" || exit 1',
        'TEST_RUN_ID="$(basename "$TEST_RUN_DIR")"',
    ]


def _test(
    config: RunConfig, app: Application, section: ApplicationRunSection
) -> tuple[list[str], dict[str, str]]:
    """The test stage's body and attachments: the application's own tests
    against the build the build stage left — never a compile. A guard that
    the test stack exists, then the launch for the runtime. slurm: one job
    (rendered beside the script as its .sbatch, the test command directly on
    the node — the test runner launches the MPI ranks itself), submitted
    through `submit-tests` (by the scheduler itself under `run`), which
    makes the test run's directory and records the job there; the stage
    returns at once and `watch` evaluates. native, docker and a
    self-scheduled application: `begin-tests` starts the test run (its
    directory and ledger), the command runs in place with its output teed
    to the run's directory between tic/toc lines, then `evaluate-tests`
    records the verdict and the stage exits with the tests' status. Every
    test run has its own directory under the graph run:
    runs/<run id>/tests/[<toolchain>/]<application>[/<build>]/<test run id>/."""
    if not tests_enabled(config, app):
        raise ValueError(
            f"applications.{app.name}.tests.enabled is false: there is no test "
            "stage to render"
        )
    tests = section.tests
    checkout = config.checkout_dir(app)
    lane = config.tests_lane_dir(app)
    stem = CONVENTIONS.tests_stem
    out = f'"$TEST_RUN_DIR"/{stem}.out'
    runtime = config.runtime
    selection = f"--root-dir {q(config.root_dir)} --application {q(app.name)}"
    if config.run_id is not None:
        # The harness command reads this run's effective config, whatever
        # run graph.json names by the time it runs.
        selection += f" --run-id {q(config.run_id)}"
    if config.toolchain is not None:
        selection += f" --toolchain {q(config.toolchain)}"
    if section.build_name is not None:
        selection += f" --build {q(section.build_name)}"

    def plan_for(junit: str) -> str:
        plan = app.test_plan(section, junit)
        assert plan is not None  # tests_enabled checked
        return plan.command

    required = app.test_plan(section, "junit")
    assert required is not None
    missing = (
        f"no tests built ({checkout / required.requires} is missing): the build "
        f"stage builds the test stack when applications.{app.name}.tests.enabled "
        "is true"
    )
    guard = (
        f"[ -f {q(checkout / required.requires)} ] || "
        f"{{ echo {q(missing)} >&2; exit 1; }}"
    )
    if required.self_scheduled:
        custom = app.self_scheduled_test_lines(
            config,
            section,
            run_dir='"$TEST_RUN_DIR"',
            out=out,
            selection=selection,
            test_run='--test-run-id "$TEST_RUN_ID"',
            account=config.slurm.account if config.slurm is not None else None,
            harness_command=lambda cmd: _harness_command(config, section, cmd),
        )
        assert custom, (
            f"{app.name}: TestPlan(self_scheduled=True) requires "
            "self_scheduled_test_lines()"
        )
        return [guard, *_begin_test_run(config, section, selection), *custom], {}
    exports = {name: q(value) for name, value in tests.env.items()}

    if runtime is Runtime.SLURM:
        assert config.slurm is not None, "slurm runtime needs a slurm: section"
        job = render_job_script(
            job_name="-".join(
                part
                for part in (
                    IDENTITY_CONVENTIONS.harness_name,
                    "tests",
                    app.name,
                    config.toolchain,
                    section.build_name,
                )
                if part is not None
            ),
            # submit-tests passes the test run's own --output directory.
            out_path=lane / f"{stem}-%j.out",
            root_dir=checkout,
            minutes=tests.minutes,
            directives=sbatch_directives(
                config.slurm.job_args(ntasks=tests.ntasks, cpus=tests.cpus)
            ),
            # submit-tests runs under `uv run`: the job inherits its venv.
            module_lines=[
                *STAGE_CONVENTIONS.harness_venv_off,
                *module_block(config, checkout, section),
            ],
            env=exports,
            command=plan_for(
                f'{q(lane)}/"${{{LAYOUT_CONVENTIONS.test_run_id_env}:?set by submit-tests}}"/'
                f'{stem}-"$SLURM_JOB_ID".xml'
            ),
            srun_args="",
            template_text=RUNNER_CONVENTIONS.tests_template_path.read_text(),
        )
        lines = [guard, *_harness_command(config, section, f"submit-tests {selection}")]
        return lines, {".sbatch": job}

    if runtime is Runtime.DOCKER:
        settings = (
            app.settings_model(root_dir=checkout)
            if section.docker_image is None
            else app.settings_model(
                root_dir=checkout, docker_image=section.docker_image
            )
        )
        # The lane's directory mounted (its path is known now; the run's
        # name is not until begin-tests): the report lands in the run's.
        prefix = docker_prefix(
            settings,
            app.container_workdir,
            output_mount=(lane, STAGE_CONVENTIONS.tests_mount),
        )
        inside = [f"{name}={value}" for name, value in exports.items()]
        command = " ".join(
            [
                *(q(part) for part in prefix),
                *(["env", *inside] if inside else []),
                plan_for(
                    f'{q(STAGE_CONVENTIONS.tests_mount)}/"$TEST_RUN_ID"/{stem}.xml'
                ),
            ]
        )
        setup: list[str] = []
    else:
        launcher = f"{config.harness.launcher} " if config.harness.launcher else ""
        command = launcher + plan_for(f'"$TEST_RUN_DIR"/{stem}.xml')
        setup = [
            *module_block(config, checkout, section),
            *(f"export {name}={value}" for name, value in exports.items()),
            f"cd {q(checkout)}",
        ]
    lines = [
        guard,
        *_begin_test_run(config, section, selection),
        *setup,
        "status=0",
        f'echo "tic: {STAGE_CONVENTIONS.clock}" | tee {out}',
        f"{command} 2>&1 | tee -a {out} || status=$?",
        f'echo "toc: {STAGE_CONVENTIONS.clock}" | tee -a {out}',
        *_harness_command(
            config,
            section,
            f'evaluate-tests {selection} --test-run-id "$TEST_RUN_ID" '
            '--exit-status "$status"',
        ),
        'exit "$status"',
    ]
    return lines, {}


def _build(
    config: RunConfig, app: Application, section: ApplicationRunSection, name: str
) -> tuple[list[str], dict[str, str]]:
    """The build stage's body and attachments: on a login node (or non-Slurm
    runtime), the adapter's lines directly; on a compute node under Slurm,
    the adapter's lines rendered as a pure-node `.sbatch` attachment and a
    thin manual-submission wrapper as the `.sh` body."""
    body = app.stage_lines(Stage.BUILD, config, section)
    if (
        config.runtime is not Runtime.SLURM
        or section.build_node is not BuildNode.COMPUTE
    ):
        return body, {}
    assert config.slurm is not None, "slurm runtime needs a slurm: section"
    cpus = section.build_jobs if isinstance(section, CMakeRunSection) else 1
    stem = f"{STAGE_CONVENTIONS.script_index[Stage.BUILD]:02d}-{name}"
    layout = config.layout
    logs_dir = layout.logs_dir
    scripts_dir = layout.scripts_dir
    checkout = config.checkout_dir(app)
    job = render_job_script(
        job_name="-".join(
            part
            for part in (
                IDENTITY_CONVENTIONS.harness_name,
                "build",
                app.name,
                config.toolchain,
                section.build_name,
            )
            if part is not None
        ),
        out_path=logs_dir / f"{stem}-%j.log",
        root_dir=checkout,
        minutes=section.build_minutes,
        directives=sbatch_directives(config.slurm.job_args(ntasks=1, cpus=cpus)),
        module_lines=STAGE_CONVENTIONS.harness_venv_off,
        env={},
        command="\n".join(body),
        srun_args="",
        template_text=RUNNER_CONVENTIONS.build_template_path.read_text(),
        extra={
            "marker_path": q(
                checkout / section.build_dirname / STAGE_CONVENTIONS.build_ok_marker
            )
        },
    )
    wrapper = [
        f"mkdir -p {q(checkout)} {q(logs_dir)}",
        f"sbatch --parsable {q(scripts_dir / f'{stem}.sbatch')}",
    ]
    return wrapper, {".sbatch": job}


def _required_session(
    config: RunConfig, session: ResolvedSession | None
) -> ResolvedSession:
    """The session a per-session stage renders: the given one, or the
    nameless implicit session of a config without sessions:."""
    if session is not None:
        return session
    if config.sessions:
        names = ", ".join(config.sessions)
        raise ValueError(
            f"the run config names sessions ({names}); the harness and resume "
            "stages render one session at a time"
        )
    return config.resolved_sessions()[0]


def render_stage(
    stage: Stage,
    config: RunConfig,
    app: Application,
    session: ResolvedSession | None = None,
    *,
    shared_data: bool = True,
    sessions: list[ResolvedSession] | None = None,
    graph_run_id: str | None = None,
) -> ShellScript:
    """The stand-alone script for one stage of one application — of one
    session for the per-session stages (harness, resume): shebang, strict
    mode, banner, body. Modules are loaded only by the build body and by the
    job script; the build and test stages first leave the harness's venv
    (STAGE_CONVENTIONS.harness_venv_off). `session`: required when the config names sessions, implied
    otherwise; the resume stage needs the session's harness.submit_only.
    `sessions`: the sessions the data stage fetches for (default: all).
    `graph_run_id`: the graph run whose sessions directory holds a
    per-session stage's output root (default: the config's run).
    `shared_data`: render the harness-wide data lines (the cartopy cache) —
    once per run, under the first application."""
    if stage not in app.stages:
        mine = ", ".join(s.value for s in Stage if s in app.stages)
        raise ValueError(
            f"{app.name} takes no part in the {stage.value} stage (its stages: {mine})"
        )
    section = config.applications[app.name]
    who = app.name
    attachments: dict[str, str] = {}
    if stage in STAGE_CONVENTIONS.per_session:
        session = _required_session(config, session)
        if stage is Stage.RESUME and not session.harness.submit_only:
            raise ValueError("resume is rendered only with harness.submit_only: true")
        body = _pytest_stage(
            config,
            app,
            section,
            session,
            resume=stage is Stage.RESUME,
            graph_run_id=graph_run_id,
        )
        name = stage_name(stage, app.name, config.toolchain, session.name)
        if session.name is not None:
            who = f"{app.name}/{session.name}"
    elif stage is Stage.DATA:
        body = _data(
            config,
            app,
            section,
            shared_data,
            config.resolved_sessions() if sessions is None else sessions,
        )
        name = stage_name(stage, app.name, config.toolchain)
    elif stage is Stage.TEST:
        body, attachments = _test(config, app, section)
        name = stage_name(stage, app.name, config.toolchain, build=section.build_name)
    elif stage is Stage.SOURCE:
        body = _source(config, app, section)
        name = stage_name(stage, app.name, config.toolchain, build=section.build_name)
    else:
        name = stage_name(stage, app.name, config.toolchain, build=section.build_name)
        body, attachments = _build(config, app, section, name)
    if config.toolchain is not None:
        who = f"{who}, {config.toolchain}"
    if section.build_name is not None:
        who = f"{who}, {section.build_name}"
    lines = [
        STAGE_CONVENTIONS.shebang,
        "set -euo pipefail",
        f'echo ">>> stage: {stage.value} ({who})"',
        *(
            STAGE_CONVENTIONS.harness_venv_off
            if stage in STAGE_CONVENTIONS.application_stages
            else []
        ),
        *body,
    ]
    return ShellScript(name=name, text="\n".join(lines) + "\n", attachments=attachments)
