"""Set up an external USB drive and put a checked copy of the photo library on it, without a terminal (wizard-os#1949).

Off by default: the owner's switch `wizard/external-drive`. With it off nothing is read, written or offered.

Who can do what:
  - an agent reads `external-drive.json` through the Agent Service (what this box can do, the drives, the progress) and
    puts a card in the chat. It has no call that starts anything, and nothing here reads anything an agent writes;
  - the owner opens that card. Everything below `STORE_PATH` is the App Manager's owner door (store_install.check_request:
    the owner's own device, never a program on this box);
  - `review` looks at one drive and makes a single-use ticket for that drive, as it is now, and one action;
  - `approve` takes that ticket and the owner PIN, typed every time. Choosing the PIN, the first time or after
    forgetting it, needs the drive itself unplugged and plugged back in: proof that someone stands at the box;
  - external_drive_root.py does the few steps that need root. It takes a drive id, never a path or a command, and
    refuses system, busy, swapped and ambiguous drives by itself.

What a drive is for is never guessed. One that anything has mounted or open is refused, and photos go only onto a volume
this Wizard made itself and wrote down (its `COPIES` file). Any other drive is set up by erasing it.

The copy: phone -> Photos on this Wizard (Photos > Phone backup) -> `Wizard Photos/<year>/<month>/` on the drive. Every file
is hashed while it is read and written down before it gets its name, and after the last one the drive is let go, opened
again and every new file read back. Every job ends in `_end`, which closes the drive and says whether it can be unplugged.
Nothing here ever deletes a photo from the library or a phone. Pulled out or switched off in the middle: a copy goes on by
itself when the same drive is back; an erase never does, it needs a new yes.
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

from . import external_drive_root as root_half

SWITCH = "wizard/external-drive"
STORE_PATH = "_external-drive"          # under /wizard-os-home/store-install/ (StoreHandler)
PUBLIC = "external-drive.json"          # for agents, in the Agent Service's own home
STATE = "external-drive-job.json"       # in the Wizard home: the one job, also across a restart
COPIES = "external-drive-copies"        # in the Wizard home: per volume this Wizard made, what was copied there
PIN_FILE = "owner-proof/owner-pin.json"
SCHEMA = "wizard.external-drive/1"
FOLDER, PART = root_half.FOLDER, root_half.PART
LIBRARY = "media/Photos/Library"
ORIGINALS = ("upload", "library")       # Immich's originals; thumbnails and the like can be made again
ACTIONS = ("erase", "copy")
TICKET_S = 15 * 60
PIN_TRIES, PIN_WAIT_S = 5, 15 * 60
WATCH_S, WATCH_OFF_S, SHARE_S = 10.0, 60.0, 300.0
CHUNK = 4 * 1024 ** 2
HALF = re.compile(r" [0-9a-f]{10}(\..*)?" + re.escape(PART) + "$")      # _name + PART
FREE = "You can unplug the drive now."
HELD = "Don't unplug the drive yet: something on your Wizard still uses it."
WORKING = ("erasing", "copying", "checking")
STOPPED = "Stopped. What was copied stays on the drive."

WORDS = {
    "system": "WizardOS runs from this drive, so it can't be used.",
    "busy": "Something on this Wizard has this drive open, so it can't be used. "
            "If that is a desktop, close the drive there first.",
    "read_only": "This drive is write-protected.",
    "too_small": "This drive is too small.",
    "no_serial": "This drive has no serial number, so it can't be told apart for certain from another one. Use another drive.",
    "ambiguous": "This drive can't be told apart for certain from another one. Unplug the other drives and try again.",
    "gone": "The drive is no longer plugged in.",
    "changed": "This is not the same drive as before, or what is on it changed. Look at it again.",
    "no_tool": "This Wizard couldn't get the program that formats drives. Check its internet connection and try again.",
    "failed": "The drive didn't take it. Try another cable or port, or another drive.",
    "library": "Your photo library could not be read, so photos can't be copied now.",
}
CANT = {
    "system": "This Wizard doesn't run on Linux, so it can't set up drives.",
    "root": "This Wizard's account may not manage drives without a password, so drives can't be set up from here.",
    "tools": "This Wizard is missing the system programs that set up drives.",
    "kernel": "This Wizard's system is too old to tell for certain which drive is plugged in, so it can't set up drives.",
    "exfat": "This Wizard's system can't use the format that Macs and Windows share (exFAT).",
}


class Refused(Exception):
    def __init__(self, status: int, code: str, message: str = "") -> None:
        super().__init__(message or WORDS.get(code, code))
        self.status, self.code = status, code


class Stop(Exception):
    """The job ends or waits: `phase` and, when it failed, why."""

    def __init__(self, phase: str, why: str = "") -> None:
        super().__init__(why)
        self.phase, self.why = phase, why


_lock = threading.RLock()                 # tickets, the PIN file and the job record
_tickets: dict[str, dict] = {}
_worker: threading.Thread | None = None
_stop = threading.Event()                # the owner tapped Stop
_share_lock = threading.Lock()
_shared: dict[Path, tuple[str, float]] = {}
_kept: dict[tuple, tuple[float, object]] = {}


def _for(seconds: float, key: tuple, make):
    """The same answer again for a while: the card asks every few seconds."""
    at, value = _kept.get(key, (0.0, None))
    if not at or time.monotonic() - at >= seconds:
        value = make()
        _kept[key] = (time.monotonic(), value)
    return value


# --- the root half ------------------------------------------------------------------------------------------------------

def root(verb: str, *args: str, timeout: int = 3600) -> dict:
    argv = [sys.executable or "/usr/bin/python3", "-I", str(Path(root_half.__file__).resolve()), verb, *args]
    if os.geteuid():
        argv = ["sudo", "-n", *argv]
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        out = json.loads(p.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        out = {"refused": "failed", "detail": "no answer"}
    if "refused" in out:
        code = out["refused"] if out["refused"] in WORDS else "failed"
        print(f"external drive: {verb} refused: {code} {out.get('detail') or ''}".strip(), flush=True)
        raise Refused(409, code)
    return out


def drives() -> list[dict]:
    try:
        return root_half.read_drives()
    except (root_half.Refused, ValueError, KeyError):
        return []


def cant() -> str:
    """Why this box can't set up a drive, "" when it can. Asked before anything is offered."""
    if not sys.platform.startswith("linux"):
        return "system"
    path = root_half.PATH
    if not all(shutil.which(t, path=path) for t in ("lsblk", "sfdisk", "wipefs", "blkid", "udevadm", "mount", "umount")) \
            or not any(shutil.which(t, path=path) for t in ("mkfs.exfat", "apt-get")):
        return "tools"

    def works(*argv: str) -> bool:
        try:
            return subprocess.run(argv, capture_output=True, timeout=20, stdin=subprocess.DEVNULL,
                                  env={**os.environ, "PATH": path}).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False
    if not any(Path("/sys/block").glob("*/diskseq")):
        return "kernel"
    if "\texfat\n" not in Path("/proc/filesystems").read_text() and not works("modprobe", "-n", "-q", "exfat"):
        return "exfat"
    return "" if os.geteuid() == 0 or works("sudo", "-n", "true") else "root"


# --- the photo library --------------------------------------------------------------------------------------------------

def _library(c) -> Path:
    return Path(c.runtipi_root) / LIBRARY


def originals(c) -> dict[str, os.stat_result]:
    """Every original in the library by its path in there. A folder that can't be read is an error, never "no photos"."""
    base, out = _library(c), {}
    if _photos_app(c) and not any((base / top).is_dir() for top in ORIGINALS):
        raise FileNotFoundError(f"no library at {base}")

    def fail(e: OSError):
        raise e
    for top in ORIGINALS:
        if not (base / top).is_dir():
            continue
        for folder, _, names in os.walk(base / top, onerror=fail):
            for name in names:
                path = Path(folder) / name
                with contextlib.suppress(FileNotFoundError):       # moved to the trash meanwhile
                    st = path.lstat()
                    if not name.startswith(".") and os.path.isfile(path) and not path.is_symlink():
                        out[str(path.relative_to(base))] = st
    return out


def _photos_app(c) -> dict | None:
    try:
        apps = json.loads((Path(c.home) / "apps.json").read_text()).get("apps") or []
    except (OSError, ValueError, AttributeError):
        return None
    return next((a for a in apps if isinstance(a, dict) and a.get("id") == "photos"), None)


def photos(c) -> dict:
    try:
        rows = originals(c)
    except OSError:
        return {"installed": bool(_photos_app(c)), "readable": False, "files": 0, "bytes": 0}
    return {"installed": bool(_photos_app(c)), "readable": True, "files": len(rows),
            "bytes": sum(s.st_size for s in rows.values())}


def library_opens(c, opener=urllib.request.urlopen) -> bool:
    """Photos itself still answers after the copy (every original was just read in full)."""
    url = str((_photos_app(c) or {}).get("health") or "")
    try:
        with opener(url, timeout=15) as r:
            return r.status == 200 and json.loads(r.read(4096)).get("immich") is True
    except (OSError, ValueError, AttributeError):
        return False


# --- records ------------------------------------------------------------------------------------------------------------

def _load(path: Path) -> dict:
    try:
        doc = json.loads(path.read_text())
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(path: Path, doc: dict) -> None:
    from . import disk_space
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    disk_space._write(path, doc)


def job(c) -> dict:
    return _load(Path(c.home) / STATE)


def _note(c, record: dict, **more) -> None:
    record.update(more, updated=int(time.time()))
    with _lock:
        _save(Path(c.home) / STATE, record)


def public_job(record: dict) -> dict | None:
    if not record:
        return None
    return {k: record.get(k) for k in ("id", "action", "photos", "drive", "phase", "files", "files_done", "bytes",
                                       "bytes_done", "copied", "checked", "skipped", "not_copied", "library_opens", "message",
                                       "held", "started", "updated", "finished")}


# --- the owner PIN ------------------------------------------------------------------------------------------------------

def _hash(pin: str, salt: str) -> str:
    return hashlib.scrypt(pin.encode(), salt=bytes.fromhex(salt), n=2 ** 14, r=8, p=1, dklen=32).hex()


def _good_pin(pin) -> bool:
    return isinstance(pin, str) and pin.isascii() and pin.isdigit() and 6 <= len(pin) <= 12 and len(set(pin)) > 2 \
        and pin not in "01234567890123" and pin not in "98765432109876"


def pin_state(home: Path, now: float) -> str:
    rec = _load(Path(home) / PIN_FILE)
    return "create" if not rec.get("hash") else "locked" if now < rec.get("locked_until", 0) else "enter"


def _check_pin(home: Path, pin, now: float) -> None:
    path = Path(home) / PIN_FILE
    rec = _load(path)
    if now < rec.get("locked_until", 0):
        raise Refused(429, "pin_locked", "Too many wrong PINs. Wait 15 minutes, or choose a new PIN.")
    # Counted before it is compared, so a restart or two requests at once never give a free try.
    rec["fails"] = rec.get("fails", 0) + 1
    if rec["fails"] >= PIN_TRIES:
        rec.update(fails=0, locked_until=now + PIN_WAIT_S)
    _save(path, rec)
    text = isinstance(pin, str) and pin.isascii() and len(pin) <= 64
    if not text or not hmac.compare_digest(_hash(pin, rec["salt"]), rec["hash"]):
        raise Refused(403, "pin_wrong", "That PIN is not right.")
    _save(path, {**rec, "fails": 0, "locked_until": 0})


def _set_pin(home: Path, pin) -> None:
    if not _good_pin(pin):
        raise Refused(400, "pin_weak", "Choose 6 to 12 digits that are not a simple row, like 123456 or 111111.")
    salt = secrets.token_hex(16)
    _save(Path(home) / PIN_FILE, {"salt": salt, "hash": _hash(pin, salt), "set_at": int(time.time())})


# --- what the owner and the agent see --------------------------------------------------------------------------------------

def _kind(volume: dict) -> str:
    names = {"exfat": "exFAT", "vfat": "FAT", "ntfs": "Windows (NTFS)", "apfs": "Mac (APFS)", "hfsplus": "Mac (HFS+)",
             "crypto_LUKS": "encrypted (Linux)", "BitLocker": "encrypted (Windows)", "": "unknown"}
    return names.get(volume["fstype"], volume["fstype"])


def _copies(c, ident: str, uuid: str) -> Path:
    name = hashlib.sha256(f"{ident} {uuid}".encode()).hexdigest()[:24]
    return Path(c.home) / COPIES / f"{name}.jsonl"


def _own_volume(c, drive: dict) -> dict | None:
    """The volume this Wizard made on this drive: the only place photos are ever added to."""
    return next((v for v in drive["volumes"] if v["uuid"] and _copies(c, drive["id"], v["uuid"]).exists()), None)


def public_drive(c, d: dict) -> dict:
    return {"id": d["id"], "name": d["name"], "serial_end": d["serial"][-4:], "size": d["size"],
            "formats": [_kind(v) for v in d["volumes"]], "can_erase": not d["refused"],
            "can_copy": bool(_own_volume(c, d)) and not d["refused"],
            "opens_on_mac": bool(d["volumes"]) and all(v["fstype"] in root_half.MAC_READS for v in d["volumes"]
                                                        if v["label"] != "EFI"),
            **({"refused": d["refused"], "why": WORDS[d["refused"]]} if d["refused"] else {})}


def view(c) -> dict:
    why = _for(60, ("cant",), cant)
    here = [] if why else drives()
    # Counting a large library is work for its disk: often only while a drive is there to copy it to.
    return {"schema": SCHEMA, "able": not why, **({"why": CANT[why]} if why else {}),
            "drives": [public_drive(c, d) for d in here],
            "photos": _for(120 if here else 1800, ("photos", str(c.home)), lambda: photos(c)),
            "job": public_job(job(c))}


# --- the owner door -----------------------------------------------------------------------------------------------------

def review(c, ident, action, with_photos, now: float) -> dict:
    """Look at one drive for the owner and make the ticket his yes will use up."""
    if action not in ACTIONS or not isinstance(ident, str):
        raise Refused(400, "bad_request", "That can't be done with a drive.")
    if why := cant():
        raise Refused(409, "cant", CANT[why])
    if job(c).get("phase") in (*WORKING, "waiting"):
        raise Refused(409, "working", "Your Wizard is still working on a drive. Wait for that to finish, or stop it first.")
    same = [d for d in drives() if d["id"] == ident]
    if not same:
        raise Refused(404, "gone")
    drive = same[0]
    if drive["refused"]:
        raise Refused(409, drive["refused"])
    volume = _own_volume(c, drive)
    if action == "copy" and not volume:
        raise Refused(409, "cant_copy", "Photos are only added to a drive your Wizard set up. "
                                        "This one would have to be erased first.")
    inside = root("look", ident, drive["seal"], timeout=300)["volumes"]
    copying, fits, lib = action == "copy" or bool(with_photos), True, None
    if copying:
        try:
            rows = originals(c)
        except OSError:
            raise Refused(409, "library") from None
        lib = {"files": len(rows), "bytes": sum(s.st_size for s in rows.values())}
        if action == "erase":
            fits = _fits_empty(rows, drive["size"])
        else:
            at = drive["volumes"].index(volume)
            if inside[at]["free"] is None:
                raise Refused(409, "failed")
            have = Ledger(_copies(c, ident, volume["uuid"])).rows
            months = {v["to"].rpartition("/")[0] for v in have.values()}
            need = _room(_missing(rows, have), root_half.cluster(drive["size"]), months)
            fits = need <= inside[at]["free"] + inside[at]["left"]
    ticket = secrets.token_urlsafe(24)
    with _lock:
        for old in [t for t, v in _tickets.items() if v["until"] <= now or v["drive"]["id"] == ident]:
            del _tickets[old]
        _tickets[ticket] = {"drive": drive, "action": action, "photos": copying, "until": now + TICKET_S,
                            "uuid": volume["uuid"] if action == "copy" else "", "replugged": False, "fits": fits}
    return {"ticket": ticket, "expires": int(now + TICKET_S), "action": action, "photos": lib,
            "fits": fits,
            "drive": public_drive(c, drive), "serial": drive["serial"], "pin": pin_state(c.home, now),
            "inside": [{"format": _kind(v), "label": v["label"], "size": v["size"], "used": v["used"], "names": v["names"],
                        "more": v["more"]} for v in inside]}


def _ticket(ticket, now: float) -> dict:
    got = _tickets.get(ticket) if isinstance(ticket, str) else None
    if not got or got["until"] <= now:
        raise Refused(410, "expired", "This confirmation is no longer valid. Open it again from the chat.")
    return got


def replugged(ticket, now: float) -> dict:
    """Has the drive of this ticket been unplugged and plugged in again? The ticket then follows it, if nothing on it changed."""
    with _lock:
        got = _ticket(ticket, now)
        here = [d for d in drives() if d["id"] == got["drive"]["id"]]
        if here and here[0]["plugged"] != got["drive"]["plugged"]:
            if here[0]["refused"] == "busy":          # a desktop opened it: nothing is lost, he closes it there
                raise Refused(409, "busy")
            if here[0]["content"] != got["drive"]["content"] or here[0]["refused"]:
                # Right after plugging in, its volumes may not be known yet: only a settled difference counts.
                got["odd"] = got.get("odd", 0) + 1
                if got["odd"] >= 5:
                    del _tickets[ticket]
                    raise Refused(409, here[0]["refused"] or "changed")
            else:
                got.update(drive=here[0], replugged=True)
        return {"here": bool(here), "replugged": got["replugged"]}


def approve(c, body: dict, now: float) -> dict:
    """The owner's yes: the ticket, used up here, and the PIN."""
    with _lock:
        got = _ticket(body.get("ticket"), now)
        if not got["fits"]:
            raise Refused(409, "too_full", "Your photos don't fit on this drive, so nothing was changed.")
        if job(c).get("phase") in (*WORKING, "waiting"):
            raise Refused(409, "working", "Your Wizard is still working on a drive.")
        if body.get("new_pin") is True:
            if not got["replugged"]:
                raise Refused(403, "not_replugged", "Unplug the drive and plug it back in first.")
            _set_pin(c.home, body.get("pin"))
        elif pin_state(c.home, now) == "create":
            raise Refused(403, "no_pin", "Choose an owner PIN first.")
        else:
            _check_pin(c.home, body.get("pin"), now)
        del _tickets[body["ticket"]]
        same = [d for d in drives() if d["id"] == got["drive"]["id"]]
        if not same or same[0]["seal"] != got["drive"]["seal"] or same[0]["refused"]:
            raise Refused(409, (same[0]["refused"] or "changed") if same else "gone")
        drive = same[0]
        record = {"id": secrets.token_hex(6), "action": got["action"], "photos": got["photos"],
                  "drive": {"id": drive["id"], "name": drive["name"], "size": drive["size"]}, "seal": drive["seal"],
                  "uuid": got["uuid"], "phase": "erasing" if got["action"] == "erase" else "copying", "started": int(now)}
        _note(c, record)
        _start(c, record)
    return {"job": public_job(record)}


def stop(c) -> dict:
    with _lock:
        record = job(c)
        if record.get("phase") not in ("copying", "checking", "waiting"):
            raise Refused(409, "not_running", "There is no copy to stop.")
        _stop.set()                              # a waiting job has no work left that would see it
        if record["phase"] == "waiting" or not (_worker and _worker.is_alive()):
            _end(c, record, Stop("stopped", STOPPED))
    return {"job": public_job(job(c))}


def handle(c, method: str, query: dict, body: dict | None, now: float | None = None) -> tuple[int, dict]:
    """One request of the authenticated owner (StoreHandler ran the owner gate)."""
    from . import feature_switches
    now = time.time() if now is None else now
    if not feature_switches.state(SWITCH, c.home):
        return 404, {"error": "off", "message": "External drives are switched off on this Wizard."}
    try:
        if method == "GET":
            return 200, replugged(query["ticket"][0], now) if query.get("ticket") else view(c)
        op = body.get("op") if isinstance(body, dict) else None
        if op == "review":
            return 200, review(c, body.get("drive"), body.get("action"), body.get("photos"), now)
        if op == "approve":
            return 202, approve(c, body, now)
        if op == "stop":
            return 200, stop(c)
        raise Refused(400, "bad_request", "Unknown request.")
    except Refused as e:
        return e.status, {"error": e.code, "message": str(e)}


# --- the job ------------------------------------------------------------------------------------------------------------

def _start(c, record: dict) -> None:
    global _worker
    _stop.clear()
    _worker = threading.Thread(target=_work, args=(c, record), name="external-drive", daemon=True)
    _worker.start()


def _plugged_in(record: dict, ready: bool = False) -> dict | None:
    """The job's drive, when it is there. `ready`: its volume is known too, which takes the system a moment."""
    return next((d for d in drives() if d["id"] == record["drive"]["id"] and not d["refused"]
                 and (not ready or any(v["uuid"] == record["uuid"] for v in d["volumes"]))), None)


def _end(c, record: dict, end: Stop) -> None:
    """The one way out of a job, however it ended: close the drive, and only then say that it can be unplugged."""
    try:
        root("unmount", record["drive"]["id"])
        held = False
    except Refused:
        held = True
    with _lock:
        if end.phase == "waiting" and _stop.is_set():
            end = Stop("stopped", STOPPED)
        last = {"finished": int(time.time())} if end.phase != "waiting" else {}
        here = any(d["id"] == record["drive"]["id"] for d in drives())
        held = held and here and end.phase != "waiting"          # going on opens it again, and closes it first
        after = "" if end.phase == "waiting" or not here else HELD if held else FREE
        _note(c, record, phase=end.phase, message=f"{end.why} {after}".strip(), held=held, **last)
    if end.phase in ("done", "failed", "interrupted"):
        from .app_updates import _notify
        title = "Your external drive is ready" if end.phase == "done" else "Your external drive needs a look"
        _notify(c, title, record["message"])


def _let_go(c, record: dict) -> None:
    """The drive was still in use when the job ended: close it once that is over, and say so. The caller holds _lock, so no
    new job can open the drive meanwhile."""
    here = next((d for d in drives() if d["id"] == record["drive"]["id"]), None) if record.get("held") else None
    if not record.get("held") or (here and here["refused"]):         # a desktop has it: no need to try
        return
    with contextlib.suppress(Refused):
        root("unmount", record["drive"]["id"])
        _note(c, record, held=False, message=record["message"].removesuffix(HELD) + (FREE if here else ""))


def _work(c, record: dict) -> None:
    try:
        with contextlib.ExitStack() as held:
            fcntl.flock(held.enter_context(open(Path(c.home) / "external-drive.lock", "a")), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                _run(c, record)
            except Stop as e:
                end = e
            except Exception as e:  # noqa: BLE001 - the card must never stay on "working"
                print(f"external drive: {type(e).__name__}: {str(e)[:200]}", flush=True)
                end = Stop("failed", "Something went wrong on your Wizard. Nothing was deleted from your photos.")
            _end(c, record, end)
    except BlockingIOError:          # another `wam serve` on this home has it
        return
    with contextlib.suppress(Exception):
        share(c, force=True)


def _run(c, record: dict) -> None:
    """Always ends with a Stop."""
    if record["phase"] == "erasing":
        if record["photos"]:                 # photos may have arrived since he looked; after the erase is too late
            try:
                if not _fits_empty(originals(c), record["drive"]["size"]):
                    raise Stop("failed", "Your photos don't fit on this drive any more, so nothing was erased.")
            except OSError:
                raise Stop("failed", f"{WORDS['library']} Nothing was erased.") from None
        try:
            record["uuid"] = root("erase", record["drive"]["id"], record["seal"])["uuid"]
        except Refused as e:
            if e.code == "gone":
                raise Stop("interrupted", "The drive was unplugged while it was being erased, so it isn't ready. Plug it in "
                                          "and ask to set it up again. Your photos were not touched.") from None
            raise Stop("failed", str(e)) from None
        Ledger(_copies(c, record["drive"]["id"], record["uuid"]), new=True)
        if not record["photos"]:
            raise Stop("done", "The drive is erased and ready. It opens on a Mac, Windows and your Wizard.")
        _note(c, record, phase="copying")
    _copy(c, record)


class Ledger:
    """What is on a volume this Wizard made, one line per change, so a restart at any moment loses nothing."""

    def __init__(self, path: Path, new: bool = False) -> None:
        self.path, self.rows = path, {}
        if not new and path.exists():
            for line in path.read_text().splitlines():
                with contextlib.suppress(ValueError):       # the last line, cut off by a power cut
                    rel, row = json.loads(line)
                    self.rows.update({rel: row}) if row else self.rows.pop(rel, None)
        if new:
            self.tidy()

    def tidy(self) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps([rel, row]) + "\n" for rel, row in self.rows.items()))
        tmp.replace(self.path)

    def put(self, rel: str, row: dict | None, sure: bool = True) -> None:
        self.rows.update({rel: row}) if row else self.rows.pop(rel, None)
        with open(self.path, "a") as f:
            f.write(json.dumps([rel, row]) + "\n")
            f.flush()
            if sure:
                os.fsync(f.fileno())


def _same(row: dict | None, st: os.stat_result) -> bool:
    return bool(row) and (row["size"], row["changed"]) == (st.st_size, st.st_mtime_ns)


def _missing(rows: dict[str, os.stat_result], have: dict[str, dict]) -> dict[str, os.stat_result]:
    return {rel: st for rel, st in rows.items() if not _same(have.get(rel), st)}


def _room(rows: dict[str, os.stat_result], cluster: int, folders=frozenset()) -> int:
    """What these files take on the drive: whole clusters, their entries and the month folders it doesn't have yet."""
    months = {_name(rel, st).rpartition("/")[0] for rel, st in rows.items()}.difference(folders)
    return sum(-(-st.st_size // cluster) * cluster + 256 for st in rows.values()) + 3 * cluster * len(months)


def _fits_empty(rows: dict[str, os.stat_result], size: int) -> bool:
    """On a drive of this size once it is erased; the volume's own tables need a little too."""
    return _room(rows, root_half.cluster(size)) <= size - size // 4096 - 32 * 1024 ** 2


def _hash_file(path: Path, tick) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(CHUNK):
            digest.update(chunk)
            tick(0)
    return digest.hexdigest()


def _put(src: Path, to: Path, tick, whole) -> None:
    """Copy one file, whole or not at all. `whole` gets the hash of what was read, just before the copy gets its name."""
    digest, part = hashlib.sha256(), to.with_name(to.name + PART)
    try:
        with open(src, "rb") as f, open(part, "wb") as out:
            while chunk := f.read(CHUNK):
                digest.update(chunk)
                out.write(chunk)
                tick(len(chunk))
            out.flush()
            os.fsync(out.fileno())
        st = src.stat()
        os.utime(part, ns=(st.st_atime_ns, st.st_mtime_ns))
        whole(digest.hexdigest())
        os.replace(part, to)
    except BaseException:
        with contextlib.suppress(OSError):
            part.unlink(missing_ok=True)
        raise


def _name(rel: str, st: os.stat_result) -> str:
    """`2026/2026-12/2026-12-31 14.05.22 1a2b3c4d.jpg`: Immich names originals by id and keeps the photo's date on the file.
    The id part comes from the whole path, so two photos never share a name."""
    taken, name = time.gmtime(max(0, st.st_mtime)), Path(rel).name
    stem, dot, ending = name.partition(".")
    short = hashlib.sha256(str(Path(rel).with_name(stem)).encode()).hexdigest()[:10]
    return f"{time.strftime('%Y/%Y-%m/%Y-%m-%d %H.%M.%S', taken)} {short}{dot}{ending}"


def _copy(c, record: dict) -> None:
    from . import feature_switches
    drive = _plugged_in(record)
    volume = _own_volume(c, drive) if drive else None
    if drive and (not volume or volume["uuid"] != record["uuid"]):
        raise Stop("failed", WORDS["changed"])
    record["plugged"] = drive["plugged"] if drive else None      # only a pull from here on counts as unplugged
    done = Ledger(_copies(c, record["drive"]["id"], record["uuid"]))
    have, last = done.rows, {"note": 0.0, "look": time.monotonic()}

    def tick(n: int) -> None:
        record["bytes_done"] = record.get("bytes_done", 0) + n
        now = time.monotonic()
        if _stop.is_set():
            raise Stop("stopped", STOPPED)
        if now - last["note"] >= 2:
            last["note"] = now
            _note(c, record)
        if now - last["look"] >= 30:
            last["look"] = now
            if feature_switches.state(SWITCH, c.home) is False:
                raise Stop("stopped", "Stopped: external drives were switched off. What was copied stays on the drive.")

    def opened() -> Path:
        try:
            got = root("mount", record["drive"]["id"], record["uuid"])
            record["plugged"] = got["plugged"]
            base = Path(got["at"]) / FOLDER
            base.mkdir(exist_ok=True)
            return base
        except Refused as e:
            raise _lost(record, why=str(e)) from None
        except OSError as e:
            raise _lost(record, e) from None

    try:
        rows, trouble = originals(c), {}
    except OSError:
        raise Stop("failed", f"{WORDS['library']} Every original is where it was.") from None
    if not rows:
        raise Stop("done", "The drive is ready. There are no photos in your library yet: open Photos and turn on Phone backup, "
                           "then ask to copy them.")
    base = opened()
    try:
        done.tidy()
        for left in base.rglob("*" + PART):          # half a file of ours, from a restart or an unplug
            if HALF.search(left.name):
                left.unlink()
        there = {str(p.relative_to(base)): p.stat() for p in base.rglob("*") if p.is_file()}
        todo = {rel: st for rel, st in rows.items() if not _same(have.get(rel), st)
                or have[rel]["to"] not in there or there[have[rel]["to"]].st_size != st.st_size}
        record.update(files=len(rows), bytes=sum(s.st_size for s in rows.values()), message="", checked=0)
        record.update(files_done=len(rows) - len(todo), bytes_done=record["bytes"] - sum(s.st_size for s in todo.values()))
        # A file that is already there under its own name makes way for its new copy, so its room counts as free.
        again = sum(there[name].st_blocks * 512 for name in {_name(rel, st) for rel, st in todo.items()} if name in there)
        disk = os.statvfs(base)
        need = _room(todo, disk.f_frsize, {name.rpartition("/")[0] for name in there})
        free = disk.f_bavail * disk.f_frsize + again
        if need > free:
            raise Stop("failed", f"The drive is too full: the photos need {_gb(need)} and {_gb(free)} is free. "
                                 "Nothing new was copied.")
        for attempt in range(2):                # a file that reads back wrong is copied once more
            _note(c, record, phase="copying")
            for rel, st in sorted(todo.items()):
                src, to, before = _library(c) / rel, _name(rel, st), record["bytes_done"]
                row = {"to": to, "size": st.st_size, "changed": st.st_mtime_ns}
                if rel in have:                  # an earlier check says nothing about the file as it is now
                    done.put(rel, None)
                (base / to).parent.mkdir(parents=True, exist_ok=True)
                (base / to).unlink(missing_ok=True)
                try:
                    now_st = src.stat()
                    _put(src, base / to, tick, lambda digest: done.put(rel, {**row, "sha256": digest}))
                    if not _same(row, now_st) or src.stat().st_ctime_ns != now_st.st_ctime_ns:
                        trouble[rel] = "still arriving"
                        done.put(rel, None)
                        (base / to).unlink(missing_ok=True)
                        continue
                except (FileNotFoundError, PermissionError) as e:
                    if not src.exists() and _plugged_in(record) and base.is_dir():      # he deleted it in Photos meanwhile
                        record["bytes_done"] = before
                        rows.pop(rel, None)
                        continue
                    if isinstance(e, PermissionError) and not os.access(src, os.R_OK):
                        trouble[rel] = "could not be read"
                        continue
                    raise
                trouble.pop(rel, None)
                record["files_done"] += 1 if attempt == 0 else 0
            # Let go and open again, so what is read back comes from the drive and not from memory.
            _note(c, record, phase="checking", checked=sum(1 for r in rows if have.get(r, {}).get("checked")))
            try:
                root("unmount", record["drive"]["id"])
            except Refused as e:
                raise _lost(record, why=str(e)) from None
            base, wrong = opened(), {}
            for rel in sorted(r for r in rows if r in have and not have[r].get("checked")):
                row = have[rel]
                try:
                    ok = _hash_file(base / row["to"], tick) == row["sha256"]
                except FileNotFoundError:
                    ok = False
                if ok:
                    done.put(rel, {**row, "checked": int(time.time()), "job": record["id"]}, sure=False)
                    record["checked"] += 1
                else:
                    wrong[rel] = rows[rel]
                    done.put(rel, None)
                    (base / row["to"]).unlink(missing_ok=True)      # never leave a bad copy that looks like a good one
            if not wrong:
                break
            todo = wrong
            trouble.update({r: "did not read back right" for r in wrong})
    except OSError as e:
        raise _lost(record, e) from None
    good = sum(1 for r in rows if have.get(r, {}).get("checked"))
    trouble = {r: w for r, w in trouble.items() if r in rows and not have.get(r, {}).get("checked")}
    new = sum(1 for r in rows if have.get(r, {}).get("job") == record["id"])     # also before an unplug
    _note(c, record, files=len(rows), files_done=good, checked=good, copied=new, skipped=good - new,
          not_copied=len(rows) - good, library_opens=library_opens(c))
    if good < len(rows):
        why = ", ".join(sorted(set(trouble.values()))) or "not finished"
        raise Stop("failed", f"{good} of {len(rows)} photos and videos are on the drive and checked. "
                             f"{len(rows) - good} are not ({why}). "
                             "Keep every original, and ask to copy again.")
    opens = "Your library in Photos still opens." if record["library_opens"] else \
        "Photos didn't answer just now, so open it once to see that your library is there."
    before = good - new
    read = "Every one was read back and matches." if not before else \
        f"New this time: {new}, read back and matching. The other {before} were checked when they were copied." if new else \
        "They were read back and matched when they were copied, and nothing was new."
    raise Stop("done", f"All {good} photos and videos are on the drive. {read} {opens} Nothing was deleted from Photos or from "
                       "your phone.")


def _gb(n: int) -> str:
    from .disk_space import gb
    return gb(n)


def _lost(record: dict, error: OSError | None = None, why: str = "") -> Stop:
    for _ in range(3):                       # the kernel needs a moment to notice a pulled plug
        now = next((d["plugged"] for d in drives() if d["id"] == record["drive"]["id"]), None)
        if now is None or now != (record.get("plugged") or now):
            return Stop("waiting", "The drive was unplugged. Plug it back in and the copy goes on by itself.")
        time.sleep(1)
    if error is not None and error.errno == errno.ENOSPC:
        return Stop("failed", "The drive is full. What was copied stays there, and every original is still in Photos.")
    return Stop("failed", f"{why or WORDS['failed']} Every original is still in Photos.")


# --- the watch ----------------------------------------------------------------------------------------------------------

def share(c, now: float | None = None, force: bool = False) -> None:
    """What an agent may know, in the Agent Service's own home; written when it changed, and now and then to stay fresh."""
    from . import gateway_keys
    from .disk_space import _stamp
    now = time.time() if now is None else now
    with _share_lock:
        doc = view(c)
        text, home = json.dumps(doc, sort_keys=True), Path(c.home)
        was = _shared.get(home)
        if not force and was and was[0] == text and now - was[1] < SHARE_S:
            return
        doc["checked_at"] = _stamp(now)
        gateway_keys.give_service(c, PUBLIC, doc)
        _save(home / PUBLIC, doc)
        _shared[home] = (text, now)


def turned_off(c) -> None:
    home = Path(c.home)
    if home in _shared or (home / PUBLIC).exists():
        from . import gateway_keys
        gateway_keys.give_service(c, PUBLIC, None)
        (home / PUBLIC).unlink(missing_ok=True)
        _shared.pop(home, None)
    with _lock:
        _tickets.clear()
        record = job(c)
        if not (_worker and _worker.is_alive()):
            if record.get("phase") in (*WORKING, "waiting"):
                _end(c, record, Stop("stopped", "Stopped: external drives were switched off."))
            else:
                _let_go(c, record)


def check(c) -> bool:
    """One round of the watch; True while the switch is on."""
    from . import feature_switches
    on = feature_switches.state(SWITCH, c.home)
    if on is None:
        return False
    if not on:
        turned_off(c)
        return False
    with _lock:
        record, working = job(c), bool(_worker and _worker.is_alive())
        if record and not working:
            if record["phase"] == "erasing":         # this Wizard restarted in the middle: never erase again without a new yes
                _end(c, record, Stop("interrupted", "Your Wizard restarted while the drive was being erased, so it isn't ready. "
                                                    "Ask to set it up again. Your photos were not touched."))
            elif record["phase"] in ("copying", "checking", "waiting") and _plugged_in(record, ready=True):
                _note(c, record, phase="copying", message="", missing=0)
                _start(c, record)
            elif record["phase"] in ("copying", "checking"):
                _note(c, record, phase="waiting", message="Plug the drive back in and the copy goes on by itself.")
            elif record["phase"] == "waiting":
                there = next((d for d in drives() if d["id"] == record["drive"]["id"]), None)
                if there and there["refused"]:
                    _note(c, record, message=WORDS[there["refused"]])
                elif there:                             # it is back, but the volume is not: erased elsewhere, or damaged
                    _note(c, record, missing=record.get("missing", 0) + 1)
                    if record["missing"] >= 6:
                        _end(c, record, Stop("failed", f"{WORDS['changed']} Every original is still in Photos."))
            else:
                _let_go(c, record)
    share(c)
    return True


def start_watch(c, first: float = 15.0) -> None:
    def loop():
        time.sleep(first)
        while True:
            on = False
            try:
                on = check(c)
            except Exception as e:  # noqa: BLE001 - keep watching
                print(f"note: external drives not checked ({str(e)[:160]})", flush=True)
            time.sleep(WATCH_S if on else WATCH_OFF_S)
    if sys.platform.startswith("linux"):
        threading.Thread(target=loop, name="external-drive-watch", daemon=True).start()
