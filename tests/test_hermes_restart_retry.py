"""The deferred Hermes restart must outlast a live chat turn.

Hermes >= 0.22 refuses `gateway restart` (exit 1) while a chat turn is live. An agent-run install schedules the
restart while the installing agent's own turn is still live, so a single attempt left WizardOS linked but with the
Hermes API never started (demo box, 26 Oct 2026: shell showed "Your agent (Hermes) isn't responding").
"""
import json
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from wam import updates

ROOT = Path(__file__).resolve().parents[1]


def _job(script: str, hermes: Path, home: Path) -> str:
    src = (ROOT / script).read_text()
    m = re.search(r"^hermes_restart_job\(\) \{.*?^\}\n", src, re.S | re.M)
    assert m, f"{script} has no hermes_restart_job"
    out = subprocess.run(
        ["bash", "-c", m.group(0) + f'hermes_restart_job "{hermes}"'],
        env={"HOME": str(home), "PATH": "/usr/bin:/bin", "WIZARD_RESTART_RETRY_SECS": "0",
             "WIZARD_RESTART_TRIES": "5"},
        capture_output=True, text=True, check=True)
    return out.stdout


def _fake_hermes(tmp: Path, refusals: int) -> Path:
    log, count = tmp / "calls.log", tmp / "count"
    count.write_text("0")
    h = tmp / "hermes"
    h.write_text(f"""#!/bin/sh
echo "$*" >> '{log}'
n=$(cat '{count}'); echo $((n+1)) > '{count}'
[ "$3" = --yes ] && exit 0
[ "$n" -lt {refusals} ] && {{ echo "Refusing to restart the gateway: 1 live session(s) would be interrupted."; exit 1; }}
exit 0
""")
    h.chmod(0o755)
    return h


@pytest.mark.parametrize("script", ["install.sh", "get.sh"])
def test_restart_waits_for_the_live_turn_then_restarts(tmp_path, script):
    h = _fake_hermes(tmp_path, refusals=2)
    job = _job(script, h, tmp_path)
    subprocess.run(["bash", "-c", job], check=True, capture_output=True, text=True)
    assert (tmp_path / "calls.log").read_text().splitlines() == ["gateway restart"] * 3


@pytest.mark.parametrize("script", ["install.sh", "get.sh"])
def test_restart_interrupts_only_after_the_wait_runs_out(tmp_path, script):
    h = _fake_hermes(tmp_path, refusals=99)
    job = _job(script, h, tmp_path)
    subprocess.run(["bash", "-c", job], check=True, capture_output=True, text=True)
    calls = (tmp_path / "calls.log").read_text().splitlines()
    assert calls == ["gateway restart"] * 5 + ["gateway restart --yes"]


@pytest.mark.parametrize("script", ["install.sh", "get.sh"])
def test_old_hermes_restarts_once(tmp_path, script):
    h = _fake_hermes(tmp_path, refusals=0)
    subprocess.run(["bash", "-c", _job(script, h, tmp_path)], check=True, capture_output=True, text=True)
    assert (tmp_path / "calls.log").read_text().splitlines() == ["gateway restart"]


@pytest.mark.parametrize("script", ["install.sh", "get.sh"])
def test_scheduled_job_uses_the_retrying_restart(script):
    src = (ROOT / script).read_text()
    assert re.search(r'^\s*job="[^\n]*\$\(hermes_restart_job "\$(hermes|real)"\)', src, re.M), \
        "scheduled job bypasses the retry"
    assert "' gateway restart; sleep 20" not in src


def _watchdog(tmp: Path, hermes: Path, healthy_after: int) -> list[str]:
    """Run get.sh's watchdog job with a fake curl that answers after `healthy_after` health probes."""
    src = (ROOT / "get.sh").read_text()
    m = re.search(r"^hermes_api_watchdog_job\(\) \{.*?^\}\n", src, re.S | re.M)
    assert m, "get.sh has no hermes_api_watchdog_job"
    env = {"HOME": str(tmp), "PATH": f"{tmp}/bin:/usr/bin:/bin", "WIZARD_RESTART_RETRY_SECS": "0",
           "WIZARD_RESTART_TRIES": "5"}
    job = subprocess.run(["bash", "-c", m.group(0) + f'hermes_api_watchdog_job "{hermes}" http://127.0.0.1:8642'],
                         env=env, capture_output=True, text=True, check=True).stdout
    (tmp / "bin").mkdir()
    (tmp / "probes").write_text("0")
    curl = tmp / "bin/curl"
    curl.write_text(f"""#!/bin/sh
n=$(cat '{tmp}/probes'); echo $((n+1)) > '{tmp}/probes'
[ "$n" -ge {healthy_after} ]
""")
    curl.chmod(0o755)
    subprocess.run(["bash", "-c", job], env=env, check=True, capture_output=True, text=True)
    log = tmp / "calls.log"
    return log.read_text().splitlines() if log.exists() else []


def test_watchdog_leaves_an_answering_hermes_alone(tmp_path):
    assert _watchdog(tmp_path, _fake_hermes(tmp_path, refusals=0), healthy_after=0) == []


def test_watchdog_restarts_a_hermes_left_down_by_a_refused_restart(tmp_path):
    # API down; Hermes refuses twice (installing agent's turn still live), then restarts and the API answers.
    calls = _watchdog(tmp_path, _fake_hermes(tmp_path, refusals=2), healthy_after=4)
    assert calls == ["gateway restart"] * 3


def test_watchdog_interrupts_only_after_the_wait_runs_out(tmp_path):
    calls = _watchdog(tmp_path, _fake_hermes(tmp_path, refusals=99), healthy_after=999)
    assert calls == ["gateway restart"] * 5 + ["gateway restart --yes"]


def test_watchdog_is_scheduled_after_every_successful_agent_install():
    src = (ROOT / "get.sh").read_text()
    assert '[ "$rc" -ne 0 ] || api_watchdog' in src
    assert 'then deferred_restart; api_watchdog; fi' in src


# ux#2156: while the restart waits for the agent's running turns, `wam updates` says so and until when.
def _draining_hermes(tmp: Path, home: Path) -> Path:
    """A Hermes whose restart waits (prints its real line), and reads `updates.drain` while it is waiting."""
    h = tmp / "hermes"
    h.write_text(f"""#!/bin/sh
echo "⏳ User service restarting gracefully (PID 4242) — waiting up to 1885s for in-flight turns + drain..."
echo "  waiting on 1 active work unit(s): chat turn abc, running 2m03s"
PYTHONPATH='{ROOT}' '{sys.executable}' -c 'import json, sys; from pathlib import Path; from wam import updates
print(json.dumps(updates.drain(Path(sys.argv[1]), booted_at=0)))' '{home}' > '{tmp}/during.json'
exit 0
""")
    h.chmod(0o755)
    return h


@pytest.mark.parametrize("script", ["install.sh", "get.sh"])
def test_restart_wait_is_reported_while_it_lasts(tmp_path, script):
    home = tmp_path / ".wizard-os"
    home.mkdir()
    log = home / "hermes-restart.log"
    job = _job(script, _draining_hermes(tmp_path, home), tmp_path)
    t0 = int(time.time())
    subprocess.run(["bash", "-c", f"exec >>'{log}' 2>&1; {job}"], check=True)
    during = json.loads((tmp_path / "during.json").read_text())
    assert during["draining"] is True
    assert t0 - 2 <= during["drain_started_at"] <= int(time.time())
    assert during["drain_deadline_at"] == during["drain_started_at"] + 1885
    # The restart ended: the box no longer reports a wait.
    assert updates.drain(home, booted_at=0) == updates.NOT_DRAINING


def _log(home: Path, *lines: str) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "hermes-restart.log").write_text("".join(f"{x}\n" for x in lines))


BEGIN = "2026-11-30T14:00:00Z wizard-os: Hermes restart begins"
WAIT = "⏳ User service restarting gracefully (PID 7) — waiting up to 1885s for in-flight turns + drain..."
T = 1796047200   # 2026-11-30T14:00:00Z


def test_drain_reports_begin_and_deadline(tmp_path):
    _log(tmp_path, "2026-11-30T13:00:00Z wizard-os: Hermes restart begins",
         "2026-11-30T13:00:05Z wizard-os: Hermes restart ended (exit 0)", BEGIN, WAIT)
    assert updates.drain(tmp_path, now=T + 60, booted_at=T - 3600) == {
        "draining": True, "drain_started_at": T, "drain_deadline_at": T + 1885}


@pytest.mark.parametrize("lines,now,booted", [
    ([], T, 0),                                                      # no log
    ([WAIT], T, 0),                                                  # an older installer: no stamps, no guess
    ([BEGIN], T + 5, 0),                                             # restarting, not waiting for anything
    ([BEGIN, WAIT, "2026-11-30T14:10:00Z wizard-os: Hermes restart ended (exit 0)"], T + 700, 0),
    ([BEGIN, WAIT], T + 1885 + 121, 0),                              # job gone without its end stamp
    ([BEGIN, WAIT], T + 60, T + 30),                                 # the box restarted since
])
def test_drain_reports_nothing_without_an_open_wait(tmp_path, lines, now, booted):
    if lines:
        _log(tmp_path, *lines)
    assert updates.drain(tmp_path, now=now, booted_at=booted) == updates.NOT_DRAINING


def test_status_carries_the_drain_fields(tmp_path, monkeypatch):
    _log(tmp_path, BEGIN, WAIT)
    monkeypatch.setattr(updates, "_booted_at", lambda path=None: T - 3600)
    monkeypatch.setattr(updates.time, "time", lambda: T + 60)
    monkeypatch.setattr(updates, "latest", lambda *a, **k: None)
    st = updates.status(tmp_path)
    assert (st["draining"], st["drain_started_at"], st["drain_deadline_at"]) == (True, T, T + 1885)
