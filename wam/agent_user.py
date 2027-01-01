"""The host account the box's own agent (the `hermes-agent` app) runs as: a setting, not a hand edit.

Opt-in, off by default: everything here (and every four-user branch elsewhere in wam) acts only when the root-owned
layout file exists. Single-user boxes (every box today): the stock image's uid 1000 (the Wizard user), nothing
written, nothing changed. Four-user boxes (get.sh with WIZARD_FOUR_USERS=1, or scripts/four-users/migrate.sh): the
agent is its own Linux account
(`wizard-app-access`), named in the root-owned /etc/wizard-users/layout (KEY=value lines, written by root only):

    APP_ACCESS_USER=wizard-app-access

Every place that acted as "uid 1000" on the agent's files asks `ids()` instead:
- the Hermes app's engine gets HERMES_UID/HERMES_GID (the stock image remaps its `hermes` user to them at boot and
  chowns its home) through a marked block `x-wizard-agent-user` in the app's user-config override, written by wam on
  install/update like its other blocks (so `wam doctor`'s hand-written override check and every rewrite keep it);
- `docker exec -u` in agent_link (plugin, config edit) and builder_bundle (runtime probe).
WIZARD_AGENT_UID/WIZARD_AGENT_GID override the layout file (tests, one-off repair).
"""
from __future__ import annotations

import json
import os
import pwd
import re
import sys
from pathlib import Path

LAYOUT = Path(os.environ.get("WIZARD_USERS_LAYOUT", "/etc/wizard-users/layout"))
MARK = "x-wizard-agent-user"
APP = "hermes-agent"
SERVICE = "hermes-agent-engine"
STOCK = (1000, 1000)


def _layout() -> dict:
    out: dict[str, str] = {}
    try:
        for line in LAYOUT.read_text().splitlines():
            m = re.fullmatch(r"\s*([A-Z_]+)=([A-Za-z0-9_.-]*)\s*", line)
            if m:
                out[m.group(1)] = m.group(2)
    except OSError:
        pass
    return out


def configured() -> bool:
    """True on a box whose agent has its own account (layout file or explicit override)."""
    return bool(os.environ.get("WIZARD_AGENT_UID") or _layout().get("APP_ACCESS_USER"))


def four_users_box() -> bool:
    """The opt-in switch on the wam side: True only when root wrote the four-user layout file. Every four-user code
    path in wam checks this first, so a box without the file behaves exactly as before."""
    return LAYOUT.is_file() and bool(_layout().get("APP_ACCESS_USER"))


def ids() -> tuple[int, int]:
    """(uid, gid) the agent's files belong to and its container user runs as."""
    u, g = os.environ.get("WIZARD_AGENT_UID", ""), os.environ.get("WIZARD_AGENT_GID", "")
    if u.isdigit():
        return int(u), int(g) if g.isdigit() else int(u)
    name = _layout().get("APP_ACCESS_USER")
    if name:
        try:
            pw = pwd.getpwnam(name)
            return pw.pw_uid, pw.pw_gid
        except KeyError:
            pass
    return STOCK


def user_arg() -> str:
    """`docker exec -u` value for the agent's own user."""
    u, g = ids()
    return f"{u}:{g}"


def block() -> dict | None:
    """The override block for the Hermes engine, None on a single-user box (stock compose already says 1000)."""
    if not configured():
        return None
    u, g = ids()
    return {"service": SERVICE, "environment": {"HERMES_UID": str(u), "HERMES_GID": str(g)}, "volumes": []}


def sync_app(runtipi_root, store: str, app_id: str) -> bool:
    """Write (or with no setting, remove) the block in the Hermes app's override. True when the file changed.
    A hand-written HERMES_UID with another value is the owner's: reported, left as it is."""
    if app_id != APP:
        return False
    from . import browser_boundary as _bb
    path = _bb.override_path(runtipi_root, store, app_id)
    b = block()
    if b is not None:
        try:   # an earlier hand edit (migrate.sh before this setting) with the same values is adopted silently
            _adopt_hand_values(path, b)
        except OSError:
            pass
    try:
        return _bb.write_overlay(path, b, MARK)
    except ValueError as e:
        print(f"note: {app_id} keeps its own HERMES_UID ({str(e)[:160]})", file=sys.stderr)
        return False


def _adopt_hand_values(path: Path, b: dict) -> None:
    """Drop hand-written HERMES_UID/GID lines that already equal the block's values (the block re-adds them)."""
    if not path.is_file():
        return
    text = path.read_text()
    if MARK in text:
        return
    want = b["environment"]
    out, in_eng, changed = [], False, False
    for line in text.split("\n"):
        if re.match(r"^  [A-Za-z0-9_-]+:\s*$", line):
            in_eng = line.strip() == f"{SERVICE}:"
        elif re.match(r"^\S", line):
            in_eng = False
        m = re.match(r"^\s+(HERMES_[UG]ID):\s*['\"]?(\d+)['\"]?\s*$", line)
        if in_eng and m and want.get(m.group(1)) == m.group(2):
            changed = True
            continue
        out.append(line)
    if changed:
        tmp = path.with_name(path.name + ".wam-tmp")
        tmp.write_text("\n".join(out))
        os.chmod(tmp, path.stat().st_mode & 0o777)
        tmp.replace(path)


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="wam agent-user", description="Which host account the box's agent runs as.")
    ap.add_argument("action", nargs="?", default="status", choices=("status", "sync"))
    a = ap.parse_args(argv)
    from .cli import Config, STORE
    c = Config()
    out = {"configured": configured(), "uid": ids()[0], "gid": ids()[1], "layout": str(LAYOUT)}
    if a.action == "sync":
        out["changed"] = sync_app(c.runtipi_root, STORE, APP)
    print(json.dumps(out, indent=2))
    return 0
