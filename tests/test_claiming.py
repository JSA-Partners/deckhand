from __future__ import annotations

from pathlib import Path

import pytest

from deckhand import asks, claiming, claims, queue, reassign
from deckhand.actions import Launch, Withdraw
from deckhand.linear.client import LinearError
from deckhand.lines import Lines, Waiting
from deckhand.reconcile import reconcile
from deckhand.records import Record
from deckhand.step import Refusal
from deckhand.store.fake import FakeStore
from deckhand.store.local import LocalRecords
from deckhand.store.state import LocalState
from tests.shell import Shell, row
from tests.test_acts import NAME, WORKTREE, a_launch, acts, argvs, db, held, kinds, rows
from tests.test_reassign import queue_claims
from tests.test_reconcile import T, facts, story
from tests.test_step_hand import ME, building, clone, state

__all__ = ["clone", "db", "held", "rows", "state"]


def unreachable(*_: object) -> None:
    raise LinearError("unreachable", "Linear did not answer")


def worktree_undo(clone: Path) -> list[tuple[list[str], Path]]:
    worktree = clone.joinpath(*WORKTREE[1:])
    return [
        (["git", "worktree", "add", "-b", "acme-1-orders", str(worktree), "origin/HEAD"], clone),
        (["git", "worktree", "remove", str(worktree)], clone),
        (["git", "branch", "-D", "acme-1-orders"], clone),
    ]


@pytest.mark.parametrize("call", ["assignee", "assign"])
def test_a_failed_claim_takes_back_its_row_hand_start_and_new_worktree(
    clone: Path, rows: LocalState, db: Path, call: str
):
    store, shell = building(), Shell()
    action = a_launch(store, clone)
    setattr(store, call, unreachable)
    line = acts(rows, db, shell, store).run(action)
    assert line == "ACME-1: unreachable: Linear did not answer"
    assert shell.launches() == [] and rows.hands() == {} and kinds(db) == [reassign.TRIED]
    undo = worktree_undo(clone)
    assert [call for call in shell.calls if call in undo] == undo


def test_a_failed_worktree_takes_back_the_row(clone: Path, rows: LocalState, db: Path):
    store, shell = building(), Shell(fail=(("git", "worktree", "add"),))
    line = acts(rows, db, shell, store).run(a_launch(store, clone))
    assert line == "ACME-1: git worktree failed: fatal: unable to access origin"
    assert shell.launches() == [] and rows.hands() == {} and kinds(db) == []


def test_a_claim_taken_after_a_failed_one_leaves_nothing_of_either(clone: Path, rows: LocalState, db: Path):
    store = building()
    action = a_launch(store, clone)
    store.assignee = unreachable
    assert acts(rows, db, Shell(), store).run(action) is not None
    del store.assignee
    store.assign("s1", "bob")
    assert acts(rows, db, Shell(), store).run(action) == "ACME-1: ACME-1 was just taken by bob"
    assert rows.hands() == {} and kinds(db) == []


def bobs(store: FakeStore) -> None:
    data = {"by": "bob", "name": "bob", "branch": "acme-1-orders", "launch": queue.STORY_HAND, claims.TENURE: 1}
    store.put_record("s1", Record(claims.KIND, "s1", "bob", claims.AUTHOR, data))


def test_a_claim_retried_after_a_failure_starts_a_tenure_of_its_own(clone: Path, rows: LocalState, db: Path):
    store = building()
    bobs(store)
    action = a_launch(store, clone)
    store.assignee = unreachable
    assert acts(rows, db, Shell(), store).run(action) is not None
    del store.assignee
    assert acts(rows, db, Shell(), store).run(action) is None
    assert claims.tenure(store.records("s1")) == 2


def test_a_launch_whose_claim_is_queued_starts_no_hand_and_keeps_its_start(clone: Path, rows: LocalState, db: Path):
    store, shell = building(), Shell()
    queue_claims(store)
    assert acts(rows, db, shell, store).run(a_launch(store, clone)) is Waiting.CLAIM
    assert shell.launches() == [] and NAME in rows.hands() and asks.HAND_START in kinds(db)


def test_a_launch_waiting_on_its_queued_claim_shows_no_failure_and_never_grows_its_backoff(
    clone: Path, rows: LocalState, db: Path
):
    store, lines = building(), Lines()
    queue_claims(store)
    for now in (100.0, 101.0):
        action = a_launch(store, clone)
        lines.heard(action, acts(rows, db, Shell(), store).run(action), now)
    assert (lines.backoff(), lines.newest()) == ({NAME: (1, 101.0)}, "")


def test_a_queued_claim_then_taken_leaves_nothing_of_the_launch(clone: Path, rows: LocalState, db: Path):
    store = building()
    queue_claims(store)
    action = a_launch(store, clone)
    assert acts(rows, db, Shell(), store).run(action) is not None
    store.assign("s1", "bob")
    assert acts(rows, db, Shell(), store).run(action) == "ACME-1: ACME-1 was just taken by bob"
    assert rows.hands() == {} and kinds(db) == []


def with_local(store: FakeStore, db: Path) -> None:
    shared = store.records
    store.records = lambda issue: [*shared(issue), *LocalRecords(db).records(issue)]


def test_a_queued_claim_then_taken_drops_the_worktree_record_it_wrote(clone: Path, rows: LocalState, db: Path):
    store = building()
    with_local(store, db)
    queue_claims(store)
    action = a_launch(store, clone)
    assert acts(rows, db, Shell(), store).run(action) is not None
    store.assign("s1", "bob")
    assert acts(rows, db, Shell(), store).run(action) == "ACME-1: ACME-1 was just taken by bob"
    assert rows.hands() == {} and kinds(db) == []


def test_a_launch_refused_for_a_queued_claim_is_launched_again(clone: Path, rows: LocalState, db: Path):
    store = building()
    with_local(store, db)
    queue_claims(store)
    assert acts(rows, db, Shell(), store).run(a_launch(store, clone)) is not None
    again = [a for a in reconcile(facts(store, hands=tuple(rows.hands().values())), store) if a.name == NAME]
    assert [type(a) for a in again] == [Launch]


def test_a_claim_whose_assign_landed_unanswered_is_launched_again(clone: Path, rows: LocalState, db: Path):
    store = building()
    with_local(store, db)
    store.set_issue_state("s1", reassign.IN_PROGRESS)
    action, assign = a_launch(store, clone), store.assign

    def unanswered(issue: str, user: str) -> None:
        assign(issue, user)
        unreachable()

    store.assign = unanswered
    assert acts(rows, db, Shell(), store).run(action) == "ACME-1: unreachable: Linear did not answer"
    again = [a for a in reconcile(facts(store, hands=tuple(rows.hands().values())), store) if a.name == NAME]
    assert [type(a) for a in again] == [Launch]


def test_a_claim_of_mine_after_a_failed_try_here_is_still_held_elsewhere(clone: Path, rows: LocalState, db: Path):
    store = building()
    with_local(store, db)
    store.set_issue_state("s1", reassign.IN_PROGRESS)
    action = a_launch(store, clone)
    store.assignee = unreachable
    assert acts(rows, db, Shell(), store).run(action) is not None
    del store.assignee
    store.assign("s1", ME)
    data = {"by": ME, "name": ME, "branch": "acme-1-orders", "launch": queue.STORY_HAND, claims.TENURE: 1}
    store.put_record("s1", Record(claims.KIND, "s1", ME, claims.AUTHOR, data))
    assert reassign.held_elsewhere(story(store, "ACME-1"), store.records("s1"), ME)


def relaunches(store: FakeStore, rows: LocalState) -> list[Launch]:
    found = reconcile(facts(store, hands=tuple(rows.hands().values())), store)
    return [a for a in found if isinstance(a, Launch) and a.name == NAME]


def test_a_launch_that_came_back_never_reads_an_earlier_launchs_queued_state(clone: Path, rows: LocalState, db: Path):
    store = building()
    with_local(store, db)
    queue_claims(store)
    assert acts(rows, db, Shell(), store).run(a_launch(store, clone)) is not None
    del store.put_record
    store.assign("s1", "bob")
    bobs(store)
    store.assign("s1", ME)
    [back] = relaunches(store, rows)
    assert back.backup
    store.assignee = lambda issue: "carol"
    line = acts(rows, db, Shell(), store).run(back)
    assert isinstance(line, str) and line.startswith("ACME-1: ACME-1 was just taken by carol")
    del store.assignee
    assert NAME in rows.hands() and [a.backup for a in relaunches(store, rows)] == [back.backup]


def test_a_queued_claim_lost_to_another_operator_leaves_nothing_of_the_launch(clone: Path, rows: LocalState, db: Path):
    store, shell = building(), Shell()
    with_local(store, db)
    queue_claims(store)
    assert acts(rows, db, shell, store).run(a_launch(store, clone)) is Waiting.CLAIM
    del store.put_record
    store.assign("s1", "bob")
    bobs(store)
    seen = facts(store, hands=tuple(rows.hands().values()), launching=claiming.launching(rows))
    for action in [a for a in reconcile(seen, store) if a.name == NAME]:
        assert acts(rows, db, shell, store).run(action) is None
    assert (rows.hands(), kinds(db), rows.keyed("launching:")) == ({}, [reassign.TRIED], {})
    undo = worktree_undo(clone)
    assert [call for call in shell.calls if call in undo] == undo
    assert relaunches(store, rows) == []


def test_a_retry_refused_while_its_claim_is_queued_is_launched_once_the_claim_lands(
    clone: Path, rows: LocalState, db: Path, monkeypatch: pytest.MonkeyPatch
):
    store = building()
    with_local(store, db)
    store.set_issue_state("s1", reassign.IN_PROGRESS)
    queued = queue_claims(store)
    assert acts(rows, db, Shell(), store).run(a_launch(store, clone)) is Waiting.CLAIM

    def refused(*_: object) -> list[str]:
        raise Refusal("the policy cannot be read")

    with monkeypatch.context() as patched:
        patched.setattr("deckhand.acts.argv", refused)
        assert acts(rows, db, Shell(), store).run(a_launch(store, clone)) == "ACME-1: the policy cannot be read"
    del store.put_record
    [(issue, claim)] = queued
    store.put_record(issue, claim)
    assert [type(a) for a in relaunches(store, rows)] == [Launch]


def test_a_queued_claim_retried_keeps_the_tenure_it_was_written_with(clone: Path, rows: LocalState, db: Path):
    store = building()
    bobs(store)
    queued = queue_claims(store)
    for _ in range(2):
        assert acts(rows, db, Shell(), store).run(a_launch(store, clone)) is not None
    assert [record.data[claims.TENURE] for _, record in queued] == [2]


def test_a_launch_starts_its_hand_once_its_queued_claim_lands(clone: Path, rows: LocalState, db: Path):
    store, shell = building(), Shell()
    queue_claims(store)
    assert acts(rows, db, shell, store).run(a_launch(store, clone)) is not None
    del store.put_record
    assert acts(rows, db, shell, store).run(a_launch(store, clone)) is None
    assert len(shell.launches()) == 1 and claims.tenure(store.records("s1")) == 1
    assert rows.get("launching:" + NAME) is None


def taken(store: FakeStore, clone: Path) -> Launch:
    found = a_launch(store, clone)
    store.assign("s1", "bob")
    return found


def test_a_refused_claim_takes_back_its_row_hand_start_and_new_worktree(clone: Path, rows: LocalState, db: Path):
    store, shell = building(), Shell()
    line = acts(rows, db, shell, store).run(taken(store, clone))
    assert line == "ACME-1: ACME-1 was just taken by bob"
    assert shell.launches() == [] and rows.hands() == {} and kinds(db) == []
    undo = worktree_undo(clone)
    assert [call for call in shell.calls if call in undo] == undo
    assert [a for a in reconcile(facts(store, hands=tuple(rows.hands().values())), store) if a.name == NAME] == []


def test_a_refused_claim_keeps_what_was_there_before_it(clone: Path, rows: LocalState, db: Path, held: Path):
    store, shell = building(), Shell(branches=("acme-1-orders",))
    held.mkdir(parents=True)
    rows.want(NAME, "ACME-1", "s1", queue.STORY_HAND, str(held))
    start = asks.hand_start(story(store, "ACME-1"), [], queue.STORY_HAND)
    LocalRecords(db).put_record("s1", start)
    store.put_record("s1", start)
    assert acts(rows, db, shell, store).run(taken(store, clone)) == "ACME-1: ACME-1 was just taken by bob"
    assert NAME in rows.hands() and asks.HAND_START in kinds(db)
    assert not any(argv[:3] in (["git", "worktree", "remove"], ["git", "branch", "-D"]) for argv in argvs(shell))


def test_a_waiting_launch_reads_the_assignee_once_a_minute(clone: Path, rows: LocalState, db: Path):
    store, lines, reads = building(), Lines(), []
    with_local(store, db)
    queue_claims(store)
    assignee = store.assignee

    def counted(issue: str) -> str | None:
        reads.append(issue)
        return assignee(issue)

    store.assignee = counted
    for now in [T + second for second in range(0, 65, 5)]:
        seen = facts(store, hands=tuple(rows.hands().values()), backoff=lines.backoff(), now=now)
        for action in [a for a in reconcile(seen, store) if a.name == NAME]:
            lines.heard(action, acts(rows, db, Shell(), store).run(action), now)
    assert len(reads) == 2


def test_a_withdraw_of_a_saved_launch_with_no_place_drops_it_and_touches_nothing(
    clone: Path, rows: LocalState, db: Path
):
    shell = Shell()
    rows.want(NAME, "ACME-1", "s1", queue.STORY_HAND, str(clone))
    rows.put("launching:" + NAME, {"row": True, "start": False, "worktree": True, "tracked": False})
    assert acts(rows, db, shell).run(Withdraw(NAME, "s1", False)) is None
    assert (rows.keyed("launching:"), list(rows.hands()), shell.calls) == ({}, [NAME], [])


def test_a_failed_claim_after_a_reshape_keeps_the_start_from_before_it(clone: Path, rows: LocalState, db: Path):
    from deckhand import cuts

    store = building()
    start = Record(asks.HAND_START, "s1", "", "agent:hand", {"kind": queue.STORY_HAND, "session": NAME})
    for found in (store, LocalRecords(db)):
        found.put_record("s1", start)
    store.put_record("s1", Record(cuts.RESHAPED, "p2", "n1", cuts.AUTHOR, {"from": "p1", "by": ME}))
    assert queue.last_start(store.records("s1")) is None
    store.assignee = unreachable
    assert acts(rows, db, Shell(), store).run(a_launch(store, clone)) is not None
    assert asks.HAND_START in kinds(db)


@pytest.mark.parametrize("state", ["Canceled", "Duplicate", "reshaped"])
def test_a_story_that_leaves_while_its_claim_waits_leaves_nothing_of_the_launch(
    clone: Path, rows: LocalState, db: Path, state: str
):
    store, shell = building(), Shell()
    with_local(store, db)
    queue_claims(store)
    assert acts(rows, db, shell, store).run(a_launch(store, clone)) is Waiting.CLAIM
    del store.put_record
    if state == "reshaped":
        store.create_project("p-reshaped", "ACME", "Alpha (reshaped)", "", [])
        store.set_issue_project("s1", "p-reshaped")
    else:
        store.set_issue_state("s1", state)
    seen = facts(store, hands=tuple(rows.hands().values()), launching=claiming.launching(rows))
    found = [a for a in reconcile(seen, store) if a.name == NAME]
    assert found == [Withdraw(NAME, "s1", False)]
    assert acts(rows, db, shell, store).run(found[0]) is None
    assert (rows.hands(), kinds(db), rows.keyed("launching:")) == ({}, [reassign.TRIED], {})
    undo = worktree_undo(clone)
    assert [call for call in shell.calls if call in undo] == undo


def test_a_waiting_launch_whose_story_left_is_kept_while_its_hand_lives(clone: Path, rows: LocalState, db: Path):
    store = building()
    queue_claims(store)
    assert acts(rows, db, Shell(), store).run(a_launch(store, clone)) is Waiting.CLAIM
    store.set_issue_state("s1", "Canceled")
    seen = facts(
        store, row("ACME-1", "working", "busy"), hands=tuple(rows.hands().values()), launching=claiming.launching(rows)
    )
    assert not any(isinstance(a, Withdraw) for a in reconcile(seen, store))


def test_a_withdrawn_queued_launch_never_reads_as_held_by_my_other_machine(clone: Path, rows: LocalState, db: Path):
    store = building()
    with_local(store, db)
    queued = queue_claims(store)
    assert acts(rows, db, Shell(), store).run(a_launch(store, clone)) is Waiting.CLAIM
    version = rows.get("launching:" + NAME)["version"]
    assert acts(rows, db, Shell(), store).run(Withdraw(NAME, "s1", False)) is None
    del store.put_record
    for issue, record in queued:
        store.put_record(issue, record)
    store.set_issue_state("s1", reassign.IN_PROGRESS)
    [mark] = [r for r in LocalRecords(db).records("s1") if r.kind == reassign.TRIED]
    assert mark.data["seq"] == version
    assert not reassign.held_elsewhere(story(store, "ACME-1"), store.records("s1"), ME)


def test_a_waiting_launch_in_a_feature_this_read_skipped_is_kept(clone: Path, rows: LocalState, db: Path):
    from dataclasses import replace

    store = building()
    queue_claims(store)
    assert acts(rows, db, Shell(), store).run(a_launch(store, clone)) is Waiting.CLAIM
    seen = facts(store, hands=tuple(rows.hands().values()), launching=claiming.launching(rows))
    assert seen.reading is not None
    skipped = replace(seen, reading=replace(seen.reading, crewed=[]))
    assert not any(isinstance(a, Withdraw) for a in reconcile(skipped, store))


def test_a_waiting_launch_of_a_story_cut_from_a_retired_feature_is_taken_back(clone: Path, rows: LocalState, db: Path):
    from dataclasses import replace

    from deckhand import cuts, features, settings
    from tests.test_feature_approval import P1

    store = building()
    queue_claims(store)
    assert acts(rows, db, Shell(), store).run(a_launch(store, clone)) is Waiting.CLAIM
    del store.put_record
    cuts.cut(store, "ACME", features.of_project(store, "ACME", P1), "deadline", ME, "n1")
    seen = facts(store, hands=tuple(rows.hands().values()), launching=claiming.launching(rows))
    assert seen.reading is not None and seen.reading.held == []
    recorded = {(r.kind, r.subject): r for r in store.records(settings.issue_id("ACME"))}
    assert [a for a in reconcile(seen, store) if isinstance(a, Withdraw)] == []
    cut = replace(seen, reading=replace(seen.reading, team_records=recorded))
    assert [a for a in reconcile(cut, store) if isinstance(a, Withdraw)] == [Withdraw(NAME, "s1", False)]


def test_a_waiting_launch_is_kept_when_chores_hold_its_project_with_only_a_sibling(
    clone: Path, rows: LocalState, db: Path
):
    from dataclasses import replace

    from deckhand import features
    from tests.test_feature_approval import P1

    store = building()
    queue_claims(store)
    assert acts(rows, db, Shell(), store).run(a_launch(store, clone)) is Waiting.CLAIM
    seen = facts(store, hands=tuple(rows.hands().values()), launching=claiming.launching(rows))
    assert seen.reading is not None
    whole = features.of_project(store, "ACME", P1)
    partial = features.Feature(whole.project, [s for s in whole.stories if s["id"] == "s2"], {})
    skipped = replace(seen, reading=replace(seen.reading, crewed=[], chores=[partial]))
    assert not any(isinstance(a, Withdraw) for a in reconcile(skipped, store))


def test_a_saved_launch_with_no_project_is_kept_despite_a_cut_record(clone: Path, rows: LocalState, db: Path):
    from dataclasses import replace

    from deckhand import cuts

    store = building()
    queue_claims(store)
    assert acts(rows, db, Shell(), store).run(a_launch(store, clone)) is Waiting.CLAIM
    saved = rows.get("launching:" + NAME)
    rows.put("launching:" + NAME, {key: value for key, value in saved.items() if key != "project"})
    old = Record(cuts.KIND, cuts.subject("p-old", "s1"), "n0", cuts.AUTHOR, {"cause": cuts.RESHAPED})
    seen = facts(store, hands=tuple(rows.hands().values()), launching=claiming.launching(rows))
    assert seen.reading is not None
    skipped = replace(seen, reading=replace(seen.reading, crewed=[], team_records={(old.kind, old.subject): old}))
    assert not any(isinstance(a, Withdraw) for a in reconcile(skipped, store))
