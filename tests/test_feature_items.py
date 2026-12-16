from __future__ import annotations

from pathlib import Path

from deckhand import answers, asks, crew, feature_items, features, fleet, queue, review_gaps, spikes, stalls
from deckhand.fleet import Fleet, Session
from deckhand.records import iso
from deckhand.store.fake import FakeStore
from tests.test_clock import started
from tests.test_crew import BEA, CY, joined, owned
from tests.test_feature_approval import expect, load, mapped, reviewed, setup
from tests.test_queue import ME, QUESTION, Clock, alpha, asked, asked_spike, hand, kinds, spiked, waiting
from tests.test_sections import saved, spike_fact
from tests.test_step_build import state

UNDECIDED = "ACME-2: decision item Send receipts by email is not decided"
WRITING = "ACME-1: its draft is being written"
STOPPED = (hand("ACME-1", "failed", None),)
WORKING = (hand("ACME-1", "working", "busy"),)


def lines(store: FakeStore, me: str) -> list[list[str]]:
    feature = load(store)
    found = feature_items.items(
        store, "ACME", feature, Fleet([], ""), ({}, {}), frozenset(), frozenset(), crew.role(feature, me)
    )
    return [item.lines for item in found]


def test_an_open_decision_item_reaches_every_crew_member():
    store = owned()
    joined(store, BEA)
    expect(store, "s2", "receipts", "Send receipts by email")
    assert features.replanning(load(store))
    assert [lines(store, who) for who in (ME, BEA, CY)] == [[[UNDECIDED]], [[UNDECIDED]], []]


def test_the_approval_item_reaches_every_crew_member():
    store = owned()
    joined(store, BEA)
    store.set_issue_text("s2", "Receipts by email", "Outcome: a receipt is sent.")
    reviewed(store)
    assert [lines(store, who) for who in (ME, BEA, CY)] == [[[queue.REAPPROVE]], [[queue.REAPPROVE]], []]


def test_a_feature_with_no_owner_gives_everyone_its_approval_item():
    store = owned(lead=None)
    store.set_issue_text("s2", "Receipts by email", "Outcome: a receipt is sent.")
    reviewed(store)
    assert lines(store, CY) == lines(store, ME) == [[queue.REAPPROVE]]


def test_the_planning_item_ages_from_the_clock():
    store = setup()
    started(store, "2026-11-30T09:15:00Z")
    feature = load(store)
    found = feature_items.items(store, "ACME", feature, Fleet([], ""), ({}, {}), frozenset(), frozenset(), crew.PLANS)
    [planning] = [i for i in found if i.kind == "planning"]
    assert planning.at == "2026-11-30T09:15:00Z"


def drafting(*refs: str, unsaved: tuple[str, ...] = ()) -> FakeStore:
    store = setup(FakeStore(now=Clock()), unsaved)
    reviewed(store)
    for story in ("s1", "s2"):
        mapped(store, story)
        store.assign(story, ME)
    for story in refs:
        held = features.story(store, load(store), f"ACME-{story[1:]}")
        store.put_record(story, asks.hand_start(held, store.records(story), queue.DRAFT_HAND))
    return store


def planning_lines(found: list[queue.Item]) -> list[str]:
    return [line for i in found if i.kind == "planning" for line in i.lines]


def test_a_planning_item_that_only_waits_on_a_draft_hand_tops_the_queue_while_the_hand_works():
    found = waiting(drafting("s1"), sessions=WORKING)
    assert kinds(found) == [("planning", 3, "Alpha")]
    assert planning_lines(found) == ["planning", WRITING]


def test_a_stalled_draft_hand_tops_the_planning_item_that_waits_on_it():
    found = waiting(drafting("s1"), sessions=STOPPED)
    assert [i.kind for i in found] == [stalls.STALLED, "planning"]
    assert (found[0].state, found[0].next) == (queue.PLANNING, ["ask apply ACME-1 --say --file ANSWER.md"])
    assert planning_lines(found) == ["ACME-1: its draft waits on its stalled item"]


def test_a_draft_hands_question_tops_the_planning_item_that_waits_on_it():
    store = drafting("s1")
    asked(store, "s1")
    found = waiting(store, sessions=WORKING)
    assert [i.kind for i in found] == [asks.ANSWER, "planning"]
    assert planning_lines(found) == ["ACME-1: its draft waits on its question item"]


def test_a_stalled_draft_hand_behind_another_drafting_story_still_tops_the_planning_item():
    found = waiting(drafting("s1", "s2"), sessions=(*STOPPED, hand("ACME-2", "working", "busy")))
    assert [i.kind for i in found] == [stalls.STALLED, "planning"]
    assert "ACME-1: its draft waits on its stalled item" in planning_lines(found)


def test_a_planning_gap_the_person_can_act_on_still_ranks_above_a_stalled_draft_hand():
    found = waiting(drafting("s1", unsaved=("Invariants",)), sessions=STOPPED)
    assert [i.kind for i in found] == ["planning", stalls.STALLED]
    assert planning_lines(found) == ["planning", "the Invariants section is not saved"]


SINCE = 1795000000000
__all__ = ["state"]


def blocked_spike(state: Path, building: bool, waiting_for: str | None, gaps: list[dict] | None = None):
    from deckhand.store.local import default_path
    from deckhand.store.state import LocalState

    store = alpha(planning=not building)
    key = spikes.key(features.open_feature(store, "ACME").project["id"], QUESTION)
    asked_spike(state, key)
    if gaps is not None:
        with LocalState(default_path()) as rows:
            rows.put(f"spike-gap:{key}", gaps)
    session = Session("id-s", fleet.spike_name(key), "sid", "/w", iso(SINCE), "blocked", "waiting", waiting_for)
    return key, waiting(store, sessions=(session,))


def test_a_spike_blocked_on_a_prompt_is_needs_you_after_the_story_map_exists(state: Path):
    key, found = blocked_spike(state, False, "permission")
    [item] = [i for i in found if i.kind == queue.PROMPT]
    assert item.ref == key and item.lines == ["the unnamed spike waits on a permission prompt", "claude attach id-s"]
    spikes.save_name(answers.state_dir(), key, "Queue order")
    _, found = blocked_spike(state, False, "permission")
    [item] = [i for i in found if i.kind == queue.PROMPT]
    assert item.title == "the Queue order spike"
    assert item.lines[0] == "the Queue order spike waits on a permission prompt"


def test_a_spike_prompt_shows_while_the_feature_builds(state: Path):
    key, found = blocked_spike(state, True, fleet.PERMISSION)
    assert [i.kind for i in found if i.ref == key] == [queue.PROMPT]


def test_a_blocked_spike_with_a_fresh_permission_gap_is_a_prompt_without_waiting_for(state: Path):
    gap = {"event": "PermissionRequest", "tool": "Bash", "command": "ls", "reason": "", "at": iso(SINCE + 1000)}
    key, found = blocked_spike(state, False, None, [gap])
    assert [i.kind for i in found if i.ref == key] == [queue.PROMPT]


def test_a_gap_older_than_the_spikes_turn_is_no_prompt(state: Path):
    gap = {"event": "PermissionRequest", "tool": "Bash", "command": "ls", "reason": "", "at": iso(SINCE - 60000)}
    _, found = blocked_spike(state, False, None, [gap])
    assert [i for i in found if i.kind == queue.PROMPT] == []


def test_a_gap_that_landed_just_before_the_block_was_read_is_a_prompt(state: Path):
    gap = {"event": "PermissionRequest", "tool": "Bash", "command": "ls", "reason": "", "at": iso(SINCE - 10000)}
    key, found = blocked_spike(state, False, None, [gap])
    assert [i.kind for i in found if i.ref == key] == [queue.PROMPT]


def test_a_gap_entry_without_a_time_is_no_prompt(state: Path):
    gap = {"event": "PermissionRequest", "tool": "Bash", "command": "ls", "reason": ""}
    _, found = blocked_spike(state, False, None, [gap])
    assert [i for i in found if i.kind == queue.PROMPT] == []


def test_a_prompting_spike_is_never_also_stalled(state: Path):
    from deckhand.store.local import default_path
    from deckhand.store.state import LocalState

    gap = {"event": "PermissionRequest", "tool": "Bash", "command": "ls", "reason": "", "at": iso(SINCE + 1000)}
    store, _, key = spiked(state)
    feature = features.open_feature(store, "ACME")
    with LocalState(default_path()) as rows:
        rows.put(f"spike-gap:{key}", [gap])
    session = Session("id-s", fleet.spike_name(key), "sid", "/w", iso(SINCE), "blocked", "waiting", None)
    found = feature_items.items(
        store, "ACME", feature, Fleet([session]), ({key: 1}, {}), frozenset({key}), frozenset(), crew.PLANS
    )
    assert [i.kind for i in found if i.ref == key] == [queue.PROMPT]


def map_everything(store: FakeStore) -> None:
    reviewed(store)
    for story in ("s1", "s2"):
        mapped(store, story)


def planning_items(store: FakeStore) -> list[queue.Item]:
    feature = load(store)
    found = feature_items.items(store, "ACME", feature, Fleet([], ""), ({}, {}), frozenset(), frozenset(), crew.PLANS)
    return [i for i in found if i.kind == "planning"]


def test_a_feature_waiting_only_on_a_spike_is_waiting_not_needs_you():
    store = setup()
    map_everything(store)
    saved(store, load(store), "Facts", spike_fact("CORS"))
    spikes.save_name(answers.state_dir(), "CORS", "CORS")
    found = planning_items(store)
    assert [(i.kind, i.state, i.lines[0]) for i in found] == [
        ("planning", queue.WAITING, "planning, waiting on the CORS spike")
    ]


def test_an_unsaved_section_is_the_captains_planning_not_needs_you():
    store = setup(unsaved=("Invariants",))
    map_everything(store)
    [planning] = planning_items(store)
    assert planning.state == queue.PLANNING
    assert planning.lines == ["planning", "the Invariants section is not saved"]


def test_an_open_decision_item_is_needs_you():
    store = owned()
    expect(store, "s2", "receipts", "Send receipts by email")
    [item] = planning_items(store)
    assert (item.state, item.lines) == (queue.ASKS, [UNDECIDED])


def test_the_approval_item_is_needs_you():
    store = setup()
    map_everything(store)
    [item] = planning_items(store)
    assert (item.state, item.lines) == (queue.ASKS, [queue.READY])


def test_a_lean_choice_left_open_is_needs_you():
    store = setup()
    map_everything(store)
    mapped(store, "s1", algorithm=True)
    [item] = planning_items(store)
    assert (item.state, item.lines) == (queue.ASKS, ["ACME-1: whether to prove it in Lean is not decided"])


def test_an_open_decision_item_tops_an_unsaved_section():
    store = setup(unsaved=("Invariants",))
    map_everything(store)
    expect(store, "s2", "receipts", "Send receipts by email")
    [item] = planning_items(store)
    assert (item.state, item.lines) == (queue.ASKS, [UNDECIDED])


def test_an_answered_spike_to_read_is_planning(state: Path):
    store, project, key = spiked(state)
    store.put_document(spikes.answer_id(project, key), project, f"Spike: {QUESTION}", "Yes.")
    feature = features.open_feature(store, "ACME")
    found = feature_items.items(store, "ACME", feature, Fleet([], ""), ({}, {}), frozenset(), frozenset(), crew.PLANS)
    [item] = [i for i in found if i.kind == queue.SPIKE]
    assert item.state == queue.PLANNING


def test_a_planning_line_behind_a_hands_question_is_waiting():
    store = drafting("s1")
    asked(store, "s1")
    found = waiting(store, sessions=WORKING)
    [item] = [i for i in found if i.kind == "planning"]
    assert (item.state, item.lines) == (queue.WAITING, ["ACME-1: its draft waits on its question item"])


def test_a_feature_review_not_run_is_the_captains_planning_not_approval():
    store = setup()
    for story in ("s1", "s2"):
        mapped(store, story)
    [item] = planning_items(store)
    assert (item.state, item.lines) == (queue.PLANNING, ["planning", review_gaps.NOT_RUN])


def test_a_blocked_spike_with_a_fresh_prompt_notification_is_a_prompt(state: Path):
    note = {"event": "Notification", "tool": "", "command": "", "reason": "network", "at": iso(SINCE + 1000)}
    key, found = blocked_spike(state, False, None, [note])
    assert [i.kind for i in found if i.ref == key] == [queue.PROMPT]
