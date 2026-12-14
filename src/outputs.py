"""Output upload: a session's whole output root as one zip in the output
store, and back by its session id. A session `run` started is filed under
its graph run, `runs/<graph run id>/sessions/[<toolchain>/][<application>/]
[<session>/]<session id>.zip` (the path of its root under the run
directory); one pytest ran directly, `sessions/<session id>.zip`. The store
is an `s3://bucket/prefix` (through the S3 wrapper: one `aws s3 sync` of the
zip alone) or a local directory (a copy). Uploading replaces the zip — a
session is the same session every time it is re-uploaded. `upload.yaml`,
written into the root before it is zipped, says when and by whom the copy
was taken. Generic: nothing here knows the application.
"""

from __future__ import annotations

import contextlib
import fnmatch
import getpass
import os
import shutil
import socket
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

import yaml
from pydantic import ConfigDict, Field

from baselines.store import is_s3
from logs import get_logger
from models.base import StrictModel
from models.conventions import CONVENTIONS
from s3_sync import S3SyncConfig, sync
from transfer.s3 import LISTED_KEY

logger = get_logger("outputs")

# Already compressed: stored in the zip as they are.
STORED_SUFFIXES = frozenset({".png", ".gif", ".jpg", ".jpeg", ".zip", ".gz"})


class OutputUploadRecord(StrictModel):
    """upload.yaml: the copy of a session's output root taken by
    upload_output — which session, where to, when, by whom, how much.
    Rewritten on every upload."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str = Field(description="The session's ULID (run.yaml's run_id)")
    graph_run_id: str | None = Field(
        description=(
            "The graph run that started the session (run.yaml's graph_run_id); "
            "null for a session pytest ran directly"
        )
    )
    store: str = Field(
        description="The output store: an s3://bucket/prefix or a local directory"
    )
    key: str = Field(
        description=(
            "The zip's path in the store: runs/<graph run id>/sessions/…/"
            "<run_id>.zip, or sessions/<run_id>.zip"
        )
    )
    destination: str = Field(description="Where the zip lives: <store>/<key>")
    uploaded_at: datetime = Field(description="When the copy was taken (UTC, aware)")
    uploaded_by: str = Field(description="<user>@<hostname> that took it")
    files: int = Field(
        description="Files in the root at upload time (this record excluded)"
    )
    bytes: int = Field(description="Their total size")
    zip_bytes: int | None = Field(
        description=(
            "The zip's size; null in the record inside the zip (written "
            "before it) and under a dry run"
        )
    )


def _manifest_ids(output_root: Path) -> tuple[str, str | None]:
    """(run_id, graph_run_id) from the root's run.yaml; ValueError when it is
    not a session's output root."""
    manifest = output_root / CONVENTIONS.run_manifest
    if not manifest.is_file():
        raise ValueError(
            f"{output_root} is not a run's output root: no {CONVENTIONS.run_manifest}"
        )
    with open(manifest) as f:
        raw = yaml.safe_load(f)
    run_id = raw.get("run_id") if isinstance(raw, dict) else None
    if not isinstance(run_id, str) or not run_id:
        raise ValueError(f"{manifest} has no run_id")
    graph_run_id = raw.get("graph_run_id")
    return run_id, graph_run_id if isinstance(graph_run_id, str) else None


def session_key(output_root: Path) -> str:
    """The zip's path in the store for the session at `output_root`: under
    its graph run when run.yaml names one (the root's own path below
    runs/<id>/sessions/, when it lies there), else under sessions/."""
    run_id, graph_run_id = _manifest_ids(output_root)
    name = f"{run_id}.zip"
    sessions = CONVENTIONS.sessions_dirname
    if graph_run_id is None:
        return f"{sessions}/{name}"
    parts = output_root.resolve().parts
    marker = (CONVENTIONS.runs_dirname, graph_run_id, sessions)
    below: tuple[str, ...] = ()
    for i in range(len(parts) - 2):
        if parts[i : i + 3] == marker:
            below = parts[i + 3 :]
    return str(
        PurePosixPath(CONVENTIONS.runs_dirname, graph_run_id, sessions, *below, name)
    )


def _join(store: str, key: str) -> str:
    return f"{store.rstrip('/')}/{key}" if is_s3(store) else str(Path(store) / key)


def _inventory(output_root: Path) -> list[Path]:
    return sorted(
        path
        for path in output_root.rglob("*")
        if path.is_file()
        and path.relative_to(output_root).as_posix() != CONVENTIONS.upload_record
    )


def _write_zip(output_root: Path, archive: Path) -> None:
    with zipfile.ZipFile(archive, "w") as out:
        for path in sorted(output_root.rglob("*")):
            if path.is_file():
                out.write(
                    path,
                    path.relative_to(output_root).as_posix(),
                    compress_type=zipfile.ZIP_STORED
                    if path.suffix.lower() in STORED_SUFFIXES
                    else zipfile.ZIP_DEFLATED,
                )


def upload_output(
    output_root: Path, store: str, *, dry_run: bool = False
) -> OutputUploadRecord:
    """The whole root as one zip to <store>/<session_key>: upload.yaml
    written first (so it goes in too), the zip built in a temporary
    directory, then one sync of that zip alone (S3) or a copy that replaces
    the stored one (a directory store). A dry run writes, zips and sends
    nothing and logs the plan. Transfer errors propagate to the caller."""
    run_id, graph_run_id = _manifest_ids(output_root)
    key = session_key(output_root)
    destination = _join(store, key)
    files = _inventory(output_root)
    size = sum(path.stat().st_size for path in files)
    record = OutputUploadRecord(
        run_id=run_id,
        graph_run_id=graph_run_id,
        store=store,
        key=key,
        destination=destination,
        uploaded_at=datetime.now(UTC),
        uploaded_by=f"{getpass.getuser()}@{socket.gethostname()}",
        files=len(files),
        bytes=size,
        zip_bytes=None,
    )
    if dry_run:
        logger.info(
            "DRY RUN would zip %s file(s), %s bytes, from %s to %s",
            len(files),
            size,
            output_root,
            destination,
        )
        return record
    with open(output_root / CONVENTIONS.upload_record, "w") as f:
        yaml.safe_dump(record.model_dump(mode="json"), f, sort_keys=False)
    name = PurePosixPath(key).name
    with tempfile.TemporaryDirectory() as staging:
        archive = Path(staging) / name
        _write_zip(output_root, archive)
        zip_bytes = archive.stat().st_size
        if is_s3(store):
            sync(
                S3SyncConfig(
                    source=Path(staging),
                    destination=destination.rsplit("/", 1)[0],
                    exclude=["*"],
                    include=[name],
                    only_show_errors=True,
                )
            )
        else:
            target = Path(destination)
            target.parent.mkdir(parents=True, exist_ok=True)
            partial = target.with_name(f"{name}.tmp")
            shutil.copyfile(archive, partial)
            os.replace(partial, target)
    logger.info(
        "output of session %s (%s file(s), %s bytes, zipped %s) -> %s",
        run_id,
        len(files),
        size,
        zip_bytes,
        destination,
    )
    return record.model_copy(update={"zip_bytes": zip_bytes})


def _listed(store: str, under: str, pattern: str) -> list[str]:
    """Keys (relative to the store) under <store>/<under> whose path below
    it matches the aws filter `pattern`: a dry-run download that lists
    them."""
    source = f"{store.rstrip('/')}/{under}"
    with tempfile.TemporaryDirectory() as empty:
        result = sync(
            S3SyncConfig(
                source=source,
                destination=Path(empty),
                dry_run=True,
                exclude=["*"],
                include=[pattern],
            )
        )
    return [
        key.removeprefix(f"{store.rstrip('/')}/")
        for key in LISTED_KEY.findall(result.output)
    ]


def _found(store: str, under: str, pattern: str) -> list[str]:
    if is_s3(store):
        return _listed(store, under, pattern)
    base = Path(store) / under
    if not base.is_dir():
        return []
    return [
        path.relative_to(Path(store)).as_posix()
        for path in base.rglob("*.zip")
        if fnmatch.fnmatchcase(path.relative_to(base).as_posix(), pattern)
    ]


def find_output(session_id: str, store: str, *, graph_run_id: str | None = None) -> str:
    """The key of a session's zip: under runs/<graph_run_id>/sessions/ when
    given, else sessions/<id>.zip, else anywhere under runs/*/sessions/.
    ValueError when there is none, or more than one."""
    name = f"{session_id}.zip"
    runs, sessions = CONVENTIONS.runs_dirname, CONVENTIONS.sessions_dirname
    if graph_run_id is not None:
        searches = [(f"{runs}/{graph_run_id}/{sessions}", f"*{name}")]
    else:
        searches = [(sessions, name), (runs, f"*/{sessions}/*{name}")]
    for under, pattern in searches:
        keys = sorted(
            key
            for key in _found(store, under, pattern)
            if PurePosixPath(key).name == name
        )
        if len(keys) > 1:
            raise ValueError(
                f"{len(keys)} zips for session {session_id} under {store} "
                f"({', '.join(keys)}): name its graph run with --run"
            )
        if keys:
            return keys[0]
    raise ValueError(f"no output for {session_id} under {store}")


def _extract(archive: Path, into: Path) -> None:
    """Unpack a session zip: every member must stay inside `into`, and the
    zip must hold run.yaml at its top."""
    with zipfile.ZipFile(archive) as zipped:
        names = zipped.namelist()
        for member in names:
            path = PurePosixPath(member)
            if path.is_absolute() or ".." in path.parts:
                raise ValueError(f"{archive.name}: {member} lies outside the root")
        if CONVENTIONS.run_manifest not in names:
            raise ValueError(f"{archive.name} holds no {CONVENTIONS.run_manifest}")
        zipped.extractall(into)


def download_output(
    session_id: str,
    store: str,
    dest: Path,
    *,
    graph_run_id: str | None = None,
    dry_run: bool = False,
) -> Path:
    """A session's zip (find_output) unpacked into <dest>/<session id>/. The
    zip is fetched and unpacked in <dest>/.staging/<session id>/ and moved
    into place file by file (os.replace), so an existing target is refreshed
    in place, never removed, and files it holds that the zip lacks stay;
    only this session's staging directory is cleaned up (concurrent
    downloads into one dest do not disturb each other). A dry run names the
    zip and writes nothing. Returns the target path."""
    key = find_output(session_id, store, graph_run_id=graph_run_id)
    source = _join(store, key)
    target = dest / session_id
    if dry_run:
        logger.info("DRY RUN would download %s into %s", source, target)
        return target
    created = not dest.exists()
    staging = dest / CONVENTIONS.staging_dirname / session_id
    if staging.exists():
        shutil.rmtree(staging)
    fetched = staging / "zip"
    tree = staging / "tree"
    fetched.mkdir(parents=True)
    name = PurePosixPath(key).name
    try:
        if is_s3(store):
            sync(
                S3SyncConfig(
                    source=source.rsplit("/", 1)[0],
                    destination=fetched,
                    exclude=["*"],
                    include=[name],
                    only_show_errors=True,
                )
            )
        else:
            shutil.copyfile(source, fetched / name)
        _extract(fetched / name, tree)
        for path in tree.rglob("*"):
            if path.is_file():
                final = target / path.relative_to(tree)
                final.parent.mkdir(parents=True, exist_ok=True)
                os.replace(path, final)
    finally:
        # This session's staging only: another download into the same dest
        # may be mid-transfer in its own; the shared parent goes once empty.
        shutil.rmtree(staging, ignore_errors=True)
        with contextlib.suppress(OSError):
            (dest / CONVENTIONS.staging_dirname).rmdir()
        if created:
            with contextlib.suppress(OSError):
                dest.rmdir()  # this call made it and nothing landed
    record_path = target / CONVENTIONS.upload_record
    if record_path.is_file():
        with open(record_path) as f:
            record = OutputUploadRecord.model_validate(yaml.safe_load(f))
        logger.info(
            "session %s: %s file(s) uploaded %s by %s -> %s",
            session_id,
            record.files,
            record.uploaded_at.isoformat(),
            record.uploaded_by,
            target,
        )
    else:
        logger.info("session %s -> %s", session_id, target)
    return target
