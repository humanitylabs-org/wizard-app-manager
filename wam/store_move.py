"""An app installed from another App Store moves to Wizard Apps on `wam install <id>` (chatgpt-connection#22).

A box can hold an app from a store that is not Wizard Apps (a hand-added Runtipi store, e.g. `wizard-chatgpt:core`).
Installing the same id from Wizard Apps used to start a second copy beside it: a new, empty data folder (the owner's
sign-in stayed behind in the other store's folder) and, for an app that renews a single-use sign-in, two copies
renewing it. Now the install moves that copy over first:

  1. stop the other store's copy (it is never started again by this move) and park its Runtipi port, so the new
     install takes the same port (local callers such as `HERMES_CODEX_BASE_URL=http://127.0.0.1:<port>/v1` keep
     working)
  2. copy its `data/` folder to `app-data/wizardapps/<id>/data` (only when Wizard Apps has none yet; Runtipi's install
     keeps an existing data folder), its generated `app.env` (random fields, keys) and its user-config `app.env`
     (each only when Wizard Apps has none)
  3. install from Wizard Apps with the old copy's settings under the new form, on the old port

The old copy stays installed and stopped with its data untouched (Remove it from Runtipi once the new one works). If
the install fails, the old copy gets its port back and is started again when it was running, and what was carried
is removed again. A move always waits for the install to finish (`--no-wait` too), so a failure is seen and undone. Every file under the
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


def plan(rt, app_id: str, store: str) -> dict | None:
    """Read-only: another store's copy of `app_id` to move ({from, store, was, port, config}), or None. Raises
    MoveError when that copy is mid-change (installing, updating, ...)."""
    rows = copies(rt, app_id, store)
    if not rows:
        return None
    if len(rows) > 1:
        # Which one holds the owner's data is not ours to guess, and any copy left running would run beside the new one.
        raise MoveError(f"{app_id} is installed from {len(rows)} other stores ({', '.join(r['urn'] for r in rows)}); "
                        "remove the ones you don't use first")
    row = rows[0]
    if row["status"] not in ("running", "stopped"):
        raise MoveError(f"{row['urn']} is {row['status']}; install {app_id} again when it is running or stopped")
    full = (rt.app(row["urn"]) or {}).get("app") or {}
    return {"from": row["urn"], "store": row["store"], "app": app_id, "was": row["status"],
            "port": full.get("port") or row["port"], "config": dict(full.get("config") or {}),
            "parked": None, "data": False, "env": False, "generated": False, "dst": None}


def apply(rt, moved: dict | None, store: str, *, free_port, log=lambda _m: None) -> dict | None:
    """Right before the install: stop the old copy, park its port, carry its data and settings. On any failure the
    old copy is put back (undo) and MoveError is raised."""
    if not moved:
        return None
    app_id = moved["app"]
    port = moved.get("port")
    try:   # before anything changes: no free port (free_port exits) leaves the old copy as it is
        park = free_port(int(port) + 1000 if int(port) < 64000 else 20000, avoid={int(port)}) if port else None
    except BaseException as e:  # noqa: BLE001 - SystemExit from free_port included
        raise MoveError(f"no free port to park {moved['from']} on ({str(e)[:120]}); nothing was changed") from None
    if moved["was"] == "running":
        # Two running copies of an app that renews a single-use sign-in would each renew it; stop the old one first.
        rt.stop(moved["from"])
        if rt.wait_status(moved["from"], {"stopped", "missing"}, STOP_WAIT) != "stopped":
            undo(rt, moved)
            raise MoveError(f"could not stop {moved['from']}; {app_id} was not installed")
        log(f"{moved['from']} stopped")
    try:
        if park:
            rt.req("PATCH", f"/app-lifecycle/{moved['from']}/update-config", {**moved["config"], "port": park},
                   timeout=120)
            moved["parked"] = park
            log(f"{moved['from']} port {port} parked on {park}")
        src, dst = ar._paths(moved["store"], app_id), ar._paths(store, app_id)
        if ar.rt_exists(src["data"] + "/data") and not ar.rt_nonempty_dir(dst["data"] + "/data"):
            before = ar.rt_tree_summary(src["data"] + "/data")
            ar._ok(ar._sh('mkdir -p "$1"; [ ! -d "$2" ] || rmdir "$2"', dst["data"], dst["data"] + "/data"),
                   f"prepare {dst['data']}")
            moved["dst"] = dst["data"]
            ar.rt_copy_tree(src["data"] + "/data", dst["data"] + "/data")
            moved["data"] = True
            if ar.rt_tree_summary(dst["data"] + "/data") != before:
                raise MoveError(f"the copy of {moved['from']}'s data is incomplete")
            log(f"{moved['from']} data copied ({before.get('files')} files)")
        # Runtipi keeps generated values (random form fields, keys) only from the app's own generated app.env.
        gen = ar.rt_read(src["data"] + "/app.env") if ar.rt_exists(src["data"] + "/app.env") else None
        if gen is not None and not ar.rt_exists(dst["data"] + "/app.env"):
            ar.rt_write(dst["data"] + "/app.env", gen, "600")
            moved["generated"] = dst["data"] + "/app.env"
        env = ar.rt_read(src["user"] + "/app.env") if ar.rt_exists(src["user"] + "/app.env") else None
        if env is not None:
            # The install may already have written some values here (trusted origins, an inbox token): those win,
            # every other setting of the old copy is added.
            have = ar.rt_read(dst["user"] + "/app.env") if ar.rt_exists(dst["user"] + "/app.env") else None
            merged = merge_env(have, env)
            if merged != have:
                moved["env_before"] = have
                ar.rt_write(dst["user"] + "/app.env", merged, "600")
                moved["env"] = dst["user"] + "/app.env"
    except BaseException as e:  # noqa: BLE001 - SystemExit too: the old copy must never be left stopped
        undo(rt, moved)
        raise MoveError(f"{moved['from']} could not be moved ({str(e)[:160]}); it is back as it was") from None
    return moved


def merge_env(have: bytes | None, old: bytes) -> bytes | None:
    """KEY=VALUE lines of `old` whose key `have` lacks, appended to `have` (which keeps every line it has)."""
    keys = {l.partition(b"=")[0].strip() for l in (have or b"").splitlines() if b"=" in l}
    add = [l for l in old.splitlines() if b"=" in l and not l.lstrip().startswith(b"#")
           and l.partition(b"=")[0].strip() not in keys]
    if not add:
        return have
    base = (have or b"")
    if base and not base.endswith(b"\n"):
        base += b"\n"
    return base + b"\n".join(add) + b"\n"


def before_install(rt, app_id: str, store: str, *, free_port, log=lambda _m: None) -> dict | None:
    """plan + apply in one step."""
    return apply(rt, plan(rt, app_id, store), store, free_port=free_port, log=log)


def form_with(moved: dict | None, form: dict) -> dict:
    """The install form keeps the old copy's port and every setting the new form leaves empty."""
    if not moved:
        return form
    out = {k: v for k, v in (moved.get("config") or {}).items() if k != "port"}
    out.update({k: v for k, v in form.items() if v not in (None, "") or k not in out})
    if moved.get("port") and "port" not in form:   # a port the install already fixed (alongside shell/service) stays
        out["port"] = int(moved["port"])
    return out


def undo(rt, moved: dict | None) -> None:
    """The install did not happen: the old copy gets its port back and runs again if it ran before. Every step is tried
    on its own, so one that fails (a busy disk, Runtipi restarting) never keeps the old copy stopped."""
    if not moved:
        return

    def step(fn):
        try:
            fn()
        except Exception:  # noqa: BLE001 - best effort per step; the old copy's own data is never touched
            pass
    if moved.get("dst"):
        # Never leave a copy of a sign-in behind that the old copy goes on renewing: a later install would start
        # with an already-used refresh token.
        step(lambda: ar._sh('rm -rf "$1"', moved["dst"] + "/data"))
    if moved.get("generated"):
        step(lambda: ar._sh('rm -f "$1"', moved["generated"]))
    if moved.get("env"):
        if moved.get("env_before") is not None:
            step(lambda: ar.rt_write(moved["env"], moved["env_before"], "600"))
        else:
            step(lambda: ar._sh('rm -f "$1"', moved["env"]))
    if moved.get("parked") and moved.get("port"):
        step(lambda: rt.req("PATCH", f"/app-lifecycle/{moved['from']}/update-config",
                            {**(moved.get("config") or {}), "port": int(moved["port"])}, timeout=120))
    if moved.get("was") == "running":
        step(lambda: rt.start(moved["from"]))
