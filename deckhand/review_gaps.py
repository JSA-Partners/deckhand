from __future__ import annotations

import json
from dataclasses import asdict, dataclass

from deckhand import settle
from deckhand.records import Record, content_hash
from deckhand.review import (
    ACCEPT,
    CAP,
    PROCEED,
    accepted,
    at_cap,
    cap_answers,
    counted,
    decided,
    decisions,
    declined,
    excused,
    group,
    last,
    open_p1,
    proceeded,
    proposed_heads,
    reviewed,
    round_number,
    rounds_of,
    waived,
)


@dataclass(frozen=True)
class Gap:
    id: str
    hand: str
    person: str
    kind: str = ""


def both(id: str, text: str) -> Gap:
    return Gap(id, text, text)


# Every decision is written for the whole group, so its head in the newest round stands for its members.
def _heads(records: list[Record], found: dict[str, dict]) -> dict[str, dict]:
    return {id: f for id, f in found.items() if group(records, id)[0] == id}


def undecided_delivery(records: list[Record], story: str, stage: str) -> list[dict]:
    held, _ = counted(records, f"{story}:{stage}")
    settled = set(decided(records)) | waived(records, f"{story}:{stage}")
    found = _heads(records, {f["id"]: f for r in held for f in r.data["findings"] if f.get("changes_delivery")})
    if stage == "feature":
        settled |= accepted(records)
    return [f for id, f in found.items() if id not in settled and not settle.fixable(f, stage)]


def delivery_line(item: dict) -> str:
    return f"touches: {item['touches']}" if item.get("touches") else "it changes what the story delivers"


def delivery_gaps(records: list[Record], story: str, stage: str, ref: str) -> list[Gap]:
    proposed = proposed_heads(records)
    found = []
    for item in undecided_delivery(records, story, stage):
        id = item["id"]
        if id in proposed:
            hand = f"{id} waits for the person's decision"
        elif settle.by_agent(item):
            hand = f"{id} is a {item['severity']} not yet settled; run settle apply {ref} --stage {stage}"
        else:
            hand = (
                f"{id} changes what the story delivers; propose an answer with review apply {ref} resolve"
                f" --stage {stage} --propose-accept {id} or --propose-decline {id} --reason TEXT --title TEXT"
            )
        person = (
            f"finding {id} changes what the story delivers; decide it"
            if id in proposed
            else f"finding {id} waits for the hand"
        )
        found.append(Gap(id, hand, person))
    return found


def left_open(records: list[Record], story: str, stage: str) -> list[dict]:
    held, _ = counted(records, f"{story}:{stage}")
    settled = accepted(records) | set(decided(records))
    found = _heads(records, {f["id"]: f for r in held for f in r.data["findings"]})
    return [
        f for id, f in found.items() if f["severity"] != "P1" and not f.get("changes_delivery") and id not in settled
    ]


def left_open_gaps(records: list[Record], story: str, stage: str, ref: str) -> list[Gap]:
    proposed = proposed_heads(records)
    found = []
    for f in left_open(records, story, stage):
        id = f["id"]
        if id in proposed:
            hand = f"{id} waits for the person's decision"
        elif settle.by_agent(f):
            hand = f"{id} is a {f['severity']} not yet settled; run settle apply {ref} --stage {stage}"
        else:
            hand = (
                f"{id} is a {f['severity']} saved before settling; resolve it with review apply {ref} resolve"
                f" --stage {stage} --accept {id}, or --propose-decline {id} --reason TEXT --title TEXT"
            )
        person = (
            f"finding {id} was left open by the hand; decide it"
            if id in proposed
            else f"finding {id} waits for the hand"
        )
        found.append(Gap(id, hand, person))
    return found


KIND = "feature-review"
OPEN_P1 = "the feature review holds an open P1"
P1_KIND = "feature-p1"
NOT_RUN = "the feature review has not run"


@dataclass(frozen=True)
class OpenP1:
    id: str
    summary: str
    proposed: bool
    settled: bool


@dataclass(frozen=True)
class Delivery:
    id: str
    proposed: bool


MADE, OWED, LEFT = "made", "owed", "left"


@dataclass(frozen=True)
class Change:
    id: str
    title: str
    reason: str
    state: str


@dataclass(frozen=True)
class Outcome:
    reviewed: str
    p1: tuple[OpenP1, ...] = ()
    delivery: tuple[Delivery, ...] = ()
    capped: bool = False
    cap: str = ""
    declined: tuple[str, ...] = ()
    accepted: tuple[str, ...] = ()
    changed: tuple[Change, ...] = ()

    def data(self) -> dict:
        return json.loads(json.dumps(asdict(self)))

    @classmethod
    def read(cls, data: dict) -> Outcome | None:
        try:
            p1 = tuple(OpenP1(**item) for item in data["p1"])
            delivery = tuple(Delivery(**item) for item in data["delivery"])
            ids = {name: tuple(data[name]) for name in ("declined", "accepted")}
            changed = tuple(Change(**item) for item in data.get("changed", ()))
            found = cls(data["reviewed"], p1, delivery, data["capped"], data["cap"], **ids, changed=changed)
        except (KeyError, TypeError):
            return None
        return found if _typed(found) else None


def _typed(found: Outcome) -> bool:
    texts = [found.reviewed, found.cap, *found.declined, *found.accepted, *(p.id for p in found.p1)]
    texts += [p.summary for p in found.p1] + [d.id for d in found.delivery]
    texts += [text for c in found.changed for text in (c.id, c.title, c.reason, c.state)]
    flags = [found.capped, *(p.proposed for p in found.p1), *(p.settled for p in found.p1)]
    flags += [d.proposed for d in found.delivery]
    return all(isinstance(t, str) for t in texts) and all(isinstance(f, bool) for f in flags)


# A rework starts the rounds over, so what an earlier round left no longer stands.
def _left(records: list[Record], prefix: str) -> dict[str, dict]:
    marked = {id for id, r in decisions(records).items() if r.data.get("left_unfixed")}
    found = {f["id"]: f for r in counted(records, prefix)[0] for f in r.data["findings"] if f["id"] in marked}
    return _heads(records, found)


# An accepted P1 writes no decision, so the rounds are read; one the newest round still raises is not made yet.
def changes(records: list[Record], prefix: str) -> tuple[Change, ...]:
    rounds, answers, taken = rounds_of(records, prefix), decided(records), accepted(records)
    raised = {f["id"] for f in rounds[-1].data["findings"]} if rounds else set()
    left = set(_left(records, prefix)) | (waived(records, prefix) & raised)
    found = []
    for id, item in _heads(records, {f["id"]: f for r in rounds for f in r.data["findings"]}).items():
        said = item.get("settle") or {}
        answer = ACCEPT if id in taken else answers.get(id, said.get("answer", ACCEPT))
        if answer != ACCEPT or not (item.get("changes_delivery") or said.get("product_choice")):
            continue
        state = LEFT if id in left else OWED if id in raised else MADE
        found.append(Change(id, said.get("title") or item["summary"], said.get("reason") or delivery_line(item), state))
    return tuple(found)


# Accepted findings that are neither a change to the delivery nor a choice are counted, never listed.
def others(records: list[Record], prefix: str) -> int:
    answers, taken = decided(records), accepted(records)
    apart = {*_left(records, prefix), *(change.id for change in changes(records, prefix))}
    items = _heads(records, {f["id"]: f for r in rounds_of(records, prefix) for f in r.data["findings"]})
    said = {id: answers.get(id, (item.get("settle") or {}).get("answer")) for id, item in items.items()}
    return sum((id in taken or answer == ACCEPT) and id not in apart for id, answer in said.items())


# A finding no later round fixes is named at approval; a change to the Contract is already among the changes.
def left_as_written(records: list[Record], prefix: str) -> list[str]:
    shown = {change.id for change in changes(records, prefix)}
    items = [f for id, f in _left(records, prefix).items() if id not in shown]
    return [f"{f['severity']} {(f.get('settle') or {}).get('title') or f['summary']}" for f in items]


def outcome(project: str, records: list[Record]) -> Outcome:
    prefix = f"{project}:feature"
    rounds = rounds_of(records, prefix)
    latest = last(rounds)
    if latest is None:
        return Outcome("")
    held, excusing = counted(records, prefix)[0], excused(records, prefix)
    settled = set(decided(records))
    proposed = proposed_heads(records)
    p1 = tuple(
        OpenP1(f["id"], f["summary"], f["id"] in proposed - settled, f["id"] in settled)
        for f in open_p1(latest, excusing)
    )
    delivery = tuple(Delivery(f["id"], f["id"] in proposed) for f in undecided_delivery(records, project, "feature"))
    ids = {f["id"] for r in rounds for f in r.data["findings"]}
    answers = sorted(cap_answers(records, prefix), key=round_number)
    return Outcome(
        reviewed(latest),
        p1,
        delivery,
        at_cap(held, excusing, proceeded(records, prefix)),
        str(answers[-1].data.get("answer", "")) if answers else "",
        tuple(sorted(declined(records) & ids)),
        tuple(sorted(accepted(records) & ids)),
        changes(records, prefix),
    )


def shared(project: str, records: list[Record]) -> Record:
    data = outcome(project, records).data()
    return Record(KIND, project, content_hash(json.dumps(data, sort_keys=True)), "agent:review", data)


def _p1_gap(found: Outcome, item: OpenP1, ref: str) -> Gap:
    id = item.id
    person = f"{OPEN_P1} {id}: {item.summary}"
    if item.proposed:
        hand = f"{person}; it waits for the person: decide context finding {ref} --finding {id}"
    elif found.capped:
        hand = f"{person}; {CAP} rounds left a P1 open: decide context review-cap {ref} --stage feature"
    elif item.settled:
        hand = f"{person}; fix it and review again"
    else:
        hand = (
            f"{person}; fix it and review again, or propose declining it with feature-review apply resolve"
            f" --propose-decline {id} --reason TEXT --title TEXT"
        )
    return Gap(id, hand, person, P1_KIND)


def _delivery_gap(item: Delivery, ref: str) -> Gap:
    id = item.id
    if item.proposed:
        hand = f"{id} waits for the person: decide context finding {ref} --finding {id}"
        person = f"finding {id} changes what the feature delivers; decide it"
    else:
        hand = (
            f"{id} changes what the feature delivers; run settle apply {ref} --stage feature, or accept one saved"
            f" before settling with feature-review apply resolve --accept {id}"
        )
        person = f"finding {id} changes what the feature delivers; it waits for the captain"
    return Gap(id, hand, person)


def _owed_gap(item: Change, ref: str, cap: str) -> Gap:
    said = f"the accepted change {item.id}, {item.title}, is not made yet"
    do = "change the Contract or a story for it, then run a feature round"
    if cap == PROCEED:
        do += f"; after Proceed, settle apply {ref} --stage feature leaves it as it was"
    return Gap(item.id, f"{said}; {do}", f"{said}; it waits for the captain")


def outcome_gaps(found: Outcome, at: str, ref: str) -> list[Gap]:
    if not found.reviewed:
        return [both("feature-review", NOT_RUN)]
    if found.reviewed != at:
        text = "the feature review has not reviewed the current contract and stories"
        return [Gap("feature-review", f"{text}; run a feature round", f"{text}; a feature review is due")]
    held = {item.id for item in found.p1}
    p1 = [_p1_gap(found, item, ref) for item in found.p1]
    delivery = [_delivery_gap(item, ref) for item in found.delivery if item.id not in held]
    held |= {item.id for item in found.delivery}
    return (
        p1
        + delivery
        + [_owed_gap(item, ref, found.cap) for item in found.changed if item.state == OWED and item.id not in held]
    )
