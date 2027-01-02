"""Owner-chosen updates: Ask me (default), Automatic or Off, on the latest (default, "For testers") or stable channel.

A box updates the way it always has: re-running the installer moves it to the release its channel names, in the
mode the box already has (get.sh). Two channels (James, 21 Oct 2026):

- `releases/latest` names every new release as soon as it is cut (the default; no delay, no minimum release age);
- `releases/stable` moves only after a release has soaked on latest and passed the upgrade test
  (releases/promotions/<version>.json); a fix or feature release with a passed upgrade test may skip the soak (DECISIONS #82, #93)
  (`fast_track`, wizard-os DECISIONS #82). Every box follows latest unless its owner chose stable (wizard-os#1672: For testers is the default until
  there is a genuinely stable lane; James said yes, 20 Dec 2026, reversing the stable default of DECISIONS #75).

Automatic installs the box's channel release: a stable box takes only promoted stable releases, a latest box takes
each new Latest release as soon as it is cut (#458). This module adds only the things an owner needs on top of the
installer:

- a check: which release runs here (~/.wizard-os/release.json) vs the current stable, so a shell can show
  "Update available" with an Update button;
- a channel, saved in ~/.wizard-os/updates.json as "channel" (default "latest": a box whose owner never chose a channel,
  new or existing, follows For testers, wizard-os#1672; an owner who chose stable keeps it);
- a choice, saved in ~/.wizard-os/updates.json: "ask" (the default for every box whose owner never chose:
  nothing runs by itself, the shell shows "Update available") or "auto" (the nightly run applies the channel's
  new release) or "off" (never checks or asks; Check for updates and Install now still work by hand, wizard-os#1672).
  An explicit choice is always kept; the installer never writes updates.json.
- Overnight in the owner's time on every channel (wizard-os#1672): a 30-minute timer (NIGHT_UNIT, `wam updates
  --night-tick`) installs only between 1 and 5 a.m. in the owner's timezone, once nothing is running and Wizard has
  been quiet for 30 minutes; Ask me installs only the night the owner answered Tonight. The For testers half-hourly
  timer (#1247) is gone; a host-run box (Wizard for Mac) gets neither, its host decides.

Applying = the documented agent-safe detached rerun (`os.sh | bash -s start`). The one exception is a release that
moves ONLY the Wizard UX shell's pins on an alongside box that read back cleanly: wam/quick_update.py swaps that one
image in place with the installer's own steps and read-back (about 2 minutes instead of 10-20), rolls back on any
failure and then runs the full installer anyway. `status()["quick"]` says which one Update will do.

An unpinned box (no release in release.json: a developer checkout, WAM_REF, or a box from before releases) is
"updated by hand": it never reports an update and refuses to apply one unless explicitly forced, so neither the
Update button nor Automatic can move a developer box onto stable pins.
Whatever keeps such a box on main by itself (a developer's own follow-main job) reports in by writing
<home>/follow-main.json {"ref": "main", "at": <epoch seconds or ISO time>} after each run; status() then says
`follows_main` while that is recent, so Settings can tell the owner what really updates the box (wizard-ux#2296).
"""
from __future__ import annotations

import calendar
import json
import math
import os
import re
import shutil
import subprocess
import time
import urllib.request
from datetime import datetime
from pathlib import Path

MODES = ("ask", "auto", "off")   # off: never checks or asks; Check for updates / Install now by hand (#1672)
DEFAULT_MODE = "ask"          # nothing installs unless the owner chose Automatic (James, alpha); an explicit "auto" is kept
CHANNELS = ("stable", "latest")
DEFAULT_CHANNEL = "latest"    # For testers for every box that never chose (wizard-os#1672); "stable" is the opt-in
SOAK_HOURS = 72               # a release runs on latest this long before it can be promoted to stable
FAST_TRACK_CLASSES = ("fix", "feature")   # DECISIONS #82 + #93 (wizard-os): any release with a passed upgrade test may skip the soak
GRANDFATHERED_THROUGH = "0.3.25"   # stable when the channels split; every later promotion passes the full gate
RELEASE_BASE = "https://raw.githubusercontent.com/humanitylabs-org/wizard-app-manager/main/releases"
# A box whose host starts its updates (Wizard for Mac: it saves a copy of the VM disk first and puts it back if the
# update fails). Root-owned and shipped in the host's guest image, so nothing in the box can drop it. On such a box
# nothing here starts an Automatic update by itself: no 03:30 timer and no update in the nightly maintenance run.
# The owner's Automatic / Ask me choice and Update now are unchanged; the host reads the choice through
# `wam updates --apply-if-auto [--check]`.
HOST_UPDATES = Path("/etc/wizard/updates-by-host")
INSTALLER = "https://aiwizards.com/os.sh"


def installer_script(env: str = "", url: str | None = None) -> str:
    """The `bash -c` text that downloads the installer and runs `<env>bash -s start` (#499).

    Never `curl | bash`: a retried curl can stream a partial script into bash (which runs it) and then the whole
    script again, and without pipefail an exhausted download looked like a started installer. Download into an
    exclusive temporary file, run it from stdin only after curl succeeded, and remove it on exit."""
    import shlex
    u = shlex.quote(url or INSTALLER)
    return ('t="$(mktemp "${TMPDIR:-/tmp}/wizard-os-installer.XXXXXX")" || exit 1; '
            "trap 'rm -f \"$t\"' EXIT; "
            f'curl -fsSL --retry 4 --retry-delay 2 -o "$t" {u} || exit; '
            f'{env}bash -s start < "$t"')
UNIT = "wizard-os-update"
TESTER_UNIT = "wizard-os-update-testers"   # retired (wizard-os#1672): removed wherever it is still installed
NIGHT_UNIT = "wizard-os-update-night"      # every 30 min; installs only overnight in the owner's time (#1672)
NIGHT_FROM, NIGHT_TO = 1, 5   # the overnight window, owner's local hours [1, 5): 1-5 a.m. (wizard-os#1672)
QUIET_MINUTES = 30            # no message, use or run this long before an overnight install starts (#1672)
KEPT = ("timezone", "tonight", "skip", "asked")   # updates.json keys kept beside mode/channel (#1672)
VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+-]{0,40}")
CACHE_SECONDS = 600           # a shell polling for "Update available" stays cheap (one fetch per ~10 minutes)
MISS_SECONDS = 60             # an unreachable stable pointer is retried sooner
_latest: dict[tuple[str, str], tuple[float, str | None]] = {}


def _home(home: Path | None) -> Path:
    return Path(home or os.environ.get("WIZARD_OS_HOME", Path.home() / ".wizard-os")).expanduser()


def _settings(home: Path | None) -> dict:
    try:
        s = json.loads((_home(home) / "updates.json").read_text())
    except (OSError, ValueError):
        return {}
    return s if isinstance(s, dict) else {}


def _save(home: Path | None, **changes) -> None:
    """Write updates.json, keeping the other saved choice (mode and channel are independent)."""
    h = _home(home)
    h.mkdir(parents=True, exist_ok=True)
    s = {k: v for k, v in _settings(h).items() if (k == "mode" and v in MODES) or (k == "channel" and v in CHANNELS)
         or (k in KEPT and isinstance(v, (str, dict)))}
    s.update(changes)
    tmp = h / "updates.json.tmp"
    tmp.write_text(json.dumps(s) + "\n")
    tmp.replace(h / "updates.json")


def _choice(home: Path | None) -> str | None:
    """The owner's explicit choice, or None when they never chose."""
    m = _settings(home).get("mode")
    return m if m in MODES else None


def mode(home: Path | None = None) -> str:
    return _choice(home) or DEFAULT_MODE


def channel(home: Path | None = None) -> str:
    c = _settings(home).get("channel")
    return c if c in CHANNELS else DEFAULT_CHANNEL


def receipt_status(home: Path | None = None) -> str | None:
    """release.json's status: pinned | drift | unpinned | failed…; None without a receipt."""
    st = _read_status(_home(home) / "release.json") or {}
    return st.get("status") if isinstance(st.get("status"), str) else None


def installed(home: Path | None = None) -> str | None:
    """The successfully read-back release; a failed attempt is not an installed version."""
    try:
        receipt = json.loads((_home(home) / "release.json").read_text())
        if receipt.get("status") not in ("pinned", "drift"):
            return None
        rel = receipt.get("release")
    except (OSError, ValueError, AttributeError):
        return None
    return rel if isinstance(rel, str) and VERSION.fullmatch(rel) else None


def _pointer(base: str, name: str, timeout: float, fresh: bool, now, cached: bool = False) -> str | None:
    hit = _latest.get((base, name))
    if cached and not fresh:   # Off (#1672): never fetch by itself; what the owner's last Check for updates read
        return hit[1] if hit else None
    if hit and not fresh and now() - hit[0] < (CACHE_SECONDS if hit[1] else MISS_SECONDS):
        return hit[1]
    try:
        with urllib.request.urlopen(f"{base}/{name}", timeout=timeout) as r:
            v = r.read(64).decode().strip()
    except (OSError, ValueError):
        v = None
    v = v if v and VERSION.fullmatch(v) else None
    _latest[(base, name)] = (now(), v)
    return v


def latest(base: str | None = None, timeout: float = 10, fresh: bool = False, now=time.monotonic,
           chan: str = "stable", cached: bool = False) -> str | None:
    """The release a channel pointer (`releases/stable` or `releases/latest`) names, cached ~10 minutes (`fresh`
    skips the cache: apply / the timer). A mirror without a `latest` pointer yet serves latest-channel boxes stable."""
    base = (base or os.environ.get("WIZARD_RELEASE_BASE") or RELEASE_BASE).rstrip("/")
    stable = _pointer(base, "stable", timeout, fresh, now, cached)
    if chan != "latest":
        return stable
    newest = _pointer(base, "latest", timeout, fresh, now, cached)
    if not newest:
        return stable
    return newest if not stable or _key(newest) >= _key(stable) else stable   # latest never trails stable


def _stamp(s) -> float | None:
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def promotion_problems(rec, version: str) -> list[str]:
    """Why a releases/promotions/<version>.json record does not let <version> be stable ([] = it does).

    A promotion needs the release to have been on latest for SOAK_HOURS (or a `fast_track` block classifying it as
    fix or feature, DECISIONS #82 and #93) and a passed upgrade test onto it from an older release, with evidence. Only releases up to GRANDFATHERED_THROUGH may carry a `grandfathered` reason instead."""
    if not isinstance(rec, dict):
        return ["no promotion record"]
    if rec.get("version") != version:
        return [f"record is for {rec.get('version')!r}, not {version}"]
    if rec.get("grandfathered"):
        ok = VERSION.fullmatch(version) and _key(version) <= _key(GRANDFATHERED_THROUGH)
        return [] if ok else [f"only releases up to {GRANDFATHERED_THROUGH} can be grandfathered"]
    out = []
    since, at = _stamp(rec.get("latest_since")), _stamp(rec.get("promoted_at"))
    if since is None or at is None:
        out.append("latest_since and promoted_at must be ISO timestamps")
    elif at < since:
        out.append("promoted_at is before latest_since")
    elif at - since < SOAK_HOURS * 3600:
        ft = rec.get("fast_track")
        if ft is None:
            out.append(f"soaked {(at - since) / 3600:.1f}h on latest; stable needs {SOAK_HOURS}h "
                       "(a release with a passed upgrade test may fast-track: DECISIONS #82, #93)")
        else:
            out += fast_track_problems(ft)
    t = rec.get("upgrade_test")
    if not isinstance(t, dict) or t.get("passed") is not True:
        out.append("no passed upgrade test")
    else:
        frm = str(t.get("from", ""))
        if t.get("to") != version or not VERSION.fullmatch(frm) or _key(frm) >= _key(version):
            out.append("upgrade test must go from an older release to this one")
        if not str(t.get("evidence", "")).strip():
            out.append("upgrade test needs evidence (a run log or report link)")
    return out


def fast_track_problems(ft) -> list[str]:
    """Why a `fast_track` block does not waive the soak ([] = it does). DECISIONS #82 and #93: a release classified as
    fix or feature, with the reason recorded, skips the soak; it still needs the passed upgrade test. Same as the other repo."""
    if not isinstance(ft, dict):
        return ["fast_track must be an object"]
    out = []
    if ft.get("classification") not in FAST_TRACK_CLASSES:
        out.append(f"fast_track is only for {'/'.join(FAST_TRACK_CLASSES)} releases; anything else soaks {SOAK_HOURS}h")
    if not str(ft.get("reason", "")).strip():
        out.append("fast_track needs a reason")
    return out


def promoted(version: str | None, base: str | None = None, timeout: float = 10) -> bool:
    """True when the mirror carries a valid promotion record for <version> (Automatic installs nothing else)."""
    if not version or not VERSION.fullmatch(version):
        return False
    base = (base or os.environ.get("WIZARD_RELEASE_BASE") or RELEASE_BASE).rstrip("/")
    try:
        with urllib.request.urlopen(f"{base}/promotions/{version}.json", timeout=timeout) as r:
            rec = json.loads(r.read(65536).decode())
    except (OSError, ValueError):
        return False
    return not promotion_problems(rec, version)


def _key(v: str) -> tuple:
    return tuple((0, int(p), "") if p.isdigit() else (1, 0, p) for p in re.split(r"[.+-]", v))


ACTIVE = ("running", "needs_owner")   # states only a live runner may hold; anything else is final
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
PROC_STAT = Path("/proc/stat")


def boot_id(path: Path | None = None) -> str | None:
    try:
        return (path or BOOT_ID).read_text().strip() or None
    except OSError:
        return None


def _booted_at(path: Path | None = None) -> float | None:
    try:
        for line in (path or PROC_STAT).read_text().splitlines():
            if line.startswith("btime "):
                return float(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def _pid_alive(pid) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return True                   # unknown: never call a runner dead without evidence
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:           # e.g. the root runner behind an owner projection
        return True
    except OSError:
        return True
    return True


def _epoch(stamp) -> float | None:
    try:
        return float(calendar.timegm(time.strptime(str(stamp), "%Y-%m-%dT%H:%M:%SZ")))
    except (ValueError, OverflowError):
        return None


def _started_at(installer: dict) -> int | None:
    began = _epoch(installer.get("started_at"))
    return int(began) if began is not None else None


def _runner_gone(st: dict, boot: str | None, booted_at: float | None) -> str | None:
    """Why the runner that wrote this active status can no longer be running (None: it may still be)."""
    if st.get("boot_id") and boot and st["boot_id"] != boot:
        return "reboot"
    if not st.get("boot_id") and booted_at:   # a status from before boot ids were recorded
        began = _epoch(st.get("started_at")) or _epoch(st.get("updated_at"))
        if began is not None and began < booted_at:
            return "reboot"
    if not _pid_alive(st.get("pid")):
        return "runner exited"
    return None


def _read_status(path: Path) -> dict | None:
    try:
        st = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return st if isinstance(st, dict) else None


def install_state(home: Path | None = None, boot_path: Path | None = None, stat_path: Path | None = None) -> str | None:
    """The installer run's state (install-status.json, written by get.sh), healed after a reboot or a killed runner.

    A status left `running` (or `needs_owner`) whose runner is gone (the boot changed, or its pid is dead) and whose
    install.lock nobody holds becomes `interrupted`, and the stale install.lock is removed, so the Update button and
    the nightly Automatic check can start the update again instead of reporting "installing" forever. A runner that
    still holds the lock is always respected. Returns None when no installer run was recorded."""
    h = _home(home)
    path = h / "install-status.json"
    st = _read_status(path)
    if st is None:
        return None
    state = st.get("state")
    if state not in ACTIVE:
        return state if isinstance(state, str) else None
    why = _runner_gone(st, boot_id(boot_path), _booted_at(stat_path))
    if not why:
        return state
    lock = h / "install.lock"
    fds: list[int] = []
    try:
        import fcntl
        # get.sh's own order: install.start.lock (a start in flight) first, then install.lock (a live runner).
        for name in ("install.start.lock", "install.lock"):
            fds.append(os.open(h / name, os.O_RDWR | os.O_CREAT, 0o600))
            fcntl.flock(fds[-1], fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, ImportError):
        for fd in fds:
            os.close(fd)
        return state                                      # a start or a runner holds a lock: it is alive
    try:
        cur = _read_status(path)                          # re-read under the lock: a new run may have just begun
        if cur is None or cur.get("state") not in ACTIVE or _runner_gone(cur, boot_id(boot_path),
                                                                         _booted_at(stat_path)) is None:
            return (cur or {}).get("state")
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        cur.update({"state": "interrupted", "interrupted_step": cur.get("step"), "interrupted_reason": why,
                    "interrupted_at": stamp, "updated_at": stamp, "tailscale_login_url": None, "approval_url": None,
                    "message": "The update was interrupted (" + ("the box restarted" if why == "reboot"
                               else "the installer stopped") + ") before it finished. Retry it with Update now or by rerunning the install command."})
        try:
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(cur, indent=2) + "\n")
            os.chmod(tmp, 0o600)
            tmp.replace(path)
        except OSError:
            pass                                          # read-only status: still report it as interrupted
        try:
            lock.unlink()     # release the stale lock: we hold it and the start lock, so no runner can be opening it
        except OSError:
            pass
        return "interrupted"
    finally:
        for fd in reversed(fds):
            os.close(fd)


def by_host() -> bool:
    """The host starts this box's Automatic updates (HOST_UPDATES)."""
    return HOST_UPDATES.exists()


# Updates wait only for work they would stop (impact × running work: status `impact`, `waiting_for`, `when_idle`;
# Update now answers `waiting`; Automatic skips while it would stop something). On for every box since #696 (the
# `wizard/os-update-waits` switch is gone). A host-run box (Wizard for Mac, HOST_UPDATES) decides from `waiting_for`
# before it stops the box for its disk copy.


HOST_REQUEST = "host-update-request.json"
# Automatic on a host-run box: the host announces the update 5 minutes ahead (host_headsup, written by the host
# through wizard-ctl); "Not tonight" from any of the owner's devices leaves host-update-postpone.json, which the host
# reads and honours until the next night, on every channel (For testers too since wizard-os#1672).
HOST_HEADSUP = "host-update-headsup.json"
HOST_POSTPONE = "host-update-postpone.json"
# The host's progress and result for the update it runs (written by the host through wizard-ctl update-phase), so
# every device shows the same "Updating WizardOS" and how it ended: {id, phase, target, result, reason, at}.
HOST_PHASE = "host-update-phase.json"
HOST_PHASES = ("stopping", "updating", "verifying", "restoring", "done")
HOST_RESULTS = ("ok", "restored", "failed", "skipped")


def host_update(home: Path | None = None) -> dict | None:
    """The host's last update: in progress (phase) or finished (result). An unfinished one older than 3 hours, or a
    finished one older than a day, is not news."""
    doc = _read_status(_home(home) / HOST_PHASE)
    if not doc or doc.get("phase") not in HOST_PHASES or not isinstance(doc.get("at"), (int, float)) \
            or not isinstance(doc.get("id"), str) or not isinstance(doc.get("target"), str):
        return None
    if doc.get("result") not in (None, *HOST_RESULTS):
        return None
    age = time.time() - doc["at"]
    if age > (86400 if doc["phase"] == "done" else 3 * 3600):
        return None
    return {k: doc.get(k) for k in ("id", "phase", "target", "result", "reason", "at")}


def host_headsup(home: Path | None = None) -> dict | None:
    """{"target", "at"}: Automatic installs `target` at epoch `at` unless the owner says Not tonight."""
    doc = _read_status(_home(home) / HOST_HEADSUP)
    if not doc or not isinstance(doc.get("at"), (int, float)) or doc["at"] < time.time() - 15 * 60:
        return None   # a heads-up the host never cleared (it stopped) is not news
    return doc


def postpone_host(home: Path | None = None) -> dict:
    """Not tonight: the owner's answer to the heads-up. The host skips the rest of tonight (every channel)."""
    h = _home(home)
    doc = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "target": (host_headsup(h) or {}).get("target")}
    h.mkdir(parents=True, exist_ok=True)
    tmp = h / (HOST_POSTPONE + ".tmp")
    tmp.write_text(json.dumps(doc) + "\n")
    os.replace(tmp, h / HOST_POSTPONE)
    (h / HOST_HEADSUP).unlink(missing_ok=True)
    return {**status(h), "postponed": doc,
            "note": "Not tonight. WizardOS tries again tomorrow night; Install in Settings updates any time."}


# An Update now the host hasn't taken this long after it was asked (it picks one up within a minute when it can; a
# Wizard.app upgrade or a stopped VM can block it) has expired: it no longer reads as pending, so no device keeps
# showing "Updating" and holding its sends. The Mac drops it the same way (try-wizard Host/OSUpdates.swift
# requestTTL). "Update when they finish" (when_idle) waits by design and never expires here.
HOST_REQUEST_TTL = 15 * 60


def _request_age(doc: dict, now: float) -> float | None:
    try:
        return now - calendar.timegm(time.strptime(str(doc.get("requested_at")), "%Y-%m-%dT%H:%M:%SZ"))
    except (TypeError, ValueError):
        return None


FOLLOW_MAIN = "follow-main.json"
FOLLOW_MAIN_FRESH = 3 * 86400     # a follow-main job that hasn't reported in for 3 days no longer counts


def follows_main(home: Path | None = None, now: float | None = None) -> dict | None:
    """{ref, at} when an unpinned box's follow-main job reported in recently (FOLLOW_MAIN), else None.
    Only a box with no installed release can follow main: a pinned box always answers None."""
    if installed(home) is not None:
        return None
    doc = _read_status(_home(home) / FOLLOW_MAIN) or {}
    at = doc.get("at")
    if isinstance(at, str):
        try:
            at = datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    if isinstance(at, bool) or not isinstance(at, (int, float)) or not math.isfinite(at):
        return None
    age = (time.time() if now is None else now) - at
    if age > FOLLOW_MAIN_FRESH or age < -3600:
        return None
    ref = doc.get("ref")
    return {"ref": ref if isinstance(ref, str) and ref else "main", "at": int(at)}


def host_pending(home: Path | None = None, now: float | None = None) -> dict | None:
    """The owner's Update now, waiting for the host to copy the disk and start it (request_host_apply)."""
    doc = _read_status(_home(home) / HOST_REQUEST)
    if isinstance(doc, dict) and not doc.get("when_idle"):
        age = _request_age(doc, time.time() if now is None else now)
        if age is not None and age > HOST_REQUEST_TTL:
            return None
    return doc


def when_idle_fn(home):     # request_host_apply's `when_idle` argument shadows when_idle()
    return when_idle(home)


def request_host_apply(home: Path | None = None, base: str | None = None, anyway: bool = False,
                       when_idle: bool = False) -> dict:
    """Update now on a host-run box (Settings, from any of the owner's devices): ask the host to start the update
    after its disk copy instead of starting it here. The host picks the request up within a minute and runs
    `wam updates --apply`, which consumes it."""
    st = status(home, base, fresh=True)
    if st["installing"] or not st["update_available"] or st["unpinned"]:
        return {**st, "started": False}
    if st["waiting_for"] and not anyway:
        if not when_idle:     # the interface names them and offers "Update when they finish" / "Update anyway"
            return {**st, "started": False, "waiting": True}
        doc = _when_idle_doc(st["latest"])
        _write_doc(_home(home) / HOST_REQUEST, doc)
        return {**st, "started": False, "host_pending": doc, "when_idle": when_idle_fn(home),
                "note": "WizardOS updates as soon as Wizard has finished."}
    doc = {"target": st["latest"], "requested_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    _write_doc(_home(home) / HOST_REQUEST, doc)
    return {**st, "started": False, "host_pending": doc,
            "note": "Your Mac saves a copy of WizardOS first, then starts the update. Wizard restarts once."}


def installing(home: Path | None = None) -> bool:
    """An installer run (e.g. an update just started) is still going; a run cut short by a reboot is not."""
    return install_state(home) == "running"


def _retry_target(home: Path | None, run: str | None, have: str | None) -> str | None:
    """The validated release this interrupted run was installing, including pre-fix boxes whose receipt was deleted.

    A developer's explicit unpinned receipt always wins over old release-pins.json. These pins are only a retry
    hint; get.sh fetches and validates the named release again before installing anything.
    """
    h = _home(home)
    receipt = _read_status(h / "release.json") or {}
    if receipt.get("status") == "unpinned" or run in ACTIVE:
        return None
    # A completed but failed read-back records the attempted release, not an
    # installed version. Keep its Update button usable, including offline and
    # same-release repair. Like an interrupted target, get.sh validates it anew.
    if run != "interrupted" and receipt.get("status") in ("install-failed", "mismatch"):
        target = receipt.get("release")
        return target if isinstance(target, str) and VERSION.fullmatch(target) else None
    if run not in ("interrupted", "failed"):
        return None
    pins = _read_status(h / "release-pins.json") or {}
    target = pins.get("version")
    if not isinstance(target, str) or not VERSION.fullmatch(target):
        return None
    components = pins.get("components")
    wam = components.get("wizard-app-manager") if isinstance(components, dict) else None
    commit = wam.get("commit") if isinstance(wam, dict) else None
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        return None
    floor = have or receipt.get("release")
    if not isinstance(floor, str) or not VERSION.fullmatch(floor):
        floor = None
    return target if floor is None or _key(target) >= _key(floor) else None


def status(home: Path | None = None, base: str | None = None, fresh: bool = False) -> dict:
    """`latest` is what Update moves this box to (its channel's release); `stable` is the promoted release.
    Automatic installs the channel's release too (auto_target): stable on stable, the newest Latest on latest."""
    from . import hermes_behind, hermes_promotion, tailscale_health
    run = install_state(home)
    chan = channel(home)
    off = mode(home) == "off"   # Off never checks by itself: only Check for updates (fresh) reads the pointers
    have, want = installed(home), latest(base, fresh=fresh, chan=chan, cached=off)
    stable = want if chan == "stable" else latest(base, chan="stable", cached=off)
    retry = _retry_target(home, run, have)
    # A failed/interrupted target is retried only while the channel has nothing newer: a fixed newer
    # release supersedes it (otherwise a bad release could never be replaced on this box).
    superseded = bool(retry and want and _key(want) > _key(retry))
    want = want if superseded or not retry else retry
    unpinned = have is None and retry is None
    newer = bool(want) and have is not None and _key(want) > _key(have)
    receipt = _read_status(_home(home) / "release.json") or {}
    failed = run == "failed" or receipt.get("status") in ("install-failed", "mismatch")
    installer = _read_status(_home(home) / "install-status.json") or {}
    reason = receipt.get("status")
    if run == "failed":
        reason = (installer.get("failure_reason") or installer.get("message")
                  or f"Installer failed (exit {installer.get('exit_code', 'unknown')}).")
    quick = _quick_now(home, installer, run) if run == "running" else \
        bool(newer and not failed and retry is None and _quick(home, want, base))
    return {"mode": mode(home), "chosen": _choice(home) is not None, "channel": chan, "installed": have,
            "latest": want, "stable": stable,
            "update_available": newer or retry is not None, "unpinned": unpinned, "checked": want is not None,
            # An unpinned box that something keeps on main reported in recently (FOLLOW_MAIN), else None.
            "follows_main": follows_main(home) if unpinned else None,
            "installing": run == "running",
            # When the running install began (epoch seconds, from install-status.json; None when not installing), so
            # every device's "WizardOS is updating" clock counts from the same start (wizard-ux#2956).
            "started_at": _started_at(installer) if run == "running" else None,
            # Health is independent of whether a release pointer is reachable/newer (wizard-os#90).
            "interrupted": run == "interrupted",
            "failed": failed, "failure_reason": reason if failed else None,
            "retry_target": retry, "superseded": superseded,
            # When Automatic installs here: "tonight" (overnight in the owner's time, every channel, wizard-os#1672)
            # or "host" (the Mac starts it). Settings words its line from this.
            "auto_installs": "host" if by_host() else "tonight",
            # The overnight window in the owner's time, and the Ask me answers that still stand (wizard-os#1672):
            # {from, to, zone, zone_source, quiet_minutes, check_minutes, tonight, skip, asked_today}.
            "night": night_status(home),
            # Ask me's prompt (wizard-os#1672): show it, for the newest release, at most once a day; never on
            # Automatic or Off, never after Tonight or Skip of this release, never twice in one day.
            "prompt": prompt_status(home, want, newer and not failed and run != "running"),
            # The host starts Automatic updates (Wizard for Mac, after its disk copy), not this box's own timer.
            "by_host": by_host(), "host_pending": host_pending(home), "host_headsup": host_headsup(home),
            # How the last install read back: "pinned" (exactly the release) or "drift" (installed, but something
            # isn't the release's, e.g. an image that couldn't be pulled). A host that verifies its update needs it.
            "receipt": receipt_status(home),
            "host_update": host_update(home),
            # Update swaps only the shell image (about 2 minutes), or this run is doing that now.
            "quick": quick,
            # Updates wait for running work (always since #696; kept for shells that read it).
            "waits_for_work": True,
            # The WizardOS restart of Hermes is waiting for the agent's running work (drain_started_at and
            # drain_deadline_at: epoch seconds, from the restart's own wait budget; null when unknown).
            **agent_drain(home),
            # What the next release touches and what applying it here stops (decides what an update waits for).
            "impact": (imp := _box_impact(hermes_promotion.widen(home, impact_of(have, want, base, quick), want, base))
                       if newer or retry is not None else None),
            # What applying it now would cut off: the owner sees these names before Update now / a heads-up.
            "waiting_for": (waiting := _waiting_for(home, imp)),
            # That check has had no answer for hours, so updates are stuck on it: {since, what, why}, else None.
            "check_stuck": _check_stuck(home, waiting),
            # "Update when they finish": the waiting request, and whether its 6 hours are up (ask the owner again).
            "when_idle": when_idle(home),
            # The shell reads behind / move_to / can_update here (wizard-os#1485).
            "hermes": hermes_behind.status(home, base),
            # The box's Tailscale against the minimum safe version, in plain words with the one fix (#1757).
            "tailscale": tailscale_health.cached_status(base, fetch=not off),
            # Signed releases (#565): the release file's signature state and the last update's check (warn-only).
            "signature": _signature_status(home, want, base)}


# Check for updates (wizard-os#1111): the owner's tap in Settings reads the channel pointers again instead of the
# ~10 minute cache. At most one fresh read per CHECK_SECONDS per release base, so repeated taps stay cheap.
CHECK_SECONDS = 15
_checked: dict[str, float] = {}


def check(home: Path | None = None, base: str | None = None, now=time.monotonic) -> dict:
    """`status()` with the channel pointers read fresh, plus `checked_at` (epoch seconds). What
    `POST _updates {"action": "check"}` answers. Never installs anything."""
    key = (base or os.environ.get("WIZARD_RELEASE_BASE") or RELEASE_BASE).rstrip("/")
    last = _checked.get(key)
    fresh = last is None or now() - last >= CHECK_SECONDS
    if fresh:
        _checked[key] = now()
    return {**status(home, base, fresh=fresh), "checked_at": int(time.time())}


def _signature_status(home: Path | None, want: str | None, base: str | None) -> dict | None:
    from . import release_sig
    if release_sig.OLD_SETTING in _settings(home):   # the removed switch's stored value (#565): forget it
        try:
            _save(home)
        except OSError:
            pass
    return release_sig.status(home, want if want and VERSION.fullmatch(want) else None, base)


def host_backup_stops_box() -> bool:
    """True while the host's disk copy shuts this box down (every update then stops everything). A host that copies
    the disk live (freeze + pause, seconds) writes `live-backup` into the marker."""
    try:
        return "live-backup" not in HOST_UPDATES.read_text()
    except OSError:
        return True


def _box_impact(imp: dict | None) -> dict | None:
    if imp and by_host() and host_backup_stops_box():
        return {**imp, "interrupts": "os", "note": "the Mac's disk copy restarts WizardOS"}
    return imp


WHEN_IDLE = "update-when-idle.json"
WHEN_IDLE_SECONDS = 6 * 3600
WHEN_IDLE_UNIT = "wizard-update-when-idle"


def when_idle(home: Path | None = None, now: float | None = None) -> dict | None:
    """The owner's "Update when they finish" (this box's request, or the host request on a Mac's VM). `asked`: its
    6 hours are up and the owner hasn't said "stop reminding me", so the interface asks again."""
    h = _home(home)
    doc = _read_status(h / WHEN_IDLE)
    if not doc:
        req = host_pending(home)
        doc = req if isinstance(req, dict) and req.get("when_idle") else None
    if not isinstance(doc, dict):
        return None
    now = time.time() if now is None else now
    try:
        due = float(doc.get("ask_at") or 0)
    except (TypeError, ValueError):
        due = 0
    return {**doc, "asked": bool(due and now >= due and not doc.get("quiet"))}


def _write_doc(path: Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc) + "\n")
    os.replace(tmp, path)


def _when_idle_doc(target: str) -> dict:
    now = time.time()
    return {"target": target, "when_idle": True, "requested_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            "ask_at": now + WHEN_IDLE_SECONDS, "quiet": False}


def _run_env(home: Path | None, base: str | None) -> dict:
    """What a detached `wam updates` run needs to check the same box and release feed as this one."""
    return {k: v for k, v in (("WIZARD_OS_HOME", str(home) if home else os.environ.get("WIZARD_OS_HOME")),
                              ("WIZARD_RELEASE_BASE", base or os.environ.get("WIZARD_RELEASE_BASE")),
                              ("PATH", os.environ.get("PATH"))) if v}


def request_when_idle(home: Path | None, target: str, runner=subprocess.run, base: str | None = None) -> dict:
    """Linux box: remember the request and poll every minute (a transient user timer) until nothing the update
    would stop is running. The timer's run gets this run's WIZARD_OS_HOME / WIZARD_RELEASE_BASE (as _start_quick)."""
    doc = _when_idle_doc(target)
    _write_doc(_home(home) / WHEN_IDLE, doc)
    wam = shutil.which("wam") or str(Path.home() / ".local/bin/wam")
    runner(["systemctl", "--user", "stop", f"{WHEN_IDLE_UNIT}.timer", f"{WHEN_IDLE_UNIT}.service"],
           capture_output=True, text=True, timeout=30)
    runner(["systemd-run", "--user", "--quiet", f"--unit={WHEN_IDLE_UNIT}", "--on-active=60", "--on-unit-active=60",
            *(f"--setenv={k}={v}" for k, v in _run_env(home, base).items()),
            wam, "updates", "--when-idle-tick"], capture_output=True, text=True, timeout=30)
    return {"when_idle": when_idle(home), "note": "WizardOS updates as soon as Wizard has finished."}


def when_idle_answer(home: Path | None, answer: str, runner=subprocess.run) -> dict:
    """The owner's answer when asked again: "cancel" drops the waiting update (it stays ready in Settings),
    "quiet" keeps waiting without asking again. ("Update now" is apply(anyway=True).)"""
    h = _home(home)
    paths = [h / WHEN_IDLE] + ([h / HOST_REQUEST] if (host_pending(home) or {}).get("when_idle") else [])
    for path in paths:
        doc = _read_status(path)
        if not isinstance(doc, dict):
            continue
        if answer == "cancel":
            path.unlink(missing_ok=True)
        else:
            _write_doc(path, {**doc, "quiet": True})
    if answer == "cancel":
        _stop_when_idle_timer(runner)
    return status(home)


def _stop_when_idle_timer(runner=subprocess.run) -> None:
    try:
        runner(["systemctl", "--user", "stop", f"{WHEN_IDLE_UNIT}.timer"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pass


def when_idle_tick(home: Path | None = None, base: str | None = None, runner=subprocess.run) -> dict:
    """One poll of a Linux box's "Update when they finish": start the update once nothing it would stop runs."""
    req = when_idle(home)
    if not req:
        _stop_when_idle_timer(runner)
        return {"started": False, "note": "no waiting update"}
    st = status(home, base, fresh=True)
    if not st["update_available"]:
        (_home(home) / WHEN_IDLE).unlink(missing_ok=True)
        _stop_when_idle_timer(runner)
        return {**st, "started": False}
    if st["waiting_for"]:
        return {**st, "started": False, "skipped": "busy"}
    res = apply(home, base, runner, anyway=True)
    if res.get("started"):
        _stop_when_idle_timer(runner)
    return res


RESTART_LOG = "hermes-restart.log"
# The restart log, written only by the installer's Hermes restart job (install.sh / get.sh hermes_restart_job):
# the job's own timestamp before each attempt, then what `hermes gateway restart` prints (unbuffered): the wait it
# announces before it drains the gateway, and how that ends.
_ATTEMPT = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ) restarting the Hermes gateway for WizardOS")
_DRAIN_START = re.compile(r"restarting gracefully \(PID \d+\) — waiting up to (\d+)s for in-flight turns")
_DRAIN_END = re.compile(r"service process started \(PID|service restarted \(PID|Graceful restart did not complete")
DRAIN_FRESH = 120   # the gateway rewrites its draining state every 30 s; older than this is a stale file


def _gateway_draining(home: Path | None, now: float) -> bool:
    """Hermes says it is draining for a restart (gateway_state.json, refreshed every 30 s while it waits)."""
    from datetime import datetime
    from . import work
    st = work.gateway_state(home, now)
    if not isinstance(st, dict) or st.get("gateway_state") != "draining" or st.get("restart_requested") is not True:
        return False
    try:
        at = datetime.fromisoformat(str(st.get("updated_at")).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return False
    return now - at <= DRAIN_FRESH


def _restart_wait(home: Path | None, now: float) -> tuple[float, float] | None:
    """(started, deadline) of the installer's Hermes restart that is still waiting, from the restart log: the job's
    timestamp for the attempt plus the wait budget that attempt's `hermes gateway restart` announced (Hermes forces
    the restart once it runs out). None when the last attempt has ended, has no timestamp (a job from before this),
    is past its own deadline, or the log can't be read."""
    from datetime import datetime, timezone
    path = _home(home) / RESTART_LOG
    try:
        with path.open("rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - 65536))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    stamp = wait = None
    for line in lines:
        if m := _ATTEMPT.match(line):
            stamp, wait = m.group(1), None
        elif m := _DRAIN_START.search(line):
            wait = (stamp, int(m.group(1))) if stamp else None
        elif _DRAIN_END.search(line):
            stamp = wait = None
    if wait is None:
        return None
    started = datetime.strptime(wait[0], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    deadline = started + wait[1]
    if now > deadline + DRAIN_FRESH:
        return None
    return started, deadline


def agent_drain(home: Path | None = None, now: float | None = None) -> dict:
    """Whether the update's Hermes restart is waiting for the agent to finish (Hermes says it is draining and the
    installer's restart is the one waiting), when that wait began and when the restart goes ahead at the latest.

    Times come only from the restart's own output; without it `draining` is still reported, with null times."""
    now = time.time() if now is None else now
    off = {"draining": False, "drain_started_at": None, "drain_deadline_at": None}
    try:
        if not _gateway_draining(home, now):
            return off
        wait = _restart_wait(home, now)
        if wait is None and install_state(home) != "running":
            return off   # a drain this update didn't ask for (e.g. the owner restarted Hermes)
    except Exception:   # noqa: BLE001 - a status read must never fail because of this hint
        return off
    started, deadline = wait or (None, None)
    return {"draining": True, "drain_started_at": int(started) if started else None,
            "drain_deadline_at": int(deadline) if deadline else None}


def _waiting_for(home: Path | None, imp: dict | None) -> list[dict]:
    if not imp:
        return []
    from . import work
    try:
        return work.blocking(work.inventory(home), imp.get("interrupts"))
    except Exception as e:   # noqa: BLE001 - a broken probe must never read as "nothing running"
        return [{"kind": "unknown", "name": "Couldn't check what is running", "source": "work",
                 "stops_at": "hermes", "since": None, "why": str(e)[:200]}]


CHECK_STUCK = "work-check.json"
CHECK_STUCK_SECONDS = 2 * 3600
CHECK_STUCK_EVERY = 10 * 60     # failed checks closer together than this count as one
CHECK_STUCK_COUNT = 3


def _check_stuck(home: Path | None, waiting: list[dict], now: float | None = None) -> dict | None:
    """Whether updates wait because what is running can't be read (an `unknown` item), and have for hours: Settings
    then tells the owner why nothing installs. The first failure and the number of failures since are kept in
    CHECK_STUCK; one check that answers clears it."""
    now = time.time() if now is None else now
    path = _home(home) / CHECK_STUCK
    unread = [w for w in waiting if w.get("kind") == "unknown"]
    try:
        if not unread:
            path.unlink(missing_ok=True)
            return None
        old = _read_status(path) or {}
        since, last, count = (old.get(k) for k in ("since", "last", "count"))
        if not all(isinstance(v, (int, float)) for v in (since, last, count)) or not since <= last <= now:
            since, last, count = now, 0, 0
        if now - last >= CHECK_STUCK_EVERY:
            last, count = now, count + 1
            _write_doc(path, {"since": since, "last": last, "count": count})
    except OSError:
        return None
    if now - since < CHECK_STUCK_SECONDS or count < CHECK_STUCK_COUNT:
        return None
    return {"since": int(since), "what": str(unread[0].get("name") or ""), "why": str(unread[0].get("why") or "")}


def impact_of(have: str | None, want: str | None, base: str | None, quick: bool = False) -> dict:
    """update_impact.summary of moving `have` → `want`; a release file that can't be read counts as touching
    everything up to Hermes (never as nothing)."""
    from . import quick_update, update_impact
    a = quick_update.release_doc(have, base) if have else None
    b = quick_update.release_doc(want, base) if want else None
    if not a or not b:
        return {"impact": "hermes", "interrupts": "hermes", "parts": ["?"], "reload": True}
    return update_impact.summary(a[0], b[0], "quick" if quick else "installer")


def _quick(home: Path | None, want: str | None, base: str | None) -> bool:
    from . import quick_update
    try:
        return quick_update.plan(home, want, base)["quick"]
    except Exception:   # noqa: BLE001 - the check only decides the wording and the path; the installer is the default
        return False


def _quick_now(home: Path | None, installer: dict, run: str | None) -> bool:
    return run == "running" and installer.get("quick") is True


def _timer_files(unit_dir: Path, wam: str) -> dict[Path, str]:
    return {
        unit_dir / f"{UNIT}.service": (
            "[Unit]\nDescription=WizardOS automatic update (owner setting: Automatic)\n\n"
            "[Service]\nType=oneshot\nEnvironment=PATH=%h/.local/bin:%h/bin:/usr/local/bin:/usr/bin:/bin\n"
            # the installer's detached runner must outlive this oneshot when systemd-run is unavailable
            f"KillMode=process\nExecStart={wam} updates --apply-if-auto\n"),
        unit_dir / f"{UNIT}.timer": (
            "[Unit]\nDescription=Nightly WizardOS update check\n\n"
            "[Timer]\nOnCalendar=*-*-* 03:30\nRandomizedDelaySec=1h\nPersistent=true\n\n"
            "[Install]\nWantedBy=timers.target\n"),
    }


def _systemctl(enabled: bool):
    if not enabled:
        return lambda *a: None
    return lambda *a: subprocess.run(["systemctl", "--user", *a], capture_output=True, timeout=60)


def _tester_timer_files(unit_dir: Path, wam: str) -> dict[Path, str]:
    return {
        unit_dir / f"{TESTER_UNIT}.service": (
            "[Unit]\nDescription=WizardOS automatic update for testers (owner setting: Automatic, For testers)\n\n"
            "[Service]\nType=oneshot\nEnvironment=PATH=%h/.local/bin:%h/bin:/usr/local/bin:/usr/bin:/bin\n"
            # the installer's detached runner must outlive this oneshot when systemd-run is unavailable
            f"KillMode=process\nExecStart={wam} updates --tester-tick\n"),
        unit_dir / f"{TESTER_UNIT}.timer": (
            # Twice an hour, at most 10 minutes late: a new Latest release reaches an idle tester box within the
            # hour (at most ~40 minutes), else right after the work it would stop has finished (#1247).
            "[Unit]\nDescription=WizardOS update check for testers (every 30 minutes)\n\n"
            "[Timer]\nOnCalendar=*-*-* *:05,35\nRandomizedDelaySec=10m\nPersistent=true\n\n"
            "[Install]\nWantedBy=timers.target\n"),
    }


def ensure_tester_timer(home: Path | None = None, unit_dir: Path | None = None, systemctl: bool = True) -> dict:
    """Remove the retired half-hourly For testers timer (#1247) wherever it is still installed (wizard-os#1672)."""
    ud = unit_dir or Path.home() / ".config/systemd/user"
    _units(ud, _tester_timer_files(ud, str(Path.home() / ".local/bin/wam")), False, TESTER_UNIT, _systemctl(systemctl))
    return {"testers_timer": False}


def _night_hold(home: Path) -> str | None:
    """Why the overnight tick must not start an update now (the same holds the nightly run checks), else None."""
    from . import maintain
    try:
        if maintain.restore_paused(home):
            return "the restored copy stays paused until the owner activates it"
        if maintain._load(maintain._dir(home) / "reboot.json").get("state") in ("intent", "scheduled"):
            return "a reboot is pending"
        with maintain._lease(home):   # the nightly maintenance run, a Hermes or app update, or an install is busy
            pass
    except BlockingIOError:
        return "maintenance, an app update or an install is running"
    except OSError as exc:
        return f"could not check maintenance: {exc}"[:200]
    return None


def tester_tick(home: Path | None = None, base: str | None = None, runner=subprocess.run, unit_dir: Path | None = None,
                systemctl: bool = True) -> dict:
    """A retired For testers timer that fired before the installer removed it: remove it, install nothing (#1672)."""
    h = _home(home)
    return {"mode": mode(h), "channel": channel(h), "started": False, "skipped": "not-testers",
            **ensure_tester_timer(h, unit_dir, systemctl)}


# ---- Overnight, in the owner's time (wizard-os#1672) ----
# Automatic means the same on every channel, For testers included: the box checks every 30 minutes between NIGHT_FROM
# and NIGHT_TO (1-5 a.m.) in the owner's own timezone, and installs the newest release only when Wizard is quiet:
# no chat reply, helper, scheduled job or background command running, AND no message or use of Wizard for
# QUIET_MINUTES (a reply that just finished while the owner still reads it is not quiet). Not quiet: it tries again
# 30 minutes later; no quiet check all night: it waits for the next night. Ask me installs nothing by itself, except
# the night the owner tapped Tonight (the same rules, that one night). Its prompt offers Install now, Tonight and
# Skip, at most once a day and always for the newest release; Skip skips that release, the next one asks again.
# Off never checks or asks. The owner's timezone: settings.json clock.timezone (set at setup), else the one a device
# sent, else the box clock.


def _zone(name):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name) if isinstance(name, str) and 0 < len(name) <= 64 else None
    except Exception:  # noqa: BLE001 - an unknown or malformed name is no zone
        return None


def owner_zone(home: Path | None = None) -> tuple[str, str]:
    """(zone name, where it came from: "owner" | "device" | "box")."""
    from . import owner_clock
    h = _home(home)
    if found := owner_clock.saved(h):   # what the whole Wizard uses, from the Service's own settings (wizard-os#1948)
        return found
    try:
        z = ((json.loads((h / "settings.json").read_text()).get("clock") or {}).get("timezone"))
    except (OSError, ValueError, AttributeError):
        z = None
    if _zone(z):
        return z, "owner"
    z = _settings(h).get("timezone")
    if _zone(z):
        return z, "device"
    return str(datetime.now().astimezone().tzname() or "UTC"), "box"


def _local(home: Path | None, now: float | None) -> datetime:
    name, source = owner_zone(home)
    t = time.time() if now is None else now
    return datetime.fromtimestamp(t, _zone(name)) if source != "box" else datetime.fromtimestamp(t).astimezone()


def _night_of(local: datetime) -> str:
    """The night a moment belongs to: the date of the coming (or current) NIGHT_FROM-NIGHT_TO window."""
    from datetime import timedelta
    return (local.date() if local.hour < NIGHT_TO else local.date() + timedelta(days=1)).isoformat()


def in_night(home: Path | None = None, now: float | None = None) -> bool:
    return NIGHT_FROM <= _local(home, now).hour < NIGHT_TO


def _answer(home: Path | None, key: str, now: float | None) -> bool:
    """Tonight still stands: it was given for the night that is coming (or running) now."""
    a = _settings(home).get(key)
    return isinstance(a, dict) and a.get("night") == _night_of(_local(home, now))


def _skipped(home: Path | None) -> str | None:
    v = _settings(home).get("skip")
    v = v.get("version") if isinstance(v, dict) else None
    return v if isinstance(v, str) and VERSION.fullmatch(v) else None


def _asked_today(home: Path | None, now: float | None) -> bool:
    """The owner answered the prompt (Install now, Tonight or Skip) earlier on his own local day: no second prompt."""
    a = _settings(home).get("asked")
    return isinstance(a, dict) and a.get("day") == _local(home, now).date().isoformat()


def night_status(home: Path | None = None, now: float | None = None) -> dict:
    zone, source = owner_zone(home)
    asked = _asked_today(home, now)
    return {"from": NIGHT_FROM, "to": NIGHT_TO, "zone": zone, "zone_source": source, "quiet_minutes": QUIET_MINUTES,
            "check_minutes": 30, "tonight": mode(home) == "ask" and _answer(home, "tonight", now),
            "skip": _skipped(home), "asked_today": asked,
            "later": asked}   # shells from before Skip read `later` as "no prompt today"


def prompt_status(home: Path | None, version: str | None, available: bool, now: float | None = None) -> dict:
    """Whether Ask me shows its Install now / Tonight / Skip prompt now, and for which (the newest) release."""
    show = bool(available and version and mode(home) == "ask" and not _answer(home, "tonight", now)
                and _skipped(home) != version and not _asked_today(home, now))
    return {"show": show, "version": version if available else None}


def answer(what: str, home: Path | None = None, now: float | None = None, version: str | None = None) -> dict:
    """The Ask me prompt's answer: Tonight (install overnight, the newest release then), Skip (this release; the
    next one asks again) or Install now (`apply`, recorded only so the day's prompt is used up). Each one uses up
    today's prompt. `later` (older shells) is Skip."""
    what = "skip" if what == "later" else what
    if what not in ("tonight", "skip", "apply"):
        raise ValueError("answer is tonight, skip or apply")
    t = time.time() if now is None else now
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
    changes: dict = {"asked": {"day": _local(home, t).date().isoformat(), "at": at}}
    if what == "tonight":
        changes["tonight"] = {"night": _night_of(_local(home, t)), "at": at}
    elif what == "skip":
        v = version if isinstance(version, str) and VERSION.fullmatch(version) else None
        v = v or (status(home).get("latest"))
        if v:
            changes["skip"] = {"version": v, "at": at}
    _save(home, **changes)
    return {"answer": what, "night": night_status(home, t)}


def set_timezone(zone: str, home: Path | None = None) -> dict:
    """A device's own timezone, used only while settings.json has no owner timezone."""
    if not _zone(zone):
        raise ValueError("unknown timezone")
    if _settings(home).get("timezone") != zone:
        _save(home, timezone=zone)
    return {"night": night_status(home)}


def last_activity(home: Path) -> float | None:
    """When Wizard was last used or worked (epoch seconds): the newest of a chat write (Hermes state.db and its
    write-ahead log: every message, reply and scheduled job), an app the owner opened (owner-activity, WAM owner
    edge) and the last overnight check that found something running (night.json busy_at). None: no sign at all."""
    from . import work
    wrote = work.last_write(home)
    stamps = [float(wrote)] if isinstance(wrote, (int, float)) else []
    files = []
    try:
        files = [p for p in (home / "owner-activity").iterdir() if p.is_file()]
    except OSError:
        pass
    for f in files:
        try:
            stamps.append(f.stat().st_mtime)
        except OSError:
            pass
    v = (_read_status(home / "night.json") or {}).get("busy_at")
    if isinstance(v, (int, float)):
        stamps.append(float(v))
    return max(stamps) if stamps else None


def _busy_at(home: Path, t: float) -> None:
    try:
        (home / "night.json").write_text(json.dumps({"busy_at": t}) + "\n")
    except OSError:
        pass


def night_tick(home: Path | None = None, base: str | None = None, runner=subprocess.run, now: float | None = None,
               is_busy=None) -> dict:
    """The NIGHT_UNIT timer (every 30 minutes): start the overnight install when it is due, else nothing."""
    h = _home(home)
    t = time.time() if now is None else now
    m = mode(h)
    out = {"mode": m, "channel": channel(h), "started": False}
    if by_host():
        return {**out, "skipped": "host"}     # the Mac starts its own updates after its disk copy
    if m == "off":
        return {**out, "skipped": "off"}
    if m != "auto" and not _answer(h, "tonight", t):
        return {**out, "skipped": "ask"}
    if not in_night(h, t):
        return {**out, "skipped": "not-night"}
    hold = _night_hold(h)
    if hold:
        return {**out, "skipped": "deferred", "note": f"{hold}; trying again in 30 minutes"}
    if (is_busy or (lambda: busy(service_origin(h))))():
        _busy_at(h, t)
        return {**out, "skipped": "busy", "note": "Wizard is working; trying again in 30 minutes"}
    last = last_activity(h)
    if last is not None and t - last < QUIET_MINUTES * 60:
        return {**out, "skipped": "quiet-wait", "last_activity": int(last),
                "note": f"Wizard was used or working in the last {QUIET_MINUTES} minutes; trying again in 30 minutes"}
    res = apply_if_auto(h, base, runner, approved=m != "auto")   # still waits for work this release would stop
    if res.get("skipped") == "busy":
        _busy_at(h, t)
    return res


def _night_timer_files(unit_dir: Path, wam: str) -> dict[Path, str]:
    return {
        unit_dir / f"{NIGHT_UNIT}.service": (
            "[Unit]\nDescription=WizardOS overnight update (Automatic, or Tonight on Ask me)\n\n"
            "[Service]\nType=oneshot\nEnvironment=PATH=%h/.local/bin:%h/bin:/usr/local/bin:/usr/bin:/bin\n"
            # the installer's detached runner must outlive this oneshot when systemd-run is unavailable
            f"KillMode=process\nExecStart={wam} updates --night-tick\n"),
        unit_dir / f"{NIGHT_UNIT}.timer": (
            # Every 30 minutes; night_tick does nothing outside the owner's 1-5 a.m. (it reads only local files then).
            "[Unit]\nDescription=WizardOS overnight update check (every 30 minutes)\n\n"
            "[Timer]\nOnCalendar=*-*-* *:00/30\nRandomizedDelaySec=1m\nPersistent=false\n\n"
            "[Install]\nWantedBy=timers.target\n"),
    }


def _units(ud: Path, files: dict, want: bool, unit: str, run) -> bool:
    """Make one timer's unit files match `want`; True when it is installed."""
    if want:
        ud.mkdir(parents=True, exist_ok=True)
        changed = False
        for p, text in files.items():
            if not p.exists() or p.read_text() != text:
                p.write_text(text)
                changed = True
        if changed:
            run("daemon-reload")
        run("enable", "--now", f"{unit}.timer")
        return True
    if any(p.exists() for p in files):
        run("disable", "--now", f"{unit}.timer")
        for p in files:
            p.unlink(missing_ok=True)
        run("daemon-reload")
    return False


def ensure_timer(home: Path | None = None, unit_dir: Path | None = None, systemctl: bool = True) -> dict:
    """The overnight timer (NIGHT_UNIT) on every box whose own App Manager starts updates; it acts only on Automatic
    or a Tonight answer, so Ask me keeps it too. The old 03:30 and For testers timers are removed (wizard-os#1672).

    Never writes updates.json, so a box whose owner never chose keeps following the default. The installer calls
    this on every install and rerun."""
    m = mode(home)
    ud = unit_dir or Path.home() / ".config/systemd/user"
    wam = str(Path.home() / ".local/bin/wam")
    run = _systemctl(systemctl)
    _units(ud, _timer_files(ud, wam), False, UNIT, run)          # the 03:30 timer (system clock): replaced
    ensure_tester_timer(home, unit_dir, systemctl)                # the For testers timer (#1247): removed
    host = by_host()   # the host starts updates; a timer here would update without the host's disk copy
    night = _units(ud, _night_timer_files(ud, wam), not host, NIGHT_UNIT, run)
    out = {"mode": m, "timer": night, **({"nightly": "host"} if host else {})}
    if unit_dir is None:   # the installer's call also sets up app updates (their own mode, default Automatic)
        from . import app_updates
        out.update(app_updates.ensure_timer(home, None, systemctl))
    return out


def set_mode(new: str, home: Path | None = None, unit_dir: Path | None = None, systemctl: bool = True) -> dict:
    """Save the owner's explicit choice; Automatic installs the nightly timer, Ask me removes it."""
    if new not in MODES:
        raise SystemExit(f"updates mode must be one of {', '.join(MODES)}")
    h = _home(home)
    _save(h, mode=new)
    ensure_timer(h, unit_dir, systemctl)
    return {"mode": new, "chosen": True}


def set_channel(new: str, home: Path | None = None, unit_dir: Path | None = None, systemctl: bool = True) -> dict:
    """Save the owner's channel: latest (every release as cut, the default) or stable (tested releases).
    Leaves the mode alone; Automatic then installs that channel's releases (#458) overnight (wizard-os#1672)."""
    if new not in CHANNELS:
        raise SystemExit(f"updates channel must be one of {', '.join(CHANNELS)}")
    _save(home, channel=new)
    ensure_tester_timer(home, unit_dir, systemctl)
    return {"channel": new}


def apply(home: Path | None = None, base: str | None = None, runner=subprocess.run, force: bool = False,
          target: str | None = None, anyway: bool = False, when_idle: bool = False) -> dict:
    """Start the update now: the installer's own detached, agent-safe rerun. Progress: `os.sh | bash -s status`.

    The installer is told the exact release this check found (WIZARD_RELEASE), so a pointer that moves in between
    cannot change what gets installed, and a latest-channel box gets its channel's release. `target` (Automatic)
    names the channel release apply_if_auto checked. `force` is the only way to rerun the installer on an unpinned box (it then
    moves onto stable pins). While something this update would stop is running (status `waiting_for`) it starts only
    with `anyway`; `when_idle` instead waits for it (request_when_idle).

    The owner's host request and the host's heads-up (HOST_REQUEST, HOST_HEADSUP) are cleared once the update has
    started or there is nothing left to install, never by a call that starts nothing (pointer unreadable, another
    install running, waiting for work, a failed start): the request then stays for the next try."""
    res = _apply(home, base, runner, force, target, anyway, when_idle)
    if res.get("started") or (res.get("checked") and not res.get("installing") and not res.get("update_available")
                              and not res.get("error")):
        for name in (HOST_REQUEST, HOST_HEADSUP):   # the host acted on the owner's request or its own heads-up
            (_home(home) / name).unlink(missing_ok=True)
    return res


def _apply(home, base, runner, force, target, anyway, when_idle) -> dict:
    st = status(home, base, fresh=True)
    retry = st["retry_target"]
    if target:
        if retry and _key(target) < _key(retry):
            return {**st, "started": False, "skipped": "interrupted-target",
                    "note": f"the incomplete release {retry} is newer than {target}; it is not moved backwards"}
        # The same release retries it; a newer one supersedes it.
        newer = (st["installed"] is not None and _key(target) > _key(st["installed"])) or retry is not None
        st = {**st, "latest": target, "update_available": newer}
    if not st["checked"]:
        return {**st, "started": False, "error": "could not read the current release pointer; try again later"}
    if st["installing"]:
        return {**st, "started": False, "note": "an install or update is already running"}
    if st["unpinned"] and not force:
        return {**st, "started": False,
                "error": "this box is unpinned (updated by hand); `wam updates --apply --force` moves it to stable"}
    if not st["update_available"] and not (st["unpinned"] and force):
        return {**st, "started": False}
    pin = st["latest"] if st["latest"] and VERSION.fullmatch(st["latest"]) else None
    if st.get("waiting_for") and not (anyway or force):
        if when_idle and pin:
            return {**st, "started": False, **request_when_idle(home, pin, runner, base)}
        return {**st, "started": False, "waiting": True}
    from . import release_sig
    sig = release_sig.before_update(home, pin, base) if pin else None   # signed releases, warn-only (#565)
    (_home(home) / WHEN_IDLE).unlink(missing_ok=True)
    if pin and not st["unpinned"] and retry is None and _quick(home, pin, base):
        return {**st, **_start_quick(home, pin, base, runner, auto=bool(target))}
    env = f"WIZARD_RELEASE={pin} " if pin else ""
    if target:  # Automatic never inherits an operator's coordinated Hermes opt-in
        env = 'WIZARD_HERMES_PROMOTION= ' + env
    if sig is None:   # no release to check it against (an unpinned box moving to stable)
        script = installer_script(env)
    else:   # downloaded and hashed here; a mismatch is logged and recorded, the update carries on
        script, sig = release_sig.checked_installer(home, sig, env)
        st = {**st, "signature": release_sig.summary(sig)}
        if script is None:
            return {**st, "started": False, "error": f"not updating: {sig.get('installer_error') or 'installer refused'}"}
    r = runner(["bash", "-c", script], capture_output=True, text=True,
               timeout=600)
    ok = r.returncode == 0
    if ok and not target:
        _auto_retry_clear(home)        # a manual Update re-arms Automatic's single retry
    return {**st, "started": ok, **({} if ok else {"error": (r.stderr or r.stdout or "").strip()[-300:]})}


def _start_quick(home: Path | None, pin: str, base: str | None, runner, auto: bool) -> dict:
    """Start `wam updates --quick-apply <pin>` detached (its own user unit, like the installer's runner): it holds the
    install lock and writes install-status.json itself, so the shell's "installing" view works unchanged."""
    import shlex
    wam = str(Path.home() / ".local/bin/wam")
    args = [wam, "updates", "--quick-apply", pin] + (["--quick-auto"] if auto else [])
    env = _run_env(home, base)
    sets = " ".join(f"--setenv={k}={shlex.quote(v)}" for k, v in env.items())
    cmd = " ".join(shlex.quote(a) for a in args)
    envs = " ".join(f"{k}={shlex.quote(v)}" for k, v in env.items())
    script = (f"systemd-run --user --quiet --collect --unit wizard-os-quick-update-$(date +%s) {sets} {cmd} "
              f"|| ({envs} setsid nohup {cmd} </dev/null >/dev/null 2>&1 &)")
    r = runner(["bash", "-c", script], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        return {"started": False, "quick": True, "error": (r.stderr or r.stdout or "").strip()[-300:]}
    if not auto:
        _auto_retry_clear(home)
    return {"started": True, "quick": True}


def busy(service: str | None, timeout: float = 5) -> bool | None:
    """True while the Agent Service runs or queues a chat run (its /wizard/health queue), None when unknown.

    Recording happens on the owner's device and reaches the box only as a finished upload, so the box has no
    "recording" signal; a sent recording becomes a queued/active run and is covered here."""
    if not service:
        return None
    try:
        with urllib.request.urlopen(f"{service.rstrip('/')}/wizard/health", timeout=timeout) as r:
            q = (json.loads(r.read(65536) or b"{}") or {}).get("queue")
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(q, dict):
        return None
    try:
        return int(q.get("active") or 0) > 0 or int(q.get("queued") or 0) > 0
    except (TypeError, ValueError):
        return None


def service_origin(home: Path | None = None) -> str | None:
    """Loopback origin of this box's Agent Service (alongside.json service port, else the registry health URL)."""
    h = _home(home)
    try:
        port = int(((json.loads((h / "alongside.json").read_text()).get("service") or {}).get("port")) or 0)
        if port:
            return f"http://127.0.0.1:{port}"
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    try:
        for a in json.loads((h / "apps.json").read_text()).get("apps") or []:
            health = str(a.get("health") or "")
            if a.get("id") == "wizard-agent-service" and health.startswith("http://127.0.0.1:"):
                return health.rsplit("/wizard/health", 1)[0]
    except (OSError, ValueError, AttributeError):
        pass
    return None


AUTO_RETRY = "auto-retry.json"


def _auto_retried(home: Path | None) -> str | None:
    """The failed/interrupted release Automatic already retried once (None: no retry spent)."""
    rel = (_read_status(_home(home) / AUTO_RETRY) or {}).get("release")
    return rel if isinstance(rel, str) and VERSION.fullmatch(rel) else None


def _auto_retry_mark(home: Path | None, release: str) -> None:
    h = _home(home)
    tmp = h / (AUTO_RETRY + ".tmp")
    try:
        tmp.write_text(json.dumps({"release": release,
                                   "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}) + "\n")
        tmp.replace(h / AUTO_RETRY)
    except OSError:
        pass


def _auto_retry_clear(home: Path | None) -> None:
    try:
        (_home(home) / AUTO_RETRY).unlink()
    except OSError:
        pass


def report_failure(home: Path | None = None) -> dict:
    """A failed WizardOS update files or links a bug in wizard-os, once per failed run, only with the feature switch
    `wizard/update-bug-reports` on (wam/update_reports.py, #524). Never raises."""
    try:
        from . import update_reports
        return update_reports.report_os(home)
    except Exception:  # noqa: BLE001 - reporting never stops an update check
        return {}


def auto_target(st: dict, base: str | None = None) -> str | None:
    """The release Automatic installs on this box: its channel's release (#458).

    A stable box takes the stable release (which must carry a valid promotion record, checked by apply_if_auto); a
    latest box takes the newest Latest release (which never trails stable). Unlike `status()["latest"]`, this is the
    channel pointer itself, never an interrupted retry target, so a newer release still supersedes a failed one."""
    if st.get("channel") != "latest":
        return st.get("stable")
    return latest(base, chan="latest") or st.get("stable")   # the cache status(fresh=True) just filled


def apply_if_auto(home: Path | None = None, base: str | None = None, runner=subprocess.run, is_busy=None,
                  check: bool = False, anyway: bool = False, approved: bool = False) -> dict:
    """The nightly run (and, For testers, the half-hourly tester tick, #1247): apply only in Automatic, only this box's
    channel release (stable: a promoted stable release; latest: the newest Latest release, #458), never on an unpinned
    box, and not while the agent is working (skipped; the next run tries again).

    `check`: the same decision without starting anything; `due` is True when this call would start the update now.
    A host that saves a disk copy first (HOST_UPDATES) asks this before it stops the box for that copy.
    It waits only for work this update would stop (status `waiting_for`: impact × what is running). `anyway`: the host already decided with `check` before its copy (its restart can make resumed work look
    new)."""
    # Ask me installs only the night the owner answered Tonight (wizard-os#1672; `approved`: night_tick already
    # checked that answer at its own clock). A host (Wizard for Mac) asks this too, so it honours Tonight the same way.
    tonight = mode(home) == "ask" and (approved or _answer(home, "tonight", None))   # Off: never by itself
    if mode(home) != "auto" and not tonight:
        return {"mode": mode(home), "started": False}
    report_failure(home)           # tell the team about a failed run before retrying it (switch-gated, #524)
    st = status(home, base, fresh=True)
    stable = st["stable"]
    target = auto_target(st, base)
    retry = st["retry_target"]
    if retry is None and _auto_retried(home):
        _auto_retry_clear(home)        # the failed release was repaired or replaced: re-arm for the next one
    if retry and target and _key(target) < _key(retry):
        return {**st, "started": False, "skipped": "interrupted-target",
                "note": f"retry the incomplete release with Update now; Automatic installs the {st['channel']} "
                        f"release ({target}), which is older"}
    # Retrying the same failed release (capped below; a reboot-interrupted run is not the release's fault).
    # A newer channel release supersedes it and is a fresh install.
    retrying = bool(retry) and retry == target and st["failed"] and not st["interrupted"]
    newer = bool(target) and ((st["installed"] is not None and _key(target) > _key(st["installed"]))
                              or (retry is not None and _key(target) >= _key(retry)))
    st = {**st, "latest": target, "update_available": newer}
    if not newer:
        return {**st, "started": False}
    if retrying and _auto_retried(home) == target:
        return {**st, "started": False, "skipped": "retry-cap",
                "note": f"Automatic already retried {target} once; Update now retries it, a newer release replaces it"}
    # The promotion gate guards the stable channel (and a latest box whose channel release is the stable one).
    # A Latest-only release has no promotion record by design: testers take it as soon as it is cut.
    if (st["channel"] != "latest" or target == stable) and not promoted(target, base):
        return {**st, "started": False, "skipped": "unpromoted",
                "note": f"stable {target} has no valid promotion record; Automatic waits for a tested release"}
    waiting = [] if anyway else (
        [{"kind": "agent", "name": "A chat reply", "stops_at": "service"}] if is_busy and is_busy() else
        [] if is_busy else st.get("waiting_for") or [])
    if waiting:
        names = ", ".join(w.get("name", "?") for w in waiting[:3]) + (" …" if len(waiting) > 3 else "")
        return {**st, "started": False, "skipped": "busy", "waiting_for": waiting,
                "note": f"Wizard is working ({names}); trying again next window"}
    if check:
        return {**st, "started": False, "due": True, "tonight": tonight}
    res = apply(home, base, runner, target=target, anyway=True)
    if res.get("started") and retrying:
        _auto_retry_mark(home, target)
    if res.get("started") and tonight:   # used up: the next release asks again
        _save(home, tonight={"night": "", "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    return res
