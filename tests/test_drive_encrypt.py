"""`wam disk drive` (wam/drive_encrypt.py, wam/drive_worker.py): the owner's yes, the order of the steps, what is left
behind when one fails, and how the encryption goes on after a restart. No test runs a command on a drive: `run` is a
stand-in. Real drives: docs/DRIVE_ENCRYPTION.md, "Tried"."""
import json
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest

from wam import disk, drive_encrypt as de, drive_worker as dw

FS = "aaaa-fs"
MOUNT = "nofail,x-systemd.device-timeout=60s,x-systemd.before=docker.service"
GB = 10 ** 9


def part(name, fstype=None, mounts=(), children=(), type="part", uuid="", size=900 * GB):
    return {"name": name, "kname": name, "path": f"/dev/{name}", "type": type, "fstype": fstype, "uuid": uuid, "label": None,
            "size": size, "ro": False, "vendor": None, "model": None, "mountpoints": list(mounts) or [None],
            "children": list(children)}


def whole(name, *children, model="", **kw):
    return {**part(name, children=children, type="disk", **kw), "model": model}


SYSTEM = whole("nvme0n1", part("nvme0n1p1", "ext4", ["/"], uuid="root"), model="Kingston")


@pytest.fixture
def box(tmp_path, monkeypatch):
    """Every command goes through `run`; the drive turns into an encrypted one when cryptsetup is asked to start."""
    b = SimpleNamespace(log=[], fail={}, tops=[], luks=False, mounted=set(), typed=["encrypt", "", "start"], out=[],
                        etc=tmp_path, drives=tmp_path / "drives", units=tmp_path / "units", key_at_init=None,
                        gone=False, stays_away=False, apps=["photos-1"], room=100 * GB)
    b.units.mkdir()
    (tmp_path / "by-uuid").mkdir()
    for f in ("crypttab", "fstab"):
        (tmp_path / f).write_text("# kept\n")
    for mod in (de, dw):
        monkeypatch.setattr(mod, "DIR", b.drives)
        monkeypatch.setattr(mod, "CRYPTTAB", tmp_path / "crypttab")
    monkeypatch.setattr(de, "FSTAB", tmp_path / "fstab")
    monkeypatch.setattr(dw, "UNITS", b.units)
    monkeypatch.setattr(dw, "LIB", tmp_path / "lib/drive_worker.py")
    monkeypatch.setattr(dw, "BY_UUID", tmp_path / "by-uuid")

    def run(*argv, **kw):
        b.log.append(argv)
        for start, why in b.fail.items():
            if " ".join(argv).startswith(start) and kw.get("ok", True):
                raise dw.Failed(why)
        if argv[0] == "lsblk":
            return json.dumps({"blockdevices": b.tops})
        if argv[0] == "dumpe2fs":
            return f"Block count:   {900 * GB // 4096}\nFree blocks:  {b.room // 4096}\nBlock size:   4096\n"
        if argv[0] == "umount":
            b.mounted.discard(argv[1])
        if argv[0] == "mount" and not b.stays_away:
            b.mounted.add(argv[1])
        if argv[:2] == ("cryptsetup", "reencrypt"):
            b.luks, b.key_at_init = True, next(b.drives.glob("*.key")).read_text()
        if argv[0] == "blkid":
            return "" if b.gone else "crypto_LUKS\n" if b.luks else "ext4\n"
        return ""
    monkeypatch.setattr(de, "run", run)
    monkeypatch.setattr(dw, "run", run)
    monkeypatch.setattr(de, "free", lambda path: not b.mounted)
    monkeypatch.setattr(de, "users", lambda v: "smbd")
    monkeypatch.setattr(de, "containers", lambda spots: list(b.apps))
    monkeypatch.setattr(de, "need_tools", lambda: None)
    monkeypatch.setattr(de, "system_note", lambda: "")
    monkeypatch.setattr(de.os.path, "ismount", lambda p: str(p) in b.mounted)
    monkeypatch.setattr(de.os, "geteuid", lambda: 0)
    monkeypatch.setattr(de.signal, "signal", lambda *a: None)
    monkeypatch.setattr(de, "terminal", lambda: True)

    def typed(prompt=""):
        answer = b.typed.pop(0)
        return b.key()[:8] if answer == "start" else answer
    b.said = lambda: "\n".join(b.out).splitlines()
    b.key = lambda: next(line.strip() for line in b.said() if line.strip().count("-") == 7)
    b.ran = lambda start: [" ".join(a) for a in b.log if " ".join(a).startswith(start)]
    monkeypatch.setattr("builtins.input", typed)
    monkeypatch.setattr(de, "say", lambda t="": b.out.append(t))
    return b


@pytest.fixture
def photos(box, tmp_path):
    spot = tmp_path / "mnt/photos"
    spot.mkdir(parents=True)
    box.spot = str(spot)
    box.tops = [SYSTEM, whole("sda", part("sda1", "ext4", [box.spot], uuid=FS), model="WD Elements")]
    box.mounted = {box.spot}
    (tmp_path / "fstab").write_text(f"# kept\nUUID={FS} {box.spot} ext4 defaults,noatime 0 2\n")
    return box


def test_encrypt_keeps_the_files_and_comes_back_at_the_same_place(photos):
    assert de.main(["encrypt", photos.spot]) == 0
    order = [f"{a[0]} {a[1]}" for a in photos.log if a[0] in ("docker", "umount", "e2fsck", "resize2fs", "cryptsetup", "mount")]
    assert order == ["docker stop", f"umount {photos.spot}", "e2fsck -f", "resize2fs /dev/sda1", "cryptsetup reencrypt",
                     f"mount {photos.spot}", "docker version", "docker restart"]
    init = photos.ran("cryptsetup reencrypt")[0]
    assert "--type luks2 --cipher aes-xts-plain64 --key-size 512" in init and "--reduce-device-size 32M" in init
    kib = int(photos.ran("resize2fs")[0].split()[-1].rstrip("K"))
    assert kib * 1024 <= 900 * GB - de.SPARE and kib % 4 == 0
    name = photos.ran("systemctl start")[-1].split("wizard-drive-")[1].removesuffix(".service")
    line = (photos.etc / "crypttab").read_text().splitlines()
    assert line[0] == "# kept" and line[1].split()[0] == name and line[1].endswith(f"{name}.key luks,nofail")
    assert (photos.etc / "fstab").read_text() == f"# kept\nUUID={FS} {photos.spot} ext4 defaults,noatime,{MOUNT} 0 2\n"
    key = photos.drives / f"{name}.key"
    assert stat.S_IMODE(key.stat().st_mode) == 0o600 and photos.key_at_init == photos.key()
    assert json.loads((photos.drives / f"{name}.json").read_text())== \
        {"uuid": line[1].split()[1][5:], "fs": FS, "mount": photos.spot, "apps": [], "percent": 0}
    with open(dw.__file__) as f:
        assert dw.LIB.read_text() == f.read(), "root runs its own copy, not the one in the owner's home"


def test_the_recovery_key_is_shown_once_and_reaches_no_command(photos):
    de.main(["encrypt", photos.spot])
    assert len([line for line in photos.said() if photos.key() in line]) == 1
    assert len(set(photos.key())) > 8
    assert not any(photos.key()[:8] in " ".join(a) for a in photos.log)


@pytest.mark.parametrize("answer", ["", "y", "yes", "no"])
def test_without_the_owners_word_nothing_changes(photos, answer):
    photos.typed = [answer]
    before = (photos.etc / "fstab").read_text()
    with pytest.raises(SystemExit, match="Nothing was changed"):
        de.main(["encrypt", photos.spot])
    assert {a[0] for a in photos.log} <= {"lsblk", "dumpe2fs"} and not photos.drives.exists()
    assert (photos.etc / "fstab").read_text() == before


def test_another_drive_under_the_same_name_is_not_touched(photos, monkeypatch):
    def swapped(key):
        photos.tops = [SYSTEM, whole("sda", part("sda1", "ext4", [photos.spot], uuid="other"), model="Other")]
    monkeypatch.setattr(de, "show_recovery_key", swapped)
    with pytest.raises(SystemExit, match="the drive changed"):
        de.main(["encrypt", "/dev/sda1"])
    assert not photos.drives.exists() and not photos.ran("umount")


def test_a_program_cannot_say_yes(photos, monkeypatch):
    monkeypatch.setattr(de, "terminal", lambda: False)
    with pytest.raises(SystemExit, match="in a terminal"):
        de.main(["encrypt", photos.spot])
    assert not photos.log


def test_the_owner_needs_no_sudo_of_his_own(photos, monkeypatch):
    monkeypatch.setattr(de.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(de.subprocess, "run", lambda argv, **kw: photos.log.append(tuple(argv)) or SimpleNamespace(returncode=7))
    assert de.main(["encrypt", photos.spot]) == 7
    call, = photos.log
    assert call[0] == "sudo" and call[-5:] == ("wam", "disk", "drive", "encrypt", photos.spot)


@pytest.mark.parametrize("step,why", [("e2fsck", "bad blocks"), ("resize2fs", "no room"), ("docker stop", "no docker")])
def test_a_step_that_fails_leaves_the_plain_drive_as_it_was(photos, step, why):
    photos.fail[step] = why
    before = (photos.etc / "fstab").read_text()
    with pytest.raises(SystemExit, match=f"{why}.*not encrypted and your files are as they were"):
        de.main(["encrypt", photos.spot])
    assert photos.mounted == {photos.spot} and photos.ran("docker restart") == ["docker restart photos-1"]
    assert (photos.etc / "crypttab").read_text() == "# kept\n" and (photos.etc / "fstab").read_text() == before
    assert not list(photos.drives.iterdir()) and not list(photos.units.iterdir())


def test_a_drive_something_else_holds_is_left_alone(photos, monkeypatch):
    monkeypatch.setattr(de, "free", lambda path: False)
    with pytest.raises(SystemExit, match="still uses the drive: smbd"):
        de.main(["encrypt", photos.spot])
    assert not photos.ran("resize2fs") and not photos.luks and photos.mounted == {photos.spot}


def test_an_error_after_the_header_was_written_keeps_the_key(photos, monkeypatch):
    """cryptsetup reported an error, but the drive is an encrypted one now: without its key the files are gone."""
    real = de.run

    def run(*argv, **kw):
        out = real(*argv, **kw)
        if argv[:2] == ("cryptsetup", "reencrypt"):
            raise dw.Failed("lost contact")
        return out
    monkeypatch.setattr(de, "run", run)
    assert de.main(["encrypt", photos.spot]) == 0
    assert list(photos.drives.glob("*.key")) and "wizard_" in (photos.etc / "crypttab").read_text()


def test_docker_that_does_not_answer_leaves_the_apps_to_the_service(photos):
    photos.fail["docker version"] = "no answer"
    assert de.main(["encrypt", photos.spot]) == 0
    assert "start by themselves once it does: photos-1" in photos.out[-1]
    assert json.loads(next(photos.drives.glob("*.json")).read_text())["apps"] == ["photos-1"]


def test_a_drive_that_stops_answering_keeps_its_key(photos):
    photos.fail["cryptsetup reencrypt"], photos.gone = "I/O error", True
    with pytest.raises(SystemExit, match="doesn't answer.*keep the recovery key"):
        de.main(["encrypt", photos.spot])
    assert list(photos.drives.glob("*.key")) and "wizard_" in (photos.etc / "crypttab").read_text()
    assert not photos.ran("docker restart"), "an app would begin afresh in the empty folder"


def test_apps_stay_stopped_while_the_drive_is_not_back(photos):
    photos.stays_away = True
    with pytest.raises(SystemExit, match="is being encrypted but is not back.*Stopped until the drive is back: photos-1"):
        de.main(["encrypt", photos.spot])
    assert not photos.ran("docker restart")
    job = json.loads(next(photos.drives.glob("*.json")).read_text())
    assert job["apps"] == ["photos-1"], "the service starts them once it is"


@pytest.mark.parametrize("volume,why", [
    (part("sda1", "crypto_LUKS", uuid="x"), "already encrypted"),
    (part("sda1", "exfat", ["/mnt/x"], uuid="x"), "only ext4"),
    (part("sda1", "ext4", uuid="x"), "say where this drive belongs"),
    (part("sda1", "ext4", ["/mnt/x", "/mnt/y"], uuid="x"), "also mounted at /mnt/y"),
])
def test_drives_it_cannot_encrypt_are_refused_first(box, volume, why):
    box.tops = [SYSTEM, whole("sda", volume)]
    with pytest.raises(SystemExit, match=why):
        de.main(["encrypt", "/dev/sda1"])


def test_a_drive_somewhere_else_than_fstab_says_is_refused(photos):
    (photos.etc / "fstab").write_text(f"UUID={FS} /mnt/elsewhere ext4 defaults 0 2\n")
    with pytest.raises(SystemExit, match="fstab puts it at /mnt/elsewhere"):
        de.main(["encrypt", photos.spot])


def test_fstabs_folder_comes_first_and_the_bound_one_after_it(photos):
    (photos.etc / "fstab").write_text(f"UUID={FS} {photos.spot} ext4 defaults 0 2\n{photos.spot} /opt/photos none bind 0 0\n")
    assert de._place(part("sda1", "ext4", ["/opt/photos", photos.spot], uuid=FS)) == [photos.spot, "/opt/photos"]


@pytest.mark.parametrize("spot", ["/etc", "/mnt"])
def test_encrypt_takes_no_folder_of_the_system(box, spot):
    box.tops = [SYSTEM, whole("sda", part("sda1", "ext4", uuid=FS))]
    with pytest.raises(SystemExit, match="choose a folder"):
        de.main(["encrypt", "/dev/sda1", spot])


def test_a_full_drive_is_refused_before_the_question(photos):
    photos.room = 50 * 1024 ** 2
    with pytest.raises(SystemExit, match="too full"):
        de.main(["encrypt", photos.spot])


@pytest.mark.parametrize("asked", ["/", "/dev/nvme0n1", "/dev/nvme0n1p1"])
def test_the_disk_wizardos_runs_from_is_never_touched(box, asked):
    box.tops = [SYSTEM]
    for argv in (["encrypt", asked], ["setup", asked, "/mnt/x"]):
        with pytest.raises(SystemExit, match="never changed"):
            de.main(argv)


def test_fstab_by_another_name_moves_to_the_id_that_survives(photos):
    """/dev/sda1 names the encrypted outside afterwards; the file system's own id still names the files."""
    (photos.etc / "fstab").write_text(f"/dev/sda1 {photos.spot} ext4 defaults 0 2\nUUID=root / ext4 defaults 0 1\n")
    de.main(["encrypt", "/dev/sda1"])
    assert (photos.etc / "fstab").read_text() == \
        f"UUID={FS} {photos.spot} ext4 defaults,{MOUNT} 0 2\nUUID=root / ext4 defaults 0 1\n"


def test_a_folder_name_with_a_space_survives_fstab(photos):
    de.set_fstab({"uuid": "n", "path": "/dev/none", "fstype": "ext4"}, "/mnt/my photos")
    assert f"UUID=n /mnt/my\\040photos ext4 defaults,{MOUNT} 0 2" in (photos.etc / "fstab").read_text()
    assert de._spots({"uuid": "n", "path": "/dev/none", "mountpoints": [None]}) == ["/mnt/my photos"]


# --- a new drive --------------------------------------------------------------------------------------------------------

@pytest.fixture
def empty(box, monkeypatch):
    box.tops = [SYSTEM, whole("sdb", part("sdb1", "exfat", uuid="OLD"), model="T7")]
    box.typed = ["erase", "start"]
    monkeypatch.setattr(de.os, "chown", lambda *a: None)
    monkeypatch.setattr(dw, "opens", lambda device, key: True)
    monkeypatch.setattr(de, "_mount_all", lambda volume, spots, name: box.log.append(("mount", *spots)) or True)
    return box


def test_setup_gives_the_box_a_key_of_its_own(empty):
    assert de.main(["setup", "/dev/sdb", "/mnt/new-photos"]) == 0
    assert any("ERASES the whole drive" in t and "exfat" in t for t in empty.out)
    tools = ("wipefs", "cryptsetup", "mkfs.ext4", "mount")
    assert [f"{a[0]} {a[1]}" for a in empty.log if a[0] in tools] == [
        "wipefs -a", "wipefs -a", "cryptsetup luksFormat", "cryptsetup luksAddKey", "cryptsetup open", "mkfs.ext4 -q",
        "mount /mnt/new-photos"]
    key = next(empty.drives.glob("*.key")).read_bytes()
    assert len(key) == 64 and empty.key().encode() not in key
    assert f"/mnt/new-photos ext4 defaults,{MOUNT} 0 2" in (empty.etc / "fstab").read_text()


def test_a_setup_that_fails_leaves_no_lines_behind(empty):
    empty.fail["mkfs.ext4"] = "write error"
    with pytest.raises(SystemExit, match="write error.*run this again"):
        de.main(["setup", "/dev/sdb", "/mnt/new-photos"])
    assert empty.ran("cryptsetup close") and not list(empty.drives.iterdir())
    assert (empty.etc / "crypttab").read_text() == (empty.etc / "fstab").read_text() == "# kept\n"


@pytest.mark.parametrize("spot", ["/etc/photos", "/mnt", "/mnt/../etc/x", "relative"])
def test_setup_only_takes_a_folder_for_drives(empty, spot):
    with pytest.raises(SystemExit, match="choose a folder"):
        de.main(["setup", "/dev/sdb", spot])


def test_setup_refuses_a_drive_in_use_and_a_part_of_one(empty):
    with pytest.raises(SystemExit, match="whole drive"):
        de.main(["setup", "/dev/sdb1", "/mnt/p"])
    empty.tops = [SYSTEM, whole("sdb", part("sdb1", "ext4", ["/mnt/x"], uuid="OLD"))]
    with pytest.raises(SystemExit, match="in use"):
        de.main(["setup", "/dev/sdb", "/mnt/p"])
    assert not empty.ran("wipefs")


# --- the service that goes on -------------------------------------------------------------------------------------------

@pytest.fixture
def started(box, monkeypatch):
    box.drives.mkdir()
    (box.drives / "w.key").write_text("recovery")
    dw.note("w", {"uuid": "L", "fs": FS, "mount": "/mnt/photos", "apps": ["photos-1"], "percent": 0})
    (box.etc / "crypttab").write_text("# kept\nw UUID=L /k luks,nofail\n")
    dw.unit("w").write_text("unit")
    monkeypatch.setattr(dw, "MAPPER", box.etc)
    monkeypatch.setattr(dw, "opens", lambda device, key: key.exists())
    return box


def test_the_service_waits_for_an_unplugged_drive(started):
    assert dw.work("w") == 75 and (started.drives / "w.key").exists()


def test_a_start_that_was_cut_off_is_taken_back(started):
    (dw.BY_UUID / FS).touch()
    assert dw.work("w") == 0
    assert (started.etc / "crypttab").read_text() == "# kept\n" and not list(started.drives.iterdir())
    assert started.ran("docker restart") and not dw.unit("w").exists()


def test_an_unplugged_drive_never_loses_its_key(started, monkeypatch):
    """The opened half stays behind under the files' own id. That is not the plain drive from before."""
    (started.etc / "dm-0").touch()
    (dw.BY_UUID / FS).symlink_to(started.etc / "dm-0")
    assert dw.work("w") == 75 and (started.drives / "w.key").exists()
    (dw.BY_UUID / FS).unlink()
    (dw.BY_UUID / FS).touch()
    (dw.MAPPER / "w").touch()
    assert dw.work("w") == 75 and (started.drives / "w.key").exists()


def test_the_service_starts_no_app_without_the_drive(started):
    (dw.BY_UUID / FS).touch()
    started.stays_away = True
    assert dw.work("w") == 75 and not started.ran("docker restart")
    assert json.loads((started.drives / "w.json").read_text())["apps"] == ["photos-1"]


def test_apps_are_remembered_until_docker_answers(started, monkeypatch):
    """After a power cut Docker may not be there yet: the apps stayed down, and nothing knew which they were."""
    (dw.BY_UUID / FS).touch()
    started.fail["docker version"] = "no answer"
    assert dw.work("w") == 75 and not started.ran("docker restart")
    assert json.loads((started.drives / "w.json").read_text())["apps"] == ["photos-1"]
    started.fail.clear()
    assert dw.work("w") == 0 and started.ran("docker restart") == ["docker restart photos-1"]


def test_apps_come_back_while_the_drive_is_still_being_encrypted(started, monkeypatch):
    (dw.BY_UUID / "L").touch()
    left = [True, False]
    monkeypatch.setattr(dw, "encrypting", lambda device: left.pop(0))
    monkeypatch.setattr(dw, "percent", lambda device: 5)
    started.fail["docker version"] = "no answer"

    class P:
        returncode, waits = None, 0

        def wait(self, timeout):
            self.waits += 1
            if self.waits == 1:
                assert json.loads((started.drives / "w.json").read_text())["apps"] == ["photos-1"]
                started.fail.clear()
                raise subprocess.TimeoutExpired("cryptsetup", timeout)
            assert started.ran("docker restart") == ["docker restart photos-1"], "not only after days of encrypting"
            self.returncode = 0
    monkeypatch.setattr(dw.subprocess, "Popen", lambda argv, **kw: P())
    assert dw.work("w") == 0 and len(started.ran("docker restart")) == 1


def test_it_goes_on_says_how_far_and_then_replaces_the_key(started, monkeypatch):
    (dw.BY_UUID / "L").touch()
    left, notes, real = [True, False], [], dw.note
    monkeypatch.setattr(dw, "encrypting", lambda device: left.pop(0))
    monkeypatch.setattr(dw, "note", lambda n, job: (notes.append(job["percent"]), real(n, job)))

    class P:
        returncode, waits = None, 0

        def wait(self, timeout):
            self.waits += 1
            if self.waits == 1:
                raise subprocess.TimeoutExpired("cryptsetup", timeout)
            self.returncode = 0
    monkeypatch.setattr(dw.subprocess, "Popen", lambda argv, **kw: started.log.append(tuple(argv)) or P())
    monkeypatch.setattr(dw, "percent", lambda device: 12 + len(notes))
    assert dw.work("w") == 0 and notes == [12, 13]
    assert "--resume-only --active-name w" in started.ran("cryptsetup reencrypt")[0]
    assert started.ran("systemctl start systemd-cryptsetup@w.service") and started.ran("mount /mnt/photos")
    assert len((started.drives / "w.key").read_bytes()) == 64
    assert [p.name for p in started.drives.iterdir()] == ["w.key"]
    assert "w UUID=L" in (started.etc / "crypttab").read_text()


def test_percent_comes_from_the_drives_own_header(monkeypatch):
    segments = {"0": {"type": "linear", "offset": "3000", "size": "100"}, "1": {"type": "linear", "offset": "100", "size": "1100"},
                "2": {"type": "crypt", "offset": "1200", "size": "1800"},
                "3": {"type": "linear", "offset": "0", "size": "2900", "flags": ["backup-previous"]},
                "4": {"type": "crypt", "offset": "100", "size": "dynamic", "flags": ["backup-final"]}}
    monkeypatch.setattr(dw, "run", lambda *a, **kw: json.dumps({"segments": segments}))
    assert dw.percent("/dev/x") == 60


def test_the_service_stands_alone():
    """Root runs a copy of it in isolated mode: an import of the package would only fail there."""
    r = subprocess.run([sys.executable, "-I", dw.__file__, "no-such-drive"], capture_output=True, text=True)
    assert r.returncode == 1 and "not finished" in r.stderr and "Traceback" not in r.stderr


def test_health_says_how_far_it_is(monkeypatch, tmp_path):
    for name in ("CRYPTTAB", "FSTAB"):
        monkeypatch.setattr(disk, name, tmp_path / "none")
    monkeypatch.setattr(disk, "DRIVES", tmp_path)
    (tmp_path / "w.json").write_text('{"percent": 34.9}')
    drive = whole("sda", part("sda1", "crypto_LUKS", children=[part("w", "ext4", ["/mnt/p"], type="crypt")]), model="T7")
    monkeypatch.setattr(disk, "_run", lambda cmd, timeout=10: (0, json.dumps({"blockdevices": [drive]})))
    row = disk._data_row(disk.disks()[0], False)
    assert row["value"] == "encrypting, 34%" and row["status"] == "warn" and "goes on by itself" in row["detail"]


@pytest.mark.parametrize("fstype,at,says", [
    ("ext4", "/mnt/p", "You can encrypt it and keep its files"),
    ("exfat", "/mnt/p", "copy the files somewhere else first"),
    ("ext4", "/home", "read everything on it."),
])
def test_health_advises_only_what_the_command_can_do(monkeypatch, tmp_path, fstype, at, says):
    monkeypatch.setattr(disk, "FSTAB", tmp_path / "none")
    drive = whole("sda", part("sda1", fstype, [at]), model="T7")
    monkeypatch.setattr(disk, "_run", lambda cmd, timeout=10: (0, json.dumps({"blockdevices": [drive]})))
    detail = disk._data_row(disk.disks()[0], False)["detail"]
    assert says in detail and (at != "/home" or detail.endswith(says))
