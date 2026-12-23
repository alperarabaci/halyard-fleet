"""Tests for the hook bridge.

Run as real subprocesses, piping JSON in and reading stdout back, because what
is being tested is process-level behaviour: what gets printed, and what the exit
code is. Importing the module would test neither.

Every test asserts the exit code is 0. A bridge that exits 2 blocks the call
too, but Claude Code frames that as `PreToolUse:Bash hook error:` rather than as
a decision — the agent should be told it was denied, not that the plumbing broke.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BRIDGE = REPO / "bridge" / "hook_bridge.py"
WRAPPER = REPO / "bridge" / "hook.sh"
PERMISSION_WRAPPER = REPO / "bridge" / "permission_hook.sh"

PAYLOAD = {
    "session_id": "session-1",
    "transcript_path": "/tmp/transcript.jsonl",
    "cwd": "/repo",
    "permission_mode": "default",
    "hook_event_name": "PreToolUse",
    "tool_name": "Bash",
    "tool_input": {"command": "docker compose down", "description": "Stop the stack"},
    "tool_use_id": "toolu_1",
}

PERMISSION_PAYLOAD = {
    "session_id": "session-1",
    "turn_id": "turn-1",
    "transcript_path": "/Users/me/.codex/sessions/2026/07/22/rollout-abc.jsonl",
    "cwd": "/repo",
    "permission_mode": "default",
    "hook_event_name": "PermissionRequest",
    "tool_name": "exec_command",
    "tool_input": {
        "cmd": "ps -ax",
        "justification": "Check whether the detached test process is still running.",
        "sandbox_permissions": "require_escalated",
    },
}


@contextmanager
def control_plane(
    *, status: int = 200, body: dict | None = None, raw: bytes | None = None, delay: float = 0.0
) -> Iterator[tuple[str, list[dict]]]:
    """A stand-in control plane that answers however a test needs it to."""
    received: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", 0))
            received.append(json.loads(self.rfile.read(length)))
            if delay:
                time.sleep(delay)
            payload = raw if raw is not None else json.dumps(body or {}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args: object) -> None:
            return None

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", received
    finally:
        server.shutdown()
        server.server_close()


def run(script: Path, payload: object = PAYLOAD, **env: str) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, str(script)] if script.suffix == ".py" else ["/bin/sh", str(script)]
    return subprocess.run(
        command,
        input=payload if isinstance(payload, str) else json.dumps(payload),
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin:/usr/local/bin", **env},
        timeout=30,
    )


def decision_of(result: subprocess.CompletedProcess[str]) -> dict:
    """Parse what the hook printed, the way Claude Code would."""
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    return output["hookSpecificOutput"]


# --- the path works ---------------------------------------------------------


def test_an_allowed_request_prints_allow() -> None:
    with control_plane(body={"decision": "allow", "reason": "Allowed by tg:4242."}) as (url, _):
        decision = decision_of(run(BRIDGE, HALYARD_URL=url))

    assert decision["permissionDecision"] == "allow"
    assert decision["hookEventName"] == "PreToolUse"
    assert decision["permissionDecisionReason"] == "Allowed by tg:4242."


def test_a_denied_request_prints_deny_with_the_reason_it_was_given() -> None:
    with control_plane(body={"decision": "deny", "reason": "Denied by tg:4242."}) as (url, _):
        decision = decision_of(run(BRIDGE, HALYARD_URL=url))

    assert decision["permissionDecision"] == "deny"
    # Claude Code hands this to the model verbatim, so the human's reason has to
    # survive the trip rather than being replaced by a generic message.
    assert decision["permissionDecisionReason"] == "Denied by tg:4242."


def test_the_payload_is_forwarded_without_being_reinterpreted() -> None:
    with control_plane(body={"decision": "allow", "reason": "ok"}) as (url, received):
        run(BRIDGE, HALYARD_URL=url)

    assert received[0] == {
        "session_id": "session-1",
        "agent_id": "claude-code",
        "tool": "Bash",
        "command": "docker compose down",
        "tool_use_id": "toolu_1",
        "cwd": "/repo",
        # Absent from the environment here, and sent as null rather than
        # omitted so the shape does not depend on where the hook ran.
        "project_dir": None,
        "role": None,
        # No transcript at that path, so no name — and no routing, which lands
        # everything in the default chat exactly as it would have anyway.
        "session_name": None,
        # No file path: this is a Bash call, and its whole argument is a
        # command rather than a destination.
        "file_path": None,
        # The tool call's own one-line summary. Only `justification` was read
        # before, which a Bash call does not have, so every card arrived as a
        # bare command with the intent left to be guessed from the shell.
        "reason": "Stop the stack",
        # The chat's own approval setting, and the hook that asked.
        "permission_mode": "default",
        "hook_event": "PreToolUse",
        # Asked of the person in this chat, so Halyard decides.
        "agent_approves": False,
        # Which call this is, for a yes given to it and no other.
        "call_digest": received[0]["call_digest"],
    }
    assert len(received[0]["call_digest"]) == 64


def test_a_tool_without_a_command_is_described_rather_than_dropped() -> None:
    payload = {**PAYLOAD, "tool_name": "Write", "tool_input": {"file_path": "/a", "content": "b"}}
    with control_plane(body={"decision": "allow", "reason": "ok"}) as (url, received):
        run(BRIDGE, payload, HALYARD_URL=url)

    # The destination, not the file. A `Write` carries its whole content in
    # `tool_input`, and putting that on a phone would bury the one fact worth
    # reading — while the path travels separately, for `writes:` to match on.
    assert received[0]["command"] == "Write /a"
    assert received[0]["file_path"] == "/a"


def test_a_codex_permission_request_prints_its_native_decision_shape() -> None:
    with control_plane(body={"decision": "allow", "reason": "Allowed by tg:4242."}) as (url, _):
        decision = decision_of(run(BRIDGE, PERMISSION_PAYLOAD, HALYARD_URL=url))

    assert decision == {
        "hookEventName": "PermissionRequest",
        "decision": {"behavior": "allow", "message": "Allowed by tg:4242."},
    }


def test_a_codex_permission_request_keeps_the_native_justification() -> None:
    with control_plane(body={"decision": "deny", "reason": "no"}) as (url, received):
        run(BRIDGE, PERMISSION_PAYLOAD, HALYARD_URL=url)

    assert received[0]["reason"] == ("Check whether the detached test process is still running.")


def test_the_permission_wrapper_denies_in_its_own_schema_when_halyard_is_down() -> None:
    decision = decision_of(
        run(PERMISSION_WRAPPER, PERMISSION_PAYLOAD, HALYARD_URL="http://127.0.0.1:1")
    )

    assert decision["hookEventName"] == "PermissionRequest"
    assert decision["decision"]["behavior"] == "deny"


# --- everything that can go wrong -------------------------------------------


def test_an_unreachable_control_plane_denies() -> None:
    # Port 1 is not going to be listening.
    decision = decision_of(run(BRIDGE, HALYARD_URL="http://127.0.0.1:1"))

    assert decision["permissionDecision"] == "deny"
    assert "could not be reached" in decision["permissionDecisionReason"]


def test_a_server_error_denies() -> None:
    with control_plane(status=500, body={"detail": "boom"}) as (url, _):
        decision = decision_of(run(BRIDGE, HALYARD_URL=url))

    assert decision["permissionDecision"] == "deny"


def test_an_unparseable_answer_denies() -> None:
    with control_plane(raw=b"<html>not json</html>") as (url, _):
        decision = decision_of(run(BRIDGE, HALYARD_URL=url))

    assert decision["permissionDecision"] == "deny"


def test_a_slow_control_plane_denies() -> None:
    with control_plane(body={"decision": "allow", "reason": "too late"}, delay=1.5) as (url, _):
        decision = decision_of(run(BRIDGE, HALYARD_URL=url, HALYARD_BRIDGE_TIMEOUT_SECONDS="0.3"))

    assert decision["permissionDecision"] == "deny"
    assert "did not answer" in decision["permissionDecisionReason"]


@pytest.mark.parametrize(
    "answer",
    [
        {},
        {"decision": None},
        {"decision": "ALLOW"},
        {"decision": "maybe"},
        {"decision": "allowed"},
        {"reason": "looks fine to me"},
    ],
)
def test_anything_that_is_not_exactly_allow_denies(answer: dict) -> None:
    with control_plane(body=answer) as (url, _):
        decision = decision_of(run(BRIDGE, HALYARD_URL=url))

    # A missing field, a typo, a casing difference, a decision this bridge has
    # never heard of. There is no benefit of the doubt to give here.
    assert decision["permissionDecision"] == "deny"


@pytest.mark.parametrize("stdin", ["", "not json at all", "[]", "null", '{"broken":'])
def test_an_unreadable_payload_denies(stdin: str) -> None:
    decision = decision_of(run(BRIDGE, stdin, HALYARD_URL="http://127.0.0.1:1"))

    assert decision["permissionDecision"] == "deny"


def test_a_denial_says_who_denied_it() -> None:
    decision = decision_of(run(BRIDGE, HALYARD_URL="http://127.0.0.1:1"))

    # The agent should be able to tell a Halyard denial from a Claude Code one.
    assert decision["permissionDecisionReason"].startswith("Denied by Halyard:")


# --- the wrapper, for failures the bridge never gets to handle ---------------


def test_the_wrapper_passes_a_real_decision_through() -> None:
    with control_plane(body={"decision": "allow", "reason": "ok"}) as (url, _):
        decision = decision_of(run(WRAPPER, HALYARD_URL=url))

    assert decision["permissionDecision"] == "allow"


def test_the_wrapper_denies_when_there_is_no_interpreter() -> None:
    decision = decision_of(run(WRAPPER, HALYARD_PYTHON="/nonexistent/python"))

    assert decision["permissionDecision"] == "deny"
    assert "could not run" in decision["permissionDecisionReason"]


def fake_python(tmp_path: Path, script: str) -> str:
    path = tmp_path / "fake-python"
    path.write_text(f"#!/bin/sh\n{script}\n")
    path.chmod(0o755)
    return str(path)


def test_the_wrapper_denies_when_the_bridge_prints_nonsense(tmp_path: Path) -> None:
    interpreter = fake_python(tmp_path, "echo 'Traceback (most recent call last):'; exit 1")

    decision = decision_of(run(WRAPPER, HALYARD_PYTHON=interpreter))

    # This is the case that matters: a crash before the bridge can print
    # anything exits non-zero with a traceback, which Claude Code reads as no
    # opinion and runs the command.
    assert decision["permissionDecision"] == "deny"


def test_the_wrapper_denies_a_decision_that_came_with_a_bad_exit_code(tmp_path: Path) -> None:
    allow = '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"allow"}}'
    interpreter = fake_python(tmp_path, f"echo '{allow}'; exit 1")

    decision = decision_of(run(WRAPPER, HALYARD_PYTHON=interpreter))

    # Well-formed output from a process that failed is not a decision to trust.
    assert decision["permissionDecision"] == "deny"


def test_the_wrapper_denies_when_the_bridge_prints_nothing(tmp_path: Path) -> None:
    interpreter = fake_python(tmp_path, "exit 0")

    decision = decision_of(run(WRAPPER, HALYARD_PYTHON=interpreter))

    # Empty stdout with a clean exit is how Claude Code spells "no opinion".
    assert decision["permissionDecision"] == "deny"


# --- the output relay, which fails open on purpose ---------------------------

RELAY = REPO / "bridge" / "relay.py"

STOP_PAYLOAD = {
    "session_id": "session-1",
    "transcript_path": "/tmp/t.jsonl",
    "cwd": "/repo",
    "hook_event_name": "Stop",
    "stop_hook_active": False,
    "last_assistant_message": "Done. All 234 tests pass.",
}


def run_relay(payload: object = STOP_PAYLOAD, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(RELAY)],
        input=payload if isinstance(payload, str) else json.dumps(payload),
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin:/usr/local/bin", **env},
        timeout=30,
    )


def test_the_relay_forwards_what_the_agent_said() -> None:
    with control_plane(body={"delivered": True}) as (url, received):
        result = run_relay(HALYARD_URL=url)

    assert result.returncode == 0
    assert received[0] == {
        "session_id": "session-1",
        "agent_id": "claude-code",
        "text": "Done. All 234 tests pass.",
        "cwd": "/repo",
        "project_dir": None,
        "role": None,
        "session_name": None,
    }


def test_the_relay_prints_nothing() -> None:
    with control_plane(body={"delivered": True}) as (url, _):
        result = run_relay(HALYARD_URL=url)

    # A Stop hook writing to stdout is a Stop hook making a decision. This one
    # has no opinion about anything.
    assert result.stdout == ""


@pytest.mark.parametrize(
    "payload",
    [
        {**STOP_PAYLOAD, "last_assistant_message": ""},
        {**STOP_PAYLOAD, "last_assistant_message": "   "},
        {k: v for k, v in STOP_PAYLOAD.items() if k != "last_assistant_message"},
        {**STOP_PAYLOAD, "last_assistant_message": None},
    ],
)
def test_a_turn_that_said_nothing_is_not_forwarded(payload: dict) -> None:
    with control_plane(body={"delivered": True}) as (url, received):
        result = run_relay(payload, HALYARD_URL=url)

    assert result.returncode == 0
    assert received == []


@pytest.mark.parametrize(
    "payload",
    [
        {**STOP_PAYLOAD, "transcript_path": None},
        {**STOP_PAYLOAD, "transcript_path": ""},
        {k: v for k, v in STOP_PAYLOAD.items() if k != "transcript_path"},
    ],
)
def test_a_thread_nobody_keeps_is_not_forwarded(payload: dict) -> None:
    """Codex Desktop's own side turns, such as the one drafting the next
    prompt: they say something, and nobody is having that conversation."""
    with control_plane(body={"delivered": True}) as (url, received):
        result = run_relay(payload, HALYARD_URL=url)

    assert result.returncode == 0
    assert result.stdout == ""
    assert received == []


@pytest.mark.parametrize("stdin", ["", "not json", "[]", "null"])
def test_an_unreadable_payload_is_dropped_quietly(stdin: str) -> None:
    result = run_relay(stdin, HALYARD_URL="http://127.0.0.1:1")

    assert result.returncode == 0
    assert result.stdout == ""


def test_an_unreachable_control_plane_does_not_disturb_the_turn() -> None:
    result = run_relay(HALYARD_URL="http://127.0.0.1:1")

    # The opposite rule to hook_bridge.py. A lost chat message is not a lost
    # decision, and blocking the agent over one would cost more than it saves.
    assert result.returncode == 0
    assert result.stdout == ""


def test_a_server_error_does_not_disturb_the_turn() -> None:
    with control_plane(status=500, body={"detail": "boom"}) as (url, _):
        result = run_relay(HALYARD_URL=url)

    assert result.returncode == 0
    assert result.stdout == ""


def test_a_slow_control_plane_does_not_hold_the_turn_open() -> None:
    with control_plane(body={"delivered": True}, delay=2.0) as (url, _):
        result = run_relay(HALYARD_URL=url, HALYARD_RELAY_TIMEOUT_SECONDS="0.3")

    assert result.returncode == 0
    assert result.stdout == ""


@pytest.mark.parametrize(
    ("payload", "hook"),
    [(PAYLOAD, "PreToolUse"), (PERMISSION_PAYLOAD, "PermissionRequest")],
)
def test_the_bridge_says_which_setting_the_chat_is_in_and_which_hook_asked(
    payload: dict, hook: str
) -> None:
    """So the cards the chat's own setting would have asked for — the ones
    that came by `PermissionRequest` — can be counted against Halyard's own."""
    with control_plane(body={"decision": "allow", "reason": "ok"}) as (url, received):
        run(BRIDGE, payload, HALYARD_URL=url)

    assert received[0]["permission_mode"] == "default"
    assert received[0]["hook_event"] == hook


def a_codex_rollout(tmp_path: Path, *reviewers: str) -> Path:
    """A rollout where Codex keeps it, with a `turn_context` per reviewer in
    turn, the last the chat's setting now, and a long tool output after it."""
    rollout = tmp_path / ".codex" / "sessions" / "2026" / "10" / "17" / "rollout-x.jsonl"
    rollout.parent.mkdir(parents=True)
    lines = [
        json.dumps(
            {
                "type": "turn_context",
                "payload": {"approval_policy": "on-request", "approvals_reviewer": who},
            },
            separators=(",", ":"),
        )
        for who in reviewers
    ]
    lines.append(json.dumps({"type": "event_msg", "payload": {"output": "x" * 300_000}}))
    rollout.write_text("\n".join(lines) + "\n")
    return rollout


@pytest.mark.parametrize(
    ("reviewers", "approves"),
    [(("user", "auto_review"), True), (("auto_review", "user"), False), ((), False)],
)
def test_codex_s_approve_for_me_is_read_from_its_rollout(
    tmp_path: Path, reviewers: tuple, approves: bool
) -> None:
    """Its payload says `default` either way; the newest turn says who approves."""
    rollout = a_codex_rollout(tmp_path, *reviewers)
    payload = {
        **PERMISSION_PAYLOAD,
        "hook_event_name": "PreToolUse",
        "transcript_path": str(rollout),
    }
    with control_plane(body={"decision": "allow", "reason": "ok"}) as (url, received):
        run(BRIDGE, payload, HALYARD_URL=url)

    assert received[0]["agent_id"] == "codex"
    assert received[0]["agent_approves"] is approves


@pytest.mark.parametrize(("mode", "approves"), [("auto", True), ("default", False)])
def test_claude_code_s_auto_mode_is_read_from_its_payload(mode: str, approves: bool) -> None:
    with control_plane(body={"decision": "allow", "reason": "ok"}) as (url, received):
        run(BRIDGE, {**PAYLOAD, "permission_mode": mode}, HALYARD_URL=url)

    assert received[0]["agent_approves"] is approves


def test_a_payload_without_a_mode_sends_none() -> None:
    bare = {k: v for k, v in PAYLOAD.items() if k not in ("permission_mode", "hook_event_name")}
    with control_plane(body={"decision": "allow", "reason": "ok"}) as (url, received):
        run(BRIDGE, bare, HALYARD_URL=url)

    assert received[0]["permission_mode"] is None
    assert received[0]["hook_event"] is None


def test_the_bridge_reports_which_project_the_call_came_from() -> None:
    with control_plane(body={"decision": "allow", "reason": "ok"}) as (url, received):
        run(BRIDGE, HALYARD_URL=url, CLAUDE_PROJECT_DIR="/Users/j/dev/agent-platform")

    # Passed on rather than turned into a name here: the bridge is a courier,
    # and deciding what to call a project is core's job.
    assert received[0]["project_dir"] == "/Users/j/dev/agent-platform"


def test_the_relay_reports_the_project_too() -> None:
    with control_plane(body={"delivered": True}) as (url, received):
        run_relay(HALYARD_URL=url, CLAUDE_PROJECT_DIR="/Users/j/dev/agent-platform")

    assert received[0]["project_dir"] == "/Users/j/dev/agent-platform"


def test_defer_prints_nothing_so_the_terminal_asks() -> None:
    with control_plane(body={"decision": "defer", "reason": "Halyard is paused."}) as (url, _):
        result = run(BRIDGE, HALYARD_URL=url)

    # Empty stdout is how a hook says it has no opinion; Claude Code then shows
    # its own prompt, the way it would if this hook were not installed. The
    # wrapper is what turns this into that — see the deferral tests below for
    # why the exit code has to carry the intent.
    assert result.stdout == ""


@pytest.mark.parametrize("word", ["DEFER", "deferred", "defer ", "pause", "skip"])
def test_only_the_exact_word_defers(word: str) -> None:
    with control_plane(body={"decision": word, "reason": "x"}) as (url, _):
        decision = decision_of(run(BRIDGE, HALYARD_URL=url))

    # Held to the same narrowness as allow. Anything else still denies.
    assert decision["permissionDecision"] == "deny"


# --- deferring through the wrapper -------------------------------------------
#
# This is the seam that broke once. `defer` was expressed as silence, and the
# wrapper reads silence as "the script died" — correctly, because that is what
# keeps a crash from being read as consent. So pausing turned into denying
# everything. Deliberate silence now travels by exit code, and these tests hold
# the two apart.


def test_a_deferred_decision_passes_through_the_wrapper_as_silence() -> None:
    with control_plane(body={"decision": "defer", "reason": "Halyard is paused."}) as (url, _):
        result = run(WRAPPER, HALYARD_URL=url)

    assert result.returncode == 0
    assert result.stdout == ""


def test_the_bridge_signals_a_deferral_with_its_exit_code() -> None:
    with control_plane(body={"decision": "defer", "reason": "paused"}) as (url, _):
        result = run(BRIDGE, HALYARD_URL=url)

    # Silence alone cannot carry the meaning, because a crash is also silent.
    assert result.stdout == ""
    assert result.returncode == 64


def test_a_silent_crash_still_denies(tmp_path: Path) -> None:
    interpreter = fake_python(tmp_path, "exit 1")

    decision = decision_of(run(WRAPPER, HALYARD_PYTHON=interpreter))

    # The invariant the exit code exists to protect: silence on its own is
    # still a failure, and a failure still denies.
    assert decision["permissionDecision"] == "deny"


def test_a_clean_but_silent_exit_still_denies(tmp_path: Path) -> None:
    interpreter = fake_python(tmp_path, "exit 0")

    decision = decision_of(run(WRAPPER, HALYARD_PYTHON=interpreter))

    assert decision["permissionDecision"] == "deny"


def test_the_defer_code_does_not_launder_output(tmp_path: Path) -> None:
    interpreter = fake_python(tmp_path, "echo 'unexpected chatter'; exit 64")

    decision = decision_of(run(WRAPPER, HALYARD_PYTHON=interpreter))

    # 64 means "I said nothing on purpose". A process that exits 64 while
    # printing something did not mean that, whatever it meant.
    assert decision["permissionDecision"] == "deny"


def test_the_bridge_reports_which_seat_the_session_is_in() -> None:
    with control_plane(body={"decision": "allow", "reason": "ok"}) as (url, received):
        run(BRIDGE, HALYARD_URL=url, HALYARD_ROLE="navigator")

    # Two sessions on one codebase are identical to a hook except for a
    # session_id that changes every restart, so the role comes from whoever
    # launched them.
    assert received[0]["role"] == "navigator"


def test_an_unset_role_is_null_rather_than_empty() -> None:
    with control_plane(body={"decision": "allow", "reason": "ok"}) as (url, received):
        run(BRIDGE, HALYARD_URL=url, HALYARD_ROLE="")

    # An empty string is not a role, and would fail validation as one.
    assert received[0]["role"] is None


def test_the_bridge_reads_the_session_name_from_its_transcript(tmp_path: Path) -> None:
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(
        '{"type":"ai-title","aiTitle":"generated name","sessionId":"s"}\n'
        '{"type":"custom-title","customTitle":"alpha-engine-navigator","sessionId":"s"}\n',
        encoding="utf-8",
    )
    payload = {**PAYLOAD, "transcript_path": str(transcript)}

    with control_plane(body={"decision": "allow", "reason": "ok"}) as (url, received):
        run(BRIDGE, payload, HALYARD_URL=url)

    # The desktop app has no shell to set HALYARD_ROLE in, so the session is
    # recognised by the name it already carries.
    assert received[0]["session_name"] == "alpha-engine-navigator"


def test_a_generated_title_is_used_only_when_there_is_no_chosen_one(tmp_path: Path) -> None:
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(
        '{"type":"ai-title","aiTitle":"run the ls command","sessionId":"s"}\n', encoding="utf-8"
    )
    payload = {**PAYLOAD, "transcript_path": str(transcript)}

    with control_plane(body={"decision": "allow", "reason": "ok"}) as (url, received):
        run(BRIDGE, payload, HALYARD_URL=url)

    # A chosen title is stable; a generated one moves with the conversation.
    assert received[0]["session_name"] == "run the ls command"


@pytest.mark.parametrize(
    "content",
    ["", "not json\n", '{"type":"assistant"}\n', '{"type":"custom-title","customTitle":""}\n'],
)
def test_an_unreadable_transcript_simply_yields_no_name(tmp_path: Path, content: str) -> None:
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(content, encoding="utf-8")
    payload = {**PAYLOAD, "transcript_path": str(transcript)}

    with control_plane(body={"decision": "allow", "reason": "ok"}) as (url, received):
        run(BRIDGE, payload, HALYARD_URL=url)

    # The transcript format is documented as internal and liable to change, so
    # failing to read it must cost nothing: no name means no routing.
    assert received[0]["session_name"] is None


# --- telling the runtimes apart ---------------------------------------------


@pytest.fixture
def bridge_module():
    """The bridge imported rather than run.

    Everything above drives it as a subprocess, which is how Claude Code and
    Codex use it and therefore what most of these tests should exercise. These
    four are about one pure function inside it, and a subprocess would only
    make the failure harder to read.
    """
    sys.path.insert(0, str(REPO / "bridge"))
    try:
        import hook_bridge

        yield hook_bridge
    finally:
        sys.path.remove(str(REPO / "bridge"))


def test_a_codex_payload_is_recognised_as_codex(bridge_module) -> None:
    """Nothing in either payload names its own runtime.

    It has to be inferred, and it matters: a Claude driver and a Codex driver
    are both `driver`, so a card that cannot say which one raised it belongs to
    neither seat and lands in the default chat. Which is exactly what happened.
    """
    body = bridge_module.build_body(
        {
            "session_id": "abc",
            "transcript_path": "/Users/me/.codex/sessions/2026/07/22/rollout-abc.jsonl",
            "tool_name": "Bash",
            "tool_input": {"command": "ls"},
        }
    )

    assert body["agent_id"] == "codex"


def test_a_claude_payload_is_still_claude(bridge_module) -> None:
    body = bridge_module.build_body(
        {
            "session_id": "abc",
            "transcript_path": "/Users/me/.claude/projects/-repo/abc.jsonl",
            "tool_name": "Bash",
            "tool_input": {"command": "ls"},
        }
    )

    assert body["agent_id"] == "claude-code"


#: A ZCode `PreToolUse`, as measured on 3.11.2 and cut down: Claude Code's fields
#: with camelCase copies beside them, and a transcript in a temporary directory.
ZCODE_PAYLOAD = {
    "session_id": "sess_97962403-5c1c-4d92-9756-8d8e264e8aae",
    "sessionId": "sess_97962403-5c1c-4d92-9756-8d8e264e8aae",
    "transcript_path": "/var/folders/m8/T/zcode-claude-hook-g49FKX/transcript.jsonl",
    "transcriptPath": "/var/folders/m8/T/zcode-claude-hook-g49FKX/transcript.jsonl",
    "cwd": "/repo",
    "hook_event_name": "PreToolUse",
    "hookEventName": "PreToolUse",
    "permission_mode": "build",
    "tool_name": "Bash",
    "toolName": "Bash",
    "tool_input": {"command": "ls -la", "description": "List files in current directory"},
    "tool_use_id": "call_9975f55e27eb444d9f895d57",
    "turnId": "turn-1",
}


def test_a_zcode_hook_is_zcode_because_it_says_so(
    bridge_module, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing in the call says so. Its transcript is a temporary copy in no
    runtime's home, so the path alone reads as Claude Code's — and a card filed
    under the wrong runtime goes to the wrong seat."""
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("HALYARD_RUNTIME", "zcode")

    body = bridge_module.build_body(ZCODE_PAYLOAD)

    assert body["agent_id"] == "zcode"
    assert body["command"] == "ls -la"
    assert body["reason"] == "List files in current directory"


def test_a_runtime_that_has_no_reason_to_declare_itself_cannot(bridge_module, monkeypatch) -> None:
    monkeypatch.setenv("HALYARD_RUNTIME", "something-else")

    assert bridge_module.build_body(ZCODE_PAYLOAD)["agent_id"] == "claude-code"


def a_zcode_project(tmp_path: Path, *, asks_here: bool = True) -> Path:
    """A project wired as `halyard wire` wires it, with or without the hook that
    brings ZCode's own questions here."""
    from halyard.agents.zcode import wiring

    project = tmp_path / "project"
    (project / ".git").mkdir(parents=True)
    wiring.install(project, REPO.resolve() / "bridge")
    if not asks_here:
        document = json.loads((project / wiring.CONFIG).read_text())
        del document["hooks"]["events"]["PermissionRequest"]
        (project / wiring.CONFIG).write_text(json.dumps(document))
    return project


@pytest.mark.parametrize(
    ("mode", "event", "asks_here", "approves"),
    [
        ("edit", "PreToolUse", True, True),
        ("build", "PreToolUse", True, True),
        # Full access asks almost nothing, and a mode not measured is not guessed.
        ("yolo", "PreToolUse", True, False),
        (None, "PreToolUse", True, False),
        # ZCode's own question is the person being asked: never left to anyone.
        ("edit", "PermissionRequest", True, False),
        # Left to the mode, a command would wait on a prompt at the desk.
        ("edit", "PreToolUse", False, False),
    ],
)
def test_a_zcode_chat_is_left_to_a_mode_that_asks_here(
    tmp_path: Path, mode: str | None, event: str, asks_here: bool, approves: bool
) -> None:
    project = a_zcode_project(tmp_path, asks_here=asks_here)
    payload = {**ZCODE_PAYLOAD, "hook_event_name": event, "permission_mode": mode}
    with control_plane(body={"decision": "allow", "reason": "ok"}) as (url, received):
        run(
            BRIDGE,
            payload,
            HALYARD_URL=url,
            HALYARD_RUNTIME="zcode",
            CLAUDE_PROJECT_DIR=str(project),
            HOME=str(tmp_path),
        )

    assert received[0]["agent_id"] == "zcode"
    assert received[0]["agent_approves"] is approves


@pytest.mark.parametrize(
    ("decision", "said"),
    [
        ("allow", {"behavior": "allow"}),
        ("deny", {"behavior": "deny", "message": "not on main"}),
    ],
)
def test_zcode_s_question_is_answered_in_its_own_schema(
    tmp_path: Path, decision: str, said: dict
) -> None:
    """Strict: one key it does not know fails the answer, and its allow is
    documented without a message."""
    payload = {**ZCODE_PAYLOAD, "hook_event_name": "PermissionRequest", "permission_mode": "edit"}
    with control_plane(body={"decision": decision, "reason": "not on main"}) as (url, _):
        result = run(
            PERMISSION_WRAPPER,
            payload,
            HALYARD_URL=url,
            HALYARD_RUNTIME="zcode",
            HOME=str(tmp_path),
            HALYARD_PYTHON=sys.executable,
        )

    assert decision_of(result) == {"hookEventName": "PermissionRequest", "decision": said}


def zcode_stop() -> dict:
    """The `Stop` that goes with `ZCODE_PAYLOAD`."""
    return {
        **{k: v for k, v in ZCODE_PAYLOAD.items() if not k.startswith(("tool", "hook"))},
        "hook_event_name": "Stop",
        "hookEventName": "Stop",
        "stop_hook_active": False,
        "last_assistant_message": "All three done.",
    }


def test_a_zcode_reply_reaches_the_control_plane_as_zcodes(tmp_path: Path) -> None:
    """ZCode's camelCase copies are what the relay took for Antigravity's; the
    hook's own declaration settles it, and the reply is the payload's own."""
    with control_plane(body={"delivered": True}) as (url, received):
        result = run_relay(
            zcode_stop(),
            HALYARD_URL=url,
            HALYARD_RUNTIME="zcode",
            CLAUDE_PROJECT_DIR="/repo",
            HOME=str(tmp_path),
        )

    assert result.returncode == 0
    assert received[0]["agent_id"] == "zcode"
    assert received[0]["text"] == "All three done."
    assert received[0]["project_dir"] == "/repo"


def test_a_codex_name_comes_from_the_index_not_the_transcript(
    bridge_module, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Claude Code writes the title into the conversation; Codex does not.

    Reading the transcript for a Codex session finds no name at all, which
    routes the card nowhere.
    """
    index = tmp_path / "session_index.jsonl"
    index.write_text(
        json.dumps({"id": "abc", "thread_name": "old-name"})
        + "\n"
        + json.dumps({"id": "abc", "thread_name": "alpha-engine-xdriver"})
        + "\n"
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path.parent))
    (tmp_path.parent / ".codex").mkdir(exist_ok=True)
    (tmp_path.parent / ".codex" / "session_index.jsonl").write_text(index.read_text())

    body = bridge_module.build_body(
        {
            "session_id": "abc",
            "transcript_path": "/Users/me/.codex/sessions/2026/07/22/rollout-abc.jsonl",
            "tool_name": "Bash",
            "tool_input": {"command": "ls"},
        }
    )

    # Appended, so the last line for an id wins — a renamed thread keeps its
    # seat rather than answering to a name it no longer has.
    assert body["session_name"] == "alpha-engine-xdriver"


def test_a_missing_codex_index_is_no_name_rather_than_a_crash(
    bridge_module, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No name means no seat, and the default chat — which is what would have
    happened anyway. A bridge that raises here denies a command instead."""
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

    body = bridge_module.build_body(
        {
            "session_id": "abc",
            "transcript_path": "/Users/me/.codex/sessions/2026/07/22/rollout-abc.jsonl",
            "tool_name": "Bash",
            "tool_input": {"command": "ls"},
        }
    )

    assert body["session_name"] is None


def zcode_sessions(home: Path, *rows: tuple) -> None:
    """ZCode's own database, with only what the bridge reads of its sessions."""
    database = home / ".zcode" / "cli" / "db" / "db.sqlite"
    database.parent.mkdir(parents=True)
    with closing(sqlite3.connect(database)) as db:
        db.execute(
            "CREATE TABLE session (id TEXT PRIMARY KEY, parent_id TEXT, "
            "title TEXT NOT NULL, title_source TEXT NOT NULL)"
        )
        db.executemany("INSERT INTO session VALUES (?, ?, ?, ?)", rows)
        db.commit()


def zcode_named(bridge_module, home: Path, monkeypatch: pytest.MonkeyPatch) -> str | None:
    """The name the bridge sends for `ZCODE_PAYLOAD`, with `home` as the home directory."""
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("HALYARD_RUNTIME", "zcode")
    return bridge_module.build_body(ZCODE_PAYLOAD)["session_name"]


def test_a_zcode_name_comes_from_zcodes_own_database(
    bridge_module, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No call carries it. ZCode keeps it under the same `sess_` id, so a seat
    can name its session as it does on every other runtime."""
    sid = ZCODE_PAYLOAD["session_id"]
    zcode_sessions(tmp_path, (sid, None, "alpha-engine-zdriver", "custom"))

    assert zcode_named(bridge_module, tmp_path, monkeypatch) == "alpha-engine-zdriver"


def test_a_zcode_session_still_under_its_first_prompt_has_no_name(
    bridge_module, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Until a title exists ZCode shows the first thing typed, which is a
    prompt — not a name, and not something to put on a card."""
    sid = ZCODE_PAYLOAD["session_id"]
    zcode_sessions(tmp_path, (sid, None, "delete the old reports", "first_input"))

    assert zcode_named(bridge_module, tmp_path, monkeypatch) is None


def test_a_zcode_subagent_goes_by_the_session_that_started_it(
    bridge_module, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = ZCODE_PAYLOAD["session_id"]
    zcode_sessions(
        tmp_path,
        ("sess_parent", None, "alpha-engine-zdriver", "custom"),
        (sid, "sess_parent", "Explore the loader", "generated"),
    )

    assert zcode_named(bridge_module, tmp_path, monkeypatch) == "alpha-engine-zdriver"


def test_no_zcode_database_is_no_name_rather_than_a_crash(
    bridge_module, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No name means the seat is found by its project, as before. A bridge
    that raised here would deny the command instead."""
    assert zcode_named(bridge_module, tmp_path, monkeypatch) is None


def test_a_zcode_reply_carries_its_sessions_title(tmp_path: Path) -> None:
    zcode_sessions(tmp_path, (ZCODE_PAYLOAD["session_id"], None, "alpha-engine-zdriver", "custom"))

    with control_plane(body={"delivered": True}) as (url, received):
        run_relay(zcode_stop(), HALYARD_URL=url, HALYARD_RUNTIME="zcode", HOME=str(tmp_path))

    assert received[0]["session_name"] == "alpha-engine-zdriver"


# --- Antigravity, whose Stop says what a turn did and never what it said ------


def antigravity_transcript(tmp_path: Path, records: list[dict]) -> Path:
    """A transcript where the assistant's turns are typed PLANNER_RESPONSE."""
    path = tmp_path / "transcript.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n")
    return path


def antigravity_stop(transcript: Path, *, termination: str | None = "NO_TOOL_CALL") -> dict:
    """The documented Stop payload. Note there is no message field in it."""
    payload = {
        "executionNum": 1,
        "error": "",
        "fullyIdle": True,
        "conversationId": "conv-1",
        "workspacePaths": ["/repo"],
        "transcriptPath": str(transcript),
        "modelName": "auto",
    }
    if termination is not None:
        payload["terminationReason"] = termination
    return payload


def test_the_relay_reads_antigravitys_reply_from_its_transcript(tmp_path: Path) -> None:
    """Its Stop payload carries `executionNum`, `terminationReason`, `error`
    and `fullyIdle` — what the turn did, never what it said. Every other
    runtime hands the text straight to the hook."""
    transcript = antigravity_transcript(
        tmp_path,
        [
            {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "earlier"},
            {"type": "TOOL_CALL", "status": "DONE", "content": "ls"},
            {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "All 234 tests pass."},
        ],
    )

    with control_plane(body={"delivered": True}) as (url, received):
        result = run_relay(antigravity_stop(transcript), HALYARD_URL=url)

    assert result.returncode == 0
    assert received[0]["agent_id"] == "antigravity"
    assert received[0]["text"] == "All 234 tests pass."


def test_the_relay_reads_antigravitys_camelcase_keys(tmp_path: Path) -> None:
    """`transcriptPath`, not `transcript_path`; `conversationId`, not
    `session_id`; the workspace instead of a `cwd`.

    The quieter half of the difference. Reading only the snake_case names
    returns nothing rather than failing, so every Antigravity turn looks like a
    turn that said nothing at all.
    """
    transcript = antigravity_transcript(
        tmp_path, [{"type": "PLANNER_RESPONSE", "status": "DONE", "content": "hello"}]
    )

    with control_plane(body={"delivered": True}) as (url, received):
        run_relay(antigravity_stop(transcript), HALYARD_URL=url)

    assert received[0]["session_id"] == "conv-1"
    assert received[0]["cwd"] == "/repo"


def test_an_unfinished_reply_is_not_relayed(tmp_path: Path) -> None:
    """A PLANNER_RESPONSE is written before it is complete, and a half-formed
    one would be sent as a sentence that stops mid-word and never corrected."""
    transcript = antigravity_transcript(
        tmp_path,
        [
            {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "the finished one"},
            {"type": "PLANNER_RESPONSE", "status": "IN_PROGRESS", "content": "the half-writ"},
        ],
    )

    with control_plane(body={"delivered": True}) as (url, received):
        run_relay(antigravity_stop(transcript), HALYARD_URL=url)

    assert received[0]["text"] == "the finished one"


def test_a_turn_that_said_nothing_is_not_relayed(tmp_path: Path) -> None:
    """A turn that only ran tools has nothing to forward."""
    transcript = antigravity_transcript(
        tmp_path, [{"type": "TOOL_CALL", "status": "DONE", "content": "ls"}]
    )

    with control_plane(body={"delivered": True}) as (url, received):
        result = run_relay(antigravity_stop(transcript), HALYARD_URL=url)

    assert result.returncode == 0
    assert received == []


def test_antigravity_s_stop_while_its_work_goes_on_says_so(tmp_path: Path) -> None:
    """It stops to wait for a command it left running and goes on when that
    ends. The words are its own, and not yet its answer."""
    transcript = antigravity_transcript(
        tmp_path, [{"type": "PLANNER_RESPONSE", "status": "DONE", "content": "Waiting for tests."}]
    )

    with control_plane(body={"delivered": True}) as (url, received):
        run_relay({**antigravity_stop(transcript), "fullyIdle": False}, HALYARD_URL=url)
        run_relay(antigravity_stop(transcript), HALYARD_URL=url)

    assert [body["text"] for body in received] == ["Waiting for tests."] * 2
    assert received[0]["still_working"] is True
    assert "still_working" not in received[1]


def test_a_subagent_s_stop_is_not_the_conversation_s_reply(tmp_path: Path) -> None:
    transcript = antigravity_transcript(
        tmp_path, [{"type": "PLANNER_RESPONSE", "status": "DONE", "content": "found it"}]
    )
    stop = antigravity_stop(transcript)

    with control_plane(body={"delivered": True}) as (url, received):
        run_relay({**stop, "rootConversationId": "conv-0"}, HALYARD_URL=url)
        run_relay({**stop, "rootConversationId": "conv-1"}, HALYARD_URL=url)

    assert [body["session_id"] for body in received] == ["conv-1"]
    assert received[0]["text"] == "found it"


@pytest.mark.parametrize("reason", ["ERROR", "MAX_INVOCATIONS", "SOMETHING_NEW"])
def test_an_antigravity_turn_that_stopped_without_a_reply_says_why(
    tmp_path: Path, reason: str
) -> None:
    """Skipped in silence, it looked from the phone like a turn still going.
    There is no `text`: what went wrong must never be taken for a reply."""
    transcript = antigravity_transcript(
        tmp_path, [{"type": "PLANNER_RESPONSE", "status": "DONE", "content": "stale reply"}]
    )
    stop = {**antigravity_stop(transcript, termination=reason), "error": "503 overloaded"}

    with control_plane(body={"delivered": True}) as (url, received):
        run_relay(stop, HALYARD_URL=url)

    [body] = received
    assert (body["stopped"], body["error"]) == (reason, "503 overloaded")
    assert "text" not in body


@pytest.mark.parametrize("reason", ["USER_CANCELED"])
def test_a_cancelled_antigravity_turn_says_nothing(tmp_path: Path, reason: str) -> None:
    """Whoever cancelled it knows. It must not replay the previous turn's
    `PLANNER_RESPONSE` from `transcript.jsonl` either; log the reason, exit 0."""
    transcript = antigravity_transcript(
        tmp_path, [{"type": "PLANNER_RESPONSE", "status": "DONE", "content": "stale reply"}]
    )
    log_dir = tmp_path / "logs"

    with control_plane(body={"delivered": True}) as (url, received):
        result = run_relay(
            antigravity_stop(transcript, termination=reason),
            HALYARD_URL=url,
            HALYARD_BRIDGE_LOG_DIR=str(log_dir),
        )

    assert result.returncode == 0
    assert result.stdout == ""
    assert received == []
    logs = list(log_dir.glob("bridge-*.log"))
    assert logs, "skipped termination should leave a note in the bridge log"
    assert f"terminationReason={reason}" in logs[0].read_text(encoding="utf-8")


def test_antigravity_missing_termination_reason_still_relays(tmp_path: Path) -> None:
    """Payloads without `terminationReason` still relay as before."""
    transcript = antigravity_transcript(
        tmp_path, [{"type": "PLANNER_RESPONSE", "status": "DONE", "content": "ok"}]
    )

    with control_plane(body={"delivered": True}) as (url, received):
        result = run_relay(antigravity_stop(transcript, termination=None), HALYARD_URL=url)

    assert result.returncode == 0
    assert received[0]["text"] == "ok"


def test_antigravity_truncated_content_reads_untruncated_text_from_transcript_full(
    tmp_path: Path,
) -> None:
    """When `transcript.jsonl` truncates `content`, `antigravity_reply` fetches
    the matching `step_index` from sibling `transcript_full.jsonl`."""
    sys.path.insert(0, str(REPO / "bridge"))
    try:
        import _settings
    finally:
        sys.path.remove(str(REPO / "bridge"))

    transcript = antigravity_transcript(
        tmp_path,
        [
            {"type": "PLANNER_RESPONSE", "status": "DONE", "step_index": 3, "content": "older"},
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "step_index": 7,
                "content": "short preview...",
                "truncated_fields": ["content"],
            },
        ],
    )
    full_text = "Full untruncated final report.\n" + ("Detailed line.\n" * 200)
    older = {"type": "PLANNER_RESPONSE", "status": "DONE", "step_index": 3, "content": "older"}
    (tmp_path / "transcript_full.jsonl").write_text(
        json.dumps(older)
        + "\n"
        + json.dumps(
            {"type": "PLANNER_RESPONSE", "status": "DONE", "step_index": 7, "content": full_text}
        )
        + "\n",
        encoding="utf-8",
    )

    assert _settings.antigravity_reply(str(transcript)) == full_text


def test_antigravity_truncated_content_falls_back_when_transcript_full_is_missing(
    tmp_path: Path,
) -> None:
    """If `transcript_full.jsonl` is absent, keep the truncated content rather
    than dropping the reply."""
    sys.path.insert(0, str(REPO / "bridge"))
    try:
        import _settings
    finally:
        sys.path.remove(str(REPO / "bridge"))

    transcript = antigravity_transcript(
        tmp_path,
        [
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "step_index": 7,
                "content": "preview only",
                "truncated_fields": ["content"],
            }
        ],
    )

    assert _settings.antigravity_reply(str(transcript)) == "preview only"


def test_relay_logs_safe_one_line_note_on_connection_error_and_exits_zero(
    tmp_path: Path,
) -> None:
    """Still fail-open (exit 0, empty stdout), but leave a content-free trace
    in the bridge log when posting to the control plane fails."""
    log_dir = tmp_path / "logs"
    secret_text = "do-not-write-this-reply-to-bridge-log"
    payload = {**STOP_PAYLOAD, "last_assistant_message": secret_text}

    result = run_relay(
        payload,
        HALYARD_URL="http://127.0.0.1:1",
        HALYARD_BRIDGE_LOG_DIR=str(log_dir),
    )

    assert result.returncode == 0
    assert result.stdout == ""
    logs = list(log_dir.glob("bridge-*.log"))
    assert logs
    logged = logs[0].read_text(encoding="utf-8")
    assert "Stop relay failed:" in logged
    assert secret_text not in logged


# --- the context a card used to arrive without ---------------------------------


def transcript_saying(tmp_path, said: str):
    """A Claude Code transcript whose last assistant turn is `said`."""
    import json as _json

    path = tmp_path / "t.jsonl"
    path.write_text(
        _json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": said}]}})
        + "\n"
    )
    return str(path)


def test_a_card_carries_the_tool_calls_own_summary() -> None:
    """`description` is in the payload and `justification` is not.

    Only the second was read, so a Bash approval arrived as a bare command and
    the reader had to infer the intent from the shell — on a phone, about
    something they were being asked to allow.
    """
    from hook_bridge import _context

    assert _context({"description": "Stop the stack"}, None) == "Stop the stack"


def test_the_tools_own_reason_is_the_whole_card(tmp_path) -> None:
    """And the conversation is left out of it.

    This used to carry both. Measured on forty real cards: thirty-eight had the
    agent's last message appended, averaging 203 characters against the
    reason's 45 — four fifths of the card about something else, on ninety-five
    per cent of cards. The last assistant message is a report to a person, not
    a justification for the command about to run.
    """
    from hook_bridge import _context

    said = "E2E 5/0, test-fast EXIT=0 (guards 825, contracts 362). The report is correct."
    found = _context({"description": "Stop the stack"}, transcript_saying(tmp_path, said))

    assert found == "Stop the stack"


def test_what_the_agent_said_answers_when_the_tool_gives_no_reason(tmp_path) -> None:
    """The fallback earns its place: a tool with no `description` would leave a
    card with nothing on it but a command."""
    from hook_bridge import _context

    said = "Removing the stale containers first, so the rebuild starts clean."

    assert _context({}, transcript_saying(tmp_path, said)) == said


def test_the_prose_is_bounded(tmp_path) -> None:
    """A card whose context scrolls is a card nobody finishes, and the command
    has to stay the thing being read."""
    from hook_bridge import CONTEXT_LIMIT, _context

    found = _context({}, transcript_saying(tmp_path, "x" * 5000))

    assert found is not None
    assert len(found) < CONTEXT_LIMIT + 100
    assert found.endswith("…")


def test_nothing_to_say_is_said_as_nothing() -> None:
    """`None`, not an empty string: the card renders a `Why:` line whenever
    there is a reason, and an empty one would be a heading over nothing."""
    from hook_bridge import _context

    assert _context({}, None) is None


def test_an_unreadable_transcript_costs_only_the_prose(tmp_path) -> None:
    """The summary is in the payload and must survive a transcript that is
    missing, rotated, or on a machine this hook cannot see."""
    from hook_bridge import _context

    assert _context({"description": "Run the tests"}, "/nowhere/t.jsonl") == "Run the tests"


# --- AskUserQuestion: the agent asking a person to choose --------------------
#
# A different shape from the gate above. The bridge sends the options to the
# phone and, when one comes back, answers the tool by *rewriting its input* —
# `permissionDecision: allow` with an `updatedInput.answers` object. Everything
# about this path fails open: no answer sends the choice back to the terminal.

ASK_PAYLOAD = {
    "session_id": "session-1",
    "transcript_path": "/tmp/transcript.jsonl",
    "cwd": "/repo",
    "hook_event_name": "PreToolUse",
    "tool_name": "AskUserQuestion",
    "tool_use_id": "toolu_ask",
    "tool_input": {
        "questions": [
            {
                "question": "Which is your favorite color?",
                "header": "Color",
                "options": [
                    {"label": "Red", "description": "A warm color."},
                    {"label": "Blue", "description": "A cool color."},
                ],
                "multiSelect": False,
            }
        ]
    },
}


def test_an_answered_question_is_filled_into_the_tool_input() -> None:
    with control_plane(body={"answer": "Red"}) as (url, received):
        decision = decision_of(run(BRIDGE, ASK_PAYLOAD, HALYARD_URL=url))

    # Not a plain allow — an allow that carries the answer, keyed by the exact
    # question text, so Claude Code proceeds as if the person had chosen it.
    assert decision["permissionDecision"] == "allow"
    assert decision["updatedInput"]["answers"] == {"Which is your favorite color?": "Red"}
    # The options the phone was offered were the ones the tool wrote.
    assert received[0]["options"][0]["label"] == "Red"
    assert received[0]["question"] == "Which is your favorite color?"
    # A lone question keeps the shape every control plane takes.
    assert "questions" not in received[0]


def test_a_question_nobody_answered_defers_to_the_terminal() -> None:
    with control_plane(body={"answer": None}) as (url, _):
        result = run(BRIDGE, ASK_PAYLOAD, HALYARD_URL=url)

    # The fail-open direction: say nothing, and the terminal picker takes it.
    assert result.stdout == ""
    assert result.returncode == 64


def test_an_answered_question_through_the_wrapper_prints_the_allow() -> None:
    with control_plane(body={"answer": "Blue"}) as (url, _):
        result = run(WRAPPER, ASK_PAYLOAD, HALYARD_URL=url)

    assert result.returncode == 0
    assert json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"]["answers"] == {
        "Which is your favorite color?": "Blue"
    }


def test_an_unanswered_question_through_the_wrapper_is_silence() -> None:
    with control_plane(body={"answer": None}) as (url, _):
        result = run(WRAPPER, ASK_PAYLOAD, HALYARD_URL=url)

    assert result.returncode == 0
    assert result.stdout == ""


def test_a_question_taking_several_picks_goes_to_the_phone_saying_so() -> None:
    payload = json.loads(json.dumps(ASK_PAYLOAD))
    payload["tool_input"]["questions"][0]["multiSelect"] = True

    with control_plane(body={"answer": "Red, Blue"}) as (url, received):
        decision = decision_of(run(BRIDGE, payload, HALYARD_URL=url))

    assert received[0]["multi_select"] is True
    assert decision["updatedInput"]["answers"] == {"Which is your favorite color?": "Red, Blue"}


def test_a_question_with_no_text_is_left_to_the_terminal_without_asking() -> None:
    payload = json.loads(json.dumps(ASK_PAYLOAD))
    payload["tool_input"]["questions"][0]["question"] = ""

    with control_plane(body={"answer": "Red"}) as (url, received):
        result = run(BRIDGE, payload, HALYARD_URL=url)

    # Nothing to key an answer by, and nothing to ask.
    assert result.returncode == 64
    assert received == []


def _with_a_second_question(**second) -> dict:
    payload = json.loads(json.dumps(ASK_PAYLOAD))
    payload["tool_input"]["questions"].append(
        {
            "question": "And a shape?",
            "header": "Shape",
            "options": [{"label": "Round"}, {"label": "Square"}],
            "multiSelect": False,
            **second,
        }
    )
    return payload


def test_several_questions_go_to_the_phone_and_all_answers_come_back() -> None:
    """Asked in one call, answered in one `answers` object keyed by each
    question's text — measured on Claude Code 2.1.310, a typed answer too."""
    answers = {"Which is your favorite color?": "Blue", "And a shape?": "a bit of both"}
    with control_plane(body={"answers": answers}) as (url, received):
        decision = decision_of(run(BRIDGE, _with_a_second_question(), HALYARD_URL=url))

    assert decision["permissionDecision"] == "allow"
    assert decision["updatedInput"]["answers"] == answers
    # All of them in one request, in the order the tool wrote them.
    assert [q["question"] for q in received[0]["questions"]] == [
        "Which is your favorite color?",
        "And a shape?",
    ]
    assert received[0]["questions"][1]["header"] == "Shape"
    assert "question" not in received[0]


def test_several_questions_with_one_left_unanswered_defer_to_the_terminal() -> None:
    answers = {"Which is your favorite color?": "Blue"}
    with control_plane(body={"answers": answers}) as (url, _):
        result = run(BRIDGE, _with_a_second_question(), HALYARD_URL=url)

    # Not half of them: the picker asks everything.
    assert result.stdout == ""
    assert result.returncode == 64


def test_several_questions_nobody_answered_defer_to_the_terminal() -> None:
    with control_plane(body={"answer": None, "answers": None}) as (url, _):
        result = run(BRIDGE, _with_a_second_question(), HALYARD_URL=url)

    assert result.stdout == ""
    assert result.returncode == 64


def test_a_question_taking_several_picks_among_several_goes_with_them() -> None:
    answers = {"Which is your favorite color?": "Red", "And a shape?": "Round, Square"}
    with control_plane(body={"answers": answers}) as (url, received):
        decision = decision_of(
            run(BRIDGE, _with_a_second_question(multiSelect=True), HALYARD_URL=url)
        )

    assert [q["multi_select"] for q in received[0]["questions"]] == [False, True]
    assert decision["updatedInput"]["answers"] == answers


def test_two_questions_with_the_same_text_go_to_the_control_plane_to_say_so() -> None:
    """Their answers would share one key. The control plane tells the phone
    and answers nothing, which leaves the call to the terminal."""
    payload = _with_a_second_question(question="Which is your favorite color?")

    with control_plane(body={"answer": None, "answers": None}) as (url, received):
        result = run(BRIDGE, payload, HALYARD_URL=url)

    assert len(received[0]["questions"]) == 2
    assert result.returncode == 64


def test_an_unreachable_control_plane_leaves_the_question_to_the_terminal() -> None:
    # Nothing listening on this port. The gate would deny here; a question falls
    # back to the desk instead.
    result = run(BRIDGE, ASK_PAYLOAD, HALYARD_URL="http://127.0.0.1:9")

    assert result.stdout == ""
    assert result.returncode == 64


# --- a call auto mode refused -------------------------------------------------

DENIED = REPO / "bridge" / "denied.py"

DENIED_PAYLOAD = {
    **PAYLOAD,
    "hook_event_name": "PermissionDenied",
    "permission_mode": "auto",
    "tool_name": "Bash",
    "tool_input": {"command": "./release.sh", "description": "Release"},
    "reason": "[Destructive or Unwanted Actions] It deploys.",
}


def test_a_yes_to_a_refused_call_tells_the_model_to_try_it_again() -> None:
    with control_plane(body={"decision": "allow", "reason": "ok"}) as (url, received):
        decision = decision_of(run(DENIED, DENIED_PAYLOAD, HALYARD_URL=url))

    assert decision == {"hookEventName": "PermissionDenied", "retry": True}
    [asked] = received
    assert asked["refused_by_agent"] is True
    assert asked["command"] == "./release.sh"
    assert asked["asks"] == ("run it once — auto mode refused it: Destructive or Unwanted Actions")


@pytest.mark.parametrize(
    "answer",
    [
        {"body": {"decision": "deny"}},
        {"body": {"decision": "defer"}},
        {"body": {}},
        {"raw": b"not json"},
        {"status": 500, "body": {"decision": "allow"}},
    ],
    ids=["no", "paused", "empty", "unreadable", "error"],
)
def test_anything_but_a_yes_leaves_the_call_refused(answer: dict) -> None:
    with control_plane(**answer) as (url, _):
        result = run(DENIED, DENIED_PAYLOAD, HALYARD_URL=url)

    assert (result.returncode, result.stdout) == (0, "")


def test_a_refused_call_stays_refused_with_nothing_listening() -> None:
    result = run(DENIED, DENIED_PAYLOAD, HALYARD_URL="http://127.0.0.1:9")

    assert (result.returncode, result.stdout) == (0, "")


@pytest.mark.parametrize(
    "changed",
    [
        {"reason": "Classifier unavailable"},
        {"reason": "Auto mode could not evaluate this action and is blocking it for safety"},
        {"hook_event_name": "PreToolUse"},
    ],
)
def test_a_refusal_no_yes_could_undo_asks_nobody(changed: dict) -> None:
    """Claude Code ignores `retry` for a refusal with no verdict."""
    with control_plane(body={"decision": "allow"}) as (url, received):
        result = run(DENIED, {**DENIED_PAYLOAD, **changed}, HALYARD_URL=url)

    assert result.stdout == ""
    assert received == []


def test_the_retry_is_known_as_the_same_call_and_anything_else_is_not() -> None:
    """Through both hooks: the refusal's card and the gate's own question."""
    same = {"command": "./release.sh", "description": "Try again", "timeout": 60000}
    calls = [
        same,
        {**same, "command": "./release.sh --force"},
        {**same, "dangerouslyDisableSandbox": True},
    ]
    with control_plane(body={"decision": "defer"}) as (url, received):
        run(DENIED, DENIED_PAYLOAD, HALYARD_URL=url)
        for tool_input in calls:
            run(
                BRIDGE,
                {**DENIED_PAYLOAD, "hook_event_name": "PreToolUse", "tool_input": tool_input},
                HALYARD_URL=url,
            )

    refused, retried, forced, unsandboxed = [asked["call_digest"] for asked in received]
    assert refused == retried
    assert len({refused, forced, unsandboxed}) == 3


# --- a turn `/stop` was pressed for -------------------------------------------

STOP_ASKED = REPO / "bridge" / "stop_asked.py"

STEP_PAYLOAD = {
    "hookEventName": "PreInvocation",
    "invocationNum": 3,
    "conversationId": "conv-1",
    "rootConversationId": "conv-1",
    "modelName": "gemini-4-neon-high",
    "lastUserInput": "something private",
}


def test_a_turn_asked_to_stop_is_ended_before_the_model_is_called() -> None:
    with control_plane(body={"stop": True}) as (url, received):
        result = run(STOP_ASKED, STEP_PAYLOAD, HALYARD_URL=url)

    # As documented for a `PreInvocation` that blocks. An unknown key at the top
    # would make Antigravity drop the whole answer.
    assert json.loads(result.stdout) == {
        "injectSteps": [{"errorMessage": {"userMessage": "Stopped from the phone, with Halyard."}}],
        "terminationBehavior": "terminate",
    }
    assert received == [
        {"agent_id": "antigravity", "session_id": "conv-1", "first": False, "subagent": False}
    ]


def test_the_step_hook_says_what_the_control_plane_reads() -> None:
    from halyard.api.app import TurnStepBody

    with control_plane(body={"stop": False}) as (url, received):
        run(STOP_ASKED, STEP_PAYLOAD, HALYARD_URL=url)

    assert set(received[0]) == set(TurnStepBody.model_fields)


@pytest.mark.parametrize(
    ("changed", "told"),
    [
        ({"invocationNum": 0}, {"session_id": "conv-1", "first": True, "subagent": False}),
        ({"conversationId": "sub-1"}, {"session_id": "conv-1", "first": False, "subagent": True}),
        # Antigravity before 2.38.0 names no root.
        (
            {"rootConversationId": None},
            {"session_id": "conv-1", "first": False, "subagent": False},
        ),
    ],
    ids=["first", "subagent", "no-root"],
)
def test_a_step_says_whose_turn_it_is(changed: dict, told: dict) -> None:
    with control_plane(body={"stop": False}) as (url, received):
        result = run(STOP_ASKED, {**STEP_PAYLOAD, **changed}, HALYARD_URL=url)

    assert json.loads(result.stdout) == {}
    assert received == [{"agent_id": "antigravity", **told}]


@pytest.mark.parametrize(
    "answer",
    [
        {"body": {}},
        {"body": {"stop": "yes"}},
        {"raw": b"not json"},
        {"status": 500, "body": {"stop": True}},
    ],
    ids=["empty", "not-a-yes", "unreadable", "error"],
)
def test_anything_but_a_clear_stop_lets_the_turn_go_on(answer: dict) -> None:
    with control_plane(**answer) as (url, _):
        result = run(STOP_ASKED, STEP_PAYLOAD, HALYARD_URL=url)

    assert (result.returncode, json.loads(result.stdout)) == (0, {})


@pytest.mark.parametrize("payload", [STEP_PAYLOAD, {}, [], "not json"])
def test_a_turn_goes_on_with_nothing_listening_or_nothing_to_read(payload: object) -> None:
    result = run(STOP_ASKED, payload, HALYARD_URL="http://127.0.0.1:9")

    assert (result.returncode, json.loads(result.stdout)) == (0, {})
