from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from deckhand import conversation, features, order
from deckhand.features import Feature, Phase
from deckhand.step import Refusal
from deckhand.store import Store

if TYPE_CHECKING:
    from deckhand.queue import Item
    from deckhand.startable import Work

JOIN = "crew-join"
YES, NOT_NOW = "Join", "Not now"
OPTIONS = [YES, NOT_NOW]
DESCRIPTIONS = ["you start its unassigned stories in build order", "ask again when the plan changes"]
JOIN_RANK = 3
PLANS, CREWS = "plans", "crews"


MANY = "more than one feature you plan is open"
PASS_PROJECT = "pass --project ID"


# An apply refuses on its rule; a context lists the features instead, since a context never fails.
class Unpicked(Refusal):
    def __init__(self, held: list[Feature]) -> None:
        names = ", ".join(features.describe(f.project) for f in held)
        super().__init__(f"{MANY}: {names}; {PASS_PROJECT}")
        self.open = [(f.project["name"], f.project["id"]) for f in held]


def subject(feature: Feature, user: str) -> str:
    return f"{feature.project['id']}:{user}"


def _joined(feature: Feature) -> set[str]:
    prefix = f"{feature.project['id']}:"
    held = [(s, r) for (k, s), r in feature.shared.items() if k == JOIN and s.startswith(prefix)]
    return {s.removeprefix(prefix) for s, r in held if r.data.get("answer") == YES}


def members(feature: Feature) -> frozenset[str]:
    lead, _ = features.owner(feature)
    return frozenset(_joined(feature) | ({lead} if lead is not None else set()))


# A feature with no owner yet belongs to nobody, so every operator crews and plans it.
def crews(feature: Feature, me: str | None) -> bool:
    if me is None:
        return False
    return features.owner(feature)[0] is None or me in members(feature)


def plans(feature: Feature, me: str | None) -> bool:
    lead = features.owner(feature)[0]
    return me is not None and lead in (None, me)


def only_planner(feature: Feature, me: str | None) -> None:
    if not plans(feature, me):
        raise Refusal(f"only {features.owner_name(feature)}, who owns {feature.project['name']}, plans it")


# Any feature the person plans may be the one meant, so a second one open needs the project named.
def planned(
    store: Store,
    team: str,
    me: str,
    project: str = "",
    holds: Callable[[Feature], bool] | None = None,
    outside: str = "",
) -> Feature:
    feature = _planned(store, team, me, project, holds, outside)
    conversation.begin(feature)
    return feature


def _planned(
    store: Store, team: str, me: str, project: str, holds: Callable[[Feature], bool] | None, outside: str
) -> Feature:
    found, _ = features.open_features(store, team)
    if project:
        named = next((f for f in found if f.project["id"] == project), None)
        if named is None:
            raise Refusal(f"no open feature has the id {project}")
        only_planner(named, me)
        return named
    mine = [f for f in found if plans(f, me)]
    if len(mine) > 1 and holds is not None:
        held = [f for f in mine if holds(f)]
        if not held and outside:
            raise Refusal(outside)
        mine = held or mine
    if len(mine) == 1:
        return mine[0]
    if not found:
        raise Refusal("no feature is open")
    if len(found) == 1:
        only_planner(found[0], me)
    names = ", ".join(features.describe(f.project) for f in mine or found)
    if not mine:
        raise Refusal(f"you plan none of the open features: {names}")
    raise Unpicked(mine)


def role(feature: Feature, me: str | None) -> str:
    return PLANS if plans(feature, me) else CREWS if crews(feature, me) else ""


# A story already assigned to me is mine whoever crews its feature; drafts stay with the owner.
def _reaches(feature: Feature, me: str, work: Work) -> bool:
    from deckhand import startable

    own = work.story["assignee"] == me
    if work.kind == startable.DRAFT:
        return plans(feature, me)
    if work.kind == startable.AFTER:
        return own
    return own or crews(feature, me)


def reach(feature: Feature, me: str, works: list[Work]) -> list[Work]:
    return [w for w in works if _reaches(feature, me, w)]


def holds(feature: Feature, me: str | None, live: frozenset[str]) -> bool:
    return any(s["assignee"] == me or s["identifier"] in live for s in feature.live)


def _owns(feature: Feature, me: str | None) -> bool:
    return me is not None and features.owner(feature)[0] == me


def ordered(found: list[Feature], me: str | None) -> list[Feature]:
    crewed = [f for f in found if crews(f, me)]
    return [f for f in crewed if _owns(f, me)] + [f for f in crewed if not _owns(f, me)]


def pick(found: list[Feature], me: str | None) -> Feature | None:
    if len(found) == 1:
        return found[0]
    held = ordered(found, me)
    return held[0] if held and (_owns(held[0], me) or len(held) == 1) else None


def _open_story(store: Store, feature: Feature) -> bool:
    edges = order.edges(store, feature)
    by_id = {s["id"]: s for s in feature.live}
    unstarted = [s for s in feature.live if not features.finished(s) and s["assignee"] is None]
    return any(order.ready(s, edges, by_id) for s in unstarted)


def _quiet(feature: Feature, me: str) -> bool:
    held = feature.shared.get((JOIN, subject(feature, me)))
    approval = feature.approval
    return held is not None and approval is not None and held.version == approval.version


def join_items(store: Store, others: list[Feature], me: str) -> list[Item]:
    from deckhand.queue import Item

    found = []
    for feature in others:
        if features.phase(feature) is not Phase.BUILDING or crews(feature, me) or _quiet(feature, me):
            continue
        if not _open_story(store, feature):
            continue
        project, name = feature.project["id"], feature.project["name"]
        title = f"Join {name}?"
        lines = [title, f"owned by {features.owner_name(feature)}"]
        found.append(Item(JOIN, JOIN_RANK, name, title, "", 0, lines, [f"decide context {JOIN} {project}"]))
    return found


def waiting_on(feature: Feature, me: str | None) -> str | None:
    if crews(feature, me) or not features.replanning(feature):
        return None
    return features.owner_name(feature)
