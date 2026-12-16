from __future__ import annotations

from pathlib import Path

from deckhand import screen


def test_a_question_without_lines_is_shown_as_it_is():
    assert screen.shown("Q?", [], Path("/s/a.txt")) == "Q?"


def test_the_lines_come_first_and_the_question_last():
    assert screen.shown("Q?", ["One.", "Two."], Path("/s/a.txt")) == "One.\nTwo.\n\nQ?"


def test_lines_over_the_room_lose_their_middle_and_never_their_last_lines_or_the_question():
    lines = [f"line {n} " + "x" * 90 for n in range(30)] + ["Run this in a terminal tab: tuicr", "Copied.", "Bypass."]
    text = screen.shown("Q?", lines, Path("/s/a.txt"))
    body, question = text.rsplit("\n\n", 1)
    *kept, more, run, copied, bypass = body.split("\n")
    assert question == "Q?" and screen.units(text) <= screen.ROOM
    assert kept == lines[: len(kept)] and len(kept) > 12
    assert more == f"{30 - len(kept)} more lines, all of it in: /s/a.txt"
    assert [run, copied, bypass] == lines[-3:]


def test_a_first_line_over_the_room_still_leaves_the_last_lines():
    text = screen.shown("Q?", ["x" * 3000, "Run this: tuicr", "Copied."], Path("/s/a.txt"))
    assert text == "1 more line, all of it in: /s/a.txt\nRun this: tuicr\nCopied.\n\nQ?"


def test_one_line_over_the_room_is_cut_and_the_question_stays():
    text = screen.shown("Q?", ["\U0001f600" * 1500], Path("/s/a.txt"))
    assert text.startswith("\U0001f600" * 500) and text.endswith("\n\nQ?")
    assert "the rest of it in: /s/a.txt" in text and screen.units(text) <= screen.ROOM
