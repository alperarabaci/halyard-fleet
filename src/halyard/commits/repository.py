"""Committing what an agent wrote, from a phone.

The last step of a day's work that never reached the phone. Everything else
does — approvals, questions, the sessions themselves — and then the branch sits
finished until somebody walks to the desk.

**What gets committed is the whole working tree**, tracked edits and new files
alike, minus whatever `.gitignore` already excludes. This was built the other
way first — commit only what was staged — on the assumption that staging is a
decision somebody makes at a keyboard and that carrying it out is the safe
thing. That assumption was wrong for the only workflow this exists for. A
navigator and a driver write code; neither of them stages anything; and a
control plane that answers "nothing is staged" to the person who asked it to
commit an afternoon of agent work has understood the job backwards.

So the rule is one sentence with no modes in it: everything git would see is
what gets committed. The card says what that is, and the new files are marked,
because a file that has never been committed before is the one worth a second
look on a small screen.

Reading a full diff on a phone is not a review, it is scrolling. A model
proposes the sentence; the phone shows the branch, the files and the wording; a
person says yes. The one thing never left to the model is the issue reference,
because a wrong number files work under somebody else's issue and reads as
correct forever after. That is computed from the branch name.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

#: How much of a diff is worth sending to a model. Generous — a commit message
#: is only as good as what the model was allowed to see — but bounded, because
#: a regenerated lockfile or a vendored directory would otherwise carry a
#: megabyte into a one-line request.
DIFF_LIMIT = 20_000

#: How many past subjects go along as the house style. Enough to show a
#: convention, few enough that one odd commit does not become the pattern.
STYLE_EXAMPLES = 20

#: Git is being asked to read local state, not to reach a network. Anything
#: slower than this is a repository problem worth surfacing rather than waiting
#: through on a phone.
GIT_TIMEOUT = 30.0

#: Pushing does reach a network, over a link nobody here controls. Generous
#: enough for a large first push on a slow connection, bounded so a phone is
#: told something rather than left holding.
PUSH_TIMEOUT = 180.0

#: How the model marks a change worth another look before it is committed.
#:
#: Its own line, before the subject, so it can be lifted out — the project's own
#: instructions ask for it "at the top of the commit message", and left there it
#: would become part of the message and be committed with it.
FLAG = "\u26a0"

#: How many lines of "what changed" to carry back to the phone. The subject
#: line says what the commit is called; this says what is in it, which is the
#: thing somebody away from the desk has no other way of knowing.
SUMMARY_LINES = 4

#: How much of a new file to show the model. A file nobody has committed before
#: has no diff of its own, so one is made — bounded here so a generated asset
#: cannot fill the request on its own.
NEW_FILE_LINES = 400

#: A branch named for the issue it closes. GitLab writes these when a branch is
#: created from an issue — `281-power-gen-minor-fixes` — and the number is the
#: only part worth keeping.
#:
#: `tasks.branches.number_of` reads the same convention and is deliberately not
#: called from here: this module needs only git and reaches no network, and
#: depending on the package that talks to an issue tracker would be the wrong
#: direction. If one of these changes, so must the other.
_ISSUE = re.compile(r"^(\d+)[-_]")

#: Files whose diffs say nothing a message could use, and cost the most to
#: send. Their names still appear on the card; only the body is held back.
_NOT_WORTH_READING = ("uv.lock", "package-lock.json", "yarn.lock", "poetry.lock", "Cargo.lock")

#: Git's own mark for a file it has never seen.
UNTRACKED = "?"

#: How many of origin's commits to name when a branch has parted from it.
PARTED_SHOWN = 5

#: How many files `described` names on each side, tracked and untracked. A
#: change across thousands of files is not read file by file, and the line git
#: ends its summary with says how big it is.
DESCRIBED_FILES = 200


#: Git, told never to ask a person anything.
#:
#: Nothing here has a terminal, and a `git push` with no stored credential wants
#: a username. It failed fast the first time this happened — "could not read
#: Username for 'https://gitlab.com': Device not configured" — but only because
#: there was no tty at all. Given one it would block, and given an askpass it
#: would put a dialog on a desktop nobody is sitting at. Either way a phone
#: waits out the timeout for an answer that was never coming.
#:
#: Set here rather than at the push, because a `git` that can prompt is wrong
#: everywhere in this module.
def _environment() -> dict[str, str]:
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "", "SSH_ASKPASS": ""}


Run = Callable[..., "subprocess.CompletedProcess[str]"]


class GitError(RuntimeError):
    """git refused, and its own words are the best explanation available.

    `command` is what puts it right at the desk, where that is known.
    """

    def __init__(self, said: str, *, command: str | None = None) -> None:
        super().__init__(said)
        self.command = command


@dataclass(frozen=True)
class Change:
    """One file that would go into the commit."""

    status: str
    path: str
    insertions: int = 0
    deletions: int = 0

    @property
    def is_new(self) -> bool:
        return self.status == UNTRACKED


@dataclass(frozen=True)
class Uncommitted:
    """What a repository would commit right now, and whether it should.

    `blocked` is the whole safety story in one field: when it is set, nothing
    downstream may proceed and its text is what the phone is told. A detached
    head, a half-finished merge, a clean tree — all arrive the same way.
    `command` goes with it when one command at the desk would put it right.
    """

    branch: str = ""
    reference: str | None = None
    changes: tuple[Change, ...] = ()
    diff: str = ""
    #: True when the diff was cut at `DIFF_LIMIT`, so the model can be told it
    #: is looking at part of the picture rather than guessing from a fragment.
    truncated: bool = False
    style: tuple[str, ...] = field(default=())
    blocked: str | None = None
    command: str | None = None

    @property
    def insertions(self) -> int:
        return sum(c.insertions for c in self.changes)

    @property
    def deletions(self) -> int:
        return sum(c.deletions for c in self.changes)

    @property
    def new_files(self) -> tuple[Change, ...]:
        """Files git has never seen. Worth naming separately on a small screen:
        an edit to a tracked file is the work, a brand new file might be the
        work or might be something that wandered in."""
        return tuple(c for c in self.changes if c.is_new)


def _run(path: Path, *args: str, run: Run | None = None) -> str:
    """One git command, by argument list.

    Never a shell string. The commit message is written by a model and then
    typed over by a person, and both of those reach `git commit -m` — through
    argv, where a backtick is a backtick.
    """
    runner = run or subprocess.run
    done = runner(
        ["git", "-C", str(path), *args],
        capture_output=True,
        text=True,
        timeout=GIT_TIMEOUT,
        check=False,
        env=_environment(),
    )
    if done.returncode != 0:
        said = (done.stderr or done.stdout or "").strip().splitlines()
        raise GitError(said[0] if said else f"git {args[0]} failed")
    return done.stdout


def reference_for(project: str, branch: str) -> str | None:
    """`alpha-engine#281`, from the project and a branch named for an issue.

    Computed rather than asked for. A model given the branch name will usually
    get this right, and "usually" is not good enough for a number that files
    the work under an issue and is never read again.

    A branch that is not named for an issue — `feat/runtime-isolation` — has no
    reference, and the message is left to stand on its own.
    """
    found = _ISSUE.match(branch.strip())
    return f"{project}#{found.group(1)}" if found and project else None


def _in_progress(path: Path, *, run: Run | None = None) -> str | None:
    """What git is in the middle of, if anything.

    Committing during a merge or a rebase means finishing somebody else's
    commit with a message written for a different one — recoverable, but not
    from a phone.
    """
    try:
        git_dir = Path(_run(path, "rev-parse", "--absolute-git-dir", run=run).strip())
    except GitError:
        return None
    for marker, what in (
        ("MERGE_HEAD", "a merge"),
        ("CHERRY_PICK_HEAD", "a cherry-pick"),
        ("REVERT_HEAD", "a revert"),
        ("rebase-merge", "a rebase"),
        ("rebase-apply", "a rebase"),
    ):
        if (git_dir / marker).exists():
            return what
    return None


@dataclass(frozen=True)
class Parted:
    """Origin's copy of a branch has commits the branch here does not, so a
    push is refused: why, and the command that brings the two together."""

    why: str
    command: str


def _lacks(path: Path, theirs: str, *, run: Run | None = None) -> list[str]:
    """The commits `theirs` has and the branch here does not, newest first, a
    line each. Nothing when git does not know `theirs` at all."""
    try:
        return _run(path, "log", "--format=%h %s", f"HEAD..{theirs}", "--", run=run).splitlines()
    except GitError:
        return []


def _on_origin(path: Path, branch: str, *, run: Run | None = None) -> str | None:
    """The commit origin's copy of this branch is at, or None when it has none.

    Asked, because what this repository remembers is from the last fetch: the
    branch may have moved since, or be gone. What it remembers stands when
    origin cannot be reached.
    """
    known = f"refs/remotes/origin/{branch}"
    try:
        listed = _run(path, "ls-remote", "origin", f"refs/heads/{branch}", run=run).split()
        if not listed:
            return None
        if not _knows(path, listed[0], run=run):
            _run(path, "fetch", "--quiet", "origin", f"refs/heads/{branch}", run=run)
        return listed[0]
    except (GitError, subprocess.TimeoutExpired):
        return known if _knows(path, known, run=run) else None


def _knows(path: Path, commit: str, *, run: Run | None = None) -> bool:
    try:
        _run(path, "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}", run=run)
    except GitError:
        return False
    return True


def parted(path: Path, branch: str, *, run: Run | None = None) -> Parted | None:
    """Why this branch cannot be pushed as it is, or None when it can.

    Two different things look the same to git, which refuses both with advice
    to pull. Measured on the evening this was written: a commit amended after
    it had been pushed, a refused push, a pull as advised — and the old commit
    came back to conflict with its own replacement.

    So the two are told apart by whether this branch ever stood where origin's
    copy does. It did: its commits were replaced or taken out here, by an amend,
    a rebase or a reset, and pulling would undo that. It did not: they came from
    somewhere else, and have to be brought in.

    Neither is done from here. Replacing what is on origin throws commits away,
    and bringing them in can stop in the middle; both want somebody at a desk.
    The command that replaces names the exact commit it may replace, so one that
    arrives in the meantime makes git refuse rather than be lost.
    """
    theirs = _on_origin(path, branch, run=run)
    if theirs is None or not (missing := _lacks(path, theirs, run=run)):
        return None
    theirs = _run(path, "rev-parse", theirs, run=run).strip()
    try:
        stood = _run(path, "reflog", "show", "--format=%H", f"refs/heads/{branch}", "--", run=run)
    except GitError:
        stood = ""

    shown = [f"• {line}" for line in missing[:PARTED_SHOWN]]
    if len(missing) > PARTED_SHOWN:
        shown.append(f"…and {len(missing) - PARTED_SHOWN} more")
    listed = "\n".join(shown)
    git, name = f"git -C {shlex.quote(str(path))}", shlex.quote(branch)
    if theirs in stood.split():
        return Parted(
            why=f"{branch} was changed here after it was pushed, by an amend, a rebase or a "
            f"reset. origin still has what this branch dropped:\n{listed}\n\n"
            "A push is refused while it does. Do not pull: that brings the dropped commits "
            "back to conflict with what replaced them. The command below puts the branch on "
            "origin as it is here, without them.",
            command=f"{git} push --force-with-lease={name}:{theirs} origin {name}",
        )
    return Parted(
        why=f"origin has commits on {branch} that were never here:\n{listed}\n\n"
        "A push is refused until this branch has them too. The command below brings them in "
        "under your own commits, keeps what is not committed yet, and pushes.",
        command=f"{git} pull --rebase --autostash origin {name} && {git} push origin {name}",
    )


def _status(path: Path, *, run: Run | None = None) -> list[tuple[str, str]]:
    """Every path git would commit, as (status letter, path).

    Read with `-z` rather than by line. Filenames contain spaces, and the
    line-oriented form quotes and escapes them — which is another parser to get
    wrong, on the one input nobody controls.

    A rename writes two NUL-separated paths, new first. The new name is the one
    that exists now.
    """
    raw = _run(path, "status", "--porcelain=v1", "-z", "--untracked-files=all", run=run)
    parts = raw.split("\0")
    found: list[tuple[str, str]] = []
    index = 0
    while index < len(parts):
        entry = parts[index]
        index += 1
        if len(entry) < 4:
            continue
        marks, name = entry[:2], entry[3:]
        if marks[0] == "R" or marks[1] == "R":
            # The old name follows in its own record, and is not a path to add.
            index += 1
        letter = UNTRACKED if marks == "??" else (marks[0] if marks[0] != " " else marks[1])
        found.append((letter, name))
    return found


def _counts(path: Path, *, run: Run | None = None) -> dict[str, tuple[int, int]]:
    """How far each tracked file moved, staged or not.

    `HEAD` rather than nothing: an agent that ran `git add` itself would
    otherwise have its work counted as zero.
    """
    counted: dict[str, tuple[int, int]] = {}
    for line in _run(path, "diff", "HEAD", "--numstat", run=run).splitlines():
        fields = line.split("\t")
        if len(fields) < 3:
            continue
        added, removed, name = fields[0], fields[1], fields[-1]
        # Binary files are counted as "-", which is not nothing changed.
        counted[name] = (
            int(added) if added.isdigit() else 0,
            int(removed) if removed.isdigit() else 0,
        )
    return counted


def _new_file_lines(path: Path, name: str) -> list[str]:
    """A new file's contents, as far as they are worth reading.

    Returns nothing for anything that does not decode as text — a binary asset
    has no lines, and guessing at them would put noise in front of the model.
    """
    try:
        found = (path / name).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError, ValueError):
        return []
    return found.splitlines()[:NEW_FILE_LINES]


def _diff(path: Path, changes: Sequence[Change], *, run: Run | None = None) -> tuple[str, bool]:
    """The diff a model should read, and whether it was cut short.

    Two halves, because git only writes one of them. `diff HEAD` covers every
    tracked file; a file git has never seen appears in no diff at all, so one is
    written here — which matters more than it sounds, since an agent asked to
    build something new produces exactly that and nothing else.
    """
    worth = [c for c in changes if not c.path.endswith(_NOT_WORTH_READING)]
    tracked = [c.path for c in worth if not c.is_new]

    body = _run(path, "diff", "HEAD", "--", *tracked, run=run) if tracked else ""

    pieces = [body] if body else []
    for change in worth:
        if not change.is_new:
            continue
        lines = _new_file_lines(path, change.path)
        if not lines:
            continue
        pieces.append(
            f"--- /dev/null\n+++ b/{change.path}\n" + "\n".join(f"+{line}" for line in lines)
        )

    whole = "\n".join(pieces)
    if len(whole) <= DIFF_LIMIT:
        return whole, False
    return whole[:DIFF_LIMIT], True


def read(path: Path, project: str, *, run: Run | None = None) -> Uncommitted:
    """What this repository would commit, or why it must not.

    Every refusal is returned rather than raised: the phone is told the same
    way whichever thing is wrong, and a repository somebody moved reads as
    "not on this machine" instead of a traceback in a log.
    """
    try:
        if not path.exists():
            return Uncommitted(blocked=f"{path} is not on this machine any more.")
        _run(path, "rev-parse", "--git-dir", run=run)
    except (GitError, OSError):
        return Uncommitted(blocked=f"{path} is not a git repository.")

    try:
        if (busy := _in_progress(path, run=run)) is not None:
            return Uncommitted(
                blocked=f"This repository is in the middle of {busy}. Finish it at a desk."
            )

        try:
            branch = _run(path, "symbolic-ref", "--quiet", "--short", "HEAD", run=run).strip()
        except GitError:
            # Detached: a commit here belongs to no branch and is lost the next
            # time anything is checked out.
            return Uncommitted(
                blocked="HEAD is detached, so a commit here would belong to no branch."
            )

        counted = _counts(path, run=run)
        changes = tuple(
            Change(
                status=letter,
                path=name,
                insertions=counted.get(name, (len(_new_file_lines(path, name)), 0))[0],
                deletions=counted.get(name, (0, 0))[1],
            )
            for letter, name in _status(path, run=run)
        )
        if not changes:
            return Uncommitted(
                branch=branch,
                blocked="Nothing has changed on this branch. There is nothing to commit.",
            )

        # Before the commit rather than at the push: one more commit on a branch
        # origin will refuse is one more to untangle. Origin itself is asked only
        # when what is remembered of it says so, which costs the usual commit
        # one `git log`.
        if _lacks(path, f"refs/remotes/origin/{branch}", run=run) and (
            apart := parted(path, branch, run=run)
        ):
            return Uncommitted(
                branch=branch,
                blocked=f"{apart.why}\n\nRun it at the desk, then /commit again:",
                command=apart.command,
            )

        diff, truncated = _diff(path, changes, run=run)
        style = tuple(
            line.strip()
            for line in _run(path, "log", f"-{STYLE_EXAMPLES}", "--format=%s", run=run).splitlines()
            if line.strip()
        )
    except (GitError, OSError) as refused:
        return Uncommitted(blocked=f"git could not read this repository: {refused}")

    return Uncommitted(
        branch=branch,
        reference=reference_for(project, branch),
        changes=changes,
        diff=diff,
        truncated=truncated,
        style=style,
    )


def described(path: Path, *, run: Run | None = None) -> str:
    """The change a commit would take, as Halyard can say it without the diff.

    What `git diff --stat HEAD` gives for the tracked files, and the untracked
    ones `git add -A` takes with them: the text a commit option's inspections
    read. Not the diff itself, which can be huge — they run `git diff`
    themselves for whatever they need. The stat is as wide as its names, so
    none is cut to `.../` and each path can be read as it is.
    """
    try:
        stat = _run(
            path, "diff", "--stat=1000", "--stat-graph-width=20", "HEAD", run=run
        ).splitlines()
        listed = _run(path, "ls-files", "--others", "--exclude-standard", "-z", run=run)
    except (GitError, OSError) as refused:
        return f"git could not say what this commit would take: {refused}"
    files, total = stat[:-1], stat[-1:]
    new = [name for name in listed.split("\0") if name]
    return "\n".join(
        [
            "The change a commit would take, as Halyard read it before committing: what "
            "changed, not how — `git diff HEAD` shows that.",
            "",
            "Tracked files, from `git diff --stat HEAD`:",
            *(_named(files) + total or ["none changed"]),
            "",
            "Untracked files, which `git add -A` takes with them:",
            *(_named(new) or ["none"]),
        ]
    )


def _named(lines: list[str]) -> list[str]:
    """The first `DESCRIBED_FILES` lines, and how many more there are."""
    if len(lines) <= DESCRIBED_FILES:
        return lines
    return [*lines[:DESCRIBED_FILES], f"…and {len(lines) - DESCRIBED_FILES} more"]


def flag_of(said: str) -> str | None:
    """The model's "worth another look" line, without its marker, or None.

    Read before the subject and removed from it. A flag that stayed in the
    message would be committed, and the whole point of it is that it is a
    question asked *instead* of committing.
    """
    for line in (said or "").splitlines():
        line = line.strip()
        if not line:
            continue
        return line.lstrip(FLAG).lstrip("!").strip() if line.startswith(FLAG) else None
    return None


#: Everything the model writing a commit message is, in place of Claude Code's
#: own system prompt. That prompt and its tools are most of what such a turn
#: costs, and a message written from the diff in front of it needs neither.
#: Measured on 2026-09-23 with the same seven-file change: 62,331 tokens of
#: context as it was, 11,676 like this, and a message just as good.
SYSTEM = (
    "You write git commit messages. Answer in exactly the shape the message asks "
    "for, and nothing else."
)


def prompt(work: Uncommitted, inquiry: str = "") -> str:
    """What to ask a model for.

    It is asked for the description only: the reference is put in front of it by
    `assemble`, and nothing here mentions one. It used to be told not to write
    the number, under twenty examples that all began with one, and a model
    weighed the two out loud where the subject goes — "…wait, the instruction
    says the reference is added automatically" — which was then committed.

    The house style is shown rather than described, without the references for
    the same reason. One project writes `shop#281 short thing` and this
    repository writes prose; neither is hard-coded anywhere, and a project that
    changes its mind changes its own log.
    """
    flagging = (
        [
            "",
            f"  {FLAG} <one line, only if the section at the end says to raise it>",
        ]
        if inquiry
        else []
    )
    parts = [
        "Describe a git commit of the changes below, for somebody who is away "
        "from their desk and has not seen any of this code.",
        "",
        "Answer in exactly this shape and nothing else:",
        *flagging,
        "",
        "  <the subject line>",
        "  ---",
        f"  - <what changed, one short line>   (at most {SUMMARY_LINES} of these)",
        "",
        "The subject line comes first, on its own, with no quotes, no code "
        "fence and no trailing full stop. Then `---` on its own line. Then the "
        "lines saying what actually changed and why it matters — plain "
        "sentences about the work, not a list of filenames, which are already "
        "on screen.",
    ]
    if style := _without_references(work.style, work.reference):
        shown = "\n".join(f"  {s}" for s in style)
        parts += [
            "",
            "Recent subjects from this repository. Match how they are written — "
            "their length, their mood, whether they name a scope:",
            shown,
        ]
    listed = "\n".join(f"  {c.status} {c.path}" for c in work.changes)
    parts += ["", f"Changed files on `{work.branch}` (? is a new file):", listed]
    if work.diff:
        parts += ["", "The changes:", "", work.diff]
        if work.truncated:
            parts += ["", "(The diff was cut short here; the file list above is complete.)"]
    if inquiry:
        # Last, and whole. It is the project's own writing about its own
        # failures, and summarising it here would be this file having an opinion
        # about a judgement that is deliberately not ours.
        parts += ["", "---", "", inquiry.strip()]
    return "\n".join(parts)


def _without_references(style: Sequence[str], reference: str | None) -> list[str]:
    """Past subjects as the model is to write one: without the `shop#281` in
    front. One that was nothing but its reference shows no style, and is left out."""
    if not reference:
        return list(style)
    ours = re.compile(rf"^{re.escape(reference.rpartition('#')[0])}#\d+\b[\s:]*", re.IGNORECASE)
    return [left for line in style if (left := ours.sub("", line))]


def summary_of(said: str) -> tuple[str, ...]:
    """The "what changed" lines, from what the model answered.

    Kept out of the commit itself. This repository writes one-line subjects and
    alpha-engine writes `alpha-engine#281 short thing`; a body neither of them
    has ever had would be this feature quietly changing how a project's history
    reads. It goes on the card, which is where the question was asked.
    """
    _, marker, rest = (said or "").partition("---")
    if not marker:
        return ()
    lines = []
    for line in rest.splitlines():
        cleaned = line.strip().lstrip("-*\u2022").strip()
        if cleaned:
            lines.append(cleaned)
    return tuple(lines[:SUMMARY_LINES])


def assemble(reference: str | None, said: str) -> str:
    """The model's line, made into the message that is actually committed.

    Tolerant of the model doing what it was not asked to: a line that already
    opens with the reference is not given a second one.

    The subject is the line right above the `---`, which is where it was asked
    for. A model that thinks out loud first does it above that, and taking the
    first line committed the thinking. Without a `---` there is no telling, and
    the first line stands.
    """
    above, marker, _ = (said or "").partition("---")
    # Models reach for a code fence even when told not to, and "```" is not a
    # subject. A flag line is skipped for a different reason: it is a question,
    # not a description, and committing it would be committing the doubt instead
    # of raising it.
    lines = [
        line
        for one in above.splitlines()
        if (line := one.strip().strip("`").strip()) and not line.startswith(FLAG)
    ]
    line = lines[-1 if marker else 0] if lines else ""
    if not reference:
        return line
    if line.lower().startswith(reference.lower()):
        return line
    return f"{reference} {line}" if line else reference


def commit(path: Path, message: str, *, run: Run | None = None) -> str:
    """Add everything git can see, commit it, and return the short sha.

    `add -A` rather than a list of the paths the card showed. The two agree in
    every ordinary case, and where they do not — a file written in the seconds
    between the card and the tap — committing the branch as it actually is
    beats committing a photograph of how it used to be. `.gitignore` is what
    decides the boundary, as it does for anybody typing this at a desk.
    """
    _run(path, "add", "-A", run=run)
    _run(path, "commit", "-m", message, run=run)
    return _run(path, "rev-parse", "--short", "HEAD", run=run).strip()


def identified(path: Path, revision: str, *, run: Run | None = None) -> tuple[str, str | None]:
    """A commit's id in full, and the id of the tree under it — or what was
    given, and None, when git does not say. Never raises: this is for a record
    of a commit already made."""
    try:
        said = _run(path, "rev-parse", f"{revision}^{{commit}}", f"{revision}^{{tree}}", run=run)
        whole, tree = said.split()
    except (GitError, OSError, subprocess.SubprocessError, ValueError):
        return revision, None
    return whole, tree


def brought_in(
    path: Path, revision: str, under: str, *, run: Run | None = None
) -> list[tuple[str, str]]:
    """The files a commit added or changed under a directory of the project,
    each with its text as committed. Not the files on disk: an agent may be on
    to the next thing by the time this is read."""
    names = _run(
        path,
        *("diff-tree", "-r", "--root", "--no-commit-id", "--name-only", "-z"),
        *("--diff-filter=d", revision, "--", under),
        run=run,
    )
    return [
        (name, _run(path, "show", f"{revision}:{name}", run=run))
        for name in names.split("\0")
        if name
    ]


def push(path: Path, branch: str, *, run: Run | None = None) -> str:
    """Send the branch to `origin`, and say where it landed.

    `--set-upstream` every time. A branch created from a GitLab issue and
    checked out locally usually has an upstream already, and one an agent made
    on the machine does not — the flag is harmless where it is redundant and is
    the difference between working and "no upstream configured" where it is not.

    Never `--force`, and nothing here takes an argument that could become one.
    A rejected push is a real answer, and not a thing to resolve from a phone:
    `parted` says what happened and what to run at the desk.
    """
    runner = run or subprocess.run
    done = runner(
        ["git", "-C", str(path), "push", "--set-upstream", "origin", branch],
        capture_output=True,
        text=True,
        timeout=PUSH_TIMEOUT,
        check=False,
        env=_environment(),
    )
    if done.returncode != 0:
        if (apart := parted(path, branch, run=run)) is not None:
            raise GitError(f"{apart.why}\n\nRun it at the desk:", command=apart.command)
        # What git ends with is advice — "hint: See the 'Note about
        # fast-forwards'…" — and the reason is on the line it marks.
        said = [line.strip() for line in (done.stderr or done.stdout or "").splitlines()]
        marked = [line for line in said if line.startswith(("!", "fatal:"))]
        raise GitError((marked or [line for line in said if line] or ["git push failed"])[0])
    return f"origin/{branch}"
