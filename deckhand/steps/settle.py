from __future__ import annotations

from deckhand import claims, learning, ops, review, settle
from deckhand.records import Record
from deckhand.step import Refusal, register
from deckhand.steps.review import FEATURE, Review, Subject, parse, share

USAGE = "settle takes REF --stage plan|branch or PROJECT --stage feature, and [--team-key KEY]"


@register("settle")
class Settle(Review):
    def _subject(self, parsed: dict) -> Subject:
        if len(parsed["words"]) != 1:
            raise Refusal(f"settle takes one REF or PROJECT; {USAGE}")
        if parsed.get("stage") == FEATURE:
            return self._feature_subject(parsed | {"project": parsed["words"][0], "words": []})
        return self._story_subject(parsed)

    def _due(self, subject: Subject) -> tuple[Record | None, list[Record]]:
        round = review.last(review.rounds_of(subject.records, subject.prefix))
        if round is None:
            return None, []
        by = claims.here(self._stores.person)
        return round, settle.records(subject.records, subject.prefix, round, by)

    def context(self, args: list[str]) -> None:
        try:
            subject = self._subject(parse(args))
        except Refusal as refusal:
            print(f"settle: {refusal}")
            return
        round, found = self._due(subject)
        if round is None:
            print(f"settle {subject.label} {subject.stage}: no review round is saved")
            return
        print(f"settle {subject.label} {subject.stage} round {review.round_number(round)}:")
        items = {item["id"]: item for _, item in settle.heads(subject.records, subject.prefix, round)}
        said = {r.subject: r for r in found if r.kind in (review.DECISION, review.PROPOSAL)}
        for head in (r.subject for r in found if r.kind == learning.PLANNABLE):
            item, record = items[head], said.get(head)
            if record is None:
                answer = "a P1, marked only"
            elif record.kind == review.PROPOSAL:
                answer = f"{record.data['answer']} proposed to the person"
            else:
                answer = record.data["answer"] + (", left unfixed" if record.data.get("left_unfixed") else "")
            print(f"- {head} {item['severity']}: {answer}, {item['summary']}")
        if not found:
            print("Nothing to settle.")

    def apply(self, args: list[str]) -> None:
        subject = self._writable(parse(args))
        round, found = self._due(subject)
        if round is None:
            raise Refusal(f"no review round is saved for {subject.label} {subject.stage}")
        store = self._store_for_run()
        for record in found:
            for story in subject.stories:
                ops.ensure_record(store, story, record)
        if found:
            share(store, subject)
        heads = sum(r.kind == learning.PLANNABLE for r in found)
        print(f"done: settled {heads} findings of {subject.label} {subject.stage} round {review.round_number(round)}")
        fix, left = _named(subject, round, found)
        if fix:
            print(f"fix: {', '.join(fix)}")
        if left:
            print(f"left for sign-off, fix none: {', '.join(left)}")


# This round's heads by their standing answers, so a finding raised again is named again.
def _named(subject: Subject, round: Record, found: list[Record]) -> tuple[list[str], list[str]]:
    records = [*subject.records, *found]
    decisions = review.decisions(records)
    accepted, proposed = review.accepted(records), review.proposed_heads(records)
    settled = set(decisions) | review.waived(records, subject.prefix)
    fix, left = [], []
    for item in round.data["findings"]:
        id = item["id"]
        if item.get("group", id) != id:
            continue
        if decisions.get(id) is not None and decisions[id].data.get("left_unfixed"):
            left.append(id)
        elif id in accepted or (item["severity"] == "P1" and id not in settled | proposed):
            fix.append(id)
    return fix, left
