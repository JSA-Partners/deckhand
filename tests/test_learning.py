from __future__ import annotations

import pytest

from deckhand import features, learning, review
from deckhand.cuts import KIND as CUT
from deckhand.cuts import RESHAPED
from deckhand.features import Feature
from deckhand.records import Record
from tests.test_cuts import SETTINGS, building

ALPHA = "project-alpha"


def mark(finding: str, lens: str, plannable: bool, at: str = "2026-11-30T09:00:00.000Z") -> Record:
    data = {"plannable": plannable, "lens": lens, "severity": "P2", "path": "a.py", "line": 1, "summary": "x"}
    return Record(learning.PLANNABLE, finding, "v1", "person:s", data | {"by": "viewer-1"}, at)


def found(missed_by: str, at: str = "2026-11-30T09:00:00.000Z") -> Record:
    return Record("discovered", "k", "1", "map", {"missed_by": missed_by}, at)


def feature_of(records: dict[str, list[Record]]) -> Feature:
    stories = [{"id": id, "state": "Todo"} for id in records]
    return Feature({"id": ALPHA, "name": "Alpha"}, stories, records)


def cut_record(story: str, missed: str, lenses: list[str], cause: str = "reshaped", **why: str) -> Record:
    data = {"cause": cause, "missed_by": "", "for": "", "into": "", "plannable": lenses, "missed": missed} | why
    return Record(CUT, f"{ALPHA}:{story}", "n1", "person:cut", data)


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("Accept, plannable", (review.ACCEPT, True)),
        ("Accept, not plannable", (review.ACCEPT, False)),
        ("Decline, plannable", (review.DECLINE, True)),
        ("Decline, not plannable", (review.DECLINE, False)),
    ],
)
def test_base_gives_the_answer_and_the_mark(label: str, expected: tuple[str, bool]):
    assert learning.base(label) == expected


def test_classes_count_plannable_findings_and_discovered_stories():
    held = {
        "s1": [mark("f1", "correctness", True), mark("f2", "security", False), found("plan")],
        "s2": [mark("f3", "correctness", True), found("plan"), found("review")],
    }
    assert learning.classes(feature_of(held), []) == {"lens:correctness": 2, "missed:plan": 2, "missed:review": 1}


def test_a_reshaped_storys_old_misses_count_for_the_old_feature_only():
    old = "2026-11-30T09:00:00.000Z"
    new = "2026-12-01T09:00:00.000Z"
    reshaped = Record(RESHAPED, "project-beta", "n1", "person:cut", {"from": ALPHA}, new)
    story = [mark("f1", "correctness", True, old), found("plan", old), reshaped, mark("f2", "security", True, new)]
    assert learning.classes(feature_of({"s1": story}), []) == {"lens:security": 1}
    cut = [cut_record("s1", "plan", ["correctness"])]
    assert learning.classes(feature_of({}), cut) == {"missed:plan": 1, "lens:correctness": 1}
    assert learning.lenses(story) == ["correctness", "security"]


def test_a_discovery_cut_counts_the_cut_storys_own_miss_not_the_new_ones():
    cut = [cut_record("s1", "", [], "discovered", missed_by="example", **{"for": "refunds"})]
    assert learning.classes(feature_of({}), cut) == {}
    cut = [cut_record("s1", "plan", [], "discovered", missed_by="example", **{"for": "refunds"})]
    assert learning.classes(feature_of({}), cut) == {"missed:plan": 1}


def test_a_second_operator_sees_the_plannable_mark():
    store = building()
    story = store.issue("s2")
    store.put_record(story["id"], mark("f1", "correctness", True))
    other = store.operator("viewer-2", "Bea")
    held = features.of_project(other, "ACME", features.open_feature(other, "ACME").project["id"])
    assert learning.classes(held, []) == {"lens:correctness": 1}


def test_queue_times_read_the_stories_and_the_settings_issue():
    store = building()
    kept = {
        "project": features.open_feature(store, "ACME").project["id"],
        "kind": "finding",
        "subject": "f1",
        "shown": "a",
        "answered": "b",
        "answer": "Decline",
        "recorded": True,
    }
    store.put_record("s2", Record(learning.QUEUE_TIME, "n1", "v", "person:s", kept | {"by": "viewer-1"}))
    budget = kept | {"kind": "budget", "project": features.open_feature(store, "ACME").project["id"]}
    store.put_record(SETTINGS, Record(learning.QUEUE_TIME, "n2", "v", "person:s", budget | {"by": "viewer-1"}))
    feature = features.open_feature(store, "ACME")
    assert [r.subject for r in learning.queue_times(store, "ACME", feature)] == ["n1", "n2"]
