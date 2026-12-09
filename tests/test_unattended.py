"""What Halyard will not put, by itself, to a runtime that refuses it — the
sentences said when it starts and by `doctor`. See `halyard.unattended`."""

from __future__ import annotations

from types import SimpleNamespace

from halyard import unattended
from halyard.core.config_file import ModelChoice, Workflows


def settings(**models):
    return SimpleNamespace(
        default_model=models.get("default"),
        commit_model=models.get("commit"),
        compaction_model=models.get("compaction"),
        inspection_model=models.get("inspection"),
    )


def project(name="alpha-engine", inspections=None, refused=()):
    return SimpleNamespace(
        name=name,
        inspection_models={k: ModelChoice(model=v) for k, v in (inspections or {}).items()},
        workflows=Workflows(refused=tuple(refused)),
    )


def test_nothing_is_said_of_a_configuration_on_other_runtimes() -> None:
    chosen = settings(default="sonnet", commit="haiku", inspection="gpt-5.6-terra")

    assert unattended.refusals(chosen, [project(inspections={"proof": "opus"})]) == []


def test_every_one_shot_model_on_gemini_is_said_with_where_it_is_set() -> None:
    chosen = settings(default="gemini-3-pro", commit="haiku", compaction="gemini-3-flash")
    projects = [project(inspections={"proof": "gemini-3-pro", "claims": "sonnet"})]

    said = unattended.refusals(chosen, projects)

    assert [sentence.split(":")[0] for sentence in said] == [
        "HALYARD_DEFAULT_MODEL",
        "HALYARD_COMPACTION_MODEL",
        "alpha-engine's inspection proof",
    ]
    assert all("Those turns do not run" in sentence for sentence in said)


def test_a_workflow_left_out_is_said_under_its_project() -> None:
    projects = [project(refused=["workflow full is not loaded: its step develop goes to gdrv"])]

    assert unattended.refusals(settings(), projects) == [
        "alpha-engine: workflow full is not loaded: its step develop goes to gdrv."
    ]
