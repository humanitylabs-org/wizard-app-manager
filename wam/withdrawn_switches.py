"""Withdrawn feature switches leave Try new features at once (Miguel, 11 Dec 2026).

When a person withdraws an item (Tracker `board_withdraw`) or the team drops one (`board_drop`), its issue is closed
with the label `dropped`. The switch's code stays in the shell until the builder's cleanup ships, which takes hours;
until then the switch would still be listed. This module tells the shell and the Tracker which switches are withdrawn
so they hide them the moment the issue is closed.

A core switch is withdrawn when the first issue its manifest names (the item that introduced it) is closed with the
label `dropped`. A withdrawn switch that is on stays listed, so its owner can still turn it off.

GitHub's public issues API, no token (no credential leaves the box): one request per repository, at most once a
minute, sent with the last ETag so an unchanged answer is a bare 304. A failure keeps the last good answer and waits
ten minutes before asking again.

    dropped(repos) -> {"owner/repo#n", ...}          closed issues labelled dropped (newest 100 per repository)
    withdrawn(rows) -> ["<author>/<id>", ...]          rows = feature_switches.catalog() rows (each with `issues`)
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.request

REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}")
TTL, FAIL_TTL, MAX_BYTES, MAX_REPOS = 60.0, 600.0, 4 << 20, 8
API = "https://api.github.com/repos/{repo}/issues?state=closed&labels=dropped&sort=updated&direction=desc&per_page=100"
_lock = threading.Lock()
# repo -> (next ask at, etag, set of "repo#n")
_cache: dict[str, tuple[float, str, frozenset]] = {}


def _fetch(url: str, etag: str = "", timeout: float = 6):
    """(status, etag, body): 304 means unchanged (body None)."""
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "wizard-app-manager"}
    if etag:
        headers["If-None-Match"] = etag
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as r:  # noqa: S310
            return r.status, r.headers.get("ETag") or "", json.loads(r.read(MAX_BYTES))
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return 304, etag, None
        raise


def _one(repo: str, fetch, now) -> frozenset:
    with _lock:
        hit = _cache.get(repo)
    if hit and now() < hit[0]:
        return hit[2]
    etag, last = (hit[1], hit[2]) if hit else ("", frozenset())
    try:
        status, tag, body = fetch(API.format(repo=repo), etag)
        if status == 304:
            got, ttl = last, TTL
        else:
            if not isinstance(body, list):
                raise ValueError("unexpected issues answer")
            got = frozenset(f"{repo}#{i['number']}" for i in body
                            if isinstance(i, dict) and "pull_request" not in i and type(i.get("number")) is int)
            ttl, etag = TTL, tag
    except Exception:  # noqa: BLE001 - offline, rate limit, odd JSON: keep the last answer
        got, ttl = last, FAIL_TTL
    with _lock:
        _cache[repo] = (now() + ttl, etag, got)
    return got


def dropped(repos, fetch=None, now=time.monotonic) -> set[str]:
    out: set[str] = set()
    for repo in sorted({r for r in repos if isinstance(r, str) and REPO.fullmatch(r)})[:MAX_REPOS]:
        out |= _one(repo, fetch or _fetch, now)
    return out


def withdrawn(rows, fetch=None, now=time.monotonic) -> list[str]:
    """Ids of the core switches whose introducing issue is closed as dropped."""
    first = {}
    for t in rows or []:
        issues = t.get("issues") if isinstance(t, dict) else None
        if t.get("kind", "core") == "core" and issues and isinstance(issues[0], str) and "#" in issues[0]:
            first[t["id"]] = issues[0]
    if not first:
        return []
    gone = dropped({ref.split("#", 1)[0] for ref in first.values()}, fetch, now)
    return sorted(tid for tid, ref in first.items() if ref in gone)


def _reset() -> None:   # tests
    with _lock:
        _cache.clear()
