from __future__ import annotations

import json

import pytest
from hypothesis import given
from hypothesis import strategies as st

from deckhand import answers, ops, planning, sections, spikes
from deckhand.features import Feature
from deckhand.step import Refusal
from deckhand.store.fake import FakeStore
from tests.test_spikes import PROJECT, alpha

SAMPLES: dict[str, dict] = {
    "Shape": {
        "flow": "An order is placed, paid, then shipped.",
        "unknowns": ["whether the queue keeps order"],
        "ruled_out": ["refunds"],
        "rejected": {"alternative": "a nightly job", "why": "orders wait a day"},
    },
    "Pre-mortem": {"failures": [{"failure": "the queue drops a message", "closed_by": "an outbox table"}]},
    "Facts": {"facts": [{"fact": "the queue keeps order", "verified_by": "read the client source", "spike": None}]},
}

QUESTION = "Does the queue keep order?"
GAP = "the {} section was saved before deckhand checked its parts; save it again"


def sample(name: str, feature_name: str = "Alpha") -> str:
    return sections.render(name, SAMPLES[name]) if name in sections.STRUCTURED else f"The {name} of {feature_name}."


def saved(store: FakeStore, feature: Feature, name: str, data: dict) -> None:
    planning.save_section(store, feature, name, sections.render(name, data), False)


def spike_fact(key: str | None) -> dict:
    return {"facts": [{"fact": "the queue keeps order", "verified_by": None, "spike": key}]}


def answer(store: FakeStore) -> str:
    key = spikes.key(PROJECT, QUESTION)
    store.put_document(spikes.answer_id(PROJECT, key), PROJECT, f"Spike: {QUESTION}", "Yes.")
    return key


@pytest.mark.parametrize("part", ["flow", "unknowns", "ruled_out", "rejected"])
def test_shape_needs_its_four_parts(part: str):
    text = json.dumps({k: v for k, v in SAMPLES["Shape"].items() if k != part})
    with pytest.raises(Refusal, match=f"^Shape field {part} is missing"):
        sections.parse("Shape", text, set())


@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"flow": " "}, "^Shape field flow is empty"),
        ({"ruled_out": []}, "^Shape field ruled_out is empty"),
        ({"rejected": {"alternative": "a nightly job"}}, "^Shape field rejected needs alternative and why"),
        ({"extra": "x"}, "^Shape has an unknown field extra"),
    ],
)
def test_shape_refuses_an_empty_or_unknown_part(change: dict, match: str):
    with pytest.raises(Refusal, match=match):
        sections.parse("Shape", json.dumps(SAMPLES["Shape"] | change), set())


def test_shape_takes_no_unknowns_and_optional_notes():
    data = SAMPLES["Shape"] | {"unknowns": [], "notes": "Keep the *old* path."}
    assert sections.parse("Shape", json.dumps(data), set()) == data


def test_a_pre_mortem_needs_a_failure():
    with pytest.raises(Refusal, match="^Pre-mortem field failures is empty"):
        sections.parse("Pre-mortem", '{"failures": []}', set())
    with pytest.raises(Refusal, match="^Pre-mortem failure 1 needs failure and closed_by"):
        sections.parse("Pre-mortem", '{"failures": [{"failure": "x"}]}', set())


def test_a_section_that_is_not_json_is_refused():
    with pytest.raises(Refusal, match="^Facts takes the JSON shape plan context Facts prints"):
        sections.parse("Facts", "- the queue keeps order", set())
    with pytest.raises(Refusal, match="^Facts takes the JSON shape plan context Facts prints"):
        sections.parse("Facts", "[]", set())


def test_a_fact_needs_how_it_was_verified_or_a_spike():
    with pytest.raises(Refusal, match="^Facts fact 1 needs verified_by or a spike"):
        sections.parse("Facts", json.dumps(spike_fact(None)), set())


def test_a_fact_names_only_an_asked_spike():
    with pytest.raises(Refusal, match="^Facts fact 1 names spike abc, which was not asked"):
        sections.parse("Facts", json.dumps(spike_fact("abc")), {"other"})
    assert sections.parse("Facts", json.dumps(spike_fact("abc")), {"abc"}) == spike_fact("abc")


text = st.one_of(st.text(min_size=1), st.sampled_from(["```", "```deckhand", "a\n```deckhand\n{}\n```\nb"]))
nullable = st.one_of(st.none(), text)
shape = st.fixed_dictionaries(
    {
        "flow": text,
        "unknowns": st.lists(text),
        "ruled_out": st.lists(text, min_size=1),
        "rejected": st.fixed_dictionaries({"alternative": text, "why": text}),
    },
    optional={"notes": text},
)
pre_mortem = st.fixed_dictionaries(
    {"failures": st.lists(st.fixed_dictionaries({"failure": text, "closed_by": nullable}), min_size=1)}
)
facts = st.fixed_dictionaries(
    {"facts": st.lists(st.fixed_dictionaries({"fact": text, "verified_by": nullable, "spike": nullable}), min_size=1)}
)


@given(
    st.one_of(*(st.tuples(st.just(n), s) for n, s in zip(sections.STRUCTURED, (shape, pre_mortem, facts), strict=True)))
)
def test_render_and_data_round_trip(case: tuple[str, dict]):
    name, data = case
    assert sections.data(sections.render(name, data)) == data
    store, feature = alpha()
    planning.save_section(store, feature, name, sections.render(name, data), True)
    assert sections.data(planning.section(store, feature, name) or "") == data


def test_the_markdown_leaves_out_the_tail():
    shown = sections.markdown(sections.render("Pre-mortem", SAMPLES["Pre-mortem"]))
    assert shown == "1. the queue drops a message\n   Closed by: an outbox table"


def test_an_open_pre_mortem_item_is_a_gap():
    store, feature = alpha()
    failures = [*SAMPLES["Pre-mortem"]["failures"], {"failure": "the cache goes stale", "closed_by": None}]
    saved(store, feature, "Pre-mortem", {"failures": failures})
    assert sections.gaps(store, feature, set()) == ["Pre-mortem item 2 is open: the cache goes stale"]


def test_an_unanswered_spike_fact_is_a_gap_and_an_answered_one_is_not():
    store, feature = alpha()
    key = spikes.key(PROJECT, QUESTION)
    saved(store, feature, "Facts", spike_fact(key))
    assert sections.gaps(store, feature, set()) == [f"fact 1 is unverified: spike {key} has no answer yet"]
    answer(store)
    assert sections.gaps(store, feature, set()) == []


def test_a_stopped_spike_asks_for_another_way():
    store, feature = alpha()
    key = spikes.key(PROJECT, QUESTION)
    saved(store, feature, "Facts", spike_fact(key))
    assert sections.gaps(store, feature, {key}) == [
        f"fact 1 rested on spike {key}, which stopped unanswered; verify it another way"
    ]


def test_a_spike_fact_gap_names_a_named_spike():
    store, feature = alpha()
    key = spikes.key(PROJECT, QUESTION)
    saved(store, feature, "Facts", spike_fact(key))
    spikes.save_name(answers.state_dir(), key, "Queue order")
    assert sections.keyed_gaps(store, feature, set()) == [
        (key, "fact 1 is unverified: the Queue order spike has no answer yet")
    ]
    assert sections.gaps(store, feature, {key}) == [
        "fact 1 rested on the Queue order spike, which stopped unanswered; verify it another way"
    ]


def test_a_section_without_its_tail_is_a_gap():
    store, feature = alpha()
    planning.save_section(store, feature, "Shape", "The shape.", False)
    planning.save_section(store, feature, "Frame", "The frame.", False)
    assert sections.gaps(store, feature, set()) == [GAP.format("Shape")]


@pytest.mark.parametrize(
    ("name", "old", "new"),
    [
        ("Shape", '"flow"', '"flows"'),
        ("Facts", '"spike": null', '"spike": null,'),
        ("Pre-mortem", json.dumps(SAMPLES["Pre-mortem"], sort_keys=True, indent=2), "[]"),
        ("Pre-mortem", '"closed_by": "an outbox table"', '"closed_by": 3'),
        ("Shape", '"ruled_out": [\n    "refunds"\n  ]', '"ruled_out": "refunds"'),
    ],
)
def test_an_edited_tail_is_a_gap(name: str, old: str, new: str):
    store, feature = alpha()
    for each in sections.STRUCTURED:
        saved(store, feature, each, SAMPLES[each])
    assert sections.gaps(store, feature, set()) == []
    body = planning.section(store, feature, name) or ""
    assert old in body
    planning.save_section(store, feature, name, body.replace(old, new), False)
    assert sections.gaps(store, feature, set()) == [GAP.format(name)]


def test_a_value_over_several_lines_stays_in_its_item():
    failures = [{"failure": "the queue\ndrops a message", "closed_by": "an outbox\n\ntable"}]
    shown = sections.markdown(sections.render("Pre-mortem", {"failures": failures}))
    assert shown == "1. the queue\n   drops a message\n   Closed by: an outbox\n   \n   table"
    facts = {"facts": [{"fact": "one\ntwo", "verified_by": "read\nit", "spike": None}]}
    shown = sections.markdown(sections.render("Facts", facts))
    assert shown == "1. one\n   two\n   Verified by: read\n   it"
    shape = SAMPLES["Shape"] | {"ruled_out": ["refunds\nand returns"]}
    assert "## Ruled out\n\n- refunds\n  and returns\n\n" in sections.render("Shape", shape)


def test_a_crew_member_reads_the_same_gaps():
    store, feature = alpha()
    key = spikes.key(PROJECT, QUESTION)
    saved(store, feature, "Facts", {"facts": [*spike_fact(key)["facts"], *spike_fact("b0b0b0b0b0b0")["facts"]]})
    answer(store)
    crew = store.operator("viewer-2", "Bea")
    unanswered = ["fact 2 is unverified: spike b0b0b0b0b0b0 has no answer yet"]
    assert sections.gaps(crew, feature, set()) == sections.gaps(store, feature, set()) == unanswered
    assert ops.create_id(PROJECT, "section:Facts") in {d["id"] for d in crew.project_documents(PROJECT)}
