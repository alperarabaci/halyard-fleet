"""Sending a message into a running Claude Code session.

`claude -p --resume <session_id> "<text>"` continues the *same* session: same
id, same transcript, context intact. Measured — a session told to remember a
number answered with it from a separate process, and four turns issued from
four processes were afterwards recalled as one conversation. See
`docs/session-io-notes.md`.

That is what makes this different from a bot that keeps its own thread. A
message typed on a phone lands in the session itself, so whoever opens that
conversation later sees it in the history like any other turn.

**One writer at a time.** Two overlapping resumes of one session do not fail —
they fork silently, and one of them is simply absent from the conversation
afterwards. Nothing errors and the transcript still parses. So sends are
serialised per session here, and the session Halyard writes to should not also
be one somebody is typing into.

Runs on the host, not in a container: it needs the `claude` binary and the
credentials in the user's home directory.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

from halyard.agents.turns import (
    WEDGED_AFTER_SECONDS,
    LateFailure,
    Turns,
    end_group,
    say_started,
)
from halyard.core import calls as reported
from halyard.core import usage

logger = logging.getLogger(__name__)

#: When to conclude a turn is wedged rather than merely long. Not a budget —
#: see `agents/turns.py`, which explains what the old fifteen-minute budget did
#: to a turn that was working perfectly well.
DEFAULT_WEDGED_AFTER_SECONDS = WEDGED_AFTER_SECONDS

#: What `--effort` accepts. A closed set the CLI documents, so a typo can be
#: caught here rather than by a turn that fails a minute later.
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")

#: Model aliases the CLI names. A hint, not a gate — new models ship faster than
#: this project does, and rejecting one because it is not on a list written
#: months ago would be worse than passing it through and letting the CLI answer.
#: Override with HALYARD_CLAUDE_MODELS when something new appears.
DEFAULT_MODELS = ("opus", "sonnet", "haiku", "fable")

#: What a turn that may not edit anything is left with: the tools that read,
#: and the shell — which the project's gate puts in front of a person, where an
#: edit granted by `writes:` would go through without one. Passed with `=`, so
#: the list cannot swallow the prompt that follows it.
READING_TOOLS = "Read,Grep,Glob,Bash"

#: How long one line of `--output-format stream-json` may be. A tool's whole
#: result is on the line that reports it, and a file read is easily more than
#: the 64 KiB a stream reader allows by default. The same bound as Codex's.
LINE_LIMIT = 32 * 1024 * 1024

#: How Claude Code says its `PreToolUse` hook refused a call, at the start of
#: the `tool_result`: "PreToolUse:Bash hook error: <reason>". Measured on
#: 2.1.303.
_HOOK_REFUSED = re.compile(r"^PreToolUse:\S+ hook error:\s*")

#: Where each tool says what it read, in its `input`.
_READ_FROM = {"Read": ("file_path",), "Grep": ("pattern", "path"), "Glob": ("pattern", "path")}

#: No model override by default. Measured on a live Desktop-owned session:
#: `--resume` with no `--model` continued on that session's opus model. The
#: earlier haiku measurement came from a fresh headless prompt and was wrongly
#: applied to resumed sessions. Supplying a default here broke that inheritance.
DEFAULT_MODEL: str | None = None

#: Where the CLI usually is when PATH does not have it, which is the common case
#: for a service started outside a login shell.
_FALLBACK_BINARIES = (
    Path.home() / ".local" / "bin" / "claude",
    Path("/usr/local/bin/claude"),
    Path("/opt/homebrew/bin/claude"),
)

# Claude Desktop ships the Claude Code engine it uses for its open sessions.
# Running a different installed CLI version against a session owned by the app
# has regressed live transcript refresh in practice. Prefer the app's engine on
# macOS so the external resume writer and the desktop reader speak the same
# version. HALYARD_CLAUDE_BINARY remains an explicit escape hatch.
_DESKTOP_CLAUDE_CODE_DIR = (
    Path.home() / "Library" / "Application Support" / "Claude" / "claude-code"
)


def desktop_engine_readable() -> bool | None:
    """Whether that directory can be read. False when refused, None when absent.

    Two states `glob` collapses into one. `Path.glob` swallows a permission
    error while it walks and simply finds nothing, so a directory macOS is
    refusing to open looks exactly like a Claude Desktop that was never
    installed — and what follows is silent: the runner drops its preference for
    the app's own engine and uses whatever `claude` is on PATH, which is the
    arrangement measured to regress live transcript refresh.

    Measured on a Mac mini. This directory lives under `~/Library/Application
    Support`, which macOS counts as another application's data, so the first
    read prompts for `kTCCServiceSystemPolicyAppData` — and the prompt names
    whichever binary is responsible, in that case `uv`, because the service is
    started with `uv run`. `uv` carries no stable signing identity, so the
    grant is bound to that exact binary and a `uv` upgrade asks again. On a
    machine nobody is sitting at, "asks again" means "is refused".

    `os.listdir` is what separates them: it raises rather than returning empty.
    """
    try:
        os.listdir(_DESKTOP_CLAUDE_CODE_DIR)
    except PermissionError:
        return False
    except OSError:
        return None
    return True


def _desktop_claude_binary() -> str | None:
    """Return the newest Claude Code engine bundled with Claude Desktop."""

    def version_key(binary: Path) -> tuple[int, ...]:
        version = binary.parents[3].name
        return tuple(int(part) for part in re.findall(r"\d+", version))

    candidates = [
        candidate
        for candidate in _DESKTOP_CLAUDE_CODE_DIR.glob("*/claude.app/Contents/MacOS/claude")
        if candidate.is_file()
    ]
    if not candidates:
        return None
    return str(max(candidates, key=version_key))


def signed_in(binary: str | None = None) -> bool | None:
    """Whether the CLI can actually authenticate. `None` when it cannot be told.

    `claude auth status` answers in about a third of a second and costs no
    turn — measured — so there is no reason for `doctor` not to ask. It prints
    JSON with a `loggedIn` field.

    This is the gap that let a Mac mini look healthy and deliver nothing. The
    binary was present, `doctor` reported it, and every message failed with the
    CLI's own "Not logged in · Please run /login" — which was being written to
    stdout and thrown away. A binary that exists and cannot sign in is not a
    runtime you can send to.

    Three states, not two. `None` means the question could not be asked — an
    old CLI without the subcommand, a timeout — and is reported as unknown
    rather than as a failure. A checker that is confidently wrong is worse than
    one that states its limit: the obvious response to a false negative here is
    to go and re-authenticate something that was never signed out.
    """
    found = find_claude_binary(binary)
    if found is None:
        return None
    try:
        done = subprocess.run([found, "auth", "status"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    try:
        return bool(json.loads(done.stdout or "{}").get("loggedIn"))
    except ValueError:
        return None


def auth_method(binary: str | None = None) -> str | None:
    """Which credential the CLI would use, as it names it, or None if unasked.

    Worth reporting separately from *whether* it is signed in. The two failures
    look identical from outside and are fixed differently: a login that expired
    needs somebody at the keyboard, and a control plane running on the desktop
    login needs a token so that it stops needing one.

    `auth status` carries no expiry, measured on 2.1.246 — `loggedIn`,
    `authMethod`, `apiProvider` and nothing about time — so nothing here can
    warn ahead of the event. Naming the method is what is available.
    """
    found = find_claude_binary(binary)
    if found is None:
        return None
    try:
        done = subprocess.run([found, "auth", "status"], capture_output=True, text=True, timeout=15)
        method = json.loads(done.stdout or "{}").get("authMethod")
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return method if isinstance(method, str) and method else None


def find_claude_binary(configured: str | None = None) -> str | None:
    """Locate the CLI, preferring an explicit setting then Desktop's engine."""
    if configured:
        return configured if Path(configured).exists() else shutil.which(configured)
    if desktop := _desktop_claude_binary():
        return desktop
    found = shutil.which("claude")
    if found:
        return found
    for candidate in _FALLBACK_BINARIES:
        if candidate.exists():
            return str(candidate)
    return None


def _tokens(value: object) -> int:
    return value if isinstance(value, int) and value >= 0 else 0


def _dollars(value: object) -> float | None:
    return float(value) if isinstance(value, int | float) else None


def turns_used(
    answer: dict,
    *,
    purpose: str | None = None,
    project: str | None = None,
    work: str | None = None,
) -> list[usage.Turn]:
    """What one `--output-format json` answer used, as rows for
    `halyard.core.usage`.

    One per model under `modelUsage`, since a turn can use more than one; the
    turn's own `usage` when there is no such breakdown; nothing when there is
    neither. The shape was measured on 2.1.270, 2026-09-15.
    """
    session = str(answer["session_id"]) if answer.get("session_id") else None
    per_model = answer.get("modelUsage")
    if isinstance(per_model, dict) and per_model:
        return [
            usage.Turn(
                runtime="claude-code",
                session_id=session,
                model=str(model),
                purpose=purpose,
                project=project,
                input_tokens=_tokens(used.get("inputTokens")),
                output_tokens=_tokens(used.get("outputTokens")),
                cache_write_tokens=_tokens(used.get("cacheCreationInputTokens")),
                cache_read_tokens=_tokens(used.get("cacheReadInputTokens")),
                cost_usd=_dollars(used.get("costUSD")),
                work=work,
            )
            for model, used in per_model.items()
            if isinstance(used, dict)
        ]
    used = answer.get("usage")
    if not isinstance(used, dict):
        return []
    return [
        usage.Turn(
            runtime="claude-code",
            session_id=session,
            model=None,
            purpose=purpose,
            project=project,
            input_tokens=_tokens(used.get("input_tokens")),
            output_tokens=_tokens(used.get("output_tokens")),
            cache_write_tokens=_tokens(used.get("cache_creation_input_tokens")),
            cache_read_tokens=_tokens(used.get("cache_read_input_tokens")),
            cost_usd=_dollars(answer.get("total_cost_usd")),
            work=work,
        )
    ]


def _what(tool: str, given: object) -> str:
    """What a call read, from its `input`: a path, a pattern — `pattern in
    path` when it names one — or a command. Nothing else of the input."""
    if not isinstance(given, dict):
        return ""
    if tool in _READ_FROM:
        first, *rest = (str(given.get(key) or "") for key in _READ_FROM[tool])
        where = next((place for place in rest if place), "")
        return f"{first} in {where}" if where else first
    command = given.get("command")
    return command if isinstance(command, str) else ""


def _text_of(content: object) -> str:
    """A tool result's text, whether it came as a string or as blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(b.get("text") or "") for b in content if isinstance(b, dict))
    return ""


def heard(calls: reported.Calls, event: dict) -> None:
    """One event of a `stream-json` turn, into the calls it made: a `tool_use`
    in what the model said, and its `tool_result` in what came back next.

    A result marked `is_error` is a call that ran and failed — a file that is
    not there, a command that exited 1 — unless it is the hook refusing it,
    which the CLI says in so many words. Measured on 2.1.303.
    """
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return
    for block in content:
        if not isinstance(block, dict):
            continue
        if event.get("type") == "assistant" and block.get("type") == "tool_use":
            tool = str(block.get("name") or "?")
            calls.asked(str(block.get("id") or ""), tool, _what(tool, block.get("input")))
        elif event.get("type") == "user" and block.get("type") == "tool_result":
            ident = str(block.get("tool_use_id") or "")
            if not block.get("is_error"):
                calls.came_back(ident, reported.RAN)
            elif _HOOK_REFUSED.match(_text_of(block.get("content"))):
                calls.came_back(ident, reported.DENIED)
            else:
                calls.came_back(ident, reported.ERROR)


async def _streamed(process, calls: reported.Calls) -> tuple[bytes, bytes]:
    """A `stream-json` turn, read as it comes.

    Each call it makes goes into `calls` as it is heard, so a turn that runs
    out of time keeps what it did before. Its `result` event is handed back
    the way `--output-format json` printed the whole answer — the same fields,
    measured — so the answer is read from it exactly as before. With no
    `result`, whatever was not JSON is handed back instead, as the CLI
    answered before it was asked for JSON.
    """
    assert process.stdout is not None
    # Drained alongside, or a CLI with plenty to say on stderr fills the pipe
    # and stops writing to stdout.
    said_aside = asyncio.ensure_future(process.stderr.read()) if process.stderr else None
    result = b""
    other: list[bytes] = []
    try:
        async for line in process.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                other.append(line)
                continue
            if not isinstance(event, dict):
                continue
            calls.reported = True
            if event.get("type") == "result":
                result = line
            else:
                heard(calls, event)
        await process.wait()
        aside = await said_aside if said_aside is not None else b""
    except BaseException:
        if said_aside is not None:
            said_aside.cancel()
        raise
    return result.strip() or b"".join(other), aside


#: Ends a one-shot turn and everything it started — see `agents.turns`.
_end = end_group


class ClaudeCodeRunner:
    """Delivers a message into a Claude Code session by resuming it."""

    #: Whether `ask(..., system=...)` is a turn with no tools at all — not a
    #: file read, not a command, no MCP server — so it can only read what it
    #: is given. True here: `--tools=` and `--strict-mcp-config`. Not true of
    #: every runtime: Codex has nowhere to put a system prompt but in front of
    #: the text, and opencode keeps its tools. A job that needs this asks for
    #: it by this name rather than trusting whichever runtime is there.
    answers_without_tools = True

    def __init__(
        self,
        *,
        binary: str | None = None,
        wedged_after_seconds: float = DEFAULT_WEDGED_AFTER_SECONDS,
        models: tuple[str, ...] | None = None,
        default_model: str | None = DEFAULT_MODEL,
        oauth_token: str | None = None,
        usage_path: Path | None = None,
    ) -> None:
        self._known_models = models or DEFAULT_MODELS
        #: Where what each one-shot turn used is written: the control plane's
        #: database. None writes nothing. See `halyard.core.usage`.
        self._usage_path = usage_path
        self._default_model = default_model or None
        # A credential of our own for the turns this runner starts, so they do
        # not ride on the desktop login that expires while nobody is at the
        # keyboard. Never logged: it reaches the CLI through the environment of
        # one subprocess and appears in no argument list.
        self._oauth_token = (oauth_token or "").strip() or None
        # The path is *not* resolved here. A control plane runs for days, and
        # what it can reach changes underneath it: a CLI installed after
        # startup stayed invisible until a restart, and Claude Code's binary
        # lives under a version number, so an upgrade moves it and leaves a
        # long-running process pointing at a path that no longer exists.
        # Measured: `doctor` found codex and the runner did not, in the same
        # minute, because one had asked at startup and the other just now.
        self._configured = binary
        self._turns = Turns("claude-code", wedged_after=wedged_after_seconds)
        # Per-session overrides for turns *this* runner starts. A turn begun at
        # a keyboard uses whatever the app is set to; nothing here can reach it.
        self._models: dict[str, str] = {}
        self._efforts: dict[str, str] = {}

    @property
    def id(self) -> str:
        return "claude-code"

    @property
    def _binary(self) -> str | None:
        """Where the CLI is, asked now rather than remembered."""
        return find_claude_binary(self._configured)

    @property
    def available(self) -> bool:
        """Whether the CLI could be found at all.

        False in a container, which has no binary and no credentials — worth
        reporting plainly rather than discovering it on the first message.
        """
        return self._binary is not None

    def options(self, session_id: str | None = None) -> dict[str, tuple[tuple[str, ...], bool]]:
        """What can be chosen, as {name: (values, whether it is enforced)}.

        The adapter answers for itself so the channel can print it without
        knowing anything about a runtime. A second adapter — Codex, whatever
        comes after — replies with its own, and the command that shows this
        needs no change to cover it.

        Models are a hint: a name not on the list is still passed through,
        because a list written months ago should not be able to refuse a model
        that shipped this morning. Effort is enforced, because the CLI
        documents a closed set.

        `session_id` is ignored here — Claude Code accepts the same five effort
        levels whatever the model. It is in the signature because Codex does
        not, and one protocol answering for both beats two protocols.
        """
        return {"model": (self._known_models, False), "effort": (EFFORT_LEVELS, True)}

    def resolve(self, name: str):
        """Find a session by its name in the app, or by its id."""
        from halyard.agents.claude_code.sessions import find_session

        return find_session(name)

    def preferences(self, session_id: str) -> tuple[str | None, str | None]:
        """The model and effort this runner will use for that session.

        What will actually happen, not what was typed — so the model reported
        here is the configured default until somebody overrides it. Reporting
        the override alone would print nothing in the ordinary case and leave
        the real answer to be guessed.
        """
        return self._models.get(session_id) or self._default_model, self._efforts.get(session_id)

    def set_model(self, session_id: str, model: str | None) -> None:
        """Choose the model for turns started from a channel. None clears it."""
        if model:
            self._models[session_id] = model
        else:
            self._models.pop(session_id, None)

    def set_effort(self, session_id: str, effort: str | None) -> None:
        """Choose the reasoning effort. None clears it."""
        if effort:
            self._efforts[session_id] = effort
        else:
            self._efforts.pop(session_id, None)

    def last_error(self, session_id: str) -> str | None:
        """Why the last delivery to this session failed, if one did.

        Kept so the answer can travel to the person who asked. They are on a
        phone, away from the machine, and "check the control plane's log" is
        the one instruction they cannot follow — the log is on the machine they
        are away from. The reason was already printed by the CLI; it only had
        to be carried.
        """
        return self._turns.last_error(session_id)

    def busy(self, session_id: str) -> bool:
        """Whether a turn this runner started is still going in that session.

        Only what Halyard itself is doing — a turn somebody started at the desk
        is invisible from here, and claiming otherwise would be worse than
        saying nothing.
        """
        return self._turns.busy(session_id)

    def stop(self, session_id: str, cwd: str | None = None) -> bool:
        """End the turn sent from here into that session. Whether there was one."""
        return self._turns.stop(session_id)

    async def send(
        self,
        session_id: str,
        text: str,
        cwd: str | None = None,
        when_done: LateFailure | None = None,
        started: Callable[[str], object] | None = None,
    ) -> bool:
        """Resume the session with `text` as the next thing the user said.

        `cwd` is the directory the session belongs to. It matters: `--resume`
        looks for a conversation within the current project, so running it
        from anywhere else answers "No conversation found with session ID"
        even though the transcript is right there on disk.

        Returns when the message has been *accepted*, not when the turn is
        done. The reply was never read from here anyway — it comes back through
        the Stop hook and the relay, so a message sent from a phone and one
        typed at the desk arrive by one path — and waiting for work nobody was
        collecting is what turned a healthy fifteen-minute turn into a killed
        one. `when_done` covers the rest: it is called if an accepted turn then
        fails. `started` is called as the turn carrying it begins, after any
        turn this session had going, and answering False keeps it out.
        """
        if not self._binary:
            logger.error(
                "Cannot deliver a message: the claude CLI was not found. "
                "The control plane has to run on the host for this, not in a container."
            )
            return False
        if not text.strip():
            return False

        arguments = [self._binary, "-p", "--resume", session_id]
        if model := self._models.get(session_id) or self._default_model:
            arguments += ["--model", model]
        if effort := self._efforts.get(session_id):
            arguments += ["--effort", effort]
        arguments.append(text)

        return await self._turns.start(
            session_id,
            arguments,
            cwd=cwd,
            env=self._environment(),
            when_done=when_done,
            started=started,
        )

    async def ask(
        self,
        text: str,
        *,
        timeout: float = 180.0,
        model: str | None = None,
        cwd: Path | None = None,
        edits: bool = True,
        session_id: str | None = None,
        purpose: str | None = None,
        project: str | None = None,
        work: str | None = None,
        system: str | None = None,
        effort: str | None = None,
        started: Callable[[str], object] | None = None,
        calls: reported.Calls | None = None,
    ) -> str | None:
        """Run one prompt in a session of its own and return what came back.

        No `--resume`, which is the point. Everything else here writes *into* a
        conversation somebody is having, and two overlapping resumes of one
        session fork it silently — so work that is *about* a session, rather
        than part of it, has to happen somewhere else entirely. This is that
        somewhere else: a throwaway turn that reads what it is given and answers.

        `cwd` stands the turn inside a project instead of wherever Halyard was
        started — a check comparing a report against code has to be where that
        code is. Such a turn is kept out of the project's session history:
        nobody resumes it, and a list of every check ever run would bury the
        sessions somebody does come back to. `edits=False` leaves it
        `READING_TOOLS`. `session_id` is the id it runs under, chosen by the
        caller so that what the turn asks for can be recognised as it arrives.
        `effort` is `--effort`; without it the CLI uses its default for the
        model, which is not the same for every model. `started` is told the id
        the session runs under before the turn begins, so whoever started it can
        say the session is theirs before anything it does is heard from.

        `system` is for a turn that needs nothing but the text it is given: it
        replaces Claude Code's own system prompt, and the turn runs with no
        tools, no MCP server and nothing left in any session history. Claude
        Code's prompt and its tool definitions are most of what a one-shot turn
        costs — measured on 2026-09-23, a commit message carried 62,331 tokens
        of context as it was and 11,676 like this, for the same message.

        The answer is asked for as JSON, which carries what the turn used beside
        what it said. `purpose`, `project` and `work` go on the row that records it —
        see `halyard.core.usage`. Output that is not JSON is taken as the answer
        itself, as it was before.

        `calls` is for a turn whose reads have to be accounted for — an
        inspection's. It is asked for as `stream-json` instead, which says
        every tool call and how it came back as the turn goes, and each one is
        put in `calls`; the answer is still read from the `result` that ends
        it. Every other turn is left as it was.

        Returns None on every failure. The caller is producing a convenience —
        a record of what a session knew before it was compacted — and a session
        must not be held up, or changed, because that could not be produced.
        """
        binary = self._binary
        if not binary:
            # Said, because it was not: on a machine whose CLI had gone, every
            # inspection came back "the model did not answer" in 0.0s for a
            # day, and nothing anywhere said why.
            logger.warning(
                "No claude CLI here, so a one-shot turn did not run — `halyard doctor` says more"
            )
            return None
        if not text.strip():
            return None
        arguments = [binary, "-p", "--output-format", "json" if calls is None else "stream-json"]
        if calls is not None:
            # The CLI streams in print mode only with it.
            arguments.append("--verbose")
        if chosen := model or self._default_model:
            arguments += ["--model", chosen]
        if effort in EFFORT_LEVELS:
            arguments += ["--effort", effort]
        elif effort:
            # Left out rather than failing the turn: the CLI would refuse it,
            # and an inspection that does not run is worse than one at the
            # model's own effort. `halyard doctor` names it.
            logger.warning("%r is not an effort the claude CLI takes; running without it", effort)
        if system is not None:
            # `--tools=` with its `=`: the flag takes several values, and a
            # bare `--tools ""` would take the next argument as a tool as well.
            arguments += ["--tools=", "--strict-mcp-config", "--system-prompt", system]
        elif not edits:
            arguments.append(f"--tools={READING_TOOLS}")
        if session_id:
            arguments += ["--session-id", session_id]
        if cwd is not None or system is not None:
            arguments.append("--no-session-persistence")
        arguments.append(text)
        await say_started(started, session_id)
        try:
            process = await asyncio.create_subprocess_exec(
                *arguments,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
                env=self._environment(),
                start_new_session=True,
                **({} if calls is None else {"limit": LINE_LIMIT}),
            )
        except OSError:
            logger.warning("Could not start the claude CLI for a one-shot turn", exc_info=True)
            return None
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate() if calls is None else _streamed(process, calls),
                timeout=timeout,
            )
        except TimeoutError:
            _end(process)
            await process.wait()
            logger.warning("A one-shot turn ran past %.0fs; giving up on it", timeout)
            return None
        except ValueError:
            # A line longer than even `LINE_LIMIT`: the stream cannot be read
            # past it.
            _end(process)
            await process.wait()
            logger.warning("A one-shot turn said more on one line than can be read", exc_info=True)
            return None
        except asyncio.CancelledError:
            # Stopped by somebody. What the turn started is a process of its
            # own and would carry on for a check nobody is waiting on.
            _end(process)
            with contextlib.suppress(asyncio.CancelledError):
                await process.wait()
            raise
        if process.returncode != 0:
            reason = (
                (stderr or b"").decode("utf-8", "replace").strip()
                or (stdout or b"").decode("utf-8", "replace").strip()
                or "no output"
            )[:300]
            logger.warning("A one-shot turn failed (exit %s): %s", process.returncode, reason)
            return None
        printed = (stdout or b"").decode("utf-8", "replace").strip()
        try:
            answered = json.loads(printed)
        except ValueError:
            answered = None
        if not isinstance(answered, dict) or "result" not in answered:
            # How the CLI answered before it was asked for JSON: the text is
            # the answer, and there is nothing to record.
            return printed or None
        if self._usage_path is not None:
            turns = turns_used(answered, purpose=purpose, project=project, work=work)
            await asyncio.to_thread(usage.record, self._usage_path, turns)
        answer = str(answered.get("result") or "").strip()
        if answered.get("is_error"):
            logger.warning("A one-shot turn answered with an error: %s", answer[:300])
            return None
        return answer or None

    def _environment(self) -> dict[str, str]:
        """The environment one delivery runs in.

        A configured token is put in as `CLAUDE_CODE_OAUTH_TOKEN`, which is what
        `claude setup-token` mints and what a non-interactive run reads. It is
        set rather than defaulted: the whole point is to stop these turns
        depending on the desktop login, so a stale inherited value must not win.

        `ANTHROPIC_API_KEY` is deliberately left alone but *noticed*. It ranks
        above the token, and it bills per request against the API rather than
        against a subscription — so an inherited one silently changes both which
        credential is used and who pays. Saying so once is the difference
        between a surprise and a decision.
        """
        environment = os.environ.copy()
        if self._oauth_token:
            environment["CLAUDE_CODE_OAUTH_TOKEN"] = self._oauth_token
            if environment.get("ANTHROPIC_API_KEY"):
                logger.warning(
                    "ANTHROPIC_API_KEY is set and outranks HALYARD_CLAUDE_OAUTH_TOKEN, so "
                    "these turns authenticate with the API key and bill against the API "
                    "rather than the subscription. Unset it to use the token."
                )
        return environment
