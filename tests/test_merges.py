from __future__ import annotations

from typing import Any

from deckhand.store import merges


class Client:
    def __init__(self, held: dict[str, dict[str, Any]]) -> None:
        self.held, self.sent = held, []

    def query(self, document: str, variables: dict[str, Any]) -> dict[str, Any]:
        self.sent.append(variables)
        return {name: self.held[id] for name, id in variables.items()}


def page(*merged: str, more: bool = False) -> dict[str, Any]:
    nodes = [{"completedAt": at} for at in merged]
    return {"issues": {"nodes": nodes, "pageInfo": {"hasNextPage": more}}}


def test_no_projects_send_no_request():
    client = Client({})
    assert merges.last_merges(client, (), lambda id: []) == {}
    assert client.sent == []


def test_a_project_over_one_page_of_merged_stories_reads_all_its_issues():
    client = Client({"a": page("2026-11-01", more=True), "b": page("2026-11-05"), "c": page()})
    full = {"a": [{"completed_at": "2026-11-01"}, {"completed_at": "2026-11-09"}, {"completed_at": None}]}
    found = merges.last_merges(client, ("a", "b", "c"), lambda id: full[id])
    assert found == {"a": "2026-11-09", "b": "2026-11-05", "c": ""}


def test_projects_go_in_chunks_of_the_bound():
    ids = tuple(f"p{n}" for n in range(merges.CHUNK * 2 + 1))
    client = Client({id: page("2026-11-01") for id in ids})
    assert len(merges.last_merges(client, ids, lambda id: [])) == len(ids)
    assert [len(sent) for sent in client.sent] == [merges.CHUNK, merges.CHUNK, 1]
