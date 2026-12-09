"""What a runtime has to say about itself.

`AgentRunner` describes how to *send* to a runtime, and that turned out to be
the small half. Everything else a runtime needs — where its hooks file lives,
what its shell tool is called, how its settings document is shaped, which CLI
proves it is installed, what a generated seat label should start with — had
nowhere to live, so it went into whichever module in `halyard/` happened to
need it first. Counted before this file existed: about sixty branches on a
runtime name across eight modules that are otherwise about something else.

The cost of that is not ugliness, it is that adding a runtime means finding all
sixty. Three of them were found the hard way — a matcher that gated the CLI and
ignored the desktop app, a trust key built as `pretooluse` where Codex writes
`pre_tool_use`, and a `Stop` handler written in the grouped shape that
Antigravity does not look inside. Each was invisible: the file was present,
`doctor` was happy, and the hook never fired.

So a runtime is a package that describes itself, and `registry.discover()`
finds it. Adding one is adding a package.

**The bridge is deliberately not covered here.** Those four scripts run from a
hook with no virtualenv and no `halyard` on the path — they can import nothing
from this tree, which is why they are stdlib-only in the first place. Their
dialects live in `bridge/dialects.py`, the same table in the one other place it
can be read.
"""

from __future__ import annotations

import importlib
import shutil
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from halyard.agents.base import AgentRunner, SessionRef

#: `("PreInvocation", None, "inject.py", 15)` — an event, the matcher it wants
#: (`None` for events that take handlers directly), the bridge script by name,
#: and how long it may block.
#:
#: By name rather than by path: a package saying where this checkout keeps its
#: bridge scripts would be a package that has to be edited when that moves.
HookEntry = tuple[str, str | None, str, int]


def late(module: str, attribute: str) -> Callable:
    """Resolve `module.attribute` when it is called, not when this is read.

    Binding the function object straight into the spec freezes whichever object
    existed at import time — and a module attribute is the seam this project
    already substitutes at, so a test that replaces
    `halyard.agents.claude_code.find_session` would go on calling the original
    and pass for the wrong reason. Late binding keeps the module the one source
    of truth about what its own name means.
    """

    def call(*args, **kwargs):
        return getattr(importlib.import_module(module), attribute)(*args, **kwargs)

    call.__name__ = attribute
    call.__qualname__ = f"{module}.{attribute}"
    return call


@dataclass(frozen=True)
class Hooks:
    """Where a runtime reads its hooks, and what shape it expects them in.

    Three runtimes, three answers, and the differences are not cosmetic — each
    one has already cost a gate that reported itself installed and never fired.
    """

    #: Relative to the repository root.
    settings: str
    #: What matches this runtime's shell tool. A regular expression for Codex
    #: and Antigravity; a plain name for Claude Code.
    matcher: str
    #: `wrapped` is `{"hooks": {Event: [group, ...]}}` — Claude Code and Codex.
    #: `named` is `{"<hook name>": {Event: ...}}`, which is Antigravity's: the
    #: top level is a namespace, and every name contributing to an event is
    #: merged and run in turn.
    #: `plugin` is not a hooks document at all — the gate is a module the
    #: runtime loads, and `settings` names that file so the rest of core can go
    #: on asking where a project's gate lives. Nothing parses it; a runtime
    #: saying `plugin` carries its own `install` and is wired by that.
    #: `events` is ZCode's: `{"hooks": {"enabled": true, "events": {Event:
    #: [group, ...]}}}`. Nothing in core reads that one either; the runtime
    #: carries its own `install`.
    #: Other files this runtime also reads hooks from, checked but never
    #: written. Claude Code is the case: a committed `settings.json` beside the
    #: gitignored `settings.local.json`, and a gate may be in either.
    also: tuple[str, ...] = ()
    dialect: str = "wrapped"
    #: Events beyond the two every runtime gets (the gate and the relay).
    extra: tuple[HookEntry, ...] = ()
    #: Events that wrap their handlers in a `matcher`/`hooks` group. Only the
    #: `named` dialect distinguishes: it takes the tool events grouped and
    #: every other event as a flat list of handler objects, and a handler
    #: written in the wrong one is not found.
    grouped: tuple[str, ...] = ()
    #: True when a hook can be switched off in place, so `doctor` should look.
    #: Antigravity's `"enabled": false` leaves a file that reads as wired and
    #: runs none of it.
    disableable: bool = False
    #: Names in a project that decide whether this gate runs: the directory
    #: its hooks live in, and any file outside it that says what the runtime
    #: may do without asking. No `writes:` pattern grants a path through one
    #: of these, however wide — `**` would otherwise let an agent rewrite the
    #: gate it is being asked through, with no card.
    guarded: tuple[str, ...] = ()
    #: Whether Halyard puts its gate (`PreToolUse`) in front of this runtime's
    #: calls. False leaves its approvals in its own prompts: it is wired for
    #: its replies and nothing else, `doctor` does not ask for a gate, and
    #: wiring takes one off that an older release put there. Nothing Halyard
    #: decides about a call — a card, `writes:`, refusing a commit — reaches
    #: such a runtime.
    gate: bool = True


@dataclass(frozen=True)
class Alert:
    """Something a runtime did not report, worth putting on a phone.

    Carries its own text because only the runtime knows how to phrase what it
    found — "stopped on a server error" and "is at 91% of its 5h limit" are the
    same kind of event and read nothing alike.

    `key` is what stops it being said twice. It has to be stable for the same
    fact and different for a new one: a transcript entry's uuid, or a window
    plus the time it resets.
    """

    key: str
    text: str


@dataclass(frozen=True)
class Watching:
    """How to notice what a runtime never says out loud.

    Some failures fire no hook at all. A turn that dies on an API error does
    not reach `Stop`, and a usage limit filling up is not an event anywhere —
    both are only visible in the file the runtime writes as it goes. Watching
    that file is the one way to see them, and *how* to read it is a fact about
    the runtime, not about Halyard.

    This exists because it was nearly not written down. The first watcher put
    `CLAUDE_CODE = "claude-code"` and a Claude-shaped parser straight into
    core, which worked exactly until Codex needed the same thing and had a
    different filename, a different entry shape, and a different thing worth
    saying. Everything runtime-specific belongs to the runtime; core keeps the
    polling, the byte offsets, the gate and the not-saying-it-twice.
    """

    #: Where this runtime keeps its transcripts. Nothing outside this directory
    #: is ever opened — the session id arrives over HTTP, so the boundary is
    #: what stops it naming any file on the machine.
    home: Path
    #: This session's transcript, by id, or None. Given the id and the home.
    transcript: Callable[[str, Path], Path | None]
    #: What is worth saying about lines just appended, given what has already
    #: been said. Pure: no reading, no sending, so it can be tested as a table.
    alerts: Callable[[list[str], set[str]], list[Alert]]
    #: How full this runtime's usage windows are, in a few words, for a status
    #: screen somebody asked for. `None` for a runtime that does not say — and
    #: Claude Code is one: measured on 2.1.246, its CLI has no usage command and
    #: its transcript carries per-turn token counts and no limit at all.
    #:
    #: Separate from `alerts` because the two answer different questions. An
    #: alert fires once, when something changed, and has to be worth
    #: interrupting for; this is asked, repeatedly, by somebody who wants a
    #: number and is not being interrupted by anything.
    usage: Callable[[list[str]], tuple[str, ...]] | None = None
    #: The questions asked and the answers given in lines just appended: a
    #: question the agent put to the person and left waiting, which no hook
    #: reports. `None` for a runtime whose questions come another way — Claude
    #: Code's block on a hook, and arrive through it.
    questions: Callable[[Iterable[str]], QuestionReading] | None = None


@dataclass(frozen=True)
class AskedQuestion:
    """A question an agent asked a person and left waiting in its chat.

    `id` is the runtime's own name for it — the one its answer has to carry —
    and `options` is empty for a question that takes free text.
    """

    id: str
    title: str
    options: tuple[str, ...] = ()


@dataclass(frozen=True)
class QuestionReading:
    """What some lines of a transcript say about questions left waiting.

    `asked` holds only those still open at the end of the lines; `set_aside`
    says the person wrote something else in the chat, which leaves every
    question asked before it unanswered for good.
    """

    asked: tuple[AskedQuestion, ...] = ()
    answered: dict[str, str] = field(default_factory=dict)
    set_aside: bool = False


@dataclass(frozen=True)
class Verification:
    """How to drive one non-interactive turn, for `halyard verify`.

    Separate from everything above because it describes a *harness*, not the
    runtime as used. It exists on the spec anyway for the same reason the rest
    does: a fourth runtime that needs an entry in a table inside `verify.py` is
    a fourth runtime you cannot add by dropping in a package.

    `None` is a real answer. Antigravity has no way to run one turn and exit —
    the CLI it does have keeps its conversations in a store the application
    cannot see — so it cannot be verified this way and says so, instead of
    being quietly skipped by a name check somewhere else.
    """

    #: Argument list for one turn. `"{prompt}"` is replaced by the harness.
    command: tuple[str, ...]
    #: How long the hook may block. Short: the harness is measuring whether it
    #: fires, not what it decides.
    hook_timeout: int
    #: The harness writes its own settings file and can be narrower than the
    #: real gate — it drives one front end, not both.
    matcher: str
    #: Extra keys the throwaway settings file needs, given the command the
    #: harness is about to run. Claude Code needs its own permission flow
    #: allow-listed or it stops the command before the gate ever sees it, and
    #: every case reads as a pass.
    settings_extra: Callable[[str], dict] | None = None
    #: Whether a run that never mentions the hook at all is worth reporting.
    expects_hook_mention: bool = False


@dataclass(frozen=True)
class RuntimeSpec:
    """One runtime, described by its own package.

    Everything here was previously a branch somewhere in `halyard/`. Nothing
    here is a preference: each field exists because some module could not do
    its job without knowing it, and reached for a runtime name to find out.
    """

    #: What a seat's `runtime:` says, and the key everything is looked up by.
    name: str
    #: For a person reading a prompt or a report.
    human: str
    #: The CLI whose presence means this runtime is worth wiring.
    binary: str
    hooks: Hooks
    #: Built once per control plane and shared by every seat that uses it.
    #: Called with the `Settings` object, which most runtimes ignore — Claude
    #: Code is the only one with settings of its own, and knowing that was a
    #: branch in `create_app` until each package took its own factory.
    runner: Callable[..., AgentRunner]
    #: A session by name or id, asked of the runtime that owns the name. Two
    #: runtimes hold the same name at once often enough that this is never a
    #: lookup anybody else can do — see `seats.for_session`.
    find_session: Callable[[str], SessionRef | None]
    #: Named sessions as (name, id, last modified), newest first. Offered as
    #: suggestions by `halyard init`.
    list_sessions: Callable[[], list[SessionRef]]
    #: What a generated seat label starts with, so three runtimes' defaults are
    #: not all `drv1`. Matches what people were already writing by hand:
    #: `nav`/`drv`, `xnav`/`xdrv`, `gnav`/`gdrv`.
    prefix: str = ""
    #: The short name a task is labelled with — `claude` in `navigator:claude`.
    #: Empty means the runtime's own name, which is already short for the rest.
    tag: str = ""
    #: Whether this runtime is on the machine, when a PATH lookup is not the
    #: answer. Antigravity's application bundles its binaries inside the `.app`
    #: and puts nothing on PATH, so `which` reports it missing on the one
    #: machine where it is certainly installed.
    present: Callable[[], bool] | None = None
    #: Where to look for a name `doctor` could not resolve. Every runtime keeps
    #: its sessions somewhere else, and "no session named X" is only useful
    #: next to where X was supposed to come from.
    sessions_hint: str = ""
    #: Why a name addresses no one session, for a runtime where one session
    #: keeps one name: several sessions are called it now. None from a runtime
    #: that has none — Claude Code resumes one conversation under a new id
    #: every time it restarts, so a name on several sessions is how it works.
    name_clash: Callable[[str], str | None] | None = None
    #: Can this runtime be reached at all, right now? Returns `(level, text)`
    #: pairs; a `fail` stops the seat being checked further. Called before the
    #: session is looked up, because a missing CLI makes every later answer
    #: meaningless. Given whatever context `doctor` has — Claude Code is the
    #: only runtime that takes a configured binary path, and it reads it from
    #: the keyword arguments rather than making everyone else accept one.
    check_available: Callable[..., list[tuple[str, str]]] | None = field(default=None)
    #: What this runtime's checks need from `Settings`, as keyword arguments for
    #: `check_available` — so nothing outside the package has to know one
    #: runtime's setting names. Claude Code is the only one with any; the rest
    #: need nothing and leave it unset. See `check_context`.
    check_settings: Callable[..., dict[str, object]] | None = None
    #: Anything worth saying about a session that *did* resolve. This is where
    #: findable-and-unreachable lives: an Antigravity conversation owned by the
    #: `agy` CLI resolves perfectly and can never be sent to, and without this
    #: the seat reads as configured and working.
    check_session: Callable[..., list[tuple[str, str]]] | None = field(default=None)
    #: Whether the hooks written into a project will actually run. Codex is the
    #: one runtime that can be wired correctly and still have no gate: it skips
    #: a hook nobody trusted, in silence, and refuses a whole hooks file over
    #: one field it does not recognise. Called with the hooks file and the
    #: project, by both `wire` and `doctor`.
    check_wired: Callable[..., list[tuple[str, str]]] | None = field(default=None)
    #: How to put the gate on a project, for a runtime where that does not mean
    #: writing hooks into a JSON file.
    #:
    #: `wiring.py` knows one shape — a settings document with a `hooks` key —
    #: in two dialects, and that was enough for three runtimes because all
    #: three are hook-driven. opencode is not: its gate is a plugin module
    #: dropped in a directory, plus a `permission` block in the project's own
    #: config without which the runtime never asks anything and the plugin is
    #: wired and dead. Neither half is a hook entry, and expressing them as one
    #: would mean a third dialect that only ever describes one runtime.
    #:
    #: So a runtime that does not fit brings its own. Called with the project
    #: root and the directory this install keeps its bridges in; returns
    #: `(level, text)` lines to print, the same shape every other check here
    #: uses. Two levels carry meaning beyond how the line is printed: `fail`
    #: means the project was left ungated, and `ok` means something was
    #: actually written or removed — `unwire` counts those, so that "nothing
    #: was wired here" is said once rather than by every runtime in turn.
    #:
    #: Checked for presence rather than by name: `wiring` and `doctor` ask
    #: whether a runtime installs itself, never which runtime it is.
    install: Callable[..., list[tuple[str, str]]] | None = None
    #: The other half, and required with it — a gate that cannot be removed is
    #: worse than one that was never added. Same arguments, same return.
    uninstall: Callable[..., list[tuple[str, str]]] | None = None
    #: Optional machine-level helper (such as a runtime-managed sidecar) wired
    #: alongside a project's hooks. Called with `bridge_dir` by `wire` /
    #: `unwire`, returning `(level, text)` lines in the same shape as `install`.
    install_helper: Callable[[Path], list[tuple[str, str]]] | None = None
    uninstall_helper: Callable[[Path], list[tuple[str, str]]] | None = None
    #: What becomes of a call this gate cannot get an answer for — the control
    #: plane down, or nobody replying in time. Empty means the rules `wire`
    #: prints are already right for this runtime.
    #:
    #: Those rules say it is denied, and that is true of every runtime driven
    #: by a blocking hook: something is waiting on a verdict, and a gate that
    #: lets a call through when it has none is not a gate. It is not true of a
    #: runtime whose gate answers a question the runtime has already put on the
    #: screen — there, saying nothing leaves it for whoever is at the desk.
    #: Nothing runs unapproved either way, and the difference is worth printing
    #: because the person reading it is deciding whether to walk away.
    when_unanswered: str = ""
    #: Whether this runtime's own question stays open until somebody answers
    #: it, so a card for it does too. opencode's does: it waits on its screen
    #: for as long as it takes. A card that expired after five minutes said
    #: "timed out" on the phone while the question was still there, and left
    #: nobody away from the desk a way to answer it.
    question_waits: bool = False
    #: How `halyard verify` drives this runtime, when it can at all.
    verify: Verification | None = None
    #: How to watch this runtime's transcript for what it never reports. `None`
    #: means it is not watched, which is honest for a runtime whose file shape
    #: nobody has measured yet.
    watching: Watching | None = None
    #: Whether a model name is this runtime's own, for a one-shot turn Halyard
    #: starts of its own — an inspection, a commit message, a compaction
    #: record. Those name a model and nothing else, so the model says where
    #: they run: `gpt-5.6-terra` is Codex's. A model no runtime claims runs on
    #: the default one, as every model did before another could take a turn of
    #: its own. See `registry.for_model`.
    claims_model: Callable[[str], bool] | None = None
    #: Whether this runtime can run a model one of those turns names, at the
    #: effort it names — `(level, text)` lines, as `check_session` returns.
    #: Called by `doctor` with the model and the effort.
    check_model: Callable[..., list[tuple[str, str]]] | None = None
    #: Why Halyard never puts work to this runtime by itself, or empty for one
    #: it may. Such a runtime takes what a person sends it, a hand-run
    #: transition included, and its replies come back as any other's; but no
    #: one-shot turn runs on a model it claims, and no workflow step sends to
    #: one of its agents. A configuration asking for either is refused when
    #: Halyard starts, with this as the reason, and said on the phone.
    refuses_unattended: str = ""
    #: Why Halyard sends this runtime nothing at all — a message typed for it,
    #: a transition run by hand — or empty for one it delivers to. Said in the
    #: chat instead of trying; its replies still come back as anyone's.
    takes_no_messages: str = ""

    def on_this_machine(self) -> bool:
        return self.present() if self.present else bool(shutil.which(self.binary))

    def installs_itself(self) -> bool:
        """Whether wiring this runtime is its own job rather than `wiring.py`'s.

        Both halves or neither. A runtime that could be wired and not unwired
        would leave a gate nothing can take off, and the failure would show up
        as `halyard unwire` reporting success while changing nothing.
        """
        return self.install is not None and self.uninstall is not None

    def check_context(self, settings: object | None) -> dict[str, object]:
        """The keyword arguments this runtime's own checks take from `settings`.

        Each caller passes a runtime only what that runtime asked for. Before
        this, `doctor` and the channel both named Claude Code's two settings and
        handed them to every runtime's check — one package's knowledge, kept in
        two places that are not it, and a runtime with settings of its own would
        have had to be written into both.
        """
        if self.check_settings is None or settings is None:
            return {}
        return dict(self.check_settings(settings))

    def settings_path(self, project_root: Path) -> Path:
        return project_root / self.hooks.settings
