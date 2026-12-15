from __future__ import annotations

import http.client
import os
import threading
import time
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from deckhand import launch, process, sandbox, seeding, terminal
from deckhand.linear.client import URL, default_transport
from deckhand.store.fake import FakeStore

ROOT = Path(__file__).resolve().parent.parent


# Joined before the test's patches are undone, so an engine thread ends under the test's environment.
@pytest.fixture(autouse=True)
def no_leaked_threads(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    before = set(threading.enumerate())
    yield
    deadline = time.monotonic() + 1.0
    for thread in set(threading.enumerate()) - before:
        if thread.name.startswith("deckhand-"):
            thread.join(max(0.0, deadline - time.monotonic()))
    left = sorted(t.name for t in set(threading.enumerate()) - before if t.name.startswith("deckhand-"))
    if left:
        pytest.fail(f"the test left threads running: {', '.join(left)}")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("DECKHAND_"):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    # A test run inside a terminal deckhand can open would otherwise open a tab through a fake runner's success.
    for name in ("TMUX", "TMUX_PANE", "KITTY_LISTEN_ON", "KITTY_WINDOW_ID", "WEZTERM_PANE", "TERM_PROGRAM"):
        monkeypatch.delenv(name, raising=False)
    # A dialog never waits on an engine no test runs.
    monkeypatch.setattr(terminal, "SETTLE_FOR", 0.0)


@pytest.fixture(autouse=True)
def isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_env: None) -> None:
    monkeypatch.setenv("DECKHAND_CONFIG_DIR", str(tmp_path / "isolated-config"))


@pytest.fixture(autouse=True)
def isolated_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_env: None) -> None:
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path / "isolated-state"))


# A hand's input folder is made under the sandbox temp folder, which a test keeps in its own folder.
@pytest.fixture(autouse=True)
def isolated_sandbox_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "claude-tmp"
    monkeypatch.setattr(launch, "sandbox_tmp", lambda: [folder])
    return folder


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "isolated-home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "isolated-home"))
    for name in ("XDG_CACHE_HOME", "CLAUDE_CONFIG_DIR", "CCLINE_HOME"):
        monkeypatch.delenv(name, raising=False)


# A seed a test reaches never opens the person's real tuicr; tests of seeding open a fake one.
@pytest.fixture(autouse=True)
def no_tuicr(monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(*_: object) -> None:
        raise seeding.Unseeded("tuicr is not opened in tests")

    monkeypatch.setattr(seeding, "open_session", refused)


@pytest.fixture(autouse=True)
def isolated_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    for name in list(os.environ):
        if name.startswith("GIT_") and name != "GIT_EXEC_PATH":
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)


@pytest.fixture
def hand_in(monkeypatch: pytest.MonkeyPatch) -> Callable[[str, str], str]:
    def started(ref: str, kind: str) -> str:
        monkeypatch.setenv("DECKHAND_ROLE", "hand")
        monkeypatch.setenv("DECKHAND_HAND_KIND", kind)
        monkeypatch.setenv("DECKHAND_SPIKE" if kind == launch.SPIKE else "DECKHAND_STORY", ref)
        return f"input folder: {launch.hand_input(ref, kind)}"

    return started


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = (tmp_path / "home").resolve()
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    # The test folder sits under the system temp folders, where a sandbox_write entry may never be.
    monkeypatch.setattr(sandbox, "TEMP", ())
    return path


@pytest.fixture
def reach(tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    tools, plugin = home / ".local" / "bin", home / "plugin"
    tools.mkdir(parents=True)
    (home / ".cache" / "uv").mkdir(parents=True)
    plugin.mkdir()
    # The test folder sits under the temporary directory, which deckhand never trusts on PATH.
    monkeypatch.setattr(process, "_untrusted_roots", lambda extra=(): [])
    monkeypatch.setenv("PATH", os.pathsep.join([str(tools), str(home / ".config" / "deckhand"), "/usr/bin"]))
    monkeypatch.setenv("DECKHAND_PLUGIN_DIR", str(plugin))
    protected = launch.protected(tmp_path / "config", tmp_path / "state")
    return {"tools": tools, "plugin": plugin, "protected": protected}


class CountingStore:
    def __init__(self, inner: FakeStore) -> None:
        self._inner = inner
        self.calls: dict[str, int] = {}
        self.log: list[tuple[str, tuple, tuple]] = []
        self.opens = 0

    def __getattr__(self, name: str) -> Any:
        method = getattr(self._inner, name)

        def counted(*args: Any, **kwargs: Any) -> Any:
            self.calls[name] = self.calls.get(name, 0) + 1
            self.log.append((name, args, tuple(sorted(kwargs.items()))))
            return method(*args, **kwargs)

        return counted


@pytest.fixture
def counting_store() -> Callable[[FakeStore], CountingStore]:
    return CountingStore


class Wire:
    def __init__(self) -> None:
        self.up = False
        self.sent = 0

    def send(self) -> bool:
        try:
            default_transport(urllib.request.Request(URL, data=b"{}"))
        except OSError:
            return False
        return True


class _Answer:
    status, reason, headers = 200, "OK", http.client.HTTPMessage()

    def read(self) -> bytes:
        return b'{"data": {}}'


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> Iterator[Wire]:
    found = Wire()

    class Asleep:
        def __init__(self, host: str, port: int | None = None, timeout: float | None = None) -> None:
            pass

        def set_tunnel(self, host: str) -> None:
            pass

        def request(self, method: str, url: str, body: bytes | None = None, headers: dict | None = None) -> None:
            found.sent += 1
            if not found.up:
                raise ConnectionRefusedError("asleep")

        def getresponse(self) -> _Answer:
            return _Answer()

        def close(self) -> None:
            pass

    monkeypatch.setattr(http.client, "HTTPSConnection", Asleep)
    default_transport.reset()
    yield found
    default_transport.reset()
