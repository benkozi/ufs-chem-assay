"""config/ursa-wm.yaml, as shipped: CECE and CATChem built and tested on
Ursa against the weather model's own modulefiles (fetched, unchanged), each
at one commit and against the dependency sources its own script fetched;
then both as subdirectories of one CMake tree (wm-tree)."""

import re
from pathlib import Path

import yaml
from pytest_mock import MockerFixture

from applications.base import BuildNode, MpiLauncher
from applications.registry import get_application
from cli.main import main
from cli.run_config import IDENTITY_CONVENTIONS
from cli.selectors import build_configs, toolchain_configs
from cli.sessions import current_layout
from cli.stages import render_build_finish, render_modulefiles
from tests.ufs_chem_assay.run_configs import TEMPLATES_DIR, load_run_config

_WM = TEMPLATES_DIR / "ursa-wm.yaml"
_WM_URL = "https://github.com/ufs-community/ufs-weather-model.git"
_COMMIT = re.compile(r"[0-9a-f]{40}")
_ON = "-DFETCHCONTENT_FULLY_DISCONNECTED=ON"
_OFF = "-DFETCHCONTENT_FULLY_DISCONNECTED=OFF"
_STANDARD = ["--stage=source", "--stage=build", "--stage=test"]


def test_the_wm_template_loads_as_shipped() -> None:
    config = load_run_config(_WM)
    assert config.platform.value == "ursa"
    assert list(config.toolchains) == ["oneapi", "gnu"]
    # In this order: wm-tree builds from the other two's checkouts.
    assert config.application_names == ["cece", "catchem", "wm-tree"]
    raw = yaml.safe_load(_WM.read_text())
    for name, toolchain in config.toolchains.items():
        # The weather model's own file for this compiler, fetched from the
        # authoritative repository; nothing of the harness's is on the path,
        # and nothing is pinned over what the file pins.
        assert toolchain.modulefile == f"ufs_ursa.{name}"
        repo = toolchain.modulefiles_repo
        assert repo is not None
        assert (repo.git_url, repo.ref) == (_WM_URL, "develop")
        assert repo.subdir == Path("modulefiles")
        assert raw["toolchains"][name]["modulepath"] == []
        assert toolchain.module_env == {}
        assert toolchain.configure_gates == []
    assert config.toolchains["oneapi"].mpi_launcher is MpiLauncher.MPIEXEC
    assert config.toolchains["gnu"].mpi_launcher is MpiLauncher.SRUN
    for build in toolchain_configs(config, ["all"]):
        assert build.modulefiles_dir is not None
        fetched = build.modulefiles_dir / "modulefiles"
        built = [
            (name, variant.applications[name])
            for name in build.applications
            for variant in build_configs(build, get_application(name), None)
        ]
        # One build of each: CATChem is not the two variants of the other
        # templates, because fetch_deps lets MUSICA build on a compute node.
        assert [(n, s.build_name) for n, s in built] == [
            ("cece", None),
            ("catchem", None),
            ("wm-tree", None),
        ]
        for name, section in built:
            assert section.modulefile == f"ufs_ursa.{build.toolchain}", name
            assert section.modulepath == [fetched], name
            assert section.build_node is BuildNode.COMPUTE, name
        cece = build.applications["cece"]
        catchem = build.applications["catchem"]
        tree = build.applications["wm-tree"]
        for section in (cece, catchem):
            # One commit each, in full: a run is of these two commits.
            assert _COMMIT.fullmatch(section.ref), section.ref
            assert section.model_dump()["fetch_deps"] is True
            assert "-DCMAKE_BUILD_TYPE=Debug" in section.build_flags()
            assert section.tests.enabled is True
        assert "-DENABLE_ESMF=ON" in cece.build_flags()
        # The premise of the file: the environment has none of these.
        assert cece.configure_gates == [
            "CECE dependency Kokkos: FetchContent",
            "CECE dependency mdspan: bundled with fetched Kokkos",
            "CECE dependency yaml-cpp: submodule",
        ]
        assert cece.build_minutes == 20
        assert (cece.tests.ntasks, cece.tests.cpus, cece.tests.minutes) == (24, 2, 15)
        assert cece.tests.env["PIP_NO_INDEX"] == "1"
        assert {
            "-DCATCHEM_ENABLE_KOKKOS=ON",
            "-DCATCHEM_BUILD_MUSICA=ON",
            "-DCATCHEM_BUILD_NUOPC=ON",
        } <= set(catchem.build_flags())
        # The environment has no yaml-cpp: CATChem keeps its vendored copy.
        assert not any("YAML_CPP" in flag for flag in catchem.build_flags())
        assert catchem.configure_gates == []  # the adapter's own, under the key
        assert catchem.build_minutes == 30
        assert (catchem.tests.ntasks, catchem.tests.cpus) == (1, 8)
        assert catchem.tests.env["OMP_PROC_BIND"] == "false"
        # The one-tree build: CECE first, as a Release build with what the
        # weather model's compile will turn on; build only.
        assert tree.model_dump()["order"] == ["cece", "catchem"]
        assert tree.build_flags()[:3] == [
            "-DCMAKE_BUILD_TYPE=Release",
            "-DCATCHEM_ENABLE_KOKKOS=ON",
            "-DCATCHEM_BUILD_MUSICA=ON",
        ]
        # Each model read its own deps/, CECE built its libraries the way a
        # host's components are built (shared, they do not link in this tree
        # with the Intel compilers), and the tree's one yaml-cpp, CECE's, is
        # in a namespace of its own (in YAML it collides with the copy inside
        # the static ESMF).
        assert tree.configure_gates == [
            "CECE dependency fetched sources:",
            "Using fetched dependency sources",
            "CECE libraries: STATIC",
            "CECE yaml-cpp namespace: cece_yaml",
        ]
        assert tree.build_minutes == 30
        assert tree.tests.enabled is False
    assert config.slurm is not None
    assert (config.slurm.account, config.slurm.qos, config.slurm.partition) == (
        "epic",
        "debug",
        "u1-compute",
    )
    assert config.sessions == {}  # no driver session: builds and unit tests only
    text = _WM.read_text()
    assert not any(line.startswith("root_dir:") for line in text.splitlines())
    for needle in (
        '--config-file=config/ursa-wm.yaml --application "cece catchem"',
        "--toolchain all --stage source --stage build --stage test",
        "ufs-chem-assay watch --only tests",
        "ufs-chem-assay report --only tests",
        "--application wm-tree --toolchain all --stage build",
        "docs/wm-runbook.md",
    ):
        assert needle in text, needle


def test_the_wm_template_renders_the_standard_run(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    tick = mocker.patch("cli.commands.run.tick_graph")
    root = tmp_path / "root"
    command = ["run", f"--config-file={_WM}", f"--root-dir={root}", "--dry-run"]
    assert (
        main([*command, "--application", "cece catchem", "--toolchain=all", *_STANDARD])
        == 0
    )
    tick.assert_not_called()
    scripts = current_layout(root).scripts_dir
    assert sorted(p.name for p in scripts.glob("*.sh")) == sorted(
        [
            *(f"00-modulefiles-{tc}.sh" for tc in ("oneapi", "gnu")),
            *(f"02-build-finish-cece-{tc}.sh" for tc in ("oneapi", "gnu")),
            *(
                f"{slot}-{stage}-{name}-{toolchain}.sh"
                for toolchain in ("oneapi", "gnu")
                for name in ("cece", "catchem")
                for slot, stage in (("01", "source"), ("02", "build"), ("04", "test"))
            ),
        ]
    )
    assert len(list(scripts.glob("02-build-*.sbatch"))) == 4
    assert len(list(scripts.glob("04-test-*.sbatch"))) == 4
    config = load_run_config(_WM, root_dir=root)
    for toolchain in ("oneapi", "gnu"):
        tree = root / toolchain
        fetched = tree / "ufs-weather-model"
        use = f"module use {fetched}/modulefiles"
        load = f"module load ufs_ursa.{toolchain}"
        tc_config = config.for_toolchain(toolchain)
        mf = render_modulefiles(tc_config)
        assert mf is not None
        assert mf.name == f"modulefiles-{toolchain}"
        assert f"{_WM_URL} {fetched}" in mf.text
        assert f"git -C {fetched} fetch --depth 1 origin develop" in mf.text
        assert f"if [ ! -f {fetched}/modulefiles/ufs_ursa.{toolchain}.lua ]" in mf.text
        for name, checkout, script in (
            ("cece", tree / "CECE", "scripts/fetch_deps.sh"),
            ("catchem", tree / "CATChem", "util/fetch_deps.sh"),
        ):
            section = config.applications[name]
            source = (scripts / f"01-source-{name}-{toolchain}.sh").read_text()
            assert section.ref in source
            assert f"{checkout}/{script}" in source
            build = (scripts / f"02-build-{name}-{toolchain}.sbatch").read_text()
            module_lines = [
                line for line in build.splitlines() if line.startswith("module ")
            ]
            # Only the fetched directory: the harness's own modulefiles/ has
            # files of the same names for another environment.
            assert module_lines == ["module purge", use, load, "module list"]
            assert str(IDENTITY_CONVENTIONS.harness_root / "modulefiles") not in build
            job = (scripts / f"04-test-{name}-{toolchain}.sbatch").read_text()
            assert use in job
            assert load in job
        cece = (scripts / f"02-build-cece-{toolchain}.sbatch").read_text().splitlines()
        for directive in (
            "#SBATCH -A epic",
            "#SBATCH -q debug",
            "#SBATCH -p u1-compute",
            "#SBATCH -N 1",
            "#SBATCH -n 1",
            "#SBATCH -c 8",
            "#SBATCH --time=20",
        ):
            assert directive in cece, directive
        probe = [line for line in cece if line.startswith("cmake ")]
        assert [line.split()[:2] for line in probe] == [
            ["cmake", "-S"],
            ["cmake", "--build"],
        ]
        # The compute node has no network: the test stack off, and nothing
        # may be fetched. The login-node finish may fetch the test stack.
        assert "-DCECE_BUILD_TESTING=OFF" in probe[0]
        assert _ON in probe[0]
        finish_script = render_build_finish(tc_config, get_application("cece"))
        assert finish_script is not None
        finish_lines = finish_script.text.splitlines()
        (finish,) = [line for line in finish_lines if line.startswith("cmake -S ")]
        assert "-DCECE_BUILD_TESTING=ON" in finish
        assert _OFF in finish
        expected_cece_gates = [
            "CECE dependency ESMF: system",
            "CECE dependency fetched sources:",
            "CECE dependency Kokkos: FetchContent",
            "CECE dependency mdspan: bundled with fetched Kokkos",
            "CECE dependency yaml-cpp: submodule",
        ]
        for lines in (cece, finish_lines):
            gates = [line for line in lines if line.startswith("grep -Eq ")]
            assert [gate.split("'")[1] for gate in gates] == expected_cece_gates
        catchem = (
            (scripts / f"02-build-catchem-{toolchain}.sbatch").read_text().splitlines()
        )
        assert "#SBATCH --time=30" in catchem
        (configure, _compile) = [line for line in catchem if line.startswith("cmake ")]
        # The whole build on the compute node, MUSICA included.
        assert "-DCATCHEM_BUILD_MUSICA=ON" in configure
        assert _ON in configure
        assert render_build_finish(tc_config, get_application("catchem")) is None
        gates = [line for line in catchem if line.startswith("grep -Eq ")]
        assert [gate.split("'")[1] for gate in gates] == [
            "Using fetched dependency sources",
            "fetching and building Kokkos",
        ]
    oneapi = (scripts / "02-build-cece-oneapi.sbatch").read_text()
    assert "which mpiicx mpiicpx mpiifx cmake ctest" in oneapi
    assert "-DCMAKE_CXX_FLAGS=-fp-model=precise" in oneapi
    assert "MPIEXEC" not in oneapi
    gnu = (scripts / "02-build-cece-gnu.sbatch").read_text()
    assert "which mpicc mpic++ mpifort cmake ctest" in gnu
    assert '-DMPIEXEC_EXECUTABLE="$(command -v srun)"' in gnu
    assert "fp-model" not in gnu
    sbatch = (scripts / "04-test-cece-oneapi.sbatch").read_text().splitlines()
    for directive in (
        "#SBATCH -A epic",
        "#SBATCH -q debug",
        "#SBATCH -p u1-compute",
        "#SBATCH -n 24",  # CECE's corner-ring tests launch up to 24 ranks
        "#SBATCH -c 2",
        "#SBATCH --time=15",
    ):
        assert directive in sbatch, directive
    assert "export PIP_NO_INDEX=1" in sbatch
    assert "export I_MPI_HYDRA_BOOTSTRAP=fork" in sbatch


def test_the_wm_template_renders_the_one_tree_build(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    # By name, after the standard run: it clones and fetches nothing, and a
    # failure of it is a finding about the two models in one tree.
    tick = mocker.patch("cli.commands.run.tick_graph")
    root = tmp_path / "root"
    command = ["run", f"--config-file={_WM}", f"--root-dir={root}", "--dry-run"]
    assert (
        main([*command, "--application=wm-tree", "--toolchain=all", "--stage=build"])
        == 0
    )
    tick.assert_not_called()
    scripts = current_layout(root).scripts_dir
    assert sorted(p.name for p in scripts.glob("*.sh")) == [
        "02-build-wm-tree-gnu.sh",
        "02-build-wm-tree-oneapi.sh",
    ]
    for toolchain in ("oneapi", "gnu"):
        tree = root / toolchain
        build = (scripts / f"02-build-wm-tree-{toolchain}.sbatch").read_text()
        assert f"module use {tree}/ufs-weather-model/modulefiles" in build
        assert f"module load ufs_ursa.{toolchain}" in build
        assert "#SBATCH --time=30" in build
        (configure, _compile) = [
            line for line in build.splitlines() if line.startswith("cmake ")
        ]
        assert f"-B {tree}/wm-tree/build " in configure
        assert f"-DCECE_DIR={tree}/CECE -DCATCHEM_DIR={tree}/CATChem " in configure
        assert "'-DWM_TREE_ORDER=CECE;CATCHEM'" in configure
        for flag in (
            "-DCMAKE_BUILD_TYPE=Release",
            "-DCATCHEM_ENABLE_KOKKOS=ON",
            "-DCATCHEM_BUILD_MUSICA=ON",
            _ON,
        ):
            assert flag in configure, flag
        gates = [line for line in build.splitlines() if line.startswith("grep -Eq ")]
        assert [gate.split("'")[1] for gate in gates] == [
            "CECE dependency fetched sources:",
            "Using fetched dependency sources",
            "CECE libraries: STATIC",
            "CECE yaml-cpp namespace: cece_yaml",
        ]
    # With every application selected the tree is built after the two models,
    # and takes no part in the source and test stages.
    everything = tmp_path / "all"
    assert (
        main(
            [
                "run",
                f"--config-file={_WM}",
                f"--root-dir={everything}",
                "--application=all",
                "--toolchain=oneapi",
                *_STANDARD,
                "--dry-run",
            ]
        )
        == 0
    )
    assert sorted(
        p.name for p in current_layout(everything).scripts_dir.glob("*wm-tree*")
    ) == [
        "02-build-wm-tree-oneapi.sbatch",
        "02-build-wm-tree-oneapi.sh",
    ]
