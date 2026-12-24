"""Committing a branch's work from a phone.

Its own package, deliberately. This shares nothing with the runtime machinery
next door: there is no `RuntimeSpec` here, no session, no seat, no transcript.
A commit is a fact about a *repository*, and the only thing it borrows from the
rest of Halyard is a way to ask a model for one sentence — which arrives as a
callable, so nothing in here has to know that Claude Code exists.

Four pieces, each testable without the others:

- `repository` — what git says and what git is told. Pure subprocess work.
- `proposals` — commits offered and not yet answered, and when they go stale.
- `journal` — the commits made, kept in the database beside the rest of the work.
- The channel renders them. `channels/telegram/commit_card.py` is that, kept
  apart from the approval cards for the same reason this package exists.
"""

from halyard.commits import confirmation
from halyard.commits.proposals import Proposal, Proposals
from halyard.commits.repository import (
    SYSTEM,
    Change,
    GitError,
    Uncommitted,
    assemble,
    brought_in,
    commit,
    described,
    flag_of,
    prompt,
    push,
    read,
    reference_for,
    summary_of,
)
from halyard.commits.validation import Checked, check, mentions_task

__all__ = [
    "SYSTEM",
    "Change",
    "Checked",
    "GitError",
    "Proposal",
    "Proposals",
    "Uncommitted",
    "assemble",
    "brought_in",
    "check",
    "commit",
    "confirmation",
    "described",
    "flag_of",
    "mentions_task",
    "prompt",
    "push",
    "read",
    "reference_for",
    "summary_of",
]
