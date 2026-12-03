"""wizard-app-manager#1278: a box with no Tailscale of its own, opened through another machine's Serve, opens only the
shell. `wam doctor` (and so the installer, which runs it) says so plainly; `wam links` says what opens until then."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_doctor_updates import box  # noqa: F401,E402  (shared doctor fixture)
from wam import cli, links, own_address as oa  # noqa: E402

REAL = oa.doctor_row

OTHER = "https://hostmachine.example.ts.net:8796"
UP = lambda: {"state": "Running", "host": "box.example.ts.net"}          # noqa: E731
DOWN = lambda: {"state": "NeedsLogin", "host": ""}                       # noqa: E731


def _settings(home, **net):
    home.mkdir(parents=True, exist_ok=True)
    (home / "settings.json").write_text(json.dumps({"network": net}))


def test_another_machines_address_without_box_tailscale_fails_plainly(tmp_path):
    _settings(tmp_path, base_url=OTHER)
    name, ok, detail = oa.doctor_row(tmp_path, tailnet=DOWN, gateway=False)
    assert name == oa.ROW and ok is False
    assert "no Tailscale of its own" in detail and OTHER in detail and "not supported" in detail and "shell only" in detail
    assert "sudo tailscale up" in detail and "wam store-data" in detail


def test_an_alias_on_another_machine_counts_too(tmp_path):
    _settings(tmp_path, base_url="http://127.0.0.1:8796", aliases=[OTHER])
    assert oa.doctor_row(tmp_path, tailnet=DOWN, gateway=False)[1] is False


def test_box_not_signed_in_yet_is_a_warning_not_a_failure(tmp_path):
    # A box-only install with a pending sign-in link is normal: warn, never mark the install degraded.
    name, ok, detail = oa.doctor_row(tmp_path, tailnet=DOWN, gateway=False)
    assert ok is None and "not on Tailscale yet" in detail and "wizard contact" in detail
    _settings(tmp_path, base_url="http://localhost:8796")
    assert oa.doctor_row(tmp_path, tailnet=lambda: {"state": "missing", "host": ""}, gateway=False)[1] is None


def test_a_paired_box_that_dropped_off_keeps_its_own_address(tmp_path):
    # Codex P2: logged out, Tailscale reports no name; the box's last published name (links.json) is still its own.
    _settings(tmp_path, base_url="https://box.example.ts.net:8796")
    (tmp_path / "links.json").write_text(json.dumps({"state": "Running", "host": "box.example.ts.net", "links": []}))
    assert oa.doctor_row(tmp_path, tailnet=DOWN, gateway=False)[1] is None
    _settings(tmp_path, base_url=OTHER)
    assert oa.doctor_row(tmp_path, tailnet=DOWN, gateway=False)[1] is False


def test_box_with_its_own_tailscale_sees_no_row(tmp_path):
    _settings(tmp_path, base_url=OTHER)
    assert oa.doctor_row(tmp_path, tailnet=UP, gateway=False) is None
    _settings(tmp_path, base_url="https://box.example.ts.net:8796")
    assert oa.doctor_row(tmp_path, tailnet=UP, gateway=False) is None


def test_unreadable_tailscale_or_gateway_box_says_nothing(tmp_path):
    _settings(tmp_path, base_url=OTHER)
    assert oa.doctor_row(tmp_path, tailnet=lambda: {"state": "unknown", "host": ""}, gateway=False) is None
    assert oa.doctor_row(tmp_path, tailnet=DOWN, gateway=True) is None


def test_doctor_prints_the_row_and_fails(box, monkeypatch, capsys):
    _settings(box.home, base_url=OTHER)
    monkeypatch.setattr(links, "tailnet", DOWN)
    monkeypatch.setattr(oa, "doctor_row", lambda home: REAL(home, gateway=False))
    row = next(r for r in cli.doctor(box) if r[0] == oa.ROW)
    assert row[1] is False and OTHER in row[2]
    monkeypatch.setattr(sys, "argv", ["wam", "doctor"])
    assert cli.main() == 1
    assert f"FAIL  {oa.ROW}" in capsys.readouterr().out
    monkeypatch.setattr(links, "tailnet", UP)            # the box's own Tailscale: no row, doctor as before
    assert not [r for r in cli.doctor(box) if r[0] == oa.ROW]


def test_links_note_says_what_opens_until_tailscale(tmp_path, monkeypatch):
    monkeypatch.setattr(links, "tailnet", DOWN)
    res = links.publish({"apps": []}, tmp_path, set(), apply=False)
    note = links.describe(res)
    assert "Tailscale isn't connected yet" in note and "App Store can't load" in note
    assert "another machine" in note and "sudo tailscale up" in note and "wam store-data" in note
