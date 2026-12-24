"""Tests for `halyard.transitions.rounds` — how a round is shown. The rounds
themselves are a workflow's: see `test_workflows.py`."""

from __future__ import annotations

from halyard.transitions import rounds


def test_a_round_is_shown_against_what_its_step_allows() -> None:
    assert rounds.shown(2, 2) == "2/2"
    assert rounds.shown(3, 2) == "3/2", "past it, it still says so"
    assert rounds.shown(2) == "2", "and without a number, nothing is invented"
