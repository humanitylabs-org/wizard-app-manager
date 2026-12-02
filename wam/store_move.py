"""An app installed from another App Store moves to Wizard Apps on `wam install <id>` (chatgpt-connection#22).

A box can hold an app from a store that is not Wizard Apps (a hand-added Runtipi store, e.g. `wizard-chatgpt:core`).
Installing the same id from Wizard Apps used to start a second copy beside it: a new, empty data folder (the owner's
sign-in stayed behind in the other store's folder) and, for an app that renews a single-use sign-in, two copies
renewing it. Now the install moves that copy over first:

  1. stop the other store's copy (it is never started again by this move) and park its Runtipi port, so the new
     install takes the same port (local callers such as `HERMES_CODEX_BASE_URL=http://127.0.0.1:<port>/v1` keep
     working)
  2. copy its `data/` folder to `app-data/wizardapps/<id>/data` (only when Wizard Apps has none yet; Runtipi's install
     keeps an existing data folder) and its user-config `app.env` (only when Wizard Apps has none)
  3. install from Wizard Apps with the old copy's settings under the new form, on the old port

The old copy stays installed and stopped with its data untouched (Remove it from Runtipi once the new one works). If
the install fails, the old copy gets its port back and is started again when it was running. Every file under the
Runtipi root is touched as root through the `runtipi` container (app_rename helpers), because Runtipi owns them.
"""
from __future__ import annotations

from . import app_rename as ar

STOP_WAIT = 300


class MoveError(RuntimeError):
    pass


def copies(rt, app_id: str, store: str) -> list[dict]:
    """Installed copies of `app_id` from stores other than `store`."""
    out = []
    try:
        rows = rt.installed()
    except Exception:  # noqa: BLE001 - no list, no move: the install goes on exactly as before
        return []
    for r in rows if isinstance(rows, list) else []:
        a = r.get("app") or {}
        name, _, st = (((r.get("info") or {}).get("urn")) or "").partition(":")
        name, st = a.get("appName") or name, a.get("appStoreSlug") or st
        if name == app_id and st and st != store:
            out.append({"urn": f"{name}:{st}", "store": st, "status": a.get("status"), "port": a.get("port")})
    return out


def before_install(rt, app_id: str, store: str, *, free_port, log=lambda _m: None) -> dict | None:
    """Move another store's copy of `app_id` out of the way before Wizard Apps installs it. None when there is none.
    Returns what the install needs ({from, port, config, was, data, env}); raises MoveError and changes nothing
    further when the old copy can't be stopped."""
    rows = copies(rt, app_id, store)
    if not rows:
        return None
    row = next((r for r in rows if r["status"] == "running"), rows[0])
    if row["status"] not in ("running", "stopped"):
        raise MoveError(f"{row['urn']} is {row['status']}; install {app_id} again when it is running or stopped")
    full = (rt.app(row["urn"]) or {}).get("app") or {}
    config = dict(full.get("config") or {})
    port = full.get("port") or row["port"]
    moved = {"from": row["urn"], "was": row["status"], "port": port, "config": config, "parked": None,
             "data": False, "env": False}
    if row["status"] == "running":
        # Two running copies of an app that renews a single-use sign-in would each renew it; stop the old one first.
        rt.stop(row["urn"])
        if rt.wait_status(row["urn"], {"stopped", "missing"}, STOP_WAIT) != "stopped":
            raise MoveError(f"could not stop {row['urn']}; {app_id} was not installed")
        log(f"{row['urn']} stopped")
    try:
        if port:
            park = free_port(int(port) + 1000 if int(port) < 64000 else 20000, avoid={int(port)})
            rt.req("PATCH", f"/app-lifecycle/{row['urn']}/update-config", {**config, "port": park}, timeout=120)
            moved["parked"] = park
            log(f"{row['urn']} port {port} parked on {park}")
        src, dst = ar._paths(row["store"], app_id), ar._paths(store, app_id)
        moved["dst"] = dst["data"]
        if ar.rt_exists(src["data"] + "/data") and not ar.rt_nonempty_dir(dst["data"] + "/data"):
            before = ar.rt_tree_summary(src["data"] + "/data")
            ar._ok(ar._sh('mkdir -p "$1"; [ ! -d "$2" ] || rmdir "$2"', dst["data"], dst["data"] + "/data"),
                   f"prepare {dst['data']}")
            ar.rt_copy_tree(src["data"] + "/data", dst["data"] + "/data")
            if ar.rt_tree_summary(dst["data"] + "/data") != before:
                raise MoveError(f"the copy of {row['urn']}'s data is incomplete")
            moved["data"] = True
            log(f"{row['urn']} data copied ({before.get('files')} files)")
        env = ar.rt_read(src["user"] + "/app.env") if ar.rt_exists(src["user"] + "/app.env") else None
        if env is not None and not ar.rt_exists(dst["user"] + "/app.env"):
            ar.rt_write(dst["user"] + "/app.env", env, "600")
            moved["env"] = True
    except Exception:
        undo(rt, moved)
        raise
    return moved


def form_with(moved: dict | None, form: dict) -> dict:
    """The install form keeps the old copy's port and every setting the new form leaves empty."""
    if not moved:
        return form
    out = {k: v for k, v in (moved.get("config") or {}).items() if k != "port"}
    out.update({k: v for k, v in form.items() if v not in (None, "") or k not in out})
    if moved.get("port"):
        out["port"] = int(moved["port"])
    return out


def undo(rt, moved: dict | None) -> None:
    """The install did not happen: the old copy gets its port back and runs again if it ran before."""
    if not moved:
        return
    try:
        if moved.get("data") and moved.get("dst"):
            # Never leave a copy of a sign-in behind that the old copy goes on renewing: a later install would start
            # with an already-used refresh token.
            ar._sh('rm -rf "$1"', moved["dst"] + "/data")
        if moved.get("parked") and moved.get("port"):
            rt.req("PATCH", f"/app-lifecycle/{moved['from']}/update-config",
                   {**(moved.get("config") or {}), "port": int(moved["port"])}, timeout=120)
        if moved.get("was") == "running":
            rt.start(moved["from"])
    except Exception:  # noqa: BLE001 - best effort; the old copy's data was never touched
        pass
