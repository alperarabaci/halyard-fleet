"""The Telegram channel adapter.

Sends a card, listens for the button, hands the answer to the approval store.

It decides nothing. Whether a nonce is valid, whether a request is still open,
whether it has already been answered — all of that is the store's, and this file
calls into it and reacts to what comes back. The one judgement it does make is
*who is allowed to press the button*, because that is a fact about the channel
rather than about the approval.

Answers arrive by long polling. A webhook would need a public URL, and the whole
posture of this service is that it does not have one.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import inspect
import io
import logging
import re
import secrets
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

from halyard import commits, frame
from halyard import inspections as inspecting
from halyard import tasks as task_tracker
from halyard import transitions as transitioning
from halyard import workflows as flowing
from halyard.agents.base import AgentRunner
from halyard.applications import catalogue, desktop
from halyard.channels.telegram import cards, commit_card
from halyard.channels.telegram.api import TelegramApi
from halyard.channels.telegram.desk import STANDING, Card, CardDesk
from halyard.channels.telegram.shelf import Kept, Shelf
from halyard.channels.telegram.step_status import StepStatus
from halyard.commands import catalogue as commands_offered
from halyard.commands import inputs as command_inputs
from halyard.commands import journal as commands_journal
from halyard.commands import labels as command_labels
from halyard.commands import running as commands_running
from halyard.commits import journal as commits_journal
from halyard.core import last_agents, last_said, transcripts
from halyard.core import prompts as configured_prompts
from halyard.core.approvals import (
    AlreadyResolvedError,
    ApprovalExpiredError,
    ApprovalRequest,
    ApprovalResolution,
    ApprovalStore,
    Decision,
    InvalidNonceError,
    ResolutionReason,
    UnknownApprovalError,
)
from halyard.core.audit import (
    AuditLog,
    gate_changed,
    invalid_nonce,
    replayed_callback,
    unauthorized_callback,
    user_message,
)
from halyard.core.calls import Calls
from halyard.core.config_file import CommitOption, ModelChoice, Project, Transition
from halyard.core.events import Role
from halyard.core.gate import Gate
from halyard.core.questions import (
    AlreadyAnsweredError,
    QuestionExpiredError,
    QuestionRequest,
    QuestionResolution,
    QuestionStore,
    UnknownQuestionError,
)
from halyard.core.questions import (
    InvalidNonceError as QuestionInvalidNonceError,
)
from halyard.core.redaction import Redactor
from halyard.core.registry import SessionRegistry
from halyard.core.said_by_a_process import the_useful_end
from halyard.core.seats import Seat, find, for_chat, for_project, for_session
from halyard.core.seats import _default_runtime as default_runtime
from halyard.core.transcripts import watching_for
from halyard.tasks import post_mortems
from halyard.tasks.branches import work_at, work_of
from halyard.transitions import rounds

logger = logging.getLogger(__name__)

Clock = Callable[[], datetime]

#: How long a poll waits for something to happen before coming back empty.
POLL_TIMEOUT_SECONDS = 30

#: Backoff after a failed poll, so a Telegram outage does not become a tight
#: loop against their API. Doubles per consecutive failure up to the cap.
POLL_RETRY_SECONDS = 3.0

#: Ceiling on the backoff. A long outage should not turn into a long silence
#: after it ends, so recovery is never more than this far away.
POLL_RETRY_MAX_SECONDS = 30.0


#: What this bot answers, in the order a person meets them.
#:
#: One list, because there were two: a `/help` message written by hand, and
#: nothing at all registered with Telegram. A command the client has never
#: heard of does not appear when you type `/`, so every one of these had to be
#: remembered and typed in full — on a phone, which is the only place this is
#: ever used.
#:
#: Telegram's own limits, worth knowing before adding one: the name is
#: lowercase letters, digits and underscores, at most 32 characters, and the
#: description at most 256. Anything else is rejected for the whole list.
COMMANDS: tuple[tuple[str, str], ...] = (
    ("chat", "Send a message into this agent's session"),
    ("prompts", "Send one of your prompts, from a button"),
    ("stop", "Stop what is running here: the agent's turn, or a project command"),
    ("forward", "Hand this chat's last reply to another agent"),
    ("inspect", "Run one of this project's inspections over this chat's last reply"),
    ("transition", "Take this chat's last reply to its next stage, as this project defines it"),
    ("workflow", "Take this project's transitions in the order it wrote them down"),
    ("commit", "Commit this branch's work, plainly or after this project's own checks"),
    ("open", "Open an app on the machine — claude, codex, gemini"),
    ("command", "Run one of this project's own commands"),
    ("label", "Put a label on the task this branch is for"),
    ("status", "What is happening right now"),
    ("doctor", "Check the configuration and say what is wrong with it"),
    ("options", "Models and effort levels this agent accepts"),
    ("model", "Choose what answers, for turns sent from here"),
    ("effort", "Choose how hard it thinks"),
    ("pause", "Step aside — the runtime decides on its own"),
    ("resume", "Take the gate back"),
    ("help", "This list"),
)

#: Answered when typed, and kept off the menu. `/to` is what a transition already
#: does from the menu, and one fewer button on a phone is worth more than a
#: second way to the same place; whoever types it still gets it. So is
#: `/review_and_commit`, now that `/commit` offers a project's checks itself.
UNLISTED: tuple[str, ...] = ("to", "review_and_commit")

#: Commands a card of buttons stands for, on the `simple` menu: each button is
#: that command typed.
ACTIONS: tuple[str, ...] = ("status", "pause", "resume", "stop")
AGENT: tuple[str, ...] = ("options", "model", "effort")
GROUPS: tuple[tuple[str, str], ...] = (
    ("actions", "Status, pause, resume or stop, as buttons"),
    ("agent", "This agent's options, model and effort, as buttons"),
)

#: The menu `TELEGRAM_MENU: simple` publishes: what a first setup needs, with
#: the rest a card away. Nothing is gone from it — every command is answered
#: when typed, and `/help` lists them all. `full`, the default, is `COMMANDS`
#: and every prompt of yours.
SIMPLE: tuple[str, ...] = (
    "actions",
    "stop",
    "agent",
    "prompts",
    "commit",
    "open",
    "doctor",
    "help",
)
MENUS: tuple[str, ...] = ("full", "simple")


def reserved_names() -> list[str]:
    """Every name a configured prompt cannot take: the menu's, and the ones
    answered only when typed — a prompt called `to` would never run, because
    `/to` answers first."""
    return [name for name, _ in (*COMMANDS, *GROUPS)] + list(UNLISTED)


#: How the prompt names the seat it is waiting for.
#:
#: Written into the message so that a reply to it carries the seat back. That
#: was meant to be the whole mechanism — nothing remembered between the button
#: and the sentence somebody types — and it is not enough on its own, because a
#: sentence typed without replying arrives looking like any other and goes to
#: the seat that owns the chat. Measured twice, on a message meant for somebody
#: else. So the seat is held for a few minutes as well, and that fallback is
#: what carries this now that the prompt no longer forces a reply.
#: What the opencode bridge puts in front of a message about a provider refusing
#: on a rate limit. Written there, read here — the two files are in this
#: repository and the coupling is between our own words, not somebody's prose.
#:
#: It exists so this side can tell "the quota is gone" from every other thing an
#: agent might say, without matching on a provider's sentence. Those get
#: rephrased; a marker we write does not.
OUT_OF_QUOTA = "\u26d4\ufe0f"

ASK_FOR_TEXT = "Send what to {seat}?"
_ASKED = re.compile(r"^Send what to (\S+)\?")

#: How long a picked seat waits for the sentence that goes with it.
#:
#: Long enough to type a paragraph, short enough that a tap abandoned before
#: lunch is not still holding the next thing said after it.
WAIT_FOR_TEXT_SECONDS = 300

#: How the prompt names the commit it is waiting for a message for.
#:
#: The same shape as `ASK_FOR_TEXT`, and for the same reason: a reply carries
#: the question back, so the sentence somebody types is matched to the proposal
#: it belongs to rather than to whichever was most recent.
ASK_FOR_MESSAGE = "Send the commit message for {handle}?"
_ASKED_MESSAGE = re.compile(r"^Send the commit message for (\S+)\?")

#: The one-shot model that writes the subject line when the commit and default
#: settings name none. Named here rather than in `halyard.commits`, which is
#: deliberately ignorant of runtimes: this is a Claude Code alias, and the
#: channel is what holds the runners.
MESSAGE_MODEL = "sonnet"

#: How long to wait for it. A commit message is one short line; anything slower
#: than this has gone wrong, and the phone should hear that rather than hold.
MESSAGE_TIMEOUT_SECONDS = 120.0

#: The one-shot model each of a project's inspections runs on when neither
#: `HALYARD_INSPECTION_MODEL` nor the inspection's own entry names one — named
#: here for the reason `MESSAGE_MODEL` is. One turn per inspection.
INSPECTION_MODEL = "sonnet"

#: How long one inspection may take of its own time. It reads a whole report and
#: may run what the report says was run — the bound `validate:` has, for the same
#: kind of work. A command it asks to run waits on a tap first, and that wait is
#: not counted: measured on one close, three inspections each spent about two
#: minutes of their ten on cards, and one ran out while it was still reading.
INSPECTION_TIMEOUT_SECONDS = 600.0

#: How often an inspection's clock looks at whether one of its cards is open.
INSPECTION_TICK_SECONDS = 1.0

#: How long its runtime may run the turn in all, cards included: a net under
#: the clock above, for a turn that waits on card after card.
INSPECTION_CEILING_SECONDS = 3600.0

#: How long a reply waits for its project's files to be read. A local
#: repository answers in well under a second, and one that does not costs the
#: record of where the files stood, never the reply.
TREE_TIMEOUT_SECONDS = 5.0

#: How long an inspection or a transition waits for its task's labels. A tracker
#: that has not answered by then leaves them off the envelope; nothing else
#: waits on it.
LABELS_TIMEOUT_SECONDS = 10.0

#: How much of a command's output `halyard monitor` is given: a tall window's worth.
MONITORED_LINES = 100

#: What each chat last heard, each chat's last answer per inspection, and where each
#: piece of work's workflow has got to, with its rounds. Kept per project — see
#: `_kept`.
SAID_FILE = "last-said.json"
RESULTS_FILE = "check-results.json"
#: Where each inspection last read each branch, per project — see
#: `halyard.inspections.shares`.
SHARES_FILE = "inspection-shares.json"
WORKFLOW_FILE = flowing.runs.FILE

#: What a run's older card says once a newer card for the run has taken its
#: place. Only a run's newest card keeps buttons: they carry the workflow's
#: name alone, so on an old card they acted on whatever run was going when they
#: were pressed. See `TelegramChannel._say_about_run`.
RUN_SUPERSEDED = "↪️ <i>This run has a newer card.</i>"
#: What every card of a run says once the run is over.
RUN_DONE = "📋 <i>The run is done.</i>"
RUN_STOPPED = "⏹ <i>The run was stopped.</i>"
#: What a card says when a button on it is pressed after its run was over or
#: replaced: nothing is done, and the card closes.
RUN_EARLIER = "↪️ <i>From an earlier run — /workflow shows the one going now.</i>"
RUN_OVER = "⏹ <i>That run is over.</i>"
#: How long calling a step back waits for what was taking it to end: its command
#: ends within a poll, its inspections when their turns are cancelled. Past this
#: the run goes on, and a step after it finds the command still going.
CALLED_BACK_WITHIN_SECONDS = 30.0

#: How long stopping waits for what this process was running to end. launchd
#: kills a service twenty seconds after asking it to stop, and the requests it
#: holds are given the first five — see `STOPPING_SECONDS` in `__main__`.
ENDED_WITHIN_SECONDS = 10.0
#: What a run's card the last process left open says, closed as this one starts,
#: when the run itself is kept: it goes on, and `/workflow` gives it a card again.
RUN_KEPT = "⏹ <i>Closed — Halyard restarted. The run is kept: /workflow shows it.</i>"


def _local(moment: datetime) -> datetime:
    """A stored UTC time as this machine's clock reads it.

    `last_said` keeps UTC, which is right for a file and wrong for a person: a
    reply that arrived at 23:20 was shown as 20:20, and read as three hours old.
    """
    return moment.astimezone()


def _named(run: flowing.Run) -> str:
    """A run the way a log line or a step's first line names it: its workflow,
    and its own name when it has one — `level3 (run 3f2a9c1e)` — so one run
    can be found by itself, whatever its messages say the work is."""
    return f"{run.workflow} (run {run.ident})" if run.ident else run.workflow


def _counted(number: int, thing: str) -> str:
    """`2 rounds`, `1 round`."""
    return f"{number} {thing}{'' if number == 1 else 's'}"


def _waiting_for_you(run: flowing.Run, limit: flowing.Limit, *, go: bool, on: str) -> str:
    """The card of a run held on what the project allowed: a step that has had
    its rounds, or a flow through its phases.

    Said as the person's decision it is. A held run's card read like any other
    run's line, and a round limit reached at night was found the next morning
    by typing `/workflow`. What it offers is said in the words its buttons use.
    """
    if limit.phases:
        used = f"it has been through the {_counted(limit.allowed, 'phase')} it allows"
        would, again = f"phase {limit.would_be} of {limit.allowed}", "one more phase"
    else:
        used = f"{html.escape(limit.step)} has had its {_counted(limit.allowed, 'round')}"
        would, again = f"round {limit.would_be} of {limit.allowed}", "one more round"
    lines = [f"⛔ <b>{html.escape(run.workflow)}</b> is waiting for you — {used}."]
    if limit.by and limit.said:
        lines.append(
            f"<b>{html.escape(limit.by)}</b> said <b>{html.escape(limit.said)}</b>, "
            f"which would be {would}."
        )
    else:
        lines.append(f"Going on would be {would}.")
    choices = [
        *([again] if go else []),
        *([f"on to <b>{html.escape(on)}</b>"] if on else []),
        "another step",
    ]
    lines.append(f"Choose: {', '.join(choices)}, or stop.")
    if run.ident:
        lines.append(f"run <code>{html.escape(run.ident)}</code>")
    return "\n".join(lines)


def _waiting_on_a_fix(run: flowing.Run, step: str, *, go: bool, on: str) -> str:
    """The card of a run whose step reached nobody: two sessions with the
    agent's name, a paused gate, a session that is not there — something a
    person puts right, and then a choice of how the run goes on.

    Said as the wait it is. A step that reached nobody stopped its run under
    the line any stop has, which read as a run that had ended rather than one
    waiting for somebody. What it offers is said in the words its buttons use.
    """
    lines = [
        f"⛔ <b>{html.escape(run.workflow)}</b> is waiting for you — {html.escape(run.stopped)}."
    ]
    choices = [
        *([f"<b>{html.escape(step)}</b> again"] if go else []),
        *([f"on to <b>{html.escape(on)}</b>"] if on else []),
        "another step",
    ]
    lines.append(f"Once that is put right, choose: {', '.join(choices)}, or stop.")
    if run.ident:
        lines.append(f"run <code>{html.escape(run.ident)}</code>")
    return "\n".join(lines)


def _past_the_limit(limit: flowing.Limit, step: str) -> str:
    """The button that sends a held run on past its limit, naming what it sends:
    `▶️ develop_x round 3 of 2`, `↻ Phase 4 of 3 at discover`."""
    if limit.phases:
        return f"↻ Phase {limit.would_be} of {limit.allowed} at {step}"
    return f"▶️ {step} round {limit.would_be} of {limit.allowed}"


def _rename_one(seat: Seat) -> str:
    """What to do about a name several sessions have, in a sentence."""
    return f"Rename or delete the one {seat.label} should not use."


def _seat_name(seat: Seat | None) -> str:
    """A seat the way a sentence names it: `drv (driver)`, or just `drv`."""
    if seat is None:
        return ""
    return f"{seat.label} ({seat.role.value})" if seat.role else seat.label


def _seat_being_asked_for(text: str) -> str | None:
    """The seat named by one of our own prompts, or None if this is not one."""
    found = _ASKED.match((text or "").strip())
    return found.group(1) if found else None


def _is_our_own_prompt(text: str) -> bool:
    """Whether this text is something Halyard said, not something somebody typed.

    Every one of these is a question with a forced reply, so it sits in the
    chat looking exactly like a message — and a client anchoring a menu to the
    nearest message can hand one back as the thing to forward. It happened:
    an agent was sent "Send what to nav?" and answered that it did not
    understand.

    A slash command is included for the same reason and was already special
    cased at one call site. There is no message worth forwarding that begins
    with one.
    """
    said = (text or "").strip()
    if not said:
        return False
    return (
        said.startswith("/")
        or _seat_being_asked_for(said) is not None
        or _commit_being_asked_for(said) is not None
    )


def _commit_being_asked_for(text: str) -> str | None:
    """The proposal named by one of our own prompts, or None."""
    found = _ASKED_MESSAGE.match((text or "").strip())
    return found.group(1) if found else None


def _default_clock() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class _Lines:
    """What a project's commands run as, once the task's labels are in them."""

    #: Each command's line, filled. Empty when one could not be.
    lines: dict[str, str]
    #: The first label group a command takes a value from and nothing gave one.
    missing: str = ""
    #: The command that takes it.
    needing: str = ""
    #: The task the branch is for, when it names one that could be reached.
    task: int | None = None


@dataclass(frozen=True)
class _Asked:
    """A value a command asked for, answered by the next message in its chat."""

    project: str
    #: The command, or the list of commands, it is for.
    command: str
    #: What it asked for — `task` in `{input.task}`.
    name: str
    #: What was already given for the same run.
    values: dict[str, str]


@dataclass(frozen=True)
class StepRounds:
    """A workflow step's rounds: the ones it has had, how many it may, and how
    to count the one on its way once the seat takes it — and which step of which
    run it is, for the inspections it runs to be kept against."""

    before: tuple[flowing.Round, ...]
    allowed: int
    #: Counts the round when the step gets there — a turn carrying it starts in
    #: the seat's session, or, for a runtime that never says so, the session
    #: takes it — and from then the run waits on the seat. Which round, or 0
    #: when it was counted already or the run no longer sends the step.
    count: Callable[[str], Awaitable[int]]
    #: The run, as `workflow_steps` knows it, the step's name, and its phase
    #: when it is one of a flow's phase steps.
    run: str = ""
    step: str = ""
    phase: int | None = None
    #: Whether the run still sends the step — not once it was stopped or
    #: steered elsewhere — and what the run is told, with why, when the step
    #: reached nobody, or its turn ended without an answer — and, with who,
    #: when somebody stopped its turn before it answered.
    still: Callable[[], Awaitable[bool]] | None = None
    missed: Callable[[str], Awaitable[None]] | None = None
    failed: Callable[[str], Awaitable[None]] | None = None
    stopped: Callable[[str], Awaitable[None]] | None = None
    #: With who, when the step was waiting behind a turn somebody stopped,
    #: and went with it before it reached its seat.
    dropped: Callable[[str], Awaitable[None]] | None = None


@dataclass(frozen=True)
class _SessionTarget:
    """A resolved session together with the runtime that owns it.

    Keeping these together matters. A session id is only meaningful to its
    runtime: handing a Codex id to Claude Code produces the very plausible
    "No conversation found" error that hid this boundary leak.
    """

    session_id: str
    project: str
    cwd: str | None
    runner: AgentRunner


def _phase_named(typed: str) -> tuple[int | None, str]:
    """`phase 2` at the start of what followed a step's name, and the rest.

    Only a whole number of at least one reads as a phase; anything else is the
    note it always was.
    """
    word, _, rest = typed.strip().partition(" ")
    number, _, after = rest.strip().partition(" ")
    if word.casefold() == "phase" and number.isdigit() and int(number) >= 1:
        return int(number), after.strip()
    return None, typed


def parse_destination(value: str | None) -> tuple[str, int | None] | None:
    """Read `chat_id` or `chat_id:thread_id` into where a message goes.

    One syntax for both shapes a group can take: a chat of its own, or a forum
    topic inside a shared one. Which you want is a matter of how you like your
    phone organised, and not something the code should have an opinion about.
    """
    if not value:
        return None
    chat, _, thread = value.rpartition(":")
    if chat and thread.isdigit():
        return chat, int(thread)
    return value, None


@dataclass(frozen=True)
class _Landing:
    """What waits on one message reaching a seat: a workflow's step.

    `started` is asked as a turn carrying it starts in the seat's session —
    its round counts, and the run waits on the seat from then — and answers
    whether it still goes. `accepted` is told when the session took it, for a
    runtime that never says when a turn starts. `refused` is told, with why,
    when it reached nobody, `failed` when its turn ended without an answer,
    `stopped`, with who, when somebody stopped its turn before it answered,
    and `dropped`, with who, when it was waiting behind a turn somebody
    stopped and went with it. `wanted` says whether the run still sends it. A
    message from anywhere else has nothing waiting on it.
    """

    started: Callable[[], Awaitable[bool]] | None = None
    accepted: Callable[[], Awaitable[object]] | None = None
    refused: Callable[[str], Awaitable[None]] | None = None
    failed: Callable[[str], Awaitable[None]] | None = None
    stopped: Callable[[str], Awaitable[None]] | None = None
    dropped: Callable[[str], Awaitable[None]] | None = None
    wanted: Callable[[], Awaitable[bool]] | None = None

    async def missed(self, why: str) -> None:
        """Say it reached nobody, to whatever waits on it. Best-effort: the
        chat has been told already, and this must not stop that."""
        await self._tell(self.refused, why, "reached nobody")

    async def ended(self, why: str) -> None:
        """Say its turn ended without an answer, to whatever waits on it."""
        await self._tell(self.failed, why, "ended without an answer")

    async def halted(self, who: str) -> None:
        """Say somebody stopped its turn before it answered."""
        await self._tell(self.stopped, who, "was stopped")

    async def dropped_by(self, who: str) -> None:
        """Say it went with a turn somebody stopped, before it reached anyone."""
        await self._tell(self.dropped, who, "was dropped")

    async def still(self) -> bool:
        """Whether whatever waits on it still wants it sent."""
        return self.wanted is None or await self.wanted()

    @staticmethod
    async def _tell(told: Callable[[str], Awaitable[None]] | None, why: str, what: str) -> None:
        if told is None:
            return
        try:
            await told(why)
        except Exception:
            logger.exception("Could not say that a message %s", what)


@dataclass
class _Command:
    """A project's command while it runs, and how it ended until the project's
    next one starts. What `halyard monitor` shows."""

    name: str
    line: str
    limit: float
    started: float = field(default_factory=time.monotonic)
    output: commands_running.Output = field(default_factory=commands_running.Output)
    #: `passed`, `failed` or `not run`, once it has ended, and how long it took.
    ended: str | None = None
    took: float = 0.0


@dataclass
class _Underway:
    """A workflow step on its way: the task taking its transition — its
    commands, its inspections, its message — and which step, to which seat."""

    task: asyncio.Task
    step: str
    seat: str


class _SeatDelivery:
    """The channel's side of `transitions.Delivery`: the path `/to` takes.

    So a transition lands where a person would have sent it by hand, and both chats
    say so, the way they do for `/to`. `landing` is what waits on it getting
    there — see `_Landing` — and `handed` says whether it has gone that far.
    """

    def __init__(
        self,
        channel: TelegramChannel,
        actor: str,
        chat_id: str,
        thread_id: int | None,
        landing: _Landing | None = None,
        status: StepStatus | None = None,
    ) -> None:
        self._channel = channel
        self._actor = actor
        self._chat_id = chat_id
        self._thread_id = thread_id
        self._landing = landing
        #: A workflow step's line on its run's card — see `StepStatus`.
        self._status = status
        self.handed = False

    async def to_seat(self, label: str, text: str) -> None:
        if self._landing is not None and not await self._landing.still():
            # The run stopped sending it while it was prepared: nothing goes,
            # and whoever stopped it says so.
            logger.info("A step for %s was not handed on: its run no longer sends it", label)
            return
        self.handed = True
        if self._status is not None:
            await self._status.on_its_way(label)
        await self._channel._forward_to_seat(
            f"{label} {text}",
            self._actor,
            self._chat_id,
            self._thread_id,
            landing=self._landing,
            preserve_on_failure=self._landing is None,
        )


def _reads(count: int) -> str:
    """`1 read`, `2 reads`."""
    return f"{count} read{'s' if count != 1 else ''}"


def _why_it_did_not_run(resolution: ApprovalResolution) -> str:
    """What became of the card of a read that did not run, in a few words."""
    if resolution.reason is ResolutionReason.ENDED:
        return "still waiting for approval when the inspection ended"
    if resolution.reason in (ResolutionReason.TIMEOUT, ResolutionReason.EXPIRED):
        return "expired before anybody answered"
    if resolution.reason is ResolutionReason.SHUTDOWN:
        return "denied as Halyard stopped"
    by = resolution.decided_by
    return f"denied by {by}" if by else "denied"


def _card_decided(request: ApprovalRequest, resolution: ApprovalResolution) -> inspecting.Decided:
    """What the gate made of a read an inspection asked for, from its card."""
    if resolution.allowed:
        by = resolution.decided_by
        stopped, detail = None, f"allowed by {by}" if by else "allowed"
    else:
        stopped = (
            inspecting.Outcome.ENDED
            if resolution.reason is ResolutionReason.ENDED
            else inspecting.Outcome.EXPIRED
            if resolution.reason in (ResolutionReason.TIMEOUT, ResolutionReason.EXPIRED)
            else inspecting.Outcome.DENIED
        )
        detail = _why_it_did_not_run(resolution)
    return inspecting.Decided(
        ref=request.tool_use_id or "",
        tool=request.tool,
        what=request.command_full,
        stopped=stopped,
        detail=detail,
    )


def _last_line(said: str | None, most: int = 200) -> str:
    """The last line with something on it, cut to fit in a sentence: why a
    message reached nobody, as the run it stops says it."""
    lines = (line.strip() for line in reversed((said or "").splitlines()))
    line = next((line for line in lines if line), "")
    return line if len(line) <= most else line[: most - 1] + "…"


def _files_of(said: last_said.Said | None) -> frame.Tree | None:
    """Where the files stood when a reply came in, if that was recorded."""
    if said is None or not said.content:
        return None
    return frame.Tree(head=said.head or "?", content=said.content)


def _ended(result: commands_running.Result, command: commands_offered.Command) -> str:
    """How a command ended, in a word or two: passed, failed, or not run."""
    return commands_running.outcome(result, command.not_run)


@dataclass
class _Inspection:
    """An inspection's turn while it runs: what it is, where its answer is going,
    and the task running it — which is what Stop cancels."""

    name: str
    destination: tuple[str, int | None]
    turn: asyncio.Future
    #: Who pressed Stop, once somebody has.
    stopped_by: str | None = None
    #: What it runs for: a workflow run's card key, for a step's inspection —
    #: so calling the step back can stop it. Empty for any other.
    about: str = ""
    #: Every id its turn runs under: the one chosen here, and the one its
    #: runtime gave it, where that is another — a Codex thread, an opencode
    #: session. A card's request carries the runtime's.
    sessions: set[str] = field(default_factory=set)
    #: The cards it opened, in order, so what became of each can be said when
    #: it ends.
    cards: list[ApprovalRequest] = field(default_factory=list)
    #: The calls the gate let through or refused with nobody asked, in order.
    uncarded: list[inspecting.Decided] = field(default_factory=list)
    #: What its runtime reports it called, as the turn goes.
    calls: Calls = field(default_factory=Calls)


class _Inspecting:
    """The channel's side of `inspections.Asker`: a runtime's turn, known by its id.

    Each turn starts under an id chosen here, kept with what the inspection is
    and where its answer is going for as long as it runs. A command the
    inspection asks to run is then a card that says which inspection wants it,
    in the chat the answer is headed for — rather than one from a session nobody
    has seen, in whichever chat an unknown session falls to. The card can stop
    the inspection.

    When the turn ends, however it ends, every card it still has open is denied
    and closed: what it asked for can no longer run. What it read is kept for
    `trace` — what its runtime reported, merged with what the gate made of each
    call — which makes this `inspections.Gated`.
    """

    def __init__(
        self,
        channel: TelegramChannel,
        destination: tuple[str, int | None],
        project: str | None = None,
        about: str = "",
        status: StepStatus | None = None,
    ) -> None:
        self._channel = channel
        self._destination = destination
        self._project = project
        self._about = about
        #: A workflow step's line on its run's card, counting the inspections
        #: that have answered — see `StepStatus`.
        self._status = status
        #: What each finished turn read, by the id the turn was asked under,
        #: until `trace` hands it over.
        self._traces: dict[str, inspecting.Trace] = {}

    def trace(self, session_id: str) -> inspecting.Trace:
        """What the turn asked under `session_id` read, and what became of each read."""
        return self._traces.pop(session_id, None) or inspecting.Trace()

    async def ask(
        self,
        text: str,
        *,
        timeout: float = 180.0,
        model: str | None = None,
        cwd: Path | None = None,
        name: str | None = None,
        edits: bool = True,
        session_id: str | None = None,
        effort: str | None = None,
    ) -> str | None:
        if self._status is not None:
            await self._status.inspecting()
        try:
            return await self._asked(
                text,
                timeout=timeout,
                model=model,
                cwd=cwd,
                name=name,
                edits=edits,
                session_id=session_id,
                effort=effort,
            )
        finally:
            # Answered, unmeasured, stopped: it is one fewer to wait for.
            if self._status is not None:
                await self._status.inspection_answered()

    async def _within(self, running: _Inspection, budget: float) -> str | None:
        """The turn's answer, or None once it has used `budget` seconds of its
        own time and been stopped.

        Its own time leaves out every stretch one of its cards spends open: the
        inspection is waiting on a person then, not working, and a slow tap
        should not cost it its answer. Looked at every `INSPECTION_TICK_SECONDS`.
        A Stop, or the caller giving up, still ends the turn at once.
        """
        loop = asyncio.get_running_loop()
        spent, last = 0.0, loop.time()
        try:
            while spent < budget:
                wait = max(min(INSPECTION_TICK_SECONDS, budget - spent), 0.001)
                try:
                    return await asyncio.wait_for(asyncio.shield(running.turn), timeout=wait)
                except TimeoutError:
                    pass
                now = loop.time()
                if not await self._channel._waiting_on_a_person(running.sessions):
                    spent += now - last
                last = now
        except asyncio.CancelledError:
            if not running.turn.done():
                running.turn.cancel()
            raise
        running.turn.cancel()
        with contextlib.suppress(BaseException):
            await running.turn
        logger.warning("Inspection %s used its %.0fs; giving up on it", running.name, budget)
        return None

    async def _asked(
        self,
        text: str,
        *,
        timeout: float,
        model: str | None,
        cwd: Path | None,
        name: str | None,
        edits: bool,
        session_id: str | None,
        effort: str | None,
    ) -> str | None:
        # On the runtime the inspection's model belongs to, asked per turn: one
        # transition's inspections can each name a model of their own.
        runner = self._channel._one_shot_for(model)
        if runner is None:
            logger.warning(
                "Inspection %s did not run: nothing here can take a turn on %s", name, model
            )
            return None
        # The inspection's own id when it chose one, so its record and its
        # tokens are found by the same key.
        session = session_id or str(uuid.uuid4())
        label = name or "inspection"
        registry = self._channel._registry
        sessions = {session}

        def own(ident: str) -> None:
            # Marked before the turn begins, so nothing it says is taken for
            # an agent's — under the id the runtime runs it by, which is not
            # always the one chosen here. Kept with the inspection too: its
            # cards carry that id.
            sessions.add(ident)
            if registry is not None:
                registry.mark_own(ident, label)

        own(session)
        found = self._channel._repositories.get(self._project or "")
        work = await self._channel._work_item(found) if found is not None else None
        calls = Calls()
        running = _Inspection(
            label,
            self._destination,
            asyncio.ensure_future(
                runner.ask(
                    text,
                    # The runtime's own bound is only a net: the inspection's
                    # time is kept below, without the waits on its cards.
                    timeout=max(timeout, INSPECTION_CEILING_SECONDS),
                    model=model,
                    cwd=cwd,
                    edits=edits,
                    session_id=session,
                    purpose=f"inspect {name}" if name else "inspect",
                    project=self._project,
                    work=work,
                    effort=effort,
                    started=own,
                    calls=calls,
                )
            ),
            about=self._about,
            sessions=sessions,
            calls=calls,
        )
        self._channel._inspecting[session] = running
        logger.info("Inspection %s runs as session %s", running.name, session)
        try:
            return await self._within(running, timeout)
        except asyncio.CancelledError:
            if running.stopped_by is None:
                raise
            raise inspecting.StoppedError(f"stopped by {running.stopped_by}") from None
        finally:
            self._channel._inspecting.pop(session, None)
            # Answered, out of time, failed or stopped: a card still open asks
            # for a read nothing will run now.
            try:
                self._traces[session] = await self._channel._inspection_ended(running)
            except Exception:
                logger.exception("Could not close the cards of inspection %s", running.name)


class _Keeping:
    """The channel's side of `inspections.Keeper`: a finished inspection run into
    the database, with the project, the work and — for a workflow's step — the
    step it ran for. Only made when `keep_inspections` is on; nothing that fails,
    and nothing that holds anybody up."""

    def __init__(
        self,
        channel: TelegramChannel,
        *,
        project: str,
        work: str | None,
        counted: StepRounds | None = None,
    ) -> None:
        self._channel = channel
        self._project = project
        self._work = work
        self._counted = counted

    async def keep(self, kept: inspecting.Kept) -> None:
        """Written off to one side, as a label is: the answer is on its way to
        somebody, and a row in a database shares its file with the audit log,
        which may be writing. Nothing waits for it."""
        from halyard.agents import registry

        database = self._channel._database
        if database is None:
            return
        step = self._counted
        write = asyncio.to_thread(
            partial(
                inspecting.record.keep,
                database,
                kept,
                project=self._project,
                work=self._work,
                # Each run's own: one transition's inspections can each name a
                # model, and the model is what says which runtime ran it.
                runtime=registry.for_model(kept.model),
                workflow_run=step.run or None if step else None,
                step=step.step or None if step else None,
                phase=step.phase if step else None,
                round=len(step.before) + 1 if step else None,
            )
        )
        self._channel._detach(write, f"keep inspection {kept.name}")


class _Progress:
    """How one command is getting on, in one message rewritten as it goes.

    It was a new message every 45 seconds, and Telegram rang for each: a suite
    that ran forty minutes rang fifty times, once per percentage it printed. An
    edit rings for nobody, so the rest rewrite the first, and the first goes out
    silently unless `TELEGRAM_QUIET_STATUS` is off. What comes after the command
    is a message of its own, sent as any other.
    """

    def __init__(self, api, chat_id: str, thread_id: int | None, *, silent: bool) -> None:
        self._api = api
        self._chat_id = chat_id
        self._thread_id = thread_id
        self._silent = silent
        self._message_id: int | None = None
        self._said = ""
        self._lock = asyncio.Lock()

    async def say(self, text: str) -> None:
        """Never raises: a line that could not be shown holds up no command.
        Nothing is sent when the text is what the message says already, since
        Telegram refuses an edit that changes nothing."""
        async with self._lock:
            if text == self._said:
                return
            try:
                if self._message_id is None:
                    sent = await self._api.send_message(
                        self._chat_id, text, message_thread_id=self._thread_id, silent=self._silent
                    )
                    self._message_id = int(sent["message_id"])
                else:
                    await self._api.edit_message_text(self._chat_id, self._message_id, text)
            except Exception:
                logger.debug("Could not say how a command is getting on", exc_info=True)
                return
            self._said = text


class _Running:
    """The channel's side of `transitions.Runner`: a project command, run where the
    project is, with how it is getting on said in the chat the transition came from.

    The command says for itself that it started and how it ended, in the log —
    see `commands.running`. What this adds is what only the channel can: the
    chat that is waiting sees it move.
    """

    def __init__(
        self,
        channel: TelegramChannel,
        path: Path,
        chat_id: str,
        thread_id: int | None,
        project: str = "",
        status: StepStatus | None = None,
        ran_for: commands_journal.RanFor | None = None,
    ) -> None:
        self._channel = channel
        self._project = project
        self._path = path
        self._chat_id = chat_id
        self._thread_id = thread_id
        #: A workflow step's line on its run's card. With one, how the command
        #: is getting on is said there — its time even when it prints nothing —
        #: rather than in a message of its own every 45 seconds.
        self._status = status
        #: The transition, the step or the commit option its commands are for,
        #: kept with how each one ended.
        self._ran_for = ran_for

    async def run(self, command: commands_offered.Command) -> commands_running.Result:
        loop = asyncio.get_running_loop()
        status = self._status
        if status is not None:
            await status.running(command.name)
        told = _Progress(
            self._channel._api,
            self._chat_id,
            self._thread_id,
            silent=self._channel._quiet_status,
        )

        def progress(seconds: float, latest: str) -> None:
            if status is not None:
                status.printed(latest)
                return
            asyncio.run_coroutine_threadsafe(
                told.say(
                    f"… <b>{html.escape(command.name)}</b> "
                    f"{self._channel._elapsed(seconds)} — "
                    f"<code>{html.escape(latest[:150])}</code>"
                ),
                loop,
            )

        return await self._channel._command_run(
            self._project,
            command,
            self._path,
            ran_for=self._ran_for,
            timeout=self._channel._limit_for(self._project, command.name),
            on_progress=progress,
        )


class TelegramChannel:
    """Puts approvals in a chat and brings the answers back."""

    def __init__(
        self,
        *,
        api: TelegramApi,
        store: ApprovalStore,
        audit: AuditLog,
        chat_id: str,
        question_store: QuestionStore | None = None,
        authorized_user_ids: frozenset[str],
        clock: Clock = _default_clock,
        poll_retry_seconds: float = POLL_RETRY_SECONDS,
        gate: Gate | None = None,
        project: str = "unknown",
        navigator_chat_id: str | None = None,
        driver_chat_id: str | None = None,
        registry: SessionRegistry | None = None,
        runner=None,
        runners: dict[str, object] | None = None,
        seats: list[Seat] | None = None,
        session_names: dict[Role, str] | None = None,
        prompts: Mapping[str, str] | None = None,
        #: Which menu Telegram is given: `full`, every command, or `simple`.
        #: See `SIMPLE`. Anything else is `full`, said in the log.
        menu: str = "full",
        #: Whether what only says how something is getting on arrives without
        #: a sound. See `Settings.telegram_quiet_status`.
        quiet_status: bool = True,
        repositories: Mapping[str, Project] | None = None,
        forge_tokens: Mapping[str, str] | None = None,
        #: Where the last thing said in each chat is kept, so `/forward`
        #: survives a restart. None disables it: nothing else depends on it.
        said_path: Path | None = None,
        #: The database the audit log and turn usage share, where a finished
        #: workflow run is kept for reading later. None keeps none.
        database: Path | None = None,
        #: Whether every inspection run is kept there too, text and all. Off
        #: unless asked for — see `Settings.keep_inspections`.
        keep_inspections: bool = False,
        #: The model inspections run on, and how hard it thinks, unless a
        #: project's own entry for an inspection says otherwise. What it leaves
        #: unsaid is `INSPECTION_MODEL`, at the runtime's own effort.
        inspection_model: ModelChoice | None = None,
        #: The model Halyard's own one-shot turns run on — the commit message —
        #: and how hard it thinks. What it leaves unsaid is `MESSAGE_MODEL`, at
        #: the runtime's own effort.
        default_model: ModelChoice | None = None,
        #: Commit wording alone. Unset fields inherit `default_model`.
        commit_model: ModelChoice | None = None,
        #: Each runtime's own availability-check context, by runtime name — see
        #: `RuntimeSpec.check_context`. Asked only when a seat's session cannot
        #: be found, to say *why*; each check is handed its own and nobody else's.
        check_contexts: Mapping[str, Mapping[str, object]] | None = None,
    ) -> None:
        self._api = api
        self._check_contexts = {name: dict(c) for name, c in (check_contexts or {}).items()}
        self._gate = gate or Gate()
        self._project = project
        self._store = store
        self._audit = audit
        self._chat_id = chat_id
        self._said_path = said_path
        self._database = database
        self._keep_inspections = keep_inspections
        self._inspection_model = (inspection_model or ModelChoice()).over(
            ModelChoice(INSPECTION_MODEL)
        )
        self._default_model = (default_model or ModelChoice()).over(ModelChoice(MESSAGE_MODEL))
        self._commit_model = commit_model or ModelChoice()
        # Two seats and a default. A role with nowhere of its own falls back to
        # the main chat, so an existing single-chat setup keeps working
        # untouched by any of this.
        self._routes = {
            Role.NAVIGATOR: parse_destination(navigator_chat_id),
            Role.DRIVER: parse_destination(driver_chat_id),
        }
        # Four groups where there used to be two: a navigator and a driver for
        # each runtime. Which one a card belongs to is (role, runtime), and
        # both halves already travel with the request — the hook says what the
        # session is called and `agent_id` says what ran it. Nothing is chosen
        # at the moment of sending; the configuration decides, as it did
        # before, and there is simply more of it.
        self._seats = list(seats or [])
        # Each project as configured — where its code is, and what has to pass
        # before a commit is offered from it. Empty is a fine state: `/commit`
        # then says it does not know rather than guessing, and every other
        # command is unaffected.
        self._repositories = dict(repositories or {})
        self._registry = registry
        # One runner per runtime, shared by every seat that uses it.
        self._runners = dict(runners or {})
        self._runner = runner or next(iter(self._runners.values()), None)
        self._session_names = session_names or {}
        # Sentences somebody says often enough to want a name for. Configured,
        # so changing the wording of one is editing a file rather than waiting
        # for a release.
        self._prompts = dict(prompts if prompts is not None else configured_prompts.DEFAULTS)
        if menu not in MENUS:
            logger.warning("TELEGRAM_MENU %r is not one of %s; using full", menu, ", ".join(MENUS))
        self._menu_kind = menu if menu in MENUS else "full"
        self._quiet_status = quiet_status
        self._sending: set[asyncio.Task] = set()
        #: The ones of those putting a message into an agent's session, which
        #: stopping leaves alone — see `_end_what_is_running`.
        self._delivering: set[asyncio.Task] = set()
        #: Each run's step line, by the run's card key — one at a time, the
        #: step it is on. See `StepStatus`.
        self._statuses: dict[str, StepStatus] = {}
        # Who pressed a seat button and has not yet said what to send. Keyed by
        # the person as well as the chat: in a group, somebody else typing must
        # not be swept into a hand-off they did not ask for.
        self._recipients: dict[tuple[str, int | None, str], tuple[str, datetime]] = {}
        self._authorized = authorized_user_ids
        self._clock = clock
        #: For reaching an issue tracker: each forge's token, by forge name.
        #: One absent means `/label` says so for that forge and nothing else
        #: notices.
        self._forge_tokens = dict(forge_tokens or {})
        #: Which command is running in which project, so a second one is
        #: refused rather than started on top of it.
        self._working: dict[str, str] = {}
        #: How to end the command running in each project — `/stop`.
        self._stops: dict[str, threading.Event] = {}
        #: The command each project is running, or the last one it ran.
        self._commands: dict[str, _Command] = {}
        #: The workflow steps on their way, by their run's card key, so one can
        #: be called back — see `_call_back`.
        self._underway: dict[str, _Underway] = {}
        #: The workflow step whose turn went into each session last, by session
        #: id, so `/stop` there can stop that step's run too — see `_stop_turn`.
        self._step_turns: dict[str, _Landing] = {}
        #: The session each seat's last message went to, by seat label: a reply
        #: from there is that seat's even while its name is on two sessions —
        #: see `_astray`.
        self._sent_to: dict[str, str] = {}
        #: How often `/stop` stopped a turn in each session, and who did last,
        #: by session id — so a message dropped from behind that turn can say
        #: who stopped it.
        self._stopped_in: dict[str, tuple[int, str]] = {}
        #: Labels somebody picked for a command, by project and work item — the
        #: value it runs with when the task could not be given the label, or
        #: before the tracker says it has it. Gone on a restart: the task is
        #: where a pick is kept for good.
        self._picked: dict[tuple[str, str], dict[str, str]] = {}
        #: A value a command asked for, by the chat and thread it was asked in,
        #: with when — the next message there answers it, for a few minutes.
        self._inputs: dict[tuple[str, int | None], tuple[_Asked, datetime]] = {}
        #: Commits proposed and not yet answered. Owned by `halyard.commits`,
        #: which is where taking-once and going-stale are decided.
        self._proposals = commits.Proposals(self._clock)
        self._poll_retry_seconds = poll_retry_seconds
        # The chat is remembered alongside the message, because a card that
        # was routed to a seat has to be edited in that seat. Keeping only
        # the message id means editing against the wrong chat, which fails
        # quietly and leaves live-looking buttons on a settled question.
        #: Open cards, by handle: the request, the message, the chat it is
        #: in, and the forum topic within it. The topic used to be worked
        #: out at send time and thrown away, so a reply to a button had to
        #: derive the destination again — and could disagree with where the
        #: card actually is.
        self._open: dict[str, tuple[ApprovalRequest, int, str, int | None]] = {}
        #: The inspections running now, by the session id each was started
        #: under: what the inspection is, where its answer is headed — which is
        #: where a command it asks to run goes — and how to stop it. See
        #: `_Inspecting`.
        self._inspecting: dict[str, _Inspection] = {}
        # Questions are held apart from approvals: a different store answers
        # them, and their button carries an option index rather than allow/deny.
        # Same shape otherwise — handle to (request, message id, chat).
        self._question_store = question_store
        self._open_questions: dict[str, tuple[QuestionRequest, int, str]] = {}
        #: The options ticked so far on a question that takes several picks,
        #: by its handle, until Done answers it.
        self._picked: dict[str, set[int]] = {}
        #: Every card with buttons this channel sent, and how each one closes.
        #: See `CardDesk`. The maps above say what a button answers; this says
        #: whether its card is still open, and closes it. Written down in the
        #: database as well, so a restart closes what this process left open.
        self._desk = CardDesk(api, clock, shelf=Shelf(database) if database else None)
        self._poller: asyncio.Task | None = None
        self._offset: int | None = None
        # Which chat the command being handled came from, so a listing can mark
        # the seat you are already standing in.
        self._here: str = ""

    @property
    def name(self) -> str:
        return "telegram"

    def _menu(self) -> tuple[tuple[str, str], ...]:
        """The menu Telegram publishes: every command and prompt, or on
        `simple` the few a first setup needs, with the rest a card away."""
        if self._menu_kind == "simple":
            described = dict((*COMMANDS, *GROUPS))
            return tuple((name, described[name]) for name in SIMPLE)
        return self._everything()

    def _everything(self) -> tuple[tuple[str, str], ...]:
        """Every command this bot answers: the built-in ones, then yours —
        what `/help` lists whichever menu is published, so a command off the
        menu is never one nobody can find."""
        return (
            COMMANDS
            + GROUPS
            + tuple(
                (name, configured_prompts.describe(text)) for name, text in self._prompts.items()
            )
        )

    async def start(self) -> None:
        await self._api.open()
        # Read before any card of this process is sent, so none of its own is
        # taken for one the last process left open — and the runs with them,
        # before anything here moves one. Dealt with off to one side:
        # answering is what starting is for.
        left = await self._desk.left_over()
        runs = await asyncio.to_thread(self._runs_left)
        # Registered so they appear when somebody types `/`. Best-effort: the
        # bot answers every one of these whether Telegram knows about them or
        # not, and a control plane that would not start because a menu could
        # not be published would be trading the thing for the label on it.
        try:
            await self._api.set_my_commands(self._menu())
        except Exception:
            logger.warning("Could not register the command list with Telegram", exc_info=True)
        self._poller = asyncio.create_task(self._poll_forever(), name="telegram-poll")
        if left or any(run.sending_to for _, _, run in runs):
            self._detach(self._after_restart(left, runs), "picking up after a restart")

    def _runs_left(self) -> list[tuple[Project, str, flowing.Run]]:
        """Every run not finished, in a project this configuration has: the
        project, the work it is counted against, the run."""
        if self._said_path is None:
            return []
        places = {}
        for found in self._repositories.values():
            kept = self._kept_for(found.name, WORKFLOW_FILE)
            if kept is not None and found.workflows.flows:
                places[kept.parent.name] = found
        return [
            (places[project], work, run)
            for project, work, run in flowing.going(self._said_path.parent / "projects")
            if project in places
        ]

    async def working(self) -> list[str]:
        """What stopping this process now would cut short, a line for each:
        the workflow runs that are going, what it is running itself, and the
        turns it started in an agent's session. Empty when it is idle.

        A run waiting for a reply counts: one given while nothing serves is
        never heard, and the run waits for it for good. One stopped for a
        person does not — it is kept, and waits the same either way.
        """
        found = []
        for project, _, run in await asyncio.to_thread(self._runs_left):
            if run.stopped:
                continue
            flow = project.workflows.flows.get(run.workflow) or ()
            step = f", {flow[run.step]}" if run.step < len(flow) else ""
            where = (
                f"waiting for {run.waiting_for}"
                if run.waiting
                else f"on its way to {run.sending_to or 'the next agent'}"
            )
            found.append(f"workflow {run.workflow} in {project.name}{step}: {where}")
        found += sorted({task.get_name() for task in self._sending if not task.done()})
        found += sorted({f"inspection {running.name}" for running in self._inspecting.values()})
        for seat in self._seats:
            session, runner = self._sent_to.get(seat.label), self._runner_for(seat)
            if session and runner is not None and runner.busy(session):
                found.append(f"a turn in {seat.label}")
        return found

    def commands_seen(self) -> list[dict]:
        """Each project's command, with the last of what it printed: the one it
        is running, or the last one it ran. Masked as everything else is that
        leaves this process."""
        now, mask = time.monotonic(), Redactor()
        return [
            {
                "project": project,
                "command": seen.name,
                "line": mask.redact(seen.line).text,
                "seconds": seen.took if seen.ended else now - seen.started,
                "limit": seen.limit,
                "quiet": now - (seen.output.printed_at or seen.started),
                "ended": seen.ended,
                "output": mask.redact(seen.output.tail(MONITORED_LINES)).text.splitlines(),
            }
            for project, seen in self._commands.items()
        ]

    async def _after_restart(
        self, left: list[Kept], runs: list[tuple[Project, str, flowing.Run]]
    ) -> None:
        """Take up what the last process left: its steps on their way, and its cards.

        A step on its way when that process stopped never got there — its
        commands, its inspections and the message went with the process — so
        its run stops, the step ready to send again, rather than waiting for a
        reply nothing was asked for. A run's card left open closes saying the
        run is kept, where it is; any other card closes as `CardDesk` closes
        those. See `close_left_over`.
        """
        cut_short: set[str] = set()
        for found, work, run in runs:
            where = self._kept_for(found.name, WORKFLOW_FILE)
            if not run.sending_to or where is None:
                continue
            flow = found.workflows.flows.get(run.workflow) or ()
            step = flow[run.step] if run.step < len(flow) else "its step"
            reason = f"{step} was interrupted before it reached {run.sending_to}: Halyard restarted"
            # Read again: somebody may have stopped or steered it since.
            held = await asyncio.to_thread(flowing.missed, where, work, run, reason)
            if held is None:
                continue
            await self._stopped(found, work, held, go=True)
            cut_short.add(self._run_key(found, work, run))
        kept = {self._run_key(found, work, run) for found, work, run in runs}

        def saying(card: Kept) -> str | None:
            if card.kind != "run":
                return None
            if card.key in cut_short:
                return RUN_SUPERSEDED
            return RUN_KEPT if card.key in kept else None

        if left:
            logger.info(
                "Closing %d card%s the last run left open", len(left), "s" if len(left) != 1 else ""
            )
            await self._desk.close_left_over(left, saying=saying)

    async def _end_what_is_running(self) -> None:
        """End the commands and inspections this process is running, with it.

        Each is a process group of its own, so it outlives this one unless it
        is ended. Measured: an inspection a restart left behind went on as a
        session nobody knew — sixteen approval cards in the default chat, then
        its answer there, and the transition it was for never sent.

        A turn in an agent's own session is left: it is the agent's work, and
        its reply arrives by the hook whichever process is up by then.
        """
        going = {task for task in self._sending - self._delivering if not task.done()}
        # Waited for as well: whoever runs these lets go of them at once.
        under = {underway.task for underway in self._underway.values()}
        under |= {running.turn for running in self._inspecting.values()}
        for task in going:
            task.cancel()
        if waited := going | under:
            _, left = await asyncio.wait(waited, timeout=ENDED_WITHIN_SECONDS)
            logger.info("Stopping ended %d of %d running", len(waited) - len(left), len(waited))

    async def stop(self) -> None:
        await self._end_what_is_running()
        for status in self._statuses.values():
            status.stop()
        self._statuses.clear()
        if self._poller is not None:
            self._poller.cancel()
            # Awaiting the cancelled task is what makes stop() actually wait for
            # the poll to unwind, rather than returning while it is still alive.
            with contextlib.suppress(asyncio.CancelledError):
                await self._poller
            self._poller = None
        await self._api.close()

    # --- sending ------------------------------------------------------------

    def _route(
        self,
        role: Role | None,
        session_name: str | None = None,
        agent_id: str | None = None,
        session_id: str | None = None,
        project: str | None = None,
    ) -> tuple[str, int | None]:
        """Where this seat's traffic goes.

        By whatever the seat was configured with — a name or a session id.
        A role stopped being enough the moment a second runtime arrived: a
        Claude driver and a Codex driver are both `driver`, and their cards
        belong in different groups.

        Both are accepted because they fail differently. A name is readable and
        is what you would copy out of an app, and it can be changed there
        without anybody remembering that a seat pointed at it. An id is
        unreadable and permanent. Matching either means a configuration written
        with one is not quietly wrong once somebody uses the other.

        **Always with the runtime.** The address is `(runtime, session)`, and
        `for_session` is where that is enforced — matching a bare name sent
        Antigravity's reply into the Claude driver's group, because both seats
        are named `alpha-engine-driver` and the Claude one is listed first.

        Then by role and runtime, then by role alone, then the default chat —
        so a setup with two seats keeps behaving exactly as it did.
        """
        owner = for_session(self._seats, agent_id, session_name, session_id)
        if owner is None:
            # A runtime whose sessions have no name it could be addressed by.
            # opencode is the case: an id nobody types and a title it writes
            # from the conversation, so what identifies the seat is the
            # codebase. Answers nothing when two seats of one runtime share a
            # project, because guessing between them is the mistake the
            # paragraph above is about.
            owner = for_project(self._seats, agent_id, project)
        if owner is not None and owner.chat:
            return parse_destination(owner.chat) or (self._chat_id, None)
        # Only when a role was actually declared. Falling back on `None`
        # matches any seat that also has no role, so a seat with nowhere of its
        # own to speak would borrow the group of an unrelated one — measured
        # with seven seats, where a scratch seat's card landed in a reviewer's
        # group. No destination should mean the default chat, not somebody
        # else's.
        if role is not None:
            for seat in self._seats:
                if (
                    seat.role is role
                    and seat.chat
                    and (agent_id is None or seat.runtime == agent_id)
                ):
                    return parse_destination(seat.chat) or (self._chat_id, None)
        return (role and self._routes.get(role)) or (self._chat_id, None)

    def _inspection_of(self, session_id: str) -> _Inspection | None:
        """The running inspection a session is, by the id chosen for its turn
        or one its runtime ran it under."""
        running = self._inspecting.get(session_id)
        if running is not None:
            return running
        return next((r for r in self._inspecting.values() if session_id in r.sessions), None)

    async def _waiting_on_a_person(self, sessions: set[str]) -> bool:
        """Whether a card one of these sessions opened is still waiting for a tap."""
        return any(request.session_id in sessions for request in await self._store.list_open())

    async def _inspection_ended(self, running: _Inspection) -> inspecting.Trace:
        """Close every card an inspection that has ended still has open, and
        say what it read: what its runtime reported, merged with what the
        gate made of each call — see `inspections.trace`.

        A card still open is denied — nothing can run for a turn that is over —
        and closed saying so: left, it stayed on the phone until it expired,
        and allowing it then did nothing.
        """
        decided: list[inspecting.Decided] = []
        for request in running.cards:
            resolution = await self._store.resolution_of(request.request_id)
            if resolution is None:
                try:
                    resolution = await self._store.deny(
                        request.request_id,
                        reason=ResolutionReason.ENDED,
                        note=(
                            f"The inspection {running.name} ended before anybody answered, "
                            "so this did not run."
                        ),
                    )
                except UnknownApprovalError:
                    continue
                if resolution.reason is ResolutionReason.ENDED:
                    entry = self._open.get(cards.handle_of(request))
                    if entry is not None:
                        _, message_id, chat_id, _ = entry
                        await self._settle_card(request, message_id, chat_id, "ended", None)
            decided.append(_card_decided(request, resolution))
        trace = inspecting.merged(
            running.calls, [*decided, *running.uncarded], reported=running.calls.reported
        )
        if missed := trace.not_run:
            logger.info(
                "Inspection %s ended with %s that did not run",
                running.name,
                _reads(len(missed)),
            )
        return trace

    def decided_without_a_card(
        self,
        *,
        session_id: str,
        tool: str,
        command: str,
        tool_use_id: str | None,
        allowed: bool,
        why: str,
        request_id: str | None = None,
    ) -> None:
        """A call the gate let through or refused with nobody asked — kept
        with the inspection it is, when it is one, for its trace. One whose
        card this channel carried is the card's already."""
        running = self._inspection_of(session_id)
        if running is None or any(r.request_id == request_id for r in running.cards):
            return
        running.uncarded.append(
            inspecting.Decided(
                ref=tool_use_id or "",
                tool=tool,
                what=command,
                stopped=None if allowed else inspecting.Outcome.DENIED,
                detail=why,
            )
        )

    def _inspection_named(self, session_id: str) -> str | None:
        """Which inspection a session is running, when it is one: an inspection
        this channel started, or a turn Halyard started for itself elsewhere
        and marked as its own."""
        running = self._inspecting.get(session_id)
        if running is not None:
            return running.name
        return self._registry.own(session_id) if self._registry is not None else None

    async def send_approval_request(self, request: ApprovalRequest) -> str:
        """Put a card in the chat.

        Raising propagates to the service, which denies. That is the right
        outcome: an approval that never reached anybody is not an approval, and
        the alternative is a bridge blocked on a question nobody was asked.
        """
        self._forget_expired()
        # An inspection's turn is nobody's seat. Its command goes where the
        # inspection's answer is going, says it is an inspection's, and can stop
        # the inspection; routed
        # like a seat's, it would land wherever an unknown session falls, over
        # a session id nobody has seen. One started outside this channel —
        # `halyard inspect repeat` — still says whose it is.
        running = self._inspecting.get(request.session_id)
        inspection = self._inspection_named(request.session_id)
        text = cards.render(request, now=self._clock(), inspection=inspection)
        markup = cards.keyboard(
            request,
            include_full=request.command_full != request.command_summary,
            stoppable=running is not None,
        )
        chat_id, thread_id = (running.destination if running else None) or self._route(
            request.role,
            request.session_name,
            request.agent_id,
            request.session_id,
            request.project,
        )
        card = await self._desk.open(
            chat_id,
            text,
            markup,
            thread=thread_id,
            kind="approval",
            key=request.request_id,
            expires_at=request.expires_at,
            ending=lambda how, by: cards.render_resolved(
                request, decision=how, by=by, inspection=inspection
            ),
        )
        assert card is not None, "an approval is always kept"
        message_id = card.message_id
        self._open[cards.handle_of(request)] = (request, message_id, chat_id, thread_id)
        if (asking := self._inspection_of(request.session_id)) is not None:
            # Kept with the inspection, under whichever id its runtime gave
            # the turn, so it is closed when the inspection ends.
            asking.cards.append(request)
        # Where a card went, said once per card. "It arrived in the wrong
        # group" is otherwise a question only the person holding the phone can
        # answer, and the answer decays as soon as they scroll.
        logger.info(
            "Card for %s (%s, session %r) sent to %s",
            request.project,
            request.agent_id,
            f"inspection {inspection}" if inspection else request.session_name or "unnamed",
            chat_id,
        )
        return str(message_id)

    async def close_approval(self, request: ApprovalRequest, *, decision: str, by: str) -> None:
        """Take the buttons off a card whose question was answered somewhere else.

        The runtime's own prompt won the race — somebody at the desk answered
        first — and a card left live would go on asking a settled question until
        it expired. It says who answered, and how, instead.
        """
        entry = self._open.get(cards.handle_of(request))
        if entry is None:
            return
        _, message_id, chat_id, _ = entry
        await self._settle_card(request, message_id, chat_id, decision, by)

    async def approval_ended(
        self, request: ApprovalRequest, resolution: ApprovalResolution
    ) -> None:
        """Close an approval's card the way it ended, when no button did.

        Core says so once the wait for an answer is over, however it ended. A
        press closes its own card as it answers it, and an answer at the desk
        closes it through `close_approval`; what is left is the deadline passing
        and Halyard stopping, which no button reaches — and which used to leave
        the card asking, buttons and all, long after it had been denied.
        """
        late = self._too_late(resolution.reason)
        if late is not None:
            await self._desk.end_about("approval", request.request_id, late[0])

    async def question_ended(
        self, request: QuestionRequest, resolution: QuestionResolution
    ) -> None:
        """Close a question's card the way it ended, when no answer here did:
        the deadline passing, or Halyard stopping. See `approval_ended`."""
        if resolution.reason in (ResolutionReason.TIMEOUT, ResolutionReason.EXPIRED):
            await self._desk.end_about("question", request.request_id, "expired")
        elif resolution.reason is ResolutionReason.SHUTDOWN:
            await self._desk.end_about("question", request.request_id, "shutdown")

    async def send_question(self, request: QuestionRequest) -> str:
        """Put a question card in the seat's chat.

        Routed exactly like an approval — a question from a Codex driver and one
        from a Claude driver belong in different places for the same reason a
        card does. Raising propagates to the service, which falls back to the
        terminal picker; a question that reached nobody is not one to block on.
        """
        self._forget_expired_questions()
        text = cards.render_question(request, now=self._clock())
        markup = cards.question_keyboard(request)
        chat_id, thread_id = self._route(
            request.role,
            request.session_name,
            request.agent_id,
            request.session_id,
            request.project,
        )
        card = await self._desk.open(
            chat_id,
            text,
            markup,
            thread=thread_id,
            kind="question",
            key=request.request_id,
            expires_at=request.expires_at,
            ending=lambda how, _by: cards.render_question_resolved(
                request,
                answer=None,
                by=None,
                why="Halyard stopped" if how == "shutdown" else "",
            ),
        )
        assert card is not None, "a question is always kept"
        message_id = card.message_id
        self._open_questions[cards.question_handle_of(request)] = (request, message_id, chat_id)
        logger.info(
            "Question for %s (%s, session %r) sent to %s",
            request.project,
            request.agent_id,
            request.session_name or "unnamed",
            chat_id,
        )
        return str(message_id)

    async def send_message(
        self,
        session_id: str,
        text: str,
        role: Role | None = None,
        *,
        agent_id: str | None = None,
        session_name: str | None = None,
        project: str | None = None,
        kind: str = last_said.AGENT,
        quiet: bool = False,
    ) -> str:
        """Send an agent's own words, split across messages if they are long.

        Escaped, because this is somebody else's prose: a reply mentioning a
        `<div>` is not markup, and sending it as markup makes Telegram refuse
        the whole message.

        Or, with `kind` `halyard`, what Halyard says about that agent in its
        chat — compacting, nearly out of usage, an answer that did not reach
        it. Markup of Halyard's own, and nobody's reply: not kept to hand on,
        and no answer to a run waiting on the agent. A compaction notice taken
        for the driver's reply was handed on as its report and judged.

        `quiet`, for words given while the agent's work goes on, arrives as
        status does: without a sound, unless `TELEGRAM_QUIET_STATUS` is off.
        """
        chat_id, thread_id = self._route(role, session_name, agent_id, session_id, project)
        speaking = for_session(self._seats, agent_id, session_name, session_id)
        # Halyard's words about a seat, or a reply that names a seat's session
        # and comes from another: shown, and nothing more — not the seat's last
        # reply, and no answer to a run.
        ours = kind != last_said.AGENT
        astray = None if ours else await self._astray(speaking, session_id)
        reply = not ours and astray is None
        # Kept before the split, because what somebody wants to hand on is the
        # whole report and a fragment of one would look complete.
        if reply and (said_path := self._kept(chat_id, SAID_FILE)) is not None:
            files = await self._files_at_reply(project, agent_id, session_id)
            last_said.remember(
                said_path,
                chat_id=chat_id,
                text=text,
                session_id=session_id,
                agent_id=agent_id,
                head=files.head if files else None,
                content=files.content if files else None,
                kind=kind,
            )
        # Only the seat the session is known to be: the project-wide guess
        # below is good enough to wake a workflow, not to say who worked last.
        if reply:
            self._worked_with(speaking)
        answered = (speaking or for_project(self._seats, agent_id, project)) if reply else None
        # A provider that has stopped answering is the one message worth a
        # button. Somebody reading "the limit resets at 03:30" on a phone can
        # do exactly one useful thing about it, and typing a model id with a
        # slash in it is not how they should have to do it.
        keyboard = self._offer_another_model(text, agent_id)

        chunks = cards.split_for_telegram(text)
        message = None
        try:
            for index, chunk in enumerate(chunks, start=1):
                marker = f"<i>({index}/{len(chunks)})</i>\n" if len(chunks) > 1 else ""
                if astray is not None and speaking is not None and index == 1:
                    marker = (
                        f"↪️ <i>Not taken as {html.escape(speaking.label)}'s reply: "
                        f"{html.escape(astray)}</i>\n\n{marker}"
                    )
                said = marker + (chunk if ours else html.escape(chunk))
                if keyboard is not None and index == len(chunks):
                    # On the last one, where somebody's thumb already is — and a
                    # card, so the button goes once it is pressed.
                    card = await self._desk.open(chat_id, said, keyboard, thread=thread_id)
                    message = {"message_id": card.message_id} if card is not None else message
                    continue
                message = await self._api.send_message(
                    chat_id,
                    said,
                    message_thread_id=thread_id,
                    **({"silent": True} if quiet and self._quiet_status else {}),
                )
        finally:
            # A workflow waiting on this seat takes its next step — off this
            # path, which is relaying a reply: the step ahead may run commands
            # and inspections, and none of that should hold up what the seat
            # just said. Once the reply is out, so what the run says about it
            # comes after it: a card about the reply, started before it, landed
            # above it, and a long reply buried it. And whatever became of the
            # reply, so a send that failed does not lose the step.
            if answered is not None:
                self._detach(self._advance_workflow(answered, text), "/workflow")
        return str(message["message_id"]) if message else ""

    def _offer_another_model(self, text: str, agent_id: str | None) -> dict | None:
        """The fallback model as a button, when a provider has stopped answering.

        Offered rather than switched. The other model costs different money and
        may be worse at the work in hand; that is a decision, and this system
        does not make those on somebody's behalf.

        `None` whenever anything is missing — no marker, no configuration, no
        fallback named. Every one of those means there is nothing useful to
        offer, and a button that sets a model nobody chose would be worse than
        no button.
        """
        if not text.startswith(OUT_OF_QUOTA) or not agent_id:
            return None
        try:
            from halyard.core.config_file import runtime_settings

            configured = runtime_settings().get(agent_id)
        except Exception:
            logger.debug("Could not read `runtimes:` for %s", agent_id, exc_info=True)
            return None
        if configured is None or not configured.on_quota:
            return None
        return cards.choices("model", (configured.on_quota,))

    async def send_long_content(
        self,
        session_id: str,
        content: str,
        title: str,
        role: Role | None = None,
        *,
        agent_id: str | None = None,
        session_name: str | None = None,
    ) -> str:
        """Send something that will not fit in a message.

        As a file rather than a wall of split messages: a diff or a full command
        is something you want to be able to scroll and search, not reassemble
        from six chat bubbles.
        """
        chat_id, thread_id = self._route(role, session_name, agent_id, session_id)
        return await self._put_long_content(chat_id, thread_id, content, title)

    async def _put_long_content(
        self, chat_id: str, thread_id: int | None, content: str, title: str
    ) -> str:
        """The same, to a destination already known.

        Split out for the one caller that has no routing question to ask: a
        button pressed on a card belongs to the chat that card is in. Working
        the destination out again can only disagree with where somebody is
        looking — and did, sending the full command of a card in one group into
        another.
        """
        if len(content) <= cards.MESSAGE_LIMIT - 200:
            message = await self._api.send_message(
                chat_id,
                f"<b>{html.escape(title)}</b>\n<pre>{html.escape(content)}</pre>",
                message_thread_id=thread_id,
            )
            return str(message["message_id"])
        filename = f"{title.lower().replace(' ', '-')}.txt"
        result = await self._api.send_document(
            chat_id,
            filename,
            content.encode("utf-8"),
            caption=title,
            message_thread_id=thread_id,
        )
        return str(result["message_id"])

    # --- listening ----------------------------------------------------------

    async def _poll_forever(self) -> None:
        """Keep asking Telegram for updates until cancelled.

        Survives errors. If this loop stopped, no approval could ever be
        answered — they would all sit until their deadline and then be denied.
        That is the safe failure, but it is silent, so a poll that keeps failing
        says so at ERROR rather than letting the system look healthy.

        It says so *once*, though. The first failure logs a full traceback,
        because you need it to know what broke; every consecutive one after that
        logs a single line with a running count. A transient DNS failure that
        printed eighteen identical tracebacks is what prompted this — the noise
        made a recoverable blip look like a crash.
        """
        failures = 0
        while True:
            try:
                updates = await self._api.get_updates(
                    offset=self._offset, timeout=POLL_TIMEOUT_SECONDS
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failures += 1
                if failures == 1:
                    logger.exception(
                        "Telegram poll failed; approvals cannot be answered until it recovers"
                    )
                else:
                    logger.error("Telegram poll still failing (%d consecutive): %s", failures, exc)
                await asyncio.sleep(self._backoff(failures))
                continue

            if failures:
                # Say so explicitly. Errors stopping is not something anyone
                # notices in a log; a line saying they stopped is.
                logger.warning("Telegram poll recovered after %d consecutive failures", failures)
                failures = 0

            for update in updates:
                self._offset = int(update["update_id"]) + 1
                try:
                    if callback := update.get("callback_query"):
                        await self._handle_callback(callback)
                    elif message := update.get("message"):
                        await self._handle_message(message)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # One bad update must not take the loop down with it, or a
                    # single malformed message would silence every future answer.
                    logger.exception("Failed to handle a Telegram update")
            await self._close_expired()

    async def _close_expired(self) -> None:
        """Close every card whose deadline has passed, once per poll.

        Whatever a card is about normally closes it as it ends — a press, a
        decision at the desk, the request timing out. This is what makes a card
        with a deadline unable to outlive it when none of those reached it.
        """
        try:
            closed = await self._desk.sweep()
        except Exception:
            logger.warning("Could not close the cards past their deadline", exc_info=True)
            return
        if closed:
            logger.info("Closed %d card%s past their deadline", closed, "s" if closed != 1 else "")

    async def _handle_message(self, message: dict) -> None:
        """Handle a typed command.

        The same authorization as a button press, for the same reason: closing
        the gate stops anyone being asked, and a stranger must not be able to do
        that any more than they can approve something.

        Silent for anything that is not a command. A chat where the bot argues
        with every stray message is a chat nobody keeps notifications on for,
        and notifications are the entire point.
        """
        text = (message.get("text") or "").strip()
        if not text:
            return

        user_id = str((message.get("from") or {}).get("id", ""))
        if user_id not in self._authorized:
            await self._record(unauthorized_callback(actor=f"tg:{user_id}", channel="telegram"))
            logger.warning("Ignoring a message from unauthorized Telegram user %s", user_id)
            return

        actor = f"tg:{user_id}"
        here = str((message.get("chat") or {}).get("id") or "") or None
        thread = message.get("message_thread_id")

        if not text.startswith("/"):
            # A question open in this chat takes the message as its answer — the
            # "Other" path. The session is blocked waiting on it, so this is what
            # the words are for; a normal forward could not run anyway. Checked
            # before anything else for that reason.
            replied_to = (message.get("reply_to_message") or {}).get("message_id")
            if here and await self._answer_open_question_with_text(here, text, user_id, replied_to):
                return
            # A value a command asked for takes the next message in its chat,
            # before a seat could: it was asked for a moment ago, right here.
            if here and await self._answer_input(here, thread, text):
                return

            replied = (message.get("reply_to_message") or {}).get("text") or ""
            # Two ways to know this sentence belongs to a seat that was picked
            # a moment ago, and either is enough. The reply carries the question
            # itself, which is exact; the pending hand-off is what remains when
            # the client did not attach it. Relying on the reply alone put two
            # messages in front of an agent nobody had chosen.
            # A reply to a commit prompt is that commit's message, not a
            # sentence for a session. Taken before the seat hand-off below,
            # which would otherwise claim it and send it to an agent.
            if (waiting := _commit_being_asked_for(replied)) is not None:
                await self._rewrite_commit(waiting, text, here or "", thread, user_id)
                return

            answering = _seat_being_asked_for(replied) or self._take_recipient(
                here, thread, user_id
            )
            # The line that was missing while this was being guessed at: where
            # the message went, and what it arrived attached to.
            logger.info(
                "Message from %s → %s (replying to %r)",
                actor,
                f"agent {answering}" if answering else "this chat's own agent",
                replied[:60],
            )
            if answering:
                await self._forward_to_seat(f"{answering} {text}", actor, here or "", thread)
                return
            await self._forward_to_session(text, actor, here or "", thread)
            return

        # Any command means the sentence never came. Dropping the hand-off here
        # keeps it from attaching itself to something typed much later.
        self._take_recipient(here, thread, user_id)

        command, _, argument = text.partition(" ")
        command = command.lstrip("/").split("@")[0].lower()
        argument = argument.strip()

        # Every command, as it arrives. Nothing on this path was logged at all,
        # which is why a `/commit` that seemed to do nothing left no trace to
        # look at afterwards — on either machine, by either of us. A command
        # that reached Halyard and a command that never did are the first two
        # things to tell apart, and the log could not tell them apart.
        logger.info("Command /%s from %s in %s", command, actor, here or "the default chat")

        if command == "chat":
            # An explicit way to say the same thing as plain text. Worth having:
            # a bot in a group sees only commands while privacy mode is on, and
            # leaving that on is a reasonable thing to want.
            if not argument:
                await self._say("Usage: <code>/chat &lt;message&gt;</code>", here, thread)
                return
            await self._forward_to_session(argument, actor, here or "", thread)
            return
        if command == "stop":
            await self._stop_turn(actor, here or "", thread)
            return
        if command in ("actions", "agent"):
            names = ACTIONS if command == "actions" else AGENT
            await self._say(
                "Status, pause, resume or stop:"
                if command == "actions"
                else "This agent's options, model or effort:",
                here,
                thread,
                reply_markup=cards.menu_choices("do", names),
            )
            return
        if command == "prompts":
            await self._offer_prompts(here, thread)
            return
        if command == "to":
            # What is being handed over: the message this replies to, or the
            # rest of the line. Replying is the natural gesture for "this one,
            # over there", and it means the text never has to be retyped.
            reply_to = message.get("reply_to_message") or {}
            replied = (reply_to.get("text") or "").strip()
            # Whichever message holds the text is what the buttons hang off.
            anchor = reply_to.get("message_id") if replied else message.get("message_id")
            await self._forward_to_seat(
                argument, actor, here or "", thread, replied=replied, anchor_id=anchor
            )
            return
        if command == "forward":
            await self._forward_last(argument, actor, here or "", thread)
            return
        if command in ("inspect", "checks"):
            # `/checks` is what it was called until 2026-09-23, and still works.
            # Detached: each inspection is a model turn of its own over a whole
            # report, and the poller has everybody else's buttons to answer.
            self._detach(self._run_inspection(argument, here or "", thread), "/inspect")
            return
        if command == "workflow":
            # Detached like `/transition`, and for longer: this one takes a step
            # that may run commands and inspections, and then waits for a seat.
            self._detach(self._run_workflow(argument, here or "", thread, actor), "/workflow")
            return
        # `/handoff` is what `/transition` was called until 2026-09-24; still
        # answered, and kept off the menu.
        if command in ("transition", "handoff"):
            # Detached for the same reason: a transition may run inspections first.
            self._detach(self._run_transition(argument, here or "", thread, actor), "/transition")
            return
        if command in ("commit", "review_and_commit"):
            # Detached: this reads a repository, may run the project's whole
            # gate, and asks a model for a sentence. None of that may hold the
            # poller, which is what answers everybody else's buttons.
            self._detach(
                self._commit(argument, here or "", thread, checked=command != "commit"),
                f"/{command}",
            )
            return
        if command == "open":
            await self._open_application(argument, here or "", thread)
            return
        if command == "command":
            await self._run_command(argument, here or "", thread)
            return
        if command == "doctor":
            # Detached: it shells out to every runtime's CLI and reads two
            # repositories, which is seconds rather than milliseconds.
            self._detach(self._report_health(here or "", thread), "/doctor")
            return
        if command == "label":
            # Detached for the same reason: two calls to an issue tracker over
            # somebody else's network.
            self._detach(self._label_task(argument, here or "", thread), "/label")
            return
        if command == "pause":
            _, changed = await self._gate.pause(actor)
            if changed:
                await self._record(gate_changed(paused=True, actor=actor, project=self._project))
            await self._say(
                (
                    "⏸ <b>Paused.</b> Halyard steps out of the way — no approval "
                    "cards, no replies. Claude Code decides on its own again, "
                    "exactly as if the hook were not installed: whatever its "
                    "<code>permissions.allow</code> list covers runs without "
                    "asking anybody, and the rest it asks you at the desk."
                )
                if changed
                else "⏸ Already paused.",
                here,
                thread,
            )
        elif command == "resume":
            _, changed = await self._gate.resume(actor)
            if changed:
                await self._record(gate_changed(paused=False, actor=actor, project=self._project))
            await self._say(
                "▶️ <b>Resumed.</b> Approvals are coming back here."
                if changed
                else "▶️ Already running.",
                here,
                thread,
            )
        elif command in ("model", "effort"):
            await self._choose(command, argument, here, thread)
        elif command == "options":
            await self._say(self._options(here), here, thread)
        elif command == "status":
            await self._say(await self._status(here), here, thread)
        elif command in self._prompts:
            # A sentence somebody says often enough to have named. Whatever
            # follows the command is added to it, so `/md the failing test`
            # arrives as the prompt with that on the end.
            said = self._prompts[command]
            await self._forward_to_session(
                f"{said}\n\n{argument}" if argument else said, actor, here or "", thread
            )
        elif command in ("start", "help"):
            listed = "\n".join(
                f"/{name} — {description}" for name, description in self._everything()
            )
            await self._say(
                "<b>Halyard</b>\n\nType anything to send it into the session.\n\n" + listed,
                here,
                thread,
            )

    async def _offer_prompts(self, chat_id: str | None, thread_id: int | None) -> None:
        """Your prompts as buttons, each sent into this chat's session when
        pressed — what typing its command does."""
        if not self._prompts:
            await self._say("No prompts are configured.", chat_id, thread_id)
            return
        listed = "\n".join(
            f"/{name} — {html.escape(configured_prompts.describe(text))}"
            for name, text in self._prompts.items()
        )
        await self._say(
            f"Which prompt?\n\n{listed}",
            chat_id,
            thread_id,
            reply_markup=cards.menu_choices("prompt", tuple(self._prompts)),
        )

    def _seat_list(self) -> str:
        """Every seat that can be addressed, as a person would pick one from.

        Printed whenever a label is missing or wrong, rather than kept in a
        separate `/seats` command — the moment you need the list is the moment
        you got the name wrong, and a second command to go and look it up is a
        second thing to remember.
        """
        if not self._seats:
            return "No agents are configured."
        lines = []
        for seat in self._seats:
            where = " (this chat)" if seat.chat and seat.chat.split(":")[0] == self._here else ""
            lines.append(
                f"  <code>{html.escape(seat.label)}</code> — "
                f"{html.escape(seat.runtime)}"
                f"{' · ' + html.escape(seat.session) if seat.session else ''}{where}"
            )
        return "Agents you can send to:\n" + "\n".join(lines)

    async def _forward_to_seat(
        self,
        argument: str,
        actor: str,
        chat_id: str,
        thread_id: int | None = None,
        replied: str = "",
        anchor_id: int | None = None,
        landing: _Landing | None = None,
        preserve_on_failure: bool = False,
    ) -> None:
        """Send a message to a seat by name, from anywhere.

        Eight groups is what a person ends up with — a navigator and a driver
        per runtime, per machine — and each one talks to exactly one session.
        Handing a question to a different agent meant finding its group and
        retyping the question in it.

        This is the second way to reach a seat, and the one `seats.py` was
        written for: *"any seat can be named explicitly from anywhere, which is
        what makes it possible to take what one seat just wrote and hand it to
        another."* The lookup has been there since; nothing called it.

        **The reply still goes to the seat's own chat, not this one.** That is
        the property worth keeping: a seat's conversation stays in one place,
        readable from top to bottom, rather than being split across whichever
        group somebody happened to be standing in.
        """
        self._here = chat_id
        label, _, typed = argument.partition(" ")
        label, typed = label.strip(), typed.strip()
        # What was typed wins over what was replied to: somebody who wrote out
        # a message meant that one, and silently sending the other instead
        # would be the worst kind of helpful.
        #
        # And what was replied to is dropped when it is one of Halyard's own
        # questions. Those sit in the chat looking like messages, so replying
        # `/to nav` to one would hand an agent the question rather than an
        # answer — which is how "Send what to nav?" reached a navigator.
        text = typed or ("" if _is_our_own_prompt(replied) else replied)

        if not text and not label:
            # Nothing to send and no seat named: ask which, and the press will
            # ask for the message. Two taps, no memory.
            await self._offer_seats("", chat_id, thread_id, anchor_id)
            return

        if not text:
            await self._ask_for_text(label, chat_id, thread_id, actor.removeprefix("tg:"))
            return

        if not label:
            # The text is known and the seat is not, which is the one case a
            # button can finish on its own — pressing it needs nothing
            # remembered, because the message it applies to is the one the
            # buttons are attached to.
            await self._offer_seats(text, chat_id, thread_id, anchor_id)
            return

        seat = find(self._seats, label)
        if seat is None:
            await self._say(
                f"No agent called <b>{html.escape(label)}</b>.\n\n" + self._seat_list(),
                chat_id,
                thread_id,
            )
            if landing is not None:
                await landing.missed(f"no agent is called {label}")
            return

        if await self._refused_by(seat, landing, chat_id, thread_id):
            return
        destination, destination_thread = parse_destination(seat.chat) or (chat_id, thread_id)
        # Said in both places on purpose. The person sending it is not looking
        # at the seat they sent it to, and the seat's own chat should not
        # acquire a message from nowhere.
        await self._say(
            f"→ sent to <b>{html.escape(seat.label)}</b> ({html.escape(seat.runtime)})",
            chat_id,
            thread_id,
        )
        if destination != chat_id:
            # In pieces Telegram will take, the way a relayed reply is sent.
            # Whole, a transition — the project's prompt and a report — ran past
            # 4096 characters, Telegram refused it, and the refusal went to the
            # log: the session got the message and its chat showed nothing.
            chunks = cards.split_for_telegram(text)
            for index, chunk in enumerate(chunks, start=1):
                marker = f"<i>({index}/{len(chunks)})</i>\n" if len(chunks) > 1 else ""
                head = (
                    f"↪ from <b>{html.escape(actor)}</b>, via another chat:\n\n"
                    if index == 1
                    else ""
                )
                await self._say(head + marker + html.escape(chunk), destination, destination_thread)
        await self._forward_to_session(
            text,
            actor,
            destination,
            destination_thread,
            landing=landing,
            preserve_on_failure=preserve_on_failure and destination == chat_id,
        )

    def _detach(self, work, what: str) -> None:
        """Run something slow without holding the poll loop.

        Updates are handled one at a time, in the loop that fetches them — which
        is right for everything that answers in milliseconds and wrong for
        anything that shells out. A `/commit` running a project's test suite
        parked the poller for minutes: cards kept arriving, because those are
        sent from the HTTP side, and not one of them could be *answered*. From a
        phone that is indistinguishable from Halyard being down, and it is worse,
        because the approvals expire while it looks alive.
        """
        task = asyncio.create_task(work, name=what)
        self._sending.add(task)
        task.add_done_callback(self._sending.discard)
        task.add_done_callback(lambda done: self._said_if_it_broke(done, what))

    @staticmethod
    def _said_if_it_broke(done: asyncio.Task, what: str) -> None:
        """A detached failure is silent unless somebody looks at it."""
        with contextlib.suppress(asyncio.CancelledError):
            if (failed := done.exception()) is not None:
                logger.error("%s failed", what, exc_info=failed)

    def _remember_recipient(
        self, seat: str, chat_id: str, thread_id: int | None, user: str
    ) -> None:
        """Note that this person picked a seat and owes us a sentence."""
        self._recipients[(chat_id, thread_id, user)] = (seat, self._clock())

    def _take_recipient(self, chat_id: str | None, thread_id: int | None, user: str) -> str | None:
        """The seat this person picked, if they picked one recently enough.

        Taken rather than read: a hand-off covers the next thing said and
        nothing after it. Leaving it in place would mean a tap made once
        quietly redirecting a conversation.
        """
        found = self._recipients.pop((chat_id or "", thread_id, user), None)
        if found is None:
            return None
        seat, when = found
        if self._clock() - when > timedelta(seconds=WAIT_FOR_TEXT_SECONDS):
            return None
        return seat

    async def _ask_for_text(
        self, label: str, chat_id: str, thread_id: int | None, user: str
    ) -> None:
        """Ask what to send.

        Without `force_reply`, which this used to carry. It asks the client to
        aim the next message at this one, so the answer arrives with the
        question attached and the question names the seat — the exact path, and
        it worked. What it also did was leave the reply box open on a question
        nobody answered, and Telegram keeps offering it: reported as coming
        back after closing it repeatedly, and after restarting the client.
        A prompt that will not go away costs more than the precision it buys.

        Both paths that read the answer are still here. Replying to this by
        hand still carries the question — `force_reply` only opened the box, it
        never created the link — and the seat is held for a few minutes besides.
        What is lost is the box opening itself, which is a convenience; what is
        gained is that abandoning the question costs nothing.

        `/forward` is the other half of this, and needs none of it: it has
        nothing to ask for, so it offers buttons and finishes on the tap.
        """
        seat = find(self._seats, label)
        if seat is None:
            await self._say(
                f"No agent called <b>{html.escape(label)}</b>.\n\n" + self._seat_list(),
                chat_id,
                thread_id,
            )
            return
        # No `selective`. That flag limits a forced reply to people named in the
        # text or the author of the message being replied to — and this question
        # names nobody and replies to nothing, so it opened the reply box for no
        # one at all.
        self._remember_recipient(seat.label, chat_id, thread_id, user)
        await self._say(
            ASK_FOR_TEXT.format(seat=html.escape(seat.label))
            + "\n\n<i>Reply to this, or just say it — either reaches "
            + html.escape(seat.label)
            + ".</i>",
            chat_id,
            thread_id,
        )

    # --- opening what is not running ----------------------------------------

    async def _open_application(self, typed: str, chat_id: str, thread_id: int | None) -> None:
        """`/open claude` — start an agent that is not running.

        No approval card. Opening an application changes nothing that has to be
        undone, and putting a card in front of it would make the fast thing slow
        for no safety bought — the gate is for what an agent does once it is
        open, which is exactly where the cards already are.
        """
        if not desktop.available():
            await self._say(
                "This machine cannot open applications — that is macOS only.", chat_id, thread_id
            )
            return

        catalogued = catalogue.known()
        if not typed:
            await self._offer_applications(catalogued, chat_id, thread_id)
            return

        app = catalogue.resolve(typed)
        if app is None:
            # Said, then asked. A name nobody knows is usually a name typed from
            # memory, and the useful reply is the list of real ones as buttons.
            await self._say(
                f"I do not know an application called <b>{html.escape(typed)}</b>.",
                chat_id,
                thread_id,
            )
            await self._offer_applications(catalogued, chat_id, thread_id)
            return

        where = await asyncio.to_thread(desktop.status, app)
        if not where.installed:
            await self._say(
                f"<b>{html.escape(app.name)}</b> is not installed on this machine.",
                chat_id,
                thread_id,
            )
            return
        if where.on_screen:
            await self._say(
                f"\u2705 <b>{html.escape(app.name)}</b> is already open.", chat_id, thread_id
            )
            return

        # Running but not on screen is the interesting third state, and reading
        # it as "already open" is what once reported an application that was
        # nowhere to be seen. An editor whose last window is closed keeps its
        # process, its helpers and its language server alive, so `is running`
        # says true and there is still nothing to look at. Opening it is exactly
        # what somebody wants here.
        waking = " It was running with no window." if where.running else ""

        if await asyncio.to_thread(desktop.open_, app):
            # "Asked to open", not "open". `open` returns once macOS has taken
            # the request, and a cold application takes seconds more to appear —
            # claiming otherwise would be a promise this cannot keep.
            await self._say(
                f"\U0001f680 Asked macOS to open <b>{html.escape(app.name)}</b>.{waking}",
                chat_id,
                thread_id,
            )
        else:
            await self._say(
                f"\U0001f6ab Could not open <b>{html.escape(app.name)}</b>.", chat_id, thread_id
            )

    async def _offer_applications(
        self, catalogued: list, chat_id: str, thread_id: int | None
    ) -> None:
        """Ask which one, with a button each.

        Because `/open` arrives bare. Telegram's own command menu pastes the
        command and stops, so the useful next thing is the question rather than
        a list somebody then has to type from — the same reason `/to` offers
        seats instead of printing them.

        Only what can actually be opened is offered: installed, and not already
        on screen. A button that answers "it is already open" is a button that
        wasted a tap.
        """
        standing = [(app, await asyncio.to_thread(desktop.status, app)) for app in catalogued]
        worth = [app.name for app, where in standing if where.installed and not where.on_screen]
        keyboard = cards.open_choices(tuple(worth))

        if keyboard is None:
            installed = [app for app, where in standing if where.installed]
            await self._say(
                "\u2705 Everything is already open."
                if installed
                else "Nothing openable is installed on this machine.",
                chat_id,
                thread_id,
            )
            return

        await self._say("Open which one?", chat_id, thread_id, reply_markup=keyboard)

    # --- saying what is wrong with this machine ------------------------------

    async def _report_health(self, chat_id: str, thread_id: int | None) -> None:
        """`/doctor` — the same check as at the desk, read from a phone.

        Run in-process and captured rather than shelled out, so it is the same
        code and cannot drift from what `halyard doctor` prints. Somebody was
        told to "check doctor" while away from the machine and could not; a
        check nobody can reach is a check nobody runs.
        """

        def look() -> tuple[str, int]:
            said = io.StringIO()
            with contextlib.redirect_stdout(said):
                try:
                    from halyard.doctor import run as check

                    problems = check()
                except Exception:
                    logger.warning("doctor failed", exc_info=True)
                    return ("", -1)
            return said.getvalue(), problems

        printed, problems = await asyncio.to_thread(look)
        if problems < 0:
            await self._say("\U0001f6ab The check itself failed. See the log.", chat_id, thread_id)
            return

        head = (
            "\u2705 <b>Nothing wrong here.</b>"
            if problems == 0
            else f"\u26a0\ufe0f <b>{problems} problem{'s' if problems != 1 else ''}.</b>"
        )
        await self._say(head, chat_id, thread_id)
        # Its own splitter, because this is a wall of aligned text and Telegram
        # takes 4096 bytes at a time. `<pre>` keeps the columns lined up.
        for chunk in cards.split_for_telegram(printed.rstrip()):
            await self._say(f"<pre>{html.escape(chunk)}</pre>", chat_id, thread_id)

    # --- labelling the task a branch is for ----------------------------------

    async def _reach_task(self, chat_id: str, thread_id: int | None):
        """The forge and the task this chat's branch is for, or None after
        having said what was missing.

        Every answer here is a configuration problem with a different fix, so
        each says which one it is rather than a single "cannot label".
        """
        found = self._repository_for(chat_id)
        if found is None:
            await self._say(self._no_repository(chat_id), chat_id, thread_id)
            return None

        branch = await asyncio.to_thread(task_tracker.current_branch, found.path)
        number = task_tracker.number_of(branch or "")
        if number is None:
            await self._say(
                f"<code>{html.escape(branch or 'HEAD')}</code> is not named for a task, "
                "so there is nothing to label.",
                chat_id,
                thread_id,
            )
            return None

        origin = await asyncio.to_thread(task_tracker.origin_of, found.path)
        if origin is None:
            await self._say(
                "That repository has no <code>origin</code> to ask.", chat_id, thread_id
            )
            return None

        try:
            forge = task_tracker.build(origin, self._forge_tokens, declared=found.forge)
        except task_tracker.ForgeError as refused:
            await self._say(f"\U0001f6ab {html.escape(str(refused))}", chat_id, thread_id)
            return None
        return found, forge, number

    async def _label_task(self, typed: str, chat_id: str, thread_id: int | None) -> None:
        """`/label` — offer what could go on this branch's task, or add one."""
        reached = await self._reach_task(chat_id, thread_id)
        if reached is None:
            return
        project, forge, number = reached

        try:
            if typed:
                task = await task_tracker.put_on(forge, number, typed)
                await self._say(
                    f"\U0001f3f7 <b>{html.escape(typed.strip())}</b> added to "
                    f"#{task.number} \u2014 {html.escape(task.title)}",
                    chat_id,
                    thread_id,
                )
                return
            choice = await task_tracker.to_offer(
                forge, number, project.labels, (*project.labels_exclude, *self._own_labels(project))
            )
        except task_tracker.ForgeError as refused:
            await self._say(f"\U0001f6ab {html.escape(str(refused))}", chat_id, thread_id)
            return

        head = f"<b>#{choice.task.number}</b> \u2014 {html.escape(choice.task.title)}"
        if choice.task.labels:
            head += f"\n\nAlready: <code>{html.escape(', '.join(choice.task.labels))}</code>"
        if not choice.anything_left:
            await self._say(f"{head}\n\nNothing left to add.", chat_id, thread_id)
            return
        await self._say(
            f"{head}\n\nWhich label?",
            chat_id,
            thread_id,
            reply_markup=cards.label_choices(choice.offer),
        )

    def _own_labels(self, project: Project) -> tuple[str, ...]:
        """The labels Halyard writes on tasks itself, as patterns: each of the
        project's agents' own (`navigator:claude`), and what an inspection's
        finding put there while findings labelled tasks (`halyard:proof`) —
        those stay on the tracker. Nobody puts one of these on by hand, and
        they were most of a long `/label` card."""
        from halyard.agents import registry
        from halyard.tasks.attribution import label_for

        def tag_of(runtime: str) -> str:
            spec = registry.get(runtime)
            return (spec.tag or spec.name) if spec else runtime

        def literally(label: str) -> str:
            return "".join(f"[{c}]" if c in "*?[" else c for c in label)

        agents = (
            seat.task_label or label_for(tag_of(seat.runtime), seat.role) for seat in project.seats
        )
        return ("halyard:*", *(literally(label) for label in agents))

    # --- running a project's own commands -----------------------------------

    def _elapsed(self, seconds: float) -> str:
        """`3m 12s`. A bare count of seconds stops being readable at about 90."""
        if seconds < 90:
            return f"{seconds:.0f}s"
        return f"{int(seconds // 60)}m {int(seconds % 60):02d}s"

    async def _run_command(self, typed: str, chat_id: str, thread_id: int | None) -> None:
        """`/command` — offer this project's commands, or start the named one.

        A command is a line or a list of them, run in order. Whatever follows
        the name answers the first value it asks for: `/command next-task 369`.
        """
        found = self._repository_for(chat_id)
        if found is None:
            await self._say(self._no_repository(chat_id), chat_id, thread_id)
            return
        # A command started is a new question: one left open here is dropped,
        # so its answer cannot land on something else.
        self._inputs.pop((chat_id, thread_id), None)

        listed = commands_offered.offered(found.commands)
        names = (*(command.name for command in listed), *found.command_lists)
        if not names:
            await self._say(
                f"<b>{html.escape(found.name)}</b> lists no commands. Add a "
                "<code>commands:</code> block to it in <code>halyard.yaml</code>.",
                chat_id,
                thread_id,
            )
            return

        if not typed:
            await self._say(
                "Run which one?",
                chat_id,
                thread_id,
                reply_markup=cards.command_choices(names),
            )
            return

        wanted, _, given = typed.strip().partition(" ")
        named = self._commands_named(found, wanted)
        if named is None:
            await self._say(
                f"<b>{html.escape(found.name)}</b> has no command called "
                f"<b>{html.escape(wanted)}</b>.",
                chat_id,
                thread_id,
            )
            await self._run_command("", chat_id, thread_id)
            return
        name, order = named

        asks = any(command_inputs.names_in(command.line) for command in order)
        if given.strip() and not asks:
            # Said rather than dropped: somebody who typed a value believes it
            # went somewhere.
            await self._say(
                f"<b>{html.escape(name)}</b> takes nothing after its name.", chat_id, thread_id
            )
            return
        if asks or any(command_labels.groups_in(command.line) for command in order):
            # Detached: a label is read from the task's tracker, and a value
            # may have to be asked for; this loop answers everybody meanwhile.
            self._detach(
                self._run_filled(found, name, order, chat_id, thread_id, given=given.strip()),
                "/command",
            )
            return
        await self._start_commands(found, name, order, chat_id, thread_id)

    def _commands_named(
        self, found: Project, wanted: str
    ) -> tuple[str, tuple[commands_offered.Command, ...]] | None:
        """A command by the name somebody typed or pressed, as what runs: one
        line, or the lines of a list in their order."""
        one = commands_offered.resolve(found.commands, wanted)
        if one is not None:
            return one.name, (one,)
        name = next(
            (key for key in found.command_lists if key.casefold() == wanted.casefold()), None
        )
        if name is None:
            return None
        return name, tuple(
            commands_offered.Command(name=entry, line=found.commands[entry])
            for entry in found.command_lists[name]
        )

    async def _run_filled(
        self,
        found: Project,
        name: str,
        order: tuple[commands_offered.Command, ...],
        chat_id: str,
        thread_id: int | None,
        *,
        given: str = "",
        typed: Mapping[str, str] | None = None,
    ) -> None:
        """Commands with something to fill in, filled — or what is missing asked for.

        A task's label first, then a typed value, and all of it before anything
        runs: a list stopping half way to wait for an answer would leave the
        project between two of its own commands.
        """
        lines = await self._command_lines(found, tuple(command.name for command in order))
        if lines.missing:
            await self._ask_for_label(
                found,
                lines,
                kind=cards.PICKED_FOR_COMMAND,
                name=name,
                chat_id=chat_id,
                thread_id=thread_id,
            )
            return
        asks = tuple(dict.fromkeys(n for c in order for n in command_inputs.names_in(c.line)))
        values = dict(typed or {})
        if given and asks:
            values.setdefault(asks[0], given)
        if missing := [asked for asked in asks if asked not in values]:
            self._inputs[(chat_id, thread_id)] = (
                _Asked(project=found.name, command=name, name=missing[0], values=values),
                self._clock(),
            )
            await self._say(
                f"✍️ <b>{html.escape(name)}</b> takes <b>{html.escape(missing[0])}</b> "
                "— send it as your next message here.",
                chat_id,
                thread_id,
            )
            return
        filled = tuple(
            commands_offered.Command(
                name=command.name, line=command_inputs.filled(lines.lines[command.name], values)
            )
            for command in order
        )
        for before, after in zip(order, filled, strict=True):
            if command_inputs.names_in(before.line):
                logger.info("%s in %s runs as: %s", after.name, found.name, after.line)
        await self._start_commands(found, name, filled, chat_id, thread_id)

    async def _answer_input(self, chat_id: str, thread_id: int | None, text: str) -> bool:
        """Whether this message answered a value a command asked for here.

        Taken rather than read, as a hand-off to a seat is: it answers the next
        thing said and nothing after it, and not once the moment has passed.
        """
        held = self._inputs.pop((chat_id, thread_id), None)
        if held is None:
            return False
        asked, when = held
        if self._clock() - when > timedelta(seconds=WAIT_FOR_TEXT_SECONDS):
            return False
        found = self._repositories.get(asked.project)
        named = self._commands_named(found, asked.command) if found else None
        if found is None or named is None:
            return False
        name, order = named
        self._detach(
            self._run_filled(
                found,
                name,
                order,
                chat_id,
                thread_id,
                typed={**asked.values, asked.name: text.strip()},
            ),
            "/command",
        )
        return True

    async def _start_commands(
        self,
        found: Project,
        name: str,
        order: tuple[commands_offered.Command, ...],
        chat_id: str,
        thread_id: int | None,
    ) -> None:
        """Start a command, or a list of them, unless another is running in the project."""
        # One at a time per project. Two `make` runs in one directory fight over
        # the same build outputs, and the second one's failure is a mystery.
        if busy := self._working.get(found.name):
            await self._say(
                f"\u23f3 <b>{html.escape(busy)}</b> is still running in "
                f"<b>{html.escape(found.name)}</b>. One at a time.",
                chat_id,
                thread_id,
            )
            return

        self._working[found.name] = name
        if len(order) == 1:
            said = f"\u25b6\ufe0f Running <code>{html.escape(order[0].line)}</code>\u2026"
        else:
            steps = " then ".join(html.escape(command.name) for command in order)
            said = f"\u25b6\ufe0f Running <b>{html.escape(name)}</b>: {steps}\u2026"
        await self._say(said, chat_id, thread_id, status=True)
        # Detached, because this can run for the better part of an hour and the
        # poller has approval cards to keep delivering while it does.
        task = asyncio.create_task(
            self._carry_out(found.name, found.path, name, order, chat_id, thread_id),
            name=f"command {name} in {found.name}",
        )
        self._sending.add(task)
        task.add_done_callback(self._sending.discard)

    async def _carry_out(
        self,
        project: str,
        path: Path,
        name: str,
        order: tuple[commands_offered.Command, ...],
        chat_id: str,
        thread_id: int | None,
    ) -> None:
        """Run them to the end, one after another, saying how each went. The
        first that does not pass stops the rest, and says which did not run."""
        try:
            for place, command in enumerate(order):
                if len(order) > 1:
                    await self._say(
                        f"▶️ Running <code>{html.escape(command.line)}</code>…",
                        chat_id,
                        thread_id,
                        status=True,
                    )
                result = await self._run_and_say(path, command, chat_id, thread_id, project)
                if result is not None and result.ok:
                    continue
                if rest := [later.name for later in order[place + 1 :]]:
                    await self._say(
                        f"⏹ <b>{html.escape(name)}</b> stopped at "
                        f"<b>{html.escape(command.name)}</b>, so "
                        f"{html.escape(', '.join(rest))} did not run.",
                        chat_id,
                        thread_id,
                    )
                return
        finally:
            # Released whatever happened. A project left marked busy by a crash
            # would refuse every command afterwards for no reason anybody could see.
            self._working.pop(project, None)

    async def _command_run(
        self,
        project: str,
        command: commands_offered.Command,
        path: Path,
        *,
        ran_for: commands_journal.RanFor | None = None,
        **more,
    ) -> commands_running.Result:
        """Run a project command where `/stop`, in that project's chats, can end it.

        Cancelled while it runs — a workflow's step called back — it is ended
        the same way, and waited for: nothing started next finds it still
        going in the same directory.

        The one place a project's command is run, so the one place how it ended
        is kept — see `halyard.commands.journal`.
        """
        stop = threading.Event()
        self._stops[project] = stop
        seen = self._commands[project] = _Command(
            command.name, command.line, more.get("timeout", commands_running.DEFAULT_TIMEOUT)
        )
        at, work, result = self._clock(), None, None
        try:
            if self._database is not None:
                # Before it starts: a command may well be what leaves the branch.
                work = await asyncio.to_thread(work_at, path, project)
            running = asyncio.ensure_future(
                asyncio.to_thread(
                    partial(
                        commands_running.run,
                        command.line,
                        path,
                        stop=stop,
                        output=seen.output,
                        **more,
                    )
                )
            )
            try:
                result = await asyncio.shield(running)
            except asyncio.CancelledError:
                stop.set()
                with contextlib.suppress(Exception):
                    result = await running
                raise
            return result
        finally:
            if self._stops.get(project) is stop:
                del self._stops[project]
            found = self._repositories.get(project)
            not_run = found.commands_not_run.get(command.name, ()) if found else ()
            seen.took = time.monotonic() - seen.started
            seen.ended = (
                commands_running.NOT_RUN
                if result is None
                else commands_running.outcome(result, not_run)
            )
            if result is not None and self._database is not None:
                self._detach(
                    asyncio.to_thread(
                        partial(
                            commands_journal.record,
                            self._database,
                            result,
                            at=at,
                            project=project,
                            work=work,
                            command=command.name,
                            not_run=not_run,
                            ran_for=ran_for,
                        )
                    ),
                    f"keep how {command.name} ended",
                )

    def _limit_for(self, project: str, command: str) -> float:
        """How long one of a project's commands may run: its own `timeout:`, or
        the hour every command has — wherever it runs, `/command`, a transition
        or a commit option. A suite that takes sixteen minutes on a good day
        was stopped at ten in a transition while `/command` would have let it
        finish, and nothing about running it from a step makes it shorter."""
        found = self._repositories.get(project)
        limits = found.command_limits if found is not None else {}
        return limits.get(command, commands_running.DEFAULT_TIMEOUT)

    def _took_or_limit(self, result: commands_running.Result) -> str:
        """How long a command ran — or, when it ran out of time, which limit it
        was: `its 30 min limit`, so a stop reads as a limit and not a hang."""
        if result.timed_out and result.limit is not None:
            return f"its {commands_running.limit_said(result.limit)} limit"
        return self._elapsed(result.seconds)

    async def _run_and_say(
        self, path: Path, command, chat_id: str, thread_id: int | None, project: str = ""
    ) -> commands_running.Result | None:
        """Run one command to the end, and say what happened. None when it
        could not be started at all."""
        try:
            result = await self._command_run(
                project, command, path, timeout=self._limit_for(project, command.name)
            )
        except Exception:
            logger.warning("A command from Telegram could not be run", exc_info=True)
            await self._say(
                f"\U0001f6ab <b>{html.escape(command.name)}</b> could not be started.",
                chat_id,
                thread_id,
            )
            return None

        if result.stopped:
            head = f"\u23f9 <b>{html.escape(command.name)}</b> was stopped from the chat after "
        elif result.timed_out:
            head = f"\u23f1 <b>{html.escape(command.name)}</b> was stopped after "
        elif result.ok:
            head = f"\u2705 <b>{html.escape(command.name)}</b> finished in "
        else:
            head = f"\U0001f6ab <b>{html.escape(command.name)}</b> failed after "
        said = head + self._took_or_limit(result) + "."
        if result.output:
            said += f"\n\n<pre>{html.escape(result.output)}</pre>"
        await self._say(said, chat_id, thread_id)
        return result

    # --- committing what an agent wrote ------------------------------------
    #
    # Thin on purpose. Everything that decides anything — what git is asked,
    # what may be committed, whether a proposal is still answerable — lives in
    # `halyard.commits`. This resolves which repository a chat is about, moves
    # text between that package and Telegram, and nothing else.

    def _project_name_for(self, chat_id: str) -> str | None:
        """Which project a chat is about: its seat's, or the only one there is.

        A machine describing exactly one project answers for it from any chat,
        which is the single-seat setup that existed before seats were split
        across groups.
        """
        seat = for_chat(self._seats, chat_id) if chat_id else None
        if seat and seat.project:
            return seat.project
        if len(self._repositories) == 1:
            return next(iter(self._repositories))
        return None

    def _kept(self, chat_id: str, filename: str) -> Path | None:
        """Where a chat's kept state lives: under its project, the way
        `halyard.yaml` nests them — `projects/alpha-engine/last-said.json`.

        One file per project rather than one per machine: a project's agent
        prose stays with that project, its bound is its own, and removing a
        project leaves nothing of it mixed into another's. A chat no project
        owns keeps the machine-level file, where it always was. Beside the
        database either way, never inside the project's repository, where
        `/commit` would find it on every card.
        """
        return self._kept_for(self._project_name_for(chat_id), filename)

    def _kept_for(self, project: str | None, filename: str) -> Path | None:
        """The same place, for a project named outright rather than through a
        chat: a workflow takes its next step because a seat answered, and it
        knows which project that seat belongs to without a chat to ask about.
        """
        if self._said_path is None:
            return None
        if not project:
            return self._said_path.with_name(filename)
        # A directory named by configuration, so it must not be able to climb out.
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", project).strip(".") or "_"
        return self._said_path.parent / "projects" / safe / filename

    async def _work_item(self, found: Project) -> str | None:
        """What rounds and runs are counted against, and everything kept is
        filed under — see `branches.work_of`."""
        if found.path is None:
            return None
        return await asyncio.to_thread(work_at, found.path, found.name)

    def _repository_for(self, chat_id: str) -> Project | None:
        """The project this chat is about, and where its code is.

        No configuration of its own: the chat already names a seat and a seat
        already names its project.
        """
        found = self._repositories.get(self._project_name_for(chat_id) or "")
        return found if found and found.path else None

    def _no_repository(self, chat_id: str) -> str:
        """Why `_repository_for` found nothing for this chat, said as the fix.

        The seat is named because it is the part nobody can see from the chat:
        a chat can belong to a seat nobody remembers setting up, and a message
        that only asks for a `path:` does not say whose.
        """
        head = "I do not know which repository this chat is about"
        seat = for_chat(self._seats, chat_id) if chat_id else None
        if seat is None:
            return (
                f"{head}: no agent has it. Give an agent "
                f"<code>chat: {html.escape(chat_id)}</code> in <code>halyard.yaml</code>."
            )
        label = html.escape(seat.label)
        if not seat.project:
            return (
                f"{head}: it is <b>{label}</b>'s, and {label} is under no project. "
                "Write it under its project in <code>halyard.yaml</code>."
            )
        return (
            f"{head}: it is <b>{label}</b>'s, and {label}'s project "
            f"<b>{html.escape(seat.project)}</b> has no <code>path:</code> in "
            "<code>halyard.yaml</code>."
        )

    async def _write_message(
        self, chat_id: str, work, inquiry: str = ""
    ) -> tuple[str | None, tuple[str, ...], str | None]:
        """Have the work described: a subject line, and what actually changed.

        Both in one turn. The second half is the point of asking at all — the
        person deciding is away from the desk and has not seen this code, and a
        list of filenames says where an agent has been rather than what it did.

        Written on the runtime the commit model belongs to — `HALYARD_COMMIT_MODEL`,
        or `HALYARD_DEFAULT_MODEL` when it is unset — whichever chat asks: the only
        place the commit flow touches a runtime at all.
        `halyard.commits` is handed a finished sentence, never a way to ask for
        one.

        Fails soft, on purpose. A model that cannot be reached should not cost
        somebody the commit — the reference computed from the branch is a
        usable message on its own, and `Rewrite` is one tap away.
        """
        chosen = self._commit_model.over(self._default_model)
        runner = self._one_shot_for(chosen.model)
        said = None
        project = self._project_name_for(chat_id)
        if runner is not None:
            logger.info(
                "Commit message for %s: model %s, effort %s",
                project,
                chosen.model,
                chosen.effort or "runtime default",
            )
            try:
                said = await asyncio.wait_for(
                    runner.ask(
                        commits.prompt(work, inquiry),
                        model=chosen.model,
                        effort=chosen.effort,
                        purpose="commit message",
                        project=project,
                        work=work_of(work.branch, project) if project else None,
                        system=commits.SYSTEM,
                    ),
                    timeout=MESSAGE_TIMEOUT_SECONDS,
                )
            except Exception:
                logger.warning("Could not have a commit message written", exc_info=True)
        said = said or ""
        return (
            commits.assemble(work.reference, said) or None,
            commits.summary_of(said),
            commits.flag_of(said),
        )

    async def _commit(
        self, typed: str, chat_id: str, thread_id: int | None, *, checked: bool = False
    ) -> None:
        """`/commit` — offer how to commit this project's work, or commit it the
        way named.

        A project with `commit_options:` gets a card: the plain Commit, which
        checks nothing, and a button per option. One without any is proposed a
        commit at once, as it always was. `/commit review` names the option
        outright.

        `checked` is `/review_and_commit`, from before the options, which asks
        for the checks: the one option there is, or the card without the plain
        Commit — and with no options, the project's warnings and its round, as
        it always had.
        """
        found = self._repository_for(chat_id)
        if found is None:
            await self._say(self._no_repository(chat_id), chat_id, thread_id)
            return
        options = found.commit_options
        if wanted := typed.strip():
            option = next(
                (one for key, one in options.items() if key.casefold() == wanted.casefold()), None
            )
            if option is not None:
                await self._propose_commit(chat_id, thread_id, option=option)
                return
            await self._say(
                f"<b>{html.escape(found.name)}</b> has no commit option called "
                f"<b>{html.escape(wanted)}</b>.",
                chat_id,
                thread_id,
            )
            if not options:
                return
        elif not options:
            await self._propose_commit(chat_id, thread_id, full=checked)
            return
        elif checked and len(options) == 1:
            await self._propose_commit(chat_id, thread_id, option=next(iter(options.values())))
            return
        offered = [] if checked else ["✅ <b>Commit</b> — checks nothing"]
        for option in options.values():
            does = [
                *([f"runs {', '.join(option.commands)}"] if option.commands else []),
                *([f"inspects {', '.join(option.inspections)}"] if option.inspections else []),
            ]
            offered.append(
                f"🧪 <b>{html.escape(option.name)}</b> — {html.escape(' · '.join(does))}"
            )
        await self._say(
            f"Commit <b>{html.escape(found.name)}</b> how?\n\n" + "\n".join(offered),
            chat_id,
            thread_id,
            reply_markup=cards.commit_choices(tuple(options), plain=not checked),
        )

    async def _propose_commit(
        self,
        chat_id: str,
        thread_id: int | None,
        *,
        full: bool = False,
        option: CommitOption | None = None,
    ) -> None:
        """Read the branch's uncommitted work and offer to commit it.

        Plain, it proposes a message and stops there — which is what most
        changes want, and what a change to `scripts/` wants every time. With a
        commit `option`, its commands and inspections run first, and the card
        carries what the project asked for besides: its warnings, and the round
        it offers instead of committing. `full` is those two alone, for
        `/review_and_commit` in a project without options.

        Chosen by a button rather than by a list of exceptions. A rule that
        says *these paths skip the gate* has to be maintained against a
        repository that keeps growing, and gets it wrong quietly; a button is
        pressed at the moment somebody already knows which they meant.
        """
        found = self._repository_for(chat_id)
        if found is None:
            await self._say(self._no_repository(chat_id), chat_id, thread_id)
            return
        project, path = found.name, found.path
        full = full or option is not None

        # Off the event loop: git is a subprocess, and the poller has approval
        # cards to keep delivering while this reads a repository.
        reading = time.monotonic()
        work = await asyncio.to_thread(commits.read, path, project)
        logger.info(
            "commit %s: read the working tree in %.1fs", project, time.monotonic() - reading
        )
        if work.blocked:
            said = f"\U0001f6ab {html.escape(work.blocked)}"
            if work.command:
                said += f"\n<pre>{html.escape(work.command)}</pre>"
            await self._say(said, chat_id, thread_id)
            return

        checks: tuple[str, ...] = ()
        content: str | None = None
        if option is not None:
            ran = await self._check_with(found, option, work, chat_id, thread_id)
            if ran is None:
                return
            checks, content = ran
        checked = commits.check(work, warn_if=found.warn_if) if full else commits.Checked()

        asked = commits.confirmation.inquiry(found.confirmation, path) if full else ""
        writing = time.monotonic()
        message, summary, flag = await self._write_message(chat_id, work, asked)
        logger.info(
            "commit %s: message written in %.1fs (flag: %s)",
            project,
            time.monotonic() - writing,
            "yes" if flag else "no",
        )
        if not message:
            await self._say(
                "Could not write a commit message, and this branch is not named "
                "for an issue to fall back on. Commit this one at the desk.",
                chat_id,
                thread_id,
            )
            return

        # The model's flag rides with Halyard's own warnings. Both say the same
        # thing to a person — look here before tapping — and splitting them into
        # two blocks would make the card an argument between two authors.
        alarms = (*checked.warnings, *((flag,) if flag else ()))
        offers_round = full and commits.confirmation.offered(found.confirmation)
        handle = self._proposals.add(
            project,
            path,
            work,
            message,
            summary,
            alarms,
            reviewed=offers_round,
            checks=checks,
            checked_content=content,
        )
        await self._say(
            commit_card.render(
                project=project,
                work=work,
                message=message,
                summary=summary,
                warnings=alarms,
                checks=checks,
            ),
            chat_id,
            thread_id,
            reply_markup=commit_card.keyboard(handle, confirmation=offers_round),
            **self._commit_card_about(handle, project, message),
        )

    async def _check_with(
        self,
        found: Project,
        option: CommitOption,
        work: commits.Uncommitted,
        chat_id: str,
        thread_id: int | None,
    ) -> tuple[tuple[str, ...], str] | None:
        """Run a commit option over the work: its commands, then its inspections.

        The lines its card carries, and the files it checked — or None, having
        said why there is no card: a command failed or did not run, a command
        is waiting for a label, another one is running here, or the files moved
        while they were checked. The commands run as a transition's do — one
        project command at a time, `/stop` ends one, a task label filled in —
        and the inspections read the change: what `commits.described` says of
        it, with the envelope a transition's inspections have.

        Only prose changed, nothing runs: no test suite or inspection of code
        has anything to say about it. The files are held to that all the same,
        since a file of code arriving afterwards would be committed unchecked.
        """
        name = f"<b>{html.escape(option.name)}</b>"
        if commits.validation.only_documentation(work):
            content = await asyncio.to_thread(frame.tree, found.path)
            if content is None:
                await self._say(
                    f"\U0001f6ab git could not say which files {name} would check, so "
                    "there is no card.",
                    chat_id,
                    thread_id,
                )
                return None
            await self._say(
                f"\U0001f4c4 Documentation only — {name} runs nothing for it.",
                chat_id,
                thread_id,
            )
            return (f"\U0001f4c4 {option.name} · documentation only, nothing run",), content.content

        lines = await self._command_lines(found, option.commands)
        if lines.missing:
            await self._ask_for_label(
                found,
                lines,
                kind=cards.PICKED_FOR_COMMIT,
                name=option.name,
                chat_id=chat_id,
                thread_id=thread_id,
            )
            return None
        # One at a time per project, as for `/command` and a transition: two
        # `make` runs in one directory fight over the same outputs.
        if option.commands and (busy := self._working.get(found.name)):
            await self._say(
                f"⏳ <b>{html.escape(busy)}</b> is still running in "
                f"<b>{html.escape(found.name)}</b>, so {name} did not run. One at a time.",
                chat_id,
                thread_id,
            )
            return None
        if option.commands:
            self._working[found.name] = f"commit {option.name}"
        # Said before it starts, not after. A project's own check can run for
        # minutes, and silence for minutes reads as nothing having happened.
        steps = []
        if option.commands:
            run = ", ".join(f"<code>{html.escape(lines.lines[c])}</code>" for c in option.commands)
            steps.append(f"running {run}")
        if option.inspections:
            steps.append(f"inspecting {html.escape(', '.join(option.inspections))}")
        started = time.monotonic()
        try:
            before = await asyncio.to_thread(frame.tree, found.path)
            if before is None:
                await self._say(
                    f"\U0001f6ab git could not say which files {name} would check, so "
                    "nothing was run.",
                    chat_id,
                    thread_id,
                )
                return None
            await self._say(
                f"⏳ {name} — {', then '.join(steps)}…", chat_id, thread_id, status=True
            )
            ran, stopped = await transitioning.run_commands(
                option.commands,
                lines=lines.lines,
                not_run=found.commands_not_run,
                runner=_Running(
                    self,
                    found.path,
                    chat_id,
                    thread_id,
                    found.name,
                    ran_for=commands_journal.RanFor(commit_option=option.name),
                ),
                about=f"Commit option {option.name}",
                stop_at=(commands_running.FAILED, commands_running.NOT_RUN),
            )
            if stopped is not None:
                # No card at all. A failing check is a fact rather than a
                # judgement, so there is nothing here for somebody to weigh.
                await self._say(self._check_stopped(option, *ran[-1]), chat_id, thread_id)
                return None
            answers = await self._inspect_change(found, option, work, ran, chat_id, thread_id)
            after = await asyncio.to_thread(frame.tree, found.path)
        finally:
            if option.commands:
                self._working.pop(found.name, None)
        logger.info(
            "commit %s: %s checked %d files in %.1fs",
            found.name,
            option.name,
            len(work.changes),
            time.monotonic() - started,
        )
        if after is None or after.content != before.content:
            await self._say(
                f"\U0001f6ab The files changed while {name} checked them, so there is no "
                "card: what it checked is not what a commit would take. /commit again to "
                "check them as they are now.",
                chat_id,
                thread_id,
            )
            return None
        passed = (
            f"✅ {option.name} · {command.name} passed · {self._elapsed(result.seconds)}"
            for command, result in ran
        )
        inspected = (
            f"\U0001f50e {option.name} · {answer.name} {answer.status.value}" for answer in answers
        )
        return (*passed, *inspected), before.content

    def _check_stopped(
        self,
        option: CommitOption,
        command: commands_offered.Command,
        result: commands_running.Result,
    ) -> str:
        """What a commit option's command that failed, or did not run, says in
        the chat — with the end of what it printed."""
        took = self._elapsed(result.seconds)
        if result.stopped:
            how = f"was stopped from the chat after {took}"
        elif result.timed_out:
            how = f"was stopped after {self._took_or_limit(result)}"
        elif result.exit_code is None:
            how = "could not be started"
        elif commands_running.outcome(result, command.not_run) == commands_running.FAILED:
            how = f"failed after {took}"
        else:
            how = f"did not run (exit {result.exit_code})"
        said = (
            f"\U0001f6ab <b>{html.escape(command.name)}</b> {how}, so "
            f"<b>{html.escape(option.name)}</b> stopped there. Nothing was committed."
        )
        if result.output:
            said += f"\n\n<pre>{html.escape(result.output)}</pre>"
        return said

    async def _inspect_change(
        self,
        found: Project,
        option: CommitOption,
        work: commits.Uncommitted,
        ran: Sequence[tuple[commands_offered.Command, commands_running.Result]],
        chat_id: str,
        thread_id: int | None,
    ) -> tuple[inspecting.Answer, ...]:
        """A commit option's inspections over the change it would commit, each
        answer said in the chat as it would be for `/inspect`.

        They read what Halyard can say of the change rather than the chat's
        last reply: the change is what is about to be committed, and a reply
        may be about something else. The envelope is a transition's — where the
        repository stands, and what each command did.
        """
        if not option.inspections:
            return ()
        labels = await self._task_labels(found)
        known = await asyncio.to_thread(
            partial(frame.context, found.path, found.name, labels=labels)
        )
        change = await asyncio.to_thread(commits.described, found.path)
        answers = await transitioning.run_inspections(
            option.inspections,
            project_inspections=found.inspections,
            project=found.path,
            context=[
                *known,
                *(commands_running.summary(c.name, c.line, r, c.not_run) for c, r in ran),
            ],
            note="",
            reply=change,
            asker=self._inspector(chat_id, (chat_id, thread_id)),
            model=self._inspection_model.model or INSPECTION_MODEL,
            effort=self._inspection_model.effort,
            models=found.inspection_models,
            timeout=INSPECTION_TIMEOUT_SECONDS,
            about=f"commit option {option.name}, the change on {work.branch}",
            keeper=await self._keeper(found),
        )
        for answer in answers:
            await self._say_answer(answer, chat_id, thread_id)
        return answers

    async def _rewrite_commit(
        self, handle: str, text: str, chat_id: str, thread_id: int | None, user: str
    ) -> None:
        """Replace a proposed message with one somebody typed.

        Deliberately not a commit. The card comes back with the new wording and
        the same buttons, because the invariant worth keeping is that exactly
        one thing in this flow commits, and it is the Commit button — a typo
        typed on a phone should not be a commit nobody agreed to.
        """
        proposal = self._proposals.peek(handle)
        if proposal is None:
            await self._say("That commit is no longer open.", chat_id, thread_id)
            return
        written = commits.assemble(proposal.work.reference, text)
        if not written:
            await self._say("That message is empty.", chat_id, thread_id)
            return
        reworded = self._proposals.reword(handle, written)
        if reworded is None:
            await self._say("That commit is no longer open.", chat_id, thread_id)
            return
        # The card it replaces closes once the new one is there. Left live, its
        # Commit would commit the new wording under the old one's text.
        before = self._desk.of("commit", handle)
        card = await self._say(
            commit_card.render(
                project=reworded.project,
                work=reworded.work,
                message=reworded.message,
                summary=reworded.summary,
                warnings=reworded.warnings,
                checks=reworded.checks,
            ),
            chat_id,
            thread_id,
            reply_markup=commit_card.keyboard(handle, confirmation=reworded.reviewed),
            **self._commit_card_about(handle, reworded.project, reworded.message),
        )
        if card is not None:
            for old in before:
                await self._desk.close_card(
                    old, outcome="✏️ <i>Reworded — the card below is the one to answer.</i>"
                )

    def _commit_card_about(self, handle: str, project: str, message: str) -> dict:
        """What a commit card is about, for the desk: the proposal its buttons
        carry, good until the proposal is stale — and what the card says then."""
        return {
            "kind": "commit",
            "key": handle,
            "expires_at": self._proposals.deadline(handle),
            "ending": lambda how, by: commit_card.render_resolved(
                project=project,
                message=message,
                outcome="⌛ EXPIRED — /commit again to see the branch as it is now",
                by=None,
            ),
        }

    async def _decide_commit(
        self, proposed: tuple[str, str], user_id: str, query_id: str, callback: dict
    ) -> None:
        """A button under a commit card."""
        handle, action = proposed
        # Checked exactly as an approval is. This one writes to a repository.
        if user_id not in self._authorized:
            await self._record(unauthorized_callback(actor=f"tg:{user_id}", channel="telegram"))
            logger.warning("Ignoring a commit button from unauthorized user %s", user_id)
            await self._dismiss(query_id)
            return

        message = callback.get("message") or {}
        here = str((message.get("chat") or {}).get("id") or "") or None
        thread_id = message.get("message_thread_id")
        message_id = message.get("message_id")

        if action == commit_card.REWRITE:
            # Left in place: the sentence still has to find it.
            if handle not in self._proposals:
                await self._dismiss(query_id, "That commit is no longer open.")
                await self._commit_card_gone(message, here)
                return
            await self._dismiss(query_id)
            await self._say(
                ASK_FOR_MESSAGE.format(handle=handle),
                here or "",
                thread_id,
                reply_markup={"force_reply": True},
            )
            return

        # Taken rather than read. That is what stops a second tap making a
        # second commit; there is no nonce to check.
        proposal = self._proposals.take(handle)
        if proposal is None:
            await self._dismiss(query_id, "That commit is no longer open.")
            await self._commit_card_gone(message, here)
            return

        if action == commit_card.CONFIRM:
            await self._dismiss(query_id, "Sending the round…")
            self._detach(
                self._send_confirmation(proposal, here or "", thread_id, user_id, message_id),
                "confirmation round",
            )
            return

        if action == commit_card.DROP:
            await self._dismiss(query_id, "Cancelled.")
            await self._settle_commit(proposal, "\u2716\ufe0f CANCELLED", user_id, here, message_id)
            return

        if (moved := await self._moved_since_checked(proposal)) is not None:
            # A commit takes the tree as it is now, so one that moved since its
            # option checked it would commit what nobody checked. Refused, and
            # the proposal spent: a fresh `/commit` checks the files as they are.
            await self._dismiss(query_id, "Nothing was committed.")
            await self._say(
                f"\U0001f6ab {moved}, so nothing was committed. /commit again to check "
                "them as they are now.",
                here or "",
                thread_id,
            )
            await self._settle_commit(
                proposal,
                "\U0001f6ab NOT COMMITTED \u2014 the files changed since they were checked",
                user_id,
                here,
                message_id,
            )
            return

        try:
            sha = await asyncio.to_thread(commits.commit, proposal.path, proposal.message)
        except Exception as refused:
            logger.warning("A commit from Telegram failed", exc_info=True)
            await self._dismiss(query_id, "git refused.")
            await self._say(
                f"\U0001f6ab git refused: {html.escape(str(refused))}", here or "", thread_id
            )
            # The proposal is spent: its card says so, and a fresh `/commit`
            # reads the branch as it is after whatever git objected to.
            await self._settle_commit(
                proposal, "\U0001f6ab NOT COMMITTED \u2014 git refused", user_id, here, message_id
            )
            return

        committed, pushed = self._clock(), False
        # Said out loud, not only by editing the card. A toast disappears and an
        # edit two screens up is easy to scroll past; the one thing somebody
        # needs to leave with is that it happened, and what it is called.
        branch = proposal.work.branch
        done = [
            f"\u2705 <b>Committed</b> <code>{html.escape(sha)}</code> "
            f"on <code>{html.escape(branch)}</code>",
            "",
            f"<pre>{html.escape(proposal.message)}</pre>",
        ]
        outcome = f"\u2705 COMMITTED {sha}"

        if action == commit_card.SEND:
            await self._dismiss(query_id, f"Committed {sha}, pushing\u2026")
            try:
                where = await asyncio.to_thread(commits.push, proposal.path, branch)
            except Exception as refused:
                logger.warning("A push from Telegram failed", exc_info=True)
                # The commit is made and safe; only the push failed. Saying
                # which is the difference between "tap it again" and "somebody
                # else moved the branch, go to a desk".
                done += ["", f"\U0001f6ab but the push failed: {html.escape(str(refused))}"]
                if command := getattr(refused, "command", None):
                    done.append(f"<pre>{html.escape(command)}</pre>")
                outcome = f"\u2705 COMMITTED {sha} \u2014 not pushed"
            else:
                pushed = True
                done[0] += f"\n\U0001f680 <b>Pushed</b> to <code>{html.escape(where)}</code>"
                outcome = f"\U0001f680 PUSHED {sha}"
        else:
            await self._dismiss(query_id, f"Committed {sha}")

        if self._database is not None:
            self._detach(
                asyncio.to_thread(
                    partial(
                        commits_journal.record,
                        self._database,
                        at=committed,
                        project=proposal.project,
                        work=work_of(branch, proposal.project),
                        repository=proposal.path,
                        branch=branch,
                        revision=sha,
                        pushed=pushed,
                    )
                ),
                f"keep commit {sha}",
            )
        await self._say("\n".join(done), here or "", thread_id)
        await self._settle_commit(proposal, outcome, user_id, here, message_id)

        found = self._repositories.get(proposal.project)
        if found is not None and found.post_mortems is not None:
            self._detach(
                self._label_from_post_mortems(found, proposal.path, sha, here or "", thread_id),
                f"label from post-mortems in {sha}",
            )

    async def _label_from_post_mortems(
        self, found: Project, path: Path, sha: str, chat_id: str, thread_id: int | None
    ) -> None:
        """Put the labels of each post-mortem a commit brought in on its tasks.

        The chat hears of the labels that went on. What could not be used goes
        to the log and no further: a label is a convenience, and whoever is
        writing a post-mortem has something worse to attend to.
        """
        assert found.post_mortems is not None
        files = await asyncio.to_thread(commits.brought_in, path, sha, found.post_mortems.path)
        files = [(name, text) for name, text in files if post_mortems.is_one(name)]
        if not files:
            return
        origin = await asyncio.to_thread(task_tracker.origin_of, path)
        forge, unreachable = None, "the repository has no origin, so nothing was labelled"
        if origin is not None:
            try:
                forge = task_tracker.build(origin, self._forge_tokens, declared=found.forge)
            except task_tracker.ForgeError as refused:
                unreachable = str(refused)

        said: list[str] = []
        for name, text in files:
            one = post_mortems.read(
                name,
                text,
                project=found.name,
                origin=origin,
                called=found.post_mortems.header,
            )
            put: dict[int, tuple[str, ...]] = {}
            trouble = list(one.trouble)
            if one.labels and one.tasks and forge is None:
                trouble.append(unreachable)
            for number in one.tasks if one.labels and forge is not None else ():
                try:
                    added = await asyncio.wait_for(
                        post_mortems.label(forge, number, one.labels),
                        timeout=LABELS_TIMEOUT_SECONDS,
                    )
                except (task_tracker.ForgeError, TimeoutError) as refused:
                    trouble.append(f"{found.name}#{number}: {str(refused) or 'no answer in time'}")
                    continue
                if added:
                    put[number] = added
            new = post_mortems.unlisted(
                dict.fromkeys(label for labels in put.values() for label in labels),
                found.post_mortems.labels,
            )
            if new:
                trouble.append(f"not in `post_mortems: labels:`: {', '.join(new)}")
            logger.info(
                "Post-mortem %s in %s: labelled %s; %s",
                one.name,
                found.name,
                {number: list(labels) for number, labels in put.items()} or "nothing",
                "; ".join(trouble) or "nothing wrong with it",
            )
            if put:
                said.append(commit_card.render_post_mortem(one.name, found.name, put))
        # Together: a commit that completes old ones brings in dozens at once.
        for message in commit_card.together(said):
            await self._say(message, chat_id, thread_id)

    async def _moved_since_checked(self, proposal: commits.Proposal) -> str | None:
        """Why a proposal's files are not the ones its commit option checked,
        or None when they are — or when nothing checked them."""
        if proposal.checked_content is None:
            return None
        now = await asyncio.to_thread(frame.tree, proposal.path)
        if now is None:
            return "git could not say whether the files changed since they were checked"
        if now.content != proposal.checked_content:
            return "The files changed since they were checked"
        return None

    async def _send_confirmation(
        self,
        proposal,
        chat_id: str,
        thread_id: int | None,
        user_id: str,
        message_id: int | None,
    ) -> None:
        """Hand the project's round to its navigator, and commit nothing.

        The proposal is already taken by the time this runs, and stays taken.
        A round exists to change something — another look, a fix, another turn
        with the driver — so the card it came from describes a working tree that
        is about to be out of date. Committing afterwards is a fresh `/commit`,
        which reads the branch again.
        """
        found = self._repositories.get(proposal.project)
        round_text = commits.confirmation.review(
            found.confirmation if found else None, proposal.path
        )
        if not round_text:
            await self._say("That project has no confirmation round to send.", chat_id, thread_id)
            await self._settle_commit(
                proposal,
                "\u2716\ufe0f NO ROUND SENT \u2014 none configured",
                user_id,
                chat_id,
                message_id,
            )
            return

        seat = next(
            (
                one
                for one in self._seats
                if one.project == proposal.project and one.role is Role.NAVIGATOR
            ),
            None,
        )
        if seat is None:
            await self._say(
                f"<b>{html.escape(proposal.project)}</b> has no navigator to ask.",
                chat_id,
                thread_id,
            )
            await self._settle_commit(
                proposal,
                "\u2716\ufe0f NO ROUND SENT \u2014 no navigator",
                user_id,
                chat_id,
                message_id,
            )
            return

        await self._settle_commit(
            proposal,
            f"\U0001f50d CONFIRMATION ROUND \u2014 sent to {seat.label}",
            user_id,
            chat_id,
            message_id,
        )
        # Through the same path a person uses, so the round lands in the
        # navigator's own conversation and is readable there afterwards.
        await self._forward_to_seat(
            f"{seat.label} {round_text}", f"tg:{user_id}", chat_id, thread_id
        )

    async def _commit_card_gone(self, message: dict, chat_id: str | None) -> None:
        """Close a commit card whose proposal is gone — answered on another
        card, or stale — so it stops offering what it can no longer do."""
        await self._desk.close(
            chat_id,
            message.get("message_id"),
            outcome="⌛ <i>No longer open — /commit again to see the branch as it is now.</i>",
            shown=message.get("text") or "",
        )

    async def _settle_commit(
        self,
        proposal,
        outcome: str,
        user_id: str,
        chat_id: str | None,
        message_id: int | None,
    ) -> None:
        """Edit the card to say what happened, so scrolling back is honest."""
        await self._desk.close(
            chat_id or self._chat_id,
            message_id,
            text=commit_card.render_resolved(
                project=proposal.project,
                message=proposal.message,
                outcome=outcome,
                by=f"tg:{user_id}",
            ),
        )

    async def _forward_last(
        self, label: str, actor: str, chat_id: str, thread_id: int | None
    ) -> None:
        """Hand the last thing said in this chat to another seat.

        The other half of `/to`, and the half somebody reaches for more often:
        an agent has just written a page and it needs to go to the seat that
        can act on it. Retyping it is not an option, and replying to it means
        finding it again above whatever has been said since.

        Nothing is remembered between the tap and the send. The message is
        already on disk — kept whole, before Telegram split it — so a bare
        `/forward` can offer the seats and the button can finish on its own.
        That is what `/to` cannot do, and why this is a separate command rather
        than a mode of that one.
        """
        kept = self._kept(chat_id, SAID_FILE)
        if kept is None:
            await self._say("Nothing here is keeping track of replies.", chat_id, thread_id)
            return

        said = last_said.last(kept, chat_id)
        if said is None:
            await self._say(
                "Nothing has been said in this chat yet, so there is nothing to hand on.",
                chat_id,
                thread_id,
            )
            return

        label = (label or "").strip()
        if not label:
            keyboard = cards.forward_choices(*self._agents_to_offer(chat_id))
            if keyboard is None:
                await self._say(self._seat_list(), chat_id, thread_id)
                return
            when = _local(said.at).strftime("%H:%M")
            await self._say(
                f"Hand the reply from <b>{when}</b> to which agent?"
                f"\n\n<i>{html.escape(said.text[:200])}"
                f"{'…' if len(said.text) > 200 else ''}</i>",
                chat_id,
                thread_id,
                reply_markup=keyboard,
            )
            return

        if said.stale(self._clock()):
            # Said rather than refused: it is still what arrived, and somebody
            # who asked for it may well mean it. But a day-old reply handed to
            # an agent as though it were current is worth a sentence.
            await self._say(
                f"That reply is from {_local(said.at):%d %b %H:%M} — sending it anyway.",
                chat_id,
                thread_id,
            )

        logger.info("Forwarding to agent %s from %s: %r", label, actor, said.text[:60])
        await self._forward_to_seat(f"{label} {said.text}", actor, chat_id, thread_id)

    async def _run_inspection(self, typed: str, chat_id: str, thread_id: int | None) -> None:
        """`/inspect` — offer this project's inspections, or run the named one.

        The shape `/label` and `/command` have: a button per inspection, and the
        one pressed runs. It runs over the last reply in this chat, as a model
        turn of its own, with the inspection's text and what Halyard can see of the
        repository. A turn that could not be had is said as unmeasured rather
        than left out, because a missing answer reads exactly like a clean one.

        Whatever follows the name goes in as a note: `/inspect proof delivery`
        says which stage the reply belongs to, which is what most inspections
        ask first.
        """
        found = self._repository_for(chat_id)
        if found is None:
            await self._say(self._no_repository(chat_id), chat_id, thread_id)
            return
        if not found.inspections:
            await self._say(
                f"<b>{html.escape(found.name)}</b> has no <code>inspections:</code> in "
                "<code>halyard.yaml</code>.",
                chat_id,
                thread_id,
            )
            return
        kept = self._kept(chat_id, SAID_FILE)
        said = last_said.last(kept, chat_id) if kept else None
        if said is None:
            await self._say(
                "Nothing has been said in this chat yet, so there is nothing to inspect.",
                chat_id,
                thread_id,
            )
            return

        wanted, _, note = typed.strip().partition(" ")
        if not wanted:
            await self._say(
                f"Inspect the reply from <b>{_local(said.at):%H:%M}</b> with which one?",
                chat_id,
                thread_id,
                reply_markup=cards.inspection_choices(tuple(found.inspections)),
            )
            return
        name = next((key for key in found.inspections if key.casefold() == wanted.casefold()), None)
        if name is None:
            await self._say(
                f"<b>{html.escape(found.name)}</b> has no inspection called "
                f"<b>{html.escape(wanted)}</b>.",
                chat_id,
                thread_id,
            )
            await self._run_inspection("", chat_id, thread_id)
            return

        chosen = found.inspection_models.get(name, ModelChoice()).over(self._inspection_model)
        if self._one_shot_for(chosen.model) is None:
            from halyard.agents import registry

            refused = registry.unattended_refusal(chosen.model)
            await self._say(
                f"🚫 {html.escape(refused)}."
                if refused
                else f"No runtime here can take a turn on <b>{html.escape(str(chosen.model))}</b>.",
                chat_id,
                thread_id,
            )
            return
        asker = self._inspector(chat_id, (chat_id, thread_id))

        path = found.inspections[name]
        arrived = _local(said.at).strftime("%H:%M")
        await self._say(
            f"\U0001f50e <b>{html.escape(name)}</b> is reading the last reply here "
            f"({arrived}, {len(said.text):,} characters) with "
            f"<code>{html.escape(str(path))}</code>…",
            chat_id,
            thread_id,
            status=True,
        )
        labels = await self._task_labels(found)
        known = await asyncio.to_thread(
            partial(
                frame.context,
                found.path,
                found.name,
                replied=arrived,
                reply=_files_of(said),
                labels=labels,
            )
        )
        answer = await inspecting.run(
            name,
            path,
            project=found.path,
            context=known,
            note=note.strip(),
            reply=said.text,
            asker=asker,
            model=chosen.model or INSPECTION_MODEL,
            effort=chosen.effort,
            timeout=INSPECTION_TIMEOUT_SECONDS,
            keeper=await self._keeper(found),
            about=(
                f"reply {arrived}, {len(said.text)} chars, "
                f"from {said.agent_id or '?'} {said.session_id or '?'}"
            ),
        )
        if not answer.measured:
            await self._say_answer(answer, chat_id, thread_id)
            return
        halyard_said = inspecting.not_run_block(answer.not_run)
        findings = answer.text + (f"\n\n{halyard_said}" if halyard_said else "")
        # Kept whole — what ran, on what, what it found, and the reply itself —
        # so a button under the answer hands a seat something it can read cold,
        # not just the piece of the answer the button sits under.
        if (results := self._kept(chat_id, RESULTS_FILE)) is not None:
            last_said.remember(
                results,
                chat_id=f"{chat_id}|{name}",
                text=inspecting.handed_on(
                    name,
                    path=path,
                    version=answer.version,
                    author=_seat_name(for_chat(self._seats, chat_id)) or "this chat",
                    arrived=arrived,
                    context=known,
                    findings=findings,
                    reply=said.text,
                ),
            )
        await self._say_answer(
            answer,
            chat_id,
            thread_id,
            onward=cards.result_choices(name, tuple(seat.label for seat in self._seats)),
        )

    async def _say_answer(
        self,
        answer: inspecting.Answer,
        chat_id: str,
        thread_id: int | None,
        *,
        onward: dict | None = None,
    ) -> None:
        """An inspection's answer in the chat: its name and how it came out,
        then the model's text, split for Telegram — `onward` under the last
        piece — and Halyard's own words about reads that never ran under it."""
        name = html.escape(answer.name)
        halyard_said = html.escape(inspecting.not_run_block(answer.not_run))
        if not answer.measured:
            await self._say(
                f"<b>{name}</b> · {html.escape(inspecting.said(answer))}"
                + (f"\n\n{halyard_said}" if halyard_said else ""),
                chat_id,
                thread_id,
            )
            return
        pieces = cards.split_for_telegram(answer.text)
        # Outside the model's block, so it reads as Halyard's — under the last
        # piece when it fits there, after it otherwise.
        tail = halyard_said
        alone = bool(tail) and len(pieces[-1]) + len(tail) > cards.CHUNK_LIMIT
        status = html.escape(inspecting.said(answer))
        for index, chunk in enumerate(pieces):
            head = f"<b>{name}</b> · {status}\n" if index == 0 else ""
            last = index == len(pieces) - 1
            said = f"\n\n{tail}" if last and tail and not alone else ""
            await self._say(
                f"{head}<pre>{html.escape(chunk)}</pre>{said}",
                chat_id,
                thread_id,
                reply_markup=onward if last else None,
            )
        if alone:
            await self._say(tail, chat_id, thread_id)

    async def _send_result(
        self, value: str, actor: str, chat_id: str, thread_id: int | None
    ) -> None:
        """Hand an inspection's answer to a seat: the whole of it, as it was kept.

        Not the piece the button sits under — a long answer is split for
        Telegram — and with the line that says what it is, so the session it
        lands in can tell a finding from an instruction.
        """
        inspection, _, label = value.partition(">")
        results = self._kept(chat_id, RESULTS_FILE)
        kept = (
            last_said.last(results, f"{chat_id}|{inspection}")
            if results and inspection and label
            else None
        )
        if kept is None:
            await self._say(
                "That result is no longer kept here. Run the inspection again.",
                chat_id,
                thread_id,
            )
            return
        logger.info("Inspection %s result sent to %s by %s", inspection, label, actor)
        # Who it is for, in the words the configuration already has: the seat
        # and its role. The rest was written when the inspection answered.
        target = next((s for s in self._seats if s.label.casefold() == label.casefold()), None)
        greeting = f"To {_seat_name(target) or label}, from Halyard."
        await self._forward_to_seat(f"{label} {greeting}\n\n{kept.text}", actor, chat_id, thread_id)

    def _one_shot_for(self, model: str | None):
        """The runner a one-shot turn on `model` takes — an inspection, a
        commit message — or None when nothing here can take one.

        Chosen by the model, never by the chat the turn is asked from. It was
        the default runtime whatever the chat, because the models these turns
        named were that runtime's words: opencode reads `sonnet` as no model at
        all, and Codex refuses it. Now the model says which runtime it belongs
        to — `gpt-5.6-terra` is Codex's — so a report from any agent is
        inspected, and a message written, on the runtime that model runs on.
        See `registry.for_model`. None too for a model whose runtime Halyard
        puts no work to by itself, whatever its runner could do: see
        `RuntimeSpec.refuses_unattended`.
        """
        from halyard.agents import registry

        runtime = registry.for_model(model)
        if registry.refuses_unattended(runtime):
            return None
        runner = self._runners.get(runtime) or (
            self._runner if runtime == registry.DEFAULT else None
        )
        return runner if hasattr(runner, "ask") else None

    def _inspector(
        self,
        chat_id: str,
        destination: tuple[str, int | None],
        about: str = "",
        status: StepStatus | None = None,
    ) -> _Inspecting:
        """Inspections whose answers go to `destination` — and so does anything
        an inspection asks to run. Each takes its turn on its model's runtime.
        `about` is the run a workflow step's inspections are for, and `status`
        its line on the run's card."""
        return _Inspecting(
            self,
            destination,
            project=self._project_name_for(chat_id),
            about=about,
            status=status,
        )

    async def _keeper(self, found: Project, counted: StepRounds | None = None) -> _Keeping | None:
        """Where this project's inspection runs are kept, or None when they are
        not — `keep_inspections` off, or no database to keep them in."""
        if not self._keep_inspections or self._database is None:
            return None
        return _Keeping(
            self,
            project=found.name,
            work=await self._work_item(found),
            counted=counted,
        )

    def _destination_of(self, seat: Seat) -> tuple[str, int | None]:
        """Where a seat's traffic goes: its own chat, or the default one."""
        return (parse_destination(seat.chat) if seat.chat else None) or (self._chat_id, None)

    async def _stop_inspection(self, session: str, actor: str) -> None:
        """End an inspection's turn, closing any other card it still has open.

        Those are denied and closed before the turn is cancelled, while the
        inspection is still known and its cards can still say whose they were.
        """
        running = self._inspecting.get(session)
        if running is None:
            return
        running.stopped_by = actor
        # Under every id its turn ran by: a Codex thread's cards carry its own.
        for ident in sorted(running.sessions):
            await self._close_cards_of(ident, actor, "the inspection")
        logger.info("Inspection %s stopped by %s", running.name, actor)
        running.turn.cancel()

    async def _close_cards_of(self, session: str, actor: str, what: str) -> int:
        """Deny and close every card a stopped turn still has open. How many."""
        closed = 0
        for request, message_id, chat_id, _ in list(self._open.values()):
            if request.session_id != session:
                continue
            if await self._store.resolution_of(request.request_id) is not None:
                continue
            with contextlib.suppress(UnknownApprovalError):
                await self._store.deny(
                    request.request_id,
                    reason=ResolutionReason.USER,
                    note=f"Denied: {actor} stopped {what} that asked for this.",
                )
            await self._settle_card(request, message_id, chat_id, "stop", actor)
            closed += 1
        return closed

    async def _stop_turn(self, actor: str, chat_id: str, thread_id: int | None) -> None:
        """End what is running for this chat: a project command — a
        transition's or `/command`'s — and the turn sent into its session,
        with the cards that turn left open.

        Claude Code and Codex: only a turn Halyard started. One typed at the
        desk, or queued into a Codex thread open in its app, runs there and is
        stopped there. opencode: whatever turn its session has going, which
        opencode itself knows. Antigravity: whatever turn its conversation has
        going, at its next step. A runtime this cannot stop says so rather than
        pretending.

        A command stopped in a transition is a command that did not run, so the
        transition stops there, and a workflow is held at that step.
        """
        command = self._stop_command(chat_id, actor)
        found = await self._session_for(chat_id)
        stopping = getattr(found.runner, "stop", None) if found is not None else None
        stopped = False
        if found is not None and stopping is not None:
            stopped = stopping(found.session_id, cwd=found.cwd)
            if inspect.isawaitable(stopped):
                stopped = await stopped
        # Asked, not ended: what is going finishes first, and the chat is told
        # when the turn has stopped.
        later = bool(stopped) and getattr(found.runner, "stops_at_next_step", False)
        if stopped and not later and found is not None:
            # Noted before anything else is awaited: a message waiting behind
            # the turn goes with it as the turn ends, and asks who stopped it.
            times, _ = self._stopped_in.get(found.session_id, (0, ""))
            self._stopped_in[found.session_id] = (times + 1, actor)
        if not command and not stopped:
            if found is None:
                said = "No agent session is tied to this chat, and no command is running here."
            elif stopping is None:
                said = f"A turn in {html.escape(found.runner.id)} cannot be stopped from here yet."
            else:
                said = (
                    "Nothing that can be stopped from here is running in that session. A "
                    "Claude Code or Codex turn typed at the desk, or queued into a Codex "
                    "thread open in its app, is stopped there."
                )
            await self._say(said, chat_id, thread_id)
            return
        parts = []
        if command:
            parts.append(f"<b>{html.escape(command)}</b> ended, with everything it started.")
        if later:
            logger.info("The turn in %s is to stop at its next step: %s", found.session_id, actor)
            parts.append(
                "The agent's turn ends at its next step: a command or an answer already "
                "going finishes first."
            )
        elif stopped and found is not None:
            closed = await self._close_cards_of(found.session_id, actor, "the turn")
            logger.info("The turn in %s was stopped by %s", found.session_id, actor)
            cards_said = (
                f" {closed} open card{'s' if closed != 1 else ''} closed." if closed else ""
            )
            parts.append(f"The agent's turn: what it already did stays done.{cards_said}")
        heading = "Stopping." if later and not command else "Stopped."
        await self._say(f"⏹ <b>{heading}</b> {' '.join(parts)}", chat_id, thread_id)
        landing = self._step_turns.pop(found.session_id, None) if stopped and found else None
        if landing is not None:
            # A workflow's step was that turn's: stopped before its answer, the
            # run would wait for one nothing is writing. It stops instead, while
            # it still waits on that step — not once the answer came.
            await landing.halted(actor)

    def _stop_command(self, chat_id: str, actor: str) -> str | None:
        """End the project command running for this chat's project, if one is.
        What it was, as the project's busy marker names it."""
        found = self._repository_for(chat_id)
        stop = self._stops.get(found.name) if found is not None else None
        if found is None or stop is None or stop.is_set():
            return None
        stop.set()
        what = self._working.get(found.name) or "The command"
        logger.info("%s in %s stopped by %s", what, found.name, actor)
        return what

    async def _reach_quietly(self, found: Project):
        """The forge and the task this project's branch is for, or None.

        `_reach_task` without the telling: nobody asked for what needs this, so
        a branch not named for a task, or a remote with no tracker behind it, is
        said only in the log.
        """
        if found.path is None:
            return None
        branch = await asyncio.to_thread(task_tracker.current_branch, found.path)
        number = task_tracker.number_of(branch or "")
        if number is None:
            return None
        origin = await asyncio.to_thread(task_tracker.origin_of, found.path)
        if origin is None:
            logger.info("%s#%d: the repository has no origin to ask", found.name, number)
            return None
        try:
            forge = task_tracker.build(origin, self._forge_tokens, declared=found.forge)
        except task_tracker.ForgeError as refused:
            logger.info("%s#%d: %s", found.name, number, refused)
            return None
        return forge, number

    async def _labels_on_task(self, found: Project) -> tuple[int | None, tuple[str, ...]]:
        """The task this project's branch is for, and the labels it carries.

        `(None, ())` for a branch naming no task that can be reached, and the
        number with no labels when the tracker would not say. Quiet, as
        `_task_labels` is: a command that needed a label asks for it anyway.
        """
        reached = await self._reach_quietly(found)
        if reached is None:
            return None, ()
        forge, number = reached
        try:
            task = await asyncio.wait_for(forge.task(number), timeout=LABELS_TIMEOUT_SECONDS)
        except (task_tracker.ForgeError, TimeoutError) as refused:
            logger.info(
                "No labels read from %s#%d for its commands: %s",
                found.name,
                number,
                str(refused) or "no answer in time",
            )
            return number, ()
        except Exception:
            logger.warning(
                "Could not read %s#%d's labels for its commands", found.name, number, exc_info=True
            )
            return number, ()
        return number, tuple(task.labels)

    async def _command_lines(self, found: Project, names: Sequence[str]) -> _Lines:
        """The lines these commands run as, each label they take filled in.

        From the task the branch is for, then from a label picked for this work
        since Halyard started — the task wins, being where a label is kept. A
        command taking none runs as written, and costs no call to the tracker.
        See `halyard.commands.labels`.
        """
        written = {name: found.commands.get(name, "") for name in names}
        wanted = {group for line in written.values() for group in command_labels.groups_in(line)}
        if not wanted:
            return _Lines(lines=written)
        task, carried = await self._labels_on_task(found)
        work = await self._work_item(found) or ""
        groups = {group: found.label_groups.get(group, ()) for group in wanted}
        values = {
            **self._picked.get((found.name, work), {}),
            **command_labels.values_from(groups, carried),
        }
        for name, line in written.items():
            if gaps := command_labels.missing(line, values):
                return _Lines(lines={}, missing=gaps[0], needing=name, task=task)
        filled = {name: command_labels.filled(line, values) for name, line in written.items()}
        for name in written:
            if filled[name] != written[name]:
                logger.info("%s for %s runs as: %s", name, work or found.name, filled[name])
        return _Lines(lines=filled, task=task)

    async def _ask_for_label(
        self,
        found: Project,
        lines: _Lines,
        *,
        kind: str,
        name: str,
        chat_id: str,
        thread_id: int | None,
        workflow: str | None = None,
        lead: str = "",
        card_key: str = "",
    ) -> None:
        """Offer a group's labels for a command the task gave no value.

        The tap puts the label on the task, so the next time — a second round,
        the other machine — nobody is asked; with no task to put it on, it is
        kept for this work until Halyard restarts.
        """
        group = lines.missing
        offered = found.label_groups.get(group, ())
        buttons = cards.label_picks(
            kind, name, list(found.label_groups).index(group), offered, workflow=workflow
        )
        if lines.task is not None:
            where = f"<b>{html.escape(found.name)}#{lines.task}</b> has none"
            after = "it goes on the task"
        else:
            where = "this branch names no task to read one from"
            after = "it is kept for this work until Halyard restarts"
        pick = f"Pick one — {after}." if buttons else "Put one on the task and press it again."
        asked = (
            f"{lead}\U0001f3f7 <b>{html.escape(lines.needing)}</b> takes the task's "
            f"<b>{html.escape(group)}</b> label, and {where}. {pick}"
        )
        if card_key:
            # Under a workflow's step: the run's card while it waits for a label.
            await self._say_about_run(card_key, asked, chat_id, thread_id, buttons)
        else:
            await self._say(asked, chat_id, thread_id, reply_markup=buttons)

    async def _label_picked(
        self,
        value: str,
        chat_id: str,
        thread_id: int | None,
        actor: str,
        *,
        card: dict | None = None,
    ) -> None:
        """A label tapped for a command: onto the task, kept for this work, and
        whatever needed it pressed again. `card` is the one it was tapped on,
        closed saying which once the label is known."""
        head, _, place = value.rpartition(">")
        head, _, group_place = head.rpartition(">")
        kind, name = head[:1], head[1:]
        found = self._repository_for(chat_id)
        if found is None:
            await self._say(self._no_repository(chat_id), chat_id, thread_id)
            return
        try:
            group = list(found.label_groups)[int(group_place)]
            label = found.label_groups[group][int(place)]
        except (ValueError, IndexError):
            await self._say(
                "That list has changed since it was offered — press it again.", chat_id, thread_id
            )
            return
        if card is not None:
            await self._close_card(card, chat_id, f"☑️ {html.escape(label)}")

        work = await self._work_item(found) or ""
        self._picked.setdefault((found.name, work), {})[group] = command_labels.value_of(label)
        logger.info("%s picked %s for %s in %s", actor, label, name, work or found.name)
        reached = await self._reach_quietly(found)
        if reached is not None:
            forge, number = reached
            task = f"<b>{html.escape(found.name)}#{number}</b>"
            try:
                await asyncio.wait_for(
                    task_tracker.put_on(forge, number, label), timeout=LABELS_TIMEOUT_SECONDS
                )
            except (task_tracker.ForgeError, TimeoutError) as refused:
                logger.warning("Could not put %s on %s#%d: %s", label, found.name, number, refused)
                await self._say(
                    f"\U0001f3f7 Could not put <b>{html.escape(label)}</b> on {task}: "
                    f"{html.escape(str(refused) or 'no answer in time')}. It is used for this "
                    "work until Halyard restarts.",
                    chat_id,
                    thread_id,
                )
            else:
                logger.info("Labelled %s#%d %s", found.name, number, label)
                await self._say(
                    f"\U0001f3f7 <b>{html.escape(label)}</b> is on {task}.", chat_id, thread_id
                )

        if kind == cards.PICKED_FOR_TRANSITION:
            await self._run_transition(name, chat_id, thread_id, actor)
        elif kind == cards.PICKED_FOR_COMMAND:
            await self._run_command(name, chat_id, thread_id)
        elif kind == cards.PICKED_FOR_WORKFLOW:
            await self._resume_workflow("go", chat_id, thread_id)
        elif kind == cards.PICKED_FOR_COMMIT:
            await self._commit(name, chat_id, thread_id)

    async def _task_labels(self, found: Project) -> dict[str, str]:
        """The task's labels from this project's own groups, for the envelope.

        Quiet where `/label` explains itself: nobody asked for these, so a
        branch not named for a task, a remote with no tracker behind it, or a
        tracker that does not answer adds nothing and says so only in the log.
        A project without `label_groups:` never asks the tracker at all.
        """
        if not found.label_groups:
            return {}
        reached = await self._reach_quietly(found)
        if reached is None:
            return {}
        forge, number = reached
        try:
            task = await asyncio.wait_for(forge.task(number), timeout=LABELS_TIMEOUT_SECONDS)
        except (task_tracker.ForgeError, TimeoutError) as missing:
            logger.info(
                "No task labels on the envelope for %s#%d: %s",
                found.name,
                number,
                str(missing) or "no answer in time",
            )
            return {}
        except Exception:
            logger.warning(
                "Could not read %s#%d's labels for the envelope", found.name, number, exc_info=True
            )
            return {}
        return task_tracker.picked(found.label_groups, task.labels)

    async def _files_at_reply(
        self, project: str | None, agent_id: str | None, session_id: str | None
    ) -> frame.Tree | None:
        """Where the project's files stood as a reply came in.

        Kept with the reply, so an inspection run on it later can say whether it is
        still looking at the code the reply was about. Bounded, because this is
        on the path that delivers the reply.
        """
        found = self._repositories.get(project or "")
        if found is None or found.path is None:
            return None
        try:
            files = await asyncio.wait_for(
                asyncio.to_thread(frame.tree, found.path), timeout=TREE_TIMEOUT_SECONDS
            )
        except TimeoutError:
            logger.warning(
                "Could not read %s's files in %.0fs; the reply goes on without them",
                project,
                TREE_TIMEOUT_SECONDS,
            )
            return None
        if files is not None:
            logger.info(
                "Reply from %s %s in %s: HEAD %s · Content %s",
                agent_id or "?",
                session_id or "?",
                project,
                files.head,
                files.content,
            )
        return files

    def _seats_for(self, project: str, to: str | None) -> list[Seat]:
        """Where a transition can go: the seat `to:` names, the seats holding the
        role it names, or every seat of the project.

        A role held by two seats — a navigator on each runtime — offers both
        rather than guessing between them.
        """
        mine = [seat for seat in self._seats if seat.project == project] or list(self._seats)
        if not to:
            return mine
        named = [seat for seat in mine if seat.label.casefold() == to.casefold()]
        return named or [seat for seat in mine if seat.role and seat.role.value == to.casefold()]

    def _answer_since(self, last: flowing.Round, number: int) -> transitioning.Previous:
        """What the seat the last round went to has said since it got there.

        Read from what that seat's chat last heard, and only if it came after
        the round did: anything older is an answer to something else.
        """
        seat = find(self._seats, last.to)
        sent = _local(last.at).strftime("%H:%M")
        named = _seat_name(seat) or last.to
        where = parse_destination(seat.chat) if seat is not None else None
        chat = where[0] if where else self._chat_id
        kept = self._kept(chat, SAID_FILE)
        said = last_said.last(kept, chat) if kept is not None else None
        if said is None or said.at <= last.at:
            return transitioning.Previous(number=number - 1, seat=named, sent=sent)
        return transitioning.Previous(
            number=number - 1,
            seat=named,
            sent=sent,
            text=said.text,
            at=_local(said.at).strftime("%H:%M"),
        )

    async def _run_transition(
        self,
        typed: str,
        chat_id: str,
        thread_id: int | None,
        actor: str,
        to: str | None = None,
    ) -> None:
        """`/transition` — offer this project's transitions, or make the named one.

        The shape `/inspect` has: a button per transition, and the one pressed goes.
        It carries the last reply in this chat, the project's own text for the
        seat receiving it, and the answers of whichever inspections it names —
        run first, so they arrive together. Whatever follows the name goes in as
        a note, the way it does for an inspection.
        """
        found = self._repository_for(chat_id)
        if found is None:
            await self._say(self._no_repository(chat_id), chat_id, thread_id)
            return
        if not found.transitions:
            await self._say(
                f"<b>{html.escape(found.name)}</b> has no <code>transitions:</code> in "
                "<code>halyard.yaml</code>.",
                chat_id,
                thread_id,
            )
            return

        wanted, _, note = typed.strip().partition(" ")
        if not wanted:
            await self._say(
                "Hand the last reply here on how?",
                chat_id,
                thread_id,
                reply_markup=cards.transition_choices(tuple(found.transitions)),
            )
            return
        name = next((key for key in found.transitions if key.casefold() == wanted.casefold()), None)
        if name is None:
            await self._say(
                f"<b>{html.escape(found.name)}</b> has no transition called "
                f"<b>{html.escape(wanted)}</b>.",
                chat_id,
                thread_id,
            )
            await self._run_transition("", chat_id, thread_id, actor)
            return
        transition = found.transitions[name]

        said = None
        if transition.include_last_message:
            kept = self._kept(chat_id, SAID_FILE)
            said = last_said.last(kept, chat_id) if kept else None
            if said is None:
                await self._say(
                    "Nothing has been said in this chat yet, so there is nothing to hand on.",
                    chat_id,
                    thread_id,
                )
                return

        seats = self._seats_for(found.name, to or transition.to)
        if len(seats) != 1:
            recent = self._recent_agents(found.name)
            wanted = (to or transition.to or "").lower()
            await self._say(
                f"Hand <b>{html.escape(name)}</b> to which agent?",
                chat_id,
                thread_id,
                reply_markup=cards.transition_seat_choices(
                    name,
                    tuple(seat.label for seat in seats or self._seats),
                    first=(recent[wanted],) if wanted in recent else tuple(recent.values()),
                ),
            )
            return
        [seat] = seats

        lines = await self._command_lines(found, transition.commands)
        if lines.missing:
            await self._ask_for_label(
                found,
                lines,
                kind=cards.PICKED_FOR_TRANSITION,
                name=name,
                chat_id=chat_id,
                thread_id=thread_id,
            )
            return
        await self._take_transition(
            found,
            name,
            transition,
            seat,
            said,
            note=note.strip(),
            chat_id=chat_id,
            thread_id=thread_id,
            actor=actor,
            sender=_seat_name(for_chat(self._seats, chat_id)) or "this chat",
            command_lines=lines.lines,
        )

    async def _take_transition(
        self,
        found: Project,
        name: str,
        transition: Transition,
        seat: Seat,
        said: last_said.Said | None,
        *,
        note: str,
        chat_id: str,
        thread_id: int | None,
        actor: str,
        sender: str,
        extra: Sequence[str] = (),
        lead: str = "",
        buttons: dict | None = None,
        card_key: str = "",
        command_lines: Mapping[str, str] | None = None,
        counted: StepRounds | None = None,
        step_line: str = "",
    ) -> transitioning.Handed | None:
        """Make one transition: say so, run it, deliver it — and count the round
        when it is a workflow's step.

        What `/transition` and a workflow's step have in common — everything above
        this chose *which* transition goes where, and this is the making of it.
        `extra` are facts the caller adds to the envelope, `lead` goes in front
        of the line in the chat and `buttons` under it, which is how a step says
        which flow it belongs to and offers to stop it. `command_lines` are its
        commands as they run, with any task label in them — see `_command_lines`.
        `counted` is the step's rounds so far and how to count this one; a
        transition pressed by hand has none, and says no round. `card_key`
        names the run a step's line belongs to, so it is the run's live card.
        """
        # What would stop the message reaching the seat is asked before anything
        # runs. Measured: `close` pressed while paused ran its tests and its
        # inspections, and only then said to send /resume — the work done for
        # nothing, and nothing delivered.
        if why := await self._what_stops_delivery(seat, chat_id):
            if not card_key:
                # A run's step is held instead, and its card says why — once.
                await self._say(
                    f"{lead}⏸ <b>{html.escape(name)}</b> did not start: {html.escape(why)} "
                    "Nothing was run.",
                    chat_id,
                    thread_id,
                )
            return transitioning.Handed("", stopped=why)

        # One at a time per project, as for `/command`: two `make` runs in one
        # directory fight over the same outputs, and the second one's failure
        # is a mystery. Nothing is handed on; the transition can be pressed again.
        if transition.commands and (busy := self._working.get(found.name)):
            await self._say(
                f"⏳ <b>{html.escape(busy)}</b> is still running in "
                f"<b>{html.escape(found.name)}</b>, so <b>{html.escape(name)}</b> did "
                "not go. One at a time.",
                chat_id,
                thread_id,
            )
            return transitioning.Handed("", stopped=f"{busy} is still running, one at a time")

        # Which round of its step this is, this one included — a workflow's
        # question only. Counted when it reaches the seat rather than here: a
        # step that went nowhere is the same round when it is sent again.
        done = counted.before if counted is not None else None
        number = len(done) + 1 if done is not None else None
        expected = counted.allowed if counted is not None else None
        previous = self._answer_since(done[-1], number) if done and number else None

        async def reached() -> bool:
            """The step got to the seat's session — its turn is starting, or,
            for a runtime that never says so, the session took it — so its
            round counts, once, and the run waits on the seat. Whether it still
            goes: not once its run stopped sending it."""
            if counted is None:
                return True
            which = await counted.count(seat.label)
            if which:
                logger.info(
                    "Round %s of %s reached %s", rounds.shown(which, expected), name, seat.label
                )
            going = bool(which) or counted.still is None or await counted.still()
            if going and status is not None:
                # Its agent has it: the run's card says the run waits on it.
                await status.waiting(seat.label)
            return going

        steps = [
            *([f"running {', '.join(transition.commands)}"] if transition.commands else []),
            *(
                [f"inspecting {', '.join(transition.inspections)}"]
                if transition.inspections
                else []
            ),
        ]
        first = f", {' then '.join(steps)} first" if steps else ""
        which = f" (round {rounds.shown(number, expected)})" if number and number > 1 else ""
        line = (
            f"{lead}\U0001f91d <b>{html.escape(name)}</b>{which} → "
            f"<b>{html.escape(_seat_name(seat))}</b>{html.escape(first)}…"
        )
        status = None
        if card_key:
            card = await self._say_about_run(card_key, line, chat_id, thread_id, buttons)
            if card is not None:
                # The run's one card says what its step is doing from here on:
                # its commands, its inspections, and its agent.
                status = StepStatus(self._desk, card, name, inspections=len(transition.inspections))
                if (before := self._statuses.pop(card_key, None)) is not None:
                    before.stop()
                self._statuses[card_key] = status
                status.start()
        else:
            await self._say(line, chat_id, thread_id, reply_markup=buttons, status=True)
        landing = (
            _Landing(
                started=reached,
                accepted=reached,
                refused=counted.missed,
                failed=counted.failed,
                stopped=counted.stopped,
                dropped=counted.dropped,
                wanted=counted.still,
            )
            if counted is not None
            else None
        )
        delivery = _SeatDelivery(self, actor, chat_id, thread_id, landing, status)
        if transition.commands:
            self._working[found.name] = f"transition {name}"
        try:
            labels = await self._task_labels(found)
            known = await asyncio.to_thread(
                partial(
                    frame.context,
                    found.path,
                    found.name,
                    replied=_local(said.at).strftime("%H:%M") if said else "",
                    reply=_files_of(said),
                    labels=labels,
                )
            )
            inspector = (
                self._inspector(chat_id, self._destination_of(seat), about=card_key, status=status)
                if transition.inspections
                else None
            )
            keeper = await self._keeper(found, counted) if inspector is not None else None
            handed = await transitioning.take(
                transition,
                project=found.path,
                context=[*known, *extra],
                note=note,
                reply=said.text if said else None,
                arrived=_local(said.at).strftime("%H:%M") if said else "",
                sender=sender,
                recipient_label=seat.label,
                recipient=_seat_name(seat),
                project_inspections=found.inspections,
                asker=inspector,
                model=self._inspection_model.model or INSPECTION_MODEL,
                effort=self._inspection_model.effort,
                models=found.inspection_models,
                timeout=INSPECTION_TIMEOUT_SECONDS,
                delivery=delivery,
                project_commands={**found.commands, **(command_lines or {})},
                project_not_run=found.commands_not_run,
                runner=_Running(
                    self,
                    found.path,
                    chat_id,
                    thread_id,
                    found.name,
                    status,
                    ran_for=commands_journal.RanFor(
                        transition=name,
                        workflow_run=counted.run if counted else "",
                        step=counted.step if counted else "",
                        phase=counted.phase if counted else None,
                        round=number if counted else None,
                    ),
                ),
                round_number=number,
                expected=expected,
                previous=previous,
                keeper=keeper,
                step=step_line,
                shares=self._kept_for(found.name, SHARES_FILE),
                base=found.base or "",
            )
        except Exception:
            # Broken before it was sent, it reached nobody, and whatever waits
            # on it is told so rather than left waiting. Once sent, the
            # delivery says how it went.
            if landing is not None and not delivery.handed:
                await landing.missed("it broke before it was sent — the log says why")
            raise
        finally:
            # Released whatever happened, as `/command` does: a project left
            # marked busy would refuse every command after it.
            if transition.commands:
                self._working.pop(found.name, None)
        if landing is not None and not delivery.handed and not await landing.still():
            # Its run stopped sending it while it was prepared, and it never
            # went: whatever came of its commands and inspections is nobody's
            # now, and whoever stopped the run has said so.
            return handed
        if handed.stopped:
            # Nothing went, and nothing is counted: a round is the seat
            # taking a message. Fixed and pressed again is the way on. One
            # that ran out of time shows where it had got to under its line.
            last = handed.ran[-1][1] if handed.ran else None
            tail = (
                f"\n<pre>{html.escape(last.output)}</pre>"
                if last is not None and last.timed_out and last.output
                else ""
            )
            await self._say(
                f"⏹ <b>{html.escape(name)}</b> stopped before reaching "
                f"<b>{html.escape(_seat_name(seat))}</b>: a command did not run, so "
                "nothing was inspected or sent.\n"
                f"<code>{html.escape(handed.stopped)}</code>{tail}",
                chat_id,
                thread_id,
            )
            return handed
        outcomes = [
            *(f"<b>{html.escape(c.name)}</b>: {_ended(r, c)}" for c, r in handed.ran),
            # Complete, incomplete or unmeasured, from what each read — an
            # incomplete one is marked, and the transition goes on.
            *(
                f"<b>{html.escape(a.name)}</b>: {html.escape(inspecting.said(a))}"
                for a in handed.answers
            ),
        ]
        if outcomes:
            await self._say(" · ".join(outcomes), chat_id, thread_id)
        return handed

    async def _run_workflow(
        self,
        typed: str,
        chat_id: str,
        thread_id: int | None,
        actor: str,
        *,
        start: int | None = None,
    ) -> None:
        """`/workflow` — take this project's transitions in the order it wrote down.

        The shape `/transition` has: a button per workflow, then a button per step
        of the one pressed, and it starts at the step pressed — the work is
        often past the first one already. `/workflow level3 review` starts
        there outright, with whatever follows as a note, and `/workflow level3
        applied phase 2` starts a step of the phases in the phase it names.
        With a run already going it says where that is instead — one working
        tree, one branch, one flow through it at a time.

        A run that stopped is not left behind by this: naming a step of the
        same workflow sends the stopped run on from there, its rounds and its
        phase kept, which is how somebody steers a run without taking the work
        out of it. Stopping it with the button is what starts afresh. A step
        still on its way is called back for the one named; one that reached
        its agent is waited on.
        """
        found = self._repository_for(chat_id)
        if found is None:
            await self._say(self._no_repository(chat_id), chat_id, thread_id)
            return
        flows = found.workflows.flows
        if not flows:
            await self._say(
                f"<b>{html.escape(found.name)}</b> has no <code>workflows:</code> in "
                "<code>halyard.yaml</code>.",
                chat_id,
                thread_id,
            )
            return
        work = await self._work_item(found)
        kept = self._kept_for(found.name, WORKFLOW_FILE)
        if work is None or kept is None:
            await self._say(
                "A run is counted against the work its branch names, and this checkout "
                "has no branch to name one.",
                chat_id,
                thread_id,
            )
            return
        run = await asyncio.to_thread(flowing.current, kept, work)

        wanted, _, rest = typed.strip().partition(" ")
        if not wanted:
            if run is not None:
                said, keyboard = self._run_card(found, run)
                await self._say_about_run(
                    self._run_key(found, work, run), said, chat_id, thread_id, keyboard
                )
                return
            await self._say(
                "Take this project's transitions how?",
                chat_id,
                thread_id,
                reply_markup=cards.workflow_choices(tuple(flows)),
            )
            return
        name = next((key for key in flows if key.casefold() == wanted.casefold()), None)
        if name is None:
            await self._say(
                f"<b>{html.escape(found.name)}</b> has no workflow called "
                f"<b>{html.escape(wanted)}</b>.",
                chat_id,
                thread_id,
            )
            await self._run_workflow("", chat_id, thread_id, actor)
            return
        if run is not None and run.waiting:
            await self._say_about_run(
                self._run_key(found, work, run),
                self._where_the_run_is(found, run),
                chat_id,
                thread_id,
                cards.workflow_keyboard(run.workflow),
            )
            return

        flow = flows[name]
        stretch = found.workflows.stretches.get(name)
        at, _, note = rest.strip().partition(" ")
        phase, note = _phase_named(note)
        if start is None and at:
            places = (i for i, step in enumerate(flow) if step.casefold() == at.casefold())
            start = next(places, None)
            if start is None:
                await self._say(
                    f"<b>{html.escape(name)}</b> has no step called <b>{html.escape(at)}</b>.",
                    chat_id,
                    thread_id,
                )
        if start is None or not 0 <= start < len(flow):
            asked = f"Start <b>{html.escape(name)}</b> at which step?"
            steps = cards.workflow_steps(name, flow)
            if run is not None and run.workflow == name:
                # The stopped run's own picker: it goes when the run moves.
                await self._say_about_run(
                    self._run_key(found, work, run),
                    asked,
                    chat_id,
                    thread_id,
                    steps,
                    supersedes=False,
                )
            else:
                await self._say(asked, chat_id, thread_id, reply_markup=steps)
            return
        inside = stretch is not None and stretch[0] <= start <= stretch[1]
        if phase is not None and not inside:
            await self._say(
                f"<b>{html.escape(flow[start])}</b> is not one of <b>{html.escape(name)}</b>'s "
                "phase steps, so it has no phase to start in.",
                chat_id,
                thread_id,
            )
            return

        continuing = run is not None and run.workflow == name
        if continuing:
            # Steered, not restarted: the rounds it has had and the phase it is
            # in stay, so a loop it was stopped in cannot be reset by a tap.
            assert run is not None
            going = run.at(
                start,
                phase=phase,
                entered=start if phase is not None or (inside and run.entered < 0) else None,
            )
        else:
            if run is not None:
                # A stopped run of another workflow, replaced by this one: its
                # cards would otherwise steer the run that took its place.
                await self._desk.close_about(
                    "run",
                    self._run_key(found, work, run),
                    outcome=f"↪️ <i>Replaced by a run of {html.escape(name)}.</i>",
                )
            going = flowing.Run(
                workflow=name,
                step=start,
                since=self._clock(),
                chat=chat_id,
                thread=thread_id,
                waiting=False,
                by=actor,
                phase=phase or 1,
                entered=start if inside else -1,
                ident=flowing.new_ident(),
            )
        if run is not None and run.sending_to:
            # The step on its way is called back first: the run written down as
            # going where it was steered, so nothing delivers that step, then
            # whatever is taking it stopped where it is.
            await asyncio.to_thread(flowing.save, kept, work, going)
            await self._call_back(found, work, run, actor)
        kept_said = self._kept(chat_id, SAID_FILE)
        await self._take_step(
            found,
            work,
            going,
            last_said.last(kept_said, chat_id) if kept_said else None,
            _seat_name(for_chat(self._seats, chat_id)) or "this chat",
            note=note.strip(),
        )

    def _where_the_run_is(self, found: Project, run: flowing.Run) -> str:
        """One line about a run: for whoever asks, and for whoever it stopped in front of."""
        flow = found.workflows.flows.get(run.workflow) or ()
        step = flow[run.step] if run.step < len(flow) else "the end"
        where = (
            f"<b>{html.escape(run.workflow)}</b> {min(run.step + 1, len(flow))}/{len(flow)} · "
            f"{html.escape(step)}{self._phase_of(found, run)}"
        )
        # On a line of its own: the name to find the run by in the logs and in
        # `halyard runs`, whatever its messages say the work is.
        named = f"\nrun <code>{html.escape(run.ident)}</code>" if run.ident else ""
        if run.waiting:
            return f"▶️ {where} — waiting for <b>{html.escape(run.waiting_for)}</b>.{named}"
        if run.sending_to:
            return f"▶️ {where} — on its way to <b>{html.escape(run.sending_to)}</b>.{named}"
        return f"⏸ {where} — {html.escape(run.stopped or 'not started yet')}.{named}"

    async def _take_step(
        self,
        found: Project,
        work: str,
        run: flowing.Run,
        said: last_said.Said | None,
        sender: str,
        *,
        note: str = "",
    ) -> None:
        """Make the transition the run is on, and wait for that seat's reply.

        The run is written down before the step goes, so a control plane that
        restarts in the middle comes back knowing what it was waiting for.
        """
        kept = self._kept_for(found.name, WORKFLOW_FILE)
        flow = found.workflows.flows.get(run.workflow) or ()
        step = found.workflows.steps.get(flow[run.step]) if run.step < len(flow) else None
        transition = found.transitions.get(step.transition) if step else None
        if kept is None or step is None or transition is None:
            await self._stopped(found, work, run.held("its step is not one this project defines"))
            return
        seats = self._seats_for(found.name, step.seat or transition.to)
        if len(seats) != 1:
            # A role two seats hold, and a step that did not say which. Said
            # rather than guessed: the wrong driver is a turn of somebody's work.
            await self._stopped(found, work, run.held(f"{step.name} names no one agent to go to"))
            return
        [seat] = seats
        if step.works_on and not run.back:
            # Its work is an earlier step's: what is carried is that step's
            # agent's last reply, not the one just before — a close after the
            # navigator's `developed` closes the driver's report. Sent back to,
            # it carries what sent it back, as any step does.
            other = found.workflows.steps.get(step.works_on)
            made = found.transitions.get(other.transition) if other else None
            makers = self._seats_for(found.name, other.seat or made.to) if other and made else []
            if len(makers) != 1:
                await self._stopped(
                    found,
                    work,
                    run.held(f"{step.name} works on {step.works_on}, which names no one agent"),
                )
                return
            [maker] = makers
            where = parse_destination(maker.chat) or (self._chat_id, None)
            said_kept = self._kept_for(found.name, SAID_FILE)
            said = last_said.last(said_kept, where[0]) if said_kept else None
            sender = _seat_name(maker)

        lines = await self._command_lines(found, transition.commands)
        if lines.missing:
            # A label is somebody's to pick, so the run waits here for it; the
            # tap puts it on the task and sends this step on.
            held = run.held(f"{lines.needing} takes a {lines.missing} label the task does not have")
            await asyncio.to_thread(flowing.save, kept, work, held)
            logger.info("Workflow %s for %s stopped: %s", _named(run), work, held.stopped)
            await self._ask_for_label(
                found,
                lines,
                kind=cards.PICKED_FOR_WORKFLOW,
                name=run.workflow,
                chat_id=run.chat,
                thread_id=run.thread,
                workflow=run.workflow,
                card_key=self._run_key(found, work, run),
                lead=(
                    f"⏸ <b>{html.escape(run.workflow)}</b> {run.step + 1}/{len(flow)} · "
                    f"{html.escape(step.name)}{self._phase_of(found, run)} — "
                ),
            )
            return

        stretch = found.workflows.stretches.get(run.workflow)
        key = flowing.counted_as(step.name, run.step, phase=run.phase, stretch=stretch)
        # This step's own round is counted when it arrives, and what the
        # envelope says about the steps after it is said as of then.
        taken = run.taken()
        taken[key] = taken.get(key, 0) + 1
        when = f" at {_local(said.at).strftime('%H:%M')}" if said else ""
        extra = flowing.lines_for(
            run,
            flow=flow,
            steps=found.workflows.steps,
            taken=taken,
            seats=self._step_seats(found, flow),
            words=found.workflows.decisions,
            sent_back_by=f"{sender}{when}" if run.back else "",
            stretch=stretch,
            most=found.workflows.phases,
        )
        # On its way, and not waited on yet: its commands and inspections come
        # first, and the seat may be in a turn the message waits behind. What
        # the seat says meanwhile answers something else — and a restart in
        # the middle leaves a step that never got there, not one waited on.
        sent = run.sending(seat.label)
        await asyncio.to_thread(flowing.save, kept, work, sent)
        logger.info(
            "Workflow %s step %d/%d (phase %d) for %s: %s → %s",
            _named(run),
            run.step + 1,
            len(flow),
            run.phase,
            work,
            step.name,
            seat.label,
        )

        async def count(_label: str) -> int:
            # Counted once, as it gets there, and waited on from then.
            return await asyncio.to_thread(flowing.arrived, kept, work, sent, key)

        async def still() -> bool:
            return await asyncio.to_thread(flowing.still_sending, kept, work, sent)

        async def stop_as(
            reason: str, *, go: bool, there: bool = False, unreached: bool = False
        ) -> None:
            """Stopped as it was sent, any round its turn counted given back —
            unless the run has moved past the step, when it is left alone, and
            `there` asks for a step whose turn started. `unreached`: it reached
            nobody, and waits on whoever puts that right."""
            held = await asyncio.to_thread(
                partial(
                    flowing.missed,
                    kept,
                    work,
                    sent,
                    reason,
                    key=key,
                    there=there,
                    unreached=unreached,
                )
            )
            if held is not None:
                await self._stopped(found, work, held, go=go)

        async def missed(why: str) -> None:
            await stop_as(
                f"{step.name} did not reach {seat.label}: {why.rstrip('.')}",
                go=True,
                unreached=True,
            )

        async def failed(why: str) -> None:
            await stop_as(
                f"{step.name}'s turn in {seat.label} ended without an answer: {why.rstrip('.')}",
                go=True,
                there=True,
            )

        async def halted(who: str) -> None:
            await stop_as(
                f"{step.name}'s turn in {seat.label} was stopped by {who} before it answered",
                go=True,
                there=True,
            )

        async def dropped(who: str) -> None:
            await stop_as(
                f"{step.name} was stopped by {who} before it reached {seat.label}", go=True
            )

        # Its own task, known by the run, so stopping or steering the run can
        # call it back while it is on its way — see `_call_back`.
        card_key = self._run_key(found, work, run)
        going = asyncio.create_task(
            self._take_transition(
                found,
                step.transition,
                transition,
                seat,
                said,
                note=note,
                chat_id=run.chat,
                thread_id=run.thread,
                actor=run.by or "workflow",
                sender=sender,
                extra=extra,
                lead=(
                    f"<b>{html.escape(run.workflow)}</b> {run.step + 1}/{len(flow)}"
                    f"{self._phase_of(found, run)} · "
                ),
                buttons=cards.workflow_keyboard(run.workflow),
                card_key=card_key,
                command_lines=lines.lines,
                step_line=f"{_named(run)}, step {run.step + 1} of {len(flow)}: {step.name}",
                counted=StepRounds(
                    before=run.rounds.get(key, ()),
                    allowed=step.rounds,
                    count=count,
                    run=flowing.journal.run_id(run, work),
                    step=step.name,
                    phase=run.phase if "@" in key else None,
                    still=still,
                    missed=missed,
                    failed=failed,
                    stopped=halted,
                    dropped=dropped,
                ),
            ),
            name=f"workflow step {step.name}",
        )
        underway = _Underway(going, step.name, seat.label)
        self._underway[card_key] = underway
        try:
            await asyncio.wait({going})
        except asyncio.CancelledError:
            going.cancel()
            raise
        finally:
            if self._underway.get(card_key) is underway:
                del self._underway[card_key]
        if going.cancelled():
            # Called back on its way: whoever called it back has said so.
            return
        handed = going.result()
        if handed is not None and handed.stopped:
            # Held where it is, as for any other stop: fixed, the step goes
            # again and the run goes on with its rounds as they were. A
            # transition that ran commands stopped at one that did not run, and
            # is picked again. One that ran nothing could not have reached the
            # seat at all: it waits on whoever puts that right, and offers the
            # same step as a button.
            why = "a command did not run" if handed.ran else handed.stopped.rstrip(".")
            await stop_as(f"{step.name}: {why}", go=not handed.ran, unreached=not handed.ran)

    @staticmethod
    def _phase_of(found: Project, run: flowing.Run) -> str:
        """` · phase 2` for a run on a step of its flow's phases; nothing otherwise."""
        stretch = found.workflows.stretches.get(run.workflow)
        if stretch is None or not stretch[0] <= run.step <= stretch[1]:
            return ""
        return f" · phase {run.phase}"

    def _step_seats(self, found: Project, flow: Sequence[str]) -> dict[str, str]:
        """The seat each step of a flow goes to, by label, for the envelope to
        name where each decision would take the work. A step two seats could
        take is named by what it says — the role — since which one is not
        decided until it goes."""
        named: dict[str, str] = {}
        for name in flow:
            step = found.workflows.steps.get(name)
            transition = found.transitions.get(step.transition) if step else None
            if step is None or transition is None:
                continue
            seats = self._seats_for(found.name, step.seat or transition.to)
            named[name] = seats[0].label if len(seats) == 1 else (step.seat or transition.to or "")
        return named

    @staticmethod
    def _run_key(found: Project, work: str, run: flowing.Run) -> str:
        """What a run's cards are about, for the desk: the run's own name — or,
        for a run started before runs had one, its workflow on its work."""
        return run.ident or f"{found.name}|{work}|{run.workflow}"

    async def _say_about_run(
        self,
        key: str,
        text: str,
        chat_id: str | None,
        thread_id: int | None,
        keyboard: dict | None,
        *,
        supersedes: bool = True,
    ) -> Card | None:
        """Put a card about a run in the chat, as that run's one live card.

        Every card the run had before closes once this one is there. A run's
        buttons carry its workflow's name alone, so left live on an old card
        they acted on whatever run was going when they were pressed. A picker
        the run's card offers — `supersedes=False` — is the run's too, and goes
        when the run moves, without closing the card it came from.
        """
        before = self._desk.of("run", key) if supersedes else []
        card = await self._say(text, chat_id, thread_id, reply_markup=keyboard, kind="run", key=key)
        if card is not None:
            for old in before:
                await self._desk.close_card(old, outcome=RUN_SUPERSEDED)
        return card

    async def _stopped(
        self,
        found: Project,
        work: str,
        run: flowing.Run,
        *,
        go: bool = False,
        go_text: str = "",
        on: str = "",
        offers: tuple[tuple[str, int, bool, str], ...] = (),
    ) -> None:
        """Keep a run that is not going on, and say so where it was started.

        The card keeps the work in the run: where the agent's own words would
        have taken it (`offers`), send what is ready, leave the phases (`on`
        names where to), pick the step to go on from, or stop it. Taking it by
        hand would take it out of the run, and nothing asked for that. When it
        stopped is kept, so `/workflow` can later offer what its agents said
        since — see `_run_card`.
        """
        run = replace(run, stopped_at=self._clock())
        kept = self._kept_for(found.name, WORKFLOW_FILE)
        if kept is not None:
            await asyncio.to_thread(flowing.save, kept, work, run)
        logger.info("Workflow %s for %s stopped: %s", _named(run), work, run.stopped)
        said, keyboard = self._run_card(found, run, go=go, go_text=go_text, on=on, offers=offers)
        await self._say_about_run(
            self._run_key(found, work, run), said, run.chat, run.thread, keyboard
        )

    async def _call_back(self, found: Project, work: str, run: flowing.Run, actor: str) -> None:
        """Call back the step `run` had on its way, now that the run no longer
        sends it — stopped, or steered to another step. The run is written down
        that way first, so nothing delivers the step after: every runtime asks,
        right before the turn that would carry it, whether it still goes.

        What is still taking it is ended where it is: a command it was running
        as `/stop` ends one, with everything it started, its inspections with
        any card they had open, and the transition itself. The chat says the
        step never reached its agent.
        """
        if not run.sending_to:
            return
        key = self._run_key(found, work, run)
        underway = self._underway.get(key)
        if underway is not None:
            for session, inspection in list(self._inspecting.items()):
                if inspection.about == key:
                    await self._stop_inspection(session, actor or "the workflow")
            underway.task.cancel()
            done, _ = await asyncio.wait({underway.task}, timeout=CALLED_BACK_WITHIN_SECONDS)
            if not done:
                logger.warning("Step %s for %s was still winding down", underway.step, work)
        flow = found.workflows.flows.get(run.workflow) or ()
        step = flow[run.step] if run.step < len(flow) else "Its step"
        logger.info("Workflow %s for %s: %s called back on its way", _named(run), work, step)
        await self._say(
            f"⏹ <b>{html.escape(step)}</b> was stopped before it reached "
            f"<b>{html.escape(run.sending_to)}</b>.",
            run.chat,
            run.thread,
        )

    def _run_card(
        self,
        found: Project,
        run: flowing.Run,
        *,
        go: bool | None = None,
        go_text: str = "",
        on: str | None = None,
        offers: tuple[tuple[str, int, bool, str], ...] | None = None,
    ) -> tuple[str, dict]:
        """What a run's card says and offers — the same whether it was just
        stopped or somebody asked `/workflow` later. A card that offered less
        the second time left a stopped run with nothing to send it on with.

        Whatever is not given is read from the run: what is ready to send,
        named; where leaving the phases goes; where its agent's own words would
        have taken it, after a wait or a reply with no decision; and, ahead of
        all of them, where the agents' replies since the stop would take it —
        the work often goes on outside a stopped run, and its agents' latest
        words are what to send it on with.
        """
        said = self._where_the_run_is(found, run)
        if run.sending_to:
            # On its way, it can still be called back for a step picked instead.
            return said, cards.workflow_keyboard(run.workflow, pick=True)
        if run.waiting:
            return said, cards.workflow_keyboard(run.workflow)
        flow = found.workflows.flows.get(run.workflow) or ()
        stretch = found.workflows.stretches.get(run.workflow)
        if on is None:
            on = (
                (flow[run.leaving] if run.leaving < len(flow) else "the end")
                if run.leaving >= 0
                else ""
            )
        if offers is None:
            offers = (
                self._offers(found, run.as_it_stood(stretch), flow, stretch)
                if run.waited >= 0 and run.leaving < 0
                else ()
            )
        if go is None:
            go = not offers and run.step < len(flow)
        if run.limit is not None and run.step < len(flow):
            # Held on what the project allowed: a person's decision, so the
            # card says it is waiting for one, and its button names the round
            # — or the phase — it would send.
            agent = self._step_seats(found, flow).get(flow[run.step], "")
            go_text = _past_the_limit(run.limit, flow[run.step]) + (f" → {agent}" if agent else "")
            said = _waiting_for_you(run, run.limit, go=go, on=on)
        elif run.unreached and run.step < len(flow):
            said = _waiting_on_a_fix(run, flow[run.step], go=go, on=on)
        if go and not go_text and run.step < len(flow):
            agent = self._step_seats(found, flow).get(flow[run.step], "")
            go_text = f"▶️ {flow[run.step]}" + (f" → {agent}" if agent else "")
        heard, since = self._heard_since(found, run, flow, stretch)
        if run.waited >= 0 and run.waiting_for:
            said += (
                f"\n\nOr answer <b>{html.escape(run.waiting_for)}</b> in its own chat: its "
                "own decision moves the run on from there."
            )
        if heard:
            said += "\n\n" + "\n".join(heard)
        keyboard = cards.workflow_keyboard(
            run.workflow, go=go, go_text=go_text, on=on, pick=True, offers=(*since, *offers)
        )
        return said, keyboard

    def _heard_since(
        self,
        found: Project,
        run: flowing.Run,
        flow: Sequence[str],
        stretch: tuple[int, int] | None,
    ) -> tuple[list[str], tuple[tuple[str, int, bool, str], ...]]:
        """What the run's agents have said since it stopped, and where their
        words would take the work from each of their steps.

        Measured on alpha-engine#454: a run stopped on its round limit, the work
        went on with the driver, and the driver's `forward` an hour later moved
        nothing — a stopped run is only moved by its card, and the card offered
        the round it had stopped on. Which of the driver's steps that forward
        finished is not something the run can know, so each is offered: the
        step after `discover`, and the step after `develop`.
        """
        # A run stopped before stops were timed: its last delivery stands in.
        # What it offers is still held to its rounds, so the reply that
        # stopped it offers nothing it has not already refused.
        stopped = run.stopped_at or max(
            (entry.at for entries in run.rounds.values() for entry in entries), default=None
        )
        if run.waiting or stopped is None:
            return [], ()
        kept = self._kept_for(found.name, SAID_FILE)
        if kept is None:
            return [], ()
        agents = self._step_seats(found, flow)
        words = found.workflows.decisions
        lines: list[str] = []
        offered: list[tuple[str, int, bool, str]] = []
        for label in dict.fromkeys(agents.values()):
            seat = find(self._seats, label)
            where = parse_destination(seat.chat) if seat is not None and seat.chat else None
            said = last_said.last(kept, where[0]) if where else None
            if said is None or said.at <= stopped:
                continue
            decision, named = flowing.decided(said.text, words)
            if decision is None or decision is flowing.Decision.WAIT:
                continue
            word = flowing.word_for(decision, words)
            lines.append(
                f"Since it stopped, <b>{html.escape(label)}</b> said <b>{html.escape(word)}</b> "
                f"at {_local(said.at):%H:%M}."
            )
            for place, name in enumerate(flow):
                if agents.get(name) != label:
                    continue
                going = flowing.after(
                    decision,
                    run=run.at(place),
                    flow=flow,
                    steps=found.workflows.steps,
                    taken=run.taken(),
                    stretch=stretch,
                    most=found.workflows.phases,
                    named=named,
                )
                if (
                    going.step is None
                    or going.stop
                    or going.done
                    or going.phase is not None
                    or going.entered is not None
                    or any(already == going.step for _, already, _, _ in offered)
                ):
                    continue
                target = flow[going.step]
                agent = agents.get(target, "")
                offered.append(
                    (
                        f"💬 {label} {word}: {target}" + (f" → {agent}" if agent else ""),
                        going.step,
                        going.back,
                        label,
                    )
                )
        return lines, tuple(offered)

    def _offers(
        self,
        found: Project,
        run: flowing.Run,
        flow: Sequence[str],
        stretch: tuple[int, int] | None,
    ) -> tuple[tuple[str, int, bool, str], ...]:
        """Where the agent that stopped `run` would have sent the work with its
        own words — forward and back — as buttons: the word, the step and its
        agent. Only the moves a button can make as they are: one that would
        change phase, enter the phases, or go past a step's rounds is left to
        picking a step."""
        words = found.workflows.decisions
        agents = self._step_seats(found, flow)
        offered: list[tuple[str, int, bool, str]] = []
        for decision, icon in ((flowing.Decision.FORWARD, "▶️"), (flowing.Decision.BACK, "↩️")):
            going = flowing.after(
                decision,
                run=run,
                flow=flow,
                steps=found.workflows.steps,
                taken=run.taken(),
                stretch=stretch,
                most=found.workflows.phases,
            )
            if (
                going.step is None
                or going.stop
                or going.done
                or going.phase is not None
                or going.entered is not None
            ):
                continue
            name = flow[going.step]
            agent = agents.get(name, "")
            word = flowing.word_for(decision, words)
            offered.append(
                (
                    f"{icon} {word}: {name}" + (f" → {agent}" if agent else ""),
                    going.step,
                    going.back,
                    "",
                )
            )
        return tuple(offered)

    async def _finished(self, found: Project, work: str, run: flowing.Run, outcome: str) -> None:
        """The end of a run: what it did is kept for reading later, and one
        that went all the way says so in the chat it was started from.

        `outcome` is `done` or `stopped`. A stopped run is kept as well — how
        far work gets before somebody takes it over is as much a fact about
        it — but the chat is told that by the stop itself.
        """
        finished = self._clock()
        if self._database is not None:
            # Off to one side: the report below is what somebody is waiting for.
            self._detach(
                asyncio.to_thread(
                    partial(
                        flowing.journal.record,
                        self._database,
                        run,
                        project=found.name,
                        work=work,
                        outcome=outcome,
                        finished=finished,
                    )
                ),
                f"keep workflow {run.workflow}",
            )
        kept = self._kept_for(found.name, WORKFLOW_FILE)
        if kept is not None:
            await asyncio.to_thread(flowing.clear, kept, work)
        logger.info("Workflow %s for %s %s", _named(run), work, outcome)
        # Its cards say so, every one: buttons left on them would steer the
        # next run of the same workflow.
        await self._desk.close_about(
            "run",
            self._run_key(found, work, run),
            outcome=RUN_DONE if outcome == "done" else RUN_STOPPED,
        )
        if outcome != "done":
            return
        flow = found.workflows.flows.get(run.workflow) or ()
        stretch = found.workflows.stretches.get(run.workflow)
        start, end = _local(run.since), _local(finished)
        shape = "%H:%M" if start.date() == end.date() else "%b %d %H:%M"
        await self._say(
            f"📋 <b>{html.escape(run.workflow)}</b> is done — {html.escape(work)}"
            + (f" · run <code>{html.escape(run.ident)}</code>" if run.ident else "")
            + "\n"
            f"{start.strftime(shape)} → {end.strftime(shape)} · "
            f"{flowing.journal.lasted(run.since, finished)}\n"
            f"{html.escape(flowing.journal.steps_line(run, flow=flow, stretch=stretch))}",
            run.chat,
            run.thread,
        )

    async def _advance_workflow(self, answered: Seat, text: str) -> None:
        """Take the next step, now that the seat a run was waiting for replied
        — or the seat whose reply stopped it decided again.

        Most replies are not a step: a seat nobody is waiting for costs a file
        read and nothing else. The decision is the reply's own last line, in
        the project's words for forward, back and wait — or, for a step that
        acts on the one before it, what that one decided. See
        `halyard.workflows`.
        """
        found = self._repositories.get(answered.project or "")
        if found is None or not found.workflows.flows:
            return
        kept = self._kept_for(found.name, WORKFLOW_FILE)
        work = await self._work_item(found)
        if kept is None or work is None:
            return
        run = await asyncio.to_thread(flowing.current, kept, work)
        if run is not None and run.sending_to == answered.label:
            # The step has not got there: its commands or inspections are still
            # going, or it waits behind a turn of that seat's. What the seat
            # says now answers that turn, not the step.
            logger.info(
                "Workflow %s for %s: %s replied before step %d reached it; not its answer",
                _named(run),
                work,
                answered.label,
                run.step + 1,
            )
            return
        if run is None or run.waiting_for != answered.label:
            return
        if not run.waiting and run.waited < 0:
            return

        flow = found.workflows.flows.get(run.workflow) or ()
        stretch = found.workflows.stretches.get(run.workflow)
        decision, named = flowing.decided(text, found.workflows.decisions)
        lifting = not run.waiting
        if lifting:
            # The seat whose reply stopped the run, heard from again.
            run = run.as_it_stood(stretch)
        decision = flowing.taken_as(decision, step=run.step, flow=flow)
        if lifting and decision in (None, flowing.Decision.WAIT):
            # Only a decision takes it on: the replies in between are the word
            # with the operator the stop was for, and another wait is the same one.
            return
        moving = flowing.after(
            decision,
            run=run,
            flow=flow,
            steps=found.workflows.steps,
            taken=run.taken(),
            stretch=stretch,
            most=found.workflows.phases,
            named=named,
        )
        logger.info(
            "Workflow %s for %s: %s decided %s%s%s, acting on %s",
            _named(run),
            work,
            answered.label,
            decision or "nothing",
            f" {named}" if named else "",
            " after the stop" if lifting else "",
            moving.decided or "nothing",
        )
        here = found.workflows.steps.get(flow[run.step]) if run.step < len(flow) else None
        if here is not None and not lifting:
            # Kept on the round this answers, so a run read back later says how
            # it moved and on whose word, not only where it went. A round whose
            # reply stopped the run keeps what it said: what came after it
            # answered the operator.
            whose = ""
            if moving.decided is not None:
                whose = here.name if decision is not None else here.decided_by
            run = flowing.answered(
                run,
                flowing.counted_as(here.name, run.step, phase=run.phase, stretch=stretch),
                decision=str(moving.decided or ""),
                decided_by=whose,
            )
            await asyncio.to_thread(flowing.save, kept, work, run)
        if decision is None and moving.leaving is None and not moving.stop:
            # Said rather than done quietly: a flow that moves on a reply
            # nobody wrote a decision into is a step somebody should see taken.
            if moving.decided is not None and here is not None and here.decided_by:
                word = flowing.word_for(moving.decided, found.workflows.decisions)
                outcome = (
                    f"<b>{html.escape(here.decided_by)}</b>'s <b>{html.escape(word)}</b> stands"
                )
            else:
                outcome = f"<b>{html.escape(run.workflow)}</b> goes on"
            await self._say(
                f"<b>{html.escape(answered.label)}</b> ended with no decision line, so {outcome}.",
                run.chat,
                run.thread,
            )
        if moving.done:
            await self._finished(found, work, run, "done")
            return
        if moving.stop:
            target = moving.step
            waiting = moving.decided is flowing.Decision.WAIT
            if target is None and waiting and run.step + 1 < len(flow):
                # Waiting is for a person, and what they do next is the step
                # after this one — kept ready so the button sends it, with no
                # decision carried: the wait was the decision, and it is spent.
                target = run.step + 1
            parked = (
                run.at(
                    target,
                    back=moving.back,
                    carried=str(moving.carried or ""),
                    phase=moving.phase,
                    entered=moving.entered,
                )
                if target is not None
                else run
            )
            go_text = ""
            if target is not None and moving.phase is not None and moving.phase > run.phase:
                past = " anyway" if moving.phase > found.workflows.phases else ""
                go_text = f"↻ Phase {moving.phase} at {flow[target]}{past}"
            on = ""
            if moving.leaving is not None:
                on = flow[moving.leaving] if moving.leaving < len(flow) else "the end"
            # A stop on the agent's own reply — a wait, or no decision — offers
            # where its words would have taken the work. The end of a phase and
            # the end of the flow have buttons of their own.
            offers = (
                self._offers(found, run, flow, stretch)
                if moving.liftable and moving.leaving is None
                else ()
            )
            limit = moving.limit
            if limit is not None and moving.decided is not None:
                # Whose word it was: this reply's own, or the step's before it
                # that this one acts on (`decided_by:`).
                by = answered.label
                if decision is None and here is not None and here.decided_by:
                    by = self._step_seats(found, flow).get(here.decided_by, "")
                limit = replace(
                    limit,
                    by=by,
                    said=flowing.word_for(moving.decided, found.workflows.decisions),
                )
            await self._stopped(
                found,
                work,
                parked.held(
                    moving.stop,
                    leaving=moving.leaving if moving.leaving is not None else -1,
                    waited=run.step if moving.liftable else -1,
                    limit=limit,
                ),
                go=target is not None and not offers,
                go_text=go_text,
                on=on,
                offers=offers,
            )
            return
        if moving.step is None:
            return
        if moving.phase is not None and moving.phase > run.phase:
            await self._say(
                self._phase_line(run.workflow, moving, flow, answered.label),
                run.chat,
                run.thread,
            )
        where = parse_destination(answered.chat) or (self._chat_id, None)
        said_kept = self._kept_for(found.name, SAID_FILE)
        await self._take_step(
            found,
            work,
            run.at(
                moving.step,
                back=moving.back,
                carried=str(moving.carried or ""),
                phase=moving.phase,
                entered=moving.entered,
            ),
            last_said.last(said_kept, where[0]) if said_kept else None,
            _seat_name(answered),
        )

    @staticmethod
    def _phase_line(workflow: str, moving: flowing.Next, flow: Sequence[str], by: str) -> str:
        """The chat's line for a phase starting: plain when it starts where
        phases start, and marked when a `next` named a step further on — the
        run leaving its usual path is something whoever reads this should see.
        """
        assert moving.step is not None and moving.phase is not None
        where = f"<b>{html.escape(flow[moving.step])}</b>"
        if not moving.skipped:
            return f"↻ <b>{html.escape(workflow)}</b> phase {moving.phase} starts at {where}."
        return (
            f"↪️ <b>{html.escape(workflow)}</b> phase {moving.phase} starts at {where}, "
            f"skipping {html.escape(', '.join(moving.skipped))} — "
            f"<b>{html.escape(by)}</b> named where to start."
        )

    async def _resume_workflow(
        self,
        action: str,
        chat_id: str,
        thread_id: int | None,
        *,
        place: int = -1,
        back: bool = False,
        speaker: str = "",
        card: Card | None = None,
        actor: str = "",
    ) -> None:
        """The buttons on a run: send the step it stopped before (`go`), send
        the step at `place` its agent's own words would have (`to`), leave its
        phases instead (`on`), offer its steps to go on from (`pick`), or stop
        it (`stop`). A step on its way can be stopped, or a step picked to go in
        its place; the others wait until the run stops.

        `card` is the one pressed, when the desk sent it. Its buttons name only
        the workflow, so a card of a run that is over or was replaced is not
        acted on: it would steer the run going now — an old Stop stopping a run
        started since. It closes instead, saying so. `actor` is who pressed."""
        found = self._repository_for(chat_id)
        if found is None:
            await self._say(self._no_repository(chat_id), chat_id, thread_id)
            return
        kept = self._kept_for(found.name, WORKFLOW_FILE)
        work = await self._work_item(found)
        run = await asyncio.to_thread(flowing.current, kept, work) if kept and work else None
        ours = card is not None and card.kind == "run"
        if run is None or kept is None or work is None:
            if ours:
                await self._desk.close_card(card, outcome=RUN_OVER)
            await self._say("No workflow is going here.", chat_id, thread_id)
            return
        if ours and card.key != self._run_key(found, work, run):
            await self._desk.close_card(card, outcome=RUN_EARLIER)
            return
        if action == "stop":
            await self._finished(found, work, run, "stopped")
            await self._call_back(found, work, run, actor)
            await self._say(
                f"⏹ <b>{html.escape(run.workflow)}</b> stopped at step {run.step + 1}. "
                "Its transitions can still be pressed by hand.",
                chat_id,
                thread_id,
            )
            return
        if run.waiting or (run.sending_to and action != "pick"):
            # Going: a step on its way sent again would reach its seat twice.
            await self._say(self._where_the_run_is(found, run), chat_id, thread_id)
            return
        flow = found.workflows.flows.get(run.workflow) or ()
        if action == "to":
            if not 0 <= place < len(flow):
                await self._say(self._where_the_run_is(found, run), chat_id, thread_id)
                return
            run = run.at(place, back=back)
        if action == "pick":
            # The run's own picker: it goes when the run moves, and leaves the
            # run's card where it is until then.
            await self._say_about_run(
                self._run_key(found, work, run),
                f"Send <b>{html.escape(run.workflow)}</b> on from which step"
                f"{self._phase_of(found, run).replace(' · ', ', in ')}? Its rounds so far "
                "are kept.",
                chat_id,
                thread_id,
                cards.workflow_steps(run.workflow, flow),
                supersedes=False,
            )
            return
        if action == "on":
            # Only from a stop that says where leaving goes: the end of a phase,
            # or the last step ending without done, whose way out is the end. A
            # run parked at the next phase leaves from the phase before it. A
            # button left on an older card finds nothing to leave: the run has
            # moved since.
            stretch = found.workflows.stretches.get(run.workflow)
            if run.leaving < 0:
                await self._say(self._where_the_run_is(found, run), chat_id, thread_id)
                return
            if run.leaving >= len(flow):
                await self._finished(found, work, run, "done")
                return
            if stretch is None:
                await self._say(self._where_the_run_is(found, run), chat_id, thread_id)
                return
            run = run.at(run.leaving, phase=max(run.phase - 1, 1), entered=stretch[0])
        # The reply it carries: the agent an offer named, or the one the run
        # last dealt with.
        heard_from = speaker or run.waiting_for
        source = find(self._seats, heard_from) if heard_from else None
        where = (parse_destination(source.chat) if source and source.chat else None) or (
            run.chat,
            run.thread,
        )
        said_kept = self._kept_for(found.name, SAID_FILE)
        await self._take_step(
            found,
            work,
            run,
            last_said.last(said_kept, where[0]) if said_kept else None,
            _seat_name(source) or _seat_name(for_chat(self._seats, run.chat)) or "this chat",
        )

    async def _offer_seats(
        self, text: str, chat_id: str, thread_id: int | None, anchor_id: int | None
    ) -> None:
        """Ask which seat, attached to the message that holds the text.

        Sent as a reply on purpose. Pressing a button then reads the exact
        message back out of the callback rather than out of the preview above
        it, which is shortened for reading — and a button that sends a
        *truncated* version of what it is shown next to would be worse than no
        button.
        """
        keyboard = cards.seat_choices(*self._agents_to_offer(chat_id))
        if keyboard is None:
            await self._say(self._seat_list(), chat_id, thread_id)
            return
        preview = text if len(text) <= 200 else text[:200] + "…"
        await self._say(
            f"Send this to which agent?\n\n<blockquote>{html.escape(preview)}</blockquote>",
            chat_id,
            thread_id,
            reply_markup=keyboard,
            reply_to_message_id=anchor_id,
        )

    async def _what_stops_delivery(self, seat: Seat, chat_id: str) -> str | None:
        """Why a message to this seat could not be delivered now, or None.

        The same refusals the delivery itself makes, asked up front: paused, no
        way to send at all, or no session to send to. A sentence for the chat,
        in plain text: a run keeps it as why it stopped, and its card escapes it.
        """
        if self._gate.paused:
            return "Halyard is paused. Send /resume first."
        if not (self._runner or self._runners) or self._registry is None:
            return "this control plane cannot send messages into a session."
        destination, _ = parse_destination(seat.chat) or (chat_id, None)
        if await self._session_for(destination) is None:
            if clash := await self._name_clash(seat):
                return f"{clash}. {_rename_one(seat)}"
            return f"the {seat.label} agent's session could not be found — /status says more."
        return None

    async def _refused_by(
        self,
        seat: Seat,
        landing: _Landing | None,
        chat_id: str,
        thread_id: int | None,
    ) -> bool:
        """Whether this seat's runtime takes nothing from a workflow, said if so.

        A workflow's step is Halyard sending by itself, which a runtime that
        refuses unattended work is never given — the workflow is not loaded
        when every agent a step could go to is one, and this is for a step that
        could have gone elsewhere.
        """
        from halyard.agents import registry

        why = registry.refuses_unattended(seat.runtime)
        if landing is None or not why:
            return False
        await self._say(
            f"🚫 Nothing was sent to <b>{html.escape(seat.label)}</b>: a workflow step sends on "
            f"its own, and {html.escape(why)}.",
            chat_id,
            thread_id,
        )
        await landing.missed(f"{seat.label} takes no work from a workflow")
        return True

    async def _forward_to_session(
        self,
        text: str,
        actor: str,
        chat_id: str,
        thread_id: int | None = None,
        landing: _Landing | None = None,
        preserve_on_failure: bool = False,
    ) -> None:
        """Put a typed message into the session that chat belongs to.

        Started as a detached task rather than awaited. A turn runs tools, and
        each tool may stop for an approval — which arrives as a button press
        this same poll loop has to read. Waiting here for the turn to finish
        would mean waiting for an approval that can never be delivered.

        `landing` is what waits on it getting there, told when it does not —
        here, or in `_deliver`.
        """
        if self._gate.paused:
            await self._say("⏸ Paused. Send /resume first.", chat_id, thread_id)
            if landing is not None:
                await landing.missed("Halyard is paused")
            return
        if not (self._runner or self._runners) or self._registry is None:
            await self._say(
                "This control plane cannot send messages into a session. That needs "
                "the agent CLI, so it has to run on the host rather than in a container.",
                chat_id,
                thread_id,
            )
            if landing is not None:
                await landing.missed("this control plane cannot send messages into a session")
            return

        seat = self._seat_for_chat(chat_id)
        if seat is not None and await self._refused_by(seat, landing, chat_id, thread_id):
            return

        found = await self._session_for(chat_id)
        if found is not None and found.runner.busy(found.session_id):
            # The runner serialises per session, so this would sit in silence
            # until the turn before it finished. Silence is what makes people
            # think a message was lost.
            await self._say(
                "⏳ Still working on the last one — yours is queued behind it. /stop ends both.",
                chat_id,
                thread_id,
            )
        if found is None:
            # Name the chat. Without it this says a seat is missing without
            # saying which one to add, and the id it wants is the one piece of
            # information nobody can look up from where they are standing — it
            # is not shown anywhere in Telegram's own interface.
            seat = self._seat_for_chat(chat_id)
            clash = await self._name_clash(seat)
            why = await self._why_unreachable(seat) if seat is not None and not clash else None
            if seat is None:
                said = (
                    f"No agent owns this chat (<code>{chat_id}</code>). Add it to a "
                    "seat's <code>chat:</code> in your seat configuration, then "
                    "restart — seats are read at startup."
                )
            elif clash:
                said = (
                    f"⚠️ Nothing was sent to <b>{html.escape(seat.label)}</b>: "
                    f"{html.escape(clash)}.\n\n{html.escape(_rename_one(seat))}"
                )
            elif why:
                # The runtime could not be asked at all, which is a different
                # sentence from "it has no such session". Measured: an opencode
                # TUI started without `--port` answers on no port, the lookup
                # comes back empty, and this said the seat's session did not
                # exist — while it sat open on the screen under that exact name.
                said = (
                    f"The <b>{html.escape(seat.label)}</b> agent's session could not "
                    f"be looked up — {html.escape(seat.runtime)} did not answer."
                    f"\n\n<pre>{html.escape(why)}</pre>"
                )
            else:
                said = (
                    f"The <b>{seat.label}</b> agent owns this chat, but "
                    f"{seat.runtime} has no session named "
                    f"<code>{seat.session}</code>. Check it with "
                    "<code>halyard doctor</code>."
                )
            await self._say(said, chat_id, thread_id)
            if landing is not None:
                await landing.missed(
                    f"{clash}. {_rename_one(seat)}"
                    if clash and seat
                    else "its session could not be found"
                )
            return

        seat = self._seat_for_chat(chat_id)
        self._worked_with(seat)
        if seat is not None:
            self._sent_to[seat.label] = found.session_id
        task = asyncio.create_task(
            self._deliver(
                found,
                text,
                actor,
                chat_id,
                thread_id,
                landing,
                preserve_on_failure=preserve_on_failure,
            ),
            name=f"a message to {seat.label if seat is not None else 'a session'}",
        )
        # Held so the loop does not drop the only reference and cancel it.
        for held in (self._sending, self._delivering):
            held.add(task)
            task.add_done_callback(held.discard)

    async def _session_for(self, chat_id: str) -> _SessionTarget | None:
        """Which runtime-owned session a chat belongs to.

        The configured name is tried first. It is addressable from a standing
        start — a control plane that restarted a second ago can still find the
        session — whereas the registry only knows what has fired a hook since it
        came up. Telling somebody to go run a command somewhere before they can
        send a message is not an answer.
        """
        # The seat that owns this group, if one does. That is the whole
        # routing rule in this direction: a group is a seat, a seat knows its
        # runtime and its session, and nothing has to be worked out per message.
        seat = self._seat_for_chat(chat_id)
        role = seat.role if seat else self._role_for_chat(chat_id)

        name = seat.session if seat else (role and self._session_names.get(role))
        if name:
            found = await self._resolve(seat, name)
            if found:
                runner = self._runner_for(seat)
                if runner is not None:
                    return _SessionTarget(found.session_id, self._project, found.cwd, runner)
            if await self._name_clash(seat):
                # Several sessions have its name, and none of them is this
                # chat's. Not the guesses below either: the session heard from
                # last is how a workflow step reached a side chat opened by
                # accident, under the name of the thread it came from.
                logger.warning(
                    "More than one session is named %r; nothing goes to the %s agent",
                    name,
                    seat.label if seat else role,
                )
                return None
            logger.warning(
                "No session named %r for the %s agent", name, seat.label if seat else role
            )

        # A chat no seat owns, which is a real way to work: sessions started for
        # small jobs report into the bot's own chat, several of them, and
        # answering one there is the natural thing to do.
        #
        # Answering it must reach the session whose message is being answered.
        # The fallback below takes whichever session was heard from last, which
        # is usually the same one and silently is not: a second session running
        # a command in between moves "last" without anybody seeing it, and the
        # reply lands in a conversation nobody was reading.
        #
        # What was delivered here is already written down, with the runtime that
        # owns the id — a session id means nothing without one.
        kept = self._kept(chat_id, SAID_FILE)
        if seat is None and role is None and kept is not None:
            spoke = last_said.last(kept, chat_id)
            if spoke is not None and spoke.session_id and spoke.agent_id:
                runner = self._runners.get(spoke.agent_id)
                if runner is not None:
                    logger.info(
                        "Answering %s in %s, which is what last spoke there",
                        spoke.session_id,
                        chat_id,
                    )
                    return _SessionTarget(spoke.session_id, self._project, None, runner)

        session = (
            await self._registry.latest_for_role(role)
            if role is not None
            else await self._registry.latest()
        )
        if session is None:
            return None
        runner = self._runners.get(session.agent_id) or self._runner_for(seat)
        if runner is None:
            return None
        return _SessionTarget(session.session_id, session.project, session.cwd, runner)

    def _seat_for_chat(self, chat_id: str) -> Seat | None:
        return for_chat(self._seats, chat_id) if self._seats else None

    def _worked_with(self, seat: Seat | None) -> None:
        """Note `seat` as the agent its role last worked with in its project,
        which the cards that ask for an agent offer first — see `last_agents`."""
        if seat is None or not seat.project or seat.role is None:
            return
        last_agents.remember(
            self._kept_for(seat.project, last_agents.FILE), role=seat.role.value, label=seat.label
        )

    def _recent_agents(self, project: str | None) -> dict[str, str]:
        """The agent each role last worked with in `project`, in the order the
        roles are listed: navigator, driver, reviewer."""
        if not project:
            return {}
        kept = last_agents.recent(self._kept_for(project, last_agents.FILE))
        return {role.value: kept[role.value] for role in Role if role.value in kept}

    def _agents_to_offer(self, chat_id: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """The agents `/forward` and `/to` offer from this chat, and the ones to
        offer first: those this chat's project last worked with. Never the
        chat's own agent — handing a reply back to whoever wrote it is a slip
        of the thumb, not an intention."""
        own = self._seat_for_chat(chat_id)
        labels = tuple(seat.label for seat in self._seats if seat is not own)
        first = tuple(self._recent_agents(self._project_name_for(chat_id)).values())
        return labels, first

    def _runner_for(self, seat: Seat | None):
        """The runtime a seat is, falling back to the only one there is."""
        return (seat and self._runners.get(seat.runtime)) or self._runner

    async def _resolve(self, seat: Seat | None, name: str):
        """Ask that seat's runtime what the name means.

        The channel used to import Claude Code's lookup directly, which made a
        second runtime impossible to add without editing this file — and would
        have gone looking for a Codex thread in `~/.claude`.
        """
        runner = self._runner_for(seat)
        if runner is None:
            return None
        return await asyncio.to_thread(runner.resolve, name)

    async def _name_clash(self, seat: Seat | None) -> str | None:
        """Why that seat's name finds no session, when several sessions have it.

        Asked of the seat's runtime, and only one where a session keeps one
        name can say: Codex. A Claude Code conversation is a new id every time
        it restarts, so its name on several is how it works.
        """
        if seat is None or not seat.session:
            return None
        asking = getattr(self._runner_for(seat), "name_clash", None)
        if asking is None:
            return None
        try:
            return await asyncio.to_thread(asking, seat.session)
        except Exception:
            logger.exception("Could not ask whether %s's name is on more than one session", seat)
            return None

    async def _astray(self, seat: Seat | None, session_id: str | None) -> str | None:
        """Why a reply found by `seat`'s name is not that seat's, or None when it is.

        A reply finds its seat by the name of the session it came from, and a
        Codex name can be on two threads at once: a side chat opened by
        accident took its thread's name. What a reply from there said would
        have been the agent's last word — handed on by its next transition,
        and read as its decision by a run waiting on it. So it is the seat's
        when it comes from the session the seat's name finds, or from the one
        its last message went to, which is the one a run waits on; any other
        is shown, marked, and nothing more.

        Only for a runtime where one session keeps one name. Claude Code
        resumes one conversation under a new id each time, and its replies
        come from whichever id it is on now.
        """
        if seat is None or not session_id or not seat.session:
            return None
        if getattr(self._runner_for(seat), "name_clash", None) is None:
            return None
        if self._sent_to.get(seat.label) == session_id:
            return None
        found = await self._resolve(seat, seat.session)
        if found is not None:
            if found.session_id == session_id:
                return None
            return (
                f"it came from another session named {seat.session} "
                f"({session_id[:8]}), not the one {seat.label} is on."
            )
        if clash := await self._name_clash(seat):
            return f"{clash}. {_rename_one(seat)}"
        # Not found at all: nothing to tell it apart from, so it routes as before.
        return None

    async def _why_unreachable(self, seat: Seat) -> str | None:
        """Why a seat's runtime could not be asked, if that is what happened.

        Asked of the runtime itself, through the check `halyard doctor` runs
        first — so this channel learns the reason without knowing a thing about
        the runtime. Only a failure is carried. A runtime that answered and has
        no session by that name is the other message, and that one is true.
        """
        from halyard.agents import registry

        spec = registry.get(seat.runtime)
        if spec is None or spec.check_available is None:
            return None
        try:
            found = await asyncio.to_thread(
                spec.check_available, **self._check_contexts.get(seat.runtime, {})
            )
        except Exception:
            logger.exception("Could not ask %s why it did not answer", seat.runtime)
            return None
        # A failure and the lines that belong to it — the fix is usually in the
        # continuation, and "nothing is answering" without "start it with
        # --port" is half an answer.
        said: list[str] = []
        for level, text in found:
            if level == "fail" or (not level and said):
                said.append(text)
            elif said:
                break
        return "\n".join(said) or None

    def _role_for_chat(self, chat_id: str) -> Role | None:
        for role, destination in self._routes.items():
            if destination and destination[0] == chat_id:
                return role
        return None

    async def _deliver(
        self,
        session: _SessionTarget,
        text: str,
        actor: str,
        chat_id: str | None = None,
        thread_id: int | None = None,
        landing: _Landing | None = None,
        preserve_on_failure: bool = False,
    ) -> None:
        session_id, project, cwd = session.session_id, session.project, session.cwd
        runtime = getattr(session.runner, "id", "?")
        # Asked only by what waits on its turn starting: everything else sends
        # as it always has.
        started = landing.started if landing is not None else None

        async def begun() -> bool:
            """Its turn is beginning, unless it was called back — and is then
            the one `/stop` in that session stops."""
            assert started is not None and landing is not None
            if not await started():
                return False
            self._step_turns[session_id] = landing
            return True

        told = {"started": lambda _: begun()} if started is not None else {}

        async def stopped_afterwards(reason: str) -> None:
            """Say so when a turn that *was* accepted then fell over.

            A different sentence from the one below, because it is a different
            thing: the message arrived, work happened, and then it stopped. The
            two were one message before, and it read "that did not reach" for a
            turn that had been running for a quarter of an hour.
            """
            await self._say(
                f"⚠️ The turn in <b>{html.escape(str(session_id))}</b> "
                f"({html.escape(str(runtime))}) stopped."
                f"\n\n<pre>{html.escape(the_useful_end(reason))}</pre>",
                chat_id,
                thread_id,
            )
            if landing is not None:
                # A workflow's step whose turn ended without its answer: the
                # run would wait for a reply nothing is writing.
                if self._step_turns.get(session_id) is landing:
                    del self._step_turns[session_id]
                await landing.ended(_last_line(reason) or "it stopped")

        stops_before, _ = self._stopped_in.get(session_id, (0, ""))
        delivered = False
        try:
            delivered = await session.runner.send(session_id, text, cwd, stopped_afterwards, **told)
        except Exception:
            logger.exception("Could not deliver a message to %s", session_id)
        finally:
            await self._record(
                user_message(
                    session_id=session_id,
                    actor=actor,
                    project=project,
                    length=len(text),
                    delivered=delivered,
                )
            )
        if delivered and landing is not None and landing.accepted is not None:
            # Whatever was waiting for it to land — a transition's round, counted
            # only now, so a message that reached nobody is not one. Failing
            # here costs that and nothing else: the message is in.
            try:
                await landing.accepted()
            except Exception:
                logger.exception("Could not note that a message reached %s", session_id)
            if started is None:
                # A runtime that never says a turn started: its turn is the one
                # going in the session from acceptance.
                self._step_turns[session_id] = landing
        if not delivered and landing is not None and not await landing.still():
            # Called back while it waited behind a turn: nothing reached the
            # session, and whoever called it back has said so.
            logger.info("A step for %s was called back before it was sent", session_id)
            return
        stops_after, stopped_by = self._stopped_in.get(session_id, (0, ""))
        if not delivered and landing is not None and stops_after != stops_before:
            # It waited behind a turn somebody stopped, and went with it: what
            # they stopped is what happened, not a message that reached nobody.
            logger.info("A step for %s went with a turn %s stopped", session_id, stopped_by)
            await landing.dropped_by(stopped_by)
            return
        if not delivered:
            # Name what was tried. "Check the log" is the message this project
            # keeps having to replace: the person reading it is on a phone,
            # away from the machine, and the one fact they cannot recover from
            # there is which session this went to and under which runtime.
            # Two runtimes can hold one name, so neither half is enough alone.
            #
            # This now means what it says. It used to also cover a turn that
            # had been accepted and was killed by a timeout fifteen minutes
            # later; that case goes through `stopped_afterwards` above.
            because = getattr(session.runner, "last_error", lambda _: None)(session_id)
            # The runtime usually said why, on a stream this used to discard.
            # "Not logged in · Please run /login" was printed by the CLI, thrown
            # away, and replaced with an instruction to read a log on a machine
            # the person had walked away from.
            detail = (
                f"\n\n<pre>{html.escape(the_useful_end(because))}</pre>"
                if because
                else "\n\nNothing was printed. <code>halyard doctor</code> checks the rest."
            )
            await self._say(
                f"⚠️ That did not reach <b>{html.escape(str(session_id))}</b> "
                f"({html.escape(str(runtime))}).{detail}"
                + (
                    "\n\nThe prepared text, to paste in:"
                    if preserve_on_failure and text.strip()
                    else ""
                ),
                chat_id,
                thread_id,
            )
            if preserve_on_failure and text.strip():
                for chunk in cards.split_for_telegram(text):
                    await self._say(html.escape(chunk), chat_id, thread_id)
            if landing is not None:
                await landing.missed(_last_line(because) or "nothing was printed")

    async def _status(self, here: str | None = None) -> str:
        state = await self._gate.state()
        open_requests = await self._store.list_open()
        lines = [
            f"<b>Halyard — {html.escape(self._project)}</b>",
            "",
            f"Gate: {'⏸ paused' if state.paused else '▶️ running'}",
        ]
        if here:
            lines.append(self._whose_chat(here))
        if state.changed_by:
            lines.append(f"  last changed by {html.escape(state.changed_by)}")

        seats = await self._describe_seats()
        if seats:
            lines += ["", "<b>Sessions</b>"]
            lines += seats

        lines.append("")
        lines.append(f"Open approvals: {len(open_requests)}")
        for request in open_requests[:5]:
            remaining = cards.format_remaining(request.expires_at, self._clock())
            lines.append(
                f"  • {html.escape(request.project)} — "
                f"<code>{html.escape(request.command_summary[:60])}</code> ({remaining})"
            )
        return "\n".join(lines)

    async def _choose(
        self, what: str, value: str, chat_id: str | None, thread_id: int | None
    ) -> None:
        """Show or set the model or effort a seat will use.

        Only for turns started from here. Without an override, a resumed Claude
        session inherits its existing model. Other runtimes answer through the
        same preference interface with their own defaults.
        """
        seat = self._seat_for_chat(chat_id or "")
        runner = self._runner_for(seat)
        if runner is None:
            await self._say("No runner: this control plane cannot start turns.", chat_id, thread_id)
            return

        found = await self._session_for(chat_id or "")
        if found is None:
            await self._say("No session for this chat.", chat_id, thread_id)
            return
        session_id = found.session_id
        # Use the runner carried by the resolved target. The registry fallback
        # may know the runtime even when the chat has no configured seat.
        runner = found.runner

        # Ask the runtime what it accepts rather than importing one runtime's
        # list. The channel held `EFFORT_LEVELS` from the Claude Code module
        # until a Codex investigation pointed at it: a chat layer that knows a
        # specific runtime's constants is the thing this architecture exists to
        # prevent, and it would have rejected a perfectly valid Codex effort.
        #
        # `enforced` is why the flag is in `options()` at all. Effort is a
        # closed set worth checking; models are not, and refusing one released
        # this morning because it is missing from a list written months ago
        # would be worse than passing it through.
        offered = runner.options(session_id)
        if what not in offered and what in runner.options():
            # The runtime has the setting, and the model this session is on does
            # not — or has not answered yet, so which one it is cannot be told.
            await self._say(
                f"No <b>{what}</b> to choose here: the model this session is on has none, or "
                "is not known until it has answered once.",
                chat_id,
                thread_id,
            )
            return
        if what not in offered:
            # A runtime that does not have this setting at all. Left to fall
            # through, `/effort high` on an opencode seat answered "turns from
            # here will use high" and set nothing, because its messages carry a
            # model and nothing about how hard it thinks. A confirmation for
            # something that did not happen is worse than a refusal.
            await self._say(
                f"{seat.runtime if seat else 'This runtime'} has no <b>{what}</b> setting"
                + (
                    f" — it takes {', '.join(sorted(offered))}."
                    if offered
                    else ", and nothing here can be chosen."
                ),
                chat_id,
                thread_id,
            )
            return
        allowed, enforced = offered.get(what, ((), False))
        cleared = value.lower() in ("default", "clear", "reset")
        if value and not cleared and enforced and value.lower() not in allowed:
            await self._say(
                f"{what.capitalize()} is one of: <code>{' '.join(allowed)}</code>",
                chat_id,
                thread_id,
            )
            return

        if value:
            setter = runner.set_model if what == "model" else runner.set_effort
            setter(session_id, None if cleared else value)
            if cleared:
                model, effort = runner.preferences(session_id)
                back_to = model if what == "model" else effort
                answer = (
                    f"Cleared. Turns from here will use <b>{html.escape(back_to)}</b>."
                    if back_to
                    else (
                        f"Cleared. Turns from here will leave the {what} "
                        "to the resumed session/runtime."
                    )
                )
            else:
                answer = f"Turns started from here will use <b>{html.escape(value)}</b>."
            await self._say(answer, chat_id, thread_id)
            return

        model, effort = runner.preferences(session_id)
        chosen = model if what == "model" else effort
        role = seat.role if seat else self._role_for_chat(chat_id or "")
        wanted = seat.session if seat else self._session_names.get(role or Role.NAVIGATOR, "")
        ref = await self._resolve(seat, wanted or "")
        in_use = (ref.model if what == "model" else ref.effort) if ref else None
        lines = [f"<b>{what}</b>", f"  in the session: {html.escape(str(in_use or 'unknown'))}"]
        if chosen:
            lines.append(f"  from here: <b>{html.escape(chosen)}</b>")
        lines.append(f"\nSet with <code>/{what} &lt;value&gt;</code>, or <code>default</code>.")
        # Buttons when the runtime named a closed set, and the typed form
        # regardless: models are open-ended, so a name released this morning
        # has to work whether or not it is on a keyboard written months ago.
        await self._say(
            "\n".join(lines), chat_id, thread_id, reply_markup=cards.choices(what, allowed)
        )

    def _options(self, chat_id: str | None = None) -> str:
        """Everything that can be chosen, asked of the runtime rather than known.

        One message, because the question it answers — "what can I even say
        here?" — is asked from a phone, where reading a manual is not an option
        and a wrong guess costs a round trip.

        Nothing here is hardcoded in this module. A second runtime shows up in
        this output by existing, and a model list updated in the environment
        appears without a release.
        """
        runner = self._runner_for(self._seat_for_chat(chat_id or ""))
        if runner is None:
            return "No runner: this control plane cannot start turns."

        lines = [f"<b>{html.escape(runner.id)}</b>"]
        for name, (values, enforced) in runner.options().items():
            shown = " ".join(html.escape(v) for v in values)
            lines.append(f"\n/{name}  <code>{shown}</code>")
            if not enforced:
                # Otherwise a model released after this list was written looks
                # unavailable, and the honest answer is that it probably works.
                lines.append("  ↳ anything else is passed through and may work.")
        lines.append("\nAdd <code>default</code> to give a choice back to the session.")
        return "\n".join(lines)

    def _whose_chat(self, here: str) -> str:
        """This chat's id, and the agent it belongs to.

        The id is what an agent's `chat:` needs, and a new group has no other
        way to say it: reading it from Telegram's own API means stopping
        Halyard first, because a running poll takes every update. Two agents
        in one chat are said too — a typed message reaches only the first.
        """
        chat = html.escape(here)
        owners = [
            seat.label
            for seat in self._seats
            if seat.chat and (seat.chat == here or seat.chat.split(":")[0] == here)
        ]
        if not owners and (role := self._role_for_chat(here)):
            owners = [role.value]
        if not owners and here == self._chat_id:
            return (
                f"This chat: <code>{chat}</code> — the default group, where anything "
                "unrouted lands."
            )
        if not owners:
            return (
                f"This chat: <code>{chat}</code> — no agent speaks here; give one "
                f'<code>chat: "{chat}"</code> in <code>halyard.yaml</code>.'
            )
        if len(owners) == 1:
            return f"This chat: <code>{chat}</code> — {html.escape(owners[0])}'s."
        named = ", ".join(html.escape(label) for label in owners)
        return (
            f"This chat: <code>{chat}</code> — {named} all speak here, and a typed "
            f"message reaches only {html.escape(owners[0])}."
        )

    async def _describe_seats(self) -> list[str]:
        """One line per configured seat: what it is, and what is answering.

        Which model a seat is on is invisible from a phone otherwise, and in a
        navigator/driver pair the two are usually deliberately different — a
        thinking one and a cheap one. Worth being able to check before sending
        an expensive instruction to the wrong one.
        """
        # Every seat, not every role: there are two drivers now, and telling
        # them apart is the point of listing them at all.
        configured = self._seats or [
            Seat(label=role.value, runtime=default_runtime(), session=name, role=role)
            for role, name in self._session_names.items()
        ]

        lines: list[str] = []
        for seat in configured:
            name = seat.session
            if not name:
                continue
            ref = await self._resolve(seat, name)
            label = f"{seat.label} ({seat.runtime}): <b>{html.escape(name)}</b>"
            if ref is None:
                lines.append(f"  {label} — not found")
                continue
            details = " · ".join(filter(None, [ref.model, ref.effort and f"effort {ref.effort}"]))
            seat_runner = self._runner_for(seat)
            busy = " · ⏳ working" if seat_runner and seat_runner.busy(ref.session_id) else ""
            lines.append(f"  {label}\n     at the desk: {html.escape(details) or 'unknown'}{busy}")
            # Where this seat stands against its usage windows, when its runtime
            # keeps that. Asked of the registry, which asks the runtime — this
            # module has never known what a rate limit looks like and should not
            # start now.
            if standing := transcripts.usage_for(ref.session_id, watching_for(seat.runtime)):
                lines.append(f"     used: {html.escape(' · '.join(standing))}")
            if seat_runner is not None:
                model, effort = seat_runner.preferences(ref.session_id)
                mine = " · ".join(filter(None, [model, effort and f"effort {effort}"]))
                lines.append(
                    f"     from here: {html.escape(mine) or 'inherits the session/runtime'}"
                )
        return lines

    async def _say(
        self,
        text: str,
        chat_id: str | None = None,
        thread_id: int | None = None,
        reply_markup: dict | None = None,
        reply_to_message_id: int | None = None,
        *,
        kind: str = "",
        key: str = "",
        expires_at: datetime | None = None,
        ending: Callable[[str, str | None], str] | None = None,
        status: bool = False,
    ) -> Card | None:
        """Answer in the conversation that asked.

        Not in the configured default chat, which is where this used to go: ask
        the navigator group something and the reply appeared in a private chat
        with the bot, which reads as the message having been lost.

        Anything said with buttons under it is a card, kept by the desk so it
        closes: `kind` and `key` say what it is about when the buttons do not,
        `expires_at` when it stops meaning anything, and `ending` what it says
        then. See `CardDesk`. The card, when it is one and it arrived.

        `status` marks a message that only says how something is getting on,
        which arrives without a sound unless `TELEGRAM_QUIET_STATUS` is off.
        """
        try:
            return await self._desk.open(
                chat_id or self._chat_id,
                text,
                reply_markup,
                thread=thread_id,
                reply_to=reply_to_message_id,
                kind=kind,
                key=key,
                expires_at=expires_at,
                ending=ending,
                silent=status and self._quiet_status,
            )
        except Exception:
            logger.warning("Could not answer a command", exc_info=True)
            return None

    async def _handle_callback(self, callback: dict) -> None:
        query_id = str(callback.get("id", ""))
        user_id = str((callback.get("from") or {}).get("id", ""))

        chosen = cards.parse_choice_data(callback.get("data") or "")
        if chosen is not None:
            # Checked exactly as an approval is. Setting the model for a seat
            # is not an approval, but it is still an action taken on somebody
            # else's session, and the button is visible to a whole group.
            if user_id not in self._authorized:
                await self._record(unauthorized_callback(actor=f"tg:{user_id}", channel="telegram"))
                await self._dismiss(query_id)
                return
            message = callback.get("message") or {}
            here = str((message.get("chat") or {}).get("id") or "") or None
            what, value = chosen
            await self._dismiss(query_id)
            # Spent before it is acted on, whatever it is: a second press then
            # finds nothing to press. Only a run's own buttons keep their card.
            await self._spend(what, value, callback.get("data") or "", message, here)
            if what == "cancel":
                return
            if what in ("do", "prompt"):
                # A command pressed on a menu card is that command typed: the
                # same path, the same checks, the same log.
                allowed = (*ACTIONS, *AGENT) if what == "do" else tuple(self._prompts)
                if value not in allowed:
                    return
                await self._handle_message(
                    {
                        "message_id": message.get("message_id"),
                        "from": callback.get("from"),
                        "chat": message.get("chat"),
                        "message_thread_id": message.get("message_thread_id"),
                        "text": f"/{value}",
                    }
                )
                return
            if what == "label":
                await self._label_task(value, here or "", message.get("message_thread_id"))
                return
            if what == "run":
                await self._run_command(value, here or "", message.get("message_thread_id"))
                return
            if what == "commit":
                # Detached, as `/commit` is: an option may run the project's
                # gate and its inspections before there is a card.
                thread = message.get("message_thread_id")
                self._detach(
                    self._propose_commit(here or "", thread)
                    if value == cards.PLAIN_COMMIT
                    else self._commit(value, here or "", thread),
                    "/commit",
                )
                return
            if what in ("inspect", "check"):
                # `check` is what a card said until 2026-09-23; its buttons still
                # work. Detached, as the command is: an inspection is a model turn
                # over a whole report, and this loop answers everybody else's.
                self._detach(
                    self._run_inspection(value, here or "", message.get("message_thread_id")),
                    "/inspect",
                )
                return
            if what == "result":
                await self._send_result(
                    value, f"tg:{user_id}", here or "", message.get("message_thread_id")
                )
                return
            if what in ("flow", "flowat"):
                # `flowat` is a step pressed: the workflow, then its place.
                name, _, index = value.rpartition(">") if what == "flowat" else (value, "", "")
                self._detach(
                    self._run_workflow(
                        name,
                        here or "",
                        message.get("message_thread_id"),
                        f"tg:{user_id}",
                        start=int(index) if what == "flowat" and index.isdigit() else None,
                    ),
                    "/workflow",
                )
                return
            if what == "pick":
                # Detached: it writes to the task's tracker, then runs whatever
                # needed the label — a transition, a command, a workflow's step.
                self._detach(
                    self._label_picked(
                        value,
                        here or "",
                        message.get("message_thread_id"),
                        f"tg:{user_id}",
                        card=message,
                    ),
                    "/pick",
                )
                return
            if what == "flowto":
                parts = value.split(">")
                place = parts[1] if len(parts) > 1 else ""
                self._detach(
                    self._resume_workflow(
                        "to",
                        here or "",
                        message.get("message_thread_id"),
                        place=int(place) if place.isdigit() else -1,
                        back=len(parts) > 2 and parts[2] == "b",
                        speaker=parts[3] if len(parts) > 3 else "",
                        card=self._desk.find(here, message.get("message_id")),
                    ),
                    "/workflow",
                )
                return
            if what in ("flowgo", "flowstop", "flowon", "flowpick"):
                self._detach(
                    self._resume_workflow(
                        what.removeprefix("flow"),
                        here or "",
                        message.get("message_thread_id"),
                        card=self._desk.find(here, message.get("message_id")),
                        actor=f"tg:{user_id}",
                    ),
                    "/workflow",
                )
                return
            # A transition's buttons, under the kinds they had when transitions
            # were handoffs: the wire format, never shown, and in every chat.
            if what in ("handoff", "handto"):
                name, _, label = value.partition(">")
                self._detach(
                    self._run_transition(
                        name,
                        here or "",
                        message.get("message_thread_id"),
                        f"tg:{user_id}",
                        to=label or None,
                    ),
                    "/transition",
                )
                return
            if what == "open":
                await self._open_application(value, here or "", message.get("message_thread_id"))
                return
            if what == "fwd":
                await self._forward_last(
                    value, f"tg:{user_id}", here or "", message.get("message_thread_id")
                )
                return
            if what == "to":
                carried = ((message.get("reply_to_message") or {}).get("text") or "").strip()
                # The anchor may be the command itself, in which case the text
                # is everything after `/to`.
                if carried.startswith("/to"):
                    carried = carried.partition(" ")[2].strip()
                if _is_our_own_prompt(carried):
                    # Halyard's own words are not somebody's message.
                    #
                    # The seat menu is posted as a reply, and the client is free
                    # to anchor it to whatever is nearby — which on a second
                    # attempt was the "Send what to nav?" left over from the
                    # first. That question was then carried as the sentence to
                    # hand over, so Halyard asked an agent its own question and
                    # the agent, reasonably, said it did not understand.
                    carried = ""
                if not carried:
                    # No message to carry — the seat was picked from a bare
                    # `/to`. Ask for the text, naming the seat in the question
                    # so the answer arrives knowing where it goes.
                    await self._ask_for_text(
                        value, here or "", message.get("message_thread_id"), user_id
                    )
                    return
                # Said here as well as on the typed path. This one had no line
                # at all, so a message handed over by a button went wherever it
                # went without a trace, and working out where took a screenshot.
                logger.info("Handing to agent %s from tg:%s: %r", value, user_id, carried[:60])
                await self._forward_to_seat(
                    f"{value} {carried}",
                    f"tg:{user_id}",
                    here or "",
                    message.get("message_thread_id"),
                )
                return
            await self._choose(what, value, here, message.get("message_thread_id"))
            return

        asked = cards.parse_question_data(callback.get("data") or "")
        if asked is not None:
            await self._answer_question(asked, user_id, query_id, callback)
            return

        proposed = commit_card.parse_callback_data(callback.get("data") or "")
        if proposed is not None:
            # Detached like the command that made the card: `Commit & push`
            # reaches a network, and a poller waiting on that answers nobody.
            self._detach(
                self._decide_commit(proposed, user_id, query_id, callback), "commit button"
            )
            return

        parsed = cards.parse_callback_data(callback.get("data") or "")

        if parsed is None:
            await self._dismiss(query_id)
            return

        handle, nonce, action = parsed
        entry = self._open.get(handle)
        request_id = entry[0].request_id if entry else None

        if user_id not in self._authorized:
            # Recorded, then ignored. No message back that would confirm the
            # request exists, or that this bot has anything to do with it.
            await self._record(
                unauthorized_callback(
                    actor=f"tg:{user_id}", request_id=request_id, channel="telegram"
                )
            )
            logger.warning("Ignoring callback from unauthorized Telegram user %s", user_id)
            await self._dismiss(query_id)
            return

        if entry is None:
            await self._dismiss(query_id, "That request is no longer open.")
            await self._close_pressed(callback, "⌛ <i>No longer open.</i>")
            return

        request, message_id, chat_id, thread_id = entry

        if action == cards.SHOW_FULL:
            # To the chat the card is in. `chat_id` came off the pending entry,
            # which is where the question was asked and where somebody is
            # looking right now.
            await self._put_long_content(chat_id, thread_id, request.command_full, "Full command")
            await self._dismiss(query_id)
            return

        decision = Decision.ALLOW if action == cards.ALLOW else Decision.DENY
        actor = f"tg:{user_id}"

        try:
            await self._store.resolve(
                request.request_id, nonce=nonce, decision=decision, decided_by=actor
            )
        except AlreadyResolvedError:
            ended = await self._store.resolution_of(request.request_id)
            late = self._too_late(ended.reason if ended else None)
            if late:
                # Not a second press: the first one, after nobody answered in
                # time or after Halyard stopped. Recorded as what it is — the
                # timeout already is — rather than as a replay.
                decision, said = late
                await self._settle_card(request, message_id, chat_id, decision, None)
                await self._dismiss(query_id, said)
                return
            await self._record(replayed_callback(actor=actor, request_id=request.request_id))
            await self._dismiss(query_id, "Already decided.")
            return
        except InvalidNonceError:
            await self._record(invalid_nonce(actor=actor, request_id=request.request_id))
            logger.warning("Callback for %s carried a bad nonce", request.request_id)
            await self._dismiss(query_id)
            return
        except ApprovalExpiredError:
            await self._settle_card(request, message_id, chat_id, "deny", None)
            await self._dismiss(query_id, "Too late — that expired and was denied.")
            return
        except UnknownApprovalError:
            # The store has evicted it, so nothing here can be resolved again.
            self._open.pop(handle, None)
            await self._dismiss(query_id, "That request is no longer open.")
            await self._desk.close(chat_id, message_id, outcome="⌛ <i>No longer open.</i>")
            return

        if action == cards.STOP:
            # Refused like any denial, and then the inspection that asked is ended:
            # Deny alone leaves it free to try the next thing, which is exactly
            # what somebody pressing Stop wants to stop.
            await self._settle_card(request, message_id, chat_id, "stop", actor)
            await self._stop_inspection(request.session_id, actor)
            await self._dismiss(query_id, "Stopped.")
            return
        await self._settle_card(request, message_id, chat_id, decision.value, actor)
        await self._dismiss(query_id, "Allowed." if decision is Decision.ALLOW else "Denied.")

    # --- helpers ------------------------------------------------------------

    def _backoff(self, failures: int) -> float:
        """Wait longer as failures pile up, but never longer than the cap."""
        return min(self._poll_retry_seconds * (2 ** (failures - 1)), POLL_RETRY_MAX_SECONDS)

    async def _settle_card(
        self,
        request: ApprovalRequest,
        message_id: int,
        chat_id: str,
        decision: str,
        by: str | None,
    ) -> None:
        """Rewrite the card to show the outcome and drop the buttons.

        Cosmetic, through the desk: the decision is already recorded and the
        nonce is spent, so a card that cannot be edited is untidy rather than
        dangerous, and one already closed is left as it is.
        """
        await self._desk.close(
            chat_id,
            message_id,
            text=cards.render_resolved(
                request,
                decision=decision,
                by=by,
                inspection=self._inspection_named(request.session_id),
            ),
        )

    async def _spend(
        self, what: str, value: str, data: str, message: dict, chat_id: str | None
    ) -> None:
        """Close the card a choice was pressed on, saying what was chosen.

        Every choice is made once: a picker pressed twice ran its inspection
        twice and handed the same reply on twice. So the card closes on the
        press, before the choice is acted on. A workflow run's own buttons are
        the exception — the run goes on after them, and so does its card. See
        `STANDING`.
        """
        if what in STANDING:
            return
        card = self._desk.find(chat_id, message.get("message_id"))
        if what == "cancel":
            outcome = "✖️ Cancelled"
        else:
            chosen = self._chosen(what, value, self._desk.button(card, data))
            if not chosen:
                # A label picked for a command on a card from before a restart:
                # which label it was is read from the project, and its handler
                # closes the card once it knows. See `_label_picked`.
                return
            outcome = f"☑️ {html.escape(chosen)}"
        await self._desk.close(
            chat_id, message.get("message_id"), outcome=outcome, shown=message.get("text") or ""
        )

    @staticmethod
    def _chosen(what: str, value: str, button: str) -> str:
        """What a pressed choice was, in words, for the card it closes: the
        value, where the value is readable, and the button's own label where it
        is not — a step's place, a label's position in its group."""
        if what in ("do", "prompt"):
            return f"/{value}"
        if what in ("handoff", "handto", "result"):
            name, _, label = value.partition(">")
            return f"{name} → {label}" if label else name
        if what == "flowat":
            if button:
                return button
            name, _, index = value.rpartition(">")
            return f"{name}, step {int(index) + 1}" if index.isdigit() else name
        if what == "pick":
            return button
        if what == "commit":
            return "Commit" if value == cards.PLAIN_COMMIT else value
        return value

    async def _close_pressed(self, callback: dict, outcome: str) -> None:
        """Close the card a button was pressed on, when what it asked is gone —
        decided and forgotten, or from before a restart. It can do nothing
        more, so it stops offering to."""
        message = callback.get("message") or {}
        await self._desk.close(
            str((message.get("chat") or {}).get("id") or "") or None,
            message.get("message_id"),
            outcome=outcome,
            shown=message.get("text") or "",
        )

    @staticmethod
    def _too_late(reason: ResolutionReason | None) -> tuple[str, str] | None:
        """How a card reads, and what its press is told, when the approval it
        asked ended without anybody here: the deadline, or Halyard stopping.
        None for an approval somebody decided."""
        if reason in (ResolutionReason.TIMEOUT, ResolutionReason.EXPIRED):
            return "expired", "Too late — that expired and was denied."
        if reason is ResolutionReason.SHUTDOWN:
            return "shutdown", "Too late — Halyard stopped, and it was denied."
        return None

    async def _close_card(
        self, message: dict, chat_id: str | None, outcome: str = "✖️ Cancelled"
    ) -> None:
        """Take the buttons off a choice card, and say what became of it — that
        it was cancelled, or what was chosen on it. `outcome` is HTML.

        The text stays, so the chat still shows what was offered; the buttons
        go, so nothing on it can be pressed by mistake afterwards.
        """
        await self._desk.close(
            chat_id,
            message.get("message_id"),
            outcome=outcome,
            shown=message.get("text") or "",
        )

    async def _dismiss(self, query_id: str, text: str | None = None) -> None:
        if not query_id:
            return
        try:
            await self._api.answer_callback_query(query_id, text=text)
        except Exception:
            logger.debug("Could not answer callback query %s", query_id, exc_info=True)

    async def _record(self, record) -> None:
        try:
            await self._audit.record(record)
        except Exception:
            logger.exception("Could not record %s", record.action.value)

    async def _answer_question(
        self, asked: tuple[str, str, int], user_id: str, query_id: str, callback: dict
    ) -> None:
        """Resolve a question from a tapped option."""
        handle, nonce, index = asked
        entry = self._open_questions.get(handle)
        request_id = entry[0].request_id if entry else None

        if user_id not in self._authorized:
            await self._record(
                unauthorized_callback(
                    actor=f"tg:{user_id}", request_id=request_id, channel="telegram"
                )
            )
            await self._dismiss(query_id)
            return

        if entry is None:
            await self._dismiss(query_id, "That question is no longer open.")
            await self._close_pressed(callback, "⌛ <i>No longer open.</i>")
            return

        request, message_id, chat_id = entry
        if request.multi_select:
            await self._pick(request, message_id, chat_id, handle, nonce, index, user_id, query_id)
            return
        if not 0 <= index < len(request.options):
            # A button that names an option the request does not have. Nothing
            # to answer with, and guessing would be the wrong kind of helpful.
            await self._dismiss(query_id)
            return

        answer = request.options[index].label
        await self._resolve_question(
            request, message_id, chat_id, nonce, answer, f"tg:{user_id}", handle, query_id
        )

    async def _pick(
        self,
        request: QuestionRequest,
        message_id: int,
        chat_id: str,
        handle: str,
        nonce: str,
        index: int,
        user_id: str,
        query_id: str,
    ) -> None:
        """A press on a question that takes several picks: an option ticks or
        unticks itself, and Done answers with every option ticked, in the order
        they were offered, joined by ", "."""
        if not secrets.compare_digest(nonce, request.nonce):
            await self._record(invalid_nonce(actor=f"tg:{user_id}", request_id=request.request_id))
            await self._dismiss(query_id)
            return
        picked = self._picked.setdefault(handle, set())
        if index == len(request.options):
            if not picked:
                await self._dismiss(query_id, "Tick at least one option first.")
                return
            answer = ", ".join(request.options[i].label for i in sorted(picked))
            await self._resolve_question(
                request, message_id, chat_id, nonce, answer, f"tg:{user_id}", handle, query_id
            )
            return
        if not 0 <= index < len(request.options):
            await self._dismiss(query_id)
            return
        picked ^= {index}
        card = self._desk.find(chat_id, message_id)
        keyboard = cards.question_keyboard(request, frozenset(picked))
        if card is not None and keyboard is not None:
            await self._desk.rebutton(card, keyboard)
        await self._dismiss(query_id)

    async def question_left_at_desk(
        self,
        *,
        session_id: str,
        agent_id: str,
        project: str,
        role: Role | None,
        session_name: str | None,
        questions: list[str],
        why: str,
    ) -> None:
        """Say that a question which could not be put on a card is waiting at
        the desk, in the chat its card would have gone to. See
        `QuestionService._left_at_desk`."""
        chat_id, thread_id = self._route(role, session_name, agent_id, session_id, project)
        await self._say(
            cards.render_question_left_at_desk(
                project=project, role=role, questions=questions, why=why
            ),
            chat_id,
            thread_id,
        )

    async def _answer_open_question_with_text(
        self, here: str, text: str, user_id: str, replied_to: int | None = None
    ) -> bool:
        """Answer the question open in this chat with a typed reply.

        The "Other" path the tool always offers, and the reason a question card
        says *reply with your own words*. The session is blocked on the question,
        so a message typed into this chat is the answer to it rather than a new
        turn — which could not be delivered anyway while the turn is paused.

        Returns whether a question was answered, so the caller knows not to treat
        the message as ordinary chat.
        """
        entry = self._question_replied_to(here, replied_to) or self._oldest_open_question_in(here)
        if entry is None:
            return False
        handle, (request, message_id, chat_id) = entry
        # The request's own nonce: authorisation here is "an allowed user, and a
        # question open in the chat it was asked in", which the caller already
        # checked. The nonce guards a public button against replay; a typed
        # answer is not that.
        await self._resolve_question(
            request, message_id, chat_id, request.nonce, text, f"tg:{user_id}", handle, None
        )
        return True

    async def _resolve_question(
        self,
        request: QuestionRequest,
        message_id: int,
        chat_id: str,
        nonce: str,
        answer: str,
        actor: str,
        handle: str,
        query_id: str | None,
    ) -> None:
        """Record an answer and settle the card, whichever way it arrived."""
        if self._question_store is None:
            return
        self._picked.pop(handle, None)
        try:
            await self._question_store.answer(
                request.request_id, nonce=nonce, answer=answer, decided_by=actor
            )
        except AlreadyAnsweredError:
            ended = await self._question_store.resolution_of(request.request_id)
            if ended is not None and ended.answer is None:
                # Nobody answered it here in time: it went back to the terminal,
                # and this press is the first one, late — not a replay.
                await self._settle_question_card(request, message_id, chat_id, None, None)
                self._open_questions.pop(handle, None)
                await self._dismiss(query_id, "Too late — that went back to the terminal.")
                return
            await self._record(replayed_callback(actor=actor, request_id=request.request_id))
            await self._dismiss(query_id, "Already answered.")
            return
        except QuestionInvalidNonceError:
            await self._record(invalid_nonce(actor=actor, request_id=request.request_id))
            await self._dismiss(query_id)
            return
        except QuestionExpiredError:
            await self._settle_question_card(request, message_id, chat_id, None, None)
            self._open_questions.pop(handle, None)
            await self._dismiss(query_id, "Too late — that went back to the terminal.")
            return
        except UnknownQuestionError:
            self._open_questions.pop(handle, None)
            await self._dismiss(query_id, "That question is no longer open.")
            await self._desk.close(chat_id, message_id, outcome="⌛ <i>No longer open.</i>")
            return

        self._open_questions.pop(handle, None)
        # A question with no deadline was asked by an agent that carried on
        # (Codex): its answer is queued behind whatever turn is running there.
        queued = request.expires_at is None
        await self._settle_question_card(request, message_id, chat_id, answer, actor, queued=queued)
        await self._dismiss(query_id, "Queued for the agent." if queued else "Answered.")

    async def close_question(
        self, request: QuestionRequest, *, answer: str | None, by: str
    ) -> None:
        """Take the buttons off a question settled somewhere else, saying what
        was answered there — or that it was left for something else — so the
        phone stops asking a settled question."""
        handle = cards.question_handle_of(request)
        entry = self._open_questions.pop(handle, None)
        if entry is None:
            return
        _, message_id, chat_id = entry
        if answer is not None:
            await self._settle_question_card(request, message_id, chat_id, answer, by)
            return
        await self._desk.close(chat_id, message_id, text=cards.render_question_set_aside(request))

    async def _settle_question_card(
        self,
        request: QuestionRequest,
        message_id: int,
        chat_id: str,
        answer: str | None,
        by: str | None,
        *,
        queued: bool = False,
    ) -> None:
        await self._desk.close(
            chat_id,
            message_id,
            text=cards.render_question_resolved(request, answer=answer, by=by, queued=queued),
        )

    def _oldest_open_question_in(
        self, chat_id: str
    ) -> tuple[str, tuple[QuestionRequest, int, str]] | None:
        """The longest-waiting question routed to this chat, if any.

        Only one with a deadline. A question with none — Codex's, waiting at
        the desk for as long as it takes — would otherwise take every message
        typed into the chat from then on as its answer, so it is answered by
        replying to its card instead. See `_question_replied_to`.
        """
        self._forget_expired_questions()
        candidates = [
            (handle, entry)
            for handle, entry in self._open_questions.items()
            if entry[2] == chat_id and entry[0].expires_at is not None
        ]
        if not candidates:
            return None
        return min(candidates, key=lambda item: item[1][0].created_at)

    def _question_replied_to(
        self, chat_id: str, replied_to: int | None
    ) -> tuple[str, tuple[QuestionRequest, int, str]] | None:
        """The open question whose card this message replies to, if any."""
        if replied_to is None:
            return None
        for handle, entry in self._open_questions.items():
            if entry[2] == chat_id and entry[1] == replied_to:
                return handle, entry
        return None

    def _forget_expired_questions(self) -> None:
        now = self._clock()
        for handle in [
            h
            for h, (r, _, _) in self._open_questions.items()
            if r.expires_at is not None and now >= r.expires_at
        ]:
            del self._open_questions[handle]
            self._picked.pop(handle, None)

    def _forget_expired(self) -> None:
        """Drop cards that can no longer be acted on.

        Decided requests are deliberately *not* dropped here. Forgetting one the
        moment it is answered would make a second press look like a press on
        something unknown, and it would go unrecorded — but a button being
        pressed twice is exactly the kind of thing an audit log exists for. They
        are held until their deadline passes, by which point the store refuses
        them anyway.
        """
        now = self._clock()
        for handle in [
            h
            for h, (r, _, _, _) in self._open.items()
            if r.expires_at is not None and now >= r.expires_at
        ]:
            del self._open[handle]
