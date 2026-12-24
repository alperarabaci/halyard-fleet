"""Tests for `halyard runs` — the workflow runs kept in the database, read back
without SQL."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from halyard import runs_cli
from halyard.workflows import Round, Run
from halyard.workflows.journal import record

AT = datetime(2026, 9, 25, 9, 0, tzinfo=UTC)

#: A review sent back once and passed the second time, the navigator acting on
#: the reviewer's word both times.
REVIEWED = Run(
    workflow="level3",
    step=1,
    since=AT,
    chat="-100777",
    rounds={
        "review": (
            Round(at=AT, to="xrev", decision="back", decided_by="review"),
            Round(
                at=AT + timedelta(minutes=20), to="xrev", decision="forward", decided_by="review"
            ),
        ),
        "reviewed": (
            Round(at=AT + timedelta(minutes=5), to="nav", decision="back", decided_by="review"),
            Round(at=AT + timedelta(minutes=30), to="nav", decision="forward", decided_by="review"),
        ),
    },
)


@pytest.fixture
def database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A database of its own, never the one the running service keeps."""
    path = tmp_path / "halyard.db"
    monkeypatch.setattr(runs_cli, "_database", lambda: path)
    return path


def kept(database: Path, run: Run = REVIEWED, work: str = "alpha-engine#386") -> None:
    record(
        database,
        run,
        project="alpha-engine",
        work=work,
        outcome="done",
        finished=AT + timedelta(minutes=35),
    )


def test_plain_runs_lists_the_latest_a_line_each(database: Path, capsys) -> None:
    kept(database)

    assert runs_cli.main([]) == 0

    [line] = capsys.readouterr().out.splitlines()
    assert line.split()[2:] == ["alpha-engine#386", "level3", "done", "35", "min", "4", "steps"]


def test_a_work_is_shown_step_by_step_with_what_each_answer_decided(database: Path, capsys) -> None:
    kept(database)

    assert runs_cli.main(["#386"]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "alpha-engine#386 · level3 · done"
    assert " → " in lines[1] and lines[1].endswith("35 min")
    assert lines[3].split() == ["at", "step", "round", "agent", "decided"]
    assert [line.split()[1:] for line in lines[4:]] == [
        ["review", "1", "xrev", "back"],
        ["reviewed", "1", "nav", "back", "(review)"],
        ["review", "2", "xrev", "forward"],
        ["reviewed", "2", "nav", "forward", "(review)"],
    ]


def test_a_run_with_phases_says_each_step_s_phase(database: Path, capsys) -> None:
    phased = Run(
        workflow="level3phased",
        step=2,
        since=AT,
        chat="-100777",
        rounds={
            "discover@1": (Round(at=AT, to="xdrv", decision="forward", decided_by="discover"),),
            "develop@2": (Round(at=AT + timedelta(minutes=9), to="xdrv"),),
        },
    )
    kept(database, phased)

    assert runs_cli.main(["alpha-engine#386"]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines[3].split() == ["at", "step", "phase", "round", "agent", "decided"]
    assert lines[4].split()[1:] == ["discover", "1", "1", "xdrv", "forward"]
    assert lines[5].split()[1:] == ["develop", "2", "1", "xdrv"], "an answer that never came"


def test_a_work_that_had_no_run_says_so(database: Path, capsys) -> None:
    kept(database)

    assert runs_cli.main(["#999"]) == 1
    assert "no run of '#999'" in capsys.readouterr().err


def test_nothing_kept_yet_says_so(database: Path, capsys) -> None:
    assert runs_cli.main(["recent"]) == 0
    assert "No workflow run is kept" in capsys.readouterr().out


@pytest.mark.parametrize("args", [["recent", "0"], ["recent", "ten"], ["#386", "#387"], ["--all"]])
def test_what_it_does_not_take_is_refused_with_how_to_ask(
    database: Path, capsys, args: list[str]
) -> None:
    assert runs_cli.main(args) == 2
    assert "usage: halyard runs" in capsys.readouterr().err


# --- a run by its own name, and one still going --------------------------------


def going(database: Path, run: Run, work: str = "alpha-engine#453") -> None:
    """A run not finished yet, in its project's file beside the database."""
    from halyard.workflows import save
    from halyard.workflows.runs import FILE

    save(database.parent / "projects" / "alpha-engine" / FILE, work, run)


def test_a_run_still_going_is_shown_by_its_work(database: Path, capsys) -> None:
    """It is only kept in the database when it ends, and the run worth looking
    at is usually the one that has not."""
    waiting = replace(REVIEWED, ident="3f2a9c1e", waiting_for="xnav", waiting=True)
    going(database, waiting)

    code = runs_cli.main(["#453"])

    out = capsys.readouterr().out
    assert code == 0
    assert "alpha-engine#453 · level3 · waiting for xnav" in out
    assert "run 3f2a9c1e" in out
    assert "review" in out and "reviewed" in out


def test_a_step_on_its_way_is_shown_on_its_way(database: Path, capsys) -> None:
    """Its commands and inspections first: nothing waits on its agent yet."""
    going(database, replace(REVIEWED, ident="3f2a9c1e", waiting=False).sending("xnav"))

    assert runs_cli.main(["#453"]) == 0
    assert "alpha-engine#453 · level3 · on its way to xnav" in capsys.readouterr().out


def test_a_run_is_found_by_its_own_name(database: Path, capsys) -> None:
    going(
        database,
        replace(REVIEWED, ident="3f2a9c1e", waiting=False, stopped="it was asked to wait"),
    )
    kept(database, replace(REVIEWED, ident="aa11bb22"), work="alpha-engine#400")

    assert runs_cli.main(["3f2a9c1e"]) == 0
    first = capsys.readouterr().out
    assert runs_cli.main(["aa11bb22"]) == 0
    second = capsys.readouterr().out

    assert "alpha-engine#453 · level3 · stopped: it was asked to wait" in first
    assert "alpha-engine#400 · level3 · done" in second and "run aa11bb22" in second


def test_a_name_nothing_has_is_said(database: Path, capsys) -> None:
    assert runs_cli.main(["ffffffff"]) == 1
    assert "or still going" in capsys.readouterr().err


# --- what else is kept about the work -----------------------------------------


def beside(database: Path, work: str = "shop#361", project: str = "shop") -> None:
    """An afternoon on one work item: two agents, two runs of the tests, one
    inspection of Halyard's own, a commit."""
    from halyard.commands import journal as commands
    from halyard.commands.running import Result
    from halyard.commits import journal as commits
    from halyard.core import keeping, usage
    from halyard.tasks import presence

    def at(minutes: int) -> datetime:
        return AT + timedelta(minutes=minutes)

    presence.record(
        database,
        presence.Stay(project, work, "s-1", "claude-code", "nav", "navigator", at(0), at(35)),
    )
    presence.record(database, presence.Stay(project, work, "s-2", "codex", "", "", at(5), at(9)))
    step = commands.RanFor(
        transition="develop", workflow_run="3f2a9c1e", step="develop", phase=2, round=1
    )
    for result, ran_for in [
        (Result(False, "", 252.0, exit_code=1), step),
        (Result(False, "", 12.0, stopped=True), commands.RanFor(commit_option="fast")),
        (Result(True, "", 3.0, exit_code=0), commands.RanFor(transition="close")),
        (Result(True, "", 3.0, exit_code=0), commands.RanFor()),
    ]:
        commands.record(
            database,
            result,
            at=at(10),
            project=project,
            work=work,
            command="test-all",
            ran_for=ran_for,
        )
    keeping.insert(
        database,
        commits._SCHEMA,
        "commits",
        {
            "id": f"c-{work}",
            "at": at(34).isoformat(),
            "project": project,
            "work": work,
            "branch": "361-round-the-fees",
            "revision": "1cbc77539a0b4d3f8e6c",
            "pushed": 1,
        },
    )
    usage.record(
        database,
        [
            usage.Turn(
                "claude-code", "own", "haiku", "inspect proof", project, 1, 1234, 0, 0, 0, work
            )
        ],
        at=at(20),
    )


def test_work_with_no_workflow_shows_what_else_is_kept(database: Path, capsys) -> None:
    beside(database)

    assert runs_cli.main(["361"]) == 0

    parts = capsys.readouterr().out.strip().split("\n\n")
    headings = parts[::2]
    said = [[line.split() for line in part.splitlines()] for part in parts[1::2]]
    assert headings == [
        "shop#361 · agents",
        "shop#361 · commands",
        "shop#361 · commits",
        "shop#361 · Halyard's own turns",
    ]
    agents, ran, made, turns = said
    assert [line[4:] for line in agents[1:]] == [
        ["nav", "navigator", "claude-code"],
        ["?", "codex"],
    ]
    assert [" ".join(line[3:]) for line in ran[1:]] == [
        "failed (exit 1) 4 min step develop, phase 2, round 1",
        "not run (stopped) 12 s commit fast",
        "passed 3 s transition close",
        "passed 3 s /command",
    ]
    assert made[1][2:] == ["1cbc77539a0b", "361-round-the-fees", "yes"]
    assert turns[1] == ["inspect", "proof", "1", "1,234"]


def test_the_runs_of_a_work_come_before_the_rest(database: Path, capsys) -> None:
    kept(database, work="shop#361")
    beside(database)

    assert runs_cli.main(["shop#361"]) == 0

    out = capsys.readouterr().out
    assert out.startswith("shop#361 · level3 · done\n")
    assert out.index("reviewed") < out.index("shop#361 · agents") < out.index("shop#361 · commits")


def test_a_run_asked_for_by_name_is_shown_alone(database: Path, capsys) -> None:
    kept(database, replace(REVIEWED, ident="3f2a9c1e"), work="shop#361")
    beside(database)

    assert runs_cli.main(["3f2a9c1e"]) == 0

    assert "· agents" not in capsys.readouterr().out
