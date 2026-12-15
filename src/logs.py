"""Logging for the harness: one namespace logger, level from settings, and
the command that is logging (`run`, `watch`, `report`, ... or `pytest`) on
every line, so a captured log says which part of the harness wrote it."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from pydantic import ConfigDict, Field

from identity import IDENTITY_CONVENTIONS
from models.base import StrictModel


class LogConventions(StrictModel):
    """How the harness's log lines are named and laid out."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    logger_name: str = Field(
        IDENTITY_CONVENTIONS.harness_name,
        description=(
            "The namespace logger's name: the harness's own name, every module's "
            "logger under it"
        ),
    )
    line_format: str = Field(
        "%(asctime)s %(levelname)s %(name)s [%(command)s]: %(message)s",
        description=(
            "The format of every log line: time, level, logger, the command logging, "
            "message"
        ),
    )


LOG_CONVENTIONS = LogConventions()


# The process's command: one per process (the CLI's subcommand, or the
# pytest session), set before anything is logged.
_command = "-"


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"{LOG_CONVENTIONS.logger_name}.{name}")


def set_command(command: str) -> None:
    """Name the command this process runs; every later line carries it."""
    global _command
    _command = command


def current_command() -> str:
    return _command


@contextmanager
def as_command(command: str) -> Iterator[None]:
    """Name `command` on every line until the block ends, then the one
    before: a command run in-process by another (`run --watch` watching)."""
    previous = _command
    set_command(command)
    try:
        yield
    finally:
        set_command(previous)


class _CommandFilter(logging.Filter):
    """Stamp the process's command on every record the handler emits (a
    handler filter: it sees the records of every logger in the namespace)."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.command = _command
        return True


def configure_logging(level: str, command: str | None = None) -> None:
    """Configure the namespace logger once per session (idempotent); name
    the command when given."""
    if command is not None:
        set_command(command)
    logger = logging.getLogger(LOG_CONVENTIONS.logger_name)
    logger.setLevel(level.upper())
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(LOG_CONVENTIONS.line_format))
        handler.addFilter(_CommandFilter())
        logger.addHandler(handler)


@contextmanager
def log_to_file(path: Path) -> Iterator[Path]:
    """Also write every line of the namespace, in the terminal's format and
    with its command, to `path` (its directory created) until the block
    ends: a command's transcript."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(path)
    handler.setFormatter(logging.Formatter(LOG_CONVENTIONS.line_format))
    handler.addFilter(_CommandFilter())
    logger = logging.getLogger(LOG_CONVENTIONS.logger_name)
    logger.addHandler(handler)
    try:
        yield path
    finally:
        logger.removeHandler(handler)
        handler.close()
