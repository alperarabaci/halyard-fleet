#!/usr/bin/env python3
"""Relay an agent's reply to the Halyard control plane.

Wired to the `Stop` hook, which fires once per turn and carries the assistant's
final message in `last_assistant_message` (measured — see
`docs/session-io-notes.md`). Standard library only, like the approval bridge.

**Except on Antigravity, whose `Stop` says what the turn did and never what it
said.** Its payload is `executionNum`, `terminationReason`, `error` and
`fullyIdle`, so there is no message field to find and the reply is read out of
the transcript the payload points at. Its keys are camelCase too, which is the
quieter half: `transcript_path` simply returns nothing, and every turn looks
like a turn that said nothing at all.

**This one fails open, and that is deliberate.** `hook_bridge.py` denies on
every error because a permission request that goes unanswered would otherwise
let a command run unsupervised. Nothing here is holding a decision: a relay that
cannot reach the control plane has lost a chat message, not lost control of the
machine. Blocking the agent's turn over an undelivered notification would be a
worse outcome than the missing notification.

So every path here ends in exit 0 with empty stdout — "no opinion" — and the
session carries on regardless. The two bridges have opposite rules on purpose,
which is why they are two files rather than one with a branch in it.

Configuration is looked up rather than demanded — see `_settings.py`:

    HALYARD_URL                      default http://127.0.0.1:8787
    HALYARD_RELAY_TIMEOUT_SECONDS    default 5
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

from _settings import (
    antigravity_reply,
    antigravity_title,
    codex_thread_name,
    control_plane_url,
    declared_runtime,
    note,
    runtime_of,
    session_name,
    zcode_title,
)
from _settings import timeout as lookup_timeout

#: Short on purpose. The agent's turn is waiting on this, and a slow relay is
#: not worth stalling the session for.
DEFAULT_TIMEOUT_SECONDS = 5.0

#: Antigravity's `terminationReason` for a normal completed turn. Any other
#: non-empty reason (such as `USER_CANCELED` or `ERROR`) means no fresh final
#: reply was produced, so reading `transcript.jsonl` would replay an earlier
#: turn's `PLANNER_RESPONSE`. That the turn stopped is said instead, and why.
ANTIGRAVITY_NORMAL_TERMINATION = "NO_TOOL_CALL"

#: The one other reason nothing is said about: whoever cancelled it knows.
ANTIGRAVITY_CANCELLED = "USER_CANCELED"


def _safe_error(exc: Exception) -> str:
    """One-line, content-free error summary for the bridge log."""
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTPError status={exc.code}"
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        detail = type(reason).__name__ if isinstance(reason, BaseException) else "network"
        return f"URLError ({detail})"
    return type(exc).__name__


def main() -> int:
    runtime = "unknown"
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        if not isinstance(payload, dict):
            return 0

        # Antigravity spells every key in camelCase — `transcriptPath`, not
        # `transcript_path`. Reading only the snake_case name found nothing,
        # which made every Antigravity turn look like a turn that said nothing.
        camel = payload.get("transcriptPath") or payload.get("conversationId")
        transcript = payload.get("transcript_path") or payload.get("transcriptPath")
        # Recognised by the shape of the payload, not by where its transcript
        # happens to sit. `runtime_of` reads the path for `/antigravity/` or
        # `/.gemini/`, which is true of an installation and of nothing else —
        # so a conversation stored anywhere unexpected is silently read as
        # Claude Code, and a runtime that is guessed wrong here is a message
        # delivered to the wrong seat rather than a message that fails.
        #
        # A hook that says which runtime it is comes first. ZCode's payload
        # carries camelCase copies of every field as well, and on their own
        # those read as Antigravity's.
        runtime = declared_runtime() or ("antigravity" if camel else runtime_of(transcript))
        stopped = ""
        if runtime == "antigravity":
            # A subagent's stop names the conversation it works for. What it
            # found is in that conversation's reply.
            root = payload.get("rootConversationId")
            if root and root != payload.get("conversationId"):
                note("antigravity Stop skipped: a subagent's")
                return 0
            termination = str(payload.get("terminationReason") or "").strip()
            if termination and termination != ANTIGRAVITY_NORMAL_TERMINATION:
                note(f"antigravity Stop without a reply: terminationReason={termination}")
                if termination == ANTIGRAVITY_CANCELLED:
                    return 0
                stopped = termination
        workspaces = payload.get("workspacePaths")
        cwd = payload.get("cwd") or (
            workspaces[0] if isinstance(workspaces, list) and workspaces else None
        )
        session_id = payload.get("session_id") or payload.get("conversationId") or "unknown"

        # Claude Code hands the turn's final message straight to the hook.
        # Whether Codex uses the same field is not known, so the alternatives
        # it might plausibly use are tried and the payload's *keys* are written
        # down when none of them match. Keys, never values: learning the shape
        # of a payload must not mean copying somebody's conversation to disk.
        text = None
        for field in ("last_assistant_message", "last_agent_message", "message", "text"):
            candidate = payload.get(field)
            if isinstance(candidate, str) and candidate.strip():
                text = candidate
                break
        # Antigravity's Stop payload has no message field to find. It carries
        # `executionNum`, `terminationReason`, `error` and `fullyIdle` — what
        # the turn did, never what it said — so the reply is read from the
        # transcript the same payload points at.
        if text is None and runtime == "antigravity" and not stopped:
            text = antigravity_reply(transcript)
        if text is None and not stopped:
            if runtime != "claude-code":
                note(f"{runtime} Stop: no message field. keys={sorted(payload)}")
            # Nothing was said — a turn that only ran tools, for instance.
            return 0
        # A thread nobody keeps. Codex Desktop runs side turns of its own, one
        # of them drafting the user's next prompt, and their `Stop` runs this
        # hook like any other. Measured 2026-10-10: a "reply" from a thread with
        # no rollout and no name, whose payload named no Codex transcript, so
        # it was read as Claude Code's and sent to the chat. Every conversation
        # somebody is having is kept somewhere, and the payload says where.
        if not transcript:
            note(f"{runtime} Stop with no transcript, not relayed. keys={sorted(payload)}")
            return 0

        body = {
            "session_id": session_id,
            "agent_id": runtime,
            # No `text` for a turn that stopped without one: what went wrong is
            # not the agent's reply, and must never be taken for it.
            **({"stopped": stopped, "error": str(payload.get("error") or "")} if stopped else {}),
            **({"text": text} if not stopped else {}),
            # Antigravity stops to wait for a command it left running, says so,
            # and goes on when that ends: its words, and not yet its answer.
            **({"still_working": True} if payload.get("fullyIdle") is False else {}),
            "cwd": cwd,
            # Codex sets no project variable of its own, so for it the
            # session's directory is the only thing that says where this came
            # from. Left alone for Claude Code, where core already falls back
            # to `cwd` itself and passing it here would erase the difference
            # between "no project directory" and "it is the working directory".
            "project_dir": os.environ.get("CLAUDE_PROJECT_DIR")
            or (cwd if runtime != "claude-code" else None),
            # Which seat this session is sitting in — see hook_bridge.py.
            "role": os.environ.get("HALYARD_ROLE") or None,
            # Each runtime keeps the name somewhere else, and none of them in
            # the payload. Antigravity's is in an annotation file beside the
            # conversation; Codex's in a session index; ZCode's in its own
            # database; Claude Code's in the transcript itself.
            "session_name": (
                codex_thread_name(session_id)
                if runtime == "codex"
                else antigravity_title(session_id)
                if runtime == "antigravity"
                else zcode_title(session_id)
                if runtime == "zcode"
                else session_name(transcript)
            ),
        }

        url = control_plane_url()
        timeout = lookup_timeout("HALYARD_RELAY_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS)

        request = urllib.request.Request(
            url.rstrip("/") + "/v1/messages",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=timeout):
            pass
    except Exception as exc:
        # Fail open on purpose: no relay failure is worth interrupting a turn.
        # Still record a short, content-free summary in the bridge log so
        # connectivity or parse failures leave a visible trace.
        note(f"{runtime} Stop relay failed: {_safe_error(exc)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
