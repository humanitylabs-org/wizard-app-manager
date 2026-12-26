"""An agent-built app's recipe in the shape stock Runtipi runs (wizard-health#42).

The App Manager (the Runtipi fork) finished a recipe while it started the app: it set `${APP_SOURCE_DIR}`, turned named
volumes into folders of the app and mounted the app's grants. Stock Runtipi does none of that. Store apps get it done
when the stock store is generated (wizard-app-store scripts/stock-store/compile.mjs); an app the owner's agent built on
this box is in no store, so the same steps run here. Keep the rules the same as compile.mjs.
"""
from __future__ import annotations

import copy
import re
import time
from pathlib import Path

VOLUME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
TYPE_CATEGORY = {"agent": "ai", "service": "utilities", "view": "media", "external": "network"}
GRANT_MOUNTS = ("${APP_DATA_DIR}/wizard:/wizard:ro", "${APP_DATA_DIR}/wizard-requests:/wizard-requests")
GRANT_ENV = {"WIZARD_GRANTS_FILE": "/wizard/grants.json",
             "WIZARD_CONNECTION_REQUESTS": "/wizard-requests/connections.json"}


class StockRecipeError(ValueError):
    pass


def _source_mount(runtipi_root: Path, source: Path) -> str:
    """Host path of the app's source copy, by Runtipi's own root variable when it lies under it (network.py's rule)."""
    try:
        return "${ROOT_FOLDER_HOST}/" + Path(source).relative_to(Path(runtipi_root)).as_posix()
    except ValueError:
        return str(source)


def _target(v) -> str:
    if isinstance(v, dict):
        return str(v.get("target") or "")
    return (str(v).split(":") + [""])[1]


def _origin(v) -> str:
    return str(v.get("source") or "") if isinstance(v, dict) else str(v).split(":")[0]


def _with_origin(v, origin: str):
    if isinstance(v, dict):
        return {**{k: x for k, x in v.items() if k != "volume"}, "type": "bind", "source": origin}
    return ":".join([origin, *str(v).split(":")[1:]])


def compose(doc: dict, runtipi_root: Path, source: Path) -> dict:
    """The compose file as stock Runtipi must get it; `source`: where packaging put the app's source copy."""
    doc = copy.deepcopy(doc)
    named = doc.pop("volumes", None) or {}
    for name, opts in named.items():
        if not VOLUME.fullmatch(str(name)) or (isinstance(opts, dict) and any(
                opts.get(k) for k in ("external", "driver", "driver_opts", "name"))):
            raise StockRecipeError(f"volume {name} is not the app's own plain volume")
    src = _source_mount(runtipi_root, source)
    for name, svc in (doc.get("services") or {}).items():
        if not isinstance(svc, dict):
            continue
        vols = []
        for v in svc.get("volumes") or []:
            origin = _origin(v)
            if _target(v) in ("/wizard", "/wizard-requests"):
                if origin != "${APP_DATA_DIR}" + _target(v):
                    raise StockRecipeError(f"{name}: {_target(v)} is reserved for the app's connections")
                continue
            if origin in named:
                v = _with_origin(v, "${APP_DATA_DIR}/volumes/" + origin)
            elif re.match(r"\$\{?APP_SOURCE_DIR\b", origin):
                v = _with_origin(v, re.sub(r"^\$\{?APP_SOURCE_DIR\}?", lambda _: src, origin))
            vols.append(v)
        svc["volumes"] = vols + list(GRANT_MOUNTS)
        env = svc.get("environment")
        if isinstance(env, list):
            svc["environment"] = [e for e in env if str(e).split("=", 1)[0] not in GRANT_ENV] + \
                [f"{k}={v}" for k, v in GRANT_ENV.items()]
        else:
            svc["environment"] = {**(env or {}), **GRANT_ENV}
        ports = svc.get("ports")
        if (svc.get("x-runtipi") or {}).get("is_main") and isinstance(ports, list):
            # Runtipi knows only `${APP_PORT}`: a default makes it publish the same port twice
            svc["ports"] = [re.sub(r"\$\{APP_PORT:-[0-9]+\}", "${APP_PORT}", p) if isinstance(p, str) else p
                            for p in ports]
    if "APP_SOURCE_DIR" in repr(doc):
        raise StockRecipeError("it uses ${APP_SOURCE_DIR} outside a plain mount")
    return doc


def config(cfg: dict, manifest: dict) -> dict:
    """config.json: Runtipi's category list is fixed, and an app from the future is refused."""
    now = int(time.time() * 1000)
    late = {k: now - 1000 for k in ("created_at", "updated_at") if isinstance(cfg.get(k), int) and cfg[k] >= now}
    return {**cfg, **late, "categories": [TYPE_CATEGORY.get(str(manifest.get("type") or "").lower(), "utilities")]}
