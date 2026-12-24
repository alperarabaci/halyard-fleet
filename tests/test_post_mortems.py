"""Tests for the labels a project's post-mortems put on tasks.

The repository is real, as in `test_telegram_commit.py`, and the tracker is
not: what matters is which label is asked for on which task, and that a header
that is wrong is said to be rather than guessed at.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import unicodedata
from dataclasses import replace
from pathlib import Path

import pytest
from test_telegram_commit import (
    deliver,
    git,
    only_handle,
    press,
    repo,  # noqa: F401 - a fixture `wired` asks for
    tap,
    typed,
    wired,  # noqa: F401 - a fixture
)

from halyard import commits, doctor
from halyard import tasks as task_tracker
from halyard.channels.telegram import commit_card
from halyard.core.config_file import PostMortemHeader, PostMortems, projects_from_yaml
from halyard.tasks import post_mortems
from halyard.tasks.remotes import Origin

SHOP = Origin(host="gitlab.com", path="group/web/shop")
FULL = (
    "---\n"
    "template: post-mortem/v1\n"
    "work: shop#412        # its own task\n"
    "came_from: [shop#361, shop#370]\n"
    "labels: [pm:missing-guard, 'pm:sessiz-geçiş']\n"
    "---\n\n# What went wrong\n\n---\n\nlabels: [not-this]\n"
)


def read(text: str, name: str = "docs/post-mortems/2026-01-02-fees.md"):
    return post_mortems.read(name, text, project="shop", origin=SHOP)


# --- the header -------------------------------------------------------------


def test_a_header_names_its_tasks_and_labels() -> None:
    one = read(FULL)

    assert one.name == "2026-01-02-fees.md"
    assert one.tasks == (412, 361, 370)
    assert one.labels == ("pm:missing-guard", "pm:sessiz-geçiş")
    assert one.trouble == ()


@pytest.mark.parametrize("written", ["shop#361", "SHOP#361", "'#361'", "361", "group/web/shop#361"])
def test_a_task_of_this_project_is_known_however_it_is_written(written: str) -> None:
    assert read(f"---\nwork: {written}\nlabels: pm:a\n---\n").tasks == (361,)


def test_the_project_goes_by_its_name_here_and_by_the_forge_s() -> None:
    text = "---\nwork: [web-shop#1, shop#2]\nlabels: pm:a\n---\n"

    one = post_mortems.read("a.md", text, project="web-shop", origin=SHOP)

    assert one.tasks == (1, 2)
    assert one.trouble == ()


def test_another_project_s_task_is_said_and_not_labelled() -> None:
    one = read("---\nwork: shop#1\ncame_from: [billing#9, other/shop#8]\nlabels: pm:a\n---\n")

    assert one.tasks == (1,)
    assert one.trouble == (
        "`billing#9` is another project's task, so it was not labelled",
        "`other/shop#8` is another project's task, so it was not labelled",
    )


@pytest.mark.parametrize(
    "above", ["", "\ufeff", "\n\n", "Work item: shop#9\n", "Work item: shop#9\r\n\r\n"]
)
def test_a_line_or_two_may_stand_above_the_header(above: str) -> None:
    one = read(f"{above}---\nwork: shop#1\nlabels: pm:a\n---\n# Fees\n")

    assert (one.tasks, one.labels, one.trouble) == ((1,), ("pm:a",), ())


def test_two_rules_further_down_are_not_a_header() -> None:
    one = read("Work item: shop#9\n\n# Fees\n\n---\nwork: shop#1\nlabels: pm:a\n---\n")

    assert (one.tasks, one.labels) == ((), ())


def test_a_task_named_twice_is_one_task() -> None:
    assert read("---\nwork: shop#1\ncame_from: [1, shop#2]\nlabels: a\n---\n").tasks == (1, 2)


def test_where_it_came_from_may_be_left_empty_until_it_is_known() -> None:
    one = read("---\nwork: shop#412\ncame_from:\nlabels: [pm:a, pm:a]\n---\n")

    assert (one.tasks, one.labels, one.trouble) == ((412,), ("pm:a",), ())


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("# Fees\n\n---\nwork: shop#1\n---\n", "it has no header, so it labels nothing"),
        ("---\n---\n# Fees\n", "its header names no fields"),
        ("---\nwork: [shop#1\nlabels: x\n---\n", "its header could not be read:"),
        ("---\nwork: shop#NNN\nlabels: pm:a\n---\n", "`shop#NNN` is not a task"),
        # An unquoted `#361` is a comment to YAML, so nothing is there to read.
        ("---\nwork: #361\nlabels: pm:a\n---\n", "it names no task: write `work: shop#123`"),
        ("---\nwork: shop#1\n---\n", "it names no labels under `labels:`"),
    ],
)
def test_a_header_that_cannot_be_used_says_why(text: str, why: str) -> None:
    [said] = read(text).trouble

    assert said.startswith(why)


def test_the_fields_go_by_the_names_the_project_gives_them() -> None:
    called = PostMortemHeader(work="tâche", came_from="caused by", labels="kind")
    text = "---\ntâche: 1\ncaused by: shop#2\nkind: pm:a\nwork: 8\nlabels: pm:not-this\n---\n"

    for written in (text, unicodedata.normalize("NFD", text)):
        one = post_mortems.read("a.md", written, project="shop", called=called)
        assert (one.tasks, one.labels, one.trouble) == ((1, 2), ("pm:a",), ())


def test_what_is_missing_is_said_by_the_project_s_own_name_for_it() -> None:
    called = PostMortemHeader(work="task", labels="kind")

    one = post_mortems.read("a.md", "---\nwork: 1\n---\n", project="shop", called=called)

    assert one.trouble == (
        "it names no task: write `task: shop#123` in its header",
        "it names no labels under `kind:`",
    )


def test_the_directory_s_own_readme_and_template_are_not_post_mortems() -> None:
    names = ["pm/a.md", "pm/TEMPLATE.md", "pm/README.md", "pm/chart.png", "pm/2026/b.md"]

    assert [name for name in names if post_mortems.is_one(name)] == ["pm/a.md", "pm/2026/b.md"]


# --- the setting ------------------------------------------------------------


def settings(written: str):
    [found] = projects_from_yaml(f"projects:\n  shop:\n    path: /x\n{written}")
    return found


def test_a_project_says_where_they_are_and_what_labels_to_expect() -> None:
    assert settings("").post_mortems is None
    assert settings("    post_mortems: docs/pm\n").post_mortems == PostMortems("docs/pm")
    assert settings(
        "    post_mortems:\n      path: docs/pm\n      labels: [pm:a, pm:b]\n"
    ).post_mortems == PostMortems("docs/pm", ("pm:a", "pm:b"))


def test_a_project_says_what_its_fields_are_called() -> None:
    written = "    post_mortems: {path: pm, header: {work: task, labels: kind}}\n"

    assert settings(written).post_mortems == PostMortems(
        "pm", header=PostMortemHeader(work="task", came_from="came_from", labels="kind")
    )


@pytest.mark.parametrize(
    ("written", "why"),
    [
        ("/tmp/pm", "inside the project"),
        ("../pm", "inside the project"),
        ("~/pm", "inside the project"),
        ("{labels: [pm:a]}", "needs the directory"),
        ("{path: pm, label: [pm:a]}", "takes path, labels and header, not label"),
        ("{path: pm, header: {task: work}}", "called: work, came_from, labels"),
        ("{path: pm, header: kind}", "called: work, came_from, labels"),
    ],
)
def test_a_setting_that_cannot_be_used_is_refused(written: str, why: str) -> None:
    with pytest.raises(ValueError, match=why):
        settings(f"    post_mortems: {written}\n")


def test_doctor_says_when_the_directory_is_not_there(tmp_path: Path) -> None:
    project = replace(settings("    post_mortems: docs/pm\n"), path=tmp_path)

    [line] = doctor._post_mortems_astray([project])
    assert line.startswith(f"{doctor.WARN}shop: post_mortems: docs/pm is not a directory")

    (tmp_path / "docs/pm").mkdir(parents=True)
    assert doctor._post_mortems_astray([project]) == []


def test_doctor_names_the_token_they_need() -> None:
    from types import SimpleNamespace

    nothing = SimpleNamespace(forge_token="", gitlab_token="", forge_tokens={})

    [line] = doctor._forge_tokens(
        nothing, [settings("    post_mortems: docs/pm\n")], origin_of=lambda path: SHOP
    )

    assert line.endswith("HALYARD_GITLAB_TOKEN is not set, so post_mortems: labels nothing")


# --- a commit that brings one in --------------------------------------------


class Tracker:
    """One project's tasks, and every label asked for."""

    name = "GitLab"

    def __init__(self, **carried: tuple[str, ...]) -> None:
        self.tasks = {281: (), 279: (), **{int(k[1:]): v for k, v in carried.items()}}
        self.asked: list[tuple[int, str]] = []

    async def task(self, number: int) -> task_tracker.Task:
        if number not in self.tasks:
            raise task_tracker.ForgeError("GitLab has no such project or issue.")
        return task_tracker.Task(number, "a task", self.tasks[number])

    async def add_label(self, number: int, label: str) -> task_tracker.Task:
        self.asked.append((number, label))
        self.tasks[number] = (*self.tasks[number], label)
        return await self.task(number)


@pytest.fixture
def tracked(wired, monkeypatch):  # noqa: F811
    """The commit fixtures, with post-mortems kept in `NOTES/pm`."""
    channel, api, _, place = wired
    tracker = Tracker()
    monkeypatch.setattr(task_tracker, "origin_of", lambda path: SHOP)
    monkeypatch.setattr(task_tracker, "build", lambda *args, **kwargs: tracker)
    channel._repositories["alpha-engine"] = replace(
        channel._repositories["alpha-engine"],
        post_mortems=PostMortems("NOTES/pm", ("pm:missing-guard", "pm:flaky-test")),
    )
    (place / "NOTES/pm").mkdir(parents=True)
    return channel, api, tracker, place


def header(work: str = "alpha-engine#281", came_from: str = "", labels: str = "") -> str:
    return f"---\nwork: {work}\ncame_from: {came_from}\nlabels: [{labels}]\n---\n\n# Fees\n"


async def commit(channel, action: str = commit_card.MAKE) -> None:
    await deliver(channel, typed("/commit"))
    await tap(channel, press(only_handle(channel), action))


def told(api) -> list[str]:
    return [one["text"] for one in api.sent if "Post-mortem" in one["text"]]


async def test_a_new_post_mortem_labels_its_own_task_and_the_one_it_came_from(tracked) -> None:
    channel, api, tracker, place = tracked
    (place / "NOTES/pm/2026-01-02-ücret.md").write_text(
        header(came_from="alpha-engine#279", labels="pm:missing-guard"), encoding="utf-8"
    )

    await commit(channel)

    assert tracker.asked == [(281, "pm:missing-guard"), (279, "pm:missing-guard")]
    assert told(api) == [
        "\U0001f3f7 <b>Post-mortem</b> <code>2026-01-02-ücret.md</code>\n"
        "alpha-engine#281: <b>pm:missing-guard</b>\n"
        "alpha-engine#279: <b>pm:missing-guard</b>"
    ]


async def test_one_filled_in_later_labels_what_was_added_and_nothing_twice(tracked) -> None:
    channel, api, tracker, place = tracked
    file = place / "NOTES/pm/a.md"
    file.write_text(header(labels="pm:flaky-test"))
    await commit(channel)
    file.write_text(header(came_from="279", labels="pm:flaky-test"))
    await commit(channel)
    file.write_text(header(came_from="279", labels="pm:flaky-test") + "\nReworded.\n")
    await commit(channel)

    assert tracker.asked == [(281, "pm:flaky-test"), (279, "pm:flaky-test")]
    assert len(told(api)) == 2  # the third had nothing new to say


async def test_the_project_s_own_field_names_are_the_ones_read(tracked) -> None:
    channel, _, tracker, place = tracked
    found = channel._repositories["alpha-engine"]
    channel._repositories["alpha-engine"] = replace(
        found,
        post_mortems=PostMortems("NOTES/pm", header=PostMortemHeader("task", "caused-by", "kind")),
    )
    (place / "NOTES/pm/a.md").write_text("---\ntask: 281\ncaused-by: 279\nkind: pm:a\n---\n")

    await commit(channel)

    assert tracker.asked == [(281, "pm:a"), (279, "pm:a")]


async def test_a_tracker_that_never_answers_holds_nothing_up(tracked, monkeypatch) -> None:
    channel, api, tracker, place = tracked
    asked = asyncio.Event()

    async def silent(number: int):
        asked.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(tracker, "task", silent)
    (place / "NOTES/pm/a.md").write_text(header(labels="pm:flaky-test"))
    await deliver(channel, typed("/commit"))

    await channel._handle_callback(press(only_handle(channel), commit_card.MAKE))
    # Still being asked, and the answer to the tap is over.
    await asyncio.wait_for(asked.wait(), timeout=10)
    assert any("post-mortems" in waiting.get_name() for waiting in channel._sending)

    assert git(place, "status", "--porcelain") == ""
    assert any("<b>Committed</b>" in one["text"] for one in api.sent)
    for waiting in list(channel._sending):
        waiting.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await waiting


async def test_a_label_not_in_the_list_is_put_on_and_only_the_log_says_so(tracked, caplog) -> None:
    channel, api, tracker, place = tracked
    (place / "NOTES/pm/a.md").write_text(header(labels="pm:flaky-test, pm:new-kind"))

    with caplog.at_level(logging.INFO):
        await commit(channel)

    assert tracker.asked == [(281, "pm:flaky-test"), (281, "pm:new-kind")]
    assert "not in `post_mortems: labels:`: pm:new-kind" in caplog.text
    assert told(api) == [
        "\U0001f3f7 <b>Post-mortem</b> <code>a.md</code>\n"
        "alpha-engine#281: <b>pm:flaky-test, pm:new-kind</b>"
    ]


async def test_a_header_that_is_missing_bothers_nobody(tracked, caplog) -> None:
    channel, api, tracker, place = tracked
    (place / "NOTES/pm/a.md").write_text("# Production is down\n")

    with caplog.at_level(logging.INFO):
        await commit(channel)

    assert git(place, "status", "--porcelain") == ""
    assert "it has no header, so it labels nothing" in caplog.text
    assert (tracker.asked, told(api)) == ([], [])


async def test_a_project_without_a_list_expects_nothing(tracked, caplog) -> None:
    channel, _, tracker, place = tracked
    found = channel._repositories["alpha-engine"]
    channel._repositories["alpha-engine"] = replace(found, post_mortems=PostMortems("NOTES/pm"))
    (place / "NOTES/pm/a.md").write_text(header(labels="pm:new-kind"))

    with caplog.at_level(logging.INFO):
        await commit(channel)

    assert tracker.asked == [(281, "pm:new-kind")]
    assert "nothing wrong with it" in caplog.text


async def test_many_at_once_are_said_in_few_messages(tracked) -> None:
    """Completing the old ones brings in every one of them in one commit."""
    channel, api, tracker, place = tracked
    for n in range(80):
        tracker.tasks[1000 + n] = ()
        (place / f"NOTES/pm/{n:02}-something-that-went-wrong.md").write_text(
            header(work=f"alpha-engine#{1000 + n}", labels="pm:flaky-test")
        )

    await commit(channel)

    messages = told(api)
    assert len(tracker.asked) == 80
    assert len(messages) <= 4
    assert max(len(one) for one in messages) <= 3500
    assert sum(one.count("Post-mortem") for one in messages) == 80


async def test_a_task_that_is_not_there_does_not_stop_the_others(tracked, caplog) -> None:
    channel, api, tracker, place = tracked
    (place / "NOTES/pm/a.md").write_text(
        header(work="alpha-engine#99999", came_from="alpha-engine#279", labels="pm:flaky-test")
    )

    with caplog.at_level(logging.INFO):
        await commit(channel)

    assert tracker.asked == [(279, "pm:flaky-test")]
    assert "alpha-engine#99999: GitLab has no such project or issue." in caplog.text
    assert "99999" not in told(api)[0]


async def test_what_was_committed_is_read_and_not_what_is_there_by_then(tracked) -> None:
    channel, _, tracker, place = tracked
    (place / "NOTES/pm/a.md").write_text(header(labels="pm:flaky-test"))
    git(place, "add", ".")
    git(place, "commit", "-qm", "one")
    (place / "NOTES/pm/a.md").write_text(header(labels="pm:half-written"))
    found = channel._repositories["alpha-engine"]

    await channel._label_from_post_mortems(found, place, "HEAD", "-100777", None)

    assert tracker.asked == [(281, "pm:flaky-test")]


async def test_a_commit_that_touches_none_asks_the_tracker_nothing(tracked, monkeypatch) -> None:
    channel, api, tracker, place = tracked
    monkeypatch.setattr(task_tracker, "build", lambda *a, **k: pytest.fail("nothing to reach for"))
    (place / "seed.txt").write_text("b\n")
    (place / "NOTES/pm/TEMPLATE.md").write_text(header(labels="pm:a, pm:b"))
    (place / "NOTES/other.md").write_text(header(labels="pm:elsewhere"))

    await commit(channel)

    assert tracker.asked == []
    assert told(api) == []


async def test_a_deleted_post_mortem_is_left_alone(tracked) -> None:
    channel, api, tracker, place = tracked
    file = place / "NOTES/pm/a.md"
    file.write_text(header(labels="pm:flaky-test"))
    git(place, "add", ".")
    git(place, "commit", "-qm", "one")
    file.unlink()

    await commit(channel)

    assert commits.brought_in(place, "HEAD", "NOTES/pm") == []
    assert (tracker.asked, told(api)) == ([], [])


async def test_a_project_that_names_no_directory_reads_none(tracked) -> None:
    channel, api, tracker, place = tracked
    found = channel._repositories["alpha-engine"]
    channel._repositories["alpha-engine"] = replace(found, post_mortems=None)
    (place / "NOTES/pm/a.md").write_text(header(labels="pm:flaky-test"))

    await commit(channel)

    assert (tracker.asked, told(api)) == ([], [])


async def test_no_token_is_in_the_log_and_the_commit_stands(tracked, monkeypatch, caplog) -> None:
    channel, api, _, place = tracked

    def refuse(*args, **kwargs):
        raise task_tracker.ForgeError("HALYARD_GITLAB_TOKEN is not set.")

    monkeypatch.setattr(task_tracker, "build", refuse)
    (place / "NOTES/pm/a.md").write_text(header(labels="pm:flaky-test"))

    with caplog.at_level(logging.INFO):
        await commit(channel)

    assert "HALYARD_GITLAB_TOKEN is not set." in caplog.text
    assert told(api) == []
    assert git(place, "status", "--porcelain") == ""


def test_the_first_commit_of_a_repository_is_read_too(tmp_path: Path) -> None:
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "config", "user.email", "t@example.com")
    git(tmp_path, "config", "user.name", "Tester")
    (tmp_path / "pm").mkdir()
    (tmp_path / "pm/a.md").write_text("one\n")
    (tmp_path / "b.md").write_text("two\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "first")

    assert commits.brought_in(tmp_path, "HEAD", "pm") == [("pm/a.md", "one\n")]
