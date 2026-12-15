from __future__ import annotations

import os
import shlex
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from deckhand import clipboard, config, git, process
from deckhand.step import Refusal, hand_role
from deckhand.store.local import default_path
from deckhand.store.state import LocalState, alive

OPENED = "opened in a new tab: {}"
WAIT = 5.0
REQUEST = "clipboard"
ONCE = "opened-once:"
STARTED = "started-tab:"
EVERY = 1.0
FRESH_FOR = 60.0
OPEN, COPY, PENDING = "opened", "copied", "pending"
CARRIED = ("SSH_AUTH_SOCK", "CLAUDE_CONFIG_DIR")
SETTLE_FOR = 3.0
POLL = 0.2

NAMES = {"tmux": "tmux", "kitty": "kitty", "wezterm": "WezTerm"}
SCRIPTED = {"ghostty": "Ghostty", "iTerm.app": "iTerm2", "Apple_Terminal": "Terminal"}
# Each value reaches AppleScript as an argument of the run handler, so none is ever quoted into script text.
SCRIPTS = {
    "Ghostty": (
        "on run argv",
        'tell application "Ghostty"',
        "set cfg to new surface configuration",
        "set command of cfg to item 1 of argv",
        "if (count of argv) > 1 then set initial working directory of cfg to item 2 of argv",
        "new tab in front window with configuration cfg",
        "end tell",
        "end run",
    ),
    "iTerm2": (
        "on run argv",
        'tell application "iTerm2" to tell current window to create tab with default profile command (item 1 of argv)',
        "end run",
    ),
    "Terminal": ("on run argv", 'tell application "Terminal" to do script (item 1 of argv)', "end run"),
}

KITTY_OFF = "tabs: kitty remote control is off, so deckhand copies each line"
KITTY_ONCE = "to let deckhand open kitty tabs, run this once in any shell"
KITTY_RESTART = "then quit kitty fully and reopen it; /deckhand:captain in any session opens the captain's tab"
# Wrapped in sh with no single quote or backslash pair inside, so fish, zsh and bash all pass it through unchanged.
KITTY_SCRIPT = (
    'dir="$HOME/.config/kitty"; '
    'if grep -qs "^allow_remote_control" "$dir/kitty.conf"; '
    'then echo "kitty.conf already sets allow_remote_control; left as is"; exit 0; fi; '
    'umask 077; mkdir -p "$dir" && pw=$(openssl rand -hex 24) && '
    'printf "%s\\n" "$pw" > "$dir/rc-pass" && chmod 600 "$dir/rc-pass" && '
    'printf "\\n# deckhand opens tabs\\nallow_remote_control password\\nlisten_on unix:kitty\\n'
    'remote_control_password \\"%s\\" launch\\n" "$pw" >> "$dir/kitty.conf"'
)
KITTY_SETUP = shlex.join(["sh", "-c", KITTY_SCRIPT])


def shown(argv: Sequence[str], cwd: Path | None) -> str:
    joined = shlex.join(argv)
    return f"cd {shlex.quote(str(cwd))} && {joined}" if cwd is not None else joined


def backend(env: Mapping[str, str]) -> str | None:
    if env.get("TMUX"):
        return "tmux"
    if env.get("KITTY_LISTEN_ON"):
        return "kitty"
    if env.get("WEZTERM_PANE"):
        return "wezterm"
    return SCRIPTED.get(env.get("TERM_PROGRAM", ""))


def opener(argv: list[str], cwd: Path | None, title: str, env: Mapping[str, str]) -> list[str] | None:
    name, there = backend(env), [] if cwd is None else [str(cwd)]
    if name == "tmux":
        after = ["-a", "-t", env["TMUX_PANE"]] if env.get("TMUX_PANE") else []
        return ["tmux", "new-window", "-d", *after, *_flag("-c", there), "-n", title, "--", *argv]
    if name == "kitty":
        match = ["--match", f"window_id:{env['KITTY_WINDOW_ID']}"] if env.get("KITTY_WINDOW_ID") else []
        launch = [
            "launch",
            "--type=tab",
            "--keep-focus",
            "--hold",
            *match,
            *_flag("--cwd", there),
            "--tab-title",
            title,
        ]
        return ["kitten", "@", "--to", env["KITTY_LISTEN_ON"], *launch, "--", *argv]
    if name == "wezterm":
        return ["wezterm", "cli", "spawn", *_flag("--cwd", there), "--", *argv]
    if name is None:
        return None
    script = [word for line in SCRIPTS[name] for word in ("-e", line)]
    if name == "Ghostty":
        return ["osascript", *script, shlex.join(argv), *there]
    entered = f"cd {shlex.quote(there[0])} && exec {shlex.join(argv)}" if there else f"exec {shlex.join(argv)}"
    return ["osascript", *script, shlex.join(["/bin/sh", "-c", entered])]


def _flag(name: str, there: list[str]) -> list[str]:
    return [name, *there] if there else []


# A terminal started from the Dock gives a tab a bare PATH, so the tab gets the PATH deckhand trusts here.
def _resolved(argv: Sequence[str], env: Mapping[str, str]) -> list[str]:
    kept = [f"{name}={env[name]}" for name in CARRIED if env.get(name)]
    return ["/usr/bin/env", f"PATH={process.trusted_path()}", *kept, *argv]


def _wanted() -> bool:
    try:
        return config.local().open_tabs
    except Refusal:
        return False


def ready(env: Mapping[str, str]) -> bool:
    return not hand_role() and backend(env) is not None and _wanted()


def opened(
    argv: Sequence[str], cwd: Path | None, title: str, runner: git.Runner, env: Mapping[str, str] | None = None
) -> bool:
    env = os.environ if env is None else env
    if not ready(env):
        return False
    command = opener(_resolved(argv, env), cwd, title, env)
    if command is None:
        return False
    try:
        return runner(command, None, None, timeout=WAIT).returncode == 0
    except git.GitError:
        return False


def open_tab(
    argv: Sequence[str],
    cwd: Path | None,
    title: str,
    runner: git.Runner,
    env: Mapping[str, str] | None = None,
    copy: bool = True,
) -> str:
    line = shown(argv, cwd)
    if opened(argv, cwd, title, runner, env):
        return OPENED.format(line)
    return clipboard.copy(line, runner) if copy else f"copy this: {line}"


# A line run again, as a stray context in a terminal might be, is printed but never opened or copied twice.
# A line only copied is opened once a terminal deckhand can open is there.
def open_once(
    argv: Sequence[str],
    cwd: Path | None,
    title: str,
    key: str,
    runner: git.Runner,
    env: Mapping[str, str] | None = None,
    copy: bool = True,
) -> str:
    line, env = shown(argv, cwd), os.environ if env is None else env
    try:
        with LocalState(default_path()) as rows:
            held = rows.get(f"{ONCE}{key}")
            if isinstance(held, dict) and held.get("text") == line and (held.get("opened") or not ready(env)):
                return f"copy this: {line}"
            said = open_tab(argv, cwd, title, runner, env, copy)
            if not said.startswith("copy this:"):
                rows.put(f"{ONCE}{key}", {"text": line, "opened": said.startswith("opened")})
            return said
    except Refusal:
        return f"copy this: {line}"


def readiness(env: Mapping[str, str]) -> str:
    if not _wanted():
        return "tabs: off in config, so deckhand copies each line"
    name = backend(env)
    if name in NAMES:
        return f"tabs: deckhand opens them in {NAMES[name]}"
    if name is not None:
        return f"tabs: deckhand opens them in {name}; macOS asks once to allow it"
    if env.get("KITTY_WINDOW_ID"):
        return KITTY_OFF
    return "tabs: deckhand cannot open tabs in this terminal, so it copies each line"


def kitty_setup(env: Mapping[str, str]) -> str | None:
    on = env.get("KITTY_WINDOW_ID") and backend(env) is None and _wanted()
    return KITTY_SETUP if on else None


def report(env: Mapping[str, str]) -> list[str]:
    setup = kitty_setup(env)
    return [readiness(env), *([f"{KITTY_ONCE}: {setup}", KITTY_RESTART] if setup else [])]


def here() -> Path | None:
    try:
        return Path.cwd()
    except OSError:
        return None


# An engine or captain shows it runs only seconds after its tab opens, so until then the tab counts as open.
def just_opened(title: str, now: float) -> bool:
    try:
        with LocalState(default_path()) as rows:
            held = rows.get(f"{STARTED}{title}")
    except Refusal:
        return False
    return isinstance(held, dict) and now - float(held.get("at", 0)) <= FRESH_FOR


def _started(title: str, now: float) -> None:
    try:
        with LocalState(default_path()) as rows:
            rows.put(f"{STARTED}{title}", {"at": now})
    except Refusal:
        return


# Only the last line is copied, so an earlier copy is never overwritten unseen.
def start_tabs(
    tabs: list[tuple[list[str], str]],
    cwd: Path | None,
    runner: git.Runner,
    env: Mapping[str, str] | None = None,
    now: float | None = None,
) -> list[str]:
    env, now = os.environ if env is None else env, time.time() if now is None else now
    setup = kitty_setup(env)
    if setup is not None:
        lines = [f"copy this: {shown(argv, cwd)}" for argv, _ in tabs]
        return [KITTY_OFF, *lines, f"{KITTY_ONCE}; {clipboard.copy(setup, runner)}", KITTY_RESTART]
    said = [readiness(env)]
    for i, (argv, title) in enumerate(tabs):
        said.append(open_tab(argv, cwd, title, runner, env, i == len(tabs) - 1))
        if said[-1].startswith("opened"):
            _started(title, now)
    return said


# The engine runs in the person's own terminal tab, so it opens or copies the line, and only what it did is told.
def ask_engine(argv: Sequence[str], cwd: Path | None, title: str, now: float) -> None:
    line = shown(argv, cwd)
    try:
        with LocalState(default_path()) as rows:
            held = rows.get(REQUEST)
            if held is not None and held.get("text") == line and now - float(held.get("at", 0)) <= FRESH_FOR:
                return
            where = None if cwd is None else str(cwd)
            rows.put(
                REQUEST, {"text": line, "argv": list(argv), "cwd": where, "title": title, "at": now, "tried": False}
            )
    except Refusal:
        return


def serve(runner: git.Runner, now: float, env: Mapping[str, str] | None = None) -> None:
    with LocalState(default_path()) as rows:
        held = rows.get(REQUEST)
        if held is None or held.get("tried"):
            return
        # A request the engine reaches late is dropped, so no tab opens and no clipboard is overwritten minutes on.
        if now - float(held.get("at", 0)) > FRESH_FOR:
            rows.swap(REQUEST, held, held | {"tried": True, "said": ""})
            return
        claimed = held | {"tried": True}
        if not rows.swap(REQUEST, held, claimed):
            return
        rows.swap(REQUEST, claimed, claimed | {"said": _hand_off(held, runner, env), "said_at": now})


def _hand_off(held: dict, runner: git.Runner, env: Mapping[str, str] | None) -> str:
    argv, cwd, text = held.get("argv"), held.get("cwd"), str(held.get("text", ""))
    if isinstance(argv, list) and argv and all(isinstance(word, str) for word in argv):
        where = Path(cwd) if isinstance(cwd, str) else None
        if opened(argv, where, str(held.get("title", "")), runner, env):
            return OPEN
    return COPY if clipboard.copied(text, runner) else ""


# A tab the engine opened for this line stays told; a copy is told only while it is fresh.
def engine_said(line: str, now: float | None = None) -> str:
    try:
        with LocalState(default_path()) as rows:
            held, beat = rows.get(REQUEST), rows.heartbeat()
    except Refusal:
        return ""
    if held is None or held.get("text") != line:
        return ""
    at, said = time.time() if now is None else now, held.get("said")
    # Only an engine that runs will serve the request, so without one the person runs the line.
    if said is None:
        fresh = at - float(held.get("at", 0)) <= FRESH_FOR
        return PENDING if fresh and beat is not None and alive(beat[1], at) else ""
    if said == OPEN:
        return OPEN
    return COPY if said == COPY and at - float(held.get("said_at", 0)) <= FRESH_FOR else ""


# The engine polls once a second, so a dialog built just after the request waits briefly for its answer.
def settled(line: str, sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> str:
    end, said = clock() + SETTLE_FOR, engine_said(line)
    while said == PENDING and clock() < end:
        sleep(POLL)
        said = engine_said(line)
    return said


def forget(key: str) -> None:
    try:
        with LocalState(default_path()) as rows:
            rows.drop(f"{ONCE}{key}")
    except Refusal:
        return
