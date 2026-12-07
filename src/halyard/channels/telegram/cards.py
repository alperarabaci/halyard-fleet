"""Turning an approval into something you can act on from a phone.

The card has one job: let someone decide correctly in the few seconds they will
actually give it. That means the command is visible, the risk is visible, and
the deadline is visible — and nothing else competes with them.

**`callback_data` is capped at 64 bytes by Telegram.** A request id and a nonce
together do not fit with room to spare, so the button carries a short handle
instead of the full id and the adapter resolves it. The nonce still travels in
full and is still what the store checks; shortening *that* would be shortening
the only secret involved.
"""

from __future__ import annotations

import html
from collections.abc import Callable
from datetime import datetime

from halyard.core.approvals import ApprovalRequest
from halyard.core.events import RiskLevel, Role
from halyard.core.questions import QuestionRequest

#: Telegram's hard limit on callback_data.
CALLBACK_DATA_LIMIT = 64

#: How much of a request id the button carries. Enough to be unambiguous among
#: the handful of approvals that can be open at once, short enough to leave the
#: nonce room.
HANDLE_LENGTH = 12

PREFIX = "hf"

ALLOW = "a"
DENY = "d"
SHOW_FULL = "f"
#: An inspection's card only: refuse the command, and end the inspection that asked.
STOP = "s"

_RISK_BADGE = {
    RiskLevel.LOW: "🟢 LOW",
    RiskLevel.MEDIUM: "⚠️ MEDIUM",
    RiskLevel.HIGH: "🛑 HIGH",
}

#: Telegram's message length limit.
MESSAGE_LIMIT = 4096


def handle_of(request: ApprovalRequest) -> str:
    """The short id a button carries."""
    return request.request_id.removeprefix("req_")[:HANDLE_LENGTH]


def callback_data(request: ApprovalRequest, action: str) -> str:
    """Encode a button press.

    Raises if the result would exceed Telegram's limit, rather than letting the
    API reject the card at send time — which would mean an approval nobody ever
    sees, on the exact path where nobody seeing it is the failure.
    """
    data = f"{PREFIX}:{handle_of(request)}:{request.nonce}:{action}"
    if len(data.encode("utf-8")) > CALLBACK_DATA_LIMIT:
        raise ValueError(
            f"callback_data is {len(data.encode('utf-8'))} bytes, over Telegram's "
            f"{CALLBACK_DATA_LIMIT}-byte limit: {data[:16]}…"
        )
    return data


def parse_callback_data(data: str) -> tuple[str, str, str] | None:
    """Decode a button press into (handle, nonce, action), or None if it is not ours."""
    parts = data.split(":")
    if len(parts) != 4 or parts[0] != PREFIX:
        return None
    _, handle, nonce, action = parts
    if action not in {ALLOW, DENY, SHOW_FULL, STOP} or not handle or not nonce:
        return None
    return handle, nonce, action


#: Its own prefix, kept apart from the approval buttons above.
#:
#: An approval carries a nonce because it answers a question that is open
#: exactly once and must not be answerable twice. A preference is not that: it
#: has no pending state, pressing it again sets the same thing again, and
#: giving it a nonce would mean holding a table of live choices to no purpose.
#: What they do share is that both are actions, so both are checked against the
#: authorised users before anything happens.
CHOICE_PREFIX = "hc"


def choice_data(what: str, value: str) -> str:
    """`hc:model:opus` — what is being set, and to what."""
    data = f"{CHOICE_PREFIX}:{what}:{value}"
    if len(data.encode("utf-8")) > CALLBACK_DATA_LIMIT:
        raise ValueError(f"choice callback exceeds the {CALLBACK_DATA_LIMIT}-byte limit: {data}")
    return data


#: What a choice button may carry. Anything else in a callback is not ours.
_CHOOSABLE = frozenset(
    {
        "model",
        "effort",
        "to",
        "fwd",
        "open",
        "run",
        "label",
        "inspect",
        # What `inspect` was until 2026-09-23; buttons still in chats send it.
        "check",
        "cancel",
        "result",
        # A transition's buttons, under the kinds they had when transitions
        # were handoffs: nobody sees them, and every chat already holds some.
        "handoff",
        "handto",
        "flow",
        "flowat",
        "flowgo",
        "flowon",
        "flowpick",
        "flowstop",
        "flowto",
        "pick",
        # A command from a menu card — `/actions`, `/agent` — and a prompt from
        # `/prompts`: each pressed is that command typed.
        "do",
        "prompt",
        # How to commit: plainly, or with one of the project's commit options.
        "commit",
    }
)


def parse_choice_data(data: str) -> tuple[str, str] | None:
    """Decode a preference button into (what, value), or None if it is not ours."""
    parts = data.split(":", 2)
    if len(parts) != 3 or parts[0] != CHOICE_PREFIX:
        return None
    _, what, value = parts
    if what not in _CHOOSABLE or not value:
        return None
    return what, value


#: The way out of every choice card. Only the commit card had one; the rest
#: could only be left in the chat, still pressable long after anybody meant to.
CANCEL = {"text": "✖️ Cancel", "callback_data": choice_data("cancel", "x")}


def _keyboard(rows: list[list[dict]]) -> dict:
    """Rows of choices, and a way out of them as the last row."""
    return {"inline_keyboard": [*rows, [dict(CANCEL)]]}


#: How an agent offered first is drawn: Bot API 9.4's button `style`, in blue.
#: An app too old to know it shows an ordinary button, and the order still says it.
FIRST = "primary"


def _agent_rows(
    labels: tuple[str, ...], first: tuple[str, ...], button: Callable[[str], dict]
) -> dict | None:
    """A button per agent, three to a row: those in `first` — the agent each
    role last worked with — ahead of the rest, on a row of their own and in
    colour, and everybody else in the order they were given."""
    ahead = [label for label in dict.fromkeys(first) if label in labels]
    rest = [label for label in labels if label not in ahead]
    rows: list[list[dict]] = []
    for group, styled in ((ahead, True), (rest, False)):
        made = []
        for label in group:
            try:
                made.append({**button(label), **({"style": FIRST} if styled else {})})
            except ValueError:
                continue
        rows += [made[i : i + 3] for i in range(0, len(made), 3)]
    return _keyboard(rows) if rows else None


def choices(what: str, values: tuple[str, ...]) -> dict | None:
    """A row of buttons for the values a runtime accepts.

    `None` when there is nothing to offer — an empty set is a real answer here:
    Antigravity has no notion of reasoning effort, and a keyboard with no keys
    would suggest the question simply failed.

    Anything too long for Telegram's 64-byte callback is dropped rather than
    truncated. A button that sets a *different* model from the one it is
    labelled with is worse than a button that is missing, and the command still
    takes the name typed out in full.
    """
    buttons = []
    for value in values:
        try:
            buttons.append({"text": value, "callback_data": choice_data(what, value)})
        except ValueError:
            continue
    if not buttons:
        return None
    # Three to a row: long enough names exist that two would wrap and four
    # would truncate on a phone.
    rows = [buttons[index : index + 3] for index in range(0, len(buttons), 3)]
    rows.append([{"text": "default", "callback_data": choice_data(what, "default")}])
    return _keyboard(rows)


def forward_choices(labels: tuple[str, ...], first: tuple[str, ...] = ()) -> dict | None:
    """Buttons for `/forward`, one per seat, `first` ahead of the rest.

    The same shape as `seat_choices` and a different `what`, because pressing
    one means something else: there is no text to carry, so the answer is read
    from what was last said in the chat the button is in.

    Which is why this one *can* be offered from a bare command, where `/to`
    cannot. Nothing has to be remembered between the tap and the message — the
    message is already on disk.
    """
    return _agent_rows(
        labels, first, lambda label: {"text": label, "callback_data": choice_data("fwd", label)}
    )


def seat_choices(labels: tuple[str, ...], first: tuple[str, ...] = ()) -> dict | None:
    """Buttons for `/to`, one per seat, `first` ahead of the rest.

    Offered only when the text to send is already known — a seat button that
    still needed a message would have to remember which seat was pressed until
    one arrived, and a remembered choice that nobody can see is how a message
    reaches the wrong agent. Telegram's reply already carries the text, so
    there is nothing to hold.
    """
    return _agent_rows(
        labels, first, lambda label: {"text": label, "callback_data": choice_data("to", label)}
    )


#: Its own prefix, apart from the approval buttons and the preference ones.
#:
#: A question carries a nonce, like an approval and unlike a preference: it is
#: open exactly once and must not be answerable twice. What the button carries
#: for the *value* is the option's index, not its label — a label can be a
#: sentence, and it would not survive Telegram's 64-byte callback. The adapter
#: reads the label back out of the request the handle names.
QUESTION_PREFIX = "hq"


def question_handle_of(request: QuestionRequest) -> str:
    return request.request_id.removeprefix("ask_")[:HANDLE_LENGTH]


def question_data(request: QuestionRequest, index: int) -> str:
    """`hq:{handle}:{nonce}:{index}` — which question, and which option."""
    data = f"{QUESTION_PREFIX}:{question_handle_of(request)}:{request.nonce}:{index}"
    if len(data.encode("utf-8")) > CALLBACK_DATA_LIMIT:
        raise ValueError(f"question callback exceeds the {CALLBACK_DATA_LIMIT}-byte limit: {data}")
    return data


def parse_question_data(data: str) -> tuple[str, str, int] | None:
    """Decode a question button into (handle, nonce, index), or None if not ours."""
    parts = data.split(":")
    if len(parts) != 4 or parts[0] != QUESTION_PREFIX:
        return None
    _, handle, nonce, raw_index = parts
    if not handle or not nonce or not raw_index.isdigit():
        return None
    return handle, nonce, int(raw_index)


def _part(request: QuestionRequest) -> str:
    """` · 2/3` for the second of three questions asked together, else nothing."""
    if request.part is None or not request.parts or request.parts < 2:
        return ""
    return f" · {request.part}/{request.parts}"


def _question_line(request: QuestionRequest) -> str:
    """The question as a settled card repeats it, numbered when it was one of several."""
    mark = _part(request).removeprefix(" · ")
    return f"{mark} · {html.escape(request.question)}" if mark else html.escape(request.question)


def render_question(request: QuestionRequest, *, now: datetime) -> str:
    """The question card: what is being asked, and the options, each numbered.

    One of several asked together says which of how many in its heading; the
    next comes once this one is answered.
    """
    header = request.header or "QUESTION"
    role = (request.role.value if request.role else "agent").upper()
    lines = [
        f"<b>[{role} — {html.escape(header.upper())}{_part(request)}]</b>",
        "",
        f"Project: <code>{html.escape(request.project)}</code>",
        "",
        html.escape(request.question),
        "",
    ]
    for index, option in enumerate(request.options, start=1):
        tail = f" — {html.escape(option.description)}" if option.description else ""
        lines.append(f"<b>{index}.</b> {html.escape(option.label)}{tail}")
    if not request.options:
        hint = "<i>Reply with your answer.</i>"
    elif request.multi_select:
        hint = "<i>Tick every option that applies, then Done — or reply with your own answer.</i>"
    else:
        hint = "<i>Tap an option, or reply with your own answer.</i>"
    lines += [
        "",
        hint,
        f"Expires in {format_remaining(request.expires_at, now)}"
        if request.expires_at is not None
        else "Open until it is answered, here or at the desk.",
    ]
    return _fit(lines)


#: What a card says of an answer handed to an agent that is not waiting for it.
QUEUED = (
    "📥 <i>Queued: the agent takes it when its current turn ends, or at once "
    "if Steer is pressed in its app.</i>"
)


def render_question_resolved(
    request: QuestionRequest,
    *,
    answer: str | None,
    by: str | None,
    why: str = "",
    queued: bool = False,
) -> str:
    """What the question card becomes once it has been answered.

    Edited in place, like a settled approval, so scrolling back shows the choice
    rather than a row of live-looking buttons on a question long since decided.
    `queued` is an answer sent from here to an agent that carried on after
    asking — Codex's: it reaches the agent behind the turn already running,
    and the card says so rather than reading as though it had arrived.

    One of several asked together that nobody answered says the desk asks all
    of them again: their answers go back in one piece or not at all.
    """
    who = f" by {html.escape(by)}" if by else ""
    if not why:
        why = "nobody answered in time"
        if request.parts and request.parts > 1:
            why += f", so all {request.parts} questions are asked there"
    chosen = (
        f"✅ <b>{html.escape(answer)}</b>{who}"
        if answer is not None
        else f"↩️ <i>Left to the terminal — {html.escape(why)}.</i>"
    )
    return _fit(
        [
            chosen,
            *([QUEUED] if queued and answer is not None else []),
            "",
            f"Project: <code>{html.escape(request.project)}</code>",
            "",
            _question_line(request),
        ]
    )


def render_question_set_aside(request: QuestionRequest) -> str:
    """A question left unanswered because the conversation moved on."""
    return _fit(
        [
            "↩️ <i>Not answered: the conversation moved on.</i>",
            "",
            f"Project: <code>{html.escape(request.project)}</code>",
            "",
            _question_line(request),
        ]
    )


def render_question_left_at_desk(
    *, project: str, role: Role | None, questions: list[str], why: str
) -> str:
    """A question that reached Halyard and could not be put on a card: what it
    asks, so somebody away from the desk knows a session is waiting there."""
    who = (role.value if role else "agent").upper()
    return _fit(
        [
            f"❓ <b>[{who}]</b> is waiting on a question at the desk — {html.escape(why)}.",
            "",
            f"Project: <code>{html.escape(project)}</code>",
            "",
            *(f"• {html.escape(question)}" for question in questions),
        ]
    )


def question_keyboard(
    request: QuestionRequest, picked: frozenset[int] = frozenset()
) -> dict | None:
    """One button per option, each on its own row so a long label is not cut.

    A question that takes several picks marks each option ☐ or ☑ — `picked`
    holds those ticked so far — and ends in a Done button, which carries the
    index one past the last option: a press on an option ticks it, Done
    answers with everything ticked.

    `None` when nothing can be encoded, which sends the card out without
    buttons — a reply in words still answers it, so the question is not lost.
    """
    rows = []
    for index, option in enumerate(request.options):
        try:
            data = question_data(request, index)
        except ValueError:
            continue
        # The button shows the label; if that is too long for a button, Telegram
        # trims the display only — the value it carries is the index, which is
        # exact regardless.
        text = option.label
        if request.multi_select:
            text = f"{'☑' if index in picked else '☐'} {text}"
        rows.append([{"text": text, "callback_data": data}])
    if rows and request.multi_select:
        rows.append(
            [{"text": "Done", "callback_data": question_data(request, len(request.options))}]
        )
    return {"inline_keyboard": rows} if rows else None


def format_remaining(expires_at: datetime | None, now: datetime) -> str:
    if expires_at is None:
        return "until answered"
    seconds = int((expires_at - now).total_seconds())
    if seconds <= 0:
        return "expired"
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes}m {seconds:02d}s" if minutes else f"{seconds}s"


def _asked(request: ApprovalRequest) -> list[str]:
    """What the runtime says it is asking, where it is not just the command.

    opencode asks about a directory and shows the command as the occasion for
    it: "Access external directory /tmp", then the patterns that answer covers.
    A card with the command alone presents the occasion as the question — the
    thing being decided was never on it. Rendered from what the runtime's bridge
    sent, so this knows nothing about any runtime.
    """
    lines = []
    if request.asks:
        lines.append(f"Asks: <b>{html.escape(request.asks)}</b>")
    if request.patterns:
        shown = ", ".join(f"<code>{html.escape(p)}</code>" for p in request.patterns)
        lines.append(f"Patterns: {shown}")
    return lines


def _inspected_by(inspection: str | None) -> list[str]:
    """Which inspection a command came from, when an inspection asked for it."""
    return [f"Inspection: <b>{html.escape(inspection)}</b>"] if inspection else []


def render(request: ApprovalRequest, *, now: datetime, inspection: str | None = None) -> str:
    """The approval card.

    `inspection` names the inspection a command came from. An inspection's turn
    is nobody's seat, so without it the card would say AGENT over a session
    nobody has seen — and what is being allowed is an inspection looking, not a
    seat working.
    """
    role = "inspection" if inspection else (request.role.value if request.role else "agent")
    lines = [
        f"<b>[{role.upper()} — PERMISSION REQUEST]</b>  {_RISK_BADGE[request.risk]}",
        "",
        *_inspected_by(inspection),
        f"Project: <code>{html.escape(request.project)}</code>",
        f"Session: <code>{html.escape(_short_session(request.session_id))}</code>",
        f"Tool: <code>{html.escape(request.tool)}</code>",
        *_asked(request),
        "",
        f"<pre>{html.escape(request.command_summary)}</pre>",
    ]
    if request.reason:
        lines += ["", f"Why: {html.escape(request.reason)}"]
    lines += ["", _deadline(request, now)]
    return _fit(lines)


def _deadline(request: ApprovalRequest, now: datetime) -> str:
    """When the card stops taking an answer, or that it does not."""
    if request.expires_at is None:
        return "Open until it is answered, here or at the desk."
    return f"Expires in {format_remaining(request.expires_at, now)}"


def render_resolved(
    request: ApprovalRequest, *, decision: str, by: str | None, inspection: str | None = None
) -> str:
    """What the card becomes once it has been answered.

    The message is edited in place rather than replaced, so scrolling back
    through a chat shows what was decided instead of a row of live-looking
    buttons on questions that were settled hours ago. An inspection's card
    stays an inspection's, so the chat still says what was allowed to look.
    """
    mark = {
        "allow": "✅ ALLOWED",
        "stop": "⏹ STOPPED",
        # Nobody answered before the deadline; denied, as every unanswered card is.
        "expired": "⌛ EXPIRED — DENIED",
        # Halyard stopped while the card was open; denied, so nothing runs unasked.
        "shutdown": "⏹ DENIED — HALYARD STOPPED",
        # The inspection that asked ended first; nothing can run for it now.
        "ended": "⏹ DENIED — THE INSPECTION ENDED",
    }.get(decision, "⛔ DENIED")
    who = f" by {html.escape(by)}" if by else ""
    why = (
        ["The inspection ended before this was answered, so nothing ran."]
        if decision == "ended"
        else []
    )
    return _fit(
        [
            f"<b>{mark}</b>{who}",
            *why,
            "",
            *_inspected_by(inspection),
            f"Project: <code>{html.escape(request.project)}</code>",
            f"Tool: <code>{html.escape(request.tool)}</code>",
            *_asked(request),
            "",
            f"<pre>{html.escape(request.command_summary)}</pre>",
        ]
    )


def keyboard(request: ApprovalRequest, *, include_full: bool, stoppable: bool = False) -> dict:
    """The buttons under a card.

    Allow and Deny sit on their own row, away from anything harmless, so a
    mistimed tap on 'show the rest of this' cannot land on 'allow'. An
    inspection's card can also stop the inspection: Deny refuses one command
    and the inspection tries the next, which is not what somebody watching one
    run away wants.
    """
    rows = [
        [
            {"text": "Allow once", "callback_data": callback_data(request, ALLOW)},
            {"text": "Deny", "callback_data": callback_data(request, DENY)},
        ]
    ]
    if include_full:
        rows.append(
            [{"text": "Show full command", "callback_data": callback_data(request, SHOW_FULL)}]
        )
    if stoppable:
        rows.append(
            [{"text": "⏹ Stop the inspection", "callback_data": callback_data(request, STOP)}]
        )
    return {"inline_keyboard": rows}


#: Room left under the 4096 limit for a continuation marker and the escaping
#: that can grow a chunk after it has been measured.
CHUNK_LIMIT = 3500


def split_for_telegram(text: str, *, limit: int = CHUNK_LIMIT) -> list[str]:
    """Break a long reply into messages that can be read in the chat.

    A phone is a bad place to receive a `.txt`: it has to be tapped,
    downloaded and opened, and an agent's reply is something you want to read
    where it arrives. A document is right for a command dump you want to search
    — not for prose.

    Split on blank lines first, then single lines, so a code block is cut at a
    line boundary rather than mid-token. A single line longer than the limit is
    cut anyway, because the alternative is not sending it.
    """
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    current = ""
    for block in text.split("\n"):
        while len(block) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(block[:limit])
            block = block[limit:]
        if len(current) + len(block) + 1 > limit:
            chunks.append(current)
            current = block
        else:
            current = f"{current}\n{block}" if current else block
    if current:
        chunks.append(current)
    return [c.strip("\n") for c in chunks if c.strip()]


def _short_session(session_id: str) -> str:
    return session_id if len(session_id) <= 13 else f"{session_id[:4]}…{session_id[-4:]}"


def _fit(lines: list[str]) -> str:
    text = "\n".join(lines)
    if len(text) <= MESSAGE_LIMIT:
        return text
    # The command is already summarised by `Redactor.prepare`, so reaching this
    # means something else grew. Cut rather than let the API reject the card.
    return text[: MESSAGE_LIMIT - 1] + "…"


def open_choices(names: tuple[str, ...]) -> dict | None:
    """A button per application worth opening.

    No `default` row, unlike `choices`: there is no default application, and a
    button that opened an arbitrary one would be worse than no button.

    `None` when there is nothing to offer, which the caller says in words —
    "everything is already open" is a good answer and an empty keyboard is not.
    """
    buttons = []
    for name in names:
        try:
            buttons.append({"text": name, "callback_data": choice_data("open", name)})
        except ValueError:
            continue
    if not buttons:
        return None
    rows = [buttons[index : index + 3] for index in range(0, len(buttons), 3)]
    return _keyboard(rows)


def menu_choices(what: str, names: tuple[str, ...]) -> dict | None:
    """A button per command on a menu card, each the command it names — `do`
    for one of Halyard's, `prompt` for one of yours. Three to a row."""
    buttons = []
    for name in names:
        try:
            buttons.append({"text": f"/{name}", "callback_data": choice_data(what, name)})
        except ValueError:
            continue
    if not buttons:
        return None
    return _keyboard([buttons[i : i + 3] for i in range(0, len(buttons), 3)])


def command_choices(names: tuple[str, ...]) -> dict | None:
    """A button per command a project offers.

    The same shape as `open_choices` and for the same reason: no `default` row,
    because there is no default command and a button that ran an arbitrary one
    would be the worst button on the phone.
    """
    buttons = []
    for name in names:
        try:
            buttons.append({"text": name, "callback_data": choice_data("run", name)})
        except ValueError:
            continue
    if not buttons:
        return None
    return _keyboard([buttons[i : i + 3] for i in range(0, len(buttons), 3)])


def label_choices(names: tuple[str, ...]) -> dict | None:
    """A button per label that could be added.

    Two to a row rather than three: a label is a phrase somebody chose to read
    — `post-mortem`, `needs-decision` — and three of those wrap on a phone.
    """
    buttons = []
    for name in names:
        try:
            buttons.append({"text": name, "callback_data": choice_data("label", name)})
        except ValueError:
            continue
    if not buttons:
        return None
    return _keyboard([buttons[i : i + 2] for i in range(0, len(buttons), 2)])


def inspection_choices(names: tuple[str, ...]) -> dict | None:
    """A button per inspection a project defines.

    No `default` row, as with commands: there is no default inspection, and each
    button runs exactly the one it names.
    """
    buttons = []
    for name in names:
        try:
            buttons.append({"text": name, "callback_data": choice_data("inspect", name)})
        except ValueError:
            continue
    if not buttons:
        return None
    return _keyboard([buttons[i : i + 3] for i in range(0, len(buttons), 3)])


def workflow_choices(names: tuple[str, ...]) -> dict | None:
    """A button per workflow a project defines, as `inspection_choices` is for inspections."""
    buttons = []
    for name in names:
        try:
            buttons.append({"text": name, "callback_data": choice_data("flow", name)})
        except ValueError:
            continue
    if not buttons:
        return None
    return _keyboard([buttons[i : i + 3] for i in range(0, len(buttons), 3)])


def workflow_steps(workflow: str, flow: tuple[str, ...]) -> dict | None:
    """A button per step of a workflow, in its order: start it there.

    Numbered, because the order is the point, and carrying the step's place
    rather than its name — a flow may take the same step twice.
    """
    buttons = []
    for index, step in enumerate(flow):
        try:
            data = choice_data("flowat", f"{workflow}>{index}")
        except ValueError:
            continue
        buttons.append({"text": f"{index + 1} · {step}", "callback_data": data})
    if not buttons:
        return None
    return _keyboard([buttons[i : i + 3] for i in range(0, len(buttons), 3)])


#: What `/commit`'s card sends for the plain commit, beside the options: no
#: option's name can be it.
PLAIN_COMMIT = "."


def commit_choices(options: tuple[str, ...], *, plain: bool = True) -> dict | None:
    """`/commit`'s card: the plain Commit, then a button per commit option.

    The plain one first and on its own row, because it checks nothing and
    every change can take it; `plain=False` leaves it out, for
    `/review_and_commit`, which asks for the checks.
    """
    rows: list[list[dict]] = []
    if plain:
        rows.append([{"text": "✅ Commit", "callback_data": choice_data("commit", PLAIN_COMMIT)}])
    buttons = []
    for name in options:
        try:
            buttons.append({"text": f"🧪 {name}", "callback_data": choice_data("commit", name)})
        except ValueError:
            continue
    rows += [buttons[i : i + 3] for i in range(0, len(buttons), 3)]
    return _keyboard(rows) if rows else None


#: What a label picked for a command goes on to do: the transition, the command,
#: the workflow step or the commit option that needed it, pressed again.
PICKED_FOR_TRANSITION = "h"
PICKED_FOR_COMMAND = "c"
PICKED_FOR_WORKFLOW = "w"
PICKED_FOR_COMMIT = "m"


def label_picks(
    kind: str, name: str, group: int, labels: tuple[str, ...], *, workflow: str | None = None
) -> dict | None:
    """A button per label of a group, for a command the task gave no value.

    The button carries what to do after the tap — `kind` and `name` — with the
    group's and the label's places rather than their spellings, which a phone's
    64 bytes would not hold. Under a workflow's step the way out is stopping
    the workflow; anywhere else it is cancelling the press.
    """
    buttons = []
    for place, label in enumerate(labels):
        try:
            data = choice_data("pick", f"{kind}{name}>{group}>{place}")
        except ValueError:
            continue
        buttons.append({"text": label, "callback_data": data})
    if not buttons:
        return None
    rows = [buttons[i : i + 3] for i in range(0, len(buttons), 3)]
    if workflow is None:
        return _keyboard(rows)
    return {"inline_keyboard": [*rows, *workflow_keyboard(workflow)["inline_keyboard"]]}


def workflow_keyboard(
    workflow: str,
    *,
    go: bool = False,
    go_text: str = "",
    on: str = "",
    pick: bool = False,
    offers: tuple[tuple[str, int, bool, str], ...] = (),
) -> dict:
    """What can be done with a run: send the step it stopped before, leave its
    phases for the step `on` names, pick a step to go on from, or stop it.

    `offers` are where an agent's own words would send the work — text, the
    step's place in the flow, whether it goes back, and whose reply it carries
    (empty for the agent the run last dealt with) — each a button of its own,
    first.

    Every one of them keeps the work in the run but the last: a stop is where
    somebody steers, and steering by hand would leave the run behind. No cancel
    row. Leaving this card alone *is* leaving the run alone, and a button that
    did neither is the one somebody presses by mistake.
    """

    def button(text: str, what: str) -> dict:
        return {"text": text, "callback_data": choice_data(what, workflow)}

    offered = []
    for text, place, back, speaker in offers:
        value = f"{workflow}>{place}>{'b' if back else 'f'}" + (f">{speaker}" if speaker else "")
        try:
            data = choice_data("flowto", value)
        except ValueError:
            continue
        offered.append([{"text": text, "callback_data": data}])
    moving = []
    if go:
        moving.append(button(go_text or "▶️ Send it anyway", "flowgo"))
    if on:
        moving.append(button(f"⏭ On to {on}", "flowon"))
    steering = [*([button("🧭 Pick a step", "flowpick")] if pick else [])]
    steering.append(button("⏹ Stop the workflow", "flowstop"))
    return {"inline_keyboard": [*offered, *(row for row in (moving, steering) if row)]}


def result_choices(inspection: str, labels: tuple[str, ...]) -> dict | None:
    """Buttons under an inspection's answer, one per seat: hand the answer there.

    The inspection travels in the button with the seat, because a chat can hold
    the answers of several inspections, and the button under `proof` has to send proof's
    answer even after `claims` has answered below it.
    """
    buttons = []
    for label in labels:
        try:
            data = choice_data("result", f"{inspection}>{label}")
        except ValueError:
            continue
        buttons.append({"text": f"→ {label}", "callback_data": data})
    if not buttons:
        return None
    return _keyboard([buttons[i : i + 3] for i in range(0, len(buttons), 3)])


def transition_choices(names: tuple[str, ...]) -> dict | None:
    """A button per transition a project defines, the way `/inspect` offers inspections.

    Two to a row: a transition's name says where work goes next —
    `discover_completed` — and three of those wrap on a phone.
    """
    buttons = []
    for name in names:
        try:
            buttons.append({"text": name, "callback_data": choice_data("handoff", name)})
        except ValueError:
            continue
    if not buttons:
        return None
    return _keyboard([buttons[i : i + 2] for i in range(0, len(buttons), 2)])


def transition_seat_choices(
    transition: str, labels: tuple[str, ...], first: tuple[str, ...] = ()
) -> dict | None:
    """Buttons for where a transition goes, when its `to:` does not settle it —
    the agent that role last worked with first.

    The transition travels in the button with the seat, so nothing has to be
    remembered between the tap and the send.
    """
    return _agent_rows(
        labels,
        first,
        lambda label: {
            "text": f"→ {label}",
            "callback_data": choice_data("handto", f"{transition}>{label}"),
        },
    )
