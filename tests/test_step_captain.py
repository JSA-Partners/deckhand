from __future__ import annotations

import io
import json
import shlex
import shutil
import sqlite3
import sys
import tempfile
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from deckhand import (
    answers,
    asks,
    checks,
    clone_items,
    close,
    config,
    features,
    fleet,
    launch,
    queue,
    reading,
    signoff,
    stalls,
    status,
    watch,
)
from deckhand.git import GitError
from deckhand.records import HAND, Record, iso
from deckhand.step import REGISTRY, Refusal
from deckhand.steps import captain
from deckhand.steps.captain import Captain
from deckhand.store import local
from deckhand.store import open as store_open
from deckhand.store.fake import FakeStore
from deckhand.store.local import default_path
from deckhand.store.state import STALE_AFTER, LocalState
from tests.shell import Shell, row
from tests.test_chores import released
from tests.test_clock import started
from tests.test_feature_approval import P1, approve_everything, setup
from tests.test_queue import SUMMARY, alpha, asked, summarized
from tests.test_queue import started as hand_started
from tests.test_stalls import stalled_items, stop_answered
from tests.test_status import AT, FACTS, write
from tests.test_status import snapshot as status_snapshot
from tests.test_step_hand import ME, building, clone, state

__all__ = ["clone", "state"]

DAY = datetime(2026, 11, 17, 12, tzinfo=UTC)
NOW = 1795000000.0


def beat(at: float = NOW) -> None:
    with LocalState(default_path()) as rows:
        rows.beat(4242, at)


def engine_wrote(
    store: FakeStore, shell: Shell | None = None, person: object = None, now: datetime = DAY, clock: float = NOW
) -> None:
    read = fleet.sessions(shell or Shell())
    found = reading.read(store, lambda: person or store, "ACME", read, config.local(), now)
    shown = status.snapshot(iso(int(clock * 1000)), "ACME", found.facts, found.waiting, read.sessions, found.me is None)
    write(answers.state_dir(), shown)
    beat(clock)


def output(args: list[str], capsys: pytest.CaptureFixture[str], clock: float = NOW) -> str:
    capsys.readouterr()
    Captain(Shell(), clock=lambda: clock).context(args)
    return capsys.readouterr().out


@pytest.fixture(autouse=True)
def as_captain(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DECKHAND_ROLE", "captain")


def owned() -> FakeStore:
    store = building()
    store.assign("s1", ME)
    store.assign("s2", ME)
    return store


def paragraphs(text: str) -> list[str]:
    return text.rstrip("\n").split("\n\n")


@pytest.mark.parametrize("args", [[], ["park"], ["release"], ["hold", "hold"], ["--json"]])
def test_captain_apply_takes_hold_alone(state: Path, args: list[str]):
    with pytest.raises(Refusal):
        REGISTRY["captain"].apply(args)
    with LocalState(state / "deckhand.db") as rows:
        assert rows.get(watch.HOLD) is None


def test_hold_sets_the_row_with_its_time(state: Path, capsys: pytest.CaptureFixture[str]):
    captain.Captain(clock=lambda: 1000.0).apply(["hold"])
    assert capsys.readouterr().out == "done\n"
    with LocalState(state / "deckhand.db") as rows:
        assert rows.get(watch.HOLD) == {"at": 1000.0}


def test_captain_context_takes_no_words(state: Path):
    with pytest.raises(Refusal, match="unknown argument hold"):
        Captain(Shell()).context(["hold"])


@pytest.mark.parametrize("flag", ["--brief", "--watch", "--count", "--team-key"])
def test_the_flags_of_a_reading_captain_are_gone(state: Path, flag: str):
    with pytest.raises(Refusal, match=f"unknown argument {flag}"):
        Captain(Shell()).context([flag])


class Raising:
    def __call__(self, *args: object) -> None:
        raise GitError(["claude", "agents"], 1, "the fleet was read")


def test_captain_context_reads_no_linear_and_no_fleet(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    store = owned()
    asked(store, "s1")
    engine_wrote(store)

    def opened(role: str, teams: object = None) -> None:
        raise AssertionError(f"the captain opened the {role} store")

    monkeypatch.setattr(store_open, "open_store", opened)
    capsys.readouterr()
    Captain(Raising(), clock=lambda: NOW).context([])
    shown = capsys.readouterr().out.splitlines()
    top = shown[shown.index("engine: running") + 1 :]
    assert top[:3] == ["ACME-1 Orders", "Which queue?", "options: Redis, SQS"]
    assert top[3].startswith("next: decide context question ")
    assert shown[0] == "## ● ACME-1 needs you"


def test_captain_context_with_a_stale_heartbeat_withholds_every_item(clone: Path, capsys: pytest.CaptureFixture[str]):
    store = owned()
    asked(store, "s1")
    engine_wrote(store)
    assert output([], capsys, clock=NOW + STALE_AFTER + 1) == f"engine: not running\n{captain.END} {captain.END_DOWN}\n"
    assert json.loads(output(["--json"], capsys, clock=NOW + STALE_AFTER + 1)) == {
        "engine": "engine: not running",
        "brief": None,
        "top": None,
        "own": None,
        "put_off": [],
        "talked": [],
        "cycle": [],
        "end": captain.END_DOWN,
        "settings": None,
    }


def test_captain_context_without_a_heartbeat_says_the_engine_is_not_running(state: Path, capsys):
    assert output([], capsys) == f"engine: not running\n{captain.END} {captain.END_DOWN}\n"


def test_a_running_engine_with_no_snapshot_yet_says_so(state: Path, capsys: pytest.CaptureFixture[str]):
    beat()
    assert output([], capsys).splitlines() == [
        "engine: running",
        "the engine has not read Linear yet",
        f"{captain.END} {captain.END_UNREAD}",
    ]


def test_the_brief_when_one_waits(clone: Path, capsys: pytest.CaptureFixture[str]):
    store = owned()
    asked(store, "s1")
    engine_wrote(store)
    later = datetime.fromisoformat(status.read(answers.state_dir())["items"][0]["since"]).timestamp() + 14 * 60
    beat(later)
    assert paragraphs(output([], capsys, clock=later))[:3] == [
        "## ● ACME-1 needs you",
        "**question** at planning · waiting 14m",
        "◐ 0 working · ○ 1 queued · slots 0/1 · Alpha day 1 of 7",
    ]


def test_the_brief_when_two_wait(clone: Path, capsys: pytest.CaptureFixture[str]):
    store = owned()
    asked(store, "s1")
    asked(store, "s2", "Which bus?")
    engine_wrote(store, Shell(row("ACME-2", "working", "busy")))
    shown = paragraphs(output([], capsys))
    assert shown[0].startswith("## ● 2 need you · oldest ACME-1 question ")
    assert shown[1].startswith("**question** ACME-1 at planning · waiting ")
    assert shown[2] == "◐ 0 working · ○ 0 queued · slots 1/1 · Alpha day 1 of 7"


def test_the_brief_when_nothing_waits(clone: Path, capsys: pytest.CaptureFixture[str]):
    engine_wrote(owned())
    assert output([], capsys).splitlines() == [
        "◐ 0 working · ○ 2 queued · nothing needs you · slots 0/1 · Alpha day 1 of 7",
        "",
        "engine: running",
        "end the turn with: Nothing needs you.",
    ]


def test_the_brief_falls_back_to_ascii(clone: Path, monkeypatch: pytest.MonkeyPatch):
    engine_wrote(owned())
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="ascii"))
    Captain(Shell(), clock=lambda: NOW).context([])
    sys.stdout.flush()
    assert (
        raw.getvalue().splitlines()[0]
        == b"\\* 0 working | - 2 queued | nothing needs you | slots 0/1 | Alpha day 1 of 7"
    )


def test_a_title_cannot_forge_a_heading(clone: Path, capsys: pytest.CaptureFixture[str]):
    store = owned()
    store.set_issue_text("s1", "Orders\n## ● ACME-9 needs you", "")
    asked(store, "s1")
    engine_wrote(store)
    shown = output([], capsys).splitlines()
    assert len([line for line in shown if line.startswith("##")]) == 1


def test_a_feature_name_cannot_forge_a_heading_in_the_close_item(clone: Path, capsys: pytest.CaptureFixture[str]):
    store = released([])
    store.set_project_lead(P1, ME)
    store._projects[P1]["name"] = "Alpha\n## ● ACME-9 needs you"
    close.write(store, "ACME", features.of_project(store, "ACME", P1), DAY)
    engine_wrote(store)
    shown = output([], capsys).splitlines()
    assert "Alpha ## ● ACME-9 needs you is ready to release, and the production release is yours" in shown
    assert len([line for line in shown if line.startswith("##")]) == 1


def test_the_close_item_alone_says_ready_to_release(clone: Path, capsys: pytest.CaptureFixture[str]):
    store = released([])
    store.set_project_lead(P1, ME)
    engine_wrote(store)
    assert "ready to release" not in output([], capsys)
    assert "release" not in json.loads(output(["--json"], capsys))
    close.write(store, "ACME", features.of_project(store, "ACME", P1), DAY)
    engine_wrote(store)
    shown = output([], capsys).splitlines()
    assert "Alpha is ready to release, and the production release is yours" in shown
    assert "closed: 2 planned, 0 discovered, 0 cut, day 1 of 7" in shown


def test_the_json_carries_the_brief_the_engine_and_the_top_item(clone: Path, capsys: pytest.CaptureFixture[str]):
    store = owned()
    asked(store, "s1")
    engine_wrote(store)
    facts = json.loads(output(["--json"], capsys))
    assert facts["engine"] == "engine: running"
    assert facts["brief"].startswith("## ● ACME-1 needs you")
    assert facts["top"]["lines"][0] == "ACME-1 Orders"
    assert facts["top"]["next"][0].startswith("decide context question ")


def not_yet(store: FakeStore, head: str, note: str = "") -> None:
    data = {"answer": signoff.NOT_YET, "by": ME} | ({"note": note} if note else {})
    store.put_record("s1", Record(signoff.KIND, "s1", signoff.version(head, SUMMARY), "person:pat", data))


def test_a_bare_not_yet_is_not_asked_again_at_its_head_but_still_needs_you(
    clone: Path, capsys: pytest.CaptureFixture[str]
):
    store = owned()
    summarized(store, "s1", "c2")
    engine_wrote(store)
    assert json.loads(output(["--json"], capsys))["top"]["next"] == ["/deckhand:signoff ACME-1"]
    not_yet(store, "c2")
    engine_wrote(store)
    facts = json.loads(output(["--json"], capsys))
    assert (facts["top"], facts["put_off"]) == (None, ["/deckhand:signoff ACME-1"])
    assert facts["brief"].startswith("## ● ACME-1 needs you")
    assert facts["end"] == "1 needs you: sign-off ACME-1."
    summarized(store, "s1", "c3")
    engine_wrote(store)
    facts = json.loads(output(["--json"], capsys))
    assert (facts["top"]["next"], facts["put_off"]) == (["/deckhand:signoff ACME-1"], [])


def test_a_prompt_answered_later_is_not_listed_as_waiting_for_words():
    later = queue.Item(queue.PROMPT, 2, "ACME-1", "Orders", AT, 0, ["hand-ACME-1 waits"], ["decide context prompt x"])
    shown = status_snapshot([replace(later, put_off=True)])
    assert captain._facts(shown, True, NOW)["put_off"] == []


def test_words_for_a_held_sign_off_leave_nothing_put_off(clone: Path, capsys: pytest.CaptureFixture[str]):
    store = owned()
    summarized(store, "s1", "c2")
    not_yet(store, "c2")
    not_yet(store, "c2", "Split the migration out.")
    engine_wrote(store)
    facts = json.loads(output(["--json"], capsys))
    assert (facts["top"], facts["put_off"]) == (None, [])


def test_an_unknown_person_is_never_an_all_clear(clone: Path, capsys: pytest.CaptureFixture[str]):
    class NoKey:
        def viewer(self):
            raise Refusal("no personal key")

    store = owned()
    asked(store, "s1")
    engine_wrote(store, person=NoKey())
    shown = paragraphs(output([], capsys))
    assert shown[:2] == [
        "cannot tell what needs you: the personal Linear key could not be read; run /deckhand:setup",
        "◐ 0 working · ○ 2 queued · slots 0/1 · Alpha day 1 of 7",
    ]
    assert line_of([], capsys) == "● personal key unreadable · run /deckhand:setup\n"
    out, _ = board_of([], capsys)
    assert out.splitlines()[0].startswith(" ● personal key unreadable · run /deckhand:setup · updated")
    assert "nothing needs you" not in out


def test_a_stale_snapshot_shows_when_linear_was_last_read(clone: Path, capsys: pytest.CaptureFixture[str]):
    store = owned()
    asked(store, "s1")
    engine_wrote(store)
    write(answers.state_dir(), status.stale(status.read(answers.state_dir()), iso(int(NOW * 1000)), "unreachable"))
    beat(NOW + 14 * 60)
    lines = output([], capsys, clock=NOW + 14 * 60).splitlines()
    assert lines[:3] == ["Linear unreachable; showing the state as of 14m ago", "", "## ● ACME-1 needs you"]


def test_a_teammates_started_story_is_never_a_stopped_hand(clone: Path, capsys: pytest.CaptureFixture[str]):
    store = owned()
    store.assign("s2", "someone-else")
    store.put_record("s2", Record(checks.KIND, "s2", "v1", HAND, {}))
    engine_wrote(store)
    assert output([], capsys).startswith("◐ 0 working · ○ 1 queued · nothing needs you")


def test_the_brief_shows_days_against_the_budget(clone: Path, capsys: pytest.CaptureFixture[str]):
    store = setup()
    started(store, "2026-11-16T09:00:00Z")
    engine_wrote(store, now=datetime(2026, 11, 20, 8, tzinfo=UTC))
    assert "Alpha day 4 of 7" in output([], capsys)
    engine_wrote(store, now=datetime(2026, 11, 23, 9, tzinfo=UTC))
    assert "Alpha day 7 of 7, past its deadline" in output([], capsys)


def test_the_half_week_line_is_printed_once_while_planning(clone: Path, capsys: pytest.CaptureFixture[str]):
    store = setup()
    started(store, "2026-11-16T09:00:00Z")
    engine_wrote(store, now=datetime(2026, 11, 18, 9, tzinfo=UTC))
    assert captain.SAY not in output([], capsys)
    engine_wrote(store, now=datetime(2026, 11, 20, 8, tzinfo=UTC))
    output(["--line"], capsys)
    output(["--json"], capsys)
    output(["--board"], capsys)
    shown = output([], capsys).splitlines()
    assert shown[-1] == f"{captain.SAY} Alpha has passed half of one week in planning"
    assert captain.SAY not in output([], capsys)


def test_a_building_feature_past_half_says_nothing(clone: Path, capsys: pytest.CaptureFixture[str]):
    store = building()
    started(store, "2026-11-16T09:00:00Z")
    engine_wrote(store, now=datetime(2026, 11, 20, 8, tzinfo=UTC))
    assert captain.SAY not in output([], capsys)


def test_a_build_order_cycle_is_a_line_for_the_person(clone: Path, capsys: pytest.CaptureFixture[str]):
    store = owned()
    store.relate("s1", "s2")
    store.relate("s2", "s1")
    engine_wrote(store)
    assert "build order cycle: ACME-1, ACME-2; break it in Linear" in output([], capsys).splitlines()
    assert json.loads(output(["--json"], capsys))["cycle"] == ["ACME-1", "ACME-2"]


FLOOR = "Claude Code 2.1.1 is older than 2.1.345, which a hand's sandbox settings are written for; update Claude Code"


def test_a_hands_plain_message_is_said_once_and_needs_nothing(clone: Path, capsys: pytest.CaptureFixture[str]):
    store = owned()
    store.put_record("s1", asks.said_record("s1", "The import needs a queue table first."))
    engine_wrote(store)
    line = f"{captain.SAY} ACME-1's hand says: The import needs a queue table first."
    assert line in output([], capsys).splitlines()
    assert line not in output([], capsys).splitlines()
    top = json.loads(output(["--json"], capsys))["top"]
    assert top["next"] == ["stories context", f"ask apply ACME-1 --say --file {launch.input_folder() / 'ANSWER.md'}"]
    assert "needs you:" not in output([], capsys)


def test_a_claude_code_below_the_floor_is_said_once_and_never_an_all_clear(
    clone: Path, capsys: pytest.CaptureFixture[str]
):
    store = owned()
    engine_wrote(store)
    with LocalState(default_path()) as rows:
        rows.put(status.SNAPSHOT, status.get(rows) | {"floor": FLOOR})
    shown = output([], capsys)
    assert f"no hand can start: {FLOOR}" in shown.split("\n\n")
    assert "nothing needs you" not in shown
    assert shown.splitlines()[-1] == f"{captain.SAY} no hand can start: {FLOOR}"
    asked(store, "s1")
    engine_wrote(store)
    with LocalState(default_path()) as rows:
        rows.put(status.SNAPSHOT, status.get(rows) | {"floor": FLOOR})
    ended = json.loads(output(["--json"], capsys))["end"]
    assert ended == f"1 needs you: question ACME-1; no hand can start: {FLOOR}."
    assert captain.SAY not in output([], capsys)


def test_board_refuses_arguments_it_cannot_combine(state: Path):
    for args in (["--watch"], ["--no-color"], ["--board", "--json"], ["--board", "--line"], ["--board", "--brief"]):
        with pytest.raises(Refusal):
            Captain(Shell(), clock=lambda: NOW).context(args)


DOWN = f"engine: not running\n{captain.END} {captain.END_DOWN}\n"
BAD_FILES = [
    {"shape": 1},
    {"written_at": "garbage"},
    {"items": [{"key": "k1", "kind": "sign-off", "ref": "ACME-1", "title": "t", "since": "bad"}]},
    {"slots": {}},
    {"budget": {"feature": "Alpha"}},
    {"stories": [{"ref": "ACME-1", "state": "Backlog", "stage": {"round": 1}}]},
]


@pytest.mark.parametrize("bad", BAD_FILES)
def test_a_malformed_snapshot_reads_as_none_yet(state: Path, bad: dict, capsys: pytest.CaptureFixture[str]):
    if bad.get("shape"):
        write(answers.state_dir(), bad)
    else:
        seeded(answers.state_dir(), **bad)
    beat()
    assert output([], capsys).splitlines() == [
        "engine: running",
        "the engine has not read Linear yet",
        f"{captain.END} {captain.END_UNREAD}",
    ]


def seeded(state: Path, **extra) -> None:
    found = {
        "shape": 3,
        "written_at": iso(int(NOW * 1000)),
        "team": "ACME",
        "feature": "Alpha",
        "budget": None,
        "slots": {"used": 0, "cap": 2},
        "items": [
            {"key": "k1", "kind": "sign-off", "ref": "ACME-1", "title": "t", "since": iso(int((NOW - 840) * 1000))}
        ],
        "stories": [],
        "hands": [],
        "stale_since": None,
        "person_unknown": False,
    }
    write(state, found | extra)


def line_of(args: list[str], capsys: pytest.CaptureFixture[str], shell: Shell | None = None) -> str:
    shell = shell or Shell()
    Captain(shell, clock=lambda: NOW).context(["--line", *args])
    assert shell.calls == []
    return capsys.readouterr().out


def test_line_reads_only_the_status_file(state: Path, capsys: pytest.CaptureFixture[str]):
    seeded(state)
    assert line_of([], capsys) == "● 1 needs you · sign-off ACME-1 14m\n"


def test_line_needs_no_team_key_or_credentials(state: Path, capsys: pytest.CaptureFixture[str]):
    seeded(state)
    Captain(clock=lambda: NOW).context(["--line"])
    assert capsys.readouterr().out.startswith("●")


def test_line_prints_nothing_without_a_file(state: Path, capsys: pytest.CaptureFixture[str]):
    assert line_of([], capsys) == ""


def test_line_prints_nothing_when_no_feature_is_open(state: Path, capsys: pytest.CaptureFixture[str]):
    seeded(state, feature=None)
    assert line_of([], capsys) == ""


def test_line_prints_nothing_for_a_damaged_file(state: Path, capsys: pytest.CaptureFixture[str]):
    seeded(state, written_at="yesterday")
    assert line_of([], capsys) == ""


def test_line_prints_nothing_when_the_state_dir_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    def fails() -> Path:
        raise Refusal("no state dir")

    monkeypatch.setattr(answers, "state_dir", fails)
    assert line_of([], capsys) == ""


def test_line_colors_only_when_asked(state: Path, capsys: pytest.CaptureFixture[str]):
    seeded(state)
    assert "\x1b" not in line_of([], capsys)
    assert line_of(["--color"], capsys).startswith("\x1b[31m")


@pytest.mark.parametrize("env", [{"NO_COLOR": "1"}, {"TERM": "dumb"}])
def test_line_honors_no_color_and_a_dumb_terminal(
    env: dict[str, str], state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    seeded(state)
    assert "\x1b" not in line_of(["--color"], capsys)


def test_line_refuses_arguments_it_cannot_combine(capsys: pytest.CaptureFixture[str]):
    for args in (["--line", "--json"], ["--color"], ["--line", "--bogus"]):
        with pytest.raises(Refusal):
            Captain(Shell(), clock=lambda: NOW).context(args)


def test_line_prints_nothing_on_stdout_through_the_cli_when_it_breaks(
    state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    from deckhand import cli

    def explode(_: Path) -> dict:
        raise RuntimeError("secret")

    monkeypatch.setattr(status, "read", explode)
    assert cli.main(["captain", "context", "--line"]) == 0
    assert capsys.readouterr().out == ""


def board_of(args: list[str], capsys: pytest.CaptureFixture[str], shell: Shell | None = None) -> tuple[str, str]:
    Captain(shell or Shell(), clock=lambda: NOW).context(["--board", *args])
    found = capsys.readouterr()
    return found.out, found.err


def test_board_prints_once_in_plain_text_off_a_terminal(state: Path, capsys: pytest.CaptureFixture[str]):
    seeded(state, stories=[{"ref": "ACME-2", "title": "Receipts", "state": "Backlog", "blocked_by": []}])
    shell = Shell(row("ACME-2", "working", "busy"))
    out, err = board_of([], capsys, shell)
    assert "\x1b" not in out and err == ""
    lines = out.splitlines()
    assert lines[0] == " ● 1 needs you · sign-off ACME-1 14m · updated 0s ago · Alpha · slots 0/2 · no captain running"
    assert any(line.split()[:3] == ["●", "ACME-1", "t"] for line in lines)
    assert any(line.split()[:3] == ["◐", "ACME-2", "Receipts"] for line in lines)
    assert [argv[:2] for argv, _ in shell.calls] == [["claude", "agents"]]


def test_board_shows_a_resumed_hand_under_a_title_of_its_own_as_working(state: Path, capsys):
    seeded(state, stories=[{"ref": "ACME-2", "title": "Receipts", "state": "Backlog", "blocked_by": []}])
    with LocalState(default_path()) as rows:
        rows.want("hand-ACME-2", "ACME-2", "s2", "story", "/w")
        rows.launched("hand-ACME-2", "07fc8010")
    titled = row("ACME-2", "working", "busy") | {"id": "07fc8010", "name": "acme-2 plan", "sessionId": "07fc-uuid"}
    out, _ = board_of([], capsys, Shell(titled))
    assert any(line.split()[:3] == ["◐", "ACME-2", "Receipts"] for line in out.splitlines())


def test_board_without_a_snapshot_says_linear_is_being_read(state: Path, capsys: pytest.CaptureFixture[str]):
    out, _ = board_of([], capsys)
    assert "reading Linear for the first time" in out


def tty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)


def test_board_is_styled_on_a_terminal(state: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    seeded(state)
    tty(monkeypatch)
    assert "\x1b[1;31m●\x1b[0m" in board_of([], capsys)[0]
    assert "\x1b" not in board_of(["--no-color"], capsys)[0]
    monkeypatch.setenv("NO_COLOR", "1")
    assert "\x1b" not in board_of([], capsys)[0]


def test_context_names_a_corrupt_record_file_through_the_cli_and_exits_zero(
    state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    from deckhand import cli

    state.mkdir(parents=True)
    (state / "deckhand.db").write_bytes(b"not a database, just some bytes" * 100)
    monkeypatch.setitem(REGISTRY, "captain", Captain(clock=lambda: NOW))
    assert cli.main(["captain", "context"]) == 0
    assert capsys.readouterr().out == f"deckhand: captain context: deckhand.db in the state folder {state} is corrupt\n"


def test_context_with_a_locked_record_file_prints_one_line_and_exits_zero(
    state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    from deckhand import cli

    state.mkdir(parents=True)
    monkeypatch.setattr(local, "BUSY_SECONDS", 0)
    holder = sqlite3.connect(state / "deckhand.db", isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    monkeypatch.setitem(REGISTRY, "captain", Captain(clock=lambda: NOW))
    try:
        assert cli.main(["captain", "context"]) == 0
    finally:
        holder.close()
    expected = f"deckhand: captain context: deckhand.db in the state folder {state} is locked by another process\n"
    assert capsys.readouterr().out == expected


def test_context_with_an_unreadable_record_file_prints_one_line_and_exits_zero(
    state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    from deckhand import cli

    LocalState(default_path()).close()
    (state / "deckhand.db").chmod(0)
    monkeypatch.setitem(REGISTRY, "captain", Captain(clock=lambda: NOW))
    try:
        assert cli.main(["captain", "context"]) == 0
    finally:
        (state / "deckhand.db").chmod(0o600)
    expected = f"deckhand: captain context: deckhand.db in the state folder {state} cannot be opened\n"
    assert capsys.readouterr().out == expected


def installed(settings: dict | str) -> Path:
    path = config.config_dir() / launch.CAPTAIN_SETTINGS
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(settings if isinstance(settings, str) else json.dumps(settings, indent=2) + "\n")
    return path


def written() -> dict:
    clones = config.local().clones.values()
    return launch.captain_settings(launch.protected(config.config_dir(), answers.state_dir()), clones=clones)


def test_captain_settings_this_version_writes_add_no_line(state: Path, capsys: pytest.CaptureFixture[str]):
    installed(written())
    assert output([], capsys) == DOWN


@pytest.mark.parametrize("setup_temp", ["sandbox", "other"])
def test_captain_settings_written_under_another_temp_folder_add_no_line(
    state: Path, tmp_path: Path, setup_temp: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    other = tmp_path / "setup-temp"
    other.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(launch.sandbox_tmp()[0] if setup_temp == "sandbox" else other))
    installed(written())
    monkeypatch.setattr(tempfile, "tempdir", None)
    assert output([], capsys) == DOWN


@pytest.mark.parametrize("settings", [{"permissions": {"allow": ["Read"]}}, "{not json"])
def test_out_of_date_captain_settings_say_to_run_setup(
    state: Path, settings: dict | str, capsys: pytest.CaptureFixture[str]
):
    installed(settings)
    assert output([], capsys) == f"engine: not running\n{captain.OUTDATED}\n{captain.END} {captain.END_DOWN}\n"
    assert "/deckhand:setup" in captain.OUTDATED


def test_captain_settings_that_still_open_focus_view_say_to_run_setup(state: Path, capsys: pytest.CaptureFixture[str]):
    installed(written() | {"viewMode": "focus"})
    assert captain.OUTDATED in output([], capsys)


def test_an_unreadable_install_file_still_prints_the_captain_context(
    state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    from deckhand import cli

    installed(written())

    def unreadable(*args: object) -> bool:
        raise OSError("unreadable")

    monkeypatch.setattr(launch, "captain_current", unreadable)
    capsys.readouterr()
    assert cli.main(["captain", "context"]) == 0
    out = capsys.readouterr().out
    assert out == DOWN
    assert "could not be read" not in out


def test_no_installed_captain_settings_add_no_line(state: Path, capsys: pytest.CaptureFixture[str]):
    assert output([], capsys) == DOWN


def test_a_released_feature_past_its_deadline_shows_no_deadline(clone: Path, capsys: pytest.CaptureFixture[str]):
    store = setup()
    approve_everything(store)
    for story in ("s1", "s2"):
        store.set_issue_state(story, "Done")
    engine_wrote(store, now=datetime(2026, 12, 1, tzinfo=UTC))
    shown = output([], capsys)
    assert "past its deadline" not in shown and "day 15 of 7" not in shown


def stall_context(item: queue.Item, capsys: pytest.CaptureFixture[str]) -> str:
    write(answers.state_dir(), status.snapshot(AT, "ACME", FACTS, [item], []))
    later = datetime.fromisoformat(item.at).timestamp() + 10 * 60
    beat(later)
    return output([], capsys, clock=later)


def test_a_hand_that_stalls_again_after_a_restart_prints_a_new_item(state: Path, capsys: pytest.CaptureFixture[str]):
    store = alpha()
    hand_started(store, "s1")
    [first] = stalled_items(store, {"ACME-1": 1})
    stop_answered(store, stalls.RESTART)
    hand_started(store, "s1")
    [second] = stalled_items(store, {"ACME-1": 1})
    before, after = stall_context(first, capsys), stall_context(second, capsys)
    assert before != after
    assert f"item: {status.item_key(first)}" in before.splitlines()
    assert f"item: {status.item_key(second)}" in after.splitlines()
    assert status.item_key(first) != status.item_key(second)


def test_a_stalled_draft_hand_is_the_captains_item_and_needs_no_person(state: Path, capsys: pytest.CaptureFixture[str]):
    from tests.test_feature_items import STOPPED, drafting
    from tests.test_queue import waiting

    found = waiting(drafting("s1"), sessions=STOPPED)
    write(answers.state_dir(), status.snapshot(AT, "ACME", FACTS, found, []))
    later = datetime.fromisoformat(found[0].at).timestamp() + 10 * 60
    beat(later)
    printed = output([], capsys, clock=later)
    assert "ACME-1 needs you" not in printed
    assert f"next: ask apply ACME-1 --say --file {launch.input_folder() / 'ANSWER.md'}" in printed.splitlines()
    assert "being written" not in printed


def feature_item(key: str, lines: list[str], next: list[str], state: str) -> dict:
    since = iso(int((NOW - 60) * 1000))
    found = {"key": key, "kind": "planning", "ref": "Alpha", "title": "Alpha", "since": since, "next": next}
    return found | {"head": None, "lines": lines, "put_off": False, "state": state}


WAIT = feature_item("k-wait", ["planning, waiting on the CORS spike"], [queue.FEATURE_SKILL], queue.WAITING)
UNSAVED = ["planning", "the Invariants section is not saved"]
PLAN = feature_item("k-plan", UNSAVED, [queue.FEATURE_SKILL], queue.PLANNING)
POLICY = {
    **feature_item("k-policy", ["hooks are missing", clone_items.POLICY_LINE], [], queue.ASKS),
    "kind": clone_items.POLICY,
}


def test_a_planning_item_is_still_the_captains_top_item(state: Path, capsys: pytest.CaptureFixture[str]):
    seeded(answers.state_dir(), items=[WAIT, PLAN])
    beat()
    facts = json.loads(output(["--json"], capsys))
    assert facts["top"]["key"] == PLAN["key"]
    assert "nothing needs you" in facts["brief"]


def test_a_wait_alone_is_never_the_captains_top_item(state: Path, capsys: pytest.CaptureFixture[str]):
    seeded(answers.state_dir(), items=[WAIT])
    beat()
    assert json.loads(output(["--json"], capsys))["top"] is None


def test_an_item_fixed_outside_the_session_is_said_once_and_never_asked(
    state: Path, capsys: pytest.CaptureFixture[str]
):
    seeded(answers.state_dir(), items=[POLICY, PLAN])
    beat()
    shown = output([], capsys).splitlines()
    assert "item: k-plan" in shown
    assert shown[-1] == f"{captain.SAY} hooks are missing; {clone_items.POLICY_LINE}"
    assert captain.SAY not in output([], capsys)


KEEPS = f"{captain.SAY} this has happened before:"


def test_what_keeps_coming_up_is_said_once_for_all_and_never_asked_or_rung(
    state: Path, capsys: pytest.CaptureFixture[str]
):
    folder = answers.state_dir()
    seeded(folder, items=[], recurring={"lens:red-team": 2, "missed:external": 2, "lens:tests": 8})
    beat()
    [line] = [shown for shown in output([], capsys).splitlines() if shown.startswith(KEEPS)]
    assert (
        "in 8 features, the tests review found problems; in 2 features, the red team review found problems;"
        " in 2 features, stories were added after approval because something outside the project changed." in line
    )
    assert "deckhand:" not in line
    assert KEEPS not in output([], capsys)
    seeded(folder, items=[], recurring={"lens:tests": 9, "lens:idiomatic": 2})
    [line] = [shown for shown in output([], capsys).splitlines() if shown.startswith(KEEPS)]
    assert "in 2 features, the idiomatic review found problems" in line and "tests" not in line
    read = status.read(folder)
    assert read is not None and watch.notes(read) == ()
    assert json.loads(output(["--json"], capsys))["top"] is None


def relaunched() -> str:
    settings = shlex.quote(str(config.config_dir() / launch.CAPTAIN_SETTINGS))
    tools = "--allowedTools Grep,Glob"
    return f"cd {shlex.quote(str(Path.cwd()))} && claude --settings {settings} {tools} --name captain /deckhand:captain"


@pytest.mark.parametrize("role", [None, "plain", "hand"])
def test_a_session_not_launched_as_the_captain_is_told_to_relaunch_with_the_line_copied(
    state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], role: str | None
):
    if role is None:
        monkeypatch.delenv("DECKHAND_ROLE")
    else:
        monkeypatch.setenv("DECKHAND_ROLE", role)
    beat()
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/pbcopy")
    piped, shell = [], Shell()

    def runner(argv, cwd=None, stdin=None):
        piped.append(stdin)
        return shell(argv, cwd, stdin)

    Captain(runner, clock=lambda: NOW).context([])
    line = relaunched()
    assert piped == [line, None] and shell.pasteboard == line
    assert capsys.readouterr().out == (
        f"this session is not the captain: quit it and start the captain with its launch line; copied: {line}\n"
    )


def test_a_second_run_outside_the_captain_prints_the_line_and_leaves_the_clipboard_alone(
    state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.delenv("DECKHAND_ROLE")
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/pbcopy")
    shell = Shell()
    Captain(shell, clock=lambda: NOW).context([])
    capsys.readouterr()
    shell.pasteboard = "the person's own copy"
    Captain(shell, clock=lambda: NOW).context([])
    line = relaunched()
    assert shell.pasteboard == "the person's own copy"
    assert capsys.readouterr().out.endswith(f"; copy this: {line}\n")


def test_without_a_clipboard_the_relaunch_line_is_printed_to_copy(
    state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.delenv("DECKHAND_ROLE")
    monkeypatch.setattr(shutil, "which", lambda name: None)
    shell = Shell()
    Captain(shell, clock=lambda: NOW).context([])
    line = relaunched()
    assert shell.calls == []
    assert capsys.readouterr().out.endswith(f"; copy this: {line}\n")


def test_outside_the_captain_the_captains_tab_opens_once_then_its_line_is_printed(
    state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.delenv("DECKHAND_ROLE")
    monkeypatch.setenv("KITTY_LISTEN_ON", "unix:/tmp/kitty-7")
    monkeypatch.setattr(shutil, "which", lambda name, path=None: f"/usr/bin/{name}")
    shell = Shell()
    Captain(shell, clock=lambda: NOW).context([])
    Captain(shell, clock=lambda: NOW).context([])
    line = relaunched()
    opened = [argv for argv, _ in shell.calls if argv[0] == "kitten"]
    launched = shlex.split(line)[4:]
    assert len(opened) == 1 and opened[0][-len(launched) :] == launched
    assert opened[0][opened[0].index("--cwd") + 1] == str(Path.cwd())
    assert capsys.readouterr().out.splitlines() == [
        f"{captain.RELAUNCH}; opened in a new tab: {line}",
        f"{captain.RELAUNCH}; copy this: {line}",
    ]


def test_a_captain_that_runs_lets_the_next_relaunch_open_a_tab_again(
    state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.delenv("DECKHAND_ROLE")
    monkeypatch.setenv("KITTY_LISTEN_ON", "unix:/tmp/kitty-7")
    beat()
    shell = Shell()

    def run(role: str | None, watcher: float | None = None) -> int:
        if watcher is not None:
            with LocalState(default_path()) as rows:
                rows.put(watch.WATCHER, {"at": watcher})
        if role is None:
            monkeypatch.delenv("DECKHAND_ROLE", raising=False)
        else:
            monkeypatch.setenv("DECKHAND_ROLE", role)
        Captain(shell, clock=lambda: NOW).context([])
        return len([argv for argv, _ in shell.calls if argv[0] == "kitten"])

    assert run(None) == 1
    assert run("captain") == 1 and run(None) == 1
    assert run("captain", watcher=NOW) == 1
    assert run(None, watcher=NOW - STALE_AFTER - 1) == 2


def test_a_running_captain_gets_no_second_tab(
    state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.delenv("DECKHAND_ROLE")
    monkeypatch.setenv("KITTY_LISTEN_ON", "unix:/tmp/kitty-7")
    with LocalState(default_path()) as rows:
        rows.put(watch.WATCHER, {"at": NOW})
    shell = Shell()
    Captain(shell, clock=lambda: NOW).context([])
    assert shell.calls == [] and capsys.readouterr().out.endswith("; copy this: " + relaunched() + "\n")


def test_a_running_captain_leaves_the_clipboard_alone_outside_it(
    state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.delenv("DECKHAND_ROLE")
    monkeypatch.setattr(shutil, "which", lambda name, path=None: f"/usr/bin/{name}")
    with LocalState(default_path()) as rows:
        rows.put(watch.WATCHER, {"at": NOW})
    shell = Shell()
    shell.pasteboard = "the person's own copy"
    Captain(shell, clock=lambda: NOW).context([])
    assert shell.pasteboard == "the person's own copy" and shell.calls == []
    assert capsys.readouterr().out == f"{captain.RELAUNCH}; copy this: {relaunched()}\n"


@pytest.mark.parametrize("args", [["--line"], ["--board"], ["--json"]])
def test_the_line_the_board_and_the_json_read_in_any_session(
    state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], args: list[str]
):
    monkeypatch.delenv("DECKHAND_ROLE")
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/pbcopy")
    shell = Shell()
    Captain(shell, clock=lambda: NOW).context(args)
    assert ["pbcopy"] not in [argv for argv, _ in shell.calls]
    assert "not the captain" not in capsys.readouterr().out


def test_a_stall_behind_a_question_is_printed_with_the_captains_input_folder(
    clone: Path, capsys: pytest.CaptureFixture[str]
):
    store = owned()
    asked(store, "s2")
    hand_started(store, "s1")
    store.put_record("s1", asks.said_record("s1", "It needs a table.", store.records("s1")))
    engine_wrote(store)
    lines = output([], capsys).splitlines()
    command = f"ask apply ACME-1 --say --file {launch.input_folder() / 'ANSWER.md'}"
    assert "next: decide context question" in "\n".join(lines)
    assert f"{captain.OWN} ACME-1's hand says: It needs a table." in lines
    assert f"{captain.OWN} run {command}" in lines
