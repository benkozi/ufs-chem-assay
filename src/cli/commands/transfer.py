"""`ufs-chem-assay transfer`: one graph run's evidence — its run directory,
the logs and test runs its graph carried over, the tests roots' histories,
CMake caches, and the report — zipped once into <name>.zip (unzipping it
gives <name>/) and delivered to each destination the run config's
`transfer:` section configures (git: the transfer repository pulled first,
fast-forward only, the payload then added, committed and pushed). The run
is the current one (the run <root_dir>/graph.json names) or the one --run
names. Each destination has its own size limit; the exit status is nonzero
unless every selected destination got the payload. The pieces are in the
`transfer` package."""

from __future__ import annotations

import argparse
import tempfile
from pathlib import Path

from applications.registry import get_application
from cli.commands import Subparsers
from cli.commands.report import report_to
from cli.graph import TaskGraph, read_graph
from cli.layout import RunLayout, root_record
from cli.run_config import RunConfig
from cli.sessions import run_graph
from logs import get_logger
from models.conventions import CONVENTIONS
from settings import Settings
from transfer.destinations import DeliveryError, DeliveryOutcome, Destination, Payload
from transfer.manifest import RunManifest, build_manifest, write_manifest
from transfer.payload import (
    PAYLOAD_CONVENTIONS,
    build_roots,
    default_payload_name,
    human_size,
    is_plain_name,
    largest_entries,
    payload_files,
    shared_files,
    write_payload,
)
from transfer.registry import (
    TRANSFER_REGISTRY_CONVENTIONS,
    configured_destinations,
    location_key,
)
from transfer.store import files_digest

logger = get_logger("cli")


def register(subparsers: Subparsers, name: str) -> None:
    transfer = subparsers.add_parser(
        name,
        help=(
            "zip one graph run's evidence (its runs/<id>/ directory, the logs and "
            "test runs it carried over, the tests roots' histories, CMake caches "
            "and the report) into <name>.zip (unzipping to <name>/) and deliver "
            "it to each destination in the run config's transfer: section (git: "
            "pull, add, commit and push the transfer repository)"
        ),
    )
    transfer.add_argument(
        "--config-file",
        required=True,
        type=Path,
        help="the run config whose root_dir is archived and whose transfer: section names the destinations",
    )
    transfer.add_argument(
        "--run",
        default=None,
        metavar="GRAPH_RUN_ID",
        help=(
            "the graph run to transfer, one with runs/<id>/graph.json under the "
            "root (default: the current one, which <root_dir>/graph.json names)"
        ),
    )
    transfer.add_argument(
        "--to",
        action="append",
        choices=TRANSFER_REGISTRY_CONVENTIONS.destination_kinds,
        default=None,
        metavar="KIND",
        help=(
            f"deliver only to this destination ({', '.join(TRANSFER_REGISTRY_CONVENTIONS.destination_kinds)}; "
            "repeatable); default: every configured one"
        ),
    )
    transfer.add_argument(
        "--name",
        default=None,
        help=(
            "the payload's name, <name>.zip holding <name>/ (default: "
            "assay-<platform>-<graph run id>): a plain file name (letters, "
            "digits, `.`, `_`, `-`) not already at any selected destination"
        ),
    )
    transfer.add_argument(
        "--dry-run",
        action="store_true",
        help="log what would be archived and each destination's plan; archive and deliver nothing",
    )


def _selected(config: RunConfig, kinds: list[str] | None) -> list[Destination] | None:
    """The destinations to deliver to; None (logged) when there are none or
    --to names one that is not configured."""
    try:
        store = Settings(output_store=config.outputs.store).output_store
    except ValueError as exc:
        logger.error("transfer: outputs.store: %s", exc)
        return None
    configured = configured_destinations(config.transfer, store)
    by_kind = {destination.kind: destination for destination in configured}
    if kinds is None:
        if not configured:
            keys = " or ".join(
                location_key(kind) for kind in TRANSFER_REGISTRY_CONVENTIONS.destination_kinds
            )
            logger.error("transfer: no destination configured: set %s", keys)
            return None
        return configured
    for kind in kinds:
        if kind not in by_kind:
            logger.error("transfer: --to %s: %s is not set", kind, location_key(kind))
            return None
    return [by_kind[kind] for kind in dict.fromkeys(kinds)]


def _deliver(destination: Destination, payload: Payload) -> DeliveryOutcome:
    """The payload to one destination: nothing sent when it already holds
    the run's files, nothing over its limit; the outcome, logged."""
    size = payload.archive.stat().st_size
    try:
        held = destination.held(payload)
    except DeliveryError as exc:
        logger.error("transfer: %s: %s", destination.kind, exc)
        return DeliveryOutcome(kind=destination.kind, status="failed")
    if held is None and destination.max_mb is not None:
        limit = int(destination.max_mb * 1024 * 1024)
        if size > limit:
            logger.error(
                "transfer: %s: not delivered: the payload is %s, over %s "
                "(%.2g MiB / %s); top entries:\n%s",
                destination.kind,
                human_size(size),
                destination.limit_key,
                destination.max_mb,
                human_size(limit),
                "\n".join(largest_entries(payload.archive)),
            )
            return DeliveryOutcome(kind=destination.kind, status="over_limit")
    try:
        delivered = destination.deliver(payload)
    except DeliveryError as exc:
        logger.error("transfer: %s: %s", destination.kind, exc)
        return DeliveryOutcome(kind=destination.kind, status="failed")
    if delivered.uploaded:
        logger.info(
            "transfer: %s: delivered %s (%s, %s unzipped)",
            destination.kind,
            delivered.location,
            human_size(size),
            human_size(payload.unzipped),
        )
    else:
        logger.info(
            "transfer: %s: %s already holds this run's files (digest %s); nothing uploaded",
            destination.kind,
            delivered.location,
            payload.digest,
        )
    return DeliveryOutcome(kind=destination.kind, status="delivered", location=delivered.location)


def _prepare_destinations(
    destinations: list[Destination], name: str, *, dry_run: bool
) -> tuple[list[Destination], list[DeliveryOutcome]] | None:
    """Prepare destinations and check name collisions before anything is written."""
    outcomes: list[DeliveryOutcome] = []
    ready: list[Destination] = []
    for destination in destinations:
        try:
            if not dry_run:
                destination.prepare()
            reason = destination.taken(name)
        except DeliveryError as exc:
            logger.error("transfer: %s: %s", destination.kind, exc)
            outcomes.append(DeliveryOutcome(kind=destination.kind, status="failed"))
            continue
        if reason is not None:
            logger.error("transfer: %s: %s: pass another --name", destination.kind, reason)
            return None
        ready.append(destination)
    if not ready:
        logger.error("transfer: nothing archived: no destination is ready")
        return None
    return ready, outcomes


def _log_dry_run_archive(variants: dict[bool, list[tuple[Path, Path]]], name: str) -> None:
    slim = {under for _path, under in variants.get(False, [])}
    for path, under in variants[max(variants)]:
        only = "" if not slim or under in slim else " (output store only)"
        logger.info("dry run: would archive %s as %s/%s%s", path, name, under.as_posix(), only)
    logger.info("dry run: would archive the report as %s/%s", name, PAYLOAD_CONVENTIONS.report)
    logger.info(
        "dry run: would archive the run's manifest as %s/%s",
        name,
        PAYLOAD_CONVENTIONS.manifest,
    )


def _build_payloads(
    scratch: Path,
    name: str,
    root: Path,
    graph: TaskGraph,
    root_id: str,
    config: RunConfig,
    variants: dict[bool, list[tuple[Path, Path]]],
    shared: list[tuple[Path, Path]],
    *,
    dry_run: bool,
) -> dict[bool, Payload] | None:
    report = scratch / PAYLOAD_CONVENTIONS.report
    manifest: RunManifest | None = None
    manifest_file: Path | None = None
    if dry_run:
        report.write_text("dry run: no report\n")
    else:
        status, rendered = report_to(root, report, graph.run_id)
        logger.info("transfer: report exit %s", status)
        # The run's content, from the report just rendered; the same
        # for an unchanged run (transfer/manifest.py).
        manifest = build_manifest(graph, root_id, config.platform, rendered)
        manifest_file = scratch / "manifest.json"
        write_manifest(manifest, manifest_file)
    payloads: dict[bool, Payload] = {}
    for plots, files in variants.items():
        archive = scratch / ("store" if plots else "slim") / f"{name}.zip"
        archive.parent.mkdir()
        try:
            write_payload(archive, files, report, manifest=manifest_file)
        except OSError as exc:
            logger.error("transfer: cannot write the payload: %s", exc.strerror or exc)
            return None
        payloads[plots] = Payload(
            name=name,
            run_id=graph.run_id,
            root_id=root_id,
            archive=archive,
            digest=files_digest(files),
            unzipped=sum(path.stat().st_size for path, _ in files) + report.stat().st_size,
            shared=shared,
            manifest=manifest,
        )
    return payloads


def _plan_dry_run_delivery(
    destinations: list[Destination],
    payloads: dict[bool, Payload],
    outcomes: list[DeliveryOutcome],
) -> int:
    for destination in destinations:
        try:
            lines = destination.plan(payloads[destination.with_plots])
        except DeliveryError as exc:
            logger.error("transfer: %s: %s", destination.kind, exc)
            outcomes.append(DeliveryOutcome(kind=destination.kind, status="failed"))
            continue
        for line in lines:
            logger.info("dry run: %s: %s", destination.kind, line)
    logger.info("transfer: dry run; nothing delivered")
    return _missed(outcomes)


def handler(args: argparse.Namespace) -> int:
    try:
        config = RunConfig.from_yaml(args.config_file, resolve_application=get_application)
    except ValueError as exc:
        logger.error("%s", exc)
        return 1
    destinations = _selected(config, args.to)
    if destinations is None:
        return 1
    root = config.root_dir
    graph = _graph(root, args.run)
    if graph is None:
        return 1
    name = (
        args.name if args.name is not None else default_payload_name(config.platform, graph.run_id)
    )
    if not is_plain_name(name):
        logger.error(
            "transfer: --name %r is not a plain file name (letters, digits, "
            "`.`, `_` and `-`, starting with a letter or digit)",
            name,
        )
        return 1

    prepared = _prepare_destinations(destinations, name, dry_run=args.dry_run)
    if prepared is None:
        return 1
    destinations, outcomes = prepared

    try:
        root_id = root_record(root, config.platform).root_id
    except ValueError as exc:
        logger.error("transfer: %s", exc)
        return 1
    roots = build_roots(root, list(config.toolchains))
    # One payload per kind the destinations take: git's slim one, the
    # output store's with the weather-model plots.
    variants = {
        plots: payload_files(root, graph, roots, plots=plots)
        for plots in sorted({d.with_plots for d in destinations})
    }
    shared = shared_files(root, roots)
    if args.dry_run:
        _log_dry_run_archive(variants, name)
    else:
        logger.info("transfer: graph run %s of %s as %s.zip", graph.run_id, root, name)
    with tempfile.TemporaryDirectory() as scratch:
        # The run's report on the live root; its issues are still the
        # report. A dry run writes the zips in scratch too, for their sizes
        # and digests, with no report.
        payloads = _build_payloads(
            Path(scratch),
            name,
            root,
            graph,
            root_id,
            config,
            variants,
            shared,
            dry_run=args.dry_run,
        )
        if payloads is None:
            return 1
        if args.dry_run:
            return _plan_dry_run_delivery(destinations, payloads, outcomes)
        outcomes += [_deliver(d, payloads[d.with_plots]) for d in destinations]
    return _missed(outcomes)


def _graph(root: Path, run_id: str | None) -> TaskGraph | None:
    """The graph run to transfer — `run_id`'s, else the current one — when
    the root holds it with its effective config; None, logged, otherwise.
    One run is the payload: nothing of another run goes in unless this
    run's graph names it."""
    try:
        graph = read_graph(root) if run_id is None else run_graph(root, run_id)
    except ValueError as exc:
        what = "transfer" if run_id is None else f"transfer: --run {run_id}"
        logger.error("%s: %s", what, exc)
        return None
    effective = (
        None if graph is None else RunLayout(root_dir=root, run_id=graph.run_id).effective_config
    )
    if effective is None or not effective.is_file():
        logger.error(
            "transfer: nothing to transfer: %s holds no run (no %s naming a run with its %s)",
            root,
            CONVENTIONS.task_graph,
            CONVENTIONS.effective_config,
        )
        return None
    return graph


def _missed(outcomes: list[DeliveryOutcome]) -> int:
    """1, logged, when any selected destination failed or was skipped."""
    missed = [outcome.kind for outcome in outcomes if not outcome.delivered]
    if missed:
        logger.error("transfer: not delivered to: %s", ", ".join(missed))
        return 1
    return 0
