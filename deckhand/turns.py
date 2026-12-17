from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from deckhand import (
    asks,
    behind,
    chores,
    claims,
    features,
    fleet,
    order,
    queue,
    signoff,
    spikes,
    stalls,
    startable,
    timebox,
    versions,
    wakes,
)
from deckhand.actions import Action, Launch, Leave, Post, Resume, Stop
from deckhand.features import Feature
from deckhand.idle import UNSTARTED, began, over, unstarted
from deckhand.launch import SPIKE
from deckhand.records import HAND, Record, epoch
from deckhand.store import Store
from deckhand.store.state import HandRow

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
def answered(tick: _Tick) -> list[Action]:
    found = []
    for key in sorted(tick.facts.reading.answered if tick.facts.reading is not None else ()):
        name = fleet.spike_name(key)
        session = tick.alive(name)
        if session is not None and name not in tick.acted:
            found.append(tick.take(Stop(name, session.id, "answered"), slot=False))
    return found


# A hand that never starts its first turn is stopped, so it starts again once and then reaches the person.
def never_started(tick: _Tick) -> list[Action]:
    hung = unstarted(tick.sessions, tick.facts.hands, tick.facts.now, tick.facts.woke)
    found = []
    for name, short in sorted(hung.items()):
        if name not in tick.acted:
            found.append(tick.take(Stop(name, short, UNSTARTED), slot=False))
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
        tick.wake(name, always=True)
        found.append(Post(name, f"wake:{story['id']}:{version}", due.kind, body, story["id"], wake))
    return found


# A stopped hand is woken by a resume, which may start its turn with no prompt stamp.
def _turn_began(row: HandRow | None) -> float | None:
    return max((epoch(at) for at in (row.turn_started, row.resumed) if at), default=None) if row else None


# A hand woken for a change that stops cleanly at the same head, asking nothing, had nothing to change.
def changes_ended(tick: _Tick, feature: Feature) -> list[Action]:
    found: list[Action] = []
    for story in feature.live:
        name, records = fleet.hand_name(story["identifier"]), records_of(feature, story)
        row, summary = tick.facts.hands.get(name), versions.held(records, signoff.SUMMARY, story["id"])
        head = summary.data.get("head") if summary is not None else None
        turn = _turn_began(row)
        if row is None or turn is None or not row.turn_ended or epoch(row.turn_ended) <= turn:
            continue
        if not isinstance(head, str):
            continue
        if not claims.holds(story, records, tick.me):
            continue
        for held in (signoff.signed(records, story["id"]), versions.held(records, signoff.SECOND, story["id"])):
            if held is None or not signoff.held_for_change(held, head, records):
                continue
            woken = [r.at for r in records if r.kind == asks.WAKE and r.at > held.at]
            if woken and turn > epoch(min(woken)) and _stopped_clean(tick, story, records, row, head):
                found.append(Leave(name, story["id"], (signoff.change_ended(story["id"], held, head),)))
    return found


def _stopped_clean(tick: _Tick, story: dict, records: list[Record], row: HandRow, head: str) -> bool:
    session = tick.alive(row.name)
    if row.turn_failures or (session is not None and session.waiting_for):
        return False
    return not stalls.waiting(story, records, False) and tick.facts.heads(Path(row.cwd)) == head


FAILURE_NUDGES = 2


def failed_turn(failures: int) -> bool:
    return 0 < failures <= FAILURE_NUDGES


# A failed turn's nudge and the person's Restart keep the one restart; any other idle nudge spends it.
# A hand told its blocker is Done needs no nudge beside it, which would spend that restart.
def nudges(tick: _Tick, store: Store, feature: Feature, told: frozenset[str] = frozenset()) -> list[Action]:
    found: list[Action] = []
    edges = order.edges(store, feature) if tick.facts.readable and tick.facts.idle else []
    for story in feature.live if tick.facts.readable else []:
        name, records = fleet.hand_name(story["identifier"]), records_of(feature, story)
        row, session = tick.facts.hands.get(name), tick.alive(name)
        if name not in tick.facts.idle or name in told or row is None or not row.turn_ended or session is None:
            continue
        launch = startable.launch_of(startable.kind(feature, story))
        known = startable.clone_of(story, tick.facts.clones) in tick.facts.policies
        second = known and queue.second_due(store, feature, story, tick.policy_for) is not None
        if not claims.holds(story, records, tick.me):
            continue
        approved = queue.approved_of(store, feature, story)
        if not stalls.stalled(story, records, session, launch, second, idle=True, approved=approved):
            continue
        waits = launch == queue.STORY_HAND and order.blocked(feature, story, edges)
        if waits and not failed_turn(row.turn_failures):
            continue
        key = f"nudge:{story['id']}:{row.turn_ended}"
        if failed_turn(row.turn_failures):
            post = Post(name, key, wakes.NUDGE, wakes.nudge_body(), story["id"], None)
        elif stalls.auto_restart(records, launch, row.restarts):
            start = asks.hand_start(story, records, launch)
            post = Post(name, key, wakes.NUDGE, wakes.nudge_body(), story["id"], start, restart=True)
        elif not features.done(story) and stalls.stall_answer(records, launch) == stalls.RESTART:
            start = asks.hand_start(story, records, launch)
            post = Post(name, key, wakes.NUDGE, wakes.nudge_body(), story["id"], start)
        elif features.done(story) or stalls.stall_answer(records, launch) is not None:
            found.append(tick.take(Stop(name, session.id, "idle"), slot=False))
            continue
        else:
            continue
        if tick.wake(name):
            found.append(post)
    return found


def approvals(tick: _Tick, feature: Feature) -> list[Action]:
    found: list[Action] = []
    for story in feature.live:
        name, records = fleet.hand_name(story["identifier"]), records_of(feature, story)
        key, row = wakes.approval_due(feature, story), tick.facts.hands.get(name)
        if key is None or feature.approval is None or row is None or row.kind != queue.STORY_HAND:
            continue
        if claims.holds(story, records, tick.me) and key not in tick.facts.posted and tick.wake(name):
            body = wakes.approval_body(story, feature.approval)
            found.append(Post(name, key, wakes.APPROVAL, body, story["id"], None))
    return found


# A merge reaches each open hand of its repository, and each hand whose story waited for it, whatever the repository.
def sync(tick: _Tick, store: Store, feature: Feature) -> list[Action]:
    found: list[Post] = []
    merged = [s for s in feature.live if features.done(s) and s.get("completed_at")]
    edges = order.edges(store, feature) if merged else []
    for done in merged:
        labels = set(tick.facts.labels.get(done["team"], [])) & set(done["labels"])
        for other in feature.live:
            waited = (done["id"], other["id"]) in edges
            if features.done(other) or not (waited or labels & set(other["labels"])):
                continue
            name = fleet.hand_name(other["identifier"])
            row, key = tick.facts.hands.get(name), f"sync:{done['id']}:{name}"
            if row is None or row.kind != queue.STORY_HAND or epoch(row.wanted) >= epoch(done["completed_at"]):
                continue
            if key in tick.facts.posted or order.blocked(feature, other, edges):
                continue
            body = wakes.unblocked_body(done) if waited else wakes.sync_body(done)
            kind = wakes.UNBLOCKED if waited else wakes.SYNC
            record = Record(asks.UNBLOCKED, f"{other['id']}:{done['id']}", "1", HAND, {}) if waited else None
            cwd, records, approved = Path(row.cwd), records_of(feature, other), queue.approved_of(store, feature, other)
            # A hand told that its blocker is done brings in every merge before that one message.
            if not waited and any(
                r.kind == asks.UNBLOCKED and epoch(r.at) >= epoch(done["completed_at"]) for r in records
            ):
                continue
            # A story that waited for this merge needs it to build, so only a plain sibling's is held.
            held = not waited and behind.with_person(records, other["id"], tick.facts.heads(cwd), approved)
            # A held message may never go, so it takes no slot.
            if not held and not tick.wake(name):
                continue
            found.append(Post(name, key, kind, body, other["id"], record, clash=cwd if held else None))
    woken = {post.name for post in found if post.kind == wakes.UNBLOCKED}
    return [post for post in found if post.kind == wakes.UNBLOCKED or post.name not in woken]


# The captain's answer reaches the hand that told it something, and lets a stopped one resume.
def replies(tick: _Tick, feature: Feature) -> list[Action]:
    found: list[Action] = []
    for story in feature.live:
        records, name = records_of(feature, story), fleet.hand_name(story["identifier"])
        said = max((r for r in records if r.kind == asks.REPLIED), key=lambda r: r.at, default=None)
        if said is None or name not in tick.facts.hands or not claims.holds(story, records, tick.me):
            continue
        if (key := f"said:{said.subject}") not in tick.facts.posted:
            tick.wake(name, always=True)
            body = wakes.reply_body(str(said.data.get("text", "")))
            found.append(Post(name, key, wakes.REPLY, body, story["id"], None))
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
            tick.wake(name, always=True)
            found.append(Post(name, posted, wakes.NUDGE, wakes.nudge_body(), row.issue, None))
    return found


def wanted_spikes(tick: _Tick) -> list[Action]:
    found = []
    boxed = timebox.stopped(tick.facts.boxes)
    for row in tick.facts.hands.values():
        parents = Path(row.cwd).parents
        if row.kind != SPIKE or row.short or len(parents) < 2 or tick.alive(row.name) is not None:
            continue
        if tick.free() and row.name not in tick.acted and row.ref not in boxed and not tick.backing_off(row.name):
            restart = any(s.name == row.name for s in tick.sessions)
            spike = Launch(row.name, row.ref, SPIKE, parents[1], None, tick.me, restart)
            found.append(tick.take(spike, slot=True))
    return found


# A spike that died or idles with no answer gets one restart, and a failed turn a nudge that keeps it.
def stalled_spikes(tick: _Tick, store: Store, feature: Feature | None) -> list[Action]:
    asked, hands = tick.facts.asked, tick.facts.hands.values()
    due = (r for r in hands if not r.restarts or failed_turn(r.turn_failures))
    boxed = timebox.stopped(tick.facts.boxes)
    rows = [r for r in due if r.kind == SPIKE and r.short and r.ref in asked and r.ref not in boxed]
    if feature is None or feature.stories or not tick.facts.readable or not rows:
        return []
    project = feature.project["id"]
    answered = {spikes.key_of(project, document) for document in spikes.answered(store, feature)}
    found: list[Action] = []
    for row in sorted(rows, key=lambda held: held.name):
        if row.ref in answered or row.name in tick.acted:
            continue
        session = tick.alive(row.name)
        if session is not None and row.name in tick.facts.idle and row.turn_ended:
            key = f"nudge:{row.ref}:{row.turn_ended}"
            restart = not failed_turn(row.turn_failures)
            if tick.wake(row.name):
                found.append(Post(row.name, key, wakes.NUDGE, wakes.nudge_body(), row.issue, None, restart=restart))
        elif session is None and not row.restarts and tick.free() and not tick.backing_off(row.name):
            found += [tick.take(action, slot=True) for action in _restarted_spike(tick, row)]
    return found


def _restarted_spike(tick: _Tick, row: HandRow) -> list[Launch | Resume]:
    if row.session and tick.listed(row.session) and began(row):
        return [Resume(row.name, row.session, row.cwd, wakes.nudge_body(), (), None, restart=True)]
    parents = Path(row.cwd).parents
    return [Launch(row.name, row.ref, SPIKE, parents[1], None, tick.me, restart=True)] if len(parents) > 1 else []
