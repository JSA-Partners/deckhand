from __future__ import annotations

import json
from pathlib import Path

import pytest

from deckhand import (
    answers,
    approval,
    asks,
    decisions,
    features,
    models,
    ops,
    planning,
    queue,
    review,
    sections,
    settings,
    stalls,
    versions,
)
from deckhand.features import FEATURE_LABEL, Phase
from deckhand.ops import create_id
from deckhand.records import Record, content_hash
from deckhand.step import Refusal
from deckhand.steps.decide import Decide
from deckhand.steps.feature import Feature
from deckhand.steps.stories import map_records
from deckhand.store.fake import FakeStore
from tests.test_clock import budgeted, started
from tests.test_models import FAIL, PASS, TOOLS, model
from tests.test_sections import sample

P1 = create_id("ACME:Alpha", "feature")

TEAM = ["--team-key", "ACME"]


def setup(store: FakeStore | None = None, unsaved: tuple[str, ...] = ()) -> FakeStore:
    store = store if store is not None else FakeStore()
    settings.put(store, "ACME", settings.Settings())
    store.create_project(P1, "ACME", "Alpha", "", [FEATURE_LABEL])
    store.set_project_dates(P1, "2026-11-16", "2026-11-23")
    started(store, "2026-11-16T00:00:00Z", P1)
    budgeted(store, P1)
    feature = load(store)
    for name in (n for n in planning.SECTIONS if n not in unsaved):
        planning.save_section(store, feature, name, sample(name), False)
    store.create_issue("s1", "ACME", "Orders", "Outcome: an order is placed.", P1, ["widgets"])
    store.create_issue("s2", "ACME", "Receipts", "Outcome: a receipt is sent.", P1, ["widgets"])
    return store


def load(store: FakeStore) -> features.Feature:
    found = features.open_feature(store, "ACME")
    assert found is not None
    return found


DRAFT = "Yes"


def decided(store: FakeStore, kind: str, subject: str, answer: str, stories: list[str]) -> None:
    data: dict = {"answer": answer}
    if kind == "decision-item":
        version = versions.item_version(subject, DRAFT)
        subject, data = versions.item_subject(subject), {**data, "item": subject}
    else:
        version = versions.version_for(store, load(store), kind, subject)
    for story in stories:
        ops.ensure_record(store, story, Record(kind, subject, version, "person:s", data))


def mapped(store: FakeStore, story: str, tier: str = "none", chart: str = "", algorithm: bool = False) -> None:
    for record in map_records(story, {"tier": tier, "state_chart": chart, "algorithm": algorithm}):
        ops.ensure_record(store, story, record)


def reviewed(store: FakeStore) -> None:
    target = content_hash(approval.review_text(store, load(store)))
    clean = review.round_record(P1, "feature", review.RoundPlan(1, scoped=False, base_hash=""), target, [])
    for story in load(store).live:
        ops.ensure_record(store, story["id"], clean)


def taken(store: FakeStore, story: str) -> None:
    if not any(r.kind in (queue.DRAFT, *queue.TAKEN_KINDS) for r in store.records(story)):
        ops.ensure_record(store, story, Record(queue.TAKEN, story, "d1", "agent:captain", {}))


def approve_everything(store: FakeStore) -> None:
    reviewed(store)
    for story in ("s1", "s2"):
        if versions.held(store.records(story), "tier", story) is None:
            mapped(store, story)
        tier = versions.tier(store.records(story), story)
        if tier is not None and tier.level == models.LEVEL and models.held(store.records(story), story) is None:
            store.put_record(story, models.record(story, model(), PASS, TOOLS))
    for story in load(store).live:
        taken(store, story["id"])
    assert approval.approval_gaps(store, "ACME", load(store)) == []
    reapprove(store)


def reapprove(store: FakeStore) -> None:
    decided(store, "feature-approval", P1, "Approve", [features.anchor(store, load(store))["id"]])


# The person can approve the feature while the engine launches a story's first draft hand.
def approved_while_drafting() -> FakeStore:
    store = setup()
    reviewed(store)
    mapped(store, "s1")
    mapped(store, "s2")
    story = features.story(store, load(store), "ACME-1")
    store.put_record("s1", asks.hand_start(story, store.records("s1"), queue.DRAFT_HAND))
    reapprove(store)
    assert features.phase(load(store)) is Phase.BUILDING
    return store


def test_approval_gaps_lists_each_missing_decision():
    store = setup()
    assert approval.approval_gaps(store, "ACME", load(store)) == [
        "ACME-1: the story map gives no tier; save the map again",
        "ACME-2: the story map gives no tier; save the map again",
        "the feature review has not run",
    ]
    mapped(store, "s1", "multi_step")
    mapped(store, "s2")
    assert approval.approval_gaps(store, "ACME", load(store)) == [
        "ACME-1: tier 2 needs a state chart in the story map",
        "the feature review has not run",
    ]


def test_approval_gaps_name_each_unsaved_section_first():
    store = FakeStore()
    store.create_project(P1, "ACME", "Alpha", "", [FEATURE_LABEL])
    store.set_project_dates(P1, "2026-11-16", "2026-11-23")
    started(store, "2026-11-16T00:00:00Z", P1)
    store.create_issue("s1", "ACME", "Orders", "Outcome.", P1, [])
    planning.save_section(store, load(store), "Shape", sample("Shape"), False)
    planning.save_section(store, load(store), "Contract", "The contract.", False)
    gaps = approval.approval_gaps(store, "ACME", load(store))
    assert gaps[:7] == [
        "the Frame section is not saved",
        "the Examples section is not saved",
        "the Pre-mortem section is not saved",
        "the Facts section is not saved",
        "the Invariants section is not saved",
        "the budget is not set",
        "ACME-1: the story map gives no tier; save the map again",
    ]


def test_changed_contract_voids_feature_approval():
    store = setup()
    approve_everything(store)
    assert features.phase(load(store)) is Phase.BUILDING
    planning.save_section(store, load(store), "Contract", "POST /orders returns 202.", False)
    feature = load(store)
    assert features.phase(feature) is Phase.BUILDING and feature.reapproval_due
    assert approval.approval_gaps(store, "ACME", feature) == [
        "the feature review has not reviewed the current contract and stories; a feature review is due",
    ]


def test_changed_story_voids_feature_approval():
    store = setup()
    approve_everything(store)
    store.set_issue_text("s2", "Receipts by email", "Outcome: a receipt is sent.")
    feature = load(store)
    assert features.phase(feature) is Phase.BUILDING and feature.reapproval_due
    assert approval.approval_gaps(store, "ACME", feature) == [
        "the feature review has not reviewed the current contract and stories; a feature review is due",
    ]


def test_canceled_story_needs_no_approval():
    store = setup()
    store.set_issue_state("s2", "Canceled")
    mapped(store, "s1")
    reviewed(store)
    assert approval.approval_gaps(store, "ACME", load(store)) == []
    decided(store, "feature-approval", P1, "Approve", ["s1"])
    assert features.phase(load(store)) is Phase.BUILDING


def expect(store: FakeStore, story: str, key: str, *items: str) -> None:
    data = {"unknowns": [], "new_here": [], "decisions": [{"item": i, "draft": DRAFT} for i in items]}
    store.put_record(story, Record("stub", key, "1", "agent:stories", data))


@pytest.mark.parametrize("answer", ["Yes", "Salut"])
def test_expected_decision_item_blocks_approval_until_answered(answer: str):
    store = setup()
    approve_everything(store)
    expect(store, "s2", "receipts", "Send receipts by email")
    assert approval.approval_gaps(store, "ACME", load(store)) == [
        "ACME-2: decision item Send receipts by email is not decided"
    ]
    decided(store, "decision-item", "Send receipts by email", answer, ["s2"])
    assert approval.approval_gaps(store, "ACME", load(store)) == []


def test_an_answer_in_own_words_stays_decided_once_the_map_takes_it_as_the_draft():
    store = setup()
    approve_everything(store)
    expect(store, "s2", "receipts", "Send receipts by email")
    decided(store, "decision-item", "Send receipts by email", "Only on request", ["s2"])
    rewritten = {"decisions": [{"item": "Send receipts by email", "draft": "Only on request"}]}
    store.put_record("s2", Record("stub", "receipts", "1", "agent:stories", rewritten))
    assert features.undecided(load(store), load(store).live[1]) == []
    assert approval.approval_gaps(store, "ACME", load(store)) == []
    other = {"decisions": [{"item": "Send receipts by email", "draft": "Always"}]}
    store.put_record("s2", Record("stub", "receipts", "1", "agent:stories", other))
    assert features.undecided(load(store), load(store).live[1]) == ["Send receipts by email"]


def test_expected_decision_item_answered_on_another_story_still_blocks():
    store = setup()
    expect(store, "s2", "receipts", "Send receipts by email")
    decided(store, "decision-item", "Send receipts by email", "Keep", ["s1"])
    assert "ACME-2: decision item Send receipts by email is not decided" in approval.approval_gaps(
        store, "ACME", load(store)
    )


@pytest.mark.parametrize("answer", ["Yes", "Salut"])
def test_any_answer_settles_a_decision_item(answer: str):
    store = setup()
    decided(store, "decision-item", "Keep orders in one table", answer, ["s1"])
    assert not any("decision item" in gap for gap in approval.approval_gaps(store, "ACME", load(store)))


@pytest.mark.parametrize("canceled", ["s1", "s2"])
def test_decision_item_only_on_a_dropped_story_is_open_whatever_the_order(canceled: str):
    store = setup()
    decided(store, "decision-item", "Keep orders in one table", "Change", ["s1", "s2"])
    decided(store, "decision-item", "Keep orders in one table", "Keep", [canceled])
    store.set_issue_state(canceled, "Canceled")
    gaps = approval.approval_gaps(store, "ACME", load(store))
    assert not any("decision item" in gap for gap in gaps)
    store.set_issue_state("s1" if canceled == "s2" else "s2", "Duplicate")
    store.create_issue("s3", "ACME", "Refunds", "Outcome.", P1, [])
    gaps = approval.approval_gaps(store, "ACME", load(store))
    assert "decision item Keep orders in one table is open" in gaps


def agent_item(store: FakeStore, story: str, item: str, answer: str) -> None:
    data = {"answer": answer, "item": item}
    store.put_record(
        story,
        Record("decision-item", versions.item_subject(item), versions.item_version(item, DRAFT), "agent:captain", data),
    )


def test_an_agent_answer_leaves_an_expected_decision_item_undecided():
    store = setup()
    approve_everything(store)
    expect(store, "s2", "receipts", "Send receipts by email")
    agent_item(store, "s2", "Send receipts by email", DRAFT)
    assert features.undecided(load(store), load(store).live[1]) == ["Send receipts by email"]


def test_an_agent_answer_leaves_a_decision_item_open():
    store = setup()
    agent_item(store, "s1", "Keep orders in one table", "Keep")
    assert "decision item Keep orders in one table is open" in approval.approval_gaps(store, "ACME", load(store))


def test_a_tier_record_without_a_level_asks_for_the_map_again():
    store = setup()
    store.put_record("s1", Record("tier", "s1", "v1", "person:s", {"answer": "x", "facts": ["multi_step"]}))
    gaps = approval.approval_gaps(store, "ACME", load(store))
    assert "ACME-1: the story map gives no tier; save the map again" in gaps


def test_a_missing_chart_gap_shows_in_feature_context(capsys: pytest.CaptureFixture[str]):
    store = setup()
    mapped(store, "s1", "multi_step")
    Feature(store).context([*TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)["open"][0]["gaps"]
    assert "ACME-1: tier 2 needs a state chart in the story map" in shown


def test_feature_context_names_the_gaps(capsys: pytest.CaptureFixture[str]):
    store = setup()
    Feature(store).context([*TEAM, "--json"])
    held = json.loads(capsys.readouterr().out)["open"][0]
    assert held["phase"] == "planning"
    assert held["gaps"][0] == "ACME-1: the story map gives no tier; save the map again"
    Feature(store).context(TEAM)
    assert "gap: ACME-1: the story map gives no tier; save the map again" in capsys.readouterr().out


def test_an_invariants_edit_voids_the_approval_with_no_gap(capsys: pytest.CaptureFixture[str]):
    store = setup()
    approve_everything(store)
    planning.save_section(store, load(store), "Invariants", "A total is zero or more.", False)
    Feature(store).context([*TEAM, "--json"])
    held = json.loads(capsys.readouterr().out)["open"][0]
    assert (held["phase"], held["gaps"], held["approval_void"]) == ("building", [], True)


def test_feature_context_tells_the_captain_how_to_propose_a_delivery_finding(capsys: pytest.CaptureFixture[str]):
    store = setup()
    target = content_hash(approval.review_text(store, load(store)))
    item = {"lens": "scope", "severity": "P2", "path": "Contract", "line": 1, "summary": "Ships late."}
    item |= {"fix": "Say when.", "evidence": "Contract", "confidence": 0.9, "changes_delivery": True}
    found = review.parse_findings(json.dumps([item]))
    round = review.round_record(P1, "feature", review.RoundPlan(1, scoped=False, base_hash=""), target, found)
    for story in load(store).live:
        ops.ensure_record(store, story["id"], round)
    [finding] = round.data["findings"]
    Feature(store).context([*TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)["open"][0]["gaps"]
    assert any(gap.startswith(f"{finding['id']} changes what the feature delivers; propose") for gap in shown)
    person = f"finding {finding['id']} changes what the feature delivers; it waits for a proposal"
    assert person in approval.approval_gaps(store, "ACME", load(store))


def test_feature_context_says_a_frame_change_voided_the_approval(capsys: pytest.CaptureFixture[str]):
    store = setup()
    approve_everything(store)
    planning.save_section(store, load(store), "Frame", "Why orders matter.", False)
    Feature(store).context([*TEAM, "--json"])
    held = json.loads(capsys.readouterr().out)["open"][0]
    assert (held["phase"], held["gaps"], held["approval_void"]) == ("building", [], True)
    Feature(store).context(TEAM)
    assert "approval: the feature changed after it was approved" in capsys.readouterr().out


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path / "state"))
    return tmp_path / "state"


def test_decide_context_refuses_feature_approval_with_gaps(state: Path):
    store = setup(unsaved=("Invariants",))
    with pytest.raises(Refusal, match="not ready for approval: the Invariants section is not saved"):
        Decide(store).context(["feature-approval", P1, *TEAM])
    assert store.records("s1") == []


def test_approval_refuses_while_a_pre_mortem_item_is_open(state: Path):
    store = setup()
    mapped(store, "s1")
    mapped(store, "s2")
    open_item = {"failures": [{"failure": "the queue drops a message", "closed_by": None}]}
    planning.save_section(store, load(store), "Pre-mortem", sections.render("Pre-mortem", open_item), False)
    reviewed(store)
    store.writes.clear()
    with pytest.raises(Refusal, match="^the feature is not ready for approval: Pre-mortem item 1 is open: the queue"):
        Decide(store).context(["feature-approval", P1, *TEAM])
    assert not (state / decisions.PENDING).exists()
    assert store.writes == []


def test_feature_approval_through_the_dialog_reaches_building(state: Path, capsys: pytest.CaptureFixture[str]):
    store = setup()
    mapped(store, "s1")
    mapped(store, "s2")
    reviewed(store)
    step = Decide(store)
    step.context(["feature-approval", P1, *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    asked = shown["tool_input"]["questions"][0]
    answers.bind(f"toolu_{shown['nonce']}", shown["nonce"], state)
    answers.record(
        {
            "session_id": "sess",
            "tool_use_id": f"toolu_{shown['nonce']}",
            "tool_response": {
                "questions": [asked],
                "answers": {asked["question"]: "Approve"},
            },
        },
        state,
    )
    step.apply([shown["nonce"], *TEAM])
    assert features.phase(load(store)) is Phase.BUILDING
    contract = planning.document(store, load(store), "Contract")
    assert contract is not None
    assert asked["question"].startswith(f"plan: {contract['url']}\n1. contract\n")
    assert "\n6. story map\n  ACME-1 Orders: tier None of these\n" in asked["question"]


def test_a_changed_draft_is_asked_again():
    store = setup()
    expect(store, "s2", "receipts", "Send receipts by email")
    decided(store, "decision-item", "Send receipts by email", "Yes", ["s2"])
    assert not any("is not decided" in gap for gap in approval.approval_gaps(store, "ACME", load(store)))
    data = {"unknowns": [], "new_here": [], "decisions": [{"item": "Send receipts by email", "draft": "By post"}]}
    store.put_record("s2", Record("stub", "receipts", "1", "agent:stories", data))
    assert "ACME-2: decision item Send receipts by email is not decided" in approval.approval_gaps(
        store, "ACME", load(store)
    )


def test_a_decision_item_added_after_approval_voids_it():
    store = setup()
    expect(store, "s2", "receipts", "Send receipts by email")
    decided(store, "decision-item", "Send receipts by email", "Keep", ["s2"])
    approve_everything(store)
    assert features.phase(load(store)) is Phase.BUILDING
    expect(store, "s2", "receipts", "Send receipts by email", "Keep receipts a year")
    feature = load(store)
    assert features.phase(feature) is Phase.BUILDING and feature.reapproval_due
    assert "ACME-2: decision item Keep receipts a year is not decided" in approval.approval_gaps(store, "ACME", feature)


def test_a_state_chart_edited_after_approval_voids_it():
    store = setup()
    mapped(store, "s1", "multi_step", "placed -> paid")
    approve_everything(store)
    mapped(store, "s1", "multi_step", "placed -> paid")
    assert features.phase(load(store)) is Phase.BUILDING
    mapped(store, "s1", "multi_step", "placed -> paid -> shipped")
    assert features.phase(load(store)) is Phase.BUILDING and load(store).reapproval_due


def test_a_tier_two_story_without_a_chart_is_a_gap():
    store = setup()
    [tier, _] = map_records("s1", {"tier": "multi_step", "state_chart": "a -> b"})
    store.put_record("s1", tier)
    store.put_record("s1", Record("state-chart", "s1", "v1", "person:s", {"answer": "Approve"}))
    assert "ACME-1: tier 2 needs a state chart in the story map" in approval.approval_gaps(store, "ACME", load(store))


def test_a_tier_written_by_a_person_is_left_unread():
    store = setup()
    data = {"answer": "None of these", "level": 0, "fact": "none"}
    store.put_record("s1", Record("tier", "s1", "v1", "person:s", data))
    assert "ACME-1: the story map gives no tier; save the map again" in approval.approval_gaps(
        store, "ACME", load(store)
    )


def test_a_new_dependency_voids_the_approval():
    store = setup()
    approve_everything(store)
    assert features.phase(load(store)) is Phase.BUILDING
    store.relate("s1", "s2")
    assert features.phase(load(store)) is Phase.BUILDING and load(store).reapproval_due


def test_a_new_repository_leaves_the_approval_standing():
    store = setup()
    store.add_repository_label("ACME", "widgets")
    store.add_repository_label("ACME", "gadgets")
    approve_everything(store)
    store.set_labels("s1", ["gadgets"])
    assert features.phase(load(store)) is Phase.BUILDING
    assert "repository: gadgets" in approval.screen(store, load(store))


def test_an_untaken_draft_holds_the_approval():
    store = setup()
    reviewed(store)
    mapped(store, "s1")
    mapped(store, "s2")
    store.put_record("s1", Record(queue.DRAFT, "s1", "d1", "agent:draft", {}))
    assert approval.approval_gaps(store, "ACME", load(store)) == ["ACME-1: its draft is not taken"]
    store.put_record("s1", Record(queue.TAKEN, "s1", "d1", "agent:captain", {}))
    assert approval.approval_gaps(store, "ACME", load(store)) == []


def test_a_draft_being_written_holds_the_approval():
    store = setup()
    reviewed(store)
    mapped(store, "s1")
    mapped(store, "s2")
    story = features.story(store, load(store), "ACME-2")
    store.put_record("s2", asks.hand_start(story, store.records("s2"), queue.DRAFT_HAND))
    assert approval.approval_gaps(store, "ACME", load(store)) == ["ACME-2: its draft is being written"]


def test_a_dead_draft_hand_left_stopped_holds_no_gap():
    store = setup()
    reviewed(store)
    mapped(store, "s1")
    mapped(store, "s2")
    story = features.story(store, load(store), "ACME-2")
    store.put_record("s2", asks.hand_start(story, store.records("s2"), queue.DRAFT_HAND))
    start = queue.last_start(store.records("s2"), queue.DRAFT_HAND)
    assert start is not None
    assert approval.approval_gaps(store, "ACME", load(store)) == ["ACME-2: its draft is being written"]
    store.put_record("s2", Record(stalls.STALLED, "s2", start.at, "person:session-1", {"answer": stalls.LEAVE}))
    assert approval.approval_gaps(store, "ACME", load(store)) == []


def ready_with_an_algorithm_story() -> FakeStore:
    store = setup()
    reviewed(store)
    mapped(store, "s1", algorithm=True)
    mapped(store, "s2")
    for story in ("s1", "s2"):
        taken(store, story)
    return store


def test_an_algorithm_story_waits_for_the_lean_answer():
    store = ready_with_an_algorithm_story()
    assert approval.approval_gaps(store, "ACME", load(store)) == ["ACME-1: whether to prove it in Lean is not decided"]
    ops.ensure_record(store, "s1", Record("lean", "s1", "v", "agent:story", {"answer": "Not needed"}))
    assert approval.approval_gaps(store, "ACME", load(store)) == ["ACME-1: whether to prove it in Lean is not decided"]
    decided(store, "lean", "s1", "Not needed", ["s1"])
    assert approval.approval_gaps(store, "ACME", load(store)) == []


@pytest.mark.parametrize(
    "answer,line",
    [(None, "proof: Lean not decided"), ("Not needed", "proof: no Lean proof"), ("Prove it in Lean", "proof: Lean")],
)
def test_the_approval_screen_shows_the_lean_choice(answer: str | None, line: str):
    store = ready_with_an_algorithm_story()
    if answer is not None:
        decided(store, "lean", "s1", answer, ["s1"])
    screen = approval.screen(store, load(store))
    assert f"tier: None of these\n{line}\n" in screen
    assert screen.count("proof:") == 1
    assert f"    {line}" in approval.summary(store, load(store)).splitlines()


def test_a_feature_without_a_lean_answer_keeps_its_version():
    store = setup()
    approve_everything(store)
    assert load(store).version == "3a392356f40fd5297e241e897634e98f3124a912c0400bb2ba3eb399ffdc0e81"
    store = ready_with_an_algorithm_story()
    assert load(store).version == "914a08b36a5b1997469ae0a985cb5e2ca4734100d89180ed785118855a3a8bc9"
    ops.ensure_record(store, "s1", Record("lean", "s1", "v", "agent:story", {"answer": "Not needed"}))
    assert load(store).version == "914a08b36a5b1997469ae0a985cb5e2ca4734100d89180ed785118855a3a8bc9"


def test_a_lean_answer_changed_after_approval_asks_for_approval_again():
    store = ready_with_an_algorithm_story()
    decided(store, "lean", "s1", "Not needed", ["s1"])
    reapprove(store)
    assert not load(store).reapproval_due
    decided(store, "lean", "s1", "Not needed", ["s1"])
    assert not load(store).reapproval_due
    decided(store, "lean", "s1", "Prove it in Lean", ["s1"])
    assert load(store).reapproval_due
    assert "tier: None of these\nproof: Lean\n" in approval.screen(store, load(store))
    reapprove(store)
    assert not load(store).reapproval_due


CHART = "idle -> held -> idle"


def ready_with_a_tier_three_story() -> FakeStore:
    store = setup()
    reviewed(store)
    mapped(store, "s1", "concurrency", CHART)
    mapped(store, "s2")
    for story in ("s1", "s2"):
        taken(store, story)
    return store


def test_a_tier_three_story_without_a_checked_model_is_a_gap():
    store = ready_with_a_tier_three_story()
    gaps = approval.approval_gaps(store, "ACME", load(store))
    assert gaps == ["ACME-1: tier 3 needs a model its repository's checker holds"]
    store.put_record("s1", models.record("s1", model(), FAIL, TOOLS))
    gaps = approval.approval_gaps(store, "ACME", load(store))
    assert gaps == ["ACME-1: its model failed: invariant A does not fail on its broken copy"]
    store.put_record("s1", models.record("s1", model(), PASS, TOOLS))
    assert approval.approval_gaps(store, "ACME", load(store)) == []


def test_a_model_changed_after_approval_voids_it():
    store = ready_with_a_tier_three_story()
    store.put_record("s1", models.record("s1", model(), PASS, TOOLS))
    approve_everything(store)
    assert features.phase(load(store)) is Phase.BUILDING and not load(store).reapproval_due
    store.put_record("s1", models.record("s1", model(states=["holder: none or p1"]), PASS, TOOLS))
    assert features.phase(load(store)) is Phase.BUILDING and load(store).reapproval_due


def test_the_approval_screen_shows_states_and_invariants():
    store = ready_with_a_tier_three_story()
    store.put_record("s1", models.record("s1", model(), PASS, TOOLS))
    screen = approval.screen(store, load(store))
    assert (
        "tier: Jobs, retries, webhooks, queues or two writers\n"
        "model: checked, each invariant fails on its broken copy\n"
        "states:\n- holder: none, p1 or p2\n"
        "invariants:\n- A: One writer at a time.\n- B: A lock is released.\n"
    ) in screen
    summary = approval.summary(store, load(store))
    assert "  ACME-1 Orders: tier Jobs, retries, webhooks, queues or two writers" in summary.splitlines()
    assert "    - A: One writer at a time.\n    - B: A lock is released." in summary
    assert "more" not in summary.split("story map")[1]


def test_a_tier_three_story_must_depend_on_its_skeleton():
    store = ready_with_a_tier_three_story()
    mapped(store, "s2", "concurrency", CHART)
    for story in ("s1", "s2"):
        store.put_record(story, models.record(story, model(), PASS, TOOLS))
    gaps = approval.approval_gaps(store, "ACME", load(store))
    assert gaps == ["ACME-2 at tier 3 must depend on ACME-1, which commits its model"]
    store.relate("s1", "s2")
    assert approval.approval_gaps(store, "ACME", load(store)) == []


def test_the_skeletons_read_the_dependencies_once_and_only_for_a_tier_three_story(monkeypatch: pytest.MonkeyPatch):
    from deckhand import order

    store = ready_with_a_tier_three_story()
    mapped(store, "s1")
    read: list[str] = []
    edges = order.edges
    monkeypatch.setattr(order, "edges", lambda store, found: read.append(found.project["id"]) or edges(store, found))
    approval.approval_gaps(store, "ACME", load(store))
    assert read == []
    mapped(store, "s1", "concurrency", CHART)
    mapped(store, "s2", "concurrency", CHART)
    approval.approval_gaps(store, "ACME", load(store))
    assert read == [P1]


def approved(store: FakeStore, nonce: str = "n1") -> None:
    feature = load(store)
    data = {"answer": "Approve", "nonce": nonce} | versions.approved(store, feature)
    record = Record(features.APPROVAL, P1, feature.version, "person:s", data)
    ops.ensure_record(store, features.anchor(store, feature)["id"], record)


def test_an_approval_holds_what_each_story_builds_to():
    store = ready_with_an_algorithm_story()
    decided(store, "lean", "s1", "Not needed", ["s1"])
    approved(store)
    held = load(store).approval
    assert held is not None and "changed" not in held.data
    assert held.data["stories"]["s1"]["proof"] == "no Lean proof"
    assert held.data["stories"]["s2"]["proof"] == ""
    assert held.data["stories"]["s1"]["tier"] == "None of these"


def test_a_reapproval_names_what_changed_for_the_story_it_changed():
    store = ready_with_an_algorithm_story()
    decided(store, "lean", "s1", "Not needed", ["s1"])
    approved(store)
    decided(store, "lean", "s1", "Prove it in Lean", ["s1"])
    approved(store)
    held = load(store).approval
    assert held is not None and held.data["changed"] == {"s1": ["proof"]}


def test_a_contract_change_reaches_every_story_and_a_frame_change_none():
    store = ready_with_an_algorithm_story()
    decided(store, "lean", "s1", "Not needed", ["s1"])
    approved(store)
    planning.save_section(store, load(store), "Frame", "A wider frame.", False)
    assert load(store).reapproval_due
    approved(store)
    held = load(store).approval
    assert held is not None and "changed" not in held.data
    planning.save_section(store, load(store), "Contract", "An order is placed once.", False)
    approved(store)
    held = load(store).approval
    assert held is not None and held.data["changed"] == {"s1": ["Contract"], "s2": ["Contract"]}
