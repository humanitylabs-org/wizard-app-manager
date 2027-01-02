"""Finishes encrypting a data drive while it is in use, also after a restart (wizard-os#2018, docs/DRIVE_ENCRYPTION.md).

`wam disk drive encrypt` puts a copy of this file in LIB, owned by root, and a service per drive that runs it. It stands
alone on purpose (standard library only): a service of root never runs code from the owner's home.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

DIR = Path("/etc/wizard/drives")            # <name>.key root only; <name>.json, while converting, for Health
UNITS = Path("/etc/systemd/system")
LIB = Path("/usr/local/lib/wizard/drive_worker.py")
MAPPER = Path("/dev/mapper")
CRYPTTAB = Path("/etc/crypttab")
BY_UUID = Path("/dev/disk/by-uuid")
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C.UTF-8", "HOME": "/root"}


class Failed(Exception):
    pass


def run(*argv: str, ok: bool = True, good: tuple = (0,), stdin: bytes | None = None, cwd: Path | None = None) -> str:
    """Its own session: a closed SSH window or Ctrl-C must not stop a step that is changing the drive."""
    r = subprocess.run(argv, input=stdin, stdin=subprocess.DEVNULL if stdin is None else None, capture_output=True,
                       env=ENV, cwd=cwd or "/", start_new_session=True)
    if ok and r.returncode not in good:
        raise Failed(f"{' '.join(argv[:2])}: {r.stderr.decode(errors='replace').strip()[-300:]}")
    return r.stdout.decode(errors="replace")


def write(path: Path, data: bytes, mode: int) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "wb") as f:
        os.fchmod(fd, mode)
        f.write(data)
        f.flush()
        os.fsync(fd)
    os.replace(tmp, path)
    at = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(at)
    finally:
        os.close(at)


def opens(device: str, key: Path) -> bool:
    return subprocess.run(["cryptsetup", "open", "--test-passphrase", "--key-file", str(key), device], env=ENV,
                          stdin=subprocess.DEVNULL, capture_output=True, start_new_session=True).returncode == 0


def own_key(name: str, device: str) -> None:
    """Until now the key file held the recovery key itself: a drive that is being encrypted takes no second key. Give this
    box a key of its own, so the recovery key is on no disk any more. Safe to repeat after a power cut."""
    key, new = DIR / f"{name}.key", DIR / f"{name}.key.new"
    if not new.exists() or not opens(device, new):
        write(new, os.urandom(64), 0o600)
        run("cryptsetup", "luksAddKey", "--batch-mode", "--key-file", str(key), device, str(new))
        if not opens(device, new):
            raise Failed("the drive does not open with its new key")
    os.replace(new, key)


def encrypting(device: str) -> bool:
    return "online-reencrypt" in run("cryptsetup", "luksDump", device)


def percent(device: str) -> int:
    """How much of the drive is encrypted, from its own header (the parts without `flags` are the drive as it is now)."""
    parts = json.loads(run("cryptsetup", "luksDump", "--dump-json-metadata", device))["segments"].values()
    now = [(p["type"], int(p["size"])) for p in parts if not p.get("flags") and p["size"] != "dynamic"]
    return 100 * sum(size for kind, size in now if kind == "crypt") // max(1, sum(size for _, size in now))


def note(name: str, job: dict) -> None:
    write(DIR / f"{name}.json", json.dumps(job).encode(), 0o644)


def start_apps(job: dict) -> bool:
    """Start what was stopped for the drive (stopped by hand, it stays down after a restart of the box), once the drive is at
    its folder. Without it an app would begin afresh in the empty folder on the system disk. `restart`: one that something
    else started meanwhile has that empty folder. False: not yet, and `apps` still names them for the next try."""
    if not os.path.ismount(job["mount"]):
        run("mount", job["mount"], ok=False)
    if not os.path.ismount(job["mount"]):
        return False
    if job.get("apps"):
        try:
            run("docker", "version")         # no answer: keep the names, or nothing knows which apps to start
        except Failed:
            return False
        run("docker", "restart", *job["apps"], ok=False)
        job["apps"] = []
    return True


def unit(name: str) -> Path:
    return UNITS / f"wizard-drive-{name}.service"


def save(path: Path, lines: list[str]) -> None:
    write(path, "".join(x + "\n" for x in lines).encode(), path.stat().st_mode & 0o777 if path.exists() else 0o644)


def forget(name: str, uuid: str = "") -> None:
    """Take away what was written for a drive that is not encrypted after all."""
    if CRYPTTAB.exists():
        save(CRYPTTAB, [x for x in CRYPTTAB.read_text().splitlines() if x.split()[:1] != [name]])
    for key in (f"{name}.key", f"{name}.key.new"):
        (DIR / key).unlink(missing_ok=True)
    (DIR / f"LUKS2-temp-{uuid}.new").unlink(missing_ok=True)      # cryptsetup's own, when it was cut off
    done(name)


def done(name: str) -> None:
    (DIR / f"{name}.json").unlink(missing_ok=True)
    run("systemctl", "disable", unit(name).name, ok=False)
    unit(name).unlink(missing_ok=True)
    run("systemctl", "daemon-reload", ok=False)


def plain(name: str, fs: str) -> bool:
    """Is the drive there as it was, not encrypted? Its files' id alone doesn't say so: the opened half of an encrypted drive
    has it too, and stays behind when the drive is unplugged. Taking that for a plain drive would throw its key away."""
    at = BY_UUID / fs
    return at.exists() and not (MAPPER / name).exists() and not at.resolve().name.startswith("dm-")


def work(name: str) -> int:
    # {"uuid": of the encrypted drive, "fs": of the files on it, "mount", "apps": stopped for the start, "percent"}
    job = json.loads((DIR / f"{name}.json").read_text())
    device, key = str(BY_UUID / job["uuid"]), DIR / f"{name}.key"
    if not Path(device).exists():
        if plain(name, job["fs"]):           # the box went off before the encryption began
            if not start_apps(job):
                print(f"waiting for {job['mount']} and Docker", flush=True)
                return 75
            forget(name, job["uuid"])
            print("the encryption had not started; the drive is as it was", flush=True)
            return 0
        print("waiting for the drive", flush=True)
        return 75
    if not (MAPPER / name).exists():         # plugged in again after the start
        run("systemctl", "start", f"systemd-cryptsetup@{name}.service")
    started = start_apps(job)
    if encrypting(device):
        p = subprocess.Popen(["cryptsetup", "reencrypt", "--resume-only", "--active-name", name, "--key-file", str(key),
                              "--batch-mode"], env=ENV, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        while True:
            started = started or start_apps(job)
            note(name, {**job, "percent": percent(device)})
            try:
                p.wait(timeout=60)
                break
            except subprocess.TimeoutExpired:
                continue
        if p.returncode or encrypting(device):
            return p.returncode or 1
    if not (started or start_apps(job)):
        print(f"encrypted; waiting for {job['mount']} and Docker", flush=True)
        return 75
    own_key(name, device)
    done(name)
    print("the drive is encrypted", flush=True)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(work(sys.argv[1]))
    except (Failed, OSError, ValueError) as e:
        print(f"not finished: {e}", file=sys.stderr, flush=True)
        raise SystemExit(1) from None
