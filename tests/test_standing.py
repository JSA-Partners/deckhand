from __future__ import annotations

import pytest

from deckhand import (
    asks,
    board,
    brief,
    chores,
    clone_items,
    close,
    crew,
    deadline,
    fleet,
    frame,
    queue,
    review,
    signoff,
    stalls,
    standing,
    timebox,
)
from tests.test_board import NOW, TODAY, at, item, sample, session, stage, story


def filed_hand(name: str, ref: str, state: str) -> dict:
    return {"name": name, "ref": ref, "state": state, "waiting_for": None, "started_at": at(30)}


HANDS = [
    filed_hand("hand-ACME-14", "ACME-14", "stopped"),
    filed_hand("hand-ACME-15", "ACME-15", "working"),
    filed_hand("hand-ACME-17", "ACME-17", "blocked"),
    filed_hand("hand-OTHER-9", "OTHER-9", "working"),
    filed_hand("spike-k1", "k1", "working"),
]
SESSIONS = [
    session("a", "ACME-14", state="stopped", status=None),
    session("b", "ACME-15"),
    session("c", "ACME-17", state="blocked", status="waiting"),
    session("d", "OTHER-9"),
    fleet.Session("e", "spike-k1", "sid-e", "/w", at(30), "working", "busy", None),
]


def quiet() -> dict:
    return sample(items=[], hands=HANDS)


def kinds(status: dict, hands: dict[str, standing.Hand]) -> list[tuple[str, str]]:
    return [(entry.kind, entry.ref) for entry in standing.classify(status, hands, TODAY)]


def test_each_story_lands_in_one_place_in_build_order():
    assert kinds(quiet(), standing.filed(quiet())) == [
        (standing.WORKING, "ACME-15"),
        (standing.WORKING, "k1"),
        (standing.STOPPED, "ACME-14"),
        (standing.STOPPED, "ACME-17"),
        (standing.QUEUED, "ACME-16"),
        (standing.QUEUED, "ACME-18"),
        (standing.QUEUED, "ACME-19"),
        (standing.MERGED, "ACME-13"),
    ]


def test_an_item_puts_its_story_under_needs_you_oldest_first():
    found = kinds(sample(hands=HANDS), standing.filed(quiet()))
    assert found[:2] == [(standing.NEEDS, "ACME-14"), (standing.NEEDS, "ACME-16")]
    assert (standing.STOPPED, "ACME-14") not in found


def test_without_a_day_start_no_merge_is_listed():
    assert standing.MERGED not in {kind for kind, _ in kinds_without_today()}


def kinds_without_today() -> list[tuple[str, str]]:
    return [(entry.kind, entry.ref) for entry in standing.classify(quiet(), standing.filed(quiet()))]


def test_the_live_read_and_the_file_classify_alike():
    assert kinds(quiet(), standing.live(SESSIONS)) == kinds(quiet(), standing.filed(quiet()))


def test_a_live_hand_keeps_its_id_and_status():
    hand = standing.live(SESSIONS)["ACME-17"]
    assert (hand.id, hand.state, hand.status, hand.spike) == ("c", "blocked", "waiting", False)
    assert standing.live(SESSIONS)["k1"].spike


def counts_on_every_view(status: dict) -> tuple[str, str, dict[str, int]]:
    quiet_line = brief.text(status, NOW, brief.UNICODE).split("\n\n")[-1]
    line = brief.line(status, NOW, brief.UNICODE)
    found = board.build(status, None, NOW, TODAY, brief.UNICODE)
    end = brief.closing(status, NOW)
    needs = {section.name: len(section.rows) for section in found.sections}["needs you"]
    assert end.startswith(f"{needs} need") or not needs or brief.unknown(status)
    assert ("nothing needs you" in line) == (end == "Nothing needs you.")
    return quiet_line, line, {section.name: len(section.rows) for section in found.sections}


def test_the_brief_the_status_line_and_the_board_agree():
    quiet_line, line, sections = counts_on_every_view(quiet())
    assert quiet_line.startswith("◐ 2 working · × 2 stopped · ○ 3 queued · nothing needs you")
    assert line == "◐ 2 working · nothing needs you"
    assert sections == {"needs you": 0, "working": 2, "stopped": 2, "queued": 3, "done today": 1}
    quiet_line, line, sections = counts_on_every_view(sample(hands=HANDS))
    assert quiet_line.startswith("◐ 2 working · × 1 stopped · ○ 2 queued · slots")
    assert line.startswith("● 2 need you")
    assert sections == {"needs you": 2, "working": 2, "stopped": 1, "queued": 2, "done today": 1}


@pytest.mark.parametrize("bad", [7, None, "x", [], {}, [7], {"ref": 7}])
def test_a_wrong_type_anywhere_is_skipped_not_fatal(bad):
    for key in ("items", "stories", "hands", "slots", "budget", "written_at", "stale_since", "feature"):
        standing.classify(sample(**{key: bad}), standing.filed(sample(**{key: bad})), TODAY)
    for field in ("ref", "state", "blocked_by", "stage", "completed_at", "title", "owner", "mine"):
        status = sample(stories=[{**sample()["stories"][3], field: bad}], hands=[{"ref": bad, "state": bad}])
        standing.classify(status, standing.filed(status), TODAY)


def test_a_started_story_with_no_live_hand_reads_stopped():
    found = kinds(sample(items=[]), standing.live([session("x", "ACME-17")]))
    assert found == [
        (standing.WORKING, "ACME-17"),
        (standing.STOPPED, "ACME-14"),
        (standing.STOPPED, "ACME-15"),
        (standing.QUEUED, "ACME-16"),
        (standing.QUEUED, "ACME-18"),
        (standing.QUEUED, "ACME-19"),
        (standing.MERGED, "ACME-13"),
    ]


def test_a_finished_draft_hand_leaves_its_story_queued_not_stopped():
    stories = [
        story("ACME-30", "Drafted", "Backlog", stage=stage("planning", 4), drafted=True, approved=False),
        story("ACME-31", "Planned by its hand", stage=stage("planning", 4), drafted=False, approved=True),
    ]
    status = sample(items=[], stories=stories, hands=[])
    hands = standing.live([session("x", "ACME-30", state="stopped", status=None), session("y", "ACME-31", "failed")])
    assert kinds(status, hands) == [(standing.STOPPED, "ACME-31"), (standing.QUEUED, "ACME-30")]
    rows = board.build(status, fleet.Fleet(list(hands_of(hands))), NOW, TODAY, brief.UNICODE).sections
    queued = next(s for s in rows if s.name == standing.QUEUED).rows
    assert [(r.ref, r.state) for r in queued] == [("ACME-30", "waits for approval")]


def hands_of(hands: dict[str, standing.Hand]) -> list[fleet.Session]:
    return [session(h.id, ref, state=h.state, status=None) for ref, h in hands.items()]


def test_a_failed_spike_off_the_board_surfaces():
    spikes = [
        fleet.Session("f", "spike-k9", "sid-f", "/w", at(9), "failed", None, None),
        fleet.Session("g", "spike-k8", "sid-g", "/w", at(9), "done", None, None),
    ]
    found = kinds(sample(items=[], stories=[]), standing.live(spikes))
    assert found == [(standing.STOPPED, "k9")]


@pytest.mark.parametrize("at_edge", ["9999-12-31T23:59:59-14:00", "0001-01-01T00:00:00+14:00"])
def test_a_time_out_of_range_reads_as_no_time(at_edge):
    assert standing.timestamp(at_edge) is None


def teammates() -> dict:
    stories = [
        story("ACME-20", "Receipts", owner="Sam", mine=False, stage=stage("checks", 5)),
        story("ACME-21", "Refunds", "Backlog", owner="Sam", mine=False),
    ]
    return sample(items=[], stories=stories, hands=[])


def test_a_teammates_story_is_theirs_not_stopped_or_queued():
    assert kinds(teammates(), standing.filed(teammates())) == [(standing.TEAM, "ACME-20"), (standing.TEAM, "ACME-21")]
    quiet_line, line, sections = counts_on_every_view(teammates())
    assert quiet_line.startswith("◐ 0 working · ○ 0 queued · nothing needs you")
    assert line == "◐ 0 working · nothing needs you"
    assert sections == {"needs you": 0, "team": 2}


def test_a_teammates_story_with_a_hand_here_or_an_item_is_this_persons():
    hands = standing.live([session("x", "ACME-20")])
    assert kinds(teammates(), hands)[0] == (standing.WORKING, "ACME-20")
    waiting = teammates() | {"items": [item("k20", "second-sign-off", "ACME-20", "Receipts", 2, "next")]}
    assert kinds(waiting, {})[0] == (standing.NEEDS, "ACME-20")


def test_a_teammates_story_whose_hand_here_was_stopped_is_theirs():
    hands = standing.live([session("x", "ACME-20", state="stopped", status=None)])
    assert kinds(teammates(), hands)[0] == (standing.TEAM, "ACME-20")


def test_a_put_off_item_still_needs_you_on_every_view():
    put_off = item("k14", "sign-off", "ACME-14", "Print every greeting", 14, "next") | {"put_off": True}
    status = sample(items=[put_off], hands=HANDS)
    _, line, sections = counts_on_every_view(status)
    assert line.startswith("● 1 needs you · sign-off ACME-14")
    assert sections["needs you"] == 1
    assert brief.closing(status, NOW) == "1 needs you: sign-off ACME-14."


def test_a_stale_state_reads_stale_on_every_view():
    status = quiet() | {"written_at": at(5), "stale_since": at(1)}
    quiet_line, line, _ = counts_on_every_view(status)
    hint = board.build(status, None, NOW, TODAY, brief.UNICODE).quiet
    assert "nothing was waiting as of 5m ago" in quiet_line
    assert hint == "nothing was waiting as of 5m ago"
    assert line == "○ Linear unreachable · state 5m old"


def test_an_unknown_person_is_never_an_all_clear_on_any_view():
    status = quiet() | {"person_unknown": True}
    shown, line, _ = counts_on_every_view(status)
    found = board.build(status, None, NOW, TODAY, brief.UNICODE)
    assert brief.text(status, NOW, brief.UNICODE).split("\n\n")[0] == brief.UNKNOWN
    assert "nothing needs you" not in shown
    assert line == found.lead[0] + " " + found.lead[1] == "● personal key unreadable · run /deckhand:setup"
    assert found.quiet == brief.UNKNOWN


def test_a_claude_code_below_the_floor_is_never_an_all_clear_on_any_view():
    floor = "Claude Code 2.1.1 is older than 2.1.345; update Claude Code"
    status = quiet() | {"floor": floor}
    shown, line, _ = counts_on_every_view(status)
    found = board.build(status, None, NOW, TODAY, brief.UNICODE)
    assert brief.text(status, NOW, brief.UNICODE).split("\n\n")[0] == f"no hand can start: {floor}"
    assert "nothing needs you" not in shown
    assert line == found.lead[0] + " " + found.lead[1] == "● 2 working · update Claude Code"
    assert found.quiet == f"no hand can start: {floor}"


def test_an_idle_hand_reads_as_stopped_never_working():
    idle = [{**h, "idle": True} if h["ref"] == "ACME-17" else h for h in HANDS]
    status = sample(items=[], hands=idle)
    filed = standing.filed(status)
    assert filed["ACME-17"].idle and not filed["ACME-15"].idle
    assert (standing.STOPPED, "ACME-17") in kinds(status, filed)
    assert kinds(status, standing.live(SESSIONS, frozenset({"ACME-17"}))) == kinds(status, filed)


def test_the_board_shows_an_idle_hand_as_idle_in_stopped():
    idle = [{**h, "idle": True} if h["ref"] == "ACME-17" else h for h in HANDS]
    status = sample(items=[], hands=idle)
    built = board.build(status, fleet.Fleet(SESSIONS), NOW, TODAY, brief.UNICODE)
    [stopped] = [section for section in built.sections if section.name == standing.STOPPED]
    [row] = [row for row in stopped.rows if row.ref == "ACME-17"]
    assert row.state.startswith("idle")


def test_the_working_section_holds_hands_that_hold_a_slot_or_retry():
    hands = standing.live(
        [
            session("a", "ACME-15"),
            session("b", "ACME-16", state="blocked", waiting_for=fleet.PERMISSION),
            session("c", "ACME-17", state="blocked"),
        ]
    )
    found = dict((ref, kind) for kind, ref in kinds(sample(items=[]), hands))
    assert (found["ACME-15"], found["ACME-16"], found["ACME-17"]) == (
        standing.WORKING,
        standing.WORKING,
        standing.WORKING,
    )
    idle = standing.live([session("c", "ACME-17", state="blocked", status="idle")])
    assert dict((ref, kind) for kind, ref in kinds(sample(items=[]), idle))["ACME-17"] == standing.STOPPED
    sessions = [session("a", "ACME-15"), session("b", "ACME-16", state="blocked", waiting_for=fleet.PERMISSION)]
    assert sum(fleet.holds_slot(s) for s in sessions) == 2


def test_a_working_session_with_no_status_holds_no_slot_anywhere():
    gone = session("c", "ACME-17", status=None)
    assert not fleet.holds_slot(gone)
    assert not standing.live([gone])["ACME-17"].holds
    filed = sample(items=[], hands=[{**filed_hand("hand-ACME-17", "ACME-17", "working"), "alive": False}])
    assert not standing.filed(filed)["ACME-17"].holds
    assert standing.filed(quiet())["ACME-15"].holds


def queued(kind: str, line: str, next: list[str], state: str = queue.ASKS, ref: str = "Alpha") -> dict:
    return {
        "key": f"k-{kind}-{state}",
        "kind": kind,
        "ref": ref,
        "title": ref,
        "since": at(5),
        "next": next,
        "head": None,
        "lines": [line],
        "put_off": False,
        "state": state,
    }


ASKS = {
    "finding": (review.DECISION, "P1 security api.py:3 leaks a key", ["decide context finding ACME-15 --finding f1"]),
    "review-cap": (review.DECISION, "3 plan review rounds left a P1 open", ["decide context review-cap ACME-15"]),
    "sign-off": (signoff.KIND, "ready to sign off at c2", ["/deckhand:signoff ACME-15"]),
    "second-sign-off": (signoff.SECOND, "a second sign-off is due", ["decide context second-sign-off ACME-15"]),
    "question": (asks.ANSWER, "Which queue?", ["decide context question q1 --story ACME-15"]),
    "config-edit": (asks.EDIT, "ruff.toml: add a rule", ["decide context config-edit ACME-15 --item e1"]),
    "prompt": (queue.PROMPT, "hand-ACME-15 waits on a permission prompt", ["decide context prompt id-a"]),
    "stalled": (stalls.STALLED, "its hand has written nothing", ["decide context stalled ACME-15"]),
    "after-merge": (chores.AFTER, "item 1: rotate the key", ["decide context after-merge ACME-15 --item 1"]),
    "crew-join": (crew.JOIN, "Alpha is open to join", ["decide context crew-join p1"]),
    "cut": (deadline.KIND, "Alpha is past its deadline", ["decide context cut p1"]),
    "spike-box": (timebox.KIND, "spike k1 ran out its time box", ["decide context spike-box k1"]),
    "close": (close.KIND, "Alpha is ready to release", ["decide context close p1"]),
    "policy": (clone_items.POLICY, "clone widgets has no hooks", []),
    "approval": ("planning", queue.READY, [queue.FEATURE_SKILL]),
}
WAITS = {
    "waiting on a spike": ("planning", "planning, waiting on the CORS spike", [queue.FEATURE_SKILL], queue.WAITING),
    "a spike to read": (
        queue.SPIKE,
        "spike answered, read it: CORS",
        ["https://x", queue.FEATURE_SKILL],
        queue.PLANNING,
    ),
    "a draft behind its hand": (
        "planning",
        "ACME-1: its draft waits on its question item",
        [queue.FEATURE_SKILL],
        queue.WAITING,
    ),
    "an unsaved section": ("planning", "planning", [queue.FEATURE_SKILL], queue.PLANNING),
}


def agree(status: dict, expected: int) -> None:
    entries = standing.classify(status, {})
    assert standing.counts(entries)[standing.NEEDS] == expected
    assert brief.line(status, NOW, brief.ASCII).startswith("! 1 needs you" if expected else "* ")
    assert ("nothing needs you" in brief.text(status, NOW, brief.ASCII)) is (not expected)
    assert len(board.build(status, None, NOW, TODAY, brief.ASCII).sections[0].rows) == expected
    assert brief.closing(status, NOW).startswith("1 needs you: ") is bool(expected)


@pytest.mark.parametrize("source", ASKS.values(), ids=ASKS.keys())
def test_needs_you_sources_agree(source: tuple[str, str, list[str]]):
    agree(sample(items=[queued(*source)], hands=[]), 1)


@pytest.mark.parametrize("source", WAITS.values(), ids=WAITS.keys())
def test_waiting_states_are_not_needs_you(source: tuple[str, str, list[str], str]):
    agree(sample(items=[queued(*source)], hands=[]), 0)


def mixed() -> dict:
    items = [
        queued("finding", "P1 security api.py:3 leaks a key", ["decide context finding ACME-15 --finding f1"]),
        queued("planning", "planning", [queue.FEATURE_SKILL], queue.PLANNING),
        queued("planning", "planning, waiting on the CORS spike", [queue.FEATURE_SKILL], queue.WAITING, "Beta"),
    ]
    return sample(items=items, hands=[])


def lines_of(text: str) -> list[str]:
    return text.split("\n\n")


def test_board_status_line_and_brief_agree_on_needs_you():
    status = mixed()
    found = board.build(status, None, NOW, TODAY, brief.ASCII)
    assert len(found.sections[0].rows) == 1
    assert brief.line(status, NOW, brief.ASCII).startswith("! 1 needs you")
    assert lines_of(brief.text(status, NOW, brief.ASCII))[:2] == ["## ! Alpha needs you", "**finding** | waiting 5m"]


def test_nothing_needs_you_while_only_planning_and_waiting_items_exist():
    status = mixed() | {"items": mixed()["items"][1:]}
    assert "nothing needs you" in brief.text(status, NOW, brief.ASCII)
    assert board.build(status, None, NOW, TODAY, brief.ASCII).sections[0].rows == ()


def test_a_planning_or_waiting_item_is_a_working_row_named_by_its_first_line():
    found = board.build(mixed(), None, NOW, TODAY, brief.ASCII)
    working = next(section for section in found.sections if section.name == standing.WORKING)
    rows = [(row.ref, row.state, row.tone) for row in working.rows if row.key.startswith("item:")]
    assert rows == [("Alpha", "planning", "working"), ("Beta", "planning, waiting on the CORS spike", "working")]


def test_an_asks_item_tops_a_planning_item_and_a_wait_never_tops():
    asks_item, planning, waiting = mixed()["items"]
    assert standing.asked([waiting, planning, asks_item])["key"] == asks_item["key"]
    assert standing.asked([waiting, planning])["key"] == planning["key"]
    assert standing.asked([waiting]) is None


def test_an_item_fixed_outside_the_session_is_never_the_top():
    policy = queued(clone_items.POLICY, "clone widgets has no hooks", [])
    planning = queued("planning", "planning", [queue.FEATURE_SKILL], queue.PLANNING)
    assert standing.asked([policy, planning])["key"] == planning["key"]
    assert standing.asked([policy]) is None


def test_a_change_its_hand_works_on_is_working_and_a_failing_start_needs_you():
    waits = item("k1", signoff.KIND, "ACME-16", "Orders", 5, "") | {"next": [], "state": queue.WAITING}
    waits["lines"] = ["ACME-16 waits on its hand, which has your words"]
    fails = item("k2", "start", "ACME-18", "ACME-18", 4, "") | {"next": [], "state": queue.ASKS}
    fails["lines"] = ["ACME-18 failed to start 3 times: Error: Invalid API key", "deckhand keeps retrying"]
    status = sample(items=[waits, fails], hands=HANDS)
    found = kinds(status, standing.filed(status))
    assert (standing.NEEDS, "ACME-18") in found and (standing.WORKING, "ACME-16") in found
    assert [i["ref"] for i in standing.needs(status["items"])] == ["ACME-18"]
    assert standing.asked(status["items"]) is None
    built = board.build(status, None, NOW, TODAY, brief.ASCII)
    rendered = "\n".join(line.text for line in frame.render(built, brief.ASCII, 120, None))
    assert "ACME-16 waits on its hand" in rendered and " ! ACME-18" in rendered
    assert brief.text(status, NOW, brief.UNICODE)


def test_a_stall_the_captain_restarts_is_filed_under_stopped():
    stall = queued(stalls.STALLED, "its hand is gone", ["ask apply ACME-15 --say --file ANSWER.md"], queue.PLANNING)
    status = sample(items=[stall], hands=[])
    [entry] = [e for e in standing.classify(status, {}) if e.item is not None]
    assert entry.kind == standing.STOPPED
    built = board.build(status, None, NOW, TODAY, brief.ASCII)
    [stopped] = [s for s in built.sections if s.name == standing.STOPPED]
    assert [r.tone for r in stopped.rows if r.key.startswith("item:")] == ["stopped"]


def test_the_captains_first_work_is_named_under_a_question_for_the_person():
    asks_item, planning, _ = mixed()["items"]
    assert standing.behind([planning, asks_item], asks_item)["key"] == planning["key"]
    assert standing.behind([planning], planning) is None
    assert standing.behind([asks_item], asks_item) is None


def waiting_on_a_story(**changes: object) -> dict:
    hands = [{**h, **changes} if h["ref"] == "ACME-17" else h for h in HANDS]
    status = sample(items=[], hands=hands)
    stories = [{**s, "blocked_by": ["ACME-15"]} if s["ref"] == "ACME-17" else s for s in status["stories"]]
    return status | {"stories": stories}


def test_a_hand_whose_story_waits_on_another_reads_as_waiting_and_names_it():
    status = waiting_on_a_story()
    assert (standing.WAITS, "ACME-17") in kinds(status, standing.filed(status))
    assert "○ ACME-17 waits for ACME-15 · × 1 stopped" in brief.text(status, NOW, brief.UNICODE)
    built = board.build(status, None, NOW, TODAY, brief.UNICODE)
    [section] = [section for section in built.sections if section.name == standing.WAITS]
    assert [(row.ref, row.state) for row in section.rows] == [("ACME-17", "waits for ACME-15")]


def test_a_hand_that_waits_for_an_answer_or_is_still_drafting_never_reads_as_waiting_on_a_story():
    asking = waiting_on_a_story(waiting_for="input needed")
    drafting = waiting_on_a_story()
    drafting["stories"] = [s | {"stage": {"name": "drafting"}} for s in drafting["stories"]]
    for status in (asking, drafting):
        assert (standing.WAITS, "ACME-17") not in kinds(status, standing.filed(status))


def test_a_failed_hand_reads_as_stopped_even_when_its_story_waits():
    status = waiting_on_a_story(state="failed")
    assert (standing.STOPPED, "ACME-17") in kinds(status, standing.filed(status))
