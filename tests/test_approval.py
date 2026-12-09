from __future__ import annotations

from deckhand import approval, planning, queue, sections, versions
from deckhand.records import Record
from tests.test_feature_approval import decided, load, mapped, setup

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
        "decisions:\n- Send receipts: By email (not decided)\n"
        "state chart: none\n"
        "after merge: none\n"
    )


def test_the_summary_links_the_contract_and_folds_each_part():
    store = setup()
    planning.save_section(store, load(store), "Contract", "\n".join(f"Rule {n}." for n in range(1, 13)), False)
    store.relate("s1", "s2")
    found = approval.summary(store, load(store)).splitlines()
    url = planning.document(store, load(store), "Contract")["url"]
    assert found[:2] == [f"plan: {url}", "1. contract"]
    assert found[2:10] == [*(f"  Rule {n}." for n in range(1, 8)), "  and 5 more"]
    tier = "tier not given"
    assert found[-3:] == ["6. story map", f"  ACME-1 Orders: {tier}", f"  ACME-2 Receipts: {tier}, depends on ACME-1"]
    assert "4. pre-mortem" in found and "  1. the queue drops a message" in found


def test_an_item_with_no_draft_reads_not_decided_alone():
    assert approval.item_answer([], "Greeting wording", "") == "(not decided)"
    assert approval.item_answer([], "Greeting wording", "Yes") == "Yes (not decided)"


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


def test_asking_gaps_hold_the_persons_decisions_and_spike_waits_the_spikes_facts_wait_on():
    from tests.test_feature_approval import expect, reviewed
    from tests.test_sections import saved, spike_fact

    store = setup(unsaved=("Invariants",))
    reviewed(store)
    for story in ("s1", "s2"):
        mapped(store, story)
    expect(store, "s2", "receipts", "Send receipts by email")
    saved(store, load(store), "Facts", spike_fact("CORS"))
    feature = load(store)
    assert approval.asking_gaps(store, "ACME", feature) == [
        "ACME-2: decision item Send receipts by email is not decided"
    ]
    assert approval.spike_waits(store, feature) == ["CORS"]
    assert approval.plain_gaps(store, "ACME", feature) == [
        "the Invariants section is not saved",
        "fact 1 is unverified: spike CORS has no answer yet",
        "ACME-2: decision item Send receipts by email is not decided",
    ]
