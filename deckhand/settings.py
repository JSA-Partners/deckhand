from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import Any

from deckhand import ops
from deckhand.features import DROPPED
from deckhand.policy import Policy
from deckhand.records import Record, content_hash
from deckhand.step import Refusal
from deckhand.store import Store

KIND = "team-settings"
TITLE = "deckhand team settings"
AUTHOR = "person:setup"
LIMITS = range(1, 10)
MISSING = "the team settings are not written; run setup"
MALFORMED = "the team settings are malformed; run setup"


FLAGS = ("--features-in-progress", "--second-signoff")


@dataclass(frozen=True)
class Settings:
    features_in_progress: int = 1
    second_signoff: bool = False


def issue_id(team: str) -> str:
    return ops.create_id(team, "settings")


def _record(store: Store, team: str) -> Record | None:
    found = [r for r in store.records(issue_id(team)) if (r.kind, r.subject) == (KIND, team)]
    return found[0] if found else None


def _decoded(data: dict[str, Any]) -> Settings | None:
    limit, second = data.get("features_in_progress"), data.get("second_signoff")
    if type(limit) is not int or limit not in LIMITS or type(second) is not bool:
        return None
    return Settings(limit, second)


def of(store: Store, team: str) -> tuple[Settings, str | None]:
    held = _record(store, team)
    if held is None:
        return Settings(), MISSING
    found = _decoded(held.data)
    return (found, None) if found is not None else (Settings(), MALFORMED)


# A step process may never have read its team, and the team read is what brings the settings in.
def read(store: Store, team: str) -> tuple[Settings, str | None]:
    found = of(store, team)
    if found[1] != MISSING:
        return found
    store.feature_projects(team, ())
    return of(store, team)


def put(store: Store, team: str, wanted: Settings) -> None:
    if wanted.features_in_progress not in LIMITS:
        raise Refusal(f"the features in progress limit must be between 1 and 9, not {wanted.features_in_progress}")
    data = {"features_in_progress": wanted.features_in_progress, "second_signoff": wanted.second_signoff}
    version = content_hash(json.dumps(data, sort_keys=True))
    store.put_record(issue_id(team), Record(KIND, team, version, AUTHOR, data))


def ensure(store: Store, team: str) -> None:
    id = ops.ensure_issue(store, team, "settings", team=team, title=TITLE, description="", project=None, labels=[])
    [found] = store.issues([id])
    if found["state"] not in DROPPED:
        store.cancel_issue(id)
    store.feature_projects(team, ())
    if _record(store, team) is None:
        put(store, team, Settings())


def policy(policy: Policy, held: Settings) -> Policy:
    return replace(policy, second_signoff=held.second_signoff)


def limit(value: str) -> int:
    if not value.isdigit() or int(value) not in LIMITS:
        raise Refusal(f"--features-in-progress takes a number from 1 to 9, not {value!r}")
    return int(value)


def switch(value: str) -> bool:
    if value not in ("on", "off"):
        raise Refusal(f"--second-signoff takes on or off, not {value!r}")
    return value == "on"


def configure(store: Store, team: str, wanted_limit: int | None, wanted_second: bool | None) -> None:
    ensure(store, team)
    held, _ = of(store, team)
    wanted = replace(
        held,
        features_in_progress=wanted_limit or held.features_in_progress,
        second_signoff=held.second_signoff if wanted_second is None else wanted_second,
    )
    if wanted != held:
        put(store, team, wanted)
