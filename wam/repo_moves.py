"""Apps whose GitHub repo moved keep getting updates (wizard-app-manager#578).

A publisher can rename an app's repo or transfer it to another owner (oscarhenrycollins/wizard-mail became
humanitylabs-org/wizard-mail). The index then lists the app under the new name and delists the old key, but a box
keeps the old name in `.wizard-source` (and the app's config.json `source`). Everything that checks "is this the repo
the app came from" then refuses the new one: the Store's "installed repository conflict", the release defaults'
source check, and the rename check, so the app silently stops updating.

`follow()` fixes the record when, and only when, all of this holds:
  - the recorded repo is a public Standard source (never owner-private, local or link installs);
  - the index no longer lists the recorded repo, or still lists it but also lists the same app id under another
    repo (a stale listing of the old name, #829), or a Store selection / release pin names the new repo;
  - GitHub's redirect for the recorded repo (GET /repos/<old> answers 301) names the new repo;
  - both owners are first-party (the same publisher rule as installs, `index.allowed`);
  - the index lists the new repo and it publishes the SAME app id.
It then rewrites `repo`/`git` in `.wizard-source` (and `.wizard-selection`'s `repo`, which must match it) and the
config.json `source` URL in both apps/<store>/<id> and repos/<store>/apps/<id>. The commit and every other field are
left as they are, so the next update runs normally. Nothing else is touched.
"""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*")
ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
GITHUB_API = "https://api.github.com"
FOLLOWED_SOURCES = (None, "standard")   # index installs record no source or "standard"


def _token() -> str:
    """The box's GitHub login, when it has one (#914: the anonymous limit is 60 lookups an hour)."""
    try:
        from . import private
        return private.token() or ""
    except Exception:  # noqa: BLE001 - no login: ask anonymously
        return ""


def _github_json(url: str) -> dict:
    headers = {"User-Agent": "wizard-app-manager", "Accept": "application/vnd.github+json"}
    tok = _token() if url.startswith(GITHUB_API + "/") else ""   # never send the login to another host
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as r:   # urllib follows GitHub's 301 for a moved repo
        return json.load(r)


def github_name(repo: str, get=None) -> tuple[str | None, bool]:
    """(the name GitHub serves `repo` under now, True) when GitHub answered; (None, False) when the lookup failed
    (rate limit, network, an odd answer), with a WARNING in the log (#914: it used to fail silently)."""
    if not isinstance(repo, str) or not REPO.fullmatch(repo):
        return None, False
    api = os.environ.get("WAM_GITHUB_API", GITHUB_API).rstrip("/")
    try:
        doc = (get or _github_json)(f"{api}/repos/{urllib.parse.quote(repo)}")
    except urllib.error.HTTPError as e:
        if e.code == 404:   # GitHub answered: no such repo (deleted), so it moved nowhere
            return None, True
        print(f"WARNING: GitHub lookup of {repo} failed (HTTP {e.code}); its repo move can't be checked this run",
              file=sys.stderr)
        return None, False
    except (OSError, ValueError, urllib.error.URLError) as e:
        print(f"WARNING: GitHub lookup of {repo} failed ({type(e).__name__}: {str(e)[:120]}); "
              "its repo move can't be checked this run", file=sys.stderr)
        return None, False
    name = doc.get("full_name") if isinstance(doc, dict) else None
    if not (isinstance(name, str) and REPO.fullmatch(name)):
        print(f"WARNING: GitHub lookup of {repo} gave no repo name; its repo move can't be checked this run",
              file=sys.stderr)
        return None, False
    return name, True


def current_name(repo: str, get=None) -> str | None:
    """The name GitHub serves `repo` under now (follows a rename or transfer), or None when it can't tell."""
    return github_name(repo, get)[0]


def _same(a, b) -> bool:
    return isinstance(a, str) and isinstance(b, str) and a.lower() == b.lower()


def _listed_elsewhere(c, app_id: str, repo: str, search=None) -> bool:
    """True when the index lists the same app id under a repo other than `repo` (the hint that `repo` may have
    moved while its old listing is still there, #829). False when it can't tell."""
    from . import index
    try:
        hits = (search or (lambda i: index.search(c.index, id=i)))(app_id)
    except Exception:  # noqa: BLE001 - the index being down never moves anything
        return False
    return any(isinstance(h, dict) and h.get("id") == app_id and isinstance(h.get("repo"), str)
               and not _same(h["repo"], repo) for h in hits or [])


def target(c, app_id: str, repo: str, *, want: str | None = None, index_get=None, resolve=None,
           github=None, search=None, unchecked: list | None = None) -> dict | None:
    """The index record of the repo `repo` moved to, when that repo publishes the same app id `app_id`; else None.
    `want`: only follow to that repo (a Store selection or a release pin names the repo it expects).
    `unchecked`: gets `app_id` when the recorded repo may have moved (delisted, or the id is listed under another
    repo) but GitHub could not be asked; the caller then skips the app's update this run (#914)."""
    from . import index
    if not (isinstance(app_id, str) and ID.fullmatch(app_id) and isinstance(repo, str) and REPO.fullmatch(repo)):
        return None
    if want is not None and _same(want, repo):
        return None
    get = index_get or (lambda r: index._get(f"{c.index}/v1/apps/{r}"))
    try:
        old = get(repo)
    except Exception:  # noqa: BLE001 - the index being down never moves anything
        return None
    if not isinstance(old, dict):
        return None
    if old.get("listed", True) and old.get("install") and want is None and \
            not _listed_elsewhere(c, app_id, repo, search):
        return None   # still listed under the recorded name and nowhere else: nothing moved (no GitHub call)
    # Still listed but another repo publishes this id (or a caller names the repo it expects): the old listing may
    # just be stale (#829, the index re-checks weekly). GitHub's redirect below is what decides.
    new, answered = github_name(repo, github)
    if not answered and unchecked is not None:
        unchecked.append(app_id)
    if not new or _same(new, repo) or (want is not None and not _same(new, want)):
        return None
    if not index.allowed({"repo": repo}) or not index.allowed({"repo": new}):
        return None   # never follow to (or from) a publisher this box would not install from
    try:
        rec = (resolve or (lambda r: index.resolve(c.index, r)))(new)
    except Exception:  # noqa: BLE001 - not listed under the new name either: leave it
        return None
    if not isinstance(rec, dict) or rec.get("id") != app_id or not _same(rec.get("repo"), new):
        return None   # never follow to a different app
    return rec


# ---------------------------------------------------------------- the files

def _read(root: Path, rel: str) -> bytes | None:
    try:
        return (Path(root) / rel).read_bytes()
    except FileNotFoundError:
        return None
    except PermissionError:
        # A root-owned folder this user can't enter (0700 after a Runtipi restore, #1053): read it as root through
        # the runtipi container, the same way _write already writes such files.
        from . import app_rename
        return app_rename.rt_read("/data/" + rel)


def _write(root: Path, rel: str, data: bytes) -> None:
    """Atomic replace, keeping the file's mode; root-owned Runtipi files go through the runtipi container."""
    p = Path(root) / rel
    try:
        t = p.with_name(p.name + ".wam-repo-move")
        t.write_bytes(data)
        try:
            t.chmod(p.stat().st_mode & 0o777)
        except OSError:
            pass
        t.replace(p)
    except PermissionError:
        from . import app_rename
        app_rename.rt_write("/data/" + rel, data)


def _github_url(repo: str) -> str:
    return f"https://github.com/{repo}"


def _points_at(url, repo: str) -> bool:
    if not isinstance(url, str):
        return False
    u = url.strip().rstrip("/").removesuffix(".git")
    return u.lower() in (_github_url(repo).lower(), f"http://github.com/{repo}".lower())


def rewrite(root: Path, store: str, app_id: str, old: str, rec: dict, *, read=_read, write=_write) -> list[str]:
    """Point the recorded source of `app_id` at `rec`'s repo in both app folders. Returns the files changed.

    The live `.wizard-source` (the record every check reads) is written last, and a failed write puts back what
    was already written, so an interrupted rewrite still reads as the old name and the next run finishes it."""
    new = rec["repo"]
    git = (rec.get("install") or {}).get("git")
    git = git if isinstance(git, str) and _points_at(git, new) else _github_url(new)
    plan = []
    for d in (f"repos/{store}/apps/{app_id}", f"apps/{store}/{app_id}"):
        for name in ("config.json", ".wizard-selection", ".wizard-source"):
            rel = f"{d}/{name}"
            raw = read(root, rel)
            try:
                doc = json.loads(raw) if raw else None
            except ValueError:
                continue
            if not isinstance(doc, dict):
                continue
            if name == "config.json":
                if not _points_at(doc.get("source"), old):
                    continue
                doc["source"] = _github_url(new)
                out = json.dumps(doc, indent=2) + "\n"
            else:
                if not _same(doc.get("repo"), old):
                    continue
                doc["repo"] = new
                if name == ".wizard-source" and "git" in doc:
                    doc["git"] = git
                out = json.dumps(doc) + "\n"
            plan.append((rel, raw, out.encode()))
    done = []
    try:
        for rel, raw, data in plan:
            write(root, rel, data)
            done.append((rel, raw))
    except BaseException:
        for rel, raw in reversed(done):
            try:
                write(root, rel, raw)
            except Exception:  # noqa: BLE001 - best effort; the live record still names the old repo
                pass
        raise
    return [rel for rel, _ in done]


def _release_record(src, *also: str) -> bool:
    """True when the install record `src` can be a release default's own: no source recorded, or `standard` (or `also`).

    WizardOS releases before 25 Oct 2026 (#232) wrote every default they installed as `{"repo", "git", "private": true}`
    with no `source`. A default whose pin never moved since still has that record, so `private` alone says nothing here
    (wizard-os#1851: such a box could not follow Browser to its new repo). The owner's own installs name their source
    (`owner-private`, `link`, ...) or are `local`."""
    return isinstance(src, dict) and not src.get("local") and src.get("source") in (*FOLLOWED_SOURCES, *also)


def follow(c, app_id: str, *, want: str | None = None, read=_read, write=_write, unchecked: list | None = None,
           release_default: bool = False, **lookups) -> dict | None:
    """If `app_id`'s recorded repo moved on GitHub to a repo that publishes the same app, record the new name.
    `release_default`: the caller moves the app to the release's pin, see `_release_record`.
    Returns {"id", "from", "to", "changed"} when it moved, else None. Never raises."""
    from . import cli
    try:
        raw = read(c.runtipi_root, f"apps/{cli.STORE}/{app_id}/.wizard-source")
        src = json.loads(raw) if raw else None
        if not _release_record(src):
            return None
        if src.get("private") and src.get("source") != "standard" and not release_default:
            return None   # owner-private test builds keep their repo (they move via a Store release change)
        old = src.get("repo")
        if not isinstance(old, str):
            return None
        rec = target(c, app_id, old, want=want, unchecked=unchecked, **lookups)
        if not rec:
            return None
        changed = rewrite(c.runtipi_root, cli.STORE, app_id, old, rec, read=read, write=write)
        print(f"{app_id}: its repo moved from {old} to {rec['repo']}; updates now follow the new name",
              file=sys.stderr)
        return {"id": app_id, "from": old, "to": rec["repo"], "changed": changed}
    except Exception as e:  # noqa: BLE001 - a move check never stops an update
        print(f"WARNING: {app_id}: repo move not checked: {type(e).__name__}: {str(e)[:160]}", file=sys.stderr)
        return None


def pinned_old_name(src, pinned: str, *, github=None) -> bool:
    """True when a release pin `pinned` names an old name of the repo the box records in `src` (`.wizard-source`).

    The other order of `follow(want=)`: the box already followed a move (`wam app-updates`) while the release still
    pins the old name (#1047: files, transcriber, secret-drop and wizard-claude left oscarhenrycollins). It holds
    when the recorded repo is a public Standard source, GitHub serves `pinned` under the recorded name now, and both
    owners are first-party. The fetch of the pinned commit still refuses a recipe with another app id."""
    from . import index
    if not _release_record(src):
        return False
    recorded = src.get("repo")
    if not (isinstance(recorded, str) and REPO.fullmatch(recorded) and isinstance(pinned, str)
            and REPO.fullmatch(pinned)) or _same(recorded, pinned):
        return False
    if not index.allowed({"repo": recorded}) or not index.allowed({"repo": pinned}):
        return False
    return _same(current_name(pinned, github), recorded)


def replaced_by_release(src, row) -> bool:
    """True when a release default row says its repo takes over from the repo the box records in `src`.

    A fork that took over an app is not a GitHub move: the old repo still answers under its own name, so neither
    `follow(want=)` nor `pinned_old_name` applies (wizard-os#1819: Browser's sign-in handoff was built in the
    humanitylabs-org/browser fork while every box kept oscarhenrycollins/browser 155.0.8059.40). The release says so
    itself with `"replaces": ["<old owner/repo>", ...]`. It holds when the recorded repo is a public Standard source,
    is listed in `replaces`, and both owners are first-party. The fetch of the pinned commit still refuses a recipe
    with another app id."""
    from . import index
    # "stock-store": installed from the generated stock store; a box moved back to the App Manager keeps that record.
    if not _release_record(src, "stock-store"):
        return False
    recorded, pinned = src.get("repo"), (row or {}).get("repo")
    replaces = (row or {}).get("replaces")
    if not (isinstance(recorded, str) and REPO.fullmatch(recorded) and isinstance(pinned, str)
            and REPO.fullmatch(pinned)) or _same(recorded, pinned) or not isinstance(replaces, list):
        return False
    if not any(_same(r, recorded) for r in replaces):
        return False
    return index.allowed({"repo": recorded}) and index.allowed({"repo": pinned})


def follow_all(c, installed: list[dict], only=None, **kw) -> list[dict]:
    """`follow()` for every installed app of the Wizard store (or only those ids)."""
    from . import cli
    out = []
    for row in installed or []:
        app = (row or {}).get("app") or {}
        app_id = app.get("appName")
        if app.get("appStoreSlug") != cli.STORE or not isinstance(app_id, str) or (only and app_id not in only):
            continue
        res = follow(c, app_id, **kw)
        if res:
            out.append(res)
    return out
