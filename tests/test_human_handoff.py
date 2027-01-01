"""Human Handoff for the host agent, on for every host-agent box (humanitylabs-org/wizard-os#775)."""
import json
import subprocess
from pathlib import Path

import pytest

from wam import human_handoff as hh


@pytest.fixture
def box(tmp_path, monkeypatch):
    home = tmp_path / "user"
    (home / ".hermes").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(home / ".hermes"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(hh, "host_agent", lambda: str(home / ".local" / "bin" / "hermes"))
    monkeypatch.setenv("WIZARD_OS_HOME", str(home / ".wizard-os"))
    return {"home": home, "wiz": home / ".wizard-os"}


class Fake:
    """Stands in for subprocess.run: git clone/rev-parse, install.sh, doctor, apt, the browser."""

    def __init__(self, commit=hh.COMMIT, ready=True, apt_ok=True, browser="/usr/bin/chromium"):
        self.calls, self.commit, self.ready, self.apt_ok = [], commit, ready, apt_ok
        self.browser = browser

    def __call__(self, argv, **kw):
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        ok = subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:2] == ["python3", "-c"]:
            return ok
        if argv[0] == "git" and "clone" in argv:
            dest = Path(argv[-1])
            (dest / "scripts").mkdir(parents=True)
            (dest / "scripts" / "install.sh").write_text("#!/bin/sh\n")
            (dest / "scripts" / "uninstall.sh").write_text("#!/bin/sh\n")
            return ok
        if argv[0] == "git" and "rev-parse" in argv:
            return subprocess.CompletedProcess(argv, 0, self.commit + "\n", "")
        if argv[0] == "bash" and argv[1].endswith("install.sh") and not argv[1].endswith("uninstall.sh"):
            p = hh.paths()
            p["bin"].parent.mkdir(parents=True, exist_ok=True)
            p["bin"].write_text("#!/bin/sh\n")
            p["skill"].parent.mkdir(parents=True, exist_ok=True)
            p["skill"].write_text("skill\n")
            return subprocess.CompletedProcess(argv, 0 if self.ready else 2, "", "")
        if argv[-1] == "doctor":
            doc = {"ready": self.ready, "missing": [] if self.ready else ["running-tailscale-with-serve-access"],
                   "browser": self.browser}
            return subprocess.CompletedProcess(argv, 0 if self.ready else 2, json.dumps(doc), "")
        if argv[:3] == ["sudo", "-n", "apt-get"]:
            return subprocess.CompletedProcess(argv, 0 if self.apt_ok else 1, "", "sudo: a password is required")
        return ok


def all_there(cmd):
    return "/usr/bin/" + cmd


def test_installs_the_pinned_release_and_doctor_passes(box):
    run = Fake()
    res = hh.ensure(run=run, which=all_there)
    assert res["state"] == "ready" and res["installed_by_wam"] is True
    assert res["release"] == "v0.1.0" and res["commit"] == hh.COMMIT
    clone = next(c for c in run.calls if "clone" in c)
    assert "--branch" in clone and "v0.1.0" in clone and clone[-2] == hh.REPO
    assert any(c[0] == "bash" and c[1].endswith("scripts/install.sh") for c in run.calls)
    assert hh.paths()["bin"].exists() and hh.paths()["skill"].is_file()
    assert json.loads((box["wiz"] / hh.STATE).read_text())["state"] == "ready"
    # the next hourly run reinstalls nothing
    again = Fake()
    assert hh.ensure(run=again, which=all_there)["state"] == "ready"
    assert not any("clone" in c for c in again.calls)


def test_a_moved_tag_is_refused(box):
    run = Fake(commit="0" * 40)
    res = hh.ensure(run=run, which=all_there)
    assert res["state"] == "failed" and "expected" in res["error"]
    assert not any(c[0] == "bash" for c in run.calls)
    assert not hh.paths()["bin"].exists()


def test_missing_system_packages_are_installed_with_sudo(box):
    run = Fake()
    res = hh.ensure(run=run, which=lambda c: None if c == "x11vnc" else all_there(c))
    assert res["state"] == "ready"
    install = next(c for c in run.calls if c[:3] == ["sudo", "-n", "apt-get"] and "install" in c)
    assert "x11vnc" in install


def test_without_sudo_it_says_what_to_run(box):
    run = Fake(apt_ok=False)
    res = hh.ensure(run=run, which=lambda c: None if c in ("Xvfb", "x11vnc") else all_there(c))
    assert res["state"] == "needs-packages"
    assert res["remedy"].startswith("sudo apt-get install -y xvfb x11vnc")
    assert not any("clone" in c for c in run.calls)


def test_not_ready_doctor_is_recorded(box):
    res = hh.ensure(run=Fake(ready=False), which=all_there)
    assert res["state"] == "not-ready"
    assert res["doctor"]["missing"] == ["running-tailscale-with-serve-access"]
    assert "tailscale set --operator=" in res["remedy"]          # the owner learns the one step left
    assert "tailscale" in hh.describe(res)


def test_remedy_only_when_doctor_is_not_ready():
    assert hh.remedy_for({"ready": True, "missing": []}) is None
    assert hh.remedy_for({"ready": False, "missing": ["x11vnc"]}).startswith("missing x11vnc")


def test_a_hand_installed_copy_is_left_alone(box):
    b = hh.paths()["bin"]
    b.parent.mkdir(parents=True)
    b.write_text("hand\n")
    run = Fake()
    res = hh.ensure(run=run, which=all_there)
    assert res["state"] == "hand-installed"
    assert not any("clone" in c or c[0] == "bash" for c in run.calls)
    assert b.read_text() == "hand\n"


def test_fresh_box_container_agent_is_not_touched(box, monkeypatch):
    monkeypatch.setattr(hh, "host_agent", lambda: None)
    run = Fake()
    res = hh.ensure(run=run, which=all_there)
    assert res["state"] == "no-host-agent"
    assert run.calls == []


@pytest.mark.parametrize("before", ["never installed", "an older release"])
def test_a_box_that_switched_to_standard_gets_nothing_in_its_old_hermes(box, before):
    """#1961: the old host Hermes is still found after the switch, but it is not the box's agent any more."""
    box["wiz"].mkdir()
    if before == "an older release":
        hh.ensure(run=Fake(), which=all_there)
        st = json.loads((box["wiz"] / hh.STATE).read_text())
        (box["wiz"] / hh.STATE).write_text(json.dumps({**st, "commit": "0" * 40}))
        hh.paths()["skill"].write_text("older\n")
    (box["wiz"] / "alongside-host.json").write_text(json.dumps({"hermes_home": str(box["home"] / ".hermes")}))
    run = Fake()
    assert hh.ensure(run=run, which=all_there)["state"] == "no-host-agent"
    assert run.calls == []
    assert not hh.paths()["skill"].exists() if before == "never installed" else \
        hh.paths()["skill"].read_text() == "older\n"
    # alongside again: the host Hermes is the agent again
    (box["wiz"] / "alongside.json").write_text('{"mode": "alongside"}')
    assert hh.ensure(run=run, which=all_there)["state"] == "ready"
    assert hh.paths()["skill"].read_text() == "skill\n"


def test_losing_the_host_agent_never_loses_the_record(box, monkeypatch):
    hh.ensure(run=Fake(), which=all_there)
    monkeypatch.setattr(hh, "host_agent", lambda: None)
    res = hh.ensure(run=Fake(), which=all_there)
    assert res["state"] == "no-host-agent"
    assert res["installed_by_wam"] is True        # the install itself is untouched on the host


def test_playwright_chromium_gets_its_libraries(box, monkeypatch):
    run = Fake(browser=str(box["home"] / ".cache" / "ms-playwright" / "chromium-1" / "chrome-linux64" / "chrome"))
    starts = iter([False, True])
    monkeypatch.setattr(hh, "_browser_starts", lambda b, r=None: next(starts))
    res = hh.ensure(run=run, which=all_there)
    assert res["browser_deps"] == "installed"
    assert any(c[:2] == ["sudo", "-n"] and c[-2:] == ["install-deps", "chromium"] for c in run.calls)


def test_tick_never_raises(box, monkeypatch):
    monkeypatch.setattr(hh, "paths", lambda: (_ for _ in ()).throw(RuntimeError("no HOME")))
    assert hh.tick()["state"] == "error"


def test_the_hourly_tick_keeps_it_in_line(monkeypatch, capsys):
    from wam import app_updates, cli, switch_feedback
    ticks = []
    monkeypatch.setattr(switch_feedback, "tick", lambda *a, **k: {"sent": False})
    monkeypatch.setattr(hh, "tick", lambda *a, **k: ticks.append(1) or {"state": "not-installed"})
    monkeypatch.setattr(app_updates, "apply_if_auto", lambda *a, **k: {"mode": "ask"})
    assert cli.main(["app-updates", "--apply-if-auto"]) == 0
    assert ticks == [1]


def test_cli_status_and_ensure(box, monkeypatch, capsys):
    from wam import cli
    monkeypatch.setattr(hh, "host_agent", lambda: None)
    assert cli.main(["human-handoff"]) == 0
    assert "not installed yet" in capsys.readouterr().out
    assert cli.main(["human-handoff", "--ensure", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "no-host-agent"
