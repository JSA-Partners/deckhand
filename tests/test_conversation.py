from __future__ import annotations

import io
import json
from collections.abc import Callable
from functools import partial
from pathlib import Path

import pytest

from deckhand import (
    answers,
    approval,
    conversation,
    features,
    later,
    planning,
    queue,
    standing,
    status,
    versions,
    watch,
)
from deckhand.records import Record
from deckhand.steps.captain import SAY, Captain
from deckhand.steps.decide import Decide
from deckhand.steps.feature import Feature
from deckhand.steps.hook import Hook
from deckhand.steps.plan import Plan as Plans
from deckhand.steps.watch import Watch
from deckhand.store.fake import FakeStore
from deckhand.store.local import default_path
from deckhand.store.state import LocalState
from deckhand.watch import Seen
from tests.shell import Shell
from tests.test_captain_flow import Flow
from tests.test_feature_approval import P1, approve_everything, approved, load, mapped, reviewed, setup, taken
from tests.test_feature_items import map_everything
from tests.test_features import opened_feature
from tests.test_queue import ME, asked
from tests.test_step_decide import record_answer
from tests.test_step_hand import TEAM, clone, state
from tests.test_step_watch import passes
from tests.test_watch import T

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
    shown = plan.printed()
    assert "with the person: the plan of Alpha, at: the Invariants section is not saved;" in shown
    assert "next:" not in shown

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


def test_a_talked_plan_ready_for_approval_is_shown_with_its_next_step_and_never_rings(planned):
    plan = planned(())
    for story in ("s1", "s2"):
        taken(plan.store, story)
    reviewed(plan.store)
    plan.plans()
    assert plan.rings(lambda: plan.hook("stop")) == []
    shown = plan.printed()
    assert f"with the person: the plan of Alpha, at: {queue.READY};" in shown
    assert "\nnext: /deckhand:feature\n" in shown
    assert plan.facts()["top"] is None
    [item] = status.read(answers.state_dir())["items"]
    with LocalState(default_path()) as rows:
        rows.put(f"{later.ITEM}{item['key']}", {"at": "2026-11-24T09:00:00.000Z"})
    shown = plan.printed()
    assert f"at: {queue.READY};" in shown
    assert "next: /deckhand:feature" not in shown


def test_an_approval_answered_change_is_not_offered_again_until_the_person_writes(planned):
    plan = planned(())
    for story in ("s1", "s2"):
        taken(plan.store, story)
    reviewed(plan.store)
    plan.plans()
    plan.flow.turn()
    plan.capsys.readouterr()
    Decide(plan.store).context(["feature-approval", P1, *TEAM, "--json"])
    shown = json.loads(plan.capsys.readouterr().out)
    record_answer(answers.state_dir(), shown["tool_input"]["questions"][0], "Change")
    Decide(plan.store).apply([shown["nonce"], *TEAM])
    plan.hook("stop")
    plan.flow.turn()
    assert "next: /deckhand:feature" not in plan.printed()
    plan.types("Name the story Checkout.")
    plan.flow.turn()
    assert "\nnext: /deckhand:feature\n" in plan.printed()


def add_story(store: FakeStore, labels: tuple[str, ...] = ("widgets",), tier: str = "") -> None:
    store.create_issue("s3", "ACME", "Refunds", "Outcome: a refund is paid.", P1, list(labels))
    store.put_record("s3", Record(versions.ADDED, "refunds", "1", versions.MAP_AUTHOR, {versions.LATE: True}))
    if tier:
        mapped(store, "s3", tier, "stateDiagram-v2\n  [*] --> Paid")


def change_contract(store: FakeStore) -> None:
    planning.save_section(store, load(store), "Contract", "POST /orders returns 202.", True)


def reshape_with_a_draft(store: FakeStore) -> None:
    store.create_issue("s4", "ACME", "Receipts", "Outcome: a receipt is sent.", P1, ["widgets"])
    mapped(store, "s4")
    store.put_record("s4", Record(queue.DRAFT, "s4", "d1", "agent:draft", {}))


def captains_gaps(store: FakeStore) -> list[str]:
    feature = load(store)
    if feature.reapproval_due:
        return approval.split(store, "ACME", feature).planning
    return [line for s in feature.live for state, line in approval.added_gaps(feature, s) if state == queue.PLANNING]


# Every way an approved feature hands the captain work again, through the captain's whole turn and a restart.
@pytest.mark.parametrize(
    "change",
    [add_story, partial(add_story, tier="concurrency"), change_contract, reshape_with_a_draft],
    ids=["no tier", "no model", "contract", "draft"],
)
def test_no_planning_gap_of_an_approved_feature_is_ever_silent(planned, change):
    plan = planned(())
    approve_everything(plan.store)
    plan.flow.turn()

    def captains() -> None:
        gaps = captains_gaps(plan.store)
        assert gaps and plan.facts()["top"]["lines"][-1] in gaps

    assert plan.rings(lambda: change(plan.store)) == [watch.PLANNING]
    captains()
    assert plan.rings(plan.plans, lambda: plan.hook("stop")) == []
    captains()
    plan.hook("session", source="startup")
    plan.flow.turn()
    captains()


def test_the_approval_of_a_replan_stays_with_the_person(planned):
    plan = planned(())
    approve_everything(plan.store)
    change_contract(plan.store)
    reviewed(plan.store)
    plan.plans()
    assert plan.rings(lambda: plan.hook("stop")) == []
    facts = plan.facts()
    assert facts["top"] is None and facts["talked"][0]["at"] == queue.REAPPROVE


def test_a_question_found_while_replanning_stays_with_the_person(planned):
    plan = planned(())
    approve_everything(plan.store)

    def save() -> None:
        change_contract(plan.store)
        item = {"item": "Keep emails", "customer_data": True}
        plan.store.put_record("s2", Record("stub", "receipts", "1", "agent:stories", {"decisions": [item]}))

    assert plan.rings(plan.plans, save, plan.plans, lambda: plan.hook("stop")) == []
    facts = plan.facts()
    assert facts["top"] is None and "Keep emails has no answer" in facts["talked"][0]["at"]


def test_a_story_with_no_clone_here_is_told_once_with_what_to_do(planned):
    plan = planned(())
    approve_everything(plan.store)
    plan.flow.turn()

    def add() -> None:
        add_story(plan.store, ("gadgets",), "none")

    [rung] = plan.rings(add)
    assert "ACME-3 cannot start: this machine has no clone of gadgets" in rung and "/deckhand:setup" in rung
    assert "no clone of gadgets" in plan.printed()
    assert "no clone of gadgets; " not in plan.printed().partition(SAY)[2]
    assert plan.rings(lambda: plan.hook("stop")) == []


def test_a_planning_command_on_an_approved_feature_keeps_an_added_story_the_captains_work(planned):
    plan = planned(())
    approve_everything(plan.store)
    Plans(plan.store).context(TEAM)
    plan.store.create_issue("s3", "ACME", "Refunds", "Outcome: a refund is paid.", P1, ["widgets"])
    plan.store.put_record("s3", Record(versions.ADDED, "refunds", "1", versions.MAP_AUTHOR, {versions.LATE: True}))
    plan.flow.turn()
    plan.flow.turn()
    facts = plan.facts()
    assert facts["top"]["lines"] == ["ACME-3: the story map gives no tier; save the map again"]
    assert facts["talked"] == []


def test_a_talked_plan_rings_once_when_linear_answers_again(planned):
    plan = planned()
    plan.plans()
    plan.hook("stop")
    plan.flow.turn()
    good = plan.flow.turn

    def turn(up: bool) -> None:
        good()
        if not up:
            with LocalState(default_path()) as rows:
                status.put(rows, status.stale(status.get(rows), "2026-11-24T09:00:00.000Z", "unreachable"))

    def run(*ups: bool) -> list[str]:
        steps = {n: partial(turn, up) for n, up in enumerate(ups, start=1)}
        said: list[str] = []
        plan.monkeypatch.setattr("deckhand.steps.watch._say", said.extend)
        with pytest.raises(StopIteration):
            Watch(sleep=passes(steps, len(ups)), clock=plan.flow.clock).apply(["captain"])
        return said

    assert run(True, False, True, True, False, True, True) == [watch.ANSWERS]


def test_a_second_outage_after_the_person_wrote_rings_again():
    seen, rung = Seen("", True, 0, T), []
    for n, (stale, talked) in enumerate([(True, "a"), (False, "a"), (False, "b"), (True, "a"), (False, "a")], start=1):
        seen, lines = watch.captain(seen, "", False, T + n, T + n, stale=stale, talked=talked)
        rung += lines
    assert rung == [watch.ANSWERS, watch.ANSWERS]


def test_a_save_that_voids_the_approval_leaves_its_review_as_the_captains_work(planned, tmp_path):
    plan = planned(())
    approve_everything(plan.store)
    path = tmp_path / "contract.md"
    path.write_text("POST /orders returns 202.")
    turn = (
        lambda: plan.types("Return 202 instead."),
        lambda: Captain(clock=plan.flow.clock).apply(["hold"]),
        lambda: Plans(plan.store).apply(["Contract", *TEAM, "--drafted", "--file", str(path)]),
        lambda: plan.hook("stop"),
    )
    assert plan.rings(*turn) == [watch.PLANNING]
    assert load(plan.store).reapproval_due
    facts = plan.facts()
    assert facts["talked"] == [] and "review" in facts["top"]["lines"][-1]


def test_a_feature_being_built_leaves_the_one_plan_to_the_talk(planned):
    plan = planned(())
    approve_everything(plan.store)
    beta = opened_feature(plan.store, "Beta")
    plan.plans()
    open = {f.project["id"]: conversation.held(f)[0] for f in features.open_features(plan.store, "ACME")[0]}
    assert open == {P1: False, beta: True}
