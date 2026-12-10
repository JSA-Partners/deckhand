from __future__ import annotations

from collections.abc import Callable
from typing import Any

from deckhand import (
    answers,
    approval,
    asks,
    chores,
    crew,
    dialogs,
    features,
    fleet,
    launch,
    proof,
    queue,
    reminder,
    review,
    review_gaps,
    signoff,
    spikes,
    stalls,
    startable,
    timebox,
    versions,
    wording,
)
from deckhand.decisions import Pin
from deckhand.records import Record
from deckhand.step import Refusal
from deckhand.store import Store, shared
from deckhand.store.local import default_path
from deckhand.store.state import LocalState

CUSTOMER = "this is about customer data, so nothing is drafted; answer in your own words"
ITEM_KINDS = {chores.AFTER: "N", asks.EDIT: "ID"}
STORY_ARGUMENT = ("decision-item", asks.ANSWER)
CLIPBOARD = "The tuicr line for {key} is on your clipboard; paste it in a terminal tab."
NOTHING_TO_CHANGE = "tuicr and chat left nothing to change."


def _number(text: str) -> int:
    if not text.isdigit() or int(text) < 1:
        raise Refusal("--item takes an item number from 1")
    return int(text)


def _label(story: dict) -> str:
    return f"{story['identifier']} {story['title']}"


def _feature_records(feature: features.Feature) -> list[Record]:
    return [r for s in feature.live for r in feature.records.get(s["id"], [])]


def _feature_pin(feature: features.Feature, subject: str, version: str, **found: Any) -> Pin:
    labels, name = [_label(s) for s in feature.live], feature.project["name"]
    stories = [s["id"] for s in feature.live]
    return Pin(subject, version, stories, label=name, story_labels=labels, stage="feature", key=name, **found)


def _story_pin(story: dict, subject: str, version: str, **found: Any) -> Pin:
    label = _label(story)
    return Pin(subject, version, [story["id"]], label=label, story_labels=[label], key=story["identifier"], **found)


def _finding_fields(records: list[Record], item: dict, finding: str) -> dict:
    place = wording.where(item)
    chat = [str(item.get("summary", "")), place]
    if item.get("changes_delivery"):
        chat.append(review_gaps.delivery_line(item))
    proposal = asks.proposed(records, finding)
    titles = [proposal.data.get("title") if proposal else "", (item.get("settle") or {}).get("title")]
    found: dict = {"name": str(next(filter(None, titles), item.get("summary", ""))), "detail": place, "chat": chat}
    if proposal is None:
        return found
    chat.append(asks.proposal_line(proposal, queue.of_feature(records, finding)))
    shown = dialogs.FIX if asks.proposed_answer(proposal) == review.ACCEPT else dialogs.LEAVE
    return found | {"recommended": shown, "reason": str(proposal.data.get("reason", ""))}


def _finding_pin(store: Store, feature: features.Feature, ref: str, finding: str) -> Pin:
    project = feature.project["id"]
    if ref == project:
        records = _feature_records(feature)
        found = review.locate(records, finding)
        if found is None or not found[0].subject.startswith(f"{project}:feature:"):
            raise Refusal(f"{finding} is not a finding of the feature review of {features.describe(feature.project)}")
        return _feature_pin(feature, finding, found[0].version, **_finding_fields(records, found[1], finding))
    story = features.story(store, feature, ref)
    records = feature.records.get(story["id"], [])
    found = review.locate(records, finding)
    if found is None:
        raise Refusal(f"{finding} is not a finding of any review round on {story['identifier']}")
    round, item = found
    fields = _finding_fields(records, item, finding)
    if round.subject.startswith(f"{project}:feature:"):
        return _feature_pin(feature, finding, round.version, **fields)
    return _story_pin(story, finding, round.version, **fields)


def _capped(records: list[Record], prefix: str, what: str) -> tuple[str, str, str]:
    held, _ = review.counted(records, prefix)
    excused = review.excused(records, prefix)
    latest = review.last(held)
    since = review.proceeded(records, prefix)
    if latest is None or not review.at_cap(held, excused, since):
        raise Refusal(f"the {what} has not reached its cap with a P1 open")
    open_count = len(review.open_p1(latest, excused))
    at = review.reviewed(latest)[:12]
    detail = f"{review.p1_rounds(held, excused, since)} rounds left a P1 open; {open_count} P1 open at {at}"
    return review.cap_subject(latest), review.cap_version(latest), detail


def _cap_pin(store: Store, feature: features.Feature, ref: str, stage: str) -> Pin:
    if stage == "feature":
        if ref != feature.project["id"]:
            raise Refusal(f"{ref} is not the open feature; the open feature is {features.describe(feature.project)}")
        what = f"feature review of {feature.project['name']}"
        subject, version, detail = _capped(_feature_records(feature), f"{ref}:feature", what)
        return _feature_pin(feature, subject, version, chat=[detail])
    story = features.story(store, feature, ref)
    records = feature.records.get(story["id"], [])
    subject, version, detail = _capped(records, f"{story['id']}:{stage}", f"{stage} review of {story['identifier']}")
    return _story_pin(story, subject, version, chat=[detail])


def _reminded(store: Store, feature: features.Feature, story: dict, head: str, link: str) -> list[str]:
    return reminder.chat(store, feature, story, feature.records.get(story["id"], []), head, link)


# A change the person asked for holds sign-off until its hand's next version.
def _held_for_change(held: Record | None, version: str | None, key: str) -> None:
    if held is not None and held.version == version and held.data.get("answer") == signoff.NOT_YET:
        if held.data.get("note"):
            raise Refusal(f"{key} waits on a change you asked for; sign-off is asked again at its new head")


def _signoff_pin(store: Store, feature: features.Feature, ref: str, head: str, link: str) -> Pin:
    story = features.story(store, feature, ref)
    records = feature.records.get(story["id"], [])
    approved = proof.approved(store, feature, story)
    missing = [gap.person for gap in signoff.gaps(records, story["id"], head, story["identifier"], approved)]
    version = signoff.version_at(records, story["id"], head)
    _held_for_change(signoff.signed(records, story["id"]), version, story["identifier"])
    if missing and version is None:
        raise Refusal(f"{story['identifier']} is not ready for sign-off: " + "; ".join(missing))
    if missing:
        chat = [f"head {head} is not ready for sign-off: " + "; ".join(missing)]
        return _story_pin(story, story["id"], version, chat=chat, options=[signoff.NOT_YET, signoff.BACK])
    built = versions.held(records, signoff.TUICR, story["id"])
    reviewed = built is not None and built.data.get("head") == head and built.data.get("sha")
    chat = [NOTHING_TO_CHANGE] if reviewed else _reminded(store, feature, story, head, link)
    return _story_pin(story, story["id"], version, chat=chat)


def _tuicr_pin(store: Store, feature: features.Feature, ref: str, head: str, link: str) -> Pin:
    story = features.story(store, feature, ref)
    held = versions.held(feature.records.get(story["id"], []), signoff.TUICR, story["id"])
    if held is None or held.data.get("head") != head:
        raise Refusal(f"no tuicr review is built at {head} for {story['identifier']}")
    if not held.data.get("sha"):
        ref = story["identifier"]
        raise Refusal(f"no hunk of {ref} is selected for review at {head}, so tuicr has nothing to show")
    chat = [*_reminded(store, feature, story, head, link), CLIPBOARD.format(key=story["identifier"])]
    return _story_pin(story, story["id"], held.data["sha"], chat=chat)


def _second_pin(store: Store, feature: features.Feature, ref: str, link: str) -> Pin:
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
    version = signoff.second_version(held)
    _held_for_change(versions.held(records, signoff.SECOND, story["id"]), version, story["identifier"])
    return _story_pin(story, story["id"], version, chat=_reminded(store, feature, story, head, link))


def _after_pin(store: Store, feature: features.Feature, ref: str, n: int) -> Pin:
    story = features.story(store, feature, ref)
    records = feature.records.get(story["id"], [])
    items = chores.after_items(records, story["id"])
    if n > len(items):
        raise Refusal(f"{story['identifier']} has no after-merge item {n}; it has {len(items)}")
    status, held = chores.after_status(records, story["id"], n, items[n - 1])
    if status != chores.FOR_PERSON or held is None:
        raise Refusal(f"item {n} of {story['identifier']} is not left for the person; it is {status}")
    chat = [f"item {n}: {items[n - 1]}", f"why: {held.data.get('why')}"]
    return _story_pin(story, held.subject, held.version, chat=chat)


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
    data = held.data
    return _story_pin(story, qid, held.version, name=data["question"], chat=[data["why"]], options=data["options"])


def _edit_pin(store: Store, feature: features.Feature, ref: str, item: str) -> Pin:
    story = features.story(store, feature, ref)
    records = feature.records.get(story["id"], [])
    held = _find(records, asks.EDIT_REQUEST, f"{story['id']}:{item}", f"config edit {item}", story["identifier"])
    if asks.answer_of(records, item, asks.EDIT):
        raise Refusal(f"config edit {item} on {story['identifier']} is already settled")
    data = held.data
    return _story_pin(story, item, held.version, chat=[f"{data['path']}: {data['change']}", f"why: {data['why']}"])


def _stalled_pin(store: Store, feature: features.Feature, ref: str) -> Pin:
    story = features.story(store, feature, ref)
    records = feature.records.get(story["id"], [])
    launch = startable.launch_of(startable.kind(feature, story))
    start = queue.last_start(records, launch)
    if start is None:
        raise Refusal(f"{story['identifier']} has no hand started")
    if stalls.stall_answer(records, launch) is not None:
        raise Refusal(f"the stop of {story['identifier']}'s hand since it last started is already settled")
    chat = [f"the hand of {story['identifier']} has written nothing since it last started"]
    return _story_pin(story, story["id"], start.at, chat=chat)


def _box_pin(store: Store, feature: features.Feature, key: str) -> Pin:
    timebox.unanswered(store, feature, key)
    body = timebox.held().get(key)
    if body is None:
        raise Refusal(f"no time box is recorded for spike {key}")
    if body.get("stopped"):
        raise Refusal(f"spike {key} is already stopped")
    asked = spikes.asked(answers.state_dir(), key)
    return Pin(
        key, f"{key}:{body['boxes']}", [], label=f"spike {key}", name=spikes.UNNAMED, chat=[asked] if asked else []
    )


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
    link: str = "",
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
        return _signoff_pin(store, feature, subject, head, link)
    if kind == signoff.IN_TUICR:
        return _tuicr_pin(store, feature, subject, head, link)
    if kind == timebox.KIND:
        return _box_pin(store, feature, subject)
    if kind == signoff.SECOND:
        return _second_pin(store, feature, subject, link)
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
        chat = [subject, CUSTOMER if about_customers else f"draft: {draft}"]
        subject_id = versions.item_subject(subject)
        asked = subject if about_customers else f"{subject}: {draft}"
        return Pin(subject_id, version, ids, subject, "", labels, options, draft, name=asked, chat=chat)
    if kind in versions.STORY_KINDS:
        story = features.story(store, feature, subject)
        if kind == "lean" and not versions.algorithm(feature.records.get(story["id"], []), story["id"]):
            raise Refusal(f"{story['identifier']} is not marked algorithm in the story map")
        version = versions.version_for(store, feature, kind, story["id"])
        return _story_pin(story, story["id"], version)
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
    name, ids, labels = feature.project["name"], [s["id"] for s in live], [_label(s) for s in live]
    detail = ""
    if kind == features.APPROVAL:
        repos = sorted({r for s in live for r in versions.repositories(store, s)})
        detail = wording.stories_line(len(live), repos)
    return Pin(project, version, ids, detail, name, labels, key=name)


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
    name = feature.project["name"]
    return Pin(crew.subject(feature, me), approval.version, ids, label=name, story_labels=labels, key=name)


def _gap_line(tool: object, command: object) -> str:
    if not tool:
        return ""
    return f"{tool}: {command}" if command else str(tool)


def prompt_pin(short: str, usage: str, story_gap: Callable[[str], Record | None]) -> Pin:
    with LocalState(default_path()) as rows:
        hand = next((row for row in rows.hands().values() if row.short == short), None)
        spiked = hand is not None and hand.kind == launch.SPIKE
        held = (rows.get(f"spike-gap:{hand.ref}") or [{}])[-1] if hand is not None and spiked else {}
    if hand is None:
        raise Refusal(f"no hand runs as session {short}; {usage}")
    found = held if spiked else (story_gap(hand.ref) or Record("", "", "", "", {})).data
    chat = [line for line in (_gap_line(found.get("tool"), found.get("command")), f"claude attach {short}") if line]
    shown = {"name": spikes.UNNAMED} if spiked else {"key": hand.ref}
    return Pin(hand.name, short, [], "", hand.ref, [hand.ref], chat=chat, **shown)


def stalled_spike(key: str) -> Pin:
    with LocalState(default_path()) as rows:
        row = rows.hands().get(fleet.spike_name(key))
    if row is None:
        raise Refusal(f"no hand runs spike {key}")
    return stalls.spike_pin(key, row, spikes.asked(answers.state_dir(), key))
