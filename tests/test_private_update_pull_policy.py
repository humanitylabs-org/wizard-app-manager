"""#1610: `wam app update` of an app whose repo and GHCR image are private failed with `error from registry:
unauthorized`. WAM pulls the image on the host with the box's GitHub login, but Runtipi's update then runs
`docker compose pull` with no registry login, which a private registry refuses even for an image already here.
The recipe WAM writes now tells Compose to use the copy WAM pulled (`pull_policy: missing`)."""
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from wam import private

TEMPLATE = Path(__file__).resolve().parents[1] / "templates/hello-wizard"
PRIVATE_IMAGE = "ghcr.io/acme/hello@sha256:" + "d" * 64


def _fetch_template(compose_edit):
    def fetch(repo, commit, dest, tok):
        shutil.copytree(TEMPLATE, dest, dirs_exist_ok=True)
        path = dest / "runtipi/docker-compose.yml"
        doc = yaml.safe_load(path.read_text())
        compose_edit(doc)
        path.write_text(yaml.safe_dump(doc, sort_keys=False))
    return fetch


def _prepare(tmp_path, compose_edit, pull, **kw):
    with patch.object(private, "head_commit", return_value="a" * 40), \
            patch.object(private, "fetch", side_effect=_fetch_template(compose_edit)), \
            patch.object(private, "pull", side_effect=pull), \
            patch("wam.mirrors.resolve_images", lambda compose: None):
        private.prepare(tmp_path, "wizardapps", "acme/hello", tok="fixture", **kw)
    return yaml.safe_load((tmp_path / "repos/wizardapps/apps/hello-wizard/docker-compose.yml").read_text())


def _private_image(doc):
    svc = next(iter(doc["services"].values()))
    svc["image"] = PRIVATE_IMAGE


def test_private_install_or_update_uses_the_image_wam_pulled(tmp_path):
    pulled = []
    doc = _prepare(tmp_path, _private_image, lambda img, tok: pulled.append(img))
    svc = next(iter(doc["services"].values()))
    assert pulled == [PRIVATE_IMAGE]
    assert svc["image"] == PRIVATE_IMAGE
    assert svc["pull_policy"] == "missing"


def test_a_policy_the_recipe_sets_is_kept(tmp_path):
    def edit(doc):
        _private_image(doc)
        next(iter(doc["services"].values()))["pull_policy"] = "always"
    doc = _prepare(tmp_path, edit, lambda img, tok: None)
    assert next(iter(doc["services"].values()))["pull_policy"] == "always"


def test_a_failed_pull_still_stops_a_private_install(tmp_path):
    def fail(img, tok):
        raise private.PrivateError("could not pull")
    with pytest.raises(private.PrivateError):
        _prepare(tmp_path, _private_image, fail)
    assert not (tmp_path / "repos/wizardapps/apps/hello-wizard").exists()


def test_link_image_not_pulled_here_stays_for_runtipi(tmp_path):
    """A share link pulls best effort: an image WAM could not pull keeps Runtipi's normal pull."""
    def fail(img, tok):
        raise private.PrivateError("could not pull")
    pin = {"id": "hello-wizard", "repo": "acme/hello", "commit": "a" * 40}
    doc = _prepare(tmp_path, _private_image, fail, source="link", source_pin=pin)
    assert "pull_policy" not in next(iter(doc["services"].values()))


@pytest.fixture
def docker(monkeypatch):
    """Fake docker: `here` images inspect fine; `pullable` images pull (any login)."""
    state = {"here": set(), "pullable": set(), "pulls": []}

    def run(args, input=None, env=None, **k):
        if args[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(args, 0 if args[3] in state["here"] else 1, "", "")
        if args[:2] == ["docker", "pull"]:
            state["pulls"].append(args[-1])
            return subprocess.CompletedProcess(args, 0 if args[-1] in state["pullable"] else 1, "", "denied")
        if args[:2] == ["docker", "login"]:
            return subprocess.CompletedProcess(args, 0, "", "")
        return subprocess.CompletedProcess(args, 1, "", "")
    monkeypatch.setattr(private.subprocess, "run", run)
    monkeypatch.setattr(private, "logins", lambda: [])
    monkeypatch.setattr(private, "_gh_token", lambda: "")
    return state


def test_digest_pinned_image_here_is_never_pulled_again(docker):
    docker["here"].add(PRIVATE_IMAGE)
    private.pull(PRIVATE_IMAGE, "tok")
    assert docker["pulls"] == []


def test_tag_here_is_refreshed_on_update(docker):
    """With `pull_policy: missing` Runtipi no longer refreshes a moving tag, so WAM's own pull does."""
    img = "ghcr.io/acme/hello:latest"
    docker["here"].add(img)
    docker["pullable"].add(img)
    private.pull(img, "tok")
    assert docker["pulls"] == [img]


def test_tag_here_is_kept_when_refresh_fails(docker):
    img = "ghcr.io/acme/hello:latest"
    docker["here"].add(img)
    private.pull(img, "tok")   # no raise: the copy here still runs
    assert docker["pulls"] == [img, img]


def test_missing_image_that_cannot_be_pulled_still_fails(docker):
    with pytest.raises(private.PrivateError):
        private.pull("ghcr.io/acme/hello:latest", "tok")
