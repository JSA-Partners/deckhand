from __future__ import annotations

from deckhand import talk

ONE = {"id": "p1", "location": "src/a.py:1", "path": "src/a.py", "content": "Why this name?"}
TWO = {"id": "p2", "location": "src/a.py:2", "path": "src/a.py", "content": "Rename it."}


def test_a_sent_comment_is_held_back_and_a_new_one_goes_through():
    mark = talk.sent_record([], "s1", "sha1", [ONE], "person:sess")
    assert talk.unsent([ONE, TWO], [mark], "s1", "sha1") == [TWO]


def test_an_edited_comment_goes_through_again():
    mark = talk.sent_record([], "s1", "sha1", [ONE], "person:sess")
    edited = ONE | {"content": "Why this name, and not total?"}
    assert talk.unsent([edited], [mark], "s1", "sha1") == [edited]


def test_marks_add_up_and_hold_only_for_their_review_commit():
    first = talk.sent_record([], "s1", "sha1", [ONE], "person:sess")
    both = talk.sent_record([first], "s1", "sha1", [TWO], "person:sess")
    assert talk.unsent([ONE, TWO], [both], "s1", "sha1") == []
    assert talk.unsent([ONE, TWO], [both], "s1", "sha2") == [ONE, TWO]
