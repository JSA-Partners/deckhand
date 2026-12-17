from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from deckhand import (
    answers,
    asks,
    config,
    features,
    fleet,
    queue,
    reading,
    resting,
    stalls,
    standing,
    status,
    wakes,
    watch,
)
from deckhand import idle as idling
from deckhand.actions import Launch, Post, Resume, Stop
from deckhand.policy import Policy
from deckhand.reconcile import Facts, reconcile
from deckhand.shown import held as shown_held
from deckhand.slots import used
from deckhand.store.fake import FakeStore
from deckhand.store.state import HandRow, Message
from tests.shell import Shell, row
from tests.test_captain_flow import Flow
from tests.test_engine import Rig
from tests.test_reconcile import (
    ME,
    P1,
    T,
    add_blocker,
    alone,
    at,
    facts,
    headed,
    held,
    merged_with_two_open,
    started,
    summarized,
)
from tests.test_step_hand import clone, configure

__all__ = ["clone"]

OVER = at(T - 60)
OPENED = at(T - 120)
REST = [{"type": "assistant"}, {"type": "system", "subtype": "turn_duration"}]
WATCH = {"kind": "monitor", "label": resting.WATCHER}


@pytest.fixture(autouse=True)
def claude(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    return home


def recorded(
    home: Path, ref: str, lines: list[dict] = REST, fan: tuple[dict, ...] = (WATCH,), **flight: object
) -> None:
    transcript = home / "projects" / "-w" / f"sid-{ref}.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text("".join(json.dumps(line) + "\n" for line in lines))
    job = home / "jobs" / f"id-{ref}" / "state.json"
    job.parent.mkdir(parents=True, exist_ok=True)
    open_tasks = sum("doneAt" not in task for task in fan)
    job.write_text(
        json.dumps({"state": "working", "fan": fan, "inFlight": {"tasks": open_tasks, "queued": 0} | flight})
    )


def ended(ref: str, issue: str = "s1", **changes: object) -> HandRow:
    return held(ref, issue=issue, **({"turn_started": OPENED, "turn_ended": OVER} | changes))


def working(ref: str, state: str = "working") -> dict:
    return row(ref, state, "busy", at=int((T - 600) * 1000))


def seen(found: Facts) -> Facts:
    read = fleet.claimed(replace(found.read, read_at=found.now), found.hands, "")
    idle = idling.idle(read, found.hands, found.pending, found.now, 0.0, resting.closed)
    return replace(found, read=read, idle=idle)


def plan(*blocks: tuple[str, str], labels: dict[str, str] | None = None) -> FakeStore:
    store = alone()
    store.assign("s2", ME)
    store.assign("s1", ME)
    for label in ("widgets", "gadgets"):
        store.add_repository_label("ACME", label)
    if any("s3" in pair for pair in blocks):
        store.create_issue("s3", "ACME", "Refunds", "Outcome: a refund is paid.", P1, ["widgets"])
    for blocker, waiting in blocks:
        store.relate(blocker, waiting)
    return store


def names(actions: list, kind: type) -> list[str]:
    return [a.name for a in actions if isinstance(a, kind)]


def message(post: Post, seq: int = 1, **changes: object) -> Message:
    return replace(Message(seq, post.key, post.name, post.kind, post.body, at(T), None, None), **changes)


def test_the_watcher_is_the_plugins_own_monitor():
    [monitor] = json.loads((Path(__file__).parent.parent / "monitors" / "monitors.json").read_text())
    assert monitor["description"] == resting.WATCHER


def test_a_hand_whose_turn_is_over_rests_whatever_claude_code_calls_it(claude: Path):
    recorded(claude, "ACME-1", fan=(WATCH, {"kind": "agent", "label": "lens", "doneAt": 1}))
    for state in ("working", "blocked"):
        found = seen(facts(alone(), working("ACME-1", state), hands=(ended("ACME-1"),)))
        [session] = found.read.sessions
        assert session.resting and not fleet.holds_slot(session) and not fleet.retrying(session)
        assert used(found) == 0


@pytest.mark.parametrize(
    "lines, fan, flight",
    [
        ([*REST, {"type": "user"}], (WATCH,), {}),
        ([*REST, {"type": "queue-operation"}], (WATCH,), {}),
        (REST, (WATCH, {"kind": "agent", "label": "Branch round 1"}), {}),
        (REST, (WATCH, {"kind": "shell", "label": "uv run pytest"}), {}),
        (REST, ({"kind": "monitor", "label": "the long check"},), {}),
        (REST, (WATCH,), {"tasks": 2}),
        (REST, (WATCH, {"kind": "shell", "label": "uv run pytest"}), {"tasks": 1}),
        (REST, (WATCH,), {"queued": 1}),
        (REST, (WATCH,), {"tasks": None}),
    ],
)
def test_a_hand_with_anything_still_running_holds_its_slot(claude: Path, lines, fan, flight):
    recorded(claude, "ACME-1", lines, fan, **flight)
    assert used(seen(facts(alone(), working("ACME-1"), hands=(ended("ACME-1"),)))) == 1


@pytest.mark.parametrize(
    "stamps",
    [{"turn_started": at(T - 30)}, {"turn_ended": None}, {"resumed": at(T - 30)}, {"short": "id-other"}],
)
def test_a_turn_opened_or_resumed_since_holds_its_slot(claude: Path, stamps: dict):
    recorded(claude, "ACME-1")
    hand = ended("ACME-1")
    hand = replace(hand, **stamps)
    assert used(seen(facts(alone(), working("ACME-1"), hands=(hand,)))) == 1


def test_a_hand_with_no_readable_job_file_holds_its_slot(claude: Path):
    recorded(claude, "ACME-1")
    job = claude / "jobs" / "id-ACME-1" / "state.json"
    for text in ("{", "[]", "{}", '{"inFlight": null}'):
        job.write_text(text)
        assert used(seen(facts(alone(), working("ACME-1"), hands=(ended("ACME-1"),)))) == 1
    job.unlink()
    assert used(seen(facts(alone(), working("ACME-1"), hands=(ended("ACME-1"),)))) == 1


@pytest.mark.parametrize("cap", [1, 2])
def test_one_waiting_hand_leaves_the_cap_to_its_blocker(clone: Path, claude: Path, cap: int):
    store = plan(("s3", "s1"))
    started(store)
    recorded(claude, "ACME-1")
    others = [working(f"ACME-{n}") for n in range(9, 8 + cap)]
    found = seen(facts(store, working("ACME-1"), *others, hands=(ended("ACME-1"),), cap=cap))
    assert used(found) == cap - 1
    assert names(reconcile(found, store), Launch) == ["hand-ACME-3"]


def test_the_blocker_may_sit_in_another_repository(clone: Path, claude: Path, tmp_path: Path):
    store = plan()
    store.assign("s2", "someone-else")
    started(store)
    add_blocker(store, tmp_path, "gadgets")
    recorded(claude, "ACME-1")
    base = facts(store, working("ACME-1"), hands=(ended("ACME-1"),))
    other = next(iter(base.clones.values()))
    clones = dict(base.clones) | {"gadgets": other}
    found = reconcile(seen(replace(base, clones=clones)), store)
    assert len(names(found, Launch)) == 1


@pytest.mark.parametrize("cap", [1, 2])
def test_two_waiting_hands_leave_every_slot_free(clone: Path, claude: Path, cap: int):
    store = plan(("s3", "s1"), ("s3", "s2"))
    for issue, ref in (("s1", "ACME-1"), ("s2", "ACME-2")):
        started(store, issue)
        recorded(claude, ref)
    hands = (ended("ACME-1"), ended("ACME-2", "s2"))
    found = seen(facts(store, working("ACME-1"), working("ACME-2"), hands=hands, cap=cap))
    assert used(found) == 0
    assert names(reconcile(found, store), Launch) == ["hand-ACME-3"]


@pytest.mark.parametrize("cap", [1, 2])
def test_a_chain_starts_only_its_last_story(clone: Path, claude: Path, cap: int):
    store = plan(("s2", "s1"), ("s3", "s2"))
    started(store)
    recorded(claude, "ACME-1")
    sessions, hands = [working("ACME-1")], [ended("ACME-1")]
    assert names(reconcile(seen(facts(store, *sessions, hands=tuple(hands), cap=cap)), store), Launch) == [
        "hand-ACME-3"
    ]
    started(store, "s2")
    recorded(claude, "ACME-2")
    sessions, hands = [*sessions, working("ACME-2")], [*hands, ended("ACME-2", "s2")]
    assert names(reconcile(seen(facts(store, *sessions, hands=tuple(hands), cap=cap)), store), Launch) == [
        "hand-ACME-3"
    ]
    store.set_issue_state("s3", "Done")
    found = reconcile(seen(facts(store, *sessions, hands=tuple(hands), cap=cap)), store)
    assert set(names(found, Post)) == {"hand-ACME-2"}


def test_a_waiting_hand_past_the_idle_limit_is_left_alone(clone: Path, claude: Path):
    store = plan(("s2", "s1"))
    started(store)
    recorded(claude, "ACME-1")
    for later in (601, 86400):
        for state in ("working", "blocked"):
            for restarts in (0, 1):
                hand = ended("ACME-1", restarts=restarts)
                found = seen(facts(store, working("ACME-1", state), hands=(hand,), now=T + later))
                mine = [a for a in reconcile(found, store) if a.name == "hand-ACME-1"]
                assert (mine, items(store, found)) == ([], [])


def items(store: FakeStore, found: Facts) -> list[queue.Item]:
    read = replace(found.read, sessions=[replace(s, since=OVER) for s in found.read.sessions])
    idle = frozenset(fleet.ref_of(name) for name in found.idle)
    restarts = {h.ref: h.restarts for h in found.hands.values()}
    feature = features.current(store, "ACME")
    waiting = queue.items(store, "ACME", feature, ME, read, lambda _: Policy("widgets"), restarts=restarts, idle=idle)
    return [i for i in waiting if i.ref == "ACME-1"]


@pytest.mark.parametrize("state", ["working", "blocked"])
def test_a_hand_whose_blocker_is_done_waits_for_a_slot_then_starts_once(clone: Path, claude: Path, state: str):
    store = plan(("s2", "s1"))
    store.create_issue("s3", "ACME", "Refunds", "Outcome: a refund is paid.", P1, ["widgets"])
    started(store)
    store.put_record("s1", asks.said_record("s1", "It needs the import first.", store.records("s1")))
    store.set_issue_state("s2", "Done")
    recorded(claude, "ACME-1")
    waiting, hand = working("ACME-1", state), ended("ACME-1", restarts=1)

    def tick(*others: dict, hand: HandRow = hand, **rest: object) -> tuple[Facts, list]:
        found = seen(facts(store, waiting, *others, hands=(hand,), **rest))
        return found, reconcile(found, store)

    full, actions = tick(working("ACME-9"), now=T + 700)
    assert (names(actions, Post), names(actions, Launch), items(store, full)) == ([], [], [])

    _, actions = tick()
    [post] = [a for a in actions if isinstance(a, Post)]
    assert (post.name, post.kind, names(actions, Launch)) == ("hand-ACME-1", wakes.UNBLOCKED, [])

    flying, actions = tick(busy=frozenset({"hand-ACME-1"}), waking=frozenset({"hand-ACME-1"}))
    assert (used(flying), names(actions, Post), names(actions, Launch)) == (1, [], [])

    store.put_record("s1", post.record)
    sent = {"posted": frozenset({post.key})}
    posted, actions = tick(pending=(message(post),), **sent)
    assert (used(posted), names(actions, Post), names(actions, Launch)) == (1, [], [])
    assert shown_held(posted, frozenset())[1] == 1

    heard = message(post, delivered=at(T))
    for now, count in ((T + 5, 1), (T + 61, 0)):
        lagging, actions = tick(pending=(heard,), now=now, **sent)
        assert (used(lagging), names(actions, Post)) == (count, [])
    answered, _ = tick(
        pending=(heard,), hand=replace(hand, turn_started=at(T + 1), turn_ended=at(T + 2)), now=T + 5, **sent
    )
    assert used(answered) == 0

    recorded(claude, "ACME-1", [*REST, {"type": "user"}])
    if state == "working":
        turning, actions = tick(pending=(message(post, delivered=at(T)),), **sent)
        assert (used(turning), names(actions, Post), names(actions, Launch)) == (1, [], [])


def test_a_woken_hand_that_never_hears_is_stopped_and_resumed_in_its_own_slot(clone: Path, claude: Path):
    store = plan(("s2", "s1"))
    started(store)
    store.set_issue_state("s2", "Done")
    recorded(claude, "ACME-1")
    hand = ended("ACME-1")
    [post] = [a for a in reconcile(seen(facts(store, working("ACME-1"), hands=(hand,))), store) if isinstance(a, Post)]
    rest = {"hands": (hand,), "pending": (message(post),), "posted": frozenset({post.key}), "now": T + 601}
    actions = reconcile(seen(facts(store, working("ACME-1"), **rest)), store)
    assert names(actions, Stop) == ["hand-ACME-1"]
    gone = facts(store, row("ACME-1", "stopped"), unheard=frozenset({1}), **rest)
    assert used(gone) == 1
    assert names(reconcile(gone, store), Resume) == ["hand-ACME-1"]


def test_two_unblocked_hands_share_one_free_slot_in_turn(clone: Path, claude: Path):
    store = plan(("s3", "s1"), ("s3", "s2"))
    for issue, ref in (("s1", "ACME-1"), ("s2", "ACME-2")):
        started(store, issue)
        recorded(claude, ref)
    store.set_issue_state("s3", "Done")
    hands = (ended("ACME-1"), ended("ACME-2", "s2"))
    for cap in (1, 2):
        found = seen(facts(store, working("ACME-1"), working("ACME-2"), hands=hands, cap=cap))
        assert len(set(names(reconcile(found, store), Post))) == cap


def test_a_nudge_waits_for_a_slot(clone: Path, claude: Path):
    store = alone()
    store.assign("s1", ME)
    started(store)
    recorded(claude, "ACME-1")
    hand = ended("ACME-1")
    full = seen(facts(store, working("ACME-1"), working("ACME-9"), hands=(hand,), now=T + 700))
    assert "hand-ACME-1" in full.idle
    assert reconcile(full, store) == []
    free = seen(facts(store, working("ACME-1"), hands=(hand,), now=T + 700))
    assert names(reconcile(free, store), Post) == ["hand-ACME-1"]


def test_the_slots_a_command_and_the_board_show_agree(claude: Path):
    recorded(claude, "ACME-1")
    found = seen(facts(alone(), working("ACME-1"), hands=(ended("ACME-1"),)))
    assert not standing.live(found.read.sessions)["ACME-1"].holds
    assert reading.empty([], found.read, config.LocalConfig())["slots"]["used"] == 0


def test_a_second_claim_keeps_a_hand_at_rest(claude: Path):
    recorded(claude, "ACME-1")
    once = seen(facts(alone(), working("ACME-1"), hands=(ended("ACME-1"),)))
    assert fleet.claimed(once.read, once.hands, "") == once.read


def test_the_engine_starts_the_blocker_in_the_slot_a_waiting_hand_gave_back(clone: Path, claude: Path):
    configure(clone, 1)
    store = plan(("s3", "s1"))
    started(store)
    rig = Rig(store)
    rig.state.want("hand-ACME-1", "ACME-1", "s1", queue.STORY_HAND, "/w/acme-1")
    rig.state.adopt("hand-ACME-1", "id-ACME-1", "sid-ACME-1")
    rig.state.turn_started("hand-ACME-1")
    rig.clock.t += 5
    rig.state.turn_ended("hand-ACME-1")
    read = fleet.sessions(Shell(working("ACME-1")))
    rig.fleets.value = fleet.claimed(read, rig.state.hands(), "")
    rig.ready()
    assert names(rig.worker.submitted, Launch) == []

    recorded(claude, "ACME-1")
    rig.fleets.value = fleet.claimed(read, rig.state.hands(), "")
    rig.landed()
    rig.step()
    assert names(rig.worker.submitted, Launch) == ["hand-ACME-3"]
    assert rig.shown()["slots"] == {"used": 1, "cap": 1}


def siblings(clone: Path, claude: Path) -> FakeStore:
    store = merged_with_two_open(clone)
    for issue, ref in (("s2", "ACME-2"), ("s3", "ACME-3")):
        store.assign(issue, ME)
        started(store, issue)
        recorded(claude, ref)
    return store


RESTING = (ended("ACME-2", "s2"), ended("ACME-3", "s3"))


def test_a_merge_wakes_only_the_siblings_that_have_a_slot(clone: Path, claude: Path):
    store = siblings(clone, claude)
    both = (working("ACME-2"), working("ACME-3"))

    def tick(*others: dict, cap: int = 1, **rest: object) -> tuple[int, list[str]]:
        found = seen(facts(store, *both, *others, hands=RESTING, cap=cap, **rest))
        return used(found), names(reconcile(found, store), Post)

    assert tick(working("ACME-9")) == (1, [])
    assert tick(working("ACME-9"), cap=2) == (1, ["hand-ACME-2"])
    assert tick() == (0, ["hand-ACME-2"])
    assert tick(cap=2) == (0, ["hand-ACME-2", "hand-ACME-3"])
    [post] = [a for a in reconcile(seen(facts(store, *both, hands=RESTING)), store) if isinstance(a, Post)]
    assert tick(pending=(message(post),), posted=frozenset({post.key})) == (1, [])


def test_a_message_held_for_the_person_takes_no_slot(clone: Path, claude: Path):
    store = siblings(clone, claude)
    summarized(store, "s2", "c2")
    sessions = (working("ACME-2"), working("ACME-3"))
    found = seen(facts(store, *sessions, hands=RESTING, heads=headed("c2")))
    posts = {a.name: a.clash for a in reconcile(found, store) if isinstance(a, Post)}
    assert posts == {"hand-ACME-2": Path("/w/acme-2"), "hand-ACME-3": None}
    flying = replace(found, busy=frozenset({"hand-ACME-2"}))
    assert (used(flying), names(reconcile(flying, store), Post)) == (0, ["hand-ACME-3"])


def test_an_approval_waits_for_a_slot(clone: Path, claude: Path, monkeypatch: pytest.MonkeyPatch):
    store = alone()
    store.assign("s1", ME)
    started(store)
    recorded(claude, "ACME-1")
    monkeypatch.setattr(wakes, "approval_due", lambda feature, story: "approval:1" if story["id"] == "s1" else None)
    for others, expected in (((working("ACME-9"),), []), ((), [wakes.APPROVAL])):
        found = seen(facts(store, working("ACME-1"), *others, hands=(ended("ACME-1"),)))
        assert [a.kind for a in reconcile(found, store) if isinstance(a, Post)] == expected


def test_an_answer_goes_at_once_and_counts_in_the_same_tick(clone: Path, claude: Path):
    store = plan()
    store.create_issue("s3", "ACME", "Refunds", "Outcome: a refund is paid.", P1, ["widgets"])
    started(store)
    recorded(claude, "ACME-1")
    store.put_record("s1", asks.said_record("s1", "It needs a table.", store.records("s1")))
    store.put_record("s1", asks.said_record("s1", "Build it here.", store.records("s1"), asks.REPLIED))
    for others in ((), (working("ACME-9"),)):
        found = seen(facts(store, working("ACME-1"), *others, hands=(ended("ACME-1"),)))
        actions = reconcile(found, store)
        assert (names(actions, Post), names(actions, Launch)) == (["hand-ACME-1"], [])
        [post] = [a for a in actions if isinstance(a, Post)]
        sent = replace(found, pending=[message(post)], posted=frozenset({post.key}))
        assert used(sent) == 1 + len(others)


def test_two_deaf_answered_hands_past_the_cap_resume_one_at_a_time(clone: Path, claude: Path):
    store = plan()
    for issue, ref in (("s1", "ACME-1"), ("s2", "ACME-2")):
        started(store, issue)
        recorded(claude, ref)
    sent = tuple(Message(n, f"said:{n}", f"hand-ACME-{n}", wakes.REPLY, "x", at(T), None, None) for n in (1, 2))
    both, hands = (working("ACME-1"), working("ACME-2")), (ended("ACME-1"), ended("ACME-2", "s2"))
    rest = {"hands": hands, "pending": sent, "now": T + 601}
    assert names(reconcile(seen(facts(store, *both, **rest)), store), Stop) == ["hand-ACME-1"]
    assert names(reconcile(seen(facts(store, *both, working("ACME-9"), **rest)), store), Stop) == []


def test_the_engine_counts_a_wake_still_on_its_way(clone: Path, claude: Path):
    configure(clone, 1)
    store = merged_with_two_open(clone)
    store.assign("s2", ME)
    started(store, "s2")
    rig = Rig(store)
    name = "hand-ACME-2"
    rig.state.want(name, "ACME-2", "s2", queue.STORY_HAND, "/w/acme-2")
    store.set_issue_state("s1", "Backlog")
    rig.clock.t += 5
    store.set_issue_state("s1", "Done")
    rig.state.adopt(name, "id-ACME-2", "sid-ACME-2")
    rig.state.turn_started(name)
    rig.clock.t += 5
    rig.state.turn_ended(name)
    recorded(claude, "ACME-2")
    rig.fleets.value = fleet.claimed(fleet.sessions(Shell(working("ACME-2"))), rig.state.hands(), "")
    rig.ready()
    rig.landed()
    for _ in range(3):
        rig.step()
    assert names(rig.worker.submitted, Post) == [name]
    assert names(rig.worker.submitted, Launch) == []
    assert rig.shown()["slots"] == {"used": 1, "cap": 1}


def test_the_engine_wakes_a_waiting_hand_once_when_its_merged_blocker_gives_back_the_only_slot(
    clone: Path, claude: Path
):
    configure(clone, 1)
    store = plan(("s2", "s1"))
    flow = Flow(store)
    flow.world.rows = [working("ACME-1"), working("ACME-2")]
    for issue, ref in (("s1", "ACME-1"), ("s2", "ACME-2")):
        name = f"hand-{ref}"
        started(store, issue)
        flow.state.want(name, ref, issue, queue.STORY_HAND, f"/w/{ref.lower()}")
        flow.state.adopt(name, f"id-{ref}", f"sid-{ref}")
        flow.state.turn_started(name)
        recorded(claude, ref, [{"type": "user"}])
    waiting, blocker = "hand-ACME-1", "hand-ACME-2"
    mail: dict[int, Message] = {}

    def turns(count: int = 3) -> dict:
        for _ in range(count):
            flow.turn()
            mail.update({m.seq: m for m in flow.state.pending()})
        return status.read(answers.state_dir())["slots"]

    def rest(name: str) -> None:
        flow.clock.t += 1
        flow.state.turn_ended(name)
        recorded(claude, fleet.ref_of(name))

    rest(waiting)
    assert (turns(), mail) == ({"used": 1, "cap": 1}, {})

    store.set_issue_state("s2", "Done")
    assert (turns(), mail) == ({"used": 1, "cap": 1}, {})

    rest(blocker)
    assert turns() == {"used": 1, "cap": 1}
    [told] = mail.values()
    assert (told.hand, told.kind) == (waiting, wakes.UNBLOCKED)
    assert "ACME-2 is Done, so your story waits for it no more" in told.body

    flow.state.turn_started(waiting)
    flow.state.ack(waiting, told.seq)
    recorded(claude, "ACME-1", [{"type": "user"}])
    turns()
    rest(waiting)
    assert turns() == {"used": 0, "cap": 1}
    assert list(mail) == [told.seq]
    assert flow.world.launches() == 0


UNREADABLE = [
    None,
    "{",
    "[]",
    "{}",
    '{"inFlight": null}',
    '{"inFlight": {"tasks": 1}, "fan": []}',
    '{"inFlight": {"tasks": 1, "queued": 0}}',
    '{"inFlight": {"tasks": 1, "queued": 0}, "fan": [{"name": "watch"}]}',
]


def unreadable(home: Path, ref: str, text: str | None) -> None:
    job = home / "jobs" / f"id-{ref}" / "state.json"
    job.unlink()
    if text is not None:
        job.write_text(text)


@pytest.mark.parametrize("text", UNREADABLE)
def test_an_unreadable_job_file_frees_the_slot_ten_minutes_after_the_turn_and_tells_the_captain(
    clone: Path, claude: Path, text: str | None
):
    store = plan(("s3", "s1"))
    started(store)
    recorded(claude, "ACME-1")
    unreadable(claude, "ACME-1", text)
    early, late = (
        seen(facts(store, working("ACME-1"), hands=(ended("ACME-1"),), now=T - 60 + since)) for since in (600, 601)
    )
    assert (used(early), names(reconcile(early, store), Launch), items(store, early)) == (1, [], [])
    assert (used(late), names(reconcile(late, store), Launch)) == (0, ["hand-ACME-3"])
    [item] = items(store, late)
    assert (item.kind, item.state, item.next) == (stalls.UNREAD, queue.WAITING, [])
    assert stalls.FREED in item.lines


@pytest.mark.parametrize(
    "lines",
    [
        [{"type": "assistant"}, REST[1] | {"pendingBackgroundAgentCount": 1}],
        [{"type": "assistant"}, REST[1] | {"pendingWorkflowCount": 1}],
        [*REST, {"type": "user"}],
    ],
)
def test_an_unread_job_file_keeps_the_slot_while_the_transcript_shows_work(clone: Path, claude: Path, lines):
    store = plan(("s3", "s1"))
    started(store)
    recorded(claude, "ACME-1", lines)
    unreadable(claude, "ACME-1", None)
    found = seen(facts(store, working("ACME-1"), hands=(ended("ACME-1"),), now=T + 86400))
    assert (used(found), names(reconcile(found, store), Launch)) == (1, [])
    [item] = items(store, found)
    assert stalls.KEPT.format("id-ACME-1") in item.lines


def test_a_readable_busy_hand_or_one_with_no_blocker_gives_no_unread_item(clone: Path, claude: Path):
    store = plan(("s3", "s1"))
    started(store)
    recorded(claude, "ACME-1", fan=(WATCH, {"kind": "shell", "label": "uv run pytest"}))
    found = seen(facts(store, working("ACME-1"), hands=(ended("ACME-1"),), now=T + 86400))
    assert (used(found), items(store, found)) == (1, [])
    free = plan()
    started(free)
    unreadable(claude, "ACME-1", None)
    found = seen(facts(free, working("ACME-1"), hands=(ended("ACME-1"),), now=T + 601))
    assert stalls.UNREAD not in [i.kind for i in items(free, found)]


def test_the_engine_says_one_line_for_an_unread_job_file_until_it_reads_again(clone: Path, claude: Path):
    configure(clone, 1)
    store = plan(("s3", "s1"))
    started(store)
    rig = Rig(store)
    rig.state.want("hand-ACME-1", "ACME-1", "s1", queue.STORY_HAND, "/w/acme-1")
    rig.state.adopt("hand-ACME-1", "id-ACME-1", "sid-ACME-1")
    rig.state.turn_started("hand-ACME-1")
    rig.clock.t += 5
    rig.state.turn_ended("hand-ACME-1")
    recorded(claude, "ACME-1")
    unreadable(claude, "ACME-1", None)

    def read() -> None:
        rig.fleets.value = replace(fleet.sessions(Shell(working("ACME-1"))), read_at=rig.clock())
        rig.landed()
        rig.step()

    rig.ready()
    read()
    assert "job file" not in rig.engine.note()
    rig.clock.t += 601
    read()
    rig.link()
    rig.step()
    line = stalls.UNREAD_LINE.format("hand-ACME-1")
    assert rig.engine.note() == line
    shown = rig.shown()
    assert [i["kind"] for i in shown["items"] if i["ref"] == "ACME-1"] == [stalls.UNREAD]
    assert standing.asked([i for i in shown["items"] if i["ref"] == "ACME-1"]) is None
    [(_, note)] = [found for found in watch.notes(shown) if line in found[1]]
    assert stalls.FREED in note
    recorded(claude, "ACME-1")
    read()
    assert line not in rig.engine.note()
