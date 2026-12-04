from __future__ import annotations

import subprocess
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from deckhand import (
    asks,
    claims,
    config,
    cuts,
    drafts,
    features,
    fleet,
    git,
    implplan,
    queue,
    reading,
    reassign,
    signoff,
    standing,
    wakes,
)
from deckhand.actions import Launch, Leave, Remove, Resume, SettleMerge, Stop
from deckhand.acts import Acts
from deckhand.claiming import machine
from deckhand.linear.client import LinearError
from deckhand.lines import Waiting
from deckhand.reconcile import reconcile
from deckhand.records import HAND, Record
from deckhand.store.fake import FakeStore
from deckhand.store.local import LocalRecords
from deckhand.store.state import LocalState
from tests.shell import Shell, row
from tests.test_git import repo_with_story
from tests.test_reconcile import facts, held, launch, mail, nudge, started, story
from tests.test_step_hand import ME, building, clone, state

__all__ = ["clone", "state"]

OLD = "bob/acme-1-orders"
STOPPED = "ACME-1 now belongs to bob; its hand is stopped"


def claimed(by: str, branch: str = OLD, at: str = "", seq: int = 0) -> Record:
    found = Record(claims.KIND, "s1", by, "agent:engine", {"by": by, "name": by, "branch": branch})
    return replace(found, at=at, seq=seq)


def in_progress(owner: str, *claims_by: str) -> FakeStore:
    store = building()
    store.assign("s1", owner)
    store.set_issue_state("s1", reassign.IN_PROGRESS)
    for by in claims_by:
        store.put_record("s1", claimed(by))
    return store


def test_reassigned_story_stops_the_old_owners_hand_with_a_line(clone: Path):
    store = in_progress("bob", ME, "bob")
    live = row("ACME-1", "working", "busy")
    [stop] = reconcile(facts(store, live, hands=(held(),)), store)
    assert stop == Stop("hand-ACME-1", "id-ACME-1", STOPPED, say=STOPPED, reassigned="s1")


def test_the_race_loser_is_stopped_even_when_its_claim_wins_the_tie(clone: Path):
    store = in_progress("bob")
    feature = features.current(store, "ACME")
    assert feature is not None
    tied = [claimed("bob", at="2026-12-01T10:00:00.000Z", seq=3), claimed(ME, at="2026-12-01T10:00:00.001Z", seq=3)]
    feature = replace(feature, records={**feature.records, "s1": [*feature.records["s1"], *tied]})
    latest = claims.latest(feature.records["s1"])
    assert latest is not None and latest.data["by"] == ME
    hands = fleet.hands(fleet.sessions(Shell(row("ACME-1", "working", "busy"))).sessions)
    stopped = Stop("hand-ACME-1", "id-ACME-1", STOPPED, say=STOPPED, reassigned="s1")
    assert reassign.stops(feature, ME, hands) == [stopped]


def test_a_hand_of_a_story_still_mine_or_unassigned_is_not_stopped(clone: Path):
    live = row("ACME-1", "working", "busy")
    for owner in (ME, None):
        store = building()
        if owner is not None:
            store.assign("s1", owner)
        found = reconcile(facts(store, live, hands=(held(),), cap=2), store)
        assert not any(isinstance(action, Stop) for action in found)


def test_reassigned_story_starts_fresh_for_the_new_owner_from_the_pushed_branch(clone: Path, tmp_path: Path):
    store = in_progress(ME, "bob")
    assert reconcile(facts(store), store) == [launch(store, clone)]
    assert reassign.branch(story(store, "ACME-1"), store.records("s1")) == OLD
    shell = Shell(pushed=(OLD,))
    store.writes.clear()
    db = tmp_path / "deckhand.db"
    with LocalState(db) as rows:
        assert Acts(rows, LocalRecords(db), lambda: store, shell).run(launch(store, clone)) is None
        here = machine(rows)
    worktree = clone / ".worktrees" / OLD
    assert ["git", "worktree", "add", "-b", OLD, str(worktree), f"origin/{OLD}"] in [argv for argv, _ in shell.calls]
    latest = claims.latest(store.records("s1"))
    wanted = {"by": ME, "name": ME, "branch": OLD, "launch": "story", claims.TENURE: 1, claims.MACHINE: here}
    assert latest is not None and latest.data == wanted
    assert ("assign", "s1", ME) not in store.writes


def test_same_operator_on_another_machine_is_still_held_elsewhere(clone: Path):
    for claims_by in ((), (ME,), ("bob", ME)):
        store = in_progress(ME, *claims_by)
        assert reassign.held_elsewhere(story(store, "ACME-1"), store.records("s1"), ME)
        assert reconcile(facts(store), store) == [launch(store, clone, "ACME-2")]


def test_a_story_with_a_local_start_or_the_latest_claim_by_another_is_not_held_elsewhere(clone: Path):
    store = in_progress(ME, "bob")
    assert not reassign.held_elsewhere(story(store, "ACME-1"), store.records("s1"), ME)
    start = Record(asks.HAND_START, "s1", "", HAND, {"kind": queue.STORY_HAND, "session": "hand-ACME-1"})
    mine = in_progress(ME, ME)
    assert not reassign.held_elsewhere(story(mine, "ACME-1"), [*mine.records("s1"), start], ME)


@pytest.mark.parametrize(("machine", "held"), [("here", False), ("there", True)])
def test_a_claim_tied_with_a_failed_try_is_held_elsewhere_only_from_another_machine(machine: str, held: bool):
    store = in_progress(ME)
    tie = replace(claimed(ME), data=claimed(ME).data | {"machine": machine}, seq=3)
    mark = Record(reassign.TRIED, "s1", "", claims.AUTHOR, {"seq": 3, "machine": "here"})
    assert reassign.held_elsewhere(story(store, "ACME-1"), [tie, mark], ME) is held


def test_the_branch_is_none_while_the_latest_claim_is_the_owners():
    store = in_progress(ME, "bob", ME)
    assert reassign.branch(story(store, "ACME-1"), store.records("s1")) is None
    assert reassign.branch(story(store, "ACME-1"), []) is None


def test_a_reassignment_stop_keeps_the_worktree_and_reads_under_team(clone: Path, tmp_path: Path):
    store = in_progress("bob", ME, "bob")
    live = row("ACME-1", "working", "busy")
    [stop] = reconcile(facts(store, live, hands=(held(),)), store)
    shell = Shell(live)
    db = tmp_path / "deckhand.db"
    with LocalState(db) as rows:
        assert Acts(rows, LocalRecords(db), lambda: store, shell).run(stop) is None
    assert [argv for argv, _ in shell.calls] == [["claude", "stop", "id-ACME-1"]]
    stopped = row("ACME-1", "stopped")
    assert not any(isinstance(a, Remove) for a in reconcile(facts(store, stopped, hands=(held(),)), store))
    read = fleet.sessions(Shell(stopped))
    found = reading.read(store, lambda: store, "ACME", read, config.local(), datetime(2026, 12, 1, tzinfo=UTC))
    hands = standing.live(read.sessions)
    kinds = [(e.kind, e.ref) for e in standing.classify(found.facts | {"stories": found.facts["order"]}, hands)]
    assert (standing.TEAM, "ACME-1") in kinds


BACKUP = "refs/deckhand/stale/ACME-1/2-id-ACME-1"
CAME_BACK = f"ACME-1 came back; a fresh hand starts, and any earlier local work is kept at {BACKUP}"
KEPT = f"earlier local work is kept at {BACKUP}"


def came_back(*claims_by: str) -> FakeStore:
    store = in_progress(ME, *claims_by)
    started(store)
    return store


def fresh(store: FakeStore, clone: Path) -> Launch:
    return replace(launch(store, clone), backup=BACKUP, say=CAME_BACK)


def test_a_story_reassigned_away_and_back_removes_the_old_session_and_launches_fresh(clone: Path):
    store = came_back(ME, "bob")
    found = reconcile(facts(store, row("ACME-1", "stopped"), hands=(held(restarts=1),)), store)
    assert found == [Remove("hand-ACME-1", "id-ACME-1", stop=False), fresh(store, clone)]


def test_a_story_reassigned_back_and_reshaped_retires_the_old_session_and_launches_fresh(clone: Path):
    store = came_back(ME, "bob")
    store.put_record("s1", Record(cuts.RESHAPED, "p2", "n1", cuts.AUTHOR, {"from": "p1", "by": ME}))
    assert queue.last_start(store.records("s1")) is None
    found = reconcile(facts(store, row("ACME-1", "stopped"), hands=(held(restarts=1),)), store)
    assert found == [Remove("hand-ACME-1", "id-ACME-1", stop=False), fresh(store, clone)]
    assert not any(isinstance(action, Resume) for action in found)


def test_a_story_back_with_mail_for_its_old_hand_is_never_resumed(clone: Path):
    store = came_back(ME, "bob")
    found = reconcile(facts(store, row("ACME-1", "stopped"), hands=(held(),), pending=(mail(),)), store)
    assert not any(isinstance(action, Resume) for action in found)
    assert found == [Remove("hand-ACME-1", "id-ACME-1", stop=False), fresh(store, clone)]


def test_a_hand_stopped_for_another_reason_still_resumes(clone: Path):
    store = came_back(ME, "bob", ME)
    assert reconcile(facts(store, row("ACME-1", "stopped"), hands=(held(),)), store) == [nudge(store)]


def test_a_hand_stopped_for_a_reassignment_starts_fresh_even_when_its_own_claim_won(clone: Path, tmp_path: Path):
    store = in_progress("bob", "bob", ME)
    [stop] = reconcile(facts(store, row("ACME-1", "working", "busy"), hands=(held(),)), store)
    assert stop == Stop("hand-ACME-1", "id-ACME-1", STOPPED, say=STOPPED, reassigned="s1")
    db = tmp_path / "deckhand.db"
    with LocalState(db) as rows:
        assert Acts(rows, LocalRecords(db), lambda: store, Shell(row("ACME-1", "working"))).run(stop) is None
    assert [r.kind for r in LocalRecords(db).records("s1")] == [reassign.STOPPED]
    store.assign("s1", ME)
    started(store)
    store.put_record("s1", reassign.marker("s1"))
    found = reconcile(facts(store, row("ACME-1", "stopped"), hands=(held(),)), store)
    assert found == [Remove("hand-ACME-1", "id-ACME-1", stop=False), fresh(store, clone)]


def test_the_fresh_hand_keeps_the_old_work_on_a_ref_and_builds_from_the_pushed_branch(clone: Path, tmp_path: Path):
    store = came_back(ME, "bob")
    worktree = clone / ".worktrees" / OLD
    worktree.mkdir(parents=True)
    shell = Shell(row("ACME-1", "stopped"), pushed=(OLD,), branches=(OLD,))
    db = tmp_path / "deckhand.db"
    LocalRecords(db).put_record("s1", reassign.marker("s1"))
    with LocalState(db) as rows:
        rows.want("hand-ACME-1", "ACME-1", "s1", queue.STORY_HAND, str(worktree))
        rows.adopt("hand-ACME-1", "id-ACME-1", "sid-ACME-1")
        rows.restarted("hand-ACME-1")
        acts = Acts(rows, LocalRecords(db), lambda: store, shell)
        assert acts.run(Remove("hand-ACME-1", "id-ACME-1", stop=False)) is None
        assert acts.run(fresh(store, clone)) is None
        hand = rows.hands()["hand-ACME-1"]
        assert (hand.restarts, hand.short, hand.session) == (0, "1444880d", None)
    calls = shell.calls
    aside = [
        (["git", "add", "--all"], worktree),
        (["git", "write-tree"], worktree),
        (["git", "update-ref", BACKUP, ""], worktree),
        (["git", "reset", "--hard", f"origin/{OLD}"], worktree),
        (["git", "clean", "-fd"], worktree),
    ]
    assert [call for call in calls if call in aside] == aside
    assert (["claude", "rm", "id-ACME-1"], None) in calls and (["claude", "stop", "id-ACME-1"], None) not in calls
    assert not any(argv[:3] == ["git", "worktree", "add"] for argv, _ in calls)
    assert len(shell.launches()) == 1
    latest = claims.latest(store.records("s1"))
    assert latest is not None and latest.data["by"] == ME
    assert reassign.STOPPED not in [r.kind for r in LocalRecords(db).records("s1")]


def test_a_back_branch_never_on_origin_keeps_its_commits_and_starts_from_the_base(clone: Path, tmp_path: Path):
    store = came_back(ME, "bob")
    shell = Shell(branches=(OLD,))
    db = tmp_path / "deckhand.db"
    with LocalState(db) as rows:
        assert Acts(rows, LocalRecords(db), lambda: store, shell).run(fresh(store, clone)) is None
    aside = [
        (["git", "update-ref", BACKUP, f"refs/heads/{OLD}"], clone),
        (["git", "branch", "-f", OLD, "origin/HEAD"], clone),
        (["git", "worktree", "add", str(clone / ".worktrees" / OLD), OLD], clone),
    ]
    assert [call for call in shell.calls if call in aside] == aside


def test_after_the_fresh_claim_a_stopped_hand_resumes_without_a_reset(clone: Path):
    store = came_back(ME, "bob")
    store.put_record("s1", claimed(ME))
    found = reconcile(facts(store, row("ACME-1", "stopped"), hands=(held(),)), store)
    assert found == [nudge(store)]


def out(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def worked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, str]:
    clone = repo_with_story(tmp_path, monkeypatch)
    (clone / ".gitignore").write_text("*.log\n")
    out(clone, "add", ".gitignore")
    out(clone, "commit", "-q", "-m", "ignore logs")
    worktree = git.worktree_path(clone, OLD)
    out(clone, "worktree", "add", "-q", "-b", OLD, str(worktree))
    (worktree / "a.txt").write_text("edited\n")
    (worktree / "new.txt").write_text("new\n")
    (worktree / "build.log").write_text("log\n")
    return clone, worktree, out(clone, "rev-parse", "main").strip()


def test_set_aside_keeps_edits_and_untracked_files_on_the_ref_and_leaves_ignored_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    clone, worktree, base = worked(tmp_path, monkeypatch)
    reassign.set_aside(clone, OLD, base, BACKUP, git.run)
    assert out(clone, "show", f"{BACKUP}:a.txt") == "edited\n"
    assert out(clone, "show", f"{BACKUP}:new.txt") == "new\n"
    assert (worktree / "a.txt").read_text() == "one\n" and not (worktree / "new.txt").exists()
    assert (worktree / "build.log").exists()
    assert out(worktree, "status", "--porcelain") == ""


def test_set_aside_again_never_moves_a_kept_ref(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    clone, worktree, base = worked(tmp_path, monkeypatch)
    reassign.set_aside(clone, OLD, base, BACKUP, git.run)
    kept = out(clone, "rev-parse", BACKUP)
    reassign.set_aside(clone, OLD, base, BACKUP, git.run)
    assert out(clone, "rev-parse", BACKUP) == kept
    assert out(clone, "show", f"{BACKUP}:new.txt") == "new\n"


class Unreachable(FakeStore):
    def assignee(self, issue: str) -> None:
        raise LinearError("unreachable", "Linear did not answer")


def updates(shell: Shell) -> list[list[str]]:
    return [argv for argv, _ in shell.calls if argv[:2] == ["git", "update-ref"]]


def test_a_fresh_launch_retried_after_a_linear_error_names_and_keeps_the_same_ref(clone: Path, tmp_path: Path):
    store = came_back(ME, "bob")
    store.put_record("s1", reassign.marker("s1"))
    db, shell = tmp_path / "deckhand.db", Shell(branches=(OLD,))
    with LocalState(db) as rows:
        rows.want("hand-ACME-1", "ACME-1", "s1", queue.STORY_HAND, str(clone / ".worktrees" / OLD))
        rows.adopt("hand-ACME-1", "id-ACME-1", "sid-ACME-1")
        line = Acts(rows, LocalRecords(db), lambda: Unreachable(), shell, lambda: store).run(fresh(store, clone))
        assert line == f"ACME-1: unreachable: Linear did not answer; earlier local work is kept at {BACKUP}"
        hands = tuple(rows.hands().values())
        [again] = [a for a in reconcile(facts(store, hands=hands), store) if isinstance(a, Launch)]
        assert again.backup == BACKUP
        assert Acts(rows, LocalRecords(db), lambda: store, shell).run(again) is None
    assert [argv[2] for argv in updates(shell)] == [BACKUP]


def test_a_landed_fresh_launch_settles_the_old_hands_mail_and_takes_later_mail(clone: Path, tmp_path: Path):
    store = came_back(ME, "bob")
    db = tmp_path / "deckhand.db"
    with LocalState(db) as rows:
        rows.want("hand-ACME-1", "ACME-1", "s1", queue.STORY_HAND, str(clone / ".worktrees" / OLD))
        rows.adopt("hand-ACME-1", "id-ACME-1", "sid-ACME-1")
        for kind in (asks.ANSWER, "nudge", "sync"):
            rows.post(f"{kind}:old", "hand-ACME-1", kind, f"old {kind}")
        assert Acts(rows, LocalRecords(db), lambda: store, Shell(branches=(OLD,))).run(fresh(store, clone)) is None
        assert rows.pending("hand-ACME-1") == []
        rows.post("wake:new", "hand-ACME-1", asks.ANSWER, "new")
        rows.adopt("hand-ACME-1", "1444880d", "sid-new")
        rows.turn_started("hand-ACME-1")
        pending, hands = tuple(rows.pending()), tuple(rows.hands().values())
    stopped = row("ACME-1", "stopped") | {"id": "1444880d", "sessionId": "sid-new"}
    found = reconcile(facts(store, stopped, hands=hands, pending=pending), store)
    [resume] = [action for action in found if isinstance(action, Resume)]
    assert (resume.session, resume.seqs) == ("sid-new", tuple(m.seq for m in pending))


def landed_at(store: FakeStore) -> int:
    latest = claims.latest(store.records("s1"))
    assert latest is not None
    return latest.seq


def test_a_claim_by_another_at_the_version_mine_landed_at_is_a_tie_and_resumes(clone: Path):
    store = came_back(ME, "bob")
    store.put_record("s1", reassign.seen("s1", landed_at(store)))
    found = reconcile(facts(store, row("ACME-1", "stopped"), hands=(held(),)), store)
    assert found == [nudge(store)]


def test_a_claim_by_another_above_the_version_mine_landed_at_starts_fresh(clone: Path):
    store = came_back(ME, "bob")
    store.put_record("s1", reassign.seen("s1", landed_at(store) - 1))
    found = reconcile(facts(store, row("ACME-1", "stopped"), hands=(held(),)), store)
    assert found == [Remove("hand-ACME-1", "id-ACME-1", stop=False), fresh(store, clone)]


def test_a_landed_claim_keeps_the_version_it_saw_and_drops_the_marker(clone: Path, tmp_path: Path):
    store = came_back(ME, "bob")
    db = tmp_path / "deckhand.db"
    LocalRecords(db).put_record("s1", reassign.marker("s1"))
    with LocalState(db) as rows:
        assert Acts(rows, LocalRecords(db), lambda: store, Shell()).run(fresh(store, clone)) is None
    assert {r.kind: r.data for r in LocalRecords(db).records("s1")}.get(reassign.SEEN) == {"seq": landed_at(store)}
    assert reassign.STOPPED not in [r.kind for r in LocalRecords(db).records("s1")]


def test_a_story_assigned_away_from_a_stopped_or_gone_hand_is_marked(clone: Path):
    store = in_progress("bob", ME, "bob")
    leave = Leave("hand-ACME-1", "s1", (reassign.marker("s1"),))
    for sessions in ((row("ACME-1", "stopped"),), ()):
        assert leave in reconcile(facts(store, *sessions, hands=(held(),)), store)
    store.put_record("s1", reassign.marker("s1"))
    assert leave not in reconcile(facts(store, row("ACME-1", "stopped"), hands=(held(),)), store)
    assert not any(isinstance(a, Leave) for a in reconcile(facts(store, row("ACME-1", "stopped")), store))


def planned_and_signed(store: FakeStore) -> None:
    stamp = claims.stamp(store.records("s1"))
    store.put_record("s1", Record(implplan.PURPOSE, "s1", "v1", "agent:implplan", {implplan.OWNER: ME} | stamp))
    signed = {"answer": signoff.SIGN, "by": ME} | stamp
    store.put_record("s1", Record(signoff.KIND, "s1", "c1:d1", "person:session-1", signed))


def held_and_signed(store: FakeStore) -> tuple[bool, bool]:
    found = story(store, "ACME-1")
    records = features.owned(found, store.records("s1"))
    return implplan.held(records, found) is not None, signoff.signed(records, "s1") is not None


def test_a_stale_draft_claim_landing_after_my_build_claim_is_no_handover(clone: Path, monkeypatch: pytest.MonkeyPatch):
    store = came_back()
    claims.claim(store, story(store, "ACME-1"), ME, ME, "acme-1-orders", queue.STORY_HAND, 1)
    store.put_record("s1", reassign.seen("s1", landed_at(store)))
    planned_and_signed(store)
    owner = store.operator("viewer-9", "Owner")
    monkeypatch.setattr(owner, "assignee", lambda issue: None)
    stale = {**story(owner, "ACME-1"), "assignee": None, "assignee_name": None}
    claims.claim(owner, stale, "viewer-9", "Owner", "owner-draft", queue.DRAFT_HAND, 1)
    found = reconcile(facts(store, row("ACME-1", "stopped"), hands=(held(),)), store)
    assert [action for action in found if not isinstance(action, SettleMerge)] == [nudge(store)]
    assert held_and_signed(store) == (True, True)
    records = store.records("s1")
    assert (drafts.built(records), drafts.writing(records)) == (True, False)


def test_a_draft_claim_in_the_build_claims_place_names_no_owner_branch_or_handover():
    store = building()
    data = {"by": "viewer-9", "name": "Owner", "branch": "owner-draft", "launch": queue.DRAFT_HAND}
    store.put_record("s1", Record(claims.KIND, "s1", "viewer-9", claims.AUTHOR, data))
    records = store.records("s1")
    assert claims.latest(records) is None and reassign.branch(story(store, "ACME-1"), records) is None
    assert not reassign.handed_back(records, ME)


@pytest.mark.parametrize("bob_claims", [False, True])
def test_a_plan_and_sign_off_from_before_a_handover_never_count_after_it(clone: Path, tmp_path: Path, bob_claims: bool):
    store = building()
    db = tmp_path / "deckhand.db"
    with LocalState(db) as rows:
        acts = Acts(rows, LocalRecords(db), lambda: store, Shell())
        assert acts.run(launch(store, clone)) is None
        planned_and_signed(store)
        assert held_and_signed(store) == (True, True)
        store.assign("s1", "bob")
        if bob_claims:
            tenure = claims.next_tenure(store.records("s1"), fresh=True)
            claims.claim(store, story(store, "ACME-1"), "bob", "bob", OLD, queue.STORY_HAND, tenure)
        store.assign("s1", ME)
        LocalRecords(db).put_record("s1", reassign.marker("s1"))
        assert acts.run(fresh(store, clone)) is None
    assert held_and_signed(store) == (False, False)


def test_a_relaunch_and_a_claim_tie_keep_the_tenure_and_the_plan(clone: Path, tmp_path: Path):
    store = building()
    db = tmp_path / "deckhand.db"
    with LocalState(db) as rows:
        acts = Acts(rows, LocalRecords(db), lambda: store, Shell())
        assert acts.run(launch(store, clone)) is None
        planned_and_signed(store)
        tie = claims.next_tenure([], fresh=True)
        store.put_record("s1", replace(claimed("bob"), data=claimed("bob").data | {claims.TENURE: tie}))
        assert held_and_signed(store) == (True, True)
        assert acts.run(replace(launch(store, clone, restart=True), kind=queue.DRAFT_HAND)) is None
    latest = claims.latest(store.records("s1"), draft=True)
    assert latest is not None and latest.data["by"] == ME and latest.data["launch"] == queue.DRAFT_HAND
    assert claims.stamp(store.records("s1")) == {claims.TENURE: tie}
    assert held_and_signed(store) == (True, True)


def test_two_handovers_keep_both_works_on_their_own_refs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    clone, worktree, base = worked(tmp_path, monkeypatch)
    bare = held(short=None, session=None)
    first = reassign.backup("ACME-1", bare, [claimed("bob", seq=2)])
    reassign.set_aside(clone, OLD, base, first, git.run)
    (worktree / "second.txt").write_text("second\n")
    second = reassign.backup("ACME-1", bare, [claimed(ME, seq=3)])
    reassign.set_aside(clone, OLD, base, second, git.run)
    assert out(clone, "show", f"{first}:new.txt") == "new\n"
    assert out(clone, "show", f"{second}:second.txt") == "second\n"


def queue_claims(store: FakeStore) -> list[tuple[str, Record]]:
    put, queued = store.put_record, []

    def held_back(issue: str, record: Record) -> int:
        if record.kind != claims.KIND:
            return put(issue, record)
        if (issue, record) not in queued:
            queued.append((issue, record))
        visible = claims.latest(store.records(issue))
        return (visible.seq if visible is not None else 0) + 1

    store.put_record = held_back
    return queued


def test_a_claim_tied_with_my_queued_one_is_waited_out_on_a_tenure_of_its_own(clone: Path, tmp_path: Path):
    store = building()
    put = store.put_record

    def tied(issue: str, record: Record) -> int:
        if record.kind != claims.KIND:
            return put(issue, record)
        return put(issue, replace(record, data=record.data | {"by": "bob", "name": "bob"}))

    store.put_record = tied
    db, shell = tmp_path / "deckhand.db", Shell()
    with LocalState(db) as rows:
        acts = Acts(rows, LocalRecords(db), lambda: store, shell)
        assert acts.run(launch(store, clone)) is Waiting.CLAIM
        del store.put_record
        assert acts.run(launch(store, clone)) is None
    mine = claims.latest(store.records("s1"))
    [seen] = [r.data["seq"] for r in LocalRecords(db).records("s1") if r.kind == reassign.SEEN]
    assert len(shell.launches()) == 1 and mine is not None and (mine.data["by"], seen) == (ME, mine.seq)
    assert mine.data[claims.TENURE] == 2
    assert not reassign.handed_back([*store.records("s1"), *LocalRecords(db).records("s1")], ME)


def test_a_fresh_launch_waits_for_its_claim_to_land_and_keeps_its_ref(clone: Path, tmp_path: Path):
    store = came_back(ME, "bob")
    queue_claims(store)
    db, shell = tmp_path / "deckhand.db", Shell(branches=(OLD,))
    LocalRecords(db).put_record("s1", reassign.marker("s1"))
    with LocalState(db) as rows:
        rows.want("hand-ACME-1", "ACME-1", "s1", queue.STORY_HAND, str(clone / ".worktrees" / OLD))
        rows.adopt("hand-ACME-1", "id-ACME-1", "sid-ACME-1")
        acts = Acts(rows, LocalRecords(db), lambda: store, shell)
        assert acts.run(fresh(store, clone)) is Waiting.CLAIM
        assert shell.launches() == [] and rows.hands()["hand-ACME-1"].short == "id-ACME-1"
        assert reassign.STOPPED in [r.kind for r in LocalRecords(db).records("s1")]
        del store.put_record
        assert acts.run(fresh(store, clone)) is None
    assert len(shell.launches()) == 1 and [argv[2] for argv in updates(shell)] == [BACKUP]


def test_a_refused_fresh_launch_names_the_kept_ref(clone: Path, tmp_path: Path):
    store = came_back(ME, "bob")
    action = fresh(store, clone)
    store.assign("s1", "bob")
    db = tmp_path / "deckhand.db"
    with LocalState(db) as rows:
        rows.want("hand-ACME-1", "ACME-1", "s1", queue.STORY_HAND, str(clone / ".worktrees" / OLD))
        rows.adopt("hand-ACME-1", "id-ACME-1", "sid-ACME-1")
        line = Acts(rows, LocalRecords(db), lambda: store, Shell(branches=(OLD,))).run(action)
    assert line == f"ACME-1: ACME-1 was just taken by bob; earlier local work is kept at {BACKUP}"


def test_a_fresh_hand_on_a_branch_behind_main_is_told_to_bring_main_in(clone: Path, tmp_path: Path):
    store = came_back(ME, "bob")
    db, shell = tmp_path / "deckhand.db", Shell(fail=(("git", "merge-base", "--is-ancestor"),))
    with LocalState(db) as rows:
        assert Acts(rows, LocalRecords(db), lambda: store, shell).run(fresh(store, clone)) is None
        assert [m.kind for m in rows.pending("hand-ACME-1")] == [wakes.SYNC]


def claim_writes(store: FakeStore) -> int:
    return sum(1 for write in store.writes if write[:3] == ("put_record", "s1", claims.KIND))


@pytest.mark.parametrize("marked", [True, False])
def test_a_fresh_launch_completes_on_the_tick_after_its_claim_lands(clone: Path, tmp_path: Path, marked: bool):
    store = came_back(ME, "bob")
    if marked:
        store.put_record("s1", reassign.marker("s1"))
    queued = queue_claims(store)
    stopped = row("ACME-1", "stopped")
    shell = Shell(stopped, branches=(OLD,), fail=(("git", "merge-base", "--is-ancestor"),))
    with LocalState(tmp_path / "deckhand.db") as rows:
        rows.want("hand-ACME-1", "ACME-1", "s1", queue.STORY_HAND, str(clone / ".worktrees" / OLD))
        rows.adopt("hand-ACME-1", "id-ACME-1", "sid-ACME-1")
        rows.post("wake:old", "hand-ACME-1", asks.ANSWER, "old")
        acts = Acts(rows, store, lambda: store, shell)

        def tick() -> list:
            seen = facts(store, stopped, hands=tuple(rows.hands().values()), pending=tuple(rows.pending()))
            found = reconcile(seen, store)
            assert not any(isinstance(action, Resume) for action in found)
            return [(action, acts.run(action)) for action in found]

        for _ in range(2):
            [(first, line)] = [(a, line) for a, line in tick() if isinstance(a, Launch)]
            assert (first.backup, line) == (BACKUP, Waiting.CLAIM)
        del store.put_record
        [(issue, claim)] = queued
        store.put_record(issue, claim)
        landed = claim_writes(store)
        [(second, line)] = [(a, line) for a, line in tick() if isinstance(a, Launch)]
        assert (second.backup, second.say, line) == (BACKUP, CAME_BACK, None)
        assert claim_writes(store) == landed and len(shell.launches()) == 1
        assert [m.kind for m in rows.pending("hand-ACME-1")] == [wakes.SYNC]
    assert [argv[2] for argv in updates(shell)] == [BACKUP]


def test_a_story_taken_after_its_set_aside_keeps_the_kept_ref_when_it_comes_back(clone: Path, tmp_path: Path):
    store = came_back(ME, "bob")
    store.put_record("s1", reassign.marker("s1"))
    stopped = row("ACME-1", "stopped")
    shell = Shell(stopped, branches=(OLD,))
    with LocalState(tmp_path / "deckhand.db") as rows:
        rows.want("hand-ACME-1", "ACME-1", "s1", queue.STORY_HAND, str(clone / ".worktrees" / OLD))
        rows.adopt("hand-ACME-1", "id-ACME-1", "sid-ACME-1")
        acts = Acts(rows, store, lambda: store, shell)

        def tick() -> list[tuple[Launch, str | None]]:
            seen = facts(store, stopped, hands=tuple(rows.hands().values()), pending=tuple(rows.pending()))
            found = reconcile(seen, store)
            return [(a, acts.run(a)) for a in found if isinstance(a, Launch) and a.name == "hand-ACME-1"]

        store.assignee = lambda issue: "carol"
        [(first, line)] = tick()
        assert first.backup == BACKUP and line == f"ACME-1: ACME-1 was just taken by carol; {KEPT}"
        del store.assignee
        store.assign("s1", "carol")
        store.put_record("s1", claimed("carol"))
        assert tick() == []
        store.assign("s1", ME)
        [(back, line)] = tick()
        assert (back.backup, back.say, line) == (BACKUP, CAME_BACK, None)
    assert [argv[2] for argv in updates(shell)] == [BACKUP]


def test_a_saved_tenure_at_or_below_the_visible_one_is_never_reused(clone: Path, tmp_path: Path):
    store = came_back(ME, "bob")
    store.put_record("s1", reassign.marker("s1", BACKUP, 1))
    store.put_record("s1", replace(claimed("bob"), data=claimed("bob").data | {claims.TENURE: 4}))
    with LocalState(tmp_path / "deckhand.db") as rows:
        assert Acts(rows, store, lambda: store, Shell()).run(fresh(store, clone)) is None
    assert claims.tenure(store.records("s1")) == 5
