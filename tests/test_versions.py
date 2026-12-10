from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from deckhand import features, models, ops, versions
from deckhand.features import FEATURE_LABEL
from deckhand.ops import create_id
from deckhand.records import Record, content_hash
from deckhand.step import Refusal
from deckhand.steps import stories
from deckhand.store.fake import FakeStore
from tests.test_clock import started
from tests.test_models import PASS, TOOLS, model

P1 = create_id("ACME:Alpha", "feature")


def setup() -> FakeStore:
    store = FakeStore()
    store.create_project(P1, "ACME", "Alpha", "", [FEATURE_LABEL])
    store.set_project_dates(P1, "2026-11-16", "2026-11-23")
    started(store, "2026-11-16T00:00:00Z", P1)
    store.create_issue("s1", "ACME", "Orders", "Outcome: an order is placed.", P1, [])
    return store


def load(store: FakeStore) -> features.Feature:
    found = features.open_feature(store, "ACME")
    assert found is not None
    return found


def record(store: FakeStore, kind: str, answer: str, **data: object) -> None:
    version = versions.version_for(store, load(store), kind, "s1")
    ops.ensure_record(store, "s1", Record(kind, "s1", version, "person:s", {"answer": answer, **data}))


def tiered(store: FakeStore, fact: str, chart: str = "") -> None:
    for found in stories.map_records("s1", {"tier": fact, "state_chart": chart}):
        ops.ensure_record(store, "s1", found)


def test_a_lean_answer_survives_a_draft_take_that_rewrites_the_description():
    store = setup()
    tiered(store, "none")
    record(store, "lean", "Prove it in Lean")
    lean = next(r for r in store.records("s1") if r.kind == "lean")
    store.set_issue_text("s1", "Orders", "Outcome: an order is placed and refunded.")
    assert versions.current(store, load(store), lean)
    assert versions.lean(store.records("s1"), "s1") is True


def lean_record(records: list[Record], answer: str, author: str = "person:s", version: str | None = None) -> Record:
    at = versions.lean_version(records, "s1") if version is None else version
    return Record("lean", "s1", at, author, {"answer": answer})


def test_only_a_current_persons_lean_answer_counts():
    tier = stories.map_records("s1", {"tier": "data_rule", "algorithm": True})
    old = stories.map_records("s1", {"tier": "none", "algorithm": True})[0].version
    assert versions.lean(tier, "s1") is None
    assert versions.lean([*tier, lean_record(tier, "Prove it in Lean", "agent:story")], "s1") is None
    assert versions.lean([*tier, lean_record(tier, "Prove it in Lean", version=old)], "s1") is None
    assert versions.lean([*tier, lean_record(tier, "Not needed")], "s1") is False
    assert versions.lean([*tier, lean_record(tier, "Prove it in Lean")], "s1") is True
    assert versions.lean([*tier, lean_record(tier, "Maybe later")], "s1") is None


def test_a_later_agent_lean_record_leaves_the_persons_answer_standing():
    tier = stories.map_records("s1", {"tier": "data_rule", "algorithm": True})
    person = lean_record(tier, "Not needed")
    assert versions.lean([*tier, person, lean_record(tier, "Prove it in Lean", "agent:story")], "s1") is False
    stale = lean_record(tier, "Prove it in Lean", version="old")
    assert versions.lean([*tier, person, stale], "s1") is False


def test_the_lean_version_is_the_mapped_tier_version():
    tier = stories.map_records("s1", {"tier": "data_rule", "algorithm": True})
    assert versions.lean_version(tier, "s1") == content_hash("data_rule\0algorithm")
    assert versions.lean_version([], "s1") == ""


def test_algorithm_is_read_from_the_mapped_tier():
    assert versions.algorithm(stories.map_records("s1", {"tier": "none", "algorithm": True}), "s1")
    assert not versions.algorithm(stories.map_records("s1", {"tier": "none"}), "s1")
    assert not versions.algorithm(stories.map_records("s1", {"tier": "none", "algorithm": False}), "s1")
    agent = Record("tier", "s1", "v", "person:s", {"level": 0, "fact": "none", "algorithm": True})
    assert not versions.algorithm([agent], "s1")


def test_a_story_without_algorithm_keeps_its_version():
    store = setup()
    tiered(store, "data_rule")
    tier = versions.held(store.records("s1"), "tier", "s1")
    assert tier is not None
    assert tier.version == "7cb8edaa0ecc535983a60e5336c3f94d699c9dea6b2b7cf5b335782e7d167ca3"
    assert tier.data == {"level": 1, "fact": "data_rule"}
    assert versions.feature_version(store, load(store)) == (
        "ce272af2886036e95a9eed91313770a7837814021bc906000e2ef3d0a329b203"
    )
    assert stories.map_records("s1", {"tier": "data_rule", "algorithm": False}) == stories.map_records(
        "s1", {"tier": "data_rule"}
    )


def test_marking_a_story_algorithm_moves_its_tier_version():
    store = setup()
    tiered(store, "data_rule")
    before = versions.feature_version(store, load(store))
    for found in stories.map_records("s1", {"tier": "data_rule", "algorithm": True}):
        ops.ensure_record(store, "s1", found)
    tier = versions.held(store.records("s1"), "tier", "s1")
    assert tier is not None and tier.data == {"level": 1, "fact": "data_rule", "algorithm": True}
    assert versions.feature_version(store, load(store)) != before


def test_a_new_tier_in_the_map_voids_the_lean_decision():
    store = setup()
    tiered(store, "none")
    record(store, "lean", "Prove it in Lean")
    tiered(store, "data_rule")
    lean = next(r for r in store.records("s1") if r.kind == "lean")
    assert not versions.current(store, load(store), lean)


def test_no_version_is_defined_for_a_removed_kind():
    store = setup()
    with pytest.raises(Refusal, match="no version is defined for the decision kind 'contract'"):
        versions.version_for(store, load(store), "contract", P1)


def test_decision_item_version_covers_its_draft():
    text = "Keep orders in one table"
    assert versions.item_version(text, "Yes") == content_hash(text + "\0Yes")
    assert versions.item_version(text, "Yes") != versions.item_version(text, "No")
    assert versions.item_subject(text) == content_hash(text)[:12]


def test_an_item_is_decided_by_its_version_or_by_an_answer_that_is_the_current_draft():
    item, own = "Support line wording", "Ask the owner for help."
    version = versions.item_version(item, "Open an issue.")
    answered = Record("decision-item", versions.item_subject(item), version, "person:s", {"answer": own})
    stub = Record("stub", "k", "1", versions.MAP_AUTHOR, {"decisions": [{"item": item, "draft": own}]})
    assert versions.settles(answered, item, "Open an issue.")
    assert versions.settles(answered, item, own)
    assert not versions.settles(answered, item, "Mail the owner.")
    assert versions.answer([stub, answered], item, own) == own
    assert versions.answer([stub, answered], item, "Mail the owner.") is None


def test_expected_drafts_read_the_stub_objects():
    stub = {"decisions": [{"item": "Greeting", "draft": "Bonjour"}, "stray"]}
    records = [Record("stub", "k", "1", versions.MAP_AUTHOR, stub)]
    assert versions.drafts(records) == {"Greeting": "Bonjour"}


def test_an_item_reads_its_ask_name_and_why_or_falls_back_to_its_text():
    height = {
        "item": "Height range",
        "draft": "-10 m to 9000 m",
        "ask": "Accept heights?",
        "name": "Heights",
        "why": "W",
    }
    stub = {"decisions": [height, {"item": "Greeting", "draft": "Bonjour"}, "stray"]}
    records = [Record("stub", "k", "1", versions.MAP_AUTHOR, stub)]
    assert versions.item_text(records, "Height range") == versions.ItemText("Accept heights?", "Heights", "W")
    assert versions.item_text(records, "Greeting") == versions.ItemText("Greeting", "Greeting", "")
    assert versions.item_text([], "Gone") == versions.ItemText("Gone", "Gone", "")


def test_an_approval_stays_current_when_an_items_ask_name_or_why_is_added_or_reworded():
    from tests.test_feature_approval import approve_everything, decided, load
    from tests.test_feature_approval import setup as approvable

    store = approvable()
    old = {"unknowns": [], "new_here": [], "decisions": [{"item": "Greeting", "draft": "Bonjour"}], "after_merge": []}
    store.put_record("s1", Record("stub", "s1", "1", versions.MAP_AUTHOR, old))
    decided(store, "decision-item", "Greeting", "Bonjour", ["s1"])
    approve_everything(store)
    feature = load(store)
    assert feature.approval is not None and versions.current(store, feature, feature.approval)
    for said in ({"ask": "Greet in French?", "name": "Greeting", "why": "Lyon."}, {"ask": "Say Bonjour?"}):
        item = {"item": "Greeting", "draft": "Bonjour"} | said
        store.put_record("s1", Record("stub", "s1", "1", versions.MAP_AUTHOR, old | {"decisions": [item]}))
        feature = load(store)
        assert feature.approval is not None and versions.current(store, feature, feature.approval)
        assert versions.CHANGED not in versions.approved(store, feature)


def test_the_same_map_saved_again_keeps_the_lean_decision():
    store = setup()
    tiered(store, "multi_step", "a -> b")
    record(store, "lean", "Prove it in Lean")
    tiered(store, "multi_step", "a -> b")
    lean = next(r for r in store.records("s1") if r.kind == "lean")
    assert versions.current(store, load(store), lean)


def test_editing_the_chart_text_changes_its_version():
    store = setup()
    for record in stories.map_records("s1", {"tier": "multi_step", "state_chart": "a -> b"}):
        ops.ensure_record(store, "s1", record)
    before = versions.feature_version(store, load(store))
    chart = versions.held(store.records("s1"), "state-chart", "s1")
    for record in stories.map_records("s1", {"tier": "multi_step", "state_chart": "a -> b -> c"}):
        ops.ensure_record(store, "s1", record)
    edited = versions.held(store.records("s1"), "state-chart", "s1")
    assert chart is not None and edited is not None
    assert (chart.version, edited.version) == (versions.chart_version("a -> b"), versions.chart_version("a -> b -> c"))
    assert versions.feature_version(store, load(store)) != before


def test_an_edited_after_merge_item_changes_the_feature_version():
    store = setup()
    stub = {"unknowns": [], "new_here": [], "decisions": [], "after_merge": ["rotate the key"]}
    store.put_record("s1", Record("stub", "orders", "1", "agent:stories", stub))
    before = versions.feature_version(store, load(store))
    store.put_record("s1", Record("stub", "orders", "1", "agent:stories", {**stub, "after_merge": ["drop it"]}))
    assert versions.feature_version(store, load(store)) != before


NO_MODEL = "7ccc663d0c0157850d32765b3cf36655b142c310e9bf7b1907dba9b953968a4c"


def test_a_feature_without_a_model_keeps_its_version():
    store = setup()
    tiered(store, "concurrency", "idle -> held -> idle")
    assert versions.feature_version(store, load(store)) == NO_MODEL


def test_a_changed_model_changes_the_feature_version():
    store = setup()
    tiered(store, "concurrency", "idle -> held -> idle")
    store.put_record("s1", models.record("s1", model(), PASS, TOOLS))
    held = versions.feature_version(store, load(store))
    store.put_record("s1", models.record("s1", model(states=["holder: none or p1"]), PASS, TOOLS))
    changed = versions.feature_version(store, load(store))
    assert len({NO_MODEL, held, changed}) == 3


ITEM, DRAFT = "Support line wording", "Open an issue."


@settings(max_examples=200, deadline=None)
@given(
    st.lists(
        st.tuples(
            st.sampled_from(("person:s", "agent:captain", "agent:stories")),
            st.sampled_from((DRAFT, "Ask the owner for help.", "")),
            st.sampled_from((DRAFT, "Mail the owner.")),
        )
    )
)
def test_only_a_person_answer_settles_an_item(answers: list[tuple[str, str, str]]):
    subject = versions.item_subject(ITEM)
    records = [
        Record("decision-item", subject, versions.item_version(ITEM, drafted), author, {"answer": said, "item": ITEM})
        for author, said, drafted in answers
    ]
    persons = [(said, drafted) for author, said, drafted in answers if author.startswith("person:")]
    settled = persons and persons[-1][0] and DRAFT in persons[-1]
    assert versions.answer(records, ITEM, DRAFT) == (persons[-1][0] if settled else None)
