from __future__ import annotations

from dataclasses import replace

import pytest

from deckhand import chores, features, implplan, mirror, ops, planning, signoff, spikes, versions
from deckhand.actions import Attach, PutDocument
from deckhand.records import Record
from deckhand.store.fake import DOCUMENT_URL, FakeStore
from tests.test_feature_approval import P1, decided, load, reapprove
from tests.test_step_hand import ME, building

CONTRACT = f"{DOCUMENT_URL}{ops.create_id(P1, 'section:Contract')}"
COMMIT = "https://github.com/acme/widgets/commit/c2"


def named(store: FakeStore, name: str = "Ada") -> FakeStore:
    [held] = [r for r in store.records("s1") if r.kind == features.APPROVAL]
    store.put_record("s1", replace(held, data=held.data | {"name": name}))
    return store


def signed(store: FakeStore, answer: str = signoff.SIGN) -> Record:
    store.assign("s1", ME)
    data = {"answer": answer, "by": ME, "name": "Ada", "repo": "acme/widgets", "nonce": "n1"}
    store.put_record("s1", Record(signoff.KIND, "s1", "c2:digest", "person:sess", data))
    [held] = [r for r in store.records("s1") if r.kind == signoff.KIND]
    return held


def attachments(store: FakeStore) -> list[Attach]:
    return [a for a in mirror.wanted(load(store), CONTRACT, ME) if isinstance(a, Attach)]


def test_an_approval_wants_one_attachment_per_live_story_at_the_contract_url():
    store = named(building())
    found = attachments(store)
    assert [(a.name, a.key, a.issue, a.url) for a in found] == [
        ("mirror:s1", f"mirror:s1:{CONTRACT}", "s1", CONTRACT),
        ("mirror:s2", f"mirror:s2:{CONTRACT}", "s2", CONTRACT),
    ]
    [held] = [r for r in store.records("s1") if r.kind == features.APPROVAL]
    assert (found[0].title, found[0].subtitle) == ("Plan approved by Ada", "{approvedAt__since}")
    assert dict(found[0].metadata) == {"version": held.version, "approvedBy": "Ada", "approvedAt": held.at}


def test_an_approval_without_a_name_wants_nothing():
    assert attachments(building()) == []


def test_an_approval_waits_for_a_link_that_read_the_contract():
    assert mirror.wanted(load(named(building())), "", ME) == []


def test_a_second_approval_rewrites_the_same_url():
    store = named(building())
    [before, _] = attachments(store)
    planning.save_section(store, load(store), "Contract", "POST /orders, then GET /orders.", False)
    reapprove(store)
    named(store)
    [after, _] = attachments(store)
    assert after.key == before.key
    assert dict(after.metadata)["version"] != dict(before.metadata)["version"]
    assert after.digest != before.digest


def test_sign_off_wants_the_commit_url_and_not_yet_wants_none():
    store = building()
    held = signed(store)
    [found] = attachments(store)
    assert (found.name, found.key, found.issue, found.url) == ("mirror:s1", f"mirror:s1:{COMMIT}", "s1", COMMIT)
    assert (found.title, found.subtitle) == ("Signed off by Ada", "{signedAt__since}")
    assert dict(found.metadata) == {"sha": "c2", "signedBy": "Ada", "signedAt": held.at}
    signed(store, signoff.NOT_YET)
    assert attachments(store) == []


def test_a_void_resends_every_key_with_void():
    store = building()
    held = signed(store)
    [before] = attachments(store)
    store.put_record("s1", signoff.void_record("s1", held, "the branch moved past the signed head", signoff.HEAD_MOVED))
    [void] = [r for r in store.records("s1") if r.kind == signoff.VOID]
    [found] = attachments(store)
    assert (found.key, found.url) == (before.key, COMMIT)
    assert (found.title, found.subtitle) == ("Sign-off by Ada voided", "the branch moved past the signed head")
    assert dict(found.metadata) == {"sha": "c2", "signedBy": "Ada", "signedAt": held.at, "void": void.at}
    assert found.digest != before.digest


def test_written_mirrors_are_not_due_again():
    store = named(building())
    signed(store)
    feature = load(store)
    wanted = mirror.wanted(feature, CONTRACT, ME)
    assert len(wanted) == 3
    assert mirror.due(feature, CONTRACT, {}, ME) == wanted
    assert mirror.due(feature, CONTRACT, {a.key: a.digest for a in wanted}, ME) == []


def mapped_stub(store: FakeStore, story: str, decisions: list[dict], after: list[str]) -> None:
    data = {"unknowns": [], "new_here": [], "decisions": decisions, "after_merge": after}
    store.put_record(story, Record("stub", story, "1", versions.MAP_AUTHOR, data))


def test_the_story_map_body_lists_tier_answers_and_chores():
    store = building()
    mapped_stub(store, "s1", [{"item": "Greeting wording", "draft": "Yes"}], ["Run the backfill"])
    mapped_stub(store, "s2", [], [])
    decided(store, "decision-item", "Greeting wording", "'Bonjour'", ["s1"])
    plan = {"after_merge": ["Run the backfill", "Rotate the key"]}
    store.put_record("s1", Record(implplan.PURPOSE, "s1", "p1", "agent:hand", plan))
    store.put_record("s1", chores.after_record(chores.AFTER_DONE, "s1", 1, "Run the backfill", {"note": "ran"}))
    feature = load(store)
    [document] = [a for a in mirror.wanted(feature, CONTRACT, ME) if isinstance(a, PutDocument)]
    assert (document.name, document.key) == (f"mirror:{P1}", f"mirror:{P1}:story-map")
    assert (document.id, document.parent, document.title) == (ops.create_id(P1, "story-map"), P1, "Story map")
    assert document.body == (
        "## ACME-1 Orders\n\n"
        "Tier: None of these\n\n"
        "- Greeting wording: 'Bonjour'\n"
        "- After merge: Run the backfill (done by the hand)\n"
        "- After merge: Rotate the key (open)\n\n"
        "## ACME-2 Receipts\n\n"
        "Tier: None of these\n"
    )
    before = (feature.version, spikes.answered(store, feature), planning.next_section(store, feature))
    store.put_document(document.id, document.parent, document.title, document.body)
    after = load(store)
    assert (after.version, spikes.answered(store, after), planning.next_section(store, after)) == before


def test_no_story_map_is_wanted_without_local_map_records():
    store = building()
    mapped_stub(store, "s1", [], [])
    assert not [a for a in mirror.wanted(load(store), CONTRACT, ME) if isinstance(a, PutDocument)]
    for story in ("s1", "s2"):
        store.set_issue_state(story, "Done")
    released = features.current(store, "ACME")
    assert released is not None and features.phase(released) is features.Phase.RELEASED
    assert mirror.wanted(replace(released, records={}), CONTRACT, ME) == []


def test_before_a_plan_the_story_map_lists_the_maps_after_merge_items_as_open():
    store = building()
    mapped_stub(store, "s1", [], ["Run the backfill"])
    mapped_stub(store, "s2", [], [])
    [document] = [a for a in mirror.wanted(load(store), CONTRACT, ME) if isinstance(a, PutDocument)]
    assert "- After merge: Run the backfill (open)\n" in document.body


def test_a_void_still_written_after_a_re_sign_at_a_new_head():
    store = building()
    held = signed(store)
    store.put_record("s1", signoff.void_record("s1", held, "the branch moved past the signed head", signoff.HEAD_MOVED))
    data = held.data | {"nonce": "n2"}
    store.put_record("s1", Record(signoff.KIND, "s1", "c3:digest", "person:sess", data))
    found = {a.url: a.title for a in attachments(store)}
    assert found == {COMMIT: "Sign-off by Ada voided", COMMIT.replace("c2", "c3"): "Signed off by Ada"}


def test_a_re_sign_at_the_voided_head_shows_signed():
    store = building()
    held = signed(store)
    store.put_record("s1", signoff.void_record("s1", held, "checks failed: lint", signoff.CHECKS_FAILED))
    store.put_record("s1", Record(signoff.KIND, "s1", "c2:digest2", "person:sess", held.data | {"nonce": "n2"}))
    assert [(a.url, a.title) for a in attachments(store)] == [(COMMIT, "Signed off by Ada")]


def led_by(store: FakeStore, user: str) -> FakeStore:
    store.set_project_lead(P1, user)
    return store


def test_the_approval_mirror_comes_from_the_shared_approval():
    store = named(building())
    [held] = [r for r in store.records("s1") if r.kind == features.APPROVAL]
    feature = load(store)
    assert feature.approval == held
    assert [(a.issue, a.title) for a in attachments(store)] == [
        ("s1", "Plan approved by Ada"),
        ("s2", "Plan approved by Ada"),
    ]


def test_only_the_owners_engine_mirrors_the_approval_and_the_story_map():
    store = led_by(named(building()), "viewer-2")
    feature = load(store)
    assert mirror.wanted(feature, CONTRACT, ME) == []
    assert mirror.wanted(feature, CONTRACT, "viewer-3") == []
    owned = mirror.wanted(feature, CONTRACT, "viewer-2")
    assert len([a for a in owned if isinstance(a, Attach)]) == 2
    assert mirror.due(feature, CONTRACT, {}, ME) == []
    assert mirror.needs_contract(feature, ME, lambda id: []) is False
    assert mirror.needs_contract(feature, "viewer-2", lambda id: []) is True


def test_a_feature_whose_stories_carry_the_approval_needs_no_contract():
    store = named(building())
    feature = load(store)
    assert feature.approval is not None
    held = {"version": feature.approval.version, "approvedBy": "Ada"}
    store.attach("s1", CONTRACT, "Plan approved by Ada", "", held)
    assert mirror.needs_contract(feature, ME, store.attachments_of) is True
    store.attach("s2", CONTRACT, "Plan approved by Ada", "", held)
    assert mirror.needs_contract(feature, ME, store.attachments_of) is False
    renamed = load(named(store, "Bea"))
    assert mirror.needs_contract(renamed, ME, store.attachments_of) is True


def test_a_feature_with_no_owner_is_mirrored_by_every_operator():
    feature = load(named(building()))
    assert features.owner(feature) == (None, None)
    assert mirror.needs_contract(feature, "anyone", lambda id: []) is True
    assert len(mirror.wanted(feature, CONTRACT, "anyone")) == 2


def test_only_the_assignees_engine_mirrors_a_sign_off():
    store = building()
    held = signed(store)
    store.assign("s1", "viewer-2")
    store.put_record("s1", replace(held, data=held.data | {"by": "viewer-2"}))
    feature = load(store)
    assert [a for a in mirror.wanted(feature, "", ME) if isinstance(a, Attach)] == []
    [found] = [a for a in mirror.wanted(feature, "", "viewer-2") if isinstance(a, Attach)]
    assert found.url == COMMIT


def test_only_the_owners_engine_marks_the_sections_once_per_current_approval():
    store = led_by(named(building()), ME)
    feature = load(store)
    [mark] = mirror.marks(feature, {}, ME)
    assert (mark.name, mark.key, mark.project, mark.approver) == (f"mirror:{P1}", f"mirror:{P1}:approved", P1, "Ada")
    assert mirror.marks(feature, {mark.key: mark.digest}, ME) == []
    assert mirror.marks(feature, {}, "viewer-3") == []
    planning.save_section(store, feature, "Contract", "POST /orders, then GET /orders.", False)
    assert load(store).reapproval_due and mirror.marks(load(store), {}, ME) == []


def _status(store: FakeStore, mirrored: dict[str, str] | None = None, me: str = ME) -> list:
    return mirror.statuses([load(store), load(store)], mirrored or {}, me)


@pytest.mark.statuses
def test_the_owner_wants_an_approved_feature_planned_once():
    store = led_by(building(), ME)
    [found] = _status(store)
    assert (found.name, found.key, found.digest, found.project, found.kind) == (
        f"mirror:{P1}",
        f"mirror:{P1}:status",
        "planned",
        P1,
        "planned",
    )
    assert _status(store, {found.key: "planned"}) == []
    assert _status(store, me="viewer-3") == []


@pytest.mark.statuses
def test_a_status_set_at_or_past_the_wanted_one_wants_nothing():
    store = led_by(building(), ME)
    store.set_project_status(P1, "started")
    assert _status(store) == []


@pytest.mark.statuses
def test_a_status_written_once_is_not_written_again_after_the_person_moves_it_back():
    store = led_by(building(), ME)
    store.set_project_status(P1, "backlog")
    assert _status(store, {f"mirror:{P1}:status": "planned"}) == []
