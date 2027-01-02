"""`wam disk drive ...`: encrypt an owner's data drive (wizard-os#2018, docs/DRIVE_ENCRYPTION.md).

    wam disk drive                          the data drives of this box, and what can be done with each
    wam disk drive encrypt <drive>          encrypt a drive in place: its files stay, and stay usable meanwhile
    wam disk drive setup <drive> <folder>   erase a drive and set it up encrypted

Both end the same way: LUKS2 (aes-xts, 512-bit key), a key file only root can read on the system disk, a `nofail`
line in /etc/crypttab and /etc/fstab, and a recovery key that is shown once. Nothing is changed before the owner has read what
happens, typed the answer and typed back the start of that key, in a terminal: there is no flag that says yes for him.

Order of an encryption in place, so that a power cut at any point leaves a drive that opens: key file and crypttab first
(harmless while the drive is plain), then the file system is made 32 MB smaller, then cryptsetup writes its header. The
fstab line names the file system's own id, which is the same before and after. The rest runs in drive_worker.py.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import uuid as uuids
from pathlib import Path

from . import drive_worker as worker
from .drive_worker import CRYPTTAB, DIR, MAPPER, Failed, run, write

FSTAB = Path("/etc/fstab")
GENERATORS = ("/usr/lib/systemd/system-generators/systemd-cryptsetup-generator",
              "/lib/systemd/system-generators/systemd-cryptsetup-generator")
SPARE = 32 * 1024 ** 2                       # what cryptsetup needs at the end of the drive (--reduce-device-size)
LUKS = ("--type", "luks2", "--cipher", "aes-xts-plain64", "--key-size", "512", "--batch-mode")
OWN = ("/", "/boot", "/boot/efi", "/efi", "/usr", "/var", "/etc", "/home", "/opt", "/root", "/srv", "/tmp", "[SWAP]")
# A start goes on without the drive, but Docker waits for it a minute: a container started first would get the empty folder.
MOUNT = ("nofail", "x-systemd.device-timeout=60s", "x-systemd.before=docker.service")
EXT = ("ext4", "ext3", "ext2")
COLUMNS = "NAME,KNAME,PATH,TYPE,SIZE,RO,VENDOR,MODEL,FSTYPE,UUID,LABEL,MOUNTPOINTS"


class Refused(SystemExit):
    def __init__(self, msg: str):
        super().__init__(f"wam disk drive: {msg}")


def say(text: str = "") -> None:
    try:
        print(text, flush=True)
    except OSError:                          # the window was closed: the work goes on
        pass


# --- which drives ---------------------------------------------------------------------------------------------------

def _flat(node: dict) -> list[dict]:
    return [node] + [n for c in node.get("children") or [] for n in _flat(c)]


def _mounts(node: dict) -> list[str]:
    return [m for m in node.get("mountpoints") or [] if m]


def _lines(path: Path) -> list[str]:
    try:
        return path.read_text().splitlines()
    except FileNotFoundError:
        return []


def _unescape(field: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), field)


def _fields(line: str) -> list[str]:
    return [] if line.lstrip().startswith("#") else line.split()


def drives() -> list[dict]:
    """Every whole disk but the one WizardOS runs from, as lsblk's tree."""
    tops = json.loads(run("lsblk", "-J", "-b", "-o", COLUMNS)).get("blockdevices") or []
    return [d for d in tops if d["type"] == "disk" and int(d.get("size") or 0) and
            not str(d["kname"]).startswith(("zram", "fd", "nbd")) and
            not any(m in OWN for n in _flat(d) for m in _mounts(n))]


def _name(disk: dict) -> str:
    from .disk import _disk_name
    return f"{_disk_name(disk)}, {int(disk['size']) / 1e9:.0f} GB, {disk['path']}"


def _spots(volume: dict) -> list[str]:
    """Where this volume is mounted, or would be by /etc/fstab."""
    return _mounts(volume) or [_unescape(f[1]) for f in map(_fields, _lines(FSTAB)) if len(f) > 2 and _names(f[0], volume)]


def _place(volume: dict) -> list[str]:
    """The folders of this volume, the one /etc/fstab gives it first. Each has to come back with a plain `mount <folder>`."""
    lines = [f for f in map(_fields, _lines(FSTAB)) if len(f) > 2]
    known, own = [_unescape(f[1]) for f in lines], [_unescape(f[1]) for f in lines if _names(f[0], volume)]
    now = _mounts(volume)
    if now and own and own[0] not in now:
        raise Refused(f"this drive is at {now[0]}, but /etc/fstab puts it at {own[0]}. Unmount it, or correct /etc/fstab, first")
    spots = [s for s in own if s in now or not now][:1] or now[:1]
    for s in now:
        if s not in spots and s not in known:
            raise Refused(f"this drive is also mounted at {s}, which /etc/fstab doesn't know. Unmount that first")
    return spots + [s for s in now if s not in spots]


def _folder(spot: str) -> str:
    """A folder for a drive that has none yet: under /mnt, unused."""
    spot = os.path.normpath(spot)
    if not re.fullmatch(r"/(mnt|media|srv)/[A-Za-z0-9._/-]+", spot) or ".." in spot:
        raise Refused("choose a folder under /mnt for the drive, for example /mnt/photos")
    if os.path.ismount(spot) or (Path(spot).exists() and any(Path(spot).iterdir())) or \
            any(_unescape(f[1]) == spot for f in map(_fields, _lines(FSTAB)) if len(f) > 2):
        raise Refused(f"{spot} is in use. Choose another folder")
    return spot


def _names(spec: str, volume: dict) -> bool:
    kind, _, value = spec.partition("=")
    if kind in ("UUID", "LABEL"):
        return bool(value) and value.strip('"') == (volume.get(kind.lower()) or "")
    if kind in ("PARTUUID", "PARTLABEL"):
        spec = f"/dev/disk/by-{kind.lower()}/{value}"
    return spec.startswith("/dev/") and os.path.realpath(spec) == os.path.realpath(volume["path"])


def find(asked: str, whole: bool) -> tuple[dict, dict]:
    """(disk, volume) for a device path or the folder it is mounted at. `whole`: the disk itself."""
    path = os.path.realpath(asked)
    for disk in drives():
        for n in _flat(disk):
            if path == os.path.realpath(n["path"]) or (not whole and path in _spots(n)):
                if disk.get("ro"):
                    raise Refused("this drive is write-protected")
                if whole and n is not disk:
                    raise Refused(f"this sets up a whole drive: name {disk['path']}, not a part of it")
                return disk, n
    raise Refused(f"{asked} is not a data drive of this box. The disk WizardOS runs from is never changed. "
                  "`wam disk drive` lists the drives")


def volumes(disk: dict) -> list[dict]:
    return [n for n in _flat(disk) if n.get("fstype")]


def show() -> int:
    found = drives()
    if not found:
        say("No data drives: this box only has the disk WizardOS runs from.")
    for disk in found:
        say(_name(disk))
        for v in volumes(disk):
            if v["fstype"] == "crypto_LUKS":
                line = "encrypted"
            elif v["type"] == "crypt" or v["fstype"] == "swap":
                continue
            elif v["fstype"] in EXT:
                line = f"not encrypted. Encrypt it and keep its files: wam disk drive encrypt {v['path']}"
            else:
                line = "not encrypted, and can't be encrypted with its files on it"
            say(f"  {v['path']} ({v['fstype']}{', at ' + ', '.join(_spots(v)) if _spots(v) else ''}): {line}")
        if not any(_mounts(n) for n in _flat(disk)):
            say(f"  Erase it and set it up encrypted: wam disk drive setup {disk['path']} /mnt/<name>")
    return 0


# --- the owner's yes ------------------------------------------------------------------------------------------------

def ask(question: str, answer: str) -> None:
    say(question)
    if input("> ").strip().lower() != answer:
        raise Refused("stopped. Nothing was changed")


def new_recovery_key() -> str:
    """256 bits in the letters systemd uses for recovery keys: the same on every keyboard layout."""
    text = "".join("cbdefghijklnrtuv"[b >> 4] + "cbdefghijklnrtuv"[b & 15] for b in secrets.token_bytes(32))
    return "-".join(text[i:i + 8] for i in range(0, 64, 8))


def show_recovery_key(key: str) -> None:
    say("\n  The recovery key of this drive. You need it only to open the drive on another computer, or if this box breaks:\n")
    say(f"      {key}\n")
    say("  Save it in your password manager. Nobody else has a copy, not even your Wizard, and it is shown only now.")
    say("  When you have saved it, type its first 8 letters and press Enter:")
    while (typed := input("> ").strip().lower()) != key[:8]:
        if typed:
            say("  That is not the start of the key above. Check what you saved and type its first 8 letters:")
    say("\033[2J\033[3J\033[HSaved. Don't unplug the drive or turn the box off now.")


def terminal() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def as_root(what: str, argv: list[str]) -> int:
    """`wam disk <what>` again, under sudo. `sudo wam` itself finds nothing: wam is in the owner's ~/.local/bin."""
    return subprocess.run(["sudo", "env", f"PYTHONPATH={Path(__file__).resolve().parent.parent}", sys.executable, "-m",
                           "wam", "disk", what, *argv]).returncode


def need_terminal() -> None:
    if not terminal():
        raise Refused("run this yourself in a terminal: it asks you before it changes a drive and shows the recovery key once")


def need_tools() -> None:
    def missing() -> list[str]:
        return [package for package, there in (
            ("cryptsetup-bin", shutil.which("cryptsetup", path=worker.ENV["PATH"])),
            ("systemd-cryptsetup", any(Path(g).exists() for g in GENERATORS)),      # its own package since Debian 13
            ("e2fsprogs", shutil.which("resize2fs", path=worker.ENV["PATH"]))) if not there]
    if (want := missing()) and shutil.which("apt-get"):
        say("Getting the programs this needs...")
        run("apt-get", "-o", "DPkg::Lock::Timeout=300", "update", "-qq", ok=False)
        run("apt-get", "-o", "DPkg::Lock::Timeout=300", "install", "-y", "-qq", "--no-install-recommends", *want, ok=False)
    if want := missing():
        raise Refused(f"this box is missing {', '.join(want)}, and it could not be installed")


def system_note() -> str:
    from . import disk
    if all(d["encrypted"] is True for d in disk.disks() if d["system"]):
        return ""
    return ("\n  This box's own system disk is not encrypted. The drive's key is kept there, so this protects the drive when it is\n"
            "  taken by itself, not when it is taken together with the box.")


# --- what /etc says -------------------------------------------------------------------------------------------------

def add_crypttab(name: str, uuid: str) -> None:
    worker.save(CRYPTTAB, [*_lines(CRYPTTAB), f"{name} UUID={uuid} {DIR / (name + '.key')} luks,nofail"])


def set_fstab(volume: dict, spot: str) -> None:
    """The line for this volume, by the file system's own id and with MOUNT. Other lines stay as they are."""
    out, found = [], False
    for line in _lines(FSTAB):
        f = _fields(line)
        if len(f) > 2 and _names(f[0], volume):
            found = True
            options = (f[3] if len(f) > 3 else "defaults").split(",")
            options += [o for o in MOUNT if not any(have.split("=")[0] == o.split("=")[0] for have in options)]
            line = " ".join([f"UUID={volume['uuid']}", f[1], f[2], ",".join(options), *f[4:]])
        out.append(line)
    if not found:
        at = "".join(f"\\{ord(c):03o}" if c in " \t\\" else c for c in spot)
        out.append(f"UUID={volume['uuid']} {at} {volume['fstype']} defaults,{','.join(MOUNT)} 0 2")
    worker.save(FSTAB, out)


# --- who uses the drive ---------------------------------------------------------------------------------------------

def containers(spots: list[str]) -> list[str]:
    """The running containers that have a folder of this drive."""
    if not shutil.which("docker"):
        return []
    ids = run("docker", "ps", "-q", "--no-trunc", ok=False).split()
    found = json.loads(run("docker", "inspect", *ids, ok=False) or "[]") if ids else []
    def on_drive(source: str) -> bool:
        source = os.path.realpath(source) if source else ""
        return bool(source) and any(source == s or source.startswith(s + "/") or s.startswith(source.rstrip("/") + "/")
                                    for s in spots)
    return [c["Name"].lstrip("/") for c in found if any(on_drive(m.get("Source") or "") for m in c.get("Mounts") or [])]


def users(volume: dict) -> str:
    """Names of programs with a file on the volume open; without any, of those with a mount of it of their own."""
    device = Path(f"/sys/class/block/{volume['kname']}/dev").read_text().strip()
    files, mounts, ours = set(), set(), os.readlink("/proc/self/ns/mnt")
    for p in Path("/proc").glob("[0-9]*"):
        try:
            name = (p / "comm").read_text().strip()
            if any(_on(link, device) for link in (p / "cwd", p / "root", *(p / "fd").iterdir())):
                files.add(name)
            elif os.readlink(p / "ns/mnt") != ours and \
                    any(line.split()[2] == device for line in (p / "mountinfo").read_text().splitlines()):
                mounts.add(name)
        except (OSError, IndexError):
            continue
    return ", ".join(sorted(files or mounts)[:5])


def _on(link: Path, device: str) -> bool:
    try:
        st = link.stat()
    except OSError:
        return False
    return f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}" == device


def free(path: str) -> bool:
    """The kernel refuses this open while anything on the box still holds the drive."""
    try:
        os.close(os.open(path, os.O_RDONLY | os.O_EXCL))
    except OSError:
        return False
    return True


# --- encrypt in place -----------------------------------------------------------------------------------------------

def _filesystem(path: str) -> tuple[int, int, int]:
    """(bytes it covers, bytes free, block size) from the file system itself."""
    head = dict(re.findall(r"^(Block count|Free blocks|Block size): +(\d+)$", run("dumpe2fs", "-h", path), re.M))
    size = int(head["Block size"])
    return int(head["Block count"]) * size, int(head["Free blocks"]) * size, size


def shrink(volume: dict) -> None:
    run("e2fsck", "-f", "-p", volume["path"], good=(0, 1))
    covers, _, block = _filesystem(volume["path"])
    target = (int(volume["size"]) - SPARE) // max(block, 4096) * max(block, 4096)
    if covers > target:
        run("resize2fs", volume["path"], f"{target // 1024}K")


def encrypt(asked: str, spot: str = "") -> int:
    disk, volume = find(asked, whole=False)
    if volume["fstype"] == "crypto_LUKS" or volume["type"] == "crypt":
        raise Refused("this drive is already encrypted")
    if volume["fstype"] not in EXT:
        raise Refused(f"only ext4 drives can be encrypted with their files on them, and this one is {volume['fstype'] or 'empty'}. "
                      f"Copy its files somewhere else and use `wam disk drive setup {disk['path']} /mnt/<name>`")
    spots = _place(volume) or ([_folder(spot)] if spot else [])
    if not spots:
        raise Refused(f"say where this drive belongs: wam disk drive encrypt {volume['path']} /mnt/<name>")
    need_tools()
    if _filesystem(volume["path"])[1] < 4 * SPARE:
        raise Refused("this drive is too full: make at least 200 MB free on it first")
    apps = containers(spots)
    say(f"Encrypt {_name(disk)}\n  ({volume['path']}, at {spots[0]})\n")
    say("  Your files stay on it. First the drive is away for some minutes, then it is back and is encrypted while you use it.\n"
        "  That takes long: about a day for 1 TB on a USB drive. It goes on by itself after a restart.")
    if apps:
        say(f"  These stop until the drive is back: {', '.join(apps)}.")
    say("  Have a backup of what is on it: a drive that breaks or is unplugged halfway can lose files." + system_note())
    ask("\nType encrypt and press Enter to go on, or anything else to stop:", "encrypt")
    recovery, uuid = new_recovery_key(), str(uuids.uuid4())
    name = f"wizard_{uuid[:8]}"
    show_recovery_key(recovery)
    again = find(volume["path"], whole=False)[1]
    if (again["uuid"], again["kname"], _mounts(again)) != (volume["uuid"], volume["kname"], _mounts(volume)):
        raise Refused("the drive changed while you were typing. Nothing was changed on it: start again")
    for s in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):       # from here it finishes, also without this window
        signal.signal(s, signal.SIG_IGN)
    key, started, fstab = DIR / f"{name}.key", False, _lines(FSTAB)
    try:
        DIR.mkdir(mode=0o755, parents=True, exist_ok=True)
        write(key, recovery.encode(), 0o600)       # drive_worker.own_key replaces it once the drive takes a second key
        set_fstab(volume, spots[0])
        add_crypttab(name, uuid)
        worker.note(name, {"uuid": uuid, "fs": volume["uuid"], "mount": spots[0], "apps": apps, "percent": 0})
        _service(name)                             # from now on a restart of the box tidies up or goes on by itself
        if apps:
            say("Stopping what uses the drive...")
            run("docker", "stop", "-t", "60", *apps)
        for s in reversed(_mounts(volume)):
            run("umount", s, ok=False)
        if not free(volume["path"]):
            raise Failed(f"something still uses the drive: {users(volume) or 'a program'}. Stop it and try again")
        say("Checking the drive and making room for the encryption...")
        shrink(volume)
        say("Starting the encryption...")
        run("cryptsetup", "reencrypt", "--encrypt", "--init-only", *LUKS, "--uuid", uuid, "--reduce-device-size", "32M",
            "--key-file", str(key), volume["path"], name, cwd=DIR)
        started = True
    except (Failed, OSError, KeyError, ValueError) as e:
        why = str(e)
        now = run("blkid", "-p", "-o", "value", "-s", "TYPE", volume["path"], ok=False).strip()
        started = now == "crypto_LUKS"
        if now in EXT:                             # still the plain drive it was
            worker.forget(name, uuid)
        elif not started:                          # it doesn't answer: keep the key, the service finds out which it is
            raise Refused(f"{why}. The drive doesn't answer. Plug it in again and restart this box; keep the recovery key."
                          + _down(apps)) from None
    else:
        why = ""
    run("systemctl", "daemon-reload", ok=False)
    back = _mount_all(volume, spots, name if started else "")
    job = {"uuid": uuid, "fs": volume["uuid"], "mount": spots[0], "apps": apps, "percent": 0}
    up = back and worker.start_apps(job)           # never on the empty folder; what stays in job["apps"] is still down
    if not started:
        worker.save(FSTAB, fstab)
        run("systemctl", "daemon-reload", ok=False)
        raise Refused(f"{why}. The drive is not encrypted and your files are as they were; you don't need that recovery key"
                      + (", but it could not be mounted again: restart this box." + _down(apps) if not back
                         else "" if up else "." + _down(apps)))
    if back:
        worker.note(name, job)                     # apps Docker didn't answer for: the service starts them
    run("systemctl", "start", worker.unit(name).name)
    if not back:
        raise Refused(f"the drive is being encrypted but is not back at {spots[0]} yet: restart this box. {why}" + _down(apps))
    say(f"\nThe drive is back at {spots[0]} and is being encrypted now. Home > Resources > Health shows how far it is.\n"
        "Leave it plugged in. You can close this window.")
    if not up:
        say(f"Docker doesn't answer. These start by themselves once it does: {', '.join(job['apps'])}.")
    return 0


def _down(apps: list[str]) -> str:
    return f" Stopped until the drive is back: {', '.join(apps)}" if apps else ""


def _mount_all(volume: dict, spots: list[str], name: str) -> bool:
    if name and not (MAPPER / name).exists():
        run("systemctl", "start", f"systemd-cryptsetup@{name}.service", ok=False)
    for s in spots:
        Path(s).mkdir(parents=True, exist_ok=True)
        if not os.path.ismount(s):
            run("mount", s, ok=False)
    return all(os.path.ismount(s) for s in spots)


def _service(name: str) -> None:
    worker.LIB.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    write(worker.LIB, Path(worker.__file__).read_bytes(), 0o644)
    write(worker.unit(name), f"""[Unit]
Description=Encrypt the data drive {name} (wam disk drive)
After=systemd-cryptsetup@{name}.service local-fs.target

[Service]
ExecStart=/usr/bin/python3 -I {worker.LIB} {name}
Restart=on-failure
RestartSec=60
Nice=10
IOSchedulingClass=idle

[Install]
WantedBy=multi-user.target
""".encode(), 0o644)
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", worker.unit(name).name)


# --- set up an empty one --------------------------------------------------------------------------------------------

def setup(asked: str, spot: str) -> int:
    disk, _ = find(asked, whole=True)
    spot = _folder(spot)
    if any(_mounts(n) for n in _flat(disk)) or not free(disk["path"]):
        raise Refused("this drive is in use. Unmount it first")
    need_tools()
    have = ", ".join(f"{v['label'] or v['path']} ({v['fstype']})" for v in volumes(disk)) or "nothing this box can read"
    say(f"Set up {_name(disk)} encrypted, at {spot}\n\n  This ERASES the whole drive. On it now: {have}." + system_note())
    ask("\nType erase and press Enter to go on, or anything else to stop:", "erase")
    recovery, uuid = new_recovery_key(), str(uuids.uuid4())
    name = f"wizard_{uuid[:8]}"
    show_recovery_key(recovery)
    again = find(disk["path"], whole=True)[0]
    if [(v["path"], v["uuid"]) for v in volumes(again)] != [(v["path"], v["uuid"]) for v in volumes(disk)] or \
            (again["size"], _name(again)) != (disk["size"], _name(disk)) or not free(disk["path"]):
        raise Refused("the drive changed or is in use now. Nothing was erased")
    for s in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
        signal.signal(s, signal.SIG_IGN)
    device, mapped, key = disk["path"], f"{MAPPER}/{name}", DIR / f"{name}.key"
    fstab = _lines(FSTAB)
    try:
        DIR.mkdir(mode=0o755, parents=True, exist_ok=True)
        write(key, recovery.encode(), 0o600)
        say("Erasing the drive and setting it up...")
        for v in reversed(_flat(disk)):
            run("wipefs", "-a", "-q", v["path"])
        run("cryptsetup", "luksFormat", *LUKS, "--uuid", uuid, "--key-file", str(key), device)
        worker.own_key(name, device)
        run("cryptsetup", "open", "--key-file", str(key), device, name)
        run("mkfs.ext4", "-q", "-m", "0", mapped)
        made = {"path": mapped, "fstype": "ext4", "uuid": run("blkid", "-p", "-o", "value", "-s", "UUID", mapped).strip()}
        add_crypttab(name, uuid)
        set_fstab(made, spot)
        run("systemctl", "daemon-reload", ok=False)
        run("udevadm", "settle", "--timeout=10", ok=False)
        if not _mount_all(made, [spot], name):
            raise Failed(f"it could not be mounted at {spot}")
        os.chown(spot, int(os.environ.get("SUDO_UID") or 0), int(os.environ.get("SUDO_GID") or 0))
    except (Failed, OSError) as e:
        run("umount", spot, ok=False)
        run("cryptsetup", "close", name, ok=False)
        worker.save(FSTAB, fstab)
        worker.forget(name)
        raise Refused(f"{e}. The drive was erased but is not ready: run this again") from None
    say(f"\nDone: the drive is encrypted, is at {spot}, and opens by itself when this box starts.")
    return 0


def main(argv: list[str]) -> int:
    if argv:
        need_terminal()
    if os.geteuid() != 0:
        return as_root("drive", argv)
    if not argv:
        return show()
    try:
        if argv[0] == "encrypt" and len(argv) in (2, 3):
            return encrypt(*argv[1:])
        if argv[0] == "setup" and len(argv) == 3:
            return setup(*argv[1:])
    except (EOFError, KeyboardInterrupt):
        raise Refused("stopped. Nothing was changed") from None
    except Failed as e:
        raise Refused(str(e)) from None
    raise Refused("use `encrypt <drive>` or `setup <drive> /mnt/<name>`; without either it lists the drives")
