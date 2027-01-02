"""Four users is opt-in and off by default.

get.sh changes only with WIZARD_FOUR_USERS=1 (or on a box root already put in the layout), install.sh and wam only
when the root-owned layout file exists. Without them every path is the one it was before: user `wizard`,
`NOPASSWD:ALL`, plain `sudo`, uid 1000 for the agent, the same backup set.
"""
from __future__ import annotations

import importlib
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_get_sh_any_user import Box, _env_of

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


def _users_dir(tmp_path: Path, agents=("wizard-app-access", "wizard-no-app-access", "wizard-machine-access")) -> Path:
    d = tmp_path / "etc-wizard-users"
    d.mkdir(exist_ok=True)
    (d / "agents").write_text("".join(a + "\n" for a in agents))
    (d / "layout").write_text("APPS_USER=wizard-apps\nAPP_ACCESS_USER=wizard-app-access\n")
    return d


# ------------------------------------------------------------------ get.sh, switch off (default)

def test_default_root_install_is_unchanged(box, tmp_path):
    """No switch: user `wizard`, NOPASSWD:ALL sudoers, no four-user helper fetched."""
    p = box.run("root", WIZARD_USERS_DIR=str(tmp_path / "absent"))
    assert p.returncode == 0, p.stdout + p.stderr
    log = box.log.read_text()
    assert "useradd -m -s /bin/bash wizard" in log and "wizard-apps" not in log
    assert "four-users-root" not in log + p.stdout + p.stderr
    assert (box.sudoers / "90-wizard-wizard").read_text() == "wizard ALL=(ALL) NOPASSWD:ALL\n"
    assert box.handoff().startswith("sudo -iu wizard ")


@pytest.mark.parametrize("value", ["", "0", "no"])
def test_switch_values_other_than_1_are_off(box, tmp_path, value):
    p = box.run("root", WIZARD_CHECK="1", WIZARD_FOUR_USERS=value, WIZARD_USERS_DIR=str(tmp_path / "absent"))
    assert "fresh, as the wizard user" in p.stdout, p.stdout


def test_check_without_switch_matches_stock_get_sh(box, tmp_path):
    """The preflight of the patched get.sh without the switch says exactly what stock main's get.sh says."""
    q = subprocess.run(["git", "show", "origin/main:get.sh"], cwd=REPO, capture_output=True, text=True)
    if q.returncode or not q.stdout:
        pytest.skip("no origin/main in this checkout (shallow CI clone)")
    stock = tmp_path / "stock-get.sh"
    stock.write_text(q.stdout)
    a = box.run("root", WIZARD_CHECK="1", WIZARD_USERS_DIR=str(tmp_path / "absent"))
    b = box.run("root", WIZARD_CHECK="1", script=stock)
    assert a.returncode == b.returncode == 0
    assert a.stdout == b.stdout
    assert a.stderr == b.stderr


def test_switch_on_does_not_convert_an_existing_single_user_box(box, tmp_path):
    """WIZARD_FOUR_USERS=1 on a box that already has `wizard`: stays `wizard`, sudoers as before (migrate.sh's job)."""
    box.add_user("wizard", 1000)
    box.wos("wizard", "fresh")
    p = box.run("root", WIZARD_FOUR_USERS="1", WIZARD_USERS_DIR=str(tmp_path / "absent"))
    assert p.returncode == 0, p.stdout + p.stderr
    assert box.handoff().startswith("sudo -iu wizard ")
    assert (box.sudoers / "90-wizard-wizard").read_text() == "wizard ALL=(ALL) NOPASSWD:ALL\n"
    assert "four-users-root" not in box.log.read_text()


# ------------------------------------------------------------------ get.sh, switch on / layout present

def test_switch_on_plans_the_apps_account(box, tmp_path):
    p = box.run("root", WIZARD_CHECK="1", WIZARD_FOUR_USERS="1", WIZARD_USERS_DIR=str(tmp_path / "absent"))
    assert "fresh, as the wizard-apps user" in p.stdout, p.stdout


def test_agent_accounts_are_not_existing_hermes_installs(box, tmp_path):
    """On a four-user box each agent account has a ~/.hermes; a rerun must not stop at 'several Hermes installs'."""
    d = _users_dir(tmp_path)
    for i, u in enumerate(("wizard-apps", "wizard-app-access", "wizard-no-app-access", "wizard-machine-access")):
        box.add_user(u, 1000 + i)
    for u in ("wizard-app-access", "wizard-no-app-access", "wizard-machine-access"):
        box.hermes(u)
    box.wos("wizard-apps", "fresh")
    on = box.run("root", WIZARD_CHECK="1", WIZARD_USERS_DIR=str(d))
    assert "Hermes found:      none" in on.stdout, on.stdout
    off = box.run("root", WIZARD_CHECK="1", WIZARD_USERS_DIR=str(tmp_path / "absent"))
    assert "SEVERAL" in off.stdout, "without the layout file those homes still count, exactly as before"


# ------------------------------------------------------------------ install.sh

def _as_root_snippet() -> str:
    text = (REPO / "install.sh").read_text()
    start = text.index("FOUR_USERS=0;")
    end = text.index("\n}\n", start) + 3
    return text[start:end]


@pytest.mark.parametrize("layout", [False, True])
def test_install_sh_as_root_is_plain_sudo_without_the_layout(tmp_path, layout):
    bin_ = tmp_path / "bin"; bin_.mkdir()
    log = tmp_path / "log"
    (bin_ / "sudo").write_text(f"#!/bin/sh\n[ \"$1\" = -n ] && exit 1\necho \"sudo $*\" >> {log}\n")
    (bin_ / "docker").write_text(f"#!/bin/sh\necho \"docker $*\" >> {log}\necho runtipi-image\n")
    for f in bin_.iterdir():
        f.chmod(0o755)
    d = _users_dir(tmp_path) if layout else tmp_path / "absent"
    script = _as_root_snippet() + "\nRUNTIPI_ROOT=/x\nas_root chown 1:1 /x\n"
    subprocess.run(["bash", "-c", script], env={"PATH": f"{bin_}:/usr/bin:/bin", "WIZARD_USERS_DIR": str(d)},
                   check=not layout, capture_output=True, text=True)
    out = log.read_text()
    if layout:
        assert "sudo chown" not in out and "docker run" in out   # no sudo on a four-user box: a root container
    else:
        assert out == "sudo chown 1:1 /x\n"


# ------------------------------------------------------------------ wam

def _reload(monkeypatch, layout: Path):
    monkeypatch.setenv("WIZARD_USERS_LAYOUT", str(layout))
    monkeypatch.delenv("WIZARD_AGENT_UID", raising=False)
    from wam import agent_user
    return importlib.reload(agent_user)


def test_agent_user_is_stock_without_the_layout(monkeypatch, tmp_path):
    au = _reload(monkeypatch, tmp_path / "absent")
    assert not au.four_users_box() and not au.configured()
    assert au.ids() == (1000, 1000) and au.user_arg() == "1000:1000" and au.block() is None
    ovr = tmp_path / "rt" / "user-config" / "wizardapps" / "hermes-agent" / "docker-compose.yml"
    ovr.parent.mkdir(parents=True)
    ovr.write_text("services:\n  hermes-agent-engine:\n    environment:\n      A: '1'\n")
    before = ovr.read_bytes()
    assert au.sync_app(tmp_path / "rt", "wizardapps", "hermes-agent") is False
    assert ovr.read_bytes() == before


def test_agent_user_with_the_layout_writes_the_marked_block(monkeypatch, tmp_path):
    import pwd
    me = pwd.getpwuid(os.getuid()).pw_name
    layout = tmp_path / "layout"
    layout.write_text(f"APP_ACCESS_USER={me}\n")
    au = _reload(monkeypatch, layout)
    assert au.four_users_box() and au.ids() == (os.getuid(), os.getgid())
    ovr = tmp_path / "rt" / "user-config" / "wizardapps" / "hermes-agent" / "docker-compose.yml"
    assert au.sync_app(tmp_path / "rt", "wizardapps", "hermes-agent") is True
    text = ovr.read_text()
    assert au.MARK in text and f"HERMES_UID: '{os.getuid()}'" in text.replace('"', "'")
    _reload(monkeypatch, tmp_path / "absent")


def test_backup_set_does_not_depend_on_the_layout(tmp_path):
    """Every box now leaves runtipi-cli-key out of a backup (#1842), so four users needs no list of its own.
    In processes of their own: reloading wam.backup.box here would change its exception classes for later tests."""
    sets = []
    for layout in (tmp_path / "absent", _users_dir(tmp_path) / "layout"):
        r = subprocess.run([sys.executable, "-c", "from wam.backup import box; print(*sorted(box.PER_MACHINE))"], cwd=REPO,
                           env={**os.environ, "WIZARD_USERS_LAYOUT": str(layout)}, capture_output=True, text=True, check=True)
        sets.append(r.stdout.split())
    assert sets[0] == sets[1] and "runtipi-cli-key" in sets[0]


def test_builder_bundle_keeps_its_old_error_without_the_layout(monkeypatch, tmp_path):
    _reload(monkeypatch, tmp_path / "absent")
    from wam import builder_bundle, root_files
    called = []
    monkeypatch.setattr(root_files, "run", lambda *a, **k: called.append(a))
    monkeypatch.setattr(builder_bundle.subprocess, "run",
                        lambda *a, **k: (_ for _ in ()).throw(subprocess.CalledProcessError(1, a[0], b"", b"no sudo")))
    with pytest.raises(PermissionError, match=r"belongs to another user and sudo -n is unavailable"):
        builder_bundle._sudo(["cat", "/nope/config.yaml"])
    assert not called


def test_root_files_borrows_the_small_runtipi_image(monkeypatch):
    """Not the 5 GB Hermes image, whose container start timed out while the disk was busy with an install."""
    from wam import root_files
    monkeypatch.delenv("WAM_ROOT_FILES_IMAGE", raising=False)
    calls = []

    def fake(cmd, **kw):
        calls.append((cmd, kw))
        return subprocess.CompletedProcess(cmd, 0, "runtipi-image\n", "")
    monkeypatch.setattr(root_files.subprocess, "run", fake)
    root_files.run(["cat", "--", "/etc/hostname"])
    assert calls[0][0][-1] == "runtipi" and "runtipi-image" in calls[1][0]
    assert calls[1][1]["timeout"] >= 300 and "/etc:/etc" in calls[1][0]
    with pytest.raises(OSError, match="not an allowed command"):
        root_files.run(["sh", "-c", "id"])


def test_account_names_are_the_same_everywhere():
    """One set of names in every script; the repair account's sudo is its wrapper and nothing else."""
    names = {"wizard-apps", "wizard-no-app-access", "wizard-app-access", "wizard-machine-access"}
    root = (REPO / "scripts/four-users-root.sh").read_text()
    for f in ("migrate.sh", "rollback.sh", "verify.sh"):
        text = (REPO / "scripts/four-users" / f).read_text()
        assert all(n in text for n in names), f
    assert all(n in root for n in names)
    for f in (REPO / "get.sh", REPO / "scripts/four-users-root.sh", *(REPO / "scripts/four-users").iterdir()):
        assert not re.search(r"wizard-(private|fixer|cloud)(?![a-z])(?!-access)", f.read_text()), f
    rules = re.findall(r"ALL=\(root\) NOPASSWD: (\S+?)\\n", root)
    assert rules == ["/usr/local/sbin/wizard-machine-access-ctl"]


def test_no_four_user_default_on_anywhere():
    """Guard: the switch must never default to on."""
    for f in ("get.sh", "install.sh"):
        assert not re.search(r"WIZARD_FOUR_USERS:-1", (REPO / f).read_text()), f


def _rollback_head(tmp_path, owner_txt):
    """Run rollback.sh up to its first step with a made-up migrate.sh record and print the name it goes back to."""
    bk = tmp_path / "backup"; bk.mkdir(); (bk / "done").touch()
    if owner_txt is not None:
        (bk / "owner.txt").write_text(owner_txt)
    text = (REPO / "scripts/four-users/rollback.sh").read_text()
    head = text[:text.index("T0=$(date +%s)")].replace('[ "$(id -u)" -eq 0 ]', "true")
    return subprocess.run(["bash", "-c", head + '\necho "back to $OLD"'], capture_output=True, text=True,
                          env={"PATH": os.environ["PATH"], "WIZARD_USERS_BACKUP": str(bk)})


@pytest.mark.parametrize("name", ["wizard", "alex"])
def test_rollback_goes_back_to_the_account_migrate_renamed(tmp_path, name):
    r = _rollback_head(tmp_path, f"{name} 1000 /home/{name}\n")
    assert r.returncode == 0 and r.stdout.strip() == f"back to {name}", r.stderr


@pytest.mark.parametrize("record", [None, "", "wizard-apps 1000 /home/wizard\n", "a;id 1000 /x\n"])
def test_rollback_without_a_usable_record_changes_nothing(tmp_path, record):
    r = _rollback_head(tmp_path, record)
    assert r.returncode == 2 and "nothing changed" in r.stderr


# ------------------------------------------------------------------ migrate.sh / rollback.sh / verify.sh

def _between(script: str, start: str, end: str) -> str:
    text = (REPO / "scripts/four-users" / script).read_text()
    i = text.index(start)
    return text[i:text.index(end, i)]


@pytest.mark.parametrize("complete,rollback_rc,want", [
    (False, 0, "the box is back as it was before"),
    (False, 1, "putting it back failed too"),
    (True, 0, "already migrated: starting its services again"),
])
@pytest.mark.parametrize("how,rc", [("false", 1), ("kill -TERM $$", 143), ("exit 7", 7)])
def test_a_failed_migration_puts_the_box_back(tmp_path, complete, rollback_rc, want, how, rc):
    """set -e failures, signals and plain exits all run rollback.sh once, and keep migrate.sh's own exit code."""
    state = tmp_path / "state"; state.mkdir()
    if complete:
        (state / "complete").touch()
    bin_ = tmp_path / "bin"; bin_.mkdir()
    (bin_ / "systemctl").write_text("#!/bin/sh\necho \"systemctl $*\"\n"); (bin_ / "systemctl").chmod(0o755)
    (tmp_path / "rollback.sh").write_text(f"echo ROLLED-BACK\nexit {rollback_rc}\n")
    body = _between("migrate.sh", "put_back() {", "\nstep \"1.")
    m = tmp_path / "migrate.sh"
    m.write_text(f"set -euo pipefail\nSTATE={state}\nAUID=1000\n{body}\n{how}\necho NOT-REACHED\n")
    r = subprocess.run(["bash", str(m)], capture_output=True, text=True, env={"PATH": f"{bin_}:{os.environ['PATH']}"})
    assert r.returncode == rc and want in r.stderr and "NOT-REACHED" not in r.stdout
    assert r.stdout.count("ROLLED-BACK") == (0 if complete else 1)


def test_a_migration_that_works_is_not_rolled_back(tmp_path):
    (tmp_path / "rollback.sh").write_text("echo ROLLED-BACK\n")
    m = tmp_path / "migrate.sh"
    m.write_text(f"set -euo pipefail\nSTATE={tmp_path}\nAUID=1\n" + _between("migrate.sh", "put_back() {", "\nstep \"1.") + "\necho ok\n")
    r = subprocess.run(["bash", str(m)], capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout == "ok\n"


def _sudo_only(tmp_path, listing: str, call: str) -> str:
    bin_ = tmp_path / "bin"; bin_.mkdir()
    (tmp_path / "listing").write_text(listing)
    (bin_ / "sudo").write_text(f"#!/bin/sh\ncat {tmp_path}/listing\n")
    (bin_ / "id").write_text("#!/bin/sh\necho wizard-apps sudo docker\n")
    for f in bin_.iterdir():
        f.chmod(0o755)
    lines = (REPO / "scripts/four-users/verify.sh").read_text().split("\n")
    line = "\n".join([x for x in lines if x.startswith("OSP=")] + [x for x in lines if x.startswith(f"sudo_only {call}")])
    r = subprocess.run(["bash", "-c", "FAIL=0 APPS=wizard-apps MACHINE=wizard-machine-access APPACC=a NOAPP=n\n"
                        + _between("verify.sh", "sudo_only() {", "\nOSP=") + f"\n{line}\necho FAIL=$FAIL"],
                       capture_output=True, text=True, env={"PATH": f"{bin_}:{os.environ['PATH']}"})
    return r.stdout


_P = "/usr/local/libexec/wizard-os/os-patch"
HELPER = ("User wizard-apps may run the following commands on box:\n"
          f"    (root) NOPASSWD: {_P} check, {_P} check --refresh, {_P} apply\n"
          f"    (root) NOPASSWD: {_P} restart-service *, {_P} reboot\n")


@pytest.mark.parametrize("extra,fails", [
    ("", 0),
    ("    (ALL : ALL) ALL\n", 1),                       # the sudo group: asks for a password, so `sudo -n` says no
    ("    (ALL) NOPASSWD: ALL\n", 1),
    (f"    (root) NOPASSWD: {_P} check, /bin/sh\n", 1),   # the helper cannot hide a second command
])
def test_verify_sees_sudo_through_a_group_and_behind_a_password(tmp_path, extra, fails):
    out = _sudo_only(tmp_path, HELPER + extra, "$APPS")
    assert f"FAIL={fails}" in out and ("FAIL  wizard-apps may also run" in out) == bool(fails), out


def test_verify_fails_an_agent_with_any_sudo_rule(tmp_path):
    assert "FAIL=2" in _sudo_only(tmp_path, HELPER, "$APPACC")


def test_verify_does_not_pass_when_sudo_gives_no_answer(tmp_path):
    assert "FAIL=1" in _sudo_only(tmp_path, "sudo: unable to initialize policy plugin\n", "$APPS")


@pytest.mark.parametrize("script,names", [("migrate.sh", "OWNER=alex OLD=alex"), ("rollback.sh", "CUR=wizard-apps APPS=wizard-apps")])
@pytest.mark.parametrize("cgroup,ok", [
    ("0::/user.slice/user-1000.slice/session-3.scope", False),
    ("0::/user.slice/user-1000.slice/user@1000.service/app.slice/wizard-os-update-night.service", False),
    ("0::/system.slice/run-u9.service", True),
    ("0::/user.slice/user-0.slice/session-1.scope", True),
])
def test_not_from_inside_the_session_it_is_about_to_end(tmp_path, script, names, cgroup, ok):
    (tmp_path / "cgroup").write_text(cgroup + "\n")
    end = {"migrate.sh": "admin_groups() {", "rollback.sh": "AGENT_UIDS="}[script]
    body = _between(script, "# This stops every process of the owner", end)
    r = subprocess.run(["bash", "-c", f"{names} AUID=1000\n{body}"], capture_output=True, text=True,
                       env={"PATH": os.environ["PATH"], "SELF_CGROUP": str(tmp_path / "cgroup")})
    assert r.returncode == (0 if ok else 2) and ("systemd-run" in r.stderr) is not ok


def _migrate_preflight(tmp_path, mode: str, root_key: bool, groups: str, password: str = "P") -> subprocess.CompletedProcess:
    bin_ = tmp_path / "bin"; bin_.mkdir()
    fakes = {"id": f"echo {groups}", "getent": "echo sudo:x:27:alex", "passwd": f'[ "$2" = root ] && echo root L || echo "$2" {password}',
             "sshd": "echo permitrootlogin without-password"}
    for n, body in fakes.items():
        (bin_ / n).write_text(f"#!/bin/sh\n{body}\n"); (bin_ / n).chmod(0o755)
    key = tmp_path / "authorized_keys"; key.write_text("ssh-ed25519 made-up\n" if root_key else "")
    body = _between("migrate.sh", "admin_groups() {", "\ninstall -d -m 700").replace("/root/.ssh/authorized_keys", str(key))
    return subprocess.run(["bash", "-c", "set -euo pipefail\nOWNER=alex OLD=alex APPS=wizard-apps APPACC=a NOAPP=n MACHINE=m "
                           f"APPS_SUDO={mode}\n{body}\necho goes-on"],
                          capture_output=True, text=True, env={"PATH": f"{bin_}:{os.environ['PATH']}"})


@pytest.mark.parametrize("mode,root_key,groups,ok", [
    ("keep", False, "alex sudo", True),
    ("drop", True, "alex sudo", True),
    ("drop", False, "alex sudo", False),      # the only administrator: refused before any change
    ("drop", True, "wizard docker", True),    # the installer's own account is in no sudo group
    ("keep", False, "wizard docker", False),  # ... and loses its passwordless sudo: somebody else must be there
])
def test_dropping_sudo_never_locks_the_owner_out(tmp_path, mode, root_key, groups, ok):
    r = _migrate_preflight(tmp_path, mode, root_key, groups)
    assert (r.returncode == 0) is ok and ("goes-on" in r.stdout) is ok, r.stderr
    assert ok or "nothing was changed" in r.stderr


@pytest.mark.parametrize("password,root_key,ok", [("L", False, False), ("NP", False, False), ("P", False, True), ("L", True, True)])
def test_a_sudo_group_without_a_password_is_no_way_in(tmp_path, password, root_key, ok):
    r = _migrate_preflight(tmp_path, "keep", root_key, "alex sudo", password)
    assert (r.returncode == 0) is ok and ("nobody could administer" in r.stderr) is not ok


def _step9(tmp_path, reconcile_rc: int, start_rc: int, uid: int) -> subprocess.CompletedProcess:
    body = _between("migrate.sh", "if ! docker ps --format '{{.Names}}' | grep -q '^hermes-agent_wizardapps-hermes-agent-engine-1$'; then\n  # Docker can", "echo \"downtime ends")
    stub = f"""docker() {{ [ "$1" = exec ] && echo {uid}; return 0; }}; sleep() {{ :; }}
as_apps() {{ case "$*" in *reconcile*) printf '{{\\n "errors": [\\n  "garden: no"\\n ]\\n}}\\n'; return {reconcile_rc};; *start*) echo START; return {start_rc};; esac; }}"""
    return subprocess.run(["bash", "-c", f"set -euo pipefail\nSTORE=s PUID=1001 APPACC=a\n{stub}\n{body}\necho DONE"], capture_output=True, text=True)


@pytest.mark.parametrize("reconcile_rc,start_rc,uid,ok", [
    (0, 0, 1001, True),
    (1, 0, 1001, True),     # another app's network problem is reported, not fatal
    (0, 1, 1001, False),    # the agent's own start is
    (0, 0, 1000, False),    # and so is an agent still running as the apps account
])
def test_migration_succeeds_only_with_the_agent_up(tmp_path, reconcile_rc, start_rc, uid, ok):
    r = _step9(tmp_path, reconcile_rc, start_rc, uid)
    assert ("DONE" in r.stdout) is ok and (r.returncode == 0) is ok, r.stdout + r.stderr
    assert ("garden: no" in r.stdout) is bool(reconcile_rc)


def test_restore_gives_root_owned_settings_to_the_account_that_owns_runtipi(tmp_path):
    from wam.backup.appdata import RESTORE_SH
    i = RESTORE_SH.index('if [ -d "$S/user-config" ]')
    body = RESTORE_SH[i:RESTORE_SH.index("swap \"$S/user-config\"", i)]
    (tmp_path / "s/user-config").mkdir(parents=True); (tmp_path / "rt/user-config").mkdir(parents=True)
    (tmp_path / "s/user-config/docker-compose.yml").write_text("services: {}\n")
    me = os.getuid()
    bin_ = tmp_path / "bin"; bin_.mkdir()
    (bin_ / "chown").write_text(f"#!/bin/sh\necho \"$@\" >> {tmp_path}/calls\n"); (bin_ / "chown").chmod(0o755)
    env = {"PATH": f"{bin_}:{os.environ['PATH']}", "S": str(tmp_path / "s"), "RT": str(tmp_path / "rt")}
    # files of root are simulated as files of whoever runs the test; nobody else's are touched
    subprocess.run(["sh", "-euc", body.replace("-user 0", f"-user {me}")], env=env, check=True)
    call = (tmp_path / "calls").read_text()
    assert call.startswith(f"-h {me}:") and "docker-compose.yml" in call
    (tmp_path / "calls").unlink()
    subprocess.run(["sh", "-euc", body.replace("-user 0", f"-user {me + 12345}")], env=env, check=True)
    assert not (tmp_path / "calls").exists()


@pytest.mark.parametrize("own", ["", "proc /proc proc defaults,hidepid=2 0 0\n"])
def test_proc_keeps_its_protections_and_goes_back(tmp_path, own):
    """A remount drops every option it does not name: nosuid,nodev,noexec must be said both ways."""
    fstab, bk, calls = tmp_path / "fstab", tmp_path / "bk", tmp_path / "calls"
    first = "UUID=x / ext4 defaults 0 1\n" + own
    fstab.write_text(first); bk.mkdir(); (bk / "fstab-proc").write_text(own)
    there = (REPO / "scripts/four-users-root.sh").read_text()
    i = there.index("  if ! grep -qE '^proc"); there = there[i:there.index("  # Tailscale: the LocalAPI", i)]
    back = _between("rollback.sh", "sed -i -E '/^proc", "rm -f /etc/systemd/system/tailscaled")
    stub = f'mount() {{ echo "$2" >> {calls}; }}\nBK={bk} pg=987\n'

    def run(body):
        subprocess.run(["bash", "-euc", stub + body.replace("/etc/fstab", str(fstab)).replace("local ", "")], check=True)
    run(there); run(there)
    line = [x for x in fstab.read_text().split("\n") if x.startswith("proc ")]
    assert line == ["proc /proc proc nosuid,nodev,noexec,relatime,hidepid=invisible,gid=987 0 0"]
    run(back); run(back)
    assert fstab.read_text() == first
    opts = [set(x.split(",")) for x in calls.read_text().split()]
    assert len(opts) == 4 and all({"remount", "nosuid", "nodev", "noexec"} <= o for o in opts)
    assert {"hidepid=off", "gid=0"} <= opts[3] and ("hidepid=2" in opts[3]) is bool(own)


@pytest.mark.parametrize("script", ["migrate.sh", "rollback.sh"])
@pytest.mark.parametrize("wam_stops,docker_stops,ok", [(True, True, True), (False, True, True), (False, False, False)])
def test_the_agents_home_never_moves_under_a_running_agent(tmp_path, script, wam_stops, docker_stops, ok):
    up = tmp_path / "up"; up.touch()
    stub = f"""STORE=wizardapps
as_apps() {{ {f"rm -f {up}" if wam_stops else "return 1"}; }}
docker() {{ case "$*" in "ps -q"*) echo abc;; ps*) [ -e {up} ] && echo hermes-agent_wizardapps-hermes-agent-engine-1; true;; esac; }}
xargs() {{ cat >/dev/null; {f"rm -f {up}" if docker_stops else "true"}; }}"""
    body = _between(script, "stop_agent() {", "\nstep ")
    r = subprocess.run(["bash", "-c", f"set -euo pipefail\n{stub}\n{body}\nif agent_up; then stop_agent; fi\necho MOVES"], capture_output=True, text=True)
    assert ("MOVES" in r.stdout) is ok and (r.returncode == 0) is ok, r.stdout + r.stderr
    assert ("stopping its containers directly" in r.stdout) is not wam_stops


def _home_step(tmp_path, script: str, moved: bool, at_old: str, at_new: bool) -> subprocess.CompletedProcess:
    """The lines that move the agent's home, run on real folders. at_old: none | empty | full | link."""
    bk, happ, home = tmp_path / "bk", tmp_path / "happ", tmp_path / "home"
    for d in (bk, happ, home / "acc"):
        d.mkdir(parents=True)
    ph = home / "acc" / ".hermes"
    if moved:
        (bk / "agent-home-moved").touch()
    if at_new:
        ph.mkdir(); (ph / "state.db").write_text("real")
    if at_old in ("empty", "full"):
        (happ / "data").mkdir()
    if at_old == "full":
        (happ / "data" / "state.db").write_text("real" if not at_new else "other")
    if at_old == "link":
        (happ / "data").symlink_to(ph)
    end = {"migrate.sh": 'chown -R "$PUID', "rollback.sh": 'setfacl -bR "$HAPP/data"'}[script]
    body = _between(script, "PH=/home/$APPACC/.hermes", end).replace("/home/", f"{home}/")
    return subprocess.run(["bash", "-euc", f"APPACC=acc BK={bk} HAPP={happ}\n{body}"], capture_output=True, text=True)


@pytest.mark.parametrize("moved,at_old,at_new", [
    (False, "full", False),   # cut off before the move
    (True, "full", False),    # noted, not moved yet
    (True, "none", True),     # moved, no link yet
    (True, "empty", True),    # ... and something made the folder again
    (True, "link", True),     # moved and linked
])
def test_the_agents_home_is_found_wherever_the_cut_left_it(tmp_path, moved, at_old, at_new):
    back, on = tmp_path / "back", tmp_path / "on"
    r = _home_step(back, "rollback.sh", moved, at_old, at_new)
    assert r.returncode == 0, r.stderr
    assert not (back / "happ/data").is_symlink() and (back / "happ/data/state.db").read_text() == "real"
    assert not (back / "home/acc/.hermes").exists()      # nothing of the agent's left where the account is deleted
    r = _home_step(on, "migrate.sh", moved, at_old, at_new)
    assert r.returncode == 0, r.stderr
    assert (on / "happ/data").is_symlink() and (on / "home/acc/.hermes/state.db").read_text() == "real"


@pytest.mark.parametrize("script", ["migrate.sh", "rollback.sh"])
def test_two_agent_homes_are_never_chosen_between(tmp_path, script):
    r = _home_step(tmp_path, script, True, "full", True)
    assert r.returncode == 1 and "nothing was moved or deleted" in r.stderr
    assert (tmp_path / "happ/data/state.db").read_text() == "other" and (tmp_path / "home/acc/.hermes/state.db").read_text() == "real"


def test_rollback_stops_when_there_is_no_agent_home_at_all(tmp_path):
    assert _home_step(tmp_path, "rollback.sh", False, "none", False).returncode == 1


@pytest.mark.parametrize("script,start,end,frm,to", [
    ("migrate.sh", "# on their own: an earlier run", 'loginctl enable-linger', "alex", "wizard-apps"),
    ("rollback.sh", "# on their own: this script", '\nstep "5.', "wizard-apps", "alex"),
])
@pytest.mark.parametrize("left", ["from", "to"])
def test_the_group_is_renamed_also_after_a_cut_between_user_and_group(tmp_path, script, start, end, frm, to, left):
    linger = tmp_path / "linger"; linger.mkdir(); (linger / frm).touch()
    (tmp_path / "linger.txt").write_text("alex\n")
    there = frm if left == "from" else to
    body = _between(script, start, end).replace("/var/lib/systemd/linger", str(linger))
    r = subprocess.run(["bash", "-euc", f"""OLD=alex APPS=wizard-apps BK={tmp_path}
getent() {{ [ "$2" = {there} ]; }}; groupmod() {{ echo "groupmod $*"; }}
{body}"""], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert r.stdout == (f"groupmod -n {to} {frm}\n" if left == "from" else "")
    assert not (linger / frm).exists() and (script == "migrate.sh" or (linger / "alex").exists())


def test_a_second_signal_does_not_stop_the_undo(tmp_path):
    (tmp_path / "rollback.sh").write_text("kill -TERM $PPID; kill -TERM $$; sleep 0.2; echo UNDONE\n")
    m = tmp_path / "migrate.sh"
    m.write_text(f"set -euo pipefail\nSTATE={tmp_path}\nAUID=1\n" + _between("migrate.sh", "put_back() {", "\nstep \"1.") + "\nkill -TERM $$\necho NOT-REACHED\n")
    r = subprocess.run(["bash", str(m)], capture_output=True, text=True)
    assert r.returncode == 143 and r.stdout == "UNDONE\n" and "the box is back" in r.stderr


def test_a_backup_cut_off_half_way_is_taken_again(tmp_path):
    bk = tmp_path / "bk"; (bk / "sudoers.d").mkdir(parents=True); (bk / "sudoers.d" / "half").touch()
    etc = tmp_path / "etc"; (etc / "sudoers.d").mkdir(parents=True); (etc / "sudoers.d" / "90-owner").write_text("rule\n")
    for n in ("passwd", "group", "shadow", "gshadow", "fstab"):
        (etc / n).write_text("x\n")
    body = _between("migrate.sh", 'if [ ! -f "$BK/done" ]', "# A migration that fails").replace("/etc/", f"{etc}/")
    for _ in range(2):
        subprocess.run(["bash", "-euc", f"BK={bk} OVR=/nope OWNER=alex AUID=1000 AHOME={tmp_path}\n{body}"], check=True)
    assert [p.name for p in (bk / "sudoers.d").iterdir()] == ["90-owner"] and (bk / "done").exists()


@pytest.mark.parametrize("env", [
    "      WIZARD_FILES_ROOT: /opt/wizard-files\n",                                                  # never migrated
    '      HERMES_UID: "1000"\n      HERMES_GID: "1000"\n      WIZARD_FILES_ROOT: /opt/wizard-files\n',   # ids set before
    "      WIZARD_FILES_ROOT: /opt/wizard-files\n      HERMES_GID: '1000'\n      HERMES_UID: 1000\n",
])
def test_the_agents_uid_is_written_once_however_often_migrate_runs(tmp_path, env):
    ovr = tmp_path / "docker-compose.yml"
    other = '  hermes-agent:\n    environment:\n      HERMES_UID: "7"\n'
    ovr.write_text("services:\n  hermes-agent-engine:\n    volumes: []\n    environment:\n" + env
                   + "    networks: !override\n      wizard-core: null\n" + other)
    ovr.chmod(0o640)
    edit = _between("migrate.sh", 'python3 - "$OVR"', '\nstep "5b.')
    texts = []
    for _ in range(3):
        subprocess.run(["bash", "-euc", f"OVR={ovr} PUID=1001 PGID=1001\n{edit}"], check=True, capture_output=True)
        texts.append(ovr.read_text())
    assert texts[0] == texts[1] == texts[2]
    engine, rest = texts[0].split("  hermes-agent:\n")
    assert engine.count("HERMES_UID") == engine.count("HERMES_GID") == 1
    assert 'HERMES_UID: "1001"' in engine and 'HERMES_GID: "1001"' in engine and "WIZARD_FILES_ROOT" in engine
    assert rest == other.split("\n", 1)[1]              # another service's own setting is left alone
    assert ovr.stat().st_mode & 0o777 == 0o640 and [x.name for x in tmp_path.iterdir()] == ["docker-compose.yml"]
