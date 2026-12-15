from __future__ import annotations

import re
from typing import Any

import pytest

from deckhand import chores, deadline, decisions, dialogs, review, signoff, wording
from deckhand.questions import MARK

KEY = "TDW-2"
FEATURE = "Tides"
FINDING = {"repo": "api", "path": "server.go", "line": 54, "summary": "trailing JSON"}


def story(**changes: Any) -> decisions.Pin:
    label = f"{KEY} Tide tables"
    held = {"subject": "s1", "version": "v1", "stories": ["s1"], "label": label, "story_labels": [label], "key": KEY}
    return decisions.Pin(**held | changes)


def feature(**changes: Any) -> decisions.Pin:
    held = {"subject": "p1", "version": "v1", "stories": ["s1"], "label": FEATURE, "key": FEATURE}
    return decisions.Pin(**held | changes)


def spike(**changes: Any) -> decisions.Pin:
    held = {"subject": "k1", "version": "v1", "stories": [], "label": "spike k1", "name": "cors"}
    return decisions.Pin(**held | changes)


def finding(**changes: Any) -> decisions.Pin:
    return story(**{"subject": "f1", "name": "trailing JSON", "detail": wording.where(FINDING)} | changes)


VARIANTS = {
    "decision-item": ("decision-item", story(name="Accept heights from -10 m to 9000 m?", draft="-10 m to 9000 m")),
    "decision-item, customer data": (
        "decision-item",
        story(name="Keep email addresses", options=list(dialogs.CUSTOMER_OPTIONS)),
    ),
    "lean": ("lean", story()),
    "feature-approval": ("feature-approval", feature(detail=wording.stories_line(3, ["api", "web"]))),
    "finding, proposes to decline": ("finding", finding(recommended=dialogs.LEAVE, reason="out of scope")),
    "finding, proposes to accept": ("finding", finding(recommended=dialogs.FIX, reason="the spec allows it")),
    "finding, feature stage": (
        "finding",
        feature(subject="f1", name="trailing JSON", detail="api server.go:54", stage="feature"),
    ),
    "review-cap, plan": (review.CAP_DECISION, story(subject="s1:plan:3")),
    "review-cap, branch": (review.CAP_DECISION, story(subject="s1:branch:3")),
    "review-cap, feature": (review.CAP_DECISION, feature(subject="p1:feature:3", stage="feature")),
    "sign-off": (signoff.KIND, story()),
    "sign-off, not ready": (signoff.KIND, story(options=[signoff.NOT_YET, signoff.BACK])),
    "second-sign-off": (signoff.SECOND, story()),
    "tuicr": (signoff.IN_TUICR, story()),
    "after-merge": (chores.AFTER, story(subject="s1:2")),
    "question": ("question", story(name="Which queue?", options=["Redis", "SQS"])),
    "config-edit": ("config-edit", story()),
    "stalled": ("stalled", story()),
    "stalled, spike": ("stalled", spike()),
    "prompt, story": ("prompt", story(stories=[])),
    "prompt, spike": ("prompt", spike()),
    "crew-join": ("crew-join", feature()),
    "budget": ("budget", feature()),
    "priority": ("priority", feature()),
    "cut, past budget": (deadline.KIND, feature()),
    "cut, early": (deadline.KIND, feature(options=deadline.OPTIONS_EARLY)),
    "spike-box": ("spike-box", spike()),
    "close": ("close", feature()),
    "check-offer": ("check-offer", feature(subject="lens:security", name="lens:security")),
}

LINES = {
    "decision-item": "Accept heights from -10 m to 9000 m?",
    "decision-item, customer data": "Keep email addresses?",
    "lean": "Prove the algorithm of TDW-2 in Lean?",
    "feature-approval": "Approve Tides: 3 stories across api and web?",
    "finding, proposes to decline": "Fix trailing JSON in api server.go:54?",
    "finding, proposes to accept": "Fix trailing JSON in api server.go:54?",
    "finding, feature stage": "Fix trailing JSON in api server.go:54?",
    "review-cap, plan": "3 review rounds left a P1 open on TDW-2: go on to the build?",
    "review-cap, branch": "3 review rounds left a P1 open on TDW-2: go on to sign-off?",
    "review-cap, feature": "3 review rounds left a P1 open on Tides: go on to approval?",
    "sign-off": "Sign off TDW-2?",
    "sign-off, not ready": "Hold TDW-2 for a change from its hand?",
    "second-sign-off": "Second sign-off on TDW-2?",
    "tuicr": "Finished reviewing TDW-2 in tuicr?",
    "after-merge": "Is after-merge item 2 of TDW-2 done?",
    "question": "TDW-2 asks: Which queue?",
    "config-edit": "Made the Claude Code config change TDW-2 asks for?",
    "stalled": "Restart the hand of TDW-2, which has written nothing since it started?",
    "stalled, spike": "Restart the cors spike, which has written nothing since it started?",
    "prompt, story": "Answered the permission prompt in the session of TDW-2?",
    "prompt, spike": "Answered the permission prompt of the cors spike?",
    "crew-join": "Join Tides and start its unassigned stories?",
    "budget": "Give Tides one week or two?",
    "priority": "Which priority does Tides take?",
    "cut, past budget": "Tides is past its budget: cut or reshape its open stories?",
    "cut, early": "Cut or reshape the open stories of Tides?",
    "spike-box": "Give the cors spike another box?",
    "close": "Read the close report of Tides?",
    "check-offer": "Make a check for the security lens, seen in two features?",
}

OPTIONS = {
    "finding, proposes to decline": ["Leave it (Recommended)", "Fix it"],
    "finding, proposes to accept": ["Fix it (Recommended)", "Leave it"],
    "finding, feature stage": ["Fix it", "Leave it"],
    "lean": ["Prove in Lean", "Not needed"],
    "after-merge": ["Done", "Drop", "Make a story"],
    "check-offer": ["Make a story", "Not now"],
    "cut, early": ["Cut", "Reshape", "Keep building"],
    "sign-off, not ready": ["Not yet", "Back"],
}


def test_every_kind_has_a_variant():
    assert {kind for kind, _ in VARIANTS.values()} == set(dialogs.KINDS)


@pytest.mark.parametrize("kind, pin", VARIANTS.values(), ids=list(VARIANTS))
def test_every_dialog_meets_the_rules(kind: str, pin: decisions.Pin):
    q = decisions.make_question(kind, pin)
    assert q.text.endswith("?") and len(q.text) <= wording.QUESTION_LIMIT and q.text.count("?") == 1
    assert len(q.header) <= 12
    assert 2 <= len(q.options) <= 4
    assert all(1 <= len(o.removesuffix(MARK).split()) <= 3 for o in q.options)
    assert not re.search(r"\||\\|`|\*\*|and \d+ more|/Users/|\.worktrees/|[0-9a-f]{12}", q.text)
    assert all(o.endswith(MARK) is (i == 0 and bool(pin.recommended)) for i, o in enumerate(q.options))
    assert all(d.isascii() and "\n" not in d for d in q.descriptions)


@pytest.mark.parametrize("variant", list(VARIANTS))
def test_the_table_lines(variant: str):
    kind, pin = VARIANTS[variant]
    assert wording.question(kind, pin) == LINES[variant]


@pytest.mark.parametrize("variant", list(OPTIONS))
def test_the_table_options(variant: str):
    kind, pin = VARIANTS[variant]
    assert decisions.make_question(kind, pin).options == OPTIONS[variant]


def test_the_recommended_option_carries_the_proposals_reason():
    kind, pin = VARIANTS["finding, proposes to decline"]
    assert decisions.make_question(kind, pin).descriptions == ("out of scope", "the hand fixes the finding")


def test_a_long_feature_name_is_cut_at_a_word_with_no_marker():
    name = "Tide tables for every harbor on the eastern seaboard with their datum corrections"
    text = wording.question("feature-approval", feature(key=name, detail="3 stories across api and web"))
    assert len(text) <= wording.QUESTION_LIMIT and "..." not in text and text.endswith("?")
    assert text == "Approve Tide tables for every harbor: 3 stories across api and web?"


def test_a_long_title_yields_before_the_path():
    long = "trailing JSON after the closing brace of every webhook response body sent to partners"
    text = wording.question("finding", finding(name=long))
    assert text.endswith(" in api server.go:54?") and len(text) <= wording.QUESTION_LIMIT


def test_a_deep_finding_path_keeps_its_last_two_parts_and_the_line():
    deep = {"repo": "api", "path": "internal/platform/transport/http/v2/routes/handlers/server.go", "line": 54}
    text = wording.question("finding", finding(detail=wording.where(deep)))
    assert text == "Fix trailing JSON in api handlers/server.go:54?"


def test_a_finding_title_loses_its_markup():
    text = wording.question("finding", finding(name="`Decode` leaves | trailing **JSON**."))
    assert text == "Fix decode leaves trailing JSON in api server.go:54?"


def test_a_finding_place_is_repo_path_line():
    assert wording.where({"repo": "api", "path": "server.go", "line": 54}) == "api server.go:54"
    assert wording.where({"path": "server.go", "line": 54}) == "server.go:54"
    assert wording.where({"repo": "", "path": "plan", "line": 7}) == "the plan, line 7"
    assert wording.where({"repo": "", "path": "change", "line": 4}) == "the change"


def test_fit_keeps_whole_words_that_fit():
    assert wording.fit("Tide tables for every harbor", 17) == "Tide tables"
    assert wording.fit("Tide tables", 40) == "Tide tables"


@pytest.mark.parametrize(
    "count, repos, line",
    [
        (1, ["api"], "1 story in api"),
        (3, [], "3 stories"),
        (3, ["api", "web", "cli"], "3 stories across api, web and cli"),
        (5, ["a", "b", "c", "d"], "5 stories across 4 repositories"),
    ],
)
def test_the_approval_story_count(count: int, repos: list[str], line: str):
    assert wording.stories_line(count, repos) == line


def test_the_chat_block_names_the_story_in_full_before_the_pins_lines():
    assert wording.chat("stalled", story(chat=["no output"])) == ["TDW-2 Tide tables", "no output"]
    assert wording.chat("budget", feature()) == []


@pytest.mark.parametrize("kind", ["sign-off", "second-sign-off", "tuicr"])
def test_a_sign_off_chat_block_leaves_the_naming_to_its_reminder(kind: str):
    assert wording.chat(kind, story(chat=["TDW-2 Tide tables, a story of Tides"])) == [
        "TDW-2 Tide tables, a story of Tides"
    ]


def test_a_hand_question_under_a_long_key_still_fits_the_line():
    asked = "Should the order queue drop a message after five failed retries?"
    text = wording.question("question", story(key="WIDGETS-1234", name=asked))
    assert len(text) <= wording.QUESTION_LIMIT and text.startswith("WIDGETS-1234 asks: Should the order")
    assert text.endswith("?") and text.count("?") == 1 and "  " not in text


@pytest.mark.parametrize(
    "title, shown",
    [
        ("A hole", "Fix a hole in api server.go:54?"),
        ("JSON trails the body", "Fix JSON trails the body in api server.go:54?"),
        ("v2 drops the header", "Fix v2 drops the header in api server.go:54?"),
        ("config.toml is read twice", "Fix config.toml is read twice in api server.go:54?"),
    ],
)
def test_a_finding_title_is_lowercased_unless_its_first_word_is_an_acronym_or_identifier(title: str, shown: str):
    assert wording.question("finding", finding(name=title)) == shown


def test_fit_drops_a_trailing_stop_word_and_punctuation():
    assert wording.fit("Tide tables for every harbor", 17) == "Tide tables"
    assert wording.fit("Tide tables, harbors and more", 13) == "Tide tables"


def test_fit_never_cuts_a_word():
    assert wording.fit("Supercalifragilistic tables", 10) == ""


def test_a_place_too_long_for_any_line_drops_the_name_and_keeps_one_space():
    deep = {"repo": "api", "path": "a/" * 30 + "handlers_" + "x" * 70 + ".go", "line": 54}
    text = wording.question("finding", finding(detail=wording.where(deep)))
    assert text == "Fix the finding?"


def test_a_check_offer_names_its_class_in_plain_words():
    assert wording.question("check-offer", feature(name="missed:spec-gap")) == (
        "Make a check for misses by spec gap, seen in two features?"
    )


def test_the_review_cap_question_counts_the_rounds_from_the_cap(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(review, "CAP", 5)
    _, pin = VARIANTS["review-cap, branch"]
    assert decisions.make_question(review.CAP_DECISION, pin).text.startswith("5 review rounds left a P1 open")


def test_an_old_finding_with_a_worktree_path_is_shown_relative_to_its_root(tmp_path):
    tree = tmp_path / "web" / ".worktrees" / "acme-1"
    (tree / ".git").mkdir(parents=True)
    assert wording.where({"path": str(tree / "src" / "a.ts"), "line": 3}) == "src/a.ts:3"
