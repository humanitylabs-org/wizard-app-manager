"""A release default may take over from another repo that still exists (wizard-os#1819).

Browser's owner sign-in handoff was built in the humanitylabs-org/browser fork. oscarhenrycollins/browser still
answers under its own name, so it is no GitHub move (#578, #1047), and the release-defaults loop skipped every box that
had installed the old repo ("the release pins X but this box installed it from Y"). A release row that names the old
repo in `replaces` moves those boxes: the install record names the new repo, then the normal checked update runs."""
import json
from types import SimpleNamespace

import pytest

from wam import cli, index, release_pins, repo_moves

OLD, NEW = "oscarhenrycollins/browser", "humanitylabs-org/browser"
HAVE, WANT = "a" * 40, "b" * 40


@pytest.fixture
def box(tmp_path, monkeypatch):
    live = tmp_path / "apps" / cli.STORE / "browser"
    store = tmp_path / "repos" / cli.STORE / "apps" / "browser"
    for d in (live, store):
        d.mkdir(parents=True)
        (d / ".wizard-source").write_text(json.dumps({"repo": OLD, "git": f"https://github.com/{OLD}",
                                                      "source": "standard"}) + "\n")
        (d / "config.json").write_text(json.dumps({"id": "browser", "source": f"https://github.com/{OLD}"}) + "\n")
    (store / ".wizard-selection").write_text(json.dumps({"repo": OLD, "commit": HAVE}) + "\n")
    (live / ".wizard-commit").write_text(HAVE + "\n")
    (live / "wizard.md").write_text("---\nid: browser\nversion: 155.0.8059.40\n---\n")
    row = {"app": "browser", "repo": NEW, "commit": WANT, "index_version": "155.0.8059.46", "replaces": [OLD]}
    doc = {"default_apps": {"browser": row}}
    monkeypatch.setattr(release_pins, "load", lambda: doc)
    monkeypatch.setattr(cli, "installed_ids", lambda rt: {"browser"})
    monkeypatch.setattr(repo_moves, "follow", lambda *a, **k: None)       # GitHub: no move, the old repo is still there
    monkeypatch.setattr(repo_moves, "current_name", lambda repo, get=None: repo)
    monkeypatch.setattr(index, "publishers", lambda: {"humanitylabs-org", "oscarhenrycollins"})
    seen = []

    def resolve_any(c, ref, **kw):
        seen.append((ref, kw, json.loads((live / ".wizard-source").read_text())["repo"]))
        raise RuntimeError("stop after the recipe fetch")
    monkeypatch.setattr(cli, "resolve_any", resolve_any)
    return SimpleNamespace(c=SimpleNamespace(runtipi_root=tmp_path), live=live, store=store, row=row, seen=seen)


def test_a_release_that_replaces_the_installed_repo_records_the_new_repo_then_updates(box, capsys):
    failed = {}
    cli.release_updates(box.c, None, failed)
    assert box.seen == [("browser", {}, NEW)]      # the update ran from the release pin, with the record already moved
    assert "browser" in failed                     # the stub stopped it; the update was really attempted
    for d in (box.live, box.store):
        src = json.loads((d / ".wizard-source").read_text())
        assert src["repo"] == NEW and src["git"] == f"https://github.com/{NEW}" and src["source"] == "standard"
        assert json.loads((d / "config.json").read_text())["source"] == f"https://github.com/{NEW}"
    assert json.loads((box.store / ".wizard-selection").read_text()) == {"repo": NEW, "commit": HAVE}
    assert (box.live / ".wizard-commit").read_text().strip() == HAVE    # the commit moves only with the update
    assert f"the release replaces {OLD} with {NEW}" in capsys.readouterr().err


def test_a_record_from_the_stock_store_moves_too(box):
    """A box moved back from stock Runtipi to the App Manager keeps `source: stock-store` records."""
    for d in (box.live, box.store):
        src = json.loads((d / ".wizard-source").read_text())
        (d / ".wizard-source").write_text(json.dumps({**src, "source": "stock-store"}))
    cli.release_updates(box.c, None, {})
    assert box.seen == [("browser", {}, NEW)]
    assert json.loads((box.live / ".wizard-source").read_text())["source"] == "stock-store"


def test_a_record_from_before_sources_were_recorded_moves_too(box):
    """wizard-os#1851: releases before 25 Oct 2026 recorded their defaults as `private: true` without a source. Browser's
    pin never moved after that, so the box kept that record and every update stopped at `default app source browser`."""
    for d in (box.live, box.store):
        (d / ".wizard-source").write_text(json.dumps({"repo": OLD, "git": f"https://github.com/{OLD}", "private": True}))
    cli.release_updates(box.c, None, {})
    assert box.seen == [("browser", {}, NEW)]


def test_a_record_from_before_sources_follows_github_moves_of_a_release_default(box, monkeypatch):
    src = {"repo": OLD, "git": f"https://github.com/{OLD}", "private": True}
    monkeypatch.setattr(repo_moves, "current_name", lambda repo, get=None: OLD)
    assert repo_moves.pinned_old_name(src, "oscarhenrycollins/older") is True
    asked = []
    monkeypatch.setattr(repo_moves, "follow", lambda *a, **k: asked.append(k))
    cli.release_updates(box.c, None, {})
    assert asked == [{"want": NEW, "release_default": True}]


@pytest.mark.parametrize("why", ["not-listed", "no-replaces", "third-party", "owner-private", "local"])
def test_anything_else_keeps_the_record_and_names_the_app(box, monkeypatch, capsys, why):
    src = json.loads((box.live / ".wizard-source").read_text())
    if why == "not-listed":
        box.row["replaces"] = ["oscarhenrycollins/other"]
    elif why == "no-replaces":
        del box.row["replaces"]
    elif why == "third-party":
        monkeypatch.setattr(index, "publishers", lambda: {"humanitylabs-org"})
    elif why == "owner-private":
        src.update(source="owner-private", private=True)
    elif why == "local":
        src["local"] = True
    (box.live / ".wizard-source").write_text(json.dumps(src))
    assert cli.release_updates(box.c, None, {}) == [] and box.seen == []
    assert json.loads((box.live / ".wizard-source").read_text())["repo"] == OLD
    err = capsys.readouterr().err
    assert "note: browser not moved to the release's source" in err and NEW in err


def test_a_record_that_cannot_be_changed_is_left_as_it_was(box, monkeypatch, capsys):
    def refuse(*a, **k):
        raise PermissionError("root-owned")
    monkeypatch.setattr(repo_moves, "rewrite", refuse)
    assert cli.release_updates(box.c, None, {}) == [] and box.seen == []
    assert json.loads((box.live / ".wizard-source").read_text())["repo"] == OLD
    assert "could not be changed from" in capsys.readouterr().err


def test_replaced_by_release_reads_the_row_case_blind(monkeypatch):
    monkeypatch.setattr(index, "publishers", lambda: {"humanitylabs-org", "oscarhenrycollins"})
    src = {"repo": "OscarHenryCollins/Browser", "source": "standard"}
    assert repo_moves.replaced_by_release(src, {"repo": NEW, "replaces": [OLD]}) is True
    assert repo_moves.replaced_by_release(src, {"repo": NEW, "replaces": OLD}) is False      # a list, never a string
    assert repo_moves.replaced_by_release({"repo": NEW, "source": "standard"}, {"repo": NEW, "replaces": [NEW]}) is False
