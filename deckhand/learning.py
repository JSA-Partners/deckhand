from __future__ import annotations

from collections import Counter

from deckhand import cuts, dialogs, review, settings
from deckhand.features import Feature
from deckhand.records import Record
from deckhand.store import Store

FINDING_OPTIONS = dialogs.FINDING_OPTIONS
FINDING_DESCRIPTIONS = dialogs.FINDING_DESCRIPTIONS
PLANNABLE = "plannable"
QUEUE_TIME = "queue-time"
OWN_WORDS = "own words"
_KINDS = frozenset({PLANNABLE, "discovered"})


def base(label: str) -> tuple[str, bool]:
    answer = review.ACCEPT if label.startswith(review.ACCEPT) else review.DECLINE
    return answer, not label.endswith("not plannable")


def mark(round: Record, item: dict, plannable: bool, by: str, author: str) -> Record:
    keep = ("lens", "severity", "path", "line", "summary")
    data = {"plannable": plannable, "by": by} | {name: item[name] for name in keep}
    return Record(PLANNABLE, item["id"], round.version, author, data)


def lenses(records: list[Record]) -> list[str]:
    marks = [r for r in records if r.kind == PLANNABLE and r.data.get("plannable") is True]
    return sorted({str(r.data["lens"]) for r in marks})


def classes(feature: Feature, cut: list[Record]) -> dict[str, int]:
    found: Counter[str] = Counter()
    for story in feature.stories:
        for record in cuts.since_reshape(feature.records.get(story["id"], []), _KINDS):
            if record.kind == PLANNABLE and record.data.get("plannable") is True:
                found[f"lens:{record.data['lens']}"] += 1
            elif record.kind == "discovered" and record.data.get("missed_by"):
                found[f"missed:{record.data['missed_by']}"] += 1
    for record in cut:
        if record.data.get("missed_by") and record.data.get("cause") != "discovered":
            found[f"missed:{record.data['missed_by']}"] += 1
        for lens in record.data.get("plannable", []):
            found[f"lens:{lens}"] += 1
    return dict(found)


def queue_times(store: Store, team: str, feature: Feature) -> list[Record]:
    ids = [s["id"] for s in feature.stories]
    held = [r for id in ids for r in feature.records.get(id, []) if r.kind == QUEUE_TIME]
    held += [r for r in store.records(QUEUE_TIME) if r.kind == QUEUE_TIME and r.data.get("subject") in ids]
    team_held = store.records(settings.issue_id(team))
    held += [r for r in team_held if r.kind == QUEUE_TIME and r.data.get("subject") == feature.project["id"]]
    return sorted(held, key=lambda r: (str(r.data.get("answered", "")), r.subject))
