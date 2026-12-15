from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable, Iterable
from dataclasses import replace
from pathlib import Path
from typing import Any

from deckhand.features import FEATURE_LABEL, FINISHED
from deckhand.linear.client import CONFLICT_PREFIX, DuplicateId, LinearError
from deckhand.linear.workspace import STATES
from deckhand.ops import create_id
from deckhand.records import Clock, Record
from deckhand.ref import Ref
from deckhand.store import Store, require_flat
from deckhand.store.local import require_id
from deckhand.store.nodes import NOT_FOUND, STATE_KEYS
from deckhand.store.shared import Shared, is_shared, project_of


def _branch_name(team: str, number: int, title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    return f"{team.lower()}-{number}-{slug}"


DOCUMENT_URL = "https://linear.invalid/document/"
PROJECT_URL = "https://linear.invalid/project/"
ISSUE_URL = "https://linear.invalid/issue/"


class WriteFailed(Exception):
    pass


class FakeStore(Store):
    def __init__(self, now: Callable[[], str] | None = None, viewer: str = "viewer-1") -> None:
        self._now = now or Clock()
        self._viewer = viewer
        self._name = viewer
        self._issues: dict[str, dict[str, Any]] = {}
        self._projects: dict[str, dict[str, Any]] = {}
        self._documents: dict[str, dict[str, Any]] = {}
        self._records: dict[str, list[Record]] = {}
        self._shared: dict[str, list[Record]] = {}
        self._writers: dict[tuple[str, str, str], str] = {}
        self._attachments: dict[str, dict[str, dict[str, Any]]] = {}
        self._relations: list[list[str]] = []
        self._numbers: dict[str, int] = {}
        self._repositories: dict[str, list[str]] = {}
        self.writes: list[tuple] = []
        self.queued = 0
        self._fail_at: int | None = None

    def operator(self, viewer: str, name: str) -> FakeStore:
        other = FakeStore(self._now, viewer)
        other._name = name
        shared = ("_issues", "_projects", "_documents", "_shared", "_writers", "_attachments", "_relations", "_numbers")
        for held in (*shared, "_repositories"):
            setattr(other, held, getattr(self, held))
        return other

    @classmethod
    def from_snapshot(cls, path: Path) -> FakeStore:
        data = json.loads(path.read_text())
        for key in ("issues", "projects", "documents", "records", "attachments", "relations", "numbers"):
            if key not in data:
                raise ValueError(f"snapshot lacks {key}")
        store = cls()
        store._issues = data["issues"]
        store._projects = data["projects"]
        store._documents = data["documents"]
        for issue, found in data["records"].items():
            for held in found:
                record = replace(Record.from_json(held["record"]), at=held["at"], seq=held.get("seq", 0))
                kept = store._shared if is_shared(record.kind) else store._records
                kept.setdefault(issue, []).append(record)
        store._attachments = data["attachments"]
        store._relations = data["relations"]
        store._numbers = data["numbers"]
        return store

    def snapshot(self) -> dict[str, Any]:
        return copy.deepcopy(
            {
                "issues": self._issues,
                "projects": self._projects,
                "documents": self._documents,
                "records": {
                    issue: [{"record": r.to_json(), "at": r.at, "seq": r.seq} for r in self.records(issue)]
                    for issue in sorted(set(self._records) | set(self._shared))
                },
                "attachments": self._attachments,
                "relations": sorted(self._relations),
                "numbers": self._numbers,
            }
        )

    def fail_after_write(self, n: int) -> None:
        self._fail_at = n

    def _wrote(self, method: str, *key: Any) -> None:
        self.writes.append((method, *key))
        if self._fail_at == len(self.writes):
            raise WriteFailed(f"write {len(self.writes)} failed after landing: {method}")

    def create_issue(
        self,
        id: str,
        team: str,
        title: str,
        description: str,
        project: str | None,
        labels: list[str],
    ) -> str:
        if id in self._issues:
            raise DuplicateId("INPUT_ERROR", f"{CONFLICT_PREFIX} Issue")
        number = self._numbers.get(team, 0) + 1
        self._numbers[team] = number
        self._issues[id] = {
            "id": id,
            "team": team,
            "number": number,
            "identifier": str(Ref(team, number)),
            "branch_name": _branch_name(team, number, title),
            "title": title,
            "description": description,
            "project": project,
            "labels": list(labels),
            "assignee": None,
            "assignee_name": None,
            "url": f"{ISSUE_URL}{team}-{number}",
            "archived": False,
            "state": "Backlog",
            "state_type": STATES["Backlog"],
            "completed_at": None,
        }
        self._wrote("create_issue", id)
        return id

    def issue(self, id: str) -> dict | None:
        found = self._issues.get(id)
        return self._public(found) if found else None

    def issue_by_ref(self, ref: Ref) -> dict | None:
        for found in self._issues.values():
            if found["team"] == ref.team and found["number"] == ref.number:
                return self._public(found)
        return None

    def issues(self, ids: list[str]) -> list[dict]:
        held = [self._issues[id] for id in ids if id in self._issues]
        return [self._public(i) | {key: i[key] for key in STATE_KEYS} for i in held]

    @staticmethod
    def _public(issue: dict[str, Any]) -> dict[str, Any]:
        return {key: copy.deepcopy(value) for key, value in issue.items() if key not in STATE_KEYS}

    # A fixture's state type follows its name unless the test names a custom state's type.
    def set_issue_state(self, issue: str, state: str, kind: str | None = None) -> None:
        self._issues[issue]["state"] = state
        self._issues[issue]["state_type"] = kind or STATES.get(state, "unstarted")
        self._issues[issue]["completed_at"] = self._now() if state == "Done" else None

    def set_labels(self, issue: str, labels: list[str]) -> None:
        self._issues[issue]["labels"] = list(labels)
        self._wrote("set_labels", issue, list(labels))

    def set_issue_text(self, issue: str, title: str, description: str) -> None:
        held = self._issues[issue]
        held["title"] = title
        held["branch_name"] = _branch_name(held["team"], held["number"], title)
        held["description"] = description
        self._wrote("set_issue_text", issue, title, description)

    def set_issue_project(self, issue: str, project: str | None) -> None:
        self._issues[issue]["project"] = project
        self._wrote("set_issue_project", issue, project)

    def add_repository_label(self, team: str, name: str) -> None:
        self._repositories.setdefault(team, []).append(name)

    def repository_labels(self, team: str) -> list[str]:
        return sorted(self._repositories.get(team, []))

    def put_document(self, id: str, parent: str, title: str, body: str, project: bool = False) -> None:
        held = self._documents.get(id)
        at = held["at"] if held else self._now()
        self._documents[id] = {"id": id, "parent": parent, "title": title, "body": body, "at": at}
        self._wrote("put_document", id)

    def document(self, id: str) -> dict | None:
        found = self._documents.get(id)
        return {key: value for key, value in found.items() if key != "at"} if found else None

    def project_documents(self, project: str) -> list[dict]:
        held = [d for d in self._documents.values() if d["parent"] == project]
        return [
            {"id": d["id"], "title": d["title"], "url": f"{DOCUMENT_URL}{d['id']}", "at": d["at"], "body": d["body"]}
            for d in sorted(held, key=lambda d: d["id"])
        ]

    def put_record(self, issue: str, record: Record) -> int:
        require_id(issue)
        shared = is_shared(record.kind)
        seq = 1 + max(
            (
                r.seq
                for kept in self._shared.values()
                for r in kept
                if (r.kind, r.subject) == (record.kind, record.subject)
            ),
            default=0,
        )
        held = (self._shared if shared else self._records).setdefault(issue, [])
        held[:] = [r for r in held if (r.kind, r.subject) != (record.kind, record.subject)]
        held.append(replace(record, at=self._now(), seq=seq if shared else 0))
        self._writers[issue, record.kind, record.subject] = self._viewer
        held.sort(key=lambda r: (r.kind, r.subject))
        self._wrote("put_record", issue, record.kind, record.subject)
        return seq if shared else 0

    def drop(self, issue: str, kind: str, subject: str) -> None:
        held = self._records.get(issue, [])
        held[:] = [r for r in held if (r.kind, r.subject) != (kind, subject)]

    def records(self, issue: str) -> list[Record]:
        require_id(issue)
        return sorted([*self._records.get(issue, []), *self._shared.get(issue, [])], key=lambda r: (r.kind, r.subject))

    def recorded(self, kind: str) -> list[str]:
        held = (self._shared if is_shared(kind) else self._records).items()
        return sorted(issue for issue, found in held if any(r.kind == kind for r in found))

    def project_records(self, project: str) -> list[Shared]:
        return [
            Shared("", issue, record, record.seq, self._writer(issue, record), self._issues[issue]["url"])
            for issue, held in sorted(self._shared.items())
            for record in held
            if project_of(record.kind, record.subject) == project
        ]

    def _writer(self, issue: str, record: Record) -> str:
        return self._writers.get((issue, record.kind, record.subject), "")

    def project_queued(self, project: str) -> dict[tuple[str, str], int]:
        return {}

    def queued_records(self, issue: str) -> list[Record]:
        return []

    def flush(self, home: Callable[[str], str | None]) -> list[str]:
        return []

    def waiting(self) -> int:
        return self.queued

    def lead_missing(self, projects: Iterable[tuple[str, str]]) -> list[str]:
        return []

    def attach(self, issue: str, url: str, title: str, subtitle: str, metadata: dict[str, str | int]) -> dict:
        require_id(issue)
        require_flat(metadata)
        if self._issues.get(issue, {}).get("archived"):
            raise LinearError("INPUT_ERROR", f"{NOT_FOUND}: Issue")
        held = self._attachments.setdefault(issue, {})
        entry = {"url": url, "title": title, "subtitle": subtitle, "metadata": dict(metadata)}
        entry["id"] = create_id(issue, f"attachment {url}")
        entry["creator"] = self._viewer
        entry["created_at"] = self._now()
        held[url] = entry
        self._wrote("attach", issue, url)
        return self._raw(entry)

    @staticmethod
    def _raw(entry: dict[str, Any]) -> dict[str, Any]:
        return copy.deepcopy({key: entry[key] for key in ("id", "url", "creator", "created_at", "metadata")})

    def attachments(self, issue: str) -> dict[str, dict]:
        legacy = ("url", "title", "subtitle", "metadata")
        held = self._attachments.get(issue, {})
        return copy.deepcopy({url: {key: entry[key] for key in legacy} for url, entry in held.items()})

    def attachments_of(self, issue: str) -> list[dict]:
        return [self._raw(entry) for entry in self._attachments.get(issue, {}).values()]

    def delete_attachment(self, id: str) -> None:
        for held in self._attachments.values():
            for url in [url for url, entry in held.items() if entry["id"] == id]:
                del held[url]
        self._wrote("delete_attachment", id)

    def assign(self, issue: str, user: str) -> str | None:
        self._issues[issue]["assignee"] = user
        self._issues[issue]["assignee_name"] = user
        self._wrote("assign", issue, user)
        return user

    def assignee(self, issue: str) -> str | None:
        return self._issues[issue]["assignee"]

    def set_project_lead(self, project: str, user: str) -> None:
        self._projects[project]["lead"] = user
        self._projects[project]["lead_name"] = user
        self._wrote("set_project_lead", project, user)

    def cancel_issue(self, issue: str) -> None:
        self.set_issue_state(issue, "Canceled")
        self._wrote("cancel_issue", issue)

    def archive_issue(self, id: str) -> None:
        self._issues[id]["archived"] = True

    def move_issue(self, id: str, project: str | None) -> None:
        self._issues[id]["project"] = project

    def archived_issues(self, project: str) -> list[str]:
        return [i["id"] for i in self._project_issues(project) if i["archived"]]

    def viewer(self) -> dict:
        return {"id": self._viewer, "name": self._name}

    def relate(self, blocker: str, blocked: str) -> None:
        self._relations.append([blocker, blocked])
        self._wrote("relate", blocker, blocked)

    def relations(self, issue: str) -> list[tuple[str, str]]:
        return [(a, b) for a, b in sorted(self._relations) if issue in (a, b)]

    def create_project(self, id: str, team: str, name: str, description: str, labels: list[str] | None = None) -> str:
        if id in self._projects:
            raise DuplicateId("INPUT_ERROR", f"{CONFLICT_PREFIX} Project")
        self._projects[id] = {
            "id": id,
            "team": team,
            "name": name,
            "description": description,
            "lead": None,
            "lead_name": None,
            "start_date": None,
            "target_date": None,
            "sort_order": 0.0,
            "status": "backlog",
            "priority": 0,
            "labels": sorted(labels or []),
            "url": f"{PROJECT_URL}{id}",
        }
        self._wrote("create_project", id)
        return id

    def set_project_sort_order(self, project: str, sort_order: float) -> None:
        self._projects[project]["sort_order"] = sort_order

    def set_project_labels(self, project: str, labels: list[str]) -> None:
        self._projects[project]["labels"] = sorted(labels)
        self._wrote("set_project_labels", project, sorted(labels))

    def _project(self, project: dict[str, Any]) -> dict[str, Any]:
        states = [i["state"] for i in self._issues.values() if i["project"] == project["id"]]
        finished = bool(states) and all(state in FINISHED for state in states)
        held = {"status": "backlog", "priority": 0} | project
        return {key: copy.deepcopy(value) for key, value in held.items() if key != "team"} | {"finished": finished}

    def project(self, id: str) -> dict | None:
        found = self._projects.get(id)
        return self._project(found) if found else None

    def team_projects(self, team: str) -> list[dict]:
        held = [p for p in self._projects.values() if p["team"] == team]
        return [self._project(p) for p in sorted(held, key=lambda p: p["id"])]

    def feature_projects(self, team: str, ids: tuple[str, ...]) -> list[dict]:
        held = [p for p in self.team_projects(team) if FEATURE_LABEL in p["labels"] and p["start_date"]]
        return [p for p in held if p["id"] in ids]

    def set_project_dates(self, project: str, start: str | None, target: str | None) -> None:
        self._projects[project]["start_date"] = start
        self._projects[project]["target_date"] = target
        self._wrote("set_project_dates", project, start, target)

    def set_project_status(self, project: str, kind: str) -> None:
        self._projects[project]["status"] = kind
        self._wrote("set_project_status", project, kind)

    def set_project_priority(self, project: str, priority: int) -> None:
        self._projects[project]["priority"] = priority
        self._wrote("set_project_priority", project, priority)

    def delete_project(self, id: str) -> None:
        del self._projects[id]
        self._wrote("delete_project", id)

    def _project_issues(self, project: str) -> list[dict]:
        held = [i for i in self._issues.values() if i["project"] == project]
        held.sort(key=lambda i: (i["team"], i["number"]))
        return [copy.deepcopy(i) | {"completed_at": i.get("completed_at")} for i in held]

    def project_issues(self, project: str) -> list[dict]:
        return [i for i in self._project_issues(project) if not i["archived"]]
