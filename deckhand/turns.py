from __future__ import annotations

from typing import TYPE_CHECKING

from deckhand import asks, chores, claims, features, fleet, queue, spikes, stalls, startable, wakes
from deckhand.actions import Action, Post, Stop
from deckhand.features import Feature
from deckhand.idle import over
from deckhand.records import HAND, Record, epoch
from deckhand.store import Store

if TYPE_CHECKING:
    from deckhand.reconcile import _Tick


def records_of(feature: Feature, story: dict) -> list[Record]:
    return feature.records.get(story["id"], [])


# A saved draft ends a draft hand's work, and so does a feature no longer replanning, since no draft can be saved.
def finished(tick: _Tick, feature: Feature) -> list[Action]:
    found = []
    for story in feature.live:
        name, records = fleet.hand_name(story["identifier"]), records_of(feature, story)
        session, start = tick.alive(name), queue.last_start(records)
        if session is None or start is None:
            continue
        drafting = start.data.get("kind") == queue.DRAFT_HAND
        if not over(session, tick.facts.hands.get(name)) and not drafting:
            continue
        if (drafting and not features.replanning(feature)) or chores.finished(story, records, start):
            found.append(tick.take(Stop(name, session.id, "finished"), slot=False))
    return found


# A saved answer ends a spike's work, so its session gives back the slot it holds.
def answered(tick: _Tick, store: Store, feature: Feature) -> list[Action]:
    project = feature.project["id"]
    keys = {spikes.key_of(project, document) for document in spikes.answered(store, feature)}
    found = []
    for key in sorted(key for key in keys if key):
        name = fleet.spike_name(key)
        session = tick.alive(name)
        if session is not None and name not in tick.acted:
            found.append(tick.take(Stop(name, session.id, "answered"), slot=False))
    return found


def answers(tick: _Tick, feature: Feature) -> list[Action]:
    found: list[Action] = []
    for story in feature.live:
        held = claims.holds(story, records_of(feature, story), tick.me)
        decisions = startable.wakes_due(feature, story) if held else []
        if not decisions:
            continue
        due = decisions[-1]
        version = str(due.data.get("nonce") or due.version)
        wake = Record(asks.WAKE, story["id"], version, HAND, {"decision": due.kind})
        body = wakes.body(story, decisions, records_of(feature, story))
        name = fleet.hand_name(story["identifier"])
        found.append(Post(name, f"wake:{story['id']}:{version}", due.kind, body, story["id"], wake))
    return found


FAILURE_NUDGES = 2


def failed_turn(failures: int) -> bool:
    return 0 < failures <= FAILURE_NUDGES


# A failed turn's nudge and the person's Restart keep the one restart; any other idle nudge spends it.
def nudges(tick: _Tick, store: Store, feature: Feature) -> list[Action]:
    found: list[Action] = []
    for story in feature.live if tick.facts.readable else []:
        name, records = fleet.hand_name(story["identifier"]), records_of(feature, story)
        row, session = tick.facts.hands.get(name), tick.alive(name)
        if name not in tick.facts.idle or row is None or not row.turn_ended or session is None:
            continue
        launch = startable.launch_of(startable.kind(feature, story))
        known = startable.clone_of(story, tick.facts.clones) in tick.facts.policies
        second = known and queue.second_due(store, feature, story, tick.policy_for) is not None
        if not claims.holds(story, records, tick.me):
            continue
        approved = queue.approved_of(store, feature, story)
        if not stalls.stalled(story, records, session, launch, second, idle=True, approved=approved):
            continue
        key = f"nudge:{story['id']}:{row.turn_ended}"
        if failed_turn(row.turn_failures):
            found.append(Post(name, key, wakes.NUDGE, wakes.nudge_body(), story["id"], None))
        elif stalls.auto_restart(records, launch, row.restarts):
            start = asks.hand_start(story, records, launch)
            found.append(Post(name, key, wakes.NUDGE, wakes.nudge_body(), story["id"], start, restart=True))
        elif not features.done(story) and stalls.stall_answer(records, launch) == stalls.RESTART:
            start = asks.hand_start(story, records, launch)
            found.append(Post(name, key, wakes.NUDGE, wakes.nudge_body(), story["id"], start))
        elif features.done(story) or stalls.stall_answer(records, launch) is not None:
            found.append(tick.take(Stop(name, session.id, "idle"), slot=False))
    return found


def sync(tick: _Tick, feature: Feature) -> list[Action]:
    found: list[Action] = []
    for done in feature.live:
        if not features.done(done) or not done.get("completed_at"):
            continue
        labels = set(tick.facts.labels.get(done["team"], [])) & set(done["labels"])
        for other in feature.live:
            if features.done(other) or not labels & set(other["labels"]):
                continue
            name = fleet.hand_name(other["identifier"])
            row, key = tick.facts.hands.get(name), f"sync:{done['id']}:{name}"
            if row is None or row.kind != queue.STORY_HAND or epoch(row.wanted) >= epoch(done["completed_at"]):
                continue
            if key not in tick.facts.posted:
                found.append(Post(name, key, wakes.SYNC, wakes.sync_body(done), other["id"], None))
    return found


# A turn the person interrupts at a native prompt runs no Stop hook, so the person's Done wakes it once it clears.
def prompted(tick: _Tick) -> list[Action]:
    found: list[Action] = []
    for key, answer in sorted(tick.facts.prompted.items()):
        name, posted = key.removeprefix(wakes.PROMPTED), f"{key}:{answer.get('at')}"
        row, session = tick.facts.hands.get(name), tick.alive(name)
        if row is None or session is None or session.waiting_for or posted in tick.facts.posted or name in tick.acted:
            continue
        if answer.get("short") == session.id:
            found.append(Post(name, posted, wakes.NUDGE, wakes.nudge_body(), row.issue, None))
    return found
