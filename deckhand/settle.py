from __future__ import annotations

from typing import TYPE_CHECKING

from deckhand import groups, review
from deckhand.records import Record
from deckhand.step import Refusal

if TYPE_CHECKING:
    from deckhand.review import Finding

AUTHOR = "agent:settler"
TITLE_LIMIT, REASON_LIMIT = 40, 100
FIELDS = {
    "answer": "Accept when the fix is worth making in this story, Decline when not; only the person declines a P1,"
    " so a declined one is asked",
    "plannable": "true or false, whether the plan could have caught it",
    "product_choice": "true only for a P1 or P2 whose fix changes what the Contract states; a case it leaves open"
    " is not one",
    "title": f"at most {TITLE_LIMIT} characters, the finding in plain words",
    "reason": f"at most {REASON_LIMIT} characters, why it is accepted or declined",
}
_LIMITS = {"title": TITLE_LIMIT, "reason": REASON_LIMIT}


def shape_lines() -> list[str]:
    return [f"- {name}: {text}" for name, text in FIELDS.items()]


def _fields(index: int, severity: str, held: dict) -> None:
    if set(held) != set(FIELDS):
        raise Refusal(f"finding {index}: settle takes exactly {', '.join(FIELDS)}")
    if held["answer"] not in (review.ACCEPT, review.DECLINE):
        raise Refusal(f"finding {index}: settle answer must be Accept or Decline")
    for flag in ("plannable", "product_choice"):
        if not isinstance(held[flag], bool):
            raise Refusal(f"finding {index}: settle {flag} must be true or false")
    for name, limit in _LIMITS.items():
        text = held[name]
        if not isinstance(text, str) or not text.strip():
            raise Refusal(f"finding {index}: settle {name} must be a non-empty string")
        if len(text) > limit:
            raise Refusal(f"finding {index} {name} is {len(text)} characters; at most {limit}")
    if severity == "P3" and held["product_choice"]:
        raise Refusal(f"finding {index}: a P3 is never a product choice; accept it within the Contract or decline it")


# Approving a feature covers what its own review changed, so only a story asks before its Contract changes.
def asks_person(item: dict, stage: str) -> bool:
    said = item["settle"]
    if said["answer"] == review.DECLINE:
        return item["severity"] == "P1"
    return said["product_choice"] and stage != "feature"


# A P1 is never settled for the person, but fixing one within the Contract needs no answer.
def fixable(item: dict, stage: str) -> bool:
    if item["severity"] != "P1":
        return False
    return not asks_person(item, stage) if "settle" in item else stage == "feature"


# A group is as severe as its most severe member, so a P1 joined to a P3 is never settled as a P3.
def check(findings: list[Finding]) -> None:
    worst: dict[int, str] = {}
    for root, finding in zip(groups.roots_of(findings), findings, strict=True):
        worst[root] = min(worst.get(root, finding.severity), finding.severity)
    for index, finding in enumerate(findings):
        severity = worst.get(index, finding.severity)
        if finding.same_as is not None:
            if finding.settle is not None:
                raise Refusal(f"finding {index}: settle goes on the finding its same_as names, not on this one")
        elif finding.settle is not None:
            _fields(index, severity, finding.settle)
        elif severity != "P1":
            raise Refusal(f"finding {index} is a {finding.severity} with no settle; add it in the shape context prints")


def _members(round: Record, head: str) -> list[str]:
    return [item["id"] for item in round.data["findings"] if item.get("group", item["id"]) == head]


def _decided(round: Record, head: str, data: dict) -> list[Record]:
    return [Record(review.DECISION, member, round.version, AUTHOR, data) for member in _members(round, head)]


def _accepted(data: dict, leave: bool) -> dict:
    kept = {name: value for name, value in data.items() if name != "left_unfixed"}
    return kept | ({"left_unfixed": True} if leave else {})


# An agent Accept raised again is left for sign-off, or fixed once it comes back more severe.
def _raised_again(round: Record, head: str, decision: Record, leave: bool) -> list[Record]:
    data = decision.data
    if decision.author != AUTHOR or data.get("answer") != review.ACCEPT or bool(data.get("left_unfixed")) == leave:
        return []
    return _decided(round, head, _accepted(data, leave))


# A sync carries an earlier round's findings on, so the round that raised them says whether they came late.
def _late(rounds: list[Record], holder: Record) -> bool:
    n = review.round_number(holder)
    raised = [r for r in rounds if review.round_number(r) <= n and not r.data.get("carry")]
    return bool((raised[-1] if raised else holder).data["scoped"])


def by_agent(item: dict) -> bool:
    return item["severity"] != "P1" and "settle" in item


# Every counted round up to this one, so a head an earlier round raised is settled even when a later round drops it.
def heads(records: list[Record], prefix: str, round: Record) -> list[tuple[Record, dict]]:
    n = review.round_number(round)
    held = [r for r in review.counted(records, prefix)[0] if review.round_number(r) <= n] or [round]
    newest: dict[str, tuple[Record, dict]] = {}
    for each in reversed(held):
        for item in each.data["findings"]:
            newest.setdefault(item["id"], (each, item))
    return [(each, item) for id, (each, item) in newest.items() if item.get("group", id) == id]


# A late P3 is mostly about the last fix's own text, so it is left rather than started on another round.
def records(records: list[Record], prefix: str, round: Record, by: str, sensitive: bool = False) -> list[Record]:
    # asks and learning import review, which imports this module.
    from deckhand import asks, learning

    n = review.round_number(round)
    held = [r for r in review.counted(records, prefix)[0] if review.round_number(r) <= n]
    final = review.final(held or [round], review.excused(records, prefix))
    marked = {r.subject for r in records if r.kind == learning.PLANNABLE and r.author == AUTHOR}
    decided, asked = review.decisions(records), {p.subject for p in asks.open_proposals(records)}
    found = []
    for holder, item in heads(records, prefix, round):
        id, said = item["id"], item.get("settle")
        leave = final or (item["severity"] == "P3" and not sensitive and _late(held, holder))
        if id in decided:
            found += _raised_again(holder, id, decided[id], leave) if holder.subject == round.subject else []
            continue
        if not said or id in marked:
            continue
        answer, reason = said["answer"], said["reason"]
        if asks_person(item, prefix.rsplit(":", 1)[1]):
            found.append(asks.proposal_record(id, holder.version, reason, answer, said["title"]))
        elif item["severity"] != "P1" and id not in asked:
            data = {"answer": answer, "reason": reason, "by": by}
            found += _decided(holder, id, _accepted(data, leave and answer == review.ACCEPT))
        found.append(learning.mark(holder, item, said["plannable"], by, AUTHOR))
    return found
