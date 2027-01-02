"""wizard-messenger#509: an automatic Messenger update failed because one image layer's download from the registry
timed out on the box's connection (`failed to copy: read tcp ...:443: read: connection timed out`). Runtipi pulls the
new images before it backs up or stops anything, so nothing had changed, yet the App Manager tried once, marked the
version failed for 7 days, filed a bug against the app and told the owner to ask their Wizard.

Now a dropped download is asked again once; if it still drops, the next hourly run tries again, no bug is filed and no
notice goes out; downloads that keep dropping for a day count as a normal failure again."""
import json
import time

from wam import app_updates as au
from wam import cli

BOX_MSG = ("facebook Pulling matrix Pulling call-auth Skipped - Image is already being pulled by translation unified "
           "Pulling 40596deb2acd Downloading [> ] 39.66kB/84.52MB failed to copy: read tcp "
           "[2001:db8::1]:36108->[2606:50c0:8000::154]:443: read: connection timed out")


def test_download_dropped_knows_network_drops_mid_pull_only():
    assert cli.download_dropped(BOX_MSG)
    for msg in ('Error response from daemon: Get "https://ghcr.io/v2/": net/http: TLS handshake timeout while pulling',
                "unified Pulling ... unexpected EOF",
                "failed to resolve manifest: dial tcp: lookup ghcr.io: no such host",
                "Downloading 12MB/80MB read: connection reset by peer",
                # real `docker compose pull` against a registry that accepts and never answers (Docker 29)
                'unified Error failed to resolve reference "127.0.0.1:50509/messenger:1": failed to do request: Head '
                '"https://127.0.0.1:50509/v2/messenger/manifests/1": net/http: timeout awaiting response headers'):
        assert cli.download_dropped(msg), msg
    for msg in ("Failed to copy app data for backup",                       # #971: a backup problem, not a download
                "pull access denied for ghcr.io/x/y, repository does not exist",   # a real problem with the release
                "manifest unknown",
                "connect ECONNREFUSED [::1]:5672 while pulling",             # #53: the queue, a retry won't help
                "network wizard-link-messenger--notifications not found",
                # Runtipi could not put the previous files back (Codex P2): never a harmless drop
                BOX_MSG + ". Recovery failed; the previous app files are retained at /data/tmp/x. After recovering "
                "the app, remove this directory manually.",
                "", None):
        assert not cli.download_dropped(msg), msg


# #2018: what Docker 28 and 29 really say when the registry can't be reached (each made with a real `compose pull`)
V2 = 'Error response from daemon: Get "https://registry-1.docker.io/v2/": '
REFUSED_MSG = f"movies Pulling {V2}dial tcp 192.0.2.7:443: connect: connection refused"


def test_a_registry_that_cannot_be_reached_is_a_dropped_download():
    for msg in (REFUSED_MSG,
                f"movies Pulling {V2}dial tcp 192.0.2.7:443: connect: no route to host",
                f"movies Pulling {V2}EOF",
                f"movies Pulling {V2}http: server gave HTTP response to HTTPS client",
                # the address answers, but not as the registry: the box's own web server, a hotel's sign-in page
                f"movies Pulling {V2}tls: failed to verify certificate: x509: certificate is valid for tipi.local, "
                "*.tipi.local, not registry-1.docker.io",
                "error pulling image configuration: download failed after attempts=6: dial tcp [2001:db8::1]:443: "
                "connect: connection refused",
                "a Pulling toomanyrequests: You have reached your unauthenticated pull rate limit"):
        assert cli.download_dropped(msg), msg
    for msg in ('movies Pulling Head "https://ghcr.io/v2/humanitylabs-org/x/manifests/1": denied',
                'movies Pulling Head "https://ghcr.io/v2/humanitylabs-org/x/manifests/1": unauthorized',
                "manifest for python:nope not found: manifest unknown: manifest unknown",
                "pulling: dial tcp [::1]:5672: connect: connection refused",   # #53: Runtipi's queue
                "pulling: dial tcp 127.0.0.1:5672: connect: connection refused"):
        assert not cli.download_dropped(msg), msg


# wizard-tinfoil#53: the box could not download Tinfoil's new source from GitHub for a moment and the mirror (default
# apps only) had no copy; the fork's error (curator-mirrors.ts SOURCE_DOWNLOAD_FAILED) is a dropped download too.
SOURCE_MSG = ("the new version's source could not be downloaded from GitHub (humanitylabs-org/wizard-tinfoil "
              "231158ec2f85: fatal: unable to access 'https://github.com/humanitylabs-org/wizard-tinfoil/': Failed to "
              "connect to github.com port 443 after 3 ms: Couldn't connect to server); no copy on the WizardOS mirror "
              "either (curator bundle unavailable)")


def test_a_source_download_that_failed_is_a_dropped_download():
    assert cli.download_dropped(SOURCE_MSG)
    assert not cli.download_dropped("curator bundle unavailable")   # older fork images keep the old, vague message
    assert not cli.download_dropped(SOURCE_MSG + ". Recovery failed; the previous app files are retained")


class Clock:
    def __init__(self):
        self.slept = []

    def __call__(self, s):
        self.slept.append(s)


def _rt(fail_times, message=BOX_MSG, after_fail="running"):
    calls = {"update": 0, "backup": []}

    class RT:
        def app(self, urn):
            status = after_fail if 0 < calls["update"] <= fail_times else "running"
            return {"app": {"status": status, "version": 408 if calls["update"] > fail_times else 406}}

        def update(self, urn, perform_backup=True):
            calls["update"] += 1
            calls["backup"].append(perform_backup)
            return {"requestId": f"req-{calls['update']}"}

        def req(self, method, path, body=None, timeout=60):
            assert f"requestId=req-{calls['update']}" in path
            if calls["update"] <= fail_times:
                return {"job": {"status": "failed", "phase": "finished", "message": message}}
            return {"job": {"status": "succeeded", "phase": "finished", "message": "App updated successfully"}}

        def wait_status(self, urn, want, timeout=900):
            return after_fail if calls["update"] <= fail_times else "running"

        def start(self, urn):
            calls["start"] = calls.get("start", 0) + 1
            if after_fail == "running":
                raise AssertionError("a kept, running app is never started again")

    return RT(), calls


def _update(tmp_path, monkeypatch, rt):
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
    sleep = Clock()
    monkeypatch.setattr(cli.time, "sleep", sleep)
    monkeypatch.setattr(cli.update_backups, "prune_app", lambda *a, **k: {"deleted": [], "errors": []})
    return cli._app_update(c, "messenger", backup=True), sleep


def test_a_dropped_download_is_asked_again_once_and_then_updates(tmp_path, monkeypatch):
    rt, calls = _rt(1)
    out, sleep = _update(tmp_path, monkeypatch, rt)
    assert calls["update"] == 2 and calls["backup"] == [True, True]
    assert cli.DOWNLOAD_RETRY_DELAY in sleep.slept
    assert out["status"] == "running" and out["version"] == 408
    assert not out.get("error") and "job" not in out and not out.get("download_dropped")


def test_a_download_that_drops_twice_is_reported_as_a_dropped_download(tmp_path, monkeypatch):
    rt, calls = _rt(5)
    out, _ = _update(tmp_path, monkeypatch, rt)
    assert calls["update"] == 2   # once more, never a loop
    assert out["download_dropped"] is True and out["version"] == 406
    assert out["error"].startswith("Runtipi did not update messenger: downloading the new version dropped twice (")
    assert out["error"].endswith("; the installed version was kept")


def test_a_source_download_that_failed_twice_is_a_dropped_download(tmp_path, monkeypatch):
    # wizard-tinfoil#53: retried once now and, as `download_dropped`, next hour by apply (no week-long hold, no report)
    rt, calls = _rt(5, message=SOURCE_MSG)
    out, _ = _update(tmp_path, monkeypatch, rt)
    assert calls["update"] == 2 and out["download_dropped"] is True and out["version"] == 406
    assert "source could not be downloaded from GitHub" in out["error"]

def test_a_drop_that_left_the_app_stopped_is_not_asked_again(tmp_path, monkeypatch):
    # Runtipi's recovery failed and it recorded the app `stopped` (Codex P2): no retry, not a harmless drop
    rt, calls = _rt(5, after_fail="stopped")
    out, sleep = _update(tmp_path, monkeypatch, rt)
    assert calls["update"] == 1 and cli.DOWNLOAD_RETRY_DELAY not in sleep.slept
    assert "download_dropped" not in out


def test_other_failed_jobs_are_not_asked_again(tmp_path, monkeypatch):
    rt, calls = _rt(5, message="Failed to copy app data for backup")
    out, sleep = _update(tmp_path, monkeypatch, rt)
    assert calls["update"] == 1 and cli.DOWNLOAD_RETRY_DELAY not in sleep.slept
    assert "download_dropped" not in out
    assert out["error"] == ("Runtipi did not update messenger: Failed to copy app data for backup; "
                            "the installed version was kept")


# ---- the hourly app-updates run ----------------------------------------------------------------------------------

ROW = {"id": "messenger", "name": "Messenger", "from": 406, "to": 408, "to_version": "0.2.0-unified.16.151",
       "status": "running", "skip": None}


def _apply(tmp_path, monkeypatch, res, state=None):
    from wam import updates
    if state is not None:
        (tmp_path / au.STATE).write_text(json.dumps(state))
    monkeypatch.setattr(updates, "installing", lambda home: False)
    monkeypatch.setattr(au, "candidates", lambda *a, **k: [dict(ROW)])
    monkeypatch.setattr(au, "_containers", lambda urn: ["running"])
    monkeypatch.setattr(au, "baseline", lambda *a, **k: True)
    monkeypatch.setattr(au, "reconcile_settings", lambda *a, **k: [])
    monkeypatch.setattr(cli, "app_update", lambda c, app_id, **k: dict(res))
    monkeypatch.setattr(au, "verify", lambda c, rt, urn, app_id, res, before: res.get("error"))
    monkeypatch.setattr(au, "rollback", lambda *a, **k: 1 / 0)   # nothing changed: nothing is ever restored
    monkeypatch.setattr(cli, "write_registry", lambda c, rt: None)
    sent, seen = [], []
    monkeypatch.setattr(au, "_notify", lambda c, *msg: sent.append(msg))

    class C:
        home = tmp_path
        runtipi_root = tmp_path

        def runtipi(self):
            return type("Rt", (), {"installed": lambda self: [], "app": lambda self, urn: {}})()

    def reporter(c, rows, store):
        seen.extend(r["id"] for r in rows)
        return {}
    out = au.apply(C(), renames=lambda c, rt: [], reporter=reporter, moves=lambda *a, **k: [])
    return out, sent, seen, au._failed(tmp_path)


DROPPED = {"version": 406, "status": "running", "download_dropped": True,
           "error": "Runtipi did not update messenger: downloading the new version dropped twice (...); "
                    "the installed version was kept"}


def test_a_dropped_download_is_tried_again_next_hour_without_a_bug_or_a_notice(tmp_path, monkeypatch):
    out, sent, seen, failed = _apply(tmp_path, monkeypatch, DROPPED)
    assert [r["id"] for r in out["retrying"]] == ["messenger"] and out["failed"] == [] and out["rolled_back"] == []
    assert seen == [] and sent == []   # no bug filed, no "Ask your Wizard" notice
    rec = failed["messenger"]
    assert rec["download"] is True and rec["to"] == 408 and rec["since"] == rec["at"]
    assert au._blocks(rec, 408)                                   # not the same run again right away
    assert not au._blocks(rec, 408, now=rec["at"] + 50 * 60)      # the next hourly run tries again
    assert au.failed_recently(tmp_path, "messenger", 408) == rec
    assert au._blocks({**rec, "download": False}, 408, now=rec["at"] + 50 * 60)   # a failed check still waits


def test_downloads_that_keep_dropping_for_a_day_are_a_normal_failure(tmp_path, monkeypatch):
    now = int(time.time())
    first = {"failed": {"messenger": {"to": 408, "at": now - 3600, "reason": "x", "download": True,
                                      "since": now - 3 * 3600}}}
    out, sent, seen, failed = _apply(tmp_path, monkeypatch, DROPPED, state=first)
    assert out.get("retrying") and failed["messenger"]["since"] == now - 3 * 3600   # still counting from the first
    late = {"failed": {"messenger": {**first["failed"]["messenger"], "since": now - au.DOWNLOAD_GIVE_UP_SECONDS - 1}}}
    out, sent, seen, failed = _apply(tmp_path, monkeypatch, DROPPED, state=late)
    assert not out.get("retrying") and [f["id"] for f in out["failed"]] == ["messenger"]
    assert seen == ["messenger"] and "Could not update Messenger" in sent[0][1]
    assert "download" not in failed["messenger"] and au._blocks(failed["messenger"], 408, now=now + 86400)


def test_a_dropped_download_never_holds_back_a_store_update(tmp_path):
    recipe = tmp_path / "repos" / "wizardapps" / "apps" / "messenger"
    recipe.mkdir(parents=True)
    (recipe / "config.json").write_text(json.dumps({"tipi_version": 408, "version": "0.2.0-unified.16.151"}))
    rec = au.download_record(None, 408, "dropped")
    (tmp_path / au.STATE).write_text(json.dumps({"failed": {"messenger": rec}}))

    class C:
        home = tmp_path
        runtipi_root = tmp_path
    assert au.store_refusal(C(), "messenger") is None
    (tmp_path / au.STATE).write_text(json.dumps({"failed": {"messenger": {**rec, "download": False}}}))
    assert "failed its check" in au.store_refusal(C(), "messenger")
    assert au.download_record({**rec, "since": rec["since"] - au.DOWNLOAD_GIVE_UP_SECONDS}, 408, "again") is None
    assert au.download_record({**rec, "to": 407}, 408, "x")["since"] >= rec["since"]   # another version starts over


def test_a_store_update_with_no_registry_runs_again_on_the_next_tap(tmp_path, monkeypatch):
    # #2018: the real chain, Runtipi's job message -> app_update -> store_update's record -> the next tap's refusal
    for top, tipi in (("repos", 408), ("apps", 406)):
        d = tmp_path / "rt" / top / "wizardapps" / ("apps/messenger" if top == "repos" else "messenger")
        d.mkdir(parents=True)
        (d / "config.json").write_text(json.dumps({"tipi_version": tipi, "version": f"0.2.{tipi}"}))

    class C:
        home = tmp_path / "home"
        runtipi_root = tmp_path / "rt"

    def tap(message, since=None):
        rt, _ = _rt(5, message=message)
        C.runtipi = lambda self: rt
        if since:
            au._write_failed(C.home, {}, {"messenger": {**au._failed(C.home)["messenger"], "since": since}})
        return au.store_update(C(), "messenger", lambda: _update(tmp_path, monkeypatch, rt)[0], sleep=lambda s: None,
                               containers=lambda urn: ["running"], probe=lambda *a, **k: True,
                               endpoint=lambda *a, **k: None, roll=lambda *a, **k: 1 / 0)
    C.home.mkdir()
    assert "connection refused" in tap(REFUSED_MSG)["error"]
    assert au._failed(C.home)["messenger"]["download"] is True and au.store_refusal(C(), "messenger") is None
    # a day of failed downloads: the hourly run waits like for any failure, the owner's tap still tries
    tap(REFUSED_MSG, since=int(time.time()) - au.DOWNLOAD_GIVE_UP_SECONDS - 1)
    rec = au._failed(C.home)["messenger"]
    assert "download" not in rec and au._blocks(rec, 408, now=time.time() + 86400)
    assert au.store_refusal(C(), "messenger") is None
    # the registry answers that the image is not there: that is the release, held back as before
    tap("messenger Pulling manifest unknown")
    assert "failed its check" in au.store_refusal(C(), "messenger")


def test_the_notice_mentions_a_retry_only_next_to_other_news():
    assert au._summary([], [], [], [], retrying=[ROW]) is None
    done = [{**ROW, "to_version": "1.0"}]
    _, msg, _ = au._summary(done, [], [], [], retrying=[{**ROW, "id": "photos", "name": "Photos"}])
    assert "Updated Messenger (1.0)." in msg and "The download of Photos dropped; it is tried again within the hour." in msg
