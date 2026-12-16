"""`ufs-chem-assay download-output`: a session's output root back from the
store by its session ULID, unpacked from its zip."""

from __future__ import annotations

import argparse
import subprocess
from pathlib import Path

from cli.commands import Subparsers
from cli.commands.output_store import output_store, transfer_detail
from logs import get_logger
from outputs import download_output

logger = get_logger("cli")


def register(subparsers: Subparsers, name: str) -> None:
    download = subparsers.add_parser(
        name,
        help=(
            "copy a session's output root back from the output store by its "
            "session ULID (run.yaml's run_id), unpacked from its zip"
        ),
    )
    download.add_argument(
        "--ulid", required=True, metavar="RUN_ID", help="the session ULID"
    )
    download.add_argument(
        "--run",
        default=None,
        metavar="GRAPH_RUN_ID",
        help=(
            "the graph run that started the session: look only under "
            "runs/<GRAPH_RUN_ID>/sessions/; default sessions/, then every "
            "runs/*/sessions/"
        ),
    )
    download.add_argument(
        "--dest",
        required=True,
        type=Path,
        help="the directory to download into; the root lands at <dest>/<session ULID>/",
    )
    download.add_argument(
        "--store",
        default=None,
        metavar="STORE",
        help="override ASSAY_OUTPUT_STORE: an s3://bucket/prefix or a local directory",
    )
    download.add_argument(
        "--dry-run",
        action="store_true",
        help="find the session's zip and name it; nothing downloaded or written",
    )


def handler(args: argparse.Namespace) -> int:
    """Download a session's output root by ULID into --dest. Every failure is
    one ERROR line and exit 1."""
    store = output_store(args)
    if store is None:
        return 1
    try:
        target = download_output(
            args.ulid,
            store,
            args.dest.resolve(),
            graph_run_id=args.run,
            dry_run=args.dry_run,
        )
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        logger.error("download of %s failed: %s", args.ulid, transfer_detail(exc))
        return 1
    logger.info(
        "%ssession %s -> %s",
        "dry run: " if args.dry_run else "downloaded ",
        args.ulid,
        target,
    )
    return 0
