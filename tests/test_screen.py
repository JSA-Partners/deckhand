from __future__ import annotations

from pathlib import Path

from deckhand import screen


def test_a_question_without_lines_is_shown_as_it_is():
    assert screen.shown("Q?", [], Path("/s/a.txt")) == "Q?"


def test_the_lines_come_first_and_the_question_last():
    assert screen.shown("Q?", ["One.", "Two."], Path("/s/a.txt")) == "One.\nTwo.\n\nQ?"


def test_lines_over_the_room_end_at_a_whole_line_and_name_the_file_before_the_question():
    lines = [f"line {n} " + "x" * 90 for n in range(30)]
    text = screen.shown("Q?", lines, Path("/s/a.txt"))
    body, question = text.rsplit("\n\n", 1)
    *kept, more = body.split("\n")
    assert question == "Q?" and screen.units(text) <= screen.ROOM
    assert kept == lines[: len(kept)] and len(kept) > 15
    assert more == f"{30 - len(kept)} more lines, all of it in: /s/a.txt"


def test_one_line_over_the_room_is_cut_and_the_question_stays():
    text = screen.shown("Q?", ["\U0001f600" * 1500], Path("/s/a.txt"))
    assert text.startswith("\U0001f600" * 500) and text.endswith("\n\nQ?")
    assert "the rest of it in: /s/a.txt" in text and screen.units(text) <= screen.ROOM
