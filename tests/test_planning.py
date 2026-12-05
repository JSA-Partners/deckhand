from __future__ import annotations

from collections.abc import Callable

import pytest

from deckhand import features, planning, versions
from deckhand.ops import create_id
from deckhand.step import Refusal
from deckhand.store.cached import CachedStore
from deckhand.store.fake import FakeStore
from tests.conftest import CountingStore
from tests.test_clock import started

P1 = create_id("ACME:Alpha", "feature")


def open_feature(store: FakeStore) -> features.Feature:
    store.create_project(P1, "ACME", "Alpha", "", [features.FEATURE_LABEL])
    store.set_project_dates(P1, "2026-11-16", "2026-11-23")
    started(store, "2026-11-16T00:00:00Z", P1)
    found = features.open_feature(store, "ACME")
    assert found is not None
    return found


def test_section_records_who_wrote_it():
    store = FakeStore()
    feature = open_feature(store)
    planning.save_section(store, feature, "Frame", "The problem.", drafted=False)
    planning.save_section(store, feature, "Shape", "The shape.", drafted=True)
    assert planning.section(store, feature, "Frame") == "The problem."
    assert planning.provenance(store, feature, "Frame") == "Written by the person."
    assert planning.provenance(store, feature, "Shape") == planning.DRAFTED
    assert planning.section(store, feature, "Facts") is None
    assert planning.provenance(store, feature, "Facts") is None


def test_saving_a_section_twice_writes_once():
    store = FakeStore()
    feature = open_feature(store)
    planning.save_section(store, feature, "Frame", "Text.", drafted=False)
    store.writes.clear()
    planning.save_section(store, feature, "Frame", "Text.", drafted=False)
    assert store.writes == []


def test_unknown_section_is_refused():
    store = FakeStore()
    feature = open_feature(store)
    store.writes.clear()
    with pytest.raises(Refusal, match="Nonsense"):
        planning.save_section(store, feature, "Nonsense", "x", drafted=False)
    with pytest.raises(Refusal, match="empty"):
        planning.save_section(store, feature, "Frame", "  \n", drafted=False)
    assert store.writes == []


def test_next_section_follows_order():
    store = FakeStore()
    feature = open_feature(store)
    assert planning.next_section(store, feature) == "Frame"
    planning.save_section(store, feature, "Shape", "s", drafted=False)
    assert planning.next_section(store, feature) == "Frame"
    planning.save_section(store, feature, "Frame", "f", drafted=False)
    assert planning.next_section(store, feature) == "Examples"
    for name in planning.SECTIONS:
        planning.save_section(store, feature, name, "x", drafted=False)
    assert planning.next_section(store, feature) == "story map"
    store.create_issue("i1", "ACME", "t", "", P1, [])
    refreshed = features.open_feature(store, "ACME")
    assert refreshed is not None
    assert planning.next_section(store, refreshed) is None


def test_all_seven_sections_cost_one_document_read(counting_store: Callable[[FakeStore], CountingStore]):
    fake = FakeStore()
    feature = open_feature(fake)
    for name in planning.SECTIONS:
        planning.save_section(fake, feature, name, f"{name} text.", drafted=False)
    counting = counting_store(fake)
    versions.feature_version(CachedStore(counting), feature)
    assert counting.calls == {"project_documents": 1}


def test_a_missing_section_is_still_none():
    store = FakeStore()
    feature = open_feature(store)
    planning.save_section(store, feature, "Frame", "Text.", drafted=False)
    assert planning.section(store, feature, "Shape") is None


def test_a_saved_section_reads_back_through_the_cache_in_the_same_command():
    fake = FakeStore()
    feature = open_feature(fake)
    store = CachedStore(fake)
    assert planning.section(store, feature, "Frame") is None
    planning.save_section(store, feature, "Frame", "First.", drafted=False)
    assert planning.section(store, feature, "Frame") == "First."
    planning.save_section(store, feature, "Frame", "Second.", drafted=True)
    assert planning.section(store, feature, "Frame") == "Second."
    assert planning.provenance(store, feature, "Frame") == planning.DRAFTED


def body(store: FakeStore, name: str) -> str:
    found = store.document(create_id(P1, "section:" + name))
    assert found is not None
    return found["body"]


def test_a_drafted_section_reads_as_not_yet_approved():
    store = FakeStore()
    feature = open_feature(store)
    planning.save_section(store, feature, "Shape", "The shape.", drafted=True)
    assert body(store, "Shape") == "Drafted by an agent; the person has not approved it yet.\n\nThe shape."
    assert planning.section(store, feature, "Shape") == "The shape."


def test_provenance_is_not_part_of_the_version():
    store = FakeStore()
    feature = open_feature(store)
    for name in planning.SECTIONS:
        planning.save_section(store, feature, name, f"The {name}.", drafted=name != "Frame")
    version = versions.feature_version(store, feature)
    approved = planning.digests(store, feature)
    store.writes.clear()
    planning.mark_project(store, P1, "Ada", approved)
    assert len(store.writes) == len(planning.SECTIONS) - 1
    assert planning.provenance(store, feature, "Shape") == "Drafted by an agent; approved by Ada with the feature."
    assert planning.provenance(store, feature, "Frame") == planning.WRITTEN
    assert versions.feature_version(store, feature) == version
    store.writes.clear()
    planning.mark_project(store, P1, "Bea", approved)
    assert store.writes == []
    store.put_document(create_id(P1, "section:Facts"), P1, "Facts", f"{planning.LEGACY}\n\nThe Facts.", True)
    assert planning.provenance(store, feature, "Facts") == planning.LEGACY
    assert versions.feature_version(store, feature) == version


def test_a_section_redrafted_after_the_approval_stays_drafted():
    store = FakeStore()
    feature = open_feature(store)
    planning.save_section(store, feature, "Frame", "The frame.", drafted=True)
    planning.save_section(store, feature, "Shape", "The shape.", drafted=True)
    approved = planning.digests(store, feature)
    planning.save_section(store, feature, "Shape", "The shape, redrafted.", drafted=True)
    planning.save_section(store, feature, "Pre-mortem", "The pre-mortem.", drafted=True)
    planning.mark_project(store, P1, "Ada", approved)
    assert planning.provenance(store, feature, "Frame") == planning.APPROVED.format(name="Ada")
    assert planning.provenance(store, feature, "Shape") == planning.DRAFTED
    assert planning.provenance(store, feature, "Pre-mortem") == planning.DRAFTED
