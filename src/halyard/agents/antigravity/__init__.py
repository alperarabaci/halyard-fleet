"""Antigravity as an agent runtime."""

import shutil

from halyard.agents.antigravity import sidecar
from halyard.agents.antigravity.runner import (
    AntigravityRunner,
    find_antigravity_binary,
)
from halyard.agents.antigravity.sessions import find_session, list_named_sessions
from halyard.agents.base import SessionRef
from halyard.agents.spec import Hooks, RuntimeSpec, late


def _present() -> bool:
    """The application or its CLI, either of which is worth wiring for.

    A PATH lookup is the wrong question here. Antigravity bundles its binaries
    inside `Antigravity.app` and puts nothing on PATH, so `which` reports it
    missing on the one machine where it is certainly installed — and this is
    the runtime that cannot be reached any other way.
    """
    return find_antigravity_binary() is not None or bool(shutil.which("agy"))


def _runner(settings=None) -> AntigravityRunner:
    """Takes nothing from settings; the argument is the shared shape."""
    return AntigravityRunner()


def _claims_model(model: str) -> bool:
    """`gemini-3-pro`, `gemini-3-flash`: the models only Antigravity runs here.

    Claimed so that a one-shot turn naming one is known to be asked of
    Antigravity and refused for it — see `UNATTENDED` — rather than handed to
    the default runtime, which has no such model and fails the turn with
    nothing to say why.
    """
    return model.strip().lower().startswith("gemini-")


#: Why Halyard puts no work to Antigravity by itself. What a person sends goes,
#: a hand-run transition among it, and replies come back; an inspection, a
#: commit message or a workflow step would be Halyard driving it unattended.
UNATTENDED = (
    "Google suspends accounts over automated use of Antigravity, so Halyard only "
    "carries what a person sends it and what it says back"
)


def _check_available(health: dict | None = None, **_) -> list[tuple[str, str]]:
    """Installed, and — when the control plane answered — whether the sidecar is connected."""
    if find_antigravity_binary() is None:
        return [("fail", "Antigravity is not installed on this machine")]
    if not isinstance(health, dict):
        return []
    outbox = health.get("outbox_connected")
    if not isinstance(outbox, dict) or "antigravity" not in outbox:
        return []
    if outbox["antigravity"]:
        return [("ok", "Halyard sidecar is connected")]
    lines = [
        (
            "warn",
            "Halyard sidecar is not connected — messages cannot be sent until "
            "Antigravity is open with the sidecar enabled",
        )
    ]
    if not sidecar.is_enabled():
        lines.append(
            (
                "",
                f'enable "{sidecar.SIDECAR_ID}" under "sidecars" in '
                f"{sidecar.user_config_path()} and restart Antigravity",
            )
        )
    else:
        lines.append(("", "open or restart Antigravity so it launches the sidecar"))
    return lines


def _check_session(ref, **_) -> list[tuple[str, str]]:
    """Findable and unreachable, which is the pair worth printing.

    A conversation the `agy` CLI owns resolves perfectly — the name is right,
    the seat looks configured — and every message to it is refused, because the
    CLI keeps a separate store the application cannot see and
    `agy --conversation` starts a new conversation rather than continuing the
    one named.
    """
    from halyard.agents.antigravity.sessions import is_cli

    if not is_cli(ref.session_id):
        return []
    return [
        ("fail", "that conversation belongs to the agy CLI, not the app,"),
        ("", "and the CLI keeps a separate store the application"),
        ("", "cannot see. Nothing can be sent to it — reopen the"),
        ("", "work in the Antigravity application and name that."),
    ]


#: What the registry finds. See `halyard.agents.spec`.
#:
#: The third spelling of one idea: Claude Code says `Bash`, Codex says `Bash`
#: or `exec`, Antigravity says `run_command`.
#:
#: Its settings document is shaped differently from both. Every top-level key
#: is a hook *name* rather than an event, so the file is a namespace and two
#: tools can gate one project without either knowing about the other — and
#: only the tool events wrap their handlers in a `matcher`/`hooks` group. A
#: `Stop` written in the grouped shape has no `command` where Antigravity looks
#: for one, so the relay never runs while everything reports itself wired.
#:
#: The relay and the hook that ends a turn `/stop` was pressed for are wired in
#: `.agents/hooks.json` (no gate — see `gate=False`), alongside the global sidecar
#: definition installed by `install_helper` for operator-initiated message
#: delivery.
RUNTIME = RuntimeSpec(
    name="antigravity",
    human="Antigravity",
    binary="agy",
    prefix="g",
    hooks=Hooks(
        settings=".agents/hooks.json",
        matcher="run_command",
        dialect="named",
        grouped=("PreToolUse", "PostToolUse"),
        disableable=True,
        guarded=(".agents",),
        # Its approvals stay in its own prompts. A command leaving the sandbox
        # is asked again in the desktop app however the hook answers — the
        # app ignores a hook that tries to grant that, deliberately — so a
        # card on the phone only ever made it two approvals instead of one.
        gate=False,
        extra=(("PreInvocation", None, "stop_asked.py", 10),),
    ),
    runner=_runner,
    find_session=late("halyard.agents.antigravity", "find_session"),
    list_sessions=late("halyard.agents.antigravity", "list_named_sessions"),
    present=_present,
    sessions_hint="the conversation names in the Antigravity application",
    check_available=_check_available,
    check_session=_check_session,
    check_wired=sidecar.check_wired,
    install_helper=sidecar.install,
    uninstall_helper=sidecar.uninstall,
    claims_model=_claims_model,
    refuses_unattended=UNATTENDED,
)

__all__ = [
    "RUNTIME",
    "AntigravityRunner",
    "SessionRef",
    "find_antigravity_binary",
    "find_session",
    "list_named_sessions",
]
