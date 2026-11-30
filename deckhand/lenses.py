from __future__ import annotations

from pathlib import Path

from deckhand import answers, git
from deckhand.policy import NOT_ON_ORIGIN, STAGES, Policy, at_origin
from deckhand.records import content_hash
from deckhand.step import Refusal
from deckhand.tiers import Tier

CHAOS_LEVEL = 3
OWN = Path(__file__).resolve().parent.parent / "skills" / "story" / "lenses"
PROJECT = ".claude/deckhand/lenses"

PLAN = ("contract", "correctness", "red-team", "tests", "input-shape")
BRANCH = ("correctness", "tests", "idiomatic", "sibling-form")


def lenses_for(stage: str, tier: Tier, policy: Policy) -> list[str]:
    if stage not in STAGES:
        raise Refusal(f"the review stage {stage!r} is not plan or branch")
    if stage == "plan":
        found = list(PLAN)
        if tier.level >= CHAOS_LEVEL:
            found.append("chaos")
    else:
        found = list(BRANCH)
        if policy.front_end:
            found.append("impeccable")
    found += [lens for lens in policy.extra_lenses.get(stage, []) if lens not in found]
    return found


def path_of(name: str, clone: Path, runner: git.Runner = git.run) -> Path:
    own = OWN / f"{name}.md"
    if own.is_file():
        return own
    try:
        text = at_origin(clone, f"{PROJECT}/{name}.md", runner)
    except Refusal as refusal:
        if not refusal.rule.endswith(NOT_ON_ORIGIN):
            raise
        raise Refusal(f"the lens {name} has no file in {OWN} or in {PROJECT} on origin's default branch") from None
    path = answers.state_dir() / "lenses" / content_hash(str(clone))[:12] / f"{name}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path
