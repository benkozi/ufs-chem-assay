"""The weather model's test definitions and the baseline directory rt.sh
compared against (applications/ufs_weather_model/baseline.py), and the
run-config comparison section. A fixture checkout stands in for the weather
model: tests/tests/<target>, tests/default_vars.sh, tests/bl_date.conf and
the logs rt.sh writes."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from applications.ufs_weather_model.baseline import (
    NoBaseline,
    WmTestDefinition,
    read_test_definition,
    resolve_baseline,
)
from applications.ufs_weather_model.cli import (
    UfsWeatherModelRunSection,
    WmComparisonSection,
)
from applications.ufs_weather_model.rt_conf import WmRunManifest
from comparison import NccmpRules
from models.strict_yaml import load_yaml

DISKNM = "/scratch4/NAGAPE/epic/role-epic/UFS-WM_RT"
STAGED = f"{DISKNM}/NEMSfv3gfs/develop-20261124"
NEW = "/scratch4/u/rundirs/rt_1234/REGRESSION_TEST"

TEST_FILE = """\
TEST_DESCR="Compare global results"

CNTL_DIR=catchem_control

LIST_FILES="sfcf000.nc \\
            atmf000.nc \\
            GFSPRS.GrbF00 \\
            RESTART/20210323.060000.coupler.res \\
            RESTART/20210323.060000.fv_core.res.tile1.nc"

export_fv3
NPZ=127   # a comment
"""

DEFAULT_VARS = """\
if [[ $MACHINE_ID = ursa ]]; then
  TPN=192
fi
WLCLK=30
CMP_DATAONLY=false
nccmp_exclude=""
nccmp_exclude_attr=""
"""


def _checkout(
    tmp_path: Path, test_file: str = TEST_FILE, defaults: str = DEFAULT_VARS
) -> Path:
    checkout = tmp_path / "ufs-weather-model"
    (checkout / "tests" / "tests").mkdir(parents=True)
    (checkout / "tests" / "tests" / "catchem_control").write_text(test_file)
    (checkout / "tests" / "default_vars.sh").write_text(defaults)
    (checkout / "tests" / "bl_date.conf").write_text("export BL_DATE=20261124\n")
    return checkout


# ── the test definition ─────────────────────────────────────────────────────


def test_a_definition_is_read_from_the_test_file_and_the_defaults(
    tmp_path: Path,
) -> None:
    definition = read_test_definition(_checkout(tmp_path), "catchem_control", {})
    assert definition == WmTestDefinition(
        target="catchem_control",
        list_files=[
            "sfcf000.nc",
            "atmf000.nc",
            "GFSPRS.GrbF00",
            "RESTART/20210323.060000.coupler.res",
            "RESTART/20210323.060000.fv_core.res.tile1.nc",
        ],
        cntl_dir="catchem_control",
        cmp_dataonly=False,
        nccmp_exclude="",
        nccmp_exclude_attr="",
    )
    assert definition.rules() == NccmpRules()


def test_the_last_assignment_wins_and_test_vars_come_last(tmp_path: Path) -> None:
    test_file = TEST_FILE + (
        'CMP_DATAONLY=true\nnccmp_exclude="--exclude=oda_incupd_ncount"\n'
        "export CNTL_DIR=catchem_control_v2\n"
    )
    checkout = _checkout(tmp_path, test_file)
    definition = read_test_definition(checkout, "catchem_control", {})
    assert definition.cntl_dir == "catchem_control_v2"
    assert definition.rules() == NccmpRules(
        compare_global_attributes=False, exclude_variables=["oda_incupd_ncount"]
    )
    # The wrapper assigns test_vars after sourcing the test.
    overridden = read_test_definition(
        checkout,
        "catchem_control",
        {"LIST_FILES": "atmf000.nc", "CMP_DATAONLY": "false", "THRD": "2"},
    )
    assert overridden.list_files == ["atmf000.nc"]
    assert not overridden.cmp_dataonly


def test_cmp_dataonly_is_anything_but_false_as_rt_sh_tests_it(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path)
    for value, dataonly in (("false", False), ("true", True), ("yes", True)):
        definition = read_test_definition(
            checkout, "catchem_control", {"CMP_DATAONLY": value}
        )
        assert definition.cmp_dataonly is dataonly


@pytest.mark.parametrize(
    ("assignment", "message"),
    [
        (
            'LIST_FILES="${OUT}/atmf000.nc"',
            r"LIST_FILES in .*catchem_control is not a literal: '\$\{OUT\}/atmf000.nc'",
        ),
        ("CNTL_DIR=`pwd`", "CNTL_DIR in .*catchem_control is not a literal"),
        ("CNTL_DIR=a b", "CNTL_DIR in .*catchem_control is not one word"),
        ('CNTL_DIR="unclosed', "CNTL_DIR in .*catchem_control cannot be read"),
        ('CNTL_DIR="a#$b"', "CNTL_DIR in .*catchem_control is not a literal"),
    ],
)
def test_a_value_that_is_not_a_literal_is_refused(
    tmp_path: Path, assignment: str, message: str
) -> None:
    checkout = _checkout(tmp_path, TEST_FILE + assignment + "\n")
    with pytest.raises(ValueError, match=message):
        read_test_definition(checkout, "catchem_control", {})


def test_a_definition_needs_its_files_and_keys(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path)
    with pytest.raises(ValueError, match=r"tests/tests/nope is missing"):
        read_test_definition(checkout, "nope", {})
    (checkout / "tests" / "tests" / "bare").write_text("NPZ=127\n")
    with pytest.raises(ValueError, match="bare sets no LIST_FILES"):
        read_test_definition(checkout, "bare", {})
    (checkout / "tests" / "tests" / "bare").write_text('LIST_FILES="a.nc"\n')
    with pytest.raises(ValueError, match="bare sets no CNTL_DIR"):
        read_test_definition(checkout, "bare", {})
    (checkout / "tests" / "default_vars.sh").unlink()
    with pytest.raises(ValueError, match=r"default_vars\.sh is missing"):
        read_test_definition(checkout, "catchem_control", {})


def test_a_sourced_test_is_read_where_it_stands(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path)
    tests = checkout / "tests" / "tests"
    (tests / "decomp").write_text(
        'CNTL_DIR=early\nsource "${PATHRT}"/tests/catchem_control\nLIST_FILES="atmf000.nc"\n'
    )
    (tests / "timeout").write_text("source tests/decomp\nNPZ=64\n")
    definition = read_test_definition(checkout, "timeout", {})
    # The sourced file's CNTL_DIR replaces the earlier one; the later
    # LIST_FILES replaces the sourced one.
    assert definition.cntl_dir == "catchem_control"
    assert definition.list_files == ["atmf000.nc"]


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ("source ./rt_utils.sh", r"cannot follow `source \./rt_utils\.sh`"),
        ("source tests/absent", r"`source tests/absent` names no file"),
        ("source tests/catchem_control", "cannot follow"),  # sources itself
    ],
)
def test_a_source_that_cannot_be_followed_is_refused(
    tmp_path: Path, line: str, message: str
) -> None:
    checkout = _checkout(tmp_path, TEST_FILE + line + "\n")
    with pytest.raises(ValueError, match=message):
        read_test_definition(checkout, "catchem_control", {})


def test_a_quoted_value_may_span_lines_without_backslashes(tmp_path: Path) -> None:
    test_file = (
        "CNTL_DIR=control_p8_atmlnd\n"
        "echo don't merge me\n"
        'LIST_FILES="sfcf000.tile1.nc\n            sfcf000.tile2.nc # not a comment\n"\n'
        "NPZ=127\n"
    )
    definition = read_test_definition(
        _checkout(tmp_path, test_file), "catchem_control", {}
    )
    assert definition.list_files == [
        "sfcf000.tile1.nc",
        "sfcf000.tile2.nc",
        "#",
        "not",
        "a",
        "comment",
    ]


def test_a_continuation_joins_with_nothing_as_bash_does(tmp_path: Path) -> None:
    test_file = 'CNTL_DIR=x\nLIST_FILES="atmf\\\n000.nc sfcf000.nc"\n'
    definition = read_test_definition(
        _checkout(tmp_path, test_file), "catchem_control", {}
    )
    assert definition.list_files == ["atmf000.nc", "sfcf000.nc"]


@pytest.mark.parametrize(
    "block",
    [
        "if [[ $MACHINE_ID = ursa ]]; then\n  CMP_DATAONLY=true\nfi\n",
        'if [[ $X = y ]]; then nccmp_exclude="-N"; fi\n',
        'case $MACHINE_ID in\n  ursa) LIST_FILES="a.nc" ;;\nesac\n',
        "for f in a b; do\n  export CNTL_DIR=$f\ndone\n",
        "set_cntl() {\n  CNTL_DIR=other\n}\n",
        "set_cntl ()\n{\n  CNTL_DIR=other\n}\n",
        "function set_cntl {\n  CNTL_DIR=other\n}\n",
    ],
)
def test_a_watched_setting_inside_a_block_is_refused(
    tmp_path: Path, block: str
) -> None:
    checkout = _checkout(tmp_path, TEST_FILE + block)
    with pytest.raises(ValueError, match="inside a conditional, loop or function"):
        read_test_definition(checkout, "catchem_control", {})


def test_other_settings_inside_blocks_are_ignored(tmp_path: Path) -> None:
    test_file = TEST_FILE + (
        "if [[ $MACHINE_ID = ursa ]]; then\n  TPN=192\nfi\n"
        "if [[ $X = y ]]; then WLCLK=30; fi\n"
        "helper() {\n  NPZ=64\n}\n"
    )
    # default_vars.sh's own functions set CNTL_DIR and LIST_FILES (as
    # export_35d_run does); only its defaults are read from it.
    defaults = DEFAULT_VARS + 'export_35d_run() {\n  CNTL_DIR=""\n  LIST_FILES=""\n}\n'
    definition = read_test_definition(
        _checkout(tmp_path, test_file, defaults), "catchem_control", {}
    )
    assert definition.cntl_dir == "catchem_control"
    assert definition.cmp_dataonly is False


def test_defaults_missing_from_default_vars_are_rt_shs(tmp_path: Path) -> None:
    definition = read_test_definition(
        _checkout(tmp_path, defaults="WLCLK=30\n"), "catchem_control", {}
    )
    assert (definition.cmp_dataonly, definition.nccmp_exclude) == (False, "")


# ── the baseline directory ──────────────────────────────────────────────────


def _manifest(**flags: object) -> WmRunManifest:
    return WmRunManifest.model_validate(
        {
            "compiler": "oneapi",
            "targets": ["catchem_control"],
            "compile_ids": ["catchem_oneapi"],
            "run_names": {"catchem_control": "catchem_control"},
            **flags,
        }
    )


def _logs(
    checkout: Path,
    *,
    rt: str | None = None,
    run: str | None = None,
    test_id: str = "catchem_control_oneapi",
) -> None:
    logs = checkout / "tests" / "logs" / "log_ursa"
    logs.mkdir(parents=True, exist_ok=True)
    if rt is not None:
        (logs / f"rt_{test_id}.log").write_text(rt)
    if run is not None:
        (logs / f"run_{test_id}.log").write_text(run)


def _rt_log(rtpwd: str) -> str:
    return (
        f"\nbaseline dir = {rtpwd}/catchem_control_oneapi\n"
        "working dir  = /scratch4/u/rundirs/rt_1234/catchem_control_oneapi\n"
        "Checking test catchem_control_oneapi results ....\n"
        " Comparing atmf000.nc ............USING NCCMP......OK\n"
    )


def _resolve(
    checkout: Path,
    manifest: WmRunManifest | None = None,
    comparison: WmComparisonSection | None = None,
    test_id: str = "catchem_control_oneapi",
) -> object:
    return resolve_baseline(
        checkout=checkout,
        machine="ursa",
        test_id=test_id,
        cntl_dir="catchem_control",
        manifest=manifest or _manifest(),
        comparison=comparison or WmComparisonSection(),
    )


def test_the_default_rtpwd_comes_from_the_rt_log_with_its_bl_date(
    tmp_path: Path,
) -> None:
    checkout = _checkout(tmp_path)
    _logs(checkout, rt=_rt_log(STAGED))
    baseline = resolve_baseline(
        checkout=checkout,
        machine="ursa",
        test_id="catchem_control_oneapi",
        cntl_dir="catchem_control",
        manifest=_manifest(),
        comparison=WmComparisonSection(),
    )
    assert baseline.path == Path(f"{STAGED}/catchem_control_oneapi")
    assert (baseline.kind, baseline.rtpwd_source, baseline.bl_date) == (
        "rtpwd",
        "default",
        "20261124",
    )
    assert baseline.rt_baseline_dir == baseline.path
    assert baseline.source == "tests/logs/log_ursa/rt_catchem_control_oneapi.log:2"


def test_a_staged_path_without_a_date_takes_bl_date_conf(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path)
    _logs(checkout, rt=_rt_log(f"{DISKNM}/NEMSfv3gfs/current"))
    baseline = resolve_baseline(
        checkout=checkout,
        machine="ursa",
        test_id="catchem_control_oneapi",
        cntl_dir="catchem_control",
        manifest=_manifest(),
        comparison=WmComparisonSection(),
    )
    assert baseline.bl_date == "20261124"
    (checkout / "tests" / "bl_date.conf").unlink()
    baseline = resolve_baseline(
        checkout=checkout,
        machine="ursa",
        test_id="catchem_control_oneapi",
        cntl_dir="catchem_control",
        manifest=_manifest(),
        comparison=WmComparisonSection(),
    )
    assert baseline.bl_date is None


def test_an_rtpwd_from_test_env_is_named_so(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path)
    _logs(checkout, rt=_rt_log("/my/baselines"))
    baseline = resolve_baseline(
        checkout=checkout,
        machine="ursa",
        test_id="catchem_control_oneapi",
        cntl_dir="catchem_control",
        manifest=_manifest(test_env={"RTPWD": "/my/baselines"}),
        comparison=WmComparisonSection(),
    )
    assert (baseline.kind, baseline.rtpwd_source, baseline.bl_date) == (
        "rtpwd",
        "test_env",
        None,
    )
    assert baseline.path == Path("/my/baselines/catchem_control_oneapi")


def test_m_compares_against_the_new_baseline(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path)
    _logs(checkout, rt=_rt_log(NEW))
    baseline = resolve_baseline(
        checkout=checkout,
        machine="ursa",
        test_id="catchem_control_oneapi",
        cntl_dir="catchem_control",
        manifest=_manifest(compare_new_baseline=True),
        comparison=WmComparisonSection(),
    )
    assert (baseline.kind, baseline.rtpwd_source, baseline.bl_date) == (
        "new_baseline",
        None,
        None,
    )
    assert baseline.path == Path(f"{NEW}/catchem_control_oneapi")


def test_c_compares_nothing_unless_asked_to_use_the_staged_baseline(
    tmp_path: Path,
) -> None:
    checkout = _checkout(tmp_path)
    _logs(checkout, rt=_rt_log(STAGED))
    with pytest.raises(NoBaseline, match=r"create_baseline: rt\.sh compared nothing"):
        _resolve(checkout, _manifest(create_baseline=True))
    baseline = resolve_baseline(
        checkout=checkout,
        machine="ursa",
        test_id="catchem_control_oneapi",
        cntl_dir="catchem_control",
        manifest=_manifest(create_baseline=True),
        comparison=WmComparisonSection(against_staged_when_creating=True),
    )
    assert (baseline.kind, baseline.rtpwd_source) == ("rtpwd", "default")
    assert baseline.path == Path(f"{STAGED}/catchem_control_oneapi")


def test_an_override_is_a_baseline_root_and_keeps_rt_shs_directory(
    tmp_path: Path,
) -> None:
    checkout = _checkout(tmp_path)
    _logs(checkout, rt=_rt_log(STAGED))
    baseline = resolve_baseline(
        checkout=checkout,
        machine="ursa",
        test_id="catchem_control_oneapi",
        cntl_dir="catchem_control",
        manifest=_manifest(create_baseline=True),
        comparison=WmComparisonSection(baseline_dir=tmp_path / "mine"),
    )
    assert baseline.kind == "override"
    assert baseline.path == tmp_path / "mine" / "catchem_control_oneapi"
    assert baseline.rt_baseline_dir == Path(f"{STAGED}/catchem_control_oneapi")
    assert baseline.source == "override"
    # Without any log, the override still stands; rt.sh's directory is unknown.
    (
        checkout / "tests" / "logs" / "log_ursa" / "rt_catchem_control_oneapi.log"
    ).unlink()
    baseline = resolve_baseline(
        checkout=checkout,
        machine="ursa",
        test_id="catchem_control_oneapi",
        cntl_dir="catchem_control",
        manifest=_manifest(),
        comparison=WmComparisonSection(baseline_dir=tmp_path / "mine"),
    )
    assert baseline.rt_baseline_dir is None


def test_the_run_log_is_read_when_the_rt_log_has_no_line(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path)
    run_log = (
        f"+ echo 'baseline dir = /xtrace/catchem_control_oneapi'\n"
        f"baseline dir = {STAGED}/catchem_control_oneapi\n"
    )
    _logs(checkout, rt="Checking test ...\n", run=run_log)
    baseline = resolve_baseline(
        checkout=checkout,
        machine="ursa",
        test_id="catchem_control_oneapi",
        cntl_dir="catchem_control",
        manifest=_manifest(),
        comparison=WmComparisonSection(),
    )
    assert baseline.path == Path(f"{STAGED}/catchem_control_oneapi")
    assert baseline.source == "tests/logs/log_ursa/run_catchem_control_oneapi.log:2"


def test_a_suffixed_log_is_preferred_and_the_plain_one_is_the_fallback(
    tmp_path: Path,
) -> None:
    # rt.sh clears RT_SUFFIX after each compile, so a test_env suffix may
    # not reach the log names.
    checkout = _checkout(tmp_path)
    _logs(checkout, rt=_rt_log("/plain"))
    manifest = _manifest(test_env={"RT_SUFFIX": "_assay"})
    baseline = resolve_baseline(
        checkout=checkout,
        machine="ursa",
        test_id="catchem_control_oneapi",
        cntl_dir="catchem_control",
        manifest=manifest,
        comparison=WmComparisonSection(),
    )
    assert baseline.path == Path("/plain/catchem_control_oneapi")
    _logs(checkout, rt=_rt_log("/suffixed"), test_id="catchem_control_oneapi_assay")
    baseline = resolve_baseline(
        checkout=checkout,
        machine="ursa",
        test_id="catchem_control_oneapi",
        cntl_dir="catchem_control",
        manifest=manifest,
        comparison=WmComparisonSection(),
    )
    assert baseline.path == Path("/suffixed/catchem_control_oneapi")


def test_no_line_anywhere_is_no_baseline(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path)
    with pytest.raises(
        NoBaseline,
        match=r"no `baseline dir = ` line in .*rt_catchem_control_oneapi.log or .*run_catchem_control_oneapi.log",
    ):
        _resolve(checkout)


# ── the run-config section ──────────────────────────────────────────────────


def test_upload_evaluation_is_gone_and_refused() -> None:
    """The run zip in the output store holds what comparison.zip held; a
    config still naming the key is refused as unknown."""
    with pytest.raises(ValidationError, match="upload_evaluation"):
        WmComparisonSection.model_validate({"upload_evaluation": True})


def test_the_comparison_section_defaults() -> None:
    section = WmComparisonSection()
    assert section.enabled
    assert (section.atol, section.rtol, section.baseline_dir) == (0.0, 0.0, None)
    assert not section.against_staged_when_creating
    assert section.report_top_variables == 5
    assert section.plot == "off"
    # 20: catchem_control has 15 differing tracers, and at 10 the largest
    # absolute differences (dust, PM) crowded out DMS and MSA
    assert (section.plot_atol, section.plot_rtol, section.plot_max_variables) == (
        0.0,
        0.0,
        20,
    )
    run_section = UfsWeatherModelRunSection(
        git_url="https://github.com/benkozi/ufs-weather-model.git",
        ref="feature/cece-nuopc",
    )
    assert run_section.comparison == section


def test_the_comparison_section_validates() -> None:
    with pytest.raises(
        ValidationError, match="baseline_dir and against_staged_when_creating"
    ):
        WmComparisonSection(baseline_dir=Path("/x"), against_staged_when_creating=True)
    for bad in (
        {"atol": -1.0},
        {"plot": "always"},
        {"plot_max_variables": 0},
        {"unknown": 1},
    ):
        with pytest.raises(ValidationError):
            WmComparisonSection.model_validate(bad)
    assert (
        WmComparisonSection(baseline_dir=Path("~/b")).baseline_dir == Path.home() / "b"
    )
    # Run configs load as YAML 1.2 (models/strict_yaml.py): an unquoted
    # `plot: off` is the string off, not a boolean.
    loaded = load_yaml("plot: off\n")
    assert isinstance(loaded, dict)
    assert WmComparisonSection.model_validate(loaded).plot == "off"
    with pytest.raises(ValidationError):
        WmComparisonSection.model_validate({"plot": False})
