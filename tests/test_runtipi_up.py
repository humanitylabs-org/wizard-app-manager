"""WAM#1165: the App Manager container (runtipi) comes back when it went down by itself."""
import json
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from wam import runtipi_up as ru

STALE = ("Error response from daemon: failed to create task for container: failed to create shim task: "
         "AlreadyExists: task 3f2a: already exists: unknown")


def stamp(ago_s):
    return (datetime.now(timezone.utc) - timedelta(seconds=ago_s)).strftime("%Y-%m-%dT%H:%M:%S.%f123Z")


class FakeDocker:
    """Containers by name -> State; records every docker call."""

    def __init__(self, states, start_err=None, rm_err=None):
        self.states, self.start_err, self.rm_err, self.calls = states, start_err, rm_err, []

    def __call__(self, args, timeout=60, cwd=None):
        self.calls.append((list(args), cwd))
        ok = lambda out="": subprocess.CompletedProcess(args, 0, out, "")  # noqa: E731
        bad = lambda err: subprocess.CompletedProcess(args, 1, "", err)  # noqa: E731
        if args[0] == "inspect":
            st = self.states.get(args[-1])
            return ok(json.dumps(st)) if st is not None else bad("No such object")
        if args[0] == "start":
            name = args[1]
            if name == ru.NAME and self.start_err:
                err = self.start_err
                self.states[name] = {**self.states[name], "Error": err, "ExitCode": 128}
                return bad(err)
            self.states[name] = {"Status": "running", "Running": True, "ExitCode": 0, "Error": "",
                                 "FinishedAt": "0001-01-01T00:00:00Z"}
            return ok(name)
        if args[0] == "rm":
            if self.rm_err:
                return bad(self.rm_err)
            self.states.pop(args[-1], None)
            return ok()
        if args[0] == "compose":
            self.states[ru.NAME] = {"Status": "running", "Running": True, "ExitCode": 0, "Error": ""}
            return ok()
        raise AssertionError(args)


def exited(code=1, error="", ago=600):
    return {"Status": "exited", "Running": False, "ExitCode": code, "Error": error, "FinishedAt": stamp(ago)}


RUNNING = {"Status": "running", "Running": True, "ExitCode": 0, "Error": "", "FinishedAt": "0001-01-01T00:00:00Z"}


@pytest.fixture
def box(tmp_path, monkeypatch):
    root = tmp_path / "runtipi"
    (root / "user-config").mkdir(parents=True)
    (root / "docker-compose.yml").write_text("services: {}\n")
    (root / "user-config" / "tipi-compose.yml").write_text("services: {}\n")
    home = tmp_path / "wizard-os"
    monkeypatch.setattr(ru, "START_WAIT_S", 0)
    monkeypatch.setattr(ru.time, "sleep", lambda s: None)

    def make(**states_and_errs):
        start_err = states_and_errs.pop("start_err", None)
        rm_err = states_and_errs.pop("rm_err", None)
        d = FakeDocker({k.replace("_", "-"): v for k, v in states_and_errs.items()}, start_err, rm_err)
        monkeypatch.setattr(ru, "_run", d)
        return d, home, root
    return make


def test_boot_race_exit_is_a_crash_and_a_stop_is_not():
    assert ru.crashed({"status": "exited", "running": False, "exit_code": 1, "error": ""})
    assert ru.crashed({"status": "exited", "running": False, "exit_code": 128, "error": STALE})
    assert not ru.crashed({"status": "exited", "running": False, "exit_code": 0, "error": ""})   # `docker stop`
    assert not ru.crashed({"status": "running", "running": True, "exit_code": 0, "error": ""})
    assert not ru.crashed(None)


def test_start_starts_a_stopped_queue_then_runtipi(box):
    d, home, root = box(runtipi=exited(1), runtipi_db=RUNNING, runtipi_queue=exited(0))
    r = ru.start(home, root)
    assert r == {"ok": True, "action": "start", "detail": "runtipi started"}
    starts = [a[1] for a, _ in d.calls if a[0] == "start"]
    assert starts == ["runtipi-queue", "runtipi"]


def test_a_stale_docker_task_is_cleared_by_creating_the_container_again(box):
    d, home, root = box(runtipi=exited(1, STALE), runtipi_db=RUNNING, runtipi_queue=RUNNING, start_err=STALE)
    r = ru.start(home, root)
    assert r["ok"] and r["action"] == "recreate", r
    cmds = [a for a, _ in d.calls if a[0] in ("rm", "compose")]
    assert cmds[0] == ["rm", "-f", "runtipi"]
    assert cmds[1] == ["compose", "-p", "runtipi", "-f", "docker-compose.yml", "-f", "user-config/tipi-compose.yml",
                       "up", "-d", "--no-deps", "runtipi"]
    assert [cwd for a, cwd in d.calls if a[0] == "compose"] == [root]


def test_a_left_over_task_folder_is_the_same_stale_task(box):
    left = ("Error response from daemon: failed to create task for container: mkdir /var/run/docker/containerd/daemon/"
            "io.containerd.runtime.v2.task/moby/d977: file exists")
    d, home, root = box(runtipi=exited(128, left), runtipi_db=RUNNING, runtipi_queue=RUNNING, start_err=left)
    assert ru.start(home, root)["action"] == "recreate"
    assert not ru._stale_task("Error: image already exists")


def test_another_start_error_is_reported_not_recreated(box):
    d, home, root = box(runtipi=exited(1), runtipi_db=RUNNING, runtipi_queue=RUNNING, start_err="no space left on device")
    r = ru.start(home, root)
    assert not r["ok"] and "no space left on device" in r["detail"]
    assert not [a for a, _ in d.calls if a[0] in ("rm", "compose")]


def test_a_container_docker_wont_remove_says_restart_docker(box):
    _, home, root = box(runtipi=exited(1, STALE), runtipi_db=RUNNING, runtipi_queue=RUNNING, start_err=STALE,
                        rm_err="removal in progress")
    r = ru.start(home, root)
    assert not r["ok"] and "restarting Docker clears it" in r["detail"]


def test_running_needs_nothing_and_no_container_is_named(box):
    d, home, root = box(runtipi=RUNNING)
    assert ru.start(home, root)["action"] == "none"
    assert [a[0] for a, _ in d.calls] == ["inspect"]
    _, home, root = box()
    assert ru.start(home, root)["ok"] is False


def test_doctor_names_it(box):
    box(runtipi=exited(1, "", 3 * 3600))
    name, ok, detail = ru.doctor_row()
    assert ok is False and "runtipi" in name and "exit code 1" in detail and "wam runtipi-start" in detail
    box(runtipi=RUNNING)
    assert ru.doctor_row()[1] is True
    box()
    assert ru.doctor_row() is None   # not a Runtipi box: the other rows decide


def test_watch_waits_a_minute_leaves_a_stop_alone_and_retries_slowly(box, monkeypatch):
    monkeypatch.setattr(ru, "_updating", lambda home: False)
    quiet = lambda *a, **k: None  # noqa: E731
    d, home, root = box(runtipi=exited(0, "", 600), runtipi_db=RUNNING, runtipi_queue=RUNNING)
    assert ru.watch_once(home, root, {}, now=1000, log=quiet) is None          # stopped by a person
    d, home, root = box(runtipi=exited(1, "", 20), runtipi_db=RUNNING, runtipi_queue=RUNNING)
    assert ru.watch_once(home, root, {}, now=1000, log=quiet) is None          # Docker's restart policy goes first
    d, home, root = box(runtipi=exited(1, "", 120), runtipi_db=RUNNING, runtipi_queue=RUNNING, start_err=STALE)
    last = {}
    r = ru.watch_once(home, root, last, now=1000, log=quiet)
    assert r and r["ok"] and r["action"] == "recreate"
    d.states["runtipi"] = exited(1, "", 120)
    assert ru.watch_once(home, root, last, now=1100, log=quiet) is None        # at most every 5 minutes
    assert ru.watch_once(home, root, last, now=1000 + ru.RETRY_AFTER_S, log=quiet)["ok"]


def test_watch_does_nothing_while_wizardos_installs(box, monkeypatch):
    monkeypatch.setattr(ru, "_updating", lambda home: True)
    d, home, root = box(runtipi=exited(1, "", 600))
    assert ru.watch_once(home, root, {}, now=1000, log=lambda *a, **k: None) is None
    assert [a[0] for a, _ in d.calls] == ["inspect"]


def test_docker_timestamps():
    assert ru._ago("0001-01-01T00:00:00Z") is None
    assert 59 < ru._ago(stamp(60)) < 62
    assert ru._ago("garbage") is None


def test_a_crash_loop_is_named_not_reported_running(box):
    loop = {"Status": "restarting", "Running": True, "Restarting": True, "ExitCode": 1, "Error": "",
            "FinishedAt": stamp(5)}
    d, home, root = box(runtipi=loop)
    name, ok, detail = ru.doctor_row()
    assert ok is False and "keeps crashing" in detail
    r = ru.start(home, root)
    assert not r["ok"] and "docker logs runtipi" in r["detail"]
    assert [a[0] for a, _ in d.calls if a[0] != "inspect"] == []     # never `docker start` a crash loop
    assert not ru.crashed(ru.state())                                  # the watch leaves it to Docker
