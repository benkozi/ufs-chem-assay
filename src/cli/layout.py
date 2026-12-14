"""Where a graph run's evidence lives: one directory per run,
<root_dir>/runs/<graph run id>/, holding its logs (the `run` transcript and
every stage log), its rendered scripts and effective config, and a copy of
its task graph. Nothing a run writes as evidence goes anywhere else, so runs
on one root never overwrite or mix with each other; <root_dir>/graph.json is
the pointer to the current run."""

from __future__ import annotations

import re
from pathlib import Path

from pydantic import Field, field_validator

from models.base import StrictModel
from models.conventions import CONVENTIONS

# A run id names a directory: a plain name, never a path or a dotfile.
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


class RunLayout(StrictModel):
    """The paths of one graph run under a root."""

    root_dir: Path = Field(description="The run root (`root_dir` of the run config)")
    run_id: str = Field(description="The graph run's ULID, as `run` minted it")

    @field_validator("run_id")
    @classmethod
    def _plain(cls, value: str) -> str:
        if not _RUN_ID.fullmatch(value):
            raise ValueError(f"run_id {value!r} is not a plain directory name")
        return value

    @property
    def run_dir(self) -> Path:
        """<root_dir>/runs/<run id>/."""
        return self.root_dir / CONVENTIONS.runs_dirname / self.run_id

    @property
    def logs_dir(self) -> Path:
        """The run's stage logs and transcript."""
        return self.run_dir / CONVENTIONS.logs_dirname

    @property
    def scripts_dir(self) -> Path:
        """The run's rendered stage scripts and effective config."""
        return self.run_dir / CONVENTIONS.scripts_dirname

    @property
    def graph_copy(self) -> Path:
        """The run's own copy of its task graph, rewritten with the pointer."""
        return self.run_dir / CONVENTIONS.task_graph

    @property
    def effective_config(self) -> Path:
        """The effective config `run` wrote beside the run's scripts."""
        return self.scripts_dir / CONVENTIONS.effective_config

    @property
    def transcript(self) -> Path:
        """The `run` transcript: one per graph run."""
        return self.logs_dir / CONVENTIONS.run_transcript


# The environment variable a stage script's process carries: the graph run
# that started it (a driver session records it in its run.yaml).
GRAPH_RUN_ID_ENV = CONVENTIONS.env_var("GRAPH_RUN_ID")
