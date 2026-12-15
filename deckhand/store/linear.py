from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from deckhand.features import FEATURE_LABEL, FINISHED
from deckhand.linear import queries
from deckhand.linear.client import DuplicateId, LinearClient, LinearError
from deckhand.linear.workspace import GROUP
from deckhand.ops import create_id
from deckhand.records import Clock, Record
from deckhand.ref import Ref
from deckhand.step import Refusal
from deckhand.store import Store, nodes, require_flat, shared
from deckhand.store.attachments import Keep, Kept, parse
from deckhand.store.cache import SharedCache
from deckhand.store.canceled import CanceledStates
from deckhand.store.local import LocalRecords
from deckhand.store.snapshots import Snapshots
from deckhand.store.statuses import ProjectStatuses


class LinearStore(Store):
    def __init__(
        self,
        client: LinearClient,
        records: LocalRecords,
        teams: dict[str, str] | None = None,
        role: str = "person",
        person: Callable[[], Store] | None = None,
        places: dict[str, tuple[str, str]] | None = None,
        clock: Callable[[], str] | None = None,
    ) -> None:
        self._client = client
        self._records = records
        self._cache = SharedCache(records.path)
        self._snapshots = Snapshots(self._cache, self, clock or Clock(), role, person, places)
        self._role = role
        self._kept = Kept(self._rest, self._cache.absorb)
        self._teams = teams if teams is not None else {}
        self._pairs: dict[str, set[tuple[str, str]]] = {}
        self._looked_up: set[str] = set()
        self._archived: dict[str, list[str]] = {}
        self._canceled = CanceledStates(client)
        self._statuses = ProjectStatuses(client)
        self._viewer: dict | None = None

    def _paged(self, query: str, variables: dict[str, Any], path: tuple[str, str], keep: Keep = None) -> list[dict]:
        entity, connection = path
        found = self._client.query(query, {**variables, "after": None})[entity]
        if keep:
            keep(found)
        return self._rest(found[connection], query, variables, path)

    def _rest(
        self, page: dict[str, Any], query: str, variables: dict[str, Any], path: tuple[str, str]
    ) -> list[dict[str, Any]]:
        entity, connection = path
        nodes = list(page["nodes"])
        while page["pageInfo"]["hasNextPage"]:
            after = page["pageInfo"]["endCursor"]
            page = self._client.query(query, {**variables, "after": after})[entity][connection]
            nodes += page["nodes"]
        return nodes

    def _labels(self, issue: str, first: dict[str, Any]) -> list[str]:
        nodes = self._rest(first, queries.ISSUE_LABELS, {"id": issue}, ("issue", "labels"))
        return [label["name"] for label in nodes]

    def _look_up_team(self, key: str, configured: bool) -> str:
        nodes = self._client.query(queries.TEAM_ID, {"key": key})["teams"]["nodes"]
        if not nodes:
            raise Refusal(f"no Linear team has the key {key}" + ("; run setup" if configured else ""))
        self._teams[key] = nodes[0]["id"]
        self._looked_up.add(key)
        return self._teams[key]

    def _team_id(self, key: str) -> str:
        return self._teams[key] if key in self._teams else self._look_up_team(key, configured=False)

    def _team_paged(
        self, key: str, query: str, variables: dict[str, Any], connection: str, keep: Keep = None
    ) -> list[dict]:
        path = ("team", connection)
        try:
            return self._paged(query, {**variables, "id": self._team_id(key)}, path, keep)
        except LinearError as error:
            if not nodes.missing(error) or key in self._looked_up:
                raise
        return self._paged(query, {**variables, "id": self._look_up_team(key, configured=True)}, path, keep)

    def _label_ids(self, team_id: str, names: list[str]) -> list[str]:
        if not names:
            return []
        found = self._client.query(queries.LABEL_IDS, {"names": names, "teamId": team_id})
        by_name = {node["name"]: node["id"] for node in found["issueLabels"]["nodes"]}
        for name in names:
            if name not in by_name:
                raise Refusal(f"the team has no label named {name}")
        return [by_name[name] for name in names]

    def _project_label_ids(self, names: list[str]) -> list[str]:
        found = self._client.query(queries.PROJECT_LABEL_IDS, {"names": names})
        by_name = {node["name"]: node["id"] for node in found["projectLabels"]["nodes"]}
        for name in names:
            if name not in by_name:
                raise Refusal(f"the workspace has no project label named {name}; run setup")
        return [by_name[name] for name in names]

    def _issue_node(self, id: str) -> dict[str, Any] | None:
        try:
            return self._client.query(queries.ISSUE, {"id": id})["issue"]
        except LinearError as error:
            if nodes.missing(error):
                return None
            raise

    def _uuid(self, issue: str) -> str:
        try:
            Ref.parse(issue)
        except ValueError:
            return issue
        node = self._issue_node(issue)
        if node is None:
            raise Refusal(f"no Linear issue {issue}")
        return node["id"]

    def create_issue(
        self,
        id: str,
        team: str,
        title: str,
        description: str,
        project: str | None,
        labels: list[str],
    ) -> str:
        team_id = self._team_id(team)
        fields: dict[str, Any] = {"id": id, "teamId": team_id, "title": title, "description": description}
        if project is not None:
            fields["projectId"] = project
        label_ids = self._label_ids(team_id, labels)
        if label_ids:
            fields["labelIds"] = label_ids
        self._client.query(queries.ISSUE_CREATE, {"input": fields})
        self._pairs[id] = set()
        return id

    def _issue(self, node: dict[str, Any], project: str | None) -> dict[str, Any]:
        self._snapshots.saw(node["id"], node["identifier"], node["url"])
        return nodes.issue(node, project, self._labels(node["id"], node["labels"]))

    def _state(self, node: dict[str, Any], project: str | None) -> dict[str, Any]:
        return self._issue(node, project) | nodes.state(node)

    def issue(self, id: str) -> dict | None:
        node = self._issue_node(id)
        if node is None:
            return None
        return self._issue(node, node["project"]["id"] if node["project"] else None)

    def issues(self, ids: list[str]) -> list[dict]:
        found: dict[str, dict] = {}
        for start in range(0, len(ids), queries.ISSUE_PAGE):
            chunk = ids[start : start + queries.ISSUE_PAGE]
            for node in self._client.query(queries.ISSUES, {"ids": chunk})["issues"]["nodes"]:
                self._kept.keep(node)
                found[node["id"]] = self._state(node, node["project"]["id"] if node["project"] else None)
        return [found[id] for id in ids if id in found]

    def issue_by_ref(self, ref: Ref) -> dict | None:
        return self.issue(str(ref))

    def set_labels(self, issue: str, labels: list[str]) -> None:
        if not labels:
            self._client.query(queries.ISSUE_UPDATE, {"id": self._uuid(issue), "input": {"labelIds": []}})
            return
        node = self._issue_node(issue)
        if node is None:
            raise Refusal(f"no Linear issue {issue}")
        label_ids = self._label_ids(self._team_id(node["team"]["key"]), labels)
        self._client.query(queries.ISSUE_UPDATE, {"id": node["id"], "input": {"labelIds": label_ids}})

    def set_issue_text(self, issue: str, title: str, description: str) -> None:
        fields = {"title": title, "description": description}
        self._client.query(queries.ISSUE_UPDATE, {"id": self._uuid(issue), "input": fields})

    def set_issue_project(self, issue: str, project: str | None) -> None:
        self._client.query(queries.ISSUE_UPDATE, {"id": self._uuid(issue), "input": {"projectId": project}})

    def repository_labels(self, team: str) -> list[str]:
        found = self._team_paged(team, queries.TEAM_LABELS, {}, "labels")
        return sorted(n["name"] for n in found if (n.get("parent") or {}).get("name") == GROUP)

    def put_document(self, id: str, parent: str, title: str, body: str, project: bool = False) -> None:
        created = {"id": id, "projectId" if project else "issueId": parent, "title": title, "content": body}
        try:
            self._client.query(queries.DOCUMENT_CREATE, {"input": created})
        except DuplicateId as error:
            if error.entity != "Document":
                raise
            update = {"title": title, "content": body}
            self._client.query(queries.DOCUMENT_UPDATE, {"id": id, "input": update})

    def document(self, id: str) -> dict | None:
        try:
            node = self._client.query(queries.DOCUMENT, {"id": id})["document"]
        except LinearError as error:
            if nodes.missing(error):
                return None
            raise
        parent = node["issue"] or node["project"]
        return {
            "id": node["id"],
            "parent": parent["id"] if parent else None,
            "title": node["title"],
            "body": node["content"],
        }

    def put_record(self, issue: str, record: Record) -> int:
        if shared.is_shared(record.kind):
            return self._snapshots.put(issue, record)
        return self._records.put_record(issue, record)

    def records(self, issue: str) -> list[Record]:
        return shared.merged(self._cache.held(issue), self._records.records(issue))

    def recorded(self, kind: str) -> list[str]:
        return sorted(set(self._records.recorded(kind)) | set(self._cache.recorded(kind)))

    def project_records(self, project: str) -> list[shared.Shared]:
        return self._cache.project_records(project)

    def project_queued(self, project: str) -> dict[tuple[str, str], int]:
        return self._cache.project_queued(project)

    def queued_records(self, issue: str) -> list[Record]:
        return self._cache.outbox(issue)

    def flush(self, home: Callable[[str], str | None]) -> list[str]:
        return self._snapshots.flush(home)

    def waiting(self) -> int:
        return self._cache.waiting()

    def lead_missing(self, projects: Iterable[tuple[str, str]]) -> list[str]:
        return self._snapshots.lead_missing(projects)

    def attach(self, issue: str, url: str, title: str, subtitle: str, metadata: dict[str, str | int]) -> dict:
        require_flat(metadata)
        attachment = {
            "issueId": self._uuid(issue),
            "url": url,
            "title": title,
            "subtitle": subtitle,
            "metadata": metadata,
            "groupBySource": True,
        }
        made = self._client.query(queries.ATTACHMENT_CREATE, {"input": attachment})
        return parse(made["attachmentCreate"]["attachment"])

    def attachments_of(self, issue: str) -> list[dict]:
        return self._kept.of(issue)

    def delete_attachment(self, id: str) -> None:
        self._client.query(queries.ATTACHMENT_DELETE, {"id": id})

    def relate(self, blocker: str, blocked: str) -> None:
        pair = (self._uuid(blocker), self._uuid(blocked))
        relation = {"issueId": pair[0], "relatedIssueId": pair[1], "type": "blocks"}
        self._client.query(queries.RELATION_CREATE, {"input": relation})
        for end in pair:
            if end in self._pairs:
                self._pairs[end].add(pair)

    def _held_pairs(self, node: dict[str, Any], variables: dict[str, Any]) -> list[tuple[str, str]]:
        outward = self._rest(node["relations"], queries.ISSUE_RELATIONS_PAGE, variables, ("issue", "relations"))
        inward = self._rest(
            node["inverseRelations"], queries.ISSUE_INVERSE_RELATIONS_PAGE, variables, ("issue", "inverseRelations")
        )
        pairs = [(node["id"], r["relatedIssue"]["id"]) for r in outward if r["type"] == "blocks"]
        return pairs + [(r["issue"]["id"], node["id"]) for r in inward if r["type"] == "blocks"]

    def relations(self, issue: str) -> list[tuple[str, str]]:
        if issue in self._pairs:
            return sorted(self._pairs[issue])
        try:
            node = self._client.query(queries.ISSUE_RELATIONS, {"id": issue})["issue"]
        except LinearError as error:
            if nodes.missing(error):
                return []
            raise
        return sorted(self._held_pairs(node, {"id": issue}))

    def create_project(self, id: str, team: str, name: str, description: str, labels: list[str] | None = None) -> str:
        fields = {
            "id": id,
            "name": name,
            "description": description,
            "teamIds": [self._team_id(team)],
        }
        if labels:
            fields["labelIds"] = self._project_label_ids(labels)
        self._client.query(queries.PROJECT_CREATE, {"input": fields})
        return id

    def set_project_labels(self, project: str, labels: list[str]) -> None:
        self._update_project(project, {"labelIds": self._project_label_ids(labels) if labels else []})

    def project(self, id: str) -> dict | None:
        try:
            node = self._client.query(queries.PROJECT, {"id": id, "finished": list(FINISHED)})["project"]
        except LinearError as error:
            if nodes.missing(error):
                return None
            raise
        return nodes.project(node)

    def team_projects(self, team: str) -> list[dict]:
        variables = {"finished": list(FINISHED), "settings": create_id(team, "settings")}
        found = self._team_paged(team, queries.TEAM_PROJECTS, variables, "projects", self._kept.keep_settings)
        return [nodes.project(n) for n in found]

    def feature_projects(self, team: str, ids: tuple[str, ...]) -> list[dict]:
        variables = {"finished": list(FINISHED), "settings": create_id(team, "settings")}
        variables |= {"label": FEATURE_LABEL, "ids": list(ids)}
        found = self._team_paged(team, queries.FEATURE_PROJECTS, variables, "projects", self._kept.keep_settings)
        return [nodes.project(n) for n in found]

    def set_project_dates(self, project: str, start: str | None, target: str | None) -> None:
        self._update_project(project, {"startDate": start, "targetDate": target})

    def set_project_status(self, project: str, kind: str) -> None:
        self._update_project(project, {"statusId": self._statuses.of(kind)})

    def set_project_priority(self, project: str, priority: int) -> None:
        self._update_project(project, {"priority": priority})

    def _update_project(self, project: str, fields: dict[str, Any]) -> None:
        self._client.query(queries.PROJECT_UPDATE, {"id": project, "input": fields})

    def delete_project(self, id: str) -> None:
        self._client.query(queries.PROJECT_DELETE, {"id": id})

    def project_issues(self, project: str) -> list[dict]:
        try:
            held = self._paged(queries.PROJECT_ISSUES, {"id": project}, ("project", "issues"))
        except LinearError as error:
            if nodes.missing(error):
                return []
            raise
        for node in held:
            self._pairs[node["id"]] = set(self._held_pairs(node, {"id": node["id"]}))
            self._kept.keep(node)
        self._archived[project] = [n["id"] for n in held if n["archivedAt"]]
        return [self._state(node, project) for node in held if not node["archivedAt"]]

    def archived_issues(self, project: str) -> list[str]:
        return list(self._archived.get(project, []))

    def project_documents(self, project: str) -> list[dict]:
        try:
            held = self._paged(queries.PROJECT_DOCUMENTS, {"id": project}, ("project", "documents"))
        except LinearError as error:
            if nodes.missing(error):
                return []
            raise
        return [
            {"id": n["id"], "title": n["title"], "url": n["url"], "at": n["updatedAt"], "body": n["content"]}
            for n in held
        ]

    def assign(self, issue: str, user: str) -> str | None:
        update = {"id": self._uuid(issue), "input": {"assigneeId": user}}
        owner = self._client.query(queries.ISSUE_UPDATE, update)["issueUpdate"]["issue"]["assignee"]
        return owner["id"] if owner else None

    def assignee(self, issue: str) -> str | None:
        node = self._issue_node(issue)
        return nodes.assignee(node)["assignee"] if node else None

    def set_project_lead(self, project: str, user: str) -> None:
        self._update_project(project, {"leadId": user})

    def cancel_issue(self, issue: str) -> None:
        node = self._issue_node(issue)
        if node is None:
            raise Refusal(f"no Linear issue {issue}")
        state = self._canceled.of(self._team_id(node["team"]["key"]))
        self._client.query(queries.ISSUE_UPDATE, {"id": node["id"], "input": {"stateId": state}})

    def viewer(self) -> dict:
        if self._viewer is None:
            node = self._client.query(queries.VIEWER, {})["viewer"]
            self._viewer = {"id": node["id"], "name": node["name"]}
        if self._role == "person":
            self._cache.know(self._viewer["id"])
        return dict(self._viewer)
