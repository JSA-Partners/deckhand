from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from deckhand import chores, clock, crew, cuts, features, ops, projects, review, settings, signoff
from deckhand.features import Feature, Phase
from deckhand.records import Record, epoch
from deckhand.step import Refusal
from deckhand.store import Store

if TYPE_CHECKING:
    from deckhand.decisions import Pin
    from deckhand.queue import Item

KIND = "close"
CLOSED = "closed"
OFFER = "check-offer"
PURPOSE = "close-report"
TITLE = "Close report"
DONE, LATER = "Done", "Later"
OPTIONS = [DONE, LATER]
DESCRIPTIONS = ["the report is read", signoff.AGAIN]
MAKE, NOT_NOW = chores.MAKE_STORY, "Not now"
OFFER_DESCRIPTIONS = [
    "the check becomes its own parked feature, planned later as a lint rule, type, test, question or lens",
    "nothing changes; it is offered again when the class returns",
]
CHECKS = "a lint rule, else a type, else a test, else a planning question, else a lens"
RANK = 3


@dataclass(frozen=True)
class Tally:
    planned: int
    missed: dict[str, int]
    causes: dict[str, int]
    reshaped: int
    into: str
    days_used: int
    budget_days: int
    classes: dict[str, int]


# The close item says ready to release, so any loaded open chore holds it; a feature with nothing done only retires.
def due(feature: Feature, loaded: Iterable[Feature | None]) -> bool:
    if features.phase(feature) is not Phase.RELEASED:
        return False
    held = [feature, *(f for f in loaded if f is not None)]
    return not any(features.done(s) for s in feature.live) or not any(chores.open_in(f) for f in held)


def unclosed(team_records: Iterable[Record]) -> list[str]:
    held = {(r.kind, r.subject) for r in team_records}
    return sorted(subject for kind, subject in held if kind == clock.CLOCK and (CLOSED, subject) not in held)


# A parked feature is never released, so only a started one is asked whether it finished.
def closing(store: Store, team_projects: list[dict], team_records: Iterable[Record]) -> list[dict]:
    held = set(unclosed(team_records))
    started = [p for p in team_projects if p["id"] in held and p["start_date"] and features.is_feature(p)]
    return [p for p in started if features.finished_project(store, p)]


def _missed(feature: Feature, story: dict) -> str | None:
    return cuts.missed(feature.records.get(story["id"], []))


def tally(store: Store, team: str, feature: Feature, team_records: Iterable[Record], now: datetime) -> Tally:
    from deckhand import learning

    cut = cuts.of(list(team_records), feature.project["id"])
    here = {cuts.subject(feature.project["id"], s["id"]) for s in feature.stories}
    left = list({r.subject: r for r in sorted(cut, key=lambda r: r.at) if r.subject not in here}.values())
    misses = [_missed(feature, s) for s in feature.live] + [str(r.data.get("missed", "")) or None for r in left]
    missed = Counter(m for m in misses if m is not None)
    causes = Counter(str(r.data.get("cause", "")) for r in left if r.data.get("cause") != cuts.RESHAPED)
    reshaped = sum(r.data.get("cause") == cuts.RESHAPED for r in left)
    held = clock.of(store, team, feature.project, _ended(feature, cut, now))
    return Tally(
        misses.count(None),
        dict(sorted(missed.items())),
        dict(sorted(causes.items())),
        reshaped,
        cuts.reshaped_name(feature.project["name"]),
        held.days_used if held is not None else 0,
        held.budget_days if held is not None else 0,
        learning.classes(feature, cut),
    )


# A chore can hold the close for days after the last merge or cut, and those days are not the feature's.
def _ended(feature: Feature, cut: list[Record], now: datetime) -> datetime:
    ends = [s["completed_at"] for s in feature.live if s.get("completed_at")] + [r.at for r in cut if r.at]
    return min(max(datetime.fromisoformat(at) for at in ends), now) if ends else now


def _split(counts: dict[str, int]) -> str:
    named = ", ".join(f"{name} {n}" for name, n in counts.items() if name)
    return f" ({named})" if named else ""


def _stories(held: Tally) -> str:
    line = f"Stories: {held.planned} planned, {sum(held.missed.values())} discovered{_split(held.missed)}"
    line += f", {sum(held.causes.values())} cut{_split(held.causes)}, {held.reshaped} reshaped"
    return line + (f" into {held.into}" if held.reshaped else "")


def _marks(feature: Feature, cut: list[Record]) -> dict[str, tuple[int, int]]:
    from deckhand import learning

    plannable: Counter[str] = Counter()
    marked: Counter[str] = Counter()
    for story in feature.stories:
        for record in cuts.since_reshape(feature.records.get(story["id"], []), frozenset({learning.PLANNABLE})):
            if record.kind == learning.PLANNABLE:
                marked[str(record.data["lens"])] += 1
                plannable[str(record.data["lens"])] += record.data.get("plannable") is True
    for lens in (str(lens) for r in cut for lens in r.data.get("plannable", [])):
        marked[lens] += 1
        plannable[lens] += 1
    return {lens: (plannable[lens], marked[lens]) for lens in sorted(marked)}


def _unmarked(feature: Feature) -> int:
    found = 0
    for story in feature.stories:
        records = feature.records.get(story["id"], [])
        rounds = review.rounds_of(records, f"{story['id']}:branch")
        ids = {f["id"] for r in rounds for f in r.data["findings"]}
        hand = {r.subject for r in records if r.kind == review.HAND_ACCEPT}
        found += len((ids & hand) - review.decided(records).keys())
    return found


def _wait(shown: str, answered: str) -> str:
    try:
        minutes = int((epoch(answered) - epoch(shown)) // 60)
    except (TypeError, ValueError):
        return "-"
    days, rest = divmod(minutes, 24 * 60)
    hours, minutes = divmod(rest, 60)
    parts = [f"{days}d"] if days else []
    parts += [f"{hours}h"] if days or hours else []
    return " ".join([*parts, f"{minutes}m"])


def _queue_lines(store: Store, team: str, feature: Feature) -> list[str]:
    from deckhand import learning

    refs = {s["id"]: s["identifier"] for s in feature.stories} | {feature.project["id"]: feature.project["name"]}
    found = []
    for record in learning.queue_times(store, team, feature):
        data = record.data
        ref = refs.get(str(data.get("subject", "")), str(data.get("subject", "")))
        shown, answered = str(data.get("shown", "")), str(data.get("answered", ""))
        found.append(f"- {data.get('kind')} {ref} {shown or '-'} {answered} {_wait(shown, answered)}")
    return found or ["- none"]


def _report(store: Store, team: str, feature: Feature, cut: list[Record], held: Tally, now: datetime) -> str:
    unmarked = _unmarked(feature)
    fixed = "1 branch finding was fixed with no decision and is not marked"
    if unmarked != 1:
        fixed = f"{unmarked} branch findings were fixed with no decision and are not marked"
    owner = features.owner_name(feature) or "the owner"
    lines = [
        f"# Close report: {feature.project['name']}",
        "",
        f"Budget: {held.days_used} of {held.budget_days} days, closed {now.date().isoformat()}",
        "",
        _stories(held),
        "",
        "Plannable findings by class:",
        *(f"- {lens}: {n} plannable of {m} marked" for lens, (n, m) in _marks(feature, cut).items()),
        "",
        fixed,
        "",
        f"Queue time, items answered on {owner}'s machine:",
        *_queue_lines(store, team, feature),
    ]
    return "\n".join(lines) + "\n"


def report(store: Store, team: str, feature: Feature, team_records: Iterable[Record], now: datetime) -> str:
    held = list(team_records)
    cut = cuts.of(held, feature.project["id"])
    return _report(store, team, feature, cut, tally(store, team, feature, held, now), now)


# A stale read can send the close again, so a feature already closed is left as it is.
def write(store: Store, team: str, feature: Feature, now: datetime) -> list[str]:
    notes: list[str] = []
    if not any(features.done(s) for s in feature.live):
        cuts.retire(store, team, feature, notes)
        return notes
    home, project = settings.issue_id(team), feature.project["id"]
    held = store.records(home)
    if closed(held, project):
        return notes
    found = tally(store, team, feature, held, now)
    body = _report(store, team, feature, cuts.of(held, project), found, now)
    id = ops.ensure_document(store, project, PURPOSE, project, TITLE, body, project=True)
    url = next((d["url"] for d in store.project_documents(project) if d["id"] == id), "")
    at = clock.stamp(now)
    data = {
        "name": feature.project["name"],
        "url": url,
        "classes": found.classes,
        "planned": found.planned,
        "discovered": sum(found.missed.values()),
        "cut": sum(found.causes.values()),
        "reshaped": found.reshaped,
        "days_used": found.days_used,
        "budget_days": found.budget_days,
        "at": at,
        "crew": sorted(crew.members(feature)),
        "owner": features.owner(feature)[0] or "",
        "owner_name": features.owner_name(feature) or "",
    }
    # The feature leaves the engine's read once closed, so Completed lands first; Linear down retries the close.
    note = projects.best_effort(store, feature.project, projects.COMPLETED, (Refusal,))
    ops.ensure_record(store, home, Record(CLOSED, project, at, chores.ENGINE, data))
    return [note] if note is not None else []


def closed(team_records: Iterable[Record], project: str) -> bool:
    return any((r.kind, r.subject) == (CLOSED, project) for r in team_records)


def subject(project: str, me: str) -> str:
    return f"{project}:{me}"


def _closed(team_records: Iterable[Record]) -> list[Record]:
    return sorted((r for r in team_records if r.kind == CLOSED), key=lambda r: (str(r.data.get("at", "")), r.subject))


def last_closed(team_records: Iterable[Record], owner: str | None) -> str | None:
    found = [r for r in _closed(team_records) if r.data.get("owner") in ("", owner)]
    return found[-1].subject if found else None


def _held(team_records: Iterable[Record]) -> dict[tuple[str, str], Record]:
    return {(r.kind, r.subject): r for r in team_records}


def items(team_records: Iterable[Record], me: str) -> list[Item]:
    from deckhand.queue import Item

    records = list(team_records)
    answers, found = _held(records), []
    for record in _closed(records):
        data, project = record.data, record.subject
        answer = answers.get((KIND, subject(project, me)))
        if me not in data.get("crew", []) or (answer is not None and answer.data.get("answer") == DONE):
            continue
        name = str(data.get("name", ""))
        counts = f"{data.get('planned')} planned, {data.get('discovered')} discovered, {data.get('cut')} cut"
        lines = [
            f"{name} is ready to release, and the production release is {_releaser(data, me)}",
            f"closed: {counts}, day {data.get('days_used')} of {data.get('budget_days')}",
            f"report: {data.get('url')}",
        ]
        at = str(data.get("at", ""))
        found.append(Item(KIND, RANK, name, name, at, 0, lines, [f"decide context {KIND} {project}"]))
    return found


def _releaser(data: dict, me: str) -> str:
    if data.get("owner") == me:
        return "yours"
    return f"{data.get('owner_name') or 'the owner'}'s"


def _showing(records: list[Record], held: str) -> list[Record]:
    return [r for r in _closed(records) if held in r.data.get("classes", {})]


def offers(team_records: Iterable[Record], me: str) -> list[Item]:
    from deckhand.queue import Item

    records = list(team_records)
    answers, found = _held(records), []
    for held in sorted({c for r in _closed(records) for c in r.data.get("classes", {})}):
        showing = _showing(records, held)
        if len(showing) < 2 or me not in showing[-1].data.get("crew", []):
            continue
        answer = answers.get((OFFER, held))
        said = answer.data.get("answer") if answer is not None else None
        if said == MAKE or (said == NOT_NOW and answer is not None and answer.version == showing[-1].subject):
            continue
        names = ", ".join(str(r.data.get("name", "")) for r in showing)
        lines = [f"{held} was seen in {names}", f"a check catches it next time: {CHECKS}"]
        at = str(showing[-1].data.get("at", ""))
        found.append(Item(OFFER, RANK, held, held, at, 0, lines, [f"decide context {OFFER} {held}"]))
    return found


def newest(team_records: Iterable[Record], found: str) -> str:
    showing = _showing(list(team_records), found)
    if len(showing) < 2:
        raise Refusal(f"{found} is not in the close records of two features")
    return showing[-1].subject


def pin(team_records: Iterable[Record], team: str, feature: Feature, me: str) -> Pin:
    from deckhand.decisions import Pin

    project, name = feature.project["id"], feature.project["name"]
    held = _held(team_records).get((CLOSED, project))
    if held is None:
        raise Refusal(f"{features.describe(feature.project)} has no close report yet")
    if me not in held.data.get("crew", []):
        raise Refusal(f"only the crew of {name} reads its close report")
    chat = [f"report: {held.data['url']}"] if held.data.get("url") else []
    return Pin(subject(project, me), held.version, [settings.issue_id(team)], "", name, [name], key=name, chat=chat)


def offer_pin(team_records: Iterable[Record], team: str, found: str) -> Pin:
    from deckhand.decisions import Pin

    records = list(team_records)
    project = newest(records, found)
    names = ", ".join(str(r.data.get("name", "")) for r in _showing(records, found))
    return Pin(
        found,
        project,
        [settings.issue_id(team)],
        label=found,
        story_labels=[found],
        name=found,
        chat=[f"{found}, seen in {names}"],
    )


def make_check(store: Store, team: str, found: str, team_records: Iterable[Record]) -> str:
    names = ", ".join(str(r.data.get("name", "")) for r in _showing(list(team_records), found))
    description = f"{found} was seen in the close reports of {names}.\n\nMake it {CHECKS}, in that order."
    key = f"{team}:check:{found}"
    return ops.ensure_project(
        store, key, features.PURPOSE, team, f"Check: {found}", description, [features.FEATURE_LABEL]
    )
