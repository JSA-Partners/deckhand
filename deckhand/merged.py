from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

from deckhand import features, gh, git, ops, signoff, versions
from deckhand.actions import SettleMerge
from deckhand.records import Record
from deckhand.store import Store

KIND = "merged"
AUTHOR = "agent:merge"
PULL = re.compile(r"^https://github\.com/[^/]+/[^/]+/pull/(\d+)$")


def record(story: str, pr: dict) -> Record:
    return Record(KIND, story, str(pr["number"]), AUTHOR, {"number": pr["number"], "url": pr["url"]})


# The story keeps Linear's state; the mark is what features.done and features.finished read.
def view(story: dict, records: list[Record]) -> dict:
    held = versions.held(records, KIND, story["id"])
    if held is None or story["state"] in features.FINISHED:
        return story
    return story | {features.MERGED: held.data["number"], "completed_at": story.get("completed_at") or held.at}


def drift(story: dict) -> str | None:
    if features.MERGED not in story:
        return None
    return f"{story['identifier']} merged on GitHub; Linear still shows {story['state']}, which is Linear's to move"


def number_of(store: Store, story: dict) -> int | None:
    for attachment in store.attachments_of(story["id"]):
        found = PULL.match(attachment.get("url", ""))
        if found:
            return int(found.group(1))
    return None


def find(store: Store, story: dict, branch: str | None, repo: str, runner: git.Runner) -> dict | None:
    number = number_of(store, story)
    if number is not None:
        return gh.merged_pr(repo, runner, number=number)
    return gh.merged_pr(repo, runner, branch=branch or "")


# An attachment is not a status: Linear's own rules may move the story once it sees the link.
def settle(store: Store, story: dict, pr: dict) -> None:
    ops.ensure_record(store, story["id"], record(story["id"], pr))
    if all(a.get("url") != pr["url"] for a in store.attachments_of(story["id"])):
        store.attach(story["id"], pr["url"], f"Pull request #{pr['number']}", "merged", {})


def _due(story: dict, records: list[Record], me: str) -> bool:
    signed = signoff.signed(records, story["id"]) is not None
    return not features.finished(story) and story["assignee"] == me and signed


def checks(held: list[features.Feature], me: str, clones: Mapping[str, Path]) -> list[SettleMerge]:
    from deckhand.startable import clone_of
    from deckhand.steps.build import branch_of

    found = []
    for feature in held:
        for story in feature.live:
            records = feature.records.get(story["id"], [])
            clone, branch = clone_of(story, clones), branch_of(records, story) or story.get("branch_name")
            if _due(story, records, me) and clone is not None and branch:
                ref = story["identifier"]
                found.append(SettleMerge(f"merged:{ref}", story["id"], ref, clone, branch))
    return found
