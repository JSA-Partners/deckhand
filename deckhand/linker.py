from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from deckhand import budget, config, fleet, git, mirror, planning, policy, reading, settings
from deckhand.linear.client import LinearError, Unauthorized, default_transport
from deckhand.policy import Policy
from deckhand.reading import Reading
from deckhand.step import Refusal
from deckhand.steps.build import fetch_origin
from deckhand.store import open as store_open
from deckhand.store.open import Stores
from deckhand.worker import problem

NO_FLEET = "the fleet is not read yet"
REFRESH = 600.0


@dataclass(frozen=True)
class Linked:
    stores: Stores | None
    reading: Reading | None
    at: float
    error: str
    code: str = ""
    local: config.LocalConfig = field(default_factory=config.LocalConfig)
    policies: Mapping[Path, Policy] = field(default_factory=dict)
    problems: tuple[str, ...] = ()
    labels: Mapping[str, list[str]] = field(default_factory=dict)
    broken: Mapping[Path, str] = field(default_factory=dict)
    contracts: Mapping[str, str] = field(default_factory=dict)
    configured: bool = True


@dataclass
class Kept:
    teams: dict[str, str] = field(default_factory=dict)
    labels: dict[str, list[str]] = field(default_factory=dict)
    at: float = float("-inf")

    def refresh(self, now: float) -> None:
        if now - self.at >= REFRESH:
            self.teams, self.labels, self.at = {}, {}, now


# A failed connection is the machine's network or Linear itself, and an answered error is Linear alone.
def code_of(error: Exception) -> str:
    if isinstance(error, Unauthorized):
        return "unauthorized"
    return "offline" if isinstance(error, LinearError) and error.code == "network" else "unreachable"


def _configured(
    problems: list[str], runner: git.Runner
) -> tuple[config.LocalConfig, dict[Path, Policy], dict[Path, str], bool]:
    try:
        local, loaded = config.local(), True
    except Refusal as error:
        problems.append(error.rule)
        local, loaded = config.LocalConfig(), False
    if loaded and not local.clones:
        problems.append(f"no clone is configured in {config.config_dir() / config.FILE}; run setup")
    policies: dict[Path, Policy] = {}
    broken: dict[Path, str] = {}
    for label, clone in local.clones.items():
        try:
            policies[clone] = _refetched(clone, runner)
        except Refusal as error:
            broken[clone] = policy.described(error.rule, clone, label)
            problems.append(f"{broken[clone]}; its stories do not start")
    # A missing or empty config would read as "no clone of any repository" and hand every chore over.
    return local, policies, broken, loaded and bool(local.clones)


# A merged fix to a refused policy shows on the next read, not only after a launch fetches.
def _refetched(clone: Path, runner: git.Runner) -> Policy:
    try:
        return Policy.load(clone, runner)
    except Refusal:
        try:
            fetch_origin(clone, runner)
        except Refusal:
            pass
        return Policy.load(clone, runner)


def link(
    team: str,
    fleet_now: Callable[[], fleet.Fleet],
    clock: Callable[[], float],
    stores: Callable[[], Stores] | None = None,
    kept: Kept | None = None,
    runner: git.Runner = git.run,
) -> Linked:
    at, problems = clock(), []
    kept = kept if kept is not None else Kept()
    kept.refresh(at)
    local, policies, broken, loaded = _configured(problems, runner)
    held = stores() if stores is not None else Stores(teams=kept.teams)
    read = fleet_now() or fleet.Fleet([], NO_FLEET)
    try:
        found = reading.read(held("app"), lambda: held("person"), team, read, local, datetime.fromtimestamp(at, UTC))
        shown = [f for f in [found.feature, *found.crewed] if f is not None]
        teams = sorted({team, *(s["team"] for f in shown for s in f.stories)})
        for name in teams:
            if name not in kept.labels:
                kept.labels[name] = held("app").repository_labels(name)
        labels = {name: kept.labels[name] for name in teams}
        policies = {clone: settings.policy(policy, found.settings) for clone, policy in policies.items()}
        # Reads each Contract here, so the engine's mirrors never make a Linear read of their own.
        app, me = held("app"), found.me
        owned = {
            f.project["id"]: f for f in shown if me is not None and mirror.needs_contract(f, me, app.attachments_of)
        }
        documents = {project: planning.document(app, f, "Contract") for project, f in owned.items()}
    except (LinearError, Refusal) as error:
        return Linked(
            None,
            None,
            at,
            problem(error),
            code=code_of(error),
            local=local,
            policies=policies,
            problems=tuple(problems),
            broken=broken,
            configured=loaded,
        )
    contracts = {project: document["url"] for project, document in documents.items() if document}
    return Linked(
        held,
        found,
        at,
        error="",
        local=local,
        policies=policies,
        problems=tuple(problems),
        labels=labels,
        broken=broken,
        contracts=contracts,
        configured=loaded,
    )


# The poller calls this on its timer, on a poke and on a wake alike, so the budget gates all three.
class Linker:
    def __init__(self, team: str, fleet_now: Callable[[], fleet.Fleet], clock: Callable[[], float]) -> None:
        self._team, self._fleet_now, self._clock = team, fleet_now, clock
        self._kept = Kept()
        self._last: Linked | None = None

    def __call__(self) -> Linked:
        last = self._last
        now = self._clock()
        if last is not None and not budget.due(budget.current(now), now, last.at):
            return last
        default_transport.revive()
        try:
            self._last = link(self._team, self._fleet_now, self._clock, kept=self._kept)
        finally:
            store_open.flush()
        return self._last
