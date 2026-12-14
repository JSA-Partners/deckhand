from __future__ import annotations

from datetime import UTC, datetime

import pytest

from deckhand import answers, brief, feature_items, features, fleet, status, timebox
from deckhand.fleet import Fleet, Session
from deckhand.linear.meter import clock
from deckhand.queue import Item
from deckhand.records import iso
from tests.test_queue import put_off_at, spiked
from tests.test_reading import teammate_feature
from tests.test_status import FACTS


@pytest.mark.parametrize(
    ("seconds", "shown"),
    [
        (-5, "<1m"),
        (0, "<1m"),
        (59, "<1m"),
        (60, "1m"),
        (14 * 60 + 59, "14m"),
        (3600, "1h"),
        (2 * 3600 + 5 * 60, "2h 5m"),
        (86399, "23h 59m"),
        (86400, "1d"),
        (3 * 86400 + 7200, "3d"),
    ],
)
def test_age(seconds: float, shown: str):
    assert brief.age(seconds) == shown


def test_elapsed_from_a_record_time():
    assert brief.elapsed("1970-01-01T00:01:00.000Z", 90.5) == 30.5


NOW = 1795000000.0
STAGE = {"name": "plan review", "round": 2, "since": "2026-11-20T09:00:00.000Z"}


def at(minutes_ago: float) -> str:
    return iso(int((NOW - minutes_ago * 60) * 1000))


def item(ref: str, kind: str, minutes_ago: float | None, head: str | None = None, title: str = "Orders") -> dict:
    since = at(minutes_ago) if minutes_ago is not None else None
    return {"key": f"k-{ref}-{kind}", "kind": kind, "ref": ref, "title": title, "since": since, "head": head}


def story(ref: str, state: str = "In Progress", name: str = "planning") -> dict:
    return {"ref": ref, "title": "t", "state": state, "owner": "Pat", "blocked_by": [], "stage": STAGE | {"name": name}}


def budget(**changes) -> dict:
    found = {"feature": "Alpha", "project": "p1", "days_used": 4, "budget_days": 7, "half": True, "over": False}
    return found | {"recorded": True} | changes


def held(items: list[dict], **extra) -> dict:
    stories = [story("ACME-1", name="plan review"), story("ACME-2"), story("ACME-3"), story("ACME-4", "Done")]
    base = {
        "written_at": at(0),
        "feature": "Alpha",
        "budget": budget(),
        "slots": {"used": 1, "cap": 2},
        "items": items,
        "stories": stories,
        "stale_since": None,
    }
    return base | extra


def lines(text: str) -> list[str]:
    return [line for line in text.split("\n\n")]


def test_one_waiting_with_a_head():
    found = brief.text(
        held([item("ACME-2", "sign-off", 14, head="c2f00d1234567890")], hands=[hand("working", "ACME-3")]),
        NOW,
        brief.UNICODE,
    )
    assert lines(found) == [
        "## ● ACME-2 needs you",
        "**sign-off** at c2f00d123456 · waiting 14m",
        "◐ 1 working · × 1 stopped · ○ 0 queued · slots 1/2 · Alpha day 4 of 7",
    ]


def test_one_waiting_shows_the_story_stage():
    found = brief.text(held([item("ACME-1", "question", 3)]), NOW, brief.UNICODE)
    assert lines(found)[1] == "**question** at plan review 2 · waiting 3m"


def test_two_waiting_name_the_count_and_the_oldest():
    waiting = [item("ACME-1", "question", 3), item("ACME-2", "sign-off", 14, head="c2f00d1234567890")]
    found = lines(brief.text(held(waiting), NOW, brief.UNICODE))
    assert found[0] == "## ● 2 need you · oldest ACME-2 sign-off 14m"
    assert found[1] == "**question** ACME-1 at plan review 2 · waiting 3m"
    assert found[2] == "◐ 0 working · ○ 1 queued · slots 1/2 · Alpha day 4 of 7"


def test_a_put_off_item_alone_asks_for_words():
    found = lines(brief.text(held([item("ACME-2", "sign-off", 14) | {"put_off": True}]), NOW, brief.UNICODE))
    assert found[:2] == ["## ● ACME-2 needs you", "sign-off ACME-2 put off; give words"]


def test_nothing_waiting_is_only_the_quiet_line():
    found = brief.text(held([], hands=[hand("working")]), NOW, brief.UNICODE)
    assert lines(found) == ["◐ 1 working · ○ 2 queued · nothing needs you · slots 1/2 · Alpha day 4 of 7"]


def test_an_item_with_no_time_or_detail():
    found = lines(brief.text(held([item("Alpha", "planning", None)], feature=None, budget=None), NOW, brief.UNICODE))
    assert found[1] == "**planning**"
    assert found[2] == "◐ 0 working · × 1 stopped · ○ 2 queued · slots 1/2"


def test_ascii_glyphs():
    found = lines(brief.text(held([item("ACME-1", "question", 3), item("ACME-2", "finding", 5)]), NOW, brief.ASCII))
    assert found[0] == "## ! 2 need you | oldest ACME-2 finding 5m"
    assert found[2] == "\\* 0 working | - 1 queued | slots 1/2 | Alpha day 4 of 7"
    assert all(line.isascii() for line in found)


@pytest.mark.parametrize(
    ("encoding", "shown"),
    [("utf-8", brief.UNICODE), ("UTF8", brief.UNICODE), ("ascii", brief.ASCII), (None, brief.ASCII)],
)
def test_glyphs_follow_the_encoding(encoding: str | None, shown: brief.Glyphs):
    assert brief.glyphs(encoding) == shown


def test_unreachable_leads_with_the_age_of_the_last_state():
    stale = held([item("ACME-1", "question", 20)], written_at=at(14), stale_since=at(10))
    found = lines(brief.text(stale, NOW, brief.UNICODE, ["network: could not reach Linear"]))
    assert found[0] == "Linear unreachable; showing the state as of 14m ago"
    assert found[1] == "## ● ACME-1 needs you"
    assert found[-1] == "network: could not reach Linear"


def test_an_unreachable_empty_state_is_not_an_all_clear():
    stale = held([], written_at=at(14), stale_since=at(10))
    found = lines(brief.text(stale, NOW, brief.UNICODE))
    assert found == [
        "Linear unreachable; showing the state as of 14m ago",
        "◐ 0 working · × 1 stopped · ○ 2 queued · nothing was waiting as of 14m ago · slots 1/2 · Alpha day 4 of 7",
    ]


def test_unreachable_with_no_earlier_state():
    assert brief.text(None, NOW, brief.UNICODE) == "Linear unreachable; no earlier state"


def test_notes_follow_the_quiet_line():
    found = lines(brief.text(held([]), NOW, brief.UNICODE, ["no personal key"]))
    assert found[1] == "no personal key"


def test_clean_drops_control_and_separator_characters():
    assert brief.clean("a\nb\tc d​e\x7f") == "a b c d e"


def hand(state: str, ref: str = "ACME-1") -> dict:
    return {"name": f"hand-{ref}", "ref": ref, "state": state, "waiting_for": None, "started_at": at(60)}


def test_line_when_two_wait():
    waiting = [item("ACME-14", "sign-off", 14), item("ACME-2", "finding", 30)]
    assert brief.line(held(waiting), NOW, brief.UNICODE) == "● 2 need you · sign-off ACME-14 14m"


def test_line_when_one_waits_with_no_time():
    assert brief.line(held([item("ACME-2", "question", None)]), NOW, brief.UNICODE) == "● 1 needs you · question ACME-2"


def test_line_when_only_hands_work():
    found = held([], hands=[hand("working"), hand("blocked", "ACME-2"), hand("stopped", "ACME-3")])
    assert brief.line(found, NOW, brief.UNICODE) == "◐ 1 working · nothing needs you"


def test_line_counts_no_hand_off_the_board_and_no_finished_story():
    found = held([], hands=[hand("working", "OTHER-9"), hand("working", "ACME-4")])
    assert brief.line(found, NOW, brief.UNICODE) == "◐ 0 working · nothing needs you"


def test_line_is_empty_with_no_feature():
    assert brief.line(held([], feature=None, budget=None), NOW, brief.UNICODE) == ""


def test_line_for_a_stale_file():
    assert (
        brief.line(held([], written_at=at(12), stale_since=at(10)), NOW, brief.UNICODE)
        == "○ Linear unreachable · state 12m old"
    )


def test_a_long_rate_limit_pause_names_its_end_not_a_stale_captain():
    until = NOW + 20 * 60
    for extra in ({}, {"stale_since": at(40)}):
        found = held([], written_at=at(45), limited_until=iso(int(until * 1000)), **extra)
        assert brief.line(found, NOW, brief.UNICODE) == f"○ Linear limited until {clock(until)}"


def test_a_fresh_snapshot_under_a_limit_keeps_its_items_and_names_the_limit():
    until = NOW + 600
    found = held([item("ACME-2", "question", 3)], limited_until=iso(int(until * 1000)))
    assert brief.line(found, NOW, brief.UNICODE) == f"● 1 needs you · ACME-2 · limited until {clock(until)}"
    quiet = held([], limited_until=iso(int(until * 1000)))
    assert brief.line(quiet, NOW, brief.UNICODE).endswith(f"working · limited until {clock(until)}")


def test_a_lifted_limit_is_not_shown():
    found = held([], written_at=at(45), limited_until=at(1))
    assert brief.line(found, NOW, brief.UNICODE) == "○ captain stale 45m"


def test_line_for_an_old_file():
    found = held([item("ACME-1", "question", 3)], written_at=at(31))
    assert brief.line(found, NOW, brief.UNICODE) == "○ captain stale 31m"


def test_line_stays_fresh_at_thirty_minutes():
    assert brief.line(held([], written_at=at(30)), NOW, brief.UNICODE).startswith("◐")


def test_line_ascii():
    assert brief.line(held([item("ACME-2", "finding", 5)]), NOW, brief.ASCII) == "! 1 needs you | finding ACME-2 5m"


def test_line_never_passes_fifty_characters():
    found = held([item("ACME-" + "9" * 40, "second-sign-off", 500)])
    shown = brief.line(found, NOW, brief.UNICODE)
    assert len(shown) == 50
    assert shown.startswith("\u25cf 1 needs you \u00b7 second-sign-off ACME-") and shown.endswith(" 8h 20m")


def test_line_cleans_a_ref():
    assert "\x1b" not in brief.line(held([item("AC\x1b[31mME", "question", 1)]), NOW, brief.UNICODE)


def test_line_color_marks_needs_working_and_stale():
    needs = brief.line(held([item("ACME-1", "question", 1)]), NOW, brief.UNICODE, color=True)
    working = brief.line(held([], hands=[hand("working")]), NOW, brief.UNICODE, color=True)
    stale = brief.line(held([], written_at=at(40)), NOW, brief.UNICODE, color=True)
    assert needs.startswith("\x1b[31m") and needs.endswith("\x1b[0m")
    assert working.startswith("\x1b[32m")
    assert stale.startswith("\x1b[2m")


def test_line_is_never_colored_without_the_flag():
    assert "\x1b" not in brief.line(held([item("ACME-1", "question", 1)]), NOW, brief.UNICODE)


def test_color_flag_is_dropped_for_no_color_and_a_dumb_terminal():
    assert brief.colored({}) is True
    assert brief.colored({"NO_COLOR": "1"}) is False
    assert brief.colored({"NO_COLOR": ""}) is True
    assert brief.colored({"TERM": "dumb"}) is False


def test_a_rejected_key_reads_as_unauthorized_not_unreachable():
    stale = held([], written_at=at(14), stale_since=at(10), stale_why="unauthorized")
    assert brief.text(stale, NOW, brief.UNICODE).splitlines()[0] == "Linear refused the key; run setup"
    other = held([], written_at=at(14), stale_since=at(10), stale_why="unreachable")
    assert brief.text(other, NOW, brief.UNICODE).splitlines()[0].startswith("Linear unreachable")


def feature(name: str, owner: str | None, waiting_on: str | None = None) -> dict:
    return {"name": name, "owner": owner, "phase": "building", "mine": waiting_on is None, "waiting_on": waiting_on}


def test_brief_names_each_open_feature_with_its_owner():
    found = lines(brief.text(held([], features=[feature("Alpha", "Pat"), feature("Beta", "Sam")]), NOW, brief.UNICODE))
    assert found[-2:] == ["Alpha, owned by Pat", "Beta, owned by Sam"]


def test_a_feature_level_item_for_another_operator_reads_waiting_on_name():
    waiting = [feature("Alpha", "Pat"), feature("Beta", "Sam", waiting_on="Sam")]
    found = lines(brief.text(held([], features=waiting), NOW, brief.UNICODE))
    assert found[-2:] == ["Alpha, owned by Pat", "Beta, owned by Sam · waiting on Sam"]


def test_a_lone_unowned_feature_adds_no_line():
    found = brief.text(held([], features=[feature("Alpha", None)]), NOW, brief.UNICODE)
    assert "Alpha, " not in found and lines(found) == lines(brief.text(held([]), NOW, brief.UNICODE))


def test_a_feature_past_its_deadline_says_so():
    found = lines(brief.text(held([], budget=budget(days_used=9, over=True)), NOW, brief.UNICODE))
    assert found[-1].endswith(" · slots 1/2 · Alpha day 9 of 7, past its deadline")


def test_every_open_feature_shows_its_own_day_count():
    other = feature("Beta", "Sam") | {"budget": budget(feature="Beta", project="p2", days_used=8, over=True)}
    mine = feature("Alpha", "Pat") | {"budget": budget()}
    found = lines(brief.text(held([], features=[mine, other]), NOW, brief.UNICODE))
    assert found[-3].endswith(" · Alpha day 4 of 7")
    assert found[-2:] == ["Alpha, owned by Pat", "Beta, owned by Sam · day 8 of 7, past its deadline"]


def test_a_second_feature_shows_its_day_count_with_no_owner():
    other = feature("Beta", None) | {"budget": budget(feature="Beta", project="p2", days_used=2)}
    found = lines(brief.text(held([], features=[feature("Alpha", None), other]), NOW, brief.UNICODE))
    assert found[-2:] == ["Alpha", "Beta · day 2 of 7"]


def test_a_second_features_budget_read_from_linears_dates_is_noted():
    other = feature("Beta", "Sam") | {"budget": budget(feature="Beta", project="p2", recorded=False)}
    found = lines(brief.text(held([], features=[feature("Alpha", "Pat"), other]), NOW, brief.UNICODE))
    assert "the budget of Beta is not recorded; read from Linear's dates" in found


def test_a_budget_read_from_linears_dates_is_noted():
    found = lines(brief.text(held([], budget=budget(recorded=False)), NOW, brief.UNICODE))
    assert found[-1] == "the budget of Alpha is not recorded; read from Linear's dates"


def test_the_brief_lists_a_teammates_stories_with_owner_blockers_and_stage():
    _, snapshot = teammate_feature()
    text = brief.text(snapshot, 1795000000.0, brief.ASCII)
    assert text.splitlines()[-2:] == [
        "ACME-3 Three | viewer-2 | building",
        "ACME-4 Refunds by email | viewer-2 | blocked by ACME-3",
    ]
    assert "Beta, owned by viewer-2" in text


def test_a_merge_linear_lags_on_prints_its_drift_line():
    lagging = story("ACME-4", "Done") | {"linear_state": "In Review"}
    status = held([], stories=[lagging], team_stories=[story("ACME-9", "Done") | {"linear_state": "Backlog"}])
    found = lines(brief.text(status, NOW, brief.UNICODE))
    assert found[-2:] == [
        "ACME-4 merged on GitHub; Linear still shows In Review, which is Linear's to move",
        "ACME-9 merged on GitHub; Linear still shows Backlog, which is Linear's to move",
    ]


FLOOR = "Claude Code 2.1.1 is older than 2.1.345; update Claude Code"


def test_the_floor_takes_only_the_place_of_nothing_needs_you():
    quiet = held([], floor=FLOOR)
    assert brief.line(quiet, NOW, brief.UNICODE).endswith(" working · update Claude Code")
    assert brief.line(quiet, NOW, brief.UNICODE).startswith("● ")
    asked = held([item("ACME-2", "question", 3)])
    assert brief.line(asked | {"floor": FLOOR}, NOW, brief.UNICODE) == brief.line(asked, NOW, brief.UNICODE)
    until = NOW + 600
    limited = held([item("ACME-2", "question", 3)], limited_until=iso(int(until * 1000)), floor=FLOOR)
    assert brief.line(limited, NOW, brief.UNICODE) == f"● 1 needs you · ACME-2 · limited until {clock(until)}"
    short = held([item("A-2", "spike", None)], floor=FLOOR)
    assert brief.line(short, NOW, brief.UNICODE) == "● 1 needs you · spike A-2 · update Claude Code"


def test_a_prompt_answered_later_gives_the_top_to_the_box_of_the_same_spike():
    store, _, key = spiked(answers.state_dir())
    waits = Session("id-s", fleet.spike_name(key), "sid", "/w", at(30), "blocked", "busy", fleet.PERMISSION)
    put_off_at("id-s", iso(int((NOW - 60) * 1000)))
    feature = features.open_feature(store, "ACME")
    asked = feature_items.spike_prompts(feature, Fleet([waits]), {}, datetime.fromtimestamp(NOW, UTC))
    box = Item(timebox.KIND, timebox.RANK, key, "the spike", at(5), 0, ["ran past its box"], ["decide context x"])
    shown = status.snapshot(at(0), "ACME", FACTS, [*asked, box], [waits])
    found = lines(brief.text(shown, NOW, brief.UNICODE))
    assert found[0].startswith("## ● 2 need you")
    assert found[1].startswith(f"**{timebox.KIND}** ")
