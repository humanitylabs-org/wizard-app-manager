"""wizard-calendar#138: an app whose Tailscale Serve route got lost opens again by itself.

Before: app routes were made at install (or by a hand-run `wam links`) and never looked at again. Calendar's route was
gone, the launcher still opened /wizard-calendar/, and the Agent Service answered "This app opens here only on the box's
own Wizard address." while every other app opened.
"""
import json
import subprocess
from types import SimpleNamespace

import pytest

from wam import app_routes, cli, links

HOST = "box.example.ts.net"
CAL = "/wizard-calendar/"


def registry():
    """What registry.build gives before links are applied: loopback pages."""
    def app(app_id, port, path="/", **more):
        return {"id": app_id, "name": app_id, "category": "app", "status": "running",
                "view": {"url": f"http://127.0.0.1:{port}{path}"}, **more}
    return {"apps": [app("wizard-ux", 8796, "/wizard-os-home/", provides=["shell"]), app("wizard-calendar", 8799),
                     app("files", 8794, "/files/")]}


class Box:
    def __init__(self, home):
        self.c = SimpleNamespace(home=home, runtipi_root=None, port=7790)
        self.state, self.serve_fails, self.writes = "Running", False, []
        self.cfg = {"TCP": {"8796": {"HTTPS": True}},
                    "Web": {f"{HOST}:8796": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8796"}}}}}

    def tailnet(self):
        return {"state": self.state, "host": HOST if self.state == "Running" else ""}

    def run(self, args, timeout=None):
        assert args[:3] == ["tailscale", "serve", "--bg"], args
        self.writes.append(args)
        if self.serve_fails:
            return subprocess.CompletedProcess(args, 1, "", "tailscaled busy")
        port = args[3].split("=", 1)[1]
        path = args[4].split("=", 1)[1] if args[4].startswith("--set-path=") else "/"
        self.cfg["TCP"][port] = {"HTTPS": True}
        self.handlers(port)[path] = {"Proxy": args[-1]}
        return subprocess.CompletedProcess(args, 0, "", "")

    def handlers(self, port=8796):
        return self.cfg["Web"].setdefault(f"{HOST}:{port}", {"Handlers": {}})["Handlers"]

    def write_registry(self, c, rt=None):
        reg = links.apply_to_registry(registry(), c.home)
        (c.home / "apps.json").write_text(json.dumps(reg))
        return json.loads(json.dumps(reg))


@pytest.fixture
def box(monkeypatch, tmp_path):
    b = Box(tmp_path)
    monkeypatch.setattr(app_routes, "_failed", {"routes": frozenset(), "at": 0.0, "pause": 0.0})
    monkeypatch.setattr(links, "CONFLICT_RECHECK_S", 0)
    monkeypatch.setattr(links, "tailnet", b.tailnet)
    monkeypatch.setattr(links, "serve_status", lambda: json.loads(json.dumps(b.cfg)))
    monkeypatch.setattr(links, "_run", b.run)
    monkeypatch.setattr(cli, "write_registry", b.write_registry)
    monkeypatch.setattr(cli, "share_registry", lambda c: True)
    return b


@pytest.fixture
def published(box):
    from wam import store_install
    store_install._links(box.c)     # what installing an app does
    assert {CAL, "/files/"} <= set(box.handlers())
    box.writes.clear()
    return box


def test_a_lost_route_is_put_back_and_the_others_are_not_touched(published):
    before = dict(published.handlers())
    del published.handlers()[CAL]
    said = []
    out = app_routes.heal(published.c, now=1000.0, log=said.append)
    assert published.handlers() == before
    assert out == {"restored": [("wizard-calendar", 8796, CAL)], "missing": []}
    assert [a[4] for a in published.writes] == [f"--set-path={CAL}"]
    assert "wizard-calendar" in said[0] and "put back" in said[0]


def test_nothing_is_written_while_every_route_is_there(published):
    saved = (published.c.home / "links.json").read_bytes()
    assert app_routes.heal(published.c, now=1.0) is None
    assert published.writes == [] and (published.c.home / "links.json").read_bytes() == saved


def test_every_address_the_wizard_opens_at_is_covered(published):
    published.cfg["TCP"]["443"] = {"HTTPS": True}
    published.handlers(443)["/"] = {"Proxy": "http://127.0.0.1:8796"}     # the phone's address, added later
    assert {r[:2] for r in app_routes.missing(published.c.home)} == {("wizard-calendar", 443), ("files", 443)}
    assert app_routes.heal(published.c, now=1.0)["missing"] == []
    assert {CAL, "/files/"} <= set(published.handlers(443))


def test_an_owners_own_route_is_left_alone(published):
    published.handlers()[CAL] = {"Proxy": "http://127.0.0.1:9999"}
    assert app_routes.heal(published.c, now=1.0) is None
    assert published.handlers()[CAL] == {"Proxy": "http://127.0.0.1:9999"}


def test_an_app_that_was_never_published_is_not_published_by_the_watch(box):
    box.write_registry(box.c)                   # installed before the Tailscale sign-in: loopback pages only
    assert app_routes.heal(box.c, now=1.0) is None
    assert box.writes == []


def test_a_repair_never_publishes_an_app_that_had_no_address(published):
    reg = json.loads((published.c.home / "apps.json").read_text())
    reg["apps"].append({**reg["apps"][1], "id": "contacts", "view": {"url": "http://127.0.0.1:8822/"}})
    (published.c.home / "apps.json").write_text(json.dumps(reg))
    before = json.loads(json.dumps(published.cfg))
    del published.handlers()[CAL]
    assert app_routes.heal(published.c, now=1.0)["missing"] == []
    assert published.cfg == before


def test_a_stopped_app_keeps_its_address_through_another_apps_repair(published):
    links_file, apps_file = published.c.home / "links.json", published.c.home / "apps.json"
    reg = json.loads(apps_file.read_text())
    reg["apps"][2]["status"] = "stopped"                    # files
    apps_file.write_text(json.dumps(reg))
    del published.handlers()[CAL]
    assert app_routes.heal(published.c, now=1.0)["missing"] == []
    assert {link["id"]: link.get("open") for link in json.loads(links_file.read_text())["links"]}["files"] == "/files/"
    # started again: the registry is rebuilt from the recipe and links.json, and the app still opens in Wizard
    assert published.write_registry(published.c)["apps"][2]["view"]["url"] == "/files/"


def test_the_shell_is_found_when_its_record_does_not_say_so(published):
    apps_file = published.c.home / "apps.json"
    reg = json.loads(apps_file.read_text())
    del reg["apps"][0]["provides"]
    apps_file.write_text(json.dumps(reg))
    del published.handlers()[CAL]
    assert app_routes.heal(published.c, now=1.0)["missing"] == []


@pytest.mark.parametrize("state", ["NeedsLogin", "Stopped", "unknown"])
def test_signed_out_or_unreadable_tailscale_changes_nothing(published, state):
    del published.handlers()[CAL]
    published.state = state
    assert app_routes.heal(published.c, now=1.0) is None
    assert published.writes == []


def test_unreadable_serve_changes_nothing(published, monkeypatch):
    def unreadable():
        raise links.ServeUnavailable("no")
    monkeypatch.setattr(links, "serve_status", unreadable)
    assert app_routes.heal(published.c, now=1.0) is None and published.writes == []


def test_a_refused_write_is_tried_again_with_growing_pauses_and_says_why(published):
    del published.handlers()[CAL]
    published.serve_fails = True
    said, tried = [], []
    for now in range(1000, 1000 + 3600, 60):      # an hour of watch ticks
        if app_routes.heal(published.c, now=float(now), log=said.append):
            tried.append(now - 1000)
    assert tried[:5] == [0, 60, 180, 420, 900] and tried[-1] - tried[-2] == app_routes.RETRY_MAX_S
    assert "still missing" in said[0] and "tailscaled busy" in said[0]
    published.serve_fails = False
    assert app_routes.heal(published.c, now=9000.0)["missing"] == []


def test_a_pause_for_one_app_never_holds_back_another(published):
    del published.handlers()[CAL]
    published.serve_fails = True
    app_routes.heal(published.c, now=1000.0)
    published.serve_fails = False
    del published.handlers()["/files/"]
    assert app_routes.heal(published.c, now=1001.0)["missing"] == []
    assert {CAL, "/files/"} <= set(published.handlers())


def test_a_repair_leaves_the_registry_and_the_links_as_they_were(published):
    files = [published.c.home / n for n in ("apps.json", "links.json")]
    before = [json.loads(f.read_text()) for f in files]
    del published.handlers()[CAL]
    app_routes.heal(published.c, now=1.0)
    assert [json.loads(f.read_text()) for f in files] == before


def test_an_app_installed_while_the_repair_waits_keeps_its_address(published, monkeypatch):
    """The install holds the link lock; the repair must read the registry only once it has the lock."""
    from contextlib import contextmanager
    real = links._publish_lock

    @contextmanager
    def install_finishes_first(home):
        monkeypatch.setattr(links, "_publish_lock", real)
        reg = registry()
        reg["apps"].append({**reg["apps"][1], "id": "contacts", "view": {"url": "http://127.0.0.1:8822/"}})
        links.publish(reg, home, {"wizard-ux"})
        (home / "apps.json").write_text(json.dumps(links.apply_to_registry(reg, home)))
        del published.handlers()[CAL]
        with real(home):
            yield
    del published.handlers()[CAL]
    monkeypatch.setattr(links, "_publish_lock", install_finishes_first)
    assert app_routes.heal(published.c, now=1.0)["missing"] == []
    saved = json.loads((published.c.home / "links.json").read_text())["links"]
    assert {"contacts", "wizard-calendar", "files"} <= {link["id"] for link in saved}


def test_a_running_backup_import_is_left_alone(published, tmp_path):
    from wam import restore_lock
    del published.handlers()[CAL]
    published.c.runtipi_root = tmp_path / "runtipi"
    published.c.runtipi_root.mkdir()
    with restore_lock.replacing(published.c.runtipi_root):
        assert app_routes.heal(published.c, now=1.0) is None and published.writes == []
    assert app_routes.heal(published.c, now=2.0)["missing"] == []


def test_doctor_names_the_app_only_while_its_route_is_missing(published):
    assert app_routes.doctor_row(published.c.home) is None
    del published.handlers()[CAL]
    name, ok, text = app_routes.doctor_row(published.c.home)
    assert name == app_routes.ROW and ok is None and "wizard-calendar" in text and "files" not in text


def test_wam_serve_starts_the_watch():
    src = open(cli.__file__).read()
    serve = src[src.index('elif args.cmd == "serve":'):]
    assert "app_routes.start_watch(c)" in serve[:serve.index("srv.serve_forever()")]
