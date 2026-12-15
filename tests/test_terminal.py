from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from deckhand import config, terminal
from deckhand.process import GitError
from deckhand.store.local import default_path
from deckhand.store.state import LocalState

TUICR = ["tuicr", "-r", "a..b"]
ODD = Path('/src/it\'s "my" repo')
INSTALLED, SEARCHED = shutil.which, os.environ.get("PATH", "")
KITTY = {"KITTY_LISTEN_ON": "unix:/tmp/kitty-7", "KITTY_WINDOW_ID": "3"}


def engine_up(at: float) -> None:
    with LocalState(default_path()) as rows:
        rows.beat(4242, at)


class Terminal:
    def __init__(self, code: int = 0, times_out: bool = False, reaches: bool = True) -> None:
        self.code, self.times_out, self.reaches, self.held = code, times_out, reaches, ""
        self.calls: list[list[str]] = []
        self.waits: list[float | None] = []

    def __call__(self, argv, cwd=None, stdin=None, timeout=None):
        self.calls.append(argv)
        self.waits.append(timeout)
        if self.times_out:
            raise GitError(" ".join(argv[:2]), -1, f"timed out after {timeout} seconds")
        if argv == ["pbcopy"] and self.reaches:
            self.held = stdin or ""
        out = self.held if argv == ["pbpaste"] else ""
        code = 0 if argv[0] in ("pbcopy", "pbpaste") else self.code
        return subprocess.CompletedProcess(argv, code, out, "")


@pytest.fixture(autouse=True)
def programs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name, path=None: f"/usr/bin/{name}")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")


ENV = ["/usr/bin/env", "PATH=/usr/bin:/bin"]


def opens(env: dict[str, str], cwd: Path | None = Path("/w"), argv: list[str] = TUICR) -> list[str]:
    shell = Terminal()
    said = terminal.open_tab(argv, cwd, "tuicr ACME-1", shell, env)
    assert said == f"opened in a new tab: {terminal.shown(argv, cwd)}"
    return shell.calls[0]


def test_tmux_opens_a_window_beside_the_opener_and_keeps_focus():
    assert opens({"TMUX": "/tmp/tmux-501/default,1,0", "TMUX_PANE": "%4"}) == [
        "tmux", "new-window", "-d", "-a", "-t", "%4", "-c", "/w", "-n", "tuicr ACME-1", "--",
        *ENV, "tuicr", "-r", "a..b",
    ]  # fmt: skip


def test_tmux_wins_over_the_terminal_it_runs_in():
    assert opens({"TMUX": "/tmp/tmux-501/default,1,0", **KITTY})[0] == "tmux"


def test_kitty_opens_a_tab_in_the_openers_window_through_its_socket():
    assert opens(KITTY) == [
        "kitten", "@", "--to", "unix:/tmp/kitty-7", "launch", "--type=tab", "--keep-focus", "--hold",
        "--match", "window_id:3", "--cwd", "/w", "--tab-title", "tuicr ACME-1", "--",
        *ENV, "tuicr", "-r", "a..b",
    ]  # fmt: skip


def test_a_kitty_window_without_remote_control_is_not_a_backend():
    shell = Terminal()
    said = terminal.open_tab(TUICR, None, "tuicr", shell, {"KITTY_WINDOW_ID": "3"})
    assert said == "copied: tuicr -r a..b" and shell.calls == [["pbcopy"], ["pbpaste"]]


def test_wezterm_spawns_a_tab_in_the_cwd():
    assert opens({"WEZTERM_PANE": "0"}) == [
        "wezterm",
        "cli",
        "spawn",
        "--cwd",
        "/w",
        "--",
        *ENV,
        "tuicr",
        "-r",
        "a..b",
    ]


def test_without_a_cwd_no_backend_is_given_one():
    assert opens({"WEZTERM_PANE": "0"}, cwd=None) == ["wezterm", "cli", "spawn", "--", *ENV, *TUICR]


def test_ghostty_takes_the_command_and_the_cwd_as_script_arguments_never_as_script_text():
    called = opens({"TERM_PROGRAM": "ghostty"}, cwd=ODD)
    script, rest = called[:-2], called[-2:]
    assert script[0] == "osascript" and all(word == "-e" for word in script[1::2])
    assert rest == [shlex.join([*ENV, *TUICR]), str(ODD)]
    assert str(ODD) not in " ".join(script) and 'application "Ghostty"' in " ".join(script)


@pytest.mark.parametrize(("program", "app"), [("iTerm.app", "iTerm2"), ("Apple_Terminal", "Terminal")])
def test_iterm2_and_terminal_run_a_shell_that_enters_the_cwd(program: str, app: str):
    called = opens({"TERM_PROGRAM": program}, cwd=ODD)
    assert called[0] == "osascript" and f'application "{app}"' in " ".join(called[:-1])
    shell = shlex.split(called[-1])
    assert shell[:2] == ["/bin/sh", "-c"] and shlex.split(shell[2]) == [
        "cd",
        str(ODD),
        "&&",
        "exec",
        *ENV,
        "tuicr",
        "-r",
        "a..b",
    ]


def test_an_unknown_terminal_copies_the_line():
    shell = Terminal()
    said = terminal.open_tab(TUICR, ODD, "tuicr", shell, {"TERM_PROGRAM": "WarpTerminal"})
    line = f"cd {shlex.quote(str(ODD))} && tuicr -r a..b"
    assert said == f"copied: {line}" and shell.held == line


def test_a_backend_that_fails_falls_back_to_the_clipboard():
    shell = Terminal(code=1)
    assert terminal.open_tab(TUICR, None, "tuicr", shell, KITTY) == "copied: tuicr -r a..b"
    assert shell.calls[0][0] == "kitten" and shell.calls[1:] == [["pbcopy"], ["pbpaste"]]


def test_a_backend_that_times_out_falls_back_and_waits_only_a_few_seconds():
    shell = Terminal(times_out=True)
    assert terminal.open_tab(TUICR, None, "tuicr", shell, KITTY) == "copy this: tuicr -r a..b"
    assert shell.waits[0] == terminal.WAIT and terminal.WAIT <= 10


def test_without_copy_a_line_that_did_not_open_is_only_printed():
    shell = Terminal()
    assert terminal.open_tab(TUICR, None, "tuicr", shell, {}, copy=False) == "copy this: tuicr -r a..b"
    assert shell.calls == []


def test_a_hand_never_opens_a_tab(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    shell = Terminal()
    terminal.open_tab(TUICR, None, "tuicr", shell, KITTY)
    assert "kitten" not in [argv[0] for argv in shell.calls]


def test_the_config_key_turns_tabs_off():
    config.config_dir().mkdir(parents=True)
    (config.config_dir() / config.FILE).write_text("open_tabs = false\n")
    shell = Terminal()
    assert terminal.open_tab(TUICR, None, "tuicr", shell, KITTY) == "copied: tuicr -r a..b"
    assert "kitten" not in [argv[0] for argv in shell.calls]


def test_open_once_opens_each_distinct_line_once_and_prints_it_every_time():
    shell = Terminal()
    assert terminal.open_once(TUICR, None, "t", "line", shell, KITTY) == "opened in a new tab: tuicr -r a..b"
    assert terminal.open_once(TUICR, None, "t", "line", shell, KITTY) == "copy this: tuicr -r a..b"
    assert len(shell.calls) == 1
    assert terminal.open_once(["tuicr"], None, "t", "line", shell, KITTY) == "opened in a new tab: tuicr"


def test_open_once_copies_once_where_no_tab_opens():
    shell = Terminal()
    assert terminal.open_once(TUICR, None, "t", "line", shell, {}) == "copied: tuicr -r a..b"
    shell.held = "mine"
    assert terminal.open_once(TUICR, None, "t", "line", shell, {}) == "copy this: tuicr -r a..b"
    assert shell.held == "mine"


def test_open_once_tries_again_after_nothing_worked():
    assert terminal.open_once(TUICR, None, "t", "line", Terminal(reaches=False), {}) == "copy this: tuicr -r a..b"
    assert terminal.open_once(TUICR, None, "t", "line", Terminal(), {}) == "copied: tuicr -r a..b"


def test_the_engine_opens_a_requested_tab_once_and_stamps_it():
    shell = Terminal()
    terminal.ask_engine(TUICR, Path("/w"), "tuicr ACME-1", now=100.0)
    line = terminal.shown(TUICR, Path("/w"))
    engine_up(100.0)
    assert terminal.engine_said(line, now=100.0) == terminal.PENDING
    terminal.serve(shell, now=101.0, env=KITTY)
    terminal.serve(shell, now=102.0, env=KITTY)
    assert [argv[0] for argv in shell.calls] == ["kitten"] and "--cwd" in shell.calls[0]
    assert terminal.engine_said(line, now=102.0) == terminal.OPEN
    assert terminal.engine_said("tuicr -r c..d", now=102.0) == ""


def test_the_same_line_asked_again_opens_no_second_tab():
    shell = Terminal()
    terminal.ask_engine(TUICR, None, "tuicr", now=100.0)
    terminal.serve(shell, now=101.0, env=KITTY)
    terminal.ask_engine(TUICR, None, "tuicr", now=110.0)
    terminal.serve(shell, now=111.0, env=KITTY)
    assert len(shell.calls) == 1 and terminal.engine_said("tuicr -r a..b", now=111.0) == terminal.OPEN


def test_the_engine_copies_a_request_it_cannot_open():
    shell = Terminal(code=1)
    terminal.ask_engine(TUICR, None, "tuicr", now=100.0)
    terminal.serve(shell, now=101.0, env=KITTY)
    assert shell.held == "tuicr -r a..b" and terminal.engine_said("tuicr -r a..b", now=101.0) == terminal.COPY


def test_a_stamp_expires_like_the_request():
    terminal.ask_engine(TUICR, None, "tuicr", now=100.0)
    terminal.serve(Terminal(), now=101.0, env={})
    assert terminal.engine_said("tuicr -r a..b", now=101.0 + terminal.FRESH_FOR + 1) == ""


def test_a_stale_request_is_never_opened_or_copied():
    shell = Terminal()
    terminal.ask_engine(TUICR, None, "tuicr", now=100.0)
    terminal.serve(shell, now=100.0 + terminal.FRESH_FOR + 1, env=KITTY)
    assert shell.calls == [] and terminal.engine_said("tuicr -r a..b", now=100.0) == ""


def test_a_request_the_engine_cannot_serve_is_tried_once_and_never_stamped():
    shell = Terminal(reaches=False)
    terminal.ask_engine(TUICR, None, "tuicr", now=100.0)
    terminal.serve(shell, now=101.0, env={})
    terminal.serve(shell, now=102.0, env={})
    assert len(shell.calls) == 2 and terminal.engine_said("tuicr -r a..b", now=102.0) == ""


def test_a_new_request_written_while_the_engine_serves_is_kept_for_the_next_serve():
    class Racing(Terminal):
        def __call__(self, argv, cwd=None, stdin=None, timeout=None):
            if argv == ["pbcopy"] and stdin == "tuicr -r a..b":
                terminal.ask_engine(["tuicr", "-r", "c..d"], None, "tuicr", now=101.5)
            return super().__call__(argv, cwd, stdin, timeout)

    shell = Racing()
    terminal.ask_engine(TUICR, None, "tuicr", now=100.0)
    terminal.serve(shell, now=101.0, env={})
    assert terminal.engine_said("tuicr -r a..b", now=102.0) == ""
    terminal.serve(shell, now=102.0, env={})
    assert shell.held == "tuicr -r c..d" and terminal.engine_said("tuicr -r c..d", now=102.0) == terminal.COPY


def test_a_state_folder_that_cannot_be_opened_never_stops_the_request():
    default_path().mkdir(parents=True)
    terminal.ask_engine(TUICR, None, "tuicr", now=100.0)
    assert terminal.engine_said("tuicr -r a..b", now=100.0) == ""
    assert terminal.open_once(TUICR, None, "t", "line", Terminal(), {}) == "copy this: tuicr -r a..b"


@pytest.mark.parametrize(
    ("env", "said"),
    [
        ({"TMUX": "x"}, "tabs: deckhand opens them in tmux"),
        (KITTY, "tabs: deckhand opens them in kitty"),
        ({"WEZTERM_PANE": "0"}, "tabs: deckhand opens them in WezTerm"),
        ({"TERM_PROGRAM": "ghostty"}, "tabs: deckhand opens them in Ghostty; macOS asks once to allow it"),
        ({"KITTY_WINDOW_ID": "3"}, terminal.KITTY_OFF),
        ({"TERM_PROGRAM": "WarpTerminal"}, "tabs: deckhand cannot open tabs in this terminal, so it copies each line"),
    ],
)
def test_readiness_names_the_backend_it_detected(env: dict[str, str], said: str):
    assert terminal.readiness(env) == said


def test_readiness_says_when_the_config_turned_tabs_off():
    config.config_dir().mkdir(parents=True)
    (config.config_dir() / config.FILE).write_text("open_tabs = false\n")
    assert terminal.readiness(KITTY) == "tabs: off in config, so deckhand copies each line"
    assert terminal.kitty_setup({"KITTY_WINDOW_ID": "3"}) is None


def test_the_kitty_command_is_offered_only_in_kitty_without_remote_control():
    assert terminal.kitty_setup(KITTY) is None and terminal.kitty_setup({}) is None
    assert terminal.kitty_setup({"KITTY_WINDOW_ID": "3"}) == terminal.KITTY_SETUP


def test_the_kitty_command_is_one_sh_call_any_shell_reads_alike():
    words = shlex.split(terminal.KITTY_SETUP)
    assert words[:2] == ["sh", "-c"] and len(words) == 3
    assert "\\\\" not in terminal.KITTY_SETUP and "\\'" not in terminal.KITTY_SETUP


def _kitty_home(tmp_path: Path, shell: list[str]) -> tuple[Path, subprocess.CompletedProcess[str]]:
    home = tmp_path / "kitty-home"
    home.mkdir(exist_ok=True)
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
    done = subprocess.run([*shell, terminal.KITTY_SETUP], env=env, capture_output=True, text=True, check=False)
    return home / ".config" / "kitty", done


@pytest.mark.parametrize("shell", [["/bin/sh", "-c"], ["/bin/zsh", "-f", "-c"], ["fish", "--no-config", "-c"]])
def test_the_kitty_command_writes_the_password_and_the_lines_once_in_any_shell(tmp_path: Path, shell: list[str]):
    if (found := INSTALLED(shell[0], path=SEARCHED)) is None or INSTALLED("openssl", path=SEARCHED) is None:
        pytest.skip(f"{shell[0]} or openssl is not installed")
    shell = [found, *shell[1:]]
    kitty, done = _kitty_home(tmp_path, shell)
    assert done.returncode == 0, done.stderr
    password = (kitty / "rc-pass").read_text().strip()
    assert len(password) == 48 and (kitty / "rc-pass").stat().st_mode & 0o777 == 0o600
    added = [
        "# deckhand opens tabs",
        "allow_remote_control password",
        "listen_on unix:kitty",
        f'remote_control_password "{password}" launch',
    ]
    assert (kitty / "kitty.conf").read_text().splitlines()[-4:] == added
    _kitty_home(tmp_path, shell)
    assert (kitty / "kitty.conf").read_text().count("allow_remote_control password") == 1
    assert (kitty / "rc-pass").read_text().strip() == password


ENGINE, CAPTAIN = ["deckhand", "engine", "apply", "run"], ["claude", "--name", "captain", "/deckhand:captain"]


def test_setup_opens_the_engine_then_the_captain_in_its_folder():
    shell = Terminal()
    said = terminal.start_tabs([(ENGINE, "deckhand engine"), (CAPTAIN, "deckhand captain")], ODD, shell, KITTY)
    assert said == [
        "tabs: deckhand opens them in kitty",
        f"opened in a new tab: cd {shlex.quote(str(ODD))} && {shlex.join(ENGINE)}",
        f"opened in a new tab: cd {shlex.quote(str(ODD))} && {shlex.join(CAPTAIN)}",
    ]
    assert [argv[-4:] for argv in shell.calls] == [
        ENGINE,
        CAPTAIN,
    ]
    assert [argv[argv.index("--tab-title") + 1] for argv in shell.calls] == ["deckhand engine", "deckhand captain"]
    assert [argv[argv.index("--cwd") + 1] for argv in shell.calls] == [str(ODD), str(ODD)]


def test_a_tab_setup_opened_counts_as_just_opened_for_a_minute():
    shell = Terminal()
    terminal.start_tabs([(ENGINE, "deckhand engine")], None, shell, KITTY, now=100.0)
    assert terminal.just_opened("deckhand engine", 159.0)
    assert not terminal.just_opened("deckhand engine", 161.0)
    assert not terminal.just_opened("deckhand captain", 101.0)


def test_a_tab_setup_only_copied_never_counts_as_opened():
    terminal.start_tabs([(CAPTAIN, "deckhand captain")], None, Terminal(), {}, now=100.0)
    assert not terminal.just_opened("deckhand captain", 101.0)


def test_setup_copies_only_the_last_line_where_no_tab_opens():
    shell = Terminal()
    said = terminal.start_tabs([(ENGINE, "deckhand engine"), (CAPTAIN, "deckhand captain")], None, shell, {})
    assert said[1:] == [f"copy this: {shlex.join(ENGINE)}", f"copied: {shlex.join(CAPTAIN)}"]
    assert shell.held == shlex.join(CAPTAIN)


def test_setup_in_kitty_without_remote_control_copies_the_one_time_command_and_opens_nothing():
    shell = Terminal()
    said = terminal.start_tabs([(CAPTAIN, "deckhand captain")], Path("/w"), shell, {"KITTY_WINDOW_ID": "3"})
    assert said == [
        terminal.KITTY_OFF,
        f"copy this: cd /w && {shlex.join(CAPTAIN)}",
        f"{terminal.KITTY_ONCE}; copied: {terminal.KITTY_SETUP}",
        terminal.KITTY_RESTART,
    ]
    assert shell.held == terminal.KITTY_SETUP and [argv[0] for argv in shell.calls] == ["pbcopy", "pbpaste"]


def test_the_report_prints_the_kitty_command_without_copying_it():
    assert terminal.report({"KITTY_WINDOW_ID": "3"}) == [
        terminal.KITTY_OFF,
        f"{terminal.KITTY_ONCE}: {terminal.KITTY_SETUP}",
        terminal.KITTY_RESTART,
    ]
    assert terminal.report(KITTY) == ["tabs: deckhand opens them in kitty"]


def test_tmux_inside_kitty_opens_through_tmux_and_offers_no_kitty_command():
    env = {"TMUX": "/tmp/tmux-501/default,1,0", "KITTY_WINDOW_ID": "3"}
    assert terminal.kitty_setup(env) is None and terminal.report(env) == ["tabs: deckhand opens them in tmux"]
    shell = Terminal()
    assert terminal.start_tabs([(CAPTAIN, "deckhand captain")], None, shell, env)[1].startswith("opened in a new tab:")
    assert shell.calls[0][0] == "tmux"


def test_open_once_opens_a_line_it_only_copied_once_a_tab_can_open():
    shell = Terminal()
    assert terminal.open_once(TUICR, None, "t", "line", shell, {}) == "copied: tuicr -r a..b"
    assert terminal.open_once(TUICR, None, "t", "line", shell, KITTY) == "opened in a new tab: tuicr -r a..b"
    assert terminal.open_once(TUICR, None, "t", "line", shell, KITTY) == "copy this: tuicr -r a..b"
    assert [argv[0] for argv in shell.calls] == ["pbcopy", "pbpaste", "kitten"]


def test_open_once_without_copy_leaves_the_clipboard_alone():
    shell = Terminal()
    assert terminal.open_once(TUICR, None, "t", "line", shell, {}, copy=False) == "copy this: tuicr -r a..b"
    assert shell.calls == []


@pytest.mark.parametrize(
    "env", [KITTY, {"TMUX": "x"}, {"WEZTERM_PANE": "0"}, {"TERM_PROGRAM": "ghostty"}, {"TERM_PROGRAM": "iTerm.app"}]
)
def test_every_tab_gets_the_trusted_path_and_the_agent_socket_but_no_token(env: dict[str, str]):
    carried = {"SSH_AUTH_SOCK": "/tmp/agent.sock", "CLAUDE_CONFIG_DIR": "/c", "GH_TOKEN": "ghp_secret"}
    called = " ".join(opens(env | carried, cwd=None))
    prefix = "/usr/bin/env PATH=/usr/bin:/bin SSH_AUTH_SOCK=/tmp/agent.sock CLAUDE_CONFIG_DIR=/c tuicr -r a..b"
    assert prefix in called and "ghp_secret" not in called and "--copy-env" not in called


def test_an_unset_socket_or_config_folder_is_left_out():
    assert opens({"WEZTERM_PANE": "0"}, cwd=None)[-5:] == [*ENV, *TUICR]


def test_a_fresh_request_the_engine_has_not_served_is_pending_until_it_is_stale():
    terminal.ask_engine(TUICR, None, "tuicr", now=100.0)
    engine_up(100.0)
    assert terminal.engine_said("tuicr -r a..b", now=101.0) == terminal.PENDING
    assert terminal.engine_said("tuicr -r a..b", now=100.0 + terminal.FRESH_FOR + 1) == ""


def test_with_no_engine_running_a_request_is_never_pending(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(terminal, "SETTLE_FOR", 3.0)
    terminal.ask_engine(TUICR, None, "tuicr", now=time.time())
    assert terminal.engine_said("tuicr -r a..b") == ""
    engine_up(time.time() - 3600)
    clock = Clock()
    assert terminal.settled("tuicr -r a..b", clock.sleep, lambda: clock.at) == "" and clock.slept == []


def test_a_tab_the_engine_opened_stays_told():
    terminal.ask_engine(TUICR, None, "tuicr", now=100.0)
    terminal.serve(Terminal(), now=101.0, env=KITTY)
    assert terminal.engine_said("tuicr -r a..b", now=10_000.0) == terminal.OPEN


class Clock:
    def __init__(self, serve_after: int | None = None) -> None:
        self.at, self.slept, self.serve_after = 0.0, [], serve_after

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.at += seconds
        if len(self.slept) == self.serve_after:
            terminal.serve(Terminal(), now=time.time(), env=KITTY)


def test_settled_waits_for_the_engine_to_serve(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(terminal, "SETTLE_FOR", 3.0)
    terminal.ask_engine(TUICR, None, "tuicr", now=time.time())
    engine_up(time.time())
    clock = Clock(serve_after=2)
    assert terminal.settled("tuicr -r a..b", clock.sleep, lambda: clock.at) == terminal.OPEN
    assert len(clock.slept) == 2


def test_settled_gives_up_after_a_few_seconds(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(terminal, "SETTLE_FOR", 3.0)
    terminal.ask_engine(TUICR, None, "tuicr", now=time.time())
    engine_up(time.time())
    clock = Clock()
    assert terminal.settled("tuicr -r a..b", clock.sleep, lambda: clock.at) == terminal.PENDING
    assert 3.0 <= sum(clock.slept) < 3.0 + 2 * terminal.POLL


def test_forget_lets_a_line_open_again():
    shell = Terminal()
    terminal.open_once(TUICR, None, "t", "line", shell, KITTY)
    terminal.forget("line")
    assert terminal.open_once(TUICR, None, "t", "line", shell, KITTY).startswith("opened")
    assert len(shell.calls) == 2
