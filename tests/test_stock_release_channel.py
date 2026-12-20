"""A WizardOS release ships stock Runtipi to one channel (wizard-os#822 ask 4): `"stock_runtipi": {"channels":
["latest"]}` in releases/<v>.json moves For testers boxes on their next update, For everyone boxes stay on the App
Manager, and a later release without it moves the boxes it moved back. The owner's own choice always wins."""
import json
import subprocess
from pathlib import Path

import pytest

from wam import stock_runtipi as sr

ROOT = Path(__file__).resolve().parents[1]
FORK_OVR = "services:\n  runtipi:\n    image: ghcr.io/humanitylabs-org/wizard-app-manager@sha256:abc\n"
STOCK_OVR = "services: {}\n"


@pytest.fixture
def home(tmp_path, monkeypatch):
    for k in ("WIZARD_STOCK_RUNTIPI", "WIZARD_CHANNEL", "WIZARD_RELEASE_PINS"):
        monkeypatch.delenv(k, raising=False)
    h = tmp_path / ".wizard-os"
    h.mkdir()
    return h


def release(tmp_path, version="0.3.900", channels=None):
    doc = {"version": version}
    if channels is not None:
        doc["stock_runtipi"] = {"channels": channels}
    p = tmp_path / f"pins-{version}-{'-'.join(channels or ['none'])}.json"
    p.write_text(json.dumps(doc))
    return str(p)


def channel(home, ch):
    (home / "updates.json").write_text(json.dumps({"channel": ch}))


def test_a_for_testers_box_moves_and_a_for_everyone_box_stays(home, tmp_path):
    pins = release(tmp_path, channels=["latest"])
    channel(home, "latest")
    assert sr.installer_choice(home, pins) == ("1", "release")
    channel(home, "stable")
    assert sr.installer_choice(home, pins) == ("0", "")
    (home / "updates.json").unlink()                      # no saved channel = For testers (wizard-os#1672)
    assert sr.box_channel(home) == "latest"
    assert sr.installer_choice(home, pins) == ("1", "release")


def test_a_release_without_the_setting_changes_nothing(home, tmp_path):
    channel(home, "latest")
    assert sr.installer_choice(home, release(tmp_path)) == ("0", "")
    assert sr.installer_choice(home, "") == ("0", "")       # unpinned run (WAM_REF): the release has no say


def test_a_box_the_release_moved_goes_back_when_a_release_drops_it(home, tmp_path):
    channel(home, "latest")
    sr.write_marker(home, by=sr.marker_by("release", home))
    assert json.loads((home / "stock-runtipi.json").read_text())["by"] == "release"
    assert sr.installer_choice(home, release(tmp_path, channels=["latest"])) == ("1", "marker")
    assert sr.marker_by("marker", home) == "release"       # a rerun keeps it the release's move
    assert sr.installer_choice(home, release(tmp_path, "0.3.901")) == ("0", "release")
    assert sr.installer_choice(home, "") == ("1", "marker")  # an unpinned run never moves it back


def test_the_owners_choice_always_wins(home, tmp_path, monkeypatch):
    channel(home, "latest")
    sr.write_marker(home)                                  # the owner moved it (WIZARD_STOCK_RUNTIPI=1): no `by`
    assert sr.installer_choice(home, release(tmp_path)) == ("1", "marker")
    (home / "stock-runtipi.json").unlink()
    monkeypatch.setenv("WIZARD_STOCK_RUNTIPI", "0")
    assert sr.installer_choice(home, release(tmp_path, channels=["latest"])) == ("0", "env")
    monkeypatch.setenv("WIZARD_STOCK_RUNTIPI", "1")
    assert sr.installer_choice(home, release(tmp_path)) == ("1", "env")
    assert sr.marker_by("env", home) is None


def test_a_held_move_waits_for_the_next_release(home, tmp_path):
    channel(home, "latest")
    pins = release(tmp_path, "0.3.900", ["latest"])
    sr.hold(home, "an installed app is not in the stock store", pins)
    assert sr.installer_choice(home, pins) == ("0", "held")
    assert sr.installer_choice(home, release(tmp_path, "0.3.901", ["latest"])) == ("1", "release")


def installer_head(tmp_path, ovr, env):
    """Run install.sh's switch block (from the choice to the resume/undo case) against a scratch box."""
    src = (ROOT / "install.sh").read_text()
    start = src.index("read -r STOCK STOCK_BY")
    mark = src.index('if [ -z "$MOVE" ]; then', start)
    block = src[start:src.index("\nfi\n", mark) + 4]
    rt = tmp_path / "runtipi"
    (rt / "user-config").mkdir(parents=True, exist_ok=True)
    (rt / ".env").write_text("NGINX_PORT=80\n")
    (rt / "user-config" / "tipi-compose.yml").write_text(ovr)
    script = f'HERE={ROOT}; RUNTIPI_ROOT={rt}\n{block}\necho "[$STOCK:$STOCK_BY:$MOVE:${{WIZARD_STOCK_RUNTIPI:-}}]"'
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                         env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", **env})
    assert out.returncode == 0, out.stderr
    return out.stdout.strip().splitlines()[-1]


def test_the_installer_moves_a_for_testers_box_and_back(home, tmp_path):
    channel(home, "latest")
    want = release(tmp_path, channels=["latest"])
    assert installer_head(tmp_path, FORK_OVR, {"WIZARD_RELEASE_PINS": want}) == "[1:release:to-stock:1]"
    channel(home, "stable")
    assert installer_head(tmp_path, FORK_OVR, {"WIZARD_RELEASE_PINS": want}) == "[0:::]"
    channel(home, "latest")
    sr.write_marker(home, by="release")
    assert installer_head(tmp_path, STOCK_OVR, {"WIZARD_RELEASE_PINS": want}) == "[1:marker::]"
    drop = release(tmp_path, "0.3.901")
    assert installer_head(tmp_path, STOCK_OVR, {"WIZARD_RELEASE_PINS": drop}) == "[0:release:to-fork:0]"


def test_the_installer_leaves_an_owner_moved_box_alone(home, tmp_path):
    channel(home, "latest")
    sr.write_marker(home)
    drop = release(tmp_path, "0.3.901")
    assert installer_head(tmp_path, STOCK_OVR, {"WIZARD_RELEASE_PINS": drop}) == "[1:marker::]"
    # and the owner's explicit WIZARD_STOCK_RUNTIPI=1 on a fork box still moves it as before
    (home / "stock-runtipi.json").unlink()
    assert installer_head(tmp_path, FORK_OVR, {"WIZARD_STOCK_RUNTIPI": "1"}) == "[1:env:to-stock:1]"


def test_a_refused_release_move_keeps_the_update_going(tmp_path):
    """install.sh's release_move_held: the note, the hold record and STOCK/MOVE reset to the App Manager path."""
    src = (ROOT / "install.sh").read_text()
    start = src.index("release_move_held() {")
    fn = src[start:src.index("\n}\n", start) + 3]
    home = tmp_path / ".wizard-os"
    home.mkdir()
    pins = release(tmp_path, "0.3.902", ["latest"])
    script = f'HERE={ROOT}; PY=python3; STOCK=1; MOVE=to-stock\n{fn}\nrelease_move_held "no stock copy of x"\n' \
             'echo "[$STOCK:$MOVE:$WIZARD_STOCK_RUNTIPI]"'
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                         env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "WIZARD_RELEASE_PINS": pins})
    assert out.stdout.strip() == "[0::0]", out.stderr
    assert "stays on the App Manager: no stock copy of x" in out.stderr
    held = json.loads((home / "stock-move-held.json").read_text())
    assert held == {"release": "0.3.902", "reason": "no stock copy of x"}
