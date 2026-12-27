"""wizard-app-manager#1849: `wam uninstall` keeps an app's data, and an import that installs the app again puts the
backup's data in the same folder. Undo then uninstalls the app, which deletes that folder, so without an undo copy the
owner's kept data was gone for good and every later import was refused.
"""
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backup_fakes import FakeRuntipi, _w  # noqa: E402
from test_backup_flow import _cli, isolated  # noqa: E402,F401
from test_backup_install_fails import _export, _fail_install  # noqa: E402
from test_backup_realbox import SVC, realbox  # noqa: E402,F401
from wam.backup import restore  # noqa: E402
from wam.backup.box import box_digest  # noqa: E402

NOTES = "notes-app:wizardapps"
KEPT = "newer than the backup, only here"


def _removed_app(b, app_id="notes-app"):
    """What `wam uninstall` leaves: the app's data and its user-config, not the installed copy."""
    data = b.runtipi / "app-data/wizardapps" / app_id / "data"
    _w(data / "notes.db", KEPT)
    _w(data / "private/today.txt", "written after the backup", 0o600)
    _w(b.runtipi / "user-config/wizardapps" / app_id / "app.env", "MINE=1\n", 0o600)
    return data


def _import(b, realbox, out):
    return _cli(b.box(), "import", str(out), "--yes", "--key-file", str(realbox["keyfile"]))


def _undone(b, before):
    code, res = _cli(b.box(), "undo")
    assert code == 0 and res["digest_match"] is True and res["differences"]["total"] == 0, res
    assert box_digest(b.box()) == before
    assert NOTES not in b.rt.apps


def test_undo_brings_back_the_data_a_removed_app_left(realbox):
    new = realbox["new"]
    out = _export(realbox)
    data = _removed_app(new)
    before = box_digest(new.box())
    code, rec = _import(new, realbox, out)
    assert code == 0, rec
    assert (data / "notes.db").read_text() == "old notes database"      # the import itself puts the backup's data in
    assert not (data / "private/today.txt").exists()
    _undone(new, before)
    assert (data / "notes.db").read_text() == KEPT
    assert (data / "private/today.txt").read_text() == "written after the backup"
    code, rec = _import(new, realbox, out)                              # and the next import is not refused
    assert code == 0, rec


def test_undo_brings_it_back_when_the_app_could_not_be_installed(realbox, monkeypatch):
    new = realbox["new"]
    out = _export(realbox)
    data = _removed_app(new)
    before = box_digest(new.box())
    _fail_install(monkeypatch, NOTES)
    code, rec = _import(new, realbox, out)
    assert code == 3 and rec["not_installed"][0]["id"] == "notes-app", rec
    _undone(new, before)
    assert (data / "notes.db").read_text() == KEPT


def test_undo_brings_it_back_after_a_crash_during_the_import(realbox, monkeypatch):
    new = realbox["new"]
    out = _export(realbox)
    data = _removed_app(new)
    before = box_digest(new.box())
    real = restore._put_back

    def broken(box, urn, *a, **k):
        got = real(box, urn, *a, **k)
        if urn == NOTES and k.get("whole") is None and new.rt.apps.get(NOTES):
            raise RuntimeError("power cut")
        return got
    monkeypatch.setattr(restore, "_put_back", broken)
    code, rec = _import(new, realbox, out)
    assert code == 1 and "power cut" in rec["error"], rec
    monkeypatch.setattr(restore, "_put_back", real)
    _undone(new, before)
    assert (data / "notes.db").read_text() == KEPT


def test_an_app_taken_off_again_as_too_old_leaves_the_kept_data(realbox, monkeypatch):
    """Runtipi installed an older release than the backup's: the import uninstalls it, which deletes its folder."""
    new = realbox["new"]
    out = _export(realbox)
    data = _removed_app(new)
    before = box_digest(new.box())
    real = FakeRuntipi.install

    def older(self, urn, form=None):
        res = real(self, urn, form)
        if urn == NOTES:
            md = self.root / "apps/wizardapps/notes-app/wizard.md"
            md.write_text(md.read_text().replace("version: 1.4.0", "version: 1.0.0"))
        return res
    monkeypatch.setattr(FakeRuntipi, "install", older)
    code, rec = _import(new, realbox, out)
    assert code == 3 and [x["id"] for x in rec["refused"]] == ["notes-app"], rec
    assert (data / "notes.db").read_text() == KEPT
    _undone(new, before)


def test_a_removed_agent_service_keeps_its_agents_folder(realbox):
    """The parts that normally stay on this box go with the folder when undo uninstalls the app: they are in the copy."""
    new = realbox["new"]
    out = _export(realbox)
    urn = "wizard-agent-service:wizardapps"
    new.rt.apps.pop(urn)
    shutil.rmtree(new.runtipi / "apps/wizardapps/wizard-agent-service")
    _w(new.runtipi / SVC / "wizard-os/agents/mine/notes.txt", "this box's own agent")
    before = box_digest(new.box())
    code, rec = _import(new, realbox, out)
    assert code == 0, rec
    code, res = _cli(new.box(), "undo")
    assert code == 0 and res["digest_match"] is True, res
    assert (new.runtipi / SVC / "wizard-os/agents/mine/notes.txt").read_text() == "this box's own agent"
    assert (new.runtipi / SVC / "wizard-os/mcp-token").read_text() == "NEW-SERVICE-MCP"
    assert box_digest(new.box()) == before


def test_the_undo_copy_counts_in_the_space_check(realbox):
    new = realbox["new"]
    out = _export(realbox)
    data = _removed_app(new)
    with open(data / "big.bin", "wb") as f:
        f.truncate(3 << 30)                                             # sparse: only its size counts
    new.free = 2 << 30
    code, rec = _import(new, realbox, out)
    assert code != 0 and "Nothing was changed" in rec["error"], rec
    assert (data / "notes.db").read_text() == KEPT and not (new.home / "restores").exists()


@pytest.mark.parametrize("api_down", [False, True])
def test_undo_waits_with_the_kept_data_until_the_app_is_uninstalled(realbox, monkeypatch, api_down):
    """Runtipi's uninstall deletes the folder when it ends, so nothing goes back into it before that."""
    new = realbox["new"]
    out = _export(realbox)
    data = _removed_app(new)
    before = box_digest(new.box())
    code, rec = _import(new, realbox, out)
    assert code == 0, rec
    real = FakeRuntipi.uninstall

    def stuck(self, urn, remove_backups=False):
        if urn == NOTES:
            raise restore.RuntipiError("uninstall timed out")
        return real(self, urn, remove_backups)

    real_app = FakeRuntipi.app

    def app(self, urn):
        if urn == NOTES and api_down:
            raise restore.RuntipiError(f"GET /apps/{urn} -> 503")
        return real_app(self, urn)
    monkeypatch.setattr(FakeRuntipi, "uninstall", stuck)
    monkeypatch.setattr(FakeRuntipi, "app", app)
    code, res = _cli(new.box(), "undo")
    assert code != 0 and any("not uninstalled yet" in n for n in res["notes"]), res
    monkeypatch.setattr(FakeRuntipi, "uninstall", real)
    monkeypatch.setattr(FakeRuntipi, "app", real_app)
    _undone(new, before)                                                # the copy was kept: a second try finishes it
    assert (data / "notes.db").read_text() == KEPT


def test_an_app_that_left_nothing_needs_no_copy(realbox):
    new = realbox["new"]
    code, rec = _import(new, realbox, _export(realbox))
    assert code == 0, rec
    _, j = restore.last_restore(new.box())
    assert not [s for s in j["steps"] if s.get("left_behind")]
