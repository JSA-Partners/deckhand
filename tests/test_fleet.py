from __future__ import annotations

import json
import subprocess
from dataclasses import replace

from deckhand import config, fleet
from deckhand.fleet import Session
from deckhand.git import GitError
from deckhand.records import iso
from deckhand.store.local import default_path
from deckhand.store.state import HandRow, LocalState

ROWS = [
    {
        "pid": 100,
        "cwd": "/work/widgets",
        "kind": "interactive",
        "startedAt": 1795000000000,
        "sessionId": "00000000-0000-4000-8000-000000000001",
        "name": "captain",
        "status": "busy",
    },
    {
        "pid": 101,
        "cwd": "/work/widgets",
        "kind": "interactive",
        "startedAt": 1795000001000,
        "sessionId": "00000000-0000-4000-8000-000000000002",
        "name": "widgets-2e",
        "status": "waiting",
        "waitingFor": "input needed",
    },
    {
        "id": "aaaa0001",
        "cwd": "/work/widgets/.worktrees/acme-1-orders",
        "kind": "background",
        "startedAt": 1795000002000,
        "sessionId": "aaaa0001-0000-4000-8000-000000000003",
        "name": "hand-ACME-1",
        "state": "failed",
    },
    {
        "id": "aaaa0002",
        "pid": 102,
        "cwd": "/work/widgets/.worktrees/acme-1-orders",
        "kind": "background",
        "startedAt": 1795000003000,
        "sessionId": "aaaa0002-0000-4000-8000-000000000004",
        "name": "hand-ACME-1",
        "state": "working",
        "status": "busy",
    },
    {
        "id": "aaaa0003",
        "pid": 103,
        "cwd": "/work/widgets/.worktrees/acme-2-receipts",
        "kind": "background",
        "startedAt": 1795000004000,
        "sessionId": "aaaa0003-0000-4000-8000-000000000005",
        "name": "hand-ACME-2",
        "state": "blocked",
        "status": "waiting",
        "waitingFor": "permission prompt",
    },
    {
        "id": "aaaa0004",
        "pid": 104,
        "cwd": "/work/widgets/.worktrees/spike-0123456789ab",
        "kind": "background",
        "startedAt": 1795000005000,
        "sessionId": "aaaa0004-0000-4000-8000-000000000006",
        "name": "spike-0123456789ab",
        "state": "working",
        "status": "busy",
    },
]


class Agents:
    def __init__(self, stdout: str = json.dumps(ROWS), code: int = 0, error: bool = False) -> None:
        self.stdout, self.code, self.error = stdout, code, error
        self.argvs: list[list[str]] = []

    def __call__(self, argv, cwd=None, stdin=None):
        self.argvs.append(argv)
        if self.error:
            raise GitError("claude agents", -1, "claude not found")
        return subprocess.CompletedProcess(argv, self.code, self.stdout, "it broke")


def session(name: str, state: str, status: str | None, waiting_for: str | None = None, at: int = 0) -> fleet.Session:
    return fleet.Session(f"id-{name}", name, f"sid-{name}", "/w", iso(at), state, status, waiting_for)


def test_sessions_read_every_field_the_queue_uses():
    runner = Agents()
    read = fleet.sessions(runner)
    assert runner.argvs == [["claude", "agents", "--json", "--all"]]
    assert read.note == ""
    hand = read.sessions[3]
    assert hand == fleet.Session(
        "aaaa0002",
        "hand-ACME-1",
        "aaaa0002-0000-4000-8000-000000000004",
        "/work/widgets/.worktrees/acme-1-orders",
        "2026-11-18T11:06:43.000Z",
        "working",
        "busy",
        None,
    )
    assert (read.sessions[0].id, read.sessions[0].state) == ("", "")
    assert read.sessions[2].status is None


def test_newest_session_wins_for_a_name():
    hands = fleet.hands(fleet.sessions(Agents()).sessions)
    assert sorted(hands) == ["ACME-1", "ACME-2"]
    assert (hands["ACME-1"].id, hands["ACME-1"].state) == ("aaaa0002", "working")
    reversed_rows = fleet.hands(list(reversed(fleet.sessions(Agents()).sessions)))
    assert reversed_rows["ACME-1"].id == "aaaa0002"
    assert list(fleet.spikes(fleet.sessions(Agents()).sessions)) == ["0123456789ab"]
    assert (fleet.hand_name("ACME-1"), fleet.spike_name("0123456789ab")) == ("hand-ACME-1", "spike-0123456789ab")


def test_agents_failure_is_empty_fleet():
    for runner in (Agents(code=1), Agents(stdout="not json"), Agents(stdout='{"a": 1}'), Agents(error=True)):
        read = fleet.sessions(runner)
        assert read.sessions == []
        assert read.note.startswith("the fleet read failed")


def test_waiting_hand_frees_its_slot():
    assert fleet.slots_used(fleet.sessions(Agents()).sessions) == 3
    held = [
        session("hand-ACME-1", "working", "busy"),
        session("hand-ACME-2", "blocked", "waiting", "permission prompt"),
        session("hand-ACME-3", "blocked", "waiting", "input needed"),
        session("hand-ACME-4", "done", None),
        session("hand-ACME-5", "failed", None),
        session("spike-0123456789ab", "working", "busy"),
        session("widgets-2e", "working", "busy"),
    ]
    assert fleet.slots_used(held) == 3
    assert fleet.slots_used(held + [session("hand-ACME-1", "done", None, at=1)]) == 3


def test_only_working_or_permission_blocked_hands_hold_a_slot():
    assert fleet.holds_slot(session("hand-A", "working", "busy"))
    assert fleet.holds_slot(session("hand-A", "blocked", "waiting", "permission prompt"))
    assert not fleet.holds_slot(session("hand-A", "blocked", "waiting", "input needed"))
    assert not fleet.holds_slot(session("hand-A", "working", None))
    assert not fleet.holds_slot(session("hand-A", "failed", None))


def test_live_needs_a_status_and_a_working_state():
    assert fleet.live(session("hand-A", "working", "busy"))
    assert fleet.live(session("hand-A", "blocked", "waiting"))
    assert not fleet.live(session("hand-A", "working", None))
    assert not fleet.live(session("hand-A", "done", None))


def test_alive_is_any_status_and_live_needs_a_working_state():
    assert fleet.alive(session("hand-A", "idle", "idle", "input needed"))
    assert fleet.alive(session("hand-A", "blocked", "waiting"))
    assert not fleet.alive(session("hand-A", "failed", None))
    assert not fleet.live(session("hand-A", "idle", "idle", "input needed"))
    assert fleet.live(session("hand-A", "blocked", "waiting"))


def attaching(state: str = "working", started: int | None = 1795000000000) -> list[dict]:
    found = {"id": "bbbb0001", "name": "hand-ACME-1", "sessionId": "bbbb0001-uuid", "state": state}
    return [found | ({"startedAt": started} if started is not None else {})]


def test_a_session_working_with_no_status_is_alive_only_within_the_launch_grace():
    started = 1795000000.0
    soon = fleet.sessions(Agents(json.dumps(attaching())), lambda: started + fleet.LAUNCH_GRACE - 1).sessions
    assert fleet.alive(soon[0]) and fleet.live(soon[0]) and fleet.slots_used(soon) == 1
    late = fleet.sessions(Agents(json.dumps(attaching())), lambda: started + fleet.LAUNCH_GRACE).sessions
    assert not fleet.alive(late[0]) and fleet.slots_used(late) == 0
    for rows in (attaching("stopped"), attaching(started=None)):
        [found] = fleet.sessions(Agents(json.dumps(rows)), lambda: started + 1).sessions
        assert not fleet.alive(found)


def test_an_attaching_session_wins_over_an_older_stopped_one():
    stopped = Session("a1", "hand-ACME-1", "sid-a", "/w", "2026-11-18T11:00:00.000Z", "stopped", None, None)
    fresh = Session("a2", "hand-ACME-1", "sid-b", "/w", "2026-11-18T10:00:00.000Z", "working", None, None, True)
    assert fleet.hands([stopped, fresh])["ACME-1"].id == "a2"


def test_an_alive_session_wins_over_a_newer_stopped_one():
    working = Session("a1", "hand-ACME-1", "sid-a", "/w", "2026-11-18T10:00:00.000Z", "working", "busy", None)
    stopped = Session("a2", "hand-ACME-1", "sid-b", "/w", "2026-11-18T11:00:00.000Z", "stopped", None, None)
    assert fleet.hands([working, stopped])["ACME-1"].id == "a1"
    assert fleet.slots_used([working, stopped]) == 1


def resumed(short: str, name: str, status: str | None = "busy") -> Session:
    return Session(short, name, f"{short}-uuid", "/w", "2026-12-01T00:39:26.000Z", "working", status, None)


def hand_row(short: str | None, session: str | None) -> HandRow:
    return HandRow("hand-SBX-61", "SBX-61", "s1", "story", "/w", "2026-12-01T00:36:43.317Z", short, session, None, 2)


def test_a_resumed_session_under_a_new_title_is_read_as_its_hand():
    captain = Session("", "captain", "c-uuid", "/w", "", "", "idle", None)
    titled = resumed("07fc8010", "sbx-61 implementation plan")
    other = resumed("5e5e5e5e", "widgets-2e")
    read = fleet.claimed(fleet.Fleet([captain, titled, other]), {"hand-SBX-61": hand_row("07fc8010", None)}, "")
    assert [s.name for s in read.sessions] == ["captain", "hand-SBX-61", "widgets-2e"]
    assert fleet.hands(read.sessions)["SBX-61"].id == "07fc8010"
    assert fleet.slots_used(read.sessions) == 1


def test_a_session_is_read_as_its_hand_by_the_recorded_session_alone():
    titled = resumed("44dd336a", "sbx-61 keeper ledger tests")
    read = fleet.claimed(fleet.Fleet([titled]), {"hand-SBX-61": hand_row(None, "44dd336a-uuid")}, "")
    assert read.sessions[0] == replace(titled, name="hand-SBX-61")


def test_a_continued_session_is_attaching_only_within_the_grace_of_its_resume():
    resumed_at = 1795000000.0
    row = replace(hand_row("bbbb0001", "bbbb0001-uuid"), resumed=iso(int(resumed_at * 1000)))
    old_start = attaching(started=1700000000000)

    def read(rows: list[dict], at: float, hand: HandRow = row) -> Session:
        return fleet.claimed(fleet.sessions(Agents(json.dumps(rows)), lambda: at), {hand.name: hand}, "").sessions[0]

    assert fleet.alive(read(old_start, resumed_at + fleet.LAUNCH_GRACE - 1))
    assert not fleet.alive(read(old_start, resumed_at + fleet.LAUNCH_GRACE))
    assert not fleet.alive(read(attaching("stopped", 1700000000000), resumed_at + 1))
    assert not fleet.alive(read(old_start, resumed_at + 1, replace(row, short="cccc0002")))
    assert not fleet.alive(read(old_start, resumed_at + 1, replace(row, resumed=None)))


def test_a_failed_read_is_kept_as_it_is():
    failed = fleet.Fleet([], "the fleet read failed: claude agents printed no JSON")
    assert fleet.claimed(failed, {"hand-SBX-61": hand_row("07fc8010", None)}, "") == failed


def test_the_fleet_read_names_each_session_the_hand_rows_record():
    rows = [{"id": "07fc8010", "name": "sbx-61 implementation plan", "sessionId": "07fc8010-uuid", "status": "busy"}]
    with LocalState(default_path()) as state:
        state.want("hand-SBX-61", "SBX-61", "s1", "story", "/w")
        state.launched("hand-SBX-61", "07fc8010")
    read = fleet.read(Agents(json.dumps(rows)))
    assert [s.name for s in read.sessions] == ["hand-SBX-61"]


LISTED = [
    "ana.hand-ACME-1",
    "ben.hand-ACME-2",
    "ana.spike-0123456789ab",
    "ana.captain",
    "ben.captain",
    "hand-ACME-3",
    "widgets-2e",
    "v1.2 notes",
]


def listing(*names: str) -> Agents:
    rows = [
        {"id": f"id-{n}", "name": name, "sessionId": f"sid-{n}", "state": "working", "status": "busy"}
        for n, name in enumerate(names)
    ]
    return Agents(json.dumps(rows))


def operate(operator: str) -> None:
    directory = config.config_dir()
    directory.mkdir(parents=True, exist_ok=True)
    (directory / config.FILE).write_text(f'operator = "{operator}"\n')


def test_qualified_prefixes_only_a_set_operator():
    assert fleet.qualified("hand-ACME-1", "ana") == "ana.hand-ACME-1"
    assert fleet.qualified("captain", "") == "captain"


def test_sessions_keep_only_this_operators_names_stripped():
    operate("ana")
    read = fleet.read(listing(*LISTED))
    assert [(s.id, s.name) for s in read.sessions] == [
        ("id-0", "hand-ACME-1"),
        ("id-2", "spike-0123456789ab"),
        ("id-3", "captain"),
    ]
    captain = fleet.captain(read.sessions)
    assert captain is not None and captain.id == "id-3"


def test_an_unset_operator_reads_names_as_today_and_drops_prefixed_ones():
    read = fleet.read(listing(*LISTED))
    assert [s.name for s in read.sessions] == ["hand-ACME-3", "widgets-2e", "v1.2 notes"]
    assert fleet.captain(read.sessions) is None


def test_a_known_unprefixed_hand_is_kept_after_operator_is_set():
    operate("ana")
    with LocalState(default_path()) as state:
        state.want("hand-ACME-3", "ACME-3", "s3", "story", "/w")
        state.launched("hand-ACME-3", "id-0")
        state.want("hand-ACME-4", "ACME-4", "s4", "story", "/w")
    read = fleet.read(listing("hand-ACME-3", "hand-ACME-4", "hand-ACME-5", "ana.hand-ACME-6"))
    assert [(s.id, s.name) for s in read.sessions] == [
        ("id-0", "hand-ACME-3"),
        ("id-1", "hand-ACME-4"),
        ("id-3", "hand-ACME-6"),
    ]


def test_a_claimed_session_keeps_its_row_name_whatever_operator_it_lists_under():
    titled = resumed("07fc8010", "ben.sbx-61 implementation plan")
    read = fleet.claimed(fleet.Fleet([titled]), {"hand-SBX-61": hand_row("07fc8010", None)}, "ana")
    assert [s.name for s in read.sessions] == ["hand-SBX-61"]


def test_a_second_claim_of_a_read_keeps_what_the_first_kept():
    operate("ana")
    first = fleet.read(listing(*LISTED))
    assert fleet.claimed(first, {}, "ana") == first


def test_two_engines_on_one_machine_never_list_each_others_hands(tmp_path, monkeypatch):
    agents = listing(*LISTED)
    found = {}
    for operator in ("ana", "ben"):
        monkeypatch.setenv("DECKHAND_CONFIG_DIR", str(tmp_path / f"{operator}-config"))
        monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path / f"{operator}-state"))
        operate(operator)
        found[operator] = fleet.read(agents).sessions
    assert {o: sorted(fleet.hands(s)) for o, s in found.items()} == {"ana": ["ACME-1"], "ben": ["ACME-2"]}
    assert {o: sorted(fleet.spikes(s)) for o, s in found.items()} == {"ana": ["0123456789ab"], "ben": []}
    captains = {o: fleet.captain(s) for o, s in found.items()}
    assert {o: c.id if c else None for o, c in captains.items()} == {"ana": "id-3", "ben": "id-4"}
