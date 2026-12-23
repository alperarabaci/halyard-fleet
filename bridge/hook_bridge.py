#!/usr/bin/env python3
"""Relay an agent permission request to the Halyard control plane.

Standard library only, no package imports, no configuration file. This script
runs inside somebody else's process tree on every tool call, so it has to work
when nothing else does. Read stdin, make one HTTP call, print a decision.

**It denies on everything.** Unreachable control plane, timeout, a 5xx, a
response it cannot parse, a response that is not exactly `allow` — all denials.
There is no path through this file that lets a command run because something
went wrong.

That is not paranoia, it is what `docs/hook-payload-notes.md` recorded by
experiment: Claude Code treats malformed output, empty output, and any non-zero
exit other than 2 as *no opinion*, and runs the command. A bridge cannot express
refusal by failing — it has to print one. So this script prints a decision on
every path and exits 0, and `bridge/hook.sh` covers the case where it never got
far enough to print anything at all.

Configuration is looked up rather than demanded — see `_settings.py`. A hook
inherits the shell Claude Code was launched from, and requiring `HALYARD_URL` to
be exported there would mean every forgotten export turns into a denied command:

    HALYARD_URL                       default http://127.0.0.1:8787
    HALYARD_BRIDGE_TIMEOUT_SECONDS    default 330

The timeout must sit above the control plane's approval deadline and below the
hook timeout in settings.json. See `Settings` in `halyard/config.py`, which
refuses to start if that ordering is broken.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import urllib.error
import urllib.request

from _settings import (
    ZCODE_ASKING_MODES,
    antigravity_title,
    codex_approvals_reviewer,
    codex_thread_name,
    control_plane_url,
    last_assistant_text,
    note,
    runtime_of,
    session_name,
    zcode_asks_through_halyard,
    zcode_title,
)
from _settings import timeout as lookup_timeout

DEFAULT_TIMEOUT_SECONDS = 330.0

#: Exit code meaning "deliberately no opinion", understood by `hook.sh`.
#: Anything else with empty output is a crash, and a crash denies.
DEFER_EXIT_CODE = 64


def _resources(command: str) -> list[str]:
    """The resource strings that name exactly this call.

    A literal, not a pattern and not a wildcard — read from Antigravity's own
    record, the `step_payload` of a step in `conversations/<id>.db`, which
    holds the hook's answer and the application's requirement side by side.

    `command(...)` works: measured across six live runs on one conversation,
    the single call whose record wanted a `command` resource was granted with
    no second prompt.

    **`unsandboxed(...)` does not, and is kept anyway.** Every call whose
    record required `unsandboxed(*)` asked again, including the run that
    returned exactly that string — and Antigravity confirms this is by design:
    an `unsandboxed` or `escalate_admin` override from a hook is ignored,
    because honouring one would let whoever controls the hook run unsandboxed
    code on the machine. That is the right call, and Halyard does not try to
    get around it.

    It stays because the shape is correct and only the policy refuses it. If
    that policy ever gains a way to say yes — a signed hook, a per-project
    opt-in — this is the line that starts working, and deleting it would mean
    rediscovering the spelling that took six runs to establish. A
    `run_command` carrying `BypassSandbox: true` asks at the desk until then.
    """
    return [f"command({command})", f"unsandboxed({command})"]


def emit(
    event: str,
    decision: str,
    reason: str,
    runtime: str = "claude-code",
    grant: str | None = None,
) -> None:
    """Print a hook decision and nothing else.

    PreToolUse and PermissionRequest look similar on input but deliberately use
    different decision schemas. The former gates every tool call. The latter
    answers the agent's own question: Codex's native sandbox-escalation prompt,
    or the one ZCode's mode asks.
    """
    if event == "PermissionRequest":
        verdict = {"behavior": decision, "message": reason}
        if runtime == "zcode" and decision == "allow":
            # ZCode's schema is strict, one unknown key fails an answer, and
            # its allow is documented without a message.
            del verdict["message"]
        specific = {"hookEventName": "PermissionRequest", "decision": verdict}
    else:
        specific = {
            "hookEventName": "PreToolUse",
            "permissionDecision": decision,
            "permissionDecisionReason": reason,
        }
    # One shape per runtime, never a merge. Antigravity reads a flat
    # `decision`; Claude Code and Codex read `hookSpecificOutput`. Measured, in
    # three runs against a live conversation with a hook proven to have fired:
    #
    #   hookSpecificOutput only          command ran
    #   both keys in one object          command ran
    #   flat `decision` only             command blocked, no prompt at all
    #
    # So the extra key is not ignored — it stops the answer being understood at
    # all, and an unreadable answer is an approval. A payload that tries to
    # serve every runtime serves none.
    answer: dict = (
        {"decision": decision, "reason": reason}
        if runtime == "antigravity"
        else {"hookSpecificOutput": specific}
    )
    # Antigravity asks twice otherwise. `allow` from a hook means this hook
    # does not object; it is not the same as the tool being permitted, and its
    # own permission layer still stops to ask — so somebody who has already
    # answered on their phone is asked again at the desk, which is the thing
    # Halyard exists to remove.
    #
    # `permissionOverrides` is what grants it — see `_resources`. Sent only
    # alongside an allow, so a refusal can never hand out a permission, and
    # only when there was a command to name.
    if grant and runtime == "antigravity" and decision == "allow":
        answer["permissionOverrides"] = _resources(grant)
    # Recorded before it goes out. Every question about this path so far has
    # started with "what did we actually send?", and answering it from the
    # source rather than from the wire has been wrong twice.
    if runtime == "antigravity":
        note(f"PreToolUse -> {json.dumps(answer)}")

    # `ensure_ascii=False`: the reason carries text a person wrote, and it
    # reaches the agent. Escaping it to `\u00e7` sequences is valid JSON and
    # unreadable to anybody reading the transcript afterwards.
    json.dump(answer, sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")
    sys.stdout.flush()


def deny(reason: str, event: str = "PreToolUse", runtime: str = "claude-code") -> None:
    emit(event, "deny", f"Denied by Halyard: {reason}", runtime)


#: How much of the agent's own prose to carry onto a card, when it is all there
#: is. Long enough for the paragraph that explains a command, short enough that
#: the command stays the thing being read — a card whose context scrolls is a
#: card nobody finishes.
CONTEXT_LIMIT = 600


def _context(tool_input: dict, transcript: str | None) -> str | None:
    """Why this call is being made, in the agent's own words.

    The tool's own reason first and, when there is one, alone. This used to
    append the last thing the agent said in the conversation as well, and that
    was wrong in a way that only showed up in use: the last assistant message is
    the agent's report *to a person* — what it found, what it ran, what it
    thinks — and not a justification for the command about to run.

    Measured on forty real cards: thirty-eight carried both, and the chat text
    averaged 203 characters against the reason's 45. Four fifths of the card was
    about something else, on ninety-five per cent of cards, and the one line
    that answers "should this run" was buried under it.

    The fallback stays because it earns its place where nothing else answers:
    a tool with no `description` leaves a card with nothing on it but a command.
    """
    summary = tool_input.get("description") or tool_input.get("justification")
    summary = summary.strip() if isinstance(summary, str) else ""
    if summary:
        return summary

    said = (last_assistant_text(transcript) or "").strip()
    if not said:
        return None
    return said[:CONTEXT_LIMIT] + ("…" if len(said) > CONTEXT_LIMIT else "")


def build_body(payload: dict) -> dict:
    """Turn a hook payload into a control plane request.

    Kept as close to a copy as possible. Anything clever here is logic that
    lives outside the tested part of the system.
    """
    # Which runtime raised this, and what its session is called. Both are
    # needed before anything can be routed: a Claude driver and a Codex driver
    # are both `driver`, and a card that cannot say which one it came from
    # belongs to neither and lands in the default chat.
    # Antigravity spells every field differently: `transcriptPath` rather than
    # `transcript_path`, `conversationId` rather than `session_id`, and the
    # tool under `toolCall` rather than `tool_name`/`tool_input`. Measured from
    # its own documentation and confirmed against a live hook.
    transcript = payload.get("transcript_path") or payload.get("transcriptPath")
    runtime = runtime_of(transcript)

    if runtime == "antigravity":
        conversation = payload.get("conversationId") or "unknown"
        call = payload.get("toolCall") or {}
        arguments = call.get("args") or {}
        tool = call.get("name") or "unknown"
        command = arguments.get("CommandLine")
        # `workspacePaths` arrives with every call, so where the work is
        # happening never has to be looked up — which matters, because nothing
        # in an Antigravity transcript records it.
        workspaces = payload.get("workspacePaths") or []
        return {
            "session_id": conversation,
            "agent_id": runtime,
            "tool": tool,
            "command": command
            if isinstance(command, str)
            else json.dumps(arguments, ensure_ascii=False),
            "tool_use_id": (
                str(payload["stepIdx"]) if payload.get("stepIdx") is not None else None
            ),
            "cwd": arguments.get("Cwd") or (workspaces[0] if workspaces else None),
            "project_dir": workspaces[0] if workspaces else None,
            "role": os.environ.get("HALYARD_ROLE") or None,
            "session_name": antigravity_title(conversation),
        }

    name = (
        codex_thread_name(payload.get("session_id"))
        if runtime == "codex"
        else zcode_title(payload.get("session_id"))
        if runtime == "zcode"
        else session_name(transcript)
    )

    tool_input = payload.get("tool_input") or {}
    command = tool_input.get("command")
    file_path = tool_input.get("file_path")
    if not isinstance(file_path, str):
        file_path = None
    if not isinstance(command, str):
        if file_path:
            # A file tool. The card wants the destination, not the file — a
            # `Write` carries its whole content in `tool_input`, and putting
            # that on a phone would bury the one fact worth reading.
            command = f"{payload.get('tool_name') or 'write'} {file_path}"
        else:
            # Anything else still gets described rather than silently summarised
            # to nothing, and core redacts it either way.
            command = json.dumps(tool_input, ensure_ascii=False)
    return {
        "session_id": payload.get("session_id") or "unknown",
        "agent_id": runtime,
        "tool": payload.get("tool_name") or "unknown",
        "command": command,
        "tool_use_id": payload.get("tool_use_id"),
        "cwd": payload.get("cwd"),
        # Which project this came from, so a card can say so. Passed on rather
        # than turned into a name here — the bridge is a courier, and deciding
        # what to call a project is core's job.
        "project_dir": os.environ.get("CLAUDE_PROJECT_DIR"),
        # Which seat this session is sitting in. Two Claude Code sessions on one
        # codebase look identical to a hook except for session_id, and that
        # changes every restart — so the role has to come from whoever launched
        # them: HALYARD_ROLE=navigator claude
        "role": os.environ.get("HALYARD_ROLE") or None,
        # The name the session carries in the desktop app, where there is
        # no shell to put HALYARD_ROLE in. Stable across restarts, unlike
        # session_id.
        "session_name": name,
        # The destination of a file tool, passed separately from the summary so
        # the control plane can match it against `writes:` without parsing prose.
        "file_path": file_path,
        # The context a person has on screen and a card did not.
        #
        # Two sources, best first. `description` is the one-line summary the
        # tool call carries — "Prove the wizard's output is what the control
        # plane reads" — and it is in the payload, so it costs nothing and is
        # always there for a Bash call. Only `justification` was being read,
        # which Bash calls do not have, so every card said nothing.
        #
        # The prose above the command is richer and lives in the transcript,
        # because the payload does not carry it. Read second, appended, and
        # bounded: a bare command on a phone is a thing to approve with the
        # intent guessed from the shell.
        "reason": _context(tool_input, transcript),
        # The approval setting the chat itself is in, and which hook asked:
        # `PreToolUse` is Halyard's own gate, `PermissionRequest` is the agent
        # asking because its own setting says to. Kept beside the card, so
        # how many cards the chat's own setting would have asked for can be
        # counted rather than guessed.
        "permission_mode": _text(payload.get("permission_mode")),
        "hook_event": _text(payload.get("hook_event_name")),
        # Whether the chat has its own reviewer approving for it — what the
        # person chose there. The control plane decides what to do with it.
        "agent_approves": _approves_itself(runtime, payload, transcript),
        # Which call this is, whole: a yes given after the chat's own reviewer
        # refused it is for this call and no other. See `denied.py`.
        "call_digest": _digest(tool_input),
    }


def _digest(tool_input: object) -> str:
    """A digest of what a call would do. Its `description` and `timeout` are
    left out: a retry may word the one and guess the other differently, and
    neither changes what runs. Everything else counts, `Write`'s content and
    Bash's `dangerouslyDisableSandbox` included."""
    told = (
        {k: v for k, v in tool_input.items() if k not in ("description", "timeout")}
        if isinstance(tool_input, dict)
        else tool_input
    )
    written = json.dumps(told, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(written.encode("utf-8", "surrogatepass")).hexdigest()


def _approves_itself(runtime: str, payload: dict, transcript: str | None) -> bool:
    """Whether the chat this call came from decides its own calls: Codex's
    "approve for me" (`approvals_reviewer: auto_review` in its rollout), or
    Claude Code's auto mode (`permission_mode: auto` in the payload). Anything
    else — asked of the person, or unreadable — is not.

    ZCode has no reviewer of its own, but a mode that says what it asks about.
    In one that asks before what matters, the gate's call is left to the mode,
    and what ZCode then asks comes back here as a `PermissionRequest` — itself
    never left to anyone, since it is the person being asked."""
    if runtime == "codex":
        return codex_approvals_reviewer(transcript) == "auto_review"
    if runtime == "claude-code":
        return payload.get("permission_mode") == "auto"
    if runtime == "zcode":
        return (
            payload.get("hook_event_name") == "PreToolUse"
            and payload.get("permission_mode") in ZCODE_ASKING_MODES
            and zcode_asks_through_halyard(
                os.environ.get("ZCODE_PROJECT_DIR") or os.environ.get("CLAUDE_PROJECT_DIR")
            )
        )
    return False


def _text(value: object) -> str | None:
    """A short string from the payload, or None. Bounded: it is a label."""
    return value[:64] if isinstance(value, str) and value else None


def ask(url: str, body: dict, timeout: float, endpoint: str = "/v1/approvals") -> dict:
    request = urllib.request.Request(
        url.rstrip("/") + endpoint,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        if response.status != 200:
            raise OSError(f"control plane answered {response.status}")
        return json.loads(response.read().decode("utf-8"))


def emit_answers(updated_input: dict) -> None:
    """Answer an AskUserQuestion by filling the choice straight into its input.

    Not a permission decision — an `allow` that also *rewrites the tool's
    arguments*. `updatedInput` carries an `answers` object keyed by each
    question's text, and Claude Code proceeds as if the person had chosen at the
    desk: the terminal picker never appears. Measured against a live session
    before this was built on it; see `docs/session-io-notes.md`.

    Claude Code only. The field is read from `hookSpecificOutput`, which is the
    shape Antigravity's parser chokes on — but Antigravity has no such tool, so
    this path is never reached for it.
    """
    answer = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
            "updatedInput": updated_input,
        }
    }
    json.dump(answer, sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")
    sys.stdout.flush()


def _answerable_questions(tool_input: dict) -> list[dict] | None:
    """The questions of one call, or None when the call is not shaped the way
    Claude Code writes it.

    Everything that is goes to the control plane — several questions, ones that
    take several picks — which asks what it can and tells the phone about what
    it cannot. Only a shape nothing could be asked from stays here, `note`d, so
    a silent cap does not read as coverage.
    """
    questions = tool_input.get("questions")
    if not isinstance(questions, list) or not questions:
        return None
    for question in questions:
        if not isinstance(question, dict) or not question.get("question"):
            note("AskUserQuestion: a question with no text, leaving it to the terminal")
            return None
    return questions


def _options(question: dict) -> list[dict]:
    return [
        {"label": o.get("label"), "description": o.get("description")}
        for o in question.get("options", [])
        if isinstance(o, dict) and o.get("label")
    ]


def question_body(payload: dict, questions: list[dict]) -> dict:
    """What `/v1/questions` is posted. Claude Code fields only, like the tool.

    A lone question goes as `question` and `options`, the shape every control
    plane takes; several go as `questions`, to be asked one after another.
    """
    transcript = payload.get("transcript_path")
    body = {
        "session_id": payload.get("session_id") or "unknown",
        "agent_id": "claude-code",
        "tool_use_id": payload.get("tool_use_id"),
        "cwd": payload.get("cwd"),
        "project_dir": os.environ.get("CLAUDE_PROJECT_DIR"),
        "role": os.environ.get("HALYARD_ROLE") or None,
        "session_name": session_name(transcript),
    }
    if len(questions) == 1:
        question = questions[0]
        body["question"] = question.get("question") or ""
        body["header"] = question.get("header")
        body["options"] = _options(question)
        body["multi_select"] = bool(question.get("multiSelect"))
    else:
        body["questions"] = [
            {
                "question": question.get("question") or "",
                "header": question.get("header"),
                "options": _options(question),
                "multi_select": bool(question.get("multiSelect")),
            }
            for question in questions
        ]
    return body


def answer_question(payload: dict, url: str, timeout: float) -> int:
    """Ask the phone to choose, and fill the answer in — or defer to the terminal.

    Fails open, the mirror of the approval path. Every way this can go wrong —
    an unanswerable shape, an unreachable control plane, a timeout, no answer
    before the deadline — ends in `DEFER_EXIT_CODE`, which says nothing and lets
    the terminal picker take the choice. A question is not dangerous to leave to
    the desk the way a command is dangerous to leave unapproved.
    """
    tool_input = payload.get("tool_input") or {}
    questions = _answerable_questions(tool_input)
    if questions is None:
        return DEFER_EXIT_CODE

    body = question_body(payload, questions)
    texts = [question.get("question") for question in questions]

    try:
        replied = ask(url, body, timeout, endpoint="/v1/questions")
    except Exception as exc:
        note(f"question fell back to the terminal: {exc}")
        return DEFER_EXIT_CODE

    if len(questions) == 1:
        answer = replied.get("answer")
        answers = {texts[0]: answer} if isinstance(answer, str) and answer else None
    else:
        answers = replied.get("answers")
        if not isinstance(answers, dict) or any(
            not isinstance(answers.get(text), str) or not answers.get(text) for text in texts
        ):
            answers = None

    if answers is None:
        # Nobody chose, the gate was paused, or delivery failed — for any one
        # of them. The terminal picker is still standing and gets them all.
        return DEFER_EXIT_CODE

    # Keyed by each question's text, exactly as measured. The rest of the input
    # is carried through untouched so the tool sees what it expected plus the
    # answers.
    updated = {**tool_input, "answers": {text: answers[text] for text in texts}}
    emit_answers(updated)
    return 0


def main() -> int:
    event = "PreToolUse"
    # Assumed until the payload says otherwise, so that a payload which cannot
    # even be parsed still produces a denial in *some* dialect rather than none.
    runtime = "claude-code"
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        if not isinstance(payload, dict):
            raise ValueError("payload was not an object")
        if payload.get("hook_event_name") == "PermissionRequest":
            event = "PermissionRequest"
    except Exception as exc:
        deny(f"the hook payload could not be read ({exc}).", event, runtime)
        return 0

    url = control_plane_url()
    timeout = lookup_timeout("HALYARD_BRIDGE_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS)

    # A different kind of question: the agent asking a person to choose, not to
    # approve. Only Claude Code has the tool, and only Claude Code reads the
    # `updatedInput` this answers it with. Everything about this path fails open
    # — a question left unanswered goes back to the terminal picker, which is
    # why it is kept out of the deny-on-everything flow below.
    if event == "PreToolUse" and payload.get("tool_name") == "AskUserQuestion":
        return answer_question(payload, url, timeout)

    body = build_body(payload)
    runtime = body["agent_id"]
    # Written before the call, not after, so a bridge that hangs or is killed
    # still leaves evidence that it ran. "Did the hook fire at all" had no
    # answer anywhere until this line existed.
    note(
        f"{body['agent_id']} {body['tool']} session={body['session_name'] or body['session_id']} "
        f"-> {url}"
    )

    try:
        answer = ask(url, body, timeout)
    except urllib.error.URLError as exc:
        note(f"unreachable: {exc.reason}")
        deny(
            f"the control plane at {url} could not be reached ({exc.reason}). Failing closed.",
            event,
            runtime,
        )
        return 0
    except TimeoutError:
        note(f"no answer within {timeout:g}s")
        deny(
            f"the control plane at {url} did not answer within {timeout:g}s. Failing closed.",
            event,
            runtime,
        )
        return 0
    except Exception as exc:
        deny(f"the control plane at {url} failed ({exc}). Failing closed.", event, runtime)
        return 0

    decision = answer.get("decision")
    reason = answer.get("reason") or "no reason given"

    # Only an exact allow allows. A missing field, a typo, a null, a decision
    # this bridge has never heard of — all of them mean deny.
    if decision == "allow":
        emit(event, "allow", reason, runtime, grant=body.get("command"))
    elif decision == "defer":
        # Halyard is paused: no opinion, so Claude Code decides on its own the
        # way it would if this hook were not installed. Held to the same
        # narrowness as allow — only the exact word does this.
        #
        # Signalled by exit code rather than by silence. `hook.sh` treats empty
        # output as "this script died", which is the right default and is what
        # keeps a crash from being read as consent — so a deliberate silence
        # has to be distinguishable from an accidental one, or pausing gets
        # turned into denying everything. It did, once.
        return DEFER_EXIT_CODE
    else:
        emit(event, "deny", reason, runtime)
    return 0


if __name__ == "__main__":
    sys.exit(main())
