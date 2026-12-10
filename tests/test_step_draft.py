from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from deckhand import approval, features, inputs, launch, ops, planning, queue, sections, spec, versions
from deckhand.records import Record
from deckhand.step import Refusal
from deckhand.steps.draft import Draft
from tests.test_feature_approval import DRAFT as ITEM_DRAFT
from tests.test_feature_approval import approve_everything, decided, expect, setup
from tests.test_sections import sample

TEAM = ["--team-key", "ACME"]
DRAFT = "Outcome: an order is placed.\n\nExamples:\n- a paid order ships.\n"
MAP_TEXT = "Outcome: an order is placed.\n\nUnknowns:\n- which carrier"


def draft_file(tmp_path: Path, text: str = DRAFT) -> str:
    path = tmp_path / "draft.md"
    path.write_text(text)
    return str(path)


def test_draft_refused_before_contract(tmp_path: Path):
    store = setup(unsaved=("Contract",))
    written = list(store.writes)
    with pytest.raises(Refusal, match="the Contract is not saved"):
        Draft(store, me=lambda: "viewer-1").apply(["ACME-1", "--file", draft_file(tmp_path), *TEAM])
    assert store.writes == written


def test_draft_saves_a_document_and_a_record(tmp_path: Path):
    store = setup()
    before = len(store.writes)
    Draft(store, me=lambda: "viewer-1").apply(["ACME-1", "--file", draft_file(tmp_path), *TEAM])
    assert store.writes[before:] == [
        ("put_document", ops.create_id("s1", "draft")),
        ("put_record", "s1", queue.DRAFT, "s1"),
    ]
    document = store.document(ops.create_id("s1", "draft"))
    assert document is not None
    assert (document["title"], document["body"]) == ("Draft", DRAFT)
    [record] = [r for r in store.records("s1") if r.kind == queue.DRAFT]
    assert record.subject == "s1"
    assert store.issue("s1")["description"] == "Outcome: an order is placed."


def test_draft_rerun_writes_nothing(tmp_path: Path):
    store = setup()
    path = draft_file(tmp_path)
    Draft(store, me=lambda: "viewer-1").apply(["ACME-1", "--file", path, *TEAM])
    written = list(store.writes)
    Draft(store, me=lambda: "viewer-1").apply(["ACME-1", "--file", path, *TEAM])
    assert store.writes == written


def test_draft_refuses_another_persons_story(tmp_path: Path):
    store = setup()
    store.assign("s1", "someone-else")
    written = list(store.writes)
    with pytest.raises(Refusal, match="ACME-1 belongs to someone-else"):
        Draft(store, me=lambda: "viewer-1").apply(["ACME-1", "--file", draft_file(tmp_path), *TEAM])
    assert store.writes == written


def test_draft_refused_once_the_feature_is_building(tmp_path: Path):
    store = setup()
    approve_everything(store)
    written = list(store.writes)
    with pytest.raises(Refusal, match="not planning"):
        Draft(store, me=lambda: "viewer-1").apply(["ACME-1", "--file", draft_file(tmp_path), *TEAM])
    assert store.writes == written


def test_draft_taken_writes_text(tmp_path: Path):
    store = setup()
    step = Draft(store, me=lambda: "viewer-1")
    step.apply(["ACME-1", "--file", draft_file(tmp_path), *TEAM])
    before = len(store.writes)
    step.apply(["ACME-1", "take", *TEAM])
    assert [w[:3] for w in store.writes[before:]] == [
        ("set_issue_text", "s1", "Orders"),
        ("put_record", "s1", queue.TAKEN),
    ]
    [taken] = [r for r in store.records("s1") if r.kind == queue.TAKEN]
    assert taken.author == "agent:captain"
    assert store.issue("s1")["description"] == DRAFT
    assert [r.kind for r in store.records("s1") if r.kind == queue.TAKEN] == [queue.TAKEN]
    written = list(store.writes)
    step.apply(["ACME-1", "take", *TEAM])
    assert store.writes == written


def test_take_refuses_without_a_draft():
    store = setup()
    written = list(store.writes)
    with pytest.raises(Refusal, match="ACME-1 has no draft"):
        Draft(store, me=lambda: "viewer-1").apply(["ACME-1", "take", *TEAM])
    assert store.writes == written


def test_take_without_a_draft_names_why_none_was_drafted():
    store = setup(unsaved=("Contract",))
    written = list(store.writes)
    with pytest.raises(Refusal, match="ACME-1 has no draft to take: the Contract of .* is not saved"):
        Draft(store, me=lambda: "viewer-1").apply(["ACME-1", "take", *TEAM])
    assert store.writes == written


def test_drop_keeps_the_map_description_and_clears_the_gap(tmp_path: Path):
    store = setup()
    step = Draft(store, me=lambda: "viewer-1")
    step.apply(["ACME-1", "--file", draft_file(tmp_path), *TEAM])
    assert "ACME-1: its draft is not taken" in approval.approval_gaps(
        store, "ACME", features.open_feature(store, "ACME")
    )
    before = len(store.writes)
    step.apply(["ACME-1", "drop", *TEAM])
    assert store.writes[before:] == [("put_record", "s1", queue.DROPPED_DRAFT, "s1")]
    [dropped] = [r for r in store.records("s1") if r.kind == queue.DROPPED_DRAFT]
    assert dropped.author == "agent:captain"
    assert store.issue("s1")["description"] == "Outcome: an order is placed."
    gaps = approval.approval_gaps(store, "ACME", features.open_feature(store, "ACME"))
    assert not [gap for gap in gaps if gap.startswith("ACME-1: its draft")]
    written = list(store.writes)
    step.apply(["ACME-1", "drop", *TEAM])
    assert store.writes == written
    with pytest.raises(Refusal, match="ACME-1 took or dropped its draft already"):
        step.apply(["ACME-1", "--file", draft_file(tmp_path, "Outcome: another.\n"), *TEAM])
    with pytest.raises(Refusal, match="ACME-1 dropped its draft"):
        step.apply(["ACME-1", "take", *TEAM])
    assert store.writes == written


def test_drop_after_a_take_restores_the_maps_text(tmp_path: Path):
    store = setup()
    stub = {"unknowns": [], "new_here": [], "decisions": [], "after_merge": [], "description": MAP_TEXT}
    store.put_record("s1", Record("stub", "orders", "1", versions.MAP_AUTHOR, stub))
    step = Draft(store, me=lambda: "viewer-1")
    step.apply(["ACME-1", "--file", draft_file(tmp_path), *TEAM])
    step.apply(["ACME-1", "take", *TEAM])
    assert store.issue("s1")["description"] == DRAFT
    before = len(store.writes)
    step.apply(["ACME-1", "drop", *TEAM])
    assert store.writes[before:] == [
        ("set_issue_text", "s1", "Orders", MAP_TEXT),
        ("put_record", "s1", queue.DROPPED_DRAFT, "s1"),
    ]
    assert store.issue("s1")["description"] == MAP_TEXT
    gaps = approval.approval_gaps(store, "ACME", features.open_feature(store, "ACME"))
    assert not [gap for gap in gaps if gap.startswith("ACME-1: its draft")]
    written = list(store.writes)
    step.apply(["ACME-1", "drop", *TEAM])
    with pytest.raises(Refusal, match="ACME-1 took or dropped its draft already"):
        step.apply(["ACME-1", "--file", draft_file(tmp_path, "Outcome: another.\n"), *TEAM])
    with pytest.raises(Refusal, match="ACME-1 dropped its draft"):
        step.apply(["ACME-1", "take", *TEAM])
    assert store.writes == written


def test_drop_refuses_a_story_with_no_saved_draft():
    store = setup()
    written = list(store.writes)
    with pytest.raises(Refusal, match="ACME-1 has no saved draft to drop"):
        Draft(store, me=lambda: "viewer-1").apply(["ACME-1", "drop", *TEAM])
    assert store.writes == written


def test_context_prints_the_stub_the_contract_and_the_shape(capsys: pytest.CaptureFixture[str]):
    store = setup()
    Draft(store, me=lambda: "viewer-1").context(["ACME-1", *TEAM])
    out = capsys.readouterr().out
    assert "ACME-1 Orders" in out
    assert "Outcome: an order is placed." in out
    for name in ("Frame", "Contract", "Examples"):
        assert f"# {name}\n\nThe {name} of Alpha.\n" in out
    assert f"# Shape\n\n{sections.markdown(sample('Shape'))}\n" in out and "```" not in out
    assert out.index("# Examples") < out.index("never settled here")


def test_draft_context_names_the_hands_input_folder(hand_in, capsys: pytest.CaptureFixture[str]):
    store = setup()
    line = hand_in("ACME-1", "draft")
    Draft(store, me=lambda: "viewer-1").context(["ACME-1", *TEAM])
    assert capsys.readouterr().out.splitlines()[:2] == [line, inputs.COMMANDS]


def test_draft_refused_once_the_draft_is_taken(tmp_path: Path):
    store = setup()
    step = Draft(store, me=lambda: "viewer-1")
    step.apply(["ACME-1", "--file", draft_file(tmp_path), *TEAM])
    step.apply(["ACME-1", "take", *TEAM])
    written = list(store.writes)
    with pytest.raises(Refusal, match="ACME-1 took or dropped its draft already"):
        step.apply(["ACME-1", "--file", draft_file(tmp_path, "Outcome: another.\n"), *TEAM])
    assert store.writes == written


def test_a_long_feature_prints_what_was_approved_and_saves_the_whole_draft_context(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    store = setup()
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    planning.save_section(store, feature, "Examples", "A paid order of two ships.\n" * 1500, True)
    Draft(store, me=lambda: "viewer-1").context(["ACME-1", *TEAM])
    out = capsys.readouterr().out
    saved = tmp_path / launch.INPUT / "ACME-1-draft.md"
    assert len(out.encode("utf-8")) < spec.LIMIT
    assert "The Contract of Alpha." in out and str(saved) in out and "never settled here" not in out
    assert "never settled here" in saved.read_text() and "A paid order of two ships.\n" * 1500 in saved.read_text()


def test_a_long_frame_leaves_the_contract_and_the_stub_decisions_inline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    store = setup()
    expect(store, "s1", "orders", "Send receipts by email")
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    planning.save_section(store, feature, "Frame", "A line of the frame.\n" * 1500, True)
    Draft(store, me=lambda: "viewer-1").context(["ACME-1", *TEAM])
    out = capsys.readouterr().out
    assert len(out.encode("utf-8")) < spec.LIMIT
    assert "The Contract of Alpha." in out and "decisions: Send receipts by email" in out
    assert out.index("The Contract of Alpha.") < out.index("decisions: Send") < out.index("# Frame")
    assert "never settled here" not in out


def test_the_draft_context_shows_each_decision_item_in_the_persons_own_words(capsys: pytest.CaptureFixture[str]):
    store = setup()
    expect(store, "s1", "orders", "Send receipts by email")
    decided(store, "decision-item", "Send receipts by email", "Only when the buyer asks for one.", ["s1"])
    Draft(store, me=lambda: "viewer-1").context(["ACME-1", *TEAM])
    lines = capsys.readouterr().out.splitlines()
    assert "decisions: Send receipts by email: Only when the buyer asks for one." in lines
    assert f"decisions: Send receipts by email: {ITEM_DRAFT}" not in lines


def test_draft_context_json_prints_the_same_facts(capsys: pytest.CaptureFixture[str]):
    store = setup()
    expect(store, "s1", "orders", "Send receipts by email")
    stub = [r for r in store.records("s1") if r.kind == "stub"][0]
    data = {**stub.data, "unknowns": ["which carrier"], "new_here": ["the queue"]}
    store.put_record("s1", Record("stub", "orders", "1", "agent:stories", data))
    decided(store, "decision-item", "Send receipts by email", "Only when the buyer asks for one.", ["s1"])
    step = Draft(store, me=lambda: "viewer-1")
    step.context(["ACME-1", *TEAM])
    lines = capsys.readouterr().out.splitlines()
    step.context(["ACME-1", "--json", *TEAM])
    found = json.loads(capsys.readouterr().out)
    assert found["story"] == "ACME-1 Orders" and f"story: {found['story']}" in lines
    assert found["decisions"] == ["Send receipts by email: Only when the buyer asks for one."]
    assert [f"decisions: {d}" for d in found["decisions"]] == [x for x in lines if x.startswith("decisions: ")]
    assert found["unknowns"] == ["which carrier"] and "unknowns: which carrier" in lines
    assert found["new_here"] == ["the queue"] and "new_here: the queue" in lines
    assert found["description"] == "Outcome: an order is placed." and found["description"] in lines
    text = "\n".join(lines)
    contract = "# Contract\n\nThe Contract of Alpha.\n"
    assert found["contract"] == contract
    assert text.startswith(f"story: {found['story']}\n{contract}")
    assert found["planning"] in text and "# Frame" in found["planning"] and "# Examples" in found["planning"]
    holds = [x[2:] for x in lines[lines.index(found["contract"].splitlines()[-1]) :] if x.startswith("- ")]
    assert found["draft_holds"] == holds[-len(found["draft_holds"]) :]
    assert found["draft_holds"][0].startswith("Outcome:") and all(part in text for part in found["draft_holds"])
