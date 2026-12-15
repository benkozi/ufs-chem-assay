"""selection.py: the one place a session's suites are resolved — shared by
pytest's sessionstart and the CLI's fetch — against the checked-in tree and
fabricated roots. No subprocess here; the subprocess-level selection tests
stay in test_suite_selection.py."""

from pathlib import Path

import pytest

from platforms import Platform
from selection import SELECTION_CONVENTIONS, ResolvedSuites, resolve_suites
from settings import Settings


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {"platform": Platform.LOCAL}
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def test_builtin_config_dir_is_the_checked_in_tree() -> None:
    assert (
        Path(__file__).resolve().parents[1] / "config"
        == SELECTION_CONVENTIONS.builtin_config_dir
    )
    assert (
        SELECTION_CONVENTIONS.builtin_config_dir
        / "cece"
        / "maccity"
        / "simple-maccity-suite.yaml"
    ).is_file()


def test_bare_selection_without_application_or_suite_is_an_error() -> None:
    with pytest.raises(ValueError, match="pass --application or --suite-config"):
        resolve_suites(_settings(), None)


def test_default_suite_resolves_with_explicit_application() -> None:
    resolved = resolve_suites(_settings(application="cece"), None)
    assert isinstance(resolved, ResolvedSuites)
    assert resolved.application.name == "cece"
    assert [suite.name for _, suite in resolved.suites] == ["simple-maccity"]
    (path, suite) = resolved.suites[0]
    assert path.name == "simple-maccity-suite.yaml"
    assert suite.config_path.is_file()  # resolved, not raw


def test_regex_selects_several_suites_in_name_order() -> None:
    resolved = resolve_suites(_settings(), r"exhaustive-maccity-.*-suite\.yaml")
    assert [suite.name for _, suite in resolved.suites] == [
        "exhaustive-maccity-asserted",
        "exhaustive-maccity-run-only",
    ]


def test_explicit_application_drops_other_applications_suites(tmp_path: Path) -> None:
    other = tmp_path / "other-suite.yaml"
    other.write_text(
        "name: other\napplication: stub\nconfig_path: x.yaml\ntimeout_s: 5\n"
    )
    # An unknown application in a dropped suite is still an error at peek time.
    with pytest.raises(ValueError, match="unknown application 'stub'"):
        resolve_suites(
            _settings(application="cece", suite_config_search_path=[tmp_path]),
            ".*-suite.yaml",
        )


def test_no_match_is_a_value_error_listing_candidates() -> None:
    with pytest.raises(ValueError, match="matches no suite") as excinfo:
        resolve_suites(_settings(), "absent-suite.yaml")
    assert "simple-maccity-suite.yaml" in str(excinfo.value)


def test_duplicate_suite_names_are_rejected(
    tmp_path: Path, cece_config_path: Path
) -> None:
    for sub in ("a", "b"):
        (tmp_path / sub).mkdir()
        (tmp_path / sub / "dup-suite.yaml").write_text(
            f"name: dup\nconfig_path: {cece_config_path}\ntimeout_s: 5\n"
        )
    with pytest.raises(ValueError, match="defined by both"):
        resolve_suites(
            _settings(suite_config_search_path=[tmp_path]), r".*/dup-suite\.yaml"
        )


def test_root_dir_flows_into_config_path_resolution(
    tmp_path: Path, cece_config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout = tmp_path / "checkout"
    (checkout / "configs").mkdir(parents=True)
    (checkout / "configs" / "base.yaml").write_text(cece_config_path.read_text())
    (tmp_path / "anchored-suite.yaml").write_text(
        "name: anchored\nconfig_path: ${CECE_ROOT_DIR}/configs/base.yaml\ntimeout_s: 5\n"
    )
    monkeypatch.setenv("CECE_ROOT_DIR", str(checkout))
    resolved = resolve_suites(
        _settings(suite_config_search_path=[tmp_path]), "anchored-suite.yaml"
    )
    assert resolved.app_settings.root_dir == checkout
    assert (
        resolved.suites[0][1].config_path
        == (checkout / "configs" / "base.yaml").resolve()
    )


def test_unreadable_suite_is_a_value_error(tmp_path: Path) -> None:
    (tmp_path / "bad-suite.yaml").write_text("name: [unclosed\n")
    with pytest.raises(ValueError, match="bad-suite"):
        resolve_suites(
            _settings(suite_config_search_path=[tmp_path]), r".*-suite\.yaml"
        )


def test_explicit_application_skips_other_suites_and_needs_one_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from applications.registry import REGISTRY
    from tests.ufs_chem_assay.stubs import stub_application

    monkeypatch.setitem(REGISTRY, "stub", stub_application())
    (tmp_path / "other-suite.yaml").write_text(
        "name: other\napplication: stub\nconfig_path: x.yaml\ntimeout_s: 5\n"
    )
    with caplog.at_level("INFO"):
        resolved = resolve_suites(
            _settings(application="cece", suite_config_search_path=[tmp_path]),
            r"(other|simple-maccity)-suite\.yaml",
        )
    assert [s.name for _, s in resolved.suites] == ["simple-maccity"]
    assert any("application stub, skipped" in r.getMessage() for r in caplog.records)
    with pytest.raises(ValueError, match="none of the selected suites is a cece suite"):
        resolve_suites(
            _settings(application="cece", suite_config_search_path=[tmp_path]),
            "other-suite.yaml",
        )
    with pytest.raises(ValueError, match="several applications"):
        resolve_suites(
            _settings(suite_config_search_path=[tmp_path]),
            r"(other|simple-maccity)-suite\.yaml",
        )


def test_missing_config_path_is_a_value_error(tmp_path: Path) -> None:
    (tmp_path / "gone-suite.yaml").write_text(
        "name: gone\nconfig_path: absent.yaml\ntimeout_s: 5\n"
    )
    with pytest.raises(ValueError, match="does not exist"):
        resolve_suites(
            _settings(suite_config_search_path=[tmp_path]), "gone-suite.yaml"
        )


def test_a_session_cannot_run_an_application_without_a_driver_suite() -> None:
    # pytest --application catchem, fetch --application catchem: refused
    # before any suite is looked for.
    with pytest.raises(ValueError, match="catchem has no driver suite"):
        resolve_suites(_settings(application="catchem"), None)
    with pytest.raises(ValueError, match="kokkos-smoke has no driver suite"):
        resolve_suites(_settings(application="kokkos-smoke"), r".*-suite\.yaml")
    # And the hint for a bare session names only what a session can run.
    with pytest.raises(
        ValueError, match=r"applications with a driver suite: \['cece', 'monetio'\]"
    ):
        resolve_suites(_settings(), None)
