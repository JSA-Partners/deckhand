from __future__ import annotations

import importlib
import os
import pkgutil
import sys

from deckhand import config, crew, steps
from deckhand.git import GitError
from deckhand.linear.client import LinearError
from deckhand.step import REGISTRY, VERBS, Refusal, hand_may_apply, hand_role
from deckhand.store import open as store_open


def _load_steps() -> None:
    for module in pkgutil.iter_modules(steps.__path__):
        try:
            importlib.import_module(f"{steps.__name__}.{module.name}")
        except Exception as problem:
            print(f"deckhand: cannot load step {module.name}: {problem}", file=sys.stderr)


def _sandboxed() -> bool:
    try:
        os.listdir(config.config_dir())
    except PermissionError:
        return True
    except OSError:
        return False
    return False


def _silence_stdout() -> None:
    devnull = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(devnull, sys.stdout.fileno())
    except (OSError, ValueError):
        pass
    finally:
        os.close(devnull)


def main(argv: list[str]) -> int:
    try:
        return _main(argv)
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        _silence_stdout()
        return 0
    finally:
        store_open.flush()


def _main(argv: list[str]) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    _load_steps()
    hand = hand_role()
    if hand and _sandboxed():
        print(
            "deckhand: deckhand ran inside the sandbox: run it as one bare command, not after export, ; , | or a loop",
            file=sys.stderr,
        )
        return 1
    if hand and argv[1:2] == ["apply"] and not hand_may_apply(argv[0], argv[2:]):
        print(f"deckhand: a hand cannot run {argv[0]} apply; leave it for the person's captain", file=sys.stderr)
        return 1
    if not argv or argv[0] not in REGISTRY:
        name = argv[0] if argv else ""
        print(f"deckhand: unknown command {name!r}", file=sys.stderr)
        return 2
    if len(argv) < 2 or argv[1] not in VERBS:
        print(f"deckhand: {argv[0]} takes one of {', '.join(VERBS)}", file=sys.stderr)
        return 2
    command, verb, args = REGISTRY[argv[0]], argv[1], argv[2:]
    if verb == "context":
        try:
            getattr(command, verb)(args)
        except crew.Unpicked as unpicked:
            print(f"deckhand: {argv[0]} context: {crew.MANY}")
            for name, id in unpicked.open:
                print(f"open: {name} {id}")
            print(crew.PASS_PROJECT)
        except Refusal as refusal:
            print(f"deckhand: {argv[0]} context: {refusal.rule}")
        except GitError as error:
            print(f"deckhand: {argv[0]} context: {error.command} failed (exit {error.code}): {error.stderr_tail}")
        except LinearError as error:
            print(f"deckhand: {argv[0]} context could not be read: {error.code}: {error.message}")
        except BrokenPipeError:
            raise
        except Exception as problem:
            print(f"deckhand: {argv[0]} context could not be read: {type(problem).__name__}")
        return 0
    try:
        getattr(command, verb)(args)
    except Refusal as refusal:
        print(f"deckhand: {refusal.rule}", file=sys.stderr)
        return 1
    except LinearError as error:
        print(f"deckhand: {error.code}: {error.message}", file=sys.stderr)
        return 1
    except GitError as error:
        print(f"deckhand: {argv[0]} failed (exit {error.code}): {error.stderr_tail}", file=sys.stderr)
        return 1
    except BrokenPipeError:
        raise
    except Exception as problem:
        print(f"deckhand: {argv[0]} apply failed: {type(problem).__name__}", file=sys.stderr)
        return 1
    return 0
