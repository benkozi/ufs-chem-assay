"""The ufs-chem-coupling-protos adapter: the coupling prototypes, cloned with
their submodules, built by the prototypes' own superbuild (CECE and CATChem
from the submodules, then the prototypes against those two trees) and tested
in one job that runs their Python suite and then their CTest tests. Built and
tested, never swept."""

import shlex
import subprocess
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError
from pytest_mock import MockerFixture

from applications.base import Application, NoDriverSuite, Stage
from applications.registry import get_application
from applications.ufs_chem_coupling_protos.cli import UfsChemCouplingProtosRunSection
from applications.ufs_chem_coupling_protos.settings import (
    UfsChemCouplingProtosSettings,
)
from cli.main import main
from cli.run_config import IDENTITY_CONVENTIONS, RunConfig
from cli.sessions import current_layout
from cli.stages import STAGE_CONVENTIONS, render_build_finish, render_stage
from tests.ufs_chem_assay.run_configs import (
    TEMPLATES_DIR,
    load_run_config,
    run_config_file,
)

_NAME = "ufs-chem-coupling-protos"
# The first body line of a build or test stage script: after the shebang, strict
# mode, the banner and the lines that leave the harness venv.
_BODY = 3 + len(STAGE_CONVENTIONS.harness_venv_off)

_ROOT = Path("/scratch/ursa-run")
_CLONE = _ROOT / _NAME
_BUILD = _CLONE / "build"
_SECTION: dict[str, object] = {
    "git_url": "git@github.com:benkozi/ufs-chem-coupling-protos.git",
    "ref": "develop",
    "modulefile": "ufs_ursa.oneapi",
    "modulepath": ["modulefiles", "/envs/stack/modules/Core"],
}
_CONFIGURE = (
    f"cmake -S {_CLONE}/superbuild -B {_BUILD} -DCMAKE_BUILD_TYPE=RelWithDebInfo "
    f"2>&1 | tee {_BUILD}/configure.log"
)
_COMPILE = f"cmake --build {_BUILD} --target all --parallel 8"
_UV_ON_PATH = 'export PATH="$HOME/.local/bin:$PATH"'
_FETCHES = [
    "--resolution C48 --out data/C48",
    "--resolution C96 --out data/C96",
    "--resolution C48 --out data/C48_realistic --profile realistic --grid-factor 10",
    "--resolution C96 --out data/C96_realistic --profile realistic --grid-factor 5",
]

# The test job's run: the id submit-tests exports to it.
_TEST_RUN = '"${ASSAY_TEST_RUN_ID:?set by submit-tests}"'


@pytest.fixture
def app() -> Application:
    return get_application(_NAME)


def _config(tmp_path: Path, **section: object) -> RunConfig:
    return load_run_config(
        run_config_file(
            tmp_path,
            overrides={f"applications.{_NAME}": {**_SECTION, **section}},
            root_dir=_ROOT,
        )
    )


def _lines(config: RunConfig, stage: Stage, app: Application) -> list[str]:
    return render_stage(stage, config, app).text.splitlines()


def _bash(lines: list[str], **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/bin/bash", "-c", "\n".join(["set -euo pipefail", *lines])],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", **env},
    )


# ── what it is ───────────────────────────────────────────────────────────────


def test_constants_and_stages(app: Application) -> None:
    assert app.name == _NAME
    assert app.checkout_dirname == _NAME
    assert app.stages == frozenset({Stage.SOURCE, Stage.BUILD, Stage.TEST})
    assert app.settings_model is UfsChemCouplingProtosSettings
    assert app.run_section_model is UfsChemCouplingProtosRunSection
    # Its own namespace: the prototypes' tooling reads PROTOS_*, and the two
    # must not meet in one environment.
    assert app.env_prefix == "UFS_CHEM_COUPLING_PROTOS_"
    assert UfsChemCouplingProtosSettings.env_prefix == app.env_prefix
    assert UfsChemCouplingProtosSettings().docker_image == ""  # built natively
    for field in UfsChemCouplingProtosRunSection.model_fields.values():
        assert field.description, field


def test_a_driver_sweep_is_refused(app: Application) -> None:
    with pytest.raises(NoDriverSuite) as refused:
        app.dimensions(None, None)  # type: ignore[arg-type]
    assert str(refused.value) == (
        f"{_NAME} has no driver suite: it takes part in the source, build and "
        "test stages only"
    )
    assert app.default_suite == ""


def test_section_defaults() -> None:
    section = UfsChemCouplingProtosRunSection(git_url="u", ref="r")
    # The superbuild holds the recipe of the two models: the section says
    # only what it forwards to all three.
    assert section.cmake_args == ["-DCMAKE_BUILD_TYPE=RelWithDebInfo"]
    assert section.targets == ["all"]
    assert section.build_jobs == 8
    assert section.build_flags() == section.cmake_args


# ── source ───────────────────────────────────────────────────────────────────


def test_source_stage_clones_with_submodules_and_guards_them(
    app: Application, tmp_path: Path
) -> None:
    lines = _lines(_config(tmp_path), Stage.SOURCE, app)
    clone = lines.index(
        "  git clone --recurse-submodules --branch develop "
        f"git@github.com:benkozi/ufs-chem-coupling-protos.git {_CLONE}"
    )
    # An uninitialized submodule is a confusing configure error much later.
    for path in (
        "extern/CECE/CMakeLists.txt",
        "extern/CECE/extern/helm/libs",
        "extern/CATChem/CMakeLists.txt",
    ):
        assert f"if [ ! -e {_CLONE}/{path} ]; then" in lines
    assert sum("submodule not initialized" in line for line in lines) == 3
    # The log names the commits of the two models the run builds.
    status = lines.index(f"git -C {_CLONE} submodule status --recursive")
    assert clone < lines.index(f"git -C {_CLONE} log -1 --oneline") < status


def test_source_stage_fetches_what_the_tests_would_download(
    app: Application, tmp_path: Path
) -> None:
    # A compute node has no network: the Python environment and the fix files
    # of the four mock-data fixtures are fetched here, each with the fixture's
    # own arguments, and the Python suite's three fixture files are copied.
    lines = _lines(_config(tmp_path), Stage.SOURCE, app)
    start = lines.index(f"git -C {_CLONE} submodule status --recursive") + 1
    assert (
        lines[start:]
        == [
            *STAGE_CONVENTIONS.harness_venv_off,  # uv must not see the harness's venv as active
            _UV_ON_PATH,
            f"cd {_CLONE}",
            "uv sync --frozen",
            *(
                f"uv run --no-sync python -m tools.make_mock_data {arguments} --fetch-only"
                for arguments in _FETCHES
            ),
            "mkdir -p data/fixtures/C48",
            (
                "cp -p data/C48/fix/C48_mosaic.nc data/C48/fix/C48_grid.tile1.nc "
                "data/C48/fix/C48_grid_spec.tile1.nc data/fixtures/C48/"
            ),
        ]
    )


def test_source_stage_quotes_a_checkout_path_whole(
    app: Application, tmp_path: Path
) -> None:
    spaced = Path("/scratch/my run") / _NAME
    lines = _lines(_config(tmp_path, clone_dir=str(spaced)), Stage.SOURCE, app)
    assert f"cd {shlex.quote(str(spaced))}" in lines
    assert f"git -C {shlex.quote(str(spaced))} submodule status --recursive" in lines


# ── build ────────────────────────────────────────────────────────────────────


def test_login_build_is_the_superbuild_as_one_cmake_build(
    app: Application, tmp_path: Path
) -> None:
    lines = _lines(_config(tmp_path), Stage.BUILD, app)
    node = lines.index("echo 'build node: login'")
    load = lines.index("module load ufs_ursa.oneapi")
    assert lines[load - 2 : load] == [
        f"module use {IDENTITY_CONVENTIONS.harness_root}/modulefiles",
        "module use /envs/stack/modules/Core",
    ]
    configure = lines.index(_CONFIGURE)
    compile_ = lines.index(_COMPILE)
    assert _BODY < node < load < configure < compile_
    # Between the module load and the configure: uv for the prototypes'
    # configure and build, the venv's Python clear of the module environment's
    # PYTHONPATH, and no model root from the environment.
    prepared = lines[load + 1 : configure]
    assert prepared[-2:] == [
        _UV_ON_PATH,
        "unset PYTHONPATH CECE_ROOT CATCHEM_ROOT KOKKOS_ROOT",
    ]
    assert f"mkdir -p {_BUILD}" in prepared
    # One configure, one build: the superbuild runs the three sub-builds.
    assert sum(line.startswith("cmake -S ") for line in lines) == 1
    assert sum(line.startswith("cmake --build ") for line in lines) == 1


def test_the_submodules_must_be_at_their_pins_before_anything_is_built(
    app: Application, tmp_path: Path
) -> None:
    lines = _lines(_config(tmp_path), Stage.BUILD, app)
    node = lines.index("echo 'build node: login'")
    pins = lines[_BODY:node]
    assert len(pins) == 6
    for model, path in (("cece", "extern/CECE"), ("catchem", "extern/CATChem")):
        assert f'pin_{model}="$(git -C {_CLONE} rev-parse HEAD:{path})"' in pins
        assert f'at_{model}="$(git -C {_CLONE}/{path} rev-parse HEAD)"' in pins


def _protos_with_two_submodules(root: Path) -> Path:
    """A checkout with extern/CECE and extern/CATChem as real submodules."""
    git = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]
    model = root / "model"
    model.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=model, check=True)
    subprocess.run(
        [*git, "commit", "-q", "--allow-empty", "-m", "one"], cwd=model, check=True
    )
    protos = root / "protos"
    protos.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=protos, check=True)
    for path in ("extern/CECE", "extern/CATChem"):
        subprocess.run(
            [
                *[*git, "-c", "protocol.file.allow=always"],
                *["submodule", "--quiet", "add", str(model), path],
            ],
            cwd=protos,
            check=True,
        )
    subprocess.run([*git, "commit", "-q", "-m", "pins"], cwd=protos, check=True)
    return protos


def test_the_pins_check_runs_in_bash(app: Application, tmp_path: Path) -> None:
    lines = _lines(_config(tmp_path), Stage.BUILD, app)
    pins = lines[_BODY : lines.index("echo 'build node: login'")]
    protos = _protos_with_two_submodules(tmp_path)
    here = [line.replace(str(_CLONE), str(protos)) for line in pins]
    done = _bash(here)
    assert done.returncode == 0, done.stderr
    # The log names the two commits that get built.
    assert done.stdout.count("\n") == 2
    assert "extern/CECE at its pin " in done.stdout
    # A submodule checkout moved off its pin: refused, naming both commits.
    subprocess.run(
        [
            *["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q"],
            *["--allow-empty", "-m", "moved"],
        ],
        cwd=protos / "extern" / "CATChem",
        check=True,
    )
    moved = _bash(here)
    assert moved.returncode == 1
    assert "extern/CATChem is at " in moved.stderr
    assert f"{_NAME} pins " in moved.stderr
    assert "submodule update --init --recursive" in moved.stderr


def test_the_gates_follow_the_build_over_the_three_configure_logs(
    app: Application, tmp_path: Path
) -> None:
    config = _config(tmp_path, configure_gates=["CECE dependency Kokkos: system"])
    lines = _lines(config, Stage.BUILD, app)
    after = lines[lines.index(_COMPILE) + 1 :]
    logs = [
        f"{_BUILD}/logs/{name}-configure.log" for name in ("cece", "catchem", "protos")
    ]
    together = f"{_BUILD}/configure-projects.log"
    # The sub-configures happen inside the build: the gates can only follow it.
    # Their output goes to the stage log as well, which is what a transfer
    # carries: the superbuild prints a sub-configure only when it fails.
    assert after[0] == f"cat {' '.join(logs)} | tee {together}"
    for gate in (
        "CECE dependency ESMF: system",  # the adapter's own, always
        "Using system Kokkos",  # CATChem's line
        "CECE dependency Kokkos: system",  # the section's
    ):
        assert (
            f"grep -Eq {shlex.quote(gate)} {together} || "
            f"{{ echo {shlex.quote('configure gate failed: ' + gate)} >&2; exit 1; }}"
        ) in after
    # CATChem took an installed yaml-cpp: its fallback line absent, the cache
    # naming the install (the catchem adapter's check, on this tree).
    assert any(
        "yaml-cpp not found on system" in line and logs[1] in line for line in after
    )
    assert f"grep -E '^yaml-cpp_DIR:' {_BUILD}/catchem/build/CMakeCache.txt" in after
    # The prototypes linked the two trees this build made, and no other.
    for tree in (
        f"CECE build tree: {_BUILD}/cece/build (",
        f"CATChem build tree: {_BUILD}/catchem/build (",
    ):
        assert any(
            line.startswith(f"grep -F {shlex.quote(tree)} {logs[2]} || ")
            for line in after
        )


_GOOD_LOGS = {
    "cece": "-- CECE dependency ESMF: system \n-- CECE dependency Kokkos: system 5.1.1\n",
    "catchem": "-- Using system Kokkos 5.1.1\n",
    "protos": (
        "-- CATChem build tree: {build}/catchem/build (12 archives, modules in x)\n"
        "-- CECE build tree: {build}/cece/build (cap archive, ...)\n"
    ),
}


@pytest.mark.parametrize(
    ("broken", "message"),
    [
        (None, ""),
        (
            ("cece", "CECE dependency ESMF: FetchContent\n"),
            "CECE dependency ESMF: system",
        ),
        (("catchem", "-- Kokkos fetched\n"), "Using system Kokkos"),
        (
            (
                "catchem",
                "-- Using system Kokkos 5.1.1\n-- yaml-cpp not found on system, using internal version\n",
            ),
            "vendored yaml-cpp",
        ),
        (
            (
                "protos",
                "-- CECE build tree: /opt/cece/build (cap archive)\n-- CATChem build tree: {build}/catchem/build (12)\n",
            ),
            "did not link CECE build tree",
        ),
    ],
)
def test_the_gates_run_in_bash(
    app: Application,
    tmp_path: Path,
    broken: tuple[str, str] | None,
    message: str,
) -> None:
    lines = _lines(_config(tmp_path), Stage.BUILD, app)
    gates = lines[lines.index(_COMPILE) + 1 :]
    build = tmp_path / "build"
    (build / "logs").mkdir(parents=True)
    (build / "catchem" / "build").mkdir(parents=True)
    (build / "catchem" / "build" / "CMakeCache.txt").write_text(
        "yaml-cpp_DIR:PATH=/view/lib/cmake/yaml-cpp\n"
    )
    logs = dict(_GOOD_LOGS)
    if broken is not None:
        logs[broken[0]] = broken[1]
    for name, text in logs.items():
        (build / "logs" / f"{name}-configure.log").write_text(text.format(build=build))
    done = _bash([line.replace(str(_BUILD), str(build)) for line in gates])
    if broken is None:
        assert done.returncode == 0, done.stderr
        assert "yaml-cpp_DIR:PATH=/view/lib/cmake/yaml-cpp" in done.stdout
    else:
        assert done.returncode == 1
        assert message in done.stderr


def test_a_compute_build_is_sbatch_job_then_the_gates(
    app: Application, tmp_path: Path
) -> None:
    # Nothing is fetched (the models' test stacks and MUSICA are off in the
    # superbuild's recipe): the compute-node build is the whole build.
    config = _config(tmp_path, build_node="compute", tests={"enabled": True})
    job = render_stage(Stage.BUILD, config, app).attachments[".sbatch"].splitlines()
    cmake_lines = [line for line in job if line.startswith("cmake ")]
    assert cmake_lines == [_CONFIGURE, _COMPILE]
    assert not any(line.startswith("srun ") for line in job)
    assert render_build_finish(config, app) is None
    # rm -f <marker> precedes _pins; exports precede configure/build;
    # touch <marker> comes AFTER _gates so a failing post-build gate never
    # creates .assay-build-ok.
    rm_marker = job.index(f"rm -f {_BUILD}/{STAGE_CONVENTIONS.build_ok_marker}")
    first_pin = next(i for i, line in enumerate(job) if line.startswith("pin_cece="))
    first_gate = next(i for i, line in enumerate(job) if line.startswith("cat "))
    last_gate = max(i for i, line in enumerate(job) if line.startswith("grep -F "))
    touch_marker = job.index(f"touch {_BUILD}/{STAGE_CONVENTIONS.build_ok_marker}")
    assert rm_marker < first_pin < job.index(_UV_ON_PATH) < job.index(_CONFIGURE)
    assert job.index(_COMPILE) < first_gate < last_gate < touch_marker
    assert touch_marker == len(job) - 1


# ── test ─────────────────────────────────────────────────────────────────────


def _test_command(config: RunConfig, app: Application) -> str:
    job = render_stage(Stage.TEST, config, app).attachments[".sbatch"]
    (command,) = [line for line in job.splitlines() if line.startswith("bash -c ")]
    return command.removesuffix(" || status=$?")


def test_test_stage_is_one_job_for_both_runners(
    app: Application, tmp_path: Path
) -> None:
    tests = {"enabled": True, "labels": "^(ci|c96)$", "ntasks": 24, "cpus": 1}
    config = _config(tmp_path, tests=tests)
    script = render_stage(Stage.TEST, config, app)
    assert script.name == f"test-{_NAME}"
    lines = script.text.splitlines()
    # The guard: the prototypes' tree, inside the superbuild's build directory.
    assert f"[ -f {_BUILD}/protos/CTestTestfile.cmake ]" in lines[_BODY]
    assert lines[-1] == (
        f"uv run --no-sync ufs-chem-assay submit-tests --root-dir {_ROOT} "
        f"--application {_NAME} --run-id RUN1"
    )
    job = script.attachments[".sbatch"].splitlines()
    assert f"#SBATCH --job-name=ufs-chem-assay-tests-{_NAME}" in job
    assert f"#SBATCH --chdir={_CLONE}" in job
    assert "#SBATCH -n 24" in job  # the largest rank count of an MPI test
    assert "#SBATCH -c 1" in job  # one thread per PET
    assert "module load ufs_ursa.oneapi" in job
    # One simple command (it works behind a launcher too): the script, then
    # the junit report the stage asks for as its argument.
    command = _test_command(config, app)
    words = shlex.split(
        command.replace('"$SLURM_JOB_ID"', "JOB").replace(_TEST_RUN, "TESTRUN")
    )
    assert words[:2] == ["bash", "-c"]
    # The report in the test run's directory, under the graph run.
    assert words[3:] == [
        "assay-tests",
        f"{_ROOT}/runs/RUN1/tests/{_NAME}/TESTRUN/tests-JOB.xml",
    ]
    assert words[2].split("; ") == [
        "rc=0",
        _UV_ON_PATH,
        "unset PYTHONPATH",
        (
            "uv run --no-sync pytest tools/tests --cov --cov-report=term "
            '--junitxml="${1%.xml}.pytest.xml" || rc=$?'
        ),
        (
            "ctest --test-dir build/protos --output-on-failure --output-junit "
            "\"$1\" -L '^(ci|c96)$' || rc=$?"
        ),
        'exit "$rc"',
    ]


def test_the_plan_declares_the_second_report(app: Application, tmp_path: Path) -> None:
    config = _config(tmp_path, tests={"enabled": True})
    plan = app.test_plan(config.applications[_NAME], "junit")
    assert plan is not None
    assert plan.junit_parts == ["pytest"]
    assert plan.requires == "build/protos/CTestTestfile.cmake"
    assert plan.passed_marker is None


@pytest.mark.parametrize(
    ("pytest_status", "ctest_status", "expected"),
    [(0, 0, 0), (1, 0, 1), (0, 8, 8), (2, 8, 8)],
)
def test_the_test_command_runs_both_runners_whatever_the_first_says(
    app: Application,
    tmp_path: Path,
    pytest_status: int,
    ctest_status: int,
    expected: int,
) -> None:
    command = _test_command(_config(tmp_path, tests={"enabled": True}), app)
    home = tmp_path / "home"
    tools = home / ".local" / "bin"
    tools.mkdir(parents=True)
    calls = tmp_path / "calls.txt"
    # uv is found through $HOME/.local/bin, which the command puts on PATH.
    (tools / "uv").write_text(
        f'#!/bin/bash\necho "uv $*" >> {calls}\n'
        f'echo "PYTHONPATH=${{PYTHONPATH-unset}}" >> {calls}\nexit {pytest_status}\n'
    )
    (tools / "ctest").write_text(
        f'#!/bin/bash\necho "ctest $*" >> {calls}\nexit {ctest_status}\n'
    )
    for tool in tools.iterdir():
        tool.chmod(0o755)
    junit = tmp_path / "tests-77.xml"
    here = command.replace(
        f'{_ROOT}/runs/RUN1/tests/{_NAME}/{_TEST_RUN}/tests-"$SLURM_JOB_ID".xml',
        str(junit),
    )
    done = _bash(
        [f"{here} || status=$?", 'exit "${status:-0}"'],
        HOME=str(home),
        PYTHONPATH="/spack/site-packages",
    )
    assert done.returncode == expected, done.stderr
    recorded = calls.read_text().splitlines()
    assert recorded == [
        (
            "uv run --no-sync pytest tools/tests --cov --cov-report=term "
            f"--junitxml={tmp_path}/tests-77.pytest.xml"
        ),
        "PYTHONPATH=unset",
        f"ctest --test-dir build/protos --output-on-failure --output-junit {junit}",
    ]


# ── rules ────────────────────────────────────────────────────────────────────


def test_it_takes_no_part_in_the_driver_stages(
    app: Application, tmp_path: Path
) -> None:
    config = _config(tmp_path)
    for stage in (Stage.DATA, Stage.HARNESS, Stage.RESUME):
        with pytest.raises(ValueError, match=f"{_NAME} takes no part in the {stage}"):
            render_stage(stage, config, app, config.resolved_sessions()[0])
    section = config.applications[_NAME]
    for stage in (Stage.TEST, Stage.DATA, Stage.HARNESS):
        with pytest.raises(ValueError, match="is shared, not the adapter's"):
            app.stage_lines(stage, config, section)


def test_validation_rules(tmp_path: Path) -> None:
    # The two model roots are the superbuild's own, inside its build
    # directory: no other CECE or CATChem build can be named.
    for root in ("CECE_ROOT", "CATCHEM_ROOT"):
        with pytest.raises(
            ValidationError, match=f"-D{root} is not this section's to set"
        ):
            _config(tmp_path, cmake_args=[f"-D{root}=/elsewhere"])
    # The tests are the prototypes': their target must be built.
    with pytest.raises(
        ValidationError, match="requires `all` or `protos` among targets"
    ):
        _config(tmp_path, tests={"enabled": True}, targets=["cece"])
    _config(tmp_path, tests={"enabled": True}, targets=["protos"])
    _config(tmp_path, targets=["cece"])  # fine, tests off
    # There is no container build for it: native or slurm only.
    local = run_config_file(
        tmp_path, "local.yaml", overrides={f"applications.{_NAME}": dict(_SECTION)}
    )
    with pytest.raises(
        ValidationError,
        match=rf"applications\.{_NAME}: .*not the docker runtime",
    ):
        load_run_config(local)


# ── config/gaea-c7.yaml, as shipped ──────────────────────────────────────────


def test_the_gaea_c7_template_builds_and_tests_the_prototypes(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    template = TEMPLATES_DIR / "gaea-c7.yaml"
    # After the two models' sections: the applications run in the file's order.
    assert list(load_run_config(template).applications)[-1] == _NAME
    tick = mocker.patch("cli.commands.run.tick_graph")
    root = tmp_path / "root"
    assert (
        main(
            [
                "run",
                f"--config-file={template}",
                f"--root-dir={root}",
                f"--application={_NAME}",
                "--stage=source",
                "--stage=build",
                "--stage=test",
                "--dry-run",
            ]
        )
        == 0
    )
    tick.assert_not_called()
    scripts = current_layout(root).scripts_dir
    assert sorted(p.name for p in scripts.glob(f"*{_NAME}*")) == [
        f"01-source-{_NAME}-oneapi.sh",
        f"02-build-{_NAME}-oneapi.sbatch",
        f"02-build-{_NAME}-oneapi.sh",
        f"04-test-{_NAME}-oneapi.sbatch",
        f"04-test-{_NAME}-oneapi.sh",
    ]
    # Its own checkout under the toolchain's directory, beside CECE's and
    # CATChem's and sharing nothing with them.
    clone = root / "oneapi" / _NAME
    build = (scripts / f"02-build-{_NAME}-oneapi.sbatch").read_text().splitlines()
    assert "module load ufs_gaeac7.oneapi" in build
    # A compute-node build: the superbuild's configure and its one build
    # inside a C7 .sbatch job with the time three builds need.
    for directive in (
        "#SBATCH -A epic",
        "#SBATCH -q normal",
        "#SBATCH -p batch",
        "#SBATCH --clusters=c7",
        "#SBATCH -N 1",
        "#SBATCH -n 1",
        "#SBATCH -c 8",
        "#SBATCH --time=30",
    ):
        assert directive in build, directive
    configure, compile_ = [line for line in build if line.startswith("cmake ")]
    # What the superbuild forwards to CECE, CATChem and the prototypes: the
    # build type, the toolchain's flag, and srun as the tests' MPI launcher.
    # And, for the prototypes alone, C7's headroom on their memory-per-PET
    # ceilings: 0.8 GB over the image's, 2.0 GB for the C48 runs.
    assert configure == (
        f"cmake -S {clone}/superbuild -B {clone}/build "
        "-DCMAKE_BUILD_TYPE=RelWithDebInfo "
        "-DPROTOS_CMAKE_ARGS=-DPROTOS_MEMORY_CEILING_HEADROOM_KB=800000 "
        "-DCMAKE_CXX_FLAGS=-fp-model=precise "
        '-DMPIEXEC_EXECUTABLE="$(command -v srun)" -DMPIEXEC_NUMPROC_FLAG=-n '
        f"2>&1 | tee {clone}/build/configure.log"
    )
    assert compile_ == (f"cmake --build {clone}/build --target all --parallel 8")
    # After the build: the environment's packages, never fetched ones.
    gate_lines = [line for line in build if "configure gate failed" in line]
    gates = [line.split("'")[1] for line in gate_lines]
    assert gates == [
        "CECE dependency ESMF: system",
        "Using system Kokkos",
        "CECE dependency Kokkos: system",
        "CECE dependency yaml-cpp: system",
        "AXIS: ArborX .* found via find_package",
    ]
    assert build.index(compile_) < build.index(gate_lines[0])
    # No tree of the cece or catchem applications appears anywhere in it.
    assert f"{root}/oneapi/CECE" not in "\n".join(build)
    assert f"{root}/oneapi/CATChem" not in "\n".join(build)
    job = (scripts / f"04-test-{_NAME}-oneapi.sbatch").read_text().splitlines()
    assert f"#SBATCH --chdir={clone}" in job
    assert "#SBATCH --clusters=c7" in job
    assert "#SBATCH -n 24" in job
    assert "#SBATCH -c 1" in job
    assert "#SBATCH --time=45" in job
    assert "export OMP_NUM_THREADS=1" in job
    assert "export OMP_PROC_BIND=false" in job
    (command,) = [line for line in job if line.startswith("bash -c ")]
    # The prototypes at C48 and C96, by label; the Python suite before them.
    assert "-L '\"'\"'^(ci|c96)$'\"'\"' ||" in command
    assert "pytest tools/tests" in command
    lane = current_layout(root).run_dir / "tests" / "oneapi" / _NAME
    assert command.endswith(
        f'assay-tests {lane}/{_TEST_RUN}/tests-"$SLURM_JOB_ID".xml || status=$?'
    )
    # What the memory-per-PET checks measured is kept at the evaluation: the
    # effective config the run wrote carries the pattern to submit-tests.
    effective = yaml.safe_load((scripts / "run-config.yaml").read_text())
    assert effective["applications"][_NAME]["tests"]["capture"] == ["log_check: below"]
