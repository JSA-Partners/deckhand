from __future__ import annotations

from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from deckhand import close, cuts, features, learning, merged, reading, review, settings
from deckhand.config import LocalConfig
from deckhand.fleet import Fleet
from deckhand.linear.client import LinearError
from deckhand.ops import create_id
from deckhand.queue import Item
from deckhand.records import HAND, Record
from deckhand.retry import RETRY_AFTER
from deckhand.step import Refusal
from deckhand.store.fake import FakeStore
from deckhand.store.linear import LinearStore
from tests.fake_graphql import Rewriting
from tests.test_chores import released
from tests.test_feature_approval import P1
from tests.test_queue import ME
from tests.test_read_budget import Seeded, Serve, engine_read, linear, queries
from tests.test_reading import building
from tests.test_shared import Flaky

__all__ = ["linear"]

NOW = datetime(2026, 11, 20, 15, tzinfo=UTC)
SETTINGS = settings.issue_id("ACME")
OTHER = "viewer-2"


def closed_feature(items: list[str] | None = None) -> FakeStore:
    store = released([] if items is None else items)
    store.set_project_lead(P1, ME)
    return store


def alpha(store: FakeStore) -> features.Feature:
    return features.of_project(store, "ACME", P1)


def team_records(store: FakeStore) -> list[Record]:
    return store.records(SETTINGS)


def section(report: str, heading: str) -> list[str]:
    lines = report.splitlines()
    start = next(n for n, line in enumerate(lines) if line.startswith(heading))
    end = next((n for n in range(start + 1, len(lines)) if not lines[n]), len(lines))
    return lines[start:end]


def cut_record(story: str, cause: str, **data: str) -> Record:
    held = {"ref": story.upper(), "cause": cause, "feature": "Alpha", "plannable": []} | data
    return Record(cuts.KIND, cuts.subject(P1, story), "n1", cuts.AUTHOR, held)


def test_a_feature_closes_once_its_last_chore_settles():
    assert close.due(alpha(closed_feature(["deploy the queue"])), ()) is False
    assert close.due(alpha(closed_feature()), ()) is True
    building_store = building()
    assert close.due(alpha(building_store), ()) is False
    canceled = closed_feature()
    for story in ("s1", "s2"):
        canceled.set_issue_state(story, "Canceled")
    assert close.due(alpha(canceled), ()) is True


def test_a_feature_whose_last_merge_linear_lags_on_closes_and_keeps_its_label():
    store = closed_feature()
    store.set_issue_state("s1", "In Review")
    store.set_issue_state("s2", "Canceled")
    pr = {"number": 7, "url": "https://github.com/acme/widgets/pull/7", "headRefOid": "c1"}
    merged.settle(store, store.issues(["s1"])[0], pr)
    found = reading.read(store, lambda: store, "ACME", Fleet(), LocalConfig(), NOW)
    assert [f.project["id"] for f in found.closing] == [P1]
    close.write(store, "ACME", alpha(store), NOW)
    assert [r.subject for r in team_records(store) if r.kind == close.CLOSED] == [P1]
    cuts.retire(store, "ACME", alpha(store))
    project = store.project(P1) or {}
    assert (project["labels"], project["start_date"]) == ([features.FEATURE_LABEL], "2026-11-16")


def test_the_report_totals_planned_discovered_cut_and_reshaped():
    store = closed_feature()
    store.create_issue("s3", "ACME", "Refunds", "Outcome: a refund is paid.", P1, ["widgets"])
    store.set_issue_state("s3", "Done")
    store.put_record("s3", Record("discovered", "refunds", "1", "agent:map", {"missed_by": "example"}))
    for record in (
        cut_record("x1", "deadline"),
        cut_record("x2", "discovered", missed_by="example"),
        cut_record("x3", cuts.RESHAPED, into="p2"),
        cut_record("x4", cuts.RESHAPED, into="p2"),
    ):
        store.put_record(SETTINGS, record)
    report = close.report(store, "ACME", alpha(store), team_records(store), NOW)
    lines = report.splitlines()
    assert lines[0] == "# Close report: Alpha"
    assert [line.split(":")[0] for line in lines if line and not line.startswith(("-", "#"))][:4] == [
        "Budget",
        "Stories",
        "Plannable findings by class",
        "0 branch findings were fixed with no decision and are not marked",
    ]
    assert section(report, "Budget") == ["Budget: 4 of 7 days, closed 2026-11-20"]
    stories = "Stories: 6 planned, 1 discovered (example 1), 2 cut (deadline 1, discovered 1)"
    assert section(report, "Stories") == [f"{stories}, 2 reshaped into Alpha (reshaped)"]


def test_days_used_end_at_the_last_merge_however_long_a_chore_holds_the_close():
    store = closed_feature()
    store._issues["s1"]["completed_at"] = "2026-11-17T09:00:00.000Z"
    store._issues["s2"]["completed_at"] = "2026-11-18T10:00:00.000Z"
    held = close.tally(store, "ACME", alpha(store), team_records(store), datetime(2026, 11, 25, tzinfo=UTC))
    assert (held.days_used, held.budget_days) == (2, 7)


def test_days_used_end_at_the_last_cut_when_it_came_after_the_last_merge():
    store = closed_feature()
    store._issues["s1"]["completed_at"] = "2026-11-17T09:00:00.000Z"
    store._issues["s2"]["completed_at"] = "2026-11-18T10:00:00.000Z"
    cut = Record(cuts.KIND, cuts.subject(P1, "s9"), "1", "person:s", {"cause": "deadline"}, at="2026-11-23T10:00:00Z")
    held = close.tally(store, "ACME", alpha(store), [*team_records(store), cut], datetime(2026, 11, 25, tzinfo=UTC))
    assert (held.days_used, held.causes) == (7, {"deadline": 1})


def test_a_discovered_story_cut_at_the_deadline_counts_once_as_discovered():
    store = closed_feature()
    store.create_issue("s3", "ACME", "Refunds", "Outcome: a refund is paid.", P1, ["widgets"])
    store.put_record("s3", Record("discovered", "refunds", "1", "agent:map", {"missed_by": "example"}))
    cuts.cut(store, "ACME", alpha(store), "deadline", ME, "n1")
    held = close.tally(store, "ACME", alpha(store), team_records(store), NOW)
    assert (held.planned, held.missed, held.causes) == (2, {"example": 1}, {"deadline": 1})
    assert held.classes == {"missed:example": 1}
    report = close.report(store, "ACME", alpha(store), team_records(store), NOW)
    assert section(report, "Stories") == [
        "Stories: 2 planned, 1 discovered (example 1), 1 cut (deadline 1), 0 reshaped"
    ]


def test_every_story_the_feature_had_is_planned_or_discovered_once():
    store = closed_feature()
    store.set_issue_state("s2", "Todo")
    store.create_issue("s3", "ACME", "Refunds", "Outcome: a refund is paid.", P1, ["widgets"])
    store.create_issue("s4", "ACME", "Receipts", "Outcome: a receipt is sent.", P1, ["widgets"])
    store.put_record("s4", Record("discovered", "receipts", "1", "agent:map", {"missed_by": "example"}))
    feature = alpha(store)
    s3 = next(s for s in feature.stories if s["id"] == "s3")
    cuts.note(store, "ACME", feature, s3, "discovered", ME, "s4", **{"for": "receipts", "missed_by": "example"})
    cuts.drop(store, s3)
    cuts.reshape(store, "ACME", alpha(store), ME, "n2")
    report = close.report(store, "ACME", alpha(store), team_records(store), NOW)
    stories = "Stories: 3 planned, 1 discovered (example 1), 1 cut (discovered 1)"
    assert section(report, "Stories") == [f"{stories}, 2 reshaped into Alpha (reshaped)"]
    close.write(store, "ACME", alpha(store), NOW)
    [record] = [r for r in store.records(SETTINGS) if r.kind == close.CLOSED]
    assert [record.data[name] for name in ("planned", "discovered", "cut", "reshaped")] == [3, 1, 1, 2]


def mark(story: str, finding: str, lens: str, plannable: bool) -> Record:
    data = {"plannable": plannable, "by": ME, "lens": lens, "severity": "P2", "path": "a.py", "line": 1}
    return Record(learning.PLANNABLE, finding, "r1", "person:s", data | {"summary": "x"})


def test_plannable_findings_group_by_lens():
    store = closed_feature()
    store.put_record("s1", mark("s1", "f1", "security", True))
    store.put_record("s1", mark("s1", "f2", "security", False))
    store.put_record("s2", mark("s2", "f3", "tests", True))
    found = [{"id": id, "lens": "tests", "severity": "P3", "path": "a.py", "line": 2} for id in ("f4", "f5")]
    data = {"target_hash": "h", "findings": found, "scoped": False, "base_hash": ""}
    store.put_record("s2", Record(review.KIND, "s2:branch:1", "h", "agent:review", data))
    store.put_record("s2", review.accept_record("f4", "h"))
    store.put_record(SETTINGS, cut_record("x1", "deadline", plannable=["tests"]))
    report = close.report(store, "ACME", alpha(store), team_records(store), NOW)
    assert section(report, "Plannable findings by class:")[1:] == [
        "- security: 1 plannable of 2 marked",
        "- tests: 2 plannable of 2 marked",
    ]
    assert "1 branch finding was fixed with no decision and is not marked" in report.splitlines()


def test_queue_time_lists_each_answered_item_with_its_wait():
    store = closed_feature()
    data = {"project": P1, "kind": "sign-off", "subject": "s1", "shown": "2026-11-19T10:00:00.000Z"}
    data |= {"answered": "2026-11-19T12:05:00.000Z", "answer": "Sign off", "recorded": True, "by": ME}
    store.put_record("s1", Record(learning.QUEUE_TIME, "n1", "v1", "person:s", data))
    budget = data | {"kind": "budget", "subject": P1, "shown": "2026-11-16T09:00:00.000Z"}
    store.put_record(SETTINGS, Record(learning.QUEUE_TIME, "n2", "v2", "person:s", budget))
    report = close.report(store, "ACME", alpha(store), team_records(store), NOW)
    assert section(report, "Queue time") == [
        f"Queue time, items answered on {ME}'s machine:",
        "- sign-off ACME-1 2026-11-19T10:00:00.000Z 2026-11-19T12:05:00.000Z 2h 5m",
        "- budget Alpha 2026-11-16T09:00:00.000Z 2026-11-19T12:05:00.000Z 3d 3h 5m",
    ]


def closed(project: str, name: str, at: str, classes: dict[str, int], crew: tuple[str, ...] = (ME, OTHER)) -> Record:
    data = {"name": name, "url": f"https://linear.invalid/document/{project}", "classes": classes}
    data |= {"planned": 3, "discovered": 1, "cut": 1, "reshaped": 0, "days_used": 6, "budget_days": 7, "at": at}
    data |= {"owner": ME, "owner_name": "Ada"}
    return Record(close.CLOSED, project, at, HAND, data | {"crew": list(crew)})


def answered(kind: str, subject: str, answer: str, version: str) -> Record:
    return Record(kind, subject, version, "person:s", {"answer": answer, "by": ME})


def test_the_close_item_reaches_every_crew_member_until_done():
    held = [closed(P1, "Alpha", "2026-11-20T15:00:00Z", {})]
    tally = ["closed: 3 planned, 1 discovered, 1 cut, day 6 of 7", f"report: https://linear.invalid/document/{P1}"]
    lines = ["Alpha is ready to release, and the production release is yours", *tally]
    item = Item(close.KIND, 3, "Alpha", "Alpha", "2026-11-20T15:00:00Z", 0, lines, [f"decide context close {P1}"])
    theirs = replace(item, lines=["Alpha is ready to release, and the production release is Ada's", *tally])
    assert close.items(held, ME) == [item]
    assert close.items(held, OTHER) == [theirs]
    assert close.items(held, "viewer-3") == []
    later = [*held, answered(close.KIND, close.subject(P1, ME), close.LATER, "2026-11-20T15:00:00Z")]
    assert close.items(later, ME) == [item]
    done = [*held, answered(close.KIND, close.subject(P1, ME), close.DONE, "2026-11-20T15:00:00Z")]
    assert close.items(done, ME) == []
    assert close.items(done, OTHER) == [theirs]


def test_a_class_in_two_features_recurs_with_its_true_count_until_it_was_once_answered():
    a, b, c = (create_id(f"ACME:{name}", "feature") for name in ("A", "B", "C"))
    held = [closed(a, "A", "2026-10-01T00:00:00Z", {"missed:example": 1, "lens:security": 2})]
    assert close.recurring(held, ME) == {}
    held.append(closed(b, "B", "2026-10-10T00:00:00Z", {"missed:example": 2}))
    assert close.recurring(held, ME) == {"missed:example": 2}
    assert close.recurring(held, "viewer-3") == {}
    held.append(closed(c, "C", "2026-10-20T00:00:00Z", {"missed:example": 1, "lens:security": 1}))
    assert close.recurring(held, ME) == {"missed:example": 3, "lens:security": 2}
    for said in ("Not now", "Make a story"):
        old = answered(close.OFFER, "missed:example", said, b)
        assert close.recurring([*held, old], ME) == {"lens:security": 2}


def test_a_class_that_recurs_is_never_an_item_for_the_person():
    store = closed_feature()
    past = create_id("ACME:Past", "feature")
    store.put_record(SETTINGS, closed(past, "Past", "2026-10-01T00:00:00Z", {"lens:tests": 1}))
    again = create_id("ACME:Again", "feature")
    store.put_record(SETTINGS, closed(again, "Again", "2026-10-02T00:00:00Z", {"lens:tests": 1}))
    found = reading.read(store, lambda: store, "ACME", Fleet(), LocalConfig(), NOW)
    assert {i.kind for i in found.waiting} == {close.KIND}
    assert found.facts["recurring"] == {"lens:tests": 2}


def test_the_tally_costs_no_read_per_past_feature(linear: Serve):
    def costs(earlier: int) -> Counter[str]:
        store = building()
        for n in range(earlier):
            project = create_id(f"ACME:Past{n}", "feature")
            store.put_record(SETTINGS, closed(project, f"Past{n}", f"2026-10-{10 + n:02d}T00:00:00Z", {"lens:x": 1}))
        served = linear(store)
        engine_read()
        return Counter(queries(served))

    assert costs(1) == costs(5)


def test_write_puts_the_document_then_the_tally_once():
    store = closed_feature()
    store.writes.clear()
    close.write(store, "ACME", alpha(store), NOW)
    document = create_id(P1, close.PURPOSE)
    [record] = [r for r in store.records(SETTINGS) if r.kind == close.CLOSED]
    assert store.document(document)["title"] == close.TITLE
    assert record.subject == P1 and record.data["url"] == f"https://linear.invalid/document/{document}"
    assert record.data["crew"] == [ME] and record.data["planned"] == 2 and record.data["at"] == "2026-11-20T15:00:00Z"
    assert record.data.get("owner") == ME
    store.writes.clear()
    close.write(store, "ACME", alpha(store), datetime(2026, 11, 21, tzinfo=UTC))
    assert store.writes == []


class Refusing(Rewriting, Flaky):
    pass


def refused(tmp_path: Path) -> tuple[LinearStore, Refusing]:
    fake = closed_feature()
    fake.create_issue(SETTINGS, "ACME", "deckhand team settings", "", None, [])
    client = Refusing(fake)
    client.fail = [LinearError("INPUT_ERROR", "refused")] * 100
    return LinearStore(client, Seeded(fake, tmp_path / "a.db"), clock=client.clock), client


def engine_pass(store: LinearStore) -> list[str]:
    found = reading.read(store, lambda: store, "ACME", Fleet(), LocalConfig(), NOW)
    for feature in found.closing:
        close.write(store, "ACME", feature, NOW)
    store.flush(lambda _: None)
    return [f.project["name"] for f in found.closing]


def sent(client: Refusing, *names: str) -> list[str]:
    return [name for name in client.names if name in names]


DOCUMENT_WRITES = ("DocumentCreate", "DocumentUpdate")


def test_a_refused_tally_sends_the_report_once_across_engine_passes(tmp_path: Path):
    store, client = refused(tmp_path)
    assert [engine_pass(store) for _ in range(4)] == [["Alpha"], [], [], []]
    assert sent(client, *DOCUMENT_WRITES) == ["DocumentCreate"]


def test_the_close_goes_quiet_once_the_refusals_end(tmp_path: Path):
    store, client = refused(tmp_path)
    engine_pass(store)
    engine_pass(store)
    client.fail.clear()
    engine_pass(store)
    client.clock.later(RETRY_AFTER * 4)
    engine_pass(store)
    landed = len(client.names)
    assert [engine_pass(store) for _ in range(3)] == [[], [], []]
    assert sent(client, *DOCUMENT_WRITES, "AttachmentCreate")[-1:] == ["AttachmentCreate"]
    assert sent(client, *DOCUMENT_WRITES) == ["DocumentCreate"]
    assert [n for n in client.names[landed:] if n in (*DOCUMENT_WRITES, "AttachmentCreate")] == []
    assert [r.subject for r in store.records(SETTINGS) if r.kind == close.CLOSED] == [P1]


def test_the_close_completes_the_project_before_it_records_the_close():
    store = closed_feature()
    store.set_project_status(P1, "started")
    store.writes.clear()
    assert close.write(store, "ACME", alpha(store), NOW) == []
    names = [w[0] if w[0] != "put_record" else w[2] for w in store.writes]
    assert names.index("set_project_status") < names.index(close.CLOSED)
    assert store.project(P1)["status"] == "completed"


def test_a_completed_status_linear_refuses_is_said_and_the_close_goes_on():
    store = closed_feature()
    store.set_project_status(P1, "started")

    def refused(project: str, kind: str) -> None:
        raise Refusal("the workspace has no completed project status")

    store.set_project_status = refused
    notes = close.write(store, "ACME", alpha(store), NOW)
    assert notes == ["the project status of Alpha still reads started; set it to completed in Linear"]
    assert close.closed(team_records(store), P1)


def test_linear_down_on_the_completed_status_holds_the_close_for_its_retry():
    store = closed_feature()
    store.set_project_status(P1, "started")

    def down(project: str, kind: str) -> None:
        raise LinearError("network", "Linear is unreachable")

    store.set_project_status = down
    with pytest.raises(LinearError):
        close.write(store, "ACME", alpha(store), NOW)
    assert not close.closed(team_records(store), P1)
