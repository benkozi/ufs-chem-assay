"""`fetch_deps` on the CECE and CATChem sections: the source stage runs the
model's own fetch script, which leaves dependency sources in the checkout's
deps/; the build passes nothing that names them (each model's CMake reads its
deps/ by itself, as it will inside the weather model) and instead requires,
with a configure gate, that the configure did read them."""

import shlex
import subprocess
from pathlib import Path

import pytest
from pydantic import ValidationError

from applications.base import Application, Stage
from applications.catchem.cli import CatchemRunSection
from applications.cece.cli import CeceRunSection
from applications.registry import get_application
from cli.run_config import RunConfig
from cli.stages import fetch_deps_lines, render_build_finish, render_stage
from platforms import Platform
from tests.ufs_chem_assay.run_configs import load_run_config, run_config_file

_CECE = get_application("cece")
_CATCHEM = get_application("catchem")
_ROOT = Path("/scratch/ursa-run")
_ON = "-DFETCHCONTENT_FULLY_DISCONNECTED=ON"
_OFF = "-DFETCHCONTENT_FULLY_DISCONNECTED=OFF"
_CECE_ARGS = "-DCMAKE_BUILD_TYPE=Debug -DENABLE_ESMF=ON"
_CECE_TESTED: dict[str, object] = {
    "applications.cece.cmake_args": _CECE_ARGS.split(),
    "applications.cece.targets": ["all"],
    "applications.cece.tests": {"enabled": True},
}
_CATCHEM_ARGS = (
    "-DCMAKE_BUILD_TYPE=Debug -DCATCHEM_ENABLE_KOKKOS=ON "
    "-DCATCHEM_BUILD_MUSICA=ON -DCATCHEM_BUILD_NUOPC=ON"
)
_CATCHEM_SECTION: dict[str, object] = {
    "git_url": "git@github.com:ufs-community/CATChem.git",
    "ref": "develop",
    "modulefile": "ufs_ursa.oneapi",
    "modulepath": ["modulefiles", "/envs/stack/modules/Core"],
}


def _cece(tmp_path: Path, **overrides: object) -> RunConfig:
    """The Ursa template, CECE with fetch_deps on unless overridden."""
    return load_run_config(
        run_config_file(
            tmp_path,
            overrides={"applications.cece.fetch_deps": True, **overrides},
            root_dir=_ROOT,
        )
    )


def _catchem(tmp_path: Path, **section: object) -> RunConfig:
    """The Ursa template with a CATChem section, fetch_deps on unless given."""
    return load_run_config(
        run_config_file(
            tmp_path,
            overrides={
                "applications.catchem": {
                    **_CATCHEM_SECTION,
                    "fetch_deps": True,
                    **section,
                }
            },
            root_dir=_ROOT,
        )
    )


def _lines(config: RunConfig, stage: Stage, app: Application) -> list[str]:
    return render_stage(stage, config, app).text.splitlines()


def _gate(pattern: str, log: str) -> str:
    return (
        f"grep -Eq {shlex.quote(pattern)} {log} || "
        f"{{ echo {shlex.quote('configure gate failed: ' + pattern)} >&2; exit 1; }}"
    )


def _starting(lines: list[str], prefix: str) -> list[int]:
    return [index for index, line in enumerate(lines) if line.startswith(prefix)]


# ── the key ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("model", [CeceRunSection, CatchemRunSection])
def test_fetch_deps_is_off_by_default_and_described(
    model: type[CeceRunSection] | type[CatchemRunSection],
) -> None:
    field = model.model_fields["fetch_deps"]
    assert field.default is False
    assert field.description


def test_only_the_two_models_with_a_script_take_the_key(tmp_path: Path) -> None:
    path = run_config_file(
        tmp_path,
        "gaea-c7.yaml",
        overrides={"applications.ufs-chem-coupling-protos.fetch_deps": True},
        root_dir=_ROOT,
    )
    with pytest.raises(ValidationError, match="fetch_deps"):
        load_run_config(path)


# ── the shared source-stage lines ────────────────────────────────────────────


def test_fetch_deps_lines_run_the_script_and_print_the_manifest() -> None:
    missing = (
        "scripts/fetch_deps.sh is not in /clone: fetch_deps needs a commit that "
        "has the script"
    )
    assert fetch_deps_lines(Path("/clone"), "scripts/fetch_deps.sh") == [
        "if [ ! -f /clone/scripts/fetch_deps.sh ]; then",
        f"  echo '{missing}' >&2; exit 1",
        "fi",
        "bash /clone/scripts/fetch_deps.sh",
        "cat /clone/deps/manifest.txt",
    ]


def test_fetch_deps_lines_run(tmp_path: Path) -> None:
    checkout = tmp_path / "my clone"
    script = "\n".join(
        ["set -euo pipefail", *fetch_deps_lines(checkout, "util/fetch_deps.sh")]
    )

    def run() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/bash", "-c", script], capture_output=True, text=True, check=False
        )

    # A commit from before the script: the stage says which file it wanted.
    checkout.mkdir()
    done = run()
    assert done.returncode == 1
    assert f"util/fetch_deps.sh is not in {checkout}" in done.stderr
    # With it, the manifest it wrote is in the stage log.
    (checkout / "util").mkdir()
    (checkout / "util" / "fetch_deps.sh").write_text(
        'cd "$(dirname "$0")/.." && mkdir -p deps && echo "kokkos URL 5.1.1 abc" '
        "> deps/manifest.txt\n"
    )
    done = run()
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines()[-1] == "kokkos URL 5.1.1 abc"


# ── CECE ─────────────────────────────────────────────────────────────────────


def test_cece_source_stage_fetches_after_the_clone_and_its_guard(
    tmp_path: Path,
) -> None:
    config = _cece(tmp_path)
    clone = config.checkout_dir(_CECE)
    lines = _lines(config, Stage.SOURCE, _CECE)
    fetch = fetch_deps_lines(clone, "scripts/fetch_deps.sh")
    assert lines[-len(fetch) :] == fetch
    assert lines[-len(fetch) - 1] == f"git -C {clone} log -1 --oneline"
    # Off (the template as shipped): nothing of it.
    without = _cece(tmp_path, **{"applications.cece.fetch_deps": False})
    off = _lines(without, Stage.SOURCE, _CECE)
    assert off == lines[: -len(fetch)]


def test_cece_login_build_gates_on_the_fetched_sources(tmp_path: Path) -> None:
    config = _cece(tmp_path)
    clone = config.checkout_dir(_CECE)
    log = f"{clone}/build/configure.log"
    lines = _lines(config, Stage.BUILD, _CECE)
    # No argument names the sources. The one argument says this node has a
    # network, whatever an earlier compute-node configure left in the cache.
    configure = lines.index(
        f"cmake -S {clone} -B {clone}/build -DCMAKE_BUILD_TYPE=Release {_OFF} "
        f"2>&1 | tee {log}"
    )
    gate = lines.index(_gate("CECE dependency fetched sources:", log))
    assert configure < gate < _starting(lines, "cmake --build")[0]
    assert not any("-C " in line or "deps" in line for line in lines)


def test_cece_compute_build_is_disconnected_and_the_finish_is_not(
    tmp_path: Path,
) -> None:
    config = _cece(
        tmp_path, **{"applications.cece.build_node": "compute", **_CECE_TESTED}
    )
    clone = config.checkout_dir(_CECE)
    log = f"{clone}/build/configure.log"
    finish_log = f"{clone}/build/configure-finish.log"
    job = render_stage(Stage.BUILD, config, _CECE).attachments[".sbatch"].splitlines()
    finish_script = render_build_finish(config, _CECE)
    assert finish_script is not None
    finish = finish_script.text.splitlines()
    (probe_configure,) = _starting(job, "cmake -S ")
    (probe_build,) = _starting(job, "cmake --build ")
    (finish_configure,) = _starting(finish, "cmake -S ")
    (finish_build,) = _starting(finish, "cmake --build ")
    # Anything the script did not fetch stops the compute-node configure at
    # once; the login-node finish fetches GTest and RapidCheck, as before.
    assert job[probe_configure] == (
        f"cmake -S {clone} -B {clone}/build {_CECE_ARGS} "
        f"-DCECE_BUILD_TESTING=OFF {_ON} 2>&1 | tee {log}"
    )
    assert finish[finish_configure] == (
        f"cmake -S {clone} -B {clone}/build {_CECE_ARGS} "
        f"-DCECE_BUILD_TESTING=ON {_OFF} 2>&1 | tee {finish_log}"
    )
    # The gate after each configure, against its own log.
    fetched_probe = _gate("CECE dependency fetched sources:", log)
    assert probe_configure < job.index(fetched_probe) < probe_build
    assert job.index(_gate("CECE dependency ESMF: system", log)) < job.index(
        fetched_probe
    )
    fetched_finish = _gate("CECE dependency fetched sources:", finish_log)
    assert finish_configure < finish.index(fetched_finish) < finish_build


def test_cece_without_the_key_renders_as_before(tmp_path: Path) -> None:
    config = _cece(
        tmp_path,
        **{
            "applications.cece.fetch_deps": False,
            "applications.cece.build_node": "compute",
            **_CECE_TESTED,
        },
    )
    job = render_stage(Stage.BUILD, config, _CECE).attachments[".sbatch"]
    finish = render_build_finish(config, _CECE)
    assert finish is not None
    for text in (job, finish.text):
        assert "FETCHCONTENT" not in text
        assert "fetched sources" not in text
        assert "KokkosKernels" not in text


def test_cece_configures_get_no_option_of_a_dependency(tmp_path: Path) -> None:
    """The harness configures CECE as the weather model will: what a fetched
    dependency needs in order to build (and to be configured a second time,
    which the login-node finish is) is CECE's own CMake to state."""
    config = _cece(
        tmp_path, **{"applications.cece.build_node": "compute", **_CECE_TESTED}
    )
    job = render_stage(Stage.BUILD, config, _CECE).attachments[".sbatch"].splitlines()
    finish = render_build_finish(config, _CECE)
    assert finish is not None
    configures = [
        line for line in [*job, *finish.text.splitlines()] if "cmake -S " in line
    ]
    assert len(configures) == 2
    assert not any("KokkosKernels" in line for line in configures)


def test_cece_fetch_deps_is_a_native_build(tmp_path: Path) -> None:
    path = run_config_file(
        tmp_path,
        "local.yaml",
        overrides={"applications.cece.fetch_deps": True},
        root_dir=tmp_path / "runs",
    )
    with pytest.raises(
        ValidationError, match=r"applications\.cece: fetch_deps is for a native build"
    ):
        load_run_config(path, platform=Platform.LOCAL)


# ── CATChem ──────────────────────────────────────────────────────────────────


def test_catchem_source_stage_fetches_after_the_clone_and_its_guard(
    tmp_path: Path,
) -> None:
    config = _catchem(tmp_path)
    clone = config.checkout_dir(_CATCHEM)
    lines = _lines(config, Stage.SOURCE, _CATCHEM)
    fetch = fetch_deps_lines(clone, "util/fetch_deps.sh")
    assert lines[-len(fetch) :] == fetch
    off = _lines(_catchem(tmp_path, fetch_deps=False), Stage.SOURCE, _CATCHEM)
    assert off == lines[: -len(fetch)]


def test_catchem_gates_follow_the_key(tmp_path: Path) -> None:
    config = _catchem(tmp_path, configure_gates=["Found ESMF"])
    clone = config.checkout_dir(_CATCHEM)
    log = f"{clone}/build/configure.log"
    lines = _lines(config, Stage.BUILD, _CATCHEM)
    configure = lines.index(
        f"cmake -S {clone} -B {clone}/build {_CATCHEM_ARGS} {_OFF} 2>&1 | tee {log}"
    )
    # The configure read deps/, and Kokkos was not in the environment: a
    # machine that has Kokkos fails the second, which says the config is out
    # of date there.
    read = lines.index(_gate("Using fetched dependency sources", log))
    fetched = lines.index(_gate("fetching and building Kokkos", log))
    assert configure < read < fetched < lines.index(_gate("Found ESMF", log))
    assert not any("Using system Kokkos" in line for line in lines)
    # Off: the environment's Kokkos is required, as before.
    off = _lines(_catchem(tmp_path, fetch_deps=False), Stage.BUILD, _CATCHEM)
    assert _gate("Using system Kokkos", log) in off
    assert not any("FETCHCONTENT" in line or "fetch" in line for line in off)


def test_catchem_musica_builds_on_a_compute_node_with_fetched_sources(
    tmp_path: Path,
) -> None:
    # Without the key MUSICA needs the network at configure time (the rule
    # and its message are unchanged); with it the five sources are on disk.
    with pytest.raises(ValidationError, match="needs the network at configure time"):
        _catchem(tmp_path, fetch_deps=False, build_node="compute")
    config = _catchem(tmp_path, build_node="compute", tests={"enabled": True})
    clone = config.checkout_dir(_CATCHEM)
    log = f"{clone}/build/configure.log"
    job = (
        render_stage(Stage.BUILD, config, _CATCHEM).attachments[".sbatch"].splitlines()
    )
    # The whole build, MUSICA and the test stack included: no login-node finish.
    configure = (
        f"cmake -S {clone} -B {clone}/build {_CATCHEM_ARGS} {_ON} 2>&1 | tee {log}"
    )
    assert [line for line in job if line.startswith("cmake ")] == [
        configure,
        f"cmake --build {clone}/build --target all --parallel 8",
    ]
    assert not any(line.startswith("srun ") for line in job)
    assert render_build_finish(config, _CATCHEM) is None


def test_catchem_a_variant_on_a_compute_node_is_allowed_too(tmp_path: Path) -> None:
    builds = {"compute": {"build_node": "compute"}}
    config = _catchem(tmp_path, builds=builds).for_build("catchem", "compute")
    job = render_stage(Stage.BUILD, config, _CATCHEM).attachments[".sbatch"]
    assert _ON in job


def test_catchem_still_needs_kokkos_on(tmp_path: Path) -> None:
    with pytest.raises(
        ValidationError,
        match=r"applications\.catchem: every CATChem build needs "
        "-DCATCHEM_ENABLE_KOKKOS=ON in cmake_args: with fetch_deps it is built "
        "from the fetched source",
    ):
        _catchem(tmp_path, cmake_args=["-DCMAKE_BUILD_TYPE=Debug"])
