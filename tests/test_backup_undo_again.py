"""wizard-app-manager#1858: an undo that ended as `undo-failed` once can be finished by running it again, and what was
used since then is neither counted as a difference nor lost."""
import json
import shutil
import tarfile

import pytest

from test_backup_flow import _cli, _export, isolated, world  # noqa: F401 (fixtures)
from wam.backup import restore, undo_again
from wam.backup.appdata import AppData, AppDataError

FILES, NOTES = "files-app:wizardapps", "notes-app:wizardapps"


class Failed:
    """A box whose first undo ended as `undo-failed`: `strays` were written just before it compared."""

    def __init__(self, world, monkeypatch, *strays):
        self.new, self.key = world["new"], str(world["keyfile"])
        self.out, _ = _export(world)
        self.main = next(a for a in self.new.box().agents() if a.main)
        assert self.run("import", str(self.out), "--yes", "--key-file", self.key)[0] == 0
        self.strays = [self.data(rel) for rel in strays]
        real = restore.box_digest

        def digest(*a, **k):
            for p in self.strays:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("written by something else")
            return real(*a, **k)
        with monkeypatch.context() as patch:
            patch.setattr(restore, "box_digest", digest)
            code, self.first = self.run("undo")
        assert code == 1 and self.journal()["status"] == "undo-failed", self.first
        self.new.rt.calls.clear()

    def install_notes(self):
        """The owner installs the app himself (undo removed it, and the package the import had brought)."""
        apps = self.new.runtipi / "repos/wizardapps/apps"
        shutil.copytree(apps / "files-app", apps / "notes-app")
        self.new.rt.install(NOTES)

    def data(self, rel):
        return self.new.runtipi / "app-data/wizardapps" / rel

    def run(self, *argv):
        return _cli(self.new.box(), *argv)

    def journal(self):
        return restore.last_restore(self.new.box())[1]

    def kept(self, app_id):
        root = restore.last_restore(self.new.box())[0]
        return sorted((root / "since-undo").glob(f"{app_id}-*.tar.gz"))

    def finished(self):
        """Undo ends well and the box takes the next import."""
        code, res = self.run("undo")
        assert code == 0 and res["ok"] and res["differences"]["total"] == 0, res
        assert self.journal()["status"] == "undone"
        assert self.run("status")[1]["last_restore"]["undo_failed"] is False
        return res

    def imports_again(self):
        code, rec = self.run("import", str(self.out), "--yes", "--key-file", self.key)
        assert code == 0, rec


def _use(box):
    """What the owner and the agent do between the two undos."""
    (box.main.home / "note-since.md").write_text("written by the agent")
    (box.new.home / "settings-since.json").write_text("{}")
    (box.new.runtipi / "media/since.txt").write_text("a new file")


def _still_used(box):
    assert (box.main.home / "note-since.md").read_text() == "written by the agent"
    assert (box.new.home / "settings-since.json").is_file()
    assert (box.new.runtipi / "media/since.txt").read_text() == "a new file"


def test_second_undo_puts_only_the_reported_app_back_and_keeps_what_was_in_it(world, monkeypatch):
    box = Failed(world, monkeypatch, "files-app/stray.txt")
    assert "keeps a copy" in box.first["error"]
    _use(box)
    box.data("files-app/since.txt").write_text("saved in the app after the first undo")
    res = box.finished()
    _still_used(box)
    assert not box.data("files-app/stray.txt").exists() and not box.data("files-app/since.txt").exists()
    (copy,) = box.kept("files-app")
    assert any(str(copy) in n for n in res["notes"])
    with tarfile.open(copy) as t:
        assert t.extractfile("app-data/since.txt").read() == b"saved in the app after the first undo"
    assert box.new.rt.apps[FILES]["status"] == "running"
    assert ("stop", box.main.urn) not in box.new.rt.calls       # its home is not touched
    box.imports_again()


def test_reported_app_that_is_right_by_now_is_not_touched(world, monkeypatch):
    box = Failed(world, monkeypatch, "files-app/stray.txt")
    _use(box)
    box.data("files-app/stray.txt").unlink()
    box.data("files-app/since.txt").write_text("saved in the app after the first undo")
    res = box.finished()
    assert box.data("files-app/since.txt").read_text() == "saved in the app after the first undo"
    assert res["notes"] == [] and not box.kept("files-app")
    assert not [c for c in box.new.rt.calls if c[0] in ("stop", "uninstall")]
    _still_used(box)


def test_other_apps_are_left_alone(world, monkeypatch):
    """An app that was right keeps what was done in it, and one the import had installed and the owner has installed
    again since stays installed."""
    box = Failed(world, monkeypatch, "hermes-agent/stray.txt")
    box.data("files-app/since.txt").write_text("saved")
    box.install_notes()
    box.data("notes-app/mine.txt").write_text("new note")
    res = box.finished()
    assert box.data("files-app/since.txt").read_text() == "saved"
    assert box.data("notes-app/mine.txt").read_text() == "new note" and NOTES in box.new.rt.apps
    assert ("uninstall", NOTES) not in box.new.rt.calls
    # nothing on this box can put the reported entry back: it stays, and the owner is told
    assert box.data("hermes-agent/stray.txt").is_file()
    assert any("left as they are" in n and "hermes-agent: 1 changed" in n for n in res["notes"])
    assert box.journal()["undo_left_as_is"]["paths"][0]["path"] == "wizardapps/hermes-agent/stray.txt"


def test_agent_files_changed_during_the_first_undo_do_not_block(world, monkeypatch):
    """The state #1846 left boxes in: the agent ran on while its home was compared."""
    box = Failed(world, monkeypatch, "hermes-agent/data/SOUL.md", "files-app/stray.txt")
    _use(box)
    res = box.finished()
    assert (box.main.home / "SOUL.md").read_text() == "written by something else"
    assert any("left as they are" in n for n in res["notes"])
    _still_used(box)
    box.imports_again()


def test_leftovers_of_an_app_the_import_installed_are_removed(world, monkeypatch):
    box = Failed(world, monkeypatch, "notes-app/stray.txt")
    box.finished()
    assert not box.data("notes-app").exists()
    assert len(box.kept("notes-app")) == 1


def test_a_journal_from_before_this_fix_finishes_too(world, monkeypatch):
    box = Failed(world, monkeypatch, "files-app/stray.txt")
    root, j = restore.last_restore(box.new.box())
    for s in j["steps"]:
        s.pop("undone", None)
    del j["undo_steps_marked"]
    (root / "journal.json").write_text(json.dumps(j))
    _use(box)
    box.install_notes()
    box.finished()
    assert NOTES in box.new.rt.apps
    _still_used(box)


def test_an_app_still_different_after_the_second_undo_is_reported_again(world, monkeypatch):
    box = Failed(world, monkeypatch, "files-app/stray.txt")
    _use(box)
    real = AppData.restore

    def fails(self, store, app_id, *a, **k):
        raise AppDataError("disk went away")
    monkeypatch.setattr(AppData, "restore", fails)
    code, res = box.run("undo")
    assert code == 1 and res["differences"]["where"] == {"app:files-app": 1}, res
    assert "disk went away" in res["error"] and box.journal()["status"] == "undo-failed"
    monkeypatch.setattr(AppData, "restore", real)
    box.finished()
    _still_used(box)
    assert len(box.kept("files-app")) == 2


@pytest.mark.parametrize("full", [True, False])
def test_nothing_is_replaced_when_it_cannot_be_kept_first(world, monkeypatch, full):
    box = Failed(world, monkeypatch, "files-app/stray.txt")
    box.data("files-app/since.txt").write_text("saved")

    def fails(*a, **k):
        raise restore.SpaceError("not enough free space") if full else AppDataError("archive failed")
    with monkeypatch.context() as patch:
        patch.setattr(*((restore, "need_space") if full else (AppData, "archive")), fails)
        code, res = box.run("undo")
    assert code == 1 and "could not be kept" in res["error"], res
    assert box.data("files-app/since.txt").read_text() == "saved"
    box.finished()


def test_an_undo_that_stopped_part_way_does_not_repeat_finished_steps(world, monkeypatch):
    out, _ = _export(world)
    new = world["new"]
    assert _cli(new.box(), "import", str(out), "--yes", "--key-file", str(world["keyfile"]))[0] == 0

    def broken(*a, **k):
        raise OSError("disk went away")
    with monkeypatch.context() as patch:
        patch.setattr(restore.wiring, "put_back", broken)
        assert _cli(new.box(), "undo")[0] == 1
    new.rt.calls.clear()
    code, res = _cli(new.box(), "undo")
    assert code == 0 and res["digest_match"], res
    assert not [c for c in new.rt.calls if c[0] == "uninstall"] and res["notes"] == []


def test_connection_file_reported_is_put_back(world, monkeypatch):
    """whoami is not in the backup: import and undo leave it running, and only its connection files go back."""
    box = Failed(world, monkeypatch, "whoami/wizard/grants.json")
    _use(box)
    box.finished()
    assert not box.data("whoami/wizard/grants.json").exists()
    _still_used(box)


def test_data_a_removed_app_had_left_goes_back_again(world, monkeypatch):
    """#1849: the import installs an app the owner had removed, and undo puts the data it had left back."""
    data = world["new"].runtipi / "app-data/wizardapps/notes-app/data"
    data.mkdir(parents=True)
    (data / "kept.txt").write_text("from before the import")
    box = Failed(world, monkeypatch, "notes-app/stray.txt")
    (data / "kept.txt").write_text("edited since")
    box.finished()
    assert (data / "kept.txt").read_text() == "from before the import"
    assert not box.data("notes-app/stray.txt").exists()
    (copy,) = box.kept("notes-app")
    with tarfile.open(copy) as t:
        assert t.extractfile("app-data/data/kept.txt").read() == b"edited since"
    box.imports_again()


def test_an_app_installed_again_since_keeps_its_data(world, monkeypatch):
    data = world["new"].runtipi / "app-data/wizardapps/notes-app/data"
    data.mkdir(parents=True)
    (data / "kept.txt").write_text("from before the import")
    box = Failed(world, monkeypatch, "notes-app/stray.txt")
    box.install_notes()
    (data / "kept.txt").write_text("edited since")
    res = box.finished()
    assert (data / "kept.txt").read_text() == "edited since" and NOTES in box.new.rt.apps
    assert any("left as they are" in n for n in res["notes"])


def test_the_kept_copy_has_every_volume_the_undo_copy_brings_back(world, monkeypatch):
    """Also one the app's compose file stopped naming since."""
    box = Failed(world, monkeypatch, "files-app/stray.txt")
    root, j = restore.last_restore(box.new.box())
    next(s for s in j["steps"] if s["kind"] == "app_snapshot")["volumes"] = ["files-app_old", "files-app_gone"]
    (root / "journal.json").write_text(json.dumps(j))
    monkeypatch.setattr(AppData, "volume_exists", lambda self, name: name != "files-app_gone")
    monkeypatch.setattr(AppData, "volume_bytes", lambda self, names: 0)
    seen = []
    monkeypatch.setattr(AppData, "archive", lambda self, *a, volumes=None, **k: seen.append(volumes))
    box.finished()
    assert seen == [["files-app_old"]]


def test_steps_an_old_journal_says_failed_are_done_again():
    """The notes are the only record of it in a journal written before steps carried `undone`."""
    steps = [{"kind": "app_installed", "urn": f"{a}:s"} for a in ("up", "gone", "start")] \
        + [{"kind": "app_snapshot", "urn": "back:s"}, {"kind": "wiring_kept"}]
    undo_again.unfinished_from_notes(steps, [
        "up:s: uninstall failed: timeout", "gone:s: missing from Runtipi; skipped uninstall, cleaning restore leftovers",
        "start:s: start failed: 500", "back:s: putting back its undo copy failed: disk"])
    assert [s.get("urn") for s in steps if not s.get("undone")] == ["up:s", "back:s"]
