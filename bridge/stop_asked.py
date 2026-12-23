#!/usr/bin/env python3
"""End an Antigravity turn that `/stop` was pressed for.

Wired to `PreInvocation`, which Antigravity runs before every call to the model.
It has no command that ends a turn, and this hook's answer is its documented way
to: asked here whether somebody wants this conversation stopped, the control
plane says so once, and the turn ends before the model is called again. What is
going when `/stop` is pressed — a command, an answer being written — finishes
first; nothing reaches into it.

**Fails to silence, and silence goes on.** An unreachable control plane, a slow
one, a crash: the answer is `{}`, which is no answer, and the turn carries on as
if this were not wired. Every call to the model waits for this, so it waits for
the control plane only briefly.

Standard library only, like the other bridges.
"""

from __future__ import annotations

import json
import sys
import urllib.request

from _settings import control_plane_url, note

TIMEOUT_SECONDS = 2.0

#: Shown in the conversation and kept from the model.
STOPPED = {
    "injectSteps": [{"errorMessage": {"userMessage": "Stopped from the phone, with Halyard."}}],
    "terminationBehavior": "terminate",
}


def stop_asked(payload: dict) -> bool:
    """Whether the turn this call belongs to is to end. A subagent's belongs to
    the conversation it works for."""
    conversation = payload.get("conversationId")
    if not isinstance(conversation, str) or not conversation:
        return False
    root = payload.get("rootConversationId") or conversation
    request = urllib.request.Request(
        control_plane_url().rstrip("/") + "/v1/turns/step",
        data=json.dumps(
            {
                "agent_id": "antigravity",
                "session_id": root,
                "first": payload.get("invocationNum") == 0,
                "subagent": root != conversation,
            }
        ).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        return json.loads(response.read() or b"{}").get("stop") is True


def main() -> int:
    answer: dict = {}
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        if isinstance(payload, dict) and stop_asked(payload):
            answer = STOPPED
            note("antigravity turn ended before its next step: /stop")
    except Exception:
        # Not written down: with Halyard stopped it would be a line for every
        # call to the model, and nobody can have pressed `/stop` there.
        answer = {}
    json.dump(answer, sys.stdout)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
