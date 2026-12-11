"""Withdrawn switches leave Try new features at once (Miguel, 11 Dec 2026): wam/withdrawn_switches.py."""
import urllib.error

from wam import withdrawn_switches as ws
from wam import feature_switches as fs

ROWS = [
    {"id": "wizard/tg-sizing", "kind": "core", "issues": ["humanitylabs-org/wizard-ux#2084"]},
    {"id": "wizard/smart-inbox", "kind": "core", "issues": ["humanitylabs-org/wizard-ux#1883", "humanitylabs-org/wizard-ux#2084"]},
    {"id": "wizard/offers-lapse", "kind": "core", "issues": ["humanitylabs-org/wizard-agent-service#898"]},
    {"id": "wizard/no-issue", "kind": "core", "issues": []},
]


class Clock:
    def __init__(self): self.t = 1000.0
    def __call__(self): return self.t


def gh(answers, calls):
    def f(url, etag=""):
        calls.append((url, etag))
        a = answers[url.split("/repos/")[1].split("/issues")[0]]
        if isinstance(a, Exception):
            raise a
        return a
    return f


def setup_function(_):
    ws._reset()


def test_first_issue_closed_as_dropped_is_withdrawn():
    calls = []
    f = gh({"humanitylabs-org/wizard-ux": (200, "e1", [{"number": 2084}, {"number": 5, "pull_request": {}}]),
            "humanitylabs-org/wizard-agent-service": (200, "e2", [])}, calls)
    assert ws.withdrawn(ROWS, f, Clock()) == ["wizard/tg-sizing"]   # only the introducing issue counts
    assert len(calls) == 2


def test_cached_a_minute_then_asks_with_etag_and_304_keeps_answer():
    calls, clock = [], Clock()
    answers = {"humanitylabs-org/wizard-ux": (200, "e1", [{"number": 2084}]),
               "humanitylabs-org/wizard-agent-service": (200, "e2", [{"number": 898}])}
    f = gh(answers, calls)
    assert ws.withdrawn(ROWS, f, clock) == ["wizard/offers-lapse", "wizard/tg-sizing"]
    assert ws.withdrawn(ROWS, f, clock) == ["wizard/offers-lapse", "wizard/tg-sizing"] and len(calls) == 2
    clock.t += 61
    answers["humanitylabs-org/wizard-ux"] = (304, "e1", None)
    answers["humanitylabs-org/wizard-agent-service"] = (304, "e2", None)
    assert ws.withdrawn(ROWS, f, clock) == ["wizard/offers-lapse", "wizard/tg-sizing"]
    assert sorted(e for _, e in calls[2:]) == ["e1", "e2"]


def test_failure_keeps_last_answer_and_backs_off():
    calls, clock = [], Clock()
    answers = {"humanitylabs-org/wizard-ux": (200, "e1", [{"number": 2084}]),
               "humanitylabs-org/wizard-agent-service": (200, "e2", [])}
    f = gh(answers, calls)
    ws.withdrawn(ROWS, f, clock)
    clock.t += 61
    answers["humanitylabs-org/wizard-ux"] = urllib.error.URLError("offline")
    assert ws.withdrawn(ROWS, f, clock) == ["wizard/tg-sizing"]
    ux = lambda: sum("wizard-ux/" in u for u, _ in calls)
    n = ux(); clock.t += 120
    ws.withdrawn(ROWS, f, clock)
    assert ux() == n                # wizard-ux waits ten minutes after a failure


def test_first_ever_failure_hides_nothing():
    f = gh({"humanitylabs-org/wizard-ux": urllib.error.URLError("x"),
            "humanitylabs-org/wizard-agent-service": urllib.error.URLError("x")}, [])
    assert ws.withdrawn(ROWS, f, Clock()) == []


def test_listing_hides_withdrawn_off_switch_but_keeps_one_that_is_on(monkeypatch):
    cat = [{"id": "wizard/tg-sizing", "name": "TG", "description": "", "author": "wizard", "filed_by": "", "kind": "core",
            "issues": ["humanitylabs-org/wizard-ux#2084"], "setting": ""},
           {"id": "wizard/matched-chats", "name": "Matched", "description": "", "author": "wizard", "filed_by": "",
            "kind": "core", "issues": ["humanitylabs-org/wizard-ux#2088"], "setting": ""},
           {"id": "wizard/keep", "name": "Keep", "description": "", "author": "wizard", "filed_by": "", "kind": "core",
            "issues": ["humanitylabs-org/wizard-ux#1"], "setting": ""}]
    monkeypatch.setattr(fs, "catalog", lambda home=None, fetch=None: cat)
    monkeypatch.setattr(fs, "_channel", lambda home: "latest")
    monkeypatch.setattr(fs, "_app_rows", lambda home, rows: ([], []))

    class P:
        def get(self):
            return {"version": 1, "tweaks": {"wizard/matched-chats": {"on": True, "at": 3}}}, 1
    monkeypatch.setattr(fs, "_readable", lambda doc: True)
    f = gh({"humanitylabs-org/wizard-ux": (200, "e", [{"number": 2084}, {"number": 2088}])}, [])
    out = fs.listing(pages=P(), gh=f)
    assert [r["id"] for r in out["switches"]] == ["wizard/matched-chats", "wizard/keep"]
    assert out["withdrawn"] == ["wizard/matched-chats", "wizard/tg-sizing"]


def test_listing_with_a_fake_shell_never_asks_github(monkeypatch):
    monkeypatch.setattr(ws, "_fetch", lambda *a, **k: (_ for _ in ()).throw(AssertionError("asked GitHub")))
    monkeypatch.setattr(fs, "catalog", lambda home=None, fetch=None: [])
    monkeypatch.setattr(fs, "_channel", lambda home: "latest")
    monkeypatch.setattr(fs, "_app_rows", lambda home, rows: ([], []))

    class P:
        def get(self): return {"version": 1, "tweaks": {}}, 1
    assert fs.listing(fetch=lambda u: {}, pages=P())["withdrawn"] == []


def test_gateway_admits_the_route():
    from wam import store_install as si
    assert si.gateway_path_ok("/_withdrawn-switches")
