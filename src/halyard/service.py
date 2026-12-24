"""Run Halyard as a launchd service that refreshes itself before it starts.

`halyard` runs in the foreground and stops when the terminal closes. For a
control plane that a wired project cannot run a command without, that is the
wrong shape: it needs to come back after a crash, and after a reboot, without
somebody remembering to start it. On macOS that is a launchd LaunchAgent, which
is also where `caffeinate` and the rest of this project already assume it lives.

**macOS only**, like keeping the machine awake. launchd is Apple's, and the
Linux equivalent (a systemd user unit) is a different file this does not write
yet — so off macOS this refuses rather than pretending.

The service does three things in order every time it starts, which is the whole
point of it over a bare `uv run halyard`:

    git pull --ff-only   bring in whatever was pushed to the branch it tracks
    uv sync --inexact    install anything the new code now depends on, and
                         remove nothing somebody installed on purpose
    halyard serve        start the gate

The update is **fail-open**: `--ff-only` never rewinds, rebases, or touches
local changes, and if it cannot fast-forward — a dirty tree, a diverged branch,
no network — it is skipped and the last known-good code serves anyway. A broken
update must not be the reason the gate is down.

**It runs the code it pulls.** That is the point and the danger in one sentence:
whoever can push to the branch this tracks can run code on this machine at the
next restart. Point it at a remote you control, which is why `install` prints
the exact remote and branch it will pull from and asks nothing else to be taken
on trust.
"""

from __future__ import annotations

import http.client
import json
import os
import plistlib
import shlex
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

#: One service per machine — the usage model is one Halyard per machine, so
#: there is one agent and one label rather than one per project.
LABEL = "com.halyard.fleet"


def _is_macos() -> bool:
    return sys.platform == "darwin"


def plist_path() -> Path:
    """Where a LaunchAgent lives for the current user."""
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def log_path() -> Path:
    """Where the service's own output goes — including the git pull's."""
    return Path.home() / "Library" / "Logs" / "halyard-service.log"


def _repo_root(start: Path) -> Path | None:
    """The git checkout `start` sits in, or None if it is not in one.

    Read from git rather than guessed, because `uv run halyard serve` has to run
    from the checkout — that is where the project and its `halyard.yaml` are —
    and the working directory a person runs `install` from is only usually it.
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(start), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    top = result.stdout.strip()
    return Path(top) if top else None


def _tracking(repo: Path) -> tuple[str, str] | None:
    """The (remote, branch) this checkout would pull from, for the warning.

    None when the branch tracks nothing — in which case `git pull` has nothing
    to do and the service just serves, which is worth saying rather than
    implying an update that cannot happen.
    """
    try:
        upstream = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None
    remote, _, branch = upstream.partition("/")
    return (remote, branch) if branch else None


def _serve_command(repo: Path, git: str, uv: str) -> str:
    """The one shell line the agent runs: update, then serve.

    `;` between the steps, not `&&`, so a pull that cannot fast-forward or a sync
    that fails does not stop the gate from coming up on the code already here.
    `cd` is joined with `&&` because running any of it in the wrong directory is
    worse than not running it. `exec` so the serving process replaces the shell
    and launchd watches the thing that matters rather than its wrapper.

    `--inexact`, because a plain `uv sync` removes whatever the lock does not
    select, and the development tools are an extra it does not select. On a
    machine whose checkout is also the one being worked on, every restart took
    ruff and pytest out of `.venv`, and `make test` answered `Failed to spawn:
    pytest` until somebody put them back by hand — measured on 2026-09-13, with
    `.venv/bin` holding nothing but `python`. The sync is here to add what new
    code needs, not to take away what somebody installed on purpose. The cost is
    that a dependency the lock drops stays installed until a sync by hand: a
    leftover, never a missing piece.
    """
    quoted_repo = shlex.quote(str(repo))
    quoted_git = shlex.quote(git)
    quoted_uv = shlex.quote(uv)
    return (
        f"cd {quoted_repo} && "
        f"{quoted_git} pull --ff-only 2>&1 ; "
        f"{quoted_uv} sync --inexact 2>&1 ; "
        f"exec {quoted_uv} run halyard serve"
    )


def _path_for(uv: str, git: str) -> str:
    """What the service's children get to look in.

    launchd's own `PATH` is `/usr/bin:/bin`, so this was a fixed list of the
    places a Mac keeps things. That was enough for the service itself, which is
    started by absolute path and never consults it — and not enough for
    anything the service *runs*.

    Measured: a project's `make` target calling `uv sync` failed with
    `make: uv: No such file or directory` on a machine where `uv` was perfectly
    installed, because it was installed to `~/.local/bin` — which is where
    uv's own installer puts it, and which was not on this list. Halyard itself
    started fine on that machine, which is what made it confusing: the binary
    the service is launched with was found, and the same binary by name was
    not.

    So the directories of the tools this service was installed with go first.
    They are resolved paths on this machine, which is what a plist is anyway —
    generated per machine, by `install`, from what it found here.
    """
    # Not resolved. `/opt/homebrew/bin/uv` is a symlink into a versioned Cellar
    # directory, and following it would write `…/uv/0.11.7/bin` into a file that
    # outlives the next `brew upgrade` — a PATH that breaks on a day nobody
    # touched Halyard.
    wanted = [
        str(Path(uv).expanduser().parent),
        str(Path(git).expanduser().parent),
        # Where user-installed tools land, and where uv's own installer puts it.
        str(Path.home() / ".local" / "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
    ]
    seen: set[str] = set()
    ordered = [d for d in wanted if d and not (d in seen or seen.add(d))]
    return ":".join(ordered)


def render_plist(repo: Path, git: str, uv: str, log: Path) -> bytes:
    """The LaunchAgent, as launchd expects it.

    `KeepAlive` so a crash — or a machine waking to find it gone — brings it
    back. `RunAtLoad` so it is up after a reboot without anybody logging in and
    starting it. A `PATH` built by `_path_for`, because launchd's own is
    `/usr/bin:/bin` and nothing this service or the commands it runs need is
    on it.

    `ProcessType` `Interactive`, because launchd throttles the CPU and I/O of
    a job that names no type (`man launchd.plist`), and everything this service
    starts inherits it. What it starts is what somebody asked for from a phone
    — a test suite, a transition's commands — and should run as fast as it
    would in their terminal. Measured on one project: a suite that took about a
    minute in a terminal took four and a half to five and a half under the
    service, and a backend import twice as long.
    """
    document = {
        "Label": LABEL,
        "ProgramArguments": ["/bin/sh", "-c", _serve_command(repo, git, uv)],
        "WorkingDirectory": str(repo),
        "RunAtLoad": True,
        "KeepAlive": True,
        "ProcessType": "Interactive",
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
        "EnvironmentVariables": {
            "PATH": _path_for(uv, git),
        },
    }
    return plistlib.dumps(document)


def _launchctl(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True, check=False)


def domain() -> str:
    """The launchd domain a per-user agent lives in."""
    return f"gui/{os.getuid()}"


#: How many times to retry a bootstrap that lost the race with its own teardown,
#: and how long apart: thirty seconds in all. The old service can take most of
#: that to go, because it finishes the requests it holds first, and a runtime's
#: helper long-polling the outbox holds one for up to 25 seconds. Two seconds
#: was enough before that, and then left the service unloaded and the gate down.
BOOTSTRAP_ATTEMPTS = 60
BOOTSTRAP_PAUSE_SECONDS = 0.5


def _bootstrap(path: Path) -> subprocess.CompletedProcess[str]:
    """Bootstrap the agent, retrying while launchd is still tearing it down.

    `bootout` returns before launchd has finished, so a bootstrap issued
    immediately after one is answered with:

        Bootstrap failed: 5: Input/output error

    which reads like a permissions problem and is not one — it means the
    service still exists. There is no "wait until gone" to call, so this asks
    again for a couple of seconds and gives up with whatever launchd last said.
    """
    for attempt in range(BOOTSTRAP_ATTEMPTS):
        done = _launchctl("bootstrap", domain(), str(path))
        if done.returncode == 0:
            return done
        if attempt + 1 < BOOTSTRAP_ATTEMPTS:
            time.sleep(BOOTSTRAP_PAUSE_SECONDS)
    return done


def _working() -> list[str]:
    """What the Halyard now running is in the middle of, in its own words.

    Empty when nothing answers: a service that is hung or gone is what a
    restart is for, and must never be what refuses one.
    """
    from halyard.doctor import _bridge_settings, _resolved_url

    settings = _bridge_settings()
    if settings is None:
        return []
    url, _ = _resolved_url(settings)
    try:
        with urllib.request.urlopen(f"{url.rstrip('/')}/health", timeout=5) as response:
            health = json.loads(response.read())
    except (OSError, ValueError, http.client.HTTPException):
        return []
    working = health.get("working") if isinstance(health, dict) else None
    return [str(line) for line in working] if isinstance(working, list) else []


def _in_the_middle_of_something() -> bool:
    """Whether taking the running service down would cut work short, said if so.

    A command goes down with the service, and a turn it was following is lost
    to it: a workflow then waits for a reply that never comes.
    """
    if not loaded() or not (working := _working()):
        return False
    print(f"halyard: {LABEL} was left running, because it is in the middle of:")
    for line in working:
        print(f"  - {line}")
    print("\n  Wait for it to finish; `halyard monitor` shows how far it is.")
    print("  To cut it short, stop the service first:")
    print("  halyard service stop && halyard service restart")
    return True


def install() -> int:
    """Write the LaunchAgent and load it.

    Idempotent: an existing agent is unloaded first, so re-running this after a
    code change reloads it rather than failing with "already loaded".
    """
    if not _is_macos():
        print(
            "halyard: `service` manages a launchd agent, which is macOS only. "
            "On Linux, run `uv run halyard serve` under a systemd user unit."
        )
        return 1

    git = shutil.which("git")
    uv = shutil.which("uv")
    if not git or not uv:
        missing = " and ".join(name for name, found in (("git", git), ("uv", uv)) if not found)
        print(f"halyard: cannot build the service — {missing} is not on PATH.")
        return 1

    repo = _repo_root(Path.cwd())
    if repo is None:
        print(
            "halyard: run this from the Halyard checkout — the service serves "
            "from the git repository, and this directory is not in one."
        )
        return 1

    if _in_the_middle_of_something():
        return 1

    log = log_path()
    log.parent.mkdir(parents=True, exist_ok=True)
    path = plist_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    # Take down a previous copy before overwriting, so a reload is a reload and
    # not a second agent. Errors are ignored: "not loaded" is the state wanted.
    target = f"{domain()}/{LABEL}"
    _launchctl("bootout", target)
    path.write_bytes(render_plist(repo, git, uv, log))

    # **Enable before bootstrapping, always.** `launchctl unload -w` — which is
    # what a person reaches for to stop this while developing locally, and what
    # this project's own instructions used to say — writes a *persistent*
    # disabled record into launchd's database. The plist then sits there looking
    # installed while launchd will not admit the service exists at all:
    #
    #     Could not find service "com.halyard.fleet" in domain for user gui: 501
    #
    # Reinstalling did not clear it, because the legacy `load -w` does not
    # reliably undo the modern disabled state. This does, and costs nothing when
    # there was nothing disabled.
    _launchctl("enable", target)
    started = _bootstrap(path)
    if started.returncode != 0:
        print(f"halyard: launchctl could not load the agent: {started.stderr.strip()}")
        return 1

    print(f"Installed and loaded {LABEL}.")
    print(f"  plist:  {path}")
    print(f"  log:    {log}")
    tracking = _tracking(repo)
    if tracking:
        remote, branch = tracking
        print(
            f"\n  On every start it runs `git pull --ff-only` from "
            f"{remote}/{branch}, then serves.\n"
            f"  It runs whatever that pulls — keep {remote} one you control."
        )
    else:
        print(
            "\n  This branch tracks no upstream, so there is nothing to pull; "
            "it will just serve.\n  `git branch --set-upstream-to=<remote>/<branch>` "
            "to have it update itself."
        )
    print("\n  Stop it with:  halyard service uninstall")
    return 0


def uninstall() -> int:
    """Unload the agent and remove its plist. Safe when nothing is installed."""
    if not _is_macos():
        print("halyard: `service` is macOS only; there is nothing to uninstall here.")
        return 1

    path = plist_path()
    if not path.exists():
        print(f"{LABEL} is not installed.")
        return 0

    # `bootout` and not `unload -w`. The latter leaves a persistent disabled
    # record behind, and the next install then looks like it worked while
    # launchd refuses to admit the service exists.
    _launchctl("bootout", f"{domain()}/{LABEL}")
    path.unlink(missing_ok=True)
    print(f"Removed {LABEL}. The gate is down until you start it again.")
    return 0


def loaded() -> bool:
    """Whether launchd currently holds this service."""
    return _launchctl("print", f"{domain()}/{LABEL}").returncode == 0


def restart() -> int:
    """Take the service down and bring it straight back up.

    The command wanted after every merge: the agent runs `git pull` on its own
    start, so restarting it *is* updating it.

    **Two paths, because `bootout` is asynchronous.** Tearing down and
    bootstrapping again looks obvious and fails on a service that is already
    running — launchd has not finished the teardown when the bootstrap arrives,
    and answers `Bootstrap failed: 5: Input/output error`, which reads like a
    permissions problem and is not one. So a loaded service is restarted with
    `kickstart -k`, which is atomic and has no gap to race in, and bootstrapping
    is kept for the case where there is genuinely nothing loaded.

    **Not while it is in the middle of something.** What it runs goes down with
    it, so it is asked first, and `stop` is how to go ahead anyway.
    """
    if not _is_macos():
        print("halyard: `service` is macOS only.")
        return 1

    path = plist_path()
    if not path.exists():
        print(f"{LABEL} is not installed. `halyard service install` sets it up.")
        return 1

    if _in_the_middle_of_something():
        return 1

    target = f"{domain()}/{LABEL}"
    if loaded():
        done = _launchctl("kickstart", "-k", target)
        if done.returncode != 0:
            print(f"halyard: launchctl could not restart the agent: {done.stderr.strip()}")
            return 1
        print(f"Restarted {LABEL}. It pulls, syncs and serves on the way up.")
        return 0

    # Nothing loaded: enabled first, in case a `launchctl unload -w` left the
    # record that makes launchd deny the service exists at all.
    _launchctl("enable", target)
    started = _bootstrap(path)
    if started.returncode != 0:
        print(f"halyard: launchctl could not start the agent: {started.stderr.strip()}")
        return 1
    print(f"Started {LABEL}. It pulls, syncs and serves on the way up.")
    return 0


def stop() -> int:
    """Take the service down, leaving it installed.

    For working on Halyard itself: the port and the bot token allow one
    consumer, so a local `halyard` cannot run beside the service. `bootout`
    rather than `unload -w` — the latter is what left the service disabled and
    unfindable for an afternoon.

    **The gate is down while nothing is serving.** A wired project denies every
    Bash command in that window, so start the local one straight after.

    Returns once it is gone, which `bootout` does not: a `restart` straight
    after would find it still loaded and try to restart what is on its way out.
    """
    if not _is_macos():
        print("halyard: `service` is macOS only.")
        return 1

    _launchctl("bootout", f"{domain()}/{LABEL}")
    for _ in range(BOOTSTRAP_ATTEMPTS):
        if not loaded():
            break
        time.sleep(BOOTSTRAP_PAUSE_SECONDS)
    else:
        print(f"halyard: {LABEL} was told to stop and is still going.")
        return 1
    print(f"Stopped {LABEL}. It stays installed; `halyard service restart` brings it back.")
    print("  The gate is down until something serves — start `uv run halyard` now if you")
    print("  are working locally, or a wired project will deny every command.")
    return 0


def status() -> int:
    """Say whether the agent is installed and whether launchd has it loaded."""
    if not _is_macos():
        print("halyard: `service` is macOS only.")
        return 1

    path = plist_path()
    if not path.exists():
        print(f"{LABEL}: not installed. `halyard service install` to set it up.")
        return 1

    disabled = _launchctl("print-disabled", domain())
    if f'"{LABEL}" => disabled' in disabled.stdout:
        print(f"{LABEL}: installed but DISABLED in launchd, so it will not start.")
        print("        Something ran `launchctl unload -w`, which is persistent.")
        print("        `halyard service install` clears it.")
        return 1

    listed = _launchctl("list", LABEL)
    if listed.returncode == 0:
        print(f"{LABEL}: installed and loaded.")
        print(f"  plist: {path}")
        print(f"  log:   {log_path()}")
        return 0
    print(f"{LABEL}: installed but not loaded. `halyard service install` to reload it.")
    return 1


def run(argument: str | None) -> int:
    """Dispatch `halyard service [install|uninstall|status]`."""
    actions = {
        "install": install,
        "restart": restart,
        "stop": stop,
        "status": status,
        "uninstall": uninstall,
    }
    action = actions.get(argument or "status")
    if action is None:
        print(
            f"halyard: unknown service command {argument!r}. "
            "Use install, restart, stop, status, or uninstall."
        )
        return 2
    return action()
