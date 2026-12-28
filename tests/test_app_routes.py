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
    files = [published.c.home / n for n in ("apps.json", "links.json")]
    saved = [(f.read_bytes(), f.stat().st_mtime_ns) for f in files]
    del published.handlers()[CAL]
    said = []
    out = app_routes.heal(published.c, now=1000.0, log=said.append)
    assert published.handlers() == before
    assert [r[:3] for r in out["restored"]] == [("wizard-calendar", 8796, CAL)] and out["missing"] == []
    assert [(f.read_bytes(), f.stat().st_mtime_ns) for f in files] == saved   # addresses aren't rewritten
    assert [a[4] for a in published.writes] == [f"--set-path={CAL}"]
    assert "wizard-calendar" in said[0] and "put back" in said[0]


def test_nothing_is_written_while_every_route_is_there(published):
    saved = (published.c.home / "links.json").read_bytes()
    assert app_routes.heal(published.c, now=1.0) is None
    assert published.writes == [] and (published.c.home / "links.json").read_bytes() == saved


def test_every_address_the_wizard_opens_at_is_covered(published):
    published.cfg["TCP"]["443"] = {"HTTPS": True}
    assert app_routes.heal(published.c, now=1.0) is None                 # a port the Wizard isn't served on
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


@pytest.mark.parametrize("state", ["missing", "NeedsLogin", "Stopped"])
def test_a_box_that_is_not_signed_in_has_nothing_to_repair(published, state):
    del published.handlers()[CAL]
    published.state = state
    assert app_routes.heal(published.c, now=1.0) is None and published.writes == []
    assert app_routes.doctor_row(published.c.home) is None


def test_unreadable_tailscale_changes_nothing_and_is_not_called_fine(published, monkeypatch):
    del published.handlers()[CAL]
    published.state = "unknown"
    assert app_routes.heal(published.c, now=1.0) is None and published.writes == []
    assert "not checked" in app_routes.doctor_row(published.c.home)[2]
    published.state = "Running"

    def unreadable():
        raise links.ServeUnavailable("tailscaled busy")
    monkeypatch.setattr(links, "serve_status", unreadable)
    assert app_routes.heal(published.c, now=1.0) is None and published.writes == []
    assert "tailscaled busy" in app_routes.doctor_row(published.c.home)[2]


def test_tailscale_going_away_halfway_is_never_reported_as_put_back(published, monkeypatch):
    saved = (published.c.home / "links.json").read_bytes()
    del published.handlers()[CAL], published.handlers()["/files/"]
    real, said = links.serve_status, []

    def gone_after_the_first_write():
        if published.writes:
            raise links.ServeUnavailable("could not read Tailscale Serve configuration")
        return real()
    monkeypatch.setattr(links, "serve_status", gone_after_the_first_write)
    out = app_routes.heal(published.c, now=1.0, log=said.append)
    assert out["restored"] == [] and {r.app for r in out["missing"]} == {"files", "wizard-calendar"}
    assert len(published.writes) == 1 and not any("put back" in m for m in said)
    assert (published.c.home / "links.json").read_bytes() == saved


def test_the_wizard_itself_turned_off_in_serve_is_not_half_turned_on(published):
    published.cfg.update(TCP={}, Web={})          # `tailscale serve reset`
    assert app_routes.heal(published.c, now=1.0) is None and published.writes == []


def test_a_shell_whose_own_link_was_never_saved_keeps_working(published):
    """Its Serve write failed at install, so links.json has no shell and apps.json has its loopback page."""
    links_file, apps_file = published.c.home / "links.json", published.c.home / "apps.json"
    saved = json.loads(links_file.read_text())
    saved["links"] = [link for link in saved["links"] if link["id"] != "wizard-ux"]
    links_file.write_text(json.dumps(saved))
    published.write_registry(published.c)
    assert json.loads(apps_file.read_text())["apps"][0]["view"]["url"].startswith("http://127.0.0.1")
    before = [links_file.read_bytes(), apps_file.read_bytes()]
    del published.handlers()[CAL]
    assert [r.app for r in app_routes.heal(published.c, now=1.0)["restored"]] == ["wizard-calendar"]
    assert [links_file.read_bytes(), apps_file.read_bytes()] == before


def test_an_owner_proof_app_goes_back_through_its_edge_or_not_at_all(published, monkeypatch):
    from wam import owner_proof
    apps_file = published.c.home / "apps.json"
    reg = json.loads(apps_file.read_text())
    reg["apps"][1]["owner_proof"] = {"version": 1}
    apps_file.write_text(json.dumps(reg))
    monkeypatch.setattr(owner_proof, "enabled", lambda home: True)
    monkeypatch.setattr(owner_proof, "edge_target", lambda home, app_id: None)
    del published.handlers()[CAL]
    out = app_routes.heal(published.c, now=1.0)
    assert published.writes == [] and "owner edge" in out["missing"][0].why
    monkeypatch.setattr(owner_proof, "edge_target", lambda home, app_id: "unix:/x/cal.sock")
    assert app_routes.heal(published.c, now=1000.0)["missing"] == []
    assert published.handlers()[CAL] == {"Proxy": "unix:/x/cal.sock"}


def test_a_refused_write_is_tried_again_with_growing_pauses_and_says_why(published):
    del published.handlers()[CAL]
    published.serve_fails = True
    said, tried = [], []
    for now in range(1000, 1000 + 3600, 60):      # an hour of watch ticks
        if app_routes.heal(published.c, now=float(now), log=said.append):
            tried.append(now - 1000)
    assert tried[:5] == [0, 60, 180, 420, 900] and tried[-1] - tried[-2] == app_routes.RETRY_MAX_S
    assert "no route" in said[0] and "tailscaled busy" in said[0]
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


def test_an_install_that_finishes_first_is_not_done_twice(published, monkeypatch):
    """The install holds the link lock and puts the route back itself; the repair looks again once it has the lock."""
    from contextlib import contextmanager
    lost = published.handlers().pop(CAL)

    @contextmanager
    def install_finishes_first(home):
        published.handlers()[CAL] = lost
        yield
    monkeypatch.setattr(links, "_publish_lock", install_finishes_first)
    assert app_routes.heal(published.c, now=1.0) is None and published.writes == []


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
