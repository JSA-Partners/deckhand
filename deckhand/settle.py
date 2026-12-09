from __future__ import annotations

from typing import TYPE_CHECKING

from deckhand import review
from deckhand.records import Record
from deckhand.step import Refusal

if TYPE_CHECKING:
    from deckhand.review import Finding

AUTHOR = "agent:settler"
TITLE_LIMIT, REASON_LIMIT = 40, 100
FIELDS = {
    "answer": "Accept when the fix is worth making in this story, Decline when not",
    "plannable": "true or false, whether the plan could have caught it",
    "product_choice": "true or false, whether the fix changes what the story delivers against the Contract",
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
    if severity == "P1" and held["answer"] == review.DECLINE and not held["product_choice"]:
        raise Refusal(f"finding {index}: only the person declines a P1; accept it or mark it a product choice")


# A group is as severe as its most severe member, so a P1 joined to a P3 is never settled as a P3.
def check(findings: list[Finding]) -> None:
    worst: dict[int, str] = {}
    for root, finding in zip(review.heads(findings), findings, strict=True):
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


def _members(round: Record, head: str) -> list[dict]:
    return [item for item in round.data["findings"] if item.get("group", item["id"]) == head]


def records(records: list[Record], prefix: str, round: Record, by: str) -> list[Record]:
    # asks and learning import review, which imports this module.
    from deckhand import asks, learning

    n = review.round_number(round)
    held = [r for r in review.counted(records, prefix)[0] if review.round_number(r) <= n]
    final = review.final(held or [round], review.excused(records, prefix))
    marked = {r.subject for r in records if r.kind == learning.PLANNABLE and r.author == AUTHOR}
    done = set(review.decided(records)) | marked
    found = []
    for item in round.data["findings"]:
        id, held_settle = item["id"], item.get("settle")
        if item.get("group", id) != id or not held_settle or id in done:
            continue
        answer, reason = held_settle["answer"], held_settle["reason"]
        if held_settle["product_choice"]:
            found.append(asks.proposal_record(id, round.version, reason, answer, held_settle["title"]))
        elif all(member["severity"] != "P1" for member in _members(round, id)):
            data = {"answer": answer, "reason": reason, "by": by}
            data |= {"left_unfixed": True} if final and answer == review.ACCEPT else {}
            members = [member["id"] for member in _members(round, id)]
            found += [Record(review.DECISION, member, round.version, AUTHOR, data) for member in members]
        found.append(learning.mark(round, item, held_settle["plannable"], by, AUTHOR))
    return found
