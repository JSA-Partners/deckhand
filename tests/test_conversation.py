from __future__ import annotations

import io
import json
from collections.abc import Callable
from pathlib import Path

import pytest

from deckhand import answers, planning, queue, standing, status, watch
from deckhand.records import Record
from deckhand.steps.captain import Captain
from deckhand.steps.feature import Feature
from deckhand.steps.hook import Hook
from deckhand.steps.watch import Watch
from deckhand.store.fake import FakeStore
from tests.shell import Shell
from tests.test_captain_flow import Flow
from tests.test_feature_approval import approved, load, setup
from tests.test_feature_items import map_everything
from tests.test_queue import ME, asked
from tests.test_step_hand import TEAM, clone, state
from tests.test_step_watch import passes

__all__ = ["clone", "state"]


@pytest.fixture(autouse=True)
def as_captain(clone: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DECKHAND_ROLE", "captain")


# The engine, the captain's watcher, its hooks and its commands over one store, as a live session runs them.
class Plan:
    def __init__(self, store: FakeStore, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        self.store, self.flow = store, Flow(store)
        self.monkeypatch, self.capsys = monkeypatch, capsys
        self.flow.turn()
        self.flow.turn()

    def hook(self, action: str, **sent: str) -> str:
        self.capsys.readouterr()
        self.monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(sent)))
        Hook(captain=Captain(Shell(), clock=self.flow.clock)).apply([action])
        return self.capsys.readouterr().out

    def types(self, prompt: str) -> None:
        self.hook("start", prompt=prompt)

    def plans(self) -> None:
        Captain(clock=self.flow.clock).apply(["hold"])
        Feature(self.store, runner=Shell()).context(TEAM)

    def facts(self) -> dict:
        self.capsys.readouterr()
        Captain(Shell(), clock=self.flow.clock).context(["--json"])
        return json.loads(self.capsys.readouterr().out)

    def printed(self) -> str:
        self.capsys.readouterr()
        Captain(Shell(), clock=self.flow.clock).context([])
        return self.capsys.readouterr().out

    def needs(self) -> list[str]:
        self.flow.turn()
        found = status.read(answers.state_dir())
        assert found is not None
        return [item["kind"] for item in standing.needs(found["items"])]

    # What the watcher prints while each step runs and the engine ticks on.
    def rings(self, *steps: Callable[[], None]) -> list[str]:
        self.capsys.readouterr()
        acts = {}
        for n in range(1, 3 * len(steps) + 6):
            step = steps[(n - 2) // 3] if n >= 2 and (n - 2) % 3 == 0 and (n - 2) // 3 < len(steps) else None

            def act(step: Callable[[], None] | None = step) -> None:
                if step is not None:
                    step()
                self.flow.turn()

            acts[n] = act
        said: list[str] = []
        self.monkeypatch.setattr("deckhand.steps.watch._say", said.extend)
        with pytest.raises(StopIteration):
            Watch(sleep=passes(acts, max(acts)), clock=self.flow.clock).apply(["captain"])
        return said


@pytest.fixture
def planned(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Callable[..., Plan]:
    def build(unsaved: tuple[str, ...] = ("Invariants",)) -> Plan:
        store = setup(unsaved=unsaved)
        if len(unsaved) < 2:
            map_everything(store)
        return Plan(store, monkeypatch, capsys)

    return build


def test_a_plan_shown_to_the_person_neither_rings_nor_is_offered_until_they_write(planned):
    plan = planned(("Contract", "Invariants"))

    def save() -> None:
        planning.save_section(plan.store, load(plan.store), "Contract", "POST /orders returns 201.", True)

    turn = (lambda: plan.types("Let us plan Alpha."), plan.plans, save, lambda: plan.hook("stop"))
    assert plan.rings(*turn) == []
    facts = plan.facts()
    assert (facts["top"], facts["own"]) == (None, None)
    assert plan.needs() == ["planning"]
    assert "with the person: the plan of Alpha" in plan.printed()

    assert plan.rings(lambda: plan.types("Make it smaller."), lambda: plan.hook("stop")) == []
    assert plan.needs() == ["planning"]


def test_the_plan_waits_on_the_person_only_between_their_messages(planned):
    plan = planned()
    plan.plans()
    assert plan.needs() == []
    plan.hook("stop")
    assert plan.needs() == ["planning"]
    plan.types("<task-notification>a review finished</task-notification>")
    assert plan.needs() == ["planning"]
    plan.types("Yes, that is it.")
    assert plan.needs() == []


def test_a_question_still_rings_and_does_not_bring_the_plan_along(planned):
    plan = planned()
    plan.plans()
    plan.hook("stop")
    plan.flow.turn()

    def ask() -> None:
        plan.store.assign("s1", ME)
        asked(plan.store, "s1")

    assert plan.rings(ask) == [watch.QUEUE]
    facts = plan.facts()
    assert facts["top"]["next"][0].startswith("decide context question ")
    assert facts["own"] is None


def test_a_captain_started_again_is_shown_the_plan_to_ask_about(planned):
    plan = planned()
    plan.plans()
    plan.flow.turn()
    shown = plan.hook("session", source="startup")
    assert "with the person: the plan of Alpha" in shown and "/deckhand:feature" in shown
    assert "next:" not in shown
    plan.types("/deckhand:captain")
    plan.hook("stop")
    assert plan.needs() == ["planning"]


def test_planning_nobody_has_talked_about_is_still_the_captains_next_item(planned):
    plan = planned()
    assert plan.facts()["top"]["next"] == [queue.FEATURE_SKILL]


def test_an_approval_ends_the_conversation(planned):
    plan = planned(())
    plan.plans()
    plan.hook("stop")
    plan.flow.turn()
    assert plan.facts()["top"] is None
    approved(plan.store)
    plan.store.set_issue_text("s2", "Receipts by email", "Outcome: a receipt is sent.")
    assert load(plan.store).reapproval_due
    plan.flow.turn()
    assert plan.facts()["top"]["next"] == [queue.FEATURE_SKILL]


def test_a_draft_that_lands_for_a_talked_plan_still_rings_once(planned):
    plan = planned()
    plan.plans()
    plan.hook("stop")
    plan.flow.turn()

    def land() -> None:
        plan.store.put_record("s1", Record(queue.DRAFT, "s1", "d1", "agent:draft", {}))

    assert plan.rings(land) == [watch.DRAFT]
    assert plan.facts()["top"] is None


def test_another_features_planning_is_still_the_next_item(planned):
    plan = planned()
    plan.plans()
    plan.hook("stop")
    plan.flow.turn()
    found = status.read(answers.state_dir())
    [talked] = found["items"]
    assert talked["lines"] == ["the plan waits for your words", "the Invariants section is not saved"]
    other = talked | {"key": "k2", "ref": "Beta", "state": queue.PLANNING, "talked": False}
    assert standing.asked([talked, other]) == other
    assert standing.behind([talked, other], {"state": queue.ASKS}) == other
