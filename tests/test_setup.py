from __future__ import annotations

import http.client
import json
import os
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from deckhand import answers, launch, policyfile, process, sandbox, settings, watch
from deckhand.cli import main
from deckhand.config import LocalConfig
from deckhand.linear import client
from deckhand.linear.client import LinearError
from deckhand.linear.workspace import Workspace
from deckhand.process import GitError
from deckhand.statusline import Places
from deckhand.step import Refusal
from deckhand.steps import setup as setup_step
from deckhand.steps.setup import Setup
from deckhand.store.fake import FakeStore
from deckhand.store.local import default_path
from deckhand.store.state import LocalState
from tests.test_upgrade import named


class FakeLinear:
    def __init__(self, *keys: str, states: list[tuple[str, str]] | None = None) -> None:
        self.teams = {
            key: {
                "id": f"team-{key}",
                "key": key,
                "states": [{"id": f"s-{name}", "name": name, "type": kind} for name, kind in (states or [])],
                "automation": [],
                "labels": [],
                "autoArchivePeriod": 6.0,
                "autoCloseParentIssues": False,
            }
            for key in keys
        }
        self.project_labels: list[dict] = []
        self.writes: list[tuple[str, dict]] = []
        self.fail_after: int | None = None
        self.more = False
        self.attachments: list[dict] = []
        self.listed = 0
        self.reads = {
            "TeamStates": ("states", "states"),
            "TeamLabels": ("labels", "labels"),
            "TeamAutomation": ("gitAutomationStates", "automation"),
        }

    def _team(self, team_id: str) -> dict:
        return next(team for team in self.teams.values() if team["id"] == team_id)

    def query(self, document: str, variables: dict) -> dict:
        name = re.search(r"(?:query|mutation) (\w+)", document).group(1)
        if name == "TeamByKey":
            found = self.teams.get(variables["key"])
            if found is None:
                return {"teams": {"nodes": []}}
            keep = ("id", "key", "autoArchivePeriod", "autoCloseParentIssues")
            return {"teams": {"nodes": [{k: found[k] for k in keep}]}}
        if name == "WorkspaceProjectLabels":
            return {"projectLabels": {"nodes": self.project_labels, "pageInfo": {"hasNextPage": self.more}}}
        if name == "LegacyAttachments":
            self.listed += 1
            start = int(variables["after"] or 0)
            rows = self.attachments[start : start + 250]
            end = start + len(rows)
            info = {"hasNextPage": end < len(self.attachments), "endCursor": str(end)}
            return {"attachments": {"nodes": rows, "pageInfo": info}}
        if name in self.reads:
            field, source = self.reads[name]
            rows = self._team(variables["id"])[source]
            return {"team": {field: {"nodes": rows, "pageInfo": {"hasNextPage": self.more}}}}
        if self.fail_after is not None and len(self.writes) >= self.fail_after:
            raise LinearError("network", "could not reach Linear")
        self.writes.append((name, variables))
        data = variables.get("input", {})
        if name == "WorkflowStateCreate":
            team = self._team(data["teamId"])
            team["states"].append({"id": f"s-{data['name']}", "name": data["name"], "type": data["type"]})
        elif name == "IssueLabelCreate":
            team = self._team(data["teamId"])
            parent = next((x for x in team["labels"] if x["id"] == data.get("parentId")), None)
            team["labels"].append(
                {
                    "id": data["id"],
                    "name": data["name"],
                    "isGroup": data.get("isGroup", False),
                    "parent": {"name": parent["name"]} if parent else None,
                }
            )
        elif name == "ProjectLabelCreate":
            self.project_labels.append({"id": data["id"], "name": data["name"], "isGroup": False})
        elif name == "GitAutomationStateCreate":
            team = self._team(data["teamId"])
            state = next(x for x in team["states"] if x["id"] == data["stateId"])
            team["automation"].append(
                {"id": f"a-{data['event']}", "event": data["event"], "state": {"name": state["name"]}}
            )
        elif name == "GitAutomationStateUpdate":
            for team in self.teams.values():
                for row in team["automation"]:
                    if row["id"] == variables["id"]:
                        row["state"] = {"name": next(x for x in team["states"] if x["id"] == data["stateId"])["name"]}
        elif name == "AttachmentDelete":
            self.attachments = [x for x in self.attachments if x["id"] != variables["id"]]
        elif name == "TeamUpdate":
            team = self._team(variables["id"])
            team["autoArchivePeriod"] = data["autoArchivePeriod"]
            team["autoCloseParentIssues"] = data["autoCloseParentIssues"]
        return {name[0].lower() + name[1:]: {"success": True}}


@pytest.fixture(autouse=True)
def places(tmp_path: Path) -> Places:
    home = tmp_path / "home"
    return Places(
        settings=home / ".claude" / "settings.json",
        managed=tmp_path / "managed",
        project=tmp_path / "project",
        ccstatusline=home / ".config" / "ccstatusline" / "settings.json",
        ccline=home / ".claude" / "ccline" / "config.toml",
        config=Path(os.environ["DECKHAND_CONFIG_DIR"]),
        root=tmp_path / "plugin",
    )


@pytest.fixture(autouse=True)
def isolated_places(monkeypatch: pytest.MonkeyPatch, places: Places) -> None:
    monkeypatch.setattr(Places, "here", classmethod(lambda cls: places))


class Shell:
    def __init__(
        self, names: dict[Path, str] | None = None, on_origin: set[Path] = frozenset(), pr: str = "", **kinds: set
    ) -> None:
        self.names, self.on_origin, self.pr = names or {}, on_origin, pr
        self.policy = "repository_label = 'widgets'\n"
        self.unset, self.no_gh = kinds.get("unset", set()), kinds.get("no_gh", False)
        self.argvs: list[list[str]] = []

    def __call__(self, argv, cwd=None, stdin=None, timeout=None):
        self.argvs.append(argv)
        out, code = "", 0
        if argv[0] == "gh" and self.no_gh:
            raise GitError("gh", -1, process.UNTRUSTED.format("gh"))
        if argv[:2] == ["git", "rev-parse"] and "origin/HEAD" in argv:
            code = 128 if cwd in self.unset else 0
        elif argv[:3] == ["gh", "repo", "view"]:
            out = json.dumps({"nameWithOwner": self.names.get(cwd, "acme/widgets")})
        elif argv[:2] == ["git", "show"]:
            code, out = (0, self.policy) if cwd in self.on_origin else (128, "")
        elif argv[:3] == ["gh", "pr", "list"]:
            out = json.dumps([{"number": 3, "url": self.pr}] if self.pr else [])
        return subprocess.CompletedProcess(argv, code, out, "")


def make(linear: FakeLinear, shell: Shell | None = None, store: FakeStore | None = None) -> Setup:
    return Setup(workspace=Workspace(linear), runner=shell or Shell(), store=store or FakeStore())


ARGS = ["--team-key", "ACME", "--repository", "widgets=acme/widgets"]


def test_apply_twice_writes_once(capsys: pytest.CaptureFixture[str]):
    linear = FakeLinear("ACME")
    setup = make(linear)
    setup.apply(ARGS)
    first = len(linear.writes)
    assert first > 0
    capsys.readouterr()
    setup.apply(ARGS)
    assert len(linear.writes) == first
    assert "no changes" in capsys.readouterr().out


SETTINGS = settings.issue_id("ACME")


def test_setup_creates_the_settings_issue_canceled_with_the_defaults():
    store = FakeStore()
    make(FakeLinear("ACME"), store=store).apply(ARGS)
    assert store.writes == [
        ("create_issue", SETTINGS),
        ("cancel_issue", SETTINGS),
        ("put_record", SETTINGS, "team-settings", "ACME"),
    ]
    [issue] = store.issues([SETTINGS])
    assert (issue["state"], issue["project"], issue["labels"]) == ("Canceled", None, [])
    assert settings.of(store, "ACME") == (settings.Settings(1, False), None)


def test_setup_rerun_writes_nothing():
    store = FakeStore()
    setup = make(FakeLinear("ACME"), store=store)
    setup.apply(ARGS)
    store.writes.clear()
    setup.apply(ARGS)
    assert store.writes == []


def test_setup_flags_write_a_new_version():
    store = FakeStore()
    setup = make(FakeLinear("ACME"), store=store)
    setup.apply(ARGS)
    store.writes.clear()
    setup.apply([*ARGS, "--features-in-progress", "3", "--second-signoff", "on"])
    assert store.writes == [("put_record", SETTINGS, "team-settings", "ACME")]
    assert settings.of(store, "ACME") == (settings.Settings(3, True), None)
    store.writes.clear()
    setup.apply([*ARGS, "--features-in-progress", "3", "--second-signoff", "on"])
    assert store.writes == []
    setup.apply([*ARGS, "--second-signoff", "off"])
    assert settings.of(store, "ACME") == (settings.Settings(3, False), None)


@pytest.mark.parametrize(
    "flags",
    [["--features-in-progress", "0"], ["--features-in-progress", "10"], ["--second-signoff", "yes"]],
)
def test_setup_refuses_a_bad_settings_flag_before_any_write(flags: list[str]):
    linear, store = FakeLinear("ACME"), FakeStore()
    with pytest.raises(Refusal, match="takes"):
        make(linear, store=store).apply([*ARGS, *flags])
    assert linear.writes == [] and store.writes == []


def test_setup_context_writes_no_settings():
    store = FakeStore()
    make(FakeLinear("ACME"), store=store).context(ARGS)
    assert store.writes == []


@pytest.mark.parametrize("key", ["ACME", "ZED"])
def test_any_team_key(key: str):
    linear = FakeLinear("ACME", "ZED")
    setup = make(linear)
    setup.apply(["--team-key", key, "--repository", "widgets=acme/widgets"])
    other = "ZED" if key == "ACME" else "ACME"
    assert linear.teams[key]["autoCloseParentIssues"] is True
    assert linear.teams[key]["autoArchivePeriod"] == 1
    assert {x["name"] for x in linear.teams[key]["labels"]} == {"Repository", "widgets"}
    assert linear.teams[other]["labels"] == []
    assert linear.teams[other]["autoArchivePeriod"] == 6.0
    events = {row["event"]: row["state"]["name"] for row in linear.teams[key]["automation"]}
    assert events == {"draft": "In Progress", "start": "In Review", "merge": "Done"}


def test_existing_states_kept_and_missing_added():
    linear = FakeLinear("ACME", states=[("Backlog", "backlog"), ("Triage", "triage"), ("Done", "completed")])
    setup = make(linear)
    setup.apply(ARGS)
    names = [state["name"] for state in linear.teams["ACME"]["states"]]
    assert names[:3] == ["Backlog", "Triage", "Done"]
    assert sorted(names[3:]) == ["Canceled", "In Progress", "In Review"]
    created = {w[1]["input"]["name"]: w[1]["input"]["type"] for w in linear.writes if w[0] == "WorkflowStateCreate"}
    assert created == {"In Progress": "started", "In Review": "started", "Canceled": "canceled"}


def test_context_lists_planned_changes_without_writing(capsys: pytest.CaptureFixture[str]):
    linear = FakeLinear("ACME", states=[("Triage", "triage")])
    setup = make(linear)
    setup.context(ARGS)
    out = capsys.readouterr().out
    assert linear.writes == []
    assert "Triage" in out
    assert "create state In Progress" in out
    assert "create label group Repository" in out
    assert "acme/widgets" in out and "auto_merge" not in out
    config_dir = Path(os.environ["DECKHAND_CONFIG_DIR"])
    assert f"would write {config_dir / 'config.toml'}" in out
    assert not config_dir.exists()


def test_refuses_without_team_key():
    linear = FakeLinear("ACME")
    setup = make(linear)
    with pytest.raises(Refusal):
        setup.apply(["--repository", "widgets=acme/widgets"])
    assert linear.writes == []


def test_context_without_team_key_reads_it_from_config(capsys: pytest.CaptureFixture[str]):
    config_dir = Path(os.environ["DECKHAND_CONFIG_DIR"])
    config_dir.mkdir(parents=True)
    (config_dir / "config.toml").write_text('team_key = "ACME"\n')
    linear = FakeLinear("ACME")
    make(linear).context(["--repository", "widgets=acme/widgets"])
    out = capsys.readouterr().out
    assert "team ACME: found" in out
    assert "acme/widgets" in out
    assert linear.writes == []


def test_context_without_any_team_key_prints_what_setup_needs(capsys: pytest.CaptureFixture[str]):
    linear = FakeLinear("ACME")
    make(linear).context([])
    out = capsys.readouterr().out
    assert "--team-key KEY" in out
    assert "found" not in out
    assert linear.writes == []
    assert not Path(os.environ["DECKHAND_CONFIG_DIR"]).exists()


def test_refuses_unknown_team_before_any_write():
    linear = FakeLinear("ACME")
    setup = make(linear)
    with pytest.raises(Refusal, match="NOPE"):
        setup.apply(["--team-key", "NOPE"])
    assert linear.writes == []


def test_refuses_malformed_repository_before_any_write():
    linear = FakeLinear("ACME")
    setup = make(linear)
    with pytest.raises(Refusal):
        setup.apply(["--team-key", "ACME", "--repository", "widgets"])
    assert linear.writes == []


@pytest.mark.parametrize("verb", ["context", "apply"])
def test_setup_has_no_auto_merge_option(verb: str):
    linear = FakeLinear("ACME")
    setup = make(linear)
    with pytest.raises(Refusal, match="--enable-auto-merge"):
        getattr(setup, verb)([*ARGS, "--enable-auto-merge"])
    assert linear.writes == []


def test_setup_ensures_the_workspace_project_label_once():
    linear = FakeLinear("ACME", "ZED")
    setup = make(linear)
    setup.apply(ARGS)
    setup.apply(["--team-key", "ZED"])
    created = [w[1]["input"] for w in linear.writes if w[0] == "ProjectLabelCreate"]
    assert [row["name"] for row in created] == ["deckhand"]
    assert "teamId" not in created[0]


def test_wrong_automation_state_is_updated_not_created():
    linear = FakeLinear("ACME", states=[(n, "started") for n in ("In Progress", "In Review", "Done", "Backlog")])
    linear.teams["ACME"]["automation"] = [{"id": "a-merge", "event": "merge", "state": {"name": "In Review"}}]
    setup = make(linear)
    setup.apply(ARGS)
    names = [w[0] for w in linear.writes]
    assert "GitAutomationStateUpdate" in names
    assert [w[1]["input"]["event"] for w in linear.writes if w[0] == "GitAutomationStateCreate"] == ["draft", "start"]
    update = next(w for w in linear.writes if w[0] == "GitAutomationStateUpdate")
    assert update[1] == {"id": "a-merge", "input": {"stateId": "s-Done"}}


def test_rerun_after_partial_apply_writes_only_what_is_missing():
    linear = FakeLinear("ACME")
    setup = make(linear)
    linear.fail_after = 3
    with pytest.raises(LinearError):
        setup.apply(ARGS)
    done = list(linear.writes)
    assert len(done) == 3
    linear.fail_after = None
    setup.apply(ARGS)
    rest = linear.writes[3:]
    assert all(w not in done for w in rest)
    before = len(linear.writes)
    setup.apply(ARGS)
    assert len(linear.writes) == before
    assert len(linear.teams["ACME"]["states"]) == 5


def test_context_without_team_prints_message_and_does_not_raise(capsys: pytest.CaptureFixture[str]):
    linear = FakeLinear("ACME")
    setup = make(linear)
    setup.context(["--team-key", "NOPE"])
    assert "no team has this key" in capsys.readouterr().out
    assert linear.writes == []


def test_team_past_one_page_refuses():
    linear = FakeLinear("ACME")
    linear.more = True
    setup = make(linear)
    with pytest.raises(Refusal, match="more than"):
        setup.apply(ARGS)
    assert linear.writes == []


KEY = "lin_api_personalvalue"


@pytest.fixture
def through_main(tmp_path, monkeypatch: pytest.MonkeyPatch):
    from deckhand.step import REGISTRY

    config = tmp_path / "deckhand"
    config.mkdir()
    (config / "linear-app.json").write_text('{"client_id": "cid", "client_secret": "csecret"}')
    (config / "linear-personal.key").write_text(KEY)
    for path in config.iterdir():
        path.chmod(0o600)
    monkeypatch.setenv("DECKHAND_CONFIG_DIR", str(config))
    monkeypatch.setitem(REGISTRY, "setup", Setup())
    requests: list[str] = []

    class Revoked:
        status = 401
        reason = "x"
        headers = http.client.HTTPMessage()

        def read(self) -> bytes:
            return b""

    class Connection:
        def __init__(self, host: str, port: int | None = None, timeout: float | None = None) -> None:
            pass

        def request(self, method: str, url: str, body: bytes | None = None, headers: dict | None = None) -> None:
            requests.append(url)

        def getresponse(self) -> Revoked:
            return Revoked()

        def set_tunnel(self, host: str) -> None:
            pass

        def close(self) -> None:
            pass

    monkeypatch.setattr(http.client, "HTTPSConnection", Connection)
    client.default_transport.reset()
    yield config, requests
    client.default_transport.reset()


def test_revoked_key_refuses_through_main_naming_the_key_file(through_main, capsys: pytest.CaptureFixture[str]):
    config, requests = through_main
    assert main(["setup", "apply", "--team-key", "ACME"]) == 1
    captured = capsys.readouterr()
    assert len(requests) == 2
    assert captured.err == f"deckhand: unauthorized: check {config / 'linear-personal.key'}\n"
    assert KEY not in captured.out + captured.err
    assert "Traceback" not in captured.err


@pytest.mark.parametrize("verb", ["context", "apply"])
@pytest.mark.parametrize("raw", [KEY.encode() + b"\xff", KEY.encode() + b"\nlin_api_second"])
def test_unusable_key_never_reaches_the_output(through_main, capsys: pytest.CaptureFixture[str], verb, raw):
    config, requests = through_main
    (config / "linear-personal.key").write_bytes(raw)
    main(["setup", verb, "--team-key", "ACME"])
    captured = capsys.readouterr()
    assert requests == []
    assert "lin_api" not in captured.out + captured.err
    assert "Traceback" not in captured.err


def test_context_json_prints_the_same_facts(capsys: pytest.CaptureFixture[str]):
    linear = FakeLinear("ACME", states=[("Triage", "triage"), ("Done", "completed")])
    linear.teams["ACME"]["automation"] = [{"id": "a-merge", "event": "merge", "state": {"name": "Done"}}]
    linear.teams["ACME"]["labels"] = [{"id": "l1", "name": "Bug", "isGroup": False, "parent": None}]
    setup = make(linear)
    setup.context([*ARGS, "--json"])
    facts = json.loads(capsys.readouterr().out)
    assert linear.writes == []
    assert facts["team"] == {"key": "ACME", "found": True}
    assert facts["states"] == [
        {"name": "Triage", "type": "triage", "designed": False},
        {"name": "Done", "type": "completed", "designed": True},
    ]
    assert facts["automation"] == [{"event": "merge", "state": "Done"}]
    assert facts["labels"] == ["Bug"]
    assert facts["repositories"] == [{"label": "widgets", "repository": "acme/widgets"}]
    assert "create state In Progress" in facts["planned_changes"]
    assert "create label widgets under Repository" in facts["planned_changes"]


def test_context_json_for_a_missing_team(capsys: pytest.CaptureFixture[str]):
    setup = make(FakeLinear("ACME"))
    setup.context(["--team-key", "NOPE", "--json"])
    facts = json.loads(capsys.readouterr().out)
    assert facts["team"] == {"key": "NOPE", "found": False}
    assert facts["statusline"]["owner"] == "none"


def test_apply_refuses_json():
    linear = FakeLinear("ACME")
    setup = make(linear)
    with pytest.raises(Refusal, match="--json"):
        setup.apply([*ARGS, "--json"])
    assert linear.writes == []


def test_a_setup_rerun_keeps_sandbox_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(sandbox, "TEMP", ())
    (Path.home() / "cache").mkdir(parents=True)
    config_dir = Path(os.environ["DECKHAND_CONFIG_DIR"])
    config_dir.mkdir(parents=True)
    (config_dir / "config.toml").write_text('sandbox_read = ["/opt/sdk"]\nsandbox_write = ["~/cache"]\n')
    clone = tmp_path / "widgets"
    clone.mkdir()
    make(FakeLinear("ACME")).apply([*ARGS, "--clone", f"widgets={clone}"])
    written = LocalConfig.load(config_dir / "config.toml")
    assert (written.sandbox_read, written.sandbox_write) == (["/opt/sdk"], ["~/cache"])


def test_setup_refuses_a_sandbox_read_entry_holding_a_clone(tmp_path: Path):
    config_dir = Path(os.environ["DECKHAND_CONFIG_DIR"])
    config_dir.mkdir(parents=True)
    before = f'sandbox_read = ["{tmp_path / "widgets"}"]\n'
    (config_dir / "config.toml").write_text(before)
    clone = tmp_path / "widgets"
    clone.mkdir()
    linear = FakeLinear("ACME")
    with pytest.raises(Refusal) as refused:
        make(linear).apply([*ARGS, "--clone", f"widgets={clone}"])
    assert refused.value.rule == f"sandbox_read entry {clone} would make {clone} unwritable to a hand"
    assert (config_dir / "config.toml").read_text() == before and linear.writes == []
    assert not (config_dir / "captain-settings.json").exists()


def test_setup_refuses_a_sandbox_write_entry_opening_a_credential_folder(tmp_path: Path):
    config_dir = Path(os.environ["DECKHAND_CONFIG_DIR"])
    config_dir.mkdir(parents=True)
    before = 'sandbox_write = ["~/.ssh"]\n'
    (config_dir / "config.toml").write_text(before)
    clone = tmp_path / "widgets"
    clone.mkdir()
    linear = FakeLinear("ACME")
    with pytest.raises(Refusal) as refused:
        make(linear).apply([*ARGS, "--clone", f"widgets={clone}"])
    ssh = Path.home() / ".ssh"
    assert refused.value.rule == f"sandbox_write entry ~/.ssh would open {ssh}, which a hand must never write"
    assert (config_dir / "config.toml").read_text() == before and linear.writes == []
    assert not (config_dir / "captain-settings.json").exists()


def local_files(config_dir: Path) -> dict[str, tuple[int, str]]:
    return {
        name: ((config_dir / name).stat().st_mtime_ns, (config_dir / name).read_text())
        for name in ("config.toml", "captain-settings.json")
    }


def test_setup_writes_config_once(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(sandbox, "TEMP", ())
    (Path.home() / ".cache" / "uv").mkdir(parents=True)
    config_dir = Path(os.environ["DECKHAND_CONFIG_DIR"])
    config_dir.mkdir(parents=True)
    (config_dir / "config.toml").write_text('sandbox_write = ["~/.cache/uv"]\n\n[clones]\ngadgets = "/elsewhere"\n')
    clone = tmp_path / "widgets"
    clone.mkdir()
    setup = make(FakeLinear("ACME"))
    args = [*ARGS, "--clone", f"widgets={clone}", "--slot-cap", "3"]
    setup.apply(args)
    out = capsys.readouterr().out
    assert LocalConfig.load(config_dir / "config.toml") == LocalConfig(
        clones={"gadgets": Path("/elsewhere"), "widgets": clone},
        slot_cap=3,
        team_key="ACME",
        sandbox_write=["~/.cache/uv"],
        teams={"ACME": "team-ACME"},
    )
    captain = json.loads((config_dir / "captain-settings.json").read_text())
    clones = [Path("/elsewhere"), clone]
    assert captain == launch.captain_settings(launch.protected(config_dir, answers.state_dir()), clones=clones)
    copied_line = (
        f"copy this: cd {shlex.quote(str(Path.cwd()))} && "
        f"claude --settings {config_dir / 'captain-settings.json'} --allowedTools Grep,Glob"
        " --name captain /deckhand:captain"
    )
    assert out.splitlines()[-1] == copied_line
    assert f"wrote {config_dir / 'config.toml'}" in out
    assert f"wrote {config_dir / 'deckhand'}" in out
    assert os.access(config_dir / "deckhand", os.X_OK)
    first = local_files(config_dir)
    setup.apply(args)
    out = capsys.readouterr().out
    assert local_files(config_dir) == first
    assert "wrote" not in out
    assert out.splitlines()[-1] == copied_line


def test_setup_names_the_captain_with_the_operator(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    config_dir = Path(os.environ["DECKHAND_CONFIG_DIR"])
    config_dir.mkdir(parents=True)
    (config_dir / "config.toml").write_text('operator = "ana"\n')
    clone = tmp_path / "widgets"
    clone.mkdir()
    make(FakeLinear("ACME")).apply([*ARGS, "--clone", f"widgets={clone}"])
    settings_file = config_dir / "captain-settings.json"
    assert capsys.readouterr().out.splitlines()[-1] == (
        f"copy this: cd {shlex.quote(str(Path.cwd()))} && "
        f"claude --settings {settings_file} --allowedTools Grep,Glob --name ana.captain /deckhand:captain"
    )
    assert LocalConfig.load(config_dir / "config.toml").operator == "ana"


@pytest.mark.parametrize(
    ("running", "opened"),
    [
        ((), ["deckhand engine", "deckhand captain"]),
        (("engine",), ["deckhand captain"]),
        (("engine", "captain"), []),
    ],
)
def test_setup_opens_the_engine_then_the_captain_unless_each_runs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    running: tuple[str, ...],
    opened: list[str],
):
    monkeypatch.setenv("KITTY_LISTEN_ON", "unix:/tmp/kitty-7")
    monkeypatch.setattr(shutil, "which", lambda name, path=None: f"/usr/bin/{name}")
    with LocalState(default_path()) as rows:
        if "engine" in running:
            rows.beat(4242, time.time())
        if "captain" in running:
            rows.put(watch.WATCHER, {"at": time.time()})
    clone, shell = tmp_path / "widgets", Shell()
    clone.mkdir()
    make(FakeLinear("ACME"), shell).apply([*ARGS, "--clone", f"widgets={clone}"])
    tabs = [argv for argv in shell.argvs if argv[0] == "kitten"]
    assert [argv[argv.index("--tab-title") + 1] for argv in tabs] == opened
    assert {argv[argv.index("--cwd") + 1] for argv in tabs} <= {str(Path.cwd())}
    last = capsys.readouterr().out.splitlines()[-1]
    assert last == "tabs: deckhand opens them in kitty" if not opened else last.startswith("opened in a new tab: cd ")


def kitty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KITTY_LISTEN_ON", "unix:/tmp/kitty-7")
    monkeypatch.setattr(shutil, "which", lambda name, path=None: f"/usr/bin/{name}")


def test_an_apply_with_nothing_to_change_still_opens_the_tabs_in_its_folder(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    linear = FakeLinear("ACME")
    make(linear).apply(ARGS)
    capsys.readouterr()
    kitty(monkeypatch)
    shell = Shell()
    make(linear, shell).apply(ARGS)
    tabs = [argv for argv in shell.argvs if argv[0] == "kitten"]
    assert [argv[argv.index("--tab-title") + 1] for argv in tabs] == ["deckhand engine", "deckhand captain"]
    assert [argv[argv.index("--cwd") + 1] for argv in tabs] == [str(Path.cwd())] * 2
    assert "no changes" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("running", "said"),
    [
        ((), "tabs to open when setup applies: deckhand engine, deckhand captain, in {}"),
        (("engine", "captain"), "tabs to open when setup applies: none; the engine and the captain run or just opened"),
    ],
)
def test_context_opens_no_tab_and_says_which_open_when_setup_applies(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, running: tuple[str, ...], said: str
):
    kitty(monkeypatch)
    with LocalState(default_path()) as rows:
        if running:
            rows.beat(4242, time.time())
            rows.put(watch.WATCHER, {"at": time.time()})
    shell = Shell()
    make(FakeLinear("ACME"), shell).context(ARGS)
    assert not [argv for argv in shell.argvs if argv[0] in ("kitten", "pbcopy")]
    out = capsys.readouterr().out
    assert out.splitlines()[-1] == said.format(Path.cwd())
    assert "then launch" not in out


def test_a_second_apply_opens_no_tab_the_first_just_opened(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    kitty(monkeypatch)
    linear, shell = FakeLinear("ACME"), Shell()
    make(linear, shell).apply(ARGS)
    make(linear, shell).apply(ARGS)
    assert len([argv for argv in shell.argvs if argv[0] == "kitten"]) == 2
    capsys.readouterr()
    make(linear).context(ARGS)
    assert capsys.readouterr().out.splitlines()[-1] == (
        "tabs to open when setup applies: none; the engine and the captain run or just opened"
    )


def test_context_says_when_apply_only_opens_tabs(capsys: pytest.CaptureFixture[str]):
    linear = FakeLinear("ACME")
    make(linear).context(ARGS)
    assert setup_step.UNCHANGED not in capsys.readouterr().out
    make(linear).apply(ARGS)
    capsys.readouterr()
    make(linear).context(ARGS)
    assert setup_step.UNCHANGED in capsys.readouterr().out.splitlines()
    make(linear).context([*ARGS, "--slot-cap", "4"])
    assert setup_step.UNCHANGED not in capsys.readouterr().out


def test_setup_keeps_tabs_turned_off(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    config_dir = Path(os.environ["DECKHAND_CONFIG_DIR"])
    config_dir.mkdir(parents=True)
    (config_dir / "config.toml").write_text("open_tabs = false\n")
    clone = tmp_path / "widgets"
    clone.mkdir()
    make(FakeLinear("ACME")).apply([*ARGS, "--clone", f"widgets={clone}"])
    assert LocalConfig.load(config_dir / "config.toml").open_tabs is False
    assert "tabs: off in config, so deckhand copies each line" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("extra", "rule"),
    [
        (["--clone", "widgets=/no/such/clone"], "--clone LABEL=PATH needs a directory"),
        (["--clone", "widgets"], "--clone LABEL=PATH needs a directory"),
        (["--slot-cap", "0"], "--slot-cap takes a positive integer"),
        (["--slot-cap", "two"], "--slot-cap takes a positive integer"),
    ],
)
def test_setup_refuses_bad_local_flags_before_any_write(extra: list[str], rule: str):
    linear = FakeLinear("ACME")
    setup = make(linear)
    with pytest.raises(Refusal, match=rule):
        setup.apply([*ARGS, *extra])
    assert linear.writes == []
    assert not Path(os.environ["DECKHAND_CONFIG_DIR"]).exists()


def test_parse_returns_every_flag(tmp_path: Path):
    args = ["--team-key", "ACME", "--clone", f"widgets={tmp_path}", "--slot-cap", "2"]
    parsed = setup_step._parse([*args, "--features-in-progress", "2", "--second-signoff", "off"])
    assert parsed == {
        "team_key": "ACME",
        "repositories": {},
        "clones": {"widgets": tmp_path},
        "slot_cap": 2,
        "statusline": None,
        "policies": {},
        "features_in_progress": 2,
        "second_signoff": False,
        "source": None,
    }


def test_setup_records_the_source_clone_and_keeps_it(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    config_dir = Path(os.environ["DECKHAND_CONFIG_DIR"])
    source = tmp_path / "deckhand"
    source.mkdir()
    make(FakeLinear("ACME")).apply(["--team-key", "ACME", "--source", str(source)])
    make(FakeLinear("ACME")).apply(ARGS)
    assert LocalConfig.load(config_dir / "config.toml").source == source


def test_setup_refuses_a_source_that_is_not_a_directory(tmp_path: Path):
    with pytest.raises(Refusal, match="--source PATH needs a directory"):
        setup_step._parse([*ARGS, "--source", str(tmp_path / "absent")])


def test_statusline_apply_installs_without_linear(places: Places, capsys: pytest.CaptureFixture[str]):
    linear = FakeLinear("ACME")
    make(linear).apply(["--statusline"])
    out = capsys.readouterr().out
    assert linear.writes == []
    line = json.loads(places.settings.read_text())["statusLine"]
    assert line["command"].endswith("statusline-segment --color")
    assert f"wrote {places.settings}" in out
    assert "launch" not in out and "claude --settings" not in out


def test_statusline_remove_restores_the_settings(places: Places, capsys: pytest.CaptureFixture[str]):
    places.settings.parent.mkdir(parents=True)
    places.settings.write_bytes(b'{"statusLine": {"type": "command", "command": "printf mine"}}')
    setup = make(FakeLinear("ACME"))
    setup.apply(["--statusline"])
    setup.apply(["--statusline-remove"])
    assert places.settings.read_bytes() == b'{"statusLine": {"type": "command", "command": "printf mine"}}'
    assert f"restored {places.settings}" in capsys.readouterr().out


@pytest.mark.parametrize(
    "args",
    [
        ["--statusline", "--team-key", "ACME"],
        ["--team-key", "ACME", "--statusline-remove"],
        ["--statusline", "--statusline-remove"],
    ],
)
def test_statusline_takes_no_other_flag(places: Places, args: list[str]):
    linear = FakeLinear("ACME")
    with pytest.raises(Refusal, match="--statusline"):
        make(linear).apply(args)
    assert linear.writes == []
    assert not places.settings.exists()


def test_context_reports_the_status_line_even_without_a_team(places: Places, capsys: pytest.CaptureFixture[str]):
    places.settings.parent.mkdir(parents=True)
    places.settings.write_text('{"statusLine": {"type": "command", "command": "npx -y ccstatusline@latest"}}')
    make(FakeLinear("ACME")).context([])
    out = capsys.readouterr().out
    assert "--team-key KEY" in out
    assert "status line: ccstatusline" in out
    assert "wrapper" in out


def test_context_statusline_alone_skips_linear(places: Places, capsys: pytest.CaptureFixture[str]):
    Setup(workspace=None).context(["--statusline"])
    out = capsys.readouterr().out
    assert out.splitlines()[0] == "status line: none"
    assert f"would write {places.settings}" in out
    assert not places.settings.exists()


def test_context_never_fails_on_a_broken_settings_file(places: Places, capsys: pytest.CaptureFixture[str]):
    places.settings.parent.mkdir(parents=True)
    places.settings.write_text("{broken")
    make(FakeLinear("ACME")).context(["--statusline"])
    out = capsys.readouterr().out
    assert "status line: unknown" in out
    assert "not valid JSON" in out


def test_context_statusline_with_other_flags_prints_the_usage(capsys: pytest.CaptureFixture[str]):
    Setup(workspace=None).context(["--statusline", "--team-key", "ACME"])
    out = capsys.readouterr().out
    assert "--statusline takes no other flag" in out
    assert "status line: none" in out


def test_team_labels_past_one_page_are_read_in_full():
    linear = FakeLinear("ACME")
    team = linear.teams["ACME"]
    first = [{"id": f"l{n}", "name": f"label-{n}", "isGroup": False, "parent": None} for n in range(100)]
    rest = [{"id": "l100", "name": "label-100", "isGroup": False, "parent": None}]
    asked: list[object] = []
    plain = linear.query

    def query(document: str, variables: dict) -> dict:
        if "query TeamLabels" not in document:
            return plain(document, variables)
        asked.append(variables["after"])
        if variables["after"] is None:
            return {"team": {"labels": {"nodes": first, "pageInfo": {"hasNextPage": True, "endCursor": "c1"}}}}
        return {"team": {"labels": {"nodes": rest, "pageInfo": {"hasNextPage": False, "endCursor": None}}}}

    linear.query = query
    found = Workspace(linear).team("ACME")
    assert len(found["labels"]["nodes"]) == 101
    assert asked == [None, "c1"]
    assert team["id"] == found["id"]


def attachment(id: str, url: str, team: str = "ACME") -> dict:
    return {"id": id, "url": url, "issue": {"team": {"id": f"team-{team}"}}}


def deletes(linear: FakeLinear) -> list[str]:
    return [variables["id"] for name, variables in linear.writes if name == "AttachmentDelete"]


def test_setup_context_counts_legacy_attachments(capsys: pytest.CaptureFixture[str]):
    linear = FakeLinear("ACME")
    linear.attachments = [
        attachment("a1", "https://deckhand.invalid/record/one"),
        attachment("a2", "https://deckhand.invalid/record/two"),
    ]
    make(linear).context(ARGS)
    assert "delete 2 deckhand.invalid attachments" in capsys.readouterr().out
    assert linear.writes == []


def test_setup_apply_deletes_only_that_host(capsys: pytest.CaptureFixture[str]):
    linear = FakeLinear("ACME")
    linear.attachments = [
        attachment("a1", "https://deckhand.invalid/record/one"),
        attachment("keep1", "https://deckhand.invalid.example.com/x"),
        attachment("keep2", "https://github.com/acme/widgets/commit/abc"),
        attachment("keep3", "https://notdeckhand.invalid/y"),
        attachment("a2", "https://deckhand.invalid/record/two"),
    ]
    make(linear).apply(ARGS)
    assert deletes(linear) == ["a1", "a2"]
    assert "delete 2 deckhand.invalid attachments" in capsys.readouterr().out
    assert [x["id"] for x in linear.attachments] == ["keep1", "keep2", "keep3"]


def test_setup_with_no_legacy_attachment_plans_no_change(capsys: pytest.CaptureFixture[str]):
    linear = FakeLinear("ACME")
    linear.attachments = [attachment("keep", "https://github.com/acme/widgets/commit/abc")]
    make(linear).context(ARGS)
    assert linear.listed == 1
    assert "deckhand.invalid" not in capsys.readouterr().out


def test_setup_sweeps_legacy_attachments_past_one_page():
    linear = FakeLinear("ACME")
    linear.attachments = [attachment(f"a{n}", f"https://deckhand.invalid/record/{n}") for n in range(600)]
    make(linear).apply(ARGS)
    assert len(deletes(linear)) == 600
    assert linear.attachments == []


def test_setup_sweeps_only_the_team_being_set_up(capsys: pytest.CaptureFixture[str]):
    linear = FakeLinear("ACME", "OTHER")
    linear.attachments = [
        attachment("mine", "https://deckhand.invalid/record/one"),
        attachment("theirs", "https://deckhand.invalid/record/two", team="OTHER"),
    ]
    make(linear).context(ARGS)
    assert "delete 1 deckhand.invalid attachments" in capsys.readouterr().out
    make(linear).apply(ARGS)
    assert deletes(linear) == ["mine"]
    assert [x["id"] for x in linear.attachments] == ["theirs"]


def test_rerun_after_a_failed_sweep_deletes_only_the_rest():
    linear = FakeLinear("ACME")
    setup = make(linear)
    setup.apply(ARGS)
    linear.attachments = [attachment(f"a{n}", f"https://deckhand.invalid/record/{n}") for n in range(3)]
    linear.fail_after = len(linear.writes) + 1
    with pytest.raises(LinearError):
        setup.apply(ARGS)
    assert deletes(linear) == ["a0"]
    linear.fail_after = None
    setup.apply(ARGS)
    assert deletes(linear) == ["a0", "a1", "a2"]
    assert linear.attachments == []


FACTS = {"checks": ["make test"], "sensitive_paths": [], "sandbox_domains": ["pypi.org"], "design": True}


def clone_at(tmp_path: Path, label: str) -> Path:
    path = tmp_path / label
    path.mkdir()
    return path


def written(shell: Shell) -> list[list[str]]:
    return [argv for argv in shell.argvs if argv[:2] in (["git", "push"], ["git", "commit"], ["git", "worktree"])]


def test_setup_refuses_a_clone_whose_origin_is_another_repository(tmp_path: Path):
    clone = clone_at(tmp_path, "widgets")
    linear = FakeLinear("ACME")
    shell = Shell({clone: "acme/gadgets"})
    with pytest.raises(Refusal, match=f"clone widgets at {clone} pushes to acme/gadgets, not acme/widgets"):
        make(linear, shell).apply([*ARGS, "--clone", f"widgets={clone}"])
    assert linear.writes == []
    assert written(shell) == []
    assert not Path(os.environ["DECKHAND_CONFIG_DIR"]).exists()


def test_setup_compares_the_origin_without_case(tmp_path: Path):
    clone = clone_at(tmp_path, "widgets")
    make(FakeLinear("ACME"), Shell({clone: "Acme/Widgets"})).apply([*ARGS, "--clone", f"widgets={clone}"])


def test_setup_context_names_each_clones_policy_state(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    merged, waiting, missing = (clone_at(tmp_path, name) for name in ("merged", "waiting", "missing"))
    shell = Shell({missing: "acme/other"}, on_origin={merged})
    clones = ["--clone", f"merged={merged}", "--clone", f"missing={missing}"]
    make(FakeLinear("ACME"), shell).context([*ARGS, "--repository", "missing=acme/missing", *clones])
    out = capsys.readouterr().out.splitlines()
    assert "policy merged: on origin" in out
    assert "policy missing: missing; pass --policy missing=FILE" in out
    assert f"clone missing at {missing} pushes to acme/other, not acme/missing" in out
    assert f"policy facts go in: {launch.input_folder()}" in out
    shell.pr = "https://example.test/pull/3"
    make(FakeLinear("ACME"), shell).context([*ARGS, "--clone", f"waiting={waiting}"])
    assert "policy waiting: pull request open https://example.test/pull/3" in capsys.readouterr().out.splitlines()


def test_setup_context_names_admin_merge_where_it_is_on_or_proposed(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    merged, missing = (clone_at(tmp_path, name) for name in ("merged", "missing"))
    facts = tmp_path / "facts.json"
    facts.write_text(json.dumps(FACTS | {"admin_merge": True}))
    shell = Shell({missing: "acme/missing"}, on_origin={merged})
    clones = ["--clone", f"merged={merged}", "--clone", f"missing={missing}"]
    args = [*ARGS, "--repository", "missing=acme/missing", *clones]
    make(FakeLinear("ACME"), shell).context([*args, "--policy", f"missing={facts}"])
    out = capsys.readouterr().out
    assert f"policy missing: missing; pass --policy missing=FILE; {policyfile.ADMIN}" in out.splitlines()
    assert "policy merged: on origin" in out.splitlines()
    shell.policy = "repository_label = 'merged'\nadmin_merge = true\n"
    make(FakeLinear("ACME"), shell).context(args)
    out = capsys.readouterr().out.splitlines()
    assert f"policy merged: on origin; {policyfile.ADMIN}" in out
    assert "policy missing: missing; pass --policy missing=FILE" in out
    facts.write_text("not json")
    make(FakeLinear("ACME"), shell).context([*args, "--policy", f"missing={facts}"])
    assert "policy missing: policy facts: not valid JSON" in capsys.readouterr().out.splitlines()


def test_setup_apply_proposes_each_policy_once_everything_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    clone = clone_at(tmp_path, "widgets")
    facts = tmp_path / "widgets.json"
    facts.write_text(json.dumps(FACTS))
    proposed: list[tuple] = []

    def propose(*args):
        assert Path(os.environ["DECKHAND_CONFIG_DIR"], "config.toml").exists()
        proposed.append(args)
        return "https://example.test/pull/3"

    monkeypatch.setattr(policyfile, "propose", propose)
    shell = Shell()
    make(FakeLinear("ACME"), shell).apply([*ARGS, "--clone", f"widgets={clone}", "--policy", f"widgets={facts}"])
    text = policyfile.render("widgets", policyfile.parse(json.dumps(FACTS)))
    assert proposed == [(clone, text, "acme/widgets", shell)]
    assert "policy widgets: pull request open https://example.test/pull/3" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("facts", "flags", "rule"),
    [
        ({**FACTS, "design": "yes"}, ["--clone"], "--policy widgets: policy facts: design must be true or false"),
        (FACTS, [], "--policy widgets names no clone"),
        (FACTS, ["--clone", "--no-repository"], "--policy widgets needs --repository widgets=owner/name"),
    ],
)
def test_setup_refuses_a_policy_it_cannot_propose_before_any_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, facts: dict, flags: list[str], rule: str
):
    clone = clone_at(tmp_path, "widgets")
    path = tmp_path / "widgets.json"
    path.write_text(json.dumps(facts))
    monkeypatch.setattr(policyfile, "propose", lambda *args: pytest.fail("proposed"))
    base = ["--team-key", "ACME"] if "--no-repository" in flags else ARGS
    args = [*base, *(["--clone", f"widgets={clone}"] if "--clone" in flags else []), "--policy", f"widgets={path}"]
    linear = FakeLinear("ACME")
    shell = Shell()
    with pytest.raises(Refusal, match=re.escape(rule)):
        make(linear, shell).apply(args)
    assert linear.writes == []
    assert written(shell) == []
    assert not Path(os.environ["DECKHAND_CONFIG_DIR"]).exists()


def test_setup_refuses_a_policy_clone_whose_origin_head_is_unset_before_any_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    clone = clone_at(tmp_path, "widgets")
    facts = tmp_path / "widgets.json"
    facts.write_text(json.dumps(FACTS))
    monkeypatch.setattr(policyfile, "propose", lambda *args: pytest.fail("proposed"))
    linear = FakeLinear("ACME")
    shell = Shell(unset={clone})
    with pytest.raises(Refusal, match="origin/HEAD is not set in clone widgets"):
        make(linear, shell).apply([*ARGS, "--clone", f"widgets={clone}", "--policy", f"widgets={facts}"])
    assert ["git", "fetch", "origin", "--prune"] in shell.argvs
    assert linear.writes == []
    assert written(shell) == []
    assert not Path(os.environ["DECKHAND_CONFIG_DIR"]).exists()


def test_setup_context_names_a_missing_gh_without_failing(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    clone = clone_at(tmp_path, "widgets")
    make(FakeLinear("ACME"), Shell(no_gh=True)).context([*ARGS, "--clone", f"widgets={clone}"])
    assert "policy widgets: gh failed with exit code -1: gh is on no trusted PATH directory" in capsys.readouterr().out


class FiveX(Shell):
    def __call__(self, argv, cwd=None, stdin=None):
        if argv[:2] == ["git", "for-each-ref"]:
            self.argvs.append(argv)
            return subprocess.CompletedProcess(argv, 0, "abc commit\trefs/deckhand/reviewed/1\n", "")
        if argv[:4] == ["git", "worktree", "list", "--porcelain"]:
            self.argvs.append(argv)
            out = f"worktree {cwd}\n\nworktree {cwd / '.claude' / 'worktrees' / 'acme-7'}\n"
            return subprocess.CompletedProcess(argv, 0, out, "")
        return super().__call__(argv, cwd, stdin)


def test_setup_context_names_5x_work(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    clone = clone_at(tmp_path, "widgets")
    make(FakeLinear("ACME"), FiveX(on_origin={clone})).context([*ARGS, "--clone", f"widgets={clone}"])
    out = capsys.readouterr().out.splitlines()
    assert named("widgets", "acme-7") in out
    make(FakeLinear("ACME"), Shell(on_origin={clone})).context([*ARGS, "--clone", f"widgets={clone}"])
    assert not [line for line in capsys.readouterr().out.splitlines() if "5.x" in line]


def test_setup_context_suggests_the_folder_a_toolchain_links_into(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    clone = clone_at(tmp_path, "widgets")
    make(FakeLinear("ACME"), Shell(on_origin={clone})).context([*ARGS, "--clone", f"widgets={clone}"])
    assert not [line for line in capsys.readouterr().out.splitlines() if "sandbox_read suggestion" in line]
    tools, target = Path.home() / ".local" / "bin", Path.home() / ".local" / "share" / "tool" / "1.0" / "bin" / "tool"
    tools.mkdir(parents=True)
    target.parent.mkdir(parents=True)
    target.write_text("#!/bin/sh\n")
    target.chmod(0o755)
    (tools / "tool").symlink_to(target)
    monkeypatch.setattr(process, "_untrusted_roots", lambda extra=(): [])
    monkeypatch.setenv("PATH", os.pathsep.join([str(tools), "/usr/bin"]))
    make(FakeLinear("ACME"), Shell(on_origin={clone})).context([*ARGS, "--clone", f"widgets={clone}"])
    out = capsys.readouterr().out.splitlines()
    assert [line for line in out if "sandbox_read suggestion" in line] == [
        f"sandbox_read suggestion: {target.resolve().parent}"
    ]
    make(FakeLinear("ACME"), Shell(on_origin={clone})).context([*ARGS, "--clone", f"widgets={clone}", "--json"])
    assert json.loads(capsys.readouterr().out)["sandbox_read_suggestions"] == [str(target.resolve().parent)]


def test_setup_context_names_a_policy_on_origin_that_does_not_parse(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    clone = clone_at(tmp_path, "widgets")
    shell = Shell(on_origin={clone})
    shell.policy = "repository_label = 'widgets'\nfront_end = true\n"
    make(FakeLinear("ACME"), shell).context([*ARGS, "--clone", f"widgets={clone}"])
    out = capsys.readouterr().out.splitlines()
    assert "policy widgets: unknown key front_end in .claude/deckhand.toml of clone widgets" in out


class Garbled(Shell):
    def __call__(self, argv, cwd=None, stdin=None):
        if argv[:3] == ["gh", "repo", "view"]:
            self.argvs.append(argv)
            return subprocess.CompletedProcess(argv, 0, "<html>", "")
        return super().__call__(argv, cwd, stdin)


def test_setup_context_names_a_malformed_gh_answer_without_failing(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    clone = clone_at(tmp_path, "widgets")
    make(FakeLinear("ACME"), Garbled()).context([*ARGS, "--clone", f"widgets={clone}"])
    line = "policy widgets: gh repo view failed with exit code 0: its answer holds no nameWithOwner"
    assert line in capsys.readouterr().out.splitlines()
