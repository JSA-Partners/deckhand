from __future__ import annotations

from dataclasses import dataclass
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
    review,
    review_gaps,
    sections,
    spec,
    versions,
)
from deckhand.features import Feature
from deckhand.records import Record, content_hash
from deckhand.store import Store

if TYPE_CHECKING:
    from deckhand.models import Skeletons

SECTIONS = ("Contract", "Examples", "Invariants", "Pre-mortem", "Facts")


def item_answer(records: list[Record], item: str, draft: str) -> str:
    answered = versions.answer(records, item, draft)
    if answered is not None:
        return answered
    return f"{draft} (not decided)" if draft else "(not decided)"


def chat(store: Store, feature: Feature) -> list[str]:
    said: dict[str, str] = {}
    for story in feature.live:
        records = feature.records.get(story["id"], [])
        for item, draft in versions.drafts(records).items():
            answered = versions.answer(records, item, draft)
            if answered is not None and item not in said:
                said[item] = f"{versions.item_text(records, item).name}: {answered}"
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
    lines = [*said.values(), stories, *contract_choices(store, feature)]
    contract = planning.document(store, feature, "Contract")
    links = (("Plan", feature.project.get("url")), ("Contract", contract.get("url") if contract else None))
    return lines + [f"{label}: {url}" for label, url in links if url]


# Contract tests are a repository's own choice, so a crossing without one is the person's call, never a gap.
def contract_choices(store: Store, feature: Feature, runner: git.Runner = git.run) -> list[str]:
    policy_of = contracts.local_policies(runner)
    found = dict.fromkeys(
        line for story in feature.live for line in contracts.untested(store, feature, story, policy_of)
    )
    return [f"{line}: approve without one, or add a story that sets one up first" for line in found]


def proof_lines(records: list[Record], story: str) -> list[str]:
    level = versions.tier(records, story)
    found = models.shown(records, story) if level is not None and level.level == models.LEVEL else []
    if not versions.algorithm(records, story):
        return found
    chosen = versions.lean(records, story)
    return [*found, {True: "proof: Lean", False: "proof: no Lean proof", None: "proof: Lean not decided"}[chosen]]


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


def _draft_gaps(feature: Feature, story: dict) -> list[tuple[str, str]]:
    from deckhand import drafts

    records = feature.records.get(story["id"], [])
    found = drafts.gaps(records, story["identifier"], features.needs_draft(feature, story))
    return [(queue.PLANNING, line) for line in found]


def _map_gaps(feature: Feature, story: dict, skeletons: Skeletons | None) -> list[tuple[str, str]]:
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
    typed = [(queue.PLANNING, line) for line in found]
    if versions.algorithm(records, story["id"]) and versions.lean(records, story["id"]) is None:
        typed.append((queue.ASKS, f"{ref}: whether to prove it in Lean is not decided"))
    return typed


def approval_gaps(store: Store, team: str, feature: Feature, captain: bool = False) -> list[str]:
    review = [gap.hand if captain else gap.person for gap in review_gap_list(store, feature)]
    return [*plain_gaps(store, team, feature), *review]


def plain_gaps(store: Store, team: str, feature: Feature) -> list[str]:
    return [line for _, line in _typed_gaps(store, team, feature)[0]]


@dataclass(frozen=True)
class Split:
    asking: list[str]
    planning: list[str]
    waits: list[str]
    covered: bool


# Every review gap left once the person's own finding and cap items are dropped is the captain's or a hand's work.
def split(store: Store, team: str, feature: Feature) -> Split:
    typed, waits = _typed_gaps(store, team, feature)
    review = review_gap_list(store, feature)
    shown = unasked(feature, review)
    planned = [line for state, line in typed if state == queue.PLANNING] + [gap.person for gap in shown]
    asking = [line for state, line in typed if state == queue.ASKS]
    return Split(asking, planned, waits, len(shown) < len(review))


def asking_gaps(store: Store, team: str, feature: Feature) -> list[str]:
    return split(store, team, feature).asking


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
    from deckhand import clock, models, timebox

    gaps = [
        (queue.PLANNING, f"the {name} section is not saved")
        for name in planning.SECTIONS
        if planning.section(store, feature, name) is None
    ] + [(queue.ASKS, line) for line in clock.gaps(store, team, feature)]
    keyed = sections.keyed_gaps(store, feature, timebox.stopped(timebox.held()))
    gaps += [(queue.WAITING if key else queue.PLANNING, line) for key, line in keyed]
    waits = _waits(keyed)
    live = feature.live
    if not live:
        return [*gaps, (queue.PLANNING, "the feature has no stories")], waits
    tier_three = any(models.tier_three(feature, story) for story in live)
    skeletons = models.skeletons(store, feature) if tier_three else None
    for story in live:
        gaps += _map_gaps(feature, story, skeletons) + _draft_gaps(feature, story)
        gaps += [(queue.ASKS, line) for line in _undecided_lines(feature, story)]
    firsts = {first["id"]: first for first in skeletons.first.values()} if skeletons is not None else {}
    gaps += [(queue.PLANNING, gap) for first in firsts.values() if (gap := models.union_gap(skeletons, feature, first))]
    return gaps + [(queue.ASKS, line) for line in _open_items(feature)], waits


def decision_gaps(feature: Feature) -> list[str]:
    if not feature.live:
        return []
    return [line for story in feature.live for line in _undecided_lines(feature, story)] + _open_items(feature)


# What a story added after the approval still needs before its hand starts, since no approval of the feature asks it.
def added_gaps(feature: Feature, story: dict) -> list[tuple[str, str]]:
    records = feature.records.get(story["id"], [])
    started = queue.last_start(records, queue.STORY_HAND) is not None
    if started or features.finished(story) or not versions.added(records):
        return []
    return _map_gaps(feature, story, None) + [(queue.ASKS, line) for line in _undecided_lines(feature, story)]


def _undecided_lines(feature: Feature, story: dict) -> list[str]:
    items = features.undecided(feature, story)
    return [f"{story['identifier']}: decision item {item} is not decided" for item in items]


def _open_items(feature: Feature) -> list[str]:
    live = feature.live
    items: dict[str, str] = {}
    settled: set[str] = set()
    for story in sorted(feature.stories, key=lambda s: s["id"]):
        records = feature.records.get(story["id"], [])
        drafts = {versions.item_subject(i): (i, d) for i, d in versions.drafts(records).items()}
        for record in records:
            if record.kind != "decision-item":
                continue
            items.setdefault(record.subject, str(record.data.get("item", record.subject)))
            drafted = drafts.get(record.subject)
            by_person = record.author.startswith(review.PERSON)
            if story in live and by_person and (drafted is None or versions.settles(record, *drafted)):
                settled.add(record.subject)
    return [f"decision item {items[subject]} is open" for subject in sorted(items) if subject not in settled]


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
    return found if found is not None else review_gaps.outcome(project, records)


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
