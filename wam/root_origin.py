"""The address Wizard is opened at, written the way a browser writes it (WAM#1923).

Tailscale Serve names every site `<host>:<port>`, also the one on 443. A browser never sends the default port, so the
Origin of a page on that site is `https://<host>`. `browser_origin` is the one place that turns an address into an
origin; `heal` corrects the apps whose saved address list still holds `https://<host>:443`, or lacks the root address
because Wizard was first served there after the app was installed (wizard-os#2030)."""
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


def _entries(value) -> list[str]:
    return [o.strip() for o in str(value or "").split(",") if o.strip()]


def unmatched(value) -> bool:
    """Whether the list names a root address only as `https://<host>:443`, which no browser sends."""
    have = set(_entries(value))
    return any(browser_origin(o) not in have for o in have if o.startswith("https://") and o.endswith(":443"))


def served_root(c) -> str:
    """`https://<host>` while Tailscale Serve opens Wizard there for the owner's own tailnet; "" when it does not, when
    the address is open to the internet (Funnel), or when Serve can't be read."""
    from . import cli, links
    try:
        host, port = cli.shell_address(c)
        config = links.serve_status()
        site = f"{host}:443"
        if (not host or site not in (config.get("Web") or {}) or (config.get("AllowFunnel") or {}).get(site)
                or 443 not in links.gateway_shell_ports(config, host, port)):
            return ""
        return browser_origin(site)
    except Exception as e:  # noqa: BLE001 - unreadable: no address is added this time
        print(f"note: whether Wizard is served at its root address was not read ({str(e)[:120]})", file=sys.stderr)
        return ""


def _wanted(value, root: str) -> str:
    """The list as it should be saved: `value` itself when nothing is wrong with it. `root` joins a list `wam` gave
    the app, known by another address of this box or the app's own loopback port in it. Any other list is the
    owner's own choice, and an empty one stays empty."""
    value = corrected(value) if unmatched(value) else str(value or "")
    have = _entries(value)
    if root and root not in have and any(o.startswith((f"{root}:", "http://127.0.0.1:")) for o in have):
        return ",".join([*have, root])
    return value


def heal(c, rt) -> list[str]:
    """Every installer run: give installed apps whose saved list names the root address with `:443`, or lacks it while
    Wizard is served there, the right one, and restart those that run with the old list (also when an earlier run
    saved the list but could not restart the app).
    Any other app is left alone. Never fails the caller. Returns the ids of the apps it restarted or corrected."""
    from . import cli
    try:
        ids = sorted(cli.installed_ids(rt))
    except Exception as e:  # noqa: BLE001 - nothing to read: nothing to change
        print(f"note: the apps' Wizard addresses were not checked ({str(e)[:120]})", file=sys.stderr)
        return []
    root = served_root(c)
    changed = []
    for app_id in ids:
        try:
            if _heal_app(c, rt, app_id, root):
                changed.append(app_id)
        except Exception as e:  # noqa: BLE001 - one app never stops the others
            print(f"note: {app_id}'s Wizard address was not corrected ({str(e)[:120]}); the next installer run tries "
                  "again", file=sys.stderr)
    for app_id, state in cli.recreate_apps(c, rt, changed).items() if changed else ():
        if state.startswith("error"):
            print(f"note: {app_id} has its corrected Wizard address but did not restart ({state}); the next installer "
                  "run tries again", file=sys.stderr)
    return changed


def _heal_app(c, rt, app_id: str, root: str) -> bool:
    """Correct one app's saved lists. True when it needs a restart to use them."""
    from . import boundary_apps, cli
    from .runtipi import read_env
    base = Path(c.runtipi_root)
    try:
        info = json.loads((base / "apps" / cli.STORE / app_id / "config.json").read_text())
    except (OSError, ValueError):
        return False
    lists = [f["env_variable"] for f in info.get("form_fields") or [] if cli.is_origin_list(f)]
    own = base / "user-config" / cli.STORE / app_id

    def env_of(path: Path) -> dict[str, str]:
        try:
            return read_env(path)
        except OSError:
            return {}
    form: dict = {}   # the app's settings in Runtipi
    wrote = False
    if lists:
        urn = f"{app_id}:{cli.STORE}"
        form = ((rt.app(urn) or {}).get("app") or {}).get("config") or {}
        fix = {k: v for k in lists if (v := _wanted(form.get(k), root)) != str(form.get(k) or "")}
        if fix:
            form = {**form, **fix}
            rt.req("PATCH", f"/app-lifecycle/{urn}/update-config", form, timeout=120)
            wrote = True
    user = env_of(own / "app.env")   # Runtipi lets a value here win over the settings
    generated = env_of(base / "app-data" / cli.STORE / app_id / "app.env")
    saved: dict[str, str] = {}   # what the app starts with next time
    for k in dict.fromkeys([*lists, TRUSTED]):
        if k not in user and form.get(k):
            saved[k] = form[k]
            continue
        # builder-made apps: the list `wam` gave at install, which an older box holds only in the generated file
        value = user[k] if k in user else generated.get(k, "") if k == TRUSTED else ""
        saved[k] = _wanted(value, root)
        if saved[k] != value:
            if k == TRUSTED:
                cli.keep_trusted_hosts(c, app_id)   # the host beside the origin, as an update would give it
                saved[k] = _wanted(env_of(own / "app.env").get(k) or value, root)
            cli.write_user_env(base, app_id, {k: saved[k]})
            wrote = True
    if wrote or not any(saved.values()):
        return wrote
    live = boundary_apps._container_env(app_id, cli.STORE)
    try:
        override = (own / "docker-compose.yml").read_text()
    except OSError:
        override = ""
    # A list written out in the app's compose override (not as `${KEY...}`) never follows the saved one: no restart
    # would change it.
    return any(v and live.get(k) and (k not in override or "${" + k in override) and _wanted(live[k], root) != live[k]
               for k, v in saved.items())
