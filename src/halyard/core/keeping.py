"""Writing a record beside the audit log, and reading it back.

What Halyard keeps about a piece of work — a command's outcome, a commit —
goes into tables of its own in the database the audit log lives in, so all of
it can be joined. The audit log is what a decision depends on; these are not,
and one rule follows for every one of them: **a record that cannot be written
costs the record, never what it describes.** So nothing here raises, and what
could not be done is in the log.
"""

from __future__ import annotations

import contextlib
import logging
import sqlite3
from collections.abc import Mapping, Sequence
from pathlib import Path

logger = logging.getLogger(__name__)


def insert(path: Path, schema: str, table: str, row: Mapping[str, object]) -> bool:
    """Write one row, making the table if it is not there yet. False when it
    could not be written."""
    try:
        with contextlib.closing(sqlite3.connect(path)) as db:
            db.executescript(schema)
            db.execute(
                f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
                tuple(row.values()),
            )
            db.commit()
    except sqlite3.Error:
        logger.warning("Could not keep a row of %s in %s", table, path, exc_info=True)
        return False
    return True


def select(path: Path, schema: str, sql: str, params: Sequence[object] = ()) -> list[tuple]:
    """Rows, or none: a database that is not there yet, or cannot be read, has
    kept nothing anybody can be shown."""
    if not path.is_file():
        return []
    try:
        with contextlib.closing(sqlite3.connect(path)) as db:
            db.executescript(schema)
            return db.execute(sql, tuple(params)).fetchall()
    except sqlite3.Error:
        logger.warning("Could not read what is kept in %s", path, exc_info=True)
        return []


def same_work(work: str, named: str) -> bool:
    """Whether `named` names `work`: in full, or by its number.
    `alpha-engine#386`, `#386` and `386` are the same work."""
    wanted = named.strip()
    number = wanted.lstrip("#")
    return work == wanted or bool(number and work.rpartition("#")[2] == number)
