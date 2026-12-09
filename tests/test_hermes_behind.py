"""Hermes behind the release pin: notice, one Notifications entry, one-tap update (wizard-os#1485,
switch wizard/hermes-behind-pin)."""
import http.server
import io
import json
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from wam import hermes_behind, hermes_update, updates

REPO = Path(__file__).resolve().parent.parent
RELEASE = (REPO / "releases/latest").read_text().strip()
DOC = json.loads((REPO / f"releases/{RELEASE}.json").read_text())
# The box's release pins exactly the lock, like every cut does (#1235: right after a lock move the newest mirrored
# release can still pin the replaced engine until the train cuts one on the new lock).
LOCK = json.loads((REPO / "releases/hermes-lock.json").read_text())
DOC["hermes"] = LOCK["hermes"]
DOC["default_apps"]["agent"] = {**DOC["default_apps"]["agent"], **LOCK["agent_recipe"]}
PIN = DOC["hermes"]
AGENT = DOC["default_apps"]["agent"]


@pytest.fixture
def box(tmp_path, monkeypatch):
    h = tmp_path / "wos"
    h.mkdir()
    (h / "release.json").write_text(json.dumps({"release": RELEASE, "status": "pinned"}))
    rel = tmp_path / "releases"
    rel.mkdir()
    (rel / f"{RELEASE}.json").write_text(json.dumps(DOC))
    monkeypatch.setenv("WIZARD_OS_HOME", str(h))
    monkeypatch.setenv("WIZARD_RELEASE_BASE", rel.as_uri())
    monkeypatch.delenv("WIZARD_HERMES_PROMOTION", raising=False)
    return h


@pytest.fixture
def health():
    """A host Hermes answering /health with a chosen version."""
    state = {"version": "v0.22.2"}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            b = json.dumps({"status": "ok", "version": state["version"]}).encode()
            self.send_response(200); self.end_headers(); self.wfile.write(b)

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    state["origin"] = f"http://127.0.0.1:{srv.server_address[1]}"
    yield state
    srv.shutdown()


def _official_host(h: Path, origin: str) -> None:
    hh = h.parent / "hh"
    (hh / "hermes-agent/.hermes/bin").mkdir(parents=True)
    (hh / "hermes-agent/.hermes/bin/hermes").write_text("")
    (h / "alongside.json").write_text(json.dumps({"mode": "alongside", "agent": {"hermes_home": str(hh), "origin": origin}}))


def test_a_host_hermes_installed_outside_wizardos_is_told_the_exact_pin_without_a_button(box, health):
    _official_host(box, health["origin"])
    st = hermes_behind.status(box)
    assert st["install_type"] == "official" and st["running_version"] == "v0.22.2"
    assert st["behind"] is True and st["can_update"] is False
    assert st["move_to"] == {"tag": PIN["tag"], "commit": PIN["commit"]}
    assert PIN["tag"] in st["why_not"] and PIN["commit"][:12] in st["why_not"] and "not a newer" in st["why_not"]
    health["version"] = PIN["tag"]
    assert hermes_behind.status(box)["behind"] is False
    health["version"] = "v9.0.0"    # newer than the pin: never offered a move back or forward
    st = hermes_behind.status(box)
    assert st["behind"] is False and st["can_update"] is False


def test_updates_status_carries_the_hermes_fields(box, health, monkeypatch):
    _official_host(box, health["origin"])
    st = updates.status(box)["hermes"]
    assert st["behind"] is True and st["move_to"]["tag"] == PIN["tag"]


def test_a_git_host_behind_the_approved_pin_gets_the_button(box, monkeypatch):
    base = {"state": "update_available", "install_type": "git", "update_available": True, "running_version": "v0.22.2",
            "target_tag": PIN["tag"], "target_commit": PIN["commit"], "receipt": None}
    st = hermes_behind.status(box, st=base)
    assert st["behind"] is True and st["can_update"] is True and st["why_not"] is None
    # the release pins something the lock hasn't approved: notice, no button
    monkeypatch.setattr(hermes_behind, "_promoted", lambda doc: None)
    st = hermes_behind.status(box, st=base)
    assert st["behind"] is True and st["can_update"] is False and "approved" in st["why_not"]
    # an update already running: no second tap
    monkeypatch.setattr(hermes_behind, "_promoted", lambda doc: "p")
    st = hermes_behind.status(box, st={**base, "receipt": {"state": "running"}})
    assert st["updating"] is True and st["can_update"] is False
    # at the pin: nothing to say
    st = hermes_behind.status(box, st={**base, "state": "up_to_date", "update_available": False})
    assert st["behind"] is False


def _apps(h: Path, commit: str) -> None:
    (h / "apps.json").write_text(json.dumps({"apps": [{"id": "hermes-agent", "commit": commit, "version": "2026.9.24-wizard3"}]}))


def test_the_container_engine_is_compared_with_the_releases_pinned_recipe(box):
    _apps(box, "0" * 40)
    st = hermes_behind.status(box)
    assert st["install_type"] == "container"
    assert st["behind"] is True and st["running_version"] == "2026.9.24-wizard3"
    assert st["move_to"]["recipe"] == AGENT["index_version"]
    assert st["can_update"] is bool(hermes_behind._promoted(DOC))
    _apps(box, AGENT["commit"])
    assert hermes_behind.status(box)["behind"] is False
    (box / "apps.json").write_text(json.dumps({"apps": []}))     # no engine app here
    assert hermes_behind.status(box)["behind"] is False


def test_one_notifications_entry_per_behind_version(box):
    sent = []
    st = {"behind": True, "can_update": True, "running_version": "v0.22.2", "move_to": {"tag": "v0.23.3"}}
    note = lambda *a: sent.append(a) or True   # noqa: E731
    assert hermes_behind.tell_once(box, st, notify=note) == "told"
    assert hermes_behind.tell_once(box, st, notify=note) == "already told"
    assert len(sent) == 1 and sent[0][1] == hermes_behind.NOTE_TITLE and "v0.23.3" in sent[0][2]
    assert hermes_behind.tell_once(box, {"behind": False}, notify=note) == "cleared"
    assert hermes_behind.tell_once(box, st, notify=note) == "told" and len(sent) == 2
    # not delivered (no Notifications app): tried again next read
    (box / hermes_behind.STATE).unlink()
    assert hermes_behind.tell_once(box, st, notify=lambda *a: False) == "not delivered"
    assert not (box / hermes_behind.STATE).exists()


def test_the_notice_needs_the_switch(box):
    st = {"behind": True, "running_version": "v0.22.2", "move_to": {"tag": "v0.23.3"}}
    assert hermes_behind.after_read(box, st, on=lambda h: False) == "off"
    assert not (box / hermes_behind.STATE).exists()


def test_start_runs_the_catch_up_detached_only_when_it_can_act(box, monkeypatch):
    ran = []
    runner = lambda argv, **k: ran.append(argv) or SimpleNamespace(returncode=0, stdout="", stderr="")   # noqa: E731
    monkeypatch.setattr(hermes_behind, "status", lambda *a, **k: {"behind": True, "can_update": False, "why_not": "outside"})
    assert hermes_behind.start(box, runner=runner) == {"started": False, "error": "outside", "hermes": {"behind": True, "can_update": False, "why_not": "outside"}}
    monkeypatch.setattr(hermes_behind, "status", lambda *a, **k: {"behind": False})
    assert hermes_behind.start(box, runner=runner)["started"] is False and not ran
    monkeypatch.setattr(hermes_behind, "status", lambda *a, **k: {"behind": True, "can_update": True})
    res = hermes_behind.start(box, runner=runner)
    assert res["started"] is True and res["hermes"]["updating"] is True
    assert "hermes catch-up --json" in ran[-1][2] and "systemd-run --user" in ran[-1][2]


def test_catch_up_uses_the_existing_explicit_host_update_with_the_locks_own_id(box, monkeypatch):
    monkeypatch.setattr(hermes_behind, "status", lambda *a, **k: {"behind": True, "can_update": True, "install_type": "git"})
    monkeypatch.setattr(hermes_behind, "_promoted", lambda doc: "hermes-v0.23.3-wizard3")
    seen = {}

    def fake_update(h, base=None, **k):
        import os
        seen["env"] = os.environ.get("WIZARD_HERMES_PROMOTION")
        return {"state": "updated"}
    monkeypatch.setattr(hermes_update, "update", fake_update)
    assert hermes_behind.catch_up(box) == {"state": "updated"}
    assert seen["env"] == "hermes-v0.23.3-wizard3"
    monkeypatch.setattr(hermes_behind, "status", lambda *a, **k: {"behind": True, "can_update": False, "why_not": "x"})
    assert hermes_behind.catch_up(box)["state"] == "refused"


def test_catch_up_moves_only_the_hermes_app_on_a_container_box(box, monkeypatch):
    from wam import cli
    behind = {"v": True}
    monkeypatch.setattr(hermes_behind, "status", lambda *a, **k: {"behind": behind["v"], "can_update": True,
                                                                 "install_type": "container", "move_to": {"tag": "v0.23.3"}})
    monkeypatch.setattr(hermes_behind, "_promoted", lambda doc: "p")
    calls = []
    monkeypatch.setattr(cli, "Config", lambda: SimpleNamespace(runtipi=lambda: "rt"))
    monkeypatch.setattr(cli, "write_registry", lambda *a: None)

    def moved(c, rt, failed, only=None):
        calls.append(only); behind["v"] = False
        return ["hermes-agent"]
    monkeypatch.setattr(cli, "release_updates", moved)
    out = hermes_behind.catch_up(box)
    assert out["state"] == "updated" and calls == [{"hermes-agent"}]
    assert json.loads((box / "hermes-update.json").read_text())["state"] == "updated"

    def broken(c, rt, failed, only=None):
        failed["hermes-agent"] = "pull failed"
        return []
    behind["v"] = True
    monkeypatch.setattr(cli, "release_updates", broken)
    out = hermes_behind.catch_up(box)
    assert out["state"] == "rolled_back" and "pull failed" in out["reason"]


def test_the_updates_route_refuses_the_tap_while_the_switch_is_off(box, monkeypatch):
    from wam import cli, store_install as si
    (box / "links.json").write_text(json.dumps({"host": "box.ts.net"}))
    monkeypatch.setattr(si, "peer_uid", lambda *a, **k: 0)
    monkeypatch.setattr(si, "owner_login", lambda: "owner@example.com")
    monkeypatch.setattr(si, "served_origins", lambda host: {"https://box.ts.net:8444"})
    sent = []

    def call(body):
        raw = json.dumps(body).encode()
        o = cli.StoreHandler.__new__(cli.StoreHandler)
        o.cfg, o.path, o.client_address = SimpleNamespace(home=box), "/_updates", ("127.0.0.1", 5555)
        o.headers = {"X-Forwarded-For": "100.64.0.9", "Tailscale-User-Login": "owner@example.com",
                     "Origin": "https://box.ts.net:8444", "X-Wizard-Store": "1", "Content-Type": "application/json",
                     "Content-Length": str(len(raw))}
        o.rfile = io.BytesIO(raw)
        o._json = lambda code, b: sent.append((code, b))
        o._go("POST")
        return sent[-1]
    started = []
    monkeypatch.setattr(hermes_behind, "start", lambda *a, **k: started.append(1) or {"started": True})
    monkeypatch.setattr(hermes_behind, "switch_on", lambda *a: False)
    code, b = call({"action": "hermes_update"})
    assert code == 409 and hermes_behind.SWITCH in b["error"] and not started
    monkeypatch.setattr(hermes_behind, "switch_on", lambda *a: True)
    assert call({"action": "hermes_update"}) == (200, {"started": True}) and started


def test_wam_hermes_catch_up_is_a_command(box, monkeypatch):
    monkeypatch.setattr(hermes_behind, "catch_up", lambda *a, **k: {"state": "up_to_date", "reason": "ok"})
    from wam import cli
    assert cli.main(["hermes", "catch-up", "--json"]) == 0
