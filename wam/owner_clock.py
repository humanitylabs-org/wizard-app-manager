"""One time zone for the whole Wizard (wizard-os#1948).

The owner's zone is `clock.timezone` in the Agent Service's settings.json. Apps can't read that file, so Calendar had a
zone of its own (`CALENDAR_TIMEZONE`, only changeable by hand) and the Morning Report had none. The `wam serve` watch
gives every installed app `/wizard/owner-clock.json` ({"schema", "time_zone"}), in the folder each app already has
mounted read-only, and keeps the same file in the Wizard home for `wam` itself and for scripts on this machine.

A box whose owner never set a zone takes one over: the one set by hand for Calendar, else the one his device sent
(updates.json), which it keeps following when he travels. `owner_clock` in settings.json says which, and the zone
before. A zone the owner set himself ("owner") always stays.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

FILE = "owner-clock.json"
SCHEMA = "wizard.owner-clock/1"
CALENDAR, CALENDAR_KEY = "wizard-calendar", "CALENDAR_TIMEZONE"
WATCH_EVERY_S = 30.0
REWRITE_S = 300.0      # an unchanged zone is checked in every app again this often (an app installed or restored since)

# One look at every app's folder: only a folder that is there, never through a link, only a file that differs.
_PUT = ('new=$(cat); for d in "$@"; do [ -d "$d" ] && [ ! -L "$d" ] || continue; f="$d/' + FILE + '"; '
        '[ ! -L "$f" ] && [ "$(cat "$f" 2>/dev/null)" = "$new" ] && continue; t="$f.wam.$$"; '
        'printf "%s\\n" "$new" > "$t" && chmod 644 "$t" && mv -f "$t" "$f" || { rm -f "$t"; bad=1; }; done; '
        '[ -z "$bad" ]')

SETTLED_S = 3600.0     # a device's next zone counts after an hour: a phone abroad and a computer at home take turns

_device: dict[Path, tuple[str, float]] = {}   # Wizard home -> the zone its devices send now, since when
_given: dict[Path, tuple[str, tuple, float]] = {}   # Wizard home -> zone, app folders, when


def valid(zone) -> str | None:
    from .updates import _zone
    return zone if _zone(zone) else None


def saved(home: Path) -> tuple[str, str] | None:
    """The zone the watch last saved in the Wizard home, and whose word it is: "device", else "owner"."""
    try:
        doc = json.loads((Path(home) / FILE).read_text())
    except (OSError, ValueError):
        return None
    zone = valid(doc.get("time_zone")) if isinstance(doc, dict) else None
    return (zone, "device" if doc.get("source") == "device" else "owner") if zone else None


def _device_zone(home: Path, zone: str | None, now: float) -> str | None:
    """The zone the owner's device sent, when it should replace `zone` (at once when there is none)."""
    from . import updates
    sent = valid(updates._settings(home).get("timezone"))
    if not sent or sent == zone:
        _device.pop(home, None)
        return None
    if _device.get(home, ("", 0.0))[0] != sent:
        _device[home] = (sent, now)
    return sent if not zone or now - _device[home][1] >= SETTLED_S else None


def _calendar_zone(root: Path) -> str | None:
    """A zone set by hand for Calendar. Its recipe's own default (UTC) is nobody's choice."""
    from . import inbox_tokens
    from .gateway_keys import STORE
    for folder in ("user-config", "app-data"):
        path = root / folder / STORE / CALENDAR / "app.env"
        try:
            text = path.read_text()
        except (FileNotFoundError, NotADirectoryError):
            continue
        except PermissionError:       # Runtipi's own (root): read through its container, like the inbox tokens
            text = (inbox_tokens._rt_read(root, path) or b"").decode("utf-8", "replace")
        zone = inbox_tokens._parse_env(text).get(CALENDAR_KEY)
        if zone and zone != "UTC" and valid(zone):
            return zone
    return None


def _service_files(c):
    """(settings.json of the Agent Service, how to read and write it): inside Runtipi, or on this host."""
    from . import gateway_keys, inbox_tokens
    home = inbox_tokens.service_home(Path(c.runtipi_root), home=Path(c.home))
    if home is None or home == Path(c.home):
        return Path(c.home) / "settings.json", inbox_tokens.HostFiles()
    return home / "settings.json", gateway_keys.RuntipiFiles(Path(c.runtipi_root))


def owner_zone(c, now: float) -> tuple[str | None, str]:
    """The owner's zone now and who set it, taken over from Calendar or a device when he never set one himself."""
    path, files = _service_files(c)
    raw = files.read(path)
    read = json.loads(raw) if raw else {"schema": 1}
    if not isinstance(read, dict):
        raise ValueError("settings.json is not an object")
    doc: dict = read
    clock, by = (v if isinstance(v, dict) else {} for v in (doc.get("clock"), doc.get("owner_clock")))
    zone = valid(clock.get("timezone"))
    was = str(by.get("source") or "")
    if was in ("owner", "calendar"):
        return zone, was
    found, source = _calendar_zone(Path(c.runtipi_root)), "calendar"
    if not found and (not zone or was == "device"):
        found, source = _device_zone(Path(c.home), zone, now), "device"
    if not found:
        return zone, was
    owner = files.stat(path) or files.stat(path.parent)
    if owner is None or files.read(path) != raw:          # no Service home yet, or it just saved something: next time
        return zone, was
    # `before` lets a Service that starts only now still move the daily jobs of the earlier zone.
    doc |= {"clock": {**clock, "timezone": found}, "owner_clock": {"source": source, "before": zone or ""}}
    files.write(path, (json.dumps(doc, indent=1) + "\n").encode(), owner[0] if raw else 0o644, *owner[1:])
    print(f"time zone: {found} is now the whole Wizard's (from {source})", flush=True)
    return found, source


def _folders(c) -> tuple[str, ...]:
    """Each installed app's own `/wizard` folder, as the runtipi container sees it."""
    from .gateway_keys import _store
    try:
        apps = json.loads((Path(c.home) / "apps.json").read_text()).get("apps") or []
    except (OSError, ValueError, AttributeError):
        return ()
    return tuple(sorted(f"/app-data/{_store(a)}/{a['id']}/wizard" for a in apps if isinstance(a, dict) and a.get("id")))


def share(c, now: float | None = None) -> bool:
    """Give every app the owner's zone when it changed or is due again. False when nothing was looked at."""
    from . import app_rename, disk_space, restore_lock
    now, home = time.time() if now is None else now, Path(c.home)
    with restore_lock.no_restore(getattr(c, "runtipi_root", None), wait=False) as free:
        if not free:   # a backup import is putting the apps' files back: next time
            return False
        zone, source = owner_zone(c, now)
        if not zone:
            return False
        folders = _folders(c)
        before = _given.get(home)
        if before and before[:2] == (zone, folders) and 0 <= now - before[2] < REWRITE_S:
            return False
        doc = {"schema": SCHEMA, "time_zone": zone}
        if saved(home) != (zone, "device" if source == "device" else "owner"):
            disk_space._write(home / FILE, {**doc, "source": source})
        if folders:
            put = app_rename._sh(_PUT, *folders, stdin=json.dumps(doc).encode())
            app_rename._ok(put, "give the apps the time zone")
    _given[home] = (zone, folders, now)
    return True


def start_watch(c, every: float = WATCH_EVERY_S, first: float = 10.0) -> None:
    def loop():
        time.sleep(first)
        while True:
            try:
                share(c)
            except Exception as e:  # noqa: BLE001 - keep watching
                print(f"note: the apps did not get the owner's time zone ({str(e)[:160]})", flush=True)
            time.sleep(every)
    threading.Thread(target=loop, name="owner-clock-watch", daemon=True).start()
