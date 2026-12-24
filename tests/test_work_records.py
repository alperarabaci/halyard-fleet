"""Tests for what Halyard keeps about a piece of work beside its runs — how a
command ended, a commit, and which conversation was on what — and for reading
all of it back by the work.

Against real repositories and real databases: the branch is what everything
here hangs on, and a branch is git's to say."""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import subprocess
import warnings
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from halyard import frame, work_items
from halyard.commands import journal as commands
from halyard.commands.running import Result, why_not_run
from halyard.commits import journal as commits
from halyard.core import usage
from halyard.core.approvals import ApprovalRequest, ApprovalResolution, Decision, ResolutionReason
from halyard.core.audit import SqliteAuditSink, approval_requested, approval_resolved
from halyard.core.config_file import Project
from halyard.core.events import RiskLevel, Role
from halyard.core.registry import SessionInfo, SessionRegistry
from halyard.core.seats import Seat
from halyard.tasks import presence
from halyard.tasks.branches import work_at, work_of
from halyard.tasks.presence import Presence

AT = datetime(2026, 12, 24, 9, 0, tzinfo=UTC)


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def repository(where: Path, branch: str) -> Path:
    where.mkdir(parents=True)
    git(where, "init", "-q", "-b", branch)
    git(where, "config", "user.email", "t@example.com")
    git(where, "config", "user.name", "Tester")
    (where / "seed.txt").write_text("a\n")
    git(where, "add", ".")
    git(where, "commit", "-qm", "first")
    return where


@pytest.fixture
def shop(tmp_path: Path) -> Path:
    return repository(tmp_path / "code" / "shop", "361-round-the-fees")


@pytest.fixture
def database(tmp_path: Path) -> Path:
    return tmp_path / "halyard.db"


def rows(database: Path, sql: str) -> list[tuple]:
    with contextlib.closing(sqlite3.connect(database)) as db:
        return db.execute(sql).fetchall()


# --- the piece of work a branch is for ---------------------------------------


def test_a_numbered_branch_is_for_its_work_item() -> None:
    assert work_of("361-round-the-fees", "shop") == "shop#361"


def test_a_branch_without_a_number_is_for_itself() -> None:
    assert work_of("try-the-new-loader", "shop") == "try-the-new-loader"


def test_a_detached_head_is_for_nothing(shop: Path) -> None:
    assert work_of(None, "shop") is None
    git(shop, "switch", "-q", "--detach")
    assert work_at(shop, "shop") is None


# --- how a command ended -----------------------------------------------------


def ran(database: Path, result: Result, **more) -> None:
    commands.record(
        database,
        result,
        **{"at": AT, "project": "shop", "work": "shop#361", "command": "test-all", **more},
    )


@pytest.mark.parametrize(
    ("result", "ended", "why", "code"),
    [
        (Result(True, "12 passed", 3.0, exit_code=0), "passed", "", 0),
        (Result(False, "2 failed", 3.0, exit_code=1), "failed", "", 1),
        (Result(False, "nothing to run", 0.1, exit_code=5), "not run", "", 5),
        (Result(False, "", 3.0, stopped=True), "not run", "stopped", None),
        (Result(False, "", 3.0, timed_out=True, limit=3.0), "not run", "timed out", None),
        (Result(False, "no such directory", 0.0), "not run", "could not start", None),
    ],
)
def test_how_a_command_ended_and_why_there_was_no_result(
    database: Path, result: Result, ended: str, why: str, code: int | None
) -> None:
    ran(database, result, not_run=(5,))

    [kept] = commands.of_work(database, "shop#361")

    assert (kept.outcome, kept.why, kept.exit_code) == (ended, why, code)
    assert (kept.command, kept.at, kept.took) == ("test-all", AT, result.seconds)


def test_a_command_that_ended_by_itself_has_only_its_exit_code() -> None:
    assert why_not_run(Result(False, "", 1.0, exit_code=127)) is None


def test_nothing_a_command_printed_is_kept(database: Path) -> None:
    ran(database, Result(False, "token=s3cret\nFAILED test_fees", 3.0, exit_code=1))

    with contextlib.closing(sqlite3.connect(database)) as db:
        whole = "\n".join(db.iterdump())
    assert "FAILED" not in whole and "s3cret" not in whole


def test_a_record_that_cannot_be_kept_raises_nothing(tmp_path: Path, shop: Path) -> None:
    """A directory where the database should be: the rows are lost, and that is all."""
    ran(tmp_path, Result(True, "", 1.0, exit_code=0))
    commits.record(
        tmp_path,
        at=AT,
        project="shop",
        work="shop#361",
        repository=shop,
        branch="361-round-the-fees",
        revision="HEAD",
        pushed=False,
    )
    assert commands.of_work(tmp_path, "361") == []
    assert commits.of_work(tmp_path, "361") == []
    assert not presence.record(
        tmp_path, presence.Stay("shop", "shop#361", "s", "codex", "", "", AT, AT)
    )


# --- a commit ----------------------------------------------------------------


def test_a_commit_is_kept_whole_with_the_files_an_inspection_would_have_read(
    database: Path, shop: Path
) -> None:
    (shop / "fees.py").write_text("RATE = 2\n")
    inspected = frame.tree(shop)
    git(shop, "add", ".")
    git(shop, "commit", "-qm", "shop#361 round")
    made = git(shop, "rev-parse", "HEAD")
    short = git(shop, "rev-parse", "--short", "HEAD")
    # The branch moves on while a push is still under way.
    git(shop, "commit", "-q", "--allow-empty", "-m", "later")

    commits.record(
        database,
        at=AT,
        project="shop",
        work="shop#361",
        repository=shop,
        branch="361-round-the-fees",
        revision=short,
        pushed=True,
    )

    [kept] = commits.of_work(database, "361")
    assert (kept.revision, kept.branch, kept.pushed) == (made, "361-round-the-fees", True)
    assert inspected is not None and kept.content == inspected.content_id
    assert kept.content[:12] == inspected.content, "what the inspection's `Content:` line says"


def test_a_commit_git_cannot_find_is_kept_as_it_was_named(database: Path, shop: Path) -> None:
    commits.record(
        database,
        at=AT,
        project="shop",
        work="shop#361",
        repository=shop,
        branch="361-round-the-fees",
        revision="0123abc",
        pushed=False,
    )

    [kept] = commits.of_work(database, "361")
    assert (kept.revision, kept.content, kept.pushed) == ("0123abc", None, False)


# --- which conversation was on what ------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = AT

    def __call__(self) -> datetime:
        return self.now


def seats(project: str = "shop") -> list[Seat]:
    return [
        Seat(
            label="nav",
            runtime="claude-code",
            project=project,
            role=Role.NAVIGATOR,
            session=f"{project}-navigator",
        ),
        Seat(label="xrev", runtime="codex", project=project, role=Role.REVIEWER, session="rev"),
    ]


class Heard:
    """A registry with a `Presence` listening, driven the way the service does."""

    def __init__(self, database: Path, **projects: Project) -> None:
        self.clock = Clock()
        self.registry = SessionRegistry(clock=self.clock)
        self.presence = Presence(database=database, projects=projects)
        self.registry.listen(self.presence.seen)

    async def seen(self, cwd: Path, *, minutes: float = 0, session: str = "s-1", **more) -> None:
        self.clock.now += timedelta(minutes=minutes)
        await self.registry.observe(
            **{
                "session_id": session,
                "agent_id": "claude-code",
                "project": "shop",
                "session_name": "shop-navigator",
                "cwd": str(cwd),
                **more,
            }
        )
        await self.settled()

    async def settled(self) -> None:
        if self.presence._looking is not None:
            await self.presence._looking


def heard_in(database: Path, shop: Path) -> Heard:
    return Heard(database, shop=Project(name="shop", path=shop, seats=seats()))


async def test_an_agent_that_leaves_and_comes_back_has_a_row_each_time(
    database: Path, shop: Path
) -> None:
    heard = heard_in(database, shop)
    await heard.seen(shop)
    await heard.seen(shop, minutes=10)
    git(shop, "switch", "-qc", "362-show-the-rate")
    await heard.seen(shop, minutes=10)
    git(shop, "switch", "-q", "361-round-the-fees")
    await heard.seen(shop, minutes=10)

    first, second = presence.of_work(database, "361")
    [between] = presence.of_work(database, "362")

    def at(minutes: int) -> datetime:
        return AT + timedelta(minutes=minutes)

    assert (first.first, first.last) == (at(0), at(10))
    assert (between.first, between.last) == (at(20), at(20))
    assert (second.first, second.last) == (at(30), at(30))
    assert (first.agent, first.role, first.runtime) == ("nav", "navigator", "claude-code")


async def test_a_restart_carries_the_row_on(database: Path, shop: Path) -> None:
    await heard_in(database, shop).seen(shop)
    await heard_in(database, shop).seen(shop, minutes=5)

    [kept] = presence.of_work(database, "361")
    assert (kept.first, kept.last) == (AT, AT + timedelta(minutes=5))


async def test_an_agent_at_work_is_not_written_at_every_call(
    database: Path, shop: Path, monkeypatch
) -> None:
    written: list[presence.Stay] = []
    real = presence.record
    monkeypatch.setattr(
        presence, "record", lambda path, stay: written.append(stay) or real(path, stay)
    )
    heard = heard_in(database, shop)

    for _ in range(12):
        await heard.seen(shop, minutes=0.25)

    assert len(written) == 3, "the first, and once a minute after it"


async def test_calls_at_once_are_one_look_from_the_first_of_them(
    database: Path, shop: Path, monkeypatch
) -> None:
    looks: list[Path] = []
    real = presence.work_at
    monkeypatch.setattr(
        presence, "work_at", lambda path, project: looks.append(path) or real(path, project)
    )
    heard = heard_in(database, shop)
    for second in range(5):
        heard.clock.now = AT + timedelta(seconds=second)
        await heard.registry.observe(
            session_id="s-1", agent_id="claude-code", project="shop", cwd=str(shop)
        )
    await heard.settled()

    assert len(looks) <= 2
    [kept] = presence.of_work(database, "361")
    assert kept.first == AT, "an approval asked at the first of them is after this"


async def test_being_seen_does_no_work_on_the_caller_s_path(
    database: Path, shop: Path, monkeypatch
) -> None:
    """It is called on the path of every approval."""
    monkeypatch.setattr(presence, "work_at", lambda *_: pytest.fail("read the branch at once"))
    monkeypatch.setattr(presence, "record", lambda *_: pytest.fail("wrote at once"))
    listening = Presence(
        database=database, projects={"shop": Project(name="shop", path=shop, seats=[])}
    )

    listening.seen(
        SessionInfo(
            session_id="s-1",
            agent_id="codex",
            project="shop",
            cwd=str(shop),
            first_seen_at=AT,
            last_seen_at=AT,
        )
    )

    assert listening._looking is not None
    listening._looking.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await listening._looking


async def test_a_look_that_breaks_does_not_stop_the_next(
    database: Path, shop: Path, monkeypatch, caplog
) -> None:
    heard = heard_in(database, shop)
    with monkeypatch.context() as broken:
        broken.setattr(presence, "work_at", lambda *_: 1 / 0)
        await heard.seen(shop)
    assert "Could not say what s-1 is working on" in caplog.text

    await heard.seen(shop, minutes=1)

    assert len(presence.of_work(database, "361")) == 1


async def test_a_detached_head_leaves_the_agent_where_it_was(database: Path, shop: Path) -> None:
    heard = heard_in(database, shop)
    await heard.seen(shop)
    git(shop, "switch", "-q", "--detach")
    await heard.seen(shop, minutes=5)

    [kept] = presence.of_work(database, "361")
    assert kept.last == AT


async def test_an_agent_reading_in_another_project_is_still_on_its_own_work(
    tmp_path: Path, database: Path, shop: Path
) -> None:
    other = repository(tmp_path / "code" / "billing", "12-new-invoices")
    heard = Heard(
        database,
        shop=Project(name="shop", path=shop, seats=seats()),
        billing=Project(name="billing", path=other, seats=seats("billing")),
    )
    await heard.seen(shop)
    await heard.seen(other, minutes=5)
    assert presence.of_work(database, "12") == []

    await heard.seen(other, session="s-2", session_name="billing-navigator")

    [kept] = presence.of_work(database, "12")
    assert (kept.project, kept.work) == ("billing", "billing#12")


async def test_a_directory_in_no_project_is_nobody_s_work(
    tmp_path: Path, database: Path, shop: Path
) -> None:
    elsewhere = repository(tmp_path / "code" / "scratch", "9-not-ours")

    await heard_in(database, shop).seen(elsewhere, session_name=None)

    assert not database.exists()


async def test_a_project_inside_another_is_its_own(database: Path, shop: Path) -> None:
    inner = repository(shop / "vendor" / "rates", "7-daily-rates")
    heard = Heard(
        database,
        shop=Project(name="shop", path=shop, seats=[]),
        rates=Project(name="rates", path=inner, seats=[]),
    )

    await heard.seen(inner, session_name=None)

    assert [kept.work for kept in presence.of_work(database, "7")] == ["rates#7"]


async def test_the_name_a_runtime_gives_a_conversation_is_not_kept(
    database: Path, shop: Path
) -> None:
    """Some write it from what was said."""
    await heard_in(database, shop).seen(shop, session_name="Rounding the fees for a customer")

    [row] = rows(database, "SELECT * FROM agents_on_work")
    assert "Rounding" not in str(row)
    [kept] = presence.of_work(database, "361")
    # Two agents of one runtime would be a guess; here there is one.
    assert (kept.agent, kept.role) == ("nav", "navigator")


# --- the tokens of Halyard's own turns ----------------------------------------


def turn(session: str, *, work: str | None, purpose: str = "commit message") -> usage.Turn:
    return usage.Turn("claude-code", session, "haiku", purpose, "shop", 1, 40, 0, 0, None, work)


def test_a_table_from_before_gains_the_work_item_and_keeps_its_rows(database: Path) -> None:
    with contextlib.closing(sqlite3.connect(database)) as db:
        db.executescript(usage._SCHEMA + "ALTER TABLE turn_usage DROP COLUMN work;")
        db.execute(
            "INSERT INTO turn_usage (recorded_at, runtime, input_tokens, output_tokens, "
            "cache_write_tokens, cache_read_tokens) VALUES ('2026-09-15T12:00:00+00:00', 'x', "
            "1, 2, 3, 4)"
        )
        db.commit()

    usage.record(database, [turn("s-9", work="shop#361")], at=AT)
    usage.record(database, [turn("s-10", work="shop#361")], at=AT)

    assert rows(database, "SELECT work FROM turn_usage ORDER BY sequence") == [
        (None,),
        ("shop#361",),
        ("shop#361",),
    ]


# --- all of it, by the work ----------------------------------------------------


async def asked(
    sink: SqliteAuditSink,
    request: str,
    *,
    session: str,
    minutes: float,
    decision: Decision | None,
) -> None:
    at = AT + timedelta(minutes=minutes)
    approval = ApprovalRequest(
        request_id=request,
        nonce="n",
        session_id=session,
        agent_id="claude-code",
        project="a-directory-name",
        tool="Bash",
        command_summary="make deploy",
        command_full="make deploy",
        risk=RiskLevel.HIGH,
        reason="",
        created_at=at,
        expires_at=at + timedelta(minutes=5),
    )
    await sink.write(approval_requested(approval, now=at))
    if decision is not None:
        await sink.write(
            approval_resolved(
                approval,
                ApprovalResolution(
                    request_id=request,
                    decision=decision,
                    reason=ResolutionReason.USER,
                    decided_at=at + timedelta(seconds=30),
                ),
            )
        )


async def test_an_approval_is_the_work_s_its_conversation_was_on_when_it_asked(
    database: Path, shop: Path
) -> None:
    heard = heard_in(database, shop)
    await heard.seen(shop)
    git(shop, "switch", "-qc", "362-show-the-rate")
    await heard.seen(shop, minutes=10)
    git(shop, "switch", "-q", "361-round-the-fees")
    await heard.seen(shop, minutes=10)
    # A turn of Halyard's own: in no conversation, and found by its tokens.
    usage.record(database, [turn("own-1", work="shop#361", purpose="inspect proof")], at=AT)

    sink = SqliteAuditSink(database)
    await sink.open()
    try:
        await asked(sink, "r1", session="s-1", minutes=0, decision=Decision.ALLOW)
        await asked(sink, "r2", session="s-1", minutes=9, decision=Decision.DENY)
        await asked(sink, "r3", session="s-1", minutes=10, decision=Decision.ALLOW)
        await asked(sink, "r4", session="s-1", minutes=25, decision=None)
        await asked(sink, "r5", session="own-1", minutes=1, decision=Decision.ALLOW)
        await asked(sink, "r6", session="a-stranger", minutes=1, decision=Decision.ALLOW)
    finally:
        await sink.close()

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        [first] = work_items.about(database, "361")
        [second] = work_items.about(database, "362")

    assert (first.approvals.asked, first.approvals.allowed, first.approvals.denied) == (4, 2, 1)
    assert first.approvals.waited == timedelta(seconds=90)
    assert (second.approvals.asked, second.approvals.allowed) == (1, 1)


def test_a_number_two_projects_share_is_two_pieces_of_work(database: Path) -> None:
    ran(database, Result(True, "", 1.0, exit_code=0))
    ran(database, Result(False, "", 1.0, exit_code=1), project="billing", work="billing#361")

    found = work_items.about(database, "#361")

    assert [(one.work, one.commands[0].outcome) for one in found] == [
        ("billing#361", "failed"),
        ("shop#361", "passed"),
    ]
    assert [one.work for one in work_items.about(database, "shop#361")] == ["shop#361"]


def test_a_database_that_is_not_there_yet_is_not_made_by_reading(database: Path) -> None:
    assert work_items.about(database, "361") == []
    assert not database.exists()
