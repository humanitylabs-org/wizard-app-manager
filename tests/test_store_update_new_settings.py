"""#1655: a Store Update (and an agent-build update, and `wam app update <id>`) fills the settings a new version newly
requires the same way the hourly app-update run does (app_updates.reconcile_settings, #582), instead of Runtipi
failing it with "Variable ... is required". A setting only the owner can give stops it with nothing changed."""
import json
from types import SimpleNamespace

import pytest

from wam import app_updates as au, cli, private, registry, store_selection as ss

PIN = "a" * 40
APP = "tinfoil-demo"
ENTRY = {"id": APP, "repo": "org/tinfoil-demo", "commit": PIN, "uses": ["hermes-agent"]}
PASSWORD = {"type": "password", "label": "Hermes Agent dashboard password", "required": True, "min": 16,
            "env_variable": "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD"}
API_KEY = {"type": "text", "label": "API key", "env_variable": "DEMO_API_KEY", "required": True, "hint": "from demo"}
SAVED = {"openPort": False, "exposed": False, "exposedLocal": False, "KEPT": "owner value"}


class FakeRuntipi:
    def __init__(self):
        self.config = dict(SAVED)
        self.patched = []

    def app(self, urn):
        return {"app": {"config": self.config, "version": 58, "status": "running"}}

    def req(self, method, path, body=None, timeout=None):
        self.patched.append((method, path, body))
        self.config = body


@pytest.fixture
def box(tmp_path, monkeypatch):
    c = SimpleNamespace(home=tmp_path / "home", runtipi_root=tmp_path, index="https://index.test",
                        secrets=tmp_path / "secrets", runtipi=lambda: None)
    c.home.mkdir()
    rt = FakeRuntipi()
    installed = tmp_path / "apps/wizardapps" / APP
    installed.mkdir(parents=True)
    (installed / ".wizard-source").write_text(json.dumps({"repo": ENTRY["repo"], "source": "standard"}))
    hermes = tmp_path / "app-data/wizardapps/hermes-agent"
    hermes.mkdir(parents=True)
    (hermes / "app.env").write_text("HERMES_DASHBOARD_BASIC_AUTH_PASSWORD=shared-dashboard-secret\n")
    monkeypatch.setattr(ss.test_catalog, "resolve", lambda app: None)
    monkeypatch.setattr(ss.index, "resolve", lambda index, ref: {**ENTRY, "install": {"commit": PIN}})
    monkeypatch.setattr(ss.index, "search", lambda *a, **k: [ENTRY])
    monkeypatch.setattr(cli, "installed_ids", lambda rt_: {APP})
    monkeypatch.setattr(registry, "app_meta", lambda *a: {"repo": ENTRY["repo"], "commit": "b" * 40})
    monkeypatch.setattr(cli, "write_registry", lambda c_: None)
    monkeypatch.setattr(au, "store_update", lambda c_, app, update, **kw: update())

    def recipe(fields):
        def prepare(root, store, repo, **kw):
            folder = root / "repos" / store / "apps" / APP
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "config.json").write_text(json.dumps({"id": APP, "tipi_version": 59, "form_fields": fields}))
            (folder / "wizard.md").write_text(f"---\nid: {APP}\nversion: 0.4.2\nuses: [hermes-agent]\n---\n")
            (folder / ".wizard-source").write_text(json.dumps({"repo": repo, "source": kw["source"]}))
            (folder / ".wizard-commit").write_text(PIN)
            return dict(ENTRY)
        monkeypatch.setattr(private, "prepare", prepare)
    seen = []

    def app_update(c_, app, settings=None, **kw):
        """Like cli._app_update once the update is admitted: the settings step, then Runtipi's own check."""
        seen.append(settings)
        missing = settings(rt, f"{app}:wizardapps") if settings else []
        if missing:
            raise SystemExit("the new version needs " + "; ".join(missing) + f"\nNothing changed: {app} keeps its "
                             "current version.")
        fields = json.loads((c_.runtipi_root / "repos/wizardapps/apps" / app / "config.json").read_text())
        unset = [f["label"] for f in fields["form_fields"]
                 if f.get("required") and not (rt.config or {}).get(f["env_variable"])]
        if unset:   # what Runtipi answers for an unset required variable
            return {"status": "running", "error": f"Runtipi did not update {app}: Variable {unset[0]} is required"}
        dst = c_.runtipi_root / "apps/wizardapps" / app
        for f in (".wizard-source", ".wizard-commit"):
            (dst / f).write_text((c_.runtipi_root / "repos/wizardapps/apps" / app / f).read_text())
        return {"status": "running", "version": 59}
    monkeypatch.setattr(cli, "app_update", app_update)
    return SimpleNamespace(c=c, rt=rt, recipe=recipe, seen=seen)


def _update(box):
    sel = ss.resolve(box.c, APP, {"source": "standard", "repo": ENTRY["repo"], "commit": PIN, "operation": "update"})
    return ss.execute(box.c, APP, sel)


def test_store_update_fills_a_newly_required_shared_setting(box):
    box.recipe([PASSWORD])
    res = _update(box)
    assert res == {"status": "running", "version": 59}
    assert box.seen and box.seen[0] is not None
    assert box.rt.config["HERMES_DASHBOARD_BASIC_AUTH_PASSWORD"] == "shared-dashboard-secret"
    assert box.rt.config["KEPT"] == "owner value"   # every saved value stays
    assert [p[:2] for p in box.rt.patched] == [("PATCH", f"/app-lifecycle/{APP}:wizardapps/update-config")]


def test_store_update_needing_an_owner_only_setting_changes_nothing_and_says_what(box):
    box.recipe([PASSWORD, API_KEY])
    with pytest.raises(SystemExit) as e:
        _update(box)
    assert str(e.value).startswith("the new version needs DEMO_API_KEY (API key: from demo)")
    assert box.rt.patched == [] and box.rt.config == SAVED
    # the Store's pin to this release goes too: it would hold back every later release
    assert not (box.c.runtipi_root / "repos/wizardapps/apps" / APP / ".wizard-selection").exists()


def test_store_update_without_new_settings_writes_nothing(box):
    box.recipe([])
    assert _update(box)["status"] == "running"
    assert box.rt.patched == []


def test_settings_step_reconciles_the_app_named_in_a_urn(monkeypatch):
    calls = []
    monkeypatch.setattr(au, "reconcile_settings", lambda c, rt, app: calls.append((c, rt, app)) or [])
    assert au.settings_step("C", "demo:wizardapps")("RT", "demo:wizardapps") == []
    assert calls == [("C", "RT", "demo")]


def test_wam_app_update_passes_the_settings_step(monkeypatch):
    got = []
    monkeypatch.setattr(cli, "Config", lambda: "C")
    monkeypatch.setattr(cli, "_older_updates", lambda c, targets: {})
    monkeypatch.setattr(cli, "app_update", lambda c, app, settings=None, **kw: got.append(settings) or {
        "status": "running"})
    monkeypatch.setattr(au, "reconcile_settings", lambda c, rt, app: [f"{app} via {c}"])
    assert cli.main(["app", "update", "demo"]) == 0
    assert got[0]("RT", "demo:wizardapps") == ["demo via C"]
