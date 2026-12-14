"""The ufs-weather-model adapter's side of `ufs-chem-assay run`: its run-config
section, source stage (recursive clone + optional CECE/CATChem offline
`fetch_deps`), and self-scheduled `tests/rt.sh` test plan."""

from __future__ import annotations

import re
from collections.abc import Callable
from enum import StrEnum, unique
from pathlib import Path
from typing import Literal, Self

from pydantic import ConfigDict, Field, ValidationInfo, field_validator, model_validator

from applications.base import (
    ApplicationRunSection,
    RunConfigView,
    Stage,
    TestPlan,
    _as_exports,
)
from cli.stages import fetch_deps_lines, q, source_lines
from models.base import StrictModel
from models.suite_config import BiasColorScale
from platforms import Runtime


@unique
class WmCompiler(StrEnum):
    """Compilers supported by `ufs-weather-model` `tests/rt.conf`."""

    ONEAPI = "oneapi"
    INTEL = "intel"
    GNU = "gnu"


class WmCliConventions(StrictModel):
    """Fixed paths and validation patterns for the `ufs-weather-model` adapter."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    target_name_pattern: str = Field(
        default=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$",
        description="Regex matching valid ufs-weather-model rt.conf target names",
    )
    cece_submodule: Path = Field(
        default=Path("CECE"),
        description="Checkout-relative path to the CECE git submodule",
    )
    catchem_submodule: Path = Field(
        default=Path("CATChem"),
        description="Checkout-relative path to the CATChem git submodule",
    )
    cece_fetch_script: str = Field(
        default="scripts/fetch_deps.sh",
        description="CECE submodule-relative path to the offline dependency fetch script",
    )
    catchem_fetch_script: str = Field(
        default="util/fetch_deps.sh",
        description="CATChem submodule-relative path to the offline dependency fetch script",
    )


WM_CLI_CONVENTIONS = WmCliConventions()


class WmComparisonSection(StrictModel):
    """`applications.ufs-weather-model.comparison`: the harness's own
    comparison of a kept rt.sh run directory against the baseline directory
    rt.sh used, reported beside rt.sh's verdict and never changing it."""

    enabled: bool = Field(
        default=True,
        description="Compare when rt.sh kept its run directories (keep_rundir) and compared (not skip_baseline)",
    )
    atol: float = Field(
        default=0.0,
        ge=0,
        description="Absolute tolerance of the within_tolerance answer reported beside the exact verdict",
    )
    rtol: float = Field(
        default=0.0,
        ge=0,
        description="Relative tolerance (x |baseline|) of the within_tolerance answer",
    )
    baseline_dir: Path | None = Field(
        default=None,
        description=(
            "A baseline root to compare against instead of rt.sh's RTPWD, laid out "
            "like it (<baseline_dir>/<CNTL_DIR>_<compiler>/); `~` is expanded. "
            "Kind `override`; rt.sh's own directory is still recorded"
        ),
    )
    against_staged_when_creating: bool = Field(
        default=False,
        description=(
            "With create_baseline (-c), where rt.sh compares nothing, compare "
            "against the staged baseline rt.sh's log names"
        ),
    )
    report_top_variables: int = Field(
        default=5, ge=1, description="Variables per differing file that `report` prints"
    )
    plot: Literal["off", "differing"] = Field(
        default="off",
        description="differing: a bias plot per differing variable over the plot threshold",
    )
    plot_atol: float = Field(
        default=0.0,
        ge=0,
        description="Plot when max_abs_diff > plot_atol + plot_rtol * baseline_abs_max",
    )
    plot_rtol: float = Field(
        default=0.0, ge=0, description="The relative part of the plot threshold"
    )
    plot_scale: BiasColorScale = Field(
        default=BiasColorScale.symlog,
        description=(
            "Bias-map color scale: symlog (the default; differences down to "
            "max |diff| / 10**plot_decades stay visible beside a few hotspot "
            "cells) or linear (symmetric at the exact max |diff|)"
        ),
    )
    plot_decades: int = Field(
        default=4,
        ge=1,
        description="symlog: the linear core is max |diff| / 10**plot_decades",
    )
    plot_max_variables: int = Field(
        default=10,
        ge=1,
        description="Plots per member at most, the largest max_abs_diff first",
    )

    @field_validator("baseline_dir", mode="before")
    @classmethod
    def _expand_home(cls, value: object) -> object:
        if isinstance(value, str | Path):
            return Path(value).expanduser()
        return value

    @model_validator(mode="after")
    def _override_or_staged(self) -> Self:
        if self.baseline_dir is not None and self.against_staged_when_creating:
            raise ValueError(
                "comparison: baseline_dir and against_staged_when_creating together "
                "are a mistake (the override wins); choose one"
            )
        return self


class UfsWeatherModelRunSection(ApplicationRunSection):
    """Run-config section for `applications.ufs-weather-model`."""

    fetch_deps: bool = Field(
        default=False,
        description=(
            "true: the source stage runs CECE/scripts/fetch_deps.sh and "
            "CATChem/util/fetch_deps.sh (of those in required_submodules) on "
            "the login node so rt.sh's offline compute-node compile succeeds "
            "against spack-stack 2.1.1"
        ),
    )
    required_submodules: list[Path] = Field(
        default_factory=lambda: [
            WM_CLI_CONVENTIONS.cece_submodule,
            WM_CLI_CONVENTIONS.catchem_submodule,
        ],
        description=(
            "Checkout-relative paths of the git submodules the source stage "
            "requires (each must hold a CMakeLists.txt); fetch_deps runs CECE's "
            "and CATChem's fetch scripts only when they are listed. [] requires "
            "none, e.g. for upstream develop with CATChem and without CECE: "
            "[CATChem]"
        ),
    )
    targets: list[str] = Field(
        default_factory=lambda: ["catchem_control"],
        min_length=1,
        description=(
            "UFS weather model regression test names from tests/rt.conf to "
            "build and run (e.g. ['catchem_control']); additional targets can "
            "be added without changing the schema"
        ),
    )
    compiler: WmCompiler | None = Field(
        default=None,
        description=(
            "Compiler name passed to rt.conf / rt.sh (oneapi, intel, or gnu); "
            "null derives it from the active toolchain name"
        ),
    )
    compile_args: list[str] = Field(
        default_factory=list,
        description=(
            "Extra CMake flags appended to matched COMPILE line(s) in the "
            "generated per-run rt.conf (e.g. ['-DOPENMP=OFF'] for a non-threaded "
            "variant); never mutates the checkout's tracked tests/rt.conf"
        ),
    )
    test_vars: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Variables assigned after sourcing tests/<target> in a temporary "
            "untracked wrapper tests/tests/__assay_<variant>_<target> (removed "
            "on EXIT) — overrides defaults set by default_vars.sh such as "
            "THRD: '2', FHMAX, or WLCLK without mutating tracked files"
        ),
    )
    test_env: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Environment variables exported before invoking tests/rt.sh "
            "(e.g. RT_SUFFIX, RTPWD, or INPUTDATA_ROOT)"
        ),
    )
    skip_baseline: bool = Field(
        default=False,
        description=(
            "true: pass -w to rt.sh to skip baseline comparison (useful before "
            "baselines exist or during early bring-up); false: compare against "
            "rt.sh's default RTPWD baseline"
        ),
    )
    keep_rundir: bool = Field(
        default=True,
        description=(
            "true: pass -k to rt.sh to keep RUNDIR_ROOT after rt.sh completes "
            "(needed for wm-artifacts/ staging and post-run inspection)"
        ),
    )
    create_baseline: bool = Field(
        default=False,
        description=(
            "true: pass -c to rt.sh to create new baseline results in NEW_BASELINE; "
            "mutually exclusive with compare_new_baseline and skip_baseline"
        ),
    )
    compare_new_baseline: bool = Field(
        default=False,
        description=(
            "true: pass -m to rt.sh to compare against newly created baseline "
            "results in NEW_BASELINE; mutually exclusive with create_baseline "
            "and skip_baseline"
        ),
    )
    compile_only: bool = Field(
        default=False,
        description="true: pass -o to rt.sh to compile targets without running them",
    )
    rt_args: list[str] = Field(
        default_factory=list,
        description="Additional verbatim CLI flags forwarded to tests/rt.sh (e.g. ['-v'])",
    )
    comparison: WmComparisonSection = Field(
        default_factory=WmComparisonSection,
        description="The harness's comparison of kept run directories against rt.sh's baseline directory",
    )
    rundir_root: Path | None = Field(
        default=None,
        description=(
            "Optional base directory exported as RUNDIR_ROOT for rt.sh (a "
            "per-run/variant subdirectory is created beneath it); null lets "
            "rt.sh use its platform default (PTMP/USER/FV3_RT/rt_<pid>)"
        ),
    )

    @field_validator("required_submodules")
    @classmethod
    def _inside_the_checkout(cls, paths: list[Path]) -> list[Path]:
        for path in paths:
            if path.is_absolute() or not path.parts or ".." in path.parts:
                raise ValueError(
                    f"{str(path)!r} is not a path inside the checkout: give it "
                    "relative to the checkout, without `..`"
                )
        return paths

    @field_validator("targets")
    @classmethod
    def _targets_valid_and_unique(cls, value: list[str]) -> list[str]:
        for target in value:
            if not re.fullmatch(WM_CLI_CONVENTIONS.target_name_pattern, target):
                raise ValueError(
                    f"targets: {target!r} is not a valid WM test target name"
                )
        if len(set(value)) != len(value):
            raise ValueError(f"targets: duplicate target names in {value}")
        return value

    @field_validator("test_vars", "test_env", mode="before")
    @classmethod
    def _maps_are_exports(cls, value: object, info: ValidationInfo) -> object:
        return _as_exports(value, str(info.field_name))

    @model_validator(mode="after")
    def _baseline_modes_exclusive(self) -> Self:
        chosen = [
            name
            for name, enabled in (
                ("create_baseline (-c)", self.create_baseline),
                ("compare_new_baseline (-m)", self.compare_new_baseline),
                ("skip_baseline (-w)", self.skip_baseline),
            )
            if enabled
        ]
        if len(chosen) > 1:
            raise ValueError(
                f"{', '.join(chosen)} are mutually exclusive in tests/rt.sh"
            )
        return self

    def runtime_problems(self, runtime: Runtime) -> list[str]:
        problems: list[str] = []
        if runtime is Runtime.DOCKER:
            problems.append(
                "ufs-weather-model runs natively via tests/rt.sh on HPC "
                "(the slurm or native runtime), not the docker runtime"
            )
        return problems


def _as_wm(section: ApplicationRunSection) -> UfsWeatherModelRunSection:
    assert isinstance(section, UfsWeatherModelRunSection), type(section)
    return section


def _required_file_check(path: Path, description: str) -> list[str]:
    missing = f"{path} is missing ({description})"
    return [
        f"if [ ! -f {q(path)} ]; then",
        f"  echo {q(missing)} >&2; exit 1",
        "fi",
    ]


def stage_lines(
    stage: Stage,
    config: RunConfigView,
    section: ApplicationRunSection,
    checkout: Path,
) -> list[str]:
    """Shell lines for `Stage.SOURCE` (recursive clone/update, submodule
    verification of required_submodules, and their optional CECE/CATChem
    `fetch_deps.sh`)."""
    _ = config
    wm = _as_wm(section)
    if stage is not Stage.SOURCE:
        raise ValueError(f"the {stage.value} stage is not the adapter's")
    extra_checks = [
        *_required_file_check(checkout / "tests" / "rt.sh", "UFS WM rt.sh script"),
        *_required_file_check(checkout / "tests" / "rt.conf", "UFS WM rt.conf"),
        *(
            line
            for submodule in wm.required_submodules
            for line in _required_file_check(
                checkout / submodule / "CMakeLists.txt",
                f"{submodule} submodule not initialized",
            )
        ),
        f"git -C {q(checkout)} submodule status",
    ]
    lines = source_lines(
        checkout, wm, recurse_submodules=True, extra_checks=extra_checks
    )
    if wm.fetch_deps:
        # The fetch scripts the harness knows, for the submodules required.
        scripts = {
            WM_CLI_CONVENTIONS.cece_submodule: WM_CLI_CONVENTIONS.cece_fetch_script,
            WM_CLI_CONVENTIONS.catchem_submodule: WM_CLI_CONVENTIONS.catchem_fetch_script,
        }
        for submodule in wm.required_submodules:
            if submodule in scripts:
                lines.extend(fetch_deps_lines(checkout / submodule, scripts[submodule]))
    return lines


def test_plan(section: ApplicationRunSection, junit: str) -> TestPlan:
    """Self-scheduled `tests/rt.sh` test plan: runs on the login node and
    submits/waits on its own Slurm compile and test jobs."""
    _ = _as_wm(section), junit
    return TestPlan(
        requires="tests/rt.sh",
        command="tests/rt.sh",
        self_scheduled=True,
    )


def self_scheduled_test_lines(
    section: ApplicationRunSection,
    checkout: Path,
    *,
    run_dir: str,
    out: str,
    selection: str,
    test_run: str,
    account: str | None,
    harness_command: Callable[[str], list[str]],
) -> list[str]:
    """Login-node shell lines for running `tests/rt.sh` and evaluating its
    results, every file of the run in its own directory `run_dir` (a shell
    word): prepare-wm-rt's rt.conf and wm-run-env.yaml, rt.sh's output and
    the RUNDIR_ROOT record wm-rundir.txt."""
    wm = _as_wm(section)
    clock = "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    rt_conf = f"{run_dir}/rt.conf"
    rundir_record = f"{run_dir}/wm-rundir.txt"
    variant_tag = wm.build_name if wm.build_name is not None else "default"

    rt_cmd: list[str] = ["./rt.sh"]
    if account:
        rt_cmd.extend(["-a", q(account)])
    if wm.keep_rundir:
        rt_cmd.append("-k")
    rt_cmd.extend(["-l", rt_conf])
    if wm.create_baseline:
        rt_cmd.append("-c")
    if wm.compare_new_baseline:
        rt_cmd.append("-m")
    if wm.skip_baseline:
        rt_cmd.append("-w")
    if wm.compile_only:
        rt_cmd.append("-o")
    rt_cmd.extend(q(arg) for arg in wm.rt_args)

    exports = {**wm.tests.env, **wm.test_env}
    export_lines = [f"export {name}={q(value)}" for name, value in exports.items()]
    if wm.rundir_root is not None:
        export_lines.append(f"export RUNDIR_ROOT={q(wm.rundir_root / variant_tag)}")

    wrapper_cleanup = (
        f"rm -f {q(checkout / 'tests' / 'tests')}/__assay_{q(variant_tag)}_*"
    )
    return [
        f"trap {q(wrapper_cleanup)} EXIT",
        *harness_command(f"prepare-wm-rt {selection} {test_run}"),
        *export_lines,
        f"cd {q(checkout / 'tests')}",
        # The checkout's run_dir link is rt.sh's last run's: never this one's.
        f"rm -f {q(checkout / 'tests' / 'run_dir')}",
        "status=0",
        f'echo "tic: {clock}" | tee {out}',
        f"{' '.join(rt_cmd)} 2>&1 | tee -a {out} || status=$?",
        f'echo "toc: {clock}" | tee -a {out}',
        f"readlink -f {q(checkout / 'tests' / 'run_dir')} > {rundir_record} 2>/dev/null || true",
        "eval_status=0",
        *harness_command(
            f"evaluate-tests {selection} {test_run} "
            '--exit-status "$status" || eval_status=$?'
        ),
        'if [ "$status" -ne 0 ]; then exit "$status"; fi',
        'exit "$eval_status"',
    ]
