from __future__ import annotations

from deckhand import (
    approval,
    asks,
    chores,
    crew,
    dialogs,
    features,
    proof,
    queue,
    review,
    signoff,
    stalls,
    startable,
    timebox,
    versions,
)
from deckhand.decisions import Pin
from deckhand.records import Record
from deckhand.step import Refusal
from deckhand.store import Store, shared

ITEM_KINDS = {chores.AFTER: "N", asks.EDIT: "ID"}
STORY_ARGUMENT = ("decision-item", asks.ANSWER)


def _number(text: str) -> int:
    if not text.isdigit() or int(text) < 1:
        raise Refusal("--item takes an item number from 1")
    return int(text)


def _label(story: dict) -> str:
    return f"{story['identifier']} {story['title']}"


def _feature_records(feature: features.Feature) -> list[Record]:
    return [r for s in feature.live for r in feature.records.get(s["id"], [])]


def _feature_pin(feature: features.Feature, subject: str, version: str, detail: str) -> Pin:
    labels = [_label(s) for s in feature.live]
    return Pin(
        subject, version, [s["id"] for s in feature.live], detail, feature.project["name"], labels, stage="feature"
    )


def _finding_pin(store: Store, feature: features.Feature, ref: str, finding: str) -> Pin:
    project = feature.project["id"]
    if ref == project:
        records = _feature_records(feature)
        found = review.locate(records, finding)
        if found is None or not found[0].subject.startswith(f"{project}:feature:"):
            raise Refusal(f"{finding} is not a finding of the feature review of {features.describe(feature.project)}")
        return _feature_pin(feature, finding, found[0].version, "; ".join(queue.finding_lines(records, finding)))
    story = features.story(store, feature, ref)
    found = review.locate(feature.records.get(story["id"], []), finding)
    if found is None:
        raise Refusal(f"{finding} is not a finding of any review round on {story['identifier']}")
    round, _ = found
    detail = "; ".join(queue.finding_lines(feature.records.get(story["id"], []), finding))
    if round.subject.startswith(f"{project}:feature:"):
        return _feature_pin(feature, finding, round.version, detail)
    options = dialogs.FINDING_OPTIONS if review.cap_prefix(round.subject).rpartition(":")[2] == "branch" else []
    return Pin(finding, round.version, [story["id"]], detail, _label(story), [_label(story)], options)


def _capped(records: list[Record], prefix: str, what: str) -> tuple[str, str, str]:
    held, _ = review.counted(records, prefix)
    excused = review.excused(records, prefix)
    latest = review.last(held)
    since = review.proceeded(records, prefix)
    if latest is None or not review.at_cap(held, excused, since):
        raise Refusal(f"the {what} has not reached its cap with a P1 open")
    open_count = len(review.open_p1(latest, excused))
    at = review.reviewed(latest)[:12]
    detail = f"{review.p1_rounds(held, excused, since)} rounds left a P1 open, {open_count} P1 open at {at}"
    return review.cap_subject(latest), review.cap_version(latest), detail


def _cap_pin(store: Store, feature: features.Feature, ref: str, stage: str) -> Pin:
    if stage == "feature":
        if ref != feature.project["id"]:
            raise Refusal(f"{ref} is not the open feature; the open feature is {features.describe(feature.project)}")
        what = f"feature review of {feature.project['name']}"
        return _feature_pin(feature, *_capped(_feature_records(feature), f"{ref}:feature", what))
    story = features.story(store, feature, ref)
    records = feature.records.get(story["id"], [])
    subject, version, detail = _capped(records, f"{story['id']}:{stage}", f"{stage} review of {story['identifier']}")
    return Pin(subject, version, [story["id"]], detail, _label(story), [_label(story)])


def _signoff_pin(store: Store, feature: features.Feature, ref: str, head: str) -> Pin:
    story = features.story(store, feature, ref)
    records = feature.records.get(story["id"], [])
    approved = proof.approved(store, feature, story)
    missing = [gap.person for gap in signoff.gaps(records, story["id"], head, story["identifier"], approved)]
    version = signoff.version_at(records, story["id"], head)
    label = _label(story)
    if missing and version is None:
        raise Refusal(f"{story['identifier']} is not ready for sign-off: " + "; ".join(missing))
    if missing:
        detail = f"head {head}, not ready for sign-off"
        return Pin(story["id"], version, [story["id"]], detail, label, [label], [signoff.NOT_YET, signoff.BACK])
    return Pin(story["id"], version, [story["id"]], f"head {head}", label, [label])


def _tuicr_pin(store: Store, feature: features.Feature, ref: str, head: str) -> Pin:
    story = features.story(store, feature, ref)
    held = versions.held(feature.records.get(story["id"], []), signoff.TUICR, story["id"])
    if held is None or held.data.get("head") != head:
        raise Refusal(f"no tuicr review is built at {head} for {story['identifier']}")
    if not held.data.get("sha"):
        ref = story["identifier"]
        raise Refusal(f"no hunk of {ref} is selected for review at {head}, so tuicr has nothing to show")
    label = _label(story)
    return Pin(story["id"], held.data["sha"], [story["id"]], f"head {head}", label, [label])


def _second_pin(store: Store, feature: features.Feature, ref: str) -> Pin:
    story = features.story(store, feature, ref)
    records = feature.records.get(story["id"], [])
    held = signoff.signed(records, story["id"])
    head = signoff.signed_head(held) if held else ""
    approved = proof.approved(store, feature, story)
    if held is None or not signoff.current(records, story["id"], head, approved=approved):
        reason = (
            signoff.standing(records, story["id"], head, approved=approved) if held else "the person has not signed off"
        )
        raise Refusal(f"{story['identifier']} has no current sign-off to second: {reason}")
    label = _label(story)
    return Pin(story["id"], signoff.second_version(held), [story["id"]], f"head {head}", label, [label])


def _after_pin(store: Store, feature: features.Feature, ref: str, n: int) -> Pin:
    story = features.story(store, feature, ref)
    records = feature.records.get(story["id"], [])
    items = chores.after_items(records, story["id"])
    if n > len(items):
        raise Refusal(f"{story['identifier']} has no after-merge item {n}; it has {len(items)}")
    status, held = chores.after_status(records, story["id"], n, items[n - 1])
    if status != chores.FOR_PERSON or held is None:
        raise Refusal(f"item {n} of {story['identifier']} is not left for the person; it is {status}")
    label = _label(story)
    detail = f"item {n}, {items[n - 1]} ({held.data.get('why')})"
    return Pin(held.subject, held.version, [story["id"]], detail, label, [label])


def _find(records: list[Record], kind: str, subject: str, what: str, ref: str) -> Record:
    found = next((r for r in reversed(records) if r.kind == kind and r.subject == subject), None)
    if found is None:
        raise Refusal(f"no {what} on {ref}")
    return found


def _question_pin(store: Store, feature: features.Feature, ref: str, qid: str) -> Pin:
    story = features.story(store, feature, ref)
    records = feature.records.get(story["id"], [])
    held = _find(records, asks.QUESTION, f"{story['id']}:{qid}", f"question {qid}", story["identifier"])
    if asks.answer_of(records, qid, asks.ANSWER):
        raise Refusal(f"question {qid} on {story['identifier']} is already answered")
    detail = f"{held.data['question']} {held.data['why']}"
    label = _label(story)
    return Pin(qid, held.version, [story["id"]], detail, label, [label], held.data["options"])


def _edit_pin(store: Store, feature: features.Feature, ref: str, item: str) -> Pin:
    story = features.story(store, feature, ref)
    records = feature.records.get(story["id"], [])
    held = _find(records, asks.EDIT_REQUEST, f"{story['id']}:{item}", f"config edit {item}", story["identifier"])
    if asks.answer_of(records, item, asks.EDIT):
        raise Refusal(f"config edit {item} on {story['identifier']} is already settled")
    data = held.data
    detail = f"{data['path']}: {data['change']} ({data['why']})"
    label = _label(story)
    return Pin(item, held.version, [story["id"]], detail, label, [label])


def _stalled_pin(store: Store, feature: features.Feature, ref: str) -> Pin:
    story = features.story(store, feature, ref)
    records = feature.records.get(story["id"], [])
    launch = startable.launch_of(startable.kind(feature, story))
    start = queue.last_start(records, launch)
    if start is None:
        raise Refusal(f"{story['identifier']} has no hand started")
    if stalls.stall_answer(records, launch) is not None:
        raise Refusal(f"the stop of {story['identifier']}'s hand since it last started is already settled")
    detail = "its hand has written nothing since it last started. Restart it"
    return Pin(story["id"], start.at, [story["id"]], detail, story["identifier"], [story["identifier"]])


def _box_pin(store: Store, feature: features.Feature, key: str) -> Pin:
    timebox.unanswered(store, feature, key)
    body = timebox.held().get(key)
    if body is None:
        raise Refusal(f"no time box is recorded for spike {key}")
    if body.get("stopped"):
        raise Refusal(f"spike {key} is already stopped")
    return Pin(key, f"{key}:{body['boxes']}", [], "", f"spike {key}", [])


# Checked before any feature is read, so a malformed call never falls back to guessing one.
def check_arguments(kind: str, stories: list[str]) -> None:
    if kind not in dialogs.KINDS:
        raise Refusal(f"unknown decision kind {kind!r}, one of: {', '.join(dialogs.KINDS)}")
    if kind not in STORY_ARGUMENT and stories:
        raise Refusal(f"--story applies only to {' and '.join(STORY_ARGUMENT)}; every other kind finds its own stories")
    if kind == asks.ANSWER and len(stories) != 1:
        raise Refusal("question needs exactly one --story")
    if kind == "decision-item" and not stories:
        raise Refusal("decision-item needs at least one --story")


def pin(
    store: Store,
    team: str,
    feature: features.Feature,
    kind: str,
    subject: str,
    stories: list[str],
    finding: str = "",
    item: str | None = None,
    stage: str = "",
    head: str = "",
) -> Pin:
    check_arguments(kind, stories)
    if (kind == "finding") != bool(finding):
        raise Refusal("finding needs --finding ID, and --finding applies only to finding")
    if kind in ITEM_KINDS and item is None:
        raise Refusal(f"{kind} needs --item {ITEM_KINDS[kind]}")
    if kind not in ITEM_KINDS and item is not None:
        raise Refusal(f"--item applies only to {', '.join(ITEM_KINDS)}")
    if stage and kind != review.CAP_DECISION:
        raise Refusal("--stage applies only to review-cap")
    if kind == review.CAP_DECISION:
        if stage not in ("", "plan", "branch", "feature"):
            raise Refusal("--stage takes plan, branch or feature")
        return _cap_pin(store, feature, subject, stage or "plan")
    if kind in (signoff.KIND, signoff.IN_TUICR) and not head:
        raise Refusal(f"{kind} needs the head of the story's worktree")
    if kind == signoff.KIND:
        return _signoff_pin(store, feature, subject, head)
    if kind == signoff.IN_TUICR:
        return _tuicr_pin(store, feature, subject, head)
    if kind == timebox.KIND:
        return _box_pin(store, feature, subject)
    if kind == signoff.SECOND:
        return _second_pin(store, feature, subject)
    if kind == chores.AFTER:
        return _after_pin(store, feature, subject, _number(item or ""))
    if kind == "finding":
        return _finding_pin(store, feature, subject, finding)
    if kind == asks.EDIT:
        return _edit_pin(store, feature, subject, item or "")
    if kind == stalls.STALLED:
        return _stalled_pin(store, feature, subject)
    if kind == asks.ANSWER:
        return _question_pin(store, feature, stories[0], subject)
    if kind == "decision-item":
        held = [features.story(store, feature, ref) for ref in stories]
        found = {versions.drafts(feature.records.get(s["id"], [])).get(subject) for s in held}
        if len(found) != 1 or None in found:
            raise Refusal(f"{subject!r} is not a decision item of the story map with one draft for every --story")
        draft = found.pop() or ""
        ids, labels = [s["id"] for s in held], [_label(s) for s in held]
        version = versions.item_version(subject, draft)
        about_customers = all(subject in versions.customer_items(feature.records.get(s["id"], [])) for s in held)
        options = dialogs.CUSTOMER_OPTIONS if about_customers else []
        return Pin(versions.item_subject(subject), version, ids, subject, "", labels, options, draft=draft)
    if kind in versions.STORY_KINDS:
        story = features.story(store, feature, subject)
        if kind == "lean" and not versions.algorithm(feature.records.get(story["id"], []), story["id"]):
            raise Refusal(f"{story['identifier']} is not marked algorithm in the story map")
        version = versions.version_for(store, feature, kind, story["id"])
        return Pin(story["id"], version, [story["id"]], "", _label(story), [_label(story)])
    project = feature.project["id"]
    if subject != project:
        raise Refusal(f"{subject} is not the open feature; the open feature is {features.describe(feature.project)}")
    if kind == features.APPROVAL:
        gaps = approval.approval_gaps(store, team, feature)
        if gaps:
            raise Refusal("the feature is not ready for approval: " + "; ".join(gaps[:3]))
    live = feature.live
    if not live:
        raise Refusal(f"{features.describe(feature.project)} has no stories to hold the decision")
    if kind in shared.FEATURE_KINDS:
        first = features.anchor(store, feature)
        live = [first, *(s for s in live if s["id"] != first["id"])]
    version = versions.version_for(store, feature, kind, project)
    return Pin(project, version, [s["id"] for s in live], "", feature.project["name"], [_label(s) for s in live])


def join_pin(store: Store, feature: features.Feature, me: str) -> Pin:
    name = features.describe(feature.project)
    approval = feature.approval
    if features.phase(feature) is not features.Phase.BUILDING or approval is None:
        raise Refusal(f"{name} is {features.phase(feature).value}, so it has no crew to join yet")
    if crew.crews(feature, me):
        raise Refusal(f"{me} already crews {name}")
    first = features.anchor(store, feature)
    live = [first, *(s for s in feature.live if s["id"] != first["id"])]
    ids, labels = [s["id"] for s in live], [_label(s) for s in live]
    return Pin(crew.subject(feature, me), approval.version, ids, "", feature.project["name"], labels)
