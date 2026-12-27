"""wizard-agent-service#1035: scheduled app checks are approved only by the owner's own device, through the Store
listener, which adds a key the Agent Service checks. Real HTTP on both sides."""
import json
import stat
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from wam import app_checks, cli, gateway_keys, store_install as si
from test_gateway_key_producer import LocalFiles
from test_store_install import GW, _gateway, _get, _post


class Service:
    """An Agent Service that answers like server/app-checks.mjs: 404 off, 403 without the door's key."""

    def __init__(self, gw: Path, on=True):
        self.on, self.seen = on, []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):  # noqa: N802
                body = self.rfile.read(int(self.headers["Content-Length"]))
                usable = gw.is_file() and stat.S_IMODE(gw.stat().st_mode) == 0o600   # agent-bridge.mjs createGatewayGrants
                key = json.loads(gw.read_text()).get("owner_door") if usable else None
                outer.seen.append((self.path, self.headers.get(app_checks.HEADER), self.headers.get("Origin"), body))
                code, out = (404, {"error": "not_found"}) if not outer.on else \
                    (200, {"checks": []}) if key and self.headers.get(app_checks.HEADER) == key else (403, {"error": "owner_door_required"})
                raw = json.dumps(out).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.origin = f"http://127.0.0.1:{self.srv.server_address[1]}"


def _box(monkeypatch, tmp_path, on=True):
    from wam import feature_switches as fs
    root = tmp_path / "runtipi"
    (root / "apps" / "wizardapps" / "wizard-agent-service").mkdir(parents=True)
    os_home = root / "app-data" / "wizardapps" / "wizard-agent-service" / "data" / "wizard-os"
    os_home.mkdir(parents=True)
    gw = os_home / "grants" / "agent-service.json"
    service, files = Service(gw, on), LocalFiles()
    monkeypatch.setattr(gateway_keys, "RuntipiFiles", lambda root: files)
    monkeypatch.setattr(fs, "service_origin", lambda home=None, timeout=2: service.origin)
    srv = _gateway(monkeypatch, tmp_path)
    cli.GatewayStoreHandler.cfg.runtipi_root = root
    return srv, service, gw, files


def test_the_owners_device_gets_through_with_a_key_made_once(monkeypatch, tmp_path):
    srv, service, gw, files = _box(monkeypatch, tmp_path)
    gw.parent.mkdir()
    gw.write_text(json.dumps({"outgoing": {"money": "ab" * 32}}))
    try:
        assert _post(srv, "/_app-checks", GW, {"op": "list"}) == (200, {"checks": []})
        doc = json.loads(gw.read_text())
        assert app_checks.KEY.fullmatch(doc["owner_door"]) and doc["outgoing"] == {"money": "ab" * 32}
        assert [w[1] for w in files.writes] == [0o600]
        assert _post(srv, "/_app-checks", GW, {"op": "list"})[0] == 200 and len(files.writes) == 1
        assert [s[1] for s in service.seen] == [None, doc["owner_door"], doc["owner_door"]]
        assert service.seen[0][0] == "/wizard/v1/app-checks" and all(s[2] is None for s in service.seen)
        assert json.loads(service.seen[-1][3]) == {"op": "list"}
    finally:
        srv.shutdown()


def test_a_get_reads_the_list_and_the_actions(monkeypatch, tmp_path):
    srv, service, gw, _ = _box(monkeypatch, tmp_path)
    try:
        assert _get(srv, "/_app-checks", GW) == (200, {"checks": []})
        assert _get(srv, "/_app-checks?op=actions", GW)[0] == 200
        assert [json.loads(s[3]) for s in service.seen[1:]] == [{"op": "list"}, {"op": "actions"}]
    finally:
        srv.shutdown()


def test_a_program_on_the_box_a_page_and_another_person_never_reach_the_service(monkeypatch, tmp_path):
    srv, service, gw, _ = _box(monkeypatch, tmp_path)
    try:
        for hdrs in ({**GW, "X-Forwarded-For": "100.64.0.1"}, {k: v for k, v in GW.items() if k != "X-Forwarded-For"},
                     {**GW, "Origin": "https://evil.example"}, {**GW, "Tailscale-User-Login": "guest@x.com"},
                     {k: v for k, v in GW.items() if k != "X-Wizard-Store"},
                     {k: v for k, v in GW.items() if k != "X-Wizard-Store-Proof"}):
            assert _post(srv, "/_app-checks", hdrs, {"op": "list"})[0] == 403
        for hdrs in ({**GW, "X-Forwarded-For": "100.64.0.1"}, {k: v for k, v in GW.items() if k != "X-Forwarded-For"},
                     {**GW, "Tailscale-User-Login": "guest@x.com"}, {k: v for k, v in GW.items() if k != "X-Wizard-Store-Proof"}):
            assert _get(srv, "/_app-checks", hdrs)[0] == 403
            assert _get(srv, "/_app-checks?op=actions", hdrs)[0] == 403
        for op in ("run", "approve", "preview", "remove", "x"):
            assert _get(srv, "/_app-checks?op=" + op, GW)[0] == 405
        assert service.seen == [] and not gw.exists()
    finally:
        srv.shutdown()


def test_the_switch_off_writes_nothing(monkeypatch, tmp_path):
    srv, service, gw, files = _box(monkeypatch, tmp_path, on=False)
    try:
        assert _post(srv, "/_app-checks", GW, {"op": "list"}) == (404, {"error": "not_found"})
        assert files.writes == [] and not gw.exists()
    finally:
        srv.shutdown()


def test_the_gateway_key_sync_keeps_the_door_key(monkeypatch, tmp_path):
    srv, service, gw, files = _box(monkeypatch, tmp_path)
    try:
        assert _post(srv, "/_app-checks", GW, {"op": "list"})[0] == 200
        key = json.loads(gw.read_text())["owner_door"]
        reg = {"apps": [{"id": "wizard-agent-service", "urn": "wizard-agent-service:wizardapps"}]}
        gateway_keys.sync(reg, tmp_path, cli.GatewayStoreHandler.cfg.runtipi_root, files=files)
        assert json.loads(gw.read_text())["owner_door"] == key
    finally:
        srv.shutdown()


def test_a_key_file_opened_up_by_a_restart_is_put_right_with_the_same_key(monkeypatch, tmp_path):
    srv, service, gw, files = _box(monkeypatch, tmp_path)
    try:
        assert _post(srv, "/_app-checks", GW, {"op": "list"})[0] == 200
        key = json.loads(gw.read_text())["owner_door"]
        gw.chmod(0o777)
        assert _post(srv, "/_app-checks", GW, {"op": "list"})[0] == 200
        assert json.loads(gw.read_text())["owner_door"] == key and stat.S_IMODE(gw.stat().st_mode) == 0o600
    finally:
        srv.shutdown()


def test_no_service_and_a_broken_key_file_fail_closed(monkeypatch, tmp_path):
    srv, service, gw, files = _box(monkeypatch, tmp_path)
    gw.parent.mkdir()
    gw.write_text("{broken")
    try:
        # The fake can't read the file either: no key, so nothing gets through and the file is left alone.
        assert app_checks.door_key(tmp_path, cli.GatewayStoreHandler.cfg.runtipi_root, mint=True) == ""
        assert gw.read_text() == "{broken" and files.writes == []
        from wam import feature_switches as fs
        monkeypatch.setattr(fs, "service_origin", lambda home=None, timeout=2: None)
        assert _post(srv, "/_app-checks", GW, {"op": "list"})[0] == 503
    finally:
        srv.shutdown()
