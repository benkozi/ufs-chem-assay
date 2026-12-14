"""The comparison output of one weather-model test run to the output store,
as one zip at the run's own path there:
<store>/runs/<graph run id>/tests/[<toolchain>/]<application>[/<build>]/<test
run id>/comparison.zip. Its members are every compared test's two CSVs,
rt.sh's nccmp logs (wm-artifacts/<test>/) and the bias plots
(wm-plots/<test>/), at the paths they have under the root, which are the run
zip's; nothing else, and never model output, goes in. A key that already
exists is refused. Failures are recorded, never raised: the upload never
changes the run's verdict."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Literal

from applications.ufs_weather_model.summary import (
    WmTestComparisonSummary,
    WmUploadSummary,
)
from baselines.store import is_s3
from logs import get_logger
from s3_sync import S3SyncConfig, check_reachable, sync
from settings import Settings
from transfer.s3 import list_keys, why

logger = get_logger("wm_eval")

COMPARISON_ZIP = "comparison.zip"
# What the comparison output is made of; anything else is never staged.
STAGED_SUFFIXES = frozenset({".csv", ".log", ".png"})
# Already compressed: stored in the zip as they are.
STORED_SUFFIXES = frozenset({".png"})


def staged_files(comparison: WmTestComparisonSummary) -> list[str]:
    """The test's comparison output, relative to the test run's directory;
    a path with another suffix is left out (logged)."""
    paths = [
        path
        for path in (
            comparison.csv,
            comparison.metadata_csv,
            *comparison.nccmp_logs,
            *comparison.plots,
        )
        if path is not None
    ]
    kept = []
    for path in paths:
        if Path(path).suffix in STAGED_SUFFIXES:
            kept.append(path)
        else:
            logger.warning("not uploading %s: not comparison output", path)
    return kept


def write_comparison_zip(
    run_dir: Path,
    under: str,
    comparisons: list[WmTestComparisonSummary],
    archive: Path,
) -> int:
    """The comparisons' output files in run_dir zipped into `archive`, each
    as <under>/<its path in the run directory>; how many went in (a file
    the summary names and the directory lacks is left out)."""
    count = 0
    with zipfile.ZipFile(archive, "w") as out:
        for comparison in comparisons:
            for path in staged_files(comparison):
                source = run_dir / path
                if not source.is_file():
                    continue
                stored = Path(path).suffix in STORED_SUFFIXES
                out.write(
                    source,
                    f"{under}/{path}",
                    compress_type=zipfile.ZIP_STORED
                    if stored
                    else zipfile.ZIP_DEFLATED,
                )
                count += 1
    return count


def upload_comparison(
    root_dir: Path,
    run_dir: Path,
    comparisons: list[WmTestComparisonSummary],
    *,
    dry_run: bool = False,
) -> WmUploadSummary:
    """The test run's comparison output, one zip, to <output store>/<the run
    directory's path under root_dir>/comparison.zip."""
    try:
        store = Settings().output_store
    except ValueError as exc:
        return WmUploadSummary(status="failed", detail=str(exc))
    under = run_dir.relative_to(root_dir).as_posix()
    s3 = is_s3(store)
    prefix = f"{store}/{under}" if s3 else str(Path(store) / under)
    destination = (
        f"{prefix}/{COMPARISON_ZIP}" if s3 else str(Path(prefix) / COMPARISON_ZIP)
    )
    with tempfile.TemporaryDirectory() as tmp:
        staging = Path(tmp)
        files = write_comparison_zip(
            run_dir, under, comparisons, staging / COMPARISON_ZIP
        )
        refused = WmUploadSummary(
            status="refused",
            destination=destination,
            files=files,
            detail=f"{destination} already exists",
        )
        try:
            if s3:
                check_reachable(store)
                if list_keys(prefix, COMPARISON_ZIP, profile=None):
                    return refused
                sync(
                    S3SyncConfig(
                        source=staging,
                        destination=prefix,
                        dry_run=dry_run,
                        only_show_errors=not dry_run,
                        exclude=["*"],
                        include=[COMPARISON_ZIP],
                    )
                )
            else:
                target = Path(destination)
                if target.exists():
                    return refused
                if dry_run:
                    logger.info("DRY RUN would copy %s to %s", COMPARISON_ZIP, target)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(staging / COMPARISON_ZIP, target)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.error("upload of %s failed: %s", destination, why(exc))
            return WmUploadSummary(
                status="failed", destination=destination, files=files, detail=why(exc)
            )
    status: Literal["dry_run", "uploaded"] = "dry_run" if dry_run else "uploaded"
    logger.info("comparison output: %s %s file(s) -> %s", status, files, destination)
    return WmUploadSummary(status=status, destination=destination, files=files)
