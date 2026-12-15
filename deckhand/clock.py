from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING

from deckhand import features, ops, settings
from deckhand.records import Record
from deckhand.step import Refusal
from deckhand.store import Store

if TYPE_CHECKING:
    from deckhand.decisions import Pin

CLOCK = "clock"
BUDGET = "budget"
AUTHOR = "person:feature"
STOPPED = "stopped"
OPTIONS = ["One week", "Two weeks"]
DESCRIPTIONS = ["the feature has 7 days from its start", "the feature has 14 days from its start"]
WEEKS = {"One week": 1, "Two weeks": 2}
UNSET = "the budget is not set"


@dataclass(frozen=True)
class Clock:
    weeks: int
    started: datetime
    now: datetime
    set: bool
    recorded: bool

    @property
    def days_used(self) -> int:
        return (self.now.astimezone(UTC).date() - self.started.astimezone(UTC).date()).days

    @property
    def budget_days(self) -> int:
        return 7 * self.weeks

    @property
    def elapsed(self) -> float:
        return (self.now - self.started) / timedelta(days=1)

    @property
    def half(self) -> bool:
        return self.elapsed > 3.5

    @property
    def deadline(self) -> datetime:
        return self.started + timedelta(days=self.budget_days)

    @property
    def over(self) -> bool:
        return self.now >= self.deadline


def stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _moment(text: object) -> datetime | None:
    try:
        found = datetime.fromisoformat(text) if isinstance(text, str) and text else None
    except ValueError:
        return None
    return found if found is not None and found.tzinfo is not None else None


def _held(store: Store, team: str, kind: str, project: str) -> Record | None:
    return next((r for r in store.records(settings.issue_id(team)) if (r.kind, r.subject) == (kind, project)), None)


# A budget answered before the clock last started belongs to an earlier run of the feature.
def _weeks(store: Store, team: str, project: str, since: datetime | None) -> int | None:
    held = _held(store, team, BUDGET, project)
    weeks = held.data.get("weeks") if held is not None else None
    if held is None or type(weeks) is not int or weeks not in WEEKS.values():
        return None
    answered = _moment(held.version)
    return weeks if since is None or (answered is not None and answered >= since) else None


# Without a running clock record the start is midnight UTC of Linear's start date.
def _started(store: Store, team: str, project: dict) -> tuple[datetime | None, bool]:
    held = _held(store, team, CLOCK, project["id"])
    found = _moment(held.data.get("started")) if held is not None else None
    if found is not None:
        return found, True
    if not project["start_date"]:
        return None, False
    return datetime.combine(date.fromisoformat(project["start_date"]), time(), UTC), False


def _linear_weeks(project: dict) -> int:
    if not project["target_date"]:
        return 1
    days = (date.fromisoformat(project["target_date"]) - date.fromisoformat(project["start_date"])).days
    return 2 if days == 14 else 1


def of(store: Store, team: str, project: dict, now: datetime) -> Clock | None:
    started, recorded = _started(store, team, project)
    if started is None:
        return None
    weeks = _weeks(store, team, project["id"], started if recorded else None)
    held = weeks or (1 if recorded else _linear_weeks(project))
    return Clock(held, started, now, weeks is not None, recorded)


def since(store: Store, team: str, project: dict) -> str:
    started, _ = _started(store, team, project)
    return stamp(started) if started is not None else ""


def _dates(store: Store, project: str, started: datetime, weeks: int) -> str:
    target = (started + timedelta(days=7 * weeks)).date().isoformat()
    ops.ensure_project_dates(store, project, started.date().isoformat(), target)
    return target


def _record(store: Store, team: str, project: str, started: str) -> None:
    data = {"started": started, "by": store.viewer()["id"]}
    ops.ensure_record(store, settings.issue_id(team), Record(CLOCK, project, started or STOPPED, AUTHOR, data))


def start(store: Store, team: str, project: dict, now: datetime) -> str:
    settings.ensure(store, team)
    running = of(store, team, project, now)
    if running is not None:
        return running.deadline.date().isoformat()
    started = now.astimezone(UTC).replace(microsecond=0)
    _record(store, team, project["id"], stamp(started))
    return _dates(store, project["id"], started, 1)


def stop(store: Store, team: str, project: dict) -> None:
    settings.ensure(store, team)
    _record(store, team, project["id"], "")
    ops.ensure_project_dates(store, project["id"], None, None)


def settable(feature: features.Feature) -> None:
    current = features.phase(feature)
    if current is not features.Phase.PLANNING:
        raise Refusal(f"{features.describe(feature.project)} is {current.value}; its budget is set only in planning")


def budget_pin(team: str, feature: features.Feature, now: datetime) -> Pin:
    from deckhand.decisions import Pin

    settable(feature)
    name = feature.project["name"]
    return Pin(feature.project["id"], stamp(now), [settings.issue_id(team)], "", name, [name], key=name)


def made(store: Store, team: str, project: str, answer: str) -> dict:
    feature = features.of_project(store, team, project)
    settable(feature)
    return set_weeks(store, team, feature.project, WEEKS[answer])


def set_weeks(store: Store, team: str, project: dict, weeks: int) -> dict:
    started, _ = _started(store, team, project)
    if started is not None:
        _dates(store, project["id"], started, weeks)
    return {"weeks": weeks}


def gaps(store: Store, team: str, feature: features.Feature) -> list[str]:
    if feature.approved_once:
        return []
    started, recorded = _started(store, team, feature.project)
    held = _weeks(store, team, feature.project["id"], started if recorded else None)
    return [] if held is not None else [UNSET]
