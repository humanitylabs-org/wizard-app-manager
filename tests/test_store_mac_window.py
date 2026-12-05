"""The Mac window reaches the Store and Updates listener as the owner before a Tailscale sign-in (try-wizard#296).

A fresh Mac (try-wizard's VM) has no Tailscale login until the owner signs in, so the listener knew no owner and
answered `owner only` to the Mac window's Settings Store, Updates, disk status and feature switches. Until that sign-in
a request through the window's door (root peer, last hop `wizard-mac-window`, on a Mac guest) is the owner, by the
Mac's local name and the window's own origin; every other check stays.
"""
import http.client
import json
import threading
from http.server import ThreadingHTTPServer

import pytest

from wam import browser_boundary, cli, store_install as si, updates

WINDOW = {"X-Forwarded-For": si.MAC_WINDOW_HOP, "Tailscale-User-Login": si.MAC_WINDOW_OWNER}
WRITE = {**WINDOW, "Origin": si.MAC_WINDOW_ORIGIN, "X-Wizard-Store": "1", "Content-Type": "application/json"}


@pytest.fixture
def store(monkeypatch, tmp_path):
    state = {"owner": "", "guest": True}
    monkeypatch.setattr(si, "peer_uid", lambda p: 0)   # the window's nginx runs as root, like tailscaled
    monkeypatch.setattr(si, "owner_login", lambda: state["owner"])
    monkeypatch.setattr(si, "own_ips", lambda: set() if not state["owner"] else {"192.0.2.1"})
    monkeypatch.setattr(si, "served_origins", lambda h: set())
    monkeypatch.setattr(browser_boundary, "mac_guest", lambda: state["guest"])
    monkeypatch.setattr(updates, "status", lambda: {"channel": "latest"})
    monkeypatch.setattr(updates, "check", lambda: {"checked_at": 1})

    class C:
        index = "x"
        home = tmp_path

    monkeypatch.setattr(cli.StoreHandler, "cfg", C(), raising=False)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), cli.StoreHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def call(method, path, headers, body=None):
        h = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
        data = json.dumps(body).encode() if body is not None else None
        h.request(method, path, data, {**headers, **({"Content-Length": str(len(data))} if data else {})})
        r = h.getresponse()
        out = (r.status, json.loads(r.read() or b"{}"))
        h.close()
        return out

    yield state, call
    srv.shutdown()
    srv.server_close()


def test_window_is_the_owner_before_a_tailscale_sign_in(store):
    state, call = store
    assert call("GET", "/_updates", WINDOW) == (200, {"channel": "latest"})
    assert call("POST", "/_updates", WRITE, {"action": "check"}) == (200, {"checked_at": 1})


def test_every_other_check_still_holds_for_the_window(store):
    state, call = store
    # a cross-site page (or Serve's origin, which doesn't exist yet) can't write
    assert call("POST", "/_updates", {**WRITE, "Origin": "https://evil.example"}, {"action": "check"}) == \
        (403, {"error": "wrong origin"})
    # no X-Wizard-Store / JSON: refused like everywhere else
    assert call("POST", "/_updates", {k: v for k, v in WRITE.items() if k != "X-Wizard-Store"},
                {"action": "check"}) == (403, {"error": "bad request"})
    # any other login than the Mac's local owner
    assert call("GET", "/_updates", {**WINDOW, "Tailscale-User-Login": "someone@example.com"}) == \
        (403, {"error": "owner only"})


@pytest.mark.parametrize("headers", [
    {"Tailscale-User-Login": si.MAC_WINDOW_OWNER},                                        # no window hop
    {"Tailscale-User-Login": si.MAC_WINDOW_OWNER, "X-Forwarded-For": "127.0.0.1"},
    {"Tailscale-User-Login": si.MAC_WINDOW_OWNER, "X-Forwarded-For": f"{si.MAC_WINDOW_HOP}, 127.0.0.1"},
])
def test_only_the_window_door_counts(store, headers):
    state, call = store
    assert call("GET", "/_updates", headers) == (403, {"error": "owner only"})


def test_not_on_a_mac_nothing_changes(store):
    state, call = store
    state["guest"] = False
    assert call("GET", "/_updates", WINDOW) == (403, {"error": "owner only"})
    assert "Tailscale" in call("POST", "/_updates", WRITE, {"action": "check"})[1]["error"]


def test_after_a_tailscale_sign_in_the_tailnet_owner_counts_again(store):
    state, call = store
    state["owner"] = "me@example.com"
    assert call("GET", "/_updates", WINDOW) == (403, {"error": "owner only"})
    assert call("GET", "/_updates", {**WINDOW, "Tailscale-User-Login": "me@example.com"}) == (200, {"channel": "latest"})


def test_from_box_knows_the_window_only_on_a_mac_without_tailnet_addresses(monkeypatch):
    hop = {"X-Forwarded-For": si.MAC_WINDOW_HOP}
    monkeypatch.setattr(browser_boundary, "mac_guest", lambda: True)
    assert si.from_box(hop, set()) is False
    assert si.from_box({"X-Forwarded-For": "127.0.0.1"}, set()) is True
    assert si.from_box(hop, {"192.0.2.1"}) is False          # signed in: not a tailnet address, as before
    monkeypatch.setattr(browser_boundary, "mac_guest", lambda: False)
    assert si.from_box(hop, set()) is True                     # elsewhere: fails closed, as before
