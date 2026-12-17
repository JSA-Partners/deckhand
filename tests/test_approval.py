from __future__ import annotations

import json
from pathlib import Path

import pytest

from deckhand import approval, features, planning, queue, review, review_gaps, screen, sections, settle, versions
from deckhand.records import Record, content_hash
from deckhand.steps.settle import Settle
from deckhand.store.fake import FakeStore
from tests.test_feature_approval import P1, decided, load, mapped, setup
from tests.test_settle import raw, settled

GREETING = {"item": "Greeting wording", "draft": "Yes"}
RECEIPTS = {"item": "Send receipts", "draft": "By email"}


def test_approval_screen_holds_every_part():
    store = setup()
    planning.save_section(store, load(store), "Contract", "POST /orders keeps a\\_b.", False)
    store.set_issue_text("s1", "Orders", "Outcome: an order is placed, see [x.io](<http://x.io>).")
    store.relate("s1", "s2")
    mapped(store, "s1", "multi_step", "placed -> paid")
    mapped(store, "s2")
    stub = {"unknowns": [], "new_here": [], "decisions": [GREETING], "after_merge": ["drain the queue"]}
    store.put_record("s1", Record("stub", "orders", "1", versions.MAP_AUTHOR, stub))
    stub = {"unknowns": [], "new_here": [], "decisions": [RECEIPTS], "after_merge": []}
    store.put_record("s2", Record("stub", "receipts", "1", versions.MAP_AUTHOR, stub))
    decided(store, "decision-item", "Greeting wording", "Hello", ["s1"])

    assert approval.screen(store, load(store)) == (
        "# Contract\n\nPOST /orders keeps a_b.\n\n"
        "# Examples\n\nThe Examples of Alpha.\n\n"
        "# Invariants\n\nThe Invariants of Alpha.\n\n"
        "# Pre-mortem\n\n1. the queue drops a message\n   Closed by: an outbox table\n\n"
        "# Facts\n\n1. the queue keeps order\n   Verified by: read the client source\n\n"
        "# Story map\n\n"
        "## ACME-1 Orders\n"
        "repository: widgets\n"
        "depends on: none\n"
        "tier: A flow or an entity with several states\n\n"
        "Outcome: an order is placed, see x.io.\n\n"
        "decisions:\n- Greeting wording: Hello\n"
        "state chart:\nplaced -> paid\n"
        "after merge:\n- drain the queue\n\n"
        "## ACME-2 Receipts\n"
        "repository: widgets\n"
        "depends on: ACME-1\n"
        "tier: None of these\n\n"
        "Outcome: a receipt is sent.\n\n"
        "decisions:\n- Send receipts: By email\n"
        "state chart: none\n"
        "after merge: none\n"
    )


def test_an_item_reads_its_draft_as_its_answer():
    assert approval.item_answer([], "Greeting wording", "") == "(not answered)"
    assert approval.item_answer([], "Greeting wording", "Yes") == "Yes"


def test_a_story_without_a_map_says_so():
    store = setup()
    screen = approval.screen(store, load(store))
    assert "## ACME-1 Orders\nrepository: widgets\ndepends on: none\ntier: not given\n" in screen
    assert "decisions: none\nstate chart: none\nafter merge: none\n" in screen


def test_a_draft_left_untaken_is_named():
    store = setup()
    store.put_record("s2", Record(queue.DRAFT, "s2", "v1", "agent:draft", {}))
    screen = approval.screen(store, load(store))
    assert screen.count("draft: saved, not taken\n") == 1
    assert "Outcome: a receipt is sent.\n\ndraft: saved, not taken\ndecisions: none\n" in screen


def test_the_screen_shows_pre_mortem_and_facts_without_the_tail():
    store = setup()
    failures = [{"failure": "the cache goes stale", "closed_by": "a version check"}]
    planning.save_section(store, load(store), "Pre-mortem", sections.render("Pre-mortem", {"failures": failures}), True)
    screen = approval.screen(store, load(store))
    assert "# Pre-mortem\n\n1. the cache goes stale\n   Closed by: a version check\n\n# Facts\n\n1. " in screen
    assert "```" not in screen and "Drafted by an agent" not in screen


def test_gaps_hold_the_unanswered_item_and_spike_waits_the_spikes_facts_wait_on():
    from tests.test_feature_approval import reviewed
    from tests.test_sections import saved, spike_fact

    store = setup(unsaved=("Invariants",))
    reviewed(store)
    for story in ("s1", "s2"):
        mapped(store, story)
    store.put_record("s2", Record("stub", "receipts", "1", versions.MAP_AUTHOR, {"decisions": [EMAILS]}))
    saved(store, load(store), "Facts", spike_fact("CORS"))
    feature = load(store)
    assert approval.spike_waits(store, feature) == ["CORS"]
    assert approval.plain_gaps(store, "ACME", feature) == [
        "the Invariants section is not saved",
        "fact 1 is unverified: spike CORS has no answer yet",
        approval.UNANSWERED.format(ref="ACME-2", item=EMAILS["item"]),
    ]


HEIGHT = {"item": "Height range", "draft": "-10 m to 9000 m"}
UNITS = {"item": "Units", "draft": "metres"}
EMAILS = {"item": "Customer emails", "customer_data": True}


def answered(store, story: str, item: dict, answer: str) -> None:
    version = versions.item_version(item["item"], item.get("draft", ""))
    data = {"answer": answer, "item": item["item"]}
    store.put_record(story, Record("decision-item", versions.item_subject(item["item"]), version, "person:s", data))


def three_stories():
    store = setup()
    for label in ("api", "web"):
        store.add_repository_label("ACME", label)
    store.set_labels("s1", ["api"])
    store.set_labels("s2", ["web"])
    store.create_issue("s3", "ACME", "Refunds", "Outcome: a refund is paid.", P1, ["api"])
    for story, held in (("s1", [HEIGHT, EMAILS]), ("s2", [HEIGHT, UNITS]), ("s3", [])):
        stub = {"unknowns": [], "new_here": [], "decisions": held, "after_merge": []}
        store.put_record(story, Record("stub", story, "1", versions.MAP_AUTHOR, stub))
    for story in ("s1", "s2"):
        answered(store, story, HEIGHT, HEIGHT["draft"])
    answered(store, "s1", EMAILS, "Delete them after a year")
    return store


def test_approval_chat_lists_the_decisions_counts_target_and_links():
    store = three_stories()
    feature = load(store)
    contract = planning.document(store, feature, "Contract")
    assert contract is not None and feature.project["url"]
    assert approval.chat(store, feature) == [
        approval.YOURS,
        "Customer emails: Delete them after a year",
        approval.CHOSEN,
        "Height range: -10 m to 9000 m",
        "Units: metres",
        "3 stories: 2 in api, 1 in web",
        "Target: 2026-11-23",
        f"Plan: {feature.project['url']}",
        f"Contract: {contract['url']}",
    ]


def test_approval_chat_leaves_out_a_link_the_store_does_not_give():
    store = setup(unsaved=("Contract",))
    feature = load(store)
    feature.project.pop("url")
    assert approval.chat(store, feature) == ["2 stories in widgets", "Target: 2026-11-23"]


CONTRACT = '[contract]\ngenerate = "make contract"\ntest = "make contract-test"\n'


def crossing(tmp_path, gadgets: str) -> object:
    from deckhand import config
    from tests.origin import publish

    store = setup()
    for label in ("widgets", "gadgets"):
        store.add_repository_label("ACME", label)
    store.set_labels("s2", ["gadgets"])
    store.relate("s1", "s2")
    clones = {label: tmp_path / label for label in ("widgets", "gadgets")}
    publish(clones["widgets"], {".claude/deckhand.toml": f'repository_label = "widgets"\n{CONTRACT}'})
    publish(clones["gadgets"], {".claude/deckhand.toml": f'repository_label = "gadgets"\n{gadgets}'})
    config.config_dir().mkdir(parents=True, exist_ok=True)
    listed = "".join(f'{label} = "{path}"\n' for label, path in clones.items())
    (config.config_dir() / config.FILE).write_text(f"[clones]\n{listed}")
    return store


CHOICE = (
    "no contract test between gadgets and widgets; gadgets declares no [contract] table:"
    " approve without one, or add a story that sets one up first"
)


def test_a_crossing_without_a_contract_table_is_a_choice_in_the_approval_chat_not_a_gap(tmp_path):
    store = crossing(tmp_path, "")
    assert approval.contract_choices(store, load(store)) == [CHOICE]
    assert CHOICE in approval.chat(store, load(store))
    assert not any("contract" in gap for gap in approval.plain_gaps(store, "ACME", load(store)))


def test_a_crossing_where_both_repositories_declare_a_contract_names_no_choice(tmp_path):
    store = crossing(tmp_path, CONTRACT)
    assert approval.contract_choices(store, load(store)) == []


def test_two_stories_that_answer_one_item_differently_both_show():
    store = setup()
    for story, said in (("s1", "metres"), ("s2", "feet")):
        stub = {"decisions": [UNITS | {"draft": said}]}
        store.put_record(story, Record("stub", story, "1", versions.MAP_AUTHOR, stub))
    assert approval.chat(store, load(store))[:3] == [approval.CHOSEN, "Units: metres", "Units: feet"]


@pytest.mark.parametrize(
    ("tools", "ending"),
    [('[tier_tools]\n4 = ["lake build"]\n', ""), ("", f"; {approval.NO_LEAN_TOOL.format(label='widgets')}")],
)
def test_the_approval_chat_names_each_lean_proof_and_a_missing_tool(tmp_path, tools: str, ending: str):
    from deckhand import config
    from tests.origin import publish

    store = setup()
    mapped(store, "s1", algorithm=True)
    mapped(store, "s2")
    publish(tmp_path / "widgets", {".claude/deckhand.toml": f'repository_label = "widgets"\n{tools}'})
    config.config_dir().mkdir(parents=True, exist_ok=True)
    (config.config_dir() / config.FILE).write_text(f'[clones]\nwidgets = "{tmp_path / "widgets"}"\n')
    assert [line for line in approval.chat(store, load(store)) if "Lean" in line] == [
        f"ACME-1 needs a Lean proof{ending}"
    ]


def feature_round(store: FakeStore, n: int, *items: dict, target: str = "") -> Record:
    found = review.ordered(review.parse_findings(json.dumps(list(items))))
    target = target or content_hash(approval.review_text(store, load(store)) or "")
    record = review.round_record(P1, "feature", review.RoundPlan(n, scoped=n > 1, base_hash="t"), target, found)
    for story in load(store).live:
        store.put_record(story["id"], record)
    return record


def settle_feature(store: FakeStore) -> None:
    Settle(store).apply([P1, "--stage", "feature", "--team-key", "ACME"])


def review_gaps_of(store: FakeStore) -> list[str]:
    return [gap.hand for gap in approval.review_gap_list(store, load(store))]


def two_mapped() -> FakeStore:
    store = setup()
    for story in ("s1", "s2"):
        mapped(store, story)
    return store


def choice(title: str, answer: str = "Accept", **over: object) -> dict:
    said = settled(answer, product_choice=True, title=title, reason=f"{title} is why")
    return raw(severity="P2", summary=title, settle=said) | over


def test_settling_clears_a_shared_review_gap_a_later_round_already_fixed():
    store = two_mapped()
    first = feature_round(store, 1, raw(severity="P1", changes_delivery=True), target="old")
    feature_round(store, 2)
    for record in settle.records([first], f"{P1}:feature", first, "ann"):
        store.put_record("s1", record)
    id = first.data["findings"][0]["id"]
    target = content_hash(approval.review_text(store, load(store)) or "")
    data = review_gaps.Outcome(target, (), (review_gaps.Delivery(id, False),)).data()
    anchor = features.anchor(store, load(store))["id"]
    store.put_record(anchor, Record(review_gaps.KIND, P1, "old", "agent:review", data))
    assert [gap.split()[0] for gap in [g for g in review_gaps_of(store)]] == [id]
    settle_feature(store)
    assert review_gaps_of(store) == []


def test_approval_chat_names_what_the_feature_review_changed():
    store = two_mapped()
    p1 = raw(severity="P1", changes_delivery=True, settle=settled(title="Empty cart is a 400", reason="it was open"))
    kept = raw(severity="P2", summary="a plain one", settle=settled(title="Plain"))
    feature_round(store, 1, p1, choice("Refunds wait"), choice("Skip tax", "Decline"), kept, target="old")
    settle_feature(store)
    feature_round(store, 2)
    settle_feature(store)
    chat = approval.chat(store, load(store))
    at = chat.index(approval.REVIEWED)
    assert chat[at + 1 : at + 3] == ["- Empty cart is a 400: it was open", "- Refunds wait: Refunds wait is why"]
    assert chat[at + 3] == "- 1 more accepted, not a change to what is built"
    assert not any("Skip tax" in line or "Plain" in line for line in chat)
    other = load(store)
    other.records = {id: [r for r in held if r.kind != review.KIND] for id, held in other.records.items()}
    assert approval.REVIEWED in approval.chat(store, other)


def test_a_long_approval_keeps_what_the_review_changed_and_gives_up_planning_decisions(monkeypatch):
    store = two_mapped()
    feature_round(store, 1, choice("Refunds wait"), raw(severity="P2", settle=settled(title="Plain")), target="old")
    settle_feature(store)
    feature_round(store, 2)
    settle_feature(store)
    monkeypatch.setattr(approval, "_answers", lambda feature: [f"Choice {n}: " + "x" * 150 for n in range(30)])
    lean = "ACME-1 needs a Lean proof"
    monkeypatch.setattr(approval, "lean_lines", lambda *_: [lean])
    monkeypatch.setattr(approval, "contract_choices", lambda *_: ["no contract test: approve without one, or add"])
    chat = approval.chat(store, load(store))
    found = screen.fit("Approve Alpha?", chat, screen.ranks(chat), Path("/s/a.txt"))
    for line in (approval.REVIEWED, "- Refunds wait: Refunds wait is why", lean, "2 stories in widgets"):
        assert line in found.lines
    assert "- 1 more accepted, not a change to what is built" in found.lines
    assert "no contract test: approve without one, or add" in found.lines
    assert found.cut and all(chat[n].startswith("Choice ") for n in found.cut)


def test_approval_waits_for_an_accepted_contract_change_the_newest_round_still_raises():
    store = two_mapped()
    feature_round(store, 1, choice("Refunds wait"))
    settle_feature(store)
    [gap] = review_gaps_of(store)
    assert "Refunds wait" in gap and gap.endswith("change the Contract or a story for it, then run a feature round")
    store.set_issue_text("s1", "Orders", "Outcome: an order is placed, and a refund waits.")
    feature_round(store, 2)
    settle_feature(store)
    assert review_gaps_of(store) == []


def test_a_contract_change_left_unfixed_at_the_last_round_is_shown_and_never_blocks():
    store = two_mapped()
    for n in (1, 2, 3):
        feature_round(store, n, choice("Refunds wait"), target="" if n == 3 else f"t{n}")
        settle_feature(store)
    assert review_gaps_of(store) == []
    assert "- Refunds wait: Refunds wait is why (left as it was)" in approval.chat(store, load(store))


def test_a_p3_left_by_a_later_feature_round_is_named_and_never_blocks():
    store = two_mapped()
    feature_round(store, 1, choice("Refunds wait"), target="old")
    settle_feature(store)
    feature_round(store, 2, raw(summary="a nit", settle=settled(title="Reword the outcome")))
    settle_feature(store)
    assert review_gaps_of(store) == []
    left = "Left as written by the feature review: 1 finding (P3 Reword the outcome)"
    assert left in approval.chat(store, load(store))


def test_a_contract_p3_left_by_a_later_round_never_reads_as_made():
    store = two_mapped()
    feature_round(store, 1, target="old")
    nit = raw(summary="a nit", changes_delivery=True, settle=settled(title="Say which error", reason="it is open"))
    feature_round(store, 2, nit, choice("Refunds wait"), target="older")
    settle_feature(store)
    feature_round(store, 3)
    settle_feature(store)
    chat = approval.chat(store, load(store))
    assert "- Say which error: it is open (left as it was)" in chat and "- Refunds wait: Refunds wait is why" in chat
    assert not any(line.startswith("Left as written") for line in chat)


def test_a_p2_of_a_later_feature_round_still_waits_for_its_fix():
    store = two_mapped()
    feature_round(store, 1, target="old")
    feature_round(store, 2, choice("Refunds wait"))
    settle_feature(store)
    [gap] = review_gaps_of(store)
    assert "Refunds wait" in gap


def test_an_outcome_shared_before_it_named_its_changes_still_reads():
    data = review_gaps.Outcome("h1").data()
    del data["changed"]
    assert review_gaps.Outcome.read(data) == review_gaps.Outcome("h1")


def test_settling_again_after_proceed_leaves_an_accepted_change_for_the_approval():
    store = two_mapped()
    p1 = raw(severity="P1", settle=settled("Decline", title="Skip refunds"))
    for n in (1, 2, 3):
        last = feature_round(store, n, p1, choice("Refunds wait"), target="" if n == 3 else f"t{n}")
        settle_feature(store)
    for story in ("s1", "s2"):
        data = {"answer": review.PROCEED}
        store.put_record(
            story,
            Record(review.CAP_DECISION, review.cap_subject(last), review.cap_version(last), "person:s1", data),
        )
    feature = load(store)
    approval.share_review(store, feature, [r for held in feature.records.values() for r in held])
    [gap] = review_gaps_of(store)
    assert "Refunds wait" in gap and gap.endswith(
        f"; after Proceed, settle apply {P1} --stage feature leaves it as it was"
    )
    settle_feature(store)
    assert review_gaps_of(store) == []


def many(store: FakeStore, story: str, count: int, **over: object) -> None:
    items = [{"item": f"{story} item {n}", "draft": f"Do {n}. Then say so."} | over for n in range(count)]
    store.put_record(story, Record("stub", story, "1", versions.MAP_AUTHOR, {"decisions": items}))


def test_the_approval_names_the_first_decisions_of_each_story_and_counts_the_rest():
    store = setup()
    many(store, "s1", 4)
    many(store, "s2", 4)
    chat = approval.chat(store, load(store))
    at = chat.index(approval.CHOSEN)
    named = ["s1 item 0", "s2 item 0", "s1 item 1", "s2 item 1", "s1 item 2"]
    assert chat[at + 1 : at + 6] == [f"{item}: Do {item[-1]} ..." for item in named]
    whole = f"deckhand plan context approval --project {P1}"
    assert chat[at + 6] == f"3 more decisions and the rest of 5 lines cut short above: {whole}"


def test_the_approval_never_cuts_a_customer_data_answer():
    store = setup()
    many(store, "s1", 7, customer_data=True)
    chat = approval.chat(store, load(store))
    assert chat[1:8] == [f"s1 item {n}: Do {n}. Then say so." for n in range(7)]
