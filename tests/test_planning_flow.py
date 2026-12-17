from __future__ import annotations

import io
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from deckhand import cli, features, models, planning, settings, startable, watch
from deckhand.features import Phase
from deckhand.step import REGISTRY
from deckhand.steps.decide import Decide
from deckhand.steps.draft import Draft
from deckhand.steps.feature import Feature
from deckhand.steps.plan import Plan
from deckhand.steps.review import FeatureReview
from deckhand.steps.stories import Stories
from deckhand.store.fake import FakeStore
from deckhand.store.local import default_path
from deckhand.store.state import LocalState
from tests.test_models import PASS, TOOLS, model
from tests.test_sections import SAMPLES
from tests.test_skills import named_commands, split
from tests.test_step_feature import Git

TEAM: list[str] = []
NOW = datetime(2026, 11, 20, 9, 15, tzinfo=UTC)
ITEM = "Keep orders in one table"
DECISION = {"item": ITEM, "draft": "Yes"}


def written(section: str) -> str:
    return json.dumps(SAMPLES[section]) if section in SAMPLES else f"The {section} of Alpha."


# The person sees what the hook hands back, its chat lines above the question, or the dialog as it was passed.
def on_screen(printed: str, tool_input: dict) -> dict:
    if not printed:
        return tool_input
    shown = json.loads(printed)["hookSpecificOutput"]["updatedInput"]
    assert shown["questions"][0]["question"].endswith("\n\n" + tool_input["questions"][0]["question"])
    return shown


class Session:
    def __init__(self, store: FakeStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
        self.store, self.tmp, self.monkeypatch, self.capsys = store, tmp_path, monkeypatch, capsys
        settings.ensure(store, "ACME")
        (tmp_path / "config").mkdir()
        (tmp_path / "config" / "config.toml").write_text(f'team_key = "ACME"\n\n[clones]\napi = "{tmp_path / "api"}"\n')
        monkeypatch.setenv("DECKHAND_CONFIG_DIR", str(tmp_path / "config"))
        cli.main(["hook", "context"])
        for name, step in (
            ("feature", Feature(store, lambda: NOW, Git())),
            ("plan", Plan(store)),
            ("stories", Stories(store)),
            ("decide", Decide(store)),
            ("feature-review", FeatureReview(store)),
            ("draft", Draft(store, me=lambda: "viewer-1")),
        ):
            monkeypatch.setitem(REGISTRY, name, step)
        capsys.readouterr()

    def run(self, *argv: str, stdin: str = "") -> str:
        self.monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
        code = cli.main(list(argv))
        captured = self.capsys.readouterr()
        assert code == 0, captured.err
        return captured.out

    def refuse(self, *argv: str) -> str:
        assert cli.main(list(argv)) == 1
        return self.capsys.readouterr().err

    def write(self, name: str, text: str) -> str:
        path = self.tmp / name
        path.write_text(text)
        return str(path)

    def save(self, section: str, text: str) -> None:
        self.run("plan", "apply", section, *TEAM, "--file", self.write(f"{section}.md", text))

    def decide(self, kind: str, subject: str, answer: str, *extra: str) -> None:
        shown = json.loads(self.run("decide", "context", kind, subject, *extra, *TEAM, "--json"))
        tool_use_id = f"toolu_{shown['nonce']}"
        ask = {"tool_use_id": tool_use_id, "tool_input": shown["tool_input"]}
        tool_input = on_screen(self.run("hook", "apply", "ask", stdin=json.dumps(ask)), shown["tool_input"])
        asked = tool_input["questions"][0]
        hook = {
            "session_id": "sess",
            "tool_use_id": tool_use_id,
            "tool_response": {
                "questions": [asked],
                "answers": {asked["question"]: answer},
            },
        }
        self.run("hook", "apply", "answer", stdin=json.dumps(hook))
        out = self.run("decide", "apply", shown["nonce"], *TEAM)
        assert out.startswith("done: recorded")

    def review_feature(self, run) -> None:
        shown = run("feature-review", "context", *TEAM)
        target = next(line for line in shown.splitlines() if line.startswith("target_hash: "))
        findings = self.write("findings.json", "[]")
        run("feature-review", "apply", "round", *TEAM, "--findings", findings, "--target", target.split()[1])

    def facts(self) -> dict:
        [held] = json.loads(self.run("feature", "context", *TEAM, "--json"))["open"]
        return held


def test_a_feature_is_planned_approved_and_voided_by_a_contract_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path / "state"))
    store = FakeStore()
    store.add_repository_label("ACME", "api")
    store.add_repository_label("ACME", "web")
    session = Session(store, tmp_path, monkeypatch, capsys)

    session.run("feature", "apply", "new", *TEAM, "--name", "Alpha")
    [alpha] = (p["id"] for p in store.team_projects("ACME"))
    session.run("feature", "apply", "budget", *TEAM, "--project", alpha, "--weeks", "2")

    for section in planning.SECTIONS:
        session.save(section, written(section))
    assert "next: story map" in session.run("plan", "context", *TEAM)

    stories = [
        {
            "key": "queue",
            "title": "Queue orders",
            "outcome": "An order is queued once.",
            "repository": "api",
            "depends_on": [],
            "unknowns": [],
            "new_here": [],
            "tier": "concurrency",
            "state_chart": "queued -> sent",
            "after_merge": ["drain the old queue"],
            "decisions": [DECISION],
        },
        {
            "key": "page",
            "title": "Order page",
            "outcome": "An order is shown.",
            "repository": "web",
            "depends_on": ["queue"],
            "unknowns": [],
            "new_here": [],
            "tier": "none",
        },
        {
            "key": "owner",
            "title": "Order owner",
            "outcome": "Only the owner reads an order.",
            "repository": "api",
            "depends_on": [],
            "unknowns": [],
            "new_here": [],
            "tier": "data_rule",
        },
    ]
    session.run("stories", "apply", *TEAM, "--file", session.write("map.json", json.dumps(stories)))
    queue_story, page, owner = (s["id"] for s in sorted(store.project_issues(alpha), key=lambda s: s["number"]))
    assert store.relations(page) == [(queue_story, page)]
    assert store.relations(owner) == []
    assert session.facts()["phase"] == "planning"

    assert session.facts()["gaps"] == [
        "ACME-2: tier 3 needs a model its repository's checker holds",
        "the feature review has not run",
    ]
    store.put_record(queue_story, models.record(queue_story, model(), PASS, TOOLS))

    assert session.facts()["gaps"] == ["the feature review has not run"]
    for ref in ("ACME-2", "ACME-3", "ACME-4"):
        session.run("draft", "apply", ref, *TEAM, "--file", session.write("draft.md", f"Outcome of {ref}."))
        session.run("draft", "apply", ref, "take", *TEAM)
    session.review_feature(session.run)
    assert session.facts()["gaps"] == []
    session.decide("feature-approval", alpha, "Approve")
    held = session.facts()
    assert (held["phase"], held["gaps"], held["approval_void"]) == ("building", [], False)

    session.save("Contract", "POST /orders, changed.")
    held = session.facts()
    assert held["phase"] == "building"
    assert held["approval_void"] is True
    stale = "the feature review has not reviewed the current contract and stories; run a feature round"
    assert held["gaps"] == [stale]
    reopened = features.open_feature(store, "ACME")
    assert reopened is not None and reopened.reapproval_due

    store.writes.clear()
    refusal = session.refuse("feature", "apply", "new", *TEAM, "--name", "Beta")
    assert "1 features are open against the team's limit of 1; finish or park one first" in refusal
    assert store.writes == []


def test_planning_flow_from_new_to_approval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path / "state"))
    store = FakeStore()
    store.add_repository_label("ACME", "api")
    session = Session(store, tmp_path, monkeypatch, capsys)
    session.run("captain", "apply", "hold")

    session.run("feature", "apply", "new", *TEAM, "--name", "Alpha")
    [alpha] = (p["id"] for p in store.team_projects("ACME"))
    session.run("feature", "apply", "budget", *TEAM, "--project", alpha, "--weeks", "2")
    for section in planning.SECTIONS:
        if section != "Contract":
            session.run("plan", "apply", section, *TEAM, "--drafted", "--file", session.write("s.md", written(section)))
    entry = {"key": "queue", "title": "Queue orders", "outcome": "Queued once.", "repository": "api"}
    entry |= {"depends_on": [], "unknowns": [], "new_here": [], "tier": "none", "decisions": [DECISION]}
    session.run("stories", "apply", *TEAM, "--file", session.write("map.json", json.dumps([entry])))

    def drafts() -> list[str]:
        feature = features.open_feature(store, "ACME")
        assert feature is not None
        work = startable.startable(store, feature, "viewer-1", {"api": tmp_path})
        return [w.story["identifier"] for w in work if w.kind == startable.DRAFT]

    assert drafts() == []
    contract = session.write("contract.md", "POST /orders returns 201.")
    session.run("plan", "apply", "Contract", *TEAM, "--drafted", "--file", contract)
    assert drafts() == ["ACME-2"]

    session.run("draft", "apply", "ACME-2", *TEAM, "--file", session.write("draft.md", "Outcome: queued once, by id."))
    session.run("draft", "apply", "ACME-2", "take", *TEAM)
    session.review_feature(session.run)
    assert session.facts()["gaps"] == []

    screen = session.run("plan", "context", "approval", *TEAM)
    for part in ("# Contract", "POST /orders returns 201.", "# Invariants", "Outcome: queued once, by id."):
        assert part in screen
    assert f"- {ITEM}: Yes" in screen
    session.decide("feature-approval", alpha, "Approve")

    assert features.phase(features.open_feature(store, "ACME")) is Phase.BUILDING
    [story] = store.project_issues(alpha)
    decided = sorted(r.kind for r in store.records(story["id"]) if r.author.startswith("person:"))
    assert decided == ["feature-approval", "queue-time"]
    with LocalState(default_path()) as rows:
        assert rows.get(watch.HOLD) is None


SKILL = Path(__file__).resolve().parent.parent / "skills" / "feature" / "SKILL.md"


def shape(tokens: list[str]) -> tuple[str, str, str]:
    name, verb, *rest = tokens
    return name, verb, rest[0] if (name, verb) == ("feature", "apply") and rest else ""


class SkillSession(Session):
    def __init__(self, *args) -> None:
        super().__init__(*args)
        self.order: list[tuple[str, str, str]] = []
        self.flags: dict[tuple[str, str, str], set[str]] = {}
        for tokens in named_commands(split(SKILL)[1]):
            key = shape(tokens)
            if key not in self.order:
                self.order.append(key)
            self.flags.setdefault(key, set()).update(t for t in tokens if t.startswith("--"))
        self.used: list[tuple[str, str, str]] = []

    def skill(self, *argv: str) -> str:
        key = shape(list(argv))
        assert key in self.order, f"the skill does not name deckhand {' '.join(key)}"
        unnamed = {t for t in argv if t.startswith("--")} - self.flags[key]
        assert not unnamed, f"the skill does not name {unnamed} for deckhand {' '.join(key)}"
        if key not in self.used:
            self.used.append(key)
        return self.run(*argv)

    def ask(self, kind: str, subject: str, answer: str, *extra: str) -> None:
        printed = self.skill("decide", "context", kind, subject, *extra, *TEAM)
        first, _, rest = printed[printed.index("nonce: ") :].partition("\n")
        nonce, tool_input = first.removeprefix("nonce: "), json.loads(rest)
        ask = {"tool_use_id": f"toolu_{nonce}", "tool_input": tool_input}
        tool_input = on_screen(self.run("hook", "apply", "ask", stdin=json.dumps(ask)), tool_input)
        asked = tool_input["questions"][0]
        hook = {
            "session_id": "sess",
            "tool_use_id": f"toolu_{nonce}",
            "tool_response": {"questions": [asked], "answers": {asked["question"]: answer}},
        }
        self.run("hook", "apply", "answer", stdin=json.dumps(hook))
        assert self.skill("decide", "apply", nonce, *TEAM).startswith("done: recorded")

    def gaps(self) -> list[str]:
        shown = self.skill("feature", "context", *TEAM)
        return [line.removeprefix("gap: ") for line in shown.splitlines() if line.startswith("gap: ")]


def test_the_feature_skill_alone_reaches_building(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path / "state"))
    store = FakeStore()
    store.add_repository_label("ACME", "api")
    session = SkillSession(store, tmp_path, monkeypatch, capsys)

    session.skill("feature", "apply", "new", *TEAM, "--name", "Alpha")
    [alpha] = (p["id"] for p in store.team_projects("ACME"))
    session.skill("feature", "apply", "budget", *TEAM, "--project", alpha, "--weeks", "2")
    for section in planning.SECTIONS:
        assert section in session.skill("plan", "context", *TEAM)
        path = session.write(f"{section}.md", written(section))
        session.skill("plan", "apply", section, *TEAM, "--file", path, "--drafted")

    assert "decisions: " in session.skill("stories", "context", *TEAM)
    stories = [
        {"key": "queue", "title": "Queue orders", "outcome": "Queued once.", "repository": "api", "depends_on": []},
        {"key": "owner", "title": "Order owner", "outcome": "Owner only.", "repository": "api", "depends_on": []},
    ]
    for entry in stories:
        entry.update(unknowns=[], new_here=[], tier="data_rule")
    stories[0].update(decisions=[DECISION], tier="multi_step", state_chart="placed -> queued")
    saved = session.skill("stories", "apply", *TEAM, "--file", session.write("map.json", json.dumps(stories)))
    assert [line for line in saved.splitlines() if line.startswith("created: ")] == [
        "created: ACME-2 queue",
        "created: ACME-3 owner",
    ]

    assert session.gaps() == ["the feature review has not run"]
    session.review_feature(session.skill)
    assert session.gaps() == []
    assert "# Story map" in session.skill("plan", "context", "approval", *TEAM)
    session.ask("feature-approval", alpha, "Approve")

    assert features.phase(features.open_feature(store, "ACME")) is Phase.BUILDING
    assert session.used == [key for key in session.order if key in session.used]
