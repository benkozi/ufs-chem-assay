"""A run config may extend another (`extends:`): the named file is read first
and this one deep-merged over it — mappings key by key, scalars and lists
replacing — so a person's daily file names its root, transfer directory and
selection over the shared `config/gaea-c7.yaml` without copying it. The
effective config records the merged result with no `extends`, so it reruns
alone."""

from pathlib import Path

import pytest
import yaml

from applications.base import Stage
from identity import IDENTITY_CONVENTIONS
from tests.ufs_chem_assay.run_configs import TEMPLATES_DIR, load_run_config


def _write(path: Path, data: dict[str, object]) -> Path:
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    return path


def test_a_file_extends_a_template_relative_to_the_checkout(tmp_path: Path) -> None:
    daily = _write(
        tmp_path / "c7.local.yaml",
        {
            "extends": "config/gaea-c7.yaml",
            "root_dir": str(tmp_path / "root"),
            "selected_stages": ["source", "build", "test"],
        },
    )
    config = load_run_config(daily)
    template = load_run_config(TEMPLATES_DIR / "gaea-c7.yaml")
    assert config.root_dir == tmp_path / "root"
    assert config.selected_stages == [Stage.SOURCE, Stage.BUILD, Stage.TEST]
    # Everything else is the template's.
    assert config.platform == template.platform
    assert config.toolchains == template.toolchains
    assert config.slurm == template.slurm


def test_mappings_merge_and_lists_and_scalars_replace(tmp_path: Path) -> None:
    template = TEMPLATES_DIR / "gaea-c7.yaml"
    daily = _write(
        tmp_path / "daily.yaml",
        {
            "extends": str(template),  # absolute: used as given
            "root_dir": str(tmp_path),
            "slurm": {"qos": "debug"},
            "selected_stages": ["build"],
        },
    )
    base = load_run_config(template)
    config = load_run_config(daily)
    assert base.slurm is not None
    assert config.slurm is not None
    assert config.slurm.qos == "debug"
    assert config.slurm.account == base.slurm.account
    assert config.slurm.extra_args == base.slurm.extra_args
    assert config.selected_stages == [Stage.BUILD]


def test_a_list_replaces_the_base_list(tmp_path: Path) -> None:
    base = _write(
        tmp_path / "base.yaml",
        {
            "extends": "config/gaea-c7.yaml",
            "selected_stages": ["source", "build", "test"],
        },
    )
    daily = _write(
        tmp_path / "daily.yaml",
        {"extends": str(base), "root_dir": str(tmp_path), "selected_stages": ["test"]},
    )
    assert load_run_config(daily).selected_stages == [Stage.TEST]


def test_extends_chains(tmp_path: Path) -> None:
    daily = _write(
        tmp_path / "daily.yaml",
        {
            "extends": "config/gaea-c7.yaml",
            "root_dir": str(tmp_path / "root"),
            "selected_stages": ["source", "build", "test"],
        },
    )
    musica = _write(
        tmp_path / "musica.yaml",
        {
            "extends": str(daily),
            "selected_applications": ["catchem"],
            "selected_builds": ["musica"],
            "selected_stages": ["build", "test"],
        },
    )
    config = load_run_config(musica)
    assert config.root_dir == tmp_path / "root"
    assert config.selected_applications == ["catchem"]
    assert config.selected_builds == ["musica"]
    assert config.selected_stages == [Stage.BUILD, Stage.TEST]


def test_a_cycle_is_an_error_naming_the_files(tmp_path: Path) -> None:
    a = tmp_path / "a.yaml"
    b = tmp_path / "b.yaml"
    _write(a, {"extends": str(b)})
    _write(b, {"extends": str(a)})
    with pytest.raises(ValueError, match="cycle") as info:
        load_run_config(a)
    assert str(a) in str(info.value)
    assert str(b) in str(info.value)


def test_a_missing_base_is_an_error_naming_it(tmp_path: Path) -> None:
    daily = _write(tmp_path / "daily.yaml", {"extends": "config/no-such.yaml"})
    with pytest.raises(ValueError, match=r"no-such\.yaml") as info:
        load_run_config(daily)
    assert str(IDENTITY_CONVENTIONS.harness_root / "config" / "no-such.yaml") in str(
        info.value
    )
    assert str(daily) in str(info.value)


@pytest.mark.parametrize("value", [["config/gaea-c7.yaml"], 3, ""])
def test_extends_must_be_a_path(tmp_path: Path, value: object) -> None:
    daily = _write(tmp_path / "daily.yaml", {"extends": value})
    with pytest.raises(ValueError, match=r"extends: .* must name"):
        load_run_config(daily)


def test_a_base_that_is_not_a_mapping_is_an_error(tmp_path: Path) -> None:
    base = tmp_path / "base.yaml"
    base.write_text("- a list\n")
    daily = _write(tmp_path / "daily.yaml", {"extends": str(base)})
    with pytest.raises(ValueError, match="not a mapping"):
        load_run_config(daily)


def test_overrides_and_flags_apply_over_the_merged_file(tmp_path: Path) -> None:
    daily = _write(
        tmp_path / "daily.yaml",
        {"extends": "config/gaea-c7.yaml", "root_dir": str(tmp_path / "file")},
    )
    config = load_run_config(
        daily, root_dir=tmp_path / "flag", overrides=["slurm:qos=debug"]
    )
    assert config.root_dir == tmp_path / "flag"
    assert config.slurm is not None
    assert config.slurm.qos == "debug"


def test_the_effective_config_has_no_extends_and_loads_alone(tmp_path: Path) -> None:
    daily = _write(
        tmp_path / "daily.yaml",
        {
            "extends": "config/gaea-c7.yaml",
            "root_dir": str(tmp_path / "root"),
            "transfer": {"git": {"dir": str(tmp_path / "transfer")}},
            "selected_stages": ["build"],
        },
    )
    config = load_run_config(daily)
    effective = tmp_path / "run-config.yaml"
    config.to_yaml(effective)
    assert "extends" not in yaml.safe_load(effective.read_text())
    again = load_run_config(effective)
    assert again.root_dir == config.root_dir
    assert again.transfer == config.transfer
    assert again.selected_stages == [Stage.BUILD]
    assert again.toolchains == config.toolchains


def test_transfer_git_dir_defaults_to_none_and_expands_the_home(tmp_path: Path) -> None:
    assert load_run_config(TEMPLATES_DIR / "gaea-c7.yaml").transfer.git.dir is None
    daily = _write(
        tmp_path / "daily.yaml",
        {"extends": "config/gaea-c7.yaml", "transfer": {"git": {"dir": "~/transfer"}}},
    )
    assert load_run_config(daily).transfer.git.dir == Path.home() / "transfer"


def test_a_personal_git_dir_merges_with_the_templates_limit(tmp_path: Path) -> None:
    # The shared template carries the limit, the personal file the directory:
    # extends: merges the transfer: mappings key by key.
    template = _write(
        tmp_path / "template.yaml",
        {"extends": "config/gaea-c7.yaml", "transfer": {"git": {"max_mb": 40}}},
    )
    daily = _write(
        tmp_path / "daily.yaml",
        {"extends": str(template), "transfer": {"git": {"dir": "~/transfer"}}},
    )
    git = load_run_config(daily).transfer.git
    assert (git.dir, git.max_mb) == (Path.home() / "transfer", 40.0)


def test_a_missing_file_is_an_error_naming_it(tmp_path: Path) -> None:
    # A ValueError like every other bad config, so the commands report it.
    missing = tmp_path / "no-such.yaml"
    with pytest.raises(ValueError, match="does not exist") as info:
        load_run_config(missing)
    assert not isinstance(info.value, FileNotFoundError)
    assert str(missing) in str(info.value)


@pytest.mark.parametrize("which", ["file", "base"])
def test_malformed_yaml_is_an_error_naming_the_file(tmp_path: Path, which: str) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("platform: [ursa\n")
    path = bad
    if which == "base":
        path = _write(tmp_path / "daily.yaml", {"extends": str(bad)})
    with pytest.raises(ValueError, match="is not valid YAML") as info:
        load_run_config(path)
    assert str(bad) in str(info.value)


def test_a_run_config_is_yaml_1_2_like_an_override(tmp_path: Path) -> None:
    # An unquoted `on` is the word, as it is in --override, so a string
    # field keeps what was written (YAML 1.1 made it a boolean, which the
    # field then refused); a boolean field still reads `no` as false.
    daily = tmp_path / "daily.yaml"
    daily.write_text(
        f"extends: {TEMPLATES_DIR / 'ursa.yaml'}\n"
        f"root_dir: {tmp_path}\n"
        "slurm:\n  qos: on\n"
        "harness:\n  submit_only: no\n"
    )
    config = load_run_config(daily)
    assert config.slurm is not None
    assert config.slurm.qos == "on"
    assert config.harness.submit_only is False
