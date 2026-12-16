from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from deckhand import (
    answers,
    crew,
    cuts,
    decisions,
    dialogs,
    feature_items,
    features,
    fleet,
    ops,
    order,
    pins,
    planning,
    queue,
    settings,
    signoff,
    spikes,
    startable,
    tiers,
    versions,
)
from deckhand.features import FEATURE_LABEL
from deckhand.linear.client import LinearError
from deckhand.ops import create_id
from deckhand.records import Record
from deckhand.step import Refusal
from deckhand.steps.draft import Draft
from deckhand.steps.feature import Feature
from deckhand.steps.plan import Plan
from deckhand.steps.stories import Stories
from deckhand.store.fake import FakeStore, WriteFailed
from deckhand.store.local import default_path
from deckhand.store.state import LocalState
from tests.test_clock import started

P1 = create_id("ACME:Alpha", "feature")

TEAM = ["--team-key", "ACME"]


def story_id(key: str) -> str:
    return create_id(P1, "story:" + key)


def entry(key: str, **over: object) -> dict:
    found: dict = {
        "key": key,
        "title": f"Story {key}",
        "outcome": f"Outcome of {key}.",
        "repository": "widgets",
        "depends_on": [],
        "unknowns": [],
        "new_here": [],
        "tier": "none",
    }
    return {**found, **over}


def setup() -> FakeStore:
    store = FakeStore()
    store.add_repository_label("ACME", "widgets")
    store.create_project(P1, "ACME", "Alpha", "", [FEATURE_LABEL])
    store.set_project_dates(P1, "2026-11-16", "2026-11-23")
    started(store, "2026-11-16T00:00:00Z", P1)
    return store


def run(store: FakeStore, tmp_path: Path, entries: object, *more: str) -> None:
    path = tmp_path / "map.json"
    path.write_text(json.dumps(entries))
    Stories(store).apply([*TEAM, *more, "--file", str(path)])


def test_map_creates_stubs_with_labels_and_blockers(tmp_path: Path):
    store = setup()
    run(
        store,
        tmp_path,
        [
            entry("api", unknowns=["rate limits"], new_here=["queue"]),
            entry("ui", depends_on=["api"]),
        ],
    )
    api, ui = store.issue(story_id("api")), store.issue(story_id("ui"))
    assert api is not None and ui is not None
    assert api["project"] == P1
    assert api["team"] == "ACME"
    assert api["title"] == "Story api"
    assert api["labels"] == ["widgets"]
    assert "Outcome of api." in api["description"]
    assert "- rate limits" in api["description"]
    assert "- queue" in api["description"]
    assert store.relations(story_id("api")) == [(story_id("api"), story_id("ui"))]
    [stub] = [r for r in store.records(story_id("api")) if r.kind == "stub"]
    assert stub.subject == "api"
    assert stub.data == {
        "unknowns": ["rate limits"],
        "new_here": ["queue"],
        "decisions": [],
        "after_merge": [],
        "description": api["description"],
    }


ITEM = {
    "item": "Keep orders in one table",
    "draft": "Yes",
    "ask": "Keep orders in one table?",
    "name": "One orders table",
    "why": "One table keeps the joins simple.",
}
CUSTOMER = {
    "item": "Keep email addresses",
    "customer_data": True,
    "ask": "Keep customer email addresses?",
    "name": "Email addresses",
}


def drafted(**over: object) -> dict:
    return {**ITEM, **over}


def test_map_keeps_expected_decisions_in_the_stub_and_reruns_write_nothing(tmp_path: Path):
    store = setup()
    entries = [entry("api", decisions=[ITEM])]
    run(store, tmp_path, entries)
    [stub] = [r for r in store.records(story_id("api")) if r.kind == "stub"]
    assert stub.data["decisions"] == [ITEM]
    store.writes.clear()
    run(store, tmp_path, entries)
    assert store.writes == []


@pytest.mark.parametrize("bad", [1, "true", None])
def test_algorithm_must_be_a_bool(tmp_path: Path, bad: object):
    store = setup()
    store.writes.clear()
    with pytest.raises(Refusal, match="^entry 1 field algorithm must be true or false$"):
        run(store, tmp_path, [entry("api"), entry("ui", algorithm=bad)])
    assert store.writes == []


def test_an_algorithm_story_is_mapped_with_the_fact(tmp_path: Path):
    store = setup()
    run(store, tmp_path, [entry("api", algorithm=True)])
    [tier] = [r for r in store.records(story_id("api")) if r.kind == "tier"]
    assert tier.data["algorithm"] is True


@pytest.mark.parametrize(
    ("bad", "rule"),
    [
        ("Keep it", "^entry 1 field decisions must be a list"),
        (["Keep it"], "^entry 1 item 0 is not an object"),
        ([{"item": "Keep it"}], "^entry 1 item 0 needs draft"),
        ([drafted(draft=" ")], "^entry 1 item 0 field draft must be a non-empty string"),
        ([drafted(draft=3)], "^entry 1 item 0 field draft must be a non-empty string"),
        ([drafted(extra="x")], "^entry 1 item 0 has an unknown field extra"),
        ([drafted(ask="Keep orders in one table")], '^entry 1 item 0 ask is one question ending in "\\?"'),
        ([drafted(ask="Keep orders?\nIn one table?")], '^entry 1 item 0 ask is one question ending in "\\?"'),
    ],
)
def test_map_refuses_a_malformed_decisions_field(tmp_path: Path, bad: object, rule: str):
    store = setup()
    store.writes.clear()
    with pytest.raises(Refusal, match=rule):
        run(store, tmp_path, [entry("api"), entry("ui", decisions=bad)])
    assert store.writes == []


def test_a_decision_item_without_its_ask_is_refused_with_no_write(tmp_path: Path):
    store = setup()
    store.writes.clear()
    for field in ("ask", "name", "why"):
        bare = {k: v for k, v in ITEM.items() if k != field}
        with pytest.raises(Refusal, match=f"^entry 1 item 0 needs {field};"):
            run(store, tmp_path, [entry("api"), entry("ui", decisions=[bare])])
        assert store.writes == []
    with pytest.raises(Refusal, match="^entry 0 item 0 needs ask;"):
        run(store, tmp_path, [entry("api", decisions=[{k: v for k, v in CUSTOMER.items() if k != "ask"}])])
    assert store.writes == []


def test_an_ask_over_80_characters_is_refused(tmp_path: Path):
    store = setup()
    store.writes.clear()
    long = "Keep every order, refund and receipt of every customer in one table for the year?"
    with pytest.raises(Refusal) as refusal:
        run(store, tmp_path, [entry("api", decisions=[drafted(ask=long)])])
    assert str(refusal.value) == f"entry 0 item 0 ask is {len(long)} characters; at most 80"
    assert store.writes == []
    run(store, tmp_path, [entry("api", decisions=[drafted(ask=long[:79] + "?")])])


@pytest.mark.parametrize(("field", "limit"), [("name", 30), ("why", 100)])
def test_a_name_or_why_over_its_limit_is_refused_with_its_length(tmp_path: Path, field: str, limit: int):
    store = setup()
    store.writes.clear()
    with pytest.raises(Refusal) as refusal:
        run(store, tmp_path, [entry("api", decisions=[drafted(**{field: "x" * (limit + 1)})])])
    assert str(refusal.value) == f"entry 0 item 0 {field} is {limit + 1} characters; at most {limit}"
    assert store.writes == []


def test_a_customer_data_item_with_a_draft_or_why_refuses(tmp_path: Path):
    store = setup()
    store.writes.clear()
    for field, value in (("draft", "Yes"), ("why", "Because.")):
        with pytest.raises(Refusal, match=f"entry 1 item 0 is about customer data, so it takes no {field}"):
            run(store, tmp_path, [entry("api"), entry("ui", decisions=[{**CUSTOMER, field: value}])])
        assert store.writes == []
    bare = {**CUSTOMER, "customer_data": False}
    with pytest.raises(Refusal, match="entry 1 item 0 has a customer_data that is not true"):
        run(store, tmp_path, [entry("api"), entry("ui", decisions=[bare])])
    assert store.writes == []


def test_a_customer_data_item_is_kept_in_the_stub_without_a_draft(tmp_path: Path):
    store = setup()
    held = [CUSTOMER, drafted(item="Greeting", draft="Hello")]
    run(store, tmp_path, [entry("api", decisions=held)])
    [stub] = [r for r in store.records(story_id("api")) if r.kind == "stub"]
    assert stub.data["decisions"] == held
    assert versions.customer_items(store.records(story_id("api"))) == {"Keep email addresses"}
    assert versions.drafts(store.records(story_id("api"))) == {"Keep email addresses": "", "Greeting": "Hello"}


def test_map_refuses_a_decision_item_named_twice(tmp_path: Path):
    store = setup()
    store.writes.clear()
    twice = [drafted(item="Greeting wording", draft="Bonjour"), drafted(item="Greeting wording", draft="Hola")]
    with pytest.raises(Refusal, match="entry 1 item 1 repeats the item Greeting wording"):
        run(store, tmp_path, [entry("api"), entry("ui", decisions=twice)])
    assert store.writes == []


def test_stories_context_prints_each_field_limit(capsys: pytest.CaptureFixture[str]):
    store = setup()
    Stories(store).context(TEAM)
    shown = capsys.readouterr().out
    assert re.search(r'^    ask: .*ending in "\?", at most 80 characters', shown, re.MULTILINE)
    assert re.search(r"^    name: .*at most 30 characters", shown, re.MULTILINE)
    assert re.search(r"^    why: .*at most 100 characters", shown, re.MULTILINE)
    Stories(store).context([*TEAM, "--json"])
    held = json.loads(capsys.readouterr().out)["decision"]
    assert set(held) == {"item", "draft", "ask", "name", "why", "customer_data"}
    assert "at most 80 characters" in held["ask"]


def test_map_twice_writes_once(tmp_path: Path):
    store = setup()
    entries = [entry("api"), entry("ui", depends_on=["api"])]
    run(store, tmp_path, entries)
    store.writes.clear()
    run(store, tmp_path, entries)
    assert store.writes == []


class LinearRelations(FakeStore):
    def relate(self, blocker: str, blocked: str) -> None:
        if self.issue(blocker) is None or self.issue(blocked) is None:
            raise LinearError("INPUT_ERROR", "Entity not found: Issue")
        super().relate(blocker, blocked)


def linear_setup() -> LinearRelations:
    store = LinearRelations()
    store.add_repository_label("ACME", "widgets")
    store.create_project(P1, "ACME", "Alpha", "", [FEATURE_LABEL])
    store.set_project_dates(P1, "2026-11-16", "2026-11-23")
    started(store, "2026-11-16T00:00:00Z", P1)
    return store


def test_a_map_listing_a_story_before_its_blocker_links_them(tmp_path: Path):
    store = linear_setup()
    run(store, tmp_path, [entry("ui", depends_on=["api"]), entry("api")])
    assert store.relations(story_id("api")) == [(story_id("api"), story_id("ui"))]
    assert {r.kind for r in store.records(story_id("ui"))} >= {"stub", "tier", "state-chart"}


def test_a_rerun_finishes_what_a_failed_map_left(tmp_path: Path):
    store = linear_setup()
    entries = [entry("ui", depends_on=["api"]), entry("api")]
    store.fail_after_write(len(store.writes) + 1)
    with pytest.raises(WriteFailed, match="create_issue"):
        run(store, tmp_path, entries)
    store.fail_after_write(0)
    run(store, tmp_path, entries)
    assert store.relations(story_id("api")) == [(story_id("api"), story_id("ui"))]
    for key in ("api", "ui"):
        assert {r.kind for r in store.records(story_id(key))} >= {"stub", "tier", "state-chart"}


def test_map_rerun_keeps_a_label_a_person_added_and_swaps_only_the_repository(tmp_path: Path):
    store = setup()
    store.add_repository_label("ACME", "gadgets")
    run(store, tmp_path, [entry("api")])
    store.set_labels(story_id("api"), ["widgets", "urgent"])
    store.writes.clear()
    run(store, tmp_path, [entry("api")])
    assert store.writes == []
    run(store, tmp_path, [entry("api", repository="gadgets")])
    found = store.issue(story_id("api"))
    assert found is not None
    assert sorted(found["labels"]) == ["gadgets", "urgent"]


def test_map_changed_outcome_updates_the_description(tmp_path: Path):
    store = setup()
    run(store, tmp_path, [entry("api")])
    store.writes.clear()
    run(store, tmp_path, [entry("api", outcome="A better outcome.")])
    found = store.issue(story_id("api"))
    assert found is not None
    assert "A better outcome." in found["description"]
    assert [w[:3] for w in store.writes] == [
        ("set_issue_text", story_id("api"), "Story api"),
        ("put_record", story_id("api"), "stub"),
    ]


DRAFTED = "## Outcome\n\nOrders ship.\n\n## Examples\n\n* A paid order ships.\n\n## Out of scope\n\n* Refunds."
TOLLS = [entry("log"), entry("toller", depends_on=["log"]), entry("chime")]


def taken(store: FakeStore, tmp_path: Path) -> list[dict]:
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    planning.save_section(store, feature, "Contract", "Names: log, toller, chime.", False)
    run(store, tmp_path, TOLLS)
    path = tmp_path / "draft.md"
    path.write_text(DRAFTED)
    step = Draft(store)
    for ref in ("ACME-1", "ACME-2", "ACME-3"):
        step.apply([ref, "--file", str(path), *TEAM])
        step.apply([ref, "take", *TEAM])
    return [resave("ACME-1", "log"), resave("ACME-2", "toller", depends_on=["ACME-1"]), resave("ACME-3", "chime")]


def resave(ref: str, key: str, **over: object) -> dict:
    return entry(ref, title=f"Story {key}", outcome=f"Outcome of {key}.") | over


def test_a_resave_with_a_new_title_keeps_a_taken_drafts_body(tmp_path: Path):
    store = setup()
    resaved = taken(store, tmp_path)
    resaved[2] = resave("ACME-3", "chime", title="Chime rule file")
    store.writes.clear()
    run(store, tmp_path, resaved)
    assert store.writes == [("set_issue_text", story_id("chime"), "Chime rule file", DRAFTED)]
    for key in ("log", "toller", "chime"):
        found = store.issue(story_id(key))
        assert found is not None
        assert found["description"] == DRAFTED
    store.writes.clear()
    run(store, tmp_path, resaved)
    assert store.writes == []


@pytest.mark.parametrize(
    ("approved", "ending"),
    [
        (False, "drop the draft first so the map's text applies, or change only its title$"),
        (True, "after approval a new story that cuts it carries the change, or change only its title$"),
    ],
)
def test_a_map_change_to_a_story_whose_taken_draft_is_its_text_is_refused(tmp_path: Path, approved: bool, ending: str):
    store = setup()
    resaved = taken(store, tmp_path)
    if approved:
        approve(store, "log", "toller", "chime")
    resaved[2] = resave("ACME-3", "chime", title="Chime rule file", unknowns=["the wording?"])
    store.writes.clear()
    with pytest.raises(Refusal, match="^ACME-3 took its draft, which is its description; " + ending):
        run(store, tmp_path, resaved)
    assert store.writes == []


def test_a_changed_outcome_after_a_dropped_draft_rewrites_the_body(tmp_path: Path):
    store = setup()
    resaved = taken(store, tmp_path)
    Draft(store).apply(["ACME-1", "drop", *TEAM])
    resaved[0] = resave("ACME-1", "log", outcome="A better outcome.")
    run(store, tmp_path, resaved)
    found = store.issue(story_id("log"))
    assert found is not None
    assert found["description"] == "Outcome: A better outcome."


def test_map_refuses_cycle(tmp_path: Path):
    store = setup()
    store.writes.clear()
    with pytest.raises(Refusal, match="cycle"):
        run(store, tmp_path, [entry("a", depends_on=["b"]), entry("b", depends_on=["a"])])
    assert store.writes == []


def test_map_refuses_unknown_repository(tmp_path: Path):
    store = setup()
    store.writes.clear()
    with pytest.raises(Refusal, match="gadgets is not a repository label of team ACME; its labels: widgets"):
        run(store, tmp_path, [entry("a"), entry("b", repository="gadgets")])
    assert store.writes == []


def test_map_refuses_a_repeated_key_and_an_unknown_dependency(tmp_path: Path):
    store = setup()
    before = list(store.writes)
    with pytest.raises(Refusal, match="more than once"):
        run(store, tmp_path, [entry("a"), entry("a")])
    with pytest.raises(Refusal, match="nowhere"):
        run(store, tmp_path, [entry("a", depends_on=["nowhere"])])
    assert store.writes == before


@pytest.mark.parametrize(
    ("entries", "match"),
    [
        ({"key": "a"}, "list"),
        (["a"], "entry 0"),
        ([entry("a", title=3)], r"entry 0.*title"),
        ([entry("a"), entry("b", depends_on="a")], r"entry 1.*depends_on"),
        ([entry("a"), {"key": "b"}], r"entry 1.*title"),
        ([entry("a", extra=1)], r"entry 0.*extra"),
        ([{**entry("a"), "key": ""}], r"entry 0.*key"),
    ],
)
def test_map_shape_is_checked(tmp_path: Path, entries: object, match: str):
    store = setup()
    store.writes.clear()
    with pytest.raises(Refusal, match=match):
        run(store, tmp_path, entries)
    assert store.writes == []


def test_map_without_an_open_feature_is_refused(tmp_path: Path):
    store = FakeStore()
    store.add_repository_label("ACME", "widgets")
    with pytest.raises(Refusal, match="no feature is open"):
        run(store, tmp_path, [entry("a")])


def test_map_over_budget_hint_notes_but_does_not_refuse(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    store = setup()
    run(store, tmp_path, [entry(f"s{n}") for n in range(9)])
    assert len(store.project_issues(P1)) == 9
    capsys.readouterr()
    Feature(store, lambda: datetime(2026, 11, 17, 12, tzinfo=UTC)).context([*TEAM, "--json"])
    held = json.loads(capsys.readouterr().out)["open"][0]
    assert held["story_hint"] == {"stories": 9, "hint": 8, "over": True}


def approve(store: FakeStore, *keys: str) -> None:
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    version = versions.version_for(store, feature, features.APPROVAL, P1)
    for key in keys:
        store.put_record(story_id(key), Record(features.APPROVAL, P1, version, "person:s", {}))


def test_a_story_new_after_approval_names_its_miss_and_cuts_only_a_story_of_the_feature(tmp_path: Path):
    store = setup()
    run(store, tmp_path, [entry("a"), entry("c")])
    approve(store, "a", "c")
    store.writes.clear()
    kept = entry("a")
    for bad, match in [
        (entry("b"), "missed_by"),
        (entry("b", missed_by="whim", cuts="c"), "missed_by"),
        (
            entry("b", missed_by="rule", blocks=["ghost"]),
            "^b blocks ghost, which is nowhere in the map or the feature$",
        ),
        (
            entry("b", missed_by="rule", depends_on=["ACME-2"], blocks=["ACME-2"]),
            "^the dependencies form a cycle: c -> b -> c$",
        ),
        (entry("b", missed_by="rule", spends_budget=True), "unknown field spends_budget"),
        (entry("b", missed_by="rule", cuts="ghost"), "ghost"),
        (entry("b", missed_by="rule", cuts="a"), "still in the map"),
    ]:
        with pytest.raises(Refusal, match=match):
            run(store, tmp_path, [kept, bad])
    assert store.writes == []


def read_feature(store: FakeStore) -> features.Feature:
    found = features.open_feature(store, "ACME")
    assert found is not None
    return found


def test_a_story_added_after_approval_cuts_nothing_and_asks_no_new_approval(tmp_path: Path):
    store = setup()
    run(store, tmp_path, [entry("a"), entry("c")])
    approve(store, "a", "c")
    added = [entry("b", missed_by="spike", depends_on=["ACME-1"], blocks=["ACME-2"])]
    run(store, tmp_path, added)
    feature = read_feature(store)
    assert {s["identifier"] for s in feature.live} == {"ACME-1", "ACME-2", "ACME-3"}
    assert order.edges(store, feature) == sorted([(story_id("a"), story_id("b")), (story_id("b"), story_id("c"))])
    assert not feature.reapproval_due
    clones = {"widgets": tmp_path}
    why = {
        s["identifier"]: startable.why_not(store, feature, s, "me", order.edges(store, feature), clones)
        for s in feature.live
    }
    assert why == {
        "ACME-1": None,
        "ACME-2": "ACME-2 waits on ACME-3, which is not Done",
        "ACME-3": "ACME-3 waits on ACME-1, which is not Done",
    }
    store.writes.clear()
    run(store, tmp_path, added)
    assert store.writes == []
    run(store, tmp_path, [entry("b", missed_by="spike", outcome="More.")])
    assert not read_feature(store).reapproval_due


def test_an_added_story_waits_for_its_own_decisions_and_its_captain_is_shown_them(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    store = setup()
    run(store, tmp_path, [entry("a")])
    approve(store, "a")
    run(store, tmp_path, [entry("b", missed_by="rule", decisions=[ITEM])])
    feature = read_feature(store)
    [added] = [s for s in feature.live if s["id"] == story_id("b")]
    gap = f"ACME-2: decision item {ITEM['item']} is not decided"
    why = startable.why_not(store, feature, added, "me", [], {"widgets": tmp_path})
    assert why == f"ACME-2 waits on its planning: {gap}"
    none = ({}, {})
    planner = feature_items.items(store, "ACME", feature, fleet.Fleet([]), none, frozenset(), frozenset(), crew.PLANS)
    assert [(i.kind, i.lines, i.state) for i in planner] == [("planning", [gap], queue.ASKS)]
    capsys.readouterr()
    Feature(store).context(TEAM)
    lines = capsys.readouterr().out.splitlines()
    assert f"gap: {gap}" in lines
    assert "approval: it stands, so ask no approval; settle only the gaps listed" in lines
    pin = pins.pin(store, "ACME", feature, "decision-item", ITEM["item"], ["ACME-2"])
    store.put_record(story_id("b"), Record("decision-item", pin.subject, pin.version, "person:s", {"answer": "Yes"}))
    assert startable.why_not(store, read_feature(store), added, "me", [], {"widgets": tmp_path}) is None


def test_a_story_counted_by_an_approval_before_the_upgrade_still_counts(tmp_path: Path):
    store = setup()
    run(store, tmp_path, [entry("a"), entry("b")])
    store.put_record(story_id("b"), Record("discovered", "b", "1", versions.MAP_AUTHOR, {"missed_by": "rule"}))
    feature = read_feature(store)
    assert not versions.added(feature.records[story_id("b")])
    run(store, tmp_path, [entry("a"), entry("b")])
    approve(store, "a", "b")
    assert not read_feature(store).reapproval_due
    store.relate(story_id("a"), story_id("b"))
    assert read_feature(store).reapproval_due


def test_the_approval_stands_while_it_is_current_and_is_not_asked_again(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    store = setup()
    run(store, tmp_path, [entry("a")])
    approve(store, "a")
    run(store, tmp_path, [entry("b", missed_by="rule")])
    capsys.readouterr()
    Feature(store).context(TEAM)
    assert "approval: it stands, so ask no approval; settle only the gaps listed" in capsys.readouterr().out
    with pytest.raises(Refusal, match="^the approval of Alpha .*stands; no approval is due$"):
        pins.pin(store, "ACME", read_feature(store), features.APPROVAL, P1, [])


def test_blocks_refuses_a_done_story_and_warns_of_a_signed_one(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    store = setup()
    run(store, tmp_path, [entry("a"), entry("c")])
    approve(store, "a", "c")
    store.set_issue_state(story_id("a"), "Done")
    store.writes.clear()
    with pytest.raises(Refusal, match="^b blocks ACME-1, which is already Done$"):
        run(store, tmp_path, [entry("b", missed_by="rule", blocks=["ACME-1"])])
    assert store.writes == []
    sign = Record(signoff.KIND, story_id("c"), "v", "person:s", {"answer": signoff.SIGN, "head": "c1"})
    store.put_record(story_id("c"), sign)
    run(store, tmp_path, [entry("b", missed_by="rule", blocks=["ACME-2"])])
    assert "warning: ACME-2 is signed off, so it may merge before b" in capsys.readouterr().out.splitlines()


def test_a_draft_started_before_an_added_story_was_marked_leaves_it_no_gap(tmp_path: Path):
    store = setup()
    run(store, tmp_path, [entry("a")])
    approve(store, "a")
    run(store, tmp_path, [entry("b", missed_by="rule")])
    id = story_id("b")
    store.put_record(id, Record("hand-start", id, "", "hand", {"kind": queue.DRAFT_HAND, "session": "hand-ACME-2"}))
    feature = read_feature(store)
    [added] = [s for s in feature.live if s["id"] == id]
    assert startable.why_not(store, feature, added, "me", [], {"widgets": tmp_path}) is None


def test_an_added_tier_3_story_waits_for_its_model(tmp_path: Path):
    store = setup()
    run(store, tmp_path, [entry("a")])
    approve(store, "a")
    tier = next(t for t in tiers.TIERS if t.level == 3)
    run(store, tmp_path, [entry("b", missed_by="rule", tier=tier.fact, state_chart="open -> closed")])
    feature = read_feature(store)
    [added] = [s for s in feature.live if s["id"] == story_id("b")]
    why = startable.why_not(store, feature, added, "me", [], {"widgets": tmp_path})
    assert why == "ACME-2 waits on its planning: ACME-2: tier 3 needs a model its repository's checker holds"


def test_a_save_that_failed_after_creating_an_added_story_still_marks_it_on_the_rerun(tmp_path: Path):
    store = setup()
    run(store, tmp_path, [entry("a")])
    approve(store, "a")
    store.create_issue(story_id("b"), "ACME", "Story b", "Outcome: Outcome of b.", P1, ["widgets"])
    run(store, tmp_path, [entry("b", missed_by="rule")])
    assert not read_feature(store).reapproval_due


def test_an_approved_story_saved_again_with_a_miss_still_voids_the_approval(tmp_path: Path):
    store = setup()
    run(store, tmp_path, [entry("a")])
    approve(store, "a")
    run(store, tmp_path, [entry("a", missed_by="rule", outcome="Something else.")])
    assert read_feature(store).reapproval_due


def test_cutting_an_approved_story_still_asks_for_the_approval_again(tmp_path: Path):
    store = setup()
    run(store, tmp_path, [entry("a"), entry("c")])
    approve(store, "a", "c")
    run(store, tmp_path, [entry("b", missed_by="rule", cuts="c")])
    assert read_feature(store).reapproval_due


def test_an_added_story_counts_once_a_reshape_plans_it_again(tmp_path: Path):
    store = setup()
    run(store, tmp_path, [entry("a")])
    approve(store, "a")
    run(store, tmp_path, [entry("b", missed_by="rule")])
    assert versions.added(read_feature(store).records[story_id("b")])
    cuts.reshape(store, "ACME", read_feature(store), "viewer-1", "n1")
    assert not versions.added(store.records(story_id("b")))


OLD = {"item": "Keep orders in one table", "draft": "Yes"}


def saved_before_asks(store: FakeStore, key: str) -> None:
    [stub] = [r for r in store.records(story_id(key)) if r.kind == "stub"]
    store.put_record(story_id(key), Record("stub", key, "1", versions.MAP_AUTHOR, stub.data | {"decisions": [OLD]}))


def test_an_old_map_re_saves_with_only_a_cuts_change(tmp_path: Path):
    store = setup()
    run(store, tmp_path, [entry("a"), entry("c")])
    saved_before_asks(store, "a")
    approve(store, "a", "c")
    run(store, tmp_path, [entry("a", decisions=[OLD]), entry("b", missed_by="rule", cuts="c")])
    [stub] = [r for r in store.records(story_id("a")) if r.kind == "stub"]
    assert stub.data["decisions"] == [OLD]


def test_an_item_new_or_changed_since_the_last_save_still_needs_its_ask(tmp_path: Path):
    store = setup()
    run(store, tmp_path, [entry("a")])
    saved_before_asks(store, "a")
    store.writes.clear()
    for bad in ({**OLD, "draft": "No"}, {**OLD, "item": "Keep refunds in one table"}):
        with pytest.raises(Refusal, match="^entry 0 item 0 needs ask;"):
            run(store, tmp_path, [entry("a", decisions=[bad])])
        assert store.writes == []
    with pytest.raises(Refusal, match="^entry 1 item 0 needs ask;"):
        run(store, tmp_path, [entry("a", decisions=[OLD]), entry("b", decisions=[OLD])])
    assert store.writes == []


def test_a_re_save_keeps_the_ask_it_leaves_out(tmp_path: Path):
    store = setup()
    run(store, tmp_path, [entry("a", decisions=[ITEM])])
    store.writes.clear()
    run(store, tmp_path, [entry("a", decisions=[{"item": ITEM["item"], "draft": ITEM["draft"]}])])
    assert store.writes == []


def test_the_cut_story_carries_the_miss(tmp_path: Path):
    store = setup()
    run(store, tmp_path, [entry("a"), entry("c")])
    approve(store, "a", "c")
    run(store, tmp_path, [entry("a"), entry("b", missed_by="rule", cuts="c")])
    [record] = [r for r in store.records(story_id("b")) if r.kind == "discovered"]
    assert record.data == {"missed_by": "rule", "cuts": "c", "added": True}
    [cut] = cuts.of(store.records(settings.issue_id("ACME")), P1)
    assert cut.subject == f"{P1}:{story_id('c')}"
    assert (cut.data["cause"], cut.data["for"], cut.data["missed_by"]) == ("discovered", "b", "rule")
    assert store.issue(story_id("c"))["project"] is None
    store.writes.clear()
    run(store, tmp_path, [entry("a"), entry("b", missed_by="rule", cuts="c")])
    assert store.writes == []


def test_cuts_applies_only_to_a_story_new_after_approval(tmp_path: Path):
    store = setup()
    run(store, tmp_path, [entry("a"), entry("c")])
    store.writes.clear()
    with pytest.raises(
        Refusal, match="^b cuts c, but a story is cut only after approval; before it, the person cancels it in Linear$"
    ):
        run(store, tmp_path, [entry("a"), entry("b", cuts="c")])
    assert store.writes == []
    run(store, tmp_path, [entry("a"), entry("b"), entry("c")])
    approve(store, "a", "b", "c")
    store.writes.clear()
    with pytest.raises(Refusal, match="^b cuts c, but only a story new after approval cuts one$"):
        run(store, tmp_path, [entry("a"), entry("b", missed_by="rule", cuts="c")])
    assert store.writes == []


def test_a_reshaped_feature_map_adopts_its_moved_stories(tmp_path: Path):
    store = setup()
    run(store, tmp_path, [entry("a"), entry("b", depends_on=["a"])])
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    into, _ = cuts.reshape(store, "ACME", feature, "viewer-1", "n1")
    store.set_project_dates(into, "2026-12-01", "2026-12-08")
    started(store, "2026-12-01T00:00:00Z", into)
    store.writes.clear()
    run(store, tmp_path, [entry("a"), entry("b", depends_on=["a"])])
    assert [w for w in store.writes if w[0] == "create_issue"] == []
    assert {s["id"] for s in store.project_issues(into)} == {story_id("a"), story_id("b")}


def test_a_voided_approval_keeps_the_rule_for_new_stories(tmp_path: Path):
    store = setup()
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    planning.save_section(store, feature, "Contract", "POST /orders.", False)
    run(store, tmp_path, [entry("a")])
    approve(store, "a")
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    planning.save_section(store, feature, "Contract", "POST /orders, changed.", False)
    feature = features.open_feature(store, "ACME")
    assert feature is not None and feature.reapproval_due
    assert features.phase(feature) is features.Phase.BUILDING
    store.writes.clear()
    with pytest.raises(Refusal, match="b is new after approval; it needs missed_by"):
        run(store, tmp_path, [entry("a"), entry("b")])
    assert store.writes == []


def test_plan_saves_and_prints_a_section(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    store = setup()
    path = tmp_path / "frame.md"
    path.write_text("Why we plan.\n")
    plan = Plan(store)
    plan.apply(["Frame", *TEAM, "--file", str(path), "--drafted"])
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    assert planning.section(store, feature, "Frame") == "Why we plan."
    assert planning.provenance(store, feature, "Frame") == planning.DRAFTED
    capsys.readouterr()
    plan.context(["Frame", *TEAM])
    assert "Why we plan." in capsys.readouterr().out
    plan.context(["Shape", *TEAM])
    assert "empty" in capsys.readouterr().out
    plan.context([*TEAM, "--json"])
    facts = json.loads(capsys.readouterr().out)
    assert facts["next"] == "Shape"
    assert facts["sections"]["Frame"] is True


def test_feature_context_names_the_next_planning_step(capsys: pytest.CaptureFixture[str]):
    store = setup()
    Feature(store).context([*TEAM, "--json"])
    assert json.loads(capsys.readouterr().out)["open"][0]["next_planning_step"] == "Frame"


FIELDS = {
    "algorithm",
    "key",
    "title",
    "outcome",
    "repository",
    "depends_on",
    "unknowns",
    "new_here",
    "tier",
    "state_chart",
    "after_merge",
    "decisions",
    "missed_by",
    "cuts",
    "blocks",
}


def test_context_prints_every_field_the_map_accepts(capsys: pytest.CaptureFixture[str]):
    store = setup()
    Stories(store).context([*TEAM, "--json"])
    assert set(json.loads(capsys.readouterr().out)["map"]) == FIELDS
    Stories(store).context(TEAM)
    shown = capsys.readouterr().out
    for field in FIELDS:
        assert re.search(rf"^  {field}: ", shown, re.MULTILINE), field
    assert "rule, example, invariant, spike, external" in shown
    assert "repositories: widgets" in shown.splitlines()
    Stories(store).context([*TEAM, "--json"])
    assert json.loads(capsys.readouterr().out)["repositories"] == ["widgets"]


def asked_spike(question: str = "Does the queue keep order?") -> str:
    key = spikes.key(P1, question)
    path = spikes.question_path(answers.state_dir(), key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(question)
    return key


def fleet_of(*rows: dict) -> Callable:
    def runner(argv, cwd=None, stdin=None):
        return subprocess.CompletedProcess(argv, 0, json.dumps(list(rows)), "")

    return runner


def spike_row(key: str, state: str, status: str | None) -> dict:
    found = {"id": "i", "name": f"spike-{key}", "sessionId": "s", "cwd": "/w", "startedAt": 1795000000000}
    return found | {"state": state} | ({"status": status} if status else {})


def test_stories_refuse_while_spike_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path / "state"))
    store, key = setup(), asked_spike()
    written = list(store.writes)
    path = tmp_path / "map.json"
    path.write_text(json.dumps([entry("a")]))
    runner = fleet_of(spike_row(key, "working", "busy"))
    with pytest.raises(Refusal, match=f"spike {key} is still running"):
        Stories(store, runner).apply([*TEAM, "--file", str(path)])
    assert store.writes == written
    Stories(store, fleet_of(spike_row(key, "done", None))).apply([*TEAM, "--file", str(path)])
    assert store.writes != written


def test_stories_refuse_while_a_resumed_spike_runs_under_a_title_of_its_own(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path / "state"))
    store, key = setup(), asked_spike()
    written = list(store.writes)
    path = tmp_path / "map.json"
    path.write_text(json.dumps([entry("a")]))
    with LocalState(default_path()) as rows:
        rows.want(f"spike-{key}", key, "", "spike", "/w")
        rows.launched(f"spike-{key}", "07fc8010")
    titled = spike_row(key, "working", "busy") | {"id": "07fc8010", "name": "queue order spike"}
    with pytest.raises(Refusal, match=f"spike {key} is still running"):
        Stories(store, fleet_of(titled)).apply([*TEAM, "--file", str(path)])
    assert store.writes == written


@pytest.mark.parametrize("readable", [True, False])
def test_an_answered_spike_never_blocks_the_map_while_its_session_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, readable: bool
):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path / "state"))
    store, question = setup(), "Does the queue keep order?"
    key = asked_spike(question)
    ops.ensure_document(store, P1, "spike:" + key, P1, spikes.TITLE + question, "Yes, in order.")
    path = tmp_path / "map.json"
    path.write_text(json.dumps([entry("a")]))

    def broken(argv, cwd=None, stdin=None):
        return subprocess.CompletedProcess(argv, 1, "", "no")

    runner = fleet_of(spike_row(key, "working", "busy")) if readable else broken
    Stories(store, runner).apply([*TEAM, "--file", str(path)])
    assert store.issue(story_id("a")) is not None


def test_stories_refuse_when_the_fleet_cannot_be_read_with_spikes_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path / "state"))
    store = setup()
    asked_spike()
    path = tmp_path / "map.json"
    path.write_text(json.dumps([entry("a")]))

    def broken(argv, cwd=None, stdin=None):
        return subprocess.CompletedProcess(argv, 1, "", "no")

    with pytest.raises(Refusal, match="the fleet read failed"):
        Stories(store, broken).apply([*TEAM, "--file", str(path)])


def test_context_prints_when_the_labels_cannot_be_read(capsys: pytest.CaptureFixture[str]):
    store = setup()

    def fails(team: str) -> list[str]:
        raise Refusal("more than 250 labels")

    store.repository_labels = fails
    Stories(store).context(TEAM)
    assert "repositories: unknown, more than 250 labels" in capsys.readouterr().out.splitlines()


def test_the_map_records_tier_and_chart_without_a_dialog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path / "state"))
    store = setup()
    chart = "queued -> sent -> done"
    run(store, tmp_path, [entry("api", tier="multi_step", state_chart=chart), entry("ui")])
    held = {r.kind: r for r in store.records(story_id("api"))}
    assert tiers.from_record(held["tier"].data) == tiers.TIERS[1]
    assert held["state-chart"].data == {"chart": chart}
    assert {r.author for r in held.values()} == {"agent:stories"}
    assert {"tier", "state-chart"}.isdisjoint(dialogs.KINDS)
    assert not (tmp_path / "state" / decisions.PENDING).exists()


@pytest.mark.parametrize(
    "over,match",
    [
        ({"tier": "high"}, "entry 0 field tier must be one of concurrency, multi_step, data_rule, none"),
        ({"tier": "concurrency"}, "entry 0 at tier 3 needs a state_chart"),
        ({"state_chart": "a -> b"}, "entry 0 has a state_chart at tier 0; only tiers 2 and 3 take one"),
        ({"after_merge": ["rotate", 3]}, "entry 0 field after_merge must be a list of strings"),
        ({"after_merge": ["rotate", " "]}, "entry 0 field after_merge holds an empty item"),
    ],
)
def test_the_map_refuses_a_bad_tier_chart_or_after_merge_before_any_write(tmp_path: Path, over: dict, match: str):
    store = setup()
    store.writes.clear()
    with pytest.raises(Refusal, match=match):
        run(store, tmp_path, [entry("api", **over)])
    assert store.writes == []


def test_only_the_owner_maps_the_stories(tmp_path: Path):
    store = setup()
    store.set_project_lead(P1, "viewer-2")
    store.writes.clear()
    with pytest.raises(Refusal, match="^only viewer-2, who owns Alpha, plans it$"):
        run(store, tmp_path, [entry("a")])
    assert store.writes == []


P2 = create_id("ACME:Beta", "feature")


# Beta sorts before Alpha, so a step that takes the first feature the person owns lands in Beta.
def second_feature(store: FakeStore) -> None:
    store.create_project(P2, "ACME", "Beta", "", [FEATURE_LABEL])
    store.set_project_dates(P2, "2026-11-30", "2026-12-07")
    started(store, "2026-11-30T00:00:00Z", P2)
    store.set_project_lead(P2, "viewer-1")


def two_open(tmp_path: Path) -> FakeStore:
    store = setup()
    store.set_project_lead(P1, "viewer-1")
    run(store, tmp_path, [entry("a"), entry("c")])
    approve(store, "a", "c")
    second_feature(store)
    found, _ = features.open_features(store, "ACME")
    assert [f.project["id"] for f in found] == [P2, P1]
    store.writes.clear()
    return store


@pytest.mark.parametrize("cut", ["c", "ACME-2"])
def test_a_discovered_story_lands_in_the_feature_of_the_story_it_cuts(tmp_path: Path, cut: str):
    store = two_open(tmp_path)
    assert store.issue(story_id("c"))["identifier"] == "ACME-2"
    discovered = [entry("a"), entry("b", missed_by="example", cuts=cut)]
    run(store, tmp_path, discovered)
    assert {s["id"] for s in store.project_issues(P1)} == {story_id("a"), story_id("b")}
    assert store.project_issues(P2) == []
    assert store.issue(story_id("c"))["project"] is None
    [record] = [r for r in store.records(story_id("b")) if r.kind == "discovered"]
    assert record.data == {"missed_by": "example", "cuts": cut, "added": True}
    store.writes.clear()
    run(store, tmp_path, discovered)
    assert store.writes == []


def test_a_map_names_its_feature_with_project(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    store = two_open(tmp_path)
    run(store, tmp_path, [entry("x")], "--project", P2)
    assert [s["id"] for s in store.project_issues(P2)] == [create_id(P2, "story:x")]
    capsys.readouterr()
    Stories(store).context([*TEAM, "--project", P1, "--json"])
    assert json.loads(capsys.readouterr().out)["feature"] == "Alpha"


def test_a_map_with_two_features_open_and_none_named_is_refused(tmp_path: Path):
    store = two_open(tmp_path)
    many = f"^more than one feature you plan is open: Beta \\({P2}\\), Alpha \\({P1}\\); pass --project ID$"
    for entries, more, match in [
        ([entry("x")], (), many),
        ([entry("b", missed_by="rule", cuts="ghost")], (), "^ghost is no story of an open feature you plan$"),
        ([entry("b", missed_by="rule", cuts="ACME-9")], (), "^ACME-9 is no story of an open feature you plan$"),
        ([entry("x")], ("--project", "nowhere"), "^no open feature has the id nowhere$"),
    ]:
        with pytest.raises(Refusal, match=match):
            run(store, tmp_path, entries, *more)
    with pytest.raises(Refusal, match=many):
        Stories(store).context(TEAM)
    assert store.writes == []


APPROVED = (
    "approved: to add stories, save a map of only those, each with missed_by, with deckhand stories apply --file"
    " MAP.json; no new approval is asked, a story left out is kept, and blocks names the stories that wait for one"
)


def test_context_names_each_story_and_says_a_map_after_approval_adds(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    store = setup()
    run(store, tmp_path, [entry("a"), entry("c")])
    capsys.readouterr()
    Stories(store).context([*TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    assert (shown["held"], shown["after_approval"]) == (
        [{"key": "a", "ref": "ACME-1"}, {"key": "c", "ref": "ACME-2"}],
        "",
    )
    approve(store, "a", "c")
    Stories(store).context(TEAM)
    lines = capsys.readouterr().out.splitlines()
    assert lines[2:5] == ["held: ACME-1 a", "held: ACME-2 c", APPROVED]
    Stories(store).context([*TEAM, "--json"])
    assert json.loads(capsys.readouterr().out)["after_approval"] == APPROVED


def test_a_resave_keyed_by_ref_updates_each_story_and_creates_none(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    store = setup()
    run(store, tmp_path, [entry("log", unknowns=["tests?"]), entry("lamp"), entry("sentry", depends_on=["log"])])
    store.writes.clear()
    capsys.readouterr()
    resaved = [entry("ACME-1"), entry("ACME-2"), entry("ACME-3", depends_on=["ACME-1"])]
    run(store, tmp_path, resaved)
    assert [w for w in store.writes if w[0] == "create_issue"] == []
    assert {s["id"] for s in store.project_issues(P1)} == {story_id(k) for k in ("log", "lamp", "sentry")}
    stubs = [r for r in store.records(story_id("log")) if r.kind == "stub"]
    assert {r.subject for r in stubs} == {"log"}
    assert stubs[-1].data["unknowns"] == []
    assert capsys.readouterr().out.splitlines() == [
        "done: Alpha holds 3 stories",
        "updated: ACME-1 log",
        "updated: ACME-2 lamp",
        "updated: ACME-3 sentry",
    ]
    store.writes.clear()
    run(store, tmp_path, resaved)
    assert store.writes == []


def test_a_map_after_approval_names_what_it_cut_and_what_it_kept(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    store = setup()
    run(store, tmp_path, [entry("a"), entry("c"), entry("d")])
    approve(store, "a", "c", "d")
    capsys.readouterr()
    run(store, tmp_path, [entry("a"), entry("b", missed_by="rule", cuts="ACME-2")])
    assert capsys.readouterr().out.splitlines() == [
        "done: Alpha holds 3 stories",
        "updated: ACME-1 a",
        "created: ACME-4 b",
        "cut: ACME-2 c",
        "kept: ACME-3 d",
    ]


def test_a_map_refuses_keys_that_name_no_story_of_its_own_or_one_story_twice(tmp_path: Path):
    store = setup()
    run(store, tmp_path, [entry("a"), entry("b")])
    store.writes.clear()
    for entries, match in [
        ([], "^the story map holds no story$"),
        ([entry("a"), entry("b"), entry("ACME-9")], "^ACME-9 is no story of Alpha; a new story takes a short key$"),
        ([entry("a"), entry("b"), entry("ACME-1")], "^a and ACME-1 name the same story ACME-1$"),
    ]:
        with pytest.raises(Refusal, match=match):
            run(store, tmp_path, entries)
    assert store.writes == []


def test_context_says_a_map_before_approval_is_the_whole_feature(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    store = setup()
    run(store, tmp_path, [entry("a")])
    capsys.readouterr()
    Stories(store).context([*TEAM, "--json"])
    assert json.loads(capsys.readouterr().out)["before_approval"] == BEFORE
    Stories(store).context(TEAM)
    assert BEFORE in capsys.readouterr().out.splitlines()
    approve(store, "a")
    Stories(store).context([*TEAM, "--json"])
    assert json.loads(capsys.readouterr().out)["before_approval"] == ""


BEFORE = (
    "before approval: the map is the whole feature; name each held story by its key or REF,"
    " and the person cancels in Linear a story to drop"
)


def test_a_ref_names_its_own_story_before_any_stub_key(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    store = setup()
    run(store, tmp_path, [entry("a"), entry("b")])
    store.put_record(story_id("a"), Record("stub", "ACME-2", "1", versions.MAP_AUTHOR, {}))
    capsys.readouterr()
    run(store, tmp_path, [entry("a"), entry("ACME-2", title="Story b")])
    assert capsys.readouterr().out.splitlines() == [
        "done: Alpha holds 2 stories",
        "updated: ACME-1 a",
        "updated: ACME-2 b",
    ]


def test_a_map_before_approval_that_leaves_out_a_held_story_is_refused(tmp_path: Path):
    store = setup()
    run(store, tmp_path, [entry("log"), entry("lamp", unknowns=["tests?"]), entry("sentry", depends_on=["log"])])
    store.writes.clear()
    left = (
        "^the map leaves out ACME-1 log, ACME-3 sentry; include each held story,"
        " or have the person cancel it in Linear$"
    )
    with pytest.raises(Refusal, match=left):
        run(store, tmp_path, [entry("ACME-2")])
    assert store.writes == []
    store.set_issue_state(story_id("log"), "Canceled")
    store.set_issue_state(story_id("sentry"), "Canceled")
    run(store, tmp_path, [entry("lamp")])
    assert {s["id"] for s in store.project_issues(P1)} == {story_id(k) for k in ("log", "lamp", "sentry")}
