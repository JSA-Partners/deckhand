from __future__ import annotations

from pathlib import Path

import pytest

from deckhand import settings
from deckhand.ops import create_id
from deckhand.policy import Policy
from deckhand.records import Record
from deckhand.step import Refusal
from deckhand.store.fake import FakeStore
from deckhand.store.linear import LinearStore
from deckhand.store.local import LocalRecords
from tests.fake_graphql import FakeGraphQL

SETTINGS = create_id("ACME", "settings")


def test_the_issue_id_is_the_teams_settings_id() -> None:
    assert settings.issue_id("ACME") == SETTINGS


def test_missing_settings_read_as_defaults_with_a_note() -> None:
    held, note = settings.of(FakeStore(), "ACME")
    assert held == settings.Settings(1, False)
    assert note == "the team settings are not written; run setup"


def test_written_settings_read_back_without_a_note() -> None:
    store = FakeStore()
    settings.ensure(store, "ACME")
    settings.put(store, "ACME", settings.Settings(3, True))
    assert settings.of(store, "ACME") == (settings.Settings(3, True), None)


@pytest.mark.parametrize(
    "data",
    [
        {"features_in_progress": 0, "second_signoff": False},
        {"features_in_progress": 10, "second_signoff": False},
        {"features_in_progress": True, "second_signoff": False},
        {"features_in_progress": "2", "second_signoff": False},
        {"features_in_progress": 2, "second_signoff": "yes"},
        {"features_in_progress": 2},
    ],
)
def test_malformed_settings_read_as_defaults_with_a_note(data: dict) -> None:
    store = FakeStore()
    store.create_issue(SETTINGS, "ACME", "deckhand team settings", "", None, [])
    store.put_record(SETTINGS, Record(settings.KIND, "ACME", "v", "person:setup", data))
    held, note = settings.of(store, "ACME")
    assert held == settings.Settings()
    assert note == "the team settings are malformed; run setup"


@pytest.mark.parametrize("limit", [0, 10])
def test_put_refuses_a_limit_outside_one_to_nine(limit: int) -> None:
    store = FakeStore()
    with pytest.raises(Refusal, match="between 1 and 9"):
        settings.put(store, "ACME", settings.Settings(limit, False))
    assert store.writes == []


def test_policy_takes_second_signoff_from_the_settings() -> None:
    base = Policy("widgets", checks=["make test"])
    on = settings.policy(base, settings.Settings(1, True))
    assert on == Policy("widgets", checks=["make test"], second_signoff=True)
    assert settings.policy(on, settings.Settings(1, False)).second_signoff is False


def test_the_settings_read_costs_no_extra_request(tmp_path: Path) -> None:
    fake = FakeStore(viewer="user-a")
    fake.create_project("p1", "ACME", "Feature", "")
    writer = LinearStore(FakeGraphQL(fake), LocalRecords(tmp_path / "writer.db"))
    settings.ensure(writer, "ACME")
    settings.put(writer, "ACME", settings.Settings(2, True))
    client = FakeGraphQL(fake)
    reader = LinearStore(client, LocalRecords(tmp_path / "reader.db"))
    reader.team_projects("ACME")
    before = list(client.names)
    assert settings.of(reader, "ACME") == (settings.Settings(2, True), None)
    assert client.names == before
    assert before.count("TeamProjects") == 1


def test_a_step_that_never_read_the_team_reads_the_settings_once(tmp_path: Path) -> None:
    fake = FakeStore(viewer="user-a")
    fake.create_project("p1", "ACME", "Feature", "")
    writer = LinearStore(FakeGraphQL(fake), LocalRecords(tmp_path / "writer.db"))
    settings.ensure(writer, "ACME")
    settings.put(writer, "ACME", settings.Settings(2, True))
    client = FakeGraphQL(fake)
    reader = LinearStore(client, LocalRecords(tmp_path / "reader.db"))
    assert settings.read(reader, "ACME") == (settings.Settings(2, True), None)
    assert settings.read(reader, "ACME") == (settings.Settings(2, True), None)
    assert client.names.count("FeatureProjects") == 1
