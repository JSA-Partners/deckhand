from __future__ import annotations

import re
from pathlib import Path

import pytest

from deckhand.linear import queries
from deckhand.linear.client import DuplicateId, LinearError
from deckhand.ops import create_id, ensure_document, ensure_relation
from deckhand.records import Record
from deckhand.ref import Ref
from deckhand.step import Refusal
from deckhand.store.fake import FakeStore
from deckhand.store.linear import LinearStore
from deckhand.store.local import LocalRecords
from tests.fake_graphql import FakeGraphQL, Rewriting, team_id

UUID = "3f2b8c9e-7a41-4d55-9c1e-0a1b2c3d4e5f"
TEAM_ID = "team-1"
SETTINGS = create_id("ACME", "settings")
MORE = {"hasNextPage": True}
DONE = {"hasNextPage": False}


class FakeClient:
    def __init__(self, **responses: object) -> None:
        self.responses = {name: list(v) if isinstance(v, list) else [v] for name, v in responses.items()}
        self.calls: list[tuple[str, dict]] = []
        self.documents: list[str] = []

    def query(self, document: str, variables: dict) -> dict:
        match = re.search(r"(?:query|mutation) (\w+)", document)
        assert match is not None
        name = match.group(1)
        self.calls.append((name, variables))
        self.documents.append(document)
        response = self.responses[name].pop(0) if len(self.responses[name]) > 1 else self.responses[name][0]
        if isinstance(response, Exception):
            raise response
        return response

    @property
    def names(self) -> list[str]:
        return [name for name, _ in self.calls]


DONE_STATE = {"name": "Done", "type": "completed"}


def duplicate(entity: str) -> DuplicateId:
    return DuplicateId("INPUT_ERROR", f"conflict on insert of {entity}")


ISSUE_NODE = {
    "id": UUID,
    "identifier": "ACME-5",
    "number": 5,
    "branchName": "acme-5-title",
    "title": "Title",
    "description": "body",
    "team": {"key": "ACME"},
    "project": {"id": "proj-1"},
    "assignee": {"id": "user-1", "name": "Ada"},
    "labels": {"nodes": [{"id": "l1", "name": "deckhand"}], "pageInfo": {"hasNextPage": False}},
    "url": "https://linear.app/acme/issue/ACME-5",
    "archivedAt": None,
    "attachments": {"nodes": [], "pageInfo": {"hasNextPage": False}},
}


@pytest.fixture
def records(tmp_path: Path) -> LocalRecords:
    return LocalRecords(tmp_path / "deckhand.db")


def record(subject: str = "plan", kind: str = "approval") -> Record:
    return Record(kind, subject, "v1", "captain", {"ok": True})


def test_create_issue_resolves_team_and_labels(records: LocalRecords) -> None:
    client = FakeClient(
        TeamId={"teams": {"nodes": [{"id": TEAM_ID}]}},
        LabelIds={"issueLabels": {"nodes": [{"id": "l1", "name": "deckhand"}]}},
        IssueCreate={"issueCreate": {"success": True, "issue": {"id": UUID}}},
    )
    store = LinearStore(client, records)
    assert store.create_issue(UUID, "ACME", "Title", "body", "proj-1", ["deckhand"]) == UUID
    assert client.calls == [
        ("TeamId", {"key": "ACME"}),
        ("LabelIds", {"names": ["deckhand"], "teamId": TEAM_ID}),
        (
            "IssueCreate",
            {
                "input": {
                    "id": UUID,
                    "teamId": TEAM_ID,
                    "title": "Title",
                    "description": "body",
                    "projectId": "proj-1",
                    "labelIds": ["l1"],
                }
            },
        ),
    ]


def test_create_issue_without_project_or_labels_omits_them(records: LocalRecords) -> None:
    client = FakeClient(
        TeamId={"teams": {"nodes": [{"id": TEAM_ID}]}},
        IssueCreate={"issueCreate": {"success": True, "issue": {"id": UUID}}},
    )
    LinearStore(client, records).create_issue(UUID, "ACME", "T", "b", None, [])
    assert client.names == ["TeamId", "IssueCreate"]
    assert client.calls[1][1]["input"] == {"id": UUID, "teamId": TEAM_ID, "title": "T", "description": "b"}


def test_create_issue_repeat_id_raises_duplicate(records: LocalRecords) -> None:
    client = FakeClient(
        TeamId={"teams": {"nodes": [{"id": TEAM_ID}]}},
        IssueCreate=duplicate("Issue"),
    )
    with pytest.raises(DuplicateId):
        LinearStore(client, records).create_issue(UUID, "ACME", "T", "b", None, [])


def test_create_issue_unknown_team_is_refused(records: LocalRecords) -> None:
    client = FakeClient(TeamId={"teams": {"nodes": []}})
    with pytest.raises(Refusal, match="ACME"):
        LinearStore(client, records).create_issue(UUID, "ACME", "T", "b", None, [])
    assert client.names == ["TeamId"]


def test_create_issue_unknown_label_is_refused_naming_it(records: LocalRecords) -> None:
    client = FakeClient(
        TeamId={"teams": {"nodes": [{"id": TEAM_ID}]}},
        LabelIds={"issueLabels": {"nodes": [{"id": "l1", "name": "deckhand"}]}},
    )
    with pytest.raises(Refusal, match="ghost"):
        LinearStore(client, records).create_issue(UUID, "ACME", "T", "b", None, ["deckhand", "ghost"])
    assert "IssueCreate" not in client.names


def test_issue_maps_the_node(records: LocalRecords) -> None:
    client = FakeClient(Issue={"issue": ISSUE_NODE})
    assert LinearStore(client, records).issue(UUID) == {
        "id": UUID,
        "team": "ACME",
        "number": 5,
        "identifier": "ACME-5",
        "branch_name": "acme-5-title",
        "title": "Title",
        "description": "body",
        "project": "proj-1",
        "labels": ["deckhand"],
        "assignee": "user-1",
        "assignee_name": "Ada",
        "url": "https://linear.app/acme/issue/ACME-5",
        "archived": False,
    }
    assert client.calls == [("Issue", {"id": UUID})]


def test_issue_without_project_maps_none(records: LocalRecords) -> None:
    client = FakeClient(Issue={"issue": {**ISSUE_NODE, "project": None}})
    assert LinearStore(client, records).issue(UUID)["project"] is None


def test_issue_not_found_is_none(records: LocalRecords) -> None:
    client = FakeClient(Issue=LinearError("INPUT_ERROR", "Entity not found: Issue"))
    assert LinearStore(client, records).issue(UUID) is None


def test_issue_other_errors_propagate(records: LocalRecords) -> None:
    client = FakeClient(Issue=LinearError("network", "could not reach Linear"))
    with pytest.raises(LinearError):
        LinearStore(client, records).issue(UUID)


def test_issue_by_ref_queries_by_identifier(records: LocalRecords) -> None:
    client = FakeClient(Issue={"issue": ISSUE_NODE})
    found = LinearStore(client, records).issue_by_ref(Ref("ACME", 5))
    assert found is not None and found["id"] == UUID
    assert client.calls == [("Issue", {"id": "ACME-5"})]


def test_set_labels_resolves_ids_in_the_issue_team(records: LocalRecords) -> None:
    client = FakeClient(
        Issue={"issue": ISSUE_NODE},
        TeamId={"teams": {"nodes": [{"id": TEAM_ID}]}},
        LabelIds={"issueLabels": {"nodes": [{"id": "l2", "name": "ready"}]}},
        IssueUpdate={"issueUpdate": {"success": True}},
    )
    LinearStore(client, records).set_labels(UUID, ["ready"])
    assert client.calls == [
        ("Issue", {"id": UUID}),
        ("TeamId", {"key": "ACME"}),
        ("LabelIds", {"names": ["ready"], "teamId": TEAM_ID}),
        ("IssueUpdate", {"id": UUID, "input": {"labelIds": ["l2"]}}),
    ]


def test_workspace_label_survives_repository_swap(records: LocalRecords) -> None:
    workspace_label = {"id": "w1", "name": "Urgent"}
    client = FakeClient(
        Issue={"issue": ISSUE_NODE},
        TeamId={"teams": {"nodes": [{"id": TEAM_ID}]}},
        LabelIds={"issueLabels": {"nodes": [{"id": "l2", "name": "gadgets"}, workspace_label]}},
        IssueUpdate={"issueUpdate": {"success": True}},
    )
    LinearStore(client, records).set_labels(UUID, ["gadgets", "Urgent"])
    assert client.calls[-1] == ("IssueUpdate", {"id": UUID, "input": {"labelIds": ["l2", "w1"]}})
    assert "null: true" in client.documents[2]


def test_set_labels_empty_clears_without_lookup(records: LocalRecords) -> None:
    client = FakeClient(IssueUpdate={"issueUpdate": {"success": True}})
    LinearStore(client, records).set_labels(UUID, [])
    assert client.calls == [("IssueUpdate", {"id": UUID, "input": {"labelIds": []}})]


def test_put_document_on_an_issue_creates_without_a_lookup(records: LocalRecords) -> None:
    client = FakeClient(DocumentCreate={"documentCreate": {"success": True, "document": {"id": "d1"}}})
    LinearStore(client, records).put_document("d1", UUID, "Plan", "# Plan")
    assert client.calls == [
        ("DocumentCreate", {"input": {"id": "d1", "issueId": UUID, "title": "Plan", "content": "# Plan"}}),
    ]


def test_a_story_map_write_makes_no_issue_lookup(records: LocalRecords) -> None:
    client = FakeClient(DocumentCreate={"documentCreate": {"success": True, "document": {"id": "d1"}}})
    LinearStore(client, records).put_document("d1", "proj-1", "Story map", "# Map", project=True)
    assert client.calls == [
        ("DocumentCreate", {"input": {"id": "d1", "projectId": "proj-1", "title": "Story map", "content": "# Map"}}),
    ]


def test_put_document_repeat_id_updates(records: LocalRecords) -> None:
    client = FakeClient(DocumentCreate=duplicate("Document"), DocumentUpdate={"documentUpdate": {"success": True}})
    LinearStore(client, records).put_document("d1", UUID, "Plan", "# New")
    assert client.calls[-1] == ("DocumentUpdate", {"id": "d1", "input": {"title": "Plan", "content": "# New"}})


def test_put_document_other_duplicate_entity_propagates(records: LocalRecords) -> None:
    client = FakeClient(DocumentCreate=duplicate("Issue"))
    with pytest.raises(DuplicateId):
        LinearStore(client, records).put_document("d1", UUID, "Plan", "x")


@pytest.mark.parametrize(
    "error",
    [
        LinearError("graphql", "Entity not found: Issue"),
        LinearError("INPUT_ERROR", "Argument invalid: label not found"),
    ],
)
def test_a_not_found_message_without_the_code_is_not_missing(records: LocalRecords, error: LinearError) -> None:
    client = FakeClient(Issue=error)
    with pytest.raises(LinearError):
        LinearStore(client, records).issue(UUID)


def test_document_maps_the_node(records: LocalRecords) -> None:
    node = {"id": "d1", "title": "Plan", "content": "# Plan", "issue": {"id": UUID}, "project": None}
    client = FakeClient(Document={"document": node})
    assert LinearStore(client, records).document("d1") == {
        "id": "d1",
        "parent": UUID,
        "title": "Plan",
        "body": "# Plan",
    }
    assert client.calls == [("Document", {"id": "d1"})]


def test_document_of_a_project_names_the_project(records: LocalRecords) -> None:
    node = {"id": "d1", "title": "Plan", "content": "x", "issue": None, "project": {"id": "proj-1"}}
    client = FakeClient(Document={"document": node})
    assert LinearStore(client, records).document("d1")["parent"] == "proj-1"


def test_document_not_found_is_none(records: LocalRecords) -> None:
    client = FakeClient(Document=LinearError("INPUT_ERROR", "Entity not found: Document"))
    assert LinearStore(client, records).document("d1") is None


def test_put_record_sends_nothing_to_linear(tmp_path: Path) -> None:
    client = FakeClient()
    store = LinearStore(client, LocalRecords(tmp_path / "deckhand.db"))
    store.put_record(UUID, record("plan"))
    store.put_record(UUID, record("review"))
    assert [r.subject for r in store.records(UUID)] == ["plan", "review"]
    assert client.calls == []


def test_relate_sends_blocker_as_issue_and_blocked_as_related(records: LocalRecords) -> None:
    client = FakeClient(IssueRelationCreate={"issueRelationCreate": {"success": True}})
    LinearStore(client, records).relate("a", "b")
    assert client.calls == [
        ("IssueRelationCreate", {"input": {"issueId": "a", "relatedIssueId": "b", "type": "blocks"}})
    ]


def test_relations_reads_both_directions_blocks_only_sorted(records: LocalRecords) -> None:
    node = {
        "id": "m",
        "relations": {
            "nodes": [
                {"type": "blocks", "relatedIssue": {"id": "z"}},
                {"type": "related", "relatedIssue": {"id": "q"}},
            ],
            "pageInfo": DONE,
        },
        "inverseRelations": {
            "nodes": [
                {"type": "blocks", "issue": {"id": "a"}},
                {"type": "duplicate", "issue": {"id": "p"}},
            ],
            "pageInfo": DONE,
        },
    }
    client = FakeClient(IssueRelations={"issue": node})
    assert LinearStore(client, records).relations("m") == [("a", "m"), ("m", "z")]
    assert client.calls == [("IssueRelations", {"id": "m"})]


def test_relations_of_a_missing_issue_is_empty(records: LocalRecords) -> None:
    client = FakeClient(IssueRelations=LinearError("INPUT_ERROR", "Entity not found: Issue"))
    assert LinearStore(client, records).relations("m") == []


def page(nodes: list[dict], cursor: str | None = None) -> dict:
    info = {"hasNextPage": True, "endCursor": cursor} if cursor else {"hasNextPage": False, "endCursor": None}
    return {"nodes": nodes, "pageInfo": info}


NO_RELATIONS = {"relations": page([]), "inverseRelations": page([])}
LIVE = {"url": "https://linear.app/acme/issue/ACME-5", "archivedAt": None, "attachments": page([])}


def test_issue_labels_past_one_page_are_read_in_full(records: LocalRecords) -> None:
    first = [{"id": f"l{n}", "name": f"label-{n}"} for n in range(20)]
    client = FakeClient(
        Issue={"issue": {**ISSUE_NODE, "labels": page(first, "c1")}},
        IssueLabels={"issue": {"labels": page([{"id": "l20", "name": "label-20"}])}},
    )
    found = LinearStore(client, records).issue(UUID)
    assert found["labels"] == [f"label-{n}" for n in range(21)]
    assert client.calls[1] == ("IssueLabels", {"id": UUID, "after": "c1"})


def test_relations_past_one_page_are_read_in_both_directions(records: LocalRecords) -> None:
    node = {
        "id": "m",
        "relations": page([{"type": "blocks", "relatedIssue": {"id": "z"}}], "r1"),
        "inverseRelations": page([{"type": "blocks", "issue": {"id": "a"}}], "i1"),
    }
    client = FakeClient(
        IssueRelations={"issue": node},
        IssueRelationsPage={"issue": {"relations": page([{"type": "blocks", "relatedIssue": {"id": "y"}}])}},
        IssueInverseRelationsPage={"issue": {"inverseRelations": page([{"type": "blocks", "issue": {"id": "b"}}])}},
    )
    assert LinearStore(client, records).relations("m") == [("a", "m"), ("b", "m"), ("m", "y"), ("m", "z")]
    assert client.calls[1:] == [
        ("IssueRelationsPage", {"id": "m", "after": "r1"}),
        ("IssueInverseRelationsPage", {"id": "m", "after": "i1"}),
    ]


OTHER = "7c1d2e3f-4a5b-4c6d-8e7f-901a2b3c4d5e"
OTHER_NODE = {**ISSUE_NODE, "id": OTHER, "identifier": "ACME-6", "number": 6}


def test_set_labels_writes_the_uuid_whichever_form_is_passed(records: LocalRecords) -> None:
    for form in (UUID, "ACME-5"):
        client = FakeClient(Issue={"issue": ISSUE_NODE}, IssueUpdate={"issueUpdate": {"success": True}})
        LinearStore(client, records).set_labels(form, [])
        assert client.calls[-1] == ("IssueUpdate", {"id": UUID, "input": {"labelIds": []}})


def test_relate_writes_uuids_for_identifiers(records: LocalRecords) -> None:
    client = FakeClient(
        Issue=[{"issue": ISSUE_NODE}, {"issue": OTHER_NODE}],
        IssueRelationCreate={"issueRelationCreate": {"success": True}},
    )
    LinearStore(client, records).relate("ACME-5", "ACME-6")
    writes = [variables["input"] for name, variables in client.calls if name != "Issue"]
    assert (writes[0]["issueId"], writes[0]["relatedIssueId"]) == (UUID, OTHER)


def test_ensure_relation_writes_nothing_when_held_whichever_form_is_passed(records: LocalRecords) -> None:
    held = {
        "issue": {
            "id": UUID,
            "relations": {"nodes": [{"type": "blocks", "relatedIssue": {"id": OTHER}}], "pageInfo": DONE},
            "inverseRelations": {"nodes": [], "pageInfo": DONE},
        }
    }
    for blocker, blocked in ((UUID, OTHER), ("ACME-5", "ACME-6")):
        client = FakeClient(Issue=[{"issue": ISSUE_NODE}, {"issue": OTHER_NODE}], IssueRelations=held)
        ensure_relation(LinearStore(client, records), blocker, blocked)
        assert "IssueRelationCreate" not in client.names


def test_an_unknown_identifier_refuses_before_any_write(records: LocalRecords) -> None:
    client = FakeClient(Issue=LinearError("INPUT_ERROR", "Entity not found: Issue"))
    with pytest.raises(Refusal, match="ACME-99"):
        LinearStore(client, records).relate("ACME-99", UUID)
    assert client.names == ["Issue"]


PROJECT_NODE = {
    "id": "proj-1",
    "name": "Feature",
    "description": "about",
    "url": "https://linear.app/acme/project/feature",
    "startDate": "2026-11-01",
    "targetDate": None,
    "sortOrder": 2.5,
    "priority": 2,
    "status": {"type": "started"},
    "lead": {"id": "user-1", "name": "Ada"},
    "labels": {"nodes": [{"name": "deckhand"}], "pageInfo": {"hasNextPage": False}},
    "anyIssue": {"nodes": [{"id": "s1"}]},
    "unfinished": {"nodes": [{"id": "s1"}]},
}
PROJECT = {
    "id": "proj-1",
    "name": "Feature",
    "description": "about",
    "url": "https://linear.app/acme/project/feature",
    "start_date": "2026-11-01",
    "target_date": None,
    "sort_order": 2.5,
    "status": "started",
    "priority": 2,
    "lead": "user-1",
    "lead_name": "Ada",
    "labels": ["deckhand"],
    "finished": False,
}
FINISHED_NAMES = ["Done", "Canceled", "Duplicate"]


def test_projects_carry_their_sort_order(records: LocalRecords) -> None:
    client = FakeClient(Project={"project": {**PROJECT_NODE, "sortOrder": -3.25}})
    assert LinearStore(client, records).project("proj-1")["sort_order"] == -3.25


def test_create_project_resolves_the_team_and_sends_teamids(records: LocalRecords) -> None:
    client = FakeClient(
        TeamId={"teams": {"nodes": [{"id": TEAM_ID}]}},
        ProjectCreate={"projectCreate": {"success": True, "project": {"id": "proj-1"}}},
    )
    assert LinearStore(client, records).create_project("proj-1", "ACME", "Feature", "about") == "proj-1"
    assert client.calls == [
        ("TeamId", {"key": "ACME"}),
        (
            "ProjectCreate",
            {"input": {"id": "proj-1", "name": "Feature", "description": "about", "teamIds": [TEAM_ID]}},
        ),
    ]


def test_create_project_sends_project_label_ids(records: LocalRecords) -> None:
    client = FakeClient(
        TeamId={"teams": {"nodes": [{"id": TEAM_ID}]}},
        ProjectLabelIds={"projectLabels": {"nodes": [{"id": "pl1", "name": "deckhand"}]}},
        ProjectCreate={"projectCreate": {"success": True, "project": {"id": "proj-1"}}},
    )
    LinearStore(client, records).create_project("proj-1", "ACME", "Feature", "about", ["deckhand"])
    assert client.calls[1:] == [
        ("ProjectLabelIds", {"names": ["deckhand"]}),
        (
            "ProjectCreate",
            {
                "input": {
                    "id": "proj-1",
                    "name": "Feature",
                    "description": "about",
                    "teamIds": [TEAM_ID],
                    "labelIds": ["pl1"],
                }
            },
        ),
    ]


def test_set_project_labels_refuses_a_label_the_workspace_lacks(records: LocalRecords) -> None:
    client = FakeClient(ProjectLabelIds={"projectLabels": {"nodes": []}})
    with pytest.raises(Refusal, match="no project label named deckhand"):
        LinearStore(client, records).set_project_labels("proj-1", ["deckhand"])
    assert client.names == ["ProjectLabelIds"]


def test_set_project_labels_replaces_the_list(records: LocalRecords) -> None:
    client = FakeClient(
        ProjectLabelIds={"projectLabels": {"nodes": [{"id": "pl1", "name": "deckhand"}]}},
        ProjectUpdate={"projectUpdate": {"success": True}},
    )
    LinearStore(client, records).set_project_labels("proj-1", ["deckhand"])
    assert client.calls[-1] == ("ProjectUpdate", {"id": "proj-1", "input": {"labelIds": ["pl1"]}})


def test_project_past_one_page_of_labels_refuses(records: LocalRecords) -> None:
    node = {**PROJECT_NODE, "labels": {"nodes": [], "pageInfo": MORE}}
    client = FakeClient(Project={"project": node})
    with pytest.raises(Refusal, match="more than 10 project labels"):
        LinearStore(client, records).project("proj-1")


def test_create_project_repeat_id_raises_duplicate(records: LocalRecords) -> None:
    client = FakeClient(TeamId={"teams": {"nodes": [{"id": TEAM_ID}]}}, ProjectCreate=duplicate("Project"))
    with pytest.raises(DuplicateId) as caught:
        LinearStore(client, records).create_project("proj-1", "ACME", "Feature", "about")
    assert caught.value.entity == "Project"


def test_project_maps_the_node(records: LocalRecords) -> None:
    client = FakeClient(Project={"project": PROJECT_NODE})
    assert LinearStore(client, records).project("proj-1") == PROJECT
    assert client.calls == [("Project", {"id": "proj-1", "finished": FINISHED_NAMES})]


def test_project_not_found_is_none(records: LocalRecords) -> None:
    client = FakeClient(Project=LinearError("INPUT_ERROR", "Entity not found: Project"))
    assert LinearStore(client, records).project("proj-1") is None


def test_project_other_errors_propagate(records: LocalRecords) -> None:
    client = FakeClient(Project=LinearError("INPUT_ERROR", "bad"))
    with pytest.raises(LinearError):
        LinearStore(client, records).project("proj-1")


def test_team_projects_queries_the_team_and_maps_nodes(records: LocalRecords) -> None:
    client = FakeClient(
        TeamId={"teams": {"nodes": [{"id": TEAM_ID}]}},
        TeamProjects={"team": {"projects": {"nodes": [PROJECT_NODE], "pageInfo": DONE}, "settings": page([])}},
    )
    assert LinearStore(client, records).team_projects("ACME") == [PROJECT]
    assert client.calls[1] == (
        "TeamProjects",
        {"id": TEAM_ID, "finished": FINISHED_NAMES, "settings": SETTINGS, "after": None},
    )


def test_team_projects_read_across_pages(records: LocalRecords) -> None:
    later = {**PROJECT_NODE, "id": "proj-2"}
    client = FakeClient(
        TeamId={"teams": {"nodes": [{"id": TEAM_ID}]}},
        TeamProjects=[
            {"team": {"projects": page([PROJECT_NODE], "p1"), "settings": page([])}},
            {"team": {"projects": page([later]), "settings": page([])}},
        ],
    )
    assert [p["id"] for p in LinearStore(client, records).team_projects("ACME")] == ["proj-1", "proj-2"]
    assert client.calls[2] == (
        "TeamProjects",
        {"id": TEAM_ID, "finished": FINISHED_NAMES, "settings": SETTINGS, "after": "p1"},
    )


def test_feature_projects_asks_for_the_named_features_and_keeps_the_settings(records: LocalRecords) -> None:
    settings = {"id": SETTINGS, "attachments": page([attachment_node("a1")])}
    client = FakeClient(
        TeamId={"teams": {"nodes": [{"id": TEAM_ID}]}},
        FeatureProjects={"team": {"projects": page([PROJECT_NODE]), "settings": page([settings])}},
    )
    store = LinearStore(client, records)
    assert store.feature_projects("ACME", ("proj-9",)) == [PROJECT]
    assert client.calls[1] == (
        "FeatureProjects",
        {
            "id": TEAM_ID,
            "finished": FINISHED_NAMES,
            "settings": SETTINGS,
            "label": "deckhand",
            "ids": ["proj-9"],
            "after": None,
        },
    )
    assert store.attachments_of(SETTINGS) == [attachment("a1")]


def test_set_project_dates_sends_both_dates_and_null_clears(records: LocalRecords) -> None:
    client = FakeClient(ProjectUpdate={"projectUpdate": {"success": True}})
    store = LinearStore(client, records)
    store.set_project_dates("proj-1", "2026-11-01", "2026-12-01")
    store.set_project_dates("proj-1", None, None)
    assert client.calls == [
        ("ProjectUpdate", {"id": "proj-1", "input": {"startDate": "2026-11-01", "targetDate": "2026-12-01"}}),
        ("ProjectUpdate", {"id": "proj-1", "input": {"startDate": None, "targetDate": None}}),
    ]


def test_project_issues_maps_nodes_with_state(records: LocalRecords) -> None:
    node = {
        "id": UUID,
        "identifier": "ACME-5",
        "number": 5,
        "branchName": "acme-5-title",
        "title": "Title",
        "description": "body",
        "team": {"key": "ACME"},
        "state": DONE_STATE,
        "completedAt": "2026-11-20T09:30:00.000Z",
        "assignee": {"id": "user-1", "name": "Ada"},
        "labels": {"nodes": [{"name": "deckhand"}], "pageInfo": DONE},
        **NO_RELATIONS,
        **LIVE,
    }
    client = FakeClient(ProjectIssues={"project": {"issues": {"nodes": [node], "pageInfo": DONE}}})
    assert LinearStore(client, records).project_issues("proj-1") == [
        {
            "id": UUID,
            "team": "ACME",
            "number": 5,
            "identifier": "ACME-5",
            "branch_name": "acme-5-title",
            "title": "Title",
            "description": "body",
            "project": "proj-1",
            "labels": ["deckhand"],
            "assignee": "user-1",
            "assignee_name": "Ada",
            "url": "https://linear.app/acme/issue/ACME-5",
            "archived": False,
            "state": "Done",
            "state_type": "completed",
            "completed_at": "2026-11-20T09:30:00.000Z",
        }
    ]
    assert client.calls == [("ProjectIssues", {"id": "proj-1", "after": None})]
    assert "completedAt" in client.documents[0]


def issue_node(number: int, assignee: dict | None = None) -> dict:
    return {
        "id": f"id-{number}",
        "identifier": f"ACME-{number}",
        "number": number,
        "branchName": f"acme-{number}-t",
        "title": "T",
        "description": "",
        "team": {"key": "ACME"},
        "state": DONE_STATE,
        "completedAt": None,
        "assignee": assignee,
        "labels": {"nodes": [], "pageInfo": DONE},
        **NO_RELATIONS,
        **LIVE,
    }


def test_project_issues_read_across_pages(records: LocalRecords) -> None:
    client = FakeClient(
        ProjectIssues=[
            {"project": {"issues": {"nodes": [issue_node(1)], "pageInfo": {"hasNextPage": True, "endCursor": "c1"}}}},
            {"project": {"issues": {"nodes": [issue_node(2)], "pageInfo": DONE}}},
        ]
    )
    found = LinearStore(client, records).project_issues("proj-1")
    assert [i["number"] for i in found] == [1, 2]
    assert found[0]["assignee"] is None
    assert found[0]["assignee_name"] is None
    assert found[0]["completed_at"] is None
    assert client.calls[1] == ("ProjectIssues", {"id": "proj-1", "after": "c1"})


def test_project_issues_read_labels_past_the_nested_page(records: LocalRecords) -> None:
    first = [{"id": f"l{n}", "name": f"label-{n}"} for n in range(10)]
    node = {**issue_node(5), "labels": page(first, "c1")}
    client = FakeClient(
        ProjectIssues={"project": {"issues": page([node])}},
        IssueLabels={"issue": {"labels": page([{"id": "l10", "name": "label-10"}])}},
    )
    found = LinearStore(client, records).project_issues("proj-1")
    assert found[0]["labels"] == [f"label-{n}" for n in range(11)]
    assert client.calls[1] == ("IssueLabels", {"id": "id-5", "after": "c1"})


def test_project_issues_of_a_missing_project_is_empty(records: LocalRecords) -> None:
    client = FakeClient(ProjectIssues=LinearError("INPUT_ERROR", "Entity not found: Project"))
    assert LinearStore(client, records).project_issues("proj-1") == []


def test_set_issue_text_updates_title_and_description(records: LocalRecords) -> None:
    client = FakeClient(IssueUpdate={"issueUpdate": {"success": True}})
    LinearStore(client, records).set_issue_text(UUID, "New", "Body")
    assert client.calls == [("IssueUpdate", {"id": UUID, "input": {"title": "New", "description": "Body"}})]


@pytest.mark.parametrize("project", ["proj-2", None])
def test_set_issue_project_moves_the_issue_and_writes_no_state(records: LocalRecords, project: str | None) -> None:
    client = FakeClient(IssueUpdate={"issueUpdate": {"success": True}})
    LinearStore(client, records).set_issue_project(UUID, project)
    assert client.calls == [("IssueUpdate", {"id": UUID, "input": {"projectId": project}})]


def test_the_fake_linear_moves_an_issue_out_of_its_project() -> None:
    store = FakeStore()
    store.create_project("p1", "ACME", "Feature", "")
    store.create_issue(UUID, "ACME", "t", "d", "p1", [])
    FakeGraphQL(store).query(queries.ISSUE_UPDATE, {"id": UUID, "input": {"projectId": None}})
    assert store.project_issues("p1") == []
    assert store.writes[-1] == ("set_issue_project", UUID, None)


def test_repository_labels_lists_the_children_of_the_group(records: LocalRecords) -> None:
    nodes = [
        {"id": "g", "name": "Repository", "isGroup": True, "parent": None},
        {"id": "l1", "name": "widgets", "isGroup": False, "parent": {"name": "Repository"}},
        {"id": "l2", "name": "ready", "isGroup": False, "parent": None},
    ]
    client = FakeClient(
        TeamId={"teams": {"nodes": [{"id": TEAM_ID}]}},
        TeamLabels={"team": {"labels": {"nodes": nodes, "pageInfo": DONE}}},
    )
    assert LinearStore(client, records).repository_labels("ACME") == ["widgets"]


def test_repository_labels_read_across_pages(records: LocalRecords) -> None:
    group = {"id": "g", "name": "Repository", "isGroup": True, "parent": None}
    child = {"id": "l1", "name": "widgets", "isGroup": False, "parent": {"name": "Repository"}}
    client = FakeClient(
        TeamId={"teams": {"nodes": [{"id": TEAM_ID}]}},
        TeamLabels=[{"team": {"labels": page([group], "t1")}}, {"team": {"labels": page([child])}}],
    )
    assert LinearStore(client, records).repository_labels("ACME") == ["widgets"]
    assert client.calls[2] == ("TeamLabels", {"id": TEAM_ID, "after": "t1"})


def test_issue_carries_the_assignee(records: LocalRecords) -> None:
    client = FakeClient(Issue={"issue": ISSUE_NODE})
    found = LinearStore(client, records).issue(UUID)
    assert found["assignee"] == "user-1"
    assert found["assignee_name"] == "Ada"


def test_an_unassigned_issue_has_no_assignee(records: LocalRecords) -> None:
    client = FakeClient(Issue={"issue": {**ISSUE_NODE, "assignee": None}})
    found = LinearStore(client, records).issue(UUID)
    assert found["assignee"] is None
    assert found["assignee_name"] is None


def test_assign_round_trip(records: LocalRecords) -> None:
    held = {"issueUpdate": {"success": True, "issue": {"assignee": {"id": "user-1"}}}}
    client = FakeClient(IssueUpdate=held, Issue={"issue": ISSUE_NODE})
    store = LinearStore(client, records)
    store.assign("ACME-5", "user-1")
    assert client.calls[-1] == ("IssueUpdate", {"id": UUID, "input": {"assigneeId": "user-1"}})
    assert store.issue(UUID)["assignee"] == "user-1"


def test_viewer(records: LocalRecords) -> None:
    client = FakeClient(Viewer={"viewer": {"id": "user-1", "name": "Ada"}})
    assert LinearStore(client, records).viewer() == {"id": "user-1", "name": "Ada"}


def test_project_documents_carry_their_body_across_pages(records: LocalRecords) -> None:
    client = FakeClient(
        ProjectDocuments=[
            {
                "project": {
                    "documents": {
                        "nodes": [
                            {
                                "id": "d1",
                                "title": "One",
                                "url": "https://linear.app/d1",
                                "content": "First.",
                                "updatedAt": "2026-11-19T10:00:00.000Z",
                            }
                        ],
                        "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
                    }
                }
            },
            {
                "project": {
                    "documents": {
                        "nodes": [
                            {
                                "id": "d2",
                                "title": "Two",
                                "url": "https://linear.app/d2",
                                "content": "Second.",
                                "updatedAt": "2026-11-19T11:00:00.000Z",
                            }
                        ],
                        "pageInfo": DONE,
                    }
                }
            },
        ]
    )
    assert LinearStore(client, records).project_documents("proj-1") == [
        {
            "id": "d1",
            "title": "One",
            "url": "https://linear.app/d1",
            "at": "2026-11-19T10:00:00.000Z",
            "body": "First.",
        },
        {
            "id": "d2",
            "title": "Two",
            "url": "https://linear.app/d2",
            "at": "2026-11-19T11:00:00.000Z",
            "body": "Second.",
        },
    ]
    assert client.calls[1] == ("ProjectDocuments", {"id": "proj-1", "after": "c1"})


def test_project_documents_of_a_missing_project_is_empty(records: LocalRecords) -> None:
    client = FakeClient(ProjectDocuments=LinearError("INPUT_ERROR", "Entity not found: Project"))
    assert LinearStore(client, records).project_documents("proj-1") == []


def test_a_store_asks_for_a_team_id_once(records: LocalRecords) -> None:
    client = FakeClient(
        TeamId={"teams": {"nodes": [{"id": TEAM_ID}]}},
        IssueCreate={"issueCreate": {"success": True, "issue": {"id": UUID}}},
    )
    store = LinearStore(client, records)
    store.create_issue(UUID, "ACME", "One", "", None, [])
    store.create_issue(OTHER, "ACME", "Two", "", None, [])
    assert client.names == ["TeamId", "IssueCreate", "IssueCreate"]


def test_a_store_given_known_team_ids_asks_for_none(records: LocalRecords) -> None:
    client = FakeClient(IssueCreate={"issueCreate": {"success": True, "issue": {"id": UUID}}})
    LinearStore(client, records, {"ACME": TEAM_ID}).create_issue(UUID, "ACME", "One", "", None, [])
    assert client.calls == [
        ("IssueCreate", {"input": {"id": UUID, "teamId": TEAM_ID, "title": "One", "description": ""}})
    ]


@pytest.mark.parametrize(
    ("any_issue", "unfinished", "finished"),
    [([], [], False), ([{"id": "s1"}], [{"id": "s1"}], False), ([{"id": "s1"}], [], True)],
)
def test_a_project_is_finished_when_it_has_stories_and_none_unfinished(
    any_issue: list, unfinished: list, finished: bool, records: LocalRecords
) -> None:
    node = {**PROJECT_NODE, "anyIssue": {"nodes": any_issue}, "unfinished": {"nodes": unfinished}}
    client = FakeClient(Project={"project": node})
    assert LinearStore(client, records).project("proj-1")["finished"] is finished
    assert client.calls == [("Project", {"id": "proj-1", "finished": FINISHED_NAMES})]


def test_recorded_reads_the_local_records(records: LocalRecords) -> None:
    records.put_record(UUID, record())
    client = FakeClient()
    assert LinearStore(client, records).recorded("approval") == [UUID]
    assert client.calls == []


CREATED = {
    "attachmentCreate": {
        "success": True,
        "attachment": {
            "id": "att-1",
            "url": "https://linear.app/x",
            "creator": {"id": "user-1"},
            "createdAt": "2026-12-01T10:00:00.000Z",
            "metadata": {"v": 1},
        },
    }
}


def test_linear_attach_sends_one_mutation(records: LocalRecords) -> None:
    client = FakeClient(AttachmentCreate=CREATED)
    store = LinearStore(client, records)
    url = "https://linear.app/acme/document/contract-1"
    store.attach(UUID, url, "Plan approved", "since", {"version": "v1", "round": 2})
    assert client.calls == [
        (
            "AttachmentCreate",
            {
                "input": {
                    "issueId": UUID,
                    "url": url,
                    "title": "Plan approved",
                    "subtitle": "since",
                    "metadata": {"version": "v1", "round": 2},
                    "groupBySource": True,
                }
            },
        )
    ]


def test_linear_attach_refuses_nested_metadata_before_any_request(records: LocalRecords) -> None:
    client = FakeClient()
    store = LinearStore(client, records)
    with pytest.raises(ValueError):
        store.attach(UUID, "https://linear.app/x", "T", "S", {"a": {"b": 1}})
    assert client.calls == []


def blocks(*ids: str) -> list[dict]:
    return [{"type": "blocks", "relatedIssue": {"id": id}} for id in ids]


def blocked_by(*ids: str) -> list[dict]:
    return [{"type": "blocks", "issue": {"id": id}} for id in ids]


def related(number: int, outward: dict, inward: dict) -> dict:
    return {**issue_node(number), "relations": outward, "inverseRelations": inward}


def test_relations_come_from_the_project_issues_read(records: LocalRecords) -> None:
    nodes = [related(1, page(blocks("id-2")), page([])), related(2, page([]), page(blocked_by("id-1")))]
    client = FakeClient(ProjectIssues={"project": {"issues": page(nodes)}})
    store = LinearStore(client, records)
    store.project_issues("proj-1")
    assert store.relations("id-1") == [("id-1", "id-2")]
    assert store.relations("id-2") == [("id-1", "id-2")]
    assert client.names == ["ProjectIssues"]


def test_the_project_read_keeps_its_nested_pages_small() -> None:
    document = " ".join(queries.PROJECT_ISSUES.split())
    pages = [
        "issues(first: 50,",
        "labels(first: 10)",
        "relations(first: 10)",
        "inverseRelations(first: 10)",
        "attachments(first: 50,",
    ]
    assert [page in document for page in pages] == [True] * len(pages)
    assert document.count("(first: ") == len(pages)


def test_a_story_with_relations_past_one_page_keeps_them_all(records: LocalRecords) -> None:
    outward = page(blocks(*(f"o{n}" for n in range(50))), "r1")
    inward = page(blocked_by(*(f"i{n}" for n in range(50))), "v1")
    client = FakeClient(
        ProjectIssues={"project": {"issues": page([related(1, outward, inward)])}},
        IssueRelationsPage={"issue": {"relations": page(blocks("o50"))}},
        IssueInverseRelationsPage={"issue": {"inverseRelations": page(blocked_by("i50"))}},
    )
    store = LinearStore(client, records)
    store.project_issues("proj-1")
    found = store.relations("id-1")
    assert len(found) == 102
    assert {("id-1", "o50"), ("i50", "id-1")} <= set(found)
    assert client.calls[1:] == [
        ("IssueRelationsPage", {"id": "id-1", "after": "r1"}),
        ("IssueInverseRelationsPage", {"id": "id-1", "after": "v1"}),
    ]


def test_relations_after_relate_show_the_new_edge(records: LocalRecords) -> None:
    nodes = [{**related(n, page([]), page([])), "id": id} for n, id in ((1, UUID), (2, OTHER))]
    client = FakeClient(
        ProjectIssues={"project": {"issues": page(nodes)}},
        IssueRelationCreate={"issueRelationCreate": {"success": True}},
    )
    store = LinearStore(client, records)
    store.project_issues("proj-1")
    store.relate(UUID, OTHER)
    assert store.relations(UUID) == [(UUID, OTHER)]
    assert store.relations(OTHER) == [(UUID, OTHER)]
    assert client.names == ["ProjectIssues", "IssueRelationCreate"]


def test_relations_of_a_created_issue_send_nothing(records: LocalRecords) -> None:
    client = FakeClient(IssueCreate={"issueCreate": {"success": True, "issue": {"id": UUID}}})
    store = LinearStore(client, records, {"ACME": TEAM_ID})
    store.create_issue(UUID, "ACME", "One", "", None, [])
    assert store.relations(UUID) == []
    assert client.names == ["IssueCreate"]


def test_relations_of_an_issue_outside_every_read_project_ask_linear(records: LocalRecords) -> None:
    client = FakeClient(
        ProjectIssues={"project": {"issues": page([related(1, page([]), page([]))])}},
        IssueRelations={"issue": {"id": "m", **NO_RELATIONS}},
    )
    store = LinearStore(client, records)
    store.project_issues("proj-1")
    assert store.relations("m") == []
    assert client.names == ["ProjectIssues", "IssueRelations"]


def test_issues_reads_many_in_one_request_in_the_order_asked(records: LocalRecords) -> None:
    nodes = [
        {**ISSUE_NODE, "id": id, "state": DONE_STATE, "completedAt": "2026-11-20T09:30:00.000Z"} for id in ("b", "a")
    ]
    client = FakeClient(Issues={"issues": page(nodes)})
    found = LinearStore(client, records).issues(["a", "missing", "b"])
    assert [(i["id"], i["state"], i["completed_at"], i["labels"]) for i in found] == [
        ("a", "Done", "2026-11-20T09:30:00.000Z", ["deckhand"]),
        ("b", "Done", "2026-11-20T09:30:00.000Z", ["deckhand"]),
    ]
    assert client.calls == [("Issues", {"ids": ["a", "missing", "b"]})]


def test_issues_of_no_ids_sends_nothing(records: LocalRecords) -> None:
    client = FakeClient()
    assert LinearStore(client, records).issues([]) == []
    assert client.calls == []


def test_issues_ask_for_archived_issues_too(records: LocalRecords) -> None:
    client = FakeClient(Issues={"issues": page([])})
    LinearStore(client, records).issues(["a"])
    assert "includeArchived: true" in client.documents[0]


def test_more_than_fifty_ids_send_two_requests(records: LocalRecords) -> None:
    ids = [f"i{n}" for n in range(51)]
    nodes = [{**ISSUE_NODE, "id": id, "state": DONE_STATE, "completedAt": None} for id in ids]
    client = FakeClient(Issues=[{"issues": page(nodes[:50])}, {"issues": page(nodes[50:])}])
    found = LinearStore(client, records).issues(ids)
    assert [i["id"] for i in found] == ids
    assert client.calls == [("Issues", {"ids": ids[:50]}), ("Issues", {"ids": ids[50:]})]


STALE = "stale-team-id"
TEAM_GONE = LinearError("INPUT_ERROR", "Entity not found: Team")
NO_PROJECTS = {"team": {"projects": page([]), "settings": page([])}}


def test_a_stale_configured_team_id_is_looked_up_once_and_kept(records: LocalRecords) -> None:
    client = FakeClient(
        TeamProjects=[TEAM_GONE, NO_PROJECTS, NO_PROJECTS],
        TeamId={"teams": {"nodes": [{"id": TEAM_ID}]}},
    )
    teams = {"ACME": STALE}
    store = LinearStore(client, records, teams)
    assert store.team_projects("ACME") == []
    assert store.team_projects("ACME") == []
    assert [(name, variables.get("id", variables.get("key"))) for name, variables in client.calls] == [
        ("TeamProjects", STALE),
        ("TeamId", "ACME"),
        ("TeamProjects", TEAM_ID),
        ("TeamProjects", TEAM_ID),
    ]
    assert teams == {"ACME": TEAM_ID}


def test_a_stale_team_id_for_labels_is_looked_up_too(records: LocalRecords) -> None:
    client = FakeClient(
        TeamLabels=[TEAM_GONE, {"team": {"labels": page([])}}],
        TeamId={"teams": {"nodes": [{"id": TEAM_ID}]}},
    )
    assert LinearStore(client, records, {"ACME": STALE}).repository_labels("ACME") == []
    assert client.names == ["TeamLabels", "TeamId", "TeamLabels"]


def test_a_stale_team_id_whose_key_is_gone_says_to_run_setup(records: LocalRecords) -> None:
    client = FakeClient(TeamProjects=TEAM_GONE, TeamId={"teams": {"nodes": []}})
    with pytest.raises(Refusal, match="no Linear team has the key ACME; run setup"):
        LinearStore(client, records, {"ACME": STALE}).team_projects("ACME")


def test_a_looked_up_team_id_that_is_missing_raises(records: LocalRecords) -> None:
    client = FakeClient(TeamProjects=TEAM_GONE, TeamId={"teams": {"nodes": [{"id": TEAM_ID}]}})
    with pytest.raises(LinearError, match="Entity not found: Team"):
        LinearStore(client, records).team_projects("ACME")
    assert client.names == ["TeamId", "TeamProjects"]


def test_linear_attach_resolves_an_identifier_to_its_uuid(records: LocalRecords) -> None:
    client = FakeClient(Issue={"issue": ISSUE_NODE}, AttachmentCreate=CREATED)
    LinearStore(client, records).attach("ACME-5", "https://linear.app/acme/document/contract-1", "T", "S", {})
    assert client.calls[-1][1]["input"]["issueId"] == UUID


def test_delete_project_sends_the_mutation(records: LocalRecords) -> None:
    client = FakeClient(ProjectDelete={"projectDelete": {"success": True}})
    LinearStore(client, records).delete_project("proj-1")
    assert client.calls == [("ProjectDelete", {"id": "proj-1"})]


@pytest.mark.parametrize("document", [queries.ISSUE_CREATE, queries.ISSUE_UPDATE])
def test_a_status_write_trips_the_fake_linear(document: str) -> None:
    fields = {"id": UUID, "teamId": team_id("ACME"), "title": "t", "description": "d", "stateId": "done"}
    with pytest.raises(AssertionError, match="deckhand writes no issue status"):
        store = FakeStore()
        store.create_issue(UUID, "ACME", "t", "d", None, [])
        FakeGraphQL(store).query(document, {"id": UUID, "input": fields})


def attachment_node(id: str, creator: str | None = "user-1") -> dict:
    return {
        "id": id,
        "url": f"https://linear.app/{id}",
        "creator": {"id": creator} if creator else None,
        "createdAt": "2026-12-01T10:00:00.000Z",
        "metadata": {"schema": 1},
    }


def attachment(id: str, creator: str | None = "user-1") -> dict:
    return {
        "id": id,
        "url": f"https://linear.app/{id}",
        "creator": creator,
        "created_at": "2026-12-01T10:00:00.000Z",
        "metadata": {"schema": 1},
    }


def test_project_issues_fetch_attachments_of_archived_issues_without_listing_them(records: LocalRecords) -> None:
    live = {**issue_node(1), "attachments": page([attachment_node("a0")])}
    gone = {
        **issue_node(2),
        "archivedAt": "2026-11-30T00:00:00.000Z",
        "attachments": page([attachment_node("a1"), attachment_node("a2")]),
    }
    client = FakeClient(ProjectIssues={"project": {"issues": page([live, gone])}})
    store = LinearStore(client, records)
    assert [i["id"] for i in store.project_issues("proj-1")] == ["id-1"]
    assert store.attachments_of("id-2") == [attachment("a1"), attachment("a2")]
    assert store.attachments_of("id-1") == [attachment("a0")]
    assert "includeArchived: true" in client.documents[0]


def test_archived_issues_come_from_the_same_read(records: LocalRecords) -> None:
    gone = {**issue_node(2), "archivedAt": "2026-11-30T00:00:00.000Z"}
    client = FakeClient(ProjectIssues={"project": {"issues": page([issue_node(1), gone])}})
    store = LinearStore(client, records)
    store.project_issues("proj-1")
    assert store.archived_issues("proj-1") == ["id-2"]
    assert store.archived_issues("other") == []
    assert client.names == ["ProjectIssues"]


def test_attachments_past_the_first_page_are_paged_not_refused(records: LocalRecords) -> None:
    first = {**page([attachment_node("a1")], "c1")}
    node = {**issue_node(5), "attachments": first}
    client = FakeClient(
        ProjectIssues={"project": {"issues": page([node])}},
        IssueAttachments={"issue": {"attachments": page([attachment_node("a2")])}},
    )
    store = LinearStore(client, records)
    store.project_issues("proj-1")
    assert store.attachments_of("id-5") == [attachment("a1"), attachment("a2")]
    assert client.calls[1] == ("IssueAttachments", {"id": "id-5", "after": "c1"})


def test_issues_read_keeps_their_attachments(records: LocalRecords) -> None:
    node = {**ISSUE_NODE, "state": DONE_STATE, "completedAt": None, "attachments": page([attachment_node("a1")])}
    client = FakeClient(Issues={"issues": page([node])})
    store = LinearStore(client, records)
    assert store.issues([UUID])[0]["archived"] is False
    assert store.attachments_of(UUID) == [attachment("a1")]


def test_attachments_of_an_unread_issue_is_empty(records: LocalRecords) -> None:
    assert LinearStore(FakeClient(), records).attachments_of(UUID) == []


def test_team_projects_reads_the_settings_issue_in_the_same_request(records: LocalRecords) -> None:
    settings = {"id": SETTINGS, "attachments": page([attachment_node("a1")])}
    client = FakeClient(
        TeamId={"teams": {"nodes": [{"id": TEAM_ID}]}},
        TeamProjects={"team": {"projects": page([PROJECT_NODE]), "settings": page([settings])}},
    )
    store = LinearStore(client, records)
    store.team_projects("ACME")
    assert client.names == ["TeamId", "TeamProjects"]
    assert client.calls[1][1]["settings"] == SETTINGS
    assert store.attachments_of(SETTINGS) == [attachment("a1")]


def test_a_missing_settings_issue_reads_as_no_attachments(records: LocalRecords) -> None:
    client = FakeClient(
        TeamId={"teams": {"nodes": [{"id": TEAM_ID}]}},
        TeamProjects={"team": {"projects": page([PROJECT_NODE]), "settings": page([])}},
    )
    store = LinearStore(client, records)
    store.team_projects("ACME")
    assert store.attachments_of(SETTINGS) == []


def test_attach_returns_the_created_attachment_with_its_creator(records: LocalRecords) -> None:
    client = FakeClient(AttachmentCreate=CREATED)
    made = LinearStore(client, records).attach(UUID, "https://linear.app/x", "T", "S", {"v": 1})
    assert made == {
        "id": "att-1",
        "url": "https://linear.app/x",
        "creator": "user-1",
        "created_at": "2026-12-01T10:00:00.000Z",
        "metadata": {"v": 1},
    }


def test_attach_sends_group_by_source(records: LocalRecords) -> None:
    client = FakeClient(AttachmentCreate=CREATED)
    LinearStore(client, records).attach(UUID, "https://linear.app/x", "T", "S", {})
    assert client.calls[0][1]["input"]["groupBySource"] is True


def test_delete_attachment_sends_the_mutation(records: LocalRecords) -> None:
    client = FakeClient(AttachmentDelete={"attachmentDelete": {"success": True}})
    LinearStore(client, records).delete_attachment("att-1")
    assert client.calls == [("AttachmentDelete", {"id": "att-1"})]


def test_assignee_reads_the_issue_each_call(records: LocalRecords) -> None:
    client = FakeClient(Issue=[{"issue": ISSUE_NODE}, {"issue": {**ISSUE_NODE, "assignee": None}}])
    store = LinearStore(client, records)
    assert store.assignee(UUID) == "user-1"
    assert store.assignee(UUID) is None
    assert client.names == ["Issue", "Issue"]


def test_assign_returns_the_response_assignee(records: LocalRecords) -> None:
    held = {"issueUpdate": {"success": True, "issue": {"assignee": {"id": "user-2"}}}}
    client = FakeClient(IssueUpdate=held)
    assert LinearStore(client, records).assign(UUID, "user-1") == "user-2"
    assert client.calls == [("IssueUpdate", {"id": UUID, "input": {"assigneeId": "user-1"}})]


def test_cancel_issue_sets_the_teams_canceled_state(records: LocalRecords) -> None:
    states = {
        "team": {
            "states": {
                "nodes": [
                    {"id": "s1", "name": "Done", "type": "completed"},
                    {"id": "s2", "name": "Canceled", "type": "canceled"},
                ],
                "pageInfo": DONE,
            }
        }
    }
    client = FakeClient(
        Issue={"issue": ISSUE_NODE},
        TeamId={"teams": {"nodes": [{"id": TEAM_ID}]}},
        TeamStates=states,
        IssueUpdate={"issueUpdate": {"success": True, "issue": {"assignee": None}}},
    )
    store = LinearStore(client, records)
    store.cancel_issue(UUID)
    store.cancel_issue(UUID)
    assert client.names.count("TeamStates") == 1
    assert client.calls[-1] == ("IssueUpdate", {"id": UUID, "input": {"stateId": "s2"}})
    assert ("TeamStates", {"id": TEAM_ID}) in client.calls


def test_cancel_issue_without_a_canceled_state_is_refused(records: LocalRecords) -> None:
    states = {"team": {"states": {"nodes": [{"id": "s1", "name": "Done", "type": "completed"}], "pageInfo": DONE}}}
    client = FakeClient(Issue={"issue": ISSUE_NODE}, TeamId={"teams": {"nodes": [{"id": TEAM_ID}]}}, TeamStates=states)
    with pytest.raises(Refusal, match="canceled"):
        LinearStore(client, records).cancel_issue(UUID)
    assert "IssueUpdate" not in client.names


def test_set_project_lead_sends_lead_id(records: LocalRecords) -> None:
    client = FakeClient(ProjectUpdate={"projectUpdate": {"success": True}})
    LinearStore(client, records).set_project_lead("proj-1", "user-1")
    assert client.calls == [("ProjectUpdate", {"id": "proj-1", "input": {"leadId": "user-1"}})]


def _statuses(*nodes: tuple[str, str, float]) -> dict:
    found = [{"id": id, "type": kind, "position": at} for id, kind, at in nodes]
    return {"projectStatuses": {"nodes": found, "pageInfo": DONE}}


def test_set_project_status_resolves_the_first_status_of_its_type_once(records: LocalRecords) -> None:
    statuses = _statuses(("late", "started", 2.0), ("first", "started", 1.0), ("plan", "planned", 0.0))
    client = FakeClient(ProjectStatuses=statuses, ProjectUpdate={"projectUpdate": {"success": True}})
    store = LinearStore(client, records)
    store.set_project_status("proj-1", "started")
    store.set_project_status("proj-2", "planned")
    assert client.calls == [
        ("ProjectStatuses", {}),
        ("ProjectUpdate", {"id": "proj-1", "input": {"statusId": "first"}}),
        ("ProjectUpdate", {"id": "proj-2", "input": {"statusId": "plan"}}),
    ]


def test_set_project_status_without_a_status_of_its_type_refuses_before_any_write(records: LocalRecords) -> None:
    client = FakeClient(ProjectStatuses=_statuses(("plan", "planned", 0.0)))
    with pytest.raises(Refusal, match="no completed project status"):
        LinearStore(client, records).set_project_status("proj-1", "completed")
    assert client.names == ["ProjectStatuses"]


def test_set_project_priority_sends_priority(records: LocalRecords) -> None:
    client = FakeClient(ProjectUpdate={"projectUpdate": {"success": True}})
    LinearStore(client, records).set_project_priority("proj-1", 3)
    assert client.calls == [("ProjectUpdate", {"id": "proj-1", "input": {"priority": 3}})]


def test_the_fake_linear_round_trips_project_status_and_priority(records: LocalRecords) -> None:
    store = FakeStore()
    store.create_project("p1", "ACME", "Feature", "about")
    linear = LinearStore(FakeGraphQL(store), records, {"ACME": team_id("ACME")})
    linear.set_project_status("p1", "planned")
    linear.set_project_priority("p1", 1)
    found = linear.project("p1")
    assert (found["status"], found["priority"]) == ("planned", 1)


def test_the_fake_linear_serves_archived_issues_attachments_and_the_settings_issue(records: LocalRecords) -> None:
    store = FakeStore()
    store.create_project("p1", "ACME", "Feature", "about")
    store.create_issue("i1", "ACME", "One", "", "p1", [])
    store.create_issue("i2", "ACME", "Two", "", "p1", [])
    store.create_issue(SETTINGS, "ACME", "Settings", "", None, [])
    made = store.attach("i2", "https://linear.app/x", "T", "S", {"schema": 1})
    store.attach(SETTINGS, "https://linear.app/s", "T", "S", {})
    store.archive_issue("i2")
    linear = LinearStore(FakeGraphQL(store), records)
    assert [i["id"] for i in linear.project_issues("p1")] == ["i1"]
    assert linear.archived_issues("p1") == ["i2"]
    assert linear.attachments_of("i2") == [made]
    linear.team_projects("ACME")
    assert [a["url"] for a in linear.attachments_of(SETTINGS)] == ["https://linear.app/s"]


def shared_item() -> Record:
    return Record("decision-item", "s1:q1", "v1", "person:sess", {"answer": "Yes"})


def test_an_app_store_writes_a_shared_record_as_the_person(tmp_path: Path) -> None:
    fake = FakeStore(viewer="user-a")
    fake.create_issue("s1", "ACME", "One", "", None, [])
    path = tmp_path / "deckhand.db"
    person_client, app_client = FakeGraphQL(fake), FakeGraphQL(fake)
    person = LinearStore(person_client, LocalRecords(path))
    app = LinearStore(app_client, LocalRecords(path), role="app", person=lambda: person)
    app.put_record("s1", shared_item())
    assert app_client.calls == []
    assert person_client.names == ["Issue", "Viewer", "AttachmentCreate"]
    assert app.records("s1") == [shared_item()] and LocalRecords(path).records("s1") == []
    assert app.flush(lambda _: None) == []


def test_an_app_store_with_no_person_refuses_a_shared_record(tmp_path: Path) -> None:
    client = FakeClient()
    store = LinearStore(client, LocalRecords(tmp_path / "deckhand.db"), role="app")
    with pytest.raises(Refusal, match="no person store is open"):
        store.put_record(UUID, shared_item())
    assert client.calls == [] and store.records(UUID) == []


BODY = "# Report\n\nSee [the plan] and _this_.\n"


def test_a_document_linear_rewrote_is_sent_again_only_after_an_edit(records: LocalRecords) -> None:
    fake = FakeStore()
    fake.create_project("p1", "ACME", "Alpha", "", [])
    client = Rewriting(fake)
    store = LinearStore(client, records)
    for _ in range(3):
        id = ensure_document(store, "p1", "report", "p1", "Report", BODY, project=True)
    assert [n for n in client.names if n.startswith("Document")] == [
        "Document",
        "DocumentCreate",
        "Document",
        "Document",
    ]
    fake.put_document(id, "p1", "Report", "# Edited")
    ensure_document(store, "p1", "report", "p1", "Report", BODY, project=True)
    assert fake.document(id)["body"] == "# Report\n\nSee \\[the plan] and *this*."
