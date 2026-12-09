"""Antigravity as a runtime Halyard sends nothing to.

Its replies come back through the `Stop` hook like every other runtime's. What
does not happen any more is the other direction. Halyard used to deliver by
running `agentapi send-message` with the language server's address and the
`--csrf_token` it was started with, read off the process table. Antigravity
2.38.0 takes that token on stdin (`--read_host_bridge_token_from_stdin`), so
it is no longer on any command line, and `agentapi --as-user` is only offered
to the application's own sidecars. The application keeps it out of reach on
purpose, and digging it out from somewhere else is the kind of use Google
suspends accounts over. So a person pastes the prompt into the app, and this
runner says why nothing is sent rather than trying. See `NO_MESSAGES`.

**There are two Antigravities, and they share nothing.** The desktop
application keeps its conversations under `~/.gemini/antigravity/`; the `agy`
CLI keeps its own under `~/.gemini/antigravity-cli/`. A conversation started in
one is invisible in the other, which is why a seat naming a CLI conversation is
refused by name: its replies never come back to where the seat looks.
"""

from __future__ import annotations

import logging
from pathlib import Path

from halyard.agents.antigravity.sessions import find_session

logger = logging.getLogger(__name__)

#: The application bundles its own binary; nothing lands on PATH.
_BINARY = Path("/Applications/Antigravity.app/Contents/Resources/bin/language_server")
_SHIM = Path.home() / ".gemini" / "antigravity" / "bin" / "agentapi"

#: Why Halyard sends Antigravity nothing, said wherever a message would go.
NO_MESSAGES = (
    "Antigravity keeps its open conversations out of reach of anything outside "
    "it, so Halyard sends it nothing — paste it into the app. Its replies still "
    "come back here"
)


def find_antigravity_binary(configured: str | None = None) -> str | None:
    """Whether the application is installed: what `doctor` asks of it."""
    for candidate in (Path(configured) if configured else None, _BINARY, _SHIM):
        if candidate and candidate.exists():
            return str(candidate)
    return None


class AntigravityRunner:
    """Finds a conversation by name, and sends it nothing."""

    @property
    def id(self) -> str:
        return "antigravity"

    def options(self, session_id: str | None = None) -> dict[str, tuple[tuple[str, ...], bool]]:
        """Nothing to choose: a model or an effort would apply to messages
        that are never sent."""
        return {"model": ((), True), "effort": ((), True)}

    def resolve(self, name: str):
        return find_session(name)

    def preferences(self, session_id: str) -> tuple[str | None, str | None]:
        return None, None

    def set_model(self, session_id: str, model: str | None) -> None:
        """Accepted and dropped, so a channel can offer one command across
        every runtime; `options()` says there is nothing to choose."""

    def set_effort(self, session_id: str, effort: str | None) -> None:
        """Accepted and dropped, as `set_model` is."""

    def last_error(self, session_id: str) -> str | None:
        return NO_MESSAGES

    def busy(self, session_id: str) -> bool:
        return False

    async def send(self, session_id: str, text: str, cwd=None, when_done=None, **_) -> bool:
        """Refused. The channel says so before it gets here — see
        `RuntimeSpec.takes_no_messages` — and this is for anything that does not."""
        logger.warning("Nothing sent to Antigravity conversation %s: %s", session_id, NO_MESSAGES)
        return False
