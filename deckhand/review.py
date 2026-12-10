from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace

from deckhand import groups, settle
from deckhand.records import Record, content_hash
from deckhand.step import Refusal

KIND = "review-round"
DECISION = "finding"
HAND_ACCEPT = "finding-accept"
PROPOSAL = "decline-proposal"
CAP_DECISION = "review-cap"
PROCEED, REWORK = "Proceed", "Rework"
DECLINE, ACCEPT = "Decline", "Accept"
PERSON = "person:"
CAP = 3
DOUBTFUL = 0.5
SEVERITIES = ("P1", "P2", "P3")
_TEXT = ("lens", "path", "summary", "fix", "evidence")
Place = Callable[[str], "tuple[str, str] | None"]


@dataclass(frozen=True)
class Finding:
    lens: str
    severity: str
    path: str
    line: int
    summary: str
    fix: str
    evidence: str
    confidence: float
    reason: str = ""
    changes_delivery: bool = False
    touches: str = ""
    repo: str = ""
    same_as: int | None = None
    settle: dict | None = None


def finding_id(finding: Finding, stage: str) -> str:
    parts = (stage, finding.lens, finding.path, str(finding.line), finding.summary)
    return content_hash("\0".join(parts))[:12]


@dataclass(frozen=True)
class RoundPlan:
    n: int
    scoped: bool
    base_hash: str
    carry: bool = False


@dataclass(frozen=True)
class Stop:
    reason: str


def _finding(index: int, item: object) -> Finding:
    def bad(field: str, rule: str) -> Refusal:
        return Refusal(f"finding {index}: {field} {rule}")

    if not isinstance(item, dict):
        raise Refusal(f"finding {index} is not an object")
    for field in _TEXT:
        if not isinstance(item.get(field), str):
            raise bad(field, "must be a string")
    if item.get("severity") not in SEVERITIES:
        raise bad("severity", "must be P1, P2 or P3")
    line = item.get("line")
    if not isinstance(line, int) or isinstance(line, bool) or line < 0:
        raise bad("line", "must be an integer of 0 or more")
    confidence = item.get("confidence")
    if not isinstance(confidence, (int, float)) or isinstance(confidence, bool) or not 0 <= confidence <= 1:
        raise bad("confidence", "must be a number from 0.0 to 1.0")
    reason, touches = item.get("reason", ""), item.get("touches", "")
    for field, value in (("reason", reason), ("touches", touches)):
        if not isinstance(value, str):
            raise bad(field, "must be a string")
    changes_delivery = item.get("changes_delivery", False)
    if not isinstance(changes_delivery, bool):
        raise bad("changes_delivery", "must be true or false")
    same_as = item.get("same_as")
    if same_as is not None and (not isinstance(same_as, int) or isinstance(same_as, bool) or not 0 <= same_as < index):
        raise bad("same_as", "must be the index of an earlier finding")
    if item.get("settle") is not None and not isinstance(item["settle"], dict):
        raise bad("settle", "must be an object")
    return Finding(
        **{field: item[field] for field in _TEXT},
        severity=item["severity"],
        line=line,
        confidence=float(confidence),
        reason=reason,
        changes_delivery=changes_delivery,
        touches=touches,
        same_as=same_as,
        settle=item.get("settle"),
    )


def _placed(index: int, finding: Finding, place: Place) -> Finding:
    found = place(finding.path)
    if found is None:
        raise Refusal(
            f"finding {index}: path {finding.path} is in no known clone, worktree or plan document;"
            " give a path relative to the repository root"
        )
    return replace(finding, repo=found[0], path=found[1])


def parse_findings(text: str, place: Place | None = None) -> list[Finding]:
    try:
        items = json.loads(text)
    except ValueError:
        raise Refusal("findings are not valid JSON") from None
    if not isinstance(items, list):
        raise Refusal("findings must be a JSON list")
    found = [_finding(index, item) for index, item in enumerate(items)]
    if place is not None:
        found = [_placed(index, finding, place) for index, finding in enumerate(found)]
    for index, finding in enumerate(found):
        head = found[finding.same_as] if finding.same_as is not None else finding
        if (head.repo, head.path) != (finding.repo, finding.path):
            raise Refusal(f"finding {index}: same_as {finding.same_as} names another file; group only one file")
    settle.check(found)
    return found


# The sort moves findings, so each same_as follows its finding to the new index.
def ordered(findings: list[Finding]) -> list[Finding]:
    order = sorted(range(len(findings)), key=lambda i: (findings[i].confidence < DOUBTFUL, -findings[i].confidence))
    moved = {old: new for new, old in enumerate(order)}
    return [replace(findings[i], same_as=moved.get(findings[i].same_as)) for i in order]


def _saved(finding: Finding, id: str, group: str) -> dict:
    kept = {k: v for k, v in asdict(finding).items() if k != "same_as" and (k != "settle" or v is not None)}
    return kept | {"id": id, "group": group}


def round_record(
    story: str,
    stage: str,
    plan: RoundPlan,
    target_hash: str,
    findings: list[Finding],
    head: str = "",
    carried: list[str] | None = None,
) -> Record:
    ids, roots, lead = [finding_id(f, stage) for f in findings], groups.roots_of(findings), groups.leads(findings)
    settles = {lead[n]: findings[n].settle for n in set(roots)}
    data = {
        "target_hash": target_hash,
        "findings": [_saved(replace(f, settle=settles.get(n)), ids[n], ids[lead[n]]) for n, f in enumerate(findings)],
        "scoped": plan.scoped,
        "base_hash": plan.base_hash,
    }
    if head:
        data["head"] = head
    if carried:
        data["carried"] = carried
    return Record(KIND, f"{story}:{stage}:{plan.n}", target_hash, "agent:review", data)


def round_number(record: Record) -> int:
    return int(record.subject.rsplit(":", 1)[1])


def rounds_of(records: list[Record], prefix: str) -> list[Record]:
    found = {r.subject: r for r in records if r.kind == KIND and r.subject.rsplit(":", 1)[0] == prefix}
    return sorted(found.values(), key=round_number)


def last(rounds: list[Record]) -> Record | None:
    return max(rounds, key=round_number) if rounds else None


def _now_p1(records: list[Record], finding: str) -> bool:
    found = locate(records, finding)
    head = found[1].get("group", finding) if found else ""
    return found is not None and any(f["id"] == head and f["severity"] == "P1" for f in found[0].data["findings"])


# Only the person's decision is final for a finding whose group is now a P1; the agent settles only P2 and P3.
def decisions(records: list[Record]) -> dict[str, Record]:
    by = (r for r in records if r.kind == DECISION and (r.author.startswith(PERSON) or r.author == settle.AUTHOR))
    found = {r.subject: r for r in by}
    return {id: r for id, r in found.items() if r.author != settle.AUTHOR or not _now_p1(records, id)}


def decided(records: list[Record]) -> dict[str, str]:
    return {id: r.data.get("answer") for id, r in decisions(records).items()}


def declined(records: list[Record]) -> set[str]:
    return {id for id, answer in decided(records).items() if answer == DECLINE}


# Only the person declines a P1, so an agent's decline of a P2 never excuses the same finding raised as a P1.
def person_declined(records: list[Record]) -> set[str]:
    return declined([r for r in records if r.author.startswith(PERSON)])


def accepted(records: list[Record]) -> set[str]:
    by_person = {id for id, answer in decided(records).items() if answer == ACCEPT}
    return by_person | {r.subject for r in records if r.kind == HAND_ACCEPT}


def _fixed(rounds: list[Record], id: str) -> bool:
    raised = max(n for n, round in enumerate(rounds) if any(f["id"] == id for f in round.data["findings"]))
    later = rounds[raised + 1 :]
    return any(not round.data["scoped"] or id in round.data.get("carried", []) for round in later)


def _unfixed(records: list[Record], prefix: str) -> list[dict]:
    answers = decided(records)
    rounds = rounds_of(records, prefix)
    settled = waived(records, prefix) | {id for id, r in decisions(records).items() if r.data.get("left_unfixed")}
    found: dict[str, dict] = {}
    for round in rounds:
        for item in round.data["findings"]:
            id = item["id"]
            if answers.get(id) == ACCEPT and id not in found and id not in settled and not _fixed(rounds, id):
                found[id] = item
    return list(found.values())


def unfixed(records: list[Record]) -> list[dict]:
    prefixes = dict.fromkeys(r.subject.rsplit(":", 1)[0] for r in records if r.kind == KIND)
    return [item for prefix in prefixes for item in _unfixed(records, prefix)]


def carried(records: list[Record], prefix: str) -> list[dict]:
    held = last(counted(records, prefix)[0])
    p1 = open_p1(held, excused(records, prefix)) if held else []
    ids = {f["id"] for f in p1}
    return p1 + [f for f in _unfixed(records, prefix) if f["id"] not in ids]


def accept_record(finding: str, version: str) -> Record:
    return Record(HAND_ACCEPT, finding, version, "agent:review", {"answer": ACCEPT})


def locate(records: list[Record], finding: str) -> tuple[Record, dict] | None:
    prefixes = sorted({r.subject.rsplit(":", 1)[0] for r in records if r.kind == KIND})
    for prefix in prefixes:
        for round in reversed(rounds_of(records, prefix)):
            for item in round.data["findings"]:
                if item["id"] == finding:
                    return round, item
    return None


# A re-reported finding names its file relative to the root, so the repository is the one it was saved with.
def saved_repos(findings: list[Finding], records: list[Record], stage: str) -> list[Finding]:
    found = [(f, locate(records, finding_id(f, stage))) for f in findings]
    return [replace(f, repo=held[1]["repo"]) if held and held[1].get("repo") else f for f, held in found]


def group(records: list[Record], finding: str) -> list[str]:
    found = locate(records, finding)
    if found is None:
        return [finding]
    head = found[1].get("group", finding)
    members = [item["id"] for item in found[0].data["findings"] if item.get("group", item["id"]) == head]
    return sorted(members, key=lambda id: id != head)


# A proposal on a finding later grouped under another head is the head's to answer.
def proposed_heads(records: list[Record]) -> set[str]:
    return {group(records, r.subject)[0] for r in records if r.kind == PROPOSAL}


def open_findings(record: Record, declined: set[str]) -> list[dict]:
    return [f for f in record.data["findings"] if f["id"] not in declined]


def open_p1(record: Record, declined: set[str]) -> list[dict]:
    return [f for f in open_findings(record, declined) if f["severity"] == "P1"]


def carry_record(story: str, stage: str, plan: RoundPlan, last: Record, head: str, target_hash: str = "") -> Record:
    target = target_hash or last.data["target_hash"]
    base = last.data["target_hash"]
    data = {"target_hash": target, "findings": last.data["findings"], "scoped": True, "base_hash": base}
    data |= {"head": head, "carry": True}
    return Record(KIND, f"{story}:{stage}:{plan.n}", target, "agent:review", data)


# A sync alone changes the whole diff and leaves the story's own change empty.
def carry_when_empty(plan: RoundPlan, scoped_diff: str | None) -> RoundPlan:
    return replace(plan, carry=True) if plan.scoped and scoped_diff == "" else plan


def p1_rounds(rounds: list[Record], excused: set[str], since: int = 0) -> int:
    return sum(round_number(r) > since and not r.data.get("carry") and bool(open_p1(r, excused)) for r in rounds)


def next_round(
    rounds: list[Record], target_hash: str, excused: set[str], head: str = "", since: int = 0
) -> RoundPlan | Stop:
    latest = last(rounds)
    if latest is None:
        return RoundPlan(1, scoped=False, base_hash="")
    if at_cap(rounds, excused, since):
        return Stop("cap")
    moved = bool(head and latest.data.get("head") and latest.data["head"] != head)
    if latest.data["target_hash"] == target_hash and not moved:
        if open_p1(latest, excused):
            return Stop("unchanged")
        return Stop("settled") if final(rounds, excused) else Stop("clean")
    if latest.data["target_hash"] == target_hash:
        return RoundPlan(len(rounds) + 1, scoped=True, base_hash=target_hash, carry=True)
    return RoundPlan(len(rounds) + 1, scoped=True, base_hash=latest.data["target_hash"])


# Past the cap with no P1 open, a round's P2 and P3 accepts are left for sign-off instead of fixed.
def final(rounds: list[Record], excused: set[str]) -> bool:
    latest = last(rounds)
    return latest is not None and len(rounds) >= CAP and not open_p1(latest, excused)


def reviewed(record: Record) -> str:
    return record.data.get("head") or record.data["target_hash"]


def cap_version(round: Record) -> str:
    return f"{round.subject}:{reviewed(round)}"


def _cap_cut(record: Record) -> int:
    try:
        return int(record.version.split(":")[2])
    except (IndexError, ValueError):
        return 0


# Each cap answer is its own record, named by the round it was given at.
def cap_subject(round: Record) -> str:
    return round.subject


def cap_prefix(subject: str) -> str:
    return subject.rpartition(":")[0]


def cap_answers(records: list[Record], prefix: str) -> list[Record]:
    return [
        r for r in records if r.kind == CAP_DECISION and cap_prefix(r.subject) == prefix and r.author.startswith(PERSON)
    ]


def _cap_answers(records: list[Record], prefix: str, answer: str) -> list[Record]:
    return [r for r in cap_answers(records, prefix) if r.data.get("answer") == answer]


def counted(records: list[Record], prefix: str) -> tuple[list[Record], int]:
    rounds = rounds_of(records, prefix)
    cut = max(map(_cap_cut, _cap_answers(records, prefix, REWORK)), default=0)
    return [r for r in rounds if round_number(r) > cut], cut


def waived(records: list[Record], prefix: str) -> set[str]:
    pinned = {r.version for r in _cap_answers(records, prefix, PROCEED)}
    rounds = [r for r in counted(records, prefix)[0] if cap_version(r) in pinned]
    return {f["id"] for r in rounds for f in open_p1(r, person_declined(records))}


def waived_anywhere(records: list[Record]) -> set[str]:
    prefixes = dict.fromkeys(r.subject.rsplit(":", 1)[0] for r in records if r.kind == KIND)
    return {id for prefix in prefixes for id in waived(records, prefix)}


def excused(records: list[Record], prefix: str) -> set[str]:
    return person_declined(records) | waived(records, prefix)


def proceeded(records: list[Record], prefix: str) -> int:
    return max(map(_cap_cut, _cap_answers(records, prefix, PROCEED)), default=0)


def at_cap(rounds: list[Record], excused: set[str], since: int = 0) -> bool:
    latest = last(rounds)
    return latest is not None and bool(open_p1(latest, excused)) and p1_rounds(rounds, excused, since) >= CAP


def cleared(records: list[Record], story: str, stage: str, at: str) -> bool:
    prefix = f"{story}:{stage}"
    latest = last(counted(records, prefix)[0])
    return latest is not None and reviewed(latest) == at and not open_p1(latest, excused(records, prefix))
