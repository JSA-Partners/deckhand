from __future__ import annotations

import importlib.util
import json
import re
import sqlite3
from pathlib import Path

import pytest

from deckhand import (
    asks,
    checks,
    claims,
    clock,
    close,
    crew,
    deadline,
    features,
    invariants,
    learning,
    queue,
    review,
    signoff,
    status,
    versions,
)
from deckhand.records import Record, iso
from deckhand.store import shared
from deckhand.store.cache import SharedCache
from deckhand.store.local import LocalRecords, connect
from deckhand.store.state import LocalState
from tests.conftest import ROOT
from tests.test_status import AT, FACTS

_found = importlib.util.spec_from_file_location("replay", ROOT / "spec" / "replay.py")
assert _found is not None and _found.loader is not None
replay = importlib.util.module_from_spec(_found)
_found.loader.exec_module(replay)

ISSUE = "0b6c8a52-1111-4222-8333-444455556666"
FEATURE = "7d2e9f10-aaaa-4bbb-8ccc-dddddddddddd"
OTHER = "3c1b2a09-eeee-4fff-8aaa-bbbbbbbbbbbb"
SETTINGS = "9f8e7d6c-2222-4333-8444-555566667777"
STORY = "1a2b3c4d-5555-4666-8777-888899990000"
WRITER = "5e4d3c2b-1234-4567-89ab-cdef01234567"
TEAMMATE = "6f5e4d3c-2345-4678-9abc-def012345678"
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}")


def at(second: int) -> str:
    return iso(second * 1000)


def put(path: Path, *rows: tuple[int, Record], issue: str = ISSUE) -> Path:
    connect(path).close()
    db = sqlite3.connect(path)
    with db:
        for second, record in rows:
            values = (issue, record.kind, record.subject, record.to_json(), at(second))
            db.execute("INSERT INTO records (issue, kind, subject, body, written) VALUES (?, ?, ?, ?, ?)", values)
    db.close()
    return path


def exported(path: Path, *given: str) -> list[dict]:
    out = path.with_suffix(".jsonl")
    pairs = [arg for pair in given or (f"{ISSUE}={FEATURE}",) for arg in ("--feature", pair)]
    assert replay.main([str(path), str(out), *pairs]) == 0
    return [json.loads(line) for line in out.read_text().splitlines()]


def round_record(n: int, findings: list[dict], **data: object) -> Record:
    body = {"target_hash": f"t{n}", "findings": findings, "base_hash": "", "scoped": False, **data}
    return Record(review.KIND, f"{ISSUE}:branch:{n}", f"t{n}", "agent:review", body)


def sign(answer: str) -> Record:
    return Record(signoff.KIND, ISSUE, "c1:d1", "person:sess", {"answer": answer, "nonce": "ab12cd34", "by": WRITER})


def test_a_free_text_answer_becomes_true(tmp_path: Path):
    assert exported(put(tmp_path / "a.db", (1, sign("Ship it, Ann"))))[0]["data"]["answer"] is True
    assert exported(put(tmp_path / "b.db", (1, sign(signoff.SIGN))))[0]["data"]["answer"] == signoff.SIGN


def test_a_flag_is_kept_only_when_it_is_a_bool(tmp_path: Path):
    path = put(
        tmp_path / "a.db",
        (1, Record(checks.KIND, ISSUE, "c1", "agent:checks", {"passed": "yes"})),
        (2, round_record(1, [], carry=True)),
        (3, round_record(2, [], carry="1")),
    )
    assert [row["data"].get("passed", row["data"].get("carry")) for row in exported(path)] == [None, True, None]


def test_a_hand_kind_is_kept_only_when_known(tmp_path: Path):
    start = Record(asks.HAND_START, ISSUE, "v1", "agent:hand", {"kind": queue.STORY_HAND})
    odd = Record(asks.HAND_START, ISSUE, "v2", "agent:hand", {"kind": "acme-secret"})
    path = put(tmp_path / "a.db", (1, start))
    assert exported(path)[0]["data"] == {"kind": queue.STORY_HAND}
    assert exported(put(tmp_path / "b.db", (1, odd)))[0]["data"] == {}


def test_an_author_that_is_no_person_or_named_agent_refuses(tmp_path: Path):
    path = put(tmp_path / "a.db", (1, Record(checks.KIND, ISSUE, "c1", "ann@acme.test", {"passed": True})))
    with pytest.raises(SystemExit) as refused:
        exported(path)
    assert str(refused.value) == "replay: a checks record has an author that is neither a person nor a named agent"


def test_an_unknown_severity_is_dropped(tmp_path: Path):
    path = put(tmp_path / "a.db", (1, round_record(1, [{"id": "f1", "severity": "P1"}, {"id": "f2", "severity": "x"}])))
    assert exported(path)[0]["data"]["findings"] == [{"id": "finding-1", "severity": "P1"}, {"id": "finding-2"}]


def test_an_unlisted_kind_with_a_nonce_is_left_out(tmp_path: Path):
    void = Record(signoff.VOID, f"{ISSUE}:ab12cd34", "c1", "agent:merge", {"nonce": "ab12cd34"})
    path = put(tmp_path / "a.db", (1, void), (2, sign(signoff.SIGN)))
    assert [row["kind"] for row in exported(path)] == [signoff.KIND]


def snapshot_of(path: Path, *records: Record, issue: str = ISSUE) -> None:
    held = [shared.Shared(f"att-{issue}", issue, record, n, WRITER) for n, record in enumerate(records, 1)]
    metadata = shared.snapshot(held, WRITER, at(9), "tok-1")
    attachment = {"id": f"att-{issue}", "creator": WRITER, "url": "https://linear.invalid/a", "metadata": metadata}
    SharedCache(path).absorb(issue, [attachment])


def test_a_schema_6_database_replays_its_shared_records_in_order(tmp_path: Path):
    path = tmp_path / "state.db"
    stamps = iter([at(2), at(4)])
    local = LocalRecords(path, now=lambda: next(stamps))
    local.put_record(ISSUE, Record(asks.HAND_START, ISSUE, "v1", "agent:hand", {"kind": queue.STORY_HAND}))
    local.put_record(ISSUE, Record(checks.KIND, ISSUE, "c1", "agent:checks", {"passed": True}))
    approval = Record(features.APPROVAL, FEATURE, "a1", "person:sess", {"answer": "Approve", "by": WRITER}, at(1))
    snapshot_of(path, approval, Record(**{**vars(sign(signoff.SIGN)), "at": at(5)}))
    text = path.with_suffix(".jsonl")
    assert replay.main([str(path), str(text)]) == 0
    rows = [json.loads(line) for line in text.read_text().splitlines()]
    assert [(row["kind"], row["subject"], row["at"]) for row in rows] == [
        (features.APPROVAL, "feature-1", at(1)),
        (asks.HAND_START, "issue-1", at(2)),
        (checks.KIND, "issue-1", at(4)),
        (signoff.KIND, "issue-1", at(5)),
    ]
    assert not UUID.search(text.read_text())


def test_a_record_held_locally_and_shared_is_replayed_once_from_shared(tmp_path: Path):
    path = put(tmp_path / "state.db", (3, sign(signoff.NOT_YET)))
    snapshot_of(path, Record(**{**vars(sign(signoff.SIGN)), "at": at(5)}))
    rows = exported(path)
    assert [(row["kind"], row["data"]["answer"], row["at"]) for row in rows] == [(signoff.KIND, signoff.SIGN, at(5))]


def answer(kind: str, subject: str, label: str, version: str = "v1") -> Record:
    return Record(kind, subject, version, "person:sess", {"answer": label, "nonce": "ab12cd34", "by": WRITER})


def approval(feature: str, *stories: str) -> Record:
    data = {"answer": "Approve", "by": WRITER, versions.STORIES: {story: {} for story in stories}}
    return Record(features.APPROVAL, feature, "a1", "person:sess", data)


def test_each_feature_answer_on_one_issue_takes_the_feature_it_names(tmp_path: Path):
    path = put(
        tmp_path / "state.db",
        (1, answer(clock.BUDGET, FEATURE, clock.OPTIONS[0])),
        (2, answer(deadline.KIND, OTHER, deadline.CUT)),
        (3, answer(close.KIND, close.subject(FEATURE, WRITER), close.DONE)),
        (4, answer(close.OFFER, "lens:correctness", close.MAKE, OTHER)),
        issue=SETTINGS,
    )
    rows = exported(path, f"{SETTINGS}=nowhere")
    assert [(row["kind"], row["feature"]) for row in rows] == [
        (clock.BUDGET, "feature-1"),
        (deadline.KIND, "feature-2"),
        (close.KIND, "feature-1"),
        (close.OFFER, "feature-2"),
    ]


def test_a_record_that_names_its_feature_overrides_the_given_one(tmp_path: Path):
    path = put(tmp_path / "state.db", (1, approval(OTHER)), (2, sign(signoff.SIGN)))
    rows = exported(path)
    assert [(row["kind"], row["feature"]) for row in rows] == [
        (features.APPROVAL, "feature-1"),
        (signoff.KIND, "feature-2"),
    ]


def test_a_story_an_approval_names_takes_its_feature(tmp_path: Path):
    path = put(tmp_path / "state.db", (1, approval(FEATURE, STORY)), (2, approval(OTHER)))
    put(path, (3, sign(signoff.SIGN)), issue=STORY)
    out = path.with_suffix(".jsonl")
    assert replay.main([str(path), str(out)]) == 0
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert [(row["issue"], row["kind"], row["feature"]) for row in rows] == [
        ("issue-1", features.APPROVAL, "feature-1"),
        ("issue-1", features.APPROVAL, "feature-2"),
        ("issue-2", signoff.KIND, "feature-1"),
    ]


def test_an_issue_that_names_no_feature_among_several_refuses(tmp_path: Path):
    path = put(tmp_path / "state.db", (1, approval(FEATURE)), (2, approval(OTHER)))
    put(path, (3, sign(signoff.SIGN)), issue=STORY)
    with pytest.raises(SystemExit) as refused:
        replay.main([str(path), str(path.with_suffix(".jsonl"))])
    assert str(refused.value) == f"replay: issue {STORY} names 0 features; pass --feature {STORY}=FEATURE"


def test_a_story_this_state_did_not_build_is_left_out_but_its_approval_kept(tmp_path: Path, capsys):
    path = tmp_path / "state.db"
    local = LocalRecords(path, now=lambda: at(3))
    local.put_record(ISSUE, Record(asks.HAND_START, ISSUE, "v1", "agent:hand", {"kind": queue.STORY_HAND}))
    claim = Record(claims.KIND, STORY, WRITER, "agent:engine", {"by": WRITER}, at(1))
    signed = Record(**{**vars(sign(signoff.SIGN)), "subject": STORY, "at": at(4)})
    snapshot_of(path, claim, Record(**{**vars(approval(FEATURE)), "at": at(2)}), signed, issue=STORY)
    out = path.with_suffix(".jsonl")
    assert replay.main([str(path), str(out)]) == 0
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    kept = [("issue-1", features.APPROVAL), ("issue-2", asks.HAND_START)]
    assert [(row["issue"], row["kind"]) for row in rows] == kept
    assert capsys.readouterr().err == "replay: left out 1 story with no hand-start or checks in this state\n"


@pytest.mark.parametrize("built", [asks.HAND_START, checks.KIND])
def test_a_claimed_story_this_state_built_is_kept_with_every_record(tmp_path: Path, built: str, capsys):
    path = tmp_path / "state.db"
    LocalRecords(path, now=lambda: at(3)).put_record(STORY, Record(built, STORY, "v1", "agent:hand", {}))
    claim = Record(claims.KIND, STORY, WRITER, "agent:engine", {"by": WRITER}, at(1))
    signed = Record(**{**vars(sign(signoff.SIGN)), "subject": STORY, "at": at(4)})
    snapshot_of(path, claim, Record(**{**vars(approval(FEATURE)), "at": at(2)}), signed, issue=STORY)
    out = path.with_suffix(".jsonl")
    assert replay.main([str(path), str(out)]) == 0
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert [row["kind"] for row in rows] == [claims.KIND, features.APPROVAL, built, signoff.KIND]
    assert capsys.readouterr().err == ""


def signed_by_writer(path: Path, operator: str) -> dict[str, list[invariants.Entry]]:
    LocalRecords(path, now=lambda: at(3)).put_record(STORY, Record(asks.HAND_START, STORY, "v1", "agent:hand", {}))
    with LocalState(path) as rows:
        status.put(rows, status.snapshot(AT, "ACME", FACTS | {"me": operator}, [], []))
    claim = Record(claims.KIND, STORY, WRITER, "agent:engine", {"by": WRITER}, at(1))
    signed = Record(**{**vars(sign(signoff.SIGN)), "subject": STORY, "at": at(4)})
    snapshot_of(path, claim, Record(**{**vars(approval(FEATURE)), "at": at(2)}), signed, issue=STORY)
    out = path.with_suffix(".jsonl")
    assert replay.main([str(path), str(out)]) == 0
    return invariants.load(out.read_text())


def test_a_teammates_sign_off_needs_no_checks_or_review_in_this_state(tmp_path: Path):
    assert invariants.ready_only_signed_reviewed(signed_by_writer(tmp_path / "state.db", TEAMMATE)) == []


def test_an_own_sign_off_with_no_checks_or_review_in_this_state_fails(tmp_path: Path):
    assert invariants.ready_only_signed_reviewed(signed_by_writer(tmp_path / "state.db", WRITER)) == [
        "issue-1: signed off at ref-4 with no passing checks at ref-4 before it",
        "issue-1: signed off at ref-4 with no review round of ref-4 before it",
    ]


def test_a_story_that_names_no_feature_refuses_when_the_one_feature_is_not_approved(tmp_path: Path):
    path = put(tmp_path / "state.db", (1, answer(clock.BUDGET, FEATURE, clock.OPTIONS[0])), issue=SETTINGS)
    put(path, (2, sign(signoff.SIGN)), issue=STORY)
    with pytest.raises(SystemExit) as refused:
        replay.main([str(path), str(path.with_suffix(".jsonl"))])
    assert str(refused.value) == f"replay: issue {STORY} names 0 features; pass --feature {STORY}=FEATURE"


def test_a_crew_join_takes_the_feature_its_subject_names(tmp_path: Path):
    join = answer(crew.JOIN, f"{OTHER}:{WRITER}", crew.OPTIONS[0])
    rows = exported(put(tmp_path / "state.db", (1, approval(FEATURE)), (2, join)))
    assert [(row["kind"], row["feature"]) for row in rows] == [
        (features.APPROVAL, "feature-1"),
        (crew.JOIN, "feature-2"),
    ]


def timed(nonce: str, kind: str, subject: str, label: str, recorded: bool = True) -> Record:
    data = {"kind": kind, "subject": subject, "project": FEATURE, "answer": label, "recorded": recorded, "by": WRITER}
    return Record(learning.QUEUE_TIME, nonce, "a0", "person:first", data)


def reapproved(path: Path, *extra: tuple[int, Record]) -> Path:
    start = Record(asks.HAND_START, ISSUE, "v1", "agent:hand", {"kind": queue.STORY_HAND})
    later = Record(features.APPROVAL, FEATURE, "a1", "person:sess", {"answer": "Approve", "nonce": "n2", "by": WRITER})
    return put(path, *extra, (3, start), (5, later), (6, timed("n2", features.APPROVAL, FEATURE, "Approve")))


def test_an_approval_a_later_one_replaced_is_rebuilt_from_its_queue_record(tmp_path: Path):
    path = reapproved(tmp_path / "state.db", (2, timed("n1", features.APPROVAL, FEATURE, "Approve")))
    rows = exported(path)
    found = [(row["at"], row["author"], row["data"]) for row in rows if row["kind"] == features.APPROVAL]
    held = {"answer": "Approve", "by": "person-1", "nonce": True}
    assert found == [(at(2), "person:", held), (at(5), "person:", held)]
    assert invariants.approved_before_build(invariants.load(path.with_suffix(".jsonl").read_text())) == []


@pytest.mark.parametrize(
    "extra",
    [
        (2, timed("n1", features.APPROVAL, FEATURE, learning.OWN_WORDS, recorded=False)),
        (2, timed("n1", features.APPROVAL, OTHER, "Approve")),
        (7, timed("n3", features.APPROVAL, FEATURE, "Approve")),
        (2, Record(**{**vars(timed("n1", features.APPROVAL, FEATURE, "Approve")), "author": "agent:hand"})),
    ],
    ids=["not-recorded", "no-held-approval", "after-the-held-one", "not-a-person"],
)
def test_a_queue_record_that_is_no_replaced_approval_rebuilds_nothing(tmp_path: Path, extra: tuple[int, Record]):
    rows = exported(reapproved(tmp_path / "with.db", extra))
    assert rows == exported(reapproved(tmp_path / "without.db"))
    assert invariants.approved_before_build(invariants.load((tmp_path / "with.jsonl").read_text()))
