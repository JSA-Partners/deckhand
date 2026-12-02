from __future__ import annotations

from pathlib import Path

import pytest

from deckhand import features, planning, spikes, status
from deckhand.step import Refusal
from deckhand.steps.plan import Plan
from deckhand.store.state import LocalState
from tests.test_chores import opened_next
from tests.test_status import AT, FACTS
from tests.test_step_decide import P1, feature_store

KEY = "ACME"


def answered(store, body: str = "Yes, see [x.io](<http://x.io>) and a\\_b.") -> str:
    key = spikes.key(P1, "Does the queue keep order?")
    store.put_document(spikes.answer_id(P1, key), P1, "Spike: Does the queue keep order?", body)
    return key


def test_plan_context_lists_and_prints_answered_spikes(capsys: pytest.CaptureFixture[str]):
    store = feature_store()
    plan = Plan(store)
    plan.context(["--team-key", KEY])
    assert "answered spikes" not in capsys.readouterr().out
    key = answered(store)
    plan.context(["--team-key", KEY])
    assert capsys.readouterr().out.endswith(f"answered spikes:\n{key} Spike: Does the queue keep order?\n")
    plan.context(["spike", key, "--team-key", KEY])
    assert capsys.readouterr().out == "Yes, see x.io and a_b.\n"
    plan.context(["spike", "nope", "--team-key", KEY])
    assert capsys.readouterr().out == "no answered spike nope\n"


def test_a_section_still_prints_by_name(capsys: pytest.CaptureFixture[str]):
    store = feature_store()
    Plan(store).context(["Contract", "--team-key", KEY])
    assert capsys.readouterr().out == f"{planning.WRITTEN}\n\nPOST /orders.\n"


def test_plan_context_approval_prints_the_screen(capsys: pytest.CaptureFixture[str]):
    store = feature_store()
    Plan(store).context(["approval", "--team-key", KEY])
    shown = capsys.readouterr().out
    assert shown.startswith(f"# Contract\n\n{planning.WRITTEN}\n\nPOST /orders.\n\n# Examples\n\nnot written\n")
    assert "# Story map\n\n## ACME-1 One\n" in shown


def test_open_feature_uses_the_engines_me_for_a_hand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    store = feature_store()
    beta = opened_next(store)
    store.set_project_lead(P1, "viewer-1")
    store.set_project_lead(beta, "viewer-2")
    planning.save_section(store, features.load(store, store.project(beta)), "Contract", "POST /refunds.", False)
    with LocalState(tmp_path / "deckhand.db") as rows:
        status.put(rows, status.snapshot(AT, KEY, FACTS | {"me": "viewer-2"}, [], []))
    Plan(store).context(["Contract", "--team-key", KEY])
    assert capsys.readouterr().out == f"{planning.WRITTEN}\n\nPOST /refunds.\n"


def test_only_the_owner_saves_a_section(tmp_path: Path):
    store = feature_store()
    store.set_project_lead(P1, "viewer-2")
    path = tmp_path / "contract.md"
    path.write_text("POST /refunds.")
    store.writes.clear()
    with pytest.raises(Refusal, match="^only viewer-2, who owns Alpha, plans it$"):
        Plan(store).apply(["Contract", "--file", str(path), "--team-key", KEY])
    assert store.writes == []
