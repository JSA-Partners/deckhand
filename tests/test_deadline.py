from __future__ import annotations

from datetime import UTC, datetime

from deckhand import crew, deadline, decisions, features, queue, settings
from deckhand.questions import as_tool_input
from deckhand.records import Record
from deckhand.store.fake import FakeStore
from tests.test_feature_approval import P1
from tests.test_queue import ME, alpha

SETTINGS = settings.issue_id("ACME")
OVER = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
EARLY = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
CREW, STRANGER = "user-2", "user-3"


def owned() -> FakeStore:
    store = alpha()
    store.set_project_lead(P1, ME)
    store.put_record("s1", Record(crew.JOIN, f"{P1}:{CREW}", "v", "person:s", {"answer": crew.YES}))
    return store


def feature(store: FakeStore) -> features.Feature:
    return features.of_project(store, "ACME", P1)


def test_the_deadline_raises_one_item_for_each_crew_member():
    store = owned()
    item = queue.Item(
        deadline.KIND,
        3,
        "Alpha",
        "Alpha",
        "2026-11-23T00:00:00Z",
        0,
        ["Alpha passed its 7-day budget with 2 stories open", "cut them or reshape the rest as a new feature"],
        [f"decide context cut {P1}"],
    )
    for me in (ME, CREW):
        assert deadline.items(store, "ACME", feature(store), me, OVER) == [item]
    assert deadline.items(store, "ACME", feature(store), STRANGER, OVER) == []
    assert deadline.items(store, "ACME", feature(store), ME, EARLY) == []
    store.set_issue_state("s1", "Done")
    [one] = deadline.items(store, "ACME", feature(store), ME, OVER)
    assert one.lines[0] == "Alpha passed its 7-day budget with 1 story open"


def test_an_answered_deadline_raises_no_item():
    store = owned()
    store.put_record(SETTINGS, Record(deadline.KIND, P1, "v", "person:s", {"answer": deadline.CUT}))
    assert deadline.items(store, "ACME", feature(store), ME, OVER) == []


def test_before_the_deadline_the_dialog_offers_keep_building():
    store = owned()
    for now, options in ((EARLY, deadline.OPTIONS_EARLY), (OVER, deadline.OPTIONS_DUE)):
        pin = deadline.pin(store, "ACME", feature(store), now)
        assert (pin.subject, pin.stories, pin.label) == (P1, [SETTINGS], "Alpha")
        asked = as_tool_input(decisions.make_question(deadline.KIND, pin))["questions"][0]
        assert [o["label"] for o in asked["options"]] == options
        described = dict(zip(deadline.OPTIONS_EARLY, deadline.DESCRIPTIONS, strict=True))
        assert [o["description"] for o in asked["options"]] == [described[o] for o in options]
        assert asked["question"].startswith("Cut or reshape the open stories of Alpha? [")
