"""wizard-os#1949: an external drive for the photos, set up by the owner from the chat."""
import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from wam import external_drive as ed
from wam import external_drive_root as half
from wam import feature_switches, gateway_keys

GB = 1000 ** 3
PIN = "482913"


def part(name, mounts=(), fstype="exfat", uuid="AAAA-0001", kind="part", label="OLD"):
    return {"name": name, "kname": name, "path": f"/dev/{name}", "type": kind, "size": 500 * GB, "fstype": fstype,
            "label": label, "uuid": uuid, "mountpoints": list(mounts)}


def disk(name, serial, children=(), tran="usb", **more):
    return {"name": name, "kname": name, "path": f"/dev/{name}", "type": "disk", "size": 500 * GB, "vendor": "SanDisk ",
            "model": "Extreme", "serial": serial, "tran": tran, "ro": False, "fstype": None, "label": None,
            "uuid": None, "ptuuid": "pt1", "mountpoints": [None], "children": list(children), **more}


def read(*disks, seq=lambda k: "7"):
    return half.read_drives(lambda: json.dumps({"blockdevices": list(disks)}), seq, {d["kname"]: d["serial"] for d in disks}.get)


# --- which drives may be used -------------------------------------------------------------------------------------------

def test_internal_disks_are_never_offered():
    assert read(disk("nvme0n1", "I1", [part("nvme0n1p2", ["/"])], tran="nvme"), disk("sda", "I2", tran="sata")) == []


@pytest.mark.parametrize("children,more,why", [
    ([part("sdb1", ["/boot/efi"]), part("sdb2", ["/"])], {}, "system"),
    ([part("sdb1", ["[SWAP]"])], {}, "system"),
    ([part("sdb1", ["/srv/data"])], {}, "busy"),
    ([{**part("sdb1"), "children": [part("vg-root", ["/"], kind="lvm")]}], {}, "system"),
    ([{**part("sdb1", fstype="crypto_LUKS"), "children": [part("open", kind="crypt")]}], {}, "busy"),
    ([part("sdb1", fstype="zfs_member")], {}, "busy"),
    ([part("sdb1", fstype="linux_raid_member")], {}, "busy"),
    ([part("sdb1")], {"ro": True}, "read_only"),
    ([part("sdb1")], {"size": 1000}, "too_small"),
    ([part("sdb1", ["/media/storage"])], {}, "busy"),
    ([part("sdb1", ["/media/owner/MY DISK"])], {}, "busy"),          # also what a desktop opened by itself
    ([part("sdb1", [str(half.MOUNT)])], {}, ""),
    ([part("sdb1")], {}, ""),
])
def test_what_refuses_a_drive(children, more, why):
    [d] = read(disk("sdb", "S1", children, **more))
    assert d["refused"] == why


def test_the_serial_number_is_the_drives_own_and_never_made_up(tmp_path):
    usb = tmp_path / "devices/usb1/1-1"
    disk_at = usb / "1-1:1.0/host0/target0/0:0:0:0/block/sdb"
    disk_at.mkdir(parents=True)
    (usb / "idVendor").write_text("0781\n")
    (tmp_path / "sdb").symlink_to(disk_at)
    assert half.usb_serial("sdb", tmp_path) == ""
    (usb / "serial").write_text("4C53 01\n")
    assert half.usb_serial("sdb", tmp_path) == "4C53 01" and half.usb_serial("sdz", tmp_path) == ""


@pytest.mark.parametrize("stuck,dead,held,answer", [(0, False, False, "free"), (3, False, False, "free"), (99, False, False, "busy"),
                                                    (99, True, False, "free"), (0, False, True, "busy")])
def test_a_drive_is_let_go_only_when_nothing_holds_it(monkeypatch, tmp_path, stuck, dead, held, answer):
    """Never a lazy unmount while the drive is still there: the card would say it can be unplugged."""
    ran, left, there = [], [stuck], read(disk("sdb", "S1"))

    def run(*argv, **k):
        ran.append(argv)
        left[0] = 0 if "-l" in argv else left[0] - 1
        return ""
    monkeypatch.setattr(half, "run", run)
    monkeypatch.setattr(half, "_mounted", lambda: ("0:0" if dead else "1:1") if left[0] > 0 else "")
    monkeypatch.setattr(half, "Path", lambda p: tmp_path / ("none" if "0:0" in p else ""))
    monkeypatch.setattr(half, "_free", lambda path: not held)
    monkeypatch.setattr(half, "read_drives", lambda: [] if dead else there)
    monkeypatch.setattr(half.time, "sleep", lambda s: None)
    ident = there[0]["id"]
    if answer == "busy":
        with pytest.raises(half.Refused, match="busy"):
            half.unmount(ident)
    else:
        assert half.unmount(ident) == {}
    assert any("-l" in argv for argv in ran) is dead and all(argv[-1] == str(half.MOUNT) for argv in ran)


@pytest.mark.parametrize("verb", [lambda d: half.look(d["id"], d["seal"]), lambda d: half.erase(d["id"], d["seal"])])
def test_a_drive_something_holds_is_left_alone(monkeypatch, verb):
    [d] = read(disk("sdb", "S1", [part("sdb1")]))
    ran = []
    monkeypatch.setattr(half, "run", lambda *a, **k: ran.append(a) or "")
    monkeypatch.setattr(half, "_need_format_tool", lambda: None)
    monkeypatch.setattr(half, "find", lambda i, s: d)
    monkeypatch.setattr(half, "_free", lambda path: False)
    with pytest.raises(half.Refused, match="busy"):
        verb(d)
    assert ran == []


def test_drives_that_look_the_same_or_have_no_serial_are_refused():
    assert [d["refused"] for d in read(disk("sdb", "S1"), disk("sdc", "S1"))] == ["ambiguous", "ambiguous"]
    assert [d["refused"] for d in read(disk("sdb", ""), disk("sdc", ""))] == ["no_serial"] * 2
    assert [d["refused"] for d in read(disk("sdb", "S1"), seq=lambda k: "")] == ["ambiguous"]
    assert [d["refused"] for d in read(disk("sdb", "S1"), disk("sdc", "S2"))] == ["", ""]


def test_a_seal_covers_the_drive_its_content_and_this_plugging_in():
    [a] = read(disk("sdb", "S1", [part("sdb1")]))
    [replugged] = read(disk("sdb", "S1", [part("sdb1")]), seq=lambda k: "8")
    [other] = read(disk("sdb", "S1", [part("sdb1", uuid="BBBB-0002")]))
    assert a["id"] == replugged["id"] == other["id"]
    assert len({a["seal"], replugged["seal"], other["seal"]}) == 3
    for now in (replugged, other):
        with pytest.raises(half.Refused, match="changed"):
            half.find(a["id"], a["seal"], read=lambda now=now: [now])
    with pytest.raises(half.Refused, match="gone"):
        half.find(a["id"], a["seal"], read=lambda: [])


def test_lsblk_is_asked_for_a_tree():
    """Without NAME lsblk lists partitions beside their disk, and a system drive would look empty."""
    assert "NAME" in half.COLUMNS.split(",")


def test_erase_writes_nothing_to_a_drive_that_changed(monkeypatch):
    [d] = read(disk("sdb", "S1", [part("sdb1")]))
    ran, really_find = [], half.find
    monkeypatch.setattr(half, "run", lambda *a, **k: ran.append(a) or "")
    monkeypatch.setattr(half, "_need_format_tool", lambda: None)
    monkeypatch.setattr(half, "find", lambda i, s: really_find(i, s, read=lambda: [d]))
    with pytest.raises(half.Refused, match="changed"):
        half.erase(d["id"], "another seal")
    assert ran == []


def test_erase_stops_before_the_next_write_when_the_drive_is_swapped(monkeypatch):
    [d] = read(disk("sdb", "S1", [part("sdb1")]))
    ran, seqs = [], iter(["7", "7", "9", "9"])
    monkeypatch.setattr(half, "run", lambda *a, **k: ran.append(a[0]) or "")
    monkeypatch.setattr(half, "_need_format_tool", lambda: None)
    monkeypatch.setattr(half, "find", lambda i, s: d)
    monkeypatch.setattr(half, "_seq", lambda k: next(seqs, "9"))
    monkeypatch.setattr(half, "_free", lambda path: True)
    with pytest.raises(half.Refused, match="gone"):
        half.erase(d["id"], d["seal"])
    assert ran == ["wipefs", "wipefs"]           # the volume and the table of the right drive, then nothing


@pytest.mark.parametrize("argv", [[], ["rm", "-rf"], ["look"], ["erase", "a"], ["mount", "a", "b", "c"], ["unmount"]])
def test_the_root_half_knows_only_its_verbs(argv, capsys, monkeypatch):
    monkeypatch.setattr(half.os, "geteuid", lambda: 0)
    assert half.main(argv) == 2
    assert json.loads(capsys.readouterr().out)["refused"] == "failed"


# --- the owner's yes ----------------------------------------------------------------------------------------------------

class Box:
    """One drive in a folder, and a library with photos. `seq` goes up each time the drive is plugged in."""

    def __init__(self, tmp: Path):
        self.c = SimpleNamespace(home=tmp / "home", runtipi_root=tmp / "rt")
        self.c.home.mkdir()
        self.at, self.seq, self.here, self.calls, self.mounted = tmp / "drive", 7, True, [], False
        self.at.mkdir()
        self.parts = [part("sdb1")]
        self.lib = self.c.runtipi_root / ed.LIBRARY / "upload/u/ab"
        self.lib.mkdir(parents=True)
        for i in range(5):
            self.photo(f"{i}.jpg", bytes([i]) * (1000 + i))
        self.free, self.left = 400 * GB, 0
        self.during = lambda verb: None

    def photo(self, name, data):
        (self.lib / name).write_bytes(data)
        os.utime(self.lib / name, (1.7e9, 1.7e9))

    def drives(self):
        return read(disk("sdb", "S1", self.parts), seq=lambda k: str(self.seq)) if self.here else []

    def root(self, verb, *args, timeout=0):
        self.calls.append((verb, *args))
        self.during(verb)
        if not self.here and verb != "unmount":
            raise ed.Refused(409, "gone")
        if verb == "look":
            return {"volumes": [{"fstype": "exfat", "label": "OLD", "size": 500 * GB, "used": 9, "names": ["Taxes"], "more": 0,
                                 "free": self.free, "left": self.left}]}
        if verb == "erase":
            self.parts = [part("sdb1", uuid="NEW-1", label="WIZARD")]
            return {"uuid": "NEW-1"}
        return {"at": str(self.at), "plugged": str(self.seq)} if verb == "mount" else {}

    def own(self, uuid="AAAA-0001"):
        """As if this Wizard had made that volume earlier."""
        return ed.Ledger(ed._copies(self.c, self.drives()[0]["id"], uuid), new=True)

    def ask(self, **body):
        return ed.handle(self.c, "POST", {}, body)

    def review(self, action="erase", photos=True):
        code, out = self.ask(op="review", drive=self.drives()[0]["id"], action=action, photos=photos)
        assert code == 200, out
        return out

    def finish(self):
        ed._worker.join(20)
        return ed.job(self.c)

    def copied(self):
        return sorted(p.read_bytes() for p in (self.at / ed.FOLDER).rglob("*") if p.is_file())


@pytest.fixture
def box(tmp_path, monkeypatch):
    b = Box(tmp_path)
    monkeypatch.setattr(ed, "drives", b.drives)
    monkeypatch.setattr(ed, "root", b.root)
    monkeypatch.setattr(ed, "cant", lambda: "")
    monkeypatch.setattr(ed, "library_opens", lambda c: True)
    monkeypatch.setattr(ed.time, "sleep", lambda s: None)
    monkeypatch.setattr(feature_switches, "state", lambda *a, **k: True)
    b.given = []
    monkeypatch.setattr(gateway_keys, "give_service", lambda c, name, doc: b.given.append(doc))
    b.told = []
    from wam import app_updates
    monkeypatch.setattr(app_updates, "_notify", lambda c, *a, **k: b.told.append(a))
    for kept in (ed._tickets, ed._kept, ed._shared):
        kept.clear()
    monkeypatch.setattr(ed, "_worker", None)
    return b


@pytest.fixture
def with_pin(box):
    ed._set_pin(box.c.home, PIN)
    return box


def test_the_first_pin_needs_the_drive_unplugged_and_plugged_in_again(box):
    seen = box.review()
    assert (seen["pin"], seen["serial"], seen["inside"][0]["names"]) == ("create", "S1", ["Taxes"])
    yes = {"op": "approve", "ticket": seen["ticket"], "pin": PIN}
    assert box.ask(**yes)[1]["error"] == "no_pin"
    assert box.ask(**yes, new_pin=True)[1]["error"] == "not_replugged"
    look = lambda: ed.handle(box.c, "GET", {"ticket": [seen["ticket"]]}, None)[1]
    assert look() == {"here": True, "replugged": False}
    box.here = False
    assert look() == {"here": False, "replugged": False}
    box.here, box.seq = True, 8
    assert look() == {"here": True, "replugged": True}
    assert box.ask(**{**yes, "pin": "123456"}, new_pin=True)[1]["error"] == "pin_weak"
    code, out = box.ask(**yes, new_pin=True)
    assert code == 202, out
    assert box.finish()["phase"] == "done"
    stored = (box.c.home / ed.PIN_FILE).read_text()
    assert PIN not in stored and (box.c.home / ed.PIN_FILE).stat().st_mode & 0o777 == 0o600


def test_another_drive_plugged_in_does_not_count(box):
    seen = box.review()
    box.seq, box.parts = 8, [part("sdb1", uuid="OTHER")]
    answers = [ed.handle(box.c, "GET", {"ticket": [seen["ticket"]]}, None) for _ in range(6)]
    assert [code for code, _ in answers] == [200] * 4 + [409, 410]


def test_a_yes_works_once_and_only_for_what_was_shown(with_pin):
    box = with_pin
    seen = box.review()
    assert box.ask(op="approve", ticket=seen["ticket"], pin=PIN)[0] == 202
    box.finish()
    assert box.ask(op="approve", ticket=seen["ticket"], pin=PIN)[1]["error"] == "expired"
    first = [c for c in box.calls if c[0] == "erase"]
    assert len(first) == 1
    seen = box.review()
    box.parts = [part("sdb1", uuid="SWAPPED")]
    assert box.ask(op="approve", ticket=seen["ticket"], pin=PIN)[1]["error"] == "changed"
    assert box.ask(op="approve", ticket=seen["ticket"], pin=PIN)[1]["error"] == "expired"
    assert [c for c in box.calls if c[0] == "erase"] == first


def test_an_old_ticket_is_worthless(with_pin):
    seen = with_pin.review()
    later = time.time() + ed.TICKET_S + 1
    assert ed.handle(with_pin.c, "POST", {}, {"op": "approve", "ticket": seen["ticket"], "pin": PIN}, later)[1]["error"] == "expired"


def test_wrong_pins_lock_and_a_new_pin_unlocks(with_pin):
    box = with_pin
    seen = box.review()
    yes = {"op": "approve", "ticket": seen["ticket"]}
    assert [box.ask(**yes, pin="000000")[1]["error"] for _ in range(5)] == ["pin_wrong"] * 5
    assert box.ask(**yes, pin=PIN)[1]["error"] == "pin_locked"
    assert not [c for c in box.calls if c[0] == "erase"]
    box.seq = 8
    ed.handle(box.c, "GET", {"ticket": [seen["ticket"]]}, None)
    assert box.ask(**yes, pin="739104", new_pin=True)[0] == 202
    box.finish()


@pytest.mark.parametrize("body", [None, [], {"op": "run", "cmd": "id"}, {"op": "review", "drive": "x", "action": "dd"},
                                  {"op": "review", "drive": ["x"], "action": "erase"}, {"op": "approve"},
                                  {"op": "approve", "ticket": {}}])
def test_anything_else_is_refused(box, body):
    code, out = ed.handle(box.c, "POST", {}, body)
    assert code >= 400 and out["message"] and box.calls == []


# --- the copy -------------------------------------------------------------------------------------------------------------

def start(box, action="erase", photos=True):
    code, out = box.ask(op="approve", ticket=box.review(action, photos)["ticket"], pin=PIN)
    assert code == 202, out


def test_every_photo_is_copied_read_back_and_kept(with_pin):
    box = with_pin
    before = {p: p.read_bytes() for p in box.lib.iterdir()}
    start(box)
    done = box.finish()
    assert (done["phase"], done["files"], done["checked"], done["not_copied"]) == ("done", 5, 5, 0)
    assert box.copied() == sorted(before.values())
    assert {p: p.read_bytes() for p in box.lib.iterdir()} == before
    assert done["message"].endswith(ed.FREE) and box.calls[-1] == ("unmount", box.drives()[0]["id"])
    assert [c[0] for c in box.calls] == ["look", "erase", "mount", "unmount", "mount", "unmount"]
    assert box.told[0][0] == "Your external drive is ready"
    box.photo("new.jpg", b"new")
    start(box, "copy")
    again = box.finish()
    assert (again["phase"], again["copied"], again["skipped"], len(box.copied())) == ("done", 1, 5, 6)


def test_a_photo_that_reads_back_wrong_is_copied_again_then_reported(with_pin, monkeypatch):
    box, real = with_pin, ed._hash_file
    bad = {hashlib.sha256((box.lib / "3.jpg").read_bytes()).hexdigest()}
    tries = []

    def rotten(path, tick):
        got = real(path, tick)
        if got in bad:
            tries.append(path)
            return "0" * 64
        return got
    monkeypatch.setattr(ed, "_hash_file", rotten)
    start(box)
    done = box.finish()
    assert len(tries) == 2 and len(box.copied()) == 4      # the bad copy is gone from the drive
    assert (done["phase"], done["checked"], done["not_copied"]) == ("failed", 4, 1)
    assert "Keep every original" in done["message"]


def test_a_pulled_drive_waits_and_goes_on_by_itself(with_pin, monkeypatch):
    box, real = with_pin, ed._put
    count = []

    def put(src, to, tick, whole):
        count.append(src)
        if len(count) == 3:
            box.here = False
            raise OSError(5, "Input/output error")
        return real(src, to, tick, whole)
    monkeypatch.setattr(ed, "_put", put)
    start(box)
    assert box.finish()["phase"] == "waiting"
    ed.check(box.c)
    assert ed.job(box.c)["phase"] == "waiting"
    assert box.ask(op="review", drive="x", action="erase")[1]["error"] == "working"
    box.here, box.seq = True, 8
    ed.check(box.c)
    done = box.finish()
    assert (done["phase"], done["checked"], done["copied"]) == ("done", 5, 5)
    assert "Every one was read back" in done["message"]
    assert len(count) == 6                       # the two that were there are not copied again
    assert len([c for c in box.calls if c[0] == "erase"]) == 1


@pytest.mark.parametrize("phase,after", [("erasing", "interrupted"), ("copying", "done"), ("checking", "done")])
def test_after_a_restart_only_a_copy_goes_on(with_pin, phase, after):
    box = with_pin
    drive = box.drives()[0]
    box.own()
    ed._note(box.c, {"id": "j", "action": "erase", "photos": True, "phase": phase, "uuid": "AAAA-0001", "seal": drive["seal"],
                     "drive": {"id": drive["id"], "name": drive["name"], "size": drive["size"]}})
    ed.check(box.c)
    if ed._worker:
        ed._worker.join(20)
    assert ed.job(box.c)["phase"] == after and len(box.told) == 1        # he hears of it either way
    assert not [c for c in box.calls if c[0] == "erase"]


def test_a_drive_pulled_while_erasing_needs_a_new_yes(with_pin):
    box = with_pin
    box.during = lambda verb: setattr(box, "here", verb != "erase" and box.here)
    start(box)
    assert box.finish()["phase"] == "interrupted"
    box.here, box.seq = True, 8
    ed.check(box.c)
    assert ed.job(box.c)["phase"] == "interrupted"


def test_a_photo_that_keeps_changing_never_counts_as_checked(with_pin, monkeypatch):
    box, real = with_pin, ed._put
    start(box)
    assert box.finish()["checked"] == 5
    (box.lib / "2.jpg").write_bytes(b"edited once")

    def put(src, to, tick, whole):
        real(src, to, tick, whole)
        src.write_bytes(b"edited again")
    monkeypatch.setattr(ed, "_put", put)
    start(box, "copy")
    done = box.finish()
    assert (done["phase"], done["checked"], done["not_copied"]) == ("failed", 4, 1)
    assert "still arriving" in done["message"]


def test_the_private_gateway_reaches_it_and_nothing_below_it():
    from wam import store_install
    assert store_install.gateway_path_ok("/_external-drive")
    assert not store_install.gateway_path_ok("/_external-drive/erase")


def test_photos_that_do_not_fit_never_cost_the_drive_its_content(with_pin, monkeypatch):
    box = with_pin
    monkeypatch.setattr(ed, "originals", lambda c: {"upload/big.mp4": os.stat_result((0o100644, 1, 1, 1, 0, 0, 501 * GB, 0, 0, 0))})
    seen = box.review()
    assert seen["fits"] is False
    assert box.ask(op="approve", ticket=seen["ticket"], pin=PIN)[1]["error"] == "too_full"
    assert box.review(photos=False)["fits"] is True and not [c for c in box.calls if c[0] == "erase"]


def test_a_library_that_is_not_where_it_should_be_is_not_an_empty_one(box):
    (box.c.home / "apps.json").write_text(json.dumps({"apps": [{"id": "photos"}]}))
    assert ed.photos(box.c)["files"] == 5
    box.c.runtipi_root = box.c.home / "elsewhere"
    assert ed.photos(box.c)["readable"] is False


def test_stopped_just_before_the_plug_was_pulled_stays_stopped(with_pin, monkeypatch):
    box = with_pin

    def put(src, to, tick, whole):
        box.ask(op="stop")
        box.here = False
        raise OSError(5, "Input/output error")
    monkeypatch.setattr(ed, "_put", put)
    start(box)
    assert box.finish()["phase"] == "stopped"


def test_a_copy_goes_on_only_once_the_volume_is_known_again(with_pin):
    box = with_pin
    drive, known = box.drives()[0], box.parts
    box.own()
    ed._note(box.c, {"id": "j", "action": "copy", "photos": True, "phase": "waiting", "uuid": "AAAA-0001",
                     "drive": {"id": drive["id"], "name": "x", "size": 1}})
    box.parts = []
    ed.check(box.c)
    assert ed._worker is None and ed.job(box.c)["phase"] == "waiting"
    box.parts = known
    ed.check(box.c)
    assert box.finish()["phase"] == "done"


@pytest.mark.parametrize("hop,code", [("100.64.0.1", 403), ("", 403), ("100.64.0.9", 200)])
def test_a_program_on_the_box_cannot_even_read(box, monkeypatch, hop, code):
    from wam import cli, store_install
    monkeypatch.setattr(store_install, "own_ips", lambda: {"100.64.0.1"})
    said = []
    handler = SimpleNamespace(headers={"X-Forwarded-For": hop}, cfg=box.c, path="/_external-drive?ticket=",
                              _json=lambda status, doc: said.append((status, doc)))
    cli.StoreHandler._external_drive(handler, "GET")
    assert said[0][0] == code and ("drives" in said[0][1]) is (code == 200)


@pytest.mark.parametrize("when", ["before", "after"])
def test_an_unreadable_library_never_costs_the_drive_its_content(with_pin, monkeypatch, when):
    def no(c):
        raise PermissionError(13, "no")
    box = with_pin
    seen = box.review() if when == "after" else None
    monkeypatch.setattr(ed, "originals", no)
    if when == "before":
        assert box.ask(op="review", drive=box.drives()[0]["id"], action="erase", photos=True)[1]["error"] == "library"
        assert box.review(photos=False)["ticket"]
    else:
        assert box.ask(op="approve", ticket=seen["ticket"], pin=PIN)[0] == 202
        done = box.finish()
        assert done["phase"] == "failed" and "Nothing was erased" in done["message"]
    assert not [c for c in box.calls if c[0] == "erase"]


# --- never guess what a drive is for, and one way out ----------------------------------------------------------------------

def test_photos_only_go_onto_a_volume_this_wizard_made(with_pin):
    """A Mac's drive has a small FAT volume in front (EFI), a shop's has one big exFAT one: neither is a place for photos."""
    box = with_pin
    for parts in ([part("sdb1", fstype="vfat", label="EFI", uuid="67E3-17ED"), part("sdb2", fstype="apfs", uuid="a-1")],
                  [part("sdb1", fstype="exfat", label="T7")], [part("sdb1", fstype="vfat", label="USB")]):
        box.parts = parts
        assert ed.public_drive(box.c, box.drives()[0])["can_copy"] is False
        assert box.ask(op="review", drive=box.drives()[0]["id"], action="copy")[1]["error"] == "cant_copy"
    start(box)
    assert box.finish()["phase"] == "done" and ed.public_drive(box.c, box.drives()[0])["can_copy"] is True


class Killed(BaseException):
    """`kill -9`: nothing after it runs."""


@pytest.mark.parametrize("at", ["in a file", "between two files", "before the name"])
def test_a_restart_on_a_drive_the_photos_only_just_fit(with_pin, monkeypatch, at):
    """What was copied before the restart was counted as used and as still to copy: 'too full', for good."""
    box, real, cluster = with_pin, ed._put, 4096
    for i in range(5):
        box.photo(f"{i}.jpg", bytes([i]) * 40_000)

    def used():
        return sum(-(-p.stat().st_size // cluster) * cluster if p.is_file() else cluster for p in box.at.rglob("*/*"))
    size = ed._room(ed.originals(box.c), cluster) + cluster
    monkeypatch.setattr(ed.os, "statvfs", lambda p: SimpleNamespace(f_frsize=cluster, f_bavail=(size - used()) // cluster))
    drive, count = box.drives()[0], []
    box.own()
    record = {"id": "j", "action": "copy", "photos": True, "phase": "copying", "uuid": "AAAA-0001",
              "drive": {"id": drive["id"], "name": "x", "size": 1}}

    def put(src, to, tick, whole):
        count.append(src)
        if len(count) != 4:
            return real(src, to, tick, whole)
        if at != "between two files":
            to.with_name(to.name + ed.PART).write_bytes(src.read_bytes()[:30_000 if at == "in a file" else None])
        if at == "before the name":
            whole(hashlib.sha256(src.read_bytes()).hexdigest())
        raise Killed
    monkeypatch.setattr(ed, "_put", put)
    with pytest.raises(Killed):
        ed._copy(box.c, dict(record))
    ed._note(box.c, {**record, "phase": "copying"})
    ed.check(box.c)
    done = box.finish()
    assert (done["phase"], done["checked"]) == ("done", 5), done["message"]
    assert len(count) == 6 and len(box.copied()) == 5            # only the one it was working on is copied again


def test_copies_nobody_wrote_down_make_way_for_themselves(with_pin, monkeypatch):
    box = with_pin
    start(box)
    assert box.finish()["phase"] == "done"
    box.own("NEW-1")                                             # the list is lost, the files are there
    monkeypatch.setattr(ed.os, "statvfs", lambda p: SimpleNamespace(f_frsize=512, f_bavail=40))
    start(box, "copy")
    assert (box.finish()["phase"], len(box.copied())) == ("done", 5)


def test_someone_elses_files_on_the_drive_stay(with_pin):
    box = with_pin
    box.own()
    (box.at / ed.FOLDER).mkdir()
    (box.at / ed.FOLDER / "my film.part").write_bytes(b"his")
    start(box, "copy")
    assert box.finish()["phase"] == "done" and (box.at / ed.FOLDER / "my film.part").read_bytes() == b"his"


@pytest.mark.parametrize("ending", ["done", "stopped", "failed", "broken"])
def test_however_a_job_ends_it_never_says_unplug_while_the_drive_is_in_use(with_pin, monkeypatch, ending):
    box, real, held = with_pin, ed._put, [False]

    def root(verb, *args, timeout=0):
        if verb == "unmount" and held[0]:
            raise ed.Refused(409, "busy")
        return box.root(verb, *args)

    def put(src, to, tick, whole):
        if ending == "stopped":
            box.ask(op="stop")
            tick(1)
        if ending == "failed":
            raise OSError(5, "Input/output error")
        if ending == "broken":
            raise KeyError("x")
        return real(src, to, tick, whole)

    def opens(c):
        held[0] = True
        return True
    monkeypatch.setattr(ed, "root", root)
    monkeypatch.setattr(ed, "_put", put)
    monkeypatch.setattr(ed, "library_opens", opens)
    held[0] = ending != "done"
    start(box)
    ended = box.finish()
    assert ended["phase"] == ("failed" if ending == "broken" else ending)
    assert ended["message"].endswith(ed.HELD) and ed.FREE not in ended["message"]
    ed.check(box.c)
    assert ed.job(box.c)["message"].endswith(ed.HELD)
    held[0] = False
    ed.check(box.c)
    assert ed.job(box.c)["message"].endswith(ed.FREE) and ed.HELD not in ed.job(box.c)["message"]


def test_stop_counts_while_the_last_round_of_an_unplugged_copy_still_runs(with_pin, monkeypatch):
    box = with_pin
    drive = box.drives()[0]
    box.own()
    box.here = False
    ed._note(box.c, {"id": "j", "action": "copy", "photos": True, "phase": "waiting", "uuid": "AAAA-0001",
                     "drive": {"id": drive["id"], "name": "x", "size": 1}})
    monkeypatch.setattr(ed, "_worker", SimpleNamespace(is_alive=lambda: True))
    assert box.ask(op="stop")[1]["job"]["phase"] == "stopped"
    monkeypatch.setattr(ed, "_worker", None)
    box.here = True
    ed.check(box.c)
    assert ed._worker is None and ed.job(box.c)["phase"] == "stopped"


def test_unplugged_and_back_before_the_copy_noticed_still_goes_on(with_pin, monkeypatch):
    box, real = with_pin, ed._put

    def put(src, to, tick, whole):
        if box.seq == 7:
            box.seq = 8
            raise OSError(5, "Input/output error")
        return real(src, to, tick, whole)
    monkeypatch.setattr(ed, "_put", put)
    start(box)
    assert box.finish()["phase"] == "waiting"
    ed.check(box.c)
    assert box.finish()["phase"] == "done"


def test_a_desktop_that_opens_the_drive_when_it_is_plugged_in_again_loses_nothing(box):
    seen = box.review()
    box.seq, box.parts = 8, [part("sdb1", ["/media/owner/OLD"])]
    look = lambda: ed.handle(box.c, "GET", {"ticket": [seen["ticket"]]}, None)
    assert [look()[1]["error"] for _ in range(9)] == ["busy"] * 9
    box.parts = [part("sdb1")]
    assert look()[1] == {"here": True, "replugged": True}


def test_a_drive_that_cannot_be_opened_any_more_ends_and_is_not_unplugged(with_pin, monkeypatch):
    """Damaged by the pull: said once as failed, not 'unplugged' and tried again every few seconds for good."""
    box = with_pin
    box.during = lambda verb: setattr(box, "here", False) if verb == "mount" else None
    start(box)
    assert box.finish()["phase"] == "waiting"
    box.here, box.seq = True, 8

    def broken(verb):
        if verb == "mount":
            raise ed.Refused(409, "failed")
    box.during = broken
    ed.check(box.c)
    assert box.finish()["phase"] == "failed" and len(box.told) == 1


def test_a_drive_that_comes_back_without_its_volume_does_not_wait_for_good(with_pin):
    box = with_pin
    box.during = lambda verb: setattr(box, "here", False) if verb == "mount" else None
    start(box)
    assert box.finish()["phase"] == "waiting"
    box.here, box.parts = True, []
    for _ in range(5):
        ed.check(box.c)
    assert ed.job(box.c)["phase"] == "waiting"
    ed.check(box.c)
    assert ed.job(box.c)["phase"] == "failed"


def test_a_copy_that_goes_on_is_never_closed_by_the_round_that_started_it(with_pin, monkeypatch):
    box, real = with_pin, ed._put
    hold = [True]

    def root(verb, *args, timeout=0):
        if verb == "unmount" and hold[0]:
            raise ed.Refused(409, "busy")
        return box.root(verb, *args)

    def put(src, to, tick, whole):
        if box.seq == 7:
            box.seq = 8                                  # pulled, and back at once in a desktop's hands
            raise OSError(5, "Input/output error")
        return real(src, to, tick, whole)
    monkeypatch.setattr(ed, "root", root)
    monkeypatch.setattr(ed, "_put", put)
    start(box)
    assert (box.finish()["phase"], ed.job(box.c)["held"]) == ("waiting", False)
    hold[0] = False
    started = []
    monkeypatch.setattr(ed, "_start", lambda c, record: started.append(record))
    box.calls.clear()
    ed.check(box.c)
    assert len(started) == 1 and box.calls == [] and ed.job(box.c)["message"] == ""


def test_a_drive_still_in_use_is_closed_after_the_switch_went_off_too(box, monkeypatch):
    drive = box.drives()[0]
    ed._note(box.c, {"id": "j", "phase": "done", "held": True, "message": "Ready. " + ed.HELD,
                     "drive": {"id": drive["id"], "name": "x", "size": 1}})
    monkeypatch.setattr(feature_switches, "state", lambda *a, **k: False)
    ed.check(box.c)
    assert box.calls == [("unmount", drive["id"])] and ed.job(box.c)["message"] == "Ready. " + ed.FREE


def test_a_pin_that_is_no_text_is_just_wrong(with_pin):
    assert with_pin.ask(op="approve", ticket=with_pin.review()["ticket"], pin="\ud800")[1]["error"] == "pin_wrong"


def test_switched_off_in_the_middle_closes_the_drive(box, monkeypatch):
    drive = box.drives()[0]
    ed._note(box.c, {"id": "j", "phase": "copying", "uuid": "AAAA-0001", "drive": {"id": drive["id"], "name": "x", "size": 1}})
    monkeypatch.setattr(feature_switches, "state", lambda *a, **k: False)
    ed.check(box.c)
    ed.check(box.c)
    assert ed.job(box.c)["phase"] == "stopped" and box.calls == [("unmount", drive["id"])]


# --- what an agent sees, and the switch -------------------------------------------------------------------------------------

def test_an_agent_sees_no_file_names_and_no_serial_number(box):
    ed.check(box.c)
    text = json.dumps(box.given[-1])
    assert box.given[-1]["able"] and box.given[-1]["drives"][0]["can_erase"]
    assert "Taxes" not in text and "OLD" not in text and "seal" not in text and box.calls == []


def test_the_library_is_counted_often_only_while_a_drive_is_there(box, monkeypatch):
    counted, now = [], [1000.0]
    monkeypatch.setattr(ed, "photos", lambda c: counted.append(1) or {"files": len(counted)})
    monkeypatch.setattr(ed.time, "monotonic", lambda: now[0])
    box.here = False
    for _ in range(5):
        ed.view(box.c)
        now[0] += 200
    assert len(counted) == 1
    box.here = True
    assert ed.view(box.c)["photos"] == {"files": 2}


def test_a_new_partition_whose_dev_entry_comes_later_is_waited_for(monkeypatch, tmp_path):
    [d] = read(disk("sdb", "S1", [part("sdb1")]))
    (tmp_path / "sys/block/sdb/sdb1").mkdir(parents=True)
    (tmp_path / "sys/block/sdb/sdb1/partition").write_text("1")
    real, looks = Path, []

    class Node:
        def is_block_device(self):
            looks.append(1)
            return len(looks) > 2
    monkeypatch.setattr(half, "Path", lambda p: Node() if p == "/dev/sdb1" else real(str(tmp_path) + p))
    monkeypatch.setattr(half, "run", lambda *a, **k: "NEW-1\n" if a[0] == "blkid" else "")
    monkeypatch.setattr(half, "_need_format_tool", lambda: None)
    monkeypatch.setattr(half, "find", lambda i, s: d)
    monkeypatch.setattr(half, "_seq", lambda k: d["plugged"])
    monkeypatch.setattr(half, "_free", lambda path: True)
    monkeypatch.setattr(half, "read_drives", lambda: [{**d, "volumes": [{"uuid": "NEW-1"}]}])
    monkeypatch.setattr(half.time, "sleep", lambda s: None)
    assert half.erase(d["id"], d["seal"]) == {"uuid": "NEW-1"} and len(looks) == 3


def test_a_box_that_cannot_says_so_and_offers_no_drive(box, monkeypatch):
    monkeypatch.setattr(ed, "cant", lambda: "root")
    doc = ed.view(box.c)
    assert not doc["able"] and doc["drives"] == [] and "password" in doc["why"]
    assert box.ask(op="review", drive="x", action="erase")[1]["error"] == "cant"


def test_switched_off_nothing_happens(box, monkeypatch):
    monkeypatch.setattr(feature_switches, "state", lambda *a, **k: False)
    assert ed.check(box.c) is False
    assert ed.handle(box.c, "GET", {}, None)[0] == 404 and box.ask(op="review")[0] == 404
    assert box.given == [] and box.calls == [] and list(box.c.home.iterdir()) == []
    monkeypatch.setattr(feature_switches, "state", lambda *a, **k: True)
    ed.check(box.c)
    monkeypatch.setattr(feature_switches, "state", lambda *a, **k: False)
    ed.check(box.c)
    assert box.given[-1] is None and not (box.c.home / ed.PUBLIC).exists()


def test_root_is_called_without_a_prompt_and_only_the_fixed_file(monkeypatch):
    seen = []
    monkeypatch.setattr(ed.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(ed.subprocess, "run", lambda argv, **k: seen.append((argv, k)) or
                        subprocess.CompletedProcess(argv, 1, '{"refused": "changed"}', ""))
    with pytest.raises(ed.Refused, match="not the same drive"):
        ed.root("erase", "id", "seal")
    argv, kw = seen[0]
    assert argv[:2] == ["sudo", "-n"] and argv[3] == "-I" and argv[4].endswith("wam/external_drive_root.py")
    assert argv[5:] == ["erase", "id", "seal"] and kw["stdin"] == subprocess.DEVNULL
