"""wizard-agent-service#1055: Settings > Devices lists the owner's phones when Tailscale runs on this host."""
import json
import subprocess
from types import SimpleNamespace

import pytest

from wam import app_rename, gateway_keys, links, tailnet_phones as tp
from wam.gateway_keys import RuntipiFiles

NOW = 1_800_000_000.0
SEEN = "2026-12-28T09:00:00.5Z"


def peer(dns, os, user=1, online=False, host="localhost", seen=SEEN):
    return {"DNSName": f"{dns}.example.ts.net." if dns else "", "HostName": host, "OS": os, "UserID": user,
            "Online": online, "LastSeen": seen}


def status(*peers, state="Running"):
    return {"BackendState": state, "Self": {"UserID": 1, "DNSName": "box.example.ts.net."},
            "Peer": {f"key{i}": p for i, p in enumerate(peers)}}


def test_only_the_owners_phones_named_as_tailscale_names_them():
    got = tp.owner_phones(status(
        peer("old-pixel", "android"), peer("my-iphone", "iOS", online=True, seen="0001-01-01T00:00:00Z"),
        peer("friends-iphone", "iOS", user=2, online=True), peer("laptop", "macOS", online=True),
        peer("", "android", host="Tablet", seen="0001-01-01T00:00:00Z"), peer("", "iOS")))
    assert got == [
        {"name": "my-iphone", "os": "iOS", "online": True, "last_seen": None},
        {"name": "Tablet", "os": "android", "online": False, "last_seen": None},
        {"name": "old-pixel", "os": "android", "online": False, "last_seen": SEEN},
        {"name": "phone", "os": "iOS", "online": False, "last_seen": SEEN}]


@pytest.mark.parametrize("doc", [status(peer("p", "iOS"), state="NeedsLogin"), {"BackendState": "Running"},
                                 {"BackendState": "Running", "Self": {"UserID": 1}, "Peer": None}])
def test_signed_out_or_alone_has_no_phones(doc):
    assert tp.owner_phones(doc) == []


@pytest.fixture
def box(tmp_path, monkeypatch):
    b = SimpleNamespace(home=tmp_path / "home", root=tmp_path / "runtipi", said=status(peer("my-iphone", "iOS")),
                        down=False)
    b.service = b.root / "app-data/wizardapps/wizard-agent-service/data/wizard-os"
    b.service.mkdir(parents=True)
    b.home.mkdir()
    b.c = SimpleNamespace(home=b.home, runtipi_root=b.root)

    def in_container(script, *args, stdin=None, timeout=0):
        if b.down:
            return subprocess.CompletedProcess([], 1, b"", b"no such container")
        there = [a.replace("/app-data", str(b.root / "app-data"), 1) if a.startswith("/app-data") else a for a in args]
        return subprocess.run(["sh", "-c", script, "_", *there], input=stdin, capture_output=True)

    monkeypatch.setattr(app_rename, "_sh", in_container)
    monkeypatch.setattr(gateway_keys, "RuntipiFiles", RuntipiFiles)

    def run(args, timeout=30):
        assert args == ["tailscale", "status", "--json"]
        if b.said is None:
            raise FileNotFoundError("tailscale")
        return subprocess.CompletedProcess(args, 0, json.dumps(b.said), "")

    monkeypatch.setattr(links, "_run", run)
    b.names = lambda folder: [p["name"] for p in json.loads((folder / tp.FILE).read_text())["phones"]]
    tp._given.clear()
    return b


def test_the_service_gets_the_list_and_a_removed_phone_leaves_it(box):
    assert tp.share(box.c, NOW)
    for folder in (box.home, box.service):
        assert box.names(folder) == ["my-iphone"]
        assert (folder / tp.FILE).stat().st_mode & 0o777 == 0o600
    assert json.loads((box.service / tp.FILE).read_text())["checked_at"] == "2027-01-15T08:00:00Z"
    assert not tp.share(box.c, NOW + 60)                 # nothing new: nothing written
    assert tp.share(box.c, NOW + tp.REWRITE_S)           # but kept fresh
    box.said = status()
    assert tp.share(box.c, NOW + tp.REWRITE_S + 60)
    assert box.names(box.service) == []


def test_tailscale_that_cannot_be_read_changes_nothing(box):
    tp.share(box.c, NOW)
    box.said = None
    assert not tp.share(box.c, NOW + 9999)
    assert box.names(box.service) == ["my-iphone"]


def test_a_failed_write_is_tried_again_at_the_next_look(box):
    box.down = True
    with pytest.raises(RuntimeError):
        tp.share(box.c, NOW)
    box.down = False
    assert tp.share(box.c, NOW + 60) and box.names(box.service) == ["my-iphone"]
