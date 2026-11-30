"""`wam updates` says when an update's Hermes restart is waiting for the agent to finish (draining), and until when.

Miguel, 30 Nov 2026: after Update the restart waited up to 1885 s for a running agent turn while About & updates only
said "Updating WizardOS… 10–20 minutes", so nothing seemed to happen. The status now carries draining,
drain_started_at and drain_deadline_at (epoch seconds), from Hermes' own draining state and the wait the restart
announced in the installer's restart log.
"""
import json
import time
from datetime import datetime, timezone

import pytest

from wam import updates

NOW = 1_796_000_000.0   # a fixed clock for every case


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def box(tmp_path, monkeypatch):
    h, hh = tmp_path / "wos", tmp_path / "hermes"
    h.mkdir(); hh.mkdir()
    (hh / "state.db").write_text("")                     # work.hermes_home() picks this Hermes
    monkeypatch.setenv("HERMES_HOME", str(hh))
    return h, hh


def _gateway(hh, state="draining", age=10, restart=True, now=NOW):
    (hh / "gateway_state.json").write_text(json.dumps({
        "gateway_state": state, "restart_requested": restart, "active_agents": 1,
        "updated_at": datetime.fromtimestamp(now - age, timezone.utc).isoformat()}))


def _log(h, *lines):
    (h / "hermes-restart.log").write_text("".join(line + "\n" for line in lines))


def _attempt(started, budget=1885):
    return [f"{_iso(started)} restarting the Hermes gateway for WizardOS",
            f"⏳ User service restarting gracefully (PID 4242) — waiting up to {budget}s for in-flight turns + drain...",
            "  ⏳ still draining — 1675s left before the forced restart",
            "     waiting on 1 active work unit(s):",
            "       • api run pid 4243"]


def test_waiting_restart_reports_when_it_started_and_its_latest_install_time(box):
    h, hh = box
    _gateway(hh)
    _log(h, "PASS  old doctor line", *_attempt(NOW - 300))
    assert updates.agent_drain(h, now=NOW) == {
        "draining": True, "drain_started_at": int(NOW - 300), "drain_deadline_at": int(NOW - 300 + 1885)}


def test_the_status_json_carries_the_drain(box, monkeypatch):
    """`wam updates --json` and the owner route (`_updates`) both answer updates.status()."""
    h, hh = box
    _gateway(hh, age=0, now=time.time())
    started = time.time() - 60
    _log(h, *_attempt(started))
    monkeypatch.setattr(updates, "latest", lambda *a, **k: None)
    st = updates.status(h)
    assert st["draining"] is True and st["waits_for_work"] is True
    assert st["drain_started_at"] == int(started) and st["drain_deadline_at"] == int(started + 1885)


def test_drain_ends_when_the_restart_goes_ahead(box):
    h, hh = box
    _gateway(hh)
    _log(h, *_attempt(NOW - 300), "⏳ User service process started (PID 4300); waiting for gateway runtime...")
    assert updates.agent_drain(h, now=NOW)["draining"] is False
    _log(h, *_attempt(NOW - 300), "✓ User service restarted (PID 4300)")
    assert updates.agent_drain(h, now=NOW)["draining"] is False


def test_no_drain_while_hermes_is_running_or_its_state_is_stale(box):
    h, hh = box
    _log(h, *_attempt(NOW - 300))
    _gateway(hh, state="running")
    assert updates.agent_drain(h, now=NOW)["draining"] is False
    _gateway(hh, age=updates.DRAIN_FRESH + 5)          # a gateway killed mid-drain left its last word behind
    assert updates.agent_drain(h, now=NOW)["draining"] is False
    _gateway(hh, restart=False)                        # scale-to-zero idling, not a restart
    assert updates.agent_drain(h, now=NOW)["draining"] is False


def test_a_drain_the_update_did_not_ask_for_is_not_reported(box):
    """The owner restarted Hermes by hand: no installer attempt in the log and no update running."""
    h, hh = box
    _gateway(hh)
    _log(h, "PASS  old doctor line")
    assert updates.agent_drain(h, now=NOW) == {"draining": False, "drain_started_at": None, "drain_deadline_at": None}


def test_a_running_update_without_the_restart_s_times_reports_draining_without_times(box, monkeypatch):
    """A restart started inside the installer (no restart log) or by an older job (no timestamp): no invented times."""
    h, hh = box
    _gateway(hh)
    _log(h, "⏳ User service restarting gracefully (PID 4242) — waiting up to 1885s for in-flight turns + drain...")
    monkeypatch.setattr(updates, "install_state", lambda *a, **k: "running")
    assert updates.agent_drain(h, now=NOW) == {"draining": True, "drain_started_at": None, "drain_deadline_at": None}


def test_a_restart_past_its_own_deadline_is_not_reported(box):
    h, hh = box
    _gateway(hh)
    _log(h, *_attempt(NOW - 1885 - updates.DRAIN_FRESH - 10))
    assert updates.agent_drain(h, now=NOW)["draining"] is False


def test_the_latest_attempt_counts(box):
    h, hh = box
    _gateway(hh)
    _log(h, *_attempt(NOW - 3000), "✓ User service restarted (PID 4300)", *_attempt(NOW - 100, budget=600))
    assert updates.agent_drain(h, now=NOW) == {
        "draining": True, "drain_started_at": int(NOW - 100), "drain_deadline_at": int(NOW + 500)}


def test_an_unreadable_hermes_state_never_breaks_the_status(box):
    h, hh = box
    (hh / "gateway_state.json").write_text("{not json")
    _log(h, *_attempt(NOW - 60))
    assert updates.agent_drain(h, now=NOW)["draining"] is False
