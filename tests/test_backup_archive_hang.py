"""#1567: an app's backup archive must not keep the app stopped when the `docker run` client hangs.

On a box the client streamed the whole tar, its container exited, and the client never exited (SIGTERM ignored):
the app stayed stopped for 9 hours and the backup never finished. Here a `docker` wrapper on PATH runs the fake
docker (tests/backup_fakes.py) and then hangs the same way, or stops a stream halfway and hangs."""
import io
import json
import sys
import tarfile
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from backup_fakes import make_fresh, make_source, write_tools  # noqa: E402
from wam.backup import appdata, capture, crypto, fmt, keys as keylib, restore, schedule  # noqa: E402

HANG = '''#!{py}
import os, signal, subprocess, sys, time
a = sys.argv[1:]
hit = a and a[0] == "run" and "tar" in a and any(os.environ["HANG_APP"] in x for x in a)
if hit and os.environ.get("HANG_MODE") == "mid":      # half a stream, then nothing, never exits
    data = subprocess.run([{real!r}] + a, stdout=subprocess.PIPE).stdout
    sys.stdout.buffer.write(data[:1024]); sys.stdout.flush()
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    while True:
        time.sleep(3600)
r = subprocess.run([{real!r}] + a)
if hit:                                               # the whole stream passed, the client never exits
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    while True:
        time.sleep(3600)
sys.exit(r.returncode)
'''


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    for k, v in {"HOME": tmp_path / "proc-home", "WIZARD_OS_HOME": tmp_path / "proc-home/.wizard-os",
                 "RUNTIPI_ROOT": tmp_path / "proc-home/runtipi", "HERMES_HOME": tmp_path / "proc-home/.hermes",
                 "TMPDIR": tmp_path}.items():
        monkeypatch.setenv(k, str(v))
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    for k in ("WIZARD_BACKUP_KEY", "WIZARD_BACKUP_PASSPHRASE"):
        monkeypatch.delenv(k, raising=False)


@pytest.fixture
def world(tmp_path):
    tools = write_tools(tmp_path / "tools")
    old = make_source(tmp_path, tools)
    key = crypto.new_recovery_key()
    keylib.store_key(old.home, key)
    hang = tmp_path / "hang"
    hang.mkdir()
    (hang / "docker").write_text(HANG.format(py=sys.executable, real=str(tools["bin"] / "docker")))
    (hang / "docker").chmod(0o755)
    old.env["PATH"] = f"{hang}:{old.env['PATH']}"
    old.env["HANG_APP"] = "notes-app"
    starts = []
    real_start = old.rt.start

    def start(urn):
        starts.append((urn, time.monotonic()))
        return real_start(urn)
    old.rt.start = start
    yield {"tmp": tmp_path, "tools": tools, "old": old, "key": key, "starts": starts}
    import subprocess   # no hung wrapper outlives the test
    subprocess.run(["pkill", "-9", "-f", str(hang / "docker")], capture_output=True)


def _contents(path: Path, key: bytes) -> dict[str, bytes]:
    with open(path, "rb") as f:
        r = fmt.open_reader(f, fmt.Keys([key]))
        data = r.read()
        r.drain()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as t:
        return {m.name: (t.extractfile(m).read() if m.isreg() else None) for m in t}


def _archive(world, **kw):
    old = world["old"]
    out = world["tmp"] / "notes.tar.gz"
    return out, old.box().appdata.archive("wizardapps", "notes-app", out, volumes=[], **kw)


def test_a_client_that_never_exits_after_a_complete_stream_is_stopped_and_the_archive_kept(world, monkeypatch):
    monkeypatch.setattr(appdata, "CLIENT_EXIT_WAIT", 2.0)
    read = []
    t0 = time.monotonic()
    out, rep = _archive(world, on_read=lambda: read.append(time.monotonic()))
    took = time.monotonic() - t0
    assert took < 20, took
    assert read and read[0] - t0 < took - 1.5       # the app could start again before the client was given up on
    assert rep["notes"] and "did not exit" in rep["notes"][0] and "archive is complete" in rep["notes"][0]
    with tarfile.open(out, "r:gz") as t:
        names = t.getnames()
    assert "app-data/data/notes.db" in names
    calls = [c["argv"] for c in world["old"].tool_calls() if c["tool"] == "docker"]
    run = next(a for a in calls if a[0] == "run" and "tar" in a)
    name = run[run.index("--name") + 1]
    assert name.startswith("wam-archive-") and ["rm", "-f", name] in calls


def test_a_stream_that_stops_halfway_runs_out_of_its_budget(world, monkeypatch):
    world["old"].env["HANG_MODE"] = "mid"
    read = []
    t0 = time.monotonic()
    with pytest.raises(appdata.ArchiveTimeout, match="longer than"):
        _archive(world, budget=2.0, on_read=lambda: read.append(1))
    assert time.monotonic() - t0 < 20
    assert not read                                  # a cut stream is never taken for the app's data
    assert not list(world["tmp"].glob("notes.tar.gz*"))
    calls = [c["argv"] for c in world["old"].tool_calls() if c["tool"] == "docker"]
    run = next(a for a in calls if a[0] == "run" and "tar" in a)
    assert ["rm", "-f", run[run.index("--name") + 1]] in calls


def test_a_normal_archive_keeps_its_socket_semantics_and_no_notes(world):
    world["old"].env["HANG_APP"] = "no-such-app"
    read = []
    out, rep = _archive(world, budget=60.0, on_read=lambda: read.append(1))
    assert read == [1] and rep["notes"] == []


def test_export_starts_the_app_before_the_hung_client_is_given_up_and_finishes(world, monkeypatch):
    monkeypatch.setattr(appdata, "CLIENT_EXIT_WAIT", 3.0)
    out = world["tmp"] / "out" / "b.wizardbackup"
    out.parent.mkdir()
    res = capture.export(world["old"].box(), out)
    assert res["ok"] and res["archive_timeouts"] == [] and res["apps_without_data"] == []
    assert world["old"].rt.app("notes-app:wizardapps")["app"]["status"] == "running"
    assert [u for u, _ in world["starts"]] == ["notes-app:wizardapps"]
    assert any(n == "apps/notes-app/data.tar.gz" for n in _contents(out, world["key"]))


def test_an_app_past_its_stop_budget_is_started_again_and_the_backup_goes_on(world, monkeypatch, tmp_path):
    world["old"].env["HANG_MODE"] = "mid"
    monkeypatch.setattr(capture, "STOP_BUDGET_FLOOR", 3.0)
    out = world["tmp"] / "out" / "b.wizardbackup"
    out.parent.mkdir()
    t0 = time.monotonic()
    res = capture.export(world["old"].box(), out)
    assert time.monotonic() - t0 < 60
    assert res["ok"]
    assert world["old"].rt.app("notes-app:wizardapps")["app"]["status"] == "running"
    (t,) = res["archive_timeouts"]
    assert t["app"] == "notes-app" and "took longer than 1 min" in t["reason"] and "started again" in t["reason"]
    assert res["apps_without_data"] == [t["reason"]]
    c = _contents(out, world["key"])
    assert "apps/notes-app/data.tar.gz" not in c and "apps/files-app/data.tar.gz" in c   # the other apps went on
    assert json.loads(c["apps/notes-app/data-missing.json"])["reason"] == t["reason"]
    # a restore never presents it as restored data
    m = json.loads(c["manifest.json"])
    stage = tmp_path / "stage"
    (stage / "apps/notes-app").mkdir(parents=True)
    (stage / "apps/notes-app/data-missing.json").write_bytes(c["apps/notes-app/data-missing.json"])
    fresh = restore.plan(make_fresh(tmp_path, world["tools"]).box(), m, stage=stage)
    assert "notes-app" in fresh["install"]
    assert any("notes-app: the backup has no data for it; it is installed empty" in w and "took longer" in w
               for w in fresh["warnings"])
    here = restore.plan(world["old"].box(), m, stage=stage)
    assert "notes-app" not in here["replace"]


def test_stop_budget_is_two_minutes_per_gb_with_a_30_minute_floor():
    assert capture.stop_budget(0) == 1800
    assert capture.stop_budget(15_000_000_000) == 1800
    assert capture.stop_budget(30_000_000_000) == 3600


def test_the_backup_unit_has_a_time_limit_and_old_units_are_rewritten(tmp_path):
    u = schedule.unit_texts({"every": "daily", "at": "03:30"}, "%h/.local/bin/wam")["wizard-backup.service"]
    assert "TimeoutStartSec=6h" in u and "KillMode=control-group" in u and "infinity" not in u
    from wam.backup.box import Box
    calls = []
    bx = Box(home=tmp_path / "h/.wizard-os", runtipi_root=tmp_path / "rt",
             env={"HOME": str(tmp_path / "h"), "PATH": "/usr/bin:/bin", "WAM_BACKUP_TEST": "1"},
             systemctl=lambda a: calls.append(a) or True)
    cfg = {"every": "daily", "at": "03:30"}
    assert schedule.refresh_units(bx, cfg) is False          # no schedule set up: nothing written
    d = schedule.unit_dir(bx)
    d.mkdir(parents=True)
    (d / "wizard-backup.service").write_text(u.replace("TimeoutStartSec=6h\nKillMode=control-group\n",
                                                       "TimeoutStartSec=infinity\n"))
    assert schedule.refresh_units(bx, cfg) is True and calls == [["daemon-reload"]]
    assert (d / "wizard-backup.service").read_text() == u
    assert schedule.refresh_units(bx, cfg) is False


def test_the_owner_is_told_when_an_app_was_left_out():
    class B:
        def registry_rows(self):
            return {"wizard-podcasts": {"name": "Podcasts"}}
    sent = []
    assert schedule.tell_timeouts(B(), {"archive_timeouts": []}, lambda t, m: sent.append(m)) == "nothing"
    st = {"archive_timeouts": [{"app": "wizard-podcasts", "minutes": 30, "reason": "x"}]}
    assert schedule.tell_timeouts(B(), st, lambda t, m: sent.append((t, m)) or True) == "told"
    (title, msg), = sent
    assert title == schedule.TIMEOUT_TITLE and "Podcasts" in msg and "started again" in msg


def test_restore_reads_the_marker_into_the_manifest_every_later_step_uses(tmp_path, monkeypatch):
    """apply() and its Agent Service provider mappings read the journal's manifest, not plan()'s records (Codex P1)."""
    from types import SimpleNamespace
    stage = tmp_path / "r/stage"
    (stage / "apps/wizard-agent-service").mkdir(parents=True)
    (stage / "apps/wizard-agent-service/data-missing.json").write_text(json.dumps({"reason": "ran out of time"}))
    r = SimpleNamespace(root=tmp_path / "r", journal={"manifest": {"format": 1, "apps": [
        {"id": "wizard-agent-service", "urn": "wizard-agent-service:wizardapps", "data": "archive"},
        {"id": "notes-app", "urn": "notes-app:wizardapps", "data": "archive"}]}})
    seen = {}

    def plan(box, m, stage=None, probe=True):
        seen["m"] = m
        raise RuntimeError("stop here")
    monkeypatch.setattr(restore, "check_can_import", lambda box: None)
    monkeypatch.setattr(restore, "plan", plan)
    monkeypatch.setattr(restore, "discard", lambda r: None)
    box = make_fresh(tmp_path, write_tools(tmp_path / "tools")).box()
    with pytest.raises(RuntimeError, match="stop here"):
        restore.import_bundle(box, tmp_path / "x", None, stager=lambda: (r, {}))
    apps = {a["id"]: a for a in r.journal["manifest"]["apps"]}
    assert seen["m"] is r.journal["manifest"]
    assert apps["wizard-agent-service"]["data"] == "missing"
    assert apps["wizard-agent-service"]["data_missing"] == "ran out of time"
    assert apps["notes-app"]["data"] == "archive"
    assert "missing" not in restore.DATA_KINDS        # so apply() maps and restores nothing for it


def test_apps_sharing_a_timed_out_apps_volume_are_named_in_the_warnings():
    declared = {"a-app": ["shared_v", "own_v"], "b-app": ["shared_v"], "c-app": ["other_v"]}
    w = capture._shared_volume_warnings("a-app", ["shared_v", "own_v"], declared)
    assert w == ["b-app: its volume shared_v is not in this backup (it is shared with a-app, whose backup ran out "
                 "of time)"]
