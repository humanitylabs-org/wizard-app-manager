"""wizard-os#1672: Automatic installs overnight (checks every 30 minutes, 1-5 a.m.) in the owner's own timezone on
every channel, For testers included, only when nothing is running and Wizard has been quiet (no message or use) for
30 minutes; the half-hourly For testers timer (#1247) is gone. Ask me installs nothing by itself except the night the
owner answered Tonight, and that one answer covers every release that comes out before the night: the night installs
the newest one. Its prompt shows at most once a day, for the newest release; Skip skips that release. Off never
checks or asks."""
import fcntl
import json
import os
import subprocess
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from wam import cli, maintain, updates, work

NY = ZoneInfo("America/New_York")


@pytest.fixture(autouse=True)
def _no_cache(monkeypatch):
    updates._latest.clear()
    monkeypatch.setattr(updates, "by_host", lambda: False)
    monkeypatch.setattr(work, "hermes_home", lambda home=None: None)   # never this machine's own Hermes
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
    """Ticks every 30 minutes from `start` through the night (8 checks: 1:00 ... 4:30) until one starts the update."""
    for i in range(8):
        res = _tick(h, base, calls, start + i * 1800)
        if res.get("started"):
            return res, start + i * 1800
    return res, None


def _touch(p, at):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.touch()
    os.utime(p, (at, at))


def test_testers_get_the_overnight_timer_and_no_half_hourly_one(tmp_path, monkeypatch):
    h, ud = _box(tmp_path)
    (ud / f"{updates.TESTER_UNIT}.timer").write_text("[Timer]\nOnCalendar=*-*-* *:05,35\n")   # from an older box
    (ud / f"{updates.UNIT}.timer").write_text("[Timer]\nOnCalendar=*-*-* 03:30\n")            # the box-clock 03:30
    assert updates.ensure_timer(h, ud, systemctl=False) == {"mode": "auto", "timer": True}
    assert not (ud / f"{updates.TESTER_UNIT}.timer").exists() and not (ud / f"{updates.UNIT}.timer").exists()
    t = (ud / f"{updates.NIGHT_UNIT}.timer").read_text()
    assert "OnCalendar=*-*-* *:00/30" in t
    assert "updates --night-tick" in (ud / f"{updates.NIGHT_UNIT}.service").read_text()
    st = updates.status(h, _mirror(tmp_path, "0.3.26", latest="0.3.28"))
    assert st["auto_installs"] == "tonight"                         # For testers too: never "soon"
    assert st["night"] == {"from": 1, "to": 5, "zone": "America/New_York", "zone_source": "owner",
                           "quiet_minutes": 30, "check_minutes": 30, "tonight": False, "skip": None,
                           "asked_today": False, "later": False}
    assert st["prompt"] == {"show": False, "version": "0.3.28"}       # Automatic never prompts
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
    # 1 a.m. New York (06:00 UTC), whatever the box clock says: nothing ran or was used all evening
    assert datetime.fromtimestamp(when, NY).strftime("%H:%M") == "01:00"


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


def test_a_busy_night_waits_for_the_next(tmp_path):
    h, _ = _box(tmp_path)
    base, calls = _mirror(tmp_path, "0.3.26", latest="0.3.28"), []
    for i in range(8):                                                # a reply running at every check all night
        assert _tick(h, base, calls, _at(1) + i * 1800, busy=True)["skipped"] == "busy"
    assert calls == []
    res, when = _quiet_night(h, base, calls, start=_at(1, 0, day=17))   # the next quiet night
    assert res["started"] is True and when == _at(1, 0, day=17)


def test_a_reply_that_just_finished_waits_30_quiet_minutes(tmp_path, monkeypatch):
    """Nothing running is not enough: a reply that finished at 00:50 (owner still reading) waits until 1:30."""
    h, _ = _box(tmp_path)
    hermes = tmp_path / "hermes"
    monkeypatch.setattr(work, "hermes_home", lambda home=None: hermes)
    _touch(hermes / "state.db", _at(0, 10))
    (hermes / "state.db-wal").write_text("frames")                      # an empty one is no write (work._wrote)
    _touch(hermes / "state.db-wal", _at(0, 50))                         # the last message / reply was written then
    base, calls = _mirror(tmp_path, "0.3.26", latest="0.3.28"), []
    r = _tick(h, base, calls, _at(1))
    assert r["skipped"] == "quiet-wait" and calls == []
    res, when = _quiet_night(h, base, calls, start=_at(1, 30))
    assert res["started"] is True and datetime.fromtimestamp(when, NY).strftime("%H:%M") == "01:30"


def test_using_an_app_or_a_busy_check_counts_as_not_quiet(tmp_path):
    h, _ = _box(tmp_path)
    base, calls = _mirror(tmp_path, "0.3.26", latest="0.3.28"), []
    _touch(h / "owner-activity" / "wizard-notes", _at(1, 20))          # the owner opened Notes at 1:20
    assert _tick(h, base, calls, _at(1, 30))["skipped"] == "quiet-wait"
    assert _tick(h, base, calls, _at(2), busy=True)["skipped"] == "busy"   # a job at 2:00
    assert _tick(h, base, calls, _at(2, 15))["skipped"] == "quiet-wait"    # still within 30 min of that run
    assert _tick(h, base, calls, _at(2, 30))["started"] is True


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


def test_skip_skips_this_release_and_the_next_one_asks_again(tmp_path):
    h, _ = _box(tmp_path, mode="ask")
    updates.answer("skip", h, now=_at(14), version="0.3.28")
    assert updates.prompt_status(h, "0.3.28", True, _at(15))["show"] is False
    assert updates.prompt_status(h, "0.3.28", True, _at(9, 0, day=17))["show"] is False   # skipped stays skipped
    assert updates.prompt_status(h, "0.3.29", True, _at(9, 0, day=17)) == {"show": True, "version": "0.3.29"}
    updates.answer("later", h, now=_at(10, 0, day=18), version="0.3.29")   # an older shell's Later is Skip
    assert json.loads((h / "updates.json").read_text())["skip"]["version"] == "0.3.29"
    with pytest.raises(ValueError):
        updates.answer("never", h)


def test_ask_me_prompts_at_most_once_a_day_for_the_newest_release(tmp_path):
    h, _ = _box(tmp_path, mode="ask")
    assert updates.prompt_status(h, "0.3.27", True, _at(9)) == {"show": True, "version": "0.3.27"}
    updates.answer("apply", h, now=_at(9, 5))                         # Install now uses up today's prompt
    for v in ("0.3.28", "0.3.29", "0.3.30"):                            # more releases the same day: no prompt
        assert updates.prompt_status(h, v, True, _at(18))["show"] is False
    assert updates.prompt_status(h, "0.3.30", True, _at(7, 0, day=17)) == {"show": True, "version": "0.3.30"}
    assert updates.prompt_status(h, None, False, _at(7, 0, day=17))["show"] is False      # up to date


def test_off_never_checks_installs_or_asks_but_check_for_updates_works(tmp_path, monkeypatch):
    h, ud = _box(tmp_path, mode="off")
    base = _mirror(tmp_path, "0.3.26", latest="0.3.28")
    fetched = []
    real = updates.urllib.request.urlopen
    monkeypatch.setattr(updates.urllib.request, "urlopen", lambda url, **k: (
        str(url).rsplit("/", 1)[-1] in ("stable", "latest") and fetched.append(url)) or real(url, **k))   # pointers
    st = updates.status(h, base)
    assert st["mode"] == "off" and st["latest"] is None and st["update_available"] is False
    assert st["prompt"]["show"] is False and fetched == []            # never checks by itself
    calls = []
    res, when = _quiet_night(h, base, calls)
    assert when is None and calls == [] and res["skipped"] == "off" and fetched == []
    assert updates.apply_if_auto(h, base, _runner(calls))["started"] is False and calls == []
    assert maintain.updates_step(h, True)["state"] == "off"
    st = updates.check(h, base)                                       # the owner's Check for updates
    assert st["latest"] == "0.3.28" and st["update_available"] is True and st["prompt"]["show"] is False
    n = len(fetched)
    assert n > 0 and updates.status(h, base)["latest"] == "0.3.28" and len(fetched) == n   # remembered, not refetched
    assert updates.apply(h, base, _runner(calls))["started"] is True  # Install now still works by hand
    assert (ud / f"{updates.NIGHT_UNIT}.timer").exists()


def test_cli_and_route_take_off_and_skip(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("WIZARD_OS_HOME", str(tmp_path / "wos"))
    monkeypatch.setattr(updates, "ensure_timer", lambda *a, **k: {})
    assert cli.main(["updates", "--off"]) == 0
    assert updates.mode() == "off" and json.loads(capsys.readouterr().out)["mode"] == "off"
