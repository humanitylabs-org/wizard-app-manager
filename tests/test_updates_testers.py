"""#1247: a Linux box on For testers (latest) + Automatic installs a new Latest release within the hour, through its
own half-hourly timer, instead of only in the nightly maintenance run. For everyone (stable) boxes stay nightly."""
import fcntl
import json
import os
import subprocess

import pytest

from wam import cli, maintain, updates


@pytest.fixture(autouse=True)
def _no_cache(monkeypatch):
    updates._latest.clear()
    monkeypatch.setattr(updates, "by_host", lambda: False)
    yield
    updates._latest.clear()


def _mirror(tmp_path, stable, latest=None):
    d = tmp_path / "rel"
    (d / "promotions").mkdir(parents=True, exist_ok=True)
    (d / "stable").write_text(stable + "\n")
    if latest:
        (d / "latest").write_text(latest + "\n")
    (d / "promotions" / f"{stable}.json").write_text(json.dumps({
        "version": stable, "latest_since": "2026-10-21T11:00:00Z", "promoted_at": "2026-10-24T11:00:00Z",
        "upgrade_test": {"from": "0.0.1", "to": stable, "passed": True, "evidence": "https://example.test/run/1"}}))
    return d.as_uri()


def _pin(h, rel, status="pinned"):
    h.mkdir(exist_ok=True)
    (h / "release.json").write_text(json.dumps({"release": rel, "status": status}))


def _runner(calls):
    return lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", "")


def _box(tmp_path, chan="latest", mode="auto"):
    h, ud = tmp_path / "wos", tmp_path / "units"
    _pin(h, "0.3.26")
    (ud).mkdir()
    (ud / "wizard-os-maintain.timer").write_text("[Timer]\nOnCalendar=*-*-* 02:00\n")   # every box has it
    updates.set_mode(mode, h, ud, systemctl=False)
    updates.set_channel(chan, h, ud, systemctl=False)
    return h, ud


def _tester_timer(ud):
    return ud / f"{updates.TESTER_UNIT}.timer"


def test_automatic_for_testers_gets_a_half_hourly_timer_beside_the_nightly_run(tmp_path):
    h, ud = _box(tmp_path)
    t = _tester_timer(ud).read_text()
    assert "OnCalendar=*-*-* *:05,35" in t and "RandomizedDelaySec=10m" in t and "Persistent=true" in t
    assert "updates --tester-tick" in (ud / f"{updates.TESTER_UNIT}.service").read_text()
    assert updates.ensure_timer(h, ud, systemctl=False) == {
        "mode": "auto", "timer": False, "nightly": "wizard-os-maintain", "testers_timer": True}
    # the maintenance timer's own ensure never retires it (it only retires the old 03:30 wizard-os-update timer)
    maintain.ensure_timer(h, ud, systemctl=False)
    assert _tester_timer(ud).exists()
    assert updates.status(h, _mirror(tmp_path, "0.3.26", latest="0.3.28"))["auto_installs"] == "soon"


def test_for_everyone_ask_me_and_mac_boxes_have_no_tester_timer(tmp_path, monkeypatch):
    h, ud = _box(tmp_path)
    updates.set_channel("stable", h, ud, systemctl=False)           # For everyone: nightly only
    assert not _tester_timer(ud).exists()
    assert updates.status(h, _mirror(tmp_path, "0.3.26"))["auto_installs"] == "tonight"
    updates.set_channel("latest", h, ud, systemctl=False)
    assert _tester_timer(ud).exists()
    updates.set_mode("ask", h, ud, systemctl=False)                  # Ask me: nothing installs by itself
    assert not _tester_timer(ud).exists()
    updates.set_mode("auto", h, ud, systemctl=False)
    assert _tester_timer(ud).exists()
    monkeypatch.setattr(updates, "by_host", lambda: True)           # Wizard for Mac starts updates itself
    updates.ensure_timer(h, ud, systemctl=False)
    assert not _tester_timer(ud).exists()


def test_tester_tick_installs_a_new_latest_release_at_any_hour(tmp_path):
    h, ud = _box(tmp_path)
    calls = []
    res = updates.tester_tick(h, _mirror(tmp_path, "0.3.26", latest="0.3.28"), _runner(calls), ud, systemctl=False)
    assert res["started"] is True and res["latest"] == "0.3.28"
    assert calls == [["bash", "-c", updates.installer_script("WIZARD_HERMES_PROMOTION= WIZARD_RELEASE=0.3.28 ")]]


def test_tester_tick_waits_for_work_the_update_would_stop(tmp_path, monkeypatch):
    h, ud = _box(tmp_path)
    real = updates.status
    monkeypatch.setattr(updates, "status", lambda *a, **k: {
        **real(*a, **k), "waiting_for": [{"kind": "agent", "name": "A chat reply", "stops_at": "service"}]})
    calls = []
    res = updates.tester_tick(h, _mirror(tmp_path, "0.3.26", latest="0.3.28"), _runner(calls), ud, systemctl=False)
    assert res["started"] is False and res["skipped"] == "busy" and calls == []


def test_tester_tick_keeps_the_one_retry_cap(tmp_path):
    h, ud = _box(tmp_path)
    _pin(h, "0.3.28", status="install-failed")
    (h / "install-status.json").write_text(json.dumps({"state": "failed", "release": "0.3.28", "exit_code": 1}))
    base = _mirror(tmp_path, "0.3.26", latest="0.3.28")
    calls = []
    assert updates.tester_tick(h, base, _runner(calls), ud, systemctl=False)["started"] is True   # its one retry
    assert updates._auto_retried(h) == "0.3.28"
    calls.clear()
    res = updates.tester_tick(h, base, _runner(calls), ud, systemctl=False)                      # next hour
    assert res["started"] is False and res["skipped"] == "retry-cap" and calls == []


def test_tester_tick_stays_out_of_the_nightly_maintenance_run(tmp_path):
    h, ud = _box(tmp_path)
    fd = os.open(h / "maintenance.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        calls = []
        res = updates.tester_tick(h, _mirror(tmp_path, "0.3.26", latest="0.3.28"), _runner(calls), ud,
                                  systemctl=False)
        assert res["started"] is False and res["skipped"] == "deferred" and calls == []
    finally:
        os.close(fd)


def test_tester_tick_on_a_box_that_left_for_testers_removes_its_timer(tmp_path):
    h, ud = _box(tmp_path)
    updates._save(h, channel="stable")                               # changed by something that didn't re-ensure
    calls = []
    res = updates.tester_tick(h, _mirror(tmp_path, "0.3.27", latest="0.3.28"), _runner(calls), ud, systemctl=False)
    assert res["started"] is False and res["skipped"] == "not-testers" and calls == []
    assert not _tester_timer(ud).exists()


def test_cli_tester_tick(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(updates, "tester_tick", lambda: {"started": False, "skipped": "deferred"})
    assert cli.main(["updates", "--tester-tick"]) == 0
    assert json.loads(capsys.readouterr().out)["skipped"] == "deferred"
