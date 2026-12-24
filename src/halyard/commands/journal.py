"""How each of a project's commands ended, kept to be read later.

Passed, failed or not run was worked out, said in the chat, and gone. Which
suite failed on which piece of work, how often it had to be run again and how
long it took are asked afterwards, when the chat has moved on.

One row per command Halyard ran, whoever asked for it: `/command`, a
transition, a commit option. One that a workflow's step ran carries that step
— its run, name, phase and round — so it joins `workflow_steps`, as a kept
inspection does.

**The command's name, and nothing it said.** Its line may have been filled in
with something somebody typed, and what it printed can hold anything the
project can print. Neither is kept, not even the last line. Both are in the
chat, and the line is in Halyard's log.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from halyard.commands.running import Result, outcome, why_not_run
from halyard.core import keeping

_SCHEMA = """
CREATE TABLE IF NOT EXISTS command_runs (
    id            TEXT PRIMARY KEY,
    at            TEXT NOT NULL,
    project       TEXT NOT NULL,
    work          TEXT,
    command       TEXT NOT NULL,
    outcome       TEXT NOT NULL,
    why           TEXT,
    exit_code     INTEGER,
    took          REAL NOT NULL,
    transition    TEXT,
    commit_option TEXT,
    workflow_run  TEXT,
    step          TEXT,
    phase         INTEGER,
    round         INTEGER
);

CREATE INDEX IF NOT EXISTS command_runs_at_idx ON command_runs (at);
CREATE INDEX IF NOT EXISTS command_runs_work_idx ON command_runs (work);
"""


@dataclass(frozen=True)
class RanFor:
    """What a command ran for. All of it empty for one somebody ran by itself,
    with `/command`."""

    transition: str = ""
    commit_option: str = ""
    #: The run, as `workflow_steps` knows it, and which step of it.
    workflow_run: str = ""
    step: str = ""
    phase: int | None = None
    round: int | None = None


def record(
    path: Path,
    result: Result,
    *,
    at: datetime,
    project: str,
    work: str | None,
    command: str,
    not_run: Sequence[int] = (),
    ran_for: RanFor | None = None,
) -> None:
    """Keep how one command ended. `at` is when it started, `work` the work
    item its branch named then, and `not_run` the exit codes the project says
    mean it did not run. Never raises — see `halyard.core.keeping`."""
    ran_for = ran_for or RanFor()
    keeping.insert(
        path,
        _SCHEMA,
        "command_runs",
        {
            "id": uuid.uuid4().hex,
            "at": at.isoformat(),
            "project": project,
            "work": work,
            "command": command,
            "outcome": outcome(result, not_run),
            "why": why_not_run(result),
            "exit_code": result.exit_code,
            "took": result.seconds,
            "transition": ran_for.transition or None,
            "commit_option": ran_for.commit_option or None,
            "workflow_run": ran_for.workflow_run or None,
            "step": ran_for.step or None,
            "phase": ran_for.phase,
            "round": ran_for.round,
        },
    )


@dataclass(frozen=True)
class Kept:
    """A command run as the database keeps it."""

    at: datetime
    project: str
    work: str
    command: str
    outcome: str
    why: str
    exit_code: int | None
    took: float
    ran_for: RanFor


def of_work(path: Path, named: str) -> list[Kept]:
    """Every command run on one piece of work, oldest first — named as
    `keeping.same_work` takes it."""
    rows = keeping.select(
        path,
        _SCHEMA,
        "SELECT at, project, work, command, outcome, why, exit_code, took, "
        "transition, commit_option, workflow_run, step, phase, round "
        "FROM command_runs WHERE work IS NOT NULL ORDER BY at",
    )
    return [
        Kept(
            datetime.fromisoformat(at),
            project,
            work,
            command,
            ended,
            why or "",
            code,
            took,
            RanFor(transition or "", option or "", run or "", step or "", phase, number),
        )
        for (
            at,
            project,
            work,
            command,
            ended,
            why,
            code,
            took,
            transition,
            option,
            run,
            step,
            phase,
            number,
        ) in rows
        if keeping.same_work(work, named)
    ]
