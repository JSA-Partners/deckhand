from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from deckhand import fleet
from deckhand.actions import (
    Attach,
    CheckFloor,
    Close,
    ClosePull,
    Flush,
    Launch,
    ProjectStatus,
    Resume,
    RetireMerge,
    SettleMerge,
    Stop,
)
from deckhand.features import Feature
from deckhand.lines import Floor, Lines, Said, Stories, Waiting
from deckhand.retry import RETRY_AFTER

NAME = "hand-ACME-1"


def launch() -> Launch:
    return Launch(NAME, "ACME-1", "story", Path("/clone"), None, "viewer-1")


def resume() -> Resume:
    return Resume(NAME, "abc12345", "/clone", "Go on.", ())


def test_alternating_launch_and_resume_never_lowers_the_backoff():
    lines = Lines()
    lines.heard(launch(), "cannot fetch origin", 100.0)
    lines.heard(launch(), "cannot fetch origin", 200.0)
    lines.heard(launch(), "cannot fetch origin", 300.0)
    lines.heard(resume(), "cannot resume", 400.0)
    assert lines.backoff() == {NAME: (3, 400.0)}


def test_a_name_that_failed_once_counts_one_try():
    lines = Lines()
    lines.heard(resume(), "cannot resume", 50.0)
    assert lines.backoff() == {NAME: (1, 50.0)}


def test_a_wait_keeps_the_first_pace_and_clears_once_the_launch_lands():
    lines = Lines()
    lines.heard(launch(), Waiting.CLAIM, 100.0)
    lines.heard(launch(), Waiting.CLAIM, 160.0)
    assert (lines.backoff(), lines.newest()) == ({NAME: (1, 160.0)}, "")
    lines.heard(launch(), None, 220.0)
    assert lines.backoff() == {}


def attach() -> Attach:
    return Attach("mirror:s1", "mirror:s1:https://x", "d1", "s1", "https://x", "Plan approved by Ada", "", ())


def test_a_failed_mirror_backs_off_across_a_settle_until_it_lands():
    lines = Lines()
    lines.heard(attach(), "mirror:s1: network: Linear is unreachable", 100.0)
    lines.settle(fleet.Fleet([]), Stories(frozenset(), frozenset(), frozenset()))
    assert lines.backing_off(attach(), 110.0)
    assert not lines.backing_off(attach(), 100.0 + RETRY_AFTER)
    assert lines.newest() == "mirror:s1: network: Linear is unreachable"
    lines.heard(attach(), None, 200.0)
    assert not lines.backing_off(attach(), 201.0)
    assert lines.newest() == ""


def test_a_failed_mirror_stays_backed_off_when_its_sibling_on_the_story_lands():
    lines = Lines()
    sign = Attach("mirror:s1", "mirror:s1:https://github.com/c2", "d2", "s1", "https://github.com/c2", "S", "", ())
    lines.heard(attach(), "mirror:s1: network: Linear is unreachable", 100.0)
    lines.heard(sign, None, 101.0)
    assert lines.backing_off(attach(), 110.0)
    assert not lines.backing_off(sign, 110.0)


def test_a_failed_mirror_no_longer_due_clears_on_a_good_read_and_one_still_due_stays():
    lines = Lines()
    old = Attach("mirror:s1", "mirror:s1:https://github.com/c1", "d1", "s1", "https://github.com/c1", "S", "", ())
    lines.heard(old, "mirror:s1: network: Linear is unreachable", 100.0)
    lines.settle(fleet.Fleet([]), Stories(frozenset(), frozenset(), frozenset()), mirrors=frozenset({old.key}))
    assert lines.newest() == "mirror:s1: network: Linear is unreachable"
    lines.settle(fleet.Fleet([]), Stories(frozenset(), frozenset(), frozenset()), mirrors=frozenset())
    assert lines.newest() == "" and not lines.backing_off(old, 101.0)


def test_a_refused_project_status_backs_off_keeps_its_line_while_due_and_clears_once_shown():
    lines = Lines()
    status = ProjectStatus("mirror:p1", "mirror:p1:status", "started", "p1", "started")
    lines.heard(status, "mirror:p1: the workspace has no started project status", 100.0)
    lines.settle(fleet.Fleet([]), Stories(frozenset(), frozenset(), frozenset()), mirrors=frozenset({status.key}))
    assert lines.backing_off(status, 110.0)
    assert lines.newest() == "mirror:p1: the workspace has no started project status"
    lines.settle(fleet.Fleet([]), Stories(frozenset(), frozenset(), frozenset()), mirrors=frozenset())
    assert lines.newest() == "" and not lines.backing_off(status, 111.0)


# The last held feature has left the read, so only a leaving feature's mirrors are known.
def test_a_failed_mirror_no_longer_due_clears_with_no_held_story():
    lines = Lines()
    lines.heard(attach(), "mirror:s1: network: Linear is unreachable", 100.0)
    lines.settle(fleet.Fleet([]), None, mirrors=frozenset())
    assert lines.newest() == ""


def test_a_failed_flush_never_backs_off_here_and_outlives_a_settle():
    lines = Lines()
    lines.heard(Flush(), "Linear did not take the records for ACME-1 yet: network: down", 100.0)
    lines.settle(fleet.Fleet([]), Stories(frozenset(), frozenset(), frozenset()))
    assert not lines.backing_off(Flush(), 100.0)
    assert lines.newest() == "Linear did not take the records for ACME-1 yet: network: down"
    lines.heard(Flush(), None, 200.0)
    assert not lines.backing_off(Flush(), 200.0) and lines.newest() == ""


def test_a_landed_stop_shows_its_line_a_while_and_a_plain_stop_shows_nothing():
    lines, stories = Lines(), Stories(frozenset(), frozenset(), frozenset({NAME}))
    lines.heard(Stop(NAME, "abc12345", "unheard", (1,)), None, 100.0)
    assert lines.newest() == ""
    said = "ACME-1 now belongs to bob; its hand is stopped"
    lines.heard(Stop(NAME, "abc12345", said, say=said), None, 100.0)
    lines.settle(fleet.Fleet([]), stories, now=100.0 + RETRY_AFTER / 2)
    assert lines.newest() == said
    lines.settle(fleet.Fleet([]), stories, now=100.0 + RETRY_AFTER)
    assert lines.newest() == ""


def test_a_failed_stop_backs_off_while_its_session_is_still_listed_working():
    lines, stories = Lines(), Stories(frozenset(), frozenset({NAME}), frozenset({NAME}))
    stop = Stop(NAME, "abc12345", "unstarted")
    lines.heard(stop, "ACME-1: claude stop failed: no", 100.0)
    silent = fleet.Session("abc12345", NAME, "sid", "/w", "", "working", None, None)
    lines.settle(fleet.Fleet([silent]), stories, now=101.0)
    assert lines.backing_off(stop, 101.0) and lines.newest() == "ACME-1: claude stop failed: no"
    lines.settle(fleet.Fleet([replace(silent, state="stopped")]), stories, now=102.0)
    assert not lines.backing_off(stop, 102.0) and lines.newest() == ""


def test_a_landed_fresh_launch_shows_where_the_old_work_is_kept():
    lines, stories = Lines(), Stories(frozenset(), frozenset({NAME}), frozenset({NAME}))
    said = "ACME-1 came back; a fresh hand starts, and any earlier local work is kept at refs/deckhand/stale/ACME-1/x"
    lines.heard(Launch(NAME, "ACME-1", "story", Path("/c"), None, "me", backup="refs/x", say=said), None, 100.0)
    lines.settle(fleet.Fleet([]), stories, now=100.0 + RETRY_AFTER / 2)
    assert lines.newest() == said


def test_a_failed_pull_close_backs_off_across_a_settle_until_it_lands():
    close = ClosePull("pull:ACME-2", "s2", "ACME-2", "Alpha", Path("/clone"), "acme-2-receipts")
    lines = Lines()
    lines.heard(close, "ACME-2: gh pr failed: HTTP 502", 100.0)
    lines.settle(fleet.Fleet([]), Stories(frozenset(), frozenset(), frozenset()))
    assert lines.backing_off(close, 110.0)
    lines.heard(close, None, 200.0)
    assert not lines.backing_off(close, 201.0)


def test_a_pull_left_open_is_said_a_while_and_never_backs_off():
    close = ClosePull("pull:ACME-2", "s2", "ACME-2", "Alpha", Path("/clone"), "acme-2-receipts")
    lines, stories = Lines(), Stories(frozenset(), frozenset(), frozenset())
    said = "ACME-2 was cut from Alpha; pull request #9 is not a draft and stays open for you to close or merge"
    lines.heard(close, Said(said), 100.0)
    assert not lines.backing_off(close, 101.0) and lines.backoff() == {}
    lines.settle(fleet.Fleet([]), stories, now=100.0 + RETRY_AFTER / 2)
    assert lines.newest() == said
    lines.settle(fleet.Fleet([]), stories, now=100.0 + RETRY_AFTER)
    assert lines.newest() == ""


def test_a_failed_close_backs_off_across_a_settle_until_it_lands():
    close = Close("p1", "ACME", Feature({"id": "p1", "name": "Alpha"}))
    lines = Lines()
    lines.heard(close, "close:p1: network: Linear is unreachable", 100.0)
    lines.settle(fleet.Fleet([]), Stories(frozenset(), frozenset(), frozenset()))
    assert lines.backing_off(close, 110.0)
    assert lines.newest() == "close:p1: network: Linear is unreachable"
    lines.heard(close, None, 200.0)
    assert not lines.backing_off(close, 201.0)


def waiting(finished: bool = False) -> Stories:
    return Stories(frozenset({NAME} if finished else ()), frozenset({NAME}), frozenset({NAME}))


def test_a_failed_merge_check_stays_and_backs_off_until_the_story_finishes():
    check = SettleMerge("merged:ACME-1", "s1", "ACME-1", "acme-1-orders", Path("/clone"))
    lines = Lines()
    lines.heard(check, "merged:ACME-1: gh pr view failed: auth", 100.0)
    lines.settle(fleet.Fleet([]), waiting(), now=101.0)
    assert lines.newest() == "merged:ACME-1: gh pr view failed: auth"
    assert lines.backing_off(check, 101.0)
    lines.settle(fleet.Fleet([]), waiting(finished=True), now=102.0)
    assert lines.newest() == ""


def test_a_failed_retire_stays_until_it_lands_or_linear_reopens_the_story():
    retire = RetireMerge("retire:ACME-1", "s1", "ACME-1")
    lines = Lines()
    lines.heard(retire, "retire:ACME-1: network: Linear is unreachable", 100.0)
    lines.settle(fleet.Fleet([]), waiting(finished=True), now=101.0)
    assert lines.newest() == "retire:ACME-1: network: Linear is unreachable"
    assert lines.backing_off(retire, 101.0)
    lines.settle(fleet.Fleet([]), waiting(), now=102.0)
    assert lines.newest() == ""
    lines.heard(retire, "retire:ACME-1: network: Linear is unreachable", 200.0)
    lines.heard(retire, None, 300.0)
    assert lines.newest() == "" and not lines.backing_off(retire, 301.0)


def test_a_rewound_clock_brings_every_mark_back_to_now():
    close = ClosePull("pull:ACME-2", "s2", "ACME-2", "Alpha", Path("/clone"), "acme-2-receipts")
    lines = Lines()
    lines.heard(close, "ACME-2: gh pr failed: HTTP 502", 5000.0)
    lines.rewind(100.0)
    assert lines.backing_off(close, 100.0 + RETRY_AFTER / 2)
    assert not lines.backing_off(close, 100.0 + RETRY_AFTER)


OLD = "Claude Code 2.1.1 is older than 2.1.345; update Claude Code"


def spike_launch() -> Launch:
    return Launch("spike-6378fa555e8d", "6378fa555e8d", "spike", Path("/clone"), None, "viewer-1")


def test_a_floor_refusal_is_named_without_its_hand_until_a_start_lands():
    lines = Lines()
    lines.heard(launch(), Floor(f"ACME-1: {OLD}", OLD), 100.0)
    assert lines.floor() == OLD and lines.newest() == f"ACME-1: {OLD}"
    assert lines.backoff() == {NAME: (1, 100.0)}
    lines.heard(resume(), "ACME-1: claude --version failed: timed out after 30 seconds", 200.0)
    assert lines.floor() == OLD
    lines.heard(resume(), None, 300.0)
    assert lines.floor() is None and lines.backoff() == {}


def test_a_floor_no_start_wants_clears_once_a_paced_check_meets_it():
    lines = Lines()
    lines.heard(spike_launch(), Floor(f"6378fa555e8d: {OLD}", OLD), 100.0)
    lines.settle(fleet.Fleet([]), Stories(frozenset(), frozenset(), frozenset()), now=101.0)
    assert lines.recheck(110.0) and not lines.recheck(110.0 + RETRY_AFTER - 1)
    lines.heard(CheckFloor(), Floor(f"floor: {OLD}", OLD), 111.0)
    lines.heard(CheckFloor(), "floor: claude --version failed: timed out after 120 seconds", 112.0)
    assert lines.floor() == OLD and lines.newest() == f"6378fa555e8d: {OLD}"
    assert lines.recheck(110.0 + RETRY_AFTER)
    lines.heard(CheckFloor(), None, 200.0)
    assert lines.floor() is None and lines.newest() == ""


def test_no_check_is_due_while_no_floor_is_held():
    assert not Lines().recheck(100.0)


def test_a_clock_stepped_back_brings_the_floor_check_back_to_now():
    lines = Lines()
    lines.heard(launch(), Floor(f"ACME-1: {OLD}", OLD), 100.0)
    assert lines.recheck(5000.0)
    lines.rewind(100.0)
    assert lines.recheck(100.0 + RETRY_AFTER)


def spike() -> Launch:
    return Launch("spike-k1", "k1", "spike", Path("/clone"), None, "viewer-1")


def test_a_spike_launch_failure_clears_once_the_spike_is_answered():
    lines = Lines()
    lines.heard(spike(), "the k1 spike starting, retrying", 100.0)
    stories = Stories(frozenset(), frozenset(), frozenset())
    lines.settle(fleet.Fleet([]), stories)
    assert lines.newest() == "the k1 spike starting, retrying"
    lines.settle(fleet.Fleet([]), replace(stories, spikes_done=frozenset({"spike-k1"})))
    assert (lines.newest(), lines.backoff()) == ("", {})


def test_a_spike_launch_failure_clears_once_a_retry_lands():
    lines = Lines()
    lines.heard(spike(), "the k1 spike starting, retrying", 100.0)
    lines.heard(spike(), None, 160.0)
    assert (lines.newest(), lines.backoff()) == ("", {})


def test_a_seed_backs_off_only_when_it_failed():
    from deckhand.actions import Seed

    seed = Seed("seed:ACME-1", "s1", Path("/clone/.worktrees/acme-1-orders"), "b0", "r1", ())
    lines = Lines()
    lines.heard(seed, "seed:ACME-1: database is locked", 100.0)
    assert lines.backing_off(seed, 101.0)
    lines.heard(seed, None, 200.0)
    assert not lines.backing_off(seed, 201.0)
