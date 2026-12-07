"""WAM#1392: the Store/Updates Serve routes follow a Tailscale sign-in that came after setup (every Mac).

Before: the routes (`/wizard-os-home/store-install`, `/wizard-os-home/store-data`) were made only when the shell was
installed. A box installed while Tailscale was signed out got "Tailscale isn't connected yet" then, nothing reran it,
and every Settings change answered "wrong origin" until the shell was reinstalled.
"""
import http.client
import json
import subprocess
import threading
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from wam import cli, links, store_data, store_install as si, store_routes

HOST = "box.example.ts.net"
OWNER = "owner@example.com"
ORIGIN = f"https://{HOST}:8796"
SHA = "c" * 40
REG = {"apps": [
    {"id": "wizard-ux", "provides": ["shell"], "commit": SHA, "health": "http://127.0.0.1:8796/shell-health",
     "view": {"local": "http://127.0.0.1:8796/wizard-os-home/"}},
    {"id": "wizard-agent-service", "provides": ["agent-service"], "health": "http://127.0.0.1:8797/wizard/health"},
]}
GET_ROUTE = "/wizard-os-home/store-install"


class Box:
    """A stand-in tailscale (status + Serve with a real Web config) and a fresh box whose shell is installed."""

    def __init__(self, handlers=None):
        self.state = "NeedsLogin"
        self.cfg = {"TCP": {}, "Web": {}}
        self.handlers = handlers or {"/": "http://127.0.0.1:8796"}
        self.store_data_runs = 0
        self.serve_fails = False

    def sign_in(self):
        """What phone setup does: Tailscale Running, the shell's own Serve site (AS POST /v1/serve)."""
        self.state = "Running"
        self.cfg["TCP"]["8796"] = {"HTTPS": True}
        self.cfg["Web"][f"{HOST}:8796"] = {"Handlers": {p: {"Proxy": t} for p, t in self.handlers.items()}}

    def tailnet(self):
        return {"state": self.state, "host": HOST if self.state == "Running" else ""}

    def run(self, args, timeout=None):
        if args[:3] == ["tailscale", "serve", "--bg"]:
            if self.serve_fails:
                return subprocess.CompletedProcess(args, 1, "", "tailscaled busy")
            port, path = args[3].split("=", 1)[1], args[4].split("=", 1)[1]
            self.cfg["Web"].setdefault(f"{HOST}:{port}", {"Handlers": {}})["Handlers"][path] = {"Proxy": args[5]}
            return subprocess.CompletedProcess(args, 0, "", "")
        raise AssertionError(args)

    def subprocess_run(self, cmd, **k):
        assert cmd[-3:] == ["serve", "status", "--json"], cmd
        return subprocess.CompletedProcess(cmd, 0, json.dumps(self.cfg), "")

    def handler(self, port=8796):
        return self.cfg["Web"].get(f"{HOST}:{port}", {}).get("Handlers", {})


@pytest.fixture
def box(monkeypatch, tmp_path):
    b = Box()
    store_routes._last["at"] = None
    monkeypatch.setattr(cli.alongside, "load", lambda home: None)
    monkeypatch.setattr(cli, "write_registry", lambda c, rt=None: REG)
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(links, "tailnet", b.tailnet)
    monkeypatch.setattr(links, "serve_status", lambda: json.loads(json.dumps(b.cfg)))
    monkeypatch.setattr(links, "_run", b.run)
    monkeypatch.setattr(si, "tailscale_cmd", lambda *a: ["tailscale", *a])
    monkeypatch.setattr(si.subprocess, "run", b.subprocess_run)

    def ensure(reg, apply=True, service=None, **kw):
        b.store_data_runs += 1
        return {"state": "ready", "commit": SHA, "port": store_data.PORT}
    monkeypatch.setattr(store_data, "ensure", ensure)
    b.c = SimpleNamespace(home=tmp_path, runtipi=lambda: None, index="x")
    (tmp_path / "apps.json").write_text(json.dumps(REG))   # the App Manager's saved registry
    yield b
    store_routes._last["at"] = None


@pytest.fixture
def listener(box, monkeypatch):
    """The real Store/Updates listener; `_updates` answers a marker once the owner gate lets the POST through."""
    monkeypatch.setattr(si, "peer_uid", lambda p: 0)
    monkeypatch.setattr(si, "owner_login", lambda: OWNER if box.state == "Running" else "")
    monkeypatch.setattr(cli.StoreHandler, "_updates", lambda self, m: self._json(200, {"reached": "_updates"}))
    monkeypatch.setattr(cli.StoreHandler, "cfg", box.c, raising=False)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), cli.StoreHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def post(origin=ORIGIN):
        h = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
        h.request("POST", "/_updates", '{"channel":"latest"}', {
            "Tailscale-User-Login": OWNER, "X-Forwarded-For": "100.64.0.9", "Origin": origin,
            "X-Wizard-Store": "1", "Content-Type": "application/json", "Content-Length": "20"})
        r = h.getresponse()
        return r.status, json.loads(r.read() or b"{}")
    yield post
    srv.shutdown()


def install_signed_out(box):
    out = cli.store_data_cmd(box.c)
    assert "isn't connected yet" in out["tailnet"], out
    assert GET_ROUTE not in box.handler()


def test_the_first_refused_change_after_a_later_sign_in_publishes_the_routes_and_goes_through(box, listener):
    install_signed_out(box)
    box.sign_in()                               # no links.json yet: the host comes from Tailscale itself
    assert si.served_origins(HOST) == set()     # main: "wrong origin" from here on, until a reinstall
    assert listener() == (200, {"reached": "_updates"})
    assert box.handler()[GET_ROUTE] == {"Proxy": "http://127.0.0.1:7791"}
    assert box.handler()["/wizard-os-home/store-data"] == {"Proxy": "http://127.0.0.1:9584/wizard-os-home/store-data"}
    assert box.handler()["/"] == {"Proxy": "http://127.0.0.1:8796"}
    assert listener() == (200, {"reached": "_updates"})   # and every change after it


def test_the_periodic_check_publishes_them_without_any_request(box):
    install_signed_out(box)
    assert store_routes.heal(box.c, now=1000.0) is None       # still signed out: nothing to do
    box.sign_in()
    out = store_routes.heal(box.c, now=2000.0)
    assert out["get"] == "routed" and out["tailnet"] == "routed" and out["ports"] == [8796], out
    assert si.served_origins(HOST) == {ORIGIN}
    runs = box.store_data_runs
    assert store_routes.heal(box.c, now=9000.0) is None       # routes there: the watch does nothing more
    assert box.store_data_runs == runs


def test_another_origin_is_still_refused(box, listener):
    install_signed_out(box)
    box.sign_in()
    assert listener(f"https://{HOST}:9119") == (403, {"error": "wrong origin"})
    assert listener("https://evil.example") == (403, {"error": "wrong origin"})


def test_a_different_handler_on_the_path_is_never_replaced(box, listener):
    box.handlers = {"/": "http://127.0.0.1:8796", GET_ROUTE: "http://127.0.0.1:9999"}
    install_signed_out(box)
    box.sign_in()
    assert listener() == (403, {"error": "wrong origin"})
    assert box.handler()[GET_ROUTE] == {"Proxy": "http://127.0.0.1:9999"}    # left untouched
    assert store_routes.heal(box.c, now=9e9) is None                         # and not retried: nothing it may fix


def test_a_failed_attempt_is_retried_at_most_once_a_minute(box, listener, monkeypatch):
    install_signed_out(box)
    box.sign_in()
    box.serve_fails = True
    clock = [5000.0]
    monkeypatch.setattr(store_routes.time, "monotonic", lambda: clock[0])
    assert listener() == (403, {"error": "wrong origin"})
    runs = box.store_data_runs
    for _ in range(5):                                       # more taps within the minute: no new attempt
        clock[0] += 10
        assert listener() == (403, {"error": "wrong origin"})
    assert box.store_data_runs == runs
    box.serve_fails = False
    clock[0] += 60                                           # a minute after the last attempt: one more, and it works
    assert listener() == (200, {"reached": "_updates"})
    assert box.store_data_runs == runs + 1


def test_a_partial_publish_keeps_healing_every_route_on_every_shell_port(box):
    """Store Get on the shell port alone isn't healed: Store data and an owner alias (443) still lack routes."""
    install_signed_out(box)
    box.sign_in()
    box.cfg["TCP"]["443"] = {"HTTPS": True}
    box.cfg["Web"][f"{HOST}:443"] = {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8796"}}}
    box.handler()[GET_ROUTE] = {"Proxy": "http://127.0.0.1:7791"}
    assert si.served_origins(HOST) == {ORIGIN}
    assert store_routes.missing(box.c)
    out = store_routes.heal(box.c, now=100.0)
    assert out["ports"] == [443, 8796] and out["get"] == out["tailnet"] == "routed", out
    for port in (443, 8796):
        assert {"/wizard-os-home/store-data", GET_ROUTE} <= set(box.handler(port))
    assert not store_routes.missing(box.c)


def test_attempts_are_single_flight(box):
    install_signed_out(box)
    box.sign_in()
    assert store_routes._lock.acquire(blocking=False)        # an attempt is running
    try:
        assert store_routes.heal(box.c, now=1.0) is None
        assert GET_ROUTE not in box.handler()
    finally:
        store_routes._lock.release()
    assert store_routes.heal(box.c, now=2.0)["get"] == "routed"


def test_wam_serve_starts_the_watch():
    src = open(cli.__file__).read()
    serve = src[src.index('elif args.cmd == "serve":'):]
    assert "store_routes.start_watch(c)" in serve[:serve.index("srv.serve_forever()")]
