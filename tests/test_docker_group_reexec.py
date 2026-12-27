"""wam picks up the docker group when its systemd user manager predates the group grant (prepared VPS rehearsal,
29 Oct 2026: Store installs failed with 'sudo: a password is required' until the user manager was restarted)."""
import os
import shutil
import socket
import subprocess
import sys

from wam import docker_group as dg

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_member_without_the_gid_needs_it():
    assert dg.needs_docker_group(groups=[1000], user="wizard", members=["wizard"], docker_gid=988)


def test_process_with_the_gid_or_non_member_does_not():
    assert not dg.needs_docker_group(groups=[1000, 988], user="wizard", members=["wizard"], docker_gid=988)
    assert not dg.needs_docker_group(groups=[1000], user="wizard", members=["dana"], docker_gid=988)


def test_reexecs_once_under_sg(monkeypatch):
    calls = []
    monkeypatch.setattr(dg, "needs_docker_group", lambda: True)
    monkeypatch.setattr(dg.shutil, "which", lambda name: "/usr/bin/sg" if name == "sg" else None)
    monkeypatch.setattr(dg.os, "getuid", lambda: 1000)
    env = {}
    assert dg.reexec_with_docker_group(["serve"], env=env, execvp=lambda f, a: calls.append((f, a)))
    assert env[dg.GUARD] == "1"
    (f, a), = calls
    assert f == "/usr/bin/sg" and a[:3] == ["/usr/bin/sg", "docker", "-c"]
    assert a[3].startswith("exec ") and a[3].endswith(" -m wam serve") and sys.executable in a[3]
    # The guard stops a second re-exec (sg failed to add the group, or it is already the child).
    assert not dg.reexec_with_docker_group(["serve"], env=env, execvp=lambda f, a: calls.append((f, a)))
    assert len(calls) == 1


def test_no_sg_or_root_leaves_wam_alone(monkeypatch):
    monkeypatch.setattr(dg, "needs_docker_group", lambda: True)
    monkeypatch.setattr(dg.shutil, "which", lambda name: None)
    monkeypatch.setattr(dg.os, "getuid", lambda: 1000)
    assert not dg.reexec_with_docker_group(["serve"], env={}, execvp=lambda f, a: (_ for _ in ()).throw(AssertionError))
    monkeypatch.setattr(dg.os, "getuid", lambda: 0)
    assert not dg.reexec_with_docker_group(["serve"], env={}, execvp=lambda f, a: (_ for _ in ()).throw(AssertionError))


def test_cli_entry_point_runs_the_bootstrap(monkeypatch):
    import wam.cli as cli
    seen = []
    monkeypatch.setattr(dg, "reexec_with_docker_group", lambda *a, **k: seen.append(1) or False)
    monkeypatch.setattr(cli.sys, "argv", ["wam", "--help"])
    try:
        cli.main()
    except SystemExit:
        pass
    assert seen == [1]
    seen.clear()
    try:
        cli.main(["--help"])
    except SystemExit:
        pass
    assert seen == [], "programmatic calls never re-exec"


def _owner(tmp_path, docker=True):
    """An owner whose docker CLI is only in ~/bin, with the rootless daemon's socket in their runtime folder."""
    own, system = tmp_path / "home/bin", tmp_path / "system"
    own.mkdir(parents=True), system.mkdir()
    if docker:
        (own / "docker").write_text("#!/bin/sh\necho \"$DOCKER_HOST\"\n")
        (own / "docker").chmod(0o755)
    return own, system


def test_a_unit_without_docker_on_its_path_uses_the_owners_rootless_docker(tmp_path, monkeypatch):
    """#1866: `wam serve` found no docker, so new agents and apps never got their networks."""
    own, system = _owner(tmp_path)
    monkeypatch.chdir(tmp_path)   # a Unix socket path must stay under 108 bytes
    s = socket.socket(socket.AF_UNIX)
    s.bind("docker.sock")
    env = {"PATH": str(system), "XDG_RUNTIME_DIR": str(tmp_path)}
    assert dg.use_owner_docker(env, own.parent)
    assert env["PATH"] == f"{system}:{own}"   # last: ~/bin hides no system command
    out = subprocess.run([shutil.which("docker", path=env["PATH"])], env={**env, "PATH": os.environ["PATH"]},
                         capture_output=True, text=True).stdout.strip()
    assert out == f"unix://{tmp_path}/docker.sock"
    assert not dg.use_owner_docker(env, own.parent)   # found from now on
    s.close()


def test_the_owners_own_docker_choice_and_boxes_with_a_system_docker_stay_as_they_are(tmp_path):
    own, system = _owner(tmp_path)
    env = {"PATH": str(system), "XDG_RUNTIME_DIR": str(tmp_path), "DOCKER_HOST": "unix:///elsewhere"}
    assert dg.use_owner_docker(env, own.parent) and env["DOCKER_HOST"] == "unix:///elsewhere"
    (system / "docker").write_text("#!/bin/sh\n")
    (system / "docker").chmod(0o755)
    env = {"PATH": str(system)}
    assert not dg.use_owner_docker(env, own.parent) and env == {"PATH": str(system)}


def test_no_docker_anywhere_changes_nothing(tmp_path):
    own, system = _owner(tmp_path, docker=False)
    env = {"PATH": str(system)}
    assert not dg.use_owner_docker(env, own.parent) and env == {"PATH": str(system)}


def test_every_wam_command_line_looks_for_the_owners_docker(tmp_path):
    own, system = _owner(tmp_path)
    code = ("import os, sys; sys.argv = ['wam', '--help']\nfrom wam.cli import main\n"
            "try: main()\nexcept SystemExit: pass\nprint(os.environ['PATH'])")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=ROOT,
                         env={"PATH": str(system), "HOME": str(own.parent), "PYTHONDONTWRITEBYTECODE": "1"})
    assert out.stdout.splitlines()[-1] == f"{system}:{own}", out.stderr
