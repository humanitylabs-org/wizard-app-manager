"""The running-work check when the agent's folder belongs to the user inside its container (#2034): rootless Docker
and separate accounts. The folder is really closed (mode 0000) and a stand-in `docker` opens it only for `exec`."""
import json
import os
import sqlite3
import sys

import pytest

from wam import network, updates, work, work_engine

pytestmark = pytest.mark.skipif(os.geteuid() == 0, reason="root reads every folder")

DOCKER = """#!{python}
import json, os, subprocess, sys
box = {box!r}
state = json.load(open(box + "/docker.json"))
args = sys.argv[1:]
with open(box + "/calls", "a") as f:
    f.write(args[0] + "\\n")
if state.get("down"):
    sys.exit("Cannot connect to the Docker daemon")
if args[0] == "ps":
    assert "label=runtipi.appurn=hermes-agent:wizardapps" in args
    print("\\n".join(c["Id"] for c in state["containers"]))
elif args[:2] == ["inspect", "--type"]:
    sys.exit(0 if state["runtipi"] else 1)
elif args[0] == "inspect":
    print(json.dumps(state["containers"]))
elif args[0] == "exec":
    if state.get("answer") is not None:
        sys.stdin.read()
        print(state["answer"])
        sys.exit(0)
    assert args[1:4] == ["-i", "engine", "/opt/hermes/.venv/bin/python"]
    folder = {folder!r}
    os.chmod(folder, 0o700)
    try:
        sys.exit(subprocess.run([sys.executable] + [folder if a == "/opt/data" else a for a in args[4:]]).returncode)
    finally:
        os.chmod(folder, 0)
"""


def engine(status="running"):
    return {"Id": "engine", "State": {"Status": status}, "Mounts": [{"Destination": "/opt/data"}]}


class Box:
    def __init__(self, tmp_path):
        self.tmp, self.home = tmp_path, tmp_path / "wizard-os"
        self.app = tmp_path / "runtipi/app-data/wizardapps/hermes-agent"
        self.agent = self.app / "data"
        self.home.mkdir()
        self.agent.mkdir(parents=True)
        with sqlite3.connect(self.agent / "state.db") as db:
            db.executescript("""
                CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT);
                CREATE TABLE session_turn_leases (conversation_id TEXT, holder TEXT, acquired_at REAL, expires_at REAL);
                CREATE TABLE async_delegations (delegation_id TEXT, state TEXT, dispatched_at REAL);""")
        os.utime(self.agent / "state.db", (500, 500))
        self.close()
        self.docker()

    def close(self):
        self.agent.chmod(0)

    def docker(self, containers=None, runtipi=True, **more):
        work_engine._cache.clear()
        work._cache.clear()
        (self.tmp / "docker.json").write_text(json.dumps(
            {"containers": [{"Id": "front", "State": {"Status": "running"}, "Mounts": []}, engine()]
             if containers is None else containers, "runtipi": runtipi, **more}))

    def working(self):
        self.agent.chmod(0o700)
        with sqlite3.connect(self.agent / "state.db") as db:
            db.execute("INSERT INTO sessions VALUES ('c1', 'Build landing page')")
            db.execute("INSERT INTO session_turn_leases VALUES ('c1', 'gw', 900, 2000)")
        self.close()
        work_engine._cache.clear()

    def kinds(self):
        work._cache.clear()
        return [(i["kind"], i["name"]) for i in work.inventory(self.home, now=1000)]


@pytest.fixture
def box(tmp_path, monkeypatch):
    b = Box(tmp_path)
    exe = tmp_path / "bin/docker"
    exe.parent.mkdir()
    exe.write_text(DOCKER.format(python=sys.executable, box=str(tmp_path), folder=str(b.agent)))
    exe.chmod(0o755)
    monkeypatch.setenv("WIZARD_OS_HOME", str(b.home))
    monkeypatch.setenv("RUNTIPI_ROOT", str(tmp_path / "runtipi"))
    monkeypatch.delenv("HERMES_HOME", raising=False)
    monkeypatch.setattr(work.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(updates, "service_origin", lambda home=None: None)
    monkeypatch.setattr(updates, "install_state", lambda home=None: None)
    monkeypatch.setattr(network, "docker_cmd", lambda: [str(exe)])
    yield b
    for folder in (b.agent, tmp_path / "account"):
        if folder.exists():
            folder.chmod(0o700)


UNKNOWN = [("unknown", "Couldn't read the agent's running work")]


def test_an_idle_agent_in_a_closed_folder_is_idle(box):
    with pytest.raises(PermissionError):
        os.stat(box.agent / "state.db")
    assert box.kinds() == []
    assert work.hermes_home(box.home) == box.agent
    assert box.agent.stat().st_mode & 0o777 == 0        # its permissions are left alone


def test_a_busy_agent_in_a_closed_folder_is_named(box):
    box.working()
    assert box.kinds() == [("agent", "Replying in “Build landing page”")]


def test_a_stopped_agent_is_idle_only_when_this_docker_runs_the_box(box):
    box.working()
    box.docker([engine("exited")])
    assert box.kinds() == []
    box.docker([])
    assert box.kinds() == []
    box.docker([], runtipi=False)
    assert box.kinds() == UNKNOWN


@pytest.mark.parametrize("docker", [
    {"down": True}, {"containers": [engine("paused")]}, {"containers": [engine("restarting")]},
    {"containers": [{"Id": "front", "State": {"Status": "running"}, "Mounts": []}]},
    {"answer": ""}, {"answer": "{}"}, {"answer": '{"items": [1], "wrote": null, "gateway": null}'}])
def test_no_answer_is_never_idle(box, docker):
    box.docker(**docker)
    assert box.kinds() == UNKNOWN


def test_a_folder_inside_another_accounts_home_is_not_skipped(box):
    """Separate accounts (#1827): the app's data folder links into the agent account's own closed home."""
    account = box.tmp / "account"
    box.agent.chmod(0o700)
    account.mkdir()
    box.agent.rename(account / ".hermes")
    box.agent.symlink_to(account / ".hermes")
    account.chmod(0)
    box.docker(down=True)
    assert box.kinds() == UNKNOWN
    account.chmod(0o700)


def test_a_host_hermes_of_another_account_stays_unknown(box, monkeypatch):
    other = box.tmp / "other"
    other.mkdir()
    (other / "state.db").touch()
    other.chmod(0)
    monkeypatch.setenv("HERMES_HOME", str(other))
    assert box.kinds() == UNKNOWN
    other.chmod(0o700)


def test_a_database_of_another_user_is_read_in_the_container_even_when_world_readable(box, monkeypatch):
    """SQLite can't read a live database it may not write next to ("attempt to write a readonly database")."""
    box.agent.chmod(0o755)
    monkeypatch.setattr(work.os, "getuid", lambda: os.geteuid() + 1)
    assert box.kinds() == []
    assert "exec" in (box.tmp / "calls").read_text().split()


def test_one_answer_serves_every_question_of_a_status_read(box):
    assert work.last_write(box.home) == 500
    assert work.gateway_state(box.home) is None
    assert box.kinds() == []
    assert (box.tmp / "calls").read_text().split().count("exec") == 1


def test_only_looking_is_not_a_write(box):
    box.agent.chmod(0o700)
    (box.agent / "state.db-wal").touch()
    assert work.last_write(box.home) == 500


def test_stuck_after_hours_without_an_answer(box):
    unknown = [work._unknown("the agent's running work", "Docker didn't answer")]
    minutes = lambda m: 1_000_000 + m * 60
    assert updates._check_stuck(box.home, unknown, minutes(0)) is None
    assert updates._check_stuck(box.home, unknown, minutes(1)) is None
    assert updates._check_stuck(box.home, unknown, minutes(30)) is None
    assert updates._check_stuck(box.home, unknown, minutes(121)) == {
        "since": 1_000_000, "what": "Couldn't read the agent's running work", "why": "Docker didn't answer"}
    assert updates._check_stuck(box.home, [work._item("agent", "A chat reply", "turn", "hermes")], minutes(125)) is None
    assert updates._check_stuck(box.home, unknown, minutes(126)) is None      # one answer starts the count again


def test_two_failures_far_apart_are_not_stuck(box):
    unknown = [work._unknown("the agent's running work", "x")]
    assert updates._check_stuck(box.home, unknown, 1_000_000) is None
    assert updates._check_stuck(box.home, unknown, 1_080_000) is None


def test_a_stopped_agents_leftover_folder_does_not_hide_the_hosts_own_hermes(box):
    box.docker([])
    own = box.tmp / ".hermes"
    own.mkdir()
    (own / "gateway_state.json").write_text(json.dumps({"active_work": 1}))
    assert box.kinds() == [("agent", "Hermes is working")]
