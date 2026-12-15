from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from deckhand.linear.client import DuplicateId
from deckhand.records import Record
from deckhand.ref import Ref
from deckhand.step import Refusal
from deckhand.store.fake import FakeStore, WriteFailed


def make_issue(store: FakeStore, id: str = "i1", title: str = "Title", project: str | None = None) -> str:
    return store.create_issue(id, "ACME", title, "body", project, ["deckhand"])


def approval(version: str) -> Record:
    return Record("approval", "plan", version, "captain", {"ok": True})


def test_create_then_read() -> None:
    store = FakeStore()
    assert make_issue(store) == "i1"
    issue = store.issue("i1")
    assert issue is not None
    assert issue["identifier"] == "ACME-1"
    assert issue["title"] == "Title"
    assert issue["labels"] == ["deckhand"]
    assert store.issue_by_ref(Ref("ACME", 1)) == issue
    assert store.issue_by_ref(Ref("ACME", 2)) is None
    assert store.issue("missing") is None


def test_branch_name_follows_the_team_number_and_title() -> None:
    store = FakeStore()
    make_issue(store, "i1", "Queue the order, then send!")
    assert store.issue("i1")["branch_name"] == "acme-1-queue-the-order-then-send"
    store.set_issue_text("i1", "Receipts", "body")
    assert store.issue("i1")["branch_name"] == "acme-1-receipts"


def test_numbers_count_within_a_team() -> None:
    store = FakeStore()
    make_issue(store, "i1")
    second = store.create_issue("i2", "ACME", "Two", "", None, [])
    other = store.create_issue("i3", "OTHER", "Three", "", None, [])
    assert store.issue(second)["number"] == 2
    assert store.issue(other)["number"] == 1


def test_duplicate_create_raises_duplicate() -> None:
    store = FakeStore()
    make_issue(store)
    with pytest.raises(DuplicateId) as caught:
        make_issue(store)
    assert caught.value.entity == "Issue"
    assert store.issue("i1")["number"] == 1
    assert len(store.writes) == 1


def test_set_labels_replaces() -> None:
    store = FakeStore()
    make_issue(store)
    store.set_labels("i1", ["a", "b"])
    assert store.issue("i1")["labels"] == ["a", "b"]


def test_put_document_creates_then_updates() -> None:
    store = FakeStore()
    store.put_document("d1", "i1", "Plan", "one")
    store.put_document("d1", "i1", "Plan", "two")
    document = store.document("d1")
    assert document is not None
    assert document["body"] == "two"
    assert document["parent"] == "i1"
    assert store.document("nope") is None


def test_put_record_replaces_same_kind_and_subject() -> None:
    store = FakeStore()
    make_issue(store)
    store.put_record("i1", approval("1"))
    store.put_record("i1", approval("2"))
    assert store.records("i1") == [approval("2")]


def test_records_keep_distinct_subjects() -> None:
    store = FakeStore()
    make_issue(store)
    store.put_record("i1", Record("approval", "b", "1", "x", {}))
    store.put_record("i1", Record("approval", "a", "1", "x", {}))
    assert [r.subject for r in store.records("i1")] == ["a", "b"]
    assert store.records("other") == []


def test_relate_and_relations() -> None:
    store = FakeStore()
    store.relate("i1", "i2")
    store.relate("i3", "i1")
    assert store.relations("i1") == [("i1", "i2"), ("i3", "i1")]
    assert store.relations("i2") == [("i1", "i2")]


def test_writes_record_each_call_in_order() -> None:
    store = FakeStore()
    make_issue(store)
    store.set_labels("i1", ["x"])
    store.relate("i1", "i2")
    assert [name for name, *_ in store.writes] == ["create_issue", "set_labels", "relate"]


def test_snapshot_round_trip(tmp_path: Path) -> None:
    store = FakeStore()
    make_issue(store)
    store.put_document("d1", "i1", "Plan", "text")
    store.put_record("i1", approval("1"))
    store.relate("i1", "i2")
    store.create_project("p1", "ACME", "Feature", "about")
    store.set_project_dates("p1", "2026-11-01", None)
    store.set_issue_state("i1", "Done")
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(store.snapshot()))
    loaded = FakeStore.from_snapshot(path)
    assert loaded.snapshot() == store.snapshot()
    assert loaded.writes == []
    assert loaded.records("i1") == [approval("1")]
    assert loaded.project("p1") == store.project("p1")
    assert loaded.create_issue("i2", "ACME", "Next", "", None, []) == "i2"
    assert loaded.issue("i2")["number"] == 2


def test_fail_after_write_lands_then_raises() -> None:
    store = FakeStore()
    store.fail_after_write(1)
    with pytest.raises(WriteFailed):
        make_issue(store)
    assert store.issue("i1") is not None


def test_fail_after_write_counts_from_one() -> None:
    store = FakeStore()
    store.fail_after_write(2)
    make_issue(store)
    with pytest.raises(WriteFailed):
        store.set_labels("i1", ["x"])
    assert store.issue("i1")["labels"] == ["x"]


def test_snapshot_ignores_relation_order() -> None:
    first, second = FakeStore(), FakeStore()
    first.relate("i1", "i2")
    first.relate("i3", "i1")
    second.relate("i3", "i1")
    second.relate("i1", "i2")
    assert first.snapshot() == second.snapshot()
    assert first.relations("i1") == second.relations("i1")


def test_relations_keep_duplicates() -> None:
    store = FakeStore()
    store.relate("i1", "i2")
    store.relate("i1", "i2")
    assert store.relations("i1") == [("i1", "i2"), ("i1", "i2")]


def test_project_round_trip() -> None:
    store = FakeStore()
    assert store.project("p1") is None
    assert store.create_project("p1", "ACME", "Feature", "about") == "p1"
    expected = {
        "id": "p1",
        "name": "Feature",
        "description": "about",
        "lead": None,
        "lead_name": None,
        "start_date": None,
        "target_date": None,
        "sort_order": 0.0,
        "status": "backlog",
        "priority": 0,
        "labels": [],
        "url": "https://linear.invalid/project/p1",
        "finished": False,
    }
    assert store.project("p1") == expected
    store.set_project_dates("p1", "2026-11-01", "2026-12-01")
    assert store.project("p1") == {**expected, "start_date": "2026-11-01", "target_date": "2026-12-01"}
    store.set_project_dates("p1", None, None)
    assert store.project("p1") == expected
    assert [w[0] for w in store.writes] == ["create_project", "set_project_dates", "set_project_dates"]


def test_duplicate_project_raises_duplicate() -> None:
    store = FakeStore()
    store.create_project("p1", "ACME", "Feature", "about")
    with pytest.raises(DuplicateId) as caught:
        store.create_project("p1", "ACME", "Other", "")
    assert caught.value.entity == "Project"
    assert store.project("p1")["name"] == "Feature"
    assert len(store.writes) == 1


def test_team_projects_lists_only_that_team() -> None:
    store = FakeStore()
    store.create_project("p2", "ACME", "Second", "")
    store.create_project("p1", "ACME", "First", "")
    store.create_project("p3", "OTHER", "Third", "")
    assert [p["id"] for p in store.team_projects("ACME")] == ["p1", "p2"]
    assert [p["id"] for p in store.team_projects("OTHER")] == ["p3"]
    assert store.team_projects("NONE") == []


def test_project_issues_lists_members_with_state() -> None:
    store = FakeStore()
    store.create_project("p1", "ACME", "Feature", "")
    store.create_issue("i1", "ACME", "One", "", "p1", [])
    store.create_issue("i2", "ACME", "Two", "", "p1", ["deckhand"])
    store.create_issue("i3", "ACME", "Three", "", None, [])
    store.set_issue_state("i2", "Done")
    members = store.project_issues("p1")
    assert [(m["id"], m["state"], m["state_type"]) for m in members] == [
        ("i1", "Backlog", "backlog"),
        ("i2", "Done", "completed"),
    ]
    read_only = ("state", "state_type", "completed_at")
    assert {k: v for k, v in members[1].items() if k not in read_only} == store.issue("i2")
    assert not set(read_only) & set(store.issue("i2"))
    assert store.project_issues("none") == []


def test_records_carry_the_time_of_the_write() -> None:
    clock = iter(["2026-11-19T10:00:00.000Z", "2026-11-19T10:05:00.000Z"])
    store = FakeStore(now=lambda: next(clock))
    make_issue(store)
    store.put_record("i1", approval("1"))
    assert store.records("i1")[0].at == "2026-11-19T10:00:00.000Z"
    store.put_record("i1", approval("2"))
    assert store.records("i1")[0].at == "2026-11-19T10:05:00.000Z"


def test_a_record_put_again_reports_the_later_write_time() -> None:
    clock = iter(["2026-11-19T10:00:00.000Z", "2026-11-19T10:05:00.000Z"])
    store = FakeStore(now=lambda: next(clock))
    make_issue(store)
    store.put_record("i1", approval("1"))
    store.put_record("i1", Record("approval", "plan", "1", "captain", {"ok": False}))
    assert store.records("i1")[0].at == "2026-11-19T10:05:00.000Z"
    assert store.records("i1") == [Record("approval", "plan", "1", "captain", {"ok": False})]


def test_the_default_clock_writes_linears_form() -> None:
    store = FakeStore()
    make_issue(store)
    store.put_record("i1", approval("1"))
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", store.records("i1")[0].at)


def test_the_default_clock_orders_writes_made_in_one_millisecond() -> None:
    store = FakeStore()
    make_issue(store)
    for n in range(50):
        store.put_record("i1", Record("approval", f"i1:{n}", "1", "person:p", {}))
    times = [r.at for r in sorted(store.records("i1"), key=lambda r: int(r.subject.split(":")[1]))]
    assert times == sorted(set(times))


def test_assign_round_trip() -> None:
    store = FakeStore()
    make_issue(store)
    assert store.issue("i1")["assignee"] is None
    assert store.issue("i1")["assignee_name"] is None
    store.assign("i1", "user-2")
    assert store.issue("i1")["assignee"] == "user-2"
    assert store.writes[-1] == ("assign", "i1", "user-2")


def test_done_stamps_completed_at_and_reopening_clears_it() -> None:
    store = FakeStore(now=lambda: "2026-11-20T09:30:00.000Z")
    store.create_project("p1", "ACME", "Feature", "")
    store.create_issue("i1", "ACME", "One", "", "p1", [])
    assert store.project_issues("p1")[0]["completed_at"] is None
    store.set_issue_state("i1", "Done")
    assert store.project_issues("p1")[0]["completed_at"] == "2026-11-20T09:30:00.000Z"
    store.set_issue_state("i1", "In Progress")
    assert store.project_issues("p1")[0]["completed_at"] is None


def test_assigned_issue_shows_in_project_issues() -> None:
    store = FakeStore()
    store.create_issue("i1", "ACME", "T", "", "p1", [])
    store.assign("i1", "user-2")
    assert store.project_issues("p1")[0]["assignee"] == "user-2"


def test_viewer() -> None:
    assert FakeStore(viewer="user-9").viewer()["id"] == "user-9"


def test_project_documents_listed() -> None:
    clock = iter(["2026-11-19T10:00:00.000Z", "2026-11-19T11:00:00.000Z", "2026-11-19T12:00:00.000Z"])
    store = FakeStore(now=lambda: next(clock))
    store.put_document("d2", "p1", "Two", "b")
    store.put_document("d1", "p1", "One", "b")
    store.put_document("d3", "i1", "Other", "b")
    assert store.project_documents("p1") == [
        {
            "id": "d1",
            "title": "One",
            "url": "https://linear.invalid/document/d1",
            "at": "2026-11-19T11:00:00.000Z",
            "body": "b",
        },
        {
            "id": "d2",
            "title": "Two",
            "url": "https://linear.invalid/document/d2",
            "at": "2026-11-19T10:00:00.000Z",
            "body": "b",
        },
    ]
    assert "at" not in store.document("d1")


def test_records_are_refused_by_identifier() -> None:
    store = FakeStore()
    with pytest.raises(Refusal):
        store.put_record("ACME-5", Record("tier", "s", "v1", "person", {"level": 1}))
    with pytest.raises(Refusal):
        store.records("ACME-5")


def test_a_project_is_finished_once_it_has_stories_and_all_are_finished() -> None:
    store = FakeStore()
    store.create_project("p1", "ACME", "First", "")
    assert [p["finished"] for p in store.team_projects("ACME")] == [False]
    store.create_issue("s1", "ACME", "One", "", "p1", [])
    store.create_issue("s2", "ACME", "Two", "", "p1", [])
    store.set_issue_state("s1", "Done")
    assert store.project("p1")["finished"] is False
    store.set_issue_state("s2", "Canceled")
    assert store.project("p1")["finished"] is True
    assert [p["finished"] for p in store.team_projects("ACME")] == [True]


def test_recorded_lists_the_issues_holding_a_kind() -> None:
    store = FakeStore()
    store.put_record("s2", Record("tier", "s2", "v1", "person", {}))
    store.put_record("s1", Record("tier", "s1", "v1", "person", {}))
    store.put_record("s1", Record("sign-off-void", "s1", "v1", "person", {}))
    assert store.recorded("tier") == ["s1", "s2"]
    assert store.recorded("sign-off") == []


def test_fake_records_round_trip_without_a_url(tmp_path: Path) -> None:
    store = FakeStore()
    make_issue(store)
    store.put_record("i1", approval("1"))
    assert store.records("i1") == [approval("1")]
    assert "deckhand.invalid" not in json.dumps(store.snapshot())
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(store.snapshot()))
    loaded = FakeStore.from_snapshot(path)
    assert loaded.records("i1") == [approval("1")]
    assert loaded.records("i1")[0].at == store.records("i1")[0].at
    assert loaded.snapshot() == store.snapshot()


def test_attach_upserts_per_url() -> None:
    store = FakeStore()
    make_issue(store)
    url = "https://linear.app/acme/document/contract-1"
    store.attach("i1", url, "Plan approved", "first", {"version": "v1"})
    store.attach("i1", url, "Plan approved", "second", {"version": "v2", "round": 2})
    assert store.attachments("i1") == {
        url: {
            "url": url,
            "title": "Plan approved",
            "subtitle": "second",
            "metadata": {"version": "v2", "round": 2},
        }
    }
    assert store.records("i1") == []


def test_attach_refuses_nested_metadata() -> None:
    store = FakeStore()
    make_issue(store)
    with pytest.raises(ValueError):
        store.attach("i1", "https://linear.app/x", "T", "S", {"a": {"b": 1}})
    assert store.attachments("i1") == {}
    assert [name for name, *_ in store.writes] == ["create_issue"]


def test_issues_reads_each_known_id_with_its_state_in_the_order_asked() -> None:
    store = FakeStore()
    make_issue(store, "i1")
    make_issue(store, "i2")
    store.set_issue_state("i2", "Done")
    found = store.issues(["i2", "missing", "i1"])
    assert [(i["id"], i["state"], i["completed_at"] is not None) for i in found] == [
        ("i2", "Done", True),
        ("i1", "Backlog", False),
    ]
    assert {k: v for k, v in found[1].items() if k not in ("state", "state_type", "completed_at")} == store.issue("i1")


def test_attach_refuses_an_identifier() -> None:
    store = FakeStore()
    with pytest.raises(Refusal, match="keyed by the issue id"):
        store.attach("ACME-1", "https://linear.app/x", "T", "S", {})
    assert store.writes == []


def test_delete_project_removes_it_and_records_the_write() -> None:
    store = FakeStore()
    store.create_project("p1", "ACME", "Feature", "about")
    store.delete_project("p1")
    assert store.project("p1") is None
    assert [w[0] for w in store.writes] == ["create_project", "delete_project"]


def test_a_snapshot_without_a_key_names_it(tmp_path: Path) -> None:
    path = tmp_path / "snapshot.json"
    snapshot = FakeStore().snapshot()
    del snapshot["relations"]
    path.write_text(json.dumps(snapshot))
    with pytest.raises(ValueError, match="snapshot lacks relations"):
        FakeStore.from_snapshot(path)


def test_attach_returns_the_attachment_with_the_viewer_as_creator() -> None:
    store = FakeStore(viewer="user-9")
    make_issue(store)
    made = store.attach("i1", "https://linear.app/x", "T", "S", {"v": 1})
    assert made["url"] == "https://linear.app/x"
    assert made["creator"] == "user-9"
    assert made["metadata"] == {"v": 1}
    assert made["id"] and made["created_at"]
    assert store.attachments_of("i1") == [made]


def test_attachments_of_serves_every_attachment_of_an_issue() -> None:
    store = FakeStore()
    make_issue(store)
    store.attach("i1", "https://linear.app/a", "T", "S", {})
    store.attach("i1", "https://linear.app/b", "T", "S", {})
    assert [a["url"] for a in store.attachments_of("i1")] == ["https://linear.app/a", "https://linear.app/b"]
    assert store.attachments_of("none") == []


def test_delete_attachment_removes_it_and_records_the_write() -> None:
    store = FakeStore()
    make_issue(store)
    made = store.attach("i1", "https://linear.app/a", "T", "S", {})
    store.delete_attachment(made["id"])
    assert store.attachments_of("i1") == []
    assert store.writes[-1] == ("delete_attachment", made["id"])


def test_assign_returns_the_assignee_and_assignee_reads_it() -> None:
    store = FakeStore()
    make_issue(store)
    assert store.assignee("i1") is None
    assert store.assign("i1", "user-2") == "user-2"
    assert store.assignee("i1") == "user-2"


def test_set_project_lead_shows_on_the_project() -> None:
    store = FakeStore()
    store.create_project("p1", "ACME", "Feature", "about")
    assert store.project("p1")["lead"] is None
    store.set_project_lead("p1", "user-2")
    found = store.project("p1")
    assert (found["lead"], found["lead_name"]) == ("user-2", "user-2")
    assert store.writes[-1] == ("set_project_lead", "p1", "user-2")


def test_cancel_issue_marks_it_canceled() -> None:
    store = FakeStore()
    make_issue(store)
    store.cancel_issue("i1")
    assert store.issues(["i1"])[0]["state"] == "Canceled"
    assert store.writes[-1] == ("cancel_issue", "i1")


def test_set_issue_project_moves_the_issue_and_records_the_write() -> None:
    store = FakeStore()
    store.create_project("p1", "ACME", "Feature", "about")
    make_issue(store, "i1", project="p1")
    store.set_issue_project("i1", None)
    assert store.project_issues("p1") == []
    assert store.writes[-1] == ("set_issue_project", "i1", None)


def test_an_archived_issue_leaves_project_issues_and_is_listed_apart() -> None:
    store = FakeStore()
    store.create_project("p1", "ACME", "Feature", "about")
    make_issue(store, "i1", project="p1")
    make_issue(store, "i2", project="p1")
    store.archive_issue("i2")
    assert [i["id"] for i in store.project_issues("p1")] == ["i1"]
    assert store.archived_issues("p1") == ["i2"]
    assert store.issue("i2")["archived"] is True


def test_an_operator_view_shares_shared_kinds_and_not_machine_kinds() -> None:
    store = FakeStore(viewer="user-a")
    make_issue(store, project=None)
    other = store.operator("user-b", "Bea")
    store.put_record("i1", Record("decision-item", "i1:q1", "v1", "person", {"answer": "Yes"}))
    store.put_record("i1", Record("hand-start", "i1", "", "agent:hand", {}))
    other.put_record("i1", Record("wake", "i1", "n1", "agent:engine", {}))
    assert [r.kind for r in other.records("i1")] == ["decision-item", "wake"]
    assert [r.kind for r in store.records("i1")] == ["decision-item", "hand-start"]
    assert other.issue("i1") == store.issue("i1")
    assert other.viewer() == {"id": "user-b", "name": "Bea"}
    assert other.attach("i1", "https://x.invalid/a", "t", "", {})["creator"] == "user-b"
    assert [a["creator"] for a in store.attachments_of("i1")] == ["user-b"]
    assert store.writes == [
        ("create_issue", "i1"),
        ("put_record", "i1", "decision-item", "i1:q1"),
        ("put_record", "i1", "hand-start", "i1"),
    ]
    assert store.flush(lambda _: None) == [] and other.flush(lambda _: None) == []


def test_project_status_and_priority_are_written_and_recorded() -> None:
    store = FakeStore()
    store.create_project("p1", "ACME", "Feature", "about")
    store.set_project_status("p1", "started")
    store.set_project_priority("p1", 2)
    assert (store.project("p1")["status"], store.project("p1")["priority"]) == ("started", 2)
    assert store.writes[1:] == [("set_project_status", "p1", "started"), ("set_project_priority", "p1", 2)]


def test_a_snapshot_project_without_status_or_priority_reads_as_backlog_and_none() -> None:
    store = FakeStore()
    store.create_project("p1", "ACME", "Feature", "about")
    for key in ("status", "priority"):
        del store._projects["p1"][key]
    assert (store.project("p1")["status"], store.project("p1")["priority"]) == ("backlog", 0)
