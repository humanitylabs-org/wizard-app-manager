"""App-to-app network isolation: the declared connections are the only paths between Wizard apps.

Stock Runtipi puts every app's main service on one shared Docker network (`runtipi_tipi_main_network`), so any app
can open a connection to any other. Here the network topology is the access control (wizard-os spec/PERMISSIONS.md,
layer 1, per-connection form):

- `wizard-app-<id>`: the app's own bridge (not internal). Its internet access and its published loopback port.
  Only that app's services are on it.
- `wizard-link-<consumer>--<provider>`: one internal network per declared connection, holding exactly the
  consumer's services and the provider's main service, which answers there as `<provider id>` (and its compose
  service name). Two consumers of the same provider sit on different links, so they cannot reach each other.
- `wizard-gw-<id>` (only when the gateway runs in a container, i.e. a fresh box): the shell, the Agent Service and
  the agent join every app's gateway network, so the tool gateway keeps its `http://<id>:<port>` addresses. Alongside
  boxes run the gateway on the host network and reach apps on their published 127.0.0.1 ports, which never change.
- `wizard-core` (fresh boxes): the shell, the Agent Service and the agent among themselves.

A connection is declared by the consumer's wizard.md `uses:` (an app id or a slot), `requires.models/services`
(the Connection Router), or an approved app grant. Nothing else connects two apps: an undeclared pair has no shared
network, which Docker enforces. No secrets are involved.

The topology lives in each app's stock Runtipi user-config compose override (a block marked `x-wizard-networks`, the
rest of the file is kept), so every start, restart, update and reboot that Runtipi does keeps it. `reconcile` writes
those blocks, creates/removes the networks, connects/disconnects running containers live where that is enough, and
restarts (through the App Manager API) only the apps that still sit on the shared network. `disable` undoes all of it.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import yaml

from . import kinds
from .wizardmd import HOST_PATH

SHARED = "tipi_main_network"                 # Runtipi's logical name for the shared network in generated composes
SHARED_DOCKER = "runtipi_tipi_main_network"  # and its Docker name (RUNTIPI_DOCKER_NETWORK can change it)
APP_PREFIX, LINK_PREFIX, GW_PREFIX, CORE_NET = "wizard-app-", "wizard-link-", "wizard-gw-", "wizard-core"
MESH_NET = "wizard-mesh"                       # open mode: every app that may reach every other app (docs/APP_NETWORKS.md)
MESH_PREFIXLEN = 22                            # room for ~1000 app services on the one mesh network
MODES = ("open", "declared")                   # declared (default): apps reach only what they are connected to
LABEL = "org.wizard-os.network"              # kind: app | link | gateway | core
MARK = "x-wizard-networks"                   # top-level key in the override: what wam set (so it can be removed)
HEADER = "# App networks: the block marked x-wizard-networks is written by wam (`wam network reconcile`).\n"
POOL, PREFIXLEN = "10.255.0.0/16", 27        # outside Runtipi's 10.128-10.254 app subnets and Docker's defaults
CORE_SLOTS = ("shell", "agent-service", "agent")
LEGACY_BUNDLE = "wizard-shell"
ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


class NetworkError(RuntimeError):
    pass


OURS = re.compile(r"(?:wizard-(?:app|link|gw)-[a-z0-9-]+|wizard-core|wizard-mesh)")


def ours(name: str) -> bool:
    """A network wam manages. Compose project networks of apps whose id starts with `wizard-` look similar
    (`wizard-claude_wizardapps_wizard-claude_wizardapps_network`) but always contain an underscore."""
    return bool(OURS.fullmatch(name))


# ---------------------------------------------------------------- tag-preserving YAML (overrides use !reset/!override)

class _Tagged:
    def __init__(self, tag: str, value):
        self.tag, self.value = tag, value

    def __eq__(self, other):
        return isinstance(other, _Tagged) and (self.tag, self.value) == (other.tag, other.value)


class _Loader(yaml.SafeLoader):
    pass


class _Dumper(yaml.SafeDumper):
    pass


def _tagged(loader, tag, node):
    make = {yaml.ScalarNode: loader.construct_scalar, yaml.SequenceNode: loader.construct_sequence,
            yaml.MappingNode: loader.construct_mapping}[type(node)]
    return _Tagged(tag, make(node, deep=True) if not isinstance(node, yaml.ScalarNode) else make(node))


def _represent(dumper, value):
    node = dumper.represent_data(value.value)
    node.tag = value.tag
    return node


_Loader.add_multi_constructor("!", lambda loader, tag, node: _tagged(loader, "!" + tag, node))
_Dumper.add_representer(_Tagged, _represent)


def load_yaml(text: str):
    return yaml.load(text, Loader=_Loader)


def dump_yaml(doc) -> str:
    return yaml.dump(doc, Dumper=_Dumper, sort_keys=False, default_flow_style=False)


def same_override(before: str | None, doc) -> bool:
    """Does an override already say exactly this, whatever the order of its blocks? Three writers share the file (the
    networks here, the shares and one-shot jobs in stock_grants.py) and each puts its own block last. Compared as text,
    each saw the other's order as a change and rewrote it, and an app with a one-shot job (Messenger, the ChatGPT
    connection) was restarted for it every 10 minutes and whenever an app's folder changed (#1846)."""
    return before is not None and load_yaml(before) == doc


def _plain(v):
    return v.value if isinstance(v, _Tagged) else v


# ---------------------------------------------------------------- settings

def _cfg(home: Path) -> dict:
    try:
        cfg = json.loads((home / "app-manager.json").read_text())
    except (OSError, ValueError):
        cfg = {}
    return cfg if isinstance(cfg, dict) else {}


def _save_cfg(home: Path, cfg: dict) -> None:
    p = home / "app-manager.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2) + "\n")
    tmp.replace(p)


def enabled(home: Path) -> bool:
    """On unless switched off: WIZARD_APP_ISOLATION=0, or app-manager.json `app_isolation: false` (`wam network off`)."""
    env = os.environ.get("WIZARD_APP_ISOLATION")
    if env is not None and env.strip() != "":
        return env.strip().lower() not in ("0", "false", "off", "no")
    return _cfg(home).get("app_isolation") is not False


def set_enabled(home: Path, on: bool) -> None:
    cfg = _cfg(home)
    if on:
        cfg.pop("app_isolation", None)
    else:
        cfg["app_isolation"] = False
    _save_cfg(home, cfg)


def host_access_allowed(home: Path) -> set[str]:
    """Apps the owner allowed to escape isolation (`wam install <id> --allow-host-access`, `wam network allow <id>`)."""
    got = _cfg(home).get("host_access_allowed") or []
    return {str(x) for x in got if isinstance(x, str) and ID.fullmatch(x)}


def set_host_access_allowed(home: Path, app_id: str, on: bool) -> None:
    if not ID.fullmatch(app_id):
        raise NetworkError(f"not an app id: {app_id}")
    cfg = _cfg(home)
    have = host_access_allowed(home)
    have = have | {app_id} if on else have - {app_id}
    if have:
        cfg["host_access_allowed"] = sorted(have)
    else:
        cfg.pop("host_access_allowed", None)
    _save_cfg(home, cfg)


# The App Manager (Runtipi fork, packages/backend/src/modules/docker/wizard-networks.ts) reads this before every
# `compose up` of a Wizard app, whoever asked for it (wam, the App Store views, Runtipi's own UI): with isolation on it
# never puts an app's unexposed services on the shared network and refuses networks the app does not own, unless
# the owner allowed that app. Missing file = isolation on, nothing allowed (fail closed).
POLICY_FILE = "wizard-app-networks.json"


def policy_path(runtipi_root: Path) -> Path:
    return Path(runtipi_root) / "user-config" / POLICY_FILE


def write_policy(c, on: bool) -> bool:
    """Mirror wam's switch and the owner's host-access allowances where the App Manager enforces them."""
    p = policy_path(c.runtipi_root)
    body = json.dumps({"schema": 1, "enabled": bool(on), "allow_host_access": sorted(host_access_allowed(c.home))},
                      indent=2) + "\n"
    if p.is_file() and p.read_text() == body:
        return False
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".wam-tmp")
    tmp.write_text(body)
    os.chmod(tmp, 0o644)
    tmp.replace(p)
    return True


def pool(home: Path) -> ipaddress.IPv4Network:
    try:
        cfg = json.loads((home / "app-manager.json").read_text())
    except (OSError, ValueError):
        cfg = {}
    return ipaddress.IPv4Network(str(cfg.get("network_pool") or POOL))


# ---------------------------------------------------------------- names

def link_name(consumer: str, provider: str) -> str:
    """One name per (consumer, provider), never shared by two pairs. App ids may contain `--` themselves
    (`alpha--beta`→`charlie` vs `alpha`→`beta--charlie`), so the readable form is used only when it can be split one
    way; otherwise the name is a hash of the pair (which never contains `--`, so it can't equal a readable name)."""
    if "--" not in consumer and "--" not in provider and not consumer.endswith("-") and not provider.startswith("-"):
        return f"{LINK_PREFIX}{consumer}--{provider}"
    import hashlib
    digest = hashlib.sha256((consumer + "\0" + provider).encode()).hexdigest()[:24]
    return f"{LINK_PREFIX}h-{digest}"


def app_net(app_id: str) -> str:
    return f"{APP_PREFIX}{app_id}"


def gw_net(app_id: str) -> str:
    return f"{GW_PREFIX}{app_id}"


# ---------------------------------------------------------------- host access (installer gate)

# Docker's default capability set: an app may add these without escaping isolation (Messenger's init step adds
# CHOWN/DAC_OVERRIDE/FOWNER). Any other `cap_add` is host access.
SAFE_CAPS = {"AUDIT_WRITE", "CHOWN", "DAC_OVERRIDE", "FOWNER", "FSETID", "KILL", "MKNOD", "NET_BIND_SERVICE", "NET_RAW",
             "SETFCAP", "SETGID", "SETPCAP", "SETUID", "SYS_CHROOT"}
BENIGN_HOST_FILES = {"/etc/localtime", "/etc/timezone"}      # only when mounted read-only

def network_escapes(compose: dict, app_id: str | None = None, store: str = "wizardapps") -> list[str]:
    """Networks in a recipe that are not the app's own: a pre-existing (`external`) network, a fixed Docker `name`
    outside the app's compose project (another app's network, `runtipi_tipi_main_network`, a reserved Wizard network),
    a non-bridge driver, or a service on Docker's default bridge or in another container's namespace. Any of them
    would let the app reach apps it never declared, so it is refused unless the owner allows host access.
    Same rule as the App Manager's start-time gate (packages/backend/src/modules/docker/wizard-networks.ts)."""
    out = []
    own = f"{app_id}_{store}_" if app_id else None
    top = (compose.get("networks") or {}) if isinstance(compose, dict) else {}
    for key, d in (top.items() if isinstance(top, dict) else []):
        if str(key) == SHARED:   # Runtipi's own entry: the builder rewrites it, and wam strips it from isolated apps
            continue
        d = _plain(d) or {}
        d = d if isinstance(d, dict) else {}
        ext = _plain(d.get("external"))
        name = str(_plain(d.get("name")) or (ext.get("name") if isinstance(ext, dict) else "") or "")
        driver = str(_plain(d.get("driver")) or "")
        if ours(name) or ours(str(key)):
            out.append(f"network {key}: attaches to the reserved Wizard network {name or key} (reaches other apps)")
        elif ext:
            out.append(f"network {key}: attaches to the existing network {name or key}, which this app does not own "
                       "(reaches other apps)")
        elif name and not (own and name.startswith(own)):
            out.append(f"network {key}: uses the fixed Docker name {name}, outside this app (another app or Runtipi "
                       "can share it)")
        if driver and driver != "bridge":
            out.append(f"network {key}: driver {driver} (not an app-private bridge)")
    for name, s in ((compose.get("services") or {}) if isinstance(compose, dict) else {}).items():
        s = _plain(s)
        if not isinstance(s, dict):
            continue
        mode = str(_plain(s.get("network_mode")) or "").lower()
        if mode == "host":
            out.append(f"{name}: network_mode: host (shares the server's network, bypasses app isolation)")
        elif mode.startswith("container:"):   # another container's namespace (e.g. runtipi's); service: stays allowed
            out.append(f"{name}: network_mode: {mode} (shares another container's network, bypasses app isolation)")
        elif mode == "bridge" or mode == "default":
            out.append(f"{name}: network_mode: {mode} (Docker's default bridge, shared with other containers)")
    return out


def host_access(compose: dict | str, app_id: str | None = None, store: str = "wizardapps") -> list[str]:
    """What in a recipe escapes app isolation: host networking, networks the app does not own, privileged mode,
    the container runtime socket."""
    if isinstance(compose, str):
        try:
            compose = load_yaml(compose) or {}
        except yaml.YAMLError as e:
            return [f"compose does not parse ({str(e)[:80]})"]
    out = network_escapes(compose, app_id, store)
    for name, s in ((compose.get("services") or {}) if isinstance(compose, dict) else {}).items():
        s = _plain(s)
        if not isinstance(s, dict):
            continue
        if _plain(s.get("privileged")) is True:
            out.append(f"{name}: privileged (full control of the server)")
        for v in _plain(s.get("volumes")) or []:
            src = v.split(":")[0] if isinstance(v, str) else str((v or {}).get("source", ""))
            if any(x in src for x in ("docker.sock", "containerd.sock", "podman.sock")):
                out.append(f"{name}: mounts the container runtime socket {src} (controls every app)")
    return out


def _has_var(value) -> bool:
    return "$" in str(_plain(value))


def _split_volume(v: str) -> list[str]:
    """`src:dst[:mode]` split on the colons that are not inside a `${VAR:-default}`."""
    out, depth, cur = [], 0, ""
    for ch in v:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth = max(0, depth - 1)
        if ch == ":" and depth == 0:
            out.append(cur); cur = ""
        else:
            cur += ch
    return out + [cur]


# `${NAME:-}` or `${NAME:-${APP_DATA_DIR}/x}`: an optional folder the owner may point somewhere through the install
# form, defaulting to nothing or to the app's own data. The recipe itself asks for no host access; WHAT the form
# is set to is a separate input (spec follow-up), so it is not read here.
_OPTIONAL_FOLDER = re.compile(r"^\$\{[A-Za-z_][A-Za-z0-9_]*:-(\$\{APP_DATA_DIR\}(/[^$:{}]*)?)?\}$")


def _own_path(src: str, mode: str, own) -> bool:
    """A Wizard app's own release folder (read-only), or an agent app's own agent folder, as an ABSOLUTE path (what the
    box's checkout writes into a pinned recipe; the `${ROOT_FOLDER_HOST}/...` spelling is covered by _RUNTIPI_PATH).
    `own` = (runtipi_root, app_id, store); another app's folder, a `..`, or a writable release never matches."""
    if not own or ".." in re.split(r"[/\\]", src):
        return False
    root, app_id, store = own
    s = src.replace("${ROOT_FOLDER_HOST}", str(root).rstrip("/")) if src.startswith("${ROOT_FOLDER_HOST}/") else src
    base = str(root).rstrip("/")
    release = f"{base}/repos/{store}/apps/{app_id}/"
    if s.startswith(release) and "ro" in mode.split(","):
        return not re.search(r"\$(?!\{[A-Z0-9_]+\})", s[len(release):])
    agent = f"{base}/app-data/wizard-os/agents/"
    if app_id.startswith("agent-") and s.startswith(agent + app_id.removeprefix("agent-") + "/") and "$" not in s[len(agent):]:
        return True
    return False


# Paths under the variables Runtipi itself sets for every app (never an install-form value). Wizard's own recipes mount
# the owner's media folders and their own source folders through these today, so `media/` and `.wizard-source/` are the
# existing store model, not something this gate changes (spec follow-up: bring folder sharing under the owner-device
# gate). Every other path under ROOT_FOLDER_HOST (user-config, apps, state, traefik, other apps' data, the root itself)
# IS host access: it reaches the policy files and the other apps. A `..` is refused first.
_RUNTIPI_PATH = re.compile(r"^\$\{?(?:APP_DATA_DIR\}?(?:/[^$]*)?"
                           r"|ROOT_FOLDER_HOST\}?/media(?:/[^$]*)?)$")
# Read-only only: a writable source folder lets the app rewrite its own compose file or the source Wizard builds from.
_RUNTIPI_RO_PATH = re.compile(r"^\$\{?(?:APP_SOURCE_DIR\}?(?:/[^$]*)?|ROOT_FOLDER_HOST\}?/app-data/\.wizard-source(?:/[^$]*)?)$")
# A recipe built from the source folder Wizard itself pins for it (`<root>/app-data/.wizard-source/<store>/<app>@<sha>`).
_WIZARD_SOURCE = re.compile(r"^(?:\$\{ROOT_FOLDER_HOST\})?/app-data/\.wizard-source/[a-z0-9-]+/[a-z0-9-]+@[0-9a-f]{6,40}/?$")
# Shared by wizard-claude and the agent apps by design (the Claude login), named so nothing else is waved through.
SHARED_VOLUMES = {"claude-login"}
RESERVED_VARS = {"APP_DATA_DIR", "APP_SOURCE_DIR", "ROOT_FOLDER_HOST"}


def _bind_risk(src: str, mode: str, own) -> str | None:
    """Why a bind-mount source reaches outside the app's own folder, else None. A relative path stays in the app's
    folder; `${APP_DATA_DIR}/...` is the app's data. Anything else (absolute, `~`, `..`, another variable) is the host."""
    if not src:
        return None
    if _own_path(src, mode, own):
        return None
    if any(x in src for x in ("docker.sock", "containerd.sock", "podman.sock")):
        return f"mounts the container runtime socket {src} (controls every app)"
    if src.startswith(("/", "~")):
        if src in BENIGN_HOST_FILES and "ro" in mode.split(","):
            return None
        note = "includes the owner's files" if src == "/" or HOST_PATH.match(src) else "outside this app's own data"
        return f"mounts the host path {src} ({note})"
    if ".." in re.split(r"[/\\]", src):
        return f"mounts {src}, which climbs out of the app's folder"
    if "$" in src and _RUNTIPI_RO_PATH.match(src) and ".." not in re.split(r"[/\\]", src):
        return None if "ro" in mode.split(",") else f"mounts {src} read-write (an app could rewrite its own recipe or the source Wizard builds from)"
    if "$" in src and not _RUNTIPI_PATH.match(src) and not _OPTIONAL_FOLDER.match(src):
        return f"mounts {src}, a variable path that cannot be checked"
    return None


def _deploy_devices(svc: dict) -> bool:
    d = _plain(svc.get("deploy"))
    r = _plain(d.get("resources")) if isinstance(d, dict) else None
    r = _plain(r.get("reservations")) if isinstance(r, dict) else None
    return bool(isinstance(r, dict) and _plain(r.get("devices")))


def substitute(text: str, values: dict | None) -> str:
    """Fill `${NAME}` / `${NAME:-default}` / `${NAME-default}` / `$NAME` with the values the installer was GIVEN (an
    agent's `--set NAME=...`), so what is checked is what would run. The variables Runtipi sets are never overridable."""
    for name, value in (values or {}).items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(name)) or name in RESERVED_VARS:
            continue
        text = re.sub(r"\$\{" + re.escape(name) + r"(?::?-[^{}]*(?:\$\{[^{}]*\}[^{}]*)*)?\}|\$" + re.escape(name) + r"\b",
                      lambda m: str(value).replace("\\", "\\\\"), text)
    return text


def owner_host_access(compose: dict | str, app_id: str | None = None, store: str = "wizardapps", runtipi_root=None,
                values: dict | None = None) -> list[str]:
    """What in a recipe escapes app isolation: host networking and other host namespaces, networks the app does not
    own, privileged mode, the container runtime socket, host folders (including /home), host devices, Linux
    capabilities beyond Docker's defaults, weakened confinement, mounts through another container or a top-level
    secret/config file, and anything that cannot be checked (variables in the fields that matter, `include`/`extends`).
    `runtipi_root`: lets an app mount its OWN release folder read-only and an agent app its own agent folder."""
    if isinstance(compose, str):
        try:
            compose = load_yaml(substitute(compose, values)) or {}
        except yaml.YAMLError as e:
            return [f"compose does not parse ({str(e)[:80]})"]
    if not isinstance(compose, dict):
        return ["compose is not a mapping (cannot be checked)"]
    out = network_escapes(compose, app_id, store)
    if "include" in compose:
        out.append("include: pulls in recipe files this check does not read")
    for kind in ("secrets", "configs"):
        for key, d in (_plain(compose.get(kind)) or {}).items() if isinstance(_plain(compose.get(kind)), dict) else []:
            f = str((_plain(d) or {}).get("file", "")) if isinstance(_plain(d), dict) else ""
            if f.startswith(("/", "~")) or ".." in f.split("/") or "$" in f:
                out.append(f"{kind} {key}: reads the host file {f}")
    for key, d in (_plain(compose.get("volumes")) or {}).items() if isinstance(_plain(compose.get("volumes")), dict) else []:
        d = _plain(d)
        if isinstance(d, dict) and key not in SHARED_VOLUMES and (_plain(d.get("external")) not in (None, False, "false") or d.get("name")):
            out.append(f"volume {key}: a volume this app does not own (external or fixed name: reaches another app's data)")
        opts = _plain(d.get("driver_opts")) if isinstance(d, dict) else None
        if isinstance(opts, dict) and str(_plain(opts.get("device")) or "").startswith(("/", "~", "$")):
            out.append(f"volume {key}: binds the host path {_plain(opts['device'])}")
    for name, s in ((compose.get("services") or {}) if isinstance(compose.get("services"), dict) else {}).items():
        s = _plain(s)
        if not isinstance(s, dict):
            continue
        if "extends" in s:
            out.append(f"{name}: extends another recipe this check does not read")
        if _plain(s.get("privileged")) is True or (isinstance(_plain(s.get("privileged")), str) and
                                                      (_has_var(s.get("privileged")) or str(_plain(s["privileged"])).lower() in ("true", "yes", "1"))):
            out.append(f"{name}: privileged (full control of the server)")
        for k in ("pid", "ipc", "userns_mode", "uts", "cgroup", "cgroupns_mode", "network_mode"):
            v = str(_plain(s.get(k)) or "").lower()
            if k != "network_mode" and (v == "host" or v.startswith("container:")
                                        or (v.startswith("service:") and v[8:] not in (compose.get("services") or {}))):
                out.append(f"{name}: {k}: {v} (shares the server's or another container's {k} namespace)")
            elif _has_var(s.get(k)):
                out.append(f"{name}: {k} is a variable (cannot be checked)")
        b = _plain(s.get("build"))
        if b:
            ctxs = [b] if isinstance(b, str) else [_plain(b.get("context")), _plain(b.get("dockerfile")),
                                                   *[_plain(v) for v in (_plain(b.get("additional_contexts")) or {}).values()
                                                     if isinstance(_plain(b.get("additional_contexts")), dict)]]
            for ctx in ctxs:
                if ctx and not _WIZARD_SOURCE.match(str(ctx)) and (str(ctx).startswith(("/", "~")) or ".." in re.split(r"[/\\]", str(ctx)) or "$" in str(ctx)
                            or re.match(r"^[a-z][a-z0-9+.-]*://|^(docker-image|service):", str(ctx))):
                    out.append(f"{name}: build reads {ctx}, outside the app")
        ef = _plain(s.get("env_file"))
        for f in ([ef] if isinstance(ef, (str, dict)) else (ef or [])):
            f = str((_plain(f).get("path") if isinstance(_plain(f), dict) else _plain(f)) or "")
            if f.startswith(("/", "~")) or ".." in re.split(r"[/\\]", f) or "$" in f:
                out.append(f"{name}: env_file {f} is outside the app")
        if _plain(s.get("volumes_from")):
            out.append(f"{name}: volumes_from (mounts another container's volumes)")
        for cap in _plain(s.get("cap_add")) or []:
            if _has_var(cap):
                out.append(f"{name}: cap_add is a variable (cannot be checked)")
                continue
            c = str(_plain(cap)).upper().removeprefix("CAP_")
            if c not in SAFE_CAPS:
                out.append(f"{name}: cap_add {c} (a Linux capability beyond Docker's defaults)")
        if _plain(s.get("devices")) or _plain(s.get("device_cgroup_rules")) or _plain(s.get("gpus")):
            out.append(f"{name}: host devices")
        if _deploy_devices(s):
            out.append(f"{name}: host devices (deploy reservation)")
        for o in _plain(s.get("security_opt")) or []:
            if str(_plain(o)).lower().replace("=", ":") not in ("no-new-privileges", "no-new-privileges:true"):
                out.append(f"{name}: security_opt {o} (changes container confinement)")
        for v in _plain(s.get("volumes")) or []:
            v = _plain(v)
            if isinstance(v, str):
                parts = _split_volume(v)
                src, mode = parts[0], (parts[2] if len(parts) > 2 else "")
            elif isinstance(v, dict) and str(_plain(v.get("type")) or "bind") == "bind":
                src, mode = str(_plain(v.get("source")) or ""), "ro" if _plain(v.get("read_only")) else ""
            else:
                continue
            why = _bind_risk(src, mode, (runtipi_root, app_id, store) if runtipi_root and app_id else None)
            if why:
                out.append(f"{name}: {why}")
    return out


# ---------------------------------------------------------------- reading what is installed (files only)

def _front(text: str) -> dict:
    m = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    try:
        return (yaml.safe_load(m.group(1)) or {}) if m else {}
    except yaml.YAMLError:
        return {}


def _service_nets(svc: dict) -> dict:
    nets = _plain(svc.get("networks")) or {}
    if isinstance(nets, list):
        return {str(n): {} for n in nets}
    return {str(k): (_plain(v) or {}) for k, v in nets.items()} if isinstance(nets, dict) else {}


def override_path(runtipi_root: Path, store: str, app_id: str) -> Path:
    return Path(runtipi_root) / "user-config" / store / app_id / "docker-compose.yml"


def source_services(doc: dict) -> dict:
    """Match ComposeBuilder: active-architecture mappings merge, arrays replace."""
    import copy
    services = copy.deepcopy(_plain(doc.get("services")) or {})
    overrides = (_plain(doc.get("x-runtipi")) or {}).get("overrides") or []
    if not overrides:
        return services
    from .test_catalog import host_architecture
    architecture = host_architecture()
    override = next((o for o in overrides if o.get("architecture") == architecture), {})

    def merge(base, incoming):
        if isinstance(base, dict) and isinstance(incoming, dict):
            result = copy.deepcopy(base)
            for key, value in incoming.items():
                result[key] = merge(result.get(key), value)
            return result
        return copy.deepcopy(incoming)

    return merge(services, override.get("services") or {})


def read_app(runtipi_root: Path, store: str, app_id: str, fresh: bool = False) -> dict | None:
    """One installed (or about-to-be-installed) Wizard app as the planner needs it. Prefers the compose Runtipi
    generated (what actually runs), else the recipe from the installed or store copy (before the first install)."""
    root = Path(runtipi_root)
    installed, stored = root / "apps" / store / app_id, root / "repos" / store / "apps" / app_id
    if installed.is_dir():
        os.listdir(installed)   # PermissionError for a folder this user can't enter (#1053); read_apps holds the app
    wm = next((d / "wizard.md" for d in (installed, stored) if (d / "wizard.md").is_file()), None)
    gen = installed / "docker-compose.generated.yml"
    order = (stored, installed) if fresh else (installed, stored)   # fresh: the recipe an update is about to apply
    recipe = next((d / "docker-compose.yml" for d in order if (d / "docker-compose.yml").is_file()), None)
    if fresh:
        wm = next((d / "wizard.md" for d in order if (d / "wizard.md").is_file()), None)
    if not recipe:
        return None
    try:
        rdoc = load_yaml(recipe.read_text()) or {}
        gdoc = load_yaml(gen.read_text()) if gen.is_file() and not fresh else None
    except (OSError, yaml.YAMLError) as e:
        return {"id": app_id, "custom": f"compose does not parse ({str(e)[:80]})", "services": {}, "uses": []}
    w = _front(wm.read_text()) if wm else {}
    req = w.get("requires") if isinstance(w.get("requires"), dict) else {}
    rsvcs = source_services(rdoc)
    multi = len([s for s in rsvcs.values() if s]) > 1
    services = {}
    for name, rs in rsvcs.items():
        rs = _plain(rs) or {}
        xr = _plain(rs.get("x-runtipi")) or {}
        gs = _plain(((gdoc or {}).get("services") or {}).get(name)) or {}
        nm = str(_plain(rs.get("network_mode")) or _plain(gs.get("network_mode")) or "")
        if gdoc is not None and gs:
            # Only networks the installed recipe defines (plus Runtipi's own): a generated compose can be stale, e.g.
            # written for an update the App Manager then refused, and must never carry a foreign network into the
            # override (seen live: a refused `sneak` attachment reappeared as `sneak: null` and broke the app).
            own = {str(k) for k in (rdoc.get("networks") or {})} | {f"{app_id}_{store}_network", SHARED}
            nets = {k: v for k, v in _service_nets(gs).items() if k in own}
        else:   # what Runtipi's compose builder will generate (compose.builder.ts buildService)
            nets = {} if nm else _service_nets(rs)
            if not nm and multi:
                nets[f"{app_id}_{store}_network"] = {"gw_priority": 0}
            if not nm and (xr.get("is_main") or xr.get("add_to_main_network")):
                nets[SHARED] = {"gw_priority": 1}
        labels = _plain(gs.get("labels")) or {}
        if isinstance(labels, list):
            labels = dict(str(x).split("=", 1) for x in labels if "=" in str(x))
        top = (gdoc or rdoc).get("networks") or {}

        def docker_name(logical: str) -> str:
            d = _plain(top.get(logical)) or {}
            return str(d.get("name")) if isinstance(d, dict) and d.get("name") else f"{app_id}_{store}_{logical}"
        services[name] = {
            "docker_networks": sorted(docker_name(k) for k in nets if k != SHARED),
            "main": xr.get("is_main") is True,
            "internal_port": xr.get("internal_port"),
            "source_network_mode_present": "network_mode" in rs,
            "on_shared": SHARED in nets or bool(xr.get("is_main") or xr.get("add_to_main_network")) and not nm,
            "network_mode": nm,
            "networks": {k: v for k, v in nets.items()},
            "exposed": str(labels.get("traefik.enable", "")).lower() == "true",
        }
    uses = [str(u) for u in (w.get("uses") or []) if isinstance(u, str)]
    rf = w.get("renamed_from")
    # An update's pre-update override lists the NEW recipe's networks, but Runtipi's update `stop` (and its rollback)
    # still read the installed generated compose, which may not define them: Compose then refuses the whole project
    # (#520). Remember the app-own networks only the incoming recipe defines, so the override declares them too.
    carry = {}
    if fresh and gen.is_file():
        try:
            installed_nets = (load_yaml(gen.read_text()) or {}).get("networks") or {}
        except (OSError, yaml.YAMLError):
            installed_nets = None
        if isinstance(installed_nets, dict):
            for k, v in (rdoc.get("networks") or {}).items():
                v = _plain(v)
                if str(k) not in installed_nets and str(k) != SHARED and (v is None or isinstance(v, dict)):
                    carry[str(k)] = dict(v or {})
            # Runtipi's own per-app network: it adds `<app>_<store>_network` only to apps with more than one
            # service, so an app that grows a second service in an update (Calendar 19 -> 33, Mail 20 -> 30) names
            # a network the installed one-service compose never declared (#1021). Runtipi sets its subnet when it
            # writes the new generated compose; until then a plain declaration keeps the project valid.
            own_net = f"{app_id}_{store}_network"
            if own_net not in installed_nets and any(own_net in s["networks"] for s in services.values()):
                carry.setdefault(own_net, {})
    out = {"id": app_id, "name": w.get("name") or app_id, "uses": uses, "provides": [str(p) for p in w.get("provides") or []],
           "renamed_from": [str(x) for x in (rf if isinstance(rf, list) else [rf] if isinstance(rf, str) else [])],
           "router": bool(req.get("models") or req.get("services")), "services": services, "custom": None,
           "host_access": host_access(rdoc, app_id, store), "wizard": kinds.fields(w), "carry_networks": carry}
    taken = sorted({n for s in services.values() for n in s["docker_networks"] if ours(n)})
    if taken:   # a recipe must never attach itself to a link or gateway network: refused at install, never isolated
        out["custom"] = f"its compose attaches to reserved Wizard networks ({', '.join(taken)})"
        out["host_access"].append(f"attaches to reserved Wizard networks: {', '.join(taken)}")
    escapes = [e for e in network_escapes(rdoc, app_id, store) if "network_mode: host " not in e]
    if escapes and not out["custom"]:   # networks it does not own: refused at install/start, never reported isolated
        out["custom"] = "its compose attaches to networks outside the app: " + "; ".join(escapes)[:300]
    ov = override_path(root, store, app_id)
    if ov.is_file():
        text = ov.read_text()
        try:
            odoc = load_yaml(text) or {}
        except yaml.YAMLError as e:
            out["custom"] = f"its user-config compose override does not parse ({str(e)[:80]})"
            return out
        mark = odoc.get(MARK) if isinstance(odoc, dict) else None
        mine = set(mark.get("services") or []) if isinstance(mark, dict) else set()
        for name, s in ((odoc.get("services") or {}) if isinstance(odoc, dict) else {}).items():
            s = _plain(s) or {}
            if name not in services:
                continue
            if _plain(s.get("network_mode")):
                services[name]["network_mode"] = str(_plain(s.get("network_mode")))
            elif "networks" in s and name not in mine and services[name]["on_shared"]:
                out["custom"] = f"its user-config override sets the networks of {name} by hand"
        if text.startswith("# WAM private-provider internal bootstrap"):
            out["custom"] = "a sealed private provider (its own internal networks)"
    return out


def held_app(app_id: str, e: BaseException) -> dict:
    """An installed app whose files this user can't read (a root-owned 0700 recipe or settings folder after a
    Runtipi restore, #1053). Nothing about it is known, so the reconcile leaves it exactly as it is: its override,
    its containers and every network naming it stay untouched, and the reason is reported as a warning."""
    why = f"its files can't be read ({type(e).__name__}: {getattr(e, 'strerror', None) or e})"[:200]
    return {"id": app_id, "name": app_id, "custom": why + "; left as it is", "unreadable": why, "services": {},
            "uses": [], "provides": [], "renamed_from": [], "host_access": []}


def read_apps(runtipi_root: Path, store: str, ids, extra=(), fresh=()) -> list[dict]:
    out = []
    for app_id in sorted(set(ids) | set(extra)):
        if not ID.fullmatch(app_id):
            continue
        try:
            a = read_app(runtipi_root, store, app_id, fresh=app_id in fresh)
        except OSError as e:   # one unreadable app never fails the plan for the others (#1053)
            a = held_app(app_id, e)
        if a:
            out.append(a)
    return follow_renames(out)


def held(p: dict) -> set[str]:
    return {a["id"] for a in p.get("apps") or [] if a.get("unreadable")}


def held_networks(p: dict, live: dict) -> set[str]:
    """Live Wizard networks that name an app the plan can't read (owner, consumer or provider): never changed."""
    ids = held(p)
    if not ids:
        return set()
    keys = ("org.wizard-os.owner", "org.wizard-os.consumer", "org.wizard-os.provider")
    return {name for name, n in (live.get("networks") or {}).items()
            if ours(name) and any((n.get("labels") or {}).get(k) in ids for k in keys)}


def warnings(p: dict) -> list[str]:
    return [f"{a['id']}: {a['unreadable']}; its networks were left as they are" for a in p.get("apps") or []
            if a.get("unreadable")]


def follow_renames(apps: list[dict]) -> list[dict]:
    """An app that still `uses:` a provider by the id it had before app ids followed app names (wizard-connectors)
    uses the installed app that declares `renamed_from: [that id]` (connected-accounts), until its own next release
    names the new id. An id that is itself installed is never redirected."""
    have = {a["id"] for a in apps}
    moved = {old: a["id"] for a in apps for old in a.get("renamed_from") or [] if old not in have}
    for a in apps:
        if any(u in moved for u in a.get("uses") or []):
            a["uses"] = list(dict.fromkeys(moved.get(u, u) for u in a["uses"]))
    return apps


# ---------------------------------------------------------------- the plan (pure: unit-tested without Docker)

def _isolatable(a: dict) -> tuple[str, str]:
    """(state, why) of one app. Only `isolated` apps leave the shared network."""
    svcs = a.get("services") or {}
    shared = [n for n, s in svcs.items() if s.get("on_shared")]
    if a.get("custom"):
        return "custom", a["custom"]
    if any(s.get("network_mode") == "host" for s in svcs.values()):
        return "host-network", "runs on the server's own network (the gateway, or an app the owner allowed)"
    if any(str(s.get("network_mode") or "").startswith("container:") for s in svcs.values()):
        return "custom", "shares another container's network (allowed by the owner); not isolated"
    if any(svcs[n].get("exposed") for n in shared):
        return "exposed", "published through Runtipi's reverse proxy, which needs the shared network"
    if not shared:
        return "no-network", "none of its services take part in app networking"
    return "isolated", ""


def _gname(to: str) -> str:
    return str(to).removeprefix("slot:")


def _controls(apps, by_id, state, ok_grants, grant_target, resolve) -> list[dict]:
    """One row per connection the owner can act on: {from, to (the grant's target), providers, status, origin}.
    status: connected | disconnected (the owner's sticky Disconnect or Deny) | pending (waits for the owner: its provider
    is sensitive) | not-approved (an App Manager without connection state). origin: declared (wizard.md uses/requires),
    requested (the app asked at runtime) or owner (the owner connected it)."""
    def app_rows(key):
        return [g for g in ((state or {}).get(key) or []) if isinstance(g, dict) and g.get("kind", "app") == "app"
                and g.get("from") in by_id and isinstance(g.get("to"), str)]
    granted = {(g["from"], g["to"]): g for g in app_rows("grants")}
    denied = {(g["from"], g["to"]): g for g in app_rows("denied")}
    pending = {(g["from"], g["to"]): g for g in app_rows("pending")}
    rows: dict[tuple, dict] = {}

    def row(frm: str, to: str, origin: str) -> None:
        rows.setdefault((frm, to), {"from": frm, "to": to, "origin": origin})
    for a in apps:
        for u in a.get("uses") or []:
            row(a["id"], grant_target(u), "declared")
        if a.get("router"):
            row(a["id"], "slot:connection-router", "declared")
    for k, g in [*granted.items(), *denied.items(), *pending.items()]:
        if g.get("approved") == "install" and k not in rows and k not in denied:
            continue   # an automatic grant whose declaration an update dropped: no connection
        row(k[0], k[1], "requested" if g.get("reason") == "request" else
            "declared" if g.get("reason") in ("uses", "requires") else "owner")
    out = []
    for (frm, to), r in rows.items():
        if (frm, to) in pending:
            status = "pending"
        elif (frm, to) in denied:
            status = "disconnected"
        elif state is not None and (frm, to) in granted:
            status = "connected"
        elif state is None and (ok_grants is None or (frm, to) in ok_grants):
            status = "connected"
        else:
            status = "not-approved"
        provs, _ = resolve(to)
        out.append({**r, "providers": [x for x in provs if x != frm], "status": status,
                    "at": ((pending.get((frm, to)) or denied.get((frm, to)) or granted.get((frm, to)) or {}).get("created_at"))})
    return sorted(out, key=lambda r: (r["from"], r["to"]))


def plan(apps: list[dict], grants: list | None = None, external_slots=None, on: bool = True,
         slot_choice: dict | None = None, multi_slots=None, approved: list | None = None,
         state: dict | None = None, mode: str = "declared") -> dict:
    """Desired topology. `apps`: read_app() records; `grants`: apps.json grants; `external_slots`: slots filled from
    outside Runtipi (alongside: the host's Hermes), by slot name and by the app id that normally fills it.
    `approved`: the App Manager's approved grants when known (wizard-grants.json). Then a `uses` / `requires`
    declaration links only while its grant is approved: the App Manager approves it at install, and the owner's
    revoke (`wam grants revoke`) takes the network away too. A grant the App Manager approved automatically for a
    declaration (approved: install) never links on its own, so dropping the declaration in an update drops the link;
    an owner's grant (approved: owner) does. `mode`: "declared" (only declared / approved connections link) or "open"
    (every app reaches every app except the pairs the owner disconnected and unapproved connections to sensitive apps;
    see open_topology()). Returns {apps, networks, edges, gateway, mode, open}."""
    mode = mode if mode in MODES else "declared"
    by_id = {a["id"]: a for a in apps}
    external_slots = set(external_slots or ())
    for a in apps:
        a["state"], a["why"] = _isolatable(a) if on else ("shared", "isolation is off")
    providers: dict[str, list[str]] = {}
    for a in apps:
        for s in a.get("provides") or []:
            providers.setdefault(s, []).append(a["id"])
    slot_choice, multi_slots = slot_choice or {}, set(multi_slots or ())

    def active(slot: str) -> list[str]:
        """The provider(s) the owner has active for a spot: every provider of a multi spot, else the saved choice."""
        cands = providers.get(slot) or []
        if len(cands) <= 1 or slot in multi_slots:
            return list(cands)
        chosen = slot_choice.get(slot)
        return [chosen if chosen in cands else sorted(cands)[0]]
    # The gateway components are the ACTIVE shell / Agent Service / agent only: an installed but inactive replacement
    # provider is an ordinary app and never joins every app's gateway network.
    core = {p for s in CORE_SLOTS for p in active(s)} | ({LEGACY_BUNDLE} & set(by_id))
    if "hermes-agent" in by_id and not (set(providers.get("agent") or []) - {"hermes-agent"} and "hermes-agent" not in core):
        core.add("hermes-agent")   # the agent app, when no other agent provider is the active one
    core = sorted(core)
    # A core component published through Runtipi's reverse proxy (state `exposed`) still runs in a bridged container:
    # it keeps the shared network for Traefik and also joins wizard-core and every app's wizard-gw-<id>.
    core_bridge = [c for c in core if by_id[c]["state"] in ("isolated", "exposed")]
    gateway = {"core": core, "path": "network" if core_bridge else "loopback",
               "detail": ("the shell, Agent Service and agent run in containers: each app gets a wizard-gw-<id> network "
                          "with them" if core_bridge else
                          "the gateway runs on the server's network and calls apps on their published 127.0.0.1 port")}

    def resolve(to: str) -> tuple[list[str], str]:
        name = to.removeprefix("slot:")
        if not to.startswith("slot:") and name in by_id:
            return [name], ""
        if providers.get(name):
            cands = providers[name]
            if len(cands) == 1 or name in multi_slots:   # a multi slot (e.g. ai-connection) is every provider by design
                return list(cands), ""
            chosen = slot_choice.get(name)                # the owner's active app for this spot (apps.json slots)
            return [chosen if chosen in cands else sorted(cands)[0]], ""
        return [], "external" if name in external_slots else "not-installed"

    edges, seen = [], set()
    ok_grants = None if approved is None else {
        (str(g.get("from")), g.get("to")) for g in approved
        if isinstance(g, dict) and g.get("kind", "app") == "app" and isinstance(g.get("to"), str)}

    def grant_target(to: str) -> str:
        """The grant a declaration needs, named exactly as the App Manager names it (wizard-app-grants.ts targets()):
        an installed app id stays an app grant, anything else is a slot grant. An app grant and a slot grant of the
        same name are different grants."""
        return to if to.startswith("slot:") or to in by_id else f"slot:{to}"

    held = {(str(g.get("from")), g.get("to")): k for k in ("pending", "denied")
            for g in ((state or {}).get(k) or []) if isinstance(g, dict) and g.get("kind", "app") == "app"}

    def add(frm: str, to: str, reason: str) -> None:
        if (mode != "open" and ok_grants is not None and reason in ("uses", "requires")
                and (frm, grant_target(to)) not in ok_grants):
            if (frm, to) not in seen:
                seen.add((frm, to))
                why = {"pending": "pending", "denied": "disconnected"}.get(held.get((frm, grant_target(to))), "not-approved")
                edges.append({"from": frm, "to": to, "provider": None, "reason": reason, "state": why})
            return
        targets, state = resolve(to)
        if not targets:
            if (frm, to) not in seen:
                seen.add((frm, to))
                edges.append({"from": frm, "to": to, "provider": None, "reason": reason, "state": state})
            return
        for p in targets:
            if p == frm or (frm, p) in seen:
                continue
            seen.add((frm, p))
            edges.append({"from": frm, "to": to, "provider": p, "reason": reason, "state": ""})

    for a in apps:
        for u in a.get("uses") or []:
            add(a["id"], u, "uses")
        if a.get("router"):
            add(a["id"], "slot:connection-router", "requires")
    for g in grants or []:
        if (isinstance(g, dict) and g.get("kind", "app") == "app" and g.get("from") in by_id and isinstance(g.get("to"), str)
                and g.get("approved") not in ("install", "open")):   # automatic grants follow their declaration (see
            # above); an open-mode grant (approved: open) only keeps a sensitive app's existing connection, never a link
            add(g["from"], g["to"], "grant")
    # The owner's control panel (the Connections view, `wam connections`): every connection an app has, had or asks
    # for, by grant (consumer, grant target), with its status. A declared or requested connection is approved by the App
    # Manager automatically unless the owner disconnected it (sticky) or its provider is sensitive (pending).
    controls = _controls(apps, by_id, state, ok_grants, grant_target, resolve)

    nets: dict[str, dict] = {}

    def svc_members(a: dict) -> list[str]:
        return sorted(n for n, s in a["services"].items() if s.get("on_shared") and not s.get("network_mode"))

    def main_of(a: dict) -> str | None:
        mains = [n for n, s in a["services"].items() if s.get("main") and not s.get("network_mode")]
        return mains[0] if len(mains) == 1 else (svc_members(a) or [None])[0]

    def member(net: str, kind: str, app: dict, services: list[str], alias: bool, **labels) -> None:
        n = nets.setdefault(net, {"name": net, "kind": kind, "internal": kind != "app", "members": [],
                                  "labels": {LABEL: kind, **{f"org.wizard-os.{k}": v for k, v in labels.items()}}})
        main = main_of(app)
        for s in services:
            aliases = sorted({app["id"], s}) if alias and s == main else []
            n["members"].append({"app": app["id"], "service": s, "aliases": aliases})

    iso = {a["id"]: a for a in apps if a["state"] == "isolated"}
    # Apps exposed through Runtipi's reverse proxy keep the shared network, but still take part in links (and gateway
    # networks), so an isolated app that uses one, or that one uses, keeps its declared path.
    part = {a["id"]: a for a in apps if a["state"] in ("isolated", "exposed")}
    for a in iso.values():
        member(app_net(a["id"]), "app", a, svc_members(a), False, owner=a["id"])
    opened = (open_topology(part, core, state, resolve,
                            shared={i for i, a in part.items() if any(keeps_shared(a, s) for s in a["services"])})
              if (on and mode == "open") else None)
    for e in edges:
        c, p = part.get(e["from"]), part.get(e["provider"] or "")
        if not e["provider"]:
            continue
        if not c or not p:
            consumer = by_id.get(e["from"]) or {}
            e["state"] = ("shared" if not on else "host" if consumer.get("state") == "host-network" else "unmanaged")
            continue
        if gateway["path"] == "network" and (c["id"] in core or p["id"] in core):
            e["state"], e["network"] = "gateway", (gw_net(p["id"]) if c["id"] in core else gw_net(c["id"]))
            if c["id"] in core and p["id"] in core:
                e["network"] = CORE_NET
            continue
        if opened is not None:   # open mode: the pair's path is the mesh or its open link (below), unless cut
            pair = frozenset((c["id"], p["id"]))
            if pair in opened["blocked"]:
                e["state"], e["network"] = opened["blocked"][pair], None
            elif pair in opened["unenforced"]:
                e["state"], e["network"] = "shared-network", None
            elif c["id"] in opened["mesh"] and p["id"] in opened["mesh"]:
                e["state"], e["network"] = "mesh", MESH_NET
            else:
                e["state"], e["network"] = "link", opened["links"][pair]
            continue
        name = link_name(c["id"], p["id"])
        e["state"], e["network"] = "link", name
        member(name, "link", c, svc_members(c), False, consumer=c["id"], provider=p["id"])
        mp = main_of(p)
        member(name, "link", p, [mp] if mp else [], True, consumer=c["id"], provider=p["id"])
    if opened is not None:
        if len(opened["mesh"]) > 1:
            for i in sorted(opened["mesh"]):
                member(MESH_NET, "mesh", part[i], svc_members(part[i]), True)
            nets[MESH_NET]["prefixlen"] = MESH_PREFIXLEN
        for pair, name in sorted(opened["links"].items(), key=lambda kv: kv[1]):
            x, y = opened["link_ends"][name]
            for side in (x, y):   # both ends answer by their app id: either may open the connection
                member(name, "link", part[side], svc_members(part[side]), True, consumer=x, provider=y)
    if gateway["path"] == "network":
        cores = [part[c] for c in core_bridge]
        for c in cores:
            member(CORE_NET, "core", c, svc_members(c), True)
        for a in part.values():
            if a["id"] in core:
                continue
            net = gw_net(a["id"])
            member(net, "gateway", a, svc_members(a), True, owner=a["id"])
            for c in cores:
                member(net, "gateway", c, svc_members(c), True, owner=a["id"])
    # per app, per service: the networks it should be on (Docker names) with aliases
    for a in apps:
        a["want"] = {s: {} for s in svc_members(a)} if a["state"] in ("isolated", "exposed") else {}
    for n in nets.values():
        for m in n["members"]:
            a = by_id[m["app"]]
            if m["service"] in a.get("want", {}):
                cur = a["want"][m["service"]].setdefault(n["name"], [])
                a["want"][m["service"]][n["name"]] = sorted(set(cur) | set(m["aliases"]))
    return {"apps": apps, "networks": nets, "edges": edges, "gateway": gateway, "enabled": on, "controls": controls,
            "mode": mode, "open": opened}


def open_topology(part: dict, core, state: dict | None, resolve, shared=frozenset()) -> dict:
    """Open mode (the default): every app reaches every other app, except
    - a pair the owner disconnected (a `denied` row, either direction: Docker networks are two-way, so a Disconnect cuts
      the pair both ways), and
    - a connection to an app marked sensitive that the owner has not approved: the apps connected when it was marked
      sensitive keep a grant (approved: open, written by the App Manager), anything newer waits in `pending`.
    Docker can't subtract one pair from a shared network, and one network per pair is N*(N-1)/2 networks (528 for 33
    apps, 1770 for 60), which crowds Docker and the address pool. So: one internal `wizard-mesh` network for every app
    with no cut pair; a vertex cover of the cut pairs (sensitive apps first, then the app that is cut most often) leaves
    the mesh, and each of those gets one internal link per app it may still reach. Networks = 1 + about
    (apps out of the mesh) x (apps). The gateway components (fresh boxes: shell, Agent Service, agent) keep their
    gateway networks and never join the mesh.
    `shared`: apps that keep Runtipi's shared network (a service published through the reverse proxy). Two of them still
    meet there, so a cut between them can't be enforced: it is reported under `unenforced`, never claimed as blocked.
    Returns {mesh: set, out: set, blocked: {frozenset(pair): why}, links: {frozenset(pair): network}, link_ends,
    unenforced: {frozenset(pair): why}}."""
    peers = sorted(i for i in part if i not in set(core))
    sensitive = set((state or {}).get("sensitive") or []) & set(peers)

    def rows(key):
        return [g for g in ((state or {}).get(key) or []) if isinstance(g, dict) and g.get("kind", "app") == "app"
                and isinstance(g.get("from"), str) and isinstance(g.get("to"), str)]

    def provs(to: str) -> set:
        return set(resolve(to)[0])
    blocked: dict[frozenset, str] = {}
    cut_as_provider: dict[str, int] = {}
    for g in rows("denied"):
        for p in provs(g["to"]):
            if g["from"] != p and g["from"] in peers and p in peers:
                blocked[frozenset((g["from"], p))] = "disconnected"
                cut_as_provider[p] = cut_as_provider.get(p, 0) + 1
    granted = {(g["from"], p) for g in rows("grants") for p in provs(g["to"])}
    # The owner's own approval counts in either direction (the network is two-way): a Reconnect made from the
    # sensitive app's card is stored as sensitive -> peer. Automatic grants of the sensitive app itself do not.
    by_owner = {(g["from"], p) for g in rows("grants") if g.get("approved") == "owner" for p in provs(g["to"])}
    waiting = {(g["from"], p) for g in rows("pending") for p in provs(g["to"])}
    for s in sorted(sensitive):
        for x in peers:
            pair = frozenset((x, s))
            if x != s and pair not in blocked and (x, s) not in granted and (s, x) not in by_owner:
                blocked[pair] = "pending" if ((x, s) in waiting or (s, x) in waiting) else "sensitive"
    unenforced = {pr: why for pr, why in blocked.items() if pr <= set(shared)}
    for pr in unenforced:
        del blocked[pr]
    # Who leaves the mesh: every sensitive app (its reach is per approval), then a greedy cover of the remaining cuts.
    out = set(sensitive)
    left = [pr for pr in blocked if not (pr & out)]
    while left:
        deg: dict[str, int] = {}
        for pr in left:
            for x in pr:
                deg[x] = deg.get(x, 0) + 1
        pick = sorted(deg, key=lambda x: (-deg[x], -cut_as_provider.get(x, 0), x))[0]
        out.add(pick)
        left = [pr for pr in left if pick not in pr]
    mesh = set(peers) - out
    links, ends = {}, {}
    for x in sorted(out):
        for y in peers:
            pair = frozenset((x, y))
            if x == y or pair in blocked or pair in links:
                continue
            a, b = sorted((x, y))
            name = link_name(a, b)
            links[pair], ends[name] = name, (a, b)
    return {"mesh": mesh, "out": out, "blocked": blocked, "links": links, "link_ends": ends, "unenforced": unenforced}


def keeps_shared(a: dict, service: str) -> bool:
    """Whether one service of an app stays on Runtipi's shared network: a service published through the reverse proxy
    (Traefik reaches it there), or any shared service of an app wam leaves as it is (custom, host access, isolation
    off). Every other service of an isolated or exposed app is taken off it, service by service."""
    svc = (a.get("services") or {}).get(service) or {}
    if not svc.get("on_shared") or svc.get("network_mode"):
        return False   # host / container / service network modes join no network at all
    if a.get("state") == "isolated":
        return False
    if a.get("state") == "exposed":
        return bool(svc.get("exposed"))
    return True


def overlay_for(a: dict) -> dict:
    """The x-wizard-networks part of one isolated app's override: per service, its full network list (what Runtipi
    generated minus the shared network, plus its wizard networks), and the wizard networks as external."""
    services, top = {}, {}
    # An exposed app keeps the shared network only on its published service(s), for the reverse proxy; its other
    # services leave it like an isolated app's. With nothing to change, there is no override block.
    if a.get("state") == "exposed" and not any((a.get("want") or {}).values()) and all(
            keeps_shared(a, s) for s in (a.get("want") or {})):
        return {"services": {}, "networks": {}}
    for s, want in sorted((a.get("want") or {}).items()):
        nets = {k: (dict(v) if isinstance(v, dict) else {}) for k, v in a["services"][s]["networks"].items()
                if k != SHARED or keeps_shared(a, s)}
        for k in nets:
            nets[k].pop("gw_priority", None)
        for net, aliases in sorted(want.items()):
            cfg = {"aliases": aliases} if aliases else {}
            if net.startswith(APP_PREFIX):
                cfg["gw_priority"] = 1     # the app's own bridge is its way out (link networks are internal)
            nets[net] = cfg
            top[net] = {"name": net, "external": True}
        for k in nets:   # app-own networks the installed compose doesn't define yet (an update adds them, #520)
            if k in (a.get("carry_networks") or {}) and k not in top:
                top[k] = dict(a["carry_networks"][k])
        services[s] = {k: (v or None) for k, v in nets.items()}
    return {"services": services, "networks": top}


# ---------------------------------------------------------------- the override file

def strip_overlay(doc: dict) -> dict:
    """Remove exactly what an earlier write_overlay added (recorded under MARK); keep everything else."""
    mark = doc.pop(MARK, None)
    if not isinstance(mark, dict):
        return doc
    svcs = doc.get("services") if isinstance(doc.get("services"), dict) else {}
    for name in mark.get("services") or []:
        s = svcs.get(name)
        if isinstance(s, dict):
            s.pop("networks", None)
            if not s:
                svcs.pop(name)
    if isinstance(doc.get("services"), dict) and not doc["services"]:
        doc.pop("services")
    nets = doc.get("networks") if isinstance(doc.get("networks"), dict) else {}
    for name in mark.get("networks") or []:
        nets.pop(name, None)
    if isinstance(doc.get("networks"), dict) and not doc["networks"]:
        doc.pop("networks")
    return doc


def write_overlay(path: Path, overlay: dict | None) -> bool:
    """Put (or with None, remove) the managed block in one app's override. Returns True when the file changed."""
    before = path.read_text() if path.is_file() else None
    doc = (load_yaml(before) or {}) if before else {}
    if not isinstance(doc, dict):
        raise NetworkError(f"{path}: expected a compose mapping")
    if overlay is not None and not overlay.get("services"):
        overlay = None
    if not overlay and MARK not in doc:
        return False    # nothing of ours in it: never rewrite another writer's file (alongside, Claude login, owner)
    doc = strip_overlay(doc)
    if overlay and overlay.get("services"):
        svcs = doc.setdefault("services", {})
        for name, nets in overlay["services"].items():
            s = svcs.setdefault(name, {})
            s["networks"] = _Tagged("!override", nets)
        top = doc.setdefault("networks", {})
        # An app-own network carried for an update (#520) that the owner's override already declares stays theirs:
        # never replaced, and not recorded as ours (strip_overlay would delete their settings later).
        theirs = {n for n, d in overlay["networks"].items() if n in top and not (isinstance(d, dict) and d.get("external"))}
        top.update({n: d for n, d in overlay["networks"].items() if n not in theirs})
        doc[MARK] = {"services": sorted(overlay["services"]), "networks": sorted(set(overlay["networks"]) - theirs)}
    body = dump_yaml(doc) if doc else ""
    head = []   # keep the comment header other writers put on top (alongside, Claude login)
    for line in (before or "").splitlines():
        if not line.startswith("#"):
            break
        if line + "\n" != HEADER:
            head.append(line + "\n")
    text = "".join(head) + (HEADER if MARK in doc else "") + body if doc else ""
    if not doc:
        if before is not None:
            path.unlink()
            return True
        return False
    if same_override(before, doc):
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".wam-tmp")
    tmp.write_text(text)
    if path.is_file():
        os.chmod(tmp, path.stat().st_mode & 0o777)
    tmp.replace(path)
    return True


# ---------------------------------------------------------------- Docker

def docker_cmd() -> list[str]:
    from .agent_link import _docker
    return _docker()


def _run(docker: list[str], *args, check: bool = True, timeout: int = 60) -> subprocess.CompletedProcess:
    p = subprocess.run(docker + list(args), capture_output=True, text=True, timeout=timeout)
    if check and p.returncode:
        raise NetworkError(f"docker {' '.join(args[:3])}: {(p.stderr or p.stdout).strip()[:300]}")
    return p


def _inspect_present(docker: list[str], cmd: list[str], ids: list[str]) -> list:
    """`docker <cmd> <ids>` for objects listed a moment ago. One that was removed in between (a container recreated
    by an app update running at the same time) is skipped instead of failing the whole observation: Docker still
    prints the objects it found and exits 1 with one line per vanished one ("error: no such object: <id>" for a
    container, "Error response from daemon: network <id> not found" for a network). Any other error raises."""
    p = _run(docker, *cmd, *ids, check=False)
    if p.returncode:
        errs = [ln for ln in (p.stderr or "").splitlines() if ln.strip()]

        def vanished(ln: str) -> bool:
            low = ln.lower()
            return ("no such" in low or "not found" in low) and any(i and i.lower() in low for i in ids)
        if not errs or not all(vanished(ln) for ln in errs):
            raise NetworkError(f"docker {' '.join((cmd + ids)[:3])}: {(p.stderr or p.stdout).strip()[:300]}")
    try:
        return json.loads(p.stdout or "[]")
    except ValueError as e:
        raise NetworkError(f"docker {' '.join(cmd)}: unreadable output ({e})") from e


def observe(docker: list[str], store: str = "wizardapps") -> dict:
    """Live state: every Docker network (name -> {labels, subnets, internal}) and every Runtipi app container
    (urn, service, running, networks -> aliases)."""
    p = _run(docker, "network", "ls", "-q")
    ids = p.stdout.split()
    networks = {}
    if ids:
        for n in _inspect_present(docker, ["network", "inspect"], ids):
            networks[n["Name"]] = {"labels": n.get("Labels") or {}, "internal": bool(n.get("Internal")),
                                   "subnets": [c.get("Subnet") for c in (n.get("IPAM") or {}).get("Config") or [] if c.get("Subnet")],
                                   "containers": sorted((v or {}).get("Name", k) for k, v in (n.get("Containers") or {}).items())}
    p = _run(docker, "ps", "-aq", "--filter", "label=runtipi.appurn")
    containers = []
    if p.stdout.split():
        for c in _inspect_present(docker, ["inspect"], p.stdout.split()):
            labels = (c.get("Config") or {}).get("Labels") or {}
            nets = ((c.get("NetworkSettings") or {}).get("Networks") or {})
            containers.append({
                "id": c["Id"][:12], "name": c.get("Name", "").lstrip("/"), "urn": labels.get("runtipi.appurn", ""),
                "service": labels.get("com.docker.compose.service", ""), "running": bool((c.get("State") or {}).get("Running")),
                "network_mode": (c.get("HostConfig") or {}).get("NetworkMode", ""),
                "ports": sorted({(b.get("HostIp") or "127.0.0.1", int(b["HostPort"]))
                                 for bs in ((c.get("NetworkSettings") or {}).get("Ports") or {}).values() or []
                                 for b in bs or [] if str(b.get("HostPort", "")).isdigit()}),
                "networks": {k: sorted(set((v or {}).get("Aliases") or []) | set((v or {}).get("DNSNames") or []))
                             for k, v in nets.items()}})
    return {"networks": networks, "containers": containers}


def ports_answer(ports, timeout: float = 3.0, tries: int = 5) -> bool:
    """Every published TCP port still accepts a connection (checked from the host, where the gateway calls)."""
    import socket
    for host, port in ports or []:
        host = "127.0.0.1" if host in ("", "0.0.0.0", "::") else host
        for i in range(tries):
            try:
                with socket.create_connection((host, port), timeout=timeout):
                    break
            except OSError:
                if i == tries - 1:
                    return False
                time.sleep(1)
    return True


def _free_subnet(used: list[str], pool_net: ipaddress.IPv4Network, taken: set, prefixlen: int = PREFIXLEN) -> str:
    busy = []
    for s in list(used) + list(taken):
        try:
            busy.append(ipaddress.ip_network(s, strict=False))
        except ValueError:
            continue
    if prefixlen < pool_net.prefixlen:
        raise NetworkError(f"{pool_net} is smaller than a /{prefixlen} (set network_pool in app-manager.json)")
    for cand in pool_net.subnets(new_prefix=prefixlen):
        if not any(cand.overlaps(b) for b in busy):
            return str(cand)
    raise NetworkError(f"no free /{prefixlen} left in {pool_net} for app networks (set network_pool in app-manager.json)")


def _subnet_for(n: dict, used, pool_net: ipaddress.IPv4Network, taken: set) -> str:
    """A link or app network gets a /27. The mesh asks for a /22 (room to grow) but takes the largest free block that
    fits the configured pool and still holds every member with headroom, so a box with a small `network_pool` keeps
    working when open mode becomes the default."""
    want = int(n.get("prefixlen") or PREFIXLEN)
    if want == PREFIXLEN:
        return _free_subnet(used, pool_net, taken)
    need = len(n.get("members") or []) + 16                                     # members + headroom + gateway
    smallest = min(PREFIXLEN, 32 - max(need + 1, 2).bit_length())              # the smallest block that holds them
    err = None
    for pl in range(max(want, pool_net.prefixlen), smallest + 1):
        try:
            return _free_subnet(used, pool_net, taken, pl)
        except NetworkError as e:
            err = e
    raise err or NetworkError(f"no room for {n.get('name')} in {pool_net} (set network_pool in app-manager.json)")


def _bridged(container: dict) -> bool:
    """A container that can join networks (not host / none / another container's or service's namespace)."""
    nm = str(container.get("network_mode") or "")
    return nm not in ("host", "none") and not nm.startswith(("container:", "service:"))


def network_owned_by(planned: dict, live: dict | None) -> bool:
    """Full ownership identity; a generic management-kind label is not authority."""
    return bool(live and (live.get("labels") or {}).get(LABEL) == planned["kind"] and
                all((live.get("labels") or {}).get(k) == v for k, v in planned["labels"].items()))


def network_matches(planned: dict, live: dict | None) -> bool:
    """Match identity and shape consistently in reconciliation, drift and reporting."""
    return live is not None and network_owned_by(planned, live) and live.get("internal") == planned["internal"]


def owned_network(name: str, live: dict) -> bool:
    """An orphan is ours only when its complete labels identify this canonical name."""
    labels = live.get("labels") or {}
    kind = labels.get(LABEL)
    expected = {LABEL: kind}
    if kind in ("app", "gateway"):
        owner = labels.get("org.wizard-os.owner")
        if not isinstance(owner, str) or not ID.fullmatch(owner) or name != (app_net(owner) if kind == "app" else gw_net(owner)):
            return False
        expected["org.wizard-os.owner"] = owner
    elif kind == "link":
        consumer, provider = labels.get("org.wizard-os.consumer"), labels.get("org.wizard-os.provider")
        if (not isinstance(consumer, str) or not ID.fullmatch(consumer) or
                not isinstance(provider, str) or not ID.fullmatch(provider) or name != link_name(consumer, provider)):
            return False
        expected.update({"org.wizard-os.consumer": consumer, "org.wizard-os.provider": provider})
    elif not ((kind == "core" and name == CORE_NET) or (kind == "mesh" and name == MESH_NET)):
        return False
    return network_matches({"kind": kind, "internal": kind != "app", "labels": expected}, live)


def drift(p: dict, live: dict, store: str = "wizardapps") -> list[dict]:
    """Differences between the plan and running containers: one row per container that is off-plan."""
    rows = []
    shared_docker = os.environ.get("RUNTIPI_DOCKER_NETWORK") or SHARED_DOCKER
    keep = held_networks(p, live)
    for a in p["apps"]:
        if a.get("unreadable"):
            continue   # nothing is known about it: its containers stay as they are (#1053)
        urn = f"{a['id']}:{store}"
        for c in live["containers"]:
            if c["urn"] != urn or not c["running"]:
                continue
            have = {k for k in c["networks"] if ours(k) and
                    (k not in p["networks"] or k not in live["networks"] or network_matches(p["networks"][k], live["networks"][k]))}
            want = set((a.get("want") or {}).get(c["service"]) or {})
            on_shared = shared_docker in c["networks"]
            row = {"app": a["id"], "service": c["service"], "container": c["name"], "missing": sorted(want - have),
                   "extra": sorted(have - want - keep), "on_shared": on_shared,
                   "should_share": keeps_shared(a, c["service"]) and _bridged(c)}
            bad_alias = [n for n, al in ((a.get("want") or {}).get(c["service"]) or {}).items()
                         if n in c["networks"] and not set(al) <= set(c["networks"][n])]
            row["alias_missing"] = bad_alias
            # the app's own compose networks (its private network, recipe networks) must never be lost
            nm = str(c.get("network_mode") or "")
            bridged = nm not in ("host", "none") and not nm.startswith(("container:", "service:"))
            row["lost"] = sorted(n for n in a["services"].get(c["service"], {}).get("docker_networks") or []
                                 if n not in c["networks"]) if bridged else []
            needs = bool(row["missing"] or row["extra"] or bad_alias or row["lost"] or
                         (row["should_share"] and not on_shared) or   # e.g. isolation turned off, an exposed service
                         (a["state"] in ("isolated", "exposed") and c["service"] in (a.get("want") or {}) and on_shared
                          and not keeps_shared(a, c["service"])))
            if needs:
                row["recreate"] = bool(row["lost"]) or (a["state"] == "isolated" and (on_shared or app_net(a["id"]) in row["missing"]))
                rows.append(row)
    return rows


# ---------------------------------------------------------------- the whole loop

def approved_grants(c, rt) -> list | None:
    """The App Manager's approved grants (wizard-grants.json, else its API), or None when neither can be read."""
    from . import registry
    got = registry.read_grants_file(Path(c.runtipi_root) / "state" / "wizard-grants.json")
    if got is not None:
        return got
    try:
        got = rt.req("GET", "/apps/wizard/grants")
        return got if isinstance(got, list) else None
    except Exception:  # noqa: BLE001 - an older App Manager: declarations alone
        return None


def _state_from(doc: dict) -> dict:
    lst = lambda k: [g for g in (doc.get(k) or []) if isinstance(g, dict)] if isinstance(doc.get(k), list) else []  # noqa: E731
    return {"grants": lst("grants"), "denied": lst("denied"), "pending": lst("pending"),
            "sensitive": sorted({x for x in (doc.get("sensitive") or []) if isinstance(x, str) and ID.fullmatch(x)})
            if isinstance(doc.get("sensitive"), list) else [],
            "notices": lst("notices")[-50:], "updated_at": doc.get("updated_at"),
            # The owner's connection mode (App Manager → Connections, `wam network mode`): declared (apps stay apart
            # unless connected) unless they chose open. Same default as the App Manager's modeOf.
            "mode": "open" if doc.get("mode") == "open" else "declared"}


def connection_state(c, rt) -> dict | None:
    """The App Manager's connection state: approved grants, the owner's Disconnects (denied), requests waiting for
    the owner (pending), sensitive apps and recent notices. wizard-grants.json when readable, else its owner API
    (GET /apps/wizard/connections); None on an App Manager that has neither."""
    try:
        doc = json.loads((Path(c.runtipi_root) / "state" / "wizard-grants.json").read_text())
        if isinstance(doc, dict) and isinstance(doc.get("grants"), list) and isinstance(doc.get("denied"), list):
            return _state_from(doc)
    except (OSError, ValueError):
        pass
    try:
        got = (rt or c.runtipi()).req("GET", "/apps/wizard/connections")
        if isinstance(got, dict) and isinstance(got.get("grants"), list):
            return _state_from(got)
    except Exception:  # noqa: BLE001 - an older App Manager
        pass
    return None


SETTLED = "connection_mode_settled"   # app-manager.json: the upgrade settled this box's mode once (settle_mode)
UPGRADE_NOTICE = ("Your apps stay connected",
                  "WizardOS can now keep apps apart. Your apps stay connected as before, so nothing you use stops "
                  "working. To keep apps apart, open Settings › Connections, tap Details and turn on Keep apps apart.")


def _recorded_mode(runtipi_root: Path) -> tuple[bool, str | None]:
    """(readable, mode) of the App Manager's grants file. A missing file is readable with no mode; a file wam may not
    read (root-owned backend state) is (False, None). The App Manager's API can't say whether a mode was chosen: it
    reports `declared` for both an explicit choice and no choice."""
    p = Path(runtipi_root) / "state" / "wizard-grants.json"
    try:
        doc = json.loads(p.read_text())
    except FileNotFoundError:
        return True, None
    except (OSError, ValueError):
        return False, None
    m = doc.get("mode") if isinstance(doc, dict) else None
    return True, (m if m in MODES else None)


def settle_mode(c, rt, installed: set[str], defaults: set[str], notify=None) -> dict | None:
    """Upgrade safety, once per box (every installer run calls it from `wam bootstrap`, before anything is installed).

    Declared mode keeps apps apart unless a connection is declared or granted. An app installed before isolation that
    calls another app without a `uses:` (e.g. an older Music → YouTube Music, Search → Tinfoil) would lose that link
    on upgrade. So a box whose owner never chose a mode and that already runs apps the owner installed (anything that
    isn't a Wizard default) is settled to **open** (every app reaches every other, like before isolation; sensitive
    apps and the owner's Disconnects still hold) and the owner is told how to choose Declared. A new box, or one with
    only Wizard's own defaults (released together, their connections declared), is settled to **declared**. An owner's
    recorded choice is never changed, and the decision is made once (`connection_mode_settled` in app-manager.json).
    Where wam can't read the grants file it can't see a recorded choice, so the same rule applies (the safe side: a
    choice of declared made since isolation shipped would become open; the owner is told and can turn it back on)."""
    cfg = _cfg(c.home)
    if cfg.get(SETTLED):
        done = cfg[SETTLED]
        if isinstance(done, dict) and done.get("notice") == "pending" and notify and _told(notify):
            done["notice"] = "sent"
            _save_cfg(c.home, {**_cfg(c.home), SETTLED: done})
        return None
    readable, mode = _recorded_mode(c.runtipi_root)
    if not readable:
        # The App Manager's API reports declared for both a choice and no choice, but open is always a choice.
        try:
            got = rt.req("GET", "/apps/wizard/connections")
            if isinstance(got, dict) and got.get("mode") == "open":
                readable, mode = True, "open"
        except Exception:  # noqa: BLE001 - unreadable either way: the rule below
            pass
    owner_apps = sorted(set(installed) - set(defaults))
    if readable and mode:
        target, why = mode, "owner choice kept"
    elif owner_apps:
        target, why = "open", "existing box: apps installed before isolation keep their connections"
    else:
        target, why = "declared", "new box (only Wizard's own apps)"
    if not (readable and mode):
        try:
            rt.req("POST", "/apps/wizard/connection-mode", {"mode": target})
        except Exception as e:  # noqa: BLE001 - an App Manager without modes: nothing to settle; try again next run
            return {"mode": None, "error": str(e)[:160]}
    done = {"mode": target, "why": why, "at": int(time.time())}
    if target == "open" and not (readable and mode):
        # The owner must hear about it: until a Notifications app takes the notice, every later run (and the end of
        # this one, after the defaults are installed) tries again.
        done["notice"] = "sent" if notify and _told(notify) else "pending"
    _save_cfg(c.home, {**_cfg(c.home), SETTLED: done})
    return {"mode": target, "why": why, "owner_apps": owner_apps, **({"notice": done["notice"]} if "notice" in done else {})}


def _told(notify) -> bool:
    try:
        return bool(notify(*UPGRADE_NOTICE))
    except Exception:  # noqa: BLE001 - telling the owner never fails the run
        return False


def connection_mode(state: dict | None) -> str:
    """Declared (the default: apps can't talk to each other unless connected) or open: the owner's choice, kept by the
    App Manager with the other connection decisions. An App Manager without connection state has no mode: declared."""
    return "open" if (state or {}).get("mode") == "open" else "declared"


def _context(c, rt=None, extra=()):
    """(installed ids, grants, external slots, mode) for the planner, from the App Manager and wam's own files."""
    from . import alongside
    from .cli import STORE, installed_ids, read_grants
    rt = rt or c.runtipi()
    ids = installed_ids(rt)
    state = connection_state(c, rt)
    approved = grants = state["grants"] if state is not None else approved_grants(c, rt)
    if grants is None:
        grants = read_grants(c, rt)
    from . import slots
    ext = set(alongside.external_slots(c.home))
    defaults = slots.load_defaults()
    ext |= {(defaults.get(s_) or {}).get("app") for s_ in list(ext)} - {None}
    return rt, ids | set(extra), grants, ext, STORE, approved, state


def published_urns(rt) -> set[str]:
    """Unreadable or malformed lifecycle state authorizes no publication."""
    try:
        rows = rt.installed()
    except Exception:  # noqa: BLE001 - an unavailable owner record is not permission
        return set()
    if not isinstance(rows, (list, tuple)):
        return set()
    return {r["info"]["urn"] for r in rows if isinstance(r, dict) and isinstance(r.get("info"), dict)
            and isinstance(r["info"].get("urn"), str) and isinstance(r.get("app"), dict)
            and (r["app"].get("exposed") is True or r["app"].get("exposedLocal") is True)}


def build(c, rt=None, extra=(), on: bool | None = None, fresh=()) -> tuple[dict, str]:
    ctx = _context(c, rt, extra)
    rt, ids, grants, ext, store, approved = ctx[:6]
    state = ctx[6] if len(ctx) > 6 else None
    apps = read_apps(c.runtipi_root, store, ids, fresh=fresh)
    # Generated labels may predate the start gate or come from a malicious recipe. Only the App Manager's
    # owner-configured lifecycle state can publish an app; do not let the watcher rejoin it from labels alone.
    published = published_urns(rt)
    for a in apps:
        for service in a["services"].values():
            service["exposed"] = (f"{a['id']}:{store}" in published and service.get("main", False) and
                                  bool(service.get("internal_port")) and not service.get("source_network_mode_present", False)
                                  and not service.get("network_mode"))
    from . import slots as _slots
    try:
        chosen = {k: v.get("default") for k, v in (json.loads((c.home / "apps.json").read_text()).get("slots") or {}).items()
                  if isinstance(v, dict)}
    except (OSError, ValueError):
        chosen = {}
    multi = _slots.multi_slots()
    p = plan(apps, grants, ext, on=enabled(c.home) if on is None else on, slot_choice=chosen, multi_slots=multi,
             approved=approved, state=state, mode=connection_mode(state))
    p["state"] = state
    return p, store


def reconcile(c, rt=None, apply: bool = True, restart: bool = True, extra=(), restart_fn=None, on: bool | None = None,
              fresh=()) -> dict:
    """Make Docker and the overrides match the declarations. Idempotent; safe to run any time.
    apply=False: report only. restart=False: never restart an app (live connect/disconnect only; apps still on
    the shared network are listed under pending_restart). `extra`: app ids about to be installed (their store
    recipe is planned so they come up isolated on their first start). Runs one at a time per box (the CLI, the
    `wam serve` watcher and the installer can all call it)."""
    if not apply:
        return _reconcile(c, rt, apply, restart, extra, restart_fn, on, fresh)
    _stock_grants(c, rt, extra)
    import fcntl
    c.home.mkdir(parents=True, exist_ok=True)
    with open(c.home / "networks.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            return _reconcile(c, rt, apply, restart, extra, restart_fn, on, fresh)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _stock_grants(c, rt, extra=()) -> None:
    """Stock Runtipi (switch wizard-os#822 on): the grants the networks follow are reconciled first, as the fork did
    before every app start (wam/stock_grants.py). `extra`: apps about to be installed, prepared before their first
    start. Off: nothing. Never fails the network reconcile."""
    from . import stock_runtipi
    if not stock_runtipi.on(getattr(c, "home", None)):
        return
    from . import stock_grants
    try:
        stock_grants.tick(c.runtipi_root, rt or c.runtipi(), c.home)
    except Exception as e:  # noqa: BLE001
        print(f"note: app grants not reconciled ({str(e)[:200]})", file=sys.stderr)
    for app_id in extra:
        try:
            stock_grants.prepare_jobs(c.runtipi_root, app_id)
        except Exception as e:  # noqa: BLE001 - the reconcile after the install puts it right
            print(f"note: {app_id}'s one-shot jobs not prepared ({str(e)[:200]})", file=sys.stderr)


def _reconcile(c, rt, apply, restart, extra, restart_fn, on, fresh) -> dict:
    p, store = build(c, rt, extra, on=on, fresh=fresh) if (on is not None or fresh) else build(c, rt, extra)
    policy_error = None
    if apply:
        try:   # first: the App Manager enforces the same switch at every start, whoever starts the app
            write_policy(c, p["enabled"])
        except OSError as e:
            policy_error = f"{policy_path(c.runtipi_root)}: not written ({str(e)[:120]})"
    try:
        docker = docker_cmd()
    except (NetworkError, OSError, subprocess.SubprocessError) as e:
        return {"enabled": p["enabled"], "errors": [f"Docker unavailable: {str(e)[:160]}"] + ([policy_error] if policy_error else []),
                "unavailable": True}
    live = observe(docker, store)
    out = {"enabled": p["enabled"], "gateway": p["gateway"], "created": [], "removed": [], "overrides": [],
           "connected": [], "disconnected": [], "restarted": [], "pending_restart": [], "errors": []}
    if policy_error:
        out["errors"].append(policy_error)
    if not apply:
        out["drift"] = drift(p, live, store)
        out["plan"] = summary(p)
        if warns := warnings(p):
            out["warnings"] = warns
        return out
    # 1. networks the plan needs (with labels; subnets from our pool, never overlapping any existing network)
    used = [s for n in live["networks"].values() for s in n["subnets"]]
    the_pool, taken, rejected = pool(c.home), set(), set()
    for name, n in sorted(p["networks"].items()):
        have = live["networks"].get(name)
        if network_matches(n, have):
            continue
        if have:   # only our exact ownership identity may replace an empty network with the wrong shape
            if network_owned_by(n, have) and not have["containers"]:
                _run(docker, "network", "rm", name, check=False)
            else:
                out["errors"].append(f"{name}: a different network with this name exists; not touched")
                rejected.add(name)
                continue
        sub = _subnet_for(n, used, the_pool, taken)
        taken.add(sub)
        args = ["network", "create", "--driver", "bridge", "--subnet", sub]
        if n["internal"]:
            args.append("--internal")
        for k, v in sorted(n["labels"].items()):
            args += ["--label", f"{k}={v}"]
        _run(docker, *args, name)
        out["created"].append(name)
    # A planned name taken by a network we didn't make (or can't replace) is never joined: no override entry, no live
    # connect, and its members' declared connection stays down until the name is free (the error says which).
    for name in rejected:
        p["networks"].pop(name, None)
        for a in p["apps"]:
            for want in (a.get("want") or {}).values():
                want.pop(name, None)
        for e in p["edges"]:
            if e.get("network") == name:
                e["state"] = "collision"
    # 2. overrides: managed block for isolated apps, removed from every other app (and from uninstalled apps)
    planned = {a["id"]: a for a in p["apps"]}
    base = Path(c.runtipi_root) / "user-config" / store
    for a in p["apps"]:
        if a.get("unreadable"):
            continue   # its override can't be read, so it is never rewritten (#1053)
        f = override_path(c.runtipi_root, store, a["id"])
        if a.get("custom") and not (f.is_file() and MARK in f.read_text()):
            continue   # custom and nothing of ours in its override: never touch it
        try:
            # custom apps (host access the owner allowed, hand-set networks, ...): only wam's own managed block is
            # removed, so a stale !override from when the app was isolated never fights its new settings
            if write_overlay(f, overlay_for(a) if a["state"] in ("isolated", "exposed") and not a.get("custom") else None):
                out["overrides"].append(a["id"])
        except (OSError, yaml.YAMLError, NetworkError) as e:
            out["errors"].append(f"{a['id']}: override not written ({str(e)[:160]})")
    if base.is_dir():
        for d in sorted(base.iterdir()):
            f = d / "docker-compose.yml"
            try:
                if d.name not in planned and f.is_file() and MARK in f.read_text():
                    if write_overlay(f, None):
                        out["overrides"].append(d.name)
            except OSError as e:
                out["errors"].append(f"{d.name}: override not cleaned up ({str(e)[:160]})")
    # 3. running containers, live (no restart): join the planned networks first, then leave the ones no longer
    #    declared and, for isolated apps, the shared network. Docker moves the default route and keeps published
    #    ports; each published port is checked afterwards and the app is restarted only if one stopped answering.
    shared_docker = os.environ.get("RUNTIPI_DOCKER_NETWORK") or SHARED_DOCKER
    recreate = set()
    ports = {c_["name"]: c_.get("ports") or [] for c_ in live["containers"]}

    def connect(container: str, name: str, aliases) -> bool:
        args = ["network", "connect"]
        for al in aliases or []:
            args += ["--alias", al]
        # The app's own bridge must stay its default route once the shared network is gone (internal link and
        # gateway networks have no way out); Docker >= 28 takes the priority on connect, older Docker ignores it.
        prio = ["--gw-priority", "1"] if name.startswith(APP_PREFIX) or name == shared_docker else []
        r = _run(docker, *args, *prio, name, container, check=False)
        if r.returncode and prio and "gw-priority" in (r.stderr or ""):
            r = _run(docker, *args, name, container, check=False)
        if r.returncode and "already exists" not in (r.stderr or ""):
            out["errors"].append(f"connect {container} to {name}: {(r.stderr or '').strip()[:160]}")
            return False
        out["connected"].append(f"{container} -> {name}")
        return True

    def disconnect(container: str, name: str) -> bool:
        r = _run(docker, "network", "disconnect", "-f", name, container, check=False)
        if r.returncode:
            out["errors"].append(f"disconnect {container} from {name}: {(r.stderr or '').strip()[:160]}")
            return False
        out["disconnected"].append(f"{container} -x {name}")
        return True

    for row in drift(p, live, store):
        a = planned[row["app"]]
        want = (a.get("want") or {}).get(row["service"]) or {}
        ok = True
        for name in row["alias_missing"]:
            disconnect(row["container"], name)
        for name in row["missing"] + row["alias_missing"]:
            ok &= connect(row["container"], name, want.get(name))
        if row["should_share"] and not row["on_shared"]:
            ok &= connect(row["container"], shared_docker, [row["service"]])
        if not ok or row["lost"]:
            recreate.add(row["app"])   # a compose network the app needs is gone: Runtipi rebuilds it from the compose
            continue
        for name in row["extra"]:
            disconnect(row["container"], name)
        if (a["state"] in ("isolated", "exposed") and row["on_shared"] and row["service"] in (a.get("want") or {})
                and not keeps_shared(a, row["service"])):
            if disconnect(row["container"], shared_docker) and not ports_answer(ports.get(row["container"])):
                recreate.add(row["app"])
    # 4. recreate (restart through the App Manager, the path the UI uses) the apps that must leave or rejoin the
    #    shared network: Runtipi rebuilds them from the generated compose plus the override
    for app_id in sorted(recreate):
        if not restart or restart_fn is None:
            out["pending_restart"].append(app_id)
            continue
        try:
            res = restart_fn(app_id)
            if isinstance(res, dict) and res.get("error"):
                out["errors"].append(f"restart {app_id}: {res['error']}")
            else:
                out["restarted"].append(app_id)
        except (Exception, SystemExit) as e:  # noqa: BLE001 - reported per app
            out["errors"].append(f"restart {app_id}: {str(e)[:160]}")
    # 5. our networks nobody needs any more (an uninstalled app, a dropped declaration)
    live = observe(docker, store)
    keep = held_networks(p, live)
    for name, n in sorted(live["networks"].items()):
        if ours(name) and owned_network(name, n) and name not in p["networks"] and name not in rejected \
                and name not in keep:
            for cname in n["containers"]:
                _run(docker, "network", "disconnect", "-f", name, cname, check=False)
            # A container that is not running can still list the network in its settings: one Compose just created
            # and is about to start (it waits for its dependencies first), or a stopped one Docker starts again later.
            # Docker allows removing the network anyway, and that container's start then fails with "network ... not
            # found" (wizard-messenger#395: an update briefly showed the new recipe's `uses:` link, the old version's
            # restart was created with it, the link was dropped meanwhile, and the update rolled back). Take the
            # network out of those settings too, so the container starts without the dropped link.
            for c_ in live["containers"]:
                if not c_["running"] and name in (c_.get("networks") or {}):
                    _run(docker, "network", "disconnect", "-f", name, c_["id"], check=False)
            r = _run(docker, "network", "rm", name, check=False)
            if r.returncode:
                out["errors"].append(f"remove {name}: {(r.stderr or '').strip()[:160]}")
            else:
                out["removed"].append(name)
    out["drift"] = drift(p, live, store)
    out["plan"] = summary(p)
    if warns := warnings(p):
        out["warnings"] = warns
    _save(c.home, out)
    return out


def started_apps(docker: list[str], store: str = "wizardapps"):
    """Yield the id of every Wizard app whose container starts, as Docker reports it (blocks; ends with Docker)."""
    fmt = '{{index .Actor.Attributes "runtipi.appurn"}}'
    p = subprocess.Popen(docker + ["events", "--filter", "type=container", "--filter", "event=start",
                                   "--filter", "label=runtipi.appurn", "--format", fmt],
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    try:
        for line in p.stdout or []:
            app_id, _, st = line.strip().partition(":")
            if st == store and ID.fullmatch(app_id):
                yield app_id
    finally:
        p.kill()


def watch(step, docker_fn=None, debounce: float = 3.0, idle: float = 600.0, stop=None, events=None) -> None:
    """`wam serve`: every start of a Wizard app, whoever caused it (the App Store views, Runtipi's own UI, a restart,
    an update, a reboot), is followed by a reconcile, so its declared links and gateway network appear and stale ones
    go. The App Manager already started it without the shared network (its start-time policy); this adds what the
    declarations allow. Between events it reconciles every `idle` seconds without restarting anything (grants approved
    in the UI). `step(restart: bool)` runs one reconcile; `events` (tests) replaces Docker's event stream."""
    import queue
    import threading
    q: queue.Queue = queue.Queue()

    def reader():
        while not (stop and stop.is_set()):
            try:
                for app_id in (events if events is not None else started_apps((docker_fn or docker_cmd)())):
                    q.put(app_id)
                if events is not None:
                    return
            except Exception:  # noqa: BLE001 - Docker restarting: try again
                pass
            time.sleep(10)

    threading.Thread(target=reader, name="wam-network-events", daemon=True).start()
    while not (stop and stop.is_set()):
        try:
            first = q.get(timeout=idle)
        except queue.Empty:
            step(False)
            continue
        if first is None:
            return
        deadline = time.time() + debounce   # one reconcile for a burst (an app's services start one by one)
        while time.time() < deadline:
            try:
                if q.get(timeout=max(0.05, deadline - time.time())) is None:
                    step(True)
                    return
            except queue.Empty:
                break
        step(True)


def _save(home: Path, res: dict) -> None:
    try:
        keep = {k: res.get(k) for k in ("enabled", "created", "removed", "overrides", "restarted", "pending_restart", "errors")}
        (home / "networks.json").write_text(json.dumps({"at": int(time.time()), **keep}, indent=2) + "\n")
    except OSError:
        pass


def summary(p: dict) -> dict:
    return {"networks": {n: sorted({f"{m['app']}/{m['service']}" for m in v["members"]}) for n, v in sorted(p["networks"].items())},
            "apps": {a["id"]: a["state"] for a in p["apps"]}}


def disable(c, restart_fn=None) -> dict:
    """Rollback: isolation off. Every managed override block is removed, apps go back to the shared network
    (restart), and wam's networks are deleted. `wam network on` (or a reconcile with isolation on) redoes it."""
    set_enabled(c.home, False)
    return reconcile(c, restart_fn=restart_fn)


# ---------------------------------------------------------------- the connections report (CLI, apps.json, UI)

def report(c, rt=None, p: dict | None = None, live: dict | None = None) -> dict:
    """Per app: what it can reach (and why), who reaches it, how the gateway reaches it, internet access, and the
    live check (actual Docker membership vs the declarations)."""
    from .cli import STORE
    if p is None:
        p, _ = build(c, rt)
    try:
        live = live if live is not None else observe(docker_cmd(), STORE)
        rows, live_ok = drift(p, live, STORE), True
    except (OSError, NetworkError, subprocess.SubprocessError, ValueError) as e:
        rows, live_ok, live = [], False, {"networks": {}, "containers": []}
        err = str(e)[:160]
    else:
        err = ""
    by_app: dict[str, list] = {}
    for r in rows:
        by_app.setdefault(r["app"], []).append(r)
    apps = []
    invalid_networks = {name for name, planned in p["networks"].items()
                        if name in live["networks"] and not network_matches(planned, live["networks"][name])}
    shared_docker = os.environ.get("RUNTIPI_DOCKER_NETWORK") or SHARED_DOCKER
    box_kinds = kinds.box_kinds(getattr(c, "home", None))   # the owner's own groups (app-kinds.json)
    for a in p["apps"]:
        out_edges = [e for e in p["edges"] if e["from"] == a["id"]]
        in_edges = [e for e in p["edges"] if e.get("provider") == a["id"]]
        problems = [f"{name}: a different network with this name exists (wrong ownership or internal flag)"
                    for name in sorted(invalid_networks)
                    if any(m["app"] == a["id"] for m in p["networks"][name]["members"])]
        for r in by_app.get(a["id"], []):
            if r["on_shared"] and not r["should_share"] and a["state"] in ("isolated", "exposed"):
                problems.append(f"{r['service']} is still on the shared network (every app can reach it)")
            for n in r["missing"]:
                problems.append(f"{r['service']} is not on {n}")
            for n in r["extra"]:
                problems.append(f"{r['service']} is on {n}, which nothing declares")
            for n in r.get("alias_missing") or []:
                problems.append(f"{r['service']} answers on {n} without its name")
            for n in r.get("lost") or []:
                problems.append(f"{r['service']} lost its own network {n}")
        containers = [x for x in live["containers"] if x["urn"] == f"{a['id']}:{STORE}"]
        running = any(x["running"] for x in containers)
        if a["state"] == "isolated":
            internet = True                       # the app's own bridge (wizard-app-<id>) is not internal
        elif a["state"] in ("host-network",):
            internet = True
        else:
            internet = None if not containers else any(
                n in live["networks"] and not live["networks"][n]["internal"] for x in containers for n in x["networks"])
        if a["state"] == "host-network":
            gw = "is on the server's network"
        elif p["gateway"]["path"] == "network" and a["state"] in ("isolated", "exposed") and a["id"] not in p["gateway"]["core"]:
            gw = f"through {gw_net(a['id'])}"
        elif a["state"] == "isolated" or a["state"] == "shared":
            gw = "on its published 127.0.0.1 port" if p["gateway"]["path"] == "loopback" else "over the shared network"
        else:
            gw = "on its published 127.0.0.1 port"
        apps.append({
            "id": a["id"], "name": a.get("name") or a["id"], "state": a["state"], "why": a.get("why") or "",
            # the group the Connections map shows it in (wam/kinds.py): agent | app | agent-app | connector; Wizard's
            # own core carries the "comes with Wizard" badge (builtin) wherever the rule puts it
            "kind": kinds.kind_of(a.get("wizard"), a["id"] in p["gateway"]["core"], box_kinds.get(a["id"])),
            **({"builtin": True} if a["id"] in p["gateway"]["core"] else {}),
            **({"privacy": "private"} if (a.get("wizard") or {}).get("private") else {}),
            # the jobs it does for other apps (wizard.md provides:): the phone list says why an app is linked to it
            "provides": list(a.get("provides") or []),
            "running": running, "internet": internet, "gateway": gw, "host_access": a.get("host_access") or [],
            "can_reach": [{"to": e["provider"] or e["to"], "declared": e["to"], "reason": e["reason"], "state": e["state"],
                           "network": e.get("network")} for e in out_edges] +
                         # a link is one Docker network shared by exactly two apps: the provider can open connections
                         # back to the consumer too (Docker networks are two-way); shown so the view never understates it
                         [{"to": e["from"], "declared": None, "reason": "two-way link", "state": "peer", "network": e.get("network")}
                          for e in in_edges if e["state"] == "link"] +
                         # fresh boxes: an app shares its wizard-gw-<id> with the shell, Agent Service and agent, so it
                         # can open connections to them too (the gateway path, not another app)
                         [{"to": core, "declared": None, "reason": "gateway network", "state": "core", "network": gw_net(a["id"])}
                          for core in p["gateway"]["core"] if gw_net(a["id"]) in p["networks"] and core != a["id"]
                          and any(m["app"] == core for m in p["networks"][gw_net(a["id"])]["members"])
                          and not any(e["provider"] == core for e in out_edges)] +
                         # and the other way: a core component reaches every app whose gateway network it is on
                         [{"to": n["name"].removeprefix(GW_PREFIX), "declared": None, "reason": "gateway network",
                           "state": "gateway", "network": n["name"]}
                          for n in p["networks"].values() if n["kind"] == "gateway" and a["id"] in p["gateway"]["core"]
                          and any(m["app"] == a["id"] for m in n["members"])],
            "reached_by": [{"from": e["from"], "reason": e["reason"], "state": e["state"], "network": e.get("network")}
                           for e in in_edges] +
                          # fresh boxes: the shell, Agent Service and agent share this app's wizard-gw-<id> and can open
                          # connections to it (the gateway path)
                          [{"from": core, "reason": "gateway network", "state": "core", "network": gw_net(a["id"])}
                           for core in p["gateway"]["core"] if gw_net(a["id"]) in p["networks"] and core != a["id"]
                           and any(m["app"] == core for m in p["networks"][gw_net(a["id"])]["members"])
                           and not any(e["from"] == core for e in in_edges)] +
                          ([{"from": n["name"].removeprefix(GW_PREFIX), "reason": "gateway network", "state": "gateway",
                             "network": n["name"]}
                            for n in p["networks"].values() if n["kind"] == "gateway" and a["id"] in p["gateway"]["core"]
                            and any(m["app"] == a["id"] for m in n["members"])]),
            "drift": problems,
        })
        if p.get("open") is not None and a["id"] in {i for pr in p["open"]["links"] for i in pr} | p["open"]["mesh"] | p["open"]["out"]:
            o = p["open"]
            apps[-1]["open"] = {
                "mesh": a["id"] in o["mesh"],
                "links": sorted(n for pr, n in o["links"].items() if a["id"] in pr),
                "unreachable": sorted(({"app": next(iter(pr - {a["id"]})), "why": why}
                                       for pr, why in o["blocked"].items() if a["id"] in pr), key=lambda r: r["app"]),
                # cut by the owner, but both keep Runtipi's shared network (published through the reverse proxy)
                "unenforced": sorted(({"app": next(iter(pr - {a["id"]})), "why": why}
                                      for pr, why in o["unenforced"].items() if a["id"] in pr), key=lambda r: r["app"])}
    # Apps that keep Runtipi's shared network (isolation off, a published service, custom / host-access apps) can
    # all open connections to each other there, declared or not: list those peers both ways, so the report never
    # understates what an app can actually reach.
    sharing = sorted(a["id"] for a in p["apps"] if any(keeps_shared(a, s) for s in (a.get("services") or {})))
    for row in apps:
        if row["id"] in sharing:
            peers = [x for x in sharing if x != row["id"]]
            row["can_reach"] += [{"to": x, "declared": None, "reason": "shared network", "state": "shared-network",
                                  "network": shared_docker} for x in peers]
            row["reached_by"] += [{"from": x, "reason": "shared network", "state": "shared-network",
                                   "network": shared_docker} for x in peers]
    shared_members = sorted(n for n in (live["networks"].get(shared_docker) or {}).get("containers", []))
    res = {"schema": 1, "enabled": p["enabled"], "mode": p.get("mode") or "declared", "checked_at": int(time.time()), "live": live_ok,
           "gateway": p["gateway"], "apps": apps, "agents": kinds.agents(getattr(c, "home", None), getattr(c, "runtipi_root", None)),
           "main_agent_apps": kinds.main_agent_apps(kinds.agents_dir(getattr(c, "home", None), getattr(c, "runtipi_root", None))),
           "networks": [{"name": n, "kind": v["kind"], "internal": v["internal"],
                         "members": sorted({f"{m['app']}/{m['service']}" for m in v["members"]}),
                         "exists": n in live["networks"], "matches": network_matches(v, live["networks"].get(n))}
                        for n, v in sorted(p["networks"].items())],
           "shared_network": {"name": shared_docker, "containers": shared_members},
           "ok": live_ok and not invalid_networks and not any(x["drift"] for x in apps)
                 and all(network_matches(v, live["networks"].get(n)) for n, v in p["networks"].items())}
    # The owner's controls: Disconnect / Reconnect, Approve / Deny, Sensitive, and the recent notices.
    state = p.get("state")
    sensitive = set((state or {}).get("sensitive") or [])
    names = {a["id"]: a["name"] for a in apps}
    for row in apps:
        row["sensitive"] = row["id"] in sensitive
    res["owner_state"] = state is not None
    res["controls"] = [{**r, "label": f"{names.get(r['from'], r['from'])} → "
                                      f"{', '.join(names.get(x, x) for x in r['providers']) or r['to'].removeprefix('slot:')}"}
                       for r in p.get("controls") or []]
    res["sensitive"] = sorted(sensitive)
    res["notices"] = list(reversed((state or {}).get("notices") or []))[:20]
    if warns := warnings(p):
        res["warnings"] = warns
    if not live_ok:
        res["error"] = f"could not read Docker ({err})"
    return res


def describe(rep: dict) -> str:
    """`wam connections`: one block per app, plain words."""
    open_mode = rep.get("mode") == "open"
    mode = ("Open: everything is connected unless you disconnect it" if open_mode else
            "Declared: apps can't talk to each other unless connected (declared, or connected by you)")
    lines = [f"App isolation: {'on' if rep['enabled'] else 'OFF (every app can reach every app)'}"
             f"{f' ({mode})' if rep['enabled'] else ''}; gateway: {rep['gateway']['detail']}",
             f"Live check: {'matches the declarations' if rep['ok'] else 'DRIFT (see below)' if rep['live'] else rep.get('error')}",
             *[f"WARNING: {w}" for w in rep.get("warnings") or []], ""]
    word = {"link": "", "gateway": " (gateway network)", "external": " (outside Runtipi: not reachable from apps)",
            "host": " (from the server's network, on its published 127.0.0.1 port)",
            "peer": " (two-way: it uses this app over their link)",
            "core": " (Wizard core, over this app's gateway network)",
            "not-installed": " (not installed)", "unmanaged": " (not isolated: shared network)", "shared": " (shared network)",
            "not-approved": " (declared, but its grant is revoked or not approved yet: no network)",
            "pending": " (waiting for your approval: it is sensitive; no network)",
            "mesh": " (open mode: the mesh)",
            "sensitive": " (it is sensitive and you haven't connected them: no network)",
            "disconnected": " (you disconnected it: no network until you reconnect)",
            "collision": " (its network name is taken by another network: not connected, see `wam network reconcile`)",
            "shared-network": " (shared network: not declared, but reachable)"}
    for a in rep["apps"]:
        reach = [f"{e['to']}{word.get(e['state'], '')}" for e in a["can_reach"]]
        lines.append(f"{a['id']}  [{a['state']}{'' if a['running'] else ', stopped'}]")
        if a["why"]:
            lines.append(f"  note: {a['why']}")
        if a.get("open") is not None:
            cut = [f"{r['app']}{word.get(r['why'], '')}" for r in a["open"]["unreachable"]]
            lines.append(f"  can reach: every other app{(' except ' + ', '.join(cut)) if cut else ''} "
                         f"({'the mesh' if a['open']['mesh'] else str(len(a['open']['links'])) + ' links'})")
            for r in a["open"].get("unenforced") or []:
                lines.append(f"  NOT CUT: {r['app']} ({r['why']}): both keep Runtipi's shared network (published through the "
                             "reverse proxy), so they still reach each other; unpublish one to enforce it")
        else:
            lines.append(f"  can reach: {', '.join(reach) or 'no other app'}")
        by = [b["from"] + (" (shared network)" if b["state"] == "shared-network" else "")
              for b in a["reached_by"] if b["state"] in ("link", "gateway", "core", "shared-network")]
        if a.get("open") is not None:   # open mode is two-way: whoever it reaches reaches it
            by = ["every other app" + (" except " + ", ".join(r["app"] for r in a["open"]["unreachable"])
                                       if a["open"]["unreachable"] else "")]
        lines.append(f"  reached by: {', '.join(by) or 'no other app'}; agent gateway {a['gateway']}")
        lines.append(f"  internet: {'yes' if a['internet'] else 'no' if a['internet'] is False else 'unknown'}")
        for h in a["host_access"]:
            lines.append(f"  HOST ACCESS: {h}")
        for d in a["drift"]:
            lines.append(f"  DRIFT: {d}")
        if a.get("sensitive"):
            lines.append("  sensitive: new connections to it wait for your approval")
    waiting = [r for r in rep.get("controls") or [] if r["status"] == "pending"]
    if waiting:
        lines += ["", "Waiting for your approval (wam grants approve|deny <app> <to>):"]
        lines += [f"  {r['from']} -> {r['to']}" for r in waiting]
    off = [r for r in rep.get("controls") or [] if r["status"] == "disconnected"]
    # Declared mode: a cut on a pair no app declares (made while every app could talk) changes nothing; it is kept
    # for Open mode, and Connections leaves it out of the links (Details says it).
    idle = [r for r in off if rep.get("mode") == "declared" and r.get("origin") == "owner"]
    off = [r for r in off if r not in idle]
    if off:
        lines += ["", "Disconnected by you (wam grants grant <app> <to> reconnects):"]
        lines += [f"  {r['from']} -> {r['to']}" for r in off]
    if idle:
        lines += ["", "Cut by you while all apps could talk (no effect while apps are kept apart; kept for open mode):"]
        lines += [f"  {r['from']} -x {r['to']}" for r in idle]
    return "\n".join(lines)
