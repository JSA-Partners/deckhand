from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from deckhand import (
    approval,
    asks,
    chores,
    claims,
    clone_items,
    close,
    cuts,
    deadline,
    features,
    fleet,
    gaps,
    idle,
    implplan,
    planning,
    policy,
    queue,
    review,
    review_gaps,
    sections,
    settings,
    settle,
    signoff,
    spikes,
    stalls,
)
from deckhand.features import FEATURE_LABEL
from deckhand.fleet import Fleet, Session
from deckhand.ops import create_id
from deckhand.policy import Policy
from deckhand.records import HAND, Record, content_hash, iso
from deckhand.status import item_key
from deckhand.step import Refusal
from deckhand.store.fake import FakeStore
from deckhand.store.local import default_path
from deckhand.store.state import HandRow, LocalState
from deckhand.summary import ChangeSummary, ToCheck
from tests.test_chores import opened_next, released
from tests.test_clock import budgeted
from tests.test_clock import started as clocked
from tests.test_feature_approval import P1, approve_everything, approved_while_drafting, reapprove, setup
from tests.test_implplan import manifest
from tests.test_review import done, id_of
from tests.test_sections import sample
from tests.test_step_after import CHORES
from tests.test_step_build import repo, state
from tests.test_step_review import raw
from tests.test_step_signoff import not_ready_options, ready, sign

__all__ = ["repo", "state"]

ME = "viewer-1"
OTHER = "someone-else"
SUMMARY = ChangeSummary([], [], [], None, [ToCheck("src/a.py:1", "the charge")])


class Clock:
    def __init__(self) -> None:
        self.ms = 1795000000000

    def __call__(self) -> str:
        self.ms += 1000
        return iso(self.ms)


def alpha(planning: bool = False) -> FakeStore:
    store = setup(FakeStore(now=Clock()))
    if not planning:
        approve_everything(store)
    store.assign("s1", ME)
    store.assign("s2", ME)
    return store


def waiting(
    store: FakeStore, me: str = ME, sessions: tuple = (), note: str = "", second: bool = False, now: float | None = None
):
    feature = features.open_feature(store, "ACME")
    policy = Policy("widgets", second_signoff=second)
    read, when = Fleet(list(sessions), note), datetime.fromtimestamp(now, UTC) if now is not None else None
    return queue.items(store, "ACME", feature, me, read, lambda story: policy, now=when)


def kinds(items: list[queue.Item]) -> list[tuple[str, int, str]]:
    return [(i.kind, i.rank, i.ref) for i in items]


def hand(ref: str, state: str, status: str | None, waiting_for: str | None = None, at: str = "") -> Session:
    return Session(f"id-{ref}", fleet.hand_name(ref), f"sid-{ref}", "/w", at, state, status, waiting_for)


def summarized(store: FakeStore, story: str, head: str) -> None:
    store.put_record(story, Record(implplan.PURPOSE, story, "plan1", "agent:implplan", manifest()))
    store.put_record(story, review.round_record(story, "plan", review.RoundPlan(1, False, ""), "plan1", []))
    store.put_record(story, review.round_record(story, "branch", review.RoundPlan(1, False, ""), head, [], head))
    store.put_record(story, Record("checks", story, head, "agent:checks", {"head": head, "passed": True}))
    store.put_record(story, signoff.summary_record(story, head, SUMMARY))


def p1_round(store: FakeStore, head: str) -> str:
    found = review.parse_findings(json.dumps([raw(severity="P1", path="src/a.py")]))
    round = review.round_record("s1", "branch", review.RoundPlan(2, True, head), f"{head}-p1", found, head)
    store.put_record("s1", round)
    return review.finding_id(found[0], "branch")


def asked(store: FakeStore, story: str, text: str = "Which queue?") -> None:
    found = asks.parse_question(json.dumps({"question": text, "options": ["Redis", "SQS"], "why": "Both fit."}))
    store.put_record(story, asks.question_record(story, found))


def started(store: FakeStore, story: str, launch: str = "story") -> None:
    store.put_record(story, Record(asks.HAND_START, story, "v1", HAND, {"kind": launch, "session": "hand"}))


def chore(store: FakeStore, story: str) -> None:
    store.put_record(story, Record(implplan.PURPOSE, story, "p1", "agent:implplan", manifest(after_merge=["rotate"])))
    store.put_record(story, chores.after_record(chores.AFTER_PERSON, story, 1, "rotate", {"why": "the vault"}))
    store.set_issue_state(story, "Done")


def every_kind(store: FakeStore) -> tuple:
    summarized(store, "s1", "c2")
    store.put_record("s1", asks.proposal_record("f1", "v1", "out of scope"))
    edit = asks.parse_edit(json.dumps({"path": ".claude/settings.json", "change": "allow npm", "why": "tests"}))
    store.put_record("s1", asks.edit_record("s1", edit))
    asked(store, "s1")
    chore(store, "s2")
    started(store, "s1")
    return (hand("ACME-1", "failed", None),)


def test_rank_order_across_all_kinds():
    store = alpha(planning=True)
    sessions = every_kind(store)
    assert kinds(waiting(store, sessions=sessions)) == [
        ("finding", 1, "ACME-1"),
        ("after-merge", 2, "ACME-2"),
        ("planning", 3, "Alpha"),
        ("config-edit", 4, "ACME-1"),
        ("question", 4, "ACME-1"),
    ]


def test_a_story_with_an_open_finding_item_shows_no_signoff_item():
    store = alpha()
    summarized(store, "s1", "c2")
    assert kinds(waiting(store)) == [("sign-off", 0, "ACME-1")]
    store.put_record("s1", asks.proposal_record("f1", "v1", "out of scope"))
    assert kinds(waiting(store)) == [("finding", 1, "ACME-1")]
    store.put_record("s1", Record(review.DECISION, "f1", "v1", "person:pat", {"answer": review.ACCEPT}))
    assert kinds(waiting(store)) == [("sign-off", 0, "ACME-1")]


def test_the_signoff_item_needs_a_summary_at_head_and_nothing_left_for_the_hand():
    store = alpha()
    store.put_record("s1", signoff.summary_record("s1", "c2", SUMMARY))
    assert waiting(store) == []
    summarized(store, "s1", "c2")
    assert kinds(waiting(store)) == [("sign-off", 0, "ACME-1")]


def test_an_open_accepted_p1_holds_back_the_sign_off_item():
    store = alpha()
    summarized(store, "s1", "c2")
    finding = p1_round(store, "c2")
    store.put_record("s1", Record(review.DECISION, finding, "v1", "person:pat", {"answer": review.ACCEPT}))
    assert waiting(store) == []


def test_the_queue_and_the_pin_agree_on_an_open_accepted_p1(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    assert kinds(waiting(store, me=store.viewer()["id"])) == [("sign-off", 0, "ACME-1")]
    finding = p1_round(store, "c2")
    store.put_record("s1", Record(review.DECISION, finding, "v1", "person:pat", {"answer": review.ACCEPT}))
    assert waiting(store, me=store.viewer()["id"]) == []
    assert not_ready_options(store, repo, capsys) == [signoff.NOT_YET, signoff.BACK]


def test_no_stalled_item_while_a_resumed_hand_runs_under_a_title_of_its_own():
    store = alpha()
    started(store, "s2")
    titled = Session("07fc8010", "acme-2 plan", "07fc-uuid", "/w", "", "working", "busy", None)
    row = HandRow("hand-ACME-2", "ACME-2", "s2", "story", "/w", "", "07fc8010", "07fc-uuid", None, 2)
    read = fleet.claimed(Fleet([titled]), {row.name: row}, "")
    found = queue.items(store, "ACME", features.open_feature(store, "ACME"), ME, read, lambda story: Policy("widgets"))
    assert [i for i in found if i.kind == "stalled"] == []


def test_question_and_stalled_rank_with_blocked_hands_in_build():
    store = alpha()
    started(store, "s2")
    asked(store, "s1")
    blocked = hand("ACME-1", "blocked", "waiting", fleet.PERMISSION, iso(1795000999000))
    found = waiting(store, sessions=(blocked, hand("ACME-2", "failed", None)))
    assert kinds(found) == [("stalled", 2, "ACME-2"), ("question", 2, "ACME-1"), ("prompt", 2, "ACME-1")]
    assert found[2].next == ["decide context prompt id-ACME-1"]
    assert found[1].next[0].startswith("decide context question ")


def test_ties_unblocks_then_oldest():
    store = alpha()
    asked(store, "s2")
    early = hand("ACME-1", "blocked", "waiting", fleet.PERMISSION, iso(1795000000500))
    assert kinds(waiting(store, sessions=(early,))) == [("prompt", 2, "ACME-1"), ("question", 2, "ACME-2")]
    late = hand("ACME-1", "blocked", "waiting", fleet.PERMISSION, iso(1795009999000))
    assert kinds(waiting(store, sessions=(late,))) == [("question", 2, "ACME-2"), ("prompt", 2, "ACME-1")]
    store.relate("s1", "s2")
    reapprove(store)
    found = waiting(store, sessions=(late,))
    assert kinds(found) == [("prompt", 2, "ACME-1"), ("question", 2, "ACME-2")]
    assert [i.unblocks for i in found] == [1, 0]


def test_other_owners_story_items_hidden():
    store = alpha()
    every_kind(store)
    started(store, "s1")
    sessions = (hand("ACME-1", "failed", None),)
    assert kinds(waiting(store, me=OTHER, sessions=sessions)) == []
    store.assign("s1", None)
    store.assign("s2", None)
    assert kinds(waiting(store, sessions=sessions)) == []


def test_planning_items_shown_to_everyone():
    store = alpha(planning=True)
    assert kinds(waiting(store, me=OTHER)) == [("planning", 3, "Alpha")]
    [item] = waiting(store, me=OTHER)
    assert item.next == ["/deckhand:feature"]
    assert item.lines == ["planning", "ACME-1: the story map gives no tier; save the map again"]
    assert item.at == "2026-11-16T00:00:00Z"


def plan_items(store: FakeStore, me: str) -> list[list[str]]:
    return [i.lines for i in waiting(store, me=me) if i.kind == "planning"]


def test_planning_items_reach_only_the_owner_and_reapproval_every_crew_member():
    from tests.test_crew import joined

    store = alpha(planning=True)
    store.set_project_lead(P1, ME)
    assert (len(plan_items(store, ME)), plan_items(store, OTHER)) == (1, [])
    store = alpha()
    store.set_project_lead(P1, ME)
    joined(store, OTHER)
    planning.save_section(store, features.open_feature(store, "ACME"), "Invariants", "Totals are positive.", False)
    assert plan_items(store, ME) == plan_items(store, OTHER) == [[queue.REAPPROVE]]
    planning.save_section(store, features.open_feature(store, "ACME"), "Contract", "POST /refunds.", False)
    assert (len(plan_items(store, ME)), plan_items(store, OTHER)) == (1, [])


def test_a_voided_approval_with_no_gap_asks_for_the_approval_again():
    store = alpha()
    planning.save_section(store, features.open_feature(store, "ACME"), "Invariants", "Totals are positive.", False)
    [item] = [i for i in waiting(store) if i.kind == "planning"]
    lines = ["the plan changed since approval; approve it again"]
    assert (item.rank, item.lines, item.next) == (3, lines, ["/deckhand:feature"])


def test_a_released_feature_raises_no_planning_item():
    store = alpha()
    for story in ("s1", "s2"):
        store.set_issue_state(story, "Done")
    feature = features.current(store, "ACME")
    assert feature is not None and features.phase(feature) is features.Phase.RELEASED
    found = queue.items(store, "ACME", feature, ME, Fleet([], ""), lambda story: Policy("widgets"))
    assert [i for i in found if i.kind == "planning"] == []


@pytest.mark.parametrize("readable", [True, False])
def test_a_closed_feature_whose_stories_are_archived_is_released_and_needs_nothing(readable: bool):
    store = alpha()
    for story in ("s1", "s2"):
        store.set_issue_state(story, "Done")
    close.write(store, "ACME", features.of_project(store, "ACME", P1), datetime(2026, 11, 20, tzinfo=UTC))
    for story in ("s1", "s2"):
        store.archive_issue(story)
    if not readable:
        store.archived_issues = lambda project: []
    feature = features.current(store, "ACME")
    assert feature is not None and feature.stories == []
    assert features.phase(feature) is features.Phase.RELEASED
    found = queue.items(store, "ACME", feature, ME, Fleet([], ""), lambda story: Policy("widgets"))
    assert [i for i in found if i.kind == "planning"] == []


def test_a_started_feature_with_no_stories_yet_is_planning():
    store = FakeStore(now=Clock())
    settings.put(store, "ACME", settings.Settings())
    store.create_project(P1, "ACME", "Alpha", "", [FEATURE_LABEL])
    store.set_project_dates(P1, "2026-11-16", "2026-11-23")
    clocked(store, "2026-11-16T00:00:00Z", P1)
    budgeted(store, P1)
    for name in planning.SECTIONS:
        planning.save_section(store, features.open_feature(store, "ACME"), name, sample(name), False)
    feature = features.current(store, "ACME")
    assert feature is not None and features.phase(feature) is features.Phase.PLANNING
    found = queue.items(store, "ACME", feature, ME, Fleet([], ""), lambda story: Policy("widgets"))
    assert "the feature has no stories" in [line for i in found if i.kind == "planning" for line in i.lines]


def test_a_released_feature_raises_no_deadline_item():
    store = alpha()
    over = datetime(2026, 12, 1, tzinfo=UTC)
    feature = features.current(store, "ACME")
    found = queue.items(store, "ACME", feature, ME, Fleet([], ""), lambda story: Policy("widgets"), now=over)
    assert [i.kind for i in found if i.kind == deadline.KIND] == [deadline.KIND]
    for story in ("s1", "s2"):
        store.set_issue_state(story, "Done")
    feature = features.current(store, "ACME")
    found = queue.items(store, "ACME", feature, ME, Fleet([], ""), lambda story: Policy("widgets"), now=over)
    assert [i for i in found if i.kind == deadline.KIND] == []


def test_second_signoff_shown_only_to_others(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    assert kinds(waiting(store, second=True)) == []
    assert kinds(waiting(store, me=OTHER, second=True)) == [("second-sign-off", 0, "ACME-1")]
    assert waiting(store, me=OTHER, second=True)[0].next == ["decide context second-sign-off ACME-1"]
    assert kinds(waiting(store, me=OTHER)) == []


def test_a_second_signoff_reaches_only_crew_members_other_than_the_owner(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    from tests.test_crew import joined

    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    store.set_project_lead(P1, ME)
    assert kinds(waiting(store, me=OTHER, second=True)) == []
    joined(store, OTHER)
    assert kinds(waiting(store, me=OTHER, second=True)) == [("second-sign-off", 0, "ACME-1")]
    assert kinds(waiting(store, second=True)) == []


def test_a_bare_second_not_yet_asks_the_second_signer_for_words(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    held = signoff.signed(store.records("s1"), "s1")
    assert held is not None
    data = {"answer": signoff.NOT_YET, "by": OTHER}
    store.put_record("s1", Record(signoff.SECOND, "s1", signoff.second_version(held), "person:s2", data))
    [item] = waiting(store, me=OTHER, second=True)
    assert (item.kind, item.rank, item.lines[1:], item.put_off) == (
        signoff.SECOND,
        queue.WORDS_RANK,
        [signoff.WORDS],
        True,
    )


def test_a_second_not_yet_with_words_waits_on_the_hand_not_the_second_signer(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    held = signoff.signed(store.records("s1"), "s1")
    assert held is not None
    data = {"answer": signoff.NOT_YET, "note": "The refund path needs a test.", "by": OTHER}
    store.put_record("s1", Record(signoff.SECOND, "s1", signoff.second_version(held), "person:s2", data))
    [item] = waiting(store, me=OTHER, second=True)
    assert (item.state, item.lines[0], item.next) == (
        queue.WAITING,
        "ACME-1 waits on its hand, which has your words",
        [],
    )


def test_a_change_asked_in_tuicr_holds_sign_off_at_its_head_through_a_new_summary(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    from tests.test_step_signoff import ONE_HUNK, asked, in_tuicr, reviewing, summarize, summary

    store, shell = reviewing(tmp_path, repo, state, capsys)
    in_tuicr(store, shell, repo, state, capsys, "Done")
    summarize(store, tmp_path, repo, summary(where="src/a.py:1"), ONE_HUNK)
    with pytest.raises(Refusal, match="^ACME-1 waits on its hand, which has your words"):
        asked(store, shell, repo, capsys, "sign-off")
    [held] = [i for i in waiting(store) if i.kind == signoff.KIND]
    assert (held.state, held.lines[0], held.next) == (
        queue.WAITING,
        "ACME-1 waits on its hand, which has your words",
        [],
    )


def test_a_change_its_hand_ended_at_the_same_head_asks_sign_off_again(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    from tests.test_step_signoff import asked, in_tuicr, reviewing

    store, shell = reviewing(tmp_path, repo, state, capsys)
    in_tuicr(store, shell, repo, state, capsys, "Done")
    held = signoff.signed(store.records("s1"), "s1")
    assert held is not None
    store.put_record("s1", signoff.change_ended("s1", held, "c2"))
    [item] = [i for i in waiting(store) if i.kind == signoff.KIND]
    assert (item.state, item.lines[1]) == (queue.ASKS, "ready to sign off at c2")
    shown = asked(store, shell, repo, capsys, "sign-off")
    assert shown["tool_input"]["questions"][0]["options"][0]["label"] == "Sign off"
    told = "ACME-1's hand stopped at this head without a change. You had asked:"
    assert shown["chat"] == [told, "src/a.py:1: Rename this."]


def signed_at_c2(store: FakeStore, nonce: str = "n1") -> Record:
    version = signoff.version("c2", SUMMARY)
    data = {"answer": "Sign off", "nonce": nonce, "by": ME}
    held = Record(signoff.KIND, "s1", version, review.PERSON + "s", data)
    store.put_record("s1", held)
    return held


def checks_voided(store: FakeStore) -> None:
    summarized(store, "s1", "c2")
    held = signed_at_c2(store)
    store.put_record("s1", signoff.void_record("s1", held, "checks failed: ci", signoff.CHECKS_FAILED))


def test_a_checks_void_at_the_summarized_head_is_a_sign_off_item_again():
    store = alpha()
    checks_voided(store)
    [item] = waiting(store)
    line = "the sign-off at c2 is void: checks failed: ci; sign again once they pass, or send it back"
    assert (item.kind, item.lines[1], item.next) == ("sign-off", line, ["/deckhand:signoff ACME-1"])


def test_a_moved_head_void_offers_no_sign_off_at_the_old_head():
    store = alpha()
    summarized(store, "s1", "c2")
    [item] = waiting(store)
    assert (item.kind, item.next) == ("sign-off", ["/deckhand:signoff ACME-1"])
    held = signed_at_c2(store)
    assert waiting(store) == []
    store.put_record("s1", signoff.void_record("s1", held, "head moved: the worktree is at c3", signoff.HEAD_MOVED))
    assert waiting(store) == []
    summarized(store, "s1", "c3")
    assert [(i.kind, i.lines[1]) for i in waiting(store)] == [("sign-off", "ready to sign off at c3")]


def test_a_new_sign_off_after_a_checks_void_clears_the_item():
    store = alpha()
    checks_voided(store)
    assert [i.kind for i in waiting(store)] == ["sign-off"]
    signed_at_c2(store, nonce="n2")
    assert waiting(store) == []


def test_a_sandbox_request_on_a_hand_is_an_item_with_the_attach_command():
    store = alpha()
    store.put_record("s1", gaps.record("s1", "PermissionRequest", "Bash", "npm ci", "not allowed"))
    asking = hand("ACME-1", "blocked", "waiting", "sandbox request", iso(1795000000500))
    [item] = waiting(store, sessions=(asking,))
    assert (item.kind, item.next) == ("prompt", ["decide context prompt id-ACME-1"])
    assert item.lines == ["ACME-1 Orders", "hand-ACME-1 waits on sandbox request", "claude attach id-ACME-1"]
    idle = hand("ACME-1", "idle", "idle", "input needed", iso(1795000000500))
    [item] = waiting(store, sessions=(idle,))
    assert item.lines[1:] == ["hand-ACME-1 waits on input needed", "claude attach id-ACME-1"]
    assert waiting(store, sessions=(hand("ACME-1", "failed", None, "input needed"),)) == []


def test_input_needed_on_a_spike_is_an_item_too(state: Path):
    store, project, key = spiked(state)
    asking = Session("id-s", fleet.spike_name(key), "sid", "/w", iso(1795000000000), "idle", "idle", "input needed")
    found = [i for i in waiting(store, me=OTHER, sessions=(asking,)) if i.kind == "prompt"]
    assert [(i.ref, i.lines, i.next) for i in found] == [
        (key, ["the unnamed spike waits on input needed", "claude attach id-s"], ["decide context prompt id-s"])
    ]


QUESTION = "Does the queue keep order?"


def asked_spike(state: Path, key: str, question: str = QUESTION) -> None:
    (state / "spikes").mkdir(parents=True, exist_ok=True)
    (state / "spikes" / f"{key}.md").write_text(question)


def spiked(state: Path) -> tuple[FakeStore, str, str]:
    store = FakeStore(now=Clock())
    project = create_id("ACME:Beta", "feature")
    store.create_project(project, "ACME", "Beta", "", [FEATURE_LABEL])
    store.set_project_dates(project, "2026-11-16", "2026-11-23")
    clocked(store, "2026-11-16T00:00:00Z", project)
    key = spikes.key(project, QUESTION)
    asked_spike(state, key)
    return store, project, key


def answer(store: FakeStore, project: str, key: str, title: str = "Spike: Does the queue keep order?") -> None:
    store.put_document(spikes.answer_id(project, key), project, title, "Yes.")


def test_an_unread_spike_answer_outlives_the_story_map(state: Path):
    store, project, key = spiked(state)
    answer(store, project, key)
    found = [i for i in waiting(store, me=OTHER) if i.kind == "spike"]
    [doc] = store.project_documents(project)
    assert [(i.rank, i.ref, i.at, i.next) for i in found] == [(2, key, doc["at"], [doc["url"], queue.FEATURE_SKILL])]
    store.create_issue("s9", "ACME", "Orders", "Outcome.", project, [])
    assert [i.ref for i in waiting(store, me=OTHER) if i.kind == "spike"] == [key]


def test_an_answer_stays_unread_after_its_spike_is_stopped(state: Path):
    store, project, key = spiked(state)
    answer(store, project, key)
    stopped = Session("id-x", fleet.spike_name(key), "sid-x", "/w", "", "stopped", None, None)
    assert [i.ref for i in waiting(store, me=OTHER, sessions=(stopped,)) if i.kind == "spike"] == [key]
    store.create_issue("s9", "ACME", "Orders", "Outcome.", project, [])
    assert [i.ref for i in waiting(store, me=OTHER, sessions=(stopped,)) if i.kind == "spike"] == [key]


def test_renamed_spike_document_not_counted(state: Path):
    store, project, key = spiked(state)
    answer(store, project, key, "Spike: Does the queue keep order? Renamed")
    store.put_document("loose", project, "Spike: Does the queue keep order?", "Yes.")
    assert [i for i in waiting(store) if i.kind == "spike"] == []


def test_failed_spike_hand_is_stalled(state: Path):
    store, project, key = spiked(state)
    gone = Session("id-s", fleet.spike_name(key), "sid", "/w", iso(1795000000000), "failed", None, None)
    found = [i for i in waiting(store, me=OTHER, sessions=(gone,)) if i.kind == "stalled"]
    assert [(i.rank, i.ref, i.next) for i in found] == [
        (2, key, [f"decide context stalled {key}", "claude attach id-s"])
    ]
    working = Session("id-s", fleet.spike_name(key), "sid", "/w", iso(1795000000000), "working", "busy", None)
    assert [i for i in waiting(store, sessions=(working,)) if i.kind == "stalled"] == []
    assert [i for i in waiting(store, sessions=(gone,), note="the fleet read failed") if i.kind == "stalled"] == []
    answer(store, project, key)
    assert [i.kind for i in waiting(store, sessions=(gone,))] == ["spike", "planning"]


def spike_items(store: FakeStore, session: Session, restarts: int, idle: frozenset[str] = frozenset(), **rest) -> list:
    feature, policy = features.open_feature(store, "ACME"), Policy("widgets")
    restarted = {fleet.ref_of(session.name): restarts}
    found = queue.items(
        store, "ACME", feature, OTHER, Fleet([session]), lambda _: policy, restarts=restarted, idle=idle, **rest
    )
    return [(i.kind, i.ref, i.lines) for i in found if i.kind == "stalled"]


def test_its_second_stop_gives_a_stalled_item(state: Path):
    store, project, key = spiked(state)
    gone = Session("id-s", fleet.spike_name(key), "sid", "/w", iso(1795000000000), "failed", None, None)
    assert spike_items(store, gone, 0) == []
    assert spike_items(store, gone, 1) == [("stalled", key, ["the unnamed spike is failed with no answer document"])]
    assert spike_items(store, gone, 1, quiet=frozenset({key})) == []


def test_a_blocked_idle_spike_after_its_nudge_gives_a_stalled_item(state: Path):
    store, project, key = spiked(state)
    blocked = Session("id-s", fleet.spike_name(key), "sid", "/w", iso(1795000000000), "blocked", "idle", None)
    assert spike_items(store, blocked, 1) == []
    assert spike_items(store, blocked, 0, frozenset({key})) == []
    found = [("stalled", key, ["the unnamed spike is idle with no answer document"])]
    assert spike_items(store, blocked, 1, frozenset({key})) == found
    answer(store, project, key)
    assert spike_items(store, blocked, 1, frozenset({key})) == []


def test_a_dead_spike_with_a_failed_turn_and_a_spent_restart_reaches_the_person(state: Path):
    store, project, key = spiked(state)
    for status in ("failed", "stopped"):
        dead = Session("id-s", fleet.spike_name(key), "sid", "/w", iso(1795000000000), status, None, None)
        found = [("stalled", key, [f"the unnamed spike is {status} with no answer document"])]
        assert spike_items(store, dead, 1, failures={key: 1}) == found


def test_an_idle_spike_after_a_failed_turn_is_stalled_only_past_its_failure_nudges(state: Path):
    store, project, key = spiked(state)
    blocked = Session("id-s", fleet.spike_name(key), "sid", "/w", iso(1795000000000), "blocked", "idle", None)
    counts = [len(spike_items(store, blocked, 1, frozenset({key}), failures={key: n})) for n in (0, 1, 2, 3)]
    assert counts == [1, 0, 0, 1]


def test_spike_of_another_feature_never_shows(state: Path):
    store, project, key = spiked(state)
    earlier = spikes.key(create_id("ACME:Alpha", "feature"), QUESTION)
    asked_spike(state, earlier)
    stray = spikes.key(project, "Was this asked here?")
    rows = [
        Session("id-a", fleet.spike_name(earlier), "sid", "/w", iso(1795000000000), "failed", None, None),
        Session(
            "id-b",
            fleet.spike_name(earlier + "x"),
            "sid",
            "/w",
            iso(1795000000000),
            "blocked",
            "waiting",
            fleet.PERMISSION,
        ),
        Session("id-c", fleet.spike_name(stray), "sid", "/w", iso(1795000000000), "failed", None, None),
        Session("id-d", fleet.spike_name(key), "sid", "/w", iso(1795000000000), "failed", None, None),
    ]
    found = [(i.kind, i.ref) for i in waiting(store, me=OTHER, sessions=tuple(rows)) if i.kind != "planning"]
    assert found == [("stalled", key)]


def test_prompt_ranks_with_blocked_hands_in_planning():
    store = alpha(planning=True)
    blocked = hand("ACME-1", "blocked", "waiting", fleet.PERMISSION, iso(1795000000500))
    assert ("prompt", 4, "ACME-1") in kinds(waiting(store, sessions=(blocked,)))
    approve_everything(store)
    assert kinds(waiting(store, sessions=(blocked,))) == [("prompt", 2, "ACME-1")]


def test_released_feature_chore_stays_in_the_queue():
    store = alpha()
    chore(store, "s1")
    store.set_issue_state("s2", "Done")
    assert features.open_feature(store, "ACME") is None
    current = features.current(store, "ACME")
    found = queue.items(store, "ACME", current, ME, Fleet(), lambda story: Policy("widgets"))
    assert [(i.kind, i.ref, i.next) for i in found] == [
        ("after-merge", "ACME-1", ["decide context after-merge ACME-1 --item 1"])
    ]


def test_a_chore_hand_of_an_older_feature_reaches_the_person():
    store = released(CHORES[:1])
    asked(store, "s1")
    opened_next(store)
    current = features.current(store, "ACME")
    assert current is not None
    older = chores.elsewhere(store, "ACME", {s["id"] for s in current.stories})
    blocked = hand("ACME-1", "blocked", "waiting", fleet.PERMISSION, iso(1795000000500))
    found = queue.items(store, "ACME", current, ME, Fleet([blocked], ""), lambda s: Policy("w"), elsewhere=older)
    assert sorted((i.kind, i.ref) for i in found if i.ref == "ACME-1") == [
        ("prompt", "ACME-1"),
        (asks.ANSWER, "ACME-1"),
    ]


def rounds(store: FakeStore, stage: str, *items: dict, count: int = 3) -> Record:
    found = review.parse_findings(json.dumps(list(items)))
    for n in range(1, count + 1):
        plan = review.RoundPlan(n, scoped=n > 1, base_hash="")
        store.put_record("s1", review.round_record("s1", stage, plan, f"{stage}-hash{n}", found, f"h{n}"))
    return review.last(review.rounds_of(store.records("s1"), f"s1:{stage}"))


def proceed(store: FakeStore, stage: str, latest: Record) -> None:
    version = review.cap_version(latest)
    data = {"answer": review.PROCEED}
    store.put_record("s1", Record(review.CAP_DECISION, review.cap_subject(latest), version, review.PERSON + "s", data))


def test_branch_cap_waits_for_the_person_until_proceed_whatever_the_checked_head():
    store = alpha()
    latest = rounds(store, "branch", raw(severity="P1"))
    store.put_record("s1", Record("checks", "s1", "h4", "agent:checks", {"head": "h4", "passed": True}))
    [item] = waiting(store)
    assert (item.kind, item.rank, item.at) == ("finding", 1, latest.at)
    assert item.lines[1:] == ["3 branch review rounds left a P1 open"]
    assert item.next == ["decide context review-cap ACME-1 --stage branch"]
    proceed(store, "branch", latest)
    assert waiting(store) == []


def test_plan_cap_waits_for_the_person_until_proceed():
    store = alpha()
    latest = rounds(store, "plan", raw(severity="P1"))
    store.put_record("s1", Record(implplan.PURPOSE, "s1", "plan-v4", "agent:implplan", manifest()))
    [item] = waiting(store)
    assert (item.kind, item.next) == ("finding", ["decide context review-cap ACME-1 --stage plan"])
    proceed(store, "plan", latest)
    assert waiting(store) == []


@pytest.mark.parametrize("stage", ["plan", "branch"])
def test_cap_without_an_open_p1_raises_no_item(stage: str):
    store = alpha()
    rounds(store, stage, raw(severity="P2"), raw(severity="P3", summary="Other."))
    store.put_record("s1", Record(implplan.PURPOSE, "s1", "plan-v4", "agent:implplan", manifest()))
    store.put_record("s1", Record("checks", "s1", "h4", "agent:checks", {"head": "h4", "passed": True}))
    assert [i for i in waiting(store) if i.next and "review-cap" in i.next[0]] == []


def test_finding_that_changes_delivery_waits_for_the_hands_proposal():
    store = alpha()
    latest = rounds(store, "branch", raw(changes_delivery=True, touches="Contract: ships the same day"), count=1)
    [finding] = latest.data["findings"]
    assert waiting(store) == []
    store.put_record("s1", asks.proposal_record(finding["id"], latest.version, "the spec allows it", review.ACCEPT))
    [proposal] = [r for r in store.records("s1") if r.kind == asks.PROPOSAL]
    [item] = waiting(store)
    assert (item.kind, item.rank, item.at) == ("finding", 1, proposal.at)
    assert item.next == [f"decide context finding ACME-1 --finding {finding['id']}"]
    assert item.lines[1:] == [
        f"P2 correctness plan.md:3 {finding['summary']}",
        "touches: Contract: ships the same day",
        "the hand proposes to fix it: the spec allows it",
    ]


def test_a_delivery_finding_without_touches_says_it_changes_the_delivery():
    store = alpha()
    latest = rounds(store, "branch", raw(changes_delivery=True), count=1)
    [finding] = latest.data["findings"]
    store.put_record("s1", asks.proposal_record(finding["id"], latest.version, "out of scope"))
    store.put_record("s1", asks.proposal_record(finding["id"], latest.version, "in scope after all", review.ACCEPT))
    [item] = waiting(store)
    assert item.lines[2:] == [
        "it changes what the story delivers",
        "the hand proposes to fix it: in scope after all",
    ]


def test_a_decline_proposal_on_a_plain_finding_claims_no_scope_change():
    store = alpha()
    latest = rounds(store, "branch", raw(severity="P1"), count=1)
    [finding] = latest.data["findings"]
    store.put_record("s1", asks.proposal_record(finding["id"], latest.version, "noise"))
    [item] = waiting(store)
    assert item.lines[2:] == ["the hand proposes to leave it: noise"]


def test_prompt_shows_the_latest_gap():
    store = alpha()
    store.put_record("s1", gaps.record("s1", "PermissionRequest", "Bash", "npm ci", "not allowed"))
    store.put_record("s1", gaps.record("s1", "PermissionRequest", "Bash", "npm test", "not allowed"))
    [gap] = [r for r in store.records("s1") if r.data.get("command") == "npm test"]
    blocked = hand("ACME-1", "blocked", "waiting", fleet.PERMISSION, iso(1795000000500))
    [item] = waiting(store, sessions=(blocked,))
    assert (item.kind, item.at, item.lines[-2]) == ("prompt", gap.at, "Bash: npm test")


def test_spike_hand_on_a_prompt_is_shown(state: Path):
    store, project, key = spiked(state)
    blocked = Session(
        "id-s", fleet.spike_name(key), "sid", "/w", iso(1795000000000), "blocked", "waiting", fleet.PERMISSION
    )
    found = [i for i in waiting(store, me=OTHER, sessions=(blocked,)) if i.kind == "prompt"]
    assert [(i.rank, i.ref, i.next) for i in found] == [(2, key, ["decide context prompt id-s"])]


def put_off_at(session: str, at: str) -> None:
    with LocalState(default_path()) as rows:
        rows.put(f"{fleet.LATER}{session}", {"at": at})


LATER_AT = 1795000150.0


def prompts(found: list[queue.Item]) -> list[queue.Item]:
    return [i for i in found if i.kind == "prompt"]


def blocked_hand(since: float = 1795000100.0) -> Session:
    blocked = hand("ACME-1", "blocked", "waiting", fleet.PERMISSION, iso(1795000000000))
    return replace(blocked, since=iso(int(since * 1000)))


def test_a_prompt_answered_later_is_put_off_until_its_hand_waits_again():
    store = alpha()
    put_off_at("id-ACME-1", iso(int(LATER_AT * 1000)))
    [item] = prompts(waiting(store, sessions=(blocked_hand(),), now=LATER_AT + 60))
    assert item.put_off is True
    [again] = prompts(waiting(store, sessions=(blocked_hand(LATER_AT + 30),), now=LATER_AT + 60))
    assert again.put_off is False


def test_a_prompt_answered_later_is_asked_again_once_its_time_runs_out():
    store = alpha()
    put_off_at("id-ACME-1", iso(int(LATER_AT * 1000)))
    [item] = prompts(waiting(store, sessions=(blocked_hand(),), now=LATER_AT + fleet.LATER_FOR + 1))
    assert item.put_off is False


def test_a_new_permission_gap_under_the_same_wait_asks_again():
    store = alpha()
    store.put_record("s1", gaps.record("s1", "PermissionRequest", "Bash", "npm test", "not allowed"))
    [gap] = [r for r in store.records("s1") if r.kind == gaps.KIND]
    asked = datetime.fromisoformat(gap.at).timestamp()
    put_off_at("id-ACME-1", iso(int((asked - 30) * 1000)))
    [item] = prompts(waiting(store, sessions=(blocked_hand(asked - 60),), now=asked + 60))
    assert item.put_off is False


def test_a_spike_prompt_answered_later_is_put_off(state: Path):
    store, project, key = spiked(state)
    blocked = Session(
        "id-s", fleet.spike_name(key), "sid", "/w", iso(1795000000000), "blocked", "waiting", fleet.PERMISSION
    )
    put_off_at("id-s", iso(1795000050000))
    [item] = prompts(waiting(store, me=OTHER, sessions=(blocked,), now=1795000060.0))
    assert item.put_off is True
    [late] = prompts(waiting(store, me=OTHER, sessions=(blocked,), now=1795000050.0 + fleet.LATER_FOR + 1))
    assert late.put_off is False


def test_a_new_spike_gap_under_the_same_wait_asks_again(state: Path):
    store, project, key = spiked(state)
    blocked = Session(
        "id-s", fleet.spike_name(key), "sid", "/w", iso(1795000000000), "blocked", "waiting", fleet.PERMISSION
    )
    put_off_at("id-s", iso(1795000050000))
    with LocalState(default_path()) as rows:
        rows.put(f"spike-gap:{key}", [{"event": "PermissionRequest", "at": iso(1795000055000)}])
    [item] = prompts(waiting(store, me=OTHER, sessions=(blocked,), now=1795000060.0))
    assert item.put_off is False


def test_a_broken_clone_is_one_item_for_the_clones_its_stories_use(tmp_path: Path):
    store = setup()
    store.create_issue(
        "s3", "ACME", "Gadget", "Outcome.", features.open_feature(store, "ACME").project["id"], ["gadgets"]
    )
    feature = features.open_feature(store, "ACME")
    widgets, gadgets, unused = tmp_path / "widgets", tmp_path / "gadgets", tmp_path / "unused"
    clones = {"widgets": widgets, "gadgets": gadgets, "unused": unused}
    broken = {widgets: "widgets is broken", gadgets: "gadgets is broken", unused: "unused is broken"}
    found = clone_items.policy_items(feature, clones, broken)
    assert [(i.kind, i.ref, i.lines, i.next) for i in found] == [
        (clone_items.POLICY, "gadgets", ["gadgets is broken", clone_items.POLICY_LINE], []),
        (clone_items.POLICY, "widgets", ["widgets is broken", clone_items.POLICY_LINE], []),
    ]
    assert clone_items.policy_items(None, clones, broken) == []


def test_two_broken_clones_of_one_folder_name_are_told_apart_by_their_label(tmp_path: Path):
    store = setup()
    store.create_issue(
        "s3", "ACME", "Gadget", "Outcome.", features.open_feature(store, "ACME").project["id"], ["gadgets"]
    )
    feature = features.open_feature(store, "ACME")
    widgets, gadgets = tmp_path / "a" / "app", tmp_path / "b" / "app"
    clones = {"widgets": widgets, "gadgets": gadgets}
    broken = {
        path: policy.described(f"{path / policy.FILE}: {policy.NOT_ON_ORIGIN}", path, label)
        for label, path in clones.items()
    }
    found = clone_items.policy_items(feature, clones, broken)
    merge = "merge the setup pull request"
    assert [(i.ref, i.title, i.lines[0]) for i in found] == [
        ("gadgets", "clone gadgets", f"{policy.FILE} is not on origin's default branch of clone gadgets; {merge}"),
        ("widgets", "clone widgets", f"{policy.FILE} is not on origin's default branch of clone widgets; {merge}"),
    ]


def test_a_broken_clone_ranks_below_every_item_of_a_story_in_flight(tmp_path: Path):
    store = alpha(planning=True)
    sessions = every_kind(store)
    feature = features.open_feature(store, "ACME")
    clones = {"widgets": tmp_path / "widgets"}
    blocked = clone_items.policy_items(feature, clones, {tmp_path / "widgets": "widgets is broken"})
    found = queue.ranked([*blocked, *waiting(store, sessions=sessions)])
    assert kinds(found)[-1] == (clone_items.POLICY, queue.POLICY_RANK, "widgets")
    assert [i.kind for i in found].count(clone_items.POLICY) == 1


def test_one_feature_finding_makes_one_queue_item_across_stories():
    store = alpha(planning=True)
    feature = features.open_feature(store, "ACME")
    store.create_issue("s3", "ACME", "Refunds", "Outcome: a refund is paid.", feature.project["id"], ["widgets"])
    store.assign("s3", ME)
    project = feature.project["id"]
    found = review.parse_findings(json.dumps([raw(changes_delivery=True)]))
    round = review.round_record(project, "feature", review.RoundPlan(1, False, ""), "fh1", found)
    [finding] = round.data["findings"]
    for story in ("s1", "s2", "s3"):
        store.put_record(story, round)
        store.put_record(story, asks.proposal_record(finding["id"], round.version, "out of scope"))
    [item] = [i for i in waiting(store) if i.kind == review.DECISION]
    assert (item.ref, item.next) == ("Alpha", [f"decide context finding {project} --finding {finding['id']}"])


def facts(*spiked: str, folded: bool = False) -> str:
    verified = "Its spike found order kept per partition." if folded else None
    named = [{"fact": "The queue keeps order.", "verified_by": verified, "spike": key} for key in spiked]
    plain = {"fact": "Orders exist.", "verified_by": "Read orders.py.", "spike": None}
    return sections.render("Facts", {"facts": [plain, *named]})


def save_facts(store: FakeStore, feature: features.Feature, held: dict) -> None:
    body = sections.render("Facts", sections.stamped(store, feature, held))
    planning.save_section(store, feature, "Facts", body, False)


def test_a_spike_item_drops_once_facts_names_it_after_the_answer(state: Path):
    store, project, key = spiked(state)
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    planning.save_section(store, feature, "Facts", facts(key), False)
    answer(store, project, key)
    assert [i.ref for i in waiting(store, me=OTHER) if i.kind == "spike"] == [key]
    [item] = [i for i in waiting(store, me=OTHER) if i.kind == "spike"]
    [doc] = [d for d in store.project_documents(project) if d["id"] == spikes.answer_id(project, key)]
    assert item.next == [doc["url"], queue.FEATURE_SKILL]
    save_facts(store, feature, sections.data(facts(key, folded=True)))
    assert [i for i in waiting(store, me=OTHER) if i.kind == "spike"] == []


def test_facts_saved_after_the_answer_without_its_key_leave_it_unread(state: Path):
    store, project, key = spiked(state)
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    answer(store, project, key)
    planning.save_section(store, feature, "Facts", facts(), False)
    store.create_issue("s9", "ACME", "Orders", "Outcome.", project, [])
    assert [i.ref for i in waiting(store, me=OTHER) if i.kind == "spike"] == [key]


def test_an_answer_that_lands_after_its_fact_was_verified_stays_until_facts_is_saved_again(state: Path):
    store, project, key = spiked(state)
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    planning.save_section(store, feature, "Facts", facts(key, folded=True), False)
    answer(store, project, key)
    assert [i.ref for i in waiting(store, me=OTHER) if i.kind == "spike"] == [key]
    held = sections.data(planning.section(store, feature, "Facts"))
    save_facts(store, feature, held)
    assert [i for i in waiting(store, me=OTHER) if i.kind == "spike"] == []


def capped_rounds(store: FakeStore) -> list[Record]:
    feature = features.open_feature(store, "ACME")
    project = feature.project["id"]
    p1 = review.parse_findings(json.dumps([raw(severity="P1")]))
    current = content_hash(approval.review_text(store, feature))
    rounds = []
    for n in (1, 2, 3):
        plan = review.RoundPlan(n, n > 1, f"h{n - 1}" if n > 1 else "")
        rounds.append(review.round_record(project, "feature", plan, current if n == 3 else f"h{n}", p1))
    for round in rounds:
        for story in ("s1", "s2"):
            store.put_record(story, round)
    return rounds


def voided() -> FakeStore:
    store = alpha()
    planning.save_section(store, features.open_feature(store, "ACME"), "Invariants", "Totals are positive.", False)
    return store


def test_three_capped_feature_rounds_make_a_cap_item():
    store = voided()
    capped_rounds(store)
    project = features.open_feature(store, "ACME").project["id"]
    [item] = [i for i in waiting(store) if i.kind == review.DECISION]
    assert (item.rank, item.ref, item.lines) == (1, "Alpha", ["3 feature review rounds left a P1 open"])
    assert item.next == [f"decide context review-cap {project} --stage feature"]


def test_proceed_clears_it():
    store = voided()
    rounds = capped_rounds(store)
    answer = Record(
        review.CAP_DECISION,
        review.cap_subject(rounds[-1]),
        review.cap_version(rounds[-1]),
        "person:pat",
        {"answer": review.PROCEED},
    )
    store.put_record("s1", answer)
    assert [i for i in waiting(store) if i.kind == review.DECISION] == []


def test_a_capped_feature_leaves_no_planning_line():
    store = voided()
    capped_rounds(store)
    assert [i for i in waiting(store) if i.kind == "planning"] == []


def proposed_p1(store: FakeStore) -> None:
    feature = features.open_feature(store, "ACME")
    project = feature.project["id"]
    current = content_hash(approval.review_text(store, feature))
    p1 = review.parse_findings(json.dumps([raw(severity="P1", changes_delivery=True)]))
    round = review.round_record(project, "feature", review.RoundPlan(1, False, ""), current, p1)
    for story in ("s1", "s2"):
        store.put_record(story, round)
        store.put_record(story, asks.proposal_record(round.data["findings"][0]["id"], round.version, "out of scope"))


def test_a_feature_finding_is_not_also_the_planning_line():
    store = voided()
    proposed_p1(store)
    found = waiting(store)
    assert [i.kind for i in found] == [review.DECISION]


def test_rewording_the_person_text_does_not_change_which_gap_is_dropped(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(review_gaps, "OPEN_P1", "the feature review is stuck on")
    store = voided()
    proposed_p1(store)
    assert [i.kind for i in waiting(store)] == [review.DECISION]


def test_a_draft_hands_question_leaves_the_queue_once_its_feature_no_longer_replans():
    store = approved_while_drafting()
    store.assign("s1", ME)
    asked(store, "s1")
    assert [i.kind for i in waiting(store) if i.ref == "ACME-1"] == []
    store.relate("s1", "s2")
    assert [i.kind for i in waiting(store) if i.ref == "ACME-1"] == [asks.ANSWER]


def test_a_draft_hands_question_reaches_its_owner_though_the_draft_claim_left_the_story_unassigned():
    store = approved_while_drafting()
    claims.claim(store, store.issue("s1"), ME, ME, "acme-1-orders", queue.DRAFT_HAND, 1)
    asked(store, "s1")
    store.relate("s1", "s2")
    assert store.issue("s1")["assignee"] is None
    assert [i.kind for i in waiting(store) if i.ref == "ACME-1"] == [asks.ANSWER]
    assert [i.kind for i in waiting(store, "viewer-2") if i.ref == "ACME-1"] == []


def test_a_reshaped_story_starts_fresh_after_approval():
    def record(kind: str, at: str) -> Record:
        return Record(kind, "s1", at, HAND, {"kind": queue.STORY_HAND}, at=at)

    old = record(asks.HAND_START, "2026-11-20T00:00:00.000Z")
    moved = record(cuts.RESHAPED, "2026-11-21T00:00:00.000Z")
    fresh = record(asks.HAND_START, "2026-11-22T00:00:00.000Z")
    assert queue.last_start([old]) == old
    assert queue.last_start([old, moved]) is None
    assert queue.last_start([old, moved, fresh], queue.STORY_HAND) == fresh


def test_a_model_revised_before_the_sign_off_holds_the_sign_off_item(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    from tests.test_stalls import revised

    store = ready(tmp_path, repo, state, capsys)
    assert [i.kind for i in waiting(store)] == [signoff.KIND]
    revised(store)
    assert signoff.KIND not in [i.kind for i in waiting(store)]


def test_the_approved_models_are_read_only_for_a_sign_off_to_offer(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    from deckhand import proof

    reads: list[str] = []
    real = proof.approved
    monkeypatch.setattr(
        proof, "approved", lambda store, feature, story: reads.append(story["id"]) or real(store, feature, story)
    )
    store = alpha()
    started(store, "s1")
    assert [i.kind for i in waiting(store)] == [stalls.STALLED] and reads == []
    store = ready(tmp_path, repo, state, capsys)
    assert [i.kind for i in waiting(store)] == [signoff.KIND]
    assert reads == ["s1"]


def test_a_bare_not_yet_waits_below_every_other_item(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys, signoff.NOT_YET)
    store.assign("s2", ME)
    asked(store, "s2")
    feature = features.open_feature(store, "ACME")
    broken = {Path("/w"): "the policy file is missing"}
    found = queue.ranked([*waiting(store), *clone_items.policy_items(feature, {"widgets": Path("/w")}, broken)])
    assert kinds(found) == [("question", 2, "ACME-2"), ("policy", 5, "widgets"), ("sign-off", 6, "ACME-1")]
    assert found[-1].lines[1:] == [signoff.WORDS]


def test_a_spike_answer_comes_before_the_planning_item_it_feeds(state: Path):
    store, project, key = spiked(state)
    answer(store, project, key)
    assert [(i.kind, i.ref) for i in waiting(store)][:2] == [("spike", key), ("planning", "Beta")]


def test_an_early_linked_spike_stays_unread_through_an_unrelated_facts_save(state: Path):
    store, project, key = spiked(state)
    other = "Does the queue drop messages?"
    second = spikes.key(project, other)
    asked_spike(state, second, other)
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    planning.save_section(store, feature, "Facts", facts(key, second), False)
    answer(store, project, key)
    answer(store, project, second, "Spike: " + other)
    extra = {"fact": "Refunds exist.", "verified_by": "Read refunds.py.", "spike": None}
    held = sections.data(planning.section(store, feature, "Facts"))
    save_facts(store, feature, {"facts": [*held["facts"], extra]})
    assert sorted(i.ref for i in waiting(store, me=OTHER) if i.kind == "spike") == sorted([key, second])
    held["facts"][2]["verified_by"] = "Its spike found nothing dropped."
    save_facts(store, feature, held)
    assert [i.ref for i in waiting(store, me=OTHER) if i.kind == "spike"] == [key]


def test_a_cap_reached_again_after_a_rework_is_a_new_item():
    store = alpha()
    latest = rounds(store, "branch", raw(severity="P1"))
    store.put_record("s1", Record("checks", "s1", "h6", "agent:checks", {"head": "h6", "passed": True}))
    [first] = waiting(store)
    data = {"answer": review.REWORK}
    version = review.cap_version(latest)
    store.put_record("s1", Record(review.CAP_DECISION, review.cap_subject(latest), version, review.PERSON + "s", data))
    assert waiting(store) == []
    found = review.parse_findings(json.dumps([raw(severity="P1")]))
    for n in (4, 5, 6):
        plan = review.RoundPlan(n, scoped=True, base_hash="")
        store.put_record("s1", review.round_record("s1", "branch", plan, f"branch-hash{n}", found, f"h{n}"))
    [second] = waiting(store)
    assert second.lines == first.lines and item_key(second) != item_key(first)


def test_a_second_prompt_on_one_session_after_a_clear_is_a_new_item():
    store = alpha()
    store.put_record("s1", gaps.record("s1", "PermissionRequest", "Bash", "npm test", "not allowed"))
    blocked = hand("ACME-1", "blocked", "waiting", fleet.PERMISSION, iso(1795000000500))
    [first] = waiting(store, sessions=(replace(blocked, since=iso(1795000100000)),))
    [second] = waiting(store, sessions=(replace(blocked, since=iso(1795000200000)),))
    assert first.lines == second.lines and item_key(first) != item_key(second)
    assert second.at == iso(1795000200000)


def POLICY(story: dict) -> Policy:
    return Policy("widgets")


def test_a_spike_that_waits_or_idles_again_is_a_new_item(state: Path):
    store, project, key = spiked(state)
    name = fleet.spike_name(key)
    blocked = Session("id-s", name, "sid", "/w", iso(1795000000000), "blocked", "waiting", fleet.PERMISSION)
    idle = Session("id-s", name, "sid", "/w", iso(1795000000000), "blocked", "idle", None)
    for session, idled in ((blocked, frozenset()), (idle, frozenset({key}))):
        found, feature = [], features.open_feature(store, "ACME")
        for at in (1795000100000, 1795000200000):
            read = Fleet([replace(session, since=iso(at))])
            items = queue.items(store, "ACME", feature, OTHER, read, POLICY, restarts={key: 1}, idle=idled)
            found += [i for i in items if i.kind in ("prompt", "stalled")]
        first, second = found
        assert first.lines == second.lines and item_key(first) != item_key(second)


def test_an_untrusted_clone_is_one_needs_you_item_naming_its_folder(tmp_path: Path):
    widgets, gadgets = tmp_path / "widgets", tmp_path / "gadgets"
    rows = {f"{clone_items.UNTRUSTED}{widgets}": {}, f"{clone_items.UNTRUSTED}{tmp_path / 'gone'}": {}}
    found = clone_items.trust_items(rows, {"widgets": widgets, "gadgets": gadgets})
    assert [(i.kind, i.state, i.lines[0]) for i in found] == [
        ("trust", queue.ASKS, f"Claude Code does not trust {widgets} yet")
    ]
    accept = f"open claude in {widgets} once and accept"
    assert (found[0].ref, found[0].lines[1], found[0].next) == ("widgets", accept, [])


def test_one_queue_item_per_group():
    store = alpha()
    choice = raw(severity="P1", settle=raw()["settle"] | {"product_choice": True, "answer": "Decline"})
    latest = rounds(store, "branch", choice, raw(severity="P1", lens="security", same_as=0), count=1)
    for item in latest.data["findings"]:
        store.put_record("s1", asks.proposal_record(item["id"], latest.version, "out of scope"))
    [item] = [i for i in waiting(store) if i.kind == review.DECISION]
    assert item.next == [f"decide context finding ACME-1 --finding {latest.data['findings'][0]['group']}"]


def test_a_settled_p3_never_reaches_the_queue():
    store = alpha()
    latest = rounds(store, "branch", raw(severity="P3"), count=1)
    for record in settle.records(store.records("s1"), "s1:branch", latest, ME):
        store.put_record("s1", record)
    assert [i for i in waiting(store) if i.kind == review.DECISION] == []


def test_an_old_finding_with_a_worktree_path_is_listed_relative_to_its_root(tmp_path: Path):
    tree = tmp_path / "web" / ".worktrees" / "acme-1"
    (tree / ".git").mkdir(parents=True)
    held = raw(path=str(tree / "src" / "a.py"), line=3, summary="The total skips tax.", fix="Add it.")
    records = [done(1, "h1", held, stage="branch")]
    _, line = queue.finding_line(records, id_of(held, "branch"))
    assert line == "P2 correctness src/a.py:3 The total skips tax."


def retrying_hand(since: float, status: str = "busy") -> Session:
    return replace(hand("ACME-1", "blocked", status, None, iso(1795000000000)), since=iso(int(since * 1000)))


def test_a_blocked_hand_with_a_fresh_prompt_notification_waits_on_its_prompt():
    store = alpha()
    note = "Claude needs network access to pypi.org"
    store.put_record("s1", gaps.record("s1", "Notification", "", "", note))
    [gap] = [r for r in store.records("s1") if r.kind == gaps.KIND]
    since = datetime.fromisoformat(gap.at).timestamp() - 10
    for status in ("busy", "waiting"):
        [item] = prompts(waiting(store, sessions=(retrying_hand(since, status),), now=since + 20))
        assert item.lines[1:] == ["hand-ACME-1 waits on a permission prompt", note, "claude attach id-ACME-1"]


def test_a_retrying_hand_reaches_the_person_only_past_the_idle_window():
    store = alpha()
    since = 1795000100.0
    early = waiting(store, sessions=(retrying_hand(since),), now=since + idle.WORKING_IDLE_AFTER - 1)
    assert [i for i in early if i.ref == "ACME-1" and i.kind in ("prompt", "retrying")] == []
    with LocalState(default_path()) as rows:
        rows.put("stop-error:hand-ACME-1", {"error": "server_error", "at": iso(int(since * 1000))})
    [item] = [i for i in waiting(store, sessions=(retrying_hand(since),), now=since + 900) if i.kind == "retrying"]
    assert item.lines[1:] == [
        "hand-ACME-1 is retrying, likely the network or the API (server_error), for 15m",
        "claude attach id-ACME-1",
    ]
    assert (item.next, item.state) == ([], queue.ASKS)


def test_an_old_stop_error_is_not_named_as_the_reason():
    store = alpha()
    since = 1795000100.0
    with LocalState(default_path()) as rows:
        rows.put("stop-error:hand-ACME-1", {"error": "rate_limit", "at": iso(int((since - 3600) * 1000))})
    [item] = [i for i in waiting(store, sessions=(retrying_hand(since),), now=since + 900) if i.kind == "retrying"]
    assert item.lines[1] == "hand-ACME-1 is retrying, likely the network or the API, for 15m"


def test_a_gap_from_before_the_block_does_not_make_a_retry_a_prompt():
    store = alpha()
    store.put_record("s1", gaps.record("s1", "PermissionRequest", "Bash", "npm ci", ""))
    [gap] = [r for r in store.records("s1") if r.kind == gaps.KIND]
    since = datetime.fromisoformat(gap.at).timestamp() + 600
    assert prompts(waiting(store, sessions=(retrying_hand(since),), now=since + 60)) == []


def test_an_idle_hand_blocked_on_nothing_is_left_to_the_stall_item():
    store = alpha()
    since = 1795000100.0
    feature = features.open_feature(store, "ACME")
    read, when = Fleet([retrying_hand(since)]), datetime.fromtimestamp(since + 900, UTC)
    found = queue.items(store, "ACME", feature, ME, read, lambda s: Policy("w"), now=when, idle=frozenset({"ACME-1"}))
    assert [i for i in found if i.kind == "retrying"] == []


def answered_at(store: FakeStore, summary_head: str = "c2") -> Record:
    summarized(store, "s1", "c2")
    version = signoff.version_at(store.records("s1"), "s1", "c2")
    data = {"answer": signoff.NOT_YET, "note": "Why awk?", "nonce": "n1", "by": ME}
    store.put_record("s1", Record(signoff.KIND, "s1", str(version), "person:sess", data))
    [held] = [r for r in store.records("s1") if r.kind == signoff.KIND]
    if summary_head != "c2":
        store.put_record("s1", signoff.summary_record("s1", summary_head, SUMMARY))
    return held


@pytest.mark.parametrize("head", ["c2", "c3"])
def test_a_saved_answer_is_ready_while_its_hand_works_and_waits_again_once_shown(head: str):
    from deckhand import status, talk

    store = alpha()
    held = answered_at(store, head)
    [item] = talk.items(held)
    store.put_record("s1", talk.reply_record("s1", held, {item["id"]: "It is."}))
    [ready] = [i for i in waiting(store) if i.ref == "ACME-1"]
    assert (ready.kind, ready.rank, ready.state, ready.lines[1]) == (talk.REPLY, 0, queue.ASKS, talk.NEWS)
    store.put_record("s1", signoff.summary_record("s1", "c4", SUMMARY))
    [moved] = [i for i in waiting(store) if i.ref == "ACME-1"]
    assert status.item_key(moved) == status.item_key(ready)
    store.put_record("s1", signoff.summary_record("s1", head, SUMMARY))
    reply = talk.answer_of(store.records("s1"), "s1", held)
    store.put_record("s1", talk.read_record("s1", reply))
    after = [(i.state, i.lines[0]) for i in waiting(store) if i.ref == "ACME-1"]
    said = "ACME-1's hand answered you and is still at work; sign-off is asked once it stops"
    assert after == ([(queue.WAITING, said)] if head == "c2" else [])


def test_a_saved_answer_is_ready_beside_an_open_finding():
    from deckhand import talk

    store = alpha()
    held = answered_at(store)
    [item] = talk.items(held)
    store.put_record("s1", talk.reply_record("s1", held, {item["id"]: "It is."}))
    finding = p1_round(store, "c3")
    store.put_record("s1", asks.proposal_record(finding, "c3", "it cannot happen"))
    assert [i.kind for i in waiting(store) if i.ref == "ACME-1"] == [talk.REPLY, "finding"]
