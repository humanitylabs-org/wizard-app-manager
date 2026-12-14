"""Cloud switches stay off until the owner turns them on (wizard-os DECISIONS #118, wizard-os#1617).

A cloud switch sends personal data off the box (wizard-os docs/APP_SWITCHES.md "Cloud switches"). Its app declares
it in wizard.md (`switches.cloud`) and its listing entry carries `cloud`; while it is on, the entry carries
`owner_flip: {by, at}` written by the app's owner-only POST. `audit()` reads every installed app's switches as the
owner (app_switches, owner proof) and turns off each cloud switch that is on with no owner-flip record: an update, a
migration or a state adoption turned it on, not the owner. `wam doctor` shows the result; the nightly maintenance run
calls it too.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import app_switches


def owner_flipped(row: dict) -> bool:
    f = row.get("owner_flip")
    return (isinstance(f, dict) and isinstance(f.get("by"), str) and bool(f["by"].strip())
            and isinstance(f.get("at"), (int, float)) and not isinstance(f.get("at"), bool) and f["at"] > 0)


def audit(home: Path | None = None, apps=None, opener=None, fix: bool = True) -> dict:
    """{checked, unopted: [{id, off, error?}], unchecked: [{id, error}]} over every installed app with switches."""
    h = app_switches._home(home)
    apps = app_switches.declared(h) if apps is None else apps
    out: dict = {"checked": 0, "unopted": [], "unchecked": []}
    if not apps:
        return out

    def one(app):
        res: dict = {"checked": 0, "unopted": [], "unchecked": []}
        try:
            doc = app_switches._call(h, app, opener=opener)
        except app_switches.AppSwitchError as e:
            if app.get("cloud"):
                res["unchecked"].append({"id": app["id"], "error": str(e)[:200]})
            return res
        cloud = set(app.get("cloud") or [])
        for s in doc.get("switches") or []:
            if not isinstance(s, dict) or not app_switches.SWITCH_ID.fullmatch(str(s.get("id") or "")):
                continue
            if s["id"] not in cloud and not s.get("cloud"):
                continue
            res["checked"] += 1
            if s.get("on") is not True or owner_flipped(s):
                continue
            row = {"id": f"{app['id']}:{s['id']}", "off": False}
            if fix:
                try:
                    j = app_switches._call(h, app, {"id": s["id"], "on": False}, opener=opener)
                    row["off"] = not any(isinstance(x, dict) and x.get("id") == s["id"] and x.get("on") is True
                                         for x in j.get("switches") or [])
                except app_switches.AppSwitchError as e:
                    row["error"] = str(e)[:200]
            res["unopted"].append(row)
        return res

    with ThreadPoolExecutor(max_workers=min(8, len(apps))) as ex:
        for res in ex.map(one, apps):
            out["checked"] += res["checked"]
            out["unopted"] += res["unopted"]
            out["unchecked"] += res["unchecked"]
    return out


def doctor_row(home: Path | None = None, apps=None, opener=None, fix: bool = True) -> tuple[str, bool | None, str]:
    name = "Cloud switches are on only by the owner's choice (DECISIONS #118)"
    try:
        r = audit(home, apps, opener, fix)
    except Exception as e:  # noqa: BLE001 - a doctor row never sinks the doctor
        return name, None, f"could not check: {str(e)[:160]}"
    if r["unopted"]:
        return name, False, "; ".join(
            f"{u['id']} was on without the owner's flip: " + ("switched off" if u["off"] else
                                                               "could not switch it off (" + u.get("error", "app kept it on") + ")")
            for u in r["unopted"])
    if r["unchecked"]:
        return name, None, "; ".join(f"can't read {u['id']}'s switches: {u['error']}" for u in r["unchecked"])
    return name, True, f"{r['checked']} cloud switch(es) checked"
