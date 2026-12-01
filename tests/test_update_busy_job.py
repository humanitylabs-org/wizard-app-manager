"""#1218: an app update that met another job on the same app (Runtipi 4.12's AppJobService answers 409 "This app already
has an active job") was reported to the owner as "App updates need a look … Could not update Messenger: RuntipiError …
409 … no backup from this update to roll back to", filed as a bug, marked failed and sent down the rollback path, though
nothing had been changed and the update finished by itself minutes later.

Now the 409 is "busy": the update waits for that job to end and then asks again (or follows that job when it was an
update that already moved the app); only an app still busy after the update's wait is skipped as `busy` for the next
run, with no failed mark, rollback, bug report or notice."""
import io
import json
import urllib.error
import urllib.request

import pytest

from wam import app_updates as au
from wam import cli
from wam import runtipi as runtipi_mod
from wam.runtipi import Runtipi, RuntipiBusy, RuntipiError

URN = "messenger:wizardapps"
BUSY_BODY = (b'{"message":"This app already has an active job. Wait for it to finish or cancel it first.",'
             b'"error":"Conflict","statusCode":409}')


def _http_error(code, body):
    return urllib.error.HTTPError("http://rt/api/x", code, "x", {}, io.BytesIO(body))


@pytest.mark.parametrize("code, body, busy", [
    (409, BUSY_BODY, True),
    (409, b'{"message":"App already exists"}', False),   # other conflicts stay plain errors
    (500, BUSY_BODY, False),
])
def test_only_an_active_job_409_is_busy(monkeypatch, code, body, busy):
    def urlopen(req, timeout=60):
        raise _http_error(code, body)
    monkeypatch.setattr(runtipi_mod.urllib.request, "urlopen", urlopen)
    with pytest.raises(RuntipiError) as e:
        Runtipi("http://rt/api", "s" * 64).update(URN)
    assert isinstance(e.value, RuntipiBusy) is busy
    assert f"PATCH /app-lifecycle/{URN}/update -> {code}" in str(e.value)


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def _rt(*, other_for=4.0, other_ends="cancelled", busy_again=False, clock=None):
    """Another update job runs on the app for `other_for` seconds (clock time), then ends `other_ends`."""
    calls = {"sent": 0, "job_paths": [], "waits": 0}
    state = {"version": 424}
    clock = clock or Clock()

    def other():
        active = clock.t < other_for
        if not active and other_ends == "succeeded":
            state["version"] = 428
        return {"requestId": "other", "command": "update", "status": "cancelling" if active else other_ends,
                "phase": "backing_up" if active else "finished", "message": ""}

    class RT:
        def app(self, urn):
            other()
            return {"app": {"status": "running", "version": state["version"]}}

        def update(self, urn, perform_backup=True):
            calls["sent"] += 1
            if calls["sent"] == 1 or busy_again or clock.t < other_for:
                raise RuntipiBusy(f"PATCH /app-lifecycle/{urn}/update -> 409: {BUSY_BODY!r}")
            state["version"] = 428
            return {"requestId": "mine"}

        def req(self, method, path, body=None, timeout=60):
            calls["job_paths"].append(path)
            if path == f"/app-lifecycle/{URN}/job":
                return {"job": other()}
            if path.endswith("requestId=other"):
                return {"job": other()}
            if path.endswith("requestId=mine"):
                return {"job": {"requestId": "mine", "command": "update", "status": "succeeded", "phase": "finished",
                                "message": "App updated successfully"}}
            raise AssertionError(path)

        def wait_status(self, urn, want, timeout=900):
            calls["waits"] += 1
            return "running"

    return RT(), calls, clock, state


def test_request_update_waits_for_the_other_job_and_asks_again():
    rt, calls, clock, _ = _rt()
    req = cli.request_update(rt, URN, lambda: rt.update(URN), 424, 600, sleep=clock.sleep, clock=clock)
    assert req == {"requestId": "mine"} and calls["sent"] == 2
    assert clock.t >= 4   # it waited for the other job's end before asking again


def test_request_update_follows_another_update_that_already_moved_the_app():
    rt, calls, clock, _ = _rt(other_ends="succeeded")
    req = cli.request_update(rt, URN, lambda: rt.update(URN), 424, 600, sleep=clock.sleep, clock=clock)
    assert req == {"requestId": "other", "followed": True} and calls["sent"] == 1   # never asked twice


def test_request_update_still_busy_after_the_wait_is_busy():
    rt, calls, clock, _ = _rt(other_for=10_000)
    with pytest.raises(RuntipiBusy, match="still busy with another update job"):
        cli.request_update(rt, URN, lambda: rt.update(URN), 424, 120, sleep=clock.sleep, clock=clock)
    assert calls["sent"] == 1


def test_request_update_busy_again_after_the_job_ended_is_busy():
    rt, calls, clock, _ = _rt(busy_again=True)
    with pytest.raises(RuntipiBusy, match="still busy after waiting"):
        cli.request_update(rt, URN, lambda: rt.update(URN), 424, 600, sleep=clock.sleep, clock=clock)
    assert calls["sent"] == 2


def _update(tmp_path, monkeypatch, rt, clock):
    c = cli.Config()
    c.runtipi_root, c.home = tmp_path / "rt", tmp_path / "home"
    c.home.mkdir(exist_ok=True)
    monkeypatch.setattr(c, "runtipi", lambda: rt, raising=False)
    monkeypatch.setattr(cli.alongside, "load", lambda h: None)
    monkeypatch.setattr(cli, "host_access_risks", lambda *a, **k: [])
    monkeypatch.setattr(cli, "network_step", lambda *a, **k: {})
    monkeypatch.setattr(cli, "backfill_owner_login", lambda *a, **k: False)
    monkeypatch.setattr(cli, "keep_trusted_hosts", lambda *a, **k: None)
    monkeypatch.setattr(cli, "boundary_after_app", lambda *a, **k: None)
    monkeypatch.setattr(cli, "update_wait_s", lambda c: 600)
    monkeypatch.setattr(cli.time, "sleep", clock.sleep)
    real = cli.request_update
    monkeypatch.setattr(cli, "request_update", lambda *a, **k: real(*a, **k, sleep=clock.sleep, clock=clock))
    monkeypatch.setattr(cli.update_backups, "prune_app", lambda *a, **k: {"deleted": [], "errors": []})
    marked = []
    from wam import update_strand
    monkeypatch.setattr(update_strand, "mark", lambda *a, **k: marked.append(a))
    return c, marked


def test_app_update_waits_out_the_other_job_and_updates(tmp_path, monkeypatch):
    rt, calls, clock, _ = _rt()
    c, marked = _update(tmp_path, monkeypatch, rt, clock)
    out = cli._app_update(c, "messenger")
    assert out["status"] == "running" and out["version"] == 428 and not out.get("error")
    assert calls["sent"] == 2 and marked == []


def test_app_update_still_busy_never_marks_the_app_left_stopped(tmp_path, monkeypatch):
    rt, calls, clock, _ = _rt(other_for=10_000)
    c, marked = _update(tmp_path, monkeypatch, rt, clock)
    with pytest.raises(RuntipiBusy):
        cli._app_update(c, "messenger")
    assert marked == []   # nothing was stopped by this update (#730 would start it "again" otherwise)


# ---- the hourly / --apply run and the Store Update --------------------------------------------------------------

ROW = {"id": "messenger", "name": "Messenger", "from": 424, "to": 428, "to_version": "0.2.0-unified.16.161",
       "status": "running", "skip": None}


def _apply(tmp_path, monkeypatch, update):
    from wam import updates
    monkeypatch.setattr(updates, "installing", lambda home: False)
    monkeypatch.setattr(au, "candidates", lambda *a, **k: [dict(ROW)])
    monkeypatch.setattr(au, "_containers", lambda urn: ["running"])
    monkeypatch.setattr(au, "baseline", lambda *a, **k: True)
    monkeypatch.setattr(au, "reconcile_settings", lambda *a, **k: [])
    monkeypatch.setattr(cli, "app_update", lambda c, app_id, **k: update())
    monkeypatch.setattr(au, "verify", lambda *a, **k: (_ for _ in ()).throw(AssertionError("nothing to verify")))
    monkeypatch.setattr(au, "rollback", lambda *a, **k: (_ for _ in ()).throw(AssertionError("never rolled back")))
    monkeypatch.setattr(cli, "write_registry", lambda c, rt: None)
    sent, reported = [], []
    monkeypatch.setattr(au, "_notify", lambda c, *msg: sent.append(msg) or True)

    class C:
        home = tmp_path
        runtipi_root = tmp_path

        def runtipi(self):
            return type("Rt", (), {"installed": lambda self: [], "app": lambda self, urn: {}})()

    out = au.apply(C(), only=["messenger"], renames=lambda c, rt: [], moves=lambda *a, **k: [],
                   reporter=lambda c, rows, store: reported.extend(r["id"] for r in rows) or {})
    return out, sent, reported, json.loads((tmp_path / au.STATE).read_text())


def _busy():
    raise RuntipiBusy(f"Runtipi was still busy with another update job on {URN} after 61 min (cancelling, backing_up)")


def test_a_busy_app_is_skipped_for_the_next_run_with_no_failure_alert_or_rollback(tmp_path, monkeypatch):
    out, sent, reported, state = _apply(tmp_path, monkeypatch, _busy)
    assert out["failed"] == [] and out["rolled_back"] == [] and out["updated"] == []
    assert [(b["id"], b["skip"], b["reason"]) for b in out["busy"]] == [("messenger", "busy:job", au.BUSY_REASON)]
    assert sent == [] and reported == []                         # no "Could not update" notice, no bug report
    assert not state.get("failed") and state["last"]["busy"] == ["messenger"] and state["last"]["failed"] == []
    assert not au._blocks((state.get("failed") or {}).get("messenger"), 428)   # due again on the next run


def test_a_store_update_that_meets_a_busy_app_is_not_rolled_back_or_marked_failed(tmp_path, monkeypatch):
    class RT:
        def app(self, urn):
            return {"app": {"status": "running", "version": 424}}

    class C:
        home = tmp_path / "home"
        runtipi_root = tmp_path

        def runtipi(self):
            return RT()

    C.home.mkdir()
    monkeypatch.setattr(au, "rollback", lambda *a, **k: (_ for _ in ()).throw(AssertionError("never rolled back")))
    out = au.store_update(C(), "messenger", _busy, containers=lambda urn: ["running"], probe=lambda *a: True,
                          endpoint=lambda *a: None, sleep=lambda s: None)
    assert out["busy"] is True and out["version"] == 424 and "busy with another job" in out["error"]
    assert au.failed_recently(C.home, "messenger", 428) is None
