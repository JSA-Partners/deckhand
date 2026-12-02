from __future__ import annotations

import re

from deckhand import claims, features, gh, git, ops, signoff, standing, versions
from deckhand.actions import SettleMerge
from deckhand.records import Record
from deckhand.store import Store

KIND = "merged"
AUTHOR = "agent:merge"
PULL = re.compile(r"^https://github\.com/([^/]+/[^/]+)/pull/(\d+)$")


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


# A record counts in its tenure, at the signed head, and while Linear shows the state it was written against.
def view(story: dict, records: list[Record]) -> dict:
    held = None if story["state"] in features.FINISHED else _held(story, records)
    if held is None or held.data.get("linear_state") != story["state"]:
        return story
    return story | {features.MERGED: held.data["number"], "completed_at": story.get("completed_at") or held.at}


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


# Only this story's pull request counts, and a merge once recorded at this head is never asked about again.
def find(
    store: Store, story: dict, records: list[Record], branch: str, runner: git.Runner, repo: str = ""
) -> dict | None:
    sign = _signed(story, records)
    repo = str(sign.data.get("repo") or repo) if sign is not None else ""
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


def _due(story: dict, records: list[Record], me: str) -> bool:
    unasked = _signed(story, records) is not None and _held(story, records) is None
    return not features.finished(story) and story["assignee"] == me and unasked


def checks(held: list[features.Feature], me: str) -> list[SettleMerge]:
    from deckhand.steps.build import branch_of

    found = []
    for feature in held:
        for story in feature.live:
            records = feature.records.get(story["id"], [])
            branch = branch_of(records, story) or story.get("branch_name")
            if _due(story, records, me) and branch:
                ref = story["identifier"]
                found.append(SettleMerge(f"merged:{ref}", story["id"], ref, branch))
    return found
