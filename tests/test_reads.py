"""Tests for the reads that go through without a card.

Weighted the way `test_writes.py` is: every way through that was found — by a
review, by measuring, by reading the old rules — is a case here, because a
false grant hands an agent something nobody saw, and a false card costs a tap.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from halyard.core.reads import judge


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    (root / ".git").mkdir(parents=True)
    (root / "src" / "a" / "b").mkdir(parents=True)
    (root / "NOTES").mkdir()
    (root / "src" / "x.py").write_text("x = 1\n")
    (root / "NOTES" / "x.json").write_text("{}\n")
    (root / ".env").write_text("TOKEN=secret\n")
    (root / ".env.example").write_text("TOKEN=\n")
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "passwd").write_text("root\n")
    return root


def allowed(command: str, project: Path, cwd: Path | str | None = None) -> bool:
    return judge(command, cwd=str(cwd or project), project=str(project)).allowed


# --- what goes through ---------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "git grep -n foo",
        "grep -rn TODO src | head -20",
        "sed -n '1,40p' src/x.py",
        "rg -n x src 2>/dev/null | head",
        "git log --oneline -5",
        "git status && git diff --stat",
        "ls -la",
        "cat src/x.py | wc -l",
        'grep -n "->" src/x.py',
        "find . -name '*.py' -maxdepth 2",
        "[ -d src ] && ls src",
        'echo "---"; git branch --show-current',
        "wc -l < src/x.py",
        "git show HEAD:src/x.py",
        "jq '.a' NOTES/x.json",
        "sort -k2 src/x.py | uniq -c",
        "LC_ALL=C sort src/x.py",
        "cat .env.example",
    ],
)
def test_a_read_inside_the_project_goes_through(command: str, project: Path) -> None:
    assert allowed(command, project)


def test_a_cd_into_the_project_is_followed(project: Path) -> None:
    """How one runtime wraps every command: 2346 of them in two weeks."""
    assert allowed(f'cd "{project}"\ngrep -n thing .', project)
    assert allowed(f"cd {project} && git log -3", project)


def test_the_reason_names_what_ran(project: Path) -> None:
    """Written into the audit record, so a grant can be read back later."""
    verdict = judge("git grep -n x | head -3", cwd=str(project), project=str(project))

    assert verdict.why == "a read inside the project: git grep, head"


@pytest.mark.parametrize(
    "command",
    ["ls\ngit status", "ls; git status", "ls && git status", "ls || git status", "ls | wc -l"],
)
def test_every_separator(command: str, project: Path) -> None:
    assert allowed(command, project)


@pytest.mark.parametrize(
    "command",
    [
        "cat src/x.py 2>&1 | head",
        "cat src/x.py >/dev/null",
        "cat src/x.py 2>/dev/null",
        "cat src/x.py &>/dev/null",
        "echo done >&2",
    ],
)
def test_a_redirect_that_writes_nothing_is_not_a_write(command: str, project: Path) -> None:
    """1446 cards over two weeks were a read with `2>/dev/null` on the end, and
    5,093 medium labels came from a rule that read `2>&1` as a file write."""
    assert allowed(command, project)


@pytest.mark.parametrize(
    "command",
    ["grep 'x$' src/x.py", 'grep -n "\\$var" src/x.py', "echo cost: $", "echo '$HOME'"],
)
def test_a_dollar_that_expands_nothing_is_text(command: str, project: Path) -> None:
    assert allowed(command, project)


# --- the ways through that were found ------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        # One read made the whole command low under the old rules.
        "ls | xargs rm",
        "echo ok; python3 x.py",
        "cat src/x.py && ./run.sh",
        "find . -name '*.pyc' -delete",
        "git branch -D feature",
        # A single part that runs a program.
        "awk 'BEGIN {system(\"python3 x.py\")}'",
        "awk '{print $1}' src/x.py",
        "find . -exec rm {} \\;",
        "rg --pre cat x",
        "git -c core.pager=x log",
        "sed 's/a/b/e' src/x.py",
        "jq -n env",
        # Hidden from the old judge by redaction.
        "TOKEN=$(python3${IFS}x.py) git status",
        # Out of the project.
        "cat ../outside/passwd",
        "cd /tmp && cat outside.txt",
        "ls ~",
        "cat /etc/*",
        "git -C /tmp log",
        # Writes.
        "ls > out.txt",
        "echo hi >> NOTES/x.md",
        "sort -o out.txt src/x.py",
        "git diff --output=/tmp/x",
        "sed -i 's/a/b/' src/x.py",
        "sed 's/a/b/w out' src/x.py",
        # Code, which a read is not: test runs come back as project permissions.
        "uv run pytest -q 2>&1 | tail -5",
        "python3 -c 'print(1)'",
    ],
)
def test_a_way_through_is_a_card(command: str, project: Path) -> None:
    assert not allowed(command, project)


@pytest.mark.parametrize(
    "command",
    ["echo $TOKEN", 'echo "$TOKEN"', "echo ${TOKEN}", "ls `pwd`", "diff <(ls) <(ls src)"],
)
def test_an_expansion_is_not_understood(command: str, project: Path) -> None:
    """What `$` or a backtick becomes is only known when it runs."""
    assert not allowed(command, project)


@pytest.mark.parametrize(
    "command",
    ["cat <<EOF\nhi\nEOF", "cat <<< hi", "(ls)", "{ ls; }", "ls &", "! ls"],
)
def test_a_heredoc_a_group_or_the_background_is_not_understood(command: str, project: Path) -> None:
    assert not allowed(command, project)


# --- paths ---------------------------------------------------------------------


def test_a_symlink_out_of_the_project_is_outside(project: Path, tmp_path: Path) -> None:
    """Resolved before it is judged, like every path in `writes.py`."""
    (project / "escape").symlink_to(tmp_path / "outside", target_is_directory=True)

    assert not allowed("cat escape/passwd", project)


def test_a_cd_that_may_not_have_happened_is_judged_from_both(project: Path) -> None:
    """If the `cd` fails, what follows runs where it started. From `src/a/b`
    the path is inside; from the project it is not — and even `&&` is no
    guarantee once a `;` follows it."""
    assert not allowed("cd src/a/b; cat ../../../../outside/passwd", project)
    assert not allowed("cd src/a/b && true; cat ../../../../outside/passwd", project)
    assert not allowed("cd src/a/b || cat ../../../../outside/passwd", project)


def test_running_outside_the_project_lets_nothing_through(project: Path, tmp_path: Path) -> None:
    assert not allowed("ls", project, cwd=tmp_path / "outside")


def test_no_project_means_no_grant(project: Path) -> None:
    assert not judge("ls", cwd=str(project), project=None).allowed


def test_a_file_that_may_hold_a_secret_asks_even_inside(project: Path) -> None:
    assert not allowed("cat .env", project)
    assert not allowed("grep TOKEN .env", project)
    assert not allowed("cd src && cat ../.env", project)


def test_a_glob_that_reaches_a_secret_asks(project: Path) -> None:
    """Expanded before it is judged: `.*` names `.env`."""
    assert not allowed("cat .*", project)
    assert allowed("cat src/*.py", project)


def test_a_template_is_not_a_secret(project: Path) -> None:
    """`.env.example` is committed so people know which settings exist."""
    assert allowed("cat .env.example", project)


def test_a_repository_above_the_project_is_not_read(tmp_path: Path) -> None:
    """Git reads the repository it finds, not the project. A home directory
    kept in git would hand every file in it to `git show`."""
    above = tmp_path / "home"
    (above / ".git").mkdir(parents=True)
    inner = above / "work"
    inner.mkdir()

    assert not allowed("git log -3", inner)
    assert allowed("ls", inner)


# --- options -------------------------------------------------------------------


@pytest.mark.parametrize(
    "command", ["sort --out=x src/x.py", "git log --outp=/tmp/x", "sed --in-pl src/x.py"]
)
def test_a_long_option_cut_short_is_still_that_option(command: str, project: Path) -> None:
    """GNU tools and git take any unambiguous start of a long option."""
    assert not allowed(command, project)


@pytest.mark.parametrize(
    ("command", "through"),
    [
        ("sed -n '1,40p' src/x.py", True),
        ("sed -n '/x/p' src/x.py", True),
        ("sed 's/a/b/g' src/x.py", True),
        ("sed 20q src/x.py", True),
        ("sed -n '1p;5p' src/x.py", True),
        ("sed -ni 's/a/b/' src/x.py", False),
        ("sed -f script.sed src/x.py", False),
        ("sed 'y/ab/cd/' src/x.py", False),
        ("sed '1r /etc/passwd' src/x.py", False),
    ],
)
def test_sed_only_prints(command: str, through: bool, project: Path) -> None:
    assert allowed(command, project) is through


@pytest.mark.parametrize(
    ("command", "through"),
    [
        ("find src -type f", True),
        ("find . -name x -newer src/x.py", True),
        ("find -H /etc -name passwd", False),
        ("find . -newer /etc/passwd", False),
        ("find . -fprint out.txt", False),
        ("find -L . -name x", False),
    ],
)
def test_find_starts_nowhere_outside_and_does_nothing(
    command: str, through: bool, project: Path
) -> None:
    assert allowed(command, project) is through


@pytest.mark.parametrize(
    ("command", "through"),
    [
        ("git diff HEAD~1 --stat", True),
        ("git branch -vv", True),
        ("git branch --contains HEAD", True),
        ("git tag -l 'v*'", True),
        ("git stash list", True),
        ("git remote -v", True),
        ("git reflog", True),
        ("git commit -m x", False),
        ("git push", False),
        ("git checkout main", False),
        ("git branch new-name", False),
        ("git tag v9", False),
        ("git stash", False),
        ("git config --list", False),
        ("git diff --no-index /etc/passwd x", False),
        ("git grep -O x", False),
        ("git fetch", False),
    ],
)
def test_git_reads_and_nothing_else(command: str, through: bool, project: Path) -> None:
    assert allowed(command, project) is through


@pytest.mark.parametrize(
    ("command", "through"),
    [
        ("rg -tpy x src", True),
        ("rg --files src", True),
        ("rg -uu TOKEN", False),
        ("rg --no-ignore-vcs x", False),
        ("rg -L x", False),
        ("rg --hostname-bin x y", False),
        ("grep -R x src", False),
        ("grep -f /etc/passwd x src", False),
        ("grep -rnf/etc/passwd src", False),
        ("grep -rnf ../outside/passwd src", False),
    ],
)
def test_searches_run_nothing_and_read_nothing_outside(
    command: str, through: bool, project: Path
) -> None:
    assert allowed(command, project) is through


@pytest.mark.parametrize(
    ("command", "through"),
    [
        ("LC_ALL=C sort src/x.py", True),
        ("GIT_EXTERNAL_DIFF=x git diff", False),
        ("PAGER=x git log", False),
        ("PATH=/tmp/evil; ls", False),
    ],
)
def test_the_environment_a_read_may_run_with(command: str, through: bool, project: Path) -> None:
    """`GIT_EXTERNAL_DIFF` runs a program; `PATH` changes which one runs."""
    assert allowed(command, project) is through


def test_jq_reads_no_environment_and_no_file_outside(project: Path) -> None:
    assert not allowed("jq -n '$ENV.TOKEN'", project)
    assert not allowed("jq --rawfile t /etc/passwd -n '$t'", project)
    assert allowed("jq --arg k v '.[$k]' NOTES/x.json", project)


def test_set_may_change_how_errors_stop_but_not_print_everything(project: Path) -> None:
    assert allowed("set -euo pipefail; git status", project)
    assert not allowed("set", project)


def test_a_program_named_by_its_path_is_not_a_read(project: Path) -> None:
    assert not allowed("./cat src/x.py", project)
    assert not allowed("/bin/cat src/x.py", project)


# --- a project's own commands ----------------------------------------------------


def runs(*texts: str):
    from halyard.core.reads import run_entry

    return tuple(run_entry(text) for text in texts)


def ran(command: str, project: Path, *entries: str) -> bool:
    return judge(command, cwd=str(project), project=str(project), runs=runs(*entries)).allowed


def test_a_test_run_is_not_a_read() -> None:
    """It runs the project's code, and a test the agent just wrote with it."""
    assert not judge("uv run pytest -q", cwd="/", project="/").allowed


def test_an_entry_runs_as_written(project: Path) -> None:
    assert ran("make test-fast", project, "make test-fast")
    assert not ran("make test-fast", project, "make lint-be")


def test_a_run_and_a_read_are_one_command(project: Path) -> None:
    """How an agent actually types it."""
    assert ran("make test-fast 2>&1 | tail -20", project, "make test-fast")
    assert ran(f"cd {project} && make test-fast", project, "make test-fast")
    assert not ran("make test-fast > /tmp/log", project, "make test-fast")
    assert not ran("make test-fast; rm -rf x", project, "make test-fast")


def test_more_arguments_only_where_the_entry_takes_them(project: Path) -> None:
    """`make test-fast clean` runs another target."""
    assert not ran("make test-fast clean", project, "make test-fast")
    assert ran("uv run pytest -q src -k name", project, "uv run pytest *")


def test_more_arguments_stay_inside_the_project(project: Path) -> None:
    assert not ran("uv run pytest /etc", project, "uv run pytest *")
    assert not ran("uv run pytest ../outside", project, "uv run pytest *")
    assert not ran("uv run pytest --rootdir=/", project, "uv run pytest *")
    assert not ran("uv run pytest .env", project, "uv run pytest *")


def test_a_setting_only_where_the_entry_names_it(project: Path) -> None:
    """Measured: 659 cards set `UV_CACHE_DIR` in front of the command."""
    entry = "UV_CACHE_DIR=* uv run pytest *"
    assert ran("UV_CACHE_DIR=/tmp/uv uv run pytest -q", project, entry)
    assert ran("uv run pytest -q", project, entry)
    assert not ran("PYTHONPATH=/tmp uv run pytest -q", project, entry)


def test_a_word_in_the_middle(project: Path) -> None:
    """Measured: 301 cards named a workspace package with `--package`."""
    entry = "uv run --package * pytest *"
    assert ran("uv run --package api pytest -q src", project, entry)
    assert not ran("uv run --package api python x.py", project, entry)


def test_the_reason_says_it_was_the_projects_own(project: Path) -> None:
    verdict = judge(
        "make test-fast 2>&1 | tail -5",
        cwd=str(project),
        project=str(project),
        runs=runs("make test-fast"),
    )

    assert verdict.why == "the project's own `runs:` and reads inside it: make test-fast, tail"


@pytest.mark.parametrize(
    "entry",
    [
        "make test-fast",
        "make lint-be",
        "uv run pytest *",
        "uv run --no-sync pytest *",
        "uv run --package * pytest *",
        "UV_CACHE_DIR=* uv run pytest *",
        "npx vitest run *",
        "npm run test",
        "uv run ruff check *",
        "uv run python -m pytest *",
        "pnpm exec vitest *",
        ".venv/bin/python -m pytest *",
        "git fetch",
    ],
)
def test_a_projects_own_command_is_taken(entry: str) -> None:
    from halyard.core.reads import run_entry

    assert run_entry(entry).text == entry


@pytest.mark.parametrize(
    "entry",
    [
        "bash *",
        "bash scripts/*.sh",
        "bash -c *",
        "/bin/bash -x *",
        "BASH_ENV=* bash scripts/check.sh *",
        "LANG=C bash scripts/check.sh *",
        "bash scripts/check.sh python -c *",
        "env *",
        "ssh host *",
        "docker exec db psql *",
        "python -c *",
        ".venv/bin/python -c *",
        "node -e *",
        "uv run python *",
        "uv run *",
        "uv run --no-sync *",
        "uv run * *",
        "npx *",
        "make *",
        "cargo run *",
        "SCRIPT=* bash run.sh",
        "* *",
        "make test | tee out",
        "make test > out",
    ],
)
def test_an_entry_that_could_run_anything_is_refused(entry: str) -> None:
    """A list that says `bash *` switches the gate off and reads like a list."""
    from halyard.core.reads import run_entry

    with pytest.raises(ValueError):
        run_entry(entry)


@pytest.mark.parametrize(
    "entry",
    [
        "bash scripts/check-work-item-reference.sh --base main",
        "/bin/bash x",
        "sudo make test",
        "make",
        "python -c 'print(1)'",
    ],
)
def test_the_same_written_out_whole_is_that_one_command(entry: str) -> None:
    """No pattern anywhere is somebody deciding about exactly this command."""
    from halyard.core.reads import run_entry

    assert run_entry(entry).exactly == ()


ONE_SCRIPT = "bash scripts/check-work-item-reference.sh --base main"


def test_a_command_written_out_whole_runs_as_written(project: Path) -> None:
    """How an agent runs it, and only that."""
    assert ran(ONE_SCRIPT, project, ONE_SCRIPT)
    assert ran(f"{ONE_SCRIPT} 2>&1 | tail -5", project, ONE_SCRIPT), "a read after it"
    assert ran(f"cd {project} && {ONE_SCRIPT}", project, ONE_SCRIPT)


@pytest.mark.parametrize(
    "command",
    [
        "bash scripts/check-work-item-reference.sh --base other",
        "bash scripts/check-work-item-reference.sh --base main --fix",
        "bash scripts/check-work-item-reference.sh",
        "bash scripts/check-work-item-reference.sh --base mai*",
        "CI=1 bash scripts/check-work-item-reference.sh --base main",
        "BASH_ENV=x.sh bash scripts/check-work-item-reference.sh --base main",
        "bash scripts/check-work-item-reference.sh --base main < README.md",
        "bash -c 'bash scripts/check-work-item-reference.sh --base main'",
        "bash scripts/check-work-item-reference.sh --base main; rm -rf x",
    ],
)
def test_anything_but_that_command_asks(command: str, project: Path) -> None:
    """Not another argument, a setting in front, what it reads, or a shell around it."""
    assert not ran(command, project, ONE_SCRIPT)


def test_a_whole_entry_with_a_setting_takes_that_setting_alone(project: Path) -> None:
    entry = "LANG=C bash scripts/check.sh"
    assert ran("LANG=C bash scripts/check.sh", project, entry)
    assert not ran("LANG=tr_TR bash scripts/check.sh", project, entry)
    assert not ran("bash scripts/check.sh", project, entry)


ANY_BASE = "bash scripts/check-work-item-reference.sh --base *"


def test_a_shell_handed_a_script_takes_a_pattern_in_its_arguments() -> None:
    """What runs is still that one file, as `make test` runs the Makefile's."""
    from halyard.core.reads import run_entry

    kept = run_entry(ANY_BASE)

    assert (kept.exactly, kept.script, kept.open) == (None, True, False)
    assert kept.words == ("bash", "scripts/check-work-item-reference.sh", "--base", "*")


@pytest.mark.parametrize("base", ["main", "HEAD", "origin/main"])
def test_the_script_runs_with_any_base_inside_the_project(base: str, project: Path) -> None:
    assert ran(f"bash scripts/check-work-item-reference.sh --base {base}", project, ANY_BASE)


@pytest.mark.parametrize(
    "command",
    [
        "bash scripts/check-work-item-reference.sh --base main -v",
        "bash scripts/check-work-item-reference.sh --base main --fix",
        "bash scripts/check-work-item-reference.sh --base -v",
        "bash scripts/check-work-item-reference.sh --base ma*",
        "bash scripts/check-work-item-reference.sh --base /etc/passwd",
        "bash scripts/check-work-item-reference.sh --base ../elsewhere",
        "bash scripts/check-work-item-reference.sh",
        "bash scripts/other.sh --base main",
        "BASH_ENV=x.sh bash scripts/check-work-item-reference.sh --base main",
        "bash -c 'bash scripts/check-work-item-reference.sh --base main'",
    ],
)
def test_after_a_script_each_star_is_one_word_and_nothing_more(command: str, project: Path) -> None:
    """No word added, no option where a value goes, nothing the shell would
    expand, nothing outside the project, no other script, no setting in front,
    and no shell around it. A script's arguments are its own language."""
    assert not ran(command, project, ANY_BASE)


@pytest.mark.parametrize(
    "command",
    [
        "git rev-parse HEAD HEAD^{tree}",
        "git log @{u}..HEAD --oneline",
        "git stash show stash@{0}",
        "git rev-parse v1^{} && git status --short",
        'git diff "HEAD^{tree}" -- src',
    ],
)
def test_the_braces_in_a_git_revision_are_not_a_group(command: str, project: Path) -> None:
    """A shell passes them on as they are. Read as grouping, they put 4 of 14
    inspection reads on a card."""
    assert allowed(command, project)


@pytest.mark.parametrize(
    "command",
    [
        "{ ls; }",
        "cat src/{x,y}.py",
        "git show HEAD^{1..3}",
        "git show @{a,b}",
        "git show HEAD^{tree",
        "git show HEAD^{$(id)}",
        "git show HEAD^{tree}; { ls; }",
    ],
)
def test_braces_a_shell_acts_on_still_ask(command: str, project: Path) -> None:
    assert not allowed(command, project)
