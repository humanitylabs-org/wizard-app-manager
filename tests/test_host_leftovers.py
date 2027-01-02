"""#1920: what a switch from alongside to standard leaves on the host (wam/host_leftovers.py, wam/host_files.py)."""
import json
import os
import re
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from wam import app_updates, cli, hand_retire, host_files as hf, host_leftovers as hl, network, private

DAY = hl.DAY
T0 = 1_800_000_000


class Systemd:
    """Units by name: active or not; `broken` names don't stay up after a restart."""

    def __init__(self):
        self.active, self.enabled, self.broken, self.calls = set(), set(), lambda unit: False, []

    def __call__(self, *args, user=True):
        self.calls.append(args)
        unit = args[1] if len(args) > 1 else ""
        out, rc = "", 0
        if args[0] == "is-active":
            out, rc = ("active", 0) if unit in self.active else ("inactive", 3)
        elif args[0] == "is-enabled":
            out = "enabled" if unit in self.enabled else "disabled"
        elif args[0] == "show":
            out = "NRestarts=1\nActiveState=activating" if self.broken(unit) else "NRestarts=0\nActiveState=active"
        return SimpleNamespace(stdout=out, returncode=rc, stderr="")


@pytest.fixture
def box(tmp_path, monkeypatch):
    user = tmp_path / "owner"
    home, root, old = user / ".wizard-os", user / "runtipi", user / ".hermes"
    for d in (home, root / "user-config/wizardapps/files", user / ".config/systemd/user", user / ".local/bin",
              old / "memories", old / "hermes-agent", tmp_path / "system"):
        d.mkdir(parents=True)
    (old / "config.yaml").write_text("model: {}\n")
    (old / "memories/MEMORY.md").write_text("note\n")
    (old / "hermes-agent/hermes").write_text("code\n")
    with sqlite3.connect(old / "state.db") as db:
        db.execute("create table messages (timestamp real)")
        db.execute("insert into messages values (?)", (T0 - 1000,))
    for p in old.rglob("*"):
        os.utime(p, (T0 - 1000, T0 - 1000))
    (user / ".local/bin/hermes").write_text(f'#!/bin/sh\nexec {old}/hermes-agent/hermes "$@"\n')
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.setenv("WIZARD_OS_HOME", str(home))
    (home / "alongside-host.json").write_text(json.dumps({"hermes_home": str(old)}))
    b = SimpleNamespace(home=home, runtipi_root=root, old=old, user=user, units=user / ".config/systemd/user",
                        systemd=Systemd(), sent=[], trouble=None, containers="", used=[])
    b.rt = SimpleNamespace(wait_status=lambda urn, want, timeout: "running")
    journal(b)
    monkeypatch.setattr(hl, "systemctl", b.systemd)
    monkeypatch.setattr(hl, "SYSTEM_UNITS", tmp_path / "system")
    monkeypatch.setattr(hl, "_processes", lambda names: b.used)
    monkeypatch.setattr(hl, "_cron", lambda names: [])
    monkeypatch.setattr(hf, "SETTLE", 0)
    docker = tmp_path / "docker"
    docker.write_text(f'#!/bin/sh\n[ "$1" = ps ] && echo abc || cat {tmp_path}/mounts\n')
    docker.chmod(0o755)
    (tmp_path / "mounts").write_text("/files\t/srv/files\n")
    b.mounts = tmp_path / "mounts"
    monkeypatch.setattr(network, "docker_cmd", lambda: [str(docker)])
    monkeypatch.setattr(hand_retire, "_container_trouble", lambda urn: b.trouble)
    monkeypatch.setattr(app_updates, "_notify", lambda c, title, text, **k: b.sent.append(text) or True)
    return b


def journal(b, stamp="20270101-000000-aaaaaa", **change):
    d = b.home / "restores" / stamp
    d.mkdir(parents=True, exist_ok=True)
    (d / "journal.json").write_text(json.dumps({
        "kind": "agent-move", "status": "restored", "activated_at": T0, "started_at": T0 - 600,
        "receipt": {"seconds": 60},
        "manifest": {"source": {"mode": "alongside", "hermes_home": str(b.old)}}, **change}))


def run(b, day):
    return hl.step(b, b.rt, now=T0 + day * DAY)


def aside(b):
    return next(iter(b.user.glob(".hermes.wizardos-old-*")), None)


# ---------------------------------------------------------------- the old Hermes home

def test_waits_then_sets_aside_then_deletes(box):
    res = run(box, 1)
    assert box.old.is_dir() and "until" in res["left"][0]
    run(box, 3.5)
    assert box.old.is_dir() and not box.sent                     # healthy for 2.5 days
    run(box, 4.1)
    assert not box.old.exists() and (aside(box) / "memories/MEMORY.md").read_text() == "note\n"
    assert not (box.user / ".local/bin/hermes").exists()
    assert len(box.sent) == 1 and str(aside(box)) in box.sent[0] and "--keep" in box.sent[0]
    run(box, 17)
    assert aside(box) and len(box.sent) == 1
    run(box, 18.2)
    assert aside(box) is None
    assert run(box, 19)["left"] == [] and hl.doctor_row(box.home)[1] is True


def test_an_unhealthy_agent_starts_the_days_again(box):
    run(box, 1)
    box.trouble = "a container keeps crashing"
    assert "not healthy" in run(box, 3)["left"][0]
    box.trouble = None
    run(box, 5)
    run(box, 7)
    assert box.old.is_dir()
    run(box, 8.1)
    assert aside(box)


@pytest.mark.parametrize("use", ["program", "service", "container", "stopped app", "script", "command link", "link"])
def test_stays_while_something_uses_it(box, use):
    if use == "program":
        box.used = ["a running program (node, pid 7)"]
    elif use == "service":
        (box.units / "my-bot.service").write_text("[Service]\nExecStart=%h/.hermes/scripts/bot\n")
        box.systemd.enabled.add("my-bot.service")
    elif use == "container":
        box.mounts.write_text(f"/files\t/srv/files\t{box.old}/data\n")
    elif use == "stopped app":
        (box.runtipi_root / "user-config/wizardapps/files/app.env").write_text(f"DIR={box.old}/data\n")
    elif use == "script":
        (box.user / ".local/bin/mytool").write_text("#!/bin/sh\nexec ~/.hermes/venv/bin/python x\n")
    elif use == "command link":
        (box.user / ".local/bin/mytool").symlink_to(box.old / "scripts/mytool")
    else:
        (box.user / "notes").symlink_to(box.old / "memories")
    run(box, 1)
    res = run(box, 5)
    assert box.old.is_dir() and "still used by" in res["left"][0] and not box.sent


def test_a_service_that_is_off_does_not_hold_it(box):
    (box.units / "my-bot.service").write_text("[Service]\nExecStart=%h/.hermes/scripts/bot\n")
    run(box, 1)
    run(box, 5)
    assert aside(box)


@pytest.mark.parametrize("what", ["chat", "file", "log"])
def test_stays_when_something_was_added_after_the_switch(box, what):
    if what == "chat":
        with sqlite3.connect(box.old / "state.db") as db:
            db.execute("insert into messages values (?)", (T0 + DAY,))
    else:
        p = box.old / ("memories/USER.md" if what == "file" else "logs/gateway.log")
        p.parent.mkdir(exist_ok=True)
        p.write_text("new\n")
        os.utime(p, (T0 + DAY, T0 + DAY))
    os.utime(box.old / "state.db", (T0 + DAY, T0 + DAY))         # opening it is not a new message
    run(box, 1)
    res = run(box, 5)
    assert box.old.is_dir() == (what != "log")
    assert what == "log" or "added to it after the switch" in res["left"][0]


def test_human_handoff_installed_after_the_switch_is_wizardos_s(box):
    """#1961: the hourly tick used to install it into the switched-off Hermes."""
    skill = box.old / "skills/human-browser-handoff/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("skill\n")
    os.utime(skill, (T0 + DAY, T0 + DAY))
    for kind in ("service", "timer"):
        (box.units / f"hermes-human-handoff-cleanup.{kind}").write_text("[Unit]\n")
    assert not any("not WizardOS's" in x for x in run(box, 1)["left"])
    run(box, 5)
    assert aside(box) and not hl.load(box.home)["hermes"]["only_here"]


def test_what_the_owner_put_beside_the_handoff_skill_still_counts(box):
    mine = box.old / "skills/human-browser-handoff/my-notes.md"
    mine.parent.mkdir(parents=True)
    mine.write_text("mine\n")
    os.utime(mine, (T0 + DAY, T0 + DAY))
    run(box, 1)
    assert "my-notes.md" in run(box, 5)["left"][0] and box.old.is_dir()


@pytest.mark.parametrize("change", [{"kind": "import"}, {"activated_at": None}, {"status": "undone"}])
def test_only_a_finished_move_counts(box, change):
    journal(box, **change)
    run(box, 1)
    res = run(box, 30)
    assert box.old.is_dir() and "move-agent" in res["left"][0]


def test_an_undone_move_or_alongside_brings_it_back(box):
    run(box, 1)
    run(box, 5)
    assert aside(box)
    journal(box, status="undone")
    run(box, 6)
    assert (box.old / "config.yaml").is_file() and aside(box) is None
    assert (box.user / ".local/bin/hermes").is_file() and not (box.old / ".wizardos-launchers").exists()


def test_what_only_the_old_one_has_is_not_deleted_without_a_yes(box):
    with sqlite3.connect(box.old / "state.db") as db:            # told after the copy, before the gateway stopped
        db.execute("insert into messages values (?)", (T0 - 100,))
    run(box, 1)
    run(box, 5)
    assert aside(box) and "chats (state.db)" in box.sent[0] and "--delete" in box.sent[0]
    res = run(box, 60)
    assert aside(box) and "only it has chats" in res["left"][0]
    hl.delete_now(box, box.rt, now=T0 + 61 * DAY)
    assert aside(box) is None


def test_one_kept_for_hermes_own_marker_goes_after_the_owner_is_told(box, monkeypatch):
    """#1996: set aside by a version that took the marker of `hermes gateway stop` for the owner's."""
    marker = box.old / ".gateway-planned-stop.json"
    marker.write_text("{}")
    os.utime(marker, (T0 - 100, T0 - 100))
    with monkeypatch.context() as m:
        m.setattr(hl, "NOT_OWN", hl.NOT_OWN - {marker.name})
        run(box, 1)
        run(box, 5)
        run(box, 30)
        assert "not deleted by itself" in box.sent[0]
        assert "only it has .gateway-planned-stop.json" in hl.doctor_row(box.home)[2]
    assert "deleted after" in run(box, 31)["left"][0] and aside(box)
    assert len(box.sent) == 2 and "deleted on" in box.sent[1]
    run(box, 44)
    assert aside(box) and len(box.sent) == 2
    run(box, 45.1)
    assert aside(box) is None


def test_what_a_stopping_gateway_writes_does_not_count(box):
    for name in ("channel_directory.json", "state/gateway.heartbeat", "cron/ticker_heartbeat", "gateway_state.json",
                 "installs/x/lib/a.py", "profiles/work/state/gateway.heartbeat", "skills/mine/__pycache__/a.pyc",
                 ".gateway-planned-stop.json", "profiles/work/.gateway-planned-stop.json", ".gateway-takeover.json",
                 ".restart_pending.json", ".restart_notify.json", ".restart_last_processed.json",
                 ".restart_failure_counts", "skills/.bundled_manifest",
                 "profiles/work/skills/.bundled_references.json"):
        p = box.old / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")
        os.utime(p, (T0 - 100, T0 - 100))
    assert hl.added_since(box.old, T0 - 600) is None
    p = box.old / "profiles/work/skills/new/SKILL.md"
    p.parent.mkdir(parents=True)
    p.write_text("x")
    os.utime(p, (T0 - 100, T0 - 100))
    assert hl.added_since(box.old, T0 - 600) == "profiles/work/skills/new/SKILL.md"


def test_the_settings_unlink_writes_do_not_keep_it(box):
    for name in ("config.yaml", ".env"):                          # step 4 of the switch, after the copy
        (box.old / name).write_text("x: 1\n")
        os.utime(box.old / name, (T0 - 100, T0 - 100))
    run(box, 1)
    run(box, 5)
    assert "deleted on" in box.sent[0]
    run(box, 20)
    assert aside(box) is None


def test_one_the_owner_deleted_himself_is_done(box):
    import shutil
    run(box, 1)
    run(box, 5)
    shutil.rmtree(aside(box))
    assert run(box, 6)["left"] == [] and run(box, 30)["left"] == []


def test_alongside_gets_it_back_or_says_why_not(box):
    run(box, 1)
    run(box, 5)
    box.old.mkdir()
    with pytest.raises(SystemExit, match="exists again"):
        hl.back_for_alongside(box)
    box.old.rmdir()
    hl.back_for_alongside(box)
    assert (box.old / "config.yaml").is_file() and aside(box) is None


def test_a_service_or_cron_job_that_calls_the_command_holds_it(box, monkeypatch):
    unit = box.units / "nightly.service"
    unit.write_text("[Service]\nExecStart=%h/.local/bin/hermes run\n")
    box.systemd.enabled.add("nightly.service")
    run(box, 1)
    assert "nightly.service" in run(box, 5)["left"][0] and box.old.is_dir()
    unit.unlink()
    monkeypatch.setattr(hl, "_cron", lambda names: ["a cron job"] if names.search("0 3 * * * ~/.local/bin/hermes") else [])
    assert "a cron job" in run(box, 6)["left"][0] and box.old.is_dir()


def test_the_old_schedules_are_off_until_the_owner_goes_back(box):
    """wizard-os#2081: a box that switched before `activate` paused them, so their times came twice."""
    jobs = box.old / "cron/jobs.json"
    jobs.parent.mkdir()
    jobs.write_text(json.dumps({"jobs": [{"id": "j", "enabled": True}]}))
    os.utime(jobs, (T0 - 1000, T0 - 1000))

    def on(home):
        return json.loads((home / "cron/jobs.json").read_text())["jobs"][0]["enabled"]
    run(box, 1)
    assert not on(box.old)
    run(box, 4.1)
    assert not on(aside(box)) and "only" not in box.sent[0]      # the pause is not something the owner added
    with hl._only_one(box.home), pytest.raises(SystemExit, match="try again"):
        hl.back_for_alongside(box)
    assert not on(aside(box))
    hl.back_for_alongside(box)
    assert on(box.old)
    run(box, 5)                                                  # he did not go through with it
    assert not on(box.old)
    journal(box, status="undone", host_schedules=json.loads(
        (box.home / "restores/20270101-000000-aaaaaa/journal.json").read_text())["host_schedules"])
    run(box, 6)
    assert on(box.old)


def test_keep_outlives_a_return_and_a_new_switch(box):
    run(box, 1)
    run(box, 5)
    hl.choose(box, put_back=False)
    hl.back_for_alongside(box)
    journal(box, stamp="20270201-000000-bbbbbb", activated_at=T0 + 10 * DAY)
    run(box, 11)
    run(box, 60)
    assert box.old.is_dir()


def test_someone_elses_state_db_counts_by_its_date(box):
    p = box.old / "workspace/state.db"
    p.parent.mkdir()
    p.write_text("not a Hermes database")
    os.utime(p, (T0 - 1000, T0 - 1000))
    assert hl.added_since(box.old, T0) is None
    os.utime(p, (T0 + 9, T0 + 9))
    assert hl.added_since(box.old, T0) == "workspace/state.db"


def test_a_choice_made_before_the_move_counts(box):
    journal(box, activated_at=None)
    run(box, 1)
    hl.choose(box, put_back=False)
    journal(box)
    run(box, 2)
    run(box, 30)
    assert box.old.is_dir()


def test_a_run_cut_off_half_way_is_undone_first(box, monkeypatch):
    run(box, 1)
    monkeypatch.setattr(hl, "_store_data", lambda c: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        run(box, 5)
    assert hl.load(box.home)["hermes"]["stage"] == "moving" and not box.old.exists()
    monkeypatch.setattr(hl, "_store_data", lambda c: None)
    run(box, 6)
    assert box.old.is_dir() and (box.user / ".local/bin/hermes").is_file()
    run(box, 9.1)
    assert aside(box)


def test_goes_back_when_the_store_data_service_finds_no_node(box, monkeypatch):
    (box.units / hl.STORE_DATA_UNIT).write_text(f"[Service]\nExecStart={box.old}/node/bin/node x\n")
    monkeypatch.setattr(cli, "store_data_cmd", lambda c: {"state": "error", "error": "no Node.js"})
    run(box, 1)
    res = run(box, 5)
    assert box.old.is_dir() and "no Node.js" in res["left"][0] and not box.sent


def test_the_owner_can_keep_it_or_take_it_back(box):
    run(box, 1)
    run(box, 5)
    assert "as you chose" in hl.choose(box, put_back=False)["left"][0]
    run(box, 60)
    assert aside(box)
    hl.choose(box, put_back=True)
    run(box, 90)
    assert box.old.is_dir()


def test_the_days_count_from_when_the_owner_was_told(box, monkeypatch):
    monkeypatch.setattr(app_updates, "_notify", lambda *a, **k: False)
    (box.home / "apps.json").write_text(json.dumps({"apps": [{"id": "notifications"}]}))
    run(box, 1)
    run(box, 5)
    run(box, 40)
    assert aside(box)
    monkeypatch.setattr(app_updates, "_notify", lambda *a, **k: True)
    run(box, 41)
    run(box, 50)
    assert aside(box)
    run(box, 55.1)
    assert aside(box) is None


def test_a_box_that_never_switched_is_left_alone(box):
    (box.home / "alongside-host.json").unlink()
    journal(box, status="undone")
    (box.units / "wizard-backup.service").write_text("x")
    (box.units / "wizard-backup.service.d").mkdir()
    (box.units / "wizard-backup.service.d/mine.conf").write_text("[Service]\n")
    assert run(box, 30) is None and hl.doctor_row(box.home) is None
    assert box.old.is_dir() and (box.units / "wizard-backup.service.d/mine.conf").is_file()


# ---------------------------------------------------------------- hand-made host files

@pytest.fixture
def bridge(box, monkeypatch):
    here = box.user / ".local/share/wizard-backup-bridge"
    here.mkdir(parents=True)
    (here / "backup_bridge.py").write_text("patched\n")
    (here / "standby_space.py").write_text("space\n")
    app = box.runtipi_root / "apps/wizardapps/backup"
    app.mkdir(parents=True)
    (app / ".wizard-commit").write_text("c1\n")
    (app / ".wizard-source").write_text(json.dumps({"repo": "org/backup"}))
    box.fetched = []

    def fetch(repo, commit, dest, tok):
        box.fetched.append((repo, commit))
        (dest / "host").mkdir(parents=True)
        (dest / "host/backup_bridge.py").write_text("released\n")
        (dest / "host/standby_space.py").write_text("space\n")
    monkeypatch.setattr(private, "fetch", fetch)
    monkeypatch.setattr(private, "token", lambda: "")
    box.systemd.active.add("wizard-backup-bridge.service")
    return here


def test_the_released_host_helper_goes_back(box, bridge):
    run(box, 1)
    assert (bridge / "backup_bridge.py").read_text() == "released\n"
    assert ("restart", "wizard-backup-bridge.service") in box.systemd.calls
    original = Path(hl.load(box.home)["done"][0]["original"])
    assert (original / "backup_bridge.py").read_text() == "patched\n"
    run(box, 2)
    assert box.fetched == [("org/backup", "c1")]                 # nothing changed: not fetched again


def test_a_helper_that_does_not_run_on_the_release_gets_its_own_back(box, bridge):
    box.systemd.broken = lambda unit: (bridge / "backup_bridge.py").read_text() == "released\n"
    res = run(box, 1)
    assert (bridge / "backup_bridge.py").read_text() == "patched\n"
    assert any("still the hand-made one" in x for x in res["left"])
    box.systemd.calls.clear()
    assert any("still the hand-made one" in x for x in run(box, 2)["left"])
    assert not [c for c in box.systemd.calls if c[0] == "restart"]


def test_a_running_backup_is_not_cut_off(box, bridge, monkeypatch):
    monkeypatch.setattr(hf, "_backup_runs", lambda c: True)
    run(box, 1)
    assert (bridge / "backup_bridge.py").read_text() == "patched\n"
    monkeypatch.setattr(hf, "_backup_runs", lambda c: False)
    run(box, 2)
    assert (bridge / "backup_bridge.py").read_text() == "released\n"


def test_drop_ins_go_and_other_services_are_listed(box):
    for name in ("wizard-backup.service", "my-bot.service", "wizard-agent-runtime.service"):
        (box.units / name).write_text("[Service]\nExecStart=/bin/true\n")
        (box.units / f"{name}.d").mkdir()
        (box.units / f"{name}.d/timeout-budget.conf").write_text("[Service]\nTimeoutStartSec=72h\n")
    (hl.SYSTEM_UNITS / "sync.service").write_text(f"[Service]\nExecStart={box.user}/sync.sh\n")
    (hl.SYSTEM_UNITS / "vendor.service").write_text("[Service]\nExecStart=/usr/bin/vendor\n")
    res = run(box, 1)
    assert not (box.units / "wizard-backup.service.d").exists()
    kept = Path(hl.load(box.home)["done"][0]["original"]) / "timeout-budget.conf"
    assert "72h" in kept.read_text()
    # not ours: the owner's own service, and a runtime helper installed by hand
    assert (box.units / "my-bot.service.d/timeout-budget.conf").is_file()
    assert (box.units / "wizard-agent-runtime.service.d/timeout-budget.conf").is_file()
    line = next(x for x in res["left"] if "not WizardOS's" in x)
    assert "my-bot.service" in line and "sync.service" in line and "vendor" not in line
    assert "wizard-backup" not in line


def test_a_drop_in_that_is_a_dead_link_goes_too(box):
    for unit in ("wizard-backup.service", "wizard-phone-sync.service"):
        (box.units / unit).write_text("[Service]\n")
        (box.units / f"{unit}.d").mkdir()
        (box.units / f"{unit}.d/a.conf").symlink_to("/nowhere")
    run(box, 1)
    assert not list(box.units.glob("*.d"))


def test_every_service_wam_writes_is_known():
    names = set()
    for p in Path(hl.__file__).parent.rglob("*.py"):
        names |= set(re.findall(r'^[A-Z_]*UNIT = "(wizard-[a-z-]+)', p.read_text(), re.M))
    assert names and names <= hf.OWN


# ---------------------------------------------------------------- wiring

def test_the_nightly_maintenance_runs_it(box, monkeypatch):
    from wam import maintain
    monkeypatch.setattr(cli.Config, "runtipi", lambda self: box.rt)
    seen = []
    monkeypatch.setattr(hl, "step", lambda c, rt, now=None: seen.append(c.home) or {"left": []})
    assert maintain.leftovers_step() == {"left": []} and seen == [box.home]


def test_users_sees_a_real_program(box, monkeypatch):
    import subprocess
    monkeypatch.undo()
    p = subprocess.Popen(["sleep", "30"], cwd=box.old)
    try:
        time.sleep(0.2)
        assert any(f"pid {p.pid}" in x for x in hl._processes(hl._names(box.old)))
    finally:
        p.kill()
        p.wait()


def test_an_app_that_only_says_the_path_in_its_code_does_not_hold_it(box, monkeypatch):
    """#1996: an app in a container runs its code from the command line; help text in it names `~/.hermes`."""
    import subprocess
    monkeypatch.undo()
    monkeypatch.setenv("HOME", str(box.user))
    real, group = hl._text, ["0::/system.slice/docker-" + "a" * 64 + ".scope\n"]
    monkeypatch.setattr(hl, "_text", lambda p: group[0] if p.name == "cgroup" else real(p))

    def held(says):
        p = subprocess.Popen(["sh", "-c", f"sleep 30; : {says}"])
        try:
            time.sleep(0.2)
            return any(f"pid {p.pid}" in x for x in hl._processes(hl._names(box.old)))
        finally:
            p.kill()
            p.wait()
    assert not held("write it to ~/.hermes/.env")
    assert held(f"--home {box.old}")                              # a container may still have the folder itself
    group[0] = "0::/user.slice/user-1000.slice\n"
    assert held("~/.hermes/.env")
