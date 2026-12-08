"""wam setup-page: the WizardOS first-run setup page (humanitylabs-org/wizard-setup), pinned by the release, installed
and updated by every install/update, swapped in with one atomic link change, never breaking the copy that runs.

A fake HOME and a local git fixture stand in for the box and the public repo; nothing on the machine is touched.
"""
import json
import subprocess
from pathlib import Path

import pytest

from wam import setup_page as S

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]


def _commit(src, msg):
    subprocess.run([*GIT, "-C", str(src), "add", "-A"], check=True)
    subprocess.run([*GIT, "-C", str(src), "commit", "-qm", msg], check=True)
    return subprocess.run(["git", "-C", str(src), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()


def fixture_repo(tmp_path):
    src = tmp_path / "setup-src"
    (src / "static").mkdir(parents=True)
    (src / "tests").mkdir()
    (src / "server.py").write_text("V = 1\n")
    (src / "hermes_brain.py").write_text("\n")
    (src / "backup_frontdoor.py").write_text("\n")
    (src / "static/index.html").write_text("<p>v1</p>\n")
    (src / "tests/test_x.py").write_text("\n")
    subprocess.run(["git", "init", "-q", "-b", "main", str(src)], check=True)
    v1 = _commit(src, "v1")
    (src / "static/index.html").write_text("<p>v2</p>\n")
    v2 = _commit(src, "v2")
    (src / "server.py").write_text("def broken(:\n")
    bad = _commit(src, "broken")
    subprocess.run(["git", "-C", str(src), "config", "uploadpack.allowAnySHA1InWant", "true"], check=True)
    return src, v1, v2, bad


@pytest.fixture
def env(tmp_path, monkeypatch):
    src, v1, v2, bad = fixture_repo(tmp_path)
    home = tmp_path / "home"
    wh = home / ".wizard-os"
    wh.mkdir(parents=True)
    monkeypatch.setenv("WAM_SETUP_PAGE_REPO_URL", str(src))
    monkeypatch.setattr(S, "serving", lambda timeout=2.0: None)
    pins = {}
    monkeypatch.setattr("wam.release_pins.load", lambda path=None: pins.get("doc"))

    def pin(commit, version="0.3.900"):
        pins["doc"] = {"version": version, "components": {} if commit is None else {
            "wizard-setup": {"repo": "humanitylabs-org/wizard-setup", "commit": commit, "branch": "main"}}}
    return {"home": home, "wh": wh, "v1": v1, "v2": v2, "bad": bad, "pin": pin}


def test_installs_the_pinned_commit(env):
    env["pin"](env["v1"])
    res = S.install(env["wh"], home=env["home"])
    assert res["state"] == "ready" and res["changed"] and res["commit"] == env["v1"] and res["pinned"]
    cur = env["home"] / ".local/share/wizard-setup/current"
    assert cur.is_symlink() and cur.resolve().name == env["v1"]
    assert (cur / "static/index.html").read_text() == "<p>v1</p>\n"
    assert not (cur / "tests").exists() and not (cur / ".git").exists()
    marker = json.loads((cur / "wizard-setup.json").read_text())
    assert marker["commit"] == env["v1"] and marker["release"] == "0.3.900" and marker["repo"] == "humanitylabs-org/wizard-setup"
    assert json.loads((env["wh"] / "setup-page.json").read_text())["state"] == "ready"


def test_rerun_same_pin_changes_nothing_but_the_release_word(env):
    env["pin"](env["v1"])
    S.install(env["wh"], home=env["home"])
    cur = env["home"] / ".local/share/wizard-setup/current"
    before = (cur / "server.py").stat().st_mtime_ns
    env["pin"](env["v1"], "0.3.901")
    res = S.install(env["wh"], home=env["home"])
    assert res["state"] == "ready" and res["changed"] is False
    assert (cur / "server.py").stat().st_mtime_ns == before
    assert json.loads((cur / "wizard-setup.json").read_text())["release"] == "0.3.901"


def test_update_swaps_link_and_keeps_previous_copy(env):
    env["pin"](env["v1"])
    S.install(env["wh"], home=env["home"])
    share = env["home"] / ".local/share/wizard-setup"
    env["pin"](env["v2"], "0.3.901")
    res = S.install(env["wh"], home=env["home"])
    assert res["changed"] and res["previous"] == env["v1"] and res["commit"] == env["v2"]
    assert (share / "current").resolve().name == env["v2"]
    assert (share / "current/static/index.html").read_text() == "<p>v2</p>\n"
    assert (share / env["v1"] / "server.py").is_file(), "the copy a running server may still use stays"


def test_older_copies_pruned_but_not_the_running_one(env, monkeypatch):
    share = env["home"] / ".local/share/wizard-setup"
    env["pin"](env["v1"]); S.install(env["wh"], home=env["home"])
    env["pin"](env["v2"]); S.install(env["wh"], home=env["home"])
    # Back to v1 while the server still runs v1: nothing it uses may go.
    monkeypatch.setattr(S, "serving", lambda timeout=2.0: {"commit": env["v1"], "from": "wizardos"})
    stale = share / ("f" * 40)
    stale.mkdir()
    env["pin"](env["v1"]); res = S.install(env["wh"], home=env["home"])
    assert res["changed"] and not stale.exists()
    assert (share / env["v1"]).is_dir() and (share / env["v2"]).is_dir()


def test_rollback_reuses_running_copy_and_a_failed_rename_keeps_its_files(env, monkeypatch):
    # #1446: A -> B while the setup server still runs A, then back to A with every rename failing.
    share = env["home"] / ".local/share/wizard-setup"
    env["pin"](env["v1"]); S.install(env["wh"], home=env["home"])
    env["pin"](env["v2"]); S.install(env["wh"], home=env["home"])
    monkeypatch.setattr(S, "serving", lambda timeout=2.0: {"commit": env["v1"], "from": "wizardos"})
    server_a = share / env["v1"] / "server.py"
    inode = server_a.stat().st_ino

    real_replace = S.os.replace

    def boom(*a, **k):
        raise OSError("injected rename failure")

    def replace(src, dst, **k):            # the link swap fails; the status file still gets written
        if Path(dst).name == "current":
            boom()
        return real_replace(src, dst, **k)
    with monkeypatch.context() as m:
        m.setattr(S.os, "rename", boom)
        m.setattr(S.os, "replace", replace)
        env["pin"](env["v1"], "0.3.902")
        res = S.install(env["wh"], home=env["home"])
    assert res["state"] == "failed" and "keeps running" in res["note"]
    assert server_a.is_file() and (share / env["v1"] / "static/index.html").read_text() == "<p>v1</p>\n"
    assert (share / "current").resolve().name == env["v2"], "the report is true: B still runs"
    # The same rollback without the failure reuses A's folder in place (same files, no copy, no delete).
    res = S.install(env["wh"], home=env["home"])
    assert res["state"] == "ready" and res["changed"] and res["commit"] == env["v1"]
    assert (share / "current").resolve().name == env["v1"] and server_a.stat().st_ino == inode
    assert json.loads((share / env["v1"] / "wizard-setup.json").read_text())["release"] == "0.3.902"
    assert (share / env["v2"]).is_dir() and not list(share.glob(".*.new")) and not list(share.glob(".*.old.*"))


def test_broken_folder_of_the_same_commit_is_replaced(env):
    share = env["home"] / ".local/share/wizard-setup"
    env["pin"](env["v1"]); S.install(env["wh"], home=env["home"])
    (share / env["v2"]).mkdir()
    (share / env["v2"] / "junk").write_text("half a copy\n")
    env["pin"](env["v2"]); res = S.install(env["wh"], home=env["home"])
    assert res["state"] == "ready" and (share / "current/static/index.html").read_text() == "<p>v2</p>\n"
    assert not (share / env["v2"] / "junk").exists() and not list(share.glob(".*.old.*"))


def test_broken_server_never_becomes_current(env):
    env["pin"](env["v1"])
    S.install(env["wh"], home=env["home"])
    env["pin"](env["bad"])
    res = S.install(env["wh"], home=env["home"])
    assert res["state"] == "failed" and "compile" in res["reason"]
    cur = env["home"] / ".local/share/wizard-setup/current"
    assert cur.resolve().name == env["v1"], "the working copy keeps running"
    assert not list((env["home"] / ".local/share/wizard-setup").glob(".*.new"))


def test_unreachable_repo_keeps_installed_copy(env, monkeypatch):
    env["pin"](env["v1"])
    S.install(env["wh"], home=env["home"])
    monkeypatch.setenv("WAM_SETUP_PAGE_REPO_URL", str(env["home"] / "nope"))
    monkeypatch.setattr(S.time, "sleep", lambda s: None)
    env["pin"](env["v2"])
    res = S.install(env["wh"], home=env["home"])
    assert res["state"] == "failed" and res["commit"] == env["v1"]
    assert (env["home"] / ".local/share/wizard-setup/current").resolve().name == env["v1"]


def test_unpinned_release_follows_main(env):
    env["pin"](None)
    res = S.install(env["wh"], home=env["home"])
    # main's head in the fixture is the broken commit: it was fetched (main followed) and refused.
    assert res["pinned"] is False and res["ref"] == "main"
    assert res["state"] == "failed" and "compile" in res["reason"]


def test_bad_pin_refused(env):
    env["pin"]("main")
    res = S.install(env["wh"], home=env["home"])
    assert res["state"] == "failed" and "full commit" in res["reason"]


def test_switch_off_and_dry_run(env, monkeypatch):
    env["pin"](env["v1"])
    res = S.install(env["wh"], home=env["home"], apply=False)
    assert res.get("dry_run") and not (env["home"] / ".local/share/wizard-setup/current").exists()
    monkeypatch.setenv("WIZARD_SETUP_PAGE", "0")
    assert S.install(env["wh"], home=env["home"])["state"] == "skipped"


def test_installer_runs_it_on_every_box():
    text = (Path(__file__).resolve().parents[1] / "install.sh").read_text()
    i = text.index('"$HOME/.local/bin/wam" setup-page')
    # Not inside the Tailscale-only block: the setup page is needed before Tailscale is signed in.
    block = text[text.index('if [ "$status" != failed ] && [ "${WIZARD_PRIVATE_ACCESS:-tailscale}" = "tailscale" ]'):]
    block = block[:block.index("\nfi\n")]
    assert '"$HOME/.local/bin/wam" setup-page' not in block
    assert i > 0
