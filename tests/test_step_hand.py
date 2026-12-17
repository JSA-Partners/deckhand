from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from deckhand import answers, asks, config, features, fleet, launch, policy, spikes, startable, versions
from deckhand.features import FEATURE_LABEL
from deckhand.ops import create_id
from deckhand.planning import save_section
from deckhand.policy import Policy
from deckhand.records import HAND, Record
from deckhand.step import Refusal
from deckhand.steps.hand import Hand
from deckhand.store.fake import FakeStore
from deckhand.store.local import default_path
from deckhand.store.state import HandRow, LocalState
from tests.origin import publish
from tests.shell import Shell, row
from tests.test_clock import started as clocked
from tests.test_feature_approval import P1, approve_everything, setup
from tests.test_queue import started
from tests.test_step_stories import setup as empty_feature

ME = "viewer-1"
TEAM = ["--team-key", "ACME"]
WIDGETS = 'repository_label = "widgets"\n'


@pytest.fixture(autouse=True)
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path / "state"))
    return tmp_path / "state"


@pytest.fixture
def clone(tmp_path: Path) -> Path:
    path = tmp_path / "widgets"
    publish(path, {policy.FILE: WIDGETS})
    (path / policy.FILE).write_text(WIDGETS)
    configure(path, 1)
    return path


def configure(clone: Path, slot_cap: int) -> None:
    directory = config.config_dir()
    directory.mkdir(parents=True, exist_ok=True)
    text = f'slot_cap = {slot_cap}\n\n[clones]\nwidgets = "{clone}"\n'
    (directory / config.FILE).write_text(text)


def building() -> FakeStore:
    store = setup()
    approve_everything(store)
    return store


def hand(store: FakeStore, shell: Shell) -> Hand:
    return Hand(store, shell)


def decided(store: FakeStore, story: str, nonce: str) -> None:
    store.put_record(story, Record(asks.QUESTION, f"{story}:q-{nonce}", "v1", HAND, {"question": "Which queue?"}))
    data = {"answer": "Redis", "nonce": nonce, "by": ME}
    store.put_record(story, Record(asks.ANSWER, f"q-{nonce}", "v1", "person:session-1", data))


def test_spike_on_an_idle_but_alive_session_starts_nothing(
    clone: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    store = empty_feature()
    key = spikes.key(P1, QUESTION)
    shell = Shell(spike_row(key, "idle", "idle"))
    hand(store, shell).apply(
        ["spike", "--repository", "widgets", "--name", "Queue order", "--file", question_file(tmp_path), *TEAM]
    )
    assert shell.launches() == []
    assert wanted() == {}
    assert capsys.readouterr().out.strip() == f"spike-{key} is already live"


def test_an_idle_hand_on_its_own_prompt_is_never_due(clone: Path):
    store, shell = building(), Shell()
    store.assign("s1", ME)
    store.assign("s2", "someone-else")
    started(store, "s1")
    shell.rows = [row("ACME-1", "idle", "idle") | {"waitingFor": "input needed"}]
    feature = features.open_feature(store, "ACME")
    hands = fleet.hands(fleet.sessions(shell).sessions)
    clones = config.local().clones
    [work] = [w for w in startable.startable(store, feature, ME, clones) if w.story["identifier"] == "ACME-1"]
    assert not startable.due(store, work, feature, hands, lambda _: Policy.load(clone), 0)
    shell.rows = [row("ACME-1", "failed")]
    assert startable.due(
        store, work, feature, fleet.hands(fleet.sessions(shell).sessions), lambda _: Policy.load(clone), 0
    )


def test_context_shows_live_hands(clone: Path, capsys: pytest.CaptureFixture[str]):
    store, shell = building(), Shell(row("ACME-1", "working", "busy"))
    hand(store, shell).context(TEAM)
    assert capsys.readouterr().out.splitlines() == ["live: hand-ACME-1 working"]
    hand(store, Shell(fleet_fails=True)).context(TEAM)
    assert "the fleet read failed" in capsys.readouterr().out


def test_context_shows_a_resumed_hand_under_a_title_of_its_own(clone: Path, capsys: pytest.CaptureFixture[str]):
    with LocalState(default_path()) as rows:
        rows.want("hand-ACME-1", "ACME-1", "s1", "story", "/w")
        rows.launched("hand-ACME-1", "07fc8010")
    titled = row("ACME-1", "working", "busy") | {"id": "07fc8010", "name": "acme-1 plan", "sessionId": "07fc-uuid"}
    hand(building(), Shell(titled)).context(TEAM)
    assert capsys.readouterr().out.splitlines() == ["live: hand-ACME-1 working"]


def test_context_says_the_hand_rows_could_not_be_read(clone: Path, capsys: pytest.CaptureFixture[str]):
    default_path().mkdir(parents=True)
    hand(building(), Shell(row("ACME-1", "working", "busy"))).context(TEAM)
    [note, *_] = capsys.readouterr().out.splitlines()
    assert note == f"the hand rows could not be read: {default_path().name} in the state folder " + (
        f"{default_path().parent} cannot be opened"
    )


QUESTION = "Does the queue keep order?"


def planning() -> FakeStore:
    return setup()


def question_file(tmp_path: Path, text: str = QUESTION) -> str:
    path = tmp_path / "question.md"
    path.write_text(text)
    return str(path)


def spike_row(key: str, state: str, status: str | None = None) -> dict:
    return row("x", state, status) | {"name": f"spike-{key}"}


def wanted() -> dict[str, HandRow]:
    with LocalState(default_path()) as rows:
        return rows.hands()


def test_spike_writes_a_wanted_row_and_launches_nothing(clone: Path, tmp_path: Path, capsys):
    store, shell = empty_feature(), Shell()
    hand(store, shell).apply(
        ["spike", "--repository", "widgets", "--name", "Queue order", "--file", question_file(tmp_path), *TEAM]
    )
    key = spikes.key(P1, QUESTION)
    name = f"spike-{key}"
    assert spikes.question_path(answers.state_dir(), key).read_text() == QUESTION
    [row_] = wanted().values()
    worktree = str(clone / ".worktrees" / name)
    assert (row_.name, row_.ref, row_.issue, row_.kind, row_.cwd) == (name, key, "", launch.SPIKE, worktree)
    assert shell.launches() == []
    assert [a for a, _ in shell.calls if a[:2] == ["git", "worktree"]] == []
    assert capsys.readouterr().out.strip() == f"asked spike {key}: the engine starts it"


@pytest.mark.parametrize("args", [["fill"], ["start", "ACME-1"], ["wake", "ACME-1"]])
def test_hand_apply_refuses_fill_start_and_wake(clone: Path, args: list[str]):
    store, shell = building(), Shell()
    written = list(store.writes)
    with pytest.raises(Refusal, match="apply takes spike"):
        hand(store, shell).apply([*args, *TEAM])
    assert store.writes == written
    assert shell.calls == []
    assert wanted() == {}


def test_spike_refused_once_stories_exist(clone: Path, tmp_path: Path):
    store, shell = planning(), Shell()
    written = list(store.writes)
    with pytest.raises(Refusal, match="already has stories"):
        hand(store, shell).apply(
            ["spike", "--repository", "widgets", "--name", "Queue order", "--file", question_file(tmp_path), *TEAM]
        )
    assert store.writes == written
    assert shell.launches() == []
    assert wanted() == {}
    assert not (answers.state_dir() / "spikes").exists()


def test_spike_refused_after_approval(clone: Path, tmp_path: Path):
    store, shell = building(), Shell()
    with pytest.raises(Refusal, match="already has stories"):
        hand(store, shell).apply(
            ["spike", "--repository", "widgets", "--name", "Queue order", "--file", question_file(tmp_path), *TEAM]
        )
    assert shell.launches() == []
    assert wanted() == {}


def test_spike_holds_a_slot(clone: Path, tmp_path: Path):
    store = empty_feature()
    key = spikes.key(P1, QUESTION)
    shell = Shell(spike_row("0123456789ab", "working", "busy"))
    with pytest.raises(Refusal, match="no slot is free: 1 of 1 in use"):
        hand(store, shell).apply(
            ["spike", "--repository", "widgets", "--name", "Queue order", "--file", question_file(tmp_path), *TEAM]
        )
    assert shell.launches() == []
    assert wanted() == {}
    assert not spikes.question_path(answers.state_dir(), key).exists()


def test_spike_already_live_starts_nothing(clone: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    store = empty_feature()
    key = spikes.key(P1, QUESTION)
    shell = Shell(spike_row(key, "working", "busy"))
    hand(store, shell).apply(
        ["spike", "--repository", "widgets", "--name", "Queue order", "--file", question_file(tmp_path), *TEAM]
    )
    assert shell.launches() == []
    assert wanted() == {}
    assert capsys.readouterr().out.strip() == f"spike-{key} is already live"


def test_spike_refused_once_it_has_answered(clone: Path, tmp_path: Path):
    store = empty_feature()
    key = spikes.key(P1, QUESTION)
    store.put_document(spikes.answer_id(P1, key), P1, spikes.TITLE + QUESTION, "Yes.")
    for shell in (Shell(), Shell(spike_row(key, "working", "busy"))):
        with pytest.raises(Refusal, match=f"spike {key} has answered; read it with deckhand plan context spike {key}"):
            hand(store, shell).apply(
                ["spike", "--repository", "widgets", "--name", "Queue order", "--file", question_file(tmp_path), *TEAM]
            )
        assert shell.launches() == []
        assert wanted() == {}
        assert not spikes.question_path(answers.state_dir(), key).exists()


def test_spike_takes_a_question_file_with_one_trailing_newline(clone: Path, tmp_path: Path):
    store, shell = empty_feature(), Shell()
    hand(store, shell).apply(
        [
            "spike",
            "--repository",
            "widgets",
            "--name",
            "Queue order",
            "--file",
            question_file(tmp_path, QUESTION + "\n"),
            *TEAM,
        ]
    )
    key = spikes.key(P1, QUESTION)
    assert spikes.question_path(answers.state_dir(), key).read_text() == QUESTION
    assert spikes.keys(answers.state_dir(), P1) == {key}


def test_spike_refused_by_policy_writes_nothing(clone: Path, tmp_path: Path):
    (clone / ".claude" / "deckhand.toml").write_text('repository_label = "widgets"\nbogus = 1\n')
    store, shell = empty_feature(), Shell()
    with pytest.raises(Refusal, match="unknown key bogus"):
        hand(store, shell).apply(
            ["spike", "--repository", "widgets", "--name", "Queue order", "--file", question_file(tmp_path), *TEAM]
        )
    assert shell.launches() == []
    assert wanted() == {}
    assert [a for a, _ in shell.calls if a[:3] == ["git", "worktree", "add"]] == []
    assert not (answers.state_dir() / "spikes").exists()
    assert not (clone / ".worktrees").exists()


def test_context_names_a_live_spike(clone: Path, capsys: pytest.CaptureFixture[str]):
    store, shell = empty_feature(), Shell(spike_row("0123456789ab", "working", "busy"))
    hand(store, shell).context(TEAM)
    assert capsys.readouterr().out.splitlines()[:1] == ["live: spike-0123456789ab working"]


@pytest.mark.parametrize("text", ["one\ntwo", "x" * 201, "", "\n", "a\tb", "a\rb", "q\n\nmore"])
def test_spike_refuses_a_question_a_title_cannot_hold(clone: Path, tmp_path: Path, text: str):
    store, shell = empty_feature(), Shell()
    with pytest.raises(Refusal, match="^the spike question "):
        hand(store, shell).apply(
            [
                "spike",
                "--repository",
                "widgets",
                "--name",
                "Queue order",
                "--file",
                question_file(tmp_path, text),
                *TEAM,
            ]
        )
    assert shell.launches() == []
    assert wanted() == {}
    assert not (answers.state_dir() / "spikes").exists()


@pytest.mark.parametrize(("given", "named"), [(["--repository", "gadgets"], "gadgets"), ([], "a repository")])
def test_spike_refuses_a_repository_without_a_clone_and_names_the_labels(
    clone: Path, tmp_path: Path, given: list[str], named: str
):
    store, shell = empty_feature(), Shell()
    with pytest.raises(Refusal, match=f"no clone for {named} in .*; pass --repository with one of: widgets$"):
        hand(store, shell).apply(["spike", *given, "--name", "Queue order", "--file", question_file(tmp_path), *TEAM])
    assert shell.launches() == []
    assert wanted() == {}


def test_a_draft_hand_starts_once_the_contract_is_saved(clone: Path):
    store = setup(unsaved=("Contract",))
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    story = features.story(store, feature, "ACME-1")
    clones = config.local().clones
    reason = f"the Contract of {features.describe(feature.project)} is not saved, so no story is drafted yet"
    assert startable.why_not(store, feature, story, ME, [], clones) == reason
    save_section(store, feature, "Contract", "POST /orders.", True)
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    found = startable.startable(store, feature, ME, clones)
    assert [(w.story["identifier"], w.kind) for w in found] == [("ACME-1", "draft"), ("ACME-2", "draft")]


def test_a_draft_hand_waits_for_the_persons_answer_about_customer_data(clone: Path):
    store = setup()
    item = {"item": "Keep emails", "customer_data": True}
    store.put_record("s2", Record("stub", "receipts", "1", versions.MAP_AUTHOR, {"decisions": [item]}))
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    story = features.story(store, feature, "ACME-2")
    clones = config.local().clones
    reason = "ACME-2 waits on its decision item Keep emails, not answered yet"
    assert startable.why_not(store, feature, story, ME, [], clones) == reason
    found = startable.startable(store, feature, ME, clones)
    assert [(w.story["identifier"], w.kind) for w in found] == [("ACME-1", "draft")]
    answered = {"decisions": [item | {"draft": "Only for a year"}]}
    store.put_record("s2", Record("stub", "receipts", "1", versions.MAP_AUTHOR, answered))
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    found = startable.startable(store, feature, ME, clones)
    assert [(w.story["identifier"], w.kind) for w in found] == [("ACME-1", "draft"), ("ACME-2", "draft")]


class CountingStore(FakeStore):
    def __init__(self) -> None:
        super().__init__()
        self.viewers = 0

    def viewer(self) -> dict:
        self.viewers += 1
        return super().viewer()


def two_features() -> CountingStore:
    store = CountingStore()
    store.add_repository_label("ACME", "widgets")
    for name, lead in (("Alpha", "viewer-2"), ("Beta", ME)):
        project = create_id(f"ACME:{name}", "feature")
        store.create_project(project, "ACME", name, "", [FEATURE_LABEL])
        store.set_project_dates(project, "2026-11-16", "2026-11-23")
        clocked(store, "2026-11-16T00:00:00Z", project)
        store.set_project_lead(project, lead)
    return store


def test_spike_picks_the_feature_i_own_before_the_engine_has_a_snapshot(clone: Path, tmp_path: Path):
    store, shell = two_features(), Shell()
    Hand(store, shell).apply(
        ["spike", "--repository", "widgets", "--name", "Queue order", "--file", question_file(tmp_path), *TEAM]
    )
    key = spikes.key(create_id("ACME:Beta", "feature"), QUESTION)
    assert [row_.name for row_ in wanted().values()] == [f"spike-{key}"]
    assert shell.launches() == []
    assert store.viewers == 1


def test_context_names_the_feature_i_own_before_the_engine_has_a_snapshot(capsys: pytest.CaptureFixture[str]):
    store = two_features()
    Hand(store, Shell()).context([*TEAM, "--json"])
    assert json.loads(capsys.readouterr().out)["feature"] == "Beta"
    assert store.viewers == 1


def test_a_spike_records_its_box(clone: Path, tmp_path: Path):
    store, shell = empty_feature(), Shell()
    asked = ["spike", "--repository", "widgets", "--name", "Queue order", "--file", question_file(tmp_path), *TEAM]
    moment = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    Hand(store, shell, now=lambda: moment).apply([*asked, "--box", "45"])
    key = spikes.key(P1, QUESTION)
    with LocalState(default_path()) as rows:
        assert rows.get(f"spike-box:{key}") == {
            "minutes": 45,
            "asked_at": "2026-12-01T09:00:00Z",
            "boxes": 1,
            "stopped": False,
        }


def test_a_spike_without_a_box_gets_the_default(clone: Path, tmp_path: Path):
    store, shell = empty_feature(), Shell()
    asked = ["spike", "--repository", "widgets", "--name", "Queue order", "--file", question_file(tmp_path), *TEAM]
    Hand(store, shell, now=lambda: datetime(2026, 12, 1, 9, 0, tzinfo=UTC)).apply(asked)
    with LocalState(default_path()) as rows:
        assert rows.get(f"spike-box:{spikes.key(P1, QUESTION)}")["minutes"] == 120


@pytest.mark.parametrize("minutes", ["14", "481", "0", "-5", "ten"])
def test_a_box_outside_the_limits_refuses(clone: Path, tmp_path: Path, minutes: str):
    store, shell = empty_feature(), Shell()
    asked = [
        "spike",
        "--repository",
        "widgets",
        "--name",
        "Queue order",
        "--file",
        question_file(tmp_path),
        *TEAM,
        "--box",
        minutes,
    ]
    with pytest.raises(Refusal, match="^--box takes 15 to 480 minutes$"):
        Hand(store, shell).apply(asked)
    assert wanted() == {}
    with LocalState(default_path()) as rows:
        assert rows.keyed("spike-box:") == {}


def test_a_spike_with_two_features_open_takes_the_project(clone: Path, tmp_path: Path):
    from tests.test_step_stories import P2, second_feature

    store, shell = empty_feature(), Shell()
    second_feature(store)
    with pytest.raises(Refusal, match=f"Beta \\({P2}\\), Alpha \\({P1}\\); pass --project ID$"):
        hand(store, shell).apply(
            ["spike", "--repository", "widgets", "--name", "Queue order", "--file", question_file(tmp_path), *TEAM]
        )
    assert wanted() == {}
    args = [
        "spike",
        "--repository",
        "widgets",
        "--name",
        "Queue order",
        "--file",
        question_file(tmp_path),
        "--project",
        P1,
        *TEAM,
    ]
    hand(store, shell).apply(args)
    assert [r.ref for r in wanted().values()] == [spikes.key(P1, QUESTION)]


def test_only_the_owner_asks_a_spike(clone: Path, tmp_path: Path):
    from tests.test_step_stories import P2, second_feature

    store, shell = empty_feature(), Shell()
    store.set_project_lead(P1, "viewer-2")
    ask = ["spike", "--repository", "widgets", "--name", "Queue order", "--file", question_file(tmp_path), *TEAM]
    with pytest.raises(Refusal, match="^only viewer-2, who owns Alpha, plans it$"):
        hand(store, shell).apply(ask)
    second_feature(store)
    with pytest.raises(Refusal, match="^only viewer-2, who owns Alpha, plans it$"):
        hand(store, shell).apply([*ask, "--project", P1])
    assert wanted() == {}
    hand(store, shell).apply(ask)
    assert [r.ref for r in wanted().values()] == [spikes.key(P2, QUESTION)]


def test_hand_usage_names_both_limits():
    from deckhand.steps.hand import USAGE

    assert "--file QUESTION.md (one line, at most 200 characters) --name NAME (at most 24 characters)" in USAGE


def test_a_spike_keeps_its_name_beside_its_question(clone: Path, tmp_path: Path):
    store, shell = empty_feature(), Shell()
    hand(store, shell).apply(
        ["spike", "--repository", "widgets", "--name", " Queue order ", "--file", question_file(tmp_path), *TEAM]
    )
    assert spikes.name(answers.state_dir(), spikes.key(P1, QUESTION)) == "Queue order"


def test_a_spike_name_over_24_characters_is_refused(clone: Path, tmp_path: Path):
    store, shell = empty_feature(), Shell()
    written = list(store.writes)
    long = "x" * 25
    with pytest.raises(Refusal) as refusal:
        hand(store, shell).apply(
            ["spike", "--repository", "widgets", "--name", long, "--file", question_file(tmp_path), *TEAM]
        )
    assert str(refusal.value) == "the spike name is 25 characters; at most 24"
    assert store.writes == written
    assert shell.calls == []
    assert wanted() == {}
    assert not (answers.state_dir() / "spikes").exists()


def test_a_spike_without_a_name_is_refused(clone: Path, tmp_path: Path):
    store, shell = empty_feature(), Shell()
    with pytest.raises(Refusal, match="^spike needs --name NAME"):
        hand(store, shell).apply(["spike", "--repository", "widgets", "--file", question_file(tmp_path), *TEAM])
    assert wanted() == {}
    assert not (answers.state_dir() / "spikes").exists()
