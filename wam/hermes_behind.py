"""Tell the owner when this box's Hermes is behind its release's Hermes pin, with a one-tap update (wizard-os#1485).

The shared Hermes lock only decides what new installs and explicit updates get; nothing told an owner that the
box's engine had stayed behind the pin. Behind the box switch `wizard/hermes-behind-pin` (off by default; off = no
change from today: the fields below are only read by the shell while the switch is on, and the action refuses):

  status(home)   `hermes_update.status` plus, for every install type, `behind` (the running engine is older than the
                 release pin), `move_to` ({tag, commit}: exactly the pin, never newer), `can_update` (the one tap can
                 act here), `updating` (that update is running now) and `why_not` (plain words when it can't act).
                 - git checkout beside WizardOS: `wam hermes update`'s own answer (update_available).
                 - host Hermes installed outside WizardOS (official installer, package, desktop): its `/health`
                   version against the pinned tag. No button (WizardOS doesn't own it): the notice names the tag.
                 - the `hermes-agent` app (container): its installed recipe against the release's pinned one.
                 The button acts only when the box's release pins exactly the lock's approved promotion
                 (hermes_lock.promoted), so it never moves an engine the lock hasn't approved.
  start(home)    POST _updates {"action": "hermes_update"}: starts `wam hermes catch-up` detached (its own user unit).
  catch_up(home) what that runs: the existing explicit paths, to the box's own release pin only:
                 git host -> hermes_update.update (backup, health check on the pinned tag, rollback on failure);
                 container -> the release's pinned `hermes-agent` move (cli.release_updates, only that app; it waits
                 for running agent work like an ordinary update). Never automatic: only the owner's tap starts it.
  tell_once      one Notifications entry per behind version (remembered in <wizard home>/hermes-behind.json,
                 forgotten once Hermes is at the pin, so a later lapse is told again).
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

from . import hermes_update, updates

SWITCH = "wizard/hermes-behind-pin"
STATE = "hermes-behind.json"
NOTE_TITLE = "Hermes is behind the tested version"
VIEW = "/wizard-os-home/?view=updates"
UNIT = "wizard-os-hermes-catch-up"
APP = "hermes-agent"


def switch_on(home: Path | None = None) -> bool:
    from . import feature_switches
    return feature_switches.is_on(SWITCH, home, timeout=4)


def _release(home: Path, base: str | None) -> dict | None:
    from . import quick_update
    got = quick_update.release_doc(updates.installed(home) or "", base)
    return got[0] if got else None


def _app_row(home: Path) -> dict | None:
    try:
        apps = json.loads((home / "apps.json").read_text()).get("apps") or []
    except (OSError, ValueError, AttributeError):
        return None
    return next((a for a in apps if isinstance(a, dict) and a.get("id") == APP), None)


def _promoted(doc: dict | None) -> str | None:
    from . import hermes_promotion
    return hermes_promotion.promotion(doc) if doc else None


def status(home: Path | None = None, base: str | None = None, st: dict | None = None) -> dict:
    """`hermes_update.status` plus behind / move_to / can_update / updating / why_not (never raises)."""
    h = updates._home(home)
    st = dict(st if st is not None else hermes_update.status(h, base))
    out = {"behind": False, "can_update": False, "move_to": None, "updating": False, "why_not": None}
    try:
        rec = st.get("receipt") or {}
        out["updating"] = rec.get("state") == "running"
        tag, commit = st.get("target_tag"), st.get("target_commit")
        if not tag:
            return {**st, **out}
        out["move_to"] = {"tag": tag, "commit": commit}
        kind = st.get("install_type")
        doc = None
        if kind == "git":
            out["behind"] = bool(st.get("update_available")) and st.get("state") == "update_available"
        elif kind in ("official", "manual"):
            have, want = hermes_update._version(st.get("running_version")), hermes_update._version(tag)
            out["behind"] = bool(have and want and have < want)
            if out["behind"]:
                out["why_not"] = (f"This Hermes was installed outside WizardOS, so Wizard can't move it. Move it to "
                                  f"exactly {tag} (commit {str(commit or '')[:12]}), not a newer version.")
        elif kind == "container":
            row = _app_row(h)
            doc = _release(h, base)
            pin = ((doc or {}).get("default_apps") or {}).get("agent") or {}
            if row is not None and pin.get("app") == APP and pin.get("commit"):
                out["behind"] = row.get("commit") != pin["commit"]
                st["running_version"] = st.get("running_version") or (str(row.get("version") or "") or None)
                out["move_to"] = {"tag": tag, "commit": commit, "recipe": pin.get("index_version")}
        if out["behind"] and kind in ("git", "container"):
            doc = doc if doc is not None else _release(h, base)
            if _promoted(doc):
                out["can_update"] = not out["updating"]
            else:
                out["why_not"] = "This release's Hermes isn't an approved promotion yet, so Wizard won't move it."
    except Exception as exc:  # noqa: BLE001 - a status read must never fail because of this hint
        out["why_not"] = f"Cannot compare Hermes with the pin: {exc}"[:300]
    return {**st, **out}


# ---- the one tap ----------------------------------------------------------------------------------------------------

def start(home: Path | None = None, base: str | None = None, runner=subprocess.run) -> dict:
    """Start `wam hermes catch-up` detached (systemd user unit, else setsid). Only when status says it can act."""
    st = status(home, base)
    if st.get("updating"):
        return {"started": False, "note": "A Hermes update is already running.", "hermes": st}
    if not st.get("behind"):
        return {"started": False, "note": "Hermes is already at the tested version.", "hermes": st}
    if not st.get("can_update"):
        return {"started": False, "error": st.get("why_not") or "Wizard can't update this Hermes.", "hermes": st}
    wam = str(Path.home() / ".local/bin/wam")
    env = updates._run_env(home, base)
    sets = " ".join(f"--setenv={k}={shlex.quote(v)}" for k, v in env.items())
    envs = " ".join(f"{k}={shlex.quote(v)}" for k, v in env.items())
    cmd = f"{shlex.quote(wam)} hermes catch-up --json"
    script = (f"systemd-run --user --quiet --collect --unit {UNIT}-$(date +%s) {sets} {cmd} "
              f"|| ({envs} setsid nohup {cmd} </dev/null >/dev/null 2>&1 &)")
    r = runner(["bash", "-c", script], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        return {"started": False, "error": (r.stderr or r.stdout or "").strip()[-300:], "hermes": st}
    return {"started": True, "hermes": {**st, "updating": True, "can_update": False}}


def catch_up(home: Path | None = None, base: str | None = None) -> dict:
    """Move this box's Hermes to exactly its release pin through the existing explicit paths."""
    h = updates._home(home)
    st = status(h, base)
    if not st.get("behind"):
        return {"state": "up_to_date", "reason": "Hermes is already at the tested version."}
    if not st.get("can_update"):
        return {"state": "refused", "reason": st.get("why_not") or "Wizard can't update this Hermes."}
    pid = _promoted(_release(h, base))
    if not pid:
        return {"state": "refused", "reason": "This release's Hermes isn't an approved promotion."}
    if st.get("install_type") == "git":
        os.environ["WIZARD_HERMES_PROMOTION"] = pid   # the lock's own approved id for exactly this pin
        return hermes_update.update(h, base)
    return _container(h, st)


def _container(h: Path, st: dict) -> dict:
    """The release's pinned `hermes-agent` move (cli.release_updates, only that app), recorded like a host update."""
    try:
        with hermes_update._lock(h):
            out = {"state": "running", "from": st.get("running_version"), "to": (st.get("move_to") or {}).get("tag"),
                   "kind": "container", "pid": os.getpid(), "boot_id": updates.boot_id(),
                   "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}

            def save(state: str, reason: str) -> dict:
                out.update(state=state, reason=reason, updated_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
                hermes_update._save(h / "hermes-update.json", out)
                return dict(out)

            save("running", "Moving the hermes-agent app to the release's pinned Hermes.")
            try:
                from . import cli
                c = cli.Config()
                rt = c.runtipi()
                failed: dict = {}
                moved = cli.release_updates(c, rt, failed, only={APP})
                cli.write_registry(c, rt)
            except Exception as exc:  # noqa: BLE001 - recorded for the owner, the app stays on its old recipe
                return save("refused", f"The Hermes app could not be moved: {exc}"[:300])
            if failed:
                return save("rolled_back", f"The Hermes app update failed and it stays on its previous version: "
                                           f"{'; '.join(f'{k}: {v}' for k, v in failed.items())}"[:300])
            if APP not in moved and status(h).get("behind"):
                return save("refused", "The Hermes app was not moved (the lock or its install record refused it).")
            return save("updated", f"Hermes is at the tested version {out['to']}.")
    except BlockingIOError:
        return {"state": "busy", "reason": "Another Hermes update holds the lock."}


# ---- one Notifications entry -----------------------------------------------------------------------------------------

def _load(p: Path) -> dict:
    try:
        v = json.loads(p.read_text())
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def _notify(home: Path, title: str, message: str, link: str) -> bool:
    from types import SimpleNamespace
    from . import app_updates
    return app_updates._notify(SimpleNamespace(home=home), title, message, link=link, required=True)


def tell_once(home: Path | None, st: dict, notify=None) -> str:
    """One Notifications entry per behind version; forgotten once Hermes is at the pin. Returns what it did."""
    from . import backup_health
    h = updates._home(home)
    told = _load(h / STATE)
    if not st.get("behind"):
        if told:
            (h / STATE).unlink(missing_ok=True)
            return "cleared"
        return "nothing"
    to = (st.get("move_to") or {}).get("tag")
    tested = (st.get("move_to") or {}).get("recipe") or to   # the hermes-agent app: its recipe version
    key = f"{st.get('running_version') or '?'}->{to}"
    if told.get("told") == key:
        return "already told"
    have = st.get("running_version") or "an older version"
    msg = (f"Your Wizard's Hermes runs {have}; the version WizardOS tested is {tested}. "
           + ("Open Settings › About & updates and tap Update to move it to exactly that version."
              if st.get("can_update") else (st.get("why_not") or "")))
    base = backup_health._base_url(h)
    if not (notify or _notify)(h, NOTE_TITLE, msg.strip(), base + VIEW if base else ""):
        return "not delivered"
    h.mkdir(parents=True, exist_ok=True)
    tmp = h / f"{STATE}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps({"told": key, "at": int(time.time())}) + "\n")
    os.replace(tmp, h / STATE)
    return "told"


def after_read(home: Path | None, st: dict, on=None) -> str:
    """After the shell read the update status: with the switch on, tell the owner once (best effort)."""
    try:
        if not (on or switch_on)(home):
            return "off"
        return tell_once(home, st)
    except Exception as exc:  # noqa: BLE001 - a notice must never break the status read
        print(f"note: Hermes notice not sent: {exc}", file=sys.stderr)
        return "error"


def main(argv=None) -> int:
    """`wam hermes catch-up [--json]`: what the owner's Update tap runs (detached)."""
    out = catch_up()
    as_json = "--json" in (argv or [])
    print(json.dumps(out, indent=2) if as_json else f"Hermes: {out['state']} — {out.get('reason', '')}")
    return 0 if out["state"] in ("updated", "up_to_date") else 1
