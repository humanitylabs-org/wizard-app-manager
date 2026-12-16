"""wizard-os#1672: Automatic installs overnight (about 1-5 a.m.) in the owner's own timezone on every channel, For
testers included, only after Wizard has been quiet for a while; the half-hourly For testers timer (#1247) is gone.
Ask me installs nothing by itself except the night the owner answered Tonight, and that one answer covers every
release that comes out before the night: the night installs the newest one. Later keeps the prompt away until the
next morning."""
import fcntl
import json
import os
import subprocess
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from wam import cli, maintain, updates

NY = ZoneInfo("America/New_York")


@pytest.fixture(autouse=True)
def _no_cache(monkeypatch):
    updates._latest.clear()
    monkeypatch.setattr(updates, "by_host", lambda: False)
    yield
    updates._latest.clear()


def _at(hour, minute=0, day=16):
    """Epoch seconds for 2026-12-<day> <hour>:<minute> in New York (the owner's zone in these tests)."""
    return datetime(2026, 12, day, hour, minute, tzinfo=NY).timestamp()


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


def _runner(calls):
    return lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", "")


def _box(tmp_path, chan="latest", mode="auto", zone="America/New_York"):
    h, ud = tmp_path / "wos", tmp_path / "units"
    h.mkdir()
    (h / "release.json").write_text(json.dumps({"release": "0.3.26", "status": "pinned"}))
    if zone:
        (h / "settings.json").write_text(json.dumps({"clock": {"timezone": zone}}))
    ud.mkdir()
    (ud / "wizard-os-maintain.timer").write_text("[Timer]\nOnCalendar=*-*-* 02:00\n")   # every box has it
    updates.set_mode(mode, h, ud, systemctl=False)
    updates.set_channel(chan, h, ud, systemctl=False)
    return h, ud


def _tick(h, base, calls, now, busy=False):
    return updates.night_tick(h, base, _runner(calls), now=now, is_busy=lambda: busy)


def _quiet_night(h, base, calls, start=_at(1, 0)):
    """Ticks every 10 minutes from `start` until one starts the update (or 2 hours pass)."""
    for i in range(13):
        res = _tick(h, base, calls, start + i * 600)
        if res.get("started"):
            return res, start + i * 600
    return res, None


def test_testers_get_the_overnight_timer_and_no_half_hourly_one(tmp_path, monkeypatch):
    h, ud = _box(tmp_path)
    (ud / f"{updates.TESTER_UNIT}.timer").write_text("[Timer]\nOnCalendar=*-*-* *:05,35\n")   # from an older box
    (ud / f"{updates.UNIT}.timer").write_text("[Timer]\nOnCalendar=*-*-* 03:30\n")            # the box-clock 03:30
    assert updates.ensure_timer(h, ud, systemctl=False) == {"mode": "auto", "timer": True}
    assert not (ud / f"{updates.TESTER_UNIT}.timer").exists() and not (ud / f"{updates.UNIT}.timer").exists()
    t = (ud / f"{updates.NIGHT_UNIT}.timer").read_text()
    assert "OnCalendar=*-*-* *:00/10" in t
    assert "updates --night-tick" in (ud / f"{updates.NIGHT_UNIT}.service").read_text()
    st = updates.status(h, _mirror(tmp_path, "0.3.26", latest="0.3.28"))
    assert st["auto_installs"] == "tonight"                         # For testers too: never "soon"
    assert st["night"] == {"from": 1, "to": 5, "zone": "America/New_York", "zone_source": "owner",
                           "tonight": False, "later": False}
    updates.set_mode("ask", h, ud, systemctl=False)                  # Ask me keeps it (for Tonight)
    assert (ud / f"{updates.NIGHT_UNIT}.timer").exists()
    monkeypatch.setattr(updates, "by_host", lambda: True)           # Wizard for Mac: its host decides
    assert updates.ensure_timer(h, ud, systemctl=False)["timer"] is False
    assert not (ud / f"{updates.NIGHT_UNIT}.timer").exists()


@pytest.mark.parametrize("chan", ["latest", "stable"])
def test_automatic_waits_for_the_owners_night_on_every_channel(tmp_path, chan):
    h, _ = _box(tmp_path, chan=chan)
    base = _mirror(tmp_path, "0.3.28", latest="0.3.28") if chan == "stable" else _mirror(tmp_path, "0.3.26", "0.3.28")
    calls = []
    for hour in (9, 13, 18, 23, 0, 5, 6):                            # daytime and the evening: nothing installs
        assert _tick(h, base, calls, _at(hour))["skipped"] == "not-night"
    assert calls == []
    res, when = _quiet_night(h, base, calls)
    assert res["started"] is True and res["latest"] == "0.3.28"
    # 1 a.m. New York, after 20 quiet minutes: 06:20 UTC, whatever the box clock says
    assert datetime.fromtimestamp(when, NY).strftime("%H:%M") == "01:20"


def test_box_in_utc_uses_the_owners_zone_not_the_box_clock(tmp_path):
    h, _ = _box(tmp_path, zone="Asia/Tokyo")
    tokyo_2am = datetime(2026, 12, 16, 2, 0, tzinfo=ZoneInfo("Asia/Tokyo")).timestamp()   # 17:00 UTC the day before
    assert updates.in_night(h, tokyo_2am) is True
    assert updates.in_night(h, _at(2)) is False                      # 2 a.m. New York is 4 p.m. in Tokyo


def test_without_an_owner_zone_a_devices_zone_is_used(tmp_path):
    h, _ = _box(tmp_path, zone=None)
    assert updates.owner_zone(h)[1] == "box"
    updates.set_timezone("America/New_York", h)
    assert updates.owner_zone(h) == ("America/New_York", "device")
    assert updates.in_night(h, _at(2)) is True
    with pytest.raises(ValueError):
        updates.set_timezone("Not/AZone", h)
    (h / "settings.json").write_text(json.dumps({"clock": {"timezone": "Europe/Lisbon"}}))   # the owner's wins
    assert updates.owner_zone(h) == ("Europe/Lisbon", "owner")


def test_a_chat_restarts_the_quiet_wait_and_a_busy_night_waits_for_the_next(tmp_path):
    h, _ = _box(tmp_path)
    base, calls = _mirror(tmp_path, "0.3.26", latest="0.3.28"), []
    for i in range(24):                                               # a chat every 30 minutes all night
        _tick(h, base, calls, _at(1) + i * 600, busy=i % 3 == 0)
    assert calls == []
    res, when = _quiet_night(h, base, calls, start=_at(1, 0, day=17))   # the next quiet night
    assert res["started"] is True and when is not None


def test_work_the_update_would_stop_keeps_it_waiting(tmp_path, monkeypatch):
    h, _ = _box(tmp_path)
    real = updates.status
    monkeypatch.setattr(updates, "status", lambda *a, **k: {
        **real(*a, **k), "waiting_for": [{"kind": "job", "name": "Morning report", "stops_at": "service"}]})
    calls = []
    res, when = _quiet_night(h, _mirror(tmp_path, "0.3.26", latest="0.3.28"), calls)
    assert when is None and calls == [] and res["started"] is False


def test_overnight_stays_out_of_a_running_maintenance_run(tmp_path):
    h, _ = _box(tmp_path)
    fd = os.open(h / "maintenance.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        calls = []
        assert _tick(h, _mirror(tmp_path, "0.3.26", "0.3.28"), calls, _at(2))["skipped"] == "deferred"
        assert calls == []
    finally:
        os.close(fd)


def test_ask_me_installs_nothing_without_tonight(tmp_path):
    h, _ = _box(tmp_path, mode="ask")
    calls = []
    res, when = _quiet_night(h, _mirror(tmp_path, "0.3.26", latest="0.3.28"), calls)
    assert when is None and calls == [] and res["skipped"] == "ask"


def test_one_tonight_covers_the_day_and_installs_the_newest_release(tmp_path):
    h, _ = _box(tmp_path, mode="ask")
    updates.answer("tonight", h, now=_at(10))                         # tapped for 0.3.27 in the morning
    assert updates.night_status(h, _at(15))["tonight"] is True       # 0.3.28 comes out: still answered, no new ask
    calls = []
    res, when = _quiet_night(h, _mirror(tmp_path, "0.3.26", latest="0.3.29"), calls, start=_at(1, 0, day=17))
    assert res["started"] is True and res["latest"] == "0.3.29"      # the newest at install time
    assert updates.night_status(h, when + 60)["tonight"] is False    # used up: the next release asks again
    assert updates.mode(h) == "ask"


def test_tonight_tapped_during_the_night_is_for_this_night_and_expires_in_the_morning(tmp_path):
    h, _ = _box(tmp_path, mode="ask")
    updates.answer("tonight", h, now=_at(2))
    assert updates.night_status(h, _at(4, 50))["tonight"] is True
    assert updates.night_status(h, _at(6))["tonight"] is False       # the night is over: ask again


def test_later_asks_again_the_next_morning(tmp_path):
    h, _ = _box(tmp_path, mode="ask")
    updates.answer("later", h, now=_at(14))
    assert updates.night_status(h, _at(23))["later"] is True
    assert updates.night_status(h, _at(6, 0, day=17))["later"] is False
    with pytest.raises(ValueError):
        updates.answer("never", h)


def test_answers_and_zone_survive_a_mode_or_channel_change(tmp_path):
    h, ud = _box(tmp_path, mode="ask")
    updates.set_timezone("Europe/Paris", h)
    updates.answer("tonight", h)
    updates.set_channel("stable", h, ud, systemctl=False)
    s = json.loads((h / "updates.json").read_text())
    assert s["timezone"] == "Europe/Paris" and s["tonight"]["night"] and s["channel"] == "stable"


def test_maintenance_run_no_longer_installs_at_the_box_clock_hour(tmp_path, monkeypatch):
    h, _ = _box(tmp_path)
    monkeypatch.setattr(updates, "apply_if_auto", lambda *a, **k: pytest.fail("installed from the 02:00 run"))
    res = maintain.updates_step(h, True)
    assert res["state"] == "overnight" and "America/New_York" in res["note"]


def test_retired_tester_tick_removes_its_timer_and_installs_nothing(tmp_path):
    h, ud = _box(tmp_path)
    (ud / f"{updates.TESTER_UNIT}.timer").write_text("x")
    calls = []
    res = updates.tester_tick(h, _mirror(tmp_path, "0.3.26", "0.3.28"), _runner(calls), ud, systemctl=False)
    assert res["started"] is False and calls == [] and not (ud / f"{updates.TESTER_UNIT}.timer").exists()


def test_cli_night_tick(monkeypatch, capsys):
    monkeypatch.setattr(updates, "night_tick", lambda: {"started": False, "skipped": "not-night"})
    assert cli.main(["updates", "--night-tick"]) == 0
    assert json.loads(capsys.readouterr().out)["skipped"] == "not-night"


def test_a_mac_host_honours_tonight_through_its_check_and_apply(tmp_path, monkeypatch):
    """Wizard for Mac asks `wam updates --apply-if-auto --check` and then applies: Tonight counts there too."""
    h, _ = _box(tmp_path, mode="ask")
    monkeypatch.setattr(updates, "by_host", lambda: True)
    base, calls = _mirror(tmp_path, "0.3.26", latest="0.3.28"), []
    assert updates.apply_if_auto(h, base, _runner(calls), check=True) == {"mode": "ask", "started": False}
    updates.answer("tonight", h)
    res = updates.apply_if_auto(h, base, _runner(calls), check=True)
    assert res["due"] is True and res["tonight"] is True and calls == []
    assert updates.apply_if_auto(h, base, _runner(calls), anyway=True)["started"] is True
    assert updates.night_status(h)["tonight"] is False                      # used up
