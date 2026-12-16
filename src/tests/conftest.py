import hashlib
import os
import shutil
import subprocess
import time
from collections.abc import Generator, Iterator
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

import pytest
from pydantic import BaseModel, ConfigDict, InstanceOf, ValidationError
from ulid import ULID

from analysis import RunContext, concatenate_stats_csvs
from applications.base import Application, ApplicationSettings
from applications.driver_config import DriverConfig
from baselines import StagedBaseline, SuiteInput, ensure_baselines, publish_session
from baselines.plan import read_run
from benchmarks import (
    BenchmarkRow,
    SlurmAccounting,
    append_benchmarks,
    collect_row,
    slurm_accounting,
    write_benchmarks_csv,
)
from combos import Combo, ParameterRow, enumerate_combos, write_combos_csv
from comparison import concatenate_comparison_csvs, resolve_baseline_comparisons
from identity import harness_commit, harness_version
from jobs import (
    JobLedger,
    SubmittedJob,
    queued_jobs,
    read_ledger,
    submitted_by,
    write_ledger,
)
from logs import configure_logging, get_logger
from models.conventions import CONVENTIONS
from models.suite_config import (
    Analysis,
    Assertions,
    BaselineComparison,
    LaunchRecord,
    RecordedInput,
    RunManifest,
    SuiteConfig,
)
from outputs import upload_output
from platforms import PLATFORM_CONVENTIONS, Accounting, Runtime
from plotting import render_all_bias_plots, render_all_plots, use_cartopy_data_dir
from report import TestReportRow, worst_result, write_test_report_csv
from resolution import RESOLUTION_CONVENTIONS, ComboRoots, resolve_output_roots
from runner import (
    DriverExecution,
    DriverRunResult,
    finish_driver_job,
    run_driver,
    submit_driver_job,
    write_job_script,
)
from s3_sync import check_reachable
from selection import resolve_suites
from settings import Settings
from staging import missing_inputs

if TYPE_CHECKING:
    from dask.distributed import Client

logger = get_logger("conftest")


class GeneratedCombo(BaseModel):
    """A combination's generated driver config and where it lives."""

    model_config = ConfigDict(frozen=True)

    host_dir: Path
    driver_yaml: PurePosixPath  # the config path as the driver sees it
    config: InstanceOf[DriverConfig]


class SuiteContext(BaseModel):
    """One selected suite, fully resolved at sessionstart: the loaded suite,
    its enumerated combinations, and its resolved baseline entries. The
    session holds a list of these in selection order; every per-suite value a
    test needs derives from the combo's owning context."""

    model_config = ConfigDict(frozen=True)

    path: Path  # the suite file: what --publish-baselines repoints
    suite: InstanceOf[SuiteConfig]
    # InstanceOf: Combo is enumeration machinery (callables, enum members),
    # validated by isinstance rather than deep pydantic validation.
    combos: list[InstanceOf[Combo]]
    baselines: dict[str, InstanceOf[BaselineComparison]]


# Session state on pytest.Config, typed end to end via config.stash — written
# once at sessionstart (realized roots: once in combo_roots), read everywhere
# else. StashKey is the sanctioned pattern for hanging state on the config.
_RUN_ID = pytest.StashKey[str]()
_APPLICATION = pytest.StashKey[Application]()
_APP_SETTINGS = pytest.StashKey[ApplicationSettings]()
_APPLICATION_COMMIT = pytest.StashKey[str | None]()
_HARNESS_VERSION = pytest.StashKey[str]()
_HARNESS_COMMIT = pytest.StashKey[str | None]()
_SETTINGS = pytest.StashKey[Settings]()
_SUITE_CONTEXTS = pytest.StashKey[list[SuiteContext]]()
_EXPLICIT_ROOTS = pytest.StashKey[ComboRoots | None]()
_REALIZED_ROOTS = pytest.StashKey[ComboRoots]()
_REPORT_ROWS = pytest.StashKey[dict[str, TestReportRow]]()
_BASELINE_STATES = pytest.StashKey[dict[str, StagedBaseline]]()  # by ULID
_DRIVER_RESULTS = pytest.StashKey[dict[str, DriverRunResult]]()  # by combo_id
_ACCOUNTING = pytest.StashKey[dict[str, SlurmAccounting]]()  # by combo_id
# The job ledger (slurm): the one being written by this session's
# submissions, or the one --resume read; None outside slurm and in dry runs.
_LEDGER = pytest.StashKey[JobLedger | None]()
# --resume: the run manifest of the root being reopened (its ids are adopted,
# its files never rewritten); None otherwise.
_RESUMED_RUN = pytest.StashKey[RunManifest | None]()


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("combo", "combinatorial driver test runner")
    group.addoption(
        "--application",
        default=None,
        help=(
            "Run only suites of this application (registry name, e.g. cece); "
            "overrides ASSAY_APPLICATION. Without it the application is inferred "
            "from the selected suites, which must agree. A bare --application "
            "runs that application's default suite."
        ),
    )
    group.addoption(
        "--suite-config",
        default=None,
        help=(
            "Suite selector: an existing file path, or a regex fullmatched "
            "against each suite's file name or search-root-relative path. "
            "Candidates are the *-suite.yaml files found recursively under "
            "ASSAY_SUITE_CONFIG_SEARCH_PATH (os.pathsep-separated) plus the "
            "built-in config directory; every match runs — several matches "
            "run as one multi-suite session. Default: the application's "
            "default suite (simple-maccity-suite.yaml for cece)."
        ),
    )
    group.addoption(
        "--record-benchmarks",
        action="store_true",
        help=(
            "At session end, append this run's benchmark rows (one per executed "
            "combination; always written to <output root>/benchmarks.csv) to each "
            "selected suite's committed configuration file, "
            "src/tests/config/<application>/<configuration>/benchmarks.csv — "
            "review the diff and commit."
        ),
    )
    group.addoption(
        "--upload-output",
        action="store_true",
        help=(
            "At session end, after every other artifact, upload the whole "
            "output root to ASSAY_OUTPUT_STORE as one zip (off by default; a "
            "dry-run session uploads nothing)."
        ),
    )
    group.addoption(
        "--combo-output-root",
        default=None,
        help=(
            "Root artifact directory; relative paths resolve against the "
            "application checkout (its container mount under docker). Default: "
            "a pytest-managed temporary directory."
        ),
    )
    group.addoption(
        "--combo-clean-root",
        action="store_true",
        help=(
            "Remove an existing output root before running (default: existing root "
            "is an error). Only a previous harness root — one with run.yaml — is removed."
        ),
    )
    group.addoption(
        "--dry-run",
        action="store_true",
        help=(
            "Generate every combination's config and the session artifacts "
            "(run.yaml, combos.csv, test-report.csv) but skip driver execution; "
            "every combo test skips."
        ),
    )
    group.addoption(
        "--publish-baselines",
        action="store_true",
        help=(
            "At session end, publish every compared combination whose driver "
            "run passed (and no test but the old comparison failed) as a new "
            "baseline under ASSAY_BASELINE_STORE, and repoint the suite files "
            "at the new ULIDs. Needs the AWS CLI and credentials it can find."
        ),
    )
    group.addoption(
        "--no-suite-update",
        action="store_true",
        help="With --publish-baselines: publish, but leave the suite files alone.",
    )
    group.addoption(
        "--submit-only",
        action="store_true",
        help=(
            "slurm runtime: submit every combination's job, write jobs.yaml at "
            "the output root, and stop — every combo test skips naming its job "
            "id, no test report or benchmarks are written. Evaluate later with "
            "--resume (ufs-chem-assay watch runs it)."
        ),
    )
    group.addoption(
        "--resume",
        action="store_true",
        help=(
            "slurm runtime: open an existing output root (--combo-output-root, "
            "required) instead of creating one — adopt its run_id and its "
            "combination ids from jobs.yaml, wait for jobs still queued, then "
            "run every test and the session-end pipeline over the finished jobs. "
            "run.yaml, combos.csv and the generated configs are never rewritten."
        ),
    )
    group.addoption(
        "--baseline-atol",
        type=float,
        default=None,
        help=(
            "Absolute data tolerance for every baseline comparison this session, "
            "over ASSAY_BASELINE_ATOL and the entries' own atol (0 = bit-for-bit)."
        ),
    )
    group.addoption(
        "--baseline-rtol",
        type=float,
        default=None,
        help=(
            "Relative data tolerance (x |baseline|) for every baseline comparison "
            "this session, over ASSAY_BASELINE_RTOL and the entries' own rtol; "
            "~2.2e-16 is one float64 ULP."
        ),
    )


def _root_dir_source(app: Application) -> str:
    return f"set {app.env_prefix}ROOT_DIR"


def _validate_session_flags(config: pytest.Config, settings: Settings) -> tuple[bool, bool]:
    submit_only = bool(config.getoption("--submit-only"))
    resume = bool(config.getoption("--resume"))
    for flag, given in (("--submit-only", submit_only), ("--resume", resume)):
        if given and settings.runtime is not Runtime.SLURM:
            raise pytest.UsageError(
                f"{flag} needs the slurm runtime; {settings.platform.value} runs "
                f"{settings.runtime.value}"
            )
    if submit_only and resume:
        raise pytest.UsageError(
            "--submit-only and --resume are the two halves of one session; pass one"
        )
    if resume:
        if config.getoption("--combo-clean-root"):
            raise pytest.UsageError(
                "--resume and --combo-clean-root: a resumed root is kept, never removed"
            )
        if config.getoption("--dry-run"):
            raise pytest.UsageError(
                "--resume and --dry-run: there is nothing to resume in a dry run"
            )
        if config.getoption("--combo-output-root") is None:
            raise pytest.UsageError("--resume needs --combo-output-root: the root to reopen")
    if settings.enable_baseline_comparisons and (
        settings.baseline_atol is not None or settings.baseline_rtol is not None
    ):
        logger.info(
            "baseline tolerance override for every entry: atol=%s rtol=%s",
            "entry" if settings.baseline_atol is None else settings.baseline_atol,
            "entry" if settings.baseline_rtol is None else settings.baseline_rtol,
        )
    if config.getoption("--no-suite-update") and not config.getoption("--publish-baselines"):
        raise pytest.UsageError("--no-suite-update has no effect without --publish-baselines")
    return submit_only, resume


def _probe_remote_stores(config: pytest.Config, settings: Settings, *, submit_only: bool) -> None:
    if config.getoption("--publish-baselines") and settings.baseline_store.startswith("s3://"):
        # Fail fast: a node without network (an HPC compute node) must not
        # run the whole suite only to fail the publish at the end.
        try:
            check_reachable(settings.baseline_store)
        except ConnectionError as exc:
            raise pytest.UsageError(
                f"--publish-baselines: {exc}; run without the flag and publish "
                "afterwards from a node with network: ufs-chem-assay "
                "publish-baselines --output-root=<this run's output root>"
            ) from exc

    if config.getoption("--upload-output") and settings.output_store.startswith("s3://"):
        # Fail fast, as for --publish-baselines: a node without network must
        # not run the whole suite only to fail the upload at the end.
        try:
            check_reachable(settings.output_store)
        except ConnectionError as exc:
            raise pytest.UsageError(
                f"--upload-output: {exc}; run without the flag and upload "
                "afterwards from a node with network: ufs-chem-assay "
                "upload-output --output-root=<this run's output root>"
            ) from exc
    deferred = [
        flag
        for flag in ("--publish-baselines", "--record-benchmarks", "--upload-output")
        if submit_only and config.getoption(flag)
    ]
    if deferred:
        # The probes above ran; the actions belong to the evaluating session.
        logger.info("--submit-only: %s deferred to --resume", ", ".join(deferred))


def _build_suite_contexts(
    app: Application, suites: list[tuple[Path, SuiteConfig]]
) -> list[SuiteContext]:
    contexts: list[SuiteContext] = []
    for suite_path, suite in suites:
        # Selector validation happens here, against the loaded base config,
        # before any container runs.
        base_config = app.config_model.from_yaml(suite.config_path)
        try:
            combos = enumerate_combos(app.dimensions(suite.sweep, base_config))
            baselines = resolve_baseline_comparisons(app, suite.baseline_comparisons, combos)
        except ValueError as exc:
            raise pytest.UsageError(str(exc)) from exc
        contexts.append(
            SuiteContext(path=suite_path, suite=suite, combos=combos, baselines=baselines)
        )
    return contexts


def _prepare_explicit_output_root(
    config: pytest.Config,
    settings: Settings,
    app: Application,
    app_settings: ApplicationSettings,
    contexts: list[SuiteContext],
    *,
    resume: bool,
) -> tuple[ComboRoots | None, RunManifest | None, JobLedger | None]:
    option = config.getoption("--combo-output-root")
    if option is None:
        return None, None, None
    if app_settings.root_dir is None:
        raise pytest.UsageError(
            "--combo-output-root resolves against the application checkout; "
            + _root_dir_source(app)
        )
    # A host path; under docker one outside the checkout is mounted at
    # RESOLUTION_CONVENTIONS.container_output_root.
    resolved_roots = resolve_output_roots(
        option,
        app_settings.root_dir,
        settings.runtime,
        container_workdir=app.container_workdir,
    )
    host_root = resolved_roots.host
    resumed: RunManifest | None = None
    ledger: JobLedger | None = None
    if resume:
        resumed, ledger = _reopen_root(host_root, contexts)
    elif host_root.exists():
        if not config.getoption("--combo-clean-root"):
            raise pytest.UsageError(
                f"output root {host_root} already exists; move it aside or pass --combo-clean-root"
            )
        # Only a previous harness output root (run.yaml at its top) is
        # ever removed: an absolute output root under native/slurm can
        # point anywhere, and --combo-clean-root must not be a way to
        # delete an arbitrary directory.
        if not (host_root / CONVENTIONS.run_manifest).is_file():
            raise pytest.UsageError(
                f"output root {host_root} exists but is not a previous harness "
                "output root (no run.yaml); refusing --combo-clean-root — move it aside"
            )
        _refuse_a_live_root(host_root)
        shutil.rmtree(host_root)
    return resolved_roots, resumed, ledger


def pytest_sessionstart(session: pytest.Session) -> None:
    config = session.config
    # Init kwargs beat env vars in pydantic-settings, so the flags win over
    # ASSAY_APPLICATION / ASSAY_BASELINE_ATOL / ASSAY_BASELINE_RTOL here
    # (Settings is frozen).
    overrides = {
        field: value
        for field, option in (
            ("application", "--application"),
            ("baseline_atol", "--baseline-atol"),
            ("baseline_rtol", "--baseline-rtol"),
        )
        if (value := config.getoption(option)) is not None
    }
    try:
        settings = Settings(**overrides)
    except ValidationError as exc:
        raise pytest.UsageError(str(exc)) from exc
    configure_logging(settings.log_level, command="pytest")
    use_cartopy_data_dir(settings.cartopy_data_dir)  # before any map is drawn
    config.stash[_SETTINGS] = settings
    submit_only, resume = _validate_session_flags(config, settings)
    _probe_remote_stores(config, settings, submit_only=submit_only)

    if config.args and all(
        "ufs_chem_assay" in Path(arg.split("::")[0]).parts for arg in config.args
    ):
        return

    # Selection, application, suite loading: the same sequence the CLI's
    # fetch runs (selection.resolve_suites); every failure is a usage error.
    try:
        resolved = resolve_suites(settings, config.getoption("--suite-config"))
    except ValueError as exc:
        raise pytest.UsageError(str(exc)) from exc
    app, app_settings = resolved.application, resolved.app_settings

    # The application commit is resolved at collection time, only when the
    # session collects driver tests (pytest_collection_modifyitems): a
    # harness-only session never touches the checkout, whatever the
    # environment names. Null until then.
    config.stash[_APPLICATION_COMMIT] = None
    config.stash[_HARNESS_VERSION] = harness_version()
    config.stash[_HARNESS_COMMIT] = harness_commit()

    # Every match runs: one suite is a single-suite session, several a
    # multi-suite session over the same flat output root.
    contexts = _build_suite_contexts(app, resolved.suites)

    # An explicit output root is resolved and guarded here, before anything
    # runs. The default (pytest tmp) root is created lazily in combo_roots —
    # it is freshly created each session and can never pre-exist.
    roots, resumed, ledger = _prepare_explicit_output_root(
        config, settings, app, app_settings, contexts, resume=resume
    )

    # One ULID per test run, generated at runtime only — never configuration;
    # a resumed session is the submit session's run and keeps its id.
    run_id = str(ULID()) if resumed is None else resumed.run_id
    logger.info(
        "%s run %s (application %s; %s suite(s): %s)",
        "resuming" if resumed is not None else "starting",
        run_id,
        app.name,
        len(contexts),
        ", ".join(context.suite.name for context in contexts),
    )
    config.stash[_RUN_ID] = run_id
    config.stash[_RESUMED_RUN] = resumed
    config.stash[_LEDGER] = ledger

    config.stash[_SETTINGS] = settings
    config.stash[_APPLICATION] = app
    config.stash[_APP_SETTINGS] = app_settings
    config.stash[_SUITE_CONTEXTS] = contexts
    # The pinned baselines: present ones are used as is; absent ones are
    # synced from the store now — the one deliberate case of the session
    # touching the network (baselines are the harness's own small,
    # immutable artifacts; inputs are the driver's and never fetched here).
    # A dry run classifies only; comparisons off means nothing is looked at.
    states: dict[str, StagedBaseline] = {}
    if settings.enable_baseline_comparisons:
        for staged in ensure_baselines(
            [context.suite for context in contexts],
            settings.baseline_store,
            settings.baseline_root_dir,
            dry_run=bool(config.getoption("--dry-run")),
        ):
            states[staged.ulid] = staged
    config.stash[_BASELINE_STATES] = states
    config.stash[_EXPLICIT_ROOTS] = roots
    # test-report.csv rows, keyed by nodeid in execution order; filled by the
    # pytest_runtest_makereport wrapper below.
    config.stash[_REPORT_ROWS] = {}
    # Every executed combination's outcome and, where the platform has
    # accounting, its job's numbers — the benchmark rows' raw material.
    config.stash[_DRIVER_RESULTS] = {}
    config.stash[_ACCOUNTING] = {}


def _refuse_a_live_root(host_root: Path) -> None:
    """--combo-clean-root on a root whose ledger lists jobs still in the
    queue would delete the directory they write into: refuse, naming the
    way out. A root without a ledger (docker, native, a dry run) or with
    every job gone is cleaned as always."""
    try:
        ledger = read_ledger(host_root)
    except ValueError:
        return
    live = sorted(job_id for ids in queued_jobs(ledger).values() for job_id in ids)
    if live:
        raise pytest.UsageError(
            f"output root {host_root} has {len(live)} job(s) still in the Slurm "
            f"queue (job ids {', '.join(live)}); wait for them (ufs-chem-assay "
            f"watch) or cancel them (ufs-chem-assay cancel --output-root={host_root}) "
            "before cleaning"
        )


def _reopen_root(host_root: Path, contexts: list[SuiteContext]) -> tuple[RunManifest, JobLedger]:
    """--resume: the root must be a submitted run (run.yaml and jobs.yaml)
    of exactly the selected suites, and the ledger must name exactly the
    enumerated combinations, whose fresh ULIDs are replaced by the recorded
    ones in place (the contexts' combos lists are rebound). Usage errors
    name what differs — the suite file or the selection changed since the
    submission."""
    if not (host_root / CONVENTIONS.run_manifest).is_file():
        raise pytest.UsageError(
            f"--resume: {host_root} is not a run's output root (no {CONVENTIONS.run_manifest})"
        )
    run = read_run(host_root)
    try:
        ledger = read_ledger(host_root)
    except ValueError as exc:
        raise pytest.UsageError(f"--resume: {exc}") from exc
    recorded = sorted(suite.name for suite in run.suites)
    selected = sorted(context.suite.name for context in contexts)
    if recorded != selected:
        raise pytest.UsageError(
            f"--resume: run {run.run_id} executed suite(s) {recorded}, the "
            f"selection loads {selected}; pass the same --suite-config"
        )
    recorded_ids = {(job.suite, job.combo): job.combo_id for job in ledger.jobs}
    claimed: set[tuple[str, str]] = set()
    missing: list[str] = []
    for context in contexts:
        rebound: list[Combo] = []
        for combo in context.combos:
            key = (context.suite.name, combo.name)
            if key in recorded_ids:
                claimed.add(key)
                rebound.append(combo.model_copy(update={"combo_id": recorded_ids[key]}))
            else:
                missing.append(f"{context.suite.name}/{combo.name}")
                rebound.append(combo)
        context.combos[:] = rebound
    unclaimed = sorted(f"{s}/{c}" for (s, c) in set(recorded_ids) - claimed)
    if missing or unclaimed:
        parts = []
        if missing:
            parts.append(
                f"{len(missing)} combination(s) have no recorded job: {', '.join(missing)}"
            )
        if unclaimed:
            parts.append(
                f"{len(unclaimed)} recorded job(s) match no combination: {', '.join(unclaimed)}"
            )
        raise pytest.UsageError(
            f"--resume: {host_root} does not match the selection (the suite or "
            "-k changed since submission): " + "; ".join(parts)
        )
    return run, ledger


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Resolve the application commit and fail fast when driver execution is
    coming but no application root is configured. Collection time (not
    sessionstart) so harness-only runs — which collect no driver-executing
    tests — never touch the checkout, whatever CECE_ROOT_DIR names; still
    before any test executes."""
    needs_driver = any("driver_run" in getattr(item, "fixturenames", ()) for item in items)
    if not needs_driver:
        return
    app = config.stash[_APPLICATION]
    app_settings = config.stash[_APP_SETTINGS]
    # A real run always runs against a checked-out application when a root
    # is configured: an unresolvable commit SHA is a fatal misconfiguration.
    # A dry run reads nothing from the application (the root is only the
    # job scripts' --chdir), so there it records null and says why — the
    # setup order is harness suite, dry run, then clone and build. No
    # configured root records null either way.
    dry_run = bool(config.getoption("--dry-run"))
    try:
        config.stash[_APPLICATION_COMMIT] = app_settings.commit_sha()
    except ValueError as exc:
        if not dry_run:
            raise pytest.UsageError(str(exc)) from exc
        logger.warning("%s; --dry-run records application_commit: null", exc)
        config.stash[_APPLICATION_COMMIT] = None
    resumed = config.stash.get(_RESUMED_RUN, None)
    if resumed is not None and resumed.application_commit != config.stash[_APPLICATION_COMMIT]:
        # run.yaml stays what it was: that is the build the jobs ran.
        logger.warning(
            "the %s checkout moved from %s to %s since submission; the jobs ran "
            "the earlier build, which run.yaml records",
            app.name,
            resumed.application_commit,
            config.stash[_APPLICATION_COMMIT],
        )
    if dry_run:
        return
    if app_settings.root_dir is None:
        raise pytest.UsageError(
            f"driver execution requires the {app.name} checkout root; " + _root_dir_source(app)
        )
    if not app_settings.root_dir.is_dir():
        raise pytest.UsageError(
            f"{app.name} root {app_settings.root_dir} is not an existing directory; "
            f"check {app.env_prefix}ROOT_DIR"
        )
    # The suites' declared inputs must be present: the session never
    # downloads (that is the CLI's `fetch`), it fails fast and says how.
    data_dir = app.data_dir(app_settings.root_dir)
    missing: list[Path] = []
    for context in config.stash[_SUITE_CONTEXTS]:
        for path in missing_inputs(context.suite.inputs, data_dir):
            if path not in missing:
                missing.append(path)
    if missing:
        selector = config.getoption("--suite-config") or app.default_suite
        raise pytest.UsageError(
            "declared inputs are missing: "
            + ", ".join(str(path) for path in missing)
            + f"; stage them with: uv run ufs-chem-assay fetch --suite-config={selector}"
        )


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item,
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Collect every combo-parameterized test's outcome for test-report.csv.
    A test's phases combine via worst_result (failed > skipped > passed), so
    fixture skips (dry run, failed driver) and teardown failures report
    truthfully. Non-combo tests are not reported."""
    report = yield
    callspec = getattr(item, "callspec", None)
    param = callspec.params.get("driver_run") if callspec is not None else None
    rows = item.config.stash.get(_REPORT_ROWS, None)
    if not isinstance(param, tuple) or rows is None:
        return report
    context, combo = param
    if not isinstance(context, SuiteContext) or not isinstance(combo, Combo):
        return report
    row = rows.get(item.nodeid)
    if row is None:
        row = TestReportRow(
            pytest_name=item.name,
            application=item.config.stash[_APPLICATION].name,
            suite=context.suite.name,
            combo_id=combo.combo_id,
            combo=combo.name,
            result="passed",
        )
        rows[item.nodeid] = row
    row.result = worst_result(row.result, report.outcome)
    return report


def _finish_benchmarks(
    config: pytest.Config,
    roots: ComboRoots,
    contexts: list[SuiteContext],
    report_rows: dict[str, TestReportRow],
) -> None:
    try:
        benchmark_rows = _benchmark_rows(config, roots, contexts, report_rows)
        write_benchmarks_csv(list(benchmark_rows.values()), roots.host / CONVENTIONS.benchmarks)
        for combo_id, row in benchmark_rows.items():
            write_benchmarks_csv([row], roots.host / combo_id / CONVENTIONS.benchmarks)
        if benchmark_rows and config.getoption("--record-benchmarks"):
            _record_benchmarks(contexts, benchmark_rows)
    except Exception as exc:  # the hook must not fail the session
        logger.error(
            "benchmarks failed: %s; record the run later: ufs-chem-assay "
            "record-benchmarks --output-root=%s",
            exc,
            roots.host,
        )


def _finish_publish_baselines(
    config: pytest.Config,
    roots: ComboRoots,
    contexts: list[SuiteContext],
    report_rows: dict[str, TestReportRow],
) -> None:
    settings = config.stash[_SETTINGS]
    if not settings.enable_baseline_comparisons:
        logger.info(
            "baseline comparisons are disabled; publishing anyway (the gate saw no comparison test)"
        )
    try:
        publish_session(
            roots.host,
            [
                SuiteInput(
                    path=context.path,
                    suite=context.suite,
                    baselines=context.baselines,
                    combo_ids={combo.name: combo.combo_id for combo in context.combos},
                )
                for context in contexts
            ],
            list(report_rows.values()),
            store=settings.baseline_store,
            baseline_root=settings.baseline_root_dir,
            suite_update=not config.getoption("--no-suite-update"),
        )
    except Exception as exc:  # the hook must not fail the session
        logger.error(
            "publishing baselines failed: %s; the run is intact — publish it "
            "from a node with network: ufs-chem-assay publish-baselines "
            "--output-root=%s",
            exc,
            roots.host,
        )


def _finish_stats_and_plots(
    config: pytest.Config,
    roots: ComboRoots,
    contexts: list[SuiteContext],
) -> None:
    # Only combos whose suite enabled stats produced a CSV, so the glob is
    # already gated; per-suite plot gates apply to each suite's slice.
    combo_csvs = sorted(roots.host.glob("*/*-stats.csv"))
    if combo_csvs:
        stats = concatenate_stats_csvs(combo_csvs, roots.host / CONVENTIONS.descriptive_stats)
        for context in contexts:
            if not context.suite.plotting.enabled:
                continue
            suite_stats = stats[stats["suite"] == context.suite.name]
            if not suite_stats.empty:
                render_all_plots(roots.host, suite_stats, context.suite.plotting)

    comparison_csvs = sorted(roots.host.glob("*/*-stats-comparison.csv"))
    if comparison_csvs:
        comparison_stats = concatenate_comparison_csvs(
            comparison_csvs, roots.host / CONVENTIONS.stats_comparison
        )
        settings = config.stash[_SETTINGS]
        baseline_root = settings.baseline_root_dir or Path.cwd()
        for context in contexts:
            resolved = context.baselines
            pairs = [
                (
                    roots.host / combo.combo_id,
                    baseline_root / resolved[combo.name].ulid,
                )
                for combo in context.combos
                if combo.name in resolved and resolved[combo.name].plot
            ]
            suite_comparisons = comparison_stats[comparison_stats["suite"] == context.suite.name]
            if pairs and not suite_comparisons.empty:
                render_all_bias_plots(pairs, suite_comparisons, context.suite.plotting)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Session-end artifact pipeline, in order: test report -> stats concat ->
    per-suite overview plots -> comparison-stats concat -> per-suite bias
    plots. The output root is flat across suites; concatenated CSVs carry
    application and suite columns, and each suite's plots render from its
    own slice so color scales never mix suites. Bias plotting is independent
    of the overview plotting/stats gates: its scale derives from the
    comparison CSV and it is governed per comparison entry. A --submit-only
    session has no verdicts: it names the ledger and stops here. Under
    slurm the ledger is rewritten last, with the evaluation's time and
    status."""
    config = session.config
    contexts = config.stash.get(_SUITE_CONTEXTS, None)
    roots = config.stash.get(_REALIZED_ROOTS, None)
    if contexts is None or roots is None:
        return
    ledger = config.stash.get(_LEDGER, None)
    if config.getoption("--submit-only"):
        logger.info(
            "%s job(s) submitted for run %s: %s at %s; evaluate with: "
            "ufs-chem-assay watch (or run --stage resume)",
            len(ledger.jobs) if ledger is not None else 0,
            config.stash[_RUN_ID],
            CONVENTIONS.job_ledger,
            roots.host,
        )
        return

    report_rows = config.stash.get(_REPORT_ROWS, {})
    if report_rows:
        write_test_report_csv(list(report_rows.values()), roots.host / CONVENTIONS.test_report)

    # Benchmarks: the per-run file (header only after a dry run), each
    # executed combination's own file — before publishing, so a published
    # baseline carries its row — and, with --record-benchmarks, the rows
    # appended to each suite's committed configuration file for the user to
    # commit. Rows never change once written. Never raises into pytest.
    _finish_benchmarks(config, roots, contexts, report_rows)

    # Publication right after the report is on disk and before the plots (a
    # plotting failure must not cost a publish). Never raises into pytest:
    # the session's exit status is the tests' verdict.
    if config.getoption("--publish-baselines"):
        _finish_publish_baselines(config, roots, contexts, report_rows)

    _finish_stats_and_plots(config, roots, contexts)

    # Last: the whole root, as it now stands, to the output store under the
    # run ULID. A dry-run session has nothing worth keeping. Never raises
    # into pytest; the post-hoc command is named on failure.
    if config.getoption("--upload-output"):
        _upload_output(config, roots)

    # The ledger's last word, after everything else: when the jobs were
    # evaluated and with what status (so `watch` moves on, and an uploaded
    # root says "not yet evaluated" only if the session died before here).
    if ledger is not None:
        ledger.evaluated_at = datetime.now(UTC)
        ledger.exit_status = int(exitstatus)
        write_ledger(ledger, roots.host)


def _upload_output(config: pytest.Config, roots: ComboRoots) -> None:
    settings = config.stash[_SETTINGS]
    if config.getoption("--dry-run"):
        logger.info("dry run: output not uploaded (nothing executed)")
        return
    try:
        record = upload_output(roots.host, settings.output_store)
    except Exception as exc:  # the hook must not fail the session
        logger.error(
            "uploading output failed: %s; upload it later: ufs-chem-assay "
            "upload-output --output-root=%s",
            exc,
            roots.host,
        )
        return
    logger.info(
        "uploaded run %s -> %s (%s file(s), %s bytes)",
        record.run_id,
        record.destination,
        record.files,
        record.bytes,
    )


def _benchmark_rows(
    config: pytest.Config,
    roots: ComboRoots,
    contexts: list[SuiteContext],
    report_rows: dict[str, TestReportRow],
) -> dict[str, BenchmarkRow]:
    """One row per executed combination, keyed by combo_id (empty after a
    dry run): the run manifest, the driver call's outcome and clock, the
    tests' verdicts, the pinned baseline and its state, the accounting."""
    results = config.stash.get(_DRIVER_RESULTS, {})
    if not results:
        return {}
    run = read_run(roots.host)
    app = config.stash[_APPLICATION]
    states = config.stash.get(_BASELINE_STATES, {})
    accounting = config.stash.get(_ACCOUNTING, {})
    recorded_at = datetime.now(UTC)
    rows: dict[str, BenchmarkRow] = {}
    for context in contexts:
        for combo in context.combos:
            result = results.get(combo.combo_id)
            if result is None:
                continue
            fingerprint = app.config_fingerprint(
                app.generated_config_path(result.combo_dir, combo.combo_id)
            )
            entry = context.baselines.get(combo.name)
            baseline: tuple[str | None, str | None] | None = None
            if entry is not None:
                staged = states.get(entry.ulid)
                state = staged.state if staged is not None else None
                baseline = (None if state == "unpublished" else entry.ulid, state)
            rows[combo.combo_id] = collect_row(
                recorded_at=recorded_at,
                run=run,
                suite=context.suite.name,
                combo=combo.name,
                combo_id=combo.combo_id,
                config_sha256=hashlib.sha256(fingerprint.encode()).hexdigest(),
                timeout_s=result.timeout_s,
                duration_s=result.duration_s,
                error=result.error,
                combo_dir=result.combo_dir,
                accounting=accounting.get(combo.combo_id),
                test_results={
                    row.pytest_name.split("[", 1)[0]: row.result
                    for row in report_rows.values()
                    if row.combo_id == combo.combo_id
                },
                baseline=baseline,
            )
    return rows


def _record_benchmarks(contexts: list[SuiteContext], rows: dict[str, BenchmarkRow]) -> None:
    """Append each suite's rows to its committed configuration file."""
    for context in contexts:
        mine = [rows[combo.combo_id] for combo in context.combos if combo.combo_id in rows]
        if mine:
            append_benchmarks(context.path.parent / CONVENTIONS.benchmarks, mine)
            logger.info(
                "%s: review the diff and commit it",
                context.path.parent / CONVENTIONS.benchmarks,
            )


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    if "driver_run" in metafunc.fixturenames:
        contexts = metafunc.config.stash[_SUITE_CONTEXTS]
        multi = len(contexts) > 1

        def combo_part(context: SuiteContext, combo: Combo) -> str:
            # Suite-qualified only in multi-suite sessions, so single-suite
            # test ids stay exactly as they always were.
            return f"{context.suite.name}/{combo.name}" if multi else combo.name

        if "species_name" in metafunc.fixturenames:
            # Joint parametrization: combos pair only with their own suite's
            # configured species (a cross product would leak species across
            # suites). Hand-built ids preserve pytest's dash-joined format.
            triples = [
                ((context, combo), species)
                for context in contexts
                for combo in context.combos
                for species in sorted(context.suite.assertions.species or {})
            ]
            metafunc.parametrize(
                "driver_run,species_name",
                triples,
                ids=[f"{combo_part(pair[0], pair[1])}-{species}" for pair, species in triples],
                indirect=["driver_run"],
            )
        else:
            pairs = [(context, combo) for context in contexts for combo in context.combos]
            metafunc.parametrize(
                "driver_run",
                pairs,
                ids=[combo_part(context, combo) for context, combo in pairs],
                indirect=True,
            )


@pytest.fixture(scope="session")
def settings(request: pytest.FixtureRequest) -> Settings:
    return request.config.stash[_SETTINGS]


@pytest.fixture(scope="session")
def application(request: pytest.FixtureRequest) -> Application:
    """The session's application adapter."""
    return request.config.stash[_APPLICATION]


@pytest.fixture(scope="session")
def app_settings(request: pytest.FixtureRequest) -> ApplicationSettings:
    """The session application's settings (checkout, image, driver)."""
    return request.config.stash[_APP_SETTINGS]


def _owning_context(request: pytest.FixtureRequest) -> SuiteContext:
    """The SuiteContext owning the requesting item's driver_run param: how
    per-suite values reach tests without changing test signatures. Only
    meaningful for driver_run-parametrized items (function-scoped callers)."""
    callspec = getattr(request.node, "callspec", None)
    assert callspec is not None, "requires a driver_run-parametrized test"
    context, _combo = callspec.params["driver_run"]
    assert isinstance(context, SuiteContext)
    return context


@pytest.fixture
def suite_assertions(request: pytest.FixtureRequest) -> Assertions:
    """The owning suite's assertions for this item's combination."""
    return _owning_context(request).suite.assertions


@pytest.fixture
def suite_analysis(request: pytest.FixtureRequest) -> Analysis:
    """The owning suite's analysis switches for this item's combination."""
    return _owning_context(request).suite.analysis


@pytest.fixture
def baseline_states(request: pytest.FixtureRequest) -> dict[str, StagedBaseline]:
    """Every pinned baseline as found or staged at session start, by ULID."""
    return request.config.stash[_BASELINE_STATES]


@pytest.fixture
def baseline_comparisons(
    request: pytest.FixtureRequest,
) -> dict[str, BaselineComparison]:
    """The owning suite's resolved baseline entries, keyed by combo name."""
    return _owning_context(request).baselines


@pytest.fixture
def run_context(request: pytest.FixtureRequest) -> RunContext:
    return RunContext(
        run_id=request.config.stash[_RUN_ID],
        application=request.config.stash[_APPLICATION].name,
        suite=_owning_context(request).suite.name,
    )


@pytest.fixture(scope="session")
def dask_client(settings: Settings) -> Iterator["Client"]:
    """Session distributed client for the analysis computations. Requested
    lazily (request.getfixturevalue) so disabled-analysis runs never pay
    cluster startup. dask_nworkers unset -> all available cores."""
    from dask.distributed import Client, LocalCluster

    cluster_kwargs: dict[str, object] = {"dashboard_address": None}
    if settings.dask_nworkers is not None:
        cluster_kwargs["n_workers"] = settings.dask_nworkers
    cluster = LocalCluster(**cluster_kwargs)
    client = Client(cluster)
    logger.info("started dask client with %s worker(s)", len(cluster.workers))
    yield client
    client.close()
    cluster.close()


@pytest.fixture(scope="session")
def combo_roots(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> ComboRoots:
    roots = request.config.stash[_EXPLICIT_ROOTS]
    if roots is None:
        # Default: all test-generated data goes to a pytest temp directory —
        # bind-mounted into the container at a fixed path under docker, seen
        # directly by the driver natively.
        host = tmp_path_factory.mktemp("combo_runs")
        if request.config.stash[_SETTINGS].runtime is Runtime.DOCKER:
            roots = ComboRoots(
                host=host,
                driver=RESOLUTION_CONVENTIONS.container_output_root,
                needs_mount=True,
            )
        else:  # native / slurm: the driver sees the host filesystem
            roots = ComboRoots(host=host, driver=PurePosixPath(host), needs_mount=False)
    # Stash the realized roots for pytest_sessionfinish (hooks cannot request
    # fixtures; the tmp-default root only exists once this fixture has run).
    request.config.stash[_REALIZED_ROOTS] = roots

    # Write the run manifest as soon as the root is realized, so even a run
    # that dies mid-way records what ran (combos.csv follows immediately
    # after config generation — its values come from the generated configs).
    # A resumed root already has its manifest: the submit session's, kept.
    if request.config.stash[_RESUMED_RUN] is not None:
        return roots
    roots.host.mkdir(parents=True, exist_ok=True)
    settings = request.config.stash[_SETTINGS]
    app = request.config.stash[_APPLICATION]
    root_dir = request.config.stash[_APP_SETTINGS].root_dir
    # Inputs as found at session start — presence and size, never a digest
    # (hashing is fetch's job). Without a checkout the path is recorded
    # relative to the data directory the inputs would be staged in.
    data_dir = app.data_dir(root_dir) if root_dir is not None else Path(app.data_dirname)
    inputs: list[RecordedInput] = []
    for context in request.config.stash[_SUITE_CONTEXTS]:
        for entry in context.suite.inputs:
            path = data_dir / entry.dst
            inputs.append(
                RecordedInput(
                    suite=context.suite.name,
                    url=entry.url,
                    path=path,
                    sha256=entry.sha256,
                    bytes=path.stat().st_size if path.is_file() else None,
                )
            )
    manifest = RunManifest(
        run_id=request.config.stash[_RUN_ID],
        # Set by `run`'s scheduler for the stage scripts it starts; an empty
        # or absent value is a session pytest ran directly.
        graph_run_id=os.environ.get(CONVENTIONS.env_var("GRAPH_RUN_ID")) or None,
        application=app.name,
        application_commit=request.config.stash[_APPLICATION_COMMIT],
        harness_version=request.config.stash[_HARNESS_VERSION],
        harness_commit=request.config.stash[_HARNESS_COMMIT],
        platform=settings.platform,
        runtime=settings.runtime,
        modulefile=request.config.stash[_APP_SETTINGS].modulefile,
        build_type=request.config.stash[_APP_SETTINGS].build_type(),
        launch=(
            LaunchRecord(
                sbatch_args=settings.sbatch_args,
                srun_args=settings.srun_args,
                job_env=settings.job_env_pairs,
            )
            if settings.runtime is Runtime.SLURM
            else None
        ),
        suites=[context.suite for context in request.config.stash[_SUITE_CONTEXTS]],
        inputs=inputs,
        baselines=[staged.recorded() for staged in request.config.stash[_BASELINE_STATES].values()],
    )
    manifest.to_yaml(roots.host / CONVENTIONS.run_manifest)
    return roots


@pytest.fixture(scope="session")
def generated_combos(
    request: pytest.FixtureRequest, combo_roots: ComboRoots
) -> dict[str, GeneratedCombo]:
    """Generate every suite's every combo config up front (flat root: combo
    ULIDs are unique across suites), then write combos.csv — the
    effective-parameter table reads the generated configs, and writing it
    here keeps the record complete before any driver executes."""
    generated: dict[str, GeneratedCombo] = {}
    entries: list[tuple[str, Combo, list[ParameterRow]]] = []
    settings = request.config.stash[_SETTINGS]
    app = request.config.stash[_APPLICATION]
    app_settings = request.config.stash[_APP_SETTINGS]
    resuming = request.config.stash[_RESUMED_RUN] is not None
    for context in request.config.stash[_SUITE_CONTEXTS]:
        for combo in context.combos:
            # Storage carries no semantics: directories and filenames are the
            # combo's runtime ULID; combos.csv dereferences them.
            combo_dir = combo_roots.host / combo.combo_id
            driver_dir = combo_roots.driver / combo.combo_id
            config = app.build_config(
                combo,
                output_directory=str(driver_dir),
                config_path=context.suite.config_path,
            )
            if resuming:
                # The submit session wrote everything; build_config is
                # deterministic, so the in-memory record is the same — the
                # directory, the yaml, the job script are read, not written.
                generated[combo.combo_id] = GeneratedCombo(
                    host_dir=combo_dir,
                    driver_yaml=driver_dir
                    / app.generated_config_path(combo_dir, combo.combo_id).name,
                    config=config,
                )
                continue
            combo_dir.mkdir(parents=True)
            # The adapter writes the generated configuration (one file for
            # CECE; a directory for an application whose configuration is
            # one) and names the driver's argument.
            driver_yaml = driver_dir / app.write_config(config, combo_dir, combo.combo_id)
            if settings.runtime is Runtime.SLURM and app_settings.root_dir is not None:
                # The job script is a recorded artifact like the yaml: written
                # up front (dry runs included), rewritten identically before
                # submission. A checkout-less dry run has no job to describe
                # (nothing to --chdir into) and records none.
                write_job_script(
                    settings,
                    app_settings,
                    driver_yaml,
                    combo_dir / f"{combo.combo_id}.out",
                    timeout_s=min(context.suite.timeout_s, settings.run_timeout_s),
                    app=app,
                )
            generated[combo.combo_id] = GeneratedCombo(
                host_dir=combo_dir, driver_yaml=driver_yaml, config=config
            )
            entries.append((context.suite.name, combo, app.effective_parameters(combo, config)))
    if not resuming:
        write_combos_csv(
            entries,
            run_id=request.config.stash[_RUN_ID],
            application=app.name,
            csv_path=combo_roots.host / CONVENTIONS.combos_csv,
        )
    return generated


@pytest.fixture(scope="session")
def submitted_jobs(
    request: pytest.FixtureRequest,
    combo_roots: ComboRoots,
    generated_combos: dict[str, GeneratedCombo],
    settings: Settings,
    app_settings: ApplicationSettings,
) -> dict[str, SubmittedJob]:
    """slurm: every combination's job, by combo_id — submitted here, in
    enumeration order, as soon as the scripts exist, the ledger rewritten
    after each submission (a refusal half-way leaves a truthful ledger and
    raises, so nothing is silently half-submitted); or, under --resume, the
    ledger's. Empty under docker/native (the driver runs inline) and in a
    dry run (nothing is submitted, no ledger)."""
    if settings.runtime is not Runtime.SLURM or request.config.getoption("--dry-run"):
        return {}
    ledger = request.config.stash[_LEDGER]
    if ledger is not None:  # --resume
        return {job.combo_id: job for job in ledger.jobs}
    app = request.config.stash[_APPLICATION]
    ledger = JobLedger(
        run_id=request.config.stash[_RUN_ID],
        application=app.name,
        submitted_by=submitted_by(),
    )
    request.config.stash[_LEDGER] = ledger
    jobs: dict[str, SubmittedJob] = {}
    for context in request.config.stash[_SUITE_CONTEXTS]:
        for combo in context.combos:
            generated = generated_combos[combo.combo_id]
            out_path = generated.host_dir / f"{combo.combo_id}.out"
            timeout_s = min(context.suite.timeout_s, settings.run_timeout_s)
            try:
                script, submitted = submit_driver_job(
                    settings,
                    app_settings,
                    generated.driver_yaml,
                    out_path,
                    timeout_s,
                    app=app,
                    host_yaml=generated.host_dir / generated.driver_yaml.name,
                )
            except subprocess.CalledProcessError as exc:
                write_ledger(ledger, combo_roots.host)
                said = (exc.stderr or exc.output or "").strip()
                logger.error(
                    "submission of combo %s refused after %s job(s): %s; cancel "
                    "them with: ufs-chem-assay cancel --output-root=%s",
                    combo.name,
                    len(ledger.jobs),
                    said or f"sbatch exited {exc.returncode}",
                    combo_roots.host,
                )
                raise
            job = SubmittedJob(
                suite=context.suite.name,
                combo=combo.name,
                combo_id=combo.combo_id,
                job_id=submitted.job_id,
                cluster=submitted.cluster,
                script=script,
                out_path=out_path,
                timeout_s=timeout_s,
                queue_wait_s=settings.slurm_queue_wait_s,
                submitted_at=datetime.now(UTC),
            )
            ledger.jobs.append(job)
            write_ledger(ledger, combo_roots.host)
            jobs[combo.combo_id] = job
            logger.info("submitted combo %s as Slurm job %s", combo.name, job.job_id)
    return jobs


@pytest.fixture(scope="session")
def driver_run(
    request: pytest.FixtureRequest,
    combo_roots: ComboRoots,
    generated_combos: dict[str, GeneratedCombo],
    submitted_jobs: dict[str, SubmittedJob],
    settings: Settings,
    application: Application,
    app_settings: ApplicationSettings,
) -> DriverRunResult:
    """Run the driver once per combination (session-scoped, parameterized on
    (suite context, combo) pairs) and capture the outcome without raising.
    Under slurm the job was submitted up front (submitted_jobs): this waits
    for it and judges it — or, under --submit-only, skips naming it."""
    context, combo = request.param
    assert isinstance(context, SuiteContext)
    assert isinstance(combo, Combo)
    # Effective timeout: the owning suite's value, capped by the settings
    # value when that is smaller.
    run_timeout_s = min(context.suite.timeout_s, settings.run_timeout_s)
    generated = generated_combos[combo.combo_id]
    out_path = generated.host_dir / f"{combo.combo_id}.out"

    if request.config.getoption("--dry-run"):
        # Everything up to here — enumeration, run.yaml, combos.csv, this
        # combo's generated config — happened for real; only execution is
        # skipped, and every dependent test skips with this reason.
        logger.info("dry run: skipping driver execution for combo %s", combo.name)
        pytest.skip("dry run: driver execution skipped")

    if settings.runtime is Runtime.SLURM:
        return _slurm_driver_run(request, combo, generated, submitted_jobs)

    logger.info("running combo %s (timeout=%ss)", combo.name, run_timeout_s)
    start = time.monotonic()
    error: Exception | None = None
    execution = DriverExecution(job_id=None)
    try:
        execution = run_driver(
            settings,
            application,
            app_settings,
            driver_yaml=generated.driver_yaml,
            out_path=out_path,
            timeout_s=run_timeout_s,
            output_mount=combo_roots.output_mount,
            host_yaml=generated.host_dir / generated.driver_yaml.name,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        error = exc
    duration = time.monotonic() - start
    if error is None:
        logger.info("combo %s completed in %.1fs", combo.name, duration)
    else:
        logger.error(
            "combo %s FAILED after %.1fs: %s",
            combo.name,
            duration,
            type(error).__name__,
        )

    result = DriverRunResult(
        combo=combo,
        combo_dir=generated.host_dir,
        out_path=out_path,
        config=generated.config,
        error=error,
        execution=execution,
        duration_s=duration,
        timeout_s=run_timeout_s,
    )
    request.config.stash[_DRIVER_RESULTS][combo.combo_id] = result
    return result


def _slurm_driver_run(
    request: pytest.FixtureRequest,
    combo: Combo,
    generated: GeneratedCombo,
    submitted_jobs: dict[str, SubmittedJob],
) -> DriverRunResult:
    """The slurm half of driver_run: the combination's job is in the ledger;
    wait for it (polling), judge it by its accounting, and keep the
    accounting for the benchmark row. duration_s is submission to end,
    queue included, from the accounting's clock (this process's clock from
    submission when the accounting lacks it). Under --submit-only the test
    skips, naming the job; nothing waits."""
    settings = request.config.stash[_SETTINGS]
    job = submitted_jobs[combo.combo_id]
    if request.config.getoption("--submit-only"):
        pytest.skip(f"submitted as Slurm job {job.job_id}; evaluate with --resume")
    logger.info("waiting for combo %s (Slurm job %s)", combo.name, job.job_id)
    error: Exception | None = None
    execution = DriverExecution(job_id=job.job_id)
    try:
        execution = finish_driver_job(job, settings)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        error = exc
    accounting = execution.accounting
    if (
        accounting is None
        and PLATFORM_CONVENTIONS.accounting.get(settings.platform) is Accounting.SACCT
    ):
        # A failed or cancelled job: the runner raised before returning its
        # accounting, and that is when the accounting matters most.
        accounting = slurm_accounting(job.job_id, clusters=job.cluster)
    if accounting is not None:
        request.config.stash[_ACCOUNTING][combo.combo_id] = accounting
    if (
        accounting is not None
        and accounting.queue_s is not None
        and accounting.elapsed_s is not None
    ):
        duration = accounting.queue_s + accounting.elapsed_s
    else:
        duration = (datetime.now(UTC) - job.submitted_at).total_seconds()
    if error is None:
        logger.info("combo %s completed (%.1fs from submission)", combo.name, duration)
    else:
        logger.error(
            "combo %s FAILED (%.1fs from submission): %s",
            combo.name,
            duration,
            type(error).__name__,
        )
    result = DriverRunResult(
        combo=combo,
        combo_dir=generated.host_dir,
        out_path=job.out_path,
        config=generated.config,
        error=error,
        execution=DriverExecution(job_id=job.job_id, accounting=accounting),
        duration_s=duration,
        timeout_s=job.timeout_s,
    )
    request.config.stash[_DRIVER_RESULTS][combo.combo_id] = result
    return result
