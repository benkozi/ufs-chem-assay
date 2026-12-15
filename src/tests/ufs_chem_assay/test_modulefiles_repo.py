"""A toolchain's modulefiles fetched from a repository
(`toolchains.<name>.modulefiles_repo`): a sparse checkout of one directory
of the authoritative repository, brought to its ref by every source stage,
and `module use`d by the build stage and the test job."""

import os
import subprocess
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from applications.base import ModulefilesRepo, Stage, ToolchainSection
from applications.registry import get_application
from cli.run_config import IDENTITY_CONVENTIONS, RunConfig
from cli.stages import modulefiles_lines, render_modulefiles, render_stage
from tests.ufs_chem_assay.run_configs import (
    TOOLCHAIN_OVERRIDES,
    load_run_config,
    run_config_file,
)

_CECE = get_application("cece")
_ROOT = Path("/scratch/ursa-run")
_URL = "https://github.com/ufs-community/ufs-weather-model.git"
_REPO: dict[str, object] = {"git_url": _URL, "ref": "develop"}
_DIR = _ROOT / "oneapi" / "ufs-weather-model"
_TESTED: dict[str, object] = {
    "applications.cece.cmake_args": ["-DCMAKE_BUILD_TYPE=Debug", "-DENABLE_ESMF=ON"],
    "applications.cece.targets": ["all"],
    "applications.cece.tests": {"enabled": True, "ntasks": 4},
}


def _config(tmp_path: Path, **overrides: object) -> RunConfig:
    """The Ursa template under two toolchains, oneapi's modulefile fetched."""
    return load_run_config(
        run_config_file(
            tmp_path,
            overrides={
                **TOOLCHAIN_OVERRIDES,
                "toolchains.oneapi.modulefiles_repo": _REPO,
                **overrides,
            },
            root_dir=_ROOT,
        )
    )


def _lines(config: RunConfig, stage: Stage) -> list[str]:
    return render_stage(stage, config, _CECE).text.splitlines()


# ── the model ────────────────────────────────────────────────────────────────


def test_modulefiles_repo_defaults_and_descriptions() -> None:
    repo = ModulefilesRepo(git_url=_URL, ref="develop")
    assert repo.subdir == Path("modulefiles")
    assert repo.name == "ufs-weather-model"
    for field in ModulefilesRepo.model_fields.values():
        assert field.description, field
    assert ToolchainSection(modulefile="m").modulefiles_repo is None


@pytest.mark.parametrize(
    ("url", "name"),
    [
        ("https://github.com/ufs-community/ufs-weather-model.git", "ufs-weather-model"),
        ("https://github.com/ufs-community/ufs-weather-model", "ufs-weather-model"),
        ("git@github.com:ufs-community/ufs-weather-model.git", "ufs-weather-model"),
        ("file:///srv/mirrors/wm.git/", "wm"),
        ("git@host:modules.git", "modules"),
    ],
)
def test_the_checkout_is_named_after_the_repository(url: str, name: str) -> None:
    assert ModulefilesRepo(git_url=url, ref="main").name == name


@pytest.mark.parametrize("url", ["", "/", ".git", "https://host/..", "host:a b.git"])
def test_a_url_without_a_repository_name_is_refused(url: str) -> None:
    with pytest.raises(ValidationError, match="git_url"):
        ModulefilesRepo(git_url=url, ref="main")


@pytest.mark.parametrize(
    "subdir", ["/abs/modulefiles", "../modulefiles", "a/../b", "."]
)
def test_subdir_is_a_directory_inside_the_repository(subdir: str) -> None:
    with pytest.raises(ValidationError, match="subdir"):
        ModulefilesRepo(git_url=_URL, ref="main", subdir=Path(subdir))


# ── the overlay ──────────────────────────────────────────────────────────────


def test_the_fetched_directory_is_the_last_module_use(tmp_path: Path) -> None:
    config = _config(tmp_path)
    # The config as loaded is untouched: the effective config is what was written.
    assert config.toolchains["oneapi"].modulepath == [
        Path("modulefiles"),
        Path("/envs/oneapi/modules/Core"),
    ]
    assert config.modulefiles_dir is None  # no toolchain yet
    oneapi = config.for_toolchain("oneapi")
    assert oneapi.modulefiles_dir == _DIR
    # Last: `module use` prepends, so the last directory named is the first
    # Lmod searches, and the harness's own modulefiles/ holds a file of the
    # same name.
    assert oneapi.applications["cece"].modulepath == [
        Path("modulefiles"),
        Path("/envs/oneapi/modules/Core"),
        _DIR / "modulefiles",
    ]
    gnu = config.for_toolchain("gnu")  # a toolchain without the key
    assert gnu.modulefiles_dir is None
    assert gnu.applications["cece"].modulepath == [
        Path("modulefiles"),
        Path("/envs/gcc/modules/Core"),
    ]


def test_a_variant_keeps_the_fetched_directory(tmp_path: Path) -> None:
    config = _config(
        tmp_path,
        **{"applications.cece.builds": {"debug": {"cmake_args": ["-DX=1"]}}},
    ).for_toolchain("oneapi")
    variant = config.for_build("cece", "debug")
    assert variant.applications["cece"].modulepath[-1] == _DIR / "modulefiles"
    assert variant.modulefiles_dir == _DIR


def test_the_build_stage_and_the_test_job_use_the_fetched_directory(
    tmp_path: Path,
) -> None:
    repo = {**_REPO, "subdir": "modulefiles/ursa"}
    config = _config(
        tmp_path, **_TESTED, **{"toolchains.oneapi.modulefiles_repo": repo}
    ).for_toolchain("oneapi")
    block = [
        f"module use {IDENTITY_CONVENTIONS.harness_root}/modulefiles",
        "module use /envs/oneapi/modules/Core",
        f"module use {_DIR}/modulefiles/ursa",
        "module load ufs_ursa.oneapi",
    ]
    lines = _lines(config, Stage.BUILD)
    start = lines.index(block[0])
    assert lines[start : start + 4] == block
    job = render_stage(Stage.TEST, config, _CECE).attachments[".sbatch"].splitlines()
    start = job.index(block[0])
    assert job[start : start + 4] == block


def test_the_effective_config_keeps_the_key(tmp_path: Path) -> None:
    config = _config(tmp_path)
    dumped = yaml.safe_load(yaml.safe_dump(config.model_dump(mode="json")))
    assert dumped["toolchains"]["oneapi"]["modulefiles_repo"] == {
        **_REPO,
        "subdir": "modulefiles",
    }
    assert dumped["toolchains"]["gnu"]["modulefiles_repo"] is None


# ── the source stage ─────────────────────────────────────────────────────────


def test_render_modulefiles_fetches_the_one_directory_and_source_does_not(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path).for_toolchain("oneapi")
    script = render_modulefiles(config)
    assert script is not None
    assert script.name == "modulefiles-oneapi"
    lines = script.text.splitlines()
    assert lines[:3] == [
        "#!/bin/bash",
        "set -euo pipefail",
        'echo ">>> stage: modulefiles (oneapi)"',
    ]
    start = lines.index(f"if [ ! -d {_DIR}/.git ]; then")
    assert start == 3
    sparse = "--no-checkout --depth 1 --filter=blob:none --sparse"
    assert lines[start : start + 8] == [
        f"if [ ! -d {_DIR}/.git ]; then",
        f"  git clone {sparse} {_URL} {_DIR}",
        "fi",
        # An existing checkout follows git_url: the fetch is from origin.
        f"git -C {_DIR} remote set-url origin {_URL}",
        f"git -C {_DIR} sparse-checkout set modulefiles",
        f"git -C {_DIR} fetch --depth 1 origin develop",
        f"git -C {_DIR} checkout --detach FETCH_HEAD",
        # Which commit of the repository this run's environment came from.
        f"git -C {_DIR} log -1 --format='modulefiles: %H %cs %s'",
    ]
    assert f"if [ ! -f {_DIR}/modulefiles/ufs_ursa.oneapi.lua ]; then" in lines
    # Source stage no longer prepends modulefiles_lines.
    assert not any("sparse" in line for line in _lines(config, Stage.SOURCE))


def test_modulefiles_stage_is_separate_from_source_stages(tmp_path: Path) -> None:
    path = run_config_file(
        tmp_path,
        "ursa-kokkos.yaml",
        overrides={"toolchains.gnu.modulefiles_repo": _REPO},
        root_dir=_ROOT,
    )
    config = load_run_config(path).for_toolchain("gnu")
    fetch = modulefiles_lines(config)
    assert f"if [ ! -d {_ROOT}/gnu/ufs-weather-model/.git ]; then" == fetch[0]
    script = render_modulefiles(config)
    assert script is not None
    assert script.name == "modulefiles-gnu"
    assert script.text.splitlines()[3:] == fetch
    for name in ("cece", "catchem"):
        app = get_application(name)
        lines = render_stage(Stage.SOURCE, config, app).text.splitlines()
        assert not any("sparse" in line for line in lines), name


def test_no_modulefiles_lines_without_the_key(tmp_path: Path) -> None:
    config = _config(tmp_path)
    assert modulefiles_lines(config) == []  # no toolchain
    assert render_modulefiles(config) is None
    gnu = config.for_toolchain("gnu")
    assert modulefiles_lines(gnu) == []
    assert render_modulefiles(gnu) is None
    assert not any("sparse" in line for line in _lines(gnu, Stage.SOURCE))
    assert not any("sparse" in line for line in _lines(config, Stage.SOURCE))
    # Only the modulefiles stage fetches: a build run alone uses the checkout as it is.
    oneapi = config.for_toolchain("oneapi")
    assert not any("sparse" in line for line in _lines(oneapi, Stage.BUILD))


def test_a_repository_named_like_an_applications_checkout_is_refused(
    tmp_path: Path,
) -> None:
    repo = {"git_url": "git@github.com:ufs-community/CECE.git", "ref": "develop"}
    config = _config(
        tmp_path, **{"toolchains.oneapi.modulefiles_repo": repo}
    ).for_toolchain("oneapi")
    with pytest.raises(ValueError, match="is also the checkout of cece"):
        render_stage(Stage.SOURCE, config, _CECE)


# ── the lines, run ───────────────────────────────────────────────────────────


class _Origin:
    """A stand-in for the authoritative repository: two commits on main, a
    modulefiles/ directory and a second directory the checkout must not
    hold."""

    def __init__(self, parent: Path, label: str = "") -> None:
        # `label` goes into every commit: two stand-ins made in the same
        # second would otherwise have the same commits.
        self.label = label
        self.path = parent / "wm.git"
        self.path.mkdir(parents=True)
        self._git("init", "-q", "-b", "main")
        self.first = self._commit("first")
        self.second = self._commit("second")
        self.url = f"file://{self.path}"

    def _git(self, *args: str) -> str:
        identity = ["-c", "user.name=test", "-c", "user.email=test@example.invalid"]
        done = subprocess.run(
            ["git", *identity, *args],
            cwd=self.path,
            capture_output=True,
            text=True,
            check=True,
        )
        return done.stdout.strip()

    def _commit(self, text: str) -> str:
        text = f"{self.label}{text}"
        for name in ("modulefiles/ufs_x.oneapi.lua", "FV3/big.F90"):
            (self.path / name).parent.mkdir(exist_ok=True)
            (self.path / name).write_text(f"-- {text}\n")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", text)
        return self._git("rev-parse", "HEAD")

    def advance(self) -> str:
        return self._commit("third")


def _fetch(
    root: Path, origin: _Origin, ref: str, modulefile: str = "ufs_x.oneapi"
) -> subprocess.CompletedProcess[str]:
    """The modulefiles lines of a one-toolchain config rooted at `root`, run."""
    toolchain = {
        "modulefile": modulefile,
        "modulefiles_repo": {"git_url": origin.url, "ref": ref},
    }
    config = load_run_config(
        run_config_file(
            root,
            overrides={
                "toolchains": {"oneapi": toolchain},
                "applications.cece.modulefile": None,
            },
            root_dir=root / "run",
        )
    ).for_toolchain("oneapi")
    script = "\n".join(["set -euo pipefail", *modulefiles_lines(config)])
    return subprocess.run(
        ["/bin/bash", "-c", script],
        env=dict(os.environ),
        capture_output=True,
        text=True,
        check=False,
    )


def _head(checkout: Path) -> str:
    done = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=checkout,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def test_modulefiles_lines_run_check_out_the_one_directory(tmp_path: Path) -> None:
    origin = _Origin(tmp_path)
    checkout = tmp_path / "run" / "oneapi" / "wm"
    done = _fetch(tmp_path, origin, "main")
    assert done.returncode == 0, done.stderr
    assert _head(checkout) == origin.second
    assert (checkout / "modulefiles" / "ufs_x.oneapi.lua").read_text() == "-- second\n"
    assert not (checkout / "FV3").exists()  # sparse: the one directory
    assert f"modulefiles: {origin.second}" in done.stdout


def test_modulefiles_lines_run_follow_the_branch_and_take_a_commit(
    tmp_path: Path,
) -> None:
    origin = _Origin(tmp_path)
    checkout = tmp_path / "run" / "oneapi" / "wm"
    assert _fetch(tmp_path, origin, "main").returncode == 0
    third = origin.advance()
    # An existing checkout is always brought to the ref: the point of the key
    # is the environment the authoritative repository names today.
    done = _fetch(tmp_path, origin, "main")
    assert done.returncode == 0, done.stderr
    assert _head(checkout) == third
    assert (checkout / "modulefiles" / "ufs_x.oneapi.lua").read_text() == "-- third\n"
    # The same lines take a commit.
    done = _fetch(tmp_path, origin, origin.first)
    assert done.returncode == 0, done.stderr
    assert _head(checkout) == origin.first
    assert (checkout / "modulefiles" / "ufs_x.oneapi.lua").read_text() == "-- first\n"


def test_modulefiles_lines_run_follow_git_url_to_another_repository_of_the_name(
    tmp_path: Path,
) -> None:
    # A fork has the repository's name, so it has the same checkout. Without
    # the remote moved, the second fetch would be from the first repository:
    # its commit under the fork's name, or a failure on a fork-only ref.
    origin = _Origin(tmp_path)
    fork = _Origin(tmp_path / "fork", label="fork ")
    checkout = tmp_path / "run" / "oneapi" / "wm"
    assert _fetch(tmp_path, origin, "main").returncode == 0
    assert _head(checkout) == origin.second
    done = _fetch(tmp_path, fork, "main")
    assert done.returncode == 0, done.stderr
    assert _head(checkout) == fork.second != origin.second
    modulefile = checkout / "modulefiles" / "ufs_x.oneapi.lua"
    assert modulefile.read_text() == "-- fork second\n"
    assert f"modulefiles: {fork.second}" in done.stdout
    # And back: the remote is whatever the run config names now.
    done = _fetch(tmp_path, origin, "main")
    assert done.returncode == 0, done.stderr
    assert _head(checkout) == origin.second
    assert modulefile.read_text() == "-- second\n"


def test_modulefiles_lines_run_fail_when_the_modulefile_is_not_there(
    tmp_path: Path,
) -> None:
    origin = _Origin(tmp_path)
    done = _fetch(tmp_path, origin, "main", modulefile="ufs_y.oneapi")
    assert done.returncode == 1
    for expected in ("ufs_y.oneapi", "modulefiles", origin.url, "main"):
        assert expected in done.stderr
