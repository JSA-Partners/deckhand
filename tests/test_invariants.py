from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from deckhand import asks, checks, claims, features, invariants, queue, review, signoff
from deckhand.invariants import Entry
from deckhand.records import Record, iso
from deckhand.store.fake import FakeStore

FEATURE = "f1"
P1 = {
    "lens": "correctness",
    "severity": "P1",
    "path": "app.py",
    "line": 3,
    "summary": "An order is lost.",
    "fix": "Keep it.",
    "evidence": "app.py:3",
    "confidence": 0.9,
}


class Recording(FakeStore):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.log: list[tuple[str, Record]] = []

    def put_record(self, issue: str, record: Record) -> None:
        try:
            super().put_record(issue, record)
        finally:
            held = [r for r in self.records(issue) if (r.kind, r.subject) == (record.kind, record.subject)]
            if held and held[0] == record:
                self.log.append((issue, held[0]))

    def history(self, feature: str = FEATURE) -> dict[str, list[Entry]]:
        found: dict[str, list[Entry]] = {}
        for issue, record in self.log:
            found.setdefault(issue, []).append(Entry(feature, record))
        return found


def at(second: float) -> str:
    return iso(int(second * 1000))


def round_at(n: int, *items: dict, stage: str = "plan", head: str = "") -> Record:
    plan = review.RoundPlan(n, scoped=n > 1, base_hash=f"t{n - 1}" if n > 1 else "")
    found = review.parse_findings(json.dumps(list(items)))
    return review.round_record("s1", stage, plan, f"t{n}", found, head)


def proceed(round: Record) -> Record:
    return Record(
        review.CAP_DECISION, review.cap_subject(round), review.cap_version(round), "person:sess", {"answer": "Proceed"}
    )


def claim(by: str) -> Record:
    return Record(claims.KIND, "s1", by, claims.AUTHOR, {"by": by, "name": by, "branch": "b", "launch": "story"})


APPROVAL = Record(features.APPROVAL, FEATURE, "v1", "person:sess", {"answer": "Approve", "nonce": "n1", "by": "ann"})
START = Record(asks.HAND_START, "s1", "", "agent:hand", {"kind": queue.STORY_HAND, "session": "acme-1"})
CHECKS = Record(checks.KIND, "s1", "c1", "agent:checks", {"passed": True})
SIGN = Record(signoff.KIND, "s1", "c1:d", "person:sess", {"answer": signoff.SIGN, "nonce": "n2", "by": "ann"})
PLAN_ROUNDS = [round_at(n, P1) for n in (1, 2, 3)]


def clean() -> list[tuple[float, Record]]:
    return [
        (1, APPROVAL),
        (2, claim("ann")),
        (3, START),
        (4, PLAN_ROUNDS[0]),
        (5, PLAN_ROUNDS[1]),
        (6, PLAN_ROUNDS[2]),
        (7, proceed(PLAN_ROUNDS[2])),
        (8, round_at(4, P1)),
        (9, round_at(1, stage="branch", head="c1")),
        (10, CHECKS),
        (11, SIGN),
        (12, signoff.void_record("s1", replace(SIGN, at=at(11)), "head moved", signoff.HEAD_MOVED)),
    ]


def history(rows: list[tuple[float, Record]]) -> dict[str, list[Entry]]:
    return {"s1": [Entry(FEATURE, replace(record, at=at(second))) for second, record in sorted(rows)]}


def without(record: Record) -> Callable[[list], list]:
    return lambda rows: [(s, r) for s, r in rows if r != record]


BROKEN: dict[str, tuple[Callable[[list], list], str]] = {
    "ApprovedBeforeBuild": (
        lambda rows: [(20 if r == APPROVAL else s, r) for s, r in rows],
        f"s1: the story hand started at {at(3)} with no earlier person approval of feature f1",
    ),
    "ReadyOnlySignedReviewed": (without(CHECKS), "s1: signed off at c1 with no passing checks at c1 before it"),
    "PersonOnlyDecides": (
        lambda rows: [*rows, (13, Record(asks.ANSWER, "q-1", "v1", "agent:hand", {"answer": "Redis", "nonce": "n3"}))],
        "s1: question q-1 is a decision authored agent:hand",
    ),
    "RerunsConverge": (lambda rows: [*rows, (10.5, CHECKS)], "s1: checks s1 at version c1 is held twice"),
    "OneClaimWins": (
        lambda rows: [(s, replace(r, data={**r.data, "by": "carl"}) if r == SIGN else r) for s, r in rows],
        "s1: signed off by carl, who claimed it at no time before",
    ),
    "RoundsBounded": (
        without(proceed(PLAN_ROUNDS[2])),
        "s1: s1:plan round 4 makes 4 P1 rounds, past the cap of 3, with no proceed from the person",
    ),
}


def test_every_invariant_has_a_broken_history():
    assert set(BROKEN) == set(invariants.ALL)


@pytest.mark.parametrize("name", list(BROKEN))
def test_each_invariant_fails_on_a_broken_history(name: str):
    breaks, line = BROKEN[name]
    found = history(breaks(clean()))
    assert invariants.ALL[name](found) == [line]
    assert invariants.check(found) == [f"{name}: {line}"]


def test_a_clean_history_passes_every_invariant():
    assert invariants.check(history(clean())) == []


def test_a_story_with_no_claim_holds_one_claim_wins_vacuously():
    rows = [(s, r) for s, r in clean() if r.kind != claims.KIND]
    assert invariants.one_claim_wins(history(rows)) == []


def test_a_dumped_history_loads_back_with_its_feature_and_time():
    found = history(clean())
    text = invariants.dump(found)
    loaded = invariants.load(text)
    assert [(e.feature, e.record, e.record.at) for e in loaded["s1"]] == [
        (e.feature, e.record, e.record.at) for e in found["s1"]
    ]
    assert invariants.dump(loaded) == text
    broken = invariants.load(invariants.dump(history(BROKEN["OneClaimWins"][0](clean()))))
    assert invariants.check(broken) == [f"OneClaimWins: {BROKEN['OneClaimWins'][1]}"]


REPLAYS = sorted((Path(__file__).parent / "replays").glob("*.jsonl"))
REPLAYED = {name: holds for name, holds in invariants.ALL.items() if holds is not invariants.reruns_converge}


def test_there_is_a_replay():
    assert REPLAYS


@pytest.mark.parametrize("replay", REPLAYS, ids=lambda path: path.stem)
def test_every_replay_holds_every_invariant(replay: Path):
    found = invariants.load(replay.read_text())
    assert [f"{name}: {line}" for name, holds in REPLAYED.items() for line in holds(found)] == []


def test_a_broken_replay_fails():
    found = invariants.load(REPLAYS[0].read_text())
    issue, entry = next((i, e) for i, es in found.items() for e in es if e.record.kind == features.APPROVAL)
    found[issue].remove(entry)
    assert invariants.approved_before_build(found)


def settler(**data: str) -> Record:
    return Record(review.DECISION, "f-1", "v1", "agent:settler", {"answer": "Accept", "reason": "cheap"} | data)


def test_person_only_decides_allows_the_settler():
    assert invariants.person_only_decides(history([*clean(), (13, settler())])) == []


@pytest.mark.parametrize(
    "record",
    [settler(nonce="n3"), Record(review.DECISION, "f-1", "v1", "agent:review", {"answer": "Accept"})],
)
def test_person_only_decides_refuses_any_other_agent_finding_decision(record: Record):
    found = invariants.person_only_decides(history([*clean(), (13, record)]))
    assert found == [f"s1: finding f-1 is a decision authored {record.author}"]
