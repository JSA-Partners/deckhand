from __future__ import annotations

from typing import Any

from deckhand.linear import queries
from deckhand.linear.client import LinearError
from deckhand.step import Refusal

NOT_FOUND = "Entity not found"
STATE_KEYS = ("state", "state_type", "completed_at")


def missing(error: LinearError) -> bool:
    return error.code == "INPUT_ERROR" and error.message.startswith(NOT_FOUND)


def nodes(connection: dict[str, Any], issue: str, field: str, limit: int) -> list[dict[str, Any]]:
    if connection["pageInfo"]["hasNextPage"]:
        raise Refusal(f"{issue} has more than {limit} {field}; deckhand cannot read them safely")
    return connection["nodes"]


def project(node: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": node["id"],
        "name": node["name"],
        "description": node["description"],
        "url": node["url"],
        "lead": node["lead"]["id"] if node["lead"] else None,
        "lead_name": node["lead"]["name"] if node["lead"] else None,
        "start_date": node["startDate"],
        "target_date": node["targetDate"],
        "sort_order": node["sortOrder"],
        "status": node["status"]["type"],
        "priority": node["priority"],
        "labels": sorted(
            n["name"] for n in nodes(node["labels"], node["id"], "project labels", queries.PROJECT_LABEL_LIMIT)
        ),
        "finished": bool(node["anyIssue"]["nodes"]) and not node["unfinished"]["nodes"],
    }


def assignee(node: dict[str, Any]) -> dict[str, Any]:
    owner = node["assignee"]
    return {"assignee": owner["id"] if owner else None, "assignee_name": owner["name"] if owner else None}


def issue(node: dict[str, Any], project: str | None, labels: list[str]) -> dict[str, Any]:
    return {
        "id": node["id"],
        "team": node["team"]["key"],
        "number": node["number"],
        "identifier": node["identifier"],
        "branch_name": node["branchName"],
        "title": node["title"],
        "description": node["description"],
        "project": project,
        "labels": labels,
        "url": node["url"],
        "archived": node["archivedAt"] is not None,
        **assignee(node),
    }


def state(node: dict[str, Any]) -> dict[str, Any]:
    held = node["state"]
    return {"state": held["name"], "state_type": held["type"], "completed_at": node["completedAt"]}
