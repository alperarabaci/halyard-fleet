"""Tests for the Telegram channel.

Uses a fake Bot API. What matters here is not that HTTP works, but that the only
judgement this adapter makes — who is allowed to press the button — is made
correctly, and that everything it refuses is written down.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from halyard.agents.base import SessionRef
from halyard.channels.telegram import adapter, cards
from halyard.channels.telegram.adapter import TelegramChannel, _SessionTarget
from halyard.core.approvals import ApprovalStore, Decision, ResolutionReason
from halyard.core.audit import AuditAction, AuditLog, JsonlAuditSink
from halyard.core.events import RiskLevel, Role
from halyard.core.registry import SessionRegistry

CHAT = "-1001234567890"
APPROVER = "4242"
STRANGER = "9999"
NOW = datetime(2026, 7, 20, 18, 0, tzinfo=UTC)


class FakeTelegramApi:
    """Records what would have been sent, and answers plausibly."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.edits: list[dict] = []
        self.answers: list[dict] = []
        self.documents: list[dict] = []
        self.updates: list[list[dict]] = []
        self.commands: tuple[tuple[str, str], ...] = ()
        self.markups: list[dict] = []
        self.opened = False
        self._next_message_id = 100

    async def edit_message_reply_markup(self, chat_id, message_id, *, reply_markup=None):
        self.markups.append(
            {"chat_id": chat_id, "message_id": message_id, "reply_markup": reply_markup}
        )
        return {"message_id": message_id}

    async def open(self) -> None:
        self.opened = True

    async def close(self) -> None:
        self.opened = False

    async def set_my_commands(self, commands) -> None:
        self.commands = tuple(commands)

    async def send_message(
        self,
        chat_id,
        text,
        *,
        reply_markup=None,
        message_thread_id=None,
        reply_to_message_id=None,
        **kwargs,
    ) -> dict:
        self._next_message_id += 1
        self.sent.append(
            {
                "chat_id": chat_id,
                "text": text,
                "reply_markup": reply_markup,
                "message_thread_id": message_thread_id,
                "reply_to_message_id": reply_to_message_id,
            }
        )
        return {"message_id": self._next_message_id}

    async def edit_message_text(self, chat_id, message_id, text, *, reply_markup=None, **kwargs):
        self.edits.append(
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": text,
                "reply_markup": reply_markup,
            }
        )
        return {"message_id": message_id}

    async def answer_callback_query(self, callback_query_id, *, text=None):
        self.answers.append({"id": callback_query_id, "text": text})

    async def send_document(
        self, chat_id, filename, content, *, caption=None, message_thread_id=None
    ) -> dict:
        self._next_message_id += 1
        self.documents.append(
            {
                "chat_id": chat_id,
                "filename": filename,
                "content": content,
                "caption": caption,
                "message_thread_id": message_thread_id,
            }
        )
        return {"message_id": self._next_message_id}

    async def get_updates(self, *, offset=None, timeout=30) -> list[dict]:
        if self.updates:
            return self.updates.pop(0)
        await asyncio.sleep(0.01)
        return []


@pytest.fixture
async def setup(tmp_path: Path):
    store = ApprovalStore(ttl=timedelta(minutes=5))
    sink = JsonlAuditSink(tmp_path / "audit.jsonl")
    audit = AuditLog([sink])
    await audit.open()
    api = FakeTelegramApi()
    channel = TelegramChannel(
        api=api,
        store=store,
        audit=audit,
        chat_id=CHAT,
        authorized_user_ids=frozenset({APPROVER}),
        poll_retry_seconds=0.01,
    )
    try:
        yield channel, api, store, sink
    finally:
        await audit.close()


async def an_approval(store: ApprovalStore, **overrides):
    defaults = {
        "session_id": "a84ff5b4-289e-46af-be80-b88bb10a4349",
        "agent_id": "claude-code",
        "project": "alpha-engine",
        "tool": "Bash",
        "command_summary": "docker compose down postgres",
        "command_full": "docker compose down postgres",
        "risk": RiskLevel.HIGH,
        "role": Role.DRIVER,
    }
    return await store.create(**{**defaults, **overrides})


def press(request, action: str, *, user: str = APPROVER, nonce: str | None = None) -> dict:
    return {
        "id": "cbq-1",
        "from": {"id": int(user)},
        "data": f"hf:{cards.handle_of(request)}:{nonce or request.nonce}:{action}",
    }


# --- the 64-byte limit ------------------------------------------------------


async def test_callback_data_fits_telegrams_limit(setup) -> None:
    _, _, store, _ = setup
    request = await an_approval(store)

    for action in (cards.ALLOW, cards.DENY, cards.SHOW_FULL):
        data = cards.callback_data(request, action)
        assert len(data.encode("utf-8")) <= cards.CALLBACK_DATA_LIMIT


async def test_callback_data_round_trips(setup) -> None:
    _, _, store, _ = setup
    request = await an_approval(store)

    parsed = cards.parse_callback_data(cards.callback_data(request, cards.ALLOW))

    assert parsed == (cards.handle_of(request), request.nonce, cards.ALLOW)


@pytest.mark.parametrize(
    "data",
    ["", "nonsense", "hf:only:three", "other:a:b:c", "hf:a:b:x", "hf::b:a", "hf:a::a"],
)
def test_callback_data_that_is_not_ours_is_ignored(data: str) -> None:
    assert cards.parse_callback_data(data) is None


def test_an_oversized_handle_is_caught_when_the_card_is_built() -> None:
    from halyard.core.approvals import ApprovalRequest

    request = ApprovalRequest(
        request_id="req_" + "f" * 32,
        nonce="n" * 200,  # absurd, but the check must be the thing that notices
        session_id="s",
        agent_id="claude-code",
        project="p",
        tool="Bash",
        command_summary="ls",
        command_full="ls",
        risk=RiskLevel.LOW,
        created_at=NOW,
        expires_at=NOW + timedelta(minutes=5),
    )
    # Better here than at send time: a card Telegram rejects is an approval
    # nobody ever sees, on the one path where that is the failure.
    with pytest.raises(ValueError, match="64-byte limit"):
        cards.callback_data(request, cards.ALLOW)


# --- the card ---------------------------------------------------------------


async def test_the_card_shows_what_is_needed_to_decide(setup) -> None:
    channel, api, store, _ = setup
    request = await an_approval(store)

    await channel.send_approval_request(request)

    text = api.sent[0]["text"]
    assert "DRIVER — PERMISSION REQUEST" in text
    assert "🛑 HIGH" in text
    assert "alpha-engine" in text
    assert "docker compose down postgres" in text
    assert "Expires in" in text


def test_a_card_with_no_deadline_says_it_stays_open() -> None:
    """opencode's: its question waits on the screen, and so does the card."""
    from halyard.core.approvals import ApprovalRequest

    request = ApprovalRequest(
        request_id="req_1",
        nonce="n",
        session_id="ses_1",
        agent_id="opencode",
        project="p",
        tool="bash",
        command_summary="make deploy",
        command_full="make deploy",
        risk=RiskLevel.LOW,
        created_at=NOW,
        expires_at=None,
    )

    text = cards.render(request, now=NOW + timedelta(hours=3))

    assert "Expires in" not in text
    assert "Open until it is answered, here or at the desk." in text
    assert cards.format_remaining(None, NOW) == "until answered"


async def test_a_command_from_a_turn_of_halyard_s_own_says_whose_it_is(setup) -> None:
    """A repeat started from the command line: marked as Halyard's own, its
    card says which inspection it is rather than AGENT over a session nobody
    has seen. It has no Stop — nothing here holds that turn to stop."""
    from halyard.core.registry import SessionRegistry

    channel, api, store, _ = setup
    channel._registry = SessionRegistry()
    channel._registry.mark_own("ses_own1", "proof · repeat")
    request = await an_approval(store, session_id="ses_own1", agent_id="opencode", role=None)

    await channel.send_approval_request(request)

    text = api.sent[0]["text"]
    assert text.startswith("<b>[INSPECTION — PERMISSION REQUEST]</b>")
    assert "Inspection: <b>proof · repeat</b>" in text
    keys = [key["text"] for row in api.sent[0]["reply_markup"]["inline_keyboard"] for key in row]
    assert "⏹ Stop the inspection" not in keys


async def test_allow_and_deny_sit_apart_from_anything_harmless(setup) -> None:
    channel, api, store, _ = setup
    request = await an_approval(store, command_full="x" * 500, command_summary="x" * 40)

    await channel.send_approval_request(request)

    rows = api.sent[0]["reply_markup"]["inline_keyboard"]
    assert [button["text"] for button in rows[0]] == ["Allow once", "Deny"]
    # A mistimed tap on "show me the rest" must not be able to land on "allow".
    assert rows[1][0]["text"] == "Show full command"


async def test_there_is_nothing_more_to_show_when_the_command_fits(setup) -> None:
    channel, api, store, _ = setup
    request = await an_approval(store)

    await channel.send_approval_request(request)

    assert len(api.sent[0]["reply_markup"]["inline_keyboard"]) == 1


# --- deciding ---------------------------------------------------------------


async def test_the_approver_can_allow(setup) -> None:
    channel, _, store, _ = setup
    request = await an_approval(store)
    await channel.send_approval_request(request)

    await channel._handle_callback(press(request, cards.ALLOW))

    resolution = await store.resolution_of(request.request_id)
    assert resolution is not None
    assert resolution.decision is Decision.ALLOW
    assert resolution.decided_by == f"tg:{APPROVER}"
    assert resolution.reason is ResolutionReason.USER


async def test_the_approver_can_deny(setup) -> None:
    channel, _, store, _ = setup
    request = await an_approval(store)
    await channel.send_approval_request(request)

    await channel._handle_callback(press(request, cards.DENY))

    resolution = await store.resolution_of(request.request_id)
    assert resolution is not None
    assert resolution.decision is Decision.DENY


async def test_the_card_is_rewritten_and_the_buttons_go_away(setup) -> None:
    channel, api, store, _ = setup
    request = await an_approval(store)
    await channel.send_approval_request(request)

    await channel._handle_callback(press(request, cards.ALLOW))

    # Scrolling back through a chat should show what was decided, not a row of
    # live-looking buttons on questions settled hours ago.
    assert api.edits[0]["reply_markup"] is None
    assert "✅ ALLOWED" in api.edits[0]["text"]
    assert f"tg:{APPROVER}" in api.edits[0]["text"]


async def test_the_full_command_can_be_shown_without_deciding_anything(setup) -> None:
    channel, api, store, _ = setup
    request = await an_approval(store, command_full="echo " + "x" * 300, command_summary="echo x…")
    await channel.send_approval_request(request)

    await channel._handle_callback(press(request, cards.SHOW_FULL))

    assert await store.resolution_of(request.request_id) is None
    assert len(api.sent) == 2


async def test_a_command_too_long_for_a_message_is_sent_as_a_file(setup) -> None:
    channel, api, store, _ = setup
    request = await an_approval(store, command_full="x" * 5000, command_summary="x…")
    await channel.send_approval_request(request)

    await channel._handle_callback(press(request, cards.SHOW_FULL))

    assert api.documents[0]["content"] == b"x" * 5000


# --- who is allowed to press ------------------------------------------------


async def test_a_stranger_cannot_decide_anything(setup) -> None:
    channel, _, store, sink = setup
    request = await an_approval(store)
    await channel.send_approval_request(request)

    await channel._handle_callback(press(request, cards.ALLOW, user=STRANGER))

    assert await store.resolution_of(request.request_id) is None
    assert [r.action for r in await sink.read_all()] == [AuditAction.UNAUTHORIZED_CALLBACK]


async def test_a_stranger_is_told_nothing(setup) -> None:
    channel, api, store, _ = setup
    request = await an_approval(store)
    await channel.send_approval_request(request)

    await channel._handle_callback(press(request, cards.ALLOW, user=STRANGER))

    # The spinner is dismissed so the button does not look broken, but nothing
    # comes back that would confirm the request exists or that this bot is
    # involved with it.
    assert api.answers == [{"id": "cbq-1", "text": None}]
    assert api.edits == []


async def test_the_stranger_is_named_in_the_audit_log(setup) -> None:
    channel, _, store, sink = setup
    request = await an_approval(store)
    await channel.send_approval_request(request)

    await channel._handle_callback(press(request, cards.ALLOW, user=STRANGER))

    record = (await sink.read_all())[0]
    assert record.actor == f"tg:{STRANGER}"
    assert record.request_id == request.request_id


# --- replay and forgery -----------------------------------------------------


async def test_pressing_the_same_button_twice_changes_nothing(setup) -> None:
    channel, _, store, sink = setup
    request = await an_approval(store)
    await channel.send_approval_request(request)
    await channel._handle_callback(press(request, cards.ALLOW))

    await channel._handle_callback(press(request, cards.DENY))

    resolution = await store.resolution_of(request.request_id)
    assert resolution is not None
    assert resolution.decision is Decision.ALLOW
    assert AuditAction.REPLAYED_CALLBACK in {r.action for r in await sink.read_all()}


async def test_a_forged_nonce_is_refused_and_recorded(setup) -> None:
    channel, api, store, sink = setup
    request = await an_approval(store)
    await channel.send_approval_request(request)

    await channel._handle_callback(press(request, cards.ALLOW, nonce="not-the-real-nonce"))

    assert await store.resolution_of(request.request_id) is None
    assert AuditAction.INVALID_NONCE in {r.action for r in await sink.read_all()}
    # Nothing said back. A forged press learns whether it worked only by whether
    # the command ran, which it did not.
    assert api.answers == [{"id": "cbq-1", "text": None}]


async def test_a_press_after_the_deadline_denies(tmp_path: Path) -> None:
    store = ApprovalStore(ttl=timedelta(milliseconds=1))
    audit = AuditLog([JsonlAuditSink(tmp_path / "audit.jsonl")])
    await audit.open()
    api = FakeTelegramApi()
    channel = TelegramChannel(
        api=api,
        store=store,
        audit=audit,
        chat_id=CHAT,
        authorized_user_ids=frozenset({APPROVER}),
    )
    request = await an_approval(store)
    await channel.send_approval_request(request)
    await asyncio.sleep(0.02)

    await channel._handle_callback(press(request, cards.ALLOW))

    resolution = await store.resolution_of(request.request_id)
    assert resolution is not None
    assert resolution.decision is Decision.DENY
    assert "Too late" in api.answers[0]["text"]
    await audit.close()


async def test_a_press_on_a_request_this_process_never_saw_is_refused(setup) -> None:
    channel, api, store, _ = setup
    request = await an_approval(store)
    # Never sent, so the adapter has no handle for it — a restarted control
    # plane, or a card from a previous run.
    await channel._handle_callback(press(request, cards.ALLOW))

    assert await store.resolution_of(request.request_id) is None
    assert api.answers[0]["text"] == "That request is no longer open."


# --- the polling loop -------------------------------------------------------


async def test_the_loop_keeps_going_after_a_telegram_outage(setup) -> None:
    channel, api, store, _ = setup
    request = await an_approval(store)
    await channel.send_approval_request(request)

    failed = {"once": False}
    original = api.get_updates

    async def flaky(**kwargs):
        if not failed["once"]:
            failed["once"] = True
            raise ConnectionError("telegram is down")
        return await original(**kwargs)

    api.get_updates = flaky
    api.updates = [[{"update_id": 1, "callback_query": press(request, cards.ALLOW)}]]

    await channel.start()
    for _ in range(200):
        if await store.resolution_of(request.request_id):
            break
        await asyncio.sleep(0.02)
    await channel.stop()

    # If this loop stayed down, every approval would sit until its deadline and
    # be denied. Safe, but silent.
    assert (await store.resolution_of(request.request_id)) is not None


async def test_one_bad_update_does_not_silence_the_rest(setup) -> None:
    channel, api, store, _ = setup
    request = await an_approval(store)
    await channel.send_approval_request(request)

    api.updates = [
        [
            {"update_id": 1, "callback_query": {"id": "x"}},  # no data, no from
            {"update_id": 2, "callback_query": press(request, cards.ALLOW)},
        ]
    ]

    await channel.start()
    for _ in range(200):
        if await store.resolution_of(request.request_id):
            break
        await asyncio.sleep(0.02)
    await channel.stop()

    assert (await store.resolution_of(request.request_id)) is not None


async def test_a_long_outage_logs_one_traceback_and_then_counts(setup, caplog) -> None:
    channel, api, _, _ = setup

    async def always_fails(**kwargs):
        raise ConnectionError("[Errno -3] Temporary failure in name resolution")

    api.get_updates = always_fails

    with caplog.at_level(logging.ERROR, logger="halyard.channels.telegram.adapter"):
        await channel.start()
        await asyncio.sleep(0.2)
        await channel.stop()

    records = [r for r in caplog.records if "poll" in r.message.lower()]
    # A transient DNS failure that printed eighteen identical tracebacks is what
    # prompted this. One traceback tells you what broke; the rest is noise that
    # makes a recoverable blip look like a crash.
    assert sum(1 for r in records if r.exc_info) == 1
    assert len(records) > 1
    assert any("consecutive" in r.message for r in records)


async def test_recovery_is_announced(setup, caplog) -> None:
    channel, api, _, _ = setup
    failed = {"once": False}
    original = api.get_updates

    async def flaky(**kwargs):
        if not failed["once"]:
            failed["once"] = True
            raise ConnectionError("telegram is down")
        return await original(**kwargs)

    api.get_updates = flaky

    with caplog.at_level(logging.WARNING, logger="halyard.channels.telegram.adapter"):
        await channel.start()
        await asyncio.sleep(0.2)
        await channel.stop()

    # Errors stopping is not something anyone notices in a log. A line saying
    # they stopped is.
    assert any("recovered" in r.message for r in caplog.records)


def test_backoff_grows_and_then_stops_growing() -> None:
    channel = TelegramChannel(
        api=FakeTelegramApi(),
        store=ApprovalStore(),
        audit=AuditLog([]),
        chat_id=CHAT,
        authorized_user_ids=frozenset({APPROVER}),
        poll_retry_seconds=3.0,
    )

    assert [channel._backoff(n) for n in (1, 2, 3, 4)] == [3.0, 6.0, 12.0, 24.0]
    # Capped, so a long outage does not turn into a long silence after it ends.
    assert channel._backoff(20) == 30.0


async def test_stopping_closes_the_connection(setup) -> None:
    channel, api, _, _ = setup

    await channel.start()
    assert api.opened
    await channel.stop()

    assert not api.opened


# --- the token ---------------------------------------------------------------


def test_the_api_object_never_prints_its_token() -> None:
    from halyard.channels.telegram.api import TelegramApi

    api = TelegramApi("123456:SUPER-SECRET-BOT-TOKEN")

    # A traceback that happens to include this object must not paste a bot token
    # into a log or an audit record.
    assert "SUPER-SECRET" not in repr(api)
    assert "SUPER-SECRET" not in str(api)


# --- typed commands -----------------------------------------------------------


def typed(text: str, *, user: str = APPROVER) -> dict:
    return {"message_id": 1, "from": {"id": int(user)}, "text": text}


async def gated(tmp_path: Path):
    from halyard.core.gate import Gate

    store = ApprovalStore(ttl=timedelta(minutes=5))
    sink = JsonlAuditSink(tmp_path / "audit.jsonl")
    audit = AuditLog([sink])
    await audit.open()
    api = FakeTelegramApi()
    gate = Gate()
    channel = TelegramChannel(
        api=api,
        store=store,
        audit=audit,
        chat_id=CHAT,
        authorized_user_ids=frozenset({APPROVER}),
        poll_retry_seconds=0.01,
        gate=gate,
        project="alpha-engine",
    )
    return channel, api, gate, sink


async def test_pause_closes_the_gate_and_says_so(tmp_path: Path) -> None:
    channel, api, gate, sink = await gated(tmp_path)

    await channel._handle_message(typed("/pause"))

    assert gate.paused is True
    # It has to say the replies stop too, so the silence afterwards does not
    # read as something being broken.
    assert "no approval cards, no replies" in api.sent[0]["text"]
    # And it has to say who decides instead. This assertion used to require the
    # words "nothing is being auto-approved", which was measured to be false:
    # pausing hands the decision to Claude Code, whose own permissions.allow
    # list then runs matching commands with no prompt at all. Saying otherwise
    # made pausing sound stricter than it is, in the one message somebody reads
    # while deciding whether it is safe to walk away.
    assert "permissions.allow" in api.sent[0]["text"]
    assert AuditAction.GATE_PAUSED in {r.action for r in await sink.read_all()}


async def test_pause_twice_confirms_rather_than_complains(tmp_path: Path) -> None:
    channel, api, gate, sink = await gated(tmp_path)
    await channel._handle_message(typed("/pause"))

    await channel._handle_message(typed("/pause"))

    assert gate.paused is True
    assert "Already paused" in api.sent[1]["text"]
    # Idempotent all the way down: no second record for a change that did not
    # happen.
    assert len([r for r in await sink.read_all() if r.action is AuditAction.GATE_PAUSED]) == 1


async def test_resume_reopens_the_gate(tmp_path: Path) -> None:
    channel, _api, gate, sink = await gated(tmp_path)
    await channel._handle_message(typed("/pause"))

    await channel._handle_message(typed("/resume"))

    assert gate.paused is False
    assert AuditAction.GATE_RESUMED in {r.action for r in await sink.read_all()}


async def test_resume_twice_confirms(tmp_path: Path) -> None:
    channel, api, gate, _ = await gated(tmp_path)

    await channel._handle_message(typed("/resume"))

    assert gate.paused is False
    assert "Already running" in api.sent[0]["text"]


async def test_status_reports_the_gate_and_what_is_open(tmp_path: Path) -> None:
    channel, api, _, _ = await gated(tmp_path)
    await channel._handle_message(typed("/pause"))

    await channel._handle_message(typed("/status"))

    text = api.sent[-1]["text"]
    assert "paused" in text
    assert "Open approvals: 0" in text


async def test_a_stranger_cannot_close_the_gate(tmp_path: Path) -> None:
    channel, api, gate, sink = await gated(tmp_path)

    await channel._handle_message(typed("/pause", user=STRANGER))

    # Closing the gate stops anyone being asked. A stranger must not be able to
    # do that any more than they can approve something.
    assert gate.paused is False
    assert api.sent == []
    assert AuditAction.UNAUTHORIZED_CALLBACK in {r.action for r in await sink.read_all()}


@pytest.mark.parametrize("text", ["/pause@halyard_bot", "/PAUSE", "/pause now"])
async def test_a_command_is_recognised_however_it_is_typed(tmp_path: Path, text: str) -> None:
    channel, _, gate, _ = await gated(tmp_path)

    await channel._handle_message(typed(text))

    assert gate.paused is True


# --- keeping a navigator and a driver apart -----------------------------------

NAV_CHAT = "-1001111111111"
DRV_CHAT = "-1002222222222"


async def routed(tmp_path: Path, *, navigator=NAV_CHAT, driver=DRV_CHAT, ttl=timedelta(minutes=5)):
    store = ApprovalStore(ttl=ttl)
    sink = JsonlAuditSink(tmp_path / "audit.jsonl")
    audit = AuditLog([sink])
    await audit.open()
    api = FakeTelegramApi()
    channel = TelegramChannel(
        api=api,
        store=store,
        audit=audit,
        chat_id=CHAT,
        authorized_user_ids=frozenset({APPROVER}),
        poll_retry_seconds=0.01,
        navigator_chat_id=navigator,
        driver_chat_id=driver,
    )
    return channel, api, store


@pytest.mark.parametrize(
    ("role", "expected"),
    [(Role.NAVIGATOR, NAV_CHAT), (Role.DRIVER, DRV_CHAT), (None, CHAT)],
)
async def test_a_card_goes_to_its_own_seat(tmp_path: Path, role, expected: str) -> None:
    channel, api, store = await routed(tmp_path)
    request = await an_approval(store, role=role)

    await channel.send_approval_request(request)

    assert api.sent[0]["chat_id"] == expected


async def test_a_topic_can_stand_in_for_a_group(tmp_path: Path) -> None:
    channel, api, store = await routed(tmp_path, navigator=f"{NAV_CHAT}:12")
    request = await an_approval(store, role=Role.NAVIGATOR)

    await channel.send_approval_request(request)

    # One syntax covers both shapes a group can take — a chat of its own, or a
    # forum topic inside a shared one.
    assert api.sent[0]["chat_id"] == NAV_CHAT
    assert api.sent[0]["message_thread_id"] == 12


async def test_replies_follow_the_same_route(tmp_path: Path) -> None:
    channel, api, _ = await routed(tmp_path)

    await channel.send_message("session-1", "done", Role.DRIVER)

    assert api.sent[0]["chat_id"] == DRV_CHAT


async def test_replies_choose_runtime_specific_seat_when_roles_match(tmp_path: Path) -> None:
    from halyard.core.seats import Seat

    channel, api, _ = await routed(tmp_path)
    channel._seats = [
        Seat("drv", "claude-code", "claude-session", DRV_CHAT, Role.DRIVER),
        Seat("xdrv", "codex", "codex-session", "-1003333333333", Role.DRIVER),
    ]

    await channel.send_message(
        "codex-session",
        "done",
        Role.DRIVER,
        agent_id="codex",
        session_name="alpha-engine-xdriver",
    )

    assert api.sent[0]["chat_id"] == "-1003333333333"


async def test_a_long_reply_follows_the_route_too(tmp_path: Path) -> None:
    channel, api, _ = await routed(tmp_path)

    await channel.send_long_content("session-1", "x" * 5000, "Agent reply", Role.NAVIGATOR)

    assert api.documents[0]["chat_id"] == NAV_CHAT


async def test_a_long_reply_stays_in_its_forum_topic(tmp_path: Path) -> None:
    channel, api, _ = await routed(tmp_path, navigator=f"{NAV_CHAT}:12")

    await channel.send_long_content("session-1", "x" * 5000, "Agent reply", Role.NAVIGATOR)

    assert api.documents[0]["chat_id"] == NAV_CHAT
    assert api.documents[0]["message_thread_id"] == 12


# --- an existing single-chat setup must not notice any of this ----------------


@pytest.mark.parametrize("role", [Role.NAVIGATOR, Role.DRIVER, None])
async def test_without_seats_everything_lands_where_it_always_did(tmp_path: Path, role) -> None:
    channel, api, store = await routed(tmp_path, navigator=None, driver=None)
    request = await an_approval(store, role=role)

    await channel.send_approval_request(request)
    await channel.send_message("session-1", "done", role)

    # Nobody who has not opted in should see a behaviour change.
    assert {message["chat_id"] for message in api.sent} == {CHAT}
    assert all(message["message_thread_id"] is None for message in api.sent)


async def test_a_seat_that_is_configured_alone_still_leaves_the_other_default(
    tmp_path: Path,
) -> None:
    channel, api, store = await routed(tmp_path, driver=None)

    await channel.send_approval_request(await an_approval(store, role=Role.NAVIGATOR))
    await channel.send_approval_request(await an_approval(store, role=Role.DRIVER))

    assert [message["chat_id"] for message in api.sent] == [NAV_CHAT, CHAT]


async def test_a_named_session_reaches_its_seat_without_any_shell(tmp_path: Path) -> None:
    """The desktop-app path, end to end: no shell, no HALYARD_ROLE, just a name."""
    from halyard.core.policy import Policy
    from halyard.core.redaction import Redactor
    from halyard.core.registry import SessionRegistry
    from halyard.core.service import ApprovalService

    # A short deadline: nobody answers this card, and the test should not
    # sit through the real one.
    channel, api, store = await routed(tmp_path, ttl=timedelta(milliseconds=50))
    sink = JsonlAuditSink(tmp_path / "service.jsonl")
    await sink.open()
    service = ApprovalService(
        store=store,
        policy=Policy(),
        redactor=Redactor(),
        audit=AuditLog([sink]),
        registry=SessionRegistry(),
        channel=channel,
        project="alpha-engine",
        seats={"alpha-engine-navigator": Role.NAVIGATOR},
    )

    await service.request(
        session_id="s",
        agent_id="claude-code",
        tool="Bash",
        command="ls",
        session_name="alpha-engine-navigator",
    )

    # Nothing set HALYARD_ROLE anywhere. The name did the routing.
    assert api.sent[0]["chat_id"] == NAV_CHAT
    assert "NAVIGATOR" in api.sent[0]["text"]


async def test_a_routed_card_is_settled_in_the_chat_it_was_sent_to(tmp_path: Path) -> None:
    channel, api, store = await routed(tmp_path)
    request = await an_approval(store, role=Role.DRIVER)
    await channel.send_approval_request(request)

    await channel._handle_callback(press(request, cards.ALLOW))

    # Routing the send but not the edit leaves the buttons live on a settled
    # card: the edit goes to the default chat with a message id from another
    # one, fails, and is only logged. Pressing Allow appeared to do nothing.
    assert api.sent[0]["chat_id"] == DRV_CHAT
    assert api.edits[0]["chat_id"] == DRV_CHAT
    assert api.edits[0]["reply_markup"] is None
    assert "✅ ALLOWED" in api.edits[0]["text"]


async def test_an_unrouted_card_is_still_settled_in_the_default_chat(tmp_path: Path) -> None:
    channel, api, store = await routed(tmp_path, navigator=None, driver=None)
    request = await an_approval(store, role=Role.DRIVER)
    await channel.send_approval_request(request)

    await channel._handle_callback(press(request, cards.DENY))

    assert api.edits[0]["chat_id"] == CHAT


# --- typing into a session ----------------------------------------------------


class FakeRunner:
    """Records what would have been sent into a session."""

    id = "claude-code"
    available = True

    def __init__(self, *, works: bool = True, default_model: str | None = None) -> None:
        self.default_model = default_model
        # The channel asks its seat's runtime what a name means, rather than
        # importing one runtime's lookup. A double has to answer that too.
        self.sessions: dict[str, object] = {}
        self.sent: list[tuple[str, str]] = []
        self.directories: list[str | None] = []
        self.working: set[str] = set()
        self.models: dict[str, str] = {}
        self.efforts: dict[str, str] = {}
        self.stops: list[str] = []
        self._works = works

    def options(self, session_id: str | None = None) -> dict[str, tuple[tuple[str, ...], bool]]:
        # The same sets the real runner reports. A double that accepts less
        # than the thing it stands in for fails tests the real code passes.
        return {
            "model": (("opus", "sonnet", "haiku", "fable"), False),
            "effort": (("low", "medium", "high", "xhigh", "max"), True),
        }

    def resolve(self, name: str):
        return self.sessions.get(name)

    def busy(self, session_id: str) -> bool:
        return session_id in self.working

    def stop(self, session_id: str, cwd: str | None = None) -> bool:
        if session_id not in self.working:
            return False
        self.working.discard(session_id)
        self.stops.append(session_id)
        return True

    def preferences(self, session_id: str) -> tuple[str | None, str | None]:
        return self.models.get(session_id) or self.default_model, self.efforts.get(session_id)

    def set_model(self, session_id: str, model: str | None) -> None:
        if model:
            self.models[session_id] = model
        else:
            self.models.pop(session_id, None)

    def set_effort(self, session_id: str, effort: str | None) -> None:
        if effort:
            self.efforts[session_id] = effort
        else:
            self.efforts.pop(session_id, None)

    async def send(
        self,
        session_id: str,
        text: str,
        cwd: str | None = None,
        when_done=None,
        started=None,
    ) -> bool:
        self.sent.append((session_id, text))
        self.directories.append(cwd)
        # Kept so a test can drive the after-acceptance path, which is the one
        # a real runtime reaches minutes later and nothing else can reach here.
        self.stopped_afterwards = when_done
        if started is not None and await started(session_id) is False:
            return False
        return self._works


async def wired(tmp_path: Path, *, works: bool = True, seat=None, chat=None):
    """A channel that can actually deliver a message into a session."""
    from halyard.core.gate import Gate
    from halyard.core.registry import SessionRegistry

    store = ApprovalStore(ttl=timedelta(minutes=5))
    sink = JsonlAuditSink(tmp_path / "audit.jsonl")
    audit = AuditLog([sink])
    await audit.open()
    registry = SessionRegistry()
    await registry.observe(
        session_id="session-nav",
        agent_id="claude-code",
        project="alpha-engine",
        role=Role.NAVIGATOR,
    )
    await registry.observe(
        session_id="session-drv",
        agent_id="claude-code",
        project="alpha-engine",
        role=Role.DRIVER,
    )
    api = FakeTelegramApi()
    runner = FakeRunner(works=works)
    channel = TelegramChannel(
        api=api,
        store=store,
        audit=audit,
        chat_id=CHAT,
        authorized_user_ids=frozenset({APPROVER}),
        poll_retry_seconds=0.01,
        gate=Gate(),
        project="alpha-engine",
        navigator_chat_id=NAV_CHAT,
        driver_chat_id=DRV_CHAT,
        registry=registry,
        runner=runner,
    )
    return channel, api, runner, sink


def typed_in(text: str, chat: str, *, user: str = APPROVER) -> dict:
    return {"message_id": 1, "from": {"id": int(user)}, "chat": {"id": chat}, "text": text}


async def drain() -> None:
    """Let the detached delivery task finish."""
    await asyncio.sleep(0.05)


async def test_typing_in_a_seat_reaches_that_seat_s_session(tmp_path: Path) -> None:
    channel, _, runner, _ = await wired(tmp_path)

    await channel._handle_message(typed_in("run the tests", NAV_CHAT))
    await drain()

    # The message lands in the session itself, not a side conversation, so it
    # is in the history when that session is opened at a desk later.
    assert runner.sent == [("session-nav", "run the tests")]


async def test_stop_ends_the_turn_sent_from_here_and_closes_its_cards(tmp_path: Path) -> None:
    """Sent to the wrong agent: the turn is ended, and a card it left open is
    closed rather than asking about a command nobody is waiting on."""
    channel, api, runner, _ = await wired(tmp_path)
    runner.working.add("session-nav")
    request = await an_approval(channel._store, session_id="session-nav", role=Role.NAVIGATOR)
    await channel.send_approval_request(request)

    await channel._handle_message(typed_in("/stop", NAV_CHAT))

    assert runner.stops == ["session-nav"]
    assert (await channel._store.resolution_of(request.request_id)).decision is Decision.DENY
    assert "⏹ STOPPED" in api.edits[-1]["text"]
    assert "Stopped." in api.sent[-1]["text"]
    assert "1 open card closed" in api.sent[-1]["text"]


async def test_stop_with_nothing_running_says_so(tmp_path: Path) -> None:
    channel, api, runner, _ = await wired(tmp_path)

    await channel._handle_message(typed_in("/stop", NAV_CHAT))

    assert runner.stops == []
    assert "Nothing that can be stopped from here is running" in api.sent[-1]["text"]


async def test_stop_says_when_a_runtime_cannot_be_stopped_yet(tmp_path: Path) -> None:
    channel, api, runner, _ = await wired(tmp_path)
    runner.stop = None
    runner.working.add("session-nav")

    await channel._handle_message(typed_in("/stop", NAV_CHAT))

    assert "cannot be stopped from here yet" in api.sent[-1]["text"]


async def test_stop_says_when_the_turn_ends_later_than_it_was_asked_to(tmp_path: Path) -> None:
    """A runtime that is stopped between two steps has not stopped yet, and its
    cards are still asked about."""
    channel, api, runner, _ = await wired(tmp_path)
    runner.stops_at_next_step = True
    runner.working.add("session-nav")
    request = await an_approval(channel._store, session_id="session-nav", role=Role.NAVIGATOR)
    await channel.send_approval_request(request)

    await channel._handle_message(typed_in("/stop", NAV_CHAT))

    assert runner.stops == ["session-nav"]
    assert "<b>Stopping.</b> The agent's turn ends at its next step" in api.sent[-1]["text"]
    assert await channel._store.resolution_of(request.request_id) is None


async def test_stop_waits_for_a_runtime_that_has_to_ask(tmp_path: Path) -> None:
    """opencode's stop is a call to opencode, and it gets the session's
    directory, which is how opencode tells one project's sessions from another's."""
    channel, api, runner, _ = await wired(tmp_path)
    asked: list[tuple[str, str | None]] = []

    async def stop(session_id: str, cwd: str | None = None) -> bool:
        asked.append((session_id, cwd))
        return True

    runner.stop = stop

    await channel._handle_message(typed_in("/stop", NAV_CHAT))

    assert [session for session, _ in asked] == ["session-nav"]
    assert "Stopped." in api.sent[-1]["text"]


async def test_each_seat_reaches_its_own_session(tmp_path: Path) -> None:
    channel, _, runner, _ = await wired(tmp_path)

    await channel._handle_message(typed_in("navigator work", NAV_CHAT))
    await channel._handle_message(typed_in("driver work", DRV_CHAT))
    await drain()

    assert runner.sent == [("session-nav", "navigator work"), ("session-drv", "driver work")]


async def multi_runtime_wired(tmp_path: Path):
    """A Claude default plus a Codex seat, matching the production shape."""
    from halyard.agents.base import SessionRef
    from halyard.core.gate import Gate
    from halyard.core.registry import SessionRegistry
    from halyard.core.seats import Seat

    sink = JsonlAuditSink(tmp_path / "multi-runtime-audit.jsonl")
    audit = AuditLog([sink])
    await audit.open()
    api = FakeTelegramApi()
    claude = FakeRunner()
    codex = FakeRunner(default_model="gpt-5.6-codex")
    codex.id = "codex"
    codex.sessions["alpha-engine-xdriver"] = SessionRef(
        "codex-session", "alpha-engine-xdriver", "/repo", "gpt-5.6-codex", "high"
    )
    chat = "-100444"
    channel = TelegramChannel(
        api=api,
        store=ApprovalStore(),
        audit=audit,
        chat_id=CHAT,
        authorized_user_ids=frozenset({APPROVER}),
        gate=Gate(),
        project="alpha-engine",
        registry=SessionRegistry(),
        runner=claude,
        runners={"claude-code": claude, "codex": codex},
        seats=[
            Seat(
                label="xdrv",
                runtime="codex",
                session="alpha-engine-xdriver",
                chat=chat,
                role=Role.DRIVER,
            )
        ],
    )
    return channel, api, claude, codex, chat


async def test_a_codex_seat_delivers_with_the_codex_runner(tmp_path: Path) -> None:
    channel, _, claude, codex, chat = await multi_runtime_wired(tmp_path)

    await channel._handle_message(typed_in("continue from Telegram", chat))
    await drain()

    assert claude.sent == []
    assert codex.sent == [("codex-session", "continue from Telegram")]


async def test_a_codex_seat_uses_codex_for_options_and_preferences(tmp_path: Path) -> None:
    channel, api, claude, codex, chat = await multi_runtime_wired(tmp_path)
    codex.options = lambda session_id=None: {
        "model": (("gpt-5.6-codex",), False),
        "effort": (("low", "high", "ultra"), True),
    }

    await channel._handle_message(typed_in("/options", chat))
    assert "codex" in api.sent[-1]["text"]
    assert "ultra" in api.sent[-1]["text"]

    await channel._handle_message(typed_in("/effort ultra", chat))
    assert codex.efforts["codex-session"] == "ultra"
    assert claude.efforts == {}


async def test_delivery_does_not_block_the_caller(tmp_path: Path) -> None:
    channel, _, runner, _ = await wired(tmp_path)
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow(session_id: str, text: str, cwd: str | None = None, when_done=None) -> bool:
        started.set()
        await release.wait()
        return True

    runner.send = slow

    await channel._handle_message(typed_in("something long-running", NAV_CHAT))

    # A turn runs tools, and each one may stop for an approval that arrives as
    # a button press this same loop has to read. Waiting here for the turn would
    # be waiting for an approval that can never be delivered.
    await asyncio.wait_for(started.wait(), timeout=1)
    release.set()


async def test_a_stranger_cannot_type_into_a_session(tmp_path: Path) -> None:
    channel, _, runner, sink = await wired(tmp_path)

    await channel._handle_message(typed_in("do something", NAV_CHAT, user=STRANGER))
    await drain()

    assert runner.sent == []
    assert AuditAction.UNAUTHORIZED_CALLBACK in {r.action for r in await sink.read_all()}


async def test_a_message_is_recorded_without_its_text(tmp_path: Path) -> None:
    channel, _, _, sink = await wired(tmp_path)

    await channel._handle_message(typed_in("a distinctive instruction", NAV_CHAT))
    await drain()

    record = next(r for r in await sink.read_all() if r.action is AuditAction.USER_MESSAGE)
    assert record.session_id == "session-nav"
    assert record.actor == f"tg:{APPROVER}"
    assert record.detail["delivered"] is True
    # Same reasoning as an agent's reply: the chat holds what was said.
    assert "distinctive instruction" not in (tmp_path / "audit.jsonl").read_text()


async def test_a_failed_delivery_says_so(tmp_path: Path) -> None:
    channel, api, _, sink = await wired(tmp_path, works=False)

    await channel._handle_message(typed_in("run the tests", NAV_CHAT))
    await drain()

    assert "did not reach" in api.sent[-1]["text"]
    record = next(r for r in await sink.read_all() if r.action is AuditAction.USER_MESSAGE)
    assert record.detail["delivered"] is False


async def test_a_paused_gate_refuses_to_forward(tmp_path: Path) -> None:
    channel, api, runner, _ = await wired(tmp_path)
    await channel._handle_message(typed("/pause"))
    api.sent.clear()

    await channel._handle_message(typed_in("do something", NAV_CHAT))
    await drain()

    # Pausing means the phone is disconnected in both directions, including
    # this one.
    assert runner.sent == []
    assert "Paused" in api.sent[-1]["text"]


async def test_a_control_plane_without_a_runner_says_why(tmp_path: Path) -> None:
    channel, api, _, _ = await gated(tmp_path)

    await channel._handle_message(typed_in("do something", CHAT))
    await drain()

    # A container has no claude CLI. Better to say that than to fail silently.
    assert "host" in api.sent[-1]["text"]


async def test_commands_are_still_commands(tmp_path: Path) -> None:
    channel, api, runner, _ = await wired(tmp_path)

    await channel._handle_message(typed_in("/status", NAV_CHAT))
    await drain()

    assert runner.sent == []
    assert "Halyard" in api.sent[-1]["text"]


async def test_a_configured_name_finds_the_session_without_any_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The path that matters after a restart, when the registry knows nothing."""
    from halyard.core.gate import Gate
    from halyard.core.registry import SessionRegistry

    root = tmp_path / "projects" / "-repo"
    root.mkdir(parents=True)
    (root / "72704a07-2785-45df-980c-231f318d00c5.jsonl").write_text(
        '{"type":"custom-title","customTitle":"alpha-engine-navigator","sessionId":"x"}\n'
        '{"type":"assistant","cwd":"/repos/alpha-engine","sessionId":"x"}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "halyard.agents.claude_code.sessions.transcript_root", lambda: tmp_path / "projects"
    )

    sink = JsonlAuditSink(tmp_path / "audit.jsonl")
    audit = AuditLog([sink])
    await audit.open()
    api = FakeTelegramApi()
    runner = FakeRunner()
    # The real lookup, because that is what this test is about: a name is
    # addressable from a standing start, out of a transcript on disk. The
    # channel asks its seat's runtime, so the double has to hand that question
    # to the runtime rather than answer it itself.
    from halyard.agents.claude_code import find_session as real_lookup

    runner.resolve = real_lookup
    channel = TelegramChannel(
        api=api,
        store=ApprovalStore(),
        audit=audit,
        chat_id=CHAT,
        authorized_user_ids=frozenset({APPROVER}),
        gate=Gate(),
        project="alpha-engine",
        navigator_chat_id=NAV_CHAT,
        # Deliberately empty: nothing has fired a hook since this came up.
        registry=SessionRegistry(),
        runner=runner,
        session_names={Role.NAVIGATOR: "alpha-engine-navigator"},
    )

    await channel._handle_message(typed_in("summarise where we are", NAV_CHAT))
    await drain()

    # Telling somebody to go run a command somewhere before they can send a
    # message is not an answer, so the name is addressable from a standing start.
    assert runner.sent == [("72704a07-2785-45df-980c-231f318d00c5", "summarise where we are")]
    # And run there, because `--resume` looks for a conversation inside the
    # current project: from anywhere else it reports no such session, even with
    # the transcript sitting on disk.
    assert runner.directories == ["/repos/alpha-engine"]


async def test_chat_says_the_same_thing_explicitly(tmp_path: Path) -> None:
    channel, _, runner, _ = await wired(tmp_path)

    await channel._handle_message(typed_in("/chat run the tests", NAV_CHAT))
    await drain()

    # Needed by anyone who leaves group privacy mode on, where a bot sees only
    # commands.
    assert runner.sent == [("session-nav", "run the tests")]


async def test_chat_without_a_message_explains_itself(tmp_path: Path) -> None:
    channel, api, runner, _ = await wired(tmp_path)

    await channel._handle_message(typed_in("/chat", NAV_CHAT))
    await drain()

    assert runner.sent == []
    assert "Usage" in api.sent[-1]["text"]


# --- knowing what is answering, and whether it is busy -------------------------


async def test_status_shows_what_each_seat_is_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from halyard.agents.claude_code import SessionRef

    channel, api, _runner, _ = await wired(tmp_path)
    channel._session_names = {Role.NAVIGATOR: "nav", Role.DRIVER: "drv"}
    refs = {
        "nav": SessionRef("id-nav", "nav", "/repo", "claude-opus-4-8", "xhigh"),
        "drv": SessionRef("id-drv", "drv", "/repo", "claude-opus-4-8", "low"),
    }
    _runner.sessions = refs

    await channel._handle_message(typed("/status"))

    text = api.sent[-1]["text"]
    # Which model a seat is on is invisible from a phone otherwise, and in a
    # navigator/driver pair the two are deliberately different.
    assert "claude-opus-4-8" in text
    assert "effort xhigh" in text
    assert "effort low" in text


async def test_status_says_when_a_seat_is_mid_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from halyard.agents.claude_code import SessionRef

    channel, api, runner, _ = await wired(tmp_path)
    channel._session_names = {Role.NAVIGATOR: "nav"}
    runner.sessions = {"nav": SessionRef("id-nav", "nav", "/repo", "claude-opus-4-8", "xhigh")}
    runner.working.add("id-nav")

    await channel._handle_message(typed("/status"))

    assert "working" in api.sent[-1]["text"]


async def test_a_message_sent_while_a_turn_is_running_says_it_is_queued(
    tmp_path: Path,
) -> None:
    channel, api, runner, _ = await wired(tmp_path)
    runner.working.add("session-nav")

    await channel._handle_message(typed_in("and another thing", NAV_CHAT))
    await drain()

    # Sends are serialised per session, so this would otherwise sit in silence
    # until the turn ahead of it finished — and silence is what makes people
    # think a message was lost.
    assert "queued" in api.sent[0]["text"]
    assert runner.sent == [("session-nav", "and another thing")]


async def test_a_missing_seat_is_reported_rather_than_hidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    channel, api, runner, _ = await wired(tmp_path)
    channel._session_names = {Role.NAVIGATOR: "a name that is not there"}
    runner.sessions = {}

    await channel._handle_message(typed("/status"))

    # A name copied slightly wrong routes nothing and explains nothing, so the
    # place you go to check has to say it could not find it.
    assert "not found" in api.sent[-1]["text"]


async def test_status_says_which_chat_it_is_and_whose(tmp_path: Path) -> None:
    """A new group's id is what an agent's `chat:` needs, and /status is the one
    place that can say it while Halyard runs."""
    from halyard.core.seats import Seat

    channel, api, _, _ = await wired(tmp_path)
    channel._seats = [Seat("nav", "claude-code", "session-nav", NAV_CHAT, Role.NAVIGATOR)]

    await channel._handle_message(typed_in("/status", NAV_CHAT))
    owned = api.sent[-1]["text"]
    await channel._handle_message(typed_in("/status", "-1009999999999"))
    new = api.sent[-1]["text"]
    await channel._handle_message(typed_in("/status", CHAT))
    default = api.sent[-1]["text"]

    assert f"This chat: <code>{NAV_CHAT}</code> — nav's." in owned
    assert "no agent speaks here" in new and 'chat: "-1009999999999"' in new
    assert "the default group" in default


async def test_status_says_when_two_agents_share_a_chat(tmp_path: Path) -> None:
    """A typed message reaches only the first of them, which nothing else says."""
    from halyard.core.seats import Seat

    channel, api, _, _ = await wired(tmp_path)
    channel._seats = [
        Seat("dev", "claude-code", "session-nav", NAV_CHAT, None),
        Seat("other", "codex", "session-drv", NAV_CHAT, None),
    ]

    await channel._handle_message(typed_in("/status", NAV_CHAT))

    assert "dev, other all speak here, and a typed message reaches only dev" in api.sent[-1]["text"]


async def test_the_bot_answers_in_the_chat_that_asked(tmp_path: Path) -> None:
    channel, api, _, _ = await wired(tmp_path)

    await channel._handle_message(typed_in("/status", DRV_CHAT))

    # Ask in the driver group and the reply used to appear in a private chat
    # with the bot, which reads exactly like the message having been lost.
    assert api.sent[-1]["chat_id"] == DRV_CHAT


async def test_a_queued_notice_lands_where_the_message_was_typed(tmp_path: Path) -> None:
    channel, api, runner, _ = await wired(tmp_path)
    runner.working.add("session-nav")

    await channel._handle_message(typed_in("another thing", NAV_CHAT))
    await drain()

    assert api.sent[0]["chat_id"] == NAV_CHAT


async def test_a_reply_stays_in_its_forum_topic(tmp_path: Path) -> None:
    channel, api, _, _ = await wired(tmp_path)
    message = typed_in("/status", NAV_CHAT)
    message["message_thread_id"] = 12

    await channel._handle_message(message)

    assert api.sent[-1]["message_thread_id"] == 12


# --- choosing what answers ----------------------------------------------------


async def test_model_can_be_set_from_the_chat(tmp_path: Path) -> None:
    channel, api, runner, _ = await wired(tmp_path)

    await channel._handle_message(typed_in("/model claude-sonnet-5", NAV_CHAT))

    assert runner.models["session-nav"] == "claude-sonnet-5"
    assert "claude-sonnet-5" in api.sent[-1]["text"]


async def test_effort_can_be_set_from_the_chat(tmp_path: Path) -> None:
    channel, _, runner, _ = await wired(tmp_path)

    await channel._handle_message(typed_in("/effort low", DRV_CHAT))

    assert runner.efforts["session-drv"] == "low"


async def test_each_seat_keeps_its_own_choice(tmp_path: Path) -> None:
    channel, _, runner, _ = await wired(tmp_path)

    await channel._handle_message(typed_in("/effort xhigh", NAV_CHAT))
    await channel._handle_message(typed_in("/effort low", DRV_CHAT))

    # The point of a navigator and a driver is that they are not the same.
    assert runner.efforts["session-nav"] == "xhigh"
    assert runner.efforts["session-drv"] == "low"


@pytest.mark.parametrize("value", ["default", "clear", "reset"])
async def test_a_choice_can_be_given_back(tmp_path: Path, value: str) -> None:
    channel, _, runner, _ = await wired(tmp_path)
    await channel._handle_message(typed_in("/model claude-sonnet-5", NAV_CHAT))

    await channel._handle_message(typed_in(f"/model {value}", NAV_CHAT))

    assert runner.models.get("session-nav") is None


async def test_an_effort_can_be_given_back(tmp_path: Path) -> None:
    """Its card has a button for it, whatever the levels are."""
    channel, api, runner, _ = await wired(tmp_path)
    await channel._handle_message(typed_in("/effort low", NAV_CHAT))

    await channel._handle_message(typed_in("/effort default", NAV_CHAT))

    assert runner.efforts.get("session-nav") is None
    assert "Cleared" in api.sent[-1]["text"]


async def test_a_model_without_levels_says_so_rather_than_its_runtime(tmp_path: Path) -> None:
    channel, api, runner, _ = await wired(tmp_path)
    everything = runner.options()
    runner.options = lambda session_id=None: (
        everything if session_id is None else {"model": everything["model"]}
    )

    await channel._handle_message(typed_in("/effort low", NAV_CHAT))

    assert runner.efforts == {}
    assert "No <b>effort</b> to choose here" in api.sent[-1]["text"]


async def test_a_nonsense_effort_is_refused_before_it_costs_a_turn(tmp_path: Path) -> None:
    channel, api, runner, _ = await wired(tmp_path)

    await channel._handle_message(typed_in("/effort enormous", NAV_CHAT))

    # A closed set, so a typo is caught here rather than by a turn that fails a
    # minute later.
    assert runner.efforts.get("session-nav") is None
    assert "low medium high" in api.sent[-1]["text"]


# --- long replies stay readable ----------------------------------------------


async def test_a_long_reply_is_split_across_messages(tmp_path: Path) -> None:
    channel, api, _, _ = await wired(tmp_path)
    reply = "\n".join(f"line {n} of a long answer" for n in range(600))

    await channel.send_message("session-nav", reply, Role.NAVIGATOR)

    # Not a .txt: on a phone that has to be tapped, downloaded and opened, and
    # reading the reply where it lands is the entire point.
    assert api.documents == []
    assert len(api.sent) > 1
    assert all(len(m["text"]) <= cards.MESSAGE_LIMIT for m in api.sent)
    assert "(1/" in api.sent[0]["text"]


async def test_a_short_reply_is_one_message_with_no_marker(tmp_path: Path) -> None:
    channel, api, _, _ = await wired(tmp_path)

    await channel.send_message("session-nav", "done", Role.NAVIGATOR)

    assert len(api.sent) == 1
    assert api.sent[0]["text"] == "done"


async def test_a_reply_that_looks_like_markup_survives(tmp_path: Path) -> None:
    channel, api, _, _ = await wired(tmp_path)

    await channel.send_message("session-nav", "wrap it in a <div> & move on", Role.NAVIGATOR)

    # Sent as HTML, an agent mentioning a tag makes Telegram refuse the whole
    # message — and the reply disappears with only a log line to show for it.
    assert "&lt;div&gt;" in api.sent[0]["text"]
    assert "&amp;" in api.sent[0]["text"]


def test_splitting_prefers_line_boundaries() -> None:
    text = "\n".join("x" * 100 for _ in range(100))

    chunks = cards.split_for_telegram(text, limit=1000)

    assert len(chunks) > 1
    # A code block cut mid-token is harder to read than one cut between lines.
    assert all(not c.startswith("x" * 100 + "x") for c in chunks)
    assert "".join(c.replace("\n", "") for c in chunks) == text.replace("\n", "")


def test_a_single_enormous_line_is_still_sent() -> None:
    chunks = cards.split_for_telegram("y" * 5000, limit=1000)

    # Cut anyway: the alternative is not sending it.
    assert len(chunks) == 5
    assert all(len(c) <= 1000 for c in chunks)


async def test_options_lists_what_the_runtime_accepts(tmp_path: Path) -> None:
    """One question, everything answerable.

    Asked from a phone, where the alternative is guessing and paying a round
    trip for each wrong guess.
    """
    channel, api, _, _ = await wired(tmp_path)

    await channel._handle_message(typed_in("/options", NAV_CHAT))

    text = api.sent[-1]["text"]
    assert "claude-code" in text
    for value in ("opus", "haiku", "low", "max"):
        assert value in text


async def test_options_says_which_values_are_only_a_hint(tmp_path: Path) -> None:
    """A model that shipped this morning is not on any list written before it.

    Printing the models as if they were the whole set would make a working
    name look unavailable, which is the failure this command exists to avoid.
    """
    channel, api, _, _ = await wired(tmp_path)

    await channel._handle_message(typed_in("/options", NAV_CHAT))

    text = api.sent[-1]["text"]
    assert "passed through" in text
    # Said about models, which are open, and not about effort, which is not.
    assert text.count("passed through") == 1


async def test_options_comes_from_the_runtime_not_from_this_module(tmp_path: Path) -> None:
    """A second runtime — Codex, whatever follows — needs no change here."""
    channel, api, runner, _ = await wired(tmp_path)
    runner.id = "codex"
    runner.options = lambda session_id=None: {"model": (("gpt-nitro",), True)}

    await channel._handle_message(typed_in("/options", NAV_CHAT))

    text = api.sent[-1]["text"]
    assert "codex" in text
    assert "gpt-nitro" in text
    assert "passed through" not in text


async def test_clearing_a_model_restores_session_inheritance(tmp_path: Path) -> None:
    channel, api, _, _ = await wired(tmp_path)

    await channel._handle_message(typed_in("/model opus", NAV_CHAT))
    await channel._handle_message(typed_in("/model default", NAV_CHAT))

    text = api.sent[-1]["text"]
    assert "resumed session/runtime" in text


async def test_status_says_when_phone_turns_inherit_the_session(
    tmp_path: Path, monkeypatch
) -> None:
    from halyard.agents.claude_code import SessionRef

    channel, api, _runner, _ = await wired(tmp_path)
    channel._session_names = {Role.NAVIGATOR: "nav"}
    _runner.sessions = {
        "nav": SessionRef("session-nav", "nav", "/repo", "claude-opus-4-8", "xhigh")
    }

    await channel._handle_message(typed_in("/status", NAV_CHAT))

    text = api.sent[-1]["text"]
    assert "claude-opus-4-8" in text
    assert "at the desk" in text
    assert "from here" in text
    assert "inherits the session/runtime" in text


async def test_effort_is_validated_against_the_runtime_not_a_hardcoded_list(tmp_path) -> None:
    """The channel must not carry one runtime's constants.

    It imported Claude Code's EFFORT_LEVELS and checked against that, so a
    runtime with a different set — Codex has an `ultra` on some models and no
    `max` on others — would have had valid input refused by the chat layer.
    """
    channel, api, runner, _ = await wired(tmp_path)
    runner.options = lambda session_id=None: {
        "effort": (("gentle", "fierce"), True),
        "model": ((), False),
    }

    await channel._handle_message(typed_in("/effort fierce", NAV_CHAT))
    assert runner.efforts["session-nav"] == "fierce"

    await channel._handle_message(typed_in("/effort xhigh", NAV_CHAT))
    assert runner.efforts["session-nav"] == "fierce"
    assert "gentle fierce" in api.sent[-1]["text"]


async def test_an_unenforced_choice_is_passed_through(tmp_path) -> None:
    """A model list is a hint. Refusing a name released this morning because it
    is absent from a list written months ago is worse than letting the runtime
    answer for itself."""
    channel, _, runner, _ = await wired(tmp_path)
    runner.options = lambda session_id=None: {
        "model": (("opus", "haiku"), False),
        "effort": ((), True),
    }

    await channel._handle_message(typed_in("/model something-brand-new", NAV_CHAT))

    assert runner.models["session-nav"] == "something-brand-new"


# --- the bot-self regression ------------------------------------------------
#
# Adding Codex sent every message to the bot's own chat instead of the seat's
# group, twice over: routing went by role, which no longer identifies a seat
# once two drivers exist, and the session name that does identify it was not
# passed down the relay. Both were fixed by hand and neither had a test, so the
# next refactor would have quietly done it again. These are that test.


FOUR_SEATS_ENV = {
    "HALYARD_SEATS": "nav,drv,xnav,xdrv",
    "HALYARD_SEAT_NAV": "runtime=claude-code session=claude-nav chat=-2001 role=navigator",
    "HALYARD_SEAT_DRV": "runtime=claude-code session=claude-drv chat=-2002 role=driver",
    "HALYARD_SEAT_XNAV": "runtime=codex session=codex-nav chat=-2003 role=navigator",
    "HALYARD_SEAT_XDRV": "runtime=codex session=codex-drv chat=-2004 role=driver",
}


async def four_seats(tmp_path: Path):
    from halyard.core.seats import from_environment

    store = ApprovalStore(ttl=timedelta(minutes=5))
    audit = AuditLog([JsonlAuditSink(tmp_path / "audit.jsonl")])
    await audit.open()
    api = FakeTelegramApi()
    channel = TelegramChannel(
        api=api,
        store=store,
        audit=audit,
        # A distinct default, so "landed in the default chat" is unmistakable:
        # it is the one destination none of the four seats owns.
        chat_id="-9999-DEFAULT",
        authorized_user_ids=frozenset({APPROVER}),
        seats=from_environment(FOUR_SEATS_ENV),
    )
    return channel, api, store


SEAT_CASES = [
    ("claude-nav", "claude-code", Role.NAVIGATOR, "-2001"),
    ("claude-drv", "claude-code", Role.DRIVER, "-2002"),
    ("codex-nav", "codex", Role.NAVIGATOR, "-2003"),
    ("codex-drv", "codex", Role.DRIVER, "-2004"),
]


@pytest.mark.parametrize(("session_name", "agent_id", "role", "chat"), SEAT_CASES)
async def test_a_card_never_lands_in_the_bots_own_chat(
    tmp_path: Path, session_name: str, agent_id: str, role: Role, chat: str
) -> None:
    """The regression, from the approval-card side.

    Two seats share the role `driver`; only the session name and the runtime
    tell a Claude card from a Codex one. A card that cannot be placed falls to
    the default chat, which is the bot talking to itself — the exact symptom.
    """
    channel, api, store = await four_seats(tmp_path)
    request = await an_approval(store, agent_id=agent_id, role=role, session_name=session_name)

    await channel.send_approval_request(request)

    assert api.sent[0]["chat_id"] == chat
    assert api.sent[0]["chat_id"] != "-9999-DEFAULT"


@pytest.mark.parametrize(("session_name", "agent_id", "role", "chat"), SEAT_CASES)
async def test_a_reply_never_lands_in_the_bots_own_chat(
    tmp_path: Path, session_name: str, agent_id: str, role: Role, chat: str
) -> None:
    """The same regression from the relay side, which is where it actually bit.

    The relay has to carry the session name all the way to the channel; the bug
    was that it passed only the role, so every reply from either driver went to
    the default chat.
    """
    channel, api, _ = await four_seats(tmp_path)

    await channel.send_message(
        session_name, "done", None, agent_id=agent_id, session_name=session_name
    )

    assert api.sent[0]["chat_id"] == chat
    assert api.sent[0]["chat_id"] != "-9999-DEFAULT"


async def test_the_two_codex_seats_do_not_collapse_into_one(tmp_path: Path) -> None:
    """A Codex navigator and a Codex driver share a runtime and differ only by
    session. If routing ignored the session they would both answer to whichever
    seat it checked first."""
    channel, api, _ = await four_seats(tmp_path)

    await channel.send_message(
        "codex-nav", "a", Role.NAVIGATOR, agent_id="codex", session_name="codex-nav"
    )
    await channel.send_message(
        "codex-drv", "b", Role.DRIVER, agent_id="codex", session_name="codex-drv"
    )

    assert [m["chat_id"] for m in api.sent] == ["-2003", "-2004"]


async def test_one_name_in_two_runtimes_routes_by_runtime(tmp_path: Path) -> None:
    """The defect this is a regression for, and it is the ordinary case.

    A person who names two seats for one job names them the same thing:
    `alpha-engine-driver` was a Claude Code session *and* an Antigravity
    conversation at once. Routing matched the bare name, took the first seat
    listed, and delivered Antigravity's reply into the Claude driver's group —
    with nothing in the message saying it had gone to the wrong runtime.

    A session address is `(runtime, session_id)`, never a bare id. That rule was
    already written down in this repository, from the Codex postmortem, and this
    is the path that did not follow it.
    """
    from halyard.core.seats import Seat

    channel, api, _ = await routed(tmp_path)
    channel._seats = [
        Seat("drv", "claude-code", "alpha-engine-driver", DRV_CHAT, Role.DRIVER),
        Seat("gdrv", "antigravity", "alpha-engine-driver", "-1004444444444", Role.DRIVER),
    ]

    await channel.send_message(
        "conv-1",
        "done",
        Role.DRIVER,
        agent_id="antigravity",
        session_name="alpha-engine-driver",
    )

    assert api.sent[0]["chat_id"] == "-1004444444444"


async def test_the_claude_seat_of_that_pair_still_routes_to_its_own_group(tmp_path: Path) -> None:
    """Asserted beside it: a fix that sent everything to the *other* runtime
    would satisfy the test above perfectly well."""
    from halyard.core.seats import Seat

    channel, api, _ = await routed(tmp_path)
    channel._seats = [
        Seat("drv", "claude-code", "alpha-engine-driver", DRV_CHAT, Role.DRIVER),
        Seat("gdrv", "antigravity", "alpha-engine-driver", "-1004444444444", Role.DRIVER),
    ]

    await channel.send_message(
        "session-1",
        "done",
        Role.DRIVER,
        agent_id="claude-code",
        session_name="alpha-engine-driver",
    )

    assert api.sent[0]["chat_id"] == DRV_CHAT


async def test_a_failed_delivery_says_why_on_the_phone(tmp_path: Path, monkeypatch) -> None:
    """The reason the machine printed, carried to the person who asked.

    A Mac mini's `claude` CLI answered "Not logged in · Please run /login" and
    Halyard said to check the control plane's log — which is on the machine
    they had walked away from. The CLI writes that line to stdout, and the
    runner was reading only stderr, so the log said `failed (exit 1):` with
    nothing after the colon.
    """
    channel, api, _ = await routed(tmp_path)

    class Refuses:
        id = "claude-code"

        def last_error(self, _session_id):
            return "Not logged in · Please run /login"

        async def send(self, *_args, **_kwargs):
            return False

    await channel._deliver(
        _SessionTarget("s-1", "alpha-engine", None, Refuses()), "go", "tg:1", DRV_CHAT
    )

    said = api.sent[-1]["text"]
    assert "Not logged in" in said
    assert "s-1" in said


async def test_a_failure_with_no_output_says_that_instead(tmp_path: Path, monkeypatch) -> None:
    """Silence is a finding too, and must not be reported as a blank reason."""
    channel, api, _ = await routed(tmp_path)

    class Silent:
        id = "codex"

        def last_error(self, _session_id):
            return None

        async def send(self, *_args, **_kwargs):
            return False

    await channel._deliver(
        _SessionTarget("s-2", "alpha-engine", None, Silent()), "go", "tg:1", DRV_CHAT
    )

    assert "Nothing was printed" in api.sent[-1]["text"]


async def test_a_turn_that_stops_after_it_arrived_is_not_called_undelivered(
    tmp_path: Path, monkeypatch
) -> None:
    """The two failures used to share one sentence, and it was the wrong one.

    Measured: a forwarded message reached the navigator, the session worked on
    it for fifteen minutes, and the timeout killed it. What arrived on the
    phone was "That did not reach ed774cad-…", which sent the person looking at
    the feature they had just used rather than at the clock.
    """
    channel, api, runner, _ = await wired(tmp_path)

    await channel._handle_message(typed_in("carry on", NAV_CHAT))
    await drain()
    before = len(api.sent)

    await runner.stopped_afterwards("usage limit reached; resets at 4:26 PM")

    said = api.sent[-1]["text"]
    assert len(api.sent) == before + 1, "nothing was said until the turn actually stopped"
    assert "did not reach" not in said
    assert "stopped" in said
    assert "resets at 4:26 PM" in said


# --- the command list Telegram shows ------------------------------------------


async def test_the_commands_are_registered_on_start(tmp_path: Path) -> None:
    """Without this the bot still answers everything — Telegram does not need
    telling what a bot understands. What it changes is that typing `/` produces
    a menu instead of nothing, which on a phone is the difference between
    picking a command and remembering it."""
    channel, api, _ = await routed(tmp_path)
    await channel.start()
    await channel.stop()

    assert api.commands, "nothing was published"
    # The built-in ones, and whatever prompts are configured beside them. One
    # list feeds both this menu and `/help`, so a prompt that appears in one
    # and not the other is not a shape this can get into.
    assert {name for name, _ in api.commands} == {name for name, _ in channel._menu()}
    assert {name for name, _ in adapter.COMMANDS} <= {name for name, _ in api.commands}


async def test_the_help_text_lists_exactly_those(tmp_path: Path) -> None:
    """One list, because there were two: a hand-written `/help` and nothing
    registered at all. Two lists drift, and the one that drifts is the one
    nobody re-reads."""
    channel, api, _ = await routed(tmp_path)

    await channel._handle_message(typed_in("/help", DRV_CHAT))

    said = api.sent[-1]["text"]
    for name, description in adapter.COMMANDS:
        assert f"/{name} — {description}" in said


def test_to_answers_when_typed_but_is_off_the_menu() -> None:
    """A transition does from the menu what `/to` did, and one fewer button on a
    phone is worth more than a second way to the same place. Typed, `/to` still
    answers — so a prompt still cannot take its name."""
    listed = {name for name, _ in adapter.COMMANDS}

    assert "to" not in listed
    assert "forward" in listed
    assert "to" in adapter.reserved_names()


async def test_the_simple_menu_is_short_and_help_still_lists_everything(
    tmp_path: Path,
) -> None:
    """A first setup does not need twenty commands on a phone. Off the menu is
    not gone: every command answers when typed, and `/help` names them all."""
    channel, api, _ = await routed(tmp_path)
    channel._menu_kind = "simple"
    await channel.start()
    await channel.stop()

    await channel._handle_message(typed_in("/help", DRV_CHAT))

    assert [name for name, _ in api.commands] == list(adapter.SIMPLE)
    for name in ("transition", "command", "label", "status", "model", "actions"):
        assert f"/{name} — " in api.sent[-1]["text"]


def test_an_unknown_menu_is_the_full_one() -> None:
    from halyard.core.approvals import ApprovalStore as Store

    channel = adapter.TelegramChannel(
        api=FakeTelegramApi(),
        store=Store(ttl=timedelta(minutes=5)),
        audit=AuditLog([]),
        chat_id=CHAT,
        authorized_user_ids=frozenset({APPROVER}),
        menu="tiny",
    )

    assert channel._menu_kind == "full"


def test_the_card_commands_are_names_a_prompt_cannot_take() -> None:
    assert {"actions", "agent", "prompts"} <= set(adapter.reserved_names())


async def test_a_refused_registration_does_not_stop_the_gate(tmp_path: Path) -> None:
    """Trading the thing for the label on it. The bot answers every command
    whether Telegram knows about them or not."""
    channel, api, _ = await routed(tmp_path)

    async def refuse(_commands):
        raise RuntimeError("Bad Request: too many commands")

    api.set_my_commands = refuse

    await channel.start()
    await channel.stop()

    assert channel._poller is None, "started and stopped cleanly"


# --- sending to a seat that is not this one -----------------------------------


async def with_two_seats(tmp_path: Path):
    from halyard.core.seats import Seat

    channel, api, _ = await routed(tmp_path)
    channel._seats = [
        Seat("drv", "claude-code", "alpha-driver", DRV_CHAT, Role.DRIVER),
        Seat("xnav", "codex", "alpha-xnav", "-1003333333333", Role.NAVIGATOR),
    ]
    return channel, api


async def test_a_message_can_be_aimed_at_another_seat(tmp_path: Path) -> None:
    """Eight groups is what a person ends up with — a navigator and a driver
    per runtime, per machine. Handing a question to a different agent meant
    finding its group and retyping the question in it."""
    channel, api = await with_two_seats(tmp_path)

    await channel._handle_message(typed_in("/to xnav look at the failing test", DRV_CHAT))

    # The seat's own chat gets the message, not the one it was typed in.
    assert any(sent["chat_id"] == "-1003333333333" for sent in api.sent)


async def test_the_chat_it_was_typed_in_is_told_where_it_went(tmp_path: Path) -> None:
    """The person sending it is not looking at the seat they sent it to."""
    channel, api = await with_two_seats(tmp_path)

    await channel._handle_message(typed_in("/to xnav carry on", DRV_CHAT))

    here = [sent for sent in api.sent if sent["chat_id"] == DRV_CHAT]
    assert any("xnav" in sent["text"] for sent in here)


async def test_the_receiving_chat_says_where_it_came_from(tmp_path: Path) -> None:
    """A seat's conversation should not acquire a message from nowhere."""
    channel, api = await with_two_seats(tmp_path)

    await channel._handle_message(typed_in("/to xnav carry on", DRV_CHAT))

    there = [sent for sent in api.sent if sent["chat_id"] == "-1003333333333"]
    assert any("via another chat" in sent["text"] for sent in there)


async def test_an_unknown_seat_answers_with_the_list(tmp_path: Path) -> None:
    """The moment you need the list is the moment you got the name wrong, so
    it arrives then rather than behind a second command."""
    channel, api = await with_two_seats(tmp_path)

    await channel._handle_message(typed_in("/to nope hello", DRV_CHAT))

    said = api.sent[-1]["text"]
    assert "No agent called" in said
    assert "xnav" in said and "drv" in said


async def test_naming_a_seat_without_a_message_asks_for_one(tmp_path: Path) -> None:
    """Half a command is not an instruction to guess at the other half — but it
    is enough to ask the other half for, with the reply box already open."""
    channel, api = await with_two_seats(tmp_path)

    await channel._handle_message(typed_in("/to xnav", DRV_CHAT))

    assert api.sent[-1]["text"].startswith("Send what to xnav?")
    # No forced reply. An unanswered one leaves the box open and Telegram
    # keeps offering it — reported as surviving both closing it and
    # restarting the client.
    assert "force_reply" not in (api.sent[-1].get("reply_markup") or {})


async def test_answering_that_question_sends_it(tmp_path: Path) -> None:
    """`force_reply` is what makes this stateless: the answer arrives with the
    question attached, and the question is the only place the seat was written
    down."""
    channel, api = await with_two_seats(tmp_path)

    await channel._handle_message(replying("look at this", "Send what to xnav?", DRV_CHAT))

    there = [sent for sent in api.sent if sent["chat_id"] == "-1003333333333"]
    assert any("look at this" in sent["text"] for sent in there)


async def test_a_bare_to_offers_the_seats(tmp_path: Path) -> None:
    """Two taps and no memory: which seat, then what to send."""
    channel, api = await with_two_seats(tmp_path)

    await channel._handle_message(typed_in("/to", DRV_CHAT))

    keyboard = api.sent[-1].get("reply_markup")
    # Not `drv`, whose chat this is: that would be typing here with extra steps.
    assert [b["text"] for b in keyboard["inline_keyboard"][0]] == ["xnav"]


async def test_plain_text_that_answers_nothing_still_goes_to_this_seat(tmp_path: Path) -> None:
    """A message that is not answering one of those questions is what it always
    was: a message to the seat that owns this chat."""
    channel, api = await with_two_seats(tmp_path)

    await channel._handle_message(replying("carry on", "some other message", DRV_CHAT))

    assert not any(sent["chat_id"] == "-1003333333333" for sent in api.sent)


async def test_plain_text_still_goes_to_this_chats_own_seat(tmp_path: Path) -> None:
    """The property worth protecting: this adds a second way in and changes
    nothing about the first."""
    channel, api = await with_two_seats(tmp_path)

    await channel._handle_message(typed_in("just carry on", DRV_CHAT))

    assert not any(sent["chat_id"] == "-1003333333333" for sent in api.sent)


# --- picking a model or an effort without typing it ---------------------------


async def choosing(tmp_path: Path, *, allowed=("flash_lite", "flash", "pro")):
    """A chat whose seat's runtime offers a closed set to pick from."""
    channel, api, _ = await routed(tmp_path)

    class Offering:
        id = "antigravity"

        def options(self, _session_id=None):
            return {"model": (allowed, False), "effort": ((), True)}

        def preferences(self, _session_id):
            return None, None

        def set_model(self, session_id, value):
            self.set = (session_id, value)

        set_effort = set_model

        def resolve(self, _name):
            return None

    from halyard.core.seats import Seat

    runner = Offering()
    channel._runners = {"antigravity": runner}
    channel._runner = runner
    channel._seats = [Seat("drv", "antigravity", "a-conversation", DRV_CHAT, Role.DRIVER)]

    class Resolves:
        session_id = "a-conversation"
        cwd = None
        model = None
        effort = None
        named_by_a_person = True

    runner.resolve = lambda _name: Resolves()
    return channel, api, runner


async def test_asking_without_a_value_offers_the_ones_it_accepts(tmp_path: Path) -> None:
    """The list is already known — the runtime is asked for it — and typing a
    name out on a phone to pick from three is work nobody needs to do."""
    channel, api, _ = await choosing(tmp_path)

    await channel._handle_message(typed_in("/model", DRV_CHAT))

    keyboard = api.sent[-1].get("reply_markup")
    assert keyboard is not None
    assert [b["text"] for b in keyboard["inline_keyboard"][0]] == ["flash_lite", "flash", "pro"]


async def test_an_empty_set_offers_no_keyboard(tmp_path: Path) -> None:
    """Antigravity has no notion of reasoning effort. A keyboard with no keys
    would suggest the question failed rather than that the answer is none."""
    channel, api, _ = await choosing(tmp_path)

    await channel._handle_message(typed_in("/effort", DRV_CHAT))

    assert api.sent[-1].get("reply_markup") is None


async def test_pressing_one_sets_it(tmp_path: Path) -> None:
    channel, _api, runner = await choosing(tmp_path)

    await channel._handle_callback(
        {
            "id": "q1",
            "from": {"id": int(APPROVER)},
            "message": {"chat": {"id": DRV_CHAT}},
            "data": "hc:model:pro",
        }
    )

    assert runner.set[1] == "pro"


async def test_a_stranger_cannot_press_it(tmp_path: Path) -> None:
    """Setting the model for a seat is not an approval, but it is still an
    action on somebody else's session — and the button is visible to a whole
    group."""
    channel, _api, runner = await choosing(tmp_path)

    await channel._handle_callback(
        {
            "id": "q1",
            "from": {"id": 999999},
            "message": {"chat": {"id": DRV_CHAT}},
            "data": "hc:model:pro",
        }
    )

    assert not hasattr(runner, "set")


async def test_an_approval_button_is_not_read_as_a_choice(tmp_path: Path) -> None:
    """Two prefixes, kept apart. An approval carries a nonce because it answers
    a question that must not be answerable twice; a preference has no such
    state and must not borrow that machinery."""
    from halyard.channels.telegram import cards

    assert cards.parse_choice_data("hf:handle:nonce:allow") is None
    assert cards.parse_callback_data("hc:model:pro") is None


# --- handing a message over without retyping it -------------------------------


def replying(text: str, to: str, chat: str, *, message_id: int = 7) -> dict:
    """A `/to …` sent as a reply to a message somebody wants handed over."""
    return {
        "message_id": 9,
        "from": {"id": int(APPROVER)},
        "chat": {"id": chat},
        "text": text,
        "reply_to_message": {"message_id": message_id, "text": to},
    }


async def test_replying_to_a_message_sends_that_message(tmp_path: Path) -> None:
    """The natural gesture for "this one, over there", and the text never has
    to be retyped — Telegram already carries it."""
    channel, api = await with_two_seats(tmp_path)

    await channel._handle_message(
        replying("/to xnav", "the failing test is in test_wiring", DRV_CHAT)
    )

    there = [sent for sent in api.sent if sent["chat_id"] == "-1003333333333"]
    assert any("the failing test is in test_wiring" in sent["text"] for sent in there)


async def test_what_was_typed_beats_what_was_replied_to(tmp_path: Path) -> None:
    """Somebody who wrote out a message meant that one. Sending the other
    instead would be the worst kind of helpful."""
    channel, api = await with_two_seats(tmp_path)

    await channel._handle_message(
        replying("/to xnav actually look at this", "the old thing", DRV_CHAT)
    )

    there = [sent for sent in api.sent if sent["chat_id"] == "-1003333333333"]
    assert any("actually look at this" in sent["text"] for sent in there)
    assert not any("the old thing" in sent["text"] for sent in there)


async def test_a_reply_without_a_seat_offers_the_buttons(tmp_path: Path) -> None:
    """The text is known and the seat is not — the one case a button can
    finish on its own, because nothing has to be remembered between the press
    and the message."""
    channel, api = await with_two_seats(tmp_path)

    await channel._handle_message(replying("/to", "hand this over", DRV_CHAT, message_id=42))

    last = api.sent[-1]
    assert [b["text"] for b in last["reply_markup"]["inline_keyboard"][0]] == ["xnav"]
    # Attached to the message that holds the text, so the press can read it
    # back exactly rather than from the shortened preview.
    assert last["reply_to_message_id"] == 42


async def test_pressing_a_seat_sends_the_message_it_hangs_off(tmp_path: Path) -> None:
    channel, api = await with_two_seats(tmp_path)

    await channel._handle_callback(
        {
            "id": "q1",
            "from": {"id": int(APPROVER)},
            "message": {
                "chat": {"id": DRV_CHAT},
                "reply_to_message": {"text": "hand this over"},
            },
            "data": "hc:to:xnav",
        }
    )

    there = [sent for sent in api.sent if sent["chat_id"] == "-1003333333333"]
    assert any("hand this over" in sent["text"] for sent in there)


async def test_a_press_with_nothing_to_carry_asks_for_it(tmp_path: Path) -> None:
    """The seat was picked from a bare `/to`, so there is no message yet —
    which is a question to ask, not an error."""
    channel, api = await with_two_seats(tmp_path)

    await channel._handle_callback(
        {
            "id": "q1",
            "from": {"id": int(APPROVER)},
            "message": {"chat": {"id": DRV_CHAT}},
            "data": "hc:to:xnav",
        }
    )

    assert api.sent[-1]["text"].startswith("Send what to xnav?")
    assert not any(sent["chat_id"] == "-1003333333333" for sent in api.sent)


async def test_the_list_is_written_to_every_scope_that_can_shadow_it(tmp_path: Path) -> None:
    """Telegram shows the narrowest scope that has a list, and a person is
    almost always an administrator of the groups they made.

    Measured on a live bot, twice. Writing the default fixed nothing, because
    `all_group_chats` held an older list. Writing two of the three fixed
    nothing either, because `all_chat_administrators` is narrower than both and
    was the one left out — so a command answered when typed and never appeared
    in the menu.
    """
    from halyard.channels.telegram.api import TelegramApi

    written: list[dict | None] = []

    class Recording(TelegramApi):
        def __init__(self) -> None: ...

        async def _call(self, method: str, **payload):
            if method == "setMyCommands":
                written.append(payload.get("scope"))
            return {}

    await Recording().set_my_commands((("chat", "x"),))

    kinds = {scope["type"] if scope else "default" for scope in written}
    assert kinds == {
        "default",
        "all_private_chats",
        "all_group_chats",
        "all_chat_administrators",
    }


async def test_a_picked_seat_holds_even_when_the_reply_is_not_attached(tmp_path: Path) -> None:
    """`force_reply` only *asks* the client to attach the question, and a client
    that does not is indistinguishable from somebody talking to this chat.

    Twice, measured live, that sent a message to the seat that owns the chat
    instead of the one that had just been picked — the agent got a question
    meant for somebody else and said so. So the seat is held for a few minutes
    as well, and either signal is enough.
    """
    channel, api = await with_two_seats(tmp_path)

    await channel._handle_message(typed_in("/to xnav", DRV_CHAT))
    # No `reply_to_message`: exactly what arrives when the box never opened.
    await channel._handle_message(typed_in("look at this", DRV_CHAT))

    assert any("sent to <b>xnav</b>" in sent["text"] for sent in api.sent)


async def test_a_held_seat_covers_one_message_and_no_more(tmp_path: Path) -> None:
    """A tap redirects the sentence it was made for. If it kept redirecting,
    one press would quietly move a whole conversation somewhere else."""
    channel, api = await with_two_seats(tmp_path)

    await channel._handle_message(typed_in("/to xnav", DRV_CHAT))
    await channel._handle_message(typed_in("look at this", DRV_CHAT))
    api.sent.clear()
    await channel._handle_message(typed_in("and this stays here", DRV_CHAT))

    assert not any("sent to <b>xnav</b>" in sent["text"] for sent in api.sent)


async def test_a_command_drops_a_seat_nobody_finished_picking(tmp_path: Path) -> None:
    """Typing a command instead of the sentence means it never came, and a
    hand-off left lying around would attach itself to something said later."""
    channel, api = await with_two_seats(tmp_path)

    await channel._handle_message(typed_in("/to xnav", DRV_CHAT))
    await channel._handle_message(typed_in("/status", DRV_CHAT))
    api.sent.clear()
    await channel._handle_message(typed_in("unrelated", DRV_CHAT))

    assert not any("sent to <b>xnav</b>" in sent["text"] for sent in api.sent)


async def test_a_held_seat_belongs_to_the_person_who_picked_it(tmp_path: Path) -> None:
    """In a group, somebody else typing must not be swept into a hand-off they
    did not ask for."""
    channel, api = await with_two_seats(tmp_path)
    # Authorized too, so this asserts about the hand-off rather than about
    # being turned away at the door.
    somebody_else = "9393"
    channel._authorized = frozenset({APPROVER, somebody_else})

    await channel._handle_message(typed_in("/to xnav", DRV_CHAT))
    api.sent.clear()
    await channel._handle_message(typed_in("mine", DRV_CHAT, user=somebody_else))

    assert not any("sent to <b>xnav</b>" in sent["text"] for sent in api.sent)


async def test_the_question_opens_no_reply_box_at_all(tmp_path: Path) -> None:
    """This carried `force_reply`, and `selective` before that.

    `selective` limited the forced reply to people named in the text — this
    question names nobody, so it opened the box for no one, and the answer
    arrived as ordinary text and went to the seat that owns the chat. Dropping
    `selective` fixed that and left a box that opens for everybody and will not
    close: reported as surviving both closing it and restarting the client.

    So there is no box. Both ways of reading the answer are still here — a
    reply by hand carries the question, and the seat is held for a few minutes
    besides — and abandoning the question now costs nothing.
    """
    channel, api = await with_two_seats(tmp_path)

    await channel._handle_message(typed_in("/to xnav", DRV_CHAT))

    assert not api.sent[-1].get("reply_markup")


async def test_a_sentence_typed_without_replying_still_finds_the_seat(
    tmp_path: Path,
) -> None:
    """Which is what makes dropping the box affordable: the fallback that was
    there for a client ignoring `force_reply` is now the ordinary path."""
    channel, api = await with_two_seats(tmp_path)
    await channel._handle_message(typed_in("/to xnav", DRV_CHAT))

    await channel._handle_message(typed_in("have a look at the migration", DRV_CHAT))

    there = [sent for sent in api.sent if sent["chat_id"] == "-1003333333333"]
    assert any("have a look at the migration" in sent["text"] for sent in there)


async def test_a_configured_prompt_answers_to_its_own_command(tmp_path: Path) -> None:
    """The point of naming a sentence is not typing it again.

    A long answer arrives on a phone in three pieces, and handing it on means
    copying each of them — while the agent receiving them decides a message has
    arrived and starts working on a third of the instruction. `/md` asks the
    agent that already has the text to write the file and say where, so what
    travels is a path.
    """
    channel, _, runner, _ = await wired(tmp_path)
    channel._prompts = {"md": "Write it to a file and reply with the path."}

    await channel._handle_message(typed_in("/md", NAV_CHAT))
    await drain()

    assert runner.sent == [("session-nav", "Write it to a file and reply with the path.")]


async def test_what_follows_the_command_is_added_to_it(tmp_path: Path) -> None:
    """`/md the failing test` should reach the agent with that on the end,
    rather than being dropped for not being part of the prompt."""
    channel, _, runner, _ = await wired(tmp_path)
    channel._prompts = {"md": "Write it to a file."}

    await channel._handle_message(typed_in("/md the failing test", NAV_CHAT))
    await drain()

    assert runner.sent == [("session-nav", "Write it to a file.\n\nthe failing test")]


async def test_configured_prompts_appear_in_the_menu_and_in_help(tmp_path: Path) -> None:
    """One list for both. Two would drift, and the way you would find out is by
    typing a command the menu offered and being ignored."""
    channel, api, _, _ = await wired(tmp_path)
    channel._prompts = {"md": "Write it to a file. Then say where."}

    await channel._handle_message(typed_in("/help", NAV_CHAT))

    assert ("md", "Write it to a file.") in channel._menu()
    assert "/md — Write it to a file." in api.sent[-1]["text"]


def buttons_of(sent: dict) -> list[str]:
    return [b["text"] for row in sent["reply_markup"]["inline_keyboard"] for b in row]


def pressed_in(chat: str, data: str, *, message_id: int = 77) -> dict:
    return {
        "id": "cb-menu",
        "from": {"id": int(APPROVER)},
        "message": {"message_id": message_id, "chat": {"id": chat}, "text": "a card"},
        "data": data,
    }


async def test_actions_is_a_card_whose_buttons_are_those_commands(tmp_path: Path) -> None:
    channel, api, _, _ = await wired(tmp_path)

    await channel._handle_message(typed_in("/actions", NAV_CHAT))
    card = api.sent[-1]
    await channel._handle_callback(pressed_in(NAV_CHAT, cards.choice_data("do", "pause")))

    assert buttons_of(card)[:4] == ["/status", "/pause", "/resume", "/stop"]
    assert channel._gate.paused
    assert any(e["message_id"] == 77 and "☑️ /pause" in e["text"] for e in api.edits)


async def test_agent_is_a_card_of_options_model_and_effort(tmp_path: Path) -> None:
    channel, api, _, _ = await wired(tmp_path)

    await channel._handle_message(typed_in("/agent", NAV_CHAT))

    assert buttons_of(api.sent[-1])[:3] == ["/options", "/model", "/effort"]


async def test_a_prompt_pressed_on_prompts_reaches_the_session(tmp_path: Path) -> None:
    """The same as typing it: the session gets the prompt's text."""
    channel, api, runner, _ = await wired(tmp_path)
    channel._prompts = {"md": "Write it to a file.", "sample_01": "Add a Reset button."}

    await channel._handle_message(typed_in("/prompts", NAV_CHAT))
    card = api.sent[-1]
    await channel._handle_callback(pressed_in(NAV_CHAT, cards.choice_data("prompt", "sample_01")))
    await drain()

    assert buttons_of(card)[:2] == ["/md", "/sample_01"]
    assert runner.sent == [("session-nav", "Add a Reset button.")]


async def test_a_menu_button_naming_nothing_it_offers_does_nothing(tmp_path: Path) -> None:
    """A button is checked against what its card offers, never run as given."""
    channel, _, runner, _ = await wired(tmp_path)

    await channel._handle_callback(pressed_in(NAV_CHAT, cards.choice_data("do", "commit")))
    await channel._handle_callback(pressed_in(NAV_CHAT, cards.choice_data("prompt", "nope")))
    await drain()

    assert runner.sent == []
    assert not channel._gate.paused


async def test_a_built_in_command_is_not_shadowed_by_a_prompt(tmp_path: Path) -> None:
    """Configuration refuses the collision, and the dispatch order refuses it
    again: a `prompts:` block cannot take `/pause` away from the gate."""
    channel, api, runner, _ = await wired(tmp_path)
    channel._prompts = {"pause": "this must never run"}

    await channel._handle_message(typed_in("/pause", NAV_CHAT))
    await drain()

    assert runner.sent == []
    assert "Paused" in api.sent[-1]["text"]


# --- questions: the agent asking a person to choose --------------------------

from halyard.core.questions import Choice, QuestionStore  # noqa: E402


async def with_a_question(tmp_path: Path, **overrides):
    """A channel holding one open question, routed to the default chat."""
    store = ApprovalStore(ttl=timedelta(minutes=5))
    qstore = QuestionStore(ttl=timedelta(minutes=5))
    sink = JsonlAuditSink(tmp_path / "audit.jsonl")
    audit = AuditLog([sink])
    await audit.open()
    api = FakeTelegramApi()
    channel = TelegramChannel(
        api=api,
        store=store,
        question_store=qstore,
        audit=audit,
        chat_id=CHAT,
        authorized_user_ids=frozenset({APPROVER}),
        poll_retry_seconds=0.01,
    )
    defaults = {
        "session_id": "session-1",
        "agent_id": "claude-code",
        "project": "alpha-engine",
        "question": "Which is your favorite color?",
        "options": [Choice(label="Red", description="A warm color."), Choice(label="Blue")],
    }
    defaults.update(overrides)
    request = await qstore.create(**defaults)
    await channel.send_question(request)
    return channel, api, qstore, request


def question_press(request, index: int, *, user: str = APPROVER) -> dict:
    return {
        "id": "q1",
        "from": {"id": int(user)},
        "message": {"chat": {"id": CHAT}},
        "data": cards.question_data(request, index),
    }


async def test_a_question_card_carries_the_options_as_buttons(tmp_path: Path) -> None:
    _channel, api, _qstore, _request = await with_a_question(tmp_path)

    card = api.sent[-1]
    assert "Which is your favorite color?" in card["text"]
    labels = [b["text"] for row in card["reply_markup"]["inline_keyboard"] for b in row]
    assert labels == ["Red", "Blue"]


async def test_one_of_several_questions_says_which_of_how_many(tmp_path: Path) -> None:
    _channel, api, _qstore, _request = await with_a_question(
        tmp_path, header="Size", part=2, parts=3
    )

    assert "SIZE · 2/3]" in api.sent[-1]["text"]


async def test_a_lone_question_carries_no_count(tmp_path: Path) -> None:
    _channel, api, _qstore, _request = await with_a_question(tmp_path, header="Color")

    assert "COLOR]" in api.sent[-1]["text"]


async def test_one_of_several_left_unanswered_says_the_desk_asks_them_all(
    tmp_path: Path,
) -> None:
    channel, api, qstore, request = await with_a_question(tmp_path, part=2, parts=2)

    resolution = await qstore.give_up(request.request_id, reason=ResolutionReason.TIMEOUT)
    await channel.question_ended(request, resolution)

    assert "so all 2 questions are asked there" in api.edits[-1]["text"]
    assert "2/2 · Which is your favorite color?" in api.edits[-1]["text"]


def _labels(markup: dict) -> list[str]:
    return [b["text"] for row in markup["inline_keyboard"] for b in row]


async def test_a_question_taking_several_picks_ticks_them_and_answers_on_done(
    tmp_path: Path,
) -> None:
    channel, api, qstore, request = await with_a_question(
        tmp_path,
        options=[Choice(label="Red"), Choice(label="Green"), Choice(label="Blue")],
        multi_select=True,
    )
    assert _labels(api.sent[-1]["reply_markup"]) == ["☐ Red", "☐ Green", "☐ Blue", "Done"]
    assert "Tick every option that applies" in api.sent[-1]["text"]

    await channel._handle_callback(question_press(request, 2))
    await channel._handle_callback(question_press(request, 0))
    await channel._handle_callback(question_press(request, 1))
    await channel._handle_callback(question_press(request, 1))

    # Ticking rewrites only the buttons, and answers nothing yet.
    assert _labels(api.markups[-1]["reply_markup"]) == ["☑ Red", "☐ Green", "☑ Blue", "Done"]
    assert await qstore.resolution_of(request.request_id) is None

    await channel._handle_callback(question_press(request, 3))

    # In the order they were offered, not the order they were ticked.
    resolution = await qstore.wait_for(request.request_id)
    assert resolution.answer == "Red, Blue"


async def test_done_with_nothing_ticked_answers_nothing(tmp_path: Path) -> None:
    channel, api, qstore, request = await with_a_question(tmp_path, multi_select=True)

    await channel._handle_callback(question_press(request, len(request.options)))

    assert await qstore.resolution_of(request.request_id) is None
    assert api.answers[-1]["text"] == "Tick at least one option first."


async def test_a_question_taking_several_picks_takes_a_typed_answer_too(tmp_path: Path) -> None:
    channel, _api, qstore, request = await with_a_question(tmp_path, multi_select=True)

    await channel._handle_message(typed_in("all of them, really", CHAT))

    resolution = await qstore.wait_for(request.request_id)
    assert resolution.answer == "all of them, really"


async def test_a_question_left_at_the_desk_is_said_on_the_phone(tmp_path: Path) -> None:
    channel, api, _qstore, _request = await with_a_question(tmp_path)

    await channel.question_left_at_desk(
        session_id="session-1",
        agent_id="claude-code",
        project="alpha-engine",
        role=None,
        session_name=None,
        questions=["Which colour?", "Which colour?"],
        why="two of its questions have the same text",
    )

    said = api.sent[-1]
    assert said["chat_id"] == CHAT
    assert (
        "waiting on a question at the desk — two of its questions have the same text"
        in (said["text"])
    )
    assert "• Which colour?" in said["text"]


async def test_tapping_an_option_answers_with_its_label(tmp_path: Path) -> None:
    channel, api, qstore, request = await with_a_question(tmp_path)

    await channel._handle_callback(question_press(request, 0))

    resolution = await qstore.wait_for(request.request_id)
    assert resolution.answer == "Red"
    # The card is rewritten to show the choice rather than left with live buttons.
    assert any("Red" in edit["text"] for edit in api.edits)


async def test_a_typed_reply_answers_the_open_question(tmp_path: Path) -> None:
    """The "Other" path: the session is blocked on the question, so a message
    typed into its chat is the answer to it, verbatim."""
    channel, _api, qstore, request = await with_a_question(tmp_path)

    await channel._handle_message(typed_in("actually, use teal", CHAT))

    resolution = await qstore.wait_for(request.request_id)
    assert resolution.answer == "actually, use teal"


async def test_a_typed_answer_is_not_forwarded_as_a_message(tmp_path: Path) -> None:
    """It must not also reach the session as a normal turn — the question owns
    the message while it is open."""
    channel, _api, _qstore, _request = await with_a_question(tmp_path)
    forwarded = []
    channel._forward_to_session = lambda *a, **k: forwarded.append(a)  # type: ignore[assignment]

    await channel._handle_message(typed_in("teal", CHAT))

    assert forwarded == []


async def a_question_with_no_deadline(tmp_path: Path):
    """Codex's, left waiting at the desk: free text, and no expiry."""
    channel, api, qstore, request = await with_a_question(
        tmp_path, agent_id="codex", question="Which branch?", options=[], expires=False
    )
    [(_, (_, card, _))] = channel._open_questions.items()
    return channel, api, qstore, request, card


async def test_a_card_with_no_deadline_says_it_waits_and_how_to_answer(tmp_path: Path) -> None:
    _channel, api, _qstore, _request, _card = await a_question_with_no_deadline(tmp_path)

    text = api.sent[-1]["text"]
    assert "Open until it is answered, here or at the desk." in text
    assert "Reply with your answer." in text


async def test_a_question_with_no_deadline_takes_only_a_reply_to_its_card(
    tmp_path: Path,
) -> None:
    """It may wait for hours. Any message typed into the chat meanwhile is a
    new instruction, not its answer — only a reply to its card is that."""
    channel, _api, qstore, request, card = await a_question_with_no_deadline(tmp_path)
    forwarded = []

    async def forward(*args, **kwargs) -> None:
        forwarded.append(args[0])

    channel._forward_to_session = forward  # type: ignore[assignment]

    await channel._handle_message(typed_in("run the tests", CHAT))
    still_open = [r.request_id for r in await qstore.list_open()]
    await channel._handle_message(
        {**typed_in("main", CHAT), "reply_to_message": {"message_id": card}}
    )

    assert forwarded == ["run the tests"]
    assert still_open == [request.request_id]
    assert (await qstore.wait_for(request.request_id)).answer == "main"


async def test_an_answer_to_a_question_with_no_deadline_says_it_is_queued(
    tmp_path: Path,
) -> None:
    """Codex carried on after asking, so the answer waits behind the turn
    running there. The card says so rather than reading as though it had
    arrived."""
    channel, api, qstore, request, card = await a_question_with_no_deadline(tmp_path)

    await channel._handle_message(
        {**typed_in("main", CHAT), "reply_to_message": {"message_id": card}}
    )

    assert (await qstore.wait_for(request.request_id)).answer == "main"
    settled = api.edits[-1]
    assert settled["message_id"] == card
    assert "<b>main</b>" in settled["text"]
    assert cards.QUEUED in settled["text"]


async def test_an_answer_an_agent_waits_for_is_not_called_queued(tmp_path: Path) -> None:
    channel, api, _qstore, request = await with_a_question(tmp_path)

    await channel._handle_callback(question_press(request, 0))

    assert "<b>Red</b>" in api.edits[-1]["text"]
    assert cards.QUEUED not in api.edits[-1]["text"]


async def test_a_question_answered_at_the_desk_closes_its_card(tmp_path: Path) -> None:
    channel, api, _qstore, request, card = await a_question_with_no_deadline(tmp_path)

    await channel.close_question(request, answer="main", by="at the desk")

    assert api.edits[-1]["message_id"] == card
    assert "main" in api.edits[-1]["text"]
    assert "at the desk" in api.edits[-1]["text"]
    assert cards.QUEUED not in api.edits[-1]["text"], "answered there, it queued nothing"
    assert channel._open_questions == {}


async def test_a_question_the_conversation_moved_on_from_closes_unanswered(
    tmp_path: Path,
) -> None:
    channel, api, _qstore, request, card = await a_question_with_no_deadline(tmp_path)

    await channel.close_question(request, answer=None, by="at the desk")

    assert api.edits[-1]["message_id"] == card
    assert "Not answered: the conversation moved on." in api.edits[-1]["text"]
    assert channel._open_questions == {}


async def test_a_stranger_cannot_answer_a_question(tmp_path: Path) -> None:
    channel, _api, qstore, request = await with_a_question(tmp_path)

    await channel._handle_callback(question_press(request, 0, user=STRANGER))

    # Still open — the press was recorded and ignored, not honoured.
    assert await qstore.get(request.request_id) is not None
    records = await JsonlAuditSink(tmp_path / "audit.jsonl").read_all()
    assert AuditAction.UNAUTHORIZED_CALLBACK in {r.action for r in records}


async def test_answering_a_question_twice_keeps_the_first_answer(tmp_path: Path) -> None:
    channel, _api, qstore, request = await with_a_question(tmp_path)
    await channel._handle_callback(question_press(request, 0))

    await channel._handle_callback(question_press(request, 1))

    resolution = await qstore.wait_for(request.request_id)
    assert resolution.answer == "Red"


async def test_our_own_question_is_never_handed_to_an_agent(tmp_path: Path) -> None:
    """It was. The seat menu is posted as a reply, and a client is free to
    anchor it to whatever is nearby — which on a second attempt was the
    "Send what to xnav?" left over from the first. That question was carried as
    the sentence to hand over, so an agent was asked Halyard's own question and
    answered, reasonably, that it did not understand.
    """
    channel, api = await with_two_seats(tmp_path)

    await channel._handle_callback(
        {
            "id": "q1",
            "from": {"id": int(APPROVER)},
            "message": {
                "chat": {"id": DRV_CHAT},
                "reply_to_message": {"text": "Send what to xnav?"},
            },
            "data": "hc:to:xnav",
        }
    )

    assert api.sent[-1]["text"].startswith("Send what to xnav?"), "it should ask, not forward"
    assert not any(sent["chat_id"] == "-1003333333333" for sent in api.sent)


async def test_replying_to_our_own_question_with_a_command_forwards_nothing(
    tmp_path: Path,
) -> None:
    """The same hole on the typed path. `/to xnav` in reply to the question
    would otherwise hand over the question."""
    channel, api = await with_two_seats(tmp_path)

    await channel._handle_message(replying("/to xnav", "Send what to xnav?", DRV_CHAT))

    there = [sent for sent in api.sent if sent["chat_id"] == "-1003333333333"]
    assert not there, "nothing should have reached the seat"
    assert api.sent[-1]["text"].startswith("Send what to xnav?")


async def test_a_real_message_is_still_carried(tmp_path: Path) -> None:
    """The guard must not eat what it was written to protect."""
    channel, api = await with_two_seats(tmp_path)

    await channel._handle_callback(
        {
            "id": "q1",
            "from": {"id": int(APPROVER)},
            "message": {
                "chat": {"id": DRV_CHAT},
                "reply_to_message": {"text": "the migration looks wrong to me"},
            },
            "data": "hc:to:xnav",
        }
    )

    there = [sent for sent in api.sent if sent["chat_id"] == "-1003333333333"]
    assert any("the migration looks wrong" in sent["text"] for sent in there)


# --- /forward: the other half of /to ------------------------------------------


async def test_forward_carries_the_whole_last_reply(tmp_path: Path) -> None:
    """What somebody wants to hand on is the whole report. Telegram splits a
    long one into several messages, so it is kept before the split — a fragment
    would be worse than nothing, because it would look complete."""
    channel, api = await with_two_seats(tmp_path)
    channel._said_path = tmp_path / "last-said.json"
    long_reply = "the migration is wrong because " + "x" * 5000

    await channel.send_message(
        "s1", long_reply, None, agent_id="claude-code", session_name="alpha-driver"
    )
    await channel._handle_message(typed_in("/forward xnav", DRV_CHAT))

    there = [sent for sent in api.sent if sent["chat_id"] == "-1003333333333"]
    assert there, "nothing reached the seat"
    assert sum(len(sent["text"]) for sent in there) > 4000, "the reply was truncated"


async def test_a_long_message_shows_in_the_seats_chat_in_pieces_telegram_takes(
    tmp_path: Path,
) -> None:
    """Telegram refuses a message over 4096 characters, and the refusal was
    swallowed: a long transition reached the session and never showed in the
    seat's own chat, which read as the transition having gone nowhere."""
    channel, api = await with_two_seats(tmp_path)
    long_text = "the review prompt, then the report " + "x" * 9000

    await channel._handle_message(typed_in(f"/to xnav {long_text}", DRV_CHAT))

    there = [sent for sent in api.sent if sent["chat_id"] == "-1003333333333"]
    assert len(there) > 1
    assert all(len(sent["text"]) <= 4096 for sent in there)
    assert there[0]["text"].startswith("↪ from")
    assert sum(sent["text"].count("x") for sent in there) >= 9000


async def test_a_bare_forward_offers_the_seats_without_a_forced_reply(tmp_path: Path) -> None:
    """No `force_reply` anywhere in this flow. Nothing has to be typed, so
    nothing should open a reply box — and an abandoned one is a reply box that
    keeps coming back long after anybody wanted it."""
    channel, api = await with_two_seats(tmp_path)
    channel._said_path = tmp_path / "last-said.json"
    await channel.send_message(
        "s1", "have a look at this", None, agent_id="claude-code", session_name="alpha-driver"
    )

    await channel._handle_message(typed_in("/forward", DRV_CHAT))

    assert api.sent[-1].get("reply_markup", {}).get("inline_keyboard")
    assert "force_reply" not in (api.sent[-1].get("reply_markup") or {})


async def test_the_button_finishes_on_its_own(tmp_path: Path) -> None:
    """Which is what `/to` cannot do: the message is already on disk, so
    nothing has to be remembered between the tap and the send."""
    channel, api = await with_two_seats(tmp_path)
    channel._said_path = tmp_path / "last-said.json"
    await channel.send_message(
        "s1", "have a look at this", None, agent_id="claude-code", session_name="alpha-driver"
    )

    await channel._handle_callback(
        {
            "id": "q1",
            "from": {"id": int(APPROVER)},
            "message": {"chat": {"id": DRV_CHAT}},
            "data": "hc:fwd:xnav",
        }
    )

    there = [sent for sent in api.sent if sent["chat_id"] == "-1003333333333"]
    assert any("have a look at this" in sent["text"] for sent in there)


async def test_forwarding_with_nothing_said_says_so(tmp_path: Path) -> None:
    channel, api = await with_two_seats(tmp_path)
    channel._said_path = tmp_path / "last-said.json"

    await channel._handle_message(typed_in("/forward xnav", DRV_CHAT))

    assert "nothing to hand on" in api.sent[-1]["text"]
    assert not any(sent["chat_id"] == "-1003333333333" for sent in api.sent)


async def test_what_was_said_survives_a_restart(tmp_path: Path) -> None:
    """The reason it is on disk. Held in memory, a restart threw away exactly
    the thing somebody was about to hand on."""
    channel, _ = await with_two_seats(tmp_path)
    channel._said_path = tmp_path / "last-said.json"
    await channel.send_message(
        "s1", "the report", None, agent_id="claude-code", session_name="alpha-driver"
    )

    fresh, api = await with_two_seats(tmp_path)
    fresh._said_path = tmp_path / "last-said.json"
    await fresh._handle_message(typed_in("/forward xnav", DRV_CHAT))

    there = [sent for sent in api.sent if sent["chat_id"] == "-1003333333333"]
    assert any("the report" in sent["text"] for sent in there)


async def test_the_answer_comes_back_to_the_seat_not_to_whoever_asked(tmp_path: Path) -> None:
    """A seat's conversation stays in one place, readable from top to bottom.

    Handing something to a seat from somewhere else must not drag that seat's
    reply along with it — a reply routed to whoever happened to ask would split
    one conversation across every group somebody had stood in. So routing is by
    the session that spoke, not by where the request came from, and this pins
    that: the property is invisible until it breaks, and a routing bug of
    exactly this shape has already put one reply in the wrong group.
    """
    channel, api = await with_two_seats(tmp_path)
    channel._said_path = tmp_path / "last-said.json"
    await channel.send_message(
        "s1", "have a look at this", None, agent_id="claude-code", session_name="alpha-driver"
    )
    await channel._handle_message(typed_in("/forward xnav", DRV_CHAT))
    sent_before = len(api.sent)

    # xnav's agent finishes its turn and says something.
    await channel.send_message(
        "s2", "I looked, it is the migration", None, agent_id="codex", session_name="alpha-xnav"
    )

    answered = api.sent[sent_before:]
    assert answered, "the reply went nowhere"
    assert all(sent["chat_id"] == "-1003333333333" for sent in answered), (
        "the reply followed the request instead of staying with the seat"
    )
    assert not any(sent["chat_id"] == DRV_CHAT for sent in answered)


# --- the one message worth a button -------------------------------------------


def _with_fallback(monkeypatch, on_quota: str = "deepseek/deepseek-v4-pro"):
    from halyard.core.config_file import RuntimeSettings

    monkeypatch.setattr(
        "halyard.core.config_file.runtime_settings",
        lambda *a, **k: {
            "opencode": RuntimeSettings(
                name="opencode",
                models=("zai-coding-plan/glm-5.3-flash", on_quota),
                on_quota=on_quota,
            )
        },
    )


async def test_a_provider_that_stopped_answering_offers_the_other_model(
    tmp_path: Path, monkeypatch
) -> None:
    """Somebody reading "the limit resets at 03:30" on a phone can do exactly
    one useful thing about it, and typing a model id with a slash in it is not
    how they should have to do it."""
    _with_fallback(monkeypatch)
    channel, api = await with_two_seats(tmp_path)

    await channel.send_message(
        "s1",
        "⛔️ Usage limit reached for 5 hour. Resets at 03:30. (api.z.ai)",
        None,
        agent_id="opencode",
    )

    buttons = api.sent[-1]["reply_markup"]["inline_keyboard"][0]
    assert buttons[0]["callback_data"] == "hc:model:deepseek/deepseek-v4-pro"


async def test_an_ordinary_reply_gets_no_button(tmp_path: Path, monkeypatch) -> None:
    """A keyboard under everything an agent says would be a keyboard nobody
    reads, and the marker is what tells them apart."""
    _with_fallback(monkeypatch)
    channel, api = await with_two_seats(tmp_path)

    await channel.send_message("s1", "I have finished the migration", None, agent_id="opencode")

    assert not api.sent[-1].get("reply_markup")


async def test_no_fallback_configured_means_no_button(tmp_path: Path, monkeypatch) -> None:
    """A button that sets a model nobody chose would be worse than none."""
    monkeypatch.setattr("halyard.core.config_file.runtime_settings", lambda *a, **k: {})
    channel, api = await with_two_seats(tmp_path)

    await channel.send_message("s1", "⛔️ Usage limit reached.", None, agent_id="opencode")

    assert not api.sent[-1].get("reply_markup")


async def test_the_button_rides_the_last_chunk_of_a_long_message(
    tmp_path: Path, monkeypatch
) -> None:
    """Where somebody's thumb already is, once they have scrolled."""
    _with_fallback(monkeypatch)
    channel, api = await with_two_seats(tmp_path)

    await channel.send_message("s1", "⛔️ " + "x" * 9000, None, agent_id="opencode")

    assert len([sent for sent in api.sent if sent["text"].startswith("<i>(")]) > 1
    assert api.sent[-1].get("reply_markup")
    assert not api.sent[-2].get("reply_markup")


# --- a chat no seat owns ------------------------------------------------------


async def test_answering_in_the_bots_own_chat_reaches_who_spoke_there(
    tmp_path: Path,
) -> None:
    """Sessions started for small jobs report into the bot's own chat, several
    of them, and answering one there is the natural thing to do.

    It has to reach the session being answered. Taking whichever session was
    heard from last is usually the same one and silently is not: a second
    session running a command in between moves "last", and the reply lands in a
    conversation nobody was reading.
    """
    channel, api = await with_two_seats(tmp_path)
    channel._said_path = tmp_path / "last-said.json"
    runner = FakeRunner()
    channel._runners = {"claude-code": runner}
    channel._runner = runner
    channel._registry = SessionRegistry()
    channel._seats = []  # nothing owns this chat

    await channel.send_message("the-one-being-read", "have a look", None, agent_id="claude-code")
    sent_before = len(api.sent)
    await channel._handle_message(typed_in("yes, go ahead", channel._chat_id))
    await asyncio.sleep(0)

    assert runner.sent, "nothing was delivered"
    assert runner.sent[-1][0] == "the-one-being-read"
    assert len(api.sent) >= sent_before


async def test_a_chat_a_seat_owns_is_unaffected(tmp_path: Path) -> None:
    """The seat is still the whole routing rule where there is one. This is a
    fallback for chats without one, not a new way to resolve every message."""
    channel, _api = await with_two_seats(tmp_path)
    channel._said_path = tmp_path / "last-said.json"
    runner = FakeRunner()
    runner.sessions["alpha-driver"] = SessionRef("the-seats-own", "alpha-driver", None)
    channel._runners = {"claude-code": runner}
    channel._runner = runner
    channel._registry = SessionRegistry()
    await channel.send_message(
        "someone-else", "unrelated", None, agent_id="claude-code", session_name="alpha-driver"
    )

    await channel._handle_message(typed_in("carry on", DRV_CHAT))
    await asyncio.sleep(0)

    assert runner.sent[-1][0] == "the-seats-own", "the seat's own session should have won"


# --- a seat whose runtime cannot be asked -------------------------------------
#
# Measured on an opencode TUI started without `--port`: it answers on no port,
# the session lookup comes back empty, and this said "opencode has no session
# named alpha-engine-opencode-driver" while that session sat open on the screen
# under exactly that name. The runtime knew why. It just was not asked.


async def unreachable(tmp_path: Path, monkeypatch, *, says=(), raises=False):
    """A chat owned by a seat whose runtime cannot find its session."""
    from types import SimpleNamespace

    from halyard.agents import registry as runtimes
    from halyard.core.registry import SessionRegistry
    from halyard.core.seats import Seat

    channel, api, _ = await routed(tmp_path)

    class Lost:
        id = "opencode"

        def resolve(self, _name):
            return None

    runner = Lost()
    channel._runners = {"opencode": runner}
    channel._runner = runner
    channel._registry = SessionRegistry()  # nothing to fall back to
    channel._seats = [Seat("opendrv", "opencode", "a-session", DRV_CHAT, Role.DRIVER)]

    asked: list[dict] = []

    def check_available(**context):
        asked.append(context)
        if raises:
            raise RuntimeError("the check itself broke")
        return list(says)

    spec = SimpleNamespace(check_available=check_available, refuses_unattended="")
    monkeypatch.setattr(runtimes, "get", lambda name: spec if name == "opencode" else None)
    return channel, api, asked


async def test_a_runtime_that_cannot_be_asked_says_why(tmp_path: Path, monkeypatch) -> None:
    """The failure and the lines under it — the fix lives in the continuation —
    and nothing after, and never the sentence that sent somebody looking for a
    session that was open on their screen."""
    channel, api, _ = await unreachable(
        tmp_path,
        monkeypatch,
        says=[
            ("ok", "opencode at /opt/homebrew/bin/opencode"),
            ("fail", "nothing is answering on port 4096 (Connection refused)"),
            ("", "start it with `opencode --port 4096`"),
            ("ok", "something after, which is not part of the reason"),
        ],
    )

    await channel._handle_message(typed_in("carry on", DRV_CHAT))

    said = api.sent[-1]["text"]
    assert "nothing is answering on port 4096" in said
    assert "opencode --port 4096" in said
    assert "has no session named" not in said
    assert "something after" not in said


async def test_a_runtime_that_answered_keeps_the_true_message(tmp_path: Path, monkeypatch) -> None:
    """Reachable and simply without that session is the other case, and there
    the old sentence is the right one."""
    channel, api, _ = await unreachable(tmp_path, monkeypatch, says=[("ok", "answering")])

    await channel._handle_message(typed_in("carry on", DRV_CHAT))

    assert "has no session named" in api.sent[-1]["text"]


async def test_a_check_that_breaks_falls_back_rather_than_going_quiet(
    tmp_path: Path, monkeypatch
) -> None:
    channel, api, _ = await unreachable(tmp_path, monkeypatch, raises=True)

    await channel._handle_message(typed_in("carry on", DRV_CHAT))

    assert "has no session named" in api.sent[-1]["text"]


async def test_each_check_is_given_its_own_runtime_s_context(tmp_path: Path, monkeypatch) -> None:
    """Asked of each runtime and handed to that runtime alone. Without its own
    settings a check can give a confident wrong reason; with another runtime's
    it is being told things that are none of its business."""
    channel, _, asked = await unreachable(tmp_path, monkeypatch, says=[("ok", "fine")])
    channel._check_contexts = {"opencode": {"its_own": "yes"}, "codex": {"somebody_else": "no"}}

    await channel._handle_message(typed_in("carry on", DRV_CHAT))

    assert asked == [{"its_own": "yes"}]


# --- what the runtime says it is asking ---------------------------------------
#
# opencode asks about a directory and shows the command as its occasion:
# "Access external directory /tmp", then the patterns that answer covers. The
# card showed the command alone, which presented the occasion as the question.


async def asking_about_a_directory(store, **overrides):
    fields = dict(
        session_id="ses_1",
        agent_id="opencode",
        project="alpha-engine",
        tool="external_directory",
        command_summary="make test-guards > /tmp/g1.txt",
        command_full="make test-guards > /tmp/g1.txt",
        risk=RiskLevel.MEDIUM,
        asks="Access external directory /tmp",
        patterns=["/tmp/*"],
    )
    fields.update(overrides)
    return await store.create(**fields)


async def test_the_card_says_what_the_runtime_is_asking(setup) -> None:
    channel, api, store, _ = setup
    request = await asking_about_a_directory(store)

    await channel.send_approval_request(request)

    text = api.sent[0]["text"]
    assert "Asks: <b>Access external directory /tmp</b>" in text
    assert "Patterns: <code>/tmp/*</code>" in text
    # The occasion stays on the card: it is what somebody reads to decide.
    assert "make test-guards" in text


async def test_a_card_with_nothing_more_to_say_is_unchanged(setup) -> None:
    channel, api, store, _ = setup
    request = await asking_about_a_directory(store, asks=None, patterns=None)

    await channel.send_approval_request(request)

    assert "Asks:" not in api.sent[0]["text"]
    assert "Patterns:" not in api.sent[0]["text"]


async def test_a_settled_card_keeps_what_was_asked() -> None:
    """Scrolling back through a chat should show what was decided, and for this
    runtime the decision was about a directory."""
    from halyard.core.approvals import ApprovalStore

    request = await asking_about_a_directory(ApprovalStore())

    assert "Access external directory /tmp" in cards.render_resolved(
        request, decision="allow", by="tg:1"
    )


# --- the reviewer seat --------------------------------------------------------


async def test_a_reviewer_is_a_seat_like_the_others(tmp_path: Path) -> None:
    """Configured as `role: reviewer` with a chat of its own. Nothing in routing
    is special to a role: the card goes where the seat says, and says which
    seat it came from."""
    from halyard.core.seats import Seat

    reviewer_chat = "-1005555555555"
    channel, api, store = await routed(tmp_path)
    channel._seats = [Seat("xrev", "codex", "alpha-engine-xreviewer", reviewer_chat, Role.REVIEWER)]
    request = await an_approval(
        store, agent_id="codex", role=Role.REVIEWER, session_name="alpha-engine-xreviewer"
    )

    await channel.send_approval_request(request)

    assert api.sent[0]["chat_id"] == reviewer_chat
    assert "REVIEWER — PERMISSION REQUEST" in api.sent[0]["text"]


async def test_a_card_answered_at_the_desk_says_so_and_loses_its_buttons(setup) -> None:
    """Somebody answered in the runtime's own prompt first. A card left live
    would go on asking a settled question until it expired."""
    channel, api, store, _ = setup
    request = await an_approval(store, agent_id="opencode", tool="bash", tool_use_id="per_1")
    await channel.send_approval_request(request)

    await channel.close_approval(request, decision="allow", by="opencode, at the desk")

    [edit] = api.edits
    assert edit["text"].startswith("<b>✅ ALLOWED</b> by opencode, at the desk")
    assert edit["reply_markup"] is None


# --- Antigravity takes no work from Halyard by itself -------------------------


class _Waiting:
    """What a workflow's step leaves waiting on its message."""

    def __init__(self) -> None:
        self.missed_because: list[str] = []

    async def missed(self, reason: str) -> None:
        self.missed_because.append(reason)


async def test_a_workflow_step_is_not_sent_to_an_antigravity_agent(tmp_path: Path) -> None:
    """Google suspends accounts over automated use of Antigravity, and a run
    sends its steps by itself. The step is not sent, the chat is told why,
    and the run hears it went nowhere."""
    from halyard.core.seats import Seat

    channel, api, runner, _ = await wired(tmp_path)
    channel._seats = [Seat("gdrv", "antigravity", "a-conversation", DRV_CHAT, Role.DRIVER)]
    waiting = _Waiting()

    await channel._forward_to_session("develop it", "workflow", DRV_CHAT, None, landing=waiting)
    await drain()

    assert runner.sent == []
    assert waiting.missed_because == ["gdrv takes no work from a workflow"]
    said = api.sent[-1]["text"]
    assert "Nothing was sent to <b>gdrv</b>: a workflow step sends on its own" in said


async def test_a_message_typed_for_an_antigravity_agent_is_delivered_when_allowed(
    tmp_path: Path,
) -> None:
    """Operator-initiated messages go to Antigravity's runner (which delivers
    through the official sidecar), while unattended workflow steps remain
    refused above."""
    from halyard.core.seats import Seat

    channel, _api, runner, _ = await wired(tmp_path)
    channel._runners["antigravity"] = runner
    channel._seats = [Seat("gdrv", "antigravity", "a-conversation", DRV_CHAT, Role.DRIVER)]

    await channel._forward_to_session("develop it", "tester", DRV_CHAT, None)
    await drain()

    assert runner.sent == [("session-drv", "develop it")]


async def test_a_manual_transition_preserves_text_when_antigravity_sidecar_is_disconnected(
    tmp_path: Path,
) -> None:
    """If a hand-run `/transition` (such as a 35 KB `close` report) cannot be
    delivered because the sidecar is disconnected, the prepared text is kept in
    Telegram rather than discarded — even when run in the target's own chat."""
    from halyard.agents.antigravity.runner import AntigravityRunner
    from halyard.agents.base import SessionRef
    from halyard.channels.telegram.adapter import _SeatDelivery
    from halyard.core.seats import Seat

    channel, api, _, _ = await wired(tmp_path)
    ag_runner = AntigravityRunner()
    ag_runner.resolve = lambda name: SessionRef(session_id="conv-1", name=name, cwd=None)
    channel._runners["antigravity"] = ag_runner
    channel._seats = [
        Seat("gdrv", "antigravity", "a-conversation", DRV_CHAT, Role.DRIVER),
    ]

    report = "---\n# Close Report\n" + ("Inspection finding line.\n" * 400)
    delivery = _SeatDelivery(channel, "tester", DRV_CHAT, None, landing=None)
    await delivery.to_seat("gdrv", report)
    await drain()

    texts = [sent["text"] for sent in api.sent if sent["chat_id"] == DRV_CHAT]
    assert any("sidecar" in text.lower() for text in texts)
    assert any("The prepared text, to paste in:" in text for text in texts)
    joined = "\n".join(texts)
    assert "# Close Report" in joined
    assert "Inspection finding line." in joined
