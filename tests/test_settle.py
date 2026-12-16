from __future__ import annotations

import json

import pytest

from deckhand import asks, learning, review, review_gaps, settle
from deckhand.records import Record
from deckhand.review import RoundPlan
from deckhand.step import Refusal

PREFIX = "s1:branch"


def settled(answer: str = "Accept", **over: object) -> dict:
    found = {"answer": answer, "plannable": False, "product_choice": False, "title": "Empty cart", "reason": "cheap"}
    return found | over


def raw(**over: object) -> dict:
    item = {
        "lens": "correctness",
        "severity": "P3",
        "path": "app.py",
        "line": 3,
        "summary": "A step contradicts a criterion.",
        "fix": "Reorder the steps.",
        "evidence": "app.py:3",
        "confidence": 0.9,
    }
    found = item | over
    if found.get("same_as") is None and "settle" not in over:
        found["settle"] = settled()
    return found


def parsed(*items: dict) -> list[review.Finding]:
    return review.parse_findings(json.dumps(list(items)))


def round_of(n: int, *items: dict, target: str = "", stage: str = "branch") -> Record:
    plan = RoundPlan(n, scoped=n > 1, base_hash=f"t{n - 1}" if n > 1 else "")
    found = review.ordered(parsed(*items))
    return review.round_record("s1", stage, plan, target or f"t{n}", found, f"h{n}")


def written(*rounds: Record) -> list[Record]:
    return settle.records(list(rounds), PREFIX, rounds[-1], "ann")


def test_a_p3_settled_at_round_save_is_a_decision_with_no_nonce():
    found = written(round_of(1, raw()))
    assert [(r.kind, r.author, "nonce" in r.data) for r in found[:1]] == [("finding", "agent:settler", False)]
    assert found[0].data == {"answer": "Accept", "reason": "cheap", "by": "ann"}


def test_a_p2_head_without_settle_refuses_the_round():
    items = [raw(), raw(summary="b"), raw(severity="P2", summary="c", settle=None)]
    with pytest.raises(Refusal) as refusal:
        parsed(*items)
    assert str(refusal.value).startswith("finding 2 ")


def test_a_p1_head_may_leave_settle_out():
    assert parsed(raw(severity="P1", settle=None))[0].settle is None


def test_a_settle_on_a_grouped_member_is_refused():
    with pytest.raises(Refusal) as refusal:
        parsed(raw(), raw(lens="security", same_as=0, settle=settled()))
    assert str(refusal.value).startswith("finding 1")


def test_a_settle_title_over_40_is_refused_naming_its_length():
    with pytest.raises(Refusal) as refusal:
        parsed(raw(settle=settled(title="x" * 52)))
    assert str(refusal.value) == "finding 0 title is 52 characters; at most 40"


def test_a_settle_reason_over_100_is_refused_naming_its_length():
    with pytest.raises(Refusal) as refusal:
        parsed(raw(settle=settled(reason="x" * 101)))
    assert str(refusal.value) == "finding 0 reason is 101 characters; at most 100"


@pytest.mark.parametrize(
    "bad",
    [settled("Maybe"), settled(plannable="yes"), settled(product_choice=1), {"answer": "Accept"}],
)
def test_a_malformed_settle_is_refused(bad: dict):
    with pytest.raises(Refusal) as refusal:
        parsed(raw(settle=bad))
    assert str(refusal.value).startswith("finding 0")


def test_a_declined_p1_is_proposed_to_the_person_at_every_stage():
    for stage in ("branch", "feature"):
        held = round_of(1, raw(severity="P1", settle=settled("Decline")), stage=stage)
        found = settle.records([held], f"s1:{stage}", held, "ann")
        assert [(r.kind, r.author) for r in found] == [
            (asks.PROPOSAL, "agent:review"),
            (learning.PLANNABLE, settle.AUTHOR),
        ]
        assert review.decided([held, *found]) == {}


def test_a_declined_p2_that_is_a_product_choice_is_settled_by_the_agent():
    held = round_of(1, raw(severity="P2", settle=settled("Decline", product_choice=True)))
    found = written(held)
    assert [(r.kind, r.author) for r in found] == [
        (review.DECISION, settle.AUTHOR),
        (learning.PLANNABLE, settle.AUTHOR),
    ]


@pytest.mark.parametrize("severity", ["P1", "P2"])
def test_an_accept_that_changes_the_contract_is_asked_of_a_story_and_never_of_a_feature(severity: str):
    choice = raw(severity=severity, changes_delivery=True, settle=settled(product_choice=True))
    story, feature = round_of(1, choice), round_of(1, choice, stage="feature")
    assert [r.kind for r in written(story)] == [asks.PROPOSAL, learning.PLANNABLE]
    found = settle.records([feature], "s1:feature", feature, "ann")
    assert asks.PROPOSAL not in {r.kind for r in found}
    assert not any(r.author.startswith(review.PERSON) for r in found)
    assert review_gaps.undecided_delivery([feature, *found], "s1", "feature") == []
    assert len(review.open_p1(feature, review.excused([feature, *found], "s1:feature"))) == (severity == "P1")


def test_a_p1_fix_within_the_contract_waits_for_no_one():
    held = round_of(1, raw(severity="P1", changes_delivery=True))
    records = [held, *written(held)]
    assert review_gaps.delivery_gaps(records, "s1", "branch", "S-1") == []
    found = asks.resolutions(records, PREFIX, [held.data["findings"][0]["id"]], [], "", "S-1 branch", "S-1")
    assert [(r.kind, r.author) for r in found] == [(review.HAND_ACCEPT, "agent:review")]


def test_a_p3_product_choice_is_refused():
    with pytest.raises(Refusal) as refusal:
        parsed(raw(changes_delivery=True, settle=settled(product_choice=True)))
    assert str(refusal.value).startswith("finding 0: a P3 is never a product choice")


def test_a_p3_grouped_under_a_p2_may_be_a_product_choice():
    choice = settled(product_choice=True)
    assert parsed(raw(settle=choice), raw(severity="P2", lens="security", same_as=0))[0].settle == choice


def test_a_p3_that_changes_delivery_is_decided_by_the_agent_and_never_reaches_the_person():
    held = round_of(1, raw(changes_delivery=True, touches="Contract: says Failed"))
    found = written(held)
    assert [r.kind for r in found] == [review.DECISION, learning.PLANNABLE]
    assert {r.author for r in found} == {settle.AUTHOR}
    assert asks.open_proposals([held, *found]) == []
    assert review_gaps.undecided_delivery([held, *found], "s1", "branch") == []


def test_settle_stays_with_its_finding_after_the_confidence_order():
    low, high = raw(confidence=0.2, settle=settled("Decline")), raw(summary="sure", settle=settled())
    held = round_of(1, low, high)
    by_id = {f["id"]: f for f in held.data["findings"]}
    low_id = review.finding_id(parsed(low)[0], "branch")
    assert by_id[low_id]["settle"]["answer"] == "Decline"


def test_a_grouped_p2_is_decided_for_every_member():
    held = round_of(1, raw(severity="P2"), raw(severity="P2", lens="security", same_as=0))
    found = [r for r in written(held) if r.kind == review.DECISION]
    assert sorted(r.subject for r in found) == sorted(f["id"] for f in held.data["findings"])


def test_a_product_choice_becomes_a_proposal_for_the_person():
    held = round_of(1, raw(severity="P1", settle=settled("Decline", product_choice=True, title="Keep English")))
    found = written(held)
    assert [r.kind for r in found] == [asks.PROPOSAL, learning.PLANNABLE]
    assert found[0].data == {"reason": "cheap", "answer": "Decline", "title": "Keep English"}
    assert review.decided([held, *found]) == {}


def test_a_p1_that_is_no_product_choice_writes_only_its_mark():
    found = written(round_of(1, raw(severity="P1", settle=settled(plannable=True))))
    assert [(r.kind, r.data["plannable"]) for r in found] == [(learning.PLANNABLE, True)]


def test_every_settled_head_writes_its_plannable_mark():
    held = round_of(1, raw(), raw(summary="b", settle=settled(plannable=True)), raw(lens="security", same_as=0))
    marks = [r for r in written(held) if r.kind == learning.PLANNABLE]
    assert len(marks) == 2 and {r.author for r in marks} == {settle.AUTHOR}


def test_settling_twice_writes_nothing():
    choice = raw(severity="P2", summary="c", settle=settled(product_choice=True))
    held = round_of(1, raw(), raw(severity="P1", summary="b"), choice)
    first = written(held)
    assert settle.records([held, *first], PREFIX, held, "ann") == []


def test_an_agent_accept_is_carried_until_fixed():
    held = round_of(1, raw())
    assert [f["id"] for f in review._unfixed([held, *written(held)], PREFIX)] == [held.data["findings"][0]["id"]]


def test_an_accept_past_the_cap_is_left_open_not_fixed():
    rounds = [round_of(1), round_of(2), round_of(3, raw())]
    record = written(*rounds)[0]
    records = [*rounds, record]
    assert record.data["left_unfixed"] is True and review._unfixed(records, PREFIX) == []
    assert review.accepted(records) == {record.subject}


def test_a_p2_accept_below_the_cap_is_not_left_unfixed():
    assert "left_unfixed" not in written(round_of(1), round_of(2, raw(severity="P2")))[0].data


def test_a_p3_of_the_first_round_is_fixed():
    first = round_of(1, raw())
    assert "left_unfixed" not in written(first)[0].data
    late = settle.records([first, round_of(2)], PREFIX, round_of(2), "ann")
    assert "left_unfixed" not in late[0].data


def test_a_p3_of_a_later_round_is_left_for_sign_off():
    rounds = [round_of(1), round_of(2, raw(), raw(summary="gap", severity="P2"))]
    records = [*rounds, *written(*rounds)]
    left = {r.subject for r in records if r.kind == review.DECISION and r.data.get("left_unfixed")}
    p3 = next(f["id"] for f in rounds[1].data["findings"] if f["severity"] == "P3")
    assert left == {p3}
    assert [f["severity"] for f in review._unfixed(records, PREFIX)] == ["P2"]
    assert review_gaps.left_open_gaps(records, "s1", "branch", "S-1") == []


def test_a_p3_of_a_later_round_is_fixed_when_the_story_touches_a_sensitive_path():
    rounds = [round_of(1), round_of(2, raw())]
    assert "left_unfixed" not in settle.records(rounds, PREFIX, rounds[-1], "ann", sensitive=True)[0].data


def test_a_p3_raised_again_by_a_later_round_is_rewritten_left_unfixed():
    first = round_of(1, raw())
    records = [first, *written(first), round_of(2, raw())]
    found = settle.records(records, PREFIX, records[-1], "ann")
    assert [(r.kind, r.data.get("left_unfixed")) for r in found] == [(review.DECISION, True)]


def test_a_left_p3_raised_again_as_a_p2_is_fixed():
    rounds = [round_of(1), round_of(2, raw())]
    records = [*rounds, *written(*rounds), round_of(3, raw(severity="P2"), raw(severity="P1", summary="lost"))]
    found = settle.records(records, PREFIX, records[-1], "ann")
    [again] = [r for r in found if r.kind == review.DECISION]
    assert again.data == {"answer": "Accept", "reason": "cheap", "by": "ann"}


def carry_of(last: Record, n: int) -> Record:
    return review.carry_record("s1", "branch", RoundPlan(n, scoped=True, base_hash="t"), last, f"h{n}")


def test_a_sync_before_the_fix_never_leaves_the_first_rounds_p3():
    first = round_of(1, raw())
    held = carry_of(first, 2)
    assert "left_unfixed" not in settle.records([first, held], PREFIX, held, "ann")[0].data
    records = [first, *written(first), held]
    assert settle.records(records, PREFIX, held, "ann") == []


def test_a_sync_after_a_later_round_still_leaves_its_p3():
    rounds = [round_of(1), round_of(2, raw())]
    held = carry_of(rounds[-1], 3)
    assert settle.records([*rounds, held], PREFIX, held, "ann")[0].data["left_unfixed"] is True


def test_the_shape_names_every_field_with_its_limit():
    lines = settle.shape_lines()
    assert [line.split(":")[0] for line in lines] == [f"- {name}" for name in settle.FIELDS]
    assert "- title: at most 40 characters" in "\n".join(lines)
    assert "- reason: at most 100 characters" in "\n".join(lines)


def test_a_decline_of_a_group_holding_a_p1_is_proposed_to_the_person():
    held = round_of(1, raw(settle=settled("Decline")), raw(severity="P1", lens="security", same_as=0))
    assert [r.kind for r in written(held)] == [asks.PROPOSAL, learning.PLANNABLE]


def test_a_group_holding_a_p1_writes_no_agent_decision_and_stays_open():
    held = round_of(1, raw(), raw(severity="P1", lens="security", same_as=0))
    found = written(held)
    assert [r.kind for r in found] == [learning.PLANNABLE]
    assert len(review.open_p1(held, review.declined([held, *found]))) == 1


def test_a_group_holding_a_p1_may_leave_settle_out():
    assert parsed(raw(severity="P2", settle=None), raw(severity="P1", lens="security", same_as=0))[0].settle is None


def test_a_group_is_headed_by_its_most_severe_member():
    held = round_of(1, raw(confidence=0.9), raw(severity="P1", summary="p1", confidence=0.6, same_as=0))
    p3, p1 = held.data["findings"]
    assert (p1["group"], p3["group"]) == (p1["id"], p1["id"])
    assert p1["settle"] == settled() and "settle" not in p3
    found = written(held)
    assert [r.kind for r in found] == [learning.PLANNABLE]
    records = [held, *found]
    proposal = asks.resolutions(records, PREFIX, [], [(p1["id"], "Decline")], "scope", "S-1 branch", "S-1", "T")
    assert [r.subject for r in proposal] == [p1["id"]]
    assert review_gaps.left_open_gaps(records, "s1", "branch", "S-1") == []


def test_an_open_proposal_moves_to_the_head_of_a_new_group():
    first = round_of(1, raw(severity="P2", summary="x", settle=settled(product_choice=True)))
    records = [first, *written(first)]
    x = first.data["findings"][0]["id"]
    later = round_of(2, raw(severity="P1", summary="y", confidence=0.95, settle=None), raw(summary="x", same_as=0))
    records += [later, *settle.records([*records, later], PREFIX, later, "ann")]
    y = later.data["findings"][0]["id"]
    assert [(p.subject, p.data["reason"]) for p in asks.open_proposals(records)] == [(y, "cheap")]
    assert x not in {g.id for g in review_gaps.left_open_gaps(records, "s1", "branch", "S-1")}


def test_an_agent_decision_never_overrides_an_open_proposal_in_its_group():
    first = round_of(1, raw(severity="P2", summary="x", settle=settled(product_choice=True)))
    records = [first, *written(first)]
    later = round_of(2, raw(severity="P2", summary="z", confidence=0.95), raw(summary="x", same_as=0))
    found = settle.records([*records, later], PREFIX, later, "ann")
    assert [r.kind for r in found] == [learning.PLANNABLE]
    z = later.data["findings"][0]["id"]
    [gap] = review_gaps.left_open_gaps([*records, later, *found], "s1", "branch", "S-1")
    assert (gap.id, gap.hand) == (z, f"{z} waits for the person's decision")


def test_a_re_raised_agent_accept_past_the_cap_is_rewritten_left_unfixed():
    first = round_of(1, raw())
    records = [first, *written(first)]
    rounds = [round_of(2), round_of(3, raw())]
    found = settle.records([*records, *rounds], PREFIX, rounds[-1], "ann")
    assert [(r.kind, r.data.get("left_unfixed")) for r in found] == [(review.DECISION, True)]
    assert review._unfixed([*records, *rounds, *found], PREFIX) == []
    assert settle.records([*records, *rounds, *found], PREFIX, rounds[-1], "ann") == []


@pytest.mark.parametrize("answer", ["Decline", "Accept"])
def test_an_agent_decision_is_not_final_once_its_finding_comes_back_as_a_p1(answer: str):
    first = round_of(1, raw(severity="P2", settle=settled(answer)))
    records = [first, *written(first)]
    later = round_of(2, raw(severity="P1", changes_delivery=True, settle=None))
    records.append(later)
    id = later.data["findings"][0]["id"]
    assert review.decided(records) == {}
    [gap] = review_gaps.delivery_gaps(records, "s1", "branch", "S-1")
    assert gap.id == id and "propose an answer" in gap.hand
    found = asks.resolutions(records, PREFIX, [], [(id, "Decline")], "scope", "S-1 branch", "S-1", "Keep")
    assert [(r.kind, r.subject) for r in found] == [(asks.PROPOSAL, id)]


def test_an_agent_decision_stays_final_for_a_p2():
    first = round_of(1, raw(severity="P2", settle=settled("Decline")))
    records = [first, *written(first), round_of(2, raw(severity="P2", summary="other"))]
    assert review.decided(records) == {first.data["findings"][0]["id"]: "Decline"}


OLD_DEFAULTS = {"reason": "", "changes_delivery": False, "touches": ""}


# The shape e2ce0de's round_record saved: asdict of its Finding plus the id, with no group, settle or repo.
def old_round(n: int, *items: dict) -> Record:
    kept = [OLD_DEFAULTS | {k: v for k, v in item.items() if k != "settle"} for item in items]
    found = [item | {"id": review.finding_id(review.Finding(**item), "branch")} for item in kept]
    data = {"target_hash": f"t{n}", "findings": found, "scoped": n > 1, "base_hash": f"t{n - 1}" if n > 1 else ""}
    return Record(review.KIND, f"{PREFIX}:{n}", f"t{n}", "agent:review", data | {"head": f"h{n}"})


def gaps(records: list[Record]) -> list[review_gaps.Gap]:
    return review_gaps.left_open_gaps(records, "s1", "branch", "ACME-1")


def test_settle_covers_a_head_the_last_round_no_longer_holds():
    first, second = round_of(1, raw(severity="P2")), round_of(2, raw(summary="other"))
    records = [first, second, *written(first, second)]
    assert gaps(records) == []


def test_a_p2_saved_before_settling_is_resolved_by_the_hand():
    held = old_round(1, raw(severity="P2"))
    id = held.data["findings"][0]["id"]
    [gap] = gaps([held])
    assert gap.hand == (
        f"{id} is a P2 saved before settling; resolve it with review apply ACME-1 resolve --stage branch"
        f" --accept {id}, or --propose-decline {id} --reason TEXT --title TEXT"
    )
    assert written(held) == []
    found = asks.resolutions([held], PREFIX, [id], [], "", "ACME-1 branch", "ACME-1")
    assert gaps([held, *found]) == []


def test_an_old_p2_an_old_later_round_dropped_is_resolved_by_the_hand():
    first, second = old_round(1, raw(severity="P2")), old_round(2, raw(summary="other"))
    id = first.data["findings"][0]["id"]
    found = asks.resolutions([first, second], PREFIX, [id], [], "", "ACME-1 branch", "ACME-1")
    assert [(r.kind, r.version) for r in found] == [(review.HAND_ACCEPT, "t1")]
    assert [g.id for g in gaps([first, second, *found])] == [second.data["findings"][0]["id"]]
