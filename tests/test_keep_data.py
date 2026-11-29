"""Removing an app keeps its data (#1137): `wam uninstall <id>` leaves app-data/<store>/<id>/data in place and a
reinstall finds it; `--delete-data` deletes it. The runtipi container's shell is played by a local `sh` on a scratch
app-data folder, so the real move scripts run."""
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from wam import app_rename, cli, keep_data


@pytest.fixture
def ad(tmp_path, monkeypatch):
    root = tmp_path / "app-data"
    (root / cli.STORE).mkdir(parents=True)
    monkeypatch.setattr(app_rename, "app_data_dir", lambda: str(root))
    monkeypatch.setattr(app_rename, "_sh", lambda script, *args, stdin=None, timeout=600: subprocess.run(
        ["sh", "-c", script, "_", *args], input=stdin, capture_output=True, timeout=timeout))
    return root


class FakeRt:
    """Runtipi's uninstall: removes app-data/<store>/<id> with everything in it (UninstallAppCommand)."""
    def __init__(self, root, apps, end="missing", fail=False):
        self.root, self.apps, self.end, self.fail, self.calls = root, set(apps), end, fail, []

    def installed(self):
        return [{"info": {"urn": f"{a}:{cli.STORE}"}} for a in sorted(self.apps)]

    def uninstall(self, urn, remove_backups=False):
        self.calls.append(urn)
        if self.fail:
            raise cli.RuntipiError("boom")
        app = urn.split(":")[0]
        shutil.rmtree(self.root / cli.STORE / app, ignore_errors=True)
        if self.end == "missing":
            self.apps.discard(app)
        return {}

    def wait_status(self, urn, want, timeout=900):
        return self.end

    def app(self, urn):
        return {"app": {"status": "stopped"}}


@pytest.fixture
def box(ad, monkeypatch, tmp_path):
    app = ad / cli.STORE / "mizel"
    (app / "data" / "audio").mkdir(parents=True)
    (app / "data" / "meetings.db").write_bytes(b"db")
    (app / "data" / "audio" / "a.m4a").write_bytes(b"x")
    (app / "app.env").write_text("APP_PORT=1\n")
    monkeypatch.setattr(cli, "write_registry", lambda c, rt: {"apps": []})
    monkeypatch.setattr(cli, "network_step", lambda *a, **k: {})
    monkeypatch.setattr(cli.slots, "blocks_uninstall", lambda reg, app_id: [])

    def make(**kw):
        rt = FakeRt(ad, {"mizel"}, **kw)
        return SimpleNamespace(runtipi=lambda: rt, home=tmp_path), rt
    return make


def files(d):
    return sorted(p.relative_to(d).as_posix() for p in d.rglob("*") if p.is_file())


def test_uninstall_keeps_the_data_folder_with_the_same_files(box, ad):
    c, rt = box()
    before = files(ad / cli.STORE / "mizel" / "data")
    out = cli.uninstall(c, "mizel")
    assert rt.calls == [f"mizel:{cli.STORE}"] and out["removed"] and out["data"] == "kept"
    assert files(ad / cli.STORE / "mizel" / "data") == before == ["audio/a.m4a", "meetings.db"]
    assert not (ad / cli.STORE / "mizel" / "app.env").exists()      # Runtipi's own files did go
    assert not (ad / keep_data.ASIDE).exists()


def test_delete_data_deletes_it(box, ad):
    c, rt = box()
    out = cli.uninstall(c, "mizel", delete_data=True)
    assert out["data"] == "deleted" and not (ad / cli.STORE / "mizel").exists()


def test_delete_data_later_deletes_what_an_earlier_uninstall_kept(box, ad):
    c, rt = box()
    assert cli.uninstall(c, "mizel")["data"] == "kept" and "mizel" not in rt.apps
    out = cli.uninstall(c, "mizel", delete_data=True)
    assert out["data"] == "deleted" and not (ad / cli.STORE / "mizel").exists() and rt.calls == [f"mizel:{cli.STORE}"]


def test_a_failed_uninstall_puts_the_data_back(box, ad):
    c, rt = box(fail=True)
    with pytest.raises(cli.RuntipiError):
        cli.uninstall(c, "mizel")
    assert files(ad / cli.STORE / "mizel" / "data") == ["audio/a.m4a", "meetings.db"]


def test_still_uninstalling_leaves_it_aside_and_the_next_install_brings_it_back(box, ad):
    c, rt = box(end="uninstalling")
    out = cli.uninstall(c, "mizel")
    assert out["data"] == "kept aside"
    assert files(ad / keep_data.ASIDE / cli.STORE / "mizel") == ["audio/a.m4a", "meetings.db"]
    cli._keep_back("mizel")                                          # what `wam install mizel` runs before Runtipi
    assert files(ad / cli.STORE / "mizel" / "data") == ["audio/a.m4a", "meetings.db"]
    assert not (ad / keep_data.ASIDE).exists()


def test_never_overwrites_data_on_either_side(ad):
    (ad / cli.STORE / "x" / "data").mkdir(parents=True)
    (ad / keep_data.ASIDE / cli.STORE / "x").mkdir(parents=True)
    with pytest.raises(keep_data.KeepError):
        keep_data.put_aside(cli.STORE, "x")
    with pytest.raises(keep_data.KeepError):
        keep_data.put_back(cli.STORE, "x")
    assert (ad / cli.STORE / "x" / "data").is_dir() and (ad / keep_data.ASIDE / cli.STORE / "x").is_dir()


def test_a_keep_step_that_fails_removes_nothing(box, ad, monkeypatch):
    c, rt = box()
    monkeypatch.setattr(keep_data, "put_aside", lambda s, a: (_ for _ in ()).throw(keep_data.KeepError("no")))
    with pytest.raises(SystemExit, match="Nothing was deleted"):
        cli.uninstall(c, "mizel")
    assert rt.calls == [] and (ad / cli.STORE / "mizel" / "data" / "meetings.db").exists()


def test_app_without_data_and_bad_ids(box, ad):
    shutil.rmtree(ad / cli.STORE / "mizel" / "data")
    c, rt = box()
    assert cli.uninstall(c, "mizel")["data"] == "none"
    with pytest.raises(keep_data.KeepError):
        keep_data.paths(cli.STORE, "../x")


def test_cli_flag_reaches_uninstall(monkeypatch, capsys):
    seen = {}
    monkeypatch.setattr(cli, "uninstall", lambda c, app_id, force=False, delete_data=False:
                        seen.update(id=app_id, delete_data=delete_data) or {"id": app_id})
    monkeypatch.setattr(cli, "Config", lambda *a, **k: SimpleNamespace())
    cli.main(["uninstall", "mizel", "--delete-data"])
    assert seen == {"id": "mizel", "delete_data": True}
    cli.main(["uninstall", "mizel"])
    assert seen == {"id": "mizel", "delete_data": False}
