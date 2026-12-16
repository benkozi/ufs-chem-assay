"""The wm-tree adapter: a CMake project shipped with the harness that adds
CECE and CATChem as subdirectories of one tree, the way the weather model
adds its components. It builds from the other two applications' checkouts,
clones and fetches nothing, and has a build stage and nothing else."""

import shlex
import subprocess
from pathlib import Path

import pytest
from pydantic import ValidationError

from applications.base import Application, NoDriverSuite, Stage
from applications.registry import REGISTRY, get_application
from applications.wm_tree.cli import (
    WM_TREE_CLI_CONVENTIONS,
    WmTreeModel,
    WmTreeRunSection,
    kokkos_agreement_lines,
)
from applications.wm_tree.settings import WmTreeSettings
from cli.run_config import IDENTITY_CONVENTIONS, RunConfig
from cli.stages import STAGE_CONVENTIONS, gate_lines, render_build_finish, render_stage
from platforms import Runtime
from tests.ufs_chem_assay.run_configs import load_run_config, run_config_file

# The first body line of a build stage script: after the shebang, strict
# mode, the banner and the lines that leave the harness venv.
_BODY = 3 + len(STAGE_CONVENTIONS.harness_venv_off)

_ROOT = Path("/scratch/ursa-run")
_TREE = _ROOT / "wm-tree"
_CECE = _ROOT / "CECE"
_CATCHEM = _ROOT / "CATChem"
_LOG = _TREE / "build" / "configure.log"
_OFF = "-DFETCHCONTENT_FULLY_DISCONNECTED=OFF"
_ON = "-DFETCHCONTENT_FULLY_DISCONNECTED=ON"
_CATCHEM_SECTION: dict[str, object] = {
    "git_url": "git@github.com:ufs-community/CATChem.git",
    "ref": "develop",
    "modulefile": "ufs_ursa.oneapi",
    "modulepath": ["modulefiles"],
}
_MODELS = f"-DCECE_DIR={_CECE} -DCATCHEM_DIR={_CATCHEM} '-DWM_TREE_ORDER=CECE;CATCHEM'"


@pytest.fixture
def app() -> Application:
    return get_application("wm-tree")


def _config(tmp_path: Path, **section: object) -> RunConfig:
    """The Ursa template (cece) with a CATChem section and a wm-tree one."""
    tree: dict[str, object] = {"modulefile": "ufs_ursa.oneapi", **section}
    return load_run_config(
        run_config_file(
            tmp_path,
            overrides={
                "applications.catchem": _CATCHEM_SECTION,
                "applications.wm-tree": tree,
            },
            root_dir=_ROOT,
        )
    )


def _build(config: RunConfig, app: Application) -> list[str]:
    return render_stage(Stage.BUILD, config, app).text.splitlines()


# ── the adapter ──────────────────────────────────────────────────────────────


def test_constants_and_stages(app: Application) -> None:
    assert app.name == "wm-tree"
    assert app.env_prefix == "WM_TREE_"
    assert app.checkout_dirname == "wm-tree"  # holds only build/
    assert app.stages == frozenset({Stage.BUILD})
    assert app.settings_model is WmTreeSettings
    assert app.test_plan(WmTreeRunSection(), "junit") is None
    with pytest.raises(NoDriverSuite, match="the build stages only"):
        app.expected_output_count(None)  # type: ignore[arg-type]


def test_it_needs_the_two_models_and_no_other_application_needs_any(
    app: Application,
) -> None:
    assert app.requires_applications == ("cece", "catchem")
    others = [other for other in REGISTRY.values() if other is not app]
    assert all(other.requires_applications == () for other in others)


def test_the_project_ships_with_the_harness() -> None:
    assert (
        WM_TREE_CLI_CONVENTIONS.project_dir
        == IDENTITY_CONVENTIONS.harness_root
        / "src"
        / "applications"
        / "wm_tree"
        / "cmake"
    )
    cmake = (WM_TREE_CLI_CONVENTIONS.project_dir / "CMakeLists.txt").read_text()
    # What the weather model's top level does before its component blocks.
    assert "project(wm_tree LANGUAGES C CXX Fortran)" in cmake
    preamble = [
        # Its own two lines, as they are there: an unset variable gives
        # /cmake in the weather model's build too.
        "list(APPEND CMAKE_MODULE_PATH $ENV{ESMF_ROOT}/cmake)\n",
        "list(APPEND CMAKE_MODULE_PATH $ENV{esmf_ROOT}/cmake)\n",
        "find_package(MPI REQUIRED)",
        "find_package(NetCDF 4.7.4 REQUIRED C Fortran)",
        "set(USE_ESMF_STATIC_LIBS ON)",
        "find_package(ESMF 8.8.0 MODULE REQUIRED)",
    ]
    places = [cmake.index(line) for line in preamble]
    assert places == sorted(places)
    # Its CATChem block, and what a CECE block will have to set.
    for name, value in (
        ("CATCHEM_BUILD_NUOPC", "ON"),
        ("CATCHEM_TRACE_NUOPC", "OFF"),
        ("CATCHEM_BUILD_TESTING", "OFF"),
        ("ENABLE_ESMF", "ON"),
        ("CECE_BUILD_TESTING", "OFF"),
    ):
        assert f"set({name} {value} CACHE BOOL" in cmake, name
    assert places[-1] < cmake.index("set(CATCHEM_BUILD_NUOPC")
    assert 'add_subdirectory("${${_model}_DIR}" "${_model}")' in cmake
    # It fetches nothing itself and names no dependency: the models do.
    assert "FetchContent" not in cmake
    assert "Kokkos" not in cmake


def test_settings() -> None:
    # The project is the harness's: harness_commit is its version.
    assert WmTreeSettings.env_prefix == "WM_TREE_"
    assert WmTreeSettings(root_dir=Path("/x")).commit_sha() is None


# ── the section ──────────────────────────────────────────────────────────────


def test_the_section_needs_no_source_and_describes_every_key() -> None:
    section = WmTreeRunSection()
    assert (section.git_url, section.ref) == ("", "")
    assert section.order == [WmTreeModel.CECE, WmTreeModel.CATCHEM]
    assert section.cmake_args == ["-DCMAKE_BUILD_TYPE=Release"]
    assert section.targets == ["all"]
    assert section.tests.enabled is False
    for name in ("git_url", "ref", "order", "cmake_args", "targets"):
        assert WmTreeRunSection.model_fields[name].description, name


def test_order_is_the_two_models_once_each() -> None:
    swapped = WmTreeRunSection(order=["catchem", "cece"])  # type: ignore[list-item]
    assert swapped.order == [WmTreeModel.CATCHEM, WmTreeModel.CECE]
    for bad in (["cece"], ["cece", "cece"], ["cece", "catchem", "cece"], []):
        with pytest.raises(ValidationError, match="order: both cece and catchem"):
            WmTreeRunSection(order=bad)  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match="order"):
        WmTreeRunSection(order=["cece", "gocart"])  # type: ignore[list-item]


def test_a_config_without_the_two_models_fails_at_load(tmp_path: Path) -> None:
    # The Ursa template has cece and no catchem.
    path = run_config_file(
        tmp_path, overrides={"applications.wm-tree": {}}, root_dir=_ROOT
    )
    with pytest.raises(
        ValidationError,
        match=(
            r"applications\.wm-tree: needs the cece and catchem sections too "
            r"\(it builds from their checkouts\); missing: catchem"
        ),
    ):
        load_run_config(path)


def test_tests_and_the_docker_runtime_are_refused(tmp_path: Path) -> None:
    with pytest.raises(
        ValidationError,
        match=r"applications\.wm-tree: tests\.enabled: wm-tree has no tests",
    ):
        _config(tmp_path, tests={"enabled": True})
    # catchem, which a config with wm-tree must have, refuses the docker
    # runtime before this section is asked; the section says so for itself.
    (problem,) = WmTreeRunSection().runtime_problems(Runtime.DOCKER)
    assert "not the docker runtime" in problem
    assert WmTreeRunSection().runtime_problems(Runtime.SLURM) == []


# ── the build stage ──────────────────────────────────────────────────────────


def test_build_stage_configures_the_shipped_project_over_the_two_checkouts(
    app: Application, tmp_path: Path
) -> None:
    lines = _build(_config(tmp_path), app)
    assert lines[_BODY] == "echo 'build node: login'"
    assert "module load ufs_ursa.oneapi" in lines
    configure = lines.index(
        f"cmake -S {WM_TREE_CLI_CONVENTIONS.project_dir} -B {_TREE}/build {_MODELS} "
        f"-DCMAKE_BUILD_TYPE=Release {_OFF} 2>&1 | tee {_LOG}"
    )
    mkdir = lines.index(f"mkdir -p {_TREE}/build")
    # Between the two: the checkouts must be there, and agree on Kokkos.
    prepare = lines[mkdir + 1 : configure]
    assert prepare == [
        *_missing_checkout_lines(),
        *kokkos_agreement_lines(_CECE, _CATCHEM),
    ]
    # No gate of the adapter's own: the configure is followed by the build.
    assert lines[configure + 1 :] == [
        f"cmake --build {_TREE}/build --target all --parallel 8",
    ]


def _missing_checkout_lines() -> list[str]:
    lines: list[str] = []
    for name, checkout in (("cece", _CECE), ("catchem", _CATCHEM)):
        message = (
            f"{checkout}/CMakeLists.txt is missing: wm-tree builds from the "
            f"{name} checkout and clones nothing; run the {name} source stage first"
        )
        lines += [
            f"if [ ! -f {checkout}/CMakeLists.txt ]; then",
            f"  echo {shlex.quote(message)} >&2; exit 1",
            "fi",
        ]
    return lines


def test_the_run_config_gates_follow_the_configure(
    app: Application, tmp_path: Path
) -> None:
    gates = ["CECE dependency fetched sources:", "Using fetched dependency sources"]
    lines = _build(_config(tmp_path, configure_gates=gates), app)
    configure = next(i for i, line in enumerate(lines) if "cmake -S " in line)
    assert lines[configure + 1 : configure + 5] == gate_lines(_LOG, gates)
    assert lines[configure + 5].startswith("cmake --build ")


def test_a_compute_node_build_is_disconnected_and_whole(
    app: Application, tmp_path: Path
) -> None:
    config = _config(tmp_path, build_node="compute")
    job = render_stage(Stage.BUILD, config, app).attachments[".sbatch"].splitlines()
    assert "echo 'build node: compute'" in job
    assert [line for line in job if line.startswith("cmake ")] == [
        (
            f"cmake -S {WM_TREE_CLI_CONVENTIONS.project_dir} -B {_TREE}/build {_MODELS} "
            f"-DCMAKE_BUILD_TYPE=Release {_ON} 2>&1 | tee {_LOG}"
        ),
        f"cmake --build {_TREE}/build --target all --parallel 8",
    ]
    assert job[-1] == f"touch {_TREE}/build/{STAGE_CONVENTIONS.build_ok_marker}"
    assert not any(line.startswith("srun ") for line in job)
    # Both test stacks are off in the project: there is no login-node finish.
    assert render_build_finish(config, app) is None


def test_order_and_the_section_arguments_reach_the_configure(
    app: Application, tmp_path: Path
) -> None:
    args = ["-DCMAKE_BUILD_TYPE=Release", "-DCATCHEM_BUILD_MUSICA=ON"]
    config = _config(tmp_path, order=["catchem", "cece"], cmake_args=args)
    (configure,) = [line for line in _build(config, app) if "cmake -S " in line]
    assert (
        f"-DCATCHEM_DIR={_CATCHEM} '-DWM_TREE_ORDER=CATCHEM;CECE' "
        f"-DCMAKE_BUILD_TYPE=Release -DCATCHEM_BUILD_MUSICA=ON {_OFF}"
    ) in configure


def test_the_checkouts_are_the_other_two_applications_own(
    app: Application, tmp_path: Path
) -> None:
    # A clone_dir is honoured: the adapter never builds a checkout path itself.
    path = run_config_file(
        tmp_path,
        overrides={
            "applications.cece.clone_dir": "/elsewhere/cece-src",
            "applications.catchem": _CATCHEM_SECTION,
            "applications.wm-tree": {"modulefile": "ufs_ursa.oneapi"},
        },
        root_dir=_ROOT,
    )
    (configure,) = [
        line for line in _build(load_run_config(path), app) if "cmake -S " in line
    ]
    assert f"-DCECE_DIR=/elsewhere/cece-src -DCATCHEM_DIR={_CATCHEM} " in configure
    # And so is the toolchain's directory.
    kokkos = run_config_file(
        tmp_path,
        "ursa-kokkos.yaml",
        overrides={"applications.wm-tree": {}},
        root_dir=_ROOT,
    )
    config = load_run_config(kokkos).for_toolchain("gnu")
    (configure,) = [line for line in _build(config, app) if "cmake -S " in line]
    assert f"-B {_ROOT}/gnu/wm-tree/build " in configure
    assert (
        f"-DCECE_DIR={_ROOT}/gnu/CECE -DCATCHEM_DIR={_ROOT}/gnu/CATChem " in configure
    )
    assert '-DMPIEXEC_EXECUTABLE="$(command -v srun)"' in configure


def test_it_has_a_build_stage_and_nothing_else(
    app: Application, tmp_path: Path
) -> None:
    config = _config(tmp_path)
    for stage in (Stage.SOURCE, Stage.TEST, Stage.DATA):
        with pytest.raises(
            ValueError, match=f"wm-tree takes no part in the {stage.value} stage"
        ):
            render_stage(stage, config, app)
    section = config.applications["wm-tree"]
    with pytest.raises(ValueError, match="is not the adapter's"):
        app.stage_lines(Stage.SOURCE, config, section)


# ── one Kokkos for one tree ──────────────────────────────────────────────────


def _manifest(checkout: Path, kokkos: str | None) -> None:
    (checkout / "deps").mkdir(parents=True)
    rows = ["arborx https://example.invalid/arborx.git v2.1 aaaa"]
    if kokkos is not None:
        rows.insert(0, f"kokkos https://example.invalid/kokkos.git 5.1.1 {kokkos}")
    (checkout / "deps" / "manifest.txt").write_text("\n".join(rows) + "\n")


def _agreement(cece: Path, catchem: Path) -> subprocess.CompletedProcess[str]:
    script = "\n".join(["set -euo pipefail", *kokkos_agreement_lines(cece, catchem)])
    return subprocess.run(
        ["/bin/bash", "-c", script], capture_output=True, text=True, check=False
    )


def test_the_two_manifests_must_name_one_kokkos(tmp_path: Path) -> None:
    cece, catchem = tmp_path / "my cece", tmp_path / "catchem"
    _manifest(cece, "1111")
    _manifest(catchem, "1111")
    done = _agreement(cece, catchem)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "kokkos fetched: cece 1111, catchem 1111"


def test_two_different_kokkos_commits_fail_with_both(tmp_path: Path) -> None:
    cece, catchem = tmp_path / "cece", tmp_path / "catchem"
    _manifest(cece, "1111")
    _manifest(catchem, "2222")
    done = _agreement(cece, catchem)
    assert done.returncode == 1
    assert "cece fetched kokkos 1111 and catchem 2222" in done.stderr
    assert "one tree builds one Kokkos" in done.stderr


@pytest.mark.parametrize("fetched", ["neither", "cece", "catchem", "no-row"])
def test_nothing_to_compare_is_not_a_failure(tmp_path: Path, fetched: str) -> None:
    # Where the stack has the packages nothing is fetched, and a model
    # whose table has no kokkos row has nothing to disagree about.
    cece, catchem = tmp_path / "cece", tmp_path / "catchem"
    cece.mkdir()
    catchem.mkdir()
    if fetched in ("cece", "no-row"):
        _manifest(cece, "1111")
    if fetched == "catchem":
        _manifest(catchem, "2222")
    if fetched == "no-row":
        _manifest(catchem, None)
    done = _agreement(cece, catchem)
    assert done.returncode == 0, done.stderr
    assert "not fetched" in done.stdout
