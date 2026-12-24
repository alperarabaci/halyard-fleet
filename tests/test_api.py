"""Tests for the HTTP surface."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from asgi_lifespan import LifespanManager

from halyard.config import ChannelKind, Settings
from halyard.core.approvals import Decision

SECRET = "hunter2SuperSecretValue"

BODY = {
    "session_id": "session-1",
    "tool": "Bash",
    "command": "git status --short",
    "tool_use_id": "toolu_1",
    "cwd": "/repo",
}


def make_settings(tmp_path: Path, channel: ChannelKind) -> Settings:
    return Settings(
        HALYARD_CHANNEL=channel.value,
        HALYARD_DB_PATH=str(tmp_path / "halyard.db"),
        HALYARD_AUDIT_LOG=str(tmp_path / "audit.jsonl"),
        CLAUDE_PROJECT_NAME="alpha-engine",
        _env_file=None,
    )


async def client_for(app):
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://control-plane")


async def test_configured_claude_binary_reaches_the_runtime_runner(tmp_path: Path) -> None:
    from halyard.api.app import create_app

    binary = tmp_path / "claude"
    binary.touch()
    settings = make_settings(tmp_path, ChannelKind.STUB_ALLOW).model_copy(
        update={"claude_binary": str(binary)}
    )

    app = create_app(settings)

    assert app.state.runner._binary == str(binary)


def test_halyard_s_own_turns_take_the_default_model_from_halyard_yaml(tmp_path: Path) -> None:
    """The commit message and the compaction record: sonnet until
    `HALYARD_DEFAULT_MODEL` says otherwise, and `HALYARD_COMPACTION_MODEL`
    still names the record's alone."""
    from halyard.api.app import _commit_model, _compaction_model, _default_model
    from halyard.core.config_file import ModelChoice

    unset = make_settings(tmp_path, ChannelKind.STUB_ALLOW)
    chosen = Settings(
        HALYARD_CHANNEL=ChannelKind.STUB_ALLOW.value,
        HALYARD_DB_PATH=str(tmp_path / "halyard.db"),
        HALYARD_AUDIT_LOG=str(tmp_path / "audit.jsonl"),
        CLAUDE_PROJECT_NAME="alpha-engine",
        HALYARD_DEFAULT_MODEL="haiku",
        HALYARD_DEFAULT_EFFORT="Low",
        _env_file=None,
    )
    own = chosen.model_copy(update={"compaction_model": "opus"})

    assert (_default_model(unset), _compaction_model(unset)) == (ModelChoice(), ModelChoice())
    assert _default_model(chosen) == ModelChoice("haiku", "low")
    assert _compaction_model(chosen) == ModelChoice("haiku", "low")
    assert _compaction_model(own) == ModelChoice("opus", "low")
    assert _commit_model(unset) == ModelChoice()
    assert _commit_model(chosen) == ModelChoice("haiku", "low")


def test_commit_and_compaction_choices_can_override_each_default_independently(tmp_path):
    from halyard.api.app import _commit_model, _compaction_model, _default_model
    from halyard.core.config_file import ModelChoice

    settings = make_settings(tmp_path, ChannelKind.STUB_ALLOW).model_copy(
        update={
            "default_model": "gpt-5.6-terra",
            "default_effort": "high",
            "commit_model": " gpt-6-luna ",
            "commit_effort": " Low ",
            "compaction_model": "gpt-6-luna",
            "compaction_effort": "Medium",
        }
    )
    assert _commit_model(settings) == ModelChoice("gpt-6-luna", "low")
    assert _compaction_model(settings) == ModelChoice("gpt-6-luna", "medium")
    assert _default_model(settings) == ModelChoice("gpt-5.6-terra", "high")
    assert _commit_model(settings.model_copy(update={"commit_model": None})) == ModelChoice(
        "gpt-5.6-terra", "low"
    )
    assert _commit_model(settings.model_copy(update={"commit_effort": None})) == ModelChoice(
        "gpt-6-luna", "high"
    )
    assert _compaction_model(settings.model_copy(update={"compaction_model": None})) == ModelChoice(
        "gpt-5.6-terra", "medium"
    )


@pytest.fixture
async def allowing(tmp_path: Path):
    from halyard.api.app import create_app

    app = create_app(make_settings(tmp_path, ChannelKind.STUB_ALLOW))
    async with LifespanManager(app), await client_for(app) as client:
        yield client, app


@pytest.fixture
async def denying(tmp_path: Path):
    from halyard.api.app import create_app

    app = create_app(make_settings(tmp_path, ChannelKind.STUB_DENY))
    async with LifespanManager(app), await client_for(app) as client:
        yield client, app


# --- deciding ---------------------------------------------------------------


async def test_an_approved_call_answers_allow(allowing) -> None:
    client, _ = allowing
    response = await client.post("/v1/approvals", json=BODY)

    assert response.status_code == 200
    body = response.json()
    assert body["decision"] == Decision.ALLOW.value
    assert body["risk"] == "low"
    assert body["request_id"].startswith("req_")


async def test_a_refused_call_answers_deny(denying) -> None:
    client, _ = denying
    response = await client.post("/v1/approvals", json={**BODY, "command": "rm -rf /var/lib/alpha"})

    body = response.json()
    assert body["decision"] == Decision.DENY.value
    assert body["risk"] == "high"
    # The reason goes to Claude Code verbatim, so it has to say something.
    assert body["reason"]


async def test_the_risk_the_agent_claims_cannot_lower_the_answer(allowing) -> None:
    client, _ = allowing
    response = await client.post(
        "/v1/approvals",
        json={**BODY, "command": "rm -rf /var/lib/alpha", "declared_risk": "low"},
    )

    assert response.json()["risk"] == "high"


async def test_secrets_never_reach_the_audit_log(allowing, tmp_path: Path) -> None:
    client, _ = allowing
    await client.post(
        "/v1/approvals",
        json={**BODY, "command": f"psql postgres://alper:{SECRET}@db/alpha"},
    )

    assert SECRET not in (tmp_path / "audit.jsonl").read_text(encoding="utf-8")


async def test_a_retried_call_does_not_open_a_second_approval(allowing) -> None:
    client, _ = allowing
    first = await client.post("/v1/approvals", json=BODY)
    second = await client.post("/v1/approvals", json=BODY)

    # Same tool_use_id. The first is already resolved by the time the retry
    # lands, so this opens a fresh one rather than reusing settled consent.
    assert first.json()["request_id"] != second.json()["request_id"]


# --- failing closed ---------------------------------------------------------


async def test_a_malformed_body_is_not_an_approval(allowing) -> None:
    client, _ = allowing
    response = await client.post("/v1/approvals", json={"session_id": "session-1"})

    # 422 carries no decision, and the bridge is built to deny on anything that
    # is not an explicit allow.
    assert response.status_code == 422


async def test_an_unhandled_error_answers_deny_rather_than_500(allowing) -> None:
    client, app = allowing

    async def explode(**kwargs):
        raise RuntimeError("nobody predicted this")

    app.state.service.request = explode

    response = await client.post("/v1/approvals", json=BODY)

    assert response.status_code == 200
    assert response.json()["decision"] == Decision.DENY.value


# --- health -----------------------------------------------------------------


async def test_health_admits_when_no_human_is_being_asked(allowing) -> None:
    client, _ = allowing
    body = (await client.get("/health")).json()

    assert body["status"] == "ok"
    assert body["channel"] == "stub:allow"
    assert body["project"] == "alpha-engine"
    # Visible from outside, so a control plane quietly approving everything can
    # be noticed without reading its logs.
    assert body["decides_without_a_human"] is True


async def test_health_says_what_a_restart_would_cut_short(allowing) -> None:
    client, app = allowing
    assert (await client.get("/health")).json()["working"] == []

    async def working() -> list[str]:
        return ["a turn in nav"]

    app.state.channel.working = working

    assert (await client.get("/health")).json()["working"] == ["a turn in nav"]


async def test_what_is_going_says_what_each_command_is_printing(allowing) -> None:
    client, app = allowing
    assert (await client.get("/v1/working")).json() == {"working": [], "commands": []}

    async def working() -> list[str]:
        return ["/transition"]

    seen = {
        "project": "shop",
        "command": "e2e",
        "line": "make e2e",
        "seconds": 90.0,
        "limit": 3600.0,
        "quiet": 2.0,
        "ended": None,
        "output": ["collected 9"],
    }
    app.state.channel.working = working
    app.state.channel.commands_seen = lambda: [seen]

    assert (await client.get("/v1/working")).json() == {
        "working": ["/transition"],
        "commands": [seen],
    }


async def test_shutdown_leaves_nothing_open(allowing, tmp_path: Path) -> None:
    client, app = allowing
    await client.post("/v1/approvals", json=BODY)

    assert await app.state.store.list_open() == []


# --- relaying an agent's output ---------------------------------------------


async def test_a_relayed_message_is_accepted(allowing) -> None:
    client, _ = allowing
    response = await client.post(
        "/v1/messages",
        json={"session_id": "session-1", "text": "Done. Tests pass."},
    )

    assert response.status_code == 200
    assert response.json() == {"delivered": True}


async def test_a_turn_that_stopped_without_a_reply_needs_no_text(allowing) -> None:
    client, app = allowing
    told: list[tuple[str, str]] = []

    async def send_message(session_id, text, role=None, *, kind="agent", **_) -> str:
        told.append((kind, text))
        return "1"

    app.state.channel.send_message = send_message
    body = {"session_id": "s", "agent_id": "antigravity", "session_name": "nav"}

    answer = await client.post(
        "/v1/messages", json={**body, "stopped": "ERROR", "error": "503 overloaded"}
    )

    assert answer.json() == {"delivered": True}
    [(kind, said)] = told
    assert kind == "halyard"
    assert "stopped without a reply: error." in said and "503 overloaded" in said


async def test_a_relayed_message_is_masked_before_it_leaves(allowing, tmp_path: Path) -> None:
    client, _ = allowing
    await client.post(
        "/v1/messages",
        json={"session_id": "session-1", "text": f"I ran psql postgres://a:{SECRET}@db/x"},
    )

    assert SECRET not in (tmp_path / "audit.jsonl").read_text(encoding="utf-8")


async def test_relaying_never_blocks_on_a_decision(denying) -> None:
    client, _ = denying
    # /v1/approvals holds the caller until a human decides. This must not: the
    # agent's turn is waiting on it.
    response = await client.post(
        "/v1/messages", json={"session_id": "session-1", "text": "still working"}
    )

    assert response.status_code == 200


async def test_a_turn_marked_as_halyard_s_own_is_not_relayed(allowing) -> None:
    """`halyard inspect repeat` marks its session before its turn begins; what
    that turn says afterwards stays out of the chat."""
    client, _ = allowing

    marked = await client.post(
        "/v1/own", json={"session_id": "ses_own1", "label": "proof · repeat"}
    )
    relayed = await client.post(
        "/v1/messages", json={"session_id": "ses_own1", "agent_id": "opencode", "text": "done"}
    )

    assert marked.json() == {"marked": True}
    assert relayed.json() == {"delivered": False}


async def test_a_relayed_message_needs_a_session_and_text(allowing) -> None:
    client, _ = allowing

    assert (await client.post("/v1/messages", json={"text": "orphan"})).status_code == 422
    assert (await client.post("/v1/messages", json={"session_id": "s"})).status_code == 422


async def test_health_reports_whether_the_gate_is_paused(allowing) -> None:
    client, app = allowing

    assert (await client.get("/health")).json()["paused"] is False

    await app.state.gate.pause("tg:4242")

    # Visible from outside, so a control plane that has quietly stopped asking
    # can be noticed without reading its logs.
    assert (await client.get("/health")).json()["paused"] is True


async def test_a_paused_gate_answers_defer(allowing) -> None:
    client, app = allowing
    await app.state.gate.pause("tg:4242")

    body = (await client.post("/v1/approvals", json=BODY)).json()

    assert body["decision"] == "defer"
    assert body["request_id"] is None


QUESTION_BODY = {
    "session_id": "session-1",
    "question": "Which color?",
    "options": [{"label": "Red", "description": "A warm color."}, {"label": "Blue"}],
    "tool_use_id": "toolu_ask",
    "cwd": "/repo",
}


async def test_a_question_the_stub_cannot_answer_falls_back_to_the_terminal(allowing) -> None:
    """The stub has no human to pick, so the endpoint answers with nothing —
    which the bridge reads as "say nothing" and the terminal picker takes it.
    The fail-open twin of the approval endpoint, which the stub auto-allows."""
    client, _ = allowing

    response = await client.post("/v1/questions", json=QUESTION_BODY)

    assert response.status_code == 200
    assert response.json() == {"answer": None, "answers": None}


async def test_several_questions_the_stub_cannot_answer_fall_back_together(allowing) -> None:
    """Several in one call are answered in `answers`, all of them or none."""
    client, _ = allowing
    body = {
        "session_id": "session-1",
        "tool_use_id": "toolu_ask",
        "questions": [
            {"question": "Which color?", "options": [{"label": "Red"}, {"label": "Blue"}]},
            {"question": "Which size?", "header": "Size", "options": [{"label": "Small"}]},
        ],
    }

    response = await client.post("/v1/questions", json=body)

    assert response.status_code == 200
    assert response.json() == {"answer": None, "answers": None}


async def test_a_body_with_no_question_at_all_is_left_to_the_terminal(allowing) -> None:
    client, _ = allowing

    response = await client.post("/v1/questions", json={"session_id": "s"})

    assert response.status_code == 200
    assert response.json()["answer"] is None


async def test_the_question_endpoint_rejects_a_body_with_no_options(allowing) -> None:
    client, _ = allowing

    response = await client.post(
        "/v1/questions", json={"session_id": "s", "question": "?", "options": []}
    )

    # An empty options list still parses; the service leaves it to the terminal
    # rather than asking an unanswerable question.
    assert response.status_code == 200
    assert response.json()["answer"] is None


# --- what the runtime says it is asking ---------------------------------------


def _records(tmp_path: Path) -> list[dict]:
    import json

    lines = (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


async def test_what_a_runtime_says_it_is_asking_reaches_the_record(
    allowing, tmp_path: Path
) -> None:
    """From the bridge's body to the audit log: "what did I approve" should have
    the answer the screen had, not only the command that occasioned it."""
    client, _ = allowing
    await client.post(
        "/v1/approvals",
        json={
            **BODY,
            "agent_id": "opencode",
            "tool": "external_directory",
            "command": "make test-guards > /tmp/g1.txt",
            "tool_use_id": "call_dir",
            "asks": "Access external directory /tmp",
            "patterns": ["/tmp/*"],
        },
    )

    requested = [r for r in _records(tmp_path) if r["action"] == "approval.requested"]
    assert requested[-1]["detail"]["asks"] == "Access external directory /tmp"
    assert requested[-1]["detail"]["patterns"] == ["/tmp/*"]


async def test_a_call_that_asks_nothing_more_keeps_its_record_shape(
    allowing, tmp_path: Path
) -> None:
    """Every other runtime's records stay exactly as they were."""
    client, _ = allowing
    await client.post(
        "/v1/approvals", json={**BODY, "command": "touch notes.txt", "tool_use_id": "call_plain"}
    )

    requested = [r for r in _records(tmp_path) if r["action"] == "approval.requested"]
    assert "asks" not in requested[-1]["detail"]
    assert "patterns" not in requested[-1]["detail"]


# --- labelling who worked on a task -------------------------------------------


def _one_project(tmp_path: Path, *, label_work: bool):
    from halyard.core.config_file import Project

    return {
        "alpha-engine": Project(name="alpha-engine", path=tmp_path, seats=[], label_work=label_work)
    }


def _listening(app) -> list[str]:
    return [type(one.__self__).__name__ for one in app.state.registry._listeners]


async def test_a_project_that_asked_for_labels_is_listened_for(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    """And says so once at startup: nothing else does until a label is
    written, and "is it on in the process that is running" had no answer."""
    import logging

    from halyard.api import app as module

    monkeypatch.setattr(
        module, "configured_projects", lambda: _one_project(tmp_path, label_work=True)
    )
    settings = make_settings(tmp_path, ChannelKind.STUB_ALLOW).model_copy(
        update={"forge_token": "a-token"}
    )
    caplog.set_level(logging.INFO, logger="halyard.api.app")

    app = module.create_app(settings)

    assert "Attribution" in _listening(app)
    assert "Labelling tasks in alpha-engine" in caplog.text


async def test_nothing_listens_where_no_project_asked(tmp_path: Path, monkeypatch) -> None:
    """Off unless asked for: it writes to somebody's issue tracker on its own."""
    from halyard.api import app as module

    monkeypatch.setattr(
        module, "configured_projects", lambda: _one_project(tmp_path, label_work=False)
    )
    settings = make_settings(tmp_path, ChannelKind.STUB_ALLOW).model_copy(
        update={"forge_token": "a-token"}
    )

    app = module.create_app(settings)

    assert "Attribution" not in _listening(app)


async def test_asking_without_a_token_says_so_and_writes_nothing(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    import logging

    from halyard.api import app as module

    monkeypatch.setattr(
        module, "configured_projects", lambda: _one_project(tmp_path, label_work=True)
    )
    caplog.set_level(logging.WARNING, logger="halyard.api.app")

    app = module.create_app(make_settings(tmp_path, ChannelKind.STUB_ALLOW))

    assert "Attribution" not in _listening(app)
    assert "no forge token" in caplog.text


async def test_who_was_on_what_is_kept_wherever_a_project_says_where_it_is(
    tmp_path: Path, monkeypatch
) -> None:
    """With labels or without: this writes to nobody's issue tracker."""
    from halyard.api import app as module
    from halyard.core.config_file import Project

    monkeypatch.setattr(
        module, "configured_projects", lambda: _one_project(tmp_path, label_work=False)
    )
    app = module.create_app(make_settings(tmp_path, ChannelKind.STUB_ALLOW))
    assert _listening(app) == ["Presence"]

    nowhere = {"alpha-engine": Project(name="alpha-engine", path=None, seats=[])}
    monkeypatch.setattr(module, "configured_projects", lambda: nowhere)
    app = module.create_app(make_settings(tmp_path, ChannelKind.STUB_ALLOW))
    assert _listening(app) == []


async def test_an_approval_leaves_who_asked_and_on_what_work(tmp_path: Path, monkeypatch) -> None:
    """The whole way: a hook asks, and the database says which work it was for."""
    import subprocess

    from halyard import work_items
    from halyard.api import app as module
    from halyard.core.config_file import Project
    from halyard.tasks.presence import Presence

    repo = tmp_path / "shop"
    subprocess.run(["git", "init", "-q", "-b", "361-round-the-fees", str(repo)], check=True)
    monkeypatch.setattr(
        module, "configured_projects", lambda: {"shop": Project(name="shop", path=repo, seats=[])}
    )
    settings = make_settings(tmp_path, ChannelKind.STUB_ALLOW)
    app = module.create_app(settings)
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://control-plane") as client,
    ):
        body = {**BODY, "command": "touch notes.txt", "cwd": str(repo)}
        assert (await client.post("/v1/approvals", json=body)).json()["decision"] == "allow"
        [listener] = [one.__self__ for one in app.state.registry._listeners]
        assert isinstance(listener, Presence)
        await listener._looking

    [found] = work_items.about(settings.db_path, "shop#361")
    assert [stay.session_id for stay in found.stays] == [BODY["session_id"]]
    assert (found.approvals.asked, found.approvals.allowed) == (1, 1)


async def test_labels_are_written_with_each_forge_s_token(tmp_path: Path, monkeypatch) -> None:
    """A GitHub token alone is enough to start, and every forge's token is
    handed on — the old name standing in for GitLab's."""
    from halyard.api import app as module

    monkeypatch.setattr(
        module, "configured_projects", lambda: _one_project(tmp_path, label_work=True)
    )
    settings = make_settings(tmp_path, ChannelKind.STUB_ALLOW).model_copy(
        update={"github_token": "github_pat_x", "forge_token": "glpat-old"}
    )

    app = module.create_app(settings)

    listening, _ = app.state.registry._listeners
    assert listening.__self__._tokens == {"github": "github_pat_x", "gitlab": "glpat-old"}


async def test_a_risk_setting_it_does_not_take_starts_the_service_with_the_gate_strict(
    tmp_path: Path, caplog
) -> None:
    """`medium` used to stop the service from starting, and launchd started it
    again and again while every command was denied and nothing reached the
    phone. Now the service starts, every read still asks, and it is said: in
    the log, and to the navigator."""
    import logging

    from halyard.api.app import create_app
    from halyard.core.events import Role

    settings = Settings(
        HALYARD_CHANNEL=ChannelKind.STUB_ALLOW.value,
        HALYARD_DB_PATH=str(tmp_path / "halyard.db"),
        HALYARD_AUDIT_LOG=str(tmp_path / "audit.jsonl"),
        HALYARD_ALLOW_RISK_AT_OR_BELOW="medium",
        CLAUDE_PROJECT_NAME="alpha-engine",
        _env_file=None,
    )
    caplog.set_level(logging.ERROR, logger="halyard.api.app")

    app = create_app(settings)
    said: list[tuple[str, str, object]] = []

    async def heard(session_id, text, role=None, **_):
        said.append((session_id, text, role))

    app.state.channel.send_message = heard
    async with LifespanManager(app):
        pass

    assert app.state.service._rules.reads is False, "no read goes through without a card"
    assert "HALYARD_ALLOW_RISK_AT_OR_BELOW is 'medium'" in caplog.text
    assert [record.levelname for record in caplog.records] == ["ERROR"]
    [(_, text, role)] = said
    assert text.startswith("⚠️ HALYARD_ALLOW_RISK_AT_OR_BELOW is 'medium'")
    assert role is Role.NAVIGATOR


async def test_a_log_level_it_does_not_take_starts_the_service_and_is_said(
    tmp_path: Path, caplog
) -> None:
    """As a risk setting it does not take is: the service starts, logging at
    INFO, and the log and the navigator are told."""
    import logging

    from halyard.api.app import create_app

    settings = Settings(
        HALYARD_CHANNEL=ChannelKind.STUB_ALLOW.value,
        HALYARD_DB_PATH=str(tmp_path / "halyard.db"),
        HALYARD_AUDIT_LOG=str(tmp_path / "audit.jsonl"),
        HALYARD_LOG_LEVEL="DEBUGG",
        CLAUDE_PROJECT_NAME="alpha-engine",
        _env_file=None,
    )
    caplog.set_level(logging.ERROR, logger="halyard.api.app")

    app = create_app(settings)
    said: list[str] = []

    async def heard(session_id, text, role=None, **_):
        said.append(text)

    app.state.channel.send_message = heard
    async with LifespanManager(app):
        pass

    assert settings.log_level == "INFO"
    assert "HALYARD_LOG_LEVEL is 'DEBUGG'" in caplog.text
    assert said == [f"⚠️ {settings.ignored[0]}"]


async def test_a_gemini_model_for_halyard_s_own_turns_starts_the_service_and_is_said(
    tmp_path: Path, caplog
) -> None:
    """Refused, not obeyed and not stopped for: Halyard serves on, so the gate
    stays up, and the person who can change the line is told on the phone."""
    import logging

    from halyard.api.app import create_app

    settings = Settings(
        HALYARD_CHANNEL=ChannelKind.STUB_ALLOW.value,
        HALYARD_DB_PATH=str(tmp_path / "halyard.db"),
        HALYARD_AUDIT_LOG=str(tmp_path / "audit.jsonl"),
        HALYARD_INSPECTION_MODEL="gemini-3-pro",
        CLAUDE_PROJECT_NAME="alpha-engine",
        _env_file=None,
    )
    caplog.set_level(logging.WARNING, logger="halyard.api.app")

    app = create_app(settings)
    said: list[str] = []

    async def heard(session_id, text, role=None, **_):
        said.append(text)

    app.state.channel.send_message = heard
    async with LifespanManager(app):
        pass

    [sentence] = said
    assert sentence.startswith("⚠️ HALYARD_INSPECTION_MODEL: gemini-3-pro runs on Antigravity")
    assert "Those turns do not run" in sentence
    assert "Refused: HALYARD_INSPECTION_MODEL" in caplog.text


# --- local outbox for runtime-managed helpers ---------------------------------


async def test_outbox_endpoints_deliver_and_report_health_liveness(allowing) -> None:
    """`/v1/outbox/take` updates liveness visible in `/health`, hands over a
    queued message, and `/v1/outbox/done` resolves `runner.send()`."""
    import asyncio

    client, app = allowing
    runner = app.state.runners["antigravity"]

    before = (await client.get("/health")).json()
    assert before["outbox_connected"]["antigravity"] is False

    empty = await client.post(
        "/v1/outbox/take", json={"agent_id": "antigravity", "wait_seconds": 0}
    )
    assert empty.status_code == 200
    assert empty.json() == {
        "delivery_id": None,
        "session_id": None,
        "text": None,
        "model": None,
    }

    after = (await client.get("/health")).json()
    assert after["outbox_connected"]["antigravity"] is True

    runner.set_model("conv-1", "flash")
    send_task = asyncio.create_task(runner.send("conv-1", "please check tests"))
    await asyncio.sleep(0.02)

    taken = await client.post(
        "/v1/outbox/take", json={"agent_id": "antigravity", "wait_seconds": 1}
    )
    assert taken.status_code == 200
    payload = taken.json()
    assert payload["session_id"] == "conv-1"
    assert payload["text"] == "please check tests"
    assert payload["model"] == "flash"
    assert payload["delivery_id"]

    done = await client.post(
        "/v1/outbox/done",
        json={"agent_id": "antigravity", "delivery_id": payload["delivery_id"], "ok": True},
    )
    assert done.status_code == 200
    assert done.json() == {"acknowledged": True}
    assert await send_task is True


async def test_outbox_endpoints_ignore_runtimes_without_an_outbox(allowing) -> None:
    client, _ = allowing

    taken = await client.post(
        "/v1/outbox/take", json={"agent_id": "claude-code", "wait_seconds": 1}
    )
    done = await client.post(
        "/v1/outbox/done",
        json={"agent_id": "claude-code", "delivery_id": "x", "ok": True},
    )

    assert taken.status_code == 200
    assert taken.json() == {
        "delivery_id": None,
        "session_id": None,
        "text": None,
        "model": None,
    }
    assert done.status_code == 200
    assert done.json() == {"acknowledged": False}


# --- a turn stopped at its next step ------------------------------------------


async def test_a_stop_is_answered_at_the_turns_next_step_and_said_when_it_ends(allowing) -> None:
    """The whole way round: the hook tells of a step, `/stop` asks, the next step
    ends the turn, and the chat hears that it has stopped — not that it stopped
    without a reply, which is what any other end like it is."""
    client, app = allowing
    told: list[str] = []

    async def send_message(session_id, text, role=None, **_) -> str:
        told.append(text)
        return "1"

    app.state.channel.send_message = send_message
    runner = app.state.runners["antigravity"]
    step = {"agent_id": "antigravity", "session_id": "conv-1"}

    assert (await client.post("/v1/turns/step", json={**step, "first": True})).json() == {
        "stop": False
    }
    assert runner.stop("conv-1") is True
    assert (await client.post("/v1/turns/step", json=step)).json() == {"stop": True}
    await client.post(
        "/v1/messages",
        json={**step, "stopped": "TERMINAL_CUSTOM_HOOK", "session_name": "nav"},
    )

    assert told == ["⏹ The turn in <b>nav</b> has stopped."]
    assert runner.stop("conv-1") is False


async def test_a_step_of_a_runtime_that_is_stopped_at_once_is_answered_no(allowing) -> None:
    client, _ = allowing

    answered = await client.post(
        "/v1/turns/step", json={"agent_id": "claude-code", "session_id": "s-1"}
    )

    assert (answered.status_code, answered.json()) == (200, {"stop": False})
