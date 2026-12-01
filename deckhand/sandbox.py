from __future__ import annotations

import os
import sys
import tempfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from deckhand.config import LocalConfig, check_entries
from deckhand.step import Refusal

CREDENTIALS = (".ssh", ".git-credentials", ".netrc", ".config/git/credentials", ".gnupg", ".aws", ".config/gcloud")
NEVER_READ = (*CREDENTIALS, ".npmrc", ".docker", ".kube", ".config/doctl", "Library/Application Support/doctl")
NEVER_READ += (".claude.json", ".claude")
DENIED_READS = tuple(name for name in NEVER_READ if name != ".claude")
# Sessions read plugin skills and memory in Claude's folder, so only its login, settings and history are denied.
CLAUDE_DENIED = (".credentials.json", "settings.json", "settings.local.json", "history.jsonl", ".claude.json")
NEVER_WRITE = (".gitconfig", ".config/git", ".zshrc", ".zshenv", ".zprofile", ".zlogin", ".zlogout", ".config/zsh")
NEVER_WRITE += (".bashrc", ".bash_profile", ".bash_login", ".profile", ".config/fish")
NEVER_WRITE += (".local/share/fish/vendor_conf.d", "Library/LaunchAgents")
WILDCARDS = frozenset("*?[")
TEMP = (*map(Path, ("/tmp", "/private/tmp", "/var/folders", "/private/var/folders")), Path(tempfile.gettempdir()))


@dataclass(frozen=True)
class Protected:
    secrets: tuple[Path, ...]
    state: tuple[Path, ...]


def forms(*paths: Path) -> list[Path]:
    found: list[Path] = []
    for path in paths:
        given = path.expanduser().absolute()
        if WILDCARDS & set(str(given)):
            raise Refusal(f"{given}: a path holding *, ? or [ reads as a wildcard in the sandbox; move it")
        for form in (given, given.resolve()):
            if form not in found:
                found.append(form)
    return found


# The macOS file system ignores case, so a path compares by its folded text there.
def _key(path: Path) -> Path:
    return Path(str(path).casefold()) if sys.platform == "darwin" else path


def _holds(outer: Path, inner: Path) -> bool:
    return _key(inner).is_relative_to(_key(outer))


def _write_base(entry: str) -> Path:
    cut = min((entry.index(c) for c in WILDCARDS if c in entry), default=len(entry))
    return Path(
        entry[:cut] if cut == len(entry) or entry[cut - 1] == "/" else os.path.dirname(entry[:cut])
    ).expanduser()


def _never_read(protected: Protected, *more: Path) -> Callable[[Path], Path | None]:
    home = forms(Path.home())
    claude = (claude_dir(), claude_dir() / ".claude.json")
    secrets = [*protected.secrets, *forms(*(Path.home() / name for name in NEVER_READ), *claude, *more)]

    def opened(path: Path) -> Path | None:
        if any(_key(path) == _key(root) for root in home):
            return path
        return next((secret for secret in secrets if _holds(path, secret) or _holds(secret, path)), None)

    return opened


def _clean(paths: Iterable[Path], opened: Callable[[Path], Path | None]) -> list[Path]:
    return forms(*(path for path in paths if not any(opened(form) for form in forms(path))))


def claude_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()


def plugin_root() -> Path:
    plugin = os.environ.get("DECKHAND_PLUGIN_DIR")
    return Path(plugin) if plugin else Path(__file__).resolve().parent.parent


# Git, a shell and launchd run what their config names, and deckhand's push and the plugin run outside the sandbox.
def _check_sandbox_write(local: LocalConfig, protected: Protected, worktrees: list[Path]) -> None:
    opened = _never_read(protected, *protected.state, plugin_root(), *(Path.home() / name for name in NEVER_WRITE))
    bases = [_write_base(entry) for entry in local.sandbox_write]
    for entry, base in zip(local.sandbox_write, bases, strict=True):
        if (path := next(filter(None, map(opened, forms(base))), None)) is not None:
            raise Refusal(f"sandbox_write entry {entry} would open {path}, which a hand must never write")
    # A hand could make a missing entry, or one in a place it writes, a link to a protected path.
    missing = (entry for entry, base in zip(local.sandbox_write, bases, strict=True) if not base.exists())
    if (entry := next(missing, None)) is not None:
        raise Refusal(f"sandbox_write entry {entry} does not exist, so a hand could plant a link there")
    for index, (entry, base) in enumerate(zip(local.sandbox_write, bases, strict=True)):
        own, others = forms(base), forms(*bases[:index], *bases[index + 1 :])
        inside = (o for o in others if any(_holds(o, form) and _key(o) != _key(form) for form in own))
        if (outer := next(inside, None)) is not None:
            raise Refusal(f"sandbox_write entry {entry} sits inside {outer}, where a hand could plant a link")
        places = forms(*worktrees, *(clone / ".worktrees" for clone in local.clones.values()), *TEMP)
        if (outer := next((o for o in places if any(_holds(o, form) for form in own)), None)) is not None:
            raise Refusal(f"sandbox_write entry {entry} is or sits inside {outer}, where a hand could plant a link")
        # Deckhand's own git runs a clone's hooks and config outside the sandbox.
        held = (c for c in forms(*local.clones.values()) if any(_holds(c, form) or _holds(form, c) for form in own))
        if (clone := next(held, None)) is not None:
            raise Refusal(f"sandbox_write entry {entry} would open {clone}, which a hand must never write")


def _writable(local: LocalConfig, worktrees: Iterable[Path]) -> list[Path]:
    return forms(*local.clones.values(), *worktrees, *map(_write_base, local.sandbox_write))


def check_sandbox_read(local: LocalConfig, protected: Protected, worktrees: Iterable[Path] = ()) -> None:
    check_entries(local)
    worktrees = list(worktrees)
    _check_sandbox_write(local, protected, worktrees)
    opened = _never_read(protected)
    writable = _writable(local, worktrees)
    for entry in local.sandbox_read:
        given = forms(Path(entry))
        if (secret := next(filter(None, map(opened, given)), None)) is not None:
            raise Refusal(f"sandbox_read entry {entry} would open {secret}, which a hand must never read")
        if (held := next((path for path in writable if any(_holds(form, path) for form in given)), None)) is not None:
            raise Refusal(f"sandbox_read entry {entry} would make {held} unwritable to a hand")


def _path_in_home(env: Mapping[str, str]) -> list[Path]:
    home = forms(Path.home())
    on_path = [Path(entry) for entry in env.get("PATH", "").split(os.pathsep) if entry]
    return [path for path in on_path if any(_holds(root, path.resolve()) for root in home)]


# Reads in home are blocked, so the state, the plugin and the hand's own PATH directories there are reopened.
def readable(local: LocalConfig, env: Mapping[str, str], protected: Protected, worktrees: Iterable[Path]) -> list[Path]:
    plugin = os.environ.get("DECKHAND_PLUGIN_DIR")
    writable = _writable(local, worktrees)
    # A reopened path is denied writes, so a PATH directory that holds a writable path is left out.
    kept = [path for path in _path_in_home(env) if not any(_holds(f, w) for f in forms(path) for w in writable)]
    reach = [*protected.state, *([Path(plugin)] if plugin else []), *kept, *map(Path, local.sandbox_read)]
    return _clean(reach, _never_read(protected))


def _linked_out(folder: Path) -> Iterable[Path]:
    own = folder.resolve()
    for program in folder.iterdir() if folder.is_dir() else ():
        try:
            target = program.resolve()
        except (OSError, RuntimeError):
            continue
        if target.is_file() and os.access(target, os.X_OK) and not _holds(own, target):
            yield target.parent


# A toolchain's PATH program often links into a versions folder elsewhere in home, which a hand cannot read.
def suggested_reads(env: Mapping[str, str], local: LocalConfig, protected: Protected) -> list[Path]:
    check_entries(local)
    home, reach, opened = forms(Path.home()), readable(local, env, protected, ()), _never_read(protected)
    found = {path for folder in _path_in_home(env) for path in _linked_out(folder)}
    kept = [path for path in found if any(_holds(root, path) for root in home)]
    writable = _writable(local, ())
    kept = [path for path in kept if not any(_holds(root, path) for root in [*reach, *writable])]
    kept = [path for path in kept if not any(_holds(path, held) for held in writable)]
    return sorted(path for path in kept if not any(map(opened, forms(path))))


def writable_in_home(local: LocalConfig, protected: Protected) -> list[Path]:
    home = forms(Path.home())
    bases = [base for base in map(_write_base, local.sandbox_write) if any(_holds(root, base) for root in home)]
    return _clean(bases, _never_read(protected))


# The plugin's code runs outside the sandbox through the exempt deckhand command, so a hand must never write it.
def refuse_plugin_in_reach(clone: Path, worktree: Path, local: LocalConfig) -> None:
    plugin = os.environ.get("DECKHAND_PLUGIN_DIR")
    named = [(f"clone {label}", path) for label, path in [*local.clones.items(), (str(clone), clone)]]
    for held, path in [*named, (f"the worktree {worktree}", worktree)] if plugin else []:
        if any(_holds(outer, inner) for outer in forms(Path(plugin)) for inner in forms(path)):
            raise Refusal(f"the plugin dir {plugin} holds {held}; run deckhand from a separate checkout")


# Exempt commands resolve through PATH, so a writable PATH directory would run planted code unsandboxed.
def refuse_path_writes(sandbox_write: list[str], search_path: str) -> None:
    dirs = [Path(entry).resolve() for entry in search_path.split(os.pathsep) if entry]
    for entry in sandbox_write:
        root = _write_base(entry).resolve()
        for found in dirs:
            if _holds(root, found):
                raise Refusal(
                    f"sandbox_write entry {entry} holds {found}, a PATH directory a hand could plant a command in"
                )
