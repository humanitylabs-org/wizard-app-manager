"""#1215: the hourly timer updates an app the owner is using, and never updates the same app twice within the hour.

James (4 Dec): updates may run while he uses an app; only their minutes of downtime were the problem, so an app the
owner edge saw in use (<wizard-os>/owner-activity/<app>) is not held back. An app updated less than an hour ago waits,
so the next run takes the newest version. An owner's own Update now (a run by id, or the queue) is never held back.
"""
import os
import time

import pytest

from wam import app_updates as au

DAY = 1_800_000_000.0 - (1_800_000_000 % 86400)   # a midnight, UTC
WORKDAY = DAY + 8 * 3600                             # 08:00


@pytest.fixture(autouse=True)
def utc(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.delenv("TZ")
    time.tzset()


def _box(tmp_path, monkeypatch, clock):
    from wam import cli, updates
    monkeypatch.setattr(updates, "installing", lambda home: False)
    monkeypatch.setattr(au, "candidates", lambda *a, **k: [
        {"id": "messenger", "name": "Messenger", "from": 1, "to": 2, "to_version": "0.2", "status": "running",
         "skip": None},
        {"id": "money", "name": "Money", "from": 4, "to": 5, "to_version": "0.5", "status": "running", "skip": None}])
    monkeypatch.setattr(au, "_containers", lambda urn: ["running"])
    monkeypatch.setattr(au, "baseline", lambda *a, **k: True)
    monkeypatch.setattr(au, "settle_record", lambda c, rt, urn, app_id, res, before, **k: res)
    monkeypatch.setattr(au, "verify", lambda *a, **k: None)
    monkeypatch.setattr(au, "_notify", lambda *a, **k: True)
    monkeypatch.setattr(cli, "write_registry", lambda c, rt: None)
    updated = []
    monkeypatch.setattr(cli, "app_update", lambda c, app_id, **k: updated.append(app_id) or
                        {"version": 2, "status": "running"})
    monkeypatch.setattr(au.time, "time", lambda: clock[0])

    class C:
        home = tmp_path
        runtipi_root = tmp_path

        def runtipi(self):
            return type("Rt", (), {"installed": lambda self: []})()
    return C(), updated


def _used(home, app_id, at):
    d = home / "owner-activity"
    d.mkdir(exist_ok=True)
    (d / app_id).touch()
    os.utime(d / app_id, (at, at))


def _timer(c):
    return au.apply_if_auto(c, is_busy=lambda: False)


def test_the_timer_updates_an_app_the_owner_is_using(tmp_path, monkeypatch):
    clock = [WORKDAY]
    c, updated = _box(tmp_path, monkeypatch, clock)
    _used(tmp_path, "messenger", WORKDAY - 60)          # Messenger open a minute ago, mid-workday
    out = _timer(c)
    assert sorted(updated) == ["messenger", "money"]
    assert out["skipped"] == []


def test_an_app_updated_within_the_hour_waits_and_then_takes_the_newest(tmp_path, monkeypatch):
    clock = [WORKDAY]
    c, updated = _box(tmp_path, monkeypatch, clock)
    _timer(c)
    assert sorted(updated) == ["messenger", "money"]
    assert set(au._state(tmp_path)["updated_at"]) == {"messenger", "money"}
    clock[0] += 18 * 60                                  # the publisher ships again 18 minutes later
    out = _timer(c)
    assert sorted(updated) == ["messenger", "money"]     # nothing stopped a second time
    assert {r["id"]: r["skip"] for r in out["skipped"]} == {"messenger": "recent", "money": "recent"}
    clock[0] += 45 * 60                                  # over an hour since: one update to the newest version
    _timer(c)
    assert sorted(updated) == ["messenger", "messenger", "money", "money"]


def test_update_now_by_the_owner_is_never_held_back(tmp_path, monkeypatch):
    clock = [WORKDAY]
    c, updated = _box(tmp_path, monkeypatch, clock)
    _used(tmp_path, "messenger", WORKDAY - 5)
    au._note_updated(tmp_path, ["messenger"], now=WORKDAY - 60)
    out = au.apply(c, only=["messenger"], renames=lambda c, rt: [], moves=lambda *a, **k: [])
    assert updated == ["messenger"] and [r["id"] for r in out["updated"]] == ["messenger"]


def test_wait_reason_only_waits_for_a_recent_update(tmp_path):
    assert au.wait_reason(tmp_path, "messenger", now=WORKDAY) is None
    _used(tmp_path, "messenger", WORKDAY - 5)
    assert au.wait_reason(tmp_path, "messenger", now=WORKDAY) is None
    au._note_updated(tmp_path, ["messenger"], now=WORKDAY - 60)
    assert au.wait_reason(tmp_path, "messenger", now=WORKDAY) == "recent"
    assert au.wait_reason(tmp_path, "messenger", now=WORKDAY - 60 + au.REPEAT_SECONDS) is None
