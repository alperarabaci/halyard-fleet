"""The FastAPI application.

Thin on purpose. The endpoint parses a request, hands it to `ApprovalService`,
and turns the answer into JSON. Every decision about what an answer should be
lives in core, where it can be tested without a web server in the way.

One rule shapes this module: **a hook bridge must always receive a decision it
can act on.** Claude Code runs the command when a hook fails to answer cleanly,
so an unhandled exception here would eventually become an approval. The service
does not raise; the middleware below catches whatever still could.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from halyard import __version__, unattended
from halyard.agents import registry as runtimes
from halyard.channels.stub import StubChannel
from halyard.channels.telegram import TelegramApi, TelegramChannel
from halyard.config import ChannelKind, Settings
from halyard.core import compaction as after_compaction
from halyard.core import credentials, last_said, trusted_runs
from halyard.core import tools as configured_tools
from halyard.core import writes as configured_writes
from halyard.core.approvals import ApprovalStore, Decision
from halyard.core.audit import (
    AuditAction,
    AuditLog,
    AuditRecord,
    JsonlAuditSink,
    SqliteAuditSink,
)
from halyard.core.config_file import ModelChoice, missing_files
from halyard.core.events import RiskLevel, Role
from halyard.core.gate import Gate
from halyard.core.left_questions import LeftQuestions
from halyard.core.policy import Policy
from halyard.core.questions import Asked, Choice, QuestionRequest, QuestionStore
from halyard.core.redaction import Redactor
from halyard.core.registry import SessionRegistry
from halyard.core.seats import configured
from halyard.core.service import (
    ApprovalService,
    BridgeDecision,
    MessageRelay,
    QuestionService,
)
from halyard.core.transcripts import TranscriptWatcher
from halyard.tasks.presence import Presence

logger = logging.getLogger(__name__)


def _tag_of(runtime: str) -> str | None:
    """The short name a runtime labels tasks with — `claude` — asked of the
    runtime here, where both sides are known, so `tasks` never imports one."""
    spec = runtimes.get(runtime)
    return (spec.tag or spec.name) if spec else None


def configured_projects() -> dict:
    """Each configured project by name, or nothing if the file cannot be read.

    Read defensively for the same reason `prompts:` is: a mistake in the part of
    the configuration a person edits often must not take the gate down with it.

    Projects without a `path:` are dropped — a project can be named and given
    seats before anybody decides where its code lives, and everything that uses
    this needs somewhere to look.
    """
    from halyard.core.config_file import projects as described

    try:
        found = {p.name: p for p in described() if p.path}
    except Exception:
        logger.warning("Could not read `projects:`", exc_info=True)
        return {}
    for project in found.values():
        for sentence in project.workflows.astray:
            logger.warning("%s: %s — check the step's agent", project.name, sentence)
    return found


class ApprovalRequestBody(BaseModel):
    """What the hook bridge posts.

    Deliberately close to a raw hook payload: the bridge's job is to be too
    simple to get anything wrong, so translation happens here rather than there.
    """

    model_config = ConfigDict(extra="ignore")

    session_id: str
    tool: str
    command: str
    agent_id: str = runtimes.DEFAULT
    tool_use_id: str | None = None
    cwd: str | None = None
    #: The session's project root, so a card can name the codebase a command
    #: came from rather than whatever one name the control plane was configured
    #: with. See `project_name` in core.
    project_dir: str | None = None
    role: Role | None = None
    #: The session's name in the desktop app, where there is no shell to set
    #: HALYARD_ROLE in. Matched against the configured seats.
    session_name: str | None = None
    reason: str | None = None
    #: What the agent says about its own call. Can raise the risk, never lower
    #: it — see `policy.py`.
    declared_risk: RiskLevel | None = None
    #: The destination of a file tool, matched against the `writes:` block to
    #: decide whether this one may go through without a card.
    file_path: str | None = None
    #: Every file a change touches, for a runtime whose one question can cover
    #: several — opencode's patch — each matched the same way. Relative ones
    #: are measured from `project_dir`.
    file_paths: list[str] | None = None
    #: What the runtime says it is asking, in its own words, and what that
    #: covers — sent by a bridge whose runtime asks about something other than
    #: the command itself. See `ApprovalRequest.asks`.
    asks: str | None = None
    patterns: list[str] | None = None
    #: The approval setting the agent's own chat is in (`permission_mode` in
    #: its hook payload), and the hook that asked. Recorded with the card.
    #: Not bounded here: a value refused by validation would be a denial, and
    #: these decide nothing. The service cuts them short.
    permission_mode: str | None = None
    hook_event: str | None = None
    #: Whether the chat this came from approves its own calls — the bridge's
    #: reading of it. See `ApprovalService` and `HALYARD_OVERRIDE_AGENT_APPROVALS`.
    agent_approves: bool = False
    #: The chat's own reviewer has just refused this call, and the bridge asks
    #: whether a person allows it anyway. Always a card. A yes lets the same
    #: call through once, told by `call_digest`: a digest of the whole call,
    #: so a retry that differs in anything that matters is not the one allowed.
    refused_by_agent: bool = False
    call_digest: str | None = None


class AnsweredBody(BaseModel):
    """A card's question, answered where the agent runs instead.

    Sent by a bridge whose runtime keeps its own prompt on the screen while a
    card is out — opencode — when somebody answers there first. `tool_use_id`
    is whatever the bridge sent the question under.
    """

    model_config = ConfigDict(extra="ignore")

    session_id: str
    tool_use_id: str
    decision: Decision
    agent_id: str = runtimes.DEFAULT


class AnsweredResponse(BaseModel):
    """Whether a card was still open for it: false when the phone answered
    first, or no card was ever sent."""

    closed: bool


class ApprovalResponse(BaseModel):
    """What the bridge turns into a hook decision.

    Three values, where an approval only ever has two. `defer` means no
    approval happened at all — the gate is paused, so Halyard steps aside and
    Claude Code decides on its own, exactly as if the hook were not installed.
    """

    decision: BridgeDecision
    reason: str
    request_id: str | None = None
    risk: RiskLevel | None = None


class QuestionOptionBody(BaseModel):
    """One option the agent offered, straight off the `AskUserQuestion` input."""

    model_config = ConfigDict(extra="ignore")

    label: str
    description: str | None = None


class QuestionItemBody(BaseModel):
    """One question of several asked in one `AskUserQuestion` call."""

    model_config = ConfigDict(extra="ignore")

    question: str
    options: list[QuestionOptionBody]
    header: str | None = None
    multi_select: bool = False


class QuestionRequestBody(BaseModel):
    """What the bridge posts when it sees an `AskUserQuestion`.

    One question in `question` and `options`, or several in `questions`, which
    are asked one after another and answered together in `answers`. The bridge
    sends a lone question the first way, so a control plane from before
    `questions` still answers it.
    """

    model_config = ConfigDict(extra="ignore")

    session_id: str
    question: str = ""
    options: list[QuestionOptionBody] = []
    questions: list[QuestionItemBody] = []
    header: str | None = None
    #: Several options may be picked. A control plane from before it ignores
    #: it and offers the question as single-choice.
    multi_select: bool = False
    agent_id: str = runtimes.DEFAULT
    tool_use_id: str | None = None
    cwd: str | None = None
    project_dir: str | None = None
    role: Role | None = None
    session_name: str | None = None


class QuestionResponse(BaseModel):
    """What the bridge fills into `updatedInput.answers`, or nothing.

    `answer` is null when nobody chose in time, the gate is paused, or delivery
    failed. The bridge reads that as "say nothing", and the terminal picker —
    which never went away — takes the choice. The opposite of the approval
    response, whose silence would be dangerous; here silence is the safe fallback.

    `answers` is the reply to `questions`: every answer keyed by its question's
    text, or null when any one of them was left unanswered.
    """

    answer: str | None = None
    answers: dict[str, str] | None = None


class MessageBody(BaseModel):
    """What the Stop-hook relay posts: whatever the agent just said."""

    model_config = ConfigDict(extra="ignore")

    session_id: str
    #: Left out only for a turn that `stopped` without a reply.
    text: str = ""
    #: Why the turn ended, in its runtime's word, when it ended without a reply
    #: — and what its runtime said went wrong, if anything.
    stopped: str = ""
    error: str = ""
    #: The turn ended with work of its own still running in the background,
    #: and goes on when that is done.
    still_working: bool = False
    agent_id: str = runtimes.DEFAULT
    cwd: str | None = None
    project_dir: str | None = None
    role: Role | None = None
    session_name: str | None = None

    @model_validator(mode="after")
    def _says_something(self) -> MessageBody:
        if "text" not in self.model_fields_set and not self.stopped:
            raise ValueError("a message needs its text, or why the turn stopped without one")
        return self


class CompactionBody(BaseModel):
    """What the `SessionStart` bridge asks after a compaction."""

    model_config = ConfigDict(extra="ignore")

    session_id: str
    agent_id: str = runtimes.DEFAULT
    session_name: str | None = None
    #: `before` starts the record while the summary is being made; `after`
    #: collects it. Anything else is treated as `after`, which only ever reads.
    when: str = "after"


class CompactionResponse(BaseModel):
    """The orientation to fold back into the session, or nothing.

    Empty is the ordinary answer: a seat with no `after_compaction:` file, or a
    session that resolves to no seat at all. The bridge prints nothing then, and
    the session carries on exactly as the compaction left it.
    """

    context: str | None = None


class MessageResponse(BaseModel):
    #: Whether the channel accepted it. The relay does not act on this — it is
    #: here so a failure is visible to anything that does look.
    delivered: bool


class OwnBody(BaseModel):
    """A turn Halyard started for itself outside this process — `halyard
    inspect repeat` — saying which session it runs in, before it begins."""

    model_config = ConfigDict(extra="ignore")

    session_id: str
    #: What the turn is, as its cards say it: `proof · repeat`.
    label: str


class OwnResponse(BaseModel):
    marked: bool


class OutboxTakeBody(BaseModel):
    """A runtime-managed helper polling for one pending human-initiated message."""

    model_config = ConfigDict(extra="ignore")

    agent_id: str
    wait_seconds: float = 20.0


class OutboxTakeResponse(BaseModel):
    """One pending message to deliver, or empty when nothing arrived in time."""

    delivery_id: str | None = None
    session_id: str | None = None
    text: str | None = None
    #: The model chosen from the phone; None keeps the conversation's own.
    model: str | None = None


class OutboxDoneBody(BaseModel):
    """The single-attempt delivery outcome reported by a runtime helper."""

    model_config = ConfigDict(extra="ignore")

    agent_id: str
    delivery_id: str
    ok: bool
    error: str | None = None


class OutboxDoneResponse(BaseModel):
    acknowledged: bool


class TurnStepBody(BaseModel):
    """A turn about to call its model, from a runtime that can only be stopped
    there."""

    model_config = ConfigDict(extra="ignore")

    agent_id: str
    session_id: str
    #: The turn's first call.
    first: bool = False
    #: A subagent's call, in the conversation it works for.
    subagent: bool = False


class TurnStepResponse(BaseModel):
    stop: bool = False


class HealthResponse(BaseModel):
    status: str = "ok"
    channel: str
    project: str
    open_approvals: int
    #: What stopping it now would cut short, a line for each — a workflow run
    #: that is going, a command, a turn. `halyard service restart` asks first.
    working: list[str] = Field(default_factory=list)
    #: False when this control plane cannot send messages into a session —
    #: it has no claude CLI, which is what a container looks like.
    can_send_messages: bool = False
    #: Which runtime each seat is, so a Codex seat is visible from outside.
    seats: dict[str, str] = Field(default_factory=dict)
    #: Live helper connection state for runtimes that deliver through the
    #: local outbox, keyed by runtime name.
    outbox_connected: dict[str, bool] = Field(default_factory=dict)
    #: True while approvals are not being relayed — Halyard has stepped aside
    #: and Claude Code is deciding on its own. Visible from outside for the same
    #: reason as the field below.
    paused: bool = False
    #: True when the configured channel answers by itself. Surfaced so it is
    #: possible to notice from outside that nobody is actually being asked.
    decides_without_a_human: bool = Field(default=False)


class CommandSeen(BaseModel):
    """A project's command as it runs, or as it ended."""

    project: str
    command: str
    line: str
    seconds: float
    #: How long it may run before it is stopped.
    limit: float
    #: How long since it last printed anything.
    quiet: float
    #: `passed`, `failed` or `not run`; None while it is running.
    ended: str | None = None
    output: list[str] = Field(default_factory=list)


class WorkingResponse(BaseModel):
    """What this Halyard is in the middle of, for `halyard monitor`."""

    working: list[str] = Field(default_factory=list)
    commands: list[CommandSeen] = Field(default_factory=list)


def _build_channel(
    settings: Settings,
    store: ApprovalStore,
    audit: AuditLog,
    gate: Gate,
    registry: SessionRegistry,
    runner,
    runners: dict | None = None,
    seats: list | None = None,
    question_store: QuestionStore | None = None,
):
    if settings.channel is ChannelKind.STUB_ALLOW:
        return StubChannel(store, Decision.ALLOW, question_store)
    if settings.channel is ChannelKind.STUB_DENY:
        return StubChannel(store, Decision.DENY, question_store)
    # Prompts are the one part of the configuration a person edits often, so a
    # mistake in them must not take the control plane down with it. Refusing to
    # start over the wording of a shortcut would lose the gate as well.
    from halyard.channels.telegram.adapter import reserved_names
    from halyard.core import prompts as configured_prompts

    try:
        prompts = configured_prompts.load(reserved=reserved_names())
    except ValueError as error:
        logger.warning("Ignoring the `prompts:` block: %s", error)
        prompts = dict(configured_prompts.DEFAULTS)

    # `Settings` has already refused to start if any of these are missing.
    return TelegramChannel(
        api=TelegramApi(settings.telegram_bot_token or ""),
        store=store,
        question_store=question_store,
        audit=audit,
        chat_id=settings.telegram_chat_id or "",
        authorized_user_ids=settings.telegram_authorized_user_ids,
        gate=gate,
        project=settings.project_name,
        navigator_chat_id=settings.telegram_navigator_chat_id,
        driver_chat_id=settings.telegram_driver_chat_id,
        registry=registry,
        runner=runner,
        runners=runners,
        seats=seats,
        prompts=prompts,
        menu=settings.telegram_menu,
        quiet_status=settings.telegram_quiet_status,
        # Where each project's code is, for `/commit`. Read here rather than in
        # the channel so a malformed `projects:` block cannot take the gate
        # down — the same reason `prompts:` is loaded defensively above.
        repositories=configured_projects(),
        forge_tokens=settings.forge_tokens,
        # What each runtime's own availability check needs, asked of each
        # runtime — so a seat that cannot be reached is told why from the phone,
        # truthfully, and nothing here has to know one runtime's settings.
        check_contexts={
            name: spec.check_context(settings) for name, spec in runtimes.discover().items()
        },
        session_names={
            role: name
            for name, role in (
                (settings.navigator_session, Role.NAVIGATOR),
                (settings.driver_session, Role.DRIVER),
            )
            if name
        },
        # Beside the database, for the same reason the credential note is: it
        # has to survive a restart and is not worth a schema.
        said_path=settings.db_path.parent / "last-said.json",
        database=settings.db_path,
        keep_inspections=settings.keep_inspections,
        inspection_model=ModelChoice(
            (settings.inspection_model or "").strip() or None,
            (settings.inspection_effort or "").strip().lower() or None,
        ),
        default_model=_default_model(settings),
        commit_model=_commit_model(settings),
    )


def _default_model(settings: Settings) -> ModelChoice:
    """`HALYARD_DEFAULT_MODEL` and `HALYARD_DEFAULT_EFFORT`: what Halyard's own
    one-shot turns run on when nothing more specific says."""
    return ModelChoice(
        (settings.default_model or "").strip() or None,
        (settings.default_effort or "").strip().lower() or None,
    )


def _commit_model(settings: Settings) -> ModelChoice:
    """Commit-specific model and effort, each inheriting the general default."""
    return ModelChoice(
        (settings.commit_model or "").strip() or None,
        (settings.commit_effort or "").strip().lower() or None,
    ).over(_default_model(settings))


def _compaction_model(settings: Settings) -> ModelChoice:
    """What the compaction record runs on: `HALYARD_COMPACTION_MODEL` when it
    is set, with its own effort when named, the default otherwise. What both leave
    unsaid is the recorder's own."""
    own = ModelChoice(
        (settings.compaction_model or "").strip() or None,
        (settings.compaction_effort or "").strip().lower() or None,
    )
    return own.over(_default_model(settings))


def create_app(settings: Settings, *, channel=None) -> FastAPI:
    """Assemble the control plane.

    `channel` is injectable so tests can supply a double without going near the
    environment.
    """
    store = ApprovalStore(ttl=timedelta(seconds=settings.approval_timeout_seconds))
    # A question waits as long as an approval does, and against the same clock:
    # the store answers before the bridge's HTTP call gives up, which is before
    # the hook times out. Past it the question is unanswered and the terminal
    # picker takes over.
    question_store = QuestionStore(ttl=timedelta(seconds=settings.approval_timeout_seconds))
    audit = AuditLog([JsonlAuditSink(settings.audit_log), SqliteAuditSink(settings.db_path)])
    registry = SessionRegistry()
    gate = Gate()
    # Names are matched case-insensitively, so they are folded once here
    # rather than on every request.
    seats = {
        name.strip().casefold(): role
        for name, role in (
            (settings.navigator_session, Role.NAVIGATOR),
            (settings.driver_session, Role.DRIVER),
        )
        if name
    }
    # One runner per runtime, built once and shared by whichever seats use it.
    # A seat is a name plus the thing that knows what the name means: the same
    # `alpha-engine-driver` is a Claude Code session or a Codex thread
    # depending on HALYARD_DRIVER_RUNTIME, and the two keep their sessions in
    # entirely different places.
    by_runtime = {name: spec.runner(settings) for name, spec in runtimes.discover().items()}
    configured_seats = configured()
    # What `/health` and anything else with one question in mind should ask.
    runner = by_runtime[runtimes.DEFAULT]
    resolved_channel = (
        channel
        if channel is not None
        else _build_channel(
            settings,
            store,
            audit,
            gate,
            registry,
            runner,
            by_runtime,
            configured_seats,
            question_store,
        )
    )
    relay = MessageRelay(
        redactor=Redactor(),
        registry=registry,
        audit=audit,
        channel=resolved_channel,
        project=settings.project_name,
        gate=gate,
        seats=seats,
    )
    # Paths a write may reach without anybody being asked. Empty unless the
    # configuration says otherwise, and a block that will not parse is refused
    # loudly rather than read as "nothing" — a grant somebody believes they have
    # written and that is silently absent is the worse of the two failures.
    try:
        allowed_writes = configured_writes.load()
    except ValueError as error:
        logger.error("Ignoring the `writes:` block, so every write will ask: %s", error)
        allowed_writes = ()
    if allowed_writes:
        logger.info(
            "Writes to %s go through without asking", ", ".join(repr(p) for p in allowed_writes)
        )

    try:
        allowed_tools = configured_tools.load()
    except ValueError as error:
        logger.error("Ignoring the `tools:` block, so every one of them will ask: %s", error)
        allowed_tools = ()
    if allowed_tools:
        logger.info("Tools %s run without asking", ", ".join(repr(p) for p in allowed_tools))

    # Each project's own commands, by where it is: its `runs:`, and what
    # `halyard rules` keeps for it, read on every question so an addition
    # applies without a restart. An entry that was refused asks, and is said
    # once here, loudly, rather than taking the gate down.
    runs_by_project: dict[str, tuple[str, ...]] = {}
    named: dict[str, str] = {}
    for found in configured_projects().values():
        for _, why in found.runs_refused:
            logger.error(
                "Project %s: ignoring a `runs:` entry, so it will ask: %s", found.name, why
            )
        if found.path is None:
            continue
        where = os.path.realpath(os.path.expanduser(str(found.path)))
        runs_by_project[where] = found.runs
        named[where] = found.name
        if found.runs:
            logger.info(
                "Project %s runs without asking: %s",
                found.name,
                ", ".join(repr(run) for run in found.runs),
            )

    def trusted(where: str) -> tuple[str, ...]:
        name = named.get(where)
        return trusted_runs.entries(settings.db_path, name).get(name, ()) if name else ()

    service = ApprovalService(
        store=store,
        policy=Policy(),
        redactor=Redactor(),
        audit=audit,
        registry=registry,
        channel=resolved_channel,
        project=settings.project_name,
        gate=gate,
        seats=seats,
        allowed_writes=allowed_writes,
        allowed_tools=allowed_tools,
        refuse_agent_commits=settings.refuse_agent_commits,
        override_agent_approvals=settings.override_agent_approvals,
        allow_risk_at_or_below=(
            RiskLevel(settings.allow_risk_at_or_below) if settings.allow_risk_at_or_below else None
        ),
        runs_by_project=runs_by_project,
        trusted_runs=trusted,
        questions_wait=frozenset(
            name for name, spec in runtimes.discover().items() if spec.question_waits
        ),
    )
    questions = QuestionService(
        store=question_store,
        audit=audit,
        registry=registry,
        channel=resolved_channel,
        project=settings.project_name,
        gate=gate,
        seats=seats,
    )

    # Notices a turn that died where no hook fires — an API error mid-turn does
    # not fire `Stop`, so the reply relay never runs. Entirely off the approval
    # path: fed session paths as a side effect of requests it does not touch.
    async def deliver_answer(request: QuestionRequest, answer: str) -> bool:
        """Hand an answer from the phone to the runtime whose question it was."""
        answering = getattr(by_runtime.get(request.agent_id), "answer_question", None)
        if answering is None or not request.tool_use_id:
            return False
        return await answering(request.session_id, request.tool_use_id, request.question, answer)

    left_questions = LeftQuestions(
        store=question_store,
        audit=audit,
        registry=registry,
        channel=resolved_channel,
        deliver=deliver_answer,
        project=settings.project_name,
        gate=gate,
    )
    watcher = TranscriptWatcher(channel=resolved_channel, gate=gate, questions=left_questions)
    # Writes the record a compaction is about to make unrecoverable, in a turn
    # of its own so the session it is about is never resumed or forked.
    known_projects = configured_projects()
    # Each seat's label on the task its branch is for — only in projects that
    # asked, and only with a token to write with. See `tasks.attribution`.
    labelled = {name: found for name, found in known_projects.items() if found.label_work}
    if labelled and settings.forge_tokens:
        from halyard.tasks.attribution import Attribution

        registry.listen(
            Attribution(tokens=settings.forge_tokens, projects=labelled, tag_of=_tag_of).seen
        )
        # Said once, because nothing else is until a label is written, and "is it
        # on in the process that is running" had no answer from outside it.
        logger.info("Labelling tasks in %s as agents work on them", ", ".join(sorted(labelled)))
    elif labelled:
        logger.warning(
            "labels: who_worked is on for %s, but there is no forge token to write labels "
            "with — HALYARD_GITHUB_TOKEN or HALYARD_GITLAB_TOKEN",
            ", ".join(sorted(labelled)),
        )
    # Which conversation was on which piece of work, and from when: what an
    # approval was for is found through it. See `tasks.presence`.
    if any(found.path is not None for found in known_projects.values()):
        registry.listen(Presence(database=settings.db_path, projects=known_projects).seen)
    # Prompt files live in the codebase they describe, so they are looked for
    # there rather than beside Halyard. See `compaction.in_project`.
    project_paths = {name: found.path for name, found in known_projects.items() if found.path}

    # Said at startup, because nothing said it before: a file named in the
    # configuration and not on disk produced a warning at the moment it was
    # needed, in a log nobody was reading, and a compaction that carried
    # nothing. One machine ran that way for weeks.
    for line in missing_files(list(known_projects.values())):
        logger.warning("%s", line)
    # A setting given a value it does not take is ignored rather than refused —
    # refused, the service never started and denied everything, and said so
    # nowhere anybody was looking. Said here at error level, and to the
    # navigator once the channel is up.
    for sentence in settings.ignored:
        logger.error("%s", sentence)

    recorder = after_compaction.Recorder(
        seats=configured_seats,
        projects=project_paths,
        runners=by_runtime,
        model=_compaction_model(settings).model,
        effort=_compaction_model(settings).effort,
        limit=settings.compaction_record_limit,
        channel=resolved_channel,
        gate=gate,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await audit.open()
        await resolved_channel.start()

        # How old the control plane's own credential is getting. Nothing
        # reports when a token expires — `claude auth status` answers with
        # eight fields and not one of them is a date — so this is an estimate
        # from when Halyard first saw it, and it says so in those words.
        #
        # Sent to the navigator rather than only logged: the failure it exists
        # to prevent happens while nobody is at the machine, and a warning in a
        # log is a warning for afterwards.
        aged = credentials.remember(
            settings.claude_oauth_token, settings.db_path.parent / "credential-seen.json"
        )
        if aged and aged.worth_saying(_now()):
            logger.warning("%s", aged.wording(_now()))
            with contextlib.suppress(Exception):
                await resolved_channel.send_message(
                    "halyard",
                    html.escape(aged.wording(_now()), quote=False),
                    Role.NAVIGATOR,
                    kind=last_said.HALYARD,
                )
        # The same for a setting that was ignored: the person who can fix it
        # is on the phone, not reading this machine's log. And for anything
        # the configuration asks Halyard to put, by itself, to a runtime that
        # refuses it — see `halyard.unattended`.
        from halyard import upkeep

        refused = unattended.refusals(settings, configured_projects().values(), upkeep.load_all())
        for sentence in refused:
            logger.warning("Refused: %s", sentence)
        for sentence in [*settings.ignored, *refused]:
            with contextlib.suppress(Exception):
                await resolved_channel.send_message(
                    "halyard",
                    f"⚠️ {html.escape(sentence, quote=False)}",
                    Role.NAVIGATOR,
                    kind=last_said.HALYARD,
                )
        # The watcher's own loop, alongside the channel's. A best-effort courier,
        # so a failure to start it is logged and shrugged off rather than kept
        # from serving.
        # Given the seats, so the sessions the configuration names are watched
        # from the start rather than from whenever one of them next calls in.
        watch_task = asyncio.create_task(watcher.run(configured_seats), name="transcript-watch")
        await audit.record(
            AuditRecord(
                action=AuditAction.CONTROL_PLANE_STARTED,
                recorded_at=_now(),
                actor="system",
                project=settings.project_name,
                detail={"channel": resolved_channel.name, "bind": settings.bind},
            )
        )
        try:
            yield
        finally:
            watch_task.cancel()
            # Order matters. Deny everything still open before the audit log
            # closes, so the denials are recorded — and so no bridge is left
            # waiting out its own timeout, past which the hook fails open.
            await store.shutdown()
            # Leave open questions unanswered so any bridge blocked on one is
            # told to fall back to the terminal rather than waiting out its
            # timeout. The fail-open twin of the denial above.
            await question_store.shutdown()
            # Unblock any helper long-polling an outbox or pending delivery.
            for runtime_runner in by_runtime.values():
                stop_runner = getattr(runtime_runner, "shutdown", None)
                if callable(stop_runner):
                    stop_runner()
            try:
                await audit.record(
                    AuditRecord(
                        action=AuditAction.CONTROL_PLANE_STOPPED,
                        recorded_at=_now(),
                        actor="system",
                        project=settings.project_name,
                    )
                )
            finally:
                await resolved_channel.stop()
                await audit.close()

    app = FastAPI(
        title="Halyard Fleet",
        description="A control plane for orchestrating coding agents remotely.",
        version=__version__,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.store = store
    app.state.audit = audit
    app.state.registry = registry
    app.state.channel = resolved_channel
    app.state.service = service
    app.state.questions = questions
    app.state.relay = relay
    app.state.watcher = watcher
    app.state.gate = gate
    app.state.runner = runner
    # Every runtime, by name. `runner` above is the Claude Code one, kept for
    # callers with a single question in mind; anything that has to reach a
    # particular runtime needs the whole set.
    app.state.runners = by_runtime

    @app.middleware("http")
    async def deny_on_unhandled_error(request: Request, call_next) -> Response:
        """Turn any escaped exception on the approval path into a denial.

        Middleware rather than `@app.exception_handler(Exception)`. That
        decorator hands the exception to Starlette's `ServerErrorMiddleware`,
        which sends the response and then **re-raises** so the server can log
        it. The bridge does still receive the body, but a fail-closed guarantee
        that depends on "the response was already written before the traceback
        propagated" is too subtle to rest a security property on. Catching here
        ends the exception instead of stepping around it.

        Scoped to the approval path. A `/health` request that blows up should
        say so with a 500 rather than answer with a decision about nothing.
        """
        try:
            return await call_next(request)
        except Exception:
            logger.exception("Unhandled error on %s", request.url.path)
            if not request.url.path.startswith("/v1/approvals"):
                return JSONResponse(status_code=500, content={"detail": "internal error"})
            return JSONResponse(
                status_code=200,
                content=ApprovalResponse(
                    decision=BridgeDecision.DENY,
                    reason=(
                        "Denied: the Halyard control plane hit an internal error and failed "
                        "closed. Nothing was approved."
                    ),
                ).model_dump(mode="json"),
            )

    @app.post("/v1/approvals", response_model=ApprovalResponse)
    async def request_approval(body: ApprovalRequestBody) -> ApprovalResponse:
        """Block until the request is decided, then answer.

        Held open for as long as the approval deadline allows. The bridge's own
        HTTP timeout sits above that, and the hook timeout above both.
        """
        # A side effect that touches nothing here decides: the watcher learns
        # where this active session's transcript is. `note` never raises.
        watcher.note(
            session_id=body.session_id,
            agent_id=body.agent_id,
            role=body.role,
            session_name=body.session_name,
        )
        outcome = await service.request(
            session_id=body.session_id,
            agent_id=body.agent_id,
            tool=body.tool,
            command=body.command,
            tool_use_id=body.tool_use_id,
            cwd=body.cwd,
            project_dir=body.project_dir,
            role=body.role,
            session_name=body.session_name,
            reason=body.reason,
            declared_risk=body.declared_risk,
            file_path=body.file_path,
            asks=body.asks,
            patterns=body.patterns,
            file_paths=body.file_paths,
            permission_mode=body.permission_mode,
            hook_event=body.hook_event,
            agent_approves=body.agent_approves,
            refused_by_agent=body.refused_by_agent,
            call_digest=body.call_digest,
        )
        return ApprovalResponse(
            decision=outcome.decision,
            reason=outcome.reason,
            request_id=outcome.request_id,
            risk=outcome.risk,
        )

    @app.post("/v1/approvals/answered", response_model=AnsweredResponse)
    async def answered_elsewhere(body: AnsweredBody) -> AnsweredResponse:
        """Close the card for a question answered at the desk. Decides nothing."""
        closed = await service.answered_elsewhere(
            session_id=body.session_id,
            agent_id=body.agent_id,
            tool_use_id=body.tool_use_id,
            decision=body.decision,
        )
        return AnsweredResponse(closed=closed)

    @app.post("/v1/questions", response_model=QuestionResponse)
    async def ask_question(body: QuestionRequestBody) -> QuestionResponse:
        """Block until a person chooses, then answer — or fall back to the desk.

        Held open for the same deadline as an approval, and above it sits the
        bridge's HTTP timeout. Unlike `/v1/approvals`, an empty answer is safe:
        it sends the choice back to the terminal picker rather than deciding it.
        """
        if body.questions:
            answers = await questions.ask_several(
                session_id=body.session_id,
                agent_id=body.agent_id,
                questions=[
                    Asked(
                        question=item.question,
                        options=[
                            Choice(label=o.label, description=o.description) for o in item.options
                        ],
                        header=item.header,
                        multi_select=item.multi_select,
                    )
                    for item in body.questions
                ],
                tool_use_id=body.tool_use_id,
                cwd=body.cwd,
                project_dir=body.project_dir,
                role=body.role,
                session_name=body.session_name,
            )
            return QuestionResponse(answers=answers)
        if not body.question:
            # Neither shape: nothing to put in front of anybody, so the desk keeps it.
            return QuestionResponse(answer=None)
        outcome = await questions.ask(
            session_id=body.session_id,
            agent_id=body.agent_id,
            question=body.question,
            options=[Choice(label=o.label, description=o.description) for o in body.options],
            header=body.header,
            tool_use_id=body.tool_use_id,
            cwd=body.cwd,
            project_dir=body.project_dir,
            role=body.role,
            session_name=body.session_name,
            multi_select=body.multi_select,
        )
        return QuestionResponse(answer=outcome.answer)

    @app.post("/v1/compaction", response_model=CompactionResponse)
    async def compaction_context(body: CompactionBody) -> CompactionResponse:
        """What to tell a session that has just been compacted.

        Answers immediately and never blocks: the session is waiting on this
        before it does anything. Nothing here decides anything, so every
        uncertainty answers with nothing rather than guessing.
        """
        if body.when == "before":
            # Held open while the record is written. The compaction waits for
            # it, which is the trade taken deliberately: a summary that starts a
            # minute later beats a record that arrives after the context it was
            # about is gone. Bounded in `Recorder`, and every failure there ends
            # in the compaction simply going ahead.
            await recorder.write(
                session_id=body.session_id,
                agent_id=body.agent_id,
                session_name=body.session_name,
            )
            return CompactionResponse()

        # What the seat says to read, and what this session knew before the
        # summary took it. Either may be missing; both missing means the bridge
        # prints nothing and the session carries on as compaction left it.
        standing = after_compaction.for_seat(
            configured_seats,
            agent_id=body.agent_id,
            session_name=body.session_name,
            session_id=body.session_id,
            projects=project_paths,
        )
        record = await recorder.take(
            body.session_id, agent_id=body.agent_id, session_name=body.session_name
        )
        parts = [
            part
            for part in (
                f"Record of this session before it was compacted:\n\n{record}" if record else None,
                standing,
            )
            if part
        ]
        return CompactionResponse(context="\n\n---\n\n".join(parts) or None)

    @app.post("/v1/messages", response_model=MessageResponse)
    async def relay_message(body: MessageBody) -> MessageResponse:
        """Push an agent's reply out to the channel.

        Answers immediately and never blocks — the agent's turn is waiting on
        this call, and a chat message is not worth stalling a session for. The
        opposite of `/v1/approvals`, which holds the caller until a human
        decides.
        """
        watcher.note(
            session_id=body.session_id,
            agent_id=body.agent_id,
            role=body.role,
            session_name=body.session_name,
        )
        # A runtime stopped at its next step ends the turn later than `/stop` was
        # answered, and its runner is told here that it did.
        ended = getattr(by_runtime.get(body.agent_id), "turn_ended", None)
        asked = callable(ended) and ended(body.session_id, still_working=body.still_working)
        delivered = await relay.relay(
            session_id=body.session_id,
            agent_id=body.agent_id,
            text=body.text,
            stopped=body.stopped,
            asked=asked,
            error=body.error,
            still_working=body.still_working,
            cwd=body.cwd,
            project_dir=body.project_dir,
            role=body.role,
            session_name=body.session_name,
        )
        return MessageResponse(delivered=delivered)

    @app.post("/v1/own", response_model=OwnResponse)
    async def mark_own(body: OwnBody) -> OwnResponse:
        """Mark a session as a turn of Halyard's own. Answers at once.

        What it changes is only what Halyard does with what it hears from that
        session: its reply stays out of the chat, it is seen working on no task,
        and its commands' cards say whose they are. The rules those commands
        meet are the same as anyone's.
        """
        registry.mark_own(body.session_id, body.label)
        return OwnResponse(marked=True)

    @app.post("/v1/outbox/take", response_model=OutboxTakeResponse)
    async def outbox_take(body: OutboxTakeBody) -> OutboxTakeResponse:
        """Long-poll for one pending human-initiated message for `agent_id`.

        Runtime-agnostic: delegates to whichever runner implements
        `take_outbox`, and refreshes that runner's helper liveness on each poll.
        """
        target = by_runtime.get(body.agent_id)
        take = getattr(target, "take_outbox", None)
        if not callable(take):
            return OutboxTakeResponse()
        wait = max(0.0, min(float(body.wait_seconds), 25.0))
        item = await take(wait_seconds=wait)
        if item is None:
            return OutboxTakeResponse()
        return OutboxTakeResponse(
            delivery_id=item.delivery_id,
            session_id=item.session_id,
            text=item.text,
            model=item.model,
        )

    @app.post("/v1/outbox/done", response_model=OutboxDoneResponse)
    async def outbox_done(body: OutboxDoneBody) -> OutboxDoneResponse:
        """Complete a pending outbox delivery with the helper's outcome."""
        target = by_runtime.get(body.agent_id)
        finish = getattr(target, "finish_outbox", None)
        if not callable(finish):
            return OutboxDoneResponse(acknowledged=False)
        acknowledged = finish(body.delivery_id, ok=body.ok, error=body.error)
        return OutboxDoneResponse(acknowledged=bool(acknowledged))

    @app.post("/v1/turns/step", response_model=TurnStepResponse)
    async def turn_step(body: TurnStepBody) -> TurnStepResponse:
        """Whether somebody asked for this turn to stop. Answers at once: the
        runtime calls its model when this returns."""
        step = getattr(by_runtime.get(body.agent_id), "step", None)
        if not callable(step):
            return TurnStepResponse()
        return TurnStepResponse(
            stop=step(body.session_id, first=body.first, subagent=body.subagent)
        )

    @app.get("/v1/working", response_model=WorkingResponse)
    async def what_is_going() -> WorkingResponse:
        working = getattr(resolved_channel, "working", None)
        seen = getattr(resolved_channel, "commands_seen", None)
        return WorkingResponse(
            working=await working() if callable(working) else [],
            commands=seen() if callable(seen) else [],
        )

    @app.get("/health", response_model=HealthResponse)
    async def health() -> HealthResponse:
        working = getattr(resolved_channel, "working", None)
        return HealthResponse(
            working=await working() if callable(working) else [],
            channel=resolved_channel.name,
            project=settings.project_name,
            open_approvals=len(await store.list_open()),
            paused=gate.paused,
            can_send_messages=runner.available,
            seats={seat.label: seat.runtime for seat in configured_seats},
            outbox_connected={
                name: bool(check())
                for name, runtime_runner in by_runtime.items()
                if callable(check := getattr(runtime_runner, "outbox_connected", None))
            },
            decides_without_a_human=settings.channel.decides_without_a_human,
        )

    return app


def _now() -> datetime:
    return datetime.now(UTC)
