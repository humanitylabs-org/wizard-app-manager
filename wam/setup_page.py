"""`wam setup-page`: install/update the WizardOS first-run setup page (humanitylabs-org/wizard-setup).

The setup ("onboarding": name your Wizard, brain, private AI, Bring, first job) used to ship only inside the Try Wizard
Mac app, so every fix needed a Mac release and other boxes never got it. It is now a WizardOS component: the release
pins it (`components.wizard-setup`, a full commit; a release without the row follows main, like the Troubleshooter),
and every install and update runs this command:

1. fetch exactly that commit (shallow git, like `wam troubleshooter`) and check it is the setup page;
2. copy it to ~/.local/share/wizard-setup/<commit>/ with `wizard-setup.json` (repo, commit, release) beside
   server.py, byte-compile check server.py;
3. swap the `current` link to it (one atomic rename) and keep the previous copy for a rollback; older copies go.

Nothing is restarted here. On a Mac VM the guest's wizard-setup.service starts `current/server.py`; a running server
sees the link move and hands over by itself once setup is done or idle, so a Wizard mid-setup never loses a step or a
sign-in (wizard-setup server.py `watch_for_update`). Other boxes get the versioned files and run nothing yet.

WIZARD_SETUP_PAGE=0 skips it. Status lands in ~/.wizard-os/setup-page.json.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

REPO = "humanitylabs-org/wizard-setup"
COMPONENT = "wizard-setup"
MARKER = "wizard-setup.json"
REQUIRED = ("server.py", "hermes_brain.py", "backup_frontdoor.py", "static/index.html")
SKIP = {".git", ".github", "tests", "__pycache__"}
KEEP = 2                     # the current copy and the one before it
GUEST_PORT = 8930            # the Mac guest's wizard-setup.service


def _run(args, timeout=120, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, **kw)


def paths(home: Path | None = None) -> dict:
    share = Path(home or Path.home()) / ".local/share/wizard-setup"
    return {"share": share, "current": share / "current", "fetch": share / ".fetch"}


def pinned_source() -> tuple[str, str, bool, str | None]:
    """(repo, ref, pinned, release). A release that names the setup page pins its full commit; otherwise main."""
    from . import release_pins
    rel = release_pins.load() or {}
    row = (rel.get("components") or {}).get(COMPONENT) or {}
    version = rel.get("version") if isinstance(rel.get("version"), str) else None
    if row:
        repo, commit = str(row.get("repo") or REPO), str(row.get("commit") or "")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*", repo) \
                or not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise ValueError(f"release components.{COMPONENT} needs owner/repo and a full commit")
        return repo, commit, True, version
    return REPO, "main", False, version


def fetch(repo: str, ref: str, dest: Path) -> str:
    """Exactly `ref` of a public repo in dest (detached, clean). Returns the commit."""
    url = os.environ.get("WAM_SETUP_PAGE_REPO_URL") or f"https://github.com/{repo}.git"
    if not (dest / ".git").is_dir():
        dest.mkdir(parents=True, exist_ok=True)
        if _run(["git", "init", "-q", str(dest)]).returncode:
            raise ValueError("git init failed")
    g = ["git", "-C", str(dest)]
    _run([*g, "remote", "remove", "origin"])
    _run([*g, "remote", "add", "origin", url])
    last = ""
    for attempt in range(3):              # a dropped connection is retried, a wrong ref is not hidden
        p = _run([*g, "fetch", "-q", "--depth", "1", "origin", ref], 300)
        if not p.returncode:
            break
        last = (p.stderr or p.stdout).strip()[-200:]
        time.sleep(2 * (attempt + 1))
    else:
        raise ValueError(f"could not fetch {repo} {ref[:12]}: {last}")
    if (p := _run([*g, "checkout", "-q", "--force", "--detach", "FETCH_HEAD"])).returncode:
        raise ValueError(f"checkout failed: {p.stderr.strip()[-200:]}")
    _run([*g, "clean", "-qfdx"])
    head = _run([*g, "rev-parse", "HEAD"]).stdout.strip()
    if re.fullmatch(r"[0-9a-f]{40}", ref) and head != ref:
        raise ValueError(f"checkout is {head[:12]}, not the pinned {ref[:12]}")
    missing = [f for f in REQUIRED if not (dest / f).is_file()]
    if missing:
        raise ValueError(f"fetched tree is not the setup page ({', '.join(missing)} missing)")
    return head


def _marker(d: Path) -> dict | None:
    """The marker of the copy in d, or None (no copy there, or a broken one)."""
    try:
        m = json.loads((d / MARKER).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(m, dict) or any(not (d / f).is_file() for f in REQUIRED):
        return None
    return m


def installed(p: dict) -> dict | None:
    """The marker of the copy `current` points at, or None (nothing installed, or a broken copy)."""
    return _marker(p["current"])


def _copy(src: Path, dst: Path) -> None:
    shutil.copytree(src, dst, ignore=lambda d, names: [n for n in names if n in SKIP or n.endswith(".pyc")],
                    symlinks=False)


def _swap(p: dict, name: str) -> None:
    tmp = p["share"] / f".current.{os.getpid()}"
    tmp.unlink(missing_ok=True)
    tmp.symlink_to(name)
    os.replace(tmp, p["current"])           # one rename: a server starting now sees the old or the new copy, never none


def _prune(p: dict, keep: list[str]) -> list[str]:
    gone = []
    for d in p["share"].iterdir():
        if d.is_dir() and not d.is_symlink() and re.fullmatch(r"[0-9a-f]{40}", d.name) and d.name not in keep:
            shutil.rmtree(d, ignore_errors=True)
            gone.append(d.name)
    return gone


def serving(timeout: float = 2.0) -> dict | None:
    """What a setup server on this box answers on /api/version (the Mac guest's wizard-setup.service), or None."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{GUEST_PORT}/api/version", timeout=timeout) as r:
            d = json.loads(r.read(65536))
            return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def install(wizard_home: Path, home: Path | None = None, apply: bool = True) -> dict:
    """Install or update the setup page to the release's pin. Returns a status record (also saved unless dry run)."""
    p = paths(home)
    res: dict = {"state": "ready", "dir": str(p["current"])}

    def done(state: str, **kw) -> dict:
        res.update(state=state, **kw, at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        if apply:
            Path(wizard_home).mkdir(parents=True, exist_ok=True)
            tmp = Path(wizard_home) / "setup-page.json.tmp"
            tmp.write_text(json.dumps(res, indent=2) + "\n")
            tmp.replace(Path(wizard_home) / "setup-page.json")
        return res

    if os.environ.get("WIZARD_SETUP_PAGE", "1") == "0":
        return done("skipped", reason="WIZARD_SETUP_PAGE=0")
    try:
        repo, ref, pinned, release = pinned_source()
    except ValueError as e:
        return done("failed", reason=str(e))
    res.update(repo=repo, ref=ref, pinned=pinned, release=release)
    have = installed(p)
    res["previous"] = (have or {}).get("commit")
    if pinned and have and have.get("commit") == ref and have.get("repo") == repo:
        if apply and have.get("release") != release:      # same bits, a newer release: just say so in the marker
            (p["current"] / MARKER).write_text(json.dumps({**have, "release": release}, indent=2) + "\n")
        return done("ready", commit=ref, changed=False, serving=serving())
    if not apply:
        return {**res, "dry_run": True}
    p["share"].mkdir(parents=True, exist_ok=True)
    try:
        commit = fetch(repo, ref, p["fetch"])
    except (OSError, subprocess.TimeoutExpired, ValueError) as e:
        return done("failed", reason=str(e)[:300], commit=res["previous"],
                    note="the copy already installed (if any) keeps running")
    res["commit"] = commit
    if have and have.get("commit") == commit and have.get("repo") == repo:   # main has not moved
        return done("ready", changed=False, serving=serving())
    final = p["share"] / commit
    kept = _marker(final)
    if kept and kept.get("commit") == commit and kept.get("repo") == repo:
        # A rollback to a copy still on disk (maybe the one a setup server runs): it was checked when it was
        # installed and copies are immutable, so reuse it as is. Deleting it first would pull the files from
        # under a running server, and for good if the next step failed.
        try:
            if kept.get("release") != release:
                tmp = final / f".{MARKER}.{os.getpid()}"
                tmp.write_text(json.dumps({**kept, "release": release}, indent=2) + "\n")
                os.replace(tmp, final / MARKER)
            _swap(p, commit)
        except OSError as e:
            return done("failed", reason=str(e)[:300], commit=res["previous"],
                        note="the copy already installed (if any) keeps running")
        return _finish(p, res, commit, done)
    stage = p["share"] / f".{commit}.new"
    aside = p["share"] / f".{commit}.old.{os.getpid()}"
    shutil.rmtree(stage, ignore_errors=True)
    try:
        _copy(p["fetch"], stage)
        (stage / MARKER).write_text(json.dumps({
            "component": COMPONENT, "repo": repo, "commit": commit, "release": release, "pinned": pinned,
            "installed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}, indent=2) + "\n")
        py = shutil.which("python3") or sys.executable
        c = _run([py, "-c", "import ast,sys\nfor f in sys.argv[1:]: ast.parse(open(f).read(), f)",
                  *(str(stage / f) for f in REQUIRED if f.endswith(".py"))], 60)
        if c.returncode:
            raise ValueError(f"server does not compile: {(c.stderr or c.stdout).strip()[-200:]}")
        if final.exists() or final.is_symlink():  # not a usable copy of this commit: set aside, never delete first
            os.rename(final, aside)
        try:
            os.rename(stage, final)
        except OSError:
            if aside.exists() or aside.is_symlink():
                os.rename(aside, final)
            raise
        _swap(p, commit)
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        shutil.rmtree(stage, ignore_errors=True)
        return done("failed", reason=str(e)[:300], commit=res["previous"],
                    note="the copy already installed (if any) keeps running")
    finally:
        if aside.is_symlink():
            aside.unlink(missing_ok=True)
        else:
            shutil.rmtree(aside, ignore_errors=True)
    return _finish(p, res, commit, done)


def _finish(p: dict, res: dict, commit: str, done) -> dict:
    srv = serving()
    # Never delete the copy a setup server still runs from (it hands over only when setup is idle).
    keep = [commit] + [c for c in (res["previous"], (srv or {}).get("commit")) if isinstance(c, str) and c]
    res["pruned"] = _prune(p, keep)
    return done("ready", changed=True, serving=srv)


def describe(res: dict) -> str:
    st = res.get("state")
    if st == "ready":
        what = f"Setup page {str(res.get('commit') or '')[:12]}"
        if res.get("changed"):
            what += f" installed (was {str(res.get('previous') or 'none')[:12]})"
        else:
            what += " is current"
        srv = res.get("serving")
        if isinstance(srv, dict):
            same = srv.get("commit") == res.get("commit")
            what += ("; the running setup server is this copy" if same else
                     f"; the running setup server ({srv.get('from')}, {str(srv.get('commit') or '-')[:12]}) "
                     "switches to it once setup is idle")
        return what + f" ({res.get('dir')})"
    return f"Setup page {st}: {res.get('reason', '')}".rstrip(": ")
