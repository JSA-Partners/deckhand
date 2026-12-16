from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from deckhand import (
    answers,
    approval,
    asks,
    chores,
    clock,
    close,
    crew,
    cuts,
    deadline,
    decisions,
    dialogs,
    features,
    fleet,
    implplan,
    learning,
    ops,
    planning,
    queue,
    review,
    settings,
    signoff,
    spec,
    spikes,
    stalls,
    versions,
    wakes,
    watch,
)
from deckhand.credentials import Credentials
from deckhand.features import FEATURE_LABEL
from deckhand.linear.client import LinearError
from deckhand.ops import create_id
from deckhand.records import HAND, Record, content_hash, iso
from deckhand.step import Refusal
from deckhand.steps.after import After
from deckhand.steps.decide import UNTIMED, Decide
from deckhand.steps.stories import map_records
from deckhand.store import Store
from deckhand.store import open as store_open
from deckhand.store.fake import FakeStore, WriteFailed
from deckhand.store.local import default_path
from deckhand.store.state import LocalState
from tests.shell import Shell
from tests.test_chores import released as chores_released
from tests.test_clock import budgeted
from tests.test_clock import started as clocked
from tests.test_feature_approval import approve_everything, mapped, reviewed, setup, taken
from tests.test_implplan import manifest
from tests.test_queue import alpha, started
from tests.test_sections import sample
from tests.test_step_review import CHOICE
from tests.times import without_times

P1 = create_id("ACME:Alpha", "feature")

TEAM = ["--team-key", "ACME"]
STARTED = datetime(2026, 11, 30, 9, 15, tzinfo=UTC)


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path / "state"))
    return tmp_path / "state"


def feature_store() -> FakeStore:
    store = FakeStore()
    store.create_project(P1, "ACME", "Alpha", "", [FEATURE_LABEL])
    store.set_project_dates(P1, "2026-11-16", "2026-11-23")
    clocked(store, "2026-11-16T00:00:00Z", P1)
    store.create_issue("s1", "ACME", "One", "Outcome.", P1, [])
    store.create_issue("s2", "ACME", "Two", "Outcome.", P1, [])
    store.create_issue("x1", "ACME", "Elsewhere", "", None, [])
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    planning.save_section(store, feature, "Contract", "POST /orders.", False)
    return store


def released(store: FakeStore) -> FakeStore:
    for story in ("s1", "s2"):
        store.set_issue_state(story, "Done")
    beta = create_id("ACME:Beta", "feature")
    store.create_project(beta, "ACME", "Beta", "", [FEATURE_LABEL])
    store.set_project_dates(beta, "2026-11-23", "2026-11-30")
    clocked(store, "2026-11-23T00:00:00Z", beta)
    store.create_issue("s3", "ACME", "Three", "Outcome.", beta, [])
    return store


def record_answer(state: Path, asked: dict, answer: str) -> None:
    nonce = decisions.asked(asked["question"], state)[0].nonce
    answers.bind(f"toolu_{nonce}", nonce, state)
    answers.record(
        {
            "session_id": "sess",
            "tool_use_id": f"toolu_{nonce}",
            "tool_response": {
                "questions": [asked],
                "answers": {asked["question"]: answer},
            },
        },
        state,
    )


def test_pending_question_round_trips_through_context_and_apply(state: Path, capsys):
    store = approved_ready()
    store.create_issue("x1", "ACME", "Elsewhere", "", None, [])
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    version = versions.version_for(store, feature, "feature-approval", P1)
    step = Decide(store)
    step.context(["feature-approval", P1, *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    nonce = shown["nonce"]
    asked = shown["tool_input"]["questions"][0]
    assert asked["header"] == "Approve"
    answers.bind(f"toolu_{nonce}", nonce, state)
    answers.record(
        {
            "session_id": "sess",
            "tool_use_id": f"toolu_{nonce}",
            "tool_response": {
                "questions": [asked],
                "answers": {asked["question"]: "Approve"},
            },
        },
        state,
    )
    step.apply([nonce, *TEAM])
    [record] = [r for r in store.records("s1") if r.kind == "feature-approval"]
    assert (record.version, record.author) == (version, "person:sess")
    assert record.data["by"] == "viewer-1"
    assert store.records("x1") == []
    assert not decisions.pending_path(nonce, state).exists()


def algorithm(store: FakeStore, story: str) -> FakeStore:
    for found in map_records(story, {"tier": "data_rule", "algorithm": True}):
        ops.ensure_record(store, story, found)
    return store


def test_story_decision_pins_the_story_by_reference(state: Path, capsys):
    store = algorithm(feature_store(), "s2")
    Decide(store).context(["lean", "ACME-2", *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    record_answer(state, shown["tool_input"]["questions"][0], "Prove it in Lean")
    Decide(store).apply([shown["nonce"], *TEAM])
    [record] = [r for r in store.records("s2") if r.kind == "lean"]
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    assert (record.kind, record.subject) == ("lean", "s2")
    assert record.version == versions.version_for(store, feature, "lean", "s2")
    assert store.records("s1") == []


def test_not_needed_on_an_algorithm_story_is_recorded_through_decide(state: Path, capsys):
    store = algorithm(feature_store(), "s2")
    Decide(store).context(["lean", "ACME-2", *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    asked = shown["tool_input"]["questions"][0]
    assert [o["label"] for o in asked["options"]] == ["Prove in Lean", "Not needed"]
    record_answer(state, asked, "Not needed")
    Decide(store).apply([shown["nonce"], *TEAM])
    [record] = [r for r in store.records("s2") if r.kind == "lean"]
    assert (record.version, record.data["answer"]) == (versions.lean_version(store.records("s2"), "s2"), "Not needed")
    assert versions.lean(store.records("s2"), "s2") is False


def mapped_item(store: FakeStore, draft: str = "'Bonjour'", stories: tuple[str, ...] = ("s1",)) -> None:
    item = {"item": "Greeting wording", "draft": draft, "ask": "Greet people in French?", "name": "Greeting"}
    data = {"unknowns": [], "new_here": [], "decisions": [item | {"why": "The shop is in Lyon."}]}
    for story in stories:
        store.put_record(story, Record("stub", "greeting", "1", versions.MAP_AUTHOR, data))


def ask_item(store: FakeStore, capsys, answer: str, state: Path) -> None:
    Decide(store).context(["decision-item", "Greeting wording", "--story", "ACME-1", *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    asked = shown["tool_input"]["questions"][0]
    assert asked["question"] == "Greet people in French?"
    assert [o["label"] for o in asked["options"]] == ["Yes (Recommended)", "Change"]
    assert asked["options"][0]["description"] == "The shop is in Lyon."
    record_answer(state, asked, answer)
    Decide(store).apply([shown["nonce"], *TEAM])


def test_yes_records_the_draft_with_a_version_that_covers_it(state: Path, capsys):
    store = feature_store()
    mapped_item(store)
    ask_item(store, capsys, "Yes", state)
    [record] = [r for r in store.records("s1") if r.kind == "decision-item"]
    assert (record.subject, record.version) == (
        versions.item_subject("Greeting wording"),
        versions.item_version("Greeting wording", "'Bonjour'"),
    )
    assert (record.data["answer"], record.data["item"]) == ("'Bonjour'", "Greeting wording")


def test_own_words_are_what_the_hand_receives(state: Path, capsys):
    store = feature_store()
    mapped_item(store)
    ask_item(store, capsys, "'Salut'", state)
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    found = spec.gather(store, feature, features.story(store, feature, "ACME-1"))
    assert found.decisions == [{"item": "Greeting wording", "answer": "'Salut'", "note": None}]
    assert "- Greeting wording: 'Salut'" in spec.text(found)
    assert "Change" not in spec.text(found)


def test_yes_hands_the_draft_to_the_hand(state: Path, capsys):
    store = feature_store()
    mapped_item(store)
    ask_item(store, capsys, "Yes", state)
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    shown = spec.text(spec.gather(store, feature, features.story(store, feature, "ACME-1")))
    assert "# Decisions\n\n- Greeting wording: 'Bonjour'\n" in shown


def test_approval_drops_the_hold(state: Path, capsys):
    store = approved_ready()
    with LocalState(default_path()) as rows:
        rows.put(watch.HOLD, {})
    asked_approval(store, capsys, state, "Change")
    with LocalState(default_path()) as rows:
        assert rows.get(watch.HOLD) is not None
    asked_approval(store, capsys, state, "Approve")
    with LocalState(default_path()) as rows:
        assert rows.get(watch.HOLD) is None


def approved_ready() -> FakeStore:
    store = setup()
    for story in ("s1", "s2"):
        mapped(store, story)
    reviewed(store)
    return store


def asked_approval(store: FakeStore, capsys, state: Path, answer: str) -> None:
    Decide(store).context(["feature-approval", P1, *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    asked = shown["tool_input"]["questions"][0]
    assert [o["label"] for o in asked["options"]] == ["Approve", "Change"]
    record_answer(state, asked, answer)
    Decide(store).apply([shown["nonce"], *TEAM])
    capsys.readouterr()


def test_a_bare_change_records_nothing_and_the_item_is_asked_again(state: Path, capsys):
    store = feature_store()
    mapped_item(store)
    store.writes.clear()
    ask_item(store, capsys, "Change", state)
    assert without_times(store.writes) == []
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    assert approval.approval_gaps(store, "ACME", feature)[-1:] != []
    assert "ACME-1: decision item Greeting wording is not decided" in approval.approval_gaps(store, "ACME", feature)


def test_a_changed_draft_is_asked_again(state: Path, capsys):
    store = feature_store()
    mapped_item(store)
    ask_item(store, capsys, "Yes", state)
    gap = "ACME-1: decision item Greeting wording is not decided"
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    assert gap not in approval.approval_gaps(store, "ACME", feature)
    mapped_item(store, "'Salut'")
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    assert gap in approval.approval_gaps(store, "ACME", feature)


def test_an_item_outside_the_map_or_with_two_drafts_is_refused(state: Path):
    store = feature_store()
    mapped_item(store)
    with pytest.raises(Refusal, match="not a decision item of the story map"):
        Decide(store).context(["decision-item", "Other", "--story", "ACME-1", *TEAM])
    mapped_item(store, "'Salut'", ("s2",))
    with pytest.raises(Refusal, match="one draft for every --story"):
        Decide(store).context(["decision-item", "Greeting wording", "--story", "ACME-1", "--story", "ACME-2", *TEAM])


def test_lean_refuses_a_story_the_map_does_not_mark_algorithm(state: Path):
    store = feature_store()
    for found in map_records("s2", {"tier": "data_rule"}):
        ops.ensure_record(store, "s2", found)
    with pytest.raises(Refusal) as refused:
        Decide(store).context(["lean", "ACME-2", *TEAM])
    assert refused.value.rule == "ACME-2 is not marked algorithm in the story map"
    assert not (state / decisions.PENDING).exists()


@pytest.mark.parametrize(
    "args,match",
    [
        (["feature-approval", "p9"], "^p9 is not a feature of ACME$"),
        (["feature-approval", P1, "--story", "s1"], "--story applies only to decision-item"),
        (["lean", "ACME-3"], "^ACME-3 is not a story of any feature of ACME$"),
        (["decision-item", "Keep it"], "decision-item needs at least one --story"),
        (["feature-approval", P1, "--version", "v1"], "unknown argument --version"),
    ],
)
def test_context_refuses_what_it_cannot_pin(state: Path, args: list[str], match: str):
    with pytest.raises(Refusal, match=match):
        Decide(feature_store()).context([*args, *TEAM])


def test_apply_without_pending_refuses(state: Path):
    with pytest.raises(Refusal, match="no pending question"):
        Decide(FakeStore()).apply(["deadbeef", *TEAM])


def test_questions_show_identifiers_titles_and_the_feature_name(state: Path, capsys):
    store = approved_ready()
    Decide(store).context(["feature-approval", P1, *TEAM, "--json"])
    text = json.loads(capsys.readouterr().out)["tool_input"]["questions"][0]["question"]
    assert text == "Approve Alpha: 2 stories in widgets?"
    Decide(algorithm(store, "s2")).context(["lean", "ACME-2", *TEAM, "--json"])
    printed = json.loads(capsys.readouterr().out)
    shown = printed["tool_input"]["questions"][0]
    assert shown["question"] == "Prove the algorithm of ACME-2 in Lean?"
    assert printed["chat"] == ["ACME-2 Receipts"]
    assert all("s2" not in option["description"] for option in shown["options"])


class Connected(Exception):
    pass


def roles_connected(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    roles: list[str] = []

    def connect(credentials: object, role: str, meter: object) -> None:
        roles.append(role)
        raise Connected

    monkeypatch.setattr(Credentials, "load", classmethod(lambda cls, path: object()))
    monkeypatch.setattr(store_open, "connect", connect)
    return roles


def test_decide_writes_as_person(state: Path, monkeypatch: pytest.MonkeyPatch):
    roles = roles_connected(monkeypatch)
    with pytest.raises(Connected):
        Decide().context(["lean", "ACME-1", *TEAM])
    assert roles == ["person"]


def test_a_question_from_a_released_story_is_decided(state: Path, capsys: pytest.CaptureFixture[str]):
    store = released(feature_store())
    found = asks.parse_question(json.dumps({"question": "Drop it?", "options": ["Yes", "No"], "why": "Done."}))
    store.put_record("s1", asks.question_record("s1", found))
    capsys.readouterr()
    Decide(store).context(["question", asks.question_id("Drop it?"), "--story", "ACME-1", *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    assert [o["label"] for o in shown["tool_input"]["questions"][0]["options"]] == ["Yes", "No"]


def test_a_hand_never_opens_a_decision(state: Path, monkeypatch: pytest.MonkeyPatch):
    store = feature_store()
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    with pytest.raises(Refusal, match="a hand never decides"):
        Decide(store).context(["lean", "ACME-1", *TEAM])
    assert not (state / decisions.PENDING).exists()


def test_a_stalled_item_asks_through_decide(state: Path, capsys: pytest.CaptureFixture[str]):
    store = alpha()
    started(store, "s1")
    [start] = [r for r in store.records("s1") if r.kind == asks.HAND_START]
    capsys.readouterr()
    Decide(store).context(["stalled", "ACME-1", *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    asked = shown["tool_input"]["questions"][0]
    assert asked["question"] == "Restart the hand of ACME-1, which has written nothing since it started?"
    assert [o["label"] for o in asked["options"]] == ["Restart", "Leave it stopped"]
    record_answer(state, asked, "Leave it stopped")
    Decide(store).apply([shown["nonce"], *TEAM])
    [record] = [r for r in store.records("s1") if r.kind == stalls.STALLED]
    assert (record.subject, record.version, record.author) == ("s1", start.at, "person:sess")
    assert record.data["answer"] == "Leave it stopped"
    with pytest.raises(Refusal, match="ACME-2 has no hand started"):
        Decide(store).context(["stalled", "ACME-2", *TEAM, "--json"])


def test_a_hand_left_stopped_is_restarted_by_asking_again(state: Path, capsys: pytest.CaptureFixture[str]):
    store = alpha()
    started(store, "s1")
    [start] = [r for r in store.records("s1") if r.kind == asks.HAND_START]
    capsys.readouterr()
    Decide(store).apply([asked_as(store, capsys, state, ["stalled", "ACME-1"], stalls.LEAVE), *TEAM])
    capsys.readouterr()
    nonce = asked_as(store, capsys, state, ["stalled", "ACME-1"], stalls.RESTART)
    store.writes.clear()
    Decide(store).apply([nonce, *TEAM])
    assert without_times(store.writes) == [("put_record", "s1", stalls.STALLED, "s1")]
    [record] = [r for r in store.records("s1") if r.kind == stalls.STALLED]
    assert (record.version, record.data["answer"]) == (start.at, stalls.RESTART)
    assert stalls.stall_answer(store.records("s1"), "story") == stalls.RESTART
    with pytest.raises(Refusal, match="already settled"):
        Decide(store).context(["stalled", "ACME-1", *TEAM, "--json"])


def test_a_draft_dropped_by_leaving_its_hand_stopped_is_not_reopened(state: Path, capsys):
    from tests.test_crew import owned
    from tests.test_drafts import added, claimed

    store = owned()
    added(store)
    claimed(store, "viewer-1", queue.DRAFT_HAND)
    started(store, "s3", queue.DRAFT_HAND)
    capsys.readouterr()
    Decide(store).apply([asked_as(store, capsys, state, ["stalled", "ACME-3"], stalls.LEAVE), *TEAM])
    store.writes.clear()
    with pytest.raises(Refusal, match="ACME-3 dropped its draft when its hand was left stopped"):
        Decide(store).context(["stalled", "ACME-3", *TEAM, "--json"])
    assert store.writes == []


def test_leaving_a_stalled_draft_hand_drops_its_draft_on_every_machine(state: Path, capsys):
    from tests.test_crew import owned
    from tests.test_drafts import added, claimed, plain

    store = owned()
    other = added(store)
    claimed(store, "viewer-1", queue.DRAFT_HAND)
    started(store, "s3", queue.DRAFT_HAND)
    assert plain(store) == plain(other) == ["ACME-3: its draft is being written"]
    [start] = [r for r in store.records("s3") if r.kind == asks.HAND_START]
    nonce = asked_as(store, capsys, state, ["stalled", "ACME-3"], "Leave it stopped")
    store.writes.clear()
    Decide(store).apply([nonce, *TEAM])
    assert without_times(store.writes) == [
        ("put_record", "s3", stalls.STALLED, "s3"),
        ("put_record", "s3", queue.DROPPED_DRAFT, "s3"),
    ]
    assert [r.version for r in other.records("s3") if r.kind == queue.DROPPED_DRAFT] == [start.at]
    assert plain(store) == plain(other) == []


@pytest.mark.parametrize("kind", ["stalled", "config-edit"])
def test_a_released_story_is_decided_for_its_stalled_hand_and_its_config_edit(state: Path, capsys, kind: str):
    store = released(feature_store())
    store.put_record("s1", Record(asks.HAND_START, "s1", "v1", HAND, {"kind": "story", "session": "hand"}))
    edit = asks.parse_edit(json.dumps({"path": ".claude/settings.json", "change": "allow npm", "why": "tests"}))
    store.put_record("s1", asks.edit_record("s1", edit))
    [request] = [r for r in store.records("s1") if r.kind == asks.EDIT_REQUEST]
    args = ["--item", request.subject.rpartition(":")[2]] if kind == asks.EDIT else []
    answer = "Done" if kind == asks.EDIT else "Restart"
    capsys.readouterr()
    Decide(store).context([kind, "ACME-1", *args, *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    record_answer(state, shown["tool_input"]["questions"][0], answer)
    Decide(store).apply([shown["nonce"], *TEAM])
    [record] = [r for r in store.records("s1") if r.kind == kind]
    assert record.data["answer"] == answer


def test_a_branch_cap_question_needs_no_worktree_head(state: Path, capsys: pytest.CaptureFixture[str]):
    store = feature_store()
    p1 = {"lens": "correctness", "severity": "P1", "path": "a.py", "line": 1, "summary": "A hole."}
    found = review.parse_findings(json.dumps([p1 | {"fix": "Fill it.", "evidence": "a.py:1", "confidence": 0.9}]))
    for n in (1, 2, 3):
        plan = review.RoundPlan(n, scoped=n > 1, base_hash="")
        store.put_record("s1", review.round_record("s1", "branch", plan, f"hash{n}", found, f"c{n}"))
    latest = review.last(review.rounds_of(store.records("s1"), "s1:branch"))
    Decide(store).context(["review-cap", "ACME-1", "--stage", "branch", *TEAM, "--json"])
    nonce = json.loads(capsys.readouterr().out)["nonce"]
    assert decisions.load_pending(nonce, answers.state_dir()).version == review.cap_version(latest)


def test_review_cap_context_takes_the_feature_stage(state: Path, capsys: pytest.CaptureFixture[str]):
    store = feature_store()
    p1 = {"lens": "correctness", "severity": "P1", "path": "Contract", "line": 1, "summary": "A hole."}
    found = review.parse_findings(json.dumps([p1 | {"fix": "Fill it.", "evidence": "Contract", "confidence": 0.9}]))
    for n in (1, 2, 3):
        plan = review.RoundPlan(n, scoped=n > 1, base_hash="")
        for story in ("s1", "s2"):
            store.put_record(story, review.round_record(P1, "feature", plan, f"hash{n}", found))
    Decide(store).context(["review-cap", P1, "--stage", "feature", *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    asked = shown["tool_input"]["questions"][0]
    assert asked["question"] == "3 review rounds left a P1 open on Alpha: go on to approval?"
    assert shown["chat"][-1].startswith("3 rounds left a P1 open; 1 P1 open at ")
    assert [o["label"] for o in asked["options"]] == [review.PROCEED, review.REWORK]
    record_answer(state, asked, review.REWORK)
    Decide(store).apply([shown["nonce"], *TEAM])
    for story in ("s1", "s2"):
        [record] = [r for r in store.records(story) if r.kind == review.CAP_DECISION]
        assert record.data["answer"] == review.REWORK
    assert review.counted(store.records("s1"), f"{P1}:feature") == ([], 3)


def test_decide_apply_makes_no_linear_write_for_a_mirror(state: Path, capsys):
    store = approved_ready()
    Decide(store).context(["feature-approval", P1, *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    record_answer(state, shown["tool_input"]["questions"][0], "Approve")
    store.writes.clear()
    Decide(store).apply([shown["nonce"], *TEAM])
    assert without_times(store.writes) == [("put_record", "s1", "feature-approval", P1)]
    [record] = [r for r in store.records("s1") if r.kind == "feature-approval"]
    assert (record.data["by"], record.data["name"]) == ("viewer-1", "viewer-1")


def test_approval_is_written_once_on_the_anchor(state: Path, capsys):
    store = approved_ready()
    store.relate("s2", "s1")
    reviewed(store)
    Decide(store).context(["feature-approval", P1, *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    record_answer(state, shown["tool_input"]["questions"][0], "Approve")
    store.writes.clear()
    Decide(store).apply([shown["nonce"], *TEAM])
    assert without_times(store.writes) == [("put_record", "s2", "feature-approval", P1)]
    assert [r for r in store.records("s1") if r.kind == "feature-approval"] == []
    assert capsys.readouterr().out == f"done: recorded feature-approval for {P1} on ACME-2 Receipts\n"
    feature = features.open_feature(store, "ACME")
    assert feature is not None and (features.phase(feature), feature.reapproval_due) == (features.Phase.BUILDING, False)


def test_make_it_a_story_opens_a_parked_feature_named_for_the_chore(state: Path, capsys):
    text = "Run every test under tests/ on main"
    store = setup()
    approve_everything(store)
    store.put_record("s1", Record(implplan.PURPOSE, "s1", "p1", "agent:implplan", manifest(after_merge=[text])))
    store.set_issue_state("s1", "Done")
    store.assign("s1", store.viewer()["id"])
    After(store).apply(["ACME-1", "person", "1", "--why", "it needs main", *TEAM])
    before = features.open_feature(store, "ACME")
    assert before is not None
    version = versions.feature_version(store, before)
    capsys.readouterr()
    Decide(store).context(["after-merge", "ACME-1", "--item", "1", *TEAM, "--json"])
    asked = json.loads(capsys.readouterr().out)
    question = asked["tool_input"]["questions"][0]
    assert question["question"] == "Is after-merge item 1 of ACME-1 done?"
    record_answer(state, question, "Make a story")
    store.fail_after_write(len(store.writes) + 1)
    with pytest.raises(WriteFailed):
        Decide(store).apply([asked["nonce"], *TEAM])
    Decide(store).apply([asked["nonce"], *TEAM])
    id = create_id("ACME:chore:s1:1", features.PURPOSE)
    assert store.writes.count(("create_project", id)) == 1
    made = store.project(id)
    assert made is not None
    assert (made["name"], made["start_date"], made["target_date"]) == (f"Chore: {text}", None, None)
    assert made["labels"] == [FEATURE_LABEL]
    assert all(part in made["description"] for part in (text, "ACME-1", "it needs main"))
    [decided] = [r for r in store.records("s1") if r.kind == chores.AFTER]
    assert (decided.data["answer"], decided.data["project"]) == ("Make it a story", id)
    after = features.open_feature(store, "ACME")
    assert after is not None and after.project["id"] == P1
    assert versions.feature_version(store, after) == version
    assert [p["id"] for p in features.parked(store, "ACME")] == [id]


class Logged(FakeStore):
    def __init__(self) -> None:
        super().__init__()
        self.log: list[str] = []

    def project(self, id: str) -> dict | None:
        self.log.append("project")
        return super().project(id)

    def project_issues(self, project: str) -> list[dict]:
        self.log.append("project_issues")
        return super().project_issues(project)

    def delete_project(self, id: str) -> None:
        self.log.append("delete_project")
        super().delete_project(id)

    def put_record(self, issue: str, record: Record) -> int:
        if record.kind == chores.AFTER:
            self.log.append("record")
        return super().put_record(issue, record)


def made_story_dropped(state: Path, capsys) -> tuple[Logged, str]:
    text = "Run every test under tests/ on main"
    store = setup(Logged())
    approve_everything(store)
    store.put_record("s1", Record(implplan.PURPOSE, "s1", "p1", "agent:implplan", manifest(after_merge=[text])))
    store.set_issue_state("s1", "Done")
    store.assign("s1", store.viewer()["id"])
    After(store).apply(["ACME-1", "person", "1", "--why", "it needs main", *TEAM])
    story = store.issue("s1")
    assert story is not None
    id = chores.make_story(store, "ACME", story, 1, text, "it needs main")
    capsys.readouterr()
    Decide(store).context(["after-merge", "ACME-1", "--item", "1", *TEAM, "--json"])
    asked = json.loads(capsys.readouterr().out)
    record_answer(state, asked["tool_input"]["questions"][0], "the main run covers it")
    store.log.clear()
    Decide(store).apply([asked["nonce"], *TEAM])
    return store, id


def test_a_drop_after_a_made_story_deletes_the_empty_parked_feature(state: Path, capsys):
    store, id = made_story_dropped(state, capsys)
    assert store.log == ["project", "project_issues", "delete_project", "record"]
    assert store.project(id) is None


def test_a_drop_keeps_a_made_story_that_has_issues(state: Path, capsys):
    store = Logged()
    id = create_id("ACME:chore:s1:1", features.PURPOSE)
    store.create_project(id, "ACME", "Chore: Run tests", "x")
    store.create_issue("c1", "ACME", "Planned", "x", id, [])
    chores.unmake_story(store, "ACME", {"id": "s1"}, 1)
    assert store.log == ["project", "project_issues"]
    assert store.project(id) is not None


def prompting_spike() -> None:
    with LocalState(default_path()) as rows:
        rows.want("spike-k1", "k1", "", "spike", "/w/.worktrees/spike-k1")
        rows.adopt("spike-k1", "1c8696c0", "sid-1")


def ask_prompt(capsys: pytest.CaptureFixture[str]) -> dict:
    capsys.readouterr()
    Decide(FakeStore()).context(["prompt", "1c8696c0", "--json"])
    return json.loads(capsys.readouterr().out)


def test_a_hands_prompt_opens_its_session_once_and_never_copies_it(
    state: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    prompting_spike()
    monkeypatch.setenv("KITTY_LISTEN_ON", "unix:/tmp/kitty-7")
    monkeypatch.setattr(shutil, "which", lambda name, path=None: f"/usr/bin/{name}")
    shell = Shell()
    for said in ("opened in a new tab: claude attach 1c8696c0", "claude attach 1c8696c0"):
        capsys.readouterr()
        Decide(FakeStore(), runner=shell).context(["prompt", "1c8696c0", "--json"])
        assert json.loads(capsys.readouterr().out)["chat"][-1] == said
    assert [argv[-3:] for argv, _ in shell.calls] == [["claude", "attach", "1c8696c0"]]
    with LocalState(default_path()) as rows:
        rows.want("spike-k2", "k2", "", "spike", "/w/.worktrees/spike-k2")
        rows.adopt("spike-k2", "2d9797d1", "sid-2")
    Decide(FakeStore(), runner=shell).context(["prompt", "2d9797d1", "--json"])
    assert [argv[-1] for argv, _ in shell.calls] == ["1c8696c0", "2d9797d1"]


def test_done_on_a_hands_prompt_is_recorded_for_the_engine_with_no_open_feature(state: Path, capsys):
    prompting_spike()
    shown = ask_prompt(capsys)
    asked = shown["tool_input"]["questions"][0]
    assert asked["question"] == "Answered the permission prompt of the unnamed spike?"
    assert shown["chat"][-1] == "claude attach 1c8696c0"
    assert [o["label"] for o in asked["options"]] == ["Done", "Later"]
    record_answer(state, asked, "Done")
    Decide(FakeStore()).apply([shown["nonce"]])
    found = answers.find(shown["nonce"], asked["question"], state)
    assert found is not None
    with LocalState(default_path()) as rows:
        assert rows.keyed(wakes.PROMPTED) == {
            "prompted:spike-k1": {"short": "1c8696c0", "at": iso(int(found.at * 1000))}
        }
    assert not decisions.pending_path(shown["nonce"], state).exists()


class LinearDown(FakeStore):
    def viewer(self) -> dict:
        raise LinearError("NETWORK", "Linear could not be reached")

    def put_record(self, issue: str, record: Record) -> int:
        raise LinearError("NETWORK", "Linear could not be reached")


def test_done_on_a_hands_prompt_reaches_the_engine_while_linear_is_down(state: Path, capsys):
    prompting_spike()
    shown = ask_prompt(capsys)
    record_answer(state, shown["tool_input"]["questions"][0], "Done")
    Decide(LinearDown()).apply([shown["nonce"]])
    with LocalState(default_path()) as rows:
        assert list(rows.keyed(wakes.PROMPTED)) == ["prompted:spike-k1"]
    assert not decisions.pending_path(shown["nonce"], state).exists()
    assert capsys.readouterr().out.splitlines()[-1] == UNTIMED


class Unreachable(Decide):
    def _store_for_run(self) -> Store:
        raise LinearError("NETWORK", "Linear could not be reached")


def test_done_on_a_hands_prompt_reaches_the_engine_when_the_store_cannot_open(state: Path, capsys):
    prompting_spike()
    shown = ask_prompt(capsys)
    record_answer(state, shown["tool_input"]["questions"][0], "Done")
    Unreachable(LinearDown()).apply([shown["nonce"]])
    with LocalState(default_path()) as rows:
        assert list(rows.keyed(wakes.PROMPTED)) == ["prompted:spike-k1"]
    assert capsys.readouterr().out.splitlines()[-1] == UNTIMED


def test_later_on_a_hands_prompt_puts_it_off_and_wakes_nothing(state: Path, capsys):
    prompting_spike()
    shown = ask_prompt(capsys)
    asked = shown["tool_input"]["questions"][0]
    record_answer(state, asked, "Later")
    Decide(FakeStore()).apply([shown["nonce"]])
    found = answers.find(shown["nonce"], asked["question"], state)
    assert found is not None
    with LocalState(default_path()) as rows:
        assert rows.keyed(wakes.PROMPTED) == {}
        assert rows.keyed(fleet.LATER) == {"later:1c8696c0": {"at": iso(int(found.at * 1000))}}
    assert not decisions.pending_path(shown["nonce"], state).exists()
    later = dialogs.DESCRIPTIONS[queue.PROMPT][-1]
    assert f"say once: {later}" in capsys.readouterr().out.splitlines()


# A prompt put off has its own rule: it waits on its hand, not on the person's next message.
def test_every_later_says_the_one_rule_the_captain_keeps():
    kinds = [k for k in dialogs.OPTIONS if k in dialogs.DESCRIPTIONS and k != queue.PROMPT]
    held = [(dialogs.OPTIONS[k], dialogs.DESCRIPTIONS[k]) for k in kinds]
    shown = [dict(zip(o, d, strict=True))[signoff.LATER] for o, d in held if signoff.LATER in o]
    shown.append(dict(zip(dialogs.CUSTOMER_OPTIONS, dialogs.CUSTOMER_DESCRIPTIONS, strict=True))[signoff.LATER])
    assert shown and set(shown) == {signoff.AGAIN}


def test_a_prompt_for_a_session_no_hand_runs_refuses_and_asks_nothing(state: Path):
    prompting_spike()
    with pytest.raises(Refusal, match="no hand runs as session 0000aaaa"):
        Decide(FakeStore()).context(["prompt", "0000aaaa", "--json"])
    assert not (state / decisions.PENDING).exists()


BEA = "viewer-2"


def asked_as(store: FakeStore, capsys, state: Path, args: list[str], answer: str) -> str:
    Decide(store).context([*args, *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    record_answer(state, shown["tool_input"]["questions"][0], answer)
    return shown["nonce"]


CY = "viewer-3"


def crewed() -> tuple[FakeStore, FakeStore]:
    from tests.test_crew import joined

    store = approved_ready()
    approve_everything(store)
    store.set_project_lead(P1, "viewer-1")
    joined(store, BEA)
    return store, store.operator(BEA, "Bea")


def reviewed_on_the_owners_machine(store: FakeStore, tmp_path: Path) -> None:
    from deckhand.steps.review import FeatureReview
    from tests.test_step_review import record_round

    record_round(FeatureReview(store), tmp_path)


def approved_by_bea(store: FakeStore, other: FakeStore, state: Path, capsys) -> None:
    from tests.test_feature_items import lines

    assert lines(other, BEA) == lines(store, "viewer-1") == [[queue.REAPPROVE]]
    capsys.readouterr()
    nonce = asked_as(other, capsys, state, ["feature-approval", P1], "Approve")
    other.writes.clear()
    Decide(other).apply([nonce, *TEAM])
    assert without_times(other.writes) == [("put_record", "s1", "feature-approval", P1)]
    for held in (store, other):
        feature = features.of_project(held, "ACME", P1)
        assert features.phase(feature) is features.Phase.BUILDING and not feature.reapproval_due
        assert feature.approval is not None
        assert (feature.approval.data["by"], feature.approval.data["name"]) == (BEA, "Bea")


def test_a_joined_crew_member_approves_from_another_machine(state: Path, tmp_path: Path, capsys):
    store, other = crewed()
    store.set_issue_text("s2", "Receipts by email", "Outcome: a receipt is sent.")
    reviewed_on_the_owners_machine(store, tmp_path)
    approved_by_bea(store, other, state, capsys)


def test_reapproval_by_a_crew_member_on_another_machine(state: Path, tmp_path: Path, capsys):
    store, other = crewed()
    store.create_issue("s3", "ACME", "Refunds", "Outcome: a refund is paid.", P1, ["widgets"])
    mapped(store, "s3")
    ops.ensure_record(store, "s3", Record(queue.DRAFT, "s3", "d1", "agent:draft", {}))
    ops.ensure_record(store, "s3", Record(queue.TAKEN, "s3", "d1", "agent:captain", {}))
    reviewed_on_the_owners_machine(store, tmp_path)
    approved_by_bea(store, other, state, capsys)


def test_a_crew_reapproval_keeps_the_owner_of_a_leadless_feature(state: Path, tmp_path: Path, capsys):
    from tests.test_crew import joined

    store = approved_ready()
    approve_everything(store)
    store.set_issue_text("s2", "Receipts by email", "Outcome: a receipt is sent.")
    reviewed_on_the_owners_machine(store, tmp_path)
    capsys.readouterr()
    nonce = asked_as(store, capsys, state, ["feature-approval", P1], "Approve")
    Decide(store).apply([nonce, *TEAM])
    assert features.owner(features.of_project(store, "ACME", P1))[0] == "viewer-1"
    joined(store, BEA)
    other = store.operator(BEA, "Bea")
    store.set_issue_text("s1", "Orders by email", "Outcome: an order is placed.")
    reviewed_on_the_owners_machine(store, tmp_path)
    approved_by_bea(store, other, state, capsys)
    for held in (store, other):
        feature = features.of_project(held, "ACME", P1)
        assert features.owner(feature) == ("viewer-1", "viewer-1")
        assert (crew.role(feature, "viewer-1"), crew.role(feature, BEA)) == (crew.PLANS, crew.CREWS)


def test_a_joiner_sees_approval_while_the_feature_is_back_in_planning(state: Path, tmp_path: Path, capsys):
    from tests.test_crew import joined_in_planning
    from tests.test_feature_items import lines

    store = approved_ready()
    store.set_project_lead(P1, "viewer-1")
    joined_in_planning(store, BEA)
    store.set_issue_text("s2", "Receipts by email", "Outcome: a receipt is sent.")
    reviewed_on_the_owners_machine(store, tmp_path)
    other = store.operator(BEA, "Bea")
    assert features.phase(features.of_project(other, "ACME", P1)) is features.Phase.PLANNING
    assert lines(other, BEA) == lines(store, "viewer-1") == [[queue.READY]]
    capsys.readouterr()
    nonce = asked_as(other, capsys, state, ["feature-approval", P1], "Approve")
    other.writes.clear()
    Decide(other).apply([nonce, *TEAM])
    assert without_times(other.writes) == [("put_record", "s1", "feature-approval", P1)]
    feature = features.of_project(store, "ACME", P1)
    assert features.phase(feature) is features.Phase.BUILDING and feature.approval is not None
    assert (feature.approval.data["by"], feature.approval.data["name"]) == (BEA, "Bea")
    assert crew.members(feature) == frozenset({"viewer-1", BEA})


def test_a_non_crew_operator_cannot_approve(state: Path, tmp_path: Path, capsys):
    from tests.test_feature_items import lines

    store, _ = crewed()
    store.set_issue_text("s2", "Receipts by email", "Outcome: a receipt is sent.")
    reviewed_on_the_owners_machine(store, tmp_path)
    outsider = store.operator(CY, "Cy")
    assert lines(outsider, CY) == []
    with pytest.raises(Refusal, match="^only the crew of Alpha approves it$"):
        Decide(outsider).context(["feature-approval", P1, *TEAM])
    capsys.readouterr()
    nonce = asked_as(store, capsys, state, ["feature-approval", P1], "Approve")
    outsider.writes.clear()
    with pytest.raises(Refusal, match="^only the crew of Alpha approves it$"):
        Decide(outsider).apply([nonce, *TEAM])
    assert outsider.writes == []
    assert features.of_project(store, "ACME", P1).reapproval_due


def test_a_feature_decision_acts_on_the_feature_its_subject_names(state: Path, capsys):
    store = approved_ready()
    approve_everything(store)
    store.set_project_lead(P1, "viewer-1")
    beta = create_id("ACME:Beta", "feature")
    store.create_project(beta, "ACME", "Beta", "", [FEATURE_LABEL])
    store.set_project_dates(beta, "2026-11-23", "2026-11-30")
    clocked(store, "2026-11-23T00:00:00Z", beta)
    budgeted(store, beta)
    store.create_issue("s3", "ACME", "Three", "Outcome.", beta, [])
    beta_feature = features.of_project(store, "ACME", beta)
    for name in planning.SECTIONS:
        planning.save_section(store, beta_feature, name, sample(name, "Beta"), False)
    mapped(store, "s3")
    target = content_hash(approval.review_text(store, features.of_project(store, "ACME", beta)))
    clean = review.round_record(beta, "feature", review.RoundPlan(1, scoped=False, base_hash=""), target, [])
    ops.ensure_record(store, "s3", clean)
    ops.ensure_record(store, "s3", Record(queue.TAKEN, "s3", "d1", "agent:captain", {}))
    nonce = asked_as(store, capsys, state, ["feature-approval", beta], "Approve")
    store.writes.clear()
    Decide(store).apply([nonce, *TEAM])
    assert without_times(store.writes) == [("put_record", "s3", "feature-approval", beta)]
    assert features.phase(features.of_project(store, "ACME", beta)) is features.Phase.BUILDING


def test_join_is_recorded_once_on_the_anchor_for_the_viewer(state: Path, capsys):
    store = approved_ready()
    approve_everything(store)
    store.set_project_lead(P1, "viewer-1")
    other = store.operator(BEA, "Bea")
    Decide(other).context(["crew-join", P1, *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    asked = shown["tool_input"]["questions"][0]
    assert [(o["label"], o["description"]) for o in asked["options"]] == [
        ("Join", "you start its unassigned stories in build order"),
        ("Not now", "ask again when the plan changes"),
    ]
    assert asked["question"] == "Join Alpha and start its unassigned stories?"
    record_answer(state, asked, "Join")
    store.writes.clear()
    with pytest.raises(Refusal, match=f"^this answer joins Alpha for {BEA}; only {BEA} records it$"):
        Decide(store).apply([shown["nonce"], *TEAM])
    assert store.writes == []
    other.writes.clear()
    Decide(other).apply([shown["nonce"], *TEAM])
    assert without_times(other.writes) == [("put_record", "s1", "crew-join", f"{P1}:{BEA}")]
    feature = features.open_feature(store, "ACME")
    assert feature is not None and crew.members(feature) == frozenset({"viewer-1", BEA})
    with pytest.raises(Refusal, match="already crews"):
        Decide(other).context(["crew-join", P1, *TEAM])


def beta_beside_owned_alpha(lead: str | None) -> FakeStore:
    store = approved_ready()
    approve_everything(store)
    store.set_project_lead(P1, "viewer-1")
    beta = create_id("ACME:Beta", "feature")
    store.create_project(beta, "ACME", "Beta", "", [FEATURE_LABEL])
    store.set_project_dates(beta, "2026-11-23", "2026-11-30")
    clocked(store, "2026-11-23T00:00:00Z", beta)
    store.create_issue("s3", "ACME", "Three", "Outcome.", beta, [])
    if lead is not None:
        store.set_project_lead(beta, lead)
    return store


@pytest.mark.parametrize("lead", [None, "viewer-2"])
def test_a_story_decision_acts_on_the_feature_its_story_belongs_to(
    state: Path, capsys, monkeypatch: pytest.MonkeyPatch, lead: str | None
):
    store = beta_beside_owned_alpha(lead)
    monkeypatch.setattr("deckhand.claims.local_me", lambda state_dir=None: "viewer-1")
    with pytest.raises(Refusal, match="^ACME-3 has no current sign-off to second: the person has not signed off$"):
        Decide(store).context(["second-sign-off", "ACME-3", *TEAM])
    with pytest.raises(Refusal, match="^the branch review of ACME-3 has not reached its cap with a P1 open$"):
        Decide(store).context(["review-cap", "ACME-3", "--stage", "branch", *TEAM])
    beta = create_id("ACME:Beta", "feature")
    with pytest.raises(Refusal, match="^the feature review of Beta has not reached its cap with a P1 open$"):
        Decide(store).context(["review-cap", beta, "--stage", "feature", *TEAM])
    with pytest.raises(Refusal, match="^f1 is not a finding of the feature review of Beta"):
        Decide(store).context(["finding", beta, "--finding", "f1", *TEAM])
    mapped_item(store, stories=("s3",))
    nonce = asked_as(store, capsys, state, ["decision-item", "Greeting wording", "--story", "ACME-3"], "Yes")
    store.writes.clear()
    Decide(store).apply([nonce, *TEAM])
    assert without_times(store.writes) == [
        ("put_record", "s3", "decision-item", versions.item_subject("Greeting wording"))
    ]


def test_a_call_missing_its_story_or_kind_refuses_before_any_feature_is_read(state: Path):
    from tests.test_step_stories import second_feature

    store = feature_store()
    second_feature(store)
    counted: list[int] = []
    real = store.viewer
    store.viewer = lambda: counted.append(1) or real()
    with pytest.raises(Refusal, match="^decision-item needs at least one --story$"):
        Decide(store).context(["decision-item", "Greeting wording", *TEAM])
    with pytest.raises(Refusal, match="^question needs exactly one --story$"):
        Decide(store).context(["question", "q-1", *TEAM])
    with pytest.raises(Refusal, match="^unknown decision kind 'bogus'"):
        Decide(store).context(["bogus", "x", *TEAM])
    assert counted == []


def test_the_budget_answer_sets_two_weeks_and_the_target_date(state: Path, capsys):
    store = FakeStore()
    settings.put(store, "ACME", settings.Settings())
    store.create_project(P1, "ACME", "Alpha", "", [FEATURE_LABEL])
    clock.start(store, "ACME", store.project(P1), STARTED)
    at = STARTED + timedelta(hours=2)
    Decide(store, now=lambda: at).context(["budget", P1, *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    asked = shown["tool_input"]["questions"][0]
    assert [o["label"] for o in asked["options"]] == ["One week", "Two weeks"]
    assert asked["question"] == "Give Alpha one week or two?"
    record_answer(state, asked, "Two weeks")
    store.writes.clear()
    Decide(store).apply([shown["nonce"], *TEAM])
    settled = settings.issue_id("ACME")
    assert without_times(store.writes) == [
        ("set_project_dates", P1, "2026-11-30", "2026-12-14"),
        ("put_record", settled, "budget", P1),
    ]
    [held] = [r for r in store.records(settled) if r.kind == "budget"]
    assert (held.version, held.data["answer"], held.data["weeks"]) == ("2026-11-30T11:15:00Z", "Two weeks", 2)
    assert clock.of(store, "ACME", store.project(P1), at).weeks == 2
    [timed] = [r for r in store.records(settled) if r.kind == learning.QUEUE_TIME]
    assert timed.data["project"] == P1
    assert learning.queue_times(store, "ACME", features.of_project(store, "ACME", P1)) == [timed]


def test_an_answer_off_the_budget_options_is_refused(state: Path, capsys):
    store = FakeStore()
    settings.put(store, "ACME", settings.Settings())
    store.create_project(P1, "ACME", "Alpha", "", [FEATURE_LABEL])
    clock.start(store, "ACME", store.project(P1), STARTED)
    Decide(store, now=lambda: STARTED).context(["budget", P1, *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    record_answer(state, shown["tool_input"]["questions"][0], "Three weeks")
    store.writes.clear()
    with pytest.raises(Refusal, match="not one of One week, Two weeks"):
        Decide(store).apply([shown["nonce"], *TEAM])
    assert store.writes == []


def test_a_budget_answered_after_approval_is_refused(state: Path, capsys):
    store = FakeStore()
    settings.put(store, "ACME", settings.Settings())
    store.create_project(P1, "ACME", "Alpha", "", [FEATURE_LABEL])
    clock.start(store, "ACME", store.project(P1), STARTED)
    store.create_issue("s1", "ACME", "One", "Outcome.", P1, [])
    Decide(store, now=lambda: STARTED).context(["budget", P1, *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    record_answer(state, shown["tool_input"]["questions"][0], "Two weeks")
    store.put_record("s1", Record("feature-approval", P1, "1", "person:s", {}))
    store.writes.clear()
    with pytest.raises(Refusal, match="its budget is set only in planning"):
        Decide(store).apply([shown["nonce"], *TEAM])
    assert store.writes == []


def test_the_priority_answer_sets_the_project_priority_in_linear(state: Path, capsys):
    store = FakeStore()
    settings.put(store, "ACME", settings.Settings())
    store.create_project(P1, "ACME", "Alpha", "", [FEATURE_LABEL])
    clock.start(store, "ACME", store.project(P1), STARTED)
    Decide(store, now=lambda: STARTED).context(["priority", P1, *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    asked = shown["tool_input"]["questions"][0]
    assert [o["label"] for o in asked["options"]] == ["Urgent", "High", "Medium", "Low"]
    assert (asked["question"], asked["header"]) == ("Which priority does Alpha take?", "Priority")
    record_answer(state, asked, "High")
    store.writes.clear()
    Decide(store).apply([shown["nonce"], *TEAM])
    settled = settings.issue_id("ACME")
    assert without_times(store.writes) == [
        ("set_project_priority", P1, 2),
        ("put_record", settled, "priority", P1),
    ]
    assert store.project(P1)["priority"] == 2
    [held] = [r for r in store.records(settled) if r.kind == "priority"]
    assert (held.data["answer"], held.data["priority"]) == ("High", 2)


def test_an_answer_off_the_priority_options_is_refused(state: Path, capsys):
    store = FakeStore()
    settings.put(store, "ACME", settings.Settings())
    store.create_project(P1, "ACME", "Alpha", "", [FEATURE_LABEL])
    clock.start(store, "ACME", store.project(P1), STARTED)
    Decide(store, now=lambda: STARTED).context(["priority", P1, *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    record_answer(state, shown["tool_input"]["questions"][0], "Whenever")
    store.writes.clear()
    with pytest.raises(Refusal, match="not one of Urgent, High, Medium, Low"):
        Decide(store).apply([shown["nonce"], *TEAM])
    assert store.writes == []


@pytest.mark.parametrize(
    "extra,named",
    [(["--story", "ACME-1"], "--story"), (["--item", "1"], "--item"), (["--stage", "plan"], "--stage")],
)
def test_the_budget_refuses_flags_it_does_not_take(state: Path, extra: list[str], named: str):
    store = FakeStore()
    store.create_project(P1, "ACME", "Alpha", "", [FEATURE_LABEL])
    store.writes.clear()
    with pytest.raises(Refusal, match=f"{named} does not apply to budget"):
        Decide(store, now=lambda: STARTED).context(["budget", P1, *extra, *TEAM])
    assert store.writes == []


OVER = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


def cut_asked(store: FakeStore, capsys, state: Path, answer: str, now: datetime = OVER) -> str:
    Decide(store, now=lambda: now).context([deadline.KIND, P1, *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    record_answer(state, shown["tool_input"]["questions"][0], answer)
    return shown["nonce"]


def test_cut_drops_every_open_story(state: Path, capsys):
    store = alpha()
    store.set_issue_state("s1", "Done")
    nonce = cut_asked(store, capsys, state, deadline.CUT)
    store.writes.clear()
    Decide(store, now=lambda: OVER).apply([nonce, *TEAM])
    settled = settings.issue_id("ACME")
    assert without_times(store.writes) == [
        ("put_record", settled, cuts.KIND, f"{P1}:s2"),
        ("set_issue_project", "s2", None),
        ("put_record", settled, deadline.KIND, P1),
    ]
    [held] = [r for r in store.records(settled) if r.kind == deadline.KIND]
    assert (held.data["answer"], held.data["stories"], held.data["into"]) == (deadline.CUT, ["s2"], "")
    [cut] = cuts.of(store.records(settled), P1)
    assert (cut.version, cut.data["cause"]) == (nonce, "deadline")
    assert store.issue("s1")["project"] == P1
    assert features.phase(features.of_project(store, "ACME", P1)) is features.Phase.RELEASED
    assert f"done: recorded cut for {P1} on the team's settings issue" in capsys.readouterr().out
    [timed] = [r for r in store.records(settled) if r.kind == learning.QUEUE_TIME]
    assert timed.data["project"] == P1
    assert learning.queue_times(store, "ACME", features.of_project(store, "ACME", P1)) == [timed]


def test_a_cut_whose_canceled_status_linear_refuses_is_recorded_with_a_note(state: Path, capsys):
    store = alpha()
    nonce = cut_asked(store, capsys, state, deadline.CUT)

    def refused(project: str, kind: str) -> None:
        raise Refusal("the workspace has no canceled project status")

    store.set_project_status = refused
    Decide(store, now=lambda: OVER).apply([nonce, *TEAM])
    out = capsys.readouterr().out
    assert "note: the project status of Alpha still reads started; set it to canceled in Linear" in out
    assert f"done: recorded cut for {P1}" in out
    assert [r.kind for r in store.records(settings.issue_id("ACME")) if r.kind == deadline.KIND] == [deadline.KIND]


def test_a_cut_before_the_deadline_is_a_withdrawal(state: Path, capsys):
    store = alpha()
    store.set_issue_state("s1", "Done")
    early = datetime(2026, 11, 20, tzinfo=UTC)
    nonce = cut_asked(store, capsys, state, deadline.CUT, early)
    Decide(store, now=lambda: early).apply([nonce, *TEAM])
    [cut] = cuts.of(store.records(settings.issue_id("ACME")), P1)
    assert cut.data["cause"] == "withdrawn"


def test_reshape_answer_moves_the_open_stories(state: Path, capsys):
    store = alpha()
    store.set_issue_state("s1", "Done")
    nonce = cut_asked(store, capsys, state, deadline.RESHAPE)
    Decide(store, now=lambda: OVER).apply([nonce, *TEAM])
    into = create_id(f"ACME:reshaped:{P1}:{nonce}", features.PURPOSE)
    [held] = [r for r in store.records(settings.issue_id("ACME")) if r.kind == deadline.KIND]
    assert (held.data["answer"], held.data["stories"], held.data["into"]) == (deadline.RESHAPE, ["s2"], into)
    assert store.issue("s2")["project"] == into


def test_keep_building_records_nothing_and_cuts_nothing(state: Path, capsys):
    store = alpha()
    early = datetime(2026, 11, 20, tzinfo=UTC)
    nonce = cut_asked(store, capsys, state, deadline.KEEP, early)
    store.writes.clear()
    Decide(store, now=lambda: early).apply([nonce, *TEAM])
    assert without_times(store.writes) == []
    assert "done: answered Keep building, no cut recorded" in capsys.readouterr().out


def test_a_second_answer_after_the_first_lands_refuses(state: Path, capsys):
    store = alpha()
    store.set_issue_state("s1", "Done")
    first = cut_asked(store, capsys, state, deadline.CUT)
    other = store.operator("user-2", "Grace")
    second = cut_asked(other, capsys, state, deadline.RESHAPE)
    Decide(store, now=lambda: OVER).apply([first, *TEAM])
    store.writes.clear()
    with pytest.raises(Refusal, match="^already answered by viewer-1$"):
        Decide(other, now=lambda: OVER).apply([second, *TEAM])
    assert store.writes == [] and other.writes == []


def outboxed(store: FakeStore, monkeypatch: pytest.MonkeyPatch) -> list[Record]:
    queued: list[Record] = []
    put = store.put_record

    def put_record(issue: str, record: Record) -> None:
        if record.kind in (deadline.KIND, cuts.KIND):
            queued.append(record)
        else:
            put(issue, record)

    monkeypatch.setattr(store, "put_record", put_record)
    return queued


@pytest.mark.parametrize("done", [True, False])
def test_a_second_answer_while_the_first_waits_in_the_outbox_refuses(state: Path, capsys, monkeypatch, done: bool):
    store = alpha()
    if done:
        store.set_issue_state("s1", "Done")
    queued = outboxed(store, monkeypatch)
    first = cut_asked(store, capsys, state, deadline.CUT)
    other = store.operator("user-2", "Grace")
    second = cut_asked(other, capsys, state, deadline.RESHAPE)
    Decide(store, now=lambda: OVER).apply([first, *TEAM])
    assert [r.kind for r in queued][-1] == deadline.KIND
    other.writes.clear()
    with pytest.raises(Refusal, match="^no open story is left in Alpha; it was already cut or reshaped$"):
        Decide(other, now=lambda: OVER).apply([second, *TEAM])
    assert other.writes == []
    assert [p["name"] for p in features.parked(store, "ACME")] == []


def test_a_cut_whose_record_failed_finishes_on_the_same_answer(state: Path, capsys, monkeypatch):
    store = alpha()
    nonce = cut_asked(store, capsys, state, deadline.CUT)
    put, fails = store.put_record, [True]

    def failing(issue: str, record: Record) -> None:
        if record.kind == deadline.KIND and fails and fails.pop():
            raise WriteFailed("the cut record did not land")
        put(issue, record)

    monkeypatch.setattr(store, "put_record", failing)
    with pytest.raises(WriteFailed):
        Decide(store, now=lambda: OVER).apply([nonce, *TEAM])
    assert features.team_features(store, "ACME") == []
    store.writes.clear()
    Decide(store, now=lambda: OVER).apply([nonce, *TEAM])
    settled = settings.issue_id("ACME")
    assert without_times(store.writes) == [("put_record", settled, deadline.KIND, P1)]
    [held] = [r for r in store.records(settled) if r.kind == deadline.KIND]
    assert held.data["stories"] == ["s1", "s2"]
    assert not decisions.pending_path(nonce, state).exists()


def test_only_the_crew_cuts_a_feature(state: Path, capsys):
    store = alpha()
    store.set_project_lead(P1, "viewer-1")
    other = store.operator("user-2", "Grace")
    nonce = cut_asked(other, capsys, state, deadline.CUT)
    other.writes.clear()
    with pytest.raises(Refusal, match="^only the crew of Alpha cuts or reshapes it$"):
        Decide(other, now=lambda: OVER).apply([nonce, *TEAM])
    assert other.writes == []


def drafted_again(store: FakeStore) -> None:
    feature = features.of_project(store, "ACME", P1)
    for name in planning.SECTIONS:
        planning.save_section(store, feature, name, sample(name), True)


def approved_names(store: FakeStore) -> set[str | None]:
    feature = features.of_project(store, "ACME", P1)
    return {planning.provenance(store, feature, name) for name in planning.SECTIONS}


def test_approval_marks_drafted_sections_approved_and_stays_current(state: Path, tmp_path: Path, capsys):
    store = approved_ready()
    drafted_again(store)
    assert approved_names(store) == {planning.DRAFTED}
    asked_approval(store, capsys, state, "Approve")
    assert approved_names(store) == {planning.APPROVED.format(name="viewer-1")}
    feature = features.of_project(store, "ACME", P1)
    assert (features.phase(feature), feature.reapproval_due) == (features.Phase.BUILDING, False)

    store, other = crewed()
    drafted_again(store)
    store.set_issue_text("s2", "Receipts by email", "Outcome: a receipt is sent.")
    reviewed_on_the_owners_machine(store, tmp_path)
    capsys.readouterr()
    nonce = asked_as(other, capsys, state, ["feature-approval", P1], "Approve")
    Decide(other).apply([nonce, *TEAM])
    for held in (store, other):
        assert approved_names(held) == {planning.APPROVED.format(name="Bea")}
        feature = features.of_project(held, "ACME", P1)
        assert (features.phase(feature), feature.reapproval_due) == (features.Phase.BUILDING, False)


def test_a_failed_mark_keeps_the_approval_drops_the_hold_and_the_owners_engine_marks_later(
    state: Path, tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
):
    from deckhand import mirror
    from deckhand.acts import Acts
    from deckhand.linear.client import LinearError
    from deckhand.steps.decide import UNMARKED
    from deckhand.store.local import LocalRecords

    def down(*args: object, **kwargs: object) -> None:
        raise LinearError("INTERNAL_ERROR", "the document write failed")

    store = approved_ready()
    store.set_project_lead(P1, "viewer-1")
    drafted_again(store)
    with LocalState(default_path()) as rows:
        rows.put(watch.HOLD, {})
    nonce = asked_as(store, capsys, state, ["feature-approval", P1], "Approve")
    working = store.put_document
    monkeypatch.setattr(store, "put_document", down)
    Decide(store).apply([nonce, *TEAM])
    assert capsys.readouterr().out.splitlines() == [
        UNMARKED,
        f"done: recorded feature-approval for {P1} on ACME-1 Orders",
    ]
    assert features.phase(features.of_project(store, "ACME", P1)) is features.Phase.BUILDING
    assert approved_names(store) == {planning.DRAFTED}
    monkeypatch.setattr(store, "put_document", working)

    with LocalState(tmp_path / "engine.db") as rows:
        engine = Acts(rows, LocalRecords(tmp_path / "engine.db"), lambda: store, Shell())

        def read(me: str) -> list:
            done = {key: body["digest"] for key, body in rows.keyed(mirror.PREFIX).items()}
            return mirror.marks(features.of_project(store, "ACME", P1), done, me)

        assert read("viewer-2") == []
        [mark] = read("viewer-1")
        assert engine.run(mark) is None
        assert approved_names(store) == {planning.APPROVED.format(name="viewer-1")}
        assert read("viewer-1") == []
    assert not features.of_project(store, "ACME", P1).reapproval_due


def branch_finding(store: FakeStore) -> str:
    item = {"lens": "correctness", "severity": "P2", "path": "a.py", "line": 1, "summary": "A hole."}
    item |= {"fix": "Fill it.", "evidence": "a.py:1", "confidence": 0.9, "settle": CHOICE | {"title": "A hole"}}
    found = review.parse_findings(json.dumps([item]))
    store.put_record("s1", review.round_record("s1", "branch", review.RoundPlan(1, False, ""), "hash1", found, "c1"))
    return review.finding_id(found[0], "branch")


def ask_finding(store: FakeStore, capsys, state: Path, answer: str, now: datetime = STARTED) -> tuple[str, str]:
    finding = branch_finding(store)
    Decide(store, now=lambda: now).context(["finding", "ACME-1", "--finding", finding, *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    record_answer(state, shown["tool_input"]["questions"][0], answer)
    store.writes.clear()
    Decide(store).apply([shown["nonce"], *TEAM])
    return finding, shown["nonce"]


def test_fix_it_on_a_branch_finding_records_accept_and_times_the_shown_label(state: Path, capsys):
    store = feature_store()
    finding, nonce = ask_finding(store, capsys, state, "Fix it")
    assert store.writes == [
        ("put_record", "s1", "finding", finding),
        ("put_record", "s1", learning.QUEUE_TIME, nonce),
    ]
    assert review.decided(store.records("s1")) == {finding: review.ACCEPT}
    [held] = [r for r in store.records("s1") if r.kind == learning.QUEUE_TIME]
    assert held.data["answer"] == review.ACCEPT


def test_a_proposed_decline_is_asked_with_leave_it_recommended(state: Path, capsys):
    store = feature_store()
    finding = branch_finding(store)
    round = review.last(review.rounds_of(store.records("s1"), "s1:branch"))
    store.put_record("s1", asks.proposal_record(finding, round.version, "out of scope"))
    Decide(store).context(["finding", "ACME-1", "--finding", finding, *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    asked = shown["tool_input"]["questions"][0]
    assert (asked["header"], asked["question"]) == ("Finding", "Fix a hole in a.py:1?")
    assert [(o["label"], o["description"]) for o in asked["options"]] == [
        ("Leave it (Recommended)", "out of scope"),
        ("Fix it", "the hand fixes the finding"),
    ]
    assert shown["chat"] == ["ACME-1 One", "A hole.", "a.py:1", "the hand proposes to leave it: out of scope"]
    record_answer(state, asked, "Leave it")
    Decide(store).apply([shown["nonce"], *TEAM])
    assert review.decided(store.records("s1")) == {finding: review.DECLINE}
    [decided] = [r for r in store.records("s1") if r.kind == "finding"]
    assert "note" not in decided.data


@pytest.mark.parametrize("answer", ["Prove it in Lean", "Not needed"])
def test_every_apply_leaves_a_queue_time_record(state: Path, capsys, answer: str):
    store = algorithm(feature_store(), "s2")
    shown_at = datetime(2026, 11, 30, 9, 0, 30, tzinfo=UTC)
    Decide(store, now=lambda: shown_at).context(["lean", "ACME-2", *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    asked = shown["tool_input"]["questions"][0]
    record_answer(state, asked, answer)
    found = answers.find(shown["nonce"], asked["question"], state)
    Decide(store).apply([shown["nonce"], *TEAM])
    [held] = [r for r in store.records("s2") if r.kind == learning.QUEUE_TIME]
    assert held.subject == shown["nonce"]
    assert learning.queue_times(store, "ACME", features.open_feature(store, "ACME")) == [held]
    assert held.data == {
        "project": P1,
        "kind": "lean",
        "subject": "s2",
        "shown": "2026-11-30T09:00:30.000Z",
        "answered": iso(int(found.at * 1000)),
        "answer": answer,
        "recorded": True,
        "by": "viewer-1",
    }


def test_an_answer_in_own_words_is_timed_as_own_words(state: Path, capsys):
    store = feature_store()
    mapped_item(store)
    ask_item(store, capsys, "Use 'Salut'", state)
    [held] = [r for r in store.records("s1") if r.kind == learning.QUEUE_TIME]
    assert (held.data["answer"], held.data["recorded"]) == (learning.OWN_WORDS, True)


def test_a_later_answer_on_a_hands_prompt_is_timed_without_a_story(state: Path, capsys):
    prompting_spike()
    shown = ask_prompt(capsys)
    record_answer(state, shown["tool_input"]["questions"][0], "Later")
    store = FakeStore()
    Decide(store).apply([shown["nonce"]])
    [held] = store.records(learning.QUEUE_TIME)
    assert (held.kind, held.data["kind"], held.data["answer"], held.data["recorded"]) == (
        learning.QUEUE_TIME,
        queue.PROMPT,
        "Later",
        False,
    )


def test_a_prompt_answer_is_timed_under_the_open_feature(state: Path, capsys):
    prompting_spike()
    shown = ask_prompt(capsys)
    record_answer(state, shown["tool_input"]["questions"][0], "Later")
    store = feature_store()
    Decide(store).apply([shown["nonce"], *TEAM])
    [held] = store.records(learning.QUEUE_TIME)
    assert held.data["project"] == P1
    assert learning.queue_times(store, "ACME", features.open_feature(store, "ACME")) == [held]


def test_a_prompt_answer_is_still_timed_when_two_features_are_open(state: Path, capsys):
    prompting_spike()
    shown = ask_prompt(capsys)
    record_answer(state, shown["tool_input"]["questions"][0], "Later")
    store = feature_store()
    beta = create_id("ACME:Beta", "feature")
    store.create_project(beta, "ACME", "Beta", "", [FEATURE_LABEL])
    store.set_project_dates(beta, "2026-11-23", "2026-11-30")
    clocked(store, "2026-11-23T00:00:00Z", beta)
    store.create_issue("s3", "ACME", "Three", "Outcome.", beta, [])
    with pytest.raises(Refusal, match="more than one feature is open"):
        features.open_feature(store, "ACME")
    Decide(store).apply([shown["nonce"], *TEAM])
    [held] = store.records(learning.QUEUE_TIME)
    assert held.data["project"] == ""


@pytest.mark.parametrize("hand", ["story", "spike"])
def test_a_prompt_answer_is_timed_under_the_feature_of_the_hands_own_ref(state: Path, capsys, hand: str):
    from tests.test_step_stories import second_feature

    store = feature_store()
    second_feature(store)
    question = "Does the queue keep order?"
    key = spikes.key(P1, question)
    spikes.question_path(answers.state_dir(), key).parent.mkdir(parents=True, exist_ok=True)
    spikes.question_path(answers.state_dir(), key).write_text(question)
    ref = store.issue("s1")["identifier"] if hand == "story" else key
    with LocalState(default_path()) as rows:
        rows.want(f"{hand}-{ref}", ref, "", hand, f"/w/.worktrees/{hand}-{ref}")
        rows.adopt(f"{hand}-{ref}", "1c8696c0", "sid-1")
    shown = ask_prompt(capsys)
    record_answer(state, shown["tool_input"]["questions"][0], "Later")
    Decide(store).apply([shown["nonce"], *TEAM])
    [held] = store.records(learning.QUEUE_TIME)
    assert held.data["project"] == P1


def box_row(key: str, **changes: object) -> dict:
    return {"minutes": 120, "asked_at": "2026-12-01T09:00:00Z", "boxes": 1, "stopped": False} | changes


def boxed(state: Path, capsys, answer: str, **changes: object) -> tuple[FakeStore, str]:
    store = feature_store()
    with LocalState(default_path()) as rows:
        rows.put("spike-box:k1", box_row("k1", **changes))
    nonce = asked_as(store, capsys, state, ["spike-box", "k1"], answer)
    return store, nonce


def test_another_box_moves_the_end(state: Path, capsys):
    store = feature_store()
    with LocalState(default_path()) as rows:
        rows.put("spike-box:k1", box_row("k1"))
    Decide(store).context(["spike-box", "k1", *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    asked = shown["tool_input"]["questions"][0]
    assert [o["label"] for o in asked["options"]] == ["Another box", "Stop it"]
    assert [o["description"] for o in asked["options"]] == [
        "the spike runs for one more box",
        "the spike stops; a fact resting on it reads unverified",
    ]
    assert asked["question"] == "Give the unnamed spike another box?"
    record_answer(state, asked, "Another box")
    store.writes.clear()
    Decide(store).apply([shown["nonce"], *TEAM])
    with LocalState(default_path()) as rows:
        assert rows.get("spike-box:k1") == box_row("k1", boxes=2)
    [timed] = store.records(learning.QUEUE_TIME)
    assert (timed.data["kind"], timed.data["answer"], timed.data["project"]) == ("spike-box", "Another box", P1)
    assert [w for w in store.writes if w[0] == "put_record" and w[2] != learning.QUEUE_TIME] == []


def test_stop_it_marks_the_spike_stopped(state: Path, capsys):
    store, nonce = boxed(state, capsys, "Stop it")
    Decide(store).apply([nonce, *TEAM])
    with LocalState(default_path()) as rows:
        assert rows.get("spike-box:k1") == box_row("k1", stopped=True)
    assert "done: recorded spike-box for k1 on the spike's time box" in capsys.readouterr().out


def test_a_box_of_a_stopped_spike_is_refused(state: Path, capsys):
    store = feature_store()
    with LocalState(default_path()) as rows:
        rows.put("spike-box:k1", box_row("k1", stopped=True))
        rows.put("spike-box:k3", box_row("k3"))
    with pytest.raises(Refusal, match="^spike k1 is already stopped$"):
        Decide(store).context(["spike-box", "k1", *TEAM])
    with pytest.raises(Refusal, match="^no time box is recorded for spike k2$"):
        Decide(store).context(["spike-box", "k2", *TEAM])


def test_a_box_of_an_answered_spike_is_refused_before_and_after_the_dialog(state: Path, capsys):
    store, question = feature_store(), "Does the queue keep order?"
    key = spikes.key(P1, question)
    spikes.question_path(answers.state_dir(), key).parent.mkdir(parents=True, exist_ok=True)
    spikes.question_path(answers.state_dir(), key).write_text(question)
    with LocalState(default_path()) as rows:
        rows.put(f"spike-box:{key}", box_row(key))
    nonce = asked_as(store, capsys, state, ["spike-box", key], "Stop it")
    store.put_document(spikes.answer_id(P1, key), P1, spikes.TITLE + question, "Yes.", True)
    refused = f"^spike {key} has answered, so its box needs no decision$"
    with pytest.raises(Refusal, match=refused):
        Decide(store).context(["spike-box", key, *TEAM])
    with pytest.raises(Refusal, match=refused):
        Decide(store).apply([nonce, *TEAM])
    with LocalState(default_path()) as rows:
        assert rows.get(f"spike-box:{key}") == box_row(key)


def closed_alpha() -> FakeStore:
    store = chores_released([])
    store.set_project_lead(P1, "viewer-1")
    store.put_record("s1", Record("discovered", "orders", "1", "agent:map", {"missed_by": "example"}))
    past = create_id("ACME:Past", "feature")
    data = {"name": "Past", "url": "", "classes": {"missed:example": 1}, "at": "2026-10-01T00:00:00Z"}
    store.put_record(settings.issue_id("ACME"), Record(close.CLOSED, past, "1", HAND, data | {"crew": ["viewer-1"]}))
    close.write(store, "ACME", features.of_project(store, "ACME", P1), datetime(2026, 11, 20, tzinfo=UTC))
    return store


def ask(state: Path, store: FakeStore, capsys, args: list[str], choice: str) -> dict:
    capsys.readouterr()
    Decide(store).context([*args, *TEAM, "--json"])
    asked = json.loads(capsys.readouterr().out)
    question = asked["tool_input"]["questions"][0]
    record_answer(state, question, choice)
    Decide(store).apply([asked["nonce"], *TEAM])
    return question


def test_make_it_a_story_parks_a_check_feature(state: Path, capsys):
    store = closed_alpha()
    held = store.records(settings.issue_id("ACME"))
    assert [o.ref for o in close.offers(held, "viewer-1")] == ["missed:example"]
    question = ask(state, store, capsys, [close.OFFER, "missed:example"], close.MAKE)
    assert question["question"] == "Make a check for misses by example, seen in two features?"
    id = create_id("ACME:check:missed:example", features.PURPOSE)
    made = store.project(id)
    assert made is not None
    assert (made["name"], made["start_date"], made["labels"]) == ("Check: missed:example", None, [FEATURE_LABEL])
    assert all(part in made["description"] for part in ("Past, Alpha", "a lint rule, else a type"))
    [decided] = [r for r in store.records(settings.issue_id("ACME")) if r.kind == close.OFFER]
    assert (decided.subject, decided.version, decided.data["project"]) == ("missed:example", P1, id)
    assert close.offers(store.records(settings.issue_id("ACME")), "viewer-1") == []


@pytest.mark.parametrize(("choice", "left"), [(close.LATER, 1), (close.DONE, 0)])
def test_done_clears_the_close_item_and_later_records_nothing(state: Path, capsys, choice: str, left: int):
    store = closed_alpha()
    ask(state, store, capsys, [close.KIND, P1], choice)
    assert (f"say once: {signoff.AGAIN}" in capsys.readouterr().out) == (choice == close.LATER)
    held = store.records(settings.issue_id("ACME"))
    assert [i.ref for i in close.items(held, "viewer-1")] == ["Past", *(["Alpha"] * left)]
    assert len([r for r in held if r.kind == close.KIND]) == 1 - left


def test_the_close_report_link_is_in_chat_before_its_question(state: Path, capsys):
    store = closed_alpha()
    [held] = [r for r in store.records(settings.issue_id("ACME")) if r.kind == close.CLOSED and r.subject == P1]
    assert held.data["url"]
    Decide(store).context([close.KIND, P1, *TEAM, "--json"])
    asked = json.loads(capsys.readouterr().out)
    assert asked["chat"] == [f"report: {held.data['url']}"]
    assert asked["tool_input"]["questions"][0]["question"] == "Read the close report of Alpha?"


def test_a_spike_box_finds_its_feature_by_the_spikes_key(state: Path, capsys):
    from tests.test_step_stories import second_feature

    store = feature_store()
    key = spikes.key(P1, "Does the queue keep order?")
    path = spikes.question_path(answers.state_dir(), key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("Does the queue keep order?")
    second_feature(store)
    with LocalState(default_path()) as rows:
        rows.put(f"spike-box:{key}", box_row(key))
    nonce = asked_as(store, capsys, state, ["spike-box", key], "Another box")
    Decide(store).apply([nonce, *TEAM])
    [timed] = store.records(learning.QUEUE_TIME)
    assert timed.data["project"] == P1
    with pytest.raises(Refusal, match="^no spike k9 was asked in an open feature you plan$"):
        Decide(store).context(["spike-box", "k9", *TEAM, "--json"])


def test_a_reapproval_records_what_it_changed_for_each_story(state: Path, capsys):
    store = approved_ready()
    for story in ("s1", "s2"):
        taken(store, story)
    asked_approval(store, capsys, state, "Approve")
    first = features.open_feature(store, "ACME")
    assert first is not None and first.approval is not None
    assert sorted(first.approval.data["stories"]) == ["s1", "s2"]
    store.set_issue_text("s1", "Orders by email", "Outcome: an order is placed.")
    reviewed(store)
    asked_approval(store, capsys, state, "Approve")
    again = features.open_feature(store, "ACME")
    assert again is not None and again.approval is not None and not again.reapproval_due
    assert again.approval.data["changed"] == {"s1": ["scope"]}


def test_an_approval_marks_nothing_when_a_section_changed_after_its_screen(state: Path, capsys):
    store = approved_ready()
    drafted_again(store)
    Decide(store).context(["feature-approval", P1, *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    record_answer(state, shown["tool_input"]["questions"][0], "Approve")
    feature = features.of_project(store, "ACME", P1)
    planning.save_section(store, feature, "Contract", "POST /orders returns 202.", True)
    Decide(store).apply([shown["nonce"], *TEAM])
    [approval] = [r for r in store.records("s1") if r.kind == features.APPROVAL]
    assert approval.version != features.of_project(store, "ACME", P1).version
    assert approved_names(store) == {planning.DRAFTED}


def stalled_spike(state: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[FakeStore, str]:
    from tests.test_queue import spiked

    store, _, key = spiked(state)
    with LocalState(default_path()) as rows:
        rows.want(f"spike-{key}", key, "", "spike", f"/w/.worktrees/spike-{key}")
        rows.adopt(f"spike-{key}", "id-s", "sid-s")
        rows.restarted(f"spike-{key}")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    transcript = tmp_path / "claude" / "projects" / "-w" / "sid-s.jsonl"
    transcript.parent.mkdir(parents=True)
    said = {"type": "assistant", "message": {"content": [{"type": "text", "text": "Reading the CORS docs."}]}}
    transcript.write_text(json.dumps(said) + "\n")
    return store, key


def stalled_items(store: FakeStore, key: str) -> list[queue.Item]:
    from deckhand.policy import Policy
    from tests.test_queue import OTHER

    gone = fleet.Session("id-s", fleet.spike_name(key), "sid-s", "/w", "", "failed", None, None)
    with LocalState(default_path()) as rows:
        restarts = {row.ref: row.restarts for row in rows.hands().values()}
    feature = features.open_feature(store, "ACME")
    read = fleet.Fleet([gone])
    found = queue.items(store, "ACME", feature, OTHER, read, lambda story: Policy("widgets"), restarts=restarts)
    return [i for i in found if i.kind == stalls.STALLED]


@pytest.mark.parametrize("choice", [stalls.RESTART, stalls.LEAVE])
def test_a_stalled_spike_is_asked_with_its_last_message(state: Path, capsys, monkeypatch, tmp_path: Path, choice: str):
    store, key = stalled_spike(state, monkeypatch, tmp_path)
    [item] = stalled_items(store, key)
    assert item.next[0] == f"decide context stalled {key}"
    capsys.readouterr()
    Decide(store).context(["stalled", key, *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    asked = shown["tool_input"]["questions"][0]
    assert asked["question"] == "Restart the unnamed spike, which has written nothing since it started?"
    assert shown["chat"] == [
        "unnamed spike",
        "spike question: Does the queue keep order?",
        "its last message: Reading the CORS docs.",
    ]
    record_answer(state, asked, choice)
    Decide(store).apply([shown["nonce"], *TEAM])
    with LocalState(default_path()) as rows:
        assert rows.hands()[f"spike-{key}"].restarts == (0 if choice == stalls.RESTART else 1)
        assert bool((rows.get(f"spike-box:{key}") or {}).get("stopped")) is (choice == stalls.LEAVE)
    assert stalled_items(store, key) == []
    assert not decisions.pending_path(shown["nonce"], state).exists()


def test_decide_context_prints_the_chat_block_before_the_dialog(state: Path, capsys):
    store = feature_store()
    mapped_item(store)
    capsys.readouterr()
    Decide(store).context(["decision-item", "Greeting wording", "--story", "ACME-1", *TEAM])
    lines = capsys.readouterr().out.splitlines()
    assert lines[:3] == ["chat:", "Greeting wording", "draft: 'Bonjour'"]
    assert lines[3].startswith("nonce: ")
    assert json.loads("\n".join(lines[4:]))["questions"][0]["question"] == "Greet people in French?"


def test_a_stale_stalled_spike_answer_is_refused_with_no_change(state: Path, capsys, monkeypatch, tmp_path: Path):
    store, key = stalled_spike(state, monkeypatch, tmp_path)
    capsys.readouterr()
    Decide(store).context(["stalled", key, *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    record_answer(state, shown["tool_input"]["questions"][0], stalls.LEAVE)
    with LocalState(default_path()) as rows:
        rows.restarted(f"spike-{key}")
        before = rows.get(f"spike-box:{key}")
    with pytest.raises(
        Refusal, match=f"^the hand of spike {key} changed since it was asked; run decide context again$"
    ):
        Decide(store).apply([shown["nonce"], *TEAM])
    with LocalState(default_path()) as rows:
        assert rows.hands()[f"spike-{key}"].restarts == 2 and rows.get(f"spike-box:{key}") == before
    assert decisions.pending_path(shown["nonce"], state).exists()


def test_a_stalled_spike_with_no_question_or_transcript_has_no_blank_chat_line(
    state: Path, capsys, monkeypatch, tmp_path
):
    store, key = stalled_spike(state, monkeypatch, tmp_path)
    spikes.question_path(answers.state_dir(), key).unlink()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "elsewhere"))
    capsys.readouterr()
    Decide(store).context(["stalled", key, *TEAM, "--json"])
    assert json.loads(capsys.readouterr().out)["chat"] == ["unnamed spike"]


def test_decide_context_shows_the_persons_chat_words_on_the_change_option(state: Path, capsys, monkeypatch):
    from deckhand import chat
    from tests.test_chat import typed, write

    store = feature_store()
    mapped_item(store)
    capsys.readouterr()
    monkeypatch.setenv("DECKHAND_ROLE", "captain")
    state.mkdir(parents=True, exist_ok=True)
    chat.keep("s", str(write(state, [typed("Say Salut", "u1")])))
    Decide(store).context(["decision-item", "Greeting wording", "--story", "ACME-1", *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    assert shown["chat"][-2:] == ["You said in chat:", "Say Salut"]
    change = shown["tool_input"]["questions"][0]["options"][1]
    assert change == {"label": "Change", "description": "sends what you said in chat, shown above"}
    assert decisions.load_pending(shown["nonce"], state).words == "Say Salut"


def test_decide_apply_takes_no_words_argument(state: Path):
    with pytest.raises(Refusal, match="unknown argument --words"):
        Decide(feature_store()).apply(["abcd1234", "--words", "x"])
