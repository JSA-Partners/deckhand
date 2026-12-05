from __future__ import annotations

import json
from pathlib import Path

import pytest

from deckhand import answers, features, planning, sections, spikes, status, timebox
from deckhand.step import Refusal
from deckhand.steps.plan import Plan
from deckhand.store.local import default_path
from deckhand.store.state import LocalState
from tests.test_chores import opened_next
from tests.test_sections import SAMPLES
from tests.test_status import AT, FACTS
from tests.test_step_decide import P1, feature_store

KEY = "ACME"


def answered(store, body: str = "Yes, see [x.io](<http://x.io>) and a\\_b.") -> str:
    key = spikes.key(P1, "Does the queue keep order?")
    store.put_document(spikes.answer_id(P1, key), P1, "Spike: Does the queue keep order?", body)
    return key


def test_plan_context_lists_and_prints_answered_spikes(capsys: pytest.CaptureFixture[str]):
    store = feature_store()
    plan = Plan(store)
    plan.context(["--team-key", KEY])
    assert "answered spikes" not in capsys.readouterr().out
    key = answered(store)
    plan.context(["--team-key", KEY])
    assert capsys.readouterr().out.endswith(f"answered spikes:\n{key} Spike: Does the queue keep order?, unread\n")
    feature = features.open_feature(store, KEY)
    fact = {"fact": "The queue keeps order.", "verified_by": "Its spike ran it twice.", "spike": key}
    taken = sections.stamped(store, feature, {"facts": [fact]})
    planning.save_section(store, feature, "Facts", sections.render("Facts", taken), False)
    plan.context(["--team-key", KEY])
    assert capsys.readouterr().out.endswith(f"answered spikes:\n{key} Spike: Does the queue keep order?\n")
    plan.context(["spike", key, "--team-key", KEY])
    assert capsys.readouterr().out == "Yes, see x.io and a_b.\n"
    plan.context(["spike", "nope", "--team-key", KEY])
    assert capsys.readouterr().out == "no answered spike nope\n"


def test_a_section_still_prints_by_name(capsys: pytest.CaptureFixture[str]):
    store = feature_store()
    Plan(store).context(["Contract", "--team-key", KEY])
    assert capsys.readouterr().out == "POST /orders.\n"


def test_plan_context_approval_prints_the_screen(capsys: pytest.CaptureFixture[str]):
    store = feature_store()
    Plan(store).context(["approval", "--team-key", KEY])
    shown = capsys.readouterr().out
    assert shown.startswith("# Contract\n\nPOST /orders.\n\n# Examples\n\nnot written\n")
    assert "# Story map\n\n## ACME-1 One\n" in shown


def test_open_feature_uses_the_engines_me_for_a_hand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    store = feature_store()
    beta = opened_next(store)
    store.set_project_lead(P1, "viewer-1")
    store.set_project_lead(beta, "viewer-2")
    planning.save_section(store, features.load(store, store.project(beta)), "Contract", "POST /refunds.", False)
    with LocalState(tmp_path / "deckhand.db") as rows:
        status.put(rows, status.snapshot(AT, KEY, FACTS | {"me": "viewer-2"}, [], []))
    Plan(store).context(["Contract", "--team-key", KEY])
    assert capsys.readouterr().out == "POST /refunds.\n"


def test_only_the_owner_saves_a_section(tmp_path: Path):
    store = feature_store()
    store.set_project_lead(P1, "viewer-2")
    path = tmp_path / "contract.md"
    path.write_text("POST /refunds.")
    store.writes.clear()
    with pytest.raises(Refusal, match="^only viewer-2, who owns Alpha, plans it$"):
        Plan(store).apply(["Contract", "--file", str(path), "--team-key", KEY])
    assert store.writes == []


def test_plan_context_prints_the_shape_of_a_structured_section(capsys: pytest.CaptureFixture[str]):
    store = feature_store()
    Plan(store).context(["Facts", "--team-key", KEY])
    assert capsys.readouterr().out == (
        "the Facts section is empty\n"
        "Facts: a JSON object with these fields\n"
        f"  facts: {sections.SHAPES['Facts']['facts']}\n"
    )
    Plan(store).context(["Shape", "--team-key", KEY, "--json"])
    shown = json.loads(capsys.readouterr().out)
    assert (shown["text"], shown["shape"]) == (None, sections.SHAPES["Shape"])
    assert list(shown["shape"]) == ["flow", "unknowns", "ruled_out", "rejected", "notes"]


def test_a_markdown_file_for_facts_refuses(tmp_path: Path):
    store = feature_store()
    path = tmp_path / "facts.md"
    path.write_text("- the queue keeps order, read in the client source")
    store.writes.clear()
    with pytest.raises(Refusal, match="^Facts takes the JSON shape plan context Facts prints"):
        Plan(store).apply(["Facts", "--file", str(path), "--team-key", KEY])
    assert store.writes == []


def test_a_structured_section_is_saved_as_markdown_with_its_tail(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    store = feature_store()
    path = tmp_path / "facts.json"
    path.write_text(json.dumps(SAMPLES["Facts"]))
    Plan(store).apply(["Facts", "--file", str(path), "--team-key", KEY, "--drafted"])
    feature = features.open_feature(store, KEY)
    assert feature is not None
    saved = planning.section(store, feature, "Facts")
    assert saved == sections.render("Facts", SAMPLES["Facts"]).strip()
    assert planning.provenance(store, feature, "Facts") == planning.DRAFTED
    capsys.readouterr()
    Plan(store).context(["Facts", "--team-key", KEY])
    assert capsys.readouterr().out.startswith(f"{saved}\nFacts: a JSON object with these fields\n")


def test_a_fact_may_name_a_spike_this_machine_asked(tmp_path: Path):
    store = feature_store()
    key = spikes.key(P1, "Does the queue keep order?")
    facts = {"facts": [{"fact": "the queue keeps order", "verified_by": None, "spike": key}]}
    path = tmp_path / "facts.json"
    path.write_text(json.dumps(facts))
    store.writes.clear()
    with pytest.raises(Refusal, match=f"^Facts fact 1 names spike {key}, which was not asked"):
        Plan(store).apply(["Facts", "--file", str(path), "--team-key", KEY])
    assert store.writes == []
    question = spikes.question_path(answers.state_dir(), key)
    question.parent.mkdir(parents=True)
    question.write_text("Does the queue keep order?")
    Plan(store).apply(["Facts", "--file", str(path), "--team-key", KEY])
    assert len(store.writes) == 1


def test_plan_with_two_features_open_takes_the_project(capsys: pytest.CaptureFixture[str]):
    from tests.test_step_stories import P2, second_feature

    store = feature_store()
    second_feature(store)
    many = f"^more than one feature you plan is open: Beta \\({P2}\\), Alpha \\({P1}\\); pass --project ID$"
    with pytest.raises(Refusal, match=many):
        Plan(store).context(["Contract", "--team-key", KEY])
    capsys.readouterr()
    Plan(store).context(["Contract", "--team-key", KEY, "--project", P1])
    assert capsys.readouterr().out == "POST /orders.\n"


def test_plan_context_spike_finds_its_feature_by_the_key(capsys: pytest.CaptureFixture[str]):
    from tests.test_step_stories import second_feature

    store = feature_store()
    key = answered(store)
    path = spikes.question_path(answers.state_dir(), key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("Does the queue keep order?")
    second_feature(store)
    capsys.readouterr()
    Plan(store).context(["spike", key, "--team-key", KEY])
    assert capsys.readouterr().out == "Yes, see x.io and a_b.\n"


def test_plan_context_spike_finds_an_answer_asked_on_another_machine(capsys: pytest.CaptureFixture[str]):
    from tests.test_step_stories import second_feature

    store = feature_store()
    key = answered(store)
    second_feature(store)
    capsys.readouterr()
    Plan(store).context(["spike", key, "--team-key", KEY])
    assert capsys.readouterr().out == "Yes, see x.io and a_b.\n"


def test_plan_context_spike_honors_the_project(capsys: pytest.CaptureFixture[str]):
    from tests.test_step_stories import P2, second_feature

    store = feature_store()
    key = answered(store)
    second_feature(store)
    capsys.readouterr()
    Plan(store).context(["spike", key, "--team-key", KEY, "--project", P2])
    assert capsys.readouterr().out == f"no answered spike {key}\n"


def test_a_fact_resting_on_an_unanswered_spike_takes_no_verified_by(tmp_path: Path):
    store = feature_store()
    key = spikes.key(P1, "Does the queue keep order?")
    question = spikes.question_path(answers.state_dir(), key)
    question.parent.mkdir(parents=True)
    question.write_text("Does the queue keep order?")
    facts = {"facts": [{"fact": "the queue keeps order", "verified_by": "Its spike says so.", "spike": key}]}
    path = tmp_path / "facts.json"
    path.write_text(json.dumps(facts))
    store.writes.clear()
    with pytest.raises(Refusal, match=f"^Facts fact 1 rests on spike {key}, which has not answered;"):
        Plan(store).apply(["Facts", "--file", str(path), "--team-key", KEY])
    assert store.writes == []
    answered(store)
    Plan(store).apply(["Facts", "--file", str(path), "--team-key", KEY])
    assert planning.section(store, features.open_feature(store, KEY), "Facts") is not None


def test_a_fact_resting_on_a_stopped_spike_may_be_verified_another_way(tmp_path: Path):
    store = feature_store()
    key = spikes.key(P1, "Does the queue keep order?")
    question = spikes.question_path(answers.state_dir(), key)
    question.parent.mkdir(parents=True)
    question.write_text("Does the queue keep order?")
    with LocalState(default_path()) as rows:
        rows.put(timebox.ROW.format(key=key), timebox.row(30, AT) | {"stopped": True})
    facts = {"facts": [{"fact": "the queue keeps order", "verified_by": "Read queue.py.", "spike": key}]}
    path = tmp_path / "facts.json"
    path.write_text(json.dumps(facts))
    Plan(store).apply(["Facts", "--file", str(path), "--team-key", KEY])
    assert planning.section(store, features.open_feature(store, KEY), "Facts") is not None


def apply_facts(store, tmp_path: Path, key: str, verified_by: str | None) -> None:
    facts = {"facts": [{"fact": "the queue keeps order", "verified_by": verified_by, "spike": key}]}
    path = tmp_path / "facts.json"
    path.write_text(json.dumps(facts))
    Plan(store).apply(["Facts", "--file", str(path), "--team-key", KEY])


def test_a_spike_reads_as_read_once_facts_takes_its_answer_though_linear_keeps_the_facts_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    store = feature_store()
    key = spikes.key(P1, "Does the queue keep order?")
    question = spikes.question_path(answers.state_dir(), key)
    question.parent.mkdir(parents=True)
    question.write_text("Does the queue keep order?")
    apply_facts(store, tmp_path, key, None)
    answered(store)
    feature = features.open_feature(store, KEY)
    assert sections.unread(store, feature) == {key}
    apply_facts(store, tmp_path, key, "Its spike ran it twice.")
    assert sections.unread(store, feature) == set()
    store.writes.clear()
    apply_facts(store, tmp_path, key, "Its spike ran it twice.")
    assert store.writes == []
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path / "another-machine"))
    assert sections.unread(store, feature) == set()


def test_an_answer_rewritten_after_facts_took_it_reads_as_unread_until_facts_is_saved_again(tmp_path: Path):
    store = feature_store()
    key = answered(store)
    apply_facts(store, tmp_path, key, "Its spike ran it twice.")
    feature = features.open_feature(store, KEY)
    assert sections.unread(store, feature) == set()
    answered(store, "No, it reorders under load.")
    assert sections.unread(store, feature) == {key}
    apply_facts(store, tmp_path, key, "Its spike ran it twice.")
    assert sections.unread(store, feature) == set()


def test_a_read_stamp_sent_with_facts_is_replaced_by_the_one_deckhand_takes(tmp_path: Path):
    store = feature_store()
    key = answered(store)
    fact = {"fact": "the queue keeps order", "verified_by": "Its spike ran it twice.", "spike": key}
    path = tmp_path / "facts.json"
    path.write_text(json.dumps({"facts": [fact], sections.READ: {key: "forged", "other": "forged"}}))
    Plan(store).apply(["Facts", "--file", str(path), "--team-key", KEY])
    feature = features.open_feature(store, KEY)
    held = sections.data(planning.section(store, feature, "Facts"))
    assert set(held[sections.READ]) == {key} and held[sections.READ][key] != "forged"
    assert sections.unread(store, feature) == set()
