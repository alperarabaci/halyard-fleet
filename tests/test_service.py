"""Tests for the end-to-end approval path.

Mostly about what happens when something breaks. The happy path is one test;
the rest are the ways this could quietly start approving things.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path

import pytest

from halyard.channels.stub import StubChannel
from halyard.core.approvals import ApprovalRequest, ApprovalStore, Decision, ResolutionReason
from halyard.core.audit import AuditAction, AuditLog, AuditRecord, JsonlAuditSink
from halyard.core.events import RiskLevel
from halyard.core.policy import Policy
from halyard.core.redaction import Redactor
from halyard.core.registry import SessionRegistry
from halyard.core.service import ApprovalService, BridgeDecision

SECRET = "hunter2SuperSecretValue"


class BrokenSink:
    """An audit sink that never accepts anything."""

    async def open(self) -> None: ...
    async def close(self) -> None: ...
    async def write(self, record: AuditRecord) -> None:
        raise OSError("disk full")


class ExplodingChannel:
    """A channel that cannot deliver."""

    name = "exploding"

    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    async def send_approval_request(self, request: ApprovalRequest) -> str:
        raise ConnectionError("telegram unreachable")

    async def send_message(
        self,
        session_id: str,
        text: str,
        role=None,
        *,
        agent_id=None,
        session_name=None,
        project=None,
    ) -> str: ...
    async def send_long_content(
        self,
        session_id: str,
        content: str,
        title: str,
        role=None,
        *,
        agent_id=None,
        session_name=None,
    ) -> str: ...


class SilentChannel:
    """A channel that accepts the request and then never answers."""

    name = "silent"
    last_request: ApprovalRequest | None = None

    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    async def send_approval_request(self, request: ApprovalRequest) -> str:
        self.last_request = request
        return "sent"

    async def send_message(
        self,
        session_id: str,
        text: str,
        role=None,
        *,
        agent_id=None,
        session_name=None,
        project=None,
    ) -> str: ...
    async def send_long_content(
        self,
        session_id: str,
        content: str,
        title: str,
        role=None,
        *,
        agent_id=None,
        session_name=None,
    ) -> str: ...


def build_service(
    tmp_path: Path,
    *,
    channel=None,
    store: ApprovalStore | None = None,
    audit: AuditLog | None = None,
    ttl: timedelta = timedelta(minutes=5),
    gate: Gate | None = None,
    refuse_agent_commits: bool = False,
    allow_risk_at_or_below=None,
    runs_by_project=None,
    trusted_runs=None,
    questions_wait: frozenset[str] = frozenset(),
    override_agent_approvals: bool = False,
) -> tuple[ApprovalService, ApprovalStore, JsonlAuditSink]:
    store = store or ApprovalStore(ttl=ttl)
    sink = JsonlAuditSink(tmp_path / "audit.jsonl")
    audit = audit or AuditLog([sink])
    service = ApprovalService(
        store=store,
        policy=Policy(),
        redactor=Redactor(),
        audit=audit,
        registry=SessionRegistry(),
        channel=channel if channel is not None else StubChannel(store, Decision.ALLOW),
        project="alpha-engine",
        **({"gate": gate} if gate is not None else {}),
        refuse_agent_commits=refuse_agent_commits,
        allow_risk_at_or_below=allow_risk_at_or_below,
        runs_by_project=runs_by_project,
        trusted_runs=trusted_runs,
        questions_wait=questions_wait,
        override_agent_approvals=override_agent_approvals,
    )
    return service, store, sink


async def ask(service: ApprovalService, command: str = "git status", **kwargs):
    defaults = {"session_id": "session-1", "agent_id": "claude-code", "tool": "Bash"}
    return await service.request(command=command, **{**defaults, **kwargs})


# --- the path works ---------------------------------------------------------


async def test_an_approved_request_comes_back_allowed(tmp_path: Path) -> None:
    service, _, sink = build_service(tmp_path)
    await sink.open()

    outcome = await ask(service, "git status")

    assert outcome.allowed
    assert outcome.request_id is not None
    assert outcome.risk is RiskLevel.LOW
    assert [r.action for r in await sink.read_all()] == [
        AuditAction.APPROVAL_REQUESTED,
        AuditAction.APPROVAL_RESOLVED,
    ]


async def test_a_card_keeps_the_chat_s_own_setting_and_the_hook_that_asked(
    tmp_path: Path,
) -> None:
    """Counted later against Halyard's own: which cards the chat's setting
    would have asked for anyway. Absent when the bridge did not say."""
    service, _, sink = build_service(tmp_path)
    await sink.open()

    await ask(service, "git status", permission_mode="default", hook_event="PermissionRequest")
    await ask(service, "git log", tool_use_id="toolu_2")
    first, second = [
        r.detail for r in await sink.read_all() if r.action is AuditAction.APPROVAL_REQUESTED
    ]

    assert first["permission_mode"] == "default"
    assert first["hook_event"] == "PermissionRequest"
    assert "permission_mode" not in second
    assert "hook_event" not in second


async def test_a_turn_of_halyard_s_own_is_asked_like_anyone_and_seen_working_nowhere(
    tmp_path: Path,
) -> None:
    """Its commands meet the same rules and the same card. It is only never
    taken for a seat: seen, an opencode one put its runtime's label on a task."""
    service, _, sink = build_service(tmp_path)
    await sink.open()
    service._registry.mark_own("ses_own1", "proof · repeat")

    outcome = await ask(service, "git status", session_id="ses_own1", agent_id="opencode")

    assert outcome.allowed
    assert [r.action for r in await sink.read_all()] == [
        AuditAction.APPROVAL_REQUESTED,
        AuditAction.APPROVAL_RESOLVED,
    ]
    assert await service._registry.get("ses_own1") is None


async def test_a_refused_request_comes_back_denied(tmp_path: Path) -> None:
    store = ApprovalStore()
    service, _, sink = build_service(
        tmp_path, store=store, channel=StubChannel(store, Decision.DENY)
    )
    await sink.open()

    outcome = await ask(service, "rm -rf build")

    assert not outcome.allowed
    assert outcome.risk is RiskLevel.HIGH


async def test_the_command_is_classified_before_anyone_sees_it(tmp_path: Path) -> None:
    channel = SilentChannel()
    service, _, sink = build_service(tmp_path, channel=channel, ttl=timedelta(milliseconds=50))
    await sink.open()

    await ask(service, "docker compose down postgres")

    assert channel.last_request is not None
    assert channel.last_request.risk is RiskLevel.HIGH


async def test_secrets_are_masked_before_the_channel_or_the_log_see_them(
    tmp_path: Path,
) -> None:
    channel = SilentChannel()
    service, _, sink = build_service(tmp_path, channel=channel, ttl=timedelta(milliseconds=50))
    await sink.open()

    await ask(service, f"psql postgres://alper:{SECRET}@db/alpha")

    assert channel.last_request is not None
    assert SECRET not in channel.last_request.command_full
    assert SECRET not in channel.last_request.command_summary
    assert all(SECRET not in str(r.detail) for r in await sink.read_all())


async def test_the_request_is_recorded_before_it_is_delivered(tmp_path: Path) -> None:
    sink = JsonlAuditSink(tmp_path / "audit.jsonl")
    await sink.open()
    seen: list[int] = []

    class CheckingChannel(SilentChannel):
        async def send_approval_request(self, request: ApprovalRequest) -> str:
            seen.append(len(await sink.read_all()))
            return await super().send_approval_request(request)

    store = ApprovalStore(ttl=timedelta(milliseconds=50))
    service = ApprovalService(
        store=store,
        policy=Policy(),
        redactor=Redactor(),
        audit=AuditLog([sink]),
        registry=SessionRegistry(),
        channel=CheckingChannel(),
        project="alpha-engine",
    )

    await ask(service, "git status")

    # An approval that reached a human before it reached the log is one that
    # could be acted on with no record that it was ever asked.
    assert seen == [1]


# --- the path breaks --------------------------------------------------------


async def test_nobody_answering_denies(tmp_path: Path) -> None:
    service, _, sink = build_service(
        tmp_path, channel=SilentChannel(), ttl=timedelta(milliseconds=50)
    )
    await sink.open()

    outcome = await ask(service)

    assert not outcome.allowed
    assert "expired" in outcome.reason.lower()


class HangingChannel(SilentChannel):
    """Never answers, and takes as long as a test likes to close a card."""

    def __init__(self) -> None:
        self.release = asyncio.Event()

    async def approval_ended(self, request, resolution) -> None:
        await self.release.wait()


class EndingChannel(SilentChannel):
    """Never answers, and hears how each request ended."""

    def __init__(self, *, breaks: bool = False) -> None:
        self.ended: list[tuple[str, ResolutionReason]] = []
        self._breaks = breaks

    async def approval_ended(self, request, resolution) -> None:
        if self._breaks:
            raise ConnectionError("telegram unreachable")
        self.ended.append((request.request_id, resolution.reason))


async def test_the_channel_hears_that_a_request_nobody_answered_is_over(tmp_path: Path) -> None:
    """So its card can say so. Nothing else reaches it: no button was pressed,
    and a card nobody tells goes on asking a question that is over."""
    channel = EndingChannel()
    service, _, sink = build_service(tmp_path, channel=channel, ttl=timedelta(milliseconds=50))
    await sink.open()

    await ask(service)
    await asyncio.gather(*service._closing)

    assert channel.ended == [(channel.last_request.request_id, ResolutionReason.TIMEOUT)]


async def test_a_channel_that_cannot_close_its_card_changes_no_answer(tmp_path: Path) -> None:
    service, _, sink = build_service(
        tmp_path, channel=EndingChannel(breaks=True), ttl=timedelta(milliseconds=50)
    )
    await sink.open()

    outcome = await ask(service)
    await asyncio.gather(*service._closing)

    assert not outcome.allowed
    assert "expired" in outcome.reason.lower()


async def test_the_answer_does_not_wait_for_the_card_to_close(tmp_path: Path) -> None:
    """A denial is the bridge's to have at once; an edit hanging on Telegram
    is closed beside it."""
    channel = HangingChannel()
    service, _, sink = build_service(tmp_path, channel=channel, ttl=timedelta(milliseconds=50))
    await sink.open()

    outcome = await asyncio.wait_for(ask(service), timeout=2)

    assert not outcome.allowed
    assert len(service._closing) == 1, "still closing"
    channel.release.set()
    await asyncio.gather(*service._closing)


async def test_an_undeliverable_request_denies(tmp_path: Path) -> None:
    service, store, sink = build_service(tmp_path, channel=ExplodingChannel())
    await sink.open()

    outcome = await ask(service)

    assert not outcome.allowed
    assert "deliver" in outcome.reason.lower()
    # And it is closed out, not left open to be answered by somebody later.
    assert await store.list_open() == []


async def test_a_delivery_failure_names_the_channel_and_error_without_secrets(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    class LeakingChannel(ExplodingChannel):
        name = "telegram"

        async def send_approval_request(self, request: ApprovalRequest) -> str:
            raise ConnectionError(f"failed to connect to https://example.org/bot/{SECRET}")

    service, store, sink = build_service(tmp_path, channel=LeakingChannel())
    await sink.open()

    outcome = await ask(service)
    errors = [
        record for record in await sink.read_all() if record.action is AuditAction.BRIDGE_ERROR
    ]

    assert outcome.decision is BridgeDecision.DENY
    assert "telegram (ConnectionError)" in outcome.reason
    assert "delivery could not be confirmed" in outcome.reason
    assert "Request approval again" in outcome.reason
    assert len(errors) == 1
    assert errors[0].request_id == outcome.request_id
    assert "telegram (ConnectionError)" in errors[0].detail["message"]
    for exposed in (outcome.reason, str(errors[0].detail), caplog.text):
        assert SECRET not in exposed
        assert "https://" not in exposed
        assert "nobody saw it" not in exposed
    assert await store.list_open() == []


async def test_delivery_is_cancelled_when_the_approval_deadline_passes(tmp_path: Path) -> None:
    cancelled = asyncio.Event()

    class HangingChannel(SilentChannel):
        async def send_approval_request(self, request: ApprovalRequest) -> str:
            self.last_request = request
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                raise

    channel = HangingChannel()
    service, store, sink = build_service(tmp_path, channel=channel, ttl=timedelta(milliseconds=50))
    await sink.open()

    outcome = await asyncio.wait_for(ask(service), timeout=1)

    assert cancelled.is_set()
    assert outcome.decision is BridgeDecision.DENY
    assert "silent (TimeoutError)" in outcome.reason
    assert channel.last_request is not None
    assert channel.last_request.request_id == outcome.request_id
    assert channel.last_request.expires_at - channel.last_request.created_at == store.ttl
    assert await store.list_open() == []
    errors = [
        record for record in await sink.read_all() if record.action is AuditAction.BRIDGE_ERROR
    ]
    assert len(errors) == 1
    assert "silent (TimeoutError)" in errors[0].detail["message"]


async def test_cancelling_delivery_still_cancels_the_call(tmp_path: Path) -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()

    class HangingChannel(SilentChannel):
        async def send_approval_request(self, request: ApprovalRequest) -> str:
            started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                raise

    service, store, sink = build_service(tmp_path, channel=HangingChannel())
    await sink.open()

    asking = asyncio.create_task(ask(service))
    await asyncio.wait_for(started.wait(), timeout=1)
    asking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asking

    assert cancelled.is_set()
    assert not any(record.action is AuditAction.BRIDGE_ERROR for record in await sink.read_all())
    await store.shutdown()


async def test_an_unwritable_audit_log_denies(tmp_path: Path) -> None:
    service, _, _ = build_service(tmp_path, audit=AuditLog([BrokenSink()]))

    outcome = await ask(service, "git status")

    # A decision nobody can account for afterwards is not one to act on.
    assert not outcome.allowed
    assert "audit" in outcome.reason.lower()


async def test_an_approval_that_cannot_be_recorded_is_not_honoured(tmp_path: Path) -> None:
    """The audit log works for the request and fails for the decision."""
    sink = JsonlAuditSink(tmp_path / "audit.jsonl")
    await sink.open()

    class FailsOnResolution:
        async def open(self) -> None: ...
        async def close(self) -> None: ...

        async def write(self, record: AuditRecord) -> None:
            if record.action is AuditAction.APPROVAL_RESOLVED:
                raise OSError("disk full")
            await sink.write(record)

    store = ApprovalStore()
    service = ApprovalService(
        store=store,
        policy=Policy(),
        redactor=Redactor(),
        audit=AuditLog([FailsOnResolution()]),
        registry=SessionRegistry(),
        channel=StubChannel(store, Decision.ALLOW),
        project="alpha-engine",
    )

    outcome = await ask(service, "git status")

    # An unrecorded denial is still a denial and stands. An unrecorded approval
    # is a command about to run with no trace of who agreed to it.
    assert not outcome.allowed
    assert "audit" in outcome.reason.lower()


async def test_an_unexpected_failure_denies_instead_of_raising(tmp_path: Path) -> None:
    class ExplodingPolicy(Policy):
        def classify(self, command: str, *, declared=None):
            raise RuntimeError("something nobody predicted")

    service, _, sink = build_service(tmp_path)
    service._policy = ExplodingPolicy()
    await sink.open()

    outcome = await ask(service)

    # request() must never raise. An exception escaping it becomes a 500, and a
    # hook that gets a 500 without a decision runs the command.
    assert not outcome.allowed
    assert "internal error" in outcome.reason.lower()


# --- naming the project a request came from -----------------------------------


@pytest.mark.parametrize(
    ("project_dir", "cwd", "expected"),
    [
        ("/Users/j/dev/agent-platform", "/Users/j/dev/agent-platform/sub", "agent-platform"),
        (None, "/Users/j/dev/agent-platform", "agent-platform"),
        ("/Users/j/dev/halyard-fleet/", None, "halyard-fleet"),
        # Nothing to go on, so the configured name is all that is left.
        (None, None, "configured-name"),
        ("", "", "configured-name"),
    ],
)
def test_the_project_is_named_from_the_path_it_came_from(
    project_dir: str | None, cwd: str | None, expected: str
) -> None:
    from halyard.core.service import project_name

    # CLAUDE_PROJECT_NAME is one value in one control plane. Gate a second
    # repository and its approvals would arrive wearing the first one's name —
    # found in real use, with a command from agent-platform arriving as
    # alpha-engine.
    assert project_name(project_dir, cwd, "configured-name") == expected


async def test_an_approval_card_names_the_calling_project(tmp_path: Path) -> None:
    channel = SilentChannel()
    service, _, sink = build_service(tmp_path, channel=channel, ttl=timedelta(milliseconds=50))
    await sink.open()

    await ask(service, "ls", project_dir="/Users/j/dev/agent-platform")

    assert channel.last_request is not None
    # The service was configured with "alpha-engine".
    assert channel.last_request.project == "agent-platform"


async def test_a_request_without_a_project_dir_keeps_the_configured_name(
    tmp_path: Path,
) -> None:
    channel = SilentChannel()
    service, _, sink = build_service(tmp_path, channel=channel, ttl=timedelta(milliseconds=50))
    await sink.open()

    await ask(service, "ls")

    assert channel.last_request is not None
    assert channel.last_request.project == "alpha-engine"


# --- questions: the fail-open twin of the approval path ----------------------

import json  # noqa: E402

from halyard.core.gate import Gate  # noqa: E402
from halyard.core.questions import Asked, Choice, QuestionStore  # noqa: E402
from halyard.core.service import QuestionService  # noqa: E402


class QuestionChannel:
    """Captures the question and lets a test answer it out of band."""

    name = "questions"

    def __init__(self, store: QuestionStore) -> None:
        self._store = store
        self.last = None

    async def start(self) -> None: ...
    async def stop(self) -> None: ...

    async def send_question(self, request) -> str:
        self.last = request
        return "sent"


class ExplodingQuestionChannel:
    name = "boom"

    async def start(self) -> None: ...
    async def stop(self) -> None: ...

    async def send_question(self, request) -> str:
        raise ConnectionError("telegram unreachable")


def build_questions(tmp_path: Path, *, channel, gate=None, store=None):
    store = store or QuestionStore(ttl=timedelta(minutes=5))
    sink = JsonlAuditSink(tmp_path / "audit.jsonl")
    audit = AuditLog([sink])
    service = QuestionService(
        store=store,
        audit=audit,
        registry=SessionRegistry(),
        channel=channel,
        project="alpha-engine",
        gate=gate or Gate(),
    )
    return service, store, sink


async def ask_question(service: QuestionService, **kwargs):
    defaults = {
        "session_id": "session-1",
        "agent_id": "claude-code",
        "question": "Which color?",
        "options": [Choice(label="Red"), Choice(label="Blue")],
    }
    return await service.ask(**{**defaults, **kwargs})


async def test_a_chosen_answer_comes_back(tmp_path: Path) -> None:
    store = QuestionStore(ttl=timedelta(minutes=5))
    channel = QuestionChannel(store)
    service, store, sink = build_questions(tmp_path, channel=channel, store=store)
    await sink.open()

    async def answer_it() -> None:
        while channel.last is None:
            await asyncio.sleep(0)
        await store.answer(channel.last.request_id, nonce=channel.last.nonce, answer="Red")

    task = asyncio.create_task(answer_it())
    outcome = await ask_question(service)
    await task

    assert outcome.answer == "Red"
    actions = [r.action for r in await sink.read_all()]
    assert AuditAction.QUESTION_ASKED in actions
    assert AuditAction.QUESTION_ANSWERED in actions


async def test_a_paused_gate_leaves_the_question_to_the_terminal(tmp_path: Path) -> None:
    gate = Gate()
    await gate.pause("tester")
    store = QuestionStore(ttl=timedelta(minutes=5))
    channel = QuestionChannel(store)
    service, _, sink = build_questions(tmp_path, channel=channel, gate=gate, store=store)
    await sink.open()

    outcome = await ask_question(service)

    # Pausing means the phone is off; the choice belongs at the desk.
    assert outcome.answer is None
    assert channel.last is None


async def test_a_channel_that_cannot_deliver_falls_back_to_the_terminal(tmp_path: Path) -> None:
    service, _, sink = build_questions(tmp_path, channel=ExplodingQuestionChannel())
    await sink.open()

    outcome = await ask_question(service)

    # The approval twin denies here. A question is not dangerous to leave to the
    # desk, so it says nothing instead.
    assert outcome.answer is None


class EndingQuestionChannel(QuestionChannel):
    """Captures the question, and hears how it ended."""

    def __init__(self, store: QuestionStore) -> None:
        super().__init__(store)
        self.ended: list[ResolutionReason] = []

    async def question_ended(self, request, resolution) -> None:
        self.ended.append(resolution.reason)


async def test_the_channel_hears_that_a_question_nobody_answered_is_over(tmp_path: Path) -> None:
    store = QuestionStore(ttl=timedelta(seconds=0))
    channel = EndingQuestionChannel(store)
    service, _, sink = build_questions(tmp_path, channel=channel, store=store)
    await sink.open()

    await ask_question(service)
    await asyncio.gather(*service._closing)

    assert channel.ended == [ResolutionReason.TIMEOUT]


async def test_a_question_nobody_answers_comes_back_empty(tmp_path: Path) -> None:
    store = QuestionStore(ttl=timedelta(seconds=0))
    channel = QuestionChannel(store)
    service, _, sink = build_questions(tmp_path, channel=channel, store=store)
    await sink.open()

    outcome = await ask_question(service)

    assert outcome.answer is None


class TurnTakingChannel(QuestionChannel):
    """Answers each question as it arrives, from a script; None leaves one be."""

    def __init__(self, store: QuestionStore, answers: list[str | None]) -> None:
        super().__init__(store)
        self.sent: list = []
        self.open_when_sent: list[int] = []
        self._answers = list(answers)
        self._answering: list[asyncio.Task] = []

    async def send_question(self, request) -> str:
        self.sent.append(request)
        self.open_when_sent.append(len(await self._store.list_open()))
        answer = self._answers.pop(0)
        if answer is not None:
            self._answering.append(
                asyncio.create_task(
                    self._store.answer(request.request_id, nonce=request.nonce, answer=answer)
                )
            )
        return "sent"


TWO_QUESTIONS = [
    Asked("Which colour?", [Choice(label="Red"), Choice(label="Blue")], header="Colour"),
    Asked(
        "Which days?",
        [Choice(label="Mon"), Choice(label="Wed"), Choice(label="Fri")],
        header="Days",
        multi_select=True,
    ),
]


async def ask_both(service: QuestionService, questions=TWO_QUESTIONS):
    return await service.ask_several(
        session_id="session-1",
        agent_id="claude-code",
        questions=questions,
        tool_use_id="toolu_ask",
    )


class TellingChannel(TurnTakingChannel):
    """Also hears what was left at the desk without a card."""

    def __init__(self, store: QuestionStore, answers: list[str | None]) -> None:
        super().__init__(store, answers)
        self.told: list[dict] = []

    async def question_left_at_desk(self, **said) -> None:
        self.told.append(said)


class BrokenStore(QuestionStore):
    async def create(self, **kwargs):
        raise RuntimeError("store broke")


async def test_several_questions_go_out_in_turn_and_come_back_together(tmp_path: Path) -> None:
    store = QuestionStore(ttl=timedelta(minutes=5))
    channel = TurnTakingChannel(store, ["Blue", "Mon, Fri"])
    service, _, sink = build_questions(tmp_path, channel=channel, store=store)
    await sink.open()

    answers = await ask_both(service)

    # Keyed by each question's text.
    assert answers == {"Which colour?": "Blue", "Which days?": "Mon, Fri"}
    assert [(r.part, r.parts) for r in channel.sent] == [(1, 2), (2, 2)]
    # Each card knows whether it takes one pick or several.
    assert [r.multi_select for r in channel.sent] == [False, True]
    # The second went out only once the first was answered: one open at a time.
    assert channel.open_when_sent == [1, 1]
    # One deadline for the call, since the bridge waits on all of it at once.
    assert channel.sent[0].expires_at == channel.sent[1].expires_at


async def test_a_later_question_left_unanswered_sends_the_whole_call_to_the_desk(
    tmp_path: Path,
) -> None:
    store = QuestionStore(ttl=timedelta(milliseconds=200))
    channel = TurnTakingChannel(store, ["Blue", None])
    service, _, sink = build_questions(tmp_path, channel=channel, store=store)
    await sink.open()

    answers = await ask_both(service)

    # Not half of them: the desk picker asks everything again.
    assert answers is None
    assert len(channel.sent) == 2


async def test_a_first_question_left_unanswered_asks_nothing_more(tmp_path: Path) -> None:
    store = QuestionStore(ttl=timedelta(seconds=0))
    channel = TurnTakingChannel(store, [None, "Small"])
    service, _, sink = build_questions(tmp_path, channel=channel, store=store)
    await sink.open()

    answers = await ask_both(service)

    assert answers is None
    assert len(channel.sent) == 1


async def test_questions_with_the_same_text_are_said_on_the_phone_and_left_at_the_desk(
    tmp_path: Path,
) -> None:
    store = QuestionStore(ttl=timedelta(minutes=5))
    channel = TellingChannel(store, ["Blue", "Red"])
    service, _, sink = build_questions(tmp_path, channel=channel, store=store)
    await sink.open()
    twins = [TWO_QUESTIONS[0], TWO_QUESTIONS[0]]

    answers = await ask_both(service, twins)

    # One answer would do for both, so no card: the phone is told instead.
    assert answers is None
    assert channel.sent == []
    [told] = channel.told
    assert told["questions"] == ["Which colour?", "Which colour?"]
    assert told["project"] == "alpha-engine"
    assert "same text" in told["why"]


async def test_a_question_that_breaks_here_is_said_on_the_phone(tmp_path: Path) -> None:
    store = BrokenStore(ttl=timedelta(minutes=5))
    channel = TellingChannel(store, [])
    service, _, sink = build_questions(tmp_path, channel=channel, store=store)
    await sink.open()

    several = await ask_both(service)
    one = await ask_question(service)

    assert several is None
    assert one.answer is None
    assert [told["questions"] for told in channel.told] == [
        ["Which colour?", "Which days?"],
        ["Which color?"],
    ]


async def test_a_question_nobody_answered_in_time_is_not_said_twice(tmp_path: Path) -> None:
    """Its card says it went back to the desk; that is enough."""
    store = QuestionStore(ttl=timedelta(seconds=0))
    channel = TellingChannel(store, [None])
    service, _, sink = build_questions(tmp_path, channel=channel, store=store)
    await sink.open()

    assert await ask_both(service) is None
    assert channel.told == []


# --- the one grant: writes to a configured path ------------------------------


def build_with_writes(tmp_path: Path, patterns: tuple[str, ...], *, channel=None):
    """A service that would otherwise deny everything, so a grant is visible."""
    store = ApprovalStore(ttl=timedelta(minutes=5))
    sink = JsonlAuditSink(tmp_path / "audit.jsonl")
    service = ApprovalService(
        store=store,
        policy=Policy(),
        redactor=Redactor(),
        audit=AuditLog([sink]),
        registry=SessionRegistry(),
        channel=channel if channel is not None else StubChannel(store, Decision.DENY),
        project="alpha-engine",
        allowed_writes=patterns,
    )
    return service, sink


async def test_a_write_to_a_configured_path_is_allowed_without_a_card(tmp_path: Path) -> None:
    """The channel here denies everything, so an allow can only have come from
    the configuration rather than from anybody being asked."""
    project = tmp_path / "repo"
    (project / "NOTES").mkdir(parents=True)
    service, sink = build_with_writes(tmp_path, ("NOTES/**",))
    await sink.open()

    outcome = await service.request(
        session_id="s1",
        agent_id="claude-code",
        tool="Write",
        command="Write NOTES/p2.md",
        project_dir=str(project),
        file_path=str(project / "NOTES" / "p2.md"),
    )

    assert outcome.allowed
    assert "NOTES/**" in outcome.reason


async def test_the_grant_is_written_down_with_the_pattern(tmp_path: Path) -> None:
    """ "Why did that run without asking" must always have an answer."""
    project = tmp_path / "repo"
    (project / "NOTES").mkdir(parents=True)
    service, sink = build_with_writes(tmp_path, ("NOTES/**",))
    await sink.open()

    await service.request(
        session_id="s1",
        agent_id="claude-code",
        tool="Write",
        command="Write NOTES/p2.md",
        project_dir=str(project),
        file_path=str(project / "NOTES" / "p2.md"),
    )

    records = await sink.read_all()
    assert [r.action for r in records] == [AuditAction.WRITE_PREAUTHORIZED]
    assert records[0].detail["pattern"] == "NOTES/**"
    assert records[0].actor == "config"


async def test_a_write_outside_the_configured_paths_still_asks(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    (project / "src").mkdir(parents=True)
    service, sink = build_with_writes(tmp_path, ("NOTES/**",))
    await sink.open()

    outcome = await service.request(
        session_id="s1",
        agent_id="claude-code",
        tool="Write",
        command="Write src/main.py",
        project_dir=str(project),
        file_path=str(project / "src" / "main.py"),
    )

    # It reached the channel — which denies here — rather than being granted.
    assert not outcome.allowed
    assert AuditAction.APPROVAL_REQUESTED in {r.action for r in await sink.read_all()}


async def test_an_opencode_edit_is_granted_by_where_it_writes(tmp_path: Path) -> None:
    """opencode asks about every file change as `edit`, with the files relative
    to its worktree. Until they were sent, every one was a card."""
    project = tmp_path / "repo"
    (project / "NOTES").mkdir(parents=True)
    service, sink = build_with_writes(tmp_path, ("NOTES/**",))
    await sink.open()

    outcome = await service.request(
        session_id="ses_1",
        agent_id="opencode",
        tool="edit",
        command="NOTES/p2.md",
        project_dir=str(project),
        file_paths=["NOTES/p2.md"],
    )

    assert outcome.allowed
    assert "NOTES/p2.md matches 'NOTES/**'" in outcome.reason
    [kept] = await sink.read_all()
    assert (kept.action, kept.detail["path"]) == (AuditAction.WRITE_PREAUTHORIZED, "NOTES/p2.md")


async def test_a_change_to_several_files_goes_through_only_if_every_one_may(
    tmp_path: Path,
) -> None:
    project = tmp_path / "repo"
    (project / "NOTES").mkdir(parents=True)
    service, sink = build_with_writes(tmp_path, ("NOTES/**",))
    await sink.open()

    both = await service.request(
        session_id="ses_1",
        agent_id="opencode",
        tool="edit",
        command="NOTES/a.md",
        project_dir=str(project),
        file_paths=["NOTES/a.md", "NOTES/b.md"],
    )
    one_outside = await service.request(
        session_id="ses_1",
        agent_id="opencode",
        tool="edit",
        command="NOTES/a.md",
        project_dir=str(project),
        file_paths=["NOTES/a.md", "src/main.py"],
    )

    assert both.allowed
    assert not one_outside.allowed
    actions = [record.action for record in await sink.read_all()]
    assert actions.count(AuditAction.WRITE_PREAUTHORIZED) == 2, "one record per file granted"
    assert AuditAction.APPROVAL_REQUESTED in actions


async def test_an_opencode_edit_that_names_no_file_asks(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    (project / "NOTES").mkdir(parents=True)
    service, sink = build_with_writes(tmp_path, ("**",))
    await sink.open()

    outcome = await service.request(
        session_id="ses_1",
        agent_id="opencode",
        tool="edit",
        command="(no command given)",
        project_dir=str(project),
    )

    assert not outcome.allowed


async def test_the_widest_pattern_still_asks_before_the_gates_own_files(tmp_path: Path) -> None:
    """`**` covers the directory the gate's hooks are read from, and granting
    that would let an agent take the gate off without a card."""
    project = tmp_path / "repo"
    (project / ".claude").mkdir(parents=True)
    service, sink = build_with_writes(tmp_path, ("**",))
    await sink.open()

    outcome = await service.request(
        session_id="s1",
        agent_id="claude-code",
        tool="Write",
        command="Write .claude/settings.local.json",
        project_dir=str(project),
        file_path=str(project / ".claude" / "settings.local.json"),
    )

    assert not outcome.allowed
    assert AuditAction.APPROVAL_REQUESTED in {r.action for r in await sink.read_all()}


async def test_a_bash_command_is_never_granted_by_a_path(tmp_path: Path) -> None:
    """Its whole argument is a command, not a destination. A `writes:` entry
    must not become a way to run things without asking."""
    project = tmp_path / "repo"
    (project / "NOTES").mkdir(parents=True)
    service, sink = build_with_writes(tmp_path, ("NOTES/**", "**"))
    await sink.open()

    outcome = await service.request(
        session_id="s1",
        agent_id="claude-code",
        tool="Bash",
        command="rm -rf NOTES",
        project_dir=str(project),
        file_path=str(project / "NOTES" / "x.md"),
    )

    assert not outcome.allowed


async def test_a_paused_gate_still_defers_rather_than_granting(tmp_path: Path) -> None:
    """Pausing hands the question back to the runtime. A configured path must
    not turn that into an approval Halyard made while stepped aside."""
    from halyard.core.gate import Gate

    project = tmp_path / "repo"
    (project / "NOTES").mkdir(parents=True)
    store = ApprovalStore(ttl=timedelta(minutes=5))
    sink = JsonlAuditSink(tmp_path / "audit.jsonl")
    gate = Gate()
    await gate.pause("tester")
    service = ApprovalService(
        store=store,
        policy=Policy(),
        redactor=Redactor(),
        audit=AuditLog([sink]),
        registry=SessionRegistry(),
        channel=StubChannel(store, Decision.DENY),
        project="alpha-engine",
        gate=gate,
        allowed_writes=("NOTES/**",),
    )
    await sink.open()

    outcome = await service.request(
        session_id="s1",
        agent_id="claude-code",
        tool="Write",
        command="Write NOTES/p2.md",
        project_dir=str(project),
        file_path=str(project / "NOTES" / "p2.md"),
    )

    assert outcome.decision is BridgeDecision.DEFER


async def test_a_named_tool_runs_without_a_card(tmp_path: Path) -> None:
    """The channel denies everything here, so an allow can only have come from
    the configuration."""
    store = ApprovalStore(ttl=timedelta(minutes=5))
    sink = JsonlAuditSink(tmp_path / "audit.jsonl")
    service = ApprovalService(
        store=store,
        policy=Policy(),
        redactor=Redactor(),
        audit=AuditLog([sink]),
        registry=SessionRegistry(),
        channel=StubChannel(store, Decision.DENY),
        project="alpha-engine",
        allowed_tools=("mcp__*__list_*",),
    )
    await sink.open()

    outcome = await service.request(
        session_id="s1",
        agent_id="claude-code",
        tool="mcp__claude_ai_alpha_explore_prod__list_companies",
        command="{}",
    )

    assert outcome.allowed
    records = await sink.read_all()
    assert [r.action for r in records] == [AuditAction.TOOL_PREAUTHORIZED]
    assert records[0].detail["pattern"] == "mcp__*__list_*"


async def test_an_unnamed_tool_still_asks(tmp_path: Path) -> None:
    store = ApprovalStore(ttl=timedelta(minutes=5))
    sink = JsonlAuditSink(tmp_path / "audit.jsonl")
    service = ApprovalService(
        store=store,
        policy=Policy(),
        redactor=Redactor(),
        audit=AuditLog([sink]),
        registry=SessionRegistry(),
        channel=StubChannel(store, Decision.DENY),
        project="alpha-engine",
        allowed_tools=("mcp__*__list_*",),
    )
    await sink.open()

    outcome = await service.request(
        session_id="s1",
        agent_id="claude-code",
        tool="mcp__claude_ai_alpha_explore_prod__propose_prompt",
        command="{}",
    )

    assert not outcome.allowed
    assert AuditAction.APPROVAL_REQUESTED in {r.action for r in await sink.read_all()}


# --- what is refused before anybody is asked --------------------------------


async def test_an_agents_commit_is_refused_when_that_is_switched_on(tmp_path: Path) -> None:
    """Halyard commits on request from a phone, with the diff summarised and a
    message to approve. An agent deciding on its own that now is the moment to
    write history is a different act."""
    service, store, sink = build_service(tmp_path, refuse_agent_commits=True)
    await sink.open()

    outcome = await ask(service, "git commit -m 'wip'")

    assert outcome.decision is BridgeDecision.DENY
    assert "agents do not commit" in outcome.reason
    # Nothing was asked: no card, no request anybody has to answer.
    assert await store.list_open() == []
    await sink.close()


async def test_it_is_off_unless_somebody_asks_for_it(tmp_path: Path) -> None:
    """Nothing changes for anybody who has not switched it on."""
    service, _, sink = build_service(tmp_path)
    await sink.open()

    assert (await ask(service, "git commit -m 'wip'")).decision is BridgeDecision.ALLOW
    await sink.close()


async def test_a_pause_does_not_lift_it(tmp_path: Path) -> None:
    """Pausing means "stop asking me", and hands each call back to the runtime's
    own permission list — the right answer for a question and the wrong one for
    a rule. A guard a pause switches off is a guard nobody can rely on."""
    gate = Gate()
    service, _, sink = build_service(tmp_path, gate=gate, refuse_agent_commits=True)
    await sink.open()
    await gate.pause("tg:1")

    outcome = await ask(service, "git push")

    assert outcome.decision is BridgeDecision.DENY
    # And an ordinary command still defers, so pause otherwise means what it did.
    assert (await ask(service, "git status")).decision is BridgeDecision.DEFER
    await sink.close()


async def test_it_cannot_be_configured_around(tmp_path: Path) -> None:
    """Checked before the allow-lists, so naming `Bash` under `tools:` cannot
    turn a refusal into a grant."""
    service, _, sink = build_service(tmp_path, refuse_agent_commits=True)
    service._tools = ("Bash",)
    await sink.open()

    assert (await ask(service, "git push")).decision is BridgeDecision.DENY
    await sink.close()


async def test_a_refusal_is_recorded_as_its_own_thing(tmp_path: Path) -> None:
    """Not as a denial: a denial is what a person chose, and counting the two
    together would make a Tuesday look like refusals somebody never made."""
    service, _, sink = build_service(tmp_path, refuse_agent_commits=True)
    await sink.open()

    await ask(service, "git commit -m x")
    await sink.close()

    written = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    refused = [one for one in written if one["action"] == "call.refused"]
    assert len(refused) == 1
    assert refused[0]["detail"]["act"] == "commit"
    assert refused[0]["actor"] == "config"


# --- a command the rules call low -----------------------------------------


class NeverAsked(StubChannel):
    """A channel that fails if it is ever handed a card."""

    def __init__(self, store) -> None:
        super().__init__(store, Decision.ALLOW)
        self.asked = 0

    async def send_approval_request(self, request):
        self.asked += 1
        return await super().send_approval_request(request)


def a_project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    (root / ".git").mkdir(parents=True)
    (root / "src").mkdir()
    (tmp_path / "outside").mkdir(exist_ok=True)
    return root


def asking_nobody(tmp_path: Path, **more):
    """A service with reads switched on and a channel that counts its cards."""
    store = ApprovalStore(ttl=timedelta(minutes=5))
    channel = NeverAsked(store)
    service, _, sink = build_service(
        tmp_path,
        channel=channel,
        store=store,
        allow_risk_at_or_below=RiskLevel.LOW,
        **more,
    )
    return service, channel, sink


async def test_a_read_inside_the_project_is_allowed_without_a_card(tmp_path: Path) -> None:
    """The point of the setting: three hundred cards a day is a phone somebody
    stops reading, and the ones that matter arrive in that noise."""
    project = a_project(tmp_path)
    service, channel, sink = asking_nobody(tmp_path)
    await sink.open()

    outcome = await ask(service, f"cd {project} && grep -rn thing .", project_dir=str(project))

    assert outcome.decision is BridgeDecision.ALLOW
    assert channel.asked == 0, "nobody should have been asked"


async def test_what_let_it_through_is_written_down_whole(tmp_path: Path) -> None:
    """The command, where it ran, why it counted as a read and which rules
    said so. The first version kept the rule names alone, and whether a
    command had gone through a hole in them could not be told from the log."""
    project = a_project(tmp_path)
    service, _, sink = asking_nobody(tmp_path)
    await sink.open()

    await ask(service, "git status && git log -3", project_dir=str(project), cwd=str(project))

    [granted] = [r for r in await sink.read_all() if r.action.value == "risk.preauthorized"]
    assert granted.detail["command"] == "git status && git log -3"
    assert granted.detail["cwd"] == str(project)
    assert granted.detail["why"] == "a read inside the project: git status, git log"
    from halyard.core.reads import VERSION

    assert granted.detail["rules"] == VERSION


@pytest.mark.parametrize(
    ("tool", "command"),
    [
        ("Write", "Write /project/pytest/report.txt"),
        ("Edit", "Edit /project/ruff/config.py"),
        ("edit", ".opencode/plugins/prettier.ts"),
        ("mcp__db__delete_rows", 'mcp__db__delete_rows {"table": "ls"}'),
    ],
)
async def test_only_a_shell_command_is_judged_as_one(
    tmp_path: Path, tool: str, command: str
) -> None:
    """Measured: a `Write` whose path held `pytest`, and an opencode edit of a
    plugin named for `prettier`, went through as low-risk test and lint runs —
    the second past the guard on the gate's own files."""
    project = a_project(tmp_path)
    service, channel, sink = asking_nobody(tmp_path)
    await sink.open()

    await ask(service, command, tool=tool, project_dir=str(project))

    assert channel.asked == 1


async def test_a_command_redaction_would_hide_is_still_a_card(tmp_path: Path) -> None:
    """Judged redacted, this arrived as `TOKEN=*** git status`."""
    project = a_project(tmp_path)
    service, channel, sink = asking_nobody(tmp_path)
    await sink.open()

    await ask(service, "TOKEN=$(python3${IFS}x.py) git status", project_dir=str(project))

    assert channel.asked == 1


async def test_a_read_outside_the_project_is_a_card(tmp_path: Path) -> None:
    project = a_project(tmp_path)
    service, channel, sink = asking_nobody(tmp_path)
    await sink.open()

    await ask(service, "cat ../outside/passwd", project_dir=str(project), cwd=str(project))

    assert channel.asked == 1


class RefusingSink:
    """An audit sink that cannot write anything."""

    async def open(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def write(self, record) -> None:
        raise OSError("disk full")


async def test_a_grant_that_cannot_be_written_down_is_not_made(tmp_path: Path) -> None:
    """Every grant is recorded, or it is not made: nobody was asked, and the
    record is the only answer to why. What follows is the card, and a card
    that cannot be recorded either fails closed — so with the log down, the
    answer is no, where it used to be yes."""
    project = a_project(tmp_path)
    service, _, _ = asking_nobody(tmp_path, audit=AuditLog([RefusingSink()]))

    outcome = await ask(service, "git status", project_dir=str(project))

    assert outcome.decision is BridgeDecision.DENY


async def test_a_write_grant_that_cannot_be_written_down_is_not_made(tmp_path: Path) -> None:
    project = a_project(tmp_path)
    store = ApprovalStore(ttl=timedelta(minutes=5))
    channel = NeverAsked(store)
    service = ApprovalService(
        store=store,
        policy=Policy(),
        redactor=Redactor(),
        audit=AuditLog([RefusingSink()]),
        registry=SessionRegistry(),
        channel=channel,
        project="alpha-engine",
        allowed_writes=("src/**",),
    )

    outcome = await ask(
        service,
        "Write src/a.py",
        tool="Write",
        project_dir=str(project),
        file_path=str(project / "src" / "a.py"),
    )

    assert outcome.decision is BridgeDecision.DENY


async def test_a_higher_risk_command_still_asks(tmp_path: Path) -> None:
    store = ApprovalStore(ttl=timedelta(minutes=5))
    channel = NeverAsked(store)
    service, _, sink = build_service(
        tmp_path, channel=channel, store=store, allow_risk_at_or_below=RiskLevel.LOW
    )
    await sink.open()

    await ask(service, "cd /a/project && rm -rf build")

    assert channel.asked == 1


async def test_an_unrecognised_command_still_asks(tmp_path: Path) -> None:
    """Not knowing what something is has never been a reason to allow it."""
    store = ApprovalStore(ttl=timedelta(minutes=5))
    channel = NeverAsked(store)
    service, _, sink = build_service(
        tmp_path, channel=channel, store=store, allow_risk_at_or_below=RiskLevel.LOW
    )
    await sink.open()

    await ask(service, "some-tool-nobody-wrote-a-rule-for --go")

    assert channel.asked == 1


async def test_nothing_changes_when_it_is_not_configured(tmp_path: Path) -> None:
    """Off by default, which is how this shipped for everybody who has not
    asked for it."""
    store = ApprovalStore(ttl=timedelta(minutes=5))
    channel = NeverAsked(store)
    service, _, sink = build_service(tmp_path, channel=channel, store=store)
    await sink.open()

    await ask(service, "git status")

    assert channel.asked == 1


# --- every call is a sighting ------------------------------------------------


async def test_a_call_allowed_without_asking_is_still_seen(tmp_path: Path) -> None:
    """What listens keeps a record of who worked where. Seen only on the way to
    a card, a reviewer running read-only commands asks for nothing, and could
    spend an afternoon on a task without ever being seen on it."""
    service, _, sink = build_service(tmp_path, allow_risk_at_or_below=RiskLevel.LOW)
    await sink.open()

    outcome = await ask(service, "git status", cwd="/a/project")

    assert outcome.decision is BridgeDecision.ALLOW
    seen = await service._registry.get("session-1")
    assert seen is not None and seen.cwd == "/a/project"


async def test_a_paused_gate_still_sees_the_call(tmp_path: Path) -> None:
    """A pause turns the phone off, not the record: work done at the desk is
    still work on the task."""
    gate = Gate()
    service, _, sink = build_service(tmp_path, gate=gate)
    await sink.open()
    await gate.pause("tg:1")

    assert (await ask(service, "git status")).decision is BridgeDecision.DEFER
    assert await service._registry.get("session-1") is not None


async def test_a_refused_call_is_still_seen(tmp_path: Path) -> None:
    service, _, sink = build_service(tmp_path, refuse_agent_commits=True)
    await sink.open()

    assert (await ask(service, "git commit -m x")).decision is BridgeDecision.DENY
    assert await service._registry.get("session-1") is not None


async def test_a_question_asked_while_paused_is_still_seen(tmp_path: Path) -> None:
    gate = Gate()
    await gate.pause("tester")
    store = QuestionStore(ttl=timedelta(minutes=5))
    service, _, sink = build_questions(
        tmp_path, channel=QuestionChannel(store), gate=gate, store=store
    )
    await sink.open()

    assert (await ask_question(service)).answer is None
    assert await service._registry.get("session-1") is not None


class ClosingChannel(SilentChannel):
    """A silent channel that can also close a card answered elsewhere."""

    def __init__(self) -> None:
        self.closed: list[tuple[str, str, str]] = []

    async def close_approval(self, request: ApprovalRequest, *, decision: str, by: str) -> None:
        self.closed.append((request.request_id, decision, by))


async def test_an_answer_at_the_desk_is_never_handed_back_as_an_approval(tmp_path: Path) -> None:
    """Otherwise anything able to post "answered at the desk" could approve a
    command. The card closes saying what the desk said, and the waiting bridge
    is told the question was not Halyard's to answer."""
    channel = ClosingChannel()
    service, _, sink = build_service(tmp_path, channel=channel)
    await sink.open()
    desk = {"session_id": "ses_1", "agent_id": "opencode", "tool_use_id": "per_1"}

    asking = asyncio.create_task(ask(service, "make deploy", tool="bash", **desk))
    for _ in range(200):
        if channel.last_request is not None:
            break
        await asyncio.sleep(0.01)
    closed = await service.answered_elsewhere(**desk, decision=Decision.ALLOW)
    outcome = await asking
    nothing_left = await service.answered_elsewhere(**desk, decision=Decision.ALLOW)

    assert closed is True
    assert outcome.decision is BridgeDecision.DEFER
    assert channel.closed == [(channel.last_request.request_id, "allow", "opencode, at the desk")]
    assert nothing_left is False


# --- a card that waits as long as the question does ---------------------------


class CountingChannel(SilentChannel):
    """A silent channel that keeps every card it was handed."""

    def __init__(self) -> None:
        self.sent: list[ApprovalRequest] = []

    async def send_approval_request(self, request: ApprovalRequest) -> str:
        self.sent.append(request)
        return "sent"


async def card_out(channel: CountingChannel) -> ApprovalRequest:
    for _ in range(200):
        if channel.sent:
            return channel.sent[-1]
        await asyncio.sleep(0.01)
    raise AssertionError("no card was sent")


WAITS = {"session_id": "ses_1", "agent_id": "opencode", "tool": "bash", "tool_use_id": "per_1"}


def waiting_service(tmp_path: Path, channel: CountingChannel):
    return build_service(
        tmp_path,
        channel=channel,
        ttl=timedelta(milliseconds=50),
        questions_wait=frozenset({"opencode"}),
    )


async def test_a_card_for_a_question_that_waits_has_no_deadline(tmp_path: Path) -> None:
    """opencode keeps its question on the screen for as long as it takes. A
    card that expired after five minutes said "timed out" on the phone over a
    question that was still there, and nobody away could answer it."""
    channel = CountingChannel()
    service, store, sink = waiting_service(tmp_path, channel)
    await sink.open()

    asking = asyncio.create_task(ask(service, "make deploy", **WAITS))
    card = await card_out(channel)
    await asyncio.sleep(0.2)
    still_open = not asking.done()
    await store.resolve(card.request_id, nonce=card.nonce, decision=Decision.ALLOW)

    assert card.expires_at is None
    assert still_open
    assert (await asking).decision is BridgeDecision.ALLOW


async def test_the_same_question_asked_again_finds_the_card_already_out(tmp_path: Path) -> None:
    """The call that carried it was dropped, and the question asked again: one
    card, answered once, and the answer goes to the call that is still there."""
    channel = CountingChannel()
    service, store, sink = waiting_service(tmp_path, channel)
    await sink.open()

    first = asyncio.create_task(ask(service, "make deploy", **WAITS))
    card = await card_out(channel)
    first.cancel()
    again = asyncio.create_task(ask(service, "make deploy", **WAITS))
    await asyncio.sleep(0.05)
    await store.resolve(card.request_id, nonce=card.nonce, decision=Decision.ALLOW)
    outcome = await again
    actions = [record.action for record in await sink.read_all()]

    assert outcome.decision is BridgeDecision.ALLOW
    assert len(channel.sent) == 1
    assert actions.count(AuditAction.APPROVAL_REQUESTED) == 1
    assert actions.count(AuditAction.APPROVAL_RESOLVED) == 1


async def test_an_answer_that_lands_between_two_calls_goes_to_the_next(tmp_path: Path) -> None:
    """Answered on the phone just as one call ended and before the next: the
    next one gets that answer, rather than a second card for a settled question."""
    channel = CountingChannel()
    service, store, sink = waiting_service(tmp_path, channel)
    await sink.open()

    first = asyncio.create_task(ask(service, "make deploy", **WAITS))
    card = await card_out(channel)
    first.cancel()
    await store.resolve(card.request_id, nonce=card.nonce, decision=Decision.DENY)
    await asyncio.sleep(0.05)
    outcome = await ask(service, "make deploy", **WAITS)

    assert outcome.decision is BridgeDecision.DENY
    assert len(channel.sent) == 1


async def test_a_question_that_does_not_wait_keeps_its_deadline(tmp_path: Path) -> None:
    """Claude Code's hook is waiting on a verdict, so its card still expires."""
    channel = CountingChannel()
    service, _, sink = waiting_service(tmp_path, channel)
    await sink.open()

    outcome = await ask(
        service, "make deploy", session_id="s", agent_id="claude-code", tool_use_id="toolu_1"
    )

    assert channel.sent[0].expires_at is not None
    assert outcome.decision is BridgeDecision.DENY


# --- a project's own commands --------------------------------------------------


async def test_a_projects_own_command_goes_through_in_that_project_only(tmp_path: Path) -> None:
    """`runs:` belongs to the project it is written under. The same command
    from another project is a card."""
    project = a_project(tmp_path)
    other = tmp_path / "other"
    (other / ".git").mkdir(parents=True)
    service, channel, sink = asking_nobody(
        tmp_path, runs_by_project={str(project): ("make test-fast",)}
    )
    await sink.open()

    here = await ask(service, "make test-fast 2>&1 | tail -5", project_dir=str(project))
    there = await ask(service, "make test-fast", project_dir=str(other))

    assert here.decision is BridgeDecision.ALLOW
    assert "`runs:`" in here.reason
    assert there.decision is BridgeDecision.ALLOW, "the stub channel answered its card"
    assert channel.asked == 1


async def test_the_innermost_project_decides(tmp_path: Path) -> None:
    """One project inside another: the one the session is in is the one whose
    list applies."""
    outer = a_project(tmp_path)
    inner = outer / "src"
    service, channel, sink = asking_nobody(
        tmp_path,
        runs_by_project={str(outer): ("make lint",), str(inner): ("make test",)},
    )
    await sink.open()

    await ask(service, "make test", project_dir=str(inner))
    await ask(service, "make lint", project_dir=str(inner))

    assert channel.asked == 1


async def test_an_entry_added_from_the_command_line_applies_at_once(tmp_path: Path) -> None:
    """Read on every question: `halyard rules add` needs no restart."""
    project = a_project(tmp_path)
    kept: list[str] = []
    service, channel, sink = asking_nobody(
        tmp_path, runs_by_project={str(project): ()}, trusted_runs=lambda where: tuple(kept)
    )
    await sink.open()

    await ask(service, "make test-fast", project_dir=str(project))
    kept.append("make test-fast")
    await ask(service, "make test-fast", project_dir=str(project))

    assert channel.asked == 1


async def test_a_card_says_where_it_ran_and_whether_redaction_changed_it(tmp_path: Path) -> None:
    """So the log can be judged again later, and says when it cannot be."""
    service, _, sink = build_service(tmp_path)
    await sink.open()

    await ask(service, "export API_KEY=abcdef1234567890 && ls", cwd="/p/src", project_dir="/p")
    await ask(service, "ls", cwd="/p")

    first, second = [
        record.detail
        for record in await sink.read_all()
        if record.action is AuditAction.APPROVAL_REQUESTED
    ]
    assert (first["cwd"], first["project_dir"], first["redacted"]) == ("/p/src", "/p", True)
    assert (second["cwd"], second["project_dir"], second["redacted"]) == ("/p", None, False)


# --- a chat that approves for itself --------------------------------------------


async def test_a_chat_that_approves_for_itself_is_left_to_it(tmp_path: Path) -> None:
    """Codex's "approve for me", Claude Code's auto mode: chosen in the chat,
    and not asked again here. Recorded, and nobody's card."""
    channel = CountingChannel()
    service, _, sink = build_service(tmp_path, channel=channel)
    await sink.open()

    outcome = await ask(service, "pytest -q", agent_id="codex", agent_approves=True)

    assert outcome.decision is BridgeDecision.DEFER
    assert channel.sent == []
    [record] = await sink.read_all()
    assert record.action is AuditAction.LEFT_TO_AGENT
    assert record.detail["command"] == "pytest -q"


async def test_halyard_decides_everything_when_told_to(tmp_path: Path) -> None:
    channel = CountingChannel()
    service, _, sink = build_service(tmp_path, channel=channel, override_agent_approvals=True)
    await sink.open()

    asking = asyncio.create_task(ask(service, "pytest -q", agent_approves=True))
    card = await card_out(channel)
    asking.cancel()

    assert card.command_full == "pytest -q"


async def test_a_refusal_still_stands_for_a_chat_that_approves_for_itself(tmp_path: Path) -> None:
    service, _, sink = build_service(tmp_path, refuse_agent_commits=True)
    await sink.open()

    outcome = await ask(service, "git commit -m x", agent_approves=True)

    assert outcome.decision is BridgeDecision.DENY


async def test_a_turn_of_halyard_s_own_is_never_left_to_anyone(tmp_path: Path) -> None:
    channel = CountingChannel()
    service, _, sink = build_service(tmp_path, channel=channel)
    await sink.open()
    service._registry.mark_own("ses_own", "proof")

    asking = asyncio.create_task(
        ask(service, "pytest -q", session_id="ses_own", agent_approves=True)
    )
    card = await card_out(channel)
    asking.cancel()

    assert card.session_id == "ses_own"


# --- what an inspection's trace needs of the gate ---------------------------


class Hearing(StubChannel):
    """A channel that hears every call decided without a card."""

    def __init__(self, store: ApprovalStore, decision: Decision = Decision.ALLOW) -> None:
        super().__init__(store, decision)
        self.heard: list[dict] = []

    def decided_without_a_card(self, **told) -> None:
        self.heard.append(told)


class HearingExploding(ExplodingChannel):
    def __init__(self) -> None:
        self.heard: list[dict] = []

    def decided_without_a_card(self, **told) -> None:
        self.heard.append(told)


async def test_a_read_let_through_without_a_card_is_told_to_the_channel(tmp_path: Path) -> None:
    """An inspection's trace needs it: a Codex read the gate let through is in
    no other record the channel sees."""
    project = a_project(tmp_path)
    store = ApprovalStore(ttl=timedelta(minutes=5))
    channel = Hearing(store)
    service, _, sink = build_service(
        tmp_path, channel=channel, store=store, allow_risk_at_or_below=RiskLevel.LOW
    )
    await sink.open()

    outcome = await ask(
        service,
        "git status",
        session_id="codex-thread",
        tool_use_id="call_1",
        project_dir=str(project),
        cwd=str(project),
    )

    assert outcome.allowed
    assert channel.heard == [
        {
            "session_id": "codex-thread",
            "tool": "Bash",
            "command": "git status",
            "tool_use_id": "call_1",
            "allowed": True,
            "why": "pre-authorized (reads)",
            "request_id": None,
        }
    ]
    await sink.close()


async def test_a_call_refused_outright_is_told_to_the_channel(tmp_path: Path) -> None:
    store = ApprovalStore(ttl=timedelta(minutes=5))
    channel = Hearing(store)
    service, _, sink = build_service(
        tmp_path, channel=channel, store=store, refuse_agent_commits=True
    )
    await sink.open()

    await ask(service, "git commit -m x", tool_use_id="toolu_9")

    [told] = channel.heard
    assert (told["allowed"], told["tool_use_id"]) == (False, "toolu_9")
    assert told["why"] == "refused: agents do not commit here"
    await sink.close()


async def test_a_call_with_a_card_is_the_card_s_and_is_not_told_again(tmp_path: Path) -> None:
    store = ApprovalStore(ttl=timedelta(minutes=5))
    channel = Hearing(store, Decision.DENY)
    service, _, sink = build_service(tmp_path, channel=channel, store=store)
    await sink.open()

    await ask(service, "cat /tmp/x.log")

    assert channel.heard == []
    await sink.close()


async def test_a_call_whose_card_could_not_be_sent_is_told_as_denied(tmp_path: Path) -> None:
    """With its request, so a channel that did carry the card can tell."""
    channel = HearingExploding()
    service, _, sink = build_service(tmp_path, channel=channel)
    await sink.open()

    outcome = await ask(service, "cat /tmp/x.log")

    [told] = channel.heard
    assert told["allowed"] is False
    assert told["request_id"] == outcome.request_id
    assert told["why"] == "denied: it could not be put to anybody"
    await sink.close()


# --- a call the chat's own reviewer refused -------------------------------------


async def refused(
    service: ApprovalService, channel, command="./release.sh", *, press="allow", **kwargs
):
    """The reviewer refuses a call, and a person answers the card about it."""
    asking = asyncio.create_task(
        ask(
            service,
            command,
            **{"agent_approves": True, "refused_by_agent": True, "call_digest": "d1", **kwargs},
        )
    )
    card = await card_out(channel)
    await service._store.resolve(card.request_id, nonce=card.nonce, decision=Decision(press))
    return await asking


async def test_a_yes_to_a_refused_call_lets_that_call_through_once(tmp_path: Path) -> None:
    """Auto mode refused a step at the desk and the phone heard nothing. Now it
    is a card, though the chat approves for itself, and a yes is spent by the
    one retry of it."""
    channel = CountingChannel()
    service, _, sink = build_service(tmp_path, channel=channel)
    await sink.open()

    answered = await refused(service, channel)
    again = await ask(service, "./release.sh", agent_approves=True, call_digest="d1")
    third = await ask(service, "./release.sh", agent_approves=True, call_digest="d1")

    assert answered.decision is BridgeDecision.ALLOW
    assert again.decision is BridgeDecision.ALLOW
    assert third.decision is BridgeDecision.DEFER, "one yes, one run"
    assert len(channel.sent) == 1
    actions = [record.action for record in await sink.read_all()]
    assert actions.count(AuditAction.ALLOWED_ONCE) == 1


@pytest.mark.parametrize(
    "other",
    [{"call_digest": "d2"}, {"call_digest": None}, {"session_id": "ses_other"}, {"tool": "Write"}],
    ids=["another call", "no digest", "another session", "another tool"],
)
async def test_a_yes_is_for_that_call_and_no_other(tmp_path: Path, other: dict) -> None:
    channel = CountingChannel()
    service, _, sink = build_service(tmp_path, channel=channel)
    await sink.open()
    await refused(service, channel)

    outcome = await ask(
        service, "./release.sh", **{"agent_approves": True, "call_digest": "d1", **other}
    )

    assert outcome.decision is BridgeDecision.DEFER


async def test_a_no_to_a_refused_call_leaves_it_refused(tmp_path: Path) -> None:
    channel = CountingChannel()
    service, _, sink = build_service(tmp_path, channel=channel)
    await sink.open()

    answered = await refused(service, channel, press="deny")
    again = await ask(service, "./release.sh", agent_approves=True, call_digest="d1")

    assert answered.decision is BridgeDecision.DENY
    assert again.decision is BridgeDecision.DEFER


async def test_a_yes_nobody_used_runs_out(tmp_path: Path, monkeypatch) -> None:
    channel = CountingChannel()
    service, _, sink = build_service(tmp_path, channel=channel)
    await sink.open()
    monkeypatch.setattr("halyard.core.service.ALLOWED_ONCE_SECONDS", -1)
    await refused(service, channel)

    again = await ask(service, "./release.sh", agent_approves=True, call_digest="d1")

    assert again.decision is BridgeDecision.DEFER


async def test_a_yes_the_audit_log_cannot_take_runs_nothing(tmp_path: Path, monkeypatch) -> None:
    channel = CountingChannel()
    service, _, sink = build_service(tmp_path, channel=channel)
    await sink.open()
    await refused(service, channel)
    recording = service._try_to_record

    async def no_yes(record) -> bool:
        return record.action is not AuditAction.ALLOWED_ONCE and await recording(record)

    monkeypatch.setattr(service, "_try_to_record", no_yes)
    again = await ask(service, "./release.sh", agent_approves=True, call_digest="d1")

    assert again.decision is BridgeDecision.DEFER


async def test_a_refused_call_is_a_card_whatever_the_rules_let_through(tmp_path: Path) -> None:
    """`runs:` was written for calls nobody objected to."""
    project = a_project(tmp_path)
    channel = CountingChannel()
    service, _, sink = build_service(
        tmp_path,
        channel=channel,
        allow_risk_at_or_below=RiskLevel.LOW,
        runs_by_project={str(project): ("make test-fast",)},
    )
    await sink.open()

    answered = await refused(service, channel, "make test-fast", project_dir=str(project))

    assert answered.decision is BridgeDecision.ALLOW
    assert len(channel.sent) == 1


async def test_a_standing_refusal_and_a_pause_come_before_that_card(tmp_path: Path) -> None:
    channel = CountingChannel()
    gate = Gate()
    service, _, sink = build_service(
        tmp_path, channel=channel, refuse_agent_commits=True, gate=gate
    )
    await sink.open()

    commit = await ask(service, "git commit -m x", refused_by_agent=True, call_digest="d1")
    await gate.pause("tester")
    paused = await ask(service, "./release.sh", refused_by_agent=True, call_digest="d1")

    assert commit.decision is BridgeDecision.DENY
    assert paused.decision is BridgeDecision.DEFER
    assert channel.sent == []
