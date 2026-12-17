from __future__ import annotations

from deckhand import gaps, review, screen, screens, seeding, settle, signoff, terminal, versions, wording
from deckhand.checks import KIND as CHECKS
from deckhand.checks import untested
from deckhand.features import Feature
from deckhand.records import Record
from deckhand.screen import Kept, kept
from deckhand.seen import Seen
from deckhand.store import Store

INTENTS, CHOICES, TAIL = 3, 3, 5
ACCEPTED, DECLINED, LEFT_OPEN = "accepted", "declined", "left open"
UNSHOWN = "accepted but not shown fixed"
DECIDED = "Decided in planning:"
CUSTOMER = "Your answers about customer data:"
DID = {
    ACCEPTED: "The agent agreed to fix it",
    UNSHOWN: "The agent agreed to fix it, but no later review shows it fixed",
    DECLINED: "The agent decided against a fix",
    LEFT_OPEN: "The agent left it as it is",
}
EYE = "Settled by the agent, worth your eye:"
FULL = "Ask to see the whole account, or every finding."
OPENED = "deckhand opened the tuicr line for {key} in a new tab: {line}"
CLIPBOARD = "deckhand put the tuicr line for {key} on your clipboard."
PENDING = "The engine is opening the tuicr line for {key} in a new tab, or copying it: {line}"


def chat(
    store: Store,
    feature: Feature,
    story: dict,
    records: list[Record],
    head: str,
    pr_url: str,
    looked: Seen | None = None,
) -> list[str]:
    id, key = story["id"], story["identifier"]
    titled = Kept(f"{key} {story['title']}, a story of {feature.project['name']}")
    ran, warned = kept(checks(records, story, head)), [kept(_customer(records)), kept(gaps.denials(records))]
    eye = [warned[0], *_digest(records, id), warned[1]]
    if looked is not None:
        fresh = [line for part in eye for line in _fresh(part, looked.lines)]
        seeds = [line for line in seeding.said(records, id, head) if line not in looked.lines]
        return [titled, *kept(looked.changed), *ran, *fresh, *seeds, FULL]
    lines = [titled, *_account(store, story, records, head), *ran, *(line for part in eye for line in part)]
    return [*lines, *seeding.said(records, id, head), *([Kept(f"Pull request: {pr_url}")] if pr_url else [])]


def _fresh(part: list[str], shown: frozenset[str]) -> list[str]:
    found = [line for line in part if line not in shown]
    return [part[0], *(line for line in found if line != part[0])] if found else []


def _listed(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


# The person approved these decisions, except those of a story that joined after the approval.
def _account(store: Store, story: dict, records: list[Record], head: str) -> list[str]:
    repos = versions.repositories(store, story)
    where = f"What it does, in {_listed(repos)}:" if repos else "What it does:"
    summary = signoff.held_summary(records, story["id"], head)
    intents = summary.intents if summary is not None else []
    said = [(intent.title, " ".join(intent.lines)) for intent in intents]
    customer = {wording.plain(item) for item in versions.customer_items(records)}
    chosen = [pair for pair in screens.decided(records) if pair[0] not in customer]
    late = versions.added(records)
    room = len(chosen) if late else CHOICES
    shown = [*said[:INTENTS], *chosen[:room]]
    none = "no change summary is saved at this head" if summary is None else "the change summary names no intent"
    lines = [where, *(map(_line, said[:INTENTS]) if said else [f"- {none}"])]
    decided = [DECIDED, *map(_line, chosen[:room])] if chosen else []
    lines += kept(decided) if late else decided
    cut = sum(wording.brief(text) != " ".join(text.split()) for _, text in shown)
    counted = [(len(said) - INTENTS, "more change"), (len(chosen) - room, "more decision")]
    return lines + wording.left_out(counted, cut)


def _line(pair: tuple[str, str]) -> str:
    return f"- {pair[0]}: {wording.brief(pair[1])}" if pair[1] else f"- {pair[0]}"


def _customer(records: list[Record]) -> list[str]:
    customer = {wording.plain(item) for item in versions.customer_items(records)}
    found = [f"- {item}: {answer}" for item, answer in screens.decided(records) if item in customer]
    return [CUSTOMER, *found] if found else []


def checks(records: list[Record], story: dict, head: str) -> list[str]:
    held = versions.held(records, CHECKS, story["id"])
    if held is None or held.version != head:
        return ["checks: not run at this head"]
    if held.data.get("passed"):
        shown = "checks: passed at this head" if held.data.get("commands") != [] else "checks: none configured"
        return [shown, *(f"checks: {line}" for line in untested(records, story["id"], head))]
    tail = screen.clean([str(held.data.get("tail") or "")])
    return [f"checks: {held.data.get('command')} failed", *(line.strip() for line in tail[-TAIL:])]


def _settled(records: list[Record], story: str) -> list[tuple[str, dict, str]]:
    found, open = [], {item.get("group", item["id"]) for item in review.unfixed(records)}
    for id, decision in review.decisions(records).items():
        located = review.locate(records, id) if decision.author == settle.AUTHOR else None
        if located is None or located[0].subject.split(":")[:2] not in ([story, "plan"], [story, "branch"]):
            continue
        round, item = located
        if item.get("group", id) != id:
            continue
        if decision.data.get("answer") == review.DECLINE:
            how = DECLINED
        elif decision.data.get("left_unfixed"):
            how = LEFT_OPEN
        else:
            how = UNSHOWN if id in open else ACCEPTED
        found.append((how, item, str(decision.data.get("reason", ""))))
    found += [(ACCEPTED, item, item["settle"]["reason"]) for item in _fixed_p1(records, story)]
    order = (ACCEPTED, UNSHOWN, DECLINED, LEFT_OPEN)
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


def settled(records: list[Record], story: str) -> list[str]:
    found = _settled(records, story)
    counts = {how: sum(f[0] == how for f in found) for how in DID}
    head = f"{len(found)} settled by the agent: {counts[ACCEPTED]} accepted, {counts[DECLINED]} declined"
    head += "".join(f", {counts[how]} {how}" for how in (UNSHOWN, LEFT_OPEN) if counts[how])
    return [head, *(_finding(*f) for f in found)] if found else []


def _finding(how: str, item: dict, reason: str) -> str:
    title = (item.get("settle") or {}).get("title") or item.get("summary", "")
    line = f"- In {wording.where(item)}: {title.rstrip('.')} ({item['severity']}). {DID[how]}: {reason.rstrip('.')}."
    if not item.get("changes_delivery"):
        return line
    touched, accepted = str(item.get("touches") or ""), how == ACCEPTED
    if touched:
        return f"{line} {'This touches' if accepted else 'A fix would touch'} {touched.rstrip('.')}."
    return f"{line} {'This changes' if accepted else 'A fix would change'} what the story delivers."


# What the agent fixed can wait behind what it declined, left as it was, or never showed fixed.
def _marked(how: str, item: dict, reason: str) -> str:
    line = _finding(how, item, reason)
    return line if how == ACCEPTED else Kept(line)


def _for_the_eye(how: str, item: dict) -> bool:
    choice = item.get("changes_delivery") or (item.get("settle") or {}).get("product_choice")
    return how == DECLINED or item["severity"] != "P3" or bool(choice)


def _digest(records: list[Record], story: str) -> list[list[str]]:
    found = _settled(records, story)
    if not found:
        last = review.last(review.counted(records, f"{story}:branch")[0])
        clean = last is not None and not last.data.get("findings")
        return [[f"branch review: {screens.NOTHING}"]] if clean else []
    eye = [_marked(*f) for f in found if _for_the_eye(f[0], f[1])]
    nits = [how for how, item, _ in found if not _for_the_eye(how, item)]
    counts = ", ".join(f"{nits.count(how)} {how}" for how in (ACCEPTED, UNSHOWN, LEFT_OPEN) if how in nits)
    said = f"The agent settled {wording.count(len(nits), 'minor finding')}: {counts}. Ask to see them."
    return [*([[Kept(EYE), *eye]] if eye else []), *([[said]] if nits else [])]


# The captain's own copy can fail unseen, so only what the engine did, and stamped, is told.
def tuicr(line: str, key: str) -> tuple[str, ...]:
    said = terminal.settled(line)
    if said in (terminal.OPEN, terminal.PENDING):
        return ((OPENED if said == terminal.OPEN else PENDING).format(key=key, line=line),)
    return (f"Run this in a terminal tab: {line}", *([CLIPBOARD.format(key=key)] if said == terminal.COPY else []))
