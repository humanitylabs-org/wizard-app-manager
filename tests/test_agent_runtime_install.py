"""`wam agent-runtime` (wizard-agent-service#582): every fresh box gets the agent runtime helper, on a Unix socket that
only the Agent Service's container mounts, and the Agent Service's override names it.

A synthetic Agent Service repo (a stand-in helper that speaks the same /healthz over --socket) and a systemctl
stand-in that runs the unit's ExecStart. `WAM_AGENT_RUNTIME_SOURCE=<wizard-agent-service checkout>` runs the same
flow against a real checkout (its ops/agent-runtime) instead of the stand-in.
"""
import json
import os
import shlex
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from wam import agent_runtime as ar, browser_boundary as bb
from wam.network import load_yaml

STORE = "wizardapps"
AS = "wizard-agent-service"

STAND_IN = r'''
import argparse, http.server, os, socketserver
ap = argparse.ArgumentParser()
for a in ("--driver", "--wam", "--agents-dir", "--token-file", "--socket", "--home-mount", "--tinfoil-key-volume", "--tinfoil-key-file"):
    ap.add_argument(a)
args = ap.parse_args()
token = open(args.token_file).read().strip()
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        ok = self.headers.get("Authorization") == f"Bearer {token}"
        self.send_response(200 if ok else 401); self.end_headers(); self.wfile.write(b"{}")
    def log_message(self, *a): pass
class S(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    def get_request(self):
        r, _ = super().get_request(); return r, ("unix", 0)
try: os.unlink(args.socket)
except FileNotFoundError: pass
s = S(args.socket, H); os.chmod(args.socket, 0o666); s.serve_forever()
'''


def _git(*a, cwd):
    subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t"})


@pytest.fixture
def source(tmp_path, monkeypatch):
    real = os.environ.get("WAM_AGENT_RUNTIME_SOURCE")
    if real:
        monkeypatch.setenv("WAM_AGENT_RUNTIME_REPO_URL", f"file://{real}")
        return subprocess.run(["git", "-C", real, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    repo = tmp_path / "as-repo"
    (repo / "ops/agent-runtime").mkdir(parents=True)
    (repo / "ops/agent-runtime/agent_runtime.py").write_text('# ap.add_argument("--socket") ap.add_argument("--tinfoil-key-volume")\n'
                                                            "# the Tinfoil app's own connection.json\n" + STAND_IN)
    (repo / "server.mjs").write_text("// not checked out\n")
    _git("init", "-q", "-b", "main", cwd=repo)
    _git("add", "-A", cwd=repo)
    _git("commit", "-qm", "x", cwd=repo)
    monkeypatch.setenv("WAM_AGENT_RUNTIME_REPO_URL", f"file://{repo}")
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()


class Systemctl:
    """Runs the unit's ExecStart on start/restart, like systemd would."""

    def __init__(self, units: Path):
        self.units, self.proc, self.calls = units, None, []
        self.runtime_dir = ""   # what systemd puts in place of %t

    def __call__(self, *a):
        self.calls.append(a)
        if a[0] in ("restart", "start") and (a[0] == "restart" or self.proc is None):
            self.stop()
            text = (self.units / ar.UNIT).read_text().replace("%t", self.runtime_dir).replace("$$", "$")
            line = next(l for l in text.splitlines() if l.startswith("ExecStart="))
            env = dict(os.environ)
            for l in text.splitlines():
                if l.startswith("Environment="):
                    k, v = l[len("Environment="):].split("=", 1)
                    env[k] = v
            self.proc = subprocess.Popen(shlex.split(line[len("ExecStart="):]), env=env,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return subprocess.CompletedProcess(a, 0, "", "")

    def stop(self):
        if self.proc:
            self.proc.terminate()
            self.proc.wait(10)
            self.proc = None


@pytest.fixture
def box(monkeypatch):
    import shutil
    import tempfile
    short = Path(tempfile.mkdtemp(prefix="ar"))   # a Unix socket path must stay under 108 bytes
    home = short / "h"
    wiz = home / ".wizard-os"
    rt = home / "runtipi"
    (rt / "app-data" / STORE / AS / "data/wizard-os/agents").mkdir(parents=True)
    monkeypatch.delenv("WIZARD_AGENT_RUNTIME", raising=False)
    monkeypatch.delenv("WIZARD_RELEASE_PINS", raising=False)
    sc = Systemctl(ar.paths(home, wiz)["units"])
    yield {"home": home, "wiz": wiz, "rt": rt, "sc": sc}
    sc.stop()
    shutil.rmtree(short, ignore_errors=True)


def _install(b, **kw):
    kw.setdefault("reads_unix", lambda store, app: True)
    kw.setdefault("rootless", False)
    return ar.install(b["wiz"], b["rt"], [AS], STORE, home=b["home"], systemctl=b["sc"], **kw)


def test_fresh_box_gets_the_helper_on_a_socket_and_the_agent_service_is_wired(box, source):
    res = _install(box)
    assert res["state"] == "ready", res
    assert res["commit"] == source and res["override_changed"] is True
    p = ar.paths(box["home"], box["wiz"])
    # The helper answers on its socket with the token, and on no TCP port.
    assert ar.healthy(p)
    assert stat.S_IMODE(p["sock_dir"].stat().st_mode) == 0o711
    assert stat.S_IMODE(p["token"].parent.stat().st_mode) == 0o700
    assert len(p["token"].read_text().strip()) == 64
    unit = (p["units"] / ar.UNIT).read_text()
    assert ar.MARKER in unit and "--driver runtipi" in unit and f"--socket {p['socket']}" in unit
    assert f"--agents-dir {box['rt']}/app-data/{STORE}/{AS}/data/wizard-os/agents" in unit
    assert "--port" not in unit
    # The helper reads the key the owner saves in the Tinfoil app from that app's volume (issue 582).
    assert f"--tinfoil-key-volume {ar.TINFOIL_VOLUME}" in unit and ar.TINFOIL_VOLUME == "wizard-tinfoil-private-data"
    # ... and, where Runtipi made that volume app-data storage (every fresh box), from the file itself.
    assert (f"--tinfoil-key-file {box['rt']}/app-data/{STORE}/wizard-tinfoil/volumes/tinfoil-private-data/private/"
            "connection.json") in unit
    # Only ops/agent-runtime is staged (as it is: the restricted runtime checks its own file list).
    assert (p["current"] / "agent_runtime.py").is_file() and not (p["current"] / "server.mjs").exists()
    assert os.readlink(p["current"]).endswith(source)
    # The Agent Service's override names the socket and token, mounted read-only.
    doc = load_yaml(bb.override_path(box["rt"], STORE, AS).read_text())
    svc = doc["services"][AS]
    assert svc["environment"] == {"WIZARD_AGENT_RUNTIME_URL": "unix:/run/wizard-agent-runtime/runtime.sock",
                                  "WIZARD_AGENT_RUNTIME_TOKEN_FILE": "/run/wizard-agent-runtime-token",
                                  "WIZARD_AGENT_UPSTREAM": "network"}
    assert f"{p['sock_dir']}:/run/wizard-agent-runtime:ro" in svc["volumes"]
    assert f"{p['token']}:/run/wizard-agent-runtime-token:ro" in svc["volumes"]
    assert json.loads(p["status"].read_text())["state"] == "ready"


def test_a_rerun_changes_nothing_and_keeps_the_token(box, source):
    _install(box)
    p = ar.paths(box["home"], box["wiz"])
    token = p["token"].read_text()
    res = _install(box)
    assert res["state"] == "ready" and res["override_changed"] is False
    assert p["token"].read_text() == token
    assert ("restart", ar.UNIT) not in box["sc"].calls[len(box["sc"].calls) - 3:]


def test_a_remade_token_restarts_the_helper_and_recreates_the_agent_service(box, source):
    _install(box)
    p = ar.paths(box["home"], box["wiz"])
    p["token"].write_text("broken\n")   # a damaged token: the rerun makes a new file (a new inode)
    n = len(box["sc"].calls)
    res = _install(box)
    assert res["state"] == "ready" and res["token_replaced"] is True
    # the running helper keeps its old token in memory, so it is restarted ...
    assert ("restart", ar.UNIT) in box["sc"].calls[n:]
    assert ar.healthy(p)
    # ... and the Agent Service's bind mount still holds the old file, so the caller recreates it
    assert res["override_changed"] is True
    assert _install(box)["token_replaced"] is False


def test_the_command_recreates_the_agent_service_when_the_token_was_remade(monkeypatch):
    from types import SimpleNamespace
    from wam import cli
    calls = []
    monkeypatch.setattr(cli, "_alongside_apps", lambda c, rt: {AS: "service"})
    monkeypatch.setattr(cli.alongside, "load", lambda h: None)
    monkeypatch.setattr(ar, "install", lambda *a, **k: {"state": "ready", "app": AS, "override_changed": False,
                                                       "token_replaced": True})
    monkeypatch.setattr(cli, "recreate_apps", lambda c, rt, ids: calls.append(ids) or {AS: "recreated"})
    c = SimpleNamespace(home=Path("/nonexistent"), runtipi_root=Path("/nonexistent"), runtipi=lambda: object())
    assert cli.agent_runtime_cmd(c, SimpleNamespace(dry_run=False, no_restart=False, json=True)) == 0
    assert calls == [[AS]]


def test_other_override_blocks_are_kept(box, source):
    from wam import private_first as pf
    pf.set_box(box["wiz"], box["rt"], STORE, [AS], "1")
    _install(box)
    env = load_yaml(bb.override_path(box["rt"], STORE, AS).read_text())["services"][AS]["environment"]
    assert env["WIZARD_PRIVATE_FIRST"] == "1" and env["WIZARD_AGENT_UPSTREAM"] == "network"
    # A reinstall of the Agent Service app keeps the block (sync_app on install).
    bb.override_path(box["rt"], STORE, AS).unlink()
    assert ar.sync_app(box["home"], box["rt"], STORE, AS, wizard_home=box["wiz"]) is True
    assert "WIZARD_AGENT_RUNTIME_URL" in bb.override_path(box["rt"], STORE, AS).read_text()


def test_hand_installed_helper_and_alongside_boxes_are_left_alone(box, source):
    p = ar.paths(box["home"], box["wiz"])
    p["units"].mkdir(parents=True)
    (p["units"] / ar.UNIT).write_text("[Service]\nExecStart=/usr/bin/python3 by-hand\n")
    assert _install(box)["state"] == "kept"
    assert (p["units"] / ar.UNIT).read_text().endswith("by-hand\n")
    assert not bb.override_path(box["rt"], STORE, AS).exists()
    (p["units"] / ar.UNIT).unlink()
    assert _install(box, alongside_box=True)["state"] == "skipped"
    assert not bb.override_path(box["rt"], STORE, AS).exists()


def test_a_kept_helper_says_how_to_change_to_wizardos_own(box, source):
    # #1915: "left exactly as it is" gave the owner no next step. The printed move-aside commands must work as written.
    p = ar.paths(box["home"], box["wiz"])
    (p["units"] / f"{ar.UNIT}.d").mkdir(parents=True)
    (p["units"] / ar.UNIT).write_text("[Service]\nExecStart=/usr/bin/python3 by-hand\n")
    reason = _install(box)["reason"]
    assert "WizardOS updates never change it" in reason and reason.endswith("&& wam agent-runtime")
    steps = [s for s in reason.split(" && ") if s.startswith("mv ")]
    assert len(steps) == 2
    for step in steps:
        subprocess.run(shlex.split(step), check=True)
    assert (p["units"] / f"{ar.UNIT}.by-hand").read_text().endswith("by-hand\n")
    assert _install(box)["state"] == "ready"


def _by_hand(b):
    """The reported box (#1917): an old helper on a port, its drop-in, and a token only the owner may read."""
    p = ar.paths(b["home"], b["wiz"])
    (p["units"] / f"{ar.UNIT}.d").mkdir(parents=True)
    (p["units"] / f"{ar.UNIT}.d/x.conf").write_text("[Service]\n")
    (p["units"] / ar.UNIT).write_text("[Service]\nExecStart=/usr/bin/python3 by-hand\n")
    p["own"].mkdir(parents=True)
    p["token"].write_text("a" * 64 + "\n")
    p["token"].chmod(0o600)
    return p


def test_the_switch_sets_aside_a_hand_installed_helper_nobody_uses(box, source):
    p = _by_hand(box)
    (p["units"] / f"{ar.UNIT}.by-hand").write_text("older\n")
    res = _install(box, switched=True, uses_helper=lambda store, app: False)
    assert res["state"] == "ready" and ar.healthy(p) and ar.MARKER in (p["units"] / ar.UNIT).read_text()
    assert ("disable", "--now", ar.UNIT) in box["sc"].calls
    kept = [p["units"] / f"{ar.UNIT}.by-hand2", p["units"] / f"{ar.UNIT}.d.by-hand"]
    assert res["set_aside"] == [str(k) for k in kept] and str(kept[0]) in ar.describe(res)
    assert kept[0].read_text().endswith("by-hand\n") and (kept[1] / "x.conf").is_file()
    assert (p["units"] / f"{ar.UNIT}.by-hand").read_text() == "older\n"
    # The Agent Service runs as another user now: it must be able to read the token, and start again to do so.
    assert stat.S_IMODE(p["token"].stat().st_mode) == 0o644 and res["token_replaced"] is True
    assert p["token"].read_text() == "a" * 64 + "\n" and _install(box)["token_replaced"] is False


@pytest.mark.parametrize("switched, uses, state", [
    (True, True, "kept"), (False, False, "kept"), (True, None, "skipped")])   # None: can't tell, tried again
def test_a_hand_installed_helper_in_use_or_outside_the_switch_is_kept(box, source, switched, uses, state):
    p = _by_hand(box)
    assert _install(box, switched=switched, uses_helper=lambda store, app: uses)["state"] == state
    assert (p["units"] / ar.UNIT).read_text().endswith("by-hand\n") and box["sc"].calls == []


@pytest.mark.parametrize("env, uses", [
    ('["A=1"]', False), ('["WIZARD_AGENT_RUNTIME_URL="]', False), ('["WIZARD_AGENT_RUNTIME_URL=http://x"]', True),
    ("", None)])
def test_whether_the_service_names_a_helper_is_read_from_its_container(tmp_path, env, uses):
    docker = tmp_path / "docker"
    docker.write_text(f"#!/bin/sh\n[ -n '{env}' ] || exit 1\necho '{env}'\n")
    docker.chmod(0o755)
    assert ar.service_uses_helper(STORE, AS, [str(docker)]) is uses


def test_an_alongside_box_is_told_updates_bring_no_helper(box, source):
    res = _install(box, alongside_box=True)
    assert res["state"] == "skipped" and "install and change no helper here" in res["reason"] and "adb" in res["reason"]


def test_skips_without_one_agent_service_or_when_switched_off(box, source, monkeypatch):
    assert ar.install(box["wiz"], box["rt"], [], STORE, home=box["home"], systemctl=box["sc"], reads_unix=lambda *a: True)["state"] == "skipped"
    monkeypatch.setenv("WIZARD_AGENT_RUNTIME", "0")
    assert _install(box)["state"] == "skipped"
    assert not box["sc"].calls


def test_an_older_release_without_the_socket_listener_is_skipped(box, tmp_path, monkeypatch):
    repo = tmp_path / "old"
    (repo / "ops/agent-runtime").mkdir(parents=True)
    (repo / "ops/agent-runtime/agent_runtime.py").write_text("print('no socket here')\n")
    _git("init", "-q", "-b", "main", cwd=repo)
    _git("add", "-A", cwd=repo)
    _git("commit", "-qm", "x", cwd=repo)
    monkeypatch.setenv("WAM_AGENT_RUNTIME_REPO_URL", f"file://{repo}")
    res = _install(box)
    assert res["state"] == "skipped" and "socket" in res["reason"]
    assert not bb.override_path(box["rt"], STORE, AS).exists()


def test_a_helper_that_never_answers_fails_and_writes_no_override(box, source, monkeypatch):
    box["sc"].__class__ = type("Dead", (Systemctl,), {"__call__": lambda self, *a: subprocess.CompletedProcess(a, 0, "", "")})
    res = _install(box, wait_s=0.5)
    assert res["state"] == "failed" and "did not answer" in res["reason"]
    assert not bb.override_path(box["rt"], STORE, AS).exists()


def test_a_release_pin_is_fetched_exactly(box, source, monkeypatch):
    from wam import release_pins
    pin = {"components": {AS: {"repo": "humanitylabs-org/wizard-agent-service", "commit": source}}}
    monkeypatch.setattr(release_pins, "load", lambda path=None: pin)
    assert ar.pinned_source() == ("humanitylabs-org/wizard-agent-service", source, True)
    res = _install(box)
    assert res["state"] == "ready" and res["pinned"] is True and res["commit"] == source
    pin["components"][AS] = {"repo": "x/y", "commit": "short"}
    assert _install(box)["state"] == "failed"


def test_a_socket_path_too_long_for_unix_sockets_is_refused(tmp_path, source, monkeypatch):
    monkeypatch.delenv("WIZARD_RELEASE_PINS", raising=False)
    home = tmp_path / ("x" * 90)
    res = ar.install(home / ".wizard-os", home / "runtipi", [AS], STORE, home=home, systemctl=lambda *a: None,
                     reads_unix=lambda *a: True)
    assert res["state"] == "failed" and "too long" in res["reason"]


def test_an_agent_service_without_the_unix_client_is_never_wired(box, source):
    """A fresh box whose Agent Service image predates wizard-agent-service#593 would crash-loop on a unix: URL."""
    res = _install(box, reads_unix=lambda store, app: False)
    assert res["state"] == "skipped" and "older than" in res["reason"]
    over = ar._bb.override_path(box["rt"], STORE, AS)
    assert not over.exists() or ar.MARK not in over.read_text()
    assert not (box["home"] / ".config/systemd/user" / ar.UNIT).exists()
    assert _install(box, reads_unix=lambda store, app: None)["state"] == "skipped"


def test_a_block_is_taken_back_when_the_agent_service_can_no_longer_read_it(box, source):
    assert _install(box)["state"] == "ready"
    over = ar._bb.override_path(box["rt"], STORE, AS)
    assert ar.MARK in over.read_text()
    res = _install(box, reads_unix=lambda store, app: False)
    assert res["state"] == "skipped" and res["override_changed"] is True
    assert not over.exists() or ar.MARK not in over.read_text()
    assert ar.sync_app(None, box["rt"], STORE, AS, wizard_home=box["wiz"]) is False   # a reinstall doesn't bring it back
    assert _install(box)["state"] == "ready" and ar.MARK in over.read_text()


def test_the_image_check_reads_the_agent_service_code_from_its_container(tmp_path):
    import io, tarfile
    def tar(body):
        b = io.BytesIO()
        with tarfile.open(fileobj=b, mode="w") as t:
            info = tarfile.TarInfo("agents.mjs"); info.size = len(body); t.addfile(info, io.BytesIO(body))
        return b.getvalue()
    for body, want in ((b"export function unixSocketFetch(p) {}", True), (b"export function createRuntimeClient() {}", False)):
        f = tmp_path / "out.tar"; f.write_bytes(tar(body))
        fake = tmp_path / "docker"; fake.write_text(f"#!/bin/sh\n[ \"$1 $2\" = \"cp {AS}_{STORE}-{AS}-1:/app/server/agents.mjs\" ] || exit 9\ncat {f}\n")
        fake.chmod(0o755)
        assert ar.service_reads_unix(STORE, AS, docker=[str(fake)]) is want
    fake.write_text("#!/bin/sh\necho 'No such container' >&2; exit 1\n")
    assert ar.service_reads_unix(STORE, AS, docker=[str(fake)]) is None


def test_a_box_whose_agent_service_writes_as_another_uid_is_not_wired(box, source, monkeypatch):
    """Owner not uid 1000 on rootful Docker: the helper could never read the agent folders, so say so."""
    agents = ar.agents_dir(box["rt"], STORE, AS)
    agents.mkdir(parents=True, exist_ok=True)
    (agents / ".main-agent.json").write_text("{}")
    assert ar.foreign_writer(agents) is None
    assert _install(box)["state"] == "ready"
    real = os.getuid()
    monkeypatch.setattr(ar.os, "getuid", lambda: real + 1)
    res = _install(box)
    assert res["state"] == "failed" and f"uid {real}" in res["reason"] and res["override_changed"] is True
    over = ar._bb.override_path(box["rt"], STORE, AS)
    assert not over.exists() or ar.MARK not in over.read_text()


@pytest.fixture
def rootless(box, tmp_path, monkeypatch):
    """A rootless Docker daemon's pid file (this process stands in for the daemon) and an `nsenter` that notes the
    namespace it was asked for and runs the program. Entering a real one needs a real rootless daemon."""
    run, bin_, log = tmp_path / "run", tmp_path / "bin", tmp_path / "nsenter.log"
    run.mkdir(), bin_.mkdir()
    (run / "docker.pid").write_text(f"{os.getpid()}\n")
    (bin_ / "nsenter").write_text(f'#!/bin/sh\necho "$*" >> {log}\nwhile [ "$1" != -- ]; do shift; done; shift\nexec "$@"\n')
    (bin_ / "nsenter").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(run))
    box["sc"].runtime_dir = str(run)
    return log


def test_on_rootless_docker_the_helper_runs_in_the_daemons_user_namespace(box, source, rootless, monkeypatch):
    """#1852: the Agent Service's uid 1000 is a subordinate uid of the owner there, so its folders look foreign. The
    helper used to be refused; it now starts inside the namespace where those files are readable."""
    agents = ar.agents_dir(box["rt"], STORE, AS)
    (agents / ".main-agent.json").write_text("{}")
    real = os.getuid()
    monkeypatch.setattr(ar.os, "getuid", lambda: real + 1)
    res = _install(box, rootless=True)
    assert res["state"] == "ready", res
    assert ar.healthy(ar.paths(box["home"], box["wiz"]))
    assert f"--user --preserve-credentials --target {os.getpid()} -- {sys.executable}" in rootless.read_text()
    assert ar.MARK in bb.override_path(box["rt"], STORE, AS).read_text()
    unit = (ar.paths(box["home"], box["wiz"])["units"] / ar.UNIT).read_text()
    assert "Environment=DOCKER_HOST=unix://%t/docker.sock\n" in unit
    assert _install(box, rootless=True)["override_changed"] is False
    # Back on rootful Docker: the plain command again.
    monkeypatch.setattr(ar.os, "getuid", lambda: real)
    assert _install(box)["state"] == "ready"
    unit = (ar.paths(box["home"], box["wiz"])["units"] / ar.UNIT).read_text()
    assert "nsenter" not in unit and "DOCKER_HOST" not in unit


def test_the_helper_finds_a_docker_that_is_only_in_the_owners_bin(box, source, rootless, monkeypatch):
    """#1866: get.docker.com/rootless puts the docker CLI only in ~/bin. A user unit's PATH has no ~/bin, so the helper
    crash-looped on a missing `docker`."""
    import shutil
    own = box["home"] / "bin"
    own.mkdir()
    (own / "docker").write_text("#!/bin/sh\n")
    (own / "docker").chmod(0o755)
    shutil.copy(shutil.which("nsenter"), own)   # the stand-in: the unit's own PATH is used from here on
    monkeypatch.setenv("PATH", f"{own}:{os.environ['PATH']}")   # the installer's shell
    assert _install(box, rootless=True)["state"] == "ready"
    unit = (ar.paths(box["home"], box["wiz"])["units"] / ar.UNIT).read_text()
    path = next(l for l in unit.splitlines() if l.startswith("Environment=PATH=")).removeprefix("Environment=PATH=")
    assert shutil.which("docker", path=path) == str(own / "docker")
    assert "/usr/bin" in path.split(":")   # nsenter, git


def test_a_docker_on_the_system_path_leaves_the_units_path_alone(box, source, monkeypatch):
    monkeypatch.setattr(ar, "docker_dir", lambda: "/usr/bin")
    assert _install(box)["state"] == "ready"
    assert "Environment=PATH=" not in (ar.paths(box["home"], box["wiz"])["units"] / ar.UNIT).read_text()


def test_on_rootless_docker_the_agents_output_folders_are_made_in_the_namespace(box, rootless, monkeypatch):
    home = _agent_home(box)
    ran = []
    real_run, real = ar._run, os.getuid()
    # Only root of a user namespace may switch users; the folders are made by the same script without the switch.
    monkeypatch.setattr(ar, "_MAKE_OUTPUTS", "\n".join(l for l in ar._MAKE_OUTPUTS.splitlines() if "setuid" not in l))
    monkeypatch.setattr(ar, "_run", lambda args, *a, **k: ran.append(args) or real_run(args, *a, **k))
    monkeypatch.setattr(ar.os, "getuid", lambda: real + 1)
    outs = ar._agent_outputs(home)
    assert outs == [(f"{home}/{rel}", f"/opt/data/{rel}") for rel in OUTPUTS] and ran[0][0] == "nsenter"
    assert all((home / rel).is_dir() for rel in OUTPUTS)


def test_a_release_whose_helper_cannot_read_the_tinfoil_volume_gets_no_flag(box, tmp_path, monkeypatch):
    repo = tmp_path / "socket-only"
    (repo / "ops/agent-runtime").mkdir(parents=True)
    (repo / "ops/agent-runtime/agent_runtime.py").write_text('# ap.add_argument("--socket")\n' + STAND_IN)
    _git("init", "-q", "-b", "main", cwd=repo)
    _git("add", "-A", cwd=repo)
    _git("commit", "-qm", "x", cwd=repo)
    monkeypatch.setenv("WAM_AGENT_RUNTIME_REPO_URL", f"file://{repo}")
    res = _install(box)
    assert res["state"] == "ready", res
    unit = (ar.paths(box["home"], box["wiz"])["units"] / ar.UNIT).read_text()
    assert "--tinfoil-key-volume" not in unit and "--tinfoil-key-file" not in unit


def test_a_rerun_with_other_blocks_after_ours_leaves_the_override_alone(box, source):
    """Tester, issue 582: each rerun moved the block inside the file and recreated the Agent Service."""
    _install(box)
    path = bb.override_path(box["rt"], STORE, AS)
    # Another writer's block and a hand-written mount land after ours.
    from wam.network import dump_yaml
    doc = load_yaml(path.read_text())
    doc["services"][AS]["volumes"].append("/srv/extra:/extra:ro")
    doc["x-other-block"] = {"service": AS, "environment": [], "volumes": ["/srv/extra:/extra:ro"]}
    path.write_text(dump_yaml(doc))
    before = path.read_text()
    for _ in range(2):
        res = _install(box)
        assert res["state"] == "ready" and res["override_changed"] is False, res
        assert path.read_text() == before


def test_the_health_probe_reads_the_whole_answer():
    import socket as so
    import threading
    a, b = so.socketpair()
    p = {"token": Path("/nonexistent")}
    got = {}
    def serve():
        b.recv(4096)
        try:
            b.sendall(b"HTTP/1.0 200 OK\r\n" + b"x" * 20000)
            got["ok"] = True
        except OSError as e:
            got["err"] = e
        b.close()
    t = threading.Thread(target=serve); t.start()
    class S:
        def __init__(self, *a): pass
        def settimeout(self, t): a.settimeout(t)
        def connect(self, where): pass
        def sendall(self, d): a.sendall(d)
        def recv(self, n): return a.recv(n)
        def close(self): a.close()
    import unittest.mock as m
    with m.patch.object(Path, "read_text", lambda self: "t" * 64), m.patch.object(ar.socket, "socket", S):
        assert ar.healthy({**p, "socket": Path("/nonexistent")}) is True
    t.join(5)
    assert got.get("ok") is True, got


# A containerised main agent (the hermes-agent app) writes MEDIA:/opt/data/cache/images/x.png. The Agent Service
# finds that file only when the folder is mounted at that path and named in WIZARD_AGENT_ARTIFACT_ROOTS; without
# it every picture or file the agent sent showed in chat as "[file: x unavailable]".
OUTPUTS = ("cache/images", "cache/audio", "cache/screenshots", "cache/videos")


def _agent_home(b):
    h = b["rt"] / "app-data" / STORE / "hermes-agent" / "data"
    h.mkdir(parents=True)
    return h


def test_a_containerised_agents_output_folders_reach_the_agent_service(box, source):
    home = _agent_home(box)
    (home / "cache/images").mkdir(parents=True)   # the others are made, as the agent makes them only later
    assert _install(box)["state"] == "ready"
    svc = load_yaml(bb.override_path(box["rt"], STORE, AS).read_text())["services"][AS]
    for rel in OUTPUTS:
        assert f"{home}/{rel}:/opt/data/{rel}:ro" in svc["volumes"]
        assert (home / rel).is_dir()
    roots = svc["environment"]["WIZARD_AGENT_ARTIFACT_ROOTS"].split(":")
    assert roots[0] == "/hermes/cache/images" and roots[-1] == "/media"
    assert sorted(roots[1:-1]) == sorted(f"/opt/data/{rel}" for rel in OUTPUTS)
    assert svc["environment"]["WIZARD_AGENT_UPSTREAM"] == "network"   # the runtime block is all still there
    assert _install(box)["override_changed"] is False                 # a rerun changes nothing
    # A reinstall of the Agent Service app keeps them too (sync_app on install).
    bb.override_path(box["rt"], STORE, AS).unlink()
    assert ar.sync_app(None, box["rt"], STORE, AS, wizard_home=box["wiz"]) is True
    again = load_yaml(bb.override_path(box["rt"], STORE, AS).read_text())["services"][AS]
    assert again == svc


def test_without_a_containerised_agent_the_block_is_unchanged(box, source):
    p = ar.paths(box["home"], box["wiz"])
    assert ar.overlay(p, AS) == ar.overlay(p, AS, ar.agent_home(box["rt"], STORE))   # no hermes-agent home
    assert _install(box)["state"] == "ready"
    svc = load_yaml(bb.override_path(box["rt"], STORE, AS).read_text())["services"][AS]
    assert "WIZARD_AGENT_ARTIFACT_ROOTS" not in svc["environment"]
    assert not any("/opt/data" in v for v in svc["volumes"])
    # The agent installed later: the next run adds its folders.
    home = _agent_home(box)
    res = _install(box)
    assert res["override_changed"] is True
    svc = load_yaml(bb.override_path(box["rt"], STORE, AS).read_text())["services"][AS]
    assert f"{home}/cache/images:/opt/data/cache/images:ro" in svc["volumes"]


def test_an_owners_hand_set_artifact_roots_are_kept(box, source):
    home = _agent_home(box)
    over = bb.override_path(box["rt"], STORE, AS)
    over.parent.mkdir(parents=True)
    hand = "/hermes/cache/images:/opt/data/cache/images:/media"
    over.write_text(f"services:\n  {AS}:\n    environment:\n      WIZARD_AGENT_ARTIFACT_ROOTS: \"{hand}\"\n"
                    f"    volumes:\n    - {home}/cache/images:/opt/data/cache/images:ro\n")
    assert _install(box)["state"] == "ready"   # no clash refusal: the runtime block is still wired
    doc = load_yaml(over.read_text())
    svc = doc["services"][AS]
    assert svc["environment"]["WIZARD_AGENT_ARTIFACT_ROOTS"] == hand
    assert svc["environment"]["WIZARD_AGENT_UPSTREAM"] == "network"
    assert "WIZARD_AGENT_ARTIFACT_ROOTS" not in doc[ar.MARK]["environment"]
    assert not any("/opt/data" in v for v in doc[ar.MARK]["volumes"])


def test_an_agent_home_a_compose_file_cant_carry_is_refused(tmp_path):
    p = ar.paths(tmp_path, tmp_path / ".wizard-os")
    bad = tmp_path / "a b"
    bad.mkdir()
    with pytest.raises(ValueError):
        ar.overlay(p, AS, bad)
