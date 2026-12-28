"""wizard-app-manager#1887: caches go and the owner is told before the disk fills; his own files always stay.

The shell scripts run for real on a scratch box; only Docker, the disk's fullness and Notifications are stand-ins.
"""
import contextlib
import json
import os
import subprocess
import time
from types import SimpleNamespace

import pytest

from wam import agent_link, app_rename, disk_space as ds, feature_switches, gateway_keys, maintain
from wam.backup import schedule
from wam.gateway_keys import RuntipiFiles

NOW = 1_800_000_000.0
OLD = time.time() - 3 * 86400


def put(path, kb=1100, at=OLD):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * kb * 1024)
    for p in (path, *path.parents):
        if p.name == "owner":
            break
        os.utime(p, (at, at))
    return path


@pytest.fixture
def box(tmp_path, monkeypatch):
    user = tmp_path / "owner"
    b = SimpleNamespace(user=user, home=user / ".wizard-os", root=user / "runtipi", percent=50, on=True, sent=[],
                        takes=True, commands="", slept=[], container_down=False)
    b.data = b.root / "app-data"
    b.service = b.data / "wizardapps/wizard-agent-service/data/wizard-os"
    b.service.mkdir(parents=True)
    b.home.mkdir()
    (b.home / "apps.json").write_text(json.dumps({"apps": [{"id": "messenger", "name": "Messenger"}]}))
    b.c = SimpleNamespace(home=b.home, runtipi_root=b.root)
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.setattr(feature_switches, "state", lambda tid, home=None: b.on)
    places = {"/app-data": str(b.data), "/data": str(b.root)}      # the runtipi container's mounts

    def in_container(script, *args, stdin=None, timeout=0):
        if b.container_down:
            return subprocess.CompletedProcess([], 1, b"", b"no such container")
        there = [next((v + a[len(k):] for k, v in places.items() if a.startswith(k)), a) for a in args]
        p = subprocess.run(["sh", "-c", script, "_", *there], input=stdin, capture_output=True)
        for k, v in places.items():
            p.stdout = p.stdout.replace(v.encode(), k.encode())
        return p

    monkeypatch.setattr(app_rename, "app_data_dir", lambda: "/app-data")
    monkeypatch.setattr(app_rename, "_sh", in_container)
    monkeypatch.setattr(gateway_keys, "RuntipiFiles", RuntipiFiles)
    monkeypatch.setattr(ds, "_commands", lambda: b.commands)
    monkeypatch.setattr(agent_link, "_docker", lambda: ["false"])
    monkeypatch.setattr(ds, "_clear_docker", lambda *a: iter(()))
    dev = os.stat(user).st_dev
    monkeypatch.setattr(ds, "fullest", lambda c: (
        {"percent": b.percent, "total_bytes": 100 * ds.GB, "used_bytes": b.percent * ds.GB,
         "free_bytes": (100 - b.percent) * ds.GB}, dev))

    def notify(c, title, text, priority):
        b.sent.append((title, text, priority))
        return b.takes

    b.check = lambda now=NOW, **k: ds.check(b.c, now=now, notify=notify, sleep=b.slept.append, **k)
    return b


def caches(b):
    agent = b.data / "wizardapps/hermes-agent/data"
    helper = b.data / "wizardapps/wizard-agent-service/data/wizard-os/agents/a1/home/home"
    return [put(b.user / ".cache/uv/archive/a"), put(b.user / ".npm/_cacache/b"), put(agent / "home/.cache/uv/c"),
            put(helper / ".npm/_cacache/d"), put(b.user / ".config/chrome/BrowserMetrics/BrowserMetrics-1.pma"),
            put(b.data / "wizardapps/browser/data/BrowserMetrics/BrowserMetrics-2.pma"),
            put(b.home / "backup-work/export-abc/agent.zip")]


def owned(b):
    return [put(b.root / "media/holiday.mp4", 9000), put(b.user / "big.iso"), put(b.user / ".cache/other/x"),
            put(b.user / ".npm/_npx/tool"), put(b.data / "wizardapps/messenger/data/.cache/uv/mine"),
            put(b.data / "wizardapps/messenger/data/db", 5000), put(b.home / "restores/undo/x"),
            put(b.home / "backup-work/kept/x")]


def test_past_the_threshold_caches_go_the_owners_files_stay_and_one_notice_names_them(box):
    gone, kept = caches(box), owned(box)
    box.percent = 80
    out = box.check()
    assert not [p for p in gone if p.exists()] and all(p.exists() for p in kept)
    (title, text, priority), = box.sent
    assert title == "Your Wizard's disk is filling up: 80%" and priority == "default"
    for words in ("Files › holiday.mp4", "Messenger (app data)", "Your own files were not touched."):
        assert words in text
    assert {r["name"] for r in out["cleaned"]["cleared"]} == {
        "uv cache", "npm cache", "agents' uv cache", "agents' npm cache", "old browser metrics",
        "old backup work folders"}
    for again in (300, 7 * 3600, 3 * 86400):
        box.check(NOW + again)
    assert len(box.sent) == 1


def test_below_the_threshold_nothing_is_cleared_or_said(box):
    kept = caches(box)
    box.check()
    assert all(p.exists() for p in kept) and box.sent == []


def test_the_agents_reading_follows_a_big_change_and_is_not_measured_every_time(box, monkeypatch):
    measured = []
    monkeypatch.setattr(ds, "folders", lambda c, disk, dev: measured.append(disk["percent"]) or [])
    for i, box.percent in enumerate((50, 51, 60, 61, 40)):
        box.check(NOW + i * 300)
        assert json.loads((box.home / "disk-space.json").read_text())["percent"] == box.percent
    assert measured == [50, 60, 40]


def test_off_touches_nothing_and_takes_the_reading_away(box):
    kept, share = caches(box), box.service / "disk-space.json"
    box.check()
    assert json.loads(share.read_text())["percent"] == 50
    assert {p.stat().st_mode & 0o777 for p in (share, *box.home.glob("disk-space*.json"))} == {0o600}
    box.percent, box.on = 95, None                       # the switch can't be read: change nothing at all
    assert box.check()["state"] == "unknown" and share.exists()
    box.on = False
    assert box.check(force=True) == {"state": "off"}
    assert all(p.exists() for p in kept) and box.sent == [] and not list(box.home.glob("disk-space*"))
    assert not share.exists()


def test_each_band_tells_once_and_counts_again_only_after_a_real_drop(box):
    heard = []
    for i, box.percent in enumerate((76, 91, 89, 91, 80, 92, 72, 76, 60, 77)):
        n = len(box.sent)
        box.check(NOW + i * 300)
        heard.append(len(box.sent) - n)
    assert heard == [1, 1, 0, 0, 0, 1, 0, 0, 0, 1]
    assert box.sent[1][0] == "Your Wizard's disk is almost full: 91%" and box.sent[1][2] == "high"


def test_a_notice_that_did_not_arrive_is_sent_again_word_for_word_and_nothing_else_is_done(box, monkeypatch):
    put(box.user / ".cache/uv/a")
    real = ds.clean
    def clean(*a):                                       # the clearing brings the disk below the threshold
        done, box.percent = real(*a), 60
        return done
    monkeypatch.setattr(ds, "clean", clean)
    box.percent, box.takes = 80, False
    box.check()
    later = put(box.user / ".cache/uv/new")
    (box.home / "disk-space.json").unlink()              # the agents' reading is output only
    monkeypatch.setattr(ds, "notice", None)
    monkeypatch.setattr(ds, "clean", None)
    box.takes = True
    box.check(NOW + 300)
    assert box.sent[0] == box.sent[1] and box.sent[1][0] == "Your Wizard's disk was 80% full, now 60%"
    box.check(NOW + 600)
    assert len(box.sent) == 2 and later.exists()


@pytest.mark.parametrize("percent, after, title", [
    (60, 300, None), (82, 300, "filling up: 82%"), (88, ds.NOTICE_KEEP_S, "filling up: 88%")])
def test_a_notice_that_never_arrived_and_is_no_longer_true_is_written_anew(box, percent, after, title):
    box.percent, box.takes = 88, False
    box.check()
    box.percent, box.takes = percent, True
    box.check(NOW + after)
    assert [s[0] for s in box.sent[1:]] == ([f"Your Wizard's disk is {title}"] if title else [])


def test_while_no_notice_gets_through_the_folders_are_not_measured_every_time(box, monkeypatch):
    measured = []
    monkeypatch.setattr(ds, "folders", lambda c, disk, dev: measured.append(1) or [])
    box.percent, box.takes = 80, False
    for i in range(6):
        box.check(NOW + i * 300)
    assert len(box.sent) == 6 and len(measured) == 1


def test_a_disk_too_slow_to_measure_still_gets_its_warning(box, monkeypatch):
    def slow(*a):
        raise subprocess.TimeoutExpired("du", 1)
    monkeypatch.setattr(ds, "folders", slow)
    box.percent = 80
    box.check()
    box.check(NOW + 300)
    assert len(box.sent) == 1 and "Biggest" not in box.sent[0][1]


@pytest.mark.parametrize("earlier", [False, True])
def test_a_disk_too_full_to_write_on_still_warns_the_same_way_and_only_once(box, monkeypatch, earlier):
    if earlier:                                          # else the switch was turned on when it was already full
        box.check(NOW - 300)

    def full(*a):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(ds, "_write", full)
    box.percent, box.takes = 100, False
    assert box.check()["state"] == "ok" and box.check(NOW + 300)["notified"] is False
    box.takes = True
    for i in range(2, 5):
        box.check(NOW + i * 300)
    assert len(box.sent) == 3 and len(set(box.sent)) == 1 and box.sent[0][2] == "high"
    box.on = False                                       # what is only in memory goes too
    box.check()
    assert not list(box.home.glob("disk-space*")) and not ds._records.get(box.home / "disk-space-state.json")


def test_what_another_wam_process_told_is_not_told_again(box):
    box.check(NOW - 300)
    mine = dict(ds._records)
    box.percent = 80
    box.check()                                          # `wam disk space --check` in a terminal
    ds._records.update(mine)                             # the watch still remembers the time before
    box.check(NOW + 300)
    assert len(box.sent) == 1


def test_a_backup_can_start_between_the_steps_and_during_the_waits(box, monkeypatch):
    written = put(box.user / ".cache/uv/a", at=time.time())
    agent = put(box.data / "wizardapps/hermes-agent/data/home/.cache/uv/c")
    box.percent, held = 80, []

    def sleep(seconds):
        lock = schedule.lock(box.c)
        lock.__enter__()                                 # refused if the clearing still held it
        held.append(lock)
    ds.check(box.c, now=NOW, notify=lambda c, title, text, priority: box.sent.append(text) or True, sleep=sleep)
    held[0].__exit__(None, None, None)
    assert len(held) == 1 and written.exists() and agent.exists()
    assert "tool caches (an update or backup started)" in box.sent[0]


def test_what_could_not_be_looked_at_is_said(box):
    box.percent, box.container_down = 80, True
    box.check()
    assert "tool caches (could not be checked)" in box.sent[0][1]
    assert "old browser metrics (could not be checked)" in box.sent[0][1]


def test_the_command_says_what_this_run_did_not_an_earlier_one(box, capsys):
    put(box.user / ".cache/uv/a")
    box.percent = 80
    ds.command(box.c, True, False)
    assert "uv cache" in capsys.readouterr().out.split("Cleared", 1)[1]
    with maintain._lease(box.home):
        ds.command(box.c, True, False)
    out = capsys.readouterr().out
    assert "Cleared" not in out and "Nothing was cleared: an update, a backup or a restore is running." in out
    box.percent = 50
    ds.command(box.c, True, False)
    assert "Nothing to do" in capsys.readouterr().out


def test_a_cache_in_use_stays_and_is_named(box):
    uv = put(box.user / ".cache/uv/a")
    fresh = put(box.user / ".npm/_cacache/b", at=time.time())
    agent = put(box.data / "wizardapps/hermes-agent/data/home/.cache/uv/c")
    box.commands, box.percent = "/opt/data/home/.cache/uv/archive-v0/x/bin/python\nserver", 80
    box.check()
    assert not uv.exists() and agent.exists() and fresh.exists()
    assert "npm cache (in use)" in box.sent[0][1] and "agents' uv cache (in use)" in box.sent[0][1]
    assert len(box.slept) == ds.SETTLE_WAITS


def test_a_link_an_agent_made_never_leads_the_clearing_elsewhere(box):
    real = put(box.data / "wizardapps/messenger/data/uv/precious")
    home = box.data / "wizardapps/hermes-agent/data/home"
    home.mkdir(parents=True)
    (home / ".cache").symlink_to(real.parent.parent)
    box.percent = 80
    box.check()
    assert real.exists()


@pytest.mark.parametrize("lock", ["update", "backup"])
def test_while_the_box_is_busy_nothing_is_cleared_but_the_warning_still_comes(box, lock):
    cache = put(box.user / ".cache/uv/a")
    box.percent = 92
    with maintain._lease(box.home) if lock == "update" else schedule.lock(box.c):
        assert box.check()["state"] == "busy" and box.sent == []
        box.check(NOW + ds.BUSY_WAIT_S)
        assert "nothing was cleared yet" in box.sent[0][1] and cache.exists()
    box.check(NOW + ds.BUSY_WAIT_S + 300)
    assert not cache.exists() and len(box.sent) == 1


def test_a_spike_that_passes_while_the_box_is_busy_says_nothing(box):
    box.percent = 80
    with maintain._lease(box.home):
        box.check()
        box.percent = 60
        box.check(NOW + 2 * ds.BUSY_WAIT_S)
    assert box.sent == []


def test_without_a_view_of_every_program_no_cache_is_called_unused(tmp_path):
    (tmp_path / "7").mkdir()
    (tmp_path / "7/cmdline").write_bytes(b"uvx\0tool")
    with pytest.raises(RuntimeError):
        ds._commands(tmp_path)
    (tmp_path / "1").mkdir()
    (tmp_path / "1/cmdline").write_bytes(b"sh\0-c\0ls /root/.cache/uv/ && true")
    assert ds._commands(tmp_path).split() == ["-c", "sh", "tool", "uvx"]


def test_only_older_versions_of_an_apps_own_image_count_as_old():
    def image(n, repo="ghcr.io/org/app", tagged="2026-01-01T00:00:00Z", **more):
        return {"Id": f"sha256:{n}", "RepoDigests": [f"{repo}@sha256:{n}d"], "Metadata": {"LastTagTime": tagged},
                **more}
    rows = [image("used"), image("old"), image("named"), image("recent", tagged="2027-01-14T00:00:00Z"),
            image("other", repo="ghcr.io/me/mine"),
            image("tagged", RepoTags=["my-build:1"]), {**image("built"), "RepoDigests": []},
            image("nodate", tagged="0001-01-01T00:00:00Z", Created="2027-01-12T00:00:00Z")]
    assert [i["Id"] for i in ds.old_images(rows, {"sha256:used"}, "image: x@sha256:namedd", NOW)] == ["sha256:old"]


def test_an_old_image_goes_only_when_the_registry_still_has_it(monkeypatch, tmp_path):
    calls = []

    def run(argv, **k):
        a, out, rc = argv[1:], "", 0
        calls.append(a)
        if a[:2] == ["system", "df"]:
            out = '{"Type":"Build Cache","Size":"0B"}'
        elif a[0] == "ps":
            out = "c1"
        elif a[:2] == ["image", "ls"]:
            out = "i1 i2 i3"
        elif a[0] == "inspect":
            out = "i1"
        elif a[:2] == ["image", "rm"]:
            rc = 1                                       # Docker's answer when the tag took the digest along
        elif a == ["image", "inspect", "i2"]:
            rc = 1
        elif a[:2] == ["image", "inspect"]:
            out = json.dumps([{"Id": i, "RepoDigests": [f"ghcr.io/o/a@sha256:{i}"], "Created": "2020-01-01T00:00:00Z",
                               "Size": 5} for i in ("i1", "i2", "i3")])
        elif a[:2] == ["manifest", "inspect"]:
            rc = int(a[2].endswith("i3"))
        return subprocess.CompletedProcess(argv, rc, out, "")

    monkeypatch.setattr(ds.subprocess, "run", run)
    monkeypatch.setattr(agent_link, "_docker", lambda: ["docker"])
    rep = ds.Report()
    monkeypatch.setattr(ds, "_quiet_box", lambda c: contextlib.nullcontext(True))
    assert ds._drive(None, ds._clear_docker(tmp_path, tmp_path, rep, NOW))
    assert [a for a in calls if a[:2] == ["image", "rm"]] == [["image", "rm", "ghcr.io/o/a@sha256:i2"]]
    assert rep.cleared == {"old app versions": 5}
