from __future__ import annotations

from pathlib import Path

from deckhand import review
from deckhand.places import placer


def place(tmp_path: Path, stage: str = "plan") -> review.Place:
    web, state = tmp_path / "web", tmp_path / "state"
    (web / ".worktrees" / "mjm" / "acme-1" / ".git").mkdir(parents=True, exist_ok=True)
    return placer(("widgets", tmp_path / "widgets"), stage, state, {"web": web})


def test_an_absolute_path_is_placed_relative_to_its_clone_or_worktree(tmp_path: Path):
    placed = place(tmp_path)
    assert placed(str(tmp_path / "web" / "src" / "a.ts")) == ("web", "src/a.ts")
    assert placed(str(tmp_path / "web" / ".worktrees" / "mjm" / "acme-1" / "src" / "a.ts")) == ("web", "src/a.ts")
    assert placed(str(tmp_path / "widgets" / "go.mod")) == ("widgets", "go.mod")
    assert placed(str(tmp_path / "state" / "plans" / "s1" / "h1.md")) == ("", "plan")
    assert placed(str(tmp_path / "web" / ".worktrees" / "gone" / "a.ts")) is None
    assert placed(str(tmp_path / "elsewhere" / "a.ts")) is None


def test_a_relative_path_or_the_plan_keeps_its_place(tmp_path: Path):
    placed = place(tmp_path)
    assert placed("src/a.ts") == ("widgets", "src/a.ts")
    assert placed("plan") == ("", "plan")


def test_the_plan_document_is_refused_on_a_branch(tmp_path: Path):
    assert place(tmp_path, "branch")(str(tmp_path / "state" / "plans" / "s1" / "h1.md")) is None
