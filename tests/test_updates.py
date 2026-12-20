"""Owner-chosen updates (wam/updates.py): check vs stable, Ask me (default) / Automatic, apply = installer rerun."""
import io
import json
import subprocess
import time

import pytest

from wam import updates


@pytest.fixture(autouse=True)
def _no_cache():
    updates._latest.clear()
    yield
    updates._latest.clear()



def _base(tmp_path, stable, promoted=True):
    d = tmp_path / "rel"; d.mkdir(exist_ok=True)
    (d / "stable").write_text(stable + "\n")
    if promoted:                                   # Automatic installs only a stable release with a promotion record
        (d / "promotions").mkdir(exist_ok=True)
        (d / "promotions" / f"{stable}.json").write_text(json.dumps({
            "version": stable, "latest_since": "2026-10-01T00:00:00Z", "promoted_at": "2026-10-05T00:00:00Z",
            "upgrade_test": {"from": "0.0.1", "to": stable, "passed": True, "evidence": "https://example.test/run"}}))
    return d.as_uri()


def _pin(h, rel):
    h.mkdir(exist_ok=True)
    (h / "release.json").write_text(json.dumps({"release": rel, "status": "pinned"}))


def _ok_runner(calls):
    return lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", "")


def test_status_compares_installed_release_with_stable(tmp_path):
    h = tmp_path / "wos"
    _pin(h, "0.3.8")
    assert updates.status(h, _base(tmp_path, "0.3.8"))["update_available"] is False
    _pin(h, "0.3.10")
    updates._latest.clear()
    assert updates.status(h, _base(tmp_path, "0.3.9"))["update_available"] is False   # numeric, not string order
    updates._latest.clear()
    st = updates.status(h, _base(tmp_path, "0.4.0"))
    assert st["update_available"] is True and st["unpinned"] is False and st["installed"] == "0.3.10"
    off = updates.status(h, (tmp_path / "missing").as_uri())
    assert off["checked"] is False and off["update_available"] is False


def test_unpinned_box_never_reports_or_applies_an_update_unless_forced(tmp_path):
    """Archimedes blocker: no release.json = updated by hand. Neither Update nor Automatic moves it to stable."""
    h = tmp_path / "wos"; h.mkdir()
    base = _base(tmp_path, "0.3.16")
    st = updates.status(h, base)
    assert st["unpinned"] is True and st["update_available"] is False and st["installed"] is None
    (h / "release.json").write_text(json.dumps({"status": "unpinned", "reason": "WAM_REF=main"}))   # get.sh's record
    assert updates.status(h, base)["unpinned"] is True
    calls = []
    res = updates.apply(h, base, _ok_runner(calls))
    assert res["started"] is False and "unpinned" in res["error"] and calls == []
    assert updates.apply_if_auto(h, base, _ok_runner(calls), is_busy=lambda: False)["started"] is False
    assert calls == []
    assert updates.apply(h, base, _ok_runner(calls), force=True)["started"] is True and len(calls) == 1


def test_follows_main_is_reported_only_for_an_unpinned_box_whose_job_reported_in_recently(tmp_path):
    """wizard-ux#2296: Settings says "Follows main automatically" instead of showing update controls that do nothing."""
    h = tmp_path / "wos"; h.mkdir()
    base = _base(tmp_path, "0.3.16")
    st = updates.status(h, base)
    assert st["unpinned"] is True and st["follows_main"] is None          # nothing reports in: updated by hand
    now = time.time()
    (h / "follow-main.json").write_text(json.dumps({"ref": "main", "at": now - 3600}))
    assert updates.status(h, base)["follows_main"] == {"ref": "main", "at": int(now - 3600)}
    iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 7200))
    (h / "follow-main.json").write_text(json.dumps({"at": iso}))
    assert updates.follows_main(h, now)["ref"] == "main"
    (h / "follow-main.json").write_text(json.dumps({"ref": "main", "at": now - 4 * 86400}))   # stopped reporting
    assert updates.status(h, base)["follows_main"] is None
    for bad in ('{"at": true}', '{"at": "soon"}', '{"at": NaN}', '{"at": Infinity}', '[]', 'not json'):
        (h / "follow-main.json").write_text(bad)
        assert updates.follows_main(h, now) is None
    (h / "follow-main.json").write_text(json.dumps({"ref": "main", "at": now}))
    _pin(h, "0.3.15")                                                       # a pinned box never follows main
    st = updates.status(h, base)
    assert st["unpinned"] is False and st["follows_main"] is None and updates.follows_main(h) is None


def test_latest_is_cached_about_ten_minutes(tmp_path, monkeypatch):
    clock = [1000.0]
    hits = []
    real = updates.urllib.request.urlopen
    monkeypatch.setattr(updates.urllib.request, "urlopen",
                        lambda url, timeout: hits.append(url) or real(url, timeout=timeout))
    base = _base(tmp_path, "0.3.16")
    now = lambda: clock[0]
    assert updates.latest(base, now=now) == "0.3.16"
    (tmp_path / "rel" / "stable").write_text("0.3.17\n")
    clock[0] += 599
    assert updates.latest(base, now=now) == "0.3.16" and len(hits) == 1             # served from the cache
    assert updates.latest(base, now=now, fresh=True) == "0.3.17" and len(hits) == 2  # apply/timer read it fresh
    clock[0] += 601
    assert updates.latest(base, now=now) == "0.3.17" and len(hits) == 3
    missing = (tmp_path / "nope").as_uri()
    assert updates.latest(missing, now=now) is None
    clock[0] += 61
    updates.latest(missing, now=now)
    assert len(hits) == 5                                                            # a miss retries after a minute


def test_mode_defaults_to_ask_me_and_an_explicit_automatic_is_kept(tmp_path):
    h, ud = tmp_path / "wos", tmp_path / "units"
    st = updates.status(h, _base(tmp_path, "0.3.16"))
    assert updates.mode(h) == "ask" and st["mode"] == "ask" and st["chosen"] is False
    # A box whose owner never chose gets only the overnight check (it acts on Automatic or Tonight, wizard-os#1672),
    # and the installer records no choice for the owner.
    assert updates.ensure_timer(h, ud, systemctl=False) == {"mode": "ask", "timer": True}
    assert not (h / "updates.json").exists() and sorted(p.name for p in ud.iterdir()) == [
        "wizard-os-update-night.service", "wizard-os-update-night.timer"]
    # A timer left by the old Automatic default does nothing for an owner who never chose.
    assert updates.apply_if_auto(h, _base(tmp_path, "0.3.17"), runner=lambda *a, **k: pytest.fail("ran"), is_busy=lambda: False).get("started") is not True
    updates.set_mode("auto", h, ud, systemctl=False)
    assert updates.mode(h) == "auto" and (ud / "wizard-os-update-night.timer").is_file()
    assert not (ud / "wizard-os-update.timer").exists()     # the box-clock 03:30 timer is gone (wizard-os#1672)
    # An installer rerun after the owner chose Automatic keeps Automatic and its timer.
    assert updates.ensure_timer(h, ud, systemctl=False) == {"mode": "auto", "timer": True}
    assert updates.status(h, _base(tmp_path, "0.3.16"))["chosen"] is True
    updates.set_mode("ask", h, ud, systemctl=False)
    assert updates.mode(h) == "ask" and (ud / "wizard-os-update-night.timer").is_file()
    with pytest.raises(SystemExit):
        updates.set_mode("sometimes", h, ud, systemctl=False)
    (h / "updates.json").write_text("{not json")
    assert updates.mode(h) == "ask"


def test_a_box_that_always_automatic_moved_to_auto_stays_automatic_and_ask_me_is_back(tmp_path):
    """#483: undoing #465. Boxes it rewrote to {"mode": "auto"} can't be told from owners who chose Automatic,
    so they stay Automatic; the owner can pick Ask me again, and Ask me never installs by itself."""
    h, ud = tmp_path / "wos", tmp_path / "units"
    _pin(h, "0.3.7")
    (h / "updates.json").write_text(json.dumps({"mode": "auto", "channel": "latest"}))   # as #465 left it
    st = updates.status(h, _base(tmp_path, "0.3.8"))
    assert st["mode"] == "auto" and st["chosen"] is True and "always_auto" not in st
    # For testers + Automatic: overnight like every channel, no half-hourly timer (wizard-os#1672)
    assert updates.ensure_timer(h, ud, systemctl=False) == {"mode": "auto", "timer": True}
    assert json.loads((h / "updates.json").read_text()) == {"mode": "auto", "channel": "latest"}
    res = updates.set_mode("ask", h, ud, systemctl=False)
    assert res == {"mode": "ask", "chosen": True} and "note" not in res
    assert json.loads((h / "updates.json").read_text()) == {"mode": "ask", "channel": "latest"}   # channel kept
    assert updates.apply_if_auto(h, _base(tmp_path, "0.3.8"), runner=lambda *a, **k: pytest.fail("ran"),
                                 is_busy=lambda: False)["started"] is False
    st = updates.status(h, _base(tmp_path, "0.3.8"))
    assert st["mode"] == "ask" and st["update_available"] is True                 # shows the new version instead


def test_apply_reruns_the_installer_only_when_newer(tmp_path):
    h = tmp_path / "wos"
    _pin(h, "0.3.7")
    calls = []
    run = _ok_runner(calls)
    updates.set_mode("ask", h, tmp_path / "u", systemctl=False)
    assert updates.apply_if_auto(h, _base(tmp_path, "0.3.8"), run)["started"] is False and calls == []  # Ask me
    res = updates.apply(h, _base(tmp_path, "0.3.8"), run)
    assert res["started"] is True
    assert calls[-1] == ["bash", "-c", updates.installer_script("WIZARD_RELEASE=0.3.8 ")]
    _pin(h, "0.3.8")
    assert updates.apply(h, _base(tmp_path, "0.3.8"), run)["started"] is False and len(calls) == 1
    _pin(h, "0.3.7")
    (h / "install-status.json").write_text(json.dumps({"state": "running"}))      # an update already running
    res = updates.apply(h, _base(tmp_path, "0.3.8"), run)
    assert res["started"] is False and res["installing"] is True and len(calls) == 1
    (h / "install-status.json").write_text(json.dumps({"state": "done"}))
    fail = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "boom")
    res = updates.apply(h, _base(tmp_path, "0.3.8"), fail)
    assert res["started"] is False and res["error"] == "boom"


def test_automatic_skips_while_the_agent_is_working_and_retries_next_window(tmp_path):
    h = tmp_path / "wos"
    _pin(h, "0.3.15")
    updates.set_mode("auto", h, tmp_path / "u", systemctl=False)                    # the owner chose Automatic
    base, calls = _base(tmp_path, "0.3.16"), []
    res = updates.apply_if_auto(h, base, _ok_runner(calls), is_busy=lambda: True)
    assert res["started"] is False and res["skipped"] == "busy" and calls == []
    assert updates.apply_if_auto(h, base, _ok_runner(calls), is_busy=lambda: None)["started"] is True  # unknown = go
    assert updates.apply_if_auto(h, base, _ok_runner(calls), is_busy=lambda: False)["started"] is True


def test_busy_reads_the_agent_service_health_queue(monkeypatch):
    bodies = {}

    class R(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake(url, timeout):
        b = bodies["b"]
        if isinstance(b, Exception):
            raise b
        return R(json.dumps(b).encode())
    monkeypatch.setattr(updates.urllib.request, "urlopen", fake)
    for body, want in [({"queue": {"active": 1, "queued": 0}}, True), ({"queue": {"active": 0, "queued": 2}}, True),
                       ({"queue": {"active": 0, "queued": 0}}, False), ({"status": "ok"}, None),
                       (OSError("down"), None)]:
        bodies["b"] = body
        assert updates.busy("http://127.0.0.1:8798") is want
    assert updates.busy(None) is None


def test_service_origin_from_alongside_or_registry(tmp_path):
    h = tmp_path / "wos"; h.mkdir()
    assert updates.service_origin(h) is None
    (h / "apps.json").write_text(json.dumps({"apps": [{"id": "wizard-agent-service",
                                                       "health": "http://127.0.0.1:8797/wizard/health"}]}))
    assert updates.service_origin(h) == "http://127.0.0.1:8797"
    (h / "alongside.json").write_text(json.dumps({"service": {"port": 8798}}))
    assert updates.service_origin(h) == "http://127.0.0.1:8798"


def test_store_listener_updates_route(tmp_path, monkeypatch):
    """Settings → Updates goes the Store's path: tailscaled-only peer, owner login, shell Origin, X-Wizard-Store."""
    from wam import cli, store_install as si

    h = tmp_path / "wos"
    _pin(h, "0.3.15")
    (h / "links.json").write_text(json.dumps({"host": "box.ts.net"}))
    monkeypatch.setenv("WIZARD_OS_HOME", str(h))
    monkeypatch.setenv("WIZARD_RELEASE_BASE", _base(tmp_path, "0.3.16"))
    monkeypatch.setattr(si, "peer_uid", lambda *a, **k: 0)
    monkeypatch.setattr(si, "owner_login", lambda: "owner@example.com")
    monkeypatch.setattr(si, "served_origins", lambda host: {"https://box.ts.net:8444"})
    calls = []
    monkeypatch.setattr(updates, "apply", lambda *a, **k: calls.append(k) or {"started": True})
    monkeypatch.setattr(updates, "set_mode", lambda m, *a, **k: calls.append(m) or {"mode": m, "chosen": True})

    class C:
        home = h
    sent = []

    def call(method, body=None, **hdr):
        hd = {"X-Forwarded-For": "100.64.0.9", "Tailscale-User-Login": "owner@example.com", "Origin": "https://box.ts.net:8444",
              "X-Wizard-Store": "1", "Content-Type": "application/json", **hdr}
        raw = json.dumps(body).encode() if body is not None else b""
        hd["Content-Length"] = str(len(raw))
        o = cli.StoreHandler.__new__(cli.StoreHandler)
        o.cfg, o.path, o.client_address = C(), "/_updates", ("127.0.0.1", 5555)
        o.headers = {k: v for k, v in hd.items() if v is not None}
        o.rfile = io.BytesIO(raw)
        o._json = lambda code, b: sent.append((code, b))
        o._go(method)
        return sent[-1]

    code, b = call("GET")
    assert code == 200 and b["installed"] == "0.3.15" and b["latest"] == "0.3.16" and b["update_available"] is True
    assert call("GET", **{"Tailscale-User-Login": "intruder@example.com"})[0] == 403
    assert call("POST", {"mode": "ask"}, Origin="https://evil.example")[0] == 403
    assert call("POST", {"mode": "ask"}, **{"X-Wizard-Store": None})[0] == 403
    assert call("POST", {"mode": "ask"})[0] == 200 and calls[-1] == "ask"
    assert call("POST", {"mode": "never"})[0] == 400
    assert call("POST", {"action": "apply", "force": True})[0] == 400    # the browser can never force
    assert call("POST", {"action": "apply"}) == (200, {"started": True})
    assert calls[-1] == {"anyway": False, "when_idle": False}
    assert call("POST", {"action": "apply", "anyway": True})[0] == 200 and calls[-1]["anyway"] is True
    assert call("POST", {"action": "apply", "when_idle": True})[0] == 200 and calls[-1]["when_idle"] is True
    assert call("POST", {"action": "apply", "anyway": "yes"})[0] == 400
    # Install now from Ask me's prompt uses up today's prompt; Skip names the release it skips (wizard-os#1672)
    assert json.loads((h / "updates.json").read_text())["asked"]["day"]
    assert call("POST", {"action": "skip", "version": "0.3.16"})[0] == 200
    assert json.loads((h / "updates.json").read_text())["skip"]["version"] == "0.3.16"
    assert call("POST", {"action": "skip", "version": 3})[0] == 400
    assert call("POST", {"mode": "off"})[0] == 200 and calls[-1] == "off"
    monkeypatch.setattr(si, "peer_uid", lambda *a, **k: 1000)
    assert call("GET")[0] == 403


def test_installer_enables_the_timer_on_every_install_and_rerun():
    from pathlib import Path
    text = (Path(__file__).resolve().parent.parent / "install.sh").read_text()
    api = text.index("systemctl --user restart wizard-app-manager-api.service")
    assert text.index('"$HOME/.local/bin/wam" updates --ensure-timer') > api


# ---- an update cut short by a reboot (wizard-os#90): never "installing" forever ----

def _dead_pid():
    p = subprocess.Popen(["true"]); p.wait()
    return p.pid


def _boot(tmp_path, value):
    f = tmp_path / "boot_id"; f.write_text(value + "\n")
    return f


def _running(h, **kw):
    h.mkdir(exist_ok=True)
    import time
    st = {"state": "running", "step": "starting", "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **kw}
    (h / "install-status.json").write_text(json.dumps(st))
    (h / "install.lock").write_text("")


def test_dead_runner_pid_is_interrupted_and_the_stale_lock_is_released(tmp_path):
    h = tmp_path / "wos"
    _running(h, pid=_dead_pid())
    assert updates.installing(h) is False
    st = json.loads((h / "install-status.json").read_text())
    assert st["state"] == "interrupted" and st["interrupted_step"] == "starting"
    assert st["interrupted_reason"] == "runner exited" and "Update now" in st["message"]
    assert "will be retried" not in st["message"]  # an unpinned / Ask-me box is never retried by itself
    assert not (h / "install.lock").exists()


def test_changed_boot_id_is_interrupted_even_if_the_pid_was_reused(tmp_path, monkeypatch):
    import os
    h = tmp_path / "wos"
    _running(h, pid=os.getpid(), boot_id="boot-before")          # pid alive (reused after the reboot)
    monkeypatch.setattr(updates, "BOOT_ID", _boot(tmp_path, "boot-after"))
    assert updates.install_state(h) == "interrupted"
    assert json.loads((h / "install-status.json").read_text())["interrupted_reason"] == "reboot"
    assert not (h / "install.lock").exists()


def test_status_from_before_boot_ids_started_before_this_boot_is_interrupted(tmp_path, monkeypatch):
    """The 0.3.17 box from the report: no boot_id recorded yet, started before the box last booted."""
    import os
    h = tmp_path / "wos"
    _running(h, pid=os.getpid(), started_at="2026-10-20T16:13:16Z")
    stat = tmp_path / "stat"; stat.write_text("cpu 1 2 3\nbtime 1792512809\n")   # 2026-10-20T16:13:29Z
    monkeypatch.setattr(updates, "PROC_STAT", stat)
    assert updates.install_state(h) == "interrupted"
    stat.write_text("btime 1792512700\n")                                          # booted before it started
    _running(h, pid=os.getpid(), started_at="2026-10-20T16:13:16Z")
    assert updates.install_state(h) == "running"


def test_live_runner_still_reports_installing(tmp_path, monkeypatch):
    import os
    h = tmp_path / "wos"
    monkeypatch.setattr(updates, "BOOT_ID", _boot(tmp_path, "same-boot"))
    _running(h, pid=os.getpid(), boot_id="same-boot")
    assert updates.installing(h) is True and updates.status(h, _base(tmp_path, "0.3.19"))["installing"] is True
    assert json.loads((h / "install-status.json").read_text())["state"] == "running"
    assert (h / "install.lock").exists()


def test_status_says_when_the_running_install_started(tmp_path, monkeypatch):
    # wizard-ux#2956: the shell's update clock counts from the install's own start on every device and reload.
    import os
    h = tmp_path / "wos"
    monkeypatch.setattr(updates, "BOOT_ID", _boot(tmp_path, "same-boot"))
    _running(h, pid=os.getpid(), boot_id="same-boot", started_at="2026-12-15T06:05:48Z")
    st = updates.status(h, _base(tmp_path, "0.3.19"))
    assert st["installing"] is True and st["started_at"] == 1797314748
    (h / "install-status.json").write_text(json.dumps({"state": "succeeded", "started_at": "2026-12-15T06:05:48Z"}))
    assert updates.status(h, _base(tmp_path, "0.3.19"))["started_at"] is None
    _running(h, pid=os.getpid(), boot_id="same-boot", started_at="not a time")
    assert updates.status(h, _base(tmp_path, "0.3.19"))["started_at"] is None
    _running(h, boot_id="same-boot")                       # no pid recorded: no evidence the runner is gone
    assert updates.installing(h) is True


def test_a_held_lock_is_respected_even_with_a_dead_pid_or_changed_boot(tmp_path, monkeypatch):
    import fcntl
    h = tmp_path / "wos"
    monkeypatch.setattr(updates, "BOOT_ID", _boot(tmp_path, "boot-after"))
    for name in ("install.lock", "install.start.lock"):
        _running(h, pid=_dead_pid(), boot_id="boot-before")
        with open(h / name, "w") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert updates.installing(h) is True, name
            assert json.loads((h / "install-status.json").read_text())["state"] == "running"
            assert (h / "install.lock").exists()
        assert updates.installing(h) is False            # holder gone: now it heals


def test_apply_and_the_nightly_timer_retry_after_an_interrupted_update(tmp_path, monkeypatch):
    h = tmp_path / "wos"
    _pin(h, "0.3.17")
    updates.set_mode("auto", h, tmp_path / "u", systemctl=False)                    # the owner chose Automatic
    base, calls = _base(tmp_path, "0.3.19"), []
    monkeypatch.setattr(updates, "BOOT_ID", _boot(tmp_path, "boot-after"))
    _running(h, pid=_dead_pid(), boot_id="boot-before")
    st = updates.status(h, base)
    assert st["installing"] is False and st["interrupted"] is True and st["update_available"] is True
    res = updates.apply_if_auto(h, base, _ok_runner(calls), is_busy=lambda: False)     # the nightly timer
    assert res["started"] is True and len(calls) == 1
    _running(h, pid=_dead_pid(), boot_id="boot-before")
    assert updates.apply(h, base, _ok_runner(calls))["started"] is True and len(calls) == 2   # `wam updates --apply`


def test_finished_states_are_left_alone(tmp_path):
    h = tmp_path / "wos"; h.mkdir()
    for state in ("done", "failed", "needs_admin", "interrupted"):
        raw = json.dumps({"state": state, "pid": _dead_pid()})
        (h / "install-status.json").write_text(raw)
        assert updates.install_state(h) == state and (h / "install-status.json").read_text() == raw
    assert updates.install_state(tmp_path / "none") is None


def test_a_host_run_box_keeps_no_timer_and_the_host_asks_before_its_disk_copy(tmp_path, monkeypatch):
    """Wizard for Mac starts updates itself (HOST_UPDATES): it copies the VM disk, then applies. The box keeps the
    owner's choice but no 03:30 timer, and `--check` gives the host the same decision without starting anything."""
    h, ud = tmp_path / "wos", tmp_path / "units"
    marker = tmp_path / "updates-by-host"
    monkeypatch.setattr(updates, "HOST_UPDATES", marker)
    _pin(h, "0.3.15")
    updates.set_mode("auto", h, ud, systemctl=False)
    assert (ud / "wizard-os-update-night.timer").is_file()
    marker.write_text("")
    assert updates.ensure_timer(h, ud, systemctl=False) == {"mode": "auto", "timer": False, "nightly": "host"}
    assert not list(ud.iterdir())
    updates.set_mode("auto", h, ud, systemctl=False)                                # choosing Automatic again
    assert updates.mode(h) == "auto" and not list(ud.iterdir())
    base, calls = _base(tmp_path, "0.3.16"), []
    assert updates.status(h, base)["by_host"] is True
    assert updates.apply_if_auto(h, base, _ok_runner(calls), is_busy=lambda: True, check=True)["skipped"] == "busy"
    res = updates.apply_if_auto(h, base, _ok_runner(calls), is_busy=lambda: False, check=True)
    assert (res["due"], res["started"], calls) == (True, False, [])
    assert updates.apply_if_auto(h, base, _ok_runner(calls), is_busy=lambda: False)["started"] is True
    _pin(h, "0.3.16")
    assert "due" not in updates.apply_if_auto(h, base, _ok_runner(calls), is_busy=lambda: False, check=True)
    updates.set_mode("ask", h, ud, systemctl=False)
    assert "due" not in updates.apply_if_auto(h, _base(tmp_path, "0.3.17"), _ok_runner(calls), is_busy=lambda: False,
                                              check=True)


def test_update_now_from_settings_on_a_host_run_box_asks_the_host(tmp_path, monkeypatch):
    """Settings' Update now on a Mac's VM leaves a request; the Mac copies the disk, then runs `wam updates --apply`,
    which consumes it."""
    h = tmp_path / "wos"
    monkeypatch.setattr(updates, "HOST_UPDATES", tmp_path / "updates-by-host")
    _pin(h, "0.3.15")
    base, calls = _base(tmp_path, "0.3.16"), []
    res = updates.request_host_apply(h, base)
    assert res["started"] is False and res["host_pending"]["target"] == "0.3.16" and calls == []
    assert updates.status(h, base)["host_pending"]["target"] == "0.3.16"
    assert updates.apply(h, base, _ok_runner(calls))["started"] is True and len(calls) == 1
    assert updates.host_pending(h) is None
    _pin(h, "0.3.16")
    assert updates.request_host_apply(h, base)["host_pending"] is None and updates.host_pending(h) is None


def test_heads_up_and_not_tonight_on_a_host_run_box(tmp_path, monkeypatch):
    """Automatic on a Mac: the Mac writes a 5-minute heads-up, every device shows it, Not tonight leaves the Mac a
    postpone and clears the heads-up; the update itself (apply) also clears it."""
    import time as _t
    h = tmp_path / "wos"
    monkeypatch.setattr(updates, "HOST_UPDATES", tmp_path / "updates-by-host")
    _pin(h, "0.3.15")
    base, calls = _base(tmp_path, "0.3.16"), []
    (h / updates.HOST_HEADSUP).write_text(json.dumps({"target": "0.3.16", "at": _t.time() + 300}))
    assert updates.status(h, base)["host_headsup"]["target"] == "0.3.16"
    res = updates.postpone_host(h)
    assert res["postponed"]["target"] == "0.3.16" and res["host_headsup"] is None
    assert json.loads((h / updates.HOST_POSTPONE).read_text())["target"] == "0.3.16"
    (h / updates.HOST_HEADSUP).write_text(json.dumps({"target": "0.3.16", "at": _t.time() - 3600}))
    assert updates.status(h, base)["host_headsup"] is None            # stale: the host stopped without clearing it
    (h / updates.HOST_HEADSUP).write_text(json.dumps({"target": "0.3.16", "at": _t.time() + 60}))
    assert updates.apply(h, base, _ok_runner(calls))["started"] is True
    assert not (h / updates.HOST_HEADSUP).exists()


def test_not_tonight_on_every_channel_says_when_the_mac_tries_again(tmp_path, monkeypatch):
    """For testers waits for the night on a Mac too (wizard-os#1672), so its answer is Not tonight like everyone's."""
    import time as _t
    h = tmp_path / "wos"
    monkeypatch.setattr(updates, "HOST_UPDATES", tmp_path / "updates-by-host")
    _pin(h, "0.3.15")
    (h / updates.HOST_HEADSUP).write_text(json.dumps({"target": "0.3.16", "at": _t.time() + 300}))
    assert updates.postpone_host(h)["note"].startswith("Not tonight.")
    (h / "updates.json").write_text(json.dumps({"mode": "auto", "channel": "latest"}))
    res = updates.postpone_host(h)
    assert res["note"].startswith("Not tonight. WizardOS tries again tomorrow night")
    assert json.loads((h / updates.HOST_POSTPONE).read_text())["at"]


def test_host_update_progress_and_result(tmp_path, monkeypatch):
    """The Mac's progress/result (wizard-ctl update-phase) reaches every device through status()."""
    import time as _t
    h = tmp_path / "wos"
    _pin(h, "0.3.15")
    base = _base(tmp_path, "0.3.16")
    def put(**d):
        (h / updates.HOST_PHASE).write_text(json.dumps({"id": "6520D417", "target": "0.3.16", "result": None,
                                                         "reason": None, "at": _t.time(), **d}))
    put(phase="updating")
    assert updates.status(h, base)["host_update"]["phase"] == "updating"
    put(phase="done", result="restored", reason="installer")
    assert updates.status(h, base)["host_update"] == {"id": "6520D417", "phase": "done", "target": "0.3.16",
                                                     "result": "restored", "reason": "installer",
                                                     "at": updates.status(h, base)["host_update"]["at"]}
    put(phase="updating", at=_t.time() - 4 * 3600)
    assert updates.status(h, base)["host_update"] is None              # an abandoned one is not news
    put(phase="sideways")
    assert updates.status(h, base)["host_update"] is None


def test_status_says_how_the_install_read_back(tmp_path):
    """A drifted install counts as installed (as before), and status says it drifted, so a host can tell."""
    h = tmp_path / "wos"
    _pin(h, "0.3.16")
    base = _base(tmp_path, "0.3.16")
    assert updates.status(h, base)["receipt"] == "pinned"
    (h / "release.json").write_text(json.dumps({"release": "0.3.16", "status": "drift"}))
    st = updates.status(h, base)
    assert (st["installed"], st["receipt"]) == ("0.3.16", "drift")



def _release_box(tmp_path, monkeypatch):
    """A Linux box on 0.3.15 with 0.3.16 out (release files unreadable here, so its impact counts as hermes)."""
    monkeypatch.setattr(updates, "HOST_UPDATES", tmp_path / "no-host-marker")
    h = tmp_path / "wos"
    _pin(h, "0.3.15")
    return h, _base(tmp_path, "0.3.16")


def _busy(monkeypatch, *items):
    from wam import work
    monkeypatch.setattr(work, "inventory", lambda home=None, now=None, max_age=10: list(items))


BUILD = {"kind": "task", "name": "npm run build (in site)", "stops_at": "hermes", "source": "process"}
REPLY = {"kind": "agent", "name": "A chat reply", "stops_at": "service", "source": "agent-service"}


def test_update_now_names_what_it_would_stop_and_starts_only_anyway(tmp_path, monkeypatch):
    h, base = _release_box(tmp_path, monkeypatch)
    _busy(monkeypatch, BUILD)
    calls = []
    st = updates.status(h, base)
    assert st["impact"]["interrupts"] == "hermes" and [w["name"] for w in st["waiting_for"]] == [BUILD["name"]]
    res = updates.apply(h, base, _ok_runner(calls))
    assert res["started"] is False and res["waiting"] is True and calls == []
    assert updates.apply(h, base, _ok_runner(calls), anyway=True)["started"] is True


def test_update_when_they_finish_waits_then_starts_by_itself(tmp_path, monkeypatch):
    h, base = _release_box(tmp_path, monkeypatch)
    _busy(monkeypatch, BUILD)
    calls = []
    res = updates.apply(h, base, _ok_runner(calls), when_idle=True)
    assert res["started"] is False and res["when_idle"]["target"] == "0.3.16" and res["when_idle"]["asked"] is False
    assert any("systemd-run" in str(c) for c in calls)                  # polls every minute
    assert updates.when_idle_tick(h, base, _ok_runner(calls))["started"] is False
    _busy(monkeypatch)                                                   # the build finished
    assert updates.when_idle_tick(h, base, _ok_runner(calls))["started"] is True
    assert updates.when_idle(h) is None


def test_after_six_hours_the_owner_is_asked_again_and_can_cancel_or_quiet_it(tmp_path, monkeypatch):
    import time as _t
    h, base = _release_box(tmp_path, monkeypatch)
    _busy(monkeypatch, BUILD)
    updates.apply(h, base, _ok_runner([]), when_idle=True)
    assert updates.when_idle(h)["asked"] is False
    assert updates.when_idle(h, now=_t.time() + 6 * 3600 + 1)["asked"] is True
    updates.when_idle_answer(h, "quiet", _ok_runner([]))
    assert updates.when_idle(h, now=_t.time() + 7 * 3600)["asked"] is False   # keeps waiting, stops asking
    updates.when_idle_answer(h, "cancel", _ok_runner([]))
    assert updates.when_idle(h) is None and updates.status(h, base)["update_available"] is True


def test_an_interface_only_update_never_waits_for_a_build(tmp_path, monkeypatch):
    h, base = _release_box(tmp_path, monkeypatch)
    _busy(monkeypatch, BUILD, REPLY)
    monkeypatch.setattr(updates, "impact_of", lambda *a, **k: {"impact": "ui", "interrupts": "ui", "parts": ["wizard-ux"],
                                                              "reload": True})
    assert updates.status(h, base)["waiting_for"] == []
    monkeypatch.setattr(updates, "impact_of", lambda *a, **k: {"impact": "service", "interrupts": "service",
                                                              "parts": ["wizard-agent-service"], "reload": False})
    assert [w["name"] for w in updates.status(h, base)["waiting_for"]] == ["A chat reply"]


def test_on_a_mac_vm_the_disk_copy_restart_stops_everything(tmp_path, monkeypatch):
    h, base = _release_box(tmp_path, monkeypatch)
    marker = tmp_path / "updates-by-host"
    marker.write_text("")
    monkeypatch.setattr(updates, "HOST_UPDATES", marker)
    monkeypatch.setattr(updates, "impact_of", lambda *a, **k: {"impact": "ui", "interrupts": "ui", "parts": [],
                                                              "reload": True})
    _busy(monkeypatch, BUILD)
    st = updates.status(h, base)
    assert st["impact"]["interrupts"] == "os" and st["waiting_for"]
    res = updates.request_host_apply(h, base)
    assert res["waiting"] is True and updates.host_pending(h) is None
    res = updates.request_host_apply(h, base, when_idle=True)
    assert res["host_pending"]["when_idle"] is True and updates.when_idle(h)["target"] == "0.3.16"
    assert updates.request_host_apply(h, base, anyway=True)["host_pending"].get("when_idle") is None
    marker.write_text("live-backup\n")                                  # the Mac copies the disk live (Phase 5)
    assert updates.status(h, base)["waiting_for"] == []


def test_automatic_skips_with_names_and_the_host_can_go_after_its_check(tmp_path, monkeypatch):
    h, base = _release_box(tmp_path, monkeypatch)
    updates.set_mode("auto", h, unit_dir=tmp_path / "units", systemctl=False)
    monkeypatch.setattr(updates, "promoted", lambda *a, **k: True)
    _busy(monkeypatch, BUILD)
    res = updates.apply_if_auto(h, base, _ok_runner([]))
    assert res["skipped"] == "busy" and "npm run build" in res["note"]
    assert updates.apply_if_auto(h, base, _ok_runner([]), anyway=True)["started"] is True


# ---- updates wait for work on every box (#696: the `wizard/os-update-waits` switch is gone) ---------------------

def test_updates_wait_for_work_on_every_box_without_a_switch(tmp_path, monkeypatch):
    """No feature switch is read: a Linux box and a Mac's VM both wait for the work an update would stop."""
    from wam import feature_switches
    h, base = _release_box(tmp_path, monkeypatch)
    monkeypatch.setattr(feature_switches, "is_on", lambda *a, **k: 1 / 0)   # never asked
    assert not hasattr(updates, "WAITS_SWITCH") and not hasattr(updates, "waits_for_work")
    st = updates.status(h, base)
    assert st["waits_for_work"] is True and st["impact"]["interrupts"] == "hermes"
    _busy(monkeypatch, BUILD)
    assert updates.apply(h, base, _ok_runner([]))["waiting"] is True
    marker = tmp_path / "updates-by-host"
    marker.write_text("")
    monkeypatch.setattr(updates, "HOST_UPDATES", marker)
    assert updates.status(h, base)["waits_for_work"] is True


def test_a_host_request_stays_until_an_update_starts(tmp_path, monkeypatch):
    """Codex P2: the Mac runs `--apply` for the owner's request; one that starts nothing must not lose it."""
    h, base = _release_box(tmp_path, monkeypatch)
    req = {"target": "0.3.16", "requested_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}   # fresh (HOST_REQUEST_TTL)
    def put():
        (h / updates.HOST_REQUEST).write_text(json.dumps(req))
        (h / updates.HOST_HEADSUP).write_text(json.dumps({"target": "0.3.16", "at": __import__("time").time() + 60}))
    put()
    calls = []
    res = updates.apply(h, tmp_path.joinpath("gone").as_uri(), _ok_runner(calls))    # pointer unreadable
    assert res["started"] is False and res.get("error") and calls == []
    assert updates.host_pending(h) == req and (h / updates.HOST_HEADSUP).exists()
    _busy(monkeypatch, BUILD)                                           # new work the update would stop
    assert updates.apply(h, base, _ok_runner(calls))["waiting"] is True
    assert updates.host_pending(h) == req and (h / updates.HOST_HEADSUP).exists()
    fail = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "no installer")
    assert updates.apply(h, base, fail, anyway=True)["started"] is False   # the start itself failed
    assert updates.host_pending(h) == req
    assert updates.apply(h, base, _ok_runner(calls), anyway=True)["started"] is True
    assert updates.host_pending(h) is None and not (h / updates.HOST_HEADSUP).exists()
    put()
    _pin(h, "0.3.16")                                                   # nothing left to do: not kept forever
    assert updates.apply(h, base, _ok_runner(calls))["started"] is False
    assert updates.host_pending(h) is None and not (h / updates.HOST_HEADSUP).exists()


def test_the_when_idle_timer_gets_the_update_environment(tmp_path, monkeypatch):
    """Codex P2: the transient timer's `wam updates --when-idle-tick` must check the same home and release feed."""
    h, base = _release_box(tmp_path, monkeypatch)
    monkeypatch.setenv("WIZARD_OS_HOME", str(h))
    _busy(monkeypatch, BUILD)
    calls = []
    updates.apply(None, base, _ok_runner(calls), when_idle=True)
    run = next(c for c in calls if c[0] == "systemd-run")
    assert f"--setenv=WIZARD_OS_HOME={h}" in run and f"--setenv=WIZARD_RELEASE_BASE={base}" in run
    assert run[-2:] == ["updates", "--when-idle-tick"]


def test_listing_without_pages_reads_look_json_with_the_usual_timeout(tmp_path, monkeypatch):
    """`wam feature-switches` and the switches GET call listing() with no Pages: it builds one itself (Codex P1 on
    #736: the short-timeout change must not leave listing() with an undefined timeout)."""
    from wam import feature_switches
    seen = []

    class NoPages:
        def get(self):
            raise feature_switches.SwitchError("can't reach the Agent Service", 503)

    def pages(home, timeout=10):
        seen.append(timeout)
        return NoPages()
    monkeypatch.setattr(feature_switches, "_pages", pages)
    monkeypatch.setattr(feature_switches, "catalog", lambda home=None, fetch=None: [])
    monkeypatch.setattr(feature_switches, "_app_rows", lambda home, rows: ([], []))
    try:
        feature_switches.listing(tmp_path)
    except feature_switches.SwitchError:
        pass
    assert seen == [10]


def test_a_host_request_the_mac_never_took_expires(tmp_path, monkeypatch):
    import time
    """#696 review 4b: an Update now the Mac couldn't act on (e.g. a Wizard.app upgrade open) must not read as
    pending forever: every device would keep showing Updating and hold its sends. when_idle waits by design."""
    import calendar as cal
    h = tmp_path / "home"
    h.mkdir()
    asked = cal.timegm(time.strptime("2026-11-17T07:00:00Z", "%Y-%m-%dT%H:%M:%SZ"))
    (h / updates.HOST_REQUEST).write_text(json.dumps({"target": "0.3.243", "requested_at": "2026-11-17T07:00:00Z"}))
    assert updates.host_pending(h, now=asked + 60)["target"] == "0.3.243"
    assert updates.host_pending(h, now=asked + updates.HOST_REQUEST_TTL - 1) is not None
    assert updates.host_pending(h, now=asked + updates.HOST_REQUEST_TTL + 1) is None
    (h / updates.HOST_REQUEST).write_text(json.dumps({"target": "0.3.243", "requested_at": "2026-11-17T07:00:00Z",
                                                      "when_idle": True}))
    assert updates.host_pending(h, now=asked + 6 * 3600)["when_idle"] is True        # Update when they finish waits
    (h / updates.HOST_REQUEST).write_text(json.dumps({"target": "0.3.243"}))          # no time: as before
    assert updates.host_pending(h, now=asked + 86400)["target"] == "0.3.243"


def test_check_for_updates_reads_the_channel_again_now(tmp_path, monkeypatch):
    """wizard-os#1111: Check for updates skips the ~10 minute pointer cache (at most one fresh read per 15 s)."""
    updates._checked.clear()
    clock = [5.0]                       # CI runners start with a small monotonic clock
    hits = []
    real = updates.urllib.request.urlopen
    monkeypatch.setattr(updates.urllib.request, "urlopen",
                        lambda url, timeout: (url.endswith(("/latest", "/stable")) and hits.append(url)) or real(url, timeout=timeout))
    monkeypatch.setattr(updates, "_signature_status", lambda *a: None)
    h = tmp_path / "wos"
    _pin(h, "0.3.495")
    (h / "updates.json").write_text(json.dumps({"mode": "ask", "channel": "latest"}))
    base = _base(tmp_path, "0.3.480")
    (tmp_path / "rel" / "latest").write_text("0.3.495\n")
    assert updates.status(h, base)["update_available"] is False
    (tmp_path / "rel" / "latest").write_text("0.3.499\n")             # a new release on the channel
    assert updates.status(h, base)["latest"] == "0.3.495"               # the cache still says up to date
    n = len(hits)
    st = updates.check(h, base, now=lambda: clock[0])
    assert st["latest"] == "0.3.499" and st["update_available"] is True and st["installed"] == "0.3.495"
    assert isinstance(st["checked_at"], int) and abs(st["checked_at"] - time.time()) < 5
    assert len(hits) > n
    assert updates.status(h, base)["latest"] == "0.3.499"               # the cache now holds the fresh answer
    (tmp_path / "rel" / "latest").write_text("0.3.500\n")
    n = len(hits)
    clock[0] += 5
    assert updates.check(h, base, now=lambda: clock[0])["latest"] == "0.3.499" and len(hits) == n   # a quick second tap
    clock[0] += 15
    assert updates.check(h, base, now=lambda: clock[0])["latest"] == "0.3.500"
    assert not (h / "install-status.json").exists()                    # a check never starts an update
    updates._checked.clear()


def test_channel_help_names_the_real_default(capsys):
    """`wam updates --help` calls the channel a box gets when it never chose the default (#1750)."""
    import re
    from wam import cli
    with pytest.raises(SystemExit):
        cli.main(["updates", "--help"])
    out = " ".join(capsys.readouterr().out.split())
    line = out.split("--channel {stable,latest} ")[-1].split(" --force")[0]
    named = re.findall(r"(\w+): [^;]*\(default\)", line)
    assert named == [updates.DEFAULT_CHANNEL], out


def test_status_carries_the_tailscale_check_and_off_never_fetches_it(tmp_path, monkeypatch):
    # wizard-app-manager#1757: the update check names an old Tailscale; on Off it reads nothing by itself.
    from wam import tailscale_health
    seen = []
    monkeypatch.setattr(tailscale_health, "cached_status",
                        lambda base=None, fetch=True: seen.append(fetch) or {"version": "1.98.4", "outdated": True})
    h = tmp_path / "wos"
    _pin(h, "0.3.8")
    base = _base(tmp_path, "0.3.8")
    assert updates.status(h, base)["tailscale"] == {"version": "1.98.4", "outdated": True}
    updates.set_mode("off", h, unit_dir=tmp_path / "units", systemctl=False)
    updates.status(h, base)
    assert seen == [True, False]
