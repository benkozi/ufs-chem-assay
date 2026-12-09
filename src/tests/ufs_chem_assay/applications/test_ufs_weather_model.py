"""Tests for the ufs-weather-model adapter, run section, source stage, and
rt.conf / test_vars wrapper generation."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from applications.base import Stage
from applications.registry import get_application
from platforms import Runtime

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
