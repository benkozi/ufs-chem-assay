"""The comparison output of one weather-model test to the output store, as
<store>/<test run id>/<test>/: the two CSVs, rt.sh's nccmp logs (nccmp/)
and the bias plots (plots/), staged in a temporary directory so nothing
else, and never model output, can go up. A destination that already holds
anything is refused. Failures are recorded, never raised: the upload never
changes the run's verdict."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Literal

from applications.ufs_weather_model.summary import (
    WmTestComparisonSummary,
    WmUploadSummary,
)
from baselines.store import is_s3, location
from logs import get_logger
from s3_sync import S3SyncConfig, check_reachable, sync
from settings import Settings
from transfer.s3 import LISTED_KEY, why

logger = get_logger("wm_eval")

# What the comparison output is made of; anything else is never staged.
STAGED_SUFFIXES = frozenset({".csv", ".log", ".png"})


def staged_files(comparison: WmTestComparisonSummary) -> list[tuple[str, str]]:
    """(source relative to the tests root, path in the upload) for the
    test's comparison output; a path with another suffix is left out."""
    prefix = f"wm-artifacts/{comparison.test}/"
    pairs = [
        (path, path.removeprefix(prefix))
        for path in (comparison.csv, comparison.metadata_csv, *comparison.nccmp_logs)
        if path is not None
    ]
    pairs += [(path, f"plots/{Path(path).name}") for path in comparison.plots]
    kept = []
    for source, target in pairs:
        if Path(target).suffix in STAGED_SUFFIXES:
            kept.append((source, target))
        else:
            logger.warning("not uploading %s: not comparison output", source)
    return kept


def _stage(tests_root: Path, comparison: WmTestComparisonSummary, staging: Path) -> int:
    count = 0
    for source, target in staged_files(comparison):
        path = tests_root / source
        if path.is_file():
            (staging / target).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, staging / target)
            count += 1
    return count


def _held_objects(uri: str) -> int:
    """How many objects are under the prefix: a dry-run download into an
    empty directory lists them (finding 13; no new aws subcommand)."""
    with tempfile.TemporaryDirectory() as empty:
        result = sync(S3SyncConfig(source=uri, destination=Path(empty), dry_run=True))
    return len(LISTED_KEY.findall(result.output))


def upload_comparison(
    tests_root: Path,
    comparison: WmTestComparisonSummary,
    run_id: str | None,
    *,
    dry_run: bool = False,
) -> WmUploadSummary:
    """The test's comparison output to <output store>/<run_id>/<test>/."""
    if run_id is None:
        return WmUploadSummary(status="failed", detail="no test run id to upload under")
    try:
        store = Settings().output_store
    except ValueError as exc:
        return WmUploadSummary(status="failed", detail=str(exc))
    s3 = is_s3(store)
    destination = (
        f"{location(store, run_id)}{comparison.test}/"
        if s3
        else str(Path(location(store, run_id)) / comparison.test)
    )
    with tempfile.TemporaryDirectory() as tmp:
        staging = Path(tmp)
        files = _stage(tests_root, comparison, staging)
        try:
            if s3:
                check_reachable(store)
                held = _held_objects(destination)
                if held:
                    return WmUploadSummary(
                        status="refused",
                        destination=destination,
                        detail=f"{destination} already holds {held} object(s)",
                    )
                sync(
                    S3SyncConfig(
                        source=staging,
                        destination=destination,
                        dry_run=dry_run,
                        only_show_errors=not dry_run,
                    )
                )
            else:
                target = Path(destination)
                held = (
                    sum(1 for p in target.rglob("*") if p.is_file())
                    if target.is_dir()
                    else 0
                )
                if held:
                    return WmUploadSummary(
                        status="refused",
                        destination=destination,
                        detail=f"{destination} already holds {held} file(s)",
                    )
                if dry_run:
                    logger.info(
                        "DRY RUN would copy %s file(s) to %s", files, destination
                    )
                else:
                    shutil.copytree(staging, target, dirs_exist_ok=True)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.error(
                "upload of %s's comparison failed: %s", comparison.test, why(exc)
            )
            return WmUploadSummary(
                status="failed", destination=destination, files=files, detail=why(exc)
            )
    status: Literal["dry_run", "uploaded"] = "dry_run" if dry_run else "uploaded"
    logger.info(
        "comparison of %s: %s %s file(s) -> %s",
        comparison.test,
        status,
        files,
        destination,
    )
    return WmUploadSummary(status=status, destination=destination, files=files)
