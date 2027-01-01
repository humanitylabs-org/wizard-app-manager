"""The root half of the external drive job (wizard-os#1949). `external_drive.py` is the only caller.

It runs as `sudo -n python3 -I external_drive_root.py <verb> ...` and prints one JSON object. The verbs are fixed and take
a drive's id, never a device path, a command or an option:

    look <id> <seal>      what is on the drive, read-only, in a mount namespace of its own
    erase <id> <seal>     new partition table and one empty exFAT volume over the whole drive
    mount <id> <uuid>     the exFAT volume with that id on that drive, for the calling user, at MOUNT
    unmount <id>          close MOUNT; answers only once nothing on this box holds the drive any more

A drive that anything else has mounted or open is refused, whatever it is for, and only MOUNT is ever unmounted.
Every verb finds the drive again by itself and refuses a system, busy, read-only, swapped or ambiguous one; `erase` looks
again before each step that writes. `seal` covers what was on the drive and this very plugging-in (the kernel's disk
sequence number), so a drive that was swapped or changed since the owner looked at it no longer matches.
Standard library only: the isolated interpreter (-I) sees nothing of the box user's.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

MOUNT = Path("/run/wizard-os/external-drive")
LOCK = Path("/run/wizard-os/external-drive.lock")
PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
COLUMNS = "NAME,KNAME,PATH,TYPE,SIZE,VENDOR,MODEL,TRAN,RO,FSTYPE,LABEL,UUID,PTUUID,MOUNTPOINTS"    # NAME makes it a tree
MIN_BYTES = 128 * 1024 ** 2
POOLS = ("LVM2_member", "linux_raid_member", "zfs_member", "bcache", "drbd", "ceph_bluestore")
MAC_READS = ("exfat", "vfat", "apfs", "hfsplus", "hfs")     # without extra software; NTFS is read-only there
LOOK_AT = {"exfat": "ro", "vfat": "ro", "ext2": "ro", "ext3": "ro,noload", "ext4": "ro,noload", "ntfs": "ro",
           "hfsplus": "ro"}
BASIC_DATA = "EBD0A0A2-B9E5-4433-87C0-68B6B72699C7"         # the partition type Macs and Windows expect for exFAT
LABEL = "WIZARD"
FOLDER = "Wizard Photos"
PART = ".part"                                               # a file that is still being written
BLKFLSBUF = 0x1261
NAMES = 12


class Refused(Exception):
    """`code` is one of external_drive.WORDS."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code, self.detail = code, detail


def run(*argv: str, stdin: str | None = None, timeout: int = 120, ok: bool = True) -> str:
    try:
        p = subprocess.run(argv, input=stdin, stdin=subprocess.DEVNULL if stdin is None else None, capture_output=True,
                           text=True, timeout=timeout, env={"PATH": PATH, "LC_ALL": "C", "DEBIAN_FRONTEND": "noninteractive"})
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Refused("failed", f"{argv[0]}: {type(e).__name__}") from None
    if ok and p.returncode:
        raise Refused("failed", f"{argv[0]}: {(p.stderr or p.stdout).strip()[-200:]}")
    return p.stdout


# --- which drives there are (also read by the App Manager itself, without root) -----------------------------------------

def _flat(node: dict) -> list[dict]:
    return [node, *(x for child in node.get("children") or [] for x in _flat(child))]


def _seq(kname: str) -> str:
    try:
        return Path(f"/sys/block/{kname}/diskseq").read_text().strip()
    except OSError:
        return ""


def _digest(*parts) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def usb_serial(kname: str, sys_block: Path = Path("/sys/block")) -> str:
    """The serial number the drive itself reports. lsblk and udev make one up from the model when it has none."""
    try:
        at = (sys_block / kname).resolve()
        device = next(p for p in at.parents if (p / "idVendor").exists())
        return (device / "serial").read_text(errors="replace").strip()
    except (OSError, StopIteration):
        return ""


def _state(nodes: list[dict]) -> str:
    """Why this drive can't be used, "" when it can."""
    mounts = [m for n in nodes for m in n.get("mountpoints") or [] if m]
    outside = [m for m in mounts if m != str(MOUNT)]
    if any(m == "[SWAP]" or m == "/" or m.startswith(("/boot", "/usr", "/var", "/home", "/etc")) for m in outside):
        return "system"
    if outside or any(n.get("fstype") in POOLS or n["type"] not in ("disk", "part") for n in nodes):
        return "busy"
    if nodes[0].get("ro"):
        return "read_only"
    return "" if int(nodes[0].get("size") or 0) >= MIN_BYTES else "too_small"


def read_drives(lsblk=None, seq=_seq, serial_of=usb_serial) -> list[dict]:
    """Every USB drive plugged in, with `refused` naming why one can't be used. Internal disks are never in the list."""
    doc = json.loads((lsblk or (lambda: run("lsblk", "-J", "-b", "-o", COLUMNS, timeout=20)))() or "{}")
    found: list[dict] = []
    for disk in doc.get("blockdevices") or []:
        size = int(disk.get("size") or 0)
        if disk.get("type") != "disk" or not size or disk.get("tran") != "usb":
            continue
        name = " ".join(" ".join(str(disk.get(k) or "").split()) for k in ("vendor", "model")).strip()
        serial = serial_of(disk["kname"])
        ident = _digest(serial, name, size)[:16]
        nodes = _flat(disk)
        volumes = [{"kname": n["kname"], "path": n["path"], "fstype": n.get("fstype") or "", "label": n.get("label") or "",
                    "uuid": n.get("uuid") or "", "size": int(n.get("size") or 0),
                    "mounts": [m for m in n.get("mountpoints") or [] if m]}
                   for n in nodes if n.get("fstype") or n["type"] == "part"]
        plugged = seq(disk["kname"])
        content = _digest(disk.get("ptuuid") or "", [[v["fstype"], v["uuid"], v["label"], v["size"]] for v in volumes])
        found.append({"id": ident, "name": name or "USB drive", "serial": serial, "size": size, "kname": disk["kname"],
                      "path": disk["path"], "plugged": plugged, "content": content, "volumes": volumes,
                      "seal": _digest(ident, content, plugged), "refused": _state(nodes) or
                      ("no_serial" if not serial else "ambiguous" if not plugged else "")})
    ids = [d["id"] for d in found]
    for d in found:
        if d["serial"] and ids.count(d["id"]) > 1:
            d["refused"] = "ambiguous"
    return found


def find(ident: str, seal: str | None = None, read=read_drives) -> dict:
    same = [d for d in read() if d["id"] == ident]
    if not same:
        raise Refused("gone")
    if same[0]["refused"]:
        raise Refused(same[0]["refused"])
    if seal is not None and same[0]["seal"] != seal:
        raise Refused("changed")
    return same[0]


def _mount(kind: str, options: str, path: str, at: Path) -> None:
    run("modprobe", "-q", kind, ok=False)    # a hardened box doesn't load a file system by itself
    run("mount", "-t", kind, "-o", options + ",nosuid,nodev,noexec", path, str(at))


# --- the verbs ----------------------------------------------------------------------------------------------------------

def look(ident: str, seal: str) -> dict:
    """What is on it. Names of the first few folders and files are for the owner's confirmation only."""
    drive, out = find(ident, seal), []
    if not _free(drive["path"]):
        raise Refused("busy")
    spot = Path(tempfile.mkdtemp(prefix="wizard-drive-"))
    try:
        for v in drive["volumes"]:
            row = {"fstype": v["fstype"], "label": v["label"], "size": v["size"], "used": None, "names": [], "more": 0,
                   "free": None, "left": 0}
            out.append(row)
            if v["fstype"] not in LOOK_AT:
                continue
            mounted = False
            try:
                _mount("ntfs3" if v["fstype"] == "ntfs" else v["fstype"], LOOK_AT[v["fstype"]], v["path"], spot)
                mounted = True
                room = os.statvfs(spot)
                names = sorted(n for n in os.listdir(spot) if not n.startswith(".") and n not in
                               ("lost+found", "System Volume Information", "$RECYCLE.BIN"))
                row.update(used=(room.f_blocks - room.f_bfree) * room.f_frsize, names=names[:NAMES],
                           more=max(0, len(names) - NAMES), free=room.f_bavail * room.f_frsize,
                           left=sum(f.stat().st_blocks * 512 for f in (spot / FOLDER).rglob("*" + PART)))
            except (Refused, OSError):       # damaged or locked: the owner reads "could not be read"
                continue
            finally:
                if mounted:
                    run("umount", str(spot), ok=False)
    finally:
        spot.rmdir()
    return {"volumes": out}


def _free(disk: str) -> bool:
    """Does nothing on this box hold the drive, in any mount namespace? The kernel refuses this open while anything does.
    What it remembers of the drive goes too, so the next read comes from the drive itself."""
    try:
        fd = os.open(disk, os.O_RDONLY | os.O_EXCL)
    except OSError:
        return False
    try:
        fcntl.ioctl(fd, BLKFLSBUF, 0)
    finally:
        os.close(fd)
    return True


def _has_format_tool() -> bool:
    """exfatprogs, not the older exfat-utils, whose mkfs.exfat takes other options."""
    return bool(shutil.which("mkfs.exfat", path=PATH)) and "exfatprogs" in run("mkfs.exfat", "-V", ok=False)


def _need_format_tool() -> None:
    if _has_format_tool():
        return
    if shutil.which("apt-get", path=PATH):
        wait = ("-o", "DPkg::Lock::Timeout=300")
        run("apt-get", *wait, "update", "-qq", timeout=600, ok=False)
        run("apt-get", *wait, "install", "-y", "-qq", "--no-install-recommends", "exfatprogs", timeout=900, ok=False)
    if not _has_format_tool():
        raise Refused("no_tool")


def cluster(size: int) -> int:
    """The smallest piece of room a file takes on a drive of this size."""
    return (32 if size <= 32 * 1024 ** 3 else 128) * 1024


def erase(ident: str, seal: str) -> dict:
    _need_format_tool()                      # before anything on the drive changes
    drive = find(ident, seal)
    disk, seq = drive["path"], drive["plugged"]

    def still() -> None:
        if _seq(drive["kname"]) != seq:
            raise Refused("gone")

    if not _free(disk):
        raise Refused("busy")
    try:
        for v in reversed(drive["volumes"]):
            still()
            run("wipefs", "-a", "-q", v["path"])
        still()
        run("wipefs", "-a", "-q", disk)
        still()
        run("sfdisk", "--quiet", "--wipe", "always", "--wipe-partitions", "always", disk,
            stdin=f"label: gpt\ntype={BASIC_DATA}, name=\"Wizard\"\n")
        part = ""
        for _ in range(40):
            run("udevadm", "settle", "--timeout=5", ok=False)
            kids = [p.name for p in Path(f"/sys/block/{drive['kname']}").glob(f"{drive['kname']}*") if (p / "partition").exists()]
            if len(kids) == 1 and Path(f"/dev/{kids[0]}").is_block_device():      # its /dev entry can come a moment later
                part = f"/dev/{kids[0]}"
                break
            still()
            time.sleep(0.25)
        if not part:
            raise Refused("failed", "the new partition did not appear")
        still()
        run("mkfs.exfat", "-L", LABEL, "-c", str(cluster(drive["size"])), part, timeout=900)
        run("sync")
        still()
        run("fsck.exfat", "-n", part, timeout=900)
        uuid = run("blkid", "-p", "-o", "value", "-s", "UUID", part).strip()
        for _ in range(40):                  # until the system itself knows the new volume by that id
            run("udevadm", "trigger", "--action=change", part, ok=False)
            run("udevadm", "settle", "--timeout=5", ok=False)
            if [v["uuid"] for d in read_drives() if d["id"] == ident for v in d["volumes"]] == [uuid]:
                break
            still()
            time.sleep(0.25)
    except Refused:
        if _seq(drive["kname"]) != seq:
            raise Refused("gone") from None
        raise
    if not uuid:
        raise Refused("failed", "the new volume has no id")
    return {"uuid": uuid}


def _mounted() -> str:
    """The device number at MOUNT, as /sys/dev/block names it, "" when nothing is mounted there."""
    rows = [line.split() for line in Path("/proc/self/mountinfo").read_text().splitlines()]
    return next((f[2] for f in reversed(rows) if f[4] == str(MOUNT)), "")


def unmount(ident: str) -> dict:
    for _ in range(20):
        if at := _mounted():
            run("umount", str(MOUNT), timeout=900, ok=False)
            if _mounted() and not Path(f"/sys/dev/block/{at}").exists():      # pulled out: nothing left to write to
                run("umount", "-l", str(MOUNT), ok=False)
        here = [d for d in read_drives() if d["id"] == ident]
        if not _mounted() and all(_free(d["path"]) for d in here):
            return {}
        time.sleep(0.5)
    raise Refused("busy")


def mount(ident: str, uuid: str) -> dict:
    unmount(ident)
    drive = find(ident)
    volumes = [v for v in drive["volumes"] if uuid and v["uuid"] == uuid and v["fstype"] == "exfat"]
    if len(volumes) != 1:
        raise Refused("changed")
    MOUNT.mkdir(mode=0o755, exist_ok=True)
    uid, gid = (int(os.environ.get(k) or 0) for k in ("SUDO_UID", "SUDO_GID"))
    _mount("exfat", f"rw,uid={uid},gid={gid},umask=077", volumes[0]["path"], MOUNT)
    if _seq(drive["kname"]) != drive["plugged"]:
        unmount(ident)
        raise Refused("gone")
    return {"at": str(MOUNT), "plugged": drive["plugged"]}


VERBS = {"look": (look, 2), "erase": (erase, 2), "mount": (mount, 2), "unmount": (unmount, 1)}


def main(argv: list[str]) -> int:
    verb, args = (argv[0] if argv else ""), argv[1:]
    if verb not in VERBS or len(args) != VERBS[verb][1] or os.geteuid() != 0:
        print(json.dumps({"refused": "failed", "detail": "bad call"}))
        return 2
    try:
        LOCK.parent.mkdir(mode=0o755, exist_ok=True)
        with open(LOCK, "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            if verb == "look":           # what it mounts never shows outside, and goes away with this process
                private()
            out = VERBS[verb][0](*args)
    except Refused as e:
        out = {"refused": e.code, "detail": e.detail}
    except (OSError, ValueError, KeyError) as e:
        out = {"refused": "failed", "detail": f"{type(e).__name__}: {e}"[:200]}
    print(json.dumps(out))
    return 1 if "refused" in out else 0


def private() -> None:
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    newns, rec, slave = 0x00020000, 0x4000, 0x80000
    if libc.unshare(newns) or libc.mount(b"none", b"/", None, rec | slave, None):
        raise OSError(ctypes.get_errno(), "no private mounts")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
