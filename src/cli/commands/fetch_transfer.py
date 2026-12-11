"""`ufs-chem-assay fetch-transfer`: transfer payloads back from S3 by name,
the newest one (of a platform), or a listing of what is there. The location
is --uri, else --config-file's transfer.s3.uri (and its profile), else the
ASSAY_TRANSFER_S3_URI setting."""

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
from transfer.config import S3DestinationConfig
from transfer.payload import PayloadName, human_size
from transfer.s3 import S3Destination

logger = get_logger("cli")

# The destinations a payload can be fetched from; git readers `git pull`.
FETCHABLE = (S3Destination.kind,)


def register(subparsers: Subparsers, name: str) -> None:
    command = subparsers.add_parser(
        name,
        help="fetch transfer payloads from S3: by name, the newest, or a listing",
    )
    command.add_argument(
        "names",
        nargs="*",
        metavar="NAME",
        help="payload names, with or without .zip",
    )
    command.add_argument(
        "--latest",
        action="store_true",
        help="the newest default-named payload (of --platform, when given)",
    )
    command.add_argument(
        "--list",
        action="store_true",
        help="log the payloads there, newest first, and fetch nothing",
    )
    command.add_argument(
        "--platform",
        choices=[platform.value for platform in Platform],
        default=None,
        help="only this platform's payloads, for --latest and --list",
    )
    command.add_argument(
        "--from",
        dest="source",
        choices=FETCHABLE,
        default=S3Destination.kind,
        help="the destination fetched from (only s3 today)",
    )
    where = command.add_mutually_exclusive_group()
    where.add_argument(
        "--uri", default=None, help="the s3://bucket/prefix the payloads are under"
    )
    where.add_argument(
        "--config-file",
        type=Path,
        default=None,
        help="a run config whose transfer.s3 (uri, profile) names the location",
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
        help="check each payload is there and say where it would land; write nothing",
    )


def _usage_problem(args: argparse.Namespace) -> str | None:
    modes = sum([bool(args.names), args.latest, args.list])
    if modes == 0:
        return "pass NAME ..., --latest or --list"
    if modes > 1:
        return "pass NAME ..., --latest or --list, not more than one"
    if args.names and args.platform is not None:
        return "--platform applies to --latest and --list, not to names"
    if args.list and (args.unzip or args.force or args.dry_run):
        return "--unzip, --force and --dry-run apply to fetching, not to --list"
    return None


def _location(args: argparse.Namespace) -> tuple[str, str | None] | None:
    """(uri, profile), or None (logged)."""
    try:
        if args.uri is not None:
            return S3DestinationConfig(uri=args.uri).uri or "", None
        if args.config_file is not None:
            s3 = RunConfig.from_yaml(
                args.config_file, resolve_application=get_application
            ).transfer.s3
            if s3.uri is not None:
                return s3.uri, s3.profile
        else:
            uri = Settings().transfer_s3_uri
            if uri is not None:
                return uri, None
    except (ValueError, ValidationError) as exc:
        logger.error("fetch-transfer: %s", exc)
        return None
    logger.error(
        "fetch-transfer: no S3 location: pass --uri or --config-file "
        "(with transfer.s3.uri), or set ASSAY_TRANSFER_S3_URI"
    )
    return None


def _one(args: argparse.Namespace, uri: str, profile: str | None, name: str) -> bool:
    """Fetch (and unzip) one payload; False, logged, on failure."""
    dest = args.dest.resolve()
    try:
        path = fetch.fetch_payload(
            uri, name, dest, profile=profile, force=args.force, dry_run=args.dry_run
        )
        if args.dry_run:
            logger.info("dry run: would fetch %s/%s.zip to %s", uri, name, path)
            if args.unzip:
                logger.info("dry run: would unzip it to %s", dest / name)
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
    if problem is None:
        try:
            names = [PayloadName.parse(text).name for text in args.names]
        except ValueError as exc:
            problem = str(exc)
    if problem is not None:
        logger.error("fetch-transfer: %s", problem)
        return 1
    location = _location(args)
    if location is None:
        return 1
    uri, profile = location
    try:
        fetch.reachable(uri)
    except fetch.FetchError as exc:
        logger.error("fetch-transfer: %s", exc)
        return 1

    platform = None if args.platform is None else Platform(args.platform)
    if args.list or args.latest:
        try:
            found = fetch.list_payloads(uri, profile=profile, platform=platform)
        except fetch.FetchError as exc:
            logger.error("fetch-transfer: %s", exc)
            return 1
        if args.latest:
            found = [p for p in found if p.stamp is not None]
        if not found:
            which = "" if platform is None else f"{platform.value} "
            if args.list:
                logger.info("fetch-transfer: no %spayloads at %s", which, uri)
                return 0
            logger.error("fetch-transfer: no %spayloads at %s", which, uri)
            return 1
        if args.list:
            for payload in found:
                logger.info("fetch-transfer: %s", payload.describe())
            return 0
        names = [found[0].name]

    results = [_one(args, uri, profile, name) for name in names]
    return 0 if all(results) else 1
