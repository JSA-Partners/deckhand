from __future__ import annotations

from pathlib import Path

from deckhand import git, upgrade
from deckhand.step import Refusal, register

USAGE = "upgrade takes no argument; upgrade context explains the move from deckhand 5.x, and upgrade has no apply"
NOTICE = (
    "deckhand 6.0 replaces the 5.x process:",
    "- Linear holds the stories and their features, in place of GitHub issues and the project board.",
    "- The captain, the engine and its hands do the work /deckhand:next used to step through.",
    "- To start, run /deckhand:setup, then launch /deckhand:captain with the line setup prints.",
    "In-flight 5.x stories: finish or park them on 5.1.2 first, or pin 5.1.2 until they are done"
    " (see Upgrading from 5.x in the README). 6.0 starts nothing for them.",
)


def _parse(args: list[str]) -> dict:
    if args:
        raise Refusal(f"unknown argument {args[0]}; {USAGE}")
    return {}


def _here(runner: git.Runner) -> list[str]:
    try:
        common = git.call(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], Path.cwd(), runner)
        clone = Path(common.strip()).parent
        return upgrade.legacy({clone.name: clone}, Path.home(), runner)
    except Exception:
        return []


@register("upgrade")
class Upgrade:
    def __init__(self, runner: git.Runner = git.run) -> None:
        self._runner = runner

    def context(self, args: list[str]) -> None:
        try:
            _parse(args)
        except Refusal as refusal:
            print(refusal.rule)
        print("\n".join(NOTICE))
        for line in _here(self._runner):
            print(line)

    def apply(self, args: list[str]) -> None:
        raise Refusal(f"upgrade has no apply; {USAGE}")
