"""What a configuration asks Halyard to put, by itself, to a runtime that
refuses it.

Two ways that can happen: a one-shot turn Halyard starts of its own — an
inspection, a commit message, a compaction record — naming a model that runtime
claims, or a workflow step sending to one of its agents. Neither runs. The
workflow is left out when the projects are read (see `config_file._unattended`)
and the turn finds no runner (see the channel's `_one_shot_for`). This is what
says so: in the log and on the phone when Halyard starts, and in `doctor`.

Said, not refused by stopping: Halyard keeps serving, so the gate in front of
every other agent stays up while somebody changes a line.
"""

from __future__ import annotations

from collections.abc import Iterable


def one_shot_models(
    settings, projects: Iterable, upkeep_jobs: Iterable = ()
) -> list[tuple[str, str]]:
    """Every model a turn Halyard starts by itself is set to take, with where
    it is set. Only the ones written down: one left unset takes another's, or
    the default runtime's own."""
    named = [
        ("HALYARD_DEFAULT_MODEL", settings.default_model),
        ("HALYARD_COMMIT_MODEL", settings.commit_model),
        ("HALYARD_COMPACTION_MODEL", settings.compaction_model),
        ("HALYARD_INSPECTION_MODEL", settings.inspection_model),
    ]
    for project in projects:
        for name, chosen in project.inspection_models.items():
            named.append((f"{project.name}'s inspection {name}", chosen.model))
    for job in upkeep_jobs:
        if getattr(job, "model", None):
            named.append((f"upkeep {job.name}", job.model))
    return [(where, model.strip()) for where, model in named if model and model.strip()]


def refusals(settings, projects: Iterable, upkeep_jobs: Iterable = ()) -> list[str]:
    """A sentence for each thing the configuration asks that will not run."""
    from halyard.agents import registry

    projects = list(projects)
    said = [
        f"{where}: {why}. Those turns do not run; name a model of another runtime."
        for where, model in one_shot_models(settings, projects, upkeep_jobs)
        if (why := registry.unattended_refusal(model))
    ]
    for project in projects:
        said.extend(f"{project.name}: {sentence}." for sentence in project.workflows.refused)
    return said
