from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial

from deckhand import (
    asks,
    chores,
    claims,
    cuts,
    features,
    fleet,
    order,
    places,
    proof,
    review,
    review_gaps,
    signoff,
    versions,
)
from deckhand.features import Feature, Phase
from deckhand.policy import Policy
from deckhand.records import Record, epoch
from deckhand.store import Store

DRAFT = "story-draft"
DRAFT_HAND, STORY_HAND = "draft", "story"
TAKEN = "draft-taken"
DROPPED_DRAFT = "draft-dropped"
TAKEN_KINDS = (TAKEN, DROPPED_DRAFT)
FEATURE_SKILL = "/deckhand:feature"
READY = "the feature is ready for approval"
REAPPROVE = "the plan changed since approval; approve it again"
SIGNOFF_SKILL = "/deckhand:signoff"
STAGES = ("plan", "branch")
SPIKE, PROMPT = "spike", "prompt"
ASKS, PLANNING, WAITING = "", "planning", "waiting"
# Above the planning item, which stays until approval and would otherwise hide every spike item for good.
SPIKE_RANK = 2
# Below every story's item, so a policy the person puts off never holds back work already in flight.
POLICY_RANK = 5
# Below everything, so a sign-off the person held with a bare Not yet never hides the items under it.
WORDS_RANK = POLICY_RANK + 1

Approved = Callable[[], Mapping[str, str]] | None


@dataclass(frozen=True)
class Item:
    kind: str
    rank: int
    ref: str
    title: str
    at: str
    unblocks: int
    lines: list[str]
    next: list[str]
    head: str = ""
    put_off: bool = False
    state: str = ASKS
    talked: bool = False


def story_item(kind: str, rank: int, story: dict, at: str, lines: list[str], next: list[str], head: str = "") -> Item:
    first = f"{story['identifier']} {story['title']}"
    return Item(kind, rank, story["identifier"], story["title"], at, 0, [first, *lines], next, head)


# The hand has the person's words to answer, so the story waits on it rather than on the person.
def _changing(story: dict, held: Record, head: str, records: list[Record]) -> Item:
    ref = story["identifier"]
    line = f"{ref} waits on its hand, which has your words"
    if signoff.answered(records, held):
        line = f"{ref}'s hand answered you and is still at work; sign-off is asked once it stops"
    return Item(held.kind, WORDS_RANK, story["identifier"], story["title"], held.at, 0, [line], [], head, state=WAITING)


def _signoff(story: dict, records: list[Record], approved: Approved) -> list[Item]:
    summary = versions.held(records, signoff.SUMMARY, story["id"])
    head = summary.data.get("head") if summary else None
    version = signoff.version_at(records, story["id"], head) if isinstance(head, str) else None
    sign = versions.held(records, signoff.KIND, story["id"])
    if summary is None or version is None:
        return []
    if signoff.held_for_change(sign, head, records):
        return [_changing(story, sign, head, records)]
    next = [f"{SIGNOFF_SKILL} {story['identifier']}"]
    void = signoff.resign_due(records, story["id"], head)
    if void is not None:
        again = "sign again once they pass, or send it back"
        line = f"the sign-off at {head[:12]} is void: {void.data.get('reason')}; {again}"
        return [story_item(signoff.KIND, 0, story, void.at, [line], next, head)]
    if sign is not None and sign.version == version and not signoff.lifted(records, sign):
        words = story_item(signoff.KIND, WORDS_RANK, story, sign.at, [signoff.WORDS], next, head)
        return [replace(words, put_off=True)] if signoff.wants_words(sign) else []
    ready = [story_item(signoff.KIND, 0, story, summary.at, [f"ready to sign off at {head[:12]}"], next, head)]
    return [] if signoff.hand_gaps(records, story["id"], head, approved() if approved else None) else ready


def second_due(store: Store, feature: Feature, story: dict, policy_for: Callable[[dict], Policy]) -> Record | None:
    records = feature.records.get(story["id"], [])
    sign = signoff.signed(records, story["id"])
    if sign is None:
        return None
    head, approved = signoff.signed_head(sign), proof.approved(store, feature, story)
    if not signoff.current(records, story["id"], head, approved=approved):
        return None
    if signoff.current(records, story["id"], head, True, approved):
        return None
    return sign if policy_for(story).second_signoff else None


def _second(store: Store, feature: Feature, story: dict, policy_for: Callable[[dict], Policy]) -> list[Item]:
    records = feature.records.get(story["id"], [])
    sign = second_due(store, feature, story, policy_for)
    if sign is None:
        return []
    head = signoff.signed_head(sign)
    held = versions.held(records, signoff.SECOND, story["id"])
    held = held if held is not None and held.version == signoff.second_version(sign) else None
    if signoff.held_for_change(held, head, records):
        return [_changing(story, held, head, records)]
    words = held is not None and signoff.wants_words(held)
    due = f"signed off at {head[:12]} by {story['assignee_name']}; a second sign-off is due"
    lines = [signoff.WORDS if words else due]
    next = [f"decide context second-sign-off {story['identifier']}"]
    item = story_item(signoff.SECOND, WORDS_RANK if words else 0, story, sign.at, lines, next, head)
    return [replace(item, put_off=words)]


def finding_line(records: list[Record], finding: str) -> tuple[str, str]:
    found = review.locate(records, finding)
    if found is None:
        return "", f"finding {finding}"
    round, item = found
    label, path = places.shown(str(item["path"]))
    place = f"{label} {path}" if label else path
    return round.at, f"{item['severity']} {item['lens']} {place}:{item['line']} {item['summary']}"


def finding_lines(records: list[Record], finding: str) -> list[str]:
    _, line = finding_line(records, finding)
    found = review.locate(records, finding)
    lines = [line] + ([review_gaps.delivery_line(found[1])] if found and found[1].get("changes_delivery") else [])
    proposal = asks.proposed(records, finding)
    return lines + ([asks.proposal_line(proposal, of_feature(records, finding))] if proposal else [])


def is_head(records: list[Record], finding: str) -> bool:
    return review.group(records, finding)[0] == finding


def of_feature(records: list[Record], finding: str) -> bool:
    found = review.locate(records, finding)
    return found is not None and review.cap_prefix(found[0].subject).endswith(":feature")


def _findings(story: dict, records: list[Record]) -> list[Item]:
    ref, found = story["identifier"], []
    for proposal in asks.open_proposals(records):
        if of_feature(records, proposal.subject) or not is_head(records, proposal.subject):
            continue
        lines = finding_lines(records, proposal.subject)
        next = [f"decide context finding {ref} --finding {proposal.subject}"]
        found.append(story_item(review.DECISION, 1, story, proposal.at, lines, next))
    for stage in STAGES:
        found += _cap(story, records, stage)
    return found


def capped(records: list[Record], prefix: str) -> Record | None:
    held, _ = review.counted(records, prefix)
    latest = review.last(held)
    held_at_cap = review.at_cap(held, review.excused(records, prefix), review.proceeded(records, prefix))
    return latest if held_at_cap else None


def _cap(story: dict, records: list[Record], stage: str) -> list[Item]:
    latest = capped(records, f"{story['id']}:{stage}")
    if latest is None:
        return []
    lines = [f"{review.CAP} {stage} review rounds left a P1 open"]
    next = [f"decide context review-cap {story['identifier']} --stage {stage}"]
    return [story_item(review.DECISION, 1, story, latest.at, lines, next)]


def _subject_id(record: Record) -> str:
    return record.subject.rsplit(":", 1)[1]


# A draft hand's question is moot once its feature no longer replans, since no draft can be saved.
def _questions(story: dict, records: list[Record], rank: int, replanning: bool) -> list[Item]:
    found = []
    for held in records:
        qid = _subject_id(held) if held.kind == asks.QUESTION else ""
        moot = not replanning and last_start([r for r in records if r.at <= held.at], DRAFT_HAND) is not None
        if not qid or moot or asks.answer_of(records, qid, asks.ANSWER) is not None:
            continue
        lines = [str(held.data.get("question", "")), "options: " + ", ".join(map(str, held.data.get("options", [])))]
        next = [f"decide context question {qid} --story {story['identifier']}"]
        found.append(story_item(asks.ANSWER, rank, story, held.at, lines, next))
    return found


def _edits(story: dict, records: list[Record], rank: int) -> list[Item]:
    found = []
    for held in records:
        item = _subject_id(held) if held.kind == asks.EDIT_REQUEST else ""
        if not item or asks.answer_of(records, item, asks.EDIT) is not None:
            continue
        lines = [f"{held.data.get('path')}: {held.data.get('change')}", str(held.data.get("why", ""))]
        next = [f"decide context config-edit {story['identifier']} --item {item}"]
        found.append(story_item(asks.EDIT, rank, story, held.at, lines, next))
    return found


def _prompt(
    story: dict,
    records: list[Record],
    session: fleet.Session | None,
    rank: int,
    now: float | None = None,
    idle: bool = False,
    read_at: float | None = None,
) -> list[Item]:
    from deckhand import blocked

    if session is None or not fleet.alive(session):
        return []
    gap = blocked.prompt_gap(session, records) if session.waiting_for in (None, fleet.PERMISSION) else None
    if not session.waiting_for and gap is None:
        # A hand idle past its turn end reaches the person as a stalled hand instead.
        # The retry is timed on the fleet's clock that stamped it, which runs on while Linear is down.
        return [] if idle else blocked.items(story, session, rank, read_at or now)
    lines = [f"{session.name} waits on {session.waiting_for or 'a permission prompt'}"]
    if gap is not None:
        lines.append(blocked.gap_line(gap))
    seen = [at for at in (gap.at if gap is not None else "", session.since) if at]
    at = max(seen, key=epoch, default=session.started_at)
    lines.append(f"claude attach {session.id}")
    item = story_item(PROMPT, rank, story, at, lines, [f"decide context {PROMPT} {session.id}"])
    return [replace(item, put_off=fleet.put_off(session, at, now))]


def approved_of(store: Store, feature: Feature, story: dict) -> Approved:
    return partial(proof.approved, store, feature, story)


# The approved model versions cost a read, so they are fetched only for a story with a sign-off to offer.
def for_person(
    story: dict,
    records: list[Record],
    rank: int,
    replanning: bool = True,
    approved: Approved = None,
) -> list[Item]:
    findings = _findings(story, records)
    found = ([] if findings else _signoff(story, records, approved)) + findings
    return found + _questions(story, records, rank, replanning) + _edits(story, records, rank)


def last_start(records: list[Record], launch: str | None = None) -> Record | None:
    starts = (r for r in cuts.after_reshape(records) if r.kind == asks.HAND_START)
    start = max(starts, key=lambda r: r.at, default=None)
    return start if start is None or launch is None or start.data.get("kind") == launch else None


def merged_at(story: dict) -> str:
    return (story.get("completed_at") or "") if features.done(story) else ""


def _after_merge(held: list[Feature], me: str) -> list[Item]:
    found = []
    for story, n, text, why, at in chores.after_merge_queue(held, me):
        lines = [f"item {n}: {text}", f"left for the person: {why}"]
        next = [f"decide context after-merge {story['identifier']} --item {n}"]
        found.append(story_item(chores.AFTER, 2, story, at, lines, next))
    return found


def items(
    store: Store,
    team: str,
    feature: Feature | None,
    me: str,
    read: fleet.Fleet,
    policy_for: Callable[[dict], Policy],
    *,
    quiet: frozenset[str] = frozenset(),
    restarts: Mapping[str, int] | None = None,
    failures: Mapping[str, int] | None = None,
    idle: frozenset[str] = frozenset(),
    elsewhere: Sequence[Feature] = (),
    now: datetime | None = None,
) -> list[Item]:
    found = _after_merge([*([feature] if feature is not None else []), *elsewhere], me)
    if feature is not None:
        found += _feature_items(
            store, team, feature, me, read, policy_for, quiet, (restarts or {}, failures or {}), idle, now
        )
    for chore in elsewhere:
        found += _chore_items(chore, me, read)
    return ranked(found)


# A chore hand in an older feature still asks the person, so its asks and prompts reach the queue.
def _chore_items(feature: Feature, me: str, read: fleet.Fleet) -> list[Item]:
    hands, found = fleet.hands(read.sessions), []
    for story in (s for s in feature.live if features.done(s) and s["assignee"] == me):
        records = feature.records.get(story["id"], [])
        found += for_person(story, records, 2)
        found += [] if read.note else _prompt(story, records, hands.get(story["identifier"]), 2)
    return found


# A live hand hears of its Done blocker only once a slot is free, and until then it still waits.
def _unheard(feature: Feature, story: dict, records: list[Record], edges: list[tuple[str, str]]) -> bool:
    start = last_start(records)
    heard = {r.subject for r in records if r.kind == asks.UNBLOCKED}
    merged = [s for s in feature.live if (s["id"], story["id"]) in edges and s.get("completed_at")]
    since = epoch(start.at) if start is not None else float("inf")
    return any(epoch(s["completed_at"]) > since and f"{story['id']}:{s['id']}" not in heard for s in merged)


def ranked(found: list[Item]) -> list[Item]:
    return sorted(found, key=lambda i: (i.rank, -i.unblocks, i.at, i.ref))


def _feature_items(
    store: Store,
    team: str,
    feature: Feature,
    me: str,
    read: fleet.Fleet,
    policy_for: Callable[[dict], Policy],
    quiet: frozenset[str],
    counts: tuple[Mapping[str, int], Mapping[str, int]],
    idle: frozenset[str],
    now: datetime | None,
) -> list[Item]:
    from deckhand import crew, deadline, feature_items, stalls, talk

    restarts, failures = counts
    building = features.phase(feature) is Phase.BUILDING
    rank = 2 if building else 4
    edges = order.edges(store, feature)
    open_ids = {s["id"] for s in feature.live if not features.finished(s)}
    hands = fleet.hands(read.sessions)
    weights = {s["identifier"]: order.unblocks(s["id"], edges, open_ids) for s in feature.live}
    found: list[Item] = []
    for story in feature.live:
        records = feature.records.get(story["id"], [])
        if claims.holds(story, records, me):
            approved = approved_of(store, feature, story)
            mine = for_person(story, records, rank, features.replanning(feature), approved)
            ready = any(i.kind == signoff.KIND and i.state == ASKS for i in mine)
            # A ready sign-off shows the answer itself.
            news = [] if ready else talk.news(story, records)
            found += news + [i for i in mine if not news or i.state != WAITING]
            if not read.note:
                session = hands.get(story["identifier"])
                second = second_due(store, feature, story, policy_for) is not None
                drafting = not building and not features.done(story) or features.needs_draft(feature, story)
                launch = DRAFT_HAND if drafting else STORY_HAND
                ref = story["identifier"]
                at = now.timestamp() if now is not None else None
                found += _prompt(story, records, session, rank, at, ref in idle, read.read_at or at)
                waits = launch == STORY_HAND and order.blocked(feature, story, edges)
                if waits and session is not None and session.unread:
                    found.append(stalls.unread(story, session))
                if launch == STORY_HAND and session is not None and fleet.alive(session) and ref in restarts:
                    waits = waits or _unheard(feature, story, records, edges)
                found += [] if waits else stalls.told(story, records, rank)
                if ref not in quiet and not waits:
                    turn = (restarts.get(ref), ref in idle, failures.get(ref, 0))
                    found += stalls.items(story, records, session, rank, launch, second, *turn, approved=approved)
        elif story["assignee"] is not None and crew.crews(feature, me):
            found += _second(store, feature, story, policy_for)
    found = [replace(i, unblocks=weights.get(i.ref, 0)) for i in found]
    asking: dict[str, str] = {}
    for item in ranked([i for i in found if not i.put_off and i.state != WAITING]):
        asking.setdefault(item.ref, item.kind)
    role = crew.role(feature, me)
    found += feature_items.items(store, team, feature, read, counts, idle, quiet, role, now, asking)
    return found + (deadline.items(store, team, feature, me, now) if now is not None else [])
