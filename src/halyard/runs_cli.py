"""`halyard runs` — what a piece of work went through, read back without SQL.

A run that ends is kept in `workflow_runs` and `workflow_steps`, beside the
tokens (see `halyard.workflows.journal`). This prints them: the latest runs a
line each, or one piece of work's runs step by step, with what each answer
decided and on whose word. A run not finished yet — waiting on an agent, or
stopped for somebody — is read from its project's file, so it is there before
it ends. A run is named by its work or by its own name, the eight characters
its log lines and its steps' first lines carry. It only reads.

Under a piece of work's runs comes the rest of what is kept about it — see
`halyard.work_items`: which agents were on it, how each command ended, what was
committed, how many approvals it took and what Halyard's own turns wrote. Work
that never had a workflow has all of that and no run.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path

from halyard import work_items
from halyard.commands import journal as commands
from halyard.core import keeping
from halyard.workflows import journal
from halyard.workflows import runs as going_runs

USAGE = """usage: halyard runs [recent [n] | <work> | <run>]

  recent [n]   the last n workflow runs (10), a line each — what plain
               `halyard runs` prints too
  <work>       every run one piece of work had, step by step: when each step
               reached its agent, which round it was, and what the answer
               decided — with the step whose word it was, when that was
               another step's. Then the agents seen on it, the commands
               Halyard ran and how each ended, its commits, its approvals and
               Halyard's own turns. `alpha-engine#386`, `#386` and `386` name
               the same work.
  <run>        one run by its own name — `3f2a9c1e`, on its log lines and on
               the first line of each step it sent

A run is kept when it finishes or is stopped with ⏹; one still going is read
from its project's file. Steps kept before 2026-09-25 have no decisions, and
agents, commands and commits are kept since 2026-12-24.
"""


def main(args: Sequence[str]) -> int:
    """`halyard runs …` — see `USAGE`."""
    words = list(args)
    if not words or words[0] == "recent":
        rest = words[1:]
        if len(rest) > 1 or (rest and not (rest[0].isdigit() and int(rest[0]) > 0)):
            print(USAGE, file=sys.stderr)
            return 2
        return _recent(_database(), int(rest[0]) if rest else 10)
    if len(words) > 1 or words[0].startswith("-"):
        print(USAGE, file=sys.stderr)
        return 2
    return _work(_database(), words[0])


def _database() -> Path:
    """Where the control plane keeps its database, read the way it reads it."""
    try:
        from halyard.config import Settings

        return Settings().db_path
    except Exception:
        return Path("./halyard.db")


def _recent(database: Path, limit: int) -> int:
    runs = journal.recent(database, limit)
    if not runs:
        print(f"No workflow run is kept in {database} yet. A run is kept when it ends.")
        return 0
    rows = [
        (
            f"{run.started.astimezone():%m-%d %H:%M}",
            run.work,
            run.workflow,
            run.outcome,
            journal.lasted(run.started, run.finished),
            _counted(run),
        )
        for run in runs
    ]
    print("\n".join(_table(rows)))
    return 0


def _work(database: Path, work: str) -> int:
    """The runs `work` names — as work, or as a run's own name — kept and
    still going, oldest first, and then what else is kept about the work. A
    run asked for by its own name is that run and nothing beside it."""
    by_name = journal.named(database, work)
    kept = by_name or journal.of_work(database, work)
    names = {run.run_id for run in kept}
    unfinished = [
        (its_work, run)
        for _, its_work, run in going_runs.going(database.parent / "projects")
        if (run.ident and run.ident == work.strip()) or keeping.same_work(its_work, work)
        if journal.run_id(run, its_work) not in names
    ]
    beside = [] if by_name else work_items.about(database, work)
    if not kept and not unfinished and not beside:
        print(
            f"halyard runs: no run of {work!r} is kept in {database} or still going, "
            "and nothing else about it is kept",
            file=sys.stderr,
        )
        return 1
    printed = 0
    for run in kept:
        print(("\n" if printed else "") + _heading(run) + "\n")
        _print_steps(journal.steps_of(database, run.run_id))
        printed += 1
    for its_work, run in unfinished:
        print(("\n" if printed else "") + _going(its_work, run) + "\n")
        _print_steps(journal.deliveries(run))
        printed += 1
    for about in beside:
        for title, lines in _beside(about):
            print(("\n" if printed else "") + f"{about.work} · {title}\n")
            print("\n".join(f"  {line}" for line in lines))
            printed += 1
    return 0


def _beside(about: work_items.About) -> list[tuple[str, list[str]]]:
    """What is kept about a piece of work beside its runs, a part each, and
    only the parts there is something in."""
    parts: list[tuple[str, list[str]]] = []
    if about.stays:
        rows = [("from", "last heard", "agent", "role", "runtime")]
        rows += [
            (_when(stay.first), _when(stay.last), stay.agent or "?", stay.role, stay.runtime)
            for stay in about.stays
        ]
        parts.append(("agents", _table(rows)))
    if about.commands:
        rows = [("at", "command", "ended", "took", "for")]
        rows += [
            (_when(ran.at), ran.command, _ended(ran), _took(ran.took), _ran_for(ran))
            for ran in about.commands
        ]
        parts.append(("commands", _table(rows)))
    if about.commits:
        rows = [("at", "revision", "branch", "pushed")]
        rows += [
            (_when(made.at), made.revision[:12], made.branch, "yes" if made.pushed else "no")
            for made in about.commits
        ]
        parts.append(("commits", _table(rows)))
    if asked := about.approvals.asked:
        said = f"{asked} asked, {about.approvals.allowed} allowed, {about.approvals.denied} denied"
        waited = _took(about.approvals.waited.total_seconds())
        parts.append(("approvals", [f"{said} · open for {waited} in all"]))
    if about.turns:
        rows = [("for", "turns", "output tokens")]
        rows += [(turn.purpose, str(turn.turns), f"{turn.output_tokens:,}") for turn in about.turns]
        parts.append(("Halyard's own turns", _table(rows)))
    return parts


def _when(at: datetime) -> str:
    return f"{at.astimezone():%m-%d %H:%M}"


def _ended(ran: commands.Kept) -> str:
    """`passed`, `failed (exit 2)`, `not run (timed out)`."""
    if ran.why:
        return f"{ran.outcome} ({ran.why})"
    return ran.outcome if not ran.exit_code else f"{ran.outcome} (exit {ran.exit_code})"


def _ran_for(ran: commands.Kept) -> str:
    """What a command ran for, as somebody would say where it came from."""
    ran_for = ran.ran_for
    if ran_for.step:
        phase = f", phase {ran_for.phase}" if ran_for.phase else ""
        return f"step {ran_for.step}{phase}, round {ran_for.round}"
    if ran_for.transition:
        return f"transition {ran_for.transition}"
    return f"commit {ran_for.commit_option}" if ran_for.commit_option else "/command"


def _took(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.0f} s"
    start = datetime.min
    return journal.lasted(start, start + timedelta(seconds=seconds))


def _print_steps(steps: Sequence[journal.Delivery]) -> None:
    if not steps:
        print("  no step reached its agent")
        return
    print("\n".join(f"  {line}" for line in _steps(steps)))


def _going(work: str, run: going_runs.Run) -> str:
    """A run not finished yet: where it is, as the chat's line says it."""
    if run.waiting:
        state = f"waiting for {run.waiting_for}"
    elif run.sending_to:
        state = f"on its way to {run.sending_to}"
    else:
        state = f"stopped: {run.stopped or 'not started'}"
    named = f" · run {run.ident}" if run.ident else ""
    return f"{work} · {run.workflow} · {state}\n{run.since.astimezone():%m-%d %H:%M} → now{named}"


def _counted(run: journal.Kept) -> str:
    said = f"{run.deliveries} step" + ("" if run.deliveries == 1 else "s")
    if not run.phases:
        return said
    return f"{said}, {run.phases} phase" + ("" if run.phases == 1 else "s")


def _heading(run: journal.Kept) -> str:
    """Which run, and when: two lines, as the chat's report says them."""
    start, end = run.started.astimezone(), run.finished.astimezone()
    until = f"{end:%H:%M}" if start.date() == end.date() else f"{end:%m-%d %H:%M}"
    # A run kept since runs had names is kept under its name; one from before,
    # under its work and start, which says nothing a reader can use.
    named = "" if " " in run.run_id else f" · run {run.run_id}"
    return (
        f"{run.work} · {run.workflow} · {run.outcome}\n"
        f"{start:%m-%d %H:%M} → {until} · {journal.lasted(run.started, run.finished)}{named}"
    )


def _steps(steps: Sequence[journal.Delivery]) -> list[str]:
    """A step a line. A phase column only for a run that had phases, and the
    date only for one that went past midnight."""
    days = {step.at.astimezone().date() for step in steps}
    shape = "%H:%M" if len(days) == 1 else "%m-%d %H:%M"
    phased = any(step.phase is not None for step in steps)
    rows = [("at", "step", *(("phase",) if phased else ()), "round", "agent", "decided")]
    rows += [
        (
            f"{step.at.astimezone():{shape}}",
            step.step,
            *((str(step.phase or ""),) if phased else ()),
            str(step.round),
            step.agent,
            _decided(step),
        )
        for step in steps
    ]
    return _table(rows)


def _decided(step: journal.Delivery) -> str:
    """`back`, or `back (review)` when the run moved on another step's word."""
    if not step.decision:
        return ""
    if step.decided_by and step.decided_by != step.step:
        return f"{step.decision} ({step.decided_by})"
    return step.decision


def _table(rows: Sequence[Sequence[str]]) -> list[str]:
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    return [
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        for row in rows
    ]
