"""The tripwire for the runtime registry.

Discovery without one is a net negative, and this project has the incident to
prove the general point: a Codex trust key built as `pretooluse` where Codex
writes `pre_tool_use` matched nothing, so every hook read as untrusted and
`doctor` reported no gate on a project that had one. Nothing failed. The
checker was simply confidently wrong, and the obvious response to its FAIL was
to go and re-grant trust that had never been missing.

`registry.discover()` fails the same way by construction: a package whose
`RUNTIME` is misspelled, mistyped, or lost in a bad merge does not raise, it
disappears — and a runtime that has disappeared has no gate, which is exactly
the shape of failure the rest of this repository is built to avoid.

So membership is asserted here explicitly. Adding a runtime is meant to be
dropping in a package; making that package *count* is meant to be a visible
edit to this file, seen in review.
"""

from __future__ import annotations

import pytest

from halyard.agents import registry
from halyard.agents.spec import RuntimeSpec

#: Every runtime this build ships. Growing this set is the point of the edit.
EXPECTED = {"claude-code", "codex", "antigravity", "opencode", "zcode"}


def test_exactly_the_expected_runtimes_are_found() -> None:
    """Both directions on purpose.

    A missing one is a runtime with no gate. An unexpected one is a package
    that started gating projects without anybody deciding it should.
    """
    assert set(registry.discover()) == EXPECTED


def test_every_runtime_is_keyed_by_its_own_name() -> None:
    """The key is what a seat's `runtime:` says, and a mismatch would make a
    seat unroutable while the package looks perfectly present."""
    for key, spec in registry.discover().items():
        assert key == spec.name


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_a_runtime_describes_everything_core_would_otherwise_guess(name: str) -> None:
    """The fields exist because a module could not do its job without them.

    Each was a branch on a runtime name in `halyard/` before this registry, and
    a spec that left one unset would send that module back to guessing.
    """
    spec = registry.discover()[name]

    assert isinstance(spec, RuntimeSpec)
    assert spec.human, "doctor and the wizard both print this"
    assert spec.binary, "installed() has to have something to look for"
    assert spec.hooks.settings, "wiring has to know which file to merge into"
    assert spec.hooks.matcher, "a hook with no matcher gates nothing"
    assert spec.hooks.dialect in {"wrapped", "named", "plugin", "events"}
    assert callable(spec.runner)
    assert callable(spec.find_session)
    assert callable(spec.list_sessions)
    # Both halves or neither. A runtime wired by its own code and unwired by
    # the hooks path would have its plugin left behind by `halyard unwire`,
    # which would report success and change nothing.
    assert (spec.install is None) == (spec.uninstall is None)
    if spec.install is not None:
        assert spec.check_wired is not None, (
            "core skips its own wiring check for these, so this is the only thing left"
        )


def test_the_order_is_stable() -> None:
    """Iteration order decides which runtime `halyard init` offers first and
    which seat a fallback lands on. Neither should depend on the order a
    filesystem happens to return directories in."""
    assert list(registry.discover()) == list(registry.discover(refresh=True))


def test_the_names_are_what_a_seat_may_be_configured_as() -> None:
    """One source of truth. A runtime the registry knows and `Seat` refuses is
    a package that installed itself and can never be used."""
    from halyard.core.seats import known_runtimes

    assert set(known_runtimes()) == EXPECTED


# --- what a runtime's checks take from settings -------------------------------


class _Settings:
    claude_binary = "/somewhere/claude"
    claude_oauth_token = "a-token"
    unrelated = "not for anybody's check"


def test_only_claude_code_takes_anything_from_settings_for_its_checks() -> None:
    """Named in its own package and handed to it alone. Before this, `doctor`
    and the channel named Claude Code's settings and gave them to every check."""
    contexts = {name: spec.check_context(_Settings()) for name, spec in registry.discover().items()}

    assert contexts.pop("claude-code") == {
        "claude_binary": "/somewhere/claude",
        "claude_oauth_token": "a-token",
    }
    assert all(context == {} for context in contexts.values()), contexts


def test_a_seat_checked_without_settings_still_gets_a_callable_check() -> None:
    assert all(spec.check_context(None) == {} for spec in registry.discover().values())


def test_doctor_hands_each_runtime_its_own_check_context(monkeypatch) -> None:
    """The path a machine on a long-lived token depends on. Without it the Claude
    Code check reads the desktop login instead, and can fail a seat that is
    delivering perfectly well — the false alarm its own comments describe."""
    from types import SimpleNamespace

    from halyard import doctor
    from halyard.core.events import Role
    from halyard.core.seats import Seat

    received: list[dict] = []

    def check_available(**context):
        received.append(context)
        return [("ok", "reached")]

    spec = SimpleNamespace(
        check_available=check_available,
        check_context=lambda settings: {"marker": settings.marker},
        find_session=lambda name: None,
        sessions_hint="",
    )
    monkeypatch.setattr(registry, "get", lambda name: spec)

    doctor._check_seat(
        Seat("nav", "claude-code", "a-session", None, Role.NAVIGATOR),
        settings=SimpleNamespace(marker="from-settings"),
    )

    assert received == [{"marker": "from-settings"}]


@pytest.mark.parametrize(
    ("model", "runtime"),
    [
        ("gpt-5.6-terra", "codex"),
        ("GPT-6.1-sol", "codex"),
        ("codex-auto-review", "codex"),
        ("sonnet", "claude-code"),
        ("opus", "claude-code"),
        ("zai-coding-plan/glm-5.3", "claude-code"),
        ("gemini-3-pro", "antigravity"),
        ("Gemini-3-Flash", "antigravity"),
        ("", "claude-code"),
        (None, "claude-code"),
    ],
)
def test_a_one_shot_turn_runs_where_its_model_belongs(model, runtime) -> None:
    """The model says where Halyard's own turns run — a GPT name is Codex's —
    and one no runtime claims stays on the default, as every model did."""
    assert registry.for_model(model) == runtime


def test_only_antigravity_takes_no_work_from_halyard_by_itself() -> None:
    """Google suspends accounts over automated use of it. Every other runtime
    may be given a one-shot turn or a workflow step."""
    refusing = {name for name in registry.names() if registry.refuses_unattended(name)}

    assert refusing == {"antigravity"}
    assert "Google" in registry.refuses_unattended("antigravity")


@pytest.mark.parametrize("model", ["gemini-3-pro", "gemini-3-flash"])
def test_a_one_shot_turn_on_a_gemini_model_is_refused_with_why(model) -> None:
    said = registry.unattended_refusal(model)

    assert said.startswith(f"{model} runs on Antigravity, where Halyard runs no turn")
    assert "automated use" in said


@pytest.mark.parametrize("model", ["sonnet", "gpt-5.6-terra", "", None])
def test_a_one_shot_turn_elsewhere_is_not_refused(model) -> None:
    assert registry.unattended_refusal(model) == ""
