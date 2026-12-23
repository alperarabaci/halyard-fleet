"""What an Antigravity model name says, and which ones are in use here.

Antigravity has no setting for how hard a model thinks: the level is the end of
the model's name — `gemini-4-neon-high` — and choosing another is choosing
another model. `agentapi send-message --model` takes that whole name, or one of
three tiers that have no level to choose.

Which models there are changes every few weeks, and Antigravity lists an account's
only to somebody signed in. So nothing here lists them: every answer in a
transcript names the model that wrote it, and those are the ones to offer.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from pathlib import Path

from halyard.agents.antigravity.sessions import antigravity_home, transcript_for

#: The names `agentapi --help` gives for "whichever model of that size".
TIERS = ("flash_lite", "flash", "pro")

#: How a level is written at the end of a name, lightest first.
LEVELS = ("low", "medium", "high", "xhigh", "max")

#: What a model with levels has, unless it is named below.
_USUAL = ("low", "medium", "high")

#: The models documented with a level above those (antigravity.google/docs/models).
#: A name Antigravity does not have may run on its flash tier without a word, so
#: a level is offered only where it is known to exist: here, or because it has
#: answered on this machine. Any other can be typed whole, as a model.
_WITH_XHIGH = ("gemini-4-neon", "gemini-helium", "gemini-4-hydrogen")

#: How much of the end of a transcript is read for the models that answered.
_TAIL_BYTES = 512 * 1024

#: A model nobody has used for this long is not offered: it may be gone.
_RECENT_SECONDS = 30 * 24 * 3600
#: The conversations read, and the models offered: the latest used of each.
_CONVERSATIONS = 30
_OFFERED = 6


def split_level(model: str) -> tuple[str, str | None]:
    """`gemini-4-neon-high` as its model and its level; a name with no level as
    itself and nothing."""
    base, _, last = model.rpartition("-")
    return (base, last) if base and last in LEVELS else (model, None)


def levels_of(model: str | None, used: tuple[str, ...] = ()) -> tuple[str, ...]:
    """The levels that model can be asked for; none when it has none to choose.
    `used` is every name seen to answer, for a level no list here knows of."""
    if not model:
        return ()
    base, level = split_level(model)
    if level is None:
        return ()
    known = {*_USUAL, level, *(["xhigh"] if base in _WITH_XHIGH else [])}
    known |= {seen for name in used for its, seen in [split_level(name)] if its == base and seen}
    return tuple(one for one in LEVELS if one in known)


def with_level(model: str, level: str) -> str:
    return f"{split_level(model)[0]}-{level}"


def _answered(transcript: Path) -> Iterator[str]:
    """The model of each answer in the end of that transcript, the last first."""
    try:
        with transcript.open("rb") as handle:
            handle.seek(0, 2)
            handle.seek(max(0, handle.tell() - _TAIL_BYTES))
            lines = handle.read().splitlines()
    except OSError:
        return
    for line in reversed(lines):
        if b"PLANNER_RESPONSE" not in line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("type") == "PLANNER_RESPONSE":
            model = record.get("model")
            if isinstance(model, str) and model.strip():
                yield model.strip()


def model_of(conversation_id: str, root: Path | None = None) -> str | None:
    """The model that wrote the last answer in that conversation.

    Its transcript names it in every `PLANNER_RESPONSE`, spelled as `--model`
    takes it. A model picked in the app and not used yet is not there.
    """
    return next(_answered(transcript_for(conversation_id, root)), None)


def used_lately(root: Path | None = None) -> tuple[str, ...]:
    """Every model that answered in the app's recent conversations, the latest
    first."""
    since = time.time() - _RECENT_SECONDS
    found: list[tuple[float, Path]] = []
    logs = Path("brain") / "*" / ".system_generated" / "logs" / "transcript.jsonl"
    for path in antigravity_home(root).glob(str(logs)):
        try:
            written = path.stat().st_mtime
        except OSError:
            continue
        if written >= since:
            found.append((written, path))
    latest = [path for _, path in sorted(found, reverse=True)[:_CONVERSATIONS]]
    return tuple(dict.fromkeys(model for path in latest for model in _answered(path)))


def offered(used: tuple[str, ...]) -> tuple[str, ...]:
    """What to put on the buttons: each model once, at the level it was last used
    at — `/effort` changes that — or the tiers, where nothing has answered yet."""
    by_model: dict[str, str] = {}
    for name in used:
        by_model.setdefault(split_level(name)[0], name)
    return tuple(by_model.values())[:_OFFERED] or TIERS
