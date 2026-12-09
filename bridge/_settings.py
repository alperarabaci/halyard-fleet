"""Where the bridges find the control plane, without being told every time.

A hook runs in whatever environment Claude Code was launched with. Requiring
`HALYARD_URL` to be exported in that shell means remembering it in every
terminal, on every machine, forever — and forgetting it does not produce a
helpful error. It produces a denied command, because the approval bridge fails
closed on a control plane it cannot reach.

So the bridges look it up instead. The address is a fact about the machine, and
it is already written down in the `halyard.yaml` the control plane reads.
Nothing needs to be configured twice.

Standard library only, and it never raises: a bridge that crashes reading its
own configuration is worse than one that falls back to the default.
"""

from __future__ import annotations

import json
import mmap
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

DEFAULT_URL = "http://127.0.0.1:8787"

#: Where the bridge writes down that it ran. Beside the control plane's own log
#: rather than inside it, because these are the lines the control plane never
#: sees: a hook that could not reach it, a hook that denied before asking, a
#: hook nobody is sure fired at all.
#:
#: That last one is why this exists. Whether a runtime actually invoked the
#: hook was, until now, unanswerable — the control plane records what arrives
#: and can say nothing about what never left.
BRIDGE_LOG_DIR = Path(__file__).resolve().parent.parent / "logs"


def bridge_log_path(when: datetime | None = None) -> Path:
    """This week's bridge log: `logs/bridge-2026-W35.log`.

    Split by writing to a week-stamped name rather than by rotating, because
    the writers here are not one process. Every hook every runtime fires runs
    one of these scripts, several at a time, each alive for under a second —
    and rotation means renaming a file out from under whoever else has it open.
    A name nobody has to agree on has no race in it.

    ISO week, so the number agrees with the year beside it in the days around
    New Year, where the calendar year and the ISO year part company.
    """
    override = (os.environ.get("HALYARD_BRIDGE_LOG_DIR") or "").strip()
    log_dir = Path(override) if override else BRIDGE_LOG_DIR
    return log_dir / f"bridge-{(when or datetime.now()).strftime('%G-W%V')}.log"


#: Searched in order, first hit wins. `halyard.yaml` is the file the control
#: plane is configured from; the home location exists for installs where the
#: bridges are referenced from somewhere else.
_CONFIG_FILES = (
    Path(__file__).resolve().parent.parent / "halyard.yaml",
    Path(__file__).resolve().parent.parent / "halyard.yml",
    Path.home() / ".halyard" / "config",
)


def _read_key(path: Path, key: str) -> str | None:
    """One scalar out of a `settings:` block, without a YAML parser.

    These scripts import nothing outside the standard library, on purpose —
    they run from a hook, in somebody else's process tree, with no virtualenv
    on the path. There is no `yaml` here and there will not be one.

    What is read is deliberately tiny: `KEY: value` lines, indented, under a
    top-level `settings:`. That covers what a bridge needs — an address —
    and nothing else. Anchors, nested maps, multi-line scalars and flow style
    are not understood, and a file using them for these two keys simply looks
    unset, which falls back to the default rather than to a wrong address.

    `KEY=value` is still accepted so an old `.halyard/config` keeps working.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None

    inside = False
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indented = raw[:1].isspace()
        if not indented:
            # A new top-level key ends the block this cares about.
            inside = raw.split(":", 1)[0].strip() == "settings"
            if "=" in raw:
                name, _, value = raw.partition("=")
                if name.strip() == key:
                    return value.strip().strip("\"'") or None
            continue
        if not inside:
            continue
        name, sep, value = raw.partition(":")
        if sep and name.strip() == key:
            return value.strip().strip("\"'") or None
    return None


def lookup(key: str, default: str) -> str:
    """Return `key` from the environment, then the config files, then `default`."""
    from_env = os.environ.get(key)
    if from_env:
        return from_env
    for path in _CONFIG_FILES:
        value = _read_key(path, key)
        if value:
            return value
    return default


def _url_from_bind(bind: str) -> str:
    """Turn `host:port` into the address a client on this machine would use.

    A server bound to every interface is still reached over loopback, and a
    bridge asked to connect to 0.0.0.0 is a bridge about to deny everything.
    """
    host, _, port = bind.rpartition(":")
    if not port.isdigit():
        return DEFAULT_URL
    if host in ("", "0.0.0.0", "::", "[::]", "*"):
        host = "127.0.0.1"
    return f"http://{host}:{port}"


def control_plane_url() -> str:
    """Where the control plane is reachable from this machine.

    Derived from `HALYARD_BIND`, which is the one place the address is written
    down. Three keys that had to be kept in agreement by hand — the bind, the
    published Docker port, and a URL — is three chances to get it wrong, and
    getting it wrong denies every command with a message about a port.

    `HALYARD_URL` still overrides, for the case the derivation cannot cover: a
    control plane on another machine, reached over Tailscale or WireGuard.
    """
    explicit = lookup("HALYARD_URL", "")
    if explicit:
        return explicit
    bind = lookup("HALYARD_BIND", "")
    return _url_from_bind(bind) if bind else DEFAULT_URL


def timeout(key: str, default: float) -> float:
    try:
        return float(lookup(key, str(default)))
    except ValueError:
        return default


#: How much of a transcript's tail to read looking for its title. Measured on a
#: 5 MB transcript: titles are rewritten repeatedly through the last few percent
#: of the file, and reading this much costs about a tenth of a millisecond.
TRANSCRIPT_TAIL_BYTES = 256 * 1024


def antigravity_title(conversation_id: str | None, home: Path | None = None) -> str | None:
    """An Antigravity conversation's name, from its annotation file.

    One line of protobuf text format — `title:"alpha-engine-driver" ...` — and
    nothing else in the conversation carries it. Read here rather than in core
    so the bridge can answer the only question routing asks, which seat this
    is, with the standard library alone.
    """
    if not conversation_id:
        return None
    root = home or Path.home() / ".gemini" / "antigravity"
    path = root / "annotations" / f"{conversation_id}.pbtxt"
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = re.search(r'title:\s*"((?:[^"\\]|\\.)*)"', text)
    return match.group(1) if match else None


def _antigravity_full_content(transcript: Path, step_index: object) -> str | None:
    """Read an untruncated `PLANNER_RESPONSE` from sibling `transcript_full.jsonl`."""
    if step_index is None:
        return None
    full_path = transcript.parent / "transcript_full.jsonl"
    found: str | None = None
    try:
        with full_path.open(encoding="utf-8", errors="replace") as handle:
            for raw in handle:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    record = json.loads(raw)
                except ValueError:
                    continue
                if (
                    isinstance(record, dict)
                    and record.get("step_index") == step_index
                    and record.get("type") == "PLANNER_RESPONSE"
                    and record.get("status") in (None, "DONE")
                ):
                    content = record.get("content")
                    if isinstance(content, str) and content.strip():
                        found = content
    except OSError:
        return None
    return found


def antigravity_reply(transcript_path: str | None) -> str | None:
    """What the agent last said, read out of its own transcript.

    The other two runtimes hand the turn's final message to the `Stop` hook.
    Antigravity's `Stop` payload carries no text at all — `executionNum`,
    `terminationReason`, `error`, `fullyIdle`, and the common fields — so the
    reply has to be read from `transcriptPath`, where each line is a record and
    the assistant's own turns are typed `PLANNER_RESPONSE`.

    Only records that finished are considered. A `PLANNER_RESPONSE` is written
    before it is complete, and relaying a half-formed one would send a sentence
    that stops mid-word and never correct it. When `truncated_fields` names
    `"content"`, the full text is read from the sibling `transcript_full.jsonl`
    matching `step_index`, falling back to `content` if that file is absent.
    """
    if not transcript_path:
        return None
    try:
        with open(transcript_path, encoding="utf-8", errors="replace") as handle:
            lines = handle.readlines()
    except OSError:
        return None
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict) or record.get("type") != "PLANNER_RESPONSE":
            continue
        if record.get("status") not in (None, "DONE"):
            continue
        truncated = record.get("truncated_fields")
        if isinstance(truncated, list) and "content" in truncated:
            full = _antigravity_full_content(Path(transcript_path), record.get("step_index"))
            if full:
                return full
        content = record.get("content")
        if isinstance(content, str) and content.strip():
            return content
    return None


def last_assistant_text(transcript_path: str | None) -> str | None:
    """What the agent said just before it asked to run something.

    This is the context a person has on screen and a card did not: the
    paragraph above the command, explaining what is being attempted. Without
    it an approval is a bare command and the reader has to infer the intent
    from the shell — which is guessing, on a phone, about something they are
    about to allow.

    Read from the transcript rather than the payload, because the payload does
    not carry it. Claude Code writes one JSON object per line; an assistant
    turn's `message.content` is a list of blocks, and the prose is the `text`
    ones. The tool call itself usually arrives in a record of its own, so the
    text being looked for is a few records back.

    Only the tail is read. These files reach several megabytes and this runs
    on every gated command.
    """
    if not transcript_path:
        return None
    try:
        with open(transcript_path, "rb") as handle:
            handle.seek(0, 2)
            handle.seek(max(0, handle.tell() - TRANSCRIPT_TAIL_BYTES))
            lines = handle.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None

    for line in reversed(lines):
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict) or record.get("type") != "assistant":
            continue
        blocks = (record.get("message") or {}).get("content")
        if not isinstance(blocks, list):
            continue
        said = " ".join(
            block.get("text", "").strip()
            for block in blocks
            if isinstance(block, dict) and block.get("type") == "text"
        ).strip()
        if said:
            return said
    return None


#: Runtimes whose hooks say which runtime they are, with `HALYARD_RUNTIME`.
#: Only those that need to: every other one is recognised from its payload.
DECLARED = frozenset({"zcode"})


def declared_runtime() -> str | None:
    """The runtime a hook's own command said it belongs to, if it said one.

    ZCode's hooks do, because nothing else about a call can. Its transcript is
    a temporary copy in no runtime's home, which reads as Claude Code's, and its
    payload carries camelCase copies of every field, which read as Antigravity's.
    A name outside `DECLARED` is ignored rather than trusted.
    """
    declared = (os.environ.get("HALYARD_RUNTIME") or "").strip()
    return declared if declared in DECLARED else None


def runtime_of(transcript_path: str | None) -> str:
    """Which agent produced this payload, from where it keeps its transcript.

    Codex files rollouts under `~/.codex/sessions/`, Claude Code under
    `~/.claude/projects/`. Nothing in either payload names its own runtime, and
    the control plane needs to know: with a Claude driver and a Codex driver
    both configured, a card that cannot say which one it came from goes to
    neither and lands in the default chat. A hook that says for itself — see
    `declared_runtime` — is taken at its word first.
    """
    declared = declared_runtime()
    if declared:
        return declared
    path = str(transcript_path or "")
    if "/.codex/" in path:
        return "codex"
    if "/antigravity/" in path or "/.gemini/" in path:
        return "antigravity"
    return "claude-code"


def codex_approvals_reviewer(transcript_path: str | None) -> str | None:
    """Who approves for this Codex chat right now: `auto_review` when the person
    chose "approve for me" in the app, `user` when they are asked.

    The hook payload does not say. Its `permission_mode` reads `default` either
    way — measured over 1,661 cards. Codex writes the setting into the rollout
    with every turn, as the `turn_context` record's `approvals_reviewer`, so
    the newest one is the chat's setting now. Found from the end, without
    reading the file: a rollout can be 150 MB, and this runs on every call.

    None when it cannot be read, which leaves the decision where it was.
    """
    if not transcript_path:
        return None
    try:
        with open(transcript_path, "rb") as handle:
            if os.fstat(handle.fileno()).st_size == 0:
                return None
            with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
                at = data.rfind(b'"type":"turn_context"')
                if at < 0:
                    return None
                start = data.rfind(b"\n", 0, at) + 1
                end = data.find(b"\n", at)
                record = json.loads(data[start : end if end >= 0 else len(data)])
    except (OSError, ValueError):
        return None
    payload = record.get("payload") if isinstance(record, dict) else None
    reviewer = payload.get("approvals_reviewer") if isinstance(payload, dict) else None
    return reviewer if isinstance(reviewer, str) else None


def codex_thread_name(session_id: str | None, home: Path | None = None) -> str | None:
    """A Codex session's name, which is not in its transcript.

    Claude Code writes the title into the conversation; Codex keeps it in
    `~/.codex/session_index.jsonl`, appended, so the last line for an id wins.
    Reading it here rather than in core keeps the bridge able to answer the
    only question routing asks — which seat is this — with the stdlib alone.

    Fails quietly. No name simply means no seat, and everything lands in the
    default chat exactly as it would have anyway.
    """
    if not session_id:
        return None
    index = (home or Path.home() / ".codex") / "session_index.jsonl"
    found = None
    try:
        with index.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if session_id not in line:
                    continue
                try:
                    record = json.loads(line)
                except Exception:
                    continue
                if record.get("id") == session_id and record.get("thread_name"):
                    found = str(record["thread_name"])
    except OSError:
        return None
    return found


#: Where ZCode keeps its sessions, titles included, under the home directory —
#: none of which is in a hook call. The application's own database rather than a
#: file meant for anybody else, so it is only ever opened read-only. Found by
#: ZCode itself on 3.11.2; the schema was read the same day.
ZCODE_DATABASE = Path(".zcode") / "cli" / "db" / "db.sqlite"

#: A title ZCode generated or a person set. The other `title_source` is
#: `first_input`: until a title exists, the session is shown under the first
#: thing somebody typed into it, which is a prompt, not a name, and not for a card.
ZCODE_NAMED = ("custom", "generated")

#: How far up a chain of sessions to go. A subagent's session is a child of the
#: one that started it, and its cards belong with that one's seat.
ZCODE_PARENTS = 8


def zcode_title(session_id: str | None, home: Path | None = None) -> str | None:
    """A ZCode session's title, which no hook call carries.

    ZCode keeps it in its own database under the same `sess_<uuid>` the call
    does. The topmost session's title is the one taken, so a subagent's cards
    go by the session somebody named. `home` is the user's home directory.

    Fails quietly, like the other lookups here: a missing database or a schema
    that has moved means no name, and a seat without one is found by its
    project, exactly as it was before anybody looked.
    """
    if not session_id:
        return None
    database = (home or Path.home()) / ZCODE_DATABASE
    if not database.is_file():
        return None
    found = None
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1.0)) as db:
            wanted: str | None = session_id
            for _ in range(ZCODE_PARENTS):
                if not wanted:
                    break
                row = db.execute(
                    "SELECT parent_id, title, title_source FROM session WHERE id = ?", (wanted,)
                ).fetchone()
                if row is None:
                    break
                found, wanted = row, row[0]
    except sqlite3.Error:
        return None
    if found is None or found[2] not in ZCODE_NAMED or not found[1]:
        return None
    return str(found[1])


#: The ZCode modes that ask the person before what matters, as the payload
#: spells them: "Ask before changes" (`build`) asks before every edit and
#: command, "Edit automatically" (`edit`) applies edits and asks before
#: commands. Both measured. Full access asks almost nothing, so it stays on the
#: gate, as does any mode not measured here.
ZCODE_ASKING_MODES = frozenset({"build", "edit"})


def zcode_asks_through_halyard(project_dir: str | None) -> bool:
    """Whether ZCode's own questions in this project reach Halyard: its
    `.zcode/config.json` switches hooks on and runs this checkout's
    `permission_hook.sh` on `PermissionRequest`.

    A call is left to ZCode's mode only then. Without that hook, a command ZCode
    asks about waits on a prompt at the desk that no phone sees, so a project
    that has not been wired again keeps the gate it had.
    """
    if not project_dir:
        return False
    ours = str(Path(__file__).resolve().parent / "permission_hook.sh")
    try:
        loaded = json.loads(
            (Path(project_dir) / ".zcode" / "config.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return False
    hooks = loaded.get("hooks") if isinstance(loaded, dict) else None
    if not isinstance(hooks, dict) or hooks.get("enabled") is not True:
        return False
    events = hooks.get("events") if isinstance(hooks.get("events"), dict) else {}
    groups = events.get("PermissionRequest")
    for group in groups if isinstance(groups, list) else []:
        handlers = group.get("hooks") if isinstance(group, dict) else None
        for handler in handlers if isinstance(handlers, list) else []:
            if not isinstance(handler, dict):
                continue
            arguments = handler.get("args") if isinstance(handler.get("args"), list) else []
            if ours in (handler.get("command"), *arguments):
                return True
    return False


def session_name(transcript_path: str | None) -> str | None:
    """The name shown on a session in the desktop app, if it can be found.

    Two Claude Code sessions on one codebase are indistinguishable to a hook
    except by `session_id`, which is a fresh UUID every time a session is
    resumed — useless for saying "this one is the navigator". The *name* is not:
    the same title was observed across three different session ids belonging to
    one named conversation.

    There is no name in the hook payload, so it is read out of the transcript,
    which the payload does point at. The transcript format is documented as
    internal and liable to change between releases, so this is written to fail
    quietly: no name simply means no routing, and everything lands in the
    default chat exactly as it would have anyway.

    A title the user set wins over one Claude generated, because the generated
    one changes as the conversation moves and the point of this is to be stable.
    """
    if not transcript_path:
        return None
    try:
        path = Path(transcript_path)
        with path.open("rb") as handle:
            handle.seek(max(0, path.stat().st_size - TRANSCRIPT_TAIL_BYTES))
            tail = handle.read()
    except OSError:
        return None

    custom = generated = None
    for raw in tail.split(b"\n"):
        if b"-title" not in raw:
            continue
        try:
            record = json.loads(raw)
        except Exception:
            continue
        if record.get("type") == "custom-title" and record.get("customTitle"):
            custom = str(record["customTitle"])
        elif record.get("type") == "ai-title" and record.get("aiTitle"):
            generated = str(record["aiTitle"])
    return custom or generated


def note(message: str) -> None:
    """Append one line to the bridge log, and never fail because of it.

    Wrapped completely: a gate that stops working because its log file is
    unwritable would be a worse failure than the one this is here to diagnose.
    """
    try:
        path = bridge_log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        # Append, and only ever append. Old weeks are tidied by the control
        # plane at startup, which is the one process here that is alone.
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"{datetime.now().isoformat(timespec='seconds')} {message}\n")
    except Exception:
        pass
