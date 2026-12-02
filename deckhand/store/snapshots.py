from __future__ import annotations

import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from typing import Protocol

from deckhand.features import APPROVAL
from deckhand.linear.client import DuplicateUrl, LinearError
from deckhand.records import Record, epoch
from deckhand.step import Refusal
from deckhand.store import Store, nodes, shared
from deckhand.store.cache import SharedCache
from deckhand.store.local import require_id


class Linear(Protocol):
    def issue(self, id: str) -> dict | None: ...

    def viewer(self) -> dict: ...

    def attach(self, issue: str, url: str, title: str, subtitle: str, metadata: dict[str, str | int]) -> dict: ...

    def delete_attachment(self, id: str) -> None: ...

    def set_project_lead(self, project: str, user: str) -> None: ...


@dataclass(frozen=True)
class Failed:
    ref: str
    problem: str
    gone: bool = False


def _problem(error: LinearError) -> str:
    return f"{error.code}: {error.message}"


class Snapshots:
    def __init__(
        self,
        cache: SharedCache,
        linear: Linear,
        now: Callable[[], str],
        role: str = "person",
        person: Callable[[], Store] | None = None,
        places: dict[str, tuple[str, str]] | None = None,
    ) -> None:
        self._cache = cache
        self._linear = linear
        self._now = now
        self._role = role
        self._person = person
        self._me: dict | None = None
        self._places = places if places is not None else {}

    def saw(self, issue: str, ref: str, url: str) -> None:
        self._places[issue] = (ref, url)

    # Every operator shares the app's credentials, so only the person writes a shared record.
    def _writer(self) -> Store | None:
        if self._role == "person":
            return None
        if self._person is None:
            raise Refusal("a shared record is written as the person, and no person store is open")
        return self._person()

    def put(self, issue: str, record: Record) -> int:
        require_id(issue)
        writer = self._writer()
        if writer is not None:
            return writer.put_record(issue, record)
        version = self._cache.queue(
            issue, replace(record, at=self._now()), self._cache.next_version(record.kind, record.subject)
        )
        failed = self._attempt(issue, record=False)
        if failed is not None:
            line = f"Linear did not take the {record.kind} record for {failed.ref} yet; the engine sends it"
            print(line, file=sys.stderr)
        return version

    def flush(self, home: Callable[[str], str | None]) -> list[str]:
        if self._role != "person":
            return self._person().flush(home) if self._person is not None else []
        self._cache.migrate()
        lines = [line for line in (self._flushed(issue, home) for issue in self._cache.queued()) if line]
        problem = self._read_viewer()
        if problem is not None:
            return [*lines, f"Linear did not read the viewer yet: {problem}"] if self._cache.waiting() else lines
        assert self._me is not None
        for id in self._cache.doomed(self._me["id"]):
            line = self._doomed(id)
            if line is not None:
                lines.append(line)
        return lines

    def _read_viewer(self) -> str | None:
        if self._me is not None:
            return None
        held = self._cache.backing("viewer", self._clock())
        if held is not None:
            return held[1]
        try:
            self._viewer()
        except LinearError as error:
            self._cache.failed("viewer", "the viewer", _problem(error), self._clock())
            return _problem(error)
        return None

    def _doomed(self, id: str) -> str | None:
        key = f"delete:{id}"
        held = self._cache.backing(key, self._clock())
        problem = held[1] if held is not None else self._delete(id)
        if problem is None:
            self._cache.cleared(key)
            return None
        if held is None:
            self._cache.failed(key, "a snapshot", problem, self._clock())
        return f"Linear did not delete a replaced records snapshot yet: {problem}"

    def _flushed(self, issue: str, home: Callable[[str], str | None]) -> str | None:
        failed = self._attempt(issue)
        if failed is None:
            return None
        if not failed.gone:
            return f"Linear did not take the records for {failed.ref} yet: {failed.problem}"
        try:
            anchors = self._anchors(issue, home)
        except LinearError as error:
            self._cache.failed(f"issue:{issue}", failed.ref, _problem(error), self._clock())
            return f"Linear did not take the records for {failed.ref} yet: {_problem(error)}"
        kinds = ", ".join(self._cache.drop(issue, anchors))
        what = (
            "an issue Linear no longer has"
            if failed.ref == "an issue"
            else f"{failed.ref}, an issue Linear no longer takes writes for,"
        )
        return f"the {kinds} records of {what} are dropped" if kinds else None

    def _anchors(self, issue: str, home: Callable[[str], str | None]) -> dict[str, str]:
        projects = {subject.partition(":")[0] for subject in self._cache.feature_subjects(issue)}
        return {project: anchor for project in sorted(projects) if (anchor := home(project))}

    def lead_missing(self, projects: Iterable[tuple[str, str]]) -> list[str]:
        if self._role != "person":
            return self._person().lead_missing(projects) if self._person is not None else []
        approved = {record.subject for _, record in self._cache.legacy(marked=True) if record.kind == APPROVAL}
        due = [(id, name) for id, name in projects if id in approved]
        lines = []
        for id, name in due:
            key = f"lead:{id}"
            held = self._cache.backing(key, self._clock())
            try:
                if held is None:
                    me = self._viewer()
                    self._linear.set_project_lead(id, me["id"])
            except LinearError as error:
                self._cache.failed(key, name, _problem(error), self._clock())
                lines.append(f"Linear did not set the lead of {name} yet: {_problem(error)}")
            else:
                if held is None:
                    self._cache.cleared(key)
                else:
                    lines.append(f"Linear did not set the lead of {held[0]} yet: {held[1]}")
        return lines

    def _viewer(self) -> dict:
        if self._me is None:
            self._me = self._linear.viewer()
            self._cache.cleared("viewer")
        return self._me

    def _clock(self) -> float:
        return epoch(self._now())

    def _attempt(self, issue: str, record: bool = True) -> Failed | None:
        key = f"issue:{issue}"
        held = self._cache.backing(key, self._clock())
        if held is not None:
            return Failed(*held)
        failed = self._send(issue)
        if failed is None or failed.gone:
            self._cache.cleared(key)
        elif record:
            self._cache.failed(key, failed.ref, failed.problem, self._clock())
        return failed

    def _send(self, issue: str) -> Failed | None:
        try:
            if issue not in self._places:
                self._linear.issue(issue)
        except LinearError as error:
            return Failed("an issue", _problem(error))
        if issue not in self._places:
            return Failed("an issue", "no Linear issue has that id", gone=True)
        ref, link = self._places[issue]
        try:
            me = self._viewer()
        except LinearError as error:
            return Failed(ref, _problem(error))
        while True:
            built = self._cache.build(issue, me["id"])
            if not built[2]:
                return None
            failed = self._land(issue, ref, link, *built)
            if failed is not None:
                return failed

    def _land(
        self,
        issue: str,
        ref: str,
        link: str,
        records: list[shared.Shared],
        replaced: list[str],
        seqs: list[int],
        token: str,
    ) -> Failed | None:
        assert self._me is not None
        me = self._me["id"]
        title = f"deckhand records ({self._me['name']})"
        metadata = shared.snapshot(records, me, self._now(), token)
        try:
            made = self._linear.attach(issue, shared.url(link, me, token), title, "", metadata)
        except DuplicateUrl:
            self._cache.landed(issue, None, seqs, [])
            return None
        except LinearError as error:
            if nodes.missing(error):
                self._places.pop(issue, None)
            return Failed(ref, _problem(error), gone=nodes.missing(error))
        # Readers drop a snapshot whose creator is not its writer, so it has not landed.
        if made["creator"] != me:
            self._me = None
            self._cache.know(None)
            return Failed(ref, f"Linear recorded the snapshot under {made['creator']}, not {me}")
        for id in self._cache.landed(issue, made, seqs, replaced):
            self._delete(id)
        return None

    def _delete(self, id: str) -> str | None:
        try:
            self._linear.delete_attachment(id)
        except LinearError as error:
            if not nodes.missing(error):
                return _problem(error)
        self._cache.forget(id)
        return None
