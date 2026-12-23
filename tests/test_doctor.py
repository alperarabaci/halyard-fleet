"""What `halyard sessions` prints, and where it gets it from.

One mistake has now appeared twice in this codebase: recovering a directory by
decoding the name of the directory the transcripts sit in. That name is a lossy
encoding — every separator became a dash — so `halyard-fleet` and
`halyard/fleet` encode identically and nothing distinguishes them afterwards.

It was fixed in session lookup and left in this listing, which is the output the
README tells people to copy into `.env`.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from halyard import doctor


def transcript(root: Path, encoded: str, *, name: str, cwd: str, chosen: bool = True) -> Path:
    """A transcript where the recorded cwd disagrees with the directory name."""
    directory = root / encoded
    directory.mkdir(parents=True)
    path = directory / "abc123.jsonl"
    path.write_text(
        json.dumps({"type": "user", "cwd": cwd, "sessionId": "abc123"})
        + "\n"
        + json.dumps(
            {"type": "custom-title", "customTitle": name}
            if chosen
            else {"type": "ai-title", "aiTitle": name}
        )
        + "\n"
    )
    return path


def test_the_listed_directory_comes_from_the_transcript(tmp_path, monkeypatch, capsys) -> None:
    """A dash in a directory name must survive being listed.

    `-Users-me-code-halyard-fleet` is what a session in `.../code/halyard-fleet`
    is filed under. Turning the dashes back into separators produces
    `.../code/halyard/fleet`, which is a directory that does not exist — printed
    beside a name somebody is about to copy into a config file.
    """
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    root = tmp_path / ".claude" / "projects"
    transcript(
        root,
        "-Users-me-code-halyard-fleet",
        name="alpha-engine-driver",
        cwd="/Users/me/code/halyard-fleet",
    )

    assert doctor.sessions() == 0

    printed = capsys.readouterr().out
    assert "/Users/me/code/halyard-fleet" in printed
    assert "halyard/fleet" not in printed


def test_a_long_path_is_printed_whole(tmp_path, monkeypatch, capsys) -> None:
    """It used to be cut to the last 60 characters, mid-directory-name.

    Which produced things like `mmer/Documents/...` — a path that looks like a
    path and is not one, in a listing whose only job is to be copied.
    """
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    deep = "/Users/me/Documents/dev/ai/agent-platform/investment/alpha-engine"
    transcript(
        tmp_path / ".claude" / "projects",
        "-Users-me-Documents-dev-ai-agent-platform-investment-alpha-engine",
        name="alpha-engine-navigator",
        cwd=deep,
    )

    doctor.sessions()

    assert deep in capsys.readouterr().out


def test_a_session_with_no_recorded_directory_says_so(tmp_path, monkeypatch, capsys) -> None:
    """Silence would read as "no directory needed", which is not the case."""
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    transcript(tmp_path / ".claude" / "projects", "-Users-me-code-thing", name="seat", cwd="")

    doctor.sessions()

    assert "not recorded" in capsys.readouterr().out


def test_project_root_is_the_repository_root(tmp_path) -> None:
    """Measured: a session in a subdirectory is gated from the top of its repo."""
    (tmp_path / ".git").mkdir()
    inside = tmp_path / "web" / "src"
    inside.mkdir(parents=True)

    assert doctor.project_root(inside) == tmp_path


def test_without_a_repository_a_directory_stands_alone(tmp_path) -> None:
    """And measured the other way: with no `.git` above it, nothing inherits."""
    inside = tmp_path / "web" / "src"
    inside.mkdir(parents=True)

    assert doctor.project_root(inside) == inside


def test_a_name_claude_invented_is_marked(tmp_path, monkeypatch, capsys) -> None:
    """Only a name a person chose is stable.

    Claude rewrites a generated title as the conversation moves, so a seat
    pointed at one routes correctly the day it is copied and then stops without
    an error — which reads as Halyard losing messages rather than as a name
    having moved underneath it. This listing exists to be copied from, so it
    has to say which names are safe to copy.
    """
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    root = tmp_path / ".claude" / "projects"
    transcript(root, "-a", name="alpha-engine-driver", cwd="/a", chosen=True)
    transcript(root, "-b", name="Run echo hello command", cwd="/b", chosen=False)

    doctor.sessions()

    printed = capsys.readouterr().out
    chosen_line = next(ln for ln in printed.splitlines() if "alpha-engine-driver" in ln)
    invented_line = next(ln for ln in printed.splitlines() if "Run echo hello" in ln)
    assert "auto-titled" not in chosen_line
    assert "auto-titled" in invented_line
    assert "Rename" in printed


def test_no_warning_when_every_name_was_chosen(tmp_path, monkeypatch, capsys) -> None:
    """A warning that is always present is one nobody reads."""
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    transcript(
        tmp_path / ".claude" / "projects",
        "-a",
        name="alpha-engine-driver",
        cwd="/a",
        chosen=True,
    )

    doctor.sessions()

    assert "auto-titled" not in capsys.readouterr().out


# --- reading Antigravity's hooks file -----------------------------------------

ANTIGRAVITY_FILE = {
    "halyard": {
        "PreToolUse": [{"matcher": "run_command", "hooks": [{"command": "/b/hook.sh"}]}],
        "Stop": [{"command": "/b/relay.py"}],
    }
}


def antigravity_file(tmp_path: Path, config: dict) -> Path:
    path = tmp_path / "hooks.json"
    path.write_text(json.dumps(config))
    return path


def test_antigravitys_own_shape_is_read(tmp_path: Path) -> None:
    """Both shapes at once, which is the part worth asserting.

    `PreToolUse` is wrapped in a `matcher`/`hooks` group and `Stop` is a flat
    handler. A parser that assumes either one finds half the file, and finding
    none of it reports an ungated project — whose obvious remedy is to go and
    wire a second gate on top of the one already there.
    """
    path = antigravity_file(tmp_path, ANTIGRAVITY_FILE)

    found = doctor._hook_commands(path, tmp_path, "antigravity")

    assert sorted(found) == [("PreToolUse", "/b/hook.sh"), ("Stop", "/b/relay.py")]


def test_a_disabled_hook_is_reported(tmp_path: Path) -> None:
    """`"enabled": false` runs nothing while the file still reads as wired:
    the events are there, the commands are there, the paths are right."""
    path = antigravity_file(
        tmp_path, {"halyard": {**ANTIGRAVITY_FILE["halyard"], "enabled": False}}
    )

    assert doctor._disabled_hooks(path) == ["halyard"]


def test_an_enabled_hook_is_not_reported(tmp_path: Path) -> None:
    """Absent means enabled — the default is `true`, so a file that never
    mentions it must not be read as switched off."""
    assert doctor._disabled_hooks(antigravity_file(tmp_path, ANTIGRAVITY_FILE)) == []


def test_another_tools_hooks_are_read_too(tmp_path: Path) -> None:
    """Every name in the file gates the project, not just this install's."""
    path = antigravity_file(
        tmp_path,
        {**ANTIGRAVITY_FILE, "safety": {"PreToolUse": [{"hooks": [{"command": "/o/check.sh"}]}]}},
    )

    assert ("PreToolUse", "/o/check.sh") in doctor._hook_commands(path, tmp_path, "antigravity")


# --- a CLI that is present and cannot sign in ---------------------------------


def _claude_check(
    monkeypatch,
    *,
    found: str | None,
    signed: bool | None,
    token: str | None = "sk-ant-oat-configured",
    method: str | None = None,
    api_key: str | None = None,
):
    """The Claude Code spec's own availability check, with the answers forced.

    A token is supplied by default so most cases describe the arrangement this
    is meant to be run in — a control plane with a credential of its own, rather
    than one riding on a login somebody made at a keyboard.
    """
    from halyard.agents import registry

    monkeypatch.setattr("halyard.agents.claude_code.runner.find_claude_binary", lambda *_a: found)
    monkeypatch.setattr("halyard.agents.claude_code.runner.signed_in", lambda *_a: signed)
    monkeypatch.setattr("halyard.agents.claude_code.runner.auth_method", lambda *_a: method)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    if api_key:
        monkeypatch.setenv("ANTHROPIC_API_KEY", api_key)
    return registry.get("claude-code").check_available(claude_oauth_token=token)


def test_a_cli_that_cannot_sign_in_is_a_failure(monkeypatch) -> None:
    """The gap that let a Mac mini look healthy and deliver nothing.

    The binary was there and `doctor` reported it, while every message failed
    with the CLI's own "Not logged in · Please run /login" — a line that was
    being written to stdout and thrown away. Present is not the same as usable.

    No token, said explicitly: with one configured the desktop login is not the
    credential these turns use, and this stops being a failure. See below.
    """
    found = _claude_check(monkeypatch, found="/bin/claude", signed=False, token=None)

    assert any(level == "fail" and "not signed in" in said for level, said in found)
    assert any("auth login" in said for _, said in found), "say the command, not just the problem"


def test_a_configured_token_makes_the_desktop_login_beside_the_point(monkeypatch) -> None:
    """`auth status` reports on the desktop login and asks without the token,
    so with one configured it answers about a credential these turns never use.

    Measured on a Mac mini that was delivering perfectly well — the commit
    message it had just written proved the CLI ran — while `make doctor` failed
    on two seats for not being signed in. A red light that is wrong twice is a
    red light nobody looks at.
    """
    found = _claude_check(monkeypatch, found="/bin/claude", signed=False, token="glpat-x")

    assert "fail" not in [level for level, _ in found]
    assert any("long-lived token" in said for _, said in found)
    assert any("does not need" in said or "do not need" in said for _, said in found)


def test_the_command_it_prints_can_be_pasted(monkeypatch) -> None:
    """The path is almost always `~/Library/Application Support/...`.

    An instruction with an unquoted space in it is not an instruction — and
    this is the path people need, because `claude` is frequently absent from
    PATH on a machine that has it: the binary lives inside the desktop app's
    bundle, which is how Halyard finds it and why the shell does not.
    """
    found = _claude_check(
        monkeypatch,
        found="/Users/x/Library/Application Support/Claude/claude",
        signed=False,
        token=None,
    )

    assert any(
        '"/Users/x/Library/Application Support/Claude/claude" auth login' in said
        for _, said in found
    )


def test_a_signed_in_cli_says_nothing_extra(monkeypatch) -> None:
    """A clean check should be one line, not a paragraph about what is fine."""
    found = _claude_check(monkeypatch, found="/bin/claude", signed=True)

    assert [level for level, _ in found] == ["ok", "ok"]


def test_not_being_able_to_tell_is_not_a_failure(monkeypatch) -> None:
    """`None` means the question could not be asked — an old CLI without the
    subcommand, a timeout. Reporting that as a failure would send somebody to
    re-authenticate something that was never signed out."""
    found = _claude_check(monkeypatch, found="/bin/claude", signed=None)

    assert [level for level, _ in found] == ["ok", "ok", "warn"]


# --- a hooks file that will follow the repository elsewhere -------------------


def _repo_with_hooks(tmp_path: Path, *, committed: bool, ignored: bool) -> Path:
    """A real git repository, because the question is git's to answer."""
    import subprocess

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, capture_output=True, check=False)

    git("init")
    (tmp_path / ".codex").mkdir()
    hooks = tmp_path / ".codex" / "hooks.json"
    hooks.write_text('{"hooks": {}}')
    if ignored:
        (tmp_path / ".gitignore").write_text(".codex/hooks.json\n")
    if committed:
        git("add", "-f", ".codex/hooks.json")
        git("-c", "user.email=a@b", "-c", "user.name=c", "commit", "-m", "x")
    return hooks


def test_a_committed_hooks_file_is_reported(tmp_path: Path) -> None:
    """It holds absolute paths, so committing it sends one machine's home
    directory to every other checkout — which is how a project ended up with
    two PreToolUse groups on one matcher, half of them pointing nowhere."""
    hooks = _repo_with_hooks(tmp_path, committed=True, ignored=False)

    assert doctor._travels_between_machines(hooks) == "committed"


def test_an_unignored_hooks_file_is_reported_before_it_is_committed(tmp_path: Path) -> None:
    """The next `git add -A` is all it takes, and by then it is on the other
    machine."""
    hooks = _repo_with_hooks(tmp_path, committed=False, ignored=False)

    assert doctor._travels_between_machines(hooks) == "not ignored"


def test_an_ignored_hooks_file_says_nothing(tmp_path: Path) -> None:
    """The cause is fixed; there is nothing to warn about."""
    hooks = _repo_with_hooks(tmp_path, committed=False, ignored=True)

    assert doctor._travels_between_machines(hooks) is None


def test_a_file_outside_a_repository_cannot_travel_this_way(tmp_path: Path) -> None:
    """No repository, no journey. Warning here would be noise on every machine
    that keeps its projects outside git."""
    loose = tmp_path / "hooks.json"
    loose.write_text('{"hooks": {}}')

    assert doctor._travels_between_machines(loose) is None


# --- the credential these turns actually run on ------------------------------
#
# Measured twice, four days apart: remote work stopped with "OAuth session
# expired and could not be refreshed" until somebody signed in at the desk. A
# control plane whose whole purpose is to work while nobody is at the desk
# cannot depend on a login that only a person at the desk can renew.


def test_running_on_the_desktop_login_is_a_warning(monkeypatch) -> None:
    """It works until it does not, and the failure lands while you are away."""
    found = _claude_check(monkeypatch, found="/bin/claude", signed=True, token=None)

    levels = [level for level, _ in found]
    assert "warn" in levels
    said = " ".join(text for _, text in found)
    assert "expires" in said
    # The way out, spelled out where it is needed rather than in a document.
    assert "setup-token" in said
    assert "HALYARD_CLAUDE_OAUTH_TOKEN" in said


def test_it_names_what_the_cli_is_falling_back_to(monkeypatch) -> None:
    """Which credential, not just that there is a problem — the two failures
    look identical from outside and are fixed differently."""
    found = _claude_check(
        monkeypatch, found="/bin/claude", signed=True, token=None, method="claudeai"
    )

    assert any("authMethod=claudeai" in text for _, text in found)


def test_an_api_key_silently_outranks_the_token(monkeypatch) -> None:
    """ANTHROPIC_API_KEY ranks above the token *and* bills the API rather than
    the subscription, so an inherited one changes both which credential is used
    and who pays. Nothing else would say so."""
    found = _claude_check(
        monkeypatch, found="/bin/claude", signed=True, token="sk-ant-oat-x", api_key="sk-ant-api-y"
    )

    warning = [text for level, text in found if level == "warn"]
    assert warning and "outranks" in warning[0]
    assert "bills" in warning[0]


# --- the service's own log, which launchd holds and Halyard cannot rotate ----


def test_the_service_log_is_named_even_when_it_is_small(tmp_path: Path) -> None:
    """Silence would leave a file growing all year that nothing ever names."""
    log = tmp_path / "halyard-service.log"
    log.write_bytes(b"x" * 1000)

    lines, problems = doctor.check_service_log(log)

    assert problems == 0
    assert any(str(log) in line for line in lines)


def test_a_large_service_log_says_how_to_empty_it(tmp_path: Path) -> None:
    """Truncating in place is the safe move: launchd holds the file open, so
    renaming it leaves the service writing where nobody can find it."""
    log = tmp_path / "halyard-service.log"
    log.write_bytes(b"x" * (doctor.SERVICE_LOG_WARN_BYTES + 1))

    lines, problems = doctor.check_service_log(log)

    assert problems == 1
    printed = "\n".join(lines)
    assert f": > {log}" in printed
    assert "cannot rotate" in printed


def test_a_growing_service_log_is_mentioned_before_it_is_a_problem(tmp_path: Path) -> None:
    log = tmp_path / "halyard-service.log"
    log.write_bytes(b"x" * (doctor.SERVICE_LOG_NOTE_BYTES + 1))

    lines, problems = doctor.check_service_log(log)

    # Worth saying, not worth failing over.
    assert problems == 0
    assert any(": >" in line for line in lines)


def test_no_service_log_still_says_where_it_would_be(tmp_path: Path) -> None:
    """Not installed as a service is not a problem — but that path is where the
    `git pull` and `uv sync` output goes, and nothing else says so."""
    missing = tmp_path / "not-there.log"

    lines, problems = doctor.check_service_log(missing)

    assert problems == 0
    assert any(str(missing) in line for line in lines)


def test_a_project_whose_seats_have_no_path_is_a_warning() -> None:
    """Everything else keeps working without one, which is how a `path:` deleted
    by accident went unnoticed: only the repository's commands failed, from the
    phone."""
    from halyard.core.seats import Seat

    nav = Seat(label="nav", runtime="claude-code", project="alpha-engine")

    [warning] = doctor._without_a_path({"alpha-engine": None, "beta": Path("/code/b")}, [nav])

    assert "alpha-engine has no `path:`" in warning
    # Described before anybody decided where its code lives, and no seat in it
    # yet: nothing asks it for a path.
    assert doctor._without_a_path({"gamma": None}, [nav]) == []


def test_a_name_from_before_a_rename_is_a_warning_that_says_what_to_rename() -> None:
    """`checks:` became `inspections:` on 2026-09-23, and `handoffs:` became
    `transitions:` the day after. They still work, so doctor only says what to
    rename — never a problem that fails the check."""
    from halyard.core.config_file import projects_from_yaml

    [project] = projects_from_yaml(
        "projects:\n  alpha-engine:\n    checks:\n      proof: NOTES/proof.md\n"
        "    handoffs:\n      close: {checks: [proof]}\n"
    )

    lines = doctor._older_spellings([project])

    assert lines == [
        f"{doctor.WARN}alpha-engine — the project: `checks:` is now `inspections:`; "
        "the old name still works",
        f"{doctor.WARN}alpha-engine — the project: `handoffs:` is now `transitions:`; "
        "the old name still works",
        f"{doctor.WARN}alpha-engine — transition 'close': `checks:` is now `inspect:`; "
        "the old name still works",
    ]
    assert doctor._older_spellings(projects_from_yaml("projects:\n  a:\n    path: /x\n")) == []


def test_validate_is_said_as_the_commit_option_it_is_read_as() -> None:
    from halyard.core.config_file import projects_from_yaml

    [project] = projects_from_yaml(
        "projects:\n  alpha-engine:\n    commands: {test-fast: make test-fast}\n"
        "    validate: test-fast\n"
    )

    assert doctor._older_spellings([project]) == [
        f"{doctor.WARN}alpha-engine — the project: `validate: test-fast` is now "
        "`commit_options: review: commands: [test-fast]`; the old name still works"
    ]


def test_an_effort_the_runtime_does_not_take_is_named_where_it_was_written() -> None:
    """Such an inspection still runs, at the model's own effort, and says so in
    a log nobody reads. The doctor is where somebody looks."""
    from halyard.core.config_file import projects_from_yaml

    [project] = projects_from_yaml(
        "projects:\n  alpha-engine:\n    inspections:\n"
        "      proof: NOTES/proof.md\n"
        "      bounded-context: {file: NOTES/bc.md, model: opus, effort: hihg}\n"
    )

    lines = doctor._one_shot_efforts(one_shot_settings(inspection_effort="Max"), [project])

    [warning] = lines
    assert "alpha-engine's inspection bounded-context asks for effort 'hihg'" in warning
    assert "max" in warning


def one_shot_settings(**chosen):
    """What the checks of Halyard's own turns read, with nothing chosen unless said."""
    from types import SimpleNamespace

    unset = dict.fromkeys(
        (
            "default_model",
            "default_effort",
            "commit_model",
            "commit_effort",
            "compaction_model",
            "compaction_effort",
            "inspection_model",
            "inspection_effort",
            "claude_models",
            "claude_binary",
            "claude_default_model",
            "claude_oauth_token",
        )
    )
    return SimpleNamespace(**{**unset, "db_path": Path("halyard.db"), **chosen})


def test_an_effort_for_a_model_another_runtime_claims_is_left_to_that_runtime() -> None:
    """`ultra` is not Claude Code's word, and it is Codex's: a GPT model runs
    there, and is checked there."""
    lines = doctor._one_shot_efforts(
        one_shot_settings(default_model="gpt-5.6-terra", default_effort="ultra"), []
    )

    assert lines == []


def codex_knows(monkeypatch, models: dict[str, tuple[str, ...]] | None, binary="/bin/codex"):
    """What `codex debug models --bundled` would say here, without running it."""
    import halyard.agents.codex as codex

    monkeypatch.setattr(codex, "find_codex_binary", lambda *_: binary)
    monkeypatch.setattr(codex, "read_catalog", lambda *_: models)


def test_a_gpt_model_the_codex_cli_here_cannot_run_fails_the_check(monkeypatch) -> None:
    """A turn on it would fail at once, every time, from the phone."""
    codex_knows(monkeypatch, {"gpt-6-sol": ("high",), "gpt-5.6-terra": ("high",)})

    lines, failed = doctor._one_shot_models(
        one_shot_settings(default_model="gpt-6.1-sol", inspection_model="gpt-5.6-terra"), []
    )

    assert failed == 1
    assert "HALYARD_DEFAULT_MODEL: the codex CLI here cannot run gpt-6.1-sol" in lines[0]
    assert "gpt-6-sol" in lines[1], "and says which it can"


def test_a_gpt_model_with_an_effort_it_does_not_take_is_warned(monkeypatch) -> None:
    from halyard.core.config_file import projects_from_yaml

    codex_knows(monkeypatch, {"gpt-6-sol": ("low", "high")})
    [project] = projects_from_yaml(
        "projects:\n  alpha-engine:\n    inspections:\n"
        "      thin-bff: {file: NOTES/t.md, model: gpt-6-sol, effort: max}\n"
    )

    lines, failed = doctor._one_shot_models(one_shot_settings(), [project])

    assert failed == 0
    [warning] = lines
    assert "alpha-engine's inspection thin-bff: gpt-6-sol takes effort low, high" in warning


def test_a_gpt_model_with_no_codex_cli_here_fails_the_check(monkeypatch) -> None:
    codex_knows(monkeypatch, None, binary=None)

    lines, failed = doctor._one_shot_models(one_shot_settings(compaction_model="gpt-6-sol"), [])

    assert failed == 1
    assert "codex CLI is not on this machine" in lines[0]


def test_models_the_default_runtime_runs_are_not_its_to_check(monkeypatch) -> None:
    codex_knows(monkeypatch, {})

    assert doctor._one_shot_models(one_shot_settings(default_model="haiku"), []) == ([], 0)


def test_a_default_effort_the_runtime_does_not_take_is_named_too() -> None:
    """The commit message and the compaction record run on it."""
    lines = doctor._one_shot_efforts(one_shot_settings(default_effort="ultra"), [])

    [warning] = lines
    assert "HALYARD_DEFAULT_EFFORT asks for effort 'ultra'" in warning


def test_commit_and_compaction_models_are_checked_at_their_own_efforts(monkeypatch):
    codex_knows(monkeypatch, {"gpt-6-luna": ("low", "medium", "high")})
    settings = one_shot_settings(
        default_model="gpt-5.6-terra",
        default_effort="high",
        commit_model="gpt-6-luna",
        commit_effort="low",
        compaction_model="gpt-6-luna",
        compaction_effort="ultra",
    )
    lines, failed = doctor._one_shot_models(settings, [])
    assert failed == 1  # The unrelated default is absent from this catalog.
    assert not any("HALYARD_COMMIT_MODEL" in line for line in lines)
    assert any("HALYARD_COMPACTION_MODEL: gpt-6-luna takes effort" in line for line in lines)


def test_commit_effort_only_is_checked_against_the_inherited_model(monkeypatch):
    codex_knows(monkeypatch, {"gpt-6-luna": ("low", "medium")})
    lines, failed = doctor._one_shot_models(
        one_shot_settings(
            default_model="gpt-6-luna",
            default_effort="medium",
            commit_effort="ultra",
        ),
        [],
    )
    assert failed == 0
    assert any("HALYARD_COMMIT_MODEL: gpt-6-luna takes effort" in line for line in lines)


def test_a_projects_runs_are_named_and_what_was_refused_is_said() -> None:
    """A list nobody switched on is a list somebody believes is working."""
    from types import SimpleNamespace

    from halyard.core.config_file import projects_from_yaml

    [project] = projects_from_yaml(
        "projects:\n  a:\n    path: /x\n    runs:\n      - make test-fast\n      - bash *\n"
    )

    on = doctor._runs(SimpleNamespace(allow_risk_at_or_below="low"), [project])
    off = doctor._runs(SimpleNamespace(allow_risk_at_or_below=None), [project])

    assert on[0].startswith(doctor.WARN) and "bash *" in on[0]
    assert on[1] == f"{doctor.OK}a runs without asking: make test-fast"
    assert off[1].startswith(doctor.WARN) and "still ask" in off[1]


def test_what_halyard_rules_keeps_is_named_beside_the_file(tmp_path) -> None:
    from types import SimpleNamespace

    from halyard.core import trusted_runs
    from halyard.core.config_file import projects_from_yaml

    database = tmp_path / "halyard.db"
    trusted_runs.add(database, "a", "uv run pytest *", by="test")
    [project] = projects_from_yaml("projects:\n  a:\n    path: /x\n    runs: [make test-fast]\n")

    [line] = doctor._runs(
        SimpleNamespace(allow_risk_at_or_below="low", db_path=database), [project]
    )

    assert (
        line == f"{doctor.OK}a runs without asking: make test-fast, uv run pytest * (halyard rules)"
    )


def test_telegram_values_left_as_an_example_wrote_them_are_failures() -> None:
    """Left in, Halyard starts and nothing reaches a phone — measured with the
    first sample, whose block was taken as it came."""
    from types import SimpleNamespace

    from halyard.doctor import example_values

    settings = SimpleNamespace(
        telegram_bot_token="123456:replace-me",
        telegram_chat_id="-1001234567890",
        telegram_authorized_user_ids=frozenset({"11111111"}),
    )
    seats = [SimpleNamespace(label="dev", chat="-1001234567890:7")]
    real = SimpleNamespace(
        telegram_bot_token="7012345:AAH-real",
        telegram_chat_id="-1009876543210",
        telegram_authorized_user_ids=frozenset({"42"}),
    )

    said = example_values(settings, seats)

    assert len(said) == 4
    assert any(line.startswith("TELEGRAM_BOT_TOKEN") for line in said)
    assert any("agent dev's chat" in line for line in said)
    assert example_values(real, [SimpleNamespace(label="dev", chat="-1009876543210")]) == []


def _forge_settings(**tokens: str):
    from halyard.config import Settings

    return Settings(_env_file=None, HALYARD_CHANNEL="stub_deny", **tokens)


def _on(host: str):
    """Every project's remote, as `origin_of` would read it."""
    from halyard.tasks import Origin

    return lambda path: Origin(host=host, path="team/thing")


def test_the_old_forge_token_is_a_warning_that_says_what_to_rename() -> None:
    """As a renamed key in `halyard.yaml` is: it still works, so this only
    says what to rename."""
    lines = doctor._forge_tokens(_forge_settings(HALYARD_FORGE_TOKEN="glpat-old"), [])

    assert lines == [
        f"{doctor.WARN}HALYARD_FORGE_TOKEN is now HALYARD_GITLAB_TOKEN, and is still read "
        "as GitLab's; the old name still works"
    ]
    both = doctor._forge_tokens(
        _forge_settings(HALYARD_FORGE_TOKEN="glpat-old", HALYARD_GITLAB_TOKEN="glpat-new"), []
    )
    assert both == [
        f"{doctor.WARN}HALYARD_FORGE_TOKEN is now HALYARD_GITLAB_TOKEN, which is set, so "
        "the old one is not used and can go"
    ]


def test_a_project_that_asks_for_labels_is_told_the_token_its_forge_needs() -> None:
    from halyard.core.config_file import projects_from_yaml

    [writes, reads, both] = projects_from_yaml(
        "projects:\n"
        "  alpha-engine:\n    path: /x\n    labels:\n      who_worked: true\n"
        "  halyard:\n    path: /y\n    labels:\n      groups:\n        level: [level:1]\n"
        "  fleet:\n    path: /z\n    labels:\n      who_worked: true\n"
        "      groups:\n        level: [level:1]\n"
    )
    settings = _forge_settings(HALYARD_GITLAB_TOKEN="glpat-x")

    lines = doctor._forge_tokens(settings, [writes, reads, both], origin_of=_on("github.com"))

    assert lines == [
        f"{doctor.WARN}alpha-engine is on GitHub (github.com), and HALYARD_GITHUB_TOKEN is not "
        "set, so labels: who_worked writes nothing",
        f"{doctor.WARN}halyard is on GitHub (github.com), and HALYARD_GITHUB_TOKEN is not "
        "set, so labels: groups reads nothing from its tasks",
        f"{doctor.WARN}fleet is on GitHub (github.com), and HALYARD_GITHUB_TOKEN is not "
        "set, so labels: who_worked writes nothing and labels: groups reads nothing from its "
        "tasks",
    ]
    assert doctor._forge_tokens(settings, [writes], origin_of=_on("gitlab.com")) == []


def test_a_project_that_asks_for_no_labels_is_not_told_about_tokens() -> None:
    """A GitHub project with no `labels:` block and no token: `/label` says
    which token is missing if somebody uses it, and doctor says nothing — or
    every project on github.com would warn on every run."""
    from halyard.core.config_file import projects_from_yaml

    [plain] = projects_from_yaml("projects:\n  alpha-engine:\n    path: /x\n")

    assert doctor._forge_tokens(_forge_settings(), [plain], origin_of=_on("github.com")) == []


def test_a_project_whose_remote_names_no_forge_is_left_alone() -> None:
    """Unless it says `forge:` — then its token is the one asked for."""
    from halyard.core.config_file import projects_from_yaml

    [unknown, declared] = projects_from_yaml(
        "projects:\n"
        "  a:\n    path: /x\n    labels:\n      who_worked: true\n"
        "  b:\n    path: /y\n    forge: github\n    labels:\n      who_worked: true\n"
    )

    lines = doctor._forge_tokens(
        _forge_settings(), [unknown, declared], origin_of=_on("git.example.com")
    )

    assert lines == [
        f"{doctor.WARN}b is on GitHub (git.example.com), and HALYARD_GITHUB_TOKEN is not set, "
        "so labels: who_worked writes nothing"
    ]


def test_a_setting_that_was_ignored_is_a_warning_in_doctor() -> None:
    """A warning, not a problem: what runs is the stricter gate."""
    from halyard.config import Settings

    medium = Settings(
        _env_file=None, HALYARD_CHANNEL="stub_deny", HALYARD_ALLOW_RISK_AT_OR_BELOW="medium"
    )
    low = Settings(
        _env_file=None, HALYARD_CHANNEL="stub_deny", HALYARD_ALLOW_RISK_AT_OR_BELOW="low"
    )

    [line] = doctor._ignored(medium)
    assert line.startswith(f"{doctor.WARN}HALYARD_ALLOW_RISK_AT_OR_BELOW is 'medium'")
    assert doctor._ignored(low) == []


def test_a_log_level_that_was_ignored_is_a_warning_in_doctor() -> None:
    from halyard.config import Settings

    typo = Settings(_env_file=None, HALYARD_CHANNEL="stub_deny", HALYARD_LOG_LEVEL="DEBUGG")

    [line] = doctor._ignored(typo)
    assert line.startswith(f"{doctor.WARN}HALYARD_LOG_LEVEL is 'DEBUGG', which is not a level")


def test_a_gemini_model_for_halyard_s_own_turns_is_a_failure_in_doctor() -> None:
    """Refused when Halyard starts, so doctor says it as a fault to fix: the
    turns it names will not run."""
    from halyard.core.config_file import projects_from_yaml

    [project] = projects_from_yaml(
        "projects:\n  alpha-engine:\n    inspections:\n"
        "      proof: {file: NOTES/p.md, model: gemini-3-pro}\n"
    )

    lines = doctor._refused(one_shot_settings(commit_model="gemini-3-flash"), [project])

    assert len(lines) == 2
    assert all(line.startswith(doctor.FAIL) for line in lines)
    assert "HALYARD_COMMIT_MODEL: gemini-3-flash runs on Antigravity" in lines[0]
    assert "alpha-engine's inspection proof: gemini-3-pro runs on Antigravity" in lines[1]


def test_models_on_other_runtimes_are_nothing_to_doctor() -> None:
    assert doctor._refused(one_shot_settings(commit_model="haiku"), []) == []


# --- a runtime whose approvals stay in its own prompts ------------------------


def gated_check(tmp_path: Path, config: dict | None):
    """`doctor`'s look at an Antigravity agent's project, with this hooks file."""
    from halyard.core.events import Role
    from halyard.core.seats import Seat

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    if config is not None:
        (tmp_path / ".agents").mkdir()
        (tmp_path / ".agents" / "hooks.json").write_text(json.dumps(config))
    seat = Seat("gdrv", "antigravity", "a-conversation", None, Role.DRIVER)
    return doctor._check_gated_project("gdrv", None, seat, str(tmp_path))


def test_antigravity_without_a_gate_is_how_it_should_be(tmp_path: Path) -> None:
    relay = str(doctor.BRIDGE_DIR / "relay.py")

    lines, problems = gated_check(tmp_path, {"halyard": {"Stop": [{"command": relay}]}})

    assert problems == 0
    assert any("approvals stay in Antigravity's own prompts" in line for line in lines)
    assert not any("no PreToolUse hook" in line for line in lines)


def test_a_gate_an_older_release_put_on_antigravity_is_a_warning(tmp_path: Path) -> None:
    hook = str(doctor.BRIDGE_DIR / "hook.sh")
    relay = str(doctor.BRIDGE_DIR / "relay.py")
    config = {
        "halyard": {
            "PreToolUse": [{"matcher": "run_command", "hooks": [{"command": hook}]}],
            "Stop": [{"command": relay}],
        }
    }

    lines, problems = gated_check(tmp_path, config)

    assert problems == 0
    assert any("`halyard wire` takes it off" in line for line in lines)


def test_antigravity_with_no_hooks_file_is_missing_its_replies(tmp_path: Path) -> None:
    lines, problems = gated_check(tmp_path, None)

    assert problems == 1
    assert any("its replies will not reach the channel" in line for line in lines)


def test_doctor_reports_antigravity_sidecar_states_and_heartbeat(
    tmp_path: Path, monkeypatch
) -> None:
    from halyard.agents.antigravity import sidecar
    from halyard.agents.base import SessionRef
    from halyard.core.events import Role
    from halyard.core.seats import Seat

    monkeypatch.setattr(
        "halyard.agents.antigravity.find_antigravity_binary",
        lambda *a: "/Applications/Antigravity.app/Contents/Resources/bin/language_server",
    )
    monkeypatch.setattr(
        "halyard.agents.antigravity.find_session",
        lambda name: SessionRef(session_id="conv-1", name=name, cwd=None),
    )
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".agents").mkdir()
    (tmp_path / ".agents" / "hooks.json").write_text(
        json.dumps({"halyard": {"Stop": [{"command": str(doctor.BRIDGE_DIR / "relay.py")}]}})
    )
    seat = Seat("gdrv", "antigravity", "a-conversation", "-1001", Role.DRIVER)

    # 1. No sidecar.json and sidecar disconnected in /health.
    lines, problems = doctor._check_seat(
        seat, tmp_path, health={"outbox_connected": {"antigravity": False}}
    )
    assert problems == 0
    assert any("sidecar is not connected" in line for line in lines)
    assert any("no sidecar at" in line for line in lines)
    assert any("halyard wire" in line for line in lines)

    # 2. sidecar.json installed, but not yet enabled in config.json.
    sidecar.install(doctor.BRIDGE_DIR)
    lines, problems = doctor._check_seat(
        seat, tmp_path, health={"outbox_connected": {"antigravity": False}}
    )
    assert problems == 0
    assert any("is not enabled in" in line for line in lines)
    assert any('"enabled": true' in line for line in lines)
    assert not sidecar.user_config_path().exists()

    # 3. User enables sidecar in config.json and sidecar connects to Halyard.
    cfg = sidecar.user_config_path()
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps({"sidecars": {"halyard": {"enabled": True}}}), encoding="utf-8")
    lines, problems = doctor._check_seat(
        seat, tmp_path, health={"outbox_connected": {"antigravity": True}}
    )
    assert problems == 0
    assert any("Halyard sidecar is connected" in line for line in lines)
    assert any("sidecar installed and enabled" in line for line in lines)


def test_upkeep_gemini_model_is_a_failure_in_doctor() -> None:
    from halyard.upkeep import Job

    lines = doctor._refused(
        one_shot_settings(),
        [],
        upkeep_jobs=[Job(name="runs-advice", model="gemini-3-pro")],
    )

    assert len(lines) == 1
    assert lines[0].startswith(doctor.FAIL)
    assert "upkeep runs-advice: gemini-3-pro runs on Antigravity" in lines[0]


def test_a_hook_added_since_a_project_was_wired_is_said(tmp_path: Path) -> None:
    from halyard.core.events import Role
    from halyard.core.seats import Seat

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".claude").mkdir()
    hooks = {
        event: [{"hooks": [{"type": "command", "command": str(doctor.BRIDGE_DIR / script)}]}]
        for event, script in (("PreToolUse", "hook.sh"), ("Stop", "relay.py"))
    }
    (tmp_path / ".claude" / "settings.local.json").write_text(json.dumps({"hooks": hooks}))
    seat = Seat("drv", "claude-code", "a-session", None, Role.DRIVER)

    lines, problems = doctor._check_gated_project("drv", None, seat, str(tmp_path))

    assert problems == 0
    assert any("no PermissionDenied hook — `halyard wire` adds it" in line for line in lines)
