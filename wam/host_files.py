"""Hand-made host files on a box that switched from alongside to standard (#1920; wam/host_leftovers.py runs this).

- The Backup app's host helper is copied onto the host by hand (wizard-backup host/install.py), so a patched or old copy
  stayed for good. The files of the installed Backup release go back over it.
- Drop-ins (`<unit>.d/*.conf`) of WizardOS's own services: WizardOS writes none, so they are taken out.
- Any other service on the host is only listed.

Originals are kept in ~/.wizard-os/host-leftovers/<stamp>/. A service that ran before and doesn't run on the released
files gets its own back; that is remembered and tried again only when the files or the release change.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import time
from pathlib import Path

from . import host_leftovers as hl

KEPT = "host-leftovers"
BRIDGE = "wizard-backup-bridge"
BRIDGE_FILES = ("backup_bridge.py", "standby_space.py")
BRIDGE_KEY = "the Backup app's host helper"
SETTLE = 15
# Every service WizardOS itself puts on a host (without .service/.timer). The first is Human Handoff's.
OWN = {"hermes-human-handoff-cleanup",
       "wizard-agent-runtime", "wizard-app-manager-api", "wizard-app-updates", "wizard-backup", BRIDGE,
       "wizard-guardian", "wizard-host-dashboard", "wizard-os-hermes-catch-up", "wizard-os-maintain", "wizard-owner-edge",
       "wizard-os-update", "wizard-os-update-night", "wizard-os-update-testers", "wizard-phone-sync",
       "wizard-restart-notice", "wizard-session-mounts", "wizard-store-data", "wizard-troubleshooter",
       "wizard-update-when-idle"}


def _hash(paths) -> str:
    h = hashlib.sha256()
    for p in paths:
        h.update(p.name.encode() + b"\0" + (p.read_bytes() if p.is_file() else b"-"))
    return h.hexdigest()


def _restart(unit: str) -> str | None:
    """Restart a service that runs; why it doesn't stay up, or None. One that is part of this very run is left."""
    if unit in hl._text(Path("/proc/self/cgroup")):
        return None
    r = hl.systemctl("restart", unit)
    time.sleep(SETTLE)
    show = hl.systemctl("show", unit, "-p", "ActiveState", "-p", "NRestarts").stdout.split()
    if r.returncode or "ActiveState=active" not in show or any(s.startswith("NRestarts=") and s != "NRestarts=0"
                                                               for s in show):
        return f"{unit} does not run on the released one"
    return None


def _backup_runs(c) -> bool:
    from .backup import schedule
    from .backup.box import Box
    try:
        with schedule.lock(Box(c.home, c.runtipi_root)):
            return False
    except schedule.Busy:
        return True


def _swap(c, st: dict, key: str, sign: str, unit: str, old: list[Path], put) -> None:
    """Keep `old` aside, `put` the released state, restart the service when it ran; undo all of it if it fails."""
    was_kept = st["was_kept"].get(key) or {}
    if was_kept.get("sign") == sign:
        st["kept"][key] = was_kept
        return
    was = hl.systemctl("is-active", unit).stdout.strip()
    if was in ("activating", "deactivating") or ("backup" in unit and _backup_runs(c)):
        return                              # it is at work (a backup): next time
    aside = Path(c.home) / KEPT / time.strftime("%Y%m%d-%H%M%S") / old[0].parent.name
    aside.mkdir(parents=True, exist_ok=True)
    for p in old:
        shutil.copy2(p, aside / p.name, follow_symlinks=False)
    try:
        put()
        hl.systemctl("daemon-reload")
        why = _restart(unit) if was == "active" else None
    except OSError as e:
        why = str(e)
    if why:
        old[0].parent.mkdir(exist_ok=True)
        for p in old:
            p.unlink(missing_ok=True)
            shutil.copy2(aside / p.name, p, follow_symlinks=False)
        hl.systemctl("daemon-reload")
        if was == "active":
            hl.systemctl("restart", unit)
        st["kept"][key] = {"sign": sign, "why": why}
        return
    st["done"] = [*(st.get("done") or [])[-19:], {"what": key, "original": str(aside)}]


def _released_bridge(c, dest: Path) -> tuple[str, Path]:
    """(commit, folder) of the host helper of the installed Backup app. Raises RuntimeError."""
    import json
    from . import private
    from .cli import STORE
    app = c.runtipi_root / "apps" / STORE / "backup"
    try:
        commit = (app / ".wizard-commit").read_text().strip()
        repo = json.loads((app / ".wizard-source").read_text())["repo"]
    except (OSError, ValueError, KeyError, TypeError):
        raise RuntimeError("the Backup app is not installed") from None
    private.fetch(repo, commit, dest, private.token())
    if not all((dest / "host" / n).is_file() for n in BRIDGE_FILES):
        raise RuntimeError("this Backup release has no host helper")
    return commit, dest / "host"


def _bridge(c, st: dict) -> None:
    here = Path.home() / ".local/share" / BRIDGE
    mine = [here / n for n in BRIDGE_FILES if (here / n).is_file()]
    if not mine or here.is_symlink():
        st.pop("bridge", None)
        return
    from .cli import STORE
    want = hl._text(c.runtipi_root / "apps" / STORE / "backup" / ".wizard-commit").strip()
    was = st.get("bridge") or {}
    if was.get("commit") == want and was.get("files") == _hash(here / n for n in BRIDGE_FILES):
        if BRIDGE_KEY in st["was_kept"]:
            st["kept"][BRIDGE_KEY] = st["was_kept"][BRIDGE_KEY]
        return                                    # compared before, and neither side changed
    with tempfile.TemporaryDirectory(prefix="wam-bridge-") as tmp:
        try:
            commit, released = _released_bridge(c, Path(tmp) / "src")
        except (RuntimeError, OSError) as e:
            st["bridge"] = {"why": str(e)[:200]}
            return

        def put() -> None:
            for n in BRIDGE_FILES:
                new = here / (n + ".new")
                shutil.copyfile(released / n, new)
                os.chmod(new, 0o644)
                os.replace(new, here / n)
        def same() -> bool:
            return all(_hash([here / n]) == _hash([released / n]) for n in BRIDGE_FILES)
        if not same():
            _swap(c, st, BRIDGE_KEY, _hash(mine) + commit, BRIDGE + ".service", mine, put)
        # not when a running backup put it off: then the next run compares again
        st["bridge"] = {"commit": commit, "files": _hash(here / n for n in BRIDGE_FILES)} \
            if same() or BRIDGE_KEY in st["kept"] else {}


def _ours(p: Path) -> bool:
    """A service WizardOS wrote. An agent runtime helper installed by hand has our name without our marker."""
    from .agent_runtime import MARKER
    return p.stem in OWN and (p.stem != "wizard-agent-runtime" or MARKER in hl._text(p))


def _drop_ins(c, st: dict) -> None:
    for unit in filter(_ours, hl.unit_files(hl.user_units())):
        d = unit.with_name(unit.name + ".d")
        confs = sorted(d.glob("*.conf")) if d.is_dir() and not d.is_symlink() else []
        if not confs:
            continue

        def put(confs=confs, d=d) -> None:
            for p in confs:
                p.unlink()
            if not any(d.iterdir()):
                d.rmdir()
        key = f"{d.name}/{', '.join(p.name for p in confs)}"
        try:
            _swap(c, st, key, _hash(confs), unit.name, confs, put)
        except OSError as e:      # one that can't be handled never holds up the others
            st["kept"][key] = {"sign": None, "why": str(e)[:160]}


def _others() -> list[str]:
    """Services on this host that are not WizardOS's. Of the system's own folder only those about this login."""
    me = str(Path.home())
    theirs = [p for p in hl.unit_files(hl.user_units()) if not _ours(p)]
    theirs += [p for p in hl.unit_files(hl.SYSTEM_UNITS)
               if f"{me}/" in hl._text(p) or f"User={Path(me).name}\n" in hl._text(p)]
    return [str(p) for p in theirs]


def tidy(c, st: dict) -> None:
    st["was_kept"], st["kept"] = st.get("kept") or {}, {}      # only what is still there stays listed
    _bridge(c, st)
    _drop_ins(c, st)
    del st["was_kept"]
    st["others"] = _others()


def lines(st: dict) -> list[str]:
    out = [f"{k} is still the hand-made one: {v['why']}" for k, v in (st.get("kept") or {}).items()]
    if (st.get("bridge") or {}).get("why"):
        out.append(f"the Backup app's host helper could not be compared with its release: {st['bridge']['why']}")
    if st.get("others"):
        out.append(f"{len(st['others'])} service(s) on this host are not WizardOS's: {', '.join(st['others'])}")
    return out
