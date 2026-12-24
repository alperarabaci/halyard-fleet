"""What Halyard kept about one piece of work, put together.

Each kind of record is written by whoever knew it at the time: the workflow
its steps, the runner of commands how each ended, `/commit` the commit. They
share one thing, the piece of work they were for, and this reads them by it.
Two of them do not say it themselves. An approval says which conversation
asked, and `halyard.tasks.presence` says where that conversation was. What an
inspection of Halyard's own asked is found through its tokens, which carry the
work item. It only reads.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from halyard.commands import journal as commands
from halyard.commits import journal as commits
from halyard.core import keeping, usage
from halyard.tasks import presence


@dataclass(frozen=True)
class Approvals:
    """The cards a piece of work put in front of somebody."""

    asked: int = 0
    allowed: int = 0
    denied: int = 0
    #: How long the answered ones were open, together.
    waited: timedelta = timedelta()


@dataclass
class About:
    """Everything kept about one piece of work, but its workflow runs."""

    project: str
    work: str
    stays: list[presence.Stay] = field(default_factory=list)
    commands: list[commands.Kept] = field(default_factory=list)
    commits: list[commits.Kept] = field(default_factory=list)
    turns: list[usage.OnWork] = field(default_factory=list)
    approvals: Approvals = Approvals()


#: Asked on this work: the conversation's last stay that starts no later than
#: the question is one of the work's — or the question came from a turn of
#: Halyard's own that was for it.
_ASKED = """
SELECT asked.recorded_at, answered.recorded_at, json_extract(answered.detail, '$.decision')
FROM audit_log asked
LEFT JOIN audit_log answered
  ON answered.request_id = asked.request_id AND answered.action = 'approval.resolved'
WHERE asked.action = 'approval.requested'
  AND (
    EXISTS (
      SELECT 1 FROM agents_on_work stay
      WHERE stay.project = ?1 AND stay.work = ?2 AND stay.id = (
        SELECT id FROM agents_on_work
        WHERE session_id = asked.session_id AND first_seen_at <= asked.recorded_at
        ORDER BY first_seen_at DESC LIMIT 1
      )
    )
    OR asked.session_id IN (
      SELECT session_id FROM turn_usage WHERE project = ?1 AND work = ?2
    )
  )
"""


def about(database: Path, named: str) -> list[About]:
    """What is kept about the work `named` names, one entry for each piece of
    work it could be: `386` is a task in every project that has one."""
    found: dict[tuple[str, str], About] = {}

    def of(project: str, work: str) -> About:
        return found.setdefault((project, work), About(project, work))

    for stay in presence.of_work(database, named):
        of(stay.project, stay.work).stays.append(stay)
    for ran in commands.of_work(database, named):
        of(ran.project, ran.work).commands.append(ran)
    for made in commits.of_work(database, named):
        of(made.project, made.work).commits.append(made)
    for turn in usage.of_work(database, named):
        of(turn.project, turn.work).turns.append(turn)
    for one in found.values():
        one.approvals = _approvals(database, one.project, one.work)
    return sorted(found.values(), key=lambda one: (one.work, one.project))


def _approvals(database: Path, project: str, work: str) -> Approvals:
    rows = keeping.select(database, presence.SCHEMA, _ASKED, (project, work))
    answered = [(asked, at, decision) for asked, at, decision in rows if at]
    return Approvals(
        asked=len(rows),
        allowed=sum(decision == "allow" for *_, decision in answered),
        denied=sum(decision == "deny" for *_, decision in answered),
        waited=sum(
            (
                datetime.fromisoformat(at) - datetime.fromisoformat(asked)
                for asked, at, _ in answered
            ),
            timedelta(),
        ),
    )
