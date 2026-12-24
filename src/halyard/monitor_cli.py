"""`halyard monitor`: what the running Halyard is doing, as it does it.

A transition can spend half an hour in a project's tests, and a chat says only
that they started. This looks in on them from the desk: which command, how long
it has been going, how long it may, and what it is printing. It asks the
service and changes nothing, so leaving it stops nothing either.
"""

from __future__ import annotations

import http.client
import json
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime

from halyard.commands import limit_said

#: How often it looks.
EVERY_SECONDS = 2.0

#: A command that has printed nothing for this long is said to have.
QUIET_SECONDS = 60.0

#: What a terminal would act on instead of showing.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")

USAGE = "usage: halyard monitor"


def main(args: list[str]) -> int:
    if args:
        print(USAGE, file=sys.stderr)
        return 2
    if not sys.stdout.isatty():
        # Into a file or a pipe: how it is now, once.
        found = ask()
        print("\n".join(screen(found, at=datetime.now(), width=200, height=1000, bold="{}")))
        return 1 if isinstance(found, str) else 0

    # A screen of its own, so what was in the terminal is there again after.
    print("\x1b[?1049h\x1b[?25l", end="")
    try:
        while True:
            size = shutil.get_terminal_size()
            shown = screen(ask(), at=datetime.now(), width=size.columns, height=size.lines)
            print("\x1b[H" + "\n".join(f"{line}\x1b[K" for line in shown) + "\x1b[J", end="")
            sys.stdout.flush()
            time.sleep(EVERY_SECONDS)
    except KeyboardInterrupt:
        return 0
    finally:
        print("\x1b[?25h\x1b[?1049l", end="", flush=True)


def ask() -> dict | str:
    """What the service says it is doing, or why it did not say."""
    from halyard.doctor import _bridge_settings, _resolved_url

    settings = _bridge_settings()
    if settings is None:
        return "Halyard's own settings could not be read. Try `halyard doctor`."
    url = _resolved_url(settings)[0].rstrip("/")
    try:
        with urllib.request.urlopen(f"{url}/v1/working", timeout=5) as response:
            found = json.loads(response.read())
    except urllib.error.HTTPError as refused:
        if refused.code == 404:
            return "The Halyard that is running is older than this command. Restart it first."
        return f"Halyard answered {refused.code} at {url}."
    except (OSError, ValueError, http.client.HTTPException):
        return f"No Halyard answers at {url}."
    return found if isinstance(found, dict) else f"No Halyard answers at {url}."


def screen(
    found: dict | str, *, at: datetime, width: int, height: int, bold: str = "\x1b[1m{}\x1b[0m"
) -> list[str]:
    """The lines to show, no more than fit."""

    def cut(text: str) -> str:
        plain = _CONTROL.sub("", text.expandtabs(4))
        return plain if len(plain) <= width else plain[: max(width - 1, 0)] + "…"

    top = [bold.format(cut(f"Halyard · {at:%H:%M:%S} · Ctrl-C leaves, and stops nothing")), ""]
    if isinstance(found, str):
        return [*top, cut(found)][:height]

    commands = found.get("commands") or []
    going = [one for one in commands if not one["ended"]]
    top += [cut(f"• {line}") for line in found.get("working") or []] or ["Nothing is running."]
    over = [
        cut(f"{one['project']} · {one['command']} · {one['ended']} in {clock(one['seconds'])}")
        for one in commands
        if one["ended"]
    ]
    below = ["", "Ended last:", *over] if over else []

    #: Each command's title, its line, and a blank above; the rest is for output.
    room = max((height - len(top) - len(below)) // max(len(going), 1) - 4, 1)
    middle: list[str] = []
    for one in going:
        middle += [
            "",
            bold.format(
                cut(
                    f"{one['project']} · {one['command']} · {clock(one['seconds'])}"
                    f" of {limit_said(one['limit'])}"
                )
            ),
            cut(f"$ {one['line']}"),
        ]
        if one["quiet"] >= QUIET_SECONDS or not one["output"]:
            middle.append(cut(f"Nothing printed for {clock(one['quiet'])}."))
        middle += [cut(f"  {line}") for line in one["output"][-room:]]
    return [*top, *middle, *below][:height]


def clock(seconds: float) -> str:
    """`0:42`, `24:10`, `1:02:05`."""
    minutes, left = divmod(int(max(seconds, 0)), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{left:02d}" if hours else f"{minutes}:{left:02d}"
