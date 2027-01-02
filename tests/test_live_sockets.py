"""Sockets in an app's data wait outside it while stock Runtipi copies that data before an update (#2057).

The real helper runs with the local node on real folders and real sockets; Runtipi's side is a small stand-in that does
what stock Runtipi v4.12.0 does: stop, open every entry of the data folder, start again, and fail on one it can't open.
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from wam import cli, live_sockets, stock_runtipi

URN = "wizard-agent-service:wizardapps"
real_sleep = time.sleep


@pytest.fixture
def box(tmp_path, monkeypatch):
    """The app's data with an extra agent whose socket is served by a container that keeps running, and a leftover."""
    if not shutil.which("node"):
        pytest.skip("needs node")
    # a socket's path has room for about 100 characters: reach the folder through a short one
    short = Path(f"/proc/self/fd/{os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)}")
    base = tmp_path / "app-data"
    data = base / "wizardapps/wizard-agent-service"
    gateway = data / "data/agents/one/gateway"
    (data / "backups").mkdir(parents=True)
    gateway.mkdir(parents=True)
    (gateway.parent / "chat.json").write_text('{"hello": 1}')
    (data / "link").symlink_to("/")
    open_sockets = []

    def serve(path: Path) -> socket.socket:
        s = socket.socket(socket.AF_UNIX)
        s.bind(str(short / path.relative_to(tmp_path)))
        s.listen(5)
        open_sockets.append(s)
        return s

    class Box:
        pass
    b = Box()
    b.data, b.serve, b.started = data, serve, []
    b.aside = base / live_sockets.ASIDE
    # the agent's (its container runs on), the app's own (ends with the app; a name nothing else here has), a leftover
    b.live, b.own, b.left = gateway / "ingress.sock", gateway / f"own-{os.getpid()}.sock", gateway / "left.sock"
    b.server, b.app = serve(b.live), serve(b.own)
    serve(b.left).close()

    def answers(path: Path) -> bool:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(1)
            try:
                s.connect(str(short / path.relative_to(tmp_path)))
            except OSError:
                return False
        return True
    b.answers = answers

    def visited() -> bool:
        s = b.server
        s.settimeout(0)
        try:
            s.accept()
        except BlockingIOError:
            return False
        return True
    b.visited = visited

    b.proc = proc = ["/proc"]

    def start(urn):
        app, store = urn.split(":")
        p = subprocess.Popen(["node", "-e", live_sockets.HELPER, "--", f"{base}/{store}/{app}",
                              f"{b.aside}/{store}/{app}", proc[0]],
                             stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        b.started.append(p)
        return p
    monkeypatch.setattr(live_sockets, "_start", start)
    yield b
    for s in open_sockets:
        s.close()


def sockets(data: Path) -> list[str]:
    return sorted(str(p.relative_to(data)) for p in data.rglob("*") if p.is_socket())


def until(ok, seconds=10):
    end = time.monotonic() + seconds
    while not ok():
        assert time.monotonic() < end, "waited too long"
        real_sleep(0.02)


def test_all_come_back_as_they_were_but_the_stopped_app_s_own(box):
    inode = box.live.stat().st_ino
    p = live_sockets._start(URN)
    live_sockets._say(p, "park")
    until(lambda: not sockets(box.data))
    box.serve(box.data / "data/tick.sock")       # an agent makes another one during the copy
    until(lambda: not sockets(box.data))
    box.app.close()
    live_sockets._say(p, "back")
    until(lambda: not box.aside.exists())
    assert sockets(box.data) == [f"data/agents/one/gateway/{n}.sock" for n in ("ingress", "left")] + ["data/tick.sock"]
    assert box.live.stat().st_ino == inode
    assert not box.visited()             # looking whether it is alive is never a connection to it
    assert box.answers(box.live)
    assert (box.live.parents[1] / "chat.json").read_text() == '{"hello": 1}'
    live_sockets._end(p, URN)
    assert p.returncode == 0


def test_the_helper_puts_them_back_when_wam_dies(box):
    p = live_sockets._start(URN)
    live_sockets._say(p, "park")
    until(lambda: not sockets(box.data))
    p.stdin.close()
    assert p.wait(10) == 0
    assert box.answers(box.live) and not box.aside.exists()


def test_a_new_helper_puts_back_what_a_killed_one_left(box):
    p = live_sockets._start(URN)
    live_sockets._say(p, "park")
    until(lambda: not sockets(box.data))
    p.kill()
    p.wait()
    assert not box.live.exists()
    live_sockets._end(live_sockets._start(URN), URN)
    assert box.answers(box.live) and not box.aside.exists()


def test_a_newer_socket_in_its_place_is_kept(box):
    p = live_sockets._start(URN)
    live_sockets._say(p, "park")
    until(lambda: not sockets(box.data))
    p.kill()
    p.wait()
    box.serve(box.live)                          # the agent restarted meanwhile
    inode = box.live.stat().st_ino
    live_sockets._end(live_sockets._start(URN), URN)
    assert box.live.stat().st_ino == inode and not box.aside.exists()


@pytest.mark.parametrize("renamed", [False, True])
def test_a_live_socket_bound_by_another_name_comes_back(box, renamed):
    """Bound by its file name alone, or bound under a first name and renamed into place."""
    code = ("import os, socket, sys, time\ns = socket.socket(socket.AF_UNIX)\ns.bind(sys.argv[1])\ns.listen(5)\n"
            "os.rename(sys.argv[1], 'odd.sock')\nprint('up', flush=True)\ntime.sleep(60)")
    agent = subprocess.Popen([sys.executable, "-c", code, "first.sock" if renamed else "odd.sock"],
                             cwd=box.data, stdout=subprocess.PIPE)
    try:
        assert agent.stdout.readline() == b"up\n"
        p = live_sockets._start(URN)
        live_sockets._say(p, "park")
        until(lambda: not sockets(box.data))
        live_sockets._end(p, URN)
        assert box.answers(box.data / "odd.sock")
    finally:
        agent.kill()
        agent.wait()
        agent.stdout.close()


def test_where_the_kernel_cannot_be_asked_every_socket_goes_back(box):
    box.proc[0] = "/nowhere"
    before = sockets(box.data)
    p = live_sockets._start(URN)
    live_sockets._say(p, "park")
    until(lambda: not sockets(box.data))
    box.app.close()
    live_sockets._end(p, URN)
    assert sockets(box.data) == before and len(before) == 3


# ---- Runtipi's job --------------------------------------------------------------------------------------------------

class Said:
    def __init__(self, monkeypatch):
        self.words = []
        monkeypatch.setattr(live_sockets, "_say", lambda p, word: self.words.append(word))


def _watch(jobs):
    class RT:
        def req(self, method, path):
            assert path == f"/app-lifecycle/{URN}/job"
            return {"job": jobs[0]}
    return live_sockets.Watch(RT(), URN)


def _job(phase, rid="r1", status="running"):
    return {"requestId": rid, "phase": phase, "status": status}


def test_sockets_wait_only_from_the_stop_to_the_end_of_the_copy(monkeypatch):
    said, jobs, up = Said(monkeypatch), [None], [False]
    monkeypatch.setattr(live_sockets, "_up_again", lambda urn: up[0])
    w = _watch(jobs)

    def see(phase, rid="r1", status="running"):
        jobs[0] = _job(phase, rid, status)
        w.step(None)
        return said.words
    assert see("finished", "r0", "succeeded") == []
    assert see("preparing") == []                # downloading: the agents still need theirs
    assert see("stopping") == ["park"] == see("copying")
    up[0] = True
    assert see("copying") == ["park", "back"]    # started again at the end of that phase
    assert see("copying") == see("archiving") == see("updating") == ["park", "back"]
    up[0], w.early = False, True                 # the second try
    assert see("preparing", "r2") == ["park", "back", "park"]
    assert see("finished", "r2", "failed") == ["park", "back", "park", "back"]


# ---- the whole update -----------------------------------------------------------------------------------------------

class StockRuntipi:
    """What stock Runtipi v4.12.0 does to an app's data on an update, as far as it matters here."""

    def __init__(self, data: Path, fails: int = 0):
        self.data, self.fails, self.version, self.updates, self.job, self.copied = data, fails, 1, 0, None, None

    def app(self, urn):
        return {"app": {"status": "running", "version": self.version}}

    def req(self, method, path, body=None, timeout=60):
        return {"job": dict(self.job) if self.job else None}

    def wait_status(self, urn, want, timeout=900):
        return "running"

    def update(self, urn, perform_backup=True):
        self.updates += 1
        self.job = _job("preparing", f"r{self.updates}")
        threading.Thread(target=self._run, daemon=True).start()
        return {"requestId": self.job["requestId"]}

    def _run(self):
        try:
            for phase in ("preparing", "stopping", "copying"):
                self.job["phase"] = phase
                real_sleep(0.1 if phase == "preparing" else 1.0)
            self.copied = self._copy()
            if self.updates <= self.fails:
                raise OSError("a file went away")
            self.version = 2
            self.job.update(status="succeeded", phase="finished")
        except OSError:
            self.job.update(status="failed", phase="finished", message="Failed to copy app data for backup")

    def _copy(self):
        files = [p for p in self.data.rglob("*") if not p.is_symlink() and not p.is_dir()]
        for p in files:
            os.close(os.open(p, os.O_RDONLY | os.O_NONBLOCK))     # a socket: ENXIO
        return sorted(p.name for p in files)


def _update(tmp_path, monkeypatch, rt, stock=True):
    c = cli.Config()
    c.runtipi_root, c.home = tmp_path / "rt", tmp_path / "home"
    c.home.mkdir(exist_ok=True)
    monkeypatch.setattr(c, "runtipi", lambda: rt, raising=False)
    monkeypatch.setattr(stock_runtipi, "on", lambda home=None: stock)
    monkeypatch.setattr(cli.alongside, "load", lambda h: None)
    for name, answer in (("host_access_risks", []), ("network_step", {}), ("backfill_owner_login", False),
                         ("keep_trusted_hosts", None), ("boundary_after_app", None), ("connect_dashboard", None),
                         ("finish_alongside_off", None), ("_app_container_states", [])):
        monkeypatch.setattr(cli, name, lambda *a, answer=answer, **k: answer)
    from wam import release_image
    monkeypatch.setattr(release_image, "sync_app", lambda *a, **k: None)
    monkeypatch.setattr(cli.time, "sleep", lambda s: real_sleep(0.05))
    monkeypatch.setattr(cli.update_backups, "prune_app", lambda *a, **k: {"deleted": [], "errors": []})
    return cli._app_update(c, "wizard-agent-service", backup=True)


def test_an_app_with_sockets_in_its_data_updates_on_stock_runtipi(box, tmp_path, monkeypatch):
    rt = StockRuntipi(box.data)
    out = _update(tmp_path, monkeypatch, rt)
    assert not out.get("error") and out["version"] == 2 and rt.updates == 1
    assert rt.copied == ["chat.json"]
    assert len(sockets(box.data)) == 3 and box.answers(box.live)
    assert not box.aside.exists()


def test_a_copy_that_failed_is_asked_for_once_more(box, tmp_path, monkeypatch):
    rt = StockRuntipi(box.data, fails=1)
    out = _update(tmp_path, monkeypatch, rt)
    assert not out.get("error") and rt.updates == 2 and box.answers(box.live)
    rt = StockRuntipi(box.data, fails=5)
    out = _update(tmp_path, monkeypatch, rt)
    assert "Failed to copy app data for backup; the installed version was kept" in out["error"] and rt.updates == 2
    assert box.answers(box.live)


def test_the_app_manager_needs_no_helper(box, tmp_path, monkeypatch):
    out = _update(tmp_path, monkeypatch, StockRuntipi(box.data), stock=False)
    assert "Failed to copy app data" in out["error"]     # this stand-in is stock's copy: without the helper it fails
    assert not box.started
