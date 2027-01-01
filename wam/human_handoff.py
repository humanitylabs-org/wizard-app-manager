"""Human Handoff for the box's host agent (humanitylabs-org/wizard-os#775). On for every host-agent box: the
switch `wizard/human-handoff` was approved at show-and-tell and removed (always on; no Settings row any more).

Connected accounts' "Set up the owner's Google app" (wizard-connectors skill, steps 3-8) runs its shipped
`google_cloud_setup.py` through the `hermes-human-handoff` CLI (doctor/start --purpose oauth/run/status/stop: a
fresh disposable browser profile and a private phone takeover over Tailscale Serve) and needs Python Playwright.
Nothing installed either, so the agent could never do the one-sign-in setup and the owner fell back to the manual flow.

`ensure()` gives the box's host agent the pinned public release humanitylabs-org/hermes-human-handoff v0.1.0:

  - the system pieces it needs that are missing (Xvfb, x11vnc, python3-venv, git) with `sudo -n apt-get`;
  - its own scripts/install.sh from the pinned commit: a private venv with Playwright 1.62.0 and websockify, the
    verified noVNC v1.7.0, a Playwright Chromium when there is no system browser (plus that Chromium's libraries,
    `sudo -n playwright install-deps chromium`), `~/.local/bin/hermes-human-handoff`, the `human-browser-handoff`
    skill in $HERMES_HOME/skills and its five-minute cleanup timer;
  - then `hermes-human-handoff doctor`, recorded in ~/.wizard-os/human-handoff.json (`wam human-handoff` shows it).

It runs on the hourly app-update tick, and at once from `wam human-handoff --ensure`.

Only for a host agent (a `hermes` on this box: alongside boxes). On a fresh box the agent is the stock Hermes
container, which can't run a host browser takeover; that engine is not changed here (James, 30 Nov, option A), so
the state says so and nothing is installed there. The same goes for a box that switched from alongside to standard
(#1961): its old host Hermes may still be on the disk, but it is off and wam/host_leftovers.py clears it away.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

REPO = "https://github.com/humanitylabs-org/hermes-human-handoff.git"
TAG = "v0.1.0"
COMMIT = "7ae46d31e1d50533d9d7c8c01b774340b62f7e09"
STATE = "human-handoff.json"          # in the Wizard home (~/.wizard-os)
CLI = "hermes-human-handoff"
SKILL = "human-browser-handoff"
APT_FOR = {"Xvfb": "xvfb", "x11vnc": "x11vnc", "git": "git"}
TIMEOUT = 1800


def _home(home: Path | None) -> Path:
    from .updates import _home as h
    return h(home)


def hermes_home() -> Path:
    from .alongside import hermes_home as h
    return h()


def host_agent() -> str | None:
    """The host Hermes binary, when the box's agent runs on the host (where this CLI must run). None on a fresh box."""
    from .alongside import hermes_binary
    return hermes_binary()


def paths() -> dict[str, Path]:
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return {"src": data / "wizard-human-handoff" / "src",                  # the pinned source (uninstall.sh lives here)
            "prefix": data / "hermes-human-handoff",                       # install.sh's own venv + noVNC
            "bin": Path.home() / ".local" / "bin" / CLI,
            "skill": hermes_home() / "skills" / SKILL / "SKILL.md"}


def load(home: Path | None = None) -> dict:
    try:
        st = json.loads((_home(home) / STATE).read_text())
    except (OSError, ValueError):
        return {}
    return st if isinstance(st, dict) else {}


def _save(home: Path | None, st: dict) -> dict:
    h = _home(home)
    h.mkdir(parents=True, exist_ok=True)
    st = {**st, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    tmp = h / (STATE + ".tmp")
    tmp.write_text(json.dumps(st, indent=2) + "\n")
    os.replace(tmp, h / STATE)
    return st


@contextlib.contextmanager
def _locked(home: Path | None):
    h = _home(home)
    h.mkdir(parents=True, exist_ok=True)
    with open(h / "human-handoff.lock", "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _run(argv, run=subprocess.run, timeout: int = TIMEOUT, env: dict | None = None, cwd: str | None = None):
    try:
        return run(argv, capture_output=True, text=True, timeout=timeout, env=env, cwd=cwd)
    except (OSError, subprocess.SubprocessError) as e:
        return subprocess.CompletedProcess(argv, 127, "", str(e))


def _tail(p) -> str:
    return ((p.stderr or "") + (p.stdout or "")).strip()[-400:]


def _venv_ok(run=subprocess.run) -> bool:
    p = _run(["python3", "-c", "import ensurepip, venv"], run, 30)   # install.sh runs `python3 -m venv`
    return p.returncode == 0


def missing_packages(which=shutil.which, run=subprocess.run) -> list[str]:
    """Ubuntu/Debian packages the release needs that this box lacks."""
    out = [pkg for cmd, pkg in APT_FOR.items() if not which(cmd)]
    if not _venv_ok(run):
        out.append("python3-venv")
    return out


def _sudo_apt(pkgs: list[str], run=subprocess.run) -> tuple[bool, str]:
    lock = ["-o", "DPkg::Lock::Timeout=600"]
    env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
    p = _run(["sudo", "-n", "apt-get", *lock, "update", "-qq"], run, 900, env)
    if p.returncode == 0:
        p = _run(["sudo", "-n", "apt-get", *lock, "install", "-y", "-qq", *pkgs], run, 1200, env)
    return p.returncode == 0, _tail(p)


def doctor(binary: str, run=subprocess.run) -> dict:
    """`hermes-human-handoff doctor` as JSON: {ready, missing, ...} (never secrets: it prints paths and booleans)."""
    p = _run([binary, "doctor"], run, 60)
    try:
        doc = json.loads(p.stdout)
    except ValueError:
        doc = {}
    if not isinstance(doc, dict):
        doc = {}
    keep = {k: doc.get(k) for k in ("ready", "missing", "browser", "tailnet_connected", "serve_access") if k in doc}
    if "tailscale_error" in doc:
        keep["tailscale_error"] = str(doc["tailscale_error"])[:200]
    keep["ready"] = bool(p.returncode == 0 and doc.get("ready"))
    if not doc:
        keep["error"] = _tail(p) or f"exit {p.returncode}"
    return keep


def _fetch(src: Path, run=subprocess.run) -> str | None:
    """The pinned release into `src`, proven to be exactly COMMIT. Returns an error, or None."""
    tmp = src.with_name(src.name + ".new")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.parent.mkdir(parents=True, exist_ok=True)
    p = _run(["git", "-c", "advice.detachedHead=false", "clone", "--quiet", "--depth", "1", "--branch", TAG, REPO,
              str(tmp)], run, 300)
    if p.returncode != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        return f"could not fetch {TAG}: {_tail(p)}"
    head = _run(["git", "-C", str(tmp), "rev-parse", "HEAD"], run, 30).stdout.strip()
    if head != COMMIT:
        shutil.rmtree(tmp, ignore_errors=True)
        return f"{TAG} is {head[:12] or 'unknown'}, expected {COMMIT[:12]}: not installed"
    shutil.rmtree(src, ignore_errors=True)
    os.replace(tmp, src)
    return None


def _playwright_browser(binary: str, run=subprocess.run) -> bool:
    return "ms-playwright" in str(doctor(binary, run).get("browser") or "")


def _browser_starts(binary: str, run=subprocess.run) -> bool:
    browser = str(doctor(binary, run).get("browser") or "")
    if not browser:
        return False
    return _run([browser, "--headless=new", "--no-sandbox", "--disable-gpu", "--dump-dom", "about:blank"],
                run, 60).returncode == 0


def ensure(home: Path | None = None, run=subprocess.run, which=shutil.which) -> dict:
    """Bring this box in line: on for every host-agent box (humanitylabs-org/wizard-os#775, switch removed)."""
    with _locked(home) as got:
        if not got:
            return {"state": "busy", "note": "another `wam human-handoff` run is going"}
        return _ensure(home, run, which)


def _ensure(home, run, which) -> dict:
    st = load(home)
    p = paths()
    base = {"release": TAG, "commit": COMMIT}
    from .host_leftovers import switched
    if not host_agent() or switched(_home(home)):     # keeps what an earlier run installed (nothing to remove to)
        keep = {k: st[k] for k in ("installed_by_wam", "commit") if k in st}
        return _save(home, {**base, **keep, "state": "no-host-agent",
                            "note": "this box's agent is the stock Hermes container; Human Handoff runs only next to "
                                    "a host Hermes, so Connected accounts' Google setup stays manual here"})
    if p["bin"].exists() and not st.get("installed_by_wam"):
        return _save(home, {**base, "state": "hand-installed", "installed_by_wam": False,
                            "note": f"{p['bin']} was installed by hand; left as it is",
                            "doctor": doctor(str(p["bin"]), run)})
    fresh = (st.get("installed_by_wam") and st.get("commit") == COMMIT and p["bin"].exists()
             and p["skill"].is_file() and (p["src"] / "scripts" / "uninstall.sh").is_file())
    if not fresh:
        need = missing_packages(which, run)
        if need:
            ok, why = _sudo_apt(need, run)
            if not ok:
                return _save(home, {**base, "state": "needs-packages", "packages": need,
                                    "remedy": "sudo apt-get install -y " + " ".join(need) + ", then: wam human-handoff --ensure",
                                    "error": why})
        if not which("tailscale"):
            return _save(home, {**base, "state": "needs-tailscale",
                                "remedy": "install and sign in to Tailscale, then: wam human-handoff --ensure"})
        err = _fetch(p["src"], run)
        if err:
            return _save(home, {**base, "state": "failed", "error": err})
        env = {**os.environ, "HERMES_HOME": str(hermes_home())}
        r = _run(["bash", str(p["src"] / "scripts" / "install.sh")], run, TIMEOUT, env, str(p["src"]))
        if not p["bin"].exists():                         # install.sh exits 2 after installing when doctor fails
            return _save(home, {**base, "state": "failed", "error": _tail(r)})
        st = _save(home, {**base, "state": "installed", "installed_by_wam": True})
    deps = st.get("browser_deps")
    if deps not in ("ok", "installed") and _playwright_browser(str(p["bin"]), run):
        if _browser_starts(str(p["bin"]), run):
            deps = "ok"
        else:                                             # Playwright's Chromium needs libraries a stock box lacks
            venv_py = str(p["prefix"] / "venv" / "bin" / "python")
            q = _run(["sudo", "-n", venv_py, "-m", "playwright", "install-deps", "chromium"], run, 1200)
            deps = ("installed" if q.returncode == 0 and _browser_starts(str(p["bin"]), run)
                    else "needs: sudo " + venv_py + " -m playwright install-deps chromium")
    d = doctor(str(p["bin"]), run)
    state = "ready" if d.get("ready") else "not-ready"
    out = {**base, "state": state, "installed_by_wam": True, "cli": str(p["bin"]), "skill": str(p["skill"]),
           "doctor": d}
    if deps:
        out["browser_deps"] = deps
    remedy = remedy_for(d)
    if remedy:
        out["remedy"] = remedy
    return _save(home, out)


def remedy_for(d: dict) -> str | None:
    """What the owner does when doctor is not ready, in one line (the takeover link only works over Tailscale)."""
    missing = [str(m) for m in (d.get("missing") or [])]
    if d.get("ready") or not missing:
        return None
    if missing == ["running-tailscale-with-serve-access"]:
        try:
            import pwd
            user = pwd.getpwuid(os.getuid()).pw_name
        except (ImportError, KeyError):
            user = os.environ.get("USER") or "$USER"
        return ("everything else is in place; the phone takeover link needs this box on a tailnet with Tailscale Serve: "
                f"`sudo tailscale up` and `sudo tailscale set --operator={user}`, then: wam human-handoff --ensure")
    return "missing " + ", ".join(missing) + "; then: wam human-handoff --ensure"


def status(home: Path | None = None) -> dict:
    st = load(home)
    return st or {"state": "not-installed"}


def tick(home: Path | None = None) -> dict:
    """The hourly app-update tick: never raises."""
    try:
        return ensure(home)
    except Exception as e:  # noqa: BLE001
        return {"state": "error", "error": str(e)[:200]}


def describe(res: dict) -> str:
    s = res.get("state")
    if s == "not-installed":
        return "Human Handoff: not installed yet; the hourly tick or `wam human-handoff --ensure` installs it."
    if s == "ready":
        return f"Human Handoff {TAG}: ready ({res.get('cli')}); doctor passes."
    lines = [f"Human Handoff {TAG}: {s}"]
    for k in ("note", "remedy", "error", "browser_deps"):
        if res.get(k):
            lines.append(f"  {k}: {res[k]}")
    if isinstance(res.get("doctor"), dict) and res["doctor"].get("missing"):
        lines.append("  doctor missing: " + ", ".join(map(str, res["doctor"]["missing"])))
    return "\n".join(lines)
