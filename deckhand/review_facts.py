from __future__ import annotations

from collections.abc import Collection

from deckhand import review, settle

STOPS = {
    "unchanged": "the target is unchanged since the last round; nothing to review",
    "clean": "the last round holds no accepted P1; the review is done",
    "cap": f"{review.CAP} rounds left a P1 open; the person decides whether to proceed or rework",
    "proceeded": "the person chose Proceed at the cap and no other P1 is open; the review is done",
    "settled": "rounds past the cap with no P1 are final; P2 and P3 accepts are left open for sign-off",
    "checks": "checks have not passed at this commit; run them first",
    "carry": "the story's own change is unchanged at a new head; record apply round --target HASH with no"
    " --findings, which carries the last round forward without reviewers",
}


def status(
    item: dict, declined: set[str], waived: set[str], accepted: set[str], by_agent: set[str], left: Collection[str] = ()
) -> str:
    if item["id"] in declined:
        return "declined by the agent" if item["id"] in by_agent else "declined by the person"
    if item["id"] in waived:
        return "waived by the person"
    if item["id"] in left:
        return "accepted, left for sign-off"
    return "accepted" if item["id"] in accepted else "open"


def _line(item: dict) -> str:
    flag = ", changes delivery" if item.get("changes_delivery") else ""
    return f"- {item['severity']} {item['id']} {item['lens']} {item['path']}:{item['line']} {item['summary']}" + (
        f" ({item['status']}{flag})"
    )


def lines(facts: dict) -> list[str]:
    head = f"review {facts['subject']} {facts['stage']}"
    found = []
    if facts["stop"]:
        found.append(f"{head}: stop, {facts['stop']}: {STOPS[facts['stop']]}")
        found.append(f"target_hash: {facts['target_hash']}")
    else:
        scope = "scoped to the revision" if facts["scoped"] else "the whole target"
        found += [f"{head}: round {facts['round']}, {scope}", f"target_hash: {facts['target_hash']}", "lenses:"]
        found += [f"- {lens['name']}: {lens['path']}" for lens in facts["lenses"]]
        if facts["target"]:
            found.append(f"target: {facts['target']}")
        if facts["spec"]:
            found.append(f"spec: {facts['spec']}")
        found += ["confidence adds, on each finding whose same_as is null:", *settle.shape_lines()]
    if facts["carried"]:
        found.append("open P1s and accepted findings not yet fixed; re-report each the diff does not fix, with the")
        found.append("same lens, path, line and summary so the id is kept:")
        found += [f"- {i['id']} {i['lens']} {i['path']}:{i['line']} {i['summary']}" for i in facts["carried"]]
    if facts["note"]:
        found.append(f"note: {facts['note']}")
    if facts["diff"] is not None:
        found += ["diff:", facts["diff"].removesuffix("\n")]
    last = facts["last_round"]
    if last is None:
        return found
    found.append(f"last round {last['n']}:")
    sure = [f for f in last["findings"] if f["confidence"] >= review.DOUBTFUL]
    doubtful = [f for f in last["findings"] if f["confidence"] < review.DOUBTFUL]
    if not last["findings"]:
        found.append("Nothing found.")
    found += [_line(item) for item in sure]
    if doubtful:
        found += ["doubtful:", *(_line(item) for item in doubtful)]
    return found
