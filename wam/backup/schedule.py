"""Scheduled off-machine backups into a restic repository: `wam backup schedule set|show|off`, `run`, `status`,
`snapshots`, `prune` (docs/BACKUP.md, "Scheduled backups").

Config:
  <wizard home>/backup.json                {schema 2, enabled, every, at, retention, verify, box_id, target}  no secrets
  <wizard home>/secrets/backup-target.json {access_key_id, secret_access_key}                              0600, S3 only
  <wizard home>/backup-status.json         last run: snapshot, bytes added, repository size, checks, peak disk, error

`target.kind`: `s3` ({endpoint, bucket, prefix, region, path_style, object_lock}), `path` ({path}) or `sftp`
({url: "sftp:user@host:/path"}). The repository password is this box's recovery key (its WZRK-… text), given to
restic only as a 0600 password file (wam/backup/restic.py). A systemd --user timer runs `wam backup run --scheduled`:
  lock → restic present (installed and checksum-checked if missing) → repository opened (or created), without a lock
       → a crashed run's stale restic lock on this box removed (`restic unlock`; live/other-host locks left, #870)
       → capture streamed into `restic backup --stdin` (snapshot.py; only changed chunks upload)
       → retention: `forget --keep-daily D --keep-weekly W --keep-monthly M --prune` (defaults 7/4/6)
       → `restic check` every run, `restic check --read-data-subset=N%` weekly → status file.
A second run while one holds the lock exits at once without doing anything. S3 credentials come from
WIZARD_S3_ACCESS_KEY_ID / WIZARD_S3_SECRET_ACCESS_KEY, --s3-credentials-file or a TTY prompt, never argv.
"""
from __future__ import annotations

import fcntl
import getpass
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from . import crypto, keys as keylib, restic, snapshot
from .box import Box, human, is_test_env, log

CONFIG, TARGET_SECRET, STATUS = "backup.json", "backup-target.json", "backup-status.json"
UNIT = "wizard-backup"
EVERY = {"hourly": "hourly", "daily": "*-*-* {at}:00", "weekly": "Mon *-*-* {at}:00"}
RETENTION = {"daily": 7, "weekly": 4, "monthly": 6}
VERIFY = {"read_data_subset": "10%", "every_days": 7}
PRUNE_BY = ("box", "owner")
RESTIC_STALE_AFTER = 30 * 60      # restic refreshes a live lock every 5 min; older than this it calls it stale

# Time budgets (#1828). Each phase ends by its own limit; the whole-run limit is their sum, so it only ends a run
# that is truly stuck and never a healthy cleanup or check.
CAPTURE_LIMIT = 24 * 3600         # a scheduled run's capture and upload (snapshot.CaptureTimeout)
OVERHEAD_LIMIT = 4 * 3600         # opening the repository, its locks, stats, starting an app again
RUN_LIMIT = CAPTURE_LIMIT + restic.FORGET_TIMEOUT + 2 * restic.CHECK_TIMEOUT + OVERHEAD_LIMIT
STOP_LIMIT = 20 * 60              # after SIGTERM: start a stopped app again (at most 15 min), let restic unlock


class ScheduleError(RuntimeError):
    pass


# ---------------------------------------------------------------- config

def config_path(box: Box) -> Path:
    return box.home / CONFIG


def load(box: Box) -> dict | None:
    try:
        c = json.loads(config_path(box).read_text())
        return c if isinstance(c, dict) else None
    except (OSError, ValueError):
        return None


def save(box: Box, cfg: dict) -> None:
    box.home.mkdir(parents=True, exist_ok=True)
    tmp = config_path(box).with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, config_path(box))


def retention(cfg: dict | None) -> dict:
    """keep-daily/weekly/monthly; a schema-1 `keep: N` (newest N files) maps onto keep-daily N."""
    cfg = cfg or {}
    r = dict(RETENTION)
    if isinstance(cfg.get("retention"), dict):
        r.update({k: int(v) for k, v in cfg["retention"].items() if k in RETENTION and v is not None})
    elif cfg.get("keep"):
        r["daily"] = int(cfg["keep"])
    return r


def verify_cfg(cfg: dict | None) -> dict:
    v = dict(VERIFY)
    v.update({k: x for k, x in ((cfg or {}).get("verify") or {}).items() if k in VERIFY})
    return v


def credentials(box: Box) -> dict:
    try:
        return json.loads((box.home / "secrets" / TARGET_SECRET).read_text())
    except (OSError, ValueError):
        return {}


def parse_s3_url(url: str) -> dict:
    """`https://<endpoint host>/<bucket>[/<prefix>]` → target fields."""
    m = re.fullmatch(r"(https?)://([^/]+)/([^/]+)(?:/(.*))?", url.strip())
    if not m:
        raise ScheduleError("--s3 must look like https://<endpoint>/<bucket>[/<prefix>]")
    prefix = (m.group(4) or "").strip("/")
    return {"kind": "s3", "endpoint": f"{m.group(1)}://{m.group(2)}", "bucket": m.group(3),
            "prefix": prefix + "/" if prefix else ""}


def parse_sftp(url: str) -> dict:
    u = url.strip()
    if u.startswith("sftp:"):
        u = u[5:]
    if not re.fullmatch(r"(//)?[^\s:/]+(:\d+)?[:/].+", u):
        raise ScheduleError("--sftp must look like user@host:/path (the box's ssh config and keys are used)")
    return {"kind": "sftp", "url": "sftp:" + u}


def read_s3_secret(box: Box, creds_file: str | None) -> dict | None:
    if creds_file:
        text = Path(creds_file).expanduser().read_text()
        try:
            d = json.loads(text)
            return {"access_key_id": d["access_key_id"], "secret_access_key": d["secret_access_key"]}
        except (ValueError, KeyError, TypeError):
            env = dict(ln.split("=", 1) for ln in text.splitlines() if "=" in ln and not ln.startswith("#"))
            ak = env.get("AWS_ACCESS_KEY_ID") or env.get("access_key_id")
            sk = env.get("AWS_SECRET_ACCESS_KEY") or env.get("secret_access_key")
            if ak and sk:
                return {"access_key_id": ak.strip(), "secret_access_key": sk.strip()}
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            if len(lines) >= 2 and "=" not in lines[0]:
                return {"access_key_id": lines[0], "secret_access_key": lines[1]}
            raise ScheduleError("the credentials file needs {access_key_id, secret_access_key}, "
                                "AWS_ACCESS_KEY_ID=/AWS_SECRET_ACCESS_KEY= lines, or two lines") from None
    ak, sk = box.env.get("WIZARD_S3_ACCESS_KEY_ID"), box.env.get("WIZARD_S3_SECRET_ACCESS_KEY")
    if ak and sk:
        return {"access_key_id": ak, "secret_access_key": sk}
    if sys.stdin.isatty():
        ak = input("S3 access key id: ").strip()
        sk = getpass.getpass("S3 secret access key: ").strip()
        if ak and sk:
            return {"access_key_id": ak, "secret_access_key": sk}
    return None


_read_s3_secret = read_s3_secret   # older name


def target_from_flags(*, s3: str | None = None, path: str | None = None, sftp: str | None = None,
                      region: str | None = None, path_style: bool | None = None,
                      object_lock: bool | None = None) -> dict | None:
    if sum(bool(x) for x in (s3, path, sftp)) > 1:
        raise ScheduleError("give one of --s3, --path or --sftp")
    if s3:
        t = parse_s3_url(s3)
        t["region"] = region or "auto"
        t["path_style"] = bool(path_style)
        t["object_lock"] = bool(object_lock)
        return t
    if path:
        return {"kind": "path", "path": str(Path(path).expanduser().absolute())}
    if sftp:
        return parse_sftp(sftp)
    return None


def password(key: bytes) -> str:
    """The repository password: the recovery key's canonical text (WZRK-…), the same key that opens files."""
    return crypto.encode_recovery_key(key)


def open_repo(box: Box, target: dict, key: bytes, creds: dict | None = None, binary: str | None = None
              ) -> restic.Repo:
    if target.get("kind") == "s3" and not creds:
        creds = credentials(box)
        if not creds.get("access_key_id") or not creds.get("secret_access_key"):
            raise ScheduleError("no S3 credentials on this box: run `wam backup schedule set` again")
    return restic.Repo(box, target, password(key), creds, binary or restic.ensure(box))


def set_schedule(box: Box, *, s3: str | None = None, path: str | None = None, sftp: str | None = None,
                 region: str | None = None, path_style: bool | None = None, object_lock: bool | None = None,
                 keep: int | None = None, keep_daily: int | None = None, keep_weekly: int | None = None,
                 keep_monthly: int | None = None, prune_by: str | None = None, read_data_subset: str | None = None,
                 at: str | None = None, every: str | None = None, creds_file: str | None = None) -> dict:
    key = keylib.stored_key(box.home)
    if not key:
        raise ScheduleError("scheduled backups need this box's recovery key: run `wam backup key new` first")
    cur = load(box) or {}
    ret = retention(cur)
    for k, v in (("daily", keep_daily if keep_daily is not None else keep), ("weekly", keep_weekly),
                 ("monthly", keep_monthly)):
        if v is not None:
            ret[k] = int(v)
    ver = verify_cfg(cur)
    if read_data_subset:
        ver["read_data_subset"] = read_data_subset
    cfg = {"schema": 2, "engine": "restic", "enabled": True, "every": every or cur.get("every") or "daily",
           "at": at or cur.get("at") or "03:30", "retention": ret, "verify": ver,
           "prune_by": prune_by or cur.get("prune_by") or "box",
           "box_id": cur.get("box_id") or uuid.uuid4().hex[:12], "target": cur.get("target")}
    if "min_free_bytes" in cur:
        cfg["min_free_bytes"] = snapshot.validate_floor(cur["min_free_bytes"])
    if cfg["every"] not in EVERY:
        raise ScheduleError("--every must be hourly, daily or weekly")
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", cfg["at"]):
        raise ScheduleError("--at must be HH:MM (24 h)")
    if ret["daily"] < 1 or ret["weekly"] < 0 or ret["monthly"] < 0:
        raise ScheduleError("--keep/--keep-daily must be at least 1 (weekly and monthly 0 or more)")
    if cfg["prune_by"] not in PRUNE_BY:
        raise ScheduleError("--prune-by must be box or owner")
    if not re.fullmatch(r"\d{1,2}(\.\d+)?%|[1-9]/\d+", ver["read_data_subset"]):
        raise ScheduleError("--read-data-subset must look like 10% or 1/7")
    t = target_from_flags(s3=s3, path=path, sftp=sftp, region=region, path_style=path_style,
                          object_lock=object_lock)
    if t:
        if t["kind"] == "s3" and not t["prefix"]:
            t["prefix"] = f"wizard/{cfg['box_id']}/"
        cfg["target"] = t
    elif cfg["target"] and object_lock is not None and cfg["target"].get("kind") == "s3":
        cfg["target"]["object_lock"] = bool(object_lock)
    if not cfg["target"]:
        raise ScheduleError("say where backups go: --s3 https://<endpoint>/<bucket>[/<prefix>], --path DIR "
                            "or --sftp user@host:/path")
    creds = None
    if cfg["target"]["kind"] == "s3":
        creds = read_s3_secret(box, creds_file) or credentials(box) or None
        if not creds:
            raise ScheduleError("S3 credentials are needed: set WIZARD_S3_ACCESS_KEY_ID and "
                                "WIZARD_S3_SECRET_ACCESS_KEY or use --s3-credentials-file")
    binary = restic.ensure(box)
    with open_repo(box, cfg["target"], key, creds, binary) as repo:     # fail now, not at 03:30
        try:
            opened = repo.open_or_init()
        except restic.WrongKey:
            raise ScheduleError("this target already holds a backup repository locked with another key") from None
    if creds:
        keylib.write_private(box.home / "secrets" / TARGET_SECRET, json.dumps(creds) + "\n")
    save(box, cfg)
    units = write_units(box, cfg)
    sysd = systemctl(box, ["daemon-reload"]) and systemctl(box, ["enable", "--now", f"{UNIT}.timer"])
    return {"ok": True, **public(cfg), "units": [str(u) for u in units], "timer_enabled": bool(sysd),
            "linger": enable_linger(box), "repository": {"url": restic.repo_url(cfg["target"]), **opened},
            "restic": binary}


def public(cfg: dict | None) -> dict:
    if not cfg:
        return {"configured": False, "enabled": False}
    return {"configured": True, "enabled": bool(cfg.get("enabled")), "every": cfg.get("every"), "at": cfg.get("at"),
            "retention": retention(cfg), "verify": verify_cfg(cfg), "prune_by": cfg.get("prune_by") or "box",
            "box_id": cfg.get("box_id"), "target": cfg.get("target"), "engine": "restic",
            "min_free_bytes": cfg.get("min_free_bytes")}


def show(box: Box) -> dict:
    cfg = load(box)
    return {"ok": True, **public(cfg), "credentials_stored": bool(credentials(box)),
            "key_stored": bool(keylib.stored_key(box.home)), "last": read_status(box),
            "run_limit_seconds": RUN_LIMIT, "stop_limit_seconds": STOP_LIMIT}


def off(box: Box) -> dict:
    cfg = load(box)
    if cfg:
        cfg["enabled"] = False
        save(box, cfg)
    sysd = systemctl(box, ["disable", "--now", f"{UNIT}.timer"])
    return {"ok": True, **public(cfg), "timer_disabled": bool(sysd)}


def enable(box: Box) -> dict:
    """`activate`: switch a copied schedule back on (keeping the new box id)."""
    cfg = load(box)
    if not cfg or not cfg.get("target"):
        return {"enabled": False}
    cfg["enabled"] = True
    save(box, cfg)
    write_units(box, cfg)
    systemctl(box, ["daemon-reload"]) and systemctl(box, ["enable", "--now", f"{UNIT}.timer"])
    enable_linger(box)
    return {"enabled": True}


def after_restore(box: Box) -> None:
    """A restored schedule is copied but off, with a new box id (two boxes never share an S3 prefix; a shared
    folder/SFTP repository keeps them apart by restic host name)."""
    cfg = load(box)
    if cfg:
        old = cfg.get("box_id")
        cfg["enabled"] = False
        cfg["box_id"] = uuid.uuid4().hex[:12]
        t = cfg.get("target") or {}
        if t.get("kind") == "s3" and old and old in (t.get("prefix") or ""):
            t["prefix"] = t["prefix"].replace(old, cfg["box_id"])
        cfg["restored_from_box"] = old
        save(box, cfg)
        systemctl(box, ["disable", "--now", f"{UNIT}.timer"])


# ---------------------------------------------------------------- systemd

def unit_dir(box: Box) -> Path:
    return Path(box.env.get("HOME") or Path.home()) / ".config" / "systemd" / "user"


UNIT_LIMITS = (f"TimeoutStartSec={RUN_LIMIT // 3600}h\nTimeoutStopSec={STOP_LIMIT // 60}min\n"
               "KillMode=control-group\n")
OLD_LIMIT = "TimeoutStartSec=6h"      # shipped by #1568: it covered the whole run and cut a long cleanup off


def unit_texts(cfg: dict, wam: str) -> dict[str, str]:
    cal = EVERY[cfg.get("every") or "daily"].format(at=cfg.get("at") or "03:30")
    service = (f"[Unit]\nDescription=Wizard scheduled backup (restic)\nAfter=network-online.target\n"
               f"Wants=network-online.target\n\n"
               f"[Service]\nType=oneshot\nNice=10\nIOSchedulingClass=idle\n{UNIT_LIMITS}"
               f"ExecStart={wam} backup run --scheduled\n")
    timer = (f"[Unit]\nDescription=Wizard scheduled backup timer\n\n[Timer]\nOnCalendar={cal}\nPersistent=true\n"
             f"RandomizedDelaySec=15min\n\n[Install]\nWantedBy=timers.target\n")
    return {f"{UNIT}.service": service, f"{UNIT}.timer": timer}


def write_units(box: Box, cfg: dict) -> list[Path]:
    d = unit_dir(box)
    d.mkdir(parents=True, exist_ok=True)
    wam = box.env.get("WAM_BIN") or "%h/.local/bin/wam"
    out = []
    for name, text in unit_texts(cfg, wam).items():
        (d / name).write_text(text)
        out.append(d / name)
    return out


def systemctl(box: Box, args: list[str]) -> bool:
    """`systemctl --user ...`; injectable (Box.systemctl) and never run under tests."""
    if box.systemctl is not None:
        return bool(box.systemctl(args))
    if is_test_env(box.env):
        return False
    try:
        return subprocess.run(["systemctl", "--user", *args], capture_output=True, timeout=60).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def enable_linger(box: Box) -> bool:
    """A user timer only fires while the user has a systemd instance: `loginctl enable-linger` keeps one running
    while nobody is logged in. Injectable (`box.linger`), never run under tests."""
    fn = getattr(box, "linger", None)
    if fn is not None:
        return bool(fn())
    if is_test_env(box.env):
        return False
    user = box.env.get("USER") or box.env.get("LOGNAME") or ""
    try:
        cur = subprocess.run(["loginctl", "show-user", user, "-p", "Linger", "--value"], capture_output=True,
                             text=True, timeout=30)
        if cur.returncode == 0 and cur.stdout.strip() == "yes":
            return True
        return subprocess.run(["loginctl", "enable-linger", user], capture_output=True, timeout=60).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


# ---------------------------------------------------------------- status and lock

def read_status(box: Box) -> dict | None:
    try:
        return json.loads((box.home / STATUS).read_text())
    except (OSError, ValueError):
        return None


def write_status(box: Box, st: dict) -> None:
    prev = read_status(box) or {}
    if st.get("ok"):
        st["last_success_at"] = st.get("finished_at")
    else:
        st["last_success_at"] = prev.get("last_success_at")
    if not st.get("read_data") and prev.get("read_data"):
        st["read_data"] = prev["read_data"]      # the weekly full-read check is carried between runs
    tmp = box.home / (STATUS + ".tmp")
    tmp.write_text(json.dumps(st, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, box.home / STATUS)


class Busy(RuntimeError):
    pass


@contextmanager
def lock(box: Box):
    """One backup engine run at a time on this box (run, import, undo, activate). The lock is a flock on the Wizard
    home folder itself, so taking it creates nothing (a refused import leaves the box byte-for-byte unchanged) and
    the kernel drops it when the process dies."""
    box.home.mkdir(parents=True, exist_ok=True)
    fd = os.open(box.home, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy("another backup or restore is running on this box") from None
        yield
    finally:
        os.close(fd)


# ---------------------------------------------------------------- one run

def run(box: Box, scheduled: bool = False, now: float | None = None) -> dict:
    cfg = load(box)
    if not cfg or not cfg.get("target"):
        if scheduled:
            return {"ok": True, "skipped": "no backup schedule on this box"}
        raise ScheduleError("no backup target: run `wam backup schedule set --s3 ... | --path DIR | --sftp ...` "
                            "first")
    if scheduled and not cfg.get("enabled"):
        return {"ok": True, "skipped": "scheduled backups are off"}
    if scheduled:
        refresh_units(box, cfg)
    try:
        with _stop_on_sigterm(), lock(box):
            st = _run(box, cfg, now, max_capture=CAPTURE_LIMIT if scheduled else None)
    except Busy as e:
        if scheduled:
            _note_skipped(box, str(e))
        raise
    try:   # Home > Resources: tell the owner once when the main agent is left out (wizard-ux#1743)
        from .. import backup_health
        backup_health.after_run(box.home, st)
    except Exception as e:  # noqa: BLE001 - telling the owner never fails the backup
        log(f"backup health note not sent: {str(e)[:120]}")
    try:
        tell_timeouts(box, st)
    except Exception as e:  # noqa: BLE001 - telling the owner never fails the backup
        log(f"backup timeout note not sent: {str(e)[:120]}")
    return st


TIMEOUT_TITLE = "Backup skipped an app"


def tell_timeouts(box: Box, st: dict, notify=None) -> str:
    """One Notifications note when an app's backup ran out of time and the app was started again without one
    (#1567). Returns what it did (for tests and the log)."""
    rows = st.get("archive_timeouts") or []
    if not rows:
        return "nothing"
    names = box.registry_rows()
    shown = [((names.get(r["app"]) or {}).get("name") or r["app"]) for r in rows]
    one = len(shown) == 1
    msg = (f"Last night's backup left out {', '.join(shown)}: saving {'its' if one else 'their'} data took too long, "
           f"so {'it was' if one else 'they were'} started again without a backup. Everything else was backed up; "
           "the next nightly backup tries again.")
    if notify is None:
        from types import SimpleNamespace
        from .. import app_updates

        def notify(title, message):
            return app_updates._notify(SimpleNamespace(home=box.home), title, message, priority="high")
    return "told" if notify(TIMEOUT_TITLE, msg) else "not delivered"


@contextmanager
def _stop_on_sigterm():
    """A SIGTERM (systemd's TimeoutStartSec, #1567) ends the run through Python's cleanup, so `finally` blocks start
    an app that was stopped for its archive again and restic removes its lock. A second one never cuts that cleanup
    short: it is bounded already, and SIGKILL still works."""
    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        if not stopping:
            stopping = True
            raise SystemExit(f"stopped by signal {signum}")
    try:
        old = signal.signal(signal.SIGTERM, stop)
    except ValueError:      # not the main thread
        yield
        return
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, old)


def _refreshed_service(have: str, want: str) -> str:
    """What an existing service file becomes: this release's text when wam wrote it; in a file the owner changed only
    the old 6 h line is corrected and everything else stays (#1828)."""
    shipped = [want.replace(UNIT_LIMITS, old) for old in (
        f"{OLD_LIMIT}\nKillMode=control-group\n", "TimeoutStartSec=infinity\n", "")]
    shipped.append(shipped[-1].replace(" (restic)", "").replace("Wants=network-online.target\n", ""))
    if have in shipped:
        return want
    limits = UNIT_LIMITS.splitlines()[:1 if "TimeoutStopSec=" in have else 2]
    return re.sub(rf"(?m)^{OLD_LIMIT}$", "\n".join(limits), have)


def refresh_units(box: Box, cfg: dict) -> bool:
    """Bring this box's unit files up to this release (an older one had no time limit, #1567, or one shorter than
    its own phases, #1828): on every WizardOS update and at the start of a scheduled run. Only when the service file
    exists. Drop-ins (`wizard-backup.service.d/`) and an existing timer are not touched here (wam/host_files.py
    takes drop-ins out on a box that switched from alongside to standard, #1920). systemd applies the new
    limit to a run already going as well. True when rewritten."""
    d = unit_dir(box)
    wam = box.env.get("WAM_BIN") or "%h/.local/bin/wam"
    texts = unit_texts(cfg, wam)
    svc = d / f"{UNIT}.service"
    try:
        if not svc.is_file():
            return False
        have, timer = svc.read_text(), d / f"{UNIT}.timer"
        new = _refreshed_service(have, texts[svc.name])
        if new == have and os.path.lexists(timer):
            return False
        svc.write_text(new)
        if not os.path.lexists(timer):
            timer.write_text(texts[timer.name])
    except OSError as e:
        log(f"note: could not refresh the backup unit files: {e}")
        return False
    systemctl(box, ["daemon-reload"])
    return True


def _note_skipped(box: Box, reason: str) -> None:
    """A scheduled run that found another backup/restore running: recorded in backup-status.json (`last_skipped`)
    so status shows why there is no new snapshot, without touching the last run's own record."""
    try:
        st = read_status(box) or {}
        st["last_skipped"] = {"at": int(time.time()), "reason": reason, "scheduled": True}
        tmp = box.home / f"{STATUS}.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(st, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, box.home / STATUS)
    except OSError:
        pass


def _pid_alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True          # another user's live process
    except (TypeError, ValueError, OverflowError):
        return False
    return True


def _lock_age(t, now: float) -> float | None:
    """Seconds since a restic lock's `time` (RFC 3339 with nanoseconds), None when it can't be read."""
    m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)$", str(t or ""))
    if not m:
        return None
    tz = "+00:00" if m.group(3) == "Z" else m.group(3)
    try:
        at = datetime.fromisoformat(f"{m.group(1)}.{(m.group(2) or '0')[:6].ljust(6, '0')}{tz}").timestamp()
    except ValueError:
        return None
    return now - at


def _lock_words(lk: dict, now: float) -> str:
    age = _lock_age(lk.get("time"), now)
    since = f", {human_age(age)} old" if age is not None else ""
    return f"lock {str(lk.get('id'))[:8]} (PID {lk.get('pid')} on {lk.get('hostname')}{since})"


def human_age(s: float) -> str:
    s = max(0, int(s))
    return f"{s // 3600} h {s % 3600 // 60} min" if s >= 3600 else f"{s // 60} min"


def clear_stale_locks(repo: restic.Repo, *, hostname: str | None = None, alive=_pid_alive,
                      now: float | None = None) -> dict:
    """A crashed run leaves its restic lock in the repository, and the next `forget --prune` (which needs the
    repository to itself) then fails with "already locked" (#870). Called while this box's backup lock is held, so
    no restic of ours is running: a lock made on this host by a PID that no longer runs is stale and ours when this
    box noted starting that restic (Repo.started_here) or when it is older than restic's 30-minute stale limit (a
    live restic refreshes its lock every 5 minutes), and `restic unlock` (which removes only stale locks) clears it. A lock held by a live process, or made on another host, is left
    alone and reported. `restic unlock` also drops any young same-hostname lock whose PID is gone here (it may be
    another box with the same name on a shared repository) and any other host's lock that stopped refreshing, so
    while either is there nothing is unlocked."""
    now = time.time() if now is None else now
    host = hostname or socket.gethostname()
    res: dict = {"removed": [], "left": []}
    try:
        found = repo.locks()
    except Exception as e:  # noqa: BLE001 - looking for stale locks never fails the run itself
        res["error"] = f"could not list the repository's locks: {e}"[:300]
        return res
    ours, others, blocking = [], [], False
    for lk in found:
        age = _lock_age(lk.get("time"), now)
        old = age is not None and age > RESTIC_STALE_AFTER
        if lk.get("hostname") == host:
            if old:
                ours.append(lk)       # no live restic anywhere leaves its lock unrefreshed this long
            elif alive(lk.get("pid")):
                others.append({**lk, "why": "held by a process that is still running on this box"})
            elif age is not None and getattr(repo, "started_here", lambda *a: False)(lk.get("pid"), now - age):
                ours.append(lk)       # a restic this box started (restic-started.jsonl) that is gone: its crash
            else:
                # a run here that just died, or another box with the same name on a shared repository: restic
                # can't tell them apart, and `restic unlock` would remove it, so nothing is unlocked until it is old
                blocking = True
                others.append({**lk, "why": "its process is gone, but this box did not start it and it is less "
                                            "than 30 minutes old (it may be another box with the same name); a "
                                            "later run removes it once restic counts it as stale"})
        else:
            stale_there = age is None or age > RESTIC_STALE_AFTER
            blocking = blocking or stale_there
            others.append({**lk, "why": "made by another machine" + (
                " and no longer refreshed; run `restic unlock` yourself once that machine is not backing up"
                if stale_there else "")})
    if ours and not blocking:
        try:
            repo.unlock()
            still = {lk.get("id") for lk in repo.locks()}
        except Exception as e:  # noqa: BLE001
            res["error"] = f"could not remove a stale lock: {e}"[:300]
            still = {lk.get("id") for lk in ours}
        for lk in ours:
            if lk.get("id") in still:
                others.append({**lk, "why": "restic did not remove it"})
            else:
                res["removed"].append({k: lk.get(k) for k in ("id", "time", "hostname", "pid")})
                log(f"removed the stale restic {_lock_words(lk, now)}: the run that made it is no longer running")
    elif ours:
        others += [{**lk, "why": "stale, but left until another machine's lock is cleared"} for lk in ours]
    for lk in others:
        res["left"].append({**{k: lk.get(k) for k in ("id", "time", "hostname", "pid")}, "why": lk["why"]})
        log(f"left the restic {_lock_words(lk, now)} alone: {lk['why']}")
    return res


def apply_retention(repo: restic.Repo, cfg: dict, host: str | None, *, owner: bool = False) -> dict:
    """forget + prune by the retention policy. On an Object Lock bucket the box prunes only fully unused packs
    (`--max-unused unlimited`: nothing is rewritten, so nothing new is locked) and a delete the storage refuses is
    expected (the owner prunes, or the lock ages out), not a failed run."""
    t = cfg.get("target") or {}
    pol = retention(cfg)
    if (cfg.get("prune_by") or "box") == "owner" and not owner:
        return {"ok": True, "by": "owner", "deferred": True, "policy": pol,
                "note": "this box does not delete; the owner runs `wam backup prune` with an owner credential"}
    locked = bool(t.get("object_lock")) and not owner
    try:
        r = repo.forget(pol, host=host, prune=True, max_unused="unlimited" if locked else None)
        return {"ok": True, "by": "owner" if owner else "box", "policy": pol, **r}
    except restic.Refused as e:
        if locked:
            return {"ok": True, "by": "box", "policy": pol, "deferred": True,
                    "note": f"the bucket refused a delete (Object Lock / policy): {e}"}
        raise


def _read_data_due(cfg: dict, prev: dict | None, now: float) -> bool:
    last = ((prev or {}).get("read_data") or {})
    days = float(verify_cfg(cfg)["every_days"])
    return not last.get("ok") or now - float(last.get("at") or 0) >= days * 86400 - 3600


def _run(box: Box, cfg: dict, now: float | None = None, max_capture: float | None = None) -> dict:
    t0 = time.time()
    now = now or t0
    t = cfg["target"]
    prev = read_status(box)
    st: dict = {"started_at": int(t0), "target": t.get("kind"), "repository": restic.repo_url(t), "ok": False,
                "engine": "restic", "restic_version": restic.VERSION}
    host = snapshot.host_name(cfg.get("box_id") or "box")
    try:
        floor = snapshot.validate_floor(cfg.get("min_free_bytes"))
        key = keylib.stored_key(box.home)
        if not key:
            raise ScheduleError("this box has no stored recovery key (`wam backup key new`)")
        with open_repo(box, t, key) as repo:
            st["repository_created"] = repo.open_or_init()["initialized"]
            st["locks"] = clear_stale_locks(repo)     # a crashed run's lock would fail forget (#870)
            if st["locks"]["left"]:
                repo.require_free()     # another run's prune: stop here, before any app is stopped for its archive
            log("capturing into the repository (only changed data is uploaded)")
            bk = snapshot.backup(box, repo, host, min_free_bytes=floor, max_seconds=max_capture)
            st.update({k: bk[k] for k in ("snapshot", "short_id", "data_added", "data_added_packed", "capture_bytes",
                                          "entries", "agents", "apps", "peak_extra_disk_bytes", "restic_cache_bytes")})
            st["backup_seconds"] = bk["seconds"]
            st["apps_without_data"] = bk.get("apps_without_data") or []
            # apps whose archive ran out of their stop budget and were started again without a backup (#1567)
            st["archive_timeouts"] = bk.get("archive_timeouts") or []
            for msg in st["apps_without_data"]:
                log("warning: " + msg)
            # a leftover copy of an app in a second store is left out, never the whole run (#826)
            st["skipped_app_copies"] = bk.get("skipped_app_copies") or []
            # the run is still ok, but says what it left out that the owner expects in it (#885)
            st["warnings"] = bk.get("warnings") or []
            log(f"snapshot {bk['short_id']}: {human(bk['data_added'] or 0)} new of {human(bk['capture_bytes'] or 0)}")
            st["retention"] = apply_retention(repo, cfg, host)
            log("restic check")
            st["check"] = repo.check()
            if _read_data_due(cfg, prev, now):
                sub = verify_cfg(cfg)["read_data_subset"]
                log(f"restic check --read-data-subset={sub} (weekly)")
                st["read_data"] = {**repo.check(read_data_subset=sub), "subset": sub}
            stats = repo.stats_raw()
            st["repository_bytes"] = stats.get("total_size")
            st["repository_uncompressed_bytes"] = stats.get("total_uncompressed_size")
            st["snapshots"] = stats.get("snapshots_count")
        st.update({"ok": True, "verified": True, "size": human(st.get("data_added") or 0), "error": None})
    except snapshot.LowDiskStop as e:
        st.update({"ok": False, "verified": False, "error": "stopped: free disk below floor",
                   "stopped_low_disk": True, "free_bytes": e.free, "min_free_bytes": e.floor,
                   "message": str(e), "kind": "LowDiskStop"})
    except (Exception, snapshot.CaptureTimeout) as e:  # noqa: BLE001 - every failure is reported in the status file
        st.update({"ok": False, "verified": False, "error": str(e)[:500], "kind": type(e).__name__})
    except BaseException as e:      # stopped from outside (SIGTERM, Ctrl-C): say so, then end
        saved = "; the snapshot was saved, the next run finishes the cleanup and checks" if st.get("snapshot") else ""
        st.update({"ok": False, "verified": False, "kind": "Stopped",
                   "error": f"the backup was stopped before it finished ({str(e) or type(e).__name__}){saved}"})
        raise
    finally:
        st["finished_at"] = int(time.time())
        st["seconds"] = round(time.time() - t0, 1)
        write_status(box, st)
    return st


# ---------------------------------------------------------------- owner commands

def repo_for(box: Box, *, key: bytes, s3: str | None = None, path: str | None = None, sftp: str | None = None,
             region: str | None = None, path_style: bool | None = None, creds_file: str | None = None) -> restic.Repo:
    """The repository named by flags, else this box's schedule target (with its stored credentials)."""
    t = target_from_flags(s3=s3, path=path, sftp=sftp, region=region, path_style=path_style)
    creds = None
    if t is None:
        cfg = load(box) or {}
        t = cfg.get("target")
        if not t:
            raise ScheduleError("no backup target: give --s3/--path/--sftp or set a schedule")
        if t.get("kind") == "s3":
            creds = read_s3_secret(box, creds_file) if creds_file else credentials(box)
    elif t["kind"] == "s3":
        creds = read_s3_secret(box, creds_file) or None
    if t.get("kind") == "s3" and not creds:
        raise ScheduleError("S3 credentials are needed: --s3-credentials-file, WIZARD_S3_ACCESS_KEY_ID / "
                            "WIZARD_S3_SECRET_ACCESS_KEY, or a terminal prompt")
    return open_repo(box, t, key, creds)


def prune_now(box: Box, *, creds_file: str | None = None) -> dict:
    """`wam backup prune`: forget + prune by this box's retention, normally with an owner credential (the box's own
    may not delete on a locked bucket)."""
    cfg = load(box)
    if not cfg or not cfg.get("target"):
        raise ScheduleError("no backup schedule on this box")
    key = keylib.stored_key(box.home)
    if not key:
        raise ScheduleError("this box has no stored recovery key")
    with _stop_on_sigterm(), lock(box):
        with repo_for(box, key=key, creds_file=creds_file) as repo:
            locks = clear_stale_locks(repo)
            res = apply_retention(repo, cfg, snapshot.host_name(cfg.get("box_id") or "box"), owner=True)
            res["check"] = repo.check()
    return {"ok": True, **res, "locks": locks}


__all__ = ["set_schedule", "show", "off", "run", "enable", "after_restore", "lock", "Busy", "ScheduleError",
           "retention", "repo_for", "prune_now", "read_s3_secret", "clear_stale_locks"]
