"""wizard-backup#7: a private agent's home belongs to its own uid (10000) and Hermes writes its archive 0600, so the
box user could not open it and the whole nightly backup failed. The archive is now handed to the box user, and an
agent that cannot be exported is left out of a scheduled run with a warning instead of failing everything."""
import io
import json
import os
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from test_backup_flow import isolated, world  # noqa: E402,F401
from wam import backup_health  # noqa: E402
from wam.backup import capture, filesystem as datafs, restore  # noqa: E402
from wam.backup.box import HermesError, HermesRunner  # noqa: E402

RESEARCH_ZIP = "agents/research/hermes-backup.zip"
MAIN_ZIP = "agents/hermes/hermes-backup.zip"


def _stream(box) -> tuple[dict, dict]:
    out = io.BytesIO()
    res = capture.export(box, plain_stream=out)
    with tarfile.open(fileobj=io.BytesIO(out.getvalue()), mode="r:") as t:
        return res, {m.name: t.extractfile(m).read() for m in t if m.isreg()}


@pytest.fixture
def own_uid(monkeypatch):
    """The research agent's archive as a restricted agent leaves it: uid 10000, unreadable here until the root
    helper (datafs.chown) hands it over."""
    if os.geteuid() == 0:
        pytest.skip("root reads every file")
    real_docker, real_lstat, handed = HermesRunner._docker, datafs.lstat, []

    def docker(self, agent, entry, args, mounts, **kw):
        out = real_docker(self, agent, entry, args, mounts, **kw)
        if agent.id == "research" and "backup" in args:
            (Path(mounts[0][0]) / Path(args[-1]).name).chmod(0)
        return out

    def lstat(p):
        st = real_lstat(p)
        if Path(p).name == "agent-research.zip" and str(p) not in [h[0] for h in handed]:
            return os.stat_result([*st[:4], 10000, 10000, *st[6:10]])
        return st

    def chown(p, uid, gid):
        handed.append((str(p), uid, gid))
        os.chmod(p, 0o600)
    monkeypatch.setattr(HermesRunner, "_docker", docker)
    monkeypatch.setattr(datafs, "lstat", lstat)
    monkeypatch.setattr(datafs, "chown", chown)
    return handed


def test_a_private_agents_archive_is_handed_to_the_box_user(world, own_uid):  # noqa: F811
    res, c = _stream(world["old"].box())
    assert res["ok"] and res["agents"] == ["hermes", "research"] and res["warnings"] == []
    z = zipfile.ZipFile(io.BytesIO(c[RESEARCH_ZIP]))
    assert z.testzip() is None and z.read("memories/MEMORY.md") == b"memory of research"
    assert [h[1:] for h in own_uid] == [(os.getuid(), os.getgid())]


def test_the_file_export_reads_it_too(world, own_uid):  # noqa: F811
    res = capture.export(world["old"].box(), world["tmp"] / "x.wizardbackup")
    assert res["ok"] and res["agents"] == ["hermes", "research"]


def _fail(monkeypatch, agent_id):
    real = HermesRunner.backup

    def backup(self, agent, out_zip, **kw):
        if agent.id == agent_id:
            raise HermesError("docker run failed: no such image")
        return real(self, agent, out_zip, **kw)
    monkeypatch.setattr(HermesRunner, "backup", backup)


def test_one_failing_agent_is_left_out_and_the_rest_is_saved(world, monkeypatch):  # noqa: F811
    _fail(monkeypatch, "research")
    res, c = _stream(world["old"].box())
    assert res["ok"] and res["agents"] == ["hermes"]
    assert len(res["warnings"]) == 1 and res["warnings"][0].startswith("agent Research (research) not in this backup: ")
    assert "no such image" in res["warnings"][0]
    assert MAIN_ZIP in c and not [n for n in c if n.startswith("agents/research/")]
    assert "apps/notes-app/data.tar" in c and "files/Documents/plan.txt" in c
    m = json.loads(c["manifest.json"])
    assert m["warnings"] == res["warnings"] and list(m["active"]["agents"]) == ["hermes"]
    # a restore says the agent is not in it, and leaves the one on this box alone
    assert next(a for a in m["apps"] if a["id"] == "agent-research")["data"] == "missing"
    p = restore.plan(world["old"].box(), m)
    assert p["agents"] == ["hermes"] and "agent-research" not in p["replace"] + p["install"]
    assert any("agent-research: the backup has no data for it" in w for w in p["warnings"])


def test_an_agent_with_a_broken_database_is_left_out(world):  # noqa: F811
    (world["old"].home / "agents/research/home/state.db").write_bytes(b"not a database" * 500)
    res, c = _stream(world["old"].box())
    assert res["ok"] and res["agents"] == ["hermes"] and MAIN_ZIP in c and "apps/notes-app/data.tar" in c
    assert "agent Research (research) not in this backup" in res["warnings"][0]


def test_a_file_export_still_stops_on_a_failing_agent(world, monkeypatch):  # noqa: F811
    _fail(monkeypatch, "research")
    with pytest.raises(capture.ExportError, match="agent research: docker run failed"):
        capture.export(world["old"].box(), world["tmp"] / "x.wizardbackup")


def test_a_failing_main_agent_is_named_in_the_health_rows(world, monkeypatch):  # noqa: F811
    _fail(monkeypatch, "hermes")
    res, c = _stream(world["old"].box())
    assert res["ok"] and res["agents"] == ["research"] and RESEARCH_ZIP in c
    home = world["old"].home
    (home / "backup-status.json").write_text(json.dumps(
        {"ok": True, "verified": True, "last_success_at": 1000, "warnings": res["warnings"]}))
    rows = {r["key"]: r for r in backup_health.status(home, now=1000)["checks"]}
    assert rows["backups"]["status"] == "warn" and "could not be saved" in rows["backups"]["detail"]
    row = rows["main-agent-backup"]
    assert row["value"] == "not in backup" and "no such image" in row["detail"] and "action" not in row
    told = []
    st = {"warnings": res["warnings"]}
    assert backup_health.after_run(home, st, notify=lambda h, t, m, link: told.append(m) or True) == "told"
    assert "could not be saved" in told[0] and "to include it" not in told[0]
