"""App pages keep their Tailscale Serve route (wizard-calendar#138).

The launcher opens an app at the address in apps.json (`view.url`, e.g. /wizard-calendar/), which works only while
the box's Tailscale Serve has that path on the Wizard's origin. `links.publish()` makes the route when an app is
installed or `wam links` runs, and nothing looked again: when one route was lost, that app fell through to the Agent
Service, which refuses it ("This app opens here only on the box's own Wizard address."), on every phone and computer,
until somebody ran `wam links`.

`heal(c)` runs from the `wam serve` watch. It compares the addresses the launcher hands out with Serve and adds each
route that is missing, only that: links.json and apps.json (the box's record of app addresses) are read, never written.
An app that was never published, a stopped app, a path that another handler already answers, and a port the Wizard
itself is not served on are left as they are.
"""
from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path
from typing import NamedTuple

WATCH_EVERY_S = 60.0   # an owner in front of a dead app shouldn't wait long; a check is two short tailscale reads
RETRY_MAX_S = 600.0    # the same routes still missing after an attempt: the pause doubles up to this
ROW = "Installed apps have their route on the Wizard's address"

_lock = threading.Lock()
_failed: dict = {"routes": frozenset(), "at": 0.0, "pause": 0.0}


class Route(NamedTuple):
    app: str
    port: int
    path: str
    host: str
    target: str | None   # None: can't be served right now, `why` says so
    why: str = ""

    def __str__(self) -> str:
        return f"{self.app} (:{self.port}{self.path})"


def _wanted(home: Path) -> tuple[int | None, list[tuple[str, str, str | None, str]]]:
    """The shell's port and (app id, path, target, why) for every running app the launcher opens on the Wizard's
    address, by the same rules links.publish() uses."""
    from . import links, owner_proof
    try:
        reg = json.loads((Path(home) / "apps.json").read_text())
    except (OSError, ValueError):
        return None, []
    sids = links.shell_ids(reg)
    pages = links.shell_first(links.pages(reg), sids)
    shell = next((r["port"] for r in pages if r["id"] in sids), None)
    opens = {a["id"]: str((a.get("view") or {}).get("url") or "") for a in reg.get("apps") or []}
    gw = links.gateway_paths(home)
    proofs = owner_proof.declared(reg) if owner_proof.enabled(home) else {}
    out = []
    for r in pages:
        path = opens[r["id"]]
        if not path.startswith("/") or path.startswith("//"):
            continue
        g = links.wizard_gateway(r, sids, gw)
        if g and g["path"] == path:
            target = links.gateway_target(r, g, home, proofs)
            out.append((r["id"], path, target, "" if target else "its owner edge isn't running"))
        else:
            out.append((r["id"], path, None, "the installed app no longer serves that address"))
    return shell, sorted(out)


def missing(home: Path) -> list[Route]:
    """Every address the launcher opens that Serve has no route for. Raises links.ServeUnavailable when Tailscale
    can't be read: that says nothing about the routes. A box that isn't signed in has none to miss."""
    from . import links
    shell, wanted = _wanted(home)
    if not shell or not wanted:
        return []
    ts = links.tailnet()
    if ts["state"] == "unknown" or (ts["state"] == "Running" and not ts["host"]):
        raise links.ServeUnavailable("could not read Tailscale's status")
    if ts["state"] != "Running":
        return []
    cfg, host = links.serve_status(), ts["host"]
    sites = cfg.get("Web") or {}
    return [Route(app, port, path, host, target, why)
            for port in links.gateway_shell_ports(cfg, host, shell)
            if "/" in ((sites.get(f"{host}:{port}") or {}).get("Handlers") or {})   # the Wizard itself opens here
            for app, path, target, why in wanted
            if links.route_status(cfg, host, port, path, target or "") == "missing"]


def _put_back(routes: list[Route]) -> list[Route]:
    """Add each route; returns those that could not be added and confirmed, with the reason."""
    from . import links
    left: list[Route] = []
    gone = ""   # Tailscale stopped answering: don't wait for it again for every other app
    for r in routes:
        if gone or r.target is None:
            left.append(r._replace(why=gone or r.why))
            continue
        try:
            links.add_route(r.host, r.port, r.path, r.target)
        except (OSError, subprocess.TimeoutExpired, links.ServeUnavailable) as e:
            gone = str(e)[:200]
            left.append(r._replace(why=gone))
        except ValueError as e:
            left.append(r._replace(why=str(e)[:200]))
    return left


def heal(c, now: float | None = None, log=None) -> dict | None:
    """Put missing app routes back. None when nothing was tried (all there, Tailscale unreadable, or pausing after a
    failure), else {"restored": [Route], "missing": [Route]}; restored = Serve read the new route back."""
    from . import links, restore_lock
    now = time.monotonic() if now is None else now
    if not _lock.acquire(blocking=False):
        return None
    try:
        try:
            lost = missing(c.home)
            again = bool(lost) and {r[:3] for r in lost} <= _failed["routes"]
            if not lost or (again and now - _failed["at"] < _failed["pause"]):
                return None
            with restore_lock.no_restore(getattr(c, "runtipi_root", None), wait=False) as free:
                if not free:   # a backup import is putting the Wizard's own files back (#1846): next time
                    return None
                with links._publish_lock(c.home):
                    lost = missing(c.home)   # an install or `wam links` may have just finished
                    left = _put_back(lost)
        except links.ServeUnavailable:
            return None
        if not lost:
            return None
        _failed.update(routes=frozenset(r[:3] for r in left), at=now,
                       pause=min(_failed["pause"] * 2, RETRY_MAX_S) if again else WATCH_EVERY_S)
        out = {"restored": [r for r in lost if r[:3] not in _failed["routes"]], "missing": left}
        if log and out["restored"]:
            log(f"app routes: put back {_names(out['restored'])}, which had no route on the Wizard's address")
        if log and left:
            log(f"app routes: no route on the Wizard's address for {_reasons(left)}")
        return out
    finally:
        _lock.release()


def _names(routes: list[Route]) -> str:
    return ", ".join(str(r) for r in routes)


def _reasons(routes: list[Route]) -> str:
    return "; ".join(f"{r}: {r.why}" if r.why else str(r) for r in routes)


def doctor_row(home: Path) -> tuple[str, bool | None, str] | None:
    """wam doctor: a warning naming each app that can't open right now for want of its route, else None."""
    from . import links
    try:
        lost = missing(home)
    except links.ServeUnavailable as e:
        return ROW, None, f"not checked: {e}"
    if not lost:
        return None
    return (ROW, None, f"no Tailscale Serve route for {_reasons(lost)}. It can't open from a phone or another "
                       "computer. The App Manager puts it back by itself within a minute or two; "
                       "`wam links` does it now")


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
