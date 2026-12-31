"""wizard-os#1948: one owner time zone, given to every app."""
import json
import subprocess
from types import SimpleNamespace

import pytest

from wam import app_rename, gateway_keys, owner_clock as oc, updates
from wam.gateway_keys import RuntipiFiles

NOW, BKK, NYC = 1_800_000_000.0, "Asia/Bangkok", "America/New_York"


@pytest.fixture
def box(tmp_path, monkeypatch):
    b = SimpleNamespace(home=tmp_path / "home", root=tmp_path / "runtipi", calls=0)
    store = b.root / "app-data/wizardapps"
    b.settings = store / "wizard-agent-service/data/wizard-os/settings.json"
    b.settings.parent.mkdir(parents=True)
    b.home.mkdir()
    b.apps = {a: store / a / "wizard" for a in ("wizard-calendar", "morning-report")}
    for folder in b.apps.values():
        folder.mkdir(parents=True)
    b.install = lambda *ids: (b.home / "apps.json").write_text(json.dumps(
        {"apps": [{"id": i, "urn": f"{i}:wizardapps"} for i in ids]}))
    b.install(*b.apps, "gone")
    b.c = SimpleNamespace(home=b.home, runtipi_root=b.root)

    def in_container(script, *args, stdin=None, timeout=0):
        b.calls += 1
        there = [a.replace("/app-data", str(b.root / "app-data"), 1) if a.startswith("/app-data") else a for a in args]
        return subprocess.run(["sh", "-c", script, "_", *there], input=stdin, capture_output=True)

    monkeypatch.setattr(app_rename, "_sh", in_container)
    monkeypatch.setattr(gateway_keys, "RuntipiFiles", RuntipiFiles)
    b.set = lambda zone, **more: b.settings.write_text(json.dumps({"schema": 1, "clock": {"timezone": zone}, **more}))
    b.zones = lambda: {a: json.loads((f / oc.FILE).read_text())["time_zone"] for a, f in b.apps.items()}
    oc._given.clear()
    return b


def calendar_env(b, zone, folder="user-config"):
    d = b.root / folder / "wizardapps/wizard-calendar"
    d.mkdir(parents=True, exist_ok=True)
    (d / "app.env").write_text(f"APP_PORT=8799\nCALENDAR_TIMEZONE={zone}\n")


def test_every_app_and_wam_itself_follow_the_owners_zone(box):
    box.set(BKK, owner_clock={"source": "owner"})
    assert oc.share(box.c, NOW)
    assert box.zones() == {"wizard-calendar": BKK, "morning-report": BKK}
    assert (box.apps["morning-report"] / oc.FILE).stat().st_mode & 0o777 == 0o644
    assert not oc.share(box.c, NOW + 30)
    box.set(NYC, owner_clock={"source": "owner"})
    assert oc.share(box.c, NOW + 60)
    assert box.zones() == {"wizard-calendar": NYC, "morning-report": NYC}
    assert updates.owner_zone(box.home) == (NYC, "owner")
    assert not (box.root / "app-data/wizardapps/gone").exists()


def test_an_app_installed_later_gets_it_and_a_lost_file_comes_back(box):
    box.install("wizard-calendar")
    box.set(NYC)
    oc.share(box.c, NOW)
    assert not (box.apps["morning-report"] / oc.FILE).exists()
    box.install(*box.apps)
    (box.apps["wizard-calendar"] / oc.FILE).unlink()
    assert oc.share(box.c, NOW + 30)
    assert set(box.zones().values()) == {NYC}


@pytest.mark.parametrize("folder", ["user-config", "app-data"])
def test_a_zone_set_by_hand_for_calendar_is_taken_over_once(box, folder):
    box.set(BKK, kept=1)
    calendar_env(box, NYC, folder)
    oc.share(box.c, NOW)
    doc = json.loads(box.settings.read_text())
    assert doc == {"schema": 1, "clock": {"timezone": NYC}, "kept": 1,
                   "owner_clock": {"source": "calendar", "before": BKK}}
    assert set(box.zones().values()) == {NYC}
    box.set("Europe/Lisbon", owner_clock={"source": "owner"})      # his own later choice stays
    oc.share(box.c, NOW + 30)
    assert set(box.zones().values()) == {"Europe/Lisbon"}


def test_calendars_default_is_no_choice(box):
    box.set(BKK)
    calendar_env(box, "UTC")
    oc.share(box.c, NOW)
    assert set(box.zones().values()) == {BKK}
    assert "owner_clock" not in json.loads(box.settings.read_text())


def test_without_a_choice_the_devices_zone_counts_and_without_any_nothing_is_written(box):
    assert not oc.share(box.c, NOW)
    assert not box.settings.exists() and not (box.home / oc.FILE).exists()
    updates.set_timezone(NYC, box.home)
    assert oc.share(box.c, NOW + 30)
    assert json.loads(box.settings.read_text())["owner_clock"] == {"source": "device", "before": ""}
    assert set(box.zones().values()) == {NYC}


def test_unreadable_settings_are_never_replaced(box):
    box.settings.write_text("{broken")
    calendar_env(box, NYC)
    with pytest.raises(ValueError):
        oc.share(box.c, NOW)
    assert box.settings.read_text() == "{broken"
