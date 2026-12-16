"""Tests for the ufs-weather-model adapter, run section, source stage, and
rt.conf / test_vars wrapper generation."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from applications.base import Stage
from applications.registry import get_application
from cli.layout import RunLayout
from platforms import Runtime
from tests.ufs_chem_assay.run_configs import load_run_config, write_effective

SAMPLE_RT_CONF = """\
# Sample rt.conf excerpt
COMPILE | atm_fbh | oneapi | -DAPP=ATMF -D32BIT=ON | - wcoss2 | fv3 |
RUN | cpld_regional_atm_fbh | - wcoss2 | baseline |

### ATM-CATCHEM tests ###
COMPILE | catchem | oneapi | -DAPP=CATCHEM -DCCPP_SUITES=FV3_GFS_v17_p8 -D32BIT=ON | - wcoss2 container | fv3 |
RUN | catchem_control | - wcoss2 container | baseline |
RUN | catchem_restart | - wcoss2 container | baseline |

COMPILE | catchem | gnu | -DAPP=CATCHEM -DCCPP_SUITES=FV3_GFS_v17_p8 -D32BIT=ON | - wcoss2 container | fv3 |
RUN | catchem_control | - wcoss2 container | baseline |
"""


def test_ufs_weather_model_registered_with_source_and_test_stages() -> None:
    app = get_application("ufs-weather-model")
    assert app.name == "ufs-weather-model"
    assert app.env_prefix == "UFS_WEATHER_MODEL_"
    assert app.checkout_dirname == "ufs-weather-model"
    assert app.stages == frozenset({Stage.SOURCE, Stage.TEST})


def test_run_section_defaults_validation_and_runtime_problems() -> None:
    from applications.ufs_weather_model.cli import UfsWeatherModelRunSection

    section = UfsWeatherModelRunSection.model_validate(
        {
            "git_url": "https://github.com/benkozi/ufs-weather-model.git",
            "ref": "feature/cece-nuopc",
            "test_vars": {"THRD": 2},
            "test_env": {"RT_SUFFIX": "_custom"},
        }
    )
    assert section.fetch_deps is False
    assert section.targets == ["catchem_control"]
    assert section.compiler is None
    assert section.compile_args == []
    assert section.test_vars == {"THRD": "2"}
    assert section.test_env == {"RT_SUFFIX": "_custom"}
    assert section.skip_baseline is False
    assert section.compile_only is False
    assert section.rt_args == []
    assert section.rundir_root is None

    assert section.runtime_problems(Runtime.SLURM) == []
    assert section.runtime_problems(Runtime.NATIVE) == []
    assert section.runtime_problems(Runtime.DOCKER) != []

    with pytest.raises(ValidationError, match="targets"):
        UfsWeatherModelRunSection.model_validate(
            {"git_url": "u", "ref": "r", "targets": []}
        )
    with pytest.raises(ValidationError, match="duplicate"):
        UfsWeatherModelRunSection.model_validate(
            {
                "git_url": "u",
                "ref": "r",
                "targets": ["catchem_control", "catchem_control"],
            }
        )
    with pytest.raises(ValidationError, match="compiler"):
        UfsWeatherModelRunSection.model_validate(
            {"git_url": "u", "ref": "r", "compiler": "clang"}
        )


def test_rt_conf_generation_filters_target_and_appends_compile_args() -> None:
    from applications.ufs_weather_model.rt_conf import generate_rt_conf

    generated = generate_rt_conf(
        SAMPLE_RT_CONF,
        targets=["catchem_control"],
        compiler="oneapi",
        compile_args=["-DOPENMP=OFF"],
    )
    assert generated.compile_ids == ["catchem_oneapi"]
    assert generated.run_names == {"catchem_control": "catchem_control"}
    assert generated.wrapper_files == {}
    assert "COMPILE | catchem | oneapi |" in generated.rt_conf_text
    assert (
        "-DAPP=CATCHEM -DCCPP_SUITES=FV3_GFS_v17_p8 -D32BIT=ON -DOPENMP=OFF"
        in generated.rt_conf_text
    )
    assert "RUN | catchem_control |" in generated.rt_conf_text
    assert "catchem_restart" not in generated.rt_conf_text
    assert "atm_fbh" not in generated.rt_conf_text


def test_rt_conf_generation_creates_test_vars_wrapper_preserving_cntl_dir() -> None:
    from applications.ufs_weather_model.rt_conf import generate_rt_conf

    generated = generate_rt_conf(
        SAMPLE_RT_CONF,
        targets=["catchem_control"],
        compiler="oneapi",
        test_vars={"THRD": "2", "WLCLK": "45"},
        variant="threaded",
    )
    assert generated.run_names == {
        "catchem_control": "__assay_threaded_catchem_control"
    }
    assert "RUN | __assay_threaded_catchem_control |" in generated.rt_conf_text
    wrapper = generated.wrapper_files["__assay_threaded_catchem_control"]
    assert 'source "tests/catchem_control"' in wrapper
    assert "THRD=2" in wrapper
    assert "WLCLK=45" in wrapper


def test_rt_conf_generation_rejects_missing_target_or_compiler() -> None:
    from applications.ufs_weather_model.rt_conf import generate_rt_conf

    with pytest.raises(ValueError, match="not_a_real_test"):
        generate_rt_conf(
            SAMPLE_RT_CONF,
            targets=["not_a_real_test"],
            compiler="oneapi",
        )
    with pytest.raises(ValueError, match="catchem_restart"):
        generate_rt_conf(
            SAMPLE_RT_CONF,
            targets=["catchem_restart"],
            compiler="gnu",
        )


def test_source_stage_renders_submodule_checks_and_fetch_deps(tmp_path: Path) -> None:
    from applications.ufs_weather_model.cli import (
        UfsWeatherModelRunSection,
        stage_lines,
    )
    from tests.ufs_chem_assay.run_configs import load_run_config, run_config_file

    config = load_run_config(
        run_config_file(tmp_path, template="local.yaml", root_dir=tmp_path)
    )
    checkout = tmp_path / "ufs-weather-model"
    section = UfsWeatherModelRunSection.model_validate(
        {
            "git_url": "https://github.com/benkozi/ufs-weather-model.git",
            "ref": "feature/cece-nuopc",
            "fetch_deps": True,
        }
    )
    lines = stage_lines(Stage.SOURCE, config, section, checkout)
    text = "\n".join(lines)
    assert "--recurse-submodules" in text
    assert "tests/rt.sh" in text
    assert "tests/rt.conf" in text
    assert "CECE/CMakeLists.txt" in text
    assert "CATChem/CMakeLists.txt" in text
    assert "git -C" in text
    assert "submodule status" in text
    assert "scripts/fetch_deps.sh" in text
    assert "util/fetch_deps.sh" in text

    no_fetch = section.model_copy(update={"fetch_deps": False})
    no_fetch_text = "\n".join(stage_lines(Stage.SOURCE, config, no_fetch, checkout))
    assert "fetch_deps.sh" not in no_fetch_text


def _source_text(tmp_path: Path, **fields: object) -> str:
    from applications.ufs_weather_model.cli import (
        UfsWeatherModelRunSection,
        stage_lines,
    )
    from tests.ufs_chem_assay.run_configs import load_run_config, run_config_file

    config = load_run_config(
        run_config_file(tmp_path, template="local.yaml", root_dir=tmp_path)
    )
    section = UfsWeatherModelRunSection.model_validate(
        {
            "git_url": "https://github.com/benkozi/ufs-weather-model.git",
            "ref": "develop",
            "fetch_deps": True,
            **fields,
        }
    )
    checkout = tmp_path / "ufs-weather-model"
    return "\n".join(stage_lines(Stage.SOURCE, config, section, checkout))


def test_required_submodules_default_to_cece_and_catchem() -> None:
    from applications.ufs_weather_model.cli import UfsWeatherModelRunSection

    section = UfsWeatherModelRunSection(
        git_url="https://github.com/benkozi/ufs-weather-model.git", ref="develop"
    )
    assert section.required_submodules == [Path("CECE"), Path("CATChem")]


def test_only_the_required_submodules_are_checked_and_fetched(
    tmp_path: Path,
) -> None:
    # Upstream develop with CATChem develop and no CECE.
    text = _source_text(tmp_path, required_submodules=["CATChem"])
    assert "CATChem/CMakeLists.txt" in text
    assert "util/fetch_deps.sh" in text
    assert "CECE" not in text
    assert "scripts/fetch_deps.sh" not in text
    # A submodule the harness has no fetch script for is checked only.
    other = _source_text(tmp_path, required_submodules=["CATChem", "extern/x"])
    assert "extern/x/CMakeLists.txt" in other
    assert "extern/x submodule not initialized" in other
    # None at all: the checkout's own files only.
    bare = _source_text(tmp_path, required_submodules=[])
    assert "CMakeLists.txt" not in bare
    assert "fetch_deps.sh" not in bare
    assert "tests/rt.sh" in bare


@pytest.mark.parametrize("path", ["/abs/CECE", "../CECE", "CECE/../..", "", "."])
def test_a_required_submodule_must_stay_inside_the_checkout(path: str) -> None:
    from applications.ufs_weather_model.cli import UfsWeatherModelRunSection

    with pytest.raises(ValidationError, match="required_submodules"):
        UfsWeatherModelRunSection.model_validate(
            {
                "git_url": "https://github.com/benkozi/ufs-weather-model.git",
                "ref": "develop",
                "required_submodules": [path],
            }
        )


def test_test_plan_is_self_scheduled() -> None:
    app = get_application("ufs-weather-model")
    section = app.run_section_model.model_validate(
        {
            "git_url": "https://github.com/benkozi/ufs-weather-model.git",
            "ref": "feature/cece-nuopc",
            "tests": {"enabled": True},
        }
    )
    plan = app.test_plan(section, "/tmp/tests.xml")
    assert plan is not None
    assert plan.self_scheduled is True
    assert plan.requires == "tests/rt.sh"


def _wm_run_config(tmp_path: Path, **wm_overrides: object) -> Path:
    import yaml

    data: dict[str, object] = {
        "platform": "ursa",
        "root_dir": str(tmp_path),
        "toolchains": {
            "oneapi": {
                "modulefile": "ufs_ursa.oneapi",
            }
        },
        "applications": {
            "ufs-weather-model": {
                "git_url": "https://github.com/benkozi/ufs-weather-model.git",
                "ref": "feature/cece-nuopc",
                "fetch_deps": True,
                "targets": ["catchem_control"],
                "tests": {"enabled": True},
                **wm_overrides,
            }
        },
        "slurm": {
            "account": "epic",
            "qos": "batch",
            "partition": "u1-compute",
        },
    }
    path = tmp_path / "wm-rt.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    return path


def test_self_scheduled_test_stage_renders_local_rt_sh_under_slurm(
    tmp_path: Path,
) -> None:
    from cli.selectors import toolchain_configs
    from cli.stages import render_stage

    cfg_path = _wm_run_config(
        tmp_path,
        skip_baseline=True,
        compile_only=False,
        rt_args=["-v"],
        test_env={"RT_SUFFIX": "_assay"},
        test_vars={"THRD": "2"},
        rundir_root=str(tmp_path / "rundirs"),
    )
    config = load_run_config(cfg_path)
    (oneapi,) = toolchain_configs(config, ["oneapi"])
    app = get_application("ufs-weather-model")

    script = render_stage(Stage.TEST, oneapi, app)
    assert script.attachments == {}
    assert "prepare-wm-rt" in script.text
    assert "./rt.sh" in script.text
    assert "-a epic" in script.text
    assert "-k" in script.text
    assert "-w" in script.text
    assert "-v" in script.text
    assert "export RT_SUFFIX=_assay" in script.text
    assert "export RUNDIR_ROOT=" in script.text
    assert "wm-rundir.txt" in script.text
    assert "evaluate-tests" in script.text
    assert "submit-tests" not in script.text
    assert "trap " in script.text
    lines = script.text.splitlines()
    rm_idx = next(
        i
        for i, line in enumerate(lines)
        if line.startswith("rm -f ") and line.endswith("tests/run_dir")
    )
    rt_idx = next(i for i, line in enumerate(lines) if "./rt.sh" in line)
    assert rm_idx < rt_idx
    # Every file of the run is in the test run's own directory: rt.conf and
    # wm-run-env.yaml from prepare-wm-rt (told which run), rt.sh's output and
    # the RUNDIR_ROOT record.
    (prepare,) = [line for line in lines if "prepare-wm-rt " in line]
    assert prepare.endswith('--test-run-id "$TEST_RUN_ID"')
    assert ' -l "$TEST_RUN_DIR"/rt.conf ' in lines[rt_idx]
    assert any(
        line.endswith('> "$TEST_RUN_DIR"/wm-rundir.txt 2>/dev/null || true')
        for line in lines
    )
    assert not any("/tests/ufs-weather-model" in line for line in lines)
    # The test run starts before rt.sh (begin-tests: its directory under the
    # graph run), rt.sh's output is teed there, and evaluate-tests names it.
    begin = next(i for i, line in enumerate(lines) if "begin-tests " in line)
    assert lines[begin].startswith('TEST_RUN_DIR="$(uv run --no-sync ufs-chem-assay ')
    assert begin < rt_idx
    assert lines[rt_idx].endswith('| tee -a "$TEST_RUN_DIR"/tests.out || status=$?')
    assert any(
        "evaluate-tests " in line and '--test-run-id "$TEST_RUN_ID"' in line
        for line in lines[rt_idx:]
    )


def test_prepare_wm_rt_subcommand_writes_rt_conf_and_wrappers(tmp_path: Path) -> None:
    from cli.main import main

    cfg_path = _wm_run_config(
        tmp_path,
        builds={
            "threaded": {
                "compile_args": ["-DOPENMP=ON"],
                "test_vars": {"THRD": "2"},
            }
        },
    )
    config = load_run_config(cfg_path)
    write_effective(tmp_path, config)

    checkout = tmp_path / "oneapi" / "ufs-weather-model"
    (checkout / "tests" / "tests").mkdir(parents=True)
    (checkout / "tests" / "rt.conf").write_text(SAMPLE_RT_CONF)

    args = [
        "prepare-wm-rt",
        "--root-dir",
        str(tmp_path),
        "--application",
        "ufs-weather-model",
        "--toolchain",
        "oneapi",
        "--build",
        "threaded",
    ]
    # Without a test run named, nor one on the lane's test node: refused.
    assert main(args) == 1
    assert main([*args, "--test-run-id=01JPREPARED"]) == 0
    # The files are the test run's, in its directory under the graph run.
    tests_root = RunLayout(root_dir=tmp_path, run_id="RUN1").test_run_dir(
        "oneapi", "ufs-weather-model", "threaded", "01JPREPARED"
    )
    assert not (tmp_path / "oneapi" / "tests").exists()
    rt_conf = (tests_root / "rt.conf").read_text()
    assert "COMPILE | catchem | oneapi |" in rt_conf
    assert "-DOPENMP=ON" in rt_conf
    assert "RUN | __assay_threaded_catchem_control |" in rt_conf
    wrapper = checkout / "tests" / "tests" / "__assay_threaded_catchem_control"
    assert wrapper.is_file()
    assert "THRD=2" in wrapper.read_text()
    assert (tests_root / "wm-run-env.yaml").is_file()


def test_graph_marks_self_scheduled_test_local_and_chains_variants(
    tmp_path: Path,
) -> None:
    from cli.graph import NodeKind, build_task_graph
    from cli.selectors import toolchain_configs

    cfg_path = _wm_run_config(
        tmp_path,
        builds={
            "threaded": {"test_vars": {"THRD": "2"}},
            "unthreaded": {
                "compile_args": ["-DOPENMP=OFF"],
                "test_vars": {"THRD": "1"},
            },
        },
    )
    config = load_run_config(cfg_path)
    builds = toolchain_configs(config, ["oneapi"])
    app = get_application("ufs-weather-model")

    graph = build_task_graph(
        config,
        builds,
        [app],
        [],
        [Stage.SOURCE, Stage.TEST],
        None,
        tmp_path / "scripts",
        run_id="01TEST",
        dry_run=True,
    )
    src = graph.nodes["01-source-ufs-weather-model-oneapi"]
    t1 = graph.nodes["04-test-ufs-weather-model-oneapi-threaded"]
    t2 = graph.nodes["04-test-ufs-weather-model-oneapi-unthreaded"]

    assert src.kind is NodeKind.LOCAL
    assert t1.kind is NodeKind.LOCAL
    assert t1.sbatch_script is None
    assert t1.qos is None
    assert t1.needs == ["01-source-ufs-weather-model-oneapi"]

    assert t2.kind is NodeKind.LOCAL
    assert t2.sbatch_script is None
    assert "04-test-ufs-weather-model-oneapi-threaded" in t2.needs


def test_baseline_and_keep_rundir_flags_validate_and_render(tmp_path: Path) -> None:
    from applications.ufs_weather_model.cli import UfsWeatherModelRunSection
    from cli.selectors import toolchain_configs
    from cli.stages import render_stage

    default_section = UfsWeatherModelRunSection.model_validate(
        {"git_url": "u", "ref": "r"}
    )
    assert default_section.keep_rundir is True
    assert default_section.create_baseline is False
    assert default_section.compare_new_baseline is False

    # Mutual exclusion matching rt.sh
    with pytest.raises(ValidationError, match="mutually exclusive"):
        UfsWeatherModelRunSection.model_validate(
            {
                "git_url": "u",
                "ref": "r",
                "create_baseline": True,
                "compare_new_baseline": True,
            }
        )
    with pytest.raises(ValidationError, match="mutually exclusive"):
        UfsWeatherModelRunSection.model_validate(
            {
                "git_url": "u",
                "ref": "r",
                "compare_new_baseline": True,
                "skip_baseline": True,
            }
        )

    app = get_application("ufs-weather-model")

    # -c (create_baseline) with -k (keep_rundir)
    cfg_c = load_run_config(
        _wm_run_config(tmp_path, create_baseline=True, keep_rundir=True)
    )
    (tc_c,) = toolchain_configs(cfg_c, ["oneapi"])
    text_c = render_stage(Stage.TEST, tc_c, app).text
    assert " -k " in text_c
    assert " -c" in text_c
    assert " -m" not in text_c

    # -m (compare_new_baseline) with keep_rundir=False
    cfg_m = load_run_config(
        _wm_run_config(tmp_path, compare_new_baseline=True, keep_rundir=False)
    )
    (tc_m,) = toolchain_configs(cfg_m, ["oneapi"])
    text_m = render_stage(Stage.TEST, tc_m, app).text
    assert " -k " not in text_m
    assert " -m" in text_m
    assert " -c" not in text_m


def test_wm_compiler_strenum_and_frozen_cli_conventions() -> None:
    from enum import StrEnum

    from applications.ufs_weather_model.cli import WM_CLI_CONVENTIONS, WmCompiler

    assert issubclass(WmCompiler, StrEnum)
    assert WmCompiler.ONEAPI.value == "oneapi"
    assert WmCompiler.INTEL.value == "intel"
    assert WmCompiler.GNU.value == "gnu"
    assert {c.value for c in WmCompiler} == {"oneapi", "intel", "gnu"}
    with pytest.raises(ValidationError):
        WM_CLI_CONVENTIONS.cece_fetch_script = "other.sh"  # type: ignore[misc]


def test_self_scheduled_test_stage_trap_quotes_paths_with_spaces(
    tmp_path: Path,
) -> None:
    import subprocess

    from cli.selectors import toolchain_configs
    from cli.stages import render_stage

    run_root = tmp_path / "run root"
    run_root.mkdir()
    cfg_path = _wm_run_config(run_root)
    config = load_run_config(cfg_path)
    (oneapi,) = toolchain_configs(config, ["oneapi"])
    app = get_application("ufs-weather-model")

    script = render_stage(Stage.TEST, oneapi, app)
    check = subprocess.run(
        ["bash", "-n"], input=script.text, text=True, capture_output=True, check=False
    )
    assert check.returncode == 0, check.stderr
    # Also execute the trap line in bash to prove wrapper cleanup works with spaces.
    wrappers_dir = run_root / "oneapi" / "ufs-weather-model" / "tests" / "tests"
    wrappers_dir.mkdir(parents=True)
    dummy = wrappers_dir / "__assay_default_catchem_control"
    dummy.write_text("THRD=2\n")
    trap_line = next(
        line for line in script.text.splitlines() if line.startswith("trap ")
    )
    run_trap = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", trap_line],
        text=True,
        capture_output=True,
        check=False,
    )
    assert run_trap.returncode == 0, run_trap.stderr
    assert not dummy.exists()


def test_prepare_wm_rt_rejects_unrecognized_toolchain_compiler(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import yaml

    from cli.main import main

    data: dict[str, object] = {
        "platform": "ursa",
        "root_dir": str(tmp_path),
        "toolchains": {"oneapi-dev": {"modulefile": "ufs_ursa.oneapi"}},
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
    cfg_path = tmp_path / "wm-custom-tc.yaml"
    cfg_path.write_text(yaml.safe_dump(data, sort_keys=False))
    config = load_run_config(cfg_path)
    write_effective(tmp_path, config)

    checkout = tmp_path / "oneapi-dev" / "ufs-weather-model"
    (checkout / "tests" / "tests").mkdir(parents=True)
    (checkout / "tests" / "rt.conf").write_text(SAMPLE_RT_CONF)

    with caplog.at_level("ERROR"):
        rc = main(
            [
                "prepare-wm-rt",
                "--root-dir",
                str(tmp_path),
                "--application",
                "ufs-weather-model",
                "--toolchain",
                "oneapi-dev",
            ]
        )
    assert rc == 1
    assert "applications.ufs-weather-model.compiler" in caplog.text


# ── the adapter's refusals and rarely taken branches ─────────────────────────


def test_a_target_name_that_is_not_a_test_name_is_refused() -> None:
    from applications.ufs_weather_model.cli import UfsWeatherModelRunSection

    with pytest.raises(ValidationError, match="not a valid WM test target name"):
        UfsWeatherModelRunSection(
            git_url="https://github.com/benkozi/ufs-weather-model.git",
            ref="feature/cece-nuopc",
            targets=["../escape"],
        )


def test_only_the_source_stage_is_the_adapters(tmp_path: Path) -> None:
    from applications.ufs_weather_model.cli import (
        UfsWeatherModelRunSection,
        stage_lines,
    )

    section = UfsWeatherModelRunSection(
        git_url="https://github.com/benkozi/ufs-weather-model.git",
        ref="feature/cece-nuopc",
    )
    with pytest.raises(ValueError, match="the build stage is not the adapter's"):
        stage_lines(Stage.BUILD, None, section, tmp_path)  # type: ignore[arg-type]


def test_compile_only_passes_o_to_rt_sh(tmp_path: Path) -> None:
    from cli.selectors import toolchain_configs
    from cli.stages import render_stage

    cfg_path = _wm_run_config(tmp_path, compile_only=True)
    config = load_run_config(cfg_path)
    (oneapi,) = toolchain_configs(config, ["oneapi"])
    script = render_stage(Stage.TEST, oneapi, get_application("ufs-weather-model"))
    (rt_line,) = [line for line in script.text.splitlines() if "./rt.sh" in line]
    assert " -o" in rt_line


def test_short_rt_conf_lines_are_kept_as_they_are() -> None:
    from applications.ufs_weather_model.rt_conf import (
        _append_compile_args,
        _rewrite_run_name,
    )

    # Too few fields to know where the flags or the name are: untouched.
    assert _append_compile_args("COMPILE | x | oneapi", ["-DA=1"]) == (
        "COMPILE | x | oneapi"
    )
    assert _rewrite_run_name("RUN | x", "__assay_default_x") == "RUN | x"


def test_applications_without_their_own_test_stage_render_no_self_scheduled_lines(
    tmp_path: Path,
) -> None:
    from cli.run_config import RunConfig
    from tests.ufs_chem_assay.run_configs import run_config_file

    config = RunConfig.from_yaml(
        run_config_file(tmp_path), resolve_application=get_application
    )
    app = get_application("cece")
    lines = app.self_scheduled_test_lines(
        config,
        config.applications["cece"],
        run_dir='"$TEST_RUN_DIR"',
        out='"$TEST_RUN_DIR"/tests.out',
        selection="--application cece",
        test_run='--test-run-id "$TEST_RUN_ID"',
        account=None,
        harness_command=lambda args: [args],
    )
    assert lines == []


# ── prepare-wm-rt's refusals ─────────────────────────────────────────────────


def _prepared_root(tmp_path: Path, **wm_overrides: object) -> Path:
    """A root whose effective config is a ufs-weather-model run, with the
    checkout's tests/rt.conf in place."""
    from cli.run_config import RunConfig

    config = RunConfig.from_yaml(
        _wm_run_config(tmp_path, **wm_overrides), resolve_application=get_application
    )
    write_effective(tmp_path, config)
    checkout = tmp_path / "oneapi" / "ufs-weather-model"
    (checkout / "tests" / "tests").mkdir(parents=True)
    (checkout / "tests" / "rt.conf").write_text(SAMPLE_RT_CONF)
    return checkout


def _prepare(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, app: str, *extra: str
) -> int:
    from cli.main import main

    with caplog.at_level("ERROR"):
        return main(
            [
                "prepare-wm-rt",
                "--root-dir",
                str(tmp_path),
                "--application",
                app,
                "--toolchain",
                "oneapi",
                *extra,
            ]
        )


def test_prepare_wm_rt_needs_a_run_in_the_root(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    assert _prepare(tmp_path, caplog, "ufs-weather-model") == 1
    assert "graph.json does not exist" in caplog.text


def test_prepare_wm_rt_refuses_another_application(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from cli.run_config import RunConfig
    from tests.ufs_chem_assay.run_configs import run_config_file

    config = RunConfig.from_yaml(
        run_config_file(tmp_path, "gaea-c7.yaml", root_dir=tmp_path),
        resolve_application=get_application,
    )
    write_effective(tmp_path, config)
    assert _prepare(tmp_path, caplog, "catchem", "--build", "compute") == 1
    assert "catchem is not a ufs-weather-model application" in caplog.text


def test_prepare_wm_rt_needs_the_checkouts_rt_conf(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    checkout = _prepared_root(tmp_path)
    (checkout / "tests" / "rt.conf").unlink()
    assert _prepare(tmp_path, caplog, "ufs-weather-model") == 1
    assert f"{checkout / 'tests' / 'rt.conf'} not found" in caplog.text


def test_prepare_wm_rt_reports_a_target_rt_conf_lacks(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _prepared_root(tmp_path, targets=["not_a_real_test"])
    assert _prepare(tmp_path, caplog, "ufs-weather-model") == 1
    assert "not_a_real_test" in caplog.text
