"""The installer and doctor steps in the agent's folder when it belongs to the user inside its container (#2058):
rootless Docker and separate accounts. The folder is really closed (mode 0000) and a stand-in `docker` opens it only
for a command that runs in the agent's container."""
import json
import os
import sys
from types import SimpleNamespace

import pytest
import yaml

from wam import (agent_builds as ab, agent_files, agent_link, agent_runtime, builder, builder_bundle as bb, cli,
                 network, store_selection as ss, work_engine)

pytestmark = pytest.mark.skipif(os.geteuid() == 0, reason="root reads every folder")

RUNTIME = bb.RUNTIME + "/current/system-skills"
PYTHON = "/opt/hermes/.venv/bin/python"
DOCKER = """#!{python}
import json, os, subprocess, sys
box, folder = {box!r}, {folder!r}
state = json.load(open(box + "/docker.json"))
args = sys.argv[1:]
with open(box + "/calls", "a") as f:
    f.write(args[0] + "\\n")
if state.get("down"):
    sys.exit("Cannot connect to the Docker daemon")
if args[0] == "ps":
    if "label=com.docker.compose.project=hermes-agent_wizardapps" not in args:
        print("\\n".join(c["Id"] for c in state["containers"]))
elif args[:2] == ["inspect", "--type"]:
    sys.exit(0)
elif args[0] == "inspect":
    print(json.dumps(state["containers"]))
elif args[0] == "info":
    print("[]")
elif args[0] == "exec" and args[1] == "service":
    sys.exit(0 if state["skills"] else 1)
elif args[0] in ("exec", "run"):
    if args[0] == "exec":
        if args[1] == "-u":                 # the doctor's probe of the agent's terminal
            sys.exit(0)
        assert args[1:4] == ["-i", "engine", {PYTHON!r}]
        if state.get("stopping"):
            sys.exit("container engine is not running")
        rest = args[4:]
    else:
        assert folder + ":/opt/data" in args and args[args.index("--entrypoint") + 1] == {PYTHON!r}
        rest = args[args.index("hermes:image") + 1:]
    os.chmod(folder, 0o700)
    try:
        sys.exit(subprocess.run([sys.executable] + [folder if a == "/opt/data" else a for a in rest]).returncode)
    finally:
        os.chmod(folder, 0)
"""


def engine(status="running"):
    return {"Id": "engine", "State": {"Status": status}, "Mounts": [{"Destination": "/opt/data"}]}


class Box:
    def __init__(self, tmp_path):
        self.tmp, self.home, self.runtipi_root = tmp_path, tmp_path / "wizard-os", tmp_path / "runtipi"
        self.agent = self.runtipi_root / "app-data/wizardapps/hermes-agent/data"
        self.override = self.runtipi_root / "user-config/wizardapps/hermes-agent/docker-compose.yml"
        (self.agent / "skills/owned").mkdir(parents=True)
        (self.agent / "skills/owned/SKILL.md").write_text("---\nname: owned\n---\n")
        (self.agent / "config.yaml").write_text("model: kept\nterminal:\n  backend: local\n  password: private\n")
        (self.agent / "config.yaml").chmod(0o640)
        recipe = self.runtipi_root / "apps/wizardapps/hermes-agent/docker-compose.yml"
        recipe.parent.mkdir(parents=True)
        recipe.write_text("services:\n  hermes-agent-engine:\n    image: hermes:image\n"
                          "    volumes: ['${APP_DATA_DIR}/data:/opt/data']\n")
        self.agent.chmod(0)
        self.docker()

    def docker(self, containers=None, **more):
        (self.tmp / "calls").write_text("")
        (self.tmp / "docker.json").write_text(json.dumps(
            {"containers": [engine()] if containers is None else containers, "skills": True, **more}))

    def calls(self):
        return (self.tmp / "calls").read_text().split()

    def inside(self, look):
        """What the agent's own user sees in the folder."""
        self.agent.chmod(0o700)
        try:
            return look(self.agent)
        finally:
            self.agent.chmod(0)

    def config(self):
        return self.inside(lambda f: yaml.safe_load((f / "config.yaml").read_text()))

    def doctor(self):
        return bb.health(self.home, self.agent, RUNTIME) + bb.runtime_health(self)


@pytest.fixture
def box(tmp_path, monkeypatch):
    b = Box(tmp_path)
    exe = tmp_path / "bin/docker"
    exe.parent.mkdir()
    exe.write_text(DOCKER.replace("{python}", sys.executable).replace("{box!r}", repr(str(tmp_path)))
                   .replace("{folder!r}", repr(str(b.agent))).replace("{PYTHON!r}", repr(PYTHON)))
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{exe.parent}:{os.environ['PATH']}")
    monkeypatch.setenv("WIZARD_OS_HOME", str(b.home))
    monkeypatch.delenv("WIZARD_BUILDER_ROOT", raising=False)
    monkeypatch.setattr(network, "docker_cmd", lambda: [str(exe)])
    yield b
    b.agent.chmod(0o700)


def test_the_builder_skill_is_set_up_in_a_closed_folder_and_the_doctor_passes(box):
    with pytest.raises(PermissionError):
        (box.agent / "config.yaml").read_text()
    assert bb.fresh(box)["restart_required"]
    assert box.config() == {"model": "kept", "terminal": {"backend": "local", "password": "private"},
                            "skills": {"external_dirs": [RUNTIME]}}
    assert box.agent.stat().st_mode & 0o777 == 0                     # its permissions are left alone
    assert box.inside(lambda f: (f / "config.yaml").stat().st_mode & 0o777) == 0o640
    rows = box.doctor()
    assert len(rows) == 3 and all(ok for _, ok, _ in rows), rows
    (box.home / "builder/restart-required").unlink()                 # what the restart does
    before = box.override.read_bytes()
    assert not bb.fresh(box)["restart_required"]                     # the next update changes nothing
    assert box.override.read_bytes() == before


@pytest.mark.parametrize("state", [{"containers": []}, {"containers": [engine("exited")]},
                                   {"containers": [engine("restarting")]}, {"stopping": True}])
def test_a_stopped_agent_gets_a_one_off_container(box, state):
    box.docker(**state)
    assert bb.fresh(box)["restart_required"]
    assert box.config()["skills"] == {"external_dirs": [RUNTIME]}
    assert "run" in box.calls()


def test_an_owners_own_skill_of_that_name_is_still_kept(box):
    def own(folder):
        (folder / "skills/wizard-builder").mkdir()
        (folder / "skills/wizard-builder/SKILL.md").write_text("mine")
    box.inside(own)
    with pytest.raises(ValueError, match="name collision"):
        bb.fresh(box)
    assert "skills" not in box.config() and not box.override.exists()
    row = bb.health(box.home, box.agent, RUNTIME)[1]
    assert row[1] is False and "name collision" in row[2]


def test_without_docker_the_step_says_what_is_closed_and_why(box):
    box.docker(down=True)
    with pytest.raises(PermissionError, match="Permission denied.*Cannot connect to the Docker daemon"):
        bb.fresh(box)
    row = bb.health(box.home, box.agent, RUNTIME)[1]
    assert row[1] is False and "Cannot connect to the Docker daemon" in row[2]


def test_only_where_the_terminal_runs_leaves_the_folder(box):
    assert agent_files.do(box.agent, "terminal") == {"backend": "local"}


def test_an_own_folder_needs_no_container(box):
    box.agent.chmod(0o700)
    bb.fresh(box)
    assert box.calls() == []


def test_the_agents_picture_folders_are_made_in_a_closed_folder(box, monkeypatch):
    monkeypatch.setattr(agent_runtime, "rootless_pid", lambda: None)
    outs = agent_runtime._agent_outputs(box.agent)
    assert (f"{box.agent}/cache/images", "/opt/data/cache/images") in outs
    assert box.inside(lambda f: (f / "cache/images").is_dir())
    box.docker(down=True)
    assert agent_runtime._agent_outputs(box.agent) == []


def test_the_bundles_own_skill_is_no_collision_inside_the_container(tmp_path):
    release = tmp_path / "builder/releases/abc/system-skills/wizard-builder"
    release.mkdir(parents=True)
    (release / "SKILL.md").write_text("---\nname: wizard-builder\n---\n")
    (tmp_path / "builder/current").symlink_to("releases/abc")
    runtime, home = str(tmp_path / "builder/current/system-skills"), tmp_path / "data"
    home.mkdir()
    (home / "config.yaml").write_text(yaml.safe_dump({"skills": {"external_dirs": [runtime]}}))
    assert bb.discovery(home, tmp_path / "elsewhere", runtime) == (True, runtime)


@pytest.mark.parametrize("there", [True, False])
def test_the_gateways_skills_are_mounted_from_a_closed_agent_service_folder(box, there):
    wizard_os = box.runtipi_root / "app-data/wizardapps/wizard-agent-service/data/wizard-os"
    (wizard_os / "skills").mkdir(parents=True)
    wizard_os.chmod(0)
    box.docker(skills=there)
    c, docker = SimpleNamespace(runtipi_root=box.runtipi_root), network.docker_cmd()
    try:
        if there:
            assert agent_link.add_skills_mount(c, has_skills=lambda: agent_link._has_skills(docker, "service"))
            assert agent_link.SKILLS_TARGET in box.override.read_text()
        else:
            with pytest.raises(ValueError, match="is missing"):
                agent_link.add_skills_mount(c, has_skills=lambda: agent_link._has_skills(docker, "service"))
            assert not box.override.exists()
    finally:
        wizard_os.chmod(0o700)


def test_the_running_work_check_still_calls_a_restarting_agent_unknown(box):
    box.docker([engine("restarting")])
    with pytest.raises(work_engine.Unreadable, match="restarting"):
        work_engine._read(box.agent, 0)


# --- #2071: the apps the agent built --------------------------------------------------------------------------------

DEV = "home/.wizard-os/dev"


@pytest.fixture
def built(box, monkeypatch):
    """The agent built galaxy-calc in its closed folder; only the Runtipi lifecycle is stubbed."""
    def new(folder):
        src = builder.new_app("galaxy-calc", folder / DEV, "plus/minus calculator", name="Galaxy Calc")
        box.sha = builder.source_hash(src)
    box.inside(new)
    box.home.mkdir(exist_ok=True)
    box.index, box.runtipi, box.installs = "https://index.test", lambda: None, []
    monkeypatch.setattr(ab, "_told", {}, raising=False)
    monkeypatch.setattr(ab, "_pullable", lambda compose: [])
    monkeypatch.setattr(cli, "installed_ids", lambda rt: set())
    monkeypatch.setattr(cli, "install", lambda c, app, **kw: box.installs.append(app) or {"status": "running"})
    return box


def _selection(box):
    return ss.resolve(box, "galaxy-calc", {"source": "build", "build": "galaxy-calc", "sha256": box.sha,
                                           "operation": "install"})


@pytest.mark.parametrize("containers", [None, []])   # running; stopped: a one-off container
def test_a_build_in_a_closed_folder_is_found_checked_and_installed(built, containers):
    built.docker(containers)
    got = ab.describe(built, "galaxy-calc")
    assert (got["agent"], got["name"], got["sha256"], got["check"]) == ("hermes-agent", "Galaxy Calc", built.sha, "ok")
    ab.precheck(built, _selection(built))
    ss.execute(built, "galaxy-calc", _selection(built))
    assert built.installs == ["galaxy-calc"]
    recipe = built.runtipi_root / "repos/wizardapps/apps/galaxy-calc"
    assert json.loads((recipe / ".wizard-source").read_text())["sha256"] == built.sha
    assert built.agent.stat().st_mode & 0o777 == 0                   # its permissions are left alone


def test_a_build_in_a_closed_folder_is_refused_for_the_same_reasons_as_in_an_open_one(built):
    with pytest.raises(ab.BuildError, match="No agent on this Wizard has built"):
        ab.describe(built, "other-app")
    built.inside(lambda f: (f / DEV / "linked-app").symlink_to(f / DEV / "galaxy-calc"))
    with pytest.raises(ab.BuildError, match="not a plain folder"):
        ab.describe(built, "linked-app")
    built.inside(lambda f: (f / DEV / "galaxy-calc/web/later.css").write_text("a{}"))
    with pytest.raises(ab.BuildError) as e:
        ab.precheck(built, _selection(built))
    assert (e.value.code, str(e.value)) == (409, ab.CHANGED)
    built.inside(lambda f: (f / DEV / "galaxy-calc/.env").write_text("KEY=1"))
    with pytest.raises(ab.BuildError, match="Not installed: Potential secret file excluded: .env"):
        ab.precheck(built, _selection(built))


def test_a_closed_folder_no_container_opens_is_not_called_no_build(built):
    built.docker(down=True)
    with pytest.raises(ab.BuildError) as e:
        ab.describe(built, "galaxy-calc")
    assert (e.value.code, str(e.value)) == (503, ab.CLOSED)


def test_a_file_from_the_agents_container_never_lands_outside_the_copy(built, tmp_path, monkeypatch):
    folder = ab.find(built, "galaxy-calc")[1]
    for name in ("../out", str(tmp_path / "out")):
        monkeypatch.setattr(agent_files, "do", lambda home, action, **kw: {name: "eA=="})
        with pytest.raises(ab.BuildError, match="bad file name"):
            ab.snapshot(folder, tmp_path / f"copy{len(name)}")
    assert not list(tmp_path.rglob("out"))


def test_the_link_marker_is_written_in_a_closed_folder_while_the_agent_runs(built, monkeypatch):
    monkeypatch.setattr(ab, "shell_origin", lambda c: "https://box.example.ts.net")
    built.docker([])
    assert ab.sync_markers(built) == [] and "run" not in built.calls()     # never starts a container for it
    built.docker()
    assert ab.sync_markers(built) == [str(built.agent / DEV)]
    assert built.inside(lambda f: builder.build_link(f / DEV / "galaxy-calc", f / "home/.wizard-os", env={}))[
        "link"].startswith("https://box.example.ts.net/wizard-os-home/?view=install&build=galaxy-calc")
    built.docker()
    assert ab.sync_markers(built) == [] and not built.calls()              # the next minute asks nothing
    monkeypatch.setattr(ab, "shell_origin", lambda c: "https://new.example.ts.net")
    assert ab.sync_markers(built) == [str(built.agent / DEV)]
