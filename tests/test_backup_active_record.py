"""#1854: a nightly backup only names each agent's files while the manifest is written (#1492), so its record of what
was on came out empty and `wam backup activate` turned nothing back on. The record now holds what was on, and an
import fills it in from the agent's archive for the backups made before that."""
import io
import json
import sys
import tarfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from backup_fakes import hermes_home  # noqa: E402
from test_backup_flow import _cli, isolated, world  # noqa: E402,F401
from wam.backup import agents as agentlib, bundle, capture, filesystem as datafs, restore  # noqa: E402

ON = {"hermes": {"messaging": ["slack", "telegram"], "cron": ["j1"]}, "research": {"messaging": [], "cron": ["j3"]}}
NOTHING = {"messaging": [], "cron": []}


def _nightly(box) -> tuple[dict, bytes]:
    out = io.BytesIO()
    return capture.export(box, plain_stream=out), out.getvalue()


def _manifest(stream: bytes) -> dict:
    with tarfile.open(fileobj=io.BytesIO(stream), mode="r:") as t:
        return json.loads(t.extractfile(bundle.MANIFEST).read())


def _import(box, stream: bytes) -> dict:
    """What `import --from-repo` does with the stream restic gives back."""
    from wam.backup import snapshot

    def stager():
        r, res = restore.stage_stream(box, io.BytesIO(stream))
        snapshot._gzip_app_archives(r)
        return r, res
    return restore.import_bundle(box, Path("restic-snapshot-test"), None, yes=True, stager=stager)


def _main_agent(fake) -> tuple[dict, dict]:
    return _home(fake.runtipi / "app-data/wizardapps/hermes-agent/data")


def _home(home: Path) -> tuple[dict, dict]:
    plats = yaml.safe_load((home / "config.yaml").read_text())["platforms"]
    jobs = json.loads((home / "cron/jobs.json").read_text())["jobs"]
    return {k: v.get("enabled") for k, v in plats.items()}, {j["id"]: j["state"] for j in jobs}


def _activated_as_before(fake, rec) -> None:
    assert rec["active_at_export"]["agents"] == ON
    plats, jobs = _main_agent(fake)
    assert plats["telegram"] is False and plats["slack"] is False and jobs == {"j1": "paused", "j2": "paused"}
    code, res = _cli(fake.box(), "activate", "--old-is-off")
    assert code == 0, res
    assert sorted(res["agents"]["hermes"]["enabled_messaging"]) == ["slack", "telegram"]
    assert res["agents"]["hermes"]["resumed_jobs"] == ["j1"] and res["agents"]["research"]["resumed_jobs"] == ["j3"]
    plats, jobs = _main_agent(fake)
    # exactly what was on: discord (off at the backup) and the owner's paused job stay as they were
    assert plats["telegram"] is True and plats["slack"] is True and plats["discord"] is False
    assert jobs == {"j1": "scheduled", "j2": "paused"}


def test_nightly_backup_records_what_was_on_and_activate_resumes_it(world):  # noqa: F811
    res, stream = _nightly(world["old"].box())
    assert res["ok"] and res["warnings"] == []
    assert _manifest(stream)["active"]["agents"] == ON
    assert "tg-secret-token" not in json.dumps(_manifest(stream))
    _activated_as_before(world["new"], _import(world["new"].box(), stream))


def test_a_nightly_backup_made_before_the_fix_is_activated_too(world, monkeypatch):  # noqa: F811
    with monkeypatch.context() as mp:
        mp.setattr(capture, "_active_of_named", lambda a, z: dict(NOTHING))      # what those backups recorded
        _, stream = _nightly(world["old"].box())
    assert _manifest(stream)["active"]["agents"] == {"hermes": NOTHING, "research": NOTHING}
    _activated_as_before(world["new"], _import(world["new"].box(), stream))


@pytest.mark.parametrize("old_record", [False, True])
def test_named_profiles_are_paused_and_resumed_as_before(world, monkeypatch, old_record):  # noqa: F811
    """#2079, also for a backup made before it, whose record does not name what was on in a profile."""
    old, new = world["old"], world["new"]
    data = "app-data/wizardapps/hermes-agent/data"
    hermes_home(old.runtipi / data / "profiles/coder", wiring=False, messaging=True, marker="coder",
                jobs=[{"id": "p1", "enabled": True, "state": "scheduled"},
                      {"id": "p2", "enabled": False, "state": "paused", "paused_at": "x"}])
    was = {"messaging": ["slack", "telegram"], "cron": ["p1"]}
    with monkeypatch.context() as mp:
        if old_record:
            mp.setattr(agentlib, "zip_profiles", lambda z: set())
        _, stream = _nightly(old.box())
    made = _manifest(stream)["active"]["agents"]["hermes"]
    assert made == (ON["hermes"] if old_record else {**ON["hermes"], "profiles": {"coder": was}})
    assert "tg-secret-token" not in json.dumps(made)
    rec = _import(new.box(), stream)
    assert rec["active_at_export"]["agents"]["hermes"]["profiles"] == {"coder": was}
    coder = new.runtipi / data / "profiles/coder"
    assert _home(coder) == ({"telegram": False, "discord": False, "slack": False}, {"p1": "paused", "p2": "paused"})
    code, res = _cli(new.box(), "activate", "--old-is-off")
    assert code == 0 and res["agents"]["hermes"]["profiles"]["coder"]["resumed_jobs"] == ["p1"], res
    assert _home(coder) == ({"telegram": True, "discord": False, "slack": True}, {"p1": "scheduled", "p2": "paused"})


def test_an_agent_with_nothing_on_stays_off(world):  # noqa: F811
    old = world["old"]
    home = old.runtipi / "app-data/wizardapps/hermes-agent/data"
    cfg = yaml.safe_load((home / "config.yaml").read_text())
    for name in ("telegram", "slack"):                      # slack is on by its token alone: switch it off in words
        cfg["platforms"].setdefault(name, {})["enabled"] = False
    (home / "config.yaml").write_text(yaml.safe_dump(cfg))
    (home / "cron/jobs.json").unlink()                      # an agent without jobs has no such file
    _, stream = _nightly(old.box())
    assert _manifest(stream)["active"]["agents"]["hermes"] == NOTHING
    rec = _import(world["new"].box(), stream)
    assert rec["active_at_export"]["agents"]["hermes"] == NOTHING
    code, res = _cli(world["new"].box(), "activate", "--old-is-off")
    assert code == 0 and res["agents"]["hermes"]["enabled_messaging"] == []


@pytest.mark.parametrize("name", ["config.yaml", "jobs.json"])
def test_settings_that_cannot_be_read_leave_the_agent_out_loudly(world, monkeypatch, name):  # noqa: F811
    """Never again a backup that silently says nothing was on: the agent is left out with a warning instead."""
    real = datafs.open

    def denied(p, *a, **kw):
        if Path(p).name == name and "agents/research/" in str(p):
            raise PermissionError(13, "denied", str(p))
        return real(p, *a, **kw)
    monkeypatch.setattr(datafs, "open", denied)
    res, stream = _nightly(world["old"].box())
    assert res["agents"] == ["hermes"] and any("research" in w for w in res["warnings"])
    assert _manifest(stream)["active"]["agents"] == {"hermes": ON["hermes"]}
