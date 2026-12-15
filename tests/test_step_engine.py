from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from deckhand import answers, config, engine, fleet, linker, ops, poller, process, status, terminal, tui
from deckhand.linear.client import LinearError, Unauthorized
from deckhand.linker import Linked
from deckhand.poller import Poller
from deckhand.step import Refusal
from deckhand.steps.engine import Engine, command, invocation
from deckhand.store.linear import LinearStore
from deckhand.store.local import LocalRecords, default_path
from deckhand.store.state import LocalState
from tests.shell import Shell
from tests.test_shared import STORY, Flaky, item, team

NOW = 1795000000.0


def context(capsys: pytest.CaptureFixture[str]) -> list[str]:
    Engine(Shell(), clock=lambda: NOW).context([])
    return capsys.readouterr().out.splitlines()


def test_context_says_running_with_a_fresh_heartbeat_and_not_running_with_a_stale_one(capsys):
    with LocalState(default_path()) as rows:
        rows.beat(4242, NOW - 10)
    assert context(capsys) == ["engine: running (pid 4242)", f"start: {command()}"]
    with LocalState(default_path()) as rows:
        rows.beat(4242, NOW - 31)
    assert context(capsys) == ["engine: not running", f"start: {command()}"]


def test_context_with_no_heartbeat_says_not_running(capsys):
    assert context(capsys)[0] == "engine: not running"


def test_context_with_a_malformed_heartbeat_says_not_running(capsys):
    with LocalState(default_path()) as rows:
        rows.put("heartbeat", {"pid": 1})
    assert context(capsys)[0] == "engine: not running"


def started() -> str:
    return f"cd {shlex.quote(str(Path.cwd()))} && {command()}"


def test_copy_pipes_the_start_command_to_pbcopy(capsys, monkeypatch: pytest.MonkeyPatch):
    piped = []
    shell = Shell()
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/pbcopy")

    def runner(argv, cwd=None, stdin=None):
        piped.append(stdin)
        return shell(argv, cwd, stdin)

    Engine(runner).apply(["copy"])
    assert [argv for argv, _ in shell.calls] == [["pbcopy"], ["pbpaste"]] and piped == [started(), None]
    assert capsys.readouterr().out == f"copied: {started()}\n"


def test_copy_opens_the_engine_in_a_new_kitty_tab(capsys, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("KITTY_LISTEN_ON", "unix:/tmp/kitty-7")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)
    shell = Shell()
    Engine(shell, clock=lambda: NOW).apply(["copy"])
    assert [argv for argv, _ in shell.calls] == [
        ["kitten", "@", "--to", "unix:/tmp/kitty-7", "launch", "--type=tab", "--keep-focus", "--hold"]
        + ["--cwd", str(Path.cwd()), "--tab-title", "deckhand engine", "--", "/usr/bin/env", "PATH=/usr/bin:/bin"]
        + invocation("engine", "apply", "run")
    ]
    assert capsys.readouterr().out == f"opened in a new tab: {started()}\n"


def test_copy_opens_no_second_engine(capsys, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("KITTY_LISTEN_ON", "unix:/tmp/kitty-7")
    with LocalState(default_path()) as rows:
        rows.beat(4242, NOW - 10)
    shell = Shell()
    Engine(shell, clock=lambda: NOW).apply(["copy"])
    assert shell.calls == [] and capsys.readouterr().out == "engine: running (pid 4242)\n"


def test_copy_opens_no_second_engine_while_the_tab_setup_opened_starts(capsys, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("KITTY_LISTEN_ON", "unix:/tmp/kitty-7")
    with LocalState(default_path()) as rows:
        rows.put(f"{terminal.STARTED}deckhand engine", {"at": NOW - 5})
    shell = Shell()
    Engine(shell, clock=lambda: NOW).apply(["copy"])
    assert (
        shell.calls == []
        and capsys.readouterr().out
        == f"engine: starting in the tab setup opened; if it is not there, run: {started()}\n"
    )
    Engine(shell, clock=lambda: NOW + 120).apply(["copy"])
    assert len(shell.calls) == 1 and capsys.readouterr().out.startswith("opened in a new tab: ")


def test_by_default_the_engine_runs_each_command_in_its_own_session(capsys, monkeypatch: pytest.MonkeyPatch):
    started = []
    monkeypatch.setattr(shutil, "which", lambda name, path=None: f"/usr/bin/{name}")

    def recorded(argv, **kwargs):
        started.append((argv, kwargs["start_new_session"]))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", recorded)
    Engine().apply(["copy"])
    assert started == [(["/usr/bin/pbcopy"], True), (["/usr/bin/pbpaste"], True)]


def test_copy_without_pbcopy_prints_the_command(capsys, monkeypatch: pytest.MonkeyPatch):
    shell = Shell()
    monkeypatch.setattr(shutil, "which", lambda name: None)
    Engine(shell).apply(["copy"])
    assert shell.calls == [] and capsys.readouterr().out == f"copy this: {started()}\n"


def test_engine_copy_uses_the_shared_clipboard(capsys, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/pbcopy")

    def refused(argv, cwd=None, stdin=None):
        return subprocess.CompletedProcess(argv, 1, "", "no pasteboard")

    Engine(refused).apply(["copy"])
    assert capsys.readouterr().out == f"copy this: {started()}\n"


def tty(monkeypatch: pytest.MonkeyPatch, terminal: bool = True) -> None:
    monkeypatch.setattr(sys.stdout, "isatty", lambda: terminal)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: terminal)


def run(monkeypatch: pytest.MonkeyPatch, watch, shell: Shell | None = None) -> Shell:
    shell = shell or Shell()
    tty(monkeypatch)
    monkeypatch.setattr(linker, "link", lambda team, *rest, **named: Linked(None, None, NOW, "network: down"))
    monkeypatch.setattr(tui, "watch", watch)
    Engine(shell, clock=lambda: NOW).apply(["run", "--team-key", "ACME"])
    return shell


def test_the_engine_reads_the_fleet_every_five_seconds_and_linear_every_minute(monkeypatch: pytest.MonkeyPatch):
    intervals: list[float] = []

    class Recording(Poller):
        def __init__(self, read, every, *rest):
            intervals.append(every)
            super().__init__(read, every, *rest)

    monkeypatch.setattr("deckhand.steps.engine.Poller", Recording)
    with pytest.raises(RuntimeError):
        run(monkeypatch, lambda *args: (_ for _ in ()).throw(RuntimeError("screen")))
    assert intervals == [5.0, 60.0, 1.0]


def test_the_engine_puts_a_line_the_captain_could_not_copy_on_the_clipboard(monkeypatch: pytest.MonkeyPatch):
    reads = {}

    class Recording(Poller):
        def __init__(self, read, every, failed, name, *rest):
            reads[name] = read
            super().__init__(read, every, failed, name, *rest)

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr("deckhand.steps.engine.Poller", Recording)
    shell = Shell()
    with pytest.raises(RuntimeError):
        run(monkeypatch, lambda *args: (_ for _ in ()).throw(RuntimeError("screen")), shell)
    terminal.ask_engine(["tuicr", "-r", "a..b"], None, "tuicr", NOW)
    reads["deckhand-copy"]()
    assert shell.pasteboard == "tuicr -r a..b" and terminal.engine_said("tuicr -r a..b", NOW) == terminal.COPY


def test_the_engine_reads_a_resumed_hand_under_a_title_of_its_own_as_the_hand(monkeypatch: pytest.MonkeyPatch):
    reads = []

    class Recording(Poller):
        def __init__(self, read, *rest):
            reads.append(read)
            super().__init__(read, *rest)

    with LocalState(default_path()) as rows:
        rows.want("hand-ACME-1", "ACME-1", "s1", "story", "/w")
        rows.launched("hand-ACME-1", "07fc8010")
    titled = {"id": "07fc8010", "name": "acme-1 plan", "sessionId": "07fc-uuid", "state": "working", "status": "busy"}
    monkeypatch.setattr("deckhand.steps.engine.Poller", Recording)
    with pytest.raises(RuntimeError):
        run(monkeypatch, lambda *args: (_ for _ in ()).throw(RuntimeError("screen")), Shell(titled))
    assert [s.name for s in reads[0]().sessions] == ["hand-ACME-1"]


def test_an_engine_closed_before_the_first_fleet_read_never_reads_linear(monkeypatch: pytest.MonkeyPatch):
    gate, links = threading.Event(), []
    monkeypatch.setattr(poller, "STOP_WAIT", 0.1)
    monkeypatch.setattr(fleet, "read", lambda *args: gate.wait(5) and fleet.Fleet([]))

    def watch(*args):
        monkeypatch.setattr(linker, "link", lambda *args, **named: links.append(1))
        raise RuntimeError("screen")

    with pytest.raises(RuntimeError):
        run(monkeypatch, watch)
    gate.set()
    for thread in threading.enumerate():
        if thread.name.startswith("deckhand-"):
            thread.join(5)
    assert links == []


def test_a_failed_linear_read_says_why_by_its_code(monkeypatch: pytest.MonkeyPatch):
    failed = []

    class Recording(Poller):
        def __init__(self, read, every, on_error, *rest):
            failed.append(on_error)
            super().__init__(read, every, on_error, *rest)

    monkeypatch.setattr("deckhand.steps.engine.Poller", Recording)
    with pytest.raises(RuntimeError):
        run(monkeypatch, lambda *args: (_ for _ in ()).throw(RuntimeError("screen")))
    linear = failed[1]
    refused, down = linear(Unauthorized("Linear refused the key")), linear(LinearError("network", "down"))
    assert (refused.stores, refused.code, refused.at) == (None, "unauthorized", NOW)
    assert (down.stores, down.code) == (None, "offline")


def test_run_refuses_without_a_terminal(monkeypatch: pytest.MonkeyPatch):
    tty(monkeypatch, terminal=False)
    with pytest.raises(Refusal, match="^the engine needs its own terminal tab$"):
        Engine(Shell()).apply(["run", "--team-key", "ACME"])
    assert not (answers.state_dir() / engine.LOCK).exists()


def test_run_refuses_a_second_engine_naming_the_pid(monkeypatch: pytest.MonkeyPatch):
    tty(monkeypatch)
    held = engine.lock(answers.state_dir())
    with LocalState(default_path()) as rows:
        rows.beat(4242, NOW - 100)
    try:
        with pytest.raises(Refusal, match=r"^the engine already runs in another tab \(pid 4242\)$"):
            Engine(Shell(), clock=lambda: NOW).apply(["run", "--team-key", "ACME"])
        with LocalState(default_path()) as rows:
            assert rows.heartbeat() == (4242, NOW - 100)
    finally:
        assert held is not None
        held.close()


def test_a_second_engine_without_a_heartbeat_names_the_pid_in_the_lock(monkeypatch: pytest.MonkeyPatch):
    tty(monkeypatch)
    held = engine.lock(answers.state_dir())
    try:
        with pytest.raises(Refusal, match=rf"\(pid {os.getpid()}\)$"):
            Engine(Shell(), clock=lambda: NOW).apply(["run", "--team-key", "ACME"])
    finally:
        assert held is not None
        held.close()


def test_run_holds_the_lock_while_the_screen_runs_and_drops_the_heartbeat_after(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    seen = {}

    def watch(read_status, poller, clock, color, g, running):
        seen["locked"] = engine.lock(answers.state_dir()) is None
        running.tick()
        with LocalState(default_path()) as rows:
            seen["beat"] = rows.heartbeat()
        raise RuntimeError("screen")

    with pytest.raises(RuntimeError):
        run(monkeypatch, watch)
    assert seen["locked"] and seen["beat"] == (os.getpid(), NOW)
    with LocalState(default_path()) as rows:
        assert rows.heartbeat() is None
    assert capsys.readouterr().out == ""


def screen(*args) -> None:
    raise RuntimeError("screen")


def test_an_engine_start_records_its_agent_socket_owner_only(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")
    with pytest.raises(RuntimeError):
        run(monkeypatch, screen)
    recorded = answers.state_dir() / process.AGENT_FILE
    assert recorded.read_text() == "/tmp/agent.sock"
    assert recorded.stat().st_mode & 0o777 == 0o600


def test_an_engine_without_an_agent_leaves_no_stale_socket(monkeypatch: pytest.MonkeyPatch):
    process.record_agent(answers.state_dir(), {"SSH_AUTH_SOCK": "/tmp/old.sock"})
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)
    with pytest.raises(RuntimeError):
        run(monkeypatch, screen)
    assert not (answers.state_dir() / process.AGENT_FILE).exists()


def test_run_drops_the_snapshot_an_earlier_engine_left(monkeypatch: pytest.MonkeyPatch):
    seen = {}
    with LocalState(default_path()) as rows:
        rows.put(status.SNAPSHOT, {"shape": 1})

    def watch(read_status, poller, clock, color, g, running):
        with LocalState(default_path()) as rows:
            seen["snapshot"] = rows.get(status.SNAPSHOT)
        raise RuntimeError("screen")

    with pytest.raises(RuntimeError):
        run(monkeypatch, watch)
    assert seen["snapshot"] is None


def test_run_prints_what_stopping_the_hands_left_after_the_screen(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    run(monkeypatch, lambda *args: ["ACME-1: error: one\nfatal: \x1b[2Jtwo"])
    assert capsys.readouterr().out == "ACME-1: error: one fatal: [2Jtwo\n"


def test_a_second_ctrl_c_during_close_exits_quietly(monkeypatch: pytest.MonkeyPatch, capsys):
    stopped = []

    class Recording(Poller):
        def halt(self) -> None:
            stopped.append(self)
            super().halt()

    monkeypatch.setattr("deckhand.steps.engine.Poller", Recording)

    def watch(read_status, poller, clock, color, g, running):
        closing = running.close

        # A poller left running reads whatever state folder the test after this one sets.
        def interrupted() -> None:
            closing()
            raise KeyboardInterrupt

        monkeypatch.setattr(running, "close", interrupted)
        return []

    run(monkeypatch, watch)
    assert "Traceback" not in capsys.readouterr().err
    assert engine.lock(answers.state_dir()) is not None
    assert len(stopped) == 3


def test_leaving_says_it_finishes_an_action_in_flight(monkeypatch: pytest.MonkeyPatch, capsys):
    def watch(read_status, poller, clock, color, g, running):
        monkeypatch.setattr(running, "finishing", lambda: True)
        return []

    run(monkeypatch, watch)
    assert capsys.readouterr().out == "finishing an action\n"


@pytest.mark.parametrize("args", [[], ["start"], ["run", "copy"], ["--json"]])
def test_apply_takes_run_or_copy(args: list[str]):
    with pytest.raises(Refusal):
        Engine(Shell()).apply(args)


def test_the_start_command_carries_the_folders_like_the_board_line(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    launcher = config.config_dir() / "deckhand"
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_text("#!/bin/sh\n")
    launcher.chmod(0o700)
    places = [f"DECKHAND_CONFIG_DIR={config.config_dir()}", f"DECKHAND_STATE_DIR={answers.state_dir()}"]
    assert command() == shlex.join(["env", *places, str(launcher), "engine", "apply", "run"])
    assert command() == shlex.join(invocation("engine", "apply", "run"))


def test_the_start_command_carries_no_folders_at_their_defaults(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("DECKHAND_CONFIG_DIR", raising=False)
    monkeypatch.delenv("DECKHAND_STATE_DIR", raising=False)
    monkeypatch.setattr(sys, "argv", ["/opt/deckhand/bin/deckhand"])
    assert command() == "/opt/deckhand/bin/deckhand engine apply run"


def test_without_a_launcher_the_start_command_names_this_deckhand(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    program = tmp_path / "plug in" / "bin" / "deckhand"
    program.parent.mkdir(parents=True)
    program.write_text("#!/bin/sh\n")
    monkeypatch.setattr(sys, "argv", [str(program.parent / ".." / "bin" / "deckhand"), "engine", "apply"])
    assert command().endswith(f" {shlex.quote(str(program.resolve()))} engine apply run")


def test_context_json_prints_the_same_facts(capsys):
    with LocalState(default_path()) as rows:
        rows.beat(4242, NOW - 10)
    Engine(Shell(), clock=lambda: NOW).context(["--json"])
    assert json.loads(capsys.readouterr().out) == {"running": True, "pid": 4242, "start": command()}
    with LocalState(default_path()) as rows:
        rows.beat(4242, NOW - 31)
    Engine(Shell(), clock=lambda: NOW).context(["--json"])
    assert json.loads(capsys.readouterr().out) == {"running": False, "pid": None, "start": command()}


def test_nothing_the_engine_writes_to_stderr_reaches_the_board(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tmp_path: Path
):
    client = Flaky(team())
    client.fail = [LinearError("network", "Linear is unreachable")]
    store = LinearStore(client, LocalRecords(tmp_path / "records.db"))
    monkeypatch.setattr(sys, "stderr", sys.__stderr__)
    monkeypatch.setattr(threading, "excepthook", threading.__excepthook__)

    def broken() -> None:
        raise RuntimeError("a thread broke")

    def watch(*args):
        ops.ensure_record(store, STORY, item())
        thread = threading.Thread(target=broken)
        thread.start()
        thread.join()
        return []

    run(monkeypatch, watch)
    print("after the board", file=sys.stderr, flush=True)
    assert capfd.readouterr().err == "after the board\n"
    kept = (answers.state_dir() / engine.STDERR).read_text()
    assert "Linear did not take the decision-item record for ACME-1 yet; the engine sends it" in kept
    assert "RuntimeError: a thread broke" in kept
