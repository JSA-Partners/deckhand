from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from deckhand import asks, claims, cuts, features, fleet, git
from deckhand.actions import Launch, Leave, Remove, Stop, Withdraw
from deckhand.records import Record
from deckhand.store.state import HandRow

if TYPE_CHECKING:
    from deckhand.features import Feature

IN_PROGRESS = "In Progress"
STOPPED = "reassigned"
SEEN = "claim-seen"
TRIED = "claim-tried"


def elsewhere_owned(story: dict, me: str) -> bool:
    return story["assignee"] not in (None, me)


# The same operator's other machine holds it, unless no claim landed since this machine's own claim failed.
# A start from before a reshape still shows this machine held it, so every start counts here.
def held_elsewhere(story: dict, records: list[Record], me: str) -> bool:
    started = any(r.kind == asks.HAND_START for r in records)
    if story["state"] != IN_PROGRESS or story["assignee"] != me or started:
        return False
    latest = claims.latest(records)
    mark = max((r for r in records if r.kind == TRIED), key=lambda r: r.data.get("seq", 0), default=None)
    if mark is not None and not _since(latest, mark):
        return False
    return latest is None or latest.data.get("by") == me


# A claim at the tried version is new when another machine wrote it, since a stale cache can reuse a version.
def _since(latest: Record | None, mark: Record) -> bool:
    if latest is None:
        return False
    seq = mark.data.get("seq", 0)
    return latest.seq > seq or (latest.seq == seq and latest.data.get(claims.MACHINE) != mark.data.get(claims.MACHINE))


def tried(issue: str, records: list[Record]) -> Record:
    latest = claims.latest(records)
    return tried_at(issue, latest.seq, latest.data.get(claims.MACHINE)) if latest is not None else tried_at(issue, 0)


def tried_at(issue: str, seq: int, machine: str | None = None) -> Record:
    return Record(TRIED, issue, "", claims.AUTHOR, {"seq": seq, claims.MACHINE: machine})


# The assignee alone decides, so the loser of a claim race stops even when its claim record wins.
def stops(feature: Feature, me: str, hands: Mapping[str, fleet.Session]) -> list[Stop]:
    found = []
    for story in feature.live:
        ref = story["identifier"]
        session = hands.get(ref)
        if session is None or not fleet.alive(session) or not elsewhere_owned(story, me):
            continue
        line = f"{ref} now belongs to {story['assignee_name']}; its hand is stopped"
        found.append(Stop(fleet.hand_name(ref), session.id, line, say=line, reassigned=story["id"]))
    return found


def branch(story: dict, records: list[Record]) -> str | None:
    latest = claims.latest(records)
    if latest is None or latest.data.get("by") == story["assignee"]:
        return None
    found = latest.data.get("branch")
    return found if isinstance(found, str) and found else None


# A claim by someone else counts only above the version this machine saw its own land at; an equal one is a tie.
def handed_back(records: list[Record], me: str) -> bool:
    if any(r.kind == STOPPED for r in records):
        return True
    latest = claims.latest(records)
    seen = max((r.data.get("seq", 0) for r in records if r.kind == SEEN), default=0)
    return latest is not None and latest.data.get("by") != me and latest.seq > seen


def seen(issue: str, seq: int) -> Record:
    return Record(SEEN, issue, "", claims.AUTHOR, {"seq": seq})


# A story that leaves with its hand stopped or gone is marked as a stop marks it; a launch still waiting is taken back.
def marks(
    feature: Feature,
    me: str,
    rows: Mapping[str, HandRow],
    hands: Mapping[str, fleet.Session],
    launching: Collection[str] = frozenset(),
) -> list[Leave | Withdraw]:
    found: list[Leave | Withdraw] = []
    for story in feature.live:
        name, session = fleet.hand_name(story["identifier"]), hands.get(story["identifier"])
        if name not in rows or not elsewhere_owned(story, me) or (session is not None and fleet.alive(session)):
            continue
        marked = any(r.kind == STOPPED for r in feature.records.get(story["id"], []))
        if name in launching:
            found.append(Withdraw(name, story["id"], not marked))
        elif not marked:
            found.append(Leave(name, story["id"], (marker(story["id"]),)))
    return found


# A waiting launch is taken back only on evidence its story left: a read feature dropped or lost it, or a cut.
def gone(
    held: list[Feature],
    worked: list[Feature],
    team_records: Mapping[tuple[str, str], Record],
    rows: Mapping[str, HandRow],
    hands: Mapping[str, fleet.Session],
    launching: Mapping[str, Mapping],
) -> list[Withdraw]:
    live = {fleet.hand_name(s["identifier"]) for feature in held for s in feature.live}
    found = []
    for name in sorted(set(launching) - live):
        row, session = rows.get(name), hands.get(fleet.ref_of(name))
        if row is None or (session is not None and fleet.alive(session)):
            continue
        if _left(row.issue, launching[name].get("project"), held, worked, team_records):
            found.append(Withdraw(name, row.issue, False))
    return found


# A chores feature lists only some of its stories, so only a whole feature read can show one missing.
def _left(
    issue: str,
    project: object,
    held: list[Feature],
    worked: list[Feature],
    team_records: Mapping[tuple[str, str], Record],
) -> bool:
    if any(s["id"] == issue and s["state"] in features.DROPPED for f in held for s in f.stories):
        return True
    if not project:
        return False
    if any(f.project["id"] == project and all(s["id"] != issue for s in f.stories) for f in worked):
        return True
    return (cuts.KIND, cuts.subject(str(project), issue)) in team_records


def marker(issue: str, backup: str = "", tenure: int | None = None) -> Record:
    started = ({"backup": backup} if backup else {}) | ({"next": tenure} if backup and tenure is not None else {})
    return Record(STOPPED, issue, "", claims.AUTHOR, started)


# A fresh start keeps the name of its kept ref until one lands, and the tenure it began with until it is refused.
def started(records: list[Record]) -> dict:
    return next((r.data for r in records if r.kind == STOPPED and r.data.get("backup")), {})


# The claim seen when a fresh start begins is the handover's, so a later handover never reuses the name.
def backup(ref: str, row: HandRow, records: list[Record]) -> str:
    latest = claims.latest(records)
    seq = latest.seq if latest is not None else 0
    return started(records).get("backup") or f"refs/deckhand/stale/{ref}/{seq}-{row.short or row.session or row.kind}"


def came_back(launch: Launch, row: HandRow, records: list[Record]) -> Launch:
    kept = backup(launch.ref, row, records)
    line = f"{launch.ref} came back; a fresh hand starts, and any earlier local work is kept at {kept}"
    return replace(launch, restart=False, backup=kept, say=line)


def retired(sessions: list[fleet.Session], row: HandRow) -> list[Remove]:
    return [Remove(row.name, s.id, stop=False) for s in sessions if row.session and s.session_id == row.session]


def exists(clone: Path, ref: str, runner: git.Runner) -> bool:
    return runner(["git", "show-ref", "--verify", "--quiet", ref], clone, None).returncode == 0


# A kept ref is never moved, so a retried fresh start cannot replace the old work with the reset state.
def set_aside(clone: Path, branch: str, base: str, backup: str, runner: git.Runner) -> None:
    if not exists(clone, f"refs/heads/{branch}", runner):
        return
    kept = exists(clone, backup, runner)
    path = git.worktree_path(clone, branch)
    if not path.exists():
        if not kept:
            git.call(["git", "update-ref", backup, f"refs/heads/{branch}"], clone, runner)
        git.call(["git", "branch", "-f", branch, base], clone, runner)
        return
    if not kept:
        git.call(["git", "add", "--all"], path, runner)
        tree = git.call(["git", "write-tree"], path, runner).strip()
        work = git.call(["git", "commit-tree", tree, "-p", "HEAD", "-m", "deckhand: kept work"], path, runner)
        git.call(["git", "update-ref", backup, work.strip()], path, runner)
    git.call(["git", "reset", "--hard", base], path, runner)
    git.call(["git", "clean", "-fd"], path, runner)
