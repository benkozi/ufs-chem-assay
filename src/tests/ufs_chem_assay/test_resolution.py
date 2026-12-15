from pathlib import Path, PurePosixPath

import pytest

from resolution import (
    RESOLUTION_CONVENTIONS,
    ComboRoots,
    resolve_output_roots,
    select_suites,
)

_WORK = PurePosixPath("/work")


def test_relative_output_root_maps_under_work() -> None:
    roots = resolve_output_roots(
        "combo_runs", Path("/host/cece"), container_workdir=_WORK
    )
    assert roots == ComboRoots(
        host=Path("/host/cece/combo_runs"),
        driver=PurePosixPath("/work/combo_runs"),
        needs_mount=False,
    )
    assert roots.output_mount is None


def test_an_absolute_host_path_inside_the_checkout_needs_no_mount() -> None:
    roots = resolve_output_roots(
        "/host/cece/nested/runs", Path("/host/cece"), container_workdir=_WORK
    )
    assert roots == ComboRoots(
        host=Path("/host/cece/nested/runs"),
        driver=PurePosixPath("/work/nested/runs"),
        needs_mount=False,
    )


def test_an_absolute_host_path_outside_the_checkout_is_mounted_at_combo_runs() -> None:
    # Any host path: the driver sees it at the one fixed container path. A
    # path that only looks like the container's workdir is a host path too.
    for option in ("/elsewhere/runs", "/work/nested/runs", "/host/cece-other"):
        roots = resolve_output_roots(
            option, Path("/host/cece"), container_workdir=_WORK
        )
        assert roots == ComboRoots(
            host=Path(option),
            driver=RESOLUTION_CONVENTIONS.container_output_root,
            needs_mount=True,
        )
        assert roots.output_mount == (Path(option), PurePosixPath("/combo_runs"))


def test_inside_is_judged_on_the_resolved_paths(tmp_path: Path) -> None:
    # A root given through a symlink to the checkout (macOS: /var is
    # /private/var) is inside it; ".." out of the checkout is not.
    checkout = tmp_path / "cece"
    checkout.mkdir()
    (tmp_path / "link").symlink_to(checkout)
    inside = resolve_output_roots(
        str(tmp_path / "link" / "runs"), checkout, container_workdir=_WORK
    )
    assert (inside.driver, inside.needs_mount) == (PurePosixPath("/work/runs"), False)
    outside = resolve_output_roots(
        str(checkout / ".." / "runs"), checkout, container_workdir=_WORK
    )
    assert (outside.driver, outside.needs_mount) == (
        RESOLUTION_CONVENTIONS.container_output_root,
        True,
    )
    up = resolve_output_roots("../runs", checkout, container_workdir=_WORK)
    assert (up.host, up.needs_mount) == (checkout / ".." / "runs", True)


def test_workdir_is_the_adapters() -> None:
    # A different mount convention (CATChem's /opt/project) changes both sides.
    roots = resolve_output_roots(
        "runs", Path("/host/app"), container_workdir=PurePosixPath("/opt/project")
    )
    assert roots.host == Path("/host/app/runs")
    assert roots.driver == PurePosixPath("/opt/project/runs")


@pytest.fixture
def suite_roots(tmp_path: Path) -> tuple[Path, Path]:
    """Two search roots: root_a with a nested suite, root_b with a same-named
    suite at its top level plus a distinct one."""
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    (root_a / "nightly").mkdir(parents=True)
    root_b.mkdir()
    (root_a / "nightly" / "smoke-suite.yaml").touch()
    (root_a / "nightly" / "base.yaml").touch()  # a configuration file: not a suite
    (root_b / "smoke-suite.yaml").touch()
    (root_b / "regional-suite.yaml").touch()
    return root_a, root_b


def test_select_suites_literal_filename(suite_roots: tuple[Path, Path]) -> None:
    root_a, root_b = suite_roots
    selected = select_suites("regional-suite.yaml", [root_a, root_b])
    assert selected == [root_b / "regional-suite.yaml"]


def test_select_suites_finds_nested_files_recursively(
    suite_roots: tuple[Path, Path],
) -> None:
    root_a, _ = suite_roots
    selected = select_suites("smoke-suite.yaml", [root_a])
    assert selected == [root_a / "nightly" / "smoke-suite.yaml"]


def test_select_suites_relative_path_disambiguates(
    suite_roots: tuple[Path, Path],
) -> None:
    root_a, root_b = suite_roots
    selected = select_suites(r"nightly/smoke-suite\.yaml", [root_a, root_b])
    assert selected == [root_a / "nightly" / "smoke-suite.yaml"]


def test_select_suites_returns_every_match(suite_roots: tuple[Path, Path]) -> None:
    # Multiple matches are a multi-suite selection, not an error; ordered by
    # file name (then path) for determinism.
    root_a, root_b = suite_roots
    selected = select_suites(r".*-suite\.yaml", [root_a, root_b])
    assert selected == [
        root_b / "regional-suite.yaml",
        root_a / "nightly" / "smoke-suite.yaml",
        root_b / "smoke-suite.yaml",
    ]


def test_select_suites_no_match_lists_candidates(
    suite_roots: tuple[Path, Path],
) -> None:
    root_a, root_b = suite_roots
    with pytest.raises(ValueError, match="matches no suite") as excinfo:
        select_suites("absent-suite.yaml", [root_a, root_b])
    message = str(excinfo.value)
    assert "nightly/smoke-suite.yaml" in message
    assert "regional-suite.yaml" in message


def test_select_suites_overlapping_roots_deduplicate(
    suite_roots: tuple[Path, Path],
) -> None:
    root_a, _ = suite_roots
    # The same file via duplicate roots is one candidate, not an ambiguity.
    selected = select_suites("smoke-suite.yaml", [root_a, root_a])
    assert selected == [root_a / "nightly" / "smoke-suite.yaml"]


def test_select_suites_existing_file_bypasses_search(
    tmp_path: Path, suite_roots: tuple[Path, Path]
) -> None:
    root_a, _ = suite_roots
    outside = tmp_path / "outside.yaml"
    outside.touch()
    assert select_suites(str(outside), [root_a]) == [outside]


def test_select_suites_invalid_regex_raises(suite_roots: tuple[Path, Path]) -> None:
    root_a, _ = suite_roots
    with pytest.raises(ValueError, match=r"\*invalid\["):
        select_suites("*invalid[", [root_a])


def test_select_suites_only_considers_suite_files(
    suite_roots: tuple[Path, Path],
) -> None:
    # The -suite.yaml rule: a configuration's own YAML beside a suite is never
    # a candidate, so a catch-all regex cannot select it and the no-match
    # listing never names it.
    root_a, root_b = suite_roots
    assert root_a / "nightly" / "base.yaml" not in select_suites(".*", [root_a, root_b])
    with pytest.raises(ValueError, match="matches no suite") as excinfo:
        select_suites("absent-suite.yaml", [root_a, root_b])
    assert "base.yaml" not in str(excinfo.value)
