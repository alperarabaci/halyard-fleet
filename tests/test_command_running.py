"""Tests for `halyard.commands.running` — a project command, run and told."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from halyard.commands import Result, limit_said, outcome, run, running, summary


def test_a_command_says_it_started_before_anything_else(tmp_path: Path, caplog) -> None:
    """So a run that never reports back has still left a line saying it began,
    whoever asked for it — `/command`, a commit's check or a transition."""
    caplog.set_level(logging.INFO)

    result = run("echo hi", tmp_path)

    messages = [record.getMessage() for record in caplog.records]
    assert messages[0] == f"Command started in {tmp_path}: echo hi"
    assert result.ok
    assert result.exit_code == 0


def test_a_failing_command_keeps_its_exit_code(tmp_path: Path) -> None:
    result = run("echo broke; exit 3", tmp_path)

    assert not result.ok
    assert result.exit_code == 3
    assert result.output == "broke"


def test_a_command_out_of_time_says_so_in_the_log(tmp_path: Path, caplog) -> None:
    result = run("sleep 5", tmp_path, timeout=0.3)

    assert result.timed_out
    assert result.exit_code is None
    assert any("Command stopped after" in record.getMessage() for record in caplog.records)


def test_a_command_out_of_time_carries_the_limit_it_ran_out_of(tmp_path: Path) -> None:
    result = run("sleep 5", tmp_path, timeout=2)

    assert result.limit == 2
    assert result.output == "It printed nothing before its 2 s limit."


def test_a_command_out_of_time_keeps_where_it_had_got_to(tmp_path: Path) -> None:
    """Its last lines, as a failed run's are kept: a suite stopped at its
    limit 85% through says how far it got."""
    result = run("echo collected 1520; echo 1290 passed; sleep 5", tmp_path, timeout=2)

    assert result.timed_out
    assert result.output == "collected 1520\n1290 passed"


def test_what_a_command_prints_can_be_read_while_it_runs(tmp_path: Path) -> None:
    """A test runner's dots included, before there is a line of them."""
    import threading
    import time

    stop, output = threading.Event(), running.Output()
    going = threading.Thread(
        target=run,
        args=("printf 'collected 9\\n...'; sleep 30", tmp_path),
        kwargs={"stop": stop, "output": output},
    )
    going.start()
    try:
        until = time.monotonic() + 10
        while output.unfinished != "..." and time.monotonic() < until:
            time.sleep(0.02)
        assert output.tail(5) == "collected 9\n..."
        assert output.printed_at is not None
    finally:
        stop.set()
        going.join(timeout=30)


def test_a_byte_that_is_no_text_does_not_end_the_reading(tmp_path: Path) -> None:
    result = run("printf 'a\\377b\\r\\n50%%\\r100%%\\n'; echo ücret; printf last", tmp_path)

    assert result.ok
    assert result.output == "a\ufffdb\n50%\n100%\nücret\nlast"


@pytest.mark.parametrize(
    ("seconds", "said"),
    [
        (0.5, "0.5 s"),
        (45, "45 s"),
        (90, "90 s"),
        (600, "10 min"),
        (1800, "30 min"),
        (3600, "1 h"),
        (5400, "1 h 30 min"),
        (7200, "2 h"),
    ],
)
def test_a_limit_is_said_as_it_was_likely_written(seconds: float, said: str) -> None:
    assert limit_said(seconds) == said


def test_one_line_for_a_run_out_of_time_names_its_limit() -> None:
    """ "stopped after 600s" read as a hang; the limit is what stopped it."""
    out_of_time = Result(ok=False, output="...", seconds=1800.4, timed_out=True, limit=1800)

    assert summary("test-fast", "make test-fast", out_of_time).endswith(
        "· stopped after its 30 min limit (not run)"
    )


def test_one_line_says_how_it_ended_and_the_last_thing_it_printed() -> None:
    """The last line is where a test runner puts its count, and where a
    project's own target puts its status and the file the run went to."""
    passed = Result(ok=True, output="collected\n1420 passed", seconds=94.2, exit_code=0)
    failed = Result(ok=False, output="2 failed · log: build/tests.log", seconds=31, exit_code=1)

    assert summary("test-fast", "make test-fast", passed) == (
        "Ran test-fast: make test-fast · exit 0 (passed) · 94s · last line: 1420 passed"
    )
    assert summary("test-fast", "make test-fast", failed).endswith(
        "exit 1 (failed) · 31s · last line: 2 failed · log: build/tests.log"
    )


def test_one_line_for_a_run_that_did_not_finish() -> None:
    stopped = Result(
        ok=False, output="It was still running after 600s.", seconds=600, timed_out=True
    )
    refused = Result(ok=False, output="No such file or directory", seconds=0.0)

    assert summary("test-fast", "make test-fast", stopped).endswith(
        "· stopped after 600s (not run)"
    )
    assert summary("test-fast", "make test-fast", refused).endswith(
        "· could not start: No such file or directory (not run)"
    )


def ended(code: int | None, *, timed_out: bool = False) -> Result:
    return Result(ok=code == 0, output="", seconds=1.0, exit_code=code, timed_out=timed_out)


@pytest.mark.parametrize(
    ("result", "said"),
    [
        (ended(0), "passed"),
        (ended(1), "failed"),
        (ended(2), "failed"),
        (ended(127), "not run"),
        (ended(126), "not run"),
        (ended(130), "not run"),
        (ended(-9), "not run"),
        (ended(None), "not run"),
        (ended(None, timed_out=True), "not run"),
    ],
)
def test_how_a_command_ended_needs_nothing_declared(result: Result, said: str) -> None:
    """Not found, not executable, ended by a signal, out of time, never
    started: no result at all, for any command."""
    assert outcome(result) == said


def test_a_command_says_which_of_its_own_codes_mean_it_did_not_run() -> None:
    """Only it can know its 2 means "nothing here to run" and not "red"."""
    assert outcome(ended(2), (2,)) == "not run"
    assert outcome(ended(1), (2,)) == "failed"
    assert summary("test-fast", "scripts/check.sh", ended(2), (2,)).startswith(
        "Ran test-fast: scripts/check.sh · exit 2 (not run)"
    )


def test_halyard_s_own_virtual_environment_stays_out_of_a_project_s_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """uv warned on every run of a project's e2e that `VIRTUAL_ENV` was not its
    `.venv`, and a bare `python` would have found Halyard's."""
    own = tmp_path / "halyard" / ".venv"
    monkeypatch.setenv("VIRTUAL_ENV", str(own))
    monkeypatch.setenv("VIRTUAL_ENV_PROMPT", "halyard")
    monkeypatch.setenv("PATH", f"{own / 'bin'}:/usr/bin:/bin")

    result = run('echo "${VIRTUAL_ENV:-none}|${VIRTUAL_ENV_PROMPT:-none}|$PATH"', tmp_path)

    assert result.output == "none|none|/usr/bin:/bin"


def started_child(tmp_path: Path) -> str:
    """A command that starts something of its own and waits on it, and leaves
    that something's pid behind."""
    return f"sleep 30 & echo $! > {tmp_path / 'child'}; wait"


def still_running(pid: int) -> bool:
    import os

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def child_of(tmp_path: Path) -> int:
    import time

    for _ in range(100):
        written = (tmp_path / "child").read_text().strip() if (tmp_path / "child").exists() else ""
        if written:
            return int(written)
        time.sleep(0.02)
    raise AssertionError("the command never started its child")


@pytest.fixture
def short_grace(monkeypatch) -> None:
    """What these commands start ignores the interrupt, as a shell's
    background job does, so each waits out the grace before it is killed."""
    monkeypatch.setattr(running, "STOP_GRACE", 0.5)


def test_a_command_stopped_from_the_chat_ends_with_what_it_started(
    tmp_path: Path, short_grace
) -> None:
    import threading
    import time

    stop = threading.Event()
    timer = threading.Timer(0.5, stop.set)
    timer.start()

    result = run(started_child(tmp_path), tmp_path, stop=stop)
    time.sleep(0.2)

    assert result.stopped
    assert outcome(result) == "not run"
    assert "stopped from the chat after" in summary("e2e", "make e2e", result)
    assert not still_running(child_of(tmp_path))


def test_a_command_out_of_time_ends_with_what_it_started(tmp_path: Path, short_grace) -> None:
    import time

    result = run(started_child(tmp_path), tmp_path, timeout=0.5)
    time.sleep(0.2)

    assert result.timed_out
    assert not still_running(child_of(tmp_path))


def test_a_stopped_command_gets_to_tidy_up_after_itself(tmp_path: Path, monkeypatch) -> None:
    """Measured on an E2E run stopped from the chat: killed outright, the test
    runner's teardown never ran, and the preview server it had started in a
    process group of its own was left running for nobody. Interrupted first,
    the way Ctrl-C at the desk does, it tidies up — even though the shell
    above it ends at the interrupt and leaves it still winding down."""
    import shlex
    import sys
    import threading
    import time

    monkeypatch.setattr(running, "STOP_GRACE", 10.0)
    ready, tidied = tmp_path / "ready", tmp_path / "tidied"
    runner = tmp_path / "runner.py"
    runner.write_text(
        "import signal, sys, time\n"
        "from pathlib import Path\n"
        "def tidy(*_):\n"
        "    time.sleep(1)\n"
        f"    Path({str(tidied)!r}).write_text('yes')\n"
        "    sys.exit(0)\n"
        "signal.signal(signal.SIGINT, tidy)\n"
        f"Path({str(ready)!r}).write_text('yes')\n"
        "time.sleep(30)\n"
    )
    stop = threading.Event()

    def once_it_is_going() -> None:
        for _ in range(250):
            if ready.exists():
                break
            time.sleep(0.02)
        stop.set()

    threading.Thread(target=once_it_is_going, daemon=True).start()
    command = f"{shlex.quote(sys.executable)} {shlex.quote(str(runner))} & wait"

    result = run(command, tmp_path, stop=stop)

    assert result.stopped
    assert tidied.read_text() == "yes"


def test_a_command_that_ends_at_the_interrupt_is_not_kept_waiting(
    tmp_path: Path, monkeypatch
) -> None:
    import threading
    import time

    monkeypatch.setattr(running, "STOP_GRACE", 10.0)
    stop = threading.Event()
    threading.Timer(0.5, stop.set).start()
    began = time.monotonic()

    result = run("sleep 30", tmp_path, stop=stop)

    assert result.stopped
    assert time.monotonic() - began < 5
