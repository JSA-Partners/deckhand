from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from deckhand import approval, chores, features, implplan, models, ops, signoff
from deckhand.features import (
    FEATURE_LABEL,
    Feature,
    Phase,
    current,
    is_feature,
    load,
    needs_draft,
    open_feature,
    phase,
    replanning,
    team_features,
)
from deckhand.ops import create_id
from deckhand.records import Record
from deckhand.step import Refusal
from deckhand.store.cached import CachedStore
from deckhand.store.fake import FakeStore
from tests.conftest import CountingStore
from tests.test_chores import released
from tests.test_clock import SETTINGS, budgeted
from tests.test_feature_approval import P1, approve_everything, setup
from tests.test_shared import legacy, opened, two_stories
from tests.test_step_after import CHORES

KIND = features.APPROVAL

APPROVAL = Record("feature-approval", "p", "1", "me", {})
SHARED = {(KIND, "p"): APPROVAL}


def story(id: str, state: str = "Backlog") -> dict:
    return {"id": id, "state": state}


def project(start: str | None = "2026-11-16") -> dict:
    return {"id": "p", "name": "Feature", "description": "", "start_date": start, "target_date": None}


def test_phase_parked_planning_building_released():
    assert phase(Feature(project(None))) is Phase.PARKED
    assert phase(Feature(project(), [story("a")])) is Phase.PLANNING
    assert phase(Feature(project())) is Phase.PLANNING
    assert phase(Feature(project(), [story("a"), story("b")], {}, "1", SHARED)) is Phase.BUILDING
    assert phase(Feature(project(), [story("a"), story("b")], {"a": []})) is Phase.PLANNING
    done = [story("a", "Done"), story("b", "Canceled"), story("c", "Duplicate")]
    assert phase(Feature(project(), done)) is Phase.RELEASED


def test_a_plan_changed_after_approval_keeps_building_and_waits_for_reapproval():
    stories = [story("a"), story("b")]
    current = Feature(project(), stories, {}, "1", SHARED)
    assert (phase(current), current.approved_once, current.reapproval_due, replanning(current)) == (
        Phase.BUILDING,
        True,
        False,
        False,
    )
    changed = Feature(project(), stories, {}, "2", SHARED)
    assert (phase(changed), changed.approved_once, changed.reapproval_due, replanning(changed)) == (
        Phase.BUILDING,
        True,
        True,
        True,
    )
    never = Feature(project(), stories, {}, "1")
    assert (phase(never), never.approved_once, never.reapproval_due, replanning(never)) == (
        Phase.PLANNING,
        False,
        False,
        True,
    )
    released = Feature(project(), [story("a", "Done")], {}, shared=SHARED)
    assert (phase(released), replanning(released)) == (Phase.RELEASED, False)


def test_only_an_unbuilt_undrafted_open_story_needs_a_draft_while_reapproval_is_due():
    built = Record("hand-start", "b", "", "agent:hand", {"kind": "story"})
    drafted = Record("draft-taken", "c", "d1", "agent:captain", {})
    stories = [story("a"), story("b"), story("c"), story("d", "Done")]
    records = {"a": [], "b": [built], "c": [drafted], "d": []}
    due = Feature(project(), stories, records, "2", SHARED)
    assert [s["id"] for s in stories if needs_draft(due, s)] == ["a"]
    current = Feature(project(), stories, records, "1", SHARED)
    assert [s["id"] for s in stories if needs_draft(current, s)] == []


def opened_feature(store: FakeStore, name: str) -> str:
    id = create_id(f"ACME:{name}", "feature")
    store.create_project(id, "ACME", name, "", [FEATURE_LABEL])
    store.set_project_dates(id, "2026-11-16", "2026-11-23")
    return id


def named(found: Feature | None) -> str | None:
    return found.project["name"] if found is not None else None


def test_open_feature_takes_the_only_one_then_the_owned_then_the_crewed_then_refuses():
    store = FakeStore()
    assert open_feature(store, "ACME", "viewer-1") is None
    alpha = opened_feature(store, "Alpha")
    assert named(open_feature(store, "ACME", "viewer-2")) == "Alpha"
    beta = opened_feature(store, "Beta")
    store.set_project_lead(alpha, "viewer-1")
    assert named(open_feature(store, "ACME", "viewer-1")) == "Alpha"
    assert named(open_feature(store, "ACME", "viewer-3")) == "Beta"
    store.set_project_lead(beta, "viewer-2")
    assert named(open_feature(store, "ACME", "viewer-2")) == "Beta"
    for me in ("viewer-3", None):
        with pytest.raises(Refusal, match=r"(?=.*Alpha)(?=.*Beta)"):
            open_feature(store, "ACME", me)


def test_open_features_past_the_limit_are_named_not_loaded(counting_store: Callable[[FakeStore], CountingStore]):
    store = FakeStore()
    alpha, beta, gamma = (opened_feature(store, name) for name in ("Alpha", "Beta", "Gamma"))
    store.set_project_lead(gamma, "viewer-1")
    for id in (alpha, beta, gamma):
        store.create_issue(f"s-{id}", "ACME", "Story", "", id, [])
    counting = counting_store(store)
    found, left = features.open_features(CachedStore(counting), "ACME", "viewer-1", 2)
    rest = sorted((alpha, beta))
    names = {alpha: "Alpha", beta: "Beta"}
    assert [f.project["name"] for f in found] == ["Gamma", names[rest[0]]]
    assert left == [names[rest[1]]]
    assert [call[1] for call in counting.log if call[0] == "project_issues"] == [(gamma,), (rest[0],)]
    found, left = features.open_features(CachedStore(counting), "ACME", "viewer-1", 3)
    assert (sorted(f.project["name"] for f in found), left) == (["Alpha", "Beta", "Gamma"], [])
    found, left = features.open_features(CachedStore(counting), "ACME")
    assert (sorted(f.project["name"] for f in found), left) == (["Alpha", "Beta", "Gamma"], [])


def test_current_never_refuses_on_more_than_one_open_feature():
    store = FakeStore()
    opened_feature(store, "Alpha")
    opened_feature(store, "Beta")
    first, second = (f.project for f in features.open_features(store, "ACME")[0])
    store.set_project_lead(second["id"], "viewer-2")
    assert named(current(store, "ACME", lambda: "viewer-2")) == second["name"]
    assert named(current(store, "ACME", lambda: "viewer-3")) == named(current(store, "ACME")) == first["name"]


def test_current_is_the_open_feature_else_the_newest_released():
    store = FakeStore()
    assert current(store, "ACME") is None
    for n, (name, start) in enumerate((("Alpha", "2026-11-02"), ("Beta", "2026-11-09"), ("Gamma", None))):
        id = create_id(f"ACME:{name}", "feature")
        store.create_project(id, "ACME", name, "", [FEATURE_LABEL])
        store.set_project_dates(id, start, None)
        store.create_issue(f"s{n}", "ACME", name, "", id, [])
        if start:
            store.set_issue_state(f"s{n}", "Done")
    found = current(store, "ACME")
    assert found is not None and found.project["name"] == "Beta"
    store.set_project_dates(create_id("ACME:Gamma", "feature"), "2026-11-16", None)
    found = current(store, "ACME")
    assert found is not None and (found.project["name"], phase(found)) == ("Gamma", Phase.PLANNING)


def test_current_is_the_released_feature_with_the_latest_target_date_then_the_last_merge():
    store = FakeStore()
    dates = {
        "Later": ("2026-11-02", "2026-11-20"),
        "Same": ("2026-11-02", "2026-11-20"),
        "Undated": ("2026-11-30", None),
    }
    for name, (start, target) in dates.items():
        id = create_id(f"ACME:{name}", "feature")
        store.create_project(id, "ACME", name, "", [FEATURE_LABEL])
        store.set_project_dates(id, start, target)
        store.create_issue(f"s-{name}", "ACME", name, "", id, [])
        store.set_issue_state(f"s-{name}", "Done")
    found = current(store, "ACME")
    assert found is not None and found.project["name"] == "Same"
    store.set_issue_state("s-Later", "Canceled")
    store.set_issue_state("s-Later", "Done")
    found = current(store, "ACME")
    assert found is not None and found.project["name"] == "Later"


def test_renamed_project_stays_a_feature():
    store = FakeStore()
    id = create_id("ACME:Alpha", "feature")
    store.create_project(id, "ACME", "Alpha", "", [FEATURE_LABEL])
    store._projects[id]["name"] = "Alpha renamed in Linear"
    [found] = team_features(store, "ACME")
    assert found["id"] == id and is_feature(found)


def test_unlabeled_project_is_not_a_feature():
    store = FakeStore()
    store.create_project(create_id("ACME:Alpha", "feature"), "ACME", "Alpha", "", ["other"])
    assert team_features(store, "ACME") == []


def test_approval_waits_for_the_budget():
    store = setup()
    store.put_record(SETTINGS, Record("budget", P1, "v0", "person:s", {"answer": "nothing", "weeks": 0}))
    assert "the budget is not set" in approval.approval_gaps(store, "ACME", open_feature(store, "ACME"))
    budgeted(store)
    approve_everything(store)


def test_building_ignores_canceled_and_duplicate_stories():
    stories = [story("a"), story("b", "Canceled"), story("c", "Duplicate")]
    assert phase(Feature(project(), stories, {}, "1", SHARED)) is Phase.BUILDING
    assert phase(Feature(project(), [*stories[1:], story("d")], {})) is Phase.PLANNING
    assert phase(Feature(project(), stories, {})) is Phase.PLANNING


def started_feature(store: FakeStore, name: str, states: list[str]) -> None:
    id = create_id(f"ACME:{name}", "feature")
    store.create_project(id, "ACME", name, "", [FEATURE_LABEL])
    store.set_project_dates(id, "2026-11-16", None)
    for n, state in enumerate(states):
        store.create_issue(f"{name}_{n}", "ACME", name, "", id, [])
        store.set_issue_state(f"{name}_{n}", state)


def test_a_released_feature_reads_only_its_issues(counting_store: Callable[[FakeStore], CountingStore]):
    fake = FakeStore()
    started_feature(fake, "Alpha", ["Done", "Done"])
    counting = counting_store(fake)
    store = CachedStore(counting)
    found = load(store, store.team_projects("ACME")[0])
    assert phase(found) is Phase.RELEASED
    assert counting.calls["project_issues"] == 1
    assert "project_documents" not in counting.calls


def test_current_with_three_released_and_one_open_feature_reads_each_project_once(
    counting_store: Callable[[FakeStore], CountingStore],
):
    fake = FakeStore()
    for name in ("Alpha", "Beta", "Gamma"):
        started_feature(fake, name, ["Done"])
    started_feature(fake, "Delta", ["Backlog"])
    counting = counting_store(fake)
    store = CachedStore(counting)
    found = current(store, "ACME")
    assert found is not None and found.project["name"] == "Delta"
    assert counting.calls["project_issues"] == 1
    assert counting.calls["project_documents"] == 1


def test_current_with_no_open_feature_loads_only_the_released_ones_on_the_latest_dates(
    counting_store: Callable[[FakeStore], CountingStore],
):
    fake = FakeStore()
    for name in ("Alpha", "Beta", "Gamma"):
        started_feature(fake, name, ["Done"])
    fake.set_project_dates(create_id("ACME:Alpha", "feature"), "2026-11-09", None)
    counting = counting_store(fake)
    found = current(CachedStore(counting), "ACME")
    assert found is not None and found.project["name"] == "Gamma"
    assert counting.calls["project_issues"] == 1


def test_one_released_feature_on_the_latest_dates_reads_no_last_merge(
    counting_store: Callable[[FakeStore], CountingStore],
):
    fake = FakeStore()
    for name in ("Alpha", "Beta"):
        started_feature(fake, name, ["Done"])
    fake.set_project_dates(create_id("ACME:Alpha", "feature"), "2026-11-09", None)
    counting = counting_store(fake)
    found = current(CachedStore(counting), "ACME")
    assert found is not None and found.project["name"] == "Beta"
    assert counting.calls.get("last_merges", 0) == 0


def test_open_feature_loads_no_released_project(counting_store: Callable[[FakeStore], CountingStore]):
    fake = FakeStore()
    for name in ("Alpha", "Beta"):
        started_feature(fake, name, ["Done"])
    counting = counting_store(fake)
    assert open_feature(CachedStore(counting), "ACME") is None
    assert "project_issues" not in counting.calls


def test_phase_of_an_open_feature_is_unchanged(counting_store: Callable[[FakeStore], CountingStore]):
    fake = FakeStore()
    started_feature(fake, "Alpha", ["Backlog"])
    store = CachedStore(counting_store(fake))
    found = load(store, store.team_projects("ACME")[0])
    assert phase(found) is Phase.PLANNING
    assert found.version is not None
    held = Record("feature-approval", found.project["id"], found.version, "me", {})
    approved = Feature(found.project, found.stories, found.records, found.version, {(KIND, found.project["id"]): held})
    assert phase(approved) is Phase.BUILDING


def alpha(store: FakeStore, *names: str) -> str:
    id = opened_feature(store, "Alpha")
    for name in names:
        store.create_issue(name, "ACME", name, "Outcome.", id, [])
    return id


def approve(store: FakeStore, issue: str, project: str, by: str = "viewer-1") -> Record:
    found = load(store, store.project(project))
    record = Record(KIND, project, found.version, "person:s", {"by": by, "name": by.title()})
    ops.ensure_record(store, issue, record)
    return record


def test_a_story_added_after_approval_makes_reapproval_due():
    store = FakeStore()
    id = alpha(store, "s1")
    approve(store, "s1", id)
    approved = load(store, store.project(id))
    assert (phase(approved), approved.reapproval_due) == (Phase.BUILDING, False)
    store.create_issue("s2", "ACME", "Two", "Outcome.", id, [])
    grown = load(store, store.project(id))
    assert (phase(grown), grown.reapproval_due, store.records("s2")) == (Phase.BUILDING, True, [])


def test_the_newest_approval_on_any_story_of_the_feature_wins():
    store = FakeStore()
    id = alpha(store, "s1", "s2")
    old = approve(store, "s1", id)
    store.set_issue_text("s1", "One, reworded", "Outcome.")
    new = approve(store, "s2", id)
    found = load(store, store.project(id))
    assert old.version != new.version
    assert (found.approval, found.approval.version, found.reapproval_due) == (new, new.version, False)


def test_owner_is_the_lead_then_the_approver_then_none():
    store = FakeStore()
    id = alpha(store, "s1")
    assert features.owner(load(store, store.project(id))) == (None, None)
    approve(store, "s1", id, "viewer-2")
    assert features.owner(load(store, store.project(id))) == ("viewer-2", "Viewer-2")
    store.set_project_lead(id, "viewer-3")
    assert features.owner(load(store, store.project(id))) == ("viewer-3", "viewer-3")


def test_the_anchor_is_the_first_live_story_by_build_order():
    store = FakeStore()
    id = alpha(store, "s1", "s2", "s3")
    store.relate("s2", "s1")
    assert features.anchor(store, load(store, store.project(id)))["id"] == "s2"
    store.set_issue_state("s2", "Canceled")
    assert features.anchor(store, load(store, store.project(id)))["id"] == "s1"


def test_a_second_operator_reads_the_same_phase_and_version():
    store = FakeStore()
    id = alpha(store, "s1", "s2")
    approve(store, "s1", id)
    other = store.operator("viewer-2", "Bea")
    mine, theirs = load(store, store.project(id)), load(other, other.project(id))
    assert (phase(mine), mine.version, mine.approval) == (phase(theirs), theirs.version, theirs.approval)
    assert (phase(theirs), theirs.reapproval_due) == (Phase.BUILDING, False)


def test_feature_records_survive_an_archived_anchor(tmp_path):
    fake = two_stories()
    store, _ = opened(tmp_path, fake)
    project = store.project("p1")
    record = Record(KIND, "p1", load(store, project).version, "person:s", {"by": "user-a"})
    store.put_record("s1", record)
    fake.cancel_issue("s1")
    fake.archive_issue("s1")
    reader, _ = opened(tmp_path, fake, "b")
    found = load(reader, reader.project("p1"))
    assert [s["id"] for s in found.stories] == ["s2"]
    assert (found.approval, phase(found)) == (record, Phase.BUILDING)


def test_a_migrated_approval_on_a_canceled_lowest_story_reads_building_with_no_reapproval_due(tmp_path):
    fake = two_stories()
    fake.set_issue_state("s1", "Canceled")
    store, _ = opened(tmp_path, fake)
    version = load(store, store.project("p1")).version
    for issue in ("s1", "s2"):
        legacy(tmp_path / "a.db", issue, Record(KIND, "p1", version, "person:s", {"by": "user-a"}))
    before = load(store, store.project("p1"))
    assert (phase(before), before.reapproval_due) == (Phase.BUILDING, False)
    assert store.flush(lambda _: None) == []
    assert [a["id"] for a in fake.attachments_of("s1")] != [] and fake.attachments_of("s2") == []
    after = load(store, store.project("p1"))
    assert (phase(after), after.reapproval_due, after.approval.version) == (Phase.BUILDING, False, version)


def test_a_reapproval_on_a_moved_anchor_wins_though_its_clock_is_behind():
    times = iter(["2026-11-20T10:00:00.000Z", "2026-11-20T09:00:00.000Z"])
    store = FakeStore(now=lambda: next(times))
    id = alpha(store, "s1", "s2")
    first = Record(KIND, id, "v1", "person:s", {"by": "viewer-1"})
    store.put_record("s1", first)
    again = Record(KIND, id, "v2", "person:s", {"by": "viewer-2"})
    store.put_record("s2", again)
    found = load(store, store.project(id))
    assert (found.approval, found.approval.seq) == (again, 2)


def test_a_versioned_approval_beats_a_newer_legacy_row(tmp_path):
    fake = two_stories()
    fake.create_issue("s3", "ACME", "Three", "Outcome.", "p1", [])
    store, _ = opened(tmp_path, fake)
    project = store.project("p1")
    first = Record(KIND, "p1", "v1", "person:s", {"by": "user-a"})
    store.put_record("s1", first)
    again = Record(KIND, "p1", "v2", "person:s", {"by": "user-a"})
    store.put_record("s2", again)
    legacy(tmp_path / "a.db", "s3", Record(KIND, "p1", "v0", "person:s", {"by": "user-a"}), "2999-01-01T00:00:00.000Z")
    assert [(r.version, r.seq) for i in ("s2", "s3") for r in store.records(i) if r.kind == KIND] == [
        ("v2", 2),
        ("v0", 0),
    ]
    found = load(store, project)
    assert (found.approval, found.approval.seq) == (again, 2)


def test_a_merged_story_keeps_the_plan_and_sign_off_of_the_owner_who_merged_it():
    store = released()
    [plan] = [r for r in store.records("s1") if r.kind == implplan.PURPOSE]
    store.put_record("s1", replace(plan, data=plan.data | {implplan.OWNER: store.viewer()["id"]}))
    store.assign("s1", None)
    feature = features.load(store, store.project(P1))
    assert chores.after_items(feature.records["s1"], "s1") == CHORES
    assert signoff.signed(feature.records["s1"], "s1") is not None
    assert chores.unsettled(feature) == len(CHORES)


def test_parked_features_follow_linears_order() -> None:
    store = FakeStore()
    for id, name, order in (("a", "Zulu", 1.0), ("b", "Alpha", 2.0), ("c", "Mike", 2.0), ("d", "Open", 0.5)):
        store.create_project(id, "ACME", name, "", [FEATURE_LABEL])
        store.set_project_sort_order(id, order)
    store.set_project_dates("d", "2026-11-16", "2026-11-23")
    assert [p["name"] for p in features.parked(store, "ACME")] == ["Zulu", "Alpha", "Mike"]


AUTHORS = ("person:s", "agent:captain", "agent:feature")


@settings(max_examples=200, deadline=None)
@given(st.lists(st.tuples(st.sampled_from(("s1", "s2")), st.sampled_from(AUTHORS), st.sampled_from("abc"))))
def test_only_a_person_approval_builds(writes: list[tuple[str, str, str]]):
    store = FakeStore()
    store.create_project("p1", "ACME", "Alpha", "", [FEATURE_LABEL])
    held: dict[str, tuple[int, str, str]] = {}
    for n, (issue, author, version) in enumerate(writes):
        store.put_record(issue, Record(KIND, "p1", version, author, {"answer": "Approve"}))
        held[issue] = (n, author, version)
    persons = sorted(w for w in held.values() if w[1].startswith("person:"))
    found = Feature({"id": "p1"}, shared=features.feature_records([store.records(i) for i in held])).approval
    assert (None if found is None else (found.author, found.version)) == (persons[-1][1:] if persons else None)


@pytest.mark.parametrize(
    "extra,rule",
    [
        ({"spec/A.cfg": "other"}, "spec/A.cfg has different text in the models of ACME-1 and ACME-2"),
        ({"spec/Lock.cfg/x": "x"}, "path spec/Lock.cfg is both a file and a folder"),
        ({"spec/a.cfg": "a"}, "paths spec/A.cfg and spec/a.cfg differ only in case"),
    ],
)
def test_two_models_one_skeleton_cannot_write_together_are_a_gap(extra: dict, rule: str):
    from tests.test_models import layout, member, model, shape, with_model

    stories = [member("a", 1), member("b", 2)]
    store, feature = layout(stories, {"a": 3, "b": 3}, [("a", "b")])
    with_model(feature, "a", model())
    moved = json.loads(json.dumps(shape()).replace("spec/", "other/"))
    with_model(feature, "b", models.parse(json.dumps(moved | {"files": moved["files"] | extra})))
    found = approval.plain_gaps(store, "ACME", feature)
    assert f"ACME-1: the models of ACME-1 and ACME-2 cannot be written together: {rule}" in found
    with_model(feature, "b", models.parse(json.dumps(moved)))
    assert not [gap for gap in approval.plain_gaps(store, "ACME", feature) if "written together" in gap]


def test_a_released_tie_breaks_on_a_merge_linear_lags_on():
    from deckhand import merged
    from deckhand.records import Record

    store = FakeStore()
    for name in ("Alpha", "Beta"):
        id = create_id(f"ACME:{name}", "feature")
        store.create_project(id, "ACME", name, "", [FEATURE_LABEL])
        store.set_project_dates(id, "2026-11-02", "2026-11-20")
        store.create_issue(f"s-{name}", "ACME", name, "", id, [])
    store.set_issue_state("s-Beta", "Done")
    store.assign("s-Alpha", "viewer-1")
    store.put_record("s-Alpha", Record("sign-off", "s-Alpha", "c2:v", "person:s", {"answer": "Sign off"}))
    [alpha] = store.issues(["s-Alpha"])
    merged.settle(store, alpha, {"number": 7, "url": "https://github.com/acme/widgets/pull/7", "headRefOid": "c2"})
    found = current(store, "ACME")
    assert found is not None and found.project["name"] == "Alpha"
