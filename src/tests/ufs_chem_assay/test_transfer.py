"""`ufs-chem-assay transfer --config-file FILE`: one graph run's evidence —
its run directory, the tests roots' histories, CMake caches, and the report
— zipped into one payload, <name>.zip (unzipping it gives <name>/), and
delivered to each configured destination. The git destination
(`transfer.git.dir`) pulls, adds, commits and pushes the transfer
repository. The root and the destinations come from the run config; an
existing name is refused."""

import logging
import os
import re
import subprocess
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml
from pytest_mock import MockerFixture

from cli.main import main
from cli.sessions import current_layout
from logs import LOG_CONVENTIONS
from s3_sync import S3ListConfig, S3Object, S3SyncConfig, S3SyncResult
from tests.ufs_chem_assay.run_configs import TEMPLATES_DIR, run_config_file
from tests.ufs_chem_assay.test_tests_watch import _TESTS_ENABLED
from transfer.manifest import RunManifest

_CLI_LOGGER = f"{LOG_CONVENTIONS.logger_name}.cli"


_URI = "s3://ufs-chem/assay-output"


def _config(
    tmp_path: Path,
    transfer: bool = True,
    s3: dict[str, object] | None = None,
    git_max_mb: float | None = 25.0,
    store: str = _URI,
) -> Path:
    data: dict[str, object] = {
        "extends": str(TEMPLATES_DIR / "gaea-c7.yaml"),
        "root_dir": str(tmp_path / "root"),
        "selected_applications": ["catchem"],
        "selected_stages": ["source", "build", "test"],
    }
    destinations: dict[str, object] = {}
    if transfer:
        destinations["git"] = {"dir": str(tmp_path / "transfer"), "max_mb": git_max_mb}
    if s3 is not None:
        destinations["s3"] = {"enabled": True, **s3}
    if destinations:
        data["transfer"] = destinations
    data["outputs"] = {"store": store}
    path = tmp_path / "c7.local.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    return path


@pytest.fixture
def root(tmp_path: Path, mocker: MockerFixture) -> Path:
    """A root a run rendered (its scripts, records and transcript), with a
    tests root's history and a stray file beside it, a CMake cache, and a
    source file that is not evidence."""
    mocker.patch("cli.commands.run.tick_graph")
    assert main(["run", f"--config-file={_config(tmp_path)}", "--dry-run"]) == 0
    root = tmp_path / "root"
    tests = root / "oneapi" / "tests" / "catchem" / "compute"
    tests.mkdir(parents=True)
    (tests / "benchmarks.csv").write_text("history\n")
    (tests / "stray.out").write_text("not a run's\n")
    build = root / "oneapi" / "CATChem" / "build-compute"
    build.mkdir(parents=True)
    (build / "CMakeCache.txt").write_text("KOKKOS:BOOL=ON\n")
    (root / "oneapi" / "CATChem" / "src.F90").write_text("! not evidence\n")
    (tmp_path / "transfer").mkdir()
    return root


def _git(mocker: MockerFixture, failing: str | None = None) -> MagicMock:
    def run(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[bytes]:
        code = 1 if failing is not None and argv[1] == failing else 0
        return subprocess.CompletedProcess(argv, code)

    return mocker.patch("transfer.git.subprocess.run", side_effect=run)


def _transfer(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    *args: str,
    config: Path | None = None,
) -> tuple[int, list[str]]:
    caplog.clear()
    config = config or _config(tmp_path)
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        code = main(["transfer", f"--config-file={config}", *args])
    return code, [r.getMessage() for r in caplog.records if r.name == _CLI_LOGGER]


def _members(archive: Path) -> list[str]:
    """The archive's files, under its one top directory, which is checked."""
    with zipfile.ZipFile(archive) as zf:
        names = [n for n in zf.namelist() if not n.endswith("/")]
    tops = {name.split("/", 1)[0] for name in names}
    assert tops == {archive.stem}
    return sorted(name.split("/", 1)[1] for name in names)


@pytest.mark.usefixtures("root")
def test_the_evidence_is_copied_with_the_report(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    _git(mocker)
    code, messages = _transfer(tmp_path, caplog, "--name=assay-x")
    assert code == 0
    archive = tmp_path / "transfer" / "assay-x.zip"
    # One payload, and nothing else in the transfer directory.
    assert sorted(p.name for p in (tmp_path / "transfer").iterdir()) == ["assay-x.zip"]
    files = _members(archive)
    # The pointer is not evidence: the run's own copy of its graph is.
    assert "graph.json" not in files
    # The run's own directory: its effective config, scripts, transcript and
    # its copy of the graph.
    run = r"runs/[0-9A-Z]{26}"
    assert any(re.fullmatch(rf"{run}/scripts/run-config\.yaml", f) for f in files)
    assert any(re.fullmatch(rf"{run}/graph\.json", f) for f in files)
    assert any(
        re.fullmatch(rf"{run}/scripts/\d\d-build-catchem-oneapi-compute\.sh", f)
        for f in files
    )
    assert any(re.fullmatch(rf"{run}/logs/assay-run\.log", f) for f in files)
    assert "oneapi/tests/catchem/compute/benchmarks.csv" in files
    assert "oneapi/tests/catchem/compute/stray.out" not in files
    assert "cmake/oneapi/CATChem/build-compute/CMakeCache.txt" in files
    assert not any(f.endswith("src.F90") for f in files)
    with zipfile.ZipFile(archive) as zf:
        assert zf.getinfo("assay-x/report.txt").compress_type == zipfile.ZIP_DEFLATED
        assert "[report]" in zf.read("assay-x/report.txt").decode()
        history = zf.read("assay-x/oneapi/tests/catchem/compute/benchmarks.csv")
    assert history == b"history\n"
    assert re.fullmatch(
        rf"transfer: git: delivered {archive} \(\d+\.\d [KMG]?B, \d+\.\d [KMG]?B unzipped\)",
        messages[-1],
    )


@pytest.mark.usefixtures("root")
def test_the_transfer_repository_is_pulled_added_committed_and_pushed(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    git = _git(mocker)
    assert _transfer(tmp_path, caplog, "--name=assay-x")[0] == 0
    calls = [(c.args[0], c.kwargs["cwd"]) for c in git.call_args_list]
    transfer = tmp_path / "transfer"
    assert calls == [
        (["git", "pull", "--ff-only"], transfer),
        (["git", "add", "-f", "--", "assay-x.zip"], transfer),
        (["git", "commit", "-m", "assay-x", "--only", "--", "assay-x.zip"], transfer),
        (["git", "push"], transfer),
    ]


@pytest.mark.usefixtures("root")
def test_a_failing_git_command_stops_the_transfer_and_keeps_the_archive(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    git = _git(mocker, failing="commit")
    code, messages = _transfer(tmp_path, caplog, "--name=assay-x")
    assert code == 1
    assert [c.args[0][1] for c in git.call_args_list] == ["pull", "add", "commit"]
    archive = tmp_path / "transfer" / "assay-x.zip"
    assert archive.is_file()
    assert (
        "transfer: git: `git commit -m assay-x --only -- assay-x.zip` failed (exit 1) "
        f"in {tmp_path / 'transfer'}; "
        f"the payload stays in {archive}"
    ) in messages
    assert messages[-1] == "transfer: not delivered to: git"


@pytest.mark.usefixtures("root")
@pytest.mark.parametrize("taken", ["assay-x.zip", "assay-x"])
def test_an_existing_name_is_refused(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture, taken: str
) -> None:
    # The archive, or a directory of that name (one unzipped, or a transfer
    # from before the payload was zipped): unzipping would collide.
    git = _git(mocker)
    existing = tmp_path / "transfer" / taken
    if taken.endswith(".zip"):
        existing.write_bytes(b"earlier")
    else:
        existing.mkdir()
    code, messages = _transfer(tmp_path, caplog, "--name=assay-x")
    assert code == 1
    # Checked after the pull, which may be what brought the name in.
    assert [c.args[0][1] for c in git.call_args_list] == ["pull"]
    assert messages[-1] == (
        f"transfer: git: {existing} already exists: pass another --name"
    )
    assert sorted(p.name for p in (tmp_path / "transfer").iterdir()) == [taken]


@pytest.mark.usefixtures("root")
def test_a_failing_pull_leaves_no_archive(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    # The pull comes first: a transfer repository that cannot be brought up
    # to date gets no untracked payload left in it.
    git = _git(mocker, failing="pull")
    code, messages = _transfer(tmp_path, caplog, "--name=assay-x")
    assert code == 1
    assert [c.args[0][1] for c in git.call_args_list] == ["pull"]
    assert not any((tmp_path / "transfer").iterdir())
    assert messages[-2:] == [
        f"transfer: git: `git pull --ff-only` failed (exit 1) in {tmp_path / 'transfer'}",
        "transfer: nothing archived: no destination is ready",
    ]


@pytest.mark.usefixtures("root")
@pytest.mark.parametrize("name", ["../escape", "a/b", "-flag", ".hidden", "a b", ""])
def test_a_name_that_is_not_a_plain_file_name_is_refused(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    # The name becomes a path in the transfer repository, a member prefix in
    # the zip and an argument to git.
    git = _git(mocker)
    for dry_run in ((), ("--dry-run",)):
        code, messages = _transfer(tmp_path, caplog, f"--name={name}", *dry_run)
        assert code == 1
        assert "--name" in messages[-1]
        assert repr(name) in messages[-1]
    git.assert_not_called()
    assert not any((tmp_path / "transfer").iterdir())
    assert not (tmp_path / "escape.zip").exists()


def test_a_root_without_toolchains_is_archived_from_its_own_layout(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    # Without toolchains: the tests roots and checkouts sit directly under
    # the root. An application's own source tests/ directory is not evidence.
    root = tmp_path / "root"
    config = run_config_file(tmp_path, root_dir=root, overrides=_TESTS_ENABLED)
    data = yaml.safe_load(config.read_text())
    data["transfer"] = {"git": {"dir": str(tmp_path / "transfer")}}
    config.write_text(yaml.safe_dump(data, sort_keys=False))
    mocker.patch("cli.commands.run.tick_graph")
    assert main(["run", f"--config-file={config}", "--dry-run"]) == 0
    (root / "tests" / "cece").mkdir(parents=True)
    (root / "tests" / "cece" / "benchmarks.csv").write_text("history\n")
    (root / "CECE" / "build").mkdir(parents=True)
    (root / "CECE" / "build" / "CMakeCache.txt").write_text("ESMF:BOOL=ON\n")
    (root / "CECE" / "tests").mkdir()
    (root / "CECE" / "tests" / "unit.cpp").write_text("// source, not evidence\n")
    (tmp_path / "transfer").mkdir()
    _git(mocker)
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert main(["transfer", f"--config-file={config}", "--name=assay-x"]) == 0
    files = _members(tmp_path / "transfer" / "assay-x.zip")
    assert "tests/cece/benchmarks.csv" in files
    assert "cmake/CECE/build/CMakeCache.txt" in files
    assert not any(f.endswith("unit.cpp") for f in files)


@pytest.mark.usefixtures("root")
def test_the_default_name_is_the_platform_and_the_graph_run(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture, root: Path
) -> None:
    _git(mocker)
    assert _transfer(tmp_path, caplog)[0] == 0
    (archive,) = (tmp_path / "transfer").iterdir()
    # The machine in the name, and the run, named as everywhere else.
    assert archive.name == f"assay-gaea-c7-{current_layout(root).run_id}.zip"
    assert _members(archive)  # its top directory is the name, as checked there


@pytest.mark.usefixtures("root")
def test_a_dry_run_archives_and_pushes_nothing(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    git = _git(mocker)
    code, messages = _transfer(tmp_path, caplog, "--name=assay-x", "--dry-run")
    assert code == 0
    git.assert_not_called()
    assert not any((tmp_path / "transfer").iterdir())
    assert any(
        "would archive" in m
        and m.endswith("as assay-x/cmake/oneapi/CATChem/build-compute/CMakeCache.txt")
        for m in messages
    )
    assert (
        f"dry run: git: would write {tmp_path / 'transfer' / 'assay-x.zip'}" in messages
    )
    assert "dry run: git: would run `git pull --ff-only`" in messages
    assert "dry run: git: would run `git add -f -- assay-x.zip`" in messages
    assert messages[-1] == "transfer: dry run; nothing delivered"


@pytest.mark.usefixtures("root")
def test_the_reports_issues_do_not_fail_the_transfer(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    _git(mocker)

    def report_to(_root: Path, path: Path, _run_id: str) -> tuple[int, None]:
        path.write_text("report: 1 issue; exit 1\n")  # as report_to writes it
        return 1, None

    mocker.patch("cli.commands.transfer.report_to", side_effect=report_to)
    assert _transfer(tmp_path, caplog, "--name=assay-x")[0] == 0
    with zipfile.ZipFile(tmp_path / "transfer" / "assay-x.zip") as zf:
        assert zf.read("assay-x/report.txt") == b"report: 1 issue; exit 1\n"


def test_without_a_destination_nothing_happens(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    git = _git(mocker)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        code = main(["transfer", f"--config-file={_config(tmp_path, transfer=False)}"])
    assert code == 1
    git.assert_not_called()
    assert any(
        r.getMessage()
        == "transfer: no destination configured: set transfer.git.dir or transfer.s3.enabled"
        for r in caplog.records
    )


def test_a_root_without_a_run_is_refused(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    git = _git(mocker)
    (tmp_path / "transfer").mkdir()
    code, messages = _transfer(tmp_path, caplog)
    assert code == 1
    git.assert_not_called()
    assert "run-config.yaml" in messages[-1]


def test_a_config_that_does_not_load_is_an_error(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text(yaml.safe_dump({"extends": "config/no-such.yaml"}))
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert main(["transfer", f"--config-file={bad}"]) == 1
    assert any("no-such.yaml" in r.getMessage() for r in caplog.records)


@pytest.mark.usefixtures("root")
def test_a_failed_archive_leaves_no_payload(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    # Written beside its name and renamed when complete: a write that fails
    # midway never looks like a finished payload, and nothing is pushed.
    git = _git(mocker)
    mocker.patch(
        "transfer.payload.zipfile.ZipFile.write",
        side_effect=OSError(28, "No space left"),
    )
    code, messages = _transfer(tmp_path, caplog, "--name=assay-x")
    assert code == 1
    assert [c.args[0][1] for c in git.call_args_list] == ["pull"]
    assert not any((tmp_path / "transfer").iterdir())
    assert messages[-1] == "transfer: cannot write the payload: No space left"


@pytest.mark.usefixtures("root")
def test_a_payload_over_the_git_limit_is_not_delivered(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    git = _git(mocker)
    big_log = current_layout(tmp_path / "root").logs_dir / "runaway-pet.log"
    big_log.write_bytes(os.urandom(30_000))

    cfg_path = _config(tmp_path)
    raw = yaml.safe_load(cfg_path.read_text())
    raw["transfer"]["git"]["max_mb"] = 0.01  # ~10 KiB
    cfg_path.write_text(yaml.safe_dump(raw, sort_keys=False))

    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        code = main(["transfer", f"--config-file={cfg_path}", "--name=assay-big"])
    messages = [r.getMessage() for r in caplog.records if r.name == _CLI_LOGGER]

    assert code == 1
    assert [c.args[0][1] for c in git.call_args_list] == ["pull"]
    assert not any((tmp_path / "transfer").iterdir())
    combined = "\n".join(messages)
    assert "transfer.git.max_mb" in combined
    assert "runaway-pet.log" in combined
    assert messages[-1] == "transfer: not delivered to: git"


@pytest.mark.usefixtures("root")
def test_a_null_git_limit_disables_the_size_guard(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    git = _git(mocker)
    big_log = current_layout(tmp_path / "root").logs_dir / "runaway-pet.log"
    big_log.write_bytes(os.urandom(30_000))

    cfg_path = _config(tmp_path)
    raw = yaml.safe_load(cfg_path.read_text())
    raw["transfer"]["git"]["max_mb"] = None
    cfg_path.write_text(yaml.safe_dump(raw, sort_keys=False))

    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        code = main(["transfer", f"--config-file={cfg_path}", "--name=assay-unlim"])

    assert code == 0
    assert [c.args[0][1] for c in git.call_args_list] == [
        "pull",
        "add",
        "commit",
        "push",
    ]
    assert (tmp_path / "transfer" / "assay-unlim.zip").is_file()


@pytest.mark.usefixtures("root")
def test_transfer_dry_run_logs_size_limit(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    code, messages = _transfer(tmp_path, caplog, "--name=assay-dry", "--dry-run")
    assert code == 0
    assert "dry run: git: transfer.git.max_mb limit: 25.0 MiB" in messages


def test_transfer_packages_wm_artifacts_and_report_reads_them_off_cluster(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    from applications.ufs_weather_model.evaluate import evaluate_wm_run
    from tests.ufs_chem_assay.applications.test_ufs_weather_model_evaluate import (
        _acct,
        _begun,
        _populate_wm_tree,
    )

    root_dir = tmp_path / "root"
    _checkout, tests_root, _ = _populate_wm_tree(root_dir)
    (tmp_path / "transfer").mkdir()

    cfg_data: dict[str, object] = {
        "platform": "ursa",
        "root_dir": str(root_dir),
        "transfer": {"git": {"dir": str(tmp_path / "transfer")}},
        "toolchains": {"oneapi": {"modulefile": "ufs_ursa.oneapi"}},
        "applications": {
            "ufs-weather-model": {
                "git_url": "https://github.com/benkozi/ufs-weather-model.git",
                "ref": "feature/cece-nuopc",
                "targets": ["catchem_control"],
                "tests": {"enabled": True},
            }
        },
        "slurm": {"account": "epic", "qos": "batch", "partition": "u1-compute"},
    }
    cfg_path = tmp_path / "wm.local.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg_data, sort_keys=False))

    mocker.patch("cli.commands.run.tick_graph")
    assert main(["run", f"--config-file={cfg_path}", "--dry-run"]) == 0

    def fake_acct(jid: str, *, clusters: str | None = None) -> object:
        _ = clusters
        return _acct(jid)

    mocker.patch(
        "applications.ufs_weather_model.evaluate.slurm_accounting",
        side_effect=fake_acct,
    )
    # By hand after `run --dry-run`: the run begin-tests starts is named on
    # the dry-run graph's test node, which is how evaluate-tests and the
    # report find it.
    run_dir = _begun(root_dir, tests_root)
    assert (
        main(
            [
                "evaluate-tests",
                "--root-dir",
                str(root_dir),
                "--application",
                "ufs-weather-model",
                "--toolchain",
                "oneapi",
                "--exit-status",
                "0",
            ]
        )
        == 0
    )
    _ = evaluate_wm_run  # ensure module imported

    _git(mocker)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        code = main(["transfer", f"--config-file={cfg_path}", "--name=wm-run-1"])
    assert code == 0

    archive = tmp_path / "transfer" / "wm-run-1.zip"
    members = _members(archive)
    # The test run's own directory, under its graph run: its ledger, row and
    # the weather model's staged artifacts.
    own = run_dir.relative_to(root_dir).as_posix()
    assert f"{own}/wm-artifacts/RegressionTests_ursa.log" in members
    assert f"{own}/wm-artifacts/catchem_control_oneapi/PET0.ESMF_LogFile" in members
    assert f"{own}/wm-artifacts/wm-summary.yaml" in members
    assert not any(m.endswith(".nc") for m in members)
    assert not any("/wm-artifacts/" in m and not m.startswith(own) for m in members)
    assert f"{own}/tests.yaml" in members
    assert f"{own}/benchmark.csv" in members

    # Its manifest says how the comparison went, as the report does.
    with zipfile.ZipFile(archive) as zf:
        manifest = RunManifest.model_validate_json(zf.read("wm-run-1/manifest.json"))
    (lane,) = manifest.tests
    assert (lane.test_run_id, lane.passed, lane.failed) == (run_dir.name, 2, 0)
    (comparison,) = manifest.comparisons
    assert (comparison.test, comparison.status) == ("catchem_control_oneapi", "error")

    # Off-cluster report --transfer reads the packaged WM root cleanly
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        assert main(["report", "--transfer", str(archive)]) == 0
    assert any(
        m.startswith(f"tests ufs-weather-model/oneapi  run {run_dir.name} ")
        for m in (r.getMessage() for r in caplog.records)
    )


@pytest.mark.usefixtures("root")
def test_to_names_the_destinations(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    git = _git(mocker)
    code, _ = _transfer(tmp_path, caplog, "--name=assay-x", "--to=git")
    assert code == 0
    assert [c.args[0][1] for c in git.call_args_list] == [
        "pull",
        "add",
        "commit",
        "push",
    ]


@pytest.mark.usefixtures("root")
def test_to_an_unconfigured_destination_is_an_error(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    git = _git(mocker)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        code = main(
            [
                "transfer",
                f"--config-file={_config(tmp_path, transfer=False)}",
                "--to=git",
            ]
        )
    assert code == 1
    git.assert_not_called()
    messages = [r.getMessage() for r in caplog.records if r.name == _CLI_LOGGER]
    assert messages[-1] == "transfer: --to git: transfer.git.dir is not set"


# ── the output store beside git ──────────────────────────────────────────────


class _Bucket:
    """A stand-in for the S3 output store: `aws s3 ls --recursive` lists
    the keys it holds; an upload sync adds the one file it includes (or,
    with no include, every file under the source) and keeps its bytes."""

    def __init__(self, mocker: MockerFixture, *keys: str) -> None:
        self.objects: dict[str, bytes] = dict.fromkeys(keys, b"")
        self.uploads: list[str] = []
        self.reach = mocker.patch("transfer.store.check_reachable")
        mocker.patch("transfer.store.sync", side_effect=self._sync)
        mocker.patch("transfer.store.ls", side_effect=self._ls)

    def _sync(self, config: S3SyncConfig) -> S3SyncResult:
        assert isinstance(config.source, Path), "only uploads"
        assert not config.delete
        prefix = str(config.destination).removeprefix(f"{_URI}/")
        files = [config.source / n for n in config.include] or [
            p for p in sorted(config.source.rglob("*")) if p.is_file()
        ]
        for path in files:
            key = f"{prefix}/{path.relative_to(config.source).as_posix()}"
            self.objects[key] = path.read_bytes()
            self.uploads.append(key)
        return S3SyncResult(argv=config.argv, returncode=0, output="", dry_run=False)

    def _ls(self, config: S3ListConfig) -> list[S3Object]:
        under = config.uri.removeprefix(f"{_URI}/").rstrip("/") + "/"
        return [
            S3Object(
                uri=f"{_URI}/{key}",
                size=len(data),
                modified=datetime(2026, 12, 14, 12, 0, n, tzinfo=UTC),
            )
            for n, (key, data) in enumerate(self.objects.items())
            if key.startswith(under)
        ]

    def run_zips(self) -> list[str]:
        return sorted(
            k
            for k in self.objects
            if k.count("/") == 2 and k.startswith("runs/") and k.endswith(".zip")
        )


def _run_zip_name(key: str) -> str:
    match = re.fullmatch(r"runs/(\w+)/(?P<name>.+)\.[0-9a-f]{12}\.zip", key)
    assert match is not None, key
    return match["name"]


def _plots(root: Path) -> Path:
    """A bias plot in the run's own test run directory: the store's zip has
    it, git's does not."""
    plot = (
        current_layout(root).run_dir
        / "tests/oneapi/catchem/compute/01M9V0000000000000000000ZZ/wm-plots/t/bias.png"
    )
    plot.parent.mkdir(parents=True)
    plot.write_bytes(b"\x89PNG" + b"0" * 4000)
    return plot


@pytest.mark.usefixtures("root")
def test_git_gets_the_slim_zip_and_the_store_the_one_with_plots(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    git, bucket = _git(mocker), _Bucket(mocker)
    _plots(tmp_path / "root")
    code, messages = _transfer(
        tmp_path, caplog, "--name=assay-x", config=_config(tmp_path, s3={})
    )
    assert code == 0
    assert [c.args[0][1] for c in git.call_args_list] == [
        "pull",
        "add",
        "commit",
        "push",
    ]
    run_id = current_layout(tmp_path / "root").run_id
    (key,) = bucket.run_zips()
    assert key.startswith(f"runs/{run_id}/assay-x.")
    slim = _members(tmp_path / "transfer" / "assay-x.zip")
    stored = tmp_path / "stored.zip"
    stored.write_bytes(bucket.objects[key])
    with zipfile.ZipFile(stored) as zf:
        full = sorted(n.split("/", 1)[1] for n in zf.namelist())
        infos = {i.filename: i.compress_type for i in zf.infolist()}
    assert not any("wm-plots" in m for m in slim)
    assert set(full) - set(slim) == {
        f"runs/{run_id}/tests/oneapi/catchem/compute/01M9V0000000000000000000ZZ/wm-plots/t/bias.png"
    }
    png = next(n for n in infos if n.endswith(".png"))
    log = next(n for n in infos if n.endswith(".log"))
    assert infos[png] == zipfile.ZIP_STORED
    assert infos[log] == zipfile.ZIP_DEFLATED
    assert any(
        m.startswith(f"transfer: s3: delivered {_URI}/{key} (") for m in messages
    )
    bucket.reach.assert_called_with(_URI)


@pytest.mark.usefixtures("root")
def test_the_root_record_and_histories_go_to_roots_raw(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    _git(mocker)
    bucket = _Bucket(mocker, "roots/elsewhere/keep.csv")
    code, _ = _transfer(tmp_path, caplog, "--to=s3", config=_config(tmp_path, s3={}))
    assert code == 0
    record = yaml.safe_load((tmp_path / "root" / "root.yaml").read_text())
    shared = f"roots/{record['root_id']}"
    assert (
        bucket.objects[f"{shared}/root.yaml"]
        == (tmp_path / "root" / "root.yaml").read_bytes()
    )
    assert bucket.objects[f"{shared}/oneapi/tests/catchem/compute/benchmarks.csv"] == (
        b"history\n"
    )
    assert "roots/elsewhere/keep.csv" in bucket.objects  # never deleted
    graph = yaml.safe_load((tmp_path / "root" / "graph.json").read_text())
    assert graph["root_id"] == record["root_id"]


@pytest.mark.usefixtures("root")
def test_an_unchanged_run_is_uploaded_once_and_a_changed_one_again(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    _git(mocker)
    bucket = _Bucket(mocker)
    config = _config(tmp_path, transfer=False, s3={})
    assert _transfer(tmp_path, caplog, config=config)[0] == 0
    (first,) = bucket.run_zips()
    code, messages = _transfer(tmp_path, caplog, config=config)
    assert code == 0
    assert bucket.run_zips() == [first]
    assert any(
        m.startswith(f"transfer: s3: {_URI}/{first} already holds this run's files")
        for m in messages
    )
    log = current_layout(tmp_path / "root").logs_dir / "later.log"
    log.write_text("written after the first transfer\n")
    assert _transfer(tmp_path, caplog, config=config)[0] == 0
    assert len(bucket.run_zips()) == 2
    assert first in bucket.run_zips()
    assert {_run_zip_name(k) for k in bucket.run_zips()} == {
        f"assay-gaea-c7-{current_layout(tmp_path / 'root').run_id}"
    }


@pytest.mark.usefixtures("root")
def test_a_directory_store_works_like_s3(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    git = _git(mocker)
    _plots(tmp_path / "root")
    store = tmp_path / "store"
    config = _config(tmp_path, transfer=False, s3={}, store=str(store))
    assert _transfer(tmp_path, caplog, config=config)[0] == 0
    git.assert_not_called()
    run_id = current_layout(tmp_path / "root").run_id
    (first,) = (store / "runs" / run_id).glob("*.zip")
    assert re.fullmatch(rf"assay-gaea-c7-{run_id}\.[0-9a-f]{{12}}\.zip", first.name)
    assert any("wm-plots" in m for m in zipfile.ZipFile(first).namelist())
    assert len(list((store / "roots").glob("*/root.yaml"))) == 1
    assert _transfer(tmp_path, caplog, config=config)[0] == 0
    assert list((store / "runs" / run_id).glob("*.zip")) == [first]
    (current_layout(tmp_path / "root").logs_dir / "later.log").write_text("x\n")
    assert _transfer(tmp_path, caplog, config=config)[0] == 0
    assert len(list((store / "runs" / run_id).glob("*.zip"))) == 2


@pytest.mark.usefixtures("root")
def test_to_s3_leaves_git_alone(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    git, bucket = _git(mocker), _Bucket(mocker)
    code, _ = _transfer(
        tmp_path, caplog, "--name=assay-x", "--to=s3", config=_config(tmp_path, s3={})
    )
    assert code == 0
    git.assert_not_called()
    assert len(bucket.run_zips()) == 1
    assert not any((tmp_path / "transfer").iterdir())


@pytest.mark.usefixtures("root")
def test_each_destination_has_its_own_limit(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    # Over git's limit, within the store's: the store gets it, git does
    # not, and the exit status says a destination was missed.
    git, bucket = _git(mocker), _Bucket(mocker)
    config = _config(tmp_path, s3={}, git_max_mb=0.000001)
    code, messages = _transfer(tmp_path, caplog, "--name=assay-x", config=config)
    assert code == 1
    assert [c.args[0][1] for c in git.call_args_list] == ["pull"]
    assert not any((tmp_path / "transfer").iterdir())
    assert len(bucket.run_zips()) == 1
    assert any("over transfer.git.max_mb" in m for m in messages)
    assert messages[-1] == "transfer: not delivered to: git"
    # And the other way round.
    _git(mocker)
    bucket = _Bucket(mocker)
    config = _config(tmp_path, s3={"max_mb": 0.000001})
    code, messages = _transfer(tmp_path, caplog, "--name=assay-y", config=config)
    assert code == 1
    assert bucket.uploads == []
    assert (tmp_path / "transfer" / "assay-y.zip").is_file()
    assert any("over transfer.s3.max_mb" in m for m in messages)
    assert messages[-1] == "transfer: not delivered to: s3"


@pytest.mark.usefixtures("root")
def test_an_unreachable_bucket_still_lets_git_deliver(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    _git(mocker)
    _Bucket(mocker)
    mocker.patch(
        "transfer.store.check_reachable",
        side_effect=ConnectionError("cannot reach ufs-chem.s3.amazonaws.com:443"),
    )
    code, messages = _transfer(
        tmp_path, caplog, "--name=assay-x", config=_config(tmp_path, s3={})
    )
    assert code == 1
    assert (tmp_path / "transfer" / "assay-x.zip").is_file()
    assert "transfer: s3: cannot reach ufs-chem.s3.amazonaws.com:443" in messages
    assert messages[-1] == "transfer: not delivered to: s3"


@pytest.mark.usefixtures("root")
def test_a_failed_upload_exits_nonzero_after_git_delivered(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    git, _ = _git(mocker), _Bucket(mocker)
    mocker.patch(
        "transfer.store.sync",
        side_effect=subprocess.CalledProcessError(
            1, ["aws"], output="upload failed: AccessDenied\n"
        ),
    )
    code, messages = _transfer(
        tmp_path, caplog, "--name=assay-x", config=_config(tmp_path, s3={})
    )
    assert code == 1
    assert [c.args[0][1] for c in git.call_args_list] == [
        "pull",
        "add",
        "commit",
        "push",
    ]
    assert (tmp_path / "transfer" / "assay-x.zip").is_file()
    assert any(
        m.startswith(f"transfer: s3: cannot upload to {_URI}/runs/")
        and m.endswith("aws s3 sync exited 1: upload failed: AccessDenied")
        for m in messages
    )
    assert messages[-1] == "transfer: not delivered to: s3"


@pytest.mark.usefixtures("root")
def test_a_listing_that_fails_skips_s3_only(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    _git(mocker)
    _Bucket(mocker)
    mocker.patch(
        "transfer.store.ls",
        side_effect=subprocess.CalledProcessError(
            255, ["aws", "s3", "ls"], output="Unable to locate credentials\n"
        ),
    )
    code, messages = _transfer(
        tmp_path, caplog, "--name=assay-x", config=_config(tmp_path, s3={})
    )
    assert code == 1
    assert (tmp_path / "transfer" / "assay-x.zip").is_file()
    assert any(
        m.startswith(f"transfer: s3: cannot list {_URI}/runs/")
        and m.endswith("aws s3 ls exited 255: Unable to locate credentials")
        for m in messages
    )
    assert messages[-1] == "transfer: not delivered to: s3"


@pytest.mark.usefixtures("root")
def test_a_dry_run_plans_both_destinations(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    git, bucket = _git(mocker), _Bucket(mocker)
    _plots(tmp_path / "root")
    code, messages = _transfer(
        tmp_path,
        caplog,
        "--name=assay-x",
        "--dry-run",
        config=_config(tmp_path, s3={"profile": "assay"}),
    )
    assert code == 0
    git.assert_not_called()
    assert bucket.uploads == []
    run_id = current_layout(tmp_path / "root").run_id
    plan = next(m for m in messages if m.startswith("dry run: s3: digest "))
    assert re.fullmatch(
        rf"dry run: s3: digest [0-9a-f]{{12}}: would upload assay-x\.zip \(\d+ B\) as "
        rf"{_URI}/runs/{run_id}/assay-x\.[0-9a-f]{{12}}\.zip \(aws profile assay\)",
        plan,
    )
    assert any(
        m.startswith("dry run: would archive")
        and m.endswith("bias.png (output store only)")
        for m in messages
    )
    assert any(
        m.startswith(
            f"dry run: s3: would copy 2 shared file(s) of the root to {_URI}/roots/"
        )
        for m in messages
    )
    assert "dry run: s3: transfer.s3.max_mb limit: 1024.0 MiB" in messages
    assert "dry run: git: would run `git push`" in messages
    # Once the store holds the digest, the plan says so.
    assert (
        _transfer(
            tmp_path,
            caplog,
            "--name=assay-x",
            "--to=s3",
            config=_config(tmp_path, s3={}),
        )[0]
        == 0
    )
    code, messages = _transfer(
        tmp_path,
        caplog,
        "--name=assay-x",
        "--dry-run",
        "--to=s3",
        config=_config(tmp_path, s3={}),
    )
    assert code == 0
    assert any(
        "already held as" in m and m.endswith("nothing would be uploaded")
        for m in messages
    )


@pytest.mark.usefixtures("root")
def test_a_dry_run_reports_a_check_that_failed(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    git = _git(mocker)
    reach = mocker.patch("transfer.store.check_reachable")
    mocker.patch(
        "transfer.store.ls", side_effect=FileNotFoundError("'aws' not found on PATH")
    )
    code, messages = _transfer(
        tmp_path, caplog, "--name=assay-x", "--dry-run", config=_config(tmp_path, s3={})
    )
    assert code == 1
    git.assert_not_called()
    # A dry run prepares nothing but the store's read-only reachability check.
    reach.assert_called_once_with(_URI)
    assert "dry run: git: would run `git push`" in messages
    assert not any(m.startswith("dry run: s3:") for m in messages)
    assert any(
        m.startswith(f"transfer: s3: cannot list {_URI}/runs/") for m in messages
    )
    assert messages[-1] == "transfer: not delivered to: s3"


def test_a_root_record_that_does_not_parse_stops_the_transfer(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    mocker.patch("cli.commands.run.tick_graph")
    config = _config(tmp_path)
    assert main(["run", f"--config-file={config}", "--dry-run"]) == 0
    (tmp_path / "root" / "root.yaml").write_text("- not a record\n")
    (tmp_path / "transfer").mkdir()
    _git(mocker)
    code, messages = _transfer(tmp_path, caplog, config=config)
    assert code == 1
    assert any("root.yaml: not a root record" in m for m in messages)


@pytest.mark.usefixtures("root")
def test_an_output_store_that_is_not_one_is_an_error(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    git = _git(mocker)
    config = _config(tmp_path, s3={}, store="s3://ufs-chem")
    code, messages = _transfer(tmp_path, caplog, config=config)
    assert code == 1
    git.assert_not_called()
    assert messages[-1].startswith("transfer: outputs.store: ")
    assert "s3://bucket/prefix" in messages[-1]


def test_run_refuses_a_root_record_that_does_not_parse(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    mocker.patch("cli.commands.run.tick_graph")
    (tmp_path / "root").mkdir()
    (tmp_path / "root" / "root.yaml").write_text("- not a record\n")
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_CLI_LOGGER):
        code = main(["run", f"--config-file={_config(tmp_path)}", "--dry-run"])
    assert code == 1
    assert not (tmp_path / "root" / "graph.json").exists()
    assert any("root.yaml: not a root record" in r.getMessage() for r in caplog.records)


@pytest.mark.usefixtures("root")
def test_a_git_directory_that_is_not_there_leaves_the_store_its_delivery(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    bucket = _Bucket(mocker)
    (tmp_path / "transfer").rmdir()
    code, messages = _transfer(
        tmp_path, caplog, "--name=assay-x", config=_config(tmp_path, s3={})
    )
    assert code == 1
    assert any(
        m.startswith("transfer: git: `git pull --ff-only` failed (")
        and m.endswith(f"in {tmp_path / 'transfer'}")
        for m in messages
    )
    assert len(bucket.run_zips()) == 1


@pytest.mark.usefixtures("root")
def test_a_dry_run_to_an_unreachable_store_fails_at_once(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    _Bucket(mocker)
    mocker.patch(
        "transfer.store.check_reachable",
        side_effect=ConnectionError("cannot reach ufs-chem.s3.amazonaws.com:443"),
    )
    ls = mocker.patch("transfer.store.ls")
    code, messages = _transfer(
        tmp_path, caplog, "--dry-run", "--to=s3", config=_config(tmp_path, s3={})
    )
    assert code == 1
    assert any("cannot reach ufs-chem" in m for m in messages)
    ls.assert_not_called()
