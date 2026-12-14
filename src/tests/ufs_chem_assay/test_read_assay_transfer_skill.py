"""The transfer-reading skill (.agents/skills/read-assay-transfer) as a
document: generic, in step with its pointer, and naming commands and flags
the harness has (`report --transfer` itself is tested in
test_transfer_report.py)."""

from pathlib import Path

import pytest

from cli.main import main

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SKILL = _REPO_ROOT / ".agents" / "skills" / "read-assay-transfer" / "SKILL.md"
_POINTER = _REPO_ROOT / ".claude" / "skills" / "read-assay-transfer" / "SKILL.md"


def _front_matter(path: Path) -> str:
    text = path.read_text()
    assert text.startswith("---\n")
    return text.split("---\n", 2)[1]


def test_the_pointer_carries_the_skills_name_and_description() -> None:
    # Agents that read .claude/skills trigger on the pointer's description,
    # the others on the skill's own: one text, in two files.
    assert _front_matter(_POINTER) == _front_matter(_SKILL)
    assert "name: read-assay-transfer\n" in _front_matter(_POINTER)
    assert ".agents/skills/read-assay-transfer/SKILL.md" in _POINTER.read_text()


def test_the_skill_names_commands_and_flags_the_harness_has(
    capsys: pytest.CaptureFixture[str],
) -> None:
    text = _SKILL.read_text()
    assert (
        "ops/assay report --transfer <payload.zip> --against <earlier payload.zip>"
        in text
    )
    assert "ops/assay report --transfer <payload> --against" in _POINTER.read_text()
    assert "record-benchmarks --transfer <payload> --dry-run" in text
    # The fetch step names fetch-transfer's own flags, into a gitignored home.
    with pytest.raises(SystemExit):
        main(["fetch-transfer", "--help"])
    fetch_usage = capsys.readouterr().out
    for flag in ("--list", "--platform", "--latest", "--dest", "--store", "--force"):
        assert flag in text
        assert flag in fetch_usage
    assert (
        "ops/assay fetch-transfer <graph run id or name> [<earlier one>] "
        "--dest .transfers" in text
    )
    # It points at the output store's run zip, which has the plots.
    assert "ASSAY_OUTPUT_STORE" in text
    assert "the git payload plus `wm-plots/`" in text
    assert "ASSAY_TRANSFER_S3_URI" not in text
    assert "\n.transfers/\n" in (_REPO_ROOT / ".gitignore").read_text()
    assert "ops/assay run --config-file <their run config>" in text
    # Every flag of `report` the skill names is one `report --help` lists.
    with pytest.raises(SystemExit):
        main(["report", "--help"])
    usage = capsys.readouterr().out
    for flag in ("--transfer", "--against", "--capture", "--tail", "--quiet"):
        assert flag in text
        assert flag in usage
    # The stopgap script the skill started with is gone, with its mentions.
    assert not (_SKILL.parent / "scripts").exists()
    assert "summarize_transfer" not in text + _POINTER.read_text()
    ops = (_REPO_ROOT / "ops" / "README.md").read_text()
    assert ".agents/skills/read-assay-transfer/SKILL.md" in ops
    assert "summarize_transfer" not in ops


@pytest.mark.parametrize("path", [_SKILL, _POINTER], ids=["skill", "pointer"])
def test_the_skill_is_generic(path: Path) -> None:
    text = path.read_text()
    for needle in ("Benjamin.Koziol", "bkoziol", "/Users/", "benkozi-work", "design/"):
        assert needle not in text, f"{path} contains {needle!r}"


def test_the_skill_reads_a_payload_of_one_graph_run() -> None:
    # A payload is one graph run, named by it; what it carried over is at
    # its own run's path; the report no longer marks anything as another
    # run's, and the payload never carries a tests root's other runs.
    text = _SKILL.read_text()
    assert "`assay-<platform>-<graph run id>.zip`" in _front_matter(_SKILL)
    for path in (
        "`runs/<graph run id>/`",
        "`runs/<earlier graph run id>/`",
        "runs/<graph run id>/tests/[<toolchain>/]<application>/<test run id>/tests-<job>.out",
        "`<root>/runs/<graph run id>/...` there is `runs/<graph run id>/...`",
    ):
        assert path in text
    for gone in ("not this run's", "<stamp>.zip", "probably been replaced"):
        assert gone not in text
