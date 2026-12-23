"""Antigravity as a runtime reached through its official sidecar.

Its replies come back through the `Stop` hook like every other runtime's.
Operator-initiated messages — typed in chat or produced by a hand-run
`/transition` — are queued in a local outbox polled by the official Antigravity
sidecar (`bridge/sidecar.py`), which calls `agentapi send-message --as-user`
inside Antigravity's own process tree. Halyard never reads Antigravity tokens,
process tables, or sockets, never retries failed deliveries automatically, and
still refuses every unattended turn (`RuntimeSpec.refuses_unattended`).

A turn is stopped the one way Antigravity documents: its `PreInvocation` hook
(`bridge/stop_asked.py`) asks, before each call to the model, whether `/stop`
was pressed. So this knows of every turn in a wired project, typed at the desk
or sent from here, and ends one between two steps rather than at once.

**There are two Antigravities, and they share nothing.** The desktop
application keeps its conversations under `~/.gemini/antigravity/`; the `agy`
CLI keeps its own under `~/.gemini/antigravity-cli/`. A conversation started in
one is invisible in the other, which is why a seat naming a CLI conversation is
refused by name before anything enters the outbox.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from halyard.agents.antigravity.models import (
    LEVELS,
    levels_of,
    model_of,
    offered,
    split_level,
    used_lately,
    with_level,
)
from halyard.agents.antigravity.sessions import find_session, is_cli

logger = logging.getLogger(__name__)

#: The application bundles its own binary; nothing lands on PATH.
_BINARY = Path("/Applications/Antigravity.app/Contents/Resources/bin/language_server")
_SHIM = Path.home() / ".gemini" / "antigravity" / "bin" / "agentapi"

#: How long after the last poll or delivery receipt the sidecar still counts as
#: connected. Covers the 20s long-poll cycle plus a delivery round-trip without
#: flickering disconnected between polls.
DEFAULT_SIDECAR_TTL_SECONDS = 45.0

#: Bounded wait for a single sidecar delivery once the sidecar is connected.
DEFAULT_DELIVERY_TIMEOUT_SECONDS = 60.0

CLI_REFUSAL = (
    "That conversation belongs to the agy CLI, not the Antigravity desktop application. "
    "Reopen the work in Antigravity and name that conversation."
)

SIDECAR_DISCONNECTED = (
    "The Halyard sidecar for Antigravity is not connected. Open Antigravity with the "
    '"halyard" sidecar enabled in ~/.gemini/config/config.json, then try again.'
)


@dataclass(frozen=True)
class OutboxItem:
    """One operator-initiated message waiting for the Antigravity sidecar."""

    delivery_id: str
    session_id: str
    text: str
    #: The model chosen from here, as `--model` takes it; None keeps the
    #: conversation's own.
    model: str | None = None


#: Where a conversation's turn is, as its hooks last said. One not heard of
#: since Halyard started, or whose turn is over, is nowhere.
_RUNNING = "running"
#: Stopped to wait for something it left running, which wakes it again.
_WAITING = "waiting"
#: Ended by `/stop`.
_STOPPED = "stopped"


def find_antigravity_binary(configured: str | None = None) -> str | None:
    """Whether the application is installed: what `doctor` asks of it."""
    for candidate in (Path(configured) if configured else None, _BINARY, _SHIM):
        if candidate and candidate.exists():
            return str(candidate)
    return None


def _configured_models() -> tuple[str, ...]:
    from halyard.core.config_file import runtime_settings

    try:
        configured = runtime_settings().get("antigravity")
    except Exception:
        return ()
    return configured.models if configured else ()


class AntigravityRunner:
    """Delivers operator-initiated messages through the official sidecar outbox."""

    def __init__(
        self,
        *,
        sidecar_ttl: float = DEFAULT_SIDECAR_TTL_SECONDS,
        delivery_timeout: float = DEFAULT_DELIVERY_TIMEOUT_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        is_cli_session: Callable[[str], bool] = is_cli,
        current_model: Callable[[str], str | None] = model_of,
        used_models: Callable[[], tuple[str, ...]] = used_lately,
    ) -> None:
        self._sidecar_ttl = sidecar_ttl
        self._delivery_timeout = delivery_timeout
        self._clock = clock
        self._is_cli_session = is_cli_session
        self._current_model = current_model
        self._used_models = used_models

        #: What `/model` chose, and the model `/effort` made of the one in use.
        self._models: dict[str, str] = {}
        self._leveled: dict[str, str] = {}

        self._turns: dict[str, str] = {}
        self._stopping: set[str] = set()

        self._pending: deque[OutboxItem] = deque()
        self._has_pending: asyncio.Event | None = None
        self._stopped: asyncio.Event | None = None
        self._waiters: dict[str, asyncio.Future[tuple[bool, str | None]]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._busy: set[str] = set()
        self._last_error: dict[str, str] = {}

        self._active_polls = 0
        self._last_seen: float | None = None

    @property
    def id(self) -> str:
        return "antigravity"

    def options(self, session_id: str | None = None) -> dict[str, tuple[tuple[str, ...], bool]]:
        """The models used on this machine lately, unless `runtimes: antigravity:
        models:` names others.

        A hint, like every model list. The levels are enforced: they are those of
        the model this conversation is on, and left out when it has none — a
        tier, Orchestrator — or has not answered yet, so that it is not known.
        """
        used = self._used_models()
        levels = LEVELS if session_id is None else levels_of(self._in_use(session_id), used)
        return {
            "model": (_configured_models() or offered(used), False),
            **({"effort": (levels, True)} if levels else {}),
        }

    def resolve(self, name: str):
        ref = find_session(name)
        if ref is None or (model := self._current_model(ref.session_id)) is None:
            return ref
        return replace(ref, model=model, effort=split_level(model)[1])

    def _chosen(self, session_id: str) -> str | None:
        return self._leveled.get(session_id) or self._models.get(session_id)

    def _in_use(self, session_id: str) -> str | None:
        return self._chosen(session_id) or self._current_model(session_id)

    def preferences(self, session_id: str) -> tuple[str | None, str | None]:
        chosen = self._chosen(session_id)
        return chosen, split_level(chosen)[1] if chosen else None

    def set_model(self, session_id: str, model: str | None) -> None:
        """Choose the model for messages sent from here. It brings its own level,
        so one chosen before it goes."""
        self._leveled.pop(session_id, None)
        if model:
            self._models[session_id] = model
        else:
            self._models.pop(session_id, None)

    def set_effort(self, session_id: str, effort: str | None) -> None:
        """Choose the level, which is the same model under another name. Kept as
        that whole name: a model picked in the app later may not have the level."""
        model = self._in_use(session_id)
        if effort is None:
            self._leveled.pop(session_id, None)
        elif model:
            self._leveled[session_id] = with_level(model, effort.lower())

    # --- turns, as their hooks tell of them ---------------------------------

    #: `/stop` is answered at the next step, not at once; see `stop`.
    stops_at_next_step = True

    def step(self, session_id: str, *, first: bool, subagent: bool = False) -> bool:
        """The model is about to be called in that conversation. Whether to end
        the turn instead.

        `first` is the first call of a turn. A stop still standing then was asked
        of a turn that ended without saying so, cancelled at the desk — unless
        this one is only waking from something it waited for.
        """
        if subagent:
            # The turn is its conversation's, and ends when that takes a step.
            return session_id in self._stopping
        if first and self._turns.get(session_id) != _WAITING:
            self._stopping.discard(session_id)
        if session_id in self._stopping:
            self._stopping.discard(session_id)
            self._turns[session_id] = _STOPPED
            return True
        self._turns[session_id] = _RUNNING
        return False

    def turn_ended(self, session_id: str, *, still_working: bool = False) -> bool:
        """That conversation stopped, for good or to wait for something it left
        running. Whether it was `/stop` that ended it."""
        if self._turns.get(session_id) == _STOPPED:
            return True
        if still_working:
            self._turns[session_id] = _WAITING
        else:
            self._turns.pop(session_id, None)
            self._stopping.discard(session_id)
        return False

    def stop(self, session_id: str, cwd: str | None = None) -> bool:
        """Ask for that turn to end at its next step. False when none is known."""
        del cwd
        if self._turns.get(session_id) not in (_RUNNING, _WAITING):
            return False
        self._stopping.add(session_id)
        return True

    def last_error(self, session_id: str) -> str | None:
        return self._last_error.get(session_id)

    def busy(self, session_id: str) -> bool:
        return session_id in self._busy

    def outbox_connected(self) -> bool:
        """Whether the Antigravity sidecar has polled recently or is polling now."""
        if self._active_polls > 0:
            return True
        if self._last_seen is None:
            return False
        return (self._clock() - self._last_seen) <= self._sidecar_ttl

    def _events(self) -> tuple[asyncio.Event, asyncio.Event]:
        if self._has_pending is None:
            self._has_pending = asyncio.Event()
        if self._stopped is None:
            self._stopped = asyncio.Event()
        return self._has_pending, self._stopped

    async def take_outbox(self, *, wait_seconds: float = 20.0) -> OutboxItem | None:
        """Long-poll for one pending item, refreshing sidecar heartbeat."""
        has_pending, stopped = self._events()
        self._last_seen = self._clock()
        self._active_polls += 1
        deadline = self._clock() + max(0.0, wait_seconds)
        try:
            while not stopped.is_set():
                if self._pending:
                    item = self._pending.popleft()
                    if not self._pending:
                        has_pending.clear()
                    return item
                remaining = deadline - self._clock()
                if remaining <= 0:
                    return None
                pending_wait = asyncio.create_task(has_pending.wait())
                stop_wait = asyncio.create_task(stopped.wait())
                try:
                    done, pending = await asyncio.wait(
                        {pending_wait, stop_wait},
                        timeout=remaining,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for task in pending:
                        task.cancel()
                    if not done:
                        return None
                finally:
                    for task in (pending_wait, stop_wait):
                        if not task.done():
                            task.cancel()
            return None
        finally:
            self._active_polls -= 1
            self._last_seen = self._clock()

    def finish_outbox(self, delivery_id: str, *, ok: bool, error: str | None = None) -> bool:
        """Complete a pending `send()` call with the sidecar's single-attempt result."""
        self._last_seen = self._clock()
        future = self._waiters.pop(delivery_id, None)
        if future is None or future.done():
            return False
        future.set_result((ok, error))
        return True

    def shutdown(self) -> None:
        """Unblock any active long-poll or pending delivery on control-plane stop."""
        if self._stopped is not None:
            self._stopped.set()
        self._pending.clear()
        if self._has_pending is not None:
            self._has_pending.clear()
        for future in list(self._waiters.values()):
            if not future.done():
                future.set_result((False, "Halyard control plane is shutting down."))
        self._waiters.clear()

    def _drop_pending(self, delivery_id: str) -> None:
        if not self._pending:
            return
        self._pending = deque(item for item in self._pending if item.delivery_id != delivery_id)
        if not self._pending and self._has_pending is not None:
            self._has_pending.clear()

    async def send(self, session_id: str, text: str, cwd=None, when_done=None, **_) -> bool:
        """Queue one message for the Antigravity sidecar and await its single attempt."""
        del cwd, when_done
        self._last_error.pop(session_id, None)

        if self._is_cli_session(session_id):
            self._last_error[session_id] = CLI_REFUSAL
            logger.warning("Refused delivery to Antigravity CLI conversation %s", session_id)
            return False

        if not self.outbox_connected():
            self._last_error[session_id] = SIDECAR_DISCONNECTED
            logger.warning(
                "Cannot deliver to Antigravity conversation %s: sidecar is not connected",
                session_id,
            )
            return False

        lock = self._locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            if not self.outbox_connected():
                self._last_error[session_id] = SIDECAR_DISCONNECTED
                return False

            has_pending, stopped = self._events()
            if stopped.is_set():
                self._last_error[session_id] = "Halyard control plane is shutting down."
                return False

            delivery_id = uuid.uuid4().hex
            loop = asyncio.get_running_loop()
            future: asyncio.Future[tuple[bool, str | None]] = loop.create_future()
            self._waiters[delivery_id] = future
            if self._turns.get(session_id) == _WAITING:
                # Written after `/stop` to a conversation that only waits: what it
                # begins is not what was to be stopped.
                self._stopping.discard(session_id)
            self._pending.append(
                OutboxItem(
                    delivery_id=delivery_id,
                    session_id=session_id,
                    text=text,
                    model=self._chosen(session_id),
                )
            )
            has_pending.set()
            self._busy.add(session_id)
            try:
                ok, error = await asyncio.wait_for(future, timeout=self._delivery_timeout)
            except TimeoutError:
                self._drop_pending(delivery_id)
                self._waiters.pop(delivery_id, None)
                self._last_error[session_id] = (
                    "Timed out waiting for the Antigravity sidecar to deliver the message."
                )
                logger.warning("Timed out delivering to Antigravity conversation %s", session_id)
                return False
            finally:
                self._busy.discard(session_id)
                self._waiters.pop(delivery_id, None)

            if not ok:
                self._last_error[session_id] = (
                    error or "Antigravity sidecar failed to deliver the message."
                )
                logger.warning(
                    "Antigravity sidecar delivery failed for %s: %s",
                    session_id,
                    self._last_error[session_id],
                )
                return False
            return True
