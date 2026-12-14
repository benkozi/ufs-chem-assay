"""Post-run evaluation for `ufs-weather-model`: parse `RegressionTests_<machine>.log`,
query multi-cluster `sacct` accounting, synthesize standard JUnit XML (`tests.xml`),
stage curated log/config artifacts into the test run directory's
`wm-artifacts/`, and compare each kept run directory against the baseline
directory rt.sh used (reported beside rt.sh's verdict, never changing it).
Everything is read from and written to the test run's own directory
(runs/<graph run id>/tests/.../<test run id>/), so an evaluation never
touches an earlier test run's files."""

from __future__ import annotations

import re
import shutil
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Literal

import yaml
from pydantic import ConfigDict, Field

from applications.ufs_weather_model.baseline import (
    NoBaseline,
    WmBaseline,
    find_rt_log,
    read_rt_verdicts,
    read_test_definition,
    resolve_baseline,
)
from applications.ufs_weather_model.cli import UfsWeatherModelRunSection, WmCompiler
from applications.ufs_weather_model.rt_conf import WmRunManifest
from applications.ufs_weather_model.summary import (
    WM_PLOTS_DIRNAME,
    WM_SUMMARY,
    WmMemberDifference,
    WmTestComparisonSummary,
    WmTopVariable,
    WmUploadSummary,
)
from applications.ufs_weather_model.upload import upload_comparison
from benchmarks import SlurmAccounting, slurm_accounting
from comparison import (
    DirectoryComparison,
    MemberComparison,
    VariableComparison,
    compare_directories,
    write_directory_comparison_csv,
    write_metadata_changes_csv,
)
from logs import get_logger
from models.base import StrictModel
from models.conventions import CONVENTIONS
from platforms import Platform
from plotting import render_wm_bias_plot, use_cartopy_data_dir, wm_bias_scale
from settings import Settings

logger = get_logger("wm_eval")

AccountingFn = Callable[..., SlurmAccounting | None]


class WmEvalConventions(StrictModel):
    """Fixed parsing patterns, platform IDs, and artifact rules for WM evaluation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    platform_machine: dict[Platform, str] = Field(
        default_factory=lambda: {
            Platform.URSA: "ursa",
            Platform.GAEA_C6: "gaeac6",
            Platform.GAEA_C7: "gaeac7",
        },
        description="Mapping from harness Platform enum to rt.sh MACHINE_ID",
    )
    compile_line_pattern: str = Field(
        default=r"^(PASS|FAILED[^-]*?)\s+--\s+COMPILE\s+'([^']+)'\s+\[([^\]]+)\](.*)$",
        description="Regex matching COMPILE verdict lines in RegressionTests_*.log",
    )
    test_line_pattern: str = Field(
        default=r"^(PASS|FAILED[^-]*?)\s+--\s+TEST\s+'([^']+)'\s+\[([^\]]+)\]\(([^)]*)\)$",
        description="Regex matching TEST verdict lines in RegressionTests_*.log",
    )
    job_id_pattern: str = Field(
        default=r"rt_utils\.sh:\s+Submitted Job\.\s+ID is (\d+)\.",
        description="Regex matching Slurm job IDs submitted by rt_utils.sh",
    )
    mem_mb_pattern: str = Field(
        default=r"(\d+(?:\.\d+)?)\s*MB",
        description="Regex matching reported peak memory in MB in RegressionTests_*.log",
    )
    diagnostic_patterns: tuple[str, ...] = Field(
        default=(
            "The total amount of wall time",
            "The maximum resident set size",
            "PASS",
            "FAILED",
            "NOT IDENTICAL",
            "MISSING baseline",
        ),
        description="Substrings captured from rt_*.log and run out files into JUnit system-out",
    )
    run_artifact_files: tuple[str, ...] = Field(
        default=(
            "out",
            "err",
            "job_card",
            "ufs.configure",
            "fd_ufs.yaml",
            "ESMF_Profile.summary",
        ),
        description="Curated per-target run files staged into <test run dir>/wm-artifacts/",
    )
    failure_tail_lines: int = Field(
        default=40,
        gt=0,
        description="Maximum number of diagnostic tail lines captured for a failed target",
    )


WM_EVAL_CONVENTIONS = WmEvalConventions()


class WmJobAccounting(StrictModel):
    """Per-job Slurm accounting captured from `rt.sh` submissions."""

    job_id: str = Field(description="Slurm job ID submitted by rt.sh")
    cluster: str | None = Field(
        default=None,
        description="Slurm cluster queried via sacct -M (e.g. 'es' or 'c7' on Gaea C7)",
    )
    role: Literal["compile", "test"] = Field(
        description="Whether this job compiled the model or ran a regression test"
    )
    state: str | None = Field(default=None, description="Slurm job state from sacct")
    exit_code: int | None = Field(default=None, description="Job exit code from sacct")
    elapsed_s: float | None = Field(
        default=None, description="Elapsed runtime in seconds from sacct"
    )
    queue_s: float | None = Field(
        default=None, description="Queue wait time in seconds from sacct"
    )
    max_rss_kb: int | None = Field(
        default=None, description="Peak resident set size in KiB from sacct"
    )


class WmTargetVerdict(StrictModel):
    """Parsed verdict for one compile or regression test target in `RegressionTests_*.log`."""

    name: str = Field(description="Compile ID or test target name as logged by rt.sh")
    role: Literal["compile", "test"] = Field(
        description="Whether this entry is a compile step or a test target"
    )
    passed: bool = Field(description="True when rt.sh logged PASS for this entry")
    status: str = Field(
        description="Raw status string from RegressionTests_<machine>.log"
    )
    elapsed_s: float | None = Field(
        default=None, description="Parsed duration in seconds from rt.sh log"
    )
    reported_mem_mb: float | None = Field(
        default=None, description="Peak memory in MB reported by rt.sh, if present"
    )
    failure_detail: list[str] = Field(
        default_factory=list,
        description="Diagnostic tail lines captured on failure",
    )


class WmRunSummary(StrictModel):
    """Structured summary of one `ufs-weather-model` `rt.sh` run, written to
    `<test run dir>/wm-artifacts/wm-summary.yaml`."""

    machine: str = Field(description="rt.sh MACHINE_ID (e.g. ursa, gaeac7)")
    rt_exit_status: int = Field(description="Raw process exit code of tests/rt.sh")
    evaluated_exit_status: int = Field(
        description="Final verdict exit status (0 only when rt.sh and all targets passed)"
    )
    rundir_root: str | None = Field(
        default=None, description="Resolved RUNDIR_ROOT used by rt.sh, if known"
    )
    regression_log: str | None = Field(
        default=None, description="Filename of the parsed RegressionTests_<machine>.log"
    )
    compiles: list[WmTargetVerdict] = Field(
        default_factory=list, description="Per-compile verdicts"
    )
    tests: list[WmTargetVerdict] = Field(
        default_factory=list, description="Per-test target verdicts"
    )
    jobs: list[WmJobAccounting] = Field(
        default_factory=list, description="Per-job Slurm accounting records"
    )
    staged_artifacts: list[str] = Field(
        default_factory=list,
        description="Relative paths staged under <test run dir>/wm-artifacts/",
    )
    tests_comparison: list[WmTestComparisonSummary] = Field(
        default_factory=list,
        description="Per test: the harness's comparison against rt.sh's baseline directory, or why there is none",
    )
    comparison_upload: WmUploadSummary | None = Field(
        default=None,
        description=(
            "The test run's comparison.zip upload (comparison.upload_evaluation); "
            "None when not asked for or no test was compared"
        ),
    )


class WmEvaluationResult(StrictModel):
    """Output of `evaluate_wm_run` consumed by `evaluate-tests`."""

    summary: WmRunSummary = Field(description="Structured WM run summary")
    accounting: SlurmAccounting | None = Field(
        default=None,
        description="Rolled-up Slurm accounting for benchmarks.csv",
    )
    exit_status: int = Field(
        description="Evaluated exit status (nonzero on rt.sh or target failure)"
    )


def _parse_mmss(text: str) -> float | None:
    """Parse `MM:SS` or `HH:MM:SS` timing from `RegressionTests_*.log`."""
    first = text.split(",")[0].strip()
    parts = first.split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return None
    if len(nums) == 2:
        return float(nums[0] * 60 + nums[1])
    if len(nums) == 3:
        return float(nums[0] * 3600 + nums[1] * 60 + nums[2])
    return None


def _parse_mem_mb(text: str) -> float | None:
    match = re.search(WM_EVAL_CONVENTIONS.mem_mb_pattern, text)
    return float(match.group(1)) if match else None


def _read_manifest(run_dir: Path) -> WmRunManifest | None:
    path = run_dir / "wm-run-env.yaml"
    if not path.is_file():
        return None
    raw = yaml.safe_load(path.read_text())
    if not isinstance(raw, dict):
        return None
    return WmRunManifest.model_validate(raw)


def _resolve_rundir(checkout: Path, run_dir: Path) -> Path | None:
    record = run_dir / "wm-rundir.txt"
    if record.is_file():
        text = record.read_text().strip()
        if text:
            candidate = Path(text)
            if candidate.is_dir():
                return candidate
    symlink = checkout / "tests" / "run_dir"
    if symlink.exists():
        resolved = symlink.resolve()
        if resolved.is_dir():
            return resolved
    return None


def _find_regression_log(
    checkout: Path, machine: str, *, skip_baseline: bool
) -> Path | None:
    logs_dir = checkout / "tests" / "logs"
    filename = (
        f"RegressionTests_weekly_{machine}.log"
        if skip_baseline
        else f"RegressionTests_{machine}.log"
    )
    exact = logs_dir / filename
    return exact if exact.is_file() else None


def _tail_lines(
    path: Path, limit: int = WM_EVAL_CONVENTIONS.failure_tail_lines
) -> list[str]:
    if not path.is_file():
        return []
    lines = [
        line.rstrip()
        for line in path.read_text(errors="replace").splitlines()
        if line.strip()
    ]
    return lines[-limit:]


def _failure_tail(
    checkout: Path, rundir: Path | None, machine: str, name: str, role: str
) -> list[str]:
    candidates: list[Path] = []
    if role == "compile":
        if rundir is not None:
            candidates.append(rundir / f"compile_{name}" / "err")
            candidates.append(rundir / f"compile_{name}" / "out")
        candidates.append(
            checkout / "tests" / "logs" / f"log_{machine}" / f"compile_{name}.log"
        )
    else:
        candidates.append(
            checkout / "tests" / "logs" / f"log_{machine}" / f"rt_{name}.log"
        )
        if rundir is not None:
            candidates.append(rundir / name / "err")
            candidates.append(rundir / name / "PET0.ESMF_LogFile")
            candidates.append(rundir / name / "out")
    out: list[str] = []
    for path in candidates:
        tail = _tail_lines(path, limit=20)
        if tail:
            out.append(f"--- {path.name} ---")
            out.extend(tail)
            if len(out) >= WM_EVAL_CONVENTIONS.failure_tail_lines:
                break
    return out[: WM_EVAL_CONVENTIONS.failure_tail_lines]


def _diagnostic_lines(
    checkout: Path, rundir: Path | None, machine: str, name: str
) -> list[str]:
    found: list[str] = []
    sources = [checkout / "tests" / "logs" / f"log_{machine}" / f"rt_{name}.log"]
    if rundir is not None:
        sources.append(rundir / name / "out")
    for src in sources:
        if not src.is_file():
            continue
        for line in src.read_text(errors="replace").splitlines():
            stripped = line.strip()
            if (
                any(pat in stripped for pat in WM_EVAL_CONVENTIONS.diagnostic_patterns)
                and stripped not in found
            ):
                found.append(stripped)
    return found


def _cluster_for(platform: Platform, role: Literal["compile", "test"]) -> str | None:
    if platform is Platform.GAEA_C7:
        return "es" if role == "compile" else "c7"
    return None


def _collect_jobs(
    run_dir: Path,
    platform: Platform,
    compile_count: int,
    accounting_fn: AccountingFn,
    *,
    compile_only: bool = False,
) -> tuple[list[WmJobAccounting], SlurmAccounting | None]:
    out_path = run_dir / f"{CONVENTIONS.tests_stem}.out"
    out_text = out_path.read_text(errors="replace") if out_path.is_file() else ""
    job_ids = list(
        dict.fromkeys(re.findall(WM_EVAL_CONVENTIONS.job_id_pattern, out_text))
    )
    if not job_ids:
        return [], None

    jobs: list[WmJobAccounting] = []
    raw_accts: list[SlurmAccounting] = []
    for idx, job_id in enumerate(job_ids):
        if (
            compile_only
            or (compile_count > 0 and idx < compile_count)
            or (compile_count == 0 and idx == 0)
        ):
            role: Literal["compile", "test"] = "compile"
        else:
            role = "test"
        cluster = _cluster_for(platform, role)
        acct = accounting_fn(job_id, clusters=cluster)
        if acct is None and platform is Platform.GAEA_C7:
            alt_role: Literal["compile", "test"] = (
                "test" if role == "compile" else "compile"
            )
            alt_cluster = _cluster_for(platform, alt_role)
            alt_acct = accounting_fn(job_id, clusters=alt_cluster)
            if alt_acct is not None:
                acct = alt_acct
                role = alt_role
                cluster = alt_cluster
        if acct is not None:
            raw_accts.append(acct)
        jobs.append(
            WmJobAccounting(
                job_id=job_id,
                cluster=cluster,
                role=role,
                state=acct.state if acct else None,
                exit_code=acct.exit_code if acct else None,
                elapsed_s=acct.elapsed_s if acct else None,
                queue_s=acct.queue_s if acct else None,
                max_rss_kb=acct.max_rss_kb if acct else None,
            )
        )

    if not raw_accts:
        return jobs, None

    elapsed_vals = [a.elapsed_s for a in raw_accts if a.elapsed_s is not None]
    queue_vals = [a.queue_s for a in raw_accts if a.queue_s is not None]
    rss_vals = [a.max_rss_kb for a in raw_accts if a.max_rss_kb is not None]
    last = raw_accts[-1]
    non_completed = next(
        (a.state for a in raw_accts if a.state is not None and a.state != "COMPLETED"),
        None,
    )
    rollup = SlurmAccounting(
        job_id=",".join(job_ids),
        submit=raw_accts[0].submit,
        start=raw_accts[0].start,
        end=last.end,
        elapsed_s=sum(elapsed_vals) if elapsed_vals else None,
        queue_s=sum(queue_vals) if queue_vals else None,
        max_rss_kb=max(rss_vals) if rss_vals else None,
        state=non_completed if non_completed is not None else last.state,
        exit_code=max((a.exit_code or 0) for a in raw_accts),
    )
    return jobs, rollup


def _write_junit(
    junit_path: Path,
    compiles: list[WmTargetVerdict],
    tests: list[WmTargetVerdict],
    checkout: Path,
    rundir: Path | None,
    machine: str,
) -> None:
    all_entries = [*compiles, *tests]
    failures = sum(1 for item in all_entries if not item.passed)
    suite = ET.Element(
        "testsuite",
        attrib={
            "name": "ufs-weather-model",
            "tests": str(len(all_entries)),
            "failures": str(failures),
            "errors": "0",
            "skipped": "0",
        },
    )
    for item in all_entries:
        case_name = f"compile_{item.name}" if item.role == "compile" else item.name
        case = ET.SubElement(
            suite,
            "testcase",
            attrib={
                "classname": f"ufs-weather-model.{item.role}",
                "name": case_name,
                "time": f"{item.elapsed_s or 0.0:.3f}",
            },
        )
        if not item.passed:
            fail_el = ET.SubElement(case, "failure", attrib={"message": item.status})
            if item.failure_detail:
                fail_el.text = "\n".join(item.failure_detail)
        sys_out_lines = [f"{item.status} -- {item.role.upper()} '{item.name}'"]
        if item.reported_mem_mb is not None:
            sys_out_lines.append(f"reported_mem_mb: {item.reported_mem_mb:.1f}")
        if item.role == "test":
            sys_out_lines.extend(
                _diagnostic_lines(checkout, rundir, machine, item.name)
            )
        sys_out = ET.SubElement(case, "system-out")
        sys_out.text = "\n".join(sys_out_lines)

    tree = ET.ElementTree(suite)
    ET.indent(tree, space="  ")
    junit_path.parent.mkdir(parents=True, exist_ok=True)
    tree.write(junit_path, encoding="utf-8", xml_declaration=True)


def _copy_if_file(src: Path, dst: Path, base: Path, staged: list[str]) -> None:
    if src.is_file():
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        staged.append(dst.relative_to(base).as_posix())


def _stage_artifacts(
    run_dir: Path,
    rundir: Path | None,
    reg_log: Path | None,
    compile_ids: list[str],
    test_run_ids: list[str],
) -> list[str]:
    art_root = run_dir / "wm-artifacts"
    if art_root.exists():
        shutil.rmtree(art_root)
    art_root.mkdir(parents=True, exist_ok=True)
    staged: list[str] = []

    _copy_if_file(run_dir / "rt.conf", art_root / "rt.conf", art_root, staged)
    if reg_log is not None:
        _copy_if_file(reg_log, art_root / reg_log.name, art_root, staged)

    if rundir is not None:
        for cid in compile_ids:
            cdir = rundir / f"compile_{cid}"
            for fname in ("out", "err"):
                _copy_if_file(
                    cdir / fname,
                    art_root / f"compile_{cid}" / fname,
                    art_root,
                    staged,
                )
        for tid in test_run_ids:
            tdir = rundir / tid
            if not tdir.is_dir():
                continue
            for fname in WM_EVAL_CONVENTIONS.run_artifact_files:
                _copy_if_file(tdir / fname, art_root / tid / fname, art_root, staged)
            for pet_log in sorted(tdir.glob("PET*.ESMF_LogFile")):
                _copy_if_file(pet_log, art_root / tid / pet_log.name, art_root, staged)
    return staged


# How many metadata changes wm-summary.yaml names (all are in the CSV).
METADATA_EXAMPLES = 3


def _is_inside(member: str) -> bool:
    relative = PurePosixPath(member)
    return bool(member) and not relative.is_absolute() and ".." not in relative.parts


def _differences(result: DirectoryComparison, top: int) -> list[WmMemberDifference]:
    """The members that did not pass, each with its `top` largest differing
    variables (by max_abs_diff; one without a difference last)."""
    differing: list[WmMemberDifference] = []
    for member in result.members:
        if member.passed:
            continue
        variables = (
            []
            if member.file is None
            else sorted(
                (v for v in member.file.variables if v.values_match is not True),
                key=lambda v: (v.max_abs_diff is None, -(v.max_abs_diff or 0.0)),
            )
        )
        differing.append(
            WmMemberDifference(
                member=member.member,
                status=member.status,
                rt_verdict=member.rt_verdict,
                top_variables=[
                    WmTopVariable(variable=v.name, max_abs_diff=v.max_abs_diff)
                    for v in variables[:top]
                ],
            )
        )
    return differing


def _within_tolerance(result: DirectoryComparison) -> bool | None:
    if result.atol == 0.0 and result.rtol == 0.0:
        return None
    return result.baseline_dir_exists and all(
        bool(m.within_tolerance) if m.file is not None else m.passed
        for m in result.members
    )


def plot_candidates(
    member: MemberComparison, atol: float, rtol: float, cap: int
) -> list[VariableComparison]:
    """A member's variables worth a bias plot: differing by more than
    atol + rtol * baseline_abs_max, the largest max_abs_diff first, at most
    `cap`."""
    if member.file is None or member.status != "compared":
        return []
    over = [
        v
        for v in member.file.variables
        if v.values_match is not True
        and v.max_abs_diff is not None
        and v.max_abs_diff > atol + rtol * (v.baseline_abs_max or 0.0)
    ]
    return sorted(over, key=lambda v: -(v.max_abs_diff or 0.0))[:cap]


def _with_rt_verdicts(
    result: DirectoryComparison, verdicts: dict[str, str]
) -> DirectoryComparison:
    members: list[MemberComparison] = [
        m.model_copy(update={"rt_verdict": verdicts.get(m.member)})
        for m in result.members
    ]
    return result.model_copy(update={"members": members})


class WmRunEvaluator:
    """Evaluates a completed `ufs-weather-model` `tests/rt.sh` run into JUnit
    XML, Slurm accounting rollup, and curated `wm-artifacts/`, all in the
    test run's directory."""

    def __init__(
        self,
        *,
        checkout: Path,
        root_dir: Path,
        run_dir: Path,
        platform: Platform,
        section: UfsWeatherModelRunSection,
        exit_status: int,
        accounting_fn: AccountingFn | None = None,
        dry_run: bool = False,
    ) -> None:
        self._root_dir = root_dir
        self._run_dir = run_dir
        self._dry_run = dry_run
        self._checkout = checkout
        self._platform = platform
        self._section = section
        self._exit_status = exit_status
        self._accounting_fn = (
            slurm_accounting if accounting_fn is None else accounting_fn
        )
        self._machine = WM_EVAL_CONVENTIONS.platform_machine.get(
            platform, platform.value
        )
        self._manifest = _read_manifest(run_dir)
        self._rundir = _resolve_rundir(checkout, run_dir)
        self._skip_baseline = (
            self._manifest.skip_baseline
            if self._manifest is not None
            else section.skip_baseline
        )
        self._compile_only = (
            self._manifest.compile_only
            if self._manifest is not None
            else section.compile_only
        )
        self._reg_log = _find_regression_log(
            checkout, self._machine, skip_baseline=self._skip_baseline
        )

    def _expected_targets(self) -> tuple[list[str], list[str]]:
        compiler = (
            self._manifest.compiler
            if self._manifest is not None
            else (self._section.compiler or WmCompiler.ONEAPI)
        )
        if self._manifest is not None:
            expected_compiles = list(self._manifest.compile_ids)
            expected_tests = [
                f"{self._manifest.run_names.get(t, t)}_{compiler}"
                for t in self._manifest.targets
            ]
        else:
            expected_compiles = []
            expected_tests = [f"{t}_{compiler}" for t in self._section.targets]
        return expected_compiles, expected_tests

    def _parse_regression_log(
        self,
    ) -> tuple[dict[str, WmTargetVerdict], dict[str, WmTargetVerdict]]:
        compiles_by_name: dict[str, WmTargetVerdict] = {}
        tests_by_name: dict[str, WmTargetVerdict] = {}
        if self._reg_log is None:
            return compiles_by_name, tests_by_name

        for raw_line in self._reg_log.read_text(errors="replace").splitlines():
            stripped = raw_line.strip()
            cm = re.match(WM_EVAL_CONVENTIONS.compile_line_pattern, stripped)
            if cm:
                status, name, times_str, _ = cm.groups()
                passed = status.strip() == "PASS"
                compiles_by_name[name] = WmTargetVerdict(
                    name=name,
                    role="compile",
                    passed=passed,
                    status=status.strip(),
                    elapsed_s=_parse_mmss(times_str),
                    failure_detail=(
                        []
                        if passed
                        else _failure_tail(
                            self._checkout, self._rundir, self._machine, name, "compile"
                        )
                    ),
                )
                continue
            tm = re.match(WM_EVAL_CONVENTIONS.test_line_pattern, stripped)
            if tm:
                status, name, times_str, mem_str = tm.groups()
                passed = status.strip() == "PASS"
                tests_by_name[name] = WmTargetVerdict(
                    name=name,
                    role="test",
                    passed=passed,
                    status=status.strip(),
                    elapsed_s=_parse_mmss(times_str),
                    reported_mem_mb=_parse_mem_mb(mem_str),
                    failure_detail=(
                        []
                        if passed
                        else _failure_tail(
                            self._checkout, self._rundir, self._machine, name, "test"
                        )
                    ),
                )
        return compiles_by_name, tests_by_name

    def _fill_missing_verdicts(
        self,
        compiles_by_name: dict[str, WmTargetVerdict],
        tests_by_name: dict[str, WmTargetVerdict],
        expected_compiles: list[str],
        expected_tests: list[str],
    ) -> tuple[list[WmTargetVerdict], list[WmTargetVerdict]]:
        for cid in expected_compiles:
            if cid not in compiles_by_name:
                compiles_by_name[cid] = WmTargetVerdict(
                    name=cid,
                    role="compile",
                    passed=False,
                    status="FAILED: MISSING COMPILE VERDICT",
                    failure_detail=_failure_tail(
                        self._checkout, self._rundir, self._machine, cid, "compile"
                    ),
                )
        if not self._compile_only:
            for tid in expected_tests:
                if tid not in tests_by_name:
                    tests_by_name[tid] = WmTargetVerdict(
                        name=tid,
                        role="test",
                        passed=False,
                        status="FAILED: MISSING TEST VERDICT",
                        failure_detail=_failure_tail(
                            self._checkout, self._rundir, self._machine, tid, "test"
                        ),
                    )
        return list(compiles_by_name.values()), list(tests_by_name.values())

    def _resolve_accounting(
        self, compile_ids: list[str], tests: list[WmTargetVerdict]
    ) -> tuple[list[WmJobAccounting], SlurmAccounting | None]:
        jobs, rollup = _collect_jobs(
            self._run_dir,
            self._platform,
            len(compile_ids),
            self._accounting_fn,
            compile_only=self._compile_only,
        )
        if rollup is None:
            reported_mems = [
                t.reported_mem_mb for t in tests if t.reported_mem_mb is not None
            ]
            if reported_mems:
                rollup = SlurmAccounting(
                    job_id="",
                    submit=None,
                    start=None,
                    end=None,
                    elapsed_s=None,
                    queue_s=None,
                    max_rss_kb=int(max(reported_mems) * 1024),
                    state=None,
                    exit_code=self._exit_status,
                )
        return jobs, rollup

    def _skip_reason(self) -> str | None:
        """Why no test of this run can be compared, or None."""
        manifest = self._manifest
        if manifest is None:
            return "no wm-run-env.yaml: the run's flags are unknown"
        if manifest.compile_only:
            return "compile_only: no test ran"
        if manifest.skip_baseline:
            return "skip_baseline: rt.sh compared nothing"
        if not manifest.keep_rundir:
            return "keep_rundir is false: rt.sh removed the run directory"
        if not self._section.comparison.enabled:
            return "comparison.enabled is false"
        return None

    def _test_rundir(self, rundir_root: Path, test_id: str, rt_suffix: str) -> Path:
        """RUNDIR (${RUNDIR_ROOT}/${TEST_ID}${RT_SUFFIX}), suffixed first."""
        for suffix in dict.fromkeys([rt_suffix, ""]):
            candidate = rundir_root / f"{test_id}{suffix}"
            if candidate.is_dir():
                return candidate
        return rundir_root / test_id

    def _compare_test(
        self,
        manifest: WmRunManifest,
        test_id: str,
        target: str,
        staged: list[str],
    ) -> WmTestComparisonSummary:
        """Steps 2-4 of the comparison for one test; NoBaseline is a skip,
        anything else raised is the caller's to record as an error."""
        options = self._section.comparison
        rt_suffix = manifest.test_env.get("RT_SUFFIX", "")
        if self._rundir is None:
            return WmTestComparisonSummary(
                test=test_id,
                status="skipped",
                reason="RUNDIR_ROOT is unknown: no wm-rundir.txt and no tests/run_dir",
            )
        run_dir = self._test_rundir(self._rundir, test_id, rt_suffix)
        if not run_dir.is_dir():
            return WmTestComparisonSummary(
                test=test_id, status="skipped", reason=f"no run directory {run_dir}"
            )
        definition = read_test_definition(self._checkout, target, manifest.test_vars)
        try:
            baseline: WmBaseline = resolve_baseline(
                checkout=self._checkout,
                machine=self._machine,
                test_id=test_id,
                cntl_dir=definition.cntl_dir,
                manifest=manifest,
                comparison=options,
            )
        except NoBaseline as exc:
            return WmTestComparisonSummary(
                test=test_id, status="skipped", reason=str(exc)
            )
        result = compare_directories(
            run_dir,
            baseline.path,
            definition.list_files,
            definition.rules(),
            atol=options.atol,
            rtol=options.rtol,
        )
        rt_log = find_rt_log(self._checkout, self._machine, test_id, rt_suffix)
        # rt.sh's verdicts are about its own directory: parity only means
        # something when the harness compared against the same one.
        if rt_log is not None and baseline.path == baseline.rt_baseline_dir:
            result = _with_rt_verdicts(result, read_rt_verdicts(rt_log))

        plotted, plots = (
            self._plot(result, test_id, run_dir, baseline.path)
            if options.plot == "differing"
            else (set(), [])
        )
        art_root = self._run_dir / "wm-artifacts"
        test_art = art_root / test_id
        test_art.mkdir(parents=True, exist_ok=True)
        csv_path = test_art / "baseline-comparison.csv"
        metadata_path = test_art / "metadata-changes.csv"
        write_directory_comparison_csv(
            result, test_id, baseline.kind, csv_path, plotted
        )
        write_metadata_changes_csv(result, test_id, metadata_path)
        staged.extend(
            p.relative_to(art_root).as_posix() for p in (csv_path, metadata_path)
        )
        nccmp_logs: list[str] = []
        for member in result.members:
            if member.kind != "netcdf" or not _is_inside(member.member):
                continue
            name = f"{member.member}_nccmp.log"
            _copy_if_file(
                run_dir / name, test_art / "nccmp" / name, art_root, nccmp_logs
            )
        staged.extend(nccmp_logs)

        changes = result.metadata_changes()
        return WmTestComparisonSummary(
            test=test_id,
            status="compared",
            reason=(
                None
                if result.baseline_dir_exists
                else f"the baseline directory {baseline.path} does not exist"
            ),
            baseline_dir=str(baseline.path),
            baseline_kind=baseline.kind,
            rtpwd_source=baseline.rtpwd_source,
            bl_date=baseline.bl_date,
            rt_baseline_dir=(
                None
                if baseline.rt_baseline_dir is None
                else str(baseline.rt_baseline_dir)
            ),
            passed=result.passed,
            within_tolerance=_within_tolerance(result),
            members_compared=len(result.members),
            members_differing=_differences(result, options.report_top_variables),
            parity_mismatches=[m.member for m in result.members if m.parity is False],
            metadata_changes=len(changes),
            metadata_examples=[
                f"{c.member}: {c.variable} {c.check.removeprefix('attribute:')} "
                f"{c.baseline_value!r} -> {c.run_value!r}"
                for c in changes[:METADATA_EXAMPLES]
            ],
            csv=f"wm-artifacts/{csv_path.relative_to(art_root).as_posix()}",
            metadata_csv=f"wm-artifacts/{metadata_path.relative_to(art_root).as_posix()}",
            nccmp_logs=[f"wm-artifacts/{path}" for path in nccmp_logs],
            plots=plots,
        )

    def _plot(
        self, result: DirectoryComparison, test_id: str, run_dir: Path, baseline: Path
    ) -> tuple[set[tuple[str, str]], list[str]]:
        """Bias plots of each member's plot candidates into
        <test run dir>/wm-plots/<test>/; a plot that fails is logged and left
        out. Returns the (member, variable) pairs plotted and their paths
        relative to the test run directory."""
        options = self._section.comparison
        use_cartopy_data_dir(Settings().cartopy_data_dir)
        plotted: set[tuple[str, str]] = set()
        plots: list[str] = []
        # An unsafe member path is an `error` member: it has no candidates.
        for member in result.members:
            for variable in plot_candidates(
                member, options.plot_atol, options.plot_rtol, options.plot_max_variables
            ):
                name = f"{member.member.replace('/', '__')}__{variable.name}.png"
                relative = f"{WM_PLOTS_DIRNAME}/{test_id}/{name}"
                assert variable.max_abs_diff is not None  # plot_candidates
                try:
                    made = render_wm_bias_plot(
                        run_dir / member.member,
                        baseline / member.member,
                        variable.name,
                        wm_bias_scale(
                            variable.name,
                            variable.max_abs_diff,
                            options.plot_scale,
                            options.plot_decades,
                        ),
                        self._run_dir / relative,
                    )
                except Exception as exc:  # noqa: BLE001 - a plot never stops the evaluation
                    logger.error(
                        "cannot plot %s of %s: %s", variable.name, member.member, exc
                    )
                    continue
                if made:
                    plotted.add((member.member, variable.name))
                    plots.append(relative)
        return plotted, plots

    def _compare_tests(
        self, test_run_ids: list[str], staged: list[str]
    ) -> list[WmTestComparisonSummary]:
        """One entry per test: compared, skipped with the reason, or the
        error that stopped it (logged; never the run's verdict)."""
        # Plots are this evaluation's, or none: never an earlier one's.
        shutil.rmtree(self._run_dir / WM_PLOTS_DIRNAME, ignore_errors=True)
        reason = self._skip_reason()
        manifest = self._manifest
        if reason is not None or manifest is None:
            return [
                WmTestComparisonSummary(test=test_id, status="skipped", reason=reason)
                for test_id in test_run_ids
            ]
        targets = {
            f"{manifest.run_names.get(target, target)}_{manifest.compiler}": target
            for target in manifest.targets
        }
        summaries: list[WmTestComparisonSummary] = []
        for test_id in test_run_ids:
            target = targets.get(test_id)
            if target is None:
                summary = WmTestComparisonSummary(
                    test=test_id,
                    status="skipped",
                    reason="not a configured target of this run",
                )
            else:
                try:
                    summary = self._compare_test(manifest, test_id, target, staged)
                except Exception as exc:  # noqa: BLE001 - never the run's verdict
                    logger.error("comparison of %s failed: %s", test_id, exc)
                    summary = WmTestComparisonSummary(
                        test=test_id,
                        status="error",
                        reason=f"{type(exc).__name__}: {exc}",
                    )
            logger.info(
                "comparison %s: %s%s",
                test_id,
                summary.status,
                "" if summary.reason is None else f" ({summary.reason})",
            )
            summaries.append(summary)
        return summaries

    def _upload(
        self, comparisons: list[WmTestComparisonSummary]
    ) -> WmUploadSummary | None:
        """The run's comparison output as one zip to the output store, when
        comparison.upload_evaluation asks and a test was compared."""
        if not self._section.comparison.upload_evaluation or not any(
            comparison.status == "compared" for comparison in comparisons
        ):
            return None
        return upload_comparison(
            self._root_dir, self._run_dir, comparisons, dry_run=self._dry_run
        )

    def _write_summary(
        self,
        compiles: list[WmTargetVerdict],
        tests: list[WmTargetVerdict],
        jobs: list[WmJobAccounting],
        staged: list[str],
        evaluated_status: int,
        comparisons: list[WmTestComparisonSummary],
        upload: WmUploadSummary | None,
    ) -> WmRunSummary:
        summary = WmRunSummary(
            machine=self._machine,
            rt_exit_status=self._exit_status,
            evaluated_exit_status=evaluated_status,
            rundir_root=str(self._rundir) if self._rundir is not None else None,
            regression_log=self._reg_log.name if self._reg_log is not None else None,
            compiles=compiles,
            tests=tests,
            jobs=jobs,
            staged_artifacts=["wm-summary.yaml", *staged],
            tests_comparison=comparisons,
            comparison_upload=upload,
        )
        summary_path = self._run_dir / WM_SUMMARY
        summary_path.write_text(
            yaml.safe_dump(summary.model_dump(mode="json"), sort_keys=False)
        )
        return summary

    def evaluate(self) -> WmEvaluationResult:
        """Run full post-run evaluation and return `WmEvaluationResult`."""
        expected_compiles, expected_tests = self._expected_targets()
        compiles_by_name, tests_by_name = self._parse_regression_log()
        compiles, tests = self._fill_missing_verdicts(
            compiles_by_name, tests_by_name, expected_compiles, expected_tests
        )
        compile_ids = list(
            dict.fromkeys([*expected_compiles, *(c.name for c in compiles)])
        )
        test_run_ids = list(dict.fromkeys([*expected_tests, *(t.name for t in tests)]))

        jobs, rollup = self._resolve_accounting(compile_ids, tests)
        all_passed = (
            self._exit_status == 0
            and all(c.passed for c in compiles)
            and (self._compile_only or all(t.passed for t in tests))
            and bool(compiles or tests)
        )
        evaluated_status = 0 if all_passed else (self._exit_status or 1)

        junit_path = self._run_dir / f"{CONVENTIONS.tests_stem}.xml"
        _write_junit(
            junit_path, compiles, tests, self._checkout, self._rundir, self._machine
        )
        staged = _stage_artifacts(
            self._run_dir, self._rundir, self._reg_log, compile_ids, test_run_ids
        )
        comparisons = self._compare_tests(test_run_ids, staged)
        summary = self._write_summary(
            compiles,
            tests,
            jobs,
            staged,
            evaluated_status,
            comparisons,
            self._upload(comparisons),
        )
        logger.info(
            "wm evaluation: %d compile(s), %d test(s), exit=%d, staged=%d file(s)",
            len(compiles),
            len(tests),
            evaluated_status,
            len(summary.staged_artifacts),
        )
        return WmEvaluationResult(
            summary=summary, accounting=rollup, exit_status=evaluated_status
        )


def evaluate_wm_run(
    *,
    checkout: Path,
    root_dir: Path,
    run_dir: Path,
    platform: Platform,
    section: UfsWeatherModelRunSection,
    exit_status: int,
    accounting_fn: AccountingFn | None = None,
    dry_run: bool = False,
) -> WmEvaluationResult:
    """Parse `rt.sh` results (its output, `tests.out`, and the rt.conf,
    wm-run-env.yaml and wm-rundir.txt the stage left in the test run's
    directory `run_dir`), query Slurm accounting, write `tests.xml`,
    `wm-artifacts/` and `wm-plots/` there, and compare each kept run
    directory against rt.sh's baseline directory. The comparison output is
    uploaded as one zip at the run directory's path under `root_dir`
    (comparison.upload_evaluation); `dry_run` plans that upload without
    making it."""
    return WmRunEvaluator(
        checkout=checkout,
        root_dir=root_dir,
        run_dir=run_dir,
        platform=platform,
        section=section,
        exit_status=exit_status,
        accounting_fn=accounting_fn,
        dry_run=dry_run,
    ).evaluate()
