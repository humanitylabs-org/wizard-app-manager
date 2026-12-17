"""#1665: on a stock-Runtipi box the shell and Agent Service run the images the release pins, even when the generated
Wizard store still carries the previous release's (its generator lags a release by hours)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from wam import (
    alongside,
    browser_boundary,
    cli,
    hand_overrides,
    private_first,
    release_image,
    stock_runtipi,
)
from wam.network import load_yaml

OLD = "ghcr.io/humanitylabs-org/wizard-ux@sha256:" + "f" * 64
NEW_DIGEST = "sha256:" + "4" * 64
NEW = "ghcr.io/humanitylabs-org/wizard-ux@" + NEW_DIGEST
SVC_NEW = "ghcr.io/humanitylabs-org/wizard-agent-service@sha256:" + "8" * 64


def store_app(root: Path, app_id: str, image: str, commit="a" * 40, tipi=1):
    d = root / "repos" / "wizardapps" / "apps" / app_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "config.json").write_text(json.dumps({"id": app_id, "port": 8000, "tipi_version": tipi}))
    (d / "docker-compose.yml").write_text(f"services:\n  {app_id}:\n    image: {image}\n")
    (d / ".wizard-commit").write_text(commit + "\n")
    return d


def live_app(root: Path, app_id: str, commit="a" * 40, tipi=1):
    d = root / "apps" / "wizardapps" / app_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "config.json").write_text(json.dumps({"tipi_version": tipi}))
    (d / ".wizard-commit").write_text(commit)


@pytest.fixture
def box(tmp_path, monkeypatch):
    home, root = tmp_path / "home", tmp_path / "runtipi"
    home.mkdir()
    root.mkdir()
    for v in ("WIZARD_STOCK_RUNTIPI", "WIZARD_STOCK_STORE", "WIZARD_UX_IMAGE", "WIZARD_AGENT_SERVICE_IMAGE"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("WIZARD_OS_HOME", str(home))
    monkeypatch.setenv("RUNTIPI_ROOT", str(root))
    pins = tmp_path / "release-pins.json"
    pins.write_text(json.dumps({"version": "9.9.9", "default_apps": {}, "images": {
        "wizard-app-manager": {"ref": "ghcr.io/humanitylabs-org/wizard-app-manager:x", "digest": "sha256:" + "1" * 64},
        "wizard-ux": {"ref": "ghcr.io/humanitylabs-org/wizard-ux:sha-df6c2002", "digest": NEW_DIGEST},
        "wizard-agent-service": {"ref": "ghcr.io/humanitylabs-org/wizard-agent-service:sha-4d8d",
                                 "digest": "sha256:" + "8" * 64},
    }}))
    monkeypatch.setenv("WIZARD_RELEASE_PINS", str(pins))
    stock_runtipi.write_marker(home, store="https://github.com/humanitylabs-org/wizard-app-store/tree/stock")
    return home, root


def override(root, app_id="wizard-ux"):
    p = browser_boundary.override_path(root, "wizardapps", app_id)
    return load_yaml(p.read_text()) if p.is_file() else None


def test_a_lagging_store_gets_the_release_image_and_a_caught_up_store_none(box, monkeypatch):
    home, root = box
    store_app(root, "wizard-ux", OLD)
    assert release_image.sync_app(home, root, "wizardapps", "wizard-ux")
    doc = override(root)
    assert doc["services"]["wizard-ux"] == {"image": NEW}   # Runtipi merges it after the recipe: the release wins
    assert doc[release_image.MARK]["image"] == NEW
    assert not release_image.sync_app(home, root, "wizardapps", "wizard-ux")   # a rerun changes nothing
    # what wam writes itself is never reported as a hand override
    assert hand_overrides._strip_wam(load_yaml(browser_boundary.override_path(root, "wizardapps", "wizard-ux")
                                               .read_text())) == {}
    # the store caught up: the block goes, nothing else is left behind
    store_app(root, "wizard-ux", NEW)
    assert release_image.sync_app(home, root, "wizardapps", "wizard-ux")
    assert override(root) is None


def test_runs_without_release_pins_keep_the_block_and_other_boxes_get_none(box, monkeypatch):
    home, root = box
    store_app(root, "wizard-agent-service", "ghcr.io/humanitylabs-org/wizard-agent-service@sha256:" + "a" * 64)
    assert release_image.sync_app(home, root, "wizardapps", "wizard-agent-service")
    monkeypatch.delenv("WIZARD_RELEASE_PINS")   # e.g. an hourly `wam app update`: the box stays on its release
    assert not release_image.sync_app(home, root, "wizardapps", "wizard-agent-service")
    assert override(root, "wizard-agent-service")["services"]["wizard-agent-service"]["image"] == SVC_NEW
    assert not release_image.sync_app(home, root, "wizardapps", "files")   # only the shell and the Agent Service
    monkeypatch.setenv("WIZARD_STOCK_RUNTIPI", "0")   # a fork box pins through release_pins.resolve instead
    store_app(root, "wizard-ux", OLD)
    assert not release_image.sync_app(home, root, "wizardapps", "wizard-ux") and override(root) is None


def test_alongside_keeps_its_own_image_pin(box, monkeypatch):
    home, root = box
    store_app(root, "wizard-ux", OLD)
    monkeypatch.setattr(alongside, "load", lambda h: {"mode": "alongside"})
    assert not release_image.sync_app(home, root, "wizardapps", "wizard-ux") and override(root) is None


def test_the_block_sits_beside_other_wam_blocks(box):
    home, root = box
    store_app(root, "wizard-agent-service", "ghcr.io/humanitylabs-org/wizard-agent-service@sha256:" + "a" * 64)
    private_first.record(home, "1")
    private_first.sync_app(home, root, "wizardapps", "wizard-agent-service")
    release_image.sync_app(home, root, "wizardapps", "wizard-agent-service")
    svc = override(root, "wizard-agent-service")["services"]["wizard-agent-service"]
    assert svc == {"image": SVC_NEW, "environment": {"WIZARD_PRIVATE_FIRST": "1"}}
    private_first.record(home, None)
    private_first.sync_app(home, root, "wizardapps", "wizard-agent-service")
    assert override(root, "wizard-agent-service")["services"]["wizard-agent-service"] == {"image": SVC_NEW}


def test_a_hand_written_image_is_kept_and_never_stops_an_install_or_update(box, capsys):
    home, root = box
    store_app(root, "wizard-ux", OLD)
    p = browser_boundary.override_path(root, "wizardapps", "wizard-ux")
    p.parent.mkdir(parents=True)
    p.write_text("services:\n  wizard-ux:\n    image: my/own:build\n")
    assert not release_image.pending(home, root, "wizardapps", "wizard-ux")
    assert not release_image.sync_app(home, root, "wizardapps", "wizard-ux")
    assert p.read_text() == "services:\n  wizard-ux:\n    image: my/own:build\n"
    assert "keeps its own override" in capsys.readouterr().err


def test_installer_moves_an_installed_shell_to_the_release_image_when_the_store_has_nothing_newer(box, monkeypatch):
    home, root = box
    c = cli.Config()
    store_app(root, "wizard-ux", OLD)
    store_app(root, "files", "ghcr.io/humanitylabs-org/files@sha256:" + "c" * 64)
    for a in ("wizard-ux", "files"):
        live_app(root, a)

    class Rt:
        def pull(self):
            return {}

        def app(self, urn):
            return {"app": {"status": "running", "config": {}}}
    rt = Rt()
    monkeypatch.setattr(cli, "installed_ids", lambda rt_: ["wizard-ux", "files"])
    monkeypatch.setattr(cli.slots, "load_defaults", lambda: {"shell": {"app": "wizard-ux"}, "files": {"app": "files"}})
    monkeypatch.setattr(cli.Config, "runtipi", lambda self: rt)
    monkeypatch.setattr(cli, "stock_record", lambda c_, ref: {"id": ref, "uses": []})
    updated = []

    def fake_update(c_, app_id, **k):
        release_image.sync_app(home, root, "wizardapps", app_id)   # what _app_update does first
        updated.append(app_id)
        return {"status": "running"}
    monkeypatch.setattr(cli, "app_update", fake_update)
    failed = {}
    assert cli.release_updates(c, rt, failed) == ["wizard-ux"] and updated == ["wizard-ux"] and failed == {}
    assert override(root)["services"]["wizard-ux"]["image"] == NEW
    # rerun: already on the release image, nothing to do
    assert cli.release_updates(c, rt, {}) == [] and updated == ["wizard-ux"]
    # a broken override on one app never stops the installer's update of the others
    browser_boundary.override_path(root, "wizardapps", "wizard-ux").write_text("services: [oops\n")
    (root / "repos" / "wizardapps" / "apps" / "files" / "config.json").write_text(json.dumps({"tipi_version": 2}))
    assert cli.release_updates(c, rt, {}) == ["files"] and updated == ["wizard-ux", "files"]
