"""Leaving alongside mode for good: what `wam alongside --off` has to undo besides the override files (#1839).

Alongside, the Agent Service (and a linked Claude app) runs as the owner: container uid 0 on rootless Docker, the
owner's own uid on rootful Docker. Everything it saved belongs to that identity. Without the override the store image
runs as its recipe's user again (1000:1000), which can't chmod files it doesn't own, so it crash-looped on start.

`begin` records what has to go back (<wizard home>/alongside-off.json) before the first change; `finish` stops each
app, hands its folders to the recipe's user and starts it again; `sync_agent_key` gives the Agent Service the new
container agent's API key; `wam bootstrap` also installs the agent runtime helper, which alongside mode never had, so
the Agent Service can make agents and reach a USB phone right after the switch (#1917). Each part leaves the record
once done, so an interrupted switch, or one made while the App Manager was down, is completed by the next `wam
bootstrap` or `wam app update`. A box switched off before this existed has no record: `stranded` recognises it by its
Agent Service state still belonging to the owner.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import yaml

from . import alongside

FILE = "alongside-off.json"
HOST = "alongside-host.json"          # which host Hermes this box ran alongside, for `wam backup move-agent` (#1853)
STOCK_USER = "1000:1000"
# The app folders an app writes in (the recipe's other mounts are wam's own or read-only).
APP_DIRS = ("data", "wizard-requests")
MEDIA_DIRS = ("Inbox", ".wizard-uploads")   # the two folders alongside.adopt_media handed over


# Hand what belongs to container uid $1 to $2 (uid:gid) in every folder under /give. On rootless Docker a file whose
# host owner or group is outside the user namespace reads as the overflow id, and container root has no rights over it.
# Our own file with such a group gets a group of ours first (alongside.GROUP_REPAIR); what belongs to another host user
# is left alone and printed (#1916). Container root can always do that on its own file, so when it fails the disk is
# full or read-only. `reach` skips the folders of other host users we may not even open.
GIVE = r"""
if grep -q 4294967295 /proc/self/uid_map; then exec find /give -mindepth 1 -user "$1" -exec chown -h "$2" {} +; fi
u=$(cat /proc/sys/kernel/overflowuid) g=$(cat /proc/sys/kernel/overflowgid) from=$1 to=$2
reach() {
  find /give -mindepth 1 -type d \( -user "$u" -o -group "$g" \) \
    ! -exec sh -c '{ cd "$1" && ls; } >/dev/null 2>&1' sh {} \; -prune "$@"
}
reach -o -user "$from" -group "$g" -exec chgrp -h 0 {} + || [ "$from" != 0 ] || exit 1
reach -o -user "$from" ! -group "$g" -exec chown -h "$to" {} + || exit 1
reach -print -o \( -user "$u" -o -user "$from" -group "$g" \) -print
"""


def _path(home: Path) -> Path:
    return Path(home) / FILE


def load(home: Path) -> dict | None:
    """The unfinished switch, or None. A box that turned alongside mode on again has nothing to finish."""
    if alongside.load(home):
        return None
    try:
        rec = json.loads(_path(home).read_text())
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) and isinstance(rec.get("apps"), dict) else None


def host_hermes(home: Path) -> str | None:
    """The home of the host Hermes this box left behind when it stopped running alongside it."""
    try:
        return json.loads((Path(home) / HOST).read_text())["hermes_home"] or None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save(home: Path, rec: dict) -> None:
    """Write what is left; nothing left removes the record."""
    p = _path(home)
    if not rec.get("apps") and not rec.get("media") and not rec.get("agent_key") and not rec.get("runtime"):
        p.unlink(missing_ok=True)
        return
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, indent=2) + "\n")
    tmp.replace(p)


def _numeric_user(value) -> str | None:
    m = re.fullmatch(r"(\d+)(?::(\d+))?", str(value if value is not None else "").strip())
    return f"{m[1]}:{m[2] or m[1]}" if m else None


def recipe_user(runtipi_root: Path, store: str, app_id: str, service: str) -> str | None:
    """The numeric user the installed recipe runs `service` as (None: it names none, the image decides)."""
    try:
        doc = yaml.safe_load((Path(runtipi_root) / "apps" / store / app_id / "docker-compose.yml").read_text()) or {}
        return _numeric_user(doc["services"][service].get("user"))
    except (OSError, yaml.YAMLError, KeyError, TypeError, AttributeError):
        return None


def recipe_images(runtipi_root: Path, store: str, app_id: str) -> list[str]:
    from .private import images
    recipe = Path(runtipi_root) / "apps" / store / app_id / "docker-compose.yml"
    try:
        return images(yaml.safe_load(recipe.read_text()) or {})
    except (OSError, ValueError, yaml.YAMLError, AttributeError):
        return []


def _claude_apps(runtipi_root: Path, store: str) -> dict[str, dict]:
    """Apps claude_login bound to the owner's Claude sign-in: {id: {from, to} when it also made them run as the
    owner, else {}: only a restart}. Read before claude_login_off removes the mark."""
    from . import claude_login
    out = {}
    for f in sorted((Path(runtipi_root) / "user-config" / store).glob("*/docker-compose.yml")):
        try:
            mark = claude_login._load(f).get(claude_login.MARK)
        except (OSError, ValueError, yaml.YAMLError):
            continue
        if not isinstance(mark, dict):
            continue
        was = _numeric_user(mark.get("user"))
        users = {recipe_user(runtipi_root, store, f.parent.name, s) for s in mark.get("services") or []} - {None}
        out[f.parent.name] = {"from": was.split(":")[0], "to": users.pop()} if was and len(users) == 1 else {}
    return out


def _service_part(runtipi_root: Path, store: str, app_id: str, uid: str) -> dict:
    return {"from": uid, "to": recipe_user(runtipi_root, store, app_id, app_id) or STOCK_USER}


def begin(home: Path, runtipi_root: Path, store: str, roles: dict[str, str]) -> dict | None:
    """Before alongside mode goes off: note who owns the data now and who has to own it afterwards."""
    st = alongside.load(home)
    if not st:
        return load(home)
    (Path(home) / HOST).write_text(json.dumps({"hermes_home": st["agent"].get("hermes_home")}) + "\n")
    uid = alongside.container_user(st["agent"]).split(":")[0]
    # The shell (UX) writes no data; it is listed so it restarts on the app network like the others.
    apps = {a: ({} if r == "shell" else _service_part(runtipi_root, store, a, uid)) for a, r in roles.items()}
    apps.update(_claude_apps(runtipi_root, store))
    rec = {"apps": apps, "media": {"from": uid, "to": STOCK_USER}, "agent_key": True, "runtime": True}
    _path(home).unlink(missing_ok=True)
    tmp = _path(home).with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, indent=2) + "\n")
    tmp.replace(_path(home))
    return rec


def stranded(home: Path, runtipi_root: Path, store: str, roles: dict[str, str]) -> dict | None:
    """A box switched off by an older App Manager: its Agent Service state (a folder only the service makes) still
    belongs to the owner's identity, which the recipe's user is not."""
    if alongside.load(home):
        return None
    apps = {}
    for app_id, role in roles.items():
        if role == "shell":
            continue
        try:
            owner = os.stat(Path(runtipi_root) / "app-data" / store / app_id / "data" / "state").st_uid
        except OSError:
            continue
        if owner != os.getuid():
            continue
        uid = alongside.container_user({"uid": os.getuid(), "gid": os.getgid()}).split(":")[0]
        part = _service_part(runtipi_root, store, app_id, uid)
        if part["to"].split(":")[0] != uid:
            apps[app_id] = part
    if not apps:
        return None
    return {"apps": apps, "media": {"from": next(iter(apps.values()))["from"], "to": STOCK_USER}, "agent_key": True,
            "runtime": True}


def give(folders: list[Path], part: dict, images: list[str], what: str) -> list[str]:
    """Hand everything in `folders` that belongs to container uid `from` to `to`, with a throwaway container of an
    image already on the box. Files of any other identity (an agent's own home) are left alone. Safe to repeat.
    Returns what stays behind because it belongs to another user of this machine, also said on stderr."""
    folders = [f for f in folders if f.is_dir()]
    if not folders or part["from"] == part["to"].split(":")[0]:
        return []
    if not re.fullmatch(r"\d+", part["from"]) or not re.fullmatch(r"\d+:\d+", part["to"]):
        raise SystemExit(f"{what}: bad owner in {FILE}")
    for f in folders:
        if not alongside._SAFE_PATH.match(str(f)):
            raise SystemExit(f"{what}: path {str(f)!r} has characters a command can't carry safely")
    images = alongside._images("", images)
    if not images:
        raise SystemExit(f"{what}: no image of the app is known")
    from .backup.dockercli import docker
    argv = docker()
    use = alongside.local_image(argv, images) or images[0]
    mounts = [x for i, f in enumerate(folders) for x in ("-v", f"{f}:/give/{i}")]
    out = alongside._helper_run(argv + ["run", "--rm", "--pull", "missing", "--network", "none", "--user", "0:0",
                                        "--entrypoint", "sh", *mounts, use, "-c", GIVE, "give",
                                        part["from"], part["to"]], what)
    left = [str(folders[int(m[1])]) + m[2] for m in re.finditer(r"^/give/(\d+)(.*)$", out or "", re.M)]
    if left:
        print(f"note: {left_note(left)}", file=sys.stderr)
    return left


def left_note(left: list[str]) -> str:
    """Paths are quoted: a file name is whatever someone called it."""
    more = f" and {len(left) - 3} more" if len(left) > 3 else ""
    return (f"left as they are, because they belong to another user of this machine: {', '.join(map(repr, left[:3]))}"
            f"{more}. To let your apps change them, give them the same owner as the other files there (sudo chown)")


def give_app(runtipi_root: Path, store: str, app_id: str, part: dict, images: list[str]) -> list[str]:
    base = Path(runtipi_root) / "app-data" / store / app_id
    return give([base / d for d in APP_DIRS], part, images, f"could not hand {app_id} its saved data back")


def give_media(runtipi_root: Path, part: dict, images: list[str]) -> list[str]:
    media = alongside.host_media_root(runtipi_root)
    return give([media / d for d in MEDIA_DIRS], part, images, "could not hand the attachment folders back")


def receipt_fresh(home: Path) -> bool:
    """The installer's read-back (release.json) also says which mode a re-run keeps (get.sh wos_mode)."""
    p = Path(home) / "release.json"
    try:
        doc = json.loads(p.read_text())
        if not isinstance(doc, dict) or doc.get("mode") != "alongside":
            return False
        mode = p.stat().st_mode & 0o777
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({**doc, "mode": "fresh"}, indent=2) + "\n")
        os.chmod(tmp, mode)
        tmp.replace(p)
        return True
    except (OSError, ValueError):
        return False


def finish(home: Path, rec: dict, *, runtipi_root: Path, store: str, is_up, stop, start, images, only=None) -> dict:
    """Do what is left in `rec`, app by app: stop, hand the data over, start. `is_up(id)`: it runs or tries to;
    `stop(id)` / `start(id)` raise when they fail; `images(id)`: its images, any on the box will do.
    Returns {"restarted": [...], "errors": {id: why}, "notes": [...]}; what failed stays in the record for
    the next run."""
    out: dict = {"restarted": [], "errors": {}, "notes": []}
    ids = [a for a in sorted(rec["apps"], key=lambda a: rec["apps"][a] == {}) if only is None or a in only]
    spare: list[str] = []
    for app_id in ids:
        part = rec["apps"][app_id]
        spare += images(app_id) if part else []
        try:
            if "up" not in part:   # kept in the record: a second try must still start an app the first one stopped
                rec["apps"][app_id] = part = {**part, "up": bool(is_up(app_id))}
                save(home, rec)
            if part["up"]:
                stop(app_id)
            if part.get("from"):
                left = give_app(runtipi_root, store, app_id, part, images(app_id))
                media = rec.get("media")
                if media:   # while nothing writes there
                    left += give_media(runtipi_root, media, spare)
                    rec["media"] = None
                if left:
                    out["notes"].append(left_note(left))
            if part["up"]:
                start(app_id)
                out["restarted"].append(app_id)
            del rec["apps"][app_id]
        except (SystemExit, RuntimeError, OSError, subprocess.SubprocessError) as e:
            out["errors"][app_id] = str(e.code if isinstance(e, SystemExit) else e)[:300]
        save(home, rec)
    return out
