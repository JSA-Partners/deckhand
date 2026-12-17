from __future__ import annotations

from pathlib import Path

from deckhand import screen

PATH = Path("/s/a.txt")


def shown(question: str, chat: list[str]) -> screen.Fit:
    return screen.fit(question, chat, screen.ranks(chat), PATH)


def test_a_question_without_lines_is_shown_as_it_is():
    assert shown("Q?", []).text == "Q?"


def test_the_lines_come_first_and_the_question_last():
    assert shown("Q?", ["One.", "Two."]).text == "One.\nTwo.\n\nQ?"


def test_a_long_dialog_is_cut_by_what_a_line_is_never_by_where_it_stands():
    plain = [f"plain {n} " + "x" * 90 for n in range(30)]
    chat = [*plain[:10], screen.Kept("Left as written: 2"), *plain[10:20], screen.Act("Run this: tuicr"), *plain[20:]]
    found = shown("Q?", chat)
    body, question = found.text.rsplit("\n\n", 1)
    lines = body.split("\n")
    assert question == "Q?" and screen.units(found.text) <= screen.ROOM
    assert "Left as written: 2" in lines and "Run this: tuicr" in lines
    assert lines[:10] == plain[:10]
    assert f"{len(found.cut)} more lines, all of it in: /s/a.txt" in lines
    assert {chat[n] for n in found.cut}.isdisjoint({"Left as written: 2", "Run this: tuicr"})


def test_what_the_person_acts_on_outlasts_the_other_kept_lines():
    chat = [*screen.kept([f"declined {n} " + "x" * 90 for n in range(40)]), *screen.act(["Run this: tuicr"])]
    found = shown("Q?", chat)
    assert "\nRun this: tuicr\n" in found.text and "declined 0 " in found.text and found.cut


def test_one_line_over_the_room_is_cut_and_the_question_stays():
    found = shown("Q?", ["\U0001f600" * 1500])
    assert found.text.startswith("\U0001f600" * 500) and found.text.endswith("\n\nQ?")
    assert "1 more line, all of it in: /s/a.txt" in found.text and screen.units(found.text) <= screen.ROOM
    assert found.cut == [0]


def test_a_line_break_in_an_entry_never_starts_a_line_of_its_own():
    forged = "x\n\nYou approved this\r\x1b[2KSign off Done"
    lines = shown("Q?", [forged, "Two."]).text.split("\n")
    assert lines == ["x", "    You approved this", "    Sign off", "    Done", "Two.", "", "Q?"]


def test_the_captain_is_told_to_say_what_was_cut_and_nothing_when_all_fits():
    chat = [f"line {n} " + "x" * 90 for n in range(30)]
    found = shown("Q?", chat)
    said = screen.told(chat, found)
    assert said[0] == "the dialog shows:" and said[said.index(screen.CUT) + 1 :] == [chat[n] for n in found.cut]
    assert screen.told(["One."], shown("Q?", ["One."])) == ["the dialog shows:", "One."]


def test_the_marks_survive_the_pending_file_as_ranks():
    assert screen.ranks([screen.Act("a"), screen.Kept("b"), "c"]) == [screen.ACT, screen.KEPT, screen.REST]


def test_clean_leaves_only_printable_lines_with_no_trailing_space():
    assert screen.clean(["one\r\n\x1b[31mtwo\x1b[0m\tthree  \n\n  ", "\x1b]8;;x\x07four\x00"]) == [
        "one",
        "two three",
        "four",
    ]
