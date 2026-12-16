from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from deckhand.features import Feature
from deckhand.records import Record


@dataclass(frozen=True)
class Launch:
    name: str
    ref: str
    kind: str
    clone: Path
    story: dict | None
    me: str
    restart: bool = False
    backup: str = ""
    say: str | None = None


@dataclass(frozen=True)
class Resume:
    name: str
    session: str
    cwd: str
    text: str
    seqs: tuple[int, ...]
    record: Record | None = None
    restart: bool = False


@dataclass(frozen=True)
class Post:
    name: str
    key: str
    kind: str
    body: str
    issue: str
    record: Record | None
    restart: bool = False
    # The worktree whose conflict with main sends a message held for the person's review.
    clash: Path | None = None


@dataclass(frozen=True)
class Stop:
    name: str
    short: str
    why: str
    seqs: tuple[int, ...] = ()
    say: str | None = None
    reassigned: str = ""


@dataclass(frozen=True)
class Remove:
    name: str
    short: str
    stop: bool = True


@dataclass(frozen=True)
class Adopt:
    name: str
    short: str
    session: str


@dataclass(frozen=True)
class Leave:
    name: str
    issue: str
    records: tuple[Record, ...]


@dataclass(frozen=True)
class Withdraw:
    name: str
    issue: str
    mark: bool


@dataclass(frozen=True)
class Attach:
    name: str
    key: str
    digest: str
    issue: str
    url: str
    title: str
    subtitle: str
    metadata: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class PutDocument:
    name: str
    key: str
    digest: str
    id: str
    parent: str
    title: str
    body: str


@dataclass(frozen=True)
class MarkApproved:
    name: str
    key: str
    digest: str
    project: str
    approver: str
    sections: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class ProjectStatus:
    name: str
    key: str
    digest: str
    project: str
    kind: str


@dataclass(frozen=True)
class ClosePull:
    name: str
    story: str
    ref: str
    feature: str
    clone: Path
    branch: str


@dataclass(frozen=True)
class SettleMerge:
    name: str
    story: str
    ref: str
    branch: str
    clone: Path | None


@dataclass(frozen=True)
class RetireMerge:
    name: str
    story: str
    ref: str


@dataclass(frozen=True)
class Heal:
    project: str
    feature: str
    left: str
    left_ref: str
    anchor: str
    anchor_ref: str
    record: Record


@dataclass(frozen=True)
class Close:
    project: str
    team: str
    feature: Feature = field(compare=False, repr=False)

    @property
    def name(self) -> str:
        return f"close:{self.project}"


@dataclass(frozen=True)
class Flush:
    name: str = "outbox"
    projects: tuple[tuple[str, str], ...] = ()
    shares: tuple[tuple[str, Record], ...] = ()
    heals: tuple[Heal, ...] = ()


@dataclass(frozen=True)
class Seed:
    name: str
    story: str
    worktree: Path
    base: str
    sha: str
    hunks: tuple[tuple[str, str], ...]


# Reads the Claude Code version on the worker, so a hung CLI never holds the engine's tick.
@dataclass(frozen=True)
class CheckFloor:
    name: str = "floor"


Mirror = Attach | PutDocument | MarkApproved | ProjectStatus
Action = (
    Launch
    | Resume
    | Post
    | Stop
    | Remove
    | Adopt
    | Leave
    | Withdraw
    | Attach
    | PutDocument
    | MarkApproved
    | ProjectStatus
    | ClosePull
    | SettleMerge
    | RetireMerge
    | Close
    | Flush
    | CheckFloor
    | Seed
)
