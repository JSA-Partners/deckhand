from __future__ import annotations

import json

import pytest

from deckhand import summary
from deckhand.step import Refusal

GOOD = {
    "intents": [{"title": "Charge once", "lines": ["retries reuse the key", "no double charge"]}],
    "new_here": [{"text": "first use of a queue", "path": "./src/queue.py"}],
    "screenshots": ["shots/a.png"],
    "state_diagram": None,
    "to_check": [{"where": "./src/queue.py:12", "why": "a retry must reuse the key"}],
}


def parse(**changes: object) -> summary.ChangeSummary:
    return summary.parse_summary(json.dumps({**GOOD, **changes}))


def refusal(**changes: object) -> str:
    with pytest.raises(Refusal) as caught:
        parse(**changes)
    return str(caught.value)


def test_parses_a_change_summary() -> None:
    parsed = parse(state_diagram="docs/state.svg")
    assert parsed.intents == [summary.Intent("Charge once", ["retries reuse the key", "no double charge"])]
    assert parsed.new_here == [summary.NewHere("first use of a queue", "src/queue.py")]
    assert parsed.screenshots == ["shots/a.png"]
    assert parsed.state_diagram == "docs/state.svg"
    assert parse().state_diagram is None
    assert parsed.to_check == [summary.ToCheck("src/queue.py:12", "a retry must reuse the key")]


def test_an_empty_to_check_parses_and_waits_for_the_diff() -> None:
    assert parse(to_check=[]).to_check == []


def test_a_summary_without_to_check_is_refused() -> None:
    assert "to_check entry 0 field why" in refusal(to_check=[{"where": "src/queue.py:12"}])
    assert "where must be path:line" in refusal(to_check=[{"where": "src/queue.py", "why": "w"}])
    with pytest.raises(Refusal, match="to_check is missing"):
        summary.parse_summary(json.dumps({k: v for k, v in GOOD.items() if k != "to_check"}))


def test_code_around_a_line_is_the_line_and_one_on_each_side() -> None:
    text = "".join(f"line {n}\n" for n in range(1, 31))
    assert summary.around(text, 12) == ["  11 line 11", "> 12 line 12", "  13 line 13"]
    assert summary.around(text, 1) == ["> 1 line 1", "  2 line 2"]
    assert summary.around(text, 40) == ["the file has 30 lines, fewer than 40"]


def test_refuses_with_index_and_field() -> None:
    assert "intents entry 1 field title" in refusal(intents=[GOOD["intents"][0], {"title": " ", "lines": []}])
    assert "intents entry 0 field lines" in refusal(intents=[{"title": "t", "lines": "x"}])
    assert "new_here entry 0 field path" in refusal(new_here=[{"text": "t", "path": "../x"}])
    assert "new_here entry 0 field text" in refusal(new_here=[{"text": "", "path": "x"}])
    assert "new_here entry 0 has an unknown field extra" in refusal(new_here=[{"text": "t", "path": "x", "extra": 1}])
    assert "screenshots entry 0" in refusal(screenshots=[3])
    assert "state_diagram" in refusal(state_diagram=3)


def test_refuses_bad_documents() -> None:
    for text, part in [("{", "not valid JSON"), ("[]", "JSON object"), ('{"intents": []}', "new_here is missing")]:
        with pytest.raises(Refusal, match=part):
            summary.parse_summary(text)
    with pytest.raises(Refusal, match="unknown field extra"):
        summary.parse_summary(json.dumps({**GOOD, "extra": 1}))


def test_digest_ignores_layout_and_key_order() -> None:
    spaced = summary.parse_summary(json.dumps(dict(reversed(GOOD.items())), indent=4))
    assert summary.digest(spaced) == summary.digest(parse())
    assert summary.digest(parse(state_diagram="docs/state.svg")) != summary.digest(parse())


@pytest.mark.parametrize(
    ("path", "named"),
    [
        ("CLAUDE.md", True),
        ("docs/CLAUDE.md", True),
        ("AGENTS.md", True),
        ("CLAUDE.local.md", True),
        (".claude/rules/x.md", True),
        ("a/.claude/output-styles/y.md", True),
        ("skills/story/SKILL.md", True),
        (".claude/skills/z/SKILL.md", True),
        ("src/claude.py", False),
        ("README.md", False),
        ("docs/rules/x.md", False),
        ("CLAUDE.md.bak", False),
    ],
)
def test_instruction_files_names_every_instruction_path(path: str, named: bool) -> None:
    assert summary.instruction_files([path]) == ([path] if named else [])


def test_instruction_files_keeps_input_order_without_duplicates() -> None:
    paths = ["b/AGENTS.md", "src/a.py", "CLAUDE.md", "b/AGENTS.md"]
    assert summary.instruction_files(paths) == ["b/AGENTS.md", "CLAUDE.md"]


@pytest.mark.parametrize(
    ("path", "named"),
    [
        (".claude/deckhand.toml", True),
        (".claude/deckhand/lenses/performance.md", True),
        (".claude/deckhand/lenses/deep/x.md", True),
        ("a/.claude/deckhand.toml", False),
        (".claude/deckhand/other.md", False),
        (".claude/settings.json", False),
        ("CLAUDE.md", False),
    ],
)
def test_policy_files_names_the_policy_and_project_lenses(path: str, named: bool) -> None:
    assert summary.policy_files([path]) == ([path] if named else [])


def test_policy_files_keeps_input_order_without_duplicates() -> None:
    paths = [".claude/deckhand/lenses/b.md", "src/a.py", ".claude/deckhand.toml", ".claude/deckhand/lenses/b.md"]
    assert summary.policy_files(paths) == [".claude/deckhand/lenses/b.md", ".claude/deckhand.toml"]
