from __future__ import annotations

from deckhand.commandline import unquoted


def test_unquoted_blanks_quoted_text_and_keeps_its_length():
    command = """git commit -m "fix: gh pr edit" && echo 'x'"""
    assert unquoted(command) == """git commit -m "fix: gh pr edit" && echo    """
    assert unquoted(command, double=True) == "git commit -m " + " " * len('"fix: gh pr edit"') + " && echo    "
    assert len(unquoted(command, double=True)) == len(command)
