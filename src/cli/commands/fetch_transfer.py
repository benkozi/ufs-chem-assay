"""`ufs-chem-assay fetch-transfer`: run zips back from the output store
(<store>/runs/<graph run id>/<name>.<digest>.zip, plots included) by graph
run id or payload name, the newest run (of a platform), or a listing of the
runs there. The store is --store, else --config-file's outputs.store (and
its transfer.s3.profile), else the ASSAY_OUTPUT_STORE setting."""

from __future__ import annotations

import argparse
from pathlib import Path

from pydantic import ValidationError

from applications.registry import get_application
from cli.commands import Subparsers
from cli.run_config import RunConfig
from logs import get_logger
from platforms import Platform
from settings import Settings
from transfer import fetch
from transfer.payload import PayloadName, human_size
from transfer.store import StoredZip
from transfer.store import join as store_join

logger = get_logger("cli")


def register(subparsers: Subparsers, name: str) -> None:
    command = subparsers.add_parser(
        name,
        help="fetch run zips from the output store: by run, the newest, or a listing",
    )
    command.add_argument(
        "names",
        nargs="*",
        metavar="RUN",
        help="graph run ids or payload names (with or without .zip): each run's newest zip",
    )
    command.add_argument(
        "--latest",
        action="store_true",
        help="the newest run's zip (of --platform, when given)",
    )
    command.add_argument(
        "--list",
        action="store_true",
        help=(
            "log the runs there (each run's newest zip), newest first, each with "
            "its manifest's one-line summary, and fetch no zip"
        ),
    )
    command.add_argument(
        "--platform",
        choices=[platform.value for platform in Platform],
        default=None,
        help="only this platform's runs, for --latest and --list",
    )
    where = command.add_mutually_exclusive_group()
    where.add_argument(
        "--store",
        default=None,
        help="the output store (an s3://bucket/prefix or a directory) the runs are under",
    )
    where.add_argument(
        "--config-file",
        type=Path,
        default=None,
        help="a run config whose outputs.store (and transfer.s3.profile) names the store",
    )
    command.add_argument(
        "--dest",
        type=Path,
        default=Path(),
        help="where <name>.zip lands, made when missing (default: the current directory)",
    )
    command.add_argument(
        "--unzip",
        action="store_true",
        help="also extract <dest>/<name>/, keeping the zip",
    )
    command.add_argument(
        "--force",
        action="store_true",
        help="replace an existing <dest>/<name>.zip (and <name>/ with --unzip)",
    )
    command.add_argument(
        "--dry-run",
        action="store_true",
        help="find each run's zip and say where it would land; write nothing",
    )


def _usage_problem(args: argparse.Namespace) -> str | None:
    modes = sum([bool(args.names), args.latest, args.list])
    if modes == 0:
        return "pass RUN ..., --latest or --list"
    if modes > 1:
        return "pass RUN ..., --latest or --list, not more than one"
    if args.names and args.platform is not None:
        return "--platform applies to --latest and --list, not to runs"
    if args.list and (args.unzip or args.force or args.dry_run):
        return "--unzip, --force and --dry-run apply to fetching, not to --list"
    return None


def _location(args: argparse.Namespace) -> tuple[str, str | None] | None:
    """(store, profile), or None (logged)."""
    try:
        if args.config_file is not None:
            config = RunConfig.from_yaml(
                args.config_file, resolve_application=get_application
            )
            store = Settings(output_store=config.outputs.store).output_store
            return store, config.transfer.s3.profile
        settings = (
            Settings() if args.store is None else Settings(output_store=args.store)
        )
    except (ValueError, ValidationError) as exc:
        logger.error("fetch-transfer: %s", exc)
        return None
    return settings.output_store, None


def _one(
    args: argparse.Namespace, where: str, profile: str | None, stored: StoredZip
) -> bool:
    """Fetch (and unzip) one run zip; False, logged, on failure."""
    dest = args.dest.resolve()
    try:
        path = fetch.fetch_run(
            where, stored, dest, profile=profile, force=args.force, dry_run=args.dry_run
        )
        if args.dry_run:
            logger.info(
                "dry run: would fetch %s (%s) to %s",
                stored.location,
                human_size(stored.size),
                path,
            )
            if args.unzip:
                logger.info("dry run: would unzip it to %s", dest / stored.name.name)
            return True
        logger.info(
            "fetch-transfer: fetched %s (%s)", path, human_size(path.stat().st_size)
        )
        if args.unzip:
            target = fetch.unzip_payload(path, force=args.force)
            logger.info("fetch-transfer: unzipped %s", target)
    except fetch.FetchError as exc:
        logger.error("fetch-transfer: %s", exc)
        return False
    return True


def handler(args: argparse.Namespace) -> int:
    problem = _usage_problem(args)
    wanted: list[PayloadName] = []
    if problem is None:
        try:
            wanted = [PayloadName.parse(text) for text in args.names]
        except ValueError as exc:
            problem = str(exc)
    if problem is not None:
        logger.error("fetch-transfer: %s", problem)
        return 1
    location = _location(args)
    if location is None:
        return 1
    where, profile = location
    platform = None if args.platform is None else Platform(args.platform)
    try:
        fetch.reachable(where)
        runs = fetch.list_runs(where, profile=profile, platform=platform)
    except fetch.FetchError as exc:
        logger.error("fetch-transfer: %s", exc)
        return 1
    if wanted:
        results = []
        for name in wanted:
            try:
                stored = fetch.find_run(where, runs, name)
            except fetch.FetchError as exc:
                logger.error("fetch-transfer: %s", exc)
                results.append(False)
                continue
            results.append(_one(args, where, profile, stored))
        return 0 if all(results) else 1
    if args.latest:
        runs = [z for z in runs if z.name.stamp is not None][:1]
    if not runs:
        which = "" if platform is None else f"{platform.value} "
        level = logger.info if args.list else logger.error
        level("fetch-transfer: no %sruns under %s", which, store_join(where, "runs"))
        return 0 if args.list else 1
    if args.list:
        # Each run's manifest says what it holds and how it went; a zip
        # without one is listed as such.
        manifests = fetch.read_manifests(where, runs, profile=profile)
        for stored in runs:
            manifest = manifests[stored.key]
            said = manifest if isinstance(manifest, str) else manifest.summary()
            logger.info("fetch-transfer: %s: %s", stored.describe(), said)
        return 0
    return 0 if _one(args, where, profile, runs[0]) else 1
