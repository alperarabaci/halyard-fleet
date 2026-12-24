"""The Codex runtime adapter.

Everything asserted here comes from a measurement recorded in
`docs/codex-adapter-findings.md` or in the follow-up runs noted in the module
docstrings. Where Codex differs from Claude Code the difference is the point of
the test, because those are the places a shared protocol quietly gets one of
its runtimes wrong.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from halyard.agents import codex
from halyard.agents.base import SessionRef
from halyard.agents.codex import CodexRunner, find_session, list_named_sessions, name_clash
from halyard.agents.codex.runner import held_by_another


def codex_home(root: Path, *, sessions: list[dict], rollouts: dict[str, dict]) -> Path:
    """A fake ~/.codex with the two files this adapter reads."""
    (root / "sessions" / "2026" / "07" / "22").mkdir(parents=True)
    index = root / "session_index.jsonl"
    index.write_text("".join(json.dumps(entry) + "\n" for entry in sessions))
    for session_id, context in rollouts.items():
        day = root / "sessions" / "2026" / "07" / "22"
        path = day / f"rollout-2026-07-22T10-00-00-{session_id}.jsonl"
        path.write_text(
            json.dumps({"type": "session_meta", "payload": {"cwd": context.get("cwd", "")}})
            + "\n"
            + json.dumps({"type": "turn_context", "payload": context})
            + "\n"
        )
    return root


# --- finding a session ------------------------------------------------------


def a_suffixed_rollout(root: Path, session_id: str, context: dict, *, at: int) -> Path:
    """A rollout the Desktop app moved a thread on to, written at `at`."""
    import os

    day = root / "sessions" / "2026" / "10" / "13"
    day.mkdir(parents=True, exist_ok=True)
    path = day / f"rollout-2026-10-13T10-00-0{at % 10}-{session_id}_01a1{at:04d}.jsonl"
    path.write_text(json.dumps({"type": "turn_context", "payload": context}) + "\n")
    os.utime(path, (1_000_000 + at, 1_000_000 + at))
    return path


def test_a_thread_with_only_moved_on_rollouts_is_still_found_where_it_runs(
    tmp_path: Path,
) -> None:
    """Looked up by the plain name only, such a thread had no directory, and
    every message to it was refused with nothing printed to say why."""
    root = codex_home(
        tmp_path,
        sessions=[{"id": "abc", "thread_name": "driver", "updated_at": "2026-10-13T10:00:00Z"}],
        rollouts={},
    )
    a_suffixed_rollout(root, "abc", {"cwd": "/repo", "model": "gpt-6-sol"}, at=1)

    ref = find_session("driver", root=root)

    assert ref is not None
    assert (ref.cwd, ref.model) == ("/repo", "gpt-6-sol")


def test_the_rollout_being_written_says_the_model_not_the_first_one(tmp_path: Path) -> None:
    root = codex_home(
        tmp_path,
        sessions=[{"id": "abc", "thread_name": "driver", "updated_at": "2026-10-13T10:00:00Z"}],
        rollouts={"abc": {"cwd": "/repo", "model": "gpt-5.2"}},
    )
    import os

    [first] = (root / "sessions").glob("*/*/*/rollout-*-abc.jsonl")
    os.utime(first, (1_000_000, 1_000_000))
    a_suffixed_rollout(root, "abc", {"cwd": "/repo", "model": "gpt-6-sol"}, at=2)
    a_suffixed_rollout(root, "abc", {"cwd": "/repo", "model": "gpt-6.1-sol"}, at=9)

    assert find_session("driver", root=root).model == "gpt-6.1-sol"


def test_the_name_comes_from_the_index_and_the_rest_from_the_transcript(tmp_path: Path) -> None:
    """Codex splits what Claude Code keeps together.

    Nothing in a rollout carries the thread name, so a transcript alone cannot
    say what a session is called; and the index carries no directory, so the
    index alone cannot say where it runs. Both files or nothing.
    """
    root = codex_home(
        tmp_path,
        sessions=[{"id": "abc", "thread_name": "driver", "updated_at": "2026-07-22T10:00:00Z"}],
        rollouts={"abc": {"cwd": "/repo", "model": "gpt-5.6-sol", "effort": "high"}},
    )

    ref = find_session("driver", root=root)

    assert ref is not None
    assert (ref.session_id, ref.cwd) == ("abc", "/repo")
    assert (ref.model, ref.effort) == ("gpt-5.6-sol", "high")


def test_a_raw_session_id_also_resolves(tmp_path: Path) -> None:
    """`codex exec resume` takes either, so refusing an id here would be ours."""
    root = codex_home(
        tmp_path,
        sessions=[{"id": "abc", "thread_name": "driver"}],
        rollouts={"abc": {"cwd": "/repo"}},
    )

    assert find_session("abc", root=root) is not None


def test_a_renamed_session_resolves_to_its_latest_name(tmp_path: Path) -> None:
    """The index is append-only, so an old line still names an old name."""
    root = codex_home(
        tmp_path,
        sessions=[
            {"id": "abc", "thread_name": "old", "updated_at": "2026-07-22T09:00:00Z"},
            {"id": "abc", "thread_name": "new", "updated_at": "2026-07-22T11:00:00Z"},
        ],
        rollouts={"abc": {"cwd": "/repo"}},
    )

    assert find_session("new", root=root) is not None
    assert find_session("old", root=root) is None, "an old name is nobody's"
    assert [ref.name for ref in list_named_sessions(root=root)] == ["new"]


def a_rollout(root: Path, session_id: str, *, forked_from: str | None = None) -> None:
    """A thread's rollout as Codex Desktop starts one, forked from another if said."""
    day = root / "sessions" / "2026" / "11" / "05"
    day.mkdir(parents=True, exist_ok=True)
    meta = {"id": session_id, "cwd": "/repo"}
    if forked_from:
        meta["forked_from_id"] = forked_from
    (day / f"rollout-2026-11-05T17-43-56-{session_id}.jsonl").write_text(
        json.dumps({"type": "session_meta", "payload": meta}) + "\n"
    )


def test_a_fork_renamed_after_it_was_made_leaves_the_name_to_its_thread(tmp_path: Path) -> None:
    """Read line by line, a thread renamed `… (2)` kept the name it had
    before as well — and took the agent's messages with it."""
    root = codex_home(
        tmp_path,
        sessions=[
            {"id": "main", "thread_name": "xnav", "updated_at": "2026-10-25T12:00:00Z"},
            {"id": "fork", "thread_name": "xnav", "updated_at": "2026-11-04T12:00:00Z"},
            {"id": "fork", "thread_name": "xnav (2)", "updated_at": "2026-11-04T12:00:01Z"},
        ],
        rollouts={"main": {"cwd": "/repo"}, "fork": {"cwd": "/repo"}},
    )

    assert find_session("xnav", root=root).session_id == "main"
    assert find_session("xnav (2)", root=root).session_id == "fork"
    assert name_clash("xnav", root=root) is None


MAIN = "01a1747a-3273-7c52-b86c-0c3ee981c903"
SIDE = "01a1ac2a-9bfe-77e2-ba0c-c19b3e1c107e"


def test_two_threads_with_one_name_are_neither(tmp_path: Path) -> None:
    """Measured: a side chat took its thread's name, with no ` (2)`, and the
    newest-wins lookup sent a workflow step into it. Nothing is guessed
    between the two, and what tells them apart is said."""
    root = codex_home(
        tmp_path,
        sessions=[
            {"id": MAIN, "thread_name": "xnav", "updated_at": "2026-10-25T12:00:00Z"},
            {"id": SIDE, "thread_name": "xnav", "updated_at": "2026-11-05T12:00:00Z"},
        ],
        rollouts={MAIN: {"cwd": "/repo"}},
    )
    a_rollout(root, SIDE, forked_from=MAIN)

    assert find_session("xnav", root=root) is None
    said = name_clash("xnav", root=root)
    assert said is not None
    assert said.startswith("2 Codex threads are named xnav: 01a1747a, named Oct 25 ")
    assert "; 01a1ac2a, named Nov 5 " in said
    assert said.endswith(", a fork of 01a1747a")


def test_a_thread_whose_transcript_is_gone_holds_no_name(tmp_path: Path) -> None:
    """Deleted or archived, the index can still name it, and nothing can be
    sent to it — so it takes the name from nobody."""
    root = codex_home(
        tmp_path,
        sessions=[{"id": "gone", "thread_name": "xnav"}, {"id": "here", "thread_name": "xnav"}],
        rollouts={"here": {"cwd": "/repo"}},
    )

    assert find_session("xnav", root=root).session_id == "here"
    assert name_clash("xnav", root=root) is None


def test_threads_opened_a_minute_apart_are_told_apart(tmp_path: Path) -> None:
    """The ids are UUIDv7, which begin with the time they were made."""
    first, second = "01a1ac2a-9bfe-77e2-ba0c-c19b3e1c107e", "01a1ac2a-a011-7000-8000-000000000000"
    root = codex_home(
        tmp_path,
        sessions=[{"id": first, "thread_name": "xnav"}, {"id": second, "thread_name": "xnav"}],
        rollouts={first: {"cwd": "/repo"}, second: {"cwd": "/repo"}},
    )

    assert name_clash("xnav", root=root) == "2 Codex threads are named xnav: 01a1ac2a-9; 01a1ac2a-a"


def test_the_runner_says_why_a_name_finds_no_session(tmp_path: Path, monkeypatch) -> None:
    from halyard.agents.codex import runner as codex_runner

    monkeypatch.setattr(codex_runner, "name_clash", lambda name: f"two named {name}")

    assert CodexRunner().name_clash("xnav") == "two named xnav"


def test_the_newest_turn_wins_over_the_first(tmp_path: Path) -> None:
    """A long conversation's model is the one it is on now, not the one it opened with.

    Which is the whole point of showing it: in a navigator/driver pair the two
    are deliberately different, and the stale answer looks just as plausible.
    """
    root = tmp_path
    (root / "sessions" / "2026" / "07" / "22").mkdir(parents=True)
    (root / "session_index.jsonl").write_text(
        json.dumps({"id": "abc", "thread_name": "seat"}) + "\n"
    )
    (root / "sessions" / "2026" / "07" / "22" / "rollout-2026-07-22T10-00-00-abc.jsonl").write_text(
        json.dumps({"type": "session_meta", "payload": {"cwd": "/repo", "model": "gpt-5.2"}})
        + "\n"
        + json.dumps({"type": "turn_context", "payload": {"cwd": "/repo", "model": "gpt-5.6-sol"}})
        + "\n"
    )

    assert find_session("seat", root=root).model == "gpt-5.6-sol"


def test_context_is_found_beyond_a_fixed_size_tail(tmp_path: Path) -> None:
    """Tool output after a context can be much larger than a tail window.

    The production failure was a 283 MB task with 350 records after the newest
    context. The rollout existed and recorded the right directory, but the
    resolver looked at only its final 256 KiB and reported `cwd=None`.
    """
    root = codex_home(
        tmp_path,
        sessions=[{"id": "abc", "thread_name": "driver"}],
        rollouts={
            "abc": {
                "cwd": "/the/session/repo",
                "model": "gpt-5.6-terra",
                "effort": "medium",
            }
        },
    )
    rollout = next((root / "sessions").glob("*/*/*/rollout-*-abc.jsonl"))
    with rollout.open("a", encoding="utf-8") as handle:
        for index in range(400):
            handle.write(
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {"index": index, "output": "x" * 2048},
                    }
                )
                + "\n"
            )

    ref = find_session("driver", root=root)

    assert ref is not None
    assert (ref.cwd, ref.model, ref.effort) == (
        "/the/session/repo",
        "gpt-5.6-terra",
        "medium",
    )


def test_an_unknown_name_is_none_rather_than_a_guess(tmp_path: Path) -> None:
    root = codex_home(tmp_path, sessions=[{"id": "abc", "thread_name": "driver"}], rollouts={})

    assert find_session("navigator", root=root) is None


# --- what can be chosen -----------------------------------------------------


def runner_with_catalog(**kwargs) -> CodexRunner:
    made = CodexRunner(**kwargs)
    # Real, for the same reason: this used to name a Homebrew path that
    # exists on one developer's Mac and on no CI runner.
    made._configured = "/bin/sh"
    made._catalog = {
        "gpt-5.6-sol": ("low", "medium", "high", "xhigh", "max", "ultra"),
        "gpt-5.5": ("low", "medium", "high", "xhigh"),
    }
    return made


def test_effort_is_reported_for_the_model_the_session_is_on() -> None:
    """The reason `options()` grew a session argument.

    Measured from the CLI's own catalog: `ultra` exists on gpt-5.6-sol and not
    on gpt-5.5. One list for both would offer a level the model then refuses,
    in the one place somebody looks in order not to be refused.
    """
    runner = runner_with_catalog()
    runner.set_model("s1", "gpt-5.6-sol")
    runner.set_model("s2", "gpt-5.5")

    assert "ultra" in runner.options("s1")["effort"][0]
    assert "ultra" not in runner.options("s2")["effort"][0]


def test_models_are_offered_but_not_enforced() -> None:
    """Same rule as everywhere: the catalog is a hint, the CLI is the authority."""
    runner = runner_with_catalog()

    values, enforced = runner.options("s1")["model"]

    assert "gpt-5.6-sol" in values
    assert enforced is False


def test_effort_is_enforced() -> None:
    assert runner_with_catalog().options("s1")["effort"][1] is True


def test_an_unknown_model_falls_back_to_every_level_rather_than_none() -> None:
    """Refusing everything would be worse than offering one the model rejects
    with a message of its own."""
    runner = runner_with_catalog()
    runner.set_model("s1", "gpt-6-unreleased")

    assert set(runner.options("s1")["effort"][0]) >= {"low", "ultra"}


# --- sending ----------------------------------------------------------------


class FakeProcess:
    returncode = 0

    async def communicate(self) -> tuple[bytes, bytes]:
        return b"", b""


def spying(monkeypatch) -> list[dict]:
    calls: list[dict] = []

    async def fake_exec(*arguments, **kwargs):
        calls.append({"argv": list(arguments), "cwd": kwargs.get("cwd")})
        return FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    return calls


async def test_a_message_resumes_the_session_by_id(monkeypatch) -> None:
    calls = spying(monkeypatch)

    await runner_with_catalog().send("abc", "carry on", cwd="/repo")

    argv = calls[0]["argv"]
    assert argv[1:3] == ["exec", "resume"]
    assert argv[-2:] == ["abc", "carry on"]


async def test_effort_travels_as_a_config_override(monkeypatch) -> None:
    """There is no --effort flag. It is a TOML config value, quotes included."""
    calls = spying(monkeypatch)
    runner = runner_with_catalog()
    runner.set_effort("abc", "xhigh")

    await runner.send("abc", "carry on", cwd="/repo")

    argv = calls[0]["argv"]
    assert "-c" in argv
    assert 'model_reasoning_effort="xhigh"' in argv


async def test_the_session_runs_in_its_own_directory(monkeypatch, tmp_path: Path) -> None:
    """A gate question, not a tidiness one.

    Resume finds a session from anywhere, so nothing fails if the directory is
    wrong. But Codex resolves project hooks from the CLI process's working
    directory, so a session resumed from elsewhere runs under a different
    project's gate — or under none — and looks completely normal doing it.
    """
    calls = spying(monkeypatch)
    root = codex_home(
        tmp_path,
        sessions=[{"id": "abc", "thread_name": "driver"}],
        rollouts={"abc": {"cwd": "/the/session/repo"}},
    )
    monkeypatch.setattr(
        "halyard.agents.codex.runner.find_session",
        lambda name: find_session(name, root=root),
    )

    await runner_with_catalog().send("abc", "carry on")

    assert calls[0]["cwd"] == "/the/session/repo"


async def test_a_session_with_no_recorded_directory_is_refused(monkeypatch) -> None:
    """Better to deliver nothing than to deliver it past the wrong gate."""
    calls = spying(monkeypatch)
    monkeypatch.setattr("halyard.agents.codex.runner.find_session", lambda name: None)
    runner = runner_with_catalog()

    assert await runner.send("abc", "carry on") is False
    assert calls == []
    # Said, so the phone is told why: nothing was printed by anything.
    assert "no working directory was found" in (runner.last_error("abc") or "")


async def test_a_message_s_turn_says_when_it_started(monkeypatch) -> None:
    calls = spying(monkeypatch)
    told: list[str] = []

    assert (
        await runner_with_catalog().send("abc", "carry on", cwd="/repo", started=told.append)
        is True
    )

    assert len(calls) == 1
    assert told == ["abc"]


async def test_two_messages_to_one_session_are_serialised(monkeypatch) -> None:
    """One measured pair of overlapping resumes survived. One trial is not a
    guarantee, the equivalent on Claude Code forks silently, and the cost of
    being wrong in this direction is a queue rather than a lost turn."""
    started = asyncio.Event()
    release = asyncio.Event()
    inside = 0
    most_at_once = 0

    async def fake_exec(*arguments, **kwargs):
        nonlocal inside, most_at_once
        inside += 1
        most_at_once = max(most_at_once, inside)
        started.set()
        await release.wait()
        inside -= 1
        return FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    runner = runner_with_catalog()

    first = asyncio.create_task(runner.send("abc", "one", cwd="/repo"))
    await started.wait()
    second = asyncio.create_task(runner.send("abc", "two", cwd="/repo"))
    # Give the second every chance to slip in beside the first.
    for _ in range(5):
        await asyncio.sleep(0)
    release.set()
    await asyncio.gather(first, second)

    assert most_at_once == 1


# --- whether this CLI can run the model the session is on ---------------------
#
# Measured across an upgrade, from a failure that cost a turn to discover. A
# session on `gpt-6-astra`, a machine whose CLI was 0.145.0, and every message
# sent from the phone refused at once with "requires a newer version of Codex" —
# while the same session went on working at the desk and went on asking for
# approvals, so neither end looked broken. `debug models --bundled` had the
# answer the whole time.
#
# None of this reaches `doctor`. It is a `check_session` on the runtime's own
# spec, which doctor renders without knowing whose it is —
# `test_runtime_isolation` fails the build if that ever stops being true.


def session_on(model: str | None) -> SessionRef:
    return SessionRef(session_id="s-1", name="a-seat", cwd="/repo", model=model)


def checked(monkeypatch, ref: SessionRef, *, known, binary="/opt/homebrew/bin/codex"):
    monkeypatch.setattr(codex, "read_catalog", lambda _binary: known)
    monkeypatch.setattr(codex, "find_codex_binary", lambda *_a, **_k: binary)
    return codex.RUNTIME.check_session(ref=ref)


CATALOG = {"gpt-5.6-terra": ("low", "high"), "gpt-5.5": ("low", "high")}


def test_a_model_this_cli_cannot_run_is_a_failure(monkeypatch) -> None:
    said = checked(monkeypatch, session_on("gpt-6-astra"), known=CATALOG)

    assert any(level == "fail" for level, _ in said)
    assert any("gpt-6-astra" in text for _, text in said)
    assert any("gpt-5.6-terra" in text for _, text in said), "say what it can run"


def test_a_model_this_cli_knows_is_not_reported(monkeypatch) -> None:
    assert checked(monkeypatch, session_on("gpt-5.6-terra"), known=CATALOG) == []


def test_a_catalog_that_could_not_be_read_asserts_nothing(monkeypatch) -> None:
    """The guard. `None` means the question could not be asked, and the
    built-in fallback list is months old by construction — reporting against it
    would send somebody to upgrade a CLI that is perfectly current."""
    assert checked(monkeypatch, session_on("gpt-6-astra"), known=None) == []


def test_a_session_recording_no_model_is_not_reported(monkeypatch) -> None:
    assert checked(monkeypatch, session_on(None), known=CATALOG) == []


def test_a_session_with_no_directory_found_is_a_failure(monkeypatch) -> None:
    """Every message to it is refused, and doctor said nothing."""
    nowhere = SessionRef(session_id="s-1", name="a-seat", cwd=None, model="gpt-5.6-terra")

    said = checked(monkeypatch, nowhere, known=CATALOG)

    assert said == [("fail", "no working directory found for a-seat in its rollout under ~/.codex")]


def test_a_homebrew_install_is_told_which_command_upgrades_it(monkeypatch) -> None:
    """The version lives in the resolved path, so brew is the only thing that
    can move it — and a command somebody can paste beats a suggestion."""
    said = checked(
        monkeypatch,
        session_on("gpt-6-astra"),
        known=CATALOG,
        binary="/opt/homebrew/Caskroom/codex/0.145.0/codex-aarch64-apple-darwin",
    )

    assert any("brew upgrade --cask codex" in text for _, text in said)


def test_an_install_of_unknown_provenance_is_not_given_a_command_to_paste(monkeypatch) -> None:
    """A wrong command is worse than a sentence: it fails, and it looks like
    the fix did not work rather than like the wrong fix."""
    said = checked(
        monkeypatch, session_on("gpt-6-astra"), known=CATALOG, binary="/usr/local/bin/codex"
    )

    assert not any("brew" in text for _, text in said)
    assert any("upgrade the codex CLI" in text for _, text in said)


# --- a thread somebody else is writing ----------------------------------------
#
# Codex 0.153 made a thread single-writer. The holder is normally the ChatGPT
# app's `app-server`, and it holds the lock while the thread is merely *open* —
# measured with `lsof` on two machines, against a session sitting idle. So the
# arrangement this project exists for is the one `exec resume` stopped being
# able to reach:
#
#     20:05:46  Message from tg:… → this chat's own seat
#     20:05:47  failed (exit 1): thread … already has an active writer
#
# `codex queue` goes in by another door, and was measured going in while that
# same lock was held: exit 0, and the session picked the message up on its own
# and answered into Telegram a minute later.

CONFLICT = (
    b"ERROR codex_core::session: Failed to create session: thread-store conflict: "
    b"thread abc already has an active writer\n"
    b"Error: thread/resume: thread/resume failed: thread abc already has an "
    b"active writer (code -32600)"
)


class Refusing(FakeProcess):
    """One `exec resume` that fails the way a held thread fails."""

    returncode = 1

    async def communicate(self) -> tuple[bytes, bytes]:
        return b"", CONFLICT


class Unauthenticated(FakeProcess):
    returncode = 1

    async def communicate(self) -> tuple[bytes, bytes]:
        return b"", b"Not logged in \xc2\xb7 Please run /login"


def answering(monkeypatch, *processes: FakeProcess) -> list[list[str]]:
    """Hand out `processes` in order, recording each command line."""
    waiting = list(processes)
    seen: list[list[str]] = []

    async def fake_exec(*arguments, **_kwargs):
        seen.append(list(arguments))
        return waiting.pop(0) if waiting else FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    return seen


async def test_a_thread_open_elsewhere_is_reached_by_queueing(monkeypatch) -> None:
    seen = answering(monkeypatch, Refusing(), FakeProcess())

    assert await runner_with_catalog().send("abc", "carry on", cwd="/repo") is True
    assert len(seen) == 2
    assert seen[1][1:] == ["queue", "--thread", "abc", "--message", "carry on"]


async def test_a_thread_open_elsewhere_is_logged_as_queued_not_as_lost(monkeypatch, caplog) -> None:
    """Measured on alpha-engine#361: three reviews that each got an answer
    within two minutes read, in the log, as three that never reached the
    reviewer — an ERROR line for the refusal, and the queueing below it."""
    answering(monkeypatch, Refusing(), FakeProcess())

    with caplog.at_level("DEBUG"):
        assert await runner_with_catalog().send("abc", "carry on", cwd="/repo") is True

    assert not [record for record in caplog.records if record.levelname == "ERROR"]
    assert any(
        "queueing" in record.getMessage() for record in caplog.records if record.levelname == "INFO"
    )


async def test_a_failure_of_any_other_kind_is_not_queued(monkeypatch) -> None:
    """The guard that makes the fallback safe. A message queued for a session
    that cannot log in is a delivery reported and never made — which is the
    failure this whole path exists to stop, arriving from the other side."""
    seen = answering(monkeypatch, Unauthenticated())

    assert await runner_with_catalog().send("abc", "carry on", cwd="/repo") is False
    assert len(seen) == 1, "nothing should have been queued"


async def test_a_resume_that_works_is_never_queued(monkeypatch) -> None:
    """Running the turn ourselves is the better path and stays the first one:
    it is the one where the model is ours to choose and the end is ours to
    report."""
    seen = answering(monkeypatch, FakeProcess())

    assert await runner_with_catalog().send("abc", "carry on", cwd="/repo") is True
    assert len(seen) == 1
    assert "queue" not in seen[0]


async def test_a_queued_message_carries_no_model(monkeypatch) -> None:
    """It runs on the thread's own model inside the application. Codex 0.164's
    queue call has no field for one, and Codex past 0.164 refuses
    `codex queue --model` outright."""
    seen = answering(monkeypatch, Refusing(), FakeProcess())
    runner = runner_with_catalog()
    runner.set_model("abc", "gpt-5.6-sol")

    await runner.send("abc", "carry on", cwd="/repo")

    assert "--model" in seen[0] and "gpt-5.6-sol" in seen[0], "the turn of its own still does"
    assert seen[1][1:] == ["queue", "--thread", "abc", "--message", "carry on"]


async def test_the_phrase_that_means_someone_else_holds_it() -> None:
    """Matched on what the CLI says rather than on the exit code, which every
    other failure shares."""
    assert held_by_another(CONFLICT.decode())
    assert not held_by_another("Not logged in")
    assert not held_by_another(None)


# --- a turn of Halyard's own ----------------------------------------------------


class _Lines:
    """A process's stdout, one JSON event to a line."""

    def __init__(self, events: list[dict]) -> None:
        self._lines = [json.dumps(event).encode() + b"\n" for event in events]

    def __aiter__(self):
        return self

    async def __anext__(self) -> bytes:
        if not self._lines:
            raise StopAsyncIteration
        return self._lines.pop(0)


class _Quiet:
    async def read(self) -> bytes:
        return b""


class _Exec:
    """`codex exec --json` as it answered when this was measured, on 0.153.4."""

    pid = 4242

    def __init__(self, events: list[dict]) -> None:
        self.stdout = _Lines(events)
        self.stderr = _Quiet()
        self.returncode = 0

    async def wait(self) -> int:
        return 0


RAN_DATE = [
    {"type": "thread.started", "thread_id": "01a0d555-b8d8"},
    {"type": "turn.started"},
    {
        "type": "item.completed",
        "item": {"type": "command_execution", "command": "/bin/zsh -lc 'date +%s'"},
    },
    {"type": "item.completed", "item": {"type": "agent_message", "text": "1790285566"}},
    {
        "type": "turn.completed",
        "usage": {
            "input_tokens": 25856,
            "cached_input_tokens": 22016,
            "cache_write_input_tokens": 0,
            "output_tokens": 126,
            "reasoning_output_tokens": 54,
        },
    },
]


def _executing(monkeypatch, events: list[dict]) -> list[tuple[list[str], dict]]:
    started: list[tuple[list[str], dict]] = []

    async def fake_exec(*arguments, **kwargs):
        started.append((list(arguments), kwargs))
        return _Exec(events)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr("halyard.agents.codex.runner.find_codex_binary", lambda *_: "codex")
    return started


async def test_a_turn_of_its_own_is_an_exec_that_keeps_nothing(monkeypatch, tmp_path) -> None:
    """Where the project is — its hooks, the gate, are read from there — with a
    sandbox that only reads, and no thread left on disk."""
    started = _executing(monkeypatch, RAN_DATE)

    said = await CodexRunner().ask(
        "run date +%s", model="gpt-5.6-luna", effort="medium", cwd=tmp_path, edits=False
    )

    assert said == "1790285566"
    [(arguments, kwargs)] = started
    assert arguments[:4] == ["codex", "exec", "--json", "--ephemeral"]
    assert arguments[arguments.index("-s") + 1] == "read-only"
    assert 'approval_policy="never"' in arguments
    assert arguments[arguments.index("-m") + 1] == "gpt-5.6-luna"
    assert 'model_reasoning_effort="medium"' in arguments
    assert arguments[arguments.index("-C") + 1] == str(tmp_path)
    assert arguments[-1] == "run date +%s"
    assert kwargs["cwd"] == tmp_path
    assert kwargs["stdin"] == asyncio.subprocess.DEVNULL, "stdin would be read as more prompt"
    assert kwargs["start_new_session"] is True


async def test_whoever_started_it_hears_the_thread_before_anything_runs(monkeypatch) -> None:
    _executing(monkeypatch, RAN_DATE)
    heard: list[str] = []

    await CodexRunner().ask("look", started=heard.append)

    assert heard == ["01a0d555-b8d8"]


async def test_what_it_used_is_one_row_with_the_cache_apart(monkeypatch, tmp_path) -> None:
    """Codex counts cached input inside `input_tokens`, and reasoning inside
    `output_tokens`; the row says them the way the other runtimes' rows do."""
    import sqlite3

    _executing(monkeypatch, RAN_DATE)
    database = tmp_path / "halyard.db"

    await CodexRunner(usage_path=database).ask(
        "look",
        session_id="the-callers-id",
        model="gpt-5.6-luna",
        purpose="inspect proof",
        project="shop",
        work="shop#361",
    )

    with sqlite3.connect(database) as db:
        [row] = db.execute(
            "SELECT runtime, session_id, model, purpose, input_tokens, output_tokens, "
            "cache_read_tokens, project, work FROM turn_usage"
        ).fetchall()
    assert row == (
        "codex",
        "the-callers-id",
        "gpt-5.6-luna",
        "inspect proof",
        3840,
        126,
        22016,
        "shop",
        "shop#361",
    )


async def test_a_turn_that_failed_is_no_answer(monkeypatch) -> None:
    """Measured: a model the account cannot use fails the turn, not the process."""
    _executing(
        monkeypatch,
        [
            {"type": "thread.started", "thread_id": "01a0d554"},
            {"type": "turn.started"},
            {
                "type": "turn.failed",
                "error": {"message": "The 'gpt-5.4-mini' model is not supported"},
            },
        ],
    )

    assert await CodexRunner().ask("look", model="gpt-5.4-mini") is None


def _command(ident: str, command: str, *, exit_code: int | None, status: str, output: str = ""):
    """A `command_execution` item, as `codex exec --json` gives one on 0.160.0."""
    return {
        "id": ident,
        "type": "command_execution",
        "command": f"/bin/zsh -lc '{command}'",
        "aggregated_output": output,
        "exit_code": exit_code,
        "status": status,
    }


#: Measured on 0.160.0 (2026-10-25): each command that ran is `item.started`
#: then `item.completed`; one the hook denied, or one still waiting on it, is
#: not there at all. The last one here was still running when the turn ended.
READS = [
    {"type": "thread.started", "thread_id": "019a-thread"},
    {"type": "turn.started"},
    {
        "type": "item.started",
        "item": _command("item_0", "cat other.txt", exit_code=None, status="in_progress"),
    },
    {
        "type": "item.completed",
        "item": _command(
            "item_0", "cat other.txt", exit_code=0, status="completed", output="the other file\n"
        ),
    },
    {
        "type": "item.started",
        "item": _command("item_1", "rg -n seed src", exit_code=None, status="in_progress"),
    },
    {
        "type": "item.completed",
        "item": _command("item_1", "rg -n seed src", exit_code=1, status="completed"),
    },
    {
        "type": "item.started",
        "item": _command("item_2", "sed -n 1,5p a.py", exit_code=None, status="in_progress"),
    },
    {"type": "item.completed", "item": {"type": "agent_message", "text": "claims · no finding"}},
    {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 2}},
]


async def test_an_inspection_s_commands_are_kept_without_their_output(monkeypatch) -> None:
    """The command, as it was asked for rather than in the shell it ran in,
    and its exit code — a `grep` that found nothing ran. Never its output."""
    from halyard.core.calls import Call, Calls

    _executing(monkeypatch, READS)
    calls = Calls()

    said = await CodexRunner().ask("inspect", edits=False, calls=calls)

    assert said == "claims · no finding"
    assert calls.reported
    assert list(calls) == [
        Call("item_0", "Bash", "cat other.txt", "ran"),
        Call("item_1", "Bash", "rg -n seed src", "ran", "exit 1"),
        Call("item_2", "Bash", "sed -n 1,5p a.py", None),
    ]
    assert "the other file" not in repr(list(calls))


async def test_a_turn_with_nothing_to_account_for_reads_as_it_did(monkeypatch) -> None:
    _executing(monkeypatch, READS)

    assert await CodexRunner().ask("inspect", edits=False) == "claims · no finding"
