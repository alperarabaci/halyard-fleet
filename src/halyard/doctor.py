"""`halyard doctor` — answer "why is everything being denied" in one command.

Every piece of this system fails closed, which is correct and which makes a
misconfiguration look exactly like a working system refusing you. A bridge
pointed at the wrong address denies every command with a message about a port,
and there is no error anywhere to find.

So this walks the same path a hook does and says which step broke — and where
each setting came from, because "unreachable at 8787" is not useful on its own.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError

from halyard.config import Settings

BRIDGE_DIR = Path(__file__).resolve().parent.parent.parent / "bridge"

OK = "  ok    "
WARN = "  warn  "
FAIL = "  FAIL  "


def _bridge_settings():
    sys.path.insert(0, str(BRIDGE_DIR))
    try:
        import _settings

        return _settings
    except ImportError:
        return None
    finally:
        sys.path.pop(0)


def _source_of(settings_module, key: str) -> tuple[str | None, str]:
    if os.environ.get(key):
        return os.environ[key], "the environment"
    for path in settings_module._CONFIG_FILES:
        value = settings_module._read_key(path, key)
        if value:
            return value, str(path)
    return None, ""


def _resolved_url(settings_module) -> tuple[str, str]:
    """The address a bridge will use, and how it arrived at it."""
    explicit, where = _source_of(settings_module, "HALYARD_URL")
    if explicit:
        return explicit, f"HALYARD_URL, set in {where}"
    bind, where = _source_of(settings_module, "HALYARD_BIND")
    if bind:
        return settings_module._url_from_bind(bind), f"derived from HALYARD_BIND in {where}"
    return settings_module.DEFAULT_URL, "the built-in default — nothing is configured"


def project_root(directory: Path) -> Path:
    """Where Claude Code will look for `.claude/settings.json`.

    Not the directory the session is sitting in. Measured: a session opened in
    a subdirectory picks up hooks from `.claude/` at the **repository root**,
    and does not when there is no repository — with no `.git` above it, a
    parent's hooks never fire.

    That distinction is the whole reason this exists. A monorepo where the web
    app lives under the backend has one `.claude/` at the top gating every
    session inside it, and a checker that only looked at the session's own
    directory reported that nothing was gating a project that was fully gated.
    Being told a gate is missing when it is not is worse than not checking:
    the obvious response is to go and wire a second one.
    """
    for candidate in (directory, *directory.parents):
        if (candidate / ".git").exists():
            return candidate
    return directory


def _read(settings_file: Path) -> dict:
    try:
        loaded = json.loads(settings_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _disabled_hooks(settings_file: Path) -> list[str]:
    """The named hooks in a file that are switched off in place.

    `"enabled": false` leaves the file looking exactly like a wired one — the
    events are there, the commands are there, the paths are right — and runs
    none of it. That is the shape of failure this whole checker exists for.

    Only asked of runtimes whose spec says a hook can be disabled this way.
    """
    return [
        name
        for name, spec in _read(settings_file).items()
        if isinstance(spec, dict) and spec.get("enabled") is False
    ]


def _named_hook_commands(settings_file: Path, grouped: tuple[str, ...]) -> list[tuple[str, str]]:
    """Every hook command in a `named`-dialect file, as (event, path).

    A different shape from the wrapped one: top-level keys are hook *names*,
    and only some events put their handlers behind a `matcher`/`hooks` group.
    Reading it with the other parser finds nothing at all and reports an
    ungated project, whose obvious remedy is to wire a second gate on top of
    the one already there.
    """
    from halyard.wiring import named_handlers

    found: list[tuple[str, str]] = []
    for document in _read(settings_file).values():
        if not isinstance(document, dict):
            continue
        for event in [key for key in document if key != "enabled"]:
            for handler in named_handlers(document, event, grouped):
                command = handler.get("command")
                if isinstance(command, str) and command.strip():
                    found.append((event, command.split()[0]))
    return found


def _hook_commands(
    settings_file: Path, project_dir: Path, runtime: str | None = None
) -> list[tuple[str, str]]:
    """Every hook command in a settings file, as (event, resolved path).

    Which parser to use is the runtime's own answer, not a name checked here.
    """
    from halyard.agents import registry

    spec = registry.get(runtime or registry.DEFAULT)
    if spec is not None and spec.hooks.dialect == "named":
        return _named_hook_commands(settings_file, spec.hooks.grouped)
    config = _read(settings_file)
    found: list[tuple[str, str]] = []
    for event, groups in (config.get("hooks") or {}).items():
        for group in groups if isinstance(groups, list) else []:
            for hook in (group or {}).get("hooks") or []:
                command = hook.get("command")
                if not isinstance(command, str):
                    continue
                resolved = command.replace("$CLAUDE_PROJECT_DIR", str(project_dir)).replace(
                    "${CLAUDE_PROJECT_DIR}", str(project_dir)
                )
                found.append((event, resolved.split()[0] if resolved else ""))
    return found


def _travels_between_machines(settings_file: Path) -> str | None:
    """Why this hooks file will follow the repository onto another machine.

    A hooks file holds absolute paths — `/Users/you/checkout/bridge/hook.sh` —
    so it describes one machine and nothing else. Committed, it arrives on the
    next machine naming a home directory that does not exist there, and that
    machine's `wire` appends its own entry beside the dead one. Measured on a
    real project: two `PreToolUse` groups on one matcher, two `Stop` groups,
    two `PermissionRequest` groups, half of them pointing nowhere.

    `wire` cleans that up now, on every machine, every time the file comes
    back. Ignoring it fixes the cause instead — which is what this repository
    does with its own.

    A warning, never a failure: a team that has decided to commit theirs, with
    one shared checkout path, is not doing anything wrong.
    """
    import subprocess

    directory = settings_file.parent
    try:
        tracked = subprocess.run(
            ["git", "ls-files", "--error-unmatch", settings_file.name],
            cwd=directory,
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if tracked.returncode == 0:
        return "committed"

    try:
        ignored = subprocess.run(
            ["git", "check-ignore", "-q", settings_file.name],
            cwd=directory,
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    # 0 ignored, 1 not ignored, 128 not a repository at all — and a file
    # outside a repository cannot travel this way.
    return "not ignored" if ignored.returncode == 1 else None


def _render(check, label: str, *, indent: bool = False, **context) -> tuple[list[str], bool]:
    """Turn a runtime's own findings into doctor's lines, and say if it is fatal.

    The runtime answers `(level, text)`; how that looks on a terminal is this
    module's business and none of its own. A `fail` stops the seat being
    checked further, because everything after it would be a question asked of
    something that cannot answer.
    """
    if check is None:
        return [], False
    prefixes = {"ok": OK, "warn": WARN, "fail": FAIL}
    lines: list[str] = []
    fatal = False
    for level, text in check(**context):
        fatal = fatal or level == "fail"
        if not level:
            # A continuation line, already spoken for by the one above it.
            lines.append(f"{'':16}{text}")
            continue
        head = prefixes[level]
        lines.append(f"{head}{'        ' if indent else ''}{label}{': ' if label else ''}{text}")
    return lines, fatal


def _without_a_path(where: dict[str, Path | None], seats) -> list[str]:
    """A warning for each project whose seats have chats but whose code has no
    `path:`.

    The configuration allows it, since a project can be described before anybody
    decides where its code lives, so nothing refuses it, and everything else
    keeps working: approvals come from the hook inside the project. Only the
    commands that work in the repository fail, from the phone, and only then do
    they say why. A `path:` deleted by accident went unnoticed that way, on a
    machine this printed "Everything checks out" for.
    """
    return [
        f"{WARN}{name} has no `path:`, so /commit, /command, /inspect, /transition "
        "and /label have nowhere to run for it"
        for name, path in where.items()
        if path is None and any(seat.project == name for seat in seats)
    ]


def _older_spellings(projects) -> list[str]:
    """Names a configuration still uses from before they were renamed.

    They work, so this is a warning and never a problem: it says what to
    rename, whenever somebody gets round to it.
    """
    return [
        f"{WARN}{project.name} — {older}; the old name still works"
        for project in projects
        for older in project.older
    ]


def _ignored(settings) -> list[str]:
    """Settings given a value Halyard does not take. Ignored rather than
    refused, so the service still starts, and said here as well as in its log
    and the navigator's chat — a warning, since what runs is the stricter
    gate, not a looser one."""
    return [f"{WARN}{sentence}" for sentence in settings.ignored]


def _forge_tokens(settings, projects, origin_of=None) -> list[str]:
    """The token a project's forge needs, where the project asks for labels and
    it is missing — and the old name for GitLab's, still in use.

    Only a project that asks for labels — `labels: who_worked` and
    `post_mortems:` write them, `labels: groups` reads them — is checked: with
    github.com and gitlab.com both known, every project hosted on either would
    otherwise warn on every run. `/label` says which token is missing when
    somebody uses it. The forge is read the way `/label` reads it — the
    repository's remote, or `forge:` — so a project whose remote names no forge
    is left alone.

    Warnings, never problems: labels are optional, and every other command
    works without a token. Without these, who_worked writes nothing and says so
    only in the log, and the groups read nothing at all.
    """
    from halyard import tasks

    origin_of = origin_of or tasks.origin_of
    lines = []
    if settings.forge_token:
        lines.append(
            f"{WARN}HALYARD_FORGE_TOKEN is now HALYARD_GITLAB_TOKEN, "
            + (
                "which is set, so the old one is not used and can go"
                if settings.gitlab_token
                else "and is still read as GitLab's; the old name still works"
            )
        )
    tokens = settings.forge_tokens
    for project in projects:
        missing = [
            *(["labels: who_worked writes nothing"] if project.label_work else []),
            *(["labels: groups reads nothing from its tasks"] if project.label_groups else []),
            *(["post_mortems: labels nothing"] if project.post_mortems else []),
        ]
        if not missing or project.path is None:
            continue
        origin = origin_of(project.path)
        if origin is None:
            continue
        kind = tasks.kind_of(origin, project.forge)
        if kind not in tasks.BUILDERS or tokens.get(kind):
            continue
        lines.append(
            f"{WARN}{project.name} is on {tasks.BUILDERS[kind].name} ({origin.host}), and "
            f"{tasks.TOKENS[kind]} is not set, so {' and '.join(missing)}"
        )
    return lines


def _post_mortems_astray(projects) -> list[str]:
    """A `post_mortems:` directory that is not there. A warning: the first one
    may not be written yet, and until then there is nothing to label from."""
    return [
        f"{WARN}{project.name}: post_mortems: {project.post_mortems.path} is not a directory "
        "in the project, so no labels come from there"
        for project in projects
        if project.post_mortems is not None
        and project.path is not None
        and project.path.is_dir()
        and not (project.path / project.post_mortems.path).is_dir()
    ]


def _steps_astray(projects) -> list[str]:
    """Workflow steps sent to an agent of another role than their transition's.

    A warning: it may be meant, and the step goes where it says. Usually it is
    a label copied onto the wrong line, and the step goes to the wrong agent in
    every run until somebody reads the first line of what it was sent.
    """
    return [
        f"{WARN}{project.name} — {sentence}"
        for project in projects
        for sentence in project.workflows.astray
    ]


def _runs(settings, projects) -> list[str]:
    """What each project trusts to run without asking — its `runs:` and what
    `halyard rules` keeps for it — what was refused, and whether any of it can
    apply at all: it only does with `HALYARD_ALLOW_RISK_AT_OR_BELOW` on, and a
    list nobody switched on is a list somebody believes is working."""
    from halyard.core import trusted_runs

    switched = bool(getattr(settings, "allow_risk_at_or_below", None))
    database = getattr(settings, "db_path", None)
    kept = trusted_runs.entries(database) if database else {}
    lines = []
    for project in projects:
        for _, why in project.runs_refused:
            lines.append(f"{WARN}{project.name} — a `runs:` entry is ignored and asks: {why}")
        added = [entry for entry in kept.get(project.name, ()) if entry not in project.runs]
        listed = [*project.runs, *(f"{entry} (halyard rules)" for entry in added)]
        if not listed:
            continue
        if switched:
            lines.append(f"{OK}{project.name} runs without asking: {', '.join(listed)}")
        else:
            lines.append(
                f"{WARN}{project.name} trusts commands to run without asking, but "
                "HALYARD_ALLOW_RISK_AT_OR_BELOW is not set, so they still ask"
            )
    return lines


def _one_shot_efforts(settings, projects) -> list[str]:
    """Each effort asked for Halyard's own turns — inspections, and the commit
    message and compaction record `HALYARD_DEFAULT_EFFORT` sets — that the
    runtime they run on would not take.

    A warning, and not a refusal to start: such a turn still runs, at the
    model's own effort, and says so in a log nobody is reading. This is where
    somebody looks. Which efforts there are is the runtime's to say — here the
    default runtime's, for the turns on its models; a model another runtime
    claims is that runtime's to check, in `_one_shot_models`.
    """
    from halyard.agents import registry

    spec = registry.get(registry.DEFAULT)
    runner = spec.runner(settings) if spec is not None else None
    offered = runner.options() if hasattr(runner, "options") else {}
    allowed, enforced = offered.get("effort", ((), False))
    if not enforced:
        return []
    asked = [
        ("HALYARD_DEFAULT_EFFORT", settings.default_model, settings.default_effort),
        (
            "HALYARD_COMMIT_EFFORT",
            settings.commit_model or settings.default_model,
            settings.commit_effort,
        ),
        (
            "HALYARD_COMPACTION_EFFORT",
            settings.compaction_model or settings.default_model,
            settings.compaction_effort,
        ),
        ("HALYARD_INSPECTION_EFFORT", settings.inspection_model, settings.inspection_effort),
        *(
            (
                f"{project.name}'s inspection {name}",
                chosen.model or settings.inspection_model,
                chosen.effort,
            )
            for project in projects
            for name, chosen in project.inspection_models.items()
        ),
    ]
    return [
        f"{WARN}{where} asks for effort {effort!r}, which is not one of "
        f"{', '.join(allowed)} — it runs at the model's own effort instead"
        for where, model, effort in asked
        if effort
        and registry.for_model(model) == registry.DEFAULT
        and effort.strip().lower() not in allowed
    ]


def _refused(settings, projects, upkeep_jobs=None) -> list[str]:
    """What will not run because it would put work, by itself, to a runtime
    that refuses it: a fault to fix, though Halyard serves on without it. See
    `halyard.unattended`."""
    from halyard import unattended, upkeep

    jobs = upkeep.load_all() if upkeep_jobs is None else upkeep_jobs
    return [f"{FAIL}{sentence}" for sentence in unattended.refusals(settings, projects, jobs)]


def _one_shot_models(settings, projects) -> tuple[list[str], int]:
    """Each model Halyard's own turns name that a runtime other than the
    default claims, and whether that runtime can run it here, at the effort
    asked — with how many of them cannot.

    A model the CLI here is missing, or too old for, is a turn that fails at
    once, every time it is asked from the phone. The runtime says which, as it
    does for a seat's model.
    """
    from halyard.agents import registry

    named = [
        ("HALYARD_DEFAULT_MODEL", settings.default_model, settings.default_effort),
        (
            "HALYARD_COMMIT_MODEL",
            settings.commit_model or (settings.default_model if settings.commit_effort else None),
            settings.commit_effort or settings.default_effort,
        ),
        (
            "HALYARD_COMPACTION_MODEL",
            settings.compaction_model
            or (settings.default_model if settings.compaction_effort else None),
            settings.compaction_effort or settings.default_effort,
        ),
        ("HALYARD_INSPECTION_MODEL", settings.inspection_model, settings.inspection_effort),
        *(
            (
                f"{project.name}'s inspection {name}",
                chosen.model,
                chosen.effort or settings.inspection_effort,
            )
            for project in projects
            for name, chosen in project.inspection_models.items()
            if chosen.model
        ),
    ]
    lines: list[str] = []
    failed = 0
    for where, model, effort in named:
        model = (model or "").strip()
        runtime = registry.for_model(model)
        spec = registry.get(runtime) if model and runtime != registry.DEFAULT else None
        if spec is None:
            continue
        said, fatal = _render(spec.check_model, where, model=model, effort=effort)
        lines += said
        failed += int(fatal)
    return lines, failed


def _check_seat(
    seat,
    project_path: Path | None = None,
    settings=None,
    health: dict | None = None,
) -> tuple[list[str], int]:
    """Everything one seat needs, checked against the runtime it actually is.

    Four seats and two runtimes means a name that resolves perfectly for one is
    absent from the other, and the mistake is easy to make because the names
    look alike. Asking the seat's own runtime is the only way to tell.
    """
    from halyard.agents import registry

    lines: list[str] = []
    label = f"{seat.label} ({seat.runtime})"

    if not seat.session:
        return [f"{WARN}{label}: no session name, so nothing can be sent to it"], 0

    spec = registry.get(seat.runtime)
    if spec is None:
        # A seat naming a runtime this build does not have. Said plainly rather
        # than skipped: it is a seat somebody believes in and cannot reach.
        return [f"{FAIL}{label}: no runtime package named {seat.runtime!r} is installed"], 1

    # Can it be reached at all, before asking it anything. The runtime answers;
    # this only renders. Each of these checks was a branch here until the
    # package that knows the answer took it back.
    context = spec.check_context(settings)
    if health is not None:
        context["health"] = health
    reported, fatal = _render(spec.check_available, label, **context)
    lines += reported
    if fatal:
        return lines, 1

    ref = spec.find_session(seat.session)
    clashing = getattr(spec, "name_clash", None)
    if ref is None and clashing is not None and (clash := clashing(seat.session)):
        # Not an unknown name: one too many sessions know it, and nothing is
        # sent to either until one of them is renamed or deleted.
        lines.append(f"{FAIL}{label}: {clash}")
        lines.append("        rename or delete the one this agent should not use —")
        lines.append("        nothing is sent to it while two sessions have its name")
        return lines, 1
    if ref is None:
        lines.append(f"{FAIL}{label}: no session named {seat.session!r}")
        lines.append(f"        {seat.runtime} does not know that name — check it against")
        lines.append(f"        {spec.sessions_hint or 'the names that runtime knows'}")
        return lines, 1

    lines.append(f"{OK}{label}: {seat.session}")
    reported, fatal = _render(spec.check_session, "", ref=ref, indent=True)
    lines += reported
    if fatal:
        return lines, 1
    if not ref.named_by_a_person:
        lines.append(f"{WARN}        that name was generated, and generated names are rewritten")
    if not seat.chat:
        lines.append(f"{WARN}        no chat, so it has nowhere of its own to speak")
    # Where the work happens. A session usually records it; an Antigravity one
    # never does — that lives in the running application, and the gate does not
    # need it because `workspacePaths` arrives with every hook call. So the
    # project's own `path:` stands in, which is the thing YAML added and the
    # reason a seat knows which project it belongs to.
    directory = ref.cwd or (str(project_path) if project_path else None)
    if not directory:
        lines.append(f"{WARN}        no directory recorded and the project has no `path:`,")
        lines.append("                so there is nothing to check the gate against")
        return lines, 0

    gate_lines, gate_problems = _check_gated_project(label, ref, seat, directory)
    return lines + gate_lines, gate_problems


def _check_gated_project(label: str, ref, seat, directory: str) -> tuple[list[str], int]:
    """Check the hooks wired into the project this seat's session works in.

    This is the check that would have caught an afternoon: settings copied from
    one machine to another still pointed at the first machine's paths, so the
    wrapper denied every command and nothing in the control plane knew why —
    the hook never reached it.

    Which file holds those hooks depends on the runtime. Looking in `.claude/`
    for a Codex seat would report a gate missing on a project that has one, and
    the obvious response to that is to go and wire a second.
    """
    lines: list[str] = []
    session_dir = Path(directory)
    project_dir = project_root(session_dir)
    lines.append(f"        {session_dir}")
    if project_dir != session_dir:
        lines.append(f"        gated from the repository root: {project_dir}")

    from halyard.agents import registry

    spec = registry.get(seat.runtime)
    # A runtime that wires itself is checked by itself. Everything below reads
    # a JSON settings document and insists on a `PreToolUse` and a `Stop`
    # entry, which is the right check for three runtimes and nonsense for a
    # fourth whose gate is a plugin module and whose events have other names —
    # it would parse TypeScript as JSON, find no hooks, and report a project
    # with a working gate as ungated.
    if spec is not None and spec.installs_itself():
        if spec.check_wired is None:
            lines.append(f"{WARN}        nothing here can say whether that gate is on")
            return lines, 0
        reported, fatal = _render(
            spec.check_wired,
            "",
            indent=True,
            hooks_file=project_dir / spec.hooks.settings,
            project_dir=project_dir,
        )
        return lines + reported, 1 if fatal else 0

    # The runtime says where its hooks live. Claude Code is the one with two
    # candidates: a shared `settings.json` that is committed and a
    # `settings.local.json` that is not, and a gate may be written into either.
    settings_files = (
        [project_dir / name for name in spec.hooks.also] + [project_dir / spec.hooks.settings]
        if spec
        else []
    )
    present = [f for f in settings_files if f.exists()]
    if not present:
        where = spec.hooks.settings if spec else "a hooks file"
        lacking = (
            "its replies will not reach the channel"
            if spec is not None and not spec.hooks.gate
            else "nothing is gating this project"
        )
        lines.append(f"{FAIL}        no {where} — {lacking}")
        lines.append(f"                halyard wire {project_dir}")
        return lines, 1

    problems = 0
    seen_events: set[str] = set()
    for settings_file in present:
        match _travels_between_machines(settings_file):
            case "committed":
                lines.append(f"{WARN}        {settings_file.name} is committed to this repository")
                lines.append("                it names absolute paths on this machine, so another")
                lines.append("                one gets hooks it cannot run. Add it to .gitignore.")
            case "not ignored":
                lines.append(f"{WARN}        {settings_file.name} is not in .gitignore")
                lines.append("                committing it sends this machine's paths to every")
                lines.append("                other checkout of this project.")
        switched_off = _disabled_hooks(settings_file) if spec and spec.hooks.disableable else []
        for name in switched_off:
            problems += 1
            lines.append(f'{FAIL}        "{name}" has "enabled": false, so none of it runs')
            lines.append("                the file below is wired and switched off")
        for event, command in _hook_commands(settings_file, project_dir, seat.runtime):
            seen_events.add(event)
            path = Path(command)
            if not path.exists():
                problems += 1
                lines.append(f"{FAIL}        {event} → {command}")
                lines.append("                that path does not exist on this machine")
            elif not path.stat().st_mode & 0o111:
                problems += 1
                lines.append(f"{FAIL}        {event} → {command} is not executable")
            else:
                elsewhere = path.resolve().parent != BRIDGE_DIR.resolve()
                note = "  (a different Halyard install)" if elsewhere else ""
                lines.append(f"{OK}        {event} → {path.name}{note}")

    if spec is not None and not spec.hooks.gate:
        # Its approvals are its own, by design: no gate is the right state,
        # and one an older release wired is a second prompt for every call.
        if "PreToolUse" in seen_events:
            lines.append(f"{WARN}        a PreToolUse gate is wired, which {spec.human} asks")
            lines.append("                again for anyway — `halyard wire` takes it off")
        else:
            lines.append(f"{OK}        approvals stay in {spec.human}'s own prompts")
    elif "PreToolUse" not in seen_events:
        problems += 1
        lines.append(f"{FAIL}        no PreToolUse hook — approvals will never be asked for")
    if "Stop" not in seen_events:
        lines.append(f"{WARN}        no Stop hook — replies will not reach the channel")
    # What this runtime is wired with beside those two. A project wired by an
    # older release lacks whatever was added since, and says nothing of it.
    for event, *_ in spec.hooks.extra if spec is not None else ():
        if event not in seen_events:
            lines.append(f"{WARN}        no {event} hook — `halyard wire` adds it")

    if spec is not None and spec.check_wired is not None:
        # Whether these hooks will actually run is the runtime's own question.
        # Codex is the one that can be wired perfectly and still have no gate.
        reported, fatal = _render(
            spec.check_wired,
            "",
            indent=True,
            hooks_file=project_dir / spec.hooks.settings,
            project_dir=project_dir,
        )
        lines += reported
        problems += 1 if fatal else 0

    # Do not compare ref.started_at with the settings mtime. `started_at` is
    # when the *conversation was created*, not when the desktop/CLI process
    # most recently resumed it. A week-old conversation can have been reopened
    # after wiring five seconds ago. The old comparison therefore told people
    # to restart forever, including immediately after they had done so.
    #
    # Wire itself prints the necessary restart instruction at the only moment
    # we know settings changed. Doctor has no supported cross-runtime API for
    # observing the process that currently owns a desktop session.
    return lines, problems


#: When the service's own log is worth mentioning, and when it is worth acting
#: on. It holds everything the process printed to its console, so it repeats
#: much of the running log and grows for as long as the service does.
SERVICE_LOG_NOTE_BYTES = 20_000_000
SERVICE_LOG_WARN_BYTES = 100_000_000


def _megabytes(size: int) -> str:
    return f"{size / 1_000_000:.0f} MB"


#: What the commands a project lists are entitled to find. `git` because
#: `/commit` is built on it; `uv` because a Makefile's first line is usually
#: `uv sync` or `uv run`.
SERVICE_NEEDS = ("uv", "git")


def check_service_path(plist: Path) -> tuple[list[str], int]:
    """Whether the installed service can find the tools it runs.

    The agent is started by absolute path and never reads this, so a `PATH`
    missing everything would still leave Halyard running perfectly. What it
    breaks is what Halyard *runs*: a project's command goes looking by name.

    Measured, on the machine it happened to: `make bootstrap-up` from a phone
    failed with `make: uv: No such file or directory` while `uv` sat in
    `~/.local/bin`, which is where its own installer puts it and which the
    agent's fixed list did not include. `/commit` kept working the whole time,
    because git was on the list — so it read as an intermittent fault in the
    command rather than a constant one in the environment.

    Checked against the agent's own `PATH` rather than this shell's, which is
    the entire point: the shell running `doctor` has a profile and the service
    does not, so asking `which uv` here answers a question nobody has.

    A plist is written at install time and never updated. `uv self update` can
    move the binary, and nothing would say so until a command failed.
    """
    try:
        import plistlib

        document = plistlib.loads(plist.read_bytes())
    except FileNotFoundError:
        # Not installed as a service. `halyard serve` by hand inherits a shell's
        # PATH, and that is somebody else's business.
        return [], 0
    except Exception as unreadable:
        return [f"{WARN}could not read {plist}: {unreadable}"], 0

    where = (document.get("EnvironmentVariables") or {}).get("PATH") or ""
    directories = [Path(part) for part in where.split(":") if part]

    # An agent installed before it said `Interactive` is throttled by launchd,
    # and so is every command it starts: a test suite from the phone runs
    # several times slower than in a terminal, and nothing else says why.
    throttled = (
        []
        if document.get("ProcessType") == "Interactive"
        else [
            f"{WARN}the service runs with launchd's CPU and I/O limits, and so does",
            "        every command it starts — reinstall it to lift them:",
            "        halyard service install",
        ]
    )

    missing = []
    for tool in SERVICE_NEEDS:
        if not any((d / tool).is_file() and os.access(d / tool, os.X_OK) for d in directories):
            missing.append(tool)

    if not missing:
        return [
            f"{OK}the service can find {', '.join(SERVICE_NEEDS)} on its own PATH",
            *throttled,
        ], 0

    lines = [f"{FAIL}the service cannot find {', '.join(missing)} on its own PATH"]
    lines.append("        Halyard runs anyway — it is started by absolute path — but every")
    lines.append("        command it runs that reaches for one of these fails.")
    for tool in missing:
        found = shutil.which(tool)
        lines.append(f"        this shell finds {tool} at {found or 'nowhere either'}")
    lines.append(f"        the agent's PATH is {where}")
    lines.append("        halyard service install     (rewrites it from what is here now)")
    return lines + throttled, 1


def check_service_log(path: Path) -> tuple[list[str], int]:
    """Say something useful about launchd's copy of the console output.

    This one is not Halyard's to rotate. launchd opens it and holds it, so
    renaming it out from under a running service leaves the service writing to
    a file nobody can find — the quiet kind of wrong this project keeps writing
    down. Truncating in place is the safe move, and it is a person's to make.

    So: mention it exists, and say the number when the number starts to matter.
    Silence would leave a file growing all year that nothing ever names.
    """
    try:
        size = path.stat().st_size
    except OSError:
        # Not installed as a service, or somewhere this cannot look. Neither is
        # a problem — but the path is still worth printing once, because it is
        # where the `git pull` and `uv sync` output goes and nothing else says so.
        return (
            [
                f"{OK}no service log at {path}",
                "        the launchd service keeps its console output there when installed",
            ],
            0,
        )

    lines = [f"{OK}service log is {_megabytes(size)} ({path})"]
    if size >= SERVICE_LOG_WARN_BYTES:
        lines = [
            f"{WARN}service log has reached {_megabytes(size)} ({path})",
            "        launchd holds this open, so Halyard cannot rotate it — empty it in place:",
            f"        : > {path}",
        ]
        return lines, 1
    if size >= SERVICE_LOG_NOTE_BYTES:
        lines.append("        launchd's, not Halyard's. Empty it when it gets large:")
        lines.append(f"        : > {path}")
    return lines, 0


#: The group ids the shipped examples put where a real one goes:
#: `-1001234567890`, `-1002234567890`, … `-2001234567890`.
_EXAMPLE_CHAT = re.compile(r"^-[12]00\d234567890$")


def example_values(settings, seats) -> list[str]:
    """Telegram values still as a shipped example wrote them.

    Left in, the control plane starts, `doctor` used to pass, and nothing ever
    reaches a phone — measured with the first sample, whose `halyard.yaml`
    block was taken as it came. Each is a value somebody has to put in.
    """
    said: list[str] = []
    if "replace-me" in (settings.telegram_bot_token or ""):
        said.append("TELEGRAM_BOT_TOKEN is still the example's: your bot's token, from @BotFather")
    if _EXAMPLE_CHAT.match(settings.telegram_chat_id or ""):
        said.append("TELEGRAM_CHAT_ID is still the example's: the id of the group the bot is in")
    if "11111111" in (settings.telegram_authorized_user_ids or ()):
        said.append(
            "TELEGRAM_AUTHORIZED_USER_IDS is still the example's: your own id, from @userinfobot"
        )
    for seat in seats:
        chat = (seat.chat or "").rpartition(":")[0] or (seat.chat or "")
        if _EXAMPLE_CHAT.match(chat):
            said.append(f"agent {seat.label}'s chat: is still the example's: its group's id")
    return said


def run() -> int:
    """Check the chain end to end. Returns a process exit code."""
    problems = 0
    settings_ok = False
    print("Halyard doctor\n")

    try:
        settings = Settings()
        settings_ok = True
        print(f"{OK}configuration loads")
        print(f"        channel={settings.channel.value} project={settings.project_name!r}")
        print(
            f"{OK}timeouts ordered: approval {settings.approval_timeout_seconds}s"
            f" < bridge {settings.bridge_timeout_seconds}s"
            f" < hook {settings.hook_timeout_seconds}s"
        )
        if settings.channel.decides_without_a_human:
            print(f"{WARN}channel {settings.channel.value} answers by itself — nobody is asked")
        for line in _ignored(settings):
            print(line)
        if settings.channel.value == "telegram":
            from halyard.core.config_file import load as configured_seats

            try:
                seats = configured_seats()
            except Exception:
                seats = []
            for line in example_values(settings, seats):
                problems += 1
                print(f"{FAIL}{line}")
            if settings.telegram_menu not in ("full", "simple"):
                print(
                    f"{WARN}TELEGRAM_MENU {settings.telegram_menu!r} is not full or simple, "
                    "so the full menu is shown"
                )
        # Which way calls go from a chat that approves for itself, said either
        # way: "why did nothing reach my phone" has its answer here.
        if settings.override_agent_approvals:
            print(f"{OK}every call is decided here, even from a chat that approves for itself")
        else:
            print(
                f'{OK}a chat that approves for itself (Codex "approve for me", Claude Code'
                " auto mode) is left to it, and a ZCode chat to its mode, which asks here"
            )
    except ValidationError as exc:
        problems += 1
        print(f"{FAIL}configuration is not valid")
        for error in exc.errors():
            print(f"        {'.'.join(str(p) for p in error['loc']) or '?'}: {error['msg']}")

    bridge_settings = _bridge_settings()
    if bridge_settings is None:
        print(f"\n{FAIL}bridge/_settings.py could not be imported")
        return 1

    url, source = _resolved_url(bridge_settings)
    print(f"\n{OK}bridges will use {url}")
    print(f"        {source}")

    health: dict | None = None
    try:
        with urllib.request.urlopen(f"{url.rstrip('/')}/health", timeout=5) as response:
            health = json.loads(response.read())
        print(f"{OK}control plane answers there")
        print(
            f"        channel={health.get('channel')} project={health.get('project')!r}"
            f" open_approvals={health.get('open_approvals')}"
        )
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        problems += 1
        print(f"{FAIL}nothing answering at {url} ({exc})")
        print("        Until this is reachable, every approval is denied.")
        print("        Start it with `uv run halyard` or `docker compose up -d`,")
        print("        and check HALYARD_BIND is the address you meant.")

    if health and health.get("decides_without_a_human"):
        print(f"{WARN}the running control plane answers approvals by itself")

    print()
    from halyard.core.config_file import find_config
    from halyard.core.seats import configured

    source = find_config()
    try:
        seats = configured()
    except ValueError as error:
        # A seat that will not parse is a seat you believe you have.
        print(f"{FAIL}agents: {error}")
        seats = []
        problems += 1

    if not seats:
        # Silence used to mean "checked and fine". It meant "checked nothing":
        # when seats replaced the two role settings this stopped looking at
        # anything and still printed a clean bill of health.
        print(f"{WARN}no agents configured — nothing is being routed anywhere")
        print("        run `halyard init`, or add a `projects:` block to halyard.yaml")
    else:
        # Which file the seats came from, because the two dialects do not merge
        # and a file left behind would otherwise silently outrank what was
        # somebody had just edited.
        print(f"{OK}agents read from {source if source else 'the environment'}")
        for project in sorted({seat.project for seat in seats if seat.project}):
            labels = ", ".join(s.label for s in seats if s.project == project)
            print(f"        {project}: {labels}")

    from halyard.core.config_file import projects as described_projects

    try:
        where = {p.name: p.path for p in described_projects()}
    except ValueError:
        where = {}
    for line in _without_a_path(where, seats):
        problems += 1
        print(line)

    for seat in seats if settings_ok else []:
        lines, found = _check_seat(seat, where.get(seat.project), settings, health=health)
        problems += found
        for line in lines:
            print(line)

    # How old the credential is getting. Said here as well as at startup,
    # because this is the screen somebody looks at when they are wondering what
    # is wrong, and "the token is nearly a year old" is an answer to that.
    from halyard.core import credentials

    # Only when the configuration parsed at all. `settings` is bound inside a
    # `try` above, and a machine whose YAML is broken reaches here without it —
    # which is exactly the machine most likely to be running this command. That
    # happened on a Mac mini the night before this was written.
    aged = (
        credentials.remember(
            settings.claude_oauth_token, settings.db_path.parent / "credential-seen.json"
        )
        if settings_ok
        else None
    )
    if aged is None:
        pass
    elif aged.worth_saying(datetime.now(UTC)):
        problems += 1
        print(f"{WARN}{aged.wording(datetime.now(UTC))}")
    else:
        print(f"{OK}the token has been in use since {aged.first_seen.date()}")

    # Every file the configuration names, and whether it is there. Nothing
    # checked this before: a machine ran for weeks with none of its prompt
    # files present, because a missing one produces a warning at the moment it
    # is needed — in a log nobody is reading — and then a compaction that
    # quietly carries nothing.
    from halyard.core.config_file import missing_files, stray_keys

    # Keys at the top of the file that nothing reads. A project's fields are
    # checked strictly when the file is read; the top of it was not, and a
    # `runs:` written flush left was ignored without a word.
    for level, line in stray_keys():
        if level == "fail":
            problems += 1
        print(f"{FAIL if level == 'fail' else WARN}{line}")

    try:
        described = described_projects()
    except ValueError:
        described = []
    absent = missing_files(described)
    for line in absent:
        problems += 1
        print(f"{FAIL}{line}")
    if seats and not absent:
        print(f"{OK}every file the configuration names is where it says")
    for line in _older_spellings(described):
        print(line)
    for line in _post_mortems_astray(described):
        print(line)
    for line in _steps_astray(described):
        print(line)
    for line in _one_shot_efforts(settings, described) if settings_ok else []:
        print(line)
    if settings_ok:
        said, failed = _one_shot_models(settings, described)
        problems += failed
        for line in said:
            print(line)
        for line in _refused(settings, described):
            problems += 1
            print(line)
    for line in _runs(settings if settings_ok else None, described):
        print(line)
    for line in _forge_tokens(settings, described) if settings_ok else []:
        print(line)
    if seats:
        print()

    for name, required in (
        ("hook.sh", True),
        ("permission_hook.sh", True),
        ("hook_bridge.py", True),
        ("relay.py", False),
        ("denied.py", False),
        ("stop_asked.py", False),
        ("sidecar.py", False),
    ):
        path = BRIDGE_DIR / name
        if not path.exists():
            problems += required
            print(f"{FAIL if required else WARN}{path} is missing")
        elif not path.stat().st_mode & 0o111:
            problems += required
            print(f"{FAIL if required else WARN}{name} is not executable (chmod +x)")
        else:
            print(f"{OK}{name} is present and executable")

    print()
    if settings_ok and settings.log_file is not None:
        folder = settings.log_file.parent
        weeks = sorted(folder.glob("bridge-*.log")) if folder.is_dir() else []
        print(f"{OK}logs are in {folder}, a new file each week")
        print(
            f"        {settings.log_file.name} is this week"
            + (f", and {len(weeks)} week(s) of bridge log beside it" if weeks else "")
        )

    from halyard.service import log_path as service_log_path
    from halyard.service import plist_path as service_plist_path

    lines, found = check_service_path(service_plist_path())
    problems += found
    for line in lines:
        print(line)

    lines, found = check_service_log(service_log_path())
    problems += found
    for line in lines:
        print(line)

    print()
    print(f"{problems} problem(s) found." if problems else "Everything checks out.")
    return 1 if problems else 0


def sessions() -> int:
    """List the session names this machine can see, newest first.

    Exists so the names are copied rather than guessed. They have to match
    exactly, and a name typed from memory that is nearly right routes nothing
    and explains nothing.

    Asked of every runtime rather than of Claude Code. This read `~/.claude`
    directly for a long time, which meant a machine with Codex seats was told
    it had no sessions — and `tests/test_runtime_isolation.py` now fails if any
    module outside a runtime's own package names one or knows where it lives.

    Read on the host, not in the container: transcripts live in the user's home
    directory, which the control plane cannot see.
    """
    from halyard.agents import registry

    found: list[tuple[object, str]] = []
    for name, spec in sorted(registry.discover().items()):
        try:
            found += [(ref, name) for ref in spec.list_sessions()]
        except Exception:
            # One runtime that cannot list must not hide the others.
            print(f"{WARN}could not list {name} sessions")

    if not found:
        print("No named sessions found on this machine.")
        return 1

    found.sort(key=lambda item: -(item[0].last_active.timestamp() if item[0].last_active else 0.0))

    print("Session names visible on this machine, newest first:\n")
    generated = False
    for ref, runtime in found:
        when = ref.last_active.strftime("%Y-%m-%d %H:%M") if ref.last_active else " " * 16
        generated = generated or not ref.named_by_a_person
        mark = "" if ref.named_by_a_person else "   ⚠ auto-titled"
        print(f"  {when}  {runtime:<12} {ref.name}{mark}")
        # Said even when absent. A blank line reads as "no directory", and a
        # seat pointed at a session whose directory nobody recorded fails in a
        # way that looks like the name being wrong.
        print(f"{'':20}{ref.cwd or '(directory not recorded)'}")
    print(
        "\nGive one to an agent, exactly as printed above:\n"
        "\n"
        "  agents:\n"
        "    drv:\n"
        "      runtime: <the runtime column>\n"
        "      session: <one of the names above>\n"
        '      chat: "-100..."      # the group this agent speaks in\n'
        "\n"
        "Agents are read at startup, so restart the control plane afterwards."
    )
    if generated:
        print(
            f"\n{WARN}A name marked auto-titled was written by the runtime, not by you.\n"
            "        Those are rewritten as a conversation moves, so an agent pointed at\n"
            "        one works today and silently stops later. Rename it first."
        )
    return 0
