from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

from deckhand import claims, features, gh, git, ops, signoff, standing, versions
from deckhand.actions import RetireMerge, SettleMerge
from deckhand.linear.workspace import STATES
from deckhand.records import Record
from deckhand.store import Store

KIND = "merged"
AUTHOR = "agent:merge"
PULL = re.compile(r"^https://github\.com/([^/]+/[^/]+)/pull/(\d+)$")
RETIRED = "retired"
REOPENED = frozenset({"triage", "backlog", "unstarted", "canceled"})


def _current(story: dict, records: list[Record]) -> list[Record]:
    return claims.of_tenure(signoff.by_owner(records, story["assignee"]))


def _signed(story: dict, records: list[Record]) -> Record | None:
    held = signoff.signed(_current(story, records), story["id"])
    return held if held is not None and held.data.get("answer") == signoff.SIGN else None


def _held(story: dict, records: list[Record]) -> Record | None:
    sign, held = _signed(story, records), versions.held(_current(story, records), KIND, story["id"])
    at = signoff.signed_head(sign) if sign is not None else None
    return held if held is not None and at is not None and held.data.get("head") == at else None


def record(story: dict, pr: dict, records: list[Record]) -> Record:
    data = {"number": pr["number"], "url": pr["url"], "head": pr["headRefOid"], "linear_state": story["state"]}
    return Record(KIND, story["id"], str(pr["number"]), AUTHOR, data | claims.stamp(records))


# Setup makes every state a team uses, so its name gives its type; any other name reads as not started.
def _type(story: dict) -> str:
    return STATES.get(story["state"], "unstarted")


# Linear moving a merged story toward Done keeps the record; a move back before started or to canceled reopens it.
def _reopened(story: dict, held: Record) -> bool:
    return _type(story) in REOPENED and story["state"] != held.data.get("linear_state")


# A record counts in its tenure, at the signed head, until Linear reopens the story or catches up and retires it.
def view(story: dict, records: list[Record]) -> dict:
    held = None if story["state"] in features.FINISHED else _held(story, records)
    if held is None or held.data.get(RETIRED) or _reopened(story, held):
        return story
    return story | {features.MERGED: held.data["number"], "completed_at": story.get("completed_at") or held.at}


# Linear dates its own merges in one read; a feature whose merge it lags on is dated from the stories deckhand reads.
def last_merges(store: Store, tied: list[dict]) -> dict[str, str]:
    done = tuple(p["id"] for p in tied if p["finished"])
    lagging = [p["id"] for p in tied if not p["finished"]]
    dated = {id: max((s.get("completed_at") or "" for s in features.viewed(store, id)), default="") for id in lagging}
    return (store.last_merges(done) if done else {}) | dated


def drift(story: dict) -> str | None:
    return standing.DRIFT.format(story["identifier"], story["state"]) if features.MERGED in story else None


# The snapshot shows the state deckhand reads, and Linear's own beside it while Linear lags.
def row(story: dict) -> dict:
    state = features.DONE if features.done(story) else story["state"]
    shown = {"state": state, "completed_at": story.get("completed_at")}
    return shown | ({"linear_state": story["state"]} if features.MERGED in story else {})


def _numbers(store: Store, story: dict, repo: str) -> list[int]:
    found = (PULL.match(a.get("url", "")) for a in store.attachments_of(story["id"]))
    return [int(m.group(2)) for m in found if m is not None and m.group(1).lower() == repo.lower()]


def _ours(pr: dict, branch: str, head: str) -> bool:
    return pr.get("state") == "MERGED" and pr.get("headRefName") == branch and pr.get("headRefOid") == head


def repo_of(story: dict, records: list[Record]) -> str:
    sign = _signed(story, records)
    return str(sign.data.get("repo") or "") if sign is not None else ""


# Only this story's pull request counts, and a merge once recorded at this head is never asked about again.
def find(
    store: Store, story: dict, records: list[Record], branch: str, runner: git.Runner, repo: str = ""
) -> dict | None:
    sign, repo = _signed(story, records), repo_of(story, records) or repo
    if sign is None or not repo or not branch or _held(story, records) is not None:
        return None
    head = signoff.signed_head(sign)
    for number in _numbers(store, story, repo):
        found = gh.pr_view(number, repo, runner)
        if _ours(found, branch, head):
            return found
    return next((pr for pr in gh.merged_prs(branch, repo, runner) if _ours(pr, branch, head)), None)


# An attachment is not a status: Linear's own rules may move the story once it sees the link.
def settle(store: Store, story: dict, pr: dict) -> None:
    ops.ensure_record(store, story["id"], record(story, pr, store.records(story["id"])))
    if all(a.get("url") != pr["url"] for a in store.attachments_of(story["id"])):
        store.attach(story["id"], pr["url"], f"Pull request #{pr['number']}", "merged", {})


# Once Linear reports the story completed, Linear governs it and the record is retired for good.
def retire(store: Store, story: dict) -> None:
    held = _held(story, store.records(story["id"]))
    if _type(story) == "completed" and held is not None and not held.data.get(RETIRED):
        retired = Record(KIND, story["id"], held.version, AUTHOR, held.data | {RETIRED: True})
        ops.ensure_record(store, story["id"], retired)


def _due(story: dict, records: list[Record], me: str) -> bool:
    unasked = _signed(story, records) is not None and _held(story, records) is None
    return not features.finished(story) and story["assignee"] == me and unasked


def _retiring(story: dict, records: list[Record], me: str) -> bool:
    held = _held(story, records)
    return story["assignee"] == me and _type(story) == "completed" and held is not None and not held.data.get(RETIRED)


def checks(held: list[features.Feature], me: str, clones: Mapping[str, Path]) -> list[SettleMerge | RetireMerge]:
    from deckhand.startable import clone_of
    from deckhand.steps.build import branch_of

    found: list[SettleMerge | RetireMerge] = []
    for feature in held:
        for story in feature.live:
            records, ref = feature.records.get(story["id"], []), story["identifier"]
            branch, clone = branch_of(records, story) or story.get("branch_name"), clone_of(story, clones)
            if _retiring(story, records, me):
                found.append(RetireMerge(f"retire:{ref}", story["id"], ref))
            elif _due(story, records, me) and branch and (repo_of(story, records) or clone is not None):
                found.append(SettleMerge(f"merged:{ref}", story["id"], ref, branch, clone))
    return found
