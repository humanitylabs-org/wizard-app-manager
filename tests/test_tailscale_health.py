"""wam tailscale (wizard-app-manager#1757): the box's Tailscale against the minimum safe version, and the owner-safe
update. Every Tailscale, systemctl and package-manager call goes through a fake; nothing touches the host."""
import json
import subprocess

import pytest

from wam import tailscale_health as th


class Box:
    """A fake host: `tailscale` answers from these fields, every command is recorded."""

    def __init__(self, version="1.98.4", apply=None, state="Running", serve='{"TCP":{"443":{"HTTPS":true}}}',
                 upgrade_to="1.104.7", upgrade_rc=0, comes_back=True, forgets_prefs=False):
        self.version, self.apply, self.state, self.serve = version, apply, state, serve
        self.upgrade_to, self.upgrade_rc, self.comes_back = upgrade_to, upgrade_rc, comes_back
        self.forgets_prefs = forgets_prefs   # a node that never signed in: a restart drops its preferences
        self.calls = []

    def __call__(self, cmd, timeout=None, **kw):
        self.calls.append(cmd)
        c = [a for a in cmd if a not in ("sudo", "-n")]
        out, rc = "", 0
        if c == ["tailscale", "version"]:
            out = f"{self.version}\n  tailscale commit: abc\n"
        elif c == ["tailscale", "debug", "prefs"]:
            out = json.dumps({"AutoUpdate": {"Check": True, "Apply": self.apply}, "OperatorUser": "owner"})
        elif c == ["tailscale", "status", "--json"]:
            out = json.dumps({"BackendState": self.state, "Self": {"DNSName": "box.tail1.ts.net."}})
        elif c == ["tailscale", "serve", "status", "--json"]:
            out = self.serve
        elif c[:1] == ["dpkg-query"]:
            out = "install ok installed"
        elif "--only-upgrade" in c:
            rc = self.upgrade_rc
            if rc == 0:
                self.version = self.upgrade_to
        elif c == ["systemctl", "restart", "tailscaled"]:
            self.state = "Running" if self.comes_back else "Stopped"
            self.apply = None if self.forgets_prefs else self.apply
        elif c[:2] == ["tailscale", "set"] and c[2].startswith("--auto-update"):
            self.apply = c[2] == "--auto-update"
        elif c == ["systemctl", "is-active", "--quiet", "tailscaled"]:
            rc = 0 if self.comes_back else 3
        elif c == ["true"]:
            rc = 0
        return subprocess.CompletedProcess(cmd, rc, out, "E: boom" if rc else "")


@pytest.fixture(autouse=True)
def host(monkeypatch):
    th._minimum.clear()
    monkeypatch.setattr(th.shutil, "which",
                        lambda name: f"/usr/bin/{name}" if name in ("tailscale", "apt-get") else None)
    monkeypatch.setattr(th.os, "geteuid", lambda: 0)
    monkeypatch.setattr(th, "minimum", lambda base=None, fetch=True: "1.104.4")


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def test_old_tailscale_is_flagged_in_plain_words_with_the_one_fix():
    st = th.status(run=Box(version="1.98.4"))
    assert st["outdated"] and st["version"] == "1.98.4" and st["minimum"] == "1.104.4"
    assert "Tailscale 1.98.4 on this box is older than 1.104.4" in st["message"] and "needs an update" in st["message"]
    assert st["fix"].startswith("sudo ") and st["fix"].endswith("tailscale update")
    text = th.describe(st)
    assert text.startswith("Tailscale: Tailscale 1.98.4") and "Fix (administrator, once" in text


def test_current_tailscale_is_up_to_date_and_names_auto_update():
    st = th.status(run=Box(version="1.104.7", apply=True))
    assert not st["outdated"] and st["fix"] is None and st["auto_update"] == "on"
    assert st["message"] == "Tailscale 1.104.7 is up to date (at least 1.104.4); Tailscale updates itself."
    assert th.status(run=Box(version="1.104.4", apply=False))["auto_update"] == "off"


def test_not_installed(monkeypatch):
    monkeypatch.setattr(th.shutil, "which", lambda name: None)
    assert th.status(run=Box()) == {"installed": False, "version": None, "minimum": None, "outdated": False,
                                    "auto_update": None, "message": "Tailscale is not installed on this box.",
                                    "fix": None}


def test_off_never_fetches_and_the_update_check_is_cached(monkeypatch):
    monkeypatch.undo()
    th._minimum.clear()
    th._status.clear()
    monkeypatch.setattr(th.urllib.request, "urlopen", lambda *a, **k: pytest.fail("Off must not fetch"))
    assert th.minimum("http://example.invalid/r", fetch=False) == th.MINIMUM
    seen = []
    monkeypatch.setattr(th, "status", lambda base=None, fetch=True: seen.append(fetch) or {"fetch": fetch})
    clock = Clock()
    assert th.cached_status("http://x/r", fetch=False, now=clock) == {"fetch": False}
    th.cached_status("http://x/r", fetch=False, now=clock)
    clock.t += th.CACHE_SECONDS
    th.cached_status("http://x/r", fetch=False, now=clock)
    assert seen == [False, False]


def test_minimum_comes_from_host_minimums_json_and_falls_back(monkeypatch, tmp_path):
    monkeypatch.undo()
    th._minimum.clear()
    (tmp_path / "host-minimums.json").write_text(json.dumps({"tailscale": {"minimum": "1.110.2"}}))
    assert th.minimum(tmp_path.as_uri()) == "1.110.2"
    th._minimum.clear()
    assert th.minimum((tmp_path / "missing").as_uri()) == th.MINIMUM == "1.104.4"


def test_update_upgrades_only_tailscale_restarts_and_checks_serve_and_link():
    box, clock = Box(), Clock()
    res = th.update(run=box, sleep=clock.sleep, clock=clock, answers=lambda url: url == "https://box.tail1.ts.net/")
    assert res["ok"], res
    assert res["before"] == "1.98.4" and res["after"] == "1.104.7" and res["running"] and res["serve_unchanged"]
    assert res["link_answers"] and "The Wizard link answers." in res["message"]
    pkg = [c for c in box.calls if "apt-get" in c]
    assert pkg[-1][-2:] == ["--only-upgrade", "tailscale"] and len(pkg) == 2
    assert ["systemctl", "restart", "tailscaled"] in box.calls
    # Never Funnel, SSH, routes, exit nodes, auth keys or any settings change.
    flat = " ".join(" ".join(c) for c in box.calls)
    for bad in ("funnel", "--ssh", "advertise", "exit-node", "auth-key", "tailscale set", "tailscale up"):
        assert bad not in flat


def test_update_puts_back_the_auto_update_the_restart_dropped():
    # Tester (#1757): on a box not signed in yet, the restart lost Apply. Put back only what it had (on, or off).
    clock = Clock()
    for apply, cmd in ((True, "--auto-update"), (False, "--auto-update=false")):
        box = Box(apply=apply, state="NeedsLogin", forgets_prefs=True)
        th.update(run=box, sleep=clock.sleep, clock=clock, answers=lambda url: True)
        assert box.apply is apply and sum(c[-3:] == ["tailscale", "set", cmd] for c in box.calls) == 1
    box = Box(apply=None, state="NeedsLogin", forgets_prefs=True)          # never set: left unset
    th.update(run=box, sleep=clock.sleep, clock=clock, answers=lambda url: True)
    assert box.apply is None and not any("set" in c for c in box.calls)


def test_daemon_not_running_after_two_minutes_is_reported_not_retried():
    box, clock = Box(comes_back=False), Clock()
    res = th.update(run=box, sleep=clock.sleep, clock=clock, answers=lambda url: True)
    assert not res["ok"] and res["running"] is False
    assert "not back 2 minutes after the restart (state Stopped, it was Running)" in res["message"]
    assert "did not retry" in res["message"]
    assert ["systemctl", "start", "tailscaled"] in box.calls            # it tried to bring it back up once
    assert sum(c == ["systemctl", "restart", "tailscaled"] for c in box.calls) == 1
    assert clock.t >= th.RUNNING_WAIT and clock.t < th.RUNNING_WAIT + 10


def test_failed_upgrade_does_not_restart_and_says_why():
    box, clock = Box(upgrade_rc=100), Clock()
    res = th.update(run=box, sleep=clock.sleep, clock=clock, answers=lambda url: True)
    assert not res["ok"] and res["running"] and "The upgrade step failed" in res["message"]
    assert ["systemctl", "restart", "tailscaled"] not in box.calls     # nothing changed: no needless drop


def test_failed_upgrade_with_the_daemon_down_starts_it():
    box, clock = Box(upgrade_rc=100, comes_back=False), Clock()
    th.update(run=box, sleep=clock.sleep, clock=clock, answers=lambda url: True)
    assert ["systemctl", "start", "tailscaled"] in box.calls


def test_link_that_never_answers_is_reported_after_60_seconds():
    box, clock = Box(), Clock()
    res = th.update(run=box, sleep=clock.sleep, clock=clock, answers=lambda url: False)
    assert not res["ok"] and res["link_answers"] is False and "did not answer within 60 s" in res["message"]
    assert th.LINK_WAIT <= clock.t < th.LINK_WAIT + 10


def test_changed_serve_config_is_reported():
    box, clock = Box(), Clock()

    def run(cmd, **kw):
        p = box(cmd, **kw)
        if "--only-upgrade" in cmd:
            box.serve = "{}"
        return p
    res = th.update(run=run, sleep=clock.sleep, clock=clock, answers=lambda url: True)
    assert not res["ok"] and res["serve_unchanged"] is False and "Serve settings differ" in res["message"]


def test_update_without_root_or_sudo_says_what_to_run(monkeypatch):
    monkeypatch.setattr(th.os, "geteuid", lambda: 1000)
    box = Box()
    box_call = box.__call__

    def run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 1, "", "") if cmd[:2] == ["sudo", "-n"] else box_call(cmd, **kw)
    res = th.update(run=run)
    assert not res["ok"] and res["message"].startswith("Updating Tailscale needs an administrator. Run: sudo ")
    assert not any("apt-get" in c for c in box.calls)


def test_update_with_owner_sudo_prefixes_the_root_steps(monkeypatch):
    monkeypatch.setattr(th.os, "geteuid", lambda: 1000)
    box, clock = Box(), Clock()
    res = th.update(run=box, sleep=clock.sleep, clock=clock, answers=lambda url: True)
    assert res["ok"], res
    assert ["sudo", "-n", "systemctl", "restart", "tailscaled"] in box.calls
    assert any(c[:2] == ["sudo", "-n"] and "--only-upgrade" in c for c in box.calls)


def test_tailscale_not_from_a_package_manager_is_left_alone(monkeypatch):
    monkeypatch.setattr(th.shutil, "which", lambda name: "/usr/bin/tailscale" if name == "tailscale" else None)
    box = Box()
    res = th.update(run=box)
    assert not res["ok"] and "not installed with apt, dnf or yum" in res["message"]
    assert not any("systemctl" in c for c in box.calls)


def test_cli_status_exit_code(monkeypatch, capsys):
    monkeypatch.setattr(th, "status", lambda: {"message": "Tailscale 1.98.4 on this box is older", "fix": "sudo x",
                                               "outdated": True})
    assert th.main([]) == 1
    assert "Fix (administrator, once" in capsys.readouterr().out


def test_a_box_not_signed_in_yet_counts_as_back_in_its_own_state():
    box, clock = Box(state="NeedsLogin"), Clock()
    box_call = box.__call__

    def run(cmd, **kw):
        p = box_call(cmd, **kw)
        if cmd[-2:] == ["restart", "tailscaled"]:
            box.state = "NeedsLogin"
        return p
    res = th.update(run=run, sleep=clock.sleep, clock=clock, answers=lambda url: True)
    assert res["ok"] and res["running"] and clock.t < 10, res
    assert res["message"].startswith("Tailscale 1.98.4 -> 1.104.7, NeedsLogin.")
