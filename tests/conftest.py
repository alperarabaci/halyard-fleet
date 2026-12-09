"""Shared test setup.

One fixture, and it exists for a reason this repository has already written a
postmortem about: a test whose outcome depends on the machine running it is not
a test of the code. Seven wiring tests were green in CI through a fallback and
on the developer's Mac by coincidence, and would have failed on the machine
that actually broke.

Configuration is now one file — `halyard.yaml`, found by walking up from the
working directory — so any test that builds `Settings` or reads seats picks up
the developer's real configuration unless something stops it. Their bot token,
their chat ids, their five seats. That makes assertions pass for reasons that
have nothing to do with the assertion, and it would make a stranger's checkout
behave differently from this one.

So every test starts somewhere empty, and a test that wants configuration
writes it.
"""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _away_from_the_real_configuration(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run each test from an empty directory, with no inherited settings.

    The environment is cleared of Halyard's own variables as well as the file:
    a real variable still outranks the file by design, so one left over in the
    shell that ran `pytest` would quietly configure a test.
    """
    monkeypatch.chdir(tmp_path_factory.mktemp("cwd"))
    for name in list(__import__("os").environ):
        if name.startswith(("HALYARD_", "TELEGRAM_", "CLAUDE_")):
            monkeypatch.delenv(name, raising=False)

    # And off the machine's own agents. One runtime answers "which sessions are
    # there" over HTTP rather than by reading a file, so a suite run on a
    # workstation with it open listed that person's real work and failed a test
    # about auto-generated titles. Tests that want sessions say so.
    from halyard.agents import opencode

    monkeypatch.setattr(opencode, "_sessions", lambda directory=None: None)

    # Nor ask ZCode anything. Whether it is installed, and whether it trusts a
    # workspace's hooks, are both answered by the application on this machine —
    # a wiring test would start its engine to ask about a temporary directory.
    from halyard.agents.zcode import sessions as zcode_sessions
    from halyard.agents.zcode import trust as zcode_trust

    monkeypatch.setattr(zcode_trust, "app", lambda: None)
    monkeypatch.setattr(zcode_trust, "status", lambda project: None)
    # Nor read ZCode's own database, which holds every session this machine has
    # had: a test that wants sessions builds a database of its own.
    nowhere = tmp_path_factory.mktemp("home")
    monkeypatch.setattr(zcode_sessions, "_home", lambda: nowhere)

    # Nor write or read Antigravity's global sidecar/config directory in the
    # developer's real home directory during wiring or doctor tests.
    from halyard.agents.antigravity import sidecar as antigravity_sidecar

    monkeypatch.setattr(antigravity_sidecar, "_config_home", lambda: nowhere / ".gemini" / "config")


@pytest.fixture
def anywhere(tmp_path: Path) -> Path:
    """A directory to put a `halyard.yaml` in, for tests that want one."""
    return tmp_path
