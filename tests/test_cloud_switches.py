"""Cloud switches (wizard-os DECISIONS #118, wizard-os#1617): the wizard.md checker copy fails a cloud switch that is
on by default or written on by code, and `wam doctor` / the nightly run switch off a cloud switch that is on with no
owner-flip record. No real box: a fake app on loopback checks the owner proof like a real app does."""
import json
import os
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

from wam import app_switches as aps, cloud_switches as cs, maintain, owner_proof, wizardmd

KEY = bytes(range(32))
GATE = "cloud switches are off until the owner turns them on (DECISIONS #118)"
SHAPE = "cloud switches declare sends and to"
MODELS = "model features are gated by a cloud switch or the owner's tap (DECISIONS #118)"
HOSTS = "calls to cloud AI hosts are declared and gated (DECISIONS #118)"
CLOUD = {"readable-inbox": {"sends": "the text of every notification", "to": "the AI provider the router picks"}}
OFF = '''READABLE_SWITCH = "readable-inbox"
SWITCHES = [
    {"id": READABLE_SWITCH, "name": "Readable inbox", "default": False, "issues": []},
    {"id": "compact", "name": "Compact", "default": True},
]
'''


def rules(files, cloud=CLOUD, models=None, cloud_hosts=None):
    with tempfile.TemporaryDirectory() as t:
        p = Path(t)
        sw = {"contract": "wizard.app-switches/1", "path": "/api/switches"}
        if cloud is not None:
            sw["cloud"] = cloud
        d = {"wizard": 0.2, "id": "cloud-test", "type": "service", "switches": sw}
        if models is not None:
            d["requires"] = {"models": models}
        if cloud_hosts is not None:
            d["cloud_hosts"] = cloud_hosts
        (p / "wizard.md").write_text("---\n" + yaml.safe_dump(d) + "---\n")
        for rel, text in files.items():
            (p / rel).parent.mkdir(parents=True, exist_ok=True)
            (p / rel).write_text(text)
        return {name: (ok, detail) for name, ok, detail in wizardmd.check(p)}


def test_checker_passes_off_by_default_and_fails_default_on():
    assert rules({"app/server.py": OFF})[GATE][0]
    r = rules({"app/server.py": OFF.replace('"default": False', '"default": True')})
    assert not r[GATE][0] and "readable-inbox defaults on" in r[GATE][1]


def test_checker_fails_adoption_code_writing_it_on_but_not_tests():
    adopt = OFF + 'json.dump({"readable-inbox": True}, f)\nsaved[READABLE_SWITCH] = True\n'
    r = rules({"mcp/tools.py": adopt})
    assert not r[GATE][0] and "mcp/tools.py:6 writes readable-inbox on" in r[GATE][1]
    assert rules({"app/server.py": OFF, "tests/test_x.py": 'set_switch("readable-inbox", on=True)\n'})[GATE][0]


def test_checker_shape_and_model_gate():
    assert not rules({}, cloud={"readable-inbox": {"sends": "x"}})[SHAPE][0]
    f = {"label": "Rewrite", "tested_on": "claude-sonnet-5"}
    assert not rules({}, models={"readable": f})[MODELS][0]
    assert not rules({}, cloud=None, models={"readable": dict(f, private_data=True)})[MODELS][0]
    assert rules({}, models={"readable": dict(f, switch="readable-inbox")})[MODELS][0]
    assert rules({}, cloud=None, models={"ask": dict(f, owner_asks=True)})[MODELS][0]


def test_checker_direct_cloud_host_calls_are_declared_and_gated():
    call = {"app/summary.py": 'import x\nURL = "https://inference.tinfoil.sh/v1/chat/completions"\n'}
    r = rules(call)
    assert not r[HOSTS][0] and "app/summary.py:2 calls inference.tinfoil.sh" in r[HOSTS][1]
    assert rules(call, cloud_hosts={"inference.tinfoil.sh": {"sends": "a chat", "owner_asks": True}})[HOSTS][0]
    assert rules(call, cloud_hosts={"inference.tinfoil.sh": {"sends": "a chat", "switch": "readable-inbox"}})[HOSTS][0]
    for bad in [{}, {"inference.tinfoil.sh": {"owner_asks": True}}, {"inference.tinfoil.sh": {"sends": "x"}},
                {"inference.tinfoil.sh": {"sends": "x", "switch": "nope"}},
                {"inference.tinfoil.sh": {"sends": "x", "owner_asks": True, "owner_route": True}}]:
        assert not rules(call, cloud_hosts=bad)[HOSTS][0], bad
    quiet = {"app/x.py": 'URL = "https://docs.tinfoil.sh/x"  # api.openai.com.evil.example\n',
             "tests/test_x.py": 'URL = "https://api.anthropic.com/v1/messages"\n'}
    assert HOSTS not in rules(quiet)


TINFOIL = "Tinfoil only through the Tinfoil app or another attesting client (wizard-os#1623)"


def test_checker_fails_a_direct_tinfoil_call_but_not_attesting_clients():
    # wizard-os#1623: plain HTTPS to a Tinfoil host checks no enclave; the Tinfoil app, its SDK or tinfoil-proxy do.
    r = rules({"app/translation.py": "import json\nURL = 'https://inference.tinfoil.sh/v1/chat/completions'\n"}, cloud=None)
    assert not r[TINFOIL][0] and "app/translation.py:2 names inference.tinfoil.sh" in r[TINFOIL][1]
    assert rules({"app/m.py": "from tinfoil import TinfoilAI\n", "app/h.py": "HELP = 'https://docs.tinfoil.sh/sdk'\n",
                  "tests/test_t.py": "U = 'https://inference.tinfoil.sh/v1'\n",
                  "ops/run.py": "cmd = ['tinfoil-proxy', '--host', 'websearch.tinfoil.sh']\n"}, cloud=None)[TINFOIL][0]
    bare = rules({"server/a.mjs": "const HOSTS = new Set(['inference.tinfoil.sh'])\n"}, cloud=None)
    assert not bare[TINFOIL][0] and "server/a.mjs:1 names inference.tinfoil.sh" in bare[TINFOIL][1]


def test_checker_copy_matches_wizard_os_rule_names():
    names = {n for n, _, _ in wizardmd.check(Path("/nonexistent"))}
    assert names == {"wizard.md present"}
    src = Path(wizardmd.__file__).read_text()
    for name in (GATE, SHAPE, MODELS, HOSTS, TINFOIL):
        assert name in src


class FakeApp(BaseHTTPRequestHandler):
    state = {}
    posts = []

    def log_message(self, *a):
        pass

    def _send(self, code, doc):
        b = json.dumps(doc).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _listing(self):
        out = []
        for sid, (on, flip) in sorted(self.state.items()):
            row = {"id": sid, "name": sid, "on": on, "default": False}
            if sid == "readable-inbox":
                row["cloud"] = {"sends": "notification text", "to": "Connection Router"}
            if flip:
                row["owner_flip"] = flip
            out.append(row)
        return {"contract": aps.CONTRACT, "switches": out}

    def _ok(self):
        try:
            owner_proof.verify(self.headers.get(owner_proof.HEADER, ""), KEY, "notifications", self.command, self.path)
        except ValueError:
            self._send(403, {"error": "not the owner"})
            return False
        return self.headers.get("X-Wizard-Switch") == "1"

    def do_GET(self):
        if self._ok():
            self._send(200, self._listing())

    def do_POST(self):
        if not self._ok():
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeApp.posts.append(body)
        self.state[body["id"]] = (body["on"], None)
        self._send(200, self._listing())


@pytest.fixture
def box(tmp_path, monkeypatch):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeApp)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    FakeApp.posts = []
    h, rt = tmp_path / "wos", tmp_path / "runtipi"
    h.mkdir()
    port = srv.server_address[1]
    (h / "apps.json").write_text(json.dumps({"apps": [
        {"id": "notifications", "name": "Notifications", "urn": "notifications:wizardapps",
         "view": {"url": "/notifications/", "local": f"http://127.0.0.1:{port}/"}}]}))
    (h / "app-manager.json").write_text(json.dumps({"runtipi_root": str(rt)}))
    (h / "settings.json").write_text(json.dumps({"network": {"base_url": "https://box.example:8444"}}))
    d = rt / "apps" / "wizardapps" / "notifications"
    d.mkdir(parents=True)
    (d / "wizard.md").write_text("---\nid: notifications\nswitches:\n  contract: wizard.app-switches/1\n"
                                 "  path: /api/switches\n  cloud:\n    readable-inbox:\n      sends: notification text\n"
                                 "      to: Connection Router\n---\n")
    kd = h / "notifications-owner"
    kd.mkdir(mode=0o700)
    (kd / "proof").write_bytes(KEY)
    os.chmod(kd / "proof", 0o600)
    monkeypatch.setenv("WIZARD_OS_HOME", str(h))
    monkeypatch.delenv("RUNTIPI_ROOT", raising=False)
    yield h
    srv.shutdown()


def test_declared_reads_the_cloud_ids_from_wizard_md(box):
    assert aps.declared(box)[0]["cloud"] == ["readable-inbox"]


def test_an_update_turned_it_on_so_doctor_switches_it_off(box):
    FakeApp.state = {"readable-inbox": (True, None), "compact": (True, None)}
    name, ok, detail = cs.doctor_row(box)
    assert ok is False and "notifications:readable-inbox was on without the owner's flip: switched off" in detail
    assert FakeApp.posts == [{"id": "readable-inbox", "on": False}]          # the non-cloud switch is left alone
    assert FakeApp.state["readable-inbox"][0] is False and FakeApp.state["compact"][0] is True
    assert cs.doctor_row(box)[1] is True                                     # second run: nothing left to report


def test_the_owners_own_flip_is_kept(box):
    FakeApp.state = {"readable-inbox": (True, {"by": "owner", "at": 1797000000})}
    name, ok, detail = cs.doctor_row(box)
    assert ok is True and detail == "1 cloud switch(es) checked" and FakeApp.posts == []
    for bad in ({"by": "", "at": 1}, {"by": "owner"}, {"by": "owner", "at": True}, "owner"):
        FakeApp.state = {"readable-inbox": (True, bad)}
        assert cs.audit(box)["unopted"], bad


def test_an_app_it_cannot_read_is_a_warning_not_a_pass(box):
    (box / "notifications-owner" / "proof").unlink()
    name, ok, detail = cs.doctor_row(box)
    assert ok is None and "can't read notifications's switches" in detail


def test_nightly_step_switches_it_off_too(box):
    FakeApp.state = {"readable-inbox": (True, None)}
    r = maintain.cloud_step(box)
    assert r["state"] == "ok" and r["unopted"] == [{"id": "notifications:readable-inbox", "off": True}]
