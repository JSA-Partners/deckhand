from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from deckhand import answers, features, implplan, linker, reading, settings, signoff
from deckhand.config import LocalConfig
from deckhand.features import FEATURE_LABEL
from deckhand.fleet import Fleet
from deckhand.ops import create_id
from deckhand.records import Record
from deckhand.steps.after import After
from deckhand.steps.build import Build
from deckhand.steps.decide import Decide
from deckhand.steps.hand import Hand
from deckhand.steps.merge import Merge
from deckhand.steps.review import Review
from deckhand.steps.signoff import Signoff
from deckhand.steps.stories import Stories
from deckhand.store import open as store_open
from deckhand.store.cached import READS, CachedStore
from deckhand.store.fake import FakeStore
from deckhand.store.linear import LinearStore
from deckhand.store.local import LocalRecords
from tests.conftest import CountingStore
from tests.fake_graphql import FakeGraphQL
from tests.shell import Shell
from tests.test_clock import started
from tests.test_feature_approval import P1, load, mapped, reapprove, reviewed, setup
from tests.test_implplan import BASE, Git, manifest, repo
from tests.test_mirror import named
from tests.test_step_after import chored
from tests.test_step_build import Shell as BuildShell
from tests.test_step_hand import TEAM, clone
from tests.test_step_review import planned, state, submit
from tests.test_step_signoff import Gh, ready
from tests.test_step_stories import entry
from tests.test_step_stories import setup as unmapped

__all__ = ["clone", "repo", "state"]

BOUND = 10
DAY = datetime(2026, 11, 17, 12, tzinfo=UTC)

Serve = Callable[[FakeStore], dict[str, FakeGraphQL]]


def released(store: FakeStore, name: str, start: str, target: str | None = None) -> None:
    id = create_id(f"ACME:{name}", "feature")
    store.create_project(id, "ACME", name, "", [FEATURE_LABEL])
    store.set_project_dates(id, start, target)
    for n in range(5):
        store.create_issue(f"{name.lower()}{n}", "ACME", f"{name} {n}", "", id, ["widgets"])
        store.set_issue_state(f"{name.lower()}{n}", "Done")


def with_released(store: FakeStore) -> FakeStore:
    for name, start in (("Beta", "2026-10-19"), ("Gamma", "2026-10-26"), ("Delta", "2026-11-02")):
        released(store, name, start)
    return store


def alpha(stories: int) -> FakeStore:
    store = setup()
    for n in range(3, stories + 1):
        store.create_issue(f"s{n}", "ACME", f"Story {n}", f"Outcome: {n}.", P1, ["widgets"])
    for n in range(1, stories):
        store.relate(f"s{n}", f"s{n + 1}")
    reviewed(store)
    for story in load(store).live:
        mapped(store, story["id"], algorithm=story["id"] == "s1")
    reapprove(store)
    return with_released(store)


@pytest.fixture
def team(tmp_path: Path, repo: Path) -> FakeStore:
    store = planned(tmp_path, repo)
    mapped(store, "s1", algorithm=True)
    return with_released(store)


@pytest.fixture
def opened(
    team: FakeStore, monkeypatch: pytest.MonkeyPatch, counting_store: Callable[[FakeStore], CountingStore]
) -> dict[str, CountingStore]:
    found = {"app": counting_store(team), "person": counting_store(team)}

    def open_store(
        role: str, teams: dict[str, str] | None = None, person: object = None, places: object = None
    ) -> CachedStore:
        found[role].opens += 1
        return CachedStore(found[role])

    monkeypatch.setattr(store_open, "open_store", open_store)
    return found


class Seeded(LocalRecords):
    def __init__(self, store: FakeStore, path: Path) -> None:
        super().__init__(path)
        self._store = store

    def put_record(self, issue: str, record: Record) -> int:
        return self._store.put_record(issue, record)

    def records(self, issue: str) -> list[Record]:
        return self._store.records(issue)

    def recorded(self, kind: str) -> list[str]:
        return self._store.recorded(kind)


@pytest.fixture
def linear(monkeypatch: pytest.MonkeyPatch) -> Serve:
    def serve(store: FakeStore) -> dict[str, FakeGraphQL]:
        clients = {"app": FakeGraphQL(store), "person": FakeGraphQL(store)}
        monkeypatch.setattr(store_open.Credentials, "load", staticmethod(lambda folder: "credentials"))
        monkeypatch.setattr(store_open, "connect", lambda credentials, role, meter: clients[role])
        monkeypatch.setattr(store_open, "LocalRecords", lambda path: Seeded(store, path))
        return clients

    return serve


def queries(clients: dict[str, FakeGraphQL]) -> list[str]:
    return [name for client in clients.values() for name in client.queries]


def reads(counting: CountingStore) -> list[tuple]:
    return [call for call in counting.log if call[0] in READS]


def repeated(counting: CountingStore) -> list[tuple]:
    return [call for call, n in Counter(reads(counting)).items() if n > 1]


def engine_read() -> reading.Reading:
    return reading.read(
        store_open.open_store("app"), lambda: store_open.open_store("person"), "ACME", Fleet(), LocalConfig(), DAY
    )


def run_read() -> None:
    found = engine_read()
    assert (found.facts["feature"], [row["ref"] for row in found.facts["order"]]) == ("Alpha", ["ACME-1", "ACME-2"])


def test_the_engine_read_reads_each_linear_object_at_most_once(clone: Path, opened: dict[str, CountingStore]):
    run_read()
    assert repeated(opened["app"]) == []
    assert reads(opened["person"]) == [("viewer", (), ())]


def test_build_review_and_decide_contexts_read_each_object_at_most_once(
    repo: Path, opened: dict[str, CountingStore], capsys: pytest.CaptureFixture[str]
):
    runs = {
        "build": lambda: Build(None, BuildShell(), repo).context(["ACME-1", *TEAM, "--json"]),
        "review": lambda: Review(None, Git(BASE), repo).context(["ACME-1", "--stage", "plan", *TEAM, "--json"]),
        "decide": lambda: Decide(None).context(["lean", "ACME-1", *TEAM, "--json"]),
    }
    found = {}
    for name, run in runs.items():
        for counting in opened.values():
            counting.log.clear()
        run()
        capsys.readouterr()
        found[name] = {role: repeated(counting) for role, counting in opened.items()}
    assert found == {name: {"app": [], "person": []} for name in runs}


def test_hand_context_reads_each_object_at_most_once(
    clone: Path, opened: dict[str, CountingStore], capsys: pytest.CaptureFixture[str]
):
    Hand(None, Shell()).context([*TEAM, "--json"])
    assert json.loads(capsys.readouterr().out)["feature"] == "Alpha"
    assert repeated(opened["app"]) == []
    assert opened["person"].opens == 0


def test_build_context_with_four_stories_stays_under_ten_requests(
    tmp_path: Path, repo: Path, linear: Serve, capsys: pytest.CaptureFixture[str]
):
    store = alpha(4)
    submit(store, tmp_path, repo)
    capsys.readouterr()
    served = linear(store)
    Build(None, BuildShell(), repo).context(["ACME-1", *TEAM, "--json"])
    assert json.loads(capsys.readouterr().out)["story"] == "ACME-1"
    assert len(queries(served)) < BOUND
    assert "IssueRelations" not in queries(served)


def _teammates_release(store: FakeStore, n: int) -> None:
    id = create_id(f"ACME:Mate{n}", "feature")
    store.create_project(id, "ACME", f"Mate {n}", "", [FEATURE_LABEL])
    store.set_project_dates(id, "2026-11-23", "2026-11-30")
    started(store, "2026-11-23T00:00:00Z", id)
    store.set_project_lead(id, "viewer-9")
    store.create_issue(f"mate{n}", "ACME", f"Mate {n}", "Outcome.", id, ["widgets"])
    store.set_issue_state(f"mate{n}", "Done")


def _mirrored(store: FakeStore) -> FakeStore:
    feature = features.of_project(store, "ACME", P1)
    assert feature.approval is not None
    held = {"version": feature.approval.version, "approvedBy": str(feature.approval.data["name"])}
    for story in feature.live:
        store.attach(story["id"], "https://linear.app/contract", "Plan approved", "", held)
    return store


@pytest.mark.parametrize("waiting", [0, 1, 4, 8])
def test_an_idle_link_loads_only_the_owners_release_whatever_teammates_wait_on(linear: Serve, waiting: int):
    store = _mirrored(named(_idle(_history(alpha(2), 153, parked=6))))
    for n in range(waiting):
        _teammates_release(store, n)
    served = linear(store)
    found = linker.link("ACME", Fleet, lambda: 0.0)
    assert found.reading is not None and found.reading.facts["feature"] == "Alpha"
    counts = Counter(name for name in queries(served) if name != "TeamId")
    assert counts["ProjectIssues"] == 1
    assert sum(counts.values()) <= 4, counts


def test_an_idle_link_after_every_close_reads_the_last_closed_release_once(linear: Serve):
    store = _mirrored(named(_closed(_history(alpha(2), 153, parked=6))))
    for n in range(4):
        _teammates_release(store, n)
    served = linear(store)
    found = linker.link("ACME", Fleet, lambda: 0.0)
    assert found.reading is not None and found.reading.facts["feature"] == "Alpha"
    counts = Counter(name for name in queries(served) if name != "TeamId")
    assert counts == Counter({"Viewer": 1, "FeatureProjects": 1, "Project": 1, "ProjectIssues": 1, "TeamLabels": 1})


def _with_chore(store: FakeStore, story: str) -> None:
    plan = manifest(after_merge=["rotate the webhook secret"])
    store.put_record(story, Record(implplan.PURPOSE, story, "p1", "agent:implplan", plan))
    store.put_record(story, Record(signoff.KIND, story, "c1:digest", "person:sess", {"answer": "Sign off"}))


def test_chore_features_cost_no_request_of_their_own(linear: Serve):
    store = alpha(2)
    counts = []
    for story, name in (("beta0", "Beta"), ("gamma0", "Gamma"), ("delta0", "Delta")):
        _with_chore(store, story)
        served = linear(store)
        found = engine_read()
        assert name in [f.project["name"] for f in found.chores]
        counts.append(Counter(queries(served)))
    assert counts[0] == counts[1] == counts[2]
    assert counts[0]["ProjectIssues"] == 1


def _operator(store: FakeStore, tmp_path: Path, user: str, stories: list[str]) -> None:
    approval = load(store).approval
    assert approval is not None
    other = store.operator(user, user)
    written = LinearStore(FakeGraphQL(other), LocalRecords(tmp_path / f"{user}.db"))
    written.issue("s1")
    join = {"answer": "Join", "by": user}
    written.put_record("s1", Record("crew-join", f"{P1}:{user}", approval.version, "person:s", join))
    for id in stories:
        claim = {"by": user, "name": user, "branch": f"{user}-{id}"}
        written.put_record(id, Record("claim", id, f"c-{user}", "agent:claim", claim))
    assert [a["creator"] for a in other.attachments_of("s1")].count(user) == 1


def _joined(found: reading.Reading, users: tuple[str, ...]) -> None:
    assert found.feature is not None
    assert {s for (kind, s) in found.feature.shared if kind == "crew-join"} == {f"{P1}:{u}" for u in users}


def test_engine_read_with_records_on_ten_stories_stays_under_ten_requests(tmp_path: Path, linear: Serve):
    store = alpha(10)
    _operator(store, tmp_path, "bea", [f"s{n}" for n in range(1, 11)])
    served = linear(store)
    found = engine_read()
    assert len(found.facts["order"]) == 10
    _joined(found, ("bea",))
    assert len(queries(served)) < BOUND, Counter(queries(served))


def test_request_count_is_constant_in_operator_count(tmp_path: Path, linear: Serve):
    counts = []
    for operators in (("bea",), ("bea", "cy")):
        store = alpha(4)
        folder = tmp_path / str(len(operators))
        folder.mkdir()
        for user in operators:
            _operator(store, folder, user, ["s1", "s2", "s3", "s4"])
        served = linear(store)
        found = engine_read()
        assert len(found.facts["order"]) == 4
        _joined(found, operators)
        counts.append(Counter(queries(served)))
    assert counts[0] == counts[1]
    assert sum(counts[0].values()) < BOUND


def test_each_open_feature_adds_a_project_issues_and_a_project_documents_request(linear: Serve):
    store = alpha(2)
    settings.put(store, "ACME", settings.Settings(features_in_progress=2))
    served = linear(store)
    engine_read()
    one = Counter(queries(served))
    omega = create_id("ACME:Omega", "feature")
    store.create_project(omega, "ACME", "Omega", "", [FEATURE_LABEL])
    store.set_project_dates(omega, "2026-11-23", "2026-11-30")
    started(store, "2026-11-23T00:00:00Z", omega)
    store.create_issue("omega0", "ACME", "Open", "Outcome.", omega, ["widgets"])
    served = linear(store)
    engine_read()
    two = Counter(queries(served))
    assert two["ProjectIssues"] == one["ProjectIssues"] + 1
    assert two - one == Counter({"ProjectIssues": 1, "ProjectDocuments": 1})
    assert sum(two.values()) < BOUND


def test_request_count_is_constant_in_story_count(linear: Serve):
    counts = []
    for stories in (2, 6):
        served = linear(alpha(stories))
        assert len(engine_read().facts["order"]) == stories
        counts.append(len(queries(served)))
    assert counts[0] == counts[1]


def _signed(tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]) -> tuple[FakeStore, Callable[[], None]]:
    state = answers.state_dir()
    store = ready(tmp_path, repo, state, capsys)
    capsys.readouterr()
    Decide(store, runner=BuildShell(), repo=repo).context(["sign-off", "ACME-1", *TEAM, "--json"])
    asked = json.loads(capsys.readouterr().out)
    question = asked["tool_input"]["questions"][0]
    picked = {"questions": [question], "answers": {question["question"]: "Sign off"}}
    answers.bind(f"toolu_{asked['nonce']}", asked["nonce"], state)
    answers.record({"session_id": "sess", "tool_use_id": f"toolu_{asked['nonce']}", "tool_response": picked}, state)
    return store, lambda: Decide(None, runner=BuildShell(), repo=repo).apply([asked["nonce"], *TEAM])


def _done(tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]) -> tuple[FakeStore, Callable[[], None]]:
    store = chored()
    store.set_issue_state("s1", "Done")
    return store, lambda: After(None).context(["ACME-1", *TEAM, "--json"])


def _ready(run: Callable[[Path], None]) -> Callable[..., tuple[FakeStore, Callable[[], None]]]:
    def made(tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]) -> tuple[FakeStore, Callable[[], None]]:
        return ready(tmp_path, repo, answers.state_dir(), capsys), lambda: run(repo)

    return made


def _alpha(run: Callable[[Path], None]) -> Callable[..., tuple[FakeStore, Callable[[], None]]]:
    def made(tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]) -> tuple[FakeStore, Callable[[], None]]:
        store = alpha(4)
        submit(store, tmp_path, repo)
        return store, lambda: run(repo)

    return made


COMMANDS = {
    "engine read": _alpha(lambda repo: engine_read()),
    "build context": _alpha(lambda repo: Build(None, BuildShell(), repo).context(["ACME-1", *TEAM])),
    "review context": _alpha(
        lambda repo: Review(None, Git(BASE), repo).context(["ACME-1", "--stage", "plan", *TEAM, "--json"])
    ),
    "decide context": _alpha(lambda repo: Decide(None).context(["lean", "ACME-1", *TEAM, "--json"])),
    "hand context": _alpha(lambda repo: Hand(None, Shell()).context([*TEAM, "--json"])),
    "decide apply on a sign-off": _signed,
    "signoff context": _ready(lambda repo: Signoff(None, BuildShell(), repo).context(["ACME-1", *TEAM, "--json"])),
    "merge context": _ready(lambda repo: Merge(None, Gh(), repo).context(["ACME-1", *TEAM])),
    "after context": _done,
}


@pytest.mark.parametrize("command", COMMANDS)
def test_every_measured_command_stays_under_ten_queries(
    command: str, tmp_path: Path, repo: Path, linear: Serve, capsys: pytest.CaptureFixture[str]
):
    store, run = COMMANDS[command](tmp_path, repo, capsys)
    capsys.readouterr()
    served = linear(store)
    run()
    assert len(queries(served)) < BOUND, Counter(queries(served))
    if command == "decide apply on a sign-off":
        assert capsys.readouterr().out.startswith("done: recorded sign-off")


def test_shared_writes_in_decide_add_only_the_attachment_and_viewer_requests(
    tmp_path: Path, repo: Path, linear: Serve, capsys: pytest.CaptureFixture[str]
):
    store, run = _signed(tmp_path, repo, capsys)
    capsys.readouterr()
    served = linear(store)
    run()
    assert served["app"].names == []
    assert served["person"].names == ["Viewer", "Issue", "AttachmentCreate"]
    [(_, sent)] = [call for call in served["person"].calls if call[0] == "AttachmentCreate"]
    assert sent["input"]["issueId"] == "s1"
    assert sent["input"]["url"].split("?")[1].startswith("deckhand=records&writer=")


# Exempt from the bound: every write clears the memo, so each story's ensure reads follow its own write.
def test_stories_apply_reads_a_fixed_six_plus_three_per_new_story_and_the_writer_once(tmp_path: Path, linear: Serve):
    keys = (("a", []), ("b", ["a"]), ("c", ["b"]), ("d", ["a"]))
    path = tmp_path / "map.json"
    path.write_text(json.dumps([entry(key, depends_on=deps) for key, deps in keys]))
    store = unmapped()
    settings.put(store, "ACME", settings.Settings())
    served = linear(store)
    Stories(None).apply([*TEAM, "--file", str(path)])
    assert queries(served).count("Viewer") == 1
    assert len([name for name in queries(served) if name != "Viewer"]) <= 6 + 3 * len(keys)
    assert "IssueRelations" not in queries(served)
    served = linear(store)
    Stories(None).apply([*TEAM, "--file", str(path)])
    assert queries(served).count("Viewer") == 1
    assert len([name for name in queries(served) if name != "Viewer"]) <= 6 + len(keys)


def test_a_teammates_blockers_cost_no_request_of_their_own(linear: Serve):
    store = alpha(2)
    settings.put(store, "ACME", settings.Settings(features_in_progress=2))
    omega = create_id("ACME:Omega", "feature")
    store.create_project(omega, "ACME", "Omega", "", [FEATURE_LABEL])
    store.set_project_dates(omega, "2026-11-23", "2026-11-30")
    started(store, "2026-11-23T00:00:00Z", omega)
    for n in range(3):
        store.create_issue(f"omega{n}", "ACME", f"Omega {n}", "Outcome.", omega, ["widgets"])
    store.relate("omega0", "omega1")
    store.relate("omega1", "omega2")
    store.set_project_lead(omega, "viewer-2")
    served = linear(store)
    found = engine_read()
    rows = sorted(found.facts["team_stories"], key=lambda row: row["title"])
    assert [row["blocked_by"] for row in rows] == [[], [rows[0]["ref"]], [rows[1]["ref"]]]
    assert "IssueRelations" not in queries(served)
    assert sum(Counter(queries(served)).values()) < BOUND


STEADY = 5


def _history(store: FakeStore, projects: int, parked: int) -> FakeStore:
    home = settings.issue_id("ACME")
    for n in range(parked):
        id = create_id(f"ACME:Parked{n}", "feature")
        store.create_project(id, "ACME", f"Parked {n}", "", [FEATURE_LABEL])
        store.put_record(home, Record("clock", id, "stopped", "person:feature", {"started": ""}))
        if n % 2:
            store.create_issue(f"parked{n}", "ACME", f"Parked {n}", "", id, ["widgets"])
    for n in range(projects - len(store.team_projects("ACME"))):
        id = create_id(f"ACME:Old{n}", "feature")
        store.create_project(id, "ACME", f"Old {n}", "", [FEATURE_LABEL] if n % 5 else [])
        store.set_project_dates(id, "2026-09-01", "2026-09-08")
        store.create_issue(f"old{n}", "ACME", f"Old {n}", "", id, ["widgets"])
        store.set_issue_state(f"old{n}", "Done" if n % 3 else "Canceled")
        if n % 4:
            store.put_record(home, Record("clock", id, "1", "person:feature", {"started": "2026-09-01T00:00:00Z"}))
            store.put_record(home, Record("closed", id, "1", "agent:engine", {"name": f"Old {n}"}))
    return store


def _idle(store: FakeStore) -> FakeStore:
    for story in ("s1", "s2"):
        store.set_issue_state(story, "Done")
    return store


def _closed(store: FakeStore) -> FakeStore:
    data = {"at": "2026-11-30T00:00:00Z", "name": "Alpha", "owner": store.viewer()["id"]}
    store.put_record(settings.issue_id("ACME"), Record("closed", P1, "1", "agent:engine", data))
    return _idle(store)


SHAPES = {"one feature open": lambda store: store, "nothing open": _idle, "nothing open and all closed": _closed}


@pytest.mark.parametrize("shape", SHAPES.values(), ids=SHAPES.keys())
def test_a_steady_read_costs_the_same_on_a_team_of_153_projects(linear: Serve, shape: Callable[[FakeStore], FakeStore]):
    counts = []
    for store in (shape(alpha(2)), shape(_history(alpha(2), 153, parked=6))):
        served = linear(store)
        engine_read()
        counts.append(Counter(name for name in queries(served) if name != "TeamId"))
    assert len(store.team_projects("ACME")) == 153
    assert counts[1] == counts[0], counts
    assert counts[1]["ProjectIssues"] == 1
    assert sum(counts[1].values()) <= STEADY, counts[1]


def test_an_older_feature_with_an_open_chore_is_still_read_on_a_team_of_153_projects(linear: Serve):
    store = _history(alpha(2), 153, parked=6)
    _with_chore(store, "beta0")
    served = linear(store)
    found = engine_read()
    assert [f.project["name"] for f in found.chores] == ["Beta"]
    assert queries(served).count("ProjectIssues") == 1
    assert sum(Counter(queries(served)).values()) < BOUND, Counter(queries(served))
