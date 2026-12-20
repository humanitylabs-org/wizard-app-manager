"""Release channels (James, 21 Oct 2026): latest = every release as cut; stable = soaked 72h on latest and passed an
upgrade test, recorded in releases/promotions/<version>.json. Automatic installs the box's channel release: only
promoted stable releases on stable, each new Latest release on latest (#458)."""
import json
import subprocess
from pathlib import Path

import pytest

from wam import updates

ROOT = Path(__file__).resolve().parents[1]
REL = ROOT / "releases"
GOOD = {"version": "1.2.3", "latest_since": "2026-10-21T11:00:00Z", "promoted_at": "2026-10-24T11:00:00Z",
        "upgrade_test": {"from": "1.2.2", "to": "1.2.3", "passed": True, "evidence": "https://example.test/run/1"}}


@pytest.fixture(autouse=True)
def _no_cache():
    updates._latest.clear()
    yield
    updates._latest.clear()


def _v(path):
    return path.read_text().strip()


# The public mirror itself: what every box reads.

def test_mirror_stable_is_promoted_and_latest_never_trails_it():
    stable, latest = _v(REL / "stable"), _v(REL / "latest")
    assert (REL / f"{stable}.json").is_file() and (REL / f"{latest}.json").is_file()
    assert updates._key(latest) >= updates._key(stable)
    rec = json.loads((REL / "promotions" / f"{stable}.json").read_text())
    problems = updates.promotion_problems(rec, stable)
    assert problems == [], (f"releases/stable names {stable} without a valid promotion: {problems}. Cut releases onto "
                            "releases/latest; promote with wizard-os tools/promote_stable.py and mirror its record.")


def test_every_promotion_record_in_the_mirror_is_valid():
    for p in sorted((REL / "promotions").glob("*.json")):
        v = p.stem
        assert (REL / f"{v}.json").is_file(), f"promotion for {v} without its release file"
        assert updates.promotion_problems(json.loads(p.read_text()), v) == [], p.name


# The gate.

def test_a_full_promotion_passes():
    assert updates.promotion_problems(GOOD, "1.2.3") == []


@pytest.mark.parametrize("change, why", [
    ({"promoted_at": "2026-10-22T11:00:00Z"}, "soaked 24.0h"),
    ({"latest_since": "yesterday"}, "ISO"),
    ({"upgrade_test": {**GOOD["upgrade_test"], "passed": False}}, "no passed upgrade test"),
    ({"upgrade_test": {**GOOD["upgrade_test"], "from": "1.2.3"}}, "older release"),
    ({"upgrade_test": {**GOOD["upgrade_test"], "to": "1.2.4"}}, "older release"),
    ({"upgrade_test": {**GOOD["upgrade_test"], "evidence": " "}}, "evidence"),
    ({"version": "1.2.4"}, "not 1.2.3"),
])
def test_the_gate_names_what_is_missing(change, why):
    assert any(why in p for p in updates.promotion_problems({**GOOD, **change}, "1.2.3"))


QUICK = {**GOOD, "promoted_at": "2026-10-21T15:00:00Z"}
FIX = {"classification": "fix", "reason": "Store 404s on fresh boxes"}


def test_a_fast_tracked_feature_passes_without_the_soak():
    """wizard-os DECISIONS #93: during launch a tested feature release reaches stable the same day too."""
    assert updates.promotion_problems({**QUICK, "fast_track": {**FIX, "classification": "feature"}}, "1.2.3") == []


def test_a_fast_tracked_fix_passes_without_the_soak():
    """wizard-os DECISIONS #82: verified fixes reach stable the same day; the upgrade test is still required."""
    assert updates.promotion_problems({**QUICK, "fast_track": FIX}, "1.2.3") == []
    assert any("soaked 4.0h" in p for p in updates.promotion_problems(QUICK, "1.2.3"))


@pytest.mark.parametrize("change, why", [
    ({"fast_track": {**FIX, "classification": "other"}}, "fast_track is only for fix/feature releases"),
    ({"fast_track": {**FIX, "reason": ""}}, "needs a reason"),
    ({"fast_track": "fix"}, "must be an object"),
    ({"fast_track": FIX, "upgrade_test": None}, "no passed upgrade test"),
    ({"fast_track": FIX, "upgrade_test": {**GOOD["upgrade_test"], "evidence": ""}}, "evidence"),
    ({"fast_track": FIX, "promoted_at": "2026-10-20T00:00:00Z"}, "before latest_since"),
])
def test_fast_track_is_only_for_verified_fixes(change, why):
    assert any(why in p for p in updates.promotion_problems({**QUICK, **change}, "1.2.3"))


def test_automatic_installs_a_fast_tracked_stable_fix(tmp_path):
    h = tmp_path / "wos"
    _pin(h, "0.3.25")
    updates.set_mode("auto", h, tmp_path / "u", systemctl=False)
    d = tmp_path / "rel"
    (d / "promotions").mkdir(parents=True)
    (d / "stable").write_text("0.3.32\n")
    (d / "promotions" / "0.3.32.json").write_text(json.dumps({**QUICK, "version": "0.3.32", "fast_track": FIX,
        "upgrade_test": {**GOOD["upgrade_test"], "from": "0.3.25", "to": "0.3.32"}}))
    calls = []
    res = updates.apply_if_auto(h, d.as_uri(), _runner(calls), is_busy=lambda: False)
    assert res["started"] is True
    assert calls == [["bash", "-c", updates.installer_script("WIZARD_HERMES_PROMOTION= WIZARD_RELEASE=0.3.32 ")]]


def test_only_releases_before_the_split_can_be_grandfathered():
    assert updates.promotion_problems({"version": "0.3.25", "grandfathered": "split"}, "0.3.25") == []
    assert updates.promotion_problems({"version": "0.3.26", "grandfathered": "split"}, "0.3.26")
    assert updates.promotion_problems(None, "0.3.26") == ["no promotion record"]


# The box.

def _mirror(tmp_path, stable, latest=None, promote=True):
    d = tmp_path / "rel"
    (d / "promotions").mkdir(parents=True, exist_ok=True)
    (d / "stable").write_text(stable + "\n")
    if latest:
        (d / "latest").write_text(latest + "\n")
    if promote:
        (d / "promotions" / f"{stable}.json").write_text(json.dumps({**GOOD, "version": stable,
                                                                    "upgrade_test": {**GOOD["upgrade_test"],
                                                                                     "from": "0.0.1", "to": stable}}))
    return d.as_uri()


def _pin(h, rel):
    h.mkdir(exist_ok=True)
    (h / "release.json").write_text(json.dumps({"release": rel, "status": "pinned"}))


def _runner(calls):
    return lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", "")


def test_channel_defaults_to_latest_and_is_saved_beside_the_mode(tmp_path):
    """wizard-os#1672 (James, 20 Dec 2026): a box whose owner never chose a channel, new or existing, follows For
    testers (latest); an owner who chose For everyone (stable) keeps it."""
    h = tmp_path / "wos"
    assert updates.channel(h) == "latest"
    updates.set_mode("auto", h, tmp_path / "u", systemctl=False)     # an existing box with only a mode saved
    assert updates.channel(h) == "latest" and updates.mode(h) == "auto"
    updates.set_channel("stable", h)
    assert updates.channel(h) == "stable" and updates.mode(h) == "auto"
    updates.set_mode("ask", h, tmp_path / "u", systemctl=False)
    assert updates.channel(h) == "stable" and updates.mode(h) == "ask"
    updates.set_channel("latest", h)
    assert updates.channel(h) == "latest"
    with pytest.raises(SystemExit):
        updates.set_channel("nightly", h)


def test_stable_box_sees_stable_and_latest_box_sees_latest(tmp_path):
    h = tmp_path / "wos"
    _pin(h, "0.3.25")
    base = _mirror(tmp_path, "0.3.25", latest="0.3.27")
    st = updates.status(h, base)                                      # never chose: For testers (#1672)
    assert st["channel"] == "latest" and st["latest"] == "0.3.27" and st["update_available"] is True
    updates.set_channel("stable", h)
    updates._latest.clear()
    st = updates.status(h, base)
    assert st["channel"] == "stable" and st["latest"] == "0.3.25" and st["update_available"] is False
    updates.set_channel("latest", h)
    updates._latest.clear()
    st = updates.status(h, base)
    assert st["latest"] == "0.3.27" and st["stable"] == "0.3.25" and st["update_available"] is True


def test_latest_never_trails_stable_and_a_missing_pointer_falls_back(tmp_path):
    assert updates.latest(_mirror(tmp_path, "0.3.30", latest="0.3.27"), chan="latest") == "0.3.30"
    updates._latest.clear()
    assert updates.latest(_mirror(tmp_path / "b", "0.3.30"), chan="latest") == "0.3.30"


def test_update_button_installs_the_channel_release_it_checked(tmp_path):
    h = tmp_path / "wos"
    _pin(h, "0.3.25")
    updates.set_channel("latest", h)
    calls = []
    res = updates.apply(h, _mirror(tmp_path, "0.3.25", latest="0.3.27"), _runner(calls))
    assert res["started"] is True
    assert calls == [["bash", "-c", updates.installer_script("WIZARD_RELEASE=0.3.27 ")]]


def test_automatic_on_stable_installs_only_a_promoted_stable_release(tmp_path):
    h = tmp_path / "wos"
    _pin(h, "0.3.25")
    updates.set_mode("auto", h, tmp_path / "u", systemctl=False)
    updates.set_channel("stable", h)                               # the owner chose For everyone
    calls = []
    res = updates.apply_if_auto(h, _mirror(tmp_path, "0.3.26", latest="0.3.28"), _runner(calls), is_busy=lambda: False)
    assert res["started"] is True and res["latest"] == "0.3.26"
    assert calls == [["bash", "-c", updates.installer_script("WIZARD_HERMES_PROMOTION= WIZARD_RELEASE=0.3.26 ")]]


# #458: Automatic + Latest installs each new Latest release (it used to install Stable only).

def test_automatic_on_latest_installs_the_newest_latest_release(tmp_path):
    h = tmp_path / "wos"
    _pin(h, "0.3.26")
    updates.set_mode("auto", h, tmp_path / "u", systemctl=False)
    updates.set_channel("latest", h)
    calls = []
    res = updates.apply_if_auto(h, _mirror(tmp_path, "0.3.26", latest="0.3.28"), _runner(calls), is_busy=lambda: False)
    assert res["started"] is True and res["latest"] == "0.3.28" and res["channel"] == "latest"
    assert calls == [["bash", "-c", updates.installer_script("WIZARD_HERMES_PROMOTION= WIZARD_RELEASE=0.3.28 ")]]


def test_automatic_on_latest_needs_no_promotion_record_for_a_latest_only_release(tmp_path):
    h = tmp_path / "wos"
    _pin(h, "0.3.25")
    updates.set_mode("auto", h, tmp_path / "u", systemctl=False)
    updates.set_channel("latest", h)
    calls = []
    res = updates.apply_if_auto(h, _mirror(tmp_path, "0.3.26", latest="0.3.28", promote=False), _runner(calls),
                                is_busy=lambda: False)
    assert res["started"] is True and "WIZARD_RELEASE=0.3.28 bash -s start <" in calls[0][-1]


def test_automatic_on_latest_still_gates_the_stable_release_when_latest_names_it(tmp_path):
    h = tmp_path / "wos"
    _pin(h, "0.3.25")
    updates.set_mode("auto", h, tmp_path / "u", systemctl=False)
    updates.set_channel("latest", h)
    calls = []
    res = updates.apply_if_auto(h, _mirror(tmp_path, "0.3.26", latest="0.3.26", promote=False), _runner(calls),
                                is_busy=lambda: False)
    assert res["started"] is False and res["skipped"] == "unpromoted" and calls == []


def test_automatic_on_latest_falls_back_to_stable_without_a_latest_pointer(tmp_path):
    h = tmp_path / "wos"
    _pin(h, "0.3.25")
    updates.set_mode("auto", h, tmp_path / "u", systemctl=False)
    updates.set_channel("latest", h)
    calls = []
    res = updates.apply_if_auto(h, _mirror(tmp_path, "0.3.26"), _runner(calls), is_busy=lambda: False)
    assert res["started"] is True and res["latest"] == "0.3.26"


def test_automatic_on_latest_is_current_when_it_runs_the_newest_latest(tmp_path):
    h = tmp_path / "wos"
    _pin(h, "0.3.28")
    updates.set_mode("auto", h, tmp_path / "u", systemctl=False)
    updates.set_channel("latest", h)
    calls = []
    res = updates.apply_if_auto(h, _mirror(tmp_path, "0.3.26", latest="0.3.28"), _runner(calls), is_busy=lambda: False)
    assert res["started"] is False and "skipped" not in res and calls == []


def test_automatic_on_latest_waits_while_a_chat_runs_and_ask_me_never_installs(tmp_path):
    h = tmp_path / "wos"
    _pin(h, "0.3.26")
    updates.set_channel("latest", h)
    base = _mirror(tmp_path, "0.3.26", latest="0.3.28")
    calls = []
    assert updates.apply_if_auto(h, base, _runner(calls), is_busy=lambda: False)["started"] is False   # Ask me
    updates.set_mode("auto", h, tmp_path / "u", systemctl=False)
    res = updates.apply_if_auto(h, base, _runner(calls), is_busy=lambda: True)
    assert res["started"] is False and res["skipped"] == "busy" and calls == []


def test_automatic_on_latest_never_moves_an_unpinned_box(tmp_path):
    h = tmp_path / "wos"
    h.mkdir()
    updates.set_mode("auto", h, tmp_path / "u", systemctl=False)
    updates.set_channel("latest", h)
    calls = []
    res = updates.apply_if_auto(h, _mirror(tmp_path, "0.3.26", latest="0.3.28"), _runner(calls), is_busy=lambda: False)
    assert res["started"] is False and calls == []


def test_automatic_skips_a_stable_pointer_without_a_promotion(tmp_path):
    h = tmp_path / "wos"
    _pin(h, "0.3.25")
    updates.set_mode("auto", h, tmp_path / "u", systemctl=False)
    calls = []
    res = updates.apply_if_auto(h, _mirror(tmp_path, "0.3.26", promote=False), _runner(calls), is_busy=lambda: False)
    assert res["started"] is False and res["skipped"] == "unpromoted" and calls == []
    assert updates.apply(h, _mirror(tmp_path, "0.3.26", promote=False), _runner(calls))["started"] is True  # Update
