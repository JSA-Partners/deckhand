from __future__ import annotations

from deckhand import asks, crew, drafts, features, merged, order, stage
from deckhand.features import Feature
from deckhand.records import Record
from deckhand.store import Store


def _blockers(story: dict, edges: list[tuple[str, str]], by_id: dict[str, dict]) -> list[str]:
    held = [by_id[blocker] for blocker, blocked in edges if blocked == story["id"] and blocker in by_id]
    return sorted(s["identifier"] for s in held if not features.done(s))


def _draft_at(records: list[Record]) -> str | None:
    draft = drafts.untaken(records)
    return draft.at if draft is not None else None


def _drafted(records: list[Record]) -> bool:
    return drafts.drafted(records) and not drafts.built(records)


def build_order(store: Store, feature: Feature, me: str | None) -> tuple[list[dict], list[str]]:
    edges = order.edges(store, feature)
    by_id = {s["id"]: s for s in feature.live}
    placed, cycle = order.build_order(feature.live, edges)
    rows = [
        {
            "ref": s["identifier"],
            "title": s["title"],
            **merged.row(s),
            "owner": s["assignee_name"],
            "mine": me is None or s["assignee"] in (None, me),
            "blocked_by": _blockers(s, edges, by_id),
            "stage": stage.as_data(stage.of(s, feature.records.get(s["id"], []), feature.approval)),
            "draft": _draft_at(feature.records.get(s["id"], [])),
            "drafted": _drafted(feature.records.get(s["id"], [])),
            "said": asks.said(feature.records.get(s["id"], [])),
            "approved": not features.replanning(feature),
        }
        for s in placed
    ]
    return rows, cycle


def team_stories(store: Store, feature: Feature, me: str | None) -> list[dict]:
    mine = crew.crews(feature, me)
    edges = order.edges(store, feature)
    by_id = {s["id"]: s for s in feature.live}
    return [
        {
            "ref": s["identifier"],
            "title": s["title"],
            **merged.row(s),
            "owner": s["assignee_name"] or features.owner_name(feature),
            "mine": me is not None and (s["assignee"] == me or (mine and s["assignee"] is None)),
            "blocked_by": _blockers(s, edges, by_id),
            "stage": _visible(s, feature),
            "said": asks.said(feature.records.get(s["id"], [])) if me is not None and s["assignee"] == me else [],
        }
        for s in sorted(feature.live, key=lambda s: s["number"])
    ]


def _visible(story: dict, feature: Feature) -> dict | None:
    seen = stage.visible(story, feature.records.get(story["id"], []))
    return stage.as_data(seen) if seen is not None else None
