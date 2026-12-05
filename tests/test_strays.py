from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

from deckhand import approval, crew, features, review_gaps, startable, strays
from deckhand.actions import Flush, Heal, Launch
from deckhand.acts import Acts
from deckhand.features import FEATURE_LABEL, Phase
from deckhand.linear.client import LinearError
from deckhand.reconcile import reconcile
from deckhand.records import Record
from deckhand.retry import RETRY_AFTER
from deckhand.store import Store
from deckhand.store.fake import FakeStore
from deckhand.store.local import LocalRecords
from deckhand.store.state import LocalState
from tests.fake_graphql import FakeGraphQL
from tests.shell import Shell
from tests.test_clock import started
from tests.test_crew import joined
from tests.test_feature_approval import P1
from tests.test_reconcile import BEA, seen_by
from tests.test_shared import PROJECT, STORY, A, B, creates, down, opened, two_stories
from tests.test_step_hand import ME, building, clone

__all__ = ["clone"]

LEFT = "Alpha's approval was on ACME-1, which left the feature; it is written again on ACME-2"


def moved_away(store: FakeStore) -> None:
    store.create_project("p2", "ACME", "Beta", "", [])
    store.move_issue("s1", "p2")


def phase(store: FakeStore, who: str) -> Phase:
    reader = store if store.viewer()["id"] == who else store.operator(who, who)
    project = reader.project(P1)
    assert project is not None
    return features.phase(features.load(reader, project))


def flushed(store: FakeStore, who: str) -> list[Flush]:
    other, seen = seen_by(store, who)
    return [a for a in reconcile(seen, other) if isinstance(a, Flush)]


def run(tmp_path: Path, store: FakeStore, action: Flush) -> str | None:
    with LocalState(tmp_path / "acts.db") as rows:
        return Acts(rows, LocalRecords(tmp_path / "acts.db"), lambda: store, Shell()).run(action)


def test_an_approval_whose_anchor_left_the_feature_is_written_again_on_the_new_anchor(clone: Path, tmp_path: Path):
    store = building()
    moved_away(store)
    assert phase(store, ME) is Phase.PLANNING
    [flush] = flushed(store, ME)
    assert [(h.feature, h.left, h.anchor, h.anchor_ref, h.record.kind) for h in flush.heals] == [
        ("Alpha", "s1", "s2", "ACME-2", features.APPROVAL)
    ]
    store.writes.clear()
    assert run(tmp_path, store, flush) == LEFT
    assert store.writes == [("put_record", "s2", features.APPROVAL, P1)]
    assert phase(store, ME) is Phase.BUILDING and phase(store, BEA) is Phase.BUILDING
    assert flushed(store, ME) == []


def test_nothing_heals_on_a_failed_or_partial_read(clone: Path):
    store = building()
    moved_away(store)
    failed = replace(seen_by(store, ME)[1], readable=False)
    assert [a for a in reconcile(failed, store) if isinstance(a, Flush)] == []
    project = store.project(P1)
    assert project is not None
    partial = replace(features.load(store, project), issues=None)
    assert strays.found(store, partial) == [] and strays.heals(store, partial, ME) == []
    assert [h.left for f in flushed(store, ME) for h in f.heals] == ["s1"]


def test_no_draft_hand_starts_while_an_approval_waits_to_be_healed(clone: Path):
    store = building()
    store.create_issue("s3", "ACME", "Refunds", "Outcome: a refund is paid.", P1, ["widgets"])
    moved_away(store)
    other, seen = seen_by(store, ME, cap=2)
    project = store.project(P1)
    assert project is not None
    feature = features.load(store, project)
    works = startable.startable(store, feature, ME, seen.clones)
    assert [(w.story["identifier"], w.kind) for w in works] == [("ACME-3", startable.DRAFT)]
    assert strays.guarded(store, feature, works) == []
    assert [a for a in reconcile(seen, other) if isinstance(a, Launch)] == []
    _, offline = seen_by(store, BEA, cap=2)
    assert [a for a in reconcile(replace(offline, readable=False), store) if isinstance(a, Launch)] == []


def test_only_own_records_are_written_again(clone: Path, tmp_path: Path):
    store = building()
    store.set_project_lead(P1, ME)
    joined(store, BEA)
    moved_away(store)
    [mine] = flushed(store, ME)
    assert [h.record.kind for h in mine.heals] == [features.APPROVAL]
    _, seen = seen_by(store, ME)
    assert seen.reading is not None
    left = "Alpha's crew join was on ACME-1, which left the feature; only its writer's engine writes it again"
    assert left in seen.reading.notes
    bea = store.operator(BEA, BEA)
    [theirs] = flushed(store, BEA)
    assert [h.record.kind for h in theirs.heals] == [crew.JOIN]
    bea.writes.clear()
    joins = "Alpha's crew join was on ACME-1, which left the feature; it is written again on ACME-2"
    assert run(tmp_path, bea, theirs) == joins
    assert bea.writes == [("put_record", "s2", crew.JOIN, f"{P1}:{BEA}")]
    project = store.project(P1)
    assert project is not None
    assert BEA in crew.members(features.load(store, project))


def test_a_story_moved_in_brings_no_feature_record(clone: Path):
    store = building()
    store.create_project("p2", "ACME", "Beta", "", [FEATURE_LABEL])
    store.set_project_dates("p2", "2026-11-16", "2026-11-23")
    started(store, "2026-11-16T00:00:00Z", "p2")
    for id, title in (("t1", "Invoices"), ("t2", "Receipts")):
        store.create_issue(id, "ACME", title, "Outcome: paid.", "p2", ["widgets"])
    beta = Record(features.APPROVAL, "p2", "bv1", "person:s", {"answer": "Approve", "by": ME})
    store.put_record("t1", beta)
    store.operator(BEA, BEA).put_record("t1", Record(crew.JOIN, f"p2:{BEA}", "bv1", "person:s", {"answer": crew.YES}))
    store.move_issue("t1", P1)
    alpha_project, beta_project = store.project(P1), store.project("p2")
    assert alpha_project is not None and beta_project is not None
    alpha = features.load(store, alpha_project)
    assert alpha.approval is not None and alpha.approval.version != "bv1"
    assert crew.members(alpha) == frozenset() and strays.found(store, alpha) == []
    [heal] = strays.heals(store, features.load(store, beta_project), ME)
    assert (heal.project, heal.left, heal.anchor, heal.record) == ("p2", "t1", "t2", beta)


def test_a_healed_record_takes_a_version_above_the_one_that_left(tmp_path: Path):
    fake = two_stories()
    store, client = opened(tmp_path, fake)
    for version in ("fv1", "fv2"):
        store.put_record(STORY, Record(features.APPROVAL, PROJECT, version, "person:sess", {"by": A}))
    fake.move_issue(STORY, None)
    project = store.project(PROJECT)
    assert project is not None
    [stray] = strays.found(store, features.load(store, project))
    assert (stray.issue, stray.version, stray.by) == (STORY, 2, A)
    [heal] = strays.heals(store, features.load(store, project), A)
    assert heal == Heal(PROJECT, "Alpha", STORY, "ACME-1", "s2", "ACME-2", stray.record)
    assert strays.heal(store, heal) == LEFT
    sent = creates(client)[-1]
    assert sent["issueId"] == "s2"
    assert [(e["kind"], e["version"], e["content"]) for e in json.loads(sent["metadata"]["records"])] == [
        (features.APPROVAL, 3, "fv2")
    ]
    assert strays.found(store, features.load(store, project)) == []
    assert strays.heal(store, heal) == LEFT and len(creates(client)) == 3


def test_a_review_outcome_that_left_is_written_once(clone: Path):
    store = building()
    store.set_project_lead(P1, ME)
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    approval.share_review(store, feature, [r for s in feature.live for r in feature.records.get(s["id"], [])])
    moved_away(store)
    [flush] = flushed(store, ME)
    assert [h.record.kind for h in flush.heals] == [features.APPROVAL, review_gaps.KIND] and flush.shares == ()


def alpha(store: FakeStore) -> features.Feature:
    project = store.project(P1)
    assert project is not None
    return features.load(store, project)


def test_a_join_that_left_holds_no_draft(clone: Path):
    store = building()
    store.create_issue("s3", "ACME", "Refunds", "Outcome: a refund is paid.", P1, ["widgets"])
    approval = alpha(store).approval
    assert approval is not None
    store.put_record("s2", approval)
    store.operator(BEA, BEA).put_record("s1", Record(crew.JOIN, f"{P1}:{BEA}", "v1", "person:s", {"answer": crew.YES}))
    moved_away(store)
    feature = alpha(store)
    assert [row.record.kind for row in strays.found(store, feature)] == [crew.JOIN]
    works = startable.startable(store, feature, ME, {"widgets": clone})
    assert [(w.story["identifier"], w.kind) for w in works] == [("ACME-3", startable.DRAFT)]
    assert strays.guarded(store, feature, works) == works


def test_a_heal_linear_did_not_take_says_queued_and_is_not_repeated(tmp_path: Path):
    fake = two_stories()
    store, client = opened(tmp_path, fake)
    store.put_record(STORY, Record(features.APPROVAL, PROJECT, "fv1", "person:sess", {"by": A}))
    fake.move_issue(STORY, None)
    project = store.project(PROJECT)
    assert project is not None
    [heal] = strays.heals(store, features.load(store, project), A)
    client.fail = [down()]
    queued = "Alpha's approval was on ACME-1, which left the feature; it is queued for ACME-2 until Linear takes it"
    assert strays.heal(store, heal) == queued
    feature = features.load(store, project)
    assert strays.heals(store, feature, A) == [] and [r.record.kind for r in strays.found(store, feature)] == [
        features.APPROVAL
    ]
    client.clock.later(RETRY_AFTER)
    assert store.flush(lambda _: None) == []
    assert strays.found(store, features.load(store, project)) == []


def test_a_heal_that_cannot_read_its_story_still_flushes(tmp_path: Path):
    store = building()
    moved_away(store)
    [flush] = flushed(store, ME)
    flushes: list[str] = []

    def unread(id: str) -> dict:
        raise LinearError("network", "Linear is unreachable")

    def flushing(home: object = None) -> list[str]:
        flushes.append("flush")
        return ["Linear did not take the records for ACME-2 yet: network: Linear is unreachable"]

    store.issue = unread  # type: ignore[method-assign]
    store.flush = flushing  # type: ignore[method-assign]
    assert run(tmp_path, store, flush) == (
        "Linear did not take the records for ACME-2 yet: network: Linear is unreachable; "
        "Linear did not read ACME-1 yet, so Alpha's approval is not written again: network: Linear is unreachable"
    )
    assert flushes == ["flush"]


def test_a_note_on_another_writers_record_reads_no_issue(clone: Path):
    store = building()
    store.set_project_lead(P1, ME)
    joined(store, BEA)
    moved_away(store)
    feature = alpha(store)
    reads: list[str] = []
    issue = store.issue

    def counted(id: str) -> dict | None:
        reads.append(id)
        return issue(id)

    store.issue = counted  # type: ignore[method-assign]
    left = "Alpha's crew join was on ACME-1, which left the feature; only its writer's engine writes it again"
    assert strays.notes(store, feature, ME) == [left] and reads == []


def test_a_released_feature_heals_nothing(clone: Path):
    store = building()
    moved_away(store)
    store.set_issue_state("s2", "Done")
    feature = alpha(store)
    assert features.phase(feature) is Phase.RELEASED
    assert strays.heals(store, feature, ME) == []


def test_a_story_back_in_the_feature_is_not_written_again_and_says_so(clone: Path):
    store = building()
    approval = alpha(store).approval
    assert approval is not None
    heal = Heal(P1, "Alpha", "s1", "ACME-1", "s2", "ACME-2", approval)
    store.writes.clear()
    back = "Alpha's approval is on ACME-1, which is in the feature again; it is not written again"
    assert strays.heal(store, heal) == back
    assert store.writes == []
    store.archive_issue("s1")
    assert strays.heal(store, heal) == LEFT
    assert store.writes == [("put_record", "s2", features.APPROVAL, P1)]


def test_a_feature_over_the_team_limit_heals_nothing(clone: Path):
    store = building()
    store.set_project_lead(P1, ME)
    store.create_project("p3", "ACME", "Beta", "", [FEATURE_LABEL])
    store.set_project_dates("p3", "2026-11-16", "2026-11-23")
    started(store, "2026-11-16T00:00:00Z", "p3")
    for id in ("t1", "t2"):
        store.create_issue(id, "ACME", f"Beta {id}", "Outcome: paid.", "p3", ["widgets"])
    store.put_record("t1", Record(features.APPROVAL, "p3", "bv1", "person:s", {"answer": "Approve", "by": ME}))
    store.create_project("p4", "ACME", "Gamma", "", [])
    store.move_issue("t1", "p4")
    _, seen = seen_by(store, ME)
    assert seen.reading is not None
    assert "more features are open than the team's limit of 1: Beta" in seen.reading.notes
    assert [h for f in flushed(store, ME) for h in f.heals] == []


def approved(by: str, content: str) -> Record:
    return Record(features.APPROVAL, PROJECT, content, "person:sess", {"answer": "Approve", "by": by})


def loaded(store: Store) -> features.Feature:
    project = store.project(PROJECT)
    assert project is not None
    return features.load(store, project)


def versions(client: FakeGraphQL) -> list[int]:
    return [e["version"] for sent in creates(client) for e in json.loads(sent["metadata"]["records"])]


def test_a_fresh_approval_at_a_lower_version_is_never_overwritten_by_a_heal(tmp_path: Path):
    fake = two_stories()
    first, _ = opened(tmp_path, fake, "a")
    for content in ("fv1", "fv2"):
        first.put_record(STORY, approved(A, content))
    fake.move_issue(STORY, None)
    second, joiner = opened(tmp_path, fake.operator(B, "Bea"), "b")
    assert loaded(second).approval is None
    second.put_record("s2", approved(B, str(loaded(second).version)))
    assert versions(joiner) == [1]
    feature = loaded(first)
    assert strays.heals(first, feature, A) == [] and strays.found(first, feature) == []
    for store in (first, second):
        feature = loaded(store)
        assert features.phase(feature) is Phase.BUILDING and not feature.reapproval_due
        assert feature.approval is not None and feature.approval.data["by"] == B


def test_a_stray_newer_than_the_feature_record_still_heals(tmp_path: Path):
    fake = two_stories()
    second, _ = opened(tmp_path, fake.operator(B, "Bea"), "b")
    second.put_record("s2", approved(B, "fv1"))
    first, client = opened(tmp_path, fake, "a")
    loaded(first)
    first.put_record(STORY, approved(A, "fv2"))
    fake.move_issue(STORY, None)
    feature = loaded(first)
    assert feature.approval is not None and feature.approval.data["by"] == B
    [heal] = strays.heals(first, feature, A)
    assert (heal.left, heal.anchor, heal.record.version) == (STORY, "s2", "fv2")
    assert strays.heal(first, heal) == LEFT and versions(client)[-1] == 3
    feature = loaded(first)
    assert feature.approval is not None and feature.approval.data["by"] == A
    assert strays.heals(first, feature, A) == []


def test_a_landed_heal_with_an_older_queued_row_does_not_say_queued(tmp_path: Path):
    fake = two_stories()
    fake.create_issue("s3", "ACME", "Elsewhere", "Outcome.", None, [])
    store, client = opened(tmp_path, fake)
    client.fail = [down()]
    store.put_record("s3", approved(A, "fv1"))
    store.put_record(STORY, approved(A, "fv2"))
    fake.move_issue(STORY, None)
    [heal] = strays.heals(store, loaded(store), A)
    assert strays.heal(store, heal) == LEFT
    assert store.project_queued(PROJECT) == {(features.APPROVAL, PROJECT): 1}
