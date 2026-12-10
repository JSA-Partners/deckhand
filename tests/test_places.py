from __future__ import annotations

from pathlib import Path

from deckhand import review
from deckhand.places import placer, shown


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


def test_on_a_branch_the_saved_diff_is_the_change(tmp_path: Path):
    placed = place(tmp_path, "branch")
    assert placed(str(tmp_path / "state" / "plans" / "s1" / "d1.md")) == ("", "change")
    assert placed("change") == ("", "change")


def test_an_old_absolute_path_is_shown_from_its_worktree_root(tmp_path: Path):
    web = tmp_path / "web"
    (web / ".worktrees" / "mjm" / "acme-1" / ".git").mkdir(parents=True)
    held = str(web / ".worktrees" / "mjm" / "acme-1" / "src" / "a.ts")
    assert shown(held, {"web": web}) == ("web", "src/a.ts")
    assert shown(held, {}) == ("", "src/a.ts")


def test_an_old_absolute_path_in_a_removed_worktree_never_shows_the_worktree(tmp_path: Path):
    (tmp_path / "web" / ".git").mkdir(parents=True)
    held = str(tmp_path / "web" / ".worktrees" / "mjm" / "gone" / "src" / "a.ts")
    label, path = shown(held, {"web": tmp_path / "web"})
    assert label == "web" and not path.startswith("/") and ".worktrees" not in path
