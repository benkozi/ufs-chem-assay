"""--dry-run: the full session minus driver execution, exercised through a
real pytest subprocess against the integration suite — no docker, no mocking.
Session artifacts (run.yaml, combos.csv, every generated config) and the
all-skipped test-report.csv must exist; nothing the driver would produce may.
Runs from a neutral cwd so the repo-root .env cannot influence the session.
"""

import os
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

import pandas as pd
import pytest
import yaml

from benchmarks import BENCHMARK_CONVENTIONS
from cli.graph import read_graph
from cli.main import main
from cli.sessions import current_layout
from tests.ufs_chem_assay.run_configs import TEMPLATES_DIR

_RUNNER_ROOT = Path(__file__).resolve().parents[3]  # <repo root>/


def test_dry_run_generates_everything_but_never_executes(tmp_path: Path) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CECE_", "ASSAY_"))}
    env["CECE_ROOT_DIR"] = str(tmp_path)
    env["ASSAY_PLATFORM"] = "local"  # the child cannot inherit the hostname patch
    # A configured root must be a git checkout (the SHA is fatal otherwise).
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=t@t",
            "-c",
            "user.name=t",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "fabricated",
        ],
        cwd=tmp_path,
        check=True,
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            str(_RUNNER_ROOT / "src" / "tests" / "test_driver_combos.py"),
            "--application=cece",
            "--dry-run",
            "--combo-output-root=combo_runs",
            "-q",
            "-p",
            "no:cacheprovider",
        ],
        check=False,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    root = tmp_path / "combo_runs"
    assert (root / "run.yaml").is_file()
    manifest = yaml.safe_load((root / "run.yaml").read_text())
    assert len(manifest["application_commit"]) == 40  # the fabricated checkout's HEAD
    assert manifest["application"] == "cece"
    assert manifest["suites"][0]["application"] == "cece"
    # The harness records itself: the installed version and this checkout's
    # HEAD (suffixed -dirty while the tree is being edited).
    assert manifest["harness_version"] == version("ufs-chem-assay")
    head = subprocess.run(
        ["git", "-C", str(_RUNNER_ROOT), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert manifest["harness_commit"] in (head, f"{head}-dirty")
    assert manifest["launch"] is None  # docker: no job geometry
    assert manifest["graph_run_id"] is None  # run directly: no graph run
    # The suite's declared inputs as found: absent in this fabricated checkout.
    assert manifest["inputs"] == [
        {
            "suite": "simple-maccity",
            "url": "s3://geos-chem/HEMCO/MACCITY/v2014-07/MACCity_4x5.nc",
            "path": str(tmp_path / "data" / "MACCity_4x5.nc"),
            "sha256": "ef70975af53499ab45f620a778043ff6fd29ec4e7e2777f3fd1f2db59a12aab9",
            "bytes": None,
        }
    ]

    combos = pd.read_csv(root / "combos.csv")
    assert list(combos.columns)[:4] == ["run_id", "combo_id", "application", "suite"]
    assert set(combos["application"]) == {"cece"}
    combo_ids = set(combos["combo_id"])
    assert len(combo_ids) == 2  # simple-maccity: mapalgo x 2
    # Effective-parameter table: every sweepable dimension of every combo
    # (co: 3 fields + MACCITY: 3 fields), swept flagged, suite stamped.
    assert len(combos) == 6 * 2
    assert set(combos["suite"]) == {"simple-maccity"}
    swept = combos[combos["swept"]]
    assert set(zip(swept["target"], swept["field"], strict=False)) == {
        ("MACCITY", "mapalgo")
    }
    for combo_id in combo_ids:
        assert len(combo_id) == 26  # runtime ULID directory names
        assert (root / combo_id / f"{combo_id}.yaml").is_file()

    # The driver never ran: no captured output, no NetCDF, anywhere; the
    # per-run benchmarks file exists and says so (header only).
    assert not list(root.rglob("*.out"))
    assert not list(root.rglob("*.nc"))
    benchmarks = (root / "benchmarks.csv").read_text().splitlines()
    assert benchmarks == [",".join(BENCHMARK_CONVENTIONS.benchmark_columns)]
    assert not list(root.glob("*/benchmarks.csv"))

    report = pd.read_csv(root / "test-report.csv")
    assert list(report.columns) == [
        "pytest_name",
        "application",
        "suite",
        "combo_id",
        "combo",
        "result",
    ]
    assert set(report["application"]) == {"cece"}
    assert set(report["result"]) == {"skipped"}
    assert set(report["combo_id"]) == combo_ids
    # Seven combo-parameterized tests per combination (execution, file count,
    # filenames, dimensions, species attributes for co, baseline comparison,
    # stats).
    assert len(report) == 7 * 2


def test_run_yaml_records_the_application_commit_sha(tmp_path: Path) -> None:
    # A git-checkout application root stamps its HEAD SHA into run.yaml.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CECE_", "ASSAY_"))}
    env["CECE_ROOT_DIR"] = str(tmp_path)
    env["ASSAY_PLATFORM"] = "local"
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=t@t",
            "-c",
            "user.name=t",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "initial",
        ],
        cwd=tmp_path,
        check=True,
    )
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            str(_RUNNER_ROOT / "src" / "tests" / "test_driver_combos.py"),
            "--application=cece",
            "--dry-run",
            "--combo-output-root=combo_runs",
            "-q",
            "-p",
            "no:cacheprovider",
        ],
        check=False,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    manifest = yaml.safe_load((tmp_path / "combo_runs" / "run.yaml").read_text())
    assert manifest["application_commit"] == head


def test_slurm_dry_run_writes_a_job_script_per_combo(tmp_path: Path) -> None:
    """Under the slurm runtime every combo's job script is a recorded
    artifact beside its yaml, even when nothing is submitted."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CECE_", "ASSAY_"))}
    env["CECE_ROOT_DIR"] = str(tmp_path)
    env["ASSAY_PLATFORM"] = "ursa"
    env["ASSAY_RUNTIME"] = "slurm"
    env["ASSAY_SBATCH_ARGS"] = "-A epic -q debug"
    env["ASSAY_SRUN_ARGS"] = "--ntasks=1 --cpu-bind=cores"
    env["ASSAY_JOB_ENV"] = "OMP_NUM_THREADS=1"
    env["CECE_MODULEFILE"] = "cece_ursa.intelllvm"
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=t@t",
            "-c",
            "user.name=t",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "x",
        ],
        cwd=tmp_path,
        check=True,
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            str(_RUNNER_ROOT / "src" / "tests" / "test_driver_combos.py"),
            "--application=cece",
            "--dry-run",
            "--combo-output-root=combo_runs",
            "-q",
            "-p",
            "no:cacheprovider",
        ],
        check=False,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    root = tmp_path / "combo_runs"
    combo_dirs = [p for p in root.iterdir() if p.is_dir()]
    assert len(combo_dirs) == 2
    for combo_dir in combo_dirs:
        script = combo_dir / f"{combo_dir.name}.sbatch"
        assert script.is_file()
        text = script.read_text()
        assert f"#SBATCH --output={combo_dir}/{combo_dir.name}.out" in text
        assert "#SBATCH -A epic" in text
        assert "module load cece_ursa.intelllvm" in text
        assert (
            "srun --ntasks=1 --cpu-bind=cores ./build/cece_standalone_driver "
            f"{combo_dir}/{combo_dir.name}.yaml"
        ) in text.splitlines()
    manifest = yaml.safe_load((root / "run.yaml").read_text())
    assert manifest["runtime"] == "slurm"
    assert manifest["modulefile"] == "cece_ursa.intelllvm"
    # The launch geometry is part of the record (and of a baseline's manifest).
    assert manifest["launch"] == {
        "sbatch_args": "-A epic -q debug",
        "srun_args": "--ntasks=1 --cpu-bind=cores",
        "job_env": {"OMP_NUM_THREADS": "1"},
    }
    assert not list(root.rglob("*.out"))  # nothing submitted


def test_slurm_dry_run_without_a_checkout_writes_no_job_scripts(tmp_path: Path) -> None:
    """The checkout-less dry run (no CECE_ROOT_DIR) is supported under every
    runtime: with nothing to --chdir into there is no job to describe, so
    slurm records no .sbatch and behaves like docker/native. (Third Ursa
    run: this errored at setup in generated_combos.)"""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CECE_", "ASSAY_"))}
    env["ASSAY_PLATFORM"] = "ursa"
    env["ASSAY_RUNTIME"] = "slurm"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            str(_RUNNER_ROOT / "src" / "tests" / "test_driver_combos.py"),
            "--application=cece",
            "--dry-run",
            "-q",
            "-p",
            "no:cacheprovider",
            "--basetemp",
            str(tmp_path / "bt"),
        ],
        check=False,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "14 skipped" in result.stdout
    assert not list((tmp_path / "bt").rglob("*.sbatch"))
    manifest = yaml.safe_load(next((tmp_path / "bt").rglob("run.yaml")).read_text())
    assert manifest["runtime"] == "slurm"
    assert manifest["application_commit"] is None
    assert manifest["launch"]["srun_args"] == "--ntasks=1"  # the setting's default


@pytest.mark.parametrize("how", ["flag", "env"])
def test_application_switch_selects_the_cece_default_suite(
    tmp_path: Path, how: str
) -> None:
    """--application=cece (or ASSAY_APPLICATION) runs the adapter's default
    suite when no --suite-config is given, and the run records it."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CECE_", "ASSAY_"))}
    env["ASSAY_PLATFORM"] = "local"
    args = [
        "--dry-run",
        "-q",
        "-p",
        "no:cacheprovider",
        "--basetemp",
        str(tmp_path / "bt"),
    ]
    if how == "flag":
        args.append("--application=cece")
    else:
        env["ASSAY_APPLICATION"] = "cece"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            str(_RUNNER_ROOT / "src" / "tests" / "test_driver_combos.py"),
            *args,
        ],
        check=False,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "14 skipped" in result.stdout  # simple-maccity, the default
    manifest = yaml.safe_load(next((tmp_path / "bt").rglob("run.yaml")).read_text())
    assert manifest["application"] == "cece"


def test_unknown_application_is_a_usage_error(tmp_path: Path) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CECE_", "ASSAY_"))}
    env["ASSAY_PLATFORM"] = "local"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            str(_RUNNER_ROOT / "src" / "tests" / "test_driver_combos.py"),
            "--dry-run",
            "--application=geoschem",
            "-q",
            "-p",
            "no:cacheprovider",
        ],
        check=False,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 4, result.stdout + result.stderr  # USAGE_ERROR
    assert "unknown application 'geoschem'" in result.stderr
    assert (
        "['catchem', 'cece', 'kokkos-smoke', 'monetio', 'ufs-chem-coupling-protos', "
        "'ufs-weather-model', 'wm-tree']" in result.stderr
    )


def test_run_yaml_records_a_present_inputs_size(tmp_path: Path) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CECE_", "ASSAY_"))}
    env["CECE_ROOT_DIR"] = str(tmp_path)
    env["ASSAY_PLATFORM"] = "local"
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=t@t",
            "-c",
            "user.name=t",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "x",
        ],
        cwd=tmp_path,
        check=True,
    )
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "MACCity_4x5.nc").write_bytes(b"12345")  # size, not content
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            str(_RUNNER_ROOT / "src" / "tests" / "test_driver_combos.py"),
            "--application=cece",
            "--dry-run",
            "--combo-output-root=combo_runs",
            "-q",
            "-p",
            "no:cacheprovider",
        ],
        check=False,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    manifest = yaml.safe_load((tmp_path / "combo_runs" / "run.yaml").read_text())
    assert manifest["inputs"][0]["bytes"] == 5


def _fabricated_checkout(tmp_path: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CECE_", "ASSAY_"))}
    env["CECE_ROOT_DIR"] = str(tmp_path)
    env["ASSAY_PLATFORM"] = "local"
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=t@t",
            "-c",
            "user.name=t",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "x",
        ],
        cwd=tmp_path,
        check=True,
    )
    return env


def _pytest(
    tmp_path: Path, env: dict[str, str], *args: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            str(_RUNNER_ROOT / "src" / "tests" / "test_driver_combos.py"),
            "--application=cece",
            "--dry-run",
            "--combo-output-root=combo_runs",
            "-q",
            "-p",
            "no:cacheprovider",
            *args,
        ],
        check=False,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )


def test_dry_run_with_publish_baselines_publishes_nothing(tmp_path: Path) -> None:
    """Every driver test skipped -> the gate holds every combination back;
    no aws call, no suite edit, exit 0."""
    env = _fabricated_checkout(tmp_path)
    env["ASSAY_LOG_LEVEL"] = "DEBUG"
    suite = _RUNNER_ROOT / "src/tests/config/cece/maccity/simple-maccity-suite.yaml"
    before = suite.read_text()
    result = _pytest(tmp_path, env, "--publish-baselines")
    assert result.returncode == 0, result.stdout + result.stderr
    output = result.stdout + result.stderr
    assert "publish summary: 2 skipped" in output
    assert "aws s3 sync" not in output
    assert suite.read_text() == before
    assert not list((tmp_path / "combo_runs").rglob("baseline.yaml"))


def test_no_suite_update_requires_publish_baselines(tmp_path: Path) -> None:
    env = _fabricated_checkout(tmp_path)
    result = _pytest(tmp_path, env, "--no-suite-update")
    assert result.returncode != 0
    assert "--no-suite-update has no effect without --publish-baselines" in (
        result.stdout + result.stderr
    )


def test_publish_baselines_fails_fast_at_session_start_without_network(
    tmp_path: Path,
) -> None:
    """A node without network must not run the whole suite and fail at the
    end: the store is probed at session start. A closed local port stands
    in for no network (the probe honours AWS_ENDPOINT_URL)."""
    env = _fabricated_checkout(tmp_path)
    env["AWS_ENDPOINT_URL"] = "http://127.0.0.1:9"  # discard port: refused at once
    result = _pytest(tmp_path, env, "--publish-baselines")
    assert result.returncode != 0
    output = result.stdout + result.stderr
    assert "no network" in output
    assert "publish-baselines --output-root" in output
    assert not (tmp_path / "combo_runs" / "run.yaml").exists()  # nothing ran


def test_tolerance_overrides_are_read_at_session_start(tmp_path: Path) -> None:
    """--baseline-rtol / --baseline-atol beat the settings and the suite's
    entries; the override is logged once; a negative one is a usage error."""
    env = _fabricated_checkout(tmp_path)
    env["ASSAY_BASELINE_RTOL"] = "1e-12"  # the option wins over the setting
    result = _pytest(tmp_path, env, "--baseline-rtol=1e-15", "--baseline-atol=0")
    assert result.returncode == 0, result.stdout + result.stderr
    output = result.stdout + result.stderr
    assert output.count("tolerance override") == 1
    assert "atol=0.0" in output
    assert "rtol=1e-15" in output
    result = _pytest(tmp_path, env, "--baseline-rtol=-1")
    assert result.returncode != 0
    assert "baseline_rtol" in result.stdout + result.stderr


def test_directory_store_needs_no_network_at_session_start(tmp_path: Path) -> None:
    env = _fabricated_checkout(tmp_path)
    env["AWS_ENDPOINT_URL"] = "http://127.0.0.1:9"
    store = tmp_path / "store"
    store.mkdir()
    env["ASSAY_BASELINE_STORE"] = str(store)
    result = _pytest(tmp_path, env, "--publish-baselines")
    assert result.returncode == 0, result.stdout + result.stderr


def _pinned_ulids() -> list[str]:
    suite = _RUNNER_ROOT / "src/tests/config/cece/maccity/simple-maccity-suite.yaml"
    return [
        line.split("ulid:")[1].strip()
        for line in suite.read_text().splitlines()
        if line.strip().startswith("ulid:")
    ]


def test_session_start_syncs_missing_baselines_from_the_store(tmp_path: Path) -> None:
    """A real session (no --dry-run): at session start the pinned ULIDs
    absent from the baseline root are synced from the store — here a
    directory store, so no network — before anything else. Collection
    then fails on the fabricated checkout's missing inputs, which is fine:
    the sync happened, and run.yaml is not the thing under test."""
    env = _fabricated_checkout(tmp_path)
    store = tmp_path / "store"
    for ulid in _pinned_ulids():
        (store / ulid).mkdir(parents=True)
        (store / ulid / "cece_20100101_010000.nc").write_bytes(b"nc")
        (store / ulid / "baseline.yaml").write_text(f"ulid: {ulid}\n")
    root = tmp_path / "baseline-root"
    env["ASSAY_BASELINE_STORE"] = str(store)
    env["ASSAY_BASELINE_ROOT_DIR"] = str(root)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            str(_RUNNER_ROOT / "src" / "tests" / "test_driver_combos.py"),
            "--application=cece",
            "--combo-output-root=combo_runs",
            "-q",
            "-p",
            "no:cacheprovider",
        ],
        check=False,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode != 0  # the missing inputs, at collection
    assert "declared inputs are missing" in result.stdout + result.stderr
    assert sorted(p.name for p in root.iterdir()) == sorted(_pinned_ulids())
    assert all((root / u / "baseline.yaml").is_file() for u in _pinned_ulids())


def test_dry_run_records_baseline_states_without_syncing(tmp_path: Path) -> None:
    env = _fabricated_checkout(tmp_path)
    env["ASSAY_BASELINE_ROOT_DIR"] = str(tmp_path / "baseline-root")
    result = _pytest(tmp_path, env)
    assert result.returncode == 0, result.stdout + result.stderr
    manifest = yaml.safe_load((tmp_path / "combo_runs" / "run.yaml").read_text())
    assert [b["state"] for b in manifest["baselines"]] == ["would-sync"] * 2
    assert sorted(b["ulid"] for b in manifest["baselines"]) == sorted(_pinned_ulids())
    assert not (tmp_path / "baseline-root").exists()


@pytest.mark.parametrize(
    ("template", "extra_args"),
    [
        ("local.yaml", []),
        ("ursa.yaml", []),
        (
            "ursa-kokkos.yaml",
            ["--toolchain=all", "--stage=source", "--stage=build", "--stage=test"],
        ),
        (
            "ursa-wm.yaml",
            ["--toolchain=all", "--stage=source", "--stage=build", "--stage=test"],
        ),
        (
            "gaea-c7.yaml",
            ["--toolchain=all", "--stage=source", "--stage=build", "--stage=test"],
        ),
    ],
)
def test_shipped_templates_dry_run_graph_matches_rendered_scripts(
    tmp_path: Path, template: str, extra_args: list[str]
) -> None:
    root = tmp_path / "root"
    rc = main(
        [
            "run",
            f"--config-file={TEMPLATES_DIR / template}",
            f"--root-dir={root}",
            "--application=all",
            *extra_args,
            "--dry-run",
        ]
    )
    assert rc == 0
    graph = read_graph(root)
    assert graph is not None
    assert graph.dry_run is True
    assert {p.stem for p in current_layout(root).scripts_dir.glob("*.sh")} == set(
        graph.nodes
    )


def test_a_docker_output_root_outside_the_checkout_is_seen_at_combo_runs(
    tmp_path: Path,
) -> None:
    # An absolute host root outside the CECE checkout: a docker session takes
    # it (no refusal), writes there, and the driver YAMLs name the container
    # path it is mounted at.
    checkout = tmp_path / "CECE"
    checkout.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CECE_", "ASSAY_"))}
    env["CECE_ROOT_DIR"] = str(checkout)
    env["ASSAY_PLATFORM"] = "local"
    env["ASSAY_GRAPH_RUN_ID"] = "01JRUN"  # as `run`'s scheduler exports it
    subprocess.run(["git", "init", "-q"], cwd=checkout, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=t@t",
            "-c",
            "user.name=t",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "fabricated",
        ],
        cwd=checkout,
        check=True,
    )
    root = tmp_path / "elsewhere" / "runs" / "01JRUN" / "sessions" / "simple-maccity"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            str(_RUNNER_ROOT / "src" / "tests" / "test_driver_combos.py"),
            "--application=cece",
            "--dry-run",
            f"--combo-output-root={root}",
            "-q",
            "-p",
            "no:cacheprovider",
        ],
        check=False,
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert yaml.safe_load((root / "run.yaml").read_text())["graph_run_id"] == "01JRUN"
    yamls = [p for p in root.glob("*/*.yaml") if p.stem == p.parent.name]
    assert len(yamls) == 2
    for path in yamls:
        text = path.read_text()
        assert f"/combo_runs/{path.parent.name}/" in text
        assert str(tmp_path) not in text
        assert "/work/" not in text
