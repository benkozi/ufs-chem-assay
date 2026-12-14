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

    @property
    def sessions_dir(self) -> Path:
        """The output roots of the driver sessions the run started."""
        return self.run_dir / CONVENTIONS.sessions_dirname

    def session_dir(
        self, toolchain: str | None, application: str | None, session: str | None
    ) -> Path:
        """One driver session's output root:
        <run dir>/sessions/[<toolchain>/][<application>/][<session>]."""
        path = self.sessions_dir
        for part in (toolchain, application, session):
            if part is not None:
                path = path / part
        return path

    def tests_lane_dir(
        self, toolchain: str | None, application: str, build: str | None
    ) -> Path:
        """Where the run's test runs of one lane go:
        <run dir>/tests/[<toolchain>/]<application>[/<build>]/."""
        lane = self.run_dir / CONVENTIONS.tests_dirname
        for part in (toolchain, application, build):
            if part is not None:
                lane = lane / part
        return lane

    def test_run_dir(
        self,
        toolchain: str | None,
        application: str,
        build: str | None,
        test_run_id: str,
    ) -> Path:
        """One test run's directory: its ledger, output, junit reports and
        benchmark row, under the lane's directory by its own id."""
        if not _RUN_ID.fullmatch(test_run_id):
            raise ValueError(
                f"test run id {test_run_id!r} is not a plain directory name"
            )
        return self.tests_lane_dir(toolchain, application, build) / test_run_id


# The environment variable a stage script's process carries: the graph run
# that started it (a driver session records it in its run.yaml).
GRAPH_RUN_ID_ENV = CONVENTIONS.env_var("GRAPH_RUN_ID")
# A test stage's process (and its Slurm job): the test run it is, minted by
# the scheduler when it starts the test node (apptests exports the same).
TEST_RUN_ID_ENV = CONVENTIONS.env_var("TEST_RUN_ID")
