"""The address Wizard is opened at, written the way a browser writes it (WAM#1923).

Tailscale Serve names every site `<host>:<port>`, also the one on 443. A browser never sends the default port, so the
Origin of a page on that site is `https://<host>`. `browser_origin` is the one place that turns an address into an
origin; `heal` corrects the apps whose saved address list still holds `https://<host>:443`."""
import json
import sys
from pathlib import Path

TRUSTED = "WIZARD_TRUSTED_ORIGINS"


def browser_origin(address: str) -> str:
    """`<host>:443` or `https://<host>:443[/]` -> `https://<host>`; any other port or scheme is kept."""
    origin = (address if "://" in address else f"https://{address}").rstrip("/")
    return origin.removesuffix(":443") if origin.startswith("https://") else origin


def corrected(value) -> str:
    """A comma-separated origin list with each entry as a browser sends it, without doubles."""
    return ",".join(dict.fromkeys(browser_origin(o.strip()) for o in str(value or "").split(",") if o.strip()))


def unmatched(value) -> bool:
    """Whether the list names a root address only as `https://<host>:443`, which no browser sends."""
    have = {o.strip() for o in str(value or "").split(",") if o.strip()}
    return any(browser_origin(o) not in have for o in have if o.startswith("https://") and o.endswith(":443"))


def heal(c, rt) -> list[str]:
    """Every installer run: give installed apps whose saved list names the root address with `:443` the right one, and
    restart those that run with the old list (also when an earlier run saved the list but could not restart the app).
    Any other app is left alone. Never fails the caller. Returns the ids of the apps it restarted or corrected."""
    from . import cli
    try:
        ids = sorted(cli.installed_ids(rt))
    except Exception as e:  # noqa: BLE001 - nothing to read: nothing to change
        print(f"note: the apps' Wizard addresses were not checked ({str(e)[:120]})", file=sys.stderr)
        return []
    changed = []
    for app_id in ids:
        try:
            if _heal_app(c, rt, app_id):
                changed.append(app_id)
        except Exception as e:  # noqa: BLE001 - one app never stops the others
            print(f"note: {app_id}'s Wizard address was not corrected ({str(e)[:120]}); the next installer run tries "
                  "again", file=sys.stderr)
    for app_id, state in cli.recreate_apps(c, rt, changed).items() if changed else ():
        if state.startswith("error"):
            print(f"note: {app_id} has its corrected Wizard address but did not restart ({state}); the next installer "
                  "run tries again", file=sys.stderr)
    return changed


def _heal_app(c, rt, app_id: str) -> bool:
    """Correct one app's saved lists. True when it needs a restart to use them."""
    from . import boundary_apps, cli
    from .runtipi import read_env
    root = Path(c.runtipi_root)
    try:
        info = json.loads((root / "apps" / cli.STORE / app_id / "config.json").read_text())
    except (OSError, ValueError):
        return False
    lists = [f["env_variable"] for f in info.get("form_fields") or [] if cli.is_origin_list(f)]
    saved: dict[str, str] = {}   # what the app starts with next time
    wrote = False
    if lists:
        urn = f"{app_id}:{cli.STORE}"
        config = ((rt.app(urn) or {}).get("app") or {}).get("config") or {}
        fix = {k: corrected(config[k]) for k in lists if unmatched(config.get(k))}
        if fix:
            rt.req("PATCH", f"/app-lifecycle/{urn}/update-config", {**config, **fix}, timeout=120)
            wrote = True
        saved = {k: fix.get(k, config.get(k)) for k in lists}
    for folder in ("user-config", "app-data"):   # builder-made apps: the list `wam` gave at install, no form field
        try:
            env = read_env(root / folder / cli.STORE / app_id / "app.env")
        except OSError:
            continue
        if env.get(TRUSTED):
            if unmatched(env[TRUSTED]):
                cli.write_user_env(root, app_id, {TRUSTED: corrected(env[TRUSTED])})
                wrote = True
            saved[TRUSTED] = corrected(env[TRUSTED])
            break   # Runtipi lets the user-config value win
    if wrote or not any(saved.values()):
        return wrote
    live = boundary_apps._container_env(app_id, cli.STORE)
    return any(unmatched(live.get(k)) and not unmatched(v) for k, v in saved.items())
