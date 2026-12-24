"""The commits Halyard made, kept to be read later.

Git has the commit. What it does not have is the work item beside it, whether
it went to the server from the phone, and a place in the database the rest of
the work is kept in — the steps, the inspections, the commands. So `/commit`
leaves a row there. One made any other way, at a desk or by an agent, leaves
none: what Halyard did not do, it does not claim.

**The files' own id is kept with it.** `content` is the tree git wrote for the
commit, which is what an inspection says it read — the first twelve characters
of it, on its `Content:` line. Whether what was committed is what was inspected
is one comparison:

    SELECT i.inspection, i.status, c.revision
    FROM commits c JOIN inspection_runs i
      ON i.project = c.project AND i.content = substr(c.content, 1, 12);

The message is not kept. Git has it.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from halyard.commits.repository import identified
from halyard.core import keeping

_SCHEMA = """
CREATE TABLE IF NOT EXISTS commits (
    id       TEXT PRIMARY KEY,
    at       TEXT NOT NULL,
    project  TEXT NOT NULL,
    work     TEXT,
    branch   TEXT NOT NULL,
    revision TEXT NOT NULL,
    content  TEXT,
    pushed   INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS commits_at_idx ON commits (at);
CREATE INDEX IF NOT EXISTS commits_work_idx ON commits (work);
"""


def record(
    path: Path,
    *,
    at: datetime,
    project: str,
    work: str | None,
    repository: Path,
    branch: str,
    revision: str,
    pushed: bool,
) -> None:
    """Keep one commit. `revision` may be short: it is asked for in full, with
    the tree under it, and by its own name — the branch may have moved on by
    the time a push has ended. Never raises — see `halyard.core.keeping`."""
    whole, content = identified(repository, revision)
    keeping.insert(
        path,
        _SCHEMA,
        "commits",
        {
            "id": uuid.uuid4().hex,
            "at": at.isoformat(),
            "project": project,
            "work": work,
            "branch": branch,
            "revision": whole,
            "content": content,
            "pushed": int(pushed),
        },
    )


@dataclass(frozen=True)
class Kept:
    """A commit as the database keeps it."""

    at: datetime
    project: str
    work: str
    branch: str
    revision: str
    content: str | None
    #: Whether it was pushed with it, from the phone. One pushed later, by
    #: hand, still says no: nothing here heard of that.
    pushed: bool


def of_work(path: Path, named: str) -> list[Kept]:
    """Every commit Halyard made for one piece of work, oldest first — named
    as `keeping.same_work` takes it."""
    rows = keeping.select(
        path,
        _SCHEMA,
        "SELECT at, project, work, branch, revision, content, pushed "
        "FROM commits WHERE work IS NOT NULL ORDER BY at",
    )
    return [
        Kept(datetime.fromisoformat(at), project, work, branch, revision, content, bool(pushed))
        for at, project, work, branch, revision, content, pushed in rows
        if keeping.same_work(work, named)
    ]
