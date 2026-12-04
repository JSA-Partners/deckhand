from __future__ import annotations

from pathlib import Path

import pytest

from deckhand import budget, config, git, linker, settings
from deckhand.features import FEATURE_LABEL
from deckhand.fleet import Fleet
from deckhand.linear.client import LinearError
from deckhand.linear.client import Unauthorized as Rejected
from deckhand.step import Refusal
from deckhand.store import open as store_open
from deckhand.store.cached import CachedStore
from deckhand.store.fake import FakeStore
from deckhand.store.open import Stores
from deckhand.store.state import LocalState
from tests.conftest import CountingStore, Wire
from tests.origin import commit, publish
from tests.test_clock import budgeted, started
from tests.test_feature_approval import P1
from tests.test_mirror import CONTRACT, named
from tests.test_step_feature import P2
from tests.test_step_hand import building

T = 1_763_546_400.0


def linked(store: CountingStore, at: float, kept: linker.Kept) -> linker.Linked:
    return linker.link("ACME", Fleet, lambda: at, lambda: Stores(app=store, person=store), kept)


def test_a_link_within_ten_minutes_reuses_the_repository_labels() -> None:
    store, kept = CountingStore(FakeStore()), linker.Kept()
    for at in (T, T + 60, T + linker.REFRESH - 1):
        assert linked(store, at, kept).error == ""
    assert store.calls["repository_labels"] == 1
    linked(store, T + linker.REFRESH, kept)
    assert store.calls["repository_labels"] == 2


def test_a_config_that_does_not_load_marks_the_link_not_configured(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store, kept = CountingStore(FakeStore()), linker.Kept()
    monkeypatch.setattr(linker.config, "local", lambda: config.LocalConfig(clones={"widgets": tmp_path}))
    assert linked(store, T, kept).configured

    def broken() -> config.LocalConfig:
        raise Refusal("config.toml: unknown key bogus")

    monkeypatch.setattr(linker.config, "local", broken)
    found = linked(store, T, kept)
    assert not found.configured and "config.toml: unknown key bogus" in found.problems


def test_a_config_with_no_clones_marks_the_link_not_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(linker.config, "local", config.LocalConfig)
    found = linked(CountingStore(FakeStore()), T, linker.Kept())
    assert not found.configured
    assert any(line.startswith("no clone is configured in ") and line.endswith("run setup") for line in found.problems)


def test_links_share_one_memo_of_team_ids_until_it_is_refreshed(monkeypatch: pytest.MonkeyPatch) -> None:
    given: list[dict] = []

    def open_store(
        role: str, teams: dict[str, str] | None = None, person: object = None, places: object = None
    ) -> CachedStore:
        given.append(teams)
        return CachedStore(FakeStore())

    monkeypatch.setattr(store_open, "open_store", open_store)
    kept = linker.Kept()
    for at in (T, T + 60, T + linker.REFRESH):
        linker.link("ACME", Fleet, lambda at=at: at, kept=kept)
    assert given[0] is given[1] is given[2] is given[3]
    assert given[4] is not given[0]


class Links:
    def __init__(self) -> None:
        self.made: list[linker.Linked] = []

    def __call__(self, team: str, fleet_now, clock, stores=None, kept=None) -> linker.Linked:
        self.made.append(linker.Linked(None, None, clock(), ""))
        return self.made[-1]


def gated(monkeypatch: pytest.MonkeyPatch, found: budget.Budget) -> tuple[linker.Linker, Links, list[float]]:
    links, now = Links(), [T]
    monkeypatch.setattr(linker, "link", links)
    monkeypatch.setattr(budget, "current", lambda now: found)
    return linker.Linker("ACME", Fleet, lambda: now[0]), links, now


def test_a_link_with_budget_to_spare_reads_every_time(monkeypatch: pytest.MonkeyPatch) -> None:
    linked_now, links, now = gated(monkeypatch, budget.Budget(limit=100, remaining=90))
    for step in range(3):
        now[0] = T + step
        assert linked_now() is links.made[-1]
    assert len(links.made) == 3


def test_a_limited_budget_keeps_the_last_link_until_it_lifts(monkeypatch: pytest.MonkeyPatch) -> None:
    linked_now, links, now = gated(monkeypatch, budget.Budget(until=T + 600))
    first = linked_now()
    now[0] = T + 60
    assert linked_now() is first and len(links.made) == 1
    now[0] = T + 600
    assert linked_now() is not first and len(links.made) == 2


def test_a_limited_person_key_holds_the_link_until_it_lifts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    links, now = Links(), [T]
    monkeypatch.setattr(linker, "link", links)
    monkeypatch.setattr(budget, "default_path", lambda: tmp_path / "deckhand.db")
    with LocalState(tmp_path / "deckhand.db") as rows:
        budget.keep(rows, "person", {"budget": {"at": T, "until": T + 600}, "costs": {}})
    linked_now = linker.Linker("ACME", Fleet, lambda: now[0])
    first = linked_now()
    now[0] = T + 599
    assert linked_now() is first and len(links.made) == 1
    now[0] = T + 600
    assert linked_now() is not first


def test_a_low_budget_reads_every_five_minutes(monkeypatch: pytest.MonkeyPatch) -> None:
    linked_now, links, now = gated(monkeypatch, budget.Budget(limit=100, remaining=10, reset=T + 3600))
    first = linked_now()
    now[0] = T + budget.LOW_EVERY - 1
    assert linked_now() is first
    now[0] = T + budget.LOW_EVERY
    assert linked_now() is not first and len(links.made) == 2


def test_a_link_keeps_what_the_meters_heard(monkeypatch: pytest.MonkeyPatch) -> None:
    flushed: list[bool] = []
    linked_now, _, _ = gated(monkeypatch, budget.Budget())
    monkeypatch.setattr(store_open, "flush", lambda: flushed.append(True))
    linked_now()
    assert flushed == [True]


def test_a_link_after_a_network_error_reads_again(monkeypatch: pytest.MonkeyPatch, wire: Wire) -> None:
    def link(team, fleet_now, clock, stores=None, kept=None) -> linker.Linked:
        return linker.Linked(None, None, clock(), "" if wire.send() else "network")

    now = [T]
    monkeypatch.setattr(linker, "link", link)
    monkeypatch.setattr(budget, "current", lambda now: budget.Budget(limit=100, remaining=90))
    linked_now = linker.Linker("ACME", Fleet, lambda: now[0])
    assert linked_now().error == "network"
    wire.up, now[0] = True, T + 1
    assert linked_now().error == ""
    assert wire.sent == 2


@pytest.mark.parametrize(
    ("error", "code"),
    [(Rejected("unauthorized: check the key"), "unauthorized"), (LinearError("network", "down"), "unreachable")],
)
def test_a_failed_read_carries_the_code_of_its_error(monkeypatch: pytest.MonkeyPatch, error: Exception, code: str):
    def refuse(*args: object, **kwargs: object) -> None:
        raise error

    monkeypatch.setattr(linker.reading, "read", refuse)
    store = CountingStore(FakeStore())
    assert linked(store, T, linker.Kept()).code == code


def test_a_refused_policy_is_fetched_again_on_the_next_read(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    clone = tmp_path / "widgets"
    publish(clone, {"README.md": "x\n"})
    monkeypatch.setattr(linker.config, "local", lambda: config.LocalConfig(clones={"widgets": clone}))
    calls: list[list[str]] = []

    def runner(argv, cwd=None, stdin=None):
        calls.append(argv)
        return git.run(argv, cwd, stdin)

    def linked_now() -> linker.Linked:
        store = CountingStore(FakeStore())
        return linker.link("ACME", Fleet, lambda: T, lambda: Stores(app=store, person=store), runner=runner)

    found = linked_now()
    assert found.problems == (
        ".claude/deckhand.toml is not on origin's default branch of clone widgets; merge the setup pull request;"
        " its stories do not start",
    )
    assert [argv[:2] for argv in calls].count(["git", "fetch"]) == 1
    commit(clone, {".claude/deckhand.toml": 'repository_label = "widgets"\n'})
    found = linked_now()
    assert found.problems == () and found.policies[clone].repository_label == "widgets"


def document_reads(lead: str) -> list[tuple[str, tuple, tuple]]:
    store = building()
    store.set_project_lead(P1, lead)
    counted = CountingStore(named(store))
    linked(counted, T, linker.Kept())
    return [call for call in counted.log if call[0] == "project_documents"]


def test_a_crew_members_link_makes_no_contract_read() -> None:
    crew, owner = document_reads("viewer-2"), document_reads("viewer-1")
    assert owner == [*crew, ("project_documents", (P1,), ())]


def test_the_link_takes_second_signoff_from_the_team_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    clone = tmp_path / "widgets"
    publish(clone, {".claude/deckhand.toml": 'repository_label = "widgets"\n'})
    monkeypatch.setattr(linker.config, "local", lambda: config.LocalConfig(clones={"widgets": clone}))
    store = FakeStore()
    assert not linked(CountingStore(store), T, linker.Kept()).policies[clone].second_signoff
    settings.put(store, "ACME", settings.Settings(1, True))
    assert linked(CountingStore(store), T, linker.Kept()).policies[clone].second_signoff


def test_the_link_reads_the_contract_of_every_open_feature_it_owns() -> None:
    store = named(building())
    settings.put(store, "ACME", settings.Settings(2, False))
    store.create_project(P2, "ACME", "Beta", "", [FEATURE_LABEL])
    store.set_project_dates(P2, "2026-11-20", "2026-11-27")
    started(store, "2026-11-20T00:00:00Z", P2)
    budgeted(store, P2)
    for project in (P1, P2):
        store.set_project_lead(project, "viewer-1")
    found = linked(CountingStore(store), T, linker.Kept())
    assert found.reading is not None and found.reading.feature is not None
    assert found.reading.feature.project["id"] == P2
    assert found.contracts == {P1: CONTRACT}
