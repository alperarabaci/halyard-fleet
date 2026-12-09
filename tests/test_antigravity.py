"""The Antigravity adapter.

Everything asserted here was measured against a live Antigravity, and the
measurements are recorded in `docs/antigravity-payload-notes.md`. Where this
runtime differs from the other two the difference is the point of the test —
those are the places a shared protocol quietly gets one of its runtimes wrong.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import sys
from pathlib import Path

import pytest

from halyard.agents.antigravity import AntigravityRunner, find_session, list_named_sessions

BRIDGE = Path(__file__).resolve().parent.parent / "bridge"


def antigravity_home(root: Path, conversations: dict[str, str | None]) -> Path:
    """A fake ~/.gemini/antigravity: annotations for names, brain for ids."""
    (root / "annotations").mkdir(parents=True)
    for conversation_id, title in conversations.items():
        (root / "brain" / conversation_id).mkdir(parents=True)
        line = f'title:"{title}" ' if title else ""
        (root / "annotations" / f"{conversation_id}.pbtxt").write_text(
            line + "last_user_view_time:{seconds:1784928949 nanos:811000000}"
        )
    return root


# --- finding a conversation --------------------------------------------------


def test_a_name_comes_from_the_annotation_file(tmp_path: Path) -> None:
    """Nothing else carries it.

    The transcript has `content`, `created_at`, `source`, `status`,
    `step_index`, `thinking`, `tool_calls` and `type` — no name, no working
    directory, no model. Claude Code has all three in its transcript.
    """
    root = antigravity_home(tmp_path, {"abc": "alpha-engine-driver"})

    found = find_session("alpha-engine-driver", root=root)

    assert found is not None
    assert found.session_id == "abc"


def test_a_conversation_nobody_renamed_has_no_name(tmp_path: Path) -> None:
    """Its annotation file exists and simply has no `title:` field."""
    root = antigravity_home(tmp_path, {"abc": None})

    assert find_session("anything", root=root) is None
    assert list_named_sessions(root=root) == []


def test_a_raw_conversation_id_resolves_too(tmp_path: Path) -> None:
    """Telling somebody to go and name a conversation before it can be
    addressed is not an answer when the id is in front of them."""
    root = antigravity_home(tmp_path, {"abc": None})

    assert find_session("abc", root=root) is not None


def test_a_name_is_matched_however_it_is_typed(tmp_path: Path) -> None:
    root = antigravity_home(tmp_path, {"abc": "Alpha-Engine-Driver"})

    assert find_session("  alpha-engine-driver ", root=root) is not None


def test_the_directory_is_left_unset(tmp_path: Path) -> None:
    """It is knowable, but only from the running application.

    A listing should not fail because an app is closed, so `cwd` stays empty
    here and the runner asks when it needs it. The gate does not need it at
    all: `workspacePaths` arrives with every hook call.
    """
    root = antigravity_home(tmp_path, {"abc": "seat"})

    assert find_session("seat", root=root).cwd is None


# --- official sidecar outbox delivery ----------------------------------------


def test_nothing_can_be_chosen() -> None:
    """No model or effort overrides: Antigravity keeps the conversation's own."""
    options = AntigravityRunner().options()

    assert options["model"][0] == ()
    assert options["effort"][0] == ()


async def test_disconnected_sidecar_fails_fast_without_running_subprocesses(monkeypatch) -> None:
    """When Antigravity is closed or the sidecar is not enabled, `send()` fails
    immediately with a clear reason and spawns no external process."""
    ran = []

    async def no_process(*arguments, **_):
        ran.append(arguments)
        raise AssertionError("nothing should be run")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_process)
    runner = AntigravityRunner()

    assert runner.outbox_connected() is False
    assert await runner.send("abc", "build it") is False
    assert ran == []
    error = runner.last_error("abc") or ""
    assert "sidecar" in error.lower()
    assert "Antigravity" in error
    assert runner.busy("abc") is False


async def test_cli_conversation_is_refused_even_when_sidecar_is_connected() -> None:
    """`agy` CLI keeps its own store; nothing should enter the outbox for it."""
    now = [100.0]
    runner = AntigravityRunner(clock=lambda: now[0], is_cli_session=lambda sid: sid == "cli-1")
    assert await runner.take_outbox(wait_seconds=0.0) is None
    assert runner.outbox_connected() is True

    assert await runner.send("cli-1", "hello") is False
    assert "agy CLI" in (runner.last_error("cli-1") or "")
    assert await runner.take_outbox(wait_seconds=0.0) is None


async def test_outbox_long_poll_delivers_large_multiline_markdown_report() -> None:
    """A 35+ KB multi-line Markdown `close` report travels intact through the
    outbox long-poll and completes when the sidecar reports `ok=True`."""
    runner = AntigravityRunner(delivery_timeout=5.0)
    report = (
        "---\n"
        "# Close transition report\n\n"
        "- item starting with dash\n"
        "--looks-like-flag\n\n"
        + ("```diff\n- old line\n+ new line with unicode çğışöü\n```\n" * 800)
    )
    assert len(report.encode("utf-8")) > 35_000

    # Sidecar begins long-polling before the message is queued.
    poll_task = asyncio.create_task(runner.take_outbox(wait_seconds=2.0))
    await asyncio.sleep(0.02)
    assert runner.outbox_connected() is True

    send_task = asyncio.create_task(runner.send("conv-42", report))
    item = await poll_task
    assert item is not None
    assert item.session_id == "conv-42"
    assert item.text == report
    assert runner.busy("conv-42") is True

    assert runner.finish_outbox(item.delivery_id, ok=True) is True
    assert await send_task is True
    assert runner.busy("conv-42") is False
    assert runner.last_error("conv-42") is None


async def test_outbox_failure_is_not_retried_and_preserves_error() -> None:
    """Single attempt only: a failed delivery resolves `send()` as False,
    records the exact error, and leaves nothing re-queued in the outbox."""
    runner = AntigravityRunner(delivery_timeout=5.0)
    assert await runner.take_outbox(wait_seconds=0.0) is None

    send_task = asyncio.create_task(runner.send("conv-99", "ship it"))
    await asyncio.sleep(0.02)
    item = await runner.take_outbox(wait_seconds=0.5)
    assert item is not None

    assert runner.finish_outbox(item.delivery_id, ok=False, error="conversation not found") is True
    assert await send_task is False
    assert runner.last_error("conv-99") == "conversation not found"
    assert await runner.take_outbox(wait_seconds=0.0) is None


async def test_sidecar_heartbeat_expires_after_ttl() -> None:
    now = [10.0]
    runner = AntigravityRunner(sidecar_ttl=30.0, clock=lambda: now[0])

    assert await runner.take_outbox(wait_seconds=0.0) is None
    assert runner.outbox_connected() is True

    now[0] = 39.0
    assert runner.outbox_connected() is True

    now[0] = 41.0
    assert runner.outbox_connected() is False
    assert await runner.send("conv-1", "hello") is False
    assert "sidecar" in (runner.last_error("conv-1") or "").lower()


def test_the_runtime_spec_keeps_unattended_off_and_gate_off() -> None:
    from halyard.agents import registry

    spec = registry.get("antigravity")

    assert spec is not None
    assert spec.takes_no_messages == ""
    assert spec.refuses_unattended
    assert spec.hooks.gate is False
    assert spec.hooks.extra == ()
    assert spec.install_helper is not None
    assert spec.uninstall_helper is not None
    assert spec.check_wired is not None


def test_sidecar_script_passes_large_dash_prefixed_markdown_once_without_shell(
    tmp_path: Path,
) -> None:
    """`bridge/sidecar.py` calls `agentapi send-message --as-user -- <id> <text>`
    exactly once, preserving leading dashes and 40+ KB Markdown verbatim."""
    sys.path.insert(0, str(BRIDGE))
    try:
        import sidecar as sidecar_bridge
    finally:
        sys.path.remove(str(BRIDGE))

    captured = tmp_path / "argv.json"
    calls_file = tmp_path / "calls.txt"
    fake_agentapi = tmp_path / "fake-agentapi"
    fake_agentapi.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"with open({str(calls_file)!r}, 'a', encoding='utf-8') as f: f.write('1\\n')\n"
        f"with open({str(captured)!r}, 'w', encoding='utf-8') as f: json.dump(sys.argv[1:], f)\n"
        "print(json.dumps({'response': {'ok': True}}))\n",
        encoding="utf-8",
    )
    fake_agentapi.chmod(0o755)

    body = "---\n--flag-like-heading\n- bullet\n" + ("Line with `code` and $VAR\n" * 1600)
    assert len(body.encode("utf-8")) > 35_000

    ok, error = sidecar_bridge.deliver_message("conv-123", body, binary=str(fake_agentapi))

    assert (ok, error) == (True, None)
    assert calls_file.read_text(encoding="utf-8").splitlines() == ["1"]
    argv = json.loads(captured.read_text(encoding="utf-8"))
    assert argv == ["send-message", "--as-user", "--", "conv-123", body]


def test_sidecar_script_reports_json_error_and_never_retries(tmp_path: Path) -> None:
    """Even if `agentapi` exits 0 with a JSON `error` field (or exits non-zero),
    the sidecar fails after a single attempt and returns the error string."""
    sys.path.insert(0, str(BRIDGE))
    try:
        import sidecar as sidecar_bridge
    finally:
        sys.path.remove(str(BRIDGE))

    calls_file = tmp_path / "calls.txt"
    fake_agentapi = tmp_path / "fake-agentapi-err"
    fake_agentapi.write_text(
        f"#!{sys.executable}\n"
        "import json\n"
        f"with open({str(calls_file)!r}, 'a', encoding='utf-8') as f: f.write('1\\n')\n"
        "print(json.dumps({'response': {}, 'error': 'conversation is closed'}))\n",
        encoding="utf-8",
    )
    fake_agentapi.chmod(0o755)

    ok, error = sidecar_bridge.deliver_message("conv-123", "hi", binary=str(fake_agentapi))

    assert ok is False
    assert error == "conversation is closed"
    assert calls_file.read_text(encoding="utf-8").splitlines() == ["1"]


def test_sidecar_and_antigravity_adapter_never_read_tokens_or_process_tables() -> None:
    """Policy tripwire: no token variables, no `ps`/`lsof`, no `shell=True`, no
    listening TCP sockets in the sidecar or Antigravity runner."""
    repo = Path(__file__).resolve().parent.parent
    files = [
        repo / "bridge" / "sidecar.py",
        repo / "src" / "halyard" / "agents" / "antigravity" / "runner.py",
        repo / "src" / "halyard" / "agents" / "antigravity" / "sidecar.py",
    ]
    forbidden = (
        "ANTIGRAVITY_CSRF_TOKEN",
        "ANTIGRAVITY_LS_ADDRESS",
        "--csrf_token",
        "shell=True",
        "HTTPServer",
        "socket.bind",
        '"lsof"',
        '"ps"',
    )
    for path in files:
        source = path.read_text(encoding="utf-8")
        for banned in forbidden:
            assert banned not in source, f"{path.name} must not reference {banned!r}"


# --- the bridge --------------------------------------------------------------


@pytest.fixture
def bridge_module():
    sys.path.insert(0, str(BRIDGE))
    try:
        import hook_bridge

        yield hook_bridge
    finally:
        sys.path.remove(str(BRIDGE))


ANTIGRAVITY_PAYLOAD = {
    "toolCall": {"name": "run_command", "args": {"CommandLine": "npm test", "Cwd": "/w/p"}},
    "stepIdx": 19,
    "conversationId": "abc",
    "workspacePaths": ["/w/p"],
    "transcriptPath": (
        "/Users/me/.gemini/antigravity/brain/abc/.system_generated/logs/transcript.jsonl"
    ),
}


def test_the_bridge_reads_antigravitys_own_field_names(bridge_module) -> None:
    """`toolCall.args.CommandLine`, not `tool_input.command`. A third spelling
    of the same idea, and the matcher has been wrong once already for this."""
    body = bridge_module.build_body(ANTIGRAVITY_PAYLOAD)

    assert body["agent_id"] == "antigravity"
    assert body["tool"] == "run_command"
    assert body["command"] == "npm test"
    assert body["cwd"] == "/w/p"


def test_the_workspace_arrives_with_the_call(bridge_module) -> None:
    """Which matters here more than elsewhere: nothing in an Antigravity
    transcript records where the work is happening."""
    payload = {**ANTIGRAVITY_PAYLOAD, "toolCall": {"name": "run_command", "args": {}}}

    assert bridge_module.build_body(payload)["cwd"] == "/w/p"


@pytest.mark.parametrize(
    ("runtime", "expected_key", "forbidden_key"),
    [
        ("antigravity", "decision", "hookSpecificOutput"),
        ("claude-code", "hookSpecificOutput", "decision"),
        ("codex", "hookSpecificOutput", "decision"),
    ],
)
def test_each_runtime_gets_its_own_dialect_and_only_its_own(
    bridge_module, runtime: str, expected_key: str, forbidden_key: str
) -> None:
    """The measured safety property, and the reason the shapes are not merged.

    Against a live Antigravity, with a hook proven by a witness file to have
    fired, on a command nobody had approved before:

        hookSpecificOutput alone     the command ran
        both keys in one object      the command ran
        flat `decision` alone        blocked, with no prompt at all

    The extra key is not ignored — it stops the answer being understood, and an
    answer that is not understood is an approval.
    """
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        bridge_module.emit("PreToolUse", "deny", "because", runtime)

    answer = json.loads(buffer.getvalue())
    assert expected_key in answer
    assert forbidden_key not in answer


# --- an approval that actually approves --------------------------------------


def emitted(bridge_module, decision: str, runtime: str, grant: str | None = None) -> dict:
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        bridge_module.emit("PreToolUse", decision, "approved from Telegram", runtime, grant=grant)
    return json.loads(buffer.getvalue())


def test_an_approved_command_is_granted_not_merely_unopposed(bridge_module) -> None:
    """`allow` alone means this hook does not object.

    It is not the same as the tool being permitted: Antigravity's own
    permission layer still stops and asks, so somebody who has already answered
    on their phone gets asked again at the desk — which is the thing Halyard
    exists to remove. `permissionOverrides` is documented as the way to
    override default tool permissions, and it is what closes that gap.
    """
    answer = emitted(bridge_module, "allow", "antigravity", grant="git push")

    assert answer["permissionOverrides"], "an allow with no grant is a second prompt"


def test_the_grant_names_the_command_exactly_as_it_is(bridge_module) -> None:
    """A literal, not a pattern. Four live runs, one success.

    `command(echo halyard-override-1)` was granted; the same shape with an
    escaped full stop was not, an absence was not, and `command(*)` was not.
    Every failure was a string that differed from the command.
    """
    answer = emitted(bridge_module, "allow", "antigravity", grant="echo halyard-override-1")

    assert "command(echo halyard-override-1)" in answer["permissionOverrides"]


def test_nothing_about_the_command_is_rewritten(bridge_module) -> None:
    """Brackets, quotes, full stops and non-ASCII all go through untouched.

    Escaping them, and then replacing them with a wildcard, were both attempts
    to be clever about a field that wants the command as it is — and each cost
    a live run and a second prompt for somebody who had already answered.
    """
    command = 'echo "a (b). ç"'

    answer = emitted(bridge_module, "allow", "antigravity", grant=command)

    assert f"command({command})" in answer["permissionOverrides"]
    assert f"unsandboxed({command})" in answer["permissionOverrides"]


def test_the_sandbox_form_is_still_sent_though_it_is_ignored(bridge_module) -> None:
    """Kept deliberately, and pinned so it is not tidied away.

    Antigravity ignores an `unsandboxed` override from a hook by design —
    honouring one would let whoever controls the hook run unsandboxed code on
    the machine. The shape is right and only the policy refuses it, so this is
    the line that starts working if that policy ever gains a way to say yes.
    Establishing the spelling took six live runs; rediscovering it should not
    be the price of a cleanup.
    """
    granted = emitted(bridge_module, "allow", "antigravity", grant="whoami")["permissionOverrides"]

    assert granted == ["command(whoami)", "unsandboxed(whoami)"]


def test_a_denial_grants_nothing(bridge_module) -> None:
    """Obvious, and worth a test precisely because it is: a deny that also
    handed out a permission would read as a refusal and act as consent."""
    answer = emitted(bridge_module, "deny", "antigravity", grant="git push")

    assert "permissionOverrides" not in answer


def test_no_grant_is_offered_when_there_is_no_command(bridge_module) -> None:
    """An empty override is still an override, and what it would grant is
    unknowable from here."""
    answer = emitted(bridge_module, "allow", "antigravity", grant=None)

    assert "permissionOverrides" not in answer


@pytest.mark.parametrize("runtime", ["claude-code", "codex"])
def test_the_other_runtimes_never_see_that_field(bridge_module, runtime: str) -> None:
    """The measured rule, again: a payload that tries to serve every runtime
    serves none. An unrecognised key here does not get ignored — it stopped the
    whole answer being understood, and an unreadable answer is an approval."""
    answer = emitted(bridge_module, "allow", runtime, grant="git push")

    assert "permissionOverrides" not in answer
    assert "hookSpecificOutput" in answer


def test_the_grant_is_never_persisted_by_us(bridge_module) -> None:
    """Stated here because the whole scoping argument rests on it.

    The grant is only momentary because Antigravity forgets it after the call.
    Measured: a command granted this way never reached
    `~/.gemini/config/projects/<id>.json`, where the permissions somebody
    actually gave it are kept. Nothing in Halyard writes there, and nothing
    should start.
    """
    answer = emitted(bridge_module, "allow", "antigravity", grant="echo hello")

    assert set(answer) == {"decision", "reason", "permissionOverrides"}
