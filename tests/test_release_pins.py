"""get.sh follows one WizardOS release file (wizard-os#27): pinned App Manager commit + image digests, then a
read-back of what actually runs. Runs get.sh as this user against a local App Manager repo, a file:// release base
and a stand-in `docker`; nothing on the box is installed or contacted."""
import json
import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
WAM_DIGEST = "sha256:" + "a" * 64
SHELL_DIGEST = "sha256:" + "b" * 64
OTHER = "sha256:" + "c" * 64

STUB_INSTALL = """#!/usr/bin/env bash
set -eu
mkdir -p "$HOME/.wizard-os"
printf 'WAM_IMAGE=%s\\nWIZARD_SHELL_IMAGE=%s\\nWIZARD_MODE=%s\\n' "${WAM_IMAGE:-}" "${WIZARD_SHELL_IMAGE:-}" \
  "${WIZARD_MODE:-}" > "$HOME/install-env"
printf '%s\\n' "$APPS_JSON" > "$HOME/.wizard-os/apps.json"
exit "${INSTALL_RC:-0}"
"""

FAKE_DOCKER = """#!/usr/bin/env bash
case "$1 ${2:-}" in
  "info "*) exit 0 ;;
  "ps "*) echo "runtipi"; echo "wizard-shell_wizardapps-1" ;;
  "inspect "*) case "${@: -1}" in runtipi) echo img-runtipi ;; wizard-shell*) echo img-shell ;; *) exit 1 ;; esac ;;
  "image inspect") case "${@: -1}" in
      img-runtipi) echo "[\\"ghcr.io/humanitylabs-org/wizard-app-manager@$RUNTIPI_DIGEST\\"]" ;;
      img-shell) echo "[\\"ghcr.io/humanitylabs-org/wizard-shell@$SHELL_DIGEST\\"]" ;;
    esac ;;
esac
"""


def git(*a, cwd):
    return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture()
def box(tmp_path):
    src = tmp_path / "wam-src"
    src.mkdir()
    git("init", "-q", "-b", "main", cwd=src)
    (src / "install.sh").write_text(STUB_INSTALL)
    git("add", ".", cwd=src)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "pinned", cwd=src)
    pinned = git("rev-parse", "HEAD", cwd=src)
    (src / "install.sh").write_text(STUB_INSTALL.replace("exit", "echo moved-on; exit"))
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "later", cwd=src)
    rel = tmp_path / "releases"
    rel.mkdir()
    lock = json.loads((REPO / 'wam/hermes-lock.json').read_text())
    (rel / 'hermes-lock.json').write_text(json.dumps(lock))
    release = {
        "version": "9.9.9",
        "components": {"wizard-app-manager": {"repo": "humanitylabs-org/wizard-app-manager", "commit": pinned}},
        "images": {
            "wizard-app-manager": {"ref": "ghcr.io/humanitylabs-org/wizard-app-manager:latest", "digest": WAM_DIGEST},
            "wizard-shell": {"ref": "ghcr.io/humanitylabs-org/wizard-shell:0.2.0", "digest": SHELL_DIGEST},
        },
        "default_apps": {
            "shell": {"app": "wizard-shell", "index_version": "0.2.0"},
            "agent": {**lock['agent_recipe'], "index_version": "1", "alongside": "external: host Hermes"},
            "files": {"app": "files", "index_version": "2.63.23"},
            "notifications": None,
        },
    }
    (rel / "9.9.9.json").write_text(json.dumps(release))
    (rel / "stable").write_text("9.9.9\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text(FAKE_DOCKER)
    (bin_dir / "docker").chmod(0o755)
    (bin_dir / "sudo").write_text("#!/bin/sh\n# Authentication is out of scope for this release-only sandbox.\nexit 0\n")
    (bin_dir / "sudo").chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    # Alongside preflight needs an actual sandbox Hermes, not the developer's host install.
    hh = home / ".hermes"; hh.mkdir()
    (hh / "config.yaml").write_text("model: fixture\n")
    hermes = bin_dir / "hermes"
    hermes.write_text("#!/bin/sh\nexit 0\n"); hermes.chmod(0o755)
    apps = {"apps": [{"id": "wizard-shell", "version": "0.2.0"}, {"id": "files", "version": "2.63.23"},
                     {"id": "hermes-agent", "version": "1", "commit": lock['agent_recipe']['commit']}]}
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": str(home), "WIZARD_MODE": "fresh",
           "WAM_REPO": str(src), "WIZARD_RELEASE_BASE": f"file://{rel}", "WAM_DIR": str(home / "wam"),
           "RUNTIPI_DIGEST": WAM_DIGEST, "SHELL_DIGEST": SHELL_DIGEST, "APPS_JSON": json.dumps(apps),
           "GIT_CONFIG_NOSYSTEM": "1", "HERMES_HOME": str(hh), "WIZARD_HERMES_BIN": str(hermes)}

    def run(**extra):
        e = {**env, **{k: v for k, v in extra.items() if v is not None}}
        for k, v in extra.items():
            if v is None:
                e.pop(k, None)
        p = subprocess.run(["bash", str(REPO / "get.sh")], env=e, capture_output=True, text=True, timeout=60)
        out = home / ".wizard-os" / "release.json"
        return p, (json.loads(out.read_text()) if out.is_file() else None)

    return {"run": run, "pinned": pinned, "home": home, "rel": rel, "apps": apps, "src": src}


def test_stable_release_pins_commit_and_images_and_reads_back(box):
    p, rec = box["run"]()
    assert p.returncode == 0, p.stdout + p.stderr
    assert git("rev-parse", "HEAD", cwd=box["home"] / "wam") == box["pinned"]
    seen = (box["home"] / "install-env").read_text()
    assert f"WAM_IMAGE=ghcr.io/humanitylabs-org/wizard-app-manager@{WAM_DIGEST}" in seen
    assert f"WIZARD_SHELL_IMAGE=ghcr.io/humanitylabs-org/wizard-shell@{SHELL_DIGEST}" in seen
    assert rec["release"] == "9.9.9" and rec["status"] == "pinned", rec
    assert all(c["ok"] for c in rec["checks"])
    assert {c["name"] for c in rec["checks"]} >= {"wizard-app-manager commit", "image wizard-app-manager",
                                                  "image wizard-shell", "default app shell", "default app files"}


def test_rerun_resolves_the_same_bits(box):
    first, rec1 = box["run"]()
    second, rec2 = box["run"]()
    assert first.returncode == second.returncode == 0, second.stdout + second.stderr
    assert [c["observed"] for c in rec1["checks"]] == [c["observed"] for c in rec2["checks"]]
    assert git("rev-parse", "HEAD", cwd=box["home"] / "wam") == box["pinned"]


def test_rerun_follows_current_stable_but_explicit_release_stays_pinned(box):
    first, rec1 = box["run"]()
    assert first.returncode == 0, first.stdout + first.stderr
    assert rec1["release"] == "9.9.9"
    newer = json.loads((box["rel"] / "9.9.9.json").read_text())
    newer["version"] = "9.9.10"
    next_commit = git("rev-parse", "main", cwd=box["src"])
    newer["components"]["wizard-app-manager"]["commit"] = next_commit
    (box["rel"] / "9.9.10.json").write_text(json.dumps(newer))
    (box["rel"] / "stable").write_text("9.9.10\n")
    second, rec2 = box["run"]()
    assert second.returncode == 0, second.stdout + second.stderr
    assert rec2["release"] == "9.9.10" and rec2["status"] == "pinned"
    assert git("rev-parse", "HEAD", cwd=box["home"] / "wam") == next_commit
    assert "moved-on" in second.stdout
    explicit, rec3 = box["run"](WIZARD_RELEASE="9.9.9")
    assert explicit.returncode == 0, explicit.stdout + explicit.stderr
    assert rec3["release"] == "9.9.9" and rec3["status"] == "pinned"
    assert git("rev-parse", "HEAD", cwd=box["home"] / "wam") == box["pinned"]


def test_default_app_drift_is_reported_and_strict_fails(box):
    apps = json.loads(json.dumps(box["apps"]))
    apps["apps"][1]["version"] = "2.70.0"
    p, rec = box["run"](APPS_JSON=json.dumps(apps))
    assert p.returncode == 0, p.stdout + p.stderr
    assert rec["status"] == "drift" and "DRIFT  default app files: files 2.70.0" in p.stdout
    p, rec = box["run"](APPS_JSON=json.dumps(apps), WIZARD_STRICT="1")
    assert p.returncode == 3


def test_app_manager_image_mismatch_fails(box):
    p, rec = box["run"](RUNTIPI_DIGEST=OTHER)
    assert p.returncode == 1
    assert rec["status"] == "mismatch"
    assert "FAIL  image wizard-app-manager" in p.stdout


def test_failed_install_keeps_its_exit_code_and_records_it_as_failed(box):
    p, rec = box["run"](INSTALL_RC="5")
    assert p.returncode == 5
    assert rec["release"] == "9.9.9" and rec["status"] == "install-failed" and rec["install_rc"] == 5


def test_explicit_release_and_alongside_skip_the_external_agent(box):
    p, rec = box["run"](WIZARD_RELEASE="9.9.9", WIZARD_MODE="alongside")
    assert p.returncode == 0, p.stdout + p.stderr
    assert "default app agent" not in {c["name"] for c in rec["checks"]}


def test_no_stable_pointer_installs_main_unpinned_and_says_so(box):
    (box["rel"] / "stable").unlink()
    p, rec = box["run"]()
    assert p.returncode == 0, p.stdout + p.stderr
    assert "no WizardOS stable release is published" in p.stdout and rec["status"] == "unpinned"
    assert "moved-on" in p.stdout   # main's install.sh ran, not the pinned one


def test_strict_refuses_an_unpinned_install(box):
    (box["rel"] / "stable").unlink()
    p, rec = box["run"](WIZARD_STRICT="1")
    assert p.returncode == 3 and rec is None
    assert not (box["home"] / "install-env").exists()


def test_an_unreachable_release_base_fails_instead_of_going_unpinned(box):
    p, rec = box["run"](WIZARD_RELEASE_BASE="http://127.0.0.1:9/releases")
    assert p.returncode == 1, p.stdout + p.stderr
    assert not (box["home"] / "install-env").exists() and rec is None


def test_an_old_pinned_record_never_survives_a_later_unpinned_run(box):
    p, rec = box["run"]()
    assert rec["status"] == "pinned"
    p, rec = box["run"](WAM_REF="main")
    assert p.returncode == 0 and rec["status"] == "unpinned"


def test_wam_ref_is_the_unpinned_developer_override(box):
    p, rec = box["run"](WAM_REF="main")
    assert p.returncode == 0, p.stdout + p.stderr
    assert rec["status"] == "unpinned" and "WAM_REF" in rec["reason"] and "moved-on" in p.stdout


def test_fresh_box_reports_a_different_shell_as_drift(box):
    p, rec = box["run"](SHELL_DIGEST=OTHER)
    assert p.returncode == 0 and rec["status"] == "drift" and "DRIFT  image wizard-shell" in p.stdout


def test_alongside_updates_a_shell_left_on_an_old_digest_and_fails_if_it_stays(box):
    # stand-in wam records the update; the stand-in docker keeps reporting the old digest, so it must FAIL
    wam = Path(box["home"]) / ".local" / "bin" / "wam"
    wam.parent.mkdir(parents=True, exist_ok=True)
    wam.write_text('#!/usr/bin/env bash\necho "$@" >> "$HOME/wam-calls"; exit 1\n')   # real wam exits 1 too
    wam.chmod(0o755)
    p, rec = box["run"](SHELL_DIGEST=OTHER, WIZARD_MODE="alongside", WIZARD_SHELL_WAIT="1")
    assert (box["home"] / "wam-calls").read_text().strip() == "app update wizard-shell"
    assert p.returncode == 1 and rec["status"] == "mismatch" and "FAIL  image wizard-shell" in p.stdout
    assert "fix: ~/.local/bin/wam app update wizard-shell" in p.stdout


def test_alongside_shell_update_that_lands_is_a_pass(box, tmp_path):
    # the stand-in wam "updates" the shell: from then on the stand-in docker reports the pinned digest
    wam = Path(box["home"]) / ".local" / "bin" / "wam"
    wam.parent.mkdir(parents=True, exist_ok=True)
    wam.write_text(f'#!/usr/bin/env bash\necho "$@" >> "$HOME/wam-calls"; echo {SHELL_DIGEST} > "$HOME/shell-now"\n')
    wam.chmod(0o755)
    docker = Path(box["home"]).parent / "bin" / "docker"
    docker.write_text(docker.read_text().replace('$SHELL_DIGEST', '$(cat "$HOME/shell-now" 2>/dev/null || echo $SHELL_DIGEST)'))
    p, rec = box["run"](SHELL_DIGEST=OTHER, WIZARD_MODE="alongside")
    assert (box["home"] / "wam-calls").read_text().strip() == "app update wizard-shell"
    assert p.returncode == 0 and rec["status"] == "pinned", p.stdout


def test_strict_failure_leaves_the_previous_record_alone(box):
    p, rec = box["run"]()
    assert rec["status"] == "pinned"
    p, rec = box["run"](WAM_REF="main", WIZARD_STRICT="1")
    assert p.returncode == 3 and rec["status"] == "pinned"


def test_alongside_source_readback_uses_registry_after_image_update(box):
    """A landed update changes both the running digest and the registry source commit."""
    new_commit, old_commit = "d" * 40, "e" * 40
    release_path = box["rel"] / "9.9.9.json"
    release = json.loads(release_path.read_text())
    release["default_apps"]["shell"].update(repo="humanitylabs-org/wizard-shell", commit=new_commit)
    release_path.write_text(json.dumps(release))
    before = json.loads(json.dumps(box["apps"]))
    before["apps"][0]["commit"] = old_commit
    after = json.loads(json.dumps(before))
    after["apps"][0]["commit"] = new_commit
    wam = box["home"] / ".local" / "bin" / "wam"
    wam.parent.mkdir(parents=True, exist_ok=True)
    wam.write_text('#!/usr/bin/env bash\n' +
                   f'printf "%s\\n" "{SHELL_DIGEST}" > "$HOME/shell-now"\n' +
                   "printf '%s\\n' '" + json.dumps(after) + "' > \"$HOME/.wizard-os/apps.json\"\n")
    wam.chmod(0o755)
    docker = box["home"].parent / "bin" / "docker"
    docker.write_text(docker.read_text().replace('$SHELL_DIGEST', '$(cat "$HOME/shell-now" 2>/dev/null || echo $SHELL_DIGEST)'))
    p, rec = box["run"](APPS_JSON=json.dumps(before), SHELL_DIGEST=OTHER, WIZARD_MODE="alongside")
    assert p.returncode == 0 and rec["status"] == "pinned", p.stdout + p.stderr
    source = next(c for c in rec["checks"] if c["name"] == "default app source shell")
    assert source["ok"] and source["observed"] == new_commit


def test_a_failed_release_fetch_leaves_the_previous_record_alone(box):
    p, rec = box["run"]()
    p, rec = box["run"](WIZARD_RELEASE_BASE="http://127.0.0.1:9/releases")
    assert p.returncode == 1 and rec["status"] == "pinned"


def test_an_odd_wam_ref_still_writes_valid_json(box):
    git("branch", 'dev"x', cwd=box["src"])
    p, rec = box["run"](WAM_REF='dev"x')
    assert p.returncode == 0, p.stdout + p.stderr
    assert rec["status"] == "unpinned" and 'dev"x' in rec["reason"]


def test_a_modified_app_manager_checkout_is_refused(box):
    p, _ = box["run"]()
    assert p.returncode == 0
    (box["home"] / "wam" / "install.sh").write_text("#!/usr/bin/env bash\necho tampered\n")
    p, rec = box["run"]()
    assert p.returncode == 1 and "local changes" in p.stderr
    assert rec["release"] == "9.9.9" and rec["status"] == "pinned"  # failed preflight keeps the prior receipt


def test_a_broken_default_app_entry_still_writes_a_record(box):
    f = box["rel"] / "9.9.9.json"
    rel = json.loads(f.read_text())
    rel["default_apps"]["files"] = {"index_version": "1"}
    f.write_text(json.dumps(rel))
    p, rec = box["run"]()
    assert rec is not None and rec["status"] in ("drift", "pinned", "mismatch")


@pytest.mark.parametrize("bad", [
    {"drop_image": "wizard-app-manager"},
    {"commit": "main"},
    {"digest": "sha256:short"},
    {"ref": "ghcr.io/x/y; rm -rf ~"},
    {"version": "1.0.0"},
])
def test_a_malformed_release_is_refused_before_anything_runs(box, bad):
    f = box["rel"] / "9.9.9.json"
    rel = json.loads(f.read_text())
    if "commit" in bad:
        rel["components"]["wizard-app-manager"]["commit"] = bad["commit"]
    if "digest" in bad:
        rel["images"]["wizard-shell"]["digest"] = bad["digest"]
    if "ref" in bad:
        rel["images"]["wizard-shell"]["ref"] = bad["ref"]
    if "version" in bad:
        rel["version"] = bad["version"]
    if "drop_image" in bad:
        del rel["images"][bad["drop_image"]]
    f.write_text(json.dumps(rel))
    p, rec = box["run"]()
    assert p.returncode == 2, p.stdout + p.stderr
    assert not (box["home"] / "install-env").exists() and rec is None


def test_a_version_with_shell_characters_is_refused(box):
    p, _ = box["run"](WIZARD_RELEASE="1.0;id")
    assert p.returncode == 2


def test_unpinned_record_is_only_written_once_the_checkout_worked(box):
    p, rec = box["run"]()
    assert rec["status"] == "pinned"
    p, rec = box["run"](WAM_REF="no-such-branch")
    assert p.returncode != 0 and rec["status"] == "pinned"


def test_latest_channel_is_the_default_and_a_saved_stable_is_kept(box):
    """Channels (James, 21 Oct 2026); wizard-os#1672 (James, 20 Dec 2026): a box follows latest (For testers) unless
    its owner chose stable (saved by wam updates)."""
    newer = json.loads((box["rel"] / "9.9.9.json").read_text())
    newer["version"] = "9.9.10"
    newer["components"]["wizard-app-manager"]["commit"] = git("rev-parse", "main", cwd=box["src"])
    (box["rel"] / "9.9.10.json").write_text(json.dumps(newer))
    (box["rel"] / "latest").write_text("9.9.10\n")
    p, rec = box["run"]()
    assert p.returncode == 0, p.stdout + p.stderr
    assert rec["release"] == "9.9.10"                                  # latest is the default channel (#1672)
    (box["home"] / ".wizard-os" / "updates.json").write_text(json.dumps({"mode": "ask", "channel": "stable"}))
    p, rec = box["run"]()
    assert p.returncode == 0, p.stdout + p.stderr
    assert rec["release"] == "9.9.9"                                   # the owner's saved channel
    (box["home"] / ".wizard-os" / "updates.json").write_text(json.dumps({"mode": "ask", "channel": "latest"}))
    p, rec = box["run"]()
    assert p.returncode == 0 and rec["release"] == "9.9.10"
    p, rec = box["run"](WIZARD_CHANNEL="stable", WIZARD_RELEASE="9.9.9")
    assert p.returncode == 0 and rec["release"] == "9.9.9"             # an explicit release still wins
    (box["rel"] / "latest").unlink()
    p, rec = box["run"](WIZARD_CHANNEL="latest")
    assert p.returncode == 0 and rec["release"] == "9.9.9" and "using stable" in p.stdout
    p, _ = box["run"](WIZARD_CHANNEL="nightly")
    assert p.returncode == 2 and "stable or latest" in p.stderr


def _agent_on(box, commit, version="2026.9.24-wizard2"):
    apps = json.loads(json.dumps(box["apps"]))
    apps["apps"][2] = {"id": "hermes-agent", "version": version, "commit": commit}
    return json.dumps(apps)


def test_a_hermes_kept_on_a_previous_lock_pin_is_drift_not_a_failed_update(box):
    """#1180: an update leaves the installed Hermes alone on purpose, so a box on one of the lock's `previous`
    agent recipes reads back as drift (exit 0), never as a mismatch that fails the update."""
    lock = json.loads((box["rel"] / "hermes-lock.json").read_text())
    for prev in lock["previous"]:
        p, rec = box["run"](APPS_JSON=_agent_on(box, prev["agent_recipe"]["commit"]))
        assert p.returncode == 0, p.stdout + p.stderr
        assert rec["status"] == "drift", rec
        src = next(c for c in rec["checks"] if c["name"] == "default app source agent")
        assert not src["ok"] and not src["core"] and "kept on purpose" in src["remedy"]
        assert f"DRIFT  default app source agent: {prev['agent_recipe']['commit']}" in p.stdout
        assert f"WIZARD_HERMES_PROMOTION={lock['promotion']['id']}" in p.stdout
    p, rec = box["run"](APPS_JSON=_agent_on(box, lock["previous"][0]["agent_recipe"]["commit"]), WIZARD_STRICT="1")
    assert p.returncode == 3 and rec["status"] == "drift"


def test_a_hermes_older_than_the_locks_history_is_still_kept_on_purpose(box):
    """A later lock move drops old pins from `previous`; boxes still on them never moved either (Codex P1)."""
    p, rec = box["run"](APPS_JSON=_agent_on(box, "d" * 40, version="0.9.0-wizard1"))
    assert p.returncode == 0 and rec["status"] == "drift", p.stdout + p.stderr
    assert "DRIFT  default app source agent: " + "d" * 40 in p.stdout


def test_an_asked_for_hermes_move_that_did_not_happen_still_fails(box):
    lock = json.loads((box["rel"] / "hermes-lock.json").read_text())
    old = lock["previous"][1]["agent_recipe"]["commit"]
    p, rec = box["run"](APPS_JSON=_agent_on(box, old), WIZARD_HERMES_PROMOTION=lock["promotion"]["id"])
    assert p.returncode == 1 and rec["status"] == "mismatch", p.stdout + p.stderr
    assert f"FAIL  default app source agent: {old}" in p.stdout


def _pin_the_lock(box, state=None):
    """The fixture release pins exactly the lock's Hermes and agent recipe, like every real release does."""
    lock = json.loads((box["rel"] / "hermes-lock.json").read_text())
    if state:
        lock["state"] = state
        (box["rel"] / "hermes-lock.json").write_text(json.dumps(lock))
    release = json.loads((box["rel"] / "9.9.9.json").read_text())
    release["hermes"] = lock["hermes"]
    (box["rel"] / "9.9.9.json").write_text(json.dumps(release))
    return lock


def test_an_approved_promotion_the_update_should_have_moved_still_fails(box):
    """#1224: an ordinary update moves Hermes to the lock's approved promotion the release pins, so a box still on
    an older recipe after it is a failed move, not a Hermes kept on purpose."""
    lock = _pin_the_lock(box)
    old = lock["previous"][0]["agent_recipe"]["commit"]
    p, rec = box["run"](APPS_JSON=_agent_on(box, old))
    assert p.returncode == 1 and rec["status"] == "mismatch", p.stdout + p.stderr
    assert f"FAIL  default app source agent: {old}" in p.stdout


def test_a_frozen_lock_keeps_hermes_and_the_update_reads_back_as_drift(box):
    """#1180: with the lock frozen an update leaves Hermes alone even though the release pins the newer recipe."""
    lock = _pin_the_lock(box, state="frozen")
    old = lock["previous"][0]["agent_recipe"]["commit"]
    p, rec = box["run"](APPS_JSON=_agent_on(box, old))
    assert p.returncode == 0 and rec["status"] == "drift", p.stdout + p.stderr
    assert f"DRIFT  default app source agent: {old}" in p.stdout


def _files_pinned(box, repo, commit, slot="files"):
    release = json.loads((box["rel"] / "9.9.9.json").read_text())
    release["default_apps"][slot].update(repo="humanitylabs-org/" + release["default_apps"][slot]["app"], commit="b" * 40)
    (box["rel"] / "9.9.9.json").write_text(json.dumps(release))
    apps = json.loads(json.dumps(box["apps"]))
    row = next(a for a in apps["apps"] if a["id"] == release["default_apps"][slot]["app"])
    row.update(repo=repo, commit=commit)
    return json.dumps(apps)


def test_a_default_installed_from_another_repo_is_drift_not_a_failed_update(box):
    """wizard-os#1851: the update leaves such an app alone on purpose, so failing on it stopped every later update."""
    p, rec = box["run"](APPS_JSON=_files_pinned(box, "someone/files", "a" * 40))
    assert p.returncode == 0 and rec["status"] == "drift", p.stdout + p.stderr
    src = next(c for c in rec["checks"] if c["name"] == "default app source files")
    assert not src["ok"] and not src["core"] and "someone/files" in src["remedy"]


@pytest.mark.parametrize("source, status", [("standard", "mismatch"), ("owner-private", "drift")])
def test_a_replaced_repo_the_update_did_not_move_fails_unless_the_owner_installed_it(box, source, status):
    """The release `replaces` that repo: a WizardOS install still on it is a failed move, the owner's own copy is not."""
    apps = json.loads(_files_pinned(box, "someone/files", "a" * 40))
    release = json.loads((box["rel"] / "9.9.9.json").read_text())
    release["default_apps"]["files"]["replaces"] = ["Someone/files"]
    (box["rel"] / "9.9.9.json").write_text(json.dumps(release))
    next(a for a in apps["apps"] if a["id"] == "files")["source"] = source
    p, rec = box["run"](APPS_JSON=json.dumps(apps))
    assert rec["status"] == status and p.returncode == (status == "mismatch"), p.stdout + p.stderr


@pytest.mark.parametrize("slot, repo", [("files", "HumanityLabs-org/files"), ("files", None), ("shell", "someone/wizard-shell")])
def test_a_default_the_update_should_have_moved_still_fails(box, slot, repo):
    p, rec = box["run"](APPS_JSON=_files_pinned(box, repo, "a" * 40, slot))
    assert p.returncode == 1 and rec["status"] == "mismatch", p.stdout + p.stderr
    assert f"FAIL  default app source {slot}: {'a' * 40}" in p.stdout


def test_a_missing_hermes_still_fails(box):
    apps = json.loads(json.dumps(box["apps"]))
    del apps["apps"][2]
    p, rec = box["run"](APPS_JSON=json.dumps(apps))
    assert p.returncode == 1 and "FAIL  default app source agent: not installed" in p.stdout


def test_without_the_fetched_lock_the_vendored_lock_decides(box):
    lock = json.loads((box["rel"] / "hermes-lock.json").read_text())
    p, _ = box["run"]()
    assert p.returncode == 0, p.stdout + p.stderr
    pins = box["home"] / ".wizard-os" / "release-pins.json"
    (box["home"] / ".wizard-os" / "release-pins.json.lock").unlink()
    (box["home"] / "wam" / "wam").mkdir(exist_ok=True)
    (box["home"] / "wam" / "wam" / "hermes-lock.json").write_text(json.dumps(lock))
    from wam import quick_update
    script = quick_update.readback_program(REPO / "get.sh")
    apps = box["home"] / ".wizard-os" / "apps.json"
    apps.write_text(_agent_on(box, lock["previous"][1]["agent_recipe"]["commit"]) + "\n")
    record = box["home"] / "rb.json"
    env = {**os.environ, "HOME": str(box["home"]), "PATH": f"{box['home'].parent / 'bin'}:{os.environ['PATH']}",
           "RUNTIPI_DIGEST": WAM_DIGEST, "SHELL_DIGEST": SHELL_DIGEST}
    p = subprocess.run(["python3", "-", str(pins), str(box["home"] / "wam"), "fresh", str(record), "0", "0"],
                       input=script, capture_output=True, text=True, env=env, timeout=60)
    rec = json.loads(record.read_text())
    src = next(c for c in rec["checks"] if c["name"] == "default app source agent")
    assert not src["core"] and "kept on purpose" in src["remedy"], p.stdout + p.stderr


def test_the_lock_that_gated_the_update_decides_not_a_newer_fetched_one(box):
    """Codex P1: release_updates reads the pinned checkout's wam/hermes-lock.json; during a lock move the fetched
    lock may differ. The read-back follows the checkout's lock (frozen there = Hermes kept on purpose = drift)."""
    lock = _pin_the_lock(box)
    p, _ = box["run"]()
    assert p.returncode == 0, p.stdout + p.stderr
    pins = box["home"] / ".wizard-os" / "release-pins.json"
    from wam import quick_update
    script = quick_update.readback_program(REPO / "get.sh")
    (box["home"] / ".wizard-os" / "apps.json").write_text(
        _agent_on(box, lock["previous"][0]["agent_recipe"]["commit"]) + "\n")
    env = {**os.environ, "HOME": str(box["home"]), "PATH": f"{box['home'].parent / 'bin'}:{os.environ['PATH']}",
           "RUNTIPI_DIGEST": WAM_DIGEST, "SHELL_DIGEST": SHELL_DIGEST}
    env.pop("WIZARD_HERMES_PROMOTION", None)
    (box["home"] / "wam" / "wam").mkdir(exist_ok=True)

    def source_check(checkout_state):
        (box["home"] / "wam" / "wam" / "hermes-lock.json").write_text(json.dumps({**lock, "state": checkout_state}))
        record = box["home"] / "rb.json"
        p = subprocess.run(["python3", "-", str(pins), str(box["home"] / "wam"), "fresh", str(record), "0", "0"],
                           input=script, capture_output=True, text=True, env=env, timeout=60)
        rec = json.loads(record.read_text())
        return next(c for c in rec["checks"] if c["name"] == "default app source agent"), p

    src, p = source_check("frozen")          # fetched lock approved, checkout's lock frozen: kept on purpose
    assert not src["core"] and "kept on purpose" in src["remedy"], p.stdout + p.stderr
    src, p = source_check("approved")        # the checkout's lock moved Hermes: still on the old recipe = failed
    assert src["core"] and not src["ok"], p.stdout + p.stderr
