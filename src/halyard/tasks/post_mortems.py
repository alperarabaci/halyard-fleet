"""The labels a project's post-mortems put on tasks.

A post-mortem is the project's own file, in its own words, and so is the class
it falls in. What Halyard does is small: when it commits one, it reads the
header, and puts the labels written there on the tasks written there. The
tracker then says which work went wrong and how, and whatever reads the tracker
can count it.

    ---
    work: shop#412              # the post-mortem's own task
    came_from: [shop#361]       # where the problem came from; empty until known
    labels: [pm:missing-guard]
    ---

What the fields are called is the project's to say, since the file is written in
its language: `post_mortems: header:`.

Read and never written: what cannot be used is left alone, and the log says so.
See `docs/post-mortems.md`.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath

import yaml

from halyard.core.config_file import PostMortemHeader
from halyard.tasks.remotes import Origin
from halyard.tasks.spec import Forge

#: The first block between two `---` lines, above any heading. A line or two may
#: come before it: some projects open every file with the task it belongs to.
_HEADER = re.compile(
    r"\A(?:(?!#|---)[^\n]*\n)*---[ \t]*\r?\n(.*?)^---[ \t]*\r?$", re.DOTALL | re.MULTILINE
)

#: `shop#361`, `group/shop#361`, `#361` or `361`.
_TASK = re.compile(r"(?:(?P<project>[^\s#]*)#)?(?P<number>\d+)")

#: Files kept beside the post-mortems that are not one.
_NOT_ONE = {"readme", "template"}


@dataclass(frozen=True)
class PostMortem:
    """What one file's header asks for."""

    name: str
    #: The tasks it names in this project, its own first.
    tasks: tuple[int, ...] = ()
    labels: tuple[str, ...] = ()
    #: What could not be used of it, a sentence each.
    trouble: tuple[str, ...] = ()


def is_one(name: str) -> bool:
    """Whether a file in the project's directory is a post-mortem: Markdown,
    and not the directory's own README or template."""
    file = PurePosixPath(name)
    return file.suffix.lower() == ".md" and file.stem.lower() not in _NOT_ONE


def read(
    name: str,
    text: str,
    *,
    project: str,
    origin: Origin | None = None,
    called: PostMortemHeader | None = None,
) -> PostMortem:
    """The tasks and labels in a post-mortem's header, from the fields the
    project calls by these names. Never raises."""
    short = PurePosixPath(name).name
    called = called or PostMortemHeader()
    # An accented letter can be one character or two, and look the same.
    found = _HEADER.match(unicodedata.normalize("NFC", text).removeprefix("\ufeff"))
    if found is None:
        return PostMortem(short, trouble=("it has no header, so it labels nothing",))
    try:
        header = yaml.safe_load(found.group(1))
    except yaml.YAMLError as wrong:
        said = str(getattr(wrong, "problem", None) or "it is not YAML")
        return PostMortem(short, trouble=(f"its header could not be read: {said}",))
    if not isinstance(header, dict):
        return PostMortem(short, trouble=("its header names no fields",))

    def field(name: str) -> list[str]:
        return _each(header.get(unicodedata.normalize("NFC", name)))

    trouble: list[str] = []
    tasks: list[int] = []
    for written in (*field(called.work), *field(called.came_from)):
        number, why = _task(written, project, origin)
        if number is None:
            trouble.append(why)
        elif number not in tasks:
            tasks.append(number)
    labels = tuple(dict.fromkeys(field(called.labels)))
    if not tasks and not trouble:
        trouble.append(f"it names no task: write `{called.work}: {project}#123` in its header")
    if not labels:
        trouble.append(f"it names no labels under `{called.labels}:`")
    return PostMortem(short, tuple(tasks), labels, tuple(trouble))


def _each(value: object) -> list[str]:
    """One value or several, as text. A comma separates here as it does on a
    tracker, where no label has one in it."""
    if value is None:
        return []
    several = value if isinstance(value, list) else [value]
    return [
        part.strip()
        for one in several
        if one is not None
        for part in str(one).split(",")
        if part.strip()
    ]


def _task(written: str, project: str, origin: Origin | None) -> tuple[int | None, str]:
    """The number of a task of this project's, or None and why not.

    The project goes by the name it has here and by the one on its forge, which
    need not be the same.
    """
    found = _TASK.fullmatch(written)
    if found is None:
        return None, f"`{written}` is not a task"
    named = (found.group("project") or "").lower()
    ours = {"", project.lower()}
    if origin is not None:
        ours |= {origin.path.lower(), origin.path.lower().rpartition("/")[2]}
    if named not in ours:
        return None, f"`{written}` is another project's task, so it was not labelled"
    return int(found.group("number")), ""


async def label(forge: Forge, number: int, labels: Iterable[str]) -> tuple[str, ...]:
    """Put on a task what it does not carry yet, and say what that was."""
    carried = {name.lower() for name in (await forge.task(number)).labels}
    missing = tuple(name for name in labels if name.lower() not in carried)
    for name in missing:
        await forge.add_label(number, name)
    return missing


def unlisted(labels: Iterable[str], listed: Sequence[str]) -> tuple[str, ...]:
    """The labels a project's own list does not have. No list, nothing to miss."""
    known = {name.lower() for name in listed}
    return tuple(name for name in labels if known and name.lower() not in known)
