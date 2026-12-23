#!/usr/bin/env python3
"""Ask the phone about a call Claude Code's auto mode has just refused.

Wired to `PermissionDenied`, which fires when auto mode's own reviewer refuses
a call. A chat in auto mode is left to that reviewer, so its refusal was said
at the desk and nowhere else: the agent wrote "one step is still pending" and
the turn was over, with nothing on the phone to answer.

Measured on Claude Code 2.1.355, in `-p` with `--permission-mode auto`:

- the turn waits for this hook to answer;
- `retry: true` tells the model it may try the call again, and it does;
- the retry goes to the same reviewer, which refuses it again, unless the
  `PreToolUse` hook allows it.

So a yes here does two things: the control plane lets that one call through the
gate once, and this tells the model to try it again.

**Fails to silence, and silence keeps the refusal.** An unreachable control
plane, a timeout, a no, a paused Halyard, a crash: nothing is printed, and the
call stays refused, exactly as if this were not wired. That is why it needs no
wrapper such as `hook.sh`: here a script that dies runs nothing.

Standard library only, like the other bridges.
"""

from __future__ import annotations

import json
import re
import sys

from _settings import control_plane_url, note
from _settings import timeout as lookup_timeout
from hook_bridge import DEFAULT_TIMEOUT_SECONDS, ask, build_body

#: How a refusal begins when no verdict was reached: the reviewer could not be
#: asked, or its answer not read. Claude Code ignores `retry` for these, so a
#: card would offer a yes that does nothing.
NO_VERDICT = ("Auto mode could not evaluate", "Classifier unavailable")

#: How much of a reason that names no rule goes on the card.
REASON_LIMIT = 160


def why(reason: object) -> str:
    """The reviewer's reason, short enough for a card: the rule it names in
    brackets, or the start of what it said."""
    text = " ".join(reason.split()) if isinstance(reason, str) else ""
    if named := re.match(r"\[([^\]]+)\]", text):
        return named.group(1)
    return text if len(text) <= REASON_LIMIT else text[: REASON_LIMIT - 1] + "…"


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        if not isinstance(payload, dict) or payload.get("hook_event_name") != "PermissionDenied":
            return 0
        reason = payload.get("reason")
        if isinstance(reason, str) and reason.startswith(NO_VERDICT):
            note("auto mode refused a call with no verdict; nothing to ask")
            return 0

        body = build_body(payload)
        body["refused_by_agent"] = True
        told = why(reason)
        body["asks"] = "run it once — auto mode refused it" + (f": {told}" if told else "")
        name = body["session_name"] or body["session_id"]
        note(f"auto mode refused {body['tool']} session={name}; asking")

        timeout = lookup_timeout("HALYARD_BRIDGE_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS)
        if ask(control_plane_url(), body, timeout).get("decision") != "allow":
            return 0
        json.dump(
            {"hookSpecificOutput": {"hookEventName": "PermissionDenied", "retry": True}},
            sys.stdout,
        )
        sys.stdout.write("\n")
    except Exception as exc:
        # The refusal stands. See the module docstring.
        note(f"could not ask about a refused call: {type(exc).__name__}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
