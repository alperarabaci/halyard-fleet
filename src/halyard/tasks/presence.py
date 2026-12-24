"""Which conversation was on which piece of work, and from when.

An approval says which conversation asked and when, and not what the work was:
the branch says that, and by the time anybody wonders, the branch has moved on.
So each time a conversation is heard from, the branch it stands on is read, and
the database keeps where it was: a row when it is first seen on a piece of
work, and another when it is seen on a different one. An agent that goes from
one task to the next and back again has three rows.

**Everything else is joined, not marked.** The audit log is append-only and is
written on the path of an approval; nothing is added to it here. What an
approval was for is the conversation's last row that starts no later than it:

    SELECT p.work, a.recorded_at, a.detail
    FROM audit_log a JOIN agents_on_work p ON p.id = (
        SELECT id FROM agents_on_work
        WHERE session_id = a.session_id AND first_seen_at <= a.recorded_at
        ORDER BY first_seen_at DESC LIMIT 1)
    WHERE a.action = 'approval.requested';

The turns Halyard starts for itself are in no agent's conversation. They carry
their work item with their tokens — see `halyard.core.usage`.

**A row is not time worked.** It runs from the first time the conversation was
heard from on that work to the last, and says nothing of what was in between.

**Off to one side.** `seen` is called on the path of every approval, so it only
notes who was seen; reading the branch and writing the row happen after, one
at a time. A session's own name is not kept: some runtimes write it from what
the conversation is about. The agent is named as `halyard.yaml` names it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from halyard.core import keeping
from halyard.core.config_file import Project
from halyard.core.registry import SessionInfo
from halyard.core.seats import Seat, for_project, for_session
from halyard.tasks.branches import work_at

logger = logging.getLogger(__name__)

#: How often a conversation still on the same work has its last sighting
#: written. An agent at work is heard from many times a minute.
EVERY = timedelta(minutes=1)

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents_on_work (
    id            TEXT PRIMARY KEY,
    project       TEXT NOT NULL,
    work          TEXT NOT NULL,
    session_id    TEXT NOT NULL,
    runtime       TEXT NOT NULL,
    agent         TEXT,
    role          TEXT,
    first_seen_at TEXT NOT NULL,
    last_seen_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS agents_on_work_session_idx
    ON agents_on_work (session_id, first_seen_at);
CREATE INDEX IF NOT EXISTS agents_on_work_work_idx ON agents_on_work (work);
"""


@dataclass(frozen=True)
class Stay:
    """One conversation on one piece of work, from when it was first heard
    from there to the last."""

    project: str
    work: str
    session_id: str
    runtime: str
    #: The agent as `halyard.yaml` names it, and its role; empty when the
    #: conversation matched none.
    agent: str
    role: str
    first: datetime
    last: datetime


def record(path: Path, stay: Stay) -> bool:
    """Keep where a conversation was seen: its row carried on when it is still
    on the same work, a new one when it is not. False when it could not be
    written; never raises."""
    try:
        with contextlib.closing(sqlite3.connect(path)) as db:
            db.executescript(SCHEMA)
            last = db.execute(
                "SELECT id, project, work FROM agents_on_work WHERE session_id = ? "
                "ORDER BY first_seen_at DESC LIMIT 1",
                (stay.session_id,),
            ).fetchone()
            if last is not None and last[1:] == (stay.project, stay.work):
                db.execute(
                    "UPDATE agents_on_work SET last_seen_at = ?, agent = COALESCE(?, agent), "
                    "role = COALESCE(?, role) WHERE id = ?",
                    (stay.last.isoformat(), stay.agent or None, stay.role or None, last[0]),
                )
            else:
                db.execute(
                    "INSERT INTO agents_on_work (id, project, work, session_id, runtime, "
                    "agent, role, first_seen_at, last_seen_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        uuid.uuid4().hex,
                        stay.project,
                        stay.work,
                        stay.session_id,
                        stay.runtime,
                        stay.agent or None,
                        stay.role or None,
                        stay.first.isoformat(),
                        stay.last.isoformat(),
                    ),
                )
            db.commit()
    except sqlite3.Error:
        logger.warning("Could not keep who was on %s in %s", stay.work, path, exc_info=True)
        return False
    return True


def of_work(path: Path, named: str) -> list[Stay]:
    """Every conversation seen on one piece of work, in the order they came to
    it — named as `keeping.same_work` takes it."""
    rows = keeping.select(
        path,
        SCHEMA,
        "SELECT project, work, session_id, runtime, agent, role, first_seen_at, last_seen_at "
        "FROM agents_on_work ORDER BY first_seen_at",
    )
    return [
        Stay(
            project,
            work,
            session,
            runtime,
            agent or "",
            role or "",
            datetime.fromisoformat(first),
            datetime.fromisoformat(last),
        )
        for project, work, session, runtime, agent, role, first, last in rows
        if keeping.same_work(work, named)
    ]


class Presence:
    """Keeps where each conversation is seen, as the registry hears from it."""

    def __init__(self, *, database: Path, projects: Mapping[str, Project]) -> None:
        self._database = database
        self._projects = [found for found in projects.values() if found.path is not None]
        self._seats: list[Seat] = [seat for found in self._projects for seat in found.seats]
        #: Seen and not looked at yet, by conversation: when it was first seen
        #: since the last look, and how it stood the last time. Many calls at
        #: once from one conversation are one look.
        self._waiting: dict[str, tuple[datetime, SessionInfo]] = {}
        self._looking: asyncio.Task | None = None
        #: What was last written for each conversation, and as of when, so one
        #: that has not moved is not written again at every call.
        self._written: dict[str, tuple[str, str, datetime]] = {}

    def seen(self, session: SessionInfo) -> None:
        """A session was heard from. Returns at once; see the module docstring."""
        if not session.cwd:
            return
        first, _ = self._waiting.get(session.session_id, (session.last_seen_at, session))
        self._waiting[session.session_id] = (first, session)
        if self._looking is None or self._looking.done():
            # With no loop nothing here can run, and nothing is lost by skipping.
            with contextlib.suppress(RuntimeError):
                self._looking = asyncio.get_running_loop().create_task(self._look())

    async def _look(self) -> None:
        while self._waiting:
            first, session = self._waiting.pop(next(iter(self._waiting)))
            try:
                await asyncio.to_thread(self._keep, first, session)
            except Exception:
                logger.exception("Could not say what %s is working on", session.session_id)

    def _keep(self, first: datetime, session: SessionInfo) -> None:
        found = self._project_at(session.cwd or "")
        if found is None or found.path is None:
            return
        runtime = session.agent_id
        seat = for_session(self._seats, runtime, session.session_name, session.session_id)
        if seat is not None and seat.project and seat.project != found.name:
            # One project's agent reading in another's directory. It is still on
            # its own work, whatever branch is out over there.
            return
        seat = seat or for_project(list(found.seats), runtime, found.name)
        work = work_at(Path(session.cwd or ""), found.name)
        if work is None:
            # A detached head, in the middle of a rebase: where it was seen last
            # is still the best there is to say.
            return
        now = session.last_seen_at
        written = self._written.get(session.session_id)
        if written is not None and written[:2] == (found.name, work) and now - written[2] < EVERY:
            return
        role = (seat.role if seat is not None else None) or session.role
        kept = record(
            self._database,
            Stay(
                project=found.name,
                work=work,
                session_id=session.session_id,
                runtime=runtime,
                agent=seat.label if seat is not None else "",
                role=role.value if role is not None else "",
                first=first,
                last=now,
            ),
        )
        if kept:
            self._written[session.session_id] = (found.name, work, now)

    def _project_at(self, cwd: str) -> Project | None:
        """The configured project this directory is in — the innermost, where
        one is inside another."""
        try:
            here = Path(cwd).expanduser().resolve()
            roots = [(Path(found.path).expanduser().resolve(), found) for found in self._projects]
        except OSError:
            return None
        around = [(root, found) for root, found in roots if here.is_relative_to(root)]
        return max(around, key=lambda one: len(one[0].parts))[1] if around else None
