"""What rt.sh compared a weather-model test against, read from the checkout
and rt.sh's own logs; the harness never owns weather-model baselines.

`read_test_definition` reads a test's LIST_FILES, CNTL_DIR and nccmp
variables statically: the last literal assignment in tests/tests/<target>,
over tests/default_vars.sh, with the run's test_vars on top (the wrapper
assigns them after sourcing the test). A value that needs the shell (`$`,
a backquote) is refused, not guessed.

`resolve_baseline` takes the directory from rt.sh's `baseline dir = ...`
line, which run_test.sh prints in every mode (-c included), from the rt_
log first and the run_ log second. Kinds are rt.sh's own names: `rtpwd`
(its RTPWD, the staged default or one test_env exported), `new_baseline`
(-m, where rt.sh set RTPWD=NEW_BASELINE), and `override`, the one
harness-only kind (comparison.baseline_dir)."""

from __future__ import annotations

import re
import shlex
from collections.abc import Collection, Iterator, Mapping
from pathlib import Path
from typing import Literal

from pydantic import ConfigDict, Field

from applications.ufs_weather_model.cli import WmComparisonSection
from applications.ufs_weather_model.rt_conf import WmRunManifest
from comparison import NccmpRules
from models.base import StrictModel


class WmBaselineConventions(StrictModel):
    """How rt.sh test definitions and logs are read."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    defaults: dict[str, str] = Field(
        {"CMP_DATAONLY": "false", "nccmp_exclude": "", "nccmp_exclude_attr": ""},
        description=(
            "The variables a test definition is made of, with rt.sh's defaults for "
            "those default_vars.sh sets (default_vars.sh:451-453)"
        ),
    )
    required: tuple[str, ...] = Field(
        ("LIST_FILES", "CNTL_DIR"),
        description="The variables every test definition must set",
    )
    assignment: re.Pattern[str] = Field(
        re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.DOTALL),
        description=(
            "A shell assignment, `export` or not: the variable and its raw value"
        ),
    )
    source: re.Pattern[str] = Field(
        re.compile(r"^\s*(?:source|\.)\s+(.+)$"),
        description="A `source` or `.` line: what it sources",
    )
    block_open: re.Pattern[str] = Field(
        re.compile(r"^\s*(?:if|case|for|while|until|select)\b"),
        description=(
            "A line opening a shell block whose settings depend on the shell (a "
            "condition, a loop)"
        ),
    )
    block_close: re.Pattern[str] = Field(
        re.compile(r"(?:^|[\s;])(?:fi|esac|done)\s*(?:#.*)?$"),
        description="A line closing such a block (`fi`, `esac`, `done`)",
    )
    function: re.Pattern[str] = Field(
        re.compile(
            r"^\s*(?:function\s+[A-Za-z_][A-Za-z0-9_]*(?:\s*\(\))?|[A-Za-z_][A-Za-z0-9_]*\s*\(\))\s*\{?\s*$"
        ),
        description="A shell function's header, either form",
    )
    function_close: re.Pattern[str] = Field(
        re.compile(r"^\s*\}\s*$"),
        description="A line closing a shell function",
    )
    sourced_test: re.Pattern[str] = Field(
        re.compile(r"(?:\$\{PATHRT\}/|\$PATHRT/)?tests/([A-Za-z0-9_.-]+)"),
        description=(
            "The only forms the weather model's tests use to source another test."
        ),
    )
    max_source_depth: int = Field(
        8,
        description="How deep tests may source tests before the definition is refused",
    )
    baseline_line: re.Pattern[str] = Field(
        re.compile(r"^baseline dir = (.+)$"),
        description="The line of an rt.sh log naming the baseline directory",
    )
    comparing_line: re.Pattern[str] = Field(
        re.compile(
            r"^ Comparing (?P<member>\S+) \.+(?:USING (?:NC)?CMP\.+)?(?P<error>ERROR\.+)?"
            r"(?P<verdict>OK|NOT IDENTICAL|MISSING file|MISSING baseline)\s*$"
        ),
        description="The line of an rt.sh log giving one member's comparison verdict",
    )
    staged_date: re.Pattern[str] = Field(
        re.compile(r"develop-(\d{8})"),
        description="The date in a staged baseline directory's name (develop-YYYYMMDD)",
    )
    bl_date: re.Pattern[str] = Field(
        re.compile(r"^\s*(?:export\s+)?BL_DATE=(\d{8})\s*$", re.MULTILINE),
        description="The BL_DATE assignment in rt.sh's bl_date.conf",
    )


WM_BASELINE_CONVENTIONS = WmBaselineConventions()


class NoBaseline(ValueError):
    """rt.sh compared nothing this harness can find; the message says why."""


class WmTestDefinition(StrictModel):
    """The parts of a weather-model test that say what rt.sh compares."""

    target: str = Field(description="The test name (tests/tests/<target>)")
    list_files: list[str] = Field(
        description="LIST_FILES: the members rt.sh compares, relative to the run and baseline directories"
    )
    cntl_dir: str = Field(
        description="CNTL_DIR: the test's baseline directory name, before _<compiler>"
    )
    cmp_dataonly: bool = Field(
        description="CMP_DATAONLY: true drops nccmp -g (rt.sh tests `== false`, so anything else is true)"
    )
    nccmp_exclude: str = Field(
        description="nccmp_exclude: nccmp options, passed verbatim"
    )
    nccmp_exclude_attr: str = Field(
        description="nccmp_exclude_attr: nccmp options, passed verbatim"
    )

    def rules(self) -> NccmpRules:
        """The nccmp rules rt.sh compares this test by."""
        return NccmpRules.from_rt_options(
            cmp_dataonly=self.cmp_dataonly,
            nccmp_exclude=self.nccmp_exclude,
            nccmp_exclude_attr=self.nccmp_exclude_attr,
        )


def _statements(text: str) -> Iterator[str]:
    """The file's lines, continuations joined, and an assignment whose
    quoted value spans lines (valid bash, used by some tests' LIST_FILES)
    kept whole."""
    buffer = ""
    for line in text.replace("\\\n", "").splitlines():
        if not buffer and WM_BASELINE_CONVENTIONS.assignment.match(line) is None:
            yield line
            continue
        buffer = f"{buffer}\n{line}" if buffer else line
        try:
            shlex.split(buffer, comments=True)
        except ValueError:
            continue  # an open quote: the value goes on
        yield buffer
        buffer = ""
    if buffer:
        yield buffer  # never closed: the value's own check reports it


def _assignments(
    path: Path, names: Collection[str], *, follow: Path | None, depth: int = 0
) -> dict[str, tuple[Path, str]]:
    """The last raw assignment of each of `names` in the shell file `path`,
    in execution order; with `follow` (the tests/ directory), a `source
    tests/<name>` (or `"${PATHRT}"/tests/<name>`) is read where it stands.
    ValueError for one of `names` set inside a conditional, loop or
    function: its value depends on the shell."""
    found: dict[str, tuple[Path, str]] = {}
    watched = re.compile(
        r"(?:^|[\s;()])(?:export\s+)?("
        + "|".join(re.escape(name) for name in names)
        + r")="
    )
    nesting = 0
    for statement in _statements(path.read_text()):
        opens = WM_BASELINE_CONVENTIONS.block_open.match(
            statement
        ) or WM_BASELINE_CONVENTIONS.function.match(statement)
        closes = WM_BASELINE_CONVENTIONS.block_close.search(
            statement
        ) or WM_BASELINE_CONVENTIONS.function_close.match(statement)
        if (nesting > 0 or opens) and (setting := watched.search(statement)):
            raise ValueError(
                f"{path}: {setting[1]} is set inside a conditional, loop or "
                f"function (`{statement.strip()}`): its value depends on the shell"
            )
        nesting = max(0, nesting + bool(opens) - bool(closes))
        if nesting > 0 or opens:
            continue
        assignment = WM_BASELINE_CONVENTIONS.assignment.match(statement)
        if assignment is not None:
            if assignment[1] in names:
                found[assignment[1]] = (path, assignment[2])
            continue
        sourced = WM_BASELINE_CONVENTIONS.source.match(statement)
        if sourced is None or follow is None:
            continue
        words = shlex.split(sourced[1], comments=True)
        test = (
            WM_BASELINE_CONVENTIONS.sourced_test.fullmatch(words[0])
            if len(words) == 1
            else None
        )
        if test is None or depth >= WM_BASELINE_CONVENTIONS.max_source_depth:
            raise ValueError(f"{path}: cannot follow `{statement.strip()}`")
        other = follow / "tests" / test[1]
        if not other.is_file():
            raise ValueError(f"{path}: `{statement.strip()}` names no file ({other})")
        found |= _assignments(other, names, follow=follow, depth=depth + 1)
    return found


def _literal(name: str, path: Path, raw: str) -> str:
    """The value of `name=raw` as bash would assign it; ValueError for one
    that needs the shell."""
    where = f"{name} in {path}"
    try:
        words = shlex.split(raw, comments=True)
    except ValueError as exc:
        raise ValueError(f"{where} cannot be read: {exc}") from exc
    # Conservative: a single-quoted `$` is literal to bash, refused here.
    if any(char in word for word in words for char in "$`"):
        raise ValueError(f"{where} is not a literal: {' '.join(words)!r}")
    if len(words) > 1:
        raise ValueError(f"{where} is not one word: {raw.strip()!r}")
    return words[0] if words else ""


def read_test_definition(
    checkout: Path, target: str, test_vars: Mapping[str, str]
) -> WmTestDefinition:
    """tests/tests/<target> over tests/default_vars.sh, test_vars last;
    ValueError naming the file and key when something cannot be read."""
    tests = checkout / "tests"
    test_file, defaults_file = tests / "tests" / target, tests / "default_vars.sh"
    for path in (defaults_file, test_file):
        if not path.is_file():
            raise ValueError(f"{path.relative_to(checkout)} is missing in {checkout}")
    names = [*WM_BASELINE_CONVENTIONS.required, *WM_BASELINE_CONVENTIONS.defaults]
    raw = _assignments(defaults_file, WM_BASELINE_CONVENTIONS.defaults, follow=None)
    raw |= _assignments(test_file, names, follow=tests)
    values = WM_BASELINE_CONVENTIONS.defaults | {
        name: _literal(name, *where) for name, where in raw.items()
    }
    values |= {key: value for key, value in test_vars.items() if key in names}
    for key in WM_BASELINE_CONVENTIONS.required:
        if key not in values:
            raise ValueError(f"{test_file} sets no {key}")
    return WmTestDefinition(
        target=target,
        list_files=values["LIST_FILES"].split(),
        cntl_dir=values["CNTL_DIR"],
        cmp_dataonly=values["CMP_DATAONLY"] != "false",
        nccmp_exclude=values["nccmp_exclude"],
        nccmp_exclude_attr=values["nccmp_exclude_attr"],
    )


class WmBaseline(StrictModel):
    """The directory a test's run is compared against, and where that came from."""

    path: Path = Field(
        description="The baseline directory of the test (<root>/<CNTL_DIR>_<compiler>)"
    )
    kind: Literal["rtpwd", "new_baseline", "override"] = Field(
        description="rtpwd: rt.sh's RTPWD; new_baseline: -m's NEW_BASELINE; override: comparison.baseline_dir"
    )
    rtpwd_source: Literal["default", "test_env"] | None = Field(
        default=None,
        description="For rtpwd: rt.sh's staged default, or the RTPWD test_env exported; None otherwise",
    )
    bl_date: str | None = Field(
        default=None,
        description="For the default rtpwd: develop-<date> in the path, else bl_date.conf's BL_DATE",
    )
    rt_baseline_dir: Path | None = Field(
        default=None,
        description="The directory rt.sh's log names (differs from path for an override); None when no log says",
    )
    source: str = Field(
        description="Where the path came from: <log>:<line> relative to the checkout, or `override`"
    )


def _log_candidates(
    checkout: Path,
    machine: str,
    test_id: str,
    rt_suffix: str,
    kinds: tuple[str, ...],
) -> list[Path]:
    logs = checkout / "tests" / "logs" / f"log_{machine}"
    suffixes = dict.fromkeys([rt_suffix, ""])
    return [
        logs / f"{kind}_{test_id}{suffix}.log" for suffix in suffixes for kind in kinds
    ]


def find_rt_log(
    checkout: Path, machine: str, test_id: str, rt_suffix: str
) -> Path | None:
    """The test's rt_ log (RT_LOG), suffixed name first; None without one."""
    return next(
        (
            log
            for log in _log_candidates(checkout, machine, test_id, rt_suffix, ("rt",))
            if log.is_file()
        ),
        None,
    )


def read_rt_verdicts(rt_log: Path) -> dict[str, str]:
    """rt.sh's own verdict per member from its ` Comparing <member> ...`
    lines: OK, NOT IDENTICAL, MISSING file, MISSING baseline, or ERROR
    (nccmp or cmp failed to run; rt.sh then also logs NOT IDENTICAL). A
    line without a verdict is left out; no log is no verdicts."""
    if not rt_log.is_file():
        return {}
    verdicts: dict[str, str] = {}
    for line in rt_log.read_text(errors="replace").splitlines():
        match = WM_BASELINE_CONVENTIONS.comparing_line.match(line)
        if match is not None:
            verdicts[match["member"]] = "ERROR" if match["error"] else match["verdict"]
    return verdicts


def _logged_baseline(
    checkout: Path, machine: str, test_id: str, rt_suffix: str
) -> tuple[Path, str] | None:
    """rt.sh's `baseline dir = ` line, rt_ log first, run_ log second;
    rt.sh clears RT_SUFFIX after each compile, so the suffixed names are
    tried first and the plain ones after."""
    for log in _log_candidates(checkout, machine, test_id, rt_suffix, ("rt", "run")):
        if not log.is_file():
            continue
        for number, line in enumerate(
            log.read_text(errors="replace").splitlines(), start=1
        ):
            match = WM_BASELINE_CONVENTIONS.baseline_line.match(line)
            if match is not None:
                return Path(match[1].strip()), f"{log.relative_to(checkout)}:{number}"
    return None


def _bl_date(checkout: Path, path: Path) -> str | None:
    match = WM_BASELINE_CONVENTIONS.staged_date.search(str(path))
    if match is not None:
        return match[1]
    conf = checkout / "tests" / "bl_date.conf"
    found = (
        WM_BASELINE_CONVENTIONS.bl_date.search(conf.read_text())
        if conf.is_file()
        else None
    )
    return None if found is None else found[1]


def resolve_baseline(
    *,
    checkout: Path,
    machine: str,
    test_id: str,
    cntl_dir: str,
    manifest: WmRunManifest,
    comparison: WmComparisonSection,
) -> WmBaseline:
    """The baseline directory of the test `test_id` (<run name>_<compiler>),
    NoBaseline when there is none to compare against."""
    logs = checkout / "tests" / "logs" / f"log_{machine}"
    logged = _logged_baseline(
        checkout, machine, test_id, manifest.test_env.get("RT_SUFFIX", "")
    )
    rt_dir = None if logged is None else logged[0]
    if comparison.baseline_dir is not None:
        return WmBaseline(
            path=comparison.baseline_dir / f"{cntl_dir}_{manifest.compiler}",
            kind="override",
            rt_baseline_dir=rt_dir,
            source="override",
        )
    if manifest.create_baseline and not comparison.against_staged_when_creating:
        raise NoBaseline("create_baseline: rt.sh compared nothing")
    if logged is None:
        raise NoBaseline(
            f"no `baseline dir = ` line in {logs / f'rt_{test_id}.log'} or "
            f"{logs / f'run_{test_id}.log'}"
        )
    path, source = logged
    if manifest.compare_new_baseline:
        return WmBaseline(
            path=path, kind="new_baseline", rt_baseline_dir=path, source=source
        )
    from_env = "RTPWD" in manifest.test_env
    return WmBaseline(
        path=path,
        kind="rtpwd",
        rtpwd_source="test_env" if from_env else "default",
        bl_date=None if from_env else _bl_date(checkout, path),
        rt_baseline_dir=path,
        source=source,
    )
