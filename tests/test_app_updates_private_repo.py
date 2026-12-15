"""#1647: apps installed straight from a private repo get new commits through the normal app updates, and a failed
attempt clears once a later update succeeded."""
import json
from types import SimpleNamespace

from wam import app_updates as au, private

OLD, NEW = "a" * 40, "b" * 40


def row(app_id, have, latest, status="running"):
    return {"app": {"appName": app_id, "version": have, "status": status, "appStoreSlug": "wizardapps"},
            "metadata": {"latestVersion": latest}}


def recipe(rt, app_id, *, tipi, commit=OLD, src=None, pin=False):
    d = rt / "repos" / "wizardapps" / "apps" / app_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "config.json").write_text(json.dumps({"id": app_id, "tipi_version": tipi, "version": "0.3.0"}))
    (d / ".wizard-commit").write_text(commit + "\n")
    doc = src if src is not None else {"repo": f"org/{app_id}", "private": True, "source": "owner-private"}
    (d / ".wizard-source").write_text(json.dumps(doc))
    if pin:
        (d / ".wizard-selection").write_text(json.dumps({"repo": f"org/{app_id}", "commit": commit}))
    return d


def tipi(rt, app_id):
    return json.loads((rt / "repos/wizardapps/apps" / app_id / "config.json").read_text())["tipi_version"]


class Box:
    """Runtipi for an unlisted app: the store's latest version is what the store recipe folder says."""
    def __init__(self, rt, have):
        self.rt, self.have = rt, have

    def installed(self):
        return [row(a, v, tipi(self.rt, a)) for a, v in self.have.items()]


def fake_github(monkeypatch, head=NEW, calls=None):
    calls = [] if calls is None else calls
    monkeypatch.setattr(private, "token", lambda: "tok")
    monkeypatch.setattr(private, "head_commit", lambda repo, tok: calls.append(("head", repo)) or head)

    def prepare(root, store, repo, tok=None, *, expected_id=None, **k):
        calls.append(("prepare", repo, expected_id))
        n = tipi(root, expected_id)
        recipe(root, expected_id, tipi=n + 1, commit=head)
        return {"id": expected_id}
    monkeypatch.setattr(private, "prepare", prepare)
    return calls


def test_private_repo_app_shows_its_new_commit_as_due(tmp_path, monkeypatch):
    monkeypatch.delenv("WIZARD_RELEASE_PINS", raising=False)
    rt = tmp_path / "rt"
    recipe(rt, "wizard-thai", tipi=9)
    calls = fake_github(monkeypatch)
    c = SimpleNamespace(runtipi_root=rt, home=tmp_path / "home", runtipi=lambda: Box(rt, {"wizard-thai": 9}))
    assert au.status(c)["due"] == []                           # pages never ask GitHub
    assert calls == []
    out = au.status(c, refresh=True)                           # `wam app-updates`
    assert [(r["id"], r["from"], r["to"]) for r in out["due"]] == [("wizard-thai", 9, 10)]
    assert calls == [("head", "org/wizard-thai"), ("prepare", "org/wizard-thai", "wizard-thai")]
    calls.clear()
    au.status(c, refresh=True)                                 # same commit: GitHub asked, nothing fetched again
    assert calls == [("head", "org/wizard-thai")]


def test_only_unpinned_private_installs_are_refreshed(tmp_path, monkeypatch):
    monkeypatch.delenv("WIZARD_RELEASE_PINS", raising=False)
    rt = tmp_path / "rt"
    recipe(rt, "plain-private", tipi=3)
    recipe(rt, "old-private", tipi=3, src={"repo": "org/old-private", "private": True})   # before `source`
    recipe(rt, "standard", tipi=3, src={"repo": "org/standard", "source": "standard"})
    recipe(rt, "pinned", tipi=3, pin=True)
    recipe(rt, "link", tipi=3, src={"repo": "org/link", "private": True, "source": "link"})
    recipe(rt, "hermes-agent", tipi=3)
    recipe(rt, "release-app", tipi=3)
    recipe(rt, "busy", tipi=3)
    built = rt / "apps/wizardapps/built"
    built.mkdir(parents=True)
    (built / ".wizard-source").write_text(json.dumps({"source": "agent-build"}))
    recipe(rt, "built", tipi=3)
    calls = fake_github(monkeypatch)
    rows = [row(a, 3, 3) for a in ("plain-private", "old-private", "standard", "pinned", "link", "hermes-agent",
                                   "release-app", "built")] + [row("busy", 3, 3, status="updating")]
    got = au.refresh_private(SimpleNamespace(runtipi_root=rt), rows, managed={"release-app"})
    assert [g["id"] for g in got] == ["plain-private", "old-private"]
    assert [x for x in calls if x[0] == "prepare"] == [("prepare", "org/plain-private", "plain-private"),
                                                       ("prepare", "org/old-private", "old-private")]


def test_one_private_app_that_cannot_be_checked_never_stops_the_others(tmp_path, monkeypatch):
    rt = tmp_path / "rt"
    recipe(rt, "a-broken", tipi=3)
    recipe(rt, "b-fine", tipi=3)
    fake_github(monkeypatch)
    real = private.head_commit

    def head(repo, tok):
        if repo == "org/a-broken":
            raise private.PrivateError("GitHub /repos/org/a-broken/commits/HEAD -> 404")
        return real(repo, tok)
    monkeypatch.setattr(private, "head_commit", head)
    got = au.refresh_private(SimpleNamespace(runtipi_root=rt), [row("a-broken", 3, 3), row("b-fine", 3, 3)],
                             managed=set())
    assert got[0]["id"] == "a-broken" and "404" in got[0]["error"]
    assert got[1] == {"id": "b-fine", "repo": "org/b-fine", "from": OLD[:12], "to": NEW[:12]}
    monkeypatch.setattr(private, "token", lambda: "")
    recipe(rt, "b-fine", tipi=4, commit=OLD)
    assert au.refresh_private(SimpleNamespace(runtipi_root=rt), [row("b-fine", 3, 3)], managed=set()) == [
        {"id": "b-fine", "repo": "org/b-fine", "error": "no GitHub login on this box"}]


def test_a_failure_clears_once_a_later_update_succeeded(tmp_path):
    """Updated by hand (`wam app update`) after the hourly attempt failed: the record no longer shows."""
    home = tmp_path / "home"
    home.mkdir()
    (home / "app-updates.json").write_text(json.dumps({"mode": "auto", "failed": {
        "wizard-thai": {"to": 10, "at": 1, "reason": "unauthorized"}, "notes": {"to": 7, "at": 1, "reason": "x"},
        "photos": {"to": 5, "at": 1, "reason": "y"}}}))
    rows = [row("wizard-thai", 12, 12), row("notes", 6, 7), row("photos", 5, 5)]
    assert au._prune_failed(home, rows, "wizardapps") == ["photos", "wizard-thai"]
    st = json.loads((home / "app-updates.json").read_text())
    assert list(st["failed"]) == ["notes"] and st["mode"] == "auto"


def test_hourly_run_updates_the_private_app_and_clears_its_old_failure(tmp_path, monkeypatch):
    from wam import cli, updates
    monkeypatch.delenv("WIZARD_RELEASE_PINS", raising=False)
    rt = tmp_path / "rt"
    recipe(rt, "wizard-thai", tipi=9)
    fake_github(monkeypatch)
    box = Box(rt, {"wizard-thai": 9})
    home = tmp_path / "home"
    home.mkdir()
    (home / "app-updates.json").write_text(json.dumps({"mode": "auto", "failed": {
        "wizard-thai": {"to": 10, "at": 2**31, "reason": "unauthorized"}}}))
    monkeypatch.setattr(updates, "installing", lambda home: False)
    monkeypatch.setattr(au, "_containers", lambda urn: ["running"])
    monkeypatch.setattr(au, "baseline", lambda *a, **k: True)
    monkeypatch.setattr(au, "settle_record", lambda c, rt, urn, a, res, b, **k: res)
    monkeypatch.setattr(au, "verify", lambda *a, **k: None)
    monkeypatch.setattr(au, "_notify", lambda *a, **k: True)
    asked = []

    def app_update(c, app_id, **k):
        asked.append(app_id)
        box.have[app_id] = tipi(rt, app_id)
        return {"status": "running", "version": box.have[app_id]}
    monkeypatch.setattr(cli, "app_update", app_update)
    monkeypatch.setattr(cli, "write_registry", lambda c, rt: None)
    c = SimpleNamespace(runtipi_root=rt, home=home, runtipi=lambda: box)
    # failed for version 10 lately: the new commit is version 10 too here, so it is retried only when newer;
    # this run sees 10 already failed -> skip; a newer commit (11) is taken and clears the record.
    out = au.apply(c, renames=lambda c, rt: [], moves=lambda *a, **k: [], quiet_repeats=True,
                   reporter=lambda *a, **k: {})
    assert asked == [] and [r["skip"] for r in out["skipped"]] == ["failed"]
    monkeypatch.setattr(private, "head_commit", lambda repo, tok: "c" * 40)
    out = au.apply(c, renames=lambda c, rt: [], moves=lambda *a, **k: [], quiet_repeats=True,
                   reporter=lambda *a, **k: {})
    assert asked == ["wizard-thai"] and [(d["id"], d["from"], d["to"]) for d in out["updated"]] == [
        ("wizard-thai", 9, 11)]
    assert json.loads((home / "app-updates.json").read_text())["failed"] == {}
