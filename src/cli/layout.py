"""Where a graph run's evidence lives: one directory per run,
<root_dir>/runs/<graph run id>/, holding its logs (the `run` transcript and
every stage log), its rendered scripts and effective config, and a copy of
its task graph. Nothing a run writes as evidence goes anywhere else, so runs
on one root never overwrite or mix with each other; <root_dir>/graph.json is
the pointer to the current run."""

from __future__ import annotations

import os
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import yaml
from pydantic import ConfigDict, Field, field_validator
from ulid import ULID

from models.base import StrictModel
from models.conventions import CONVENTIONS
from platforms import Platform


class LayoutConventions(StrictModel):
    """How runs are laid out and named."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id_pattern: re.Pattern[str] = Field(
        re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*"),
        description=(
            "A run id names a directory: a plain name, never a path or a dotfile."
        ),
    )
    graph_run_id_env: str = Field(
        CONVENTIONS.env_var("GRAPH_RUN_ID"),
        description=(
            "The environment variable a stage script's process carries: the graph run "
            "that started it (a driver session records it in its run.yaml)."
        ),
    )
    test_run_id_env: str = Field(
        CONVENTIONS.env_var("TEST_RUN_ID"),
        description=(
            "A test stage's process (and its Slurm job): the test run it is, minted by"
            " the scheduler when it starts the test node (apptests exports the same)."
        ),
    )


LAYOUT_CONVENTIONS = LayoutConventions()


class RunLayout(StrictModel):
    """The paths of one graph run under a root."""

    root_dir: Path = Field(description="The run root (`root_dir` of the run config)")
    run_id: str = Field(description="The graph run's ULID, as `run` minted it")

    @field_validator("run_id")
    @classmethod
    def _plain(cls, value: str) -> str:
        if not LAYOUT_CONVENTIONS.run_id_pattern.fullmatch(value):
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
        if not LAYOUT_CONVENTIONS.run_id_pattern.fullmatch(test_run_id):
            raise ValueError(
                f"test run id {test_run_id!r} is not a plain directory name"
            )
        return self.tests_lane_dir(toolchain, application, build) / test_run_id


class RootRecord(StrictModel):
    """<root_dir>/root.yaml: who a run root is, written once. Graph run ids
    are unique across roots, so a root needs an id only to file what runs
    share on it (the tests roots' histories) in the output store, under
    roots/<root id>/; each graph names its root by it."""

    root_id: str = Field(
        description="The root's ULID, minted when the file was written"
    )
    platform: Platform = Field(description="The machine the root is on")
    root_dir: Path = Field(description="The root's path on that machine")
    created_at: datetime = Field(description="When the file was written (UTC, aware)")


def root_record(root_dir: Path, platform: Platform) -> RootRecord:
    """The root's record, written first when the root has none: written
    whole to a private (0o600) scratch file and linked into place, which is
    exclusive, so two commands starting at once agree on one id and neither
    reads a half-written file; ValueError naming the file when it is not a
    root record."""
    path = root_dir / CONVENTIONS.root_record
    if not path.is_file():
        record = RootRecord(
            root_id=str(ULID()),
            platform=platform,
            root_dir=root_dir,
            created_at=datetime.now(UTC),
        )
        root_dir.mkdir(parents=True, exist_ok=True)
        text = yaml.safe_dump(record.model_dump(mode="json"), sort_keys=False)
        fd, scratch = tempfile.mkstemp(dir=root_dir, prefix=".root.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                f.write(text)
            os.link(scratch, path)
        except FileExistsError:
            pass  # another command published first: its id stands
        else:
            return record
        finally:
            os.unlink(scratch)
    try:
        return RootRecord.model_validate(yaml.safe_load(path.read_text()))
    except (ValueError, yaml.YAMLError) as exc:
        raise ValueError(f"{path}: not a root record ({exc})") from exc
