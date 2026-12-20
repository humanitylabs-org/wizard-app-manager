"""Keep the box's Tailscale up to date (wizard-app-manager#1757).

Setup installs Tailscale once and nothing updated it, so a box stayed on its install-day version past every later
security fix (Tailscale security bulletins, e.g. 1.98.9 and 1.104.4). Three parts:

- scripts/setup-private-access.sh turns on Tailscale's own auto-update at every install and WizardOS update, unless
  the owner turned it off by hand (that script, not this module).
- status(): the installed version against the minimum kept beside the release records
  (<release base>/host-minimums.json, {"tailscale": {"minimum": "1.104.4"}}; MINIMUM when it can't be read), in plain
  words, with the one fix. `wam tailscale`, `os.sh status` and `wam updates` (status()["tailscale"]) show it.
- update(): that fix, the owner-safe update: a package-manager upgrade of the `tailscale` package only, then a
  restart of tailscaled that never leaves it down. It waits up to RUNNING_WAIT seconds for the daemon to be Running and
  reports when it isn't (no retry loop), then checks that Serve is unchanged and the Wizard link answers again
  (LINK_WAIT). Needs root: as root, or through `sudo -n` where the owner has it; otherwise it says what to run.
Never signs in, never changes Tailscale's settings (it only puts back an auto-update the restart dropped), state or
Serve, never adds Funnel, SSH, routes or exit nodes.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request

MINIMUM = "1.104.4"           # the newest Tailscale security fix when this shipped; host-minimums.json moves it
CACHE_SECONDS = 600
RUNNING_WAIT = 120            # the restarted daemon must be Running within 2 minutes, else report it
LINK_WAIT = 60                # then the Wizard link must answer again within 60 s
BULLETINS = "https://tailscale.com/security-bulletins"
_minimum: dict[str, tuple[float, str]] = {}
_VER = re.compile(r"(\d+)\.(\d+)\.(\d+)")


def _key(v: str | None) -> tuple[int, ...] | None:
    # Not updates._key: Tailscale prints "1.104.4-t1234abcd-g5678" (and more lines), so take the first x.y.z found.
    m = _VER.search(v or "")
    return tuple(int(x) for x in m.groups()) if m else None


def older(have: str | None, want: str | None) -> bool:
    """`have` is a readable version below `want` (False when either can't be read)."""
    a, b = _key(have), _key(want)
    return bool(a and b and a < b)


def _run(cmd: list[str], timeout: float = 20, **kw) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kw)
    except (OSError, subprocess.SubprocessError):
        return None


def _base(base: str | None) -> str:
    from .updates import RELEASE_BASE
    return (base or os.environ.get("WIZARD_RELEASE_BASE") or RELEASE_BASE).rstrip("/")


def minimum(base: str | None = None, now=time.monotonic, fetch: bool = True) -> str:
    """The oldest Tailscale this box should run: host-minimums.json beside the release records, else MINIMUM.
    fetch=False (updates Off: nothing is read by itself) answers from the cache or MINIMUM only."""
    b = _base(base)
    hit = _minimum.get(b)
    if hit and (not fetch or now() - hit[0] < CACHE_SECONDS):
        return hit[1]
    if not fetch:
        return MINIMUM
    got = MINIMUM
    try:
        with urllib.request.urlopen(f"{b}/host-minimums.json", timeout=5) as r:
            v = (json.loads(r.read(65536)).get("tailscale") or {}).get("minimum")
        if isinstance(v, str) and _key(v):
            got = v
    except (OSError, ValueError, AttributeError):
        pass
    _minimum[b] = (now(), got)
    return got


def installed_version(run=_run) -> str | None:
    p = run(["tailscale", "version"], timeout=10)
    m = _VER.search(p.stdout.splitlines()[0]) if p and p.returncode == 0 and p.stdout else None
    return m.group(0) if m else None


def auto_update(run=_run) -> str:
    """Tailscale's own auto-update here: on, off (turned off by hand), unset or unknown."""
    p = run(["tailscale", "debug", "prefs"], timeout=10)
    try:
        a = (json.loads(p.stdout).get("AutoUpdate") or {}).get("Apply") if p and p.returncode == 0 else "?"
    except (ValueError, AttributeError):
        a = "?"
    return "on" if a is True else "off" if a is False else "unset" if a is None else "unknown"


def fix_command() -> str:
    """The one owner-safe fix, as an administrator types it."""
    wam = os.path.expanduser("~/.local/bin/wam")
    return f"sudo {wam if os.access(wam, os.X_OK) else shutil.which('wam') or 'wam'} tailscale update"


_status: dict[str, tuple[float, dict]] = {}


def cached_status(base: str | None = None, fetch: bool = True, now=time.monotonic) -> dict:
    """status() for the update check the shell polls: one look per CACHE_SECONDS; fetch=False reads no network."""
    key = f"{_base(base)}|{fetch}"
    hit = _status.get(key)
    if hit and now() - hit[0] < CACHE_SECONDS:
        return hit[1]
    st = status(base, fetch=fetch)
    _status[key] = (now(), st)
    return st


def status(base: str | None = None, run=_run, fetch: bool = True) -> dict:
    """{installed, version, minimum, outdated, auto_update, message, fix} (never raises)."""
    if not shutil.which("tailscale"):
        return {"installed": False, "version": None, "minimum": None, "outdated": False, "auto_update": None,
                "message": "Tailscale is not installed on this box.", "fix": None}
    have, want, auto = installed_version(run), minimum(base, fetch=fetch), auto_update(run)
    outdated = older(have, want)
    auto_words = {"on": "Tailscale updates itself", "off": "its auto-update was turned off by hand",
                  "unset": "its auto-update is not on"}.get(auto, "")
    if not have:
        msg = "Tailscale's version could not be read on this box."
    elif outdated:
        msg = (f"Tailscale {have} on this box is older than {want}, the oldest version with every current security "
               f"fix ({BULLETINS}). It needs an update: an administrator runs the command below once.")
    else:
        msg = f"Tailscale {have} is up to date (at least {want})" + (f"; {auto_words}." if auto_words else ".")
    return {"installed": True, "version": have, "minimum": want, "outdated": outdated, "auto_update": auto,
            "message": msg, "fix": fix_command() if outdated else None}


def describe(st: dict) -> str:
    lines = [f"Tailscale: {st['message']}"]
    if st.get("fix"):
        lines.append(f"Fix (administrator, once; updates only the tailscale package and restarts it): {st['fix']}")
    return "\n".join(lines)


# --- the owner-safe update ---------------------------------------------------------------------------------------

def _root_prefix(run=_run) -> list[str] | None:
    if os.geteuid() == 0:
        return []
    p = run(["sudo", "-n", "true"], timeout=10)
    return ["sudo", "-n"] if p and p.returncode == 0 else None


def _out(cmd: list[str], run=_run) -> str | None:
    p = run(cmd, timeout=20)
    return p.stdout if p and p.returncode == 0 else None


def _upgrade_command(run=_run) -> list[list[str]] | None:
    """The package manager's upgrade of the `tailscale` package only, or None (installed some other way)."""
    pkg = _out(["dpkg-query", "-W", "-f=${Status}", "tailscale"], run) if shutil.which("apt-get") else None
    if (pkg or "").endswith("installed"):
        lists = "/etc/apt/sources.list.d/tailscale.list"   # refresh only Tailscale's own package source when it has one
        refresh = ["apt-get", "update", "-qq"] + ([f"-oDir::Etc::sourcelist={lists}", "-oDir::Etc::sourceparts=-",
                                                   "-oAPT::Get::List-Cleanup=0"] if os.path.exists(lists) else [])
        return [refresh, ["env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "install", "-y", "-qq",
                          "--only-upgrade", "tailscale"]]
    for pm, verb in (("dnf", "upgrade"), ("yum", "update")):
        if shutil.which(pm) and _out(["rpm", "-q", "tailscale"], run) is not None:
            return [[pm, "-y", "-q", verb, "tailscale"]]
    return None


def _ts_status(run=_run) -> dict:
    p = run(["tailscale", "status", "--json"], timeout=15)
    try:
        return json.loads(p.stdout) if p and p.stdout else {}
    except ValueError:
        return {}


def _serve(run=_run) -> str | None:
    p = run(["tailscale", "serve", "status", "--json"], timeout=15)
    return p.stdout.strip() if p and p.returncode == 0 else None


def _answers(url: str) -> bool:
    try:
        urllib.request.urlopen(urllib.request.Request(url, method="HEAD"), timeout=10,
                               context=ssl.create_default_context())
        return True
    except urllib.error.HTTPError:
        return True                    # any HTTP answer: the link is back (a sign-in page counts)
    except (OSError, ValueError):
        return False


def update(base: str | None = None, run=_run, sleep=time.sleep, clock=time.monotonic, answers=_answers) -> dict:
    """Upgrade only the tailscale package, restart tailscaled and prove it came back. Never loops on a failure."""
    before = status(base, run)
    out = {"ok": False, "before": before.get("version"), "after": None, "minimum": before.get("minimum"),
           "running": None, "serve_unchanged": None, "link": None, "link_answers": None, "message": ""}
    if not before.get("installed"):
        return {**out, "message": before["message"]}
    pre = _root_prefix(run)
    if pre is None:
        return {**out, "message": f"Updating Tailscale needs an administrator. Run: {fix_command()}"}
    steps = _upgrade_command(run)
    if not steps:
        return {**out, "message": "Tailscale was not installed with apt, dnf or yum here, so WizardOS can't update "
                                  "it safely. Update it the way it was installed."}
    serve_before = _serve(run)
    ts = _ts_status(run)
    was = ts.get("BackendState") or "unknown"
    dns = ((ts.get("Self") or {}).get("DNSName") or "").rstrip(".")
    out["link"] = f"https://{dns}/" if dns else None
    failed = None
    for cmd in steps:
        p = run(pre + cmd, timeout=600)
        if not p or p.returncode != 0:
            said = ((p.stderr or p.stdout or "").strip().splitlines() or ["failed"])[-1] if p else "did not run"
            failed = f"{' '.join(cmd)}: {said}"
            break
    # Restart only onto a new package (a failed step changed nothing: no needless drop of the link), and start it if
    # it is not running either way: never leave it down.
    if not failed:
        run(pre + ["systemctl", "restart", "tailscaled"], timeout=60)
    p = run(["systemctl", "is-active", "--quiet", "tailscaled"], timeout=15)
    if not p or p.returncode != 0:
        run(pre + ["systemctl", "start", "tailscaled"], timeout=60)
    # Back = Running again (a box that was signed in), or answering in the state it had (one not signed in yet).
    def back(st: str) -> bool:
        return st == "Running" if was == "Running" else st not in ("unknown", "NoState", "Starting")
    end, state = clock() + RUNNING_WAIT, ""
    while True:
        state = _ts_status(run).get("BackendState") or "unknown"
        if back(state) or clock() >= end:
            break
        sleep(3)
    out["running"] = back(state)
    out["after"] = installed_version(run)
    if not out["running"]:
        out["message"] = (f"tailscaled is not back {RUNNING_WAIT // 60} minutes after the restart (state {state}, it "
                          f"was {was}). WizardOS stopped here and did not retry; check `systemctl status tailscaled`.")
        return out
    # A node that never signed in keeps its preferences only in memory, so the restart drops an auto-update that was
    # on, or one the owner turned off by hand: put back what it had (only Tailscale's own setting, only if it had one).
    had = before.get("auto_update")
    if had in ("on", "off") and auto_update(run) == "unset":
        run(pre + ["tailscale", "set", "--auto-update" + ("" if had == "on" else "=false")], timeout=20)
    out["serve_unchanged"] = _serve(run) == serve_before
    if out["link"]:
        end = clock() + LINK_WAIT
        while not (ok := answers(out["link"])) and clock() < end:
            sleep(3)
        out["link_answers"] = ok
    new_ok = bool(_key(out["after"])) and not older(out["after"], out["minimum"])
    out["ok"] = not failed and out["serve_unchanged"] and out["link_answers"] is not False and new_ok
    words = [f"Tailscale {out['before']} -> {out['after']}, " + ("running." if state == "Running" else f"{state}.")]
    if failed:
        words.append(f"The upgrade step failed ({failed}).")
    elif not new_ok:
        words.append(f"Still older than {out['minimum']}: the package source offers nothing newer yet.")
    if not out["serve_unchanged"]:
        words.append("Its Serve settings differ from before the update.")
    if out["link_answers"] is False:
        words.append(f"The Wizard link {out['link']} did not answer within {LINK_WAIT} s.")
    elif out["link_answers"]:
        words.append("The Wizard link answers.")
    out["message"] = " ".join(words)
    return out


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="wam tailscale", description="Tailscale version check and owner-safe update")
    ap.add_argument("action", nargs="?", choices=("status", "update"), default="status")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if a.action == "update":
        res = update()
        print(json.dumps(res, indent=2) if a.json else res["message"])
        return 0 if res["ok"] else 1
    st = status()
    print(json.dumps(st, indent=2) if a.json else describe(st))
    return 1 if st.get("outdated") else 0


if __name__ == "__main__":
    sys.exit(main())
