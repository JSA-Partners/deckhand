from __future__ import annotations

from pathlib import Path

import pytest

from deckhand import features, ops, spikes
from deckhand.features import FEATURE_LABEL
from deckhand.records import content_hash
from deckhand.step import Refusal
from deckhand.store.fake import FakeStore
from tests.test_clock import started

PROJECT = ops.create_id("ACME:Alpha", "feature")


def alpha() -> tuple[FakeStore, features.Feature]:
    store = FakeStore()
    store.create_project(PROJECT, "ACME", "Alpha", "", [FEATURE_LABEL])
    store.set_project_dates(PROJECT, "2026-11-16", "2026-11-23")
    started(store, "2026-11-16T00:00:00Z", PROJECT)
    return store, features.load(store, store.project(PROJECT))


def test_key_and_answer_id():
    key = spikes.key(PROJECT, "Does the queue keep order?")
    assert key == content_hash(f"{PROJECT}\0Does the queue keep order?")[:12]
    assert spikes.key("other", "Does the queue keep order?") != key
    assert spikes.answer_id(PROJECT, key) == ops.create_id(PROJECT, "spike:" + key)


def test_answered_counts_only_documents_whose_id_matches_their_title():
    store, feature = alpha()
    key = spikes.key(PROJECT, "Does the queue keep order?")
    store.put_document(spikes.answer_id(PROJECT, key), PROJECT, "Spike: Does the queue keep order?", "Yes.")
    store.put_document(ops.create_id(PROJECT, "section:Frame"), PROJECT, "Frame", "x")
    store.put_document("loose", PROJECT, "Spike: Is it fast?", "x")
    assert [d["title"] for d in spikes.answered(store, feature)] == ["Spike: Does the queue keep order?"]
    store.put_document(spikes.answer_id(PROJECT, key), PROJECT, "Spike: Does the queue keep order, renamed?", "Yes.")
    assert spikes.answered(store, feature) == []


def test_keys_are_the_questions_asked_in_this_project(tmp_path: Path):
    here = spikes.key(PROJECT, "Does the queue keep order?")
    there = spikes.key("other", "Is it fast?")
    for key, question in ((here, "Does the queue keep order?"), (there, "Is it fast?")):
        path = spikes.question_path(tmp_path, key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(question)
    assert spikes.question_path(tmp_path, here) == tmp_path / "spikes" / f"{here}.md"
    assert spikes.keys(tmp_path, PROJECT) == {here}
    assert spikes.keys(tmp_path / "none", PROJECT) == set()


def test_a_spike_question_over_200_characters_names_its_length():
    with pytest.raises(Refusal) as refusal:
        spikes.question_of("x" * 216 + "?")
    assert str(refusal.value) == "the spike question is 217 characters; at most 200"


def test_a_spike_question_with_surrounding_spaces_is_stripped():
    assert spikes.question_of("  Does CORS allow it?  \n") == "Does CORS allow it?"


@pytest.mark.parametrize(
    ("text", "rule"),
    [
        ("one\ntwo", "the spike question is more than one line"),
        ("q\n\nmore", "the spike question is more than one line"),
        ("a\tb", "the spike question holds a tab or other unprintable character"),
        ("a\rb", "the spike question holds a tab or other unprintable character"),
        ("", "the spike question is empty"),
        (" \n", "the spike question is empty"),
    ],
)
def test_a_spike_question_is_refused_by_one_rule(text: str, rule: str):
    with pytest.raises(Refusal) as refusal:
        spikes.question_of(text)
    assert str(refusal.value) == rule


def test_a_spike_without_a_name_reads_unnamed(tmp_path: Path):
    key = spikes.key(PROJECT, "Does the queue keep order?")
    assert spikes.name(tmp_path, key) == "unnamed"
    spikes.save_name(tmp_path, key, "Queue order")
    assert spikes.name(tmp_path, key) == "Queue order"
    assert spikes.keys(tmp_path, PROJECT) == set()


def test_a_spike_name_is_one_line_of_at_most_24_characters():
    assert spikes.name_of("  Queue order ") == "Queue order"
    with pytest.raises(Refusal) as refusal:
        spikes.name_of("x" * 25)
    assert str(refusal.value) == "the spike name is 25 characters; at most 24"
    for bad in ("", "a\nb"):
        with pytest.raises(Refusal, match="^the spike name is "):
            spikes.name_of(bad)
