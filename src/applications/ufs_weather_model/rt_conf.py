"""Per-run `rt.conf` filtering and temporary untracked `test_vars` wrappers for
`ufs-weather-model`.

`tests/rt.sh -l <file>` reads a custom `rt.conf` without touching the checkout's
tracked `tests/rt.conf`. Because `tests/default_vars.sh` unconditionally resets
`THRD=1` inside `run_test.sh`, runtime variable overrides (`test_vars`) are
applied via a temporary untracked wrapper `tests/tests/__assay_<variant>_<target>`
that sources `tests/<target>` first (preserving `CNTL_DIR` for baseline
comparison) and is deleted on exit.
"""

from __future__ import annotations

import shlex
from collections.abc import Mapping, Sequence
from pathlib import Path

from pydantic import Field

from models.base import StrictModel


class GeneratedRtConf(StrictModel):
    """The filtered `rt.conf` text, compile IDs, effective run names, and any
    temporary `tests/tests/` wrapper files to write before invoking `rt.sh`."""

    rt_conf_text: str = Field(
        description="Contents of the generated per-run rt.conf passed to rt.sh -l"
    )
    compile_ids: list[str] = Field(
        description=("Matched compile IDs (<compile_name>_<compiler>) in rt.conf order")
    )
    run_names: dict[str, str] = Field(
        description=(
            "Mapping from each configured target name to the effective RUN test "
            "name placed in the generated rt.conf"
        )
    )
    wrapper_files: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Temporary untracked files to create under <checkout>/tests/tests/, "
            "keyed by filename"
        ),
    )


class WmRunManifest(StrictModel):
    """Provenance record written by `prepare-wm-rt` to `<tests_root>/wm-run-env.yaml`."""

    compiler: str = Field(description="Compiler name matched in rt.conf")
    targets: list[str] = Field(description="Configured WM regression test targets")
    compile_ids: list[str] = Field(
        description="Compile IDs (<name>_<compiler>) scheduled in rt.conf"
    )
    run_names: dict[str, str] = Field(
        description="Mapping from configured target name to effective RUN name in rt.conf"
    )
    wrapper_files: list[str] = Field(
        default_factory=list,
        description="Temporary untracked wrapper filenames created under tests/tests/",
    )
    compile_args: list[str] = Field(
        default_factory=list,
        description="Extra CMake flags appended to matched COMPILE lines",
    )
    test_vars: dict[str, str] = Field(
        default_factory=dict,
        description="Runtime test variable overrides injected via temporary wrappers",
    )
    test_env: dict[str, str] = Field(
        default_factory=dict,
        description="Environment variables exported before invoking rt.sh",
    )
    skip_baseline: bool = Field(
        default=False, description="Whether -w was passed to rt.sh"
    )
    keep_rundir: bool = Field(
        default=True, description="Whether -k was passed to rt.sh"
    )
    create_baseline: bool = Field(
        default=False, description="Whether -c was passed to rt.sh"
    )
    compare_new_baseline: bool = Field(
        default=False, description="Whether -m was passed to rt.sh"
    )
    compile_only: bool = Field(
        default=False, description="Whether -o was passed to rt.sh"
    )
    rt_args: list[str] = Field(
        default_factory=list, description="Additional verbatim flags passed to rt.sh"
    )


def _split_pipe_fields(line: str) -> list[str]:
    return [part.strip() for part in line.split("|")]


def _wrapper_name(target: str, variant: str | None) -> str:
    tag = variant if variant is not None else "default"
    return f"__assay_{tag}_{target}"


def _render_wrapper(target: str, test_vars: Mapping[str, str]) -> str:
    lines = [
        f'source "tests/{target}"',
        *(f"{key}={shlex.quote(value)}" for key, value in test_vars.items()),
    ]
    return "\n".join(lines) + "\n"


def _append_compile_args(compile_line: str, compile_args: Sequence[str]) -> str:
    if not compile_args:
        return compile_line
    parts = compile_line.split("|")
    if len(parts) < 5:
        return compile_line
    extra = " ".join(compile_args)
    existing = parts[3].strip()
    parts[3] = f" {existing} {extra} " if existing else f" {extra} "
    return "|".join(parts)


def _rewrite_run_name(run_line: str, new_name: str) -> str:
    parts = run_line.split("|")
    if len(parts) < 3:
        return run_line
    parts[1] = f" {new_name} "
    return "|".join(parts)


def generate_rt_conf(
    source_rt_conf: str,
    *,
    targets: Sequence[str],
    compiler: str,
    compile_args: Sequence[str] = (),
    test_vars: Mapping[str, str] | None = None,
    variant: str | None = None,
) -> GeneratedRtConf:
    """Filter `source_rt_conf` to only the `COMPILE` and `RUN` lines needed for
    `targets` under `compiler`, optionally appending `compile_args` and wrapping
    `RUN` targets to apply `test_vars`."""
    resolved_test_vars = test_vars or {}
    wanted = set(targets)
    found: set[str] = set()
    output_lines: list[str] = []
    compile_ids: list[str] = []
    run_names: dict[str, str] = {}
    wrapper_files: dict[str, str] = {}

    current_compile_line: str | None = None
    current_compile_id: str | None = None
    current_compiler: str | None = None
    compile_emitted = False

    for raw_line in source_rt_conf.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        fields = _split_pipe_fields(stripped)
        if not fields:
            continue
        kind = fields[0]
        if kind == "COMPILE" and len(fields) >= 4:
            compile_name = fields[1]
            current_compiler = fields[2]
            current_compile_id = f"{compile_name}_{current_compiler}"
            current_compile_line = _append_compile_args(stripped, compile_args)
            compile_emitted = False
            continue
        if (
            kind == "RUN"
            and len(fields) >= 3
            and current_compiler == compiler
            and current_compile_line is not None
            and current_compile_id is not None
        ):
            target = fields[1]
            if target not in wanted or target in found:
                continue
            if not compile_emitted:
                output_lines.append(current_compile_line)
                compile_ids.append(current_compile_id)
                compile_emitted = True
            if resolved_test_vars:
                eff_name = _wrapper_name(target, variant)
                output_lines.append(_rewrite_run_name(stripped, eff_name))
                wrapper_files[eff_name] = _render_wrapper(target, resolved_test_vars)
            else:
                eff_name = target
                output_lines.append(stripped)
            run_names[target] = eff_name
            found.add(target)

    missing = [target for target in targets if target not in found]
    if missing:
        listed = ", ".join(missing)
        raise ValueError(
            f"rt.conf: target(s) {listed} not found for compiler {compiler!r}"
        )

    return GeneratedRtConf(
        rt_conf_text="\n".join(output_lines) + "\n",
        compile_ids=compile_ids,
        run_names=run_names,
        wrapper_files=wrapper_files,
    )


def write_rt_conf_and_wrappers(
    checkout: Path, tests_root: Path, generated: GeneratedRtConf
) -> tuple[Path, list[Path]]:
    """Write `<tests_root>/rt.conf` and any temporary untracked wrappers under
    `<checkout>/tests/tests/`, returning `(rt_conf_path, wrapper_paths)`."""
    tests_root.mkdir(parents=True, exist_ok=True)
    rt_conf_path = tests_root / "rt.conf"
    rt_conf_path.write_text(generated.rt_conf_text)
    wrappers_dir = checkout / "tests" / "tests"
    written_wrappers: list[Path] = []
    for filename, content in generated.wrapper_files.items():
        wrapper_path = wrappers_dir / filename
        wrapper_path.write_text(content)
        written_wrappers.append(wrapper_path)
    return rt_conf_path, written_wrappers
