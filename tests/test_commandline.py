from __future__ import annotations

import pytest

from deckhand.commandline import chains_deckhand, unquoted


def test_unquoted_blanks_quoted_text_and_keeps_its_length():
    command = """git commit -m "fix: gh pr edit" && echo 'x'"""
    assert unquoted(command) == """git commit -m "fix: gh pr edit" && echo    """
    assert unquoted(command, double=True) == "git commit -m " + " " * len('"fix: gh pr edit"') + " && echo    "
    assert len(unquoted(command, double=True)) == len(command)


@pytest.mark.parametrize(
    "command",
    [
        "deckhand build apply ACME-1 commit --message F && git show --stat HEAD",
        "git status --short; git log --oneline -1; deckhand build apply ACME-1 commit --message F",
        "deckhand review context ACME-1 --stage plan 2>&1 | head -5",
        "FOO=1 deckhand build context ACME-1",
        "echo $(deckhand build context ACME-1)",
        'echo "$(deckhand build context ACME-1)"',
        "if true; then deckhand build context ACME-1; fi",
        "ls\ndeckhand build context ACME-1",
        "deckhand review context ACME-1 --stage plan > /tmp/x/plan-round5-scope.md",
        "deckhand build context ACME-1 >> out.txt",
        "deckhand build context ACME-1 < in.txt",
        "deckhand build context ACME-1 2>/dev/null",
        'deckhand review apply ACME-1 resolve --stage plan --accept a1 --reason "opens with d=\\$(mktemp -d)"',
        'deckhand ask apply ACME-1 --reason "see `ls`"',
        "deckhand build context ACME-1 && git show",
        "deckhand build context ACME-1 | deckhand x context",
        "timeout 60 deckhand build context ACME-1",
        "nice deckhand build context ACME-1",
        "nohup deckhand build context ACME-1",
        "xargs deckhand build context",
        "{ deckhand build context ACME-1; }",
        "! deckhand build context ACME-1",
    ],
)
def test_a_deckhand_run_with_anything_around_it_is_chained(command: str) -> None:
    assert chains_deckhand(command)


@pytest.mark.parametrize(
    "command",
    [
        "deckhand build context ACME-1",
        "deckhand build context ACME-1 2>&1",
        "deckhand",
        "deckhand ask apply ACME-1 --file '/tmp/a b; c'",
        "grep -rn deckhand skills; ls",
        "git log --format='deckhand; x' && ls",
        "echo deckhand && ls",
        "cat .claude/deckhand.toml | head",
        "cat <<EOF\nls; deckhand build context ACME-1\nEOF",
        "deckhand build context ACME-1; deckhand implplan context ACME-1",
        "deckhand implplan apply ACME-1 --plan P --manifest M && deckhand review context ACME-1 --stage plan",
        "deckhand build context ACME-1 || deckhand ask context ACME-1",
        'deckhand review apply ACME-1 resolve --accept a1 --reason "uses \\$0 and 50%; fine"',
        'git commit -m "fix: a; deckhand b"',
        'grep -E "err|deckhand failed" log',
        'echo "(deckhand x)"',
    ],
)
def test_a_bare_deckhand_run_or_a_mention_is_not_chained(command: str) -> None:
    assert not chains_deckhand(command)
