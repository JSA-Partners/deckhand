from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import pytest

from deckhand import (
    board,
    brief,
    close,
    cuts,
    features,
    fleet,
    frame,
    git,
    implplan,
    reading,
    settings,
    signoff,
    spikes,
    status,
)
from deckhand.config import LocalConfig
from deckhand.features import FEATURE_LABEL
from deckhand.fleet import Fleet, Session
from deckhand.linear.client import LinearError
from deckhand.ops import create_id
from deckhand.policy import Policy
from deckhand.records import Record
from deckhand.step import Refusal
from deckhand.steps.after import After
from deckhand.store.fake import FakeStore
from tests.origin import publish
from tests.test_chores import opened_next, released
from tests.test_crew import joined
from tests.test_feature_approval import P1, TEAM, approve_everything, setup
from tests.test_implplan import manifest
from tests.test_queue import ME, Clock, alpha, hand, started
from tests.test_read_budget import Serve, engine_read, linear, queries
from tests.test_read_budget import released as finished
from tests.test_step_build import state

__all__ = ["linear", "state"]

DAY = datetime(2026, 11, 17, 12, tzinfo=UTC)
BUDGET = {"feature": "Alpha", "project": create_id("ACME:Alpha", "feature"), "days_used": 1, "budget_days": 7}
BUDGET |= {"half": False, "over": False, "recorded": True}
LOCAL = LocalConfig(slot_cap=1)
MISSING = "missing credentials file: /config/linear-key"


def building() -> FakeStore:
    store = setup(FakeStore(now=Clock()))
    approve_everything(store)
    return store


def read(
    store: FakeStore,
    person=None,
    sessions: tuple = (),
    quiet: frozenset[str] = frozenset(),
    restarts: dict[str, int] | None = None,
) -> reading.Reading:
    person = person or (lambda: store)
    return reading.read(store, person, "ACME", Fleet(list(sessions)), LOCAL, DAY, quiet, restarts=restarts)


def story(ref: str, title: str, since: str) -> dict:
    stage = {"name": "planning", "round": None, "since": since}
    found = {"ref": ref, "title": title, "state": "Backlog", "owner": None, "mine": True, "blocked_by": []}
    return found | {"stage": stage, "completed_at": None, "draft": None}


def test_read_returns_the_building_facts():
    found = read(building())
    assert (found.team, found.me, found.waiting, found.notes) == ("ACME", ME, [], [])
    assert found.feature is not None and found.feature.project["name"] == "Alpha"
    assert found.facts == {
        "notes": [],
        "unreachable": False,
        "slots": {"used": 0, "cap": 1},
        "feature": "Alpha",
        "features": [
            {"name": "Alpha", "owner": None, "phase": "building", "mine": True, "waiting_on": None, "budget": BUDGET}
        ],
        "team_stories": [],
        "budget": BUDGET,
        "order": [
            story("ACME-1", "Orders", "2026-11-18T11:06:59.000Z"),
            story("ACME-2", "Receipts", "2026-11-18T11:06:59.000Z"),
        ],
        "cycle": [],
        "release": False,
        "chores": 0,
        "me": ME,
    }


def test_read_without_a_personal_key_has_no_queue_and_says_why():
    def missing():
        raise Refusal(MISSING)

    found = read(building(), person=missing)
    assert (found.me, found.waiting) == (None, [])
    assert found.notes == [MISSING]
    assert found.facts["notes"] == [MISSING]


def test_read_lets_a_linear_error_through():
    def unreachable():
        raise LinearError("network", "could not reach Linear")

    with pytest.raises(LinearError):
        read(building(), person=unreachable)


def test_a_quiet_story_gets_no_stalled_item():
    store = alpha()
    started(store, "s1")
    gone = (hand("ACME-1", "failed", None),)
    assert [(i.kind, i.ref) for i in read(store, sessions=gone).waiting] == [("stalled", "ACME-1")]
    assert read(store, sessions=gone, quiet=frozenset({"ACME-1"})).waiting == []


def test_read_passes_the_restart_counts_to_the_queue():
    store = alpha()
    started(store, "s1")
    gone = (hand("ACME-1", "failed", None),)
    assert [(i.kind, i.ref) for i in read(store, sessions=gone, restarts={"ACME-1": 1}).waiting] == [
        ("stalled", "ACME-1")
    ]
    assert read(store, sessions=gone, restarts={"ACME-1": 0}).waiting == []


def test_missing_clone_degrades_to_a_note():
    notes: list[str] = []
    policy = reading.policy_for(notes)({"labels": ["widgets"]})
    assert policy.second_signoff is False
    assert [n.startswith("no clone for widgets in ") for n in notes] == [True]


def test_two_open_features_load_no_chore_feature_from_their_signed_stories():
    store = setup()
    settings.put(store, "ACME", settings.Settings(features_in_progress=2))
    plan = manifest(after_merge=["rotate the webhook secret"])
    store.put_record("s1", Record(implplan.PURPOSE, "s1", "p1", "agent:implplan", plan))
    store.put_record("s1", Record(signoff.KIND, "s1", "c1:digest", "person:sess", {"answer": "Sign off"}))
    opened_next(store)
    found = read(store)
    assert found.feature is not None and found.notes == []
    assert (found.chores, found.facts["chores"]) == ([], 0)


def test_more_open_features_than_the_limit_are_named_in_a_note_and_left_unloaded():
    store = setup()
    opened_next(store)
    found = read(store)
    [note] = found.notes
    assert note.startswith("more features are open than the team's limit of 1: ")
    assert sorted([note.rsplit(": ", 1)[1], found.facts["feature"]]) == ["Alpha", "Beta"]


@pytest.mark.parametrize("name", ["Older", "Zeta"])
def test_the_feature_merged_last_stays_current_over_one_released_on_the_same_dates(name: str, state: Path):
    clock = Clock()
    store = released(store=FakeStore(now=clock))
    merged, clock.ms = clock.ms, clock.ms - 3_600_000
    older = create_id(f"ACME:{name}", "feature")
    store.create_project(older, "ACME", name, "", [FEATURE_LABEL])
    store.set_project_dates(older, "2026-11-16", "2026-11-23")
    store.create_issue("s9", "ACME", "Nine", "Outcome.", older, [])
    store.set_issue_state("s9", "Done")
    clock.ms = merged
    found = read(store)
    assert (found.facts["feature"], found.facts["release"]) == ("Alpha", False)
    assert [row["ref"] for row in found.facts["order"]] == ["ACME-1", "ACME-2"]
    for n in ("1", "2"):
        After(store).apply(["ACME-1", "done", n, "--note", "ran it", *TEAM])
    found = read(store)
    assert (found.facts["feature"], found.facts["release"]) == ("Alpha", True)


def test_a_story_row_carries_its_draft_until_it_is_taken():
    from deckhand import queue

    store = alpha(planning=True)
    store.put_record("s1", Record(queue.DRAFT, "s1", "d1", "agent:draft", {}))
    [saved] = [r for r in store.records("s1") if r.kind == queue.DRAFT]
    rows = {row["ref"]: row["draft"] for row in read(store).facts["order"]}
    assert rows == {"ACME-1": saved.at, "ACME-2": None}
    store.put_record("s1", Record(queue.TAKEN, "s1", "d1", "agent:captain", {}))
    assert [row["draft"] for row in read(store).facts["order"]] == [None, None]


@pytest.mark.parametrize("text", ['repository_label = "widgets"\nsecond_signoff = true\n', "bogus = 1\n"])
def test_one_git_show_per_clone_per_recompute(tmp_path: Path, text: str):
    clone = tmp_path / "widgets"
    publish(clone, {".claude/deckhand.toml": text})
    calls: list[list[str]] = []

    def runner(argv, cwd=None, stdin=None):
        calls.append(argv)
        return git.run(argv, cwd, stdin)

    notes: list[str] = []
    policy = reading.policy_for(notes, {"widgets": clone}, runner)
    found = [policy({"labels": ["widgets"]}).second_signoff for _ in range(3)]
    assert found == [False] * 3
    assert [argv[:2] for argv in calls].count(["git", "show"]) == 1
    assert len(notes) == (0 if text.startswith("repository") else 1)


def test_second_signoff_comes_from_the_team_settings(tmp_path: Path):
    clone = tmp_path / "widgets"
    publish(clone, {".claude/deckhand.toml": 'repository_label = "widgets"\n'})
    policy = reading.policy_for([], {"widgets": clone}, held=settings.Settings(1, True))
    assert policy({"labels": ["widgets"]}).second_signoff is True
    store = building()
    settings.put(store, "ACME", settings.Settings(2, True))
    assert read(store).settings == settings.Settings(2, True)


def test_a_policy_missing_on_origin_is_read_once_per_recompute(tmp_path: Path):
    clone = tmp_path / "widgets"
    publish(clone, {"README.md": "widgets\n"})
    calls: list[list[str]] = []

    def runner(argv, cwd=None, stdin=None):
        calls.append(argv)
        return git.run(argv, cwd, stdin)

    notes: list[str] = []
    policy = reading.policy_for(notes, {"widgets": clone}, runner)
    assert [policy({"labels": ["widgets"]}) for _ in range(3)] == [Policy("")] * 3
    assert calls == [
        ["git", "show", "origin/HEAD:.claude/deckhand.toml"],
        ["git", "rev-parse", "--git-dir"],
        ["git", "rev-parse", "--verify", "--quiet", "origin/HEAD"],
    ]
    assert notes == [f"{clone / '.claude/deckhand.toml'}: not on origin's default branch"]


def test_two_owned_features_each_read_as_primary_for_their_owner():
    store = building()
    settings.put(store, "ACME", settings.Settings(features_in_progress=2))
    beta = opened_next(store)
    store.set_project_lead(create_id("ACME:Alpha", "feature"), ME)
    store.set_project_lead(beta, "viewer-2")
    other = store.operator("viewer-2", "viewer-2")
    for held, mine, theirs in ((store, "Alpha", "Beta"), (other, "Beta", "Alpha")):
        found = read(held, person=lambda held=held: held)
        assert found.feature is not None and found.feature.project["name"] == mine
        assert [f.project["name"] for f in found.crewed] == [mine]
        assert [f.project["name"] for f in found.others] == [theirs]
        assert found.held == found.crewed and found.notes == []


def test_an_open_feature_this_operator_does_not_crew_is_never_a_chore_feature():
    store = setup()
    plan = manifest(after_merge=["rotate the webhook secret"])
    store.put_record("s1", Record(implplan.PURPOSE, "s1", "p1", "agent:implplan", plan))
    store.put_record("s1", Record(signoff.KIND, "s1", "c1:digest", "person:sess", {"answer": "Sign off"}))
    store.set_project_lead(create_id("ACME:Alpha", "feature"), ME)
    other = store.operator("viewer-2", "viewer-2")
    found = read(other, person=lambda: other)
    assert (found.chores, found.facts["chores"], found.crewed) == ([], 0, [])
    assert [f.project["name"] for f in found.others] == ["Alpha"]


def test_mapped_changes_each_feature_once_and_keeps_the_primary_first():
    store = building()
    settings.put(store, "ACME", settings.Settings(features_in_progress=2))
    opened_next(store)
    found = read(store)
    names: list[str] = []

    def change(feature):
        names.append(feature.project["name"])
        return features.refreshed(feature, {})

    kept = found.mapped(change)
    assert sorted(names) == ["Alpha", "Beta"]
    assert [f.project["name"] for f in kept.crewed] == [f.project["name"] for f in found.crewed]
    assert len(kept.crewed) == 2
    assert kept.crewed[0] is kept.feature and kept.feature is not found.feature


def test_the_facts_name_each_open_feature_with_its_owner_and_who_it_waits_on():
    store = building()
    settings.put(store, "ACME", settings.Settings(features_in_progress=2))
    beta = opened_next(store)
    store.set_project_lead(create_id("ACME:Alpha", "feature"), ME)
    store.set_project_lead(beta, "viewer-2")
    found = read(store)
    rows = [{key: value for key, value in row.items() if key != "budget"} for row in found.facts["features"]]
    assert rows == [
        {"name": "Alpha", "owner": ME, "phase": "building", "mine": True, "waiting_on": None},
        {"name": "Beta", "owner": "viewer-2", "phase": "planning", "mine": False, "waiting_on": "viewer-2"},
    ]
    assert [row["budget"]["project"] for row in found.facts["features"]] == [create_id("ACME:Alpha", "feature"), beta]


def test_only_an_operator_outside_the_crew_waits_on_the_owner_for_an_approval_due():
    store = building()
    store.set_project_lead(create_id("ACME:Alpha", "feature"), "viewer-2")
    store.set_issue_text("s2", "Receipts by email", "Outcome: a receipt is sent.")
    assert [f["waiting_on"] for f in read(store).facts["features"]] == ["viewer-2"]
    joined(store, ME)
    assert [f["waiting_on"] for f in read(store).facts["features"]] == [None]


def test_a_lead_with_no_name_reads_as_a_teammate_in_the_facts():
    store = building()
    store.set_project_lead(create_id("ACME:Alpha", "feature"), "viewer-2")
    store._projects[create_id("ACME:Alpha", "feature")]["lead_name"] = None
    assert [f["owner"] for f in read(store).facts["features"]] == ["a teammate"]


def test_a_started_feature_with_every_story_finished_is_not_named_in_the_over_limit_note():
    store = setup()
    store.set_project_lead(create_id("ACME:Alpha", "feature"), ME)
    opened_next(store)
    store.set_issue_state("s3", "Done")
    found = read(store)
    assert found.notes == [] and found.facts["feature"] == "Alpha"
    assert [f["name"] for f in found.facts["features"]] == ["Alpha"]


def test_the_board_lists_another_operators_stories_under_team_from_the_snapshot_the_engine_writes():
    store = building()
    settings.put(store, "ACME", settings.Settings(features_in_progress=2))
    beta = opened_next(store)
    store.set_project_lead(create_id("ACME:Alpha", "feature"), ME)
    store.set_project_lead(beta, "viewer-2")
    store.assign("s3", "viewer-2")
    found = read(store)
    snapshot = status.snapshot("2026-11-17T12:00:00.000Z", "ACME", found.facts, [], [])
    assert status._valid(snapshot)
    lines = frame.render(
        board.build(snapshot, Fleet([]), 1795000000.0, 1794964000.0, brief.ASCII), brief.ASCII, 100, None
    )
    rows = [line.text.rstrip() for line in lines]
    start = next(i for i, text in enumerate(rows) if text.startswith("-- team  "))
    assert [text.split()[1] for text in rows[start + 1 : start + 2]] == ["ACME-3"]
    assert "viewer-2" in rows[start + 1]
    assert [row["ref"] for row in snapshot["stories"]] == ["ACME-1", "ACME-2"]


def teammate_feature() -> tuple[FakeStore, dict]:
    store = building()
    settings.put(store, "ACME", settings.Settings(features_in_progress=2))
    beta = opened_next(store)
    store.set_project_lead(create_id("ACME:Alpha", "feature"), ME)
    store.set_project_lead(beta, "viewer-2")
    store.create_issue("s4", "ACME", "Refunds by email", "Outcome.", beta, [])
    store.relate("s3", "s4")
    store.assign("s3", "viewer-2")
    store.assign("s4", "viewer-2")
    store.put_record("s3", Record(implplan.PURPOSE, "s3", "p1", "agent:implplan", manifest()))
    found = read(store)
    return store, status.snapshot("2026-11-17T12:00:00.000Z", "ACME", found.facts, [], [])


def test_a_teammates_story_carries_its_blockers_and_the_stage_the_reader_can_see():
    _, snapshot = teammate_feature()
    rows = {row["ref"]: row for row in snapshot["team_stories"]}
    assert rows["ACME-3"]["blocked_by"] == []
    assert rows["ACME-4"]["blocked_by"] == ["ACME-3"]
    assert rows["ACME-3"]["stage"]["name"] == "building"
    assert rows["ACME-4"]["stage"] is None


def test_a_teammates_story_in_review_shows_the_stage_linear_says():
    store, _ = teammate_feature()
    store.set_issue_state("s3", "In Review")
    found = read(store)
    row = next(r for r in found.facts["team_stories"] if r["ref"] == "ACME-3")
    assert row["stage"]["name"] == "in review"


def test_a_released_feature_has_no_budget():
    store = building()
    for story in ("s1", "s2"):
        store.set_issue_state(story, "Done")
    found = reading.read(store, lambda: store, "ACME", Fleet([]), LOCAL, datetime(2026, 12, 1, tzinfo=UTC))
    assert found.facts["feature"] == "Alpha" and found.facts["budget"] is None


def test_team_records_cost_no_request(linear: Serve):
    store = building()
    served = linear(store)
    before = Counter(queries(served))
    engine_read()
    plain = Counter(queries(served)) - before
    store.set_issue_state("s1", "Done")
    cuts.cut(store, "ACME", features.of_project(store, "ACME", P1), "deadline", "viewer-1", "n1")
    store.put_record("s2", Record(cuts.PULL_CLOSED, "acme-2-orders", "acme-2-orders", "agent:engine", {}))
    before = Counter(queries(served))
    found = engine_read()
    assert (Counter(queries(served)) - before) - plain == Counter()
    assert [key for key in found.team_records if key[0] == cuts.KIND] == [(cuts.KIND, f"{P1}:s2")]
    assert found.closed_pulls == frozenset({"s2"})


def test_a_feature_closes_while_another_is_open():
    store = released([])
    store.set_project_lead(P1, ME)
    opened_next(store)
    found = read(store)
    assert [f["name"] for f in found.facts["features"]] == ["Beta"]
    assert [f.project["id"] for f in found.closing if close.due(f)] == [P1]
    assert all(f.project["id"] != P1 for f in found.held)


def closed_record(project: str, name: str) -> Record:
    data = {"name": name, "url": "", "classes": {}, "at": "2026-10-30T00:00:00Z", "crew": [ME]}
    return Record(close.CLOSED, project, "1", "agent:engine", data)


def test_closing_loads_only_unclosed_features(linear: Serve):
    store = building()
    home = settings.issue_id("ACME")
    served = linear(store)
    before = Counter(queries(served))
    engine_read()
    plain = Counter(queries(served)) - before
    for n in range(5):
        finished(store, f"Past{n}", f"2026-10-{10 + n:02d}", f"2026-10-{17 + n:02d}")
        project = create_id(f"ACME:Past{n}", "feature")
        store.put_record(home, Record("clock", project, "1", "person:feature", {"started": "2026-10-10T00:00:00Z"}))
        store.put_record(home, closed_record(project, f"Past{n}"))
    before = Counter(queries(served))
    engine_read()
    assert Counter(queries(served)) - before == plain
    finished(store, "Late", "2026-11-02", "2026-11-09")
    late = create_id("ACME:Late", "feature")
    store.set_project_lead(late, ME)
    store.put_record(home, Record("clock", late, "1", "person:feature", {"started": "2026-11-02T00:00:00Z"}))
    before = Counter(queries(served))
    found = engine_read()
    assert [f.project["id"] for f in found.closing] == [late]
    assert Counter(queries(served)) - before == plain + Counter({"ProjectIssues": 1})
    store.put_record(home, closed_record(late, "Late"))
    before = Counter(queries(served))
    assert engine_read().closing == []
    assert Counter(queries(served)) - before == plain


def test_an_all_cut_feature_is_not_ready_to_release():
    store = building()
    for story in ("s1", "s2"):
        store.set_issue_state(story, "Canceled")
    found = read(store)
    assert found.feature is not None and found.feature.project["id"] == P1
    assert found.facts["release"] is False
    store.set_issue_state("s1", "Done")
    assert read(store).facts["release"] is True


def test_a_feature_with_its_close_record_is_not_ready_to_release():
    store = building()
    store.set_issue_state("s1", "Done")
    store.set_issue_state("s2", "Done")
    assert read(store).facts["release"] is True
    store.put_record(settings.issue_id("ACME"), closed_record(P1, "Alpha"))
    found = read(store)
    assert (found.facts["feature"], found.facts["release"]) == ("Alpha", False)


def test_a_story_merged_while_linear_lags_shows_done_with_linears_state():
    from deckhand import merged

    store = alpha()
    store.assign("s1", ME)
    data = {"answer": "Sign off", "by": ME, "repo": "acme/widgets"}
    store.put_record("s1", Record(signoff.KIND, "s1", "c2:v", "person:s", data))
    [issue] = store.issues(["s1"])
    merged.settle(store, issue, {"number": 7, "url": "https://github.com/acme/widgets/pull/7", "headRefOid": "c2"})
    rows = {row["ref"]: row for row in read(store).facts["order"]}
    assert (rows["ACME-1"]["state"], rows["ACME-1"].get("linear_state")) == ("Done", issue["state"])
    assert "linear_state" not in rows["ACME-2"]


def test_a_story_moved_back_into_a_feature_it_was_cut_from_is_named_in_a_note():
    store = building()
    store.set_issue_state("s1", "Done")
    cuts.cut(store, "ACME", features.of_project(store, "ACME", P1), "deadline", "viewer-1", "n1")
    assert not [n for n in read(store).notes if "cut from" in n]
    store.set_issue_project("s2", P1)
    assert [n for n in read(store).notes if "cut from" in n] == [
        "ACME-2 was cut from Alpha and is back in it, so it starts no hand there"
    ]


def test_spike_answers_are_read_only_while_a_spike_session_is_listed():
    store = setup()
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    key = spikes.key(P1, "Does the queue keep order?")
    store.put_document(spikes.answer_id(P1, key), P1, spikes.TITLE + "Does the queue keep order?", "Yes.")
    stopped = Session("id-x", fleet.spike_name(key), "sid-x", "/w", "", "stopped", None, None)
    assert reading.answered(store, [feature], Fleet([], "")) == frozenset()
    assert reading.answered(store, [feature], Fleet([stopped], "")) == frozenset({key})
