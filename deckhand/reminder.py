from __future__ import annotations

from deckhand import gaps, review, review_gaps, screens, seeding, settle, signoff, terminal, versions, wording
from deckhand.checks import KIND as CHECKS
from deckhand.checks import untested
from deckhand.features import Feature
from deckhand.records import Record
from deckhand.store import Store

CHANGED, DECIDED, TAIL = 3, 5, 5
ACCEPTED, DECLINED, LEFT_OPEN = "accepted", "declined", "left open"
OPENED = "deckhand opened the tuicr line for {key} in a new tab: {line}"
CLIPBOARD = "deckhand put the tuicr line for {key} on your clipboard."
PENDING = "The engine is opening the tuicr line for {key} in a new tab, or copying it: {line}"


def chat(store: Store, feature: Feature, story: dict, records: list[Record], head: str, pr_url: str) -> list[str]:
    lines = [_purpose(feature, story, records), *_changed(store, story, records, head), *checks(records, story, head)]
    lines += _digest(records, story["id"]) + gaps.denials(records) + seeding.said(records, story["id"], head)
    return lines + ([f"Pull request: {pr_url}"] if pr_url else [])


def _purpose(feature: Feature, story: dict, records: list[Record]) -> str:
    line = f"{story['identifier']} {story['title']}, a story of {feature.project['name']}"
    decided = []
    for item, draft in versions.drafts(records).items():
        answer = versions.answer(records, item, draft)
        decided += [f"{wording.plain(item)}: {answer}"] if answer else []
    more = [f"and {len(decided) - DECIDED} more"] if len(decided) > DECIDED else []
    return f"{line}; decided: {'; '.join([*decided[:DECIDED], *more])}" if decided else line


def _listed(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _changed(store: Store, story: dict, records: list[Record], head: str) -> list[str]:
    repos = versions.repositories(store, story)
    where = f"What changed, in {_listed(repos)}:" if repos else "What changed:"
    summary = signoff.held_summary(records, story["id"], head)
    if summary is None:
        return [where, "- no change summary is saved at this head"]
    titles = [f"- {intent.title}" for intent in summary.intents[:CHANGED]]
    return [where, *(titles or ["- the change summary names no intent"])]


def checks(records: list[Record], story: dict, head: str) -> list[str]:
    held = versions.held(records, CHECKS, story["id"])
    if held is None or held.version != head:
        return ["checks: not run at this head"]
    if held.data.get("passed"):
        shown = "checks: passed at this head" if held.data.get("commands") != [] else "checks: none configured"
        return [shown, *(f"checks: {line}" for line in untested(records, story["id"], head))]
    tail = screens.clean([str(held.data.get("tail") or "")])
    return [f"checks: {held.data.get('command')} failed", *(line.strip() for line in tail[-TAIL:])]


def _settled(records: list[Record], story: str) -> list[tuple[str, dict, str]]:
    found = []
    for id, decision in review.decisions(records).items():
        located = review.locate(records, id) if decision.author == settle.AUTHOR else None
        if located is None or located[0].subject.split(":")[:2] not in ([story, "plan"], [story, "branch"]):
            continue
        round, item = located
        if item.get("group", id) != id:
            continue
        if decision.data.get("answer") == review.DECLINE:
            how = DECLINED
        else:
            how = LEFT_OPEN if decision.data.get("left_unfixed") else ACCEPTED
        found.append((how, item, str(decision.data.get("reason", ""))))
    found += [(ACCEPTED, item, item["settle"]["reason"]) for item in _fixed_p1(records, story)]
    order = (ACCEPTED, DECLINED, LEFT_OPEN)
    return sorted(found, key=lambda f: order.index(f[0]))


# The agent fixes a P1 within the Contract with no decision record, so it is read from the rounds.
def _fixed_p1(records: list[Record], story: str) -> list[dict]:
    rounds = [r for stage in ("plan", "branch") for r in review.rounds_of(records, f"{story}:{stage}")]
    newest = {item["id"]: item for round in rounds for item in round.data["findings"]}
    asked = set(review.decisions(records)) | review.proposed_heads(records) | review.waived_anywhere(records)
    return [
        item
        for id, item in newest.items()
        if item["severity"] == "P1" and item.get("group", id) == id and id not in asked
        if (item.get("settle") or {}).get("answer") == review.ACCEPT
    ]


def _digest(records: list[Record], story: str) -> list[str]:
    found = _settled(records, story)
    if not found:
        last = review.last(review.counted(records, f"{story}:branch")[0])
        return [f"branch review: {screens.NOTHING}"] if last is not None and not last.data.get("findings") else []
    counts = {how: sum(f[0] == how for f in found) for how in (ACCEPTED, DECLINED, LEFT_OPEN)}
    head = f"{len(found)} settled by the agent: {counts[ACCEPTED]} accepted, {counts[DECLINED]} declined"
    head += f", {counts[LEFT_OPEN]} left open" if counts[LEFT_OPEN] else ""
    lines = [head]
    for how, item, reason in found:
        title = (item.get("settle") or {}).get("title") or item.get("summary", "")
        touches = f"; {review_gaps.delivery_line(item)}" if item.get("changes_delivery") else ""
        lines.append(f"- {how} {item['severity']} {wording.where(item)}: {title} ({reason}){touches}")
    return lines


# The captain's own copy can fail unseen, so only what the engine did, and stamped, is told.
def tuicr(line: str, key: str) -> tuple[str, ...]:
    said = terminal.settled(line)
    if said in (terminal.OPEN, terminal.PENDING):
        return ((OPENED if said == terminal.OPEN else PENDING).format(key=key, line=line),)
    return (f"Run this in a terminal tab: {line}", *([CLIPBOARD.format(key=key)] if said == terminal.COPY else []))
