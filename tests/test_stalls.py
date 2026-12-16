from __future__ import annotations

import json
from pathlib import Path

import pytest

from deckhand import asks, features, implplan, queue, signoff, stalls
from deckhand.fleet import Fleet
from deckhand.policy import Policy
from deckhand.records import HAND, Record, iso
from deckhand.store.fake import FakeStore
from tests.test_implplan import manifest
from tests.test_queue import ME, OTHER, alpha, asked, checks_voided, hand, kinds, started, waiting
from tests.test_step_build import repo, state
from tests.test_step_signoff import ready, sign

__all__ = ["repo", "state"]


def test_failed_hand_is_stalled_item():
    store = alpha()
    started(store, "s1")
    [start] = [r for r in store.records("s1") if r.kind == asks.HAND_START]
    for session in (hand("ACME-1", "failed", None), hand("ACME-1", "stopped", None)):
        [item] = waiting(store, sessions=(session,))
        assert (item.kind, item.rank, item.at, item.state) == ("stalled", 2, start.at, queue.PLANNING)
    assert waiting(store, sessions=(hand("ACME-1", "working", "busy"),)) == []
    assert waiting(store, sessions=(hand("ACME-1", "failed", None),), note="the fleet read failed") == []
    store.put_record("s1", Record("checks", "s1", "c2", HAND, {"passed": False}))
    assert waiting(store, sessions=(hand("ACME-1", "failed", None),)) == []
    story = store.issue("s1") | {"state": "In Progress"}
    records = store.records("s1")
    assert stalls.stalled(story, records, None, "story") and stalls.auto_restart(records, "story", None)
    started(store, "s1")
    records = store.records("s1")
    assert not (stalls.stalled(story, records, None, "story") and stalls.auto_restart(records, "story", None))


def stalled_items(store: FakeStore, restarts: dict[str, int] | None = None) -> list[queue.Item]:
    feature = features.open_feature(store, "ACME")
    gone = Fleet([hand("ACME-1", "failed", None)])
    found = queue.items(store, "ACME", feature, ME, gone, lambda story: Policy("widgets"), restarts=restarts)
    return [i for i in found if i.kind == stalls.STALLED]


def stop_answered(store: FakeStore, answer: str) -> None:
    start = queue.last_start(store.records("s1"), "story")
    assert start is not None
    store.put_record("s1", Record(stalls.STALLED, "s1", start.at, "person:session-1", {"answer": answer}))


def test_an_idle_hand_on_its_own_prompt_is_a_prompt_and_never_stalled():
    store = alpha()
    started(store, "s1")
    idle = hand("ACME-1", "idle", "idle", "input needed", iso(1795000000500))
    assert kinds(waiting(store, sessions=(idle,))) == [("prompt", 2, "ACME-1")]
    assert not stalls.stalled(store.issue("s1") | {"state": "In Progress"}, store.records("s1"), idle, "story")


def test_a_first_stop_restarts_automatically_and_asks_nothing():
    store = alpha()
    started(store, "s1")
    story, records = store.issue("s1") | {"state": "In Progress"}, store.records("s1")
    assert stalls.stalled(story, records, None, "story") and stalls.auto_restart(records, "story", 0)
    assert stalled_items(store, {"ACME-1": 0}) == []


def captain_restarts(store: FakeStore) -> None:
    store.put_record("s1", asks.said_record("s1", "Carry on.", store.records("s1"), asks.REPLIED))


def test_a_second_stop_without_progress_is_the_captains_to_restart():
    store = alpha()
    started(store, "s1")
    assert not stalls.auto_restart(store.records("s1"), "story", 1)
    [item] = stalled_items(store, {"ACME-1": 1})
    assert (item.state, item.next) == (queue.PLANNING, ["ask apply ACME-1 --say --file ANSWER.md"])


def test_the_person_is_asked_once_the_captains_restart_changed_nothing():
    store = alpha()
    started(store, "s1")
    captain_restarts(store)
    assert stalls.auto_restart(store.records("s1"), "story", 1)
    started(store, "s1")
    assert not stalls.auto_restart(store.records("s1"), "story", 1)
    [item] = stalled_items(store, {"ACME-1": 1})
    assert (item.state, item.next) == (queue.ASKS, ["decide context stalled ACME-1"])


def test_work_after_the_captains_restart_makes_the_next_stall_the_captains_again():
    store = alpha()
    started(store, "s1")
    captain_restarts(store)
    store.put_record("s1", Record("checks", "s1", "c2", HAND, {"passed": False}))
    started(store, "s1")
    [item] = stalled_items(store, {"ACME-1": 1})
    assert item.state == queue.PLANNING


def test_an_unrecorded_answer_after_the_start_is_not_new_work():
    store = alpha()
    started(store, "s1")
    store.put_record("s1", Record("queue-time", "n1", "v", "person:s", {"kind": "lean", "recorded": False}))
    assert not stalls.auto_restart(store.records("s1"), "story", 1)


def test_a_stop_after_progress_restarts_automatically_again():
    store = alpha()
    started(store, "s1")
    store.put_record("s1", Record("checks", "s1", "c2", HAND, {"passed": False}))
    assert stalls.auto_restart(store.records("s1"), "story", 1)
    assert stalled_items(store, {"ACME-1": 1}) == []


def test_a_hand_with_no_row_restarts_only_after_a_new_record():
    store = alpha()
    started(store, "s1")
    assert not stalls.auto_restart(store.records("s1"), "story", None)
    assert [i.ref for i in stalled_items(store)] == ["ACME-1"]
    assert [i.ref for i in stalled_items(store, {"ACME-2": 0})] == ["ACME-1"]
    store.put_record("s1", Record("checks", "s1", "c2", HAND, {"passed": False}))
    assert stalls.auto_restart(store.records("s1"), "story", None)
    assert stalled_items(store) == []


def test_an_answered_stop_clears_the_item_and_is_no_progress():
    for answer in (stalls.RESTART, stalls.LEAVE):
        store = alpha()
        started(store, "s1")
        stop_answered(store, answer)
        assert stalled_items(store, {"ACME-1": 1}) == []
        assert not stalls.auto_restart(store.records("s1"), "story", 1)
        assert stalls.stall_answer(store.records("s1"), "story") == answer


def test_a_restart_after_leaving_it_stopped_is_the_answer_and_asks_nothing():
    store = alpha()
    started(store, "s1")
    stop_answered(store, stalls.LEAVE)
    stop_answered(store, stalls.RESTART)
    assert stalls.stall_answer(store.records("s1"), "story") == stalls.RESTART
    assert stalled_items(store, {"ACME-1": 1}) == []


def test_a_later_start_that_stalls_again_asks_again():
    store = alpha()
    started(store, "s1")
    stop_answered(store, stalls.RESTART)
    assert stalled_items(store, {"ACME-1": 1}) == []
    started(store, "s1")
    assert stalls.stall_answer(store.records("s1"), "story") is None
    [item] = stalled_items(store, {"ACME-1": 1})
    start = queue.last_start(store.records("s1"), "story")
    assert start is not None and item.at == start.at


def test_finished_hand_is_not_stalled():
    store = alpha(planning=True)
    started(store, "s1", "draft")
    records = store.records("s1")
    assert stalls.stalled(store.issue("s1") | {"state": "Backlog"}, records, None, "draft")
    store.put_record("s1", Record(queue.DRAFT, "s1", "d1", HAND, {}))
    assert not stalls.stalled(store.issue("s1") | {"state": "Backlog"}, store.records("s1"), None, "draft")
    done = alpha()
    started(done, "s2")
    assert not stalls.stalled(done.issue("s2") | {"state": "Done"}, done.records("s2"), None, "story")
    asked(done, "s2")
    assert not stalls.stalled(done.issue("s2") | {"state": "Backlog"}, done.records("s2"), None, "story")


def test_a_draft_start_is_no_start_of_a_build_hand():
    store = alpha()
    started(store, "s1", "draft")
    store.put_record("s1", Record(queue.DRAFT, "s1", "d1", HAND, {}))
    story = store.issue("s1") | {"state": "Backlog"}
    assert queue.last_start(store.records("s1"), "story") is None
    assert not stalls.stalled(story, store.records("s1"), None, "story")
    assert waiting(store, sessions=(hand("ACME-1", "done", None),)) == []


def test_second_signoff_due_is_waiting_not_stalled(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    store.put_record("s1", Record(asks.WAKE, "s1", "w1", HAND, {}))
    started(store, "s1")
    failed = (hand("ACME-1", "failed", None),)
    assert [i.kind for i in waiting(store, sessions=failed, second=True)] == []
    assert [i.kind for i in waiting(store, sessions=failed)] == ["stalled"]
    story, records = store.issue("s1") | {"state": "In Review"}, store.records("s1")
    store.put_record("s1", Record("checks", "s1", "x", "agent:checks", {"head": "x", "passed": False}))
    later = store.records("s1")
    assert not stalls.stalled(story, records, None, "story", second=True)
    assert not (stalls.stalled(story, later, None, "story", second=True) and stalls.auto_restart(later, "story", None))
    assert stalls.stalled(story, later, None, "story") and stalls.auto_restart(later, "story", None)


def idle_items(
    store: FakeStore, idle: frozenset[str], restarts: dict[str, int], failures: dict[str, int] | None = None
) -> list[queue.Item]:
    feature = features.open_feature(store, "ACME")
    blocked = Fleet([hand("ACME-1", "blocked", "busy", None, iso(1795000000500))])
    found = queue.items(
        store,
        "ACME",
        feature,
        ME,
        blocked,
        lambda story: Policy("widgets"),
        restarts=restarts,
        failures=failures,
        idle=idle,
    )
    return [i for i in found if i.kind == stalls.STALLED]


def test_an_idle_hand_past_its_one_restart_is_a_stalled_item():
    store = alpha()
    started(store, "s1")
    [item] = idle_items(store, frozenset({"ACME-1"}), {"ACME-1": 1})
    assert item.lines[1:] == ["its hand is idle, and no record is new since it last started", stalls.RESTART_IT]
    assert idle_items(store, frozenset(), {"ACME-1": 1}) == []
    assert idle_items(store, frozenset({"ACME-1"}), {"ACME-1": 0}) == []


def test_an_idle_hand_whose_story_waits_on_an_added_one_is_not_stalled():
    store = alpha()
    started(store, "s1")
    store.relate("s2", "s1")
    assert idle_items(store, frozenset({"ACME-1"}), {"ACME-1": 1}) == []


def test_an_idle_hand_after_a_failed_turn_is_stalled_only_past_its_failure_nudges():
    store = alpha()
    started(store, "s1")
    idle = frozenset({"ACME-1"})
    assert [len(idle_items(store, idle, {"ACME-1": 1}, {"ACME-1": n})) for n in (0, 1, 2, 3)] == [1, 0, 0, 1]


def test_a_dead_hand_with_a_failed_turn_and_a_spent_restart_reaches_the_person():
    store = alpha()
    started(store, "s1")
    feature = features.open_feature(store, "ACME")
    for status in ("failed", "stopped"):
        dead = Fleet([hand("ACME-1", status, None)])
        found = queue.items(
            store,
            "ACME",
            feature,
            ME,
            dead,
            lambda story: Policy("widgets"),
            restarts={"ACME-1": 1},
            failures={"ACME-1": 1},
        )
        assert [i.kind for i in found if i.kind == stalls.STALLED] == [stalls.STALLED]


def test_an_idle_hand_waiting_on_the_person_is_not_stalled():
    store = alpha()
    started(store, "s1")
    asked(store, "s1")
    assert idle_items(store, frozenset({"ACME-1"}), {"ACME-1": 1}) == []


def test_a_done_story_never_gets_a_stalled_item():
    store = alpha()
    plan = Record(implplan.PURPOSE, "s1", "p1", "agent:implplan", manifest(after_merge=["rotate"]))
    store.put_record("s1", plan)
    started(store, "s1")
    assert [i.ref for i in stalled_items(store, {"ACME-1": 1})] == ["ACME-1"]
    store.set_issue_state("s1", "Done")
    assert stalled_items(store, {"ACME-1": 1}) == []


def test_a_hand_waiting_on_a_re_sign_is_not_stalled():
    store = alpha()
    checks_voided(store)
    started(store, "s1")
    story, records = store.issue("s1") | {"state": "In Review"}, store.records("s1")
    assert signoff.resign_due(records, "s1", "c2") is not None
    assert stalls.waiting(story, records, second=False)
    assert not stalls.stalled(story, records, None, "story")


def test_a_bare_not_yet_keeps_the_sign_off_with_the_person_and_never_stalls_the_hand(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    started(store, "s1")
    sign(store, repo, state, capsys, signoff.NOT_YET)
    records = store.records("s1")
    assert not signoff.current(records, "s1", "c2")
    assert asks.wake_due(records, "s1") is None
    assert idle_items(store, frozenset({"ACME-1"}), {"ACME-1": 1}) == []
    [item] = waiting(store)
    assert (item.kind, item.next) == (signoff.KIND, ["/deckhand:signoff ACME-1"])
    sign(store, repo, state, capsys, "Split the migration out.")
    woken = asks.wake_due(store.records("s1"), "s1")
    assert woken is not None and woken.data["note"] == "Split the migration out."
    assert [i.state for i in waiting(store)] == [queue.WAITING]


def revised(store: FakeStore) -> None:
    from deckhand import models
    from tests.test_feature_approval import mapped
    from tests.test_models import TOOLS, model

    mapped(store, "s1", "concurrency", "a chart")
    store.put_record("s1", models.record("s1", model(), models.Verdict(True, None, None, None, False), TOOLS))


def signed_and_started(tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]) -> FakeStore:
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    store.put_record("s1", Record(asks.WAKE, "s1", "w1", HAND, {}))
    started(store, "s1")
    return store


def test_a_model_revised_after_the_sign_off_owes_no_second_sign_off_and_its_hand_stalls(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = signed_and_started(tmp_path, repo, state, capsys)

    def spent() -> list[str]:
        feature = features.open_feature(store, "ACME")
        second = Policy("widgets", second_signoff=True)
        gone = Fleet([hand("ACME-1", "failed", None)])
        found = queue.items(store, "ACME", feature, ME, gone, lambda _: second, restarts={"ACME-1": 1})
        return [i.kind for i in found if i.kind == stalls.STALLED]

    assert kinds(waiting(store, me=OTHER, second=True)) == [("second-sign-off", 0, "ACME-1")]
    assert spent() == []
    revised(store)
    started(store, "s1")
    assert [i for i in waiting(store, me=OTHER, second=True) if i.kind == signoff.SECOND] == []
    assert spent() == [stalls.STALLED]


def test_a_model_revised_after_the_sign_off_makes_its_stopped_hand_due(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    from deckhand import startable

    store = signed_and_started(tmp_path, repo, state, capsys)

    def due() -> bool:
        feature = features.open_feature(store, "ACME")
        assert feature is not None
        work = startable.Work(features.story(store, feature, "ACME-1"), startable.BUILD, tmp_path)
        return startable.due(store, work, feature, {}, lambda _: Policy("widgets", second_signoff=True), 0)

    assert not due()
    revised(store)
    assert due()


def test_an_idle_hand_whose_model_was_revised_after_the_sign_off_gets_the_nudge(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    from deckhand import wakes
    from deckhand.actions import Post
    from deckhand.reconcile import reconcile
    from tests.shell import row
    from tests.test_reconcile import ENDED, facts, held

    store = signed_and_started(tmp_path, repo, state, capsys)
    clone = tmp_path / "widgets"
    rest = {"clones": {"widgets": clone}, "policies": {clone: Policy("widgets", second_signoff=True)}}
    blocked, idle = row("ACME-1", "blocked", "busy"), frozenset({"hand-ACME-1"})

    def nudged() -> list[str]:
        found = reconcile(facts(store, blocked, hands=(held(turn_ended=ENDED),), idle=idle, **rest), store)
        return [a.kind for a in found if isinstance(a, Post)]

    assert nudged() == []
    revised(store)
    assert nudged() == [wakes.NUDGE]


def unsigned_and_started(tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]) -> FakeStore:
    store = ready(tmp_path, repo, state, capsys)
    started(store, "s1")
    return store


def test_a_dead_hand_whose_model_was_revised_before_the_sign_off_stalls(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = unsigned_and_started(tmp_path, repo, state, capsys)

    def stalled() -> list[str]:
        feature = features.open_feature(store, "ACME")
        gone = Fleet([hand("ACME-1", "failed", None)])
        found = queue.items(store, "ACME", feature, ME, gone, lambda _: Policy("widgets"), restarts={"ACME-1": 1})
        return [i.kind for i in found if i.kind in (stalls.STALLED, signoff.KIND)]

    assert stalled() == [signoff.KIND]
    revised(store)
    started(store, "s1")
    assert stalled() == [stalls.STALLED]


def test_a_stopped_hand_whose_model_was_revised_before_the_sign_off_is_due(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    from deckhand import startable

    store = unsigned_and_started(tmp_path, repo, state, capsys)

    def due() -> bool:
        feature = features.open_feature(store, "ACME")
        assert feature is not None
        work = startable.Work(features.story(store, feature, "ACME-1"), startable.BUILD, tmp_path)
        return startable.due(store, work, feature, {}, lambda _: Policy("widgets"), 0)

    assert not due()
    revised(store)
    assert due()


def test_an_idle_hand_whose_model_was_revised_before_the_sign_off_gets_the_nudge(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    from deckhand import wakes
    from deckhand.actions import Post
    from deckhand.reconcile import reconcile
    from tests.shell import row
    from tests.test_reconcile import ENDED, facts, held

    store = unsigned_and_started(tmp_path, repo, state, capsys)
    clone = tmp_path / "widgets"
    rest = {"clones": {"widgets": clone}, "policies": {clone: Policy("widgets")}}
    blocked, idle = row("ACME-1", "blocked", "busy"), frozenset({"hand-ACME-1"})

    def nudged() -> list[str]:
        found = reconcile(facts(store, blocked, hands=(held(turn_ended=ENDED),), idle=idle, **rest), store)
        return [a.kind for a in found if isinstance(a, Post)]

    assert nudged() == []
    revised(store)
    assert nudged() == [wakes.NUDGE]


def test_last_said_skips_a_transcript_row_whose_message_is_not_an_object(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    transcript = tmp_path / "projects" / "-w" / "sid.jsonl"
    transcript.parent.mkdir(parents=True)
    said = {"type": "assistant", "message": {"content": [{"type": "text", "text": "Done reading."}]}}
    rows = [said, {"type": "assistant", "message": "text"}, {"type": "assistant", "message": None}]
    transcript.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    assert stalls.last_said("sid") == "Done reading."
