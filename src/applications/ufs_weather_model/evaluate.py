"""Post-run evaluation for `ufs-weather-model`: parse `RegressionTests_<machine>.log`,
query multi-cluster `sacct` accounting, synthesize standard JUnit XML (`tests.xml`),
and stage curated log/config artifacts into `<tests_root>/wm-artifacts/`."""

from __future__ import annotations

import re
import shutil
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path
from typing import Literal

import yaml
from pydantic import Field

from applications.ufs_weather_model.cli import UfsWeatherModelRunSection
from applications.ufs_weather_model.rt_conf import WmRunManifest
from benchmarks import SlurmAccounting, slurm_accounting
from logs import get_logger
from models.base import StrictModel
from models.conventions import CONVENTIONS
from platforms import Platform

logger = get_logger("wm_eval")

AccountingFn = Callable[..., SlurmAccounting | None]

_PLATFORM_MACHINE: dict[Platform, str] = {
    Platform.URSA: "ursa",
    Platform.GAEA_C6: "gaeac6",
    Platform.GAEA_C7: "gaeac7",
}

_COMPILE_LINE = re.compile(
    r"^(PASS|FAILED[^-]*?)\s+--\s+COMPILE\s+'([^']+)'\s+\[([^\]]+)\](.*)$"
)
_TEST_LINE = re.compile(
    r"^(PASS|FAILED[^-]*?)\s+--\s+TEST\s+'([^']+)'\s+\[([^\]]+)\]\(([^)]*)\)$"
)
_JOB_ID_RE = re.compile(r"rt_utils\.sh:\s+Submitted Job\.\s+ID is (\d+)\.")
_MEM_MB_RE = re.compile(r"(\d+(?:\.\d+)?)\s*MB")

_DIAGNOSTIC_PATTERNS = (
    "The total amount of wall time",
    "The maximum resident set size",
    "PASS",
    "FAILED",
    "NOT IDENTICAL",
    "MISSING baseline",
)

_RUN_ARTIFACT_FILES = (
    "out",
    "err",
    "job_card",
    "ufs.configure",
    "fd_ufs.yaml",
    "ESMF_Profile.summary",
)
_FAILURE_TAIL_LINES = 40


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
    `<tests_root>/wm-artifacts/wm-summary.yaml`."""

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
        description="Relative paths staged under <tests_root>/wm-artifacts/",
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
    match = _MEM_MB_RE.search(text)
    return float(match.group(1)) if match else None


def _read_manifest(tests_root: Path) -> WmRunManifest | None:
    path = tests_root / "wm-run-env.yaml"
    if not path.is_file():
        return None
    raw = yaml.safe_load(path.read_text())
    if not isinstance(raw, dict):
        return None
    return WmRunManifest.model_validate(raw)


def _resolve_rundir(checkout: Path, tests_root: Path) -> Path | None:
    record = tests_root / "wm-rundir.txt"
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


def _find_regression_log(checkout: Path, machine: str) -> Path | None:
    logs_dir = checkout / "tests" / "logs"
    exact = logs_dir / f"RegressionTests_{machine}.log"
    if exact.is_file():
        return exact
    candidates = sorted(
        logs_dir.glob("RegressionTests_*.log"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return candidates[0] if candidates else None


def _tail_lines(path: Path, limit: int = _FAILURE_TAIL_LINES) -> list[str]:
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
            if len(out) >= _FAILURE_TAIL_LINES:
                break
    return out[:_FAILURE_TAIL_LINES]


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
                any(pat in stripped for pat in _DIAGNOSTIC_PATTERNS)
                and stripped not in found
            ):
                found.append(stripped)
    return found


def _cluster_for(platform: Platform, role: Literal["compile", "test"]) -> str | None:
    if platform is Platform.GAEA_C7:
        return "es" if role == "compile" else "c7"
    return None


def _collect_jobs(
    tests_root: Path,
    platform: Platform,
    compile_count: int,
    accounting_fn: AccountingFn,
) -> tuple[list[WmJobAccounting], SlurmAccounting | None]:
    out_path = tests_root / f"{CONVENTIONS.tests_stem}.out"
    out_text = out_path.read_text(errors="replace") if out_path.is_file() else ""
    job_ids = list(dict.fromkeys(_JOB_ID_RE.findall(out_text)))
    if not job_ids:
        return [], None

    jobs: list[WmJobAccounting] = []
    raw_accts: list[SlurmAccounting] = []
    for idx, job_id in enumerate(job_ids):
        role: Literal["compile", "test"] = (
            "compile" if idx < max(compile_count, 1) and len(job_ids) > 1 else "test"
        )
        if compile_count > 0 and idx < compile_count:
            role = "compile"
        elif compile_count > 0:
            role = "test"
        cluster = _cluster_for(platform, role)
        acct = accounting_fn(job_id, clusters=cluster)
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
    rollup = SlurmAccounting(
        job_id=",".join(job_ids),
        submit=raw_accts[0].submit,
        start=raw_accts[0].start,
        end=last.end,
        elapsed_s=sum(elapsed_vals) if elapsed_vals else None,
        queue_s=sum(queue_vals) if queue_vals else None,
        max_rss_kb=max(rss_vals) if rss_vals else None,
        state=last.state,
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
    tests_root: Path,
    rundir: Path | None,
    reg_log: Path | None,
    compile_ids: list[str],
    test_run_ids: list[str],
) -> list[str]:
    art_root = tests_root / "wm-artifacts"
    if art_root.exists():
        shutil.rmtree(art_root)
    art_root.mkdir(parents=True, exist_ok=True)
    staged: list[str] = []

    _copy_if_file(tests_root / "rt.conf", art_root / "rt.conf", art_root, staged)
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
            for fname in _RUN_ARTIFACT_FILES:
                _copy_if_file(tdir / fname, art_root / tid / fname, art_root, staged)
            for pet_log in sorted(tdir.glob("PET*.ESMF_LogFile")):
                _copy_if_file(pet_log, art_root / tid / pet_log.name, art_root, staged)
    return staged


def evaluate_wm_run(
    *,
    checkout: Path,
    tests_root: Path,
    platform: Platform,
    section: UfsWeatherModelRunSection,
    exit_status: int,
    accounting_fn: AccountingFn | None = None,
) -> WmEvaluationResult:
    """Parse `rt.sh` results, query Slurm accounting, write `tests.xml`, and
    stage curated artifacts under `<tests_root>/wm-artifacts/`."""
    machine = _PLATFORM_MACHINE.get(platform, platform.value)
    manifest = _read_manifest(tests_root)
    rundir = _resolve_rundir(checkout, tests_root)
    reg_log = _find_regression_log(checkout, machine)

    compiler = (
        manifest.compiler if manifest is not None else (section.compiler or "oneapi")
    )
    expected_compiles = manifest.compile_ids if manifest is not None else []
    if manifest is not None:
        expected_tests = [
            f"{manifest.run_names.get(t, t)}_{compiler}" for t in manifest.targets
        ]
    else:
        expected_tests = [f"{t}_{compiler}" for t in section.targets]

    compiles_by_name: dict[str, WmTargetVerdict] = {}
    tests_by_name: dict[str, WmTargetVerdict] = {}

    if reg_log is not None:
        for raw_line in reg_log.read_text(errors="replace").splitlines():
            stripped = raw_line.strip()
            cm = _COMPILE_LINE.match(stripped)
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
                        else _failure_tail(checkout, rundir, machine, name, "compile")
                    ),
                )
                continue
            tm = _TEST_LINE.match(stripped)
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
                        else _failure_tail(checkout, rundir, machine, name, "test")
                    ),
                )

    for cid in expected_compiles:
        if cid not in compiles_by_name:
            compiles_by_name[cid] = WmTargetVerdict(
                name=cid,
                role="compile",
                passed=False,
                status="FAILED: MISSING COMPILE VERDICT",
                failure_detail=_failure_tail(checkout, rundir, machine, cid, "compile"),
            )

    if not section.compile_only:
        for tid in expected_tests:
            if tid not in tests_by_name:
                tests_by_name[tid] = WmTargetVerdict(
                    name=tid,
                    role="test",
                    passed=False,
                    status="FAILED: MISSING TEST VERDICT",
                    failure_detail=_failure_tail(
                        checkout, rundir, machine, tid, "test"
                    ),
                )

    compiles = list(compiles_by_name.values())
    tests = list(tests_by_name.values())
    compile_ids = list(dict.fromkeys([*expected_compiles, *(c.name for c in compiles)]))
    test_run_ids = list(dict.fromkeys([*expected_tests, *(t.name for t in tests)]))

    query_accounting = slurm_accounting if accounting_fn is None else accounting_fn
    jobs, rollup = _collect_jobs(
        tests_root, platform, len(compile_ids), query_accounting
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
                exit_code=exit_status,
            )

    all_passed = (
        exit_status == 0
        and all(c.passed for c in compiles)
        and (section.compile_only or all(t.passed for t in tests))
        and bool(compiles or tests)
    )
    evaluated_status = 0 if all_passed else (exit_status or 1)

    junit_path = tests_root / f"{CONVENTIONS.tests_stem}.xml"
    _write_junit(junit_path, compiles, tests, checkout, rundir, machine)

    staged = _stage_artifacts(tests_root, rundir, reg_log, compile_ids, test_run_ids)
    summary = WmRunSummary(
        machine=machine,
        rt_exit_status=exit_status,
        evaluated_exit_status=evaluated_status,
        rundir_root=str(rundir) if rundir is not None else None,
        regression_log=reg_log.name if reg_log is not None else None,
        compiles=compiles,
        tests=tests,
        jobs=jobs,
        staged_artifacts=["wm-summary.yaml", *staged],
    )
    summary_path = tests_root / "wm-artifacts" / "wm-summary.yaml"
    summary_path.write_text(
        yaml.safe_dump(summary.model_dump(mode="json"), sort_keys=False)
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
