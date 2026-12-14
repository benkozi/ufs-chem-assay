"""Shipped `config/ursa-wm-rt.yaml` and `config/gaea-c7-wm-rt.yaml` templates:
load validation, `--dry-run` script/DAG rendering, and sweepable variants."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from applications.ufs_weather_model.cli import UfsWeatherModelRunSection
from cli.graph import NodeKind, read_graph
from cli.main import main
from cli.sessions import current_layout
from tests.ufs_chem_assay.run_configs import TEMPLATES_DIR, load_run_config


@pytest.mark.parametrize(
    ("filename", "platform"),
    [
        ("ursa-wm-rt.yaml", "ursa"),
        ("gaea-c7-wm-rt.yaml", "gaea-c7"),
    ],
)
def test_wm_rt_templates_load_and_pass_dry_run(
    tmp_path: Path, filename: str, platform: str
) -> None:
    template = TEMPLATES_DIR / filename
    config = load_run_config(template)
    assert config.platform.value == platform
    assert config.application_names == ["ufs-weather-model"]
    assert list(config.toolchains) == ["oneapi"]
    assert config.transfer.git.max_mb == 25.0

    section = config.applications["ufs-weather-model"]
    assert isinstance(section, UfsWeatherModelRunSection)
    assert section.fetch_deps is True
    assert section.targets == ["catchem_control"]
    assert section.skip_baseline is False
    assert section.tests.enabled is True
    # The comparison block spells out the defaults.
    assert section.comparison == type(section.comparison)()

    rc = main(
        [
            "run",
            f"--config-file={template}",
            f"--root-dir={tmp_path}",
            "--stage",
            "source",
            "--stage",
            "test",
            "--dry-run",
        ]
    )
    assert rc == 0

    scripts = current_layout(tmp_path).scripts_dir
    assert (scripts / "01-source-ufs-weather-model-oneapi.sh").is_file()
    test_script = scripts / "04-test-ufs-weather-model-oneapi.sh"
    assert test_script.is_file()
    assert not (scripts / "04-test-ufs-weather-model-oneapi.sbatch").exists()
    text = test_script.read_text()
    assert "prepare-wm-rt" in text
    assert "./rt.sh" in text
    assert "evaluate-tests" in text

    graph = read_graph(tmp_path)
    assert graph is not None
    assert list(graph.nodes) == [
        "01-source-ufs-weather-model-oneapi",
        "04-test-ufs-weather-model-oneapi",
    ]
    test_node = graph.nodes["04-test-ufs-weather-model-oneapi"]
    assert test_node.kind is NodeKind.LOCAL
    assert test_node.sbatch_script is None
    assert test_node.needs == ["01-source-ufs-weather-model-oneapi"]


@pytest.mark.parametrize("filename", ["ursa-wm-rt.yaml", "gaea-c7-wm-rt.yaml"])
def test_every_commented_block_is_valid_once_uncommented(
    tmp_path: Path, filename: str
) -> None:
    # `# key:` lines followed by deeper `#   ...` lines are blocks meant to
    # be uncommented in place: doing so keeps the config valid.
    text = (TEMPLATES_DIR / filename).read_text()
    block = re.compile(r"^( *)# ((?:s3|builds):.*\n(?:\1#   .*\n)+)", re.MULTILINE)
    assert len(block.findall(text)) == 2
    uncommented = block.sub(
        lambda m: m[1] + re.sub(rf"(?m)^{m[1]}#   ", m[1] + "  ", m[2]), text
    )
    path = tmp_path / filename
    path.write_text(uncommented)
    config = load_run_config(path)
    assert config.transfer.s3 is not None
    assert config.transfer.s3.uri == "s3://ufs-chem/assay-logs"
    section = config.applications["ufs-weather-model"]
    assert isinstance(section, UfsWeatherModelRunSection)
    assert sorted(section.builds) == ["threaded", "unthreaded"]
