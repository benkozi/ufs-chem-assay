"""The harness-wide conventions: the names every module agrees on — the
files a run writes and the tools read back, the staging directory, the
environment prefixes, the default stores — as one frozen, described model
instead of module-level constants repeated where they are used. Nothing
here is configurable: a change renames something on disk or in the
environment. Domain-specific names stay beside their domain
(`baselines.models.BaselineConventions`, `benchmarks.BenchmarkConventions`).
"""

from __future__ import annotations

from pydantic import ConfigDict, Field

from models.base import StrictModel


class Conventions(StrictModel):
    """The names the harness relies on across modules, in one place."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # ── environment ──────────────────────────────────────────────────────
    env_prefix: str = Field(
        "ASSAY_", description="Prefix of every harness setting in the environment"
    )
    env_file: str = Field(
        ".env", description="The cwd-relative dotenv file settings are also read from"
    )

    # ── default stores ───────────────────────────────────────────────────
    default_baseline_store: str = Field(
        "s3://ufs-chem/baselines",
        description="Where baselines are published unless a setting or run config says otherwise",
    )
    default_output_store: str = Field(
        "s3://ufs-chem/assay-output",
        description="Where upload-output copies a run's output root unless told otherwise",
    )

    # ── a run's files (written by the pytest session, read back by the CLI) ─
    run_manifest: str = Field(
        "run.yaml",
        description="The run manifest at an output root; its presence is what makes a directory a run",
    )
    test_report: str = Field(
        "test-report.csv",
        description="The per-test results of a run, at the output root",
    )
    combos_csv: str = Field(
        "combos.csv",
        description="The enumerated combinations of a run, at the output root",
    )
    descriptive_stats: str = Field(
        "descriptive_stats.csv",
        description="The concatenated per-variable statistics of a run, at the output root",
    )
    stats_comparison: str = Field(
        "stats-comparison.csv",
        description="The concatenated baseline comparisons of a run, at the output root",
    )
    benchmarks: str = Field(
        "benchmarks.csv",
        description=(
            "The benchmark rows: at the output root (the run), in a combo directory "
            "(that combination, uploaded with its baseline), and committed per configuration"
        ),
    )
    tests_benchmarks: str = Field(
        "tests-benchmarks.csv",
        description=(
            "The committed benchmark rows of an application's own test runs, one "
            "file per application beside its configurations "
            "(<config dir>/<application>/tests-benchmarks.csv)"
        ),
    )
    job_ledger: str = Field(
        "jobs.yaml",
        description=(
            "The job ledger at an output root (slurm runtime): every submitted "
            "driver job, and when a session evaluated them"
        ),
    )
    test_ledger: str = Field(
        "tests.yaml",
        description=(
            "The test ledger in a test run's directory "
            "(runs/<graph run id>/tests/…/<test run id>/): the run of an "
            "application's own tests — its graph run, its Slurm job when there "
            "is one, its provenance, and, once evaluated, the verdict and the counts"
        ),
    )
    test_run_benchmark: str = Field(
        "benchmark.csv",
        description=(
            "A test run's own benchmark row, in its directory beside the ledger "
            "(the tests root's benchmarks.csv keeps every run's)"
        ),
    )
    tests_dirname: str = Field(
        "tests",
        description=(
            "One directory per application's own tests: under the run root "
            "([<toolchain>/]tests/<application>/, the tests root: the benchmark "
            "history) and under a graph run (runs/<id>/tests/…/<test run id>/: "
            "each test run's files)"
        ),
    )
    tests_stem: str = Field(
        "tests",
        description=(
            "Stem of a test run's output and junit report in its directory: "
            "tests.out / tests.xml in place, tests-<job id>.out / .xml for a Slurm job"
        ),
    )
    upload_record: str = Field(
        "upload.yaml",
        description="Written into an output root by upload-output: when and by whom the copy was taken",
    )
    effective_config: str = Field(
        "run-config.yaml",
        description="The effective run config `run` writes beside the rendered stage scripts",
    )
    root_record: str = Field(
        "root.yaml",
        description=(
            "Written once at <root_dir>/root.yaml by the first `run` (or "
            "`transfer`) on a root: the root's id (a ULID), platform, path and "
            "creation time; the output store keeps it under roots/<root id>/"
        ),
    )
    task_graph: str = Field(
        "graph.json",
        description=(
            "Written at <root_dir>/graph.json by `run`: the persisted DAG task "
            "graph and node outcomes of the current run, copied into the run's "
            "own directory on every write"
        ),
    )
    runs_dirname: str = Field(
        "runs",
        description=(
            "The directory under <root_dir> holding one directory per graph "
            "run, named by its ULID: everything the run produces as evidence"
        ),
    )
    sessions_dirname: str = Field(
        "sessions",
        description=(
            "Under a graph run's directory, the output roots of the driver "
            "sessions it started; in the output store, the zips of sessions "
            "pytest ran directly"
        ),
    )
    logs_dirname: str = Field(
        "logs",
        description="A graph run's stage logs and transcript, under its run directory",
    )
    scripts_dirname: str = Field(
        "scripts",
        description="A graph run's rendered stage scripts and effective config, under its run directory",
    )
    run_transcript: str = Field(
        "assay-run.log",
        description="The `run` transcript, one per graph run, in the run's logs directory",
    )

    # ── transfers ────────────────────────────────────────────────────────
    staging_dirname: str = Field(
        ".staging",
        description=(
            "Where inputs, baselines, and downloaded outputs land before the final "
            "rename into place — under the destination, so the move stays on one filesystem"
        ),
    )
    digest_chunk: int = Field(
        1024 * 1024,
        gt=0,
        description="Read size for SHA-256 digests of inputs and baselines",
    )

    # ── clock ────────────────────────────────────────────────────────────
    clock_format: str = Field(
        "%Y-%m-%dT%H:%M:%SZ",
        description=(
            "strftime format of the `tic:`/`toc:` lines the launch writes around the "
            "driver (ISO-8601 UTC to the second) and benchmarks parses back"
        ),
    )

    def env_var(self, name: str) -> str:
        """The environment variable of harness setting `name` (any case)."""
        return f"{self.env_prefix}{name.upper()}"


CONVENTIONS = Conventions()
