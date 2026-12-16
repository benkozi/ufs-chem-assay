"""The weather-model comparison skill (.agents/skills/analyze-wm-comparison)
as a document: generic, in step with its pointer, and naming commands,
flags, comparison columns, staged files and defaults the harness has."""

import re
from pathlib import Path

import pytest

from applications.ufs_weather_model.cli import WmComparisonSection
from applications.ufs_weather_model.evaluate import WM_EVAL_CONVENTIONS
from cli.main import main
from comparison import COMPARISON_CONVENTIONS

_REPO_ROOT = Path(__file__).resolve().parents[3]
_NAME = "analyze-wm-comparison"
_SKILL = _REPO_ROOT / ".agents" / "skills" / _NAME / "SKILL.md"
_POINTER = _REPO_ROOT / ".claude" / "skills" / _NAME / "SKILL.md"


def _front_matter(path: Path) -> str:
    text = path.read_text()
    assert text.startswith("---\n")
    return text.split("---\n", 2)[1]


def _usage(capsys: pytest.CaptureFixture[str], command: str) -> str:
    with pytest.raises(SystemExit):
        main([command, "--help"])
    return capsys.readouterr().out


def test_the_pointer_carries_the_skills_name_and_description() -> None:
    # Agents that read .claude/skills trigger on the pointer's description,
    # the others on the skill's own: one text, in two files.
    assert _front_matter(_POINTER) == _front_matter(_SKILL)
    assert f"name: {_NAME}\n" in _front_matter(_POINTER)
    assert f".agents/skills/{_NAME}/SKILL.md" in _POINTER.read_text()
    # It starts where the transfer-reading skill leaves off.
    assert "read-assay-transfer" in _SKILL.read_text()


@pytest.mark.parametrize(
    ("command", "flags"),
    [
        ("fetch-transfer", ("--list", "--platform", "--dest")),
        ("report", ("--transfer", "--against")),
        (
            "evaluate-tests",
            (
                "--root-dir",
                "--run-id",
                "--application",
                "--toolchain",
                "--test-run-id",
                "--exit-status",
            ),
        ),
        ("transfer", ("--config-file", "--run")),
    ],
)
def test_the_skill_names_commands_and_flags_the_harness_has(
    capsys: pytest.CaptureFixture[str], command: str, flags: tuple[str, ...]
) -> None:
    text = _SKILL.read_text()
    usage = _usage(capsys, command)
    assert f"ops/assay {command}" in text
    for flag in flags:
        assert flag in text
        assert flag in usage


def test_the_skill_names_columns_the_comparison_writes() -> None:
    # Every `column` the skill's table section names is a column of
    # baseline-comparison.csv.
    text = _SKILL.read_text()
    section = text.split("## The comparison table", 1)[1].split("\n## ", 1)[0]
    named = set(re.findall(r"`([a-z_]+)`", section))
    assert named, "the table section names no columns"
    assert named <= set(COMPARISON_CONVENTIONS.directory_columns), named - set(
        COMPARISON_CONVENTIONS.directory_columns
    )
    for column in ("max_abs_diff", "baseline_abs_max", "n_mismatched", "plotted"):
        assert column in named


def test_the_skill_names_files_the_evaluation_stages() -> None:
    text = _SKILL.read_text()
    for name in WM_EVAL_CONVENTIONS.run_artifact_files:
        if name != "ESMF_Profile.summary":
            assert f"`{name}`" in text
    for name in ("baseline-comparison.csv", "metadata-changes.csv", "wm-summary.yaml"):
        assert name in text


def test_the_skill_states_the_plot_limits_default() -> None:
    default = WmComparisonSection().plot_max_variables
    assert f"`plot_max_variables` ({default} by default)" in _SKILL.read_text()


@pytest.mark.parametrize("path", [_SKILL, _POINTER], ids=["skill", "pointer"])
def test_the_skill_is_generic(path: Path) -> None:
    text = path.read_text()
    for needle in (
        "Benjamin.Koziol",
        "bkoziol",
        "/Users/",
        "/scratch",
        "benkozi",
        "design/",
        "coupling-protos",
    ):
        assert needle not in text, f"{path} contains {needle!r}"


def test_the_readme_points_at_the_skill() -> None:
    readme = (_REPO_ROOT / "README.md").read_text()
    assert f"(.agents/skills/{_NAME}/SKILL.md)" in readme
