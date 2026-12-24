"""Tests for committing what is already work.

Driven against real repositories rather than a mocked `subprocess`. What can
actually go wrong here is misreading git's own output — a rename arriving as
three fields, a binary file counted as `-`, a detached head that looks like a
branch — and a mock would only ever return what this file already believes.

The refusals get the most attention. Everything this declines to do is a thing
somebody would otherwise have to undo from a phone.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from halyard import commits
from halyard.commits import repository


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    )
    return done.stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repository on an issue-named branch with one commit behind it."""
    place = tmp_path / "alpha-engine"
    place.mkdir()
    git(place, "init", "-q", "-b", "281-power-gen-minor-fixes")
    git(place, "config", "user.email", "t@example.com")
    git(place, "config", "user.name", "Tester")
    (place / "seed.txt").write_text("a\n")
    git(place, "add", ".")
    git(place, "commit", "-qm", "alpha-engine#279 p2")
    return place


def wrote(repo: Path, name: str, text: str) -> None:
    """An agent writing a file. Nothing stages it, which is the point."""
    (repo / name).write_text(text)


def stage(repo: Path, name: str, text: str) -> None:
    (repo / name).write_text(text)
    git(repo, "add", name)


# --- what the reference is, and is not -------------------------------------


def test_an_issue_branch_gives_the_reference_the_project_files_under() -> None:
    assert commits.reference_for("alpha-engine", "281-power-gen-minor-fixes") == "alpha-engine#281"


def test_a_branch_not_named_for_an_issue_gets_no_reference() -> None:
    """`feat/runtime-isolation` has no issue behind it, and inventing one would
    file the work under somebody else's."""
    assert commits.reference_for("halyard-fleet", "feat/runtime-isolation") is None
    assert commits.reference_for("halyard-fleet", "main") is None


def test_a_number_that_is_not_a_prefix_is_not_an_issue() -> None:
    assert commits.reference_for("p", "release-2026") is None
    assert commits.reference_for("p", "fix/282-thing") is None


# --- what is staged --------------------------------------------------------


def test_staged_changes_are_read_with_their_shape(repo: Path) -> None:
    stage(repo, "loader.py", "def load():\n    return 1\n")
    stage(repo, "seed.txt", "b\n")

    work = commits.read(repo, "alpha-engine")

    assert work.blocked is None
    assert work.branch == "281-power-gen-minor-fixes"
    assert work.reference == "alpha-engine#281"
    assert {(c.status, c.path) for c in work.changes} == {("A", "loader.py"), ("M", "seed.txt")}
    assert (work.insertions, work.deletions) == (3, 1)
    assert "def load()" in work.diff
    assert work.style == ("alpha-engine#279 p2",)


def test_a_rename_is_reported_under_the_name_it_has_now(repo: Path) -> None:
    """git writes a rename as `R100\told\tnew`, and taking the second field
    would name a file that no longer exists."""
    git(repo, "mv", "seed.txt", "planted.txt")

    work = commits.read(repo, "alpha-engine")

    assert [c.path for c in work.changes] == ["planted.txt"]
    assert work.changes[0].status == "R"


def test_a_binary_file_counts_as_something_rather_than_nothing(repo: Path) -> None:
    """numstat writes `-` for binary. Parsed naively that is a crash; parsed
    carelessly it is zero, and a commit of only images looks empty."""
    (repo / "logo.png").write_bytes(bytes(range(256)) * 8)
    git(repo, "add", "logo.png")

    work = commits.read(repo, "alpha-engine")

    assert [c.path for c in work.changes] == ["logo.png"]
    assert work.blocked is None


# --- what it refuses to do -------------------------------------------------


def test_a_file_nobody_staged_is_still_the_work(repo: Path) -> None:
    """The whole point. A navigator and a driver write code and stage nothing,
    and the first version of this answered "nothing is staged" to the person
    who asked it to commit an afternoon of their output."""
    (repo / "unwork.txt").write_text("written by an agent\n")

    work = commits.read(repo, "alpha-engine")

    assert work.blocked is None
    assert [c.path for c in work.changes] == ["unwork.txt"]
    assert work.changes[0].is_new
    assert "written by an agent" in work.diff


def test_a_clean_branch_is_the_only_nothing_to_commit(repo: Path) -> None:
    work = commits.read(repo, "alpha-engine")

    assert work.blocked is not None
    assert "Nothing has changed" in work.blocked
    assert work.changes == ()


def test_a_detached_head_is_refused(repo: Path) -> None:
    """A commit here belongs to no branch and is gone at the next checkout."""
    git(repo, "checkout", "-q", "--detach")
    stage(repo, "seed.txt", "b\n")

    assert "detached" in (commits.read(repo, "alpha-engine").blocked or "")


def test_a_half_finished_merge_is_refused(repo: Path) -> None:
    """Committing mid-merge finishes somebody else's commit under a message
    written for a different one."""
    stage(repo, "seed.txt", "b\n")
    (repo / ".git" / "MERGE_HEAD").write_text(git(repo, "rev-parse", "HEAD"))

    assert "a merge" in (commits.read(repo, "alpha-engine").blocked or "")


def test_a_rebase_in_progress_is_refused(repo: Path) -> None:
    stage(repo, "seed.txt", "b\n")
    (repo / ".git" / "rebase-merge").mkdir()

    assert "a rebase" in (commits.read(repo, "alpha-engine").blocked or "")


def test_a_directory_that_is_not_a_repository_is_refused(tmp_path: Path) -> None:
    assert "not a git repository" in (commits.read(tmp_path, "whatever").blocked or "")


def test_a_repository_that_was_moved_away_is_refused(tmp_path: Path) -> None:
    """Said as its own sentence: a path that vanished is a configuration
    problem, and "not a git repository" would send somebody looking at git."""
    gone = tmp_path / "moved-somewhere-else"

    assert "not on this machine" in (commits.read(gone, "whatever").blocked or "")


# --- what the model is shown ----------------------------------------------


def test_a_lockfile_is_listed_but_its_diff_is_not_sent(repo: Path) -> None:
    """Thousands of lines that say nothing a message could use."""
    stage(repo, "uv.lock", "\n".join(f"line {n}" for n in range(500)))
    stage(repo, "loader.py", "def load():\n    return 1\n")

    work = commits.read(repo, "alpha-engine")

    assert {c.path for c in work.changes} == {"uv.lock", "loader.py"}
    assert "def load()" in work.diff
    assert "line 499" not in work.diff


def test_a_commit_of_only_lockfiles_still_works(repo: Path) -> None:
    """With nothing worth reading there is no diff, and the file list has to
    carry the message on its own rather than the whole thing failing."""
    stage(repo, "uv.lock", "version = 2\n")

    work = commits.read(repo, "alpha-engine")

    assert work.blocked is None
    assert work.diff == ""
    assert [c.path for c in work.changes] == ["uv.lock"]


def test_a_diff_too_large_to_send_is_cut_and_says_so(repo: Path) -> None:
    """Written into a tracked file, so the whole thing reaches `diff HEAD` —
    a new file is capped at `NEW_FILE_LINES` before it ever gets here."""
    (repo / "seed.txt").write_text("\n".join(f"x = {n}" for n in range(20_000)))

    work = commits.read(repo, "alpha-engine")

    assert work.truncated is True
    assert len(work.diff) == repository.DIFF_LIMIT
    assert "cut short" in commits.prompt(work)


def test_the_prompt_never_mentions_the_reference(repo: Path) -> None:
    """Halyard puts it in front. Told not to write one under examples that all
    began with one, a model argued it out where the subject goes, and that was
    committed."""
    stage(repo, "loader.py", "x = 1\n")

    work = commits.read(repo, "alpha-engine")
    asked = commits.prompt(work)

    assert work.reference == "alpha-engine#281"
    assert "alpha-engine#279 p2" in work.style
    assert "alpha-engine#" not in asked and "reference" not in asked
    assert "\n  p2\n" in asked  # the house style, shown not described
    assert "loader.py" in asked


def test_only_this_projects_references_come_off_the_examples() -> None:
    work = commits.Uncommitted(
        branch="12-fees",
        reference="shop#12",
        style=("shop#9: round fees", "Shop#8 fix it", "shop#7", "Drop shop#6 for good", "app#5 go"),
    )

    shown = commits.prompt(work).partition("whether they name a scope:\n")[2].splitlines()[:4]

    assert shown == ["  round fees", "  fix it", "  Drop shop#6 for good", "  app#5 go"]


def test_a_prompt_without_a_reference_does_not_mention_one(repo: Path) -> None:
    git(repo, "checkout", "-q", "-b", "feat/runtime-isolation")
    stage(repo, "loader.py", "x = 1\n")

    asked = commits.prompt(commits.read(repo, "halyard-fleet"))

    assert "issue reference" not in asked


# --- a branch that has parted from origin -----------------------------------

BRANCH = "281-power-gen-minor-fixes"


@pytest.fixture
def pushed(tmp_path: Path, repo: Path) -> Path:
    """The same repository, with its branch on an origin."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "-q", "-u", "origin", BRANCH)
    return repo


def elsewhere(tmp_path: Path, name: str, text: str = "theirs\n") -> None:
    """Another machine pushing one commit to the same branch."""
    other = tmp_path / f"elsewhere-{name}"
    subprocess.run(
        ["git", "clone", "-q", "-b", BRANCH, str(tmp_path / "origin.git"), str(other)], check=True
    )
    git(other, "config", "user.email", "o@example.com")
    git(other, "config", "user.name", "Other")
    (other / name).write_text(text)
    git(other, "add", ".")
    git(other, "commit", "-qm", f"alpha-engine#281 {name}")
    git(other, "push", "-q", "origin", BRANCH)


def at_the_desk(command: str) -> subprocess.CompletedProcess[str]:
    """The command as somebody pastes it, from wherever they are."""
    return subprocess.run(command, shell=True, capture_output=True, text=True, check=False)


def on_origin(repo: Path) -> list[str]:
    git(repo, "fetch", "-q", "origin")
    return git(repo, "log", "--format=%s", f"origin/{BRANCH}").splitlines()


def test_a_commit_amended_after_it_was_pushed_is_said_before_the_next_one(pushed: Path) -> None:
    """What happened: an amend, a commit on top, a refused push, git's advice to
    pull, and the old commit back in conflict with its own replacement."""
    old = git(pushed, "rev-parse", "HEAD").strip()
    git(pushed, "commit", "-q", "--amend", "-m", "alpha-engine#279 a better name")
    wrote(pushed, "loader.py", "x = 1\n")

    work = commits.read(pushed, "alpha-engine")

    assert "changed here after it was pushed" in work.blocked
    assert "alpha-engine#279 p2" in work.blocked and "Do not pull" in work.blocked
    assert f"--force-with-lease={BRANCH}:{old} " in work.command
    assert at_the_desk(work.command).returncode == 0
    assert on_origin(pushed) == ["alpha-engine#279 a better name"]
    again = commits.read(pushed, "alpha-engine")
    assert again.blocked is None and [c.path for c in again.changes] == ["loader.py"]


def test_a_commit_taken_back_after_it_was_pushed_is_said_too(pushed: Path) -> None:
    stage(pushed, "loader.py", "x = 1\n")
    git(pushed, "commit", "-qm", "alpha-engine#281 loader")
    git(pushed, "push", "-q", "origin", BRANCH)
    git(pushed, "reset", "-q", "--soft", "HEAD~1")

    work = commits.read(pushed, "alpha-engine")

    assert "changed here after it was pushed" in work.blocked
    assert "alpha-engine#281 loader" in work.blocked and "279" not in work.blocked


def test_what_arrives_after_the_answer_is_not_thrown_away(tmp_path: Path, pushed: Path) -> None:
    """The command may replace the commit it was written about and no other,
    even once a fetch has told this repository about the newer one."""
    git(pushed, "commit", "-q", "--amend", "-m", "alpha-engine#279 a better name")
    wrote(pushed, "loader.py", "x = 1\n")
    work = commits.read(pushed, "alpha-engine")

    elsewhere(tmp_path, "late.py")
    git(pushed, "fetch", "-q", "origin")

    assert at_the_desk(work.command).returncode != 0
    assert "alpha-engine#281 late.py" in on_origin(pushed)


def test_commits_from_another_machine_are_brought_in_not_replaced(
    tmp_path: Path, pushed: Path
) -> None:
    elsewhere(tmp_path, "theirs.py")
    git(pushed, "fetch", "-q", "origin")
    wrote(pushed, "loader.py", "x = 1\n")
    (pushed / "seed.txt").write_text("a\nb\n")

    work = commits.read(pushed, "alpha-engine")

    assert "never here" in work.blocked and "alpha-engine#281 theirs.py" in work.blocked
    assert "force" not in work.command
    assert at_the_desk(work.command).returncode == 0
    again = commits.read(pushed, "alpha-engine")
    assert again.blocked is None
    assert {c.path for c in again.changes} == {"loader.py", "seed.txt"}
    assert (pushed / "theirs.py").exists()


def test_a_push_refused_for_a_commit_nobody_had_fetched_says_so(
    tmp_path: Path, pushed: Path
) -> None:
    elsewhere(tmp_path, "theirs.py")
    wrote(pushed, "loader.py", "x = 1\n")
    assert commits.read(pushed, "alpha-engine").blocked is None
    commits.commit(pushed, "alpha-engine#281 loader")

    with pytest.raises(commits.GitError) as refused:
        commits.push(pushed, BRANCH)

    assert "never here" in str(refused.value) and "hint" not in str(refused.value)
    assert at_the_desk(refused.value.command).returncode == 0
    assert on_origin(pushed)[:2] == ["alpha-engine#281 loader", "alpha-engine#281 theirs.py"]


def test_a_push_refused_after_an_amend_says_not_to_pull(pushed: Path) -> None:
    git(pushed, "commit", "-q", "--amend", "-m", "alpha-engine#279 a better name")

    with pytest.raises(commits.GitError, match="Do not pull") as refused:
        commits.push(pushed, BRANCH)

    assert at_the_desk(refused.value.command).returncode == 0
    assert on_origin(pushed) == ["alpha-engine#279 a better name"]


def test_a_push_origin_declines_gives_its_reason_not_the_advice(
    tmp_path: Path, pushed: Path
) -> None:
    hook = tmp_path / "origin.git" / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    stage(pushed, "loader.py", "x = 1\n")
    commits.commit(pushed, "alpha-engine#281 loader")

    with pytest.raises(commits.GitError, match="pre-receive hook declined") as refused:
        commits.push(pushed, BRANCH)

    assert refused.value.command is None


def test_a_push_with_nowhere_to_go_names_what_is_missing(repo: Path) -> None:
    """Git's last line there is "and the repository exists."."""
    with pytest.raises(commits.GitError, match="fatal: 'origin' does not appear"):
        commits.push(repo, BRANCH)


def test_the_usual_commit_does_not_ask_origin_anything(pushed: Path) -> None:
    """A phone waits for this, and a branch that is only ahead has nothing to ask."""
    stage(pushed, "loader.py", "x = 1\n")
    git(pushed, "commit", "-qm", "alpha-engine#281 loader")
    wrote(pushed, "more.py", "x = 1\n")
    asked: list[str] = []

    def run(arguments, **options):
        asked.append(arguments[3])
        return subprocess.run(arguments, **options)

    assert commits.read(pushed, "alpha-engine", run=run).blocked is None
    assert not {"ls-remote", "fetch"} & set(asked)


def test_a_branch_gone_from_origin_can_be_committed_to(pushed: Path) -> None:
    """Merged and deleted there, and remembered here until somebody prunes."""
    git(pushed, "commit", "-q", "--amend", "-m", "alpha-engine#279 a better name")
    git(pushed / ".." / "origin.git", "update-ref", "-d", f"refs/heads/{BRANCH}")
    wrote(pushed, "loader.py", "x = 1\n")

    assert commits.read(pushed, "alpha-engine").blocked is None


def test_an_origin_out_of_reach_is_taken_as_last_seen(tmp_path: Path, pushed: Path) -> None:
    git(pushed, "commit", "-q", "--amend", "-m", "alpha-engine#279 a better name")
    (tmp_path / "origin.git").rename(tmp_path / "unplugged.git")
    wrote(pushed, "loader.py", "x = 1\n")

    assert "Do not pull" in commits.read(pushed, "alpha-engine").blocked


def test_a_long_way_apart_names_a_few_and_counts_the_rest(pushed: Path) -> None:
    for n in range(8):
        git(pushed, "commit", "-q", "--allow-empty", "-m", f"step {n}")
    git(pushed, "push", "-q", "origin", BRANCH)
    git(pushed, "reset", "-q", "--hard", "HEAD~8")
    wrote(pushed, "loader.py", "x = 1\n")

    said = commits.read(pushed, "alpha-engine").blocked

    assert "step 7" in said and "step 3" in said and "step 2" not in said
    assert "and 3 more" in said


# --- turning what the model said into a message ----------------------------


def test_the_reference_is_put_in_front_of_what_the_model_wrote() -> None:
    assert commits.assemble("alpha-engine#281", "power gen fixes") == (
        "alpha-engine#281 power gen fixes"
    )


def test_a_model_that_wrote_the_reference_anyway_does_not_get_two() -> None:
    assert commits.assemble("alpha-engine#281", "alpha-engine#281 power gen fixes") == (
        "alpha-engine#281 power gen fixes"
    )


def test_a_fenced_or_padded_answer_is_taken_apart() -> None:
    assert commits.assemble("p#1", "```\nthe subject\n```") == "p#1 the subject"
    assert commits.assemble("p#1", '  "the subject"  ') == 'p#1 "the subject"'


def test_thinking_out_loud_above_the_subject_is_not_committed() -> None:
    """The first line used to be taken, and a model that weighed its
    instructions first had that sentence committed as the subject."""
    said = (
        "shop#12 is in the subject, and it should not be... wait, it is added automatically.\n"
        "\n"
        "Round fees to the cent\n"
        "---\n"
        "- Fees were cut, not rounded\n"
    )

    assert commits.assemble("shop#12", said) == "shop#12 Round fees to the cent"
    assert commits.summary_of(said) == ("Fees were cut, not rounded",)


def test_a_fence_or_a_flag_beside_the_subject_is_not_the_subject() -> None:
    assert commits.assemble("p#1", "```\nthe subject\n```\n---\n- why") == "p#1 the subject"
    assert commits.assemble("p#1", "\u26a0 look\nthe subject\n---\n- why") == "p#1 the subject"
    assert commits.assemble("p#1", "\u26a0 look\n---\n- why") == "p#1"


def test_without_the_marker_the_first_line_is_the_subject() -> None:
    assert commits.assemble("p#1", "the subject\n\nsome more about it") == "p#1 the subject"


def test_a_model_that_said_nothing_leaves_the_reference_standing() -> None:
    """`alpha-engine#282` on its own is a real commit in this history, so it is
    a poor message rather than an invalid one."""
    assert commits.assemble("alpha-engine#282", "   ") == "alpha-engine#282"


def test_without_a_reference_the_line_stands_alone() -> None:
    assert commits.assemble(None, "One shape for a listed session") == (
        "One shape for a listed session"
    )


# --- making it --------------------------------------------------------------


def test_the_commit_is_made_and_its_sha_comes_back(repo: Path) -> None:
    stage(repo, "loader.py", "x = 1\n")

    sha = commits.commit(repo, "alpha-engine#281 loader stub")

    assert git(repo, "log", "-1", "--format=%s").strip() == "alpha-engine#281 loader stub"
    assert git(repo, "rev-parse", "--short", "HEAD").strip() == sha


def test_a_message_full_of_shell_is_committed_as_text(repo: Path) -> None:
    """The message is written by a model and can be typed over by a person, and
    it reaches `git commit -m`. Through argv, where a backtick is a backtick."""
    hostile = 'fix `whoami`; rm -rf / && echo "$(id)"'
    stage(repo, "loader.py", "x = 1\n")

    commits.commit(repo, hostile)

    assert git(repo, "log", "-1", "--format=%s").strip() == hostile
    assert (repo / "loader.py").exists()


def test_a_commit_that_git_refuses_says_what_git_said(repo: Path) -> None:
    """Nothing staged, so `git commit` fails. The message it gives is more
    useful than anything this module could invent."""
    with pytest.raises(commits.GitError):
        commits.commit(repo, "nothing to see")


def test_git_is_never_allowed_to_ask_a_person_anything(repo: Path, monkeypatch) -> None:
    """Nothing running this has a terminal.

    Measured in the field: a push to a remote with no stored credential wants a
    username, and it failed fast only because there was no tty at all — "could
    not read Username for 'https://gitlab.com': Device not configured". Given a
    tty it would block, and given an askpass it would put a dialog on a desktop
    nobody is sitting at. Either way the phone waits out the timeout.
    """
    seen: dict[str, str] = {}

    def watching(command, **kwargs):
        seen.update(kwargs.get("env") or {})
        return subprocess.run(command, capture_output=True, text=True, check=False)

    wrote(repo, "loader.py", "x = 1\n")
    commits.read(repo, "alpha-engine", run=watching)

    assert seen["GIT_TERMINAL_PROMPT"] == "0"
    assert seen["GIT_ASKPASS"] == ""
    assert seen["SSH_ASKPASS"] == ""
    # Inherited, not replaced: git needs PATH and HOME to work at all.
    assert "PATH" in seen


# --- what a commit option's inspections read -------------------------------


def test_the_change_is_described_by_its_stat_and_its_untracked_files(repo: Path) -> None:
    """What git says of it, not the diff, which can be huge."""
    wrote(repo, "seed.txt", "b\nc\n")
    wrote(repo, "loader.py", "x = 1\n")

    said = commits.described(repo)

    assert said.splitlines()[2:] == [
        "Tracked files, from `git diff --stat HEAD`:",
        " seed.txt | 3 ++-",
        " 1 file changed, 2 insertions(+), 1 deletion(-)",
        "",
        "Untracked files, which `git add -A` takes with them:",
        "loader.py",
    ]
    assert "x = 1" not in said


def test_a_long_path_is_named_whole(repo: Path) -> None:
    """Cut to `.../`, a path cannot be read with `git diff` afterwards."""
    deep = repo / "src" / "a-directory-with-a-long-name" / "and-another-one-below-it"
    deep.mkdir(parents=True)
    (deep / "a_module_whose_name_is_long_too.py").write_text("x = 1\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "deep")
    (deep / "a_module_whose_name_is_long_too.py").write_text("x = 2\n")

    said = commits.described(repo)

    assert (
        " src/a-directory-with-a-long-name/and-another-one-below-it/"
        "a_module_whose_name_is_long_too.py | 2 +-"
    ) in said
    assert "..." not in said


def test_what_git_add_leaves_out_is_left_out(repo: Path) -> None:
    wrote(repo, ".gitignore", "build/\n")
    (repo / "build").mkdir()
    wrote(repo, "build/out.bin", "x")

    said = commits.described(repo)

    assert said.splitlines()[-1] == ".gitignore"
    assert "out.bin" not in said
    assert "Tracked files, from `git diff --stat HEAD`:\nnone changed" in said


def test_nothing_untracked_says_none(repo: Path) -> None:
    wrote(repo, "seed.txt", "b\n")

    assert commits.described(repo).endswith("takes with them:\nnone")


def test_a_change_across_many_files_is_named_up_to_a_limit(repo: Path, monkeypatch) -> None:
    """The count git ends its stat with still says how big it is."""
    monkeypatch.setattr(repository, "DESCRIBED_FILES", 2)
    for name in ("a", "b", "c"):
        stage(repo, f"{name}.py", "x\n")
        wrote(repo, f"new-{name}.py", "y\n")
    git(repo, "commit", "-qm", "three")
    for name in ("a", "b", "c"):
        wrote(repo, f"{name}.py", "z\n")

    said = commits.described(repo).splitlines()

    assert said[3:6] == [" a.py | 2 +-", " b.py | 2 +-", "…and 1 more"]
    assert said[6].startswith(" 3 files changed")
    assert said[-3:] == ["new-a.py", "new-b.py", "…and 1 more"]


def test_a_repository_git_cannot_read_is_said_rather_than_raised(tmp_path: Path) -> None:
    assert commits.described(tmp_path).startswith("git could not say what this commit would take: ")


def test_prose_alone_is_told_apart_and_still_warned_about(repo: Path) -> None:
    """Nothing is run for documentation; what was written is still read."""
    from halyard.commits.validation import only_documentation

    wrote(repo, "NOTES.md", "the notes\n")
    prose = commits.read(repo, "alpha-engine")
    wrote(repo, "loader.py", "x = 1\n")
    code = commits.read(repo, "alpha-engine")

    assert only_documentation(prose) is True
    assert commits.check(prose).warnings == ("281 appears nowhere in the code this would commit",)
    assert only_documentation(code) is False
