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


def test_upkeep_job_models_on_gemini_are_refused() -> None:
    from halyard.upkeep import Job

    said = unattended.refusals(
        settings(),
        [],
        [Job(name="runs-advice", model="gemini-3-pro"), Job(name="other", model="sonnet")],
    )

    assert len(said) == 1
    assert said[0].startswith("upkeep runs-advice: gemini-3-pro runs on Antigravity")
    assert "Those turns do not run" in said[0]


def test_upkeep_cli_refuses_a_gemini_model(tmp_path, monkeypatch, capsys) -> None:
    from halyard import upkeep_cli
    from halyard.upkeep import Job

    monkeypatch.setattr(
        upkeep_cli,
        "_settings",
        lambda: SimpleNamespace(
            db_path=tmp_path / "halyard.db",
            refuse_agent_commits=False,
            allow_risk_at_or_below=None,
            inspection_model=None,
            inspection_effort=None,
        ),
    )
    monkeypatch.setattr(
        upkeep_cli,
        "_project",
        lambda name: SimpleNamespace(name=name, path=tmp_path, runs=()),
    )
    monkeypatch.setattr(
        upkeep_cli,
        "_rules",
        lambda settings: SimpleNamespace(tools=(), writes=(), reads=False),
    )
    monkeypatch.setattr(
        "halyard.upkeep.load",
        lambda name: Job(name=name, model="gemini-3-flash"),
    )
    monkeypatch.setattr(
        "halyard.upkeep.runs_advice.gather",
        lambda *a, **kw: SimpleNamespace(
            cards=[SimpleNamespace(today="card")],
        ),
    )
    monkeypatch.setattr("halyard.upkeep.runs_advice.render", lambda found: "evidence\n")
    monkeypatch.setattr(
        upkeep_cli,
        "_runner",
        lambda settings: SimpleNamespace(answers_without_tools=True),
    )

    code = upkeep_cli.main(["runs-advice", "alpha"])

    assert code == 2
    err = capsys.readouterr().err
    assert "gemini-3-flash runs on Antigravity" in err


def test_antigravity_still_refuses_unattended_while_allowing_human_messages() -> None:
    from halyard.agents import registry

    spec = registry.get("antigravity")
    assert spec is not None
    assert spec.refuses_unattended
    assert spec.takes_no_messages == ""
