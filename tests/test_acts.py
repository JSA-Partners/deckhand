from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from deckhand import (
    answers,
    asks,
    chores,
    claims,
    clone_items,
    close,
    config,
    cuts,
    features,
    fleet,
    launch,
    merged,
    mirror,
    planning,
    queue,
    review_gaps,
    sandbox,
    settings,
    spikes,
    stalls,
    starts,
    wakes,
)
from deckhand.actions import (
    Adopt,
    Attach,
    CheckFloor,
    Close,
    ClosePull,
    Flush,
    Launch,
    Leave,
    MarkApproved,
    Post,
    ProjectStatus,
    PutDocument,
    Remove,
    Resume,
    RetireMerge,
    SettleMerge,
    Stop,
)
from deckhand.acts import Acts, unheard
from deckhand.linear.client import LinearError
from deckhand.lines import Floor, Said
from deckhand.ops import create_id
from deckhand.policy import Policy
from deckhand.reading import Reading
from deckhand.reconcile import Facts, reconcile
from deckhand.records import HAND, Record
from deckhand.retry import RETRY_AFTER
from deckhand.step import Refusal
from deckhand.store.cached import CachedStore
from deckhand.store.fake import FakeStore
from deckhand.store.linear import LinearStore
from deckhand.store.local import LocalRecords
from deckhand.store.state import LocalState
from tests.conftest import CountingStore
from tests.shell import Shell, World, row
from tests.test_chores import released
from tests.test_feature_approval import P1
from tests.test_mirror import CONTRACT, named
from tests.test_reconcile import story
from tests.test_shared import PROJECT, STORY, A, Flaky, approval, creates, legacy, team
from tests.test_starts import BAD_KEY
from tests.test_step_hand import ME, building, clone, state

__all__ = ["clone", "state"]

NAME = "hand-ACME-1"
WORKTREE = ("widgets", ".worktrees", "acme-1-orders")
FETCH = ["git", "fetch", "origin", "--prune"]


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Path]:
    yield tmp_path / "deckhand.db"


@pytest.fixture
def rows(db: Path) -> Iterator[LocalState]:
    with LocalState(db) as found:
        yield found


def acts(rows: LocalState, db: Path, shell: Shell, person: FakeStore | None = None) -> Acts:
    store = person if person is not None else building()
    return Acts(rows, LocalRecords(db), lambda: store, shell)


def a_launch(store: FakeStore, clone: Path, restart: bool = False) -> Launch:
    return Launch(NAME, "ACME-1", queue.STORY_HAND, clone, story(store, "ACME-1"), ME, restart)


def kinds(db: Path, issue: str = "s1") -> list[str]:
    return [r.kind for r in LocalRecords(db).records(issue)]


def argvs(shell: Shell) -> list[list[str]]:
    return [argv for argv, _ in shell.calls]


def test_a_launch_records_intent_fetches_then_starts_then_records_the_id(clone: Path, rows: LocalState, db: Path):
    store, shell = building(), Shell()
    assert acts(rows, db, shell, store).run(a_launch(store, clone)) is None
    worktree = clone / ".worktrees" / "acme-1-orders"
    calls = argvs(shell)
    assert calls.count(FETCH) == 1
    assert calls.index(FETCH) < calls.index(
        ["git", "worktree", "add", "-b", "acme-1-orders", str(worktree), "origin/HEAD"]
    )
    [(argv, cwd)] = shell.launches()
    assert cwd == worktree and argv[-1] == "/deckhand:story ACME-1"
    held = rows.hands()[NAME]
    assert (held.cwd, held.issue, held.short, held.restarts) == (str(worktree), "s1", "1444880d", 0)
    assert asks.HAND_START in kinds(db)
    assert ("assign", "s1", ME) in store.writes


def test_a_draft_launch_claims_the_story_and_leaves_it_unassigned(clone: Path, rows: LocalState, db: Path):
    store, shell = building(), Shell()
    draft = Launch(NAME, "ACME-1", queue.DRAFT_HAND, clone, story(store, "ACME-1"), ME, False)
    assert acts(rows, db, shell, store).run(draft) is None
    [(argv, _)] = shell.launches()
    held = claims.latest(store.records("s1"), draft=True)
    assert argv[-1] == "/deckhand:draft ACME-1" and store.issue("s1")["assignee"] is None
    assert held is not None and (held.data["by"], held.data["launch"]) == (ME, queue.DRAFT_HAND)


@pytest.mark.parametrize("legacy", [False, True])
def test_a_build_launch_after_the_owners_draft_claim_takes_the_story_on_its_own_branch(
    clone: Path, rows: LocalState, db: Path, legacy: bool
):
    store, shell = building(), Shell()
    owner = store.operator("viewer-9", "Owner")
    if legacy:
        data = {"by": "viewer-9", "name": "Owner", "branch": "owner-draft", "launch": queue.DRAFT_HAND}
        owner.put_record("s1", Record(claims.KIND, "s1", "viewer-9", claims.AUTHOR, data | {claims.TENURE: 1}))
    else:
        claims.claim(owner, owner.issue("s1"), "viewer-9", "Owner", "owner-draft", queue.DRAFT_HAND, 1)
    assert acts(rows, db, shell, store).run(a_launch(store, clone)) is None
    held = claims.latest(store.records("s1"))
    worktree = clone.joinpath(*WORKTREE[1:])
    assert ["git", "worktree", "add", "-b", "acme-1-orders", str(worktree), "origin/HEAD"] in argvs(shell)
    assert store.issue("s1")["assignee"] == ME and held is not None
    assert (held.data["by"], held.data["launch"], held.data[claims.TENURE]) == (ME, queue.STORY_HAND, 1)


@pytest.mark.parametrize("spiked", [False, True])
def test_a_launch_reads_the_policy_after_fetching_origin(clone: Path, rows: LocalState, db: Path, spiked: bool):
    store, shell = building(), Shell()
    assert acts(rows, db, shell, store).run(spike(clone) if spiked else a_launch(store, clone)) is None
    show = ["git", "show", "origin/HEAD:.claude/deckhand.toml"]
    read = [argv for argv in argvs(shell) if argv in (FETCH, show)]
    assert read == [FETCH, show]


class Hooked(Shell):
    def __init__(self, rows: LocalState, *found: dict) -> None:
        super().__init__(*found)
        self.state = rows

    def __call__(self, argv, cwd=None, stdin=None):
        if argv[:2] == ["claude", "--bg"]:
            self.state.turn_started(NAME)
        return super().__call__(argv, cwd, stdin)


def test_a_first_turn_stamped_while_the_launch_runs_outlives_the_recorded_id(clone: Path, rows: LocalState, db: Path):
    store = building()
    rows.want(NAME, "ACME-1", "s1", queue.STORY_HAND, "/w")
    rows.turn_ended(NAME)
    assert acts(rows, db, Hooked(rows), store).run(a_launch(store, clone)) is None
    held = rows.hands()[NAME]
    assert held.short == "1444880d" and held.turn_started is not None and held.turn_ended is None


def test_a_launch_finding_a_live_session_adopts_it_and_starts_nothing(clone: Path, rows: LocalState, db: Path):
    store, shell = building(), Shell(row("ACME-1", "working", "busy"))
    before = list(store.writes)
    assert acts(rows, db, shell, store).run(a_launch(store, clone)) is None
    assert shell.launches() == [] and FETCH not in argvs(shell)
    held = rows.hands()[NAME]
    assert (held.short, held.session) == ("id-ACME-1", "sid-ACME-1")
    assert kinds(db) == [] and store.writes == before


def operate(operator: str) -> None:
    path = config.config_dir() / config.FILE
    path.write_text(f'operator = "{operator}"\n' + path.read_text())


def test_launch_names_the_hand_with_the_operator(clone: Path, rows: LocalState, db: Path):
    operate("ana")
    store, shell = building(), Shell()
    assert acts(rows, db, shell, store).run(a_launch(store, clone)) is None
    assert shell.launched() == ["ana.hand-ACME-1"]
    assert rows.hands()[NAME].short == "1444880d"


@pytest.mark.parametrize(("listed", "adopted"), [("ana.hand-ACME-1", True), ("ben.hand-ACME-1", False)])
def test_alive_finds_its_own_prefixed_hand_so_launch_adopts_it(
    clone: Path, rows: LocalState, db: Path, listed: str, adopted: bool
):
    operate("ana")
    store, shell = building(), Shell(row("ACME-1", "working", "busy") | {"name": listed})
    assert acts(rows, db, shell, store).run(a_launch(store, clone)) is None
    assert shell.launched() == ([] if adopted else ["ana.hand-ACME-1"])
    assert rows.hands()[NAME].short == ("id-ACME-1" if adopted else "1444880d")


def test_a_failed_fetch_starts_nothing_and_returns_a_line(clone: Path, rows: LocalState, db: Path):
    store, shell = building(), Shell(fail=(("git", "fetch"),))
    before = list(store.writes)
    line = acts(rows, db, shell, store).run(a_launch(store, clone))
    assert line == "ACME-1: cannot fetch origin: fatal: unable to access origin"
    assert not any(argv[:3] == ["git", "worktree", "add"] for argv in argvs(shell))
    assert shell.launches() == [] and kinds(db) == [] and store.writes == before


@pytest.mark.parametrize("spiked", [False, True])
def test_a_missing_sandbox_write_folder_refuses_before_any_write(clone: Path, rows: LocalState, db: Path, spiked: bool):
    path = config.config_dir() / config.FILE
    path.write_text('sandbox_write = ["~/missing"]\n' + path.read_text())
    store, shell = building(), Shell()
    before = list(store.writes)
    line = acts(rows, db, shell, store).run(spike(clone) if spiked else a_launch(store, clone))
    assert line is not None
    assert line.endswith(": sandbox_write entry ~/missing does not exist, so a hand could plant a link there")
    assert not any(argv[:2] == ["git", "worktree"] for argv in argvs(shell))
    assert rows.hands() == {} and shell.launches() == [] and kinds(db) == [] and store.writes == before


@pytest.mark.parametrize("spiked", [False, True])
def test_a_sandbox_write_over_a_clone_refuses_before_any_write(
    clone: Path, rows: LocalState, db: Path, monkeypatch: pytest.MonkeyPatch, spiked: bool
):
    # The test folder sits under the system temp folders, where a sandbox_write entry may never be.
    monkeypatch.setattr(sandbox, "TEMP", ())
    gadgets = Path.home() / "code" / "gadgets"
    gadgets.mkdir(parents=True)
    path = config.config_dir() / config.FILE
    path.write_text(f'sandbox_write = ["~/code"]\n{path.read_text()}gadgets = "{gadgets}"\n')
    store, shell = building(), Shell()
    before = list(store.writes)
    line = acts(rows, db, shell, store).run(spike(clone) if spiked else a_launch(store, clone))
    assert line is not None
    assert line.endswith(f": sandbox_write entry ~/code would open {gadgets}, which a hand must never write")
    assert not any(argv[:2] == ["git", "worktree"] for argv in argvs(shell))
    assert rows.hands() == {} and shell.launches() == [] and kinds(db) == [] and store.writes == before


def test_a_live_hand_is_adopted_though_a_sandbox_write_folder_is_missing(clone: Path, rows: LocalState, db: Path):
    path = config.config_dir() / config.FILE
    path.write_text('sandbox_write = ["~/missing"]\n' + path.read_text())
    store, shell = building(), Shell(row("ACME-1", "working", "busy"))
    assert acts(rows, db, shell, store).run(a_launch(store, clone)) is None
    held = rows.hands()[NAME]
    assert (held.short, held.session) == ("id-ACME-1", "sid-ACME-1")
    assert shell.launches() == [] and FETCH not in argvs(shell)


def test_a_dead_hand_of_the_same_name_is_not_adopted_past_a_missing_folder(clone: Path, rows: LocalState, db: Path):
    path = config.config_dir() / config.FILE
    path.write_text('sandbox_write = ["~/missing"]\n' + path.read_text())
    store, shell = building(), Shell(row("ACME-1", "working"))
    line = acts(rows, db, shell, store).run(a_launch(store, clone))
    assert line == "ACME-1: sandbox_write entry ~/missing does not exist, so a hand could plant a link there"
    assert rows.hands() == {} and shell.launches() == []


def test_a_restart_launch_raises_the_count(clone: Path, rows: LocalState, db: Path):
    store = building()
    acts(rows, db, Shell(), store).run(a_launch(store, clone, restart=False))
    assert rows.hands()[NAME].restarts == 0
    acts(rows, db, Shell(), store).run(a_launch(store, clone, restart=True))
    assert rows.hands()[NAME].restarts == 1


def spike(clone: Path) -> Launch:
    return Launch("spike-k1", "k1", launch.SPIKE, clone, None, ME, False)


def test_a_spike_launch_claims_nothing_and_writes_no_hand_start(clone: Path, rows: LocalState, db: Path):
    store, shell = building(), Shell()
    before = list(store.writes)
    assert acts(rows, db, shell, store).run(spike(clone)) is None
    worktree = clone / ".worktrees" / "spike-k1"
    assert ["git", "worktree", "add", "--detach", str(worktree), "origin/HEAD"] in argvs(shell)
    assert argvs(shell).count(FETCH) == 1
    [(argv, cwd)] = shell.launches()
    assert cwd == worktree and argv[-1] == "/deckhand:spike k1"
    assert store.writes == before and kinds(db, "") == []
    held = rows.hands()["spike-k1"]
    assert (held.kind, held.issue, held.short) == (launch.SPIKE, "", "1444880d")


@pytest.fixture
def held(clone: Path) -> Path:
    return clone.joinpath(*WORKTREE[1:])


def a_resume(held: Path, record: Record | None = None, restart: bool = False) -> Resume:
    return Resume(NAME, "sid-ACME-1", str(held), "Mail for you.", (1,), record, restart)


STOPPED = row("ACME-1", "stopped") | {"id": "old1"}


def wanted(rows: LocalState, held: Path, short: str = "old1") -> None:
    rows.want(NAME, "ACME-1", "s1", queue.STORY_HAND, str(held))
    rows.launched(NAME, short)
    rows.post("wake:s1:n1", NAME, asks.ANSWER, "body")


def test_a_resume_runs_by_full_id_in_the_saved_folder_and_marks_delivered(rows: LocalState, db: Path, held: Path):
    wanted(rows, held)
    shell = Shell(STOPPED)
    assert acts(rows, db, shell).run(a_resume(held)) is None
    assert shell.launches() == [(["claude", "--bg", "--resume", "sid-ACME-1", "Mail for you."], held)]
    [message] = rows.pending()
    assert message.delivered is not None


def test_a_resume_of_a_stopped_hand_continues_its_session_and_removes_nothing(rows: LocalState, db: Path, held: Path):
    wanted(rows, held, short="7c0cf5f1")
    rows.adopt(NAME, "7c0cf5f1", "sid-ACME-1")
    shell = Shell(row("ACME-1", "stopped") | {"id": "7c0cf5f1"})
    start = Record(asks.HAND_START, "s1", "", HAND, {"kind": queue.STORY_HAND, "session": NAME})
    assert acts(rows, db, shell).run(a_resume(held, start, restart=True)) is None
    assert shell.launches() == [(["claude", "--bg", "--resume", "sid-ACME-1", "Mail for you."], held)]
    assert not [argv for argv in argvs(shell) if argv[:2] in (["claude", "stop"], ["claude", "rm"])]
    found = rows.hands()[NAME]
    assert (found.short, found.session, found.restarts) == ("7c0cf5f1", "sid-ACME-1", 1) and found.resumed
    assert rows.pending()[0].delivered is not None and kinds(db) == [asks.HAND_START]


def test_a_turn_stamped_while_the_resume_runs_is_newer_than_the_resume_stamp(rows: LocalState, db: Path, held: Path):
    wanted(rows, held, short="7c0cf5f1")
    rows.adopt(NAME, "7c0cf5f1", "sid-ACME-1")
    shell = Hooked(rows, row("ACME-1", "stopped") | {"id": "7c0cf5f1"})
    assert acts(rows, db, shell).run(a_resume(held, restart=True)) is None
    found = rows.hands()[NAME]
    assert found.resumed is not None and found.turn_started is not None and found.turn_started >= found.resumed


def test_a_resume_that_starts_a_new_session_removes_it_and_records_nothing(rows: LocalState, db: Path, held: Path):
    wanted(rows, held, short="7c0cf5f1")
    rows.adopt(NAME, "7c0cf5f1", "sid-ACME-1")
    shell = Shell(row("ACME-1", "stopped") | {"id": "7c0cf5f1"}, forgets=True)
    start = Record(asks.HAND_START, "s1", "", HAND, {"kind": queue.STORY_HAND, "session": NAME})
    line = acts(rows, db, shell).run(a_resume(held, start, restart=True))
    assert line == "ACME-1: the resume started session 1444880d instead of continuing 7c0cf5f1, so 1444880d is removed"
    assert argvs(shell)[-2:] == [["claude", "stop", "1444880d"], ["claude", "rm", "1444880d"]]
    found = rows.hands()[NAME]
    assert (found.short, found.session, found.restarts, found.resumed) == ("7c0cf5f1", "sid-ACME-1", 1, None)
    assert rows.pending()[0].delivered is None and kinds(db) == []


def test_a_resume_passes_no_flag_and_keeps_the_hands_input_folder(
    tmp_path: Path, rows: LocalState, db: Path, held: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("DECKHAND_PLUGIN_DIR", str(tmp_path / "plugin"))
    wanted(rows, held)
    shell = Shell(STOPPED)
    written = launch.make_hand_input("ACME-1", queue.STORY_HAND) / "QUESTION.json"
    written.write_text("{}")
    assert acts(rows, db, shell).run(a_resume(held)) is None
    assert written.exists()
    assert [argv for argv, _ in shell.launches()] == [["claude", "--bg", "--resume", "sid-ACME-1", "Mail for you."]]


def test_a_resume_with_no_hand_row_runs_nothing(rows: LocalState, db: Path, held: Path):
    shell = Shell(STOPPED)
    line = acts(rows, db, shell).run(a_resume(held))
    assert line == "ACME-1: hand-ACME-1 has no hand row, so it cannot be resumed"
    assert shell.launches() == [] and rows.hands() == {}


def test_a_resume_outside_every_clone_runs_nothing(tmp_path: Path, rows: LocalState, db: Path, clone: Path):
    elsewhere = tmp_path / "elsewhere" / ".worktrees" / "acme-1-orders"
    wanted(rows, elsewhere)
    shell = Shell(STOPPED)
    line = acts(rows, db, shell).run(a_resume(elsewhere))
    assert line == f"ACME-1: {elsewhere} is in no clone of {config.config_dir() / config.FILE}; it cannot resume"
    assert shell.launches() == [] and rows.pending()[0].delivered is None


def test_a_resume_whose_reach_is_now_refused_runs_nothing(rows: LocalState, db: Path, held: Path):
    path = config.config_dir() / config.FILE
    path.write_text('sandbox_write = ["~/missing"]\n' + path.read_text())
    wanted(rows, held)
    before = rows.hands()[NAME]
    shell = Shell(STOPPED)
    line = acts(rows, db, shell).run(a_resume(held, restart=True))
    assert line == "ACME-1: sandbox_write entry ~/missing does not exist, so a hand could plant a link there"
    assert shell.launches() == [] and rows.pending()[0].delivered is None
    assert rows.hands()[NAME] == before and kinds(db) == []


OLD_CLAUDE = "Claude Code {} is older than 2.1.345, which a hand's sandbox settings are written for; update Claude Code"


@pytest.mark.parametrize(
    ("version", "shown"), [("2.1.200 (Claude Code)", "2.1.200"), ("2.1.344 (Claude Code)", "2.1.344"), ("", "unknown")]
)
def test_an_old_claude_launches_no_hand(clone: Path, rows: LocalState, db: Path, version: str, shown: str):
    store, shell = building(), Shell(version=version)
    before = list(store.writes)
    line = acts(rows, db, shell, store).run(a_launch(store, clone))
    assert line == f"ACME-1: {OLD_CLAUDE.format(shown)}"
    assert isinstance(line, Floor) and line.rule == OLD_CLAUDE.format(shown)
    assert argvs(shell) == [["claude", "--version"]]
    assert rows.hands() == {} and kinds(db) == [] and store.writes == before


def test_an_unreadable_claude_version_launches_no_hand(rows: LocalState, db: Path, held: Path):
    wanted(rows, held)
    shell = Shell(STOPPED, version="claude: bad output\n")
    line = acts(rows, db, shell).run(a_resume(held))
    assert line == f"ACME-1: {OLD_CLAUDE.format('claude: bad output')}"
    assert argvs(shell) == [["claude", "--version"]] and rows.pending()[0].delivered is None


def test_a_floor_check_reads_the_version_afresh_on_the_worker(clone: Path, rows: LocalState, db: Path):
    store, shell = building(), Shell()
    executor = acts(rows, db, shell, store)
    assert executor.run(a_launch(store, clone)) is None
    shell.version, written = "2.1.1 (Claude Code)", kinds(db)
    line = executor.run(CheckFloor())
    assert isinstance(line, Floor) and line.rule == OLD_CLAUDE.format("2.1.1")
    shell.version = "2.1.345 (Claude Code)"
    assert executor.run(CheckFloor()) is None
    assert argvs(shell).count(["claude", "--version"]) == 3 and kinds(db) == written


def test_the_claude_version_is_read_once_per_instance(clone: Path, rows: LocalState, db: Path):
    store, shell = building(), Shell()
    executor = acts(rows, db, shell, store)
    assert executor.run(a_launch(store, clone)) is None and executor.run(spike(clone)) is None
    assert argvs(shell).count(["claude", "--version"]) == 1
    assert argvs(shell).index(["claude", "--version"]) < argvs(shell).index(FETCH)


def test_a_resume_with_a_start_record_writes_it_and_raises_the_count(rows: LocalState, db: Path, held: Path):
    wanted(rows, held)
    start = Record(asks.HAND_START, "s1", "", HAND, {"kind": queue.STORY_HAND, "session": NAME})
    assert acts(rows, db, Shell(STOPPED)).run(a_resume(held, start, restart=True)) is None
    assert kinds(db) == [asks.HAND_START]
    assert rows.hands()[NAME].restarts == 1


def test_a_resume_of_a_live_session_runs_nothing(rows: LocalState, db: Path, held: Path):
    wanted(rows, held)
    shell = Shell(row("ACME-1", "working", "busy"))
    assert acts(rows, db, shell).run(a_resume(held, restart=True)) is None
    assert shell.launches() == []
    assert rows.pending()[0].delivered is None and rows.hands()[NAME].restarts == 0


def test_a_resume_while_a_fresh_session_lists_with_no_status_runs_nothing(rows: LocalState, db: Path, held: Path):
    wanted(rows, held)
    shell = Shell(row("ACME-1", "working", at=int(time.time() * 1000)))
    assert acts(rows, db, shell).run(a_resume(held, restart=True)) is None
    assert argvs(shell) == [["claude", "--version"], ["claude", "agents", "--json", "--all"]]
    assert rows.pending()[0].delivered is None and rows.hands()[NAME].restarts == 0


TITLED = {"id": "07fc8010", "name": "acme-1 plan", "sessionId": "07fc8010-uuid", "state": "working", "status": "busy"}


@pytest.mark.parametrize("recorded", ["short", "session"])
def test_a_resume_while_the_hand_runs_under_a_title_of_its_own_runs_nothing(
    rows: LocalState, db: Path, held: Path, recorded: str
):
    wanted(rows, held, short="07fc8010")
    if recorded == "session":
        rows.adopt(NAME, "gone1", "07fc8010-uuid")
    shell = Shell(row("ACME-1", "stopped"), TITLED)
    assert acts(rows, db, shell).run(a_resume(held, restart=True)) is None
    assert argvs(shell) == [["claude", "--version"], ["claude", "agents", "--json", "--all"]]
    assert rows.pending()[0].delivered is None and rows.hands()[NAME].restarts == 0


@pytest.mark.parametrize("noted", ["stderr", "stdout"])
def test_a_resume_that_finds_the_session_running_removes_its_copy(rows: LocalState, db: Path, held: Path, noted: str):
    wanted(rows, held)
    shell = Shell(STOPPED, copy="4a65b4bd", noted=noted)
    start = Record(asks.HAND_START, "s1", "", HAND, {"kind": queue.STORY_HAND, "session": NAME})
    line = acts(rows, db, shell).run(a_resume(held, start, restart=True))
    assert line == "ACME-1: the resume started session 4a65b4bd instead of continuing old1, so 4a65b4bd is removed"
    assert argvs(shell)[-2:] == [["claude", "stop", "4a65b4bd"], ["claude", "rm", "4a65b4bd"]]
    assert rows.pending()[0].delivered is None
    assert (rows.hands()[NAME].short, rows.hands()[NAME].restarts) == ("old1", 1) and kinds(db) == []


@pytest.mark.parametrize("began", [True, False])
@pytest.mark.parametrize("restart", [True, False])
def test_a_restart_resume_refused_for_a_copy_spends_the_restart(
    rows: LocalState, db: Path, held: Path, restart: bool, began: bool
):
    wanted(rows, held)
    if began:
        rows.turn_started(NAME)
    start = Record(asks.HAND_START, "s1", "", HAND, {"kind": queue.STORY_HAND, "session": NAME})
    line = acts(rows, db, Shell(STOPPED, copy="4a65b4bd")).run(a_resume(held, start, restart=restart))
    assert line == "ACME-1: the resume started session 4a65b4bd instead of continuing old1, so 4a65b4bd is removed"
    assert rows.hands()[NAME].restarts == int(restart) and kinds(db) == []


def wake(restart: bool = False) -> Post:
    record = Record(asks.WAKE, "s1", "n1", HAND, {"decision": "answer"})
    return Post(NAME, "wake:s1:n1", asks.ANSWER, "Decided.", "s1", record, restart)


def test_a_post_writes_the_row_and_its_record_once(rows: LocalState, db: Path):
    executor = acts(rows, db, Shell())
    assert executor.run(wake()) is None and executor.run(wake()) is None
    assert [m.key for m in rows.pending()] == ["wake:s1:n1"]
    assert kinds(db) == [asks.WAKE]


def test_leave_writes_the_hand_over_through_the_store(rows: LocalState, db: Path):
    data = {"n": 1, "text": "rotate", "why": "its hand stopped after the merge", "session": "sid-1"}
    left = Record(chores.AFTER_PERSON, "s1:1", "v1", "agent:engine", data)
    shell, app = Shell(), FakeStore()
    executor = Acts(rows, LocalRecords(db), lambda: building(), shell, app=lambda: app)
    assert executor.run(Leave(NAME, "s1", (left,))) is None and executor.run(Leave(NAME, "s1", (left,))) is None
    assert app.writes == [("put_record", "s1", chores.AFTER_PERSON, "s1:1")]
    assert kinds(db) == [] and shell.calls == []


def test_a_restart_post_raises_the_count_once(rows: LocalState, db: Path):
    rows.want(NAME, "ACME-1", "s1", queue.STORY_HAND, "/w/acme-1")
    executor = acts(rows, db, Shell())
    executor.run(wake(restart=True))
    executor.run(wake(restart=True))
    assert rows.hands()[NAME].restarts == 1


def test_an_unheard_stop_records_its_seqs_only_once_the_stop_succeeds(rows: LocalState, db: Path, held: Path):
    wanted(rows, held)
    failing = Shell(fail=(("claude", "stop"),))
    assert acts(rows, db, failing).run(Stop(NAME, "old1", "unheard", (1,))) is not None
    assert unheard(rows) == frozenset()
    shell = Shell()
    assert acts(rows, db, shell).run(Stop(NAME, "old1", "unheard", (1,))) is None
    assert argvs(shell) == [["claude", "stop", "old1"]]
    assert unheard(rows) == frozenset({1})


def test_an_unheard_seq_is_dropped_once_acknowledged(rows: LocalState, db: Path, held: Path):
    wanted(rows, held)
    executor = acts(rows, db, Shell())
    executor.run(Stop(NAME, "old1", "unheard", (1,)))
    rows.ack(NAME, 1)
    rows.post("wake:s1:n2", NAME, asks.ANSWER, "body")
    executor.run(Stop(NAME, "old1", "unheard", (2,)))
    assert unheard(rows) == frozenset({2})


def test_a_remove_stops_then_removes_and_an_adopt_records_the_session(rows: LocalState, db: Path, held: Path):
    wanted(rows, held)
    shell = Shell()
    executor = acts(rows, db, shell)
    assert executor.run(Remove(NAME, "c0py")) is None
    assert argvs(shell) == [["claude", "stop", "c0py"], ["claude", "rm", "c0py"]]
    assert executor.run(Adopt(NAME, "n3w", "sid-new")) is None
    assert (rows.hands()[NAME].short, rows.hands()[NAME].session) == ("n3w", "sid-new")


def test_a_remove_of_a_stopped_copy_only_removes_it(rows: LocalState, db: Path):
    shell = Shell()
    assert acts(rows, db, shell).run(Remove(NAME, "c0py", stop=False)) is None
    assert argvs(shell) == [["claude", "rm", "c0py"]]


def test_an_unexpected_error_becomes_a_line_without_its_text(rows: LocalState, db: Path):
    def broken(argv, cwd=None, stdin=None):
        raise RuntimeError("secret detail")

    line = Acts(rows, LocalRecords(db), building, broken).run(Stop(NAME, "old1", "finished"))
    assert line == "ACME-1: RuntimeError"


def down() -> FakeStore:
    raise LinearError("unreachable", "down")


class Loop:
    def __init__(self, rows: LocalState) -> None:
        self.rows, self.store, self.world = rows, building(), World()
        self.person: Callable[[], FakeStore] = lambda: self.store
        self.acts = Acts(rows, self.store, lambda: self.person(), self.world)

    def tick(self) -> list[str | None]:
        clones = config.local().clones
        current = features.current(self.store, "ACME")
        reading = Reading("ACME", current, ME, [], {}, [], crewed=[current] if current is not None else [])
        policies = {path: Policy.load(path, self.world) for path in clones.values()}
        read = fleet.sessions(self.world)
        hands, pending = self.rows.hands(), self.rows.pending()
        found = Facts(time.time(), 0.0, read, hands, pending, reading, 1, clones=clones, policies=policies)
        return [self.acts.run(action) for action in reconcile(found, self.store) if action.name == NAME]

    def running(self) -> None:
        assert self.tick() == [None] and self.tick() == [None]

    def restarts(self) -> int:
        return self.rows.hands()[NAME].restarts


@pytest.mark.parametrize("broken", ["claim", "launch"])
def test_a_first_launch_that_fails_once_spends_no_restart(clone: Path, rows: LocalState, broken: str):
    loop = Loop(rows)
    if broken == "claim":
        loop.person = down
    else:
        loop.world.fail.add(("claude", "--bg"))
    assert loop.tick() != [None]
    loop.person, loop.world.fail = lambda: loop.store, set()
    loop.running()
    assert loop.restarts() == 0 and len(loop.world.rows) == 1


def stopped_after_one_restart(loop: Loop) -> None:
    loop.running()
    loop.world.stop(NAME)
    assert loop.tick() == [None]
    loop.world.rows.clear()


def test_a_relaunch_after_progress_that_fails_is_retried(clone: Path, rows: LocalState):
    loop = Loop(rows)
    stopped_after_one_restart(loop)
    loop.store.put_record("s1", Record("note", "s1", "v1", HAND, {}))
    loop.world.fail.add(("claude", "--bg"))
    assert loop.tick() == ["ACME-1 starting, retrying"]
    loop.world.fail.clear()
    launched = loop.world.launches()
    assert loop.tick() == [None] and loop.world.launches() == launched + 1


def test_a_restart_answer_whose_launch_fails_is_retried(clone: Path, rows: LocalState):
    loop = Loop(rows)
    stopped_after_one_restart(loop)
    start = queue.last_start(loop.store.records("s1"))
    assert start is not None
    loop.store.put_record("s1", Record(stalls.STALLED, "s1", start.at, "person:session-1", {"answer": stalls.RESTART}))
    loop.world.fail.add(("claude", "--bg"))
    assert loop.tick() != [None]
    loop.world.fail.clear()
    launched = loop.world.launches()
    assert loop.tick() == [None] and loop.world.launches() == launched + 1


def test_a_silent_relaunch_whose_fleet_read_fails_still_counts_its_restart(clone: Path, rows: LocalState):
    loop = Loop(rows)
    loop.running()
    loop.world.rows.clear()
    loop.world.silent = True
    loop.world.reads_before_failing = sum(call[:2] == ["claude", "agents"] for call in loop.world.calls) + 2
    assert loop.tick() != [None]
    assert loop.restarts() == 1


def test_a_silent_relaunch_whose_fleet_read_failed_is_adopted_on_the_next_tick(clone: Path, rows: LocalState):
    loop = Loop(rows)
    loop.running()
    old = rows.hands()[NAME].short
    loop.world.rows.clear()
    loop.world.silent = True
    loop.world.reads_before_failing = sum(call[:2] == ["claude", "agents"] for call in loop.world.calls) + 2
    assert loop.tick() != [None]
    assert rows.hands()[NAME].short == old
    restarts, launched = loop.restarts(), loop.world.launches()
    loop.world.silent, loop.world.reads_before_failing = False, None
    assert loop.tick() == [None]
    [running] = [found for found in loop.world.rows if found["name"] == NAME]
    held = rows.hands()[NAME]
    assert (held.short, held.session) == (running["id"], running["sessionId"])
    assert loop.tick() == []
    assert loop.world.launches() == launched and loop.restarts() == restarts


def test_a_resumed_hand_under_a_title_of_its_own_is_never_resumed_again(clone: Path, rows: LocalState):
    loop = Loop(rows)
    loop.running()
    loop.world.titled = True
    loop.world.stop(NAME)
    assert loop.tick() == [None] and loop.world.launches() == 2
    start = queue.last_start(loop.store.records("s1"))
    assert start is not None
    loop.store.put_record("s1", Record(stalls.STALLED, "s1", start.at, "person:session-1", {"answer": stalls.RESTART}))
    loop.tick()
    rows.post("wake:s1:n1", NAME, asks.ANSWER, "The person decided sign-off.")
    loop.tick()
    assert loop.world.launches() == 2
    assert [found["id"] for found in loop.world.rows if "status" in found] == [rows.hands()[NAME].short]


@pytest.mark.parametrize("titled", [False, True])
def test_a_silent_resume_keeps_the_rows_session(rows: LocalState, db: Path, held: Path, titled: bool):
    wanted(rows, held)
    rows.adopt(NAME, "old1", "sid-ACME-1")
    world = World()
    world.rows.append({"id": "old1", "name": NAME, "sessionId": "sid-ACME-1", "cwd": str(held), "state": "stopped"})
    world.titled, world.silent = titled, True
    assert Acts(rows, LocalRecords(db), building, world).run(a_resume(held)) is None
    assert [found["id"] for found in world.rows] == ["old1"]
    assert (rows.hands()[NAME].short, rows.hands()[NAME].session) == ("old1", "sid-ACME-1")


def test_a_failed_resume_delivers_nothing_writes_nothing_and_counts_nothing(rows: LocalState, db: Path, held: Path):
    wanted(rows, held)
    start = Record(asks.HAND_START, "s1", "", HAND, {"kind": queue.STORY_HAND, "session": NAME})
    line = acts(rows, db, Shell(fail=(("claude", "--bg"),))).run(a_resume(held, start, restart=True))
    assert line == "ACME-1 starting, retrying"
    assert rows.pending()[0].delivered is None and kinds(db) == [] and rows.hands()[NAME].restarts == 0


def test_a_failure_of_several_lines_reads_as_one(rows: LocalState, db: Path):
    world = World()
    world.fail.add(("claude", "stop"))
    line = Acts(rows, LocalRecords(db), building, world).run(Stop(NAME, "old1", "finished"))
    assert line == "ACME-1: claude stop failed: error: one; fatal: two"


def unstarted_world(rows: LocalState) -> World:
    rows.want(NAME, "ACME-1", "s1", queue.STORY_HAND, "/w")
    rows.launched(NAME, "old1")
    world = World()
    world.rows.append({"id": "old1", "name": NAME, "sessionId": "sid-1", "cwd": "/w", "state": "working"})
    return world


def test_an_unstarted_stop_that_takes_spends_nothing(rows: LocalState, db: Path):
    world = unstarted_world(rows)
    assert Acts(rows, LocalRecords(db), building, world).run(Stop(NAME, "old1", "unstarted")) is None
    assert rows.hands()[NAME].restarts == 0


# A hand that cannot be stopped can never be started again, so its restart is spent and it reaches the person.
def test_an_unstarted_stop_that_fails_spends_the_restart(rows: LocalState, db: Path):
    world = unstarted_world(rows)
    world.fail.add(("claude", "stop"))
    line = Acts(rows, LocalRecords(db), building, world).run(Stop(NAME, "old1", "unstarted"))
    assert line == "ACME-1: claude stop failed: error: one; fatal: two"
    assert rows.hands()[NAME].restarts == 1


def test_an_unstarted_stop_that_leaves_the_session_working_spends_the_restart(rows: LocalState, db: Path):
    world = unstarted_world(rows)
    world.ignores_stop = True
    line = Acts(rows, LocalRecords(db), building, world).run(Stop(NAME, "old1", "unstarted"))
    assert line == "ACME-1: old1 is still listed working after claude stop"
    assert rows.hands()[NAME].restarts == 1


def launched_settings(shell: Shell) -> tuple[dict, Path]:
    [(argv, cwd)] = shell.launches()
    return json.loads(argv[argv.index("--settings") + 1]), cwd


@pytest.mark.parametrize(
    ("kind", "variable", "ref"), [("story", "DECKHAND_STORY", "ACME-1"), ("spike", "DECKHAND_SPIKE", "k1")]
)
def test_an_engine_launch_carries_the_hands_settings(
    clone: Path, rows: LocalState, db: Path, kind: str, variable: str, ref: str
):
    store, shell = building(), Shell()
    action = a_launch(store, clone) if kind == "story" else spike(clone)
    stale = launch.make_hand_input(ref, kind) / "ANSWER.md"
    stale.write_text("stale")
    assert acts(rows, db, shell, store).run(action) is None
    assert not stale.exists()
    settings, worktree = launched_settings(shell)
    env = settings["env"]
    assert (env["DECKHAND_ROLE"], env[variable], env["DECKHAND_HAND_KIND"]) == ("hand", ref, kind)
    assert not ({"DECKHAND_STORY", "DECKHAND_SPIKE"} - {variable}) & set(env)
    deny = settings["permissions"]["deny"]
    for form in (worktree, worktree.resolve()):
        assert f"Edit(//{str(form / '.git').lstrip('/')})" in deny
        assert f"Edit(//{str(form / '.claude/settings.json').lstrip('/')})" in deny
    assert str(worktree / ".git") in settings["sandbox"]["filesystem"]["denyWrite"]
    assert launch.hand_input(ref, kind).is_dir()


class Refusing(FakeStore):
    def attach(self, issue: str, url: str, title: str, subtitle: str, metadata: dict[str, str | int]) -> None:
        raise LinearError("network", "Linear is unreachable")


def mirrors(store: FakeStore) -> list[Attach | PutDocument]:
    feature = features.current(named(store), "ACME")
    assert feature is not None
    return mirror.wanted(feature, CONTRACT, ME)


def test_an_attach_writes_through_the_app_store_then_its_digest(rows: LocalState, db: Path):
    store = building()
    first = mirrors(store)[0]
    app = FakeStore()
    runs = Acts(rows, LocalRecords(db), lambda: store, Shell(), app=lambda: app)
    assert runs.run(first) is None
    assert app.writes == [("attach", "s1", first.url)]
    assert rows.keyed(mirror.PREFIX) == {first.key: {"digest": first.digest}}


def test_a_put_document_writes_the_story_map_then_its_digest(rows: LocalState, db: Path):
    app = FakeStore()
    document = PutDocument("mirror:p1", "mirror:p1:story-map", "d1", "doc-1", "p1", "Story map", "## ACME-1\n")
    runs = Acts(rows, LocalRecords(db), lambda: app, Shell(), app=lambda: app)
    assert runs.run(document) is None
    assert app.document("doc-1") == {"id": "doc-1", "parent": "p1", "title": "Story map", "body": "## ACME-1\n"}
    assert rows.keyed(mirror.PREFIX) == {"mirror:p1:story-map": {"digest": "d1"}}


def test_a_failed_attach_leaves_no_digest_and_is_due_next_read(rows: LocalState, db: Path):
    store = building()
    first = mirrors(store)[0]
    runs = Acts(rows, LocalRecords(db), lambda: store, Shell(), app=Refusing)
    assert runs.run(first) == "mirror:s1: network: Linear is unreachable"
    assert rows.keyed(mirror.PREFIX) == {}
    feature = features.current(store, "ACME")
    assert feature is not None
    done = {key: body["digest"] for key, body in rows.keyed(mirror.PREFIX).items()}
    assert first in mirror.due(feature, CONTRACT, done, ME)


def drafted_sections(store: FakeStore) -> tuple[tuple[str, str], ...]:
    feature = features.load(store, store.project(P1))
    for name in ("Frame", "Contract"):
        planning.save_section(store, feature, name, f"The {name}.", name == "Frame")
    return tuple(sorted(planning.digests(store, feature).items()))


def test_a_mark_reads_once_rewrites_only_drafted_sections_then_its_digest(rows: LocalState, db: Path):
    app = FakeStore()
    app.create_project(P1, "ACME", "Alpha", "", [features.FEATURE_LABEL])
    approved = drafted_sections(app)
    app.writes.clear()
    mark = MarkApproved(f"mirror:{P1}", f"mirror:{P1}:approved", "d1", P1, "Ada", approved)
    counting = CountingStore(app)
    assert Acts(rows, LocalRecords(db), lambda: app, Shell(), app=lambda: counting).run(mark) is None
    assert counting.calls == {"project_documents": 1, "put_document": 1}
    feature = features.load(app, app.project(P1))
    assert planning.provenance(app, feature, "Frame") == planning.APPROVED.format(name="Ada")
    assert planning.provenance(app, feature, "Contract") == planning.WRITTEN
    assert rows.keyed(mirror.PREFIX) == {mark.key: {"digest": "d1"}}


def test_a_section_redrafted_between_the_read_and_the_mark_stays_drafted(rows: LocalState, db: Path):
    from tests.test_feature_approval import approve_everything, setup
    from tests.test_mirror import led_by
    from tests.test_sections import sample

    store = setup()
    feature = features.load(store, store.project(P1))
    for name in planning.SECTIONS:
        planning.save_section(store, feature, name, sample(name), True)
    approve_everything(store)
    led_by(named(store), ME)
    [mark] = mirror.marks(features.load(store, store.project(P1)), {}, ME)
    planning.save_section(store, feature, "Contract", "POST /orders returns 202.", True)
    assert Acts(rows, LocalRecords(db), lambda: store, Shell(), app=lambda: store).run(mark) is None
    assert planning.provenance(store, feature, "Contract") == planning.DRAFTED
    assert planning.provenance(store, feature, "Frame") == planning.APPROVED.format(name="Ada")
    done = {key: body["digest"] for key, body in rows.keyed(mirror.PREFIX).items()}
    assert mirror.marks(features.load(store, store.project(P1)), done, ME) == []
    assert mirror.marks(features.load(store, store.project(P1)), {}, ME) == []


def test_a_failed_mark_leaves_no_digest(rows: LocalState, db: Path, monkeypatch: pytest.MonkeyPatch):
    def down(*args: object, **kwargs: object) -> None:
        raise LinearError("network", "Linear is unreachable")

    app = FakeStore()
    app.create_project(P1, "ACME", "Alpha", "", [features.FEATURE_LABEL])
    approved = drafted_sections(app)
    monkeypatch.setattr(app, "put_document", down)
    mark = MarkApproved(f"mirror:{P1}", f"mirror:{P1}:approved", "d1", P1, "Ada", approved)
    line = Acts(rows, LocalRecords(db), lambda: app, Shell(), app=lambda: app).run(mark)
    assert line == f"mirror:{P1}: network: Linear is unreachable"
    assert rows.keyed(mirror.PREFIX) == {}


def test_a_prompt_nudge_drops_the_answer_it_carries_and_keeps_a_newer_one(rows: LocalState, db: Path):
    answered, newer = "2026-12-01T10:23:00.000Z", "2026-12-01T10:40:00.000Z"
    key = f"{wakes.PROMPTED}{NAME}"
    rows.put(key, {"short": "id-ACME-1", "at": answered})
    executor = acts(rows, db, Shell())
    executor.run(Post(NAME, f"{key}:{answered}", wakes.NUDGE, wakes.nudge_body(), "s1", None))
    assert [m.key for m in rows.pending()] == [f"{key}:{answered}"] and rows.get(key) is None
    rows.put(key, {"short": "id-ACME-1", "at": newer})
    executor.run(Post(NAME, f"{key}:{answered}", wakes.NUDGE, wakes.nudge_body(), "s1", None))
    assert rows.get(key) == {"short": "id-ACME-1", "at": newer}


def test_flush_sets_the_lead_on_a_leadless_feature_it_migrated(rows: LocalState, db: Path):
    fake = team()
    fake.create_project("p2", "ACME", "Beta", "", [])
    client = Flaky(fake)
    store = LinearStore(client, LocalRecords(db))
    legacy(db, STORY, approval())
    executor = Acts(rows, LocalRecords(db), lambda: store, Shell())
    assert executor.run(Flush(projects=((PROJECT, "Alpha"), ("p2", "Beta")))) is None
    assert [w for w in fake.writes if w[0] == "set_project_lead"] == [("set_project_lead", PROJECT, A)]
    assert len(creates(client)) == 1 and store.waiting() == 0
    assert executor.run(Flush(projects=((PROJECT, "Alpha"),))) is None
    assert len([w for w in fake.writes if w[0] == "set_project_lead"]) == 1


def test_flush_sets_the_lead_on_every_leadless_feature_it_migrated(rows: LocalState, db: Path):
    fake = team()
    fake.create_project("p2", "ACME", "Beta", "", [])
    fake.create_issue("s2", "ACME", "Two", "Outcome.", "p2", [])
    store = LinearStore(Flaky(fake), LocalRecords(db))
    legacy(db, STORY, approval())
    legacy(db, "s2", Record(features.APPROVAL, "p2", "fv1", "person:sess", {"by": A}))
    executor = Acts(rows, LocalRecords(db), lambda: store, Shell())
    assert executor.run(Flush(projects=((PROJECT, "Alpha"), ("p2", "Beta")))) is None
    leads = [w for w in fake.writes if w[0] == "set_project_lead"]
    assert leads == [("set_project_lead", PROJECT, A), ("set_project_lead", "p2", A)]
    assert store.waiting() == 0


def test_a_failed_lead_is_retried_while_its_approval_waits(rows: LocalState, db: Path):
    fake = team()
    client = Flaky(fake)
    store = LinearStore(client, LocalRecords(db), clock=client.clock)
    legacy(db, STORY, approval())
    client.blind = [LinearError("network", "Linear is unreachable")]
    client.fail = [LinearError("network", "Linear is unreachable")]
    executor = Acts(rows, LocalRecords(db), lambda: store, Shell())
    found = executor.run(Flush(projects=((PROJECT, "Alpha"),)))
    assert found is not None and found.startswith("Linear did not set the lead of Alpha yet: network:")
    client.clock.later(RETRY_AFTER)
    assert executor.run(Flush(projects=((PROJECT, "Alpha"),))) is None
    assert [w for w in fake.writes if w[0] == "set_project_lead"] == [("set_project_lead", PROJECT, A)]


def test_a_failed_flush_returns_its_lines_as_the_engine_line(rows: LocalState, db: Path):
    fake = team()
    client = Flaky(fake)
    store = LinearStore(client, LocalRecords(db), clock=client.clock)
    legacy(db, STORY, approval())
    client.fail = [LinearError("network", "Linear is unreachable")]
    executor = Acts(rows, LocalRecords(db), lambda: store, Shell())
    line = "Linear did not take the records for ACME-1 yet: network: Linear is unreachable"
    assert executor.run(Flush()) == line
    client.clock.later(RETRY_AFTER)
    assert executor.run(Flush()) is None and store.waiting() == 0


def test_flush_writes_each_review_outcome_it_carries(rows: LocalState, db: Path):
    fake = team()
    client = Flaky(fake)
    store = LinearStore(client, LocalRecords(db))
    outcome = review_gaps.shared(PROJECT, [])
    executor = Acts(rows, LocalRecords(db), lambda: store, Shell())
    assert executor.run(Flush(shares=((STORY, outcome),))) is None
    assert [r for r in store.records(STORY) if r.kind == review_gaps.KIND] == [outcome]
    assert len(creates(client)) == 1 and store.waiting() == 0


class Gh(Shell):
    def __init__(self, found: list[dict]) -> None:
        super().__init__()
        self.found = found

    def __call__(self, argv, cwd=None, stdin=None):
        if argv[:3] == ["gh", "repo", "view"]:
            self.calls.append((argv, cwd))
            return subprocess.CompletedProcess(argv, 0, json.dumps({"nameWithOwner": "acme/widgets"}), "")
        if argv[:3] == ["gh", "pr", "list"]:
            self.calls.append((argv, cwd))
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.found), "")
        return super().__call__(argv, cwd, stdin)


LEFT_OPEN = "ACME-2 was cut from Alpha; pull request #9 is not a draft and stays open for you to close or merge"


@pytest.mark.parametrize(
    ("found", "said"),
    [([{"number": 7, "isDraft": True}], None), ([], None), ([{"number": 9, "isDraft": False}], LEFT_OPEN)],
)
def test_close_pull_closes_a_draft_says_a_ready_one_and_records(
    rows: LocalState, db: Path, tmp_path: Path, found: list[dict], said: str | None
):
    shell = Gh(found)
    action = ClosePull("pull:ACME-2", "s2", "ACME-2", "Alpha", tmp_path, "acme-2-receipts")
    line = acts(rows, db, shell).run(action)
    assert line == said and isinstance(line, Said) == (said is not None)
    open = found and found[0]["isDraft"]
    listed = ["gh", "pr", "list", "--repo", "acme/widgets", "--head", "acme-2-receipts", "--state", "open"]
    listed += ["--json", "number,url,isDraft,headRefOid,mergeable", "--limit", "1"]
    closed = [["gh", "pr", "close", "7", "--repo", "acme/widgets"]] if open else []
    assert argvs(shell) == [["gh", "repo", "view", "--json", "nameWithOwner"], listed, *closed]
    assert [(r.kind, r.subject) for r in LocalRecords(db).records("s2")] == [(cuts.PULL_CLOSED, "acme-2-receipts")]


def test_close_writes_the_document_and_the_tally(rows: LocalState, db: Path):
    store = released([])
    store.set_project_lead(P1, ME)
    store.set_project_status(P1, "started")
    store.writes.clear()
    now = datetime(2026, 11, 20, 15, tzinfo=UTC)
    executor = Acts(rows, LocalRecords(db), lambda: store, Shell(), now=lambda: now)
    assert executor.run(Close(P1, "ACME", features.of_project(store, "ACME", P1))) is None
    document, home = create_id(P1, close.PURPOSE), settings.issue_id("ACME")
    assert store.writes == [
        ("put_document", document),
        ("set_project_status", P1, "completed"),
        ("put_record", home, close.CLOSED, P1),
    ]
    assert store.document(document)["body"].startswith("# Close report: Alpha\n")
    store.writes.clear()
    assert executor.run(Close(P1, "ACME", features.of_project(store, "ACME", P1))) is None
    assert store.writes == []


def test_close_writes_to_the_engine_teams_settings_issue(rows: LocalState, db: Path):
    store = released([])
    store.set_project_lead(P1, ME)
    held = features.of_project(store, "ACME", P1)
    held.stories[0] = held.stories[0] | {"team": "BETA"}
    executor = Acts(rows, LocalRecords(db), lambda: store, Shell(), now=lambda: datetime(2026, 11, 20, tzinfo=UTC))
    assert executor.run(Close(P1, "ACME", held)) is None
    assert [r.subject for r in store.records(settings.issue_id("ACME")) if r.kind == close.CLOSED] == [P1]
    assert store.records(settings.issue_id("BETA")) == []


def test_close_of_a_feature_with_no_done_story_retires_it(rows: LocalState, db: Path):
    store = released([])
    store.set_project_lead(P1, ME)
    store.set_project_status(P1, "started")
    for id in ("s1", "s2"):
        store.set_issue_state(id, "Canceled")
    store.writes.clear()
    executor = Acts(rows, LocalRecords(db), lambda: store, Shell(), now=lambda: datetime(2026, 11, 20, tzinfo=UTC))
    assert executor.run(Close(P1, "ACME", features.of_project(store, "ACME", P1))) is None
    home = settings.issue_id("ACME")
    assert store.writes == [
        ("create_issue", home),
        ("cancel_issue", home),
        ("put_record", home, "clock", P1),
        ("set_project_dates", P1, None, None),
        ("set_project_labels", P1, []),
        ("set_project_status", P1, "canceled"),
    ]
    assert features.team_features(store, "ACME") == []


def test_settle_merge_asks_the_sign_offs_repository_once_a_minute(rows: LocalState, db: Path, tmp_path: Path):
    store = building()
    store.assign("s1", ME)
    [before] = store.issues(["s1"])
    signed = {"answer": "Sign off", "by": ME, "repo": "acme/widgets"}
    store.put_record("s1", Record("sign-off", "s1", "c2:v", "person:s", signed))
    pr = {"number": 7, "url": "https://github.com/acme/widgets/pull/7", "state": "MERGED"}
    pr |= {"headRefName": "acme-1-orders", "headRefOid": "c2"}
    shell, now = Gh([pr]), [datetime(2026, 12, 2, 16, 40, tzinfo=UTC)]
    executor = Acts(rows, LocalRecords(db), lambda: store, shell, now=lambda: now[0])
    action = SettleMerge("merged:ACME-1", "s1", "ACME-1", "acme-1-orders", tmp_path)
    line = executor.run(action)
    assert line == f"ACME-1 merged on GitHub; Linear still shows {before['state']}, which is Linear's to move"
    listed = ["gh", "pr", "list", "--repo", "acme/widgets", "--head", "acme-1-orders", "--state", "merged"]
    assert argvs(shell) == [[*listed, "--json", "number,url,state,headRefName,headRefOid"]]
    held = {"number": 7, "url": pr["url"], "head": "c2", "linear_state": before["state"]}
    assert [r.data for r in store.records("s1") if r.kind == "merged"] == [held]
    assert [a["url"] for a in store.attachments_of("s1")] == [pr["url"]]
    assert [w for w in store.writes if w[0] == "set_issue_state"] == []
    asked = len(shell.calls)
    assert executor.run(action) is None and len(shell.calls) == asked


def test_retire_merge_reads_linear_fresh_through_a_long_lived_cache(rows: LocalState, db: Path):
    store = building()
    store.assign("s1", ME)
    store.put_record("s1", Record("sign-off", "s1", "c2:v", "person:s", {"answer": "Sign off", "by": ME}))
    pr = {"number": 7, "url": "https://github.com/acme/widgets/pull/7", "headRefOid": "c2"}
    merged.settle(store, store.issues(["s1"])[0], pr)
    cached = CachedStore(store)
    executor = Acts(rows, LocalRecords(db), lambda: cached, Shell(), fresh=cached.forget)
    executor.run(RetireMerge("retire:ACME-1", "s1", "ACME-1"))
    store.set_issue_state("s1", "Done")
    executor.run(RetireMerge("retire:ACME-1", "s1", "ACME-1"))
    assert [r.data.get("retired") for r in store.records("s1") if r.kind == "merged"] == [True]
    held = len(store.writes)
    executor.run(RetireMerge("retire:ACME-1", "s1", "ACME-1"))
    assert len(store.writes) == held


def test_settle_merge_asks_again_once_the_clock_steps_back(rows: LocalState, db: Path, tmp_path: Path):
    store = building()
    store.assign("s1", ME)
    signed = {"answer": "Sign off", "by": ME, "repo": "acme/widgets"}
    store.put_record("s1", Record("sign-off", "s1", "c2:v", "person:s", signed))
    shell, now = Gh([]), [datetime(2026, 12, 2, 16, 40, tzinfo=UTC)]
    executor = Acts(rows, LocalRecords(db), lambda: store, shell, now=lambda: now[0])
    action = SettleMerge("merged:ACME-1", "s1", "ACME-1", "acme-1-orders", tmp_path)
    executor.run(action)
    asked = len(shell.calls)
    now[0] -= timedelta(hours=1)
    executor.run(action)
    assert len(shell.calls) > asked


def test_settle_merge_names_the_repository_from_the_clone_when_the_sign_off_has_none(
    rows: LocalState, db: Path, tmp_path: Path
):
    store = building()
    store.assign("s1", ME)
    store.put_record("s1", Record("sign-off", "s1", "c2:v", "person:s", {"answer": "Sign off", "by": ME}))
    pr = {"number": 7, "url": "https://github.com/acme/widgets/pull/7", "state": "MERGED"}
    shell = Gh([pr | {"headRefName": "acme-1-orders", "headRefOid": "c2"}])
    executor = Acts(rows, LocalRecords(db), lambda: store, shell, now=lambda: datetime(2026, 12, 2, tzinfo=UTC))
    executor.run(SettleMerge("merged:ACME-1", "s1", "ACME-1", "acme-1-orders", tmp_path))
    assert [argv[:3] for argv in argvs(shell)] == [["gh", "repo", "view"], ["gh", "pr", "list"]]
    assert [r.data["number"] for r in store.records("s1") if r.kind == "merged"] == [7]


def test_retire_merge_marks_the_record_once_linear_finishes_the_story(rows: LocalState, db: Path):
    store = building()
    store.assign("s1", ME)
    store.put_record("s1", Record("sign-off", "s1", "c2:v", "person:s", {"answer": "Sign off", "by": ME}))
    pr = {"number": 7, "url": "https://github.com/acme/widgets/pull/7", "headRefOid": "c2"}
    merged.settle(store, store.issues(["s1"])[0], pr)
    executor = Acts(rows, LocalRecords(db), lambda: store, Shell(), now=lambda: datetime(2026, 12, 2, tzinfo=UTC))
    assert executor.run(RetireMerge("retire:ACME-1", "s1", "ACME-1")) is None
    assert [r.data.get("retired") for r in store.records("s1") if r.kind == "merged"] == [None]
    store.set_issue_state("s1", "Done")
    executor.run(RetireMerge("retire:ACME-1", "s1", "ACME-1"))
    assert [r.data.get("retired") for r in store.records("s1") if r.kind == "merged"] == [True]
    assert executor.run(RetireMerge("retire:ACME-1", "missing", "ACME-9")) is None


NOT_TRUSTED = "Error: Workspace not trusted. Run claude in this folder and accept the trust dialog.\n"


class Untrusted(Shell):
    def __init__(self, *rows: dict, trusted: bool = False) -> None:
        super().__init__(*rows)
        self.trusted = trusted

    def __call__(self, argv, cwd=None, stdin=None):
        if argv[:2] == ["claude", "--bg"] and not self.trusted:
            self.calls.append((argv, cwd))
            return subprocess.CompletedProcess(argv, 1, "", NOT_TRUSTED)
        return super().__call__(argv, cwd, stdin)


def test_a_failed_launch_says_starting_retrying_and_no_claude_text(clone: Path, rows: LocalState, db: Path):
    store = building()
    heard = acts(rows, db, Shell(fail=(("claude", "--bg"),)), store).run(a_launch(store, clone))
    assert heard == "ACME-1 starting, retrying" and "claude" not in heard


def test_a_failed_spike_launch_names_the_spike(clone: Path, rows: LocalState, db: Path):
    heard = acts(rows, db, Shell(fail=(("claude", "--bg"),))).run(spike(clone))
    assert heard == "the unnamed spike starting, retrying"
    spikes.save_name(answers.state_dir(), "k1", "CORS")
    heard = acts(rows, db, Shell(fail=(("claude", "--bg"),))).run(spike(clone))
    assert heard == "the CORS spike starting, retrying"


def test_a_failed_resume_says_starting_retrying(rows: LocalState, db: Path, held: Path):
    wanted(rows, held)
    assert acts(rows, db, Shell(fail=(("claude", "--bg"),))).run(a_resume(held)) == "ACME-1 starting, retrying"


def test_an_untrusted_clone_writes_its_row_and_a_launch_that_lands_there_drops_it(
    clone: Path, rows: LocalState, db: Path
):
    shell = Untrusted()
    assert acts(rows, db, shell).run(spike(clone)) == "the unnamed spike starting, retrying"
    assert list(rows.keyed(clone_items.UNTRUSTED)) == [f"{clone_items.UNTRUSTED}{clone}"]
    shell.trusted = True
    assert acts(rows, db, shell).run(spike(clone)) is None
    assert rows.keyed(clone_items.UNTRUSTED) == {}


def test_the_trust_item_clears_when_a_resume_in_that_clone_lands(rows: LocalState, db: Path, held: Path, clone: Path):
    wanted(rows, held)
    shell = Untrusted(STOPPED)
    assert acts(rows, db, shell).run(a_resume(held)) == "ACME-1 starting, retrying"
    assert list(rows.keyed(clone_items.UNTRUSTED)) == [f"{clone_items.UNTRUSTED}{clone}"]
    shell.trusted = True
    assert acts(rows, db, shell).run(a_resume(held)) is None
    assert rows.keyed(clone_items.UNTRUSTED) == {}


class BadKey(Shell):
    def __init__(self, *rows: dict) -> None:
        super().__init__(*rows)
        self.good = False

    def __call__(self, argv, cwd=None, stdin=None):
        if argv[:2] == ["claude", "--bg"] and not self.good:
            self.calls.append((argv, cwd))
            return subprocess.CompletedProcess(argv, 1, "", BAD_KEY)
        return super().__call__(argv, cwd, stdin)


def test_three_failed_starts_ask_the_person_with_the_error_until_a_start_lands(
    clone: Path, rows: LocalState, db: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-0123456789")
    shell = BadKey()
    for _ in range(2):
        assert acts(rows, db, shell).run(spike(clone)) == "the unnamed spike starting, retrying"
    assert starts.items(rows.keyed(starts.FAILED), rows.hands()) == []
    acts(rows, db, shell).run(spike(clone))
    [item] = starts.items(rows.keyed(starts.FAILED), rows.hands())
    assert item.lines[0] == "the unnamed spike failed to start 3 times: Error: Invalid API key [redacted]"
    shell.good = True
    assert acts(rows, db, shell).run(spike(clone)) is None
    assert rows.keyed(starts.FAILED) == {}


def test_a_session_adopted_after_failed_starts_clears_its_failed_item(clone: Path, rows: LocalState, db: Path):
    for _ in range(3):
        acts(rows, db, BadKey()).run(spike(clone))
    [name] = [key.removeprefix(starts.FAILED) for key in rows.keyed(starts.FAILED)]
    assert acts(rows, db, BadKey()).run(Adopt(name, "n3w", "sid-new")) is None
    assert rows.keyed(starts.FAILED) == {}


def test_an_untrusted_start_is_left_to_its_trust_item(clone: Path, rows: LocalState, db: Path):
    for _ in range(3):
        acts(rows, db, Untrusted()).run(spike(clone))
    assert rows.keyed(starts.FAILED) == {}


def test_a_launch_failing_for_another_reason_writes_no_trust_row(clone: Path, rows: LocalState, db: Path):
    acts(rows, db, Shell(fail=(("claude", "--bg"),))).run(spike(clone))
    assert rows.keyed(clone_items.UNTRUSTED) == {}


def test_a_seed_records_on_this_machine_why_tuicr_was_not_seeded(rows: LocalState, db: Path, tmp_path: Path):
    from deckhand import seeding
    from deckhand.actions import Seed

    records = LocalRecords(db)
    seed = Seed("seed:ACME-1", "s1", tmp_path / "gone", "b0", "r1", (("f.txt", "contract site"),))
    assert Acts(rows, records, lambda: FakeStore(), Shell()).run(seed) is None
    [held] = [r for r in records.records("s1") if r.kind == seeding.KIND]
    assert (held.version, held.data) == ("r1", {"seeded": 0, "why": "the worktree gone is gone"})


def test_a_project_status_moves_the_project_forward_on_the_app_and_keeps_its_digest(rows: LocalState, db: Path):
    app = FakeStore()
    app.create_project(P1, "ACME", "Alpha", "", [features.FEATURE_LABEL])
    action = ProjectStatus(f"mirror:{P1}", f"mirror:{P1}:status", "started", P1, "started")
    assert Acts(rows, LocalRecords(db), lambda: FakeStore(), Shell(), app=lambda: app).run(action) is None
    assert app.writes[1:] == [("set_project_status", P1, "started")]
    assert rows.keyed(mirror.PREFIX) == {action.key: {"digest": "started"}}


def test_a_project_status_the_person_passed_is_kept_and_its_digest_still_written(rows: LocalState, db: Path):
    app = FakeStore()
    app.create_project(P1, "ACME", "Alpha", "", [features.FEATURE_LABEL])
    app.set_project_status(P1, "canceled")
    app.writes.clear()
    action = ProjectStatus(f"mirror:{P1}", f"mirror:{P1}:status", "completed", P1, "completed")
    assert Acts(rows, LocalRecords(db), lambda: app, Shell(), app=lambda: app).run(action) is None
    assert app.writes == []
    assert rows.keyed(mirror.PREFIX) == {action.key: {"digest": "completed"}}


def test_a_close_whose_completed_status_linear_refuses_says_so(rows: LocalState, db: Path):
    store = released([])
    store.set_project_lead(P1, ME)
    store.set_project_status(P1, "started")

    def refused(project: str, kind: str) -> None:
        raise Refusal("the workspace has no completed project status")

    store.set_project_status = refused
    executor = Acts(rows, LocalRecords(db), lambda: store, Shell(), now=lambda: datetime(2026, 11, 20, tzinfo=UTC))
    line = executor.run(Close(P1, "ACME", features.of_project(store, "ACME", P1)))
    assert line == "the project status of Alpha still reads started; set it to completed in Linear"
    assert isinstance(line, Said)
