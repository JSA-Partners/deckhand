from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from deckhand import (
    approval,
    asks,
    chores,
    claims,
    close,
    config,
    crew,
    cuts,
    features,
    fleet,
    implplan,
    mirror,
    ops,
    planning,
    queue,
    reading,
    reassign,
    review_gaps,
    settings,
    signoff,
    spikes,
    stalls,
    wakes,
)
from deckhand.actions import (
    Action,
    Adopt,
    Attach,
    Close,
    ClosePull,
    Flush,
    Launch,
    Leave,
    MarkApproved,
    Post,
    ProjectStatus,
    Remove,
    Resume,
    Stop,
)
from deckhand.idle import IDLE_AFTER, WORKING_IDLE_AFTER
from deckhand.ops import create_id
from deckhand.policy import Policy
from deckhand.reading import Reading
from deckhand.reassign import IN_PROGRESS
from deckhand.reconcile import Facts, mirrors_due, reconcile
from deckhand.records import HAND, Record, content_hash, epoch, iso
from deckhand.slots import reserved
from deckhand.steps.after import After
from deckhand.steps.build import WORKTREE, Build, worktree_branch
from deckhand.steps.decide import Decide
from deckhand.steps.draft import Draft
from deckhand.steps.plan import Plan
from deckhand.steps.review import FeatureReview
from deckhand.steps.stories import Stories
from deckhand.store.fake import FakeStore
from deckhand.store.state import HandRow, Message
from tests.shell import Shell, row
from tests.test_chores import opened_next, released
from tests.test_clock import started as clock_started
from tests.test_crew import joined
from tests.test_cuts import building as cut_building
from tests.test_feature_approval import (
    P1,
    TEAM,
    approve_everything,
    approved,
    load,
    mapped,
    ready_with_an_algorithm_story,
    reapprove,
    setup,
)
from tests.test_feature_approval import approved_while_drafting as drafting_approved
from tests.test_feature_approval import decided as decided_by_person
from tests.test_implplan import manifest, repo
from tests.test_mirror import CONTRACT, mapped_stub, named, signed
from tests.test_queue import asked, summarized, waiting
from tests.test_queue import asked as store_asked
from tests.test_step_after import CHORES
from tests.test_step_build import Shell as GitShell
from tests.test_step_draft import draft_file
from tests.test_step_hand import ME, building, clone, configure, decided, spike_row, state
from tests.test_step_review import answer as answered
from tests.test_step_review import record_round
from tests.test_step_stories import setup as empty_feature

__all__ = ["clone", "repo", "state"]

T = 1795000000.0
BEFORE, AFTER = "2000-01-01T00:00:00.000Z", "2999-01-01T00:00:00.000Z"


def at(seconds: float) -> str:
    return iso(int(seconds * 1000))


def alone() -> FakeStore:
    store = building()
    store.assign("s2", "someone-else")
    return store


def hand_row(
    ref: str = "ACME-1",
    kind: str = queue.STORY_HAND,
    short: str | None = None,
    session: str | None = None,
    restarts: int = 0,
    wanted: str = BEFORE,
    issue: str = "s1",
    turn_ended: str | None = None,
    turn_started: str | None = None,
    turn_failures: int = 0,
    resumed: str | None = None,
) -> HandRow:
    cwd = f"/w/{ref.lower()}"
    name = fleet.hand_name(ref)
    turn = (turn_ended, restarts, turn_started, turn_failures, resumed)
    return HandRow(name, ref, issue, kind, cwd, wanted, short, session, *turn)


# A held hand has taken a turn, so its restart continues its conversation.
def held(ref: str = "ACME-1", **changes: object) -> HandRow:
    return hand_row(ref, **({"short": f"id-{ref}", "session": f"sid-{ref}", "turn_started": BEFORE} | changes))


def mail(seq: int = 1, written: float = T, delivered: str | None = None, hand: str = "hand-ACME-1") -> Message:
    return Message(seq, f"wake:s1:n{seq}", hand, asks.ANSWER, f"body {seq}", at(written), delivered, None)


def facts(
    store: FakeStore,
    *sessions: dict,
    hands: tuple[HandRow, ...] = (),
    pending: tuple[Message, ...] = (),
    now: float = T,
    woke: float = 0.0,
    cap: int = 1,
    me: str | None = ME,
    **rest: object,
) -> Facts:
    read = fleet.sessions(Shell(*sessions))
    current = features.current(store, "ACME")
    seen = {s["id"] for s in current.stories} if current is not None else set()
    alive = frozenset(s.name for s in read.sessions if fleet.alive(s))
    elsewhere = chores.elsewhere(store, "ACME", seen, alive)
    crewed = [current] if current is not None else []
    answered = reading.answered(store, crewed, read)
    read_now = Reading("ACME", current, me, [], {}, [], elsewhere, crewed=crewed, answered=answered)
    rest.setdefault("asked", frozenset(h.ref for h in hands if h.kind == "spike"))
    if "labels" not in rest:
        rest["labels"] = {"ACME": store.repository_labels("ACME")}
    if "clones" not in rest:
        clones = config.local().clones
        rest |= {"clones": clones, "policies": {path: Policy.load(path) for path in clones.values()}}
    return Facts(
        now=now,
        woke=woke,
        read=read,
        hands={h.name: h for h in hands},
        pending=list(pending),
        reading=read_now,
        cap=cap,
        **rest,
    )


def story(store: FakeStore, ref: str) -> dict:
    feature = features.current(store, "ACME")
    assert feature is not None
    return next(s for s in feature.live if s["identifier"] == ref)


def started(store: FakeStore, issue: str = "s1", kind: str = queue.STORY_HAND) -> None:
    data = {"kind": kind, "session": fleet.hand_name(store.issue(issue)["identifier"])}
    store.put_record(issue, Record(asks.HAND_START, issue, "", HAND, data))


def launch(store: FakeStore, clone: Path, ref: str = "ACME-1", restart: bool = False) -> Launch:
    found = story(store, ref)
    return Launch(fleet.hand_name(ref), ref, queue.STORY_HAND, clone, found, ME, restart)


def test_a_failed_fleet_read_does_nothing(clone: Path):
    store = building()
    found = facts(store, cap=2)
    broken = Facts(found.now, found.woke, fleet.sessions(Shell(fleet_fails=True)), {}, [], found.reading, 2)
    assert broken.read.note
    assert reconcile(broken, store) == []


def test_a_chore_on_a_released_feature_gets_a_hand_after_the_next_feature_opens(clone: Path):
    store = released(CHORES[:1])
    opened_next(store)
    alpha = next(s for s in store.project_issues(P1) if s["id"] == "s1")
    found = reconcile(facts(store), store)
    assert found == [Launch("hand-ACME-1", "ACME-1", queue.STORY_HAND, clone, alpha, ME, True)]
    After(store).apply(["ACME-1", "done", "1", "--note", "x", *TEAM])
    idle = row("ACME-1", "idle", "idle")
    assert reconcile(facts(store, idle, hands=(held(),)), store) == [Stop("hand-ACME-1", "id-ACME-1", "finished")]
    store = released(CHORES[:1])
    opened_next(store)
    store.assign("s1", "someone-else")
    assert reconcile(facts(store), store) == []


def test_a_done_story_with_an_open_chore_gets_a_fresh_launch_not_a_resume(clone: Path):
    store = released(CHORES[:1])
    alpha = next(s for s in store.project_issues(P1) if s["id"] == "s1")
    stopped = row("ACME-1", "stopped")
    found = reconcile(facts(store, stopped, hands=(held(),)), store)
    assert found == [Launch("hand-ACME-1", "ACME-1", queue.STORY_HAND, clone, alpha, ME, True)]


def test_when_the_chore_hand_stops_the_items_go_to_the_person(clone: Path):
    store = released()
    beta = opened_next(store)
    started(store)
    sessions = (row("ACME-1", "stopped"), row("ACME-9", "working", "busy"))
    why = {"why": "its hand stopped after the merge", "session": "sid-ACME-1"}
    left = tuple(
        Record(chores.AFTER_PERSON, f"s1:{n}", content_hash(text), "agent:engine", {"n": n, "text": text} | why)
        for n, text in enumerate(CHORES, start=1)
    )
    assert reconcile(facts(store, *sessions, hands=(held(),)), store) == [Leave("hand-ACME-1", "s1", left)]
    for record in left:
        store.put_record("s1", record)
    assert reconcile(facts(store, *sessions, hands=(held(),), cap=2), store) == []
    current = features.current(store, "ACME")
    assert current is not None and current.project["id"] == beta
    elsewhere = chores.elsewhere(store, "ACME", {s["id"] for s in current.stories})
    queued = queue.items(store, "ACME", current, ME, fleet.Fleet([], ""), lambda s: Policy("w"), elsewhere=elsewhere)
    assert [(i.kind, i.ref) for i in queued if i.kind == chores.AFTER] == [(chores.AFTER, "ACME-1")] * 2


def test_a_fresh_chore_hand_listed_before_it_attaches_is_neither_handed_over_nor_removed(clone: Path):
    store = released()
    started(store)
    start = queue.last_start(store.records("s1"))
    assert start is not None
    launched = epoch(start.at)
    old = row("ACME-1", "stopped")
    attaching = row("ACME-1", "working") | {"id": "id-new", "sessionId": "sid-new"}
    fresh = held(short="id-new")
    assert reconcile(facts(store, old, attaching, hands=(fresh,), now=launched + 1), store) == []
    assert reconcile(facts(store, old, hands=(fresh,), now=launched + 1), store) == []
    late = reconcile(facts(store, old, attaching, hands=(fresh,), now=launched + fleet.LAUNCH_GRACE + 1), store)
    assert [type(action).__name__ for action in late] == ["Leave"]


def test_a_chore_launch_with_no_parsed_id_does_not_leave_within_the_grace(clone: Path):
    store = released()
    started(store)
    start = queue.last_start(store.records("s1"))
    assert start is not None
    launched = epoch(start.at)
    fresh = held(short="")
    assert reconcile(facts(store, hands=(fresh,), now=launched + 1), store) == []
    late = reconcile(facts(store, hands=(fresh,), now=launched + fleet.LAUNCH_GRACE + 1), store)
    assert [type(action).__name__ for action in late] == ["Leave"]


def test_an_idle_draft_hand_is_nudged_on_a_story_its_claim_left_unassigned(clone: Path):
    store = drafting_approved()
    store.assign("s2", "someone-else")
    store.relate("s1", "s2")
    claims.claim(store, store.issue("s1"), ME, ME, "acme-1-orders", queue.DRAFT_HAND, 1)
    idle, name = row("ACME-1", "idle", "idle"), frozenset({"hand-ACME-1"})
    hand = held(kind=queue.DRAFT_HAND, turn_ended=at(T - 200))
    found = reconcile(facts(store, idle, hands=(hand,), idle=name), store)
    assert store.issue("s1")["assignee"] is None
    assert [(a.name, a.kind) for a in found if isinstance(a, Post)] == [("hand-ACME-1", wakes.NUDGE)]


def test_an_idle_chore_hand_past_its_nudge_is_stopped(clone: Path):
    store = released(CHORES[:1])
    started(store)
    idle, name = row("ACME-1", "idle", "idle"), frozenset({"hand-ACME-1"})
    first = held(turn_ended=at(T - 200))
    [nudge] = reconcile(facts(store, idle, hands=(first,), idle=name), store)
    assert isinstance(nudge, Post) and nudge.kind == wakes.NUDGE
    nudged = held(turn_ended=at(T - 200), restarts=1)
    found = reconcile(facts(store, idle, hands=(nudged,), idle=name), store)
    assert found == [Stop("hand-ACME-1", "id-ACME-1", "idle")]


def test_a_chore_hand_waiting_on_an_answer_is_held_then_woken(clone: Path):
    stopped = row("ACME-1", "stopped")
    for since_merge in (False, True):
        store = released(CHORES[:1])
        if since_merge:
            started(store)
        asked(store, "s1")
        assert reconcile(facts(store, stopped, hands=(held(),)), store) == []
    qid = asks.question_id("Which queue?")
    data = {"answer": "Redis", "nonce": "n1", "by": ME}
    store.put_record("s1", Record(asks.ANSWER, qid, "v1", "person:session-1", data))
    found = reconcile(facts(store, stopped, hands=(held(),)), store)
    assert [(type(a).__name__, a.kind) for a in found if isinstance(a, Post)] == [("Post", asks.ANSWER)]
    assert len(found) == 1
    woken = reconcile(facts(store, stopped, hands=(held(),), pending=(mail(),)), store)
    assert [type(a).__name__ for a in woken if not isinstance(a, Post)] == ["Resume"]


def test_a_chore_hand_that_left_one_item_and_idles_past_its_nudge_is_stopped(clone: Path):
    store = released()
    left = chores.after_record(chores.AFTER_PERSON, "s1", 1, CHORES[0], {"why": "it needs the vault"})
    store.put_record("s1", left)
    started(store)
    idle = row("ACME-1", "idle", "idle")
    nudged = held(turn_ended=at(T - 200), restarts=1)
    found = reconcile(facts(store, idle, hands=(nudged,), idle=frozenset({"hand-ACME-1"})), store)
    assert found == [Stop("hand-ACME-1", "id-ACME-1", "idle")]


def test_a_chore_hand_of_an_older_feature_is_woken_by_its_answer(clone: Path):
    store = released(CHORES[:1])
    asked(store, "s1")
    opened_next(store)
    stopped = row("ACME-1", "stopped")
    assert reconcile(facts(store, stopped, hands=(held(),)), store) == []
    data = {"answer": "Redis", "nonce": "n1", "by": ME}
    store.put_record("s1", Record(asks.ANSWER, asks.question_id("Which queue?"), "v1", "person:session-1", data))
    found = reconcile(facts(store, stopped, hands=(held(),)), store)
    assert [(a.name, a.kind) for a in found if isinstance(a, Post)] == [("hand-ACME-1", asks.ANSWER)]


def test_an_older_feature_keeps_its_story_map_and_sign_offs_mirrored(clone: Path):
    store = named(released(CHORES[:1]))
    signed(store)
    for story in ("s1", "s2"):
        mapped_stub(store, story, [], [])
    opened_next(store)
    current = features.current(store, "ACME")
    assert current is not None
    [alpha] = chores.elsewhere(store, "ACME", {s["id"] for s in current.stories})
    wanted = mirror.wanted(alpha, "", ME)
    assert {type(a).__name__ for a in wanted} == {"Attach", "PutDocument"}
    contracts = {current.project["id"]: CONTRACT}
    assert reconcile(facts(store, cap=0, contracts=contracts), store) == wanted
    assert reconcile(facts(store, cap=0, contracts=contracts, readable=False), store) == []


def test_the_mirrors_due_are_known_only_from_a_good_read_that_names_me(clone: Path):
    store = named(building())
    signed(store)
    keys = {a.key for a in mirror.wanted(features.load(store, store.project(P1)), CONTRACT, ME)}
    assert mirrors_due(facts(store, contracts={P1: CONTRACT})) == keys
    assert mirrors_due(facts(store, contracts={P1: CONTRACT}, readable=False)) is None
    assert mirrors_due(facts(store, contracts={P1: CONTRACT}, me=None)) is None


def test_a_chore_with_no_clone_here_goes_to_the_person(clone: Path):
    why = {"why": "no clone of its repository on this machine", "session": ""}
    left = tuple(
        Record(chores.AFTER_PERSON, f"s1:{n}", content_hash(text), "agent:engine", {"n": n, "text": text} | why)
        for n, text in enumerate(CHORES, start=1)
    )
    for opened in (False, True):
        store = released()
        if opened:
            opened_next(store)
        assert reconcile(facts(store, clones={}, policies={}), store) == [Leave("hand-ACME-1", "s1", left)]
        assert reconcile(facts(store, clones={}, policies={}, configured=False), store) == []


def test_a_name_busy_with_no_launch_resume_or_stop_takes_no_slot(clone: Path):
    store = building()
    leaving = frozenset({"hand-ACME-9"})
    assert reconcile(facts(store, busy=leaving), store) == [launch(store, clone)]
    assert reconcile(facts(store, busy=leaving, holds=leaving), store) == []


def test_a_free_slot_launches_the_next_story_in_build_order(clone: Path):
    store = building()
    assert reconcile(facts(store), store) == [launch(store, clone)]
    store.relate("s2", "s1")
    reapprove(store)
    assert reconcile(facts(store, cap=2), store) == [launch(store, clone, "ACME-2")]


@pytest.mark.parametrize("state", ["working", "blocked"])
def test_no_slot_no_launch(clone: Path, state: str):
    store = building()
    assert reconcile(facts(store, row("ACME-9", state, "busy")), store) == []


def test_a_story_in_progress_with_no_local_start_is_held_elsewhere(clone: Path):
    store = building()
    store.assign("s1", ME)
    store.set_issue_state("s1", "In Progress")
    assert reconcile(facts(store), store) == [launch(store, clone, "ACME-2")]


def test_a_busy_name_gets_no_action(clone: Path):
    store = building()
    busy = frozenset({"hand-ACME-1"})
    assert reconcile(facts(store, busy=busy, holds=busy), store) == []
    copies = (row("ACME-1", "working", "busy", at=1), row("ACME-1", "working", "busy") | {"id": "id-new"})
    assert reconcile(facts(store, *copies, busy=busy, holds=busy), store) == []


def test_a_wanted_row_with_a_live_session_is_adopted_not_launched(clone: Path):
    store = building()
    live = row("ACME-1", "working", "busy")
    expected = [Adopt("hand-ACME-1", "id-ACME-1", "sid-ACME-1")]
    assert reconcile(facts(store, live, hands=(hand_row(),)), store) == expected
    assert reconcile(facts(store, live, hands=(hand_row(short="id-ACME-1"),)), store) == expected


def test_a_copy_under_one_name_is_removed_and_the_recorded_one_kept(clone: Path):
    store = building()
    old = row("ACME-1", "working", "busy", at=1795000000000)
    new = row("ACME-1", "working", "busy", at=1795000060000) | {"id": "id-new", "sessionId": "sid-new"}
    assert reconcile(facts(store, old, new, hands=(held(),)), store) == [Remove("hand-ACME-1", "id-new")]


def test_with_no_short_and_another_session_recorded_the_newest_copy_is_kept_and_adopted(clone: Path):
    store = building()
    old = row("ACME-1", "working", "busy", at=1795000000000)
    new = row("ACME-1", "working", "busy", at=1795000060000) | {"id": "id-new", "sessionId": "sid-new"}
    unrecorded = facts(store, old, new, hands=(held(short=None, session="sid-other"),))
    newest = [Remove("hand-ACME-1", "id-ACME-1"), Adopt("hand-ACME-1", "id-new", "sid-new")]
    assert reconcile(unrecorded, store) == newest


def test_a_copy_newer_than_a_resumed_hand_not_yet_adopted_is_the_one_removed(clone: Path):
    store = building()
    own = row("ACME-1", "working", "busy", at=1795000000000)
    copy = row("ACME-1", "working", "busy", at=1795000060000) | {"id": "id-new", "sessionId": "sid-new"}
    found = reconcile(facts(store, own, copy, hands=(held(session="sid-before-the-resume"),)), store)
    assert found == [Remove("hand-ACME-1", "id-new"), Adopt("hand-ACME-1", "id-ACME-1", "sid-ACME-1")]


def test_a_hand_resumed_under_a_title_of_its_own_is_neither_resumed_nor_launched_again(clone: Path):
    store = building()
    started(store)
    start = queue.last_start(store.records("s1"))
    assert start is not None
    store.put_record("s1", Record(stalls.STALLED, "s1", start.at, "person:session-1", {"answer": stalls.RESTART}))
    titled = row("ACME-1", "working", "busy") | {"id": "07fc8010", "name": "acme-1 plan", "sessionId": "07fc-uuid"}
    found = facts(store, titled, hands=(held(short="07fc8010", session="07fc-uuid", restarts=2),), pending=(mail(),))
    assert reconcile(replace(found, read=fleet.claimed(found.read, found.hands, "")), store) == []


def test_an_answer_posts_one_keyed_message_with_its_wake_record(clone: Path):
    store = alone()
    store.assign("s1", ME)
    started(store)
    decided(store, "s1", "n1")
    records = store.records("s1")
    due = next(r for r in records if r.kind == asks.ANSWER)
    record = Record(asks.WAKE, "s1", "n1", HAND, {"decision": asks.ANSWER})
    body = wakes.body(story(store, "ACME-1"), [due], records)
    found = reconcile(facts(store, row("ACME-1", "working", "busy"), hands=(held(),)), store)
    assert found == [Post("hand-ACME-1", "wake:s1:n1", asks.ANSWER, body, "s1", record)]
    assert found[0].record is not None and found[0].record.kind == asks.WAKE


def test_an_answer_wakes_my_draft_hand_on_a_story_its_claim_left_unassigned(clone: Path):
    store = drafting_approved()
    store.assign("s2", "someone-else")
    store.relate("s1", "s2")
    claims.claim(store, store.issue("s1"), ME, ME, "acme-1-orders", queue.DRAFT_HAND, 1)
    decided(store, "s1", "n1")
    hands = (held(kind=queue.DRAFT_HAND),)
    found = reconcile(facts(store, row("ACME-1", "working", "busy"), hands=hands), store)
    assert store.issue("s1")["assignee"] is None
    assert [a.key for a in found if isinstance(a, Post)] == ["wake:s1:n1"]


def merged_with_two_open(clone: Path) -> FakeStore:
    store = building()
    store.add_repository_label("ACME", "widgets")
    store.create_issue("s3", "ACME", "Refunds", "Outcome: a refund is paid.", P1, ["widgets"])
    store.set_issue_state("s1", "Done")
    return store


def test_a_sibling_merge_posts_sync_to_each_open_hand_once_keyed(clone: Path):
    store = merged_with_two_open(clone)
    sessions = (row("ACME-2", "working", "busy"), row("ACME-3", "working", "busy"))
    hands = (held("ACME-2", issue="s2"), held("ACME-3", issue="s3"))
    body = wakes.sync_body(story(store, "ACME-1"))
    expected = [
        Post("hand-ACME-2", "sync:s1:hand-ACME-2", wakes.SYNC, body, "s2", None),
        Post("hand-ACME-3", "sync:s1:hand-ACME-3", wakes.SYNC, body, "s3", None),
    ]
    assert reconcile(facts(store, *sessions, hands=hands, cap=2), store) == expected


def test_a_sync_already_posted_is_not_posted_again(clone: Path):
    store = merged_with_two_open(clone)
    sessions = (row("ACME-2", "working", "busy"), row("ACME-3", "working", "busy"))
    hands = (held("ACME-2", issue="s2"), held("ACME-3", issue="s3"))
    posted = frozenset({"sync:s1:hand-ACME-2"})
    found = reconcile(facts(store, *sessions, hands=hands, cap=2, posted=posted), store)
    assert [a.key for a in found if isinstance(a, Post)] == ["sync:s1:hand-ACME-3"]


def test_a_hand_started_after_the_merge_gets_no_sync(clone: Path):
    store = merged_with_two_open(clone)
    sessions = (row("ACME-2", "working", "busy"), row("ACME-3", "working", "busy"))
    hands = (held("ACME-2", issue="s2", wanted=AFTER), held("ACME-3", issue="s3", kind=queue.DRAFT_HAND))
    assert reconcile(facts(store, *sessions, hands=hands, cap=2), store) == []


def test_reconcile_works_from_facts_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def unread(*_: object) -> None:
        raise AssertionError("reconcile read a file")

    monkeypatch.setattr(config, "local", unread)
    monkeypatch.setattr(Policy, "load", unread)
    store = alone()
    clone = tmp_path / "nowhere"
    known = {"clones": {"widgets": clone}, "policies": {clone: Policy("widgets")}}
    assert reconcile(facts(store, **known), store) == [launch(store, clone)]
    started(store)
    assert reconcile(facts(store, row("ACME-1", "stopped"), hands=(held(),), **known), store) == [nudge(store)]


def test_a_session_the_fleet_no_longer_lists_is_launched_anew(clone: Path):
    store = alone()
    started(store)
    found = reconcile(facts(store, hands=(held(session="sid-gone"),)), store)
    assert found == [launch(store, clone, restart=True)]


def fresh_start(store: FakeStore) -> Record:
    newest = max((r.at for r in store.records("s1")), default="")
    return Record(asks.HAND_START, "s1", newest, HAND, {"kind": queue.STORY_HAND, "session": "hand-ACME-1"})


def resume(store: FakeStore, messages: list[Message]) -> Resume:
    text, seqs = wakes.prompt(messages), tuple(m.seq for m in messages)
    return Resume("hand-ACME-1", "sid-ACME-1", "/w/acme-1", text, seqs, fresh_start(store), restart=True)


def test_a_first_stop_with_unacknowledged_mail_is_resumed_once_as_its_restart(clone: Path):
    store = alone()
    store.assign("s1", ME)
    started(store)
    m = mail()
    stopped = row("ACME-1", "stopped")
    [found] = reconcile(facts(store, stopped, hands=(held(),), pending=(m,)), store)
    assert found == resume(store, [m])
    assert isinstance(found, Resume) and found.record is not None
    store.put_record("s1", found.record)
    seen = mail(delivered=at(T))
    assert reconcile(facts(store, stopped, hands=(held(restarts=1),), pending=(seen,)), store) == []
    feature = features.current(store, "ACME")
    read = fleet.sessions(Shell(stopped))
    waiting = queue.items(store, "ACME", feature, ME, read, lambda _: Policy("widgets"), restarts={"ACME-1": 1})
    assert [(item.kind, item.ref) for item in waiting] == [(stalls.STALLED, "ACME-1")]


def nudge(store: FakeStore) -> Resume:
    return Resume("hand-ACME-1", "sid-ACME-1", "/w/acme-1", wakes.nudge_body(), (), fresh_start(store), restart=True)


def acted(store: FakeStore, action: Action, hand: HandRow) -> HandRow:
    if isinstance(action, Resume) and action.record is not None:
        store.put_record("s1", action.record)
    return replace(hand, restarts=hand.restarts + 1) if getattr(action, "restart", False) else hand


def policy(_: dict) -> Policy:
    return Policy("widgets")


def stalled_items(store: FakeStore, session: dict, restarts: int) -> list[tuple[str, str]]:
    feature = features.current(store, "ACME")
    read = fleet.sessions(Shell(session))
    found = queue.items(store, "ACME", feature, ME, read, policy, restarts={"ACME-1": restarts})
    return [(item.kind, item.ref) for item in found]


def test_a_first_stop_resumes_once_across_ticks_then_asks(clone: Path):
    store = alone()
    store.assign("s1", ME)
    started(store)
    stopped, working = row("ACME-1", "stopped"), row("ACME-1", "working", "busy")
    [first] = reconcile(facts(store, stopped, hands=(held(),)), store)
    assert first == nudge(store)
    hand = acted(store, first, held())
    assert hand.restarts == 1
    assert reconcile(facts(store, working, hands=(hand,)), store) == []
    assert reconcile(facts(store, stopped, hands=(hand,)), store) == []
    assert stalled_items(store, stopped, hand.restarts) == [(stalls.STALLED, "ACME-1")]


def test_a_restart_answer_resumes_once_across_ticks_then_asks_again(clone: Path):
    store = alone()
    store.assign("s1", ME)
    started(store)
    stopped, working = row("ACME-1", "stopped"), row("ACME-1", "working", "busy")
    hand = held(restarts=1)
    assert reconcile(facts(store, stopped, hands=(hand,)), store) == []
    assert stalled_items(store, stopped, 1) == [(stalls.STALLED, "ACME-1")]
    start = queue.last_start(store.records("s1"))
    assert start is not None
    store.put_record("s1", Record(stalls.STALLED, "s1", start.at, "person:session-1", {"answer": stalls.RESTART}))
    assert stalled_items(store, stopped, 1) == []
    [again] = reconcile(facts(store, stopped, hands=(hand,)), store)
    assert again == nudge(store)
    hand = acted(store, again, hand)
    assert reconcile(facts(store, working, hands=(hand,)), store) == []
    assert reconcile(facts(store, stopped, hands=(hand,)), store) == []
    assert stalled_items(store, stopped, hand.restarts) == [(stalls.STALLED, "ACME-1")]


# The resumed session lists as working with no status until it attaches, so it is not read as gone.
def test_a_hand_resumed_moments_ago_is_neither_stalled_nor_restarted(clone: Path):
    store = alone()
    store.assign("s1", ME)
    started(store)
    stopped = row("ACME-1", "stopped")
    [first] = reconcile(facts(store, stopped, hands=(held(),)), store)
    hand = replace(acted(store, first, held()), short="id-new")
    fresh = row("ACME-1", "working", at=int(time.time() * 1000)) | {"id": "id-new", "sessionId": "sid-new"}
    read = fleet.claimed(fleet.sessions(Shell(stopped, fresh)), {hand.name: hand}, "")
    feature = features.current(store, "ACME")
    found = queue.items(store, "ACME", feature, ME, read, policy, restarts={"ACME-1": hand.restarts})
    assert [(item.kind, item.ref) for item in found] == []
    assert fleet.slots_used(read.sessions) == 1
    start = queue.last_start(store.records("s1"))
    assert start is not None
    store.put_record("s1", Record(stalls.STALLED, "s1", start.at, "person:session-1", {"answer": stalls.RESTART}))
    acting = reconcile(facts(store, stopped, fresh, hands=(hand,), pending=(mail(),)), store)
    assert acting == [Adopt("hand-ACME-1", "id-new", "sid-new")]


# A continued session keeps its first start, so the engine's own resume stamp says it is attaching.
def test_a_continued_session_with_an_old_start_is_neither_stalled_nor_resumed_again(clone: Path):
    store = alone()
    store.assign("s1", ME)
    started(store)
    now = time.time()
    hand = held(restarts=1, resumed=iso(int((now - 5) * 1000)))
    continued = row("ACME-1", "working", at=int((now - 3600) * 1000)) | {"cwd": hand.cwd}
    read = fleet.claimed(fleet.sessions(Shell(continued), lambda: now), {hand.name: hand}, "")
    feature = features.current(store, "ACME")
    found = queue.items(store, "ACME", feature, ME, read, policy, restarts={"ACME-1": hand.restarts})
    assert [(item.kind, item.ref) for item in found] == []
    start = queue.last_start(store.records("s1"))
    assert start is not None
    store.put_record("s1", Record(stalls.STALLED, "s1", start.at, "person:session-1", {"answer": stalls.RESTART}))
    ticked = replace(facts(store, continued, hands=(hand,), pending=(mail(),), now=now + 3600), read=read)
    assert reconcile(ticked, store) == []


def test_a_hand_still_with_no_status_past_the_launch_grace_is_stalled(clone: Path):
    store = alone()
    store.assign("s1", ME)
    started(store)
    hand = held(short="id-new", restarts=1)
    fresh = row("ACME-1", "working", at=int(T * 1000)) | {"id": "id-new", "sessionId": "sid-new"}
    listed = fleet.sessions(Shell(row("ACME-1", "stopped"), fresh), lambda: T + fleet.LAUNCH_GRACE)
    read = fleet.claimed(listed, {hand.name: hand}, "")
    feature = features.current(store, "ACME")
    found = queue.items(store, "ACME", feature, ME, read, policy, restarts={"ACME-1": hand.restarts})
    assert [(item.kind, item.ref) for item in found] == [(stalls.STALLED, "ACME-1")]


UNSTARTED = Stop("hand-ACME-1", "id-ACME-1", "unstarted")


def test_a_hand_whose_first_turn_never_starts_is_stopped_launched_again_once_then_asked(clone: Path):
    store = alone()
    store.assign("s1", ME)
    started(store)
    hung, stopped, hand = row("ACME-1", "working", "busy"), row("ACME-1", "stopped"), held(turn_started=None)
    assert reconcile(facts(store, hung, hands=(hand,), now=T + WORKING_IDLE_AFTER), store) == []
    assert stalled_items(store, hung, 0) == []
    assert reconcile(facts(store, hung, hands=(hand,), now=T + WORKING_IDLE_AFTER + 1), store) == [UNSTARTED]
    assert reconcile(facts(store, stopped, hands=(hand,)), store) == [launch(store, clone, restart=True)]
    store.put_record("s1", fresh_start(store))
    hand, again = replace(hand, restarts=1), row("ACME-1", "working", "busy", at=int((T + 700) * 1000))
    assert reconcile(facts(store, again, hands=(hand,), now=T + 700 + WORKING_IDLE_AFTER), store) == []
    assert reconcile(facts(store, again, hands=(hand,), now=T + 701 + WORKING_IDLE_AFTER), store) == [UNSTARTED]
    assert reconcile(facts(store, stopped, hands=(hand,)), store) == []
    assert stalled_items(store, stopped, hand.restarts) == [(stalls.STALLED, "ACME-1")]
    start = queue.last_start(store.records("s1"))
    assert start is not None
    store.put_record("s1", Record(stalls.STALLED, "s1", start.at, "person:session-1", {"answer": stalls.RESTART}))
    assert reconcile(facts(store, stopped, hands=(hand,)), store) == [launch(store, clone, restart=True)]


def test_a_leave_answer_keeps_a_hand_stopped_after_it_never_started(clone: Path):
    store = alone()
    store.assign("s1", ME)
    started(store)
    hung, stopped, hand = row("ACME-1", "working", "busy"), row("ACME-1", "stopped"), held(restarts=1)
    assert reconcile(facts(store, hung, hands=(hand,), now=T + WORKING_IDLE_AFTER + 1), store) == [UNSTARTED]
    start = queue.last_start(store.records("s1"))
    assert start is not None
    store.put_record("s1", Record(stalls.STALLED, "s1", start.at, "person:session-1", {"answer": stalls.LEAVE}))
    assert reconcile(facts(store, stopped, hands=(hand,)), store) == []
    assert stalled_items(store, stopped, hand.restarts) == []


def test_a_restart_answered_after_leave_launches_the_hand_again(clone: Path):
    store = alone()
    store.assign("s1", ME)
    started(store)
    stopped, hand = row("ACME-1", "stopped"), held(restarts=1)
    start = queue.last_start(store.records("s1"))
    assert start is not None
    store.put_record("s1", Record(stalls.STALLED, "s1", start.at, "person:session-1", {"answer": stalls.LEAVE}))
    assert reconcile(facts(store, stopped, hands=(hand,)), store) == []
    store.put_record("s1", Record(stalls.STALLED, "s1", start.at, "person:session-1", {"answer": stalls.RESTART}))
    assert reconcile(facts(store, stopped, hands=(hand,)), store) == [nudge(store)]


# Resuming a session whose process still runs starts a copy, so it is stopped before any resume.
@pytest.mark.parametrize("restarts", [0, 1])
def test_a_hand_that_never_attached_is_stopped_before_it_is_resumed(clone: Path, restarts: int):
    store = alone()
    store.assign("s1", ME)
    started(store)
    silent = row("ACME-1", "working")
    found = reconcile(facts(store, silent, hands=(held(restarts=restarts),), pending=(mail(),)), store)
    assert found == [UNSTARTED]


def test_mail_for_a_hand_that_never_started_waits_for_its_fresh_launch(clone: Path):
    store = alone()
    store.assign("s1", ME)
    started(store)
    hand = held(turn_started=None)
    found = reconcile(facts(store, row("ACME-1", "stopped"), hands=(hand,), pending=(mail(),)), store)
    assert found == [launch(store, clone, restart=True)]


def test_a_draft_hand_whose_first_turn_never_starts_is_stopped(clone: Path):
    store = setup()
    store.assign("s1", ME)
    store.assign("s2", "someone-else")
    started(store, kind=queue.DRAFT_HAND)
    hung, hand = row("ACME-1", "working", "busy"), held(kind=queue.DRAFT_HAND, turn_started=None)
    assert reconcile(facts(store, hung, hands=(hand,), now=T + WORKING_IDLE_AFTER), store) == []
    assert reconcile(facts(store, hung, hands=(hand,), now=T + WORKING_IDLE_AFTER + 1), store) == [UNSTARTED]
    begun = replace(hand, turn_started=at(T + 5))
    assert reconcile(facts(store, hung, hands=(begun,), now=T + WORKING_IDLE_AFTER + 1), store) == []
    stopped = row("ACME-1", "stopped")
    [again] = reconcile(facts(store, stopped, hands=(hand,)), store)
    assert isinstance(again, Launch) and (again.kind, again.restart) == (queue.DRAFT_HAND, True)
    assert reconcile(facts(store, stopped, hands=(replace(hand, restarts=1),)), store) == []
    assert (stalls.STALLED, "ACME-1") in stalled_items(store, stopped, 1)


STUCK = "its hand never started its first turn and is still listed working though the engine stopped it"


def stalled_lines(store: FakeStore, session: dict, hand: HandRow, idle: frozenset[str] = frozenset()) -> list[str]:
    read = fleet.claimed(fleet.sessions(Shell(session)), {hand.name: hand}, "")
    feature = features.current(store, "ACME")
    found = queue.items(store, "ACME", feature, ME, read, policy, restarts={"ACME-1": hand.restarts}, idle=idle)
    return [line for item in found if item.kind == stalls.STALLED for line in item.lines if line.startswith("its hand")]


def test_a_hand_that_never_started_and_could_not_be_stopped_reaches_the_person(clone: Path):
    store = alone()
    store.assign("s1", ME)
    started(store)
    hand = held(turn_started=None, restarts=1)
    assert stalled_lines(store, row("ACME-1", "working"), hand) == [STUCK]
    assert stalled_lines(store, row("ACME-1", "working", "busy"), hand, frozenset({"ACME-1"})) == [STUCK]
    assert stalled_lines(store, row("ACME-1", "stopped"), hand) == [
        "its hand is stopped, and no record is new since it last started"
    ]


def test_a_second_attaching_session_of_a_hand_is_stopped_and_removed(clone: Path):
    store = alone()
    started(store)
    now = int(time.time() * 1000)
    kept = row("ACME-1", "working", at=now) | {"id": "id-new", "sessionId": "sid-new"}
    other = row("ACME-1", "working", at=now) | {"id": "id-copy", "sessionId": "sid-copy"}
    found = reconcile(facts(store, kept, other, hands=(held(short="id-new", session="sid-gone"),)), store)
    assert found == [Remove("hand-ACME-1", "id-copy"), Adopt("hand-ACME-1", "id-new", "sid-new")]


def test_a_relaunched_session_is_adopted_over_the_recorded_one(clone: Path):
    store = alone()
    started(store)
    live = row("ACME-1", "working", "busy") | {"id": "id-new", "sessionId": "sid-new"}
    found = reconcile(facts(store, live, hands=(held(short="id-new", session="sid-gone"),)), store)
    assert found == [Adopt("hand-ACME-1", "id-new", "sid-new")]


def test_a_busy_hand_holds_its_slot_until_the_fleet_shows_it(clone: Path):
    store = building()
    started(store)
    busy = frozenset({"hand-ACME-1"})
    stopped, working = row("ACME-1", "stopped"), row("ACME-1", "working", "busy")
    hand = held(restarts=1)
    assert reconcile(facts(store, stopped, hands=(hand,)), store) == [launch(store, clone, "ACME-2")]
    assert reconcile(facts(store, stopped, hands=(hand,), busy=busy, holds=busy), store) == []
    found = reconcile(facts(store, working, hands=(hand,), busy=busy, holds=busy, cap=2), store)
    assert found == [launch(store, clone, "ACME-2")]


def test_a_spike_row_with_a_shallow_cwd_is_skipped(clone: Path):
    store = empty_feature()
    spike = HandRow("spike-k", "k", P1, "spike", "/w", BEFORE, None, None, None, 0)
    assert reconcile(facts(store, hands=(spike,)), store) == []


def test_a_due_story_with_a_known_session_is_nudged_with_a_fresh_start_record(clone: Path):
    store = alone()
    started(store)
    found = reconcile(facts(store, row("ACME-1", "stopped"), hands=(held(),)), store)
    assert found == [nudge(store)]
    assert found[0].record is not None and found[0].record.version == nudge(store).record.version


def test_a_finished_story_stops_its_idle_hand(clone: Path):
    store = alone()
    store.assign("s1", ME)
    started(store)
    store.set_issue_state("s1", "Done")
    idle = row("ACME-1", "idle", "idle")
    assert reconcile(facts(store, idle, hands=(held(),)), store) == [Stop("hand-ACME-1", "id-ACME-1", "finished")]
    late = facts(store, idle, hands=(held(),), pending=(mail(),), now=T + 600)
    assert reconcile(late, store) == [Stop("hand-ACME-1", "id-ACME-1", "finished")]
    assert reconcile(facts(store, row("ACME-1", "working", "busy"), hands=(held(),)), store) == []


def test_a_finished_story_hand_stops_once_its_turn_ended_though_the_fleet_says_working(clone: Path):
    store = alone()
    store.assign("s1", ME)
    started(store)
    store.set_issue_state("s1", "Done")
    working = row("ACME-1", "working", "busy")
    ended = held(turn_started=at(T - 60), turn_ended=at(T - 30))
    assert reconcile(facts(store, working, hands=(ended,)), store) == [Stop("hand-ACME-1", "id-ACME-1", "finished")]
    busy = held(turn_started=at(T - 10), turn_ended=at(T - 30))
    assert reconcile(facts(store, working, hands=(busy,)), store) == []


def test_a_written_draft_stops_its_idle_hand(clone: Path):
    store = setup()
    store.assign("s2", "someone-else")
    started(store, kind=queue.DRAFT_HAND)
    store.put_record("s1", Record(queue.DRAFT, "s1", "v1", HAND, {}))
    idle = row("ACME-1", "idle", "idle")
    found = reconcile(facts(store, idle, hands=(held(kind=queue.DRAFT_HAND),)), store)
    assert found == [Stop("hand-ACME-1", "id-ACME-1", "finished")]


def test_a_written_draft_stops_its_hand_reported_working_then_the_story_hand_starts(clone: Path):
    store = setup()
    store.assign("s2", "someone-else")
    started(store, kind=queue.DRAFT_HAND)
    store.put_record("s1", Record(queue.DRAFT, "s1", "v1", HAND, {}))
    hand = held(kind=queue.DRAFT_HAND, turn_ended=at(T + 30))
    working, now = row("ACME-1", "working", "busy"), T + 30 + IDLE_AFTER + 1
    stop = Stop("hand-ACME-1", "id-ACME-1", "finished")
    assert reconcile(facts(store, working, hands=(hand,), now=now), store) == [stop]
    store.put_record("s1", Record(queue.TAKEN, "s1", "v1", "agent:captain", {}))
    approve_everything(store)
    assert reconcile(facts(store, working, hands=(hand,), now=now), store) == [stop]
    assert reconcile(facts(store, row("ACME-1", "stopped"), hands=(hand,), now=now), store) == [launch(store, clone)]


def test_a_working_draft_hand_stops_once_its_draft_is_saved_and_not_before(clone: Path):
    store = setup()
    store.assign("s2", "someone-else")
    started(store, kind=queue.DRAFT_HAND)
    working, hand = row("ACME-1", "working", "busy"), held(kind=queue.DRAFT_HAND)
    assert reconcile(facts(store, working, hands=(hand,)), store) == []
    store.put_record("s1", Record(queue.DRAFT, "s1", "v1", HAND, {}))
    assert reconcile(facts(store, working, hands=(hand,)), store) == [Stop("hand-ACME-1", "id-ACME-1", "finished")]


def test_a_stopped_session_of_another_kind_is_not_adopted(clone: Path):
    store = alone()
    started(store, kind=queue.DRAFT_HAND)
    found = reconcile(facts(store, row("ACME-1", "done"), hands=(hand_row(),)), store)
    assert found == [launch(store, clone)]
    found = reconcile(facts(store, row("ACME-1", "done"), hands=(hand_row(short="id-ACME-1"),)), store)
    assert found == [launch(store, clone)]


def test_a_failed_launch_waits_out_its_backoff(clone: Path):
    store = alone()
    backoff = {"hand-ACME-1": (2, T)}
    assert reconcile(facts(store, now=T + 119, backoff=backoff), store) == []
    assert reconcile(facts(store, now=T + 121, backoff=backoff), store) == [launch(store, clone)]
    assert reconcile(facts(store, now=T + 900, backoff={"hand-ACME-1": (9, T)}), store) == [launch(store, clone)]


def test_a_wanted_spike_is_launched_within_the_slot_cap(clone: Path):
    store = empty_feature()
    key = "a1b2c3d4e5f6"
    name = fleet.spike_name(key)
    spike = HandRow(name, key, P1, "spike", str(clone / ".worktrees" / name), BEFORE, None, None, None, 0)
    expected = [Launch(name, key, "spike", clone, None, ME)]
    assert reconcile(facts(store, hands=(spike,)), store) == expected
    assert reconcile(facts(store, row("ACME-9", "working", "busy"), hands=(spike,)), store) == []
    assert reconcile(facts(store, spike_row(key, "working", "busy"), hands=(spike,), cap=2), store) == [
        Adopt(name, "id-x", "sid-x")
    ]


def test_a_wanted_spike_stopped_at_its_box_is_never_launched(clone: Path):
    store = empty_feature()
    key = "a1b2c3d4e5f6"
    name = fleet.spike_name(key)
    spike = HandRow(name, key, P1, "spike", str(clone / ".worktrees" / name), BEFORE, None, None, None, 0)
    box = {"minutes": 120, "asked_at": "2026-12-01T09:00:00Z", "boxes": 1, "stopped": True}
    assert reconcile(facts(store, hands=(spike,), boxes={key: box}), store) == []


def test_a_wanted_spike_with_a_stopped_session_restarts(clone: Path):
    store = empty_feature()
    key = "a1b2c3d4e5f6"
    name = fleet.spike_name(key)
    spike = HandRow(name, key, P1, "spike", str(clone / ".worktrees" / name), BEFORE, None, None, None, 0)
    found = reconcile(facts(store, spike_row(key, "stopped"), hands=(spike,)), store)
    assert found == [Launch(name, key, "spike", clone, None, ME, restart=True)]


QUESTION = "Does the queue keep order?"


def spike_hand(clone: Path, **changes: object) -> HandRow:
    key = spikes.key(P1, QUESTION)
    name = fleet.spike_name(key)
    found = HandRow(name, key, "", "spike", str(clone / ".worktrees" / name), BEFORE, "id-x", "sid-x", None, 0, BEFORE)
    return replace(found, **changes)


def spike_answered(store: FakeStore) -> None:
    key = spikes.key(P1, QUESTION)
    store.put_document(spikes.answer_id(P1, key), P1, spikes.TITLE + QUESTION, "Yes.")


def test_a_started_spike_that_died_is_resumed_once(clone: Path):
    store, dead = empty_feature(), spike_hand(clone)
    stopped = spike_row(dead.ref, "stopped")
    expected = [Resume(dead.name, "sid-x", dead.cwd, wakes.nudge_body(), (), None, restart=True)]
    assert reconcile(facts(store, stopped, hands=(dead,)), store) == expected
    assert reconcile(facts(store, stopped, hands=(replace(dead, restarts=1),)), store) == []
    assert reconcile(facts(store, stopped, hands=(dead,), readable=False), store) == []
    unadopted = replace(dead, session=None)
    relaunch = Launch(dead.name, dead.ref, "spike", clone, None, ME, restart=True)
    assert reconcile(facts(store, stopped, hands=(unadopted,)), store) == [relaunch]
    spike_answered(store)
    assert reconcile(facts(store, stopped, hands=(dead,)), store) == []


def test_a_spike_whose_first_turn_never_starts_is_stopped_then_launched_again_once(clone: Path):
    store, hung = empty_feature(), spike_hand(clone, turn_started=None)
    busy, stopped = spike_row(hung.ref, "working", "busy"), spike_row(hung.ref, "stopped")
    assert reconcile(facts(store, busy, hands=(hung,), now=T + WORKING_IDLE_AFTER), store) == []
    stop = Stop(hung.name, "id-x", "unstarted")
    assert reconcile(facts(store, busy, hands=(hung,), now=T + WORKING_IDLE_AFTER + 1), store) == [stop]
    relaunch = Launch(hung.name, hung.ref, "spike", clone, None, ME, restart=True)
    assert reconcile(facts(store, stopped, hands=(hung,)), store) == [relaunch]
    assert reconcile(facts(store, stopped, hands=(replace(hung, restarts=1),)), store) == []


def test_a_dead_spike_of_another_feature_is_not_restarted(clone: Path):
    store, dead = empty_feature(), spike_hand(clone)
    stopped = spike_row(dead.ref, "stopped")
    assert reconcile(facts(store, stopped, hands=(dead,), asked=frozenset()), store) == []
    assert reconcile(facts(store, stopped, hands=(dead,), asked=frozenset({dead.ref})), store) != []


def test_a_spike_of_a_mapped_feature_is_not_restarted(clone: Path):
    store, dead = empty_feature(), spike_hand(clone)
    store.create_issue("s9", "ACME", "Orders", "Outcome.", P1, [])
    assert reconcile(facts(store, spike_row(dead.ref, "stopped"), hands=(dead,)), store) == []


def test_an_idle_hand_after_a_killed_turn_gets_its_nudge(clone: Path):
    store, idle = empty_feature(), spike_hand(clone, turn_ended=at(T - 200))
    blocked, quiet = spike_row(idle.ref, "blocked", "idle"), frozenset({idle.name})
    key = f"nudge:{idle.ref}:{idle.turn_ended}"
    expected = [Post(idle.name, key, wakes.NUDGE, wakes.nudge_body(), "", None, restart=True)]
    assert reconcile(facts(store, blocked, hands=(idle,), idle=quiet), store) == expected
    assert reconcile(facts(store, blocked, hands=(idle,)), store) == []
    assert reconcile(facts(store, blocked, hands=(replace(idle, restarts=1),), idle=quiet), store) == []
    spike_answered(store)
    assert reconcile(facts(store, blocked, hands=(idle,), idle=quiet), store) == [Stop(idle.name, "id-x", "answered")]


def test_a_failed_spike_turn_gets_a_nudge_that_keeps_its_restart(clone: Path):
    store = empty_feature()
    blocked, idle = spike_row(spike_hand(clone).ref, "blocked", "idle"), frozenset({spike_hand(clone).name})
    for restarts, failures, want in ((1, 1, False), (0, 2, False), (0, 3, True)):
        failed = spike_hand(clone, turn_ended=at(T - 200), restarts=restarts, turn_failures=failures)
        [nudge] = reconcile(facts(store, blocked, hands=(failed,), idle=idle), store)
        assert isinstance(nudge, Post) and (nudge.kind, nudge.restart) == (wakes.NUDGE, want)
    spent = spike_hand(clone, turn_ended=at(T - 200), restarts=1, turn_failures=3)
    assert reconcile(facts(store, blocked, hands=(spent,), idle=idle), store) == []


def test_a_first_stop_is_restarted_once_with_the_restart_flag(clone: Path):
    store = alone()
    started(store)
    stopped = row("ACME-1", "stopped")
    assert reconcile(facts(store, stopped, hands=(held(),)), store) == [nudge(store)]
    assert reconcile(facts(store, hands=(held(),)), store) == [launch(store, clone, restart=True)]


def test_a_second_stop_without_progress_gets_no_restart(clone: Path):
    store = alone()
    started(store)
    stopped = row("ACME-1", "stopped")
    assert reconcile(facts(store, stopped, hands=(held(restarts=1),)), store) == []
    assert reconcile(facts(store, hands=(held(restarts=1),)), store) == []


def test_a_first_launch_is_not_a_restart(clone: Path):
    store = alone()
    [found] = reconcile(facts(store), store)
    assert isinstance(found, Launch) and found.restart is False


def test_without_a_personal_key_only_copies_and_adoptions_happen(clone: Path):
    configure(clone, 3)
    store = alone()
    started(store)
    old = row("ACME-2", "working", "busy", at=1795000000000)
    new = row("ACME-2", "working", "busy", at=1795000060000) | {"id": "id-new", "sessionId": "sid-new"}
    sessions = (old, new, row("ACME-1", "stopped"), row("ACME-3", "idle", "idle"))
    hands = (held(), held("ACME-2", issue="s2"), hand_row("ACME-3", issue="s3"))
    expected = [Remove("hand-ACME-2", "id-new"), Adopt("hand-ACME-3", "id-ACME-3", "sid-ACME-3")]
    assert reconcile(facts(store, *sessions, hands=hands, pending=(mail(),), cap=3, me=None), store) == expected
    found = facts(store, *sessions, hands=hands, cap=3)
    unread = Facts(found.now, found.woke, found.read, found.hands, [mail()], None, 3)
    assert reconcile(unread, store) == expected


def test_a_hand_stopped_as_unheard_keeps_its_slot_until_its_resume(clone: Path):
    store = building()
    store.assign("s1", ME)
    started(store)
    sync = Message(1, "sync:s3:hand-ACME-1", "hand-ACME-1", wakes.SYNC, "ACME-3 merged.", at(T), None, None)
    hand, heard = held(restarts=1), frozenset({1})
    idle, stopped = row("ACME-1", "idle", "idle"), row("ACME-1", "stopped")
    found = reconcile(facts(store, idle, hands=(hand,), pending=(sync,), now=T + 121), store)
    assert found == [Stop("hand-ACME-1", "id-ACME-1", "unheard", (1,))]
    found = reconcile(facts(store, stopped, hands=(hand,), pending=(sync,), now=T + 125, unheard=heard), store)
    assert found == [Resume("hand-ACME-1", "sid-ACME-1", "/w/acme-1", wakes.prompt([sync]), (1,))]
    assert stalled_items(store, stopped, 1) == [(stalls.STALLED, "ACME-1")]
    backoff = {"hand-ACME-1": (1, T + 125)}
    waits = facts(store, stopped, hands=(hand,), pending=(sync,), now=T + 130, unheard=heard, backoff=backoff)
    assert reconcile(waits, store) == []
    feature = features.current(store, "ACME")
    read = fleet.sessions(Shell(stopped))
    quiet = frozenset({"ACME-1"})
    waiting = queue.items(store, "ACME", feature, ME, read, policy, quiet=quiet, restarts={"ACME-1": 1})
    assert waiting == []


def unheard_hand() -> tuple[FakeStore, Message, HandRow]:
    store = building()
    store.assign("s1", ME)
    started(store)
    sync = Message(1, "sync:s3:hand-ACME-1", "hand-ACME-1", wakes.SYNC, "ACME-3 merged.", at(T), None, None)
    return store, sync, held(restarts=1)


def after_stop(store: FakeStore, *sessions: dict, hand: HandRow, sync: Message, **rest: object) -> Facts:
    return facts(store, *sessions, hands=(hand,), pending=(sync,), now=T + 130, unheard=frozenset({1}), **rest)


def test_a_reservation_holds_only_while_a_resume_is_possible(clone: Path):
    store, sync, hand = unheard_hand()
    stopped = after_stop(store, row("ACME-1", "stopped"), hand=hand, sync=sync)
    assert reserved(stopped) == frozenset({"hand-ACME-1"})
    gone = after_stop(store, hand=hand, sync=sync)
    assert reserved(gone) == frozenset()
    assert reconcile(gone, store) == [launch(store, clone, "ACME-2")]


def test_a_hand_alive_again_with_its_mail_undelivered_holds_no_reservation(clone: Path):
    store, sync, hand = unheard_hand()
    again = after_stop(store, row("ACME-1", "idle", "idle"), hand=hand, sync=sync)
    assert reserved(again) == frozenset()
    assert reconcile(again, store) == [launch(store, clone, "ACME-2")]


def test_a_story_finished_while_its_hand_was_stopped_holds_no_reservation(clone: Path):
    store, sync, hand = unheard_hand()
    store.set_issue_state("s1", "Done")
    done = after_stop(store, row("ACME-1", "stopped"), hand=hand, sync=sync)
    assert reserved(done) == frozenset()
    assert reconcile(done, store) == [launch(store, clone, "ACME-2")]


def test_an_unlisted_short_adopts_the_one_alive_session_of_its_name(clone: Path):
    store = building()
    running = row("ACME-1", "working", "busy") | {"id": "id-new", "sessionId": "sid-new"}
    assert reconcile(facts(store, running, hands=(held(),)), store) == [Adopt("hand-ACME-1", "id-new", "sid-new")]
    other = running | {"id": "id-other", "sessionId": "sid-other", "startedAt": 1795000060000}
    found = reconcile(facts(store, running, other, hands=(held(),)), store)
    assert found == [Remove("hand-ACME-1", "id-new"), Adopt("hand-ACME-1", "id-other", "sid-other")]


def test_a_stopped_unrecorded_copy_is_removed_without_a_stop_and_holds_no_slot(clone: Path):
    store = building()
    original = row("ACME-1", "working", "busy", at=1795000000000)
    copy = row("ACME-1", "stopped", at=1795000060000) | {"id": "copy", "sessionId": "sid-copy"}
    assert reconcile(facts(store, original, copy, hands=(held(),)), store) == [
        Remove("hand-ACME-1", "copy", stop=False)
    ]


def test_a_stopped_session_is_kept_when_the_recorded_one_is_not_listed(clone: Path):
    store = building()
    stopped = row("ACME-1", "stopped") | {"id": "old", "sessionId": "sid-old"}
    found = reconcile(facts(store, stopped, hands=(held(session="sid-gone"),)), store)
    assert not [a for a in found if isinstance(a, Remove)]


def test_the_sync_reads_repository_labels_from_the_facts(clone: Path):
    store = alone()
    store.assign("s2", ME)
    store.set_issue_state("s1", "Done")
    found = reconcile(facts(store, hands=(held("ACME-2", issue="s2"),), labels={}), store)
    assert not [a for a in found if isinstance(a, Post)]


ENDED = at(T - 200)


def idle_facts(store: FakeStore, hand: HandRow, **rest: object) -> Facts:
    blocked = row("ACME-1", "blocked", "busy")
    return facts(store, blocked, hands=(hand,), idle=frozenset({"hand-ACME-1"}), **rest)


def test_an_idle_hand_is_nudged_once_per_turn_end_as_its_restart(clone: Path):
    store = alone()
    store.assign("s1", ME)
    started(store)
    hand = held(turn_ended=ENDED)
    [nudge] = reconcile(idle_facts(store, hand), store)
    start = asks.hand_start(story(store, "ACME-1"), store.records("s1"), queue.STORY_HAND)
    assert nudge == Post("hand-ACME-1", f"nudge:s1:{ENDED}", wakes.NUDGE, wakes.nudge_body(), "s1", start, True)


def test_an_idle_hand_whose_story_gained_a_blocker_waits_and_is_woken_once_when_it_is_done(clone: Path):
    store = alone()
    store.assign("s1", ME)
    started(store)
    store.relate("s2", "s1")
    assert reconcile(idle_facts(store, held(turn_ended=ENDED)), store) == []
    store.set_issue_state("s2", "Done")
    actions = reconcile(idle_facts(store, held(turn_ended=ENDED)), store)
    assert [(a.kind, a.restart) for a in actions if isinstance(a, Post)] == [(wakes.UNBLOCKED, False)]


STORY = {"outcome": "O.", "depends_on": [], "unknowns": [], "new_here": [], "tier": "none", "missed_by": "spike"}


def told(store: FakeStore) -> None:
    store.put_record("s1", asks.said_record("s1", "It needs the import first.", store.records("s1")))


def add_blocker(store: FakeStore, tmp_path: Path, repository: str) -> str:
    path = tmp_path / "map.json"
    entry = STORY | {"key": "p", "title": "P", "repository": repository, "blocks": ["ACME-1"]}
    path.write_text(json.dumps([entry]))
    Stories(store).apply([*TEAM, "--file", str(path)])
    return ops.create_id(P1, "story:p")


def carried(store: FakeStore, actions: list[Action]) -> list[Post]:
    posts = [a for a in actions if isinstance(a, Post) and a.name == "hand-ACME-1"]
    for post in posts:
        if post.record is not None:
            store.put_record(post.issue, post.record)
    return posts


def items_of(store: FakeStore, restarts: int = 1) -> list[queue.Item]:
    read = fleet.sessions(Shell(row("ACME-1", "blocked", "busy")))
    feature, idle = features.current(store, "ACME"), frozenset({"ACME-1"})
    found = queue.items(
        store, "ACME", feature, ME, read, lambda _: Policy("widgets"), restarts={"ACME-1": restarts}, idle=idle
    )
    return [i for i in found if i.ref == "ACME-1"]


def telling_hand(*labels: str) -> FakeStore:
    store = alone()
    for label in ("widgets", *labels):
        store.add_repository_label("ACME", label)
    store.assign("s1", ME)
    started(store)
    return store


@pytest.mark.parametrize("repository", ["widgets", "gadgets"])
@pytest.mark.parametrize("alive", [True, False])
def test_a_hand_that_told_of_missing_work_waits_for_the_added_story_and_resumes_once_it_is_done(
    clone: Path, tmp_path: Path, repository: str, alive: bool
):
    store = telling_hand("gadgets")
    told(store)
    hand = held(turn_ended=ENDED, restarts=1)

    def tick(*pending: Message, posted: frozenset[str] = frozenset()) -> list[Action]:
        if alive:
            return reconcile(idle_facts(store, hand, pending=pending, posted=posted, cap=3), store)
        gone = row("ACME-1", "stopped")
        return reconcile(facts(store, gone, hands=(hand,), pending=pending, posted=posted, cap=3), store)

    def mine(actions: list[Action]) -> list[Action]:
        return [a for a in actions if a.name == "hand-ACME-1"]

    assert mine(tick()) == []
    [item] = items_of(store)
    assert (item.kind, item.state) == (asks.SAID, queue.PLANNING)
    blocker = add_blocker(store, tmp_path, repository)
    assert not load(store).reapproval_due
    assert (mine(tick()), items_of(store)) == ([], [])
    store.set_issue_state(blocker, "Done")
    [post] = carried(store, tick())
    assert "waits for it no more" in post.body
    message = Message(1, post.key, post.name, post.kind, post.body, at(T), None, None)
    again = mine(tick(message, posted=frozenset({post.key})))
    assert asks.telling(store.records("s1")) is None
    if not alive:
        [resume] = again
        assert isinstance(resume, Resume) and resume.seqs == (1,) and "waits for it no more" in resume.text


def test_a_hand_told_its_blocker_is_done_hears_nothing_of_the_merges_before_it(clone: Path, tmp_path: Path):
    store = telling_hand("gadgets")
    blocker = add_blocker(store, tmp_path, "widgets")
    store.create_issue("s3", "ACME", "Refunds", "Outcome: a refund is paid.", P1, ["widgets"])
    hand = held(turn_ended=ENDED, restarts=1)

    def tick(*posted: str) -> list[Post]:
        found = carried(store, reconcile(idle_facts(store, hand, posted=frozenset(posted), cap=3), store))
        return [post for post in found if post.kind in (wakes.SYNC, wakes.UNBLOCKED)]

    store.set_issue_state("s3", "Done")
    assert tick() == []
    store.set_issue_state(blocker, "Done")
    [told] = tick()
    assert told.kind == wakes.UNBLOCKED
    assert tick(told.key) == []
    store.create_issue("s4", "ACME", "Receipts", "Outcome: a receipt is sent.", P1, ["widgets"])
    store.set_issue_state("s4", "Done")
    assert [post.kind for post in tick(told.key)] == [wakes.SYNC]


def test_a_spent_hand_with_nothing_said_is_resumed_once_its_other_repository_blocker_is_done(
    clone: Path, tmp_path: Path
):
    store = telling_hand("gadgets")
    blocker = add_blocker(store, tmp_path, "gadgets")
    store.set_issue_state(blocker, "Done")
    gone, hand = row("ACME-1", "stopped"), held(turn_ended=ENDED, restarts=1)
    [post] = carried(store, reconcile(facts(store, gone, hands=(hand,), cap=3), store))
    message = Message(1, post.key, post.name, post.kind, post.body, at(T), None, None)
    later = facts(store, gone, hands=(hand,), pending=(message,), posted=frozenset({post.key}), cap=3)
    assert [type(a) for a in reconcile(later, store) if a.name == "hand-ACME-1"] == [Resume]


def test_the_captains_answer_sends_the_telling_hand_on(clone: Path):
    store = telling_hand()
    told(store)
    store.put_record("s1", asks.said_record("s1", "Build it here.", store.records("s1"), asks.REPLIED))
    hand = held(turn_ended=ENDED, restarts=1)
    assert asks.SAID not in [i.kind for i in items_of(store)]
    [reply] = [a for a in reconcile(idle_facts(store, hand), store) if isinstance(a, Post) and a.kind == wakes.REPLY]
    assert "Build it here." in reply.body
    message = Message(1, reply.key, reply.name, reply.kind, reply.body, at(T), None, None)
    gone = facts(store, row("ACME-1", "stopped"), hands=(hand,), pending=(message,), posted=frozenset({reply.key}))
    assert [type(a) for a in reconcile(gone, store) if a.name == "hand-ACME-1"] == [Resume]
    told(store)
    assert asks.telling(store.records("s1")) is not None


def test_a_sibling_merge_wakes_no_hand_whose_story_still_waits(clone: Path, tmp_path: Path):
    store = telling_hand()
    add_blocker(store, tmp_path, "widgets")
    store.set_issue_state("s2", "Done")
    actions = reconcile(idle_facts(store, held(turn_ended=ENDED, restarts=1)), store)
    assert [a for a in actions if isinstance(a, Post)] == []


def test_a_hand_working_by_the_fleet_after_its_turn_ended_is_nudged_then_left_for_the_person(clone: Path):
    from deckhand.idle import idle

    store = alone()
    store.assign("s1", ME)
    started(store)
    working, now = row("ACME-1", "working", "busy"), T + 601
    for restarts, want in ((0, [wakes.NUDGE]), (1, [])):
        hand = held(turn_started=at(T - 60), turn_ended=at(T), restarts=restarts)
        found = idle(fleet.sessions(Shell(working)), {hand.name: hand}, [], now, 0.0)
        assert found == {hand.name}
        acts = reconcile(facts(store, working, hands=(hand,), idle=found, now=now), store)
        assert [a.kind if isinstance(a, Post) else a for a in acts] == want


def idle_story(clone: Path) -> FakeStore:
    store = alone()
    store.assign("s1", ME)
    started(store)
    return store


def test_a_turn_killed_by_sleep_after_the_restart_is_spent_gets_a_nudge(clone: Path):
    store = idle_story(clone)
    hand = held(turn_ended=ENDED, restarts=1, turn_failures=1)
    [nudge] = reconcile(idle_facts(store, hand), store)
    assert isinstance(nudge, Post)
    assert (nudge.kind, nudge.key, nudge.restart) == (wakes.NUDGE, f"nudge:s1:{ENDED}", False)
    feature, read = features.current(store, "ACME"), fleet.sessions(Shell(row("ACME-1", "blocked", "busy")))
    counts = {"restarts": {"ACME-1": 1}, "failures": {"ACME-1": 1}}
    found = queue.items(store, "ACME", feature, ME, read, policy, **counts, idle=frozenset({"ACME-1"}))
    assert [item for item in found if item.kind == stalls.STALLED] == []


def test_a_third_failed_turn_in_a_row_reaches_the_person(clone: Path):
    store = idle_story(clone)
    hand = held(turn_ended=ENDED, restarts=1, turn_failures=3)
    assert reconcile(idle_facts(store, hand), store) == []
    session = fleet.sessions(Shell(row("ACME-1", "blocked", "busy"))).sessions[0]
    records = store.records("s1")
    found = stalls.items(story(store, "ACME-1"), records, session, 2, queue.STORY_HAND, False, 1, True, 3)
    assert [(item.kind, item.ref) for item in found] == [(stalls.STALLED, "ACME-1")]


def test_a_third_failed_turn_with_its_restart_unspent_spends_it(clone: Path):
    store = idle_story(clone)
    [nudge] = reconcile(idle_facts(store, held(turn_ended=ENDED, turn_failures=3)), store)
    assert isinstance(nudge, Post) and (nudge.kind, nudge.restart) == (wakes.NUDGE, True)


def test_a_rate_limited_first_turn_keeps_its_restart(clone: Path):
    store = idle_story(clone)
    [nudge] = reconcile(idle_facts(store, held(turn_ended=ENDED, turn_failures=1)), store)
    assert isinstance(nudge, Post) and (nudge.kind, nudge.restart) == (wakes.NUDGE, False)


def test_a_failure_nudge_does_not_spend_the_restart(clone: Path, tmp_path: Path):
    from deckhand.acts import Acts
    from deckhand.store.local import LocalRecords
    from deckhand.store.state import LocalState

    store = idle_story(clone)
    with LocalState(tmp_path / "deckhand.db", now=lambda: ENDED) as rows:
        rows.want("hand-ACME-1", "ACME-1", "s1", queue.STORY_HAND, "/w/acme-1")
        rows.launched("hand-ACME-1", "id-ACME-1")
        rows.adopt("hand-ACME-1", "id-ACME-1", "sid-ACME-1")
        rows.restarted("hand-ACME-1")
        rows.turn_ended("hand-ACME-1", failed=True)
        [nudge] = reconcile(idle_facts(store, rows.hands()["hand-ACME-1"]), store)
        assert Acts(rows, LocalRecords(tmp_path / "records.db"), lambda: store, Shell()).run(nudge) is None
        assert [m.kind for m in rows.pending("hand-ACME-1")] == [wakes.NUDGE]
        assert rows.hands()["hand-ACME-1"].restarts == 1


def test_no_nudge_while_linear_is_unreadable(clone: Path):
    store = alone()
    store.assign("s1", ME)
    started(store)
    assert reconcile(idle_facts(store, held(turn_ended=ENDED), readable=False), store) == []


def test_an_idle_hand_past_its_restart_waits_for_the_person(clone: Path):
    store = alone()
    store.assign("s1", ME)
    started(store)
    assert reconcile(idle_facts(store, held(turn_ended=ENDED, restarts=1)), store) == []


def answered_stall(answer: str) -> FakeStore:
    store = idle_story(Path())
    start = queue.last_start(store.records("s1"), queue.STORY_HAND)
    assert start is not None
    store.put_record("s1", Record(stalls.STALLED, "s1", start.at, "person:session-1", {"answer": answer}))
    return store


def test_an_idle_hand_left_stopped_is_stopped(clone: Path):
    store = answered_stall(stalls.LEAVE)
    found = reconcile(idle_facts(store, held(turn_ended=ENDED, restarts=1)), store)
    assert found == [Stop("hand-ACME-1", "id-ACME-1", "idle")]


def test_a_restart_answer_wakes_a_live_idle_hand_by_mail_then_asks_again(clone: Path):
    store = answered_stall(stalls.RESTART)
    hand = held(turn_ended=ENDED, restarts=1)
    [wake] = reconcile(idle_facts(store, hand), store)
    start = fresh_start(store)
    assert wake == Post("hand-ACME-1", f"nudge:s1:{ENDED}", wakes.NUDGE, wakes.nudge_body(), "s1", start)
    store.put_record("s1", start)
    again = replace(hand, turn_ended=at(T - 150))
    assert reconcile(idle_facts(store, again), store) == []
    feature, read = features.current(store, "ACME"), fleet.sessions(Shell(row("ACME-1", "blocked", "busy")))
    found = queue.items(store, "ACME", feature, ME, read, policy, restarts={"ACME-1": 1}, idle=frozenset({"ACME-1"}))
    assert [(item.kind, item.ref) for item in found] == [(stalls.STALLED, "ACME-1")]


def test_an_idle_hand_waiting_on_the_person_is_left_alone(clone: Path):
    store = alone()
    store.assign("s1", ME)
    started(store)
    asked(store, "s1")
    assert reconcile(idle_facts(store, held(turn_ended=ENDED)), store) == []


def test_a_mirror_in_flight_leaves_the_slot_free(clone: Path):
    store = building()
    assert reconcile(facts(store, busy=frozenset({"mirror:s1"})), store) == [launch(store, clone)]


def test_reconcile_wants_each_mirror_not_yet_written_and_none_when_unreadable(clone: Path):
    store = named(building())
    feature = features.current(store, "ACME")
    assert feature is not None
    wanted = mirror.wanted(feature, CONTRACT, ME)
    assert reconcile(facts(store, cap=0, contracts={P1: CONTRACT}), store) == wanted
    written = {a.key: a.digest for a in wanted}
    assert reconcile(facts(store, cap=0, contracts={P1: CONTRACT}, mirrored=written), store) == []
    assert reconcile(facts(store, cap=0, contracts={P1: CONTRACT}, readable=False), store) == []
    assert reconcile(facts(store, cap=0, contracts={P1: CONTRACT}, busy=frozenset({"mirror:s1"})), store) == wanted[1:]


def test_a_crewed_feature_that_is_not_current_gets_its_approvals_mirrored(clone: Path):
    store = named(building())
    feature = features.current(store, "ACME")
    assert feature is not None
    seen = facts(store, cap=0, contracts={P1: CONTRACT})
    aside = replace(seen, reading=replace(seen.reading, feature=None))
    approvals = [a for a in mirror.wanted(feature, CONTRACT, ME) if isinstance(a, Attach)]
    assert len(approvals) == 2
    assert [a for a in reconcile(aside, store) if isinstance(a, Attach)] == approvals


def replanned(section: str = "Invariants") -> FakeStore:
    store = setup()
    store.create_issue("s3", "ACME", "Refunds", "Outcome: a refund is paid.", P1, ["widgets"])
    mapped(store, "s3")
    approve_everything(store)
    for issue in ("s1", "s2", "s3"):
        store.assign(issue, ME)
    store.set_issue_state("s1", IN_PROGRESS)
    started(store)
    store.put_record("s3", Record(implplan.PURPOSE, "s3", "p1", "agent:implplan", manifest(after_merge=CHORES)))
    store.set_issue_state("s3", "Done")
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    planning.save_section(store, feature, section, "Totals are positive.", False)
    return store


def chore(store: FakeStore, clone: Path) -> Launch:
    return Launch("hand-ACME-3", "ACME-3", queue.STORY_HAND, clone, story(store, "ACME-3"), ME, False)


def test_an_edited_section_mid_build_keeps_building_and_starts_nothing_new(
    clone: Path, repo: Path, capsys: pytest.CaptureFixture[str]
):
    store = replanned()
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    assert (features.phase(feature), feature.reapproval_due) == (features.Phase.BUILDING, True)
    found = reconcile(facts(store, hands=(held(),), cap=3), store)
    assert found == [launch(store, clone, restart=True), chore(store, clone)]
    capsys.readouterr()
    Build(store, GitShell(), repo).context(["s1", *TEAM])
    assert "# Contract" in capsys.readouterr().out
    [item] = [i for i in waiting(store) if i.kind == "planning"]
    assert (item.rank, item.lines, item.next) == (3, [queue.REAPPROVE], ["/deckhand:feature"])


def test_approving_again_starts_the_waiting_story(
    clone: Path, tmp_path: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = replanned("Contract")
    assert all(not isinstance(a, Launch) or a.ref != "ACME-2" for a in reconcile(facts(store, cap=3), store))
    record_round(FeatureReview(store), tmp_path)
    capsys.readouterr()
    Plan(store).context(["approval", *TEAM])
    assert "Totals are positive." in capsys.readouterr().out
    answered(state, Decide(store), capsys, ["feature-approval", P1], "Approve")
    feature = features.open_feature(store, "ACME")
    assert feature is not None and not feature.reapproval_due
    assert launch(store, clone, "ACME-2") in reconcile(facts(store, cap=3), store)


def test_a_story_added_mid_build_is_drafted_before_the_approval(clone: Path, tmp_path: Path):
    store = building()
    for issue in ("s1", "s2"):
        store.assign(issue, ME)
    started(store, "s1")
    store.create_issue("s3", "ACME", "Refunds", "Outcome: a refund is paid.", P1, ["widgets"])
    store.assign("s3", ME)
    mapped(store, "s3")
    working = row("ACME-1", "working", "busy")
    launched = [a for a in reconcile(facts(store, working, cap=3), store) if isinstance(a, Launch)]
    added = Launch("hand-ACME-3", "ACME-3", queue.DRAFT_HAND, clone, story(store, "ACME-3"), ME, False)
    assert launched == [added]
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    assert "ACME-3: it has no draft yet" in approval.approval_gaps(store, "ACME", feature)
    step = Draft(store, me=lambda: ME)
    step.apply(["ACME-3", "--file", draft_file(tmp_path), *TEAM])
    assert "ACME-3: its draft is not taken" in approval.approval_gaps(
        store, "ACME", features.open_feature(store, "ACME")
    )
    step.apply(["ACME-3", "take", *TEAM])
    feature = features.open_feature(store, "ACME")
    assert feature is not None and feature.reapproval_due
    assert not [gap for gap in approval.approval_gaps(store, "ACME", feature) if gap.startswith("ACME-3")]
    assert [a for a in reconcile(facts(store, working, cap=3), store) if isinstance(a, Launch)] == []


def test_two_answers_before_a_wake_name_both_in_one_wake(clone: Path):
    store = alone()
    store.assign("s1", ME)
    started(store)
    for nonce in ("n1", "n2"):
        store.put_record("s1", Record(asks.QUESTION, f"s1:q-{nonce}", "v1", HAND, {"question": "Which queue?"}))
    for nonce in ("n1", "n2"):
        data = {"answer": "Redis", "nonce": nonce, "by": ME}
        store.put_record("s1", Record(asks.ANSWER, f"q-{nonce}", "v1", "person:session-1", data))
    found = reconcile(facts(store, row("ACME-1", "working", "busy"), hands=(held(),)), store)
    [post] = found
    assert isinstance(post, Post) and post.key == "wake:s1:n2"
    assert post.body.count("The person decided") == 2


def approved_while_drafting() -> FakeStore:
    store = drafting_approved()
    store.assign("s1", ME)
    store.assign("s2", "someone-else")
    return store


def test_a_live_draft_hand_of_a_feature_no_longer_replanning_is_stopped_then_the_story_hand_starts(clone: Path):
    store = approved_while_drafting()
    decided(store, "s1", "n1")
    hand = held(kind=queue.DRAFT_HAND)
    found = reconcile(facts(store, row("ACME-1", "blocked", "busy"), hands=(hand,)), store)
    assert found == [Stop("hand-ACME-1", "id-ACME-1", "finished")]
    assert reconcile(facts(store, row("ACME-1", "stopped"), hands=(hand,)), store) == [launch(store, clone)]


def test_a_live_draft_hand_is_kept_while_its_feature_waits_for_approval_again(clone: Path):
    store = approved_while_drafting()
    store.relate("s1", "s2")
    feature = features.current(store, "ACME")
    assert feature is not None and feature.reapproval_due
    found = reconcile(facts(store, row("ACME-1", "blocked", "busy"), hands=(held(kind=queue.DRAFT_HAND),)), store)
    assert [a for a in found if isinstance(a, Stop)] == []


def test_a_stopped_draft_hand_of_a_building_feature_gives_way_to_the_story_hand(clone: Path):
    store = approved_while_drafting()
    decided(store, "s1", "n1")
    stopped, hand = row("ACME-1", "stopped"), held(kind=queue.DRAFT_HAND)
    assert reconcile(facts(store, stopped, hands=(hand,)), store) == [launch(store, clone)]
    assert stalled_items(store, stopped, 1) == []


ANSWERED = "2026-12-01T10:23:00.000Z"


def prompted(hand: HandRow, short: str | None = None) -> dict[str, dict]:
    return {f"{wakes.PROMPTED}{hand.name}": {"short": short or hand.short, "at": ANSWERED}}


def answer_nudge(hand: HandRow) -> Post:
    return Post(hand.name, f"{wakes.PROMPTED}{hand.name}:{ANSWERED}", wakes.NUDGE, wakes.nudge_body(), hand.issue, None)


def test_a_spike_interrupted_at_its_prompt_after_the_person_said_done_gets_one_nudge(clone: Path):
    store = empty_feature()
    spike = spike_hand(clone, turn_started="2026-12-01T10:21:18.792Z")
    busy = spike_row(spike.ref, "working", "busy")
    asking = busy | {"waitingFor": fleet.PERMISSION}
    answers = prompted(spike)
    assert reconcile(facts(store, asking, hands=(spike,), prompted=answers), store) == []
    assert reconcile(facts(store, busy, hands=(spike,), prompted=answers), store) == [answer_nudge(spike)]
    posted = frozenset({answer_nudge(spike).key})
    assert reconcile(facts(store, busy, hands=(spike,), prompted=answers, posted=posted), store) == []


def test_a_prompt_put_off_or_answered_for_an_earlier_session_posts_nothing(clone: Path):
    store = empty_feature()
    spike = spike_hand(clone, turn_started="2026-12-01T10:21:18.792Z")
    busy = spike_row(spike.ref, "working", "busy")
    assert reconcile(facts(store, busy, hands=(spike,)), store) == []
    earlier = prompted(spike, short="id-old")
    assert reconcile(facts(store, busy, hands=(spike,), prompted=earlier), store) == []


@pytest.mark.parametrize("kind", [queue.STORY_HAND, queue.DRAFT_HAND])
def test_a_story_or_draft_hand_gets_the_nudge_once_its_prompt_clears(clone: Path, kind: str):
    store = alone() if kind == queue.STORY_HAND else setup()
    started(store, kind=kind)
    hand = held(kind=kind, turn_started=at(T - 60))
    busy = row("ACME-1", "working", "busy")
    found = reconcile(facts(store, busy, hands=(hand,), prompted=prompted(hand)), store)
    assert [a for a in found if isinstance(a, Post)] == [answer_nudge(hand)]


def test_a_chore_hand_gets_the_nudge_once_its_prompt_clears(clone: Path):
    store = released(CHORES[:1])
    started(store)
    hand = held(turn_started=at(T - 60))
    busy = row("ACME-1", "working", "busy")
    found = reconcile(facts(store, busy, hands=(hand,), prompted=prompted(hand)), store)
    assert [a for a in found if isinstance(a, Post)] == [answer_nudge(hand)]


def test_a_second_done_in_the_same_session_posts_its_own_nudge(clone: Path):
    store = empty_feature()
    spike = spike_hand(clone, turn_started="2026-12-01T10:21:18.792Z")
    busy = spike_row(spike.ref, "working", "busy")
    posted = frozenset({answer_nudge(spike).key})
    later = {f"{wakes.PROMPTED}{spike.name}": {"short": spike.short, "at": "2026-12-01T10:40:00.000Z"}}
    expected = Post(
        spike.name, f"{wakes.PROMPTED}{spike.name}:2026-12-01T10:40:00.000Z", wakes.NUDGE, wakes.nudge_body(), "", None
    )
    assert reconcile(facts(store, busy, hands=(spike,), prompted=later, posted=posted), store) == [expected]


def test_a_stalled_spikes_done_posts_nothing(clone: Path):
    store = empty_feature()
    spent = spike_hand(clone, turn_ended=at(T - 700), restarts=1)
    idle_row, quiet = spike_row(spent.ref, "idle", "idle"), frozenset({spent.name})
    assert reconcile(facts(store, idle_row, hands=(spent,), idle=quiet), store) == []


def test_a_hand_stopped_this_tick_gets_no_prompt_nudge(clone: Path):
    store = alone()
    store.assign("s1", ME)
    started(store)
    store.set_issue_state("s1", "Done")
    working = row("ACME-1", "working", "busy")
    ended = held(turn_started=at(T - 60), turn_ended=at(T - 30))
    found = reconcile(facts(store, working, hands=(ended,), prompted=prompted(ended)), store)
    assert found == [Stop("hand-ACME-1", "id-ACME-1", "finished")]


def flushes(found: list[Action]) -> list[Action]:
    return [action for action in found if isinstance(action, Flush)]


def test_reconcile_emits_flush_only_when_something_waits(clone: Path):
    store = building()
    feature = features.current(store, "ACME")
    assert feature is not None
    assert flushes(reconcile(facts(store, cap=0), store)) == []
    leadless = Flush(projects=((feature.project["id"], feature.project["name"]),))
    assert flushes(reconcile(facts(store, cap=0, outbox=2), store)) == [leadless]
    assert flushes(reconcile(facts(store, cap=0, outbox=2, readable=False), store)) == []
    assert flushes(reconcile(facts(store, cap=0, outbox=2, busy=frozenset({"outbox"})), store)) == []
    store.set_project_lead(feature.project["id"], BEA)
    assert flushes(reconcile(facts(store, cap=0, outbox=2), store)) == [Flush()]


def test_flush_shares_the_review_outcome_of_an_owned_feature_that_has_none(clone: Path):
    store = building()
    feature = features.current(store, "ACME")
    assert feature is not None
    project = feature.project["id"]
    assert flushes(reconcile(facts(store, cap=0), store)) == []
    store.set_project_lead(project, ME)
    records = [r for s in feature.live for r in store.records(s["id"])]
    share = ("s1", review_gaps.shared(project, records))
    assert flushes(reconcile(facts(store, cap=0), store)) == [Flush(shares=(share,))]
    store.set_project_lead(project, BEA)
    assert flushes(reconcile(facts(store, cap=0), store)) == []
    store.set_project_lead(project, ME)
    ops.ensure_record(store, *share)
    assert flushes(reconcile(facts(store, cap=0), store)) == []


def test_flush_names_every_held_leadless_feature(clone: Path):
    store = building()
    found = facts(store, cap=0, outbox=1)
    assert found.reading is not None and found.reading.feature is not None
    first = found.reading.feature
    second = replace(first, project=first.project | {"id": "p2", "name": "Beta"})
    reading = replace(found.reading, chores=[second])
    [flush] = flushes(reconcile(replace(found, reading=reading), store))
    assert flush.projects == ((first.project["id"], "Alpha"), ("p2", "Beta"))


BEA = "viewer-2"


def seen_by(store: FakeStore, who: str, *sessions: dict, cap: int = 1) -> tuple[FakeStore, Facts]:
    other = store if store.viewer()["id"] == who else store.operator(who, who)
    found = reading.read(
        other,
        lambda: other,
        "ACME",
        fleet.sessions(Shell(*sessions)),
        config.local(),
        datetime(2026, 11, 17, 12, tzinfo=UTC),
    )
    return other, replace(facts(other, *sessions, cap=cap, me=who), reading=found)


def launched(store: FakeStore, clone: Path, who: str, *refs: str) -> list[Launch]:
    return [Launch(fleet.hand_name(ref), ref, queue.STORY_HAND, clone, story(store, ref), who, False) for ref in refs]


def test_a_second_operator_starts_nothing_on_a_feature_it_does_not_crew(clone: Path):
    store = building()
    store.set_project_lead(P1, ME)
    other, seen = seen_by(store, BEA, cap=2)
    assert seen.reading is not None and seen.reading.crewed == []
    assert [f.project["name"] for f in seen.reading.others] == ["Alpha"]
    assert [i.kind for i in seen.reading.waiting] == [crew.JOIN]
    other.writes.clear()
    assert [a for a in reconcile(seen, other) if isinstance(a, Launch)] == []
    assert other.writes == []


def three_stories(blocked: bool) -> FakeStore:
    store = setup()
    store.create_issue("s3", "ACME", "Refunds", "Outcome: a refund is paid.", P1, ["widgets"])
    if blocked:
        store.relate("s1", "s3")
    mapped(store, "s3")
    approve_everything(store)
    store.set_project_lead(P1, ME)
    store.assign("s1", ME)
    store.set_issue_state("s1", "In Progress")
    joined(store, BEA)
    return store


def test_a_joined_operator_starts_unassigned_unblocked_stories_in_build_order_within_its_slots(clone: Path):
    store = three_stories(blocked=False)
    other, seen = seen_by(store, BEA)
    assert reconcile(seen, other) == launched(other, clone, BEA, "ACME-2")
    other, seen = seen_by(store, BEA, cap=2)
    assert reconcile(seen, other) == launched(other, clone, BEA, "ACME-2", "ACME-3")
    store = three_stories(blocked=True)
    other, seen = seen_by(store, BEA, cap=2)
    assert reconcile(seen, other) == launched(other, clone, BEA, "ACME-2")


def drafted_by_the_owner() -> FakeStore:
    store = setup()
    store.set_project_lead(P1, ME)
    for issue in ("s1", "s2"):
        claims.claim(store, store.issue(issue), ME, ME, f"{issue}-branch", queue.DRAFT_HAND, 1)
    approve_everything(store)
    return store


def test_stories_the_owner_drafted_stay_open_so_a_crew_operator_joins_and_starts_them(clone: Path):
    store = drafted_by_the_owner()
    assert [store.issue(issue)["assignee"] for issue in ("s1", "s2")] == [None, None]
    other, seen = seen_by(store, BEA, cap=2)
    assert seen.reading is not None and [i.kind for i in seen.reading.waiting] == [crew.JOIN]
    joined(store, BEA)
    other, seen = seen_by(store, BEA, cap=2)
    assert reconcile(seen, other) == launched(other, clone, BEA, "ACME-1", "ACME-2")


@pytest.mark.parametrize("live", [False, True])
def test_a_crew_build_claim_after_the_owners_draft_resets_only_the_owners_hand_row(clone: Path, live: bool):
    store = drafted_by_the_owner()
    joined(store, BEA)
    other = store.operator(BEA, BEA)
    claims.claim(other, other.issue("s1"), BEA, BEA, "acme-1-orders", queue.STORY_HAND, 2)
    sessions = (row("ACME-1", "working", "busy"),) if live else (row("ACME-1", "stopped"),)
    found = reconcile(facts(store, *sessions, hands=(held(kind=queue.DRAFT_HAND),), cap=2), store)
    line = f"ACME-1 now belongs to {BEA}; its hand is stopped"
    reset = (
        Stop("hand-ACME-1", "id-ACME-1", line, say=line, reassigned="s1")
        if live
        else Leave("hand-ACME-1", "s1", (reassign.marker("s1"),))
    )
    assert [a for a in found if not isinstance(a, Flush)] == [reset, launch(store, clone, "ACME-2")]


def reassigned_to(owner: str) -> FakeStore:
    store = building()
    store.set_project_lead(P1, ME)
    store.set_issue_state("s1", IN_PROGRESS)
    store.assign("s1", owner)
    claim = {"by": ME, "name": ME, "branch": "acme-1-orders"}
    store.put_record("s1", Record(claims.KIND, "s1", ME, "agent:engine", claim))
    return store


def test_a_story_reassigned_to_an_operator_who_never_joined_starts_fresh_there(clone: Path):
    other, seen = seen_by(reassigned_to(BEA), BEA, cap=2)
    assert seen.reading is not None and seen.reading.crewed == []
    assert [f.project["name"] for f in seen.reading.assigned] == ["Alpha"]
    assert reconcile(seen, other) == launched(other, clone, BEA, "ACME-1")


def test_a_live_hand_in_a_feature_this_operator_does_not_crew_is_still_stopped(clone: Path):
    live = row("ACME-1", "working", "busy")
    other, seen = seen_by(reassigned_to(ME), BEA, live, cap=2)
    line = f"ACME-1 now belongs to {ME}; its hand is stopped"
    assert reconcile(seen, other) == [Stop("hand-ACME-1", "id-ACME-1", line, say=line, reassigned="s1")]


def test_a_question_on_a_story_assigned_here_reaches_this_queue_without_a_join(clone: Path):
    store = reassigned_to(BEA)
    other = store.operator(BEA, BEA)
    store_asked(other, "s1")
    _, seen = seen_by(other, BEA)
    assert seen.reading is not None
    assert [(i.kind, i.ref) for i in seen.reading.waiting] == [("question", "ACME-1"), (crew.JOIN, "Alpha")]


def test_the_owners_engine_marks_an_approved_feature_until_its_digest_is_kept(clone: Path):
    store = named(building())
    store.set_project_lead(P1, ME)
    [mark] = [a for a in reconcile(facts(store, cap=0), store) if isinstance(a, MarkApproved)]
    kept = {mark.key: mark.digest}
    assert [a for a in reconcile(facts(store, cap=0, mirrored=kept), store) if isinstance(a, MarkApproved)] == []
    assert [a for a in reconcile(facts(store, cap=0, me="viewer-3"), store) if isinstance(a, MarkApproved)] == []


def test_a_cut_is_carried_out_once(clone: Path):
    store = cut_building()
    store.set_issue_state("s1", "Done")
    cuts.cut(store, "ACME", features.of_project(store, "ACME", P1), "deadline", ME, "n1")
    _, seen = seen_by(store, ME, row("ACME-2", "working", "busy"))
    line = "ACME-2 was cut from Alpha"
    carried = [Stop("hand-ACME-2", "id-ACME-2", line, say=line)]
    carried += [ClosePull("pull:ACME-2", "s2", "ACME-2", "Alpha", clone, "acme-2-receipts")]
    assert [a for a in reconcile(seen, store) if isinstance(a, Stop | ClosePull)] == carried
    store.put_record("s2", Record(cuts.PULL_CLOSED, "acme-2-receipts", "acme-2-receipts", chores.ENGINE, {}))
    _, seen = seen_by(store, ME, row("ACME-2", "stopped"))
    assert [a for a in reconcile(seen, store) if isinstance(a, Stop | ClosePull)] == []


def test_a_reshaped_story_starts_a_fresh_hand_in_its_kept_worktree(clone: Path):
    store = alone()
    store.assign("s1", ME)
    store.set_issue_state("s1", IN_PROGRESS)
    claim = {"by": ME, "name": ME, "branch": "acme-1-orders", "launch": queue.STORY_HAND}
    store.put_record("s1", Record(claims.KIND, "s1", ME, claims.AUTHOR, claim))
    store.put_record("s1", Record(WORKTREE, "s1", "acme-1-orders", "agent:build", {"branch": "acme-1-orders"}))
    started(store)
    stopped = (row("ACME-1", "stopped"),)
    assert reconcile(facts(store, *stopped, hands=(held(),)), store) == [nudge(store)]
    store.put_record("s1", Record(cuts.RESHAPED, P1, "n1", cuts.AUTHOR, {"from": P1, "by": ME}))
    assert queue.last_start(store.records("s1")) is None
    assert reconcile(facts(store, *stopped, hands=(held(),)), store) == [launch(store, clone)]
    assert worktree_branch(story(store, "ACME-1"), store.records("s1")) == "acme-1-orders"


def test_a_read_taken_before_a_reshape_launches_no_hand_for_a_moved_story(clone: Path):
    store = building()
    before = facts(store, cap=2)
    assert [a.ref for a in reconcile(before, store) if isinstance(a, Launch)] == ["ACME-1", "ACME-2"]
    cuts.reshape(store, "ACME", features.of_project(store, "ACME", P1), ME, "n1")
    stale = replace(before, reading=replace(before.reading, team_records=reading_records(store)))
    assert [a for a in reconcile(stale, store) if isinstance(a, Launch | Resume)] == []


def test_a_stopped_hand_whose_story_moved_to_a_parked_feature_is_not_resumed(clone: Path):
    store = building()
    cuts.reshape(store, "ACME", features.of_project(store, "ACME", P1), ME, "n1")
    _, seen = seen_by(store, ME, row("ACME-1", "stopped"), cap=2)
    seen = replace(seen, hands={"hand-ACME-1": held()}, pending=[mail()])
    assert [a for a in reconcile(seen, store) if isinstance(a, Launch | Resume)] == []


def parked_hand(store: FakeStore, at: int = 1795000000000) -> tuple[str, Facts]:
    parked = create_id("ACME:Guest book (reshaped)", features.PURPOSE)
    store.create_project(parked, "ACME", "Guest book (reshaped)", "", [features.FEATURE_LABEL])
    store.create_issue("s9", "ACME", "Guests", "Outcome: a guest signs.", parked, ["widgets"])
    ref = store.issue("s9")["identifier"]
    unheard = mail(hand=fleet.hand_name(ref))
    stopped = row(ref, "stopped", at=at)
    return ref, facts(store, stopped, hands=(held(ref, issue="s9"),), pending=(unheard,), unheard={1})


def cut_s9(store: FakeStore) -> None:
    cut = {"cause": cuts.RESHAPED, "ref": "ACME-3"}
    store.put_record(settings.issue_id("ACME"), Record(cuts.KIND, cuts.subject(P1, "s9"), "n1", cuts.AUTHOR, cut))


def test_a_hand_moved_to_a_parked_feature_holds_no_slot_a_building_story_needs(clone: Path):
    store = alone()
    cut_s9(store)
    _, found = parked_hand(store)
    found = replace(found, reading=replace(found.reading, team_records=reading_records(store)))
    assert reconcile(found, store) == [launch(store, clone)]


def test_a_hand_in_a_feature_left_out_of_the_read_still_gets_its_mail(clone: Path):
    store = alone()
    ref, found = parked_hand(store)
    body = f"body 1\n\nThen acknowledge with: deckhand mail apply {ref} ack 1"
    resumed = Resume(fleet.hand_name(ref), f"sid-{ref}", f"/w/{ref.lower()}", body, (1,))
    assert reconcile(found, store) == [resumed]


def test_a_hand_started_after_its_story_was_cut_still_gets_its_mail(clone: Path):
    store = alone()
    cut_s9(store)
    ref, found = parked_hand(store, at=4102444800000)
    found = replace(found, reading=replace(found.reading, team_records=reading_records(store)))
    body = f"body 1\n\nThen acknowledge with: deckhand mail apply {ref} ack 1"
    resumed = Resume(fleet.hand_name(ref), f"sid-{ref}", f"/w/{ref.lower()}", body, (1,))
    assert reconcile(found, store) == [resumed]


def reading_records(store: FakeStore) -> dict[tuple[str, str], Record]:
    return {(r.kind, r.subject): r for r in store.records(settings.issue_id("ACME"))}


def test_a_stopped_spike_is_stopped_once(clone: Path):
    store, hand = empty_feature(), spike_hand(clone)
    box = {"minutes": 120, "asked_at": "2026-12-01T09:00:00Z", "boxes": 1, "stopped": True}
    line = f"spike {hand.ref} was stopped at its box; a fact resting on it reads unverified"
    live = spike_row(hand.ref, "idle", "idle")
    found = reconcile(facts(store, live, hands=(hand,), boxes={hand.ref: box}), store)
    assert found == [Stop(hand.name, "id-x", line, say=line)]
    gone = spike_row(hand.ref, "stopped")
    assert reconcile(facts(store, gone, hands=(hand,), boxes={hand.ref: box}), store) == []
    assert reconcile(facts(store, live, hands=(hand,), boxes={hand.ref: box | {"stopped": False}}), store) == []


def test_an_answered_spike_is_stopped_and_gives_back_its_slot(clone: Path):
    store, hand = empty_feature(), spike_hand(clone)
    working = spike_row(hand.ref, "working", "busy")
    asking = spike_row(hand.ref, "blocked", "busy") | {"waitingFor": fleet.PERMISSION}
    for live in (working, asking):
        assert reconcile(facts(store, live, hands=(hand,), cap=2), store) == []
    spike_answered(store)
    store.create_issue("s9", "ACME", "Orders", "Outcome.", P1, [])
    for live in (working, asking):
        assert reconcile(facts(store, live, hands=(hand,), cap=2), store) == [Stop(hand.name, "id-x", "answered")]
    gone = spike_row(hand.ref, "stopped")
    assert fleet.slots_used(fleet.sessions(Shell(gone)).sessions) == 0
    assert reconcile(facts(store, gone, hands=(hand,), cap=2), store) == []


def test_only_the_owners_engine_writes_the_report_and_only_once():
    store = released([])
    store.set_project_lead(P1, ME)
    _, seen = seen_by(store, ME)
    assert [a for a in reconcile(seen, store) if isinstance(a, Close)] == [
        Close(P1, "ACME", features.of_project(store, "ACME", P1))
    ]
    other, seen = seen_by(store, "viewer-2")
    assert [a for a in reconcile(seen, other) if isinstance(a, Close)] == []
    close.write(store, "ACME", features.of_project(store, "ACME", P1), datetime(2026, 11, 17, 12, tzinfo=UTC))
    _, seen = seen_by(store, ME)
    assert [a for a in reconcile(seen, store) if isinstance(a, Close)] == []


def test_a_released_feature_with_every_story_canceled_is_closed_and_leaves_the_read():
    store = released([])
    store.set_project_lead(P1, ME)
    for id in ("s1", "s2"):
        store.set_issue_state(id, "Canceled")
    _, seen = seen_by(store, ME)
    assert [a for a in reconcile(seen, store) if isinstance(a, Close)] == [
        Close(P1, "ACME", features.of_project(store, "ACME", P1))
    ]
    close.write(store, "ACME", features.of_project(store, "ACME", P1), datetime(2026, 11, 17, 12, tzinfo=UTC))
    _, seen = seen_by(store, ME)
    assert seen.reading is not None and seen.reading.closing == []


def test_a_feature_with_an_open_chore_is_not_closed_yet():
    store = released()
    store.set_project_lead(P1, ME)
    _, seen = seen_by(store, ME)
    assert seen.reading is not None and [f.project["id"] for f in seen.reading.closing] == [P1]
    assert [a for a in reconcile(seen, store) if isinstance(a, Close)] == []


def closes(seen: Facts, store: FakeStore) -> list[str]:
    found = [a for a in reconcile(seen, store) if isinstance(a, Close)]
    for action in found:
        close.write(store, "ACME", action.feature, datetime(2026, 11, 17, 12, tzinfo=UTC))
    return [action.feature.project["name"] for action in found]


def test_a_feature_released_while_another_holds_a_person_chore_closes_after_its_release(
    state: Path, capsys: pytest.CaptureFixture[str]
):
    store = released(["rotate the webhook secret"])
    store.set_project_lead(P1, ME)
    After(store).apply(["ACME-1", "person", "1", "--why", "the secret lives in the vault", *TEAM])
    beta = opened_next(store)
    store.set_project_lead(beta, ME)
    clock_started(store, "2026-11-23T00:00:00Z", beta)
    store.set_issue_state("s3", "Done")
    _, seen = seen_by(store, ME)
    assert seen.reading is not None and seen.reading.facts["feature"] == "Beta"
    assert closes(seen, store) == []
    assert not [item for item in seen.reading.waiting if item.kind == close.KIND]
    answered(state, Decide(store), capsys, ["after-merge", "ACME-1", "--item", "1"], "Done")
    _, seen = seen_by(store, ME)
    assert sorted(closes(seen, store)) == ["Alpha", "Beta"]
    _, seen = seen_by(store, ME)
    assert seen.reading is not None and closes(seen, store) == []
    assert sorted(item.ref for item in seen.reading.waiting if item.kind == close.KIND) == ["Alpha", "Beta"]


def test_a_chore_in_a_teammates_open_feature_holds_the_close(clone: Path):
    store = released([])
    store.set_project_lead(P1, ME)
    beta = opened_next(store)
    store.set_project_lead(beta, "viewer-2")
    store.create_issue("s4", "ACME", "Four", "Outcome.", beta, [])
    store.put_record("s3", Record(implplan.PURPOSE, "s3", "p1", "agent:implplan", manifest(after_merge=CHORES)))
    store.set_issue_state("s3", "Done")
    _, seen = seen_by(store, ME)
    assert seen.reading is not None and [f.project["name"] for f in seen.reading.others] == ["Beta"]
    assert closes(seen, store) == []


@pytest.mark.parametrize("lead", [ME, "viewer-2"])
def test_a_planned_chore_of_an_unmerged_story_holds_no_close(clone: Path, lead: str):
    store = released([])
    store.set_project_lead(P1, ME)
    beta = opened_next(store)
    store.set_project_lead(beta, lead)
    store.put_record("s3", Record(implplan.PURPOSE, "s3", "p1", "agent:implplan", manifest(after_merge=CHORES)))
    _, seen = seen_by(store, ME)
    assert closes(seen, store) == ["Alpha"]


def test_a_canceled_feature_retires_while_a_chore_is_open_elsewhere(state: Path, capsys: pytest.CaptureFixture[str]):
    store = released(["rotate the webhook secret"])
    store.set_project_lead(P1, ME)
    After(store).apply(["ACME-1", "person", "1", "--why", "the secret lives in the vault", *TEAM])
    beta = opened_next(store)
    store.set_project_lead(beta, ME)
    clock_started(store, "2026-11-23T00:00:00Z", beta)
    store.set_issue_state("s3", "Canceled")
    _, seen = seen_by(store, ME)
    assert closes(seen, store) == ["Beta"]


def test_a_signed_story_linear_has_not_finished_is_checked_against_github(tmp_path: Path):
    from deckhand.actions import SettleMerge
    from tests.test_merged import alpha, signed

    store, clone = alpha(), tmp_path / "widgets"
    signed(store)
    found = facts(store, clones={"widgets": clone}, policies={clone: Policy("widgets")})
    settles = [a for a in reconcile(found, store) if isinstance(a, SettleMerge)]
    assert settles == [SettleMerge("merged:ACME-1", "s1", "ACME-1", "acme-1-one", clone)]


def relean(store: FakeStore) -> FakeStore:
    store.assign("s1", ME)
    store.assign("s2", ME)
    decided_by_person(store, "lean", "s1", "Not needed", ["s1"])
    approved(store)
    started(store, "s1")
    started(store, "s2")
    decided_by_person(store, "lean", "s1", "Prove it in Lean", ["s1"])
    approved(store)
    return store


def test_a_reapproval_tells_the_hand_of_each_story_it_changed_once(clone: Path):
    store = relean(ready_with_an_algorithm_story())
    sessions = (row("ACME-1", "working", "busy"), row("ACME-2", "working", "busy"))
    hands = (held("ACME-1"), held("ACME-2", issue="s2"))
    feature = features.current(store, "ACME")
    assert feature is not None and feature.approval is not None
    key = "approved:s1:n1"
    body = wakes.approval_body(story(store, "ACME-1"), feature.approval)
    assert "- proof: now Lean\n" in body
    expected = [Post("hand-ACME-1", key, wakes.APPROVAL, body, "s1", None)]
    assert reconcile(facts(store, *sessions, hands=hands, cap=2), store) == expected
    assert reconcile(facts(store, *sessions, hands=hands, cap=2, posted=frozenset({key})), store) == []


def test_a_hand_started_after_the_reapproval_is_not_told(clone: Path):
    store = relean(ready_with_an_algorithm_story())
    started(store, "s1")
    sessions = (row("ACME-1", "working", "busy"), row("ACME-2", "working", "busy"))
    hands = (held("ACME-1"), held("ACME-2", issue="s2"))
    assert reconcile(facts(store, *sessions, hands=hands, cap=2), store) == []


def test_each_reapproval_of_a_lean_flip_and_back_tells_the_hand(clone: Path):
    store = relean(ready_with_an_algorithm_story())
    sessions = (row("ACME-1", "working", "busy"), row("ACME-2", "working", "busy"))
    hands = (held("ACME-1"), held("ACME-2", issue="s2"))
    posted: set[str] = set()
    for answer, nonce in (("Not needed", "n2"), ("Prove it in Lean", "n3")):
        posted |= {
            a.key for a in reconcile(facts(store, *sessions, hands=hands, cap=2, posted=frozenset(posted)), store)
        }
        decided_by_person(store, "lean", "s1", answer, ["s1"])
        approved(store, nonce)
    posted |= {a.key for a in reconcile(facts(store, *sessions, hands=hands, cap=2, posted=frozenset(posted)), store)}
    assert posted == {"approved:s1:n1", "approved:s1:n2", "approved:s1:n3"}


def test_a_story_with_no_hand_row_gets_no_approval_post(clone: Path):
    store = relean(ready_with_an_algorithm_story())
    sessions = (row("ACME-1", "working", "busy"), row("ACME-2", "working", "busy"))
    assert [a for a in reconcile(facts(store, *sessions, cap=2), store) if isinstance(a, Post)] == []


def change_asked(store: FakeStore) -> Record:
    from tests.test_queue import summarized

    store.assign("s1", ME)
    started(store)
    summarized(store, "s1", "c2")
    records = store.records("s1")
    version = signoff.version_at(records, "s1", "c2")
    data = {"answer": signoff.NOT_YET, "note": "Use a matrix job", "nonce": "n9", "by": ME}
    store.put_record("s1", Record(signoff.KIND, "s1", str(version), "person:sess", data))
    store.put_record("s1", Record(asks.WAKE, "s1", "n9", HAND, {"decision": signoff.KIND}))
    return next(r for r in store.records("s1") if r.kind == signoff.KIND)


def headed(head: str | None) -> Callable[[Path], str | None]:
    return lambda worktree: head


CHANGE_TURN = {"turn_started": AFTER, "turn_ended": "2999-01-01T00:00:01.000Z"}


def lifted(store: FakeStore, head: str | None, session: dict | None = None, hand: HandRow | None = None) -> list:
    hands = (hand or held(**CHANGE_TURN),)
    return leaves(reconcile(facts(store, session or row("ACME-1", "idle"), hands=hands, heads=headed(head)), store))


def leaves(found: list[Action]) -> list[Action]:
    return [action for action in found if isinstance(action, Leave)]


def test_a_hand_that_stops_after_its_change_wake_at_the_same_head_ends_the_change(clone: Path):
    store = alone()
    asked_for = change_asked(store)
    turn = {"turn_started": AFTER, "turn_ended": "2999-01-01T00:00:01.000Z"}
    found = reconcile(facts(store, row("ACME-1", "idle"), hands=(held(**turn),), heads=headed("c2")), store)
    assert leaves(found) == [Leave("hand-ACME-1", "s1", (signoff.change_ended("s1", asked_for, "c2"),))]


def test_a_hand_resumed_for_its_change_wake_that_stops_ends_the_change(clone: Path):
    store = alone()
    asked_for = change_asked(store)
    turn = {"turn_started": BEFORE, "resumed": AFTER, "turn_ended": "2999-01-01T00:00:01.000Z"}
    found = reconcile(facts(store, row("ACME-1", "idle"), hands=(held(**turn),), heads=headed("c2")), store)
    assert leaves(found) == [Leave("hand-ACME-1", "s1", (signoff.change_ended("s1", asked_for, "c2"),))]


def test_a_turn_from_before_the_change_wake_leaves_the_change_held(clone: Path):
    store = alone()
    change_asked(store)
    turn = {"turn_started": BEFORE, "turn_ended": "2000-01-01T00:00:01.000Z"}
    assert leaves(reconcile(facts(store, row("ACME-1", "idle"), hands=(held(**turn),)), store)) == []


def test_a_hand_that_stops_on_a_question_keeps_the_change_held(clone: Path):
    store = alone()
    change_asked(store)
    found = {"question": "Which runner should the matrix use?", "options": ["Linux", "Both"], "why": "Cost."}
    store.put_record("s1", asks.question_record("s1", found))
    assert lifted(store, "c2") == []


def test_a_hand_waiting_on_a_prompt_keeps_the_change_held(clone: Path):
    store = alone()
    change_asked(store)
    waiting = row("ACME-1", "idle", "idle") | {"waitingFor": fleet.PERMISSION}
    assert lifted(store, "c2", waiting) == []


def test_a_failed_turn_keeps_the_change_held(clone: Path):
    store = alone()
    change_asked(store)
    assert lifted(store, "c2", hand=held(**CHANGE_TURN, turn_failures=1)) == []


def test_a_head_moved_past_the_summary_keeps_the_change_held(clone: Path):
    store = alone()
    change_asked(store)
    assert lifted(store, "c3") == []


def test_an_unknown_head_keeps_the_change_held(clone: Path):
    store = alone()
    change_asked(store)
    assert lifted(store, None) == []


def test_a_review_commit_built_for_tuicr_is_seeded_on_the_worker(tmp_path: Path):
    from deckhand import signoff
    from deckhand.actions import Seed
    from tests.test_merged import alpha

    store, clone = alpha(), tmp_path / "widgets"
    store.put_record("s1", Record("worktree", "s1", "1", "agent:build", {"branch": "acme-1-one"}))
    data = {"head": "c2", "base": "b0", "sha": "r1", "hunks": [{"path": "f.txt", "reason": "contract site"}]}
    store.put_record("s1", Record(signoff.TUICR, "s1", "c2", "agent:signoff", data))
    found = facts(store, clones={"widgets": clone}, policies={clone: Policy("widgets")})
    seeds = [a for a in reconcile(found, store) if isinstance(a, Seed)]
    worktree = clone / ".worktrees" / "acme-1-one"
    assert seeds == [Seed("seed:ACME-1", "s1", worktree, "b0", "r1", (("f.txt", "contract site"),))]


def test_the_owners_engine_wants_an_approved_feature_planned_until_its_digest_is_kept(clone: Path):
    store = building()
    store.set_project_lead(P1, ME)
    store.set_project_status(P1, "backlog")
    [status] = [a for a in reconcile(facts(store, cap=0), store) if isinstance(a, ProjectStatus)]
    assert (status.project, status.kind) == (P1, "planned")
    kept = {status.key: status.digest}
    assert [a for a in reconcile(facts(store, cap=0, mirrored=kept), store) if isinstance(a, ProjectStatus)] == []
    assert [a for a in reconcile(facts(store, cap=0, me="viewer-3"), store) if isinstance(a, ProjectStatus)] == []


def test_the_owners_engine_completes_a_released_feature_before_its_close():
    store = released([])
    store.set_project_lead(P1, ME)
    store.set_project_status(P1, "started")
    _, seen = seen_by(store, ME)
    found = [(type(a).__name__, getattr(a, "kind", "")) for a in reconcile(seen, store)]
    assert found.index(("ProjectStatus", "completed")) < found.index(("Close", ""))


def test_an_urgent_feature_read_second_takes_the_one_free_slot(clone: Path):
    store = building()
    found = facts(store, cap=1)
    alpha = found.reading.crewed[0]
    low = replace(alpha, stories=[s for s in alpha.stories if s["id"] == "s1"])
    urgent = replace(
        alpha, project=alpha.project | {"priority": 1}, stories=[s for s in alpha.stories if s["id"] == "s2"]
    )
    both = replace(found, reading=replace(found.reading, crewed=[low, urgent]))
    assert [a.ref for a in reconcile(both, store) if isinstance(a, Launch)] == ["ACME-2"]


def test_a_project_status_never_takes_the_one_free_slot_from_a_launch(clone: Path):
    store = building()
    store.set_project_lead(P1, ME)
    store.set_project_status(P1, "backlog")
    found = reconcile(facts(store, cap=1), store)
    assert [a.ref for a in found if isinstance(a, Launch)] == ["ACME-1"]
    assert [a.kind for a in found if isinstance(a, ProjectStatus)] == ["planned"]


# A second open feature keeps the read, so the closed one leaves it and no later tick moves its status.
def test_a_close_beside_a_second_feature_leaves_the_closed_project_completed(clone: Path):
    store = released([])
    store.set_project_lead(P1, ME)
    store.set_project_status(P1, "started")
    store.set_project_lead(opened_next(store), ME)
    _, seen = seen_by(store, ME)
    [closing] = [a for a in reconcile(seen, store) if isinstance(a, Close)]
    close.write(store, "ACME", closing.feature, datetime(2026, 11, 17, 12, tzinfo=UTC))
    _, seen = seen_by(store, ME)
    assert [a for a in reconcile(seen, store) if isinstance(a, ProjectStatus) and a.project == P1] == []
    assert store.project(P1)["status"] == "completed"


def test_a_released_feature_with_open_chores_is_completed_by_the_mirror(clone: Path):
    store = released()
    store.set_project_lead(P1, ME)
    store.set_project_status(P1, "started")
    _, seen = seen_by(store, ME)
    found = reconcile(seen, store)
    assert [(a.project, a.kind) for a in found if isinstance(a, ProjectStatus)] == [(P1, "completed")]
    assert [a for a in found if isinstance(a, Close)] == []


def test_a_chore_hand_that_told_the_captain_something_is_still_nudged(clone: Path):
    store = released(CHORES[:1])
    opened_next(store)
    store.put_record("s1", asks.said_record("s1", "It needs a key.", store.records("s1")))
    actions = reconcile(idle_facts(store, held(turn_ended=ENDED)), store)
    assert [a.kind for a in actions if isinstance(a, Post) and a.name == "hand-ACME-1"] == [wakes.NUDGE]


def test_a_hand_that_never_started_stays_the_persons_item_after_the_captains_restart(clone: Path):
    store = alone()
    store.assign("s1", ME)
    started(store)
    hand, idle = held(turn_started=None, restarts=1), frozenset({"ACME-1"})
    assert stalled_lines(store, row("ACME-1", "working", "busy"), hand, idle) == [STUCK]
    store.put_record("s1", asks.said_record("s1", "Go on.", store.records("s1"), asks.REPLIED))
    assert stalled_lines(store, row("ACME-1", "working", "busy"), hand, idle) == [STUCK]
    read = fleet.claimed(fleet.sessions(Shell(row("ACME-1", "working", "busy"))), {hand.name: hand}, "")
    feature = features.current(store, "ACME")
    found = queue.items(
        store, "ACME", feature, ME, read, lambda _: Policy("widgets"), restarts={"ACME-1": 1}, idle=idle
    )
    [item] = [i for i in found if i.kind == stalls.STALLED]
    assert (item.state, item.next) == (queue.ASKS, ["decide context stalled ACME-1"])


def at_sign_off(clone: Path) -> FakeStore:
    store = merged_with_two_open(clone)
    store.assign("s2", ME)
    store.assign("s3", ME)
    started(store, "s2")
    started(store, "s3")
    summarized(store, "s2", "c2")
    return store


def persons_words(store: FakeStore, answer: str = signoff.NOT_YET, note: str = "Why awk?") -> Record:
    version = signoff.version_at(store.records("s2"), "s2", "c2")
    words = {"note": note} if note else {}
    data = {"answer": answer, "nonce": "n9", "by": ME} | words
    store.put_record("s2", Record(signoff.KIND, "s2", str(version), "person:sess", data))
    store.put_record("s2", Record(asks.WAKE, "s2", "n9", HAND, {"decision": signoff.KIND}))
    return next(r for r in store.records("s2") if r.kind == signoff.KIND)


def synced(store: FakeStore, head: str | None = "c2") -> dict[str, Path | None]:
    sessions = (row("ACME-2", "working", "busy"), row("ACME-3", "working", "busy"))
    hands = (held("ACME-2", issue="s2"), held("ACME-3", issue="s3"))
    found = reconcile(facts(store, *sessions, hands=hands, cap=2, heads=headed(head)), store)
    return {a.name: a.clash for a in found if isinstance(a, Post) and a.kind in (wakes.SYNC, wakes.UNBLOCKED)}


HELD, SENT = {"hand-ACME-2": Path("/w/acme-2"), "hand-ACME-3": None}, {"hand-ACME-2": None, "hand-ACME-3": None}


def test_a_sibling_merge_waits_behind_a_sign_off_unless_the_branch_conflicts(clone: Path):
    store = at_sign_off(clone)
    assert synced(store) == HELD
    persons_words(store)
    assert synced(store) == HELD


def test_a_story_signed_off_hears_of_the_merge_only_once_its_sign_off_is_void(clone: Path):
    store = at_sign_off(clone)
    sign = persons_words(store, signoff.SIGN, "")
    assert synced(store) == HELD
    store.put_record("s2", signoff.void_record("s2", sign, signoff.CONFLICT, signoff.CONFLICT))
    assert synced(store) == SENT


def test_a_head_that_moved_under_the_sign_off_hears_of_the_merge_at_once(clone: Path):
    store = at_sign_off(clone)
    persons_words(store)
    assert synced(store, "c3") == SENT
    assert synced(store, None) == SENT


def test_a_story_whose_review_is_not_done_hears_of_the_merge_at_once(clone: Path):
    store = at_sign_off(clone)
    store.put_record("s2", Record("checks", "s2", "c2", "agent:checks", {"head": "c2", "passed": False}))
    assert synced(store) == SENT


def test_a_story_that_waited_for_the_merged_one_is_never_held(clone: Path):
    store = at_sign_off(clone)
    store.relate("s1", "s2")
    assert synced(store) == SENT


def test_an_answer_and_a_sibling_merge_at_once_reach_the_person_and_keep_the_head(clone: Path):
    from deckhand import talk

    store = at_sign_off(clone)
    asked_for = persons_words(store)
    [item] = talk.items(asked_for)
    store.relate("s1", "s3")
    store.put_record("s2", talk.reply_record("s2", asked_for, {item["id"]: "Yes, awk is idiomatic here."}))
    assert synced(store) == HELD
    ready = [i for i in waiting(store) if i.ref == "ACME-2"]
    assert [(i.kind, i.state, i.next) for i in ready] == [(talk.REPLY, queue.ASKS, ["/deckhand:signoff ACME-2"])]


def test_a_hand_that_stops_with_its_answer_unread_still_ends_the_change(clone: Path):
    from deckhand import talk

    store = alone()
    asked_for = change_asked(store)
    [item] = talk.items(asked_for)
    store.put_record("s1", talk.reply_record("s1", asked_for, {item["id"]: "Done."}))
    assert lifted(store, "c2") == [Leave("hand-ACME-1", "s1", (signoff.change_ended("s1", asked_for, "c2"),))]
