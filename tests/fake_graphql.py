from __future__ import annotations

import re
from typing import Any

from deckhand.features import FEATURE_LABEL
from deckhand.linear.client import CONFLICT_PREFIX, DuplicateId, LinearError
from deckhand.linear.queries import TEAM_PROJECT_PAGE
from deckhand.linear.workspace import GROUP
from deckhand.ref import Ref
from deckhand.store.fake import FakeStore

DONE = {"hasNextPage": False, "endCursor": None}


def team_id(key: str) -> str:
    return f"team-{key}"


def _page(nodes: list[dict[str, Any]]) -> dict[str, Any]:
    return {"nodes": nodes, "pageInfo": DONE}


def _labels(names: list[str]) -> dict[str, Any]:
    return _page([{"id": name, "name": name} for name in names])


def _missing(entity: str) -> LinearError:
    return LinearError("INPUT_ERROR", f"Entity not found: {entity}")


def canceled_id(key: str) -> str:
    return f"canceled-{key}"


def status_id(kind: str) -> str:
    return f"status-{kind}"


PROJECT_STATUSES = ("backlog", "planned", "started", "completed", "canceled")


def _no_status(fields: dict[str, Any]) -> None:
    assert "stateId" not in fields, "deckhand writes no issue status"


class FakeGraphQL:
    def __init__(self, store: FakeStore, teams: tuple[str, ...] = ("ACME",)) -> None:
        self.store = store
        self.teams = teams
        self.calls: list[tuple[str, dict[str, Any]]] = []

    @property
    def names(self) -> list[str]:
        return [name for name, _ in self.calls]

    @property
    def queries(self) -> list[str]:
        return [name for name in self.names if name not in MUTATIONS]

    def query(self, document: str, variables: dict[str, Any]) -> dict[str, Any]:
        match = re.search(r"(?:query|mutation) (\w+)", document)
        assert match is not None, document
        name = match.group(1)
        self.calls.append((name, variables))
        return getattr(self, f"_{name}")(variables)

    def _issue(self, id: str) -> dict[str, Any]:
        try:
            found = self.store.issue_by_ref(Ref.parse(id))
        except ValueError:
            found = self.store.issue(id)
        if found is None:
            raise _missing("Issue")
        return found

    def _attachments(self, id: str) -> dict[str, Any]:
        return _page(
            [
                {
                    "id": a["id"],
                    "url": a["url"],
                    "creator": {"id": a["creator"]} if a["creator"] else None,
                    "createdAt": a["created_at"],
                    "metadata": a["metadata"],
                }
                for a in self.store.attachments_of(id)
            ]
        )

    def _issue_node(self, held: dict[str, Any]) -> dict[str, Any]:
        owner = held["assignee"]
        return {
            "url": held["url"],
            "archivedAt": "2026-01-01T00:00:00.000Z" if held["archived"] else None,
            "attachments": self._attachments(held["id"]),
            "id": held["id"],
            "identifier": held["identifier"],
            "number": held["number"],
            "branchName": held["branch_name"],
            "title": held["title"],
            "description": held["description"],
            "team": {"key": held["team"]},
            "project": {"id": held["project"]} if held["project"] else None,
            "assignee": {"id": owner, "name": held["assignee_name"]} if owner else None,
            "labels": _labels(held["labels"]),
        }

    def _relations(self, id: str) -> dict[str, Any]:
        pairs = self.store.relations(id)
        return {
            "relations": _page([{"type": "blocks", "relatedIssue": {"id": b}} for a, b in pairs if a == id]),
            "inverseRelations": _page([{"type": "blocks", "issue": {"id": a}} for a, b in pairs if b == id]),
        }

    def _project_node(self, project: dict[str, Any]) -> dict[str, Any]:
        stories = self.store.project_issues(project["id"])
        return {
            "id": project["id"],
            "name": project["name"],
            "description": project["description"],
            "url": project["url"],
            "lead": {"id": project["lead"], "name": project["lead_name"]} if project["lead"] else None,
            "startDate": project["start_date"],
            "targetDate": project["target_date"],
            "sortOrder": project["sort_order"],
            "priority": project["priority"],
            "status": {"type": project["status"]},
            "labels": _page([{"name": name} for name in project["labels"]]),
            "anyIssue": _page([{"id": s["id"]} for s in stories[:1]]),
            "unfinished": _page([] if project["finished"] else [{"id": s["id"]} for s in stories[:1]]),
        }

    def _key(self, id: str) -> str:
        key = next((key for key in self.teams if team_id(key) == id), None)
        if key is None:
            raise _missing("Team")
        return key

    def _TeamId(self, variables: dict[str, Any]) -> dict[str, Any]:
        key = variables["key"]
        return {"teams": {"nodes": [{"id": team_id(key)}] if key in self.teams else []}}

    def _LabelIds(self, variables: dict[str, Any]) -> dict[str, Any]:
        return {"issueLabels": {"nodes": [{"id": name, "name": name} for name in variables["names"]]}}

    def _ProjectLabelIds(self, variables: dict[str, Any]) -> dict[str, Any]:
        return {"projectLabels": {"nodes": [{"id": name, "name": name} for name in variables["names"]]}}

    def _Issue(self, variables: dict[str, Any]) -> dict[str, Any]:
        return {"issue": self._issue_node(self._issue(variables["id"]))}

    def _Issues(self, variables: dict[str, Any]) -> dict[str, Any]:
        nodes = []
        for id in variables["ids"]:
            found = self.store.issue(id)
            if found is None:
                continue
            siblings = self.store.project_issues(found["project"]) if found["project"] else []
            held = next(
                (i for i in siblings if i["id"] == id),
                {"state": "Backlog", "state_type": "backlog", "completed_at": None},
            )
            state = {"name": held["state"], "type": held["state_type"]}
            nodes.append(self._issue_node(found) | {"state": state, "completedAt": held["completed_at"]})
        return {"issues": _page(nodes)}

    def _TeamProjects(self, variables: dict[str, Any]) -> dict[str, Any]:
        found = self.store.team_projects(self._key(variables["id"]))
        held = self.store.issue(variables["settings"])
        settings = [{"id": held["id"], "attachments": self._attachments(held["id"])}] if held else []
        return {"team": {"projects": self._paged(found, variables["after"]), "settings": _page(settings)}}

    def _FeatureProjects(self, variables: dict[str, Any]) -> dict[str, Any]:
        held = [p for p in self.store.team_projects(self._key(variables["id"])) if p["start_date"]]
        found = [p for p in held if FEATURE_LABEL in p["labels"] and p["id"] in variables["ids"]]
        settings = self.store.issue(variables["settings"])
        kept = [{"id": settings["id"], "attachments": self._attachments(settings["id"])}] if settings else []
        return {"team": {"projects": self._paged(found, variables["after"]), "settings": _page(kept)}}

    def _paged(self, projects: list[dict[str, Any]], after: str | None) -> dict[str, Any]:
        start = int(after or 0)
        end = start + TEAM_PROJECT_PAGE
        more = end < len(projects)
        nodes = [self._project_node(p) for p in projects[start:end]]
        return {"nodes": nodes, "pageInfo": {"hasNextPage": more, "endCursor": str(end) if more else None}}

    def _ProjectStatuses(self, variables: dict[str, Any]) -> dict[str, Any]:
        nodes = [{"id": status_id(kind), "type": kind, "position": n} for n, kind in enumerate(PROJECT_STATUSES)]
        return {"projectStatuses": _page(nodes)}

    def _Project(self, variables: dict[str, Any]) -> dict[str, Any]:
        found = self.store.project(variables["id"])
        if found is None:
            raise _missing("Project")
        return {"project": self._project_node(found)}

    def _ProjectIssues(self, variables: dict[str, Any]) -> dict[str, Any]:
        if self.store.project(variables["id"]) is None:
            raise _missing("Project")
        held = self.store.project_issues(variables["id"]) + [
            self.store.issues([id])[0] for id in self.store.archived_issues(variables["id"])
        ]
        nodes = [
            self._issue_node(self.store.issue(i["id"]))
            | {"state": {"name": i["state"], "type": i["state_type"]}, "completedAt": i["completed_at"]}
            | self._relations(i["id"])
            for i in held
        ]
        return {"project": {"issues": _page(nodes)}}

    def _ProjectDocuments(self, variables: dict[str, Any]) -> dict[str, Any]:
        found = self.store.project_documents(variables["id"])
        nodes = [
            {"id": d["id"], "title": d["title"], "url": d["url"], "content": d["body"], "updatedAt": d["at"]}
            for d in found
        ]
        return {"project": {"documents": _page(nodes)}}

    def _Document(self, variables: dict[str, Any]) -> dict[str, Any]:
        found = self.store.document(variables["id"])
        if found is None:
            raise _missing("Document")
        parent = {"id": found["parent"]}
        on_issue = self.store.issue(found["parent"]) is not None
        node = {"id": found["id"], "title": found["title"], "content": found["body"]}
        return {"document": node | {"issue": parent if on_issue else None, "project": None if on_issue else parent}}

    def _Viewer(self, variables: dict[str, Any]) -> dict[str, Any]:
        return {"viewer": self.store.viewer()}

    def _IssueRelations(self, variables: dict[str, Any]) -> dict[str, Any]:
        held = self._issue(variables["id"])
        return {"issue": {"id": held["id"]} | self._relations(held["id"])}

    def _TeamLabels(self, variables: dict[str, Any]) -> dict[str, Any]:
        names = self.store.repository_labels(self._key(variables["id"]))
        nodes = [{"id": n, "name": n, "isGroup": False, "parent": {"name": GROUP}} for n in names]
        return {"team": {"labels": _page(nodes)}}

    def _IssueCreate(self, variables: dict[str, Any]) -> dict[str, Any]:
        fields = variables["input"]
        _no_status(fields)
        self.store.create_issue(
            fields["id"],
            self._key(fields["teamId"]),
            fields["title"],
            fields["description"],
            fields.get("projectId"),
            fields.get("labelIds", []),
        )
        return {"issueCreate": {"success": True, "issue": {"id": fields["id"]}}}

    def _IssueUpdate(self, variables: dict[str, Any]) -> dict[str, Any]:
        id, fields = variables["id"], variables["input"]
        if "stateId" in fields:
            assert fields["stateId"] == canceled_id(self._issue(id)["team"]), (
                "deckhand writes no issue status but a cancel"
            )
            self.store.cancel_issue(id)
        if "labelIds" in fields:
            self.store.set_labels(id, fields["labelIds"])
        if "title" in fields:
            self.store.set_issue_text(id, fields["title"], fields["description"])
        if "assigneeId" in fields:
            self.store.assign(id, fields["assigneeId"])
        if "projectId" in fields:
            self.store.set_issue_project(id, fields["projectId"])
        owner = self._issue(id)["assignee"]
        return {"issueUpdate": {"success": True, "issue": {"assignee": {"id": owner} if owner else None}}}

    def _TeamStates(self, variables: dict[str, Any]) -> dict[str, Any]:
        key = self._key(variables["id"])
        states = [{"id": f"done-{key}", "name": "Done", "type": "completed"}]
        states.append({"id": canceled_id(key), "name": "Canceled", "type": "canceled"})
        return {"team": {"states": {"nodes": states, "pageInfo": DONE}}}

    def _DocumentCreate(self, variables: dict[str, Any]) -> dict[str, Any]:
        fields = variables["input"]
        if self.store.document(fields["id"]) is not None:
            raise DuplicateId("INPUT_ERROR", f"{CONFLICT_PREFIX} Document")
        parent = fields.get("issueId") or fields["projectId"]
        self.store.put_document(fields["id"], parent, fields["title"], fields["content"])
        return {"documentCreate": {"success": True, "document": {"id": fields["id"]}}}

    def _DocumentUpdate(self, variables: dict[str, Any]) -> dict[str, Any]:
        held = self.store.document(variables["id"])
        assert held is not None
        fields = variables["input"]
        self.store.put_document(variables["id"], held["parent"], fields["title"], fields["content"])
        return {"documentUpdate": {"success": True}}

    def _IssueRelationCreate(self, variables: dict[str, Any]) -> dict[str, Any]:
        fields = variables["input"]
        self.store.relate(fields["issueId"], fields["relatedIssueId"])
        return {"issueRelationCreate": {"success": True}}

    def _ProjectCreate(self, variables: dict[str, Any]) -> dict[str, Any]:
        fields = variables["input"]
        key = self._key(fields["teamIds"][0])
        self.store.create_project(fields["id"], key, fields["name"], fields["description"], fields.get("labelIds"))
        return {"projectCreate": {"success": True, "project": {"id": fields["id"]}}}

    def _ProjectUpdate(self, variables: dict[str, Any]) -> dict[str, Any]:
        id, fields = variables["id"], variables["input"]
        _no_status(fields)
        if "labelIds" in fields:
            self.store.set_project_labels(id, fields["labelIds"])
        if "leadId" in fields:
            self.store.set_project_lead(id, fields["leadId"])
        if "startDate" in fields:
            self.store.set_project_dates(id, fields["startDate"], fields["targetDate"])
        if "statusId" in fields:
            self.store.set_project_status(id, fields["statusId"].removeprefix("status-"))
        if "priority" in fields:
            self.store.set_project_priority(id, fields["priority"])
        return {"projectUpdate": {"success": True}}

    def _AttachmentCreate(self, variables: dict[str, Any]) -> dict[str, Any]:
        fields = variables["input"]
        made = self.store.attach(
            fields["issueId"], fields["url"], fields["title"], fields["subtitle"], fields["metadata"]
        )
        node = {"id": made["id"], "url": made["url"], "createdAt": made["created_at"], "metadata": made["metadata"]}
        creator = {"id": made["creator"]} if made["creator"] else None
        return {"attachmentCreate": {"success": True, "attachment": node | {"creator": creator}}}

    def _AttachmentDelete(self, variables: dict[str, Any]) -> dict[str, Any]:
        self.store.delete_attachment(variables["id"])
        return {"attachmentDelete": {"success": True}}


class Rewriting(FakeGraphQL):
    def _DocumentCreate(self, variables: dict[str, Any]) -> dict[str, Any]:
        return super()._DocumentCreate(_rewritten(variables))

    def _DocumentUpdate(self, variables: dict[str, Any]) -> dict[str, Any]:
        return super()._DocumentUpdate(_rewritten(variables))


# Linear rewrites markdown on the way in: it drops a trailing newline, escapes [ and turns _c_ into *c*.
def _rewritten(variables: dict[str, Any]) -> dict[str, Any]:
    fields = variables["input"]
    content = re.sub(r"_(\w+)_", r"*\1*", fields["content"].rstrip("\n").replace("[", "\\["))
    return variables | {"input": fields | {"content": content}}


MUTATIONS = frozenset(
    name.removeprefix("_") for name in vars(FakeGraphQL) if name.endswith(("Create", "Update", "Delete"))
)
