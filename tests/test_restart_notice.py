"""Restart notice (humanitylabs-org/wizard-os#1650): the App Manager tells open apps a restart is coming."""
import json
import subprocess
from pathlib import Path

from wam import maintain as m, quiet_restart as qr, restart_notice as rn


def box(tmp_path, port=8787):
    (tmp_path / "alongside.json").write_text(json.dumps({"service": {"port": port}}))
    return tmp_path


class Req:
    def __init__(self, code=200):
        self.code, self.calls = code, []

    def __call__(self, method, url, body=None, timeout=4):
        self.calls.append((method, url, body))
        return self.code, ({"notice": body} if self.code == 200 and body else {})


def test_announce_posts_to_the_agent_service_on_loopback(tmp_path):
    req = Req()
    out = rn.announce("system", "  System   update ", 120, home=box(tmp_path), req=req)
    assert out["state"] == "sent"
    assert req.calls == [("POST", "http://127.0.0.1:8787/wizard/v1/restart-notice",
                          {"what": "system", "expect_s": 120, "reason": "System update"})]
    assert rn.clear(home=tmp_path, req=req) == {"state": "cleared"}
    assert req.calls[-1][:2] == ("DELETE", "http://127.0.0.1:8787/wizard/v1/restart-notice")


def test_announce_never_raises_and_says_why(tmp_path):
    assert rn.announce("system", home=tmp_path, req=Req())["state"] == "unreachable"   # no Agent Service here
    assert rn.announce("system", home=box(tmp_path), req=Req(404))["state"] == "unsupported"
    assert rn.announce("system", home=tmp_path, req=Req(0))["state"] == "unreachable"
    assert rn.announce("kernel", home=tmp_path, req=Req())["state"] == "refused"
    assert rn.announce("system", home=tmp_path, req=Req(403))["state"] == "refused"


def run_state(state):
    return lambda *a, **kw: subprocess.CompletedProcess(a, 0, stdout=state + "\n", stderr="")


def test_shutdown_says_system_update_when_the_os_asked_for_a_reboot(tmp_path):
    flag = tmp_path / "reboot-required"
    flag.write_text("")
    req, slept = Req(), []
    out = rn.shutdown(home=box(tmp_path), run=run_state("stopping"), sleep=slept.append, req=req, reboot_flag=flag)
    assert out["state"] == "sent" and req.calls[0][2]["reason"] == "System update"
    assert slept == [rn.SHUTDOWN_GRACE_S], "waits so open apps read it before the box is gone"
    flag.unlink()
    req.calls.clear()
    rn.shutdown(home=tmp_path, run=run_state("stopping"), sleep=slept.append, req=req, reboot_flag=flag)
    assert req.calls[0][2]["reason"] == "System restart"


def test_shutdown_unit_stopped_by_hand_says_nothing(tmp_path):
    req = Req()
    out = rn.shutdown(home=box(tmp_path), run=run_state("running"), sleep=lambda s: None, req=req,
                      reboot_flag=tmp_path / "none")
    assert out["state"] == "skipped" and req.calls == []


def test_hook_unit_is_written_once_and_only_on_a_box_with_an_agent_service(tmp_path):
    units = tmp_path / "units"
    assert rn.ensure_hook(tmp_path, units, systemctl=False)["state"] == "skipped"
    assert not units.exists()
    out = rn.ensure_hook(box(tmp_path), units, systemctl=False, wam="/opt/wam")
    assert out == {"state": "ready", "unit": str(units / rn.UNIT), "changed": True}
    text = (units / rn.UNIT).read_text()
    assert "ExecStop=/opt/wam restart-notice shutdown" in text and "RemainAfterExit=yes" in text
    assert "WantedBy=default.target" in text and "TimeoutStopSec=15" in text
    assert rn.ensure_hook(tmp_path, units, systemctl=False, wam="/opt/wam")["changed"] is False


def test_planned_reboot_announces_before_the_helper_reboots(tmp_path, monkeypatch):
    order = []
    snapshot = {"state": "current", "services": [], "reboot_required": True, "boot_id": "before"}

    def helper(action, *a, **kw):
        order.append(action[0])
        if action == ["restart-check"]:
            return dict(snapshot)
        return {"state": "scheduled" if action == ["reboot"] else "applied"}
    monkeypatch.setattr(m, "call_helper", helper)
    monkeypatch.setattr(m, "os_step", lambda *a, **kw: {"state": "current"})
    monkeypatch.setattr(m, "backup_step", lambda *a: {"state": "not_set_up"})
    monkeypatch.setattr(m, "updates_step", lambda *a: {"state": "ask"})
    monkeypatch.setattr("wam.updates.installing", lambda *a: False)
    monkeypatch.setattr("wam.updates.boot_id", lambda: "before")
    monkeypatch.setattr(rn, "ensure_hook", lambda *a, **kw: {"state": "skipped"})
    monkeypatch.setattr(qr, "_announce_reboot", lambda home: order.append("notice") or {"state": "sent"})
    m._save(tmp_path / "maintenance.json", {"quiet_reboot": "auto"})
    res = m.run(tmp_path, wait=0, is_busy=lambda: [], sleep=lambda s: None)
    assert res["restarts"]["reboot"]["state"] == "scheduled"
    assert order.index("notice") < order.index("reboot")


def test_nightly_run_puts_the_shutdown_hook_back(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(rn, "ensure_hook", lambda home=None, *a, **kw: seen.append(Path(home)) or {"state": "ready"})
    monkeypatch.setattr(m, "_lease", lambda h: (_ for _ in ()).throw(RuntimeError("stop here")))
    try:
        m.run(tmp_path, wait=0, is_busy=lambda: [], sleep=lambda s: None)
    except RuntimeError:
        pass
    assert seen == [tmp_path]


def test_hermes_restart_announces_and_clears(tmp_path, monkeypatch):
    from wam import hermes_update as hu
    calls = []
    monkeypatch.setattr(rn, "announce", lambda *a, **kw: calls.append(("announce", a, kw.get("home"))))
    monkeypatch.setattr(rn, "clear", lambda **kw: calls.append(("clear", kw.get("home"))))
    monkeypatch.setattr(hu, "_run", lambda *a, **kw: "")
    hu.restart({"scope": "user", "unit": "hermes-gateway.service", "usr1": False}, tmp_path)
    assert calls == [("announce", ("hermes", "Hermes update", 60), tmp_path)]
    hu._notice_over(tmp_path)
    assert calls[-1] == ("clear", tmp_path)


def test_cli_dispatches(tmp_path, monkeypatch, capsys):
    from wam import cli
    monkeypatch.setattr(rn, "clear", lambda **kw: {"state": "cleared"})
    assert cli.main(["restart-notice", "clear"]) == 0
    assert json.loads(capsys.readouterr().out) == {"state": "cleared"}


def test_agent_service_restart_and_update_announce_once_the_gate_lets_go(tmp_path, monkeypatch):
    from wam import graceful_restart as gr
    sent = []
    monkeypatch.setattr(rn, "announce", lambda what, reason="", expect_s=120, **kw: sent.append((what, reason, kw.get("origin"))))
    monkeypatch.setattr(gr, "gate", lambda *a, **kw: {"state": "ready", "origin": "http://127.0.0.1:1"})
    monkeypatch.setattr(gr, "healthy", lambda *a, **kw: True)
    order = []
    gr.restart(None, "wizard-agent-service:wizardapps", lambda: order.append(list(sent)) or {}, home=tmp_path)
    assert sent == [("agent-service", "", "http://127.0.0.1:1")] and order == [sent[:1]], "announced before the restart"

    class Rt:
        def app(self, urn):
            return {"app": {"status": "running"}}
    sent.clear()
    gr.update(None, "wizard-agent-service:wizardapps", lambda: {"status": "running"}, home=tmp_path, rt=Rt(), backup=False)
    assert sent[0] == ("agent-service", "Update", "http://127.0.0.1:1")
