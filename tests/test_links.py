"""wam links: app pages go on the owner's tailnet with stock `tailscale serve`, never the admin page or services."""
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from wam import links  # noqa: E402

REG = {"apps": [
    {"id": "wizard-shell", "name": "Wizard", "category": "interface", "status": "running",
     "view": {"url": "http://127.0.0.1:8796/wizard-ux/"}},
    {"id": "files", "name": "Files", "category": "system", "status": "running", "view": {"url": "http://127.0.0.1:8794/files/"}},
    {"id": "secret-drop", "name": "Secret Drop", "category": "system", "status": "running", "view": None},
    {"id": "stopped-app", "name": "Stopped", "category": "app", "status": "stopped", "view": {"url": "http://127.0.0.1:8800/"}},
    {"id": "admin", "name": "Admin", "category": "system", "status": "running", "view": {"url": "http://127.0.0.1:8480/"}},
]}


@pytest.fixture
def fake_tailscale(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    state = tmp_path / "state"
    state.write_text(json.dumps({"BackendState": "Running", "Self": {"DNSName": "box.tail1234.ts.net."}}))
    served = tmp_path / "served"
    served.write_text(json.dumps({"TCP": {"8794": {"HTTPS": True}}, "Web": {
        "box.tail1234.ts.net:8794": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8794"}}}}}))
    (bin_dir / "tailscale").write_text(f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
p = Path({str(served)!r})
with open({str(calls)!r}, 'a') as f: f.write(' '.join(args) + '\\n')
if args[:2] == ['status', '--json']:
    print(Path({str(state)!r}).read_text())
elif args[:2] == ['serve', 'status']:
    print(p.read_text())
elif args[0] == 'serve' and args[-1] == 'off':
    if os.environ.get('SERVE_OFF_RC'): sys.exit(int(os.environ['SERVE_OFF_RC']))
    d = json.loads(p.read_text())
    port = next(a.split('=',1)[1] for a in args if a.startswith('--https='))
    path = next(a.split('=',1)[1] for a in args if a.startswith('--set-path='))
    h = d['Web']['box.tail1234.ts.net:'+port]['Handlers']
    for k in {{path, path.rstrip('/')}}: h.pop(k, None)
    p.write_text(json.dumps(d))
elif args[:2] == ['serve', '--bg']:
    if os.environ.get('SERVE_RC'): sys.exit(int(os.environ['SERVE_RC']))
    d = json.loads(p.read_text())
    port = next(a.split('=',1)[1] for a in args if a.startswith('--https='))
    path = next((a.split('=',1)[1] for a in args if a.startswith('--set-path=')), '/')
    d.setdefault('TCP', {{}})[port] = {{'HTTPS': True}}
    d.setdefault('Web', {{}}).setdefault('box.tail1234.ts.net:'+port, {{}}).setdefault('Handlers', {{}})[path] = {{'Proxy': args[-1]}}
    p.write_text(json.dumps(d))
""")
    (bin_dir / "tailscale").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    return calls, state


def test_publishes_only_app_pages_shell_first(tmp_path, fake_tailscale):
    calls, _ = fake_tailscale
    res = links.publish(REG, tmp_path / "home", {"wizard-shell"})
    assert [l["id"] for l in res["links"]] == ["wizard-shell", "files"]
    assert res["links"][0]["url"] == "https://box.tail1234.ts.net:8796/wizard-ux/"
    assert res["links"][1]["url"] == "https://box.tail1234.ts.net:8796/files/"
    assert res["links"][1]["open"] == "/files/"
    assert res["links"][1]["gateway_strip"] is False
    log = calls.read_text()
    assert "serve --bg --https=8796 http://127.0.0.1:8796" in log
    assert "--https=8794" not in log          # already served: left alone
    for never in ("8480", "8800", "funnel"):  # admin page, stopped app, Funnel
        assert never not in log
    saved = json.loads((tmp_path / "home" / "links.json").read_text())
    assert saved["links"] == res["links"]


@pytest.mark.parametrize("who", ["messenger", "wizard-shell"])
def test_an_app_or_shell_mid_restart_keeps_its_same_origin_path(tmp_path, fake_tailscale, who):
    """A registry written while an app (or the shell) restarts must not move the app off its /<id>/ path."""
    reg = {"apps": [dict(a) for a in REG["apps"]] + [
        {"id": "messenger", "name": "Messenger", "category": "app", "status": "running",
         "view": {"url": "http://127.0.0.1:9245/"}}]}
    next(a for a in reg["apps"] if a["id"] == who)["status"] = "restarting"
    res = links.publish(reg, tmp_path / "home", {"wizard-shell"})
    m = next(l for l in res["links"] if l["id"] == "messenger")
    assert m["open"] == "/messenger/" and m["url"].startswith("https://") and m["url"].endswith(":8796/messenger/")
    links.apply_to_registry(reg, tmp_path / "home")
    assert next(a for a in reg["apps"] if a["id"] == "messenger")["view"]["url"] == "/messenger/"
    assert "8800" not in fake_tailscale[0].read_text()   # a stopped app still isn't published


def test_owner_unix_gateway_keeps_the_app_on_its_wizard_path(tmp_path, fake_tailscale):
    """Messenger's owner ingress (a Unix-socket Serve route the owner set) must not push the app onto its raw port."""
    calls, _ = fake_tailscale
    served = tmp_path / "served"
    d = json.loads(served.read_text())
    d["TCP"]["8796"] = {"HTTPS": True}
    d["Web"]["box.tail1234.ts.net:8796"] = {"Handlers": {
        "/": {"Proxy": "http://127.0.0.1:8796"},
        "/messenger": {"Proxy": "unix:/home/o/.wizard-os/messenger-owner/ingress.sock"}}}
    served.write_text(json.dumps(d))
    reg = {"apps": [dict(a) for a in REG["apps"]] + [
        {"id": "messenger", "name": "Messenger", "category": "app", "status": "running",
         "view": {"url": "http://127.0.0.1:9245/"}}]}
    res = links.publish(reg, tmp_path / "home", {"wizard-shell"})
    m = next(l for l in res["links"] if l["id"] == "messenger")
    assert m["open"] == "/messenger/" and not res.get("gateway_skipped")
    assert "--set-path=/messenger/" not in calls.read_text()        # the owner's route is never replaced
    links.apply_to_registry(reg, tmp_path / "home")
    assert next(a for a in reg["apps"] if a["id"] == "messenger")["view"]["url"] == "/messenger/"


def test_a_stale_serve_read_does_not_move_an_owner_fronted_app(tmp_path, fake_tailscale, monkeypatch):
    """One Serve read that misses the owner's gateway (Serve mid-rewrite) must not push Messenger onto its port."""
    real = links.serve_status
    owner = {"Proxy": "unix:/home/o/.wizard-os/messenger-owner/ingress.sock"}
    state = {"stale": True}   # Serve looks mid-rewrite until wam pauses and reads it again

    def flaky():
        d = real()
        d.setdefault("TCP", {})["8796"] = {"HTTPS": True}
        site = d.setdefault("Web", {}).setdefault("box.tail1234.ts.net:8796", {}).setdefault("Handlers", {})
        site.setdefault("/", {"Proxy": "http://127.0.0.1:8796"})
        site["/messenger"] = {"Proxy": "http://127.0.0.1:1"} if state["stale"] else owner
        return d

    monkeypatch.setattr(links, "serve_status", flaky)
    monkeypatch.setattr(links.time, "sleep", lambda _s: state.update(stale=False))
    reg = {"apps": [{"id": "wizard-shell", "name": "Wizard", "category": "interface", "status": "running",
                     "view": {"url": "http://127.0.0.1:8796/wizard-ux/"}},
                    {"id": "messenger", "name": "Messenger", "category": "app", "status": "running",
                     "view": {"url": "http://127.0.0.1:9245/"}}]}
    res = links.publish(reg, tmp_path / "home", {"wizard-shell"})
    assert next(l for l in res["links"] if l["id"] == "messenger")["open"] == "/messenger/"
    assert not res.get("gateway_skipped")


MESSENGER = {"id": "messenger", "name": "Messenger", "category": "app", "status": "running",
             "view": {"url": "http://127.0.0.1:9245/"}}


def _published_once(tmp_path):
    """A box where Messenger already opens at /messenger/ (links.json from a good run)."""
    reg = {"apps": [dict(a) for a in REG["apps"]] + [dict(MESSENGER)]}
    res = links.publish(reg, tmp_path / "home", {"wizard-shell"})
    assert next(l for l in res["links"] if l["id"] == "messenger")["open"] == "/messenger/"
    return reg


def _messenger_view(reg, home):
    reg = json.loads(json.dumps(reg))
    links.apply_to_registry(reg, home)
    return next(a for a in reg["apps"] if a["id"] == "messenger")["view"]["url"]


def test_an_unreadable_serve_never_moves_a_published_app_to_its_raw_port(tmp_path, fake_tailscale, monkeypatch):
    """A busy box (installs, builds) made one `tailscale serve status` time out; Messenger fell back to :9245 and
    stayed there until someone ran `wam links` by hand. A read that fails says nothing about the routes."""
    reg = _published_once(tmp_path)
    real_run = links._run

    def busy(args, timeout=30):
        if args[1:3] == ["serve", "status"]:
            raise links.subprocess.TimeoutExpired(args, timeout)
        return real_run(args, timeout)

    monkeypatch.setattr(links, "_run", busy)
    res = links.publish(reg, tmp_path / "home", {"wizard-shell"})
    m = next(l for l in res["links"] if l["id"] == "messenger")
    assert m["open"] == "/messenger/" and res["kept"]["messenger"] == "serve unreadable"
    assert _messenger_view(reg, tmp_path / "home") == "/messenger/"


def test_without_a_previous_address_an_unreadable_serve_still_reports(tmp_path, fake_tailscale, monkeypatch):
    reg = {"apps": [dict(a) for a in REG["apps"]] + [dict(MESSENGER)]}
    calls = {"n": 0}
    real = links.serve_status

    def flaky():
        calls["n"] += 1
        if calls["n"] > 2:   # the shell's own route reads fine, the app's reads fail
            raise links.ServeUnavailable("could not read Tailscale Serve configuration")
        return real()

    monkeypatch.setattr(links, "serve_status", flaky)
    res = links.publish(reg, tmp_path / "home", {"wizard-shell"})
    assert "messenger" not in (res.get("kept") or {})
    assert res.get("gateway_skipped") or res.get("errors")


def test_shell_away_keeps_apps_on_their_wizard_paths(tmp_path, fake_tailscale):
    """The shell briefly stopped (my-release update) used to send every same-origin app back to its raw port."""
    reg = _published_once(tmp_path)
    next(a for a in reg["apps"] if a["id"] == "wizard-shell")["status"] = "stopped"
    res = links.publish(reg, tmp_path / "home", {"wizard-shell"})
    assert res["kept"]["messenger"] == "shell restarting"
    assert _messenger_view(reg, tmp_path / "home") == "/messenger/"


def _conflict_on_messenger(tmp_path, proxy="http://127.0.0.1:1"):
    served = tmp_path / "served"
    d = json.loads(served.read_text())
    d["Web"]["box.tail1234.ts.net:8796"]["Handlers"]["/messenger/"] = {"Proxy": proxy}
    served.write_text(json.dumps(d))


def test_a_conflict_never_silently_downgrades_a_same_origin_app(tmp_path, fake_tailscale, monkeypatch):
    """2 Nov: a route conflict on /messenger/ (seen as `gateway_skipped ... differs; left untouched`) rewrote
    Messenger's launcher to its raw :9245 port, a dead screen behind the owner gateway. Any conflict now keeps the
    Wizard path, leaves the other handler alone and says so in `errors`."""
    monkeypatch.setattr(links, "CONFLICT_RECHECK_S", 0)
    calls, _ = fake_tailscale
    reg = _published_once(tmp_path)
    _conflict_on_messenger(tmp_path)
    before = calls.read_text()
    res = links.publish(reg, tmp_path / "home", {"wizard-shell"})
    m = next(l for l in res["links"] if l["id"] == "messenger")
    assert m["open"] == "/messenger/" and res["kept"]["messenger"] == "route conflict"
    assert "kept /messenger/" in res["errors"]["messenger"] and "differs" in res["errors"]["messenger"]
    assert "--set-path=/messenger/" not in calls.read_text()[len(before):]       # the other handler is untouched
    served = json.loads((tmp_path / "served").read_text())
    assert served["Web"]["box.tail1234.ts.net:8796"]["Handlers"]["/messenger/"] == {"Proxy": "http://127.0.0.1:1"}
    assert _messenger_view(reg, tmp_path / "home") == "/messenger/"
    saved = json.loads((tmp_path / "home" / "links.json").read_text())
    assert saved["errors"]["messenger"].startswith("kept /messenger/")


def test_a_persistent_conflict_keeps_the_address_run_after_run_then_recovers(tmp_path, fake_tailscale, monkeypatch):
    monkeypatch.setattr(links, "CONFLICT_RECHECK_S", 0)
    reg = _published_once(tmp_path)
    _conflict_on_messenger(tmp_path)
    for _ in range(3):   # network watcher, installs, the API: every later refresh still sees the conflict
        res = links.publish(reg, tmp_path / "home", {"wizard-shell"})
        assert next(l for l in res["links"] if l["id"] == "messenger")["open"] == "/messenger/"
        assert _messenger_view(reg, tmp_path / "home") == "/messenger/"
    # the owner removes the other handler: the next refresh publishes Messenger normally, no error, nothing kept
    d = json.loads((tmp_path / "served").read_text())
    del d["Web"]["box.tail1234.ts.net:8796"]["Handlers"]["/messenger/"]
    (tmp_path / "served").write_text(json.dumps(d))
    res = links.publish(reg, tmp_path / "home", {"wizard-shell"})
    m = next(l for l in res["links"] if l["id"] == "messenger")
    assert m["open"] == "/messenger/" and "kept" not in m
    assert "messenger" not in res["errors"] and "messenger" not in (res.get("kept") or {})


@pytest.mark.parametrize("who", ["messenger", "wizard-shell"])
def test_a_conflict_during_an_app_or_shell_restart_keeps_the_address(tmp_path, fake_tailscale, monkeypatch, who):
    monkeypatch.setattr(links, "CONFLICT_RECHECK_S", 0)
    reg = _published_once(tmp_path)
    _conflict_on_messenger(tmp_path)
    next(a for a in reg["apps"] if a["id"] == who)["status"] = "restarting"
    links.publish(reg, tmp_path / "home", {"wizard-shell"})
    assert _messenger_view(reg, tmp_path / "home") == "/messenger/"


def test_a_wam_copy_that_cannot_see_the_owner_gateway_still_keeps_the_address(tmp_path, fake_tailscale, monkeypatch):
    """The 2 Nov writer: a Builder-bundle wam without 6f9cb93 read the owner's Unix ingress as a conflict."""
    monkeypatch.setattr(links, "CONFLICT_RECHECK_S", 0)
    reg = _published_once(tmp_path)
    _conflict_on_messenger(tmp_path, "unix:/home/o/.wizard-os/messenger-owner/ingress.sock")
    monkeypatch.setattr(links, "owner_fronted", lambda *a: False)
    links.publish(reg, tmp_path / "home", {"wizard-shell"})
    assert _messenger_view(reg, tmp_path / "home") == "/messenger/"


def test_without_links_json_the_registry_address_is_kept(tmp_path, fake_tailscale, monkeypatch):
    monkeypatch.setattr(links, "CONFLICT_RECHECK_S", 0)
    reg = _published_once(tmp_path)
    home = tmp_path / "home"
    (home / "apps.json").write_text(json.dumps({"apps": [{"id": "messenger", "view": {"url": "/messenger/"}}]}))
    known = links.registry_addresses(home)              # what `wam links` / installs read before write_registry
    (home / "apps.json").write_text(json.dumps({"apps": [{"id": "messenger", "view": {"url": "http://127.0.0.1:9245/"}}]}))
    (home / "links.json").unlink()
    _conflict_on_messenger(tmp_path)
    res = links.publish(reg, home, {"wizard-shell"}, known=known)
    m = next(l for l in res["links"] if l["id"] == "messenger")
    assert m["open"] == "/messenger/" and m["url"] == "https://box.tail1234.ts.net:8796/messenger/"
    assert m["name"] == "Messenger" and m["port"] == 9245


def test_a_held_address_is_advertised_on_the_current_wizard_origin(tmp_path, fake_tailscale, monkeypatch):
    """The box was renamed (or the shell moved port) since the last good run: the held link uses today's origin."""
    monkeypatch.setattr(links, "CONFLICT_RECHECK_S", 0)
    reg = _published_once(tmp_path)
    saved = json.loads((tmp_path / "home" / "links.json").read_text())
    for l in saved["links"]:
        l["url"] = str(l.get("url") or "").replace("box.tail1234", "old-name.tail1234")
    (tmp_path / "home" / "links.json").write_text(json.dumps(saved))
    _conflict_on_messenger(tmp_path)
    res = links.publish(reg, tmp_path / "home", {"wizard-shell"})
    assert next(l for l in res["links"] if l["id"] == "messenger")["url"] == "https://box.tail1234.ts.net:8796/messenger/"


def test_store_installs_read_the_registry_addresses_before_rebuilding_it(tmp_path, monkeypatch):
    """store_install._links must capture apps.json addresses before write_registry can overwrite them."""
    from wam import store_install, cli
    order = []
    monkeypatch.setattr(links, "registry_addresses", lambda home: order.append("read") or {"messenger": "/messenger/"})
    monkeypatch.setattr(cli, "write_registry", lambda c: order.append("write") or {"apps": []})
    monkeypatch.setattr(cli, "share_registry", lambda c: None)
    seen = {}
    monkeypatch.setattr(links, "publish", lambda reg, home, shell_ids, **kw: seen.update(kw) or {"links": [], "errors": {}})
    monkeypatch.setattr(links, "apply_to_registry", lambda reg, home: reg)
    from wam import registry as registry_mod
    monkeypatch.setattr(registry_mod, "write", lambda reg, home: None)
    store_install._links(type("C", (), {"home": tmp_path})())
    assert order[:2] == ["read", "write"] and seen["known"] == {"messenger": "/messenger/"}


def test_a_conflict_on_a_fresh_app_is_still_reported_with_its_own_port(tmp_path, fake_tailscale, monkeypatch):
    """Nothing to keep (never opened at a Wizard path): the app keeps its own port, as before."""
    monkeypatch.setattr(links, "CONFLICT_RECHECK_S", 0)
    d = json.loads((tmp_path / "served").read_text())
    d["TCP"]["8796"] = {"HTTPS": True}
    d["Web"]["box.tail1234.ts.net:8796"] = {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8796"},
                                                        "/messenger/": {"Proxy": "http://127.0.0.1:1"}}}
    (tmp_path / "served").write_text(json.dumps(d))
    reg = {"apps": [dict(a) for a in REG["apps"]] + [dict(MESSENGER)]}
    res = links.publish(reg, tmp_path / "home", {"wizard-shell"})
    assert next(l for l in res["links"] if l["id"] == "messenger")["open"].startswith("https://")
    assert "messenger" not in (res.get("kept") or {}) and res["gateway_skipped"]


def test_an_explicit_gateway_conflict_keeps_the_address_instead_of_loopback(tmp_path, fake_tailscale, monkeypatch):
    """A catalog gateway app whose route write fails used to drop out of links.json, leaving 127.0.0.1 as its view."""
    monkeypatch.setattr(links, "CONFLICT_RECHECK_S", 0)
    cat = tmp_path / "cat.json"
    cat.write_text(json.dumps({"schema": 1, "scope": "private-test", "apps": [
        {"id": "wisdom", "repo": "o/wisdom", "commit": "a" * 40, "gateway": {"path": "/wisdom/", "strip_prefix": True}}]}))
    monkeypatch.setenv("WAM_PRIVATE_CATALOG", str(cat))
    reg = {"apps": REG["apps"] + [{"id": "wisdom", "name": "Wisdom", "category": "app", "status": "running",
                                    "view": {"url": "http://127.0.0.1:9230/"}}]}
    links.publish(reg, tmp_path / "home", {"wizard-shell"})
    d = json.loads((tmp_path / "served").read_text())
    d["Web"]["box.tail1234.ts.net:8796"]["Handlers"]["/wisdom/"] = {"Proxy": "http://127.0.0.1:1"}
    (tmp_path / "served").write_text(json.dumps(d))
    res = links.publish(reg, tmp_path / "home", {"wizard-shell"})
    assert next(l for l in res["links"] if l["id"] == "wisdom")["open"] == "/wisdom/"
    assert res["errors"]["wisdom"].startswith("kept /wisdom/")
    r2 = json.loads(json.dumps(reg))
    links.apply_to_registry(r2, tmp_path / "home")
    assert next(a for a in r2["apps"] if a["id"] == "wisdom")["view"]["url"] == "/wisdom/"


def test_without_a_shell_nothing_is_held(tmp_path, fake_tailscale, monkeypatch):
    """The shell uninstalled: a Wizard path means nothing, so apps go back to their own ports."""
    reg = _published_once(tmp_path)
    reg["apps"] = [a for a in reg["apps"] if a["id"] != "wizard-shell"]
    res = links.publish(reg, tmp_path / "home", {"wizard-shell"})
    assert next(l for l in res["links"] if l["id"] == "messenger")["open"].startswith("https://")


def test_link_refreshes_never_overlap(tmp_path, fake_tailscale, monkeypatch):
    """Two installs finishing together each publish; interleaved runs raced Serve and links.json."""
    import threading
    import time as _t
    live, overlap = {"n": 0}, {"seen": False}
    real = links._publish

    def slow(*a, **k):
        live["n"] += 1
        overlap["seen"] |= live["n"] > 1
        _t.sleep(0.2)
        try:
            return real(*a, **k)
        finally:
            live["n"] -= 1

    monkeypatch.setattr(links, "_publish", slow)
    ts = [threading.Thread(target=links.publish, args=(REG, tmp_path / "home", {"wizard-shell"})) for _ in range(3)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not overlap["seen"]


def test_unpaired_box_gets_no_links_and_a_plain_note(tmp_path, fake_tailscale):
    calls, state = fake_tailscale
    state.write_text(json.dumps({"BackendState": "NeedsLogin", "Self": {"DNSName": ""}}))
    res = links.publish(REG, tmp_path / "home", {"wizard-shell"})
    assert res["links"] == [] and "tailscale up" in res["note"]
    assert "serve --bg" not in calls.read_text()
    assert "tailscale up" in links.describe(res)


def test_failed_serve_is_reported_not_listed(tmp_path, fake_tailscale, monkeypatch):
    monkeypatch.setenv("SERVE_RC", "1")
    which = links.shutil.which
    monkeypatch.setattr(links.shutil, "which", lambda name: None if name == "sudo" else which(name))
    res = links.publish(REG, tmp_path / "home", {"wizard-shell"})
    assert res["links"] == []
    assert "files" in res["errors"]
    assert "wizard-shell" in res["errors"]


def test_dry_run_changes_nothing(tmp_path, fake_tailscale):
    calls, _ = fake_tailscale
    res = links.publish(REG, tmp_path / "home", {"wizard-shell"}, apply=False)
    assert len(res["links"]) == 2
    assert "serve" not in calls.read_text()
    assert not (tmp_path / "home" / "links.json").exists()


def test_gateway_app_shares_shell_origin_and_registry_gets_openable_url(tmp_path, fake_tailscale, monkeypatch):
    """A private-test app with a catalog `gateway` path is served on the shell's tailnet port at that path (same
    origin as the shell), and apps.json then carries addresses a phone can open instead of 127.0.0.1."""
    calls, _ = fake_tailscale
    cat = tmp_path / "cat.json"
    cat.write_text(json.dumps({"schema": 1, "scope": "private-test", "apps": [
        {"id": "wisdom", "repo": "o/wisdom", "commit": "a" * 40, "gateway": {"path": "/wisdom/", "strip_prefix": True}}]}))
    monkeypatch.setenv("WAM_PRIVATE_CATALOG", str(cat))
    reg = {"apps": REG["apps"] + [{"id": "wisdom", "name": "Wisdom", "category": "app", "status": "running",
                                    "view": {"url": "http://127.0.0.1:9230/"}}]}
    res = links.publish(reg, tmp_path / "home", {"wizard-shell"})
    w = next(l for l in res["links"] if l["id"] == "wisdom")
    assert w["url"] == "https://box.tail1234.ts.net:8796/wisdom/" and w["open"] == "/wisdom/"
    log = calls.read_text()
    assert "serve --bg --https=8796 --set-path=/wisdom/ http://127.0.0.1:9230" in log
    assert "--https=9230" not in log                       # no port of its own
    links.apply_to_registry(reg, tmp_path / "home")
    by = {a["id"]: a for a in reg["apps"]}
    assert by["wisdom"]["view"] == {"url": "/wisdom/", "local": "http://127.0.0.1:9230/"}
    assert by["files"]["view"]["url"] == "/files/"
    assert by["stopped-app"]["view"] == {"url": "http://127.0.0.1:8800/"}   # not published: unchanged
    # re-running reads the box-only address, not the rewritten one
    assert {r["id"]: r["port"] for r in links.pages(reg)}["wisdom"] == 9230


def test_gateway_path_survives_a_run_without_the_catalog(tmp_path, fake_tailscale, monkeypatch):
    """Once published at /wisdom/, a later `wam links` without WAM_PRIVATE_CATALOG keeps it there."""
    cat = tmp_path / "cat.json"
    cat.write_text(json.dumps({"schema": 1, "scope": "private-test", "apps": [
        {"id": "wisdom", "repo": "o/wisdom", "commit": "a" * 40, "gateway": {"path": "/wisdom/", "strip_prefix": True}}]}))
    monkeypatch.setenv("WAM_PRIVATE_CATALOG", str(cat))
    reg = {"apps": REG["apps"] + [{"id": "wisdom", "name": "Wisdom", "category": "app", "status": "running",
                                    "view": {"url": "http://127.0.0.1:9230/"}}]}
    links.publish(reg, tmp_path / "home", {"wizard-shell"})
    monkeypatch.delenv("WAM_PRIVATE_CATALOG")
    res = links.publish(reg, tmp_path / "home", {"wizard-shell"})
    assert next(l for l in res["links"] if l["id"] == "wisdom")["open"] == "/wisdom/"


def test_no_tailscale_installed(tmp_path, monkeypatch):
    monkeypatch.setattr(links.shutil, "which", lambda _: None)
    res = links.publish(REG, tmp_path / "home")
    assert res["state"] == "missing" and res["links"] == []


def _reinstalled_box(tmp_path, claude_route="http://127.0.0.1:8799"):
    """#1683: a fresh install (no links.json) on a box whose Tailscale state kept the last install's Wizard-path
    routes, with the ports now handed out in a different order."""
    d = json.loads((tmp_path / "served").read_text())
    d["TCP"]["8796"] = {"HTTPS": True}
    d["Web"]["box.tail1234.ts.net:8796"] = {"Handlers": {
        "/": {"Proxy": "http://127.0.0.1:8796"},
        "/wizard-claude": {"Proxy": claude_route},
        "/connected-accounts": {"Proxy": "http://127.0.0.1:8800"},
        "/wizard-calendar": {"Proxy": "http://127.0.0.1:8804"},
        "/wizard-connection-router": {"Proxy": "http://127.0.0.1:8802"},
        "/owner-thing": {"Proxy": "http://127.0.0.1:9999"}}}
    (tmp_path / "served").write_text(json.dumps(d))

    def app(i, port):
        return {"id": i, "name": i, "category": "app", "status": "running",
                "view": {"url": f"http://127.0.0.1:{port}/"}}
    return {"apps": [dict(REG["apps"][0]), app("connected-accounts", 8799), app("wizard-claude", 8800),
                     app("wizard-calendar", 8802), app("wizard-connection-router", 8804)]}


def _handlers(tmp_path):
    return json.loads((tmp_path / "served").read_text())["Web"]["box.tail1234.ts.net:8796"]["Handlers"]


def test_a_reinstall_takes_back_wams_own_stale_wizard_paths(tmp_path, fake_tailscale, monkeypatch):
    monkeypatch.setattr(links, "CONFLICT_RECHECK_S", 0)
    calls, _ = fake_tailscale
    reg = _reinstalled_box(tmp_path)
    home = tmp_path / "home"
    res = links.publish(reg, home, {"wizard-shell"})
    links.apply_to_registry(reg, home)
    views = {a["id"]: a["view"]["url"] for a in reg["apps"]}
    assert views["wizard-claude"] == "/wizard-claude/"
    assert views["connected-accounts"] == "/connected-accounts/"
    assert views["wizard-calendar"] == "/wizard-calendar/"
    assert views["wizard-connection-router"] == "/wizard-connection-router/"
    h = _handlers(tmp_path)
    assert h["/wizard-claude/"] == {"Proxy": "http://127.0.0.1:8800"}
    assert h["/connected-accounts/"] == {"Proxy": "http://127.0.0.1:8799"}
    assert h["/owner-thing"] == {"Proxy": "http://127.0.0.1:9999"}        # not wam's: untouched
    assert not res["errors"] and not res.get("gateway_skipped") and not res.get("not_in_wizard")
    assert res["replaced"]["8796/wizard-claude/"] == "http://127.0.0.1:8799 (now connected-accounts)"
    assert "serve --https=8796 --set-path=/wizard-claude/ off" in calls.read_text()
    assert not any("frame_blocked" in a["view"] for a in reg["apps"])
    assert links.doctor_row(home) is None


@pytest.mark.parametrize("route", ["http://127.0.0.1:9999", "unix:/srv/owner/gw.sock", "http://127.0.0.1:8800/x"])
def test_a_route_that_is_not_wams_stays_and_the_page_says_why(tmp_path, fake_tailscale, monkeypatch, route):
    """Another port no app uses, an owner's socket gateway, or the app's own port: never taken over. The app then
    has no Wizard path, and the registry and wam doctor say why instead of handing the shell an unframeable page."""
    monkeypatch.setattr(links, "CONFLICT_RECHECK_S", 0)
    monkeypatch.setattr(links, "owner_fronted", lambda *a: False)
    calls, _ = fake_tailscale
    reg = _reinstalled_box(tmp_path, route)
    home = tmp_path / "home"
    res = links.publish(reg, home, {"wizard-shell"})
    links.apply_to_registry(reg, home)
    assert _handlers(tmp_path)["/wizard-claude"] == {"Proxy": route}
    assert "--set-path=/wizard-claude/ off" not in calls.read_text()
    claude = next(a for a in reg["apps"] if a["id"] == "wizard-claude")["view"]
    assert claude["url"] == "https://box.tail1234.ts.net:8800/"
    assert "/wizard-claude/" in claude["frame_blocked"] and "another Tailscale Serve route" in claude["frame_blocked"]
    name, ok, msg = links.doctor_row(home)
    assert ok is None and "wizard-claude: /wizard-claude/" in msg and "wam links" in msg
    assert set(res["not_in_wizard"]) == {"wizard-claude"}


def test_a_stale_route_that_cannot_be_removed_is_reported_not_forced(tmp_path, fake_tailscale, monkeypatch):
    monkeypatch.setattr(links, "CONFLICT_RECHECK_S", 0)
    monkeypatch.setenv("SERVE_OFF_RC", "1")
    reg = _reinstalled_box(tmp_path)
    res = links.publish(reg, tmp_path / "home", {"wizard-shell"})
    skipped = res["gateway_skipped"]["wizard-claude@8796"]
    assert "could not replace the old Serve route on 8796/wizard-claude/" in skipped
    assert _handlers(tmp_path)["/wizard-claude"] == {"Proxy": "http://127.0.0.1:8799"}
    assert "wizard-claude" in res["not_in_wizard"] and "replaced" not in res


def test_app_ports_reads_every_loopback_address():
    reg = {"apps": [{"id": "a", "view": {"url": "/a/", "local": "http://127.0.0.1:8801/"}},
                    {"id": "b", "view": None, "health": "http://127.0.0.1:8805/health",
                     "mcp": {"url": "http://localhost:8806/mcp"}}]}
    assert links.app_ports(reg) == {8801: "a", 8805: "b", 8806: "b"}
