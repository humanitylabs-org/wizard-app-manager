"""App pages keep their Tailscale Serve route (wizard-calendar#138).

The launcher opens an app at the address in apps.json (`view.url`, e.g. /wizard-calendar/), which works only while
the box's Tailscale Serve has that path on the Wizard's origin. `links.publish()` makes the route when an app is
installed or `wam links` runs, and nothing looked again: when one route was lost, that app fell through to the Agent
Service, which refuses it ("This app opens here only on the box's own Wizard address."), on every phone and computer,
until somebody ran `wam links`.

`heal(c)` runs from the `wam serve` watch. It compares the addresses the launcher hands out with Serve and, only when
one has no route at all, publishes again from the saved registry (adds missing routes, never replaces an owner's own
handler; no app and no registry is touched). An app that was never published, a stopped app, and a path that another
handler already answers are left as they are.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

WATCH_EVERY_S = 60.0   # an owner in front of a dead app shouldn't wait long; a check is two short tailscale reads
RETRY_MAX_S = 600.0    # the same routes still missing after an attempt: the pause doubles up to this
ROW = "Installed apps have their route on the Wizard's address"

_lock = threading.Lock()
_failed: dict = {"routes": frozenset(), "at": 0.0, "pause": 0.0}


def missing(home: Path) -> list[tuple[str, int, str]]:
    """(app id, shell port, path) for every address the launcher opens that Serve has no route for. Empty when Tailscale
    isn't Running or can't be read: that says nothing about the routes."""
    from . import links
    try:
        reg = json.loads((Path(home) / "apps.json").read_text())
    except (OSError, ValueError):
        return []
    shells = links.shell_ids(reg)
    pages = links.shell_first(links.pages(reg), shells)
    shell = next((r["port"] for r in pages if r["id"] in shells), None)
    urls = {a["id"]: str((a.get("view") or {}).get("url") or "") for a in reg.get("apps") or []}
    opens = {r["id"]: u for r in pages if (u := urls[r["id"]]).startswith("/") and not u.startswith("//")}
    if not shell or not opens:
        return []
    ts = links.tailnet()
    if ts["state"] != "Running" or not ts["host"]:
        return []
    try:
        cfg = links.serve_status()
    except links.ServeUnavailable:
        return []
    return [(i, port, path) for port in links.gateway_shell_ports(cfg, ts["host"], shell)
            for i, path in sorted(opens.items())
            if links.route_status(cfg, ts["host"], port, path, "") == "missing"]


def heal(c, now: float | None = None, log=None) -> dict | None:
    """Put missing app routes back. None when there was nothing to do, else {"restored": [...], "missing": [...]}."""
    now = time.monotonic() if now is None else now
    if not _lock.acquire(blocking=False):
        return None
    try:
        lost = missing(c.home)
        again = bool(lost) and set(lost) <= _failed["routes"]
        if not lost or (again and now - _failed["at"] < _failed["pause"]):
            return None
        from . import links, restore_lock
        with restore_lock.no_restore(getattr(c, "runtipi_root", None), wait=False) as free:
            if not free:   # a backup import is putting the Wizard's own files back (#1846): next time
                return None
            links.republish(c.home, c.port)
        left = missing(c.home)
        _failed.update(routes=frozenset(left), at=now,
                       pause=min(_failed["pause"] * 2, RETRY_MAX_S) if again else WATCH_EVERY_S)
        out = {"restored": [r for r in lost if r not in left], "missing": left}
        if log:
            log(f"app routes: {describe(lost)} had no route on the Wizard's address; "
                + (f"still missing: {describe(left)}{_reasons(c.home, left)}" if left else "put back"))
        return out
    finally:
        _lock.release()


def describe(routes: list[tuple[str, int, str]]) -> str:
    return ", ".join(f"{app_id} (:{port}{path})" for app_id, port, path in routes)


def _reasons(home: Path, routes: list[tuple[str, int, str]]) -> str:
    """Why the last refresh couldn't publish them, from links.json ('' when it doesn't say)."""
    try:
        saved = json.loads((Path(home) / "links.json").read_text())
        said = {**(saved.get("gateway_skipped") or {}), **(saved.get("errors") or {})}
    except (OSError, ValueError, AttributeError, TypeError):
        return ""
    why = [f"{key}: {text}" for key, text in said.items() if key.split("@")[0] in {r[0] for r in routes}]
    return f" ({'; '.join(why)[:300]})" if why else ""


def doctor_row(home: Path) -> tuple[str, bool | None, str] | None:
    """wam doctor: a warning naming each app that can't open right now for want of its route, else None."""
    lost = missing(home)
    if not lost:
        return None
    return (ROW, None, f"no Tailscale Serve route for {describe(lost)}, so it can't open from a phone or another "
                       f"computer. The App Manager puts it back by itself within a minute or two"
                       f"{_reasons(home, lost)}; `wam links` does it now")


def start_watch(c, every: float = WATCH_EVERY_S, first: float = 20.0) -> None:
    def loop():
        time.sleep(first)
        while True:
            try:
                heal(c, log=lambda m: print(m, flush=True))
            except Exception as e:  # noqa: BLE001 - keep watching
                print(f"note: app routes not checked ({str(e)[:160]})", flush=True)
            time.sleep(every)
    threading.Thread(target=loop, name="app-routes-watch", daemon=True).start()
