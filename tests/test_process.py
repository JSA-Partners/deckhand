from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from deckhand import answers, process

WT = Path("/clone/.worktrees/b")


@pytest.mark.parametrize(
    "error", [subprocess.TimeoutExpired(["git", "push"], 120), FileNotFoundError("git"), PermissionError("git")]
)
def test_default_runner_failures_become_git_error(error: Exception, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args, **kwargs):
        raise error

    monkeypatch.setattr(subprocess, "run", boom)
    with pytest.raises(process.GitError) as caught:
        process.run(["git", "rev-parse", "HEAD"], WT)
    assert caught.value.command == "git rev-parse"


def test_every_git_call_disables_hooks_and_fsmonitor(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []

    def recorded(argv, **kwargs):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, "abc\n", "")

    monkeypatch.setattr(subprocess, "run", recorded)
    process.run(["git", "rev-parse", "HEAD"], WT)
    process.run(["sh", "-c", "true"], WT)
    search = process.trusted_path()
    assert seen == [
        [
            shutil.which("git", path=search),
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "rev-parse",
            "HEAD",
        ],
        [shutil.which("sh", path=search), "-c", "true"],
    ]


def test_a_call_without_a_directory_runs_in_home(monkeypatch: pytest.MonkeyPatch) -> None:
    where: list[Path | None] = []

    def recorded(argv, **kwargs):
        where.append(kwargs["cwd"])
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", recorded)
    process.run(["gh", "pr", "list", "--repo", "acme/widgets"])
    process.run(["git", "status"], WT)
    assert where == [Path.home(), WT]


def plant_git(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    marker = directory / "planted-ran"
    fake = directory / "git"
    fake.write_text(f"#!/bin/sh\ntouch '{marker}'\necho planted\n")
    fake.chmod(0o755)
    return marker


@pytest.fixture
def real_path() -> str:
    found = shutil.which("git")
    assert found is not None
    return os.environ["PATH"]


def test_planted_git_in_temp_dir_never_runs(tmp_path: Path, real_path: str, monkeypatch: pytest.MonkeyPatch):
    temp = tmp_path / "temp"
    marker = plant_git(temp)
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    monkeypatch.setenv("PATH", f"{temp}{os.pathsep}{real_path}")
    done = process.run(["git", "--version"])
    assert not marker.exists()
    assert done.stdout.startswith("git version")


@pytest.mark.parametrize("entry", ["", "."])
def test_empty_or_dot_path_entry_ignored(tmp_path: Path, real_path: str, monkeypatch: pytest.MonkeyPatch, entry: str):
    work = tmp_path / "work"
    marker = plant_git(work)
    elsewhere = tmp_path / "elsewhere-temp"
    elsewhere.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(elsewhere))
    monkeypatch.setenv("TMPDIR", str(elsewhere))
    monkeypatch.chdir(work)
    monkeypatch.setenv("PATH", f"{entry}{os.pathsep}{real_path}")
    done = process.run(["git", "--version"], work)
    assert not marker.exists()
    assert done.stdout.startswith("git version")


def test_child_gets_the_cleaned_path(tmp_path: Path, real_path: str, monkeypatch: pytest.MonkeyPatch):
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    monkeypatch.setenv("PATH", f".{os.pathsep}relative/bin{os.pathsep}{temp}{os.pathsep}{real_path}")
    printed = process.run(["sh", "-c", 'printf %s "$PATH"']).stdout
    assert printed == process.trusted_path()
    assert printed and not {".", "relative/bin", str(temp)} & set(printed.split(os.pathsep))


def test_program_on_no_trusted_entry_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    temp = tmp_path / "temp"
    plant_git(temp)
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    monkeypatch.setenv("PATH", f".{os.pathsep}{temp}")
    with pytest.raises(process.GitError, match="trusted PATH"):
        process.run(["git", "--version"])


SECRETS = ("GH_TOKEN", "LINEAR_API_KEY", "OPENROUTER_API_KEY", "CLOCKIFY_API_KEY", "AWS_SECRET_ACCESS_KEY", "DB_URL")
SECRETS += ("SSH_AUTH_SOCK",)
SESSION = ("CLAUDECODE", "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_MESSAGING_TOKEN")
KEPT = (
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "TMPDIR",
    "HTTPS_PROXY",
    "http_proxy",
    "no_proxy",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_BASE_URL",
    "CLAUDE_CONFIG_DIR",
    "CLAUDE_CODE_USE_BEDROCK",
    "DECKHAND_STATE_DIR",
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "GIT_SSH_COMMAND",
    "GIT_SSH",
    "GIT_CONFIG_GLOBAL",
    "GIT_ASKPASS",
    "SSH_ASKPASS",
    "NODE_EXTRA_CA_CERTS",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "AWS_REGION",
    "AWS_PROFILE",
    "CLOUD_ML_REGION",
)


def test_a_claude_call_carries_only_the_allowed_environment(monkeypatch: pytest.MonkeyPatch):
    for name in list(os.environ):
        monkeypatch.delenv(name)
    for name in (*SECRETS, *SESSION, *KEPT):
        monkeypatch.setenv(name, "value")
    seen = {}

    def run(full, env=None, **kwargs):
        seen[Path(full[0]).name] = env
        return subprocess.CompletedProcess(full, 0, "", "")

    monkeypatch.setattr(process.subprocess, "run", run)
    monkeypatch.setattr(process, "program", lambda name, search: f"/usr/bin/{name}")
    monkeypatch.setattr(process, "trusted_path", lambda: "/usr/bin")
    process.run(["claude", "agents", "--json", "--all"])
    process.run(["git", "fetch", "origin"])
    assert set(seen["claude"]) == {"PATH", *KEPT}
    assert seen["claude"]["PATH"] == "/usr/bin"
    assert {*SECRETS, *SESSION, *KEPT} <= set(seen["git"])


ALONE = """
import os, sys, threading, time
from deckhand import process
marker = sys.argv[1]
out = {}
done = threading.Event()
def work():
    try:
        out["rc"] = process.alone(["sh", "-c", ': > "$0"; exec sleep 1', marker]).returncode
    finally:
        done.set()
threading.Thread(target=work).start()
deadline = time.monotonic() + 10
while not os.path.exists(marker) and not done.is_set() and time.monotonic() < deadline:
    time.sleep(0.01)
print("started" if os.path.exists(marker) else "not started", flush=True)
# On Python 3.12 a Thread.join interrupted by Ctrl-C marks the thread finished while it still runs.
while True:
    try:
        done.wait()
        break
    except KeyboardInterrupt:
        pass
print(out.get("rc"), flush=True)
"""


def test_a_child_run_alone_survives_a_ctrl_c_sent_to_its_parents_group(tmp_path: Path) -> None:
    import signal
    import sys

    root = Path(__file__).resolve().parent.parent
    parent = subprocess.Popen(
        [sys.executable, "-c", ALONE, str(tmp_path / "started")],
        cwd=root,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        assert parent.stdout is not None and parent.stdout.readline() == "started\n"
        os.killpg(parent.pid, signal.SIGINT)
        out, _ = parent.communicate(timeout=10)
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.communicate()
    assert out.strip() == "0"


def test_alone_gives_a_child_no_terminal_input():
    assert process.alone(["cat"]).stdout == ""


def test_run_never_hands_a_child_what_is_typed_into_this_terminal():
    read, write = os.pipe()
    os.write(write, b"typed\n")
    os.close(write)
    saved = os.dup(0)
    os.dup2(read, 0)
    try:
        assert process.run(["cat"]).stdout == ""
    finally:
        os.dup2(saved, 0)
        os.close(saved)
        os.close(read)


@pytest.mark.parametrize(
    "stderr",
    [
        "fatal: could not read Username for 'https://github.com': Device not configured\n",
        "ssh_askpass: exec(/usr/bin/ssh-askpass): No such file or directory\n"
        "Host key verification failed: read_passphrase: can't open /dev/tty: Device not configured\n",
    ],
)
def test_a_prompt_with_no_terminal_says_how_to_load_the_key(stderr: str) -> None:
    error = process.GitError("git push", 128, stderr)
    assert error.stderr_tail == process.NO_PROMPT
    assert "Device not configured" not in str(error)


@pytest.mark.parametrize(
    ("name", "found"),
    [
        ("ANTHROPIC_API_KEY", True),
        ("ANTHROPIC_BASE_URL", True),
        ("CLAUDE_CODE_OAUTH_TOKEN", True),
        ("AWS_SECRET", True),
        ("DB_PASSWORD", True),
        ("CLAUDE_CODE_CLIENT_KEY_PASSPHRASE", True),
        ("MY_KEY_ID", False),
        ("anthropic_api_key", False),
        ("PATH", False),
    ],
)
def test_a_secret_is_a_model_variable_or_a_credential_suffix(name: str, found: bool) -> None:
    assert process.secret(name) is found


def test_the_claude_process_still_carries_the_model_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a")
    assert process.environment("claude", "/usr/bin")["ANTHROPIC_API_KEY"] == "a"


def test_a_claude_process_never_carries_the_agent_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")
    process.record_agent(answers.state_dir(), {"SSH_AUTH_SOCK": "/tmp/agent.sock"})
    assert "SSH_AUTH_SOCK" not in process.environment("claude", "/usr/bin")


def test_deckhands_git_takes_the_socket_the_engine_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)
    process.record_agent(answers.state_dir(), {"SSH_AUTH_SOCK": "/tmp/agent.sock"})
    assert process.environment("git", "/usr/bin")["SSH_AUTH_SOCK"] == "/tmp/agent.sock"


def test_a_socket_already_in_the_environment_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SSH_AUTH_SOCK", "/run/own.sock")
    process.record_agent(answers.state_dir(), {"SSH_AUTH_SOCK": "/tmp/agent.sock"})
    assert process.environment("git", "/usr/bin")["SSH_AUTH_SOCK"] == "/run/own.sock"


def test_git_runs_without_a_socket_when_the_state_holds_none(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path / "missing"))
    assert "SSH_AUTH_SOCK" not in process.environment("git", "/usr/bin")
    (tmp_path / "missing").mkdir()
    (tmp_path / "missing" / process.AGENT_FILE).mkdir()
    assert "SSH_AUTH_SOCK" not in process.environment("git", "/usr/bin")


def test_alone_honors_a_time_limit():
    with pytest.raises(process.GitError):
        process.alone(["sleep", "5"], timeout=0.2)
