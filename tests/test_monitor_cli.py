"""Tests for `halyard monitor` — looking in on what the running Halyard does."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
from datetime import datetime

import pytest

from halyard import monitor_cli

AT = datetime(2026, 1, 2, 19, 52, 10)


def command(**changes) -> dict:
    return {
        "project": "shop",
        "command": "e2e",
        "line": "make e2e",
        "seconds": 1450.0,
        "limit": 3600.0,
        "quiet": 3.0,
        "ended": None,
        "output": ["collected 120", "........ [ 45%]", "..."],
        **changes,
    }


def shown(found, *, width: int = 80, height: int = 24) -> list[str]:
    return monitor_cli.screen(found, at=AT, width=width, height=height, bold="{}")


def test_it_shows_what_is_running_how_long_and_what_it_prints() -> None:
    assert shown({"working": ["/transition"], "commands": [command()]}) == [
        "Halyard · 19:52:10 · Ctrl-C leaves, and stops nothing",
        "",
        "• /transition",
        "",
        "shop · e2e · 24:10 of 1 h",
        "$ make e2e",
        "  collected 120",
        "  ........ [ 45%]",
        "  ...",
    ]


def test_an_idle_halyard_says_so_and_how_the_last_command_ended() -> None:
    lines = shown({"working": [], "commands": [command(ended="passed", seconds=3725)]})

    assert lines[2:] == ["Nothing is running.", "", "Ended last:", "shop · e2e · passed in 1:02:05"]


def test_a_command_that_has_gone_quiet_is_said_to_have() -> None:
    assert "Nothing printed for 3:00." in shown({"commands": [command(quiet=180)]})
    assert "Nothing printed for 0:05." in shown({"commands": [command(quiet=5, output=[])]})
    assert "Nothing printed" not in "".join(shown({"commands": [command(quiet=59)]}))


def test_it_fits_the_window_and_keeps_the_newest_lines() -> None:
    long = [f"{n} " + "x" * 200 for n in range(100)]
    running = [command(output=long), command(project="web", output=long)]

    lines = shown({"commands": [*running, command(ended="failed")]}, width=40, height=24)

    assert len(lines) <= 24
    assert max(len(line) for line in lines) <= 40
    assert sum(line.startswith("  99 x") for line in lines) == 2
    assert lines[-1].startswith("shop · e2e · failed")


def test_a_small_window_is_not_overrun() -> None:
    assert len(shown({"commands": [command()]}, width=20, height=5)) == 5


def test_nothing_a_command_prints_moves_the_cursor() -> None:
    lines = shown({"commands": [command(output=["a\x1b[2Jb\x07\tc\x9b2J"])]})

    assert lines[-1] == "  a[2Jb   c2J"


def answering(monkeypatch, body) -> list[str]:
    asked = []

    def answer(url, timeout):
        asked.append(url)
        if isinstance(body, Exception):
            raise body
        return io.BytesIO(body)

    monkeypatch.setenv("HALYARD_URL", "http://127.0.0.1:1/")
    monkeypatch.setattr(urllib.request, "urlopen", answer)
    return asked


def test_into_a_pipe_it_says_it_once(monkeypatch, capsys) -> None:
    asked = answering(monkeypatch, json.dumps({"commands": [command()]}).encode())

    assert monitor_cli.main([]) == 0

    assert asked == ["http://127.0.0.1:1/v1/working"]
    assert "shop · e2e · 24:10 of 1 h" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("body", "said"),
    [
        (OSError("refused"), "No Halyard answers at http://127.0.0.1:1."),
        (b"not json", "No Halyard answers at http://127.0.0.1:1."),
        (b"[]", "No Halyard answers at http://127.0.0.1:1."),
        (
            urllib.error.HTTPError("", 404, "", None, None),
            "The Halyard that is running is older than this command. Restart it first.",
        ),
        (urllib.error.HTTPError("", 500, "", None, None), "Halyard answered 500 at"),
    ],
)
def test_why_there_is_nothing_to_show_is_said(monkeypatch, capsys, body, said) -> None:
    answering(monkeypatch, body)

    assert monitor_cli.main([]) == 1

    assert said in capsys.readouterr().out


def test_ctrl_c_leaves_and_gives_the_terminal_back(monkeypatch, capsys) -> None:
    answering(monkeypatch, json.dumps({"commands": [command()]}).encode())
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)

    def leave(seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(monitor_cli.time, "sleep", leave)

    assert monitor_cli.main([]) == 0

    said = capsys.readouterr().out
    assert said.startswith("\x1b[?1049h\x1b[?25l")
    assert "shop · e2e" in said
    assert said.endswith("\x1b[?25h\x1b[?1049l")


def test_it_takes_nothing_else() -> None:
    assert monitor_cli.main(["shop"]) == 2
