from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

from deckhand import config

TIMEOUT = 120
NO_TERMINAL = "Device not configured"
NO_PROMPT = (
    "git needs a passphrase or password, and its prompt cannot run in the engine or a hand; "
    "load the key into the SSH agent with ssh-add, or use a git credential helper"
)

UNHOOKED = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")

CLAUDE_ENV = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "TERM", "TMPDIR")
CLAUDE_ENV += ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy")
CLAUDE_ENV += ("GIT_SSH_COMMAND", "GIT_SSH", "GIT_CONFIG_GLOBAL", "GIT_ASKPASS", "SSH_ASKPASS")
CLAUDE_ENV += ("NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "SSL_CERT_DIR", "AWS_REGION", "AWS_PROFILE", "CLOUD_ML_REGION")
CLAUDE_ENV_PREFIXES = ("LC_", "XDG_", "ANTHROPIC_", "CLAUDE_", "DECKHAND_")
# A running Claude Code session sets these for itself; a process started under it would take them as its own.
SESSION_ENV = frozenset(
    {
        "CLAUDE_CODE_BRIDGE_SESSION_ID",
        "CLAUDE_CODE_CHILD_SESSION",
        "CLAUDE_CODE_ENTRYPOINT",
        "CLAUDE_CODE_EXECPATH",
        "CLAUDE_CODE_MESSAGING_SOCKET",
        "CLAUDE_CODE_MESSAGING_TOKEN",
        "CLAUDE_CODE_SESSION_ATTENDED",
        "CLAUDE_CODE_SESSION_ID",
        "CLAUDE_CODE_SSE_PORT",
        "CLAUDE_EFFORT",
        "CLAUDE_ENV_FILE",
        "CLAUDE_PID",
        "CLAUDE_PLUGIN_DATA",
        "CLAUDE_PLUGIN_ROOT",
        "CLAUDE_PROJECT_DIR",
    }
)
Runner = Callable[..., subprocess.CompletedProcess[str]]


UNTRUSTED = (
    "{} is on no trusted PATH directory; deckhand skips empty, relative, temp, state, clone and worktree entries"
)


# A directory a hand can write must never supply a program deckhand runs outside the sandbox.
def _untrusted_roots(extra: Iterable[Path] = ()) -> list[Path]:
    from deckhand import answers

    roots = [Path(tempfile.gettempdir()), Path("/tmp"), answers.state_dir()]
    if os.environ.get("TMPDIR"):
        roots.append(Path(os.environ["TMPDIR"]))
    roots += [*config.local().clones.values(), *extra]
    return [root.expanduser().resolve() for root in roots]


def _trusted(directory: Path, untrusted: list[Path]) -> bool:
    resolved = directory.resolve()
    return not any(resolved.is_relative_to(root) for root in untrusted)


def trusted_path(extra: Iterable[Path] = ()) -> str:
    untrusted = _untrusted_roots(extra)
    kept: list[str] = []
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if os.path.isabs(entry) and entry not in kept and _trusted(Path(entry), untrusted):
            kept.append(entry)
    return os.pathsep.join(kept)


def program(name: str, search: str) -> str:
    if os.path.isabs(name):
        found = name if _trusted(Path(name).parent, _untrusted_roots()) else None
    else:
        found = shutil.which(name, path=search) if search and os.sep not in name else None
    if found is None:
        raise GitError(name, -1, UNTRUSTED.format(name))
    return found


SECRET_SUFFIXES = ("_TOKEN", "_KEY", "_SECRET", "_PASSWORD", "_PASSPHRASE")


def secret(name: str) -> bool:
    return name.startswith("ANTHROPIC_") or name.endswith(SECRET_SUFFIXES)


def passed(name: str) -> bool:
    return (name in CLAUDE_ENV or name.startswith(CLAUDE_ENV_PREFIXES)) and name not in SESSION_ENV


# A hand inherits the engine's environment, so a claude process gets only what it needs; git may authenticate by it.
def environment(program: str, search: str) -> dict[str, str]:
    from deckhand import answers

    held = {**os.environ, "PATH": search}
    if program == "claude":
        return {k: v for k, v in held.items() if passed(k)}
    if "SSH_AUTH_SOCK" not in held and (socket := agent_socket(answers.state_dir())):
        held["SSH_AUTH_SOCK"] = socket
    return held


AGENT_FILE = "ssh-agent"


def record_agent(state: Path, environ: Mapping[str, str]) -> None:
    path = state / AGENT_FILE
    path.unlink(missing_ok=True)
    if environ.get("SSH_AUTH_SOCK"):
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as handle:
            handle.write(environ["SSH_AUTH_SOCK"])


def agent_socket(state: Path) -> str | None:
    try:
        return (state / AGENT_FILE).read_text().strip() or None
    except (OSError, UnicodeDecodeError):
        return None


def run(
    argv: list[str], cwd: Path | None = None, stdin: str | None = None, alone: bool = False, timeout: float = TIMEOUT
) -> subprocess.CompletedProcess[str]:
    command = " ".join(argv[:2])
    search = trusted_path()
    found = program(argv[0], search)
    full = [found, *UNHOOKED, *argv[1:]] if argv[0] == "git" else [found, *argv[1:]]
    try:
        return subprocess.run(
            full,
            env=environment(argv[0], search),
            # Without a directory, gh and claude would run git in a repository a hand may have planted.
            cwd=cwd or Path.home(),
            input=stdin,
            stdin=subprocess.DEVNULL if stdin is None else None,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
            start_new_session=alone,
        )
    except subprocess.TimeoutExpired:
        raise GitError(command, -1, f"timed out after {timeout} seconds") from None
    except FileNotFoundError:
        raise GitError(command, -1, f"{argv[0]} not found") from None
    except OSError as error:
        raise GitError(command, -1, f"{argv[0]} could not run: {error.strerror or error}") from None


def point(fd: int, path: str | Path, flags: int = os.O_WRONLY) -> None:
    target = os.open(path, flags, 0o600)
    try:
        os.dup2(target, fd)
    finally:
        os.close(target)


# For a process that owns a terminal: Ctrl-C there never reaches the child, and the child never reads its keys.
def alone(
    argv: list[str], cwd: Path | None = None, stdin: str | None = None, timeout: float = TIMEOUT
) -> subprocess.CompletedProcess[str]:
    return run(argv, cwd, "" if stdin is None else stdin, alone=True, timeout=timeout)


class GitError(Exception):
    def __init__(self, command: str, code: int, stderr_tail: str) -> None:
        stderr_tail = NO_PROMPT if NO_TERMINAL in stderr_tail else stderr_tail
        super().__init__(f"{command} failed with exit code {code}: {stderr_tail}")
        self.command = command
        self.code = code
        self.stderr_tail = stderr_tail
