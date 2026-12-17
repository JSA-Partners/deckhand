from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from itertools import zip_longest
from typing import TYPE_CHECKING

from deckhand import (
    contracts,
    features,
    git,
    models,
    ops,
    order,
    planning,
    queue,
    review_gaps,
    sections,
    spec,
    tiers,
    versions,
    wording,
)
from deckhand.features import Feature
from deckhand.records import Record, content_hash
from deckhand.screen import act, kept
from deckhand.store import Store

if TYPE_CHECKING:
    from deckhand.models import Skeletons
    from deckhand.policy import Policy

SECTIONS = ("Contract", "Examples", "Invariants", "Pre-mortem", "Facts")
UNANSWERED = "{ref}: {item} has no answer; ask the person in chat and save what they say as its draft"


YOURS = "Confirm each of these answers about customer data is yours:"
CHOSEN = "Chosen in planning:"
CHOICES = 5
REVIEWED = "Changed by the review:"
LEFT = "Left as written by the feature review: {count} ({titles})"
NO_LEAN_TOOL = (
    "{label} sets no tier_tools.4, so its checks will refuse: add the tool, or save the map again without algorithm"
)


def item_answer(records: list[Record], item: str, draft: str) -> str:
    return versions.answer(records, item, draft) or "(not answered)"


# Each story gives its first decisions in turn, so a story with many never crowds out the others.
def _answers(feature: Feature) -> list[str]:
    own: dict[str, None] = {}
    asked: list[list[tuple[str, str]]] = []
    for story in feature.live:
        chosen: list[tuple[str, str]] = []
        records = feature.records.get(story["id"], [])
        customer = versions.customer_items(records)
        for item, draft in versions.drafts(records).items():
            answered = versions.answer(records, item, draft)
            if answered is not None:
                if item in customer:
                    own[f"{item}: {answered}"] = None
                else:
                    chosen.append((item, answered))
        asked.append(chosen)
    turns = dict.fromkeys(pair for turn in zip_longest(*asked) for pair in turn if pair is not None)
    rest = [(item, answer) for item, answer in turns if f"{item}: {answer}" not in own]
    said = [f"{wording.plain(item)}: {wording.brief(answer)}" for item, answer in rest[:CHOICES]]
    cut = sum(wording.brief(answer) != " ".join(answer.split()) for _, answer in rest[:CHOICES])
    whole = f"deckhand plan context approval --project {feature.project['id']}"
    said += wording.left_out([(len(rest) - CHOICES, "more decision")], cut, whole)
    return (kept([YOURS, *own]) if own else []) + ([CHOSEN, *said] if said else [])


def _review_changes(feature: Feature) -> list[str]:
    marks = {review_gaps.LEFT: " (left as it was)", review_gaps.OWED: " (not made yet)"}
    found = [f"- {c.title}: {c.reason}{marks.get(c.state, '')}" for c in review_outcome(feature).changed]
    records = [r for s in feature.live for r in feature.records.get(s["id"], [])]
    prefix = f"{feature.project['id']}:feature"
    more = review_gaps.others(records, prefix)
    counted = [f"- {more} {'more ' if found else ''}accepted, not a change to what is built"] if more else []
    left = review_gaps.left_as_written(records, prefix)
    count = f"{len(left)} finding{'' if len(left) == 1 else 's'}"
    lines = [*act([REVIEWED]), *kept(found), *act(counted)] if found or counted else []
    return lines + (kept([LEFT.format(count=count, titles="; ".join(left))]) if left else [])


def chat(store: Store, feature: Feature) -> list[str]:
    counts: dict[str, int] = {}
    for story in feature.live:
        for repo in versions.repositories(store, story):
            counts[repo] = counts.get(repo, 0) + 1
    total = len(feature.live)
    stories = f"{total} {'story' if total == 1 else 'stories'}"
    if len(counts) == 1:
        stories += f" in {next(iter(counts))}"
    elif counts:
        stories += ": " + ", ".join(f"{n} in {repo}" for repo, n in sorted(counts.items()))
    lines = [
        *_answers(feature),
        *_review_changes(feature),
        *kept([stories]),
        *act([*lean_lines(store, feature), *contract_choices(store, feature)]),
    ]
    contract = planning.document(store, feature, "Contract")
    links = (
        ("Target", feature.project.get("target_date")),
        ("Plan", feature.project.get("url")),
        ("Contract", contract.get("url") if contract else None),
    )
    return lines + kept([f"{label}: {url}" for label, url in links if url])


# Contract tests are a repository's own choice, so a crossing without one is the person's call, never a gap.
def contract_choices(store: Store, feature: Feature, runner: git.Runner = git.run) -> list[str]:
    policy_of = contracts.local_policies(runner)
    found = dict.fromkeys(
        line for story in feature.live for line in contracts.untested(store, feature, story, policy_of)
    )
    return [f"{line}: approve without one, or add a story that sets one up first" for line in found]


def lean_lines(store: Store, feature: Feature, runner: git.Runner = git.run) -> list[str]:
    policy_of = contracts.local_policies(runner)
    found = []
    for story in feature.live:
        if not versions.lean(feature.records.get(story["id"], []), story["id"]):
            continue
        found.append(lean_line(story["identifier"], versions.repositories(store, story), policy_of))
    return found


def lean_line(ref: str, labels: list[str], policy_of: Callable[[str], Policy | None]) -> str:
    held = {label: policy_of(label) for label in labels}
    bare = [label for label, policy in held.items() if policy and not policy.tier_tools.get(tiers.LEAN)]
    return "; ".join([f"{ref} needs a Lean proof", *(NO_LEAN_TOOL.format(label=label) for label in bare)])


def proof_lines(records: list[Record], story: str) -> list[str]:
    level = versions.tier(records, story)
    found = models.shown(records, story) if level is not None and level.level == models.LEVEL else []
    chosen = versions.lean(records, story)
    return found if chosen is None else [*found, "proof: Lean" if chosen else "proof: no Lean proof"]


def _listed(name: str, lines: list[str]) -> str:
    return f"{name}:\n" + "".join(f"{line}\n" for line in lines) if lines else f"{name}: none\n"


def _story(store: Store, feature: Feature, story: dict) -> str:
    records = feature.records.get(story["id"], [])
    ids = versions.blockers(store, feature, story)
    blockers = [s["identifier"] for s in feature.live if s["id"] in ids]
    repositories = versions.repositories(store, story)
    level = versions.tier(records, story["id"])
    items = [f"- {item}: {item_answer(records, item, draft)}" for item, draft in versions.drafts(records).items()]
    chart = versions.chart(records, story["id"]).strip()
    head = [
        f"## {story['identifier']} {story['title']}",
        f"repository: {', '.join(repositories) or 'none'}",
        f"depends on: {', '.join(blockers) or 'none'}",
        f"tier: {level.label if level else 'not given'}",
        *proof_lines(records, story["id"]),
        "",
        (story["description"] or "").strip() or "no description",
        "",
    ]
    kinds = {r.kind for r in records}
    tail = "draft: saved, not taken\n" if queue.DRAFT in kinds and not kinds & set(queue.TAKEN_KINDS) else ""
    tail += _listed("decisions", items)
    tail += f"state chart:\n{chart}\n" if chart else "state chart: none\n"
    tail += _listed("after merge", [f"- {item}" for item in versions.after_merge(records)])
    return "\n".join(head) + "\n" + tail


def screen(store: Store, feature: Feature) -> str:
    edges = order.edges(store, feature)
    stories, _ = order.build_order(feature.live, edges)
    shown = [spec.planning_text(store, feature, SECTIONS), "# Story map\n"]
    shown += [_story(store, feature, s) for s in stories]
    return "\n".join(spec.plain(part) for part in shown)


def _draft_gaps(feature: Feature, story: dict) -> list[str]:
    from deckhand import drafts

    records = feature.records.get(story["id"], [])
    return drafts.gaps(records, story["identifier"], features.needs_draft(feature, story))


def _map_gaps(feature: Feature, story: dict, skeletons: Skeletons | None) -> list[str]:
    from deckhand import models

    records, ref = feature.records.get(story["id"], []), story["identifier"]
    level = versions.tier(records, story["id"])
    if level is None:
        found = [f"{ref}: the story map gives no tier; save the map again"]
    elif level.level in features.STATE_CHART_TIERS and not versions.chart(records, story["id"]).strip():
        found = [f"{ref}: tier {level.level} needs a state chart in the story map"]
    else:
        found = []
    model = models.gap(records, story) if level is not None and level.level == models.LEVEL else None
    found += [model] if model else []
    edge = models.skeleton_gap(skeletons, feature, story) if skeletons is not None else None
    found += [edge] if edge else []
    return found


def approval_gaps(store: Store, team: str, feature: Feature, captain: bool = False) -> list[str]:
    review = [gap.hand if captain else gap.person for gap in review_gap_list(store, feature)]
    return [*plain_gaps(store, team, feature), *review]


def plain_gaps(store: Store, team: str, feature: Feature) -> list[str]:
    return [line for _, line in _typed_gaps(store, team, feature)[0]]


@dataclass(frozen=True)
class Split:
    asks: list[str]
    planning: list[str]
    waits: list[str]
    covered: bool


# Every review gap left once the person's own finding and cap items are dropped is the captain's or a hand's work.
def split(store: Store, team: str, feature: Feature) -> Split:
    typed, waits = _typed_gaps(store, team, feature)
    review = review_gap_list(store, feature)
    shown = unasked(feature, review)
    planned = [line for state, line in typed if state == queue.PLANNING] + [gap.person for gap in shown]
    asks = [line for state, line in typed if state == queue.ASKS]
    return Split(asks, planned, waits, len(shown) < len(review))


def spike_waits(store: Store, feature: Feature) -> list[str]:
    from deckhand import timebox

    return _waits(sections.keyed_gaps(store, feature, timebox.stopped(timebox.held())))


def _waits(keyed: list[tuple[str, str]]) -> list[str]:
    return list(dict.fromkeys(key for key, _ in keyed if key))


def unasked(feature: Feature, gaps: list[review_gaps.Gap]) -> list[review_gaps.Gap]:
    held = review_outcome(feature)
    p1 = {p.id for p in held.p1 if p.proposed or held.capped}
    delivery = {d.id for d in held.delivery if d.proposed}
    return [g for g in gaps if g.id not in (p1 if g.kind == review_gaps.P1_KIND else delivery)]


def _typed_gaps(store: Store, team: str, feature: Feature) -> tuple[list[tuple[str, str]], list[str]]:
    from deckhand import models, timebox

    gaps = [
        (queue.PLANNING, f"the {name} section is not saved")
        for name in planning.SECTIONS
        if planning.section(store, feature, name) is None
    ]
    keyed = sections.keyed_gaps(store, feature, timebox.stopped(timebox.held()))
    gaps += [(queue.WAITING if key else queue.PLANNING, line) for key, line in keyed]
    waits = _waits(keyed)
    live = feature.live
    if not live:
        return [*gaps, (queue.PLANNING, "the feature has no stories")], waits
    tier_three = any(models.tier_three(feature, story) for story in live)
    skeletons = models.skeletons(store, feature) if tier_three else None
    for story in live:
        planned = _map_gaps(feature, story, skeletons) + _draft_gaps(feature, story)
        gaps += [(queue.PLANNING, line) for line in planned] + _unanswered(feature, story)
    firsts = {first["id"]: first for first in skeletons.first.values()} if skeletons is not None else {}
    gaps += [(queue.PLANNING, gap) for first in firsts.values() if (gap := models.union_gap(skeletons, feature, first))]
    return gaps, waits


def _unanswered(feature: Feature, story: dict) -> list[tuple[str, str]]:
    ref = story["identifier"]
    return [(queue.ASKS, UNANSWERED.format(ref=ref, item=item)) for item in features.undecided(feature, story)]


# What a story added after the approval still needs before its hand starts, since no approval of the feature asks it.
def added_gaps(feature: Feature, story: dict) -> list[tuple[str, str]]:
    records = feature.records.get(story["id"], [])
    started = queue.last_start(records, queue.STORY_HAND) is not None
    if started or features.finished(story) or not versions.added(records):
        return []
    return [(queue.PLANNING, line) for line in _map_gaps(feature, story, None)] + _unanswered(feature, story)


def review_gap_list(store: Store, feature: Feature) -> list[review_gaps.Gap]:
    if not feature.live:
        return []
    text = review_text(store, feature)
    at = content_hash(text) if text is not None else ""
    return review_gaps.outcome_gaps(review_outcome(feature), at, feature.project["id"])


# The planner's machine shares what its feature review rounds hold, so every machine reads that first.
def review_outcome(feature: Feature) -> review_gaps.Outcome:
    project = feature.project["id"]
    held = feature.shared.get((review_gaps.KIND, project))
    found = review_gaps.Outcome.read(held.data) if held is not None else None
    records = [r for s in feature.live for r in feature.records.get(s["id"], [])]
    local = review_gaps.outcome(project, records)
    if found is None:
        return local
    # An outcome shared before it named its changes takes them from the rounds, where this machine holds them.
    return replace(found, changed=local.changed) if local.reviewed == found.reviewed else found


def share_review(store: Store, feature: Feature, records: list[Record]) -> None:
    ops.ensure_record(store, features.anchor(store, feature)["id"], review_gaps.shared(feature.project["id"], records))


def review_text(store: Store, feature: Feature) -> str | None:
    contract = planning.section(store, feature, "Contract")
    if contract is None:
        return None
    parts = ["# Contract", contract]
    for story in sorted(feature.live, key=lambda s: s["id"]):
        parts += [f"# {story['identifier']} {story['title']}", story["description"] or ""]
    return "\n\n".join(parts) + "\n"
