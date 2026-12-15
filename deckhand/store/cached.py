from __future__ import annotations

import copy
from collections.abc import Callable, Iterable
from typing import Any

from deckhand.records import Record
from deckhand.ref import Ref
from deckhand.store import Store
from deckhand.store.nodes import STATE_KEYS
from deckhand.store.shared import Shared

READS = frozenset(
    {
        "issue",
        "issue_by_ref",
        "issues",
        "repository_labels",
        "document",
        "relations",
        "project",
        "team_projects",
        "feature_projects",
        "project_issues",
        "project_documents",
        "viewer",
    }
)
WRITES = frozenset(
    {
        "create_issue",
        "set_labels",
        "set_issue_text",
        "set_issue_project",
        "put_document",
        "relate",
        "create_project",
        "set_project_labels",
        "set_project_dates",
        "set_project_status",
        "set_project_priority",
        "delete_project",
        "assign",
        "attach",
        "delete_attachment",
        "set_project_lead",
        "cancel_issue",
        "lead_missing",
    }
)


PASSES = frozenset(
    {"assignee", "attachments_of", "archived_issues", "waiting", "project_records", "project_queued", "queued_records"}
)


class CachedStore(Store):
    def __init__(self, inner: Store) -> None:
        self._inner = inner
        self._memo: dict[tuple, Any] = {}

    def _read(self, method: str, *args: Any, **kwargs: Any) -> Any:
        key = (method, args, tuple(sorted(kwargs.items())))
        if key not in self._memo:
            self._memo[key] = getattr(self._inner, method)(*args, **kwargs)
        return copy.deepcopy(self._memo[key])

    def forget(self) -> None:
        self._memo.clear()

    def _write(self, method: str, *args: Any, **kwargs: Any) -> Any:
        self.forget()
        return getattr(self._inner, method)(*args, **kwargs)

    def create_issue(
        self,
        id: str,
        team: str,
        title: str,
        description: str,
        project: str | None,
        labels: list[str],
    ) -> str:
        return self._write("create_issue", id, team, title, description, project, labels)

    def _issue(self, key: str, read: Callable[[], dict | None]) -> dict | None:
        if ("issue", key) not in self._memo:
            found = read()
            self._memo["issue", key] = found
            if found is not None:
                self._memo["issue", found["id"]] = self._memo["issue", found["identifier"]] = found
        return copy.deepcopy(self._memo["issue", key])

    def issue(self, id: str) -> dict | None:
        return self._issue(id, lambda: self._inner.issue(id))

    def issue_by_ref(self, ref: Ref) -> dict | None:
        return self._issue(str(ref), lambda: self._inner.issue_by_ref(ref))

    def issues(self, ids: list[str]) -> list[dict]:
        key = ("issues", tuple(ids))
        if key not in self._memo:
            self._memo[key] = self._inner.issues(list(ids))
            for found in self._memo[key]:
                held = {name: value for name, value in found.items() if name not in STATE_KEYS}
                self._memo["issue", found["id"]] = self._memo["issue", found["identifier"]] = held
        return copy.deepcopy(self._memo[key])

    def set_labels(self, issue: str, labels: list[str]) -> None:
        self._write("set_labels", issue, labels)

    def set_issue_text(self, issue: str, title: str, description: str) -> None:
        self._write("set_issue_text", issue, title, description)

    def set_issue_project(self, issue: str, project: str | None) -> None:
        self._write("set_issue_project", issue, project)

    def repository_labels(self, team: str) -> list[str]:
        return self._read("repository_labels", team)

    def put_document(self, id: str, parent: str, title: str, body: str, project: bool = False) -> None:
        self._write("put_document", id, parent, title, body, project)

    def document(self, id: str) -> dict | None:
        return self._read("document", id)

    def put_record(self, issue: str, record: Record) -> int:
        return self._inner.put_record(issue, record)

    def records(self, issue: str) -> list[Record]:
        return self._inner.records(issue)

    def recorded(self, kind: str) -> list[str]:
        return self._inner.recorded(kind)

    def project_records(self, project: str) -> list[Shared]:
        return self._inner.project_records(project)

    def project_queued(self, project: str) -> dict[tuple[str, str], int]:
        return self._inner.project_queued(project)

    def queued_records(self, issue: str) -> list[Record]:
        return self._inner.queued_records(issue)

    def flush(self, home: Callable[[str], str | None]) -> list[str]:
        return self._inner.flush(home)

    def waiting(self) -> int:
        return self._inner.waiting()

    def lead_missing(self, projects: Iterable[tuple[str, str]]) -> list[str]:
        return self._write("lead_missing", projects)

    def attach(self, issue: str, url: str, title: str, subtitle: str, metadata: dict[str, str | int]) -> dict:
        return self._write("attach", issue, url, title, subtitle, metadata)

    def relate(self, blocker: str, blocked: str) -> None:
        self._write("relate", blocker, blocked)

    def relations(self, issue: str) -> list[tuple[str, str]]:
        return self._read("relations", issue)

    def create_project(self, id: str, team: str, name: str, description: str, labels: list[str] | None = None) -> str:
        return self._write("create_project", id, team, name, description, labels)

    def set_project_labels(self, project: str, labels: list[str]) -> None:
        self._write("set_project_labels", project, labels)

    def project(self, id: str) -> dict | None:
        return self._read("project", id)

    def team_projects(self, team: str) -> list[dict]:
        return self._read("team_projects", team)

    def feature_projects(self, team: str, ids: tuple[str, ...]) -> list[dict]:
        return self._read("feature_projects", team, ids)

    def delete_project(self, id: str) -> None:
        self._write("delete_project", id)

    def set_project_dates(self, project: str, start: str | None, target: str | None) -> None:
        self._write("set_project_dates", project, start, target)

    def set_project_status(self, project: str, kind: str) -> None:
        self._write("set_project_status", project, kind)

    def set_project_priority(self, project: str, priority: int) -> None:
        self._write("set_project_priority", project, priority)

    def project_issues(self, project: str) -> list[dict]:
        return self._read("project_issues", project)

    def project_documents(self, project: str) -> list[dict]:
        return self._read("project_documents", project)

    def assign(self, issue: str, user: str) -> str | None:
        return self._write("assign", issue, user)

    def viewer(self) -> dict:
        return self._read("viewer")

    def attachments_of(self, issue: str) -> list[dict]:
        return self._inner.attachments_of(issue)

    def delete_attachment(self, id: str) -> None:
        self._write("delete_attachment", id)

    def assignee(self, issue: str) -> str | None:
        return self._inner.assignee(issue)

    def set_project_lead(self, project: str, user: str) -> None:
        self._write("set_project_lead", project, user)

    def cancel_issue(self, issue: str) -> None:
        self._write("cancel_issue", issue)

    def archived_issues(self, project: str) -> list[str]:
        return self._inner.archived_issues(project)
