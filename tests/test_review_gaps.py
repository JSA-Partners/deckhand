from __future__ import annotations

import json

from deckhand import asks, review, review_gaps, settle
from deckhand.records import Record
from deckhand.review import RoundPlan
from tests.test_review import done, findings, id_of, proceed_at, raw


def feature_gaps(records: list[Record], at: str) -> list[review_gaps.Gap]:
    return review_gaps.outcome_gaps(review_gaps.outcome("p1", records), at, "p1")


def test_a_delivery_finding_without_a_person_decision_is_undecided():
    delivery = raw(changes_delivery=True)
    records = [done(1, "h1", delivery), done(2, "h2")]
    assert [f["id"] for f in review_gaps.undecided_delivery(records, "s1", "plan")] == [id_of(delivery)]
    assert review_gaps.undecided_delivery(records, "s1", "branch") == []
    hand = review.accept_record(id_of(delivery), "h1")
    assert review_gaps.undecided_delivery([*records, hand], "s1", "plan") != []
    person = Record(review.DECISION, id_of(delivery), "h1", "person:pat", {"answer": review.ACCEPT})
    assert review_gaps.undecided_delivery([*records, person], "s1", "plan") == []


def test_a_delivery_p1_waived_at_the_cap_is_no_longer_undecided():
    delivery = raw(severity="P1", changes_delivery=True, settle=None)
    rounds = [done(n, f"h{n}", delivery) for n in (1, 2, 3)]
    records = [*rounds, proceed_at(rounds[-1])]
    assert review_gaps.undecided_delivery(records, "s1", "plan") == []
    assert review_gaps.delivery_gaps(records, "s1", "plan", "ACME-1") == []
    assert review_gaps.undecided_delivery(rounds, "s1", "plan") != []


def test_delivery_gaps_split_by_who_acts():
    delivery = raw(severity="P1", changes_delivery=True, settle=None)
    records = [done(1, "h1", delivery)]
    finding = id_of(delivery)
    [gap] = review_gaps.delivery_gaps(records, "s1", "plan", "ACME-1")
    assert gap.hand == (
        f"{finding} changes what the story delivers; propose an answer with review apply ACME-1 resolve --stage plan"
        f" --propose-accept {finding} or --propose-decline {finding} --reason TEXT --title TEXT"
    )
    assert gap.person == f"finding {finding} waits for the hand"
    proposal = Record(review.PROPOSAL, finding, "h1", "agent:review", {"reason": "r", "answer": review.ACCEPT})
    [waiting] = review_gaps.delivery_gaps([*records, proposal], "s1", "plan", "ACME-1")
    assert waiting.hand == f"{finding} waits for the person's decision"
    person = Record(review.DECISION, finding, "h1", "person:pat", {"answer": review.ACCEPT})
    assert review_gaps.delivery_gaps([*records, proposal, person], "s1", "plan", "ACME-1") == []


def test_feature_gaps_need_the_current_target_at_any_count():
    def feature(n: int, target: str) -> Record:
        return review.round_record("p1", "feature", RoundPlan(n, n > 1, ""), target, [])

    assert feature_gaps([feature(1, "h1")], "h1") == []
    capped = [feature(n, f"h{n}") for n in (1, 2, 3)]
    [gap] = feature_gaps(capped, "h4")
    assert gap.hand == "the feature review has not reviewed the current contract and stories; run a feature round"


def test_an_unsettled_delivery_p2_tells_the_hand_to_settle():
    delivery = raw(changes_delivery=True)
    [gap] = review_gaps.delivery_gaps([done(1, "h1", delivery)], "s1", "plan", "ACME-1")
    assert gap.hand == f"{id_of(delivery)} is a P2 not yet settled; run settle apply ACME-1 --stage plan"


def test_a_left_open_p3_tells_the_hand_to_settle():
    left = raw(severity="P3")
    records = [done(1, "h1", left, stage="branch"), done(2, "h2", stage="branch")]
    [gap] = review_gaps.left_open_gaps(records, "s1", "branch", "ACME-1")
    assert gap.hand == f"{id_of(left, 'branch')} is a P3 not yet settled; run settle apply ACME-1 --stage branch"
    assert gap.person == f"finding {id_of(left, 'branch')} waits for the hand"


def test_a_finding_the_agent_settled_is_never_left_open_or_undecided():
    left, delivery = raw(severity="P3"), raw(summary="Ships later.", changes_delivery=True)
    records = [done(1, "h1", left, delivery, stage="branch")]
    records += settle.records(records, "s1:branch", records[0], "ann")
    assert review_gaps.left_open(records, "s1", "branch") == []
    assert review_gaps.undecided_delivery(records, "s1", "branch") == []


def test_a_proposed_left_open_finding_waits_for_the_person():
    left = raw(severity="P3")
    records = [done(1, "h1", left, stage="branch"), done(2, "h2", stage="branch")]
    finding = id_of(left, "branch")
    proposal = Record(review.PROPOSAL, finding, "h1", "agent:review", {"reason": "r", "answer": review.DECLINE})
    [gap] = review_gaps.left_open_gaps([*records, proposal], "s1", "branch", "ACME-1")
    assert gap.hand == f"{finding} waits for the person's decision"
    assert gap.person == f"finding {finding} was left open by the hand; decide it"


def feature_round(n: int, target: str, *items: dict) -> Record:
    return review.round_record("p1", "feature", RoundPlan(n, n > 1, ""), target, findings(*items))


def test_a_feature_p2_that_changes_delivery_blocks_approval_until_decided():
    delivery = raw(changes_delivery=True)
    finding = id_of(delivery, "feature")
    records = [feature_round(1, "h1", delivery)]
    [gap] = feature_gaps(records, "h1")
    assert gap.id == finding
    assert "run settle apply p1 --stage feature" in gap.hand
    proposal = asks.proposal_record(finding, records[0].version, "out of scope")
    [waiting] = feature_gaps([*records, proposal], "h1")
    assert waiting.person == f"finding {finding} changes what the feature delivers; decide it"
    assert waiting.hand == f"{finding} waits for the person: decide context finding p1 --finding {finding}"
    decline = Record(review.DECISION, finding, "h1", "person:pat", {"answer": review.DECLINE})
    assert feature_gaps([*records, proposal, decline], "h1") == []


def test_a_feature_p1_proceeded_at_the_cap_no_longer_blocks():
    p1 = raw(severity="P1")
    rounds = [feature_round(n, f"h{n}", p1) for n in (1, 2, 3)]
    [capped] = feature_gaps(rounds, "h3")
    assert capped.id == id_of(p1, "feature")
    assert capped.hand.endswith("decide context review-cap p1 --stage feature")
    assert capped.person == f"the feature review holds an open P1 {capped.id}: {p1['summary']}"
    records = [*rounds, proceed_at(rounds[-1])]
    assert feature_gaps(records, "h3") == []
    prefix = "p1:feature"
    held, _ = review.counted(records, prefix)
    since = review.proceeded(records, prefix)
    assert review.next_round(held, "h4", review.excused(records, prefix), since=since) == RoundPlan(4, True, "h3")
    assert review.next_round(held, "h4", review.excused(rounds, prefix)) == review.Stop("cap")


def test_an_open_feature_p1_tells_the_captain_to_fix_or_propose():
    p1 = raw(severity="P1")
    records = [feature_round(1, "h1", p1)]
    [gap] = feature_gaps(records, "h1")
    assert gap.hand.endswith(f"feature-review apply resolve --propose-decline {gap.id} --reason TEXT --title TEXT")
    proposal = asks.proposal_record(gap.id, records[0].version, "out of scope")
    [waiting] = feature_gaps([*records, proposal], "h1")
    assert waiting.hand.endswith(f"decide context finding p1 --finding {gap.id}")
    decline = Record(review.DECISION, gap.id, "h1", "person:pat", {"answer": review.DECLINE})
    assert feature_gaps([*records, proposal, decline], "h1") == []


def test_a_feature_p1_the_person_kept_is_only_fixed():
    p1 = raw(severity="P1")
    records = [feature_round(1, "h1", p1)]
    finding = id_of(p1, "feature")
    proposal = asks.proposal_record(finding, records[0].version, "out of scope")
    kept = Record(review.DECISION, finding, "h1", "person:pat", {"answer": review.ACCEPT})
    [gap] = feature_gaps([*records, proposal, kept], "h1")
    assert gap.hand == f"{gap.person}; fix it and review again"


def test_feature_gap_person_text_names_no_action_for_the_person():
    old = review.round_record("p1", "feature", RoundPlan(1, False, ""), "h0", [])
    [gap] = feature_gaps([old], "h1")
    assert gap.person == "the feature review has not reviewed the current contract and stories; a feature review is due"
    assert gap.hand.endswith("run a feature round")


def test_a_rework_ends_what_an_earlier_feature_round_left():
    records = []
    for n in (1, 2, 3):
        found = review.parse_findings(json.dumps([raw(severity="P1"), raw(severity="P3", summary="a nit")]))
        records.append(review.round_record("p1", "feature", RoundPlan(n, n > 1, ""), f"h{n}", found))
        records += settle.records(records, "p1:feature", records[-1], "ann")
    assert review_gaps.left_as_written(records, "p1:feature") == ["P3 Reorder"]
    last = [r for r in records if r.kind == review.KIND][-1]
    data = {"answer": review.REWORK}
    version = review.cap_version(last)
    records.append(Record(review.CAP_DECISION, review.cap_subject(last), version, "person:s", data))
    assert review_gaps.left_as_written(records, "p1:feature") == []


def test_an_outcome_reads_back_from_its_data_and_a_mistyped_one_reads_as_nothing():
    p1 = raw(severity="P1", changes_delivery=True)
    records = [
        review.round_record(
            "p1", "feature", RoundPlan(1, False, ""), "h1", review.parse_findings(f"[{json.dumps(p1)}]")
        )
    ]
    found = review_gaps.outcome("p1", records)
    assert review_gaps.Outcome.read(found.data()) == found
    assert [gap.person for gap in review_gaps.outcome_gaps(found, "h1", "p1")] == [
        f"{review_gaps.OPEN_P1} {found.p1[0].id}: {p1['summary']}"
    ]
    assert review_gaps.Outcome.read(found.data() | {"capped": "yes"}) is None
    assert review_gaps.Outcome.read({"reviewed": "h1"}) is None


def test_a_grouped_product_choice_waits_for_the_person_on_its_head_alone():
    choice = raw(changes_delivery=True, settle=raw()["settle"] | {"product_choice": True})
    records = [done(1, "h1", choice, raw(lens="security", changes_delivery=True, same_as=0), stage="branch")]
    records += settle.records(records, "s1:branch", records[0], "ann")
    [gap] = review_gaps.delivery_gaps(records, "s1", "branch", "ACME-1")
    assert gap.hand == f"{id_of(choice, 'branch')} waits for the person's decision"
    assert review_gaps.left_open_gaps(records, "s1", "branch", "ACME-1") == []
