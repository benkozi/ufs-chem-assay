"""`ufs-chem-assay prepare-wm-rt`: generate the test run's `rt.conf` and
`wm-run-env.yaml` in its directory (runs/<graph run id>/tests/.../<test run
id>/), and temporary untracked `tests/tests/__assay_*` wrappers for
`test_vars`, before `tests/rt.sh` runs."""

from __future__ import annotations

import argparse
from pathlib import Path

import yaml

from applications.ufs_weather_model.cli import UfsWeatherModelRunSection, WmCompiler
from applications.ufs_weather_model.rt_conf import (
    WmRunManifest,
    generate_rt_conf,
    write_rt_conf_and_wrappers,
)
from cli.commands import Subparsers, add_run_id_argument
from cli.run_config import IDENTITY_CONVENTIONS
from cli.selectors import one_build_config, one_toolchain_config, selected_applications
from cli.sessions import current_test_run_dir, load_effective
from logs import get_logger

logger = get_logger("cli")


def register(subparsers: Subparsers, name: str) -> None:
    prepare = subparsers.add_parser(
        name,
        help=(
            "generate per-run rt.conf and temporary test_vars wrappers before "
            "invoking ufs-weather-model's tests/rt.sh"
        ),
    )
    prepare.add_argument(
        "--root-dir",
        type=Path,
        default=None,
        help="the run root `run` used (default: the harness checkout's parent directory)",
    )
    add_run_id_argument(prepare)
    prepare.add_argument(
        "--application",
        required=True,
        metavar="NAME",
        help="the configured application (ufs-weather-model)",
    )
    prepare.add_argument(
        "--toolchain",
        default=None,
        metavar="NAME",
        help="the toolchain whose test run is being prepared",
    )
    prepare.add_argument(
        "--build",
        default=None,
        metavar="NAME",
        help="the build variant whose test run is being prepared",
    )
    prepare.add_argument(
        "--test-run-id",
        default=None,
        metavar="ULID",
        help=(
            "the test run to prepare, under the graph run (the rendered stage "
            "passes the one begin-tests started); default: the one the lane's "
            "test node in <root_dir>/graph.json names"
        ),
    )


def handler(args: argparse.Namespace) -> int:
    root_dir = (
        IDENTITY_CONVENTIONS.harness_root.parent
        if args.root_dir is None
        else args.root_dir.resolve()
    )
    try:
        config = load_effective(root_dir, args.run_id)
        (app,) = selected_applications(config, [args.application])
        tc_config = one_toolchain_config(config, args.toolchain)
        variant = one_build_config(tc_config, app, args.build)
    except ValueError as exc:
        logger.error("%s", exc)
        return 1

    section = variant.applications[app.name]
    if not isinstance(section, UfsWeatherModelRunSection):
        logger.error(
            "prepare-wm-rt: %s is not a ufs-weather-model application", app.name
        )
        return 1

    checkout = variant.checkout_dir(app)
    rt_conf_src = checkout / "tests" / "rt.conf"
    if not rt_conf_src.is_file():
        logger.error("prepare-wm-rt: %s not found", rt_conf_src)
        return 1

    raw_compiler = section.compiler or variant.toolchain or WmCompiler.ONEAPI
    try:
        compiler = WmCompiler(raw_compiler)
    except ValueError:
        valid = ", ".join(c.value for c in WmCompiler)
        logger.error(
            "prepare-wm-rt: unsupported compiler %r (must be one of %s); "
            "set applications.ufs-weather-model.compiler explicitly for custom "
            "toolchain names",
            raw_compiler,
            valid,
        )
        return 1
    try:
        generated = generate_rt_conf(
            rt_conf_src.read_text(),
            targets=section.targets,
            compiler=compiler,
            compile_args=section.compile_args,
            test_vars=section.test_vars,
            variant=section.build_name,
        )
        run_dir = current_test_run_dir(variant, app, args.test_run_id)
    except ValueError as exc:
        logger.error("prepare-wm-rt: %s", exc)
        return 1

    rt_conf_path, wrapper_paths = write_rt_conf_and_wrappers(
        checkout, run_dir, generated
    )
    manifest = WmRunManifest(
        compiler=compiler,
        targets=list(section.targets),
        compile_ids=generated.compile_ids,
        run_names=generated.run_names,
        wrapper_files=sorted(generated.wrapper_files),
        compile_args=list(section.compile_args),
        test_vars=dict(section.test_vars),
        test_env=dict(section.test_env),
        skip_baseline=section.skip_baseline,
        keep_rundir=section.keep_rundir,
        create_baseline=section.create_baseline,
        compare_new_baseline=section.compare_new_baseline,
        compile_only=section.compile_only,
        rt_args=list(section.rt_args),
    )
    manifest_path = run_dir / "wm-run-env.yaml"
    manifest_path.write_text(
        yaml.safe_dump(manifest.model_dump(mode="json"), sort_keys=False)
    )
    logger.info(
        "prepare-wm-rt: wrote %s (%d wrapper(s)) and %s",
        rt_conf_path,
        len(wrapper_paths),
        manifest_path,
    )
    return 0
