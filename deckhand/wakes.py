from __future__ import annotations

from deckhand import features, fleet, queue, review, signoff, talk, versions
from deckhand.records import Record
from deckhand.store.state import Message

NUDGE, SYNC, APPROVAL, REPLY, UNBLOCKED = "nudge", "sync", "approval", "reply", "unblocked"
PROMPTED = "prompted:"
_CARRY_ON = "carry on from the first step the contexts show undone."
ACK = "Then acknowledge with: deckhand mail apply {ref} ack {seq}"


def to_fix(records: list[Record]) -> list[str]:
    return [f"{queue.finding_line(records, f['id'])[1]} Fix: {f['fix']}" for f in review.unfixed(records)]


def unfixed_lines(records: list[Record]) -> list[str]:
    return [f"accepted, not yet fixed: {line}" for line in to_fix(records)]


def body(story: dict, decisions: list[Record], records: list[Record]) -> str:
    lines: list[str] = []
    for decision in decisions:
        lines.append(f"The person decided {decision.kind}: {decision.data.get('answer', '')}")
        if decision.kind == signoff.KIND and decision.data.get("note"):
            lines += talk.wake_lines(decision, story["identifier"])
        elif decision.data.get("note"):
            lines.append(f"Reason: {decision.data['note']}")
        if decision.kind == review.DECISION:
            lines.append(queue.finding_line(records, decision.subject)[1])
            found = review.locate(records, decision.subject)
            if found is not None:
                lines.append(f"Fix: {found[1]['fix']}")
    left = to_fix(records)
    if left:
        lines += ["Accepted findings still to fix:", *(f"- {line}" for line in left)]
    if len(lines) == len(decisions):
        lines.append(nudge_body())
    return "\n".join(lines)


def nudge_body() -> str:
    return _CARRY_ON.capitalize()


def behind_body() -> str:
    return "Main moved on since this branch was pushed. Bring main in before your next commit."


def sync_body(merged: dict) -> str:
    return f"{merged['identifier']} merged. Bring main in before your next commit."


def unblocked_body(done: dict) -> str:
    return f"{done['identifier']} is Done, so your story waits for it no more. Bring main in, then {_CARRY_ON}"


def reply_body(text: str) -> str:
    return f"The captain answers you: {text}\nThen {_CARRY_ON}"


def approval_key(story: dict, approval: Record) -> str:
    return f"approved:{story['id']}:{approval.data.get('nonce') or approval.version}"


# A hand started before an approval that changed its story builds to the old one until it reads the change.
def approval_due(feature: features.Feature, story: dict) -> str | None:
    approval = feature.approval
    changed = approval.data.get(versions.CHANGED) if approval is not None else None
    if approval is None or not isinstance(changed, dict) or not changed.get(story["id"]) or features.done(story):
        return None
    start = queue.last_start(feature.records.get(story["id"], []), queue.STORY_HAND)
    return approval_key(story, approval) if start is not None and start.at <= approval.at else None


def approval_body(story: dict, approval: Record) -> str:
    ref, id = story["identifier"], story["id"]
    names = approval.data.get(versions.CHANGED, {}).get(id, [])
    now = approval.data.get(versions.STORIES, {}).get(id, {})
    shown = [f"- {name}" if name in versions.HASHED else f"- {name}: now {now.get(name) or 'none'}" for name in names]
    return "\n".join(
        [
            f"The person approved the feature again, and what {ref} builds to changed:",
            *shown,
            f"Run deckhand build context {ref} again and build to it. A plan saved before this approval no longer"
            " counts: write it to the change and save it again, and its review starts over.",
        ]
    )


def prompt(messages: list[Message]) -> str:
    ordered = sorted(messages, key=lambda m: m.seq)
    last = ordered[-1]
    ack = ACK.format(ref=fleet.ref_of(last.hand), seq=last.seq)
    return "\n\n".join([*(m.body for m in ordered), ack])
