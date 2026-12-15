"""RunConfig: the one YAML file `ufs-chem-assay run` assembles a run from —
the applications map, the mirror of every setting, overrides, precedence."""

import re
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from applications.base import (
    ApplicationRunSection,
    ApplicationSettings,
    BuildNode,
    TestsSection,
)
from applications.cece.cli import CeceRunSection
from applications.monetio.cli import MonetioRunSection
from applications.registry import REGISTRY, get_application
from cli.run_config import (
    IDENTITY_CONVENTIONS,
    BaselinesSection,
    DataSection,
    HarnessSection,
    ResolvedSession,
    RunConfig,
    SlurmSection,
)
from cli.stages import STAGE_CONVENTIONS, settings_mirror_fields
from platforms import ModuleInit, Platform, Runtime
from settings import Settings
from tests.ufs_chem_assay.run_configs import (
    REMOVE,
    TEMPLATES_DIR,
    load_run_config,
    run_config_file,
    uncommented_sessions,
)
from tests.ufs_chem_assay.stubs import stub_application


def test_ursa_template_loads() -> None:
    config = load_run_config(TEMPLATES_DIR / "ursa.yaml")
    assert config.platform is Platform.URSA
    assert config.runtime is Runtime.SLURM
    assert config.application_names == ["cece"]
    cece = config.applications["cece"]
    assert isinstance(cece, CeceRunSection)
    assert cece.modulefile == "cece_ursa.intelllvm"
    assert config.checkout_dir(get_application("cece")) == config.root_dir / "CECE"
    assert config.slurm is not None
    assert config.slurm.account == "epic"
    assert config.slurm.sbatch_args == "-A epic -q debug -p u1-compute -N 1 -n 1 -c 8"
    assert config.harness.launcher == ""  # ignored under slurm; not set by the template
    assert config.harness.dask_nworkers == 2  # analysis runs on the login node
    assert config.uv_cache_dir == config.root_dir / "uv-cache"
    assert config.cartopy_data_dir == config.root_dir / "cartopy"


def test_local_template_loads_and_runs_directly() -> None:
    config = load_run_config(TEMPLATES_DIR / "local.yaml")
    assert config.platform is Platform.LOCAL
    assert config.runtime is Runtime.DOCKER
    assert config.slurm is None
    assert config.applications["cece"].modulefile is None
    assert config.root_dir.is_absolute()  # ~ expanded


def test_cartopy_dir_is_under_the_run_root_unless_named(tmp_path: Path) -> None:
    # Like the uv cache: everything a run generates is under its root.
    default = load_run_config(run_config_file(tmp_path))
    assert default.cartopy_data_dir == default.root_dir / "cartopy"
    named = load_run_config(
        run_config_file(tmp_path, overrides={"data.cartopy_dir": "/shared/cartopy"})
    )
    assert named.cartopy_data_dir == Path("/shared/cartopy")


def test_templates_list_every_accepted_key() -> None:
    # The template is the documentation of the surface: every key of every
    # section appears, null where the default applies.
    for name in ("ursa.yaml", "local.yaml"):
        raw = yaml.safe_load(uncommented_sessions(TEMPLATES_DIR / name))
        assert set(raw["harness"]) == set(HarnessSection.model_fields), name
        assert set(raw["data"]) == set(DataSection.model_fields), name
        assert set(raw["applications"]["cece"]) == set(CeceRunSection.model_fields), (
            name
        )
        if name == "local.yaml":
            assert set(raw["applications"]["monetio"]) == set(
                MonetioRunSection.model_fields
            )
        # Every overlay names only keys its section accepts (the commented
        # exhaustive-maccity example included: it must stay valid).
        for session, overlay in (raw.get("sessions") or {}).items():
            for section, model in (
                ("harness", HarnessSection),
                ("slurm", SlurmSection),
                ("baselines", BaselinesSection),
            ):
                assert set(overlay.get(section, {})) <= set(model.model_fields), (
                    f"{name}: sessions.{session}.{section}"
                )


def test_unknown_key_rejected(tmp_path: Path) -> None:
    path = run_config_file(tmp_path, overrides={"harness.suite": "typo"})
    with pytest.raises(ValidationError, match="suite"):
        load_run_config(path)


def test_unknown_application_section_rejected(tmp_path: Path) -> None:
    path = run_config_file(
        tmp_path, overrides={"applications.geoschem": {"git_url": "u", "ref": "r"}}
    )
    with pytest.raises(ValidationError, match="unknown application 'geoschem'"):
        load_run_config(path)


def test_empty_applications_map_rejected(tmp_path: Path) -> None:
    path = run_config_file(tmp_path, overrides={"applications": {}})
    with pytest.raises(ValidationError, match="at least one application"):
        load_run_config(path)


def test_old_top_level_cece_section_rejected(tmp_path: Path) -> None:
    # The pre-map shape (`cece:` at the top level) is a removed schema.
    path = run_config_file(tmp_path, overrides={"cece": {"git_url": "u", "ref": "r"}})
    with pytest.raises(ValidationError, match="cece"):
        load_run_config(path)


def test_platform_override_beats_file() -> None:
    # The Ursa template submits only (slurm); on a laptop that key must go too.
    with pytest.raises(ValidationError, match="submit_only needs the slurm runtime"):
        load_run_config(TEMPLATES_DIR / "ursa.yaml", platform=Platform.LOCAL)
    config = load_run_config(
        TEMPLATES_DIR / "ursa.yaml",
        platform=Platform.LOCAL,
        overrides=["harness:submit_only=false"],
    )
    assert config.platform is Platform.LOCAL
    assert config.runtime is Runtime.DOCKER


def test_platform_detected_when_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = run_config_file(
        tmp_path, overrides={"platform": REMOVE, "harness.submit_only": False}
    )
    monkeypatch.setattr("platforms.socket.gethostname", lambda: "ufe04")
    assert load_run_config(path).platform is Platform.URSA
    monkeypatch.setattr("platforms.socket.gethostname", lambda: "laptop")
    assert load_run_config(path).platform is Platform.LOCAL


def test_platform_is_required_on_direct_validation() -> None:
    # Only from_yaml resolves the platform; the model itself never guesses.
    with pytest.raises(ValidationError, match="platform"):
        RunConfig.model_validate(
            {"root_dir": "/r", "applications": {"cece": {"git_url": "u", "ref": "r"}}},
            context={"resolve_application": get_application},
        )


def test_raw_sections_need_the_resolver() -> None:
    # The registry is injected (from_yaml passes it as validation context):
    # cli.run_config never imports it. Already-built sections need no resolver.
    with pytest.raises(ValidationError, match="resolver"):
        RunConfig.model_validate(
            {
                "platform": "local",
                "root_dir": "/r",
                "applications": {"cece": {"git_url": "u", "ref": "r"}},
            }
        )
    section = CeceRunSection(git_url="u", ref="r")
    config = RunConfig.model_validate(
        {"platform": "local", "root_dir": "/r", "applications": {"cece": section}}
    )
    assert config.applications["cece"] is section


def test_harness_env_numbers_become_strings(tmp_path: Path) -> None:
    path = run_config_file(
        tmp_path,
        overrides={"harness.env": {"OMP_NUM_THREADS": 8, "FI_PROVIDER": "tcp"}},
    )
    assert load_run_config(path).harness.env == {
        "OMP_NUM_THREADS": "8",
        "FI_PROVIDER": "tcp",
    }


def test_module_environment_keys_default_empty() -> None:
    for name in ("ursa.yaml", "local.yaml"):
        cece = load_run_config(TEMPLATES_DIR / name).applications["cece"]
        assert cece.modulepath == []  # the clone's own modulefiles
        assert cece.module_env == {}
        assert cece.toolchain_tools == []  # the adapter's default probe
        assert cece.configure_gates == []  # the adapter's own gates only


def test_module_environment_keys_parse(tmp_path: Path) -> None:
    path = run_config_file(
        tmp_path,
        overrides={
            "applications.cece.modulepath": ["modulefiles", "/envs/stack/modules/Core"],
            # Version pins are numbers as often as not; exported as strings.
            "applications.cece.module_env": {"kokkos_ver": 4.5, "esmf_ver": "8.8.0"},
            "applications.cece.toolchain_tools": ["mpiicx", "cmake"],
            "applications.cece.configure_gates": ["Using system Kokkos"],
        },
    )
    cece = load_run_config(path).applications["cece"]
    assert cece.modulepath == [Path("modulefiles"), Path("/envs/stack/modules/Core")]
    assert cece.module_env == {"kokkos_ver": "4.5", "esmf_ver": "8.8.0"}
    assert cece.toolchain_tools == ["mpiicx", "cmake"]
    assert cece.configure_gates == ["Using system Kokkos"]


@pytest.mark.parametrize("name", ["not a name", "1st", "a-b", ""])
def test_module_env_names_must_be_shell_identifiers(tmp_path: Path, name: str) -> None:
    # They are rendered as `export NAME=value` ahead of `module load`.
    path = run_config_file(
        tmp_path, overrides={"applications.cece.module_env": {name: "x"}}
    )
    with pytest.raises(ValidationError, match="module_env"):
        load_run_config(path)


def test_module_env_must_be_a_mapping(tmp_path: Path) -> None:
    # The settings' NAME=VALUE spelling is the environment's, not the file's.
    path = run_config_file(
        tmp_path, overrides={"applications.cece.module_env": "kokkos_ver=4.5.01"}
    )
    with pytest.raises(ValidationError, match="module_env"):
        load_run_config(path)


def test_module_init_follows_the_platform() -> None:
    ursa = load_run_config(TEMPLATES_DIR / "ursa.yaml")
    assert ursa.module_init is ModuleInit.PURGE
    gaea = load_run_config(TEMPLATES_DIR / "ursa.yaml", platform=Platform.GAEA_C6)
    assert gaea.module_init is ModuleInit.RESET
    assert gaea.runtime is Runtime.SLURM
    local = load_run_config(TEMPLATES_DIR / "local.yaml")
    assert local.module_init is ModuleInit.PURGE


# ── Build placement and the application's own tests ──────────────────────────


def test_build_placement_defaults_to_the_login_node() -> None:
    for name in ("ursa.yaml", "local.yaml"):
        config = load_run_config(TEMPLATES_DIR / name)
        assert not hasattr(config, "build_launcher")
        for section in config.applications.values():
            assert section.build_node is BuildNode.LOGIN
            assert section.build_minutes == 10
            assert section.tests.enabled is False


def test_compute_build_uses_slurm_job_args_not_build_launcher(tmp_path: Path) -> None:
    path = run_config_file(
        tmp_path,
        overrides={
            "applications.cece.build_node": "compute",
            "applications.cece.build_minutes": 15,
            "slurm.extra_args": "--clusters=c6 --mem=0",
        },
    )
    config = load_run_config(path)
    section = config.applications["cece"]
    assert section.build_node is BuildNode.COMPUTE
    assert config.slurm is not None
    assert not hasattr(config, "build_launcher")
    assert not hasattr(config.slurm, "build_launcher")
    assert config.slurm.job_args(ntasks=1, cpus=6) == (
        "-A epic -q debug -p u1-compute -N 1 -n 1 -c 6 --clusters=c6 --mem=0"
    )


def test_compute_build_needs_the_slurm_runtime(tmp_path: Path) -> None:
    # docker: the container builds; native: already inside an allocation.
    local = run_config_file(
        tmp_path, "local.yaml", overrides={"applications.cece.build_node": "compute"}
    )
    with pytest.raises(
        ValidationError, match=r"applications\.cece: build_node: compute"
    ):
        load_run_config(local)
    native = run_config_file(
        tmp_path,
        overrides={
            "applications.cece.build_node": "compute",
            "harness.runtime": "native",
            "harness.submit_only": False,
        },
    )
    with pytest.raises(
        ValidationError, match=r"needs the slurm runtime; ursa runs native"
    ):
        load_run_config(native)


def test_compute_build_needs_a_slurm_section(tmp_path: Path) -> None:
    path = run_config_file(
        tmp_path,
        overrides={
            "applications.cece.build_node": "compute",
            "slurm": REMOVE,
            "sessions": REMOVE,  # their overlays need the section too
        },
    )
    with pytest.raises(ValidationError, match="build_node: compute needs a slurm:"):
        load_run_config(path)


def test_build_minutes_must_be_positive(tmp_path: Path) -> None:
    path = run_config_file(tmp_path, overrides={"applications.cece.build_minutes": 0})
    with pytest.raises(ValidationError, match="build_minutes"):
        load_run_config(path)


def test_cece_tests_need_a_debug_build_with_esmf(tmp_path: Path) -> None:
    # The shipped template builds Release without ESMF: fine, with tests off.
    enabled: dict[str, object] = {
        "applications.cece.tests": {"enabled": True},
        "applications.cece.targets": ["all"],
    }
    with pytest.raises(ValidationError) as release:
        load_run_config(run_config_file(tmp_path, overrides=enabled))
    message = str(release.value)
    assert "tests.enabled requires" in message
    assert "missing: -DCMAKE_BUILD_TYPE=Debug, -DENABLE_ESMF=ON" in message
    debug_only: dict[str, object] = {
        **enabled,
        "applications.cece.cmake_args": ["-DCMAKE_BUILD_TYPE=Debug"],
    }
    with pytest.raises(ValidationError, match="missing: -DENABLE_ESMF=ON"):
        load_run_config(run_config_file(tmp_path, overrides=debug_only))
    both: dict[str, object] = {
        **enabled,
        "applications.cece.cmake_args": [
            "-DENABLE_ESMF=ON",
            "-DCMAKE_BUILD_TYPE=Debug",
        ],
    }
    cece = load_run_config(run_config_file(tmp_path, overrides=both)).applications[
        "cece"
    ]
    assert cece.tests.enabled is True


def test_cece_test_rules_follow_the_runtime_and_the_targets(tmp_path: Path) -> None:
    # Under docker the container build script owns the configure: cmake_args
    # is unused there, so the Debug / ESMF rule does not apply.
    local = run_config_file(
        tmp_path,
        "local.yaml",
        overrides={
            "applications.cece.tests": {"enabled": True},
            "applications.cece.targets": ["all"],
        },
    )
    assert load_run_config(local).applications["cece"].tests.enabled is True
    # Everywhere, the test stack is part of `all`.
    driver_only = run_config_file(
        tmp_path, "local.yaml", overrides={"applications.cece.tests": {"enabled": True}}
    )
    with pytest.raises(
        ValidationError, match=r"applications\.cece: tests\.enabled requires `all`"
    ):
        load_run_config(driver_only)


def test_tests_section_defaults_and_validation() -> None:
    assert TestsSection().model_dump() == {
        "enabled": False,
        "labels": None,
        "filter": None,
        "parallel": None,
        "ntasks": 1,
        "cpus": 8,
        "minutes": 5,
        "env": {},
        "capture": [],
    }
    # Each capture pattern is a regular expression, refused by name when it
    # is not one.
    assert TestsSection(capture=["log_check: below", r"^\d+ KB$"]).capture == [
        "log_check: below",
        r"^\d+ KB$",
    ]
    with pytest.raises(ValidationError, match=r"tests\.capture: '\(' is not a regular"):
        TestsSection(capture=["fine", "("])
    tests = TestsSection.model_validate({"env": {"OMP_NUM_THREADS": 8}})
    assert tests.env == {"OMP_NUM_THREADS": "8"}  # numbers are exported as strings
    for bad in (
        {"ntasks": 0},
        {"cpus": 0},
        {"minutes": 0},
        {"parallel": 0},
        {"env": {"not a name": "x"}},
    ):
        with pytest.raises(ValidationError):
            TestsSection.model_validate(bad)


def test_build_flags_are_the_adapters_to_name() -> None:
    # What a test run is recorded as running against: CECE's cmake_args;
    # nothing for a section without configure flags.
    assert ApplicationRunSection(git_url="u", ref="r").build_flags() == []
    cece = CeceRunSection(git_url="u", ref="r", cmake_args=["-DX=1", "-DY=2"])
    assert cece.build_flags() == ["-DX=1", "-DY=2"]


def test_tests_root_is_under_the_run_root(tmp_path: Path) -> None:
    config = load_run_config(run_config_file(tmp_path, root_dir=tmp_path / "root"))
    assert config.tests_root(get_application("cece")) == tmp_path / "root/tests/cece"


def test_monetio_has_no_test_suite_to_enable(tmp_path: Path) -> None:
    path = run_config_file(
        tmp_path,
        "local.yaml",
        overrides={"applications.monetio.tests": {"enabled": True}},
    )
    with pytest.raises(ValidationError, match="monetio has no test suite of its own"):
        load_run_config(path)


def test_tests_section_rejects_unknown_keys(tmp_path: Path) -> None:
    path = run_config_file(
        tmp_path, overrides={"applications.cece.tests": {"enabled": False, "nope": 1}}
    )
    with pytest.raises(ValidationError, match="nope"):
        load_run_config(path)


def test_monetio_builds_on_the_login_node_only(tmp_path: Path) -> None:
    # Its build is a uv install from the network: nothing to probe offline.
    path = run_config_file(
        tmp_path, "local.yaml", overrides={"applications.monetio.build_node": "compute"}
    )
    with pytest.raises(ValidationError, match="monetio installs from the network"):
        load_run_config(path)


def test_explicit_clone_dir_is_used(tmp_path: Path) -> None:
    path = run_config_file(
        tmp_path, overrides={"applications.cece.clone_dir": "/elsewhere/CECE"}
    )
    assert load_run_config(path).checkout_dir(get_application("cece")) == Path(
        "/elsewhere/CECE"
    )


def test_run_tests_knob_is_gone_but_targets_stay(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="run_tests"):
        load_run_config(
            run_config_file(tmp_path, overrides={"applications.cece.run_tests": True})
        )
    config = load_run_config(
        run_config_file(tmp_path, overrides={"applications.cece.targets": ["all"]})
    )
    section = config.applications["cece"]
    assert isinstance(section, CeceRunSection)
    assert section.targets == ["all"]


def test_slurm_account_defaults_to_epic(tmp_path: Path) -> None:
    path = run_config_file(tmp_path, overrides={"slurm.account": REMOVE})
    config = load_run_config(path)
    assert config.slurm is not None
    assert config.slurm.account == "epic"


def test_uv_python_is_not_a_knob(tmp_path: Path) -> None:
    path = run_config_file(tmp_path, overrides={"uv.python": "3.13"})
    with pytest.raises(ValidationError, match="python"):
        load_run_config(path)


def test_data_input_search_path_defaults_empty_and_parses() -> None:
    config = load_run_config(TEMPLATES_DIR / "ursa.yaml")
    assert config.data.input_search_path == []
    config = load_run_config(
        TEMPLATES_DIR / "ursa.yaml",
        overrides=["data:input_search_path=[/scratch/x/INPUT, /scratch/y/input]"],
    )
    assert config.data.input_search_path == [
        Path("/scratch/x/INPUT"),
        Path("/scratch/y/input"),
    ]


def test_ursa_template_gcafs_anthro_session_bakes_in_the_use_case() -> None:
    # The use case is a session of the one Ursa template: no override list,
    # no second file. Everything the overlay does not name is the base's.
    config = load_run_config(TEMPLATES_DIR / "ursa.yaml")
    sessions = {s.name: s for s in config.resolved_sessions()}
    assert list(sessions) == ["simple-maccity", "gcafs-anthro"]
    gcafs = sessions["gcafs-anthro"]
    assert gcafs.harness.suite_config == "gcafs-anthro-suite.yaml"
    assert gcafs.harness.run_timeout_s == 28800
    assert (
        gcafs.harness.env["I_MPI_FABRICS"] == "shm"
    )  # restated: env is replaced whole
    assert gcafs.harness.env["OMP_NUM_THREADS"] == "1"
    assert gcafs.harness.env["OPENBLAS_DEFAULT_NUM_THREADS"] == "1"
    assert gcafs.baselines.enabled is False
    assert gcafs.harness.record_benchmarks is True  # every run is kept
    assert gcafs.harness.submit_only is True
    assert gcafs.slurm is not None
    assert (
        gcafs.slurm.sbatch_args
        == "-A epic -q debug -p u1-compute -N 1 -n 1 -c 1 --mem=0"
    )
    assert gcafs.slurm.srun_args_value == "--ntasks=1 --cpu-bind=cores"
    assert gcafs.slurm.queue_wait_s == 3600
    assert config.data.input_search_path == []  # the suite's sources: cover Ursa
    # The simple-maccity session is the base sections as written.
    simple = sessions["simple-maccity"]
    assert simple.harness == config.harness
    assert simple.slurm == config.slurm
    assert simple.baselines == config.baselines
    assert simple.harness.suite_config == "simple-maccity-suite.yaml"


def test_outputs_section_and_upload_flag_default_off_everywhere() -> None:
    from cli.run_config import HarnessSection, OutputsSection

    assert OutputsSection().store == "s3://ufs-chem/assay-output"
    assert HarnessSection().upload_output is False
    for name in ("ursa.yaml", "local.yaml"):
        config = load_run_config(TEMPLATES_DIR / name)
        assert config.outputs.store == "s3://ufs-chem/assay-output", name
        assert config.harness.upload_output is False, name  # off by default, everywhere
    config = load_run_config(
        TEMPLATES_DIR / "ursa.yaml",
        overrides=["outputs:store=/scratch/outputs", "harness:upload_output=true"],
    )
    assert config.outputs.store == "/scratch/outputs"
    assert config.harness.upload_output is True


def test_record_benchmarks_defaults_false_and_is_set_per_template() -> None:
    from cli.run_config import HarnessSection

    assert HarnessSection().record_benchmarks is False
    assert (
        load_run_config(TEMPLATES_DIR / "ursa.yaml").harness.record_benchmarks is True
    )
    assert (
        load_run_config(TEMPLATES_DIR / "local.yaml").harness.record_benchmarks is False
    )


def test_slurm_geometry_defaults_and_renders() -> None:
    # The template: one task, eight cores, no extra directives, no srun
    # options beyond the task count — maccity's jobs as they were.
    config = load_run_config(TEMPLATES_DIR / "ursa.yaml")
    assert config.slurm is not None
    assert (config.slurm.ntasks, config.slurm.srun_args, config.slurm.extra_args) == (
        1,
        "",
        "",
    )
    assert config.slurm.sbatch_args == "-A epic -q debug -p u1-compute -N 1 -n 1 -c 8"
    assert config.slurm.srun_args_value == "--ntasks=1"
    # The gcafs-anthro geometry, by override: sbatch -n and srun --ntasks
    # render from the one ntasks value; extra_args is appended verbatim.
    config = load_run_config(
        TEMPLATES_DIR / "ursa.yaml",
        overrides=[
            "slurm:ntasks=4",
            "slurm:cpus=1",
            "slurm:srun_args=--cpu-bind=cores",
            "slurm:extra_args=--mem=0",
        ],
    )
    assert config.slurm is not None
    assert config.slurm.sbatch_args == (
        "-A epic -q debug -p u1-compute -N 1 -n 4 -c 1 --mem=0"
    )
    assert config.slurm.srun_args_value == "--ntasks=4 --cpu-bind=cores"
    with pytest.raises(ValidationError, match="ntasks"):
        load_run_config(TEMPLATES_DIR / "ursa.yaml", overrides=["slurm:ntasks=0"])


def test_slurm_section_describes_the_per_driver_job(tmp_path: Path) -> None:
    for gone in ("time", "submit"):
        path = run_config_file(tmp_path, overrides={f"slurm.{gone}": "x"})
        with pytest.raises(ValidationError, match=gone):
            load_run_config(path)


def test_templates_ship_without_a_root_and_derive_the_harness_parent() -> None:
    # The runbook layout: $ROOT/ufs-chem-assay beside $ROOT/CECE — so the
    # harness checkout's parent is the root, and no YAML edit is needed.
    for name in ("ursa.yaml", "local.yaml"):
        # no top-level root_dir line (baselines.root_dir is a different key)
        assert (
            re.search(r"^root_dir:", (TEMPLATES_DIR / name).read_text(), re.MULTILINE)
            is None
        ), name
        config = load_run_config(TEMPLATES_DIR / name)
        assert config.root_dir == IDENTITY_CONVENTIONS.harness_root.parent
        assert config.root_dir.is_absolute()
        assert "<" not in str(config.root_dir)
        assert (
            config.checkout_dir(get_application("cece"))
            == IDENTITY_CONVENTIONS.harness_root.parent / "CECE"
        )


def test_root_dir_precedence_flag_file_derived(tmp_path: Path) -> None:
    in_file = run_config_file(tmp_path, overrides={"root_dir": "/from/file"})
    assert load_run_config(in_file).root_dir == Path("/from/file")
    assert load_run_config(in_file, root_dir=Path("/from/flag")).root_dir == Path(
        "/from/flag"
    )
    absent = run_config_file(tmp_path)  # the template carries none
    assert load_run_config(absent).root_dir == IDENTITY_CONVENTIONS.harness_root.parent
    assert (
        load_run_config(absent, root_dir=Path("~/x")).root_dir
        == Path("~/x").expanduser()
    )


def test_root_dir_is_required_on_direct_validation() -> None:
    with pytest.raises(ValidationError, match="root_dir"):
        RunConfig.model_validate(
            {
                "platform": "local",
                "applications": {"cece": {"git_url": "u", "ref": "r"}},
            },
            context={"resolve_application": get_application},
        )


def test_slurm_queue_wait_defaults_and_renders() -> None:
    config = load_run_config(TEMPLATES_DIR / "ursa.yaml")
    assert config.slurm is not None
    assert config.slurm.queue_wait_s == 3600


# ── The mirror rule: the YAML surface is complete ────────────────────────────


def test_harness_section_mirrors_every_setting() -> None:
    # Every Settings field is a harness: key except the ones that live
    # elsewhere by design (top level, baselines:, slurm:, harness.env).
    mirrored = set(settings_mirror_fields())
    assert (
        mirrored == set(Settings.model_fields) - STAGE_CONVENTIONS.settings_not_mirrored
    )
    assert mirrored <= set(HarnessSection.model_fields)
    assert {
        "application",
        "platform",
        "baseline_root_dir",
        "enable_baseline_comparisons",
        "baseline_store",
        "baseline_atol",
        "baseline_rtol",
        "sbatch_args",
        "slurm_queue_wait_s",
        "slurm_poll_s",  # slurm.poll_s
        "srun_args",  # slurm: ntasks + srun_args
        "job_env",
        "input_search_path",  # data.input_search_path
        "output_store",  # outputs.store
        "cartopy_data_dir",  # data.cartopy_dir
    } == STAGE_CONVENTIONS.settings_not_mirrored


def test_baselines_section_tolerances_default_to_null_and_reject_negatives() -> None:
    from cli.run_config import BaselinesSection

    section = BaselinesSection()
    assert (section.atol, section.rtol) == (None, None)
    assert BaselinesSection(rtol=1e-15).rtol == 1e-15
    with pytest.raises(ValidationError, match="atol"):
        BaselinesSection(atol=-1.0)


def test_application_section_mirrors_application_settings() -> None:
    # root_dir is spelled clone_dir (its null means <root>/<checkout_dirname>).
    for app in REGISTRY.values():
        section_fields = set(app.run_section_model.model_fields)
        settings_fields = set(app.settings_model.model_fields)
        assert "clone_dir" in section_fields
        assert "root_dir" in settings_fields
        assert settings_fields - {"root_dir"} <= section_fields, app.name
        assert issubclass(app.run_section_model, ApplicationRunSection)
        assert issubclass(app.settings_model, ApplicationSettings)


def test_null_section_keys_keep_the_settings_defaults() -> None:
    config = load_run_config(TEMPLATES_DIR / "local.yaml")
    section = config.applications["cece"]
    assert section.docker_image is None
    assert section.driver_path is None


# ── Overrides ────────────────────────────────────────────────────────────────


def test_overrides_merge_before_validation(tmp_path: Path) -> None:
    path = run_config_file(tmp_path)
    config = load_run_config(
        path,
        overrides=[
            "harness:suite_config=ex3-suite.yaml",
            "harness:pytest_args=[-x, -k, base]",
            "applications:cece:ref=develop",
            "applications:cece:build_jobs=2",
            "slurm:qos=batch",
            "harness:env:OMP_NUM_THREADS=8",
            "applications:cece:clone_dir=null",
        ],
    )
    assert config.harness.suite_config == "ex3-suite.yaml"
    assert config.harness.pytest_args == ["-x", "-k", "base"]
    section = config.applications["cece"]
    assert isinstance(section, CeceRunSection)
    assert section.ref == "develop"
    assert section.build_jobs == 2
    assert section.clone_dir is None
    assert config.slurm is not None
    assert config.slurm.qos == "batch"
    assert config.harness.env["OMP_NUM_THREADS"] == "8"


def test_override_precedence_beats_named_flag_beats_file_beats_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("platforms.socket.gethostname", lambda: "laptop")
    local_ok = {"harness.submit_only": False}  # the template's slurm-only key
    absent = run_config_file(tmp_path, overrides={"platform": REMOVE, **local_ok})
    assert load_run_config(absent).platform is Platform.LOCAL  # detected
    in_file = run_config_file(tmp_path, overrides={"platform": "ursa", **local_ok})
    assert load_run_config(in_file).platform is Platform.URSA  # file
    assert (
        load_run_config(in_file, platform=Platform.LOCAL).platform is Platform.LOCAL
    )  # flag
    assert (
        load_run_config(
            in_file, platform=Platform.LOCAL, overrides=["platform=ursa"]
        ).platform
        is Platform.URSA
    )  # override
    assert load_run_config(
        in_file, root_dir=Path("/flag"), overrides=["root_dir=/override"]
    ).root_dir == Path("/override")


def test_override_typo_is_a_validation_error(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="suite"):
        load_run_config(run_config_file(tmp_path), overrides=["harness:suite=x"])


def test_override_can_add_an_application_section(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = stub_application()
    monkeypatch.setitem(REGISTRY, "stub", stub)
    config = load_run_config(
        run_config_file(tmp_path),
        overrides=["applications:stub:git_url=u", "applications:stub:ref=main"],
    )
    assert config.application_names == ["cece", "stub"]
    assert config.checkout_dir(stub) == config.root_dir / "STUB"
    # A required field missing on the added section fails validation.
    with pytest.raises(ValidationError, match="ref"):
        load_run_config(
            run_config_file(tmp_path), overrides=["applications:stub:git_url=u"]
        )


def test_effective_config_round_trips(tmp_path: Path) -> None:
    config = load_run_config(
        run_config_file(tmp_path), overrides=["applications:cece:ref=develop"]
    )
    out = tmp_path / "run-config.yaml"
    config.to_yaml(out)
    reloaded = load_run_config(out)
    assert reloaded == config
    section = reloaded.applications["cece"]
    assert isinstance(section, CeceRunSection)
    assert section.ref == "develop"


# ── The example keys are gone ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "dotted", ["applications.cece.examples", "harness.run_examples"]
)
def test_example_keys_are_rejected(tmp_path: Path, dotted: str) -> None:
    # Retired with the example machinery: the selected suites say what to
    # fetch, and there is no --run-examples to pass. extra="forbid" catches a
    # stale run config loudly.
    path = run_config_file(
        tmp_path,
        overrides={dotted: ["ex3"] if "examples" in dotted.split(".")[-1] else True},
    )
    with pytest.raises(ValidationError, match=dotted.split(".")[-1]):
        load_run_config(path)


# ── Publishing baselines ──────────────────────────────────────────────────────


def test_baselines_store_defaults_and_publish_keys_default_off() -> None:
    for name in ("ursa.yaml", "local.yaml"):
        config = load_run_config(TEMPLATES_DIR / name)
        assert config.baselines.store == "s3://ufs-chem/baselines", name
        assert config.harness.publish_baselines is False, name
        assert config.harness.no_suite_update is False, name


def test_no_suite_update_requires_publish_baselines(tmp_path: Path) -> None:
    path = run_config_file(tmp_path, overrides={"harness.no_suite_update": True})
    with pytest.raises(ValidationError, match=r"no_suite_update.*publish_baselines"):
        load_run_config(path)
    path = run_config_file(
        tmp_path,
        overrides={"harness.no_suite_update": True, "harness.publish_baselines": True},
    )
    assert load_run_config(path).harness.no_suite_update is True


def test_malformed_values_fail_validation(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="root_dir"):
        load_run_config(run_config_file(tmp_path, overrides={"root_dir": 7}))
    with pytest.raises(ValidationError, match="applications"):
        load_run_config(run_config_file(tmp_path, overrides={"applications": "cece"}))
    not_a_mapping = tmp_path / "list.yaml"
    not_a_mapping.write_text("- a\n- b\n")
    with pytest.raises(ValueError, match="not a mapping"):
        load_run_config(not_a_mapping)


# ── Sessions: named overlays, one pytest session each ─────────────────────────


def test_without_sessions_the_config_is_one_nameless_session() -> None:
    config = load_run_config(TEMPLATES_DIR / "local.yaml")
    assert config.sessions == {}
    (only,) = config.resolved_sessions()
    assert only == ResolvedSession(
        name=None,
        harness=config.harness,
        slurm=None,
        baselines=config.baselines,
    )
    assert config.session_names == [None]


def test_session_overlay_replaces_a_key_whole(tmp_path: Path) -> None:
    # One level deep: an overlaid key replaces the base value — env is not
    # merged, a session that wants the base hints restates them.
    path = run_config_file(
        tmp_path,
        overrides={
            "sessions": {
                "a": {},
                "b": {"harness": {"env": {"X": "1"}, "run_timeout_s": 7}},
            }
        },
    )
    config = load_run_config(path)
    a, b = config.resolved_sessions()
    assert (a.name, b.name) == ("a", "b")
    assert a.harness == config.harness
    assert b.harness.env == {"X": "1"}
    assert b.harness.run_timeout_s == 7
    assert b.harness.suite_config == config.harness.suite_config
    assert b.slurm == config.slurm


def test_session_overlay_errors_name_the_session(tmp_path: Path) -> None:
    cases: list[tuple[dict[str, object], str]] = [
        ({"x": {"harness": {"suite": "typo"}}}, "sessions.x.harness"),
        ({"x": {"slurm": {"cpus": "many"}}}, "sessions.x.slurm"),
        ({"x": {"data": {"warm_cartopy": False}}}, "data"),  # not overlayable
        ({"Bad_Name": {}}, "Bad_Name"),
        (
            {"x": {"harness": {"no_suite_update": True}}},
            "sessions.x.harness",
        ),  # the section's own rule, under the session's name
        (
            {"x": {"harness": {"runtime": "native", "submit_only": True}}},
            "sessions.x: submit_only needs the slurm runtime",
        ),
    ]
    for sessions, needle in cases:
        path = run_config_file(tmp_path, overrides={"sessions": sessions})
        with pytest.raises(ValidationError, match=needle):
            load_run_config(path)


def test_session_can_override_runtime(tmp_path: Path) -> None:
    path = run_config_file(
        tmp_path,
        "local.yaml",
        overrides={
            "sessions": {
                "docker-session": {},
                "native-session": {"harness": {"runtime": "native"}},
            }
        },
    )
    config = load_run_config(path)
    docker_session, native_session = config.resolved_sessions()
    assert docker_session.harness.effective_runtime(config.runtime) is Runtime.DOCKER
    assert native_session.harness.effective_runtime(config.runtime) is Runtime.NATIVE


def test_slurm_overlay_needs_a_slurm_section(tmp_path: Path) -> None:
    path = run_config_file(
        tmp_path, "local.yaml", overrides={"sessions": {"x": {"slurm": {"qos": "b"}}}}
    )
    with pytest.raises(ValidationError, match="session x overlays slurm:"):
        load_run_config(path)


def test_submit_only_needs_the_slurm_runtime(tmp_path: Path) -> None:
    assert HarnessSection().submit_only is False
    path = run_config_file(
        tmp_path, "local.yaml", overrides={"harness.submit_only": True}
    )
    with pytest.raises(ValidationError, match="submit_only needs the slurm runtime"):
        load_run_config(path)
    # Per session too: the base may be off and one session on — under slurm.
    path = run_config_file(
        tmp_path,
        overrides={
            "harness.submit_only": False,
            "sessions": {"x": {"harness": {"submit_only": True}}},
        },
    )
    (x,) = load_run_config(path).resolved_sessions()
    assert x.harness.submit_only is True
    assert load_run_config(TEMPLATES_DIR / "ursa.yaml").harness.submit_only is True
    assert load_run_config(TEMPLATES_DIR / "local.yaml").harness.submit_only is False


def test_session_output_root_four_shapes(tmp_path: Path) -> None:
    from applications.registry import REGISTRY

    cece = get_application("cece")
    stub = stub_application()
    REGISTRY["stub"] = stub
    try:
        one = load_run_config(TEMPLATES_DIR / "local.yaml")
        (nameless,) = one.resolved_sessions()
        sessions = one.root_dir / "runs" / "RUN1" / "sessions"
        assert one.session_output_root(cece, nameless) == sessions / "cece"
        # Another graph run's session (a resume-only rerun's): that run's dir.
        assert one.session_output_root(cece, nameless, graph_run_id="RUN0") == (
            one.root_dir / "runs" / "RUN0" / "sessions" / "cece"
        )
        two_apps = load_run_config(
            run_config_file(
                tmp_path,
                "local.yaml",
                overrides={"applications.stub": {"git_url": "u", "ref": "main"}},
            )
        )
        (nameless,) = two_apps.resolved_sessions()
        assert two_apps.session_output_root(stub, nameless) == (
            two_apps.root_dir / "runs" / "RUN1" / "sessions" / "stub"
        )
        ursa = load_run_config(TEMPLATES_DIR / "ursa.yaml")
        simple, gcafs = ursa.resolved_sessions()
        assert ursa.session_output_root(cece, gcafs) == (
            ursa.root_dir / "runs" / "RUN1" / "sessions" / "gcafs-anthro"
        )
        both = load_run_config(
            run_config_file(
                tmp_path,
                overrides={"applications.stub": {"git_url": "u", "ref": "main"}},
            )
        )
        simple, gcafs = both.resolved_sessions()
        assert both.session_output_root(cece, simple) == (
            both.root_dir / "runs" / "RUN1" / "sessions" / "cece" / "simple-maccity"
        )
        # Only a graph run has sessions: a config without a run id has none.
        with pytest.raises(ValueError, match="no run id"):
            load_run_config(
                TEMPLATES_DIR / "local.yaml", run_id=None
            ).session_output_root(cece, nameless)
    finally:
        del REGISTRY["stub"]


@pytest.mark.parametrize(
    "key",
    ["harness.output_root", "harness.clean_root", "sessions.x.harness.output_root"],
)
def test_the_dropped_session_root_keys_are_refused(tmp_path: Path, key: str) -> None:
    # Every session `run` starts lives under its graph run: a run config
    # cannot move it, nor ask for a clean root (each one is new).
    overrides: dict[str, object] = {key: "elsewhere" if "output" in key else True}
    if key.startswith("sessions."):
        overrides["sessions.x.harness.suite_config"] = "simple-maccity-suite.yaml"
    with pytest.raises(ValidationError, match=key.rsplit(".", 1)[1]):
        load_run_config(run_config_file(tmp_path, "local.yaml", overrides=overrides))


def test_override_reaches_a_session_overlay(tmp_path: Path) -> None:
    config = load_run_config(
        run_config_file(tmp_path),
        overrides=["sessions:gcafs-anthro:slurm:ntasks=4"],
    )
    sessions = {s.name: s for s in config.resolved_sessions()}
    assert sessions["gcafs-anthro"].slurm is not None
    assert sessions["gcafs-anthro"].slurm.ntasks == 4
    assert "-n 4 -c 1" in sessions["gcafs-anthro"].slurm.sbatch_args
    assert sessions["simple-maccity"].slurm is not None
    assert sessions["simple-maccity"].slurm.ntasks == 1
    out = tmp_path / "run-config.yaml"
    config.to_yaml(out)
    reloaded = load_run_config(out)
    assert reloaded == config
    assert yaml.safe_load(out.read_text())["sessions"]["gcafs-anthro"]["slurm"] == {
        "cpus": 1,
        "srun_args": "--cpu-bind=cores",
        "extra_args": "--mem=0",
        "ntasks": 4,
    }


def test_slurm_poll_s_defaults_and_is_a_setting() -> None:
    from cli.run_config import SlurmSection

    assert SlurmSection().poll_s == 15
    assert Settings(platform=Platform.URSA).slurm_poll_s == 15
    assert Settings(platform=Platform.URSA, slurm_poll_s=5).slurm_poll_s == 5
    with pytest.raises(ValidationError):
        Settings(platform=Platform.URSA, slurm_poll_s=0)
    ursa = load_run_config(TEMPLATES_DIR / "ursa.yaml")
    assert ursa.slurm is not None
    assert ursa.slurm.poll_s == 15


def test_the_slurm_runtime_needs_a_slurm_section(tmp_path: Path) -> None:
    # Rendering a job needs the section: said at load, not by an assert later.
    path = run_config_file(tmp_path, overrides={"slurm": REMOVE, "sessions": REMOVE})
    with pytest.raises(
        ValidationError, match=r"the slurm runtime needs a slurm: section"
    ):
        load_run_config(path)
    # Every field has a default: an empty section is enough.
    path = run_config_file(tmp_path, overrides={"slurm": {}, "sessions": REMOVE})
    config = load_run_config(path)
    assert config.slurm is not None
    assert config.slurm.account == "epic"


def test_a_session_on_the_slurm_runtime_needs_a_slurm_section(tmp_path: Path) -> None:
    path = run_config_file(
        tmp_path,
        "local.yaml",
        overrides={"sessions": {"batch": {"harness": {"runtime": "slurm"}}}},
    )
    with pytest.raises(
        ValidationError, match=r"sessions\.batch: the slurm runtime needs"
    ):
        load_run_config(path)


def _cece_with_tests(*cmake_args: str) -> CeceRunSection:
    return CeceRunSection.model_validate(
        {
            "git_url": "u",
            "ref": "r",
            "cmake_args": list(cmake_args),
            "targets": ["all"],
            "tests": {"enabled": True},
        }
    )


def test_a_cmake_section_reads_the_last_definition() -> None:
    # CMake keeps the last -D of a name, and a toolchain's arguments come
    # after the application's.
    section = _cece_with_tests(
        "-DCMAKE_BUILD_TYPE=Debug",
        "-DENABLE_ESMF:BOOL=on",
        "-DCMAKE_BUILD_TYPE=Release",
    )
    assert section.cmake_value("CMAKE_BUILD_TYPE") == "Release"
    assert section.cmake_value("ENABLE_ESMF") == "on"
    assert section.cmake_value("ENABLE") is None  # the whole name, not a prefix
    assert section.cmake_on("ENABLE_ESMF")
    assert not section.cmake_on("CMAKE_BUILD_TYPE")
    assert not section.cmake_on("NEVER_SET")


@pytest.mark.parametrize("on", ["ON", "TRUE", "1", "yes"])
def test_cece_tests_accept_every_spelling_of_on(on: str) -> None:
    section = _cece_with_tests("-DCMAKE_BUILD_TYPE=Debug", f"-DENABLE_ESMF={on}")
    assert section.runtime_problems(Runtime.SLURM) == []


def test_cece_tests_are_judged_by_the_definitions_cmake_keeps() -> None:
    overridden = _cece_with_tests(
        "-DCMAKE_BUILD_TYPE=Debug",
        "-DENABLE_ESMF=ON",
        "-DCMAKE_BUILD_TYPE=Release",  # as a toolchain's argument would be
        "-DENABLE_ESMF=OFF",
    )
    (problem,) = overridden.runtime_problems(Runtime.SLURM)
    assert "missing: -DCMAKE_BUILD_TYPE=Debug, -DENABLE_ESMF=ON" in problem
    restored = _cece_with_tests(
        "-DCMAKE_BUILD_TYPE=Release", "-DENABLE_ESMF=ON", "-DCMAKE_BUILD_TYPE=Debug"
    )
    assert restored.runtime_problems(Runtime.SLURM) == []


def test_concurrency_defaults_and_overrides(tmp_path: Path) -> None:
    from cli.run_config import ConcurrencySection

    assert ConcurrencySection().local == 1
    assert ConcurrencySection().qos == {}

    path = run_config_file(tmp_path)
    config = load_run_config(path)
    assert config.concurrency.local == 1
    assert config.concurrency.qos == {}

    overridden = load_run_config(
        path,
        overrides=["concurrency:local=2", "concurrency:qos:debug=3"],
    )
    assert overridden.concurrency.local == 2
    assert overridden.concurrency.qos == {"debug": 3}


@pytest.mark.parametrize(
    ("overrides", "needle"),
    [
        ({"concurrency.local": 0}, "greater than 0"),
        ({"concurrency.qos": {"": 1}}, "blank"),
        ({"concurrency.qos": {"   ": 1}}, "blank"),
        ({"concurrency.qos": {"debug": 0}}, "positive"),
    ],
)
def test_concurrency_rejects_invalid_values(
    tmp_path: Path, overrides: dict[str, object], needle: str
) -> None:
    path = run_config_file(tmp_path, overrides=overrides)
    with pytest.raises(ValidationError, match=needle):
        load_run_config(path)


def test_test_plan_self_scheduled_defaults_false() -> None:
    from applications.base import TestPlan

    default_plan = TestPlan(requires="build/CTestTestfile.cmake", command="ctest")
    assert default_plan.self_scheduled is False
    wm_plan = TestPlan(requires="tests/rt.sh", command="./rt.sh", self_scheduled=True)
    assert wm_plan.self_scheduled is True


def test_build_overlay_wm_fields_merge_and_validate() -> None:
    from pydantic import Field

    from applications.base import ApplicationRunSection, BuildOverlay

    class _WmLikeSection(ApplicationRunSection):
        compile_args: list[str] = Field(default_factory=list, description="compile")
        test_vars: dict[str, str] = Field(default_factory=dict, description="vars")
        test_env: dict[str, str] = Field(default_factory=dict, description="env")
        skip_baseline: bool = Field(default=False, description="skip")
        compile_only: bool = Field(default=False, description="compile only")
        rt_args: list[str] = Field(default_factory=list, description="rt args")

    section = _WmLikeSection.model_validate(
        {
            "git_url": "https://example.invalid/wm.git",
            "ref": "main",
            "test_vars": {"THRD": "1", "WLCLK": "30"},
            "test_env": {"BASE_ENV": "keep"},
            "builds": {
                "threaded": {
                    "compile_args": ["-DOPENMP=ON"],
                    "test_vars": {"THRD": 2},
                    "test_env": {"EXTRA_ENV": 42},
                    "skip_baseline": True,
                    "compile_only": False,
                    "rt_args": ["-v"],
                }
            },
        }
    )
    variant = section.with_build("threaded")
    assert variant.build_name == "threaded"
    assert variant.compile_args == ["-DOPENMP=ON"]
    assert variant.test_vars == {"THRD": "2", "WLCLK": "30"}
    assert variant.test_env == {"BASE_ENV": "keep", "EXTRA_ENV": "42"}
    assert variant.skip_baseline is True
    assert variant.compile_only is False
    assert variant.rt_args == ["-v"]

    with pytest.raises(ValidationError, match="not a shell variable name"):
        BuildOverlay.model_validate({"test_vars": {"1BAD": "x"}})
    with pytest.raises(ValidationError, match="not a shell variable name"):
        BuildOverlay.model_validate({"test_env": {"BAD-NAME": "x"}})

    # Non-WM sections reject WM-only overlay keys at with_build().
    cece = CeceRunSection.model_validate(
        {
            "git_url": "u",
            "ref": "r",
            "builds": {"bad": {"skip_baseline": True}},
        }
    )
    with pytest.raises(ValueError, match=r"builds\.bad: skip_baseline"):
        cece.with_build("bad")


def test_transfer_git_max_mb_defaults_overrides_and_validates(tmp_path: Path) -> None:
    path = run_config_file(tmp_path)
    config = load_run_config(path)
    assert config.transfer.git.max_mb == 25.0

    overridden = load_run_config(path, overrides=["transfer:git:max_mb=50"])
    assert overridden.transfer.git.max_mb == 50.0

    unlimited = load_run_config(
        run_config_file(tmp_path, overrides={"transfer.git.max_mb": None})
    )
    assert unlimited.transfer.git.max_mb is None

    for bad in (0, -5):
        bad_path = run_config_file(tmp_path, overrides={"transfer.git.max_mb": bad})
        with pytest.raises(ValidationError, match="greater than 0"):
            load_run_config(bad_path)


@pytest.mark.parametrize("key", ["transfer_dir", "transfer_max_mb"])
def test_the_former_top_level_transfer_keys_are_refused(
    tmp_path: Path, key: str
) -> None:
    # Moved under transfer: (transfer.git.dir, transfer.git.max_mb), with no
    # alias: a personal config still carrying the old key fails, naming it.
    path = run_config_file(tmp_path, overrides={key: 10})
    with pytest.raises(ValidationError, match=key):
        load_run_config(path)
