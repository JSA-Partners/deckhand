from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from deckhand import features, ops
from deckhand.linear.client import DuplicateUrl, LinearError
from deckhand.records import Record, iso
from deckhand.retry import RETRY_AFTER
from deckhand.store import require_flat, shared
from deckhand.store.cache import SharedCache
from deckhand.store.fake import ISSUE_URL, FakeStore
from deckhand.store.linear import LinearStore
from deckhand.store.local import LocalRecords
from deckhand.store.shared import Shared
from tests.fake_graphql import FakeGraphQL

PROJECT = "p1"
STORY = "s1"
URL = f"{ISSUE_URL}ACME-1"
A, B = "user-a", "user-b"


def item(subject: str = "s1:q1", answer: str = "Yes", kind: str = "decision-item") -> Record:
    return Record(kind, subject, f"v-{answer}", "person:sess", {"answer": answer})


def row(version: int, by: str = A, at: str = "2026-12-01T10:00:00.000Z", subject: str = "s1:q1") -> Shared:
    return Shared(
        "att-1", STORY, Record("decision-item", subject, "c1", "person:sess", {"n": version}, at), version, by
    )


def attachment(metadata: dict[str, Any], creator: str = A, id: str = "att-1") -> dict[str, Any]:
    return {
        "id": id,
        "url": f"{URL}?x",
        "creator": creator,
        "created_at": "2026-12-01T10:00:00.000Z",
        "metadata": metadata,
    }


def team(viewer: str = A) -> FakeStore:
    store = FakeStore(viewer=viewer)
    store.create_project(PROJECT, "ACME", "Alpha", "", [])
    store.create_issue(STORY, "ACME", "One", "Outcome.", PROJECT, [])
    return store


class Tick:
    ms = 1_800_000_000_000

    def __call__(self) -> str:
        Tick.ms += 1
        return iso(Tick.ms)

    def later(self, seconds: float) -> None:
        Tick.ms += int(seconds * 1000)


class Flaky(FakeGraphQL):
    def __init__(self, store: FakeStore) -> None:
        super().__init__(store)
        self.fail: list[Exception | None] = []
        self.lost: list[bool] = []
        self.frozen: list[dict[str, Any]] | None = None
        self.undeletable: list[Exception] = []
        self.blind: list[Exception] = []
        self.stranger: str | None = None
        self.refuses: set[str] = set()
        self.clock = Tick()

    def _Viewer(self, variables: dict[str, Any]) -> dict[str, Any]:
        if self.blind:
            raise self.blind.pop(0)
        return super()._Viewer(variables)

    def _AttachmentDelete(self, variables: dict[str, Any]) -> dict[str, Any]:
        if self.undeletable:
            raise self.undeletable.pop(0)
        return super()._AttachmentDelete(variables)

    def _AttachmentCreate(self, variables: dict[str, Any]) -> dict[str, Any]:
        problem = self.fail.pop(0) if self.fail else None
        if problem is not None:
            raise problem
        if variables["input"]["issueId"] in self.refuses:
            raise LinearError("INVALID_INPUT", "Issue is archived")
        made = super()._AttachmentCreate(variables)
        if self.lost and self.lost.pop(0):
            raise LinearError("network", "Linear is unreachable")
        if self.stranger is not None:
            made["attachmentCreate"]["attachment"]["creator"] = {"id": self.stranger}
        return made

    def _attachments(self, id: str) -> dict[str, Any]:
        found = super()._attachments(id)
        return found if self.frozen is None else {"nodes": self.frozen, "pageInfo": found["pageInfo"]}


def opened(tmp_path: Path, fake: FakeStore, name: str = "a", clock: Tick | None = None) -> tuple[LinearStore, Flaky]:
    client = Flaky(fake)
    client.clock = clock or Tick()
    return LinearStore(client, LocalRecords(tmp_path / f"{name}.db"), clock=client.clock), client


def creates(client: FakeGraphQL) -> list[dict[str, Any]]:
    return [v["input"] for name, v in client.calls if name == "AttachmentCreate"]


def deleted(client: FakeGraphQL) -> list[str]:
    return [v["id"] for name, v in client.calls if name == "AttachmentDelete"]


def entries_of(fake: FakeStore, issue: str) -> list[list[tuple[str, str]]]:
    return [
        [(e["kind"], e["subject"]) for e in json.loads(a["metadata"]["records"])] for a in fake.attachments_of(issue)
    ]


def entries(fake: FakeStore) -> list[list[tuple[str, str]]]:
    return entries_of(fake, STORY)


def test_snapshot_metadata_is_flat_and_round_trips() -> None:
    rows = [row(1), row(3, subject="s1:q2")]
    metadata = shared.snapshot(rows, A, "2026-12-01T10:00:01.000Z", "t1")
    require_flat(metadata)
    assert set(metadata) == {"schema", "writer", "at", "token", "records"}
    assert (metadata["schema"], metadata["writer"], metadata["token"]) == (1, A, "t1")
    found = shared.decoded(STORY, attachment(metadata))
    assert found == rows
    assert [s.record.at for s in found] == [r.record.at for r in rows]


def test_a_version_at_or_above_two_to_the_53_is_refused() -> None:
    with pytest.raises(ValueError):
        shared.snapshot([row(2**53)], A, "2026-12-01T10:00:01.000Z", "t1")
    metadata = shared.snapshot([row(1)], A, "2026-12-01T10:00:01.000Z", "t1")
    held = json.loads(str(metadata["records"]))
    metadata["records"] = json.dumps([held[0] | {"version": 2**53}, held[0] | {"subject": "s1:q2"}])
    assert [s.record.subject for s in shared.decoded(STORY, attachment(metadata))] == ["s1:q2"]


def test_a_snapshot_whose_writer_is_not_its_creator_is_ignored() -> None:
    metadata = shared.snapshot([row(1)], A, "2026-12-01T10:00:01.000Z", "t1")
    assert shared.decoded(STORY, attachment(metadata, creator=B)) == []
    assert shared.decoded(STORY, attachment(metadata | {"schema": 2})) == []
    assert shared.decoded(STORY, attachment(metadata | {"records": "{}"})) == []


def test_an_entry_whose_by_is_not_the_writer_is_skipped() -> None:
    metadata = shared.snapshot([row(1)], A, "2026-12-01T10:00:01.000Z", "t1")
    [kept] = json.loads(str(metadata["records"]))
    others = [kept | {"by": B}, kept | {"kind": "hand-start"}, kept | {"data": [1]}, kept]
    found = shared.decoded(STORY, attachment(metadata | {"records": json.dumps(others)}))
    assert [(s.by, s.record.kind) for s in found] == [(A, "decision-item")]


def test_the_highest_version_wins_then_at_then_writer() -> None:
    early, late = "2026-12-01T10:00:00.000Z", "2026-12-01T10:00:05.000Z"
    assert shared.winners([row(2, A, early), row(1, B, late)])["decision-item", "s1:q1"].version == 2
    assert shared.winners([row(2, A, early), row(2, B, late)])["decision-item", "s1:q1"].by == B
    assert shared.winners([row(2, B, early), row(2, A, early)])["decision-item", "s1:q1"].by == B


def test_the_kinds_split_into_shared_and_machine() -> None:
    assert shared.is_shared("decision-item") and shared.is_shared("feature-approval")
    assert shared.is_shared("team-settings") and shared.is_shared("claim")
    assert not shared.is_shared("hand-start") and not shared.is_shared("worktree")
    assert shared.SHARED_KINDS == shared.STORY_KINDS | shared.FEATURE_KINDS | shared.TEAM_KINDS


def test_a_model_record_is_shared() -> None:
    assert shared.is_shared("model")


def test_two_writers_of_the_same_version_both_land(tmp_path: Path) -> None:
    fake = team(A)
    first, first_client = opened(tmp_path, fake, "a")
    second, second_client = opened(tmp_path, fake.operator(B, "Bea"), "b")
    first.put_record(STORY, item(answer="Yes"))
    second.project_issues(PROJECT)
    first.put_record(STORY, item(answer="No"))
    second.put_record(STORY, item(answer="Maybe"))
    versions = [json.loads(str(c["metadata"]["records"]))[0]["version"] for c in creates(second_client)]
    assert versions == [2]
    assert sorted(a["creator"] for a in fake.attachments_of(STORY)) == [A, B]
    assert not set(deleted(second_client)) and len(deleted(first_client)) == 1
    first.project_issues(PROJECT)
    second.project_issues(PROJECT)
    assert first.records(STORY) == second.records(STORY) == [item(answer="Maybe")]


def test_one_snapshot_per_writer_per_issue(tmp_path: Path) -> None:
    fake = team()
    store, _ = opened(tmp_path, fake)
    for subject in ("s1:q1", "s1:q2", "s1:q3"):
        store.put_record(STORY, item(subject))
    [held] = fake.attachments_of(STORY)
    assert held["creator"] == A
    assert entries(fake) == [[("decision-item", "s1:q1"), ("decision-item", "s1:q2"), ("decision-item", "s1:q3")]]


def test_the_previous_snapshot_is_deleted_only_after_the_new_one_is_created(tmp_path: Path) -> None:
    fake = team()
    store, client = opened(tmp_path, fake)
    store.put_record(STORY, item("s1:q1"))
    [old] = fake.attachments_of(STORY)
    assert client.names == ["Issue", "Viewer", "AttachmentCreate"]
    client.calls.clear()
    store.put_record(STORY, item("s1:q2"))
    assert client.names == ["AttachmentCreate", "AttachmentDelete"]
    assert deleted(client) == [old["id"]]
    client.calls.clear()
    client.fail = [LinearError("network", "Linear is unreachable")]
    store.put_record(STORY, item("s1:q3"))
    assert client.names == ["AttachmentCreate"]
    assert entries(fake) == [[("decision-item", "s1:q1"), ("decision-item", "s1:q2")]]


def test_two_own_snapshots_are_merged_and_folded_on_the_next_write(tmp_path: Path) -> None:
    fake = team()
    at = "2026-12-01T10:00:00.000Z"
    for n, token in ((1, "t1"), (2, "t2")):
        own = Shared("", STORY, item(f"s1:q{n}"), 1, A)
        fake.attach(STORY, shared.url(URL, A, token), "deckhand records (A)", "", shared.snapshot([own], A, at, token))
    store, client = opened(tmp_path, fake)
    store.project_issues(PROJECT)
    assert store.records(STORY) == [item("s1:q1"), item("s1:q2")]
    store.put_record(STORY, item("s1:q3"))
    assert len(deleted(client)) == 2
    assert entries(fake) == [[("decision-item", "s1:q1"), ("decision-item", "s1:q2"), ("decision-item", "s1:q3")]]


def test_each_write_has_its_own_token_in_the_url(tmp_path: Path) -> None:
    store, client = opened(tmp_path, team())
    store.put_record(STORY, item("s1:q1"))
    store.put_record(STORY, item("s1:q2"))
    first, second = (c["url"] for c in creates(client))
    assert first != second
    for url in (first, second):
        head, _, token = url.rpartition("&token=")
        assert head == f"{URL}?deckhand=records&writer={A}" and len(token) == 32
    assert [c["title"] for c in creates(client)] == ["deckhand records (user-a)"] * 2


def test_a_write_caches_from_the_response_before_any_read(tmp_path: Path) -> None:
    store, client = opened(tmp_path, team())
    store.put_record(STORY, item())
    assert store.records(STORY) == [item()]
    assert client.names[-1] == "AttachmentCreate"
    assert store.recorded("decision-item") == [STORY]


def test_a_lagging_read_never_drops_an_own_write(tmp_path: Path) -> None:
    fake = team()
    store, client = opened(tmp_path, fake)
    store.put_record(STORY, item("s1:q1"))
    client.frozen = client._attachments(STORY)["nodes"]
    store.put_record(STORY, item("s1:q2"))
    store.project_issues(PROJECT)
    assert store.records(STORY) == [item("s1:q1"), item("s1:q2")]
    client.frozen = []
    store.issues([STORY])
    assert store.records(STORY) == [item("s1:q1"), item("s1:q2")]


def test_a_failed_write_stays_in_the_outbox_and_retries_with_its_token(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = team()
    store, client = opened(tmp_path, fake)
    client.fail = [LinearError("network", "Linear is unreachable")]
    store.put_record(STORY, item())
    assert (
        capsys.readouterr().err == "Linear did not take the decision-item record for ACME-1 yet; the engine sends it\n"
    )
    assert store.records(STORY) == [] and fake.attachments_of(STORY) == []
    assert store.flush(lambda _: None) == []
    first, retry = (c["url"] for c in creates(client))
    assert retry == first
    assert store.records(STORY) == [item()]
    assert store.flush(lambda _: None) == [] and len(creates(client)) == 2


def test_duplicate_url_on_a_retry_counts_as_landed(tmp_path: Path) -> None:
    fake = team()
    store, client = opened(tmp_path, fake)
    client.lost = [True]
    store.put_record(STORY, item())
    client.fail = [DuplicateUrl("INPUT_ERROR", "duplicate url")]
    assert store.flush(lambda _: None) == []
    assert store.flush(lambda _: None) == [] and len(creates(client)) == 2
    assert deleted(client) == []
    store.project_issues(PROJECT)
    assert store.records(STORY) == [item()]


def test_a_writer_never_deletes_another_writers_snapshot(tmp_path: Path) -> None:
    fake = team(A)
    first, first_client = opened(tmp_path, fake, "a")
    second, _ = opened(tmp_path, fake.operator(B, "Bea"), "b")
    second.put_record(STORY, item("s1:q9"))
    own = Shared("", STORY, item("s1:q8"), 1, A)
    metadata = shared.snapshot([own], A, "2026-12-01T10:00:00.000Z", "forged")
    fake.operator(B, "Bea").attach(STORY, shared.url(URL, A, "forged"), "forged", "", metadata)
    theirs = {a["id"] for a in fake.attachments_of(STORY)}
    first.project_issues(PROJECT)
    first.put_record(STORY, item("s1:q1"))
    first.put_record(STORY, item("s1:q2"))
    assert not theirs & set(deleted(first_client))
    assert theirs <= {a["id"] for a in fake.attachments_of(STORY)}
    assert [r.subject for r in first.records(STORY)] == ["s1:q1", "s1:q2", "s1:q9"]


def test_machine_kinds_never_reach_linear(tmp_path: Path) -> None:
    store, client = opened(tmp_path, team())
    start = Record("hand-start", STORY, "", "agent:hand", {})
    store.put_record(STORY, start)
    assert client.calls == []
    assert store.records(STORY) == [start]


def test_ensure_record_writes_once_when_the_winner_is_equal(tmp_path: Path) -> None:
    store, client = opened(tmp_path, team())
    ops.ensure_record(store, STORY, item())
    ops.ensure_record(store, STORY, item())
    assert len(creates(client)) == 1


def down() -> LinearError:
    return LinearError("network", "Linear is unreachable")


def test_an_unheard_snapshot_is_replaced_by_the_next_write(tmp_path: Path) -> None:
    fake = team()
    store, client = opened(tmp_path, fake)
    client.lost = [True]
    store.put_record(STORY, item("s1:q1"))
    store.put_record(STORY, item("s1:q2"))
    store.project_issues(PROJECT)
    store.put_record(STORY, item("s1:q3"))
    assert entries(fake) == [[("decision-item", "s1:q1"), ("decision-item", "s1:q2"), ("decision-item", "s1:q3")]]


def test_a_repeated_write_while_linear_is_down_queues_once(tmp_path: Path) -> None:
    store, client = opened(tmp_path, team())
    client.fail = [down(), down()]
    ops.ensure_record(store, STORY, item())
    ops.ensure_record(store, STORY, item())
    assert store.flush(lambda _: None) == []
    [sent] = creates(client)[-1:]
    assert [e["version"] for e in json.loads(sent["metadata"]["records"])] == [1]


def test_a_failed_delete_stays_queued_and_the_next_flush_retries_it(tmp_path: Path) -> None:
    fake = team()
    store, client = opened(tmp_path, fake)
    store.put_record(STORY, item("s1:q1"))
    [old] = fake.attachments_of(STORY)
    client.undeletable = [down(), down()]
    store.put_record(STORY, item("s1:q2"))
    problem = "network: Linear is unreachable"
    assert store.flush(lambda _: None) == [f"Linear did not delete a replaced records snapshot yet: {problem}"]
    assert len(fake.attachments_of(STORY)) == 2
    client.clock.later(RETRY_AFTER)
    assert store.flush(lambda _: None) == []
    assert entries(fake) == [[("decision-item", "s1:q1"), ("decision-item", "s1:q2")]]


def test_a_failed_viewer_read_keeps_the_row_and_returns(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fake = team()
    store, client = opened(tmp_path, fake)
    client.blind = [down()]
    store.put_record(STORY, item())
    line = "Linear did not take the decision-item record for ACME-1 yet; the engine sends it\n"
    assert capsys.readouterr().err == line
    assert creates(client) == []
    assert store.flush(lambda _: None) == [] and store.records(STORY) == [item()]


def test_a_snapshot_created_under_another_user_is_a_failed_send(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = team()
    store, client = opened(tmp_path, fake)
    store.put_record(STORY, item("s1:q1"))
    [old] = fake.attachments_of(STORY)
    client.stranger = "user-z"
    store.put_record(STORY, item("s1:q2"))
    line = "Linear did not take the decision-item record for ACME-1 yet; the engine sends it\n"
    assert capsys.readouterr().err == line
    assert deleted(client) == [] and old in fake.attachments_of(STORY)
    assert store.records(STORY) == [item("s1:q1")]
    client.stranger = None
    assert store.flush(lambda _: None) == []
    assert deleted(client) == [old["id"]]
    assert store.records(STORY) == [item("s1:q1"), item("s1:q2")]


def test_a_lagging_read_keeps_a_snapshot_from_this_machine_that_another_did_not_fold(tmp_path: Path) -> None:
    fake = team()
    here, client = opened(tmp_path, fake, "here")
    there, _ = opened(tmp_path, fake, "there")
    here.put_record(STORY, item("s1:q1"))
    mine = client._attachments(STORY)["nodes"]
    there.put_record(STORY, item("s1:q2"))
    client.frozen = [n for n in client._attachments(STORY)["nodes"] if n not in mine]
    here.project_issues(PROJECT)
    assert here.records(STORY) == [item("s1:q1"), item("s1:q2")]
    client.frozen = None
    there.project_issues(PROJECT)
    there.put_record(STORY, item("s1:q3"))
    here.project_issues(PROJECT)
    assert here.records(STORY) == [item("s1:q1"), item("s1:q2"), item("s1:q3")]
    assert len(fake.attachments_of(STORY)) == 1


WRITTEN = "2026-11-01T10:00:00.000Z"


def approval(version: str = "fv1") -> Record:
    return Record(features.APPROVAL, PROJECT, version, "person:sess", {"by": A})


def legacy(path: Path, issue: str, record: Record, written: str = WRITTEN) -> None:
    db = sqlite3.connect(path)
    with db:
        db.execute(
            "INSERT INTO records (issue, kind, subject, body, written) VALUES (?, ?, ?, ?, ?)",
            (issue, record.kind, record.subject, record.to_json(), written),
        )
    db.close()


def marks(path: Path) -> list[tuple[str, str, bool]]:
    db = sqlite3.connect(path)
    found = db.execute("SELECT issue, kind, outbox IS NOT NULL FROM records ORDER BY issue, kind").fetchall()
    db.close()
    return found


def two_stories() -> FakeStore:
    fake = team()
    fake.create_issue("s2", "ACME", "Two", "Outcome.", PROJECT, [])
    fake.set_project_dates(PROJECT, "2026-11-01", None)
    return fake


def test_legacy_rows_are_queued_once_through_the_person_role(tmp_path: Path) -> None:
    fake = team()
    person, client = opened(tmp_path, fake)
    app = LinearStore(client, LocalRecords(tmp_path / "a.db"), role="app", person=lambda: person)
    legacy(tmp_path / "a.db", STORY, item())
    cache = SharedCache(tmp_path / "a.db")
    assert cache.legacy() == [(STORY, item())] and app.waiting() == 1
    assert cache.migrate() == 1 and cache.migrate() == 0
    assert cache.legacy() == [] and app.waiting() == 1
    assert app.flush(lambda _: None) == [] and app.flush(lambda _: None) == []
    assert entries(fake) == [[("decision-item", "s1:q1")]] and len(creates(client)) == 1
    assert app.waiting() == 0 and marks(tmp_path / "a.db") == []
    assert app.records(STORY) == [item()] and app.records(STORY)[0].at == WRITTEN


def test_legacy_approval_on_every_story_becomes_one_record(tmp_path: Path) -> None:
    fake = two_stories()
    store, client = opened(tmp_path, fake)
    legacy(tmp_path / "a.db", "s2", approval("fv2"), "2026-11-02T10:00:00.000Z")
    legacy(tmp_path / "a.db", STORY, approval("fv1"))
    assert store.waiting() == 2
    assert store.flush(lambda _: None) == []
    [sent] = creates(client)
    assert sent["issueId"] == STORY
    assert [(e["kind"], e["subject"], e["content"]) for e in json.loads(sent["metadata"]["records"])] == [
        (features.APPROVAL, PROJECT, "fv2")
    ]
    assert fake.attachments_of("s2") == [] and marks(tmp_path / "a.db") == []
    assert store.records(STORY) == [approval("fv2")] and store.records("s2") == []
    assert store.waiting() == 0


def test_legacy_rows_of_one_issue_become_one_snapshot(tmp_path: Path) -> None:
    fake = team()
    store, client = opened(tmp_path, fake)
    lean = Record("lean", STORY, "l1", "person:sess", {"lean": "small"})
    for record in (item("s1:q1"), item("s1:q2"), lean):
        legacy(tmp_path / "a.db", STORY, record)
    assert store.flush(lambda _: None) == []
    assert len(creates(client)) == 1
    assert entries(fake) == [[("decision-item", "s1:q1"), ("decision-item", "s1:q2"), ("lean", STORY)]]
    assert store.records(STORY) == [item("s1:q1"), item("s1:q2"), lean]


def test_a_legacy_row_a_newer_shared_write_covers_is_dropped_not_sent(tmp_path: Path) -> None:
    fake = team()
    store, client = opened(tmp_path, fake)
    store.put_record(STORY, item(answer="No"))
    legacy(tmp_path / "a.db", STORY, item(answer="Yes"))
    assert store.records(STORY) == [item(answer="No")]
    assert store.flush(lambda _: None) == []
    assert len(creates(client)) == 1 and store.waiting() == 0 and marks(tmp_path / "a.db") == []
    assert store.records(STORY) == [item(answer="No")]


def test_a_legacy_row_newer_than_the_cached_winner_is_sent(tmp_path: Path) -> None:
    fake = team()
    store, client = opened(tmp_path, fake)
    store.put_record(STORY, item(answer="No"))
    legacy(tmp_path / "a.db", STORY, item(answer="Yes"), "2999-01-01T00:00:00.000Z")
    assert store.flush(lambda _: None) == []
    assert len(creates(client)) == 2 and store.waiting() == 0 and marks(tmp_path / "a.db") == []
    assert store.records(STORY) == [item(answer="Yes")]


def phase(store: LinearStore) -> features.Phase:
    project = store.project(PROJECT)
    assert project is not None
    return features.phase(features.load(store, project))


def test_legacy_approval_keeps_the_feature_building_until_and_after_it_lands(tmp_path: Path) -> None:
    fake = two_stories()
    store, client = opened(tmp_path, fake)
    for story in (STORY, "s2"):
        legacy(tmp_path / "a.db", story, approval())
    assert phase(store) is features.Phase.BUILDING
    client.fail = [down()]
    assert store.flush(lambda _: None) == [
        "Linear did not take the records for ACME-1 yet: network: Linear is unreachable"
    ]
    assert phase(store) is features.Phase.BUILDING
    client.clock.later(RETRY_AFTER)
    assert store.flush(lambda _: None) == []
    assert fake.attachments_of(STORY) != [] and marks(tmp_path / "a.db") == []
    assert phase(store) is features.Phase.BUILDING


@pytest.mark.parametrize("duplicate", [False, True])
def test_a_crash_after_the_write_resends_the_same_token(tmp_path: Path, duplicate: bool) -> None:
    fake = two_stories()
    store, client = opened(tmp_path, fake)
    for story in (STORY, "s2"):
        legacy(tmp_path / "a.db", story, approval())
    client.lost = [True]
    assert store.flush(lambda _: None) == [
        "Linear did not take the records for ACME-1 yet: network: Linear is unreachable"
    ]
    assert marks(tmp_path / "a.db") == [(STORY, features.APPROVAL, True), ("s2", features.APPROVAL, True)]
    assert store.waiting() == 1 and SharedCache(tmp_path / "a.db").legacy() == []
    if duplicate:
        client.fail = [DuplicateUrl("INPUT_ERROR", "duplicate url")]
    client.clock.later(RETRY_AFTER)
    assert store.flush(lambda _: None) == []
    first, resend = (c["url"] for c in creates(client))
    assert resend == first
    assert marks(tmp_path / "a.db") == (
        [(STORY, features.APPROVAL, True), ("s2", features.APPROVAL, True)] if duplicate else []
    )
    assert store.records(STORY) == [approval()] and store.records("s2") == ([approval()] if duplicate else [])
    assert phase(store) is features.Phase.BUILDING
    store.project_issues(PROJECT)
    assert marks(tmp_path / "a.db") == [] and store.waiting() == 0
    assert store.records(STORY) == [approval()]
    assert phase(store) is features.Phase.BUILDING


def test_a_legacy_row_of_a_deleted_issue_is_dropped_with_a_line(tmp_path: Path) -> None:
    fake = team()
    store, client = opened(tmp_path, fake)
    legacy(tmp_path / "a.db", "s0", item("s0:q1"))
    legacy(tmp_path / "a.db", "s0", approval("fv2"), "2026-11-02T10:00:00.000Z")
    legacy(tmp_path / "a.db", STORY, approval("fv1"))
    line = "the decision-item records of an issue Linear no longer has are dropped"
    assert store.flush(lambda _: None) == [line]
    assert creates(client) == [] and marks(tmp_path / "a.db") == [(STORY, features.APPROVAL, True)]
    assert store.waiting() == 1
    assert store.flush(lambda _: None) == []
    [sent] = creates(client)
    assert sent["issueId"] == STORY
    assert [e["content"] for e in json.loads(sent["metadata"]["records"])] == ["fv2"]
    assert store.records(STORY) == [approval("fv2")] and store.waiting() == 0


def test_an_issue_that_refuses_the_write_keeps_its_row_and_shows_the_error(tmp_path: Path) -> None:
    fake = team()
    store, client = opened(tmp_path, fake)
    legacy(tmp_path / "a.db", STORY, item())
    client.fail = [LinearError("INVALID_INPUT", "Issue is archived")]
    assert store.flush(lambda _: None) == [
        "Linear did not take the records for ACME-1 yet: INVALID_INPUT: Issue is archived"
    ]
    assert store.waiting() == 1 and store.records(STORY) == [item()]


ALL_THREE = [[("decision-item", "s1:q1"), ("decision-item", "s1:q2"), ("decision-item", "s1:q3")]]


@pytest.mark.parametrize("fresh", [False, True])
def test_a_read_between_a_lost_write_and_its_retry_leaves_one_own_snapshot(tmp_path: Path, fresh: bool) -> None:
    fake = team()
    store, client = opened(tmp_path, fake)
    store.put_record(STORY, item("s1:q1"))
    client.lost = [True]
    store.put_record(STORY, item("s1:q2"))
    reader = opened(tmp_path, fake)[0] if fresh else store
    reader.project_issues(PROJECT)
    assert store.flush(lambda _: None) == []
    store.put_record(STORY, item("s1:q3"))
    assert store.flush(lambda _: None) == []
    assert entries(fake) == ALL_THREE


def test_a_duplicate_retry_then_a_read_leaves_one_own_snapshot(tmp_path: Path) -> None:
    fake = team()
    store, client = opened(tmp_path, fake)
    store.put_record(STORY, item("s1:q1"))
    client.lost = [True]
    store.put_record(STORY, item("s1:q2"))
    client.fail = [DuplicateUrl("INPUT_ERROR", "duplicate url")]
    assert store.flush(lambda _: None) == []
    store.project_issues(PROJECT)
    store.put_record(STORY, item("s1:q3"))
    assert store.flush(lambda _: None) == []
    assert entries(fake) == ALL_THREE


def test_an_own_snapshot_with_no_records_is_deleted(tmp_path: Path) -> None:
    fake = team()
    store, _ = opened(tmp_path, fake)
    store.put_record(STORY, item("s1:q1"))
    empty = {"schema": 1, "writer": A, "at": "2026-12-01T10:00:00.000Z", "token": "t0", "records": "[]"}
    fake.attach(STORY, shared.url(URL, A, "t0"), "deckhand records (A)", "", empty)
    store.project_issues(PROJECT)
    store.put_record(STORY, item("s1:q2"))
    assert store.flush(lambda _: None) == []
    assert entries(fake) == [[("decision-item", "s1:q1"), ("decision-item", "s1:q2")]]


def test_a_failed_delete_counts_as_waiting_until_it_is_retried(tmp_path: Path) -> None:
    fake = team()
    store, client = opened(tmp_path, fake)
    store.put_record(STORY, item("s1:q1"))
    client.undeletable = [down()]
    store.put_record(STORY, item("s1:q2"))
    assert store.waiting() == 1
    assert store.flush(lambda _: None) == [] and store.waiting() == 0
    assert len(fake.attachments_of(STORY)) == 1


def test_a_duplicate_send_never_deletes_a_record_it_did_not_carry(tmp_path: Path) -> None:
    fake = team()
    here, client = opened(tmp_path, fake, "here")
    there, _ = opened(tmp_path, fake, "there")
    here.put_record(STORY, item("s1:q1"))
    there.project_issues(PROJECT)
    there.put_record(STORY, item("s1:q2"))
    client.lost = [True]
    here.put_record(STORY, item("s1:q3"))
    here.project_issues(PROJECT)
    client.fail = [DuplicateUrl("INPUT_ERROR", "duplicate url")]
    assert here.flush(lambda _: None) == [] and deleted(client) == []
    assert sorted({subject for snapshot in entries(fake) for _, subject in snapshot}) == ["s1:q1", "s1:q2", "s1:q3"]


def test_a_write_after_a_duplicate_send_outranks_what_the_duplicate_carried(tmp_path: Path) -> None:
    fake = team()
    store, client = opened(tmp_path, fake)
    store.put_record(STORY, item("s1:q1", "Yes"))
    store.put_record(STORY, item("s1:q1", "No"))
    client.lost = [True]
    store.put_record(STORY, item("s1:q2"))
    client.fail = [DuplicateUrl("INPUT_ERROR", "duplicate url")]
    assert store.flush(lambda _: None) == []
    store.put_record(STORY, item("s1:q1", "Maybe"))
    reader = opened(tmp_path, fake, "reader")[0]
    reader.project_issues(PROJECT)
    assert [r.data for r in reader.records(STORY) if r.subject == "s1:q1"] == [{"answer": "Maybe"}]


def test_a_snapshot_of_another_writer_is_never_doomed_by_a_token_in_the_outbox(tmp_path: Path) -> None:
    cache = SharedCache(tmp_path / "a.db")
    cache.know(A)
    cache.queue(STORY, item("s1:q2"), 1)
    *_, token = cache.build(STORY, A)
    old = attachment(shared.snapshot([row(1, by="user-z")], "user-z", "2026-12-01T10:00:00.000Z", "t0"), "user-z")
    sent = shared.snapshot([row(1, by="user-z")], "user-z", "2026-12-01T10:00:01.000Z", token)
    cache.absorb(STORY, [old, attachment(sent, "user-z", "att-2")])
    assert cache.doomed(A) == [] and cache.doomed("user-z") == []


def two_own(fake: FakeStore) -> None:
    for n, subjects in enumerate([["s1:q1"], ["s1:q1", "s1:q2"]]):
        rows = [Shared("", STORY, item(subject), 1, A) for subject in subjects]
        metadata = shared.snapshot(rows, A, f"2026-12-01T10:00:0{n}.000Z", f"t{n}")
        fake.attach(STORY, shared.url(URL, A, f"t{n}"), "deckhand records (A)", "", metadata)


def test_a_read_under_another_person_dooms_nothing_the_saved_viewer_wrote(tmp_path: Path) -> None:
    fake = team()
    two_own(fake)
    before = fake.attachments_of(STORY)
    store, client = opened(tmp_path, fake.operator(B, "Bea"), "a")
    with sqlite3.connect(tmp_path / "a.db") as db:
        db.execute(
            "INSERT INTO engine (key, body, written) VALUES (?, ?, ?)", ("shared-viewer", json.dumps({"id": A}), "")
        )
    store.project_issues(PROJECT)
    assert store.flush(lambda _: None) == []
    assert deleted(client) == [] and fake.attachments_of(STORY) == before


def test_a_covered_own_snapshot_read_before_the_viewer_is_known_goes_with_the_next_write(tmp_path: Path) -> None:
    fake = team()
    two_own(fake)
    store, _ = opened(tmp_path, fake)
    store.project_issues(PROJECT)
    store.put_record(STORY, item("s1:q3"))
    assert store.flush(lambda _: None) == []
    assert entries(fake) == ALL_THREE


def versions(fake: FakeStore) -> list[tuple[int, str]]:
    held = [json.loads(a["metadata"]["records"]) for a in fake.attachments_of(STORY)]
    return [(e["version"], e["data"]["answer"]) for found in held for e in found if e["subject"] == "s1:q1"]


def answer(store: LinearStore, subject: str = "s1:q1") -> list[dict[str, Any]]:
    store.project_issues(PROJECT)
    return [r.data for r in store.records(STORY) if r.subject == subject]


def test_a_write_after_a_duplicate_send_never_ties_what_the_duplicate_carried(tmp_path: Path) -> None:
    fake = team()
    store, client = opened(tmp_path, fake)
    store.put_record(STORY, item("s1:q1", "Yes"))
    client.lost = [True]
    store.put_record(STORY, item("s1:q1", "No"))
    client.fail = [DuplicateUrl("INPUT_ERROR", "duplicate url")]
    assert store.flush(lambda _: None) == []
    store.put_record(STORY, item("s1:q1", "Maybe"))
    assert sorted(versions(fake)) == [(2, "No"), (3, "Maybe")]
    assert answer(opened(tmp_path, fake, "reader")[0]) == [{"answer": "Maybe"}]


def test_a_write_after_a_duplicate_send_never_falls_below_what_it_carried(tmp_path: Path) -> None:
    fake = team()
    opened(tmp_path, fake)[0].put_record(STORY, item("s1:q1", "Yes"))
    store, client = opened(tmp_path, fake)
    client.blind = [down(), down()]
    store.put_record(STORY, item("s1:q1", "No"))
    store.put_record(STORY, item("s1:q1", "Maybe"))
    client.lost = [True]
    store.flush(lambda _: None)
    client.fail = [DuplicateUrl("INPUT_ERROR", "duplicate url")]
    client.clock.later(RETRY_AFTER)
    assert store.flush(lambda _: None) == []
    store.put_record(STORY, item("s1:q1", "Later"))
    assert answer(opened(tmp_path, fake, "reader")[0]) == [{"answer": "Later"}]


def test_an_engine_that_reads_its_viewer_deletes_a_covered_own_snapshot_after_a_restart(tmp_path: Path) -> None:
    fake = team()
    two_own(fake)
    engine, client = opened(tmp_path, fake)
    engine.viewer()
    engine.project_issues(PROJECT)
    assert engine.waiting() == 1
    assert engine.flush(lambda _: None) == []
    assert entries(fake) == [[("decision-item", "s1:q1"), ("decision-item", "s1:q2")]]


def test_a_queued_delete_is_sent_only_by_the_writer_who_queued_it(tmp_path: Path) -> None:
    fake = team()
    store, client = opened(tmp_path, fake)
    store.put_record(STORY, item("s1:q1"))
    [old] = fake.attachments_of(STORY)
    client.undeletable = [down()]
    store.put_record(STORY, item("s1:q2"))
    other, other_client = opened(tmp_path, fake.operator(B, "Bea"))
    other.put_record(STORY, item("s1:q9"))
    assert other.flush(lambda _: None) == []
    assert deleted(other_client) == [] and old in fake.attachments_of(STORY)
    assert store.flush(lambda _: None) == []
    assert deleted(client)[-1:] == [old["id"]] and old not in fake.attachments_of(STORY)


def attempts(client: FakeGraphQL, issue: str) -> int:
    return sum(1 for sent in creates(client) if sent["issueId"] == issue)


def test_an_issue_that_refuses_backs_off_alone_while_the_others_are_sent(tmp_path: Path) -> None:
    fake = two_stories()
    clock = Tick()
    store, client = opened(tmp_path, fake, clock=clock)
    client.fail = [down(), down()]
    store.put_record(STORY, item("s1:q1"))
    store.put_record("s2", item("s2:q1"))
    client.refuses = {STORY}
    refused = "Linear did not take the records for ACME-1 yet: INVALID_INPUT: Issue is archived"
    assert store.flush(lambda _: None) == [refused]
    assert entries_of(fake, "s2") == [[("decision-item", "s2:q1")]]
    client.fail = [down()]
    store.put_record("s2", item("s2:q2"))
    clock.later(5)
    assert store.flush(lambda _: None) == [refused]
    assert entries_of(fake, "s2") == [[("decision-item", "s2:q1"), ("decision-item", "s2:q2")]]
    assert attempts(client, STORY) == 2
    clock.later(60)
    assert store.flush(lambda _: None) == [refused] and attempts(client, STORY) == 3
    clock.later(60)
    assert store.flush(lambda _: None) == [refused] and attempts(client, STORY) == 3
    client.refuses = set()
    clock.later(60)
    assert store.flush(lambda _: None) == [] and attempts(client, STORY) == 4
    assert entries_of(fake, STORY) == [[("decision-item", "s1:q1")]]


def homed(store: LinearStore) -> Callable[[str], str | None]:
    return lambda project: features.home(store, project)


def test_a_queued_approval_whose_anchor_is_gone_lands_on_the_new_anchor(tmp_path: Path) -> None:
    fake = two_stories()
    store, client = opened(tmp_path, fake)
    client.fail = [down()]
    store.put_record(STORY, approval("fv3"))
    assert store.waiting() == 1
    del fake._issues[STORY]
    restarted, client = opened(tmp_path, fake)
    assert restarted.flush(homed(restarted)) == [] and entries_of(fake, "s2") == []
    assert restarted.waiting() == 1
    assert restarted.flush(homed(restarted)) == []
    assert entries_of(fake, "s2") == [[(features.APPROVAL, PROJECT)]]
    [sent] = creates(client)
    assert sent["issueId"] == "s2"
    assert [(e["content"], e["version"]) for e in json.loads(sent["metadata"]["records"])] == [("fv3", 1)]
    assert restarted.waiting() == 0
    assert phase(restarted) is features.Phase.BUILDING
    other, _ = opened(tmp_path, fake, "other")
    assert phase(other) is features.Phase.BUILDING


def test_a_queued_approval_is_dropped_with_a_line_when_no_live_story_is_left(tmp_path: Path) -> None:
    fake = team()
    store, client = opened(tmp_path, fake)
    client.fail = [down()]
    store.put_record(STORY, approval("fv3"))
    del fake._issues[STORY]
    restarted, _ = opened(tmp_path, fake)
    assert restarted.flush(homed(restarted)) == [
        "the feature-approval records of an issue Linear no longer has are dropped"
    ]
    assert restarted.waiting() == 0


def test_a_rehomed_approval_keeps_its_version_above_an_unread_send_of_the_gone_issue(tmp_path: Path) -> None:
    fake = two_stories()
    store, client = opened(tmp_path, fake)
    client.lost = [True]
    store.put_record(STORY, approval("fv1"))
    client.fail = [DuplicateUrl("INPUT_ERROR", "duplicate url")]
    assert store.flush(lambda _: None) == []
    client.fail = [down()]
    store.put_record(STORY, approval("fv2"))
    del fake._issues[STORY]
    restarted, client = opened(tmp_path, fake)
    assert restarted.flush(homed(restarted)) == [] and restarted.flush(homed(restarted)) == []
    [sent] = creates(client)
    assert sent["issueId"] == "s2"
    assert [(e["content"], e["version"]) for e in json.loads(sent["metadata"]["records"])] == [("fv2", 2)]
    assert SharedCache(tmp_path / "a.db").next_version(features.APPROVAL, PROJECT) == 3


def test_a_refused_delete_is_not_retried_within_the_wait(tmp_path: Path) -> None:
    fake = team()
    store, client = opened(tmp_path, fake)
    store.put_record(STORY, item("s1:q1"))
    client.undeletable = [down(), down(), down()]
    store.put_record(STORY, item("s1:q2"))
    line = "Linear did not delete a replaced records snapshot yet: network: Linear is unreachable"
    assert store.flush(lambda _: None) == [line]
    client.clock.later(RETRY_AFTER / 2)
    assert store.flush(lambda _: None) == [line] and len(client.undeletable) == 1
    client.clock.later(RETRY_AFTER)
    assert store.flush(lambda _: None) == [line] and client.undeletable == []


def test_a_viewer_read_that_keeps_failing_is_not_retried_within_the_wait(tmp_path: Path) -> None:
    fake = team()
    store, client = opened(tmp_path, fake)
    client.blind = [down(), down(), down(), down(), down()]
    store.put_record(STORY, item())
    line = "Linear did not read the viewer yet: network: Linear is unreachable"
    assert store.flush(lambda _: None)[-1] == line
    left = len(client.blind)
    client.clock.later(RETRY_AFTER / 2)
    assert store.flush(lambda _: None)[-1] == line and len(client.blind) == left
    client.clock.later(RETRY_AFTER)
    assert store.flush(lambda _: None)[-1] == line and len(client.blind) < left


def test_a_viewer_read_that_succeeds_through_a_put_ends_the_viewer_wait(tmp_path: Path) -> None:
    fake = two_stories()
    store, client = opened(tmp_path, fake)
    store.put_record(STORY, item("s1:q1"))
    client.undeletable = [down()]
    store.put_record(STORY, item("s1:q2"))
    [old] = [a["id"] for a in fake.attachments_of(STORY)][:1]
    restarted, client = opened(tmp_path, fake)
    client.blind = [down()]
    assert restarted.flush(lambda _: None) == ["Linear did not read the viewer yet: network: Linear is unreachable"]
    restarted.put_record("s2", item("s2:q1"))
    client.clock.later(RETRY_AFTER / 2)
    assert restarted.flush(lambda _: None) == []
    assert old in deleted(client)


def test_a_flush_without_a_home_resolver_does_not_call(tmp_path: Path) -> None:
    store, _ = opened(tmp_path, team())
    with pytest.raises(TypeError):
        store.flush()
    with pytest.raises(TypeError):
        FakeStore().flush()


def test_linear_down_with_nothing_waiting_shows_no_viewer_line(tmp_path: Path) -> None:
    store, client = opened(tmp_path, team())
    client.blind = [down()]
    assert store.flush(lambda _: None) == []
    assert store.waiting() == 0


def archive(fake: FakeStore, issue: str = STORY) -> None:
    fake.archive_issue(issue)


def test_a_queued_approval_on_an_archived_issue_lands_on_the_live_anchor(tmp_path: Path) -> None:
    fake = two_stories()
    store, client = opened(tmp_path, fake)
    client.fail = [down()]
    store.put_record(STORY, approval("fv3"))
    archive(fake)
    restarted, client = opened(tmp_path, fake)
    assert restarted.flush(homed(restarted)) == [] and entries_of(fake, "s2") == []
    assert restarted.flush(homed(restarted)) == []
    assert entries_of(fake, "s2") == [[(features.APPROVAL, PROJECT)]] and entries_of(fake, STORY) == []
    [sent] = [c for c in creates(client) if c["issueId"] == "s2"]
    assert [(e["content"], e["version"]) for e in json.loads(sent["metadata"]["records"])] == [("fv3", 1)]
    other, _ = opened(tmp_path, fake, "other")
    assert (phase(restarted), phase(other)) == (features.Phase.BUILDING, features.Phase.BUILDING)


def test_a_queued_story_record_on_an_archived_issue_is_dropped_with_its_ref(tmp_path: Path) -> None:
    fake = two_stories()
    store, client = opened(tmp_path, fake)
    client.fail = [down()]
    store.put_record(STORY, item())
    archive(fake)
    restarted, _ = opened(tmp_path, fake)
    assert restarted.flush(homed(restarted)) == [
        "the decision-item records of ACME-1, an issue Linear no longer takes writes for, are dropped"
    ]
    assert restarted.waiting() == 0 and restarted.flush(homed(restarted)) == []
    assert entries_of(fake, "s2") == [] and entries_of(fake, STORY) == []


def test_legacy_rows_on_an_archived_issue_rehome_feature_kinds_and_drop_story_kinds(tmp_path: Path) -> None:
    fake = two_stories()
    store, client = opened(tmp_path, fake)
    legacy(tmp_path / "a.db", STORY, item())
    legacy(tmp_path / "a.db", STORY, approval("fv2"))
    archive(fake)
    line = "the decision-item records of ACME-1, an issue Linear no longer takes writes for, are dropped"
    assert store.flush(homed(store)) == [line]
    assert store.flush(homed(store)) == [] and store.flush(homed(store)) == []
    assert entries_of(fake, "s2") == [[(features.APPROVAL, PROJECT)]] and entries_of(fake, STORY) == []
    [sent] = [c for c in creates(client) if c["issueId"] == "s2"]
    assert sent["issueId"] == "s2"
    assert [e["content"] for e in json.loads(sent["metadata"]["records"])] == ["fv2"]
    assert store.waiting() == 0 and phase(store) is features.Phase.BUILDING


def test_records_already_on_an_archived_issue_are_still_read(tmp_path: Path) -> None:
    fake = two_stories()
    store, _ = opened(tmp_path, fake)
    store.put_record(STORY, approval("fv1"))
    assert store.flush(homed(store)) == []
    archive(fake)
    reader, _ = opened(tmp_path, fake, "other")
    assert phase(reader) is features.Phase.BUILDING
    assert reader.records(STORY) == [approval("fv1")]
