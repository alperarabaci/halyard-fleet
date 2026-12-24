"""Tests for `/command` — running a project's own commands from a phone.

Real commands in a real directory, because what could go wrong is the shell: a
command that fails, one that takes too long, one that has to see the project's
files. A double would agree with whatever this file already believes.

The one thing kept honest with a stub is *how long* — a test that waited an
hour to prove a timeout is not a test anybody runs.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path

import pytest

from halyard.channels.telegram import cards
from halyard.channels.telegram.adapter import TelegramChannel
from halyard.commands import catalogue, running
from halyard.core.approvals import ApprovalStore
from halyard.core.audit import AuditLog, JsonlAuditSink
from halyard.core.config_file import Project
from halyard.core.seats import Seat

CHAT = "-100777"
APPROVER = "4242"
INTRUDER = "9999"

COMMANDS = {
    "cleanup": "make cleanup-merged-branches",
    "bootstrap": "make bootstrap-up",
    "test-all": "make test-all",
}


class FakeApi:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.edits: list[dict] = []

    async def open(self) -> None: ...
    async def close(self) -> None: ...
    async def set_my_commands(self, commands) -> None: ...

    async def send_message(self, chat_id, text, *, reply_markup=None, **kwargs) -> dict:
        self.sent.append({"text": text, "reply_markup": reply_markup})
        return {"message_id": len(self.sent) + 100}

    async def edit_message_text(self, chat_id, message_id, text, **kwargs):
        self.edits.append({"message_id": message_id, "text": text})
        return {"message_id": message_id}

    async def answer_callback_query(self, callback_query_id, *, text=None): ...


@pytest.fixture
async def wired(tmp_path: Path):
    place = tmp_path / "alpha-engine"
    place.mkdir()
    audit = AuditLog([JsonlAuditSink(tmp_path / "audit.jsonl")])
    await audit.open()
    api = FakeApi()
    project = Project(name="alpha-engine", path=place, seats=[], commands=dict(COMMANDS))
    channel = TelegramChannel(
        api=api,
        store=ApprovalStore(ttl=timedelta(minutes=5)),
        audit=audit,
        chat_id=CHAT,
        authorized_user_ids=frozenset({APPROVER}),
        seats=[Seat(label="nav", runtime="claude-code", chat=CHAT, project="alpha-engine")],
        repositories={"alpha-engine": project},
        poll_retry_seconds=0.01,
    )
    try:
        yield channel, api, place
    finally:
        await audit.close()


def typed(text: str, *, user: str = APPROVER) -> dict:
    return {"message_id": 1, "from": {"id": int(user)}, "chat": {"id": CHAT}, "text": text}


def pressed(name: str, *, user: str = APPROVER) -> dict:
    return {
        "id": "cb1",
        "from": {"id": int(user)},
        "data": cards.choice_data("run", name),
        "message": {"message_id": 5, "chat": {"id": CHAT}, "text": "Which command?"},
    }


def teach(channel: TelegramChannel, **commands: str) -> None:
    """Replace what the project offers, as `halyard.yaml` would."""
    from dataclasses import replace

    found = channel._repositories["alpha-engine"]
    channel._repositories["alpha-engine"] = replace(found, commands=commands)


async def finished(channel: TelegramChannel) -> None:
    """Wait for whatever `/command` started, and for it to have reported.

    The run is detached on purpose — that is the feature — so a test has to
    wait for it the way a person does.
    """
    for _ in range(400):
        await asyncio.sleep(0.02)
        if not channel._working:
            await asyncio.sleep(0.05)
            return


async def settled(channel: TelegramChannel) -> None:
    """Wait for whatever the command detached.

    `/commit`, `/label` and the commit buttons run off the poll loop on purpose
    — a project's test suite must not stop everybody else's approvals being
    answered — so a test has to wait for them the way a person does.
    """
    for _ in range(400):
        pending = [task for task in channel._sending if not task.done()]
        if not pending:
            await asyncio.sleep(0.02)
            return
        await asyncio.gather(*pending, return_exceptions=True)


async def deliver(channel: TelegramChannel, update: dict) -> None:
    await channel._handle_message(update)
    await settled(channel)


async def tap(channel: TelegramChannel, callback: dict) -> None:
    await channel._handle_callback(callback)
    await settled(channel)


# --- what is offered --------------------------------------------------------


async def test_a_bare_command_asks_which_one(wired) -> None:
    """Telegram's menu pastes `/command` and stops, so the useful next thing is
    the question rather than a list to type from."""
    channel, api, _ = wired

    await deliver(channel, typed("/command"))

    assert "Run which one?" in api.sent[-1]["text"]
    offered = {
        button["text"]
        for row in api.sent[-1]["reply_markup"]["inline_keyboard"]
        for button in row
        if button != cards.CANCEL
    }
    assert offered == {"cleanup", "bootstrap", "test-all"}


async def test_a_project_with_no_commands_says_so(wired) -> None:
    channel, api, _ = wired
    teach(channel)

    await deliver(channel, typed("/command"))

    assert "lists no commands" in api.sent[-1]["text"]


async def test_a_name_nobody_knows_says_so_and_then_asks(wired) -> None:
    channel, api, _ = wired

    await deliver(channel, typed("/command deploy-to-production"))

    assert "no command called" in api.sent[-2]["text"]
    assert "Run which one?" in api.sent[-1]["text"]


# --- running ----------------------------------------------------------------


async def test_a_command_that_passes_reports_its_tail(wired) -> None:
    channel, api, _ = wired
    teach(channel, greet="echo one; echo two; echo three")

    await deliver(channel, typed("/command greet"))
    await finished(channel)

    assert "Running" in api.sent[0]["text"]
    assert "finished in" in api.sent[-1]["text"]
    assert "three" in api.sent[-1]["text"]


@pytest.mark.parametrize("quiet", [True, False])
async def test_a_command_starting_rings_only_when_asked_and_its_end_always(
    wired, quiet: bool
) -> None:
    """`TELEGRAM_QUIET_STATUS`: "Running …" only says it began, so it arrives
    without a sound unless the setting is off. How it ended always rings."""
    channel, api, _ = wired
    channel._quiet_status = quiet
    teach(channel, greet="echo one")
    silent: list[str] = []
    sending = api.send_message

    async def send_message(chat_id, text, **kwargs):
        if kwargs.get("silent"):
            silent.append(text)
        return await sending(chat_id, text, **kwargs)

    api.send_message = send_message

    await deliver(channel, typed("/command greet"))
    await finished(channel)

    assert "Running" in api.sent[0]["text"]
    assert "finished in" in api.sent[-1]["text"]
    assert silent == ([api.sent[0]["text"]] if quiet else [])


async def test_a_command_that_fails_says_so_and_shows_more(wired) -> None:
    """A test runner puts what broke at the end, and one line of it is a riddle."""
    channel, api, _ = wired
    teach(channel, broken="echo 'FAILED tests/test_thing.py::test_one'; exit 2")

    await deliver(channel, typed("/command broken"))
    await finished(channel)

    assert "failed after" in api.sent[-1]["text"]
    assert "test_thing.py::test_one" in api.sent[-1]["text"]


async def test_it_runs_inside_the_project(wired) -> None:
    channel, api, place = wired
    (place / "Makefile").write_text("all:\n\techo hi\n")
    teach(channel, here="test -f Makefile && echo found-it")

    await deliver(channel, typed("/command here"))
    await finished(channel)

    assert "found-it" in api.sent[-1]["text"]


async def test_pressing_a_button_runs_that_command(wired) -> None:
    channel, api, _ = wired
    teach(channel, greet="echo pressed")

    await tap(channel, pressed("greet"))
    await finished(channel)

    assert "pressed" in api.sent[-1]["text"]


async def test_the_card_is_spent_once_a_command_is_chosen(wired) -> None:
    """Closed, saying which, so the same command cannot be started again by a
    second press on a card still showing its buttons."""
    channel, api, _ = wired
    teach(channel, greet="echo pressed")

    await tap(channel, pressed("greet"))
    await finished(channel)

    [closed] = [edit for edit in api.edits if edit["message_id"] == 5]
    assert closed["text"] == "Which command?\n\n☑️ greet"


async def test_somebody_else_pressing_it_runs_nothing(wired) -> None:
    channel, _, place = wired
    teach(channel, touch=f"touch {place / 'ran'}")

    await tap(channel, pressed("touch", user=INTRUDER))
    await finished(channel)

    assert not (place / "ran").exists()


# --- one at a time ----------------------------------------------------------


async def test_a_second_command_is_refused_while_one_runs(wired) -> None:
    """Two `make` runs in one directory fight over the same build outputs, and
    the second one's failure is a mystery."""
    channel, api, _ = wired
    teach(channel, slow="sleep 0.4", quick="echo quick")

    # Deliberately not waiting for the first: the second arrives *while* it
    # runs, which is the whole case.
    await channel._handle_message(typed("/command slow"))
    await channel._handle_message(typed("/command quick"))

    assert "still running" in api.sent[-1]["text"]
    await finished(channel)


async def test_the_project_is_free_again_once_it_finishes(wired) -> None:
    channel, api, _ = wired
    teach(channel, quick="echo done")

    await deliver(channel, typed("/command quick"))
    await finished(channel)
    assert channel._working == {}

    await deliver(channel, typed("/command quick"))
    await finished(channel)
    assert "finished in" in api.sent[-1]["text"]


async def test_a_command_that_could_not_start_frees_the_project(wired, monkeypatch) -> None:
    """A project left marked busy by a crash would refuse everything afterwards
    for no reason anybody could see."""
    channel, api, _ = wired
    teach(channel, boom="echo hi")

    def explode(*args, **kwargs):
        raise RuntimeError("no shell today")

    monkeypatch.setattr(running, "run", explode)
    await deliver(channel, typed("/command boom"))
    await finished(channel)

    assert channel._working == {}
    assert "could not be started" in api.sent[-1]["text"]


# --- the runner itself ------------------------------------------------------


def test_a_run_that_outlives_its_clock_is_reported_as_stopped(tmp_path: Path) -> None:
    result = running.run("sleep 5", tmp_path, timeout=0.2)

    assert result.timed_out is True
    assert result.ok is False
    assert result.output == "It printed nothing before its 0.2 s limit."


def test_a_passing_run_keeps_only_its_last_lines(tmp_path: Path) -> None:
    result = running.run("seq 1 100", tmp_path)

    assert result.ok is True
    assert result.output.splitlines() == [str(n) for n in range(96, 101)]


def test_a_failing_run_keeps_more_of_them(tmp_path: Path) -> None:
    result = running.run("seq 1 100 && exit 1", tmp_path)

    assert result.ok is False
    assert len(result.output.splitlines()) == running.LINES_WHEN_IT_FAILED


def test_nothing_it_runs_can_ask_a_person_anything(tmp_path: Path) -> None:
    """A `make` target that shells out to git for a credential would otherwise
    block until the timeout for an answer nobody is there to give."""
    result = running.run("echo $GIT_TERMINAL_PROMPT:$CI", tmp_path)

    assert result.output.strip() == "0:1"


def test_a_command_that_cannot_be_started_is_answered_not_raised(tmp_path: Path) -> None:
    result = running.run("echo hi", tmp_path / "not-a-directory")

    assert result.ok is False
    assert result.output


# --- the catalogue ----------------------------------------------------------


def test_commands_keep_the_order_they_were_written() -> None:
    listed = catalogue.offered({"b": "echo b", "a": "echo a"})

    assert [c.name for c in listed] == ["b", "a"]


def test_an_entry_missing_its_command_is_skipped_not_fatal() -> None:
    listed = catalogue.offered({"empty": "", "fine": "echo fine"})

    assert [c.name for c in listed] == ["fine"]


def test_a_name_too_long_for_a_button_is_refused() -> None:
    listed = catalogue.offered({"x" * 60: "echo x", "fine": "echo fine"})

    assert [c.name for c in listed] == ["fine"]


def test_a_name_is_matched_however_it_was_typed() -> None:
    assert catalogue.resolve(COMMANDS, "  TEST-ALL ").line == "make test-all"
    assert catalogue.resolve(COMMANDS, "nothing") is None


def test_terminal_colour_is_stripped_from_what_the_phone_sees(tmp_path: Path) -> None:
    """Measured on a real Makefile whose `help` target writes the escapes
    itself, which `CI=1` does nothing about. A phone renders them as litter."""
    result = running.run(r"printf '\033[36mgreen\033[0m line\n'", tmp_path)

    assert result.output == "green line"
    assert "\x1b" not in result.output


# --- /label ------------------------------------------------------------------


class FakeForge:
    """A forge that answers from memory, recording what it was asked to add."""

    name = "GitLab"

    def __init__(self, *, on_task=("backend",), defined=("andon", "rework", "backend")) -> None:
        self.on_task = tuple(on_task)
        self.defined = tuple(defined)
        self.added: list[tuple[int, str]] = []
        self.refuse: Exception | None = None

    async def task(self, number: int):
        from halyard.tasks.spec import Task

        if self.refuse:
            raise self.refuse
        return Task(number=number, title="RAG v4 PDF report", labels=self.on_task)

    async def labels(self) -> tuple[str, ...]:
        if self.refuse:
            raise self.refuse
        return self.defined

    async def add_label(self, number: int, label: str):
        from halyard.tasks.spec import Task

        if self.refuse:
            raise self.refuse
        self.added.append((number, label))
        return Task(number=number, title="RAG v4 PDF report", labels=(*self.on_task, label))


def on_a_task(channel: TelegramChannel, monkeypatch, forge: FakeForge, *, branch="320-thing"):
    """Put the project on a task-named branch with a forge behind it."""
    from halyard import tasks as tracker
    from halyard.channels.telegram import adapter as under_test

    monkeypatch.setattr(under_test.task_tracker, "current_branch", lambda path: branch)
    monkeypatch.setattr(
        under_test.task_tracker,
        "origin_of",
        lambda path: tracker.Origin(host="gitlab.com", path="a/b"),
    )
    monkeypatch.setattr(under_test.task_tracker, "build", lambda *a, **k: forge)
    channel._forge_tokens = {"gitlab": "glpat-x"}
    return forge


def label_pressed(name: str, *, user: str = APPROVER) -> dict:
    return {
        "id": "cb1",
        "from": {"id": int(user)},
        "data": cards.choice_data("label", name),
        "message": {"message_id": 5, "chat": {"id": CHAT}},
    }


async def test_label_names_the_task_and_offers_what_is_not_on_it(wired, monkeypatch) -> None:
    """A button for a label the task already has is a wasted tap."""
    channel, api, _ = wired
    on_a_task(channel, monkeypatch, FakeForge())

    await deliver(channel, typed("/label"))

    said = api.sent[-1]["text"]
    assert "#320" in said and "RAG v4 PDF report" in said
    assert "backend" in said  # said as already on it
    offered = {
        button["text"]
        for row in api.sent[-1]["reply_markup"]["inline_keyboard"]
        for button in row
        if button != cards.CANCEL
    }
    assert offered == {"andon", "rework"}


async def test_a_project_can_leave_labels_out_of_the_card(wired, monkeypatch) -> None:
    from dataclasses import replace as _replace

    channel, api, _ = wired
    on_a_task(channel, monkeypatch, FakeForge(defined=("andon", "halyard:proof", "rework")))
    found = channel._repositories["alpha-engine"]
    channel._repositories["alpha-engine"] = _replace(found, labels_exclude=("halyard:*",))

    await deliver(channel, typed("/label"))

    offered = {
        button["text"]
        for row in api.sent[-1]["reply_markup"]["inline_keyboard"]
        for button in row
        if button != cards.CANCEL
    }
    assert offered == {"andon", "rework"}


async def test_halyard_s_own_labels_are_never_offered(wired, monkeypatch) -> None:
    """An inspection's `halyard:proof` and an agent's `navigator:claude` are
    written by Halyard itself; nobody puts one on by hand."""
    from dataclasses import replace as _replace

    from halyard.core.events import Role
    from halyard.core.seats import Seat

    channel, api, _ = wired
    on_a_task(
        channel,
        monkeypatch,
        FakeForge(defined=("andon", "halyard:proof", "navigator:claude", "rework")),
    )
    found = channel._repositories["alpha-engine"]
    nav = Seat(label="nav", runtime="claude-code", project="alpha-engine", role=Role.NAVIGATOR)
    channel._repositories["alpha-engine"] = _replace(found, seats=[nav])

    await deliver(channel, typed("/label"))

    offered = {
        button["text"]
        for row in api.sent[-1]["reply_markup"]["inline_keyboard"]
        for button in row
        if button != cards.CANCEL
    }
    assert offered == {"andon", "rework"}


async def test_the_label_card_is_spent_once_a_label_is_chosen(wired, monkeypatch) -> None:
    channel, api, _ = wired
    on_a_task(channel, monkeypatch, FakeForge())

    await tap(channel, label_pressed("andon"))
    await finished(channel)

    [closed] = [edit for edit in api.edits if edit["message_id"] == 5]
    assert closed["text"] == "☑️ andon"


async def test_a_project_can_narrow_which_labels_are_offered(wired, monkeypatch) -> None:
    from dataclasses import replace as _replace

    channel, api, _ = wired
    on_a_task(channel, monkeypatch, FakeForge(defined=("andon", "rework", "wontfix", "duplicate")))
    found = channel._repositories["alpha-engine"]
    channel._repositories["alpha-engine"] = _replace(found, labels=("andon", "rework"))

    await deliver(channel, typed("/label"))

    offered = {
        button["text"]
        for row in api.sent[-1]["reply_markup"]["inline_keyboard"]
        for button in row
        if button != cards.CANCEL
    }
    assert offered == {"andon", "rework"}


async def test_pressing_a_label_adds_exactly_that_one(wired, monkeypatch) -> None:
    channel, api, _ = wired
    forge = on_a_task(channel, monkeypatch, FakeForge())

    await tap(channel, label_pressed("andon"))

    assert forge.added == [(320, "andon")]
    assert "andon" in api.sent[-1]["text"]
    assert "#320" in api.sent[-1]["text"]


async def test_somebody_else_pressing_a_label_adds_nothing(wired, monkeypatch) -> None:
    channel, _, _ = wired
    forge = on_a_task(channel, monkeypatch, FakeForge())

    await tap(channel, label_pressed("andon", user=INTRUDER))

    assert forge.added == []


async def test_a_branch_not_named_for_a_task_says_so(wired, monkeypatch) -> None:
    channel, api, _ = wired
    on_a_task(channel, monkeypatch, FakeForge(), branch="feat/runtime-isolation")

    await deliver(channel, typed("/label"))

    assert "not named for a task" in api.sent[-1]["text"]


async def test_a_task_with_every_label_already_on_it_says_so(wired, monkeypatch) -> None:
    channel, api, _ = wired
    on_a_task(channel, monkeypatch, FakeForge(on_task=("andon", "rework", "backend")))

    await deliver(channel, typed("/label"))

    assert "Nothing left to add" in api.sent[-1]["text"]
    assert api.sent[-1].get("reply_markup") is None


async def test_what_the_forge_refused_is_what_the_phone_is_told(wired, monkeypatch) -> None:
    from halyard.tasks.spec import ForgeError

    channel, api, _ = wired
    forge = FakeForge()
    forge.refuse = ForgeError("GitLab refused the token.")
    on_a_task(channel, monkeypatch, forge)

    await deliver(channel, typed("/label"))

    assert "refused the token" in api.sent[-1]["text"]


async def test_no_token_configured_says_which_problem_that_is(wired, monkeypatch) -> None:
    from halyard import tasks as tracker
    from halyard.channels.telegram import adapter as under_test

    channel, api, _ = wired
    monkeypatch.setattr(under_test.task_tracker, "current_branch", lambda path: "320-thing")
    monkeypatch.setattr(
        under_test.task_tracker,
        "origin_of",
        lambda path: tracker.Origin(host="gitlab.com", path="a/b"),
    )
    channel._forge_tokens = {}

    await deliver(channel, typed("/label"))

    assert "No GitLab token for gitlab.com: set HALYARD_GITLAB_TOKEN" in api.sent[-1]["text"]


async def test_a_gitlab_token_is_not_used_for_a_github_project(wired, monkeypatch) -> None:
    """Each forge's token for its own forge alone: one machine can label a
    GitHub project and a GitLab one, and neither token reaches the other."""
    from halyard import tasks as tracker
    from halyard.channels.telegram import adapter as under_test

    channel, api, _ = wired
    monkeypatch.setattr(under_test.task_tracker, "current_branch", lambda path: "320-thing")
    monkeypatch.setattr(
        under_test.task_tracker,
        "origin_of",
        lambda path: tracker.Origin(host="github.com", path="a/b"),
    )
    channel._forge_tokens = {"gitlab": "glpat-x"}

    await deliver(channel, typed("/label"))

    assert "No GitHub token for github.com: set HALYARD_GITHUB_TOKEN" in api.sent[-1]["text"]


# --- /doctor -----------------------------------------------------------------


async def test_doctor_brings_the_same_check_to_the_phone(wired, monkeypatch) -> None:
    """Somebody was told to "check doctor" while away from the machine and
    could not. A check nobody can reach is a check nobody runs."""
    channel, api, _ = wired

    def clean() -> int:
        print("ok    everything is fine")
        print("ok    and the columns line up")
        return 0

    monkeypatch.setattr("halyard.doctor.run", clean)
    await deliver(channel, typed("/doctor"))

    assert "Nothing wrong here" in api.sent[-2]["text"]
    assert "the columns line up" in api.sent[-1]["text"]


async def test_doctor_says_how_many_problems_there_are(wired, monkeypatch) -> None:
    channel, api, _ = wired

    def unhappy() -> int:
        print("FAIL  two things")
        return 2

    monkeypatch.setattr("halyard.doctor.run", unhappy)
    await deliver(channel, typed("/doctor"))

    assert "2 problems" in api.sent[-2]["text"]


async def test_a_check_that_itself_fails_says_so(wired, monkeypatch) -> None:
    """Rather than an empty message, which reads as everything being fine."""
    channel, api, _ = wired

    def explode() -> int:
        raise RuntimeError("no")

    monkeypatch.setattr("halyard.doctor.run", explode)
    await deliver(channel, typed("/doctor"))

    assert "check itself failed" in api.sent[-1]["text"]


async def test_the_output_is_escaped_so_telegram_does_not_refuse_it(wired, monkeypatch) -> None:
    """`doctor` prints paths and command lines, and one `<` in the wrong place
    makes Telegram reject the whole message."""
    channel, api, _ = wired

    def angular() -> int:
        print("ok    reads <halyard.yaml> & friends")
        return 0

    monkeypatch.setattr("halyard.doctor.run", angular)
    await deliver(channel, typed("/doctor"))

    assert "&lt;halyard.yaml&gt;" in api.sent[-1]["text"]
    assert "&amp;" in api.sent[-1]["text"]


# --- what the log says when a command fails ----------------------------------


def test_a_failed_command_is_logged_with_where_it_ran(tmp_path, caplog) -> None:
    """A phone gets the tail of the output and nothing else. Which project it
    was, how long it took and what the exit code was belong in the log, where
    somebody diagnosing it afterwards is looking."""
    import logging

    from halyard.commands import running

    with caplog.at_level(logging.WARNING, logger="halyard.commands.running"):
        running.run("exit 3", tmp_path)

    assert any("exit 3" in r.getMessage() for r in caplog.records)
    assert any(str(tmp_path) in r.getMessage() for r in caplog.records)


def test_a_shell_that_cannot_find_the_program_gets_the_path(tmp_path, caplog) -> None:
    """By exit code, not by wording. Every shell phrases this differently —
    zsh puts the colon after "not found", dash puts it before — and the first
    version of this check was written from macOS and logged nothing on Linux.
    127 is POSIX and says the same thing everywhere.
    """
    import logging

    from halyard.commands import running

    with caplog.at_level(logging.WARNING, logger="halyard.commands.running"):
        result = running.run("halyard-no-such-tool-anywhere", tmp_path)

    assert result.ok is False
    said = "\n".join(r.getMessage() for r in caplog.records)
    assert "PATH this ran with" in said


def test_the_make_shaped_failure_gets_the_path_too(tmp_path, caplog) -> None:
    """The one that cost an evening, and the one the exit code does not catch:
    `make` finds the missing tool itself, says so, and exits 2 of its own
    accord. The output is written out here rather than run through a real make,
    so this asserts the behaviour and not whether the CI image has one.
    """
    import logging

    from halyard.commands import running

    with caplog.at_level(logging.WARNING, logger="halyard.commands.running"):
        running.run("echo 'make: uv: No such file or directory' && exit 2", tmp_path)

    said = "\n".join(r.getMessage() for r in caplog.records)
    assert "PATH this ran with" in said


def test_a_command_that_merely_fails_does_not_get_the_path(tmp_path, caplog) -> None:
    """A failing test suite is not an environment problem, and a PATH printed
    after every red build is noise that teaches people to skip the line."""
    import logging

    from halyard.commands import running

    with caplog.at_level(logging.WARNING, logger="halyard.commands.running"):
        running.run("echo 'assertion failed' && exit 1", tmp_path)

    said = "\n".join(r.getMessage() for r in caplog.records)
    assert "PATH this ran with" not in said


# --- a list of commands, and a value somebody types -----------------------------


def listing(channel: TelegramChannel, lists: dict, **commands: str) -> None:
    """Commands, and lists of them, as `halyard.yaml` would write them."""
    from dataclasses import replace

    found = channel._repositories["alpha-engine"]
    channel._repositories["alpha-engine"] = replace(
        found, commands=commands, command_lists={name: tuple(o) for name, o in lists.items()}
    )


async def ran_to_the_end(channel: TelegramChannel, update: dict) -> None:
    await deliver(channel, update)
    await finished(channel)
    await settled(channel)


async def test_a_list_is_offered_with_the_commands(wired) -> None:
    channel, api, _ = wired
    listing(channel, {"next-task": ["cleanup"]}, cleanup="echo tidy")

    await deliver(channel, typed("/command"))

    names = [key["text"] for row in api.sent[-1]["reply_markup"]["inline_keyboard"] for key in row]
    assert "cleanup" in names and "next-task" in names


async def test_a_list_runs_its_commands_in_order(wired) -> None:
    channel, api, place = wired
    listing(
        channel,
        {"both": ["first", "second"]},
        first="echo one >> ran.txt",
        second="echo two >> ran.txt",
    )

    await ran_to_the_end(channel, typed("/command both"))

    assert (place / "ran.txt").read_text() == "one\ntwo\n"
    assert "Running <b>both</b>: first then second" in api.sent[0]["text"]


async def test_a_list_stops_at_the_first_command_that_fails(wired) -> None:
    """The project is left where the failure left it, and the chat says what
    did not run."""
    channel, api, place = wired
    listing(channel, {"both": ["first", "second"]}, first="exit 3", second="echo two >> ran.txt")

    await ran_to_the_end(channel, typed("/command both"))

    assert not (place / "ran.txt").exists()
    assert "stopped at <b>first</b>, so second did not run" in api.sent[-1]["text"]


async def test_a_value_is_asked_for_before_anything_runs(wired) -> None:
    """So a list never stops half way to wait for an answer."""
    channel, api, place = wired
    listing(
        channel,
        {"next-task": ["cleanup", "pull-branch"]},
        cleanup="echo tidy >> ran.txt",
        **{"pull-branch": "echo {input.task} > task.txt"},
    )

    await deliver(channel, typed("/command next-task"))

    assert "<b>next-task</b> takes <b>task</b>" in api.sent[-1]["text"]
    assert not (place / "ran.txt").exists()

    await ran_to_the_end(channel, typed("369"))

    assert (place / "ran.txt").read_text() == "tidy\n"
    assert (place / "task.txt").read_text() == "369\n"


async def test_a_value_can_follow_the_name(wired) -> None:
    channel, _, place = wired
    listing(channel, {}, pull="echo {input.task} > task.txt")

    await ran_to_the_end(channel, typed("/command pull 42"))

    assert (place / "task.txt").read_text() == "42\n"


async def test_a_typed_value_is_one_word_to_the_shell(wired) -> None:
    """Whatever it holds, it cannot become a second command."""
    channel, _, place = wired
    listing(channel, {}, pull="echo {input.task} > task.txt")

    await ran_to_the_end(channel, typed("/command pull 7; touch hacked"))

    assert (place / "task.txt").read_text() == "7; touch hacked\n"
    assert not (place / "hacked").exists()


async def test_a_command_that_takes_nothing_says_so_when_given_something(wired) -> None:
    channel, api, place = wired
    listing(channel, {}, cleanup="echo tidy >> ran.txt")

    await ran_to_the_end(channel, typed("/command cleanup --force"))

    assert "takes nothing after its name" in api.sent[-1]["text"]
    assert not (place / "ran.txt").exists()


async def test_another_command_drops_the_question(wired) -> None:
    """Its answer cannot land on something else."""
    channel, _, place = wired
    listing(channel, {}, pull="echo {input.task} > task.txt", cleanup="echo tidy")

    await deliver(channel, typed("/command pull"))
    await ran_to_the_end(channel, typed("/command cleanup"))

    assert channel._inputs == {}
    assert not (place / "task.txt").exists()


async def test_an_answer_after_the_moment_has_passed_is_not_taken(wired) -> None:
    from datetime import UTC, datetime

    channel, _, place = wired
    listing(channel, {}, pull="echo {input.task} > task.txt")
    now = datetime(2026, 9, 17, 10, 0, tzinfo=UTC)
    channel._clock = lambda: now

    await deliver(channel, typed("/command pull"))
    now = now + timedelta(minutes=10)
    await channel._answer_input(CHAT, None, "369")
    await settled(channel)

    assert not (place / "task.txt").exists()


# --- looked in on from the desk ---------------------------------------------


async def test_a_command_can_be_looked_in_on_while_it_runs(wired) -> None:
    channel, _, place = wired
    secret = "glpat-" + "a1B2" * 6
    teach(channel, e2e=f"printf 'using {secret}\\n...'; until [ -e done ]; do sleep 0.05; done")

    await channel._handle_message(typed("/command e2e"))
    for _ in range(400):
        await asyncio.sleep(0.02)
        if (seen := channel.commands_seen()) and len(seen[0]["output"]) == 2:
            break

    [going] = channel.commands_seen()
    assert (going["project"], going["command"], going["ended"]) == ("alpha-engine", "e2e", None)
    assert going["output"][1] == "..."
    assert secret not in str(going)
    assert going["limit"] == running.DEFAULT_TIMEOUT
    assert going["seconds"] >= going["quiet"] >= 0

    (place / "done").touch()
    await finished(channel)
    [over] = channel.commands_seen()
    assert over["ended"] == "passed"
    assert over["seconds"] == channel.commands_seen()[0]["seconds"], "its time has stopped"


async def test_the_next_command_takes_the_last_one_s_place(wired) -> None:
    channel, _, _ = wired
    teach(channel, first="exit 3", second="true")

    for name, ended in (("first", "failed"), ("second", "passed")):
        await channel._handle_message(typed(f"/command {name}"))
        await finished(channel)
        [seen] = channel.commands_seen()
        assert (seen["command"], seen["ended"]) == (name, ended)
